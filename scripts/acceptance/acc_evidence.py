"""Per-row evidence records in the register format, plus a restricted bundle writer.

Each record has the columns of the register evidence matrix: element, approved requirement, evidence
method, tested revision, expected result, actual result, evidence location, limitations, and label.
The label is one of the four the register methods. ``LIVE`` must name a product-host tier.

Nothing here reads the network. ``find_leaks`` is the last gate before anything is written: it
checks the rendered text for the raw credential values the run loaded and for token-shaped strings,
and refuses the bundle if any are found.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import stat
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

LABEL_LIVE = "LIVE"
LABEL_DETERMINISTIC = "DETERMINISTIC CI"
LABEL_UNSUPPORTED = "UNSUPPORTED"
LABEL_NOT_APPLICABLE = "NOT APPLICABLE"
LABELS = (LABEL_LIVE, LABEL_DETERMINISTIC, LABEL_UNSUPPORTED, LABEL_NOT_APPLICABLE)
LIVE_TIERS = ("product-host scripted", "product-host live-attended")
# Labels that can never carry a pass: the element is not tested (UNSUPPORTED) or does not apply
# (NOT APPLICABLE), so a ``PASS`` status on such a row is a contradiction, not a result.
NON_PASSING_LABELS = (LABEL_UNSUPPORTED, LABEL_NOT_APPLICABLE)

# What a row actually reached. PASS only when every register expected element for the row is proven;
# a row with unproven elements is PARTIAL (some proven) or PENDING (none proven), and lists them.
STATUS_PASS = "PASS"  # noqa: S105 - a row status, not a password
STATUS_FAIL = "FAIL"
STATUS_PARTIAL = "PARTIAL"
STATUS_PENDING = "PENDING"
STATUSES = (STATUS_PASS, STATUS_FAIL, STATUS_PARTIAL, STATUS_PENDING)

# Shapes that must never reach an evidence file: Frappe token auth, the envelope's secret-bearing
# fields and the handoff/approval identifiers that docs/08 forbids in evidence.
_TOKEN_SHAPES = (
    re.compile(r"token\s+[A-Za-z0-9]{8,}:[A-Za-z0-9]{8,}"),
    re.compile(r"Authorization\s*:", re.IGNORECASE),
    re.compile(r"\b(?:confirmation_token|verification_token|session_token|approval_id)\b"),
    # Any unmasked Appointment name: the customer part may hold spaces, hyphens or punctuation.
    re.compile(r"APMT-(?!<redacted>-\d{4})[^\r\n]{1,200}?-\d{4}"),
    # A one-time verification code written next to its field name (a 6-digit value).
    re.compile(r"\b(?:verification_token|verification_code)\W{1,12}\d{6}\b"),
)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")


class EvidenceError(ValueError):
    """A record is incomplete, or the bundle would contain something it must not."""


@dataclass(frozen=True)
class EvidenceRecord:
    """One row of the register matrix, produced by a script for the run it executed."""

    element: str
    requirement: str
    method: str
    tested_revision: str
    expected: str
    actual: str
    evidence_location: str
    limitations: str
    label: str
    tier: str = ""
    status: str = ""
    missing: tuple[str, ...] = ()

    def problems(self) -> list[str]:
        """Return every reason the record is not acceptable as evidence (empty means valid)."""
        found: list[str] = []
        for name in (
            "element",
            "requirement",
            "method",
            "tested_revision",
            "expected",
            "actual",
            "evidence_location",
            "limitations",
        ):
            if not str(getattr(self, name)).strip():
                found.append(f"{self.element or '?'}: field {name} is empty")
        if self.label not in LABELS:
            found.append(f"{self.element}: label {self.label!r} is not one of {LABELS}")
        if self.label == LABEL_LIVE and self.tier not in LIVE_TIERS:
            found.append(f"{self.element}: LIVE needs a tier of {LIVE_TIERS}")
        if self.status not in STATUSES:
            found.append(f"{self.element}: status {self.status!r} is not one of {STATUSES}")
        if self.status in (STATUS_PARTIAL, STATUS_PENDING) and not self.missing:
            found.append(f"{self.element}: {self.status} must list the elements not proven")
        if self.status == STATUS_PASS and self.missing:
            found.append(f"{self.element}: PASS cannot list elements that are not proven")
        if self.status == STATUS_PASS and self.label in NON_PASSING_LABELS:
            found.append(f"{self.element}: a {self.label} row cannot have status PASS")
        return found

    def actual_text(self) -> str:
        """The actual-result cell: the status first, then what is missing, then the detail."""
        text = f"{self.status}: {self.actual}"
        if self.missing:
            text += " | NOT PROVEN: " + "; ".join(self.missing)
        return text


def validate_records(records: Iterable[EvidenceRecord]) -> list[str]:
    """Collect problems across records; an empty list means every record is complete."""
    problems: list[str] = []
    for record in records:
        problems.extend(record.problems())
    return problems


def render_markdown(records: Iterable[EvidenceRecord], *, title: str) -> str:
    """Render the rows as a register-style Markdown table."""
    header = (
        "| Element | Approved requirement | Evidence method | Tested revision | Expected result "
        "| Actual result | Evidence location | Limitations | Label |"
    )
    lines = [f"# {title}", "", header, "|" + "---|" * 9]
    for record in records:
        label = record.label if not record.tier else f"{record.label} ({record.tier})"
        cells = [
            record.element,
            record.requirement,
            record.method,
            record.tested_revision,
            record.expected,
            record.actual_text(),
            record.evidence_location,
            record.limitations,
            label,
        ]
        lines.append("| " + " | ".join(_cell(cell) for cell in cells) + " |")
    return "\n".join(lines) + "\n"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def render_json(records: Iterable[EvidenceRecord], metadata: Mapping[str, object]) -> str:
    """Render records and run metadata as JSON for machine comparison."""
    payload = {
        "metadata": dict(metadata),
        "records": [{**asdict(record), "missing": list(record.missing)} for record in records],
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def encoded_forms(value: str) -> set[str]:
    """The raw value plus the encodings it could take inside a rendered file.

    JSON escaping (a backslash becomes two, a quote gains one, non-ASCII becomes ``\\uXXXX``), a
    second JSON layer (a JSON string embedded in JSON), Python ``repr`` / unicode-escape, URL
    percent-encoding, HTML escaping, base64 (standard and URL-safe, with and without padding) and
    hex. A leak that was escaped for a JSON or Markdown cell is still a leak.
    """
    forms = {value}
    if not value:
        return forms
    once_ascii = json.dumps(value)[1:-1]
    once_utf8 = json.dumps(value, ensure_ascii=False)[1:-1]
    forms |= {once_ascii, once_utf8, json.dumps(once_ascii)[1:-1], json.dumps(once_utf8)[1:-1]}
    forms.add(repr(value)[1:-1])
    forms.add(value.encode("unicode_escape").decode("ascii"))
    forms |= {urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value)}
    forms.add(html.escape(value))
    if len(value) >= 6:
        raw = value.encode("utf-8")
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            token = encode(raw).decode("ascii")
            forms |= {token, token.rstrip("=")}
        forms |= {raw.hex(), raw.hex().upper()}
    return {form for form in forms if form}


_JSON_ESCAPE = re.compile(r'\\(["\\/bfnrt]|u[0-9a-fA-F]{4})')
_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _unescape_json(text: str) -> str:
    """Undo JSON string escapes anywhere in ``text`` (it need not be one valid JSON string)."""

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("u"):
            return chr(int(token[1:], 16))
        return _SIMPLE_ESCAPES.get(token, token)

    return _JSON_ESCAPE.sub(replace, text)


_B64_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_HEX_TOKEN = re.compile(r"(?:[0-9a-fA-F]{2}){8,}")
_MAX_ENCODED_TOKENS = 500
_DECODE_DEPTH = 2


class _TokenCapExceeded(Exception):
    """More encoded-looking tokens than the scan decodes; the rest could hide a secret."""


def _decode_tokens(text: str) -> list[str]:
    """Decoded content of every base64-looking and hex-looking token in ``text``.

    A credential inside a LARGER encoded value (``Authorization: token key:secret`` encoded as one
    base64 string) is not the base64 of the secret alone, so it is found only by decoding the whole
    token and scanning what comes out. Bounded in count: past the cap it raises
    :class:`_TokenCapExceeded` (the caller refuses the file) rather than skip tokens unscanned.
    Undecodable tokens are skipped.
    """
    decoded: list[str] = []
    b64_matches = list(_B64_TOKEN.finditer(text))
    hex_matches = list(_HEX_TOKEN.finditer(text))
    if len(b64_matches) > _MAX_ENCODED_TOKENS or len(hex_matches) > _MAX_ENCODED_TOKENS:
        raise _TokenCapExceeded
    for match in b64_matches:
        token = match.group(0).rstrip("=")
        padded = token + "=" * (-len(token) % 4)
        for decode in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                raw = decode(padded)
            except ValueError:
                continue
            decoded.append(raw.decode("utf-8", "ignore"))
    for match in hex_matches:
        try:
            decoded.append(bytes.fromhex(match.group(0)).decode("utf-8", "ignore"))
        except ValueError:
            continue
    return [piece for piece in decoded if piece]


def _text_views(text: str) -> list[str]:
    """The text as written, plus decoded views, so an escaped value is matched either way.

    The views are the JSON-unescaped, URL-decoded and HTML-unescaped text, and the decoded content
    of every base64-looking or hex-looking token found in any of them (up to two levels, so a
    base64 value inside a base64 value is opened too).
    """
    once = _unescape_json(text)
    views = [
        text,
        once,
        _unescape_json(once),
        urllib.parse.unquote(text),
        html.unescape(text),
    ]
    frontier = list(views)
    for _ in range(_DECODE_DEPTH):
        found = [piece for view in frontier for piece in _decode_tokens(view)]
        views.extend(found)
        frontier = found
    return views


def find_leaks(text: str, secret_values: Iterable[str]) -> list[str]:
    """Return a description of every leak found. Descriptions never include the matched text.

    Each loaded value is checked in every encoded form from :func:`encoded_forms`, and the text is
    also checked after decoding its escapes. A ``key:secret`` pair needs no special case: both
    parts are values in their own right.
    """
    leaks: list[str] = []
    try:
        views = _text_views(text)
    except _TokenCapExceeded:
        # Refusing is the only safe answer: tokens past the cap were never decoded and scanned.
        return ["leak scan incomplete: too many encoded-looking tokens to decode and scan"]
    for value in secret_values:
        if not value:
            continue
        forms = encoded_forms(value)
        if any(form in view for form in forms for view in views):
            leaks.append("a loaded credential value appears in the output")
    for pattern in _TOKEN_SHAPES:
        # The forbidden field names and shapes are checked in every decoded view too, so a name
        # written with JSON/URL/HTML escapes (``verification\u005ftoken``) cannot slip through.
        if any(pattern.search(view) for view in views):
            leaks.append(f"output matches a forbidden shape ({pattern.pattern[:40]}...)")
    return leaks


def validate_run_id(run_id: str) -> str:
    """Accept a short, filesystem-safe run identifier."""
    if not _RUN_ID_RE.match(run_id):
        raise EvidenceError("run id must be 3-64 chars of letters, digits, '.', '_' or '-'")
    return run_id


StatFn = Callable[[Path], os.stat_result]


def current_uid() -> int | None:
    """The effective user id, or ``None`` where the platform has no POSIX ownership (Windows)."""
    getter = getattr(os, "geteuid", None)
    return int(getter()) if getter is not None else None


def _is_link(path: Path, info: Any) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    junction = getattr(os.path, "isjunction", None)
    return bool(junction is not None and junction(path))


def check_directory(
    path: Path,
    *,
    exact_mode: int | None,
    max_mode: int | None = None,
    lstat: StatFn = os.lstat,
    uid: int | None = None,
    posix: bool | None = None,
) -> None:
    """Refuse a directory that is a symlink/junction, not a directory, owned by someone else, or
    too open. ``exact_mode`` (the run directory, ``0o700``) must match exactly; ``max_mode``
    (the parent) forbids group/other write. Ownership and mode are POSIX-only; the symlink and
    type checks run everywhere. ``lstat``, ``uid`` and ``posix`` are injectable so tests run on any
    OS.
    """
    info = lstat(path)
    if _is_link(path, info):
        raise EvidenceError(f"{path.name or path}: evidence path must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise EvidenceError(f"{path.name or path}: evidence path is not a directory")
    use_posix = (os.name == "posix") if posix is None else posix
    if not use_posix:
        return
    owner = current_uid() if uid is None else uid
    if owner is not None and info.st_uid != owner:
        raise EvidenceError(f"{path.name or path}: evidence directory is not owned by this user")
    mode = stat.S_IMODE(info.st_mode)
    if exact_mode is not None and mode != exact_mode:
        raise EvidenceError(
            f"{path.name or path}: evidence directory mode is {mode:o}, must be {exact_mode:o}"
        )
    if max_mode is not None and mode & ~max_mode & 0o022:
        raise EvidenceError(f"{path.name or path}: evidence parent is group/other writable")


def prepare_run_dir(
    run_dir: Path,
    names: Iterable[str] = (),
    *,
    lstat: StatFn = os.lstat,
    uid: int | None = None,
    posix: bool | None = None,
) -> Path:
    """Verify (and create) the run directory BEFORE anything is written, or refuse.

    The evidence root (the run directory's parent) and the run directory must not be symlinks,
    must be owned by this user, and the run directory must be mode ``0700`` (the root must not be
    group/other writable). A missing directory is created ``0700``. None of ``names`` may already
    exist, so a rerun with the same run id is refused before any call to the site, not after.
    """
    root = run_dir.parent
    for path in (root, run_dir):
        if not os.path.lexists(path):
            path.mkdir(mode=0o700)
    check_directory(root, exact_mode=None, max_mode=0o755, lstat=lstat, uid=uid, posix=posix)
    check_directory(run_dir, exact_mode=0o700, lstat=lstat, uid=uid, posix=posix)
    for name in names:
        if Path(name).name != name:
            raise EvidenceError("evidence file names must not contain directories")
        if os.path.lexists(run_dir / name):
            raise EvidenceError(f"{name} already exists in this run; choose a new run id")
    return run_dir


def write_bundle(
    run_dir: Path,
    files: Mapping[str, str],
    *,
    secret_values: Iterable[str] = (),
) -> list[Path]:
    """Write text files into ``run_dir``. Never overwrites a file; refuses leaked content.

    Several scripts share one run namespace, so the directory may exist, but only if it is owned by
    this user, mode ``0700`` and not a symlink (:func:`prepare_run_dir`). A file that already
    exists is an error, not an overwrite. Each file is written owner read/write only, without
    following a symlink. The leak scan runs on every file before the first byte is written.
    """
    secrets = list(secret_values)
    prepare_run_dir(run_dir, files)
    for name, text in files.items():
        leaks = find_leaks(text, secrets)
        if leaks:
            raise EvidenceError(f"refusing to write {name}: " + "; ".join(sorted(set(leaks))))
    written: list[Path] = []
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for name, text in files.items():
        target = run_dir / name
        fd = os.open(target, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        written.append(target)
    return written


def digest(payload: Mapping[str, object]) -> str:
    """Short stable hash of a mapping, for recording that state did or did not change."""
    text = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def count_statuses(records: Iterable[EvidenceRecord]) -> dict[str, int]:
    """Count rows by status. Only ``PASS`` is a pass; PARTIAL and PENDING never are.

    An ``UNSUPPORTED`` or ``NOT APPLICABLE`` row is never a pass, whatever status it carries:
    ``validate_records`` rejects such a ``PASS``, and here it is counted under ``INVALID`` instead
    of ``PASS`` so a malformed row cannot inflate the pass total.
    """
    counts = dict.fromkeys(STATUSES, 0)
    counts["INVALID"] = 0
    for record in records:
        key = record.status
        if key == STATUS_PASS and record.label in NON_PASSING_LABELS:
            key = "INVALID"
        counts[key] = counts.get(key, 0) + 1
    return counts


def count_results(records: Iterable[EvidenceRecord]) -> dict[str, int]:
    """Count rows by label. ``UNSUPPORTED`` and ``NOT APPLICABLE`` are never counted as passes."""
    counts = dict.fromkeys(LABELS, 0)
    for record in records:
        counts[record.label] = counts.get(record.label, 0) + 1
    return counts
