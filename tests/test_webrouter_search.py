from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from web_router import (
    AllProvidersFailedError,
    ConfigurationError,
    DeadlineExceededError,
    ProviderError,
    SearchResponse,
    SearchResult,
)

from app.call_state import CallService
from app.db import Database
from app.exa_search import EXA_TOOL_OUTPUT_MAX_BYTES, ExaSearchClient, ExaSearchError
from app.settings import Settings
from app.webrouter_search import WEBROUTER_RESULT_TEXT_LIMIT, WebRouterSearchClient


class FakeRouter:
    def __init__(self, results=(), *, error: Exception | None = None, delay: float = 0):
        self.results = list(results)
        self.error = error
        self.delay = delay
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.closed = False

    async def search(self, query: str, **kwargs: object) -> SearchResponse:
        self.calls.append((query, kwargs))
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return SearchResponse(
            provider="nimble", query=query, results=self.results, request_id="router_1"
        )

    async def aclose(self) -> None:
        self.closed = True


async def test_webrouter_search_returns_the_exa_result_shape(settings):
    router = FakeRouter(
        [
            SearchResult(
                url="https://example.com/hours",
                title="Example Clinic",
                content="Open 9 to 5.",
                published_date="2026-07-15",
            ),
            SearchResult(url="https://example.com/b", description="Snippet only."),
            SearchResult(url="ftp://example.com/skipped", content="Not a web page."),
        ]
    )
    result = await WebRouterSearchClient(settings, router=router).search("Example Clinic hours")

    assert router.calls == [
        ("Example Clinic hours", {"max_results": 10, "timeout": 3.0, "data_apis": False})
    ]
    assert result.output == {
        "ok": True,
        "results": [
            {
                "title": "Example Clinic",
                "url": "https://example.com/hours",
                "highlights": ["Open 9 to 5."],
                "published_date": "2026-07-15",
            },
            {
                "title": "example.com",
                "url": "https://example.com/b",
                "highlights": ["Snippet only."],
            },
        ],
    }
    assert result.result_count == 2
    assert result.search_type == "webrouter:nimble"
    assert result.request_id == "router_1"
    assert result.cost_dollars is None


async def test_webrouter_search_keeps_evidence_for_every_result_within_the_output_cap(settings):
    router = FakeRouter(
        SearchResult(url=f"https://example.com/{index}", content="word " * 5000)
        for index in range(12)
    )
    result = await WebRouterSearchClient(settings, router=router).search("long pages")

    assert result.result_count == 10
    assert result.output_bytes <= EXA_TOOL_OUTPUT_MAX_BYTES
    for item in result.output["results"]:
        assert 0 < len(item["highlights"][0]) <= WEBROUTER_RESULT_TEXT_LIMIT + 1


async def test_webrouter_search_allows_an_empty_result_list(settings):
    result = await WebRouterSearchClient(settings, router=FakeRouter()).search("nothing")
    assert result.output == {"ok": True, "results": []}


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (DeadlineExceededError("auto", 3.0), "search_timeout"),
        (ProviderError("nimble", "slow", kind="timeout"), "search_timeout"),
        (ProviderError("nimble", "slow down", kind="rate_limit"), "search_rate_limited"),
        (AllProvidersFailedError("auto", "all failed", {}), "search_unavailable"),
        (ConfigurationError("bad setup"), "search_unavailable"),
    ],
)
async def test_webrouter_search_maps_failures_to_safe_codes(settings, error, code):
    with pytest.raises(ExaSearchError) as caught:
        await WebRouterSearchClient(settings, router=FakeRouter(error=error)).search("query")
    assert caught.value.code == code
    assert str(caught.value) == code


async def test_webrouter_search_enforces_the_wall_clock_deadline(settings):
    settings.exa_search_timeout_seconds = 0.01
    with pytest.raises(ExaSearchError) as caught:
        await WebRouterSearchClient(settings, router=FakeRouter(delay=5)).search("query")
    assert caught.value.code == "search_timeout"


async def test_webrouter_client_never_reads_provider_keys_and_closes_its_router(
    settings, monkeypatch
):
    created: list[dict[str, object]] = []
    owned = FakeRouter()

    def build(**kwargs: object) -> FakeRouter:
        created.append(kwargs)
        return owned

    monkeypatch.setattr("app.webrouter_search.AsyncWebRouter", build)
    settings.exa_search_timeout_seconds = 6.0
    await WebRouterSearchClient(settings).close()
    assert created == [{"use_environment": False, "hop_timeout": 2.0}]
    assert owned.closed is True

    injected = FakeRouter()
    await WebRouterSearchClient(settings, router=injected).close()
    assert injected.closed is False


def test_search_provider_defaults_to_exa_and_rejects_unknown_names(settings):
    assert settings.search_provider == "exa"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, search_provider="other")


@pytest.mark.parametrize(
    ("provider", "client"), [("exa", ExaSearchClient), ("webrouter", WebRouterSearchClient)]
)
async def test_call_service_builds_the_selected_search_client(settings, provider, client):
    settings.search_provider = provider
    service = CallService(
        settings, Database(settings.database_path), twilio=SimpleNamespace(), openai=object()
    )
    assert type(service.exa) is client
    await service.stop()
