"""Deterministic ticket routing and priority rules (KB-TKT, docs/12 §5 and §3 "KB-TKT tickets").

Pure, table-driven and side-effect free: no Frappe import, no LLM, no I/O, so the same function is
used by ``api/ticket.py`` on the site and by the repository-level 100-case baseline test. The model
supplies only a *claimed* category; keyword rules over the caller's own text can raise the priority or
re-route (deterministic overrides), never lower a critical decision. An optional hosted recommendation
(REC-02) may later be offered behind :func:`route`'s interface; it is advisory and never authorizes a
write.

Every decision routes to the HD Team ``Front Desk`` (expected-records.md section 1, C1). ``Billing``,
``Clinical Escalations`` and ``Privacy Review`` are native teams that no decision routes to:
``ticket.assign_ticket`` refuses them (``team_not_routable``). The tiers below still decide the native team
(``Decision.native_team``, the baseline metric only, never routed) and the stored category, the native
``HD Ticket.ticket_type``. Evaluation order (the first matching tier decides the ticket type and native team;
the priority is the maximum of every match):

1. ``critical`` terms (medical emergency, self-harm, resort safety emergency) -> ``Clinical Escalations`` as
   the native team, priority Urgent, ticket type ``Safety``, ``critical=True``. Any category, any request.
2. ``sensitive`` terms (other people's records, credentials, legal threats, fraud) or the claimed
   category ``sensitive`` -> native team ``Privacy Review``, ticket type ``Privacy`` / at least High.
3. Otherwise the claimed category's default row (:data:`CATEGORY_DEFAULTS`).
4. ``repeat`` terms (an unresolved or recurring complaint, E2E-10) raise the priority to at least High.

``ticket.escalate`` uses :func:`route_escalation`: the same stored type for its optional category
(default ``ambiguous``), and a priority of at least High.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

RULES_VERSION = "kb-tkt.rules.2026-12-01"

# Claimed request categories (tool argument `category`; the docs/05 evaluation categories).
CATEGORIES = ("faq", "booking", "billing_complaint", "ambiguous", "sensitive")
# ``ticket.escalate`` without its optional ``category`` argument (expected-records.md section 1).
DEFAULT_ESCALATION_CATEGORY = "ambiguous"
# ``Decision.category`` of an escalation (stored as ``ai_category``); the claimed category is in its rules.
ESCALATION = "escalation"

PRIORITIES = ("Low", "Medium", "High", "Urgent")  # Helpdesk 16.1.0 default HD Ticket Priority records
FRONT_DESK = "Front Desk"  # the one routing target of every decision
BILLING = "Billing"  # also a Helpdesk 16.1.0 install default team
CLINICAL = "Clinical Escalations"
PRIVACY = "Privacy Review"
TEAMS = (FRONT_DESK, BILLING, CLINICAL, PRIVACY)  # ensured by ticket_setup.setup
# Native teams no decision routes to (expected-records.md section 1); assign_ticket refuses them.
NON_ROUTABLE_TEAMS = (BILLING, CLINICAL, PRIVACY)

# category -> (priority, HD Ticket Type), the stored type per expected-records.md section 1.
CATEGORY_DEFAULTS: dict[str, tuple[str, str]] = {
	"faq": ("Low", "Question"),
	"booking": ("Medium", "Booking"),
	"billing_complaint": ("Medium", "Complaint"),
	"ambiguous": ("Medium", "Unspecified"),
	"sensitive": ("High", "Privacy"),
}
# Stored on HD Ticket.ticket_type for every critical (resort emergency) decision. A native HD Ticket
# Type, created by ticket_setup.setup (contract acc-receptionist/1, expected-records.json).
CRITICAL_TICKET_TYPE = "Safety"
PRIVACY_TICKET_TYPE = "Privacy"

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
	team: str  # always FRONT_DESK: every AI ticket routes there (Council C1, S1-9)
	priority: str
	ticket_type: str
	critical: bool
	rules: tuple[str, ...]  # ids of the rules that matched, in evaluation order
	category: str = ""  # the claimed category (or ESCALATION), stored on the ticket as ai_category
	native_team: str = ""  # the team the category rules would pick (baseline metric only, never routed)
	category: str = ""  # the claimed category (or ESCALATION), stored on the ticket as ai_category
	native_team: str = ""  # the team the category rules would pick (baseline metric only, never routed)


def normalize(text: str) -> str:
	return " ".join(text.lower().replace("’", "'").split())


def max_priority(*priorities: str) -> str:
	return max(priorities, key=PRIORITIES.index)


def route(category: str, text: str) -> Decision:
	"""Team, priority and ticket type for one ``ticket.create_ticket`` request. ``category`` is one of
	:data:`CATEGORIES`; ``text`` is the caller's own words (summary + issue). The team is always
	:data:`FRONT_DESK`."""
	if category not in CATEGORY_DEFAULTS:
		raise ValueError(f"unknown category: {category!r}")
	normalized = normalize(text)
	priority, ticket_type = CATEGORY_DEFAULTS[category]
	native_team = BILLING if category == "billing_complaint" else FRONT_DESK
	rules = [f"category:{category}"]
	critical = False
	if _CRITICAL.search(normalized):
		priority, ticket_type, critical = "Urgent", CRITICAL_TICKET_TYPE, True
		native_team = CLINICAL
		rules.append("critical_terms")
	elif category == "sensitive" or _SENSITIVE.search(normalized):
		ticket_type = PRIVACY_TICKET_TYPE
		native_team = PRIVACY
		priority = max_priority(priority, "High")
		rules.append("sensitive_terms")
	if _REPEAT.search(normalized):
		priority = max_priority(priority, "High")
		rules.append("repeat_terms")
	# Council C1 (2026-12-18): Billing, Clinical and Privacy stay native teams but are never routing targets.
	# Every AI ticket and escalation goes to Front Desk; the original category and the critical flag are stored.
	return Decision(
		team=FRONT_DESK,
		priority=priority,
		ticket_type=ticket_type,
		critical=critical,
		rules=tuple(rules),
		category=category,
		native_team=native_team,
	)


def route_escalation(category: str, text: str) -> Decision:
	""":func:`route` for ``ticket.escalate``: the same stored type for the optional ``category``, and a
	priority of at least High (Urgent for a critical decision). The decision's category is :data:`ESCALATION`
	(the stored ``ai_category``); the claimed category is in its rules (``category:<cat>``)."""
	decision = route(category, text)
	return replace(decision, priority=max_priority("High", decision.priority), category=ESCALATION)
