"""The serial timing tier: registry and contract (PDF-172).

A wall-clock or CPU budget cannot be judged inside an ``-n auto`` pass, because
the box is then saturated by this suite's own workers. A test that judges such a
budget joins the tier: it is marked ``serial_timing``, deselected from every
xdist worker, and run alone by ``make test`` / ``make cover`` in a second step
(``pytest -m serial_timing -n 0``) after the parallel pass.

The contract. Specs that join the tier cite it by clause number.

1. Marker. ``@pytest.mark.serial_timing`` is registered in ``pyproject.toml``
   ``markers`` as "serial_timing: a wall-clock or CPU budget judged with no
   sibling xdist worker of this session (PDF-172; contract in
   tests/serial_tier.py)". It is applied per test function. It is never applied
   at module level or to a parametrized family without listing every resulting
   node id in the registry.
2. Registry. ``SERIAL_TIER`` maps each member's node id to
   ``"<spec id>: <what budget it judges>"``. The set of collected
   ``serial_timing`` items equals the registry's keys, exactly, in both
   directions. Joining or leaving the tier is a registry edit in the same diff,
   and the joining spec names the move.
3. Guarantee G1: never on an xdist worker. (a) In
   ``pytest_collection_modifyitems``, when ``config`` has ``workerinput``, every
   ``serial_timing`` item is removed from ``items`` and reported through
   ``pytest_deselected``. (b) An autouse fixture fails a ``serial_timing`` item
   at once when ``worker_refusal`` returns a string. (a) is the mechanism and
   (b) is the alarm if (a) is ever bypassed.
4. Guarantee G2: run by the gate entry points, after the parallel pass. The
   ``Makefile`` ``test`` and ``cover`` recipes run the parallel pass, then
   ``pytest $(SERIAL_PYTEST_ARGS) $(SERIAL_TIER_ARGS)``, and fail if either
   failed. The serial junit is ``<stem>.serial.xml`` beside the parallel one.
5. Guarantee G3: the tier is never silently empty. ``serial_session_exit``
   converts exit status 5 to 0 only for a serial session the caller narrowed
   (explicit paths or ``-k``); a default serial session that collects nothing
   stays red. G3 has no parallel-step twin: a ``make test`` narrowed to only
   tier members exits 5 from the parallel step, by construction.
6. Rule R1: no member is engine-gated. No ``serial_timing`` item carries a
   ``requires(...)`` mark, because the serial junit is not asserted by
   ``scripts/assert_skips.py``.
7. Not guaranteed: freedom from FOREIGN load (each member keeps its own rule);
   a deselection count in a direct ``-n auto`` run (xdist does not aggregate
   worker-side deselections); coverage measurement of members. Supported entry
   points are ``make test``, ``make cover`` and ``pytest -n 0``.
8. Joining checklist: add the marker and the registry row; name the registry
   move; record the member's serial-step wall time per CI leg; remove any
   in-test load abstention that existed only because of ``-n auto``, if the
   joining spec says so.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

SERIAL_TIER: Final[dict[str, str]] = {
    "tests/integration/test_pdf146_atomic_async_unwind.py::"
    "test_one_async_unwind_at_any_eval_breaker_site_leaves_no_temp_and_is_never_lost": (
        "PDF-172: PDF-146 sweep, 240.0 s dev-host solo / 580.0 s CI wall budget"
    ),
    "tests/test_engine_gating_census.py::test_the_census_costs_under_one_second_of_cpu": (
        "PDF-175: PDF-82 AC13 cold census derivation, 1.0 s CPU budget"
    ),
    "tests/test_import_boundaries.py::test_total_startup_import_cost_stays_under_its_ceiling": (
        "PDF-184: startup-cost ratio, STARTUP_COST_RATIO_CEILING_PER_MILLE, quorum 3 of 5"
    ),
}

EMPTY_SERIAL_NOTE: Final[str] = "serial tier: the selected paths hold no serial_timing test"


def worker_refusal(environ: Mapping[str, str]) -> str | None:
    """The refusal text when this process is an xdist worker, else ``None``."""
    worker = environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return None
    return (
        f"serial_timing item reached an xdist worker ({worker}); it runs only in the "
        "serial step: make test, make cover, or pytest -n 0"
    )


def serial_session_exit(
    exitstatus: int, markexpr: str, args_source_is_testpaths: bool, keyword: str
) -> int:
    """``0`` only for an empty (status 5) serial session the caller narrowed."""
    narrowed = (not args_source_is_testpaths) or bool(keyword)
    if exitstatus == 5 and markexpr == "serial_timing" and narrowed:
        return 0
    return exitstatus
