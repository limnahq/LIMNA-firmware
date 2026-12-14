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


COMMANDS = {"port": cmd_port, "backup": cmd_backup, "flash": cmd_flash,
            "kopiera": cmd_kopiera, "config": cmd_config, "scan": cmd_scan,
            "adress": cmd_adress, "las": cmd_las, "logg": cmd_logg,
            "natt": cmd_natt, "hamta": cmd_hamta}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        raise SystemExit("Valj ett kommando: " + ", ".join(COMMANDS))
    COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nAvbrutet.")
        sys.exit(1)
