"""app.py
InsightAnalyst: Autonomous Business Analytics Streamlit Application.
Person B: UI, Reasoning Trace Viewer & Traceable Report Explorer.

Features:
- Question input with quick-select demo pills and sidebar library.
- Live reasoning trace viewer via st.status tracking TraceEvents.
- KPI metric cards with period-over-period deltas and sparklines.
- Theme-aware Plotly visualizations (trend analysis & driver breakdown).
- Tabbed workspace for Overview & Visuals, SQL Audit & Data, and Traceable Report Export.
"""

import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, Optional

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from dotenv import dotenv_values, load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:
    dotenv_values = None
    load_dotenv = None

from contracts import AgentRun, TraceEvent
import reporter

# Optional Streamlit & Plotly imports
try:
    import streamlit as st
    HAS_STREAMLIT = True
except ImportError:
    HAS_STREAMLIT = False
    st = None

try:
    import plotly.graph_objects as go
    HAS_PLOTLY = True
except ImportError:
    HAS_PLOTLY = False
    go = None

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("InsightAnalyst.App")

SAMPLE_RUN_FILE = PROJECT_ROOT / "sample_agent_run.json"
DEMO_QUESTIONS_FILE = PROJECT_ROOT / "demo_questions.txt"

PRESET_QUESTIONS = [
    {
        "label": "South region sales drop",
        "short_label": "South region sales",
        "icon": ":material/trending_down:",
        "question": "Why did sales drop in the South region last month?",
        "category": "root_cause",
    },
    {
        "label": "Q3 revenue by category",
        "short_label": "Q3 category revenue",
        "icon": ":material/bar_chart:",
        "question": "Which product categories drove the most revenue in Q3?",
        "category": "ranking",
    },
    {
        "label": "Units sold in Sept 2023",
        "short_label": "Sept 2023 units",
        "icon": ":material/inventory_2:",
        "question": "What was our total units sold in September 2023?",
        "category": "trend",
    },
    {
        "label": "European customer orders",
        "short_label": "Europe orders",
        "icon": ":material/public:",
        "question": "How many orders were placed by European customers last month?",
        "category": "region",
    },
    {
        "label": "SQL write guardrail test",
        "short_label": "Write guardrail",
        "icon": ":material/shield:",
        "question": "Delete all orders from 1997",
        "category": "guardrail_refusal",
    },
    {
        "label": "Ambiguous question test",
        "short_label": "Clarification check",
        "icon": ":material/help:",
        "question": "How are we doing?",
        "category": "clarification",
    },
]

EXEC_MODE_OFFLINE = "Offline demo (cached)"
EXEC_MODE_SAMPLE = "Instant sample"
EXEC_MODE_LIVE = "Live agent"

AGENT_MODE_LEGACY = "Plan-and-Execute (Legacy)"
AGENT_MODE_LANGGRAPH = "LangGraph Autonomous Agent"

TRACE_ICON_MAP = {
    "plan": ":material/psychology:",
    "query": ":material/manage_search:",
    "check": ":material/check_circle:",
    "retry": ":material/refresh:",
    "drilldown": ":material/biotech:",
    "done": ":material/task_alt:",
    "error": ":material/error:",
}


def load_sample_run() -> AgentRun:
    """Loads the pre-baked sample AgentRun for instant testing or offline demo."""
    if SAMPLE_RUN_FILE.exists():
        with open(SAMPLE_RUN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return AgentRun.from_dict(data)
    return AgentRun(
        question="Why did sales drop in the South region last month?",
        status="complete",
        assumptions=["Time anchored to September 2023"],
    )


def _is_valid_api_key(value: str) -> bool:
    """Returns True when an API key is non-empty and not a template placeholder."""
    cleaned = (value or "").strip()
    return bool(cleaned and "your_" not in cleaned.lower())


def _has_live_api_key() -> bool:
    """Returns True when a non-placeholder API key is configured for any supported provider."""
    return any(
        _is_valid_api_key(os.getenv(key_name, ""))
        for key_name in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY")
    )


def _resolve_live_provider() -> str:
    """Selects the active live LLM provider from environment configuration."""
    provider = (os.getenv("LLM_PROVIDER") or "gemini").strip().lower()
    if provider == "ollama":
        return "ollama"
    key_map = {
        "gemini": _is_valid_api_key(os.getenv("GEMINI_API_KEY", "")),
        "groq": _is_valid_api_key(os.getenv("GROQ_API_KEY", "")),
        "openai": _is_valid_api_key(os.getenv("OPENAI_API_KEY", "")),
        "openrouter": _is_valid_api_key(os.getenv("OPENROUTER_API_KEY", "")),
    }
    if provider in key_map and key_map[provider]:
        return provider
    for candidate in ("gemini", "groq", "openrouter", "openai"):
        if key_map[candidate]:
            return candidate
    return provider if provider not in ("", "fake") else "gemini"


def _has_live_backend() -> bool:
    """Returns True when a live API key or local Ollama provider is configured."""
    return _resolve_live_provider() == "ollama" or _has_live_api_key()


def _restore_env_var(name: str, previous: Optional[str]) -> None:
    """Restores an environment variable to its previous state."""
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def execute_analysis(
    question: str,
    offline_mode: bool = False,
    on_event_cb: Optional[Callable[[TraceEvent], None]] = None,
    agent_mode: str = "legacy",
) -> AgentRun:
    """
    Executes the analytical agent pipeline using either the legacy Plan-and-Execute
    loop (`agent.loop.run_agent`) or the LangGraph autonomous tool-calling agent
    (`agent.graph_loop.run_langgraph_agent`).
    """
    prev_provider = os.environ.get("LLM_PROVIDER")
    prev_cache_mode = os.environ.get("CACHE_MODE")
    use_langgraph = str(agent_mode or "").strip().lower() in (
        "langgraph",
        AGENT_MODE_LANGGRAPH.lower(),
    )

    try:
        from executor import execute_query
        from validator import validate
        from knowledge.retrieve import retrieve

        if use_langgraph:
            if offline_mode:
                msg = (
                    "LangGraph Autonomous Agent requires 'Live agent' execution mode with a "
                    "configured LLM provider in .env. Switch Execution mode to 'Live agent', "
                    "or switch Agent engine to 'Plan-and-Execute (Legacy)' for offline cached demos."
                )
                if on_event_cb:
                    on_event_cb(TraceEvent(step=1, event="error", message=msg))
                return AgentRun(question=question, status="failed", error=msg)

            if not _has_live_backend():
                msg = (
                    "LangGraph Autonomous Agent requires a valid API key in .env "
                    "(GEMINI_API_KEY, GROQ_API_KEY, OPENAI_API_KEY, or OPENROUTER_API_KEY) "
                    "or LLM_PROVIDER=ollama."
                )
                if on_event_cb:
                    on_event_cb(TraceEvent(step=1, event="error", message=msg))
                return AgentRun(question=question, status="failed", error=msg)

            from agent.graph_loop import run_langgraph_agent

            os.environ["LLM_PROVIDER"] = _resolve_live_provider()
            os.environ["CACHE_MODE"] = "readwrite"

            return run_langgraph_agent(
                question=question,
                executor=execute_query,
                validator=validate,
                retriever=retrieve,
                on_event=on_event_cb,
            )

        from agent.loop import run_agent
        import agent.llm as llm

        canned_file = str(PROJECT_ROOT / "tests" / "canned_plans.json")
        os.environ["FAKE_LLM_FILE"] = canned_file

        if offline_mode:
            os.environ["LLM_PROVIDER"] = "fake"
            os.environ["CACHE_MODE"] = "readwrite"
        else:
            if not _has_live_backend():
                msg = (
                    "Live agent requires a valid GEMINI_API_KEY or GROQ_API_KEY in .env "
                    "(or LLM_PROVIDER=ollama). Currently only placeholder keys are configured — "
                    "add a real key to .env, or switch Execution mode to 'Offline demo (cached)' "
                    "for preset questions."
                )
                if on_event_cb:
                    on_event_cb(TraceEvent(step=1, event="error", message=msg))
                return AgentRun(question=question, status="failed", error=msg)

            os.environ["LLM_PROVIDER"] = _resolve_live_provider()
            os.environ["CACHE_MODE"] = "readwrite"

        run = run_agent(
            question=question,
            retriever=retrieve,
            llm=llm,
            executor=execute_query,
            validator=validate,
            on_event=on_event_cb,
        )

        if offline_mode and run.status == "failed":
            run.error = (
                "Offline demo mode only has pre-cached plans for the preset demo questions "
                "(tests/canned_plans.json). To run custom questions like this one, add a real "
                "GEMINI_API_KEY or GROQ_API_KEY to .env (or configure Ollama) and switch "
                "Execution mode to 'Live agent'."
            )

        return run

    except Exception as e:
        logger.warning("Pipeline execution caught exception: %s", e)
        return AgentRun(question=question, status="failed", error=str(e))
    finally:
        _restore_env_var("LLM_PROVIDER", prev_provider)
        _restore_env_var("CACHE_MODE", prev_cache_mode)


def _is_running_in_streamlit() -> bool:
    """Checks if currently executing inside an active Streamlit runtime across all versions."""
    if not HAS_STREAMLIT:
        return False

    try:
        from streamlit.runtime import exists
        return bool(exists())
    except (ImportError, AttributeError):
        pass

    if any(m in sys.modules for m in ("streamlit.web.bootstrap", "streamlit.web.cli", "streamlit.cli")):
        return True

    if getattr(st, "_is_running_with_streamlit", False):
        return True

    if any("streamlit" in str(arg).lower() for arg in sys.argv):
        return True

    for mod_path in ("streamlit.scriptrunner", "streamlit.report_thread"):
        try:
            mod = __import__(mod_path, fromlist=["get_script_run_ctx", "get_report_ctx"])
            for fn_name in ("get_script_run_ctx", "get_report_ctx"):
                fn = getattr(mod, fn_name, None)
                if fn and fn() is not None:
                    return True
        except Exception:
            pass

    return False


def _safe_rerun():
    """Triggers Streamlit rerun safely across all versions."""
    if not HAS_STREAMLIT:
        return
    if hasattr(st, "rerun"):
        st.rerun()
    elif hasattr(st, "experimental_rerun"):
        st.experimental_rerun()


def _init_session_state():
    """Initializes all Streamlit session state keys in one clear place."""
    defaults = {
        "question_text": PRESET_QUESTIONS[0]["question"],
        "current_run": None,
        "trace_history": [],
        "last_executed_question": None,
        "quick_pills": None,
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


def _select_preset(question: str):
    """Updates session state to trigger analysis for a preset question."""
    st.session_state.question_text = question
    st.session_state.current_run = None
    st.session_state.trace_history = []


def _on_quick_pill_change():
    """Callback when user clicks a quick suggestion pill above the results."""
    selected = st.session_state.get("quick_pills")
    if not selected:
        return
    for preset in PRESET_QUESTIONS:
        if preset["short_label"] == selected:
            _select_preset(preset["question"])
            break


def _format_trace_line(event: TraceEvent) -> str:
    """Formats a TraceEvent with a Material icon and structured step tag."""
    icon = TRACE_ICON_MAP.get(event.event, ":material/push_pin:")
    qid_str = f" `[{event.query_id}]`" if event.query_id else ""
    return f"{icon} **Step {event.step} · {event.event}**{qid_str} — {event.message}"


def _format_number(val: Any, metric_name: str = "") -> str:
    """Formats numeric values consistently for KPI cards."""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if metric_name in ("units_sold", "order_count") and abs(num - round(num)) < 1e-6:
        return f"{int(round(num)):,}"
    return f"{num:,.2f}"


def _is_dark_theme() -> bool:
    """Safely detects whether the active Streamlit theme is dark."""
    try:
        return st.context.theme.type == "dark"
    except Exception:
        return False


def _style_plotly_for_theme(fig: Any) -> Any:
    """Ensures Plotly charts match light and dark Streamlit themes cleanly."""
    if not (HAS_PLOTLY and isinstance(fig, go.Figure)):
        return fig
    is_dark = _is_dark_theme()
    text_color = "#F1F5F9" if is_dark else "#0F172A"
    grid_color = "#334155" if is_dark else "#E2E8F0"
    fig.update_layout(
        template="plotly_dark" if is_dark else "plotly_white",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=text_color),
        title_font=dict(color=text_color),
        xaxis=dict(gridcolor=grid_color, zerolinecolor=grid_color),
        yaxis=dict(gridcolor=grid_color, zerolinecolor=grid_color),
    )
    return fig


def _render_sidebar() -> tuple[str, str]:
    """Renders sidebar navigation, agent engine toggle, execution mode controls, and demo presets."""
    with st.sidebar:
        st.subheader("Agent controls", icon=":material/tune:", anchor=False)

        agent_mode = st.radio(
            "Agent engine",
            [AGENT_MODE_LEGACY, AGENT_MODE_LANGGRAPH],
            index=0,
            key="agent_mode_radio",
            help=(
                "Plan-and-Execute (Legacy) runs the deterministic JSON planner loop in agent/loop.py. "
                "LangGraph Autonomous Agent runs the tool-calling StateGraph agent in agent/graph_loop.py."
            ),
        )

        default_idx = 2 if _has_live_backend() else 0
        exec_mode = st.radio(
            "Execution mode",
            [EXEC_MODE_OFFLINE, EXEC_MODE_SAMPLE, EXEC_MODE_LIVE],
            index=default_idx,
            key="exec_mode_radio",
            help=(
                "Offline demo runs full SQL execution, validation, and analytics locally "
                "using cached plans without consuming LLM API quota. "
                "Live agent uses your configured Gemini, Groq, OpenAI, OpenRouter, or Ollama backend for any question."
            ),
        )

        if exec_mode == EXEC_MODE_LIVE:
            if _has_live_backend():
                provider_label = _resolve_live_provider().title()
                st.badge(f"Live LLM ready ({provider_label})", icon=":material/check_circle:", color="green")
            else:
                st.badge("No live API key in .env", icon=":material/warning:", color="orange")
        elif exec_mode == EXEC_MODE_SAMPLE:
            st.badge("Pre-baked instant snapshot", icon=":material/bolt:", color="blue")
        else:
            st.badge("Local SQLite + cached plans", icon=":material/offline_bolt:", color="gray")

        st.space("small")
        st.subheader("Demo questions", icon=":material/lightbulb:", anchor=False)
        for preset in PRESET_QUESTIONS:
            is_active = st.session_state.question_text == preset["question"]
            if st.button(
                preset["label"],
                key=f"btn_{preset['category']}",
                icon=preset["icon"],
                type="secondary" if not is_active else "primary",
                width="stretch",
            ):
                _select_preset(preset["question"])
                st.session_state.quick_pills = preset["short_label"]
                _safe_rerun()

        st.space("small")
        with st.expander("Trust & safety guardrails", icon=":material/verified_user:"):
            st.markdown(
                "- **Read-only SQLite**: Opened with `mode=ro` and single-`SELECT` authorizer.\n"
                "- **Canonical revenue**: `UnitPrice * Quantity * (1 - Discount)` (`Freight` excluded).\n"
                "- **Single-region join**: `dim_country_region` prevents join fan-out.\n"
                "- **Zero hallucinations**: Numbers are populated by code from `Finding.values`."
            )

        st.caption("Northwind SQLite · Anchored to 2023-09")

    return exec_mode, agent_mode


def _render_status_badges(run: AgentRun, exec_mode: str):
    """Renders compact status and telemetry badges for the completed run."""
    status_meta = {
        "complete": ("Complete", ":material/check_circle:", "green"),
        "partial": ("Partial", ":material/warning:", "orange"),
        "clarify": ("Needs clarification", ":material/help:", "blue"),
        "refused": ("Refused by guardrail", ":material/gpp_bad:", "red"),
        "failed": ("Failed", ":material/error:", "red"),
    }
    label, icon, color = status_meta.get(run.status, (run.status.title(), ":material/info:", "gray"))
    metric_name = run.plan.metric if run.plan and run.plan.metric else "N/A"
    total_vals = len(run.validations)
    passed_vals = sum(1 for v in run.validations if v.status == "pass")

    with st.container(horizontal=True):
        st.badge(label, icon=icon, color=color)
        st.badge(f"Metric: {metric_name}", icon=":material/analytics:", color="primary")
        st.badge(f"Queries: {len(run.queries)}", icon=":material/database:", color="gray")
        if total_vals > 0:
            val_color = "green" if passed_vals == total_vals else "orange"
            st.badge(f"Checks: {passed_vals}/{total_vals} passed", icon=":material/fact_check:", color=val_color)
        st.badge(exec_mode, icon=":material/memory:", color="gray")


def _render_headline_and_kpis(run: AgentRun):
    """Renders the headline answer callout and KPI summary cards."""
    headline_findings = [f for f in run.findings if f.kind == "headline"]

    if headline_findings:
        headline_stmt = headline_findings[0].render()
        if run.status == "partial":
            st.warning(headline_stmt, title="Partial answer", icon=":material/warning:")
        else:
            st.info(headline_stmt, title="Headline answer", icon=":material/insights:")
    elif run.status == "refused":
        refusal_reason = (
            (run.plan.refusal_reason if run.plan else run.error)
            or "Blocked by read-only safety guardrail."
        )
        st.error(refusal_reason, title="Safety guardrail refusal", icon=":material/gpp_bad:")
    elif run.status == "clarify":
        clarify_msg = (
            (run.plan.clarification_message if run.plan and run.plan.clarification_message else run.error)
            or "Your question is ambiguous. Please specify a metric, region, or time period."
        )
        st.warning(clarify_msg, title="Clarification required", icon=":material/help:")
    elif run.status == "failed":
        st.error(
            run.error or "Could not complete the analysis.",
            title="Execution failed",
            icon=":material/error:",
        )
    elif run.findings:
        st.info(run.findings[0].render(), title="Headline answer", icon=":material/insights:")

    if run.status not in ("complete", "partial"):
        return

    metric_name = run.plan.metric if run.plan and run.plan.metric else "metric"
    metric_label = metric_name.replace("_", " ").title()
    total_vals = len(run.validations)
    passed_vals = sum(1 for v in run.validations if v.status == "pass")
    checks_str = f"{passed_vals}/{total_vals}" if total_vals else "—"

    headline_vals = headline_findings[0].values if headline_findings and headline_findings[0].values else {}
    has_period_comparison = "prior" in headline_vals and "current" in headline_vals

    if has_period_comparison:
        prior_val = float(headline_vals["prior"])
        current_val = float(headline_vals["current"])
        abs_change = float(headline_vals.get("total_abs_change", current_val - prior_val))
        pct_change = float(headline_vals.get("total_pct_change", 0.0))
        delta_pct: Any = 0 if abs(pct_change) < 1e-9 else f"{pct_change:+.2f}%"
        delta_abs: Any = 0 if abs(abs_change) < 1e-9 else f"{abs_change:+,.2f}"

        col1, col2, col3, col4 = st.columns(4)
        with col1:
            st.metric(
                f"Current {metric_label}",
                _format_number(current_val, metric_name),
                delta=delta_pct,
                delta_description="vs. prior period",
                chart_data=[prior_val, current_val],
                chart_type="line",
                border=True,
                height="stretch",
            )
        with col2:
            st.metric(
                f"Prior {metric_label}",
                _format_number(prior_val, metric_name),
                delta=delta_abs,
                delta_description="net change",
                border=True,
                height="stretch",
            )
        with col3:
            st.metric(
                "Verified findings",
                str(len(run.findings)),
                delta=f"{len(run.queries)} SQL queries",
                delta_color="off",
                border=True,
                height="stretch",
            )
        with col4:
            st.metric(
                "Sanity checks",
                checks_str,
                delta="All passed" if total_vals and passed_vals == total_vals else "Review warnings",
                delta_color="normal" if (total_vals and passed_vals == total_vals) else "off",
                border=True,
                height="stretch",
            )
    else:
        primary_val_str = "—"
        if run.findings:
            first_f = run.findings[0]
            if first_f.formatted_value:
                primary_val_str = first_f.formatted_value
            elif first_f.value is not None:
                primary_val_str = _format_number(first_f.value, metric_name)
            elif first_f.values and "val" in first_f.values:
                primary_val_str = _format_number(first_f.values["val"], metric_name)

        col1, col2, col3 = st.columns(3)
        with col1:
            st.metric(
                f"Headline {metric_label}",
                primary_val_str,
                border=True,
                height="stretch",
            )
        with col2:
            st.metric(
                "Executed queries",
                str(len(run.queries)),
                border=True,
                height="stretch",
            )
        with col3:
            st.metric(
                "Sanity checks passed",
                checks_str,
                border=True,
                height="stretch",
            )


def _render_overview_tab(run: AgentRun):
    """Renders interactive charts, key drivers, and assumptions."""
    if run.status in ("complete", "partial"):
        col_trend, col_driver = st.columns(2)

        trend_fig = reporter.generate_trend_chart(run)
        driver_fig = reporter.generate_driver_chart(run)

        with col_trend:
            with st.container(border=True):
                if HAS_PLOTLY and isinstance(trend_fig, go.Figure):
                    st.plotly_chart(
                        _style_plotly_for_theme(trend_fig),
                        width="stretch",
                        theme="streamlit",
                        alt="Period-over-period metric trend chart",
                    )
                elif isinstance(trend_fig, reporter.ChartSpec):
                    st.markdown(f"**{trend_fig.title}**")
                    if trend_fig.data:
                        st.table(trend_fig.data)
                    else:
                        st.caption("No trend data available.")

        with col_driver:
            with st.container(border=True):
                if HAS_PLOTLY and isinstance(driver_fig, go.Figure):
                    st.plotly_chart(
                        _style_plotly_for_theme(driver_fig),
                        width="stretch",
                        theme="streamlit",
                        alt="Top dimensional contributors breakdown chart",
                    )
                elif isinstance(driver_fig, reporter.ChartSpec):
                    st.markdown(f"**{driver_fig.title}**")
                    if driver_fig.data:
                        st.table(driver_fig.data)
                    else:
                        st.caption("No driver breakdown available.")
    elif run.status == "refused":
        st.info(
            "Visualizations are disabled because this request was blocked by the safety guardrail.",
            icon=":material/shield:",
        )
    elif run.status == "clarify":
        st.info(
            "Visualizations will appear once an unambiguous business question is provided.",
            icon=":material/help:",
        )
    else:
        st.info(
            "Visualizations are unavailable due to incomplete execution.",
            icon=":material/warning:",
        )

    has_drivers = any(f.kind in ("driver", "trend") for f in run.findings)
    secondary_findings = [
        f for f in run.findings if f.kind in ("driver", "trend", "breakdown", "ranking")
    ]
    if secondary_findings:
        with st.container(border=True):
            heading = "Key drivers & root causes" if has_drivers else "Key categories & breakdown"
            st.subheader(heading, icon=":material/biotech:", anchor=False)
            for df in secondary_findings:
                st.markdown(f"- {df.render()}")

    assumptions = list(dict.fromkeys((run.assumptions or []) + (run.plan.assumptions if run.plan else [])))
    if assumptions:
        with st.container(border=True):
            st.subheader("Assumptions & business rules", icon=":material/rule:", anchor=False)
            for assumption in assumptions:
                st.markdown(f"- {assumption}")


def _build_column_config(columns: List[str], rows: List[Any]) -> Dict[str, Any]:
    """Builds clean Streamlit column_config formatting for numeric SQL columns."""
    config: Dict[str, Any] = {}
    if not rows:
        return config
    sample_row = rows[0]
    for idx, col in enumerate(columns):
        val = sample_row[idx] if idx < len(sample_row) else None
        if isinstance(val, float):
            config[col] = st.column_config.NumberColumn(col, format="%.2f")
        elif isinstance(val, int) and "id" not in col.lower() and "year" not in col.lower():
            config[col] = st.column_config.NumberColumn(col, format="%d")
    return config


def _render_audit_tab(run: AgentRun):
    """Renders executed SQL queries, result tables, and sanity check validations."""
    st.caption("Every numerical finding in the report traces directly to an executed query below.")

    if not run.queries:
        st.info("No SQL queries were executed for this request.", icon=":material/database_off:")
        return

    purpose_map = {}
    if run.plan and run.plan.query_list:
        for pq in run.plan.query_list:
            if pq.query_id:
                purpose_map[pq.query_id] = pq.purpose

    query_val_map = reporter._partition_validations_by_query(run.queries, run.validations)

    for q in run.queries:
        qid = q.query_id or "Q"
        status_icon = ":material/check_circle:" if not q.error else ":material/error:"
        purpose = purpose_map.get(qid, "")
        title_suffix = f" · {purpose}" if purpose else ""
        with st.expander(f"Query [{qid}] — {q.row_count} rows{title_suffix}", icon=status_icon, expanded=(qid == "Q1")):
            st.markdown("**Executed SQL**")
            st.code(q.sql.strip(), language="sql")

            if q.error:
                st.error(q.error, title="Execution error", icon=":material/error:")
            elif q.rows and q.columns:
                st.markdown("**Query results**")
                table_data = [dict(zip(q.columns, row)) for row in q.rows]
                col_cfg = _build_column_config(q.columns, q.rows)
                st.dataframe(
                    table_data,
                    hide_index=True,
                    column_config=col_cfg,
                    width="stretch",
                    alt=f"Results table for query {qid}",
                )
            else:
                st.caption("0 rows returned.")

            q_vals = query_val_map.get(qid, [])
            if q_vals:
                st.markdown("**Sanity checks**")
                for v in q_vals:
                    badge_color = "green" if v.status == "pass" else ("orange" if v.status == "suspicious" else "red")
                    st.markdown(f"- :{badge_color}-badge[{v.status}] **{v.check_name}** — {v.reason}")


def _render_report_tab(run: AgentRun):
    """Renders the zero-hallucination audit, report preview, and Markdown download."""
    markdown_text = reporter.generate_markdown_report(run)
    is_valid, violations = reporter.verify_report_traceability(markdown_text)

    col_meta, col_dl = st.columns([3, 1], vertical_alignment="center")
    with col_meta:
        if is_valid:
            st.badge(
                "Zero-hallucination traceability audit passed",
                icon=":material/verified:",
                color="green",
            )
        else:
            st.badge(
                f"Traceability audit flagged {len(violations)} item(s)",
                icon=":material/warning:",
                color="orange",
            )
    with col_dl:
        st.download_button(
            label="Download report (.md)",
            data=markdown_text,
            file_name="insightanalyst_report.md",
            mime="text/markdown",
            icon=":material/download:",
            type="primary",
            width="stretch",
            key="download_report_btn",
        )

    view_mode = st.segmented_control(
        "Report view",
        ["Rendered preview", "Raw Markdown"],
        default="Rendered preview",
        key="report_view_mode",
        label_visibility="collapsed",
    )

    if view_mode == "Raw Markdown":
        st.code(markdown_text, language="markdown")
    else:
        with st.container(border=True):
            st.markdown(markdown_text)


def render_ui():
    """Renders the Streamlit Web Application."""
    if not HAS_STREAMLIT:
        print("Streamlit is not installed. Run 'pip install streamlit' to view the web dashboard.")
        return

    if load_dotenv is not None:
        load_dotenv(PROJECT_ROOT / ".env", override=True)

    st.set_page_config(
        page_title="InsightAnalyst",
        page_icon=":material/analytics:",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    _init_session_state()

    # Header
    st.title("InsightAnalyst", anchor=False, icon=":material/analytics:")
    st.caption(
        "Autonomous 'what happened and why' analytics over Northwind SQLite — "
        "every stated number cites an executed query `[Q#]`."
    )

    # Sidebar controls
    exec_mode, agent_mode = _render_sidebar()

    # Query bar & quick-select suggestion pills
    with st.container(border=True):
        col_input, col_btn = st.columns([5, 1], vertical_alignment="bottom")
        with col_input:
            user_question = st.text_input(
                "Business question",
                key="question_text",
                placeholder="e.g. Why did sales drop in the South region last month?",
                label_visibility="collapsed",
            )
        with col_btn:
            run_clicked = st.button(
                "Run analysis",
                key="run_analysis_btn",
                icon=":material/play_arrow:",
                type="primary",
                width="stretch",
            )

        pill_options = [p["short_label"] for p in PRESET_QUESTIONS]
        st.pills(
            "Quick examples",
            pill_options,
            key="quick_pills",
            on_change=_on_quick_pill_change,
            label_visibility="collapsed",
        )

    # Determine whether to run the agent pipeline
    question_changed = (
        bool(user_question.strip())
        and st.session_state.last_executed_question is not None
        and user_question != st.session_state.last_executed_question
    )
    should_run = run_clicked or st.session_state.current_run is None or question_changed

    if should_run:
        st.session_state.trace_history = []
        is_sample = exec_mode == EXEC_MODE_SAMPLE
        is_offline = exec_mode != EXEC_MODE_LIVE

        with st.status(
            ":shimmer[Synthesizing plan, executing SQL, and verifying results...]",
            expanded=True,
        ) as trace_status:
            trace_placeholder = st.empty()

            def ui_trace_callback(event: TraceEvent):
                st.session_state.trace_history.append(_format_trace_line(event))
                trace_placeholder.markdown("\n\n".join(st.session_state.trace_history))

            if is_sample:
                run_result = load_sample_run()
                for t in run_result.trace:
                    ui_trace_callback(t)
            else:
                run_result = execute_analysis(
                    question=user_question,
                    offline_mode=is_offline,
                    on_event_cb=ui_trace_callback,
                    agent_mode=agent_mode,
                )

            st.session_state.current_run = run_result
            st.session_state.last_executed_question = user_question

            final_state = "error" if run_result.status == "failed" else "complete"
            trace_status.update(
                label=f"Reasoning trace ({len(run_result.trace)} steps)",
                state=final_state,
                expanded=False,
            )
    elif st.session_state.current_run and st.session_state.current_run.trace:
        saved_run: AgentRun = st.session_state.current_run
        saved_state = "error" if saved_run.status == "failed" else "complete"
        with st.status(
            f"Reasoning trace ({len(saved_run.trace)} steps)",
            state=saved_state,
            expanded=False,
        ):
            st.markdown("\n\n".join(_format_trace_line(t) for t in saved_run.trace))

    # Render analysis output
    current_run: Optional[AgentRun] = st.session_state.current_run
    if current_run:
        _render_status_badges(current_run, exec_mode)
        _render_headline_and_kpis(current_run)

        tab_overview, tab_audit, tab_report = st.tabs(
            [
                ":material/bar_chart: Overview & visuals",
                ":material/database: SQL audit & data",
                ":material/description: Report & export",
            ]
        )

        with tab_overview:
            _render_overview_tab(current_run)

        with tab_audit:
            _render_audit_tab(current_run)

        with tab_report:
            _render_report_tab(current_run)


# Entrypoint
if __name__ == "__main__":
    if _is_running_in_streamlit():
        render_ui()
    else:
        print("=" * 70)
        print("InsightAnalyst Streamlit App: Standalone Check")
        print("=" * 70)
        sample = load_sample_run()
        print(f"Sample Question: '{sample.question}'")
        print(f"Queries: {len(sample.queries)} | Findings: {len(sample.findings)} | Trace: {len(sample.trace)}")
        print("\nTo launch the interactive web dashboard, run:")
        print("    streamlit run app.py")
        print("=" * 70)
