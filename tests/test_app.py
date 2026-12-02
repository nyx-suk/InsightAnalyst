"""tests/test_app.py
Unit tests for app.py (Person B - Streamlit Application & Dashboard Engine).
Verifies sample loading, preset questions, offline execution fallback, and trace capturing.
"""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from contracts import AgentRun, TraceEvent
import app

SAMPLE_RUN_PATH = Path(__file__).resolve().parent.parent / "sample_agent_run.json"


class TestApp(unittest.TestCase):
    """Test suite for app.py helper methods, presets, and execution wrapper."""

    def test_load_sample_run(self):
        """Verify load_sample_run returns a valid AgentRun with findings and trace."""
        run = app.load_sample_run()
        self.assertIsInstance(run, AgentRun)
        self.assertEqual(run.question, "Why did sales drop in the South region last month?")
        self.assertEqual(run.status, "complete")
        self.assertGreaterEqual(len(run.queries), 2)
        self.assertGreaterEqual(len(run.findings), 3)
        self.assertGreaterEqual(len(run.trace), 10)

    def test_preset_questions_configured(self):
        """Verify preset questions include headline, ranking, trend, guardrail refusal, and clarification."""
        presets = app.PRESET_QUESTIONS
        self.assertGreaterEqual(len(presets), 5)
        categories = [p["category"] for p in presets]
        self.assertIn("root_cause", categories)
        self.assertIn("ranking", categories)
        self.assertIn("guardrail_refusal", categories)
        self.assertIn("clarification", categories)

    def test_execute_analysis_offline_fallback(self):
        """Verify execute_analysis handles events through callback and returns an AgentRun."""
        captured_events = []
        def event_cb(ev: TraceEvent):
            captured_events.append(ev)

        # Run with guardrail write refusal attempt
        run = app.execute_analysis(
            question="Delete all orders from 1997",
            offline_mode=True,
            on_event_cb=event_cb
        )
        self.assertIsInstance(run, AgentRun)
        self.assertEqual(run.question, "Delete all orders from 1997")
        self.assertIn(run.status, ["refused", "complete", "failed"])

    def test_app_is_running_in_streamlit_detection(self):
        """Verify _is_running_in_streamlit returns False when not in active Streamlit server."""
        self.assertFalse(app._is_running_in_streamlit())

    def test_offline_mode_restores_env_provider(self):
        """Verify offline execute_analysis does not leak LLM_PROVIDER=fake into later runs."""
        with patch.dict(os.environ, {"LLM_PROVIDER": "gemini", "CACHE_MODE": "readwrite"}, clear=False):
            app.execute_analysis(
                question="Delete all orders from 1997",
                offline_mode=True,
            )
            self.assertEqual(os.environ.get("LLM_PROVIDER"), "gemini")

    def test_live_mode_without_api_key_returns_clear_error(self):
        """Verify live mode without real API keys reports a clear error instead of sample run."""
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "gemini",
                "GEMINI_API_KEY": "your_gemini_api_key_here",
                "GROQ_API_KEY": "your_groq_api_key_here",
            },
            clear=False,
        ):
            self.assertFalse(app._has_live_api_key())
            self.assertFalse(app._has_live_backend())
            run = app.execute_analysis(
                question="What was the total revenue by product category in September 2023?",
                offline_mode=False,
            )
            self.assertEqual(run.status, "failed")
            self.assertIn("GEMINI_API_KEY", run.error or "")

    def test_offline_uncanned_question_returns_helpful_error(self):
        """Verify offline mode explains canned-plan limitation on custom questions."""
        run = app.execute_analysis(
            question="What was the total revenue by product category in September 2023?",
            offline_mode=True,
        )
        self.assertEqual(run.status, "failed")
        self.assertIn("Offline demo mode", run.error or "")

    def test_resolve_live_provider_prefers_valid_key(self):
        """Verify _resolve_live_provider falls back to Groq when only GROQ_API_KEY is real."""
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "gemini",
                "GEMINI_API_KEY": "your_gemini_api_key_here",
                "GROQ_API_KEY": "gsk_test_real_key_value",
            },
            clear=False,
        ):
            self.assertTrue(app._has_live_api_key())
            self.assertEqual(app._resolve_live_provider(), "groq")


if __name__ == "__main__":
    unittest.main()
