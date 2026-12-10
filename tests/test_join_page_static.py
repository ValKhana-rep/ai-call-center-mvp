"""Static checks on the staff join page (I8): the widget script and its HTML must agree.

A missing element is a silent runtime failure (staff hear nothing, a handler throws), and no bench
is needed to catch it: every id the script looks up must exist in the template, and the page must
carry a CSP.
"""

from __future__ import annotations

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "apps" / "ai_call_center" / "ai_call_center"
HTML = (APP / "www" / "ai-call-center" / "join.html").read_text(encoding="utf-8")
JS = (APP / "public" / "js" / "staff_join.js").read_text(encoding="utf-8")
PY = (APP / "www" / "ai-call-center" / "join.py").read_text(encoding="utf-8")


def test_every_id_the_script_looks_up_exists_in_the_template() -> None:
    used = set(re.findall(r"""\$\(\s*["']([\w-]+)["']\s*\)""", JS))
    used |= set(re.findall(r"""getElementById\(\s*["']([\w-]+)["']\s*\)""", JS))
    declared = set(re.findall(r"""\sid=["']([\w-]+)["']""", HTML))
    assert used, "the id extraction found nothing; the pattern is stale"
    missing = sorted(used - declared)
    assert not missing, f"ids used by staff_join.js but missing from join.html: {missing}"


def test_the_audio_sink_exists_so_call_audio_is_attached() -> None:
    assert 'id="audio-sink"' in HTML


def test_leave_releases_the_grant_even_if_disconnect_throws() -> None:
    leave = JS[JS.index('$("leave").addEventListener') :]
    leave = leave[: leave.index("});")]
    assert "finally" in leave and "release()" in leave.split("finally", 1)[1]


def test_the_page_sets_a_csp_header_and_a_meta_tag() -> None:
    assert 'http-equiv="Content-Security-Policy"' in HTML and "{{ csp }}" in HTML
    assert "Content-Security-Policy" in PY and "join_csp" in PY
