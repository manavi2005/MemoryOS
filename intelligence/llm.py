"""Claude client for the MemoryOS language features.

Everything that talks to the language model goes through this module, so the
rules that keep those features safe and cheap live in one place:

* The model never acts. Callers get data back (JSON that a schema describes,
  or text) and decide what to do with it after their own validation.
* Effort is "low" on every request. That is the cost control for a model that
  always thinks.
* Server-side refusal fallback is enabled, and a final ``refusal`` or
  ``max_tokens`` stop is treated as a failure before any content is read.
* A circuit breaker stored in the Django cache stops calls for a minute after
  repeated failures, so a broken key or an outage costs three slow requests,
  not one per page view.
* Errors are mapped to ``LLMError`` subclasses with short messages that are
  safe to show to an operator. Prompts, API keys, and request headers are
  never logged.

Tests patch ``get_client`` (or ``complete_json`` / ``complete_text`` in the
calling module) and never reach the network.
"""

import json
import logging
import os
import time
from dataclasses import dataclass
from functools import lru_cache

import anthropic
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("memoryos.llm")

# Server-side refusal fallback: if the primary model declines, the API retries
# the same request on a fallback model it picks by refusal category.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
EFFORT = "low"
DEFAULT_MAX_TOKENS = 16000

# Circuit breaker: CIRCUIT_FAILURE_THRESHOLD failures within
# CIRCUIT_WINDOW_SECONDS open the circuit for CIRCUIT_OPEN_SECONDS.
CIRCUIT_FAILURE_THRESHOLD = 3
CIRCUIT_WINDOW_SECONDS = 60
CIRCUIT_OPEN_SECONDS = 60
_FAILURES_KEY = "memoryos:llm:failures"
_OPEN_UNTIL_KEY = "memoryos:llm:open_until"


class LLMError(Exception):
    """A language model request failed. ``str(exc)`` is safe to show to operators.

    When the API answered (a refusal, a truncated or malformed reply), the
    attributes carry what that answer cost so callers can log it honestly.
    """

    code = "error"

    def __init__(self, message, *, model="", input_tokens=0, output_tokens=0, latency_ms=0, raw_text=""):
        super().__init__(message)
        self.message = message
        self.model = model
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.latency_ms = latency_ms
        self.raw_text = raw_text


class LLMUnavailable(LLMError):
    """No request was made: the model is not configured or the circuit is open."""

    code = "unavailable"


class LLMAuthError(LLMError):
    """The API rejected the credentials or the account lacks access."""

    code = "auth"


class LLMRateLimited(LLMError):
    """The API rate limit was hit."""

    code = "rate_limited"


class LLMConnectionError(LLMError):
    """The API could not be reached or the request timed out."""

    code = "connection"


class LLMAPIError(LLMError):
    """The API returned an error status (bad request, unknown model, server error)."""

    code = "api"


class LLMRefused(LLMError):
    """The model (and its server-side fallback) declined the request."""

    code = "refused"


class LLMTruncated(LLMError):
    """The reply hit max_tokens before it finished."""

    code = "truncated"


class LLMBadOutput(LLMError):
    """The reply was not the JSON object the caller asked for."""

    code = "bad_output"


@dataclass
class LLMResult:
    """One successful model reply.

    ``data`` is the parsed JSON object for ``complete_json`` and None for
    ``complete_text``. ``model`` is the model that actually answered, which can
    differ from the requested one when the server-side fallback ran.
    """

    data: dict | None
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


def llm_configured():
    """True when an Anthropic API key or auth token is present in the environment."""
    return bool(
        os.environ.get("ANTHROPIC_API_KEY", "").strip() or os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    )


def _now():
    """Wall-clock seconds. A function so tests can move time forward."""
    return time.time()


def circuit_open():
    """True while the circuit breaker is holding calls back.

    Raises if the cache backend fails; ``llm_status`` and the request path
    handle that case.
    """
    open_until = cache.get(_OPEN_UNTIL_KEY)
    return bool(open_until) and _now() < float(open_until)


def _circuit_open_safe():
    """circuit_open() for the request path: a broken cache leaves the circuit closed instead of crashing."""
    try:
        return circuit_open()
    except Exception:  # noqa: BLE001 - the breaker is a safeguard, not a dependency
        logger.warning("could not read the language model circuit state from the cache")
        return False


def _record_failure():
    """Count a failure; open the circuit when the threshold is reached inside the window."""
    try:
        now = _now()
        recent = [t for t in (cache.get(_FAILURES_KEY) or []) if now - t < CIRCUIT_WINDOW_SECONDS]
        recent.append(now)
        if len(recent) >= CIRCUIT_FAILURE_THRESHOLD:
            cache.set(_OPEN_UNTIL_KEY, now + CIRCUIT_OPEN_SECONDS, CIRCUIT_OPEN_SECONDS)
            cache.delete(_FAILURES_KEY)
            logger.warning(
                "language model circuit opened for %s s after %s failures", CIRCUIT_OPEN_SECONDS, len(recent)
            )
        else:
            cache.set(_FAILURES_KEY, recent, CIRCUIT_WINDOW_SECONDS)
    except Exception:  # noqa: BLE001 - a broken cache must not turn a model failure into a crash
        logger.warning("could not record a language model failure in the cache")


def _record_success():
    try:
        cache.delete_many([_FAILURES_KEY, _OPEN_UNTIL_KEY])
    except Exception:  # noqa: BLE001
        logger.warning("could not reset the language model circuit in the cache")


def reset_circuit():
    """Close the circuit and forget recent failures (used by tests and admin actions)."""
    _record_success()


def llm_status():
    """One of "configured", "not_configured", or "circuit_open". Never raises, never reveals secrets."""
    try:
        if not llm_configured():
            return "not_configured"
    except Exception:  # noqa: BLE001 - a health check must not raise
        return "not_configured"
    try:
        if circuit_open():
            return "circuit_open"
    except Exception:  # noqa: BLE001 - a broken cache should not hide that a key is set
        logger.warning("could not read the language model circuit state from the cache")
    return "configured"


@lru_cache(maxsize=1)
def get_client():
    """The shared Anthropic client. Credentials come from the environment, never from code.

    One retry is enough here: the circuit breaker, not the SDK, is what protects
    the app from a struggling API, and every page that calls the model has a
    deterministic fallback.
    """
    return anthropic.Anthropic(timeout=settings.MEMORYOS_LLM_TIMEOUT_SECONDS, max_retries=1)


def complete_json(system, user_text, schema, max_tokens=DEFAULT_MAX_TOKENS):
    """Ask for a JSON object that matches ``schema`` (structured outputs).

    Returns an LLMResult whose ``data`` is the parsed object. Raises
    LLMUnavailable without calling the API when the model is not configured or
    the circuit is open, and another LLMError subclass on any failure. The
    caller still has to validate the values: the schema fixes the shape, not
    the meaning.
    """
    return _complete(system, user_text, schema=schema, max_tokens=max_tokens)


def complete_text(system, user_text, max_tokens=DEFAULT_MAX_TOKENS):
    """Ask for plain text. Same errors as ``complete_json``; ``data`` is None."""
    return _complete(system, user_text, schema=None, max_tokens=max_tokens)


def _complete(system, user_text, *, schema, max_tokens):
    if not llm_configured():
        raise LLMUnavailable("The language model is not configured on this server.")
    if _circuit_open_safe():
        raise LLMUnavailable("The language model is paused after repeated failures. Try again in a minute.")

    requested_model = settings.MEMORYOS_LLM_MODEL
    output_config = {"effort": EFFORT}
    if schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": schema}

    started = time.monotonic()
    try:
        response = get_client().beta.messages.create(
            model=requested_model,
            max_tokens=max_tokens,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            system=system,
            messages=[{"role": "user", "content": user_text}],
            output_config=output_config,
        )
    except anthropic.AuthenticationError as exc:
        raise _failed(LLMAuthError("The language model rejected the server's credentials."), exc) from None
    except anthropic.PermissionDeniedError as exc:
        raise _failed(LLMAuthError("The server's credentials may not use this language model."), exc) from None
    except anthropic.NotFoundError as exc:
        raise _failed(LLMAPIError("The configured language model was not found."), exc) from None
    except anthropic.BadRequestError as exc:
        raise _failed(LLMAPIError("The language model rejected the request."), exc) from None
    except anthropic.RateLimitError as exc:
        raise _failed(LLMRateLimited("The language model is rate limited. Try again shortly."), exc) from None
    except anthropic.APIStatusError as exc:
        raise _failed(LLMAPIError(f"The language model returned an error (status {exc.status_code})."), exc) from None
    except anthropic.APIConnectionError as exc:
        raise _failed(LLMConnectionError("The language model could not be reached in time."), exc) from None
    except anthropic.AnthropicError as exc:
        raise _failed(LLMAPIError("The language model request failed."), exc) from None
    except (TypeError, ValueError, LookupError, AttributeError, OSError, RuntimeError) as exc:
        # Failures the SDK does not wrap (an SDK version that rejects a keyword,
        # a low-level socket error) are still failed requests. Every caller has
        # a deterministic fallback for LLMError, so mapping them keeps a web
        # request from failing. AssertionError is deliberately not caught, so
        # the tests' "unexpected model call" guard still fails loudly.
        raise _failed(LLMAPIError("The language model request failed."), exc) from None

    latency_ms = int((time.monotonic() - started) * 1000)
    usage = getattr(response, "usage", None)
    cost = {
        "model": str(getattr(response, "model", "") or requested_model),
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        "latency_ms": latency_ms,
    }

    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        logger.info("language model refused a request (category=%s)", getattr(details, "category", None))
        # A refusal describes this request, not the health of the API, so it
        # does not count toward the circuit breaker. Otherwise a few refused
        # prompts would switch the model off for every workspace.
        raise LLMRefused("The language model declined this request.", **cost)
    if stop_reason == "max_tokens":
        _record_failure()
        logger.warning("language model reply was cut off at max_tokens=%s", max_tokens)
        raise LLMTruncated("The language model's reply was cut off.", **cost)

    text = "".join(
        getattr(block, "text", "") or ""
        for block in (getattr(response, "content", None) or [])
        if getattr(block, "type", None) == "text"
    ).strip()

    data = None
    if schema is not None:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            _record_failure()
            logger.warning("language model returned text that is not valid JSON (%s chars)", len(text))
            raise LLMBadOutput("The language model returned malformed output.", raw_text=text, **cost) from None
        if not isinstance(data, dict):
            _record_failure()
            raise LLMBadOutput("The language model returned malformed output.", raw_text=text, **cost)
    elif not text:
        _record_failure()
        raise LLMBadOutput("The language model returned an empty reply.", **cost)

    _record_success()
    return LLMResult(data=data, text=text, **cost)


def _failed(error, exc):
    """Count the failure, log a safe summary (class and status only), and return ``error``."""
    _record_failure()
    status = getattr(exc, "status_code", None)
    request_id = getattr(exc, "request_id", None)
    logger.warning(
        "language model call failed: %s (status=%s, request_id=%s)", type(exc).__name__, status, request_id
    )
    return error
