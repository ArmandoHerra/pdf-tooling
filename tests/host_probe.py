"""The foreign-pytest host probe, shared by the PDF-146 sweep and the census CPU arm.

Moved unchanged in behaviour from ``tests/integration/test_pdf146_atomic_async_unwind.py``
(PDF-164 D1) by PDF-175 D2, so the own/foreign rule has one definition. Imported as a
top-level module, like ``registry``. ``read_host`` never raises.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from typing import Final, NamedTuple

PYTEST_NAMES: Final[frozenset[str]] = frozenset({"pytest", "py.test"})
ARGV_CHARS: Final[int] = 80


class HostReading(NamedTuple):
    loadavg_1m: float
    cpu_count: int
    own: tuple[int, ...]
    foreign: tuple[tuple[int, str], ...]
    error: str | None


def is_pytest_argv(argv: list[str]) -> bool:
    for index, token in enumerate(argv):
        if os.path.basename(token) in PYTEST_NAMES:
            return True
        if token == "-m" and argv[index + 1 : index + 2] == ["pytest"]:
            return True
    return False


def parse_ps(listing: str) -> dict[int, tuple[int, list[str]]]:
    table: dict[int, tuple[int, list[str]]] = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        table[pid] = (ppid, parts[2].split() if len(parts) == 3 else [])
    return table


def process_table() -> dict[int, tuple[int, list[str]]]:
    """``{pid: (ppid, argv)}``: from ``/proc`` where it exists, else from ``ps``."""
    if not os.path.exists("/proc/self/stat"):
        done = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,args="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return parse_ps(done.stdout)
    table: dict[int, tuple[int, list[str]]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                stat = handle.read()
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                raw = handle.read()
            ppid = int(stat[stat.rindex(")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            continue  # vanished or unreadable between listdir and open
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        table[int(name)] = (ppid, argv)
    return table


def read_host(
    process_table: Callable[[], dict[int, tuple[int, list[str]]]] = process_table,
) -> HostReading:
    """Mark every pytest process on the host as this session's own or foreign.

    Own: every ancestor of this process, and every descendant of the session root
    (the TOPMOST pytest-matching process among this process and its ancestors; an
    xdist worker carries no pytest token but descends from its controller).
    Foreign: every other pytest-matching process. Never raises.
    """
    cpus = os.cpu_count() or 1
    try:
        load = os.getloadavg()[0]
        table = process_table()
        me = os.getpid()
        chain: list[int] = []
        cursor = me
        while cursor > 0 and cursor not in chain and cursor in table:
            chain.append(cursor)
            cursor = table[cursor][0]
        matching = {pid for pid, (_ppid, argv) in table.items() if is_pytest_argv(argv)}
        tops = [pid for pid in chain if pid in matching]
        root = tops[-1] if tops else me
        children: dict[int, list[int]] = {}
        for pid, (ppid, _argv) in table.items():
            children.setdefault(ppid, []).append(pid)
        own = set(chain) | {me}
        walked: set[int] = set()
        pending = [root]
        while pending:
            pid = pending.pop()
            if pid in walked:
                continue
            walked.add(pid)
            own.add(pid)
            pending.extend(children.get(pid, ()))
        foreign = tuple(
            sorted((pid, " ".join(table[pid][1])[:ARGV_CHARS]) for pid in matching - own)
        )
        return HostReading(load, cpus, tuple(sorted(own)), foreign, None)
    except Exception as exc:  # the probe never fails a test by itself
        return HostReading(0.0, cpus, (), (), f"{type(exc).__name__}: {exc}")
