#!/usr/bin/env python3
"""Reliable hourly Newsibly collector for 大鱼新闻雷达 (optimized)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import math
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup

try:
    from zoneinfo import ZoneInfo
    NZ_TZ = ZoneInfo("Pacific/Auckland")
except Exception:  # tzdata missing (e.g. minimal Windows) -> fall back to UTC
    NZ_TZ = timezone.utc

FEED_URL = "https://newsibly.nz/?mode=latest"
HOST = "newsibly.nz"
TRACKING = {"fbclid", "gclid", "mc_cid", "mc_eid"}
PARSER = "lxml" if importlib.util.find_spec("lxml") else "html.parser"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; NewsiblyRadar/1.0)",
    "Accept": "text/html,application/xhtml+xml",
}
IGNORED_TITLES = {"latest", "top stories", "my region", "search", "apply filter",
                  "clear filters", "raw feed", "home", "about", "login"}
ARTICLE_PATHS = ("/article", "/news", "/story", "/stories")
PUBLISHED_META_KEYS = {
    "article:published_time", "og:published_time", "parsely-pub-date",
    "datepublished", "datecreated", "dc.date.issued", "pubdate",
    "publishdate", "publish_date", "publication_date", "dcterms.created",
    "sailthru.date", "article:published", "date"
}
PUBLISHED_JSON_KEYS = {
    "datepublished", "datecreated", "publishedat", "publishdate",
    "publicationdate", "datepublishedoriginal"
}

# Headline matching
TITLE_MATCH_THRESHOLD = 0.90
SHORT_TITLE_LEN = 24            # normalized length below which we are stricter
SHORT_TITLE_THRESHOLD = 0.96
LEN_LO = TITLE_MATCH_THRESHOLD / (2 - TITLE_MATCH_THRESHOLD)
LEN_HI = (2 - TITLE_MATCH_THRESHOLD) / TITLE_MATCH_THRESHOLD
MAX_VARIANTS = 20
MAX_URL_VARIANTS = 5

_WS = re.compile(r"\s+")
_NUM = re.compile(r"\d+")


# --------------------------------------------------------------------------
# Time / text helpers
# --------------------------------------------------------------------------
def now_utc():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat()


def parse_time(value, naive_tz=timezone.utc):
    """Parse ISO time. Naive values are interpreted in `naive_tz`."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=naive_tz)
    return dt.astimezone(timezone.utc)


def clean(value):
    return _WS.sub(" ", value or "").strip()


def normalize_title(title):
    return "".join(ch for ch in clean(title).casefold() if ch.isalnum())


def numbers(title):
    """Digit runs in a headline; differing numbers mean different stories."""
    return tuple(_NUM.findall(title))


def normalize_url(url):
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, p.params,
                       urlencode(sorted(query)), ""))


# --------------------------------------------------------------------------
# Publication date extraction
# --------------------------------------------------------------------------
def _parse_date_candidate(raw):
    """Parse common ISO, RFC and publisher display-date formats."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        if value > 10_000_000_000:
            value /= 1000
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = clean(str(raw))
    if not text:
        return None
    dt = parse_time(text, NZ_TZ)
    if dt is not None:
        return dt
    try:
        parsed = parsedate_to_datetime(text)
        if parsed and parsed.tzinfo:
            return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    for fmt in (
        "%d %B %Y %I:%M%p", "%d %B %Y %I:%M %p",
        "%B %d, %Y %I:%M%p", "%B %d, %Y %I:%M %p",
        "%d %b %Y %I:%M%p", "%d %b %Y %I:%M %p",
        "%Y-%m-%d %H:%M", "%d %B %Y", "%B %d, %Y",
        "%d %b %Y", "%b %d, %Y",
    ):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=NZ_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def parse_published_date(html, url=""):
    """Extract original publication time from common publisher markup."""
    soup = BeautifulSoup(html, PARSER)
    candidates = []

    # Explicit publication metadata; never use modified/updated metadata.
    for node in soup.find_all("meta"):
        content = node.get("content") or node.get("value")
        if not content:
            continue
        keys = {str(node.get(attr, "")).strip().lower()
                for attr in ("property", "name", "itemprop", "http-equiv")}
        if keys & PUBLISHED_META_KEYS:
            candidates.append(content)

    # JSON-LD and embedded application state.
    def walk_jsonld(value):
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = str(key).replace("_", "").replace("-", "").lower()
                if normalized in PUBLISHED_JSON_KEYS:
                    candidates.append(child)
                walk_jsonld(child)
        elif isinstance(value, list):
            for child in value:
                walk_jsonld(child)

    for script in soup.find_all("script"):
        script_text = script.string or script.get_text()
        if not script_text:
            continue
        if script.get("type", "").lower() == "application/ld+json":
            try:
                walk_jsonld(json.loads(script_text))
            except (TypeError, ValueError):
                pass
        for match in re.finditer(
            r"""["'](?:datePublished|dateCreated|publishedAt|publishDate|publicationDate)["']\s*:\s*["']([^"']{8,40})["']""",
            script_text, re.IGNORECASE
        ):
            candidates.append(match.group(1))

    # Microdata can be on meta, time, span or div.
    for node in soup.find_all(attrs={"itemprop": re.compile(r"datePublished|dateCreated", re.I)}):
        value = node.get("content") or node.get("datetime") or node.get("data-datetime")
        if value:
            candidates.append(value)
        elif node.get_text(" ", strip=True):
            candidates.append(node.get_text(" ", strip=True))

    # Generic publication time; skip explicit modified/updated elements.
    for node in soup.find_all("time", attrs={"datetime": True}):
        marker = " ".join([
            str(node.get("class", "")), str(node.get("id", "")),
            str(node.parent.get("class", "") if node.parent else ""),
            str(node.parent.get("id", "") if node.parent else ""),
            str(node.get("itemprop", "")),
        ]).lower()
        if any(word in marker for word in ("modified", "updated", "comment", "review")):
            continue
        candidates.append(node["datetime"])

    # Publisher data attributes, including common CMS variants.
    for attr in ("data-published", "data-published-at", "data-pubdate", "data-date-published"):
        for node in soup.find_all(attrs={attr: True}):
            candidates.append(node.get(attr))

    # Human-readable publication labels (do not use arbitrary dates elsewhere in the article).
    labelled_date = re.search(
        r"(?is)(?:published|posted|first published)\s*[:：|–-]?\s*"
        r"((?:\d{1,2}\s+)?[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}"
        r"(?:\s+(?:at\s+)?\d{1,2}:\d{2}\s*(?:am|pm)?)?)",
        soup.get_text(" ", strip=True)
    )
    if labelled_date:
        candidates.append(labelled_date.group(1))

    future_limit = now_utc() + timedelta(days=1)
    for raw in candidates:
        dt = _parse_date_candidate(raw)
        if dt is None or dt > future_limit:
            continue
        return stamp(dt)
    return None

def is_youtube_url(url):
    """YouTube URLs are intentionally excluded from publication-date fetching."""
    host = (urlparse(url).hostname or "").lower()
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def _as_dict(value):
    """Normalize API fields that may be either an object or a one-item list."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return next((entry for entry in value if isinstance(entry, dict)), {})
    return {}


def parse_thepress_api_date(payload, url):
    """Extract The Press' original publication date from its story API payload."""
    host = (urlparse(url).hostname or "").lower()
    if host != "thepress.co.nz" and host != "www.thepress.co.nz":
        return None
    payload = _as_dict(payload)
    published = payload.get("publishedDate")
    dt = _parse_date_candidate(published)
    if dt is None:
        return None
    if dt > now_utc() + timedelta(days=1):
        return None
    return stamp(dt)


def thepress_api_url(url):
    """Build The Press story JSON endpoint from a canonical article URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in {"thepress.co.nz", "www.thepress.co.nz"}:
        return None
    match = re.search(r"/(\d{6,})(?:/|$)", parsed.path)
    if not match:
        return None
    return f"https://www.thepress.co.nz/api/v1.0/the-press/story/{match.group(1)}"


THEPRESS_STORY_CACHE = {}


def _thepress_body_text(value):
    """Convert The Press' contentBody.body HTML into clean, paragraph-separated text."""
    if isinstance(value, list):
        value = "\n".join(str(part) for part in value)
    if not isinstance(value, str) or not value.strip():
        return ""
    soup = BeautifulSoup(value, PARSER)
    for node in soup.find_all(["script", "style", "noscript"]):
        node.decompose()
    paragraphs = []
    for node in soup.find_all(["p", "h2", "h3", "li", "blockquote"]):
        text = re.sub(r"\s+([,.;:!?])", r"\1", clean(node.get_text(" ", strip=True)))
        if text and (not paragraphs or text != paragraphs[-1]):
            paragraphs.append(text)
    if not paragraphs:
        text = clean(soup.get_text(" ", strip=True))
        return text
    return "\n\n".join(paragraphs)


def fetch_thepress_story(url, timeout=12):
    """Fetch title, original publication time and full readable body from The Press story API."""
    api_url = thepress_api_url(url)
    if not api_url:
        return None
    if url in THEPRESS_STORY_CACHE:
        return THEPRESS_STORY_CACHE[url]
    headers = dict(HEADERS)
    headers["Accept"] = "application/json"
    with urlopen(Request(api_url, headers=headers), timeout=timeout) as response:
        if "json" not in response.headers.get("Content-Type", "").lower():
            return None
        payload = json.loads(response.read(5_000_000).decode("utf-8", errors="replace"))
    payload = _as_dict(payload)
    content = _as_dict(payload.get("content"))
    teaser = _as_dict(payload.get("teaser"))
    content_body_value = content.get("contentBody") or {}
    content_body = _as_dict(content_body_value)
    metadata = _as_dict(payload.get("metadata"))
    author = _as_dict(payload.get("author"))
    raw_body = content_body.get("body", "")
    if not raw_body and isinstance(content_body_value, list):
        raw_body = "\\n".join(
            str(_as_dict(part).get("body") or "")
            for part in content_body_value
        )
    body = _thepress_body_text(raw_body)
    published = parse_thepress_api_date(payload, url)
    result = {
        "article_title": clean(content.get("title") or teaser.get("title") or ""),
        "published_at_utc": published,
        "article_body": body,
        "article_author": clean(author.get("name") or author.get("displayName") or ""),
        "article_section": clean(metadata.get("section") or ""),
        "article_topics": metadata.get("topic") or [],
        "article_content_status": "complete" if body else "body_missing",
        "article_content_fetched_at_utc": stamp(now_utc()),
    }
    THEPRESS_STORY_CACHE[url] = result
    return result


def fetch_published_at(url, timeout=12):
    """Return (published_iso_or_None, fetch_ok)."""
    try:
        api_url = thepress_api_url(url)
        if api_url:
            story = fetch_thepress_story(url, timeout=timeout)
            return (story or {}).get("published_at_utc"), story is not None

        with urlopen(Request(url, headers=HEADERS), timeout=timeout) as response:
            if "html" not in response.headers.get("Content-Type", "").lower():
                return None, True
            raw = response.read(2_000_000)
            charset = response.headers.get_content_charset() or "utf-8"
        try:
            html = raw.decode(charset, errors="replace")
        except LookupError:
            html = raw.decode("utf-8", errors="replace")
        return parse_published_date(html, url), True
    except Exception as exc:
        logging.debug("Publication date unavailable for %s: %s", url, exc)
        return None, False


def resolve_thepress_articles(items, registry, now, workers):
    """Enrich feed items and recent archived The Press records with title, time and body."""
    targets_by_url = {
        item["url"]: item for item in items
        if thepress_api_url(item.get("url", ""))
    }
    # Backfill recent Press records too, including stories no longer visible in the feed.
    cutoff = now - timedelta(hours=48)
    for record in registry.records:
        url = record.get("url", "")
        if not thepress_api_url(url) or record.get("article_body"):
            continue
        published = parse_time(record.get("published_at_utc"))
        observed = (parse_time(record.get("last_seen_at_utc"))
                    or parse_time(record.get("first_seen_at_utc")))
        recent = (published is not None and published >= now - timedelta(hours=24)) or (
            observed is not None and observed >= cutoff
        )
        if recent:
            targets_by_url.setdefault(url, record)
    targets = list(targets_by_url.values())
    if not targets:
        return {"thepress_articles_attempted": 0, "thepress_articles_with_body": 0,
                "thepress_articles_failed": 0}
    succeeded = failed = with_body = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_thepress_story, item["url"]): item for item in targets}
        for future in as_completed(futures):
            item = futures[future]
            try:
                story = future.result()
            except Exception as exc:
                logging.warning("The Press API fetch failed for %s: %s: %s",
                                item.get("url"), type(exc).__name__, exc)
                story = None
            if story is None:
                failed += 1
                continue
            succeeded += 1
            for key, value in story.items():
                if value not in (None, "", []):
                    item[key] = value
            if story.get("article_body"):
                with_body += 1
    return {"thepress_articles_attempted": len(targets),
            "thepress_articles_with_body": with_body,
            "thepress_articles_failed": failed}


def resolve_dates(urls, workers):
    """Return dates, request failures, and successful-fetch/no-date counts by host."""
    results, failed, no_date_by_source = {}, 0, defaultdict(int)
    if not urls:
        return results, failed, {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_published_at, u): u for u in urls}
        for future in as_completed(futures):
            url = futures[future]
            try:
                published, ok = future.result()
            except Exception:
                published, ok = None, False
            results[url] = published
            if not ok:
                failed += 1
            elif not published:
                host = urlparse(url).netloc.lower()
                if host.startswith("www."):
                    host = host[4:]
                no_date_by_source[host or "unknown"] += 1
    return results, failed, dict(sorted(no_date_by_source.items(),
                                        key=lambda item: item[1], reverse=True))


# --------------------------------------------------------------------------
# Scraping
# --------------------------------------------------------------------------
def card_text(node):
    for _ in range(5):
        node = node.parent
        if node is None:
            return None
        text = clean(node.get_text(" ", strip=True))
        if 40 <= len(text) <= 1600:
            return text
    return None


def extract(html, base, limit, skip=()):
    """Extract article links not already in `skip` (normalized URLs)."""
    soup = BeautifulSoup(html, PARSER)
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        if len(out) >= limit:
            break
        title = clean(a.get_text(" ", strip=True))
        if len(title) < 18 or title.lower() in IGNORED_TITLES:
            continue
        href = urljoin(base, a["href"])
        p = urlparse(href)
        if p.scheme not in ("http", "https") or not p.netloc:
            continue
        url = normalize_url(href)
        if url in seen or url in skip:
            continue
        same_host = p.netloc == HOST or p.netloc.endswith("." + HOST)
        if same_host and not any(x in p.path.lower() for x in ARTICLE_PATHS):
            continue
        out.append({"title": title, "url": url,
                    "source": "" if same_host else p.netloc,
                    "card_text": card_text(a) or title})
        seen.add(url)
    return out


def _scrape_once(url, limit, rounds, stagnant_required, block_assets):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1800})
            endpoints = set()

            def on_response(r):
                if "json" in r.headers.get("content-type", "").lower():
                    endpoints.add(r.url)

            def route_handler(route):
                if route.request.resource_type in ("image", "media", "font"):
                    route.abort()
                else:
                    route.continue_()

            page.on("response", on_response)
            if block_assets:
                page.route("**/*", route_handler)

            response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if response and response.status >= 400:
                raise RuntimeError("Newsibly HTTP " + str(response.status))
            try:  # Use locator waiting; string-based wait_for_function is blocked by site CSP.
                page.locator("a[href]").nth(19).wait_for(state="attached", timeout=15000)
            except PlaywrightTimeout:
                pass
            page.wait_for_timeout(1000)

            found, stagnant, previous = {}, 0, 0
            reason = "max_scroll_rounds_reached"
            for _ in range(rounds):
                # Only extract links we have not seen yet (no re-parsing of known cards).
                for item in extract(page.content(), url, limit - len(found), skip=found.keys()):
                    found[item["url"]] = {"rank": len(found) + 1, **item}
                count = len(found)
                if count >= limit:
                    reason = "item_limit_reached"
                    break
                stagnant = stagnant + 1 if count <= previous else 0
                previous = max(previous, count)
                if stagnant >= stagnant_required:
                    reason = "feed_stable_after_stagnant_rounds"
                    break
                anchors = page.locator("a[href]").count()
                # Keyboard scrolling avoids evaluating JavaScript strings under strict CSP.
                page.keyboard.press("End")
                try:  # Wait for an additional link using a locator, not page JS evaluation.
                    page.locator("a[href]").nth(anchors).wait_for(
                        state="attached", timeout=2000
                    )
                except PlaywrightTimeout:
                    pass
                page.wait_for_timeout(300)
            if not found:
                raise RuntimeError("Page loaded but no article links were extracted")
            return list(found.values()), sorted(endpoints), reason
        finally:
            browser.close()


def scrape(url, limit, rounds, stagnant_required, retries, block_assets=True):
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            return _scrape_once(url, limit, rounds, stagnant_required, block_assets)
        except Exception as exc:
            last_error = exc
            if attempt == retries:
                logging.exception("Scrape attempt %s/%s failed", attempt, retries)
            else:
                logging.warning("Scrape attempt %s/%s failed: %s", attempt, retries, exc)
                time.sleep(min(20, attempt * 3))
    raise RuntimeError("Scrape failed after retries: " + str(last_error))


# --------------------------------------------------------------------------
# JSON IO
# --------------------------------------------------------------------------
def load_json(path, default):
    """Load state without silently replacing damaged history with empty data.

    Missing files may use defaults (first run); unreadable or malformed
    existing files must fail the run so the previous state is preserved.
    """
    try:
        with Path(path).open(encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot safely read state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Invalid state file {path}: expected a JSON object")
    return data


def save_json(path, data, compact=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        if compact:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)


# --------------------------------------------------------------------------
# Headline registry (deduplication)
# --------------------------------------------------------------------------
SKIP_ON_MERGE = {"title", "title_variants", "url", "url_variants", "first_seen_at_utc",
                 "discovered_at_utc", "last_seen_at_utc", "published_at_utc", "time_status"}


class Registry:
    """Headline-identity store.

    Lookup order: exact normalized headline (O(1)) -> fuzzy match restricted to
    (a) recently seen records and (b) headlines whose length could possibly reach
    the similarity threshold, with cheap upper-bound filters before the full ratio.
    """

    def __init__(self, fuzzy_cutoff):
        self.records = []
        self.exact = {}
        self.buckets = defaultdict(list)  # normalized length -> [(norm, nums, record)]
        self.fuzzy_cutoff = fuzzy_cutoff
        self._sm = SequenceMatcher(None)

    @staticmethod
    def variants(record):
        values = record.get("title_variants", [])
        if not isinstance(values, list):
            values = []
        result = []
        for value in [record.get("title", "")] + values:
            value = str(value)
            if value and value not in result:
                result.append(value)
        return result

    def _recent(self, record):
        seen = parse_time(record.get("last_seen_at_utc")) or parse_time(record.get("first_seen_at_utc"))
        return seen is not None and seen >= self.fuzzy_cutoff

    def _register(self, record, title, fuzzy):
        norm = normalize_title(title)
        if not norm:
            return
        self.exact.setdefault(norm, record)
        if fuzzy:
            self.buckets[len(norm)].append((norm, numbers(title), record))

    def find(self, title):
        norm = normalize_title(title)
        if not norm:
            return None
        hit = self.exact.get(norm)
        if hit is not None:
            return hit
        n, nums, sm = len(norm), numbers(title), self._sm
        sm.set_seq2(norm)  # cached across all comparisons below
        best, best_score = None, 0.0
        for m in range(math.ceil(n * LEN_LO), math.floor(n * LEN_HI) + 1):
            for cand, cand_nums, record in self.buckets.get(m, ()):
                if cand_nums != nums:
                    continue
                sm.set_seq1(cand)
                if (sm.real_quick_ratio() < TITLE_MATCH_THRESHOLD
                        or sm.quick_ratio() < TITLE_MATCH_THRESHOLD):
                    continue
                score = sm.ratio()
                need = SHORT_TITLE_THRESHOLD if min(n, m) < SHORT_TITLE_LEN else TITLE_MATCH_THRESHOLD
                if score >= need and score > best_score:
                    best, best_score = record, score
        return best

    def add(self, item, observed=None, trusted=False):
        """Merge an item. trusted=True skips fuzzy lookup (already-deduplicated history)."""
        title = clean(item.get("title", ""))
        norm = normalize_title(title)
        if not norm:
            return None, False
        record = self.exact.get(norm) if trusted else self.find(title)
        is_new = record is None
        incoming = self.variants({"title": title, "title_variants": item.get("title_variants")})

        if is_new:
            record = dict(item)
            record["title"] = title
            record["title_variants"] = []
            record["first_seen_at_utc"] = None
            record["last_seen_at_utc"] = None
            self.records.append(record)
        else:
            url = item.get("url")
            if url and url != record.get("url"):
                urls = record.get("url_variants")
                urls = urls if isinstance(urls, list) else []
                if url not in urls and len(urls) < MAX_URL_VARIANTS:
                    urls.append(url)
                record["url_variants"] = urls
            # Keep first-seen URL/title as identity; refresh other metadata.
            for key, value in item.items():
                if key not in SKIP_ON_MERGE and value not in (None, ""):
                    record[key] = value

        known = [] if is_new else self.variants(record)
        added = []
        for value in incoming:
            if value not in known and len(known) < MAX_VARIANTS:
                known.append(value)
                added.append(value)
        record["title_variants"] = known

        firsts = [t for t in (parse_time(item.get("first_seen_at_utc")),
                              parse_time(item.get("discovered_at_utc")),
                              parse_time(record.get("first_seen_at_utc"))) if t is not None]
        first = min(firsts) if firsts else (observed if is_new else None)
        record["first_seen_at_utc"] = stamp(first) if first else None
        record["discovered_at_utc"] = stamp(first) if first else None

        lasts = [t for t in (parse_time(item.get("last_seen_at_utc")),
                             parse_time(record.get("last_seen_at_utc")),
                             observed) if t is not None]
        if lasts:
            record["last_seen_at_utc"] = stamp(max(lasts))

        published = parse_time(item.get("published_at_utc")) or parse_time(record.get("published_at_utc"))
        record["published_at_utc"] = stamp(published) if published else None
        record["time_status"] = "published_time" if published else "unknown_publication_time"

        fuzzy = self._recent(record)
        for value in added:
            self._register(record, value, fuzzy)
        return record, is_new


def load_registry(args, now):
    archive_doc = load_json(args.archive, {})
    index_doc = load_json(args.index, {})
    latest_doc = load_json(args.latest, {})
    registry = Registry(now - timedelta(days=args.fuzzy_days))
    # The index is already deduplicated -> trusted, no fuzzy scan on load.
    for item in index_doc.get("items", []):
        registry.add(item, trusted=True)
    for item in archive_doc.get("items", []) + archive_doc.get("uncertain_items", []):
        registry.add(item)
    snapshot_time = parse_time(latest_doc.get("retrieved_at_utc"))
    for item in latest_doc.get("items", []):
        registry.add(item, observed=snapshot_time)
    return registry


def resolve_publication_times(registry, items, now, args):
    """Fetch dates and The Press full text for new/recent feed stories."""
    thepress_stats = resolve_thepress_articles(items, registry, now, args.workers)
    need, cached, youtube_skipped = [], 0, set()
    for item in items:
        item_url = item.get("url", "")
        if is_youtube_url(item_url):
            youtube_skipped.add(item_url)
            continue
        record = registry.find(clean(item.get("title", "")))
        known = (parse_time(item.get("published_at_utc"))
                 or (parse_time(record.get("published_at_utc")) if record else None))
        if known is not None:  # already known -> no HTTP request
            item["published_at_utc"] = stamp(known)
            cached += 1
        else:
            need.append(item)

    need_urls = {i["url"] for i in need}
    cutoff = now - timedelta(hours=args.backfill_hours)
    candidates = []
    for record in registry.records:
        url = record.get("url")
        if is_youtube_url(url or ""):
            youtube_skipped.add(url)
            continue
        if not url or url in need_urls or parse_time(record.get("published_at_utc")) is not None:
            continue
        observed = (parse_time(record.get("last_seen_at_utc"))
                    or parse_time(record.get("first_seen_at_utc"))
                    or parse_time(record.get("discovered_at_utc")))
        if observed is not None and cutoff <= observed <= now:
            candidates.append((observed, record))
    candidates.sort(key=lambda x: x[0], reverse=True)
    candidates = [r for _, r in candidates[:args.backfill_limit]]

    urls = sorted(need_urls | {r["url"] for r in candidates})
    results, failed, no_date_by_source = resolve_dates(urls, args.workers)

    for item in need:
        item["published_at_utc"] = results.get(item["url"])
    resolved = 0
    for record in candidates:
        published = results.get(record["url"])
        if published:
            record["published_at_utc"] = published
            record["time_status"] = "published_time"
            resolved += 1

    if urls and failed / len(urls) > 0.5:
        logging.warning("%s/%s publication-date fetches failed", failed, len(urls))
    return {
        **thepress_stats,
        "date_fetch_skipped_known": cached,
        "date_fetch_skipped_youtube": len(youtube_skipped),
        "date_fetch_attempted": len(urls),
        "date_fetch_failed": failed,
        "date_parse_no_date": sum(no_date_by_source.values()),
        "date_parse_no_date_by_source": no_date_by_source,
        "date_fetch_success_with_date": sum(1 for value in results.values() if value),
        "backfill_checked_count": len(candidates),
        "backfill_resolved_count": resolved,
        "backfill_remaining_count": len(candidates) - resolved,
    }


def update_state(registry, items, now, args, endpoints, stop_reason, extra):
    cutoff = now - timedelta(hours=24)
    retention = now - timedelta(days=365)

    new_count = 0
    for item in items:
        _, is_new = registry.add(item, observed=now)
        new_count += bool(is_new)

    history = []
    for record in registry.records:
        first = parse_time(record.get("first_seen_at_utc"))
        last = parse_time(record.get("last_seen_at_utc"))
        if (first is not None and first >= retention) or (
            first is None and last is not None and last >= retention
        ):
            history.append(record)
    history.sort(key=lambda x: x.get("first_seen_at_utc") or x.get("last_seen_at_utc") or "",
                 reverse=True)

    archive, uncertain = [], []
    uncertain_cutoff = now - timedelta(hours=48)
    for record in history:
        published = parse_time(record.get("published_at_utc"))
        if published is not None:
            if cutoff <= published <= now:
                archive.append(record)
        else:
            last = parse_time(record.get("last_seen_at_utc"))
            if last is not None and uncertain_cutoff <= last <= now:
                uncertain.append(record)
    archive.sort(key=lambda x: x["published_at_utc"], reverse=True)
    uncertain.sort(key=lambda x: x.get("last_seen_at_utc", ""), reverse=True)

    latest = {"source": "Newsibly", "feed_url": args.url, "mode": "latest50",
              "retrieved_at_utc": stamp(now), "count": min(50, len(items)),
              "items": items[:50], "items_extracted_for_archive": len(items),
              "json_endpoints_observed": endpoints}
    index = {"source": "Newsibly", "retention": "365_days",
             "deduplication": "normalized_headline_similarity",
             "title_similarity_threshold": TITLE_MATCH_THRESHOLD,
             "short_title_threshold": SHORT_TITLE_THRESHOLD,
             "updated_at_utc": stamp(now), "count": len(history), "items": history}
    archived = {"source": "Newsibly", "window": "rolling_24_hours_published_at",
                "deduplication": "normalized_headline_similarity",
                "updated_at_utc": stamp(now), "count": len(archive),
                "uncertain_count": len(uncertain), "items": archive,
                "uncertain_items": uncertain}
    health = {"source": "Newsibly", "status": "success",
              "last_attempt_at_utc": stamp(now), "last_success_at_utc": stamp(now),
              "latest_count": latest["count"], "items_extracted": len(items),
              "newly_discovered_this_run": new_count, "archive24h_count": len(archive),
              "archive24h_uncertain_count": len(uncertain),
              "history_index_count": len(history), "pagination_stop_reason": stop_reason,
              "pagination_complete": stop_reason == "feed_stable_after_stagnant_rounds"}
    health.update(extra)

    save_json(args.latest, latest)
    save_json(args.index, index, compact=True)  # largest file: skip indentation
    save_json(args.archive, archived)
    save_json(args.health, health)
    return health


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=FEED_URL)
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--max-scroll-rounds", type=int, default=120)
    ap.add_argument("--stagnant-rounds", type=int, default=6)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--workers", type=int, default=8, help="concurrent article fetches")
    ap.add_argument("--fuzzy-days", type=int, default=14,
                    help="fuzzy headline matching only against records seen in the last N days")
    ap.add_argument("--backfill-hours", type=int, default=48)
    ap.add_argument("--backfill-limit", type=int, default=200)
    ap.add_argument("--load-images", action="store_true", help="do not block image/font/media requests")
    ap.add_argument("--latest", default="newsibly_latest50.json")
    ap.add_argument("--archive", default="newsibly_archive24h.json")
    ap.add_argument("--index", default="newsibly_seen_index.json")
    ap.add_argument("--health", default="newsibly_health.json")
    args = ap.parse_args()
    started = now_utc()
    try:
        items, endpoints, reason = scrape(args.url, args.limit, args.max_scroll_rounds,
                                          args.stagnant_rounds, args.retries,
                                          block_assets=not args.load_images)
        run_time = now_utc()
        registry = load_registry(args, run_time)  # history loaded once
        date_stats = resolve_publication_times(registry, items, run_time, args)
        result = update_state(registry, items, run_time, args, endpoints, reason, date_stats)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        save_json(args.health, {"source": "Newsibly", "status": "failed",
                                "last_attempt_at_utc": stamp(started),
                                "error": str(exc),
                                "note": "Previous latest/archive/index files preserved."})
        logging.exception("Collection failed; existing news data preserved")
        sys.exit(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
