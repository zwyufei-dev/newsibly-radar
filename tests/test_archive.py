import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from newsibly_reader import (
    Registry,
    load_json,
    normalize_url,
    resolve_publication_times,
    update_state,
    _thepress_body_text,
    fetch_thepress_story,
    resolve_thepress_articles,
)


class NewsiblyStateTests(unittest.TestCase):
    def args(self, root):
        return SimpleNamespace(
            latest=str(root / "latest.json"),
            archive=str(root / "archive.json"),
            index=str(root / "index.json"),
            health=str(root / "health.json"),
            url="https://newsibly.nz/?mode=latest",
            fuzzy_days=14,
            backfill_hours=48,
            backfill_limit=200,
            workers=4,
        )

    def registry(self, now):
        return Registry(now - timedelta(days=14))

    def read(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def test_first_seen_and_publication_time_control_24h_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            registry = self.registry(now)
            recent = now - timedelta(hours=3)
            old = now - timedelta(hours=30)
            items = [
                {
                    "title": "A recently discovered article with a long title",
                    "url": "https://example.com/recent",
                    "first_seen_at_utc": recent.isoformat(),
                    "published_at_utc": (now - timedelta(hours=2)).isoformat(),
                },
                {
                    "title": "An older discovered article with a long title",
                    "url": "https://example.com/older",
                    "first_seen_at_utc": old.isoformat(),
                    "published_at_utc": (now - timedelta(hours=30)).isoformat(),
                },
            ]
            result = update_state(
                registry, items, now, args, [], "feed_stable_after_stagnant_rounds", {}
            )
            archive = self.read(root / "archive.json")
            self.assertEqual(archive["count"], 1)
            self.assertEqual(archive["items"][0]["url"], "https://example.com/recent")
            self.assertEqual(archive["uncertain_count"], 0)
            self.assertEqual(result["archive24h_count"], 1)

    def test_publication_metadata_extraction(self):
        from newsibly_reader import parse_published_date

        html = (
            '<html><head><meta property="article:published_time" '
            'content="2026-12-07T22:30:00+13:00"></head></html>'
        )
        self.assertEqual(
            parse_published_date(html), "2026-12-07T09:30:00+00:00"
        )

    def test_publication_date_parser_supports_meta_microdata_and_generic_time(self):
        from newsibly_reader import parse_published_date

        cases = [
            (
                '<meta name="publishDate" content="2026-12-07T22:30:00+13:00">',
                "2026-12-07T09:30:00+00:00",
            ),
            (
                '<div itemprop="datePublished" content="2026-12-07T22:30:00+13:00"></div>',
                "2026-12-07T09:30:00+00:00",
            ),
            (
                '<article><time datetime="2026-12-07T22:30:00+13:00">Published</time></article>',
                "2026-12-07T09:30:00+00:00",
            ),
            (
                '<script>window.__DATA__ = {"publishedAt":"2026-12-07T22:30:00+13:00"};</script>',
                "2026-12-07T09:30:00+00:00",
            ),
        ]
        for html, expected in cases:
            with self.subTest(html=html):
                self.assertEqual(parse_published_date(html), expected)

    def test_publication_date_parser_does_not_use_modified_time(self):
        from newsibly_reader import parse_published_date

        html = '<time class="article-updated" datetime="2026-12-07T22:30:00+13:00">Updated</time>'
        self.assertIsNone(parse_published_date(html))

    def test_thepress_full_text_expires_after_five_days_but_metadata_remains(self):
        from newsibly_reader import purge_expired_thepress_bodies

        now = datetime(2026, 12, 12, tzinfo=timezone.utc)
        registry = self.registry(now)
        recent, _ = registry.add({
            "title": "Recent Press story has a sufficiently long headline",
            "url": "https://www.thepress.co.nz/news/361132429/recent-story",
            "article_body": "Recent full text",
            "article_content_fetched_at_utc": (now - timedelta(days=4)).isoformat(),
            "article_author": "Reporter",
        }, trusted=True)
        expired, _ = registry.add({
            "title": "Expired Press story has a sufficiently long headline",
            "url": "https://www.thepress.co.nz/news/361132430/expired-story",
            "article_body": "Expired full text",
            "article_content_fetched_at_utc": (now - timedelta(days=5, seconds=1)).isoformat(),
            "article_author": "Another reporter",
        }, trusted=True)
        legacy, _ = registry.add({
            "title": "Legacy Press story has a sufficiently long headline",
            "url": "https://www.thepress.co.nz/news/361132431/legacy-story",
            "article_body": "Legacy full text",
            "article_author": "Legacy reporter",
        }, trusted=True)

        removed = purge_expired_thepress_bodies(registry, now)

        self.assertEqual(removed, 2)
        self.assertEqual(recent["article_body"], "Recent full text")
        self.assertNotIn("article_body", expired)
        self.assertNotIn("article_body", legacy)
        self.assertEqual(expired["article_content_status"], "expired")
        self.assertEqual(expired["article_author"], "Another reporter")
        self.assertEqual(legacy["article_author"], "Legacy reporter")


    def test_thepress_story_api_parser_uses_published_date_only(self):
        from newsibly_reader import parse_thepress_api_date, thepress_api_url

        article_url = (
            "https://www.thepress.co.nz/politics/361132429/"
            "fished-gold-rush-orange-roughy-declared-endangered"
        )
        payload = {
            "publishedDate": "2026-12-11T15:00:00Z",
            "updatedDate": "2026-12-12T08:00:00Z",
            "date": "2026-12-11T15:00:00Z",
            "metadata": {"effectiveDate": "2026-12-11T15:00:00Z"},
        }
        self.assertEqual(
            thepress_api_url(article_url),
            "https://www.thepress.co.nz/api/v1.0/the-press/story/361132429",
        )
        self.assertEqual(
            parse_thepress_api_date(payload, article_url),
            "2026-12-11T15:00:00+00:00",
        )
        self.assertIsNone(
            parse_thepress_api_date(
                {"updatedDate": "2026-12-12T08:00:00Z"},
                article_url,
            )
        )
        self.assertIsNone(
            parse_thepress_api_date(payload, "https://example.com/story/361132429")
        )

    def test_thepress_api_accepts_list_wrapped_story_payload(self):
        from newsibly_reader import parse_thepress_api_date
        payload = [{
            "publishedDate": "2026-12-11T15:00:00Z",
            "content": {"title": "List-wrapped title"},
        }]
        self.assertEqual(
            parse_thepress_api_date(
                payload,
                "https://www.thepress.co.nz/politics/361132429/story",
            ),
            "2026-12-11T15:00:00+00:00",
        )

    def test_youtube_urls_are_excluded_from_feed_extraction(self):
        from newsibly_reader import extract

        html = """
        <a href="https://www.youtube.com/watch?v=abc">A YouTube video link with a sufficiently long title</a>
        <a href="https://youtu.be/abc">Another YouTube video link with a sufficiently long title</a>
        <a href="https://m.youtube.com/watch?v=abc">Mobile YouTube video link with a sufficiently long title</a>
        <a href="https://example.com/news/story">A regular news article with a sufficiently long title</a>
        """
        items = extract(html, "https://newsibly.nz/", limit=20)
        self.assertEqual([item["url"] for item in items], ["https://example.com/news/story"])

    def test_youtube_urls_are_excluded_from_date_resolution(self):
        from newsibly_reader import is_youtube_url

        self.assertTrue(is_youtube_url("https://www.youtube.com/watch?v=abc"))
        self.assertTrue(is_youtube_url("https://youtu.be/abc"))
        self.assertFalse(is_youtube_url("https://notyoutube.com/story"))
        self.assertFalse(is_youtube_url("https://thepress.co.nz/news/123/story"))

    def test_thepress_body_html_is_saved_as_clean_paragraphs(self):
        html = "<p>First paragraph.</p><p>Second <strong>paragraph</strong>.</p>"
        self.assertEqual(
            _thepress_body_text(html),
            "First paragraph.\n\nSecond paragraph.",
        )

    def test_resolve_thepress_articles_enriches_feed_item_with_title_date_and_body(self):
        item = {
            "title": "Feed card title",
            "url": "https://www.thepress.co.nz/politics/361132429/story-slug",
        }
        story = {
            "article_title": "Canonical API title",
            "published_at_utc": "2026-12-11T15:00:00+00:00",
            "article_body": "Paragraph one.\n\nParagraph two.",
            "article_author": "Andrea Vance",
            "article_section": "Politics",
            "article_content_status": "complete",
        }
        with patch("newsibly_reader.fetch_thepress_story", return_value=story):
            stats = resolve_thepress_articles([item], Registry(datetime(2026, 12, 11, tzinfo=timezone.utc)), datetime(2026, 12, 11, tzinfo=timezone.utc), workers=1)
        self.assertEqual(item["article_title"], "Canonical API title")
        self.assertEqual(item["published_at_utc"], "2026-12-11T15:00:00+00:00")
        self.assertEqual(item["article_body"], "Paragraph one.\n\nParagraph two.")
        self.assertEqual(item["article_author"], "Andrea Vance")
        self.assertEqual(stats["thepress_articles_attempted"], 1)
        self.assertEqual(stats["thepress_articles_with_body"], 1)

    def test_url_normalization_removes_tracking(self):
        self.assertEqual(
            normalize_url("https://EXAMPLE.com/story?id=7&utm_source=x#top"),
            "https://example.com/story?id=7",
        )

    def test_index_retains_all_source_metadata_for_twenty_days(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 12, tzinfo=timezone.utc)
            recent = now - timedelta(days=19)
            expired = now - timedelta(days=20, seconds=1)
            registry = self.registry(now)
            registry.add({
                "title": "Recent article metadata stays in the history index",
                "url": "https://example.com/recent-metadata",
                "first_seen_at_utc": recent.isoformat(),
                "last_seen_at_utc": recent.isoformat(),
                "published_at_utc": recent.isoformat(),
                "article_author": "Recent author",
            }, trusted=True)
            registry.add({
                "title": "Expired article metadata leaves the history index",
                "url": "https://example.com/expired-metadata",
                "first_seen_at_utc": expired.isoformat(),
                "last_seen_at_utc": expired.isoformat(),
                "published_at_utc": expired.isoformat(),
                "article_author": "Expired author",
            }, trusted=True)

            update_state(
                registry, [], now, args, [],
                "feed_stable_after_stagnant_rounds", {}
            )

            index = self.read(root / "index.json")
            self.assertEqual(index["retention"], "20_days")
            self.assertEqual(index["count"], 1)
            self.assertEqual(index["items"][0]["url"], "https://example.com/recent-metadata")
            self.assertEqual(index["items"][0]["article_author"], "Recent author")

    def test_old_story_seen_again_does_not_reenter_24h_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            old = now - timedelta(hours=30)
            old_record = {
                "title": "An old story with a sufficiently long title",
                "url": "https://example.com/old-story",
                "first_seen_at_utc": old.isoformat(),
                "discovered_at_utc": old.isoformat(),
                "last_seen_at_utc": old.isoformat(),
            }
            registry = self.registry(now)
            registry.add(old_record, trusted=True)
            update_state(
                registry, [dict(old_record, rank=1)], now, args, [],
                "feed_stable_after_stagnant_rounds", {}
            )
            archive = self.read(root / "archive.json")
            index = self.read(root / "index.json")
            self.assertEqual(archive["count"], 0)
            self.assertEqual(index["count"], 1)
            self.assertEqual(index["items"][0]["first_seen_at_utc"], old.isoformat())

    def test_new_story_enters_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            registry = self.registry(now)
            update_state(
                registry,
                [{
                    "title": "A new story with a sufficiently long title",
                    "url": "https://example.com/new-story",
                    "published_at_utc": (now - timedelta(minutes=30)).isoformat(),
                    "rank": 1,
                }],
                now, args, [], "feed_stable_after_stagnant_rounds", {}
            )
            archive = self.read(root / "archive.json")
            self.assertEqual(archive["count"], 1)
            self.assertEqual(archive["items"][0]["url"], "https://example.com/new-story")
            self.assertEqual(archive["uncertain_count"], 0)

    def test_similar_headline_with_different_url_is_one_story(self):
        now = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
        first = datetime(2026, 12, 8, 1, tzinfo=timezone.utc)
        registry = self.registry(now)
        registry.add({
            "title": "Council approves major Christchurch housing development",
            "url": "https://example.com/first-version",
            "first_seen_at_utc": first.isoformat(),
            "last_seen_at_utc": first.isoformat(),
        }, trusted=True)

        match = registry.find(
            "Council approves major Christchurch housing development!"
        )
        self.assertIsNotNone(match)
        merged, is_new = registry.add({
            "title": "Council approves major Christchurch housing development!",
            "url": "https://another.example/news-rewrite",
            "published_at_utc": (now - timedelta(hours=1)).isoformat(),
            "rank": 1,
        }, observed=now)
        self.assertFalse(is_new)
        self.assertEqual(merged["url"], "https://example.com/first-version")
        self.assertIn("https://another.example/news-rewrite", merged["url_variants"])
        self.assertEqual(len(merged["title_variants"]), 2)
        self.assertEqual(merged["first_seen_at_utc"], first.isoformat())

    def test_registry_similarity_threshold_and_number_guard(self):
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        registry = self.registry(now)
        registry.add({
            "title": "Westpac payments fault hits businesses",
            "url": "https://example.com/westpac",
            "first_seen_at_utc": now.isoformat(),
            "last_seen_at_utc": now.isoformat(),
        }, trusted=True)
        self.assertIsNotNone(
            registry.find("Westpac payments fault hits businesses!")
        )
        self.assertIsNone(
            registry.find("Council approves new housing project")
        )
        registry.add({
            "title": "Council approves 12 new homes in Christchurch",
            "url": "https://example.com/homes-12",
            "first_seen_at_utc": now.isoformat(),
            "last_seen_at_utc": now.isoformat(),
        }, trusted=True)
        self.assertIsNone(
            registry.find("Council approves 13 new homes in Christchurch")
        )

    def test_backfill_checks_recent_unknown_only_and_preserves_confirmed(self):
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        registry = self.registry(now)
        registry.add({
            "title": "Recent unknown story title",
            "url": "https://example.com/recent",
            "last_seen_at_utc": (now - timedelta(hours=10)).isoformat(),
            "published_at_utc": None,
        }, trusted=True)
        registry.add({
            "title": "Already confirmed story title",
            "url": "https://example.com/known",
            "last_seen_at_utc": (now - timedelta(hours=3)).isoformat(),
            "published_at_utc": (now - timedelta(hours=2)).isoformat(),
        }, trusted=True)
        registry.add({
            "title": "Stale unknown story title",
            "url": "https://example.com/stale",
            "last_seen_at_utc": (now - timedelta(hours=60)).isoformat(),
            "published_at_utc": None,
        }, trusted=True)
        args = SimpleNamespace(backfill_hours=48, backfill_limit=200, workers=4)

        with patch(
            "newsibly_reader.resolve_dates",
            return_value=({"https://example.com/recent": (now - timedelta(hours=8)).isoformat()}, 0, {}),
        ) as fetch:
            stats = resolve_publication_times(registry, [], now, args)

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.args[0], ["https://example.com/recent"])
        self.assertEqual(stats["backfill_checked_count"], 1)
        self.assertEqual(stats["backfill_resolved_count"], 1)
        self.assertEqual(stats["backfill_remaining_count"], 0)
        self.assertIsNotNone(registry.find("Recent unknown story title")["published_at_utc"])
        self.assertIsNotNone(registry.find("Already confirmed story title")["published_at_utc"])
        self.assertIsNone(registry.find("Stale unknown story title")["published_at_utc"])

    def test_backfill_failure_keeps_timestamp_unknown(self):
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        registry = self.registry(now)
        record, _ = registry.add({
            "title": "Recent unknown story title",
            "url": "https://example.com/recent",
            "last_seen_at_utc": (now - timedelta(hours=2)).isoformat(),
            "published_at_utc": None,
        }, trusted=True)
        args = SimpleNamespace(backfill_hours=48, backfill_limit=200, workers=4)

        with patch(
            "newsibly_reader.resolve_dates",
            return_value=({"https://example.com/recent": None}, 1, {}),
        ):
            stats = resolve_publication_times(registry, [], now, args)

        self.assertIsNone(record["published_at_utc"])
        self.assertEqual(stats["backfill_remaining_count"], 1)
        self.assertEqual(stats["date_fetch_failed"], 1)

    def test_unknown_legacy_snapshot_is_not_relabelled_as_new(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            legacy = {
                "title": "A legacy item without a trustworthy first-seen time",
                "url": "https://example.com/legacy-story",
                "first_seen_at_utc": None,
                "discovered_at_utc": None,
                "last_seen_at_utc": (now - timedelta(hours=2)).isoformat(),
                "time_status": "unknown_legacy",
            }
            registry = self.registry(now)
            registry.add(legacy, trusted=True)
            result = update_state(
                registry, [dict(legacy, rank=1)], now, args, [],
                "feed_stable_after_stagnant_rounds", {}
            )
            archive = self.read(root / "archive.json")
            index = self.read(root / "index.json")
            self.assertEqual(result["newly_discovered_this_run"], 0)
            self.assertEqual(archive["count"], 0)
            self.assertEqual(archive["uncertain_count"], 1)
            self.assertIsNone(index["items"][0]["first_seen_at_utc"])

    def test_load_json_uses_default_only_for_missing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / "missing.json"
            self.assertEqual(load_json(missing, {"items": []}), {"items": []})
            broken = Path(folder) / "broken.json"
            broken.write_text("{broken", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_json(broken, {"items": []})

    def test_load_json_rejects_non_object_state(self):
        with tempfile.TemporaryDirectory() as folder:
            invalid = Path(folder) / "array.json"
            invalid.write_text("[]", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_json(invalid, {})


    def test_interest_co_nz_uses_dedicated_byline_date_parser(self):
        from newsibly_reader import parse_interest_date

        cases = [
            (
                "12th Dec 26, 9:17am by Neil Sands",
                "2026-12-11T20:17:00+00:00",
            ),
            (
                "1st Dec 26, 12:05pm by Jane Reporter",
                "2026-11-30T23:05:00+00:00",
            ),
            (
                "2nd December 2026 by Jane Reporter",
                "2026-12-01T11:00:00+00:00",
            ),
            (
                "3rd Dec 26, 9:17am by Jane Reporter",
                "2026-12-02T20:17:00+00:00",
            ),
        ]
        for display_date, expected in cases:
            html = (
                '<html><body><article><div class="article-meta">'
                f'<span class="submitted">{display_date}</span>'
                '</div><p>Article body may contain other dates.</p></article></body></html>'
            )
            with self.subTest(display_date=display_date):
                self.assertEqual(
                    parse_interest_date(html, "https://www.interest.co.nz/banking/123/example"),
                    expected,
                )

    def test_interest_co_nz_parser_rejects_other_domains_and_unlabelled_dates(self):
        from newsibly_reader import parse_interest_date

        html = (
            '<article><div class="article-meta">'
            '<span>Updated 12th Dec 26, 9:17am</span>'
            '</div></article>'
        )
        self.assertIsNone(
            parse_interest_date(html, "https://example.com/story")
        )
        self.assertIsNone(
            parse_interest_date(html, "https://interest.co.nz/banking/123/story")
        )


if __name__ == "__main__":
    unittest.main()
