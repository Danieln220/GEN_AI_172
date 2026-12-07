"""
orchestrator.py  (Part 2)
-------------------------
The brain of the Dev Assistant, built on smolagents + MCP.

Part 2 changes compared with Part 1:
  - FOUR MCP servers: Git + Filesystem (external) + lint_fix + quality_gate (mine).
  - The LLM PLANS the run itself. Part 1 gave it an exact script to copy; now it gets
    the goal, the tools and decision rules, works in small steps, looks at every
    intermediate result and decides the next call (and re-plans when something fails).
  - Discovery per server, with an allow-list: the agent only gets READ-ONLY git tools
    (no git_commit / git_reset / git_checkout...), so it can never change the repo.
  - Every tool call is logged (inputs/outputs shortened) to logs/agent.log.
  - Output normalization: the merge decision, test results and report are rebuilt from
    the REAL tool results after the run, so the UI always gets the same fields, even if
    a small model forgets a step.
  - Secrets stay in this process: the server subprocesses do NOT receive GROQ_API_KEY.

LLM backend (set MODEL in .env):
  Groq (cloud):   MODEL=groq/llama-3.3-70b-versatile   + GROQ_API_KEY
  Ollama (local): MODEL=ollama/qwen2.5-coder:7b        + OLLAMA_BASE_URL (no key)
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from typing import Any

from dotenv import load_dotenv
from mcp import StdioServerParameters
from mcp.client.stdio import get_default_environment
from smolagents import CodeAgent, LiteLLMModel, MCPClient
from smolagents.memory import ActionStep, PlanningStep

# ---------------------------------------------------------------------------
# Config (env-based) - never hard-code secrets.
# ---------------------------------------------------------------------------
load_dotenv()
MODEL = os.environ.get("MODEL", os.environ.get("GROQ_MODEL", "groq/llama-3.3-70b-versatile"))
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
# Ollama's default context window (2048 tokens) is far too small for an agent prompt
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "16384"))
MAX_STEPS = int(os.environ.get("MAX_STEPS", "12"))
PLANNING_INTERVAL = int(os.environ.get("PLANNING_INTERVAL", "0")) or None  # e.g. 3 = plan every 3 steps
TEST_TIMEOUT = int(os.environ.get("TEST_TIMEOUT", "120"))

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SERVERS_DIR = os.path.join(PROJECT_DIR, "mcp_servers")
LOG_DIR = os.path.join(PROJECT_DIR, "logs")


def is_ollama(model_id: str = MODEL) -> bool:
    return model_id.startswith(("ollama/", "ollama_chat/"))


def _resolve_repo_dir(configured: str) -> str:
    """Return the git root for a given path.

    mcp-server-git requires the path to be the root of a git repo (where .git
    lives). If the user points REPO_DIR at a subdirectory, walk up to find the
    actual root automatically.
    """
    start = os.path.abspath(configured) if configured.strip() else os.path.abspath(".")
    try:
        result = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                                cwd=start, capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return start


# The git repo the assistant will analyze.
REPO_DIR = _resolve_repo_dir(os.environ.get("REPO_DIR", "."))
# Folder the Filesystem server is allowed to write reports into.
WORK_DIR = os.path.abspath(os.environ.get("SCOUT_WORK_DIR", os.path.join(PROJECT_DIR, "reports")))
REPORT_NAME = "code_review.txt"
GATE_NAME = "merge_gate.json"

# Tools the agent may use, per server. Everything else a server offers is discovered and
# logged, but NOT given to the LLM (smaller prompt + no write access to git).
ALLOWED_TOOLS = {
    "git": ["git_status", "git_diff_unstaged", "git_diff_staged", "git_log"],
    "filesystem": ["write_file", "read_text_file", "list_directory"],
    "lint_fix": ["triage_diff", "triage_and_fix_file"],
    "quality_gate": ["run_tests", "merge_readiness"],
}

# ---------------------------------------------------------------------------
# Observability: console + logs/agent.log
# ---------------------------------------------------------------------------
os.makedirs(LOG_DIR, exist_ok=True)
log = logging.getLogger("scout")
if not log.handlers:
    log.setLevel(logging.INFO)
    log.propagate = False  # avoid double lines in Jupyter/Colab
    _fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%H:%M:%S")
    for _h in (logging.StreamHandler(sys.stdout),
               logging.FileHandler(os.path.join(LOG_DIR, "agent.log"), encoding="utf-8")):
        _h.setFormatter(_fmt)
        log.addHandler(_h)


def short(value: Any, limit: int = 160) -> str:
    """Shorten long values for the log: a 5000-char diff becomes '<text, 5000 chars: ...>'."""
    if isinstance(value, str) and len(value) > limit:
        return f"<text, {len(value)} chars: {value[:60]!r}...>"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}={short(v, 90)}" for k, v in value.items()) + "}"
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "..."


# ---------------------------------------------------------------------------
# LLM backend
# ---------------------------------------------------------------------------
def build_model() -> LiteLLMModel:
    if is_ollama():
        log.info("LLM: local Ollama model %s (%s, num_ctx=%d)", MODEL, OLLAMA_BASE_URL, OLLAMA_NUM_CTX)
        return LiteLLMModel(model_id=MODEL, api_base=OLLAMA_BASE_URL, num_ctx=OLLAMA_NUM_CTX, temperature=0.1)
    if not os.environ.get("GROQ_API_KEY"):
        raise ValueError("GROQ_API_KEY is required when not using an Ollama model. "
                         "Set it in .env or switch to MODEL=ollama/<model-name>.")
    log.info("LLM: cloud model %s", MODEL)
    # num_retries: LiteLLM waits and retries on rate limits (429) and short network errors
    return LiteLLMModel(model_id=MODEL, temperature=0.1, num_retries=3)


# ---------------------------------------------------------------------------
# MCP servers
# ---------------------------------------------------------------------------
def child_env() -> dict:
    """Environment for the server subprocesses: MCP's safe default (PATH, HOME, APPDATA on
    Windows...) + proxy/certificate settings. API keys are NOT passed to the servers."""
    env = get_default_environment()
    for key in ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
                "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "NODE_USE_ENV_PROXY"]:
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def route_server_stderr_to_file():
    """Send the servers' stderr to logs/servers.log.
    The MCP client gives every server the stderr that existed when `mcp` was imported. In
    Jupyter/Colab that is the notebook output, which has no real file descriptor, so servers
    fail to start ('fileno'). A real file works everywhere and keeps server messages for debugging."""
    import mcp.client.stdio as mcp_stdio
    func = getattr(mcp_stdio.stdio_client, "__wrapped__", None)
    if func is not None and func.__defaults__:
        func.__defaults__ = (open(os.path.join(LOG_DIR, "servers.log"), "a", encoding="utf-8"),)


def server_specs(repo_dir: str) -> dict[str, StdioServerParameters]:
    """How to launch each server. shutil.which finds uvx/npx on Mac, Linux and Windows (npx.cmd)."""
    os.makedirs(WORK_DIR, exist_ok=True)
    env = child_env()
    return {
        # External server #1: Git - reads status, diffs and log of the repo
        "git": StdioServerParameters(command=shutil.which("uvx") or "uvx",
                                     args=["--quiet", "mcp-server-git", "--repository", repo_dir], env=env),
        # External server #2: Filesystem - writes the report into WORK_DIR (and nowhere else)
        "filesystem": StdioServerParameters(command=shutil.which("npx") or "npx",
                                            args=["-y", "@modelcontextprotocol/server-filesystem", WORK_DIR],
                                            env=env),
        # My server (Part 1): lint + fix proposals
        "lint_fix": StdioServerParameters(command=sys.executable,
                                          args=[os.path.join(SERVERS_DIR, "lint_fix_server.py")], env=env),
        # My server (Part 2): tests + merge decision
        "quality_gate": StdioServerParameters(command=sys.executable,
                                              args=[os.path.join(SERVERS_DIR, "quality_gate_server.py")],
                                              env=env),
    }


def _record_calls(tool, server: str, records: list, on_event=None):
    """Wrap tool.forward so every call is logged and its full output kept for normalization."""
    original = tool.forward

    def recorded(*args, **kwargs):
        start = time.time()
        log.info("[call] %s.%s(%s)", server, tool.name, short(kwargs, 300))
        try:
            output = original(*args, **kwargs)
        except Exception as e:
            log.warning("[error] %s.%s -> %s", server, tool.name, short(str(e), 300))
            records.append({"tool": tool.name, "server": server, "args": kwargs, "error": str(e)})
            if on_event:
                on_event({"type": "call", "tool": tool.name, "server": server,
                          "args": short(kwargs, 200), "result": None, "error": str(e)[:300]})
            raise
        text = output if isinstance(output, str) else json.dumps(output, default=str)
        failed = text.lstrip().startswith("Error executing tool")
        log.log(logging.WARNING if failed else logging.INFO, "[result] %s (%.1fs) -> %s",
                tool.name, time.time() - start, short(text, 300))
        records.append({"tool": tool.name, "server": server, "args": kwargs, "output": text})
        if on_event:
            on_event({"type": "call", "tool": tool.name, "server": server, "args": short(kwargs, 200),
                      "result": short(text, 400), "error": text[:300] if failed else None})
        return output

    tool.forward = recorded


def connect_servers(stack: ExitStack, repo_dir: str, records: list, on_event=None) -> tuple[list, dict]:
    """Start every server, discover its tools, keep the allowed ones.
    A server that fails to start is skipped with a warning instead of crashing the run."""
    route_server_stderr_to_file()
    tools, catalog = [], {}
    for name, params in server_specs(repo_dir).items():
        try:
            discovered = stack.enter_context(MCPClient(params, structured_output=False))
        except Exception as e:
            log.error("[discovery] server '%s' failed to start: %s (see logs/servers.log)", name, short(str(e), 200))
            catalog[name] = {"status": "failed", "error": str(e)[:200], "tools": []}
            continue
        allowed = [t for t in discovered if t.name in ALLOWED_TOOLS[name]]
        for tool in allowed:
            # The MCP->smolagents adapter drops the schema's "required" list; mark args optional so
            # smolagents doesn't reject calls that skip optional args. The server still validates.
            for spec in tool.inputs.values():
                spec["nullable"] = True
            _record_calls(tool, name, records, on_event)
        log.info("[discovery] %s: %d tools %s -> agent gets %s", name, len(discovered),
                 [t.name for t in discovered], [t.name for t in allowed])
        catalog[name] = {"status": "ok", "discovered": [t.name for t in discovered],
                         "tools": [t.name for t in allowed]}
        tools.extend(allowed)
    return tools, catalog


# ---------------------------------------------------------------------------
# Planning prompt
# ---------------------------------------------------------------------------
STEPS = {
    "gate": [
        "Find the changes: call git_status, then git_diff_unstaged. If that diff is empty, try "
        "git_diff_staged. If both are empty there is nothing to merge: lint every .py file instead "
        "(use glob) and say so in the final answer.",
        "Lint: call triage_diff on the diff, then triage_and_fix_file(filepath=REPO_PATH + '/' + path) for "
        "every changed .py file that still exists (check with os.path.exists). Keep ALL lint text in one "
        "variable, e.g. lint_text.",
        "Tests: call run_tests(repo_path=REPO_PATH). If the status is NO_TESTS, ERROR or TIMEOUT, continue "
        "and mention it at the end.",
        "Decide: gate = merge_readiness(lint_report=lint_text, test_report=test_text, diff=diff).",
        "Save: write_file(path=REPORT_FILE, content=lint_text + '\\n\\n' + gate).",
        "Finish: final_answer('<verdict> - <one sentence why>. Report saved to ' + REPORT_FILE).",
    ],
    "diff": [
        "Find the changes: git_diff_unstaged; if it is empty, git_diff_staged. If both are empty, say so and finish.",
        "Lint: triage_diff on the diff, then triage_and_fix_file(filepath=REPO_PATH + '/' + path) for every "
        "changed .py file that still exists. Keep ALL lint text in one variable.",
        "Save: write_file(path=REPORT_FILE, content=lint_text).",
        "Finish: final_answer('<short summary>. Report saved to ' + REPORT_FILE). Do not run tests.",
    ],
    "full": [
        "List every .py file: glob.glob(REPO_PATH + '/**/*.py', recursive=True), skipping .venv/venv folders.",
        "Lint: triage_and_fix_file(filepath=path) for each file. Keep ALL lint text in one variable.",
        "Tests: run_tests(repo_path=REPO_PATH).",
        "Decide: gate = merge_readiness(lint_report=lint_text, test_report=test_text, diff='').",
        "Save: write_file(path=REPORT_FILE, content=lint_text + '\\n\\n' + gate).",
        "Finish: final_answer('<verdict> - <one sentence why>. Report saved to ' + REPORT_FILE).",
    ],
}


def agent_instructions(mode: str) -> str:
    steps = "\n".join(f"{i}. {s}" for i, s in enumerate(STEPS[mode], 1))
    return f"""You are a release assistant for a Python git repository.
These Python variables are already defined: REPO_PATH (the repo root) and REPORT_FILE (where to save the report).

Tools are Python functions. EVERY tool returns a plain STRING - never index a result with ['key'].
- git (read-only): git_status(repo_path), git_diff_unstaged(repo_path), git_diff_staged(repo_path), git_log(repo_path)
- lint_fix: triage_diff(diff), triage_and_fix_file(filepath)
- quality_gate: run_tests(repo_path), merge_readiness(lint_report, test_report, diff)
- filesystem: write_file(path, content), list_directory(path)   (only inside the reports folder)

Work in SMALL steps: each step is one short code block that calls one or two tools and print()s what you
need to see. Read the printed result, then decide the next step. Variables you create stay available.

Plan to follow (adapt it to what you see):
{steps}

Rules:
- If a tool fails or returns an error text: print it, find the cause (wrong path -> check the git_status
  output or os.path.exists; empty diff -> next option above), change the call and continue.
- Never repeat a call that failed with the same arguments. Never invent tool results.
- Every answer must end with a code block. Call final_answer() inside code, never as plain text.
"""


# ---------------------------------------------------------------------------
# Output normalization
# ---------------------------------------------------------------------------
def _last_output(records: list, tool: str) -> str | None:
    for r in reversed(records):
        if r["tool"] == tool and r.get("output") and not r["output"].lstrip().startswith("Error executing tool"):
            return r["output"]
    return None


def _json_line(text: str | None, prefix: str) -> dict | None:
    m = re.search(prefix + r": (\{.*\})", text or "")
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def normalize(records: list, answer: Any, report_file: str, started: float, mode: str) -> dict:
    """Rebuild the outcome from the real tool results, so the UI always gets the same fields.
    If the agent forgot to save the report (or the merge-gate part), it is completed here."""
    gate_text = _last_output(records, "merge_readiness")
    gate = _json_line(gate_text, "GATE_JSON")
    tests = _json_line(_last_output(records, "run_tests"), "TESTS_JSON")

    # lint text: latest result per file (the agent may have called a tool twice)
    lint_parts: dict[str, str] = {}
    for r in records:
        if (r.get("output") and r["tool"] in ("triage_diff", "triage_and_fix_file")
                and not r["output"].startswith("File not found")):
            key = r["tool"] + ":" + str(r["args"].get("filepath", ""))
            lint_parts[key] = r["output"]
    lint_text = "\n\n".join(lint_parts.values())

    report_ok = os.path.isfile(report_file) and os.path.getmtime(report_file) >= started - 1
    fallback_used = False
    if not report_ok and lint_text:
        content = lint_text + (("\n\n" + gate_text) if gate_text else "")
        with open(report_file, "w", encoding="utf-8") as fh:
            fh.write(content)
        fallback_used = True
        log.warning("Agent did not save the report -> written from the recorded tool results.")
    elif report_ok and gate_text:
        current = open(report_file, encoding="utf-8").read()
        if "=== MERGE GATE ===" not in current:
            with open(report_file, "a", encoding="utf-8") as fh:
                fh.write("\n\n" + gate_text)
            fallback_used = True
            log.warning("Report had no merge-gate section -> appended from the tool result.")

    if mode in ("gate", "full") and gate is None:
        log.warning("merge_readiness was not called -> no merge decision for this run.")

    outcome = {
        "mode": mode,
        "answer": str(answer) if answer is not None else "",
        "gate": gate,
        "tests": tests,
        "report_file": report_file if os.path.isfile(report_file) and (report_ok or fallback_used) else None,
        "fallback_used": fallback_used,
        "tools_used": [r["tool"] for r in records],
        "tool_errors": [f"{r['tool']}: {r.get('error') or r['output'][:150]}" for r in records
                        if r.get("error") or r.get("output", "").lstrip().startswith("Error executing tool")],
    }
    with open(os.path.join(WORK_DIR, GATE_NAME), "w", encoding="utf-8") as fh:
        json.dump(outcome, fh, indent=2)
    return outcome


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def run_review(goal: str, mode: str = "gate", repo_dir: str | None = None, on_event=None, model=None) -> dict:
    """Connect to all servers, let the agent plan and run, return the normalized outcome.

    mode:     "gate" - review the current changes, run the tests and decide if they can be merged (Part 2)
              "diff" - lint only the files with uncommitted changes (Part 1)
              "full" - lint every .py file, run tests and decide (Part 1 + gate)
    repo_dir: override REPO_DIR from .env (UI repo selector).
    """
    if mode not in STEPS:
        raise ValueError(f"Unknown mode '{mode}'. Use one of: {list(STEPS)}")
    model = model or build_model()
    repo = _resolve_repo_dir(repo_dir if repo_dir else REPO_DIR).replace("\\", "/")
    report_file = os.path.join(WORK_DIR, REPORT_NAME).replace("\\", "/")
    records: list = []
    started = time.time()
    log.info("=== New run | mode=%s | repo=%s ===", mode, repo)

    with ExitStack() as stack:
        tools, catalog = connect_servers(stack, repo, records, on_event)
        if not any(t.name == "triage_and_fix_file" for t in tools):
            raise RuntimeError("The lint_fix server did not start - see logs/servers.log")

        def step_callback(step, agent=None):
            if isinstance(step, PlanningStep):
                log.info("[plan] %s", short(step.plan, 500))
                if on_event:
                    on_event({"type": "plan", "text": step.plan})
            elif isinstance(step, ActionStep) and step.error:
                log.warning("[step %s] error -> %s", step.step_number, short(str(step.error), 300))
                if on_event:
                    on_event({"type": "step_error", "step": step.step_number, "error": str(step.error)[:400]})

        agent = CodeAgent(
            tools=tools,
            model=model,
            instructions=agent_instructions(mode),
            max_steps=MAX_STEPS,
            planning_interval=PLANNING_INTERVAL,
            additional_authorized_imports=["os", "os.path", "posixpath", "ntpath", "glob", "pathlib",
                                           "fnmatch", "json", "re"],
            step_callbacks={ActionStep: step_callback, PlanningStep: step_callback},
        )
        try:
            answer = agent.run(goal, additional_args={"REPO_PATH": repo, "REPORT_FILE": report_file})
        except Exception as e:
            log.error("Agent run failed: %s", short(str(e), 300))
            answer = f"Agent stopped with an error: {e}"

    outcome = normalize(records, answer, report_file, started, mode)
    outcome.update({"repo": repo, "catalog": catalog, "seconds": round(time.time() - started, 1)})
    verdict = (outcome["gate"] or {}).get("verdict", "-")
    log.info("=== Done in %ss | verdict=%s | tools=%s ===", outcome["seconds"], verdict, outcome["tools_used"])
    return outcome


def run_goal(goal, mode: str = "gate", repo_dir: str | None = None):
    """Part 1 compatible entry point: returns the agent's final answer (a string)."""
    return run_review(goal, mode=mode, repo_dir=repo_dir)["answer"]
