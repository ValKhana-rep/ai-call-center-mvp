"""E2E-08 against a fake site: the whole chain, the replay, and each way it can fail."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from acc_client import AcceptanceClient
from acc_config import Settings, load_settings
from acc_e2e08 import build_records, plan_lines, run_booking_replay
from acc_e2e08 import main as e2e08_main
from acc_flow import event_scope, slot_start
from tests.acceptance_fake_site import ENV, FakeSite, apply_env, container_id, make_docker

ROLES = ("trusted_runtime", "receptionist", "readback")
CONTACT = "jordan.lee@example.test"
DATE = "2026-12-14"


def _settings() -> Settings:
    return load_settings(ENV, roles=ROLES)


def _run(site: FakeSite, *, slot_index: int = 0):  # type: ignore[no-untyped-def]
    client = AcceptanceClient("https://hub.example.test", transport=site)
    return run_booking_replay(
        client,
        _settings(),
        contact_ref=CONTACT,
        local_date=DATE,
        slot_index=slot_index,
        run_id="r1",
    )


def test_happy_path_books_replays_and_proves_nothing_changed() -> None:
    site = FakeSite()
    outcome = _run(site)
    assert outcome.passed, [c for c in outcome.checks if not c.passed]
    assert outcome.completed
    assert outcome.operation_id.startswith("op-")
    assert outcome.appointment == "APMT-<redacted>-0004" or outcome.appointment.startswith(
        "APMT-<redacted>-"
    )
    assert len(site.appointments) == 1 and len(site.events) == 1
    # the whole chain ran through the real contract names, in order, replay last
    assert site.calls.count("booking.book") == 2
    assert site.calls[:4] == [
        "session.start_session",
        "verification.verify_customer",
        "verification.read_verification_token",
        "verification.complete_verification",
    ]


def test_every_keyed_call_carried_an_idempotency_key() -> None:
    """The fake refuses keyed methods without the header; none was refused on the happy path."""
    site = FakeSite()
    assert _run(site).passed
    assert site.keyed_without_key == []
    keyed = {
        "session.start_session",
        "verification.complete_verification",
        "booking.propose_booking",
        "booking.book",
    }
    assert keyed <= set(site.calls)


def test_fake_site_would_have_refused_a_missing_key() -> None:
    """Control: the same request without the header is refused by the fake, so the happy path
    above really proves the scripts send it."""
    import urllib.request

    request = urllib.request.Request(
        "https://hub.example.test/api/method/ai_call_center.api.session.start_session",
        data=b"{}",
        method="POST",
    )
    request.add_header("Authorization", "token tr-key-value:tr-secret-value")
    status, body = FakeSite()(request, 5.0)
    assert status == 400 and "invalid_request" in body


def test_replay_uses_the_same_key_and_body_as_the_original() -> None:
    site = FakeSite()
    seen: list[tuple[str, str | None, bytes | None]] = []
    inner = site.__call__

    def spy(request, timeout):  # type: ignore[no-untyped-def]
        if request.full_url.endswith("booking.book"):
            seen.append(("book", request.get_header("Idempotency-key"), request.data))
        return inner(request, timeout)

    client = AcceptanceClient("https://hub.example.test", transport=spy)
    run_booking_replay(
        client, _settings(), contact_ref=CONTACT, local_date=DATE, slot_index=0, run_id="r1"
    )
    assert len(seen) == 2 and seen[0] == seen[1] and seen[0][1]


def test_event_filter_matches_the_slot_start_main_uses() -> None:
    assert slot_start("slot-20261214-0900") == "2026-12-14 09:00:00"
    assert slot_start("nonsense") is None
    assert slot_start("slot-20261214-0900-bamboo-deep-tissue") == "2026-12-14 09:00:00"
    scope = event_scope("slot-20261214-1000")
    assert scope["starts_on"] == "2026-12-14 10:00:00"
    assert scope["subject"] == ["like", "Appointment with %"]


def test_a_second_event_with_another_name_on_replay_is_caught() -> None:
    site = FakeSite(replay_creates_event=True)
    outcome = _run(site)
    assert not outcome.passed
    assert any("replay changes no count" in name for name in outcome.failed())


def test_an_edit_to_an_existing_record_by_the_replay_is_caught() -> None:
    site = FakeSite(replay_edits_appointment=True)
    outcome = _run(site)
    assert not outcome.passed
    assert any("replay edits neither" in name for name in outcome.failed())
    # counts alone were unchanged: only the modified-timestamp snapshot caught it
    assert not any("replay changes no count" in name for name in outcome.failed())


def test_an_extra_non_open_appointment_for_the_contact_and_slot_is_caught() -> None:
    """An extra Closed Appointment has another operation and is not Open, so the operation count
    and the open-capacity count both miss it; the scoped any-status count catches it."""
    site = FakeSite(replay_creates_closed_appointment=True)
    outcome = _run(site)
    assert not outcome.passed
    failed = " ".join(outcome.failed())
    assert "replay changes no count" in failed
    detail = next(c.detail for c in outcome.checks if "replay changes no count" in c.name)
    assert "any status" in detail


def test_the_scoped_count_covers_every_status_for_the_contact_and_slot() -> None:
    from acc_flow import contact_slot_scope

    scope = contact_slot_scope("slot-20261214-0900", CONTACT)
    assert "status" not in scope
    assert scope["customer_email"] == CONTACT
    assert scope["scheduled_time"] == "2026-12-14 09:00:00"
    assert scope["ai_resource"] == "agent-pool"


def test_the_persisted_appointment_must_link_to_the_returned_event() -> None:
    outcome = _run(FakeSite(appointment_links_wrong_event=True))
    assert not outcome.passed
    name = "persisted Appointment links to the returned Event and to the booking operation"
    assert name in outcome.failed()
    detail = next(c.detail for c in outcome.checks if c.name == name)
    assert "returned Event: False" in detail and "booking operation: True" in detail


def test_the_persisted_appointment_must_link_to_the_booking_operation() -> None:
    outcome = _run(FakeSite(appointment_links_wrong_operation=True))
    assert not outcome.passed
    name = "persisted Appointment links to the returned Event and to the booking operation"
    detail = next(c.detail for c in outcome.checks if c.name == name)
    assert "booking operation: False" in detail and "returned Event: True" in detail


def test_a_failed_original_is_recorded_once_not_twice() -> None:
    site = FakeSite(book_failure=(409, '{"message":{"status":"rejected","code":"policy_refused"}}'))
    outcome = _run(site)
    assert outcome.failed() == ["original booking commits"]


def test_the_row_is_pass_only_when_everything_is_proven_and_fail_otherwise() -> None:
    good = build_records(_run(FakeSite()), "loc", "rev")[0]
    assert good.status == "PASS" and good.missing == ()
    bad = build_records(_run(FakeSite(replay_edits_appointment=True)), "loc", "rev")[0]
    assert bad.status == "FAIL" and bad.actual.startswith("Failed:")
    assert "Residue" in good.limitations and "deletes nothing" in good.limitations


def test_book_response_missing_the_event_id_is_a_failure_not_an_early_pass() -> None:
    site = FakeSite(book_omits_calendar_event=True)
    outcome = _run(site)
    assert not outcome.passed
    assert not outcome.completed
    assert "book response carries appointment_id and calendar_event_id" in outcome.failed()
    assert build_records(outcome, "loc", "rev")[0].actual.startswith("Failed:")


def test_a_failed_chain_step_stops_the_run_and_is_never_a_pass() -> None:
    site = FakeSite(forced={"session.start_session": (403, '{"message":{"code":"forbidden"}}')})
    outcome = _run(site)
    assert not outcome.passed and len(outcome.checks) == 1


def test_no_free_slot_is_a_failure() -> None:
    assert not _run(FakeSite(), slot_index=9).passed


def test_unreadable_records_fail_the_run() -> None:
    site = FakeSite(fail_reads={"Appointment"})
    outcome = _run(site)
    assert not outcome.passed


def test_evidence_records_the_operation_id_and_never_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    code = _main(site, tmp_path, monkeypatch)
    assert code == 0
    text = (tmp_path / "ev" / "run-e08" / "e2e08.md").read_text(encoding="utf-8")
    assert "operation op-" in text and "APMT-<redacted>-" in text
    for secret in list(site.sessions) + list(site.confirmations):
        assert secret not in text
    metadata = json.loads(
        (tmp_path / "ev" / "run-e08" / "e2e08.records.json").read_text(encoding="utf-8")
    )["metadata"]
    assert metadata["operation_id"].startswith("op-") and metadata["completed"] is True


def _main(site: FakeSite, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: str) -> int:
    apply_env(monkeypatch, tmp_path / "ev")
    return e2e08_main(
        ["--run-id", "run-e08", "--date", DATE, *extra],
        transport=site,
        runner=make_docker(site).runner,
    )


def test_main_exits_one_and_still_writes_evidence_when_a_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite(book_omits_calendar_event=True)
    assert _main(site, tmp_path, monkeypatch) == 1
    text = (tmp_path / "ev" / "run-e08" / "e2e08.md").read_text(encoding="utf-8")
    assert "Failed:" in text


def test_rerun_with_the_same_run_id_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _main(FakeSite(), tmp_path, monkeypatch) == 0
    second = FakeSite()
    assert _main(second, tmp_path, monkeypatch) == 2
    assert second.calls == []  # refused before a single write to the site


def test_non_synthetic_contact_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    assert _main(site, tmp_path, monkeypatch, "--contact", "real.person@mail.invalid") == 2
    assert site.calls == []


def test_main_refuses_an_endpoint_that_is_not_the_demo_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    apply_env(monkeypatch, tmp_path / "ev", ACC_BASE_URL="https://prod.example.com")
    code = e2e08_main(
        ["--run-id", "run-e08", "--date", DATE], transport=site, runner=make_docker(site).runner
    )
    assert code == 2
    assert site.calls == []


def _refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: object, site: FakeSite, **env: str
) -> None:
    apply_env(monkeypatch, tmp_path / "ev", **env)
    code = e2e08_main(
        ["--run-id", "run-e08", "--date", DATE],
        transport=site,
        runner=docker.runner,  # type: ignore[attr-defined]
    )
    assert code == 2
    assert site.calls == []  # no credential was sent
    assert not (tmp_path / "ev" / "run-e08" / "e2e08.md").exists()


def test_a_site_that_is_not_marked_as_the_demo_site_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    docker = make_docker(site)
    docker.demo_marker = False  # seeding.assert_demo_site refuses
    _refused_before_any_call(tmp_path, monkeypatch, docker, site)
    assert (
        docker.exec_calls and docker.exec_calls[0][-1] == "ai_call_center.seeding.assert_demo_site"
    )


def test_the_demo_marker_is_read_with_the_products_own_fixed_assertion() -> None:
    site = FakeSite()
    docker = make_docker(site)
    from acc_docker import require_demo_site

    require_demo_site(docker.runner, _settings_with_backend())
    assert docker.exec_calls == [
        [
            "docker",
            "exec",
            "--",
            container_id("demo-backend-1"),
            "bench",
            "--site",
            "hub.example.test",
            "execute",
            "ai_call_center.seeding.assert_demo_site",
        ]
    ]


def _settings_with_backend() -> Settings:
    return load_settings(ENV, roles=ROLES)


def test_the_demo_check_needs_the_backend_container_and_the_compose_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for missing in ("ACC_BACKEND_CONTAINER", "ACC_COMPOSE_PROJECT"):
        site = FakeSite()
        apply_env(monkeypatch, tmp_path / missing)
        monkeypatch.delenv(missing)
        code = e2e08_main(
            ["--run-id", "run-e08", "--date", DATE],
            transport=site,
            runner=make_docker(site).runner,
        )
        assert code == 2 and site.calls == []


def test_a_backend_container_of_the_wrong_service_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    docker = make_docker(site)
    docker.containers["demo-backend-1"]["service"] = "db"  # not the backend service
    _refused_before_any_call(tmp_path, monkeypatch, docker, site)
    assert docker.exec_calls == []  # nothing was executed in the wrong container


def test_a_stopped_backend_cannot_answer_the_demo_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    docker = make_docker(site)
    docker.containers["demo-backend-1"]["running"] = False
    _refused_before_any_call(tmp_path, monkeypatch, docker, site)


def test_plain_http_to_a_public_host_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    _refused_before_any_call(
        tmp_path, monkeypatch, make_docker(site), site, ACC_BASE_URL="http://hub.example.test"
    )


def test_a_contact_outside_the_seeded_allowlist_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    code = _main(site, tmp_path, monkeypatch, "--contact", "someone.else@example.test")
    assert code == 2 and site.calls == []


def test_dry_run_plan_names_the_chain_and_the_new_assertions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = "\n".join(plan_lines(CONTACT, DATE, 0))
    for needle in (
        "start_session",
        "Idempotency-Key",
        "replay",
        "modified",
        "operation id",
        "all statuses",
        "links to the returned Event",
        "assert_demo_site",
    ):
        assert needle in text
    assert "tr-secret-value" not in text
    assert e2e08_main(["--run-id", "e08-run", "--date", DATE, "--dry-run"]) == 0
    assert e2e08_main(["--run-id", "e08-run", "--date", "14-12-2026", "--dry-run"]) == 2
    assert e2e08_main(["--run-id", "x", "--date", DATE, "--dry-run"]) == 2
    assert e2e08_main(["--run-id", "e08-run", "--date", DATE, "--contact", "x@y.invalid"]) == 2


# --- round 3: the confirmation record is snapshotted around the replay -------------------------


def test_the_confirmation_record_is_read_before_and_after_the_replay_and_unchanged() -> None:
    site = FakeSite()
    outcome = _run(site)
    names = [c.name for c in outcome.checks]
    assert "the booking confirmation record can be read back before the replay" in names
    unchanged = (
        "replay leaves the booking confirmation record unchanged (status, consumed, modified)"
    )
    assert unchanged in names and unchanged not in outcome.failed()
    assert outcome.passed, outcome.failed()


def test_a_replay_that_touches_the_confirmation_record_fails() -> None:
    """reviewer B's probe:
    the replay re-saves the confirmation (``modified`` moves); counts, Appointment
    and Event are all unchanged, so only the confirmation snapshot can catch it."""
    site = FakeSite(replay_touches_confirmation=True)
    outcome = _run(site)
    assert not outcome.passed
    assert outcome.failed() == [
        "replay leaves the booking confirmation record unchanged (status, consumed, modified)"
    ]
    record = build_records(outcome, "loc", "rev")[0]
    assert record.status == "FAIL" and outcome.operation_id in record.actual


def test_a_replay_that_re_consumes_the_confirmation_fails() -> None:
    site = FakeSite()
    original_book = site._m_booking_book

    def reconsume(params: dict[str, Any], key: str | None, session: str | None) -> tuple[int, str]:
        replayed = key in site.stored
        result = original_book(params, key, session)
        if replayed:
            for confirmation in site.confirmations.values():
                confirmation["consumed_by_operation"] = "op-other"
        return result

    site._m_booking_book = reconsume  # type: ignore[method-assign]
    outcome = _run(site)
    assert not outcome.passed
    assert any("confirmation record unchanged" in name for name in outcome.failed())


def test_an_unreadable_confirmation_fails_before_the_replay_is_sent() -> None:
    site = FakeSite(fail_reads={"AI Confirmation"})
    outcome = _run(site)
    assert not outcome.passed
    assert "run completed without a read failure" in outcome.failed()
    assert site.calls.count("booking.book") == 1  # the replay was never sent


# --- round 3: a read that is not JSON still leaves evidence with the committed operation id ------


def _json_breaking(site: FakeSite, doctype: str):  # type: ignore[no-untyped-def]
    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        if "get_value" in request.full_url and doctype in request.full_url:
            return 200, "<html>not json</html>"
        return site(request, timeout)

    return transport


def test_a_read_that_is_not_json_is_a_recorded_failure_with_the_operation_id() -> None:
    site = FakeSite()
    client = AcceptanceClient(
        "https://hub.example.test", transport=_json_breaking(site, "Appointment")
    )
    outcome = run_booking_replay(
        client, _settings(), contact_ref=CONTACT, local_date=DATE, slot_index=0, run_id="r1"
    )
    assert not outcome.passed
    failed = [c for c in outcome.checks if not c.passed]
    assert [c.name for c in failed] == ["run completed without a read failure"]
    assert failed[0].detail == "JSONDecodeError"
    assert outcome.operation_id.startswith("op-")  # the committed operation is still recorded


def test_main_writes_the_evidence_with_the_operation_id_before_exit_one_on_a_bad_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    docker = make_docker(site)
    apply_env(monkeypatch, tmp_path / "ev")
    code = e2e08_main(
        ["--run-id", "run-bj", "--date", DATE],
        transport=_json_breaking(site, "Appointment"),
        runner=docker.runner,
    )
    assert code == 1
    text = (tmp_path / "ev" / "run-bj" / "e2e08.md").read_text(encoding="utf-8")
    assert "FAIL:" in text and "(operation op-" in text
    data = json.loads((tmp_path / "ev" / "run-bj" / "e2e08.records.json").read_text("utf-8"))
    assert data["metadata"]["operation_id"].startswith("op-")


# --- round 4: the original booking must have consumed the confirmation before the replay --------


def test_a_commit_that_left_the_confirmation_unconsumed_fails_before_the_replay() -> None:
    """reviewer B round 4: ``book`` committed but the confirmation row is still ``confirmed``; an
    unchanged row after the replay then proves nothing, so the replay must not count."""
    site = FakeSite(book_leaves_confirmation_unconsumed=True)
    outcome = _run(site)
    assert not outcome.passed
    assert "the original booking consumed the confirmation (consumed by the booking operation)" in (
        outcome.failed()
    )
    assert site.calls.count("booking.book") == 1  # the replay was never sent
    assert build_records(outcome, "loc", "rev")[0].status == "FAIL"


def test_a_confirmation_consumed_by_another_operation_fails_before_the_replay() -> None:
    site = FakeSite()
    original_book = site._m_booking_book

    def wrong_operation(
        params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        result = original_book(params, key, session)
        for confirmation in site.confirmations.values():
            confirmation["consumed_by_operation"] = "op-other"
        return result

    site._m_booking_book = wrong_operation  # type: ignore[method-assign]
    outcome = _run(site)
    assert not outcome.passed
    assert any("consumed the confirmation" in name for name in outcome.failed())
    assert site.calls.count("booking.book") == 1


def test_a_revoked_or_unstamped_consumption_fails_before_the_replay() -> None:
    for tamper in ({"revoked_at": "2026-12-14 09:00:00"}, {"consumed_at": None}):
        site = FakeSite()
        original_book = site._m_booking_book

        def tampered(
            params: dict[str, Any],
            key: str | None,
            session: str | None,
            tamper: dict[str, Any] = tamper,
            site: FakeSite = site,
            original_book: Any = original_book,
        ) -> tuple[int, str]:
            result: tuple[int, str] = original_book(params, key, session)
            for confirmation in site.confirmations.values():
                confirmation.update(tamper)
            return result

        site._m_booking_book = tampered  # type: ignore[method-assign]
        outcome = _run(site)
        assert not outcome.passed, tamper
        assert site.calls.count("booking.book") == 1, tamper
