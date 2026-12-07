"""
quality_gate_server.py
----------------------
Part 2: my second custom MCP server. It answers the question the lint server
can't: "are these changes READY TO MERGE?"

Tools:
  1. run_tests(repo_path, timeout_seconds)
       Runs the repo's test suite (pytest if installed, otherwise unittest) in a
       subprocess with a timeout, and returns a summary: status, passed/failed/error
       counts, the names of the failing tests and the end of the output.

  2. merge_readiness(lint_report, test_report, diff)
       An opinionated decision step. Combines the lint results (from lint_fix_server),
       the test results (from run_tests) and the size of the diff into:
         - a verdict: READY / NEEDS WORK / BLOCKED
         - a risk score 0-100 with the reasons behind it
         - the actions to do before merging, most important first
         - a suggested commit message (conventional commits style)

Both tools return plain text (easy for the LLM to read) that ends with one
machine-readable line, `TESTS_JSON: {...}` or `GATE_JSON: {...}`, so the client
can show the result in the UI without parsing free text.

Run standalone to check it starts:   python quality_gate_server.py
"""

import glob
import importlib.util
import json
import os
import re
import subprocess
import sys

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("quality_gate", log_level="WARNING")

# ---------------------------------------------------------------------------
# Rules for merge_readiness (one place, easy to explain and to change)
# ---------------------------------------------------------------------------
# risk points per finding
RISK_POINTS = {
    "hardcoded_secret": 40,
    "breakpoint_left": 25,
    "bare_except": 8,
    "debug_print": 3,
    "leftover_todo": 2,
    "commented_code": 1,
    "long_line": 1,
    "FIXABLE": 4,
    "REFACTOR": 3,
    "WARNING": 1,
}
# any of these means the change must not be merged
BLOCKER_CATEGORIES = {"hardcoded_secret", "breakpoint_left"}
TEST_RISK = {"FAILED": 35, "ERROR": 25, "TIMEOUT": 20, "NO_TESTS": 10, "PASSED": 0}
NEEDS_WORK_SCORE = 30


# ---------------------------------------------------------------------------
# run_tests
# ---------------------------------------------------------------------------
def _find_test_files(repo_path: str) -> list[str]:
    patterns = ["**/test_*.py", "**/*_test.py"]
    skip = (os.sep + ".venv", os.sep + "venv", os.sep + "node_modules", os.sep + ".git" + os.sep)
    found = set()
    for pattern in patterns:
        for path in glob.glob(os.path.join(repo_path, pattern), recursive=True):
            if not any(s in path for s in skip):
                found.add(os.path.relpath(path, repo_path))
    return sorted(found)


def _parse_pytest(output: str) -> dict:
    """Read pytest's summary line, e.g. '2 failed, 5 passed, 1 error in 0.31s'."""
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    summary = [l for l in output.splitlines() if re.search(r"\b(passed|failed|error|errors|skipped)\b.*\bin\b", l)]
    if summary:
        for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped)", summary[-1]):
            key = "errors" if word.startswith("error") else word
            counts[key] = int(number)
    failing = re.findall(r"^(?:FAILED|ERROR) (\S+)", output, re.M)
    return {**counts, "failing_tests": failing[:15]}


def _parse_unittest(output: str) -> dict:
    """Read unittest's 'Ran N tests' + 'OK' / 'FAILED (failures=1, errors=2)'."""
    ran = re.search(r"Ran (\d+) tests?", output)
    total = int(ran.group(1)) if ran else 0
    failures = int((re.search(r"failures=(\d+)", output) or [0, 0])[1])
    errors = int((re.search(r"errors=(\d+)", output) or [0, 0])[1])
    skipped = int((re.search(r"skipped=(\d+)", output) or [0, 0])[1])
    failing = re.findall(r"^(?:FAIL|ERROR): (\S+ \(\S+\))", output, re.M)
    return {"passed": max(total - failures - errors - skipped, 0), "failed": failures,
            "errors": errors, "skipped": skipped, "failing_tests": failing[:15]}


@mcp.tool()
def run_tests(repo_path: str, timeout_seconds: int = 120) -> str:
    """Run the test suite of a Python repository and summarize the result.

    Uses pytest when it is installed, otherwise unittest discovery. The tests run in a
    subprocess with a timeout, so a hanging test can't block the agent.

    Args:
        repo_path: Absolute path to the repository root.
        timeout_seconds: Stop the test run after this many seconds (default 120).

    Returns:
        Plain text with Status (PASSED / FAILED / ERROR / TIMEOUT / NO_TESTS), the counts,
        failing test names, the last lines of the output, and a final 'TESTS_JSON: {...}' line.
    """
    repo_path = os.path.abspath(repo_path or "")
    if not os.path.isdir(repo_path):
        raise ValueError(f"repo_path does not exist: {repo_path}. Pass the absolute path of the repository.")

    test_files = _find_test_files(repo_path)
    result = {"status": "NO_TESTS", "runner": None, "passed": 0, "failed": 0, "errors": 0,
              "skipped": 0, "failing_tests": [], "test_files": len(test_files), "seconds": None}

    if test_files:
        use_pytest = importlib.util.find_spec("pytest") is not None
        if use_pytest:
            cmd = [sys.executable, "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider"]
        else:
            cmd = [sys.executable, "-m", "unittest", "discover", "-v", "-p", "test*.py"]
        result["runner"] = "pytest" if use_pytest else "unittest"

        env = {**os.environ, "PYTHONPATH": repo_path, "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            import time
            start = time.time()
            proc = subprocess.run(cmd, cwd=repo_path, env=env, capture_output=True, text=True,
                                  timeout=max(5, int(timeout_seconds)))
            result["seconds"] = round(time.time() - start, 1)
            output = (proc.stdout or "") + "\n" + (proc.stderr or "")
            parsed = _parse_pytest(output) if use_pytest else _parse_unittest(output)
            result.update(parsed)
            if proc.returncode == 0:
                result["status"] = "PASSED"
            elif parsed["failed"] > 0:
                result["status"] = "FAILED"
            elif use_pytest and proc.returncode == 5:      # pytest: no tests collected
                result["status"] = "NO_TESTS"
            else:
                result["status"] = "ERROR"                   # import errors, crashes, bad config
            tail = "\n".join(output.strip().splitlines()[-25:])
        except subprocess.TimeoutExpired:
            result["status"] = "TIMEOUT"
            tail = f"Tests did not finish within {timeout_seconds} seconds."
    else:
        tail = "No test files found (test_*.py or *_test.py)."

    lines = [
        "=== TEST RUN ===",
        f"Status: {result['status']}",
        f"Runner: {result['runner'] or '-'}   Test files: {result['test_files']}   Time: {result['seconds'] or '-'}s",
        f"Passed: {result['passed']}   Failed: {result['failed']}   Errors: {result['errors']}   "
        f"Skipped: {result['skipped']}",
    ]
    if result["failing_tests"]:
        lines.append("Failing tests:")
        lines += [f"  - {name}" for name in result["failing_tests"]]
    lines += ["Output (last lines):", tail, "TESTS_JSON: " + json.dumps(result)]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# merge_readiness
# ---------------------------------------------------------------------------
def _lint_counts(lint_report: str) -> dict:
    """Count findings in the text produced by lint_fix_server (both tools)."""
    counts: dict[str, int] = {}
    # triage_diff lines look like: [debug_print]  app/main.py:~12
    for category in re.findall(r"^\[([a-z_]+)\]\s+\S+:~\d+", lint_report, re.M):
        counts[category] = counts.get(category, 0) + 1
    # triage_and_fix_file summary: Issues: 5  (FIXABLE: 2, REFACTOR: 1, WARNING: 2)
    for fixable, refactor, warning in re.findall(
            r"Issues: \d+\s+\(FIXABLE: (\d+), REFACTOR: (\d+), WARNING: (\d+)\)", lint_report):
        counts["FIXABLE"] = counts.get("FIXABLE", 0) + int(fixable)
        counts["REFACTOR"] = counts.get("REFACTOR", 0) + int(refactor)
        counts["WARNING"] = counts.get("WARNING", 0) + int(warning)
    return counts


def _test_summary(test_report: str) -> dict:
    """Read the TESTS_JSON line from run_tests; fall back to the 'Status:' line."""
    m = re.search(r"TESTS_JSON: (\{.*\})", test_report or "")
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    status = re.search(r"Status: (\w+)", test_report or "")
    return {"status": status.group(1) if status else "NOT_RUN", "failed": 0, "errors": 0, "failing_tests": []}


def _diff_stats(diff: str) -> dict:
    files = re.findall(r"^\+\+\+ b/(.+)$", diff or "", re.M)
    added = sum(1 for l in (diff or "").splitlines() if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in (diff or "").splitlines() if l.startswith("-") and not l.startswith("---"))
    return {"files": files, "added": added, "removed": removed}


def _commit_message(stats: dict, lint: dict) -> str:
    """Suggest a conventional commit message from what changed (a starting point, not a rule)."""
    files = stats["files"]
    if not files:
        return "chore: no changes to commit"
    names = [os.path.basename(f) for f in files]
    if all(n.startswith("test_") or n.endswith("_test.py") for n in names):
        kind = "test"
    elif all(n.endswith((".md", ".rst", ".txt")) for n in names):
        kind = "docs"
    elif stats["added"] > 2 * max(stats["removed"], 1):
        kind = "feat"
    else:
        kind = "refactor" if lint.get("REFACTOR") else "fix"
    scope = os.path.splitext(names[0])[0] if len(names) == 1 else os.path.dirname(files[0]).split("/")[0] or "repo"
    what = names[0] if len(names) == 1 else f"{len(names)} files"
    return f"{kind}({scope}): update {what} (+{stats['added']}/-{stats['removed']})"


@mcp.tool()
def merge_readiness(lint_report: str, test_report: str = "", diff: str = "") -> str:
    """Decide if the changes are ready to merge: READY, NEEDS WORK or BLOCKED.

    Args:
        lint_report: All text returned by triage_diff and/or triage_and_fix_file (joined together).
        test_report: The text returned by run_tests ('' if tests were not run).
        diff: The git diff that was reviewed ('' for a full-repo scan).

    Returns:
        Plain text with the verdict, risk score (0-100), reasons, actions before merging and a
        suggested commit message, ending with a 'GATE_JSON: {...}' line.
    """
    if not (lint_report or "").strip() and not (test_report or "").strip():
        raise ValueError("Both lint_report and test_report are empty. Run triage_diff / "
                         "triage_and_fix_file and run_tests first, then pass their text here.")

    lint = _lint_counts(lint_report or "")
    tests = _test_summary(test_report)
    stats = _diff_stats(diff)

    score, reasons, actions, blockers = 0, [], [], []
    for category, count in sorted(lint.items(), key=lambda kv: -RISK_POINTS.get(kv[0], 1) * kv[1]):
        if count == 0:
            continue
        points = RISK_POINTS.get(category, 1) * count
        score += points
        reasons.append(f"{count} x {category} (+{points})")
        if category in BLOCKER_CATEGORIES:
            blockers.append(f"{count} {category.replace('_', ' ')}")

    test_status = tests.get("status", "NOT_RUN")
    test_points = TEST_RISK.get(test_status, 10)
    if test_points:
        score += test_points
        reasons.append(f"tests {test_status} (+{test_points})")
    if test_status in ("FAILED", "ERROR"):
        blockers.append(f"tests {test_status.lower()}")

    size_points = min(15, stats["added"] // 40)
    if size_points:
        score += size_points
        reasons.append(f"large change: {stats['added']} added lines (+{size_points})")
    score = min(100, score)

    if blockers:
        verdict = "BLOCKED"
    elif score >= NEEDS_WORK_SCORE or lint.get("FIXABLE", 0) > 0:
        verdict = "NEEDS WORK"
    else:
        verdict = "READY"

    # actions, most important first
    if lint.get("hardcoded_secret"):
        actions.append("Remove hardcoded secrets and load them from environment variables (then rotate the key).")
    if lint.get("breakpoint_left"):
        actions.append("Delete leftover breakpoint() calls.")
    if test_status in ("FAILED", "ERROR"):
        failing = ", ".join(tests.get("failing_tests", [])[:5]) or "see the test output"
        actions.append(f"Fix the failing tests: {failing}.")
    if lint.get("FIXABLE"):
        actions.append(f"Apply the {lint['FIXABLE']} FIXABLE patches (Apply fix button in the report).")
    if lint.get("bare_except"):
        actions.append("Replace bare 'except:' with specific exceptions.")
    if lint.get("debug_print"):
        actions.append("Replace debug print() calls with logging.")
    if test_status == "NO_TESTS":
        actions.append("Add at least a few tests for the changed code.")
    if lint.get("REFACTOR"):
        actions.append(f"Plan the {lint['REFACTOR']} REFACTOR items (can be a follow-up PR).")
    if not actions:
        actions.append("No action needed - good to merge.")

    commit = _commit_message(stats, lint)
    gate = {"verdict": verdict, "risk_score": score, "blockers": blockers, "reasons": reasons,
            "actions": actions, "commit_message": commit, "tests_status": test_status,
            "lint_counts": lint, "files_changed": stats["files"],
            "lines_added": stats["added"], "lines_removed": stats["removed"]}

    lines = ["=== MERGE GATE ===", f"Verdict: {verdict}", f"Risk score: {score}/100"]
    if blockers:
        lines.append("Blockers: " + ", ".join(blockers))
    lines.append("Reasons: " + ("; ".join(reasons) if reasons else "no issues found"))
    lines.append("Actions before merging:")
    lines += [f"  {i}. {a}" for i, a in enumerate(actions, 1)]
    lines.append(f"Suggested commit message: {commit}")
    lines.append("GATE_JSON: " + json.dumps(gate))
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run(transport="stdio")
