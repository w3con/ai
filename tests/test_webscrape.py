#!/usr/bin/env python3
"""Offline tests for webscrape provider mapping, fallthrough, truncation and exit codes."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
from http.client import IncompleteRead
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "webscrape"
LOADER = importlib.machinery.SourceFileLoader("candidate_webscrape", str(SCRIPT))
SPEC = importlib.util.spec_from_loader("candidate_webscrape", LOADER)
WEBSCRAPE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(WEBSCRAPE)

URL = "https://example.test/page"


class WebScrapeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="webscrape-test-")
        self.root = Path(self.temp.name)
        patch = mock.patch.object(WEBSCRAPE, "CACHE_DIR", self.root / "cache")
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.dict(os.environ, {"TAVILY_API_KEY": "fixture-key", "FIRECRAWL_API_KEY": "fixture-key"})
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_main(self, argv, providers, env=None):
        """Run main() with the given provider chain, an isolated cache and no throttling."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(WEBSCRAPE, "PROVIDERS", providers), \
             mock.patch.object(WEBSCRAPE, "_throttle_wait"), \
             mock.patch.object(WEBSCRAPE, "load_dotenv", return_value=env or {}), \
             mock.patch.dict("os.environ", {}, clear=False), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = WEBSCRAPE.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_firecrawl_maps_markdown_and_sends_bearer_key(self) -> None:
        body = json.dumps({"success": True, "data": {
            "markdown": "# Synthetic page\n\nBody text.",
            "metadata": {"title": "Synthetic title"}}})
        fetch = mock.Mock(return_value=(200, body.encode(), "application/json"))
        with mock.patch.object(WEBSCRAPE, "_fetch_with_retry", fetch):
            page = WEBSCRAPE.scrape_firecrawl(URL, "fixture-key")
        self.assertEqual(page, {"title": "Synthetic title", "content": "# Synthetic page\n\nBody text."})
        request = fetch.call_args.args[1]
        self.assertEqual(request.full_url, "https://api.firecrawl.dev/v2/scrape")
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-key")
        self.assertEqual(json.loads(request.data),
                         {"url": URL, "formats": ["markdown"], "onlyMainContent": True})

    def test_tavily_maps_raw_content_and_sends_key_in_body(self) -> None:
        body = json.dumps({"results": [{"url": URL, "raw_content": "Synthetic text."}],
                           "failed_results": []})
        fetch = mock.Mock(return_value=(200, body.encode(), "application/json"))
        with mock.patch.object(WEBSCRAPE, "_fetch_with_retry", fetch):
            page = WEBSCRAPE.scrape_tavily(URL, "fixture-key")
        self.assertEqual(page, {"title": "", "content": "Synthetic text."})
        request = fetch.call_args.args[1]
        self.assertEqual(request.full_url, "https://api.tavily.com/extract")
        self.assertEqual(json.loads(request.data), {
            "api_key": "fixture-key", "urls": [URL], "extract_depth": "basic", "format": "markdown"})

    def test_tavily_failed_results_counts_as_failure(self) -> None:
        body = json.dumps({"results": [], "failed_results": [{"url": URL, "error": "blocked"}]})
        fetch = mock.Mock(return_value=(200, body.encode(), "application/json"))
        stderr = io.StringIO()
        with mock.patch.object(WEBSCRAPE, "_fetch_with_retry", fetch), \
             contextlib.redirect_stderr(stderr):
            page = WEBSCRAPE.scrape_tavily(URL, "fixture-key")
        self.assertIsNone(page)
        self.assertIn("blocked", stderr.getvalue())

    def test_plain_converts_html_and_drops_script_style_nav(self) -> None:
        markup = ("<html><head><title> Synthetic  title </title><style>p{color:red}</style></head>"
                  "<body><nav>Menu item</nav><script>var x = 1;</script>"
                  "<h1>Heading</h1><p>First &amp; second.</p><p>" + "Readable detail. " * 150 + "</p></body></html>")
        fetch = mock.Mock(return_value=(200, markup.encode(), "text/html; charset=utf-8"))
        with mock.patch.object(WEBSCRAPE, "_fetch_with_retry", fetch):
            page = WEBSCRAPE.scrape_plain(URL, None)
        self.assertEqual(page["title"], "Synthetic title")
        self.assertEqual(page["content"], "Heading\n\nFirst & second.\n\n" + ("Readable detail. " * 150).strip())

    def test_plain_returns_non_html_text_as_is(self) -> None:
        with mock.patch.object(WEBSCRAPE, "_fetch_with_retry",
                               return_value=(200, b"line one\nline two\n" * 120, "text/plain")):
            self.assertEqual(WEBSCRAPE.scrape_plain(URL, None)["content"], ("line one\nline two\n" * 120).strip())

    def test_failed_provider_falls_through_and_notice_names_it(self) -> None:
        failing = mock.Mock(return_value=None)
        working = mock.Mock(return_value={"title": "T", "content": "Synthetic text."})
        providers = [
            {"name": "first", "key_env": None, "func": failing},
            {"name": "second", "key_env": None, "func": working},
        ]
        code, out, err = self.run_main([URL, "--no-cache"], providers)
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["provider"], "second")
        self.assertEqual(result["content"], "Synthetic text.")
        self.assertFalse(result["cached"])
        self.assertIn("NOTICE", err)
        self.assertIn("first:", err)

    def test_provider_without_key_is_skipped_and_named(self) -> None:
        keyed = mock.Mock(side_effect=AssertionError("called without a key"))
        plain = mock.Mock(return_value={"title": "", "content": "Synthetic text."})
        providers = [
            {"name": "keyed", "key_env": "SYNTHETIC_SCRAPE_KEY", "func": keyed},
            {"name": "plain", "key_env": None, "func": plain},
        ]
        with mock.patch.dict("os.environ", {"SYNTHETIC_SCRAPE_KEY": ""}):
            code, out, err = self.run_main([URL, "--no-cache"], providers)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["provider"], "plain")
        self.assertIn("missing SYNTHETIC_SCRAPE_KEY", err)
        keyed.assert_not_called()

    def test_truncation_sets_flag_and_length(self) -> None:
        providers = [{"name": "only", "key_env": None,
                      "func": lambda *_: {"title": "T", "content": "x" * 50}}]
        code, out, _ = self.run_main([URL, "--no-cache", "--max-chars", "10"], providers)
        result = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((result["content"], result["chars"], result["truncated"]), ("x" * 10, 10, True))

    def test_text_output_prints_provider_title_url_then_content(self) -> None:
        providers = [{"name": "only", "key_env": None,
                      "func": lambda *_: {"title": "Synthetic title", "content": "Body."}}]
        code, out, _ = self.run_main([URL, "--no-cache", "--text"], providers)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["provider: only  (cached: False)", "title: Synthetic title",
                                            f"url: {URL}", "", "Body."])

    def test_cache_hit_returns_without_network_call_and_is_marked_cached(self) -> None:
        func = mock.Mock(return_value={"title": "T", "content": "Synthetic text."})
        providers = [{"name": "only", "key_env": None, "func": func}]
        code, _, _ = self.run_main([URL], providers)
        self.assertEqual(code, 0)
        self.assertEqual(func.call_count, 1)
        code, out, _ = self.run_main([URL], providers)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["cached"])
        self.assertEqual(func.call_count, 1)

    def test_non_http_url_and_missing_url_exit_2(self) -> None:
        for argv in (["ftp://example.test/file"], ["file:///etc/hosts"], ["example.test"], []):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    WEBSCRAPE.parse_args(argv)
                self.assertEqual(raised.exception.code, 2)

    def test_all_providers_failing_exits_3_with_english_notice(self) -> None:
        providers = [
            {"name": "first", "key_env": None, "func": lambda *_: None},
            {"name": "second", "key_env": None, "func": lambda *_: None},
        ]
        code, out, err = self.run_main([URL, "--no-cache"], providers)
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("NOTICE", err)
        self.assertIn("all providers were exhausted", err)
        self.assertTrue(err.isascii())

    @staticmethod
    def response(body, mime="application/json", status=200):
        response = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
        response.status = status
        response.headers = {"Content-Type": mime}
        return response

    def test_readable_plain_page_and_its_cache_use_no_paid_requests(self) -> None:
        for name in ("tavily", "firecrawl"):
            (self.root / f"quota_{name}.json").write_text(json.dumps({"until": WEBSCRAPE.time.time() + 21600}))
        markup = b"<html><title>Page</title><script>hidden</script><p>" + b"Readable words. " * 160 + b"</p></html>"
        with mock.patch.object(WEBSCRAPE.urllib.request, "urlopen",
                               return_value=self.response(markup, "text/html")) as network:
            code, out, err = self.run_main([URL], WEBSCRAPE.PROVIDERS)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["provider"], "plain")
            self.assertNotIn("hidden", json.loads(out)["content"])
            for name in ("tavily", "firecrawl"):
                self.assertEqual(err.count(f"{name}: skipped until"), 1)
            code, out, err = self.run_main([URL, "--max-chars", "20"], WEBSCRAPE.PROVIDERS)
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["cached"])
            for name in ("tavily", "firecrawl"):
                self.assertEqual(err.count(f"{name}: skipped until"), 1)
            self.assertEqual(network.call_count, 1)
        journal = self.root / "web-spend.jsonl"
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["provider"], rows[0]["estimated_credit_cost"]), ("plain", 0))
        self.assertNotIn(URL, journal.read_text())

    def test_plain_quality_rules_and_binary_urls_fall_through_to_extract(self) -> None:
        for index, (status, mime, body, suffix) in enumerate([
                (200, "text/html", b"<p>short</p>", ""),
                (201, "text/plain", b"readable " * 300, ""),
                (200, "", b"readable " * 300, ""),
                (200, "application/pdf", b"%PDF-1.7", ""),
                (200, "application/pdf", b"%PDF-1.7", ".pdf")]):
            with self.subTest(status=status, mime=mime, suffix=suffix):
                def fetch(req, **_):
                    if "api.tavily" in req.full_url:
                        return self.response({"results": [{"raw_content": "Extracted page"}]})
                    self.assertIn("example.test", req.full_url)
                    return self.response(body, mime, status)

                with mock.patch.object(WEBSCRAPE.urllib.request, "urlopen", side_effect=fetch) as network:
                    code, out, _ = self.run_main([URL + str(index) + suffix], WEBSCRAPE.PROVIDERS)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["provider"], "tavily")
                self.assertEqual(network.call_count, 1 if suffix else 2)

    def test_dead_pages_and_provider_errors_are_not_fetched_again_for_24_hours(self) -> None:
        for status in (403, 404, 200):
            url = URL + str(status)

            def fetch(req, **_):
                if "api.tavily" in req.full_url:
                    return self.response({"failed_results": [{"error": "page unavailable"}]})
                if "api.firecrawl" in req.full_url:
                    if status == 404:
                        return self.response({"success": True, "data": {
                            "markdown": "Not found", "metadata": {"statusCode": 404}}})
                    return self.response({"success": False, "error": "page unavailable"})
                if status >= 400:
                    raise urllib.error.HTTPError(req.full_url, status, "unavailable", {}, io.BytesIO(b"unavailable"))
                return self.response(b"short", "text/html")

            with self.subTest(status=status), \
                 mock.patch.object(WEBSCRAPE.urllib.request, "urlopen", side_effect=fetch) as network:
                self.assertEqual(self.run_main([url], WEBSCRAPE.PROVIDERS)[0], 3)
                code, _, err = self.run_main([url, "--max-chars", "10"], WEBSCRAPE.PROVIDERS)
                self.assertEqual(code, 3)
                self.assertIn("cached URL failure", err)
                self.assertEqual(network.call_count, 3)
                self.assertEqual(self.run_main([url, "--no-cache"], WEBSCRAPE.PROVIDERS)[0], 3)
                self.assertEqual(network.call_count, 6)
                stored = json.loads(WEBSCRAPE._failure_path(url).read_text())
                with mock.patch.object(WEBSCRAPE.time, "time", return_value=stored["stored_at"] + 86401):
                    self.assertEqual(self.run_main([url], WEBSCRAPE.PROVIDERS)[0], 3)
                self.assertEqual(network.call_count, 9)

    def test_search_quota_is_shared_with_scrape_and_skips_have_one_notice(self) -> None:
        loader = importlib.machinery.SourceFileLoader("quota_websearch", str(SCRIPT.with_name("websearch")))
        spec = importlib.util.spec_from_loader("quota_websearch", loader)
        search = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(search)
        req = search.urllib.request.Request("https://api.example.test/request")
        error = urllib.error.HTTPError(req.full_url, 432, "quota", {}, io.BytesIO(b"quota"))
        with mock.patch.object(search, "CACHE_DIR", self.root / "search"), \
             mock.patch.object(search.urllib.request, "urlopen", side_effect=error):
            self.assertIsNone(search._fetch_with_retry("tavily", req))

        def fetch(request, **_):
            self.assertIn("api.firecrawl", request.full_url)
            return self.response({"success": True, "data": {"markdown": "How credits work"}})

        with mock.patch.object(WEBSCRAPE.urllib.request, "urlopen", side_effect=fetch) as network:
            for cached in (False, True):
                code, out, err = self.run_main([URL + ".pdf"], WEBSCRAPE.PROVIDERS)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["cached"], cached)
                self.assertEqual(err.count("tavily: skipped until"), 1)
                self.assertIn("NOTICE", err)
            self.assertEqual(network.call_count, 1)
        rows = [json.loads(line) for line in (self.root / "web-spend.jsonl").read_text().splitlines()]
        self.assertEqual([(r["tool"], r["estimated_credit_cost"]) for r in rows],
                         [("websearch", 0), ("webscrape", 1)])

    def test_provider_outages_do_not_make_urls_dead_for_a_day(self) -> None:
        for case in ("quota", "offline", "server", "credentials", "keys"):
            with self.subTest(case=case), \
                 mock.patch.object(WEBSCRAPE, "CACHE_DIR", self.root / case / "scrape"):
                def fetch(req, **_):
                    if case == "keys":
                        return self.response(b"short", "text/html")
                    if case == "offline":
                        raise urllib.error.URLError("offline")
                    status = 503 if case == "server" else 401 if case == "credentials" else (
                        432 if "tavily" in req.full_url else 402 if "firecrawl" in req.full_url else 403)
                    raise urllib.error.HTTPError(req.full_url, status, "unavailable", {}, io.BytesIO(b"unavailable"))

                with mock.patch.object(WEBSCRAPE.urllib.request, "urlopen", side_effect=fetch) as network, \
                     mock.patch.object(WEBSCRAPE, "_sleep_monotonic"), \
                     mock.patch.dict(os.environ, {"TAVILY_API_KEY": "", "FIRECRAWL_API_KEY": ""}
                                     if case == "keys" else {}):
                    for url in (URL + ".pdf", URL):
                        self.assertEqual(self.run_main([url], WEBSCRAPE.PROVIDERS)[0], 3)
                        self.assertFalse(WEBSCRAPE._failure_path(url).exists())
                    self.assertEqual(network.call_count,
                                     {"quota": 3, "offline": 5, "server": 15, "credentials": 5, "keys": 1}[case])

    def test_incomplete_response_and_unreadable_error_body_still_log_attempts(self) -> None:
        req = WEBSCRAPE.urllib.request.Request("https://api.example.test/request")
        response = self.response(b"")
        response.read = mock.Mock(side_effect=IncompleteRead(b"partial", 10))
        error_body = io.BytesIO()
        error_body.read = mock.Mock(side_effect=OSError("unreadable error body"))
        error = urllib.error.HTTPError(req.full_url, 432, "quota", {}, error_body)
        with mock.patch.object(WEBSCRAPE.urllib.request, "urlopen", side_effect=[response, error]), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(WEBSCRAPE._fetch_with_retry("tavily", req))
            self.assertIsNone(WEBSCRAPE._fetch_with_retry("tavily", req))
        rows = [json.loads(line) for line in (self.root / "web-spend.jsonl").read_text().splitlines()]
        self.assertEqual([row["http_status"] for row in rows], [200, 432])
        self.assertIsNotNone(WEBSCRAPE._quota_until("tavily"))


if __name__ == "__main__":
    unittest.main()
