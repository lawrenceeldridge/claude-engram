"""engram's detached workers, and which of them run now.

Each worker holds a single-flight lock in the data dir for as long as it runs (``core.singleflight``),
so the lock files say what engram is doing off the interactive path, and for how long, with no
process listing: a ``pgrep`` for a worker's script also matches the shell that runs the ``pgrep``. An
index pass embeds every file it reads and can load several cores for minutes, so ``engram idle`` and
the PreToolUse guard read this before a timed run (a test suite, a benchmark) that the load would
slow. Stdlib only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from core import singleflight

WORKERS: Final[dict[str, str]] = {
    "index-edit": ".index-edit.lock",  # re-indexing the files edited (bin/index_edit.py)
    "index": ".index.lock",  # indexing the project at SessionStart (bin/index_docs.py)
    "capture": ".capture.lock",  # capturing the session (bin/capture.py)
    "consolidate": ".consolidate.lock",  # the sleep pass after a capture (bin/capture.py)
}
"""Each detached worker's name, and the lock file in the data dir it holds while it runs. Left out:
the resident daemon, which holds its lock for as long as it is up and idles while it does, and the
one-time venv install (``core/provision.py``), whose lock records no process to read."""

# The lowest scheduling priority on Unix: a worker then takes only the CPU nothing else wants.
_BACKGROUND_NICENESS: Final = 19


@dataclass(frozen=True)
class Running:
    """A worker running now: its name, its process and how long it has held its lock."""

    worker: str
    pid: int
    seconds: float


def lock_path(data_dir: str | os.PathLike[str], worker: str) -> Path:
    """The lock file ``worker`` holds while it runs (a key of ``WORKERS``)."""
    return Path(data_dir) / WORKERS[worker]


def running(data_dir: str | os.PathLike[str], now: float | None = None) -> list[Running]:
    """The workers holding their locks now, by a live process, in ``WORKERS``' order."""
    found = []
    for worker in WORKERS:
        held = singleflight.holder(lock_path(data_dir, worker), now)
        if held is not None:
            found.append(Running(worker, held[0], held[1]))
    return found


def describe(found: list[Running]) -> str:
    """``index-edit (pid 4242, 40 s), capture (pid 4300, 3 s)``."""
    return ", ".join(f"{each.worker} (pid {each.pid}, {max(0, round(each.seconds))} s)" for each in found)


def lower_priority() -> None:
    """Run the calling worker at the lowest CPU priority, where the platform has one (not Windows).

    A worker is latency-tolerant by design, so it gives way to whatever else wants the CPU: a test
    run, a build, the editor. Fail-open: never raises."""
    try:
        current = os.nice(0)
        if current < _BACKGROUND_NICENESS:
            os.nice(_BACKGROUND_NICENESS - current)
    except (AttributeError, OSError):
        pass
