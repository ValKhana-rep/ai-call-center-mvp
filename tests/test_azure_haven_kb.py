"""Azure Haven knowledge base: USD dataset, price parity, approved digest and the offline
loader plan.

Offline. The tests read only the committed dataset and the committed price snapshot
(never the website repository), and run the loader against an in-memory backend: no Frappe,
no network, no credentials.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from azure_haven_kb import kb, load_kb


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    return kb.load_dataset()


@pytest.fixture(scope="module")
def snapshot() -> dict[str, Any]:
    return kb.load_snapshot()


def _mutated(
    data: dict[str, Any], article_id: str, field: str, old: str, new: str
) -> dict[str, Any]:
    changed = copy.deepcopy(data)
    for article in changed["articles"]:
        if article["id"] == article_id:
            assert old in article[field], f"{article_id}.{field} lacks {old!r}"
            article[field] = article[field].replace(old, new)
    return changed


# --- dataset --------------------------------------------------------------------------------------


def test_dataset_is_usd_with_71_articles(data: dict[str, Any]) -> None:
    assert data["currency"] == "USD"
    assert len(data["articles"]) == 71


def test_ids_are_sequential(data: dict[str, Any]) -> None:
    assert [a["id"] for a in data["articles"]] == [f"AH-KB-{i:03d}" for i in range(1, 72)]


def test_no_price_without_the_us_label(data: dict[str, Any]) -> None:
    bad = [
        a["id"] for a in data["articles"] if kb.BARE_DOLLAR_PATTERN.search(a["title"] + a["body"])
    ]
    assert bad == []


def test_no_non_usd_currency_wording(data: dict[str, Any]) -> None:
    bad = [
        a["id"] for a in data["articles"] if kb.FORBIDDEN_CURRENCY.search(a["title"] + a["body"])
    ]
    assert bad == []


def test_price_label_count_matches_the_build_record(data: dict[str, Any]) -> None:
    labels = sum(len(re.findall(r"US\$\d", a["title"] + a["body"])) for a in data["articles"])
    assert labels == data["prices_relabelled"] == 46


def test_dataset_refuses_a_jmd_article(tmp_path: Path, data: dict[str, Any]) -> None:
    bad = _mutated(data, "AH-KB-001", "body", "<p>", "<p>JMD 420 ")
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(kb.DatasetError, match="non-USD"):
        kb.load_dataset(path)


def test_dataset_refuses_an_unlabelled_price(tmp_path: Path, data: dict[str, Any]) -> None:
    bad = _mutated(data, "AH-KB-026", "body", "US$90", "$90")
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(kb.DatasetError, match="not labelled"):
        kb.load_dataset(path)


def test_no_hostnames_or_urls_are_committed(data: dict[str, Any]) -> None:
    text = Path(kb.DATASET).read_text(encoding="utf-8")
    assert "http" not in text
    assert all(a["source_urls"] == [] for a in data["articles"])


# --- price parity ---------------------------------------------------------------------------------


def test_snapshot_is_the_usd_price_table(snapshot: dict[str, Any]) -> None:
    assert snapshot["currency"] == "USD"
    assert snapshot["currencySymbol"] == "US$"
    assert len(snapshot["items"]) == 20


def test_kb_prices_equal_the_website_price_table(
    data: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    assert kb.check_price_parity(data, snapshot) == []


def test_parity_check_catches_a_changed_kb_price(
    data: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    changed = _mutated(data, "AH-KB-015", "body", "US$1,240", "US$1,250")
    problems = kb.check_price_parity(changed, snapshot)
    assert any("AH-KB-015" in p for p in problems)
    assert any("US$1,250 is not a website price" in p for p in problems)


def test_parity_check_catches_a_missing_website_price(
    data: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    # Remove every article that shows US$340; the website price must then be reported as missing.
    changed = copy.deepcopy(data)
    for article in changed["articles"]:
        article["title"] = article["title"].replace("US$340", "a fee")
        article["body"] = article["body"].replace("US$340", "a fee")
    problems = kb.check_price_parity(changed, snapshot)
    assert any("US$340 appears in no KB article" in p for p in problems)


def test_kb_amounts_are_exact_numbers() -> None:
    assert kb.price_amounts("from US$1,240 or US$45.") == [1240, 45]


# --- content rules --------------------------------------------------------------------------------


def test_no_clinic_article_is_in_the_dataset(data: dict[str, Any]) -> None:
    bad = [a["id"] for a in data["articles"] if kb.CLINIC_WORDS.search(a["title"] + a["body"])]
    assert bad == []


def test_boardroom_capacity_is_twenty(data: dict[str, Any]) -> None:
    stated = [
        c for a in data["articles"] for c in kb.boardroom_capacities(a["title"] + " " + a["body"])
    ]
    assert stated
    assert set(stated) == {kb.BOARDROOM_CAPACITY} == {20}


def test_content_rules_pass(data: dict[str, Any]) -> None:
    assert kb.check_content_rules(data) == []


def test_held_articles_are_not_loaded(data: dict[str, Any]) -> None:
    loaded = {a["id"] for a in kb.loaded_articles(data)}
    assert not (loaded & set(kb.HELD))
    assert len(loaded) == 68
    assert "AH-KB-069" in loaded  # the currency article: decided by the owner ruling (USD)


def test_owner_approved_emergency_and_phone_articles_are_loaded(data: dict[str, Any]) -> None:
    loaded = {a["id"]: a for a in kb.loaded_articles(data)}
    assert {"AH-KB-070", "AH-KB-071"} <= set(loaded)
    assert set(kb.HELD) == {"AH-KB-005", "AH-KB-067", "AH-KB-068"}
    by_id = {a["id"]: a for a in data["articles"]}
    for article_id in ("AH-KB-070", "AH-KB-071"):
        resolution = by_id[article_id]["publish_hold_resolution"]
        assert "Approved by owner 2026-12-18" in resolution
        assert "owner ruling 2026-12-18 (emergency number)" in resolution
        assert ":" not in article_id
        assert ":" not in loaded[article_id]["title"]
    assert "+1 (876) 555-0100" in loaded["AH-KB-070"]["body"]


def _token_hits(data: dict[str, Any], query: str) -> list[str]:
    """Offline mirror of the search_kb token rule: any query token as a substring of title or
    content, best first by the number of distinct tokens matched. The Frappe search itself runs
    in CI only."""
    tokens = re.findall(r"[^\W_]+", query.lower())
    scored = []
    for article in kb.loaded_articles(data):
        text = (article["title"] + " " + article["body"]).lower()
        matched = sum(1 for token in set(tokens) if token in text)
        if matched:
            scored.append((-matched, article["id"]))
    return [article_id for _, article_id in sorted(scored)]


def test_emergency_query_returns_the_front_desk_number(data: dict[str, Any]) -> None:
    hits = _token_hits(data, "emergency phone number")
    assert "AH-KB-070" in hits  # carries the front desk number
    assert "AH-KB-071" in hits  # emergency steps


def test_every_publish_hold_is_held_or_resolved(data: dict[str, Any]) -> None:
    for article in data["articles"]:
        if article.get("publish_hold"):
            assert article["id"] in kb.HELD or article.get("publish_hold_resolution"), article["id"]


def test_held_articles_exist_in_the_dataset(data: dict[str, Any]) -> None:
    assert set(kb.HELD) <= {a["id"] for a in data["articles"]}


# --- approved digest ------------------------------------------------------------------------------


def test_content_hash_matches_the_app_algorithm() -> None:
    # kb_approval.content_hash: SHA-256 of "<len(title)>:<title><content>"
    assert kb.content_hash("ab", "c") == hashlib.sha256(b"2:abc").hexdigest()
    assert kb.content_hash("\u00e9", "") == hashlib.sha256("1:\u00e9".encode()).hexdigest()


def test_committed_digest_matches_the_dataset(data: dict[str, Any]) -> None:
    assert kb.verify_digest(data) == kb.read_expected_digest()


def test_digest_changes_when_approved_text_changes(data: dict[str, Any]) -> None:
    changed = _mutated(data, "AH-KB-001", "body", "boutique", "boutiques")
    assert kb.approved_digest(kb.loaded_articles(changed)) != kb.read_expected_digest()


def test_digest_ignores_held_articles(data: dict[str, Any]) -> None:
    changed = _mutated(data, "AH-KB-068", "body", "Spa treatments", "Spa treatment")
    assert kb.approved_digest(kb.loaded_articles(changed)) == kb.read_expected_digest()


def test_verify_digest_refuses_a_mismatch(data: dict[str, Any]) -> None:
    with pytest.raises(kb.DatasetError, match="digest mismatch"):
        kb.verify_digest(data, expected="0" * 64)


# --- loader plan (in-memory backend) --------------------------------------------------------------


def _no_journal(report: dict[str, Any]) -> None:
    """A checkpoint that writes nothing: a live in-memory load needs a journal to run."""


def test_offline_dry_run_plans_68_approvals_and_writes_nothing(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=True)
    assert not report.get("failed"), report["errors"]
    assert backend.writes == 0
    assert len(report["approved"]) == 68
    assert {u["name"] for u in report["unpublished"]} == {
        "Clinic: Hours and Location",
        "Clinic: Appointment Policy",
    }


def test_offline_apply_publishes_only_azure_haven(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
    assert not report.get("failed"), report["errors"]
    visible = backend.ai_visible()
    assert len(visible) == 68
    assert all(name.startswith("AH-KB-") for name in visible)
    clinic_published = [
        n
        for n, r in backend.articles.items()
        if n.startswith("Clinic") and r["status"] == "Published"
    ]
    assert clinic_published == []
    assert report["verification"]["ai_visible_not_azure_haven"] == []
    assert report["verification"]["azure_haven_selected_but_not_visible"] == []


def test_offline_second_apply_changes_nothing(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend()
    load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
    again = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
    assert not again.get("failed"), again["errors"]
    assert again["articles"]["created"] == []
    assert again["approved"] == []
    assert len(again["approval_already_current"]) == 68


def test_loader_refuses_a_dataset_that_does_not_match_the_digest(
    tmp_path: Path, data: dict[str, Any]
) -> None:
    changed = _mutated(data, "AH-KB-001", "body", "boutique", "boutiques")
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(load_kb.LoaderError, match="digest mismatch"):
        load_kb.run(offline=True, data=str(path))


def test_loader_cli_offline_dry_run_accepts_colons_in_titles() -> None:
    assert load_kb.main(["--offline", "--dry-run"]) == 0


def test_loader_cli_needs_a_site_unless_offline() -> None:
    assert load_kb.main([]) == 2


def test_kb_cli_verify_passes() -> None:
    assert kb.main(["--verify"]) == 0


# --- names: no colon (helpdesk search splits ids on it); titles may contain one ----------------


def test_loader_accepts_a_colon_in_a_title(data: dict[str, Any]) -> None:
    changed = copy.deepcopy(data)
    changed["articles"][0]["title"] = "Boutique: coastal retreat"
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, changed, dry_run=False, checkpoint=_no_journal)
    assert not report.get("failed"), report["errors"]
    assert backend.articles["AH-KB-001"]["title"] == "Boutique: coastal retreat"


def test_loader_accepts_the_committed_titles_with_colons(data: dict[str, Any]) -> None:
    assert sum(":" in a["title"] for a in data["articles"]) == 55
    assert all(":" not in a["id"] for a in data["articles"])
    report = load_kb.run_load(load_kb.MemoryBackend(), data, dry_run=True)
    assert not report.get("failed"), report["errors"]
    assert len(report["approved"]) == 68


def test_loader_refuses_a_colon_in_an_article_name(data: dict[str, Any]) -> None:
    bad = copy.deepcopy(data)
    bad["articles"][0]["id"] = "AH-KB-001:draft"
    backend = load_kb.MemoryBackend()
    with pytest.raises(load_kb.LoaderError, match="AH-KB-001:draft"):
        load_kb.run_load(backend, bad, dry_run=False, checkpoint=_no_journal)
    assert backend.writes == 0
    assert "AH-KB-001:draft" not in backend.articles


def test_colon_refusal_names_the_ids_and_not_the_titles(data: dict[str, Any]) -> None:
    bad = copy.deepcopy(data)
    bad["articles"][0]["id"] = "AH-KB-001:draft"
    bad["articles"][0]["title"] = "Boutique: coastal retreat"
    with pytest.raises(load_kb.LoaderError) as info:
        load_kb.check_names(bad)
    message = str(info.value)
    assert "AH-KB-001:draft" in message
    assert "Boutique" not in message


def test_colon_free_names_pass_the_name_check(data: dict[str, Any]) -> None:
    load_kb.check_names(data)
