"""``kb.search_kb`` token matching and ranking (docs/12 §2): pure term rules plus DB-backed ranking."""

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import kb_approval
from ai_call_center.api import kb

HOURS = "Demo Clinic: Hours and Location"
POLICY = "Demo Clinic: Appointment Policy"
DRAFT = "Demo Clinic: Draft Seasonal Notice"


def names(query: str, limit: int = 20, cursor: int = 0) -> list[str]:
	return [row.name for row in kb.search_articles(query, limit, cursor)]


class QueryTermsTest(FrappeTestCase):
	def test_tokens_stop_words_short_tokens_and_variants(self) -> None:
		self.assertEqual(
			kb.query_terms("What are your OPENING hours?"), [["opening", "open"], ["hours", "hour"]]
		)
		self.assertEqual(kb.query_terms("when are you open"), [["open"]])
		self.assertEqual(kb.query_terms("hours, hours; HOURS"), [["hours", "hour"]])  # deduplicated
		self.assertEqual(kb.query_terms("ring bus"), [["ring"], ["bus"]])  # remainder < 3: no variant
		self.assertEqual(kb.query_terms("a_b-c opening"), [["opening", "open"]])  # "_" splits, short dropped

	def test_token_cap_and_fallback_to_whole_string(self) -> None:
		self.assertEqual(len(kb.query_terms(" ".join(f"word{n}x" for n in range(20)))), kb.MAX_TOKENS)
		self.assertEqual(kb.query_terms("what are you"), [["what are you"]])  # stop words only
		self.assertEqual(kb.query_terms("?! %_"), [["?! %_"]])  # punctuation only
		self.assertEqual(kb.query_terms("is"), [["is"]])  # too short


class TokenSearchTest(FrappeTestCase):
	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)

	def article(self, title: str, content: str, status: str = "Published", approved: bool = True) -> str:
		"""An article in the test transaction; ``approved`` stores the hash of its current text."""
		doc = frappe.get_doc(
			{"doctype": "HD Article", "title": title, "content": f"<p>{content}</p>", "status": status}
		).insert(ignore_permissions=True)
		if approved:
			frappe.db.set_value(
				"HD Article",
				doc.name,
				kb_approval.APPROVED_HASH,
				kb_approval.content_hash(doc.title, doc.content),
			)
		return str(doc.name)

	def test_natural_questions_find_the_hours_article_first(self) -> None:
		for query in ("opening hours", "What are your opening hours?", "when are you open", "OPEN"):
			self.assertEqual(names(query)[0], HOURS, query)

	def test_appointment_policy_still_first(self) -> None:
		self.assertEqual(names("appointment policy")[0], POLICY)

	def test_hours_returns_both_in_deterministic_order(self) -> None:
		# Hours has the term in its title, Policy only in its text ("24 hours"); the draft is excluded.
		self.assertEqual(names("hours"), [HOURS, POLICY])
		self.assertEqual(names("hours"), names("hours"))

	def test_ranking_counts_tokens_then_title_hits(self) -> None:
		a, b, _c = (frappe.generate_hash(length=8) for _ in range(3))
		x, y = "qzx" + "".join(filter(str.isalpha, a)), "qzy" + "".join(filter(str.isalpha, b))
		both = self.article("Plain", f"{x} and {y}")
		title_only = self.article(f"{x} title", "nothing here")
		body_only = self.article("Other", f"{x} in the body")
		self.assertEqual(names(f"{x} {y}"), [both, title_only, body_only])
		single = names(x)
		self.assertEqual(single[0], title_only)  # title hit outranks the other one-token matches
		self.assertEqual(sorted(single[1:]), sorted([both, body_only]))

	def test_stop_word_and_punctuation_only_queries_use_whole_string(self) -> None:
		self.assertIn(HOURS, names("is"))  # whole-string substring "is" ("Demo Clinic is open ...")
		self.assertEqual(names("?!?"), [])
		self.assertEqual(names("what are you"), [])

	def test_wildcards_stay_escaped(self) -> None:
		self.assertEqual(names("%"), [])
		self.assertEqual(names("_"), [])
		self.assertEqual(names("%%%% hours"), [HOURS, POLICY])  # "%" is punctuation, "hours" is the token
		marker = "wild" + "".join(filter(str.isalpha, frappe.generate_hash(length=10)))
		literal = self.article("Percent", f"{marker}%x")
		self.assertEqual(names(f"{marker}%x"), [literal])

	def test_drafts_never_returned(self) -> None:
		self.assertNotIn(DRAFT, names("seasonal"))
		self.assertNotIn(DRAFT, names("draft seasonal notice hours"))
		marker = "drft" + "".join(filter(str.isalpha, frappe.generate_hash(length=10)))
		self.article(marker, marker, status="Draft")
		self.assertEqual(names(marker), [])

	def test_paging_follows_the_ranking_without_gaps_or_repeats(self) -> None:
		marker = "page" + "".join(filter(str.isalpha, frappe.generate_hash(length=10)))
		created = [self.article(f"{marker} {n}", marker) for n in range(3)]
		everything = names(marker)
		self.assertEqual(sorted(everything), sorted(created))
		paged = []
		for cursor in range(3):
			rows = names(marker, 2, cursor)  # limit + 1 lookahead contract: limit 2 -> up to 3 rows
			paged.append(rows[0])
		self.assertEqual(paged, everything)

	def test_unapproved_and_stale_approval_never_returned(self) -> None:
		marker = "stal" + "".join(filter(str.isalpha, frappe.generate_hash(length=10)))
		fresh = self.article(f"{marker} fresh", marker)
		unapproved = self.article(f"{marker} unapproved", marker, approved=False)
		stale = self.article(f"{marker} stale", marker)
		self.assertEqual(sorted(names(marker)), sorted([fresh, stale]))
		# Text changed after approval (raw write, no controller): the stored hash no longer matches.
		frappe.db.set_value("HD Article", stale, "content", f"<p>{marker} edited after approval</p>")
		self.assertEqual(names(marker), [fresh])
		frappe.db.set_value("HD Article", fresh, "title", f"{marker} retitled")
		self.assertEqual(names(marker), [])
		self.assertNotIn(unapproved, names(marker))
