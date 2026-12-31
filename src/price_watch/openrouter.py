"""One chat completion call through httpx. No SDK, no tools."""

import logging
import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Any

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

from price_watch.config import LIMITS, MICRO_DOLLARS_PER_DOLLAR, OPENROUTER_URL
from price_watch.text import make_printable_line

logger = logging.getLogger(__name__)

MAX_ERROR_CHARACTERS = 200
FAILED_FINISH_REASONS = frozenset({"error", "content_filter"})


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cost_micro_dollars: int | None  # None when OpenRouter reported no cost


@dataclass(frozen=True, slots=True)
class ChatResult:
    content: str
    usage: Usage


class OpenRouterError(Exception):
    """The call failed. With no cost in `usage`, or no `usage`, none was reported and the
    budget reservation stays."""

    def __init__(self, message: str, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


def read_or_zero(
    value: object, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
) -> object:
    try:
        return handler(value)
    except ValidationError:
        logger.warning("OpenRouter reported an invalid %s: recorded as 0", info.field_name)
        return 0


def read_or_none(
    value: object, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
) -> object:
    try:
        return handler(value)
    except ValidationError:
        logger.warning("OpenRouter reported an invalid %s: treated as missing", info.field_name)
        return None


TokenCount = Annotated[int, Field(ge=0), WrapValidator(read_or_zero)]


class ReportedUsage(BaseModel):
    """Bad usage numbers must not lose a good answer: an invalid count reads as 0, and an
    invalid cost as not reported, which keeps the budget reservation."""

    model_config = ConfigDict(extra="ignore")

    prompt_tokens: TokenCount = 0
    completion_tokens: TokenCount = 0
    # Credits, which are US dollars.
    cost: Annotated[
        Annotated[float, Field(ge=0, allow_inf_nan=False)] | None, WrapValidator(read_or_none)
    ] = None


class ReportedError(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: int | str | None = None
    message: str | None = None


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    error: ReportedError


class Message(BaseModel):
    model_config = ConfigDict(extra="ignore")

    content: str | None = None


class Choice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: Message | None = None
    finish_reason: str | None = None
    error: ReportedError | None = None


class ChatResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    choices: list[Choice] | None = None
    error: ReportedError | None = None


class UsageResponse(BaseModel):
    """Usage alone, so a malformed answer doesn't lose the cost reported with it."""

    model_config = ConfigDict(extra="ignore")

    usage: Annotated[ReportedUsage | None, WrapValidator(read_or_none)] = None


def dollars_to_micro(dollars: float) -> int | None:
    """Round up, so a reported cost is never understated. Negative, infinite or NaN values
    give None."""
    if dollars < 0 or not math.isfinite(dollars):
        return None
    micro = Decimal(str(dollars)) * MICRO_DOLLARS_PER_DOLLAR
    return int(micro.to_integral_value(rounding=ROUND_CEILING))


def make_ai_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(timeout=LIMITS.ai_timeout_seconds, transport=transport)


def shorten_message(message: str | None) -> str:
    """One printable line, cut at MAX_ERROR_CHARACTERS, so an error is safe to log."""
    return make_printable_line(message or "")[:MAX_ERROR_CHARACTERS]


def describe_error_status(status_code: int, payload: object) -> str:
    """The status, plus OpenRouter's reason when the body has one."""
    status = f"status {status_code}"
    try:
        reported = ErrorResponse.model_validate(payload).error
    except ValidationError:
        return status
    reason = shorten_message(reported.message)
    return f"{status}: {reason}" if reason else status


def read_usage(payload: object) -> Usage | None:
    """What OpenRouter reported for the call, or None when the body has no usage."""
    try:
        reported = UsageResponse.model_validate(payload).usage
    except ValidationError:
        return None
    if reported is None:
        return None
    cost = dollars_to_micro(reported.cost) if reported.cost is not None else None
    return Usage(reported.prompt_tokens, reported.completion_tokens, cost)


def parse_chat_response(payload: object) -> ChatResult:
    """Raise when the answer is malformed, reports an error or was cut off. All of these can
    come with status 200 and still cost money, so the error carries the usage."""
    usage = read_usage(payload) or Usage(0, 0, None)
    try:
        response = ChatResponse.model_validate(payload)
    except ValidationError as error:
        raise OpenRouterError("unexpected response shape", usage) from error
    choice = response.choices[0] if response.choices else Choice()
    error = response.error or choice.error
    if error is not None:
        raise OpenRouterError(shorten_message(f"error {error.code}: {error.message or ''}"), usage)
    if choice.finish_reason in FAILED_FINISH_REASONS:
        raise OpenRouterError(f"generation stopped: {choice.finish_reason}", usage)
    if choice.finish_reason == "length":
        raise OpenRouterError(
            f"answer cut off at the {LIMITS.max_output_tokens} output token cap", usage
        )
    content = choice.message.content if choice.message else None
    return ChatResult(content or "", usage)


def call_chat(client: httpx.Client, api_key: str, body: dict[str, Any]) -> ChatResult:
    try:
        response = client.post(
            OPENROUTER_URL, json=body, headers={"Authorization": f"Bearer {api_key}"}
        )
    except httpx.HTTPError as error:
        raise OpenRouterError(f"request failed: {type(error).__name__}") from error
    try:
        payload: object = response.json()
    except (ValueError, RecursionError) as error:  # not JSON, or nested too deeply to read
        if response.status_code == 200:
            raise OpenRouterError("response was not JSON") from error
        payload = None
    if response.status_code != 200:
        raise OpenRouterError(
            describe_error_status(response.status_code, payload), read_usage(payload)
        )
    return parse_chat_response(payload)
