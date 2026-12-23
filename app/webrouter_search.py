from __future__ import annotations

import asyncio
from typing import Any

from web_router import AsyncWebRouter, DeadlineExceededError, ProviderError, WebRouterError

from app.exa_search import (
    EXA_SEARCH_RESULT_LIMIT,
    ExaSearchError,
    ExaSearchResult,
    fit_tool_output,
    normalize_result,
    serialized_size,
    trim_at_word,
)
from app.settings import Settings

# WebRouter returns page text, not highlights. Cap each result so the shared output
# ceiling still leaves evidence for the lower-ranked ones.
WEBROUTER_RESULT_TEXT_LIMIT = 1500


class WebRouterSearchClient:
    """Keyless `search_web` backend with the same result and error contract as Exa."""

    def __init__(self, settings: Settings, *, router: AsyncWebRouter | None = None):
        self._timeout_seconds = settings.exa_search_timeout_seconds
        self._owns_router = router is None
        # use_environment=False: never pick up provider keys from this process.
        # hop_timeout: a service that hangs may use a third of the deadline, so the
        # next ones still have time to answer.
        self._router = router or AsyncWebRouter(
            use_environment=False, hop_timeout=self._timeout_seconds / 3
        )

    async def close(self) -> None:
        if self._owns_router:
            await self._router.aclose()

    async def search(self, query: str) -> ExaSearchResult:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                response = await self._router.search(
                    query,
                    max_results=EXA_SEARCH_RESULT_LIMIT,
                    timeout=self._timeout_seconds,
                    data_apis=False,
                )
        except (TimeoutError, DeadlineExceededError) as exc:
            raise ExaSearchError("search_timeout") from exc
        except ProviderError as exc:
            code = {"timeout": "search_timeout", "rate_limit": "search_rate_limited"}.get(
                exc.kind, "search_unavailable"
            )
            raise ExaSearchError(code) from exc
        except WebRouterError as exc:
            raise ExaSearchError("search_unavailable") from exc

        results: list[dict[str, Any]] = []
        for item in response.results[:EXA_SEARCH_RESULT_LIMIT]:
            text = trim_at_word(
                (item.content or item.description).strip(), WEBROUTER_RESULT_TEXT_LIMIT
            )
            result = normalize_result(
                {
                    "title": item.title,
                    "url": item.url,
                    "publishedDate": item.published_date,
                    "highlights": [text],
                }
            )
            if result is not None:
                results.append(result)
        output = fit_tool_output(results)
        return ExaSearchResult(
            output=output,
            request_id=response.request_id,
            search_type=f"webrouter:{response.provider}",
            result_count=len(output["results"]),
            output_bytes=serialized_size(output),
            cost_dollars=None,
        )
