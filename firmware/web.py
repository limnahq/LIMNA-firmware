"""
LIMNA firmware - a small web page with the latest measurements.

For testing with a phone: the board and the phone join the same hotspot, and
the phone opens http://limna.local (or the board's IP address, printed in the
log at start). The page shows the last few measurements with their time and
reloads itself.

This is a test aid, not the buoy's link to the farmer. It keeps the board
awake and listening, which the buoy cannot afford once deep sleep comes in
(step 4 in firmware/README.md). Turn it off with "web": false in config.json.

Nothing here measures or stores anything. It only shows what main.py hands it,
so the page can never change what is written to the buffer.
"""

import time

# What the page shows, in order: payload field, column heading, unit.
# The field names are the payload's own (CLAUDE.md: never rename them).
COLUMNS = (
    ("ph", "pH", ""),
    ("orp", "ORP", "mV"),
    ("turb", "Grumlighet", "NTU"),
    ("temp", "Temp", "°C"),
    ("temp_d", "Temp-skillnad", "°C"),
    ("v", "Spänning", "V"),             # INA260, power.py
    ("ma", "Ström", "mA"),
    ("ma_vila", "Ström vila", "mA"),
)


def local_time(iso, offset_h):
    """'2026-12-09T13:05:42+00:00' -> '14:05:42' with offset_h added."""
    try:
        h, m, s = int(iso[11:13]), iso[14:16], iso[17:19]
        return "%02d:%s:%s" % ((h + offset_h) % 24, m, s)
    except (ValueError, IndexError):
        return iso


def _cell(payload, key):
    value = payload.get(key)
    fault = (payload.get("fel") or {}).get(key)
    text = "–" if value is None else str(value)
    if fault:
        text += ' <span class="fel">%s</span>' % fault
    return text


def render(rows, cfg, refresh_s):
    """The whole page as text. rows: the latest payloads, newest first."""
    offset = cfg.get("utc_offset_h", 1)
    head = "".join("<th>%s%s</th>" % (name, "<br><small>%s</small>" % unit
                                       if unit else "")
                   for _, name, unit in COLUMNS)
    body = ""
    for p in rows:
        body += "<tr><td>%s</td>%s</tr>" % (
            local_time(p.get("t", ""), offset),
            "".join("<td>%s</td>" % _cell(p, key) for key, _, _ in COLUMNS))
    if not rows:
        body = ('<tr><td colspan="%d">Inga m&auml;tningar &auml;n.</td></tr>'
                % (len(COLUMNS) + 1))
    return """<!DOCTYPE html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="%d">
<title>LIMNA</title>
<style>
body{font-family:sans-serif;margin:12px;color:#222}
h1{font-size:1.3em;margin:0 0 4px}
p{margin:0 0 12px;color:#666;font-size:.9em}
table{border-collapse:collapse;width:100%%;font-size:.95em}
th,td{padding:6px 4px;border-bottom:1px solid #ddd;text-align:right}
th:first-child,td:first-child{text-align:left}
tr:nth-child(2) td{font-weight:bold}
small{font-weight:normal;color:#666}
.fel{color:#b00;font-size:.8em;display:block}
</style></head><body>
<h1>%s</h1>
<p>Senaste %d m&auml;tningarna, nyaste f&ouml;rst. Tid UTC%+d.
Sidan laddas om var %d:e sekund.</p>
<table><tr><th>Tid</th>%s</tr>%s</table>
</body></html>""" % (refresh_s, cfg.get("buoy_name", "LIMNA"), len(rows),
                     offset, refresh_s, head, body)


class WebPage:
    """Listens on port 80 and answers every request with the page."""

    def __init__(self, cfg, keep=5):
        self.cfg = cfg
        self.keep = keep
        self.rows = []
        self.server = None
        try:
            import socket
            self.server = socket.socket()
            self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server.bind(("0.0.0.0", 80))
            self.server.listen(2)
            self.server.settimeout(0.2)
        except Exception as exc:
            print("  [webb]     gar inte att starta:", exc)
            self.server = None

    def add(self, payload):
        self.rows.insert(0, payload)
        del self.rows[self.keep:]

    def _answer_one(self):
        try:
            conn, _ = self.server.accept()
        except OSError:
            return                      # nobody asked within 0.2 s
        try:
            conn.settimeout(2)
            conn.recv(512)              # the request itself does not matter
            page = render(self.rows, self.cfg,
                          self.cfg["measure_interval_s"]).encode("utf-8")
            conn.sendall(b"HTTP/1.0 200 OK\r\n"
                         b"Content-Type: text/html; charset=utf-8\r\n"
                         b"Connection: close\r\n\r\n" + page)
        except Exception as exc:
            print("  [webb]     svar avbrutet:", exc)
        finally:
            conn.close()

    def wait(self, seconds, led):
        """Wait `seconds` while answering the phone. Replaces led.cycle()."""
        if self.server is None:
            led.cycle(seconds)
            return
        from led import RED, GREEN, BLUE, OFF
        colours = (RED, GREEN, BLUE)
        end = time.time() + seconds
        i = 0
        next_colour = 0
        while time.time() < end:
            if time.time() >= next_colour:
                led.show(colours[i % 3])
                i += 1
                next_colour = time.time() + 1
            self._answer_one()
        led.show(OFF)
