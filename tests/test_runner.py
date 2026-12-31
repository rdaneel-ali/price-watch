import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from price_watch.cli import main
from price_watch.config import LIMITS, MODEL
from price_watch.fetch import make_client
from price_watch.models import SourceStatus
from price_watch.openrouter import make_ai_client
from price_watch.runner import run_check
from price_watch.store import JsonFileStore
from tests.helpers import NOW, make_watch

NOW_DT = datetime(2026, 11, 14, 14, 0, tzinfo=UTC)
KEY = "test-key-not-real"


def listing_item(
    price: int, url: str = "https://shop.example.com/1", **extra: object
) -> dict[str, object]:
    return {
        "title": "Mac mini",
        "price_cents": price,
        "condition": "new",
        "url": url,
        "ai_confidence": "high",
        "judgments": [{"watch_id": "w1", "meets_spec": True, "spec_reason": "ok"}],
        **extra,
    }


def user_payload(body: dict[str, object]) -> dict[str, Any]:
    messages: Any = body["messages"]
    payload: dict[str, Any] = json.loads(messages[1]["content"])
    return payload


class FakeWorld:
    """Pages and an OpenRouter stand-in, all in memory. Records the AI requests."""

    def __init__(self, answers: list[object], cost: float | None = 0.0002) -> None:
        self.answers = answers
        self.cost = cost
        self.ai_bodies: list[dict[str, object]] = []
        self.ai_headers: list[httpx.Headers] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "openrouter.ai":
            self.ai_bodies.append(json.loads(request.content))
            self.ai_headers.append(request.headers)
            answer = self.answers[min(len(self.ai_bodies), len(self.answers)) - 1]
            if isinstance(answer, int):
                return httpx.Response(answer)
            if isinstance(answer, dict):  # a whole response body
                return httpx.Response(200, json=answer)
            usage: dict[str, object] = {"prompt_tokens": 100, "completion_tokens": 50}
            if self.cost is not None:
                usage["cost"] = self.cost
            content = answer if isinstance(answer, str) else json.dumps({"listings": answer})
            return httpx.Response(
                200, json={"choices": [{"message": {"content": content}}], "usage": usage}
            )
        if request.url.host == "bad.example.com":
            return httpx.Response(500)
        return httpx.Response(200, text="<p>Mac mini</p>", headers={"content-type": "text/html"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def run(world: FakeWorld, store: JsonFileStore, urls: tuple[str, ...], **watch_args: object):  # pyright: ignore[reportUnknownParameterType, reportMissingParameterType]
    watch = make_watch(urls=urls, **watch_args)  # pyright: ignore[reportArgumentType]
    transport = world.transport()
    with make_client(transport) as fetch_client, make_ai_client(transport) as ai_client:
        return run_check([watch], store, fetch_client, ai_client, KEY, NOW_DT)


def test_end_to_end_stores_check_and_listings(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([[listing_item(140000), listing_item(160000, "https://shop.example.com/2")]])
    checks = run(world, store, ("https://a.example.com/",))
    assert checks[0].best is not None and checks[0].best.price == 140000
    assert checks[0].sources[0].status is SourceStatus.OK
    assert checks[0].user_id == "u1"
    stored = store.list_checks("w1")[0]
    assert stored.check.user_id == "u1"
    assert [item.price for item in stored.listings] == [140000, 160000]
    day = store.get_spend("DAY#2026-11-14")
    assert (day.cost, day.calls, day.input_tokens, day.output_tokens) == (200, 1, 100, 50)


def test_request_is_pinned_no_fallback_capped_and_page_is_data(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([[]])
    run(world, store, ("https://a.example.com/",))
    body = world.ai_bodies[0]
    assert body["model"] == MODEL.name
    assert body["max_tokens"] == LIMITS.max_output_tokens
    assert body["provider"] == {
        "allow_fallbacks": False,
        "require_parameters": True,
        "max_price": {"prompt": 0.3, "completion": 1.2},  # $ per million tokens
    }
    assert body["reasoning"] == {"effort": "none"}  # reasoning would use up max_tokens
    assert "tools" not in body
    assert world.ai_headers[0]["authorization"] == f"Bearer {KEY}"
    user = user_payload(body)
    assert user["page_text"] == "Mac mini"


def test_shared_url_one_call_for_two_watches(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([[]])
    watches = [make_watch("w1"), make_watch("w2")]
    transport = world.transport()
    with make_client(transport) as fetch_client, make_ai_client(transport) as ai_client:
        run_check(watches, store, fetch_client, ai_client, KEY, NOW_DT)
    assert len(world.ai_bodies) == 1
    sent = user_payload(world.ai_bodies[0])
    assert [w["watch_id"] for w in sent["watches"]] == ["w1", "w2"]


def test_retry_once_then_ai_failed_and_both_attempts_reserved(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld(["garbage", "garbage again"])
    checks = run(world, store, ("https://a.example.com/",))
    assert len(world.ai_bodies) == 2
    assert checks[0].sources[0].status is SourceStatus.AI_FAILED
    assert store.get_spend("DAY#2026-11-14").calls == 2


def test_retry_succeeds(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld(["garbage", [listing_item(100000)]])
    checks = run(world, store, ("https://a.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.OK


def test_failed_call_without_cost_keeps_reservation(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([500, 500])
    checks = run(world, store, ("https://a.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.AI_FAILED
    assert store.get_spend("DAY#2026-11-14").cost > 1000  # two worst-case reservations stay


def test_cut_off_answer_is_logged_and_settled_at_the_reported_cost(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    cut_off = {
        "choices": [{"finish_reason": "length", "message": {"content": '{"listings": ['}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 4000, "cost": 0.0002},
    }
    checks = run(FakeWorld([cut_off]), store, ("https://a.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.AI_FAILED
    assert "cut off" in caplog.text
    day = store.get_spend("DAY#2026-11-14")
    assert (day.cost, day.calls, day.output_tokens) == (400, 2, 8000)


def test_malformed_answer_is_settled_at_the_reported_cost(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    broken = {
        "choices": "text",
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.0002},
    }
    checks = run(FakeWorld([broken]), store, ("https://a.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.AI_FAILED
    day = store.get_spend("DAY#2026-11-14")
    assert (day.cost, day.calls, day.input_tokens) == (400, 2, 200)


def test_a_title_with_a_broken_character_is_saved_without_a_retry(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([[listing_item(140000, title="Mac \ud800 mini"), listing_item(150000)]])
    run(world, store, ("https://a.example.com/",))
    assert len(world.ai_bodies) == 1
    saved = store.list_checks("w1")[0].listings
    assert [item.title for item in saved] == ["Mac \ufffd mini", "Mac mini"]


def test_invalid_usage_still_saves_the_check_and_keeps_the_store_readable(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    answer = {
        "choices": [{"message": {"content": json.dumps({"listings": [listing_item(140000)]})}}],
        "usage": {"prompt_tokens": -1, "completion_tokens": None, "cost": -1},
    }
    checks = run(FakeWorld([answer]), store, ("https://a.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.OK
    assert len(store.list_checks("w1")) == 1
    day = store.get_spend("DAY#2026-11-14")
    assert (day.calls, day.input_tokens, day.output_tokens) == (1, 0, 0)
    assert day.cost > 1000  # no usable cost, so the worst-case reservation stays


def test_fetch_failure_makes_no_ai_call(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([[]])
    checks = run(world, store, ("https://bad.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.FETCH_FAILED
    assert world.ai_bodies == []


def test_no_listings_status(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    checks = run(FakeWorld([[listing_item(0)]]), store, ("https://a.example.com/",))
    assert checks[0].sources[0].status is SourceStatus.NO_LISTINGS
    assert checks[0].best is None


def test_budget_stops_the_run(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    from price_watch.models import Spend

    store.put_spend(Spend(period="DAY#2026-11-14", cost=99_999))
    world = FakeWorld([[listing_item(100000)]])
    checks = run(world, store, ("https://a.example.com/", "https://b.example.com/"))
    assert [r.status for r in checks[0].sources] == [SourceStatus.BUDGET_STOPPED] * 2
    assert world.ai_bodies == []


def test_manual_price_wins_when_cheapest(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    world = FakeWorld([[listing_item(140000)]])
    manual = {"price": 120000, "set_at": NOW}
    checks = run(world, store, ("https://a.example.com/",), manual=manual)
    assert checks[0].best is not None and checks[0].best.source_id == "manual"


def test_cli_without_key_exits_with_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    store.put_watch(make_watch())
    code = main(["check", "w1"], store=store, environ={})
    assert code == 2
    assert "OPENROUTER_API_KEY" in capsys.readouterr().err


def test_cli_end_to_end_prints_best_and_spend(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    store.put_watch(make_watch())
    world = FakeWorld([[listing_item(135900)]])
    code = main(
        ["check", "w1"],
        store=store,
        transport=world.transport(),
        environ={"OPENROUTER_API_KEY": KEY},
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "$1,359.00" in out and "meets target" in out and "Spend today" in out
    assert KEY not in out


def test_cli_prints_a_hostile_title_as_one_plain_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    store.put_watch(make_watch())
    world = FakeWorld([[listing_item(135900, title="Mac\x1b[2J mini\n  Best: $1.00")]])
    environ = {"OPENROUTER_API_KEY": KEY}
    assert main(["check", "w1"], store=store, transport=world.transport(), environ=environ) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert [line for line in out.splitlines() if line.startswith("  Best:")] == [
        "  Best: $1,359.00 (meets target) Mac[2J mini Best: $1.00"
    ]


def test_cli_refuses_a_disabled_watch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    store.put_watch(make_watch().model_copy(update={"enabled": False}))
    world = FakeWorld([[listing_item(135900)]])
    code = main(
        ["check", "w1"],
        store=store,
        transport=world.transport(),
        environ={"OPENROUTER_API_KEY": KEY},
    )
    assert code == 1
    assert "disabled" in capsys.readouterr().err
    assert world.ai_bodies == [] and store.list_checks("w1") == []


def test_cli_dry_run_works_on_a_disabled_watch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = JsonFileStore(tmp_path / "s.json")
    store.put_watch(make_watch().model_copy(update={"enabled": False}))
    world = FakeWorld([[listing_item(135900)]])
    code = main(["check", "w1", "--dry-run"], store=store, transport=world.transport(), environ={})
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith("ok ") and "worst case $" in out  # the source was checked
    assert world.ai_bodies == [] and store.list_checks("w1") == []
