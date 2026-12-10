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

import datetime
import re

PLACEHOLDER = "[redacted:{kind}]"

RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
	("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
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
#   Unicode or punycode (``xn--p1ai``); the whole address is replaced.
# * phone - FAILS CLOSED. Standalone REAL calendar dates (``YYYY-MM-DD``, year 19xx/20xx, validated with
#   ``datetime.date``: ``2026-02-29`` and ``2026-04-31`` are not dates) are found first and act as DELIMITERS (kept as
#   they are, never merged into a phone run), EXCEPT when a run of 1-6 digits touches the date through the run
#   separators (``1990-12-12 34 56``: the date is then the head of a longer number and is masked with it; a clock time
#   such as ``2026-12-01 10:30`` is not such a run). In the text between them, every digit run (optional leading
#   ``+``/``(``; any whitespace except a line break, ``.``, ``(``, ``)`` and ASCII or Unicode hyphens and dashes
#   U+2010-U+2015 allowed between digits, so no-break spaces and en dashes join a number) holding 7 or MORE digit
#   units is masked. A unit is a digit or an English digit word (``zero`` ... ``nine``, whole word, any case).
#   There is no upper bound and no exemption: a run that begins with a 4-6 digit ticket ID is masked whole
#   (``5550 (199)``). Runs under 7 digits (a standalone ticket ID such as ``0032``, "4 pm", 4-6 digit numbers) stay.
#   Two runs separated only by a line break, ``/``, ``,`` or ``_`` (``876/555/0142``, ``876 555<LF>0142``) are joined
#   when neither is a complete number of 10+ digits on its own (each one is masked separately) and each holds at
#   least two digits (a column of single digits or a list ``1, 2, 3, 4, 5, 6, 7`` is not a number). A date shape that is not a
#   calendar date (``2026-99-99``, ``2026-02-29``) is just digits and is masked as a run; a date glued to digits by a
#   hyphen or more digits (``2026-12-018765550199``, ``876-555-2026-12-01``) is not a standalone date and is masked
#   with its run.
#   Known false positives accepted (safe direction): any 7+ digit run, e.g. an IPv4 address ``192.168.100.200``,
#   a 16-digit number, a ticket ID directly followed by a phone number, two 4-digit ticket IDs joined by a comma
#   (``tickets 0032, 0033``), a date followed by another number (``2026-12-01 5 tickets``), a ``dd/mm/yyyy`` date, or
#   seven English digit words in a row. Documented limits (not masked): ``oh`` for zero, ``double``/``triple``, other
#   languages and homophones.
#
# Idempotent: the placeholders contain no digits or ``@``, so masking masked text changes nothing.

_LOCAL = r"[\w!#$%&'*+/=?^`{|}~.-]+"
_LABEL = r"\w(?:[\w-]*\w)?"
_EMAIL = re.compile(rf"{_LOCAL}@{_LABEL}(?:\.{_LABEL})*")  # the domain needs no dot: ``jo@localhost``
CONTACT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (("email", _EMAIL),)
# a standalone ISO date candidate: not glued to more digits (or to digits by a hyphen) on either side; the year is
# 19xx/20xx and ``_real_date`` additionally requires a real calendar date
# A date is a delimiter only when no digit is attached on either side, directly or through ANY dash the phone
# matcher accepts (ASCII "-" and U+2010-U+2015): otherwise it is part of a connected digit run (Sol PR41 R3).
_DATE = re.compile(
	r"(?<!\d)(?<!\d[\u2010-\u2015-])((?:19|20)\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)(?![\u2010-\u2015-]\d)"
)
_HSPACE = r"[^\S\r\n\v\f\x85\u2028\u2029]"  # any whitespace except a line break
_SEP = rf"(?:{_HSPACE}|[.()\u2010-\u2015-])"  # plus ASCII and Unicode hyphens/dashes
# a digit unit: a digit or an English digit word (whole word, any case); ``one`` inside ``someone`` is not a unit
_UNIT = re.compile(r"\d|(?<![^\W_])(?i:zero|one|two|three|four|five|six|seven|eight|nine)(?![^\W_])")
_RUN = re.compile(rf"[+(]{{0,2}}(?:{_UNIT.pattern})(?:{_SEP}*(?:{_UNIT.pattern}))*")
# the gap between two runs that joins them when it holds a line break, ``/``, ``,`` or ``_`` (see ``_mask_runs``)
_GAP = re.compile(rf"(?:{_SEP}|[\s/,_])+")
_GAP_BREAK = re.compile(r"[\s/,_]")
# a digit run that touches a date through the run separators, on its right and on its left
_TOUCH_RIGHT = re.compile(rf"{_SEP}*(\d(?:{_SEP}*\d)*)")
_TOUCH_LEFT = re.compile(rf"(\d(?:{_SEP}*\d)*){_SEP}*$")
PHONE_MIN_DIGITS = 7
_WHOLE_NUMBER_UNITS = 10  # a run this long is a complete number by itself: it is never joined to its neighbour
_PHONE = PLACEHOLDER.format(kind="phone")


def _real_date(match: re.Match[str]) -> bool:
	"""True if the ISO candidate is a real calendar date (``2026-02-29`` and ``2026-04-31`` are not)."""
	try:
		datetime.date(*(int(part) for part in match.groups()))
	except ValueError:
		return False
	return True


def _joins_short_run(text: str, date: re.Match[str], lower: int, upper: int) -> bool:
	"""True if a run of 1-6 digits touches ``date`` (through the run separators, within ``lower``..``upper``): the
	date is then the head or tail of a longer number (``1990-12-12 34 56``) and is not a delimiter. A run that is a
	7+ digit number on its own is masked by itself and leaves the date alone; a clock time (``10:30``) is no run."""
	right = _TOUCH_RIGHT.match(text, date.end(), upper)
	if right and 0 < len(re.findall(r"\d", right.group(1))) < PHONE_MIN_DIGITS:
		if not re.match(r":\d", text[right.end(1) :]):
			return True
	left = _TOUCH_LEFT.search(text, lower, date.start())
	if left and 0 < len(re.findall(r"\d", left.group(1))) < PHONE_MIN_DIGITS:
		start = left.start(1)
		if not (start >= 2 and text[start - 1] == ":" and text[start - 2].isdigit()):
			return True
	return False


def _mask_runs(segment: str) -> tuple[str, int]:
	"""Mask every run of 7+ digit units in text that holds no date. No exemptions: fail closed.

	Two runs apart by only a line break, ``/``, ``,`` or ``_`` (plus run separators) are one number when neither is
	10+ units alone and each holds at least two (``876/555/0142``, ``876 555<LF>0142``)."""
	groups: list[list[int]] = []  # [start, end, units]
	for match in _RUN.finditer(segment):
		units = len(_UNIT.findall(match.group(0)))
		if groups:
			last = groups[-1]
			gap = segment[last[1] : match.start()]
			if (
				2 <= last[2] < _WHOLE_NUMBER_UNITS
				and 2 <= units < _WHOLE_NUMBER_UNITS
				and _GAP.fullmatch(gap)
				and _GAP_BREAK.search(gap)
			):
				last[1:] = [match.end(), last[2] + units]
				continue
		groups.append([match.start(), match.end(), units])
	out: list[str] = []
	last_end = 0
	count = 0
	for start, end, units in groups:
		if units >= PHONE_MIN_DIGITS:
			out += [segment[last_end:start], _PHONE]
			last_end = end
			count += 1
	out.append(segment[last_end:])
	return "".join(out), count


def redact_contact(text: str) -> tuple[str, int]:
	"""Return ``(text with phone numbers and e-mail addresses masked, number of replacements)``.

	E-mail addresses go first (whole address). Then real standalone ISO calendar dates (unless a short digit run touches
	them) are set aside as delimiters and every run of 7+ digit units between them is masked (no upper bound)."""
	total = 0
	for kind, pattern in CONTACT_RULES:
		text, count = pattern.subn(PLACEHOLDER.format(kind=kind), text)
		total += count
	out: list[str] = []
	last = 0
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
	for date in delimiters:
		segment, count = _mask_runs(text[last : date.start()])
		out += [segment, date.group(0)]
		total += count
		last = date.end()
	segment, count = _mask_runs(text[last:])
	out.append(segment)
	return "".join(out), total + count
