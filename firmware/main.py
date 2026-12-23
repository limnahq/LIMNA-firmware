"""
LIMNA firmware - the measurement cycle. MicroPython runs this file at power-on.

The order is the one in firmware/README.md, and it is a requirement, not a
style:

    rail on  ->  wait out the warm-up  ->  read the sensors  ->  rail off
    ->  timestamp  ->  write to the buffer  ->  send if it is time  ->  sleep

The measurement goes to the buffer BEFORE any attempt to send it (K-03). A
sensor that does not answer must not stop the others (EL-03). A fault in one
cycle must not stop the next (EL-05).

laptop/poller.py is the reference for every rule here.

NOT YET IN THIS VERSION (later steps in firmware/README.md):
    deep sleep and RTC memory   step 4 -- the board stays awake for now
    battery ADC, MOSFET, WDT    step 4 -- batt is a fixed number from config
                                (the INA260 in power.py measures the supply
                                 voltage and current: v, ma_vila, ma)
    stuck-value check           needs RTC memory to survive deep sleep
    DS3231 alarm wake-up        step 4 -- ds3231.py can set it, nothing does
    eco mode (F-02)             follows with the battery ADC

Stop it from the laptop with Ctrl+C (mpremote does this when it connects).
"""

import json
import sys
import time

import sensor_profiles
from buffer import Buffer
import measure
import net
from led import Led
from power import PowerMonitor, add_to_payload
from ds3231 import DS3231

DEFAULTS = {
    "buoy_id": "LIMNA-ESP32",
    "buoy_name": "ESP32 testkort",
    "bus": "fake",                     # "fake" until the RS485 bus is wired up
    "measure_interval_s": 60,
    "send_interval_s": 120,
    "send_budget_s": 20,               # start no new batch after this long
    "warmup_s": 30,
    "retries": 3,
    "reads_per_measurement": 3,
    "battery_v": 13.1,                 # no ADC yet (step 4)
    "utc_offset_h": 1,                 # only the simulated pond's daylight
    "pins": {"uart": 1, "tx": 17, "rx": 18, "de": 16, "re": 15},
    # INA260 power monitor on the 12 V supply (task 10). null turns it off.
    "ina260": {"sda": 8, "scl": 9},
    # DS3231 real-time clock on the same I2C bus, SQW alarm on GPIO 4
    # (step 3). Keeps the time without network. null turns it off.
    "ds3231": {"sda": 8, "scl": 9, "sqw": 4},
    "led": True,                       # colour cycle while waiting
    "web": True,                       # test page for a phone, see web.py
    # No network at all: measure and store only, with the clock counted from
    # power-on (it starts at 2000-01-01). "kortet.py hamta" turns those times
    # into real ones afterwards, as long as the board has not restarted.
    "offline": False,
    "hostname": "limna",               # the page is at http://limna.local
    # The same placeholders as laptop/poller.py. Set with the farmer.
    "alarm_limits": {"ph": {"low": 6.0, "high": 9.0},
                     "turb": {"low": None, "high": 50.0},
                     "batt": {"low": 12.4, "high": None}},
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open("config.json") as fh:
            cfg.update(json.load(fh))
    except (OSError, ValueError) as exc:
        print("config.json saknas eller ar trasig:", exc)
    for key in ("wifi", "mqtt"):
        if key not in cfg:
            print("VARNING: '%s' saknas i config.json -- inget skickas" % key)
    return cfg


def make_bus(cfg, profile, specs, temps):
    if cfg["bus"] == "rtu":
        from modbus import RTUBus
        return RTUBus(sensor_profiles.serial_settings(profile), cfg["pins"])
    from fakebus import FakeBus
    return FakeBus(profile, specs, temps, utc_offset_h=cfg["utc_offset_h"])


def measure_cycle(cfg, bus, specs, temps, primary, power=None, rest=None):
    """One measurement: power, warm-up, read, cut. Returns the payload or None.

    power: the INA260 (power.py) or None. rest: its reading taken before this
    cycle began, while the board waited.
    """
    values, faults = {}, {}
    during = None
    bus.power_on()
    try:
        # Never shorter than the slowest sensor: a short warm-up gives values
        # that look plausible and are wrong -- which is what the simulation
        # is there to show.
        warm = cfg["warmup_s"]
        print("  [vantar]   %g s uppvarmning" % warm)
        time.sleep(warm)
        # The sensors are warm and powered: the current the buoy draws while
        # it measures.
        if power:
            during = power.read()
            if during:
                print("  [strom]    %.2f V  %.1f mA under matning" % during)
        for spec in specs:
            value, fault = measure.sample(bus, spec, cfg["reads_per_measurement"],
                                          cfg["retries"])
            if fault:
                faults[spec["key"]] = fault
            if value is not None:
                values[spec["key"]] = value
            print("    %-12s %s%s" % (spec["label"], value,
                                      "  <- " + fault if fault else ""))
        temp, temp_d, t_faults = measure.thermometers(bus, temps, primary,
                                                      cfg["retries"])
        faults.update(t_faults)
        print("    %-12s %s   spridning %s" % ("temperatur", temp, temp_d))
    finally:
        bus.power_off()                 # EL-05: never leave the rail on

    if not values and temp is None:
        print("  INGEN givare svarade. Ingen matning sparas.")
        return None
    t = measure.iso_utc(time.gmtime())
    payload = measure.build_payload(cfg, t, cfg["battery_v"], values, temp,
                                    temp_d, faults)
    return add_to_payload(payload, rest, during)


NTP_EVERY_S = 24 * 3600


def sync_clocks(cfg, clock):
    """NTP -> the ESP32's clock -> the DS3231. True if NTP answered."""
    if net.wifi(cfg) and net.sync_clock():
        clock.from_system()
        return True
    return False


def flush(buf, cfg):
    """Send what is waiting. Only confirmed lines are marked as sent.

    Fifty lines at a time, and more batches as long as every line is
    confirmed and there is time left. With one batch per window, the queue
    from a long outage took days to empty.
    """
    entries = buf.unsent()
    if not entries:
        return 0
    if not net.wifi(cfg):
        return 0
    total = 0
    started = time.time()
    while entries:
        confirmed = net.send([line for _, _, line in entries], cfg)
        buf.mark_sent(entries[:confirmed])
        total += confirmed
        if (confirmed < len(entries)
                or time.time() - started >= cfg["send_budget_s"]):
            break
        entries = buf.unsent()
    print("  [sandning] %d skickade, %d vantar" % (total, buf.pending()))
    return total


def main():
    cfg = load_config()
    sensor_profiles.use_config("config.json")
    profile = sensor_profiles.load_profile()
    specs = sensor_profiles.value_specs(profile)
    temps = sensor_profiles.temp_specs(profile)
    primary = sensor_profiles.temp_primary_unit(profile)
    bus = make_bus(cfg, profile, specs, temps)
    buf = Buffer()
    led = Led(enabled=cfg["led"])
    power = PowerMonitor(cfg)
    clock = DS3231(cfg)
    # The DS3231 first: it has the time even when the network does not.
    clock.to_system()
    offline = cfg["offline"]
    page = None
    if cfg["web"] and not offline:
        from web import WebPage
        page = WebPage(cfg)

    print("LIMNA firmware")
    print("  Boj           %s  %s" % (cfg["buoy_id"], cfg["buoy_name"]))
    print("  Profil        %s, %d matvarden" % (profile["id"], len(specs)))
    print("  Buss          %s" % cfg["bus"])
    print("  Intervall     matning %d s, sandning %d s" %
          (cfg["measure_interval_s"], cfg["send_interval_s"]))
    try:
        print("  Buffert       %d vantar" % buf.pending())
    except Exception as exc:
        # A damaged file must not keep the buoy from measuring (EL-05).
        print("  Buffert       gar inte att lasa:", exc)

    if offline:
        if not net.clock_valid():
            # No DS3231 time either. Start the count at a known point, so that power-on is exactly
            # 2000-01-01 00:00:00 whatever the chip happened to start at.
            import machine
            machine.RTC().datetime((2000, 1, 1, 5, 0, 0, 0, 0))
        print("  OFFLINE       inget natverk, klockan %s" %
              measure.iso_utc(time.gmtime()))
    else:
        net.wifi(cfg)
    # Correct the DS3231 from NTP now and then once a day (it drifts a
    # minute or so a year). Offline there is no NTP: the DS3231 rules.
    last_ntp = time.time() if not offline and sync_clocks(cfg, clock) else None
    last_send = 0
    while True:
        started = time.time()
        try:
            # The timestamp is set here, on the buoy, so it must be right.
            # Without a clock there is no honest timestamp to give -- except
            # offline, where the time since power-on is honest and is turned
            # into real time afterwards by "kortet.py hamta".
            if not offline and not net.clock_valid():
                if not sync_clocks(cfg, clock):
                    print("  Ingen giltig klocka -- vantar med att mata.")
                    time.sleep(10)
                    continue
                last_ntp = time.time()
            elif not offline and (last_ntp is None or
                                  time.time() - last_ntp >= NTP_EVERY_S):
                if sync_clocks(cfg, clock):
                    last_ntp = time.time()
            print("MATNING", measure.iso_utc(time.gmtime()))
            # Read before the cycle starts: what the board drew while it
            # waited (WiFi on, web page listening).
            rest = power.read()
            if rest:
                print("  [strom]    %.2f V  %.1f mA i vila" % rest)
            payload = measure_cycle(cfg, bus, specs, temps, primary,
                                    power, rest)
            if payload:
                buf.store(payload)              # to disk FIRST (K-03)
                if page:
                    page.add(payload)
                reasons = measure.urgent(payload, cfg["alarm_limits"])
                for r in reasons:
                    print("  [LARM]     " + r)
                # The window is counted from the START of the cycle that last
                # sent. Counted from when the send finished, two 60 s cycles
                # came to 118 s, the 120 s window was missed by two seconds,
                # and the board sent every third minute instead of every
                # second.
                if offline:
                    print("  [sparad]   offline, inget skickas")
                elif reasons or started - last_send >= cfg["send_interval_s"]:
                    if flush(buf, cfg):
                        last_send = started
                else:
                    print("  [sandning] vantar, %d i bufferten" % buf.pending())
                buf.prune()
        except Exception as exc:
            # EL-05: log it, and try again next cycle.
            print("  OVANTAT FEL:")
            sys.print_exception(exc)
        # Never longer than one interval, even if NTP just moved the clock.
        wait = cfg["measure_interval_s"] - (time.time() - started)
        wait = min(cfg["measure_interval_s"], max(0, wait))
        print("  [sover]    %d s\n" % wait)
        if page:
            page.wait(wait, led)        # answers the phone while waiting
        else:
            led.cycle(wait)             # red, green, blue while waiting


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # EL-05: nothing left to try but a restart. The pause leaves time to
        # stop it with Ctrl+C from the laptop.
        print("PROGRAMMET STANNADE, startar om om 30 s:")
        sys.print_exception(exc)
        time.sleep(30)
        import machine
        machine.reset()
