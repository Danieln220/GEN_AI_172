"""
gate_card.py  (Part 2)
----------------------
Shows the normalized result of a run (from orchestrator.run_review) in Streamlit:
the merge verdict, risk score, test results, actions and the suggested commit message,
plus which servers/tools were discovered and used.
"""

import streamlit as st

_VERDICT_STYLE = {
    "READY": ("success", "✅"),
    "NEEDS WORK": ("warning", "🛠️"),
    "BLOCKED": ("error", "⛔"),
}


def render_gate(outcome: dict) -> None:
    gate, tests = outcome.get("gate"), outcome.get("tests")

    if gate:
        kind, icon = _VERDICT_STYLE.get(gate["verdict"], ("info", "ℹ️"))
        getattr(st, kind)(f"### {icon} Merge gate: {gate['verdict']}")

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Risk score", f"{gate['risk_score']}/100")
        c2.metric("Tests", gate.get("tests_status", "-"))
        c3.metric("Files changed", len(gate.get("files_changed", [])))
        c4.metric("Lines", f"+{gate.get('lines_added', 0)} / -{gate.get('lines_removed', 0)}")

        if gate.get("blockers"):
            st.error("**Blockers:** " + ", ".join(gate["blockers"]))

        st.markdown("**Actions before merging**")
        for i, action in enumerate(gate.get("actions", []), 1):
            st.markdown(f"{i}. {action}")

        st.markdown("**Suggested commit message**")
        st.code(gate.get("commit_message", ""), language=None)

        with st.expander("Why this score"):
            for reason in gate.get("reasons", []) or ["no issues found"]:
                st.markdown(f"- {reason}")
    elif outcome.get("mode") in ("gate", "full"):
        st.warning("The agent did not reach the merge decision this time. See the agent trace below.")

    if tests:
        with st.expander(f"Test run: {tests['status']}  ({tests.get('runner') or 'no runner'})"):
            st.write(f"Passed: {tests['passed']}  ·  Failed: {tests['failed']}  ·  "
                     f"Errors: {tests['errors']}  ·  Skipped: {tests['skipped']}")
            for name in tests.get("failing_tests", []):
                st.markdown(f"- `{name}`")

    with st.expander("Servers, tools and run details"):
        st.caption(f"Repo: {outcome.get('repo', '-')}  ·  run time: {outcome.get('seconds', '-')} s")
        for server, info in outcome.get("catalog", {}).items():
            if info["status"] == "ok":
                st.markdown(f"**{server}** - agent tools: `{', '.join(info['tools'])}` "
                            f"(discovered {len(info['discovered'])})")
            else:
                st.markdown(f"**{server}** - failed to start: {info.get('error', '')}")
        st.markdown("**Tool calls in order:** " + (" → ".join(outcome.get("tools_used", [])) or "none"))
        if outcome.get("tool_errors"):
            st.markdown("**Tool errors the agent had to handle:**")
            for err in outcome["tool_errors"]:
                st.caption(err)
        if outcome.get("fallback_used"):
            st.caption("The report was completed from the recorded tool results (the agent skipped that step).")
