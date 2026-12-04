"""``kb.search_kb``: the read tool over native Helpdesk ``HD Article`` data (docs/12 §2).

Current approved revision only (KB-TKT, OC-14, owner decision K1): an article is returned only while
it is ``Published`` AND its stored approved-content hash equals the hash of its CURRENT title and
content, recomputed in SQL on every call (no cache, no index), so revoking approval, unpublishing,
archiving or editing the text - by any path, raw database writes included - removes it from the
results until an authorized approver approves the current text (:mod:`ai_call_center.kb_approval`).
Matching is token based (``query_terms``): ANY query token (or its ``ing``/``s``-stripped variant) as a
substring of title or content; ranking: tokens matched, tokens matched in title, ``published_on`` desc, name.
SEC-02b (S6): the AI Receptionist principal must present an active ``AI Session`` (``X-AI-Session``,
anonymous allowed); staff callers present none.
"""

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone, now_datetime, strip_html_tags

from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	ai_method,
	encode_cursor,
	integer,
	offset_cursor,
	text,
)
from ai_call_center.kb_approval import APPROVED_HASH, PUBLISHED, SQL_CONTENT_HASH
from ai_call_center.sessions import AI_REQUIRED

# Staff roles natively granted read on HD Article by Helpdesk (Administrator is always refused).
KB_STAFF_ROLES = ("Agent", "System Manager")
EXCERPT_CHARS = 280


def rfc3339(value: Any) -> str | None:
	if not value:
		return None
	moment = value if isinstance(value, datetime) else get_datetime(value)
	if moment.tzinfo is None:
		moment = moment.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return moment.isoformat(timespec="seconds")


def _escape_like(value: str) -> str:
	return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Fixed English stop words dropped from the query (tokens shorter than MIN_TOKEN_CHARS go too).
STOP_WORDS = frozenset(
	"""about and any are can did does for from had has have her him his how its may our out she that the
	their them then there these they this was were what when where which who why will with would you your
	please tell much""".split()
)
MIN_TOKEN_CHARS = 3
MAX_TOKENS = 8


def query_terms(query: str) -> list[list[str]]:
	"""Deterministic search terms: one list of variants per query token (docs/12 §2, KB search).

	Tokens are the lower-cased runs of letters/digits in ``query`` (punctuation and ``_`` split);
	stop words and tokens shorter than 3 characters are dropped, duplicates removed, at most 8 kept.
	A token's variants are the token plus, when at least 3 characters remain, the token without a
	trailing ``ing`` (else without a trailing ``s``): ``opening`` -> ``open``, ``hours`` -> ``hour``.
	No usable token -> a single term holding the whole query string (the FND-02 behaviour).
	"""
	terms: list[list[str]] = []
	seen: set[str] = set()
	for token in re.findall(r"[^\W_]+", query.lower()):
		if len(token) < MIN_TOKEN_CHARS or token in STOP_WORDS or token in seen:
			continue
		seen.add(token)
		variants = [token]
		for suffix in ("ing", "s"):
			if token.endswith(suffix) and len(token) - len(suffix) >= MIN_TOKEN_CHARS:
				variants.append(token[: -len(suffix)])
				break
		terms.append(variants)
		if len(terms) == MAX_TOKENS:
			break
	return terms or [[query]]


def search_articles(query: str, limit: int, cursor: int) -> list[Any]:
	"""Rows (``limit + 1`` at most) of current-approved published articles matching ANY term, best first.

	Order: distinct terms matched (desc), terms matched in the title (desc), ``published_on`` desc,
	``name``. The order is total, so ``LIMIT/OFFSET`` paging is stable. All values are bound
	parameters; the SQL text only contains generated ``%(pN)s`` placeholders.
	"""
	params: dict[str, Any] = {"status": PUBLISHED, "limit": limit + 1, "offset": cursor}
	any_hit: list[str] = []
	title_hit: list[str] = []
	for number, variants in enumerate(query_terms(query)):
		patterns = []
		for variant in variants:
			key = f"p{number}_{len(patterns)}"
			params[key] = f"%{_escape_like(variant)}%"
			patterns.append(key)
		in_title = " OR ".join(f"`title` LIKE %({key})s" for key in patterns)
		in_content = " OR ".join(f"`content` LIKE %({key})s" for key in patterns)
		title_hit.append(f"({in_title})")
		any_hit.append(f"({in_title} OR {in_content})")
	any_term = " OR ".join(any_hit)
	matched = " + ".join(f"IF({clause}, 1, 0)" for clause in any_hit)
	matched_in_title = " + ".join(f"IF({clause}, 1, 0)" for clause in title_hit)
	return frappe.db.sql(
		f"""
		SELECT `name`, `title`, `content`, `modified`, `published_on`
		FROM `tabHD Article`
		WHERE `status` = %(status)s
			AND `{APPROVED_HASH}` = {SQL_CONTENT_HASH}
			AND ({any_term})
		ORDER BY ({matched}) DESC, ({matched_in_title}) DESC, `published_on` DESC, `name` ASC
		LIMIT %(limit)s OFFSET %(offset)s
		""",
		params,
		as_dict=True,
	)


@ai_method(
	roles=(AI_RECEPTIONIST, *KB_STAFF_ROLES),
	methods=("GET",),
	fields={"query": text(1, 500), "limit": integer(1, 100, default=20), "cursor": offset_cursor()},
	session=AI_REQUIRED,
)
def search_kb(query: str, limit: int, cursor: int) -> dict[str, Any]:
	"""Search the current approved revision of published HD Articles by title/content tokens;
	``limit`` default 20, max 100, opaque cursor."""
	rows = search_articles(query, limit, cursor)
	items = [
		{
			"article_id": row.name,
			"title": row.title,
			"excerpt": " ".join(strip_html_tags(row.content or "").split())[:EXCERPT_CHARS],
			"modified": rfc3339(row.modified),
			"published_on": rfc3339(row.published_on),
		}
		for row in rows[:limit]
	]
	return {
		"items": items,
		"next_cursor": encode_cursor(cursor + limit) if len(rows) > limit else None,
		"as_of": rfc3339(now_datetime()),
	}
