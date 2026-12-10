#!/usr/bin/env python3
"""Reliable hourly Newsibly collector for 大鱼新闻雷达."""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

FEED_URL = "https://newsibly.nz/?mode=latest"
HOST = "newsibly.nz"
TRACKING = {"fbclid", "gclid", "mc_cid", "mc_eid"}


def now_utc():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat()


def parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def clean(value):
    return re.sub(r"\s+", " ", value or "").strip()


def parse_published_date(html):
    """Extract an original publication timestamp from article metadata."""
    from bs4 import BeautifulSoup
    from email.utils import parsedate_to_datetime

    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for key in ("article:published_time", "og:published_time", "parsely-pub-date",
                "datePublished", "dateCreated", "DC.date.issued", "pubdate"):
        node = soup.find("meta", attrs={"property": key}) or soup.find("meta", attrs={"name": key})
        if node and node.get("content"):
            candidates.append(node["content"])

    def walk_jsonld(value):
        if isinstance(value, dict):
            for key in ("datePublished", "dateCreated"):
                if value.get(key):
                    candidates.append(value[key])
            for child in value.values():
                walk_jsonld(child)
        elif isinstance(value, list):
            for child in value:
                walk_jsonld(child)

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            walk_jsonld(json.loads(script.string or script.get_text()))
        except (TypeError, ValueError):
            continue

    for node in soup.find_all("time", attrs={"datetime": True}):
        if node.get("itemprop") in ("datePublished", "dateCreated"):
            candidates.append(node["datetime"])

    for raw in candidates:
        if isinstance(raw, (dict, list)):
            continue
        dt = parse_time(clean(str(raw)))
        if dt is None:
            try:
                dt = parsedate_to_datetime(str(raw))
                if dt.tzinfo is None:
                    continue
                dt = dt.astimezone(timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
        return stamp(dt)
    return None


def fetch_published_at(url, timeout=12):
    """Fetch an article page and read its original publication metadata."""
    from urllib.request import Request, urlopen

    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; NewsiblyRadar/1.0)",
        "Accept": "text/html,application/xhtml+xml",
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            if "html" not in response.headers.get("Content-Type", "").lower():
                return None
            html = response.read(2_000_000).decode("utf-8", errors="replace")
        return parse_published_date(html)
    except Exception as exc:
        logging.debug("Publication date unavailable for %s: %s", url, exc)
        return None


def enrich_published_dates(items, workers=12):
    """Resolve dates concurrently; keep inaccessible or undated stories unknown."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_published_at, item["url"]): item for item in items}
        for future in as_completed(futures):
            item = futures[future]
            try:
                item["published_at_utc"] = future.result()
            except Exception:
                item["published_at_utc"] = None
    return items


def backfill_recent_unknown(records, now, max_age_hours=48, workers=12):
    """Recheck only recently observed records whose original publication time is unknown."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    cutoff = now - timedelta(hours=max_age_hours)
    candidates, seen_urls = [], set()
    for record in records:
        if parse_time(record.get("published_at_utc")) is not None:
            continue
        url = record.get("url")
        if not url:
            continue
        key = normalize_url(url)
        if key in seen_urls:
            continue
        observed = (parse_time(record.get("last_seen_at_utc"))
                    or parse_time(record.get("first_seen_at_utc"))
                    or parse_time(record.get("discovered_at_utc")))
        if observed is None or observed < cutoff or observed > now:
            continue
        seen_urls.add(key)
        candidates.append(dict(record))

    resolved = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_published_at, item["url"]): item for item in candidates}
        for future in as_completed(futures):
            item = futures[future]
            try:
                published = future.result()
            except Exception:
                published = None
            item["published_at_utc"] = published
            item["time_status"] = "published_time" if published else "unknown_publication_time"
            if published:
                resolved += 1
    return candidates, {
        "backfill_checked_count": len(candidates),
        "backfill_resolved_count": resolved,
        "backfill_remaining_count": len(candidates) - resolved,
    }


def normalize_url(url):
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, p.params,
                       urlencode(sorted(query)), ""))


def extract(html, base, limit):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    ignored = {"latest", "top stories", "my region", "search", "apply filter",
               "clear filters", "raw feed", "home", "about", "login"}
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a.get("href", ""))
        title = clean(a.get_text(" ", strip=True))
        p = urlparse(href)
        if p.scheme not in ("http", "https") or not p.netloc or len(title) < 18:
            continue
        url = normalize_url(href)
        if url in seen or title.lower() in ignored:
            continue
        same_host = p.netloc == HOST or p.netloc.endswith("." + HOST)
        if same_host and not any(x in p.path.lower() for x in ("/article", "/news", "/story", "/stories")):
            continue
        node, card = a, None
        for _ in range(5):
            node = getattr(node, "parent", None)
            if node is None:
                break
            text = clean(node.get_text(" ", strip=True))
            if 40 <= len(text) <= 1600:
                card = text
                break
        out.append({"rank": len(out) + 1, "title": title, "url": url,
                    "source": "" if same_host else p.netloc,
                    "card_text": card or title})
        seen.add(url)
        if len(out) >= limit:
            break
    return out


def scrape(url, limit, rounds, stagnant_required, retries):
    from playwright.sync_api import sync_playwright
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1440, "height": 1800})
                    endpoints = set()
                    page.on("response", lambda r: endpoints.add(r.url)
                            if "json" in r.headers.get("content-type", "").lower() else None)
                    response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    if response and response.status >= 400:
                        raise RuntimeError("Newsibly HTTP " + str(response.status))
                    page.wait_for_timeout(7000)
                    found, stagnant, previous = {}, 0, 0
                    reason = "max_scroll_rounds_reached"
                    for _ in range(rounds):
                        for item in extract(page.content(), url, limit):
                            found.setdefault(item["url"], item)
                        count = len(found)
                        if count >= limit:
                            reason = "item_limit_reached"
                            break
                        stagnant = stagnant + 1 if count <= previous else 0
                        previous = max(previous, count)
                        if stagnant >= stagnant_required:
                            reason = "feed_stable_after_stagnant_rounds"
                            break
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(1400)
                    if not found:
                        raise RuntimeError("Page loaded but no article links were extracted")
                    return list(found.values()), sorted(endpoints), reason
                finally:
                    browser.close()
        except Exception as exc:
            last_error = exc
            logging.exception("Scrape attempt %s/%s failed", attempt, retries)
            if attempt < retries:
                time.sleep(min(20, attempt * 3))
    raise RuntimeError("Scrape failed after retries: " + str(last_error))


def load_json(path, default):
    try:
        with Path(path).open(encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError):
        logging.exception("Cannot read %s", path)
        return default


def save_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)


def normalize_title(title):
    """Normalize a headline for title-only identity matching."""
    value = clean(title).casefold()
    return "".join(ch for ch in value if ch.isalnum())


def title_similarity(left, right):
    """Return similarity between normalized headlines (0.0 to 1.0)."""
    from difflib import SequenceMatcher
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


TITLE_MATCH_THRESHOLD = 0.90


def update_state(items, now, args, endpoints, stop_reason):
    archive_doc = load_json(args.archive, {"items": [], "uncertain_items": []})
    archive_old = archive_doc.get("items", []) + archive_doc.get("uncertain_items", [])
    index_old = load_json(args.index, {"items": []}).get("items", [])
    latest_old = load_json(args.latest, {})
    cutoff = now - timedelta(hours=24)
    retention = now - timedelta(days=365)

    # Headline is the sole identity key. URLs and publisher timestamps do not
    # participate in deduplication or 24-hour eligibility.
    records = []

    def variants(record):
        values = record.get("title_variants", [])
        if not isinstance(values, list):
            values = []
        title = record.get("title", "")
        result = []
        for value in [title] + values:
            value = str(value)
            if value and value not in result:
                result.append(value)
        return result

    def find_match(title):
        best, best_score = None, 0.0
        for record in records:
            score = max((title_similarity(title, old) for old in variants(record)), default=0.0)
            if score > best_score:
                best, best_score = record, score
        return best if best_score >= TITLE_MATCH_THRESHOLD else None

    def add_or_merge(item, observed_fallback=None):
        title = clean(item.get("title", ""))
        if not title:
            return None, False
        match = find_match(title)
        is_new = match is None
        if is_new:
            record = dict(item)
            record["title"] = title
            record["title_variants"] = [title]
            record["first_seen_at_utc"] = None
            record["last_seen_at_utc"] = None
            records.append(record)
        else:
            record = match
            known = variants(record)
            if title not in known:
                known.append(title)
            record["title_variants"] = known
            # Preserve the first-seen URL/title as canonical identity, but
            # refresh useful current metadata without changing first-seen time.
            for key, value in item.items():
                if key not in ("title", "title_variants", "url", "first_seen_at_utc",
                               "discovered_at_utc", "last_seen_at_utc",
                               "published_at_utc", "time_status"):
                    if value not in (None, ""):
                        record[key] = value

        first_candidates = [
            parse_time(item.get("first_seen_at_utc")),
            parse_time(item.get("discovered_at_utc")),
            parse_time(record.get("first_seen_at_utc")),
        ]
        first_candidates = [x for x in first_candidates if x is not None]
        first = min(first_candidates) if first_candidates else None
        if is_new and first is None:
            first = observed_fallback
        if first is not None:
            record["first_seen_at_utc"] = stamp(first)
            record["discovered_at_utc"] = stamp(first)
        else:
            record["first_seen_at_utc"] = None
            record["discovered_at_utc"] = None

        last_candidates = [
            parse_time(item.get("last_seen_at_utc")),
            parse_time(record.get("last_seen_at_utc")),
            observed_fallback,
        ]
        last_candidates = [x for x in last_candidates if x is not None]
        if last_candidates:
            record["last_seen_at_utc"] = stamp(max(last_candidates))
        published = (parse_time(item.get("published_at_utc"))
                     or parse_time(record.get("published_at_utc")))
        record["published_at_utc"] = stamp(published) if published else None
        record["time_status"] = "published_time" if published else "unknown_publication_time"
        return record, is_new

    # Load historical records first so their original first-seen timestamps win.
    for item in index_old:
        add_or_merge(item)
    for item in archive_old:
        add_or_merge(item)
    snapshot_time = parse_time(latest_old.get("retrieved_at_utc"))
    for item in latest_old.get("items", []):
        add_or_merge(item, observed_fallback=snapshot_time)

    new_count = 0
    for item in items:
        record, is_new = add_or_merge(item, observed_fallback=now)
        if is_new:
            new_count += 1
        if record is not None:
            record["last_seen_at_utc"] = stamp(now)
            if is_new and parse_time(record.get("first_seen_at_utc")) is None:
                record["first_seen_at_utc"] = stamp(now)
                record["discovered_at_utc"] = stamp(now)

    history = []
    for record in records:
        first = parse_time(record.get("first_seen_at_utc"))
        last = parse_time(record.get("last_seen_at_utc"))
        if (first is not None and first >= retention) or (
            first is None and last is not None and last >= retention
        ):
            history.append(record)
    history.sort(key=lambda x: x.get("first_seen_at_utc") or x.get("last_seen_at_utc") or "", reverse=True)

    archive = [
        x for x in history
        if parse_time(x.get("published_at_utc")) is not None
        and cutoff <= parse_time(x.get("published_at_utc")) <= now
    ]
    uncertain = [
        x for x in history
        if parse_time(x.get("published_at_utc")) is None
        and parse_time(x.get("last_seen_at_utc")) is not None
        and now - timedelta(hours=48) <= parse_time(x.get("last_seen_at_utc")) <= now
    ]
    archive.sort(key=lambda x: x["published_at_utc"], reverse=True)
    uncertain.sort(key=lambda x: x.get("last_seen_at_utc", ""), reverse=True)

    latest = {"source": "Newsibly", "feed_url": args.url, "mode": "latest50",
              "retrieved_at_utc": stamp(now), "count": min(50, len(items)),
              "items": items[:50], "items_extracted_for_archive": len(items),
              "json_endpoints_observed": endpoints}
    index = {"source": "Newsibly", "retention": "365_days",
             "deduplication": "normalized_headline_similarity",
             "title_similarity_threshold": TITLE_MATCH_THRESHOLD,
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
    save_json(args.latest, latest)
    save_json(args.index, index)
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
    ap.add_argument("--latest", default="newsibly_latest50.json")
    ap.add_argument("--archive", default="newsibly_archive24h.json")
    ap.add_argument("--index", default="newsibly_seen_index.json")
    ap.add_argument("--health", default="newsibly_health.json")
    args = ap.parse_args()
    started = now_utc()
    try:
        items, endpoints, reason = scrape(args.url, args.limit, args.max_scroll_rounds,
                                          args.stagnant_rounds, args.retries)
        run_time = now_utc()
        # Resolve original publication timestamps for all newly scraped stories.
        enrich_published_dates(items)
        # Revisit only unknown stories observed in the last 48 hours; confirmed
        # records and older unknown records are deliberately not fetched again.
        old_archive = load_json(args.archive, {"items": [], "uncertain_items": []})
        old_index = load_json(args.index, {"items": []})
        old_latest = load_json(args.latest, {"items": []})
        historical = (old_index.get("items", [])
                      + old_archive.get("items", [])
                      + old_archive.get("uncertain_items", [])
                      + old_latest.get("items", []))
        backfilled, backfill_stats = backfill_recent_unknown(historical, run_time)
        result = update_state(items + backfilled, run_time, args, endpoints, reason)
        result.update(backfill_stats)
        save_json(args.health, result)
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
