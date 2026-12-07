"""
test_quality_gate.py  (Part 2)
------------------------------
Direct tests for quality_gate_server.py (run_tests and merge_readiness).
Like test_tools.py, it patches FastMCP so the real functions are called directly
(no MCP subprocess).

Run with:
    python tests/test_quality_gate.py
"""

import json
import os
import re
import sys
import tempfile
import textwrap

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp_servers"))

import mcp.server.fastmcp as _fmcp  # noqa: E402


class _NoOpMCP:
    def __init__(self, *a, **kw): pass
    def tool(self): return lambda fn: fn
    def run(self, **kw): pass


_fmcp.FastMCP = _NoOpMCP
import quality_gate_server as qg  # noqa: E402


def _repo(files: dict) -> str:
    root = tempfile.mkdtemp(prefix="qg_")
    for name, src in files.items():
        with open(os.path.join(root, name), "w") as fh:
            fh.write(textwrap.dedent(src))
    return root


def _json(text: str, prefix: str) -> dict:
    return json.loads(re.search(prefix + r": (\{.*\})", text).group(1))


MODULE = "def add(a: int, b: int) -> int:\n    return a + b\n"
GOOD_TEST = """
import unittest
from calc import add

class T(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 2), 4)
"""
BAD_TEST = GOOD_TEST.replace("4)", "5)")

LINT_SECRET = "=== DIFF TRIAGE: 3 added lines — 1 issues ===\n\n[hardcoded_secret]  app.py:~3\n  CODE: x\n  FIX: y\n"
LINT_CLEAN = "=== DIFF TRIAGE: 3 added lines — 0 issues ===\n\nNo issues found in added lines.\n"
LINT_FILE = "=== TRIAGE + FIX: app.py ===\nIssues: 3  (FIXABLE: 1, REFACTOR: 1, WARNING: 1)\n"
DIFF = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1,3 @@\n+a = 1\n+b = 2\n+c = 3\n"


# ---------------------------------------------------------------- run_tests
def test_tests_pass():
    out = qg.run_tests(_repo({"calc.py": MODULE, "test_calc.py": GOOD_TEST}))
    data = _json(out, "TESTS_JSON")
    assert data["status"] == "PASSED" and data["passed"] == 1, data


def test_tests_fail_names_the_test():
    out = qg.run_tests(_repo({"calc.py": MODULE, "test_calc.py": BAD_TEST}))
    data = _json(out, "TESTS_JSON")
    assert data["status"] == "FAILED" and data["failed"] == 1, data
    assert any("test_add" in t for t in data["failing_tests"]), data


def test_no_tests():
    data = _json(qg.run_tests(_repo({"calc.py": MODULE})), "TESTS_JSON")
    assert data["status"] == "NO_TESTS", data


def test_import_error_is_error_not_pass():
    data = _json(qg.run_tests(_repo({"test_x.py": "import does_not_exist_123\n"})), "TESTS_JSON")
    assert data["status"] in ("ERROR", "FAILED"), data


def test_timeout():
    slow = "import time, unittest\nclass T(unittest.TestCase):\n    def test_slow(self):\n        time.sleep(30)\n"
    data = _json(qg.run_tests(_repo({"test_slow.py": slow}), timeout_seconds=5), "TESTS_JSON")
    assert data["status"] == "TIMEOUT", data


def test_bad_path_raises():
    try:
        qg.run_tests("/definitely/not/here")
    except ValueError as e:
        assert "does not exist" in str(e)
    else:
        raise AssertionError("expected ValueError")


# ---------------------------------------------------------------- merge_readiness
PASSED = 'TESTS_JSON: {"status": "PASSED", "failed": 0, "errors": 0, "failing_tests": []}'
FAILED = 'TESTS_JSON: {"status": "FAILED", "failed": 1, "errors": 0, "failing_tests": ["test_add"]}'


def test_secret_blocks():
    gate = _json(qg.merge_readiness(LINT_SECRET, PASSED, DIFF), "GATE_JSON")
    assert gate["verdict"] == "BLOCKED" and "hardcoded secret" in gate["blockers"][0], gate
    assert "secret" in gate["actions"][0].lower(), gate


def test_failing_tests_block():
    gate = _json(qg.merge_readiness(LINT_CLEAN, FAILED, DIFF), "GATE_JSON")
    assert gate["verdict"] == "BLOCKED" and "tests failed" in gate["blockers"], gate
    assert "test_add" in " ".join(gate["actions"]), gate


def test_fixable_needs_work():
    gate = _json(qg.merge_readiness(LINT_FILE, PASSED, DIFF), "GATE_JSON")
    assert gate["verdict"] == "NEEDS WORK", gate
    assert gate["lint_counts"] == {"FIXABLE": 1, "REFACTOR": 1, "WARNING": 1}, gate


def test_clean_is_ready():
    gate = _json(qg.merge_readiness(LINT_CLEAN, PASSED, DIFF), "GATE_JSON")
    assert gate["verdict"] == "READY" and gate["risk_score"] == 0, gate


def test_no_tests_adds_risk_and_action():
    gate = _json(qg.merge_readiness(LINT_CLEAN, 'TESTS_JSON: {"status": "NO_TESTS"}', DIFF), "GATE_JSON")
    assert gate["risk_score"] == qg.TEST_RISK["NO_TESTS"], gate
    assert any("tests" in a.lower() for a in gate["actions"]), gate


def test_commit_message():
    gate = _json(qg.merge_readiness(LINT_CLEAN, PASSED, DIFF), "GATE_JSON")
    assert gate["commit_message"] == "feat(app): update app.py (+3/-0)", gate


def test_empty_inputs_raise():
    try:
        qg.merge_readiness("", "", "")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {name}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
