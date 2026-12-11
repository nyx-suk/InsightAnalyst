"""tests/test_graph_loop.py
Unit tests for agent/graph_loop.py (LangGraph autonomous tool-calling agent).
Uses tests/mock_executor.py and a deterministic mocked tool-calling chat model
so all tests run 100% offline with zero network calls.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any, List, Sequence

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from agent.graph_loop import (
    MAX_CONSECUTIVE_FAILURES,
    MAX_TOTAL_QUERIES,
    build_chat_model,
    run_langgraph_agent,
    validate_readonly_sql,
)
from agent.llm import LLMError
from contracts import AgentRun, TraceEvent
import reporter
import tests.mock_executor as mock_executor_module
from tests.mock_executor import mock_executor, mock_validator


def _threadsafe_mock_executor(query_id: str, sql: str):
    """Calls tests.mock_executor.mock_executor safely from LangGraph ToolNode worker threads."""
    mock_executor_module._db_instance = None
    return mock_executor(query_id, sql)


class ScriptedChatModel:
    """Deterministic fake LangChain chat model supporting bind_tools() and invoke()."""

    def __init__(self, responses: Sequence[Any]):
        self._responses = list(responses)
        self.invocations: List[List[BaseMessage]] = []
        self.bound_tools: List[Any] = []

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "ScriptedChatModel":
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages: List[BaseMessage], **kwargs: Any) -> AIMessage:
        self.invocations.append(list(messages))
        idx = len(self.invocations) - 1
        if idx >= len(self._responses):
            return AIMessage(content="Finished analysis.")
        nxt = self._responses[idx]
        if isinstance(nxt, Exception):
            raise nxt
        if callable(nxt):
            return nxt(messages)
        return nxt


def _fake_retriever(query: str, k: int = 6):
    return [
        {
            "id": "schema_orders",
            "type": "table",
            "text": "Orders(OrderID, CustomerID, OrderDate), [Order Details](OrderID, ProductID, UnitPrice, Quantity, Discount), Customers(CustomerID, Country), dim_country_region(Country, Region).",
        },
        {
            "id": "metric_revenue",
            "type": "metric",
            "text": "Revenue = SUM(UnitPrice * Quantity * (1 - Discount)). Exclude Freight.",
        },
    ]


class TestLangGraphAgent(unittest.TestCase):
    """Comprehensive offline test suite for the LangGraph autonomous agent."""

    def tearDown(self):
        # Ensure singleton in-memory SQLite DB is not left bound to a worker thread
        mock_executor_module._db_instance = None

    def test_1_multistep_autonomous_tool_calling_and_record_finding_validation(self):
        """Verifies search_knowledge -> resolve_time_window -> run_sql_query -> analyze_drivers
        -> invalid record_finding rejection -> valid record_finding -> final narrative & report."""
        sql_compare = (
            "SELECT dcr.Region, substr(o.OrderDate, 1, 7) AS OrderMonth, "
            "ROUND(SUM(od.UnitPrice * od.Quantity * (1 - od.Discount)), 2) AS Revenue "
            "FROM [Order Details] od "
            "JOIN Orders o ON od.OrderID = o.OrderID "
            "JOIN Customers c ON o.CustomerID = c.CustomerID "
            "JOIN dim_country_region dcr ON c.Country = dcr.Country "
            "WHERE o.OrderDate >= '1998-03-01' AND o.OrderDate <= '1998-04-30' "
            "GROUP BY dcr.Region, OrderMonth "
            "ORDER BY OrderMonth, dcr.Region"
        )

        model = ScriptedChatModel([
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_knowledge", "args": {"query": "South region revenue"}, "id": "tc1"},
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "resolve_time_window", "args": {"window_spec": "last_complete_month"}, "id": "tc2"},
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_sql_query",
                        "args": {
                            "sql": sql_compare,
                            "purpose": "Compare regional revenue across March and April 1998",
                            "date_start": "1998-03-01",
                            "date_end": "1998-04-30",
                        },
                        "id": "tc3",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "analyze_drivers", "args": {"query_id": "Q1"}, "id": "tc4"},
                    # Attempt to cite a non-existent query_id Q99 -> must be rejected
                    {
                        "name": "record_finding",
                        "args": {
                            "kind": "headline",
                            "template": "Fake finding {val} [{query_id}]",
                            "values": {"val": 999},
                            "query_id": "Q99",
                        },
                        "id": "tc5",
                    },
                    # Valid finding referencing Q1
                    {
                        "name": "record_finding",
                        "args": {
                            "kind": "headline",
                            "template": "South revenue dropped from {prior} to {current} [{query_id}]",
                            "values": {"prior": 2655.0, "current": 360.0},
                            "query_id": "Q1",
                        },
                        "id": "tc6",
                    },
                ],
            ),
            AIMessage(content="South region revenue fell from 2,655.00 to 360.00 [Q1]."),
        ])

        emitted: List[TraceEvent] = []
        run = run_langgraph_agent(
            question="Why did sales drop in the South region last month?",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
            on_event=emitted.append,
        )

        self.assertIsInstance(run, AgentRun)
        self.assertIsNone(run.plan)
        self.assertEqual(run.status, "complete")
        self.assertIsNone(run.error)
        self.assertEqual(len(run.queries), 1)
        self.assertEqual(run.queries[0].query_id, "Q1")
        # Invalid Q99 finding must NOT have been recorded
        self.assertEqual(len(run.findings), 1)
        self.assertEqual(run.findings[0].query_id, "Q1")
        self.assertIn("2655.0", run.findings[0].render())
        self.assertIn("[Q1]", run.findings[0].render())
        # Narrative Summary populated in assumptions
        self.assertTrue(any(a.startswith("Narrative Summary: ") for a in run.assumptions))
        # Trace events emitted with exact legacy event types
        valid_events = {"plan", "query", "check", "retry", "drilldown", "done", "error"}
        self.assertTrue(len(emitted) >= 5)
        self.assertTrue(all(ev.event in valid_events for ev in emitted))
        self.assertEqual(emitted[-1].event, "done")

        # Verify reporter handles run.plan=None cleanly and passes traceability audit
        md = reporter.generate_markdown_report(run)
        is_valid, violations = reporter.verify_report_traceability(md)
        self.assertTrue(is_valid, f"Traceability violations: {violations}")
        report_bundle = reporter.build_report(run)
        self.assertIsNotNone(report_bundle.markdown)

    def test_1b_empty_findings_fallback_synthesizes_headline(self):
        """Verifies that if queries succeed and the agent replies without calling record_finding,
        a fallback headline Finding is synthesized so status stays 'complete' and reporter works."""
        sql_ok = (
            "SELECT ROUND(SUM(od.UnitPrice * od.Quantity * (1 - od.Discount)), 2) AS TotalRevenue "
            "FROM [Order Details] od"
        )
        model = ScriptedChatModel([
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "run_sql_query", "args": {"sql": sql_ok, "purpose": "Total revenue"}, "id": "tc1"}
                ],
            ),
            AIMessage(content="Total revenue across all orders is 5,015.00 [Q1]."),
        ])

        run = run_langgraph_agent(
            question="What is total revenue?",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )

        self.assertEqual(run.status, "complete")
        self.assertEqual(len(run.findings), 1)
        self.assertEqual(run.findings[0].kind, "headline")
        self.assertEqual(run.findings[0].query_id, "Q1")
        self.assertIn("[Q1]", run.findings[0].render())
        self.assertTrue(any(a.startswith("Narrative Summary: ") for a in run.assumptions))

        md = reporter.generate_markdown_report(run)
        is_valid, violations = reporter.verify_report_traceability(md)
        self.assertTrue(is_valid, f"Traceability violations: {violations}")

    def test_2_native_sql_self_repair_on_execution_and_validation_errors(self):
        """Verifies LLM naturally self-repairs after both an execution error (missing table)
        and a validation error (Freight included in revenue), and never records failed query IDs."""
        bad_exec_sql = "SELECT SUM(UnitPrice) FROM NonExistentTable"
        bad_val_sql = "SELECT SUM(o.Freight) AS Revenue FROM Orders o"
        good_sql = (
            "SELECT ROUND(SUM(od.UnitPrice * od.Quantity * (1 - od.Discount)), 2) AS Revenue "
            "FROM [Order Details] od"
        )

        model = ScriptedChatModel([
            # Turn 1: SQL execution error (Q1)
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "run_sql_query", "args": {"sql": bad_exec_sql, "purpose": "Attempt 1"}, "id": "tc1"}
                ],
            ),
            # Turn 2: Validation error (Freight in Q2)
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "run_sql_query", "args": {"sql": bad_val_sql, "purpose": "Attempt 2"}, "id": "tc2"}
                ],
            ),
            # Turn 3: Repaired SQL succeeds (Q3)
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "run_sql_query", "args": {"sql": good_sql, "purpose": "Repaired revenue query"}, "id": "tc3"}
                ],
            ),
            # Turn 4: Attempt to record failed Q2 (rejected) + valid Q3 (accepted)
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "record_finding",
                        "args": {"kind": "headline", "template": "Bad {val} [{query_id}]", "values": {"val": 1}, "query_id": "Q2"},
                        "id": "tc4",
                    },
                    {
                        "name": "record_finding",
                        "args": {"kind": "headline", "template": "Total revenue is ${val:,.2f} [{query_id}]", "values": {"val": 5015.0}, "query_id": "Q3"},
                        "id": "tc5",
                    },
                ],
            ),
            AIMessage(content="Total revenue is $5,015.00 [Q3]."),
        ])

        run = run_langgraph_agent(
            question="What is total revenue?",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )

        self.assertEqual(run.status, "complete")
        self.assertEqual(len(run.queries), 3)
        self.assertIsNotNone(run.queries[0].error)  # Q1 failed execution
        self.assertIsNone(run.queries[1].error)     # Q2 ran but failed validation
        self.assertIsNone(run.queries[2].error)     # Q3 passed both
        # Only Q3 was recorded as a finding
        self.assertEqual(len(run.findings), 1)
        self.assertEqual(run.findings[0].query_id, "Q3")
        # Confirm retry trace events were emitted for both Q1 and Q2
        retry_events = [t for t in run.trace if t.event == "retry"]
        self.assertEqual(len(retry_events), 2)

    def test_3_strict_readonly_and_multistatement_sql_blocking(self):
        """Verifies comments/whitespace stripping, SELECT/WITH requirement, multi-statement
        semicolon blocking, and forbidden DML/DDL/PRAGMA/ATTACH keyword blocking."""
        # Direct unit checks on validate_readonly_sql
        self.assertIsNone(validate_readonly_sql("  -- lead comment\nSELECT 1;  "))
        self.assertIsNone(validate_readonly_sql("/* block */ WITH cte AS (SELECT 1) SELECT * FROM cte"))
        self.assertIsNone(validate_readonly_sql("SELECT 'a;b' AS txt FROM Orders"))

        blocked_cases = [
            "DELETE FROM Orders WHERE OrderID = 101",
            "DROP TABLE Orders",
            "UPDATE Orders SET Freight = 0",
            "INSERT INTO Orders VALUES (999, 'X', '2023-01-01', 'USA', 0)",
            "ALTER TABLE Orders ADD COLUMN hack TEXT",
            "CREATE TABLE hack (id INT)",
            "ATTACH DATABASE ':memory:' AS aux",
            "DETACH DATABASE aux",
            "PRAGMA table_info(Orders)",
            "SELECT * FROM Orders; DROP TABLE Orders;",
            "SELECT 1; SELECT 2",
            "/* comment */ DELETE FROM Orders",
        ]
        for sql in blocked_cases:
            err = validate_readonly_sql(sql)
            self.assertIsNotNone(err, f"Expected SQL to be blocked: {sql}")
            self.assertIn("SECURITY_VIOLATION", err)

        # End-to-end tool check: blocked SQL must not reach executor
        executed_sqls: List[str] = []

        def spy_executor(query_id: str, sql: str):
            executed_sqls.append(sql)
            return _threadsafe_mock_executor(query_id, sql)

        model = ScriptedChatModel([
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "run_sql_query", "args": {"sql": "SELECT 1; DROP TABLE Orders;", "purpose": "Inject"}, "id": "tc1"}
                ],
            ),
            AIMessage(content="I cannot execute unsafe SQL."),
        ])

        run = run_langgraph_agent(
            question="Run stacked SQL",
            chat_model=model,
            executor=spy_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )
        self.assertEqual(executed_sqls, [])
        self.assertEqual(run.queries, [])
        self.assertTrue(any(t.event == "error" for t in run.trace))

    def test_4a_consecutive_sql_failure_cap(self):
        """Verifies MAX_CONSECUTIVE_FAILURES (3) blocks a 4th consecutive failing SQL call
        even when the LLM rewords `purpose`, and verifies counter resets on success."""
        model = ScriptedChatModel([
            AIMessage(content="", tool_calls=[{"name": "run_sql_query", "args": {"sql": "SELECT * FROM BadTable1", "purpose": "Purpose A"}, "id": "tc1"}]),
            AIMessage(content="", tool_calls=[{"name": "run_sql_query", "args": {"sql": "SELECT * FROM BadTable2", "purpose": "Purpose B"}, "id": "tc2"}]),
            AIMessage(content="", tool_calls=[{"name": "run_sql_query", "args": {"sql": "SELECT * FROM BadTable3", "purpose": "Purpose C"}, "id": "tc3"}]),
            # 4th call must be blocked by consecutive_failure_cap without calling executor
            AIMessage(content="", tool_calls=[{"name": "run_sql_query", "args": {"sql": "SELECT * FROM Orders", "purpose": "Purpose D"}, "id": "tc4"}]),
            AIMessage(content="Stopping after consecutive failures."),
        ])

        run = run_langgraph_agent(
            question="Broken queries",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )

        # Only 3 queries should have actually hit the executor
        self.assertEqual(len(run.queries), MAX_CONSECUTIVE_FAILURES)
        self.assertEqual(run.status, "failed")
        # Verify the 4th tool output reported consecutive_failure_cap
        last_messages = model.invocations[-1]
        tool_msgs = [m for m in last_messages if isinstance(m, ToolMessage)]
        self.assertTrue(any("consecutive_failure_cap" in str(m.content) for m in tool_msgs))

    def test_4b_total_query_budget_and_consecutive_reset(self):
        """Verifies total query budget (MAX_TOTAL_QUERIES = 8) blocks the 9th query
        and that a successful query resets consecutive failures."""
        good_sql = "SELECT COUNT(*) AS cnt FROM Orders"
        bad_sql = "SELECT * FROM MissingTable"

        # 2 failures -> 1 success (resets consecutive_failures to 0) -> 2 failures -> 3 successes = 8 total
        # Then 9th call must be blocked with budget_exceeded
        calls = [
            (bad_sql, "fail 1"),
            (bad_sql, "fail 2"),
            (good_sql, "ok 1 (resets streak)"),
            (bad_sql, "fail 3"),
            (bad_sql, "fail 4"),
            (good_sql, "ok 2"),
            (good_sql, "ok 3"),
            (good_sql, "ok 4"),
            (good_sql, "9th query - over budget"),
        ]
        responses = [
            AIMessage(
                content="",
                tool_calls=[{"name": "run_sql_query", "args": {"sql": sql, "purpose": purp}, "id": f"tc{i}"}],
            )
            for i, (sql, purp) in enumerate(calls, start=1)
        ]
        responses.append(AIMessage(content="Summary after hitting query budget [Q3]."))

        model = ScriptedChatModel(responses)
        run = run_langgraph_agent(
            question="Run many queries",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
            recursion_limit=30,
        )

        self.assertEqual(len(run.queries), MAX_TOTAL_QUERIES)
        self.assertEqual(run.status, "partial")  # hit budget cap while having valid findings
        tool_msgs = [m for m in model.invocations[-1] if isinstance(m, ToolMessage)]
        self.assertTrue(any("budget_exceeded" in str(m.content) for m in tool_msgs))

    def test_5a_immediate_clarify_terminal_exit_without_extra_llm_turn(self):
        """Verifies request_clarification sets status='clarify' and exits graph immediately
        without invoking the LLM a second time."""
        model = ScriptedChatModel([
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "request_clarification",
                        "args": {"message": "Which metric and time period would you like to analyze?"},
                        "id": "tc1",
                    }
                ],
            ),
            # Should NEVER be reached
            AIMessage(content="This extra turn should never execute."),
        ])

        run = run_langgraph_agent(
            question="How are we doing?",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )

        self.assertEqual(run.status, "clarify")
        self.assertIsNone(run.plan)
        self.assertEqual(run.error, "Which metric and time period would you like to analyze?")
        # Exactly 1 LLM turn: post-tool edge routed directly to END
        self.assertEqual(len(model.invocations), 1)
        md = reporter.generate_markdown_report(run)
        self.assertIn("Which metric and time period", md)

    def test_5b_immediate_refused_terminal_exit_without_extra_llm_turn(self):
        """Verifies refuse_request sets status='refused' and exits graph immediately
        without invoking the LLM a second time."""
        model = ScriptedChatModel([
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "refuse_request",
                        "args": {"reason": "Destructive DELETE requests are blocked by read-only policy."},
                        "id": "tc1",
                    }
                ],
            ),
            # Should NEVER be reached
            AIMessage(content="This extra turn should never execute."),
        ])

        run = run_langgraph_agent(
            question="Delete all orders from 1997",
            chat_model=model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )

        self.assertEqual(run.status, "refused")
        self.assertIsNone(run.plan)
        self.assertIn("DELETE", run.error or "")
        # Exactly 1 LLM turn: post-tool edge routed directly to END
        self.assertEqual(len(model.invocations), 1)
        md = reporter.generate_markdown_report(run)
        self.assertIn("Request Refused", md)

    def test_6_rate_limit_and_readonly_cache_error_handling(self):
        """Verifies graceful 429 rate-limit handling and CACHE_MODE=readonly guard."""
        # Case A: 429 on first turn -> status='failed'
        rate_limited_model = ScriptedChatModel([
            RuntimeError("429 ResourceExhausted: Quota exceeded")
        ])
        run_fail = run_langgraph_agent(
            question="What was revenue?",
            chat_model=rate_limited_model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )
        self.assertEqual(run_fail.status, "failed")
        self.assertIn("rate limit", (run_fail.error or "").lower())

        # Case B: 429 after recording a finding -> status='partial'
        sql_ok = "SELECT COUNT(*) AS cnt FROM Orders"
        partial_model = ScriptedChatModel([
            AIMessage(content="", tool_calls=[{"name": "run_sql_query", "args": {"sql": sql_ok, "purpose": "Count"}, "id": "tc1"}]),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "record_finding",
                        "args": {"kind": "headline", "template": "Total orders: {cnt} [{query_id}]", "values": {"cnt": 4}, "query_id": "Q1"},
                        "id": "tc2",
                    }
                ],
            ),
            RuntimeError("429 rate limit exceeded"),
        ])
        run_partial = run_langgraph_agent(
            question="Count orders",
            chat_model=partial_model,
            executor=_threadsafe_mock_executor,
            validator=mock_validator,
            retriever=_fake_retriever,
        )
        self.assertEqual(run_partial.status, "partial")
        self.assertEqual(len(run_partial.findings), 1)
        self.assertIn("rate limit", (run_partial.error or "").lower())

        # Case C: CACHE_MODE=readonly guard in build_chat_model()
        prev_cache_mode = os.environ.get("CACHE_MODE")
        try:
            os.environ["CACHE_MODE"] = "readonly"
            with self.assertRaises(LLMError) as ctx:
                build_chat_model()
            self.assertIn("readonly", str(ctx.exception).lower())
        finally:
            if prev_cache_mode is None:
                os.environ.pop("CACHE_MODE", None)
            else:
                os.environ["CACHE_MODE"] = prev_cache_mode


if __name__ == "__main__":
    unittest.main()
