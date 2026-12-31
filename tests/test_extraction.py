import json

import httpx
import pytest

from price_watch.extraction import ExtractionError, parse_extraction
from price_watch.openrouter import (
    MAX_ERROR_CHARACTERS,
    OpenRouterError,
    call_chat,
    dollars_to_micro,
    make_ai_client,
    parse_chat_response,
)


def item(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "title": "Mac mini",
        "price_cents": 135900,
        "condition": "refurbished",
        "url": "https://example.com/l",
        "ai_confidence": "high",
        "judgments": [{"watch_id": "w1", "meets_spec": True, "spec_reason": "ok"}],
    }
    return {**base, **overrides}


def answer(*items: dict[str, object]) -> str:
    return json.dumps({"listings": list(items)})


def test_valid_answer() -> None:
    listings = parse_extraction(answer(item()), ["w1"])
    assert listings[0].price_cents == 135900


def test_empty_listings_is_valid() -> None:
    assert parse_extraction(answer(), ["w1"]) == []


@pytest.mark.parametrize(
    "bad",
    [
        item(price_cents=None),
        item(price_cents=0),
        item(price_cents=-5),
        item(price_cents=True),
        item(price_cents="100"),
        item(url=None),
        item(url="http://example.com/l"),
        item(url="/relative"),
        item(url="https://shop.example.com@evil.example/item"),
        item(url="https://shop.example.com/\x1b[2J"),
        item(url="https://shop.example.com/\ud800"),
        item(price_cents=None, title="\ud800"),
    ],
)
def test_listings_without_price_or_https_url_are_dropped(bad: dict[str, object]) -> None:
    assert parse_extraction(answer(bad, item()), ["w1"]) == parse_extraction(answer(item()), ["w1"])


@pytest.mark.parametrize("character", ["\u00a0", "\u00ad", "\u200b", "\u00e9"])
def test_a_link_with_a_harmless_odd_character_is_kept(character: str) -> None:
    url = f"https://example.com/mac{character}mini"
    assert [listing.url for listing in parse_extraction(answer(item(url=url)), ["w1"])] == [url]


def test_drop_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    parse_extraction(answer(item(price_cents=0)), ["w1"])
    assert "dropped" in caplog.text


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"items": []}',
        '{"listings": [1]}',
        answer(item(condition="mint")),
        answer(item(ai_confidence="sure")),
        answer(item(judgments=[])),
        answer(item(judgments=[{"watch_id": "other", "meets_spec": True, "spec_reason": "x"}])),
        answer(item(title=None)),
    ],
)
def test_bad_shape_raises(content: str) -> None:
    with pytest.raises(ExtractionError):
        parse_extraction(content, ["w1"])


def test_broken_characters_are_marked_and_the_listing_is_kept() -> None:
    judgment = {"watch_id": "w1", "meets_spec": True, "spec_reason": "32GB \udc00"}
    broken = item(title="Mac \ud800 mini", judgments=[judgment], unused="\ud800")
    listing = parse_extraction(answer(broken), ["w1"])[0]
    assert listing.title == "Mac \ufffd mini"
    assert listing.judgments[0].spec_reason == "32GB \ufffd"
    assert (listing.price_cents, listing.url) == (135900, "https://example.com/l")


def test_a_whole_emoji_is_kept() -> None:
    assert parse_extraction(answer(item(title="Mac \U0001f5a5")), ["w1"])[0].title.endswith(
        "\U0001f5a5"
    )


def test_judges_every_watch() -> None:
    both = item(
        judgments=[
            {"watch_id": "w1", "meets_spec": True, "spec_reason": "a"},
            {"watch_id": "w2", "meets_spec": False, "spec_reason": "b"},
        ]
    )
    assert len(parse_extraction(answer(both), ["w1", "w2"])) == 1
    with pytest.raises(ExtractionError):
        parse_extraction(answer(item()), ["w1", "w2"])


def test_cost_converts_to_micro_dollars_rounding_up() -> None:
    assert dollars_to_micro(0.000123) == 123
    assert dollars_to_micro(0.0000001) == 1
    assert dollars_to_micro(0) == 0
    assert dollars_to_micro(-1) is None


def test_parse_chat_response_reads_usage_and_cost() -> None:
    result = parse_chat_response(
        {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.00042},
        }
    )
    assert (result.content, result.usage.input_tokens, result.usage.cost_micro_dollars) == (
        "{}",
        10,
        420,
    )


def test_parse_chat_response_without_cost_or_choices() -> None:
    result = parse_chat_response({"usage": {"prompt_tokens": 1}})
    assert result.content == "" and result.usage.cost_micro_dollars is None
    with pytest.raises(OpenRouterError):
        parse_chat_response("nope")


USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.00042}
PROVIDER_ERROR = {"code": 502, "message": "Provider returned error"}


@pytest.mark.parametrize(
    "payload",
    [
        {"error": PROVIDER_ERROR, "usage": USAGE},
        {"choices": [{"error": PROVIDER_ERROR, "message": {"content": "{}"}}], "usage": USAGE},
        {"choices": [{"error": PROVIDER_ERROR}], "usage": USAGE},
        {"choices": [{"error": PROVIDER_ERROR, "message": None}], "usage": USAGE},
    ],
)
def test_error_in_a_200_answer_is_named_and_keeps_usage(payload: dict[str, object]) -> None:
    with pytest.raises(OpenRouterError, match="502: Provider returned error") as caught:
        parse_chat_response(payload)
    assert caught.value.usage is not None and caught.value.usage.cost_micro_dollars == 420


def test_error_with_null_choices_and_usage_is_still_named() -> None:
    with pytest.raises(OpenRouterError, match="Provider returned error") as caught:
        parse_chat_response({"error": PROVIDER_ERROR, "choices": None, "usage": None})
    assert caught.value.usage is not None and caught.value.usage.cost_micro_dollars is None


@pytest.mark.parametrize("content", ['{"listings": [', "", None])
def test_answer_cut_off_at_the_token_cap_is_named_and_keeps_usage(content: str | None) -> None:
    choice = {"finish_reason": "length", "message": {"content": content}}
    with pytest.raises(OpenRouterError, match="cut off") as caught:
        parse_chat_response({"choices": [choice], "usage": USAGE})
    assert caught.value.usage is not None and caught.value.usage.cost_micro_dollars == 420


def test_error_with_a_null_message_keeps_its_code_and_usage() -> None:
    with pytest.raises(OpenRouterError, match="error 502") as caught:
        parse_chat_response({"error": {"code": 502, "message": None}, "usage": USAGE})
    assert caught.value.usage is not None and caught.value.usage.cost_micro_dollars == 420


def test_error_code_and_message_are_made_safe_to_log() -> None:
    with pytest.raises(OpenRouterError) as caught:
        parse_chat_response({"error": {"code": "x\n\x1b[2J" + "y" * 1000, "message": "m"}})
    assert str(caught.value).isprintable()
    assert len(str(caught.value)) <= MAX_ERROR_CHARACTERS


@pytest.mark.parametrize("reason", ["error", "content_filter"])
def test_failed_finish_reason_is_named_and_keeps_usage(reason: str) -> None:
    choice = {"finish_reason": reason, "message": {"content": "{"}}
    with pytest.raises(OpenRouterError, match=reason) as caught:
        parse_chat_response({"choices": [choice], "usage": USAGE})
    assert caught.value.usage is not None and caught.value.usage.cost_micro_dollars == 420


@pytest.mark.parametrize(
    "broken",
    [
        {"choices": "text"},
        {"choices": [None]},
        {"choices": [{"message": {"content": ["{}"]}}]},
        {"choices": [{"message": "text"}]},
        {"error": "text"},
    ],
)
def test_malformed_answer_keeps_its_reported_usage(broken: dict[str, object]) -> None:
    with pytest.raises(OpenRouterError, match="unexpected response shape") as caught:
        parse_chat_response({**broken, "usage": USAGE})
    assert caught.value.usage is not None
    assert (caught.value.usage.input_tokens, caught.value.usage.cost_micro_dollars) == (10, 420)


def post_and_catch(response: httpx.Response) -> OpenRouterError:
    with (
        make_ai_client(httpx.MockTransport(lambda _: response)) as client,
        pytest.raises(OpenRouterError) as caught,
    ):
        call_chat(client, "test-key-not-real", {})
    return caught.value


def test_error_status_includes_the_reason_on_one_short_line() -> None:
    message = "No endpoints\x1b found\nthat match " + "x" * 1000
    error = post_and_catch(httpx.Response(404, json={"error": {"code": 404, "message": message}}))
    assert str(error).startswith("status 404: No endpoints found that match x")
    assert len(str(error)) <= len("status 404: ") + MAX_ERROR_CHARACTERS


def test_a_200_that_is_not_json_is_named() -> None:
    assert str(post_and_catch(httpx.Response(200, text="<html>"))) == "response was not JSON"


@pytest.fixture
def too_deep_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every JSON read fail as it does on absurdly nested input. How deep that is depends
    on the machine's stack, so a big input would not prove anything everywhere."""

    def fail(*args: object, **kwargs: object) -> object:
        raise RecursionError

    monkeypatch.setattr(json, "loads", fail)


@pytest.mark.usefixtures("too_deep_json")
@pytest.mark.parametrize(
    ("status", "message"), [(200, "response was not JSON"), (502, "status 502")]
)
def test_too_deeply_nested_json_fails_only_the_call(status: int, message: str) -> None:
    assert str(post_and_catch(httpx.Response(status, text="[]"))) == message


@pytest.mark.usefixtures("too_deep_json")
def test_too_deeply_nested_answer_raises() -> None:
    with pytest.raises(ExtractionError, match="not JSON"):
        parse_extraction("[]", ["w1"])


def test_error_status_keeps_its_reported_usage() -> None:
    error = post_and_catch(httpx.Response(502, json={"error": PROVIDER_ERROR, "usage": USAGE}))
    assert str(error) == "status 502: Provider returned error"
    assert error.usage is not None and error.usage.cost_micro_dollars == 420


@pytest.mark.parametrize("body", ["", "<html>", "[]", '{"error": "text"}'])
def test_error_status_without_a_readable_reason_gives_the_status(body: str) -> None:
    assert str(post_and_catch(httpx.Response(503, text=body))) == "status 503"


@pytest.mark.parametrize("count", [-5, None, "many", 1.5])
def test_invalid_token_counts_read_as_zero_and_keep_the_answer_and_cost(
    count: object, caplog: pytest.LogCaptureFixture
) -> None:
    usage = {"prompt_tokens": count, "completion_tokens": count, "cost": 0.00042}
    result = parse_chat_response({"choices": [{"message": {"content": "{}"}}], "usage": usage})
    assert result.content == "{}"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (0, 0)
    assert result.usage.cost_micro_dollars == 420
    assert "invalid prompt_tokens" in caplog.text and "invalid completion_tokens" in caplog.text


@pytest.mark.parametrize("cost", [float("inf"), float("-inf"), float("nan"), -1, "free"])
def test_invalid_cost_reads_as_not_reported(cost: object, caplog: pytest.LogCaptureFixture) -> None:
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost}
    result = parse_chat_response({"choices": [{"message": {"content": "{}"}}], "usage": usage})
    assert (result.content, result.usage.input_tokens) == ("{}", 10)
    assert result.usage.cost_micro_dollars is None
    assert "invalid cost" in caplog.text


def test_unreadable_usage_keeps_the_answer(caplog: pytest.LogCaptureFixture) -> None:
    result = parse_chat_response({"choices": [{"message": {"content": "{}"}}], "usage": "none"})
    assert result.content == "{}" and result.usage.cost_micro_dollars is None
    assert "invalid usage" in caplog.text


def test_valid_or_missing_usage_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    for usage in (USAGE, {"prompt_tokens": 1, "completion_tokens": 0, "cost": 0}, {}, None):
        parse_chat_response({"choices": [{"message": {"content": "{}"}}], "usage": usage})
    assert caplog.text == ""
