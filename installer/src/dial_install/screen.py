"""What `apply` shows on a terminal: one list of everything it does, with a status per line, updated in place.

The list is also a `say`: while it is shown, the details the steps report go to the detailed log only (warnings and
failures are still shown). Two files keep the record:
- install.log          what the screen showed, plus one line per status change;
- install-detail.log   everything: every message, every command, and what failed commands answered.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from typing import Callable

REFRESH_SECONDS = 10
MARKS = {"done": "[done]", "running": "[ >> ]", "waiting": "[    ]", "failed": "[FAIL]"}
_IMPORTANT = re.compile(r"WARN|FAIL|ERROR|[Ww]arning")


class Screen:
    is_screen = True

    def __init__(self, log: Callable[[str], None], detail: Callable[[str], None], out=None) -> None:
        self.out = out or sys.stdout
        self.log_only = log
        self.detail = detail
        self.rows: list[str] = []
        self.labels: dict[str, str] = {}
        self.state: dict[str, tuple] = {}                    # key -> (kind, text, running since)
        self.shown = False                                   # the list is on the screen and details are kept off it
        self.started = 0.0
        self._drawn = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- as `say` ------------------------------------------------------------------------------
    def __call__(self, message: str = "") -> None:
        with self._lock:
            self.detail(message)
            if self.shown and not _IMPORTANT.search(message):
                return
            print(message, file=self.out, flush=True)
            self.log_only(message)
            self._drawn = 0                                  # the list starts again below what was just printed

    message = __call__

    # ---- the list ------------------------------------------------------------------------------
    def plan(self, steps: list[tuple[str, str]]) -> None:
        for key, label in steps:
            self.rows.append(key)
            self.labels[key] = label
            self.state[key] = ("waiting", "", None)

    def start(self) -> None:
        if self.shown or not self.rows:
            return
        self.shown = True
        self.started = self.started or time.monotonic()
        self._stop.clear()
        self.draw()
        self._thread = threading.Thread(target=self._refresh, daemon=True)
        self._thread.start()

    def set(self, key: str, kind: str, text: str = "") -> None:
        with self._lock:
            if key not in self.state:
                return
            previous = self.state[key]
            since = (previous[2] if previous[0] == "running" else time.monotonic()) if kind == "running" else None
            self.state[key] = (kind, "" if text == "done" else text, since)
            if previous[0] != kind:
                line = f"{time.strftime('%H:%M:%S')} {MARKS[kind]} {self.labels[key]} {text}".rstrip()
                self.log_only(line)
                self.detail(line)
            if self.shown:
                self.draw()

    def step(self, key: str, text: str = "") -> None:
        """The next step begins: whatever was running is done."""
        with self._lock:
            for other, (kind, old, _since) in list(self.state.items()):
                if kind == "running" and other != key:
                    self.set(other, "done", old if other == "images" else "")
            self.set(key, "running", text)

    def note(self, key: str, text: str) -> None:
        self.set(key, "running", text)

    def done_before(self, keys: list[str]) -> None:
        for key in keys:
            if key in self.state:
                self.state[key] = ("done", "", None)

    def close(self, failed: bool = False) -> None:
        """The list stops here; from now on everything said is shown again."""
        if not self.shown:
            return
        for key, (kind, text, _since) in list(self.state.items()):
            if kind == "running":
                self.set(key, "failed" if failed else "done", text)
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self.draw()
        self.shown = False
        self._drawn = 0

    def lines(self) -> list[str]:
        done = sum(1 for kind, _, _ in self.state.values() if kind == "done")
        result = [f"Installation: {done} of {len(self.rows)} steps done, {int(time.monotonic() - self.started) // 60} min"]
        for key in self.rows:
            kind, text, since = self.state[key]
            running = f" ({int(time.monotonic() - since) // 60} min)" if since is not None else ""
            result.append(f"  {MARKS[kind]} {self.labels[key]:<28} {text[:34]}{running}".rstrip())
        return result

    def draw(self) -> None:
        with self._lock:
            back = f"\x1b[{self._drawn}F\x1b[J" if self._drawn else ""
            lines = self.lines()
            self.out.write(back + "\n".join(lines) + "\n")
            self.out.flush()
            self._drawn = len(lines)

    def _refresh(self) -> None:
        while not self._stop.wait(REFRESH_SECONDS):
            self.draw()

    # `infra.deploy` uses it as its status board
    def __enter__(self) -> "Screen":
        return self

    def __exit__(self, *_exc) -> None:
        return None


class ScreenCopy:
    """The image copy as one line of the list."""

    def __init__(self, screen: Screen, total: int) -> None:
        self.screen, self.total, self.done = screen, total, 0
        self._lock = threading.Lock()

    def event(self, _image: str, kind: str, line: str) -> None:
        with self._lock:
            self.screen.detail(line)
            if kind != "copying":
                self.done += 1
            self.screen.note("images", f"{self.done} of {self.total}")

    def __enter__(self) -> "ScreenCopy":
        return self

    def __exit__(self, *_exc) -> None:
        return None


def step(say, key: str, text: str = "") -> None:
    """Tell the list which step begins; does nothing when the output is plain lines."""
    if getattr(say, "is_screen", False):
        say.step(key, text)
