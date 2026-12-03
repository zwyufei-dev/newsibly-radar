
#!/usr/bin/env python3
import argparse
import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

URL_DEFAULT = "https://newsibly.nz/?mode=latest"
HOST = "newsibly.nz"


def clean(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


def valid_url(url):
    if not url:
        return False
    p = urlparse(url)
    return p.scheme in ("http", "https") and bool(p.netloc)


def extract_from_html(html, base_url, limit):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    results = []
    seen = set()

    ignored_titles = {
        "latest", "top stories", "my region", "search",
        "apply filter", "clear filters", "raw feed",
        "home", "about", "login",
    }

    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a.get("href", ""))
        title = clean(a.get_text(" ", strip=True))

        if not valid_url(href) or not title:
            continue
        if href in seen or title.lower() in ignored_titles:
            continue
        if len(title) < 18:
            continue

        parsed = urlparse(href)
        same_host = parsed.netloc.endswith(HOST)
        looks_article = (
            not same_host
            or any(token in parsed.path.lower()
                   for token in ("/article", "/news", "/story", "/stories"))
        )
        if not looks_article:
            continue

        node = a
        container = None
        for _ in range(5):
            node = getattr(node, "parent", None)
            if node is None:
                break
            txt = clean(node.get_text(" ", strip=True))
            if 40 <= len(txt) <= 1200:
                container = node
                break

        results.append({
            "rank": len(results) + 1,
            "title": title,
            "url": href,
            "source": "" if same_host else parsed.netloc,
            "card_text": (
                clean(container.get_text(" ", strip=True))
                if container else title
            ),
        })
        seen.add(href)

        if len(results) >= limit:
            break

    return results


def read_with_playwright(url, limit, headed=False,
                         max_scroll_rounds=80,
                         stagnant_rounds_required=5):
    from playwright.sync_api import sync_playwright

    json_endpoints = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        page = browser.new_page(
            viewport={"width": 1440, "height": 1800},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0 Safari/537.36"
            ),
        )

        def on_response(resp):
            ctype = resp.headers.get("content-type", "").lower()
            if "json" in ctype:
                json_endpoints.append(resp.url)

        page.on("response", on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(8000)

        previous_count = 0
        stagnant_rounds = 0
        best_items = []

        for _ in range(max_scroll_rounds):
            html = page.content()
            current_items = extract_from_html(html, url, limit)
            current_count = len(current_items)

            if current_count > len(best_items):
                best_items = current_items

            if current_count > previous_count:
                previous_count = current_count
                stagnant_rounds = 0
            else:
                stagnant_rounds += 1

            if current_count >= limit:
                break
            if stagnant_rounds >= stagnant_rounds_required:
                break

            page.evaluate(
                "window.scrollTo(0, document.body.scrollHeight)"
            )
            page.wait_for_timeout(1200)

        final_items = extract_from_html(page.content(), url, limit)
        if len(final_items) > len(best_items):
            best_items = final_items

        browser.close()

    if not best_items:
        raise RuntimeError(
            "Newsibly page loaded but no article items were extracted."
        )

    return best_items, sorted(set(json_endpoints))


def load_json(path, default):
    p = Path(path)
    if not p.exists():
        return default
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, payload):
    tmp = Path(str(path) + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def parse_timestamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def update_archive(archive_path, new_items, now, hours=24):
    existing_payload = load_json(archive_path, {"items": []})
    existing = existing_payload.get("items", [])
    cutoff = now - timedelta(hours=hours)
    by_url = {}

    # 兼容旧版归档数据
    for item in existing:
        url = item.get("url")
        observed = parse_timestamp(
            item.get("last_seen_at_utc")
            or item.get("discovered_at_utc")
            or item.get("first_seen_at_utc")
        )

        if not url or observed is None or observed < cutoff:
            continue

        record = dict(item)
        record.setdefault(
            "first_seen_at_utc",
            item.get("discovered_at_utc") or observed.isoformat()
        )
        record.setdefault(
            "last_seen_at_utc",
            item.get("discovered_at_utc") or observed.isoformat()
        )
        by_url[url] = record

    # 合并本轮抓取结果
    for item in new_items:
        url = item.get("url")
        if not url:
            continue

        previous = by_url.get(url, {})
        first_seen = (
            previous.get("first_seen_at_utc")
            or previous.get("discovered_at_utc")
            or now.isoformat()
        )

        record = dict(item)
        record["first_seen_at_utc"] = first_seen
        record["last_seen_at_utc"] = now.isoformat()
        record["discovered_at_utc"] = first_seen

        by_url[url] = record

    items = sorted(
        by_url.values(),
        key=lambda x: x.get("last_seen_at_utc", ""),
        reverse=True,
    )

    payload = {
        "source": "Newsibly",
        "window": "rolling_24_hours",
        "updated_at_utc": now.isoformat(),
        "count": len(items),
        "items": items,
    }

    save_json(archive_path, payload)
    return len(items)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=URL_DEFAULT)
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--save", default="newsibly_latest50.json")
    ap.add_argument("--archive", default="newsibly_archive24h.json")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--max-scroll-rounds", type=int, default=80)
    args = ap.parse_args()

    now = datetime.now(timezone.utc)

    try:
        items, endpoints = read_with_playwright(
            args.url,
            args.limit,
            args.headed,
            max_scroll_rounds=args.max_scroll_rounds,
        )
    except Exception as exc:
        print(
            "Newsibly read failed; preserving previous files: "
            f"{exc}",
            file=sys.stderr,
        )
        sys.exit(1)

    # 最新快照保留50条
    latest_items = items[:50]

    latest_payload = {
        "source": "Newsibly",
        "feed_url": args.url,
        "mode": "latest50",
        "retrieved_at_utc": now.isoformat(),
        "count": len(latest_items),
        "items": latest_items,
        "items_extracted_for_archive": len(items),
        "json_endpoints_observed": endpoints,
    }

    save_json(args.save, latest_payload)

    # 24小时归档使用全部提取结果
    archive_count = update_archive(
        args.archive, items, now, hours=24
    )

    print(json.dumps({
        "status": "success",
        "latest_count": len(latest_items),
        "items_extracted_for_archive": len(items),
        "archive24h_count": archive_count,
        "latest_file": args.save,
        "archive_file": args.archive,
        "retrieved_at_utc": now.isoformat(),
        "pagination_complete": len(items) < args.limit,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
