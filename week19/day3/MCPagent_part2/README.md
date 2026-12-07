# Agentic Dev Assistant (Part 1 + Part 2)

A Streamlit app that uses **smolagents + MCP** to review a Python repo, propose concrete
fixes, run the tests, and decide if the changes are **ready to merge**.

## Part 2 in one paragraph

Part 1 reviewed code with my `lint_fix` server. Part 2 adds a second server of my own,
**`quality_gate`**, which runs the repo's tests and makes the merge decision
(**READY / NEEDS WORK / BLOCKED** + risk score + actions + commit message). The agent now
**plans the run itself**: it works in small steps, looks at each result and picks the next
tool (Part 1 gave it a fixed script to copy). It re-plans when a call fails, and the client
normalizes the result so the UI always gets the same fields.

## How it works

Four MCP servers, one agent loop:

| Server | Type | Tools the agent gets |
|---|---|---|
| `mcp-server-git` | external | `git_status`, `git_diff_unstaged`, `git_diff_staged`, `git_log` (read-only) |
| `@modelcontextprotocol/server-filesystem` | external | `write_file`, `read_text_file`, `list_directory` (reports folder only) |
| `mcp_servers/lint_fix_server.py` | mine (Part 1) | `triage_diff`, `triage_and_fix_file` |
| `mcp_servers/quality_gate_server.py` | **mine (Part 2)** | `run_tests`, `merge_readiness` |

A typical "Merge gate" run, as the agent plans it:

```
git_status -> git_diff_unstaged (empty? -> git_diff_staged -> empty? -> full scan)
  -> triage_diff -> triage_and_fix_file (each changed .py file)
  -> run_tests -> merge_readiness -> write_file (report) -> final answer
```

## My Part 2 server: `quality_gate_server.py`

| Tool | Input | Output |
|---|---|---|
| `run_tests` | `repo_path`, `timeout_seconds` | Status (PASSED / FAILED / ERROR / TIMEOUT / NO_TESTS), counts, failing test names, end of the output. Uses pytest if installed, else unittest. Runs in a subprocess with a timeout. |
| `merge_readiness` | `lint_report`, `test_report`, `diff` | Verdict, risk score 0-100 with reasons, actions before merging (most important first), suggested conventional commit message |

The decision rules are in one dict at the top of the file (`RISK_POINTS`, `BLOCKER_CATEGORIES`,
`TEST_RISK`): a hardcoded secret, a leftover `breakpoint()` or failing tests **block** the merge;
FIXABLE issues or a score of 30+ mean **needs work**; otherwise **ready**.
Both tools end their text with a JSON line (`TESTS_JSON` / `GATE_JSON`) so the client can read the
result exactly.

## What the client does (agent/orchestrator.py)

- **Discovery** - starts each server separately, lists all its tools, and gives the agent only the
  allowed ones. Git write tools (`git_commit`, `git_reset`, `git_checkout`...) are never given to the agent.
  A server that fails to start is reported instead of crashing the app.
- **Planning** - `CodeAgent` with a planning prompt: the goal, the tools, a plan to *adapt*, and rules
  for errors (fix the path, try the next option, never repeat a failing call). Optional plan steps with
  `PLANNING_INTERVAL`.
- **Observability** - every tool call, its (shortened) inputs and result go to `logs/agent.log` and to a
  live trace in the UI. Server messages go to `logs/servers.log`.
- **Output normalization** - after the run, the verdict, test results and report are rebuilt from the
  real tool results (saved in `reports/merge_gate.json`). If a small model forgets to save the report
  or the gate section, the client completes it from those results - it never invents anything.
- **Secrets** - the server subprocesses do not receive `GROQ_API_KEY` (Part 1 passed the whole environment).

## Setup

1. Install Node.js, Python 3.10+, and `uv`:
   ```
   pip install uv
   ```
2. Install dependencies:
   ```
   pip install -r requirements.txt
   ```
3. Configure `.env` (see `.env.example`):
   ```
   # Local (Ollama)
   MODEL=ollama/qwen2.5-coder:7b
   OLLAMA_BASE_URL=http://localhost:11434

   # or Cloud (Groq)
   MODEL=groq/llama-3.3-70b-versatile
   GROQ_API_KEY=your_key_here

   REPO_DIR=/path/to/repo/to/analyze
   ```
4. Run:
   ```
   streamlit run app.py
   ```

A 7B local model sometimes skips a step or writes a wrong call; the error handling and the output
normalization cover most of that. Groq's Llama 3.3 70B plans more reliably.

## Modes

- **Merge gate (Part 2)** - review the changes, run the tests, decide, save the report
- **Diff mode** - lint only files with uncommitted changes
- **Full scan** - lint every .py file, run the tests, decide

## What the linter catches (Part 1)

| Severity | Checks |
|---|---|
| **FIXABLE** | mutable defaults, bare/empty except, builtin shadowing (param + var) |
| **REFACTOR** | long functions, too many params, high complexity, deep nesting |
| **WARNING** | dead imports, hardcoded paths, missing type hints, no docstring, stub functions |

Diff mode also checks: debug prints, TODOs, hardcoded secrets, long lines, leftover breakpoints, commented-out code.

## Features

- **Merge gate card** - verdict, risk score, tests, actions, commit message, servers and tool calls used
- **Live trace** - every tool call appears while the agent works
- **Apply Fix** - click a button to patch FIXABLE issues directly in the source file
- **Filters** - show/hide by severity, hide clean files, sort by issue count
- **History** - every scan is saved with its verdict; browse past reports

## Project structure

```
MCPagent_part2/
├── app.py                       <- Streamlit UI entry point
├── agent/orchestrator.py        <- discovery, LLM config, planning prompt, logging, normalization
├── mcp_servers/
│   ├── lint_fix_server.py       <- Part 1 server (triage_diff + triage_and_fix_file)
│   └── quality_gate_server.py   <- Part 2 server (run_tests + merge_readiness)
├── ui/report_renderer.py        <- renders the lint report
├── ui/gate_card.py              <- renders the merge decision (Part 2)
├── utils/fix_applier.py         <- applies FIXABLE patches to source files
├── tests/test_tools.py          <- 33 tests for the lint server
├── tests/test_quality_gate.py   <- 13 tests for the quality gate server
├── tests/test_agent_flow.py     <- end-to-end run with the 4 real servers (no LLM needed)
```

## Running tests

```
python tests/test_tools.py           # lint server (Part 1)
python tests/test_quality_gate.py    # quality gate server (Part 2)
python tests/test_agent_flow.py      # whole loop, 4 real servers, scripted model instead of an LLM
```

`test_agent_flow.py` builds a throw-away git repo with a hardcoded secret, runs the real agent loop with
a scripted model (including one wrong file path on purpose, to check recovery), and checks that the
verdict is BLOCKED and the report is saved.

## Test scenarios with a real LLM

| Scenario | Expected |
|---|---|
| Uncommitted change with `API_KEY = "..."` | BLOCKED, first action: move the secret to an env var |
| Change that breaks a test | BLOCKED, failing test named in the actions |
| Clean small change, tests pass | READY + commit message |
| Nothing changed (clean repo) | agent tries unstaged -> staged -> full scan, and says so |
| Repo without tests | NO_TESTS, extra risk, action "add tests" |
