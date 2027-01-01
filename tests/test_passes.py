"""A pass made on a schedule waits its turn, and one that fails does not end the ones after it.

Searching again and finishing refused imports both run through `passes`. Before
2027-01-01 each had its own copy of this loop.
"""
import logging

import harness

harness.setup(JELLYFIN_USER="")

from app import passes  # noqa: E402

check = harness.Check("passes")


class Stop(Exception):
    """Raised by the clock to end a loop that would otherwise run for ever."""


class Clock:
    """The loop's clock: it notes each wait, and ends the test at the fourth."""

    def __init__(self) -> None:
        self.waits: list[int] = []

    def sleep(self, seconds: int) -> None:
        if len(self.waits) == 3:
            raise Stop
        self.waits.append(seconds)
        happened.append("wait")


class Said(logging.Handler):
    """Keeps what a logger was told."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


happened: list[str] = []


def second_one_fails() -> None:
    happened.append("pass")
    if happened.count("pass") == 2:
        raise RuntimeError("something nobody foresaw")


log = logging.getLogger("nextup.test-passes")
said = Said()
log.addHandler(said)
clock = Clock()
real_time, passes.time = passes.time, clock
try:
    passes._loop(passes.Pass(second_one_fails, 300, "a-thread", "a made-up", log))
except Stop:
    pass
finally:
    passes.time = real_time

check.equal(happened, ["wait", "pass", "wait", "pass", "wait", "pass"],
            "each pass is waited for, the first one too, and a pass that fails does "
            "not end the ones after it")
check.equal(clock.waits, [300, 300, 300], "the wait is the one the job asked for")
check.equal(said.lines, ["a made-up pass failed: something nobody foresaw"],
            "a failed pass is said in the log of the module it belongs to, by name")

worker = passes.every(passes.Pass(lambda: None, 3600, "test-pass-thread", "x", log))
check.equal((worker.name, worker.daemon, worker.is_alive()),
            ("test-pass-thread", True, True),
            "a job runs on a thread of its own name that does not hold the service up "
            "when it stops")

harness.cleanup()
raise SystemExit(check.report())
