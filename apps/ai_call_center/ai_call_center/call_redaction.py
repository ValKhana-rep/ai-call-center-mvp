"""CALL-01 summary redaction (docs/12 "CALL-01" (c); docs/03 "no raw transcript, payment data or
credentials in any payload"; docs/04 "redact phone numbers, emails and account identifiers").

The documents name the categories but no patterns, so this is the minimal documented deny-pattern set
(a default needing owner confirmation). Rules apply in this order; each match is replaced by a fixed
placeholder ``[redacted:<kind>]``:

1. ``email``  - an e-mail address.
2. ``secret`` - the whole value after a credential keyword (password, passcode, passwd, pwd, pin, otp,
   code, token, secret, api key, cvv, cvc, ssn, account; followed by ``is``/``was``/``:``/``=`` or
   whitespace): the first word, then every following run that contains a digit, also when separated by
   spaces or dashes ("pin is 1 2 3 4", "PIN: 12 34", "cvv 123"). A word without a digit ends the value.
   The keyword stays, the value goes. Words after a keyword are over-redacted ("the account was
   opened"): accepted.
3. ``token``  - any word of 12+ characters from ``[A-Za-z0-9_-]`` that mixes letters and digits
   (API keys, session credentials, reference tokens).
4. ``number`` - any run of 4+ digits, separators (space, ``.``, ``-``, ``(``, ``)``) allowed between
   digits, with an optional leading ``+``: verification codes, card-like numbers, phone numbers,
   account numbers. Clock times such as ``10:30`` stay (``:`` is not a separator); dates such as
   ``2026-12-01`` are redacted (accepted over-redaction).

Raw audio, recordings and transcripts are never accepted by ``log_call`` (unknown fields are refused).

LEAK-01: ``redact_contact`` is the narrow variant (phone numbers and e-mail addresses only; every digit run of 7+
digits is masked, real ISO calendar dates ``YYYY-MM-DD`` are left alone) used for management proposal reasons; see its
section at the end of this module.
"""

from __future__ import annotations

import bisect
import datetime
import hashlib
import hmac
import re
import unicodedata
from typing import Protocol

PLACEHOLDER = "[redacted:{kind}]"


class _Subn(Protocol):
	def subn(self, repl: str, string: str) -> tuple[str, int]: ...


class _EmailMatcher:
	"""An e-mail matcher that takes linear time, with the matches of ``re.compile(rf"{local}+@{domain}")``.

	The plain pattern is quadratic on a long unbroken token: it tries every start position inside the run of local-part
	characters, and each attempt scans to the end of the run before it fails (about 1.6 s at 30,000 characters; Opus #61
	review, a prerequisite of PR #55, where the text is a Flow tool result). A lookbehind that forbids starting inside a run
	would fix the speed but lose an address that begins right after the end of the previous match, so this does the
	same work in two steps. A local part is a maximal run of local-part characters followed by ``@``, from the end of the
	previous match if that lies inside the run; the domain is matched once, at the ``@``, anchored. Every run and every
	domain is scanned once."""

	def __init__(self, local_char: str, domain: str):
		self.pattern = f"{local_char}+@{domain}"
		self._runs = re.compile(f"{local_char}+")
		self._domain = re.compile(domain)

	def spans(self, text: str) -> list[tuple[int, int]]:
		"""The ``(start, end)`` of each address, left to right, as ``finditer`` of the plain pattern would give them."""
		found: list[tuple[int, int]] = []
		last = 0
		for run in self._runs.finditer(text):
			at = run.end()
			if at >= len(text) or text[at] != "@":
				continue
			start = max(run.start(), last)  # the end of the previous match can lie inside this run
			if start >= at:
				continue
			domain = self._domain.match(text, at + 1)
			if domain:
				found.append((start, domain.end()))
				last = domain.end()
		return found

	def subn(self, repl: str, string: str) -> tuple[str, int]:
		"""``string`` with every address replaced by ``repl`` (a literal), and the number of replacements."""
		found = self.spans(string)
		if not found:
			return string, 0
		parts: list[str] = []
		position = 0
		for start, end in found:
			parts += [string[position:start], repl]
			position = end
		parts.append(string[position:])
		return "".join(parts), len(found)


RULES: tuple[tuple[str, _Subn], ...] = (
	("email", _EmailMatcher(r"[A-Za-z0-9._%+-]", r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
	(
		"secret",
		re.compile(
			r"(?i)\b(password|passcode|passwd|pwd|pin|otp|code|token|secret|api[ _-]?key|cvv|cvc|ssn|account)\b"
			r"(\s*(?:(?:is|was)\b|:|=)\s*|\s+)"
			# The whole value: the first word, then every following run that contains a digit, also when
			# separated by spaces or dashes ("1 2 3 4", "12-34"); a word without a digit ends the value.
			r"(?!\[redacted:)(\S*[^\s.,;:!?](?:[\s-]+(?=[A-Za-z0-9]*\d)[A-Za-z0-9]+)*)"
		),
	),
	(
		"token",
		re.compile(r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{12,}"),
	),
	("number", re.compile(r"\+?\d(?:[\s().-]*\d){3,}")),
)


def redact(text: str) -> tuple[str, int]:
	"""Return ``(redacted text, number of replacements)``."""
	total = 0
	for kind, pattern in RULES:
		placeholder = PLACEHOLDER.format(kind=kind)
		if kind == "secret":
			text, count = pattern.subn(lambda m, p=placeholder: f"{m.group(1)}{m.group(2)}{p}", text)
		else:
			text, count = pattern.subn(placeholder, text)
		total += count
	return text, total


# --- LEAK-01: narrow contact masking for free text a person reads (management proposal reasons) -----------------
#
# ``redact_contact`` masks ONLY phone numbers and e-mail addresses (owner decision 2026-12-09), not the full
# ``redact`` policy above: a proposal reason is read by an approver, so ticket IDs ("HD Ticket 0032") and words
# after "account"/"code" must stay legible. Placeholders: ``[redacted:phone]``, ``[redacted:email]``.
#
# * email - a dedicated whole-address matcher (NOT ``RULES[0]``, which stays as it is for call summaries): the local
#   part may hold RFC-ish punctuation (``!#$%&'*+/=?^_`{|}~.-``) and Unicode letters; every domain label may be
#   Unicode or punycode (``xn--p1ai``); the domain needs no dot (``jo@localhost``); the whole address is replaced.
# * phone - FAILS CLOSED. A unit is a digit or an English digit word (``zero`` ... ``nine``: a whole word, any case, no
#   letter attached; a numeral may touch it, ``876five550142``). A RUN is units joined by horizontal whitespace, ``.``,
#   ``(``, ``)`` and ASCII or Unicode hyphens and dashes U+2010-U+2015 (so no-break spaces and en dashes join a number),
#   with an optional leading ``+``/``(``. A run, or a group of runs (below), holding 7 or MORE units is masked. There is
#   no upper bound and no exemption: a run that begins with a 4-6 digit ticket ID is masked whole (``5550 (199)``). Runs
#   under 7 units (a standalone ticket ID such as ``0032``, "4 pm", 4-6 digit numbers) stay.
# * grouping - two runs apart by only a GAP (any of whitespace including line breaks, ``.``, ``(``, ``)``, ``/``, ``,``,
#   ``_``, the dashes), at least one of them whitespace, ``/``, ``,`` or ``_``, are one number (``876/555/0142``,
#   ``876 555<LF>0142``, ``eight, seven, six, ...``) when both hold 2-9 units, or one is a single digit word. A single
#   digit between two such runs is bridged (``876/5/550142``). A run of 10+ units is a complete number by itself
#   and joins nothing (two phone numbers on two lines are masked one by one), except that an international-looking
#   run (leading ``+`` or ``00``, or 11+ units) of up to 14 units takes a following 2-9 unit run up to 15 units
#   (``+44 7911 1234<LF>56``). A column of single digits or a list ``1, 2, 3, 4, 5, 6, 7`` is not a number.
# * dates - standalone REAL calendar dates (``YYYY-MM-DD``, year 19xx/20xx, validated with ``datetime.date``;
#   ``2026-02-29`` and ``2026-04-31`` are not dates; not directly after ``+``) are found first and act as DELIMITERS
#   (kept as they are, never merged into a phone run), EXCEPT when a run of 1-6 units touches the date through a gap
#   (``1990-12-12 34 56``, ``1990-12-12<LF>34 56``, ``34/56/1990-12-12``): the date is then the head or tail of a longer
#   number and is masked with it. Through a gap that holds a line break, ``/``, ``,`` or ``_`` the touching run needs 2
#   units (or a single digit followed by such a run), like any join; a lone digit word never touches; a clock time
#   (``2026-12-01 10:30``) is no run. A 7+ unit neighbour is masked alone and the date stays. A date shape that is not
#   a calendar date (``2026-99-99``) is just digits and is masked as a run; a date glued to digits by a hyphen or more
#   digits (``2026-12-018765550199``, ``876-555-2026-12-01``) is not a standalone date and is masked with its run.
#   Known false positives accepted (safe direction): any 7+ digit run, e.g. an IPv4 address ``192.168.100.200``,
#   a 16-digit number, a ticket ID directly followed by a phone number, two 4-digit ticket IDs joined by a comma
#   (``tickets 0032, 0033``), ``pages 12, 34, 56, 78``, an amount of 7+ digits (``10,000,000``; ``1,000,000`` stays),
#   a ``dd/mm/yyyy`` date, a date next to another number
#   (``2026-12-01 5 tickets``, ``0032<LF>2026-12-01``), a ``+`` number or 11-digit number followed by a 2-9 digit
#   number after a gap (``+1 876 555 0199, 15 minutes``), seven or more digit words in a row or in a list.
#   Known limits (NOT masked; a requester who sets out to leak a number can still do it): ``oh`` for zero,
#   ``double``/``triple``, other languages and homophones; the separators ``;`` ``|`` ``~`` ``*``, and a zero-width
#   space (U+200B), soft hyphen (U+00AD) or other format character inside a number; ``:`` (kept for clock times);
#   a full-width ``@`` in an e-mail address and ``jo (at) corp``; a lone digit left over after a line break
#   (``876 555 014<LF>2``) or dropped next to the country code (``+1/876/555/0142``); two or more single digits in a row
#   inside one number (``876/5/5/50142``); a plain 10-digit number followed on the next line by a 2-9 digit group
#   (``876 555 0199<LF>12``: it is taken for a second number).
#
# Run time: the phone matching is linear in the length of the text (no repeated group has two branches that match the
# same character; gaps are one flat character class; a date looks only at its neighbouring runs).
# ``tests/test_leak01_masking_residuals.py`` runs worst-case inputs under a time bound. The e-mail matcher
# (:class:`_EmailMatcher`) is linear too. The plain pattern it replaces was quadratic in the length of ONE unbroken token
# of local-part characters (about 1.6 s at 30,000 characters), which a Flow tool result (PR #55) can be.
#
# Idempotent: the placeholders contain no digits or ``@`` and no digit word, so masking masked text changes nothing.

_LOCAL_CHAR = r"[\w!#$%&'*+/=?^`{|}~.-]"
_LABEL = r"\w(?:[\w-]*\w)?"
# The domain needs no dot (``jo@localhost``).
_EMAIL = _EmailMatcher(_LOCAL_CHAR, rf"{_LABEL}(?:\.{_LABEL})*")
CONTACT_RULES: tuple[tuple[str, _Subn], ...] = (("email", _EMAIL),)
# a standalone ISO date candidate: not glued to more digits (or to digits by a hyphen, or to a ``+``) on either side;
# the year is 19xx/20xx and ``_real_date`` additionally requires a real calendar date
# A date is a delimiter only when no digit is attached on either side, directly or through ANY dash the phone
# matcher accepts (ASCII "-" and U+2010-U+2015): otherwise it is part of a connected digit run (Sol PR41 R3).
_DATE = re.compile(
	r"(?<![\d+])(?<!\d[\u2010-\u2015-])((?:19|20)\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)(?![\u2010-\u2015-]\d)"
)
_HSPACE = r"[^\S\r\n\v\f\x85\u2028\u2029]"  # any whitespace except a line break
_SEP = rf"(?:{_HSPACE}|[.()\u2010-\u2015-])"  # plus ASCII and Unicode hyphens/dashes
# a digit unit: a digit or an English digit word (whole word, any case, no letter attached; a numeral may touch it);
# ``one`` inside ``someone`` or ``phone`` is not a unit
_UNIT = re.compile(r"\d|(?<![^\W\d_])(?i:zero|one|two|three|four|five|six|seven|eight|nine)(?![^\W\d_])")
_RUN = re.compile(rf"[+(]{{0,2}}(?:{_UNIT.pattern})(?:{_SEP}*(?:{_UNIT.pattern}))*")
_WORD = re.compile(r"[^\W\d_]")  # a run of one unit is a digit word if it holds a letter
# the characters between two runs: ONE flat class (an alternation of overlapping branches would backtrack
# exponentially); it holds a break (``_GAP_BREAK``) when it joins two runs, and ``_BREAK`` is a real line break or ``/,_``
_GAP_CHARS = r"\s.()/,_\u2010-\u2015-"
_GAP = re.compile(rf"[{_GAP_CHARS}]+")
_GAP_ANY = re.compile(rf"[{_GAP_CHARS}]*")
_GAP_BREAK = re.compile(r"[\s/,_]")
_BREAK = re.compile(r"[\r\n\v\f\x85\u2028\u2029/,_]")
# a clock time: ``:`` next to digits; a digit run that was masked (``10:[redacted:phone]``) still counts, so that
# masking twice changes nothing
_COLON_DIGIT = re.compile(r":(?:\d|\[redacted:phone\])")
_DIGITS_THEN_COLON = re.compile(r"(?:\d|\[redacted:phone\]):\Z")
_INTERNATIONAL = re.compile(r"\(?(?:\+|00)")
PHONE_MIN_DIGITS = 7
# a run this long is a complete number by itself: it is never joined to its neighbour
_WHOLE_NUMBER_UNITS = 10
_MAX_NUMBER_UNITS = 15  # E.164: an international number is never longer
_PHONE = PLACEHOLDER.format(kind="phone")


def _real_date(match: re.Match[str]) -> bool:
	"""True if the ISO candidate is a real calendar date (``2026-02-29`` and ``2026-04-31`` are not)."""
	try:
		datetime.date(*(int(part) for part in match.groups()))
	except ValueError:
		return False
	return True


def _units(run: re.Match[str]) -> int:
	return len(_UNIT.findall(run.group(0)))


def _joins(gap: str) -> bool:
	"""True if ``gap`` may hold two runs together: gap characters only, at least one of them whitespace, ``/ , _``."""
	return bool(_GAP.fullmatch(gap) and _GAP_BREAK.search(gap))


def _run_kind(text: str, units: int) -> str:
	"""``M`` 2-9 units; ``W`` / ``S`` a single digit word / digit; ``O`` a 10-14 unit run that may continue after a gap
	(a ``+`` or ``00`` prefix, or 11+ units); ``L`` a complete number of 10+ units."""
	if units >= _WHOLE_NUMBER_UNITS:
		if units < _MAX_NUMBER_UNITS and (units > _WHOLE_NUMBER_UNITS or _INTERNATIONAL.match(text)):
			return "O"
		return "L"
	if units >= 2:
		return "M"
	return "W" if _WORD.search(text) else "S"


def _touches(units: int, word: bool, gap: str) -> bool:
	"""True if a run of ``units`` units, separated from a date by ``gap``, makes the date part of a longer number."""
	if not 0 < units < PHONE_MIN_DIGITS:
		return False
	if _BREAK.search(gap):
		return units >= 2
	return not (units == 1 and word)


def _bridges(text: str, position: int, upper: int) -> bool:
	"""True if, behind the lone digit that ends at ``position``, a 2-6 unit run follows through a joining gap."""
	nxt = _RUN.match(text, _GAP_ANY.match(text, position, upper).end(), upper)
	return bool(nxt and _joins(text[position : nxt.start()]) and 2 <= _units(nxt) < PHONE_MIN_DIGITS)


def _touches_right(text: str, date: re.Match[str], upper: int) -> bool:
	end = date.end()
	run = _RUN.match(text, _GAP_ANY.match(text, end, upper).end(), upper)
	if not run or _COLON_DIGIT.match(text, run.end()):  # a clock time (``2026-12-01 10:30``) is no run
		return False
	units, word, gap = _units(run), bool(_WORD.search(run.group(0))), text[end : run.start()]
	if _touches(units, word, gap):
		return True
	return units == 1 and not word and bool(_BREAK.search(gap)) and _bridges(text, run.end(), upper)


def _touches_left(text: str, date: re.Match[str], lower: int) -> bool:
	start = date.start()
	before = last = None
	for run in _RUN.finditer(text, lower, start):
		before, last = last, run
	if last is None or not _GAP_ANY.fullmatch(text, last.end(), start):
		return False
	if _DIGITS_THEN_COLON.search(text, max(0, last.start() - 18), last.start()):
		return False  # the tail of a clock time (``10:30 2026-12-01``)
	units, word, gap = _units(last), bool(_WORD.search(last.group(0))), text[last.end() : start]
	if _touches(units, word, gap):
		return True
	if units == 1 and not word and _BREAK.search(gap) and before is not None:
		return _joins(text[before.end() : last.start()]) and 2 <= _units(before) < PHONE_MIN_DIGITS
	return False


def _joins_short_run(text: str, date: re.Match[str], lower: int, upper: int) -> bool:
	"""True if a short run (1-6 units) touches ``date`` through a gap, within ``lower``..``upper``: the date is then the
	head or tail of a longer number (``1990-12-12 34 56``, ``34/56/1990-12-12``) and is not a delimiter. A run that is a
	7+ digit number on its own is masked by itself and leaves the date alone; a clock time (``10:30``) is no run."""
	return _touches_right(text, date, upper) or _touches_left(text, date, lower)


def _run_spans(segment: str) -> list[tuple[int, int]]:
	"""The spans of every run, or group of joined runs, of 7+ units in text that holds no date. No exemptions: fail closed.

	Runs apart by a gap that holds whitespace, ``/``, ``,`` or ``_`` are one number when each holds 2-9 units or is a
	digit word, or when one lone digit sits between two such runs (``876/5/550142``); a 10+ unit run joins nothing,
	except that a 10-14 unit international-looking run takes a following 2-9 unit run (``+44 7911 1234<LF>56``)."""
	runs: list[tuple[int, int, int, str]] = []  # (start, end, units, kind)
	for match in _RUN.finditer(segment):
		units = _units(match)
		runs.append((match.start(), match.end(), units, _run_kind(match.group(0), units)))
	groups: list[list[int]] = []  # [start, end, units]
	state = ""  # kind of the last run of the current group; ``B`` for a bridged single digit
	for index, (start, end, units, kind) in enumerate(runs):
		if groups and _joins(segment[groups[-1][1] : start]):
			group = groups[-1]
			if kind in ("M", "W") and state in ("M", "W", "B"):
				join = True
			elif kind == "M" and state == "O":
				join = group[2] + units <= _MAX_NUMBER_UNITS
			elif kind == "S" and state == "M" and index + 1 < len(runs):
				after = runs[index + 1]
				join = after[3] == "M" and _joins(segment[end : after[0]])
			else:
				join = False
			if join:
				group[1:] = [end, group[2] + units]
				state = "B" if kind == "S" else kind
				continue
		groups.append([start, end, units])
		state = kind
	return [(start, end) for start, end, units in groups if units >= PHONE_MIN_DIGITS]


def _replace_spans(text: str, spans: list[tuple[int, int]], placeholder: str = _PHONE) -> str:
	"""``text`` with each span (sorted, not overlapping) replaced by ``placeholder`` (the phone placeholder by default)."""
	out: list[str] = []
	last = 0
	for start, end in spans:
		out += [text[last:start], placeholder]
		last = end
	out.append(text[last:])
	return "".join(out)


def _mask_runs(segment: str) -> tuple[str, int]:
	"""Mask every run, or group of joined runs, of 7+ units in text that holds no date (see :func:`_run_spans`)."""
	spans = _run_spans(segment)
	return _replace_spans(segment, spans), len(spans)


def _leak01_phone_spans(text: str) -> list[tuple[int, int]]:
	"""The spans LEAK-01 masks as phone numbers in ``text`` (e-mail addresses already masked): every run of 7+ units
	between the real standalone ISO dates that no short digit run touches, which are delimiters."""
	dates = [date for date in _DATE.finditer(text) if _real_date(date)]
	delimiters = [
		date
		for index, date in enumerate(dates)
		if not _joins_short_run(
			text,
			date,
			dates[index - 1].end() if index else 0,
			dates[index + 1].start() if index + 1 < len(dates) else len(text),
		)
	]
	spans: list[tuple[int, int]] = []
	last = 0
	for date in delimiters:
		spans += [(last + start, last + end) for start, end in _run_spans(text[last : date.start()])]
		last = date.end()
	spans += [(last + start, last + end) for start, end in _run_spans(text[last:])]
	return spans


def redact_contact(text: str) -> tuple[str, int]:
	"""Return ``(text with phone numbers and e-mail addresses masked, number of replacements)``.

	E-mail addresses go first (whole address). Then real standalone ISO calendar dates (unless a short digit run touches
	them) are set aside as delimiters and every run of 7+ digit units between them is masked (no upper bound)."""
	total = 0
	for kind, pattern in CONTACT_RULES:
		text, count = pattern.subn(PLACEHOLDER.format(kind=kind), text)
		total += count
	spans = _leak01_phone_spans(text)
	return _replace_spans(text, spans), total + len(spans)


# --- L-MASK-1: strict contact masking for Frappe Flow tool results (I10, docs/12 Flow controls, G-49/R16) ---------
#
# The LEAK-01 rules above are unchanged (proposal reasons keep their stored hashes). Flow reads go to a provider, so
# ``redact_contact_strict`` closes the residual that ``redact_contact`` leaves open:
#
# * invisible format characters (zero-width space and joiners, soft hyphen, bidi controls, BOM; Unicode category Cf)
#   are removed first, so a zero-width space inside ``876 555 0199`` does not split the number;
# * the text is normalised with NFKC, so fullwidth digits, the fullwidth at sign and fullwidth hyphens become
#   their ASCII forms before matching;
# * between two digits of one run, ANY whitespace (a line break included), and . ( ) [ ] { } / , _ : ; | ~ * and the
#   middle dot, and every ASCII or Unicode hyphen and dash (U+2010-U+2015, U+2212, U+FE58, U+FE63, U+FF0D) are allowed.
#   So 876/555/0199, 876_555_0199, 876, 555, 0199 and a number split by a line break are masked whole.
#
# Fails closed in the same direction: a ticket list such as ``0032, 0033`` also joins (8 digits) and is masked.
# Dates (standalone real calendar dates are delimiters) and the 7-digit floor are as in the first LEAK-01 masker; the
# e-mail matcher is :data:`_EMAIL`. The strict spans and the spans LEAK-01 finds in the same text are masked together
# (their union, :func:`redact_contact_strict`), so everything LEAK-01 masks (digit words, a date that a short run touches)
# is masked here too: this masker is never weaker than it on the text as the caller sent it (phone numbers and e-mail
# addresses alike; the property tests are in ``tests/test_flow_mask_patterns.py``).

_STRICT_SEP = r"(?:\s|[.()\[\]{}/,_:;|~*\u00b7\u2010-\u2015\u2212\ufe58\ufe63\uff0d-])"
_RUN_STRICT = re.compile(rf"[+(\[{{]{{0,2}}\d(?:{_STRICT_SEP}*\d)*")


def _without_format_characters(text: str) -> str:
	"""Text with every Unicode format character (category Cf) removed and NFKC-normalised."""
	kept = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
	return unicodedata.normalize("NFKC", kept)


def _normalised_with_origin(raw: str) -> tuple[str, list[int] | None]:
	"""``_without_format_characters(raw)`` and, for each character of it, the index of the ``raw`` character it comes from.

	The text is normalised one cluster at a time (a starter and the combining marks after it), which is how NFKC composes. The
	origin of every character a cluster produces is the first raw character of the cluster, so the list never decreases. When
	the clusters do not add up to the normal form of the whole text (a composition across two starters, as in Hangul jamo), the
	origin is None and the caller fails closed."""
	norm = _without_format_characters(raw)
	if norm == raw:
		return norm, list(range(len(raw)))
	origin: list[int] = []
	pieces: list[str] = []
	cluster: list[str] = []
	first = 0

	def flush() -> None:
		if cluster:
			piece = unicodedata.normalize("NFKC", "".join(cluster))
			pieces.append(piece)
			origin.extend([first] * len(piece))

	for index, ch in enumerate(raw):
		if unicodedata.category(ch) == "Cf":
			continue
		if not cluster or unicodedata.combining(ch) == 0:
			flush()
			cluster = []
			first = index
		cluster.append(ch)
	flush()
	return (norm, origin) if "".join(pieces) == norm else (norm, None)


def _carry_through_replacement(
	spans: list[tuple[int, int]], replaced: list[tuple[int, int]], replacement: int
) -> list[tuple[int, int]]:
	"""Map ``spans`` of a text to the same text after each span of ``replaced`` (sorted, not overlapping) became
	``replacement`` characters. A boundary that falls inside a replaced span moves to the edge of its replacement that keeps the
	span whole, so the result covers what the span covered."""
	if not replaced:
		return list(spans)
	ends = [end for _, end in replaced]
	shifts = [0]
	for start, end in replaced:
		shifts.append(shifts[-1] + (end - start) - replacement)

	def move(position: int, *, end: bool) -> int:
		k = bisect.bisect_right(ends, position)  # replaced spans that end at or before the position
		if k < len(replaced) and replaced[k][0] < position < replaced[k][1]:
			return replaced[k][0] - shifts[k] + (replacement if end else 0)
		return position - shifts[k]

	moved = [(move(start, end=False), move(end, end=True)) for start, end in spans]
	return [(start, end) for start, end in moved if end > start]


def _raw_leak01_spans(raw: str, norm: str, text_emails: list[tuple[int, int]]) -> list[tuple[int, int]]:
	"""The spans LEAK-01 masks as phone numbers in the RAW text (Opus review of PR #55, N-7), as spans of the text the strict
	masker works on: ``norm`` (the raw text without format characters, NFKC) with the e-mail addresses ``text_emails`` masked.

	LEAK-01's grouping is not monotone (a run of 10 or more units joins nothing, and a date stops being a delimiter when a short
	run touches it), so removing a zero-width space or a soft hyphen, or turning a fullwidth dash into ``-``, can regroup the text
	and leave units that LEAK-01 on the raw text masks. Computing its spans on the raw text and carrying them over makes the
	strict masker never weaker than LEAK-01 on what it was given, not only on the normalised text."""
	emails = _EMAIL.spans(raw)
	filled = raw
	for start, end in reversed(emails):  # an inert filler of the same length: the raw coordinates stay as they are
		filled = filled[:start] + "[" + "x" * (end - start - 2) + "]" + filled[end:]
	found = _leak01_phone_spans(filled)
	if not found:
		return []
	origin = _normalised_with_origin(raw)[1]
	if origin is None:
		return [(0, len(norm))]  # the text could not be mapped: mask all of it rather than guess
	in_norm: list[tuple[int, int]] = []
	for start, end in found:
		low, high = bisect.bisect_left(origin, start), bisect.bisect_left(origin, end)
		if high > low:
			in_norm.append((low, high))
	return _carry_through_replacement(in_norm, text_emails, len(PLACEHOLDER.format(kind="email")))


def _raw_email_spans(raw: str, norm: str) -> list[tuple[int, int]]:
	"""The spans LEAK-01 masks as e-mail addresses in the RAW text (Opus review of PR #69, C-1), as spans of ``norm``.

	Removing an invisible character can join what the raw text keeps apart: two addresses glued by a zero-width space
	(``x@y.test1`` U+200B ``x@y.test2``) are two addresses to LEAK-01 on the raw text, but the matcher sees one run on the normalised
	text and takes the first address up to the second ``@``, leaving a fragment of the second. Carrying the raw spans over
	through the same character-origin map as :func:`_raw_leak01_spans` makes the strict masker mask every address LEAK-01 masks
	in what the caller sent. Empty when normalising changed nothing (the two texts then have the same spans)."""
	if norm == raw:
		return []
	found = _EMAIL.spans(raw)
	if not found:
		return []
	origin = _normalised_with_origin(raw)[1]
	if origin is None:
		return [(0, len(norm))]  # the text could not be mapped: mask all of it rather than guess
	in_norm: list[tuple[int, int]] = []
	for start, end in found:
		low, high = bisect.bisect_left(origin, start), bisect.bisect_left(origin, end)
		if high > low:
			in_norm.append((low, high))
	return in_norm


def _strict_run_spans(segment: str) -> list[tuple[int, int]]:
	"""The spans of every digit run (strict separators) of 7+ digits in text that holds no date. No exemptions: fail
	closed."""
	return [
		match.span()
		for match in _RUN_STRICT.finditer(segment)
		if len(re.findall(r"\d", match.group(0))) >= PHONE_MIN_DIGITS
	]


def _strict_phone_spans(text: str) -> list[tuple[int, int]]:
	"""The spans the strict rules mask as phone numbers in ``text`` (e-mail addresses already masked): every strict run of
	7+ digits between the real standalone ISO dates, which are delimiters."""
	spans: list[tuple[int, int]] = []
	last = 0
	for date in filter(_real_date, _DATE.finditer(text)):
		spans += [(last + start, last + end) for start, end in _strict_run_spans(text[last : date.start()])]
		last = date.end()
	spans += [(last + start, last + end) for start, end in _strict_run_spans(text[last:])]
	return spans


def _union(*groups: list[tuple[int, int]]) -> list[tuple[int, int]]:
	"""The spans of every group merged: overlapping or touching spans become one."""
	merged: list[tuple[int, int]] = []
	for start, end in sorted(span for group in groups for span in group):
		if merged and start <= merged[-1][1]:
			merged[-1] = (merged[-1][0], max(merged[-1][1], end))
		else:
			merged.append((start, end))
	return merged


def _spans_in_original(
	masked: list[tuple[int, int]], found: list[tuple[int, int]], replacement: int = len(_PHONE)
) -> list[tuple[int, int]]:
	"""Map spans found in a text that had ``masked`` (spans of the original, sorted, not overlapping) replaced by a placeholder
	of ``replacement`` characters (the phone placeholder by default) back to spans of the original text. A span that touches a
	placeholder takes in its whole original span."""
	# pieces of the masked text: (start in masked text, start in original, end in original, is a placeholder)
	pieces: list[tuple[int, int, int, bool]] = []
	position = origin = 0
	for start, end in masked:
		if start > origin:
			pieces.append((position, origin, start, False))
			position += start - origin
		pieces.append((position, start, end, True))
		position += replacement
		origin = end
	pieces.append((position, origin, origin + max((end for _, end in found), default=0) + 1, False))
	starts = [piece[0] for piece in pieces]
	out: list[tuple[int, int]] = []
	for start, end in found:
		first, last = pieces[bisect.bisect_right(starts, start) - 1], pieces[bisect.bisect_right(starts, end - 1) - 1]
		low = first[1] if first[3] else first[1] + start - first[0]
		high = last[2] if last[3] else last[1] + end - last[0]
		out.append((low, high))
	return out


def _strict_pass(text: str) -> tuple[str, int, bool]:
	"""One pass of :func:`redact_contact_strict`: ``(masked text, replacements, widened)``. ``widened`` says the spans LEAK-01
	finds in the raw text covered more than the other sets together (phone spans or e-mail addresses), so the masked text may
	hold units that a second pass would still mask (a date the raw span cut in two stops being a date).

	Never weaker than LEAK-01 (Opus review of PR #55, F-3 and N-7; of PR #69, C-1). The text is normalised and its e-mail
	addresses are masked, the union of those of the normalised text and those LEAK-01 finds in the raw text
	(:func:`_raw_email_spans`); then the union is masked of (a) the strict spans, (b) the spans LEAK-01 finds in that same text, (c) the spans
	LEAK-01 finds once the strict spans are masked (mapped back to the text), which is what an earlier version of this function
	masked, so nothing it masked is lost, and (d) the spans LEAK-01 finds in the RAW text, carried over to the normalised text
	(:func:`_raw_leak01_spans`), so the result is not weaker than LEAK-01 on what the caller sent, whatever its invisible
	characters and fullwidth dashes do to LEAK-01's grouping. Running LEAK-01 only on the strict output was not enough: the
	strict placeholder stops LEAK-01 joining digit words and digits, so ``eight seven six 555 0199`` kept its digit words.
	:func:`redact_contact` still runs on the result, so anything it would still mask is masked."""
	raw = text
	norm = _without_format_characters(raw)
	# E-mail addresses first: those of the normalised text, and those LEAK-01 finds in the raw text (C-1). The raw spans only
	# ever add: when each lies inside a span of the normalised text, the normalised spans stand as they are.
	norm_emails = _EMAIL.spans(norm)
	raw_emails = _raw_email_spans(raw, norm)
	covered = all(any(s <= start and end <= e for s, e in norm_emails) for start, end in raw_emails)
	text_emails = norm_emails if covered else _union(norm_emails, raw_emails)
	email_mark = PLACEHOLDER.format(kind="email")
	text = _replace_spans(norm, text_emails, email_mark)
	total = len(text_emails)
	legacy: list[tuple[int, int]] = []
	if not covered:
		# What LEAK-01 finds when only the addresses of the normalised text are masked (the masker before C-1): digits that the
		# wider address now hides can no longer join the numbers around them, so its spans are carried over to this text.
		found = _leak01_phone_spans(_replace_spans(norm, norm_emails, email_mark))
		legacy = _carry_through_replacement(
			_spans_in_original(norm_emails, found, len(email_mark)), text_emails, len(email_mark)
		)
	strict = _strict_phone_spans(text)
	after_strict = _spans_in_original(strict, _leak01_phone_spans(_replace_spans(text, strict)))
	raw_spans = _raw_leak01_spans(raw, norm, text_emails)
	base = _union(strict, _leak01_phone_spans(text), after_strict, legacy)
	spans = _union(base, raw_spans)
	text = _replace_spans(text, spans)
	text, extra = redact_contact(text)
	return text, total + len(spans) + extra, spans != base or not covered


_STRICT_MAX_PASSES = 4


def redact_contact_strict(text: str) -> tuple[str, int]:
	"""Return ``(text with phone numbers and e-mail addresses masked, number of replacements)`` under the strict
	L-MASK-1 separator rules. The output is the normalised text with the masks applied (format characters removed).

	One pass of :func:`_strict_pass` is final unless the raw-text spans widened it; then the result is masked again, so that
	masking masked text changes nothing (idempotent), as for LEAK-01. Each further pass finds fewer units, and the loop stops
	after :data:`_STRICT_MAX_PASSES` passes whatever it finds (the text is then masked at least as much as one pass masks it)."""
	total = 0
	for _ in range(_STRICT_MAX_PASSES):
		text, count, widened = _strict_pass(text)
		total += count
		if not widened:
			break
	return text, total


# --- S1-8: call transcript redaction (owner ruling T2; ``redact`` and ``redact_contact`` stay unchanged) ---------
#
# ``redact_transcript`` is applied to every transcript line before storage, in this order (each step is a fixed
# placeholder ``[redacted:<kind>]`` that holds no digit, no ``@`` and no digit word, so the result is idempotent):
#
# 1. code - any 6-unit window of a digit or digit-word run (commas join units in this step only), normalised
#    to digits, whose HMAC equals an issued verification code's stored ``code_hash`` (``code_secrets``:
#    ``(code_salt, code_hash)`` pairs, ``pepper`` as the HMAC key; the message format is
#    ``verification.code_hash``'s, pinned by a test). The plain code is never stored.
# 2. booking - the exact references of this session (``exact_refs``, case-insensitive), then the booking pattern.
# 3. card - a 13-19 digit run (single space or dash separators) that passes the Luhn check.
# 4. floor - ``redact()``'s rules (e-mail, secret keyword values, tokens, 4+ digit runs), then ``redact_contact``.
# 5. number - any remaining run of 4 or more digit-word units.
TRANSCRIPT_CODE_WINDOW = 6  # units: an issued verification code has CODE_DIGITS (6) digits
TRANSCRIPT_NUMBER_UNITS = 4
TRANSCRIPT_FLOOR_PASSES = 8
_CODE_MESSAGE = "ai-verification-code:v1:{salt}:{code}"  # verification.code_hash's message (pinned by a test)
_BOOKING_REF = re.compile(r"\b[A-Z]{2,6}(?:-[A-Z0-9]{2,6})*-\d{3,}\b")
_CARD_RUN = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
# The code step only: a code read out as a list ("4, 8, 1, 5, 1, 6", "481, 516"). Commas join units here
# and nowhere else (the floor, phone and number rules keep ``_SEP``/``_RUN``, so "1,200" stays a price).
_CODE_SEP = rf"(?:{_SEP}|,)"
_CODE_RUN = re.compile(rf"[+(]{{0,2}}(?:{_UNIT.pattern})(?:{_CODE_SEP}*(?:{_UNIT.pattern}))*")
_WORD_DIGITS = {
	"zero": "0",
	"one": "1",
	"two": "2",
	"three": "3",
	"four": "4",
	"five": "5",
	"six": "6",
	"seven": "7",
	"eight": "8",
	"nine": "9",
}


def code_digest(code: str, salt: str, pepper: bytes) -> str:
	"""HMAC-SHA256 of a candidate code: the same value ``verification.code_hash`` stores for a real code."""
	message = _CODE_MESSAGE.format(salt=salt, code=code).encode()
	return hmac.new(pepper, message, hashlib.sha256).hexdigest()


def _unit_digit(token: str) -> str:
	word = _WORD_DIGITS.get(token.lower())
	return word if word is not None else str(int(token))


def luhn_valid(digits: str) -> bool:
	"""Luhn (mod 10) check of a digit string."""
	total = 0
	for position, char in enumerate(reversed(digits)):
		value = int(char)
		if position % 2:
			value *= 2
			if value > 9:
				value -= 9
		total += value
	return total % 10 == 0


def _splice(text: str, spans: list[tuple[int, int]], placeholder: str) -> tuple[str, int]:
	"""Replace the merged ``spans`` of ``text`` by ``placeholder``; returns ``(text, merged span count)``."""
	if not spans:
		return text, 0
	merged: list[list[int]] = []
	for start, end in sorted(spans):
		if merged and start <= merged[-1][1]:
			merged[-1][1] = max(merged[-1][1], end)
		else:
			merged.append([start, end])
	pieces: list[str] = []
	cursor = 0
	for start, end in merged:
		pieces.append(text[cursor:start])
		pieces.append(placeholder)
		cursor = end
	pieces.append(text[cursor:])
	return "".join(pieces), len(merged)


def _code_spans(text: str, secrets: tuple[tuple[str, str], ...], pepper: bytes) -> list[tuple[int, int]]:
	spans: list[tuple[int, int]] = []
	for run in _CODE_RUN.finditer(text):
		units = [
			(run.start() + unit.start(), run.start() + unit.end(), _unit_digit(unit.group(0)))
			for unit in _UNIT.finditer(run.group(0))
		]
		for index in range(len(units) - TRANSCRIPT_CODE_WINDOW + 1):
			window = units[index : index + TRANSCRIPT_CODE_WINDOW]
			candidate = "".join(unit[2] for unit in window)
			if any(
				hmac.compare_digest(code_digest(candidate, salt, pepper), digest) for salt, digest in secrets
			):
				spans.append((window[0][0], window[-1][1]))
	return spans


def _mask_cards(text: str) -> tuple[str, int]:
	count = 0

	def replace(match: re.Match[str]) -> str:
		nonlocal count
		digits = re.sub(r"\D", "", match.group(0))
		if 13 <= len(digits) <= 19 and luhn_valid(digits):
			count += 1
			return PLACEHOLDER.format(kind="card")
		return match.group(0)

	return _CARD_RUN.sub(replace, text), count


def _mask_digit_word_runs(text: str) -> tuple[str, int]:
	count = 0

	def replace(match: re.Match[str]) -> str:
		nonlocal count
		if len(list(_UNIT.finditer(match.group(0)))) >= TRANSCRIPT_NUMBER_UNITS:
			count += 1
			return PLACEHOLDER.format(kind="number")
		return match.group(0)

	return _RUN.sub(replace, text), count


def redact_transcript(
	text: str,
	*,
	code_secrets: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
	exact_refs: tuple[str, ...] | list[str] = (),
	pepper: bytes = b"",
) -> tuple[str, int]:
	"""Redact one transcript line: ``(redacted text, number of replacements)``.

	Linear in ``len(text)`` times the number of issued codes loaded for the session (``code_secrets``):
	the code step checks each 6-unit window against every issued code hash. See the section comment for
	the order."""
	total = 0
	secrets = tuple((str(salt), str(digest)) for salt, digest in code_secrets)
	if secrets:
		text, count = _splice(text, _code_spans(text, secrets, pepper), PLACEHOLDER.format(kind="code"))
		total += count
	refs = sorted({ref for ref in exact_refs if ref}, key=len, reverse=True)
	if refs:
		pattern = re.compile("|".join(re.escape(ref) for ref in refs), re.IGNORECASE)
		text, count = pattern.subn(PLACEHOLDER.format(kind="booking"), text)
		total += count
	text, count = _BOOKING_REF.subn(PLACEHOLDER.format(kind="booking"), text)
	total += count
	text, count = _mask_cards(text)
	total += count
	# The floor runs to a fixed point: the secret rule can match a placeholder left by an earlier pass
	# ("password is [redacted:secret]"), so one pass is not idempotent. Bounded, and every pass only replaces text.
	for _ in range(TRANSCRIPT_FLOOR_PASSES):
		previous = text
		text, count = redact(text)
		total += count
		text, count = redact_contact(text)
		total += count
		text, count = _mask_digit_word_runs(text)
		total += count
		if text == previous:
			break
	return text, total
