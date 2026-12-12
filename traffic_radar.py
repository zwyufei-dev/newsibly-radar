#!/usr/bin/env python3
"""Independent public-source discovery radar for NZ/Australia traffic videos.

This first version uses Google News RSS search as a discovery index. It does not
download media, bypass logins, or infer views/likes that the feed does not expose.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
import hashlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus, urlparse, urlunparse, parse_qsl, urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

BASE = Path(".")
LATEST = BASE / "traffic_latest.json"
ARCHIVE = BASE / "traffic_archive24h.json"
SEEN = BASE / "traffic_seen_index.json"
HEALTH = BASE / "traffic_health.json"
RETENTION_DAYS = 30
WINDOW_HOURS = 24
USER_AGENT = "DayoTrafficRadar/1.0 (+public RSS discovery; contact: repository owner)"
QUERIES = [
    ("NZ", '("dashcam" OR "dash cam" OR "caught on camera") (New Zealand OR Auckland OR Christchurch OR Wellington OR Queenstown) when:7d'),
    ("NZ", '("dangerous driving" OR "bad driving" OR "road rage") (New Zealand OR Christchurch OR Auckland) when:7d'),
    ("NZ", '("traffic crash" OR "near miss" OR "reckless driver") (New Zealand OR Canterbury OR Otago) when:7d'),
    ("AU", '("dashcam" OR "dash cam" OR "dash cam footage") Australia when:7d'),
    ("AU", '("road rage" OR "dangerous driving" OR "bad driving") Australia when:7d'),
    ("AU", '("near miss" OR "caught on camera" OR "traffic fail") Australia when:7d'),
    ("AU", 'site:youtube.com/watch dashcam Australia when:7d'),
    ("NZ", 'site:youtube.com/watch dashcam New Zealand when:7d'),
    ("AU", 'site:reddit.com dashcam Australia when:7d'),
    ("NZ", 'site:reddit.com dashcam New Zealand when:7d'),
    ("AU", 'site:aussiecams.com.au dashcam OR crash OR driving when:30d'),
    ("AU", '"Scott's Car Cameras" OR "Dash Cam Owners Australia" when:30d'),
]
VIDEO_TERMS = ("dashcam", "dash cam", "footage", "caught on camera", "caught on dashcam",
               "cctv", "video", "near miss", "road rage", "dangerous driving",
               "bad driving", "reckless", "crash", "collision", "traffic fail",
               "police chase", "overtaking", "red light")
HIGH_VALUE = ("road rage", "near miss", "caught on camera", "dashcam", "dash cam",
              "dangerous driving", "reckless", "instant karma", "crash", "collision")
NZ_TERMS = ("new zealand", "christchurch", "canterbury", "auckland", "wellington",
            "queenstown", "dunedin", "hamilton", "tauranga", "wanaka", "otago")
AU_TERMS = ("australia", "melbourne", "sydney", "brisbane", "perth", "adelaide",
            "canberra", "townsville", "queensland", "victoria", "nsw")


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def parse_date(value):
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def clean(value):
    return re.sub(r"\\s+", " ", value or "").strip()


def normalize_url(url):
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"gclid", "fbclid"}]
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/",
                       p.params, urlencode(sorted(query)), ""))


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def fetch_feed(region, query, timeout=20):
    url = "https://news.google.com/rss/search?q=" + quote_plus(query) + "&hl=en-NZ&gl=NZ&ceid=NZ:en"
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml,application/xml"})
    with urlopen(req, timeout=timeout) as response:
        raw = response.read(4_000_000)
    root = ET.fromstring(raw)
    rows = []
    for node in root.findall("./channel/item"):
        title = clean(node.findtext("title"))
        link = clean(node.findtext("link"))
        pub = parse_date(clean(node.findtext("pubDate")))
        source_node = node.find("source")
        source = clean(source_node.text if source_node is not None else "")
        desc = clean(re.sub(r"<[^>]+>", " ", node.findtext("description") or ""))
        if not title or not link:
            continue
        rows.append({"title": title, "url": link, "published_at_utc": iso(pub) if pub else None,
                     "source_name": source, "description": desc, "search_region": region,
                     "search_query": query})
    return rows


def classify_and_score(item):
    text = (item.get("title", "") + " " + item.get("description", "") + " " +
            item.get("source_name", "")).casefold()
    video_hits = [term for term in VIDEO_TERMS if term in text]
    if not video_hits:
        return None
    score = min(30, 8 + 5 * len(set(video_hits)))
    if any(term in text for term in HIGH_VALUE):
        score += 20
    if any(term in text for term in NZ_TERMS):
        score += 15
        region = "NZ"
    elif any(term in text for term in AU_TERMS):
        score += 10
        region = "AU"
    else:
        region = item.get("search_region", "unknown")
    if any(term in text for term in ("police", "pedestrian", "cyclist", "school", "intersection")):
        score += 10
    if any(term in text for term in ("youtube.com", "youtu.be", "reddit.com", "aussiecams")):
        score += 10
    item["region"] = region
    item["categories"] = [name for name, terms in {
        "行车记录仪": ("dashcam", "dash cam"),
        "路怒冲突": ("road rage",),
        "惊险避让": ("near miss",),
        "危险驾驶": ("dangerous driving", "reckless", "bad driving"),
        "交通事故": ("crash", "collision"),
        "监控/现场视频": ("cctv", "caught on camera", "footage"),
        "警察执法": ("police", "police chase"),
    }.items() if any(term in text for term in terms)]
    item["score"] = min(100, score)
    item["grade"] = "S" if score >= 80 else ("A" if score >= 65 else "B")
    item["video_candidate"] = True
    item["views"] = None
    item["likes"] = None
    item["engagement_verified"] = False
    return item


def collect(now=None):
    now = now or now_utc()
    previous = read_json(LATEST, {"items": []})
    old_seen = read_json(SEEN, {"items": []})
    seen_map = {x.get("normalized_url"): x for x in old_seen.get("items", [])
                if x.get("normalized_url")}
    errors, fetched = [], []
    success_queries = 0
    for region, query in QUERIES:
        try:
            rows = fetch_feed(region, query)
            success_queries += 1
            fetched.extend(rows)
            logging.info("RSS query ok (%s): %s results", region, len(rows))
        except Exception as exc:
            errors.append({"query": query, "error": str(exc)})
            logging.warning("RSS query failed (%s): %s", region, exc)

    if success_queries == 0:
        raise RuntimeError("All RSS searches failed; previous data preserved")

    unique = {}
    for raw in fetched:
        normalized = normalize_url(raw["url"])
        raw["normalized_url"] = normalized
        raw["id"] = hashlib.sha256(normalized.encode()).hexdigest()[:16]
        scored = classify_and_score(raw)
        if scored is None:
            continue
        prior = unique.get(normalized)
        if prior is None or scored["score"] > prior["score"]:
            unique[normalized] = scored

    retention = now - timedelta(days=RETENTION_DAYS)
    for item in unique.values():
        old = seen_map.get(item["normalized_url"])
        item["first_discovered_at_utc"] = old.get("first_discovered_at_utc") if old else iso(now)
        item["last_seen_at_utc"] = iso(now)
        item["is_new_this_run"] = old is None
        seen_map[item["normalized_url"]] = {
            "id": item["id"], "normalized_url": item["normalized_url"],
            "title": item["title"], "url": item["url"],
            "first_discovered_at_utc": item["first_discovered_at_utc"],
            "last_seen_at_utc": iso(now), "score": item["score"]
        }

    all_items = list(unique.values())
    # Keep latest search results plus prior records observed within retention.
    for item in previous.get("items", []):
        key = item.get("normalized_url")
        if key and key not in unique and key in seen_map:
            try:
                first = datetime.fromisoformat(seen_map[key]["first_discovered_at_utc"])
            except Exception:
                first = now
            if first >= retention:
                all_items.append(item)

    all_items.sort(key=lambda x: (x.get("score", 0), x.get("published_at_utc") or ""), reverse=True)
    archive_cutoff = now - timedelta(hours=WINDOW_HOURS)
    archive = []
    for item in all_items:
        pub = item.get("published_at_utc")
        try:
            published = datetime.fromisoformat(pub.replace("Z", "+00:00")) if pub else None
        except Exception:
            published = None
        if published and archive_cutoff <= published <= now:
            archive.append(item)

    seen_items = [v for v in seen_map.values()
                  if (parse_date(v.get("first_discovered_at_utc")) or now) >= retention]
    seen_items.sort(key=lambda x: x.get("first_discovered_at_utc", ""), reverse=True)
    latest_doc = {"source": "Google News RSS public discovery index",
                  "updated_at_utc": iso(now), "query_count": len(QUERIES),
                  "successful_queries": success_queries, "count": len(all_items),
                  "new_this_run": sum(1 for x in unique.values() if x["is_new_this_run"]),
                  "items": all_items}
    archive_doc = {"window": "rolling_24_hours_by_original_RSS_publication_time",
                   "updated_at_utc": iso(now), "count": len(archive), "items": archive}
    seen_doc = {"retention_days": RETENTION_DAYS, "updated_at_utc": iso(now),
                "count": len(seen_items), "items": seen_items}
    health = {"status": "success" if not errors else "partial",
              "last_attempt_at_utc": iso(now), "successful_queries": success_queries,
              "failed_queries": len(errors), "raw_results": len(fetched),
              "video_candidates": len(unique), "new_this_run": latest_doc["new_this_run"],
              "archive24h_count": len(archive), "errors": errors}
    for path, doc in ((LATEST, latest_doc), (ARCHIVE, archive_doc),
                      (SEEN, seen_doc), (HEALTH, health)):
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return health


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        print(json.dumps(collect(), ensure_ascii=False, indent=2))
    except Exception as exc:
        old = read_json(HEALTH, {})
        old.update({"status": "failed", "last_attempt_at_utc": iso(now_utc()), "error": str(exc),
                    "note": "Previous traffic data files preserved."})
        HEALTH.write_text(json.dumps(old, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logging.exception("Traffic radar failed")
        sys.exit(1)
