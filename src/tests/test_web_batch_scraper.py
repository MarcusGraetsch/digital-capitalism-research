"""Tests for researchclaw.web.batch_scraper — BatchScraper.

Focus: the parts that decide whether a scraped page counts as success.
The scraper must never report a page as saved when no real content was
extracted, and it must stay polite towards the target host.
"""

from __future__ import annotations

import asyncio
from urllib.robotparser import RobotFileParser

from researchclaw.web.batch_scraper import (
    BatchScraper,
    ExtractResult,
    FetchResult,
    ScrapeStats,
    _domain_of,
    _extract_title,
    _is_challenge_page,
    _parse_retry_after,
    markdown_to_frontmatter_body,
)


# ---------------------------------------------------------------------------
# ExtractResult
# ---------------------------------------------------------------------------


class TestExtractResult:
    def test_success_requires_markdown_and_words(self):
        r = ExtractResult(url="u", markdown="hello", word_count=5)
        assert r.success

    def test_no_markdown_is_not_success(self):
        r = ExtractResult(url="u", markdown="", word_count=0)
        assert not r.success

    def test_zero_words_is_not_success(self):
        r = ExtractResult(url="u", markdown="   ", word_count=0)
        assert not r.success

    def test_status_success(self):
        r = ExtractResult(url="u", markdown="x", word_count=3)
        assert r.content_status == "success"

    def test_status_http_404_not_too_short(self):
        r = ExtractResult(url="u", status_code=404, error="HTTP 404")
        assert r.content_status == "http_404"

    def test_status_http_429(self):
        r = ExtractResult(url="u", status_code=429, error="HTTP 429")
        assert r.content_status == "http_429"

    def test_status_http_503(self):
        r = ExtractResult(url="u", status_code=503, error="HTTP 503")
        assert r.content_status == "http_503"

    def test_status_paywall_on_403(self):
        r = ExtractResult(url="u", status_code=403, error="HTTP 403")
        assert r.content_status == "paywall"

    def test_status_robots_blocked(self):
        r = ExtractResult(url="u", error="robots.txt disallows this path")
        assert r.content_status == "blocked"

    def test_status_too_short_when_200_but_no_content(self):
        r = ExtractResult(url="u", status_code=200, error="content too short")
        assert r.content_status == "too_short"

    def test_status_blocked_for_bot_challenge(self):
        r = ExtractResult(url="u", status_code=200, error="bot challenge / javascript wall")
        assert r.content_status == "blocked"

    def test_status_blocked_for_challenge_on_429(self):
        r = ExtractResult(url="u", status_code=429, error="bot challenge / javascript wall")
        assert r.content_status == "blocked"

    def test_status_dns_gone_for_nonexistent_host(self):
        r = ExtractResult(url="u", error="ConnectError: [Errno -2] Name or service not known")
        assert r.content_status == "dns_gone"

    def test_status_error_for_timeout(self):
        r = ExtractResult(url="u", error="ReadTimeout: The read operation timed out")
        assert r.content_status == "error"

    def test_status_ip_blocked_for_reachability_breaker(self):
        r = ExtractResult(
            url="u",
            error="fail breaker open: domain unreachable (timeouts/connection errors)",
        )
        assert r.content_status == "ip_blocked"

    def test_status_ip_blocked_for_breaker_tripping_error(self):
        r = ExtractResult(
            url="u",
            error=(
                "fail breaker open: domain unreachable (timeouts/connection errors) "
                "— ReadTimeout: The read operation timed out"
            ),
        )
        assert r.content_status == "ip_blocked"

    def test_status_ip_blocked_for_refused_connection(self):
        r = ExtractResult(
            url="u",
            error="RemoteProtocolError: Server disconnected without sending a response.",
        )
        assert r.content_status == "ip_blocked"


# ---------------------------------------------------------------------------
# ScrapeStats
# ---------------------------------------------------------------------------


class TestChallengeDetection:
    """A JS wall answers with HTTP 200 and a tiny placeholder body.

    Classifying it as ``too_short`` keeps it in the candidate set of every
    future run, so the crawl re-fetches a page it can never extract.
    """

    def test_detects_javascript_wall(self):
        html = (
            "<html><body><div>Please enable JavaScript to continue using "
            "this application.</div></body></html>"
        )
        assert _is_challenge_page(html)

    def test_detects_verification_wall(self):
        assert _is_challenge_page("<html><body>Verify you are human</body></html>")

    def test_ignores_normal_article(self):
        html = "<html><body><article>" + ("text " * 100) + "</article></body></html>"
        assert not _is_challenge_page(html)

    def test_ignores_empty_html(self):
        assert not _is_challenge_page("")

    def test_detects_vercel_security_checkpoint(self):
        html = "<html><head><title>Vercel Security Checkpoint</title></head><body></body></html>"
        assert _is_challenge_page(html)

    def test_extract_classifies_challenge_as_blocked(self):
        scraper = BatchScraper()
        html = (
            "<html><head><title>x</title></head><body><div>Please enable "
            "JavaScript to continue using this application.</div></body></html>"
        )
        res = scraper._extract(html, "https://example.org/a")
        assert not res.success
        assert res.content_status == "blocked"

    def test_extract_still_reports_too_short_for_short_article(self):
        scraper = BatchScraper()
        html = "<html><body><article>short teaser</article></body></html>"
        res = scraper._extract(html, "https://example.org/a")
        assert res.content_status == "too_short"


class TestChallengeOn429:
    """A bot challenge answered with 429 must not be retried as a rate limit."""

    def test_challenge_429_is_not_retried(self, monkeypatch):
        scraper = BatchScraper(max_retries=3)
        calls = {"n": 0}

        async def fake_fetch(url):
            calls["n"] += 1
            return FetchResult(
                url=url,
                status_code=429,
                html="<html><head><title>Vercel Security Checkpoint</title></head><body></body></html>",
                error="HTTP 429",
            )

        monkeypatch.setattr(scraper, "_fetch", fake_fetch)

        async def allow(url):
            return True

        monkeypatch.setattr(scraper, "_robots_allows", allow)
        res = asyncio.run(scraper.scrape("https://example.org/a"))
        assert res.content_status == "blocked"
        assert calls["n"] == 1


class TestScrapeStats:
    def test_counts_success_and_failure(self):
        stats = ScrapeStats()
        stats.record(ExtractResult(url="a", markdown="x", word_count=3))
        stats.record(ExtractResult(url="b", status_code=404, error="HTTP 404"))
        assert stats.total == 2
        assert stats.succeeded == 1
        assert stats.failed == 1

    def test_success_rate(self):
        stats = ScrapeStats()
        stats.record(ExtractResult(url="a", markdown="x", word_count=3))
        stats.record(ExtractResult(url="b", status_code=404))
        assert stats.success_rate == 0.5

    def test_empty_stats_zero_rate(self):
        assert ScrapeStats().success_rate == 0.0

    def test_by_status_counts(self):
        stats = ScrapeStats()
        stats.record(ExtractResult(url="a", status_code=404))
        stats.record(ExtractResult(url="b", status_code=404))
        stats.record(ExtractResult(url="c", markdown="x", word_count=3))
        assert stats.by_status["http_404"] == 2
        assert stats.by_status["success"] == 1

    def test_errors_recorded_only_for_failures(self):
        stats = ScrapeStats()
        stats.record(ExtractResult(url="ok", markdown="x", word_count=3))
        stats.record(ExtractResult(url="bad", status_code=500, error="boom"))
        assert "bad" in stats.errors
        assert "ok" not in stats.errors

    def test_summary_mentions_counts(self):
        stats = ScrapeStats()
        stats.record(ExtractResult(url="a", markdown="x", word_count=3))
        assert "1/1" in stats.summary()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_domain_of(self):
        assert _domain_of("https://www.example.com/a/b") == "www.example.com"

    def test_domain_of_lowercases(self):
        assert _domain_of("https://Example.COM/x") == "example.com"

    def test_extract_title_from_title_tag(self):
        html = "<html><head><title>Hello</title></head><body></body></html>"
        assert _extract_title(html) == "Hello"

    def test_extract_title_prefers_og_title(self):
        html = (
            "<html><head><title>T</title>"
            "<meta property='og:title' content='OG'></head></html>"
        )
        assert _extract_title(html) == "OG"

    def test_extract_title_handles_broken_html(self):
        assert _extract_title("<<<not html") == ""

    def test_markdown_to_frontmatter_body_strips_frontmatter(self):
        md = "---\nkey: val\n---\n\n# Title\n\nBody"
        body = markdown_to_frontmatter_body(md)
        assert body.startswith("# Title")
        assert "key: val" not in body

    def test_markdown_to_frontmatter_body_keeps_plain_text(self):
        assert markdown_to_frontmatter_body("# Title") == "# Title"


# ---------------------------------------------------------------------------
# BatchScraper behaviour
# ---------------------------------------------------------------------------


class TestBatchScraper:
    def test_per_domain_semaphore_is_reused(self):
        s = BatchScraper()
        a = s._domain_semaphore("example.com")
        b = s._domain_semaphore("example.com")
        assert a is b

    def test_per_domain_semaphore_differs_per_domain(self):
        s = BatchScraper()
        assert s._domain_semaphore("a.com") is not s._domain_semaphore("b.com")

    def test_extract_returns_markdown(self):
        html = (
            "<html><head><title>T</title></head><body><article>"
            + "<p>" + ("Ein Absatz mit Inhalt. " * 30) + "</p>"
            + "</article></body></html>"
        )
        s = BatchScraper()
        res = s._extract(html, "https://example.com/a")
        assert res.success
        assert res.word_count > 10
        assert res.title == "T"

    def test_extract_fails_on_empty_body(self):
        s = BatchScraper()
        res = s._extract("<html><body></body></html>", "https://example.com/a")
        assert not res.success
        assert res.error

    def test_extract_handles_malformed_html(self):
        s = BatchScraper()
        res = s._extract("<<<broken", "https://example.com/a")
        assert not res.success

    def test_scrape_many_preserves_order(self, monkeypatch):
        s = BatchScraper()
        urls = [f"https://example.com/{i}" for i in range(5)]

        async def fake_fetch(url):
            await asyncio.sleep(0.01)
            idx = int(url.rsplit("/", 1)[1])
            return FetchResult(url=url, status_code=200, html="<p>x</p>")

        monkeypatch.setattr(s, "_fetch", fake_fetch)
        results = asyncio.run(s.scrape_many(urls))
        assert [r.url for r in results] == urls

    def test_scrape_many_reports_failures_without_raising(self, monkeypatch):
        s = BatchScraper()

        async def fake_fetch(url):
            raise RuntimeError("network down")

        monkeypatch.setattr(s, "_fetch", fake_fetch)
        results = asyncio.run(s.scrape_many(["https://example.com/a"]))
        assert len(results) == 1
        assert not results[0].success
        assert "RuntimeError" in results[0].error

    def test_scrape_blocks_when_robots_disallows(self, monkeypatch):
        s = BatchScraper(respect_robots=True)

        async def fake_robots(url):
            return False

        monkeypatch.setattr(s, "_robots_allows", fake_robots)
        res = asyncio.run(s.scrape("https://example.com/private"))
        assert not res.success
        assert "robots" in res.error
        assert res.content_status == "blocked"

    def test_scrape_reports_http_error_status(self, monkeypatch):
        s = BatchScraper(respect_robots=False)

        async def fake_fetch(url):
            return FetchResult(url=url, status_code=404, error="HTTP 404")

        monkeypatch.setattr(s, "_fetch", fake_fetch)
        res = asyncio.run(s.scrape("https://example.com/missing"))
        assert res.status_code == 404
        assert res.content_status == "http_404"


# ---------------------------------------------------------------------------
# Rate limiting (HTTP 429)
# ---------------------------------------------------------------------------


class TestRetryAfter:
    def test_parses_seconds(self):
        assert _parse_retry_after("120") == 120.0

    def test_parses_float(self):
        assert _parse_retry_after("2.5") == 2.5

    def test_none_when_missing(self):
        assert _parse_retry_after(None) is None

    def test_none_when_not_numeric(self):
        assert _parse_retry_after("not a date at all") is None

    def test_parses_http_date(self):
        """nginx in front of labournet.de sends the date form."""
        from datetime import datetime, timedelta, timezone

        when = datetime.now(timezone.utc) + timedelta(seconds=90)
        parsed = _parse_retry_after(when.strftime("%a, %d %b %Y %H:%M:%S +0000"))
        assert parsed is not None
        assert 60 <= parsed <= 120

    def test_http_date_in_past_returns_zero(self):
        assert _parse_retry_after("Mon, 09 Nov 2020 15:24:38 +0000") == 0.0

    def test_http_date_is_capped(self):
        assert _parse_retry_after("Wed, 21 Oct 2099 07:28:00 GMT") == 900.0

    def test_none_when_negative(self):
        assert _parse_retry_after("-5") is None

    def test_capped_at_max_backoff(self):
        assert _parse_retry_after("9999") == 900.0


class TestRateLimiting:
    def test_429_sets_cooldown_and_widens_spacing(self):
        s = BatchScraper(per_domain_delay=1.0)
        s._note_throttled("example.com", 10.0)
        assert s._domain_cooldown["example.com"] > 0
        assert s._domain_adaptive_delay["example.com"] == 2.0

    def test_repeated_throttling_widens_further(self):
        s = BatchScraper(per_domain_delay=1.0)
        s._note_throttled("example.com", 10.0)
        s._note_throttled("example.com", 10.0)
        assert s._domain_adaptive_delay["example.com"] == 4.0

    def test_adaptive_delay_is_capped(self):
        s = BatchScraper(per_domain_delay=1.0)
        for _ in range(20):
            s._note_throttled("example.com", 5.0)
        assert s._domain_adaptive_delay["example.com"] == 30.0

    def test_success_relaxes_spacing_back(self):
        s = BatchScraper(per_domain_delay=1.0)
        s._note_throttled("example.com", 5.0)
        s._note_success("example.com")
        assert s._domain_adaptive_delay.get("example.com", 1.0) == 1.0

    def test_success_without_throttle_is_noop(self):
        s = BatchScraper(per_domain_delay=1.0)
        s._note_success("example.com")
        assert "example.com" not in s._domain_adaptive_delay

    def test_429_retries_and_eventually_succeeds(self, monkeypatch):
        s = BatchScraper(respect_robots=False, max_retries=2, per_domain_delay=0.0)
        calls = {"n": 0}

        async def fake_fetch_once(url):
            calls["n"] += 1
            if calls["n"] == 1:
                return FetchResult(
                    url=url, status_code=429, error="HTTP 429", retry_after=0.01
                )
            return FetchResult(url=url, status_code=200, html="<p>x</p>")

        monkeypatch.setattr(s, "_fetch_once", fake_fetch_once)
        res = asyncio.run(s.scrape("https://example.com/a"))
        assert res.status_code == 200
        assert calls["n"] == 2

    def test_429_honours_retry_after(self, monkeypatch):
        s = BatchScraper(respect_robots=False, max_retries=1, per_domain_delay=0.0)
        waited = []

        async def fake_sleep(delay):
            waited.append(delay)

        async def always_429(url):
            return FetchResult(url=url, status_code=429, error="HTTP 429", retry_after=7.5)

        monkeypatch.setattr(s, "_fetch_once", always_429)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        res = asyncio.run(s.scrape("https://example.com/a"))
        assert res.status_code == 429
        assert 7.5 in waited

    def test_429_is_not_terminal(self):
        r = ExtractResult(url="u", status_code=429, error="HTTP 429")
        assert r.content_status == "http_429"
        assert r.content_status not in ("paywall", "blocked", "http_410")


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


class TestCircuitBreaker:
    def test_breaker_opens_after_max_strikes(self):
        s = BatchScraper(max_429_strikes=3)
        for _ in range(3):
            s._note_throttled("example.com", 5.0)
        assert s._breaker_open("example.com")

    def test_breaker_stays_closed_below_threshold(self):
        s = BatchScraper(max_429_strikes=3)
        s._note_throttled("example.com", 5.0)
        s._note_throttled("example.com", 5.0)
        assert not s._breaker_open("example.com")

    def test_success_resets_strikes(self):
        s = BatchScraper(max_429_strikes=3)
        s._note_throttled("example.com", 5.0)
        s._note_throttled("example.com", 5.0)
        s._note_success("example.com")
        s._note_throttled("example.com", 5.0)
        assert not s._breaker_open("example.com")

    def test_breaker_expires_after_cooldown(self):
        s = BatchScraper(max_429_strikes=1, breaker_cooldown=0.01)
        s._note_throttled("example.com", 0.0)
        assert s._breaker_open("example.com")
        import time

        time.sleep(0.02)
        assert not s._breaker_open("example.com")

    def test_breaker_never_shorter_than_server_asked(self):
        """The server's Retry-After is the deadline — the breaker must not
        expire earlier, or we request the domain again while it is still
        blocking us."""
        s = BatchScraper(max_429_strikes=1, breaker_cooldown=300.0)
        s._note_throttled("example.com", 900.0)
        assert s._breaker_open("example.com")
        assert s._domain_breaker["example.com"] > 600.0

    def test_breaker_skips_url_without_request(self, monkeypatch):
        s = BatchScraper(max_429_strikes=1, respect_robots=False)

        async def fail(url):
            raise AssertionError("must not send a request while breaker is open")

        monkeypatch.setattr(s, "_fetch_once", fail)
        s._note_throttled("example.com", 5.0)
        res = asyncio.run(s.scrape("https://example.com/a"))
        assert not res.success
        assert "circuit breaker" in res.error
        assert res.content_status == "http_429"

    def test_breaker_checked_per_attempt_not_only_per_url(self, monkeypatch):
        """All URLs of a chunk enter the queue at once — the breaker must be
        evaluated inside the request path, not once when the URL is queued."""
        s = BatchScraper(max_429_strikes=1, respect_robots=False, max_retries=0)
        calls = []

        async def always_429(url):
            calls.append(url)
            return FetchResult(url=url, status_code=429, error="HTTP 429")

        monkeypatch.setattr(s, "_fetch_once", always_429)
        results = asyncio.run(
            s.scrape_many([f"https://example.com/{i}" for i in range(5)])
        )
        # First request trips the breaker, the remaining four must not be sent.
        assert len(calls) == 1
        assert sum("circuit breaker" in r.error for r in results) == 4

    def test_breaker_is_per_domain(self):
        s = BatchScraper(max_429_strikes=1)
        s._note_throttled("example.com", 5.0)
        assert s._breaker_open("example.com")
        assert not s._breaker_open("other.com")


# ---------------------------------------------------------------------------
# Crawl-Delay (robots.txt)
# ---------------------------------------------------------------------------


class TestCrawlDelay:
    def test_crawl_delay_is_remembered_from_robots(self):
        s = BatchScraper()
        parser = RobotFileParser()
        parser.parse(["User-agent: *", "Crawl-delay: 20"])
        s._remember_crawl_delay("example.com", parser)
        assert s._domain_crawl_delay["example.com"] == 20.0

    def test_crawl_delay_falls_back_to_wildcard(self):
        s = BatchScraper(user_agent="ResearchClaw/0.5")
        parser = RobotFileParser()
        parser.parse(["User-agent: *", "Crawl-delay: 7"])
        s._remember_crawl_delay("example.com", parser)
        assert s._domain_crawl_delay["example.com"] == 7.0

    def test_no_crawl_delay_means_no_entry(self):
        s = BatchScraper()
        parser = RobotFileParser()
        parser.parse(["User-agent: *", "Disallow: /wp-admin"])
        s._remember_crawl_delay("example.com", parser)
        assert "example.com" not in s._domain_crawl_delay

    def test_crawl_delay_can_be_disabled(self):
        s = BatchScraper(respect_crawl_delay=False)
        parser = RobotFileParser()
        parser.parse(["User-agent: *", "Crawl-delay: 20"])
        s._remember_crawl_delay("example.com", parser)
        assert "example.com" not in s._domain_crawl_delay

    def test_crawl_delay_raises_spacing(self, monkeypatch):
        """A 20s Crawl-Delay must win over a 1.5s per-domain delay."""
        import time

        s = BatchScraper(per_domain_delay=1.5)
        s._domain_crawl_delay["example.com"] = 20.0
        # Soeben angefragt -> die Wartezeit ist der Abstand zur letzten Anfrage.
        s._domain_last["example.com"] = time.monotonic()
        waited = []

        async def fake_sleep(delay):
            waited.append(delay)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        asyncio.run(s._respect_domain_delay("example.com"))
        assert any(w > 10 for w in waited)


# ---------------------------------------------------------------------------
# Fail breaker (unreachable domains)
# ---------------------------------------------------------------------------


class TestFailBreaker:
    def test_timeout_is_not_retried(self, monkeypatch):
        """A timeout costs 25s. Retrying it three times blocks the chunk."""
        s = BatchScraper(respect_robots=False, max_retries=2, per_domain_delay=0.0)
        calls = []

        async def always_timeout(url):
            calls.append(url)
            return FetchResult(url=url, error="ReadTimeout: The read operation timed out")

        monkeypatch.setattr(s, "_fetch_once", always_timeout)
        res = asyncio.run(s.scrape("https://example.com/a"))
        assert len(calls) == 1
        assert res.content_status == "error"

    def test_fail_breaker_opens_after_max_strikes(self):
        s = BatchScraper(max_fail_strikes=3)
        for _ in range(3):
            s._note_failed("example.com")
        assert s._fail_breaker_open("example.com")

    def test_fail_breaker_stays_closed_below_threshold(self):
        s = BatchScraper(max_fail_strikes=3)
        s._note_failed("example.com")
        assert not s._fail_breaker_open("example.com")

    def test_success_resets_fail_strikes(self):
        s = BatchScraper(max_fail_strikes=3)
        s._note_failed("example.com")
        s._note_failed("example.com")
        s._note_success("example.com")
        s._note_failed("example.com")
        assert not s._fail_breaker_open("example.com")

    def test_fail_breaker_skips_remaining_urls(self, monkeypatch):
        s = BatchScraper(max_fail_strikes=1, respect_robots=False)
        calls = []

        async def always_timeout(url):
            calls.append(url)
            return FetchResult(url=url, error="ReadTimeout: timed out")

        monkeypatch.setattr(s, "_fetch_once", always_timeout)
        results = asyncio.run(
            s.scrape_many([f"https://example.com/{i}" for i in range(5)])
        )
        assert len(calls) == 1
        # All five URLs carry the domain verdict: the URL that tripped the
        # breaker included, plus the four the breaker skipped.
        assert sum("fail breaker" in r.error for r in results) == 5
        assert all(r.content_status == "ip_blocked" for r in results)

    def test_fail_breaker_is_per_domain(self):
        s = BatchScraper(max_fail_strikes=1)
        s._note_failed("example.com")
        assert s._fail_breaker_open("example.com")
        assert not s._fail_breaker_open("other.com")
