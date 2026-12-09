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

LEAK-01: ``redact_contact`` is the narrow variant (phone numbers and e-mail addresses only, 7-15 digit phones,
ISO dates ``YYYY-MM-DD`` left alone) used for management proposal reasons; see its section at the end of this module.
"""

from __future__ import annotations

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
# * email - the same rule as ``redact`` (``RULES[0]``).
# * phone - a run of digits (optional leading ``(`` or ``+``; space, tab, ``.``, ``-``, ``(``, ``)`` and line breaks allowed
#   between digits) holding 7 to 15 digits (E.164 maximum). Shorter runs (ticket IDs, "4 pm", 4-6 digit numbers) are
#   left alone, and so are runs of 16+ digits (not a phone number; the full ``redact`` policy covers those).
# * ISO dates (``2026-12-01``) are LEFT ALONE: an 8-digit date-shaped run is consumed as a no-op alternative
#   before the phone rule can see it. Cheap, and "expires 2026-12-01" stays readable. Known false positives
#   accepted: 7-15 digit runs that are not phones (e.g. an IPv4 address ``192.168.100.200``) are masked.
#
# Idempotent: the placeholders contain no digits or ``@``, so masking masked text changes nothing.

CONTACT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
	("email", RULES[0][1]),  # reuse the existing e-mail rule
)
_PHONE_OR_DATE = re.compile(
	r"(?<!\d)(?:"
	r"(?P<date>\d{4}-\d{2}-\d{2})(?!\d)"  # a date-shaped run: kept as is
	r"|(?!\(\d{4}-\d{2}-\d{2}(?!\d))(?P<phone>\(?\+?\d(?:[\s().-]*\d)*)"  # any digit run; the digit count decides below
	r")"
)
PHONE_MIN_DIGITS = 7
PHONE_MAX_DIGITS = 15


def _mask_phone(match: re.Match[str]) -> str:
	if match.group("date") is not None:
		return match.group(0)
	digits = sum(ch.isdigit() for ch in match.group("phone"))
	if PHONE_MIN_DIGITS <= digits <= PHONE_MAX_DIGITS:
		return PLACEHOLDER.format(kind="phone")
	return match.group(0)


def redact_contact(text: str) -> tuple[str, int]:
	"""Return ``(text with phone numbers and e-mail addresses masked, number of replacements)``."""
	total = 0
	for kind, pattern in CONTACT_RULES:
		text, count = pattern.subn(PLACEHOLDER.format(kind=kind), text)
		total += count
	masked = 0

	def sub(match: re.Match[str]) -> str:
		nonlocal masked
		out = _mask_phone(match)
		masked += out != match.group(0)
		return out

	text = _PHONE_OR_DATE.sub(sub, text)
	return text, total + masked
