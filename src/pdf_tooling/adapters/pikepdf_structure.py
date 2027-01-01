"""``StructureEngine`` secondary adapter — pikepdf (qpdf).

Selected **by capability, never by name** (D-04). ``pikepdf`` declares the
tokens the pypdf primary cannot honestly claim — ``linearized``, ``repair``,
``linearize``, ``object-streams``, ``robust-encryption`` — and a caller that
needs one asks the registry for the capability:

    ports.structure.require_structure(capability="linearized")

That is the whole adapter-selection seam, and it is deliberately the only one:
a verb that hard-coded "use pikepdf" would work, and would also make the choice
unauditable and impossible to redirect when the right backend changes.

``pikepdf`` bundles libqpdf under **MPL-2.0**, which ``PLAN.md`` §12 R-11
records as permitted and which the CI licence gate's ``AGPL|GPL|LGPL`` deny
pattern deliberately does not match. MPL-2.0 is file-level copyleft: obligations
attach to modified MPL files, and this product neither modifies nor vendors it.

``doctor`` still prints **six** rows. This adapter is named inside
``StructureEngine``'s ``detail``, never given a row of its own.

**PDF-12 real implementations (`compress`/`repair`/`linearize`).** The
conventional one-call PDF compressor is AGPL-3.0+ and excluded by
``PLAN.md`` §7.2 — object streams plus stream recompression via this
adapter's own ``compress()``, over libqpdf, is the replacement, not a
workaround. Every operation here works entirely over ``io.BytesIO``: input
bytes in, candidate bytes out, and the one filesystem write stays
``safety.AtomicWriter``'s alone (this module never opens a file itself).
Recovery warnings for ``repair`` come from ``pikepdf.Pdf.get_warnings()`` —
never a ``qpdf`` CLI shell-out, which HC-1 forbids even for a convenience.
"""

from __future__ import annotations

import codecs
import hashlib
import io
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, TypedDict, TypeVar

from pdf_tooling.adapters import AdapterProbe, package_probe, restore_standard_streams
from pdf_tooling.errors import AuthError, FailureError
from pdf_tooling.output.logging import get_logger
from pdf_tooling.ports.structure import (
    PASSWORD_HINT,
    PERMISSION_TOKENS,
    CarriageFacts,
    CompressOutcome,
    DocumentPart,
    EncryptionFacts,
    ImageXObjectFacts,
    NameUse,
    RepairOutcome,
    StructuralFacts,
    algorithm_name,
)
from pdf_tooling.secret import Secret

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    import pikepdf

__all__ = ["ADAPTER", "CAPABILITY_SUMMARY", "PikepdfStructureAdapter"]

#: `Pdf.get_warnings()` messages are prefixed with the stream repr, e.g.
#: ``"stream <_io.BytesIO object at 0x...>: file is damaged"`` or
#: ``"stream <_io.BytesIO object at 0x...> (object 5 0, offset 439): EOF..."``.
#: The address is per-process noise, never a fact about the document, so it is
#: stripped before a warning reaches `OperationResult.warnings` — otherwise
#: every repair report would carry a non-deterministic memory address.
_WARNING_PREFIX_RE: Final = re.compile(r"^\S+ <[^>]+>(?:\s*\([^)]*\))?:\s*(.*)$")

_NAME: Final[str] = "pikepdf"
_DISTRIBUTION: Final[str] = "pikepdf"
_MODULE: Final[str] = "pikepdf"

_CAPABILITIES: Final[frozenset[str]] = frozenset(
    {"linearized", "repair", "linearize", "object-streams", "robust-encryption"}
)

#: Rendered into ``StructureEngine``'s ``detail`` so ``doctor`` states what the
#: secondary is *for*, not merely that it exists.
CAPABILITY_SUMMARY: Final[str] = "repair, linearize, object-streams, encryption"

#: PDF-13 -- `PLAN.md` §5.7's `--allow` vocabulary mapped to libqpdf's own
#: permission fields. Verified against `pikepdf.Permissions()._fields` at
#: pikepdf 10.12.0 / libqpdf 12.3.2 before it was written, not recalled from a
#: document. `print-highres` also implies `print` (`print_lowres`): a reader
#: that may print at full resolution may obviously print at low resolution,
#: and the format has no spelling for "high but not low".
_PERMISSION_FIELDS: Final[dict[str, str]] = {
    "accessibility": "accessibility",
    "annotate": "modify_annotation",
    "assemble": "modify_assembly",
    "copy": "extract",
    "forms": "modify_form",
    "modify": "modify_other",
    "print": "print_lowres",
    "print-highres": "print_highres",
}

#: ``EncryptionInfo.stream_method`` -> the ``/CFM`` spelling
#: :data:`~pdf_tooling.ports.structure.ENCRYPTION_ALGORITHMS` is keyed by.
#: ``none`` is /V 1 and 2, which predate crypt filters; ``unknown`` is absent
#: on purpose, so an unrecognised handler yields ``None`` and a warning rather
#: than a guess.
_CFM_BY_STREAM_METHOD: Final[dict[str, str]] = {
    "none": "",
    "rc4": "/V2",
    "aes": "/AESV2",
    "aesv3": "/AESV3",
}


def _password_refusal(password: Secret | None, *, verb: str) -> AuthError:
    """PDF-37 -- a message that DIFFERS, byte for byte, between "none
    supplied" and "rejected" (AC6). pikepdf's own ``PasswordError`` does not
    distinguish the two cases -- a missing password and a wrong one raise
    the identical exception -- so the distinction is made HERE, from
    whether a secret was ever offered to :meth:`Secret.reveal` above.
    """
    if password is None:
        return AuthError(f"a password is required to {verb} this document; {PASSWORD_HINT}")
    return AuthError(f"the supplied password did not unlock this document; {PASSWORD_HINT}")


def _log_password_verification(password: Secret | None, *, verified: bool) -> None:
    """PDF-52 (`0f230317ef`) -- the DEBUG record ``pypdf_structure.py:366``'s
    ``_unlock_with_password`` already ships, at this file's own unlock sites:
    the resolution SOURCE (``password.source``, safe-to-log by construction)
    and whether it verified, as one record, emitted at the point the outcome
    becomes known.

    A no-op when nothing was ever supplied: there is no source to name and
    nothing was checked, so there is nothing to disclose -- mirrors
    ``_unlock_with_password``'s own ``password is None`` branch, which
    raises before it would ever log.

    The ONE seam every one of this adapter's unlock sites -- ``compress``,
    ``repair``, ``linearize``, ``read_encryption``, ``decrypt`` -- calls, so
    a verb added on top of any of them inherits the record for free (D4):
    none of the five call sites decides whether to log by its own verb name,
    only by whether a secret reached the engine call at all.
    """
    if password is None:
        return
    logger = get_logger("adapters.pikepdf")
    logger.debug("password resolved from %s; password_verified: %s", password.source, verified)


class PikepdfStructureAdapter:
    """The pikepdf-backed ``StructureEngine`` secondary."""

    kind: Final[str] = "python-package"

    @property
    def adapter_name(self) -> str:
        return _NAME

    def capabilities(self) -> frozenset[str]:
        return _CAPABILITIES

    def probe(self) -> AdapterProbe:
        return package_probe(_MODULE, _DISTRIBUTION)

    def is_linearized(self, path: Path) -> bool:
        """Whether *path* is linearized ("fast web view").

        A document this adapter cannot open is reported as **not linearized**
        rather than raising: ``info``'s authoritative read is the primary
        adapter's, and a secondary that could veto the whole report by failing
        on one optional field would make an optional field mandatory.
        """
        import pikepdf

        logger = get_logger("adapters.pikepdf")
        try:
            with pikepdf.Pdf.open(str(path)) as pdf:
                return bool(pdf.is_linearized)
        except pikepdf.PasswordError:
            logger.debug("%s: password-protected, reporting linearized=false", path)
            return False
        except (pikepdf.PdfError, OSError, ValueError) as error:
            logger.debug("%s: linearization unreadable (%s)", path, error)
            return False

    def compress(self, data: bytes, *, password: Secret | None = None) -> CompressOutcome:
        """The `"object-streams"` capability (D-12.1/D-12.2).

        Always runs the same structural pass -- ``compress``'s bare form and
        its `--lossless` form differ only in whether `ops/optimize.py` acts
        on the returned :class:`StructuralFacts`, never in what this method
        does. ``before``/``after`` are computed unconditionally: both are
        decode-free (D-12.3), so the cost is paid whether or not the caller
        enforces the guarantee.
        """
        import pikepdf

        try:
            with pikepdf.Pdf.open(
                io.BytesIO(data), password=password.reveal() if password is not None else ""
            ) as pdf:
                _log_password_verification(password, verified=True)
                before = _structural_facts(pdf)
                out_buffer = io.BytesIO()
                pdf.save(
                    out_buffer,
                    object_stream_mode=pikepdf.ObjectStreamMode.generate,
                    compress_streams=True,
                    recompress_flate=True,
                    normalize_content=False,
                )
        except pikepdf.PasswordError as error:
            _log_password_verification(password, verified=False)
            raise _password_refusal(password, verb="compress") from error
        except pikepdf.PdfError as error:
            raise FailureError(f"could not open PDF for compression: {error}") from error

        output = out_buffer.getvalue()
        try:
            with pikepdf.Pdf.open(io.BytesIO(output)) as candidate:
                after = _structural_facts(candidate)
        except pikepdf.PdfError as error:
            # PDF-36 / `6f5911ef9d`. This re-open sat OUTSIDE the belt three
            # lines above, so libqpdf's error escaped to `cli/main.py`'s bug
            # path and printed 3644 bytes of traceback. The message names the
            # OUTPUT deliberately: reusing "could not open PDF for compression"
            # would send a user to the wrong file.
            raise FailureError(f"could not read back the compressed output: {error}") from error
        return CompressOutcome(output=output, before=before, after=after)

    def repair(self, data: bytes, *, password: Secret | None = None) -> RepairOutcome:
        """The `"repair"` capability (D-12.4): libqpdf's own recovery parser,
        via `pikepdf.Pdf.open(..., attempt_recovery=True)`.

        Recovery warnings come from `Pdf.get_warnings()` -- the library, never
        a `qpdf` CLI shell-out (HC-1, `decision.md` X-84). "Before" is the
        structure pikepdf's recovery pass already reconstructed (the damaged
        file's *own* pre-recovery counts are unknowable without a successful
        parse -- if they were knowable the file would not need recovery);
        "after" is the resaved output, so the delta this method reports is
        honest about what the SAVE step changed, never a fabricated
        before-the-damage number.
        """
        import pikepdf

        try:
            pdf = pikepdf.Pdf.open(
                io.BytesIO(data),
                password=password.reveal() if password is not None else "",
                attempt_recovery=True,
            )
        except pikepdf.PasswordError as error:
            _log_password_verification(password, verified=False)
            raise _password_refusal(password, verb="repair") from error
        except pikepdf.PdfError as error:
            raise FailureError(f"could not recover this document: {error}") from error
        _log_password_verification(password, verified=True)

        try:
            page_count_before = len(pdf.pages)
            object_count_before = len(pdf.objects)
            warnings = tuple(_clean_warning(raw) for raw in pdf.get_warnings())
            xref_reconstructed = any("reconstruct" in warning.lower() for warning in warnings)
            out_buffer = io.BytesIO()
            pdf.save(out_buffer)
        finally:
            pdf.close()

        output = out_buffer.getvalue()
        try:
            with pikepdf.Pdf.open(io.BytesIO(output)) as saved:
                page_count_after = len(saved.pages)
                object_count_after = len(saved.objects)
        except pikepdf.PdfError as error:
            # PDF-36. Structurally identical to `compress`'s `6f5911ef9d` site
            # and belted by DERIVATION, not because a fixture proved it
            # reachable -- `repair testdata/malformed.pdf` exits 0, so this arm
            # is UNPROVEN, never claimed either way. A site belted by
            # derivation is correct whether or not it is reachable today.
            raise FailureError(f"could not read back the repaired output: {error}") from error

        return RepairOutcome(
            output=output,
            warnings=warnings,
            page_count_before=page_count_before,
            page_count_after=page_count_after,
            object_count_before=object_count_before,
            object_count_after=object_count_after,
            xref_reconstructed=xref_reconstructed,
        )

    def linearize(self, data: bytes, *, password: Secret | None = None) -> bytes:
        """The `"linearize"` capability (D-12.6).

        Verifies internally -- reopen the candidate, `is_linearized` true and
        `check_linearization()` reports no problems -- BEFORE returning, so a
        failed verification never reaches `AtomicWriter`: nothing is written
        and the caller sees exit 1 (D-12.6 check 1, run at runtime).
        """
        import pikepdf

        try:
            with pikepdf.Pdf.open(
                io.BytesIO(data), password=password.reveal() if password is not None else ""
            ) as pdf:
                _log_password_verification(password, verified=True)
                out_buffer = io.BytesIO()
                pdf.save(out_buffer, linearize=True)
        except pikepdf.PasswordError as error:
            _log_password_verification(password, verified=False)
            raise _password_refusal(password, verb="linearize") from error
        except pikepdf.PdfError as error:
            raise FailureError(f"could not open PDF for linearization: {error}") from error

        output = out_buffer.getvalue()
        verified = False
        try:
            with pikepdf.Pdf.open(io.BytesIO(output)) as candidate:
                if candidate.is_linearized:
                    try:
                        # PDF-81. This call does not write TO the sink it is
                        # handed -- it assigns `sys.stderr = <that sink>` and
                        # never puts back what was there (the parameter's
                        # documented DEFAULT is `sys.stderr`, which is what an
                        # API implemented that way looks like from outside).
                        # Without the guard every diagnostic this process writes
                        # after this line lands in a buffer discarded on return,
                        # four lines below included: the `FailureError` raised
                        # on `not verified` is rendered to a `sys.stderr` that
                        # is no longer the user's. Rule 3 in this package's
                        # docstring; the guard restores the binding that was
                        # live HERE, never `sys.__stderr__`.
                        with restore_standard_streams():
                            verified = bool(candidate.check_linearization(io.StringIO()))
                    except RuntimeError:
                        verified = False
        except pikepdf.PdfError as error:
            # PDF-36. The third instance of the same shape. UNPROVEN like
            # `repair`'s: `linearize testdata/malformed.pdf` exits 1 through
            # the `verified` check below, never through this re-open.
            raise FailureError(f"could not read back the linearized output: {error}") from error
        if not verified:
            raise FailureError("linearization did not verify: the saved output is not linearized")
        return output

    # -- PDF-13: the `"robust-encryption"` capability ---------------------- #
    #
    # THIS IS THE ONLY FILE PERMITTED TO CALL `Secret.reveal()`
    # (`PLAN.md` §5.7; enforced by an allowlist walk in
    # `tests/test_password_leaks.py`). Every `reveal()` below sits at the
    # exact point where libqpdf demands a `str`, is passed straight into the
    # engine call, and is never bound to a local that outlives the
    # expression, never logged, never formatted and never returned.
    #
    # No cryptography is implemented here or anywhere in this product: key
    # derivation, ciphers and password comparison are libqpdf's, reached
    # through pikepdf. A hand-rolled anything in this path is an automatic
    # rejection (`PLAN.md` §5.7, this spec's Non-goals).

    @staticmethod
    def _open_for_read(data: bytes, password: Secret | None, *, failure: str) -> pikepdf.Pdf:
        """The ONE credential-aware open of the read-only fact methods.

        ``read_encryption`` and ``read_carriage_facts`` share it so the empty
        user password is opened by the same call, and the secret (when there
        is one) is revealed at the exact point libqpdf demands a ``str`` and
        never bound to a local. ``pikepdf.PasswordError`` propagates to the
        caller (it is a *fact*, not a failure); any other engine error is
        belted here, at the engine boundary, as ``FailureError(<failure>: ...)``.
        """
        import pikepdf

        try:
            return pikepdf.Pdf.open(
                io.BytesIO(data), password=password.reveal() if password else ""
            )
        except pikepdf.PasswordError:
            raise
        except pikepdf.PdfError as error:
            raise FailureError(f"{failure}: {error}") from error

    def read_carriage_facts(self, data: bytes) -> CarriageFacts:
        """PDF-108: what a write may drop, read with the EMPTY user password.

        Deliberately takes no password: this is the credential-free open
        :meth:`read_encryption` performs for ``None``, and the seam it feeds
        must never become a second consumer of the secret.
        """
        import pikepdf

        try:
            pdf = self._open_for_read(data, None, failure="could not read this document")
        except pikepdf.PasswordError:
            return CarriageFacts(
                encrypted=True, readable=False, info_keys=None, producer=None, has_xmp=None
            )

        with pdf:
            info_keys: set[str] = set()
            producer: str | None = None
            if "/Info" in pdf.trailer:
                try:
                    info = pdf.trailer["/Info"]
                    info_keys.update(str(key) for key in info.keys())
                    if "/Producer" in info:
                        producer = str(info["/Producer"])
                except (AttributeError, TypeError, ValueError, pikepdf.PdfError):
                    # A malformed /Info is not a fact this seam can report;
                    # whatever was read stands, and the seam never raises.
                    pass
            return CarriageFacts(
                encrypted=bool(pdf.is_encrypted),
                readable=True,
                info_keys=frozenset(info_keys),
                producer=producer,
                has_xmp="/Metadata" in pdf.Root,
                **_document_parts(pdf),
            )

    def read_encryption(self, data: bytes, password: Secret | None) -> EncryptionFacts:
        """The read half: what this document's security handler says.

        **Never raises on a wrong or absent password.** "The credential did
        not open it" is a fact about the document, reported as
        ``unlocked=False`` -- because the one caller that has to tell
        `encrypt`'s already-encrypted refusal (exit 5) apart from `decrypt`'s
        wrong-password refusal (exit 6) cannot do so from a single exception
        type.
        """
        import pikepdf

        logger = get_logger("adapters.pikepdf")
        try:
            pdf = self._open_for_read(
                data, password, failure="could not read this document's encryption"
            )
        except pikepdf.PasswordError:
            # Encrypted, and this credential is not the one. Not the password
            # and not its length reach any sink -- only the caller's own
            # (safe) source label and the boolean outcome, via PDF-52's
            # `_log_password_verification` (`0f230317ef`), which is itself a
            # no-op when *password* is ``None`` (nothing was ever offered).
            _log_password_verification(password, verified=False)
            return EncryptionFacts(
                encrypted=True,
                unlocked=False,
                algorithm=None,
                revision=None,
                key_bits=None,
                granted=(),
                permissions_readable=False,
            )

        with pdf:
            if not pdf.is_encrypted:
                return EncryptionFacts(
                    encrypted=False,
                    unlocked=True,
                    algorithm=None,
                    revision=None,
                    key_bits=None,
                    granted=tuple(PERMISSION_TOKENS),
                    permissions_readable=True,
                )
            # Genuinely encrypted, and it opened -- the credential (or the
            # document's own empty owner password) actually verified, unlike
            # the plain-document branch just above where nothing needed
            # checking at all.
            _log_password_verification(password, verified=True)
            info = pdf.encryption
            method = _CFM_BY_STREAM_METHOD.get(info.stream_method.name)
            algorithm = (
                algorithm_name(int(info.V), method, int(info.bits)) if method is not None else None
            )
            if algorithm is None:
                logger.warning(
                    "unrecognised encryption dictionary (/V %s, method %s, %s-bit); "
                    "reporting the algorithm as null rather than guessing",
                    info.V,
                    info.stream_method.name,
                    info.bits,
                )
            allow = pdf.allow
            granted = tuple(
                sorted(
                    token for token, field in _PERMISSION_FIELDS.items() if getattr(allow, field)
                )
            )
            return EncryptionFacts(
                encrypted=True,
                unlocked=True,
                algorithm=algorithm,
                revision=int(info.R),
                key_bits=int(info.bits),
                granted=granted,
                permissions_readable=True,
            )

    def encrypt(
        self,
        data: bytes,
        *,
        owner: Secret,
        user: Secret | None,
        allow: frozenset[str],
        legacy: bool,
    ) -> bytes:
        """The write half: AES-256 (R6) by default, RC4-128 (R4) under ``legacy``.

        ``metadata=`` is forced off in the legacy shape because libqpdf
        refuses to encrypt metadata without AES (``ValueError: Cannot encrypt
        metadata unless AES encryption is enabled``) -- measured, not assumed.
        The caller's `--legacy` warning states that consequence rather than
        letting it be a surprise.
        """
        import pikepdf

        try:
            # PDF-36 -- THE FOURTH UNBELTED SITE, which the spec predicted
            # three of. The engine-boundary walk
            # (`tests/test_engine_boundary.py::test_ac2_the_engine_boundary_has_zero_residue`)
            # derived its population FROM THE MODULE rather than from the three
            # line numbers a human had read, and reported a residue of 4: this
            # `pikepdf.Permissions(...)` construction sat one line above the
            # `try` that belts everything else in this method. It is closed by
            # MOVING IT INSIDE the belt -- never by narrowing the walk to stop
            # seeing it, which is the anti-gaming rule this product's spec
            # states in as many words. No behaviour changes: a `Permissions`
            # construction raises `TypeError` on a bad field, not `PdfError`,
            # and a `TypeError` still propagates exactly as it did before.
            permissions = pikepdf.Permissions(
                **{field: (token in allow) for token, field in _PERMISSION_FIELDS.items()}
            )
            with pikepdf.Pdf.open(io.BytesIO(data)) as pdf:
                out_buffer = io.BytesIO()
                pdf.save(
                    out_buffer,
                    encryption=pikepdf.Encryption(
                        owner=owner.reveal(),
                        user=user.reveal() if user is not None else "",
                        R=4 if legacy else 6,
                        allow=permissions,
                        aes=not legacy,
                        metadata=not legacy,
                    ),
                )
        except pikepdf.PasswordError as error:
            raise AuthError(
                f"a password is required to open this document; {PASSWORD_HINT}"
            ) from error
        except pikepdf.PdfError as error:
            raise FailureError(f"could not encrypt this document: {error}") from error
        return out_buffer.getvalue()

    def decrypt(self, data: bytes, *, password: Secret) -> bytes:
        """The removal half: saving without ``encryption=`` writes plaintext.

        `PLAN.md` §5.6's third exit-6 sub-case (opened with the user password
        where owner-level access is required) is **not simulated here**:
        libqpdf grants full access to any credential that opens the document
        and does not itself enforce the permission bits, so a check invented
        at this layer would be a claim the format does not support -- the
        same security-theatre standard §9.2 applies to redaction. If a future
        engine reports it, it maps to :class:`AuthError` beside the wrong
        password below.
        """
        import pikepdf

        try:
            with pikepdf.Pdf.open(io.BytesIO(data), password=password.reveal()) as pdf:
                _log_password_verification(password, verified=True)
                out_buffer = io.BytesIO()
                pdf.save(out_buffer)
        except pikepdf.PasswordError as error:
            _log_password_verification(password, verified=False)
            raise AuthError(
                "the supplied password did not open this document",
                redacted=True,
            ) from error
        except pikepdf.PdfError as error:
            raise FailureError(f"could not decrypt this document: {error}") from error
        return out_buffer.getvalue()


def _filter_tuple(obj: pikepdf.Object) -> tuple[str, ...]:
    """`/Filter` normalized to a tuple -- a single `Name` or an `Array` of them."""
    import pikepdf

    filt = obj.get("/Filter")
    if filt is None:
        return ()
    if isinstance(filt, pikepdf.Array):
        return tuple(str(entry) for entry in filt)
    return (str(filt),)


def _colorspace_name(colorspace: object) -> str | None:
    """A stable string for `/ColorSpace` -- a `Name`, an `Array` (e.g.
    `[/ICCBased 5 0 R]`, `[/Indexed ...]`), or absent.

    **Verified false-positive trap, found against a real 482-page sample
    (`decision.md`-style finding, PDF-12's own D-12.3 warning made concrete):
    `str()` on an `/ICCBased` colour space includes the embedded ICC profile
    STREAM's own representation, which carries its compressed `/Length`.**
    `recompress_flate=True` legitimately re-encodes that Flate stream to a
    different byte length with byte-identical decompressed content --
    exactly the class of false-positive D-12.3's own docstring warns
    against for image data, recurring one level down in the colour-space
    dictionary. So this function reduces an `/ICCBased` array to its family
    name plus `/N` (component count) and `/Alternate`, never the stream's
    own bytes or length -- comparison-only, and it is what D-12.3's
    equality check actually needs: *is this the same kind of colour space*,
    not *is this stream's compression identical*.
    """
    import pikepdf

    if colorspace is None:
        return None
    if not isinstance(colorspace, pikepdf.Array):
        return str(colorspace)
    if len(colorspace) == 0:
        return "[]"
    family = str(colorspace[0])
    if family == "/ICCBased" and len(colorspace) > 1:
        profile = colorspace[1]
        components = profile.get("/N") if hasattr(profile, "get") else None
        alternate = profile.get("/Alternate") if hasattr(profile, "get") else None
        return f"{family}(N={components},Alternate={alternate})"
    return family


def _image_facts(obj: pikepdf.Object) -> ImageXObjectFacts:
    filters = _filter_tuple(obj)
    width = int(obj.get("/Width", 0) or 0)
    height = int(obj.get("/Height", 0) or 0)
    colorspace = _colorspace_name(obj.get("/ColorSpace"))
    bpc_raw = obj.get("/BitsPerComponent")
    bits_per_component = int(bpc_raw) if bpc_raw is not None else None
    dct_sha256 = (
        hashlib.sha256(obj.read_raw_bytes()).hexdigest() if "/DCTDecode" in filters else None
    )
    return ImageXObjectFacts(
        filters=filters,
        width=width,
        height=height,
        colorspace=colorspace,
        bits_per_component=bits_per_component,
        dct_sha256=dct_sha256,
    )


def _structural_facts(pdf: pikepdf.Pdf) -> StructuralFacts:
    """Page count plus every image XObject's facts, in page then name order --
    a stable, deterministic ordering so two structurally-equal documents
    compare equal regardless of internal object numbering."""
    images: list[ImageXObjectFacts] = []
    for page in pdf.pages:
        found = page.get_images()
        for name in sorted(found):
            images.append(_image_facts(found[name]))
    return StructuralFacts(page_count=len(pdf.pages), images=tuple(images))


def _clean_warning(raw: str) -> str:
    """Strip `Pdf.get_warnings()`'s `stream <object at 0x...>: ` prefix.

    The address is per-process noise, not a fact about the document -- left
    in, every repair report would carry a non-deterministic memory address.
    """
    match = _WARNING_PREFIX_RE.match(raw)
    return match.group(1) if match else raw


# --------------------------------------------------------------------------- #
# PDF-196 -- which parts a document has around its pages, for the carriage warning
# --------------------------------------------------------------------------- #
# A page command builds a new document and leaves these parts behind, so the run says
# so. An entry that is empty, of a wrong type, or holds the default value is not a part.
# A part that cannot be read is reported, without a number: a warning too many is better
# than a silent loss. Nothing here raises. For one part, no more than `_PARTS_LIMIT` entries
# are read, over all its lists and trees together. That also ends a loop.

_T = TypeVar("_T")
_U = TypeVar("_U")

#: How many entries are read for one part. Beyond it, there is no number.
_PARTS_LIMIT: Final[int] = 20_000

#: The entries of the catalog that a part below reads, or that say nothing about the content.
_KNOWN_ENTRIES: Final[frozenset[str]] = frozenset(
    {
        "/AA",
        "/AF",
        "/AcroForm",
        "/Dests",
        "/Extensions",
        "/Lang",
        "/MarkInfo",
        "/Metadata",
        "/Names",
        "/OCProperties",
        "/OpenAction",
        "/Outlines",
        "/OutputIntents",
        "/PageLabels",
        "/PageLayout",
        "/PageMode",
        "/Pages",
        "/StructTreeRoot",
        "/Type",
        "/Version",
        "/ViewerPreferences",
    }
)

#: What a viewer does without the entry. ``False`` counts too.
_VIEW_DEFAULTS: Final[frozenset[str]] = frozenset(
    {"/UseNone", "/SinglePage", "/L2R", "/CropBox", "/AppDefault"}
)


class _Parts(TypedDict):
    """The fields of ``CarriageFacts`` that :func:`_document_parts` reads."""

    parts: frozenset[DocumentPart] | None
    file_count: int | None
    bookmark_count: int | None
    link_pages: frozenset[int] | None
    link_names: Mapping[bytes, NameUse]
    page_count: int


class _TooMany(Exception):
    """There is more than :data:`_PARTS_LIMIT`."""


class _Count:
    """Counts what is read for one part, and ends the reading at the limit."""

    def __init__(self) -> None:
        self._left = _PARTS_LIMIT

    def add(self, number: int = 1) -> None:
        self._left -= number
        if self._left < 0:
            raise _TooMany


def _dictionary(value: Any) -> Any:
    """*value* if it is a dictionary, else ``None``."""
    import pikepdf

    return value if isinstance(value, pikepdf.Dictionary) else None


def _array(value: Any) -> Any:
    """*value* if it is an array, else an empty tuple."""
    import pikepdf

    return value if isinstance(value, pikepdf.Array) else ()


def _name(value: Any, count: _Count) -> str | None:
    """*value* if it is a name. A long one counts as many: a file can use it many times."""
    import pikepdf

    if not isinstance(value, pikepdf.Name):
        return None
    text = str(value)
    count.add(len(text) // 1000)
    return text


def _holds(value: Any) -> bool:
    """Whether an entry says anything: not null, false, or empty."""
    import pikepdf

    if isinstance(value, pikepdf.Array | pikepdf.Dictionary):
        return len(value) > 0
    if isinstance(value, pikepdf.String):
        return len(bytes(value)) > 0
    if isinstance(value, pikepdf.Boolean):
        return bool(value)
    return value is not None


def _in_trees(roots: Iterable[Any], count: _Count) -> Iterator[Any]:
    """The values of name trees, which share one *count*."""
    for root in roots:
        waiting = [root]
        while waiting:
            count.add()
            if (node := _dictionary(waiting.pop())) is None:
                continue
            entries, kids = _array(node.get("/Names")), _array(node.get("/Kids"))
            count.add(len(entries) // 2 + len(kids))
            for place in range(1, len(entries), 2):
                if (value := entries[place]) is not None:
                    yield value
            waiting.extend(kids[place] for place in reversed(range(len(kids))))


def _any_in_trees(roots: Iterable[Any]) -> bool:
    return next(_in_trees(roots, _Count()), None) is not None


def _files(root: Any, names: Any) -> int:
    """Attached files: the name tree, and the associated files that are not in it."""
    count = _Count()
    associated = _array(root.get("/AF"))
    count.add(len(associated))
    listed = (_dictionary(associated[place]) for place in range(len(associated)))
    indirect: set[tuple[int, int]] = set()
    direct = 0
    for value in (
        *_in_trees([names.get("/EmbeddedFiles")], count),
        *(value for value in listed if value is not None),
    ):
        if value.is_indirect:
            indirect.add(value.objgen)
        else:
            direct += 1
    return len(indirect) + direct


def _bookmarks(root: Any) -> int:
    """All bookmarks, nested ones included."""
    count = _Count()
    outlines = _dictionary(root.get("/Outlines"))
    first = None if outlines is None else _dictionary(outlines.get("/First"))
    waiting = [] if first is None else [first]
    found = 0
    while waiting:
        count.add()
        found += 1
        entry = waiting.pop()
        for key in ("/Next", "/First"):
            if (following := _dictionary(entry.get(key))) is not None:
                waiting.append(following)
    return found


def _form(root: Any) -> bool:
    form = _dictionary(root.get("/AcroForm"))
    return form is not None and (len(_array(form.get("/Fields"))) > 0 or _holds(form.get("/XFA")))


def _tags(root: Any) -> bool:
    tree = _dictionary(root.get("/StructTreeRoot"))
    return tree is not None and _holds(tree.get("/K"))


def _labels(root: Any) -> bool:
    """Page labels other than 1, 2, 3 and so on, which a page has without them."""
    labels = _dictionary(root.get("/PageLabels"))
    if labels is None:
        return False
    entries = _array(labels.get("/Nums"))
    if len(entries) == 2 and entries[0] == 0 and "/Kids" not in labels:
        style = _dictionary(entries[1])
        if style is not None and style.get("/S") == "/D":
            return _holds(style.get("/P")) or style.get("/St", 1) != 1
    return len(entries) > 0 or len(_array(labels.get("/Kids"))) > 0


def _layers(root: Any) -> bool:
    layers = _dictionary(root.get("/OCProperties"))
    return layers is not None and len(_array(layers.get("/OCGs"))) > 0


def _opening(root: Any) -> DocumentPart | None:
    """What /OpenAction is: a script, a page to open at, or something else."""
    target = root.get("/OpenAction")
    if (action := _dictionary(target)) is not None:
        if action.get("/S") == "/JavaScript":
            return DocumentPart.SCRIPTS
        if action.get("/S") != "/GoTo" or "/Next" in action:
            return DocumentPart.OTHER if _holds(action) else None
        target = action.get("/D")
    place = _array(target)
    if len(place) > 1 and place[1] == "/XYZ" and _is_first_page(root, place[0]):
        if all(place[n] is None or place[n] == 0 for n in range(2, min(len(place), 5))):
            return None  # the top of the first page, where a viewer opens anyway
    return DocumentPart.OPENING if _holds(target) else None


def _is_first_page(root: Any, page: Any) -> bool:
    node = root.get("/Pages")
    for _ in range(50):
        found = _dictionary(node)
        if found is None:
            return False
        if "/Kids" not in found:
            return bool(found.is_indirect and _dictionary(page) and found.objgen == page.objgen)
        kids = _array(found.get("/Kids"))
        node = kids[0] if len(kids) else None
    return False


def _view(root: Any) -> bool:
    import pikepdf

    values = [root.get("/PageMode"), root.get("/PageLayout")]
    if (preferences := _dictionary(root.get("/ViewerPreferences"))) is not None:
        if len(preferences) > _PARTS_LIMIT:
            return True
        values += [value for key, value in preferences.items() if (key, value) != ("/NumCopies", 1)]
    return any(
        _holds(value) and not (isinstance(value, pikepdf.Name) and str(value) in _VIEW_DEFAULTS)
        for value in values
    )


def _other(root: Any, names: Any) -> bool:
    if len(root) > _PARTS_LIMIT or len(names) > _PARTS_LIMIT:
        return True
    if any(key not in _KNOWN_ENTRIES and _holds(root.get(key)) for key in root.keys()):
        return True
    known = ("/Dests", "/EmbeddedFiles", "/JavaScript")
    return _any_in_trees(names.get(key) for key in names.keys() if key not in known)


class _Links(NamedTuple):
    """The links by name of a document, as in ``CarriageFacts``."""

    pages: frozenset[int]
    names: Mapping[bytes, NameUse]
    page_count: int


def _links(pdf: pikepdf.Pdf) -> _Links:
    """Which links by name the page commands break, and which names links use.

    A page command keeps a name only for a plain link: a note of the type /Link with the
    name in its /Dest or its own action. With a /Dests entry in the catalog, the older way
    to store names, it keeps none.
    """
    import pikepdf

    root: Any = pdf.Root
    older: Any = _dictionary(root.get("/Dests")) or {}
    in_tree = "/Dests" in (_dictionary(root.get("/Names")) or {})
    if not in_tree and not len(older):
        return _Links(frozenset(), {}, 0)
    keeps = "/Dests" not in root
    count = _Count()
    broken: set[int] = set()
    names: dict[bytes, tuple[set[int], set[int]]] = {}
    number = 0
    for number, page in enumerate(pdf.pages, start=1):
        count.add()
        for target, plain in _targets(page.obj, count):
            if isinstance(target, pikepdf.String) and in_tree:
                raw = bytes(target)
                count.add(len(raw) // 1000)
                text = _text(target, raw)
                kept = plain and keeps and text is not None
                if text is not None:
                    digest = hashlib.blake2b(text.encode(), digest_size=16).digest()
                    pages, kept_pages = names.setdefault(digest, (set(), set()))
                    pages.add(number)
                    if kept:
                        kept_pages.add(number)
                # The name is written anew, and a link finds it only by the same bytes.
                if not kept or text is None or _written_anew(text) != raw:
                    broken.add(number)
            elif (key := _name(target, count)) is not None and key in older:
                broken.add(number)
    uses = {key: NameUse(frozenset(on), frozenset(kept)) for key, (on, kept) in names.items()}
    return _Links(frozenset(broken), uses, number)


def _targets(page: Any, count: _Count) -> Iterator[tuple[Any, bool]]:
    """Where the links of a page lead, and whether each is a plain link."""
    yield from _action_targets(_own_actions(page, count), count)
    notes = _array(page.get("/Annots"))
    for place in range(len(notes)):
        count.add()
        if (note := _dictionary(notes[place])) is None:
            continue
        is_link = _name(note.get("/Subtype"), count) == "/Link"
        yield note.get("/Dest"), is_link and "/A" not in note
        yield from _action_targets([note.get("/A")], count, plain=is_link)
        yield from _action_targets(_own_actions(note, count), count)


def _own_actions(holder: Any, count: _Count) -> list[Any]:
    """The actions in /AA of a page or a note."""
    if (actions := _dictionary(holder.get("/AA"))) is None:
        return []
    count.add(len(actions))
    return [actions.get(key) for key in actions.keys()]


def _action_targets(
    actions: list[Any], count: _Count, *, plain: bool = False
) -> Iterator[tuple[Any, bool]]:
    """Where *actions* lead, and the ones in their /Next. Only the first can be plain."""
    waiting = actions
    while waiting:
        if (action := _dictionary(waiting.pop())) is None:
            continue
        if _name(action.get("/S"), count) == "/GoTo":
            yield action.get("/D"), plain
        plain = False
        following = action.get("/Next")
        if _dictionary(following) is not None:
            following = [following]
        elif len(following := _array(following)) == 0:
            continue
        count.add(len(following))
        waiting.extend(following[place] for place in range(len(following)))


def _written_anew(text: str) -> bytes:
    """The bytes that the name *text* has in an output."""
    import pikepdf

    try:
        return bytes(pikepdf.String(text))
    except pikepdf.PdfError as error:
        raise FailureError(f"could not write a link name: {error}") from error


def _text(value: Any, raw: bytes) -> str | None:
    """The string *value* as text, or ``None`` where the page commands see only bytes."""
    marked = raw.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE))
    if not marked and (0 in raw or 0x16 in raw):
        return None
    try:
        text = str(value)
    except UnicodeDecodeError:
        return None
    return None if "\ufffd" in text else text


def _asked(question: Callable[[], _T], unknown: _U) -> _T | _U:
    try:
        return question()
    except Exception:  # noqa: BLE001 -- not readable is not the same as not there
        return unknown


def _document_parts(pdf: pikepdf.Pdf) -> _Parts:
    """The parts *pdf* has, and what the warning counts.

    This never raises. The caller has read by now whether the file is encrypted, and the
    refusal of a decrypted output needs that, whatever goes wrong here.
    """
    import pikepdf

    # Otherwise each look at a number makes a `Decimal` of it, and a file can name one
    # very long number many times.
    try:
        with pikepdf.explicit_conversion():
            return _read_document_parts(pdf)
    except Exception:  # noqa: BLE001 -- the parts are not known; all else stays as read
        return _Parts(
            parts=None,
            file_count=None,
            bookmark_count=None,
            link_pages=None,
            link_names={},
            page_count=0,
        )


def _read_document_parts(pdf: pikepdf.Pdf) -> _Parts:
    root: Any = pdf.Root
    names: Any = _dictionary(root.get("/Names")) or {}
    file_count = _asked(lambda: _files(root, names), None)
    bookmark_count = _asked(lambda: _bookmarks(root), None)
    links = _asked(lambda: _links(pdf), None)
    opening = _asked(lambda: _opening(root), DocumentPart.OTHER)
    questions: dict[DocumentPart, Callable[[], bool]] = {
        DocumentPart.FILES: lambda: file_count != 0,
        DocumentPart.BOOKMARKS: lambda: bookmark_count != 0,
        DocumentPart.FORM: lambda: _form(root),
        DocumentPart.TAGS: lambda: _tags(root),
        DocumentPart.LANGUAGE: lambda: _holds(root.get("/Lang")),
        DocumentPart.LABELS: lambda: _labels(root),
        DocumentPart.SCRIPTS: lambda: (
            opening is DocumentPart.SCRIPTS
            or _holds(_dictionary(root.get("/AA")))
            or _any_in_trees([names.get("/JavaScript")])
        ),
        DocumentPart.INTENTS: lambda: len(_array(root.get("/OutputIntents"))) > 0,
        DocumentPart.LAYERS: lambda: _layers(root),
        DocumentPart.LINKS: lambda: links is None or len(links.pages) > 0,
        DocumentPart.OTHER: lambda: opening is DocumentPart.OTHER or _other(root, names),
        DocumentPart.OPENING: lambda: opening is DocumentPart.OPENING,
        DocumentPart.VIEW: lambda: _view(root),
    }
    return _Parts(
        parts=frozenset(part for part, question in questions.items() if _asked(question, True)),
        file_count=file_count,
        bookmark_count=bookmark_count,
        link_pages=None if links is None else links.pages,
        link_names={} if links is None else links.names,
        page_count=0 if links is None else links.page_count,
    )


# There is deliberately NO `read_document_info` here, and no stub raising
# `NotImplementedError`. The port-extension rule is that an adapter declares only
# what it really does: a later spec that needs pikepdf to perform a full read
# adds the working method beside `is_linearized`. A placeholder would type-check,
# satisfy the Protocol, and fail at runtime -- which is the whole failure mode the
# capability tokens exist to prevent.

ADAPTER: Final[PikepdfStructureAdapter] = PikepdfStructureAdapter()
