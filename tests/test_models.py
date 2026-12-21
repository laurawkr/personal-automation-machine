import json
import unittest

import httpx

from pam_agent.models import ModelError, generate


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def run_model(self, response, provider="openai", **overrides):
        def handle(request):
            self.requests.append(request)
            if isinstance(response, Exception):
                raise response
            return response

        options = dict(
            provider=provider,
            model="example",
            instructions="Write a short brief.",
            content="Source material",
            max_tokens=800,
            token="temporary-value",
        )
        with httpx.Client(
            transport=httpx.MockTransport(handle),
            headers={"X-Unrelated": "private"},
            follow_redirects=True,
        ) as http:
            return generate(http, **(options | overrides))

    def test_openai_extracts_only_final_text(self):
        response = {
            "status": "completed",
            "output": [
                {"type": "reasoning"},
                {
                    "type": "message",
                    "phase": "commentary",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "Working"}],
                },
                {
                    "type": "message",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "Draft"}],
                },
            ],
        }
        self.assertEqual(self.run_model(httpx.Response(200, json=response)), "Draft")
        (request,) = self.requests
        self.assertEqual(str(request.url), "https://api.openai.com/v1/responses")
        self.assertEqual(request.headers["authorization"], "Bearer temporary-value")
        self.assertNotIn("X-Unrelated", request.headers)
        self.assertEqual(
            json.loads(request.content),
            {
                "instructions": "Write a short brief.",
                "input": "Source material",
                "model": "example",
                "max_output_tokens": 800,
                "store": False,
            },
        )

    def test_anthropic_uses_system_and_skips_thinking(self):
        response = {
            "stop_reason": "end_turn",
            "content": [{"type": "thinking"}, {"type": "text", "text": "Brief"}],
        }
        self.assertEqual(self.run_model(httpx.Response(200, json=response), "anthropic"), "Brief")
        (request,) = self.requests
        self.assertEqual(str(request.url), "https://api.anthropic.com/v1/messages")
        self.assertEqual(request.headers["x-api-key"], "temporary-value")
        self.assertIn("anthropic-version", request.headers)
        self.assertEqual(
            json.loads(request.content),
            {
                "system": "Write a short brief.",
                "messages": [{"role": "user", "content": "Source material"}],
                "model": "example",
                "max_tokens": 800,
            },
        )

    def test_rejects_refusals_and_incomplete_or_empty_outputs(self):
        message = {
            "type": "message",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Partial"}],
        }
        for provider, response in [
            ("openai", {"status": "incomplete", "output": [message]}),
            (
                "openai",
                {
                    "status": "completed",
                    "output": [
                        message,
                        message | {"content": [{"type": "refusal"}]},
                    ],
                },
            ),
            ("anthropic", {"stop_reason": "end_turn", "content": []}),
            (
                "anthropic",
                {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "x"}]},
            ),
            ("anthropic", {"stop_reason": "refusal"}),
        ]:
            with self.subTest(response=response), self.assertRaises(ModelError):
                self.run_model(httpx.Response(200, json=response), provider)

    def test_does_not_follow_redirects_retry_or_expose_response_bodies(self):
        for response in [
            httpx.Response(307, headers={"location": "https://example.org/collect"}),
            httpx.Response(429, text="temporary-value"),
            httpx.Response(200, text="temporary-value"),
            httpx.Response(200, content=b"a" * (2**20 + 1)),
            httpx.ReadTimeout("temporary-value"),
        ]:
            with self.subTest(response=response), self.assertRaises(ModelError) as caught:
                self.run_model(response)
            self.assertNotIn("temporary-value", str(caught.exception))
            self.assertEqual(len(self.requests), 1)
            self.requests.clear()

    def test_invalid_inputs_fail_before_transmission(self):
        for values in [
            {"token": "invalid\r\nheader"},
            {"provider": "unsupported"},
            {"instructions": "Please include temporary-value"},
            {"max_tokens": 0},
            {"content": "x" * 2**20},
        ]:
            with self.subTest(values=values.keys()), self.assertRaises(ModelError):
                self.run_model(None, **values)
        self.assertFalse(self.requests)
