"""PDF-187 -- a retry of `Install engines` starts at the next mirror, not the stalled one.

PDF-147 bounds and retries the apt fetch, but every attempt started at the same
mirror, so a slow mirror failed all three (ledger `ae19c17972`). These arms run the
step's own `run:` text with the REAL `apt-get`, against local signed mirrors, as an
ordinary user inside a private apt root. Nothing is installed: `dpkg` is a logger.

Paths are re-derived locally from `REPO_ROOT`; nothing is imported from
`test_ci_fetch_bounds` (the PDF-45 independence convention).
"""

from __future__ import annotations

import hashlib
import http.server
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
CI_WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PACKAGES: Final[tuple[str, ...]] = ("tesseract-ocr", "tesseract-ocr-eng", "libreoffice-writer")
TOOLS: Final[tuple[str, ...]] = ("apt-get", "dpkg-deb", "gpg", "gpgconf", "openssl")
ATTEMPT_S: Final[str] = "2"
BLOB: Final[int] = 200_000
TRICKLE_CHUNK: Final[int] = 1_000

DEBIAN_ONLY: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or (
        os.environ.get("GITHUB_ACTIONS") != "true"
        and any(shutil.which(tool) is None for tool in TOOLS)
    ),
    reason="needs Linux with apt-get, dpkg-deb, gpg, gpgconf and openssl",
)
NOT_ON_THE_FULL_JOB: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    os.environ.get("GITHUB_JOB") == "engines-present",
    reason="runs on the ubuntu `test` legs; this job has no spare time in its 30-minute budget",
)


def _step() -> dict[str, Any]:
    doc = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    found = [
        s for s in doc["jobs"]["engines-present"]["steps"] if s.get("name") == "Install engines"
    ]
    assert len(found) == 1, f"'Install engines' matched {len(found)} times, expected 1"
    return dict(found[0])


def _run(*argv: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True, env=env).stdout


def _build_repo(root: Path, gnupg: Path, *, version: str = "1.0") -> None:
    """A flat-pool, one-suite apt repository signed by the key in `gnupg`."""
    (root / "pool").mkdir(parents=True)
    stanzas = []
    for name in PACKAGES:
        tree = root.parent / f"tree-{root.name}-{name}"
        (tree / "DEBIAN").mkdir(parents=True)
        control = (
            f"Package: {name}\nVersion: {version}\nArchitecture: all\n"
            "Maintainer: t <t@t.invalid>\nDescription: t\n"
        )
        (tree / "DEBIAN" / "control").write_text(control, encoding="utf-8")
        (tree / name).write_bytes(os.urandom(BLOB))
        deb = root / "pool" / f"{name}_{version}_all.deb"
        _run("dpkg-deb", "-Znone", "--root-owner-group", "-b", str(tree), str(deb))
        body = deb.read_bytes()
        stanzas.append(
            f"{control}Filename: pool/{deb.name}\nSize: {len(body)}\n"
            f"SHA256: {hashlib.sha256(body).hexdigest()}\n"
        )
    index = root / "dists" / "t" / "main" / "binary-amd64" / "Packages"
    index.parent.mkdir(parents=True)
    index.write_text("\n".join(stanzas), encoding="utf-8")
    body = index.read_bytes()
    release = root / "dists" / "t" / "Release"
    stamp = time.strftime("%a, %d %b %Y %H:%M:%S UTC", time.gmtime())
    release.write_text(
        f"Suite: t\nCodename: t\nDate: {stamp}\nArchitectures: amd64\nComponents: main\n"
        f"SHA256:\n {hashlib.sha256(body).hexdigest()} {len(body)} main/binary-amd64/Packages\n",
        encoding="utf-8",
    )
    env = {**os.environ, "GNUPGHOME": str(gnupg)}
    _run(
        "gpg",
        "--batch",
        "--clearsign",
        "-o",
        str(release.with_name("InRelease")),
        str(release),
        env=env,
    )


@pytest.fixture(scope="module")
def signed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, Path]]:
    """(repo, public key). The secret key stays in a temporary home whose agent is stopped."""
    base = tmp_path_factory.mktemp("mirror")
    gnupg = base / "g"
    gnupg.mkdir(mode=0o700)
    env = {**os.environ, "GNUPGHOME": str(gnupg)}
    try:
        _run(
            "gpg",
            "--batch",
            "--passphrase",
            "",
            "--quick-gen-key",
            "t@t.invalid",
            "ed25519",
            "sign",
            "never",
            env=env,
        )
        key = base / "key.asc"
        key.write_text(_run("gpg", "--armor", "--export", env=env), encoding="utf-8")
        _build_repo(base / "repo", gnupg)
        yield base / "repo", key
    finally:
        subprocess.run(["gpgconf", "--kill", "all"], env=env, check=False)


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ssl.SSLContext]:
    """(CA file, server context): a throwaway self-signed certificate for 127.0.0.3."""
    base = tmp_path_factory.mktemp("tls")
    cert, key = base / "ca.pem", base / "ca.key"
    argv = "openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2"
    san = ("-subj", "/CN=127.0.0.3", "-addext", "subjectAltName=IP:127.0.0.3")
    _run(*argv.split(), *san, "-keyout", str(key), "-out", str(cert))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return cert, context


class _Mirror:
    """One mirror on its own loopback address. `trickle` serves pool/ too slowly to finish."""

    def __init__(
        self,
        host: str,
        root: Path,
        *,
        trickle: bool = False,
        context: ssl.SSLContext | None = None,
    ) -> None:
        self.paths: list[str] = []
        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 -- http.server's required name
                outer.paths.append(self.path)
                super().do_GET()

            def copyfile(self, source: Any, outputfile: Any) -> None:
                if not (trickle and "/pool/" in self.path):
                    shutil.copyfileobj(source, outputfile)
                    return
                try:
                    while chunk := source.read(TRICKLE_CHUNK):
                        outputfile.write(chunk)
                        outputfile.flush()
                        time.sleep(0.1)
                except OSError:
                    return  # the attempt was killed, which is the point

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.httpd = http.server.ThreadingHTTPServer(
            (host, 0), partial(Handler, directory=str(root))
        )
        self.httpd.daemon_threads = True
        if context is not None:  # the handshake runs in the handler thread, not in accept()
            self.httpd.socket = context.wrap_socket(
                self.httpd.socket, server_side=True, do_handshake_on_connect=False
            )
        scheme = "http" if context is None else "https"
        self.url = f"{scheme}://{host}:{self.httpd.server_address[1]}/"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def debs(self) -> int:
        return sum(path.endswith(".deb") for path in self.paths)

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _install(
    tmp_path: Path, key: Path, mirrors: list[_Mirror], ca: Path | None = None
) -> tuple[int, str, str]:
    """Run the step's text with the real apt-get in a private root: (rc, output, dpkg log)."""
    root = tmp_path / "apt"
    for sub in ("state/lists/partial", "cache/archives/partial", "etc", "stubs"):
        (root / sub).mkdir(parents=True)
    (root / "state" / "status").touch()
    listing = root / "etc" / "apt-mirrors.txt"
    listing.write_text(
        "".join(f"{m.url}\tpriority:{n}\n" for n, m in enumerate(mirrors, 1)), encoding="utf-8"
    )
    (root / "etc" / "t.sources").write_text(
        f"Types: deb\nURIs: mirror+file:{listing}\nSuites: t\nComponents: main\nSigned-By: {key}\n",
        encoding="utf-8",
    )
    dpkg_log = root / "dpkg.log"
    dpkg_log.touch()
    for name, body in (("sudo", 'exec "$@"'), ("dpkg", f'echo "$*" >> "{dpkg_log}"')):
        stub = root / "stubs" / name
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
    (root / "apt.conf").write_text(
        f"""#clear APT::Update::Pre-Invoke;
#clear APT::Update::Post-Invoke-Success;
Dir::State "{root}/state"; Dir::State::status "{root}/state/status"; Dir::Cache "{root}/cache";
Dir::Etc "{root}/etc"; Dir::Etc::sourcelist "{root}/etc/t.sources"; Dir::Log "{root}";
Dir::Bin::dpkg "{root}/stubs/dpkg"; Debug::NoLocking "1"; APT::Sandbox::User "";
APT::Architecture "amd64"; APT::Architectures {{ "amd64"; }}; Acquire::Languages "none";
Acquire::https::CAInfo "{ca or ""}";
""",
        encoding="utf-8",
    )
    step = _step()
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env.update({k: str(v) for k, v in step["env"].items()})
    env.update(
        ENGINES_UPDATE_ATTEMPT_S=ATTEMPT_S,
        ENGINES_DOWNLOAD_ATTEMPT_S=ATTEMPT_S,
        ENGINES_MIRROR_LIST=str(listing),
        APT_CONFIG=str(root / "apt.conf"),
        PATH=f"{root}/stubs{os.pathsep}{os.environ['PATH']}",
    )
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8")
    done = subprocess.run(
        ["bash", "-e", str(script)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.returncode, done.stdout + done.stderr, dpkg_log.read_text(encoding="utf-8")


def test_both_fetch_commands_take_the_skip_options_and_nothing_edits_the_mirror_list() -> None:
    """F1: every line naming `sudo`, `skip` or `pkgs` is pinned: no option or edit fits in."""
    step = _step()
    assert step["env"].get("ENGINES_MIRROR_LIST") == "/etc/apt/apt-mirrors.txt"
    named = [x.strip() for x in step["run"].splitlines() if re.search(r"\b(sudo|skip|pkgs)\b", x)]
    dead = "http://127.0.0.1:9"
    assert named == [
        "pkgs=(tesseract-ocr tesseract-ocr-eng libreoffice-writer)",
        "skip=()",
        'sudo timeout -s KILL "${ENGINES_UPDATE_ATTEMPT_S}" apt-get update "${skip[@]}" &&',
        'sudo timeout -s KILL "${ENGINES_DOWNLOAD_ATTEMPT_S}" '
        'apt-get install -y --download-only "${skip[@]}" "${pkgs[@]}"',
        f'skip+=(-o Acquire::Retries=0 -o "Acquire::http::Proxy::${{slow}}={dead}" '
        f'-o "Acquire::https::Proxy::${{slow}}={dead}")',
        'sudo apt-get install -y --no-download "${pkgs[@]}"',
    ]


@DEBIAN_ONLY
@NOT_ON_THE_FULL_JOB
def test_two_slow_mirrors_are_left_in_turn_and_the_third_installs(
    tmp_path: Path, signed: tuple[Path, Path], tls: tuple[Path, ssl.SSLContext]
) -> None:
    """F2: a slow http and a slow https mirror are cut; attempt 3 fetches and dpkg is reached."""
    repo, key = signed
    ca, context = tls
    mirrors = [
        _Mirror("127.0.0.2", repo, trickle=True),
        _Mirror("127.0.0.3", repo, trickle=True, context=context),
        _Mirror("127.0.0.4", repo),
    ]
    try:
        rc, out, dpkg = _install(tmp_path, key, mirrors, ca)
    finally:
        for mirror in mirrors:
            mirror.close()
    assert rc == 0, out
    assert "leaving 127.0.0.2; the next attempt starts at 127.0.0.3 (PDF-187)" in out, out
    assert "leaving 127.0.0.3; the next attempt starts at 127.0.0.4 (PDF-187)" in out, out
    assert [m.debs() for m in mirrors] == [1, 1, len(PACKAGES)], out
    assert all(f"/{name}_1.0_all.deb" in dpkg for name in PACKAGES), dpkg


@DEBIAN_ONLY
@NOT_ON_THE_FULL_JOB
def test_a_mirror_with_the_wrong_bytes_is_refused_after_a_failover(
    tmp_path: Path, signed: tuple[Path, Path]
) -> None:
    """F3: the alternate serves other bytes under the signed names: red, and dpkg never runs."""
    repo, key = signed
    forged = tmp_path / "forged"
    shutil.copytree(repo, forged)
    for deb in (forged / "pool").iterdir():
        deb.write_bytes(os.urandom(deb.stat().st_size))
    mirrors = [_Mirror("127.0.0.2", repo, trickle=True), _Mirror("127.0.0.3", forged)]
    try:
        rc, out, dpkg = _install(tmp_path, key, mirrors)
    finally:
        for mirror in mirrors:
            mirror.close()
    assert rc != 0 and "::error title=Install engines::" in out, out
    assert mirrors[1].debs() >= 1, out
    assert "::warning title=apt mirror list::" in out, out
    assert dpkg == "", dpkg
