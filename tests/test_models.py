import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from pam_agent.models import ModelError, count_input, generate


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

    def test_count_uses_exact_prompt_and_rejects_invalid_responses(self):
        options = dict(
            model="example", token="temporary-value", instructions="Draft", content="Text"
        )
        valid = {"object": "response.input_tokens", "input_tokens": 13}
        reply = valid

        def handle(request):
            self.requests.append(request)
            return httpx.Response(200, json=reply)

        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            self.assertEqual(count_input(http, **options), 13)
            (request,) = self.requests
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://api.openai.com/v1/responses/input_tokens")
            self.assertEqual(request.headers["authorization"], "Bearer temporary-value")
            self.assertEqual(
                json.loads(request.content),
                {"model": "example", "instructions": "Draft", "input": "Text"},
            )
            with self.assertRaises(ModelError):
                count_input(http, **(options | {"content": options["token"]}))
            self.assertEqual(len(self.requests), 1)
            for reply in [valid | {"input_tokens": False}, {"input_tokens": 13}]:
                with self.subTest(reply=reply), self.assertRaises(ModelError):
                    count_input(http, **options)

    def test_meter_before_parsing_final_text_including_refusals_and_incomplete_output(self):
        for status, kind in [
            ("completed", "output_text"),
            ("completed", "refusal"),
            ("incomplete", "output_text"),
        ]:
            with self.subTest(status=status, kind=kind):
                record = Mock()
                response = httpx.Response(
                    200,
                    json={
                        "status": status,
                        "service_tier": "default",
                        "usage": {
                            "input_tokens": 36,
                            "output_tokens": 18,
                            "output_tokens_details": {"reasoning_tokens": 12},
                        },
                        "output": [
                            {
                                "type": "message",
                                "status": status,
                                "content": [{"type": kind, "text": "Draft"}],
                            }
                        ],
                    },
                )
                if status == "completed" and kind == "output_text":
                    self.assertEqual(self.run_model(response, on_usage=record), "Draft")
                else:
                    with self.assertRaises(ModelError):
                        self.run_model(response, on_usage=record)
                record.assert_called_once_with(36, 18)
                payload = json.loads(self.requests[-1].content)
                self.assertEqual(payload["service_tier"], "default")
                self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})

    def test_unverifiable_charges_leave_reservation_unsettled(self):
        usage = {"input_tokens": 8, "output_tokens": 1}
        record = Mock()
        with self.assertRaises(ModelError):
            self.run_model(None, "anthropic", on_usage=record)
        self.assertFalse(self.requests)
        for tier, counts in [
            ("priority", usage),
            (None, usage),
            ("default", None),
            ("default", {"input_tokens": 1}),
            ("default", usage | {"input_tokens": -1}),
            ("default", usage | {"input_tokens": 0}),
            ("default", usage | {"output_tokens": True}),
        ]:
            with self.subTest(tier=tier, usage=counts), self.assertRaises(ModelError):
                response = httpx.Response(200, json={"service_tier": tier, "usage": counts})
                self.run_model(response, on_usage=record)
        record.assert_not_called()

    def test_codex_uses_isolated_cli_and_never_inherits_integration_keys(self):
        captured = {}

        def start(command, **kwargs):
            captured.update(command=command, **kwargs)
            process = Mock(returncode=0)

            def communicate(prompt, timeout):
                captured.update(prompt=prompt, timeout=timeout)
                Path(command[command.index("-o") + 1]).write_text("Subscription answer")

            process.communicate.side_effect = communicate
            return process

        with (
            patch.dict(
                os.environ,
                {
                    "PAM_JIRA_TOKEN": "private-jira",
                    "OPENAI_API_KEY": "private-api",
                    "GH_TOKEN": "private-github",
                    "BASH_ENV": "/unsafe/startup",
                },
            ),
            patch("pam_agent.models.shutil.which", return_value="/opt/bin/codex"),
            patch("pam_agent.models.subprocess.Popen", side_effect=start),
        ):
            result = self.run_model(None, "codex", token="", codex_home="/opt/pam/codex")
        self.assertEqual(result, "Subscription answer")
        self.assertFalse(self.requests)
        self.assertEqual(set(captured["env"]) - {"PATH", "HOME", "LANG"}, {"CODEX_HOME"})
        self.assertEqual(captured["env"]["CODEX_HOME"], "/opt/pam/codex")
        self.assertTrue(captured["start_new_session"])
        self.assertEqual(captured["timeout"], 300)
        self.assertIn("Source material", captured["prompt"])
        command = captured["command"]
        self.assertEqual(command[-1], "-")
        self.assertIn("--strict-config", command)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("--ignore-rules", command)
        self.assertIn('default_permissions="pam"', command)
        self.assertIn(
            'permissions.pam.filesystem={":minimal"="read",":workspace_roots"="read"}', command
        )
        self.assertIn("permissions.pam.network.enabled=false", command)
        self.assertIn('forced_login_method="chatgpt"', command)
        self.assertEqual(command[command.index("-C") + 1], captured["cwd"])
        self.assertFalse(Path(captured["cwd"]).exists())

    def test_codex_failure_or_obsolete_cli_has_no_api_fallback(self):
        for result in (None, "/opt/bin/codex"):
            with (
                self.subTest(executable=result),
                patch("pam_agent.models.shutil.which", return_value=result),
                patch("pam_agent.models.subprocess.Popen", return_value=Mock(returncode=2)),
                self.assertRaises(ModelError),
            ):
                self.run_model(None, "codex", token="")
        self.assertFalse(self.requests)

    def test_codex_timeout_stops_process_group_and_rejects_api_metering(self):
        process = Mock(pid=88221)
        process.communicate.side_effect = subprocess.TimeoutExpired("codex", 300)
        with (
            patch("pam_agent.models.shutil.which", return_value="/opt/bin/codex"),
            patch("pam_agent.models.subprocess.Popen", return_value=process) as start,
            patch("pam_agent.models.os.killpg") as kill,
        ):
            with self.assertRaisesRegex(ModelError, "five minute"):
                self.run_model(None, "codex", token="")
            kill.assert_called_once()
            process.wait.assert_called_once()
            start.reset_mock()
            for overrides in ({"token": "private-key"}, {"token": "", "on_usage": Mock()}):
                with self.assertRaises(ModelError):
                    self.run_model(None, "codex", **overrides)
            start.assert_not_called()
        self.assertFalse(self.requests)
