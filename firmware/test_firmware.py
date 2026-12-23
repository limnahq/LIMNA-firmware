#!/usr/bin/env python3
"""
LIMNA firmware - tests that run on the laptop with ordinary Python.

Everything here is the part of the firmware that does not need the board:
Modbus frames and checksums, decoding, the buffer, the payload, and the
simulated sensors. The frames are checked against the bytes printed in the
two sensor manuals (docs/datablad/), so a pass means the code agrees with
the manufacturer -- not just with itself.

    cd firmware && python3 -m unittest -v test_firmware
"""

import json
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, os.pardir, "delad"))

import sensor_profiles                                  # noqa: E402
import modbus                                           # noqa: E402
import measure                                          # noqa: E402
import main                                             # noqa: E402
import net                                              # noqa: E402
from buffer import Buffer                               # noqa: E402
from fakebus import FakeBus                             # noqa: E402

PROFILE = sensor_profiles.load_profile("limna-damm-2026")
SPECS = sensor_profiles.value_specs(PROFILE)
TEMPS = sensor_profiles.temp_specs(PROFILE)
PRIMARY = sensor_profiles.temp_primary_unit(PROFILE)


def hexbytes(text):
    return bytes(int(b, 16) for b in text.split())


class ManualFrames(unittest.TestCase):
    """Requests and replies exactly as printed in the manuals."""

    def test_ph_read_all(self):
        # pH manual 5.5.3: read 10 registers from 0x0000
        self.assertEqual(modbus.read_frame(1, 0x0000, 10),
                         hexbytes("01 03 00 00 00 0A C5 CD"))

    def test_turbidity_read_temp_and_turbidity(self):
        # Turbidity manual 5.3 c
        self.assertEqual(modbus.read_frame(1, 0x0100, 2),
                         hexbytes("01 03 01 00 00 02 C5 F7"))

    def test_turbidity_change_address(self):
        # Turbidity manual 5.3 (1): address 1 -> 6
        self.assertEqual(modbus.write_frame(1, 0x2000, 6),
                         hexbytes("01 06 20 00 00 06 02 08"))

    def test_ph_change_address(self):
        # pH manual 5.5.1: address 1 -> 5
        self.assertEqual(modbus.write_frame(1, 0x0200, 5),
                         hexbytes("01 06 02 00 00 05 48 71"))

    def test_ph_reply_decodes_to_manual_values(self):
        reply = hexbytes("01 03 14 09 F1 03 0F 09 5B FE 14 03 0F FE 13 "
                         "09 5B 09 5B 09 5B 09 F1 95 90")
        regs = modbus.parse_read_reply(1, reply, 10)
        by_key = {s["key"]: s for s in SPECS}
        self.assertEqual(measure.decode(regs[0x0001], 100, True), 7.83)
        self.assertEqual(measure.decode(regs[by_key["orp"]["addr"]], 10, True),
                         239.5)
        self.assertEqual(measure.decode(regs[0x0000], 100, True), 25.45)

    def test_turbidity_reply_decodes_to_manual_values(self):
        regs = modbus.parse_read_reply(1, hexbytes("01 03 04 00 C0 03 D9 3B 65"),
                                       2)
        self.assertEqual(measure.decode(regs[0], 10, False), 19.2)
        self.assertEqual(measure.decode(regs[1], 10, False), 98.5)

    def test_corrupted_reply_is_rejected(self):
        bad = bytearray(hexbytes("01 03 04 00 C0 03 D9 3B 65"))
        bad[4] ^= 0x01                                   # one bit of noise
        with self.assertRaises(modbus.ModbusError):
            modbus.parse_read_reply(1, bytes(bad), 2)

    def test_exception_reply_is_an_error_not_a_value(self):
        frame = bytes([1, 0x83, 0x02])
        crc = modbus.crc16(frame)
        with self.assertRaises(modbus.ModbusError):
            modbus.parse_read_reply(1, frame + bytes([crc & 0xFF, crc >> 8]), 1)


class StrayBytes(unittest.TestCase):
    """Byte for byte what the real bus delivered on 2026-12-09, with only the
    turbidity sensor connected, at its factory address 50."""

    def test_reply_found_behind_stray_bytes(self):
        request = modbus.read_frame(50, 0x0101)
        for received in ("1A 01 01 00 32 03 02 27 14 A7 BF",
                         "F5 32 03 02 27 14 A7 BF",
                         "32 03 02 27 14 A7 BF"):
            reply = modbus.find_reply(hexbytes(received), request, 7)
            self.assertEqual(modbus.parse_read_reply(50, reply, 1), [10004])

    def test_reply_not_complete_yet(self):
        request = modbus.read_frame(50, 0x0101)
        self.assertIsNone(modbus.find_reply(hexbytes("1A 01 01 00 32 03 02"),
                                            request, 7))

    def test_noise_on_an_empty_address_is_silence(self):
        # Addresses 1 and 2 had no sensor, only echoes of the request.
        for unit, received in ((1, "34 01 00"), (1, "05 01 00 01 D4"),
                               (2, "01 00"), (2, "68 00")):
            request = modbus.read_frame(unit, 0x0101)
            self.assertIsNone(modbus.find_reply(hexbytes(received), request, 7))
            self.assertEqual(modbus.reply_start(hexbytes(received), request),
                             b"")

    def test_damaged_reply_is_still_an_error(self):
        request = modbus.read_frame(50, 0x0101)
        damaged = hexbytes("F5 32 03 02 27 14 A7 00")
        self.assertIsNone(modbus.find_reply(damaged, request, 7))
        with self.assertRaises(modbus.ModbusError):
            modbus.parse_read_reply(50, modbus.reply_start(damaged, request), 1)

    def test_exception_reply_found_behind_stray_bytes(self):
        request = modbus.read_frame(1, 0x0101)
        frame = bytes([1, 0x83, 0x02])
        crc = modbus.crc16(frame)
        received = bytes([0x34]) + frame + bytes([crc & 0xFF, crc >> 8])
        with self.assertRaises(modbus.ModbusError):
            modbus.parse_read_reply(1, modbus.find_reply(received, request, 7), 1)


class WebPage(unittest.TestCase):
    def test_page_shows_values_time_and_faults(self):
        import web
        rows = [{"t": "2026-12-09T13:05:42+00:00", "ph": 8.1, "orp": 165.0,
                 "turb": 4.1, "temp": 14.0, "temp_d": 6.3,
                 "fel": {"turb": "brusig"}}]
        page = web.render(rows, {"utc_offset_h": 1, "buoy_name": "Test"}, 10)
        for text in ("14:05:42", "8.1", "165.0", "4.1", "brusig", "6.3",
                     'content="10"'):
            self.assertIn(text, page)

    def test_only_the_latest_are_kept(self):
        import web
        page = web.WebPage.__new__(web.WebPage)   # no socket on the laptop
        page.rows, page.keep = [], 5
        for i in range(8):
            page.add({"t": str(i)})
        self.assertEqual([r["t"] for r in page.rows], ["7", "6", "5", "4", "3"])

    def test_empty_page(self):
        import web
        self.assertIn("Inga m&auml;tningar", web.render([], {}, 10))


class Decoding(unittest.TestCase):
    def test_negative_orp(self):
        self.assertEqual(measure.decode(0xFF83, 10, True), -12.5)
        self.assertEqual(measure.decode(0xFF83, 10, False), 6541.1)


class Buffering(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.buf = Buffer(os.path.join(self.dir, "buffer"))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def _store(self, t, n):
        self.buf.store({"t": t, "n": n})

    def test_nothing_lost_across_an_outage(self):
        for i in range(5):
            self._store("2026-11-23T10:0%d:00+00:00" % i, i)
        entries = self.buf.unsent()
        self.buf.mark_sent(entries[:3])               # broker confirmed three
        self.assertEqual(self.buf.pending(), 2)
        self._store("2026-11-24T00:01:00+00:00", 99)   # next day, new file
        rest = self.buf.unsent()
        self.assertEqual([json_n(e) for e in rest], [3, 4, 99])
        self.buf.mark_sent(rest)
        self.assertEqual(self.buf.pending(), 0)

    def test_survives_restart(self):
        self._store("2026-11-23T10:00:00+00:00", 1)
        self._store("2026-11-23T10:01:00+00:00", 2)
        self.buf.mark_sent(self.buf.unsent()[:1])
        again = Buffer(self.buf.root)                  # as after a reboot
        self.assertEqual([json_n(e) for e in again.unsent()], [2])


    def _append(self, name, data):
        with open(os.path.join(self.buf.root, name), "ab") as fh:
            fh.write(data)

    def test_half_line_from_a_power_cut_costs_only_itself(self):
        self._store("2026-11-23T10:00:00+00:00", 1)
        self._append("20261123.jsonl", b'{"t": "2026-11-23T10:0')
        self._store("2026-11-23T10:02:00+00:00", 3)
        self.assertEqual([json_n(e) for e in self.buf.unsent()], [1, 3])
        self.assertEqual(self.buf.pending(), 2)
        self.buf.mark_sent(self.buf.unsent())
        self.assertEqual(self.buf.pending(), 0)

    def test_damaged_bytes_do_not_block_the_queue(self):
        self._append("20261122.jsonl", b"\xff\xfe\x00\x00\n")
        self._store("2026-11-23T10:00:00+00:00", 1)
        self.assertEqual([json_n(e) for e in self.buf.unsent()], [1])

    def test_power_cut_while_the_pointer_is_written(self):
        for i in range(3):
            self._store("2026-11-23T10:0%d:00+00:00" % i, i)
        self.buf.mark_sent(self.buf.unsent()[:2])
        # Cut in the middle of the new pointer: the old one still counts.
        self._append("sent.tmp", b'{"file": "2026')
        self.assertEqual([json_n(e) for e in self.buf.unsent()], [2])
        # Cut after the old one was removed: the new one counts.
        os.remove(os.path.join(self.buf.root, "sent.tmp"))
        os.rename(os.path.join(self.buf.root, "sent.json"),
                  os.path.join(self.buf.root, "sent.tmp"))
        self.assertEqual([json_n(e) for e in self.buf.unsent()], [2])


def json_n(entry):
    return json.loads(entry[2])["n"]


class FakeBroker:
    """umqtt.simple as far as net.send() can tell, broker included.

    Two habits of the real library are copied, because both have bitten:
    the packet length is len(msg), characters if msg is a str, and the
    timeout is switched off again after every answer.
    """

    silent_after = None                  # stop answering after this many
    received = []

    def __init__(self, client_id, host, port, user=None, password=None,
                 ssl=None):
        self.ssl = ssl
        self.timeout = None
        self.sock = self
        if ssl:
            ssl.plain = self
            self.sock = object()         # like a TLS socket: no settimeout()

    def settimeout(self, seconds):
        self.timeout = seconds

    def connect(self, clean_session=True, timeout=None):
        self.timeout = timeout

    def publish(self, topic, msg, qos=0):
        cls = FakeBroker
        if cls.silent_after is not None and len(cls.received) >= cls.silent_after:
            if self.timeout is None:
                raise AssertionError("would have waited for ever")
            raise OSError("ETIMEDOUT")
        data = msg if isinstance(msg, bytes) else msg.encode()
        cls.received.append(json.loads(data[:len(msg)]))
        self.timeout = None

    def disconnect(self):
        pass


class Sending(unittest.TestCase):
    CFG = {"buoy_id": "X", "send_budget_s": 20,
           "mqtt": {"host": "h", "topic": "t"}}

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.buf = Buffer(os.path.join(self.dir, "matningar"))
        FakeBroker.silent_after, FakeBroker.received = None, []
        umqtt = types.ModuleType("umqtt")
        umqtt.simple = types.ModuleType("umqtt.simple")
        umqtt.simple.MQTTClient = FakeBroker
        sys.modules["umqtt"] = umqtt
        sys.modules["umqtt.simple"] = umqtt.simple
        self.old = net.wifi, net.NamedTLS
        net.wifi = lambda cfg: True
        net.NamedTLS = lambda ca, name: types.SimpleNamespace()

    def tearDown(self):
        net.wifi, net.NamedTLS = self.old
        del sys.modules["umqtt"], sys.modules["umqtt.simple"]
        shutil.rmtree(self.dir)

    def _store(self, count, name="damm"):
        for i in range(count):
            self.buf.store({"t": "2026-11-23T10:00:00+00:00", "n": i,
                            "namn": name})

    def test_swedish_letters_in_the_name_arrive_whole(self):
        # MicroPython writes the letters as they are; Python escapes them.
        with open(os.path.join(self.buf.root, "20261123.jsonl"), "wb") as fh:
            fh.write('{"namn": "Södra dammen på Åkern"}\n'.encode())
        self.assertEqual(main.flush(self.buf, self.CFG), 1)
        self.assertEqual(FakeBroker.received[0]["namn"], "Södra dammen på Åkern")

    def test_a_long_queue_empties_in_one_window(self):
        self._store(230)
        self.assertEqual(main.flush(self.buf, self.CFG), 230)
        self.assertEqual([m["n"] for m in FakeBroker.received],
                         list(range(230)))
        self.assertEqual(self.buf.pending(), 0)

    def test_time_budget_stops_the_queue(self):
        self._store(230)
        self.assertEqual(main.flush(self.buf, dict(self.CFG, send_budget_s=0)),
                         50)

    def test_silent_broker_times_out_and_nothing_is_lost(self):
        self._store(80)
        FakeBroker.silent_after = 60
        self.assertEqual(main.flush(self.buf, self.CFG), 60)
        self.assertEqual(self.buf.pending(), 20)

    def test_silent_broker_with_encryption(self):
        self._store(80)
        FakeBroker.silent_after = 60
        cfg = dict(self.CFG, mqtt=dict(self.CFG["mqtt"],
                                       tls={"ca": "ca.der", "name": "n"}))
        self.assertEqual(main.flush(self.buf, cfg), 60)
        self.assertEqual(self.buf.pending(), 20)


class SimulatedSensors(unittest.TestCase):
    def test_reading_too_early_is_wrong_and_waiting_is_right(self):
        now = [1795449600.0]                           # a fixed instant
        bus = FakeBus(PROFILE, SPECS, TEMPS, clock=lambda: now[0])
        ph = next(s for s in SPECS if s["key"] == "ph")
        bus.power_on()
        early, _ = measure.sample(bus, ph)
        now[0] += 31                                   # past the 30 s warm-up
        late, _ = measure.sample(bus, ph)
        self.assertLess(early, 6.0)                    # far too low
        self.assertTrue(6.5 < late < 8.5)

    def test_unpowered_sensor_does_not_answer(self):
        bus = FakeBus(PROFILE, SPECS, TEMPS)
        value, fault = measure.sample(bus, SPECS[0])
        self.assertIsNone(value)
        self.assertEqual(fault, "no_response")

    def test_full_payload(self):
        now = [1795449600.0]
        bus = FakeBus(PROFILE, SPECS, TEMPS, clock=lambda: now[0])
        bus.power_on()
        now[0] += 31
        values = {s["key"]: measure.sample(bus, s)[0] for s in SPECS}
        temp, temp_d, faults = measure.thermometers(bus, TEMPS, PRIMARY)
        cfg = {"buoy_id": "LIMNA-ESP32", "buoy_name": "t"}
        p = measure.build_payload(cfg, "2026-11-23T10:00:00+00:00", 13.1,
                                  values, temp, temp_d, faults)
        self.assertEqual(sorted(k for k in p if k not in
                                ("boj", "namn", "t")),
                         ["batt", "orp", "ph", "temp", "temp_d", "turb"])
        # The two simulated offsets differ by 0.25 C. The turbidity probe's
        # register counts tenths, so rounding can move the gap by 0.05.
        self.assertAlmostEqual(temp_d, 0.25, delta=0.051)
        self.assertEqual(measure.urgent(dict(p, ph=9.4),
                                        {"ph": {"low": 6.0, "high": 9.0}}),
                         ["ph 9.4 over 9.0"])


class FakeWLAN:
    """The ESP32 radio: connect() on top of a running attempt is an error."""
    def __init__(self):
        self.trying = False
        self.broken = False

    def active(self, on=None):
        if on is False:
            self.trying = self.broken = False

    def isconnected(self):
        return False

    def disconnect(self):
        self.trying = False

    def connect(self, ssid, password):
        if self.trying or self.broken:
            raise OSError("Wifi Internal State Error")
        self.trying = True


class Wifi(unittest.TestCase):
    CFG = {"wifi": {"ssid": "x", "password": "y"}}

    def setUp(self):
        import types
        self.radio = FakeWLAN()
        sys.modules["network"] = types.SimpleNamespace(
            WLAN=lambda _: self.radio, STA_IF=0)
        self.addCleanup(sys.modules.pop, "network")

    def test_second_attempt_does_not_raise(self):
        import net
        self.assertFalse(net.wifi(self.CFG, timeout_s=0))
        self.assertFalse(net.wifi(self.CFG, timeout_s=0))

    def test_chip_error_means_not_connected_and_resets_the_radio(self):
        import net
        self.radio.broken = True
        self.assertFalse(net.wifi(self.CFG, timeout_s=0))
        self.assertFalse(self.radio.broken)


class PowerMonitor(unittest.TestCase):
    """The INA260 (power.py). Register values from the datasheet's scale:
    1.25 mA and 1.25 mV per bit."""

    def test_current_and_voltage(self):
        import power
        self.assertEqual(power.decode_current_ma(46), 57.5)      # 2026-12-16
        self.assertEqual(power.decode_voltage_v(9712), 12.14)

    def test_reverse_current_is_negative(self):
        import power
        self.assertEqual(power.decode_current_ma(0xFFFF), -1.25)

    def test_fields_in_payload(self):
        import power
        p = power.add_to_payload({"ph": 7.9}, (12.15, 56.3), (12.09, 84.0))
        self.assertEqual(p, {"ph": 7.9, "v": 12.09, "ma": 84.0,
                             "ma_vila": 56.3})

    def test_missing_monitor_leaves_payload_alone(self):
        import power
        self.assertEqual(power.add_to_payload({"ph": 7.9}, None, None),
                         {"ph": 7.9})

    def test_monitor_turned_off_in_config(self):
        import power
        self.assertIsNone(power.PowerMonitor({"ina260": None}).read())


class RealTimeClock(unittest.TestCase):
    """The DS3231 (ds3231.py). BCD registers, as in the datasheet."""

    def test_bcd(self):
        import ds3231
        self.assertEqual(ds3231.bcd_to_dec(0x59), 59)
        self.assertEqual(ds3231.dec_to_bcd(59), 0x59)

    def test_time_round_trip(self):
        import ds3231
        tm = (2026, 12, 16, 21, 5, 9, 2)        # a Wednesday, gmtime style
        raw = ds3231.encode_time(tm)
        self.assertEqual(raw, bytes([0x09, 0x05, 0x21, 3, 0x16, 0x12, 0x26]))
        self.assertEqual(ds3231.decode_time(raw), tm)

    def test_lost_time_is_not_plausible(self):
        import ds3231
        # After a dead coin cell the chip restarts at 2000-01-01.
        tm = ds3231.decode_time(bytes([0, 0, 0, 1, 1, 1, 0]))
        self.assertFalse(ds3231.plausible(tm))

    def test_alarm_ignores_hour_and_day(self):
        import ds3231
        self.assertEqual(ds3231.encode_alarm1(30), bytes([0, 0x30, 0x80, 0x80]))

    def test_clock_turned_off_in_config(self):
        import ds3231
        clock = ds3231.DS3231({"ds3231": None})
        self.assertIsNone(clock.read())
        self.assertFalse(clock.to_system())
        self.assertFalse(clock.set_alarm(0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
