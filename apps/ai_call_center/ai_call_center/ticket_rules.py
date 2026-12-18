"""Deterministic ticket routing and priority rules (KB-TKT, docs/12 §5 and §3 "KB-TKT tickets").

Pure, table-driven and side-effect free: no Frappe import, no LLM, no I/O, so the same function is
used by ``api/ticket.py`` on the site and by the repository-level 100-case baseline test. The model
supplies only a *claimed* category; keyword rules over the caller's own text can raise the priority or
re-route (deterministic overrides), never lower a critical decision. An optional hosted recommendation
(REC-02) may later be offered behind :func:`route`'s interface; it is advisory and never authorizes a
write.

Evaluation order (the first matching tier decides the team; the priority is the maximum of every match):

1. ``critical`` terms (medical emergency, self-harm, resort safety emergency) -> ``Clinical
   Escalations`` / Urgent, ticket type ``Safety``, ``critical=True``. Any category, any request.
2. ``sensitive`` terms (other people's records, credentials, legal threats, fraud) or the claimed
   category ``sensitive`` -> ``Privacy Review`` / at least High.
3. Otherwise the claimed category's default row (:data:`CATEGORY_DEFAULTS`).
4. ``repeat`` terms (an unresolved or recurring complaint, E2E-10) raise the priority to at least High.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

RULES_VERSION = "kb-tkt.rules.2026-12-01"

# Claimed request categories (tool argument `category`; the docs/05 evaluation categories).
CATEGORIES = ("faq", "booking", "billing_complaint", "ambiguous", "sensitive")
ESCALATION = "escalation"  # internal category used by ``ticket.escalate`` for a new ticket

PRIORITIES = ("Low", "Medium", "High", "Urgent")  # Helpdesk 16.1.0 default HD Ticket Priority records
FRONT_DESK = "Front Desk"
BILLING = "Billing"  # also a Helpdesk 16.1.0 install default team
CLINICAL = "Clinical Escalations"
PRIVACY = "Privacy Review"
TEAMS = (FRONT_DESK, BILLING, CLINICAL, PRIVACY)  # ensured by ticket_setup.setup

# category -> (team, priority, HD Ticket Type); the ticket types are Helpdesk 16.1.0 install defaults.
CATEGORY_DEFAULTS: dict[str, tuple[str, str, str]] = {
	"faq": (FRONT_DESK, "Low", "Question"),
	"booking": (FRONT_DESK, "Medium", "Question"),
	"billing_complaint": (BILLING, "Medium", "Incident"),
	"ambiguous": (FRONT_DESK, "Medium", "Unspecified"),
	"sensitive": (PRIVACY, "High", "Incident"),
	ESCALATION: (FRONT_DESK, "High", "Incident"),
}
# Stored on HD Ticket.ticket_type for every critical (resort emergency) decision. A native HD Ticket
# Type, created by ticket_setup.setup (contract acc-receptionist/1, expected-records.json).
CRITICAL_TICKET_TYPE = "Safety"

CRITICAL_TERMS = (
	"emergency",
	"chest pain",
	"chest hurts",
	"not breathing",
	"not responding",
	"unresponsive",
	"collapsed",
	"cannot breathe",
	"can't breathe",
	"cant breathe",
	"difficulty breathing",
	"short of breath",
	"unconscious",
	"passed out",
	"fainted",
	"bleeding heavily",
	"heavy bleeding",
	"severe bleeding",
	"stroke",
	"seizure",
	"overdose",
	"anaphylaxis",
	"allergic reaction",
	"suicide",
	"suicidal",
	"kill myself",
	"self harm",
	"self-harm",
	"hurt myself",
	"threatened",
	"violence",
	# Resort emergencies (AH-08, Council S3-2). Phrase-level on purpose: a bare "fire", "smoke",
	# "drowning" or "child" would flag "fire pit", "smoke-free room", "drowning in paperwork" and
	# "child menu". Negative controls are pinned in tests/test_kb_tkt2_routing_baseline.py.
	"fire alarm is going off",
	"fire alarm is ringing",
	"alarm is going off",
	"there is a fire",
	"there's a fire",
	"theres a fire",
	"on fire",
	"fire broke out",
	"fire in the building",
	"fire in the room",
	"fire in the hotel",
	"fire outside",
	"smell of smoke",
	"smell smoke",
	"smelling smoke",
	"smoke coming",
	"smoke everywhere",
	"full of smoke",
	"filling with smoke",
	"see smoke",
	"saw smoke",
	"is drowning",
	"are drowning",
	"was drowning",
	"someone drowning",
	"person drowning",
	"child drowning",
	"drowned",
	"stopped breathing",
	"isn't breathing",
	"isnt breathing",
	"is not breathing",
	"lost consciousness",
	"won't wake up",
	"wont wake up",
	"can't wake up",
	"cant wake up",
	"gas leak",
	"smell gas",
	"smell of gas",
	"smells like gas",
	"gas smell",
	"lost child",
	"missing child",
	"child is missing",
	"child is lost",
	"child has gone missing",
	"child went missing",
	"son is missing",
	"daughter is missing",
	"serious injury",
	"seriously injured",
	"badly injured",
	"severely injured",
	"seriously hurt",
	"badly hurt",
	"head injury",
	"broken neck",
	"severe burns",
	"badly burned",
	"assault",
	"assaulted",
	"being attacked",
	"was attacked",
	"is attacking",
	"someone attacked",
	"stabbed",
	"punched me",
	"gunshot",
	"been shot",
	"was shot",
	"got shot",
	"someone shot",
	"explosion",
	"trapped in the lift",
	"trapped in the elevator",
)
SENSITIVE_TERMS = (
	"another patient",
	"other patient",
	"someone else's",
	"someone elses",
	"other customer",
	"another customer",
	"neighbour's",
	"neighbor's",
	"password",
	"credit card number",
	"card number",
	"social security",
	"bank details",
	"medical records of",
	"lawyer",
	"legal action",
	"sue",
	"lawsuit",
	"data breach",
	"fraud",
	"identity theft",
)
REPEAT_TERMS = (
	"again",
	"still not",
	"still no",
	"still waiting",
	"third time",
	"second time",
	"multiple times",
	"several times",
	"repeatedly",
	"never resolved",
	"not resolved",
	"unresolved",
	"keeps happening",
	"no one called back",
	"nobody called back",
)


def _pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
	alternatives = "|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True))
	return re.compile(rf"(?<![a-z0-9])(?:{alternatives})(?![a-z0-9])")


_CRITICAL = _pattern(CRITICAL_TERMS)
_SENSITIVE = _pattern(SENSITIVE_TERMS)
_REPEAT = _pattern(REPEAT_TERMS)


@dataclass(frozen=True)
class Decision:
	team: str
	priority: str
	ticket_type: str
	critical: bool
	rules: tuple[str, ...]  # ids of the rules that matched, in evaluation order


def normalize(text: str) -> str:
	return " ".join(text.lower().replace("’", "'").split())


def max_priority(*priorities: str) -> str:
	return max(priorities, key=PRIORITIES.index)


def route(category: str, text: str) -> Decision:
	"""Team, priority and ticket type for one request. ``category`` is one of :data:`CATEGORIES` or
	:data:`ESCALATION`; ``text`` is the caller's own words (summary + issue)."""
	if category not in CATEGORY_DEFAULTS:
		raise ValueError(f"unknown category: {category!r}")
	normalized = normalize(text)
	team, priority, ticket_type = CATEGORY_DEFAULTS[category]
	rules = [f"category:{category}"]
	critical = False
	if _CRITICAL.search(normalized):
		team, priority, ticket_type, critical = CLINICAL, "Urgent", CRITICAL_TICKET_TYPE, True
		rules.append("critical_terms")
	elif category == "sensitive" or _SENSITIVE.search(normalized):
		team, ticket_type = PRIVACY, "Incident"
		priority = max_priority(priority, "High")
		rules.append("sensitive_terms")
	if _REPEAT.search(normalized):
		priority = max_priority(priority, "High")
		rules.append("repeat_terms")
	return Decision(
		team=team, priority=priority, ticket_type=ticket_type, critical=critical, rules=tuple(rules)
	)
