import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import flixpatrol_to_mdblist as sync
from scheduler import CronExpression, Scheduler


RANKING_HTML = """
<html><head><title>FlixPatrol</title><script src="/cdn-cgi/challenge-platform/managed.js"></script></head><body>
<svg><title></title></svg>
<h3>TOP 10 Movies</h3>
<table>
  <tr><td>1.</td><td><a href="/title/movie-one/">Movie One</a></td></tr>
  <tr><td>2.</td><td><a href="/title/movie-two/">Movie Two</a></td></tr>
</table>
<h3>TOP 10 TV Shows</h3>
<table>
  <tr><td>1.</td><td><a href="/title/show-one/">Show One</a></td></tr>
  <tr><td>2.</td><td><a href="/title/show-two/">Show Two</a></td></tr>
</table>
<h3>TOP 10 Overall (from Amazon Channels)</h3>
<table>
  <tr><td>1.</td><td><a href="/title/overall-one/">Overall One</a></td></tr>
  <tr><td>2.</td><td><a href="/title/overall-two/">Overall Two</a></td></tr>
</table>
</body></html>
"""

EMPTY_MOVIES_SECTION_HTML = """
<html><head><title>FlixPatrol</title></head><body>
<h3>TOP 10 Movies</h3>
<p>No movies available.</p>
<h3>TOP 10 TV Shows</h3>
<table>
  <tr><td>1.</td><td><a href="/title/show-one/">Show One</a></td></tr>
</table>
</body></html>
"""

CHALLENGE_HTML = """
<html><head><title>Just a moment...</title></head>
<body><script src="/cdn-cgi/challenge-platform/test"></script></body></html>
"""

EMPTY_HEAD_TITLE_HTML = "<html><head><title></title></head><body></body></html>"


def response_with(data, status_code=200):
    response = Mock()
    response.status_code = status_code
    if status_code >= 400:
        response.raise_for_status.side_effect = sync.requests.HTTPError(
            f"{status_code} Error"
        )
    else:
        response.raise_for_status.return_value = None
    response.json.return_value = data
    return response


class CloudflareDetectionTests(unittest.TestCase):
    def test_detects_header_and_html_challenges(self):
        self.assertTrue(sync._is_cloudflare_challenge(
            "<html>normal</html>", {"cf-mitigated": "challenge"}
        ))
        self.assertTrue(sync._is_cloudflare_challenge(CHALLENGE_HTML))
        self.assertTrue(sync._is_cloudflare_challenge(EMPTY_HEAD_TITLE_HTML))
        # Inline SVG empty <title></title> in body must not false-positive
        self.assertFalse(sync._is_cloudflare_challenge(RANKING_HTML))

    def test_direct_request_rejects_challenge_page(self):
        scraper = sync.FlixPatrolScraper(
            sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )
        scraper.solver = None
        response = Mock(text=CHALLENGE_HTML, headers={"cf-mitigated": "challenge"})
        scraper.session.get = Mock(return_value=response)

        self.assertIsNone(scraper._get("https://flixpatrol.com/top10/netflix/world"))
        response.raise_for_status.assert_not_called()
        scraper.close()


class FlareSolverrClientTests(unittest.TestCase):
    def test_reuses_session_and_closes_it(self):
        client = sync.FlareSolverrClient("http://solver:8191", max_timeout=12)
        client.http.post = Mock(side_effect=[
            response_with({"status": "ok", "session": client.session_id}),
            response_with({
                "status": "ok",
                "solution": {
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "response": RANKING_HTML,
                },
            }),
            response_with({"status": "ok"}),
        ])

        html = client.fetch("https://flixpatrol.com/top10/netflix/world")
        client.close()

        self.assertEqual(html, RANKING_HTML)
        payloads = [call.kwargs["json"] for call in client.http.post.call_args_list]
        self.assertEqual(
            [payload["cmd"] for payload in payloads],
            ["sessions.create", "request.get", "sessions.destroy"],
        )
        self.assertEqual(payloads[1]["session"], client.session_id)
        self.assertEqual(payloads[1]["maxTimeout"], 12000)

    def test_rejects_unsolved_challenge(self):
        client = sync.FlareSolverrClient("http://solver:8191")
        client.started = True
        client.http.post = Mock(return_value=response_with({
            "status": "ok",
            "solution": {
                "status": 200,
                "headers": {"cf-mitigated": "challenge"},
                "response": CHALLENGE_HTML,
            },
        }))

        with self.assertRaisesRegex(sync.FlareSolverrError, "was not solved"):
            client.fetch("https://flixpatrol.com/top10/netflix/world")
        client.close()

    def test_preserves_json_error_message_on_http_500(self):
        client = sync.FlareSolverrClient("http://solver:8191")
        client.started = True
        client.http.post = Mock(return_value=response_with(
            {"status": "error", "message": "Error: Challenge not solved"},
            status_code=500,
        ))

        with self.assertRaisesRegex(
            sync.FlareSolverrError, r"HTTP 500.*Challenge not solved"
        ):
            client.fetch("https://flixpatrol.com/top10/netflix/world")
        client.close()

    def test_recovers_from_expired_session_once(self):
        client = sync.FlareSolverrClient("http://solver:8191")
        client.started = True
        old_session = client.session_id
        client.http.post = Mock(side_effect=[
            response_with(
                {"status": "error", "message": f"The session {old_session} doesn't exist."},
                status_code=500,
            ),
            response_with({"status": "ok"}),
            response_with({
                "status": "ok",
                "solution": {
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "response": RANKING_HTML,
                },
            }),
            response_with({"status": "ok"}),
        ])

        html = client.fetch("https://flixpatrol.com/top10/netflix/world")
        client.close()

        self.assertEqual(html, RANKING_HTML)
        self.assertNotEqual(client.session_id, old_session)
        payloads = [call.kwargs["json"] for call in client.http.post.call_args_list]
        self.assertEqual(
            [p["cmd"] for p in payloads],
            ["request.get", "sessions.create", "request.get", "sessions.destroy"],
        )

    def test_marks_unavailable_after_startup_failure(self):
        client = sync.FlareSolverrClient("http://solver:8191")
        client.http.post = Mock(
            side_effect=sync.requests.ConnectionError("connection refused")
        )

        with patch.object(sync.time, "sleep"):
            with self.assertRaises(sync.requests.ConnectionError):
                client.start()

        self.assertEqual(client.http.post.call_count, 5)
        with self.assertRaisesRegex(sync.FlareSolverrError, "unavailable"):
            client.start()
        # No extra HTTP calls after being marked unavailable
        self.assertEqual(client.http.post.call_count, 5)
        client.close()


class ClientHygieneTests(unittest.TestCase):
    def test_mdblist_search_removes_invisible_unicode_characters(self):
        client = sync.MDBListClient("secret")
        client._req = Mock(return_value={"search": []})

        client.search("Chompoo: Lost\u200b &\u200b Forgotten\u200b", "movie", 2026)

        self.assertEqual(
            client._req.call_args.kwargs["params"]["query"],
            "Chompoo: Lost & Forgotten",
        )
        client.close()

    def test_mdblist_req_does_not_mutate_caller_params(self):
        client = sync.MDBListClient("secret-key")
        resp = Mock(text="{}")
        resp.raise_for_status.return_value = None
        resp.json.return_value = {}
        client.session.request = Mock(return_value=resp)

        params = {"query": "Apex"}
        client._req("GET", "/search/movie", params=params)
        self.assertNotIn("apikey", params)
        client.close()

    def test_mdblist_api_errors_do_not_log_api_key(self):
        api_key = "super-secret-api-key"
        client = sync.MDBListClient(api_key)
        response = sync.requests.Response()
        response.status_code = 400
        response._content = b'{"message":"Invalid search query"}'
        response.url = f"https://api.mdblist.com/search/movie?apikey={api_key}"
        client.session.request = Mock(side_effect=sync.requests.HTTPError(
            f"400 Client Error for url: {response.url}", response=response
        ))

        with self.assertLogs(sync.logger, level="ERROR") as captured:
            client.search("Invalid", "movie")

        logs = "\n".join(captured.output)
        self.assertNotIn(api_key, logs)
        self.assertIn("HTTP 400", logs)
        client.close()

    def test_tmdb_search_cleans_query_and_redacts_api_key_in_errors(self):
        api_key = "tmdb-secret-key"
        client = sync.TMDBClient(api_key)
        response = sync.requests.Response()
        response.status_code = 401
        response.url = f"https://api.themoviedb.org/3/search/movie?api_key={api_key}"
        client.session.get = Mock(side_effect=sync.requests.HTTPError(
            f"401 Client Error for url: {response.url}", response=response
        ))

        with self.assertLogs(sync.logger, level="ERROR") as captured:
            results = client.search("Title\u200b Name", "movie", 2025)

        self.assertEqual(results, [])
        self.assertEqual(
            client.session.get.call_args.kwargs["params"]["query"],
            "Title Name",
        )
        logs = "\n".join(captured.output)
        self.assertNotIn(api_key, logs)
        self.assertIn("HTTP 401", logs)
        client.close()


class ConfigTests(unittest.TestCase):
    def test_missing_config_is_created_from_bundled_default(self):
        bundled = Path(__file__).resolve().parents[1] / "config" / "default.json"
        expected = json.loads(bundled.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir) / "config"
            config_file = config_dir / "default.json"
            with (
                patch.object(sync, "CONFIG_DIR", config_dir),
                patch.object(sync, "CONFIG_FILE", config_file),
                patch.object(sync, "BUNDLED_CONFIG_FILE", bundled),
                self.assertRaises(SystemExit),
            ):
                sync.load_config()

            installed = json.loads(config_file.read_text(encoding="utf-8"))
            self.assertEqual(installed, expected)

    def test_fallback_default_config_is_non_empty(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir) / "config"
            config_file = config_dir / "default.json"
            missing_bundled = Path(temp_dir) / "does-not-exist.json"
            with (
                patch.object(sync, "CONFIG_DIR", config_dir),
                patch.object(sync, "CONFIG_FILE", config_file),
                patch.object(sync, "BUNDLED_CONFIG_FILE", missing_bundled),
                self.assertRaises(SystemExit),
            ):
                sync.load_config()

            installed = json.loads(config_file.read_text(encoding="utf-8"))
            self.assertGreater(len(installed["FlixPatrolTop10"]), 0)

    def test_bundled_config_resolves_in_local_checkout(self):
        self.assertTrue(sync.BUNDLED_CONFIG_FILE.exists())


class Top10AndMatchingTests(unittest.TestCase):
    def test_both_applies_limit_per_media_type(self):
        scraper = sync.FlixPatrolScraper(
            sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )
        scraper.solver = None
        scraper._get = Mock(return_value=sync.BeautifulSoup(RANKING_HTML, "html.parser"))

        items = scraper.get_top10("netflix", "world", media_type="both", limit=1)

        self.assertEqual(
            [(item["title"], item["type"]) for item in items],
            [("Movie One", "movie"), ("Show One", "show")],
        )
        scraper.close()

    def test_empty_section_does_not_steal_next_sections_table(self):
        scraper = sync.FlixPatrolScraper(
            sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )
        scraper.solver = None
        scraper._get = Mock(
            return_value=sync.BeautifulSoup(EMPTY_MOVIES_SECTION_HTML, "html.parser")
        )

        movies = scraper.get_top10("netflix", "world", media_type="movies", limit=10)
        shows = scraper.get_top10("netflix", "world", media_type="shows", limit=10)

        self.assertEqual(movies, [])
        self.assertEqual([s["title"] for s in shows], ["Show One"])
        scraper.close()

    def test_overall_chart_is_parsed_and_marked_for_later_classification(self):
        scraper = sync.FlixPatrolScraper(
            sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )
        scraper.solver = None
        scraper._get = Mock(return_value=sync.BeautifulSoup(RANKING_HTML, "html.parser"))

        items = scraper.get_top10(
            "crunchyroll", "germany", media_type="overall", limit=2
        )

        self.assertEqual([item["type"] for item in items], ["overall", "overall"])
        scraper.close()

    def test_overall_items_use_mdblist_metadata_for_movie_or_show(self):
        scraper = Mock()
        scraper.get_title_info.side_effect = [
            {"year": 2025, "imdb_id": None, "media_type_hint": "movie"},
            {"year": 2024, "imdb_id": None, "media_type_hint": "movie"},
        ]
        matcher = Mock()
        matcher.find.side_effect = [
            {"imdb_id": "tt0000001", "_media_type": "movie", "_src": "test"},
            {"imdb_id": "tt0000002", "_media_type": "show", "_src": "test"},
        ]

        with patch.object(sync.time, "sleep"):
            matched = sync._match_all([
                {"title": "Movie", "url": "/movie", "type": "overall"},
                {"title": "Series", "url": "/series", "type": "overall"},
            ], scraper, matcher)

        self.assertEqual([item["type"] for item in matched], ["movie", "show"])
        self.assertEqual(
            [call.args[2] for call in matcher.find.call_args_list],
            ["overall", "overall"],
        )

    def test_overall_matcher_uses_mdblist_any_result_type(self):
        mdb = Mock()
        mdb.search.return_value = [{
            "title": "Example Series",
            "release_year": "2024",
            "mediatype": "show",
            "ids": {"imdb": "tt0000003"},
        }]
        matcher = sync.TitleMatcher(
            mdb, sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )

        result = matcher.find(
            "Example Series",
            {"year": 2024, "imdb_id": "tt-wrong-type", "media_type_hint": "movie"},
            "overall",
        )

        self.assertEqual(result["_media_type"], "show")
        self.assertEqual(result["imdb_id"], "tt0000003")
        mdb.search.assert_called_once_with("Example Series", "any", 2024)

    def test_overall_matcher_falls_back_to_flixpatrol_imdb_when_search_misses(self):
        mdb = Mock()
        mdb.search.return_value = []
        matcher = sync.TitleMatcher(
            mdb, sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )

        result = matcher.find(
            "Rare Title",
            {"year": 2025, "imdb_id": "tt9999999", "media_type_hint": "show"},
            "overall",
        )

        self.assertEqual(result["imdb_id"], "tt9999999")
        self.assertEqual(result["_media_type"], "show")
        self.assertEqual(result["_src"], "FlixPatrol")

    def test_make_top10_name_includes_overall(self):
        self.assertEqual(
            sync.make_top10_name({
                "platform": "crunchyroll",
                "location": "germany",
                "type": "overall",
            }),
            "Crunchyroll Top 10 Overall Germany",
        )

    def test_get_popular_deduplicates_and_limits_per_type(self):
        pop_html = """
        <html><body>
          <a href="/title/dup-item/">Dup Item</a>
          <a href="/title/dup-item/">Dup Item</a>
          <a href="/title/second-item/">Second Item</a>
        </body></html>
        """
        scraper = sync.FlixPatrolScraper(
            sync.FileCache(Path("/tmp/unused-cache"), enabled=False)
        )
        scraper.solver = None
        scraper._get = Mock(return_value=sync.BeautifulSoup(pop_html, "html.parser"))

        items = scraper.get_popular("imdb", media_type="both", limit=1)
        self.assertEqual(
            [(i["title"], i["type"]) for i in items],
            [("Dup Item", "movie"), ("Dup Item", "show")],
        )
        scraper.close()


class SyncItemsTests(unittest.TestCase):
    def test_sync_items_removes_tmdb_only_entries(self):
        mdb = Mock()
        mdb.get_list_items.return_value = {
            "movies": [{"id": 12345, "imdb_id": None}],
            "shows": [{"id": 67890, "imdb_id": "tt0000010"}],
        }
        mdb.add_items.return_value = {"added": {"movies": 1, "shows": 0}}

        sync.sync_items(
            mdb,
            list_id=7,
            items=[{"imdb_id": "tt0000099", "type": "movie"}],
            name="Test List",
        )

        mdb.remove_items.assert_called_once_with(
            7, [{"tmdb": 12345}], [{"imdb": "tt0000010"}]
        )
        mdb.add_items.assert_called_once_with(
            7, [{"imdb": "tt0000099"}], None
        )

    def test_sync_items_skips_write_when_unchanged(self):
        mdb = Mock()
        mdb.get_list_items.return_value = {
            "movies": [{"id": 100, "imdb_id": "tt0000001"}],
            "shows": [{"id": 200, "imdb_id": None}],
        }

        sync.sync_items(
            mdb,
            list_id=7,
            items=[
                {"imdb_id": "tt0000001", "tmdb_id": 100, "type": "movie"},
                {"tmdb_id": 200, "type": "show"},
            ],
            name="Test List",
        )

        mdb.remove_items.assert_not_called()
        mdb.add_items.assert_not_called()


class SchedulerTests(unittest.TestCase):
    def test_supports_sunday_as_0_and_7(self):
        sunday = datetime(2026, 12, 27, 3, 0)  # Sunday
        self.assertTrue(CronExpression("0 3 * * 0").matches(sunday))
        self.assertTrue(CronExpression("0 3 * * 7").matches(sunday))
        self.assertTrue(CronExpression("0 3 * * 6-7").matches(sunday))

    def test_rejects_invalid_cron_expressions(self):
        for bad in ("*/0 * * * *", "60 * * * *", "* 25 * * *", "* * 10-5 * *", "0 6 * *"):
            with self.assertRaises(ValueError, msg=f"Expected failure for {bad}"):
                CronExpression(bad)

    def test_computes_next_leap_day(self):
        sched = Scheduler("0 0 29 2 *")
        sched._compute_next(now=datetime(2026, 3, 1, 0, 0))
        self.assertEqual(sched.next_run(), datetime(2028, 2, 29, 0, 0))

    def test_dom_and_dow_both_restricted_uses_or(self):
        expr = CronExpression("0 6 15 * 1")  # 15th OR Monday at 06:00
        # 2026-12-15 is Tuesday (DOM matches)
        self.assertTrue(expr.matches(datetime(2026, 12, 15, 6, 0)))
        # 2026-12-14 is Monday (DOW matches)
        self.assertTrue(expr.matches(datetime(2026, 12, 14, 6, 0)))
        # 2026-12-16 is Wednesday (neither matches)
        self.assertFalse(expr.matches(datetime(2026, 12, 16, 6, 0)))


if __name__ == "__main__":
    unittest.main()
