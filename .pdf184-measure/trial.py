"""PDF-184 D1.4: ONE trial of the shipped startup-cost estimator, byte for byte.

A trial is the arm's own composition -- `help_imports` then `startup_cost` -- and
nothing else: the two probe functions are IMPORTED from the arm's module, never
re-implemented, so the trial statistic is the arm's. It emits ONE JSON line on
stdout: the K=5 paired readings and the per-trial statistic
`statistics.median(ratios)` (the quorum predicate's own quantity: a strict
majority of 5 over a ceiling is the same predicate as the median of 5 over it).

Run from the repository root as a fresh process per trial:

    uv run --no-sync python .pdf184-measure/trial.py

Exit 0 and a JSON line without "error" is a trial. Exit 3 and a JSON line with
"error" means the arm's own sanity raised (for example a denominator under
STARTUP_FLOOR_SANITY_FLOOR_US): the caller records it and stops the step.

Throwaway-branch harness. It never lands on main (PDF-184 AC11).
"""

from __future__ import annotations

import json
import statistics
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))


def main() -> int:
    try:
        from test_import_boundaries import (  # noqa: PLC0415
            STARTUP_COST_READINGS,
            probe_help_imports,
            probe_startup_cost,
        )

        h = probe_help_imports()
        r = probe_startup_cost(
            h.floor_names,
            STARTUP_COST_READINGS,
            first=(h.total_self_us, h.in_run_floor_self_us),
        )
        record = {
            "returncode": h.returncode,
            "readings": STARTUP_COST_READINGS,
            "ratios": list(r.ratios),
            "numerators": list(r.numerators),
            "denominators": list(r.denominators),
            "trial_median": statistics.median(r.ratios),
            "floor_count": len(h.floor_names),
            "floor_names": sorted(h.floor_names),
            "attributable_count": h.total,
        }
    except BaseException as exc:  # noqa: BLE001 - the harness must report, not die silently
        print(
            json.dumps(
                {"error": f"{type(exc).__name__}: {exc}", "traceback": traceback.format_exc()}
            )
        )
        return 3
    print(json.dumps(record))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
