"""Tests for the Claude client wrapper. No test reaches the network: get_client is always patched."""

import logging
import os
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx2
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase

from intelligence import llm

FAKE_KEY = "sk-ant-test-not-a-real-key-123"
REAL_GET_CLIENT = llm.get_client  # captured before any test patches it
_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


def fake_response(text, *, stop_reason="end_turn", model="claude-opus-5-5", input_tokens=120, output_tokens=40,
                  stop_details=None):
    """An object shaped like an SDK Message: a thinking block, then a text block."""
    blocks = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        blocks.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=blocks,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
        model=model,
    )


def status_error(cls, status):
    # The message deliberately contains the fake key: it must never leak out.
    return cls(f"upstream said no for {FAKE_KEY}", response=httpx2.Response(status, request=_REQUEST), body=None)


def quiet_logs(test):
    """Keep expected warnings out of the test output; assertLogs still captures them."""
    for patcher in (
        mock.patch.object(llm.logger, "propagate", False),
        mock.patch.object(llm.logger, "handlers", [logging.NullHandler()]),
    ):
        patcher.start()
        test.addCleanup(patcher.stop)


class LLMTestCase(SimpleTestCase):
    """Starts each test with no credentials, a closed circuit, and a client that refuses to be used."""

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            os.environ.pop(name, None)
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = mock.MagicMock()
        self.client.beta.messages.create.side_effect = AssertionError("unexpected model call")
        patcher = mock.patch("intelligence.llm.get_client", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        quiet_logs(self)

    def configure(self, *, response=None, error=None):
        os.environ["ANTHROPIC_API_KEY"] = FAKE_KEY
        create = self.client.beta.messages.create
        create.side_effect = error
        create.return_value = response
        return create


class ConfigurationTests(LLMTestCase):
    def test_llm_configured_reads_either_credential(self):
        self.assertFalse(llm.llm_configured())
        os.environ["ANTHROPIC_API_KEY"] = "   "
        self.assertFalse(llm.llm_configured())
        os.environ["ANTHROPIC_API_KEY"] = FAKE_KEY
        self.assertTrue(llm.llm_configured())
        del os.environ["ANTHROPIC_API_KEY"]
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "token-for-tests"
        self.assertTrue(llm.llm_configured())

    def test_llm_status_values(self):
        self.assertEqual(llm.llm_status(), "not_configured")
        self.configure(error=anthropic.APIConnectionError(request=_REQUEST))
        self.assertEqual(llm.llm_status(), "configured")
        for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD):
            with self.assertRaises(llm.LLMConnectionError):
                llm.complete_text("system", "hello")
        self.assertEqual(llm.llm_status(), "circuit_open")
        self.assertNotIn(FAKE_KEY, llm.llm_status())

    def test_llm_status_never_raises(self):
        os.environ["ANTHROPIC_API_KEY"] = FAKE_KEY
        with mock.patch("intelligence.llm.cache.get", side_effect=RuntimeError("cache down")):
            self.assertEqual(llm.llm_status(), "configured")

    def test_not_configured_raises_unavailable_without_calling(self):
        with self.assertRaises(llm.LLMUnavailable):
            llm.complete_json("system", "hello", SCHEMA)
        self.client.beta.messages.create.assert_not_called()

    def test_get_client_uses_timeout_and_one_retry(self):
        REAL_GET_CLIENT.cache_clear()
        self.addCleanup(REAL_GET_CLIENT.cache_clear)
        with mock.patch("intelligence.llm.anthropic.Anthropic") as constructor:
            first, second = REAL_GET_CLIENT(), REAL_GET_CLIENT()
        constructor.assert_called_once_with(timeout=settings.MEMORYOS_LLM_TIMEOUT_SECONDS, max_retries=1)
        self.assertIs(first, second)


class SuccessTests(LLMTestCase):
    def test_complete_json_success_and_request_shape(self):
        create = self.configure(response=fake_response('{"answer": "yes"}', model="claude-opus-5-5"))
        result = llm.complete_json("SYSTEM", "USER", SCHEMA)
        self.assertEqual(result.data, {"answer": "yes"})
        self.assertEqual(result.text, '{"answer": "yes"}')
        self.assertEqual(result.model, "claude-opus-5-5")
        self.assertEqual((result.input_tokens, result.output_tokens), (120, 40))
        self.assertGreaterEqual(result.latency_ms, 0)

        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["model"], settings.MEMORYOS_LLM_MODEL)
        self.assertEqual(kwargs["max_tokens"], 16000)
        self.assertEqual(kwargs["betas"], [llm.FALLBACK_BETA])
        self.assertEqual(kwargs["fallbacks"], "default")
        self.assertEqual(kwargs["system"], "SYSTEM")
        self.assertEqual(kwargs["messages"], [{"role": "user", "content": "USER"}])
        self.assertEqual(
            kwargs["output_config"], {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}
        )
        for forbidden in ("thinking", "temperature", "top_p"):
            self.assertNotIn(forbidden, kwargs)

    def test_complete_text_skips_thinking_and_omits_format(self):
        create = self.configure(response=fake_response("Plain answer.", model="claude-opus-4-8"))
        result = llm.complete_text("SYSTEM", "USER")
        self.assertIsNone(result.data)
        self.assertEqual(result.text, "Plain answer.")
        self.assertEqual(result.model, "claude-opus-4-8")  # the server-side fallback model answered
        self.assertEqual(create.call_args.kwargs["output_config"], {"effort": "low"})

    def test_success_resets_failure_count(self):
        create = self.configure(error=anthropic.APIConnectionError(request=_REQUEST))
        for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD - 1):
            with self.assertRaises(llm.LLMError):
                llm.complete_text("s", "u")
        create.side_effect = None
        create.return_value = fake_response("ok")
        llm.complete_text("s", "u")
        create.side_effect = anthropic.APIConnectionError(request=_REQUEST)
        for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD - 1):
            with self.assertRaises(llm.LLMConnectionError):
                llm.complete_text("s", "u")
        self.assertEqual(llm.llm_status(), "configured")


class FailureTests(LLMTestCase):
    def test_refusal_is_checked_before_content(self):
        self.configure(
            response=fake_response(
                '{"answer": "should not be read"}',
                stop_reason="refusal",
                stop_details=SimpleNamespace(type="refusal", category="cyber", explanation=None),
            )
        )
        with self.assertRaises(llm.LLMRefused) as caught:
            llm.complete_json("s", "u", SCHEMA)
        self.assertEqual(caught.exception.input_tokens, 120)
        self.assertEqual(caught.exception.model, "claude-opus-5-5")

    def test_refusals_do_not_open_the_circuit(self):
        self.configure(response=fake_response("", stop_reason="refusal"))
        for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD + 1):
            with self.assertRaises(llm.LLMRefused):
                llm.complete_text("s", "u")
        self.assertEqual(llm.llm_status(), "configured")

    def test_max_tokens_is_a_failure(self):
        self.configure(response=fake_response('{"answer": "cut', stop_reason="max_tokens"))
        with self.assertRaises(llm.LLMTruncated):
            llm.complete_json("s", "u", SCHEMA)

    def test_bad_json_is_a_failure(self):
        self.configure(response=fake_response("not json at all"))
        with self.assertRaises(llm.LLMBadOutput) as caught:
            llm.complete_json("s", "u", SCHEMA)
        self.assertEqual(caught.exception.raw_text, "not json at all")
        self.configure(response=fake_response('["a list", "not an object"]'))
        with self.assertRaises(llm.LLMBadOutput):
            llm.complete_json("s", "u", SCHEMA)

    def test_empty_text_is_a_failure(self):
        self.configure(response=fake_response(None))
        with self.assertRaises(llm.LLMBadOutput):
            llm.complete_text("s", "u")

    def test_api_errors_map_to_safe_errors(self):
        cases = [
            (status_error(anthropic.AuthenticationError, 401), llm.LLMAuthError),
            (status_error(anthropic.PermissionDeniedError, 403), llm.LLMAuthError),
            (status_error(anthropic.NotFoundError, 404), llm.LLMAPIError),
            (status_error(anthropic.BadRequestError, 400), llm.LLMAPIError),
            (status_error(anthropic.RateLimitError, 429), llm.LLMRateLimited),
            (status_error(anthropic.InternalServerError, 500), llm.LLMAPIError),
            (anthropic.APITimeoutError(request=_REQUEST), llm.LLMConnectionError),
            (anthropic.APIConnectionError(request=_REQUEST), llm.LLMConnectionError),
        ]
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                llm.reset_circuit()
                self.configure(error=error)
                with self.assertLogs("memoryos.llm", level="WARNING") as logs:
                    with self.assertRaises(expected) as caught:
                        llm.complete_text("secret system prompt", "secret user text")
                message = str(caught.exception)
                self.assertNotIn(FAKE_KEY, message)
                self.assertLess(len(message), 120)
                joined = "\n".join(logs.output)
                self.assertNotIn(FAKE_KEY, joined)
                self.assertNotIn("secret user text", joined)
                self.assertNotIn("secret system prompt", joined)


class CircuitBreakerTests(LLMTestCase):
    def test_opens_after_three_failures_and_stops_calling(self):
        create = self.configure(error=status_error(anthropic.InternalServerError, 500))
        for _ in range(3):
            with self.assertRaises(llm.LLMAPIError):
                llm.complete_text("s", "u")
        with self.assertRaises(llm.LLMUnavailable):
            llm.complete_text("s", "u")
        self.assertEqual(create.call_count, 3)
        self.assertEqual(llm.llm_status(), "circuit_open")

    def test_closes_after_the_open_period(self):
        create = self.configure(error=anthropic.APIConnectionError(request=_REQUEST))
        start = 1_000_000.0
        with mock.patch("intelligence.llm._now", return_value=start):
            for _ in range(3):
                with self.assertRaises(llm.LLMConnectionError):
                    llm.complete_text("s", "u")
            self.assertTrue(llm.circuit_open())
        with mock.patch("intelligence.llm._now", return_value=start + llm.CIRCUIT_OPEN_SECONDS + 1):
            self.assertFalse(llm.circuit_open())
            create.side_effect = None
            create.return_value = fake_response("back")
            self.assertEqual(llm.complete_text("s", "u").text, "back")

    def test_failures_outside_the_window_do_not_count(self):
        self.configure(error=anthropic.APIConnectionError(request=_REQUEST))
        for offset in (0, 61, 122):
            with mock.patch("intelligence.llm._now", return_value=1_000_000.0 + offset):
                with self.assertRaises(llm.LLMConnectionError):
                    llm.complete_text("s", "u")
        with mock.patch("intelligence.llm._now", return_value=1_000_123.0):
            self.assertFalse(llm.circuit_open())
