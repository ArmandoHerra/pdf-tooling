# Contributing

Thanks for considering a contribution. This document is short on purpose: everything it asks for is mechanically checked, so you can verify you have satisfied it before you push.

## Developer Certificate of Origin

Every commit must be signed off:

```bash
git commit -s -m "feat: add the thing"
```

That adds a `Signed-off-by:` trailer, which is your statement that you have the right to submit the work under this project's licence. There is no CLA. Commits without the trailer are rejected: the `dco` check fails any pull request into `main` that contains such a commit, and `main`'s branch protection accepts a change, whether merged or pushed directly, only when `dco` is green on it. Commits authored by a GitHub-verified bot account are exempt.

## Commit conventions

Conventional commit subjects: `feat|fix|docs|refactor|test|chore`, imperative mood, no trailing period.

Work that implements a planned specification carries that specification's tag as a subject prefix, so the change and its rationale can be found from either direction:

```
[PDF-NN] feat: <what the specification delivers>
```

Write the subject about the *why*, not the *what* — the diff already says what changed.

Each implemented specification appends **its own** entry to `changelog.md`, in the same commit as the code. Entries go directly below the anchor comment, newest first. Never batch entries, never back-fill one later, and never edit an entry that has landed — a correction is a new entry with a new date.

## The local gate

```bash
uv sync
make ci
```

`make ci` is a **subset** of CI, run with the same commands. It does not predict CI — `.github/gate-parity.toml` declares exactly what runs locally and what does not, why, and where a local counterpart exists; `make ci`'s own epilogue prints that gap on every run, and `make help` lists every target it does not run.

Three things about the gate are deliberate and should not be "fixed":

- **No target degrades.** No recipe ends in `|| true`, is prefixed with `-`, or swallows a missing tool. A gate that cannot fail is not a gate; a check that quietly did not run is worse than one that failed loudly.
- **`make secret-scan` needs the `gitleaks` binary** and fails loudly when it is absent, rather than passing. It is not part of `make ci` locally: the local binary, when present, is a different scanner version than the one CI pins (`GITLEAKS_VERSION` in `ci.yml`), so running it inside `make ci` would trade a known gap for an unnoticed one — same command, different check.
- **Some CI checks are not part of `make ci` at all, on purpose.** A few (`make engines-gate`, `make licenses-check`, `make artifacts-check`) are runnable on demand but cost real wall-clock; others need CI's own host, matrix, or a pinned binary and have no local form. `.github/gate-parity.toml` is the record of which is which.

Individual targets, when you want a faster loop:

```bash
make fmt          # format the tree
make lint         # lint
make typecheck    # strict type checking of src/
make test         # the test suite
make test-e2e     # only the subprocess-level CLI tests
```

`make help` lists every target.

## Branch, pull request, merge

`main` takes no direct pushes. A merge requires every required check to report success against the head of your branch, and admin enforcement is on, so there is no path that puts an unvalidated commit on `main` — not for a contributor, not for a maintainer.

Work lands as **a pull request per specification**, merged in sequence.

```bash
git switch -c pdf-NN-short-slug
# implement; drive each acceptance criterion red before you drive it green
git commit -s -m "[PDF-NN] fix: <why>"
git push -u origin pdf-NN-short-slug
gh pr create --fill
```

Rebase onto `main` rather than merging `main` into your branch: linear history is required, so a merge commit is refused. Run `make ci` again after the rebase. The rebase is where a collision with a landing that arrived while you were working shows up, and it is much cheaper to see it there than in CI.

### Why a specification at a time, rather than several in flight

Serialised landings are not ceremony here. The repository has places where concurrent branches collide by construction:

- **`changelog.md` has a single anchor.** Every entry inserts directly below the same comment, so concurrent branches conflict there every time — and resolving that conflict by overwriting at the anchor, rather than inserting above it, is exactly how a landed entry gets destroyed.
- **The guarded documents sit at their residue ceilings with no headroom.** Branches that each add an unregistered cardinal are green apart and red together: the check is honest on each branch and wrong about the combination. This is the worst shape available, because nothing reports a problem until `main` has it.
- **The ratification ledgers derive each entry from its predecessor.** Concurrent raises derive from the same parent, and merging silently drops the loser.
- **The specification roster carries a status cell per item**, rewritten as the item lands.

A branch that rebases cleanly onto a `main` already carrying the previous landing has been told about each of them before CI runs.

## What must be green before a merge

Every check below must pass, derived from `ci.yml`'s own job names plus `dco` from `dco.yml` — never transcribed by hand, and reconciled by a test so this list cannot silently drift from what actually runs:

```
lint
typecheck
test
engines-suite
engines-present
without-engines
serial-timing
sast
vulncheck
secret-scan
docs-gate
license-gate
build
website
dco
```

The `test`, `engines-suite` and `serial-timing` entries above each report a check per matrix leg — a Python version crossed with a runner, or a shard number, not a bare name — so the merge gate watches more entries than this list shows. And changing the CI job set or its matrix means the branch protection's required contexts must be regenerated from the live check-run API: a stale required context that can never report blocks a merge forever, which is worse than requiring nothing at all.

## What a change must not do

- **Add anything under AGPL, GPL or LGPL to the call graph** — not as an import, not as an optional extra, not as a `subprocess` fallback. This is a licence-compatibility rule, not a preference, and it is checked in CI.
- **Add a runtime dependency.** The runtime stack is declared up front and deliberately frozen: the licence manifest is generated from the lockfile and diffed in CI, so a mid-stream addition turns that check red on an unrelated commit and the failure looks like something else entirely. If you believe you need one, raise it before writing the code.
- **Change an exit code or a structured output field.** Both are public API. Adding is fine; renumbering and renaming are major-version changes.
- **Import the CLI framework below the CLI layer**, or write to a user-visible path outside the safety layer. Both are enforced by tests, not by review alone.

## Version bumps

A release bump edits `version` in `pyproject.toml`, and `uv.lock` must follow it. Re-lock with the uv CI pins, never with a bare `uv lock` on whatever uv the host has:

```bash
uvx uv@0.13.5 lock
```

Another uv can rewrite the lock's `revision` line, and CI's `uv sync --locked` still accepts the result, so `tests/test_uv_lock_revision.py` is what turns it red. Re-locking keeps the `revision` it finds: if the lock already carries a wrong `revision`, restore it first with `git show origin/main:uv.lock > uv.lock`, then re-lock.

## Tests

See `TESTING.md` for how each suite is run and what a legitimate skip looks like. The short version: a test that cannot run because an engine or a corpus is missing must **skip visibly, with a reason** — never pass silently, and never be deleted so the suite turns green.

## Where open findings are tracked

Open defects and planned work are recorded, per finding, in the maintainer's planning tree:

- `ai_plans/pdf-tooling/BACKLOG.md` — the groomed intake list.
- `ai_plans/pdf-tooling/qa/FINDINGS-LEDGER.md` — every finding a QA sweep has raised, with its state and its evidence.

**Those artifacts live in the maintainer's planning repository and are not part of this distribution.** They are not shipped in the sdist or the wheel and are not present in a clone of this repository; the paths above are where they live for anyone reading this source tree beside it.

When this pointer was last written, the most recent sweep carrying a readable verdict was `2026-10-07_165246_security-clear-all-remanence`, taken at commit `e2a980e`; `make docs-gate` re-checks that claim against the commit that wrote it, so a newer sweep dates this pointer without making it false. This section names a sweep and a commit and never a tally — a count is wrong the day after it is written, and the ledger's own header could not be kept true between sweeps. Read the ledger for what is open right now.

If a sweep ever records nothing open, this section still stands and reads *no open findings are recorded as of sweep `<id>` (`<sha>`)*. It is not deleted: a momentarily vacuous pointer is still the affordance, and deleting it silently removes the only place a contributor is told where the defects are.
