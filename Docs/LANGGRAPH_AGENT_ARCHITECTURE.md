# InsightAnalyst: LangGraph Autonomous Agent Architecture

This document describes the LangGraph tool-calling agent (`agent/graph_loop.py`) introduced alongside the legacy Plan-and-Execute workflow (`agent/loop.py`). Both engines return the exact `AgentRun` contract from `contracts.py` and emit the same `TraceEvent` stream consumed by `app.py`, `reporter.py`, and `scripts/evaluate_golden_set.py`.

---

## 1. Legacy Plan-and-Execute vs. LangGraph Autonomous Agent

| Dimension | Legacy Plan-and-Execute (`agent/loop.py`) | LangGraph Autonomous Agent (`agent/graph_loop.py`) |
| :--- | :--- | :--- |
| **Orchestration** | Hardcoded Python pipeline: Retrieve → JSON Plan → Execute Queue → Repair → Contribution → Hardcoded Q2 Drill-down → Narrative | Autonomous ReAct-style `StateGraph` where the LLM decides which tools to call and in what order |
| **SQL Self-Repair** | Explicit retry loop calling `prompts/repair.txt` (max 3 retries per planned query) | Native multi-turn self-repair: structured execution/validation errors are returned as `ToolMessage` outputs so the LLM diagnoses and fixes SQL on the next turn |
| **Retry & Budget Caps** | `MAX_TOTAL_QUERIES = 8`, `MAX_RETRIES_PER_QUERY = 3` | `MAX_TOTAL_QUERIES = 8`, `MAX_CONSECUTIVE_FAILURES = 3` (resets to `0` on any successful query so rewording `purpose` cannot bypass the cap), plus `recursion_limit = 20` |
| **Drill-Down** | Single hardcoded follow-up query (`_generate_drilldown_query`) | Multi-step autonomous drill-down along any relevant dimension using `analyze_drivers` and additional `run_sql_query` calls |
| **`AgentRun.plan`** | Populated `Plan` dataclass | `None` (both `app.py` and `reporter.py` handle `run.plan is None` safely) |
| **Offline / Cache Mode** | Supports `LLM_PROVIDER=fake` and `CACHE_MODE=readonly` via static `.cache/llm/` entries | Requires live tool-calling LLM invocations (or an injected `chat_model` in tests); guarded against `CACHE_MODE=readonly` |

---

## 2. `StateGraph` Topology & Routing

`agent/graph_loop.py` defines `AnalystState(TypedDict)` with `messages: Annotated[List[AnyMessage], add_messages]` and compiles a two-node `StateGraph`:

```mermaid
flowchart TD
    Start(["START"]) --> Agent["agent node\n(chat_model.bind_tools(tools))"]
    Agent -->|"tools_condition: tool_calls present"| Tools["tools node\n(ToolNode(tools))"]
    Agent -->|"tools_condition: no tool_calls"| EndNode(["END"])
    Tools -->|"route_after_tools:\nterminal_status in ('clarify', 'refused')"| EndNode
    Tools -->|"route_after_tools:\ncontinue reasoning"| Agent
```

Key routing guarantees:
1. **`tools_condition` (`agent` → `tools` | `END`)**: Routes to `ToolNode(tools)` whenever the LLM emits tool calls, or directly to `END` when the LLM produces its final narrative answer.
2. **Post-Tool Terminal Routing (`tools` → `END` | `agent`)**: After every tool execution, `route_after_tools` inspects run-scoped `terminal_status`. If `request_clarification` or `refuse_request` was invoked, the graph exits immediately to `END`, avoiding a wasted extra LLM turn.
3. **`recursion_limit`**: Graph execution is bounded via `config={"recursion_limit": 20}` (configurable via `recursion_limit` parameter).
4. **Narrative & Contract Assembly**: On normal completion, the final assistant message is stored in `assumptions` as `"Narrative Summary: <final_text>"` (matching `agent/loop.py`), and `AgentRun` is returned with all executed `queries`, `validations`, `findings`, `trace`, `assumptions`, `status`, and `error`.

---

## 3. Registered Tools & Deterministic Guardrails

All tools are instantiated per run inside `run_langgraph_agent(...)` so run state (`results_by_id`, `total_queries`, `consecutive_failures`, `terminal_status`) is strictly isolated per request.

| Tool | Wraps | Guardrails & Deterministic Behavior |
| :--- | :--- | :--- |
| `search_knowledge(query)` | `knowledge.retriever.retrieve` | Retrieves top-6 schema notes, metric formulas, and business rules from ChromaDB. |
| `resolve_time_window(window_spec)` | `agent.timewindow.resolve_window` | Anchors relative specs (`last_complete_month`, `previous_month_before_last`, `last_complete_quarter`, `last_n_months`) against `MAX(OrderDate)` from `Orders` (fallback `2023-10-28`) without consuming SQL budget. |
| `run_sql_query(sql, purpose, date_start=None, date_end=None)` | `agent.planner.fix_nested_cte_scoping`, `executor.execute_query`, `validator.validate` | 1. Enforces `MAX_TOTAL_QUERIES = 8` and `MAX_CONSECUTIVE_FAILURES = 3` (resetting to `0` on success).<br>2. Applies `fix_nested_cte_scoping`.<br>3. Enforces strict read-only SQL (`validate_readonly_sql`): strips `--` and `/* */` comments, requires `SELECT` or `WITH`, rejects multi-statement semicolons, and blocks `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `ATTACH`, `DETACH`, `PRAGMA`.<br>4. Builds `val_context` with `date_window` (when `date_start`/`date_end` are supplied) and `required_sql_fragments=["dim_country_region"]` (when `dim_country_region` is referenced).<br>5. Never stores failed/invalid queries in `results_by_id`; returns compact JSON preview (up to 20 rows) on success or structured error JSON for LLM self-repair. |
| `analyze_drivers(query_id)` | `agent.contribution.analyze_contribution` | Computes exact period-over-period variance, percentage change, contribution %, and reconciliation in pure Python for a completed `query_id`. |
| `record_finding(kind, template, values, query_id)` | `contracts.Finding` | Validates `query_id` exists in `results_by_id` (rejecting non-existent or failed query IDs), ensures `[{query_id}]` citation is present, and appends a traceable `Finding`. |
| `request_clarification(message)` | Terminal guard | Sets `terminal_status = "clarify"` and triggers immediate post-tool exit to `END`. |
| `refuse_request(reason)` | Terminal guard | Sets `terminal_status = "refused"` and triggers immediate post-tool exit to `END`. |

### Empty-Findings Fallback
If the agent executes one or more successful SQL queries and returns a final answer without calling `record_finding`, `_synthesize_fallback_finding(...)` automatically constructs a traceable headline `Finding` from the primary successful `QueryResult` (using `analyze_contribution` or `_extract_primary_metric_value`) so `reporter.py` renders cleanly and does not falsely mark `status="failed"`.

### `TraceEvent` Mapping
Every step emits `TraceEvent` objects via `on_event` using the exact legacy event vocabulary so Streamlit trace icons and logs work identically:

| Action | `TraceEvent.event` |
| :--- | :--- |
| Run start, `search_knowledge`, `resolve_time_window` | `"plan"` |
| `run_sql_query` execution | `"query"` |
| `validator.validate` result, `record_finding` (headline), fallback finding | `"check"` |
| SQL execution error or validation failure (triggers LLM self-repair) | `"retry"` |
| `analyze_drivers`, `record_finding` (`driver` / `trend` / `breakdown`) | `"drilldown"` |
| Blocked unsafe SQL, budget/failure cap exceeded, LLM/runtime exception | `"error"` |
| Normal completion, `request_clarification`, `refuse_request` | `"done"` |

---

## 4. Configuration, UI Toggle & Benchmarking

### `.env` Configuration (`build_chat_model()`)
`build_chat_model()` reads provider settings directly from `.env` without hardcoding a single vendor:

```ini
# Provider: "gemini" | "groq" | "openai" | "openrouter" | "ollama"
LLM_PROVIDER=gemini
LLM_MODEL=gemini-2.0-flash          # Optional model override

# Provider API keys (configure the key matching LLM_PROVIDER)
GEMINI_API_KEY=...
GROQ_API_KEY=...
OPENAI_API_KEY=...
OPENROUTER_API_KEY=...

# Optional custom OpenAI-compatible base URL
LLM_BASE_URL=
OPENAI_BASE_URL=
OPENROUTER_BASE_URL=https://openrouter.ai/api/v1

# Local Ollama
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=llama3.2:3b
```

- **Rate-Limit & Provider Errors**: HTTP `429` / `ResourceExhausted` and provider errors are caught gracefully and returned as `AgentRun(status="partial" if findings else "failed", error=...)`.
- **Readonly Demo Cache (`CACHE_MODE=readonly`)**: Because autonomous tool-calling trajectories are dynamic and cannot be replayed from the legacy single-prompt `.cache/llm/` JSON cache, `build_chat_model()` raises `LLMError("Cache miss in readonly mode: ...")` when `CACHE_MODE=readonly` is set and no `chat_model` is injected. Use the Legacy engine for offline cached demos, or inject a mocked `chat_model` for offline unit tests.

### Toggling in Streamlit (`app.py`)
In the sidebar under **Agent controls**, use the **Agent engine** radio toggle to switch between:
- `Plan-and-Execute (Legacy)` (`agent/loop.py`)
- `LangGraph Autonomous Agent` (`agent/graph_loop.py`)

Select **Live agent** under **Execution mode** when running the LangGraph Autonomous Agent.

### Benchmarking Against the Golden Set
Run the 18-question golden set benchmark directly against the LangGraph agent:

```bash
python3 scripts/evaluate_golden_set.py --agent langgraph --mode live
```

To benchmark the legacy workflow (default):

```bash
python3 scripts/evaluate_golden_set.py --agent legacy --mode offline
```
