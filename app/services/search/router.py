import asyncio
import re
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.core.config import settings


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str
    source: str


class SearchBackend(Protocol):
    name: str

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]: ...


class DuckDuckGoBackend:
    """Zero-key DuckDuckGo search backend via ddgs."""

    name = "duckduckgo"

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        from ddgs import DDGS  # type: ignore

        def _run() -> list[dict]:
            return list(DDGS().text(query, max_results=max_results))

        rows = await asyncio.to_thread(_run)
        return [
            SearchHit(
                title=r.get("title", ""),
                url=r.get("href", ""),
                snippet=r.get("body", ""),
                source=self.name,
            )
            for r in rows
            if r.get("href")
        ]


class SearXNGBackend:
    """Self-hosted SearXNG JSON API backend."""

    name = "searxng"

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{self.base_url}/search",
                params={"q": query, "format": "json"},
            )
            resp.raise_for_status()
            data = resp.json()
        return [
            SearchHit(
                title=r.get("title", ""),
                url=r.get("url", ""),
                snippet=r.get("content", ""),
                source=self.name,
            )
            for r in data.get("results", [])[:max_results]
            if r.get("url")
        ]


class OpenAlexBackend:
    """Free academic graph API (100k req/day) for professors, labs, and papers."""

    name = "openalex"

    async def search_authors_and_works(
        self, university_name: str, topic: str, max_results: int = 5
    ) -> dict[str, list[dict]]:
        params_base = {"mailto": settings.openalex_email}
        async with httpx.AsyncClient(timeout=10.0) as client:
            inst_resp = await client.get(
                "https://api.openalex.org/institutions",
                params={**params_base, "search": university_name, "per-page": 1},
            )
            inst_resp.raise_for_status()
            insts = inst_resp.json().get("results", [])
            if not insts:
                return {"professors": [], "works": []}
            inst_id = insts[0]["id"].split("/")[-1]

            works_resp = await client.get(
                "https://api.openalex.org/works",
                params={
                    **params_base,
                    "filter": f"authorships.institutions.id:{inst_id}",
                    "search": topic,
                    "sort": "cited_by_count:desc",
                    "per-page": max_results,
                },
            )
            works_resp.raise_for_status()
            works = works_resp.json().get("results", [])

        professors: list[dict] = []
        seen_names: set[str] = set()
        work_summaries: list[dict] = []
        for w in works:
            title = w.get("title") or ""
            year = w.get("publication_year")
            work_summaries.append({"title": title, "year": year, "doi": w.get("doi", "")})
            for auth in w.get("authorships", []):
                insts_list = auth.get("institutions") or []
                if not any(str((inst or {}).get("id") or "").rstrip("/").endswith(inst_id) for inst in insts_list):
                    continue
                author_name = (auth.get("author") or {}).get("display_name", "")
                if author_name and author_name not in seen_names:
                    seen_names.add(author_name)
                    professors.append({"name": author_name, "topic": topic, "sample_paper": title})

        return {"professors": professors[:max_results], "works": work_summaries}


class MultiSearchRouter:
    """Round-robin + failover web search router across free backends."""

    def __init__(self, backends: list[SearchBackend] | None = None) -> None:
        if backends is not None:
            self.backends = backends
        else:
            self.backends = []
            if settings.searxng_url:
                self.backends.append(SearXNGBackend(settings.searxng_url))
            self.backends.append(DuckDuckGoBackend())
        self._cursor = 0

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        if not self.backends:
            return []
        ordered = self.backends[self._cursor :] + self.backends[: self._cursor]
        self._cursor = (self._cursor + 1) % len(self.backends)

        for backend in ordered:
            try:
                hits = await backend.search(query, max_results=max_results)
                if hits:
                    return hits
            except Exception:
                continue
        return []


async def fetch_clean_markdown(url: str, max_chars: int = 4000) -> str:
    """Fetch a webpage into compact text/Markdown using Crawl4AI if available, else fast httpx."""
    try:
        from crawl4ai import AsyncWebCrawler  # type: ignore

        async with AsyncWebCrawler() as crawler:
            res = await crawler.arun(url=url)
            if res and res.markdown:
                return res.markdown[:max_chars]
    except Exception:
        pass

    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            html = resp.text
    except Exception:
        return ""

    text = re.sub(r"(?is)<(script|style|nav|footer|header).*?>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]
