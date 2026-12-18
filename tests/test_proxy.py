"""Unit tests for core/proxy pure-Python logic."""

import gzip
import json
import os
import sys
import tempfile
import unittest

PROXY_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "core", "proxy"))
if PROXY_DIR not in sys.path:
    sys.path.insert(0, PROXY_DIR)

import code_mode_limits  # noqa: E402
import egress_filter  # noqa: E402
import usage_meter  # noqa: E402


class TestAgentIdentity(unittest.TestCase):
    def test_extracts_agent_from_bearer_or_api_key(self):
        self.assertEqual(
            usage_meter.agent_identity({"authorization": "Bearer local-proxy-worker-7"}),
            "worker-7",
        )
        self.assertEqual(
            usage_meter.agent_identity({"x-api-key": "local-proxy-coder"}),
            "coder",
        )
        self.assertEqual(
            usage_meter.agent_identity({"api-key": "local-proxy-tester"}),
            "tester",
        )

    def test_prevents_final_evaluation_spoofing(self):
        self.assertEqual(
            usage_meter.agent_identity({"authorization": f"Bearer local-proxy-{usage_meter.FINAL_LABEL}"}),
            "unlabelled",
        )
        self.assertEqual(
            usage_meter.agent_identity({"x-api-key": "local-proxy-no-auth"}),
            "unlabelled",
        )

    def test_unlabelled_when_missing_or_wrong_prefix(self):
        self.assertEqual(usage_meter.agent_identity({}), "unlabelled")
        self.assertEqual(usage_meter.agent_identity({"authorization": "Bearer sk-123"}), "unlabelled")
        self.assertEqual(usage_meter.agent_identity({"x-api-key": "local-proxy-"}), "unlabelled")


class TestParseUsage(unittest.TestCase):
    def test_messages_json_sums_cache_into_input_tokens(self):
        body = json.dumps({
            "usage": {
                "input_tokens": 100,
                "cache_read_input_tokens": 40,
                "cache_creation_input_tokens": 10,
                "output_tokens": 25,
            }
        }).encode()
        parsed = usage_meter.parse_usage("/v1/messages", "application/json", body)
        self.assertEqual(parsed, {
            "input_tokens": 150,
            "cached_input_tokens": 40,
            "cache_creation_input_tokens": 10,
            "output_tokens": 25,
            "reasoning_tokens": 0,
        })

    def test_chat_completions_gzip_json(self):
        raw = json.dumps({
            "usage": {
                "prompt_tokens": 200,
                "prompt_tokens_details": {"cached_tokens": 50},
                "completion_tokens": 30,
                "completion_tokens_details": {"reasoning_tokens": 12},
            }
        }).encode()
        parsed = usage_meter.parse_usage(
            "/v1/chat/completions", "application/json", gzip.compress(raw), "gzip"
        )
        self.assertEqual(parsed, {
            "input_tokens": 200,
            "cached_input_tokens": 50,
            "cache_creation_input_tokens": 0,
            "output_tokens": 30,
            "reasoning_tokens": 12,
        })

    def test_messages_sse_merges_start_and_delta(self):
        sse = (
            'event: message_start\n'
            'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":5,"output_tokens":1}}}\n\n'
            'event: message_delta\n'
            'data: {"type":"message_delta","usage":{"output_tokens":42}}\n\n'
            'data: [DONE]\n'
        ).encode()
        parsed = usage_meter.parse_usage("/v1/messages", "text/event-stream", sse)
        self.assertEqual(parsed, {
            "input_tokens": 15,
            "cached_input_tokens": 5,
            "cache_creation_input_tokens": 0,
            "output_tokens": 42,
            "reasoning_tokens": 0,
        })

    def test_responses_sse(self):
        sse = (
            'data: {"type":"response.completed","response":{"usage":{"input_tokens":80,"output_tokens":20,"output_tokens_details":{"reasoning_tokens":7}}}}\n'
        ).encode()
        parsed = usage_meter.parse_usage("/v1/responses", "text/event-stream", sse)
        self.assertEqual(parsed["input_tokens"], 80)
        self.assertEqual(parsed["output_tokens"], 20)
        self.assertEqual(parsed["reasoning_tokens"], 7)


class TestUsageLedger(unittest.TestCase):
    def test_records_and_excludes_final_evaluation_from_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "sub", "usage.jsonl")
            ledger = usage_meter.UsageLedger(log_path)
            ledger.record("agent-1", "/v1/responses", 200, "gpt-5", {
                "input_tokens": 100,
                "cached_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 50,
                "reasoning_tokens": 0,
            })
            ledger.record(usage_meter.FINAL_LABEL, "/raw-final/v1/responses", 200, "gpt-5", {
                "input_tokens": 1000,
                "cached_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 500,
                "reasoning_tokens": 0,
            })
            self.assertEqual(ledger.budget_tokens(), 150)

            reloaded = usage_meter.UsageLedger(log_path)
            self.assertEqual(reloaded.budget_tokens(), 150)
            snap = reloaded.snapshot()
            self.assertEqual(snap["team"]["requests"], 2)
            self.assertEqual(snap["team"]["input_tokens"], 1100)


class TestCodeModeLimits(unittest.TestCase):
    def test_limit_tool_outputs_truncates_utf8_string(self):
        payload = {
            "input": [
                {"type": "function_call_output", "output": "a" * 500},
            ]
        }
        changed = code_mode_limits.limit_tool_outputs(payload, 120)
        self.assertTrue(changed)
        out = payload["input"][0]["output"]
        self.assertLessEqual(len(out.encode("utf-8")), 120)
        self.assertIn("Tool output truncated", out)

    def test_has_code_mode_tools_detects_namespace_and_flat(self):
        self.assertTrue(code_mode_limits.has_code_mode_tools({
            "tools": [{"type": "namespace", "name": "functions", "tools": [{"name": "exec"}]}]
        }))
        self.assertTrue(code_mode_limits.has_code_mode_tools({
            "tools": [{"type": "function", "name": "functions.wait"}]
        }))
        self.assertFalse(code_mode_limits.has_code_mode_tools({
            "tools": [{"type": "function", "name": "read_file"}]
        }))


class TestEgressFilter(unittest.TestCase):
    def test_domain_name_normalization(self):
        self.assertEqual(egress_filter.domain_name("https://Pkg.Example.com/path"), "pkg.example.com")
        self.assertEqual(egress_filter.domain_name("*.example.com:443"), "example.com")

    def test_is_allowed_checks_ports_subdomains_and_blocks_ips(self):
        domains = egress_filter.allowed_domains("*.custom.org")
        self.assertTrue(egress_filter.is_allowed("pypi.org", 443, domains))
        self.assertTrue(egress_filter.is_allowed("sub.custom.org", 80, domains))
        self.assertFalse(egress_filter.is_allowed("evil.com", 443, domains))
        self.assertFalse(egress_filter.is_allowed("pypi.org", 8080, domains))
        self.assertFalse(egress_filter.is_allowed("127.0.0.1", 443, domains))
        self.assertFalse(egress_filter.is_allowed("[::1]", 443, domains))


if __name__ == "__main__":
    unittest.main()
