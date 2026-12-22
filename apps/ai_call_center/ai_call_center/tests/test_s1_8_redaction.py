"""S1-8 (W9) transcript redaction, pure (no site): Luhn, exact issued-code windows, booking references, the
floor rules, idempotency, placeholder hygiene and linear time. The fixture values are synthetic.

``code_digest`` here must equal ``verification.code_hash`` for the same salt and pepper: the Frappe test
``test_s1_8_transcripts`` pins that, so these vectors are the same as the site's.
"""

from __future__ import annotations

import re
import time
from unittest import TestCase

from ai_call_center import call_redaction as cr

PEPPER = b"s1-8-test-pepper"
SALT = "s1-8-salt"
CODE = "482913"
SECRETS = ((SALT, cr.code_digest(CODE, SALT, PEPPER)),)
PLACEHOLDERS = tuple(cr.PLACEHOLDER.format(kind=kind) for kind in ("code", "booking", "card", "number", "phone", "email", "secret", "token"))


class TranscriptRedactionTests(TestCase):
	def test_luhn(self) -> None:
		self.assertTrue(cr.luhn_valid("4111111111111111"))
		self.assertTrue(cr.luhn_valid("4539148803436467"))
		self.assertFalse(cr.luhn_valid("4111111111111112"))
		self.assertFalse(cr.luhn_valid("1234567812345678"))

	def test_card_masked_only_when_luhn_valid(self) -> None:
		text, count = cr.redact_transcript("card 4111 1111 1111 1111 thanks")
		self.assertIn("[redacted:card]", text)
		self.assertNotIn("4111", text)
		self.assertGreaterEqual(count, 1)
		# A 16-digit number that fails Luhn is not labelled a card; the floor still masks it as a number.
		text, _ = cr.redact_transcript("ref 4111 1111 1111 1112 thanks")
		self.assertNotIn("[redacted:card]", text)
		self.assertNotIn("1112", text)

	def test_exact_code_windows(self) -> None:
		for spoken in ("your code is 4 8 2 9 1 3 ok", "your code is 482-913 ok", "code four eight two nine one three ok", "code 4 8 2 9 1 3"):
			with self.subTest(spoken=spoken):
				text, count = cr.redact_transcript(spoken, code_secrets=SECRETS, pepper=PEPPER)
				self.assertIn("[redacted:code]", text)
				self.assertNotIn("482", text)
				self.assertGreaterEqual(count, 1)
		# A different six-digit run is not the issued code (only the floor's number rule applies).
		text, _ = cr.redact_transcript("order 482914 ok", code_secrets=SECRETS, pepper=PEPPER)
		self.assertNotIn("[redacted:code]", text)

	def test_code_spoken_as_a_comma_list(self) -> None:
		for spoken in ("code 4, 8, 2, 9, 1, 3 ok", "code 482, 913 ok"):
			with self.subTest(spoken=spoken):
				text, count = cr.redact_transcript(spoken, code_secrets=SECRETS, pepper=PEPPER)
				self.assertEqual(text, "code [redacted:code] ok")
				self.assertGreaterEqual(count, 1)

	def test_commas_outside_an_issued_code_unchanged(self) -> None:
		for other in ("price 1,200 dollars", "order 4, 8, 2, 9, 1, 4 ok", "order 482, 914 ok"):
			with self.subTest(other=other):
				text, _ = cr.redact_transcript(other, code_secrets=SECRETS, pepper=PEPPER)
				self.assertNotIn("[redacted:code]", text)
				self.assertEqual(text, cr.redact_transcript(other)[0])

	def test_exact_booking_references(self) -> None:
		text, _ = cr.redact_transcript("booking apt-20391 confirmed", exact_refs=("APT-20391",))
		self.assertNotIn("20391", text)
		self.assertIn("[redacted:booking]", text)

	def test_booking_pattern(self) -> None:
		text, _ = cr.redact_transcript("your reference is APT-20391 and HD-TICKET-0042")
		self.assertNotIn("APT-20391", text)
		self.assertNotIn("0042", text)

	def test_contacts_and_secrets_are_masked(self) -> None:
		text, _ = cr.redact_transcript(
			"call +1 876 555 0142 or eight seven six five five five zero one four two or guest@mail-leak.test; password is hunter2"
		)
		for raw in ("555 0142", "guest@mail-leak.test", "hunter2", "eight seven six"):
			self.assertNotIn(raw, text)

	def test_redact_transcript_idempotent(self) -> None:
		sample = (
			"my card 4111 1111 1111 1111, phone +1 876 555 0142, code 4 8 2 9 1 3, booking APT-20391, "
			"mail guest@mail-leak.test, password is hunter2, <b>one two three four five</b>"
		)
		first, _ = cr.redact_transcript(sample, code_secrets=SECRETS, exact_refs=("APT-20391",), pepper=PEPPER)
		second, count = cr.redact_transcript(first, code_secrets=SECRETS, exact_refs=("APT-20391",), pepper=PEPPER)
		self.assertEqual(second, first)
		self.assertEqual(count, 0)

	def test_placeholders_carry_no_digit_no_at_no_digit_word(self) -> None:
		digit_words = re.compile(r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine)\b", re.IGNORECASE)
		for placeholder in PLACEHOLDERS:
			with self.subTest(placeholder=placeholder):
				self.assertIsNone(re.search(r"\d|@", placeholder))
				self.assertIsNone(digit_words.search(placeholder))

	def test_four_digit_words_are_a_number(self) -> None:
		text, _ = cr.redact_transcript("the number is seven seven one two")
		self.assertNotIn("seven seven", text)
		self.assertIn("[redacted:number]", text)

	def test_linear_time_100k(self) -> None:
		chunk = "hello there, I need 2 rooms on the 3rd; card 4111 1111 1111 1111 and one two three. "
		sample = (chunk * (100_000 // len(chunk) + 1))[:100_000]
		started = time.monotonic()
		text, count = cr.redact_transcript(sample, code_secrets=SECRETS, exact_refs=("APT-20391",), pepper=PEPPER)
		elapsed = time.monotonic() - started
		self.assertGreater(count, 0)
		self.assertNotIn("4111", text)
		self.assertLess(elapsed, 30.0)
