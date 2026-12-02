#!/usr/bin/env python3
"""Offline tests for provider ordering, private key lookup and cache contracts."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error
from http.client import IncompleteRead
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "websearch"
LOADER = importlib.machinery.SourceFileLoader("candidate_websearch", str(SCRIPT))
SPEC = importlib.util.spec_from_loader("candidate_websearch", LOADER)
WEBSEARCH = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(WEBSEARCH)


class WebSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="websearch-test-")
        self.root = Path(self.temp.name)
        patch = mock.patch.object(WEBSEARCH, "CACHE_DIR", self.root / "search")
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_environment_key_takes_precedence_even_when_empty(self) -> None:
        with mock.patch.dict(os.environ, {"SYNTHETIC_API_KEY": ""}, clear=False):
            self.assertEqual(WEBSEARCH.get_key("SYNTHETIC_API_KEY", {"SYNTHETIC_API_KEY": "private"}), "")

    def test_env_file_parser_uses_first_existing_file_without_logging_values(self) -> None:
        first = self.root / ".env-one"
        second = self.root / ".env-two"
        first.write_text("SYNTHETIC_API_KEY='fixture-value'\n", encoding="utf-8")
        second.write_text("SYNTHETIC_API_KEY=other-value\n", encoding="utf-8")
        self.assertEqual(WEBSEARCH.load_dotenv([first, second]),
                         {"SYNTHETIC_API_KEY": "fixture-value"})

    def test_exhausted_marker_uses_generic_cache_location_and_normalized_query(self) -> None:
        cache = self.root / "cache"
        marker = cache / "exhausted.json"
        with mock.patch.object(WEBSEARCH, "CACHE_DIR", cache), \
             mock.patch.object(WEBSEARCH, "EXHAUSTED_PATH", marker):
            WEBSEARCH.write_exhausted("  Synthetic   Query ", ["provider unavailable"])
        record = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(record["query"], "synthetic query")
        self.assertEqual(record["failures"], ["provider unavailable"])

    def test_provider_failure_exit_and_diagnostics_are_english(self) -> None:
        fake_providers = [
            {"name": "first", "key_env": None, "func": lambda *_: None},
            {"name": "second", "key_env": None, "func": lambda *_: None},
        ]
        stderr = io.StringIO()
        with mock.patch.object(WEBSEARCH, "PROVIDERS", fake_providers), \
             mock.patch.object(WEBSEARCH, "_throttle_wait"), \
             mock.patch.object(WEBSEARCH, "load_dotenv", return_value={}), \
             mock.patch.object(WEBSEARCH, "CACHE_DIR", self.root / "cache"), \
             mock.patch.object(WEBSEARCH, "EXHAUSTED_PATH", self.root / "cache" / "exhausted.json"), \
             contextlib.redirect_stderr(stderr):
            code = WEBSEARCH.main(["synthetic", "query", "--no-cache"])
        self.assertEqual(code, 3)
        self.assertIn("NOTICE", stderr.getvalue())
        self.assertIn("all providers were exhausted", stderr.getvalue())
        self.assertNotRegex(stderr.getvalue(), r"[\u0400-\u04ff]")

    def test_cache_hit_returns_without_network_call(self) -> None:
        payload = {"provider": "fixture", "query": "synthetic", "results": [], "cached": False}
        provider = {"name": "fixture", "key_env": None,
                    "func": mock.Mock(side_effect=AssertionError("network function called"))}
        output = io.StringIO()
        with mock.patch.object(WEBSEARCH, "PROVIDERS", [provider]), \
             mock.patch.object(WEBSEARCH, "load_dotenv", return_value={}), \
             mock.patch.object(WEBSEARCH, "_cache_key", return_value="fixture-key"), \
             mock.patch.object(WEBSEARCH, "_load_cache", return_value=payload), \
             contextlib.redirect_stdout(output):
            code = WEBSEARCH.main(["synthetic query"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())["cached"])
        provider["func"].assert_not_called()

    def test_firecrawl_maps_web_results_and_sends_bearer_key(self) -> None:
        body = json.dumps({"success": True, "data": {"web": [
            {"title": "Synthetic title", "url": "https://example.test/a", "description": "Synthetic snippet"},
            {"title": "Second", "url": "https://example.test/b", "description": "Other"},
        ]}})
        fetch = mock.Mock(return_value=(200, body))
        with mock.patch.object(WEBSEARCH, "_fetch_with_retry", fetch):
            results = WEBSEARCH.search_firecrawl("synthetic query", 1, "fixture-key")
        self.assertEqual(results, [{"title": "Synthetic title", "url": "https://example.test/a",
                                    "snippet": "Synthetic snippet"}])
        request = fetch.call_args.args[1]
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-key")
        self.assertEqual(json.loads(request.data), {"query": "synthetic query", "limit": 1})

    def test_invalid_argument_exit_contract(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            WEBSEARCH.parse_args([])
        self.assertEqual(raised.exception.code, 2)

    def test_quota_falls_through_once_and_cache_hit_has_no_spend(self) -> None:
        (self.root / "quota_brave.json").write_text(json.dumps({"until": WEBSEARCH.time.time() + 21600}))
        def fetch(req, **_):
            if "tavily" in req.full_url:
                self.assertEqual(json.loads(req.data)["max_results"], 5)
                raise urllib.error.HTTPError(req.full_url, 432, "quota", {}, io.BytesIO(b"quota"))
            self.assertIn("firecrawl", req.full_url)
            self.assertEqual(json.loads(req.data)["limit"], 5)
            response = io.BytesIO(json.dumps({"success": True, "data": {"web": [
                {"title": "Result", "url": "https://example.test/a", "description": "text"}]}}).encode())
            response.status = 200
            return response

        keys = dict.fromkeys(("TAVILY_API_KEY", "FIRECRAWL_API_KEY", "BRAVE_API_KEY"), "fixture-key")
        with mock.patch.dict(os.environ, keys), \
             mock.patch.object(WEBSEARCH, "load_dotenv", return_value={}), \
             mock.patch.object(WEBSEARCH, "_throttle_wait"), \
             mock.patch.object(WEBSEARCH.urllib.request, "urlopen", side_effect=fetch) as network:
            for query, cached in (("private query one", False), ("private query two", False),
                                  ("private query two", True)):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(WEBSEARCH.main([query]), 0)
                self.assertEqual(json.loads(out.getvalue())["cached"], cached)
                self.assertEqual(err.getvalue().count("tavily: skipped until"), 1)
                self.assertEqual(err.getvalue().count("brave: skipped until"), 1)
                self.assertIn("NOTICE", err.getvalue())
            self.assertEqual(network.call_count, 3)
        journal = self.root / "web-spend.jsonl"
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual([row["http_status"] for row in rows], [432, 200, 200])
        self.assertEqual([row["estimated_credit_cost"] for row in rows], [0, 2, 2])
        self.assertEqual(set(rows[0]), {"time", "tool", "provider", "kind", "http_status",
                                        "estimated_credit_cost", "cwd"})
        self.assertEqual(rows[0]["cwd"], os.getcwd())
        self.assertNotIn("private query", journal.read_text())
        self.assertNotIn("https://", journal.read_text())

    def test_quota_variants_pause_without_retry_and_resume_after_six_hours(self) -> None:
        cases = [("tavily", 432, b"quota"), ("firecrawl", 402, b"payment required"),
                 ("firecrawl", 200, b'{"success":false,"error":"Insufficient credits"}'),
                 ("brave", 429, b'{"message":"monthly quota exceeded"}')]
        for index, (name, status, body) in enumerate(cases):
            with self.subTest(provider=name, status=status), \
                 mock.patch.object(WEBSEARCH, "CACHE_DIR", self.root / str(index) / "search"):
                request = WEBSEARCH.urllib.request.Request("https://api.example.test/request")

                def fetch(*_, **__):
                    if status >= 400:
                        raise urllib.error.HTTPError(request.full_url, status, "quota", {}, io.BytesIO(body))
                    response = io.BytesIO(body)
                    response.status = status
                    return response

                with mock.patch.object(WEBSEARCH.urllib.request, "urlopen", side_effect=fetch) as network:
                    self.assertIsNone(WEBSEARCH._fetch_with_retry(name, request))
                    until = WEBSEARCH._quota_until(name)
                    self.assertIsNotNone(until)
                    self.assertIsNone(WEBSEARCH._fetch_with_retry(name, request))
                    self.assertEqual(network.call_count, 1)
                    with mock.patch.object(WEBSEARCH.time, "time", return_value=until + 1):
                        self.assertIsNone(WEBSEARCH._fetch_with_retry(name, request))
                    self.assertEqual(network.call_count, 2)

    def test_rate_limit_retries_are_logged_without_a_quota_pause(self) -> None:
        req = WEBSEARCH.urllib.request.Request("https://api.example.test/request")
        response = io.BytesIO(b'{"web":{"results":[]}}')
        response.status = 200
        error = urllib.error.HTTPError(req.full_url, 429, "rate limit", {}, io.BytesIO(json.dumps({
            "error": {"detail": "rate limit reached", "meta": {"quota_limit": 2000, "quota_current": 10}}
        }).encode()))
        with mock.patch.object(WEBSEARCH.urllib.request, "urlopen", side_effect=[error, response]), \
             mock.patch.object(WEBSEARCH, "_sleep_monotonic"), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNotNone(WEBSEARCH._fetch_with_retry("brave", req))
        self.assertIsNone(WEBSEARCH._quota_until("brave"))
        rows = [json.loads(line) for line in (self.root / "web-spend.jsonl").read_text().splitlines()]
        self.assertEqual([row["http_status"] for row in rows], [429, 200])

    def test_incomplete_response_and_unreadable_error_body_still_log_attempts(self) -> None:
        req = WEBSEARCH.urllib.request.Request("https://api.example.test/request")
        response = io.BytesIO()
        response.status = 200
        response.read = mock.Mock(side_effect=IncompleteRead(b"partial", 10))
        error_body = io.BytesIO()
        error_body.read = mock.Mock(side_effect=OSError("unreadable error body"))
        error = urllib.error.HTTPError(req.full_url, 432, "quota", {}, error_body)
        with mock.patch.object(WEBSEARCH.urllib.request, "urlopen", side_effect=[response, error]), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(WEBSEARCH._fetch_with_retry("tavily", req))
            self.assertIsNone(WEBSEARCH._fetch_with_retry("tavily", req))
        rows = [json.loads(line) for line in (self.root / "web-spend.jsonl").read_text().splitlines()]
        self.assertEqual([row["http_status"] for row in rows], [200, 432])
        self.assertIsNotNone(WEBSEARCH._quota_until("tavily"))


if __name__ == "__main__":
    unittest.main()
