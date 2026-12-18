"""Azure Haven knowledge base: dataset checks, approved-content digest and price parity.

Pure Python with no Frappe import, so the repository suite and the Hub preflight run the same code.

* ``articles.USD.json`` is the reviewed dataset (71 articles, every price labelled ``US$<amount>``).
* ``price_snapshot.json`` is a committed copy of the website price table (content/site-data.mjs).
  The tests read the snapshot, never the website repository.
* ``approved_kb.sha256`` holds the digest of the articles the loader loads
  (:func:`approved_digest`).
  The loader refuses to run when the dataset no longer matches it, and preflight can run
  ``python -m azure_haven_kb.kb --verify`` for the same check.

Run from ``scripts/acceptance`` (or with that directory on ``PYTHONPATH``)::

    python -m azure_haven_kb.kb --verify    # exit 0 when the digest and parity checks pass
    python -m azure_haven_kb.kb --digest    # print the digest of the currently loaded articles
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DATASET = HERE / "articles.USD.json"
PRICE_SNAPSHOT = HERE / "price_snapshot.json"
APPROVED_DIGEST_FILE = HERE / "approved_kb.sha256"

CURRENCY = "USD"
PRICE_PREFIX = "US$"
EXCERPT_CHARS = 280  # kb.search_kb EXCERPT_CHARS
ID_PATTERN = re.compile(r"AH-KB-\d{3}")
PRICE_PATTERN = re.compile(r"US\$(\d+(?:,\d{3})*)")
BARE_DOLLAR_PATTERN = re.compile(r"(?<!US)\$")
BOARDROOM_CAPACITY = 20  # owner ruling 2026-12-17 (matches the website's visible FAQ)

# Articles that are NOT loaded. Each reason is the open decision that holds it back.
HELD: dict[str, str] = {
    "AH-KB-005": (
        "placeholder number +1 (876) 000-0000 (WI-12) and mutually exclusive with AH-KB-070 (HY-08)"
    ),
    "AH-KB-067": (
        "owner decision on how the agent describes the website chat Wren (WI-14); chat untested"
    ),
    "AH-KB-068": "synthetic cancellation rule for non-stay items; owner decision D-03 pending",
    "AH-KB-070": (
        "fictional front-desk number not yet decided (D-02); "
        "the website publishes a different number"
    ),
    "AH-KB-071": (
        "synthetic safety steps; owner approval and the paired safety-routing change "
        "(D-05) pending"
    ),
}

CLINIC_WORDS = re.compile(r"clinic", re.IGNORECASE)
FORBIDDEN_CURRENCY = re.compile(r"JMD|Jamaican dollar|J\$", re.IGNORECASE)


class DatasetError(Exception):
    """The dataset breaks a rule. The message names the article and the rule, never a secret."""


def excerpt_length(body: str) -> int:
    """Length of the text kb.search_kb returns as the excerpt source.

    Tags are stripped and spaces are collapsed.
    """
    return len(" ".join(re.sub(r"<[^>]*>", "", body).split()))


def content_hash(title: str | None, content: str | None) -> str:
    """Same algorithm as ``ai_call_center.kb_approval.content_hash``: SHA-256 of the length-prefixed
    title followed by the content. Lengths count code points, as Python's ``len`` does."""
    title, content = title or "", content or ""
    return hashlib.sha256(f"{len(title)}:{title}{content}".encode()).hexdigest()


def load_dataset(path: Path = DATASET) -> dict[str, Any]:
    """Read the dataset and enforce the structural rules. Raises :class:`DatasetError`."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("currency") != CURRENCY:
        raise DatasetError(f"dataset currency must be {CURRENCY}, found {data.get('currency')!r}")
    articles = data["articles"]
    ids = [a["id"] for a in articles]
    if len(ids) != len(set(ids)):
        raise DatasetError("duplicate article ids")
    for a in articles:
        name = a["id"]
        if not ID_PATTERN.fullmatch(name):
            raise DatasetError(f"unexpected article id {name!r}")
        for field in ("title", "body", "category"):
            if not str(a.get(field, "")).strip():
                raise DatasetError(f"{name}: empty {field}")
        if excerpt_length(a["body"]) > EXCERPT_CHARS:
            raise DatasetError(f"{name}: body text exceeds the {EXCERPT_CHARS}-character excerpt")
        text = a["title"] + a["body"]
        if BARE_DOLLAR_PATTERN.search(text):
            raise DatasetError(f"{name}: a price is not labelled {PRICE_PREFIX}")
        if FORBIDDEN_CURRENCY.search(text):
            raise DatasetError(f"{name}: a non-USD currency is named")
    unknown = sorted(set(HELD) - set(ids))
    if unknown:
        raise DatasetError(f"held articles missing from the dataset: {unknown}")
    return data


def loaded_articles(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The articles the loader publishes and approves (dataset order, held articles removed)."""
    return [a for a in data["articles"] if a["id"] not in HELD]


def approved_digest(articles: list[dict[str, Any]]) -> str:
    """Digest of the approved content: one ``id<TAB>content_hash`` line per article,
    sorted by id."""
    lines = [
        f"{a['id']}\t{content_hash(a['title'], a['body'])}\n"
        for a in sorted(articles, key=lambda a: a["id"])
    ]
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def read_expected_digest(path: Path = APPROVED_DIGEST_FILE) -> str:
    return Path(path).read_text(encoding="utf-8").split()[0]


def verify_digest(data: dict[str, Any] | None = None, expected: str | None = None) -> str:
    """Return the digest when it equals the committed one, else raise :class:`DatasetError`."""
    data = load_dataset() if data is None else data
    actual = approved_digest(loaded_articles(data))
    wanted = read_expected_digest() if expected is None else expected
    if actual != wanted:
        raise DatasetError(f"approved KB digest mismatch: dataset {actual}, committed {wanted}")
    return actual


def price_amounts(text: str) -> list[int]:
    """Every ``US$<amount>`` in ``text`` as an integer (``US$1,240`` -> 1240)."""
    return [int(m.replace(",", "")) for m in PRICE_PATTERN.findall(text)]


def load_snapshot(path: Path = PRICE_SNAPSHOT) -> dict[str, Any]:
    snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
    if snapshot.get("currency") != CURRENCY:
        raise DatasetError("price snapshot currency must be USD")
    return snapshot


def normalise_name(text: str) -> str:
    """Lower-case and map the typographic variants of item names to one form, for name matching."""
    out = text.lower().replace("\u2019", "'").replace("&", " and ")
    return " ".join(out.split())


def check_price_parity(data: dict[str, Any], snapshot: dict[str, Any]) -> list[str]:
    """Problems found when the KB prices differ from the website price table (empty list = parity).

    Three rules:
      1. every ``US$`` amount in the KB is a price on the website;
      2. every website price appears in at least one KB article;
      3. a price-bearing KB article whose TITLE names an item shows that item's website price
         (names are matched after :func:`normalise_name`).
    """
    problems: list[str] = []
    site_prices = {int(item["price"]) for item in snapshot["items"]}
    kb_text = {a["id"]: a["title"] + " " + a["body"] for a in data["articles"]}
    kb_prices: set[int] = set()
    for name, text in kb_text.items():
        amounts = price_amounts(text)
        kb_prices.update(amounts)
        for amount in amounts:
            if amount not in site_prices:
                problems.append(f"{name}: US${amount:,} is not a website price")
    for price in sorted(site_prices - kb_prices):
        problems.append(f"website price US${price:,} appears in no KB article")
    for article in data["articles"]:
        text = kb_text[article["id"]]
        if not price_amounts(text):
            continue
        # Only a title that names the item is checked: a package body may mention a spa treatment.
        title = normalise_name(article["title"])
        for item in snapshot["items"]:
            if normalise_name(item["name"]) in title:
                wanted = f"{PRICE_PREFIX}{int(item['price']):,}"
                if wanted not in text:
                    problems.append(f"{article['id']}: {item['name']} should show {wanted}")
    return problems


def boardroom_capacities(text: str) -> list[int]:
    """Numbers stated as the boardroom-day headcount in ``text``.

    Example: "20 people for a boardroom".
    """
    return [int(m) for m in re.findall(r"(\d+) (?:people |guests )?for a boardroom", text)]


def check_content_rules(data: dict[str, Any]) -> list[str]:
    """Problems with the resort content itself (empty list = pass)."""
    problems: list[str] = []
    for a in data["articles"]:
        text = a["title"] + " " + a["body"]
        if CLINIC_WORDS.search(text):
            problems.append(f"{a['id']}: mentions a clinic (not an Azure Haven article)")
        for capacity in boardroom_capacities(text):
            if capacity != BOARDROOM_CAPACITY:
                problems.append(
                    f"{a['id']}: boardroom capacity {capacity}, "
                    f"owner ruling is {BOARDROOM_CAPACITY}"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args not in (["--verify"], ["--digest"]):
        print("usage: python -m azure_haven_kb.kb --verify | --digest", file=sys.stderr)
        return 2
    data = load_dataset()
    if args == ["--digest"]:
        print(approved_digest(loaded_articles(data)))
        return 0
    problems = check_content_rules(data)
    problems += check_price_parity(data, load_snapshot())
    try:
        digest = verify_digest(data)
    except DatasetError as exc:
        problems.append(str(exc))
        digest = "-"
    for line in problems:
        print(f"FAIL {line}")
    print(f"loaded {len(loaded_articles(data))} articles, digest {digest}")
    print("RESULT", "PASS" if not problems else f"{len(problems)} FAILED")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
