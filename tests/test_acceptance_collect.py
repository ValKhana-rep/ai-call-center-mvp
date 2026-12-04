"""Environment manifest: parsing, an honest NFR-09 row, and no site-config read at all."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

import acc_collect
from acc_client import AcceptanceClient
from acc_collect import (
    NOT_COLLECTED,
    build_records,
    collect,
    health_failures,
    parse_docker_stats,
    pinned_components,
)
from acc_collect import main as collect_main
from acc_config import Settings, load_settings
from tests.acceptance_fake_site import ENV, FakeDocker, FakeSite, apply_env, make_docker

ROLES = ("receptionist", "readback")
REPO = Path(__file__).resolve().parents[1]
STATS = "frontend|120MiB / 2GiB|0.4%\nworker|1.1GiB / 2GiB|3%\n"


def _settings(**extra: str) -> Settings:
    return load_settings({**ENV, **extra}, roles=ROLES)


def _capture(stats: tuple[int, str] = (0, STATS), docker: FakeDocker | None = None):  # type: ignore[no-untyped-def]
    calls: list[list[str]] = []
    demo = docker or make_docker()

    def capture(argv: list[str], timeout: float) -> tuple[int, str]:
        calls.append(argv)
        if argv[:2] == ["docker", "stats"]:
            return stats
        if argv[:2] in (["docker", "inspect"], ["docker", "exec"]):
            return demo.runner(argv, timeout)
        if argv[0] == "free":
            return 0, "Mem: 8000 3000"
        if argv[0] == "git":
            return 0, "b" * 40 + "\n"
        return 127, ""

    capture.calls = calls  # type: ignore[attr-defined]
    return capture


def _client(site: FakeSite | None = None) -> AcceptanceClient:
    return AcceptanceClient("https://hub.example.test", transport=site or FakeSite())


def test_pinned_components_reads_only_named_sources() -> None:
    pins = json.dumps(
        {
            "sources": [
                {"name": "frappe", "version": "16.56.0", "commit_sha": "aa"},
                {"name": "unrelated", "version": "1", "commit_sha": "bb"},
                "not-a-dict",
            ],
            "bench": {"version": "5.0.0"},
        }
    )
    found = pinned_components(pins)
    assert found["frappe"] == {"version": "16.56.0", "commit_sha": "aa"}
    assert "unrelated" not in found
    assert found["bench"]["version"] == "5.0.0"


def test_pinned_components_tolerates_bad_json() -> None:
    assert pinned_components("not json") == {}


def test_docker_stats_parser_skips_malformed_lines() -> None:
    rows = parse_docker_stats("frontend|120MiB / 2GiB|0.4%\nbroken line\nworker|1.1GiB|3%\n")
    assert [row["container"] for row in rows] == ["frontend", "worker"]


def test_a_clean_run_reports_no_failures_and_counts_uncollected_apart() -> None:
    manifest = collect(_client(), _settings(), REPO, _capture())
    assert health_failures(manifest) == []
    summary = manifest["summary"]
    assert isinstance(summary, dict)
    assert "service_health.ping" in summary["collected_ok"]
    assert set(NOT_COLLECTED) <= set(summary["not_collected"])  # never read by this script
    record = build_records(manifest, "loc")[0]
    assert "no failures" in record.actual and "not counted as passes" in record.actual


def test_a_clean_run_is_partial_not_a_full_pass_and_lists_what_is_missing() -> None:
    manifest = collect(_client(), _settings(), REPO, _capture())
    record = build_records(manifest, "loc")[0]
    assert record.status == "PARTIAL"
    for name in ("developer_mode", "allow_tests", "mute_emails", "scheduler"):
        assert any(item.startswith(name) for item in record.missing)
    assert any("host refresh postcheck" in item for item in record.missing)
    assert "same-run host refresh postcheck" in record.limitations
    assert "get-config" in record.limitations and "16.56.0" in record.limitations
    assert record.actual_text().startswith("PARTIAL: ")
    assert "n8n" in " ".join(record.missing)  # not pinned in the repo


def test_a_failure_makes_the_row_fail() -> None:
    site = FakeSite(forced={"ping": (503, "{}")})
    manifest = collect(_client(site), _settings(), REPO, _capture())
    record = build_records(manifest, "loc")[0]
    assert record.status == "FAIL" and record.missing == ()


def test_a_failed_ping_is_reported_as_a_failure_not_written() -> None:
    site = FakeSite(forced={"ping": (503, "{}")})
    manifest = collect(_client(site), _settings(), REPO, _capture())
    assert "service_health.ping" in health_failures(manifest)
    record = build_records(manifest, "loc")[0]
    assert "FAILURES" in record.actual and "service_health.ping" in record.actual
    assert not record.actual.startswith("Written")


def test_docker_and_configuration_failures_are_reported() -> None:
    site = FakeSite(fail_reads={"System Settings"})
    manifest = collect(_client(site), _settings(), REPO, _capture(stats=(127, "")))
    failures = health_failures(manifest)
    assert "container_memory" in failures and "system_settings" in failures


def test_no_bench_or_config_command_is_ever_run() -> None:
    """No get-config (absent on Frappe 16.56.0) and no show-config (it can expose secrets)."""
    capture = _capture()
    collect(_client(), _settings(), REPO, capture)
    flat = [part for call in capture.calls for part in call]
    assert "bench" not in flat and "get-config" not in flat and "show-config" not in flat
    source = Path(acc_collect.__file__).read_text(encoding="utf-8")
    assert '"get-config"' not in source and "read_site_config" not in source


def test_the_read_site_config_flag_no_longer_exists() -> None:
    with pytest.raises(SystemExit):
        collect_main(["--run-id", "col-cfg", "--read-site-config"])
    with pytest.raises(SystemExit):
        collect_main(["--run-id", "col-cfg", "--bench-dir", "bench-dir"])


def test_main_exits_one_when_a_health_read_failed_and_still_writes_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    apply_env(monkeypatch, tmp_path / "ev")
    code = collect_main(
        ["--run-id", "col-run", "--repo", str(REPO)],
        transport=FakeSite(forced={"ping": (503, "{}")}),
        capture=_capture(),
    )
    assert code == 1
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert "service_health.ping" in printed["failures"]
    text = (tmp_path / "ev" / "col-run" / "collect.md").read_text(encoding="utf-8")
    assert "FAILURES" in text


def test_main_exits_zero_when_everything_collected_and_refuses_a_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply_env(monkeypatch, tmp_path / "ev")
    args = ["--run-id", "col-ok", "--repo", str(REPO)]
    assert collect_main(args, transport=FakeSite(), capture=_capture()) == 0
    assert collect_main(args, transport=FakeSite(), capture=_capture()) == 2


def test_collect_dry_run_points_to_the_hub_refresh_postcheck(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert collect_main(["--run-id", "col-dry", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "host refresh postcheck" in out and "exit 1" in out and "PARTIAL" in out
    assert "assert_demo_site" in out and "bench get-config" in out  # said as "does not exist"


def test_main_refuses_a_site_that_is_not_the_marked_demo_site_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply_env(monkeypatch, tmp_path / "ev")
    docker = make_docker()
    docker.demo_marker = False
    site = FakeSite()
    code = collect_main(
        ["--run-id", "col-nodemo", "--repo", str(REPO)],
        transport=site,
        capture=_capture(docker=docker),
    )
    assert code == 2 and site.calls == []


def test_main_exit_zero_with_a_partial_row_says_so_in_the_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    apply_env(monkeypatch, tmp_path / "ev")
    code = collect_main(
        ["--run-id", "col-part", "--repo", str(REPO)], transport=FakeSite(), capture=_capture()
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["status"] == "PARTIAL" and printed["not_proven"]
    text = (tmp_path / "ev" / "col-part" / "collect.md").read_text(encoding="utf-8")
    assert "PARTIAL:" in text and "NOT PROVEN:" in text


# --- round 3: only the requested settings fields are kept --------------------------------------


def _stub(message: object) -> AcceptanceClient:
    return cast(AcceptanceClient, _SettingsClient(message))


class _SettingsClient:
    """A client whose settings answer carries more than was asked for."""

    def __init__(self, message: object) -> None:
        self.message = message

    def get_message(self, method: str, params: object, principal: object) -> object:
        return self.message

    def get_count(self, doctype: str, filters: object, principal: object) -> int:
        return 1


def test_the_collector_keeps_only_the_fields_it_requested_from_the_settings_response() -> None:
    extra = {
        "time_zone": "America/Jamaica",
        "enable_mcp": 0,
        "encryption_key": "must-not-be-recorded-0123456789",
        "email_footer_address": "someone@example.test",
    }
    result = acc_collect._configuration(_stub(extra), _settings().credential("readback"))
    assert result["system_settings"] == {"time_zone": "America/Jamaica", "enable_mcp": 0}
    assert "must-not-be-recorded" not in json.dumps(result)


@pytest.mark.parametrize("message", [{}, {"unrelated": 1}, "text", None, ["time_zone"]])
def test_a_settings_answer_without_the_requested_fields_is_not_recorded(message: object) -> None:
    result = acc_collect._configuration(_stub(message), _settings().credential("readback"))
    assert result["system_settings"] == "not recorded"


def test_the_manifest_never_carries_an_unrequested_settings_field() -> None:
    site = FakeSite(
        system_settings={
            "time_zone": "America/Jamaica",
            "enable_mcp": 0,
            "encryption_key": "x" * 24,
        }
    )
    manifest = collect(_client(site), _settings(), REPO, _capture())
    assert manifest["configuration"]["system_settings"] == {  # type: ignore[index]
        "time_zone": "America/Jamaica",
        "enable_mcp": 0,
    }
    assert "x" * 24 not in json.dumps(manifest, default=str)


def test_the_docker_stats_scope_is_documented_as_every_running_container() -> None:
    """``docker stats`` has no project filter, so the docstring must not claim one."""
    doc = " ".join((acc_collect.__doc__ or "").split())
    assert "EVERY running container on the host" in doc
    assert "memory for the Compose containers" not in doc
