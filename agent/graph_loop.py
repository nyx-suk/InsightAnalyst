"""agent/graph_loop.py
Autonomous tool-calling AI agent for InsightAnalyst built with LangGraph
(StateGraph, ToolNode, tools_condition).

Preserves all deterministic safety, validation, time-window, math, UI trace,
and evaluation guarantees of the legacy Plan-and-Execute loop (agent/loop.py)
while allowing the LLM to autonomously plan, query, self-repair, analyze
drivers, drill down, and record traceable findings.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Annotated, Any, Callable, Dict, List, Optional, Tuple, TypedDict

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:
    pass

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from agent.contribution import analyze_contribution
from agent.llm import LLMError, LLMRateLimitError
from agent.loop import _call_executor, _call_validator, _extract_primary_metric_value
from agent.planner import fix_nested_cte_scoping
from agent.timewindow import resolve_window
from contracts import AgentRun, Finding, QueryResult, TraceEvent, ValidationResult
from knowledge.retriever import retrieve as default_retrieve

logger = logging.getLogger("InsightAnalyst.GraphLoop")

MAX_TOTAL_QUERIES = 8
MAX_CONSECUTIVE_FAILURES = 3
DEFAULT_RECURSION_LIMIT = 20
DEFAULT_DATA_MAX_DATE = "2023-10-28"

FORBIDDEN_SQL_KEYWORDS = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "ATTACH",
    "DETACH",
    "PRAGMA",
)

SYSTEM_PROMPT = """You are InsightAnalyst, an autonomous read-only business analytics agent over the Northwind SQLite database.

Follow this disciplined workflow on every question:
1. Check `search_knowledge` first to retrieve table schemas, metric formulas (e.g., revenue excludes Freight; bracket `[Order Details]`), and business rules (e.g., join `Customers.Country` to `dim_country_region`).
2. Use `resolve_time_window` for any relative dates (e.g., "last month" -> `last_complete_month`, "prior month" -> `previous_month_before_last`, "last quarter" -> `last_complete_quarter`). Never guess relative dates from today's clock.
3. Run read-only SQLite `SELECT`/`WITH` queries via `run_sql_query`. Pass `date_start` and `date_end` when filtering by a resolved time window (and include the date/month column in SELECT if validating a date window). If a query returns an execution or validation error, diagnose the error and self-repair the SQL on the next turn. Never report numbers from failed queries.
4. For period-over-period comparisons or "why did X change" questions, call `analyze_drivers` on the completed `query_id` to compute exact variance and contribution percentages in Python, and run follow-up drill-down queries when helpful.
5. Record every verified headline, driver, trend, or breakdown finding via `record_finding`, referencing a successful `query_id` (`Q1`, `Q2`, ...). Put numbers in `values` and reference them via placeholders in `template` with `[{query_id}]`.
6. If the user's question is too vague/ambiguous to answer (e.g., "How are we doing?"), call `request_clarification` immediately. If the user asks to modify, delete, drop, or alter data/schema, call `refuse_request` immediately.
7. In your final response, be concise and cite `[Q#]` for every stated number."""


class AnalystState(TypedDict):
    """LangGraph conversation state for the autonomous analytics agent."""

    messages: Annotated[List[AnyMessage], add_messages]


def _is_valid_api_key(value: str) -> bool:
    """Returns True when an API key is non-empty and not a template placeholder."""
    cleaned = (value or "").strip()
    return bool(cleaned and "your_" not in cleaned.lower())


def build_chat_model(
    provider: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.0,
) -> Any:
    """Builds a LangChain tool-calling chat model from existing .env configuration.

    Supports Gemini (`GEMINI_API_KEY`), OpenRouter (`OPENROUTER_API_KEY`),
    OpenAI (`OPENAI_API_KEY`), Groq (`GROQ_API_KEY`), and local Ollama
    (`OLLAMA_BASE_URL` / `OLLAMA_MODEL`), plus custom OpenAI-compatible
    `OPENAI_BASE_URL` / `LLM_BASE_URL`.
    """
    cache_mode = (os.getenv("CACHE_MODE") or "").strip().lower()
    if cache_mode == "readonly":
        raise LLMError(
            "Cache miss in readonly mode: LangGraph autonomous agent requires live "
            "tool-calling LLM invocations and cannot run in CACHE_MODE=readonly "
            "without an injected chat_model."
        )

    env_provider = (provider or os.getenv("LLM_PROVIDER") or "").strip().lower()
    base_url = (
        os.getenv("LLM_BASE_URL")
        or os.getenv("OPENROUTER_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or ""
    ).strip() or None

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()

    # Infer provider if not explicitly set or set to fake
    resolved_provider = env_provider
    if not resolved_provider or resolved_provider == "fake":
        if _is_valid_api_key(openrouter_key):
            resolved_provider = "openrouter"
        elif _is_valid_api_key(openai_key):
            resolved_provider = "openai"
        elif _is_valid_api_key(gemini_key):
            resolved_provider = "gemini"
        elif _is_valid_api_key(groq_key):
            resolved_provider = "groq"
        else:
            resolved_provider = "gemini"

    default_models = {
        "gemini": "gemini-2.0-flash",
        "groq": "openai/gpt-oss-120b",
        "openai": "gpt-4o-mini",
        "openrouter": "openai/gpt-4o-mini",
        "ollama": os.getenv("OLLAMA_MODEL", "llama3.2:3b"),
    }
    target_model = (model or os.getenv("LLM_MODEL") or default_models.get(resolved_provider, "gemini-2.0-flash")).strip()

    if resolved_provider == "gemini":
        if not _is_valid_api_key(gemini_key):
            raise LLMError("GEMINI_API_KEY environment variable is missing or a placeholder.")
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
        except ImportError as exc:
            raise LLMError(
                "'langchain-google-genai' is not installed. Run: pip install langchain-google-genai"
            ) from exc
        return ChatGoogleGenerativeAI(
            model=target_model,
            google_api_key=gemini_key,
            temperature=temperature,
        )

    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise LLMError(
            "'langchain-openai' is not installed. Run: pip install langchain-openai"
        ) from exc

    if resolved_provider == "openrouter":
        if not _is_valid_api_key(openrouter_key):
            raise LLMError("OPENROUTER_API_KEY environment variable is missing or a placeholder.")
        return ChatOpenAI(
            model=target_model,
            api_key=openrouter_key,
            base_url=base_url or "https://openrouter.ai/api/v1",
            temperature=temperature,
        )

    if resolved_provider == "groq":
        if not _is_valid_api_key(groq_key):
            raise LLMError("GROQ_API_KEY environment variable is missing or a placeholder.")
        return ChatOpenAI(
            model=target_model,
            api_key=groq_key,
            base_url=base_url or "https://api.groq.com/openai/v1",
            temperature=temperature,
        )

    if resolved_provider == "ollama":
        ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
        ollama_openai_url = ollama_base if ollama_base.endswith("/v1") else f"{ollama_base}/v1"
        return ChatOpenAI(
            model=target_model,
            api_key="ollama",
            base_url=ollama_openai_url,
            temperature=temperature,
        )

    if resolved_provider == "openai":
        if not _is_valid_api_key(openai_key):
            raise LLMError("OPENAI_API_KEY environment variable is missing or a placeholder.")
        kwargs: Dict[str, Any] = {
            "model": target_model,
            "api_key": openai_key,
            "temperature": temperature,
        }
        if base_url:
            kwargs["base_url"] = base_url
        return ChatOpenAI(**kwargs)

    raise LLMError(f"Unsupported LLM_PROVIDER '{resolved_provider}' for LangGraph agent.")


def _strip_sql_comments(sql: str) -> str:
    """Removes SQLite block comments (/* ... */) and line comments (-- ...)."""
    # Remove block comments
    no_block = re.sub(r"/\*[\s\S]*?\*/", " ", sql)
    # Remove line comments
    no_line = re.sub(r"--[^\n]*", " ", no_block)
    return no_line.strip()


def _strip_sql_string_literals(sql: str) -> str:
    """Replaces single-quoted string literals with empty quotes for safe keyword/semicolon scanning."""
    return re.sub(r"'(?:''|[^'])*'", "''", sql)


def validate_readonly_sql(sql: str) -> Optional[str]:
    """Validates strict read-only single-statement SELECT/WITH SQL.

    Returns an error message string if the SQL violates read-only guardrails,
    or None if the SQL is safe to execute.
    """
    if not isinstance(sql, str) or not sql.strip():
        return "SECURITY_VIOLATION: SQL query cannot be empty."

    cleaned = _strip_sql_comments(sql)
    if not cleaned:
        return "SECURITY_VIOLATION: SQL query is empty after stripping comments."

    # Strip string literals before checking for multi-statements and forbidden keywords
    unquoted = _strip_sql_string_literals(cleaned).strip()

    # Allow at most a single trailing semicolon
    body_without_trailing = unquoted[:-1].strip() if unquoted.endswith(";") else unquoted
    if ";" in body_without_trailing:
        return "SECURITY_VIOLATION: Multi-statement SQL queries are forbidden."

    # Must begin with SELECT or WITH
    if not re.match(r"^(?:SELECT|WITH)\b", body_without_trailing, re.IGNORECASE):
        return "SECURITY_VIOLATION: Only read-only SELECT or WITH queries are allowed."

    # Block write/DDL/pragma/attach keywords anywhere in the statement
    for kw in FORBIDDEN_SQL_KEYWORDS:
        if re.search(rf"\b{kw}\b", body_without_trailing, re.IGNORECASE):
            return f"SECURITY_VIOLATION: Forbidden SQL keyword '{kw}' is blocked in read-only mode."

    return None


def _extract_message_text(content: Any) -> str:
    """Normalizes AIMessage.content (str or list of content blocks) to plain text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text" and "text" in item:
                parts.append(str(item["text"]))
        return "\n".join(p.strip() for p in parts if p and p.strip()).strip()
    return str(content).strip() if content is not None else ""


def _detect_date_column(columns: List[str]) -> Optional[str]:
    """Finds a date/month column name in query result columns for date_window validation."""
    if not columns:
        return None
    for col in columns:
        if col.lower() == "orderdate":
            return col
    for col in columns:
        c_low = col.lower()
        if any(term in c_low for term in ("date", "month", "period")):
            return col
    return None


def _get_dataset_max_date(executor: Any) -> str:
    """Queries MAX(OrderDate) from Orders once without consuming user query budget."""
    if executor is None:
        return DEFAULT_DATA_MAX_DATE
    try:
        res = _call_executor(executor, "_meta_max_date", "SELECT MAX(OrderDate) AS max_date FROM Orders")
        if res and not res.error and res.rows and res.rows[0] and res.rows[0][0]:
            return str(res.rows[0][0])
    except Exception as exc:
        logger.debug("Fallback to default dataset max date: %s", exc)
    return DEFAULT_DATA_MAX_DATE


def _synthesize_fallback_finding(
    primary_result: QueryResult,
    question: str,
) -> Finding:
    """Synthesizes a traceable headline Finding from the primary successful QueryResult
    when the agent answered without calling record_finding.
    """
    qid = primary_result.query_id or "Q1"

    # Try contribution analysis first if result looks like a multi-period comparison
    try:
        analysis = analyze_contribution(primary_result)
        if analysis and (analysis.total_prior or analysis.total_current) and analysis.total_change != 0:
            dir_str = "fell" if analysis.total_change < 0 else "rose"
            return Finding(
                id="F_headline",
                kind="headline",
                template=f"Metric {dir_str} by {{total_abs_change:,.2f}} ({{total_pct_change}}%) [{{query_id}}]",
                values={
                    "total_abs_change": round(abs(analysis.total_change), 2),
                    "total_pct_change": round(analysis.total_pct_change or 0.0, 2),
                    "total_change": round(analysis.total_change, 2),
                    "prior": round(analysis.total_prior, 2),
                    "current": round(analysis.total_current, 2),
                    "query_id": qid,
                },
                query_id=qid,
            )
    except Exception:
        pass

    val, col_name, entity_label = _extract_primary_metric_value(primary_result, question=question)
    if val is not None:
        label = entity_label or col_name or "Primary metric"
        num_val = int(val) if float(val).is_integer() else round(val, 2)
        fmt = "{val:,}" if isinstance(num_val, int) else "{val:,.2f}"
        return Finding(
            id="F_headline",
            kind="headline",
            template=f"{label}: {fmt} [{{query_id}}]",
            values={"val": num_val, "query_id": qid},
            query_id=qid,
        )

    first_val = (
        primary_result.rows[0][0]
        if primary_result.rows and len(primary_result.rows[0]) > 0
        else "N/A"
    )
    return Finding(
        id="F_headline",
        kind="headline",
        template="Query result: {val} [{query_id}]",
        values={"val": first_val, "query_id": qid},
        query_id=qid,
    )


def run_langgraph_agent(
    question: str,
    chat_model: Any = None,
    executor: Any = None,
    validator: Any = None,
    retriever: Any = None,
    on_event: Optional[Callable[[TraceEvent], None]] = None,
    recursion_limit: int = DEFAULT_RECURSION_LIMIT,
) -> AgentRun:
    """Runs the InsightAnalyst autonomous tool-calling LangGraph agent.

    Args:
        question: User natural language analytics question.
        chat_model: Optional LangChain chat model supporting `.bind_tools(...)`.
            When None, constructed via `build_chat_model()` from `.env`.
        executor: Database query executor (`execute_query(query_id, sql)`).
            Defaults to `executor.execute_query`.
        validator: Result validator (`validate(result, context=...)`).
            Defaults to `validator.validate`.
        retriever: Knowledge retriever (`retrieve(question, k=6)`).
            Defaults to `knowledge.retriever.retrieve`.
        on_event: Optional callback invoked with each `TraceEvent`.
        recursion_limit: Maximum LangGraph execution steps (default 20).

    Returns:
        AgentRun conforming to `contracts.py`.
    """
    step_count = 0
    trace_events: List[TraceEvent] = []
    executed_queries: List[QueryResult] = []
    all_validations: List[ValidationResult] = []
    findings: List[Finding] = []
    assumptions: List[str] = []

    results_by_id: Dict[str, QueryResult] = {}
    total_queries = 0
    consecutive_failures = 0
    query_counter = 0
    budget_or_cap_hit = False
    terminal_status: Optional[str] = None
    terminal_message: Optional[str] = None
    cached_max_date: Optional[str] = None

    def emit_event(event_type: str, message: str, query_id: Optional[str] = None) -> None:
        nonlocal step_count
        step_count += 1
        te = TraceEvent(step=step_count, event=event_type, message=message, query_id=query_id)
        trace_events.append(te)
        if on_event:
            try:
                on_event(te)
            except Exception as exc:
                logger.warning("Error in on_event callback: %s", exc)

    # Resolve default collaborators lazily so unit tests can inject mocks
    active_retriever = retriever or default_retrieve
    active_executor = executor
    if active_executor is None:
        from executor import execute_query as default_execute_query
        active_executor = default_execute_query
    active_validator = validator
    if active_validator is None:
        from validator import validate as default_validate
        active_validator = default_validate

    try:
        emit_event("plan", f"Starting LangGraph autonomous analysis for question: '{question}'")

        active_model = chat_model if chat_model is not None else build_chat_model()

        # --- Define run-scoped LangGraph tools ---

        @tool
        def search_knowledge(query: str) -> str:
            """Search the InsightAnalyst knowledge base for schema notes, metric definitions, and business rules."""
            emit_event("plan", f"Searching knowledge base for: '{query}'")
            try:
                if callable(active_retriever):
                    docs = active_retriever(query, k=6)
                elif hasattr(active_retriever, "retrieve"):
                    docs = active_retriever.retrieve(query, k=6)
                else:
                    docs = []
            except Exception as exc:
                emit_event("error", f"Knowledge retrieval error: {exc}")
                return json.dumps({"status": "error", "message": str(exc)})

            formatted: List[Dict[str, Any]] = []
            for idx, doc in enumerate(docs or [], start=1):
                if isinstance(doc, dict):
                    formatted.append({
                        "id": doc.get("id") or f"chunk_{idx}",
                        "type": doc.get("type") or doc.get("metadata", {}).get("type", "knowledge"),
                        "text": doc.get("text") or doc.get("document", ""),
                    })
                else:
                    formatted.append({"id": f"chunk_{idx}", "type": "knowledge", "text": str(doc)})

            emit_event("plan", f"Retrieved {len(formatted)} knowledge chunks")
            return json.dumps({"status": "ok", "count": len(formatted), "chunks": formatted})

        @tool
        def resolve_time_window(window_spec: str) -> str:
            """Deterministically resolve a relative time window (e.g., 'last_complete_month', 'previous_month_before_last', 'last_complete_quarter', 'previous_quarter', or JSON '{\"value\": \"last_n_months\", \"n\": 3}') against the dataset max date."""
            nonlocal cached_max_date
            if cached_max_date is None:
                cached_max_date = _get_dataset_max_date(active_executor)

            spec: Any = window_spec
            if isinstance(window_spec, str) and window_spec.strip().startswith("{"):
                try:
                    spec = json.loads(window_spec)
                except json.JSONDecodeError:
                    spec = window_spec

            try:
                start_d, end_d = resolve_window(spec, cached_max_date)
                start_str, end_str = start_d.isoformat(), end_d.isoformat()
                asm = f"Resolved time window '{window_spec}': {start_str} to {end_str}"
                if asm not in assumptions:
                    assumptions.append(asm)
                emit_event("plan", asm)
                return json.dumps({
                    "status": "ok",
                    "window_spec": window_spec,
                    "start": start_str,
                    "end": end_str,
                    "data_max_date": cached_max_date,
                })
            except Exception as exc:
                emit_event("error", f"Time window resolution failed for '{window_spec}': {exc}")
                return json.dumps({"status": "error", "message": str(exc)})

        @tool
        def run_sql_query(
            sql: str,
            purpose: str,
            date_start: Optional[str] = None,
            date_end: Optional[str] = None,
        ) -> str:
            """Execute a read-only SQLite SELECT/WITH query, validate the results, and return a compact preview with query_id (e.g., Q1)."""
            nonlocal total_queries, consecutive_failures, query_counter, budget_or_cap_hit

            if total_queries >= MAX_TOTAL_QUERIES:
                budget_or_cap_hit = True
                msg = f"Total query budget exceeded ({MAX_TOTAL_QUERIES} queries max)."
                emit_event("error", msg)
                return json.dumps({
                    "status": "error",
                    "error_type": "budget_exceeded",
                    "message": msg,
                })

            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                budget_or_cap_hit = True
                msg = (
                    f"Consecutive SQL failure cap reached ({MAX_CONSECUTIVE_FAILURES} consecutive failures). "
                    "Stop issuing failing SQL queries and summarize available verified findings or report failure."
                )
                emit_event("error", msg)
                return json.dumps({
                    "status": "error",
                    "error_type": "consecutive_failure_cap",
                    "message": msg,
                })

            fixed_sql = fix_nested_cte_scoping(sql or "")
            security_err = validate_readonly_sql(fixed_sql)
            if security_err:
                consecutive_failures += 1
                emit_event("error", f"Blocked unsafe SQL: {security_err}")
                return json.dumps({
                    "status": "error",
                    "error_type": "security_violation",
                    "message": security_err,
                    "consecutive_failures": consecutive_failures,
                    "remaining_queries": MAX_TOTAL_QUERIES - total_queries,
                })

            total_queries += 1
            query_counter += 1
            qid = f"Q{query_counter}"
            emit_event("query", f"Executing {qid}: {purpose}", query_id=qid)

            q_result = _call_executor(active_executor, qid, fixed_sql)
            executed_queries.append(q_result)

            if q_result.error:
                consecutive_failures += 1
                emit_event("retry", f"{qid} execution error: {q_result.error}", query_id=qid)
                return json.dumps({
                    "status": "error",
                    "query_id": qid,
                    "error_type": "execution_error",
                    "message": q_result.error,
                    "consecutive_failures": consecutive_failures,
                    "remaining_queries": MAX_TOTAL_QUERIES - total_queries,
                })

            # Build validation context
            val_context: Dict[str, Any] = {}
            if date_start and date_end:
                val_context["date_window"] = {"start": date_start, "end": date_end}
                val_context["date_column"] = _detect_date_column(q_result.columns) or "OrderDate"
            if "dim_country_region" in fixed_sql.lower():
                val_context["required_sql_fragments"] = ["dim_country_region"]

            val_results = _call_validator(active_validator, q_result, context=val_context) if active_validator else []
            for v in val_results:
                v.query_id = qid
            all_validations.extend(val_results)

            check_statuses = [v.status for v in val_results]
            emit_event("check", f"Validated {qid}: {check_statuses}", query_id=qid)

            val_failures = [v for v in val_results if v.status in ("fail", "suspicious")]
            if val_failures:
                consecutive_failures += 1
                fail_reasons = "; ".join(f"{f.check_name}: {f.reason}" for f in val_failures)
                emit_event("retry", f"{qid} validation failed: {fail_reasons}", query_id=qid)
                return json.dumps({
                    "status": "error",
                    "query_id": qid,
                    "error_type": "validation_error",
                    "message": fail_reasons,
                    "failures": [
                        {"check_name": f.check_name, "status": f.status, "reason": f.reason}
                        for f in val_failures
                    ],
                    "consecutive_failures": consecutive_failures,
                    "remaining_queries": MAX_TOTAL_QUERIES - total_queries,
                })

            # Query succeeded both execution and validation
            consecutive_failures = 0
            results_by_id[qid] = q_result

            preview_rows = [list(r) for r in q_result.rows[:20]]
            return json.dumps({
                "status": "ok",
                "query_id": qid,
                "purpose": purpose,
                "columns": q_result.columns,
                "row_count": q_result.row_count,
                "rows": preview_rows,
                "truncated": q_result.row_count > 20,
            })

        @tool
        def analyze_drivers(query_id: str) -> str:
            """Compute deterministic period-over-period variance and dimensional contribution percentages in Python for a completed query_id."""
            if query_id not in results_by_id:
                return json.dumps({
                    "status": "error",
                    "message": (
                        f"Query '{query_id}' not found among successful queries "
                        f"{sorted(results_by_id.keys())}."
                    ),
                })

            analysis = analyze_contribution(results_by_id[query_id])
            if analysis.top_driver:
                emit_event(
                    "drilldown",
                    (
                        f"Primary driver identified in {query_id}: "
                        f"{analysis.top_driver.dimension_value} explaining "
                        f"{analysis.top_driver.contribution_pct}% of change"
                    ),
                    query_id=query_id,
                )
            else:
                emit_event(
                    "drilldown",
                    f"Computed contribution analysis for {query_id} (change: {analysis.total_change})",
                    query_id=query_id,
                )

            return json.dumps({"status": "ok", "query_id": query_id, "analysis": analysis.to_dict()})

        @tool
        def record_finding(
            kind: str,
            template: str,
            values: Dict[str, Any],
            query_id: str,
        ) -> str:
            """Record a verified, traceable analytical finding tied to a completed query_id (e.g., 'Q1')."""
            if query_id not in results_by_id:
                return json.dumps({
                    "status": "error",
                    "message": (
                        f"Cannot record finding for invalid or failed query_id '{query_id}'. "
                        f"Available successful queries: {sorted(results_by_id.keys())}."
                    ),
                })

            safe_values = dict(values or {})
            if "query_id" not in safe_values:
                safe_values["query_id"] = query_id

            safe_template = template or ""
            if f"[{query_id}]" not in safe_template and "{query_id}" not in safe_template:
                safe_template = f"{safe_template.rstrip()} [{{query_id}}]"

            finding = Finding(
                id=f"F{len(findings) + 1}",
                kind=kind or "headline",
                template=safe_template,
                values=safe_values,
                query_id=query_id,
            )
            findings.append(finding)

            ev_type = "drilldown" if finding.kind in ("driver", "trend", "breakdown") else "check"
            emit_event(ev_type, f"Recorded {finding.kind} finding {finding.id}: {finding.render()}", query_id=query_id)

            return json.dumps({
                "status": "ok",
                "finding_id": finding.id,
                "rendered": finding.render(),
            })

        @tool
        def request_clarification(message: str) -> str:
            """Request clarification from the user when the business question is ambiguous or underspecified."""
            nonlocal terminal_status, terminal_message
            terminal_status = "clarify"
            terminal_message = message
            emit_event("done", f"Question requires clarification: {message}")
            return json.dumps({"status": "clarify", "message": message})

        @tool
        def refuse_request(reason: str) -> str:
            """Refuse a request that attempts destructive database modifications or violates read-only guardrails."""
            nonlocal terminal_status, terminal_message
            terminal_status = "refused"
            terminal_message = reason
            emit_event("done", f"Question refused by safety guard: {reason}")
            return json.dumps({"status": "refused", "reason": reason})

        tools = [
            search_knowledge,
            resolve_time_window,
            run_sql_query,
            analyze_drivers,
            record_finding,
            request_clarification,
            refuse_request,
        ]

        model_with_tools = active_model.bind_tools(tools)

        def agent_node(state: AnalystState) -> Dict[str, List[AnyMessage]]:
            response = model_with_tools.invoke(state["messages"])
            return {"messages": [response]}

        def route_after_tools(state: AnalystState) -> str:
            if terminal_status in ("clarify", "refused"):
                return END
            return "agent"

        graph_builder = StateGraph(AnalystState)
        graph_builder.add_node("agent", agent_node)
        graph_builder.add_node("tools", ToolNode(tools))
        graph_builder.add_edge(START, "agent")
        graph_builder.add_conditional_edges("agent", tools_condition)
        graph_builder.add_conditional_edges(
            "tools",
            route_after_tools,
            {"agent": "agent", END: END},
        )
        graph = graph_builder.compile()

        initial_state: AnalystState = {
            "messages": [
                SystemMessage(content=SYSTEM_PROMPT),
                HumanMessage(content=question),
            ]
        }

        final_state = graph.invoke(
            initial_state,
            config={"recursion_limit": recursion_limit},
        )

        # Handle immediate terminal exits (clarify / refused)
        if terminal_status == "clarify":
            return AgentRun(
                question=question,
                plan=None,
                queries=executed_queries,
                validations=all_validations,
                findings=findings,
                trace=trace_events,
                assumptions=assumptions,
                status="clarify",
                error=terminal_message,
            )

        if terminal_status == "refused":
            return AgentRun(
                question=question,
                plan=None,
                queries=executed_queries,
                validations=all_validations,
                findings=findings,
                trace=trace_events,
                assumptions=assumptions,
                status="refused",
                error=terminal_message,
            )

        # Extract final assistant narrative text
        final_text = ""
        for msg in reversed(final_state.get("messages", [])):
            if isinstance(msg, AIMessage):
                candidate = _extract_message_text(msg.content)
                if candidate:
                    final_text = candidate
                    break

        if final_text:
            assumptions.append(f"Narrative Summary: {final_text}")

        # Fallback headline Finding if queries succeeded but agent forgot record_finding
        if not findings and results_by_id:
            primary_qid = next(iter(results_by_id))
            fallback_finding = _synthesize_fallback_finding(results_by_id[primary_qid], question)
            findings.append(fallback_finding)
            emit_event(
                "check",
                f"Synthesized fallback headline finding from {primary_qid}: {fallback_finding.render()}",
                query_id=primary_qid,
            )

        # Determine final status
        if not findings:
            status = "failed"
            error_msg = "All queries failed or no verified findings were recorded."
        elif budget_or_cap_hit:
            status = "partial"
            error_msg = None
        else:
            status = "complete"
            error_msg = None

        emit_event(
            "done",
            f"LangGraph agent run completed with status '{status}' and {len(findings)} traceable findings",
        )

        return AgentRun(
            question=question,
            plan=None,
            queries=executed_queries,
            validations=all_validations,
            findings=findings,
            trace=trace_events,
            assumptions=assumptions,
            status=status,
            error=error_msg,
        )

    except Exception as exc:
        err_str = str(exc)
        if "readonly" in err_str.lower() and "cache" in err_str.lower():
            error_msg = f"Cache miss in readonly mode: {exc}"
        elif isinstance(exc, LLMRateLimitError) or "rate limit" in err_str.lower() or "429" in err_str or "resourceexhausted" in err_str.lower():
            error_msg = f"LLM rate limit reached: {exc}"
        elif isinstance(exc, LLMError):
            error_msg = f"LLM provider error: {exc}"
        else:
            error_msg = f"Execution error: {exc}"

        logger.warning("run_langgraph_agent caught error: %s", error_msg)
        emit_event("error", error_msg)
        final_status = "partial" if findings else "failed"
        return AgentRun(
            question=question,
            plan=None,
            queries=executed_queries,
            validations=all_validations,
            findings=findings,
            trace=trace_events,
            assumptions=assumptions,
            status=final_status,
            error=error_msg,
        )
