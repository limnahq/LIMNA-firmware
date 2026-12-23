"""
LIMNA firmware - the buoy's own power use, from an INA260 power monitor.

Task 10 on the team board: the energy budget (solar panel and battery size)
must be counted on measured current, not datasheet limits. The INA260 sits
on the 12 V supply, before the DC converter, so it sees the whole buoy:
the board, the radio and the sensors.

Wiring: I2C address 0x40, SDA on GPIO 8, SCL on GPIO 9.

Each measurement gets three new payload fields:

    v        supply voltage, V
    ma_vila  current while the board waited for this cycle, mA
             (WiFi on, web page listening, sensors powered -- no MOSFET yet)
    ma       current during the measurement, sensors warm, mA

A missing or broken INA260 must not stop a measurement (EL-03): the fields
are simply left out, as for a sensor that does not answer.

Measured 2026-12-16 by hand, without USB: 12.1 V, about 57 mA at rest,
peaks of 93 mA (board #165).
"""

INA260_ADDR = 0x40
REG_CURRENT = 0x01      # signed, 1.25 mA per bit
REG_VOLTAGE = 0x02      # 1.25 mV per bit


def decode_current_ma(raw):
    """Current register -> mA. Two's complement: negative is reverse flow."""
    if raw >= 0x8000:
        raw -= 0x10000
    return raw * 1.25


def decode_voltage_v(raw):
    """Bus voltage register -> V."""
    return raw * 1.25 / 1000


def average(values):
    return sum(values) / len(values)


def add_to_payload(payload, rest, during):
    """Put v, ma_vila and ma in the payload. rest/during: read() or None.

    The voltage is taken from the measurement, when the buoy works hardest
    and the supply sags the most.
    """
    if during is not None:
        payload["v"], payload["ma"] = during
    elif rest is not None:
        payload["v"] = rest[0]
    if rest is not None:
        payload["ma_vila"] = rest[1]
    return payload


class PowerMonitor:
    """Reads the INA260. Every method returns None when it cannot."""

    def __init__(self, cfg):
        self.i2c = None
        pins = cfg.get("ina260")
        if not pins:
            return                      # turned off in config.json
        try:
            from machine import I2C, Pin
            i2c = I2C(0, sda=Pin(pins["sda"]), scl=Pin(pins["scl"]))
            if INA260_ADDR in i2c.scan():
                self.i2c = i2c
                print("  [strom]    INA260 hittad pa 0x40")
            else:
                print("  [strom]    ingen INA260 pa 0x40 -- ingen strommatning")
        except Exception as exc:
            print("  [strom]    I2C gar inte att starta:", exc)

    def _register(self, reg):
        return int.from_bytes(self.i2c.readfrom_mem(INA260_ADDR, reg, 2), "big")

    def read(self, samples=5, gap_ms=100):
        """Average of a few readings: (volt, milliamps), or None.

        The current jumps when the radio sends (57 -> 93 mA on 2026-12-16),
        so one reading can land on a peak. An average over half a second
        gives a fairer number for the energy budget.
        """
        if self.i2c is None:
            return None
        import time
        volts, amps = [], []
        try:
            for _ in range(samples):
                volts.append(decode_voltage_v(self._register(REG_VOLTAGE)))
                amps.append(decode_current_ma(self._register(REG_CURRENT)))
                time.sleep_ms(gap_ms)
        except Exception as exc:
            print("  [strom]    INA260 svarade inte:", exc)
            return None
        return round(average(volts), 2), round(average(amps), 1)
