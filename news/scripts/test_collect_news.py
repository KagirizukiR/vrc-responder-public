#!/usr/bin/env python3
import datetime as dt
import json
import unittest

import collect_news as collector

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 7, 7, 0, tzinfo=UTC)


class CollectorTests(unittest.TestCase):
    def test_feed_filter_drops_old_and_irrelevant(self):
        body = b"""<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>VRChat tracking update</title><link>https://example.com/a?utm_source=x</link>
        <pubDate>Sun, 07 Dec 2026 06:00:00 GMT</pubDate><description>New SDK feature</description></item>
        <item><title>Old VRChat news</title><link>https://example.com/old</link>
        <pubDate>Sun, 01 Nov 2026 06:00:00 GMT</pubDate><description>Old</description></item>
        <item><title>Cooking show</title><link>https://example.com/food</link>
        <pubDate>Sun, 07 Dec 2026 06:00:00 GMT</pubDate><description>Food</description></item>
        </channel></rss>"""
        source = {
            "id": "feed", "label": "Feed", "type": "feed",
            "url": "https://example.com/feed", "categories": ["tech"],
            "include_any": ["vrchat"], "max_age_days": 7, "max_items": 10,
        }
        parsed = collector.parse_feed(body, source)
        accepted = [item for item in parsed if collector.passes_filters(source, item, NOW)]
        self.assertEqual([item["title"] for item in accepted], ["VRChat tracking update"])
        self.assertEqual(accepted[0]["url"], "https://example.com/a")
        self.assertGreater(accepted[0]["relevance"], 100)

    def test_atom_and_rdf_shapes(self):
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title>Atom VRChat</title><link rel="alternate" href="https://example.com/atom"/>
        <updated>2026-12-07T06:00:00Z</updated><summary>Summary</summary></entry></feed>"""
        items = collector.parse_feed(atom, {})
        self.assertEqual(items[0]["url"], "https://example.com/atom")

    def test_discourse_steam_status_and_docs(self):
        discourse = collector.parse_discourse(json.dumps({
            "topic_list": {"topics": [{
                "id": 123, "slug": "dev-update", "title": "Developer Update",
                "created_at": "2026-12-07T01:00:00Z",
                "last_posted_at": "2026-12-07T02:00:00Z",
                "excerpt": "Upcoming", "tags": ["official"],
            }]}
        }).encode(), {})
        self.assertEqual(discourse[0]["url"], "https://ask.vrchat.com/t/dev-update/123")

        steam = collector.parse_steam(json.dumps({
            "appnews": {"newsitems": [{
                "title": "Patch", "url": "https://example.com/patch",
                "date": 1796620000, "contents": "[b]Fixed[/b] things",
            }]}
        }).encode(), {})
        self.assertEqual(steam[0]["title"], "Patch")

        status = collector.parse_statuspage(json.dumps({
            "incidents": [{
                "name": "API issue", "shortlink": "https://stspg.io/x",
                "created_at": "2026-12-07T01:00:00Z",
                "updated_at": "2026-12-07T02:00:00Z",
                "status": "investigating", "impact": "minor",
                "incident_updates": [{"body": "Investigating", "updated_at": "2026-12-07T02:00:00Z"}],
            }],
            "scheduled_maintenances": [],
        }).encode(), {})
        self.assertEqual(status[0]["metadata"]["impact"], "minor")

        docs = collector.parse_docs_llms(
            b"## Guides: Latest Release\n- [VRChat 2026.4.2](https://docs.vrchat.com/docs/x): December 3 - Build 1 - Live\n",
            {}, NOW,
        )
        self.assertEqual(docs[0]["published_at"], "2026-12-03T00:00:00Z")

    def test_html_links_extracts_title_date_and_price(self):
        body = """
        <article><a href="https://shop.booth.pm/items/123"><img alt="Winter outfit"></a>
        <p>2026/12/06 6,000円 → 3,000円</p></article>
        <a href="/ja/sales/today">Today</a>
        """.encode()
        source = {
            "url": "https://vrc-sale.com/ja/sales/yesterday",
            "link_regex": r"booth\.pm/items/",
        }
        items = collector.parse_html_links(body, source)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Winter outfit")
        self.assertIn("3,000", items[0]["metadata"]["price_text"])

    def test_ledger_pending_window_and_merge(self):
        config = {
            "pending_window_hours": 6,
            "ledger_retention_days": 45,
            "max_candidates": 10,
            "sources": [],
            "coverage_gaps": [],
        }
        prior = {
            "sources": {},
            "ledger": {
                "recent": {
                    "key": "recent", "title": "Recent", "url": "https://example.com/recent",
                    "categories": ["trend"], "source_labels": ["Feed"],
                    "first_seen_at": "2026-12-07T04:00:00Z",
                    "last_seen_at": "2026-12-07T04:00:00Z", "relevance": 10,
                },
                "old": {
                    "key": "old", "title": "Old pending", "url": "https://example.com/old",
                    "categories": ["trend"], "source_labels": ["Feed"],
                    "first_seen_at": "2026-12-06T20:00:00Z",
                    "last_seen_at": "2026-12-06T20:00:00Z", "relevance": 10,
                },
            },
        }
        snapshot, _ = collector.collect(config, prior, "test", NOW)
        self.assertEqual([row["key"] for row in snapshot["candidates"]], ["recent"])
        markdown = collector.render_markdown(snapshot)
        self.assertIn("Recent", markdown)
        self.assertNotIn("Old pending", markdown)


    def test_clean_text_drops_html_fragments(self):
        cleaned = collector.clean_text(
            'ss-release"> 16分前 株式会社V <a href="/main/html/rd/p/x" class="y">'
        )
        self.assertNotIn("href", cleaned)
        self.assertNotIn("ss-release", cleaned)
        self.assertIn("株式会社V", cleaned)

    def test_detail_metadata_extraction(self):
        body = """
        <html><head>
        <meta name="description" content="VRChat向け衣装です。">
        <meta property="article:published_time" content="2026-12-06T10:00:00+09:00">
        <script type="application/ld+json">
        {"@type":"Product","offers":{"price":"1500"}}
        </script></head><body><nav>menu</nav>
        <p>通常価格2,000円→1,500円、発売記念セールは2026年12月11日18:00までです。</p>
        </body></html>
        """.encode()
        detail = collector.extract_detail_metadata(
            body, "https://example.com/items/1"
        )
        self.assertEqual(detail["status"], "ok")
        self.assertIn("VRChat向け衣装", detail["description"])
        self.assertTrue(any("1,500" in p for p in detail["prices"]))
        self.assertTrue(any("12月11日" in d for d in detail["dates"]))
        self.assertTrue(detail["snippets"])

    def test_enrich_candidates_is_bounded_and_skips_done(self):
        candidates = [
            {"title": "A", "url": "https://example.com/a", "metadata": {}},
            {"title": "B", "url": "https://example.com/b",
             "metadata": {"detail": {"status": "ok"}}},
            {"title": "C", "url": "https://example.com/c", "metadata": {}},
        ]
        stats = collector.enrich_candidates(
            candidates,
            {"detail_max_candidates": 1},
            collector.RobotsCache(),
            fetch_fn=lambda cand: {
                "status": "ok", "description": "desc",
                "published_at": None, "modified_at": None,
            },
        )
        self.assertEqual(stats["attempted"], 1)
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual(stats["skipped"], 2)


if __name__ == "__main__":
    unittest.main()
