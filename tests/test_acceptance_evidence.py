"""Evidence records, label rules, leak scan and bundle writing (no network)."""

import base64
import json
import os
import stat
import types
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from acc_evidence import (
    _MAX_ENCODED_TOKENS,
    _TOKEN_SHAPES,
    LABEL_DETERMINISTIC,
    LABEL_LIVE,
    LABEL_NOT_APPLICABLE,
    LABEL_UNSUPPORTED,
    STATUS_PARTIAL,
    STATUS_PASS,
    STATUS_PENDING,
    EvidenceError,
    EvidenceRecord,
    check_directory,
    count_results,
    count_statuses,
    digest,
    encoded_forms,
    find_leaks,
    prepare_run_dir,
    render_json,
    render_markdown,
    validate_records,
    validate_run_id,
    write_bundle,
)


def _record(**overrides: Any) -> EvidenceRecord:
    values: dict[str, Any] = {
        "element": "E2E-08 (C)",
        "requirement": "Retried booking gives the same result",
        "method": "Scripted booking then replay",
        "tested_revision": "abc1234",
        "expected": "one Appointment",
        "actual": "one Appointment",
        "evidence_location": "run-dir/e2e08.md",
        "limitations": "scripted, not live voice",
        "label": LABEL_LIVE,
        "tier": "product-host scripted",
        "status": STATUS_PASS,
    }
    values.update(overrides)
    return EvidenceRecord(**values)


def test_complete_live_record_is_valid() -> None:
    assert validate_records([_record()]) == []


def test_every_row_needs_a_known_status() -> None:
    assert any("status" in p for p in validate_records([_record(status="")]))
    assert any("status" in p for p in validate_records([_record(status="GREEN")]))


def test_partial_and_pending_rows_must_list_what_is_not_proven() -> None:
    for status in (STATUS_PARTIAL, STATUS_PENDING):
        problems = validate_records([_record(status=status)])
        assert any("must list the elements not proven" in p for p in problems)
        assert validate_records([_record(status=status, missing=("the model path",))]) == []


def test_a_pass_row_cannot_list_unproven_elements() -> None:
    problems = validate_records([_record(status=STATUS_PASS, missing=("something",))])
    assert any("PASS cannot list" in p for p in problems)


def test_actual_cell_leads_with_the_status_then_the_missing_elements() -> None:
    record = _record(status=STATUS_PARTIAL, missing=("routing audit", "booking commit"))
    assert record.actual_text() == (
        "PARTIAL: one Appointment | NOT PROVEN: routing audit; booking commit"
    )
    text = render_markdown([record], title="Run")
    assert "PARTIAL: one Appointment \\| NOT PROVEN: routing audit; booking commit" in text
    data = json.loads(render_json([record], {}))
    assert data["records"][0]["status"] == "PARTIAL"
    assert data["records"][0]["missing"] == ["routing audit", "booking commit"]


def test_only_pass_rows_count_as_passes() -> None:
    counts = count_statuses(
        [
            _record(),
            _record(status=STATUS_PARTIAL, missing=("x",)),
            _record(status=STATUS_PENDING, missing=("y",)),
        ]
    )
    assert counts["PASS"] == 1 and counts["PARTIAL"] == 1 and counts["PENDING"] == 1


def test_live_without_product_host_tier_is_refused() -> None:
    problems = validate_records([_record(tier="")])
    assert any("LIVE needs a tier" in problem for problem in problems)


@pytest.mark.parametrize("label", [LABEL_DETERMINISTIC, LABEL_UNSUPPORTED, LABEL_NOT_APPLICABLE])
def test_non_live_labels_need_no_tier(label: str) -> None:
    # An UNSUPPORTED or NOT APPLICABLE row cannot be a PASS, so it carries what is not proven.
    status = STATUS_PASS if label == LABEL_DETERMINISTIC else STATUS_PENDING
    missing = () if status == STATUS_PASS else ("not tested",)
    assert validate_records([_record(label=label, tier="", status=status, missing=missing)]) == []


def test_unknown_label_is_refused() -> None:
    assert any("not one of" in problem for problem in validate_records([_record(label="PASS")]))


def test_empty_field_is_refused() -> None:
    assert any("actual is empty" in problem for problem in validate_records([_record(actual=" ")]))


def test_markdown_has_docs11_columns_and_escapes_pipes() -> None:
    text = render_markdown([_record(actual="a|b")], title="Run")
    assert "| Element | Approved requirement | Evidence method | Tested revision |" in text
    assert "a\\|b" in text
    assert "LIVE (product-host scripted)" in text


def test_json_is_sorted_and_carries_metadata() -> None:
    payload = render_json([_record()], {"run_id": "run-1"})
    assert '"run_id": "run-1"' in payload
    assert payload.index('"metadata"') < payload.index('"records"')


def test_leak_scan_flags_loaded_secret_values() -> None:
    assert find_leaks("text with rc-secret-value inside", ["rc-secret-value"])


def test_leak_scan_flags_token_shapes_and_handoff_fields() -> None:
    assert find_leaks("Authorization: token abcdefgh:ijklmnop", [])
    assert find_leaks("field confirmation_token recorded", [])
    assert find_leaks("approval_id=1", [])


def test_leak_scan_flags_unmasked_appointment_names_but_not_masked_ones() -> None:
    assert find_leaks("booked APMT-Jordan Lee-0014", [])
    assert not find_leaks("booked APMT-<redacted>-0014", [])


def test_leak_scan_is_clean_for_plain_evidence() -> None:
    assert find_leaks("All checks passed; http=200 status=committed", ["rc-secret-value"]) == []


def test_leak_description_never_contains_the_matched_text() -> None:
    leaks = find_leaks("value rc-secret-value here", ["rc-secret-value"])
    assert all("rc-secret-value" not in leak for leak in leaks)


def test_write_bundle_writes_files_and_refuses_overwrite(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-1"
    written = write_bundle(run_dir, {"a.md": "one\n"})
    assert [p.name for p in written] == ["a.md"]
    assert (run_dir / "a.md").read_text(encoding="utf-8") == "one\n"
    with pytest.raises(EvidenceError):
        write_bundle(run_dir, {"a.md": "two\n"})


def test_write_bundle_lets_several_scripts_share_a_run(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-2"
    write_bundle(run_dir, {"a.md": "one\n"})
    write_bundle(run_dir, {"b.md": "two\n"})
    assert sorted(p.name for p in run_dir.iterdir()) == ["a.md", "b.md"]


def test_write_bundle_refuses_leaked_content_before_writing_anything(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-3"
    with pytest.raises(EvidenceError):
        write_bundle(
            run_dir,
            {"ok.md": "fine\n", "bad.md": "rc-secret-value\n"},
            secret_values=["rc-secret-value"],
        )
    assert not (run_dir / "ok.md").exists()


def test_write_bundle_refuses_directory_components_in_names(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError):
        write_bundle(tmp_path / "run-4", {"../escape.md": "x"})


def test_run_id_validation_in_evidence_module() -> None:
    assert validate_run_id("run-abc") == "run-abc"
    with pytest.raises(EvidenceError):
        validate_run_id("a/b")


# --- encoded leaks ----------------------------------------------------------------------------

TRICKY = 'sec\\ret"va/lue+1\u00e9'  # backslash, quote, slash, plus, non-ASCII


def _json_cell(value: str) -> str:
    return json.dumps({"actual": f"saw {value}"})


def test_json_escaped_secret_with_backslashes_is_caught() -> None:
    text = _json_cell(TRICKY)
    assert TRICKY not in text  # the raw value is NOT in the escaped text...
    assert find_leaks(text, [TRICKY])  # ...but the scan still finds it


def test_double_json_escaped_secret_is_caught() -> None:
    inner = json.dumps({"detail": TRICKY})
    assert find_leaks(json.dumps({"nested": inner}), [TRICKY])


@pytest.mark.parametrize(
    "encode",
    [
        lambda v: urllib.parse.quote(v, safe=""),
        lambda v: urllib.parse.quote_plus(v),
        lambda v: base64.b64encode(v.encode()).decode(),
        lambda v: base64.urlsafe_b64encode(v.encode()).decode().rstrip("="),
        lambda v: v.encode().hex(),
        lambda v: v.encode("unicode_escape").decode("ascii"),
        lambda v: repr(v)[1:-1],
    ],
)
def test_other_encoded_forms_of_a_secret_are_caught(encode) -> None:  # type: ignore[no-untyped-def]
    assert find_leaks("seen: " + encode(TRICKY), [TRICKY])


ESCAPED_FORBIDDEN = [
    # a JSON-escaped underscore in the field name: the raw text has no ``verification_token``
    '{"verification\\u005ftoken": "482913"}',
    # the first letter escaped
    '{"\\u0076erification_token": "482913"}',
    # HTML character reference for the underscore
    "verification&#95;token: 482913",
    # JSON inside JSON: backslash-quoted field name next to a 6-digit value
    json.dumps(json.dumps({"verification_token": "482913"})),
    # a code field written with an escaped underscore and a bare 6-digit value
    '{"verification\\u005fcode": "482913"}',
    '{"session\\u005ftoken": "abc"}',
    '{"confirmation\\u005ftoken": "abc"}',
]


@pytest.mark.parametrize("text", ESCAPED_FORBIDDEN)
def test_a_json_escaped_verification_field_and_six_digit_value_is_caught(text: str) -> None:
    leaks = find_leaks(text, [])
    assert leaks and all("482913" not in leak and "abc" not in leak for leak in leaks)


@pytest.mark.parametrize("text", ESCAPED_FORBIDDEN[:3] + ESCAPED_FORBIDDEN[4:])
def test_those_escaped_forms_are_invisible_to_the_raw_text_so_only_the_decoded_views_catch_them(
    text: str,
) -> None:
    assert not any(pattern.search(text) for pattern in _TOKEN_SHAPES)
    assert find_leaks(text, [])


def test_write_bundle_refuses_an_escaped_verification_token_field(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-escfield"
    with pytest.raises(EvidenceError, match="forbidden shape"):
        write_bundle(run_dir, {"a.json": ESCAPED_FORBIDDEN[0]})
    assert not (run_dir / "a.json").exists()


def test_decoding_does_not_make_ordinary_evidence_a_false_positive() -> None:
    for text in (
        "verification token not recorded; challenge issued",
        '{"counts": 123456, "note": "6-digit id 482913 in a hash"}',
        "PARTIAL: ping ok | NOT PROVEN: routing audit",
        "operation op-0001 committed",
    ):
        assert find_leaks(text, []) == []


def test_encoded_forms_include_the_raw_value_and_skip_empty() -> None:
    assert "abc" in encoded_forms("abc")
    assert find_leaks("anything", [""]) == []


def test_a_clean_text_with_backslashes_is_not_a_false_positive() -> None:
    assert find_leaks('path C:\\temp and "quoted" text', [TRICKY]) == []


def test_write_bundle_refuses_an_escaped_secret(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-esc"
    with pytest.raises(EvidenceError):
        write_bundle(run_dir, {"a.json": _json_cell(TRICKY)}, secret_values=[TRICKY])
    assert not (run_dir / "a.json").exists()


# --- directory protection -----------------------------------------------------------------------


def _fake_lstat(mode: int, uid: int = 1000):  # type: ignore[no-untyped-def]
    def lstat(path: Path):  # type: ignore[no-untyped-def]
        return types.SimpleNamespace(st_mode=mode, st_uid=uid)

    return lstat


DIR_0700 = stat.S_IFDIR | 0o700
DIR_0755 = stat.S_IFDIR | 0o755
LINK = stat.S_IFLNK | 0o777


def test_directory_with_loose_permissions_is_refused(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="mode"):
        check_directory(
            tmp_path, exact_mode=0o700, lstat=_fake_lstat(DIR_0755), uid=1000, posix=True
        )


def test_directory_owned_by_someone_else_is_refused(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="owned"):
        check_directory(
            tmp_path, exact_mode=0o700, lstat=_fake_lstat(DIR_0700, uid=0), uid=1000, posix=True
        )


def test_symlinked_directory_is_refused_on_any_platform(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="symlink"):
        check_directory(tmp_path, exact_mode=0o700, lstat=_fake_lstat(LINK), uid=1000, posix=True)
    with pytest.raises(EvidenceError, match="symlink"):
        check_directory(tmp_path, exact_mode=None, lstat=_fake_lstat(LINK), posix=False)


def test_a_file_where_the_directory_should_be_is_refused(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="not a directory"):
        check_directory(
            tmp_path, exact_mode=0o700, lstat=_fake_lstat(stat.S_IFREG | 0o600), posix=False
        )


def test_group_writable_parent_is_refused(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="writable"):
        check_directory(
            tmp_path,
            exact_mode=None,
            max_mode=0o755,
            lstat=_fake_lstat(stat.S_IFDIR | 0o775),
            uid=1000,
            posix=True,
        )


def test_exact_0700_directory_owned_by_this_user_is_accepted(tmp_path: Path) -> None:
    check_directory(tmp_path, exact_mode=0o700, lstat=_fake_lstat(DIR_0700), uid=1000, posix=True)


def test_real_symlinked_run_directory_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    try:
        os.symlink(target, root / "run-link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    with pytest.raises(EvidenceError, match="symlink"):
        write_bundle(root / "run-link", {"a.md": "x\n"})
    assert list(target.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_existing_run_directory_with_loose_mode_is_refused_for_real(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-loose"
    run_dir.mkdir(mode=0o755)
    run_dir.chmod(0o755)
    with pytest.raises(EvidenceError, match="mode"):
        write_bundle(run_dir, {"a.md": "x\n"})


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_new_run_directory_and_files_are_owner_only(tmp_path: Path) -> None:
    written = write_bundle(tmp_path / "run-new", {"a.md": "x\n"})
    assert stat.S_IMODE(written[0].parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(written[0].stat().st_mode) == 0o600


def test_prepare_run_dir_refuses_an_existing_file_before_any_write(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-exists"
    write_bundle(run_dir, {"e2e08.md": "old\n"})
    with pytest.raises(EvidenceError, match="already exists"):
        prepare_run_dir(run_dir, ("e2e08.md", "e2e08.records.json"))
    assert (run_dir / "e2e08.md").read_text(encoding="utf-8") == "old\n"


def test_prepare_run_dir_creates_the_root_and_run_directory(tmp_path: Path) -> None:
    run_dir = prepare_run_dir(tmp_path / "evidence" / "run-1", ("a.md",))
    assert run_dir.is_dir() and run_dir.parent.is_dir()


def test_digest_is_stable_and_changes_with_content() -> None:
    assert digest({"a": 1}) == digest({"a": 1})
    assert digest({"a": 1}) != digest({"a": 2})


def test_unsupported_and_not_applicable_rows_are_counted_apart_from_live() -> None:
    rows = [
        _record(),
        _record(label=LABEL_UNSUPPORTED, tier=""),
        _record(label=LABEL_NOT_APPLICABLE, tier=""),
    ]
    counts = count_results(rows)
    assert counts[LABEL_LIVE] == 1
    assert counts[LABEL_UNSUPPORTED] == 1 and counts[LABEL_NOT_APPLICABLE] == 1


# --- round 3: label and status pairing ----------------------------------------------------------


@pytest.mark.parametrize("label", [LABEL_UNSUPPORTED, LABEL_NOT_APPLICABLE])
def test_a_pass_status_on_an_unsupported_or_not_applicable_row_is_rejected(label: str) -> None:
    problems = validate_records([_record(label=label, tier="", status=STATUS_PASS)])
    assert any("cannot have status PASS" in problem and label in problem for problem in problems)


@pytest.mark.parametrize("label", [LABEL_UNSUPPORTED, LABEL_NOT_APPLICABLE])
@pytest.mark.parametrize("status", [STATUS_PARTIAL, STATUS_PENDING, "FAIL"])
def test_other_statuses_are_accepted_on_an_unsupported_or_not_applicable_row(
    label: str, status: str
) -> None:
    missing = () if status == "FAIL" else ("not tested",)
    assert validate_records([_record(label=label, tier="", status=status, missing=missing)]) == []


def test_the_pass_total_never_includes_unsupported_or_not_applicable_rows() -> None:
    rows = [
        _record(),  # a real LIVE pass
        _record(label=LABEL_DETERMINISTIC, tier=""),  # a real deterministic pass
        _record(label=LABEL_UNSUPPORTED, tier="", status=STATUS_PASS),  # malformed
        _record(label=LABEL_NOT_APPLICABLE, tier="", status=STATUS_PASS),  # malformed
        _record(label=LABEL_UNSUPPORTED, tier="", status=STATUS_PENDING, missing=("x",)),
    ]
    counts = count_statuses(rows)
    assert counts["PASS"] == 2  # not 4
    assert counts["INVALID"] == 2
    assert counts[STATUS_PENDING] == 1
    assert sum(counts.values()) == len(rows)


def test_a_malformed_pass_is_both_rejected_by_validation_and_not_counted() -> None:
    row = _record(label=LABEL_NOT_APPLICABLE, tier="", status=STATUS_PASS)
    assert validate_records([row]) != []
    assert count_statuses([row])["PASS"] == 0


# --- round 3: a credential inside a larger encoded value ---------------------------------------

# Built at runtime from short fragments so no secret-looking literal sits in the source or in the
# git history: the values are identical to the ones the assertions below were written against.
_KEY = "".join(("key-", "abc", "12345"))
_SECRET = "".join(("secret-", "def", "67890", "xyz"))


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def test_an_authorization_line_encoded_as_one_base64_value_is_caught() -> None:
    line = f"Authorization: token {_KEY}:{_SECRET}"
    cell = f"| header | {_b64(line)} |"
    # the base64 of the secret ALONE is not a substring of this value; only decoding finds it
    assert base64.b64encode(_SECRET.encode()).decode() not in cell
    assert find_leaks(cell, [_KEY, _SECRET])
    # and with no known values at all, the decoded Authorization shape is still caught
    assert find_leaks(cell, [])


def test_the_same_line_is_caught_in_url_safe_unpadded_hex_and_nested_encodings() -> None:
    line = f"Authorization: token {_KEY}:{_SECRET}"
    forms = {
        "url-safe": base64.urlsafe_b64encode(line.encode()).decode(),
        "unpadded": _b64(line).rstrip("="),
        "hex": line.encode().hex(),
        "hex-upper": line.encode().hex().upper(),
        "nested": _b64(_b64(line)),
        "url-encoded base64": urllib.parse.quote(_b64(line), safe=""),
        "in json": json.dumps({"x": _b64(line)}),
    }
    for name, encoded in forms.items():
        assert find_leaks(f"note {encoded} end", [_KEY, _SECRET]), name


def test_a_credential_inside_a_larger_encoded_value_without_the_header_is_caught() -> None:
    blob = _b64(f"user=svc&key={_KEY}&pw={_SECRET}&x=1")
    leaks = find_leaks(blob, [_KEY, _SECRET])
    assert leaks == ["a loaded credential value appears in the output"] * 2


def test_leak_descriptions_never_include_the_decoded_content() -> None:
    cell = _b64(f"Authorization: token {_KEY}:{_SECRET}")
    text = " ".join(find_leaks(cell, [_KEY, _SECRET]))
    assert _KEY not in text and _SECRET not in text and cell not in text


def test_ordinary_evidence_text_with_hashes_and_paths_is_not_flagged() -> None:
    text = render_markdown(
        [
            _record(
                actual="record fingerprint 0123456789abcdef; operation op-0001; "
                + "b" * 40
                + " (local checkout); scripts/acceptance/acc_e2e08.py; counts 3->4",
                evidence_location="/home/hub/acc-demo/evidence/run-1/e2e08.md",
            )
        ],
        title="Run",
    )
    assert find_leaks(text, [_KEY, _SECRET]) == []
    assert find_leaks(text, []) == []


def test_write_bundle_refuses_a_file_with_the_encoded_authorization_line(tmp_path: Path) -> None:
    cell = _b64(f"Authorization: token {_KEY}:{_SECRET}")
    with pytest.raises(EvidenceError, match="refusing to write"):
        write_bundle(tmp_path / "run-enc", {"a.md": f"| x | {cell} |\n"}, secret_values=[_KEY])
    assert not (tmp_path / "run-enc" / "a.md").exists()


# --- round 4: the encoded-token cap refuses the file instead of skipping the rest ---------------


def test_a_secret_encoded_after_more_than_the_token_cap_is_refused_not_skipped() -> None:
    filler = " ".join(_b64(f"filler-value-number-{i:04d}") for i in range(_MAX_ENCODED_TOKENS + 5))
    hidden = _b64(f"Authorization: token {_KEY}:{_SECRET}")
    text = f"{filler} {hidden}"
    leaks = find_leaks(text, [_KEY, _SECRET])
    # the old scan decoded only the first 500 tokens and returned [] here
    assert leaks
    assert any("incomplete" in leak for leak in leaks)
    assert _KEY not in " ".join(leaks) and _SECRET not in " ".join(leaks)


def test_a_file_over_the_token_cap_is_refused_even_with_no_secret_in_it(tmp_path: Path) -> None:
    filler = " ".join(_b64(f"filler-value-number-{i:04d}") for i in range(_MAX_ENCODED_TOKENS + 1))
    with pytest.raises(EvidenceError, match="refusing to write"):
        write_bundle(tmp_path / "run-cap", {"a.md": f"{filler}\n"}, secret_values=[_KEY])
    assert not (tmp_path / "run-cap" / "a.md").exists()


def test_a_file_at_the_token_cap_is_still_scanned_normally() -> None:
    filler = " ".join(_b64(f"filler-value-number-{i:04d}") for i in range(_MAX_ENCODED_TOKENS - 1))
    hidden = _b64(f"Authorization: token {_KEY}:{_SECRET}")
    assert find_leaks(f"{filler} {hidden}", [_KEY, _SECRET])
    assert find_leaks(filler, [_KEY, _SECRET]) == []
