"""Tests for the residue listing in scripts/ci_frappe_site_checks.py (``frappe`` is stubbed)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_frappe_site_checks.py"
FORBIDDEN = ("details", "reason", "allowed_diff", "email", "phone", "message", "payload", "body")


class FakeFrappe(ModuleType):
    """Records get_all calls and returns canned rows."""

    def __init__(self) -> None:
        super().__init__("frappe")
        self.calls: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.sql_calls: list[tuple[str, Any]] = []
        self.sql_rows: list[Any] = []
        self.queued: list[bytes] = []
        self.fail_doctypes: set[str] = set()
        self.counts: dict[str, int] = {}
        self.fail_error_log_query = False
        self.fail_redis = False
        self.db = SimpleNamespace(
            sql=self._sql,
            count=lambda doctype, _filters=None: self.counts.get(doctype, 0),
            get_single_value=lambda *_a: "",
        )
        self.cache = SimpleNamespace(lrange=self._lrange, llen=lambda *_a: len(self.queued))

    def _lrange(self, *_a: Any) -> list[bytes]:
        if self.fail_redis:
            raise ConnectionError("redis-secret-detail")
        return self.queued

    def get_single(self, _doctype: str) -> Any:
        return SimpleNamespace(agent_list=[SimpleNamespace(user="agent.one@example.test")])

    def _sql(self, query: str, params: Any = None, **_kwargs: Any) -> list[Any]:
        self.sql_calls.append((query, params))
        if query.startswith("SELECT `creation`") and self.fail_error_log_query:
            raise RuntimeError("error-log-secret-detail")
        if query.startswith("SELECT COUNT"):
            return [[0]]
        return self.sql_rows

    def get_all(self, doctype: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append({"doctype": doctype, **kwargs})
        if doctype in self.fail_doctypes:
            raise RuntimeError("synthetic failure")
        return self.rows[: kwargs["limit_page_length"]]


def _load(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, FakeFrappe]:
    fake = FakeFrappe()
    utils = ModuleType("frappe.utils")
    utils.getdate = lambda value: value  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setitem(sys.modules, "frappe.utils", utils)
    spec = importlib.util.spec_from_file_location("ci_frappe_site_checks", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, fake


def test_action_log_lists_only_allow_listed_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [
        {
            "name": f"AIAL-{i}",
            "creation": "2026-01-01 00:00:00",
            "actor": "synthetic@example.test",
            "action": "read",
            "target_doctype": "HD Ticket",
            "target_name": "1",
            "correlation_id": "corr-1",
            "outcome": "success",
            "details": "SECRET-DETAIL",
        }
        for i in range(40)
    ]
    module.print_residue_offenders({"AI Action Log (any)": 40, "test Notes": 0})
    out = capsys.readouterr().out
    assert "count=40, listing 25 (cap 25)" in out
    assert out.count("  [AI Action Log (any)]") == 25
    assert "SECRET-DETAIL" not in out
    assert len(fake.calls) == 1
    assert fake.calls[0]["fields"] == list(module.ACTION_LOG_FIELDS)
    assert fake.calls[0]["limit_page_length"] == 25
    assert not set(FORBIDDEN) & set(fake.calls[0]["fields"])


def test_other_categories_select_name_and_creation_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [{"name": "n1", "creation": "c1"}]
    fake.sql_rows = [{"name": "APMT-BOOK03 1"}]
    residue = dict.fromkeys(module.residue_offender_queries(), 1)
    module.print_residue_offenders(residue)
    out = capsys.readouterr().out
    assert "[test Contacts]" in out
    assert "[BOOK03 naming counters" in out  # listed through raw SQL, not get_all
    assert all(call["doctype"] != "Series" for call in fake.calls)
    for call in fake.calls:
        if call["doctype"] == "AI Action Log":
            continue
        assert call["fields"] in (["name", "creation"], ["name"])


def test_zero_residue_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    module.print_residue_offenders({"AI Action Log (any)": 0})
    assert capsys.readouterr().out == ""
    assert fake.calls == []


SENSITIVE = (
    "patient.name@example.org",
    "someone.else@example.test",
    "AI-SESSION-secret-id-123",
    "corr-secret-7f3a",
    "user-secret@example.test",
)


def test_action_log_identifiers_are_opaque_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [
        {
            "name": "AIAL-1",
            "creation": "2026-01-01 00:00:00",
            "actor": SENSITIVE[0],
            "action": "verification.invalidate",
            "target_doctype": "AI Session",
            "target_name": SENSITIVE[2],
            "correlation_id": SENSITIVE[3],
            "outcome": "success",
        },
        {
            "name": "AIAL-2",
            "creation": "2026-01-01 00:00:01",
            "actor": SENSITIVE[1],
            "action": "read",
            "target_doctype": "AI Session",
            "target_name": SENSITIVE[2],
            "correlation_id": None,
            "outcome": "success",
        },
        {
            "name": "AIAL-3",
            "creation": "2026-01-01 00:00:02",
            "actor": "Administrator",
            "action": "read",
            "target_doctype": "HD Ticket",
            "target_name": "7",
            "correlation_id": SENSITIVE[3],
            "outcome": "denied",
        },
        {"name": "AIAL-4", "creation": "c", "actor": "Guest", "target_name": None},
    ]
    module.print_residue_offenders({"AI Action Log (any)": 4})
    out = capsys.readouterr().out
    for value in SENSITIVE:
        assert value not in out
    assert "actor='user#1'" in out
    assert "actor='user#2'" in out
    assert "actor='Administrator'" in out
    assert "actor='Guest'" in out
    # first-seen numbering, and the same value keeps its label
    assert out.count("target_name='AI Session#1'") == 2
    assert "target_name='HD Ticket#1'" in out  # the HD Ticket target "7"
    assert out.count("correlation_id='correlation_id#1'") == 2
    assert "correlation_id=None" in out
    assert "action='verification.invalidate'" in out
    assert "target_doctype='AI Session'" in out
    assert "outcome='denied'" in out


def test_user_and_contact_names_are_opaque_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [{"name": SENSITIVE[4], "creation": "c1"}]
    module.print_residue_offenders({"test Users": 1, "test Contacts": 1})
    out = capsys.readouterr().out
    assert SENSITIVE[4] not in out
    assert "name='user#1'" in out  # User names are e-mail addresses
    assert "name='Contact#1'" in out


def test_one_failing_category_does_not_suppress_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [{"name": "n1", "creation": "c1"}]
    fake.fail_doctypes = {"Note"}
    module.print_residue_offenders({"test Notes": 1, "test HD Teams": 1})
    out = capsys.readouterr().out
    assert "test Notes: count=1, listing failed: RuntimeError" in out
    assert "synthetic failure" not in out
    assert "[test HD Teams]" in out


def test_error_log_diagnostics_print_no_message_text_or_raw_entries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    traceback = (
        'Traceback (most recent call last):\n  File "x.py", line 1, in f\n'
        f"pymysql.err.OperationalError: (1020, 'Record changed for {SENSITIVE[0]}')\n"
    )
    fake.sql_rows = [
        ("2026-01-01 00:00:00", "ai_call_center.api.book", traceback),
        ("2026-01-01 00:00:01", "m2", f"free text mentioning {SENSITIVE[1]}"),
    ]
    fake.queued = [
        f'{{"error": "{SENSITIVE[1]}", "name": "{SENSITIVE[2]}"}}'.encode(),
        SENSITIVE[3].encode(),
        b'["list"]',
    ]
    module.print_error_log_offenders()
    out = capsys.readouterr().out
    for value in SENSITIVE:
        assert value not in out
    assert "Record changed" not in out
    assert "free text" not in out
    assert "method='ai_call_center.api.book' exception=pymysql.err.OperationalError" in out
    assert "method='method#1' exception=unknown" in out  # free text "m2" is labelled
    assert "3 entr(y/ies) still queued in Redis" in out
    assert "'json-object': 1" in out
    assert "'non-json': 1" in out
    assert "'json-other': 1" in out
    assert "content not shown" in out


def test_one_report_labels_every_identifier_consistently(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    agent_email = "fnd02-agent.secret@example.test"
    session = "AIS-secret-session-42"
    by_doctype = {
        "HD Agent": [{"name": agent_email, "creation": "2026-01-01"}],
        "AI Session": [{"name": session, "creation": "2026-01-02"}],
        "AI Action Log": [
            {
                "name": "AIAL-secret-row",
                "creation": "2026-01-03",
                "actor": agent_email,
                "action": "read",
                "target_doctype": "AI Session",
                "target_name": session,
                "correlation_id": "corr-secret-9",
                "outcome": "success",
            }
        ],
    }
    fake.get_all = lambda doctype, **kw: by_doctype.get(doctype, [])  # type: ignore[method-assign]
    module.print_residue_offenders(
        {"AI Action Log (any)": 1, "AI Session (any)": 1, "test HD Agents": 1}
    )
    out = capsys.readouterr().out
    for raw in (agent_email, session, "AIAL-secret-row", "corr-secret-9"):
        assert raw not in out
    # the session is labelled identically as a row of its own category and as an audit target
    assert out.count("'AI Session#1'") == 2
    assert (
        "[AI Session (any)] creation='2026-01-02' name='AI Session#1'" not in out
    )  # order: name first
    assert "name='AI Session#1' creation='2026-01-02'" in out
    assert "target_name='AI Session#1'" in out
    # an HD Agent named by e-mail and the same e-mail as an audit actor share one user label
    assert out.count("'user#1'") == 2
    assert "name='AI Action Log#1'" in out
    assert "correlation_id='correlation_id#1'" in out
    assert "action='read'" in out
    assert "outcome='success'" in out


def _traceback_of(exc: BaseException) -> str:
    import traceback

    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


def _raised(factory: Any) -> BaseException:
    try:
        raise factory()
    except BaseException as exc:
        return exc
    raise AssertionError("unreachable")


def test_exception_class_ignores_multiline_message_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _fake = _load(monkeypatch)
    text = _traceback_of(_raised(lambda: RuntimeError("fixture branch\nSyntheticReviewToken")))
    assert text.rstrip().splitlines()[-1] == "SyntheticReviewToken"  # the trap is real
    assert module.exception_class(text) == "RuntimeError"
    line = module.describe_error_log("row", "c", "m", text)
    assert "SyntheticReviewToken" not in line
    assert "fixture branch" not in line
    assert line.endswith("exception=RuntimeError")


@pytest.mark.parametrize(
    "garbage",
    [
        "",
        None,
        "SyntheticReviewToken",
        "free text\nmore free text: with colon",
        'Traceback (most recent call last):\n  File "x.py", line 1, in f\n    pass\n',
        'File "x.py", line 1, in f\n  weird: stuff\n',
        'Traceback (most recent call last):\n  File "x.py", line 1, in f\nnot a class! text\n',
        'Traceback (most recent call last):\n  File "x.py", line 1, in f\na..b: dotted\n',
        'Traceback:\n  File "x.py", line 1, in f\nValueError: no real header\n',
    ],
)
def test_exception_class_unknown_for_untrusted_text(
    monkeypatch: pytest.MonkeyPatch, garbage: object
) -> None:
    module, _fake = _load(monkeypatch)
    assert module.exception_class(garbage) == "unknown"


def test_exception_class_of_a_chained_exception_is_ambiguous_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _fake = _load(monkeypatch)

    def chained() -> ValueError:
        try:
            raise KeyError("first-secret")
        except KeyError as inner:
            raise ValueError("final\nChainedToken") from inner

    text = _traceback_of(_raised(chained))
    assert "KeyError" in text
    assert text.count("Traceback (most recent call last):") == 2
    assert module.exception_class(text) == "unknown"
    described = module.describe_error_log("row", "c", "m", text)
    assert described.endswith("exception=unknown")


def _residue_fake(fake: FakeFrappe) -> None:
    fake.counts = {"AI Session": 1}
    fake.rows = [{"name": "AIS-secret-session", "creation": "c1"}]


def test_error_log_query_failure_does_not_stop_other_listings_or_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    _residue_fake(fake)
    fake.fail_error_log_query = True
    fake.queued = [b"{}"]
    with pytest.raises(SystemExit) as raised:
        module.check_residue()
    assert str(raised.value).startswith("Error: test residue found:")  # the verdict still fails
    out = capsys.readouterr().out
    assert "Error Log rows diagnostic failed: RuntimeError" in out
    assert "error-log-secret-detail" not in out
    assert "1 entr(y/ies) still queued in Redis" in out  # Redis listing still printed
    assert "[AI Session (any)] name='AI Session#1'" in out  # residue listing still printed
    assert "AIS-secret-session" not in out


def test_redis_failure_does_not_stop_other_listings_or_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    _residue_fake(fake)
    fake.fail_redis = True
    with pytest.raises(SystemExit) as raised:
        module.check_residue()
    assert str(raised.value).startswith("Error: test residue found:")
    out = capsys.readouterr().out
    assert "Error Log Redis queue diagnostic failed: ConnectionError" in out
    assert "redis-secret-detail" not in out
    assert "persisted row(s) matched" in out
    assert "[AI Session (any)]" in out


def test_clean_site_still_passes_when_diagnostics_would_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.fail_error_log_query = True
    fake.fail_redis = True
    module.check_residue()  # zero residue: the diagnostics never run and the gate passes
    out = capsys.readouterr().out
    assert "Residue check: PASSED (0 rows)" in out
    assert "diagnostic failed" not in out


def test_error_log_method_free_text_is_labelled_not_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.sql_rows = [
        ("c1", "Booking failed for patient.secret@example.test", ""),
        ("c2", "ai_call_center.api.book", ""),
        ("c3", "Booking failed for patient.secret@example.test", ""),
        ("c4", "not.a path with spaces", ""),
    ]
    module.print_error_log_rows()
    out = capsys.readouterr().out
    assert "patient.secret" not in out
    assert "spaces" not in out
    assert out.count("method='method#1'") == 2  # same free text, same label
    assert "method='method#2'" in out
    assert "method='ai_call_center.api.book'" in out


@pytest.mark.parametrize(
    ("final_line", "expected"),
    [
        ("pymysql.err.OperationalError: (1020, 'x')", "pymysql.err.OperationalError"),
        ("frappe.exceptions.ValidationError", "frappe.exceptions.ValidationError"),
        ("UserWarning: careful", "UserWarning"),
        ("KeyboardInterrupt", "KeyboardInterrupt"),
        ("SystemExit: 1", "SystemExit"),
        ("StopIteration", "StopIteration"),
        ("SyntheticReviewToken: free text", "unknown"),
        ("patient.secret: text", "unknown"),
        ("ErrorHandler: text", "unknown"),
    ],
)
def test_exception_class_requires_an_exception_like_name(
    monkeypatch: pytest.MonkeyPatch, final_line: str, expected: str
) -> None:
    module, _fake = _load(monkeypatch)
    text = (
        f'Traceback (most recent call last):\n  File "x.py", line 1, in f\n    g()\n{final_line}\n'
    )
    assert module.exception_class(text) == expected


def test_exception_class_ignores_a_fake_frame_embedded_in_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _fake = _load(monkeypatch)
    text = (
        "Traceback (most recent call last):\n"
        '  File "real.py", line 1, in f\n    g()\n'
        "RuntimeError: first line\n"
        '  File "fake.py", line 9, in h\n'
        "FixtureTokenError: sample\n"
    )
    # A frame after the class line makes the text ambiguous: exactly "unknown", never a class.
    assert module.exception_class(text) == "unknown"
    assert "FixtureTokenError" not in module.describe_error_log("row", "c", "m", text)


def test_exception_class_ignores_a_fake_traceback_header_inside_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _fake = _load(monkeypatch)
    text = (
        "Traceback (most recent call last):\n"
        '  File "real.py", line 1, in f\n    g()\n'
        "RuntimeError: first line\n"
        "Traceback (most recent call last):\n"
        '  File "fake.py", line 9, in h\n'
        "FixtureTokenError: sample\n"
    )
    assert module.exception_class(text) == "unknown"


def test_exception_class_ignores_a_forged_chain_inside_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _fake = _load(monkeypatch)
    text = (
        "Traceback (most recent call last):\n"
        '  File "real.py", line 1, in f' + "\n    g()\n"
        "RuntimeError: first line\n"
        "\n"
        "The above exception was the direct cause of the following exception:\n"
        "\n"
        "Traceback (most recent call last):\n"
        '  File "fake.py", line 9, in h' + "\n"
        "FixtureTokenError: sample\n"
    )
    assert module.exception_class(text) == "unknown"
    assert "FixtureTokenError" not in module.describe_error_log("row", "c", "m", text)


@pytest.mark.parametrize("method", ["synthetic.internal.token", "jane.doe", "ai_call.x.y"])
def test_error_log_method_dotted_free_text_is_labelled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], method: str
) -> None:
    module, fake = _load(monkeypatch)
    fake.sql_rows = [("c1", method, ""), ("c2", "helpdesk.api.x", ""), ("c3", "erpnext.a.b", "")]
    module.print_error_log_rows()
    out = capsys.readouterr().out
    assert method not in out
    assert "method='method#1'" in out
    assert "method='helpdesk.api.x'" in out
    assert "method='erpnext.a.b'" in out


@pytest.mark.parametrize(
    "method",
    [
        "frappe.jane doe",  # free text after a known prefix
        "helpdesk.api.x free text",
        "erpnext.a-b",
        "ai_call_center.api.1x",  # segment is not an identifier
        "ai_call_center.",
        "frappe.",
        "frappe..x",
        "frappe.x.",
        "frappe.api.x\nsecond line",
        "ai_call_center.api.x(jane)",
        "frappe_extra.api.x",  # prefix must be a whole first segment
    ],
)
def test_error_log_method_free_text_after_a_known_prefix_is_labelled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], method: str
) -> None:
    module, fake = _load(monkeypatch)
    fake.sql_rows = [("c1", method, "")]
    module.print_error_log_rows()
    out = capsys.readouterr().out
    assert method not in out
    assert "method='method#1'" in out


@pytest.mark.parametrize(
    "method", ["ai_call_center.api.book", "frappe.a", "helpdesk.api.x_1", "erpnext.a.B2.c_"]
)
def test_error_log_method_identifier_path_is_shown_literally(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], method: str
) -> None:
    module, fake = _load(monkeypatch)
    fake.sql_rows = [("c1", method, "")]
    module.print_error_log_rows()
    assert f"method={method!r}" in capsys.readouterr().out


def test_error_log_rows_are_capped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    total = module.OFFENDER_ROW_CAP + 7
    fake.sql_rows = [(f"c{i}", "frappe.x.y", "") for i in range(total)]
    module.print_error_log_rows()
    out = capsys.readouterr().out
    assert out.count("Error Log row creation=") == module.OFFENDER_ROW_CAP
    assert f"{total} persisted row(s)" in out
    assert f"listing {module.OFFENDER_ROW_CAP} (cap {module.OFFENDER_ROW_CAP})" in out
