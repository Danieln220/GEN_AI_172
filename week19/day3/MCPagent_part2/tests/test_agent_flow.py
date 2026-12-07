"""
test_agent_flow.py  (Part 2)
----------------------------
End-to-end test of the whole agent loop WITHOUT an LLM or API key.

A scripted "brain" (ScriptedCodeModel) replaces the LLM and writes the Python steps a good
model would write. Everything else is real: the 4 MCP servers are started, tools are
discovered, the smolagents CodeAgent runs the code, git/lint/tests/gate run for real, the
report is written by the Filesystem server, and the result is normalized.

The script includes a mistake on purpose (a wrong file path), to check that the error comes
back to the agent and the next step can recover.

It builds a throw-away git repo with a hardcoded secret, a debug print and a bare except,
so the expected verdict is BLOCKED.

Run:  python tests/test_agent_flow.py
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from smolagents.models import ChatMessage, MessageRole, Model  # noqa: E402

from agent import orchestrator  # noqa: E402


# the steps a good LLM would write, one code block per step (it sees each result before the next)
SCRIPT = [
    "status = git_status(repo_path=REPO_PATH)\ndiff = git_diff_unstaged(repo_path=REPO_PATH)\nprint(status)\nprint(diff[:300])",
    # mistake on purpose: wrong file name -> the lint server returns an error text
    "lint_text = triage_diff(diff=diff)\nprint(triage_and_fix_file(filepath=REPO_PATH + '/inventroy.py'))",
    # recover: take the real changed files from the diff
    "changed = [l[6:].strip() for l in diff.splitlines() if l.startswith('+++ b/') and l.endswith('.py')]\n"
    "for rel in changed:\n    lint_text += '\\n\\n' + triage_and_fix_file(filepath=REPO_PATH + '/' + rel)\n"
    "print(changed, len(lint_text))",
    "test_text = run_tests(repo_path=REPO_PATH)\nprint(test_text[:200])",
    "gate = merge_readiness(lint_report=lint_text, test_report=test_text, diff=diff)\nprint(gate[:300])",
    "print(write_file(path=REPORT_FILE, content=lint_text + '\\n\\n' + gate))",
    "verdict = [l for l in gate.splitlines() if l.startswith('Verdict')][0]\n"
    "final_answer(verdict + ' - hardcoded secret found. Report saved to ' + REPORT_FILE)",
]


class ScriptedCodeModel(Model):
    """Fake LLM: returns the next code block of SCRIPT each time it is called."""

    def __init__(self, script):
        super().__init__()
        self.script, self.i, self.seen = script, 0, []

    def generate(self, messages, stop_sequences=None, response_format=None, tools_to_call_from=None, **kw):
        last = messages[-1]
        content = last.content if isinstance(last.content, str) else " ".join(
            p.get("text", "") for p in last.content if isinstance(p, dict))
        self.seen.append(content)
        code = self.script[min(self.i, len(self.script) - 1)]
        self.i += 1
        return ChatMessage(role=MessageRole.ASSISTANT,
                           content=f"Thought: next step.\n<code>\n{code}\n</code>")


def make_repo() -> str:
    repo = tempfile.mkdtemp(prefix="sample_repo_")
    run = lambda *cmd: subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
    run("git", "init", "-q")
    run("git", "config", "user.email", "test@example.com")
    run("git", "config", "user.name", "test")
    with open(os.path.join(repo, "inventory.py"), "w") as fh:
        fh.write(textwrap.dedent('''\
            """Tiny inventory module."""


            def add_item(stock: dict, name: str, qty: int) -> dict:
                """Add qty of an item."""
                stock[name] = stock.get(name, 0) + qty
                return stock
            '''))
    with open(os.path.join(repo, "test_inventory.py"), "w") as fh:
        fh.write(textwrap.dedent('''\
            import unittest
            from inventory import add_item


            class T(unittest.TestCase):
                def test_add(self):
                    self.assertEqual(add_item({}, "a", 2), {"a": 2})
            '''))
    run("git", "add", ".")
    run("git", "commit", "-qm", "init")
    with open(os.path.join(repo, "inventory.py"), "a") as fh:
        fh.write(textwrap.dedent('''

            API_KEY = "sk-live-123456"


            def remove_item(stock, name, qty, log=[]):
                print("removing", name)
                try:
                    stock[name] -= qty
                except:
                    pass
                return stock
            '''))
    return repo


if __name__ == "__main__":
    repo = make_repo()
    events = []
    model = ScriptedCodeModel(SCRIPT)
    out = orchestrator.run_review("Review my changes and tell me if they are ready to merge.",
                                  mode="gate", repo_dir=repo, on_event=events.append, model=model)

    print(json.dumps({k: out[k] for k in ("tools_used", "tool_errors", "report_file", "fallback_used")}, indent=1))
    print("Verdict:", out["gate"]["verdict"], "| risk:", out["gate"]["risk_score"],
          "| tests:", out["tests"]["status"])

    # checks
    assert all(s["status"] == "ok" for s in out["catalog"].values()), out["catalog"]
    assert "git_commit" not in sum((s["tools"] for s in out["catalog"].values()), []), "write tools leaked"
    assert out["tools_used"][:2] == ["git_status", "git_diff_unstaged"], out["tools_used"]
    assert any("No such file" in e or "not found" in e.lower() or "error" in e.lower() for e in model.seen[2:3]) \
        or any("inventroy" in s for s in model.seen), "the wrong-path result never reached the model"
    assert out["gate"]["verdict"] == "BLOCKED", out["gate"]
    assert out["tests"]["status"] == "PASSED", out["tests"]
    report = open(out["report_file"], encoding="utf-8").read()
    assert "=== TRIAGE + FIX: inventory.py ===" in report and "=== MERGE GATE ===" in report
    assert not out["fallback_used"], "the agent saved the report itself, no fallback expected"
    assert "BLOCKED" in out["answer"]
    print("ALL CHECKS PASSED")
