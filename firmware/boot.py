"""
LIMNA firmware - runs before main.py. Opens WebREPL, so that new code can be
sent to the board over WiFi instead of the USB cable ("kortet.py wifi").

It is kept apart from main.py on purpose, and kept short. If an update breaks
main.py, the board must still be reachable over WiFi to send the fix -- so
nothing here imports the firmware's own files, and every failure is caught.

WebREPL starts only when webrepl_cfg.py is on the board. That file holds the
password and is written by "kortet.py webrepl", never from this repository.
Offline mode ("offline": true in config.json) skips it: no network at all.

WebREPL is not encrypted. Fine on our own hotspot during the prototype, not
for a buoy at a farm (K-02). See firmware/README.md.
"""


def _start_webrepl():
    import json
    import os
    import time
    if "webrepl_cfg.py" not in os.listdir():
        print("  [webrepl]  inte installt -- kor 'kortet.py webrepl'")
        return
    try:
        with open("config.json") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        print("  [webrepl]  config.json saknas -- ingen WiFi")
        return
    if cfg.get("offline") or "wifi" not in cfg:
        return
    import network
    w = network.WLAN(network.STA_IF)
    try:
        network.hostname(cfg.get("hostname", "limna"))   # <hostname>.local
    except Exception:
        pass
    w.active(True)
    if not w.isconnected():
        w.connect(cfg["wifi"]["ssid"], cfg["wifi"]["password"])
        start = time.time()
        while not w.isconnected() and time.time() - start < 15:
            time.sleep(0.5)
    if not w.isconnected():
        print("  [webrepl]  ingen WiFi -- bara USB fungerar nu")
        return
    import webrepl
    webrepl.start()
    print("  [webrepl]  ws://%s:8266" % w.ifconfig()[0])


try:
    _start_webrepl()
except Exception as exc:
    # Never stop the board from starting main.py.
    print("  [webrepl]  kunde inte starta:", exc)
