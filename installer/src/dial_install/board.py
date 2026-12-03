"""One status table for the infrastructure, redrawn in place.

On a terminal the table updates itself (with the time each part has been running); the log file, and an output that is not a
terminal, get one line per change instead.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable

REFRESH_SECONDS = 10
_MARKS = {"done": "[done]", "running": "[ >> ]", "waiting": "[    ]", "failed": "[FAIL]"}


class Board:
    def __init__(self, names: list[str], say: Callable[[str], None], live: bool | None = None, out=None) -> None:
        self.names = names
        self.say = say
        self.out = out or sys.stdout
        self.live = self.out.isatty() if live is None else live
        self.state = {name: ("waiting", "not started", None) for name in names}    # kind, text, running since
        self.started = time.monotonic()
        self._drawn = 0                                      # lines of the table currently on the screen
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "Board":
        if self.live:
            self.draw()
            self._thread = threading.Thread(target=self._refresh, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self.live:
            self.draw()

    def _refresh(self) -> None:
        while not self._stop.wait(REFRESH_SECONDS):
            self.draw()

    def lines(self) -> list[str]:
        done = sum(1 for kind, _, _ in self.state.values() if kind == "done")
        result = [f"Infrastructure: {done} of {len(self.names)} done, {int(time.monotonic() - self.started) // 60} min"]
        for name in self.names:
            kind, text, since = self.state[name]
            running = f" ({int(time.monotonic() - since) // 60} min)" if since is not None else ""
            result.append(f"  {_MARKS[kind]} {name:<10} {text}{running}")
        return result

    def draw(self) -> None:
        with self._lock:
            back = f"\x1b[{self._drawn}F\x1b[J" if self._drawn else ""        # to the first line of the table, clear below
            lines = self.lines()
            self.out.write(back + "\n".join(lines) + "\n")
            self.out.flush()
            self._drawn = len(lines)

    def set(self, name: str, kind: str, text: str) -> None:
        with self._lock:
            since = time.monotonic() if kind == "running" else None
            self.state[name] = (kind, text, since)
            line = f"  {_MARKS[kind]} {name:<10} {text}"
            if not self.live:
                self.say(line)
                return
            record = getattr(self.say, "log_only", None)
            if record:
                record(f"{time.strftime('%H:%M:%S')} {line.strip()}")
            self.draw()

    def message(self, text: str) -> None:
        """Something else has to be printed: it goes below, and the table starts again after it."""
        with self._lock:
            self.say(text)
            self._drawn = 0


class CopyBoard:
    """The image copy as one short block that updates in place: how many are done, and which are being copied now.

    It stays a few lines whatever the number of images (a list of all of them would not fit on a screen, and what scrolled
    away cannot be redrawn). Without a terminal every event is printed as its own line, as before."""

    BAR = 30

    def __init__(self, total: int, say: Callable[[str], None], live: bool | None = None, out=None) -> None:
        self.total = total
        self.say = say
        self.out = out or sys.stdout
        self.live = self.out.isatty() if live is None else live
        self.counts = {"copied": 0, "present": 0, "failed": 0}
        self.active: dict[str, float] = {}                  # image -> copying since
        self.started = time.monotonic()
        self._drawn = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    __enter__ = Board.__enter__
    __exit__ = Board.__exit__
    _refresh = Board._refresh
    draw = Board.draw

    def lines(self) -> list[str]:
        done = sum(self.counts.values())
        filled = self.BAR * done // max(self.total, 1)
        failed = f", failed {self.counts['failed']}" if self.counts["failed"] else ""
        result = [f"Images: [{'#' * filled}{'.' * (self.BAR - filled)}] {done} of {self.total}, "
                  f"{int(time.monotonic() - self.started) // 60} min",
                  f"  copied {self.counts['copied']}, already in your registry {self.counts['present']}{failed}"]
        for name, since in list(self.active.items()):
            short = name.rsplit("/", 1)[-1][:55]            # a line that wraps would break the redraw
            result.append(f"  [ >> ] {short} ({int(time.monotonic() - since) // 60} min)")
        return result

    def event(self, image: str, kind: str, line: str) -> None:
        """`kind`: copying | copied | present | failed. `line` is what is printed (or logged) for it."""
        with self._lock:
            if kind == "copying":
                self.active[image] = time.monotonic()
            else:
                self.active.pop(image, None)
                self.counts[kind] += 1
            if not self.live:
                self.say(line)
                return
            record = getattr(self.say, "log_only", None)
            if record:
                record(line)
            self.draw()
