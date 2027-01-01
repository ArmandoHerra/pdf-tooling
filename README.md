# pdf-tooling

An Apache-2.0 PDF toolkit CLI in Python. One safe command-line tool (`pdftooling`) for the common PDF chores — `merge`, `split`, `extract`, `delete`, `rotate`, `reorder`, `rasterize`, `compose`, `create`, `text`, `tables`, `compress`, `repair`, `linearize`, `encrypt`, `decrypt`, `permissions`, `meta`, `watermark`, `stamp`, `ocr` and `convert`, plus `doctor`, `info` and `version` — built on a permissively licensed engine stack (pypdf, pypdfium2, reportlab, pikepdf, pdfplumber, Tesseract, LibreOffice) with nothing AGPL or GPL on the call graph.

Safety is first-class: a global `--dry-run`, no-clobber by default, atomic write-to-temp-then-rename, and inputs that are never mutated unless you ask for `--in-place`.

- **Website:** https://armandoherra.github.io/pdf-tooling/ — the public landing page (source in `website/`).

## Getting Started

To try it without installing anything permanently, run it through [`uv`](https://docs.astral.sh/uv/):

```bash
uvx pdf-tooling --help
```

![pdf-tooling merging, compressing and previewing a batch](https://raw.githubusercontent.com/ArmandoHerra/pdf-tooling/main/docs/demo/pdf-tooling.gif)

To keep it:

```bash
uv tool install pdf-tooling
# or: pip install pdf-tooling
pdftooling --help
```

### From source

```bash
# Prerequisites: Python >= 3.11 and uv (https://docs.astral.sh/uv/)
git clone https://github.com/ArmandoHerra/pdf-tooling.git
cd pdf-tooling
uv sync
uv run pdftooling --help
```

**Platforms.** Linux and macOS. macOS 15 or later on Apple silicon; Intel Macs are not supported. The reason is `pikepdf`, a runtime engine, which publishes its macOS wheels only as `macosx_15_0_arm64`.

`uv sync` installs the runtime stack *and* the development tooling, so there is no separate bootstrap step.

## Recipes

Each recipe runs as written once its input files exist. Under `uvx`, write `uvx pdf-tooling` where a recipe says `pdftooling`.

### Merge

```bash
pdftooling merge chapter1.pdf chapter2.pdf -O book.pdf
```

The output is a new file: an existing `book.pdf` is never overwritten unless you pass `-f`.

### Compress

```bash
pdftooling compress book.pdf -O book-small.pdf
```

The default pass is structural. `--images downsample` adds an opt-in, lossy image pass; see **Compression ceiling** below for what to expect.

### OCR

```bash
pdftooling ocr scan.pdf -O scan-searchable.pdf
```

`ocr` needs the `tesseract` binary, and `pdftooling doctor` says whether it resolved. No accuracy is claimed for the result.

### Encrypt, and open it again, with password files

```bash
chmod 600 owner.txt user.txt
pdftooling encrypt book.pdf --owner-password-file owner.txt --user-password-file user.txt -O book-locked.pdf
pdftooling decrypt book-locked.pdf --password-file user.txt -O book-open.pdf
```

Put each password on a line of its own file with an editor or a secrets manager, or pass `-` to read it from standard input. Never `echo` or `printf` a password into a file: that puts it in your shell history. Passwords are never accepted as flag values. `encrypt` takes the `--owner-password-file` and `--user-password-file` pair; `decrypt` takes `--password-file`.

### Preview, then script against it

```bash
pdftooling --dry-run compress chapter1.pdf chapter2.pdf --out-dir small -o json | jq -r '.items[] | "\(.input) -> \(.output) ok=\(.ok)"'
```

A dry run writes nothing and predicts the real run's exit code. On some damaged or unusual files that prediction can be wrong; see Exit codes.

## What exists today

The CLI spine, the output contract and the exit-code contract are in place end-to-end, and every verb named at the top of this file — structure, raster, compose, text, optimize, crypto and overlay operations alike — is shipped behind them, not merely specified.

The complete top-level roster, by family:

| Family | Commands |
|---|---|
| Structure | `merge`, `split`, `extract`, `delete`, `rotate`, `reorder` |
| Raster & compose | `rasterize`, `compose`, `create` |
| Text | `text`, `tables` |
| Optimize | `compress`, `repair`, `linearize` |
| Crypto | `encrypt`, `decrypt`, `permissions` |
| Metadata & overlay | `meta` (`get` / `set`), `watermark`, `stamp` |
| Engine-backed | `ocr`, `convert` |
| Diagnostics | `doctor`, `info`, `version` |

That table is asserted against the live command tree by set-inclusion, so a verb
shipped tomorrow turns the check red with no author action — but
`uv run pdftooling --help` remains the authoritative list.

```bash
uv run pdftooling --help               # the full verb tree; always the authoritative list
uv run pdftooling doctor               # which engines resolved, and how
uv run pdftooling merge a.pdf b.pdf -O merged.pdf
uv run pdftooling rotate report.pdf --pages 2-4 --angle 90 -O rotated.pdf
uv run pdftooling compress report.pdf -O small.pdf
uv run pdftooling --version            # tool, Python and engine versions on one line
```

`uv run pdftooling --help` is the authoritative list of what is actually available at any moment — if a verb is not printed there, it does not exist yet.

**Page selection across verbs.** `split` always operates on the whole document and takes no `--pages`; to act on a subset of pages, use `extract` (keep a subset), `delete` (remove pages) or `reorder` (permute), each of which accepts `--pages`.

## When to use something else

Cells are read from each project's own README or documentation. "Not listed" means the feature does not appear in that source, not that it cannot be done.

| Tool | License | Built in | OCR | Office → PDF | Encryption | Windows | Pick it when |
|---|---|---|---|---|---|---|---|
| pdf-tooling | `Apache-2.0` | Python | yes (`tesseract`) | yes (LibreOffice) | yes | no; Linux and macOS on Apple silicon | you want the common chores behind a single CLI with a public JSON and exit-code contract, a global `--dry-run`, and nothing AGPL, GPL or LGPL on the call graph |
| qpdf | `Apache-2.0` | C++ | no; it does not render PDFs or extract text | not listed | yes | yes (release assets) | you need linearization, encryption, splitting, merging or inspection from a native binary or a C++ library. pdf-tooling reaches the qpdf library through `pikepdf` |
| pdfcpu | `Apache-2.0` | Go | not listed | not listed | yes | yes (release assets) | you need Windows binaries, a Go library, or commands pdf-tooling does not have: `bookmarks`, `attachments`, `portfolio`, `form`, `signatures`, `nup` and `booklet` |
| pdfly | `BSD-3-Clause` | Python, on pypdf | not listed | not listed | `decrypt` only; no encrypt command listed | not stated; pure Python | you want a small pure-Python CLI that can `sign` a PDF and verify it with `check-sign`, or lay pages out with `booklet` |
| OCRmyPDF | `MPL-2.0` | Python | yes; adding a text layer is its purpose | not listed | not listed | yes (native Windows install documented) | OCR is the whole job and you need `--deskew`, `--rotate-pages`, PDF/A output via `--output-type pdfa` or `--jobs` for multi-core runs; pdf-tooling's `ocr` offers `--lang`, `--dpi`, `--psm`, `--pages` and `--skip-text-pages` |

Sources:

- qpdf: <https://github.com/qpdf/qpdf> (README, license and release assets).
- pdfcpu: <https://github.com/pdfcpu/pdfcpu> (README feature and command lists, license and release assets).
- pdfly: <https://github.com/py-pdf/pdfly> (README command list and license; `pyproject.toml` dependencies) and <https://pdfly.readthedocs.io>. This row was re-read against pdfly `0.7.0` on `2026-12-01`.
- OCRmyPDF: <https://github.com/ocrmypdf/OCRmyPDF> (README features and options, license) and <https://ocrmypdf.readthedocs.io/en/latest/installation.html> (native Windows install).
- pikepdf: <https://github.com/pikepdf/pikepdf> (README: based on qpdf).
- pdf-tooling: this README, `pdftooling ocr --help` and `pdftooling doctor`.

Checked on `2026-10-08`.

## Output contract

Rendered payloads go to **stdout**; diagnostics, warnings and progress go to **stderr**. `-o` selects the shape and defaults to `table` when stdout is a terminal and `json` when it is not, so piping into `jq` needs no flag.

| Shape | Behaviour |
|---|---|
| `-o table` | An aligned, plain-text table. |
| `-o json` | One object, carrying `schema_version`. |
| `-o ndjson` | One object per item, one per line, **each line carrying its own `schema_version`** so a single streamed line is self-describing. |

`-o table` is the shape meant for a person reading a terminal. Its columns, their names, their order and the whole layout may change in any release, without a major version bump, so anything that parses output should ask for `-o json` or `-o ndjson` instead — the structured shapes this section freezes.

Errors are the one deliberate asymmetry: with `-o table` an error is a one-line `error: …` on stderr, but with `-o json`/`-o ndjson` it is an object on **stdout**, so a machine consumer reading stdout never has to also read stderr to learn that the run failed. That holds for **every** failure you can reach, an unknown flag and a missing argument included: those are usage errors (exit 2) carrying the same envelope, not a human `Usage:` block.

**A command group does not take the global block.** `meta` groups `meta get` and `meta set`, and the global flags are declared at the root and on every verb, never on a group — so `pdftooling meta -o json` is a usage error (exit 2) rather than a run. It names the two positions that do work: `pdftooling -o json meta get FILE` (before the group) and `pdftooling meta get FILE -o json` (after the subcommand).

**Global flags with no command at all** — `pdftooling -o json` — are an incomplete invocation and exit 2 as well, pointing at `--help`. `pdftooling` on its own, with no arguments, still prints help and exits 0.

### The collection key

Every `-o json` envelope that carries a collection of rows carries them under `items`. `doctor` and `info` additionally publish that same list under a name of their own, and both names are frozen: `doctor`'s `ports` is pinned by the plan's own `pdftooling doctor -o json | jq '.ports[] | select(.available == false)'` example, and `info`'s `documents` is its shipped shape. Neither is being renamed. The alias was added beside them so that a single `jq` expression works against every verb.

| Verb | Primary key | Universal alias | Relationship |
|---|---|---|---|
| every verb that returns an operation result | `items` | `items` | the same list |
| `info` | `documents` | `items` | the same list |
| `doctor` | `ports` | `items` | the same list |

`meta get` publishes a single document's report rather than a collection, so it has no row collection and names none.

Every `-o json` envelope also carries `exit_code`, `warnings` and `duration_ms`, on every verb. `warnings` is a list and is `[]` when empty — never `null`, never absent. `exit_code` is the code the process exits with for the run the envelope describes, and `duration_ms` is `0` on the verbs whose output must be reproducible byte-for-byte.

### A batch reports every input, and never denies a file it wrote

A multi-input run writing into `--out-dir` records **every input by name, in command-line order**, in the payload's collection — the inputs that succeeded and the input that failed alike. A failing input is recorded, the run continues, and the run exits `1` at the end; each row carries its own `ok`, `exit_code` and `message`. A row that succeeded names its artifact in `output`, and that path is on disk.

That includes an input that failed because of its password: its row carries `exit_code` `6`, and the run still exits `1`. A `--dry-run` that does not test a supplied password (see Exit codes) predicts such a row as planned.

**This is a behaviour change on a failure path, inside the pre-`1.0.0` window.** A multi-input `--out-dir` failure used to emit the error envelope — `{"schema_version": 1, "error": {…, "path": null}}`, with no collection at all — in place of the operation envelope, so the input that succeeded went unreported and the input that failed went unnamed even while its sibling's artifact sat on disk. A script that parsed such a failure by reading `payload["error"]` now finds `payload["items"]` instead. **`schema_version` stays `1`**: no key is renamed, removed, retyped or repurposed, and the error envelope itself is unchanged.

Failures that are properties of the invocation rather than of an input stay run-scoped and keep the error envelope: a usage error, a directory where a file was expected, a nonexistent input, a missing engine, and the refusals the safety gate raises. A missing engine fails identically for every input, so it stays a single accurate diagnosis carrying its own exit code rather than becoming a row per input that also changes what the process exits with. A single-input run likewise reports that item's own code, which is what keeps the per-input codes distinguishable at all.

### `schema_version` is `1`, and this is what would move it

`schema_version` is `1` and stays `1` for as long as the envelope changes only by **addition**. Adding a key never moves it; nor does adding a verb, an item field, or an output format. It increments on the first change a consumer that reads keys by name cannot survive, which is exactly this list:

- a published key is **renamed**;
- a published key is **removed**;
- a published key's **type** changes — including `[]` becoming `null`, or a scalar becoming an object;
- a published key's **meaning** changes while its name and type stay the same.

An increment **requires a major version bump**; a major version bump does not require an increment.

The structured shapes and the exit-code table below are **public API from v1.0.0**. Breaking either requires a major version bump and a `schema_version` increment. Pre-1.0 releases are explicitly still moving.

## Exit codes

Uniform across every verb.

| Code | Name | Meaning |
|---|---|---|
| 0 | `OK` | Success — including an empty-but-valid report. A `--dry-run` mirrors the code the real run would return, so it is not always `0` — except where an out-of-process engine decides the operand at load time, which a preview may not start, and except where a supplied password's correctness would decide it, which a preview declines to test; see the notes below this table. |
| 1 | `FAILURE` | The operation ran and failed — corrupt input, engine error, unwritable destination. |
| 2 | `USAGE` | Bad invocation — unknown flag, mutually exclusive flags, malformed page range, unknown subcommand, a global flag at a command group, or global flags with no command. |
| 3 | `ENGINE_MISSING` | A required engine or binary is unavailable. The message always carries an install hint. |
| 4 | `NO_INPUT` | Valid invocation, nothing to act on. |
| 5 | `REFUSED` | A safety gate declined. |
| 6 | `AUTH` | Password required, incorrect, or of the wrong kind. |

**The carve-out on code `0`, and its limit.** `convert` and `ocr` hand the operand to a system binary — `soffice` and `tesseract` — and a `--dry-run` may not start either: a preview writes nothing, anywhere, and starting an engine to look would break that. The spawn-free triage a preview does run decides the container, not the engine's verdict on the package inside it, so a readable, marker-bearing office document that `soffice` then refuses at load time predicts `0` and really exits `1`. Every dry item of those verbs therefore carries `engine_verified` set to `false` in its `detail`, so the preview never reads as an unqualified success. The limit is exact: the carve-out covers an out-of-process engine's decision about an operand, and nothing else.

**The carve-out on code `0` for a supplied password, and its limit.** Whether a password can be *resolved* — a flag, an environment variable, a terminal to prompt at — is decidable from existence alone, so a preview predicts it: an encrypted operand with no password to resolve predicts `6` and exits `6`. Whether a resolved password is *correct* is decidable only by trying it, and a preview that tried it would have read the secret inside the planning path and published a right-or-wrong verdict into plans that land in CI artifacts — **a preview must not become an oracle.** So an encrypted document reached with a resolvable but wrong password predicts `0` and really exits `6`, wherever the preview plans without opening it. Every dry item that names a password source therefore also carries `password_verified` set to `false` in its `detail`, so the preview never reads as a verified success. The limit is exact: the carve-out covers a supplied password's correctness, and nothing else.

**Damaged or unusual files.** Apart from those carve-outs, a preview can still answer a different code from the real run on some damaged or unusual files. The upgrade notes name known cases.

## Safety contract

- `--dry-run` plans and reports; it writes nothing, anywhere.
- Outputs never clobber. An existing target needs `-f/--force`. On a non-interactive run, overwriting in a multi-input invocation (`merge`, `delete`, `convert`, etc.) additionally requires `-y`: bulk (more than a single input) plus destructive (in-place or clobbering) on a non-terminal stdin is refused with exit 5 rather than prompted.
- Every write is write-to-temp-on-the-target-filesystem, `fsync`, then an atomic rename.
- A hard kill — `SIGKILL`, the kernel's OOM killer, or a CI timeout that escalates to `SIGKILL` — cannot be handled by any process, so it can leave hidden temp files named `.pdftoolkit-` followed by a short random suffix, mode `0600`, beside the destination. Your file is untouched: a temp is only ever renamed over it once complete. pdftooling never deletes these files, including on a later run into the same directory, because a leftover is the only evidence that a run was killed. `pdftooling doctor --strict`, run from a directory that contains the destination, lists them; delete them once no pdftooling run is writing to that directory.
- An output keeps the permission bits of the file it replaces, and a destination that did not exist is created at `0666 & ~umask` — what a shell redirect would have produced. The `.bak` sidecar keeps the original's bits too, so a backup is never more permissive than the file it backs up.
- Inputs are never mutated unless you pass `--in-place`, which writes a `.bak` sidecar first. `--no-backup` suppresses the sidecar and requires `--in-place` — on its own it is a usage error.
- An encrypted input is never written out unencrypted by default: the verbs that write a PDF from it — `rotate`, `extract`, `delete`, `reorder`, `merge`, `split`, `watermark`, `stamp`, `ocr`, `compress`, `repair`, `linearize`, `meta set` — refuse it unless `--allow-decrypted-output` is given (see What a write does not carry). A verb that writes no PDF (an extraction or report verb) is not gated, and `encrypt` and `decrypt` change encryption by design.
- A password is never accepted as a command-line value. `--password-file` takes a path or `-`, because `argv` is world-readable in `/proc` and lands in shell history.

## Compression ceiling

Structure-level compression plus optional image downsampling is the ceiling of a permissive stack: Ghostscript is AGPL-3.0+ and deliberately excluded, so `compress` builds on `pikepdf`/libqpdf object streams and an opt-in Pillow image pass instead. `--images downsample`'s resample threshold is computed against the page's own width in inches (the page box), never an image's placement rectangle, which under-downsamples a small image on a large page — a stated, conservative limitation.

## Render budget

No page of any PDF may make `rasterize` or `ocr` allocate a bitmap above `178,956,970` pixels (width times height). The budget is per page and is compared on the bitmap the renderer allocates, after the page's own crop box and `/Rotate` are applied; the renderer does not apply `/UserUnit`, so neither does the budget. A page over the budget refuses the whole run at exit `5` before anything is written, and `--dry-run` predicts the same refusal. The message names the page, its pixel size, the budget and the largest whole `--dpi` that fits (and the largest `--width`, under `--width`).

`rasterize --dpi` above `2400` (or not finite) and `--width` above `32768` exit `2`. `ocr` inherits the area budget and keeps its own `--dpi` range. Under `ocr --skip-text-pages`, a page that is not rendered is not measured.

The recourse is a lower `--dpi` or `--width`. There is no override.

The budget above bounds a page; a run is bounded too. At most `357,913,940` pixels render at once across all the workers of a `rasterize` run. When the largest planned page times the worker count would exceed that, fewer workers render (always at least `1`), and the run is never refused for it. The run says so in its `warnings` array, which is echoed on stderr as a `warning:` line beginning `render workers capped at`, and `--dry-run` predicts the same line. The files written are unchanged and the exit code is unchanged; a capped run is only slower. This was measured on Linux with CPython `3.14` and pypdfium2 `5.13.0`: a worker costs about `11` bytes per pixel worst case, bounded here at `13`, plus about `45` MiB per worker process and about `80` MiB for the parent. At the default `--threads`, a `rasterize` run therefore stays under about `5` GiB. The cap counts pixels whatever the colour mode, so `--grayscale` leaves the worker count unchanged even though it costs far less per pixel. `ocr` renders page by page in the main process, so its bound is the per-page budget. macOS RSS accounting was not measured.

## Encryption, passwords and permissions

`encrypt` writes AES-256 (revision 6) by default. `--legacy` selects RC4-128, which is cryptographically broken and exists only for readers that predate PDF 1.7 ExtensionLevel 3; it also leaves document metadata unencrypted, because the format cannot encrypt metadata without AES. Every cryptographic operation is libqpdf's, reached through `pikepdf`. This tool implements no cryptography of its own — no key derivation, no cipher, no password comparison.

**A password is never accepted as a command-line value.** There is no `--password`, no `--user-password` and no `--owner-password`: `argv` is world-readable in `/proc` and lands in shell history, so the harm would happen before the tool could refuse. Passing any of those three spellings is a usage error (exit 2) naming the three supported paths, in order of preference — in the separated form (`--password hunter2`) and in the joined one (`--password=hunter2`) alike, and the value is never echoed back in either:

| Path | Spelling | Notes |
|---|---|---|
| A file | `--password-file PATH`, `--owner-password-file PATH`, `--user-password-file PATH` | The first line only. A single trailing newline is stripped; no other whitespace is, because a password may legitimately end in a space. |
| Standard input | the same flags with `-` | One line. Only one slot may read from stdin per run. |
| The environment | `PDF_TOOLING_PASSWORD`, `PDF_TOOLING_OWNER_PASSWORD` | Consulted only when no flag was given for that slot. |
| A prompt | none | Only when stdin is a terminal. Never on a pipe, where it would hang. |

With none of those available the run exits **6** and writes nothing.

Run `chmod 600` on any password file. The tool warns when one is readable by group or other, and recommends exactly that — it warns rather than refuses, because refusing to read a 0644 file would break more scripts than it protects.

**The environment channel is weaker than a file, and this document says so rather than implying otherwise.** A process's environment is readable through `/proc/<pid>/environ` by any process running as the same user, and it is inherited by every child the tool spawns. A password file with restrictive permissions is the stronger choice; the environment variable exists because a CI system often has no better option.

No secure erasure is claimed, anywhere. A resolved password is held in a buffer that is zeroed after use, but Python may already have copied it while decoding the file, and swap and core dumps are outside a process's control. The same goes for the `.bak` sidecar and for temporary files: they are deleted, not shredded.

`encrypt --in-place` and `meta set --clear-all --in-place` each need one more word from you: they are the two places where the safety default and the security default point in opposite directions. The `.bak` sidecar is a copy of the **original**, so an in-place encryption would leave plaintext sitting next to the ciphertext, and an in-place `--clear-all` would leave every metadata field it removed sitting next to the cleaned file — silently. So both refuse (exit 5) unless you pass `--no-backup` (keep no copy) or `-y` (keep it, knowingly; the run then warns, naming the `.bak`).

### The permission vocabularies

`pdftooling info -o json` and `pdftooling permissions -o json` are **both public output**, and they spell some of their permission tokens differently. That is a documented divergence, not a defect to be tidied: both spellings shipped, both are `schema_version: 1` public API, and renaming either would break a published contract. So the crossing is published here instead. **`--allow` accepts the left column only** — the right column is `info`'s output spelling and is not an input token.

| `--allow` / `permissions` | `info` | `ISO 32000-1 Table 22` bit |
|---|---|---|
| `print` | `print` | `3` |
| `modify` | `modify` | `4` |
| `copy` | `copy` | `5` |
| `annotate` | `annotate` | `6` |
| `forms` | `fill-forms` | `9` |
| `accessibility` | `extract-accessibility` | `10` |
| `assemble` | `assemble` | `11` |
| `print-highres` | `print-high-resolution` | `12` |

The tokens spelled identically on both surfaces need no translation; the ones that diverge are the same bit under a different name. Without this table, a consumer that runs both verbs against the same encrypted document sees phantom differences on every file. The table is derived from the source constants by a test, so it cannot rot away from what the tool actually emits.

**Permission bits are advisory.** They are a request to the reader, not a lock: only cooperating readers honour them, any reader holding the file may ignore every bit, and a reader that can display a page can extract it. Encryption protects the content; the bits on their own protect nothing. `--allow` takes a comma-separated, repeatable list from `print`, `print-highres`, `copy`, `modify`, `annotate`, `forms`, `assemble`, `accessibility`, plus the exclusive `all` and `none`; omitting it grants nothing. `accessibility` is granted whatever you ask for — PDF 2.0 deprecated that bit and conforming readers always permit it — and `permissions` reports what the document actually grants rather than what was requested. **`print-highres` also grants `print`**: a reader permitted to print at full resolution may obviously print at low resolution, and the format has no spelling for “high but not low”, so asking for the one token grants two. That is the format's behaviour rather than this tool's choice, and it is disclosed at the flag that causes it instead of being left for `permissions` to reveal afterwards.

### What a write does not carry

A verb that rebuilds or rewrites a document does not carry everything its input held. A page command names what its output lacks in a warning: see **Dropped with a warning** below. `compress` does not always do so: see **Dropped without a warning**.

Written unencrypted from an encrypted input: `rotate`, `extract`, `delete`, `reorder`, `merge`, `split`, `watermark`, `stamp`, `ocr`, `compress`, `repair`, `linearize`, `meta set`.

Each of those verbs refuses an encrypted input by default: the run exits with the REFUSED code, names every encrypted input, and writes nothing — no output, no `.bak`, no temporary file — and `--dry-run` predicts the same refusal. `--allow-decrypted-output` permits the unencrypted output, and the warning still says so.

Carry the input's /Info and XMP packet unchanged: `rotate`, `extract`, `delete`, `reorder`, `split`, `watermark`, `stamp`, `ocr`, `compress`, `repair`, `linearize`, `meta set`, `encrypt`, `decrypt`.

The exception is `compress` with `--images downsample` or `--images recompress`: it drops both, without a warning.

`merge` carries the first input's /Info and XMP packet; each other input whose metadata is not carried is named in a warning, and a later input that needs a password is reported as not checked. `split` carries them into every part. Nothing in them is rewritten: the producer entry, the dates and the XMP packet are the input's. To write an output without them, run `meta set --clear-all` on it.

The trailer /ID is half carried. Each verb named in the previous list keeps the first element of the input's /ID, and `merge` keeps its first input's. All of them except `meta set` write a new second element, so an output can be matched to its input but not mistaken for it.

**Dropped with a warning.** `rotate`, `extract`, `delete`, `reorder`, `split`, `merge`, `watermark`, `stamp` and `ocr` drop files attached to the document, tags (which screen readers use), the document language, page labels, layer settings, the document's own scripts, the opening page, view settings, output intents (which PDF/A needs) and other document-level entries. They also drop bookmarks. `merge` writes its own, see `--bookmarks`; with `preserve`, the ones it keeps have their title and page, but not their colour, style or place on the page. A form is no longer a form: filled-in values and the names of fields can be missing from the output, and some viewers do not show values that are still there. Links to a name in the same file lead to the top of the right page, not to the place on it; the run does not say so. They lead nowhere if the file has a `/Dests` dictionary, an older way to store names, if the name is written in a way that the output does not keep, as can happen with accented letters, or if they are not plain links, for example those of a form button. A form button, or another action that is not a plain link, can also lead nowhere if it goes straight to a page, and so does any link to a page that is not in the output; the run does not say so. If inputs of `merge` use the same link name, as files made with LaTeX often do, links in a file can lead to a page of another file. The run names each input whose links can do that, unless an input needs a password, could not be read fully, or has too many links to check. If `merge` gets a file in parts, as in `a.pdf:1-3 b.pdf a.pdf:4-9`, links between the parts lead nowhere; the run does not say so. Names that only links from outside the file use, as in `report.pdf#chapter2`, are dropped too; the run does not name them.

The run names what it drops, in a single line for each input, for example `report.pdf: rotate does not carry the input's 2 attached files, bookmarks and tags to its output`. An opening page or view settings are named only next to something else. If an input needs a password to read, the line says that it was not checked. Of the file given to `stamp --from`, only layer settings are named: a hidden layer in it can become visible. Otherwise only the drawing of its page is wanted. `1.6.0` and earlier versions drop the same and do not say so.

**Dropped without a warning.** `compress` with `--images downsample` or `--images recompress` drops the title, the author and the rest of /Info, the XMP packet, attached files, tags, the document language, page labels, layer settings, the document's own scripts, the opening page, view settings and output intents. Bookmarks and forms stay.

Without layer settings, a layer that was switched off becomes visible. If you need any of this, keep the original. `compress` without those modes, `repair`, `linearize`, `encrypt`, `decrypt`, and `meta set` without `--clear-all` keep all of it.

`meta set --clear-all` empties the document-level /Info dictionary and removes the document-level XMP packet from the file: the output keeps no copy of either, referenced or not, and is written as a single revision. It leaves page-level XMP, /PieceInfo, annotation authors, embedded-file metadata and the trailer /ID in place, and `meta get` reports those. It cannot be combined with a field flag or `--clear-producer`: run it first, then set fields in a second run. Before 1.1.1, `--clear-all` unlinked the packet but left a copy of it in the file as an unreferenced object, which `meta get` and most tools do not show; a file cleared by an earlier version still holds that copy.


`encrypt` and `decrypt` change encryption by design. With `--allow-decrypted-output`, an owner-only input needs no password for any of this; a password that is supplied must open it. The encryption that is dropped, what the page commands drop, and in `merge` the metadata of the other inputs, is reported as a `warnings` entry and as a `warning:` line on stderr, and `--dry-run` predicts the same lines. Without `--allow-decrypted-output`, `--in-place` on an encrypted input leaves it untouched; with it, the ciphertext is replaced, and the `.bak` keeps it unless `--no-backup` is given.

### `--password-file` is global: honoured or refused, never silently ignored

`--password-file` (and its resolution siblings — the `PDF_TOOLING_PASSWORD` environment variable and the interactive prompt) is declared on **every** verb, because any of them may meet a password-protected input — including the report-only ones. A verb that can open an encrypted document uses the resolved password there to read it (the output it writes is not encrypted; see What a write does not carry), on the SAME first-hit-wins chain `encrypt`/`decrypt` already document above; a verb that structurally cannot use a password (it takes no document operand, or it already declares its own dedicated password flag) refuses it up front, at exit **2**, naming the flag rather than accepting it and doing nothing — the same "declared but silently inert" shape this tool refuses for every other global flag (see the safety contract above). There is no hand-maintained list of which verbs fall into which group here: run the verb's own `--help` to see the flag declared, or try it — a verb that cannot honour it says so immediately, before any document is opened.

A supplied password is checked even when the document would open without one: an owner-only document that the supplied password does not open is an authentication failure on every verb, exactly as a wrong user password is.

`decrypt` round-trips the **page tree** byte for byte: the decoded content streams, the page dictionaries and every embedded image's raw bytes come back identical. The whole file does not, and nothing here claims it does — `/ID`, `/Encrypt`, the trailer, the cross-reference table and object numbering all legitimately change on any resave.

## OCR and Office conversion

`ocr` and `convert` are the two verbs that depend on a system binary rather than a Python wheel — the two verbs `pdftooling doctor` can legitimately report as unavailable.

`ocr` drives the **tesseract** binary. For every selected page it renders the page, recognises a text-only layer, and overlays that layer on the **original** page object — the page's own image is never re-rendered, and a byte-level check proves the image stream is identical before and after. `--skip-text-pages` leaves a page that already has extractable text untouched (no render, no OCR call). This build ships whatever tessdata language packs the host has installed; `--lang` is validated against exactly that list (`pdftooling doctor`), and a pack that is not installed exits 3 with an install hint naming it. No accuracy or confidence claim is made anywhere in this tool — `ocr` is described here by its engine, not by a quality promise.

`convert` drives headless **LibreOffice** (`soffice`) to turn an office document into a PDF. Each invocation gets its own isolated LibreOffice profile directory and converts into a private scratch location first — LibreOffice never writes to the destination directly, and the destination is only touched through this tool's one write chokepoint. An exit 0 from `soffice` having produced no output file is treated as a failure here, not a success, because that is a real and well-known LibreOffice failure mode. `--timeout` bounds one conversion; on expiry the whole process group is killed, so no `soffice.bin` daemon is left running. Each throwaway profile is pre-seeded so that LibreOffice loads no linked image, remote or local, never updates links on load, runs no macros and disables OLE/DDE active content, and the document is handed over by absolute path.

**What this does not cover.** The hardening above is verified against a narrow engine and document scope, and nothing here claims more:

1. LibreOffice still **parses** the untrusted document in-process. A parser defect in LibreOffice is not mitigated here, and the conversion runs with the caller's network access and filesystem permissions. For untrusted input, run `convert` without network (for example in a container with no network, or under `unshare -n`).
2. Only Writer documents (ODT and DOCX) are proven by a test. Spreadsheet and presentation vectors such as `WEBSERVICE()` and external references rely on the seeded settings without a test.
3. The macro and active-content settings are seeded but not exercised by a test.
4. Fonts come from the host: a document cannot fetch a font, but output appearance depends on the installed fonts, and fonts embedded in the document are still parsed.
5. Hyperlinks remain clickable links in the PDF. They are not followed during conversion.
6. The `soffice` child inherits the caller's environment (tracked as `B-427`).
7. The settings were verified against LibreOffice 24.2.7.

## Upgrading to 1.6

A `1.5.x` invocation or script that relied on any of the following observes a different exit code, message or output at `1.6`. These changes ship in `1.6.0`.

**Pages you removed can still be in files made with 1.5 or earlier.** `extract`, `delete`, `split`, and `merge` with a page selection could leave a page that you did not keep inside the new file, with its text, if a kept page referred to it, for example with a link in a table of contents. `stamp --from` could do the same with other pages of the stamp file. Viewers do not show such a page, but it can be read from the file. Make these files again from the originals with `1.6.0`. Do not try to clean an old file by picking its pages again. If you no longer have the originals, the advisory says what you can do. Treat files you have shared as if they still held those pages. See [`GHSA-5ccr-cm6p-qc3f`](https://github.com/ArmandoHerra/pdf-tooling/security/advisories/GHSA-5ccr-cm6p-qc3f).

**Images of pages you removed can still be in the file, with 1.6.0 too.** If the pages of a PDF share their list of images, as in files from LibreOffice, the same commands copy the whole list. Images, drawings with their words, replacement text, layer names and fonts of the other pages can then stay in the file. Viewers do not show them. To remove them, write the result again, to a new file, with `pdftocairo -pdf` or with Ghostscript's `pdfwrite` and `-dAutoRotatePages=/None`; the advisory has the full commands. Clean the file before you protect it with a password. Never use the same name for the input and the output: that destroys the file, and both tools still exit `0`. Do not use Ghostscript for files made with 1.5 or earlier. Both lose form fields and many things that do not show on the page, and `pdftocairo` also links, attached files, the text of notes and highlights, the title and the author, so check the result. `compress`, `repair` and `linearize` do not remove them. Treat files you have shared as if they still held this content. This is not fixed yet. See [`GHSA-46pv-8mq3-p466`](https://github.com/ArmandoHerra/pdf-tooling/security/advisories/GHSA-46pv-8mq3-p466).

Find the commands you use in the first table. The second table lists damaged and unusual files that `1.6` refuses, and which commands refuse them.

| Command | In 1.5.x | In 1.6 | What to do |
|---|---|---|---|
| `extract`, `delete`, `split`, and `merge` with picked pages | kept an article, a reading path from page to page, also when only some pages of its document were picked | keep an article only if every page of its document is picked | if you need the articles, keep the original |
| `extract`, `delete`, `split`, `merge`, `rotate`, `reorder`, `watermark`, `stamp`, `ocr`, and `compress` with `--images downsample` or `--images recompress` | wrote no trailer `/ID`; `compress` with those modes replaced the input's `/ID` with an unrelated value | the output keeps the first element of the input's `/ID` (for `merge`, the first input's; for `split`, the same in every part) and gets a new second element. If the input has no `/ID`, nothing changes from `1.5.x` | re-record stored checksums of these outputs. A tool that groups files by the first `/ID` element now sees an output as a version of its input |
| `stamp`, `watermark`, `ocr` | `stamp` could draw a note of the stamp page (such as a link or a stamp annotation) wrongly, give it a wrong link, leave it out, or add it more than once. These commands could change a page that was not chosen, if it shares its list of notes or its resources with a chosen page | each note of the stamp page is there once, with its own drawing, a web link leads to its own address, and only the chosen pages change. Some stamps therefore look different from `1.5.x` | if the stamp page has notes, or you used `--pages`, make the file again from the original and compare both files |
| `watermark`, `stamp` | `--dry-run` did not mention selected pages that have no content, although the real run warned about them | the dry run gives the same `blank page(s) with no content stream: …` warning as the real run. It does not open an input that needs a password, so the warning is still missing there | allow the new entry if a script expects an empty `warnings` array |
| `compress` with `--images downsample` or `--images recompress` | damaged some images and still exited `0`, for example `2-bit` and `4-bit` greyscale images, which came out black, and images with a soft mask of a different size, which lost their transparency | `2-bit` and `4-bit` images in `DeviceGray` keep their look. Images with such a soft mask are left as they are and counted in `images_skipped`. **Other kinds are still damaged,** see Known losses. A file with such images may shrink less, or grow | compress these files again from the originals, and look at the result. If an image is wrong, or the output is larger than the input, use `--images keep` |
| `compress` with those modes, on a PDF that needs a password, with `--allow-decrypted-output` | ended in a Python traceback with exit `1`, even with the correct password | works with the correct password. Without a password, or with a wrong password, a run on that file alone exits `6`; in a batch it is a failed item, and the run exits `1` | expect `6` where a script took `1` to mean "password missing or wrong" |
| `compress --dry-run` with those modes | did not decode the images, and could say `0` where the real run failed | runs the image pass in memory and gives the real run's exit code. It does not open an input that needs a password, and can still say `0` there | expect it to take about as long as the real image pass |
| `meta get`, `info`, `merge --bookmarks preserve`, and `compress` with those modes | garbled some text that is stored as UTF-8: `meta get` and `info` in the document information, the others in bookmark titles with characters such as `漢字` | the text comes out as the input holds it | remove any workaround for the garbled text |
| `encrypt` | printed the `--allow all` advice on most refused runs too, and a password file's notices twice if it held both passwords | a refused run does not print the advice, unless the password itself is rejected (exit `2`). Notices print once | read the exit code, not stderr |

**Files that 1.6 refuses.** Some commands of `1.5.x` could read such files. Now the commands named here exit `1` with an error and write nothing, except that `split` can leave the parts it wrote before it met the damage. "Most commands" means `info`, `text`, `tables`, `rasterize`, `meta get`, `meta set`, `extract`, `delete`, `rotate`, `reorder`, `split`, `merge`, `watermark`, `stamp` (either input), `ocr`, and `compress` with `--images downsample` or `--images recompress`.

| Kind of file | Refused by | What to do |
|---|---|---|
| damaged: an object stream has a damaged list of offsets | most commands. A command stops only if it needs a damaged part, so `--dry-run` or `info` can still exit `0` | run `repair` first, then check that its output still has its text. `repair` fails on some of these files. If the file needs a password, `repair` needs it too, and `--allow-decrypted-output` |
| valid or damaged: the file has a second index (cross-reference table) for newer readers, and that index is over a size limit of pypdf | most commands, and their `--dry-run` | run `repair` first, then check its output, as above |
| valid or damaged: lists or dictionaries nested about `490` levels deep or more | most commands, and their `--dry-run` | there is no way round this, and `repair` does not help. Some commands of `1.5.x` finished on such files, but could cut the nested part or lose a page's text with only a warning. We know of no program that writes such files |
| valid: a very large image written inside the page content (over `18,750,000` pixels in colour, or `75,000,000` as a grey JPEG), or an image whose ICC colour profile gives its number of colours as a reference and names no alternate colour space, or names it by reference too | only `compress` with `--images downsample` or `--images recompress`, and its `--dry-run` | use `--images keep`, which is unchanged |
| damaged: the trailer `/ID` is not a list | only `meta set`, also with `--dry-run` or `--clear-all` | run `repair` first |
| valid or damaged: an author or other entry of the document information has to stay but cannot be copied. It is damaged, refers to itself, is a list of over `100,000` items, or is nested about `330` levels deep or more | only `meta set`, and its `--dry-run` | `--clear-all` still works. `repair` helps if the entry refers to itself, but not with the long list or the nesting |

`repair`, `linearize`, `encrypt`, `decrypt`, `permissions`, and `compress` without those modes still accept many of the files that most commands refuse. **The file they write can lack some of the text, without an error,** in `1.5.x` too, so check the output. Given a password, some previews do not open the file, and can still say `0`. Other damaged PDFs that `1.5.x` read may also be refused, in the same way.

**Known losses.** These runs exit `0` and give no error, so keep the original:

- **An object number of more than `64` digits,** in a damaged file whose cross-reference table must be rebuilt. The object is missing from the output, or an older version of it comes back, and `info` can say that a page has no text. `repair`, `linearize`, `encrypt`, `decrypt`, and `compress` with `--images keep` lose it too, as they did in `1.5.x`. **For the other commands that write a PDF, the missing object is new in `1.6`:** `1.5.x` kept it, or exited `1`. An older version could come back in `1.5.x` too. Do not use `--no-backup` on such a file, and check the output.
- **`compress` with `--images downsample` or `--images recompress` on a file that needs a password.** `1.5.x` ended in a traceback there. Now it works, but if the file's index is damaged, a page can be without its text. Compare the output with the original in a viewer.
- **Some images, in `compress` with `--images downsample` or `--images recompress`,** in `1.5.x` too. `2-bit` and `4-bit` images can come out black, unless they are in `DeviceGray` or `DeviceRGB`, or use a palette of grey or RGB colours. `16-bit` images can come out as noise. Images in a spot colour or in `Lab`, or with a palette of such colours, can get wrong colours or come out black. Images with a palette of `CMYK`, `CalGray` or `CalRGB` colours, or with a palette that `/Decode` changes, can get wrong colours too. Images with a mask (`/Mask`) can lose their transparency. Some `JPEG 2000` images, and rare kinds of the others, can be damaged too. They are not counted in `images_skipped`. PNG pictures that img2pdf put into a PDF can be such images. Use `--images keep` for such files.
- **Colours of images with a colour profile, in `compress` with `--images downsample` or `--images recompress`,** in `1.5.x` too. When such an image is re-encoded, its profile is dropped. With an sRGB profile, that alone hardly changes an `8-bit` image. With others, such as Adobe RGB, the colours can shift visibly, and nothing reports it. Images in `CalGray` or `CalRGB` can change their brightness in some viewers. Use `--images keep` for such files.
- **Attached files, tags, bookmarks, forms and more,** in `1.5.x` too. Commands that build a new document around the pages, such as `rotate`, `merge` and `ocr`, drop parts of the input. So does `compress` with `--images downsample` or `--images recompress`, which also drops the title and the author. **What a write does not carry** lists them.

**Check files you made with 1.5.** Some faults in `1.5.0` changed a file without a warning and exited `0`. They are fixed in `1.6.0`, but files already written stay as they are. `stamp`, `watermark` and `ocr` could remove the text of a page you did not select, or of a drawing, if it shared its content with the page they wrote on. `meta set` could lose the author or another entry, or put something else in its place, if the file stored that entry as a separate object. If you still have the originals, compare the text of every page, and the document information.

**Errors in place of tracebacks.** These runs ended in a Python traceback with exit `1` and no JSON. Except where a line says otherwise, they still exit `1`, now with a `could not read PDF: …` error, so read the `error` object:

- `extract`, `delete`, `split`, `merge`, `rotate`, `reorder`, `watermark` and `stamp` no longer end in a traceback on files with many pages that link to each other. They now exit `0`. `meta set` still refuses them.
- `compress` with `--images downsample` or `--images recompress`, on: some files and images whose data is cut short; an image that decodes to nothing or has a width or height of `0`; an unknown filter; content over pypdf's limits on size or number of parts. A batch now goes on with its other files. If the file is only too large, use `--images keep`.
- `compress` with those modes, on an image that needs a tool that is not installed: JBIG2 needs `jbig2dec`, and Brotli needs the `brotli` package. The PDF is not damaged. The error names what is missing: install it, or use `--images keep`.
- `watermark`, `stamp` and `ocr`, on page content over the same limits. Their `--dry-run` does not read page content and still says `0`.
- `text`, `tables`, `rasterize`, `merge`, `split`, `extract`, `delete`, `rotate`, `reorder`, `watermark` and `stamp` (either input), on a PDF that needs a password and has some kinds of damage to its page tree. `meta set` did so on a PDF whose catalog has no `/Pages`.
- `stamp`, `watermark`, `ocr`, `rotate` and `info --pages-detail`, on some pages with a null list in their resources, such as `/XObject null`, or a list with a wrong generation number. A null list is valid, and these runs now exit `0`, as they do with a wrong number on `/ProcSet`. With a wrong number on another list, a `--dry-run` can still say `0`.
- `meta set`, on an XMP packet that is stored as hex, ASCII85, LZW or RunLength. It now exits `0`, writes the other fields and leaves the XMP as it is. The real run warns about it; the dry run does not.

This list covers only the cases it names. Some other damaged or unusual PDFs still end a command in a Python traceback with exit `1`. For `compress` with those `--images` modes this includes some valid images, for example, with `recompress`, an image with a side over `65,500` pixels. On such files `compress --dry-run` can now end that way too, where `1.5.x` said `planned`; the real run failed in `1.5.x` as well.

**Security.** `1.6.0` closes `11` security advisories that pypdf's authors have published against `6.21.4`, the only pypdf version `1.5.0` can use. `CVE-2026-150312` and `CVE-2026-145085` are among them. Most are about a crafted PDF that makes the library use a lot of memory. **`1.6.0` does not fix every known issue.** `compress --images downsample` and `compress --images recompress` still read every image size that `1.5.0` read, so GHSA-rfv5-695j-j993, GHSA-g7p9-v9rc-c6rj and `CVE-2026-137549` stay open there. On 2026-12-30, pypdf also listed these, which are fixed only in later versions that `1.6.0` does not accept: GHSA-q6rc-4jr6-xr5p, GHSA-qhwx-25gm-r8w7, GHSA-cqgj-xrgp-fjxw, GHSA-897p-rv66-3vvf, GHSA-rvrg-hgq3-7xhv, GHSA-rv89-cpj4-746j and GHSA-m4fq-qgr7-wgc4. `1.5.0` has all of these open issues too, except GHSA-m4fq-qgr7-wgc4, which is new in pypdf `7.2.0`. All are about large memory usage. If you process PDFs from people you do not trust, run the tool with a limit on memory and time. pypdf's current list: https://github.com/py-pdf/pypdf/security/advisories

**Requirements.** `1.6.0` requires `pypdf[crypto]>=7.2.0,<7.3`; `1.5.0` allowed `>=6.21.4,<7`. It also requires `typer>=0.12,<0.29`; `1.5.0` allowed `>=0.12,<1`. If `1.5.0` was installed with typer `0.29` or later, the wording of exit `2` errors for an invalid option value changes, including `error.message` in the JSON output; the exit code does not. An environment that pins `pypdf<7` or `typer>=0.29` cannot also install `1.6.0`: change the pin, or install pdf-tooling in an environment of its own.

`schema_version` stays `1`, the published exit-code table is unchanged (the runs above answer codes the table already lists), and no verb or flag was removed. The test-only, CI-only and website-only changes in this release have no script-observable effect.

Re-derived at `051c4ef` on `2026-12-31`.

## Upgrading to 1.5

A `1.4.x` invocation or script that relied on any of the following observes a different exit code, message or output at `1.5`. These changes shipped in `1.5.0` on 2026-11-02.

| In 1.4.x | In 1.5 | What to change |
|---|---|---|
| `--dry-run` of `compress` (except with `--images downsample` or `--images recompress`), `linearize`, `watermark`, `stamp` and `meta set` on a damaged PDF said `planned` and exited `0`, with or without a password; `stamp --dry-run` also exited `0` for a `--from` file the real run refuses | the dry run reads the document in memory with the verb's own engine and answers with an error instead of `planned`: `1` for a damaged input, although for some kinds of damage its result can still differ from the real run's, and for `stamp` a `--from` that is encrypted with no password answers `6` with `--allow-decrypted-output` and `5` without it, and a damaged `--from` answers `1`, naming `--from` and checked before the main input. Nothing is written. A supplied password is still never tested by a preview, so an encrypted input with a wrong password still predicts `0` (`password_verified: false`) | a script that treated a dry-run `0` as "this input is fine" should now expect `1` (or `6` for the `--from` case with `--allow-decrypted-output`); a dry run of `linearize` or `compress` now costs about what the real run's read costs |
| `watermark --dry-run` and `stamp --dry-run` answered `0` with `planned` for a `--pages` value the real run refuses (`abc`, a number beyond the last page, `0`, a negative index past the start, an empty string) and for a `stamp --from-page` beyond `--from`'s page count | the dry run resolves the page selection as the real run does: those cases answer exit `2` with the real run's `usage` error envelope, byte for byte, and a selection that matches no page answers `4`. An occupied `-O` (`5`), an unreadable or encrypted input (`1`, `6`) and a bad `--from` still answer first; an input locked behind a supplied password keeps the `password_verified: false` exception | fix the `--pages` or `--from-page` value; a script that treated the dry-run `0` as validation of the selection should expect `2` (or `4`) |
| `create` drew a ZapfDingbats square (■) for every control character other than newline, carriage return, tab and form feed (ESC, BEL, VT, NUL, DEL and the rest of the C0 range), exited `0` and reported `warnings: []`; for characters outside the font's encoding its single warning named only the first, as `(first: U+XXXX on line N)` | each such control character draws `?` in the chosen font, so the output bytes change for such input. The run's warning names every replaced character once as a `U+XXXX` code point, in first-occurrence order, and ends `(first on line N)`, for example `5 character(s) outside the font's WinAnsi encoding were replaced with '?': U+6F22, U+001B, U+007F, U+1F600 (first on line 1)`; line ends CR, LF and CRLF count alike, and `--dry-run` predicts the same entry. The exit code is unchanged. Text made only of drawable characters produces the same bytes, and `watermark` is unchanged | nothing for drawable text; a consumer that asserts an empty `warnings` array for `create`, or that matched the old `(first: U+XXXX on line N)` suffix, should match `(first on line N)` and allow the new entry. Remove control characters from the input if you do not want the `?` |
| Log records on stderr (our own and a third-party engine's, at any verbosity) wrote control characters from a file name or document string raw, so a hostile `WARNING:` or `DEBUG:` record could drive the terminal | every control code point in a log record except TAB and LF shows as a visible escape (`\x1b`, `\x07`, `\r`). Redaction still runs first. `-o json` and `-o ndjson` stdout, every envelope key, every exit code and every file a verb writes are unchanged | a script that matched a raw ESC or BEL in a log record on stderr should match the `\x1b` / `\x07` text |
| `--dry-run` of `compress`, `repair`, `linearize`, `split`, `extract`, `delete`, `rotate`, `reorder`, `encrypt`, `decrypt`, `watermark`, `stamp`, `meta set`, `convert`, `ocr`, `rasterize`, `text` and `tables` printed no `atomicity degraded` line and published no such `warnings` entry for a symlinked or cross-device destination, although the real run did | the dry run prints the same `warning: atomicity degraded: …` line on stderr and publishes the same entry in `warnings` as the real run. The prediction compares devices only, so a dry run still writes nothing; an `--out-dir` the real run would create first is not predicted, because the real run does not warn there. `merge`, `create` and `compose` already did this. Same-device runs, real runs and exit codes are unchanged | a consumer that asserts an empty `warnings` array on a dry run across filesystems should allow the new entry |

`schema_version` stays `1`, the published exit-code table is unchanged (the dry runs above now answer codes the table already lists), and no verb or flag was removed. The test-only, build-only and website-only changes in this release have no script-observable effect.

The first row was corrected on 2026-12-25, after runs of published `1.5.0`: the limit on `compress --images`, the note that a result can still differ from the real run's, and the exit codes for an encrypted `--from`.

Re-derived at `7ceb349` on `2026-11-01`.

## Upgrading to 1.4

A `1.3.x` invocation or script that relied on any of the following observes a different exit code, message or output at `1.4`. These changes shipped in `1.4.1` on 2026-10-31.

| In 1.3.x | In 1.4 | What to change |
|---|---|---|
| A write whose destination resolves onto another filesystem (for example an `--out-dir` or `-O` path through a symlink to another mount) printed `warning: atomicity degraded: …` on stderr, but the result envelope's `warnings` held only the other warnings (or was empty) | every warning the atomic writer prints to stderr is also an entry in the envelope's `warnings`, for every writing verb. New entries are appended after the existing ones (existing entries keep their order) and are deduplicated by exact string. `--dry-run` of `merge`, `create` and `compose` predicts the entry; the other dry runs print no such line and publish none. Stderr, exit codes and error envelopes are unchanged and no key is added | nothing for a consumer that reads `warnings` as a list of strings; a consumer that asserts the exact list, or an empty list, for a write across filesystems should allow the new entry |
| `meta get` and `info` reported a `/Root /Metadata` packet that does not parse (truncated, or an unbound `dc:` prefix) as `xmp: null` with `warnings: []`, the same spelling as a file with no packet, and `meta get --xmp` hid the raw bytes too. A valid packet whose only `rdf:Description` has a non-empty `rdf:about` (such as `uuid:…`, common in Acrobat output) read as an all-empty `xmp` with false `/Info` disagreements | for an unparseable packet `meta get` carries `xmp: null` plus a single `warnings` entry, echoed on stderr as a `warning:` line: `XMP packet present but its fields are not reported: the XMP packet is not well-formed XML (--xmp shows the raw packet)`; `meta get --xmp` returns the stored packet in `xmp_raw`, and `info`'s `xmp` is the packet text. A `rdf:about="uuid:…"` packet now reads its fields. `meta get` prints each of its warnings to stderr as `warning: <text>` in every output format; a run with no warning prints nothing to stderr, as before. Exit code `0`, no key added, packet-less output byte-identical | treat `xmp: null` without that warning as "no packet", and `xmp: null` with it as "a packet is present but unreadable"; read `xmp_raw` (via `--xmp`) for the bytes. A script that parsed `info`'s `xmp` as always absent for such a file should expect text |
| `error:` and `warning:` lines on stderr, and the `-o table` output of `text` and `tables`, wrote control characters from a file name, a document's text or a table cell raw, so a name such as `nope<ESC>[31m<BEL>.pdf` reached the terminal as live escape sequences | every control code point in those lines is shown as a visible escape (`\x1b`, `\x07`, `\r`): the `error:` lines (including `info`'s per-file line), every `warning:` line (the envelope loop, `text`, `tables`, the writer's own lines, and `meta get`'s warning lines), and the `text` and `tables` table output. TAB and LF stay literal in `text` bodies and messages. `-o json` and `-o ndjson` stdout, every envelope key, every exit code and every file a verb writes (`text -O`, `tables --out-dir`) are unchanged | a script that matched a raw ESC or BEL in stderr or in table output should match the `\x1b` / `\x07` text. `pdftooling text a.pdf -o table > a.txt` now writes the escaped text where the document held a control character: use `-O` or `-o json` to get the raw characters |
| `decrypt` with no password available said `no password password available: pass --password-password-file PATH …`, naming a flag that does not exist | the message reads `no password available: pass --password-file PATH (or '-' to read one line from stdin), set the matching environment variable, or run on a terminal to be prompted`. Exit code `6` is unchanged | a script that matched the old text should match `no password available`; use `--password-file` |
| `encrypt --in-place` on an already-encrypted input answered with the plaintext-backup refusal ("would leave an UNENCRYPTED copy at <name>.bak; pass --no-backup"), including where the directory is not writable | it answers `this document is already encrypted; run 'pdftooling decrypt' first` first, with the input as the error `path`. Exit code `5` is unchanged, and `--dry-run` predicts the same message | decrypt the input first. A script that matched the old text for this case should match `already encrypted` |
| `meta get` on a file whose `/Prev` cross-reference chain is cyclic or broken reported `prior_revisions` with no sign that it was a guess | `meta get` carries a `warnings` entry, echoed as a `warning:` line, saying `prior_revisions may be too high: the file's cross-reference chain (/Prev) is cyclic or broken, so earlier revisions were counted from its startxref keywords`; `prior_revisions` is then an upper estimate. Exit code `0`, no key added | treat `prior_revisions` as an upper bound when that warning is present |

The `atomicity degraded` row describes `1.4`. From `1.5`, the dry runs of the other writing verbs predict that entry too: see the `atomicity degraded` row of `## Upgrading to 1.5` above.

`schema_version` stays `1`, the published exit-code table is unchanged (the `encrypt --in-place` change moves which refusal answers first, within the existing code `5`), and no verb or flag was removed. The changelog date correction (`B-552`) and the tests added with these changes have no script-observable effect.

The first `1.4` release on PyPI is `1.4.1`: `v1.4.0` was tagged but never published. `1.4.1` also requires pypdf `>=6.21.4`, which clears the denial-of-service advisories published against `6.21.2`.

Re-derived at `04872b4` on `2026-12-01`.

## Upgrading to 1.3.1

A `1.3.0` invocation or script that relied on any of the following observes a different exit code or message at `1.3.1`. These changes are on `main` and ship in the first `1.3.1` release.

| In 1.3.0 | In 1.3.1 | What to change |
|---|---|---|
| `watermark --text` drew a ZapfDingbats square (■) for every character the built-in font cannot draw (CJK, emoji, most non-Latin scripts, and control characters such as a newline, a tab or ESC), exited `0` and reported `warnings: []` | each such character draws `?` in Helvetica-Bold, and the run carries a `warnings` entry, echoed on stderr as a `warning:` line, naming every replaced character as a `U+XXXX` code point (for example `--text: 2 character(s) outside the font's WinAnsi encoding were replaced with '?': U+6F22, U+1F600`); `--dry-run` predicts the same entry. The exit code is unchanged, and a `--text` made only of drawable characters produces the same output byte for byte | nothing for drawable text; a consumer that asserts an empty `warnings` array for `watermark`, or that matched the old squares, should allow the new entry. Use `--text` with characters the font can draw, because the watermark only ever draws those |
| `meta set --clear-all` combined with a field flag (`--title`, `--author`, `--subject`, `--keywords`, `--creator`, including an empty `--title ""`) exited `0` in both modes and silently dropped the value; combined with `--clear-producer` it also exited `0`. On the precedence cells it answered `5` (the `--in-place` refusal, an existing `-O` target), `6` (a missing password) or `1` (a corrupt input) | the combination exits `2` with the `usage` error envelope, a message naming `--clear-all` and every other flag supplied, and `--dry-run` answers the same envelope; no output file or `.bak` is written. The `--in-place` refusal (`5`), `--in-place --no-backup` or `-y` (`0`), an existing `-O` target (`5`), a missing password (`6`) and a corrupt input (`1`) now answer `2` for the combination only. A missing source (`4`), the encrypted-input gate (`5`) and `--clear-all` alone are unchanged | run `meta set --clear-all` first, then set the fields in a second run; a script that relied on the `0` (the value was never written) or on the old `5`, `6` or `1` for this combination should expect exit `2` |

The `meta set` row in the 1.3 table below covers a `--clear-all --title <value>` that holds undecodable bytes; for a value that decodes, the combination is the `1.3.1` row above.

`schema_version` stays `1`, the published exit-code table is unchanged, and no verb was removed. The demo GIF re-render and the changelog-history test changes in this release have no script-observable effect.

Re-derived at `cccd4fe` on `2026-10-29`.

## Upgrading to 1.3

A `1.2.x` invocation or script that relied on any of the following observes a different exit code, message or timing at `1.3`. These changes are on `main` and ship in the first `1.3` release.

| In 1.2 | In 1.3 | What to change |
|---|---|---|
| `rasterize` ran `--threads` workers whatever the page size; at A4 `--dpi 1360` the default worker count peaked near `15` GB | when the largest planned page times the worker count would exceed `357,913,940` pixels, fewer workers render, a `warnings` entry and a `warning:` stderr line name the count, and `--dry-run` predicts it. Exit codes and the files written are unchanged | nothing; a consumer that asserts an empty `warnings` array for `rasterize` should allow an entry beginning `render workers capped at`. Lower `--dpi` or `--width` to render with more workers |
| `compress` printed the saving with the sign of a gain: `message` read `(+97.8%)` for a shrink and `(-10.1%)` for growth | the message prints the size change: `(-97.8%)` for a shrink, `(+10.1%)` for growth, so the sign flips for the same files. Only the `message` text changes; `bytes_before`, `bytes_after` and every key are unchanged | a script that parses the percentage out of the `compress` message must expect the flipped sign; better, read `bytes_before` and `bytes_after` instead of the text |
| `merge` said `1 pages selected` for a single page in its per-item message; `merge --help` documented a `--fail-fast` that no verb declares; `--quiet --help` did not say that result `warning:` lines still print | the message reads `1 page selected`; `merge --help` no longer mentions `--fail-fast` (passing it is still a usage error, exit `2`); the `--quiet` help says result `warning:` lines still print, and its behaviour is unchanged | a script matching the old per-item text should match `page` with an optional `s`; drop any `--fail-fast` from `merge` calls (it never worked) |
| `meta set` with a `--title`, `--author`, `--subject`, `--keywords` or `--creator` value holding bytes the command-line encoding cannot decode (a lone surrogate in Python): the real run exited `1` with a raw `UnicodeEncodeError` traceback and no envelope, while `--dry-run` predicted `0` (or `1` for a corrupt input, where the real run also exited `1`) | both modes refuse at exit `2` with the `usage` error envelope, naming the option, the byte, its position and the encoding; nothing is re-encoded. The check answers before the target, document and password tiers, so for such a value an existing `-O` without `--force` (`5` to `2`), `--clear-all --in-place` without `--no-backup` or `-y` (`5` to `2`), an encrypted input with `--allow-decrypted-output` and no password (`6` to `2`), `--clear-all --title <value>` (`0` to `2`, the value was silently ignored) and a corrupt input (`1` to `2`) now exit `2`. A missing source stays `4` | pass values that decode (re-encode the argument as UTF-8 text); a script that handled the old exit `1` or traceback for this case should expect exit `2` and the envelope. Valid non-ASCII values behave as before |

`schema_version` stays `1`, the published exit-code table is unchanged, and no verb was removed.

Re-derived at `6980609` on `2026-10-27`.

## Upgrading to 1.2

A `1.1.x` invocation or script that relied on any of the following observes a different exit code or message at `1.2`. These changes shipped in `1.2.0` on 2026-10-08.

| In 1.1 | In 1.2 | What to change |
|---|---|---|
| `meta set --clear-all --in-place` exited `0` and kept a `.bak` sidecar holding the original /Info and XMP packet, with no warning; `-y` changed nothing | refused at exit `5` before anything is written (no output, no `.bak`; the input is byte-identical); `--dry-run` predicts the same `5` | pass `--no-backup` to keep no copy, or `-y` to keep the `.bak` knowingly — the run then warns, naming it. `meta set --in-place` without `--clear-all` is unchanged |
| a multi-input run (`compress`, `delete`, `extract`, `reorder`, `rotate`, `ocr`, `text`, `tables`, `rasterize`) in which an input failed on its password exited `6` | it exits `1`, like any other failing input; the input's row still carries `exit_code` `6`. A single-input run still exits `6` | read `items[].exit_code` to tell a password failure from another failure; do not branch on the run's `6` for a batch |
| an owner-only encrypted input with a `--password-file` that does not open it exited `0` on `rotate`, `delete`, `extract`, `reorder`, `merge`, `split`, `watermark`, `stamp`, `meta set` (under `--allow-decrypted-output`), `info` and `meta get`, and `6` on the others | it exits `6` on every verb; in a batch, that input's row fails with `6` and the run exits `1` | supply the owner password, or run owner-only inputs without `--password-file` |
| in a multi-input `text` or `tables` run, an owner-only input with a non-matching password ended the whole run with the error envelope | the input is reported as a failed row and the other inputs are processed | read the per-item rows |

`schema_version` stays `1`, the published exit-code table is unchanged, and no verb was removed.

Re-derived at `1ffa890` on `2026-10-08`.

## Upgrading to 1.1

A `1.0.1` invocation or script that relied on any of the following observes a different exit code or message at `1.1`. These changes shipped in `1.1.0` on 2026-10-07.

| In 1.0.1 | In 1.1 | What to change |
|---|---|---|
| `rasterize` or `ocr` on a page whose bitmap is larger than `178,956,970` pixels allocated it (several GB for a hostile page box) or died on a raw `MemoryError` at exit `1`; `--dry-run` predicted `0` | the whole run is refused at exit `5` before anything is written, naming the page, its pixel size, the budget and the largest `--dpi` that fits; `--dry-run` predicts the same `5`. This includes `ocr --dpi 1200` on `A3` or larger pages, which is now refused | lower `--dpi` (or `--width`) to the value the message names; for `ocr --dpi 1200` on `A3` or larger pages, pass a lower `--dpi`. There is no override |
| `rasterize --dpi` accepted any positive value, including `nan` and `inf`, and `--width` any positive integer | `--dpi` above `2400` or not finite, and `--width` above `32768`, exit `2` | pass a value inside the range |
| `convert` loaded images a document links to (a URL or a local file) and rendered them into the PDF | linked images are not loaded, and the PDF shows LibreOffice's placeholder; images stored inside the document are unaffected | embed the images in the document before converting |
| a verb that writes its output unencrypted (`rotate`, `extract`, `delete`, `reorder`, `merge`, `split`, `watermark`, `stamp`, `ocr`, `compress`, `repair`, `linearize`, `meta set`) wrote a plaintext output from an encrypted input at exit `0`, with only a warning — an owner-only input with no password at all, and an encrypted `stamp --from` source | the run is refused at exit `5` before anything is written, naming every encrypted input; a batch with any encrypted input is refused whole, and `--dry-run` predicts it | pass `--allow-decrypted-output` where a decrypted output is intended; the exit code is then 1.0.1's, and the output carries the input's /Info and XMP (see the metadata row) with a W-ENC warning naming each encrypted input, a `stamp --from` source included |
| `--in-place` (including `--no-backup`) on an encrypted input replaced the ciphertext with plaintext | refused at exit `5`; the input is left byte-identical and no `.bak` is made | as above |
| such a run with an encrypted input and a missing or wrong password, a missing sibling input, a malformed page range or another in-verb usage error exited `6`, `4`, `3` or `2` | exits `5` first; the other codes answer once `--allow-decrypted-output` is given | scripts that branch on `6` for an encrypted input of these verbs add the flag |
| `rotate`, `extract`, `delete`, `reorder`, `merge`, `split`, `watermark`, `stamp` and `ocr` wrote an output whose /Info held only `/Producer: pypdf` and no XMP packet, and warned that the input's were not carried | the output carries the input's /Info and XMP packet unchanged (`merge`: the first input's; `split`: into every part); the warning is gone except for `merge`'s other inputs | to publish a document without its metadata, run `pdftooling meta set --clear-all` on the output; do not rely on a page operation to strip it |

`schema_version` stays `1`, the published exit-code table is unchanged, and no verb was removed.

Re-derived at `14d839a` on `2026-10-07`.

## Upgrading to 1.0.0

A `0.3.1` invocation, script or import that relied on any of the following stops working, or observes a different shape, at `1.0.0`. Beyond this table, the sole remaining movement in this file's contract is the `-o table` row under `## Output contract`, which no longer describes an ANSI-styling behaviour the renderer never had.

| In 0.3.1 | In 1.0.0 | What to change |
|---|---|---|
| the deprecated `pdftoolkit` console script (and its hyphenated sibling) | removed — the shell reports command not found | use `pdftooling` or `pdf-tooling` |
| `PDF_TOOLKIT_PASSWORD` / `PDF_TOOLKIT_OWNER_PASSWORD` | `PDF_TOOLING_PASSWORD` / `PDF_TOOLING_OWNER_PASSWORD` | rename the variable anywhere a script or CI job sets it — an unrecognised name is not an error, so the password is silently unread and the run exits `6` |
| `PdfToolkitError` as the public base exception | `PdfToolingError` | update any `except`/`import` naming the old class |
| `info` on a nonexistent input nested the failure inside `documents[0].error` | the same input returns a top-level `error` key and no `documents` key | read `error` at the top level; the exit code stays `4` |
| `convert --dry-run` over a batch containing an item the real run fails on predicted a clean batch | the preview now predicts the real run's own exit code and per-item `ok` | do not trust a `--dry-run` result captured before the upgrade |
| `--no-color`, and the `NO_COLOR` environment variable it honoured | removed — the flag is not declared, so passing it is an unknown-flag usage error that exits `2` carrying the usual envelope, and `NO_COLOR` is read nowhere | drop both from any script, alias or CI job. Neither ever changed a byte of output: this tool emits no ANSI styling at all, deliberately |
| `-O` or `--out-dir` naming a destination that was also an input of the same run overwrote that input under `-f`, at exit `0` with `"ok": true` and no `.bak` sidecar | the run is refused at exit `5`, naming the destination and the input it collides with; no flag reaches it | point the destination somewhere that is not an input. A script that relied on the old behaviour was destroying its input irreversibly |
| every file written landed at mode `0600`, whatever the destination's prior mode and whatever the umask | an overwrite preserves the destination's existing permission bits, and a newly created file gets `0666 & ~umask` | set `umask` where a specific mode matters. Files this tool writes are no longer forced private |

`schema_version` stays `1`, the published exit-code table is unchanged, and no verb was removed.

Re-derived at `d3fca0c` on `2026-09-15`.

## Naming

The names below are this project's contract. They differ deliberately, and a reader
citing any of them should cite the table rather than the prose around it.

| Kind | Name |
|---|---|
| PyPI distribution | `pdf-tooling` |
| Repository | `pdf-tooling` |
| Import package | `pdf_tooling` |
| Console script | `pdftooling` |
| Aliases | `pdf-tooling` |

**Why the names differ.** The PyPI distribution is `pdf-tooling` because `pdf-toolkit`
sits too close to names already on PyPI, and the distribution called `pdftoolkit` there
is an unrelated GPL-3.0 project that is not this software. The repository followed the
distribution; the import package and the console script followed it in turn, once the
deprecated aliases below made moving a published surface safe.

**The deprecated console scripts.** `pdftoolkit` and `pdf-toolkit` were migration
aliases for `pdftooling`/`pdf-tooling` — same behaviour, same exit codes — each
printing one line on stderr naming the replacement. Both are removed at `v1.0.0`.

**Release history, so the install lines above can be read against it.** `v0.1.0` was
git-install-only and was never published to PyPI under either name; `v0.1.1` is the
first published release, as `pdf-tooling`; `v0.2.0` is the first published under the
renamed repository; `v0.3.0` is the first release to ship the renamed `pdftooling`
console script and the `pdf_tooling` import package. The old `pdf_toolkit` import
package was renamed away entirely at that release, not kept as an alias. `pdftoolkit`
and `pdf-toolkit` shipped as deprecated console-script aliases from that same release.

## Development

**Current phase:** Phase 1 (v1) complete — per-spec status lives in `ai_plans/pdf-tooling/specs/SPEC-INDEX.md`; history in `changelog.md`.

```bash
make test      # run the test suite
make ci        # the full local gate: format, lint, types, tests, licenses, SAST, CVEs
```

`make help` lists every target. `make ci` is a **subset** of CI, run with the same commands — it does not predict CI. What runs locally, what does not, and why is declared in `.github/gate-parity.toml` and printed by `make ci`'s own epilogue on every run. No target degrades to a weaker substitute or exits 0 when its check did not run.

Contributions are accepted under the Developer Certificate of Origin (`git commit -s`). See `CONTRIBUTING.md` for the commit conventions and `TESTING.md` for how to run each suite.

## Releases

Every release is built and published by CI from a tag. Publication uses PyPI Trusted
Publishing over OIDC: the workflow holds no upload token at all, so nothing can be
published from a developer's machine.

The wheel and the sdist both carry attested provenance on PyPI, served from PyPI's
integrity endpoint beside each file. You can verify that the artifact you installed was
built from this repository, by this workflow, at the tag it claims.

## Known issues

Found a bug? Open an issue: <https://github.com/ArmandoHerra/pdf-tooling/issues>. A report
that names the verb, the flags, the input and what you expected is enough to act on, and
`pdftooling doctor` output helps whenever an engine is involved. Every fix that ships is
recorded in `changelog.md`, written by the commit that made it.

Security reports go through the private channel described in [`SECURITY.md`](https://github.com/ArmandoHerra/pdf-tooling/blob/main/SECURITY.md), not a public issue.

### Known limitations

- **Platforms:** there is no Windows build, and macOS support is Apple silicon only; see **Getting Started**.
- **Compression:** it is structural plus an opt-in image pass, not a rewrite of the page content; see **Compression ceiling**. The image pass drops the title, the author, attached files and more without a warning; see **What a write does not carry**.
- **`ocr` and `convert`:** they depend on system binaries that `pdftooling doctor` reports on; see **OCR and Office conversion**.
- **`convert`:** it parses the untrusted document in-process, so run it without network for input you do not trust; see **OCR and Office conversion**.
- **Permission bits:** they are advisory, and a reader that can display a page can extract it; see **Encryption, passwords and permissions**.
- **Oversized pages:** a page whose bitmap would exceed the render budget is refused, not shrunk; see **Render budget**.
- **`watermark --text` and `create`:** they draw only characters the built-in font's WinAnsi encoding covers; any other character draws `?` and is named in a warning. `create` keeps a newline, carriage return, tab and form feed as layout, and does not check its `Symbol` and `ZapfDingbats` fonts.
- **Page selection:** images and drawings of pages you removed can stay in the output, where viewers do not show them, if the pages share their list of images. The upgrade notes say how to remove them, and the open advisory is in [the list of security advisories](https://github.com/ArmandoHerra/pdf-tooling/security/advisories).
- **`rasterize` and `ocr`:** they do not see what is typed into form fields.
- **Page operations:** they carry the input's metadata unless told otherwise, but drop attached files, tags, bookmarks and more, and name them in a warning; see **What a write does not carry** under **Output contract**.

## License

Apache-2.0 — see `LICENSE` and `NOTICE`. `THIRD_PARTY_LICENSES` is generated from the resolved environment and ships in both the sdist and the wheel. `pdftk` is GPL-licensed; this project is **Apache-2.0**, and its engine policy forbids anything under AGPL, GPL or LGPL from appearing as an import, an optional extra, or a `subprocess` fallback.
