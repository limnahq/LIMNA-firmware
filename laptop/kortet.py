#!/usr/bin/env python3
"""
LIMNA - everything the laptop does with the ESP32 board, over its USB cable.

    python kortet.py port       is the board connected, and on which port
    python kortet.py backup     copy the board's whole flash to a file
    python kortet.py flash      ERASE the board and install MicroPython
    python kortet.py kopiera    copy the firmware and the sensor profile
    python kortet.py config     ask for WiFi, write config.json on the board
    python kortet.py scan       which sensors answer on the RS485 bus
    python kortet.py adress     move the turbidity probe to its address
    python kortet.py las        read both sensors, no WiFi needed
    python kortet.py logg       restart the board and show what it prints
    python kortet.py natt       offline mode: measure every N s, store only
    python kortet.py hamta      fetch the stored measurements as a CSV file
    python kortet.py webrepl    once, over USB: password for WiFi updates
    python kortet.py wifi [ip]  copy the firmware OVER WIFI, no cable needed
    python kortet.py ina [ip]   read the INA260 power monitor over WiFi

Run them in that order the first time. Nothing on the board is changed by
port, backup, scan, las or logg -- except that they interrupt or restart the
program running there. flash and adress ask before they write.

The WiFi password is typed in here and stored only on the board. The register
numbers come from delad/sensor_profiles.py, as everywhere else.

Requires:  pip install mpremote esptool
"""

import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# The build firmware/README.md names. The checksum is of the file downloaded
# from micropython.org 2026-11-30, so a damaged download is never flashed.
MP_NAME = "ESP32_GENERIC_S3-SPIRAM_OCT-20260824-v1.29.0.bin"
MP_URL = "https://micropython.org/resources/firmware/" + MP_NAME
MP_SHA256 = "ab24eadfe3ef0e6ee38834d730e648def7cd82f3fa51ee0bbc59c29a6e1bd176"

FLASH_BYTES = 32 * 1024 * 1024


# ---------------------------------------------------------------------------
# CODE THAT RUNS ON THE BOARD
# ---------------------------------------------------------------------------
# Sent over USB and run once. Nothing is stored on the board.

BOARD_START = """
import sensor_profiles as sp
from modbus import RTUBus, ModbusError
profile = sp.load_profile("limna-damm-2026")
bus = RTUBus(sp.serial_settings(profile), {})
"""

# One line per address: "SVAR <address> <ok|fel|tyst>". "fel" means that
# something answered but not properly: two sensors on one address, a sensor of
# another kind, or noise.
BOARD_SCAN = BOARD_START + """
def ask(unit, register):
    result = "tyst"
    for _ in range(3):
        try:
            bus.read(unit, register)
            return "ok"
        except ModbusError:
            result = "fel"
        except OSError:
            pass
    return result

turb = [s for s in sp.addressing_specs(profile) if s["key"] == "turb"][0]
for unit in sorted(set(turb["factory_candidates"] + [turb["unit"]])):
    print("SVAR", unit, ask(unit, turb["value_addr"]))
"""

BOARD_WRITE = BOARD_START + """
turb = [s for s in sp.addressing_specs(profile) if s["key"] == "turb"][0]
bus.write(FROM_ADDRESS, turb["address_register"], turb["unit"])
print("SKRIVET")
"""

BOARD_READ = BOARD_START + """
import measure, time
for _ in range(10):
    for s in sp.value_specs(profile):
        value, fault = measure.sample(bus, s)
        print(s["label"], value, fault or "")
    print("temperatur och spridning",
          measure.thermometers(bus, sp.temp_specs(profile),
                               sp.temp_primary_unit(profile)))
    print()
    time.sleep(2)
"""

# Every stored measurement, then the board's clock, read last so that it is
# as close as possible to the laptop's clock read right after.
BOARD_FETCH = """
import os, time
for name in sorted(os.listdir("matningar")):
    if name.endswith(".jsonl"):
        with open("matningar/" + name) as fh:
            for line in fh:
                if line.strip():
                    print("RAD", line.strip())
print("KLOCKA", "%04d-%02d-%02dT%02d:%02d:%02d" % time.gmtime()[:6])
"""


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

def board_files():
    """The files "make esp32" copies, read from the Makefile itself.

    A list of its own here would be one more thing to keep in step: a new
    firmware file would reach the board from a Mac but not from Windows.
    """
    with open(os.path.join(ROOT, "Makefile"), encoding="utf-8") as fh:
        recipe = fh.read().split("\nesp32:\n")[1]
    files = re.findall(r"(?:delad|firmware)/\w+\.py", recipe)
    if "firmware/main.py" not in files:
        raise SystemExit("Hittar inte fillistan under esp32: i Makefile.")
    return files


def find_port():
    """The board's own USB port. Its number can change when MicroPython runs."""
    from serial.tools import list_ports
    ports = [p.device for p in list_ports.comports() if p.vid == 0x303A]
    if len(ports) == 1:
        return ports[0]
    if not ports:
        raise SystemExit("Hittar inget ESP32-kort. Sitter USB-kabeln i?")
    raise SystemExit("Flera kort ar inkopplade: %s. Koppla ur alla utom ett."
                     % ", ".join(ports))


def run(module, *args, capture=False):
    """Run mpremote or esptool with the same Python as this script."""
    command = [sys.executable, "-m", module] + list(args)
    done = subprocess.run(command, text=True, encoding="utf-8",
                          errors="replace",
                          stdout=subprocess.PIPE if capture else None)
    if done.returncode != 0:
        if capture and done.stdout:
            print(done.stdout)
        raise SystemExit("%s misslyckades, se texten ovan." % module)
    return done.stdout


def mpremote(*args, capture=False):
    return run("mpremote", "connect", find_port(), *args, capture=capture)


def on_board(code, capture=False):
    return mpremote("exec", code, capture=capture)


def confirm(question, word):
    answer = input("%s\nSkriv %s for att fortsatta: " % (question, word))
    if answer.strip().lower() != word:
        raise SystemExit("Avbrutet. Ingenting skrevs.")


def parse_scan(text):
    """The SVAR lines as {address: "ok" / "fel" / "tyst"}."""
    found = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "SVAR":
            found[int(parts[1])] = parts[2]
    if not found:
        raise SystemExit("Kortet svarade inte som vantat:\n" + text)
    return found


def choose_address(found, target):
    """Which address to move FROM. None if the sensor already is in place.

    Writes nothing unless exactly one address answered, and answered cleanly.
    """
    answering = [a for a in found if found[a] != "tyst"]
    if not answering:
        raise SystemExit("Ingen givare svarar. Kontrollera 12 V, GND och att "
                         "A och B inte ar omkastade.")
    if len(answering) > 1:
        raise SystemExit("Flera adresser svarar (%s). Koppla ur pH-givaren."
                         % ", ".join(str(a) for a in answering))
    address = answering[0]
    if found[address] == "fel":
        raise SystemExit("Adress %d svarar, men inte som grumlighetsgivaren. "
                         "Ar pH-givaren inkopplad?" % address)
    return None if address == target else address


# ---------------------------------------------------------------------------
# COMMANDS
# ---------------------------------------------------------------------------

def cmd_port():
    print("Kortet sitter pa", find_port())


def cmd_backup():
    folder = os.path.join(os.path.expanduser("~"), "Documents", "LIMNA-backup")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("esp32-%Y%m%d-%H%M%S.bin"))
    print("Laser hela flashminnet, tar flera minuter.")
    run("esptool", "--port", find_port(), "--chip", "esp32s3",
        "read-flash", "0", str(FLASH_BYTES), path)
    size = os.path.getsize(path)
    if size != FLASH_BYTES:
        raise SystemExit("Kopian ar ofullstandig (%d byte): %s" % (size, path))
    print("Sparad:", path)
    print("OBS: filen kan innehalla WiFi-losenord. Dela den inte.")


def cmd_flash():
    port = find_port()
    confirm("HELA KORTET PA %s RADERAS, aven programmet som ligger dar nu.\n"
            "Kor 'backup' forst om du vill kunna lagga tillbaka det." % port,
            "radera")
    path = os.path.join(tempfile.gettempdir(), MP_NAME)
    print("Hamtar", MP_URL)
    urllib.request.urlretrieve(MP_URL, path)
    with open(path, "rb") as fh:
        if hashlib.sha256(fh.read()).hexdigest() != MP_SHA256:
            raise SystemExit("Filen har fel kontrollsumma. Kortet ar ororat.")
    run("esptool", "--port", port, "--chip", "esp32s3", "erase-flash")
    time.sleep(3)
    run("esptool", "--port", find_port(), "--chip", "esp32s3",
        "--baud", "460800", "write-flash", "0", path)
    print("Klart. Tryck pa RESET och vanta nagra sekunder.")


def cmd_kopiera():
    paths = [os.path.join(ROOT, *name.split("/")) for name in board_files()]
    mpremote("cp", *(paths + [":"]))
    print("Firmwaren ar kopierad.")


def cmd_config():
    print("WiFi maste vara ett vanligt WPA2-nat pa 2,4 GHz, t.ex. mobilens "
          "hotspot.")
    ssid = input("Natets namn: ").strip()
    password = getpass.getpass("Losenord (syns inte): ")
    host = input("MQTT-mottagarens IP (Enter = ingen, data buffras): ").strip()
    interval = input("Matintervall i sekunder (Enter = 60): ").strip()
    interval = int(interval) if interval else 60
    config = {
        "buoy_id": "LIMNA-ESP32", "buoy_name": "ESP32 testkort",
        "bus": "rtu",
        "measure_interval_s": interval,
        "wifi": {"ssid": ssid, "password": password},
        # Without a receiver the board is pointed at itself: the send fails at
        # once and the measurement stays in the buffer.
        "mqtt": {"host": host or "127.0.0.1", "port": 1883,
                 "topic": "limna/LIMNA-ESP32/measurements"},
    }
    if interval < 30:
        # The 30 s warm-up does not fit in a shorter interval. That is only
        # honest while the sensors have power all the time, which they do
        # until the rail MOSFET is fitted (step 4).
        config["warmup_s"] = 2
        print("OBS: uppvarmningen sanks fran 30 till 2 s. Det gar bara sa "
              "lange givarna har 12 V hela tiden, som nu utan MOSFET.")
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "config.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(config, fh)
        mpremote("cp", path, ":config.json")
    finally:
        if os.path.exists(path):
            os.remove(path)             # the password stays only on the board
        os.rmdir(folder)
    print("config.json ligger pa kortet. Bussen ar 'rtu', alltsa riktig.")


def cmd_scan():
    print(on_board(BOARD_SCAN, capture=True))
    print("ok   = grumlighetsgivaren svarar")
    print("fel  = en annan givare, flera givare, eller bara storningar pa "
          "en bussledning som inte ar inkopplad")
    print("tyst = inget svar")


def cmd_adress():
    target = 2
    print("Bara grumlighetsgivaren far vara inkopplad pa A och B.")
    source = choose_address(parse_scan(on_board(BOARD_SCAN, capture=True)),
                            target)
    if source is None:
        print("Grumlighetsgivaren star redan pa adress %d." % target)
        return
    print("Grumlighetsgivaren svarar pa adress %d. SKRIV UPP DET: manualen "
          "ar motsagelsefull." % source)
    confirm("Flytta %d -> %d. Ar pH-givarens A och B urkopplade?"
            % (source, target), "ja")
    on_board(BOARD_WRITE.replace("FROM_ADDRESS", str(source)))
    after = parse_scan(on_board(BOARD_SCAN, capture=True))
    if after[target] == "ok" and after[source] == "tyst":
        print("Klart. Givaren star pa adress %d." % target)
    else:
        print("Inte bekraftat: %s. Bryt 12 V, sla pa och kor scan." % after)


def cmd_las():
    on_board(BOARD_READ)


START_FILE = os.path.join(os.path.expanduser("~"), "Documents", "LIMNA-data",
                          "natt-start.json")


def fix_times(rows, start):
    """Give offline measurements their real time. Returns (rows, lost).

    Offline, the board sets its clock to 2000-01-01 00:00:00 at power-on, and
    `start` is the real time of that power-on, noted by "natt" when the USB
    cable was pulled. So 2000-01-01 + X becomes start + X.

    That holds only until the board loses power. If it restarted in the night
    (a powerbank that switched off, or the move to the laptop in the morning),
    its clock started again from 2000 and the times jump backwards. Rows after
    the first such jump cannot be placed: they get no time, and `lost` says
    how many. Rows that already have a real time (year 2025 or later) are kept.
    """
    from datetime import datetime, timezone
    zero = datetime(2000, 1, 1, tzinfo=timezone.utc)
    lost, previous, restarted = 0, None, False
    for r in rows:
        t = r["_t"]
        if t.year >= 2025:
            continue
        if previous is not None and t < previous:
            restarted = True
        previous = t
        if restarted or start is None:
            r["_t"] = None
            lost += 1
        else:
            r["_t"] = start + (t - zero)
    return rows, lost


def parse_time(text):
    from datetime import datetime, timezone
    return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=timezone.utc)


def write_csv(rows, path, utc_offset_h=1):
    """Semicolons and decimal commas, so a Swedish Excel opens it as is."""
    from datetime import timedelta
    fields = ("ph", "orp", "turb", "temp", "temp_d")

    def number(v):
        return "" if v is None else str(v).replace(".", ",")

    with open(path, "w", encoding="utf-8-sig") as fh:
        fh.write("tid (UTC%+d);ph;orp_mV;grumlighet_NTU;temp_C;"
                 "temp_skillnad_C;fel\n" % utc_offset_h)
        for r in rows:
            t = r["_t"]
            when = ("okand (kortet startade om)" if t is None else
                    (t + timedelta(hours=utc_offset_h)).strftime(
                        "%Y-%m-%d %H:%M:%S"))
            fel = " ".join("%s=%s" % kv for kv in sorted(r.get("fel", {}).items()))
            fh.write(";".join([when] + [number(r.get(f)) for f in fields]
                              + [fel]) + "\n")


def cmd_hamta():
    from datetime import datetime, timezone
    print("Hamtar matningarna. Programmet pa kortet stannar, men kortet "
          "startar inte om.")
    text = on_board(BOARD_FETCH, capture=True)
    rows = []
    for line in text.splitlines():
        if line.startswith("RAD "):
            try:
                r = json.loads(line[4:])
                r["_t"] = parse_time(r["t"])
                rows.append(r)
            except (ValueError, KeyError):
                print("Hoppar over en trasig rad:", line[:80])
    if "KLOCKA" not in text:
        raise SystemExit("Kortet svarade inte som vantat:\n" + text)
    start = None
    if os.path.exists(START_FILE):
        with open(START_FILE, encoding="utf-8") as fh:
            start = datetime.fromisoformat(json.load(fh)["start_utc"])
        print("Nattens start:", start.strftime("%Y-%m-%d %H:%M:%S"), "UTC")
    rows, lost = fix_times(rows, start)
    folder = os.path.join(os.path.expanduser("~"), "Documents", "LIMNA-data")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("limna-%Y%m%d-%H%M%S.csv"))
    write_csv(rows, path)
    print("%d matningar sparade i %s" % (len(rows), path))
    timed = [r["_t"] for r in rows if r["_t"] is not None]
    if timed:
        print("Fran %s till %s (UTC)" % (min(timed).strftime("%Y-%m-%d %H:%M"),
                                         max(timed).strftime("%Y-%m-%d %H:%M")))
    if lost:
        print("OBS: %d matningar fick ingen tid. Kortet har tappat strommen "
              "och startat om, och de kom efter omstarten." % lost)
    print("Kortet star stilla nu. Starta det igen med 'logg' eller genom att "
          "dra ur och satta i stromen.")


BOARD_CLEAR = """
import os
for name in os.listdir("matningar"):
    os.remove("matningar/" + name)
print("RENSAD")
"""


def cmd_natt():
    """Offline mode: no network, measure every N seconds, store on the board."""
    answer = input("Matintervall i sekunder (Enter = 300, alltsa 5 minuter): ")
    interval = int(answer.strip()) if answer.strip() else 300
    print("\nForst sparas det som redan ligger pa kortet, sa att nattens "
          "matningar borjar i en tom buffert.")
    cmd_hamta()
    confirm("\nMatningarna pa kortet raderas nu (de ar sparade i filen ovan).",
            "ja")
    on_board(BOARD_CLEAR, capture=True)
    config = {
        "buoy_id": "LIMNA-ESP32", "buoy_name": "ESP32 testkort",
        "bus": "rtu", "offline": True,
        "measure_interval_s": interval,
        "warmup_s": min(30, max(2, interval - 10)),
    }
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "config.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(config, fh)
        mpremote("cp", path, ":config.json")
    finally:
        os.remove(path)
        os.rmdir(folder)
    from datetime import datetime, timezone
    print("\nNattlaget ar installt: matning var %d s, inget natverk." % interval)
    print("\nDRA UR USB-KABELN NU och satt den DIREKT i powerbanken.")
    print("Tiden noteras nar datorn marker att kortet ar borta.")
    while True:
        from serial.tools import list_ports
        if not [p for p in list_ports.comports() if p.vid == 0x303A]:
            break
        time.sleep(0.2)
    start = datetime.now(timezone.utc)
    os.makedirs(os.path.dirname(START_FILE), exist_ok=True)
    with open(START_FILE, "w", encoding="utf-8") as fh:
        json.dump({"start_utc": start.isoformat()}, fh)
    print("Start noterad: %s UTC. Satt i powerbanken nu." %
          start.strftime("%H:%M:%S"))
    print("\nI morgon: koppla in i datorn och kor 'hamta'.")


def cmd_logg():
    print("Ctrl-] eller Ctrl-X avslutar.")
    mpremote("reset")
    time.sleep(3)
    mpremote("repl")


# ---------------------------------------------------------------------------
# OVER WIFI (WebREPL)
# ---------------------------------------------------------------------------
# WebREPL is MicroPython's prompt over a websocket on port 8266. This is the
# same protocol as MicroPython's own webrepl_cli.py, written out with the
# standard library only, so no new package is needed:
#   - text frames carry the prompt, as if typed on the keyboard
#   - a binary frame starting with "WA" asks the board to write a file,
#     the file follows in binary frames, and the board answers "WB" + 0 = ok

WEBREPL_PORT = 8266
WEBREPL_PUT_FILE = 1
CTRL_C = "\x03"


class WebRepl:
    def __init__(self, host, password):
        import socket
        try:
            self.sock = socket.create_connection((host, WEBREPL_PORT),
                                                 timeout=10)
        except OSError as exc:
            raise SystemExit(
                "Nar inte kortet pa %s port %d: %s\n"
                "Ar datorn och kortet pa samma WiFi, och har 'kortet.py "
                "webrepl' korts?\nGar inte namnet, ge IP-adressen: "
                "python kortet.py wifi 172.20.10.2" % (host, WEBREPL_PORT, exc))
        self.sock.sendall(
            b"GET / HTTP/1.1\r\nHost: limna\r\nConnection: Upgrade\r\n"
            b"Upgrade: websocket\r\nSec-WebSocket-Key: bGltbmEtd2VicmVwbA==\r\n"
            b"\r\n")
        head = b""
        while not head.endswith(b"\r\n\r\n"):     # the HTTP answer, skipped
            byte = self.sock.recv(1)
            if not byte:
                raise SystemExit("Kortet stangde anslutningen direkt.")
            head += byte
        self.read_text_until("Password: ")
        self.send_text(password + "\r")
        answer = self.read_text_until("WebREPL connected", "Access denied")
        if "Access denied" in answer:
            raise SystemExit("Fel losenord. Ingenting andrades pa kortet.")

    # -- websocket frames -------------------------------------------------

    def _exact(self, size):
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise SystemExit("Kortet stangde anslutningen.")
            data += part
        return data

    def _frame(self):
        """One frame from the board: (1 = text / 2 = binary, its bytes)."""
        import struct
        first, size = self._exact(2)
        size &= 0x7F
        if size == 126:
            size = struct.unpack(">H", self._exact(2))[0]
        elif size == 127:
            size = struct.unpack(">Q", self._exact(8))[0]
        return first & 0x0F, self._exact(size)

    def _send(self, opcode, data):
        import struct
        if len(data) < 126:
            head = struct.pack(">BB", 0x80 | opcode, len(data))
        else:
            head = struct.pack(">BBH", 0x80 | opcode, 126, len(data))
        self.sock.sendall(head + data)

    # -- the prompt -------------------------------------------------------

    def send_text(self, text):
        self._send(1, text.encode("utf-8"))

    def read_text_until(self, *endings):
        text = ""
        while not any(e in text for e in endings):
            kind, data = self._frame()
            if kind == 1:
                text += data.decode("utf-8", "replace")
        return text

    def stop_program(self):
        """Ctrl-C, as mpremote does over USB. main.py stops, the prompt waits."""
        self.send_text(CTRL_C)
        time.sleep(0.3)
        self.send_text(CTRL_C)
        time.sleep(0.3)
        # Only the prompt can run this line, so the answer proves that the
        # program has stopped. The echo says 'LIMNA' + '-KLAR', the answer
        # LIMNA-KLAR: only the answer matches.
        self.send_text("print('LIMNA' + '-KLAR')\r")
        try:
            self.read_text_until("\nLIMNA-KLAR")
            self.read_text_until(">>> ")
        except OSError:
            raise SystemExit("Programmet pa kortet stannade inte. Ingenting "
                             "skrevs. Prova igen, eller anvand USB.")

    def restart(self):
        self.send_text("import machine; machine.reset()\r")
        time.sleep(0.5)
        self.sock.close()

    # -- files ------------------------------------------------------------

    def _answer(self):
        while True:
            kind, data = self._frame()
            if kind == 2:
                return data[:2] == b"WB" and data[2:4] == b"\x00\x00"

    def put(self, local_path, board_name):
        import struct
        with open(local_path, "rb") as fh:
            data = fh.read()
        name = board_name.encode("utf-8")
        request = struct.pack("<2sBBQLH64s", b"WA", WEBREPL_PUT_FILE, 0, 0,
                              len(data), len(name), name)
        self._send(2, request[:10])
        self._send(2, request[10:])
        if not self._answer():
            raise SystemExit("Kortet tog inte emot %s." % board_name)
        for start in range(0, len(data), 1024):
            self._send(2, data[start:start + 1024])
        if not self._answer():
            raise SystemExit("%s kom inte fram hel. Kor 'wifi' igen."
                             % board_name)


def cmd_webrepl():
    """Once, over USB: password on the board, and boot.py that starts WebREPL."""
    print("Efter detta kan ny kod skickas over WiFi med 'kortet.py wifi'.")
    print("Losenordet skickas OKRYPTERAT over WiFi. Valj ett som du inte "
          "anvander nagon annanstans.")
    password = getpass.getpass("Nytt WebREPL-losenord, 4-9 tecken (syns inte): ")
    if not 4 <= len(password) <= 9:
        raise SystemExit("Det ska vara 4-9 tecken. Ingenting skrevs.")
    if getpass.getpass("Samma igen: ") != password:
        raise SystemExit("De var olika. Ingenting skrevs.")
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "webrepl_cfg.py")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("PASS = %r\n" % password)
        mpremote("cp", path, ":webrepl_cfg.py",
                 "+", "cp", os.path.join(ROOT, "firmware", "boot.py"),
                 ":boot.py", "+", "reset")
    finally:
        if os.path.exists(path):
            os.remove(path)             # the password stays only on the board
        os.rmdir(folder)
    print("Klart. Kortet startar om och oppnar WebREPL pa port 8266.\n"
          "Nu kan USB-kabeln dras ur. Ny kod skickas med:\n"
          "    python kortet.py wifi              (kortet heter limna.local)\n"
          "    python kortet.py wifi 172.20.10.2  (om namnet inte hittas)")


def cmd_wifi(host="limna.local"):
    """The same files as 'kopiera', but over WiFi."""
    password = getpass.getpass("WebREPL-losenord (syns inte): ")
    print("Ansluter till", host)
    repl = WebRepl(host, password)
    repl.stop_program()
    for name in board_files():
        print("  skickar", name)
        repl.put(os.path.join(ROOT, *name.split("/")), name.split("/")[-1])
    repl.restart()
    print("Firmwaren ar kopierad over WiFi. Kortet startar om.")


# Fabian's check (board #153): the INA260 power monitor at 0x40 on SDA 8 /
# SCL 9, read 20 times. Register 2 = bus voltage, 1 = current (signed),
# 3 = power. One line, because it is typed at the board's prompt.
BOARD_INA = ("from machine import I2C,Pin;import time;"
             "i2c=I2C(0,sda=Pin(8),scl=Pin(9));"
             "print('I2C', [hex(a) for a in i2c.scan()]);"
             "r=lambda a:int.from_bytes(i2c.readfrom_mem(0x40,a,2),'big');"
             "[print('INA', r(2)*1.25/1000, 'V', ((r(1)^0x8000)-0x8000)*1.25,"
             " 'mA', r(3)*10, 'mW') or time.sleep(0.5) for _ in range(20)];"
             "print('INA' + '-KLAR')\r")


def cmd_ina(host="limna.local"):
    """Fabian's INA260 reading over WiFi, so USB does not feed the board."""
    password = getpass.getpass("WebREPL-losenord (syns inte): ")
    repl = WebRepl(host, password)
    repl.stop_program()
    print("Laser INA260 20 ganger (ca 10 s)...")
    repl.send_text(BOARD_INA)
    try:
        text = repl.read_text_until("\nINA-KLAR", "Error")
    finally:
        repl.restart()                  # the measurements start again
    lines = [l.strip() for l in text.splitlines()
             if l.startswith(("I2C ", "INA ")) or "Error" in l]
    print("\n".join(lines))
    print("Kortet startar om och mater igen.")


COMMANDS = {"port": cmd_port, "backup": cmd_backup, "flash": cmd_flash,
            "kopiera": cmd_kopiera, "config": cmd_config, "scan": cmd_scan,
            "adress": cmd_adress, "las": cmd_las, "logg": cmd_logg,
            "natt": cmd_natt, "hamta": cmd_hamta,
            "webrepl": cmd_webrepl, "wifi": cmd_wifi, "ina": cmd_ina}


def main():
    args = sys.argv[1:]
    # Only "wifi" and "ina" take an argument: the address, if not limna.local.
    ok = (len(args) == 1 and args[0] in COMMANDS) or \
         (len(args) == 2 and args[0] in ("wifi", "ina"))
    if not ok:
        print(__doc__)
        raise SystemExit("Valj ett kommando: " + ", ".join(COMMANDS))
    COMMANDS[args[0]](*args[1:])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nAvbrutet.")
        sys.exit(1)
