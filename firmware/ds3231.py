"""
LIMNA firmware - the DS3231 real-time clock (step 3 in firmware/README.md).

The ESP32's own clock starts at 2000-01-01 after every power-on, and only
NTP sets it right -- so without WiFi there was no honest timestamp. The
DS3231 keeps the time on its own coin cell, through power cuts and nights
without network:

    power-on   DS3231 -> the ESP32's clock      (no network needed)
    NTP works  the ESP32's clock -> DS3231      (at start, then once a day)

The DS3231 is kept in UTC, like the timestamps.

Wiring: I2C address 0x68 on the same bus as the INA260 (SDA 8, SCL 9).
SQW goes to GPIO 4: the alarm pulls it low, which can wake the board from
deep sleep (step 4). The alarm functions are here but nothing calls them yet.

A missing DS3231, or one that lost its time (OSF flag: the coin cell ran
out), gives None, and the board falls back to NTP as before (EL-03).
"""

DS3231_ADDR = 0x68
REG_TIME = 0x00         # 7 bytes: s, min, h, weekday, day, month, year
REG_ALARM1 = 0x07       # 4 bytes: s, min, h, day
REG_CONTROL = 0x0E
REG_STATUS = 0x0F
OSF = 0x80              # status: the oscillator stopped, the time is wrong
A1F = 0x01              # status: alarm 1 has fired
INTCN = 0x04            # control: SQW is the alarm output, not a square wave
A1IE = 0x01             # control: alarm 1 pulls SQW low


def bcd_to_dec(b):
    return (b >> 4) * 10 + (b & 0x0F)


def dec_to_bcd(d):
    return ((d // 10) << 4) | (d % 10)


def decode_time(raw):
    """7 time registers -> (year, month, day, hour, min, s, weekday).

    weekday 0 = Monday, as in MicroPython's time.gmtime(). The chip counts
    1-7, so it is stored one higher.
    """
    s = bcd_to_dec(raw[0] & 0x7F)
    mi = bcd_to_dec(raw[1] & 0x7F)
    h = bcd_to_dec(raw[2] & 0x3F)       # 24-hour mode, set by encode_time
    wd = (raw[3] & 0x07) - 1
    d = bcd_to_dec(raw[4] & 0x3F)
    mo = bcd_to_dec(raw[5] & 0x1F)
    y = 2000 + bcd_to_dec(raw[6]) + (100 if raw[5] & 0x80 else 0)
    return (y, mo, d, h, mi, s, max(wd, 0))


def encode_time(tm):
    """time.gmtime() tuple -> 7 time registers (24-hour mode)."""
    y, mo, d, h, mi, s, wd = tm[0], tm[1], tm[2], tm[3], tm[4], tm[5], tm[6]
    return bytes([dec_to_bcd(s), dec_to_bcd(mi), dec_to_bcd(h), wd + 1,
                  dec_to_bcd(d), dec_to_bcd(mo), dec_to_bcd(y - 2000)])


def encode_alarm1(minute, second=0):
    """Alarm 1 registers that fire when minutes and seconds match, once an hour.

    The mask bit (bit 7) is set on hour and day: they are ignored.
    """
    return bytes([dec_to_bcd(second), dec_to_bcd(minute), 0x80, 0x80])


def plausible(tm):
    return tm is not None and 2025 <= tm[0] < 2100 and 1 <= tm[1] <= 12 \
        and 1 <= tm[2] <= 31 and tm[3] < 24 and tm[4] < 60 and tm[5] < 60


class DS3231:
    """Every method returns None or False when it cannot."""

    def __init__(self, cfg):
        self.i2c = None
        pins = cfg.get("ds3231")
        if not pins:
            return                      # turned off in config.json
        try:
            from machine import I2C, Pin
            i2c = I2C(0, sda=Pin(pins["sda"]), scl=Pin(pins["scl"]))
            if DS3231_ADDR in i2c.scan():
                self.i2c = i2c
                print("  [rtc]      DS3231 hittad pa 0x68")
            else:
                print("  [rtc]      ingen DS3231 pa 0x68 -- klockan fran NTP")
        except Exception as exc:
            print("  [rtc]      I2C gar inte att starta:", exc)

    def _read(self, reg, n):
        return self.i2c.readfrom_mem(DS3231_ADDR, reg, n)

    def _write(self, reg, data):
        self.i2c.writeto_mem(DS3231_ADDR, reg, bytes(data))

    def read(self):
        """The DS3231's time as a gmtime-like tuple, or None if it is not
        trustworthy (no chip, oscillator stopped, or a nonsense date)."""
        if self.i2c is None:
            return None
        try:
            if self._read(REG_STATUS, 1)[0] & OSF:
                print("  [rtc]      DS3231 har tappat tiden (OSF) -- vantar pa NTP")
                return None
            tm = decode_time(self._read(REG_TIME, 7))
        except Exception as exc:
            print("  [rtc]      DS3231 svarade inte:", exc)
            return None
        return tm if plausible(tm) else None

    def to_system(self):
        """Set the ESP32's clock from the DS3231. True if it worked."""
        tm = self.read()
        if tm is None:
            return False
        try:
            import machine
            y, mo, d, h, mi, s, wd = tm
            machine.RTC().datetime((y, mo, d, wd, h, mi, s, 0))
        except Exception as exc:
            print("  [rtc]      kunde inte stalla ESP32-klockan:", exc)
            return False
        print("  [rtc]      klockan stalld fran DS3231")
        return True

    def from_system(self):
        """Write the ESP32's clock (just set by NTP) to the DS3231."""
        if self.i2c is None:
            return False
        import time
        tm = time.gmtime()
        if not plausible(tm[:7]):
            return False
        try:
            self._write(REG_TIME, encode_time(tm))
            status = self._read(REG_STATUS, 1)[0]
            self._write(REG_STATUS, [status & ~OSF & 0xFF])   # time is good now
        except Exception as exc:
            print("  [rtc]      DS3231 gick inte att stalla:", exc)
            return False
        print("  [rtc]      DS3231 stalld fran NTP")
        return True

    # --- Alarm on SQW, for deep sleep in step 4. Not called yet. ---

    def set_alarm(self, minute, second=0):
        """Pull SQW (GPIO 4) low at minute:second every hour."""
        if self.i2c is None:
            return False
        try:
            self._write(REG_ALARM1, encode_alarm1(minute, second))
            self.clear_alarm()
            ctrl = self._read(REG_CONTROL, 1)[0]
            self._write(REG_CONTROL, [ctrl | INTCN | A1IE])
        except Exception as exc:
            print("  [rtc]      larmet gick inte att stalla:", exc)
            return False
        return True

    def clear_alarm(self):
        """Let SQW go high again. Must be done after every alarm."""
        if self.i2c is None:
            return False
        try:
            status = self._read(REG_STATUS, 1)[0]
            self._write(REG_STATUS, [status & ~A1F & 0xFF])
        except Exception:
            return False
        return True

    def alarm_off(self):
        if self.i2c is None:
            return False
        try:
            ctrl = self._read(REG_CONTROL, 1)[0]
            self._write(REG_CONTROL, [ctrl & ~A1IE & 0xFF])
            self.clear_alarm()
        except Exception:
            return False
        return True
