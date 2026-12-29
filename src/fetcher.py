"""News fetching, time-window filtering, deduplication, and extensible provider architecture."""

from __future__ import annotations

import json
import logging
import os
import re
from abc import ABC, abstractmethod
from calendar import timegm
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import httpx

from src.models import NewsArticle

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; DailySAPAI-PosterBot/1.0; +https://github.com/daily-sap-ai-poster)"
)
TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "ref")


SAP_AI_KEYWORDS = (
    "ai",
    "artificial intelligence",
    "joule",
    "agent",
    "agentic",
    "llm",
    "genai",
    "generative",
    "copilot",
    "machine learning",
    "ml",
    "ai core",
    "ai launchpad",
    "business ai",
    "knowledge graph",
    "rag",
    "mcp",
    "foundation model",
    "deep learning",
    "automation",
    "人工智能",
    "大模型",
    "智能体",
)


def is_sap_ai_related(article: NewsArticle) -> bool:
    """Return True if an SAP article has an explicit AI / Joule / Agent / LLM focus."""
    if "ai" in article.source.lower():
        return True
    haystack = f"{article.title} {article.summary}".lower()
    for kw in SAP_AI_KEYWORDS:
        if kw.isascii() and len(kw) <= 3:
            if re.search(rf"\b{re.escape(kw)}\b", haystack):
                return True
        elif kw in haystack:
            return True
    return False


def clean_html(raw_text: str, max_length: int = 1000) -> str:
    """Strip HTML tags, unescape entities, collapse whitespace, and truncate cleanly."""
    if not raw_text:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_text)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_length:
        return text[: max_length - 1].rstrip() + "…"
    return text


def normalize_url(url: str) -> str:
    """Normalize a URL by removing tracking params, fragments, and trailing slashes."""
    url = url.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES)
    ]
    clean_path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            clean_path,
            "",
            urlencode(clean_query, doseq=True),
            "",
        )
    )


def _parse_entry_datetime(entry: Any) -> datetime | None:
    """Extract a timezone-aware UTC datetime from a feedparser entry."""
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed_struct = entry.get(field)
        if parsed_struct:
            try:
                timestamp = timegm(parsed_struct)
                return datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (OverflowError, TypeError, ValueError):
                continue
    return None


class SeenURLStore:
    """Local JSON persistence for deduplicating previously processed article URLs."""

    def __init__(self, file_path: Path, retention_days: int = 90) -> None:
        self.file_path = file_path
        self.retention_days = retention_days
        self._seen: dict[str, str] = self._load()

    def _load(self) -> dict[str, str]:
        if not self.file_path.exists():
            return {}
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
            if isinstance(data, list):
                now_iso = datetime.now(timezone.utc).isoformat()
                return {str(url): now_iso for url in data}
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("读取去重文件失败 (%s)，将视为空记录: %s", self.file_path, exc)
        return {}

    def contains(self, url: str) -> bool:
        return normalize_url(url) in self._seen

    def mark_seen(self, urls: list[str]) -> None:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        for url in urls:
            norm = normalize_url(url)
            if norm:
                self._seen[norm] = now_iso

        cutoff = now - timedelta(days=self.retention_days)
        pruned: dict[str, str] = {}
        for url, ts in self._seen.items():
            try:
                seen_dt = datetime.fromisoformat(ts)
                if seen_dt.tzinfo is None:
                    seen_dt = seen_dt.replace(tzinfo=timezone.utc)
                if seen_dt >= cutoff:
                    pruned[url] = ts
            except ValueError:
                pruned[url] = now_iso
        self._seen = pruned

        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self.file_path.write_text(
            json.dumps(self._seen, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


class NewsSourceProvider(ABC):
    """Abstract base class for news providers (RSS, Brave Search API, etc.)."""

    @abstractmethod
    def fetch(self, category: Literal["sap", "ai"]) -> list[NewsArticle]:
        """Return raw candidate articles for a category."""


class RSSNewsProvider(NewsSourceProvider):
    """Fetches and parses RSS/Atom feeds configured in config/sources.json."""

    def __init__(
        self,
        sources_config: dict[str, Any],
        timeout_seconds: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.rss_sources: dict[str, list[dict[str, Any]]] = sources_config.get("rss_sources", {})
        self.timeout_seconds = timeout_seconds
        self.headers = {
            "User-Agent": user_agent,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        }

    def fetch(self, category: Literal["sap", "ai"]) -> list[NewsArticle]:
        feeds = self.rss_sources.get(category, [])
        articles: list[NewsArticle] = []

        with httpx.Client(
            timeout=self.timeout_seconds,
            headers=self.headers,
            follow_redirects=True,
        ) as client:
            for feed_cfg in feeds:
                if not feed_cfg.get("enabled", True):
                    continue
                name = str(feed_cfg.get("name", "Unknown Source"))
                url = str(feed_cfg.get("url", "")).strip()
                if not url:
                    continue

                feed_articles = self._fetch_single_feed(client, category, name, url)
                articles.extend(feed_articles)

        return articles

    def _fetch_single_feed(
        self,
        client: httpx.Client,
        category: Literal["sap", "ai"],
        name: str,
        url: str,
    ) -> list[NewsArticle]:
        try:
            response = client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("[%s] RSS 抓取失败，已优雅跳过 (%s): %s", name, url, exc)
            return []

        parsed = feedparser.parse(response.text)
        if parsed.bozo and not parsed.entries:
            logger.warning("[%s] RSS 解析异常且无有效条目，已跳过 (%s): %s", name, url, parsed.bozo_exception)
            return []

        results: list[NewsArticle] = []
        for entry in parsed.entries:
            title = clean_html(str(entry.get("title", "")), max_length=220)
            link = normalize_url(str(entry.get("link", "")))
            if not title or not link:
                continue

            raw_summary = str(entry.get("summary") or entry.get("description") or "")
            content_body = ""
            if entry.get("content"):
                first_content = entry["content"][0]
                if isinstance(first_content, dict):
                    content_body = str(first_content.get("value", ""))

            # Prefer richer full content snippet when RSS summary is short
            chosen_text = content_body if len(content_body) > len(raw_summary) else raw_summary

            results.append(
                NewsArticle(
                    title=title,
                    url=link,
                    source=name,
                    category=category,
                    summary=clean_html(chosen_text, max_length=1000),
                    published_at=_parse_entry_datetime(entry),
                )
            )

        logger.info("[%s] 抓取成功，获取 %d 条原始条目", name, len(results))
        return results


class BraveSearchNewsProvider(NewsSourceProvider):
    """Reserved extension hook for Brave Search API real-time news enrichment.

    Enable `search_providers.brave_search.enabled = true` in `config/sources.json`
    and set `BRAVE_SEARCH_API_KEY` in `.env` when ready to activate.
    """

    ENDPOINT = "https://api.search.brave.com/res/v1/news/search"

    def __init__(self, sources_config: dict[str, Any], timeout_seconds: float = 15.0) -> None:
        cfg = sources_config.get("search_providers", {}).get("brave_search", {})
        self.enabled: bool = bool(cfg.get("enabled", False))
        self.api_key_env: str = str(cfg.get("api_key_env", "BRAVE_SEARCH_API_KEY"))
        self.queries: dict[str, str] = cfg.get("queries", {})
        self.timeout_seconds = timeout_seconds

    def fetch(self, category: Literal["sap", "ai"]) -> list[NewsArticle]:
        if not self.enabled:
            return []

        api_key = os.getenv(self.api_key_env, "").strip()
        query = self.queries.get(category, "").strip()
        if not api_key or not query:
            logger.info("Brave Search 已开启但缺少 %s 或查询词，跳过补充抓取。", self.api_key_env)
            return []

        headers = {
            "Accept": "application/json",
            "X-Subscription-Token": api_key,
            "User-Agent": DEFAULT_USER_AGENT,
        }
        params = {"q": query, "count": 10, "freshness": "pd"}

        try:
            with httpx.Client(timeout=self.timeout_seconds, headers=headers) as client:
                resp = client.get(self.ENDPOINT, params=params)
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Brave Search [%s] 请求失败，已跳过: %s", category, exc)
            return []

        articles: list[NewsArticle] = []
        for item in payload.get("results", []):
            title = clean_html(str(item.get("title", "")), max_length=200)
            link = normalize_url(str(item.get("url", "")))
            if not title or not link:
                continue
            source = str(item.get("meta_url", {}).get("hostname") or "Brave News")
            articles.append(
                NewsArticle(
                    title=title,
                    url=link,
                    source=source,
                    category=category,
                    summary=clean_html(str(item.get("description", "")), max_length=420),
                    published_at=None,
                )
            )

        logger.info("Brave Search [%s] 补充获取 %d 条条目", category, len(articles))
        return articles


class NewsFetcher:
    """Coordinates multiple providers, time-window filtering, fallback, and deduplication."""

    def __init__(
        self,
        sources_path: Path,
        seen_urls_path: Path,
        providers: list[NewsSourceProvider] | None = None,
    ) -> None:
        self.sources_config = json.loads(sources_path.read_text(encoding="utf-8"))
        self.seen_store = SeenURLStore(seen_urls_path)
        self.providers: list[NewsSourceProvider] = providers or [
            RSSNewsProvider(self.sources_config),
            BraveSearchNewsProvider(self.sources_config),
        ]

    def fetch_candidates(
        self,
        *,
        no_dedup: bool = False,
        window_hours: int = 48,
        min_sap: int = 5,
        min_ai: int = 8,
        max_per_category: int = 18,
    ) -> dict[Literal["sap", "ai"], list[NewsArticle]]:
        """Fetch, deduplicate, and select candidate articles for both SAP and AI categories."""
        sap_articles = self._collect_for_category(
            "sap",
            no_dedup=no_dedup,
            window_hours=window_hours,
            min_required=min_sap,
            max_items=max_per_category,
        )
        ai_articles = self._collect_for_category(
            "ai",
            no_dedup=no_dedup,
            window_hours=window_hours,
            min_required=min_ai,
            max_items=max_per_category,
        )
        return {"sap": sap_articles, "ai": ai_articles}

    def mark_processed(self, articles: list[NewsArticle]) -> None:
        """Persist processed article URLs into data/seen_urls.json."""
        self.seen_store.mark_seen([a.url for a in articles])

    def _collect_for_category(
        self,
        category: Literal["sap", "ai"],
        *,
        no_dedup: bool,
        window_hours: int,
        min_required: int,
        max_items: int,
    ) -> list[NewsArticle]:
        raw: list[NewsArticle] = []
        for provider in self.providers:
            raw.extend(provider.fetch(category))

        # Batch-level deduplication by normalized URL
        unique_map: dict[str, NewsArticle] = {}
        for article in raw:
            norm = normalize_url(article.url)
            if norm and norm not in unique_map:
                unique_map[norm] = article

        all_unique = list(unique_map.values())
        epoch_min = datetime.min.replace(tzinfo=timezone.utc)
        if category == "sap":
            # Prioritize SAP x AI relevant articles first, then recency
            all_unique.sort(
                key=lambda a: (1 if is_sap_ai_related(a) else 0, a.published_at or epoch_min),
                reverse=True,
            )
        else:
            all_unique.sort(key=lambda a: a.published_at or epoch_min, reverse=True)

        if no_dedup:
            unseen = all_unique
        else:
            unseen = [a for a in all_unique if not self.seen_store.contains(a.url)]

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=window_hours)

        recent = [a for a in unseen if a.published_at is not None and a.published_at >= cutoff]

        if category == "sap":
            recent_ai = [a for a in recent if is_sap_ai_related(a)]
            unseen_ai = [a for a in unseen if is_sap_ai_related(a)]
            if len(recent_ai) >= 3:
                selected = recent_ai[:max_items]
                logger.info(
                    "[SAP] 最近 %dh 内命中 %d 条 SAP×AI 高相关候选",
                    window_hours,
                    len(selected),
                )
                return selected
            if unseen_ai:
                logger.info(
                    "[SAP] 最近 %dh 内 SAP×AI 仅 %d 条，已自动优先汇总历史未读 SAP×AI 候选（共 %d 条）",
                    window_hours,
                    len(recent_ai),
                    min(len(unseen_ai), max_items),
                )
                # Fill primarily with SAP x AI, plus recent general SAP only as minimal backup
                selected = unseen_ai[:max_items]
                return selected

        if len(recent) >= min_required:
            selected = recent[:max_items]
            logger.info("[%s] 最近 %dh 内筛选出 %d 条候选资讯", category.upper(), window_hours, len(selected))
            return selected

        # Graceful fallback: relax time window if recent articles are insufficient
        logger.info(
            "[%s] 最近 %dh 仅命中 %d 条（低于阈值 %d），自动放宽时间窗口补足候选",
            category.upper(),
            window_hours,
            len(recent),
            min_required,
        )
        selected = unseen[:max_items]

        # Last-resort fallback: if even unseen is empty, fall back to most recent overall
        if not selected and all_unique:
            logger.warning(
                "[%s] 所有条目均已处理过，已回退使用最新历史条目兜底（可用 --no-dedup 显式重跑）",
                category.upper(),
            )
            selected = all_unique[:max_items]

        logger.info("[%s] 最终保留 %d 条候选资讯", category.upper(), len(selected))
        return selected
