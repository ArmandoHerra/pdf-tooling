"""PDF-184 D1.3 measurement harness for ONE `measure (<py>)` job.

Subcommands, one per workflow step (every one appends to the same JSONL, named by
`--out` or `$PDF184_OUT`, kept OUTSIDE the checkout so a foreign-suite copy never
sees it):

    preamble   uv / interpreter / image / nproc / cpu / uptime / commit
    census     the bare `-c pass` floor census, x3, count + sorted names (S1)
    warmup     one trial, discarded
    arm S      40 consecutive trials, nothing else running
    arm F1     40 trials with exactly ONE foreign saturating pytest suite
    arm F2     20 trials with exactly TWO (characterization, never governing)
    sanity     every denominator > STARTUP_FLOOR_SANITY_FLOOR_US, counts, floors
    reap       kill every foreign session recorded in the state file (always-step)

A trial is `uv run --no-sync python .pdf184-measure/trial.py`, a fresh process
that imports the arm's own probe functions (see trial.py). The per-trial statistic
is `statistics.median(ratios)`.

Process bookkeeping is by SESSION / PROCESS-GROUP ID read from /proc, never by a
`pgrep -f <pattern>`: each foreign suite is started with `start_new_session=True`,
so its leader pid is its session id and group id, and every descendant that did
not itself `setsid` is a member. This harness's own command line never contains
the word the stray-suite scan looks for.

Foreign-suite load runs ONLY on the CI runner: arms F1/F2 refuse to start unless
`GITHUB_ACTIONS=true`, so nobody starts a saturating suite on a shared host by
accident. `--n` (a smaller trial count, for a local self-test of arm S) is
refused on GitHub Actions for the mirror-image reason: the campaign's counts are
fixed by the spec (S=40, F1=40, F2=20).

Throwaway-branch harness. It never lands on main (PDF-184 AC11).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tests"))

TRIALS = {"S": 40, "F1": 40, "F2": 20}
FOREIGN_SUITES = {"S": 0, "F1": 1, "F2": 2}
RETAKE_CAP = 20  # invalid trials tolerated per arm before the step fails (a STOP candidate)
TRIAL_TIMEOUT_S = 600
SETTLE_TIMEOUT_S = 300
SYNC_TIMEOUT_S = 900
STRAY_WORD = "pytest"  # built here so no command line of this harness spells it contiguously
ON_CI = os.environ.get("GITHUB_ACTIONS") == "true"

_emit_lock = threading.Lock()
_out_path: Path | None = None


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def cell_identity() -> dict[str, str]:
    py = f"{sys.version_info.major}.{sys.version_info.minor}"
    return {
        "py": py,
        "cell": f"{sys.platform}/{py}",
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
    }


def emit(record: dict[str, Any]) -> None:
    assert _out_path is not None
    record = {**cell_identity(), "t": time.time(), **record}
    line = json.dumps(record, sort_keys=False)
    with _emit_lock, _out_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_records() -> list[dict[str, Any]]:
    assert _out_path is not None
    if not _out_path.exists():
        return []
    return [json.loads(x) for x in _out_path.read_text(encoding="utf-8").splitlines() if x.strip()]


def scratch_dir() -> Path:
    base = os.environ.get("RUNNER_TEMP")
    if base:
        return Path(base)
    return Path(tempfile.gettempdir())


# --------------------------------------------------------------------------- #
# /proc bookkeeping
# --------------------------------------------------------------------------- #


def proc_table() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace")
            rest = stat[stat.rindex(")") + 2 :].split()
            raw = Path(f"/proc/{entry}/cmdline").read_bytes()
        except (OSError, ValueError):
            continue
        rows.append(
            {
                "pid": int(entry),
                "state": rest[0],
                "ppid": int(rest[1]),
                "pgid": int(rest[2]),
                "sid": int(rest[3]),
                "cmd": raw.replace(b"\0", b" ").decode("utf-8", "replace").strip(),
            }
        )
    return rows


def own_chain(rows: list[dict[str, Any]]) -> set[int]:
    by_pid = {r["pid"]: r for r in rows}
    chain: set[int] = set()
    pid = os.getpid()
    while pid in by_pid and pid not in chain:
        chain.add(pid)
        pid = by_pid[pid]["ppid"]
    return chain


def live(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["state"] != "Z"]


def session_members(rows: list[dict[str, Any]], sid: int) -> list[dict[str, Any]]:
    return [r for r in live(rows) if r["sid"] == sid]


def kill_session(sid: int, grace_s: float = 8.0) -> str:
    """TERM then KILL every live member of session *sid*; return the `ps` proof."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        members = session_members(proc_table(), sid)
        if not members:
            break
        for pgid in {m["pgid"] for m in members}:
            try:
                os.killpg(pgid, sig)
            except OSError:
                pass
        for m in members:
            try:
                os.kill(m["pid"], sig)
            except OSError:
                pass
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline and session_members(proc_table(), sid):
            time.sleep(0.2)  # polls the real condition (session empty), bounded by the deadline
    return ps_proof(sid)


def ps_proof(sid: int) -> str:
    """The `ps` rows still carrying session *sid*; the empty string is the proof of death."""
    done = subprocess.run(
        ["ps", "-eo", "pid=,pgid=,sid=,stat=,args="],
        capture_output=True,
        text=True,
        check=False,
    )
    rows = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and parts[2] == str(sid) and not parts[3].startswith("Z"):
            rows.append(line.strip()[:200])
    return "\n".join(rows)


def stray_suites(rows: list[dict[str, Any]], tracked_sids: set[int]) -> list[dict[str, Any]]:
    """Live processes whose command line names the test runner, outside our own chain
    and outside the sessions this harness started."""
    own = own_chain(rows)
    return [
        {"pid": r["pid"], "sid": r["sid"], "cmd": r["cmd"][:160]}
        for r in live(rows)
        if STRAY_WORD in r["cmd"] and r["pid"] not in own and r["sid"] not in tracked_sids
    ]


# --------------------------------------------------------------------------- #
# Foreign suites
# --------------------------------------------------------------------------- #


def state_path() -> Path:
    return Path(os.environ.get("PDF184_STATE") or (scratch_dir() / "pdf184-state.json"))


def save_state(sessions: list[int]) -> None:
    state_path().write_text(json.dumps({"sessions": sessions}), encoding="utf-8")


def prepare_copy(index: int) -> Path:
    """rsync copy of the checkout with its OWN venv, so the foreign suite never
    imports the measured tree's source or writes into it."""
    copy = scratch_dir() / f"foreign{index}"
    if (copy / ".venv").exists():
        return copy
    copy.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["rsync", "-a", "--exclude", ".venv", f"{ROOT}/", f"{copy}/"], check=True, timeout=600
    )
    env = clean_env()
    subprocess.run(
        ["uv", "sync", "--locked"], cwd=copy, env=env, check=True, timeout=SYNC_TIMEOUT_S
    )
    return copy


def clean_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    return env


class Slot:
    def __init__(self, name: str, copy: Path) -> None:
        self.name = name
        self.copy = copy
        self.proc: subprocess.Popen[bytes] | None = None
        self.sid = 0
        self.launches = 0
        self.log = scratch_dir() / f"{name}.log"

    def launch(self) -> None:
        handle = self.log.open("ab")
        self.proc = subprocess.Popen(  # noqa: S603 - literal argv
            [
                "uv",
                "run",
                "--no-sync",
                STRAY_WORD,
                "-n",
                "auto",
                "-q",
                "-p",
                "no:randomly",
                "--no-cov",
                "-m",
                "not serial_timing",
                "tests",
            ],
            cwd=self.copy,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        handle.close()
        self.sid = self.proc.pid
        self.launches += 1

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def log_tail(self) -> str:
        try:
            data = self.log.read_bytes()[-400:]
        except OSError:
            return ""
        return data.decode("utf-8", "replace")


class Foreign:
    """K foreign saturating suites, restarted on exit until `stop()`."""

    def __init__(self, count: int) -> None:
        self.slots = [Slot(f"foreign{i}", prepare_copy(i)) for i in range(1, count + 1)]
        self.sessions: list[int] = []
        self.restarts = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            for slot in self.slots:
                slot.launch()
                self.sessions.append(slot.sid)
            save_state(self.sessions)
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()
        self._settle()

    def _watch(self) -> None:
        while not self._stop.wait(0.5):
            with self._lock:
                for slot in self.slots:
                    if self._stop.is_set():
                        return
                    if not slot.alive():
                        code = slot.proc.returncode if slot.proc else None
                        emit(
                            {
                                "kind": "foreign_exit",
                                "slot": slot.name,
                                "sid": slot.sid,
                                "returncode": code,
                                "log_tail": slot.log_tail(),
                            }
                        )
                        kill_session(slot.sid, grace_s=3.0)  # descendants of the dead leader
                        slot.launch()
                        self.restarts += 1
                        self.sessions.append(slot.sid)
                        save_state(self.sessions)

    def _settle(self) -> None:
        need = (os.cpu_count() or 1) + 1
        deadline = time.monotonic() + SETTLE_TIMEOUT_S
        while time.monotonic() < deadline:
            rows = proc_table()
            counts = {s.name: len(session_members(rows, s.sid)) for s in self.slots}
            if all(c >= need for c in counts.values()) and all(s.alive() for s in self.slots):
                emit({"kind": "foreign_settled", "members": counts, "need": need})
                return
            time.sleep(1.0)  # polls the real condition (members >= nproc + 1), bounded
        raise SystemExit(
            f"foreign suite(s) never reached {need} live processes within {SETTLE_TIMEOUT_S}s "
            f"(F-arm not established; a STOP candidate)"
        )

    def receipt(self) -> dict[str, Any]:
        rows = proc_table()
        with self._lock:
            groups = [
                {
                    "slot": s.name,
                    "sid": s.sid,
                    "alive": s.alive(),
                    "members": len(session_members(rows, s.sid)),
                    "launches": s.launches,
                }
                for s in self.slots
            ]
            tracked = {s.sid for s in self.slots}
        return {
            "t": time.time(),
            "alive_groups": sum(1 for g in groups if g["alive"]),
            "groups": groups,
            "stray": stray_suites(rows, tracked),
        }

    def stop(self) -> list[dict[str, Any]]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        proofs = []
        with self._lock:
            for sid in self.sessions:
                proof = kill_session(sid)
                proofs.append({"sid": sid, "ps_rows_after_kill": proof})
            for slot in self.slots:
                if slot.proc is not None:
                    try:
                        slot.proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
        return proofs


# --------------------------------------------------------------------------- #
# Trials
# --------------------------------------------------------------------------- #


def run_trial() -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - literal argv
        ["uv", "run", "--no-sync", "python", ".pdf184-measure/trial.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=TRIAL_TIMEOUT_S,
    )
    lines = [x for x in done.stdout.splitlines() if x.strip().startswith("{")]
    if not lines:
        return {
            "error": f"no JSON from trial.py (exit {done.returncode})",
            "stderr": done.stderr[-800:],
        }
    record = json.loads(lines[-1])
    record["exit"] = done.returncode
    return record


def receipt_for(arm: str, foreign: Foreign | None) -> dict[str, Any]:
    if foreign is not None:
        return foreign.receipt()
    rows = proc_table()
    return {"t": time.time(), "alive_groups": 0, "groups": [], "stray": stray_suites(rows, set())}


def receipt_valid(arm: str, receipt: dict[str, Any]) -> bool:
    # Local self-test hook ONLY (never honoured on GitHub Actions): lets arm S be exercised on a
    # shared host that is not solo. The campaign never sets it.
    ignore_stray = (not ON_CI) and os.environ.get("PDF184_SELFTEST_IGNORE_STRAY") == "1"
    return receipt["alive_groups"] == FOREIGN_SUITES[arm] and (ignore_stray or not receipt["stray"])


def take_trials(arm: str, phase: str, wanted: int, foreign: Foreign | None) -> tuple[int, int]:
    valid = invalid = 0
    attempt = 0
    while valid < wanted:
        attempt += 1
        before = receipt_for(arm, foreign)
        result = run_trial()
        after = receipt_for(arm, foreign)
        if "error" in result:
            emit({"kind": "trial_error", "arm": arm, "phase": phase, "attempt": attempt, **result})
            raise SystemExit(f"trial failed in arm {arm}: {result['error']} (STOP candidate)")
        ok = receipt_valid(arm, before) and receipt_valid(arm, after)
        emit(
            {
                "kind": "trial",
                "arm": arm,
                "phase": phase,
                "attempt": attempt,
                "valid": ok,
                "receipt_start": before,
                "receipt_end": after,
                **result,
            }
        )
        if ok:
            valid += 1
        else:
            invalid += 1
            if invalid > RETAKE_CAP:
                raise SystemExit(
                    f"arm {arm}: {invalid} invalid trials (cap {RETAKE_CAP}); "
                    "the arm's condition did not hold (STOP candidate)"
                )
    return valid, invalid


# --------------------------------------------------------------------------- #
# Subcommands
# --------------------------------------------------------------------------- #


def sh(argv: list[str]) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603
    return (done.stdout + done.stderr).strip()


def cmd_preamble(_: argparse.Namespace) -> int:
    cpu = ""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    emit(
        {
            "kind": "preamble",
            "uv": sh(["uv", "--version"]),
            "sys_version": sys.version,
            "sys_executable": sys.executable,
            "image_os": os.environ.get("ImageOS", ""),
            "image_version": os.environ.get("ImageVersion", ""),
            "nproc": sh(["nproc"]),
            "cpu_model": cpu,
            "uptime": sh(["uptime"]),
            "platform": platform.platform(),
            "commit": sh(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
        }
    )
    return 0


def cmd_census(_: argparse.Namespace) -> int:
    from test_import_boundaries import _importtime_census  # noqa: PLC0415

    counts = []
    for index in range(1, 4):
        _, rows = _importtime_census(["-c", "pass"], dict(os.environ))
        names = sorted({r.name for r in rows})
        counts.append(len(names))
        emit({"kind": "census", "index": index, "count": len(names), "names": names})
    if len(set(counts)) != 1:
        print(
            f"S1: floor-name counts disagree across the three censuses: {counts}", file=sys.stderr
        )
        return 1
    return 0


def cmd_warmup(_: argparse.Namespace) -> int:
    result = run_trial()
    emit(
        {
            "kind": "trial",
            "arm": "WARMUP",
            "phase": "warmup",
            "attempt": 1,
            "valid": False,
            **result,
        }
    )
    return 1 if "error" in result else 0


def cmd_arm(args: argparse.Namespace) -> int:
    arm = args.arm
    wanted = args.n if args.n is not None else TRIALS[arm]
    if args.n is not None and ON_CI:
        print("--n is refused on GitHub Actions: the counts are fixed by the spec", file=sys.stderr)
        return 2
    if FOREIGN_SUITES[arm] and not ON_CI:
        print(
            f"arm {arm} starts {FOREIGN_SUITES[arm]} foreign saturating suite(s); refused off "
            "GitHub Actions (foreign-suite load runs only on the CI runner)",
            file=sys.stderr,
        )
        return 2
    foreign: Foreign | None = None

    def _terminate(signum: int, _frame: Any) -> None:
        raise SystemExit(f"terminated by signal {signum}")

    signal.signal(signal.SIGTERM, _terminate)
    emit({"kind": "arm_start", "arm": arm, "wanted": wanted, "proclist": compact_proclist()})
    proofs: list[dict[str, Any]] = []
    try:
        if FOREIGN_SUITES[arm]:
            foreign = Foreign(FOREIGN_SUITES[arm])
            foreign.start()
        valid, invalid = take_trials(arm, "measure", wanted, foreign)
    finally:
        restarts = 0
        if foreign is not None:
            restarts = foreign.restarts
            proofs = foreign.stop()
        emit(
            {
                "kind": "arm_end",
                "arm": arm,
                "restarts": restarts,
                "kill_proof": proofs,
                "proclist": compact_proclist(),
            }
        )
    emit({"kind": "arm_result", "arm": arm, "valid": valid, "invalid": invalid})
    dead = all(p["ps_rows_after_kill"] == "" for p in proofs)
    if not dead:
        print("foreign suite survived the kill (ps proof non-empty)", file=sys.stderr)
        return 1
    return 0


def compact_proclist() -> list[str]:
    own = own_chain(proc_table())
    return [
        f"{r['pid']} {r['ppid']} {r['sid']} {r['state']} {r['cmd'][:80]}"
        for r in live(proc_table())
        if r["pid"] not in own
    ]


def cmd_sanity(_: argparse.Namespace) -> int:
    from test_import_boundaries import STARTUP_FLOOR_SANITY_FLOOR_US  # noqa: PLC0415

    records = read_records()
    problems: list[str] = []
    trials = [r for r in records if r.get("kind") == "trial"]
    for r in trials:
        for d in r.get("denominators", []):
            if d <= STARTUP_FLOOR_SANITY_FLOOR_US:
                problems.append(
                    f"S2: denominator {d} <= {STARTUP_FLOOR_SANITY_FLOOR_US} ({r['arm']})"
                )
    floor_counts = {r["count"] for r in records if r.get("kind") == "census"}
    floor_counts |= {r["floor_count"] for r in trials}
    if len(floor_counts) != 1:
        problems.append(f"S1: floor-name counts disagree inside the job: {sorted(floor_counts)}")
    for arm, want in TRIALS.items():
        got = sum(1 for r in trials if r["arm"] == arm and r["valid"])
        if got != want:
            problems.append(f"arm {arm}: {got} valid trials, expected {want}")
    emit({"kind": "sanity", "ok": not problems, "problems": problems})
    for p in problems:
        print(p, file=sys.stderr)
    return 1 if problems else 0


def cmd_reap(_: argparse.Namespace) -> int:
    path = state_path()
    if not path.exists():
        print("reap: no state file; nothing was started")
        return 0
    sessions = json.loads(path.read_text(encoding="utf-8")).get("sessions", [])
    survivors = []
    for sid in sessions:
        if session_members(proc_table(), sid):
            proof = kill_session(sid)
            if proof:
                survivors.append((sid, proof))
            print(f"reap: killed session {sid}")
    for sid, proof in survivors:
        print(f"reap: session {sid} still has rows:\n{proof}", file=sys.stderr)
    return 1 if survivors else 0


def main(argv: list[str] | None = None) -> int:
    global _out_path
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", default=os.environ.get("PDF184_OUT"))
    sub = parser.add_subparsers(dest="command", required=True)
    for name, fn in (
        ("preamble", cmd_preamble),
        ("census", cmd_census),
        ("warmup", cmd_warmup),
        ("sanity", cmd_sanity),
        ("reap", cmd_reap),
    ):
        sub.add_parser(name).set_defaults(fn=fn)
    arm = sub.add_parser("arm")
    arm.add_argument("arm", choices=sorted(TRIALS))
    arm.add_argument("--n", type=int, default=None)
    arm.set_defaults(fn=cmd_arm)
    args = parser.parse_args(argv)
    if not args.out:
        parser.error("--out or $PDF184_OUT is required")
    _out_path = Path(args.out)
    _out_path.parent.mkdir(parents=True, exist_ok=True)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
