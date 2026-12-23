"""
LIMNA firmware - the local buffer (requirements K-03 and K-04).

One file per day, one JSON line per measurement, and one small file saying
how far sending has got. A measurement is written and closed BEFORE anything
tries to send it, and a line only counts as sent once the broker has
confirmed it (MQTT QoS 1). Out at a pond the link drops often; this is what
makes that cost a delay instead of data.

    matningar/20261123.jsonl  the measurements of one day, oldest first
    matningar/sent.json       {"file": "20261123.jsonl", "line": 412}
                              everything before that file, and the first 412
                              lines of it, have been confirmed
    matningar/sent.tmp        only there if the power went while sent.json
                              was being replaced

A power cut can leave half a line at the end of a file, above all on an SD
card. The next measurement then starts on a line of its own, and the half
line is skipped when sending. Files are read one line at a time, as bytes: a
month of measurements is never held in memory, and damaged bytes in one line
cannot stop the lines after it.

Today this lives in the board's flash. On the buoy it moves to the SD card,
and only `root` changes.

THE FOLDER MUST NOT BE CALLED "buffer". MicroPython imports a folder named
buffer/ in preference to this file, buffer.py, so the first run worked and
every run after it failed at "from buffer import Buffer". Found 2026-11-23.

K-04 asks for 30 days. At 187 bytes, 96 a day, that is about 540 KB.

Plain Python that runs both on the board and on the laptop, where
test_firmware.py checks it. No os.path, which MicroPython does not have.
"""

import json
import os

KEEP_DAYS = 30


def _whole(line):
    """True for a complete measurement, False for what a power cut left."""
    return line.startswith(b"{") and line.endswith(b"}")


class Buffer:
    def __init__(self, root="matningar"):
        self.root = root
        try:
            os.mkdir(root)
        except OSError:
            pass                                 # already there

    def _path(self, name):
        return self.root + "/" + name

    def _days(self):
        return sorted(n for n in os.listdir(self.root) if n.endswith(".jsonl"))

    def _pointer(self):
        # sent.tmp is only read when sent.json is missing or damaged.
        for name in ("sent.json", "sent.tmp"):
            try:
                with open(self._path(name)) as fh:
                    p = json.load(fh)
                return p["file"], p["line"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return "", 0                             # nothing sent yet

    def _unsent_lines(self):
        """Every whole line not yet confirmed, oldest first, one at a time."""
        sent_file, sent_line = self._pointer()
        for name in self._days():
            if name < sent_file:
                continue
            start = sent_line if name == sent_file else 0
            i = 0
            with open(self._path(name), "rb") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    if i >= start and _whole(line):
                        yield name, i, line
                    i += 1

    def _ends_mid_line(self, path):
        try:
            with open(path, "rb") as fh:
                if fh.seek(0, 2) == 0:
                    return False                 # empty file
                fh.seek(-1, 2)
                return fh.read(1) != b"\n"
        except OSError:
            return False                         # first measurement of the day

    def store(self, payload):
        """Append one measurement. Closed before returning, so it is on disk."""
        name = payload["t"][:10].replace("-", "") + ".jsonl"
        path = self._path(name)
        start = "\n" if self._ends_mid_line(path) else ""
        with open(path, "a") as fh:
            fh.write(start + json.dumps(payload) + "\n")

    def unsent(self, limit=50):
        """Up to `limit` (file, line number, bytes) not yet confirmed, oldest first."""
        out = []
        lines = self._unsent_lines()
        for entry in lines:
            out.append(entry)
            if len(out) >= limit:
                break
        lines.close()                    # closes the file now, not at some gc
        return out

    def mark_sent(self, entries):
        """Move the pointer past the last confirmed entry.

        Written beside the old pointer and then renamed over it, so a power
        cut leaves the old one or the new one, never half of one.
        """
        if not entries:
            return
        name, i, _ = entries[-1]
        with open(self._path("sent.tmp"), "w") as fh:
            json.dump({"file": name, "line": i + 1}, fh)
        os.rename(self._path("sent.tmp"), self._path("sent.json"))

    def pending(self):
        return sum(1 for _ in self._unsent_lines())

    def prune(self):
        """Delete whole days older than KEEP_DAYS, but never unsent ones."""
        days = self._days()
        sent_file, _ = self._pointer()
        for name in days[:-KEEP_DAYS] if len(days) > KEEP_DAYS else []:
            if name < sent_file:
                os.remove(self._path(name))
