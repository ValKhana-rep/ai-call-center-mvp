"""Tests for scripts/check_frappe_test_isolation.py (loaded by path; it is a standalone script)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_frappe_test_isolation.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_frappe_test_isolation", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve string annotations through it
    spec.loader.exec_module(module)
    return module


cfi = _load()
FLOW = "apps/ai_call_center/ai_call_center/tests/test_flow_x.py"
COUNTERS = frozenset({"_count_flow_tool_run"})

# The #55 pre-fix shape: the base has no budget and the subclass calls the gate
# (fcb8548^ apps/ai_call_center/ai_call_center/tests/test_flow_guard.py).
PRE_FIX_BASE = """
class _Audited(BoundaryTestCase):
    def setUp(self):
        super().setUp()
"""
GATE_SUBCLASS = """
class TestGate(_Audited):
    def test_callback(self):
        flow_guard.gate()
"""
BUDGET_BASE = """
class _Audited(BoundaryTestCase):
    def setUp(self):
        super().setUp()
        budget = patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 100_000})
        budget.start()
        self.addCleanup(budget.stop)
"""


def _check(source: str, rel: str = FLOW, counters: frozenset[str] = COUNTERS) -> list[str]:
    messages: list[str] = cfi.check_files({rel: source}, counters)
    return messages


def test_pre_fix_issue_55_shape_fails_and_names_the_fix() -> None:
    messages = _check(PRE_FIX_BASE + GATE_SUBCLASS)
    assert len(messages) == 1
    assert "TestGate" in messages[0]
    assert "flow_guard.gate" in messages[0]
    assert "addCleanup(budget.stop)" in messages[0]


def test_budget_in_the_base_class_clears_the_subclass() -> None:
    assert _check(BUDGET_BASE + GATE_SUBCLASS) == []


def test_budget_in_another_scanned_module_clears_the_subclass() -> None:
    sources = {
        "apps/ai_call_center/ai_call_center/tests/test_base.py": BUDGET_BASE,
        FLOW: "from ai_call_center.tests.test_base import _Audited\n" + GATE_SUBCLASS,
    }
    assert cfi.check_files(sources, COUNTERS) == []


def test_mocked_counter_clears_the_class() -> None:
    source = """
class TestMocked(FrappeTestCase):
    def test_it(self):
        with patch.object(flow_guard, "_count_flow_tool_run"):
            flow_guard.gate()
"""
    assert _check(source) == []


def test_module_level_helper_is_not_checked() -> None:
    source = """
def _callback(args):
    with flow_origin(args):
        flow_guard.gate()
"""
    assert _check(source) == []


def test_cache_write_without_cleanup_fails_and_names_the_fix() -> None:
    source = """
class TestQueue(FrappeTestCase):
    def test_it(self):
        frappe.cache.rpush(self.QUEUE, "raw")
"""
    messages = _check(source)
    assert len(messages) == 1
    assert "cache.rpush" in messages[0]
    assert "addCleanup(frappe.cache.lrem" in messages[0]


def test_cache_write_with_lrem_cleanup_passes() -> None:
    source = """
class TestQueue(FrappeTestCase):
    def test_it(self):
        frappe.cache.rpush(self.QUEUE, "raw")
        self.addCleanup(frappe.cache.lrem, frappe.cache.make_key(self.QUEUE), 1, "raw")
"""
    assert _check(source) == []


def test_cache_cleanup_helper_name_counts_as_cleanup() -> None:
    source = """
class TestErrorLogs(FrappeTestCase):
    def test_it(self):
        frappe.cache().set_value("k", 1)
        diagnostics = RaceErrorLogs()
        self.addCleanup(diagnostics.drop)
"""
    assert _check(source) == []


def test_non_test_module_is_not_scanned() -> None:
    assert cfi.is_test_module("apps/ai_call_center/ai_call_center/boundary.py") is False
    assert cfi.is_test_module("apps/ai_call_center/ai_call_center/tests/support.py") is False
    assert cfi.is_test_module("tests/test_flow_x.py") is False
    assert cfi.is_test_module(FLOW) is True


def test_counters_are_discovered_from_rate_limit_decorators() -> None:
    source = """
from frappe.rate_limiter import rate_limit

@rate_limit(limit=lambda: 3, seconds=60)
def _count_thing() -> None:
    pass

def plain() -> None:
    pass
"""
    assert cfi.discover_counters({"apps/x/y.py": source}) == frozenset({"_count_thing"})
