"""News fetching, 3-layer deduplication (URL + 30-day title/entity + same-day clustering), and extensible providers."""

from __future__ import annotations

import json
import logging
import os
import re
from abc import ABC, abstractmethod
from calendar import timegm
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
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
TRACKING_QUERY_PREFIXES = ("utm_",)
TRACKING_QUERY_KEYS = frozenset(
    {
        "ref",
        "source",
        "spm",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "from",
        "isappinstalled",
        "nsukey",
        "share_source",
        "si",
        "s",
    }
)

TITLE_SIMILARITY_THRESHOLD = 0.72
HISTORY_TITLE_WINDOW_DAYS = 30
HISTORY_RETENTION_DAYS = 90

GENERIC_EN_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
        "about", "your", "their", "will", "have", "has", "are", "was", "were", "can",
        "how", "why", "what", "when", "where", "new", "more", "most", "out", "all",
        "now", "day", "year", "years", "news", "blog", "post", "inside", "using",
        "ai", "sap", "tech", "enterprise", "data", "cloud", "model", "models", "agent",
        "agents", "platform", "system", "systems", "business", "company", "companies",
    }
)

GENERIC_ZH_STOPWORDS = frozenset(
    {
        "智能体", "大模型", "企业", "全球", "今日", "新增", "推出", "发布", "升级",
        "扩展", "宣布", "最新", "报道", "技术", "平台", "方案", "服务", "核心", "深度",
    }
)

SOURCE_AUTHORITY_BONUS: dict[str, int] = {
    "SAP News Center": 300,
    "SAP News - AI": 300,
    "SAP Community - Technology": 260,
    "SAP Community - AI": 260,
    "GitHub Releases - SAP AI SDK (JS)": 270,
    "GitHub Releases - SAP AI SDK (Java)": 270,
    "Google News - SAP AI": 220,
    "OpenAI News": 280,
    "Google AI Blog": 280,
    "Anthropic News": 280,
    "Hugging Face Blog": 260,
    "Simon Willison": 250,
    "Hacker News AI": 230,
    "TechCrunch AI": 190,
    "The Verge AI": 175,
    "VentureBeat AI": 170,
}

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
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", haystack):
                return True
        elif kw in haystack:
            return True
    return False


ARTICLE_MAX_CHARS = 3600
ARTICLE_HEAD_CHARS = 2800
ARTICLE_TAIL_CHARS = 800
HEAD_TAIL_SEPARATOR = "\n[...中段略...]\n"

_NOISE_BLOCK_RE = re.compile(
    r"<!--.*?-->|"
    r"<(?P<tag>script|style|noscript|svg|nav|header|footer|aside|form|iframe)\b[^>]*>.*?</(?P=tag)>",
    flags=re.IGNORECASE | re.DOTALL,
)
_RSS_BOILERPLATE_TAIL_RE = re.compile(
    r"(?:\s*(?:The post .+? appeared first on .+?\.|Read the full article at .+?\.|"
    r"Continue reading .+?\.|Subscribe to the SAP News Center .+?Sign up (?:now|today)\.?|"
    r"Get the latest SAP news delivered to your inbox .+?Sign up for our newsletter\.?|"
    r"Subscribe to .+? newsletter\.?))+\s*$",
    flags=re.IGNORECASE,
)


def clean_html(
    raw_text: str,
    max_length: int = ARTICLE_MAX_CHARS,
    *,
    head_tail: bool = True,
    head_length: int = ARTICLE_HEAD_CHARS,
    tail_length: int = ARTICLE_TAIL_CHARS,
) -> str:
    """Strip nav/script/footer noise and HTML tags, then keep head+tail for long articles (>3600 chars)."""
    if not raw_text:
        return ""
    text = _NOISE_BLOCK_RE.sub(" ", raw_text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = _RSS_BOILERPLATE_TAIL_RE.sub("", text).strip()

    if len(text) <= max_length:
        return text

    if head_tail and max_length >= 600:
        eff_head = min(head_length, max_length)
        eff_tail = min(tail_length, max(0, max_length - eff_head))
        if eff_tail > 0 and len(text) > eff_head + eff_tail:
            head_part = text[:eff_head].rstrip()
            tail_part = text[-eff_tail:].lstrip()
            return f"{head_part}{HEAD_TAIL_SEPARATOR}{tail_part}"

    return text[: max_length - 1].rstrip() + "…"


def normalize_url(url: str) -> str:
    """Layer 1 strong URL normalization: unify https, lowercase host, strip trailing /, fragment, and tracking params."""
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        scheme = "https"
    elif not scheme:
        scheme = "https"

    netloc = parsed.netloc.lower()
    if netloc.endswith(":80") or netloc.endswith(":443"):
        netloc = netloc.rsplit(":", 1)[0]

    clean_query = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES)
        and k.lower() not in TRACKING_QUERY_KEYS
    )
    clean_path = re.sub(r"/{2,}", "/", parsed.path).rstrip("/") or "/"
    return urlunparse(
        (
            scheme,
            netloc,
            clean_path,
            "",
            urlencode(clean_query, doseq=True),
            "",
        )
    )


def url_dedup_key(url: str) -> str:
    """Canonical URL comparison key (also strips leading www. for cross-alias matching)."""
    norm = normalize_url(url)
    if not norm:
        return ""
    parsed = urlparse(norm)
    host = parsed.netloc[4:] if parsed.netloc.startswith("www.") else parsed.netloc
    return urlunparse((parsed.scheme, host, parsed.path, "", parsed.query, ""))


def normalize_title_for_similarity(title: str) -> str:
    """Normalize Chinese/English headline for fuzzy SequenceMatcher comparison."""
    text = (title or "").lower()
    text = re.sub(r"【[^】]{1,8}】|\[[^\]]{1,12}\]", " ", text)
    text = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_title_entities(title: str) -> set[str]:
    """Extract distinctive English/numeric/Chinese entity tokens from a title."""
    norm = normalize_title_for_similarity(title)
    entities: set[str] = set()

    # English proper nouns, product names, and distinct numbers (e.g. pigment, joule, 10.2, 2611, btp, rust)
    for tok in re.findall(r"[a-z][a-z0-9-]{2,}|\d+(?:\.\d+)?", norm):
        if tok not in GENERIC_EN_STOPWORDS:
            entities.add(tok)

    # Distinctive Chinese multi-char chunks (sliding 2-char shingles for short segments minus generic words)
    for zh_seg in re.findall(r"[\u4e00-\u9fff]{2,}", norm):
        if zh_seg not in GENERIC_ZH_STOPWORDS and len(zh_seg) <= 6:
            entities.add(zh_seg)
        elif len(zh_seg) > 6:
            for i in range(0, len(zh_seg) - 1):
                gram = zh_seg[i : i + 2]
                if gram not in GENERIC_ZH_STOPWORDS:
                    entities.add(gram)

    return entities


def titles_are_similar(
    title_a: str,
    title_b: str,
    *,
    threshold: float = TITLE_SIMILARITY_THRESHOLD,
) -> tuple[bool, float, str]:
    """Return (is_similar, score, reason) using SequenceMatcher + core entity overlap."""
    norm_a = normalize_title_for_similarity(title_a)
    norm_b = normalize_title_for_similarity(title_b)
    if not norm_a or not norm_b:
        return False, 0.0, ""

    if norm_a == norm_b:
        return True, 1.0, "标题完全一致"

    compact_a = norm_a.replace(" ", "")
    compact_b = norm_b.replace(" ", "")
    ratio = max(
        SequenceMatcher(None, norm_a, norm_b).ratio(),
        SequenceMatcher(None, compact_a, compact_b).ratio(),
    )
    if ratio >= threshold:
        return True, ratio, f"标题相似度 {ratio:.2f} >= {threshold:.2f}"

    # Distinctive ASCII/proper-noun entity overlap catches cross-language or multi-outlet rewrites
    en_a = {
        t
        for t in re.findall(r"[a-z][a-z0-9-]{2,}|\d+(?:\.\d+)?", norm_a)
        if t not in GENERIC_EN_STOPWORDS
    }
    en_b = {
        t
        for t in re.findall(r"[a-z][a-z0-9-]{2,}|\d+(?:\.\d+)?", norm_b)
        if t not in GENERIC_EN_STOPWORDS
    }
    shared_en = en_a & en_b
    if len(shared_en) >= 2:
        smaller = min(len(en_a), len(en_b))
        containment = len(shared_en) / max(1, smaller)
        jaccard = len(shared_en) / max(1, len(en_a | en_b))
        if containment >= 0.66 or jaccard >= 0.50 or (len(shared_en) >= 3 and containment >= 0.50):
            return (
                True,
                max(ratio, containment),
                f"核心实体重叠({', '.join(sorted(shared_en)[:4])})",
            )

    # Same distinctive brand/product name (len >= 5, e.g. pigment/joule/claude/etched) + strong textual similarity
    distinctive_shared = sorted(t for t in shared_en if len(t) >= 5 and any(ch.isalpha() for ch in t))
    if distinctive_shared and ratio >= 0.58:
        return (
            True,
            ratio,
            f"同核心专名({', '.join(distinctive_shared[:3])})+相似度 {ratio:.2f}",
        )

    # Full entity overlap (handles Chinese-only or mixed rewrites)
    ent_a = extract_title_entities(title_a)
    ent_b = extract_title_entities(title_b)
    shared = ent_a & ent_b
    if len(shared) >= 3:
        smaller = min(len(ent_a), len(ent_b))
        containment = len(shared) / max(1, smaller)
        if containment >= 0.72:
            return (
                True,
                max(ratio, containment),
                f"实体集合高度重叠({', '.join(sorted(shared)[:4])})",
            )

    return False, ratio, ""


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


def _parse_iso_utc(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        try:
            dt = datetime.strptime(ts[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            return None


class SeenURLStore:
    """Backward-compatible 90-day persistent store for URLs and published briefing history."""

    def __init__(
        self,
        file_path: Path,
        retention_days: int = HISTORY_RETENTION_DAYS,
    ) -> None:
        self.file_path = file_path
        self.retention_days = retention_days
        self._seen: dict[str, str] = {}
        self._seen_keys: set[str] = set()
        self._published_items: list[dict[str, str]] = []
        self._load()

    def _load(self) -> None:
        if not self.file_path.exists():
            return
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("读取去重历史文件失败 (%s)，将视为空记录: %s", self.file_path, exc)
            return

        now_iso = datetime.now(timezone.utc).isoformat()
        if isinstance(data, dict) and ("seen_urls" in data or "published_items" in data):
            raw_seen = data.get("seen_urls", {})
            if isinstance(raw_seen, dict):
                for url, ts in raw_seen.items():
                    norm = normalize_url(str(url))
                    if norm:
                        self._seen[norm] = str(ts)
            raw_pub = data.get("published_items", [])
            if isinstance(raw_pub, list):
                for rec in raw_pub:
                    if isinstance(rec, dict):
                        norm = normalize_url(str(rec.get("url", "")))
                        item_rec = {
                            "date": str(rec.get("date", "")).strip(),
                            "published_at": str(rec.get("published_at") or now_iso),
                            "url": norm,
                            "title": str(rec.get("title", "")).strip(),
                            "raw_title": str(rec.get("raw_title", "")).strip(),
                            "source": str(rec.get("source", "")).strip(),
                        }
                        self._published_items.append(item_rec)
                        if norm and norm not in self._seen:
                            self._seen[norm] = item_rec["published_at"]
        elif isinstance(data, dict):
            # Legacy v1 flat {url: iso_ts} format
            for url, ts in data.items():
                norm = normalize_url(str(url))
                if norm:
                    self._seen[norm] = str(ts)
        elif isinstance(data, list):
            for url in data:
                norm = normalize_url(str(url))
                if norm:
                    self._seen[norm] = now_iso

        self._rebuild_key_index()

    def _rebuild_key_index(self) -> None:
        self._seen_keys = {url_dedup_key(u) for u in self._seen if u}
        for rec in self._published_items:
            key = url_dedup_key(rec.get("url", ""))
            if key:
                self._seen_keys.add(key)

    def contains(self, url: str) -> bool:
        key = url_dedup_key(url)
        return bool(key) and key in self._seen_keys

    def get_recent_published(self, *, days: int = HISTORY_TITLE_WINDOW_DAYS) -> list[dict[str, str]]:
        """Return published history items within the past `days` days (newest first)."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        recent: list[dict[str, str]] = []
        for rec in self._published_items:
            dt = _parse_iso_utc(rec.get("published_at", "")) or _parse_iso_utc(rec.get("date", ""))
            if dt is None or dt >= cutoff:
                recent.append(rec)
        recent.sort(key=lambda r: r.get("published_at") or r.get("date") or "", reverse=True)
        return recent

    def find_similar_published(
        self,
        title: str,
        *,
        days: int = HISTORY_TITLE_WINDOW_DAYS,
    ) -> tuple[dict[str, str] | None, str]:
        """Check whether `title` matches any published article from the past `days` days."""
        for rec in self.get_recent_published(days=days):
            for hist_title in (rec.get("raw_title", ""), rec.get("title", "")):
                if not hist_title:
                    continue
                matched, _, reason = titles_are_similar(title, hist_title)
                if matched:
                    return rec, reason
        return None, ""

    def _prune_and_save(self) -> None:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        cutoff = now - timedelta(days=self.retention_days)

        pruned_seen: dict[str, str] = {}
        for url, ts in self._seen.items():
            dt = _parse_iso_utc(ts)
            if dt is None or dt >= cutoff:
                pruned_seen[url] = ts or now_iso
        self._seen = pruned_seen

        pruned_pub: list[dict[str, str]] = []
        seen_pub_keys: set[tuple[str, str]] = set()
        for rec in self._published_items:
            dt = _parse_iso_utc(rec.get("published_at", "")) or _parse_iso_utc(rec.get("date", ""))
            if dt is not None and dt < cutoff:
                continue
            dedup_sig = (url_dedup_key(rec.get("url", "")), normalize_title_for_similarity(rec.get("title", "")))
            if dedup_sig in seen_pub_keys:
                continue
            seen_pub_keys.add(dedup_sig)
            pruned_pub.append(rec)
        self._published_items = pruned_pub
        self._rebuild_key_index()

        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "seen_urls": self._seen,
            "published_items": self._published_items,
        }
        self.file_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def mark_seen(self, urls: list[str]) -> None:
        """Record URLs into the 90-day rolling store (legacy helper preserved for compatibility)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        for url in urls:
            norm = normalize_url(url)
            if norm:
                self._seen[norm] = now_iso
        self._prune_and_save()

    def mark_published(self, records: list[dict[str, str]]) -> int:
        """Persist final published briefing items (URL + date + title + raw_title + source)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        added = 0
        for rec in records:
            norm_url = normalize_url(rec.get("url", ""))
            title = str(rec.get("title", "")).strip()
            raw_title = str(rec.get("raw_title", "")).strip()
            source = str(rec.get("source", "")).strip()
            date_str = str(rec.get("date", "")).strip() or now_iso[:10]
            pub_at = str(rec.get("published_at", "")).strip() or now_iso

            if not norm_url and not title:
                continue
            if norm_url:
                self._seen[norm_url] = pub_at

            entry = {
                "date": date_str,
                "published_at": pub_at,
                "url": norm_url,
                "title": title,
                "raw_title": raw_title,
                "source": source,
            }
            # Replace existing entry if same URL or exact title on same date
            new_key = url_dedup_key(norm_url)
            replaced = False
            for idx, existing in enumerate(self._published_items):
                if new_key and url_dedup_key(existing.get("url", "")) == new_key:
                    self._published_items[idx] = entry
                    replaced = True
                    break
            if not replaced:
                self._published_items.append(entry)
            added += 1

        self._prune_and_save()
        return added


def _article_quality_score(article: NewsArticle) -> tuple[int, int, float]:
    """Score article richness & source authority for same-day event clustering."""
    authority = SOURCE_AUTHORITY_BONUS.get(article.source, 100)
    body_len = len((article.summary or "").strip())
    ts = article.published_at.timestamp() if article.published_at else 0.0
    return (body_len + authority, authority, ts)


def deduplicate_same_day_articles(
    articles: list[NewsArticle],
) -> tuple[list[NewsArticle], int]:
    """Cluster same-day multi-source articles covering the same event and keep the richest one.

    Inspired by BettaFish cross-source verification: instead of silently dropping other outlets,
    preserve distinct corroborating source names in `corroborated_by` and retain max `community_points`.
    """
    clusters: list[NewsArticle] = []
    merged_count = 0

    for article in articles:
        matched_idx: int | None = None
        for idx, rep in enumerate(clusters):
            if url_dedup_key(article.url) == url_dedup_key(rep.url):
                matched_idx = idx
                break
            sim, _, _ = titles_are_similar(article.title, rep.title)
            if sim:
                matched_idx = idx
                break

        if matched_idx is None:
            clusters.append(article)
        else:
            merged_count += 1
            existing = clusters[matched_idx]
            if _article_quality_score(article) > _article_quality_score(existing):
                winner, loser = article, existing
            else:
                winner, loser = existing, article

            merged_corrob: list[str] = list(winner.corroborated_by)
            for src in [loser.source, *loser.corroborated_by]:
                if src and src != winner.source and src not in merged_corrob:
                    merged_corrob.append(src)
            winner.corroborated_by = merged_corrob
            winner.community_points = max(winner.community_points, loser.community_points)
            clusters[matched_idx] = winner

    return clusters, merged_count


def _keyword_in_text(keyword: str, haystack_lower: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    if kw.isascii() and len(kw) <= 3:
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", haystack_lower))
    return kw in haystack_lower


def compute_signal_score(
    article: NewsArticle,
    scoring_cfg: dict[str, Any] | None = None,
) -> int:
    """Compute a zero-cost rule-based signal-to-noise score (inspired by TrendRadar & Horizon)."""
    cfg = scoring_cfg or {}
    boost_keywords: list[str] = list(cfg.get("boost_keywords") or [])
    penalty_keywords: list[str] = list(cfg.get("penalty_keywords") or [])

    score = SOURCE_AUTHORITY_BONUS.get(article.source, 120)
    haystack = f"{article.title} {article.summary[:800]}".lower()

    if article.category == "sap" and is_sap_ai_related(article):
        score += 180

    # Reward substantive articles over one-line blurbs
    body_len = len((article.summary or "").strip())
    if body_len >= 1200:
        score += 80
    elif body_len >= 500:
        score += 45

    # Multi-source corroboration bonus (strongest news-heat signal)
    score += min(len(article.corroborated_by), 4) * 130

    # Community discussion heat bonus (e.g. Hacker News points — balanced so official labs/media aren't crowded out)
    if article.community_points >= 120:
        score += min(110, 35 + article.community_points // 8)

    # Technical / hard-news boost keywords (capped to avoid keyword stuffing)
    boost_hits = sum(1 for kw in boost_keywords if _keyword_in_text(kw, haystack))
    score += min(boost_hits, 5) * 35

    # PR / webinar / deal noise penalty
    penalty_hits = sum(1 for kw in penalty_keywords if _keyword_in_text(kw, haystack))
    score -= penalty_hits * 220

    article.signal_score = score
    return score


_ANTIBOT_HINTS = (
    "enable javascript",
    "just a moment",
    "cf-browser-verification",
    "access denied",
    "captcha",
    "verify you are human",
    "please turn javascript on",
    "attention required! | cloudflare",
)
_ENRICH_SKIP_HOSTS = frozenset(
    {
        "news.google.com",
        "community.sap.com",
        "github.com",
        "x.com",
        "twitter.com",
        "youtube.com",
        "youtu.be",
        "reddit.com",
        "www.reddit.com",
    }
)


def extract_article_main_html(html_text: str) -> str:
    """Extract the most likely main article container (<article> or <main>) before cleaning."""
    if not html_text:
        return ""
    for tag in ("article", "main"):
        matches = re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", html_text, flags=re.IGNORECASE | re.DOTALL)
        if matches:
            longest = max(matches, key=len)
            if len(longest) >= 400:
                return longest
    return html_text


def enrich_short_articles(
    articles: list[NewsArticle],
    enrichment_cfg: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Zero-cost full-text enrichment for shortlisted short-summary RSS/HN articles (inspired by Agent-Reach).

    Only fetches shortlisted candidates whose cleaned summary is shorter than `min_chars_trigger`,
    capped at `max_articles_per_run`, and gracefully keeps the original RSS summary on any block/error.
    """
    cfg = enrichment_cfg or {}
    if not cfg.get("enabled", True):
        return 0, 0

    min_trigger = int(cfg.get("min_chars_trigger", 500))
    max_per_run = int(cfg.get("max_articles_per_run", 8))
    timeout_sec = float(cfg.get("timeout_seconds", 8.0))

    targets: list[NewsArticle] = []
    for art in articles:
        if len((art.summary or "").strip()) >= min_trigger:
            continue
        host = urlparse(art.url).netloc.lower()
        if host in _ENRICH_SKIP_HOSTS or any(host.endswith("." + skip) for skip in _ENRICH_SKIP_HOSTS):
            continue
        if art.url.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".mp4", ".zip")):
            continue
        targets.append(art)
        if len(targets) >= max_per_run:
            break

    if not targets:
        return 0, 0

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    enriched_count = 0
    before_lens: list[int] = []
    after_lens: list[int] = []

    with httpx.Client(timeout=timeout_sec, headers=headers, follow_redirects=True) as client:
        for art in targets:
            orig_len = len((art.summary or "").strip())
            try:
                resp = client.get(art.url)
                if resp.status_code != 200:
                    continue
                ctype = resp.headers.get("content-type", "").lower()
                if "html" not in ctype and "xml" not in ctype:
                    continue
                raw_html = resp.text[:350_000]
                lower_head = raw_html[:6000].lower()
                if any(hint in lower_head for hint in _ANTIBOT_HINTS):
                    continue

                main_html = extract_article_main_html(raw_html)
                cleaned = clean_html(
                    main_html,
                    max_length=ARTICLE_MAX_CHARS,
                    head_tail=True,
                    head_length=ARTICLE_HEAD_CHARS,
                    tail_length=ARTICLE_TAIL_CHARS,
                )
                if len(cleaned) >= max(450, orig_len + 200):
                    # Preserve HN discussion prefix if present
                    if art.source == "Hacker News AI" and art.summary.startswith("[HN"):
                        prefix = art.summary.split("]", 1)[0] + "] "
                        art.summary = f"{prefix}{cleaned}"
                    else:
                        art.summary = cleaned
                    enriched_count += 1
                    before_lens.append(orig_len)
                    after_lens.append(len(art.summary))
            except Exception as exc:  # noqa: BLE001
                logger.debug("[短文补全] 跳过 (%s): %s", art.url, exc)
                continue

    if enriched_count:
        avg_before = sum(before_lens) // enriched_count
        avg_after = sum(after_lens) // enriched_count
        logger.info(
            "[短文补全] 尝试 %d 篇短摘要，成功补全 %d 篇（平均从 %d 字符扩充至 %d 字符）",
            len(targets),
            enriched_count,
            avg_before,
            avg_after,
        )
    else:
        logger.info("[短文补全] 尝试 %d 篇短摘要，均保留原 RSS 摘要（目标站限流或无更长正文）", len(targets))

    return len(targets), enriched_count


class NewsSourceProvider(ABC):
    """Abstract base class for news providers (RSS, Hacker News, Brave Search API, etc.)."""

    @abstractmethod
    def fetch(self, category: Literal["sap", "ai"]) -> list[NewsArticle]:
        """Return raw candidate articles for a category."""


_HN_SKIP_PREFIXES = ("ask hn:", "tell hn:", "launch hn:", "who is hiring")
_OLD_YEAR_RE = re.compile(r"\((?:19\d\d|20[01]\d|202[0-5])\)")
MAX_ENTRIES_PER_FEED = 40


class HackerNewsProvider(NewsSourceProvider):
    """Zero-cost high-signal Hacker News radar via Algolia HN API (inspired by Thysrael/Horizon)."""

    ENDPOINT = "https://hn.algolia.com/api/v1/search_by_date"

    def __init__(self, sources_config: dict[str, Any], timeout_seconds: float = 12.0) -> None:
        cfg = sources_config.get("hackernews", {})
        self.enabled: bool = bool(cfg.get("enabled", False))
        self.min_points: int = int(cfg.get("min_points", 120))
        self.hits_per_page: int = int(cfg.get("hits_per_page", 35))
        self.ai_keywords: list[str] = list(cfg.get("ai_keywords") or [])
        self.timeout_seconds = timeout_seconds
        self._cache: list[dict[str, Any]] | None = None

    def _load_hits(self) -> list[dict[str, Any]]:
        if self._cache is not None:
            return self._cache
        params = {
            "tags": "story",
            "numericFilters": f"points>={self.min_points}",
            "hitsPerPage": self.hits_per_page,
        }
        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                headers={"User-Agent": DEFAULT_USER_AGENT},
                follow_redirects=True,
            ) as client:
                resp = client.get(self.ENDPOINT, params=params)
                resp.raise_for_status()
                self._cache = list(resp.json().get("hits", []))
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[Hacker News AI] 抓取失败，已优雅跳过: %s", exc)
            self._cache = []
        return self._cache

    def fetch(self, category: Literal["sap", "ai"]) -> list[NewsArticle]:
        if not self.enabled:
            return []

        hits = self._load_hits()
        if not hits:
            return []

        articles: list[NewsArticle] = []
        for hit in hits:
            title = clean_html(str(hit.get("title") or ""), max_length=220, head_tail=False)
            raw_url = str(hit.get("url") or "").strip()
            if not title or not raw_url:
                continue

            lower_title = title.lower()
            # Filter out self-post discussions (Ask/Tell HN) and historical throwbacks like (2024)
            if lower_title.startswith(_HN_SKIP_PREFIXES) or _OLD_YEAR_RE.search(title):
                continue

            link = normalize_url(raw_url)
            if not link:
                continue

            is_sap_hit = "sap " in f" {lower_title} " and any(
                k in lower_title for k in ("btp", "hana", "erp", "joule", "abap", "cloud")
            )
            is_ai_hit = any(_keyword_in_text(kw, lower_title) for kw in self.ai_keywords)

            if category == "sap" and not is_sap_hit:
                continue
            if category == "ai" and (not is_ai_hit or is_sap_hit):
                continue

            points = int(hit.get("points") or 0)
            comments = int(hit.get("num_comments") or 0)
            story_text = clean_html(str(hit.get("story_text") or ""), max_length=1200, head_tail=False)
            hn_prefix = f"[HN 热度: {points}赞 / {comments}评论]"
            summary = f"{hn_prefix} {story_text}".strip() if story_text else f"{hn_prefix} {title}"

            pub_dt: datetime | None = None
            created_at = str(hit.get("created_at") or "").strip()
            if created_at:
                pub_dt = _parse_iso_utc(created_at.replace("Z", "+00:00"))

            articles.append(
                NewsArticle(
                    title=title,
                    url=link,
                    source="Hacker News AI",
                    category=category,
                    summary=summary,
                    published_at=pub_dt,
                    community_points=points,
                )
            )

        if articles:
            logger.info("[Hacker News AI] [%s] 筛选出 %d 条高赞外部硬核热帖（>= %d pts）", category.upper(), len(articles), self.min_points)
        return articles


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
        # Cap per-feed entries to newest MAX_ENTRIES_PER_FEED (prevents O(N^2) slowdown on 1000+ archive feeds like OpenAI)
        for entry in parsed.entries[:MAX_ENTRIES_PER_FEED]:
            title = clean_html(str(entry.get("title", "")), max_length=220, head_tail=False)
            link = normalize_url(str(entry.get("link", "")))
            if not title or not link:
                continue

            # For GitHub Releases Atom feeds: skip non-release housekeeping tags (e.g. "CVE Database") and qualify bare version titles
            if name.startswith("GitHub Releases - "):
                if not re.search(r"\d+\.\d+", title):
                    continue
                product_label = name.removeprefix("GitHub Releases - ").strip()
                if product_label.lower() not in title.lower():
                    title = f"{product_label} {title}"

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
                    summary=clean_html(
                        chosen_text,
                        max_length=ARTICLE_MAX_CHARS,
                        head_tail=True,
                        head_length=ARTICLE_HEAD_CHARS,
                        tail_length=ARTICLE_TAIL_CHARS,
                    ),
                    published_at=_parse_entry_datetime(entry),
                )
            )

        logger.info("[%s] 抓取成功，获取 %d 条原始条目", name, len(results))
        return results


def fetch_single_article(
    target_url: str,
    *,
    sources_path: Path | None = None,
    category: Literal["sap", "ai"] = "sap",
    timeout_seconds: float = 15.0,
) -> NewsArticle:
    """Fetch a single article for regression testing (checks configured RSS feeds first, then direct HTTP)."""
    target_key = url_dedup_key(target_url)
    norm_target = normalize_url(target_url)

    # 1. Search configured RSS feeds first (cleanly avoids web WAF 403 on SAP Community pages)
    if sources_path and sources_path.exists():
        cfg = json.loads(sources_path.read_text(encoding="utf-8"))
        rss_provider = RSSNewsProvider(cfg, timeout_seconds=timeout_seconds)
        for cat in (category, "ai" if category == "sap" else "sap"):
            for art in rss_provider.fetch(cat):  # type: ignore[arg-type]
                if url_dedup_key(art.url) == target_key:
                    logger.info("在 RSS 源 [%s] 精准命中目标文章: %s (%d 字符)", art.source, art.title, len(art.summary))
                    return art

    # 2. Fallback to direct HTTP GET + noise-stripped head-tail clean_html
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    with httpx.Client(timeout=timeout_seconds, headers=headers, follow_redirects=True) as client:
        resp = client.get(norm_target)
        resp.raise_for_status()
        html_text = resp.text

    title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
    title = clean_html(title_match.group(1), max_length=220, head_tail=False) if title_match else norm_target
    body = clean_html(
        html_text,
        max_length=ARTICLE_MAX_CHARS,
        head_tail=True,
        head_length=ARTICLE_HEAD_CHARS,
        tail_length=ARTICLE_TAIL_CHARS,
    )
    host = urlparse(norm_target).netloc or "Direct Fetch"
    return NewsArticle(
        title=title,
        url=norm_target,
        source=host,
        category=category,
        summary=body,
        published_at=datetime.now(timezone.utc),
    )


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
    """Coordinates multiple providers, signal scoring, 3-layer deduplication, and short-article enrichment."""

    def __init__(
        self,
        sources_path: Path,
        seen_urls_path: Path,
        providers: list[NewsSourceProvider] | None = None,
    ) -> None:
        self.sources_config = json.loads(sources_path.read_text(encoding="utf-8"))
        self.scoring_cfg: dict[str, Any] = self.sources_config.get("signal_scoring", {})
        self.enrichment_cfg: dict[str, Any] = self.sources_config.get("fulltext_enrichment", {})
        self.seen_store = SeenURLStore(seen_urls_path)
        self.providers: list[NewsSourceProvider] = providers or [
            RSSNewsProvider(self.sources_config),
            HackerNewsProvider(self.sources_config),
            BraveSearchNewsProvider(self.sources_config),
        ]

    def get_recent_published(self, *, days: int = 14) -> list[dict[str, str]]:
        """Return recently published items (for Layer 3 Gemini semantic blacklist)."""
        return self.seen_store.get_recent_published(days=days)

    def fetch_candidates(
        self,
        *,
        no_dedup: bool = False,
        window_hours: int = 48,
        min_sap: int = 5,
        min_ai: int = 8,
        max_per_category: int = 18,
    ) -> dict[Literal["sap", "ai"], list[NewsArticle]]:
        """Fetch, strictly deduplicate (URL + 30d title + same-day clustering), score, and enrich candidates."""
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

        # Cross-category same-day dedup (preserve corroborating sources when merging across SAP/AI)
        cross_filtered_ai: list[NewsArticle] = []
        cross_dropped = 0
        for ai_art in ai_articles:
            matched_sap: NewsArticle | None = None
            for sap_art in sap_articles:
                if url_dedup_key(ai_art.url) == url_dedup_key(sap_art.url):
                    matched_sap = sap_art
                    break
                sim, _, _ = titles_are_similar(ai_art.title, sap_art.title)
                if sim:
                    matched_sap = sap_art
                    break
            if matched_sap is not None:
                cross_dropped += 1
                for src in [ai_art.source, *ai_art.corroborated_by]:
                    if src and src != matched_sap.source and src not in matched_sap.corroborated_by:
                        matched_sap.corroborated_by.append(src)
                matched_sap.community_points = max(matched_sap.community_points, ai_art.community_points)
                compute_signal_score(matched_sap, self.scoring_cfg)
            else:
                cross_filtered_ai.append(ai_art)

        if cross_dropped:
            logger.info("[防重统计] 跨分区同日去重合并了 %d 条重复候选（已保留交叉印证来源）", cross_dropped)

        # Zero-cost full-text enrichment for shortlisted short-summary items (TechCrunch/OpenAI/HN etc.)
        enrich_short_articles(sap_articles + cross_filtered_ai, self.enrichment_cfg)
        epoch_min = datetime.min.replace(tzinfo=timezone.utc)
        for art in sap_articles + cross_filtered_ai:
            compute_signal_score(art, self.scoring_cfg)
        sap_articles.sort(
            key=lambda a: (1 if is_sap_ai_related(a) else 0, a.signal_score, a.published_at or epoch_min),
            reverse=True,
        )
        cross_filtered_ai.sort(
            key=lambda a: (a.signal_score, a.published_at or epoch_min),
            reverse=True,
        )

        return {"sap": sap_articles, "ai": cross_filtered_ai}

    def mark_processed(self, articles: list[NewsArticle]) -> None:
        """Legacy helper: record raw candidate URLs into seen_urls."""
        self.seen_store.mark_seen([a.url for a in articles])

    def mark_published_briefing(
        self,
        published_items: list[Any],
        *,
        candidates: list[NewsArticle],
        target_date: datetime,
    ) -> int:
        """Persist ONLY the final published items (URL + date + Chinese title + raw RSS title + source)."""
        cand_by_key = {url_dedup_key(c.url): c for c in candidates if c.url}
        date_str = target_date.strftime("%Y-%m-%d")
        now_iso = datetime.now(timezone.utc).isoformat()

        records: list[dict[str, str]] = []
        for item in published_items:
            raw_url = getattr(item, "url", "") or ""
            key = url_dedup_key(raw_url)
            matched_cand = cand_by_key.get(key)
            records.append(
                {
                    "date": date_str,
                    "published_at": now_iso,
                    "url": normalize_url(raw_url),
                    "title": (getattr(item, "title", "") or "").strip(),
                    "raw_title": matched_cand.title if matched_cand else "",
                    "source": (getattr(item, "source", "") or "").strip(),
                }
            )

        saved = self.seen_store.mark_published(records)
        logger.info(
            "[防重落盘] 已将今日最终发布的 %d 条新闻写入持久化历史库: %s（90天滚动保留）",
            saved,
            self.seen_store.file_path,
        )
        return saved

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

        # Step 1: Same-day URL + event-level clustering (keep richest / most authoritative article + corroboration)
        clustered, same_day_merged = deduplicate_same_day_articles(raw)

        # Step 2: Cross-day strict deduplication (URL history + 30-day published title/entity similarity)
        url_blocked = 0
        title_blocked = 0
        if no_dedup:
            unseen = clustered
        else:
            unseen = []
            for article in clustered:
                if self.seen_store.contains(article.url):
                    url_blocked += 1
                    continue
                matched_rec, reason = self.seen_store.find_similar_published(
                    article.title,
                    days=HISTORY_TITLE_WINDOW_DAYS,
                )
                if matched_rec is not None:
                    title_blocked += 1
                    logger.debug(
                        "[%s 防重拦截-标题相似] '%s' 命中历史 '%s' (%s) -> %s",
                        category.upper(),
                        article.title,
                        matched_rec.get("title") or matched_rec.get("raw_title"),
                        matched_rec.get("date"),
                        reason,
                    )
                    continue
                unseen.append(article)

        logger.info(
            "[%s 防重统计] 原始 %d 条 | 同日聚拢合并 %d 条 | URL历史拦截 %d 条 | 30天标题相似拦截 %d 条 | 剩余全新候选 %d 条",
            category.upper(),
            len(raw),
            same_day_merged,
            url_blocked,
            title_blocked,
            len(unseen),
        )

        # Step 3: Score remaining unseen candidates with zero-cost signal scoring
        for art in unseen:
            compute_signal_score(art, self.scoring_cfg)

        epoch_min = datetime.min.replace(tzinfo=timezone.utc)

        def _sort_recent(items: list[NewsArticle]) -> list[NewsArticle]:
            return sorted(
                items,
                key=lambda a: (
                    1 if (category == "sap" and is_sap_ai_related(a)) else 0,
                    a.signal_score,
                    a.published_at or epoch_min,
                ),
                reverse=True,
            )

        def _sort_fallback(items: list[NewsArticle]) -> list[NewsArticle]:
            return sorted(
                items,
                key=lambda a: (
                    1 if (category == "sap" and is_sap_ai_related(a)) else 0,
                    a.published_at or epoch_min,
                    a.signal_score,
                ),
                reverse=True,
            )

        # Never bypass deduplication when relaxing time windows!
        if not unseen:
            logger.warning(
                "[%s] 去重后当日暂无全新未读条目（严格遵守防重红线，绝不回退已发布旧闻；将由另一分区补位或宁缺毋滥）。",
                category.upper(),
            )
            return []

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=window_hours)
        recent = _sort_recent([a for a in unseen if a.published_at is not None and a.published_at >= cutoff])
        unseen_sorted = _sort_fallback(unseen)

        if category == "sap":
            recent_ai = [a for a in recent if is_sap_ai_related(a)]
            unseen_ai = [a for a in unseen_sorted if is_sap_ai_related(a)]
            if len(recent_ai) >= 3:
                selected = recent_ai[:max_items]
                logger.info(
                    "[SAP] 最近 %dh 内按信噪比排序命中 %d 条全新 SAP×AI 高相关候选",
                    window_hours,
                    len(selected),
                )
                return selected
            if unseen_ai:
                logger.info(
                    "[SAP] 最近 %dh 内全新 SAP×AI 仅 %d 条，已在不绕过去重的前提下放宽时间窗汇集 %d 条未读 SAP×AI 候选",
                    window_hours,
                    len(recent_ai),
                    min(len(unseen_ai), max_items),
                )
                return unseen_ai[:max_items]

        if len(recent) >= min_required:
            selected = recent[:max_items]
            logger.info(
                "[%s] 最近 %dh 内按信噪比排序筛选出 %d 条全新候选资讯（Top分: %d）",
                category.upper(),
                window_hours,
                len(selected),
                selected[0].signal_score if selected else 0,
            )
            return selected

        # Relax time window ONLY within unseen candidates — strictly never pull back already-seen articles
        logger.info(
            "[%s] 最近 %dh 仅命中 %d 条全新候选（低于阈值 %d），放宽时间窗使用未读历史候选补足（共 %d 条，严禁绕过去重）",
            category.upper(),
            window_hours,
            len(recent),
            min_required,
            min(len(unseen_sorted), max_items),
        )
        return unseen_sorted[:max_items]
