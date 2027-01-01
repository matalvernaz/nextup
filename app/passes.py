"""Making one pass again and again for as long as the service is up.

Searching again and finishing refused imports are each a pass made every so
many seconds on a thread of its own. What they share is here once: the wait
between passes, and the rule that a pass which fails is said and the next one
still runs.
"""
import logging
import threading
import time
from typing import Callable, NamedTuple


class Pass(NamedTuple):
    """One job made again and again, and how it is known."""

    #: What a pass does.
    run: Callable[[], object]
    #: How long from one pass to the next, and from the start to the first.
    seconds: int
    #: What its thread is called.
    thread: str
    #: What a failed pass is called, in the log of the module it belongs to.
    what: str
    log: logging.Logger


def every(job: Pass) -> threading.Thread:
    """Start making a pass every `job.seconds`, the first one that long from now."""
    worker = threading.Thread(target=_loop, args=(job,), name=job.thread, daemon=True)
    worker.start()
    return worker


def _loop(job: Pass) -> None:
    while True:
        time.sleep(job.seconds)
        try:
            job.run()
        except Exception as exc:  # noqa: BLE001 - the thread must not die, or
            # whatever the pass is for silently stops being done.
            job.log.warning("%s pass failed: %s", job.what, exc)
