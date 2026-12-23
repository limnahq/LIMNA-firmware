"""
LIMNA firmware - Modbus RTU over RS485, written out by hand.

Two function codes are all the buoy needs: 0x03 (read holding registers) and
0x06 (write one register, for changing an address). Doing them here instead
of using a library keeps the frame logic small enough to read, and lets the
part that matters -- building and checking frames -- run as plain Python on
the laptop, where test_firmware.py checks it against the frames printed in
the sensor manuals.

The part that needs hardware is RTUBus at the bottom: a UART and the RSE
pin (DE and RE joined) of the RS485 module. Nothing above it imports machine.
"""


class ModbusError(Exception):
    """The sensor answered, but not with what was asked for."""


def crc16(data):
    """Modbus CRC-16: polynomial 0xA001, start 0xFFFF. Low byte goes first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def _with_crc(body):
    crc = crc16(body)
    return bytes(body) + bytes([crc & 0xFF, crc >> 8])


def read_frame(unit, register, count=1):
    """Request for function 0x03: read `count` registers from `register`."""
    return _with_crc(bytes([unit, 0x03,
                            register >> 8, register & 0xFF,
                            count >> 8, count & 0xFF]))


def write_frame(unit, register, value):
    """Request for function 0x06: write one register. The reply is an echo."""
    return _with_crc(bytes([unit, 0x06,
                            register >> 8, register & 0xFF,
                            value >> 8, value & 0xFF]))


def parse_read_reply(unit, reply, count):
    """Check a 0x03 reply and return its registers as a list of ints.

    Every check here is one a real bus can fail: noise flips a bit (CRC), a
    second sensor on the same address answers over it (CRC again), or the
    sensor says it does not have that register (an exception reply, function
    code with 0x80 set). An exception reply is an error, never a value.
    """
    if len(reply) < 5:
        raise ModbusError("for kort svar (%d byte)" % len(reply))
    if reply[0] != unit:
        raise ModbusError("svar fran adress %d, fragade %d" % (reply[0], unit))
    if reply[1] == 0x83:
        raise ModbusError("givaren svarade med felkod %d" % reply[2])
    if reply[1] != 0x03:
        raise ModbusError("ovantad funktionskod 0x%02X" % reply[1])
    expected = 5 + 2 * count
    if len(reply) < expected or reply[2] != 2 * count:
        raise ModbusError("fel langd pa svaret")
    body, crc = reply[:expected - 2], reply[expected - 2:expected]
    if crc16(body) != crc[0] | (crc[1] << 8):
        raise ModbusError("fel kontrollsumma (CRC)")
    return [(reply[3 + 2 * i] << 8) | reply[4 + 2 * i] for i in range(count)]


def parse_write_reply(request, reply):
    """A 0x06 reply is the request echoed back, byte for byte."""
    if len(reply) >= 3 and reply[1] == 0x86:
        raise ModbusError("givaren vagrade skrivningen, felkod %d" % reply[2])
    if bytes(reply[:8]) != bytes(request):
        raise ModbusError("svaret ar inte ett eko av fragan")


def find_reply(received, request, reply_len):
    """Pick the sensor's reply out of everything the UART received.

    Measured on the real bus 2026-12-09: a few stray bytes arrive in front of
    the reply, mostly the tail of our own request echoed back while the
    RS485 module turns around. Taking the first bytes as the reply then fails
    even though the sensor answered correctly. So look for a frame that
    starts with the sensor's address and has a valid CRC, wherever it is.

    Returns the frame, or None if no valid frame is in `received` yet.
    """
    unit, function = request[0], request[1]
    for start in range(len(received)):
        if received[start] != unit:
            continue
        # A normal reply, or an exception reply (function code + 0x80, 5 bytes)
        for length in (reply_len, 5):
            frame = received[start:start + length]
            if len(frame) < length or len(frame) < 5:
                continue
            if length == 5 and frame[1] != function | 0x80:
                continue
            if length == reply_len and frame[1] != function:
                continue
            if crc16(frame[:-2]) == frame[-2] | (frame[-1] << 8):
                return bytes(frame)
    return None


def reply_start(received, request):
    """What is left once the stray bytes are taken away, or b"" for noise only.

    Used when no valid frame came in time. If something starts with the
    sensor's address and the right function code, a sensor did answer but
    the reply was damaged: hand it on so the error says why. If not, it was
    only noise and the sensor is counted as silent.
    """
    unit, function = request[0], request[1]
    for start in range(len(received) - 1):
        if received[start] == unit and received[start + 1] in (
                function, function | 0x80):
            return bytes(received[start:])
    return b""


class RTUBus:
    """The real bus: UART1 plus the RS485 module's RSE pin.

    RSE is DE and RE joined on the module: high = transmit, low = receive. It
    is wired to the "de" pin (GPIO 16). The "re" pin (GPIO 15) is switched the
    same way but left unconnected; it is only used by a module with separate
    DE and RE pins. Never wire both to RSE: they do not switch at exactly the
    same moment, so for an instant one output would drive against the other.
    Pins come from the "pins" block in config.json, with the defaults from
    firmware/README.md.

    NOT YET TRIED AGAINST HARDWARE -- the RS485 module is here, but the bus
    has not been run with it yet.
    """

    def __init__(self, serie, pins, timeout_ms=200):
        from machine import UART, Pin
        parity = {"N": None, "E": 0, "O": 1}[serie["parity"]]
        self.uart = UART(pins.get("uart", 1), baudrate=serie["baudrate"],
                         bits=serie["bytesize"], parity=parity,
                         stop=serie["stopbits"],
                         tx=pins.get("tx", 17), rx=pins.get("rx", 18))
        self.de = Pin(pins.get("de", 16), Pin.OUT, value=0)   # to RSE
        self.re = Pin(pins.get("re", 15), Pin.OUT, value=0)   # unconnected
        self.timeout_ms = timeout_ms
        # Sensor power. GPIO 5 drives the rail MOSFET from step 4; until it
        # is fitted these two only log.
        self.rail_pin = pins.get("rail")

    def _transfer(self, frame, reply_len):
        import time
        self.uart.read()                       # drop anything left over
        self.de.value(1)
        self.re.value(1)
        self.uart.write(frame)
        self.uart.flush()                      # wait until it is all sent
        self.de.value(0)
        self.re.value(0)
        # Keep reading until a valid reply turns up or time runs out. Stray
        # bytes in front of the reply are skipped, see find_reply().
        received = b""
        start = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), start) <= self.timeout_ms:
            chunk = self.uart.read()
            if chunk:
                received += chunk
                reply = find_reply(received, frame, reply_len)
                if reply:
                    return reply
            else:
                time.sleep_ms(5)
        reply = reply_start(received, frame)
        if not reply:
            raise OSError("svarar inte")
        return reply

    def read(self, unit, register, count=1):
        reply = self._transfer(read_frame(unit, register, count), 5 + 2 * count)
        return parse_read_reply(unit, reply, count)

    def write(self, unit, register, value):
        frame = write_frame(unit, register, value)
        parse_write_reply(frame, self._transfer(frame, 8))

    def power_on(self):
        print("  [strom pa] sensorrail")

    def power_off(self):
        print("  [strom av] sensorrail")
