"""The seed split (owner decision 2026-12-08), checked on the committed seed file, no Frappe site.

``clinic.manager@example.test`` keeps ``Sales User`` only. ``mis.mgr@example.test`` (new, synthetic)
holds ``AI Operations Manager`` only, so MIS/Nod read checks can run on a principal that holds only
the AI role. Permission logic and role definitions are not part of this check.
"""

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
USER_SEED = REPO / "apps" / "ai_call_center" / "ai_call_center" / "seed" / "02_user.json"
AI_ROLE = "AI Operations Manager"


def _seed_roles() -> dict[str, list[str]]:
    records = json.loads(USER_SEED.read_text(encoding="utf-8"))
    return {
        str(record["email"]): sorted(str(row["role"]) for row in record["roles"])
        for record in records
        if record.get("doctype") == "User"
    }


def test_clinic_manager_keeps_sales_user_only() -> None:
    roles = _seed_roles()["clinic.manager@example.test"]
    assert roles == ["Sales User"]
    assert AI_ROLE not in roles


def test_mis_mgr_holds_ai_operations_manager_only() -> None:
    assert _seed_roles()["mis.mgr@example.test"] == [AI_ROLE]


def test_mis_mgr_is_an_enabled_system_user_without_welcome_mail() -> None:
    records = json.loads(USER_SEED.read_text(encoding="utf-8"))
    record = next(r for r in records if r.get("email") == "mis.mgr@example.test")
    assert record["enabled"] == 1
    assert record["user_type"] == "System User"
    assert record["send_welcome_email"] == 0
    assert "api_key" not in record
    assert "password" not in record
    assert "new_password" not in record
    assert "api_secret" not in record
