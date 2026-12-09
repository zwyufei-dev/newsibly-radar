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


def update_state(items, now, args, endpoints, stop_reason):
    archive_doc = load_json(args.archive, {"items": [], "uncertain_items": []})
    archive_old = archive_doc.get("items", []) + archive_doc.get("uncertain_items", [])
    index_old = load_json(args.index, {"items": []}).get("items", [])
    latest_old = load_json(args.latest, {})
    cutoff = now - timedelta(hours=24)
    retention = now - timedelta(days=365)
    by_url = {}

    def merge(item, observed_fallback=None):
        url = item.get("url")
        if not url:
            return
        url = normalize_url(url)
        previous = by_url.get(url, {})
        first = (parse_time(item.get("first_seen_at_utc"))
                 or parse_time(item.get("discovered_at_utc")))
        previous_first = parse_time(previous.get("first_seen_at_utc"))
        if previous_first and (first is None or previous_first < first):
            first = previous_first
        record = dict(previous)
        record.update(item)
        record["url"] = url
        if first is not None:
            record["first_seen_at_utc"] = stamp(first)
            record["discovered_at_utc"] = stamp(first)
        else:
            record["first_seen_at_utc"] = None
            record["discovered_at_utc"] = None
        published = (parse_time(item.get("published_at_utc"))
                     or parse_time(previous.get("published_at_utc")))
        record["published_at_utc"] = stamp(published) if published else None
        record["time_status"] = "confirmed_published_at" if published else "publication_date_unknown"
        last = (parse_time(item.get("last_seen_at_utc"))
                or parse_time(previous.get("last_seen_at_utc"))
                or observed_fallback or first)
        if last is not None:
            record["last_seen_at_utc"] = stamp(last)
        by_url[url] = record

    for item in index_old:
        merge(item)
    for item in archive_old:
        merge(item)
    snapshot_time = parse_time(latest_old.get("retrieved_at_utc"))
    for item in latest_old.get("items", []):
        # A snapshot timestamp proves the item was visible by then, not when it was first discovered.
        merge(item, observed_fallback=snapshot_time)

    new_count = 0
    for item in items:
        url = normalize_url(item["url"])
        previous = by_url.get(url)
        first = parse_time(previous.get("first_seen_at_utc")) if previous else None
        if previous is None:
            first = now
            new_count += 1
        record = dict(item)
        record["url"] = url
        if first is not None:
            record["first_seen_at_utc"] = stamp(first)
            record["discovered_at_utc"] = stamp(first)
        else:
            # A legacy item with unknown first-seen time must not be relabelled as new.
            record["first_seen_at_utc"] = None
            record["discovered_at_utc"] = None
        published = parse_time(item.get("published_at_utc")) or (
            parse_time(previous.get("published_at_utc")) if previous else None)
        record["published_at_utc"] = stamp(published) if published else None
        record["time_status"] = "confirmed_published_at" if published else "publication_date_unknown"
        record["last_seen_at_utc"] = stamp(now)
        by_url[url] = record

    history = []
    for record in by_url.values():
        first = parse_time(record.get("first_seen_at_utc"))
        last = parse_time(record.get("last_seen_at_utc"))
        if (first is not None and first >= retention) or (first is None and last is not None and last >= retention):
            history.append(record)
    history.sort(key=lambda x: x.get("first_seen_at_utc") or x.get("last_seen_at_utc") or "", reverse=True)

    # Only the publisher's original publication date determines 24-hour eligibility.
    archive = [x for x in history
               if (parse_time(x.get("published_at_utc")) is not None
                   and cutoff <= parse_time(x.get("published_at_utc")) <= now)]
    uncertain = [x for x in history
                 if parse_time(x.get("published_at_utc")) is None
                 and parse_time(x.get("last_seen_at_utc")) is not None
                 and parse_time(x.get("last_seen_at_utc")) >= cutoff]
    archive.sort(key=lambda x: x["published_at_utc"], reverse=True)
    uncertain.sort(key=lambda x: x.get("last_seen_at_utc", ""), reverse=True)

    latest = {"source": "Newsibly", "feed_url": args.url, "mode": "latest50",
              "retrieved_at_utc": stamp(now), "count": min(50, len(items)),
              "items": items[:50], "items_extracted_for_archive": len(items),
              "json_endpoints_observed": endpoints}
    index = {"source": "Newsibly", "retention": "365_days",
             "updated_at_utc": stamp(now), "count": len(history), "items": history}
    archived = {"source": "Newsibly", "window": "rolling_24_hours_published_at",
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
        items = enrich_published_dates(items)
        result = update_state(items, now_utc(), args, endpoints, reason)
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
