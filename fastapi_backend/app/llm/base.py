"""Contracts every LLM provider implements.

The narrow surface is intentional. A provider is handed a resolved
:class:`ChatRequest`, a model id and a :class:`RequestMode`, and returns one
:class:`ChatResponse` or raises an :class:`LLMError`. Everything policy-shaped —
which model, how many retries, when to give up on a vendor — lives in the
router, so adding a provider never means re-implementing backoff.

Error classification is the other half of the contract. The router can only act
sensibly if a provider says whether a failure is worth retrying (a 503, a socket
reset, a truncated body) or is terminal for this configuration (a bad key, an
unknown model). Providers translate their SDK's exceptions into these types
rather than letting vendor exceptions leak upward.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Mapping

from app.core.network_guard import AddressPolicy, RefusedDestinationError
from app.core.secret_box import credential_spellings, redact_secrets

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class LLMError(Exception):
    """Base class for every failure the router understands.

    ``retryable`` says whether repeating the *identical* request could plausibly
    succeed. ``retry_after_seconds`` carries a provider's own advice (the
    ``Retry-After`` header) so a rate limit is respected rather than guessed at.
    """

    retryable = False

    def __init__(
        self,
        message: str,
        *,
        provider_id: str = "",
        model: str = "",
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider_id = provider_id
        self.model = model
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class LLMConfigError(LLMError):
    """Missing key, unknown provider, unusable base URL, revoked credentials.

    Never retried and never worth trying another *mode* against: the next
    target is the only thing that can help.
    """

    retryable = False


class LLMRequestError(LLMError):
    """The provider rejected the request's shape (400/404/422).

    Not retryable as-is, but the router's mode ladder may still succeed — this
    is exactly what a vendor that does not support ``response_format`` or a
    reasoning switch returns.
    """

    retryable = False


class LLMTransportError(LLMError):
    """Timeout, connection reset, 429, or a 5xx. Worth retrying."""

    retryable = True


class LLMResponseError(LLMError):
    """The call succeeded at the HTTP layer but the body is unusable.

    Empty content, ``finish_reason=length`` with nothing to show for it, an
    error object embedded in a 200 response. Retryable: providers produce these
    intermittently, and the mode ladder often clears them.
    """

    retryable = True


class LLMValidationError(LLMResponseError):
    """The caller's own validator rejected otherwise well-formed content.

    Scoring scripts use this to reject a response whose ``criteria`` array is
    short — a provider-side structured-output bug that a retry usually clears.
    """


@dataclass(frozen=True)
class AttemptRecord:
    """One provider call, for the failure trail and the run log."""

    provider_id: str
    model: str
    mode: str
    attempt: int
    ok: bool
    error: str = ""
    elapsed_seconds: float = 0.0

    def to_public(self) -> dict[str, Any]:
        return {
            "providerId": self.provider_id,
            "model": self.model,
            "mode": self.mode,
            "attempt": self.attempt,
            "ok": self.ok,
            "error": self.error,
            "elapsedSeconds": round(self.elapsed_seconds, 3),
        }


class AllTargetsFailedError(LLMError):
    """Primary and every fallback failed. Carries the whole attempt trail.

    The trail is the point: an operator debugging a failed assessment needs to
    see that the primary was rate-limited three times and the fallback rejected
    the model id, not just the last exception.
    """

    retryable = False

    def __init__(self, message: str, attempts: tuple[AttemptRecord, ...]) -> None:
        super().__init__(message)
        self.attempts = attempts


class LLMDeadlineError(AllTargetsFailedError):
    """The completion exhausted its shared wall-clock budget."""


# ---------------------------------------------------------------------------
# Request / response
# ---------------------------------------------------------------------------


class RequestMode(str, Enum):
    """Rungs of the degradation ladder, safest first.

    Providers disagree about which optional switches they accept, and a
    rejection is indistinguishable from a bad prompt unless we retry without the
    switch. ``STRUCTURED`` asks for JSON with the provider's reasoning trace
    suppressed (hidden reasoning eats the ``max_tokens`` budget and truncates
    the visible answer); ``JSON_ONLY`` drops the reasoning controls;
    ``PLAIN`` drops everything and relies on the prompt alone.
    """

    STRUCTURED = "structured"
    JSON_ONLY = "json_only"
    PLAIN = "plain"


# The ladder the router walks for a JSON request. A non-JSON request uses PLAIN
# only — there is nothing to degrade.
JSON_MODE_LADDER: tuple[RequestMode, ...] = (
    RequestMode.STRUCTURED,
    RequestMode.JSON_ONLY,
    RequestMode.PLAIN,
)


@dataclass(frozen=True)
class ReasoningPolicy:
    """How much hidden deliberation to ask for, where the provider supports it.

    Off by default. Nemotron-class deployments bill reasoning tokens against
    ``max_tokens``, so leaving it on silently truncated scoring output.
    """

    enabled: bool = False
    effort: str = "none"
    budget_tokens: int = 16_384


# Router-call deadline when a request names none (see ChatRequest.deadline_seconds).
DEFAULT_TOTAL_TIMEOUT_SECONDS = 900.0


@dataclass
class ChatRequest:
    """One completion, described independently of any vendor."""

    messages: list[dict[str, str]]
    temperature: float = 0.2
    top_p: float = 0.9
    max_tokens: int = 24_576
    # Bound on ONE attempt against one provider.
    timeout_seconds: float = 360.0
    # Bound on the whole router call (every target, mode and retry). ``None``
    # derives it from ``timeout_seconds`` — see :meth:`deadline_seconds` — so a
    # caller that needs a longer per-attempt timeout never has to know about it.
    total_timeout_seconds: float | None = None
    # Ask for a single JSON object. Providers that expose a JSON mode get it;
    # the rest are steered by the prompt and the ladder.
    json_mode: bool = True
    reasoning: ReasoningPolicy = field(default_factory=ReasoningPolicy)
    # Content shorter than this is treated as a truncated response and retried
    # rather than parsed into an all-defaults score sheet.
    min_content_chars: int = 40
    # Free-text tag for logs, e.g. "content-scoring". Never sent to a provider.
    label: str = ""
    # Overrides the default ladder. The communication scorer needs it: with
    # reasoning enabled, asking for JSON on the first attempt made Nemotron emit
    # an empty {"schema": ""} scaffold, so that caller tries plain text first.
    mode_ladder: tuple[RequestMode, ...] | None = None

    def deadline_seconds(self) -> float:
        """The router's total budget: explicit if set, else derived.

        The derived value is the standard budget, raised to two attempts' worth
        of ``timeout_seconds`` when that is longer, so one slow call leaves room
        for a fallback instead of consuming the whole deadline.
        """
        if self.total_timeout_seconds is not None:
            return self.total_timeout_seconds
        return max(DEFAULT_TOTAL_TIMEOUT_SECONDS, 2 * self.timeout_seconds)

    def modes(self) -> tuple[RequestMode, ...]:
        if self.mode_ladder:
            return tuple(self.mode_ladder)
        return JSON_MODE_LADDER if self.json_mode else (RequestMode.PLAIN,)


@dataclass(frozen=True)
class ChatResponse:
    """A usable completion, plus how it was obtained.

    ``content`` is the only field the scoring scripts read; the rest exists so a
    result file can record which vendor actually produced it — the whole point
    of making the vendor swappable is knowing which one ran.
    """

    content: str
    provider_id: str
    model: str
    mode: str = RequestMode.PLAIN.value
    finish_reason: str = ""
    usage: Mapping[str, Any] = field(default_factory=dict)
    attempts: tuple[AttemptRecord, ...] = ()

    def to_public(self) -> dict[str, Any]:
        return {
            "providerId": self.provider_id,
            "model": self.model,
            "mode": self.mode,
            "finishReason": self.finish_reason,
            "usage": dict(self.usage or {}),
            "attempts": [attempt.to_public() for attempt in self.attempts],
        }


# ---------------------------------------------------------------------------
# Provider description
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelSpec:
    """One model the settings screen offers for a provider.

    The list is a curated shortlist, not an exhaustive catalogue: vendors ship
    models faster than this repo is released, so ``allows_custom_model`` lets an
    operator type an id we have never heard of.
    """

    id: str
    label: str
    context_window: int = 0
    max_output_tokens: int = 0
    supports_json_mode: bool = True
    supports_reasoning_control: bool = False
    # Name of the body field that carries the output budget. OpenAI's o-series
    # rejects ``max_tokens`` and wants ``max_completion_tokens``.
    token_parameter: str = "max_tokens"
    # False for models that reject ``temperature`` / ``top_p`` outright (the
    # o-series): the fields are omitted rather than sent and refused.
    supports_sampling: bool = True
    notes: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "contextWindow": self.context_window,
            "maxOutputTokens": self.max_output_tokens,
            "supportsJsonMode": self.supports_json_mode,
            "supportsReasoningControl": self.supports_reasoning_control,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ProviderDescriptor:
    """A vendor's identity, credentials contract and model shortlist."""

    id: str
    label: str
    vendor: str
    description: str
    # Checked in order; the first one set in the environment wins. Several
    # vendors are commonly configured under more than one conventional name.
    api_key_env: tuple[str, ...]
    default_base_url: str
    models: tuple[ModelSpec, ...]
    base_url_env: str = ""
    allows_custom_model: bool = True
    # Shown in the settings screen when the provider has no key configured.
    requirements: str = ""
    # True for a provider an operator defined at runtime rather than one this
    # build ships. The settings screen uses it to decide what may be edited:
    # a shipped provider's endpoint is a property of the release, a custom
    # one's is a property of the deployment.
    is_custom: bool = False
    # The custom provider's connection definition, echoed back so the edit form
    # can be pre-filled from the server's own copy rather than from whatever the
    # browser happened to remember. Never carries a credential — see
    # ``app/llm/custom.py``. Empty for a shipped provider.
    connection: Mapping[str, Any] = field(default_factory=dict)

    def model(self, model_id: str) -> ModelSpec | None:
        wanted = str(model_id or "").strip()
        return next((spec for spec in self.models if spec.id == wanted), None)

    def default_model_id(self) -> str:
        return self.models[0].id if self.models else ""

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "vendor": self.vendor,
            "description": self.description,
            "apiKeyEnv": list(self.api_key_env),
            "baseUrlEnv": self.base_url_env,
            "defaultBaseUrl": self.default_base_url,
            "models": [spec.to_public() for spec in self.models],
            "allowsCustomModel": self.allows_custom_model,
            "defaultModelId": self.default_model_id(),
            "requirements": self.requirements,
            "isCustom": self.is_custom,
            "connection": dict(self.connection or {}),
        }


@dataclass(frozen=True)
class ProviderCredentials:
    """Resolved secrets and endpoint for one provider on this machine."""

    api_key: str = ""
    base_url: str = ""
    extra_headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return bool(str(self.api_key or "").strip())


@dataclass(frozen=True)
class ProviderAvailability:
    """Whether this provider could be called right now.

    Availability is a *configuration* check, not a network probe: the settings
    screen renders it for every provider on every load, and one round trip per
    vendor per page view is not a trade worth making. The explicit connection
    test is the network check.
    """

    available: bool
    reason: str = ""

    def to_public(self) -> dict[str, Any]:
        return {"available": self.available, "reason": self.reason}


# HTTP statuses where repeating the same request can plausibly succeed.
RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524})

_RETRYABLE_TEXT_TOKENS = (
    "timeout",
    "timed out",
    "temporarily unavailable",
    "rate limit",
    "rate-limit",
    "rate_limit",
    "too many requests",
    "try again",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "overloaded",
    "connection reset",
    "connection error",
    "remote disconnected",
    "read timeout",
    "provider returned error",
)

_STATUS_IN_TEXT = re.compile(r"\b(?:code|status|error)\s*[=:]?\s*(\d{3})\b")


def classify_error_text(text: str) -> bool:
    """Best-effort retryability for an error we only have prose for.

    Used where a provider embeds a failure in a 200 body, or an SDK raises a
    bare ``Exception``. Prefer the typed errors; this is the safety net.
    """

    lowered = str(text or "").lower()
    match = _STATUS_IN_TEXT.search(lowered)
    if match:
        try:
            if int(match.group(1)) in RETRYABLE_STATUS_CODES:
                return True
        except ValueError:
            pass
    return any(token in lowered for token in _RETRYABLE_TEXT_TOKENS)


def error_for_status(
    status_code: int | None,
    message: str,
    *,
    provider_id: str = "",
    model: str = "",
    retry_after_seconds: float | None = None,
) -> LLMError:
    """Map an HTTP status onto the router's error taxonomy."""

    kwargs: dict[str, Any] = {
        "provider_id": provider_id,
        "model": model,
        "status_code": status_code,
        "retry_after_seconds": retry_after_seconds,
    }
    if status_code in {401, 403}:
        return LLMConfigError(message, **kwargs)
    if status_code is not None and 300 <= status_code < 400:
        # LLM clients never follow redirects (LLMProvider.http_client). An
        # endpoint that answers with one is a base URL to correct, not a
        # failure another attempt could change.
        return LLMConfigError(
            f"The endpoint answered with a redirect (HTTP {status_code}), which is not followed. "
            f"Set the base URL to the address it redirects to. {message}",
            **kwargs,
        )
    if status_code is not None and status_code in RETRYABLE_STATUS_CODES:
        return LLMTransportError(message, **kwargs)
    if status_code is not None and 400 <= status_code < 500:
        return LLMRequestError(message, **kwargs)
    if status_code is not None and status_code >= 500:
        return LLMTransportError(message, **kwargs)
    if classify_error_text(message):
        return LLMTransportError(message, **kwargs)
    return LLMResponseError(message, **kwargs)


def truncate_for_log(content: str, max_chars: int = 2_000) -> str:
    text = str(content or "")
    if not text:
        return "(empty)"
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}... [truncated, total {len(text)} chars]"


# (provider, model, requested budget) triples already reported, so a run's many
# calls log a clamp once. Carries no credential.
_CLAMP_LOGGED: set[tuple[str, str, int]] = set()


class LLMProvider:
    """Base class. Subclasses supply ``descriptor`` and ``complete``."""

    descriptor: ProviderDescriptor
    # The addresses this provider's requests may connect to. ``None`` for a
    # shipped vendor, whose endpoint comes from the operator's environment;
    # an operator-defined provider sets its endpoint policy.
    address_policy: AddressPolicy | None = None

    def __init__(self, credentials: ProviderCredentials) -> None:
        self.credentials = credentials

    @property
    def base_url(self) -> str:
        return str(self.credentials.base_url or self.descriptor.default_base_url).strip()

    def availability(self) -> ProviderAvailability:
        if not self.credentials.configured:
            names = " or ".join(self.descriptor.api_key_env)
            return ProviderAvailability(
                False,
                f"No API key configured. Set {names} in the environment or .env.",
            )
        return ProviderAvailability(True)

    def http_client(self, timeout_seconds: float) -> "httpx.Client":
        """The HTTP client every request this provider makes is sent through.

        Redirects are never followed: an LLM API does not legitimately move a
        POST, and following one would take the provider's headers and key to
        an address nobody configured. With an ``address_policy`` the client
        also judges every connection it opens (``GuardedTransport``), so the
        policy holds for the address actually reached, not only for the URL
        that was saved.
        """
        import httpx

        from app.core.network_guard import GuardedTransport

        transport = GuardedTransport(self.address_policy) if self.address_policy is not None else None
        return httpx.Client(timeout=timeout_seconds, follow_redirects=False, transport=transport)

    def refused_destination(self, error: BaseException, model: str) -> LLMConfigError | None:
        """The terminal error for a request the address policy stopped, if that
        is what ``error`` (or anything it was raised from) is. SDKs wrap
        transport exceptions, so the cause chain is searched."""
        seen: BaseException | None = error
        for _ in range(8):
            if seen is None:
                return None
            if isinstance(seen, RefusedDestinationError):
                return LLMConfigError(str(seen), provider_id=self.descriptor.id, model=model)
            seen = seen.__cause__ or seen.__context__
        return None

    def request_extras(self) -> Mapping[str, Any]:
        """What a request carries beside the key that may be a second credential."""
        return {"headers": self.credentials.extra_headers or {}}

    def redact(self, text: str) -> str:
        """``text`` without any credential a request to this provider carries.

        Vendors quote the key they were sent in their errors. An adapter that
        shortens such a text calls this first: a cut can fall inside the key,
        and what is left of it is no longer recognised. Everything else is
        covered by :meth:`redact_error`, which the router calls.
        """
        return redact_secrets(text, credential_spellings(self.credentials.api_key, self.request_extras()))

    def redact_error(self, error: BaseException) -> None:
        """Take those credentials out of ``error`` and of everything it was
        raised from, so no caller can write one to a file or a log.

        In place, because the type and the status are what the router acts on.
        """
        seen: BaseException | None = error
        for _ in range(8):
            if seen is None:
                return
            seen.args = tuple(self.redact(item) if isinstance(item, str) else item for item in seen.args)
            if isinstance(vars(seen).get("message"), str):
                seen.message = self.redact(seen.message)  # type: ignore[attr-defined]
            seen = seen.__cause__ or seen.__context__

    def ensure_ready(self) -> None:
        """Raise a terminal error rather than making a doomed HTTP call."""
        availability = self.availability()
        if not availability.available:
            raise LLMConfigError(availability.reason, provider_id=self.descriptor.id)

    def resolve_model(self, model_id: str) -> str:
        wanted = str(model_id or "").strip()
        if wanted:
            return wanted
        default = self.descriptor.default_model_id()
        if not default:
            raise LLMConfigError(
                f"{self.descriptor.label} has no model configured and ships no default.",
                provider_id=self.descriptor.id,
            )
        return default

    def complete(self, request: ChatRequest, model: str, mode: RequestMode) -> ChatResponse:
        raise NotImplementedError

    def model_spec(self, model: str) -> ModelSpec | None:
        """The shortlist entry for ``model``; None for an id the operator typed."""
        return self.descriptor.model(model)

    def output_budget(self, request: ChatRequest, model: str) -> int:
        """The output-token budget this model can be asked for.

        ``request.max_tokens`` is one deployment-wide number, but every
        shortlisted model declares its own ceiling and a vendor answers 400 to
        a request above it - terminal for the target, so a panel marker on such
        a model always degraded. This is the one place the clamp is decided, so
        every adapter (OpenAI-compatible, Anthropic, custom) shapes the budget
        identically, per target: a fallback is clamped to *its* limit, not the
        primary's. A model with no known limit keeps the configured value.
        """
        spec = self.model_spec(model)
        limit = spec.max_output_tokens if spec is not None else 0
        if limit > 0 and request.max_tokens > limit:
            key = (self.descriptor.id, model, request.max_tokens)
            if key not in _CLAMP_LOGGED:
                _CLAMP_LOGGED.add(key)
                logger.info(
                    "Clamping max_tokens %d to %d, the output limit of %s/%s.",
                    request.max_tokens,
                    limit,
                    self.descriptor.id,
                    model,
                )
            return limit
        return request.max_tokens

    def validate_content(
        self,
        content: str,
        finish_reason: str,
        request: ChatRequest,
        model: str,
    ) -> str:
        """Reject bodies that parse as success but carry nothing usable.

        Shared by every provider because the failure is universal: a model that
        spends its output budget on a hidden reasoning trace returns
        ``finish_reason="length"`` and an empty string, and the caller's JSON
        parser would otherwise turn that into a fully-defaulted score sheet.
        """
        text = str(content or "").strip()
        reason = str(finish_reason or "").lower()
        if reason in {"length", "max_tokens"} and len(text) < request.min_content_chars:
            raise LLMResponseError(
                "Model response was truncated (finish_reason=length) before producing usable "
                f"content. response_content={truncate_for_log(text)!r}",
                provider_id=self.descriptor.id,
                model=model,
            )
        if not text:
            raise LLMResponseError(
                f"Model response had empty content (finish_reason={reason or 'unknown'}).",
                provider_id=self.descriptor.id,
                model=model,
            )
        if len(text) < request.min_content_chars:
            raise LLMResponseError(
                f"Model response was suspiciously short ({len(text)} chars, "
                f"finish_reason={reason or 'unknown'}). "
                f"response_content={truncate_for_log(text)!r}",
                provider_id=self.descriptor.id,
                model=model,
            )
        return text
