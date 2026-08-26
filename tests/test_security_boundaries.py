import copy
import io
import re
import smtplib
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from scripts.cloud_agent import (
    delivery_error_summary,
    enforce_showcase_boundary,
    load_config,
    parse_source_feed,
    validate_forecasts,
)
from scripts.dashboard_server import (
    DashboardHandler,
    fetch_source_updates,
    parse_feed,
    price_history,
    validate_dashboard_binding,
)
from scripts.public_http import (
    PublicHTTPError,
    _public_addresses,
    _read_bounded,
    fetch_public_https_bytes,
    safe_public_https_url,
)


ROOT = Path(__file__).resolve().parents[1]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, url):
        return None


class SecurityBoundaryTests(unittest.TestCase):
    def test_showcase_blocks_all_side_effecting_cloud_modes(self):
        config = copy.deepcopy(load_config())
        self.assertTrue(enforce_showcase_boundary(config, "check"))
        for mode in (
            "bootstrap",
            "premarket",
            "late-start",
            "postmarket",
            "source-refresh",
        ):
            with self.subTest(mode=mode), self.assertRaisesRegex(
                SystemExit, "Public showcase mode blocks"
            ):
                enforce_showcase_boundary(config, mode)

    def test_showcase_dashboard_never_uses_live_chart_or_source_fetch(self):
        with patch.dict(
            "os.environ",
            {
                "DASHBOARD_ENABLE_LIVE_INTRADAY_CHARTS": "1",
                "FINNHUB_API_KEY": "must-not-be-used",
            },
            clear=False,
        ), patch("scripts.dashboard_server.fetch_finnhub_candles") as live:
            history = price_history("AAPL", "2040-01-02", "2040-01-03")
        live.assert_not_called()
        self.assertEqual(history["provider"], "cached logged daily candles")

        with patch("scripts.dashboard_server.fetch_public_https_bytes") as fetch:
            with self.assertRaisesRegex(RuntimeError, "disables network source refresh"):
                fetch_source_updates()
        fetch.assert_not_called()

    def test_public_link_parser_accepts_https_and_rejects_active_schemes(self):
        self.assertEqual(
            safe_public_https_url("https://example.com/research?q=1#fragment"),
            "https://example.com/research?q=1",
        )
        for unsafe in (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "http://example.com/insecure",
            "https://user:password@example.com/private",
            "https://127.0.0.1/private",
            "https://localhost/private",
        ):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(safe_public_https_url(unsafe), "")

    def test_feed_parsers_make_unsafe_links_inert(self):
        feed = b"""<?xml version="1.0"?>
<rss><channel><item><title>Unsafe</title>
<link>javascript:alert(1)</link><description>Text</description>
</item></channel></rss>"""
        self.assertEqual(parse_source_feed(feed)[0]["url"], "")
        self.assertEqual(parse_feed(feed)[0]["url"], "")

    def test_private_or_loopback_feed_resolution_is_rejected(self):
        loopback = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with patch("scripts.public_http.socket.getaddrinfo", return_value=loopback):
            with self.assertRaises(PublicHTTPError):
                _public_addresses("feed.example", 443)

    def test_feed_response_read_is_bounded(self):
        class OversizedResponse:
            def getheader(self, _name):
                return None

            def read(self, amount):
                return b"x" * amount

        with self.assertRaises(PublicHTTPError):
            _read_bounded(OversizedResponse(), 16)

    def test_public_https_fetch_revalidates_redirects_and_keeps_valid_https(self):
        class FakeResponse:
            def __init__(self, status, payload=b"", location=None):
                self.status = status
                self.payload = payload
                self.location = location

            def getheader(self, name):
                if name == "Location":
                    return self.location
                if name == "Content-Length" and self.status == 200:
                    return str(len(self.payload))
                return None

            def read(self, amount):
                return self.payload[:amount]

        class FakeConnection:
            def __init__(self, response):
                self.response = response

            def request(self, *_args, **_kwargs):
                return None

            def getresponse(self):
                return self.response

            def close(self):
                return None

        responses = [
            FakeResponse(302, location="https://cdn.example.com/feed"),
            FakeResponse(200, payload=b"valid feed"),
        ]
        with patch(
            "scripts.public_http._public_addresses",
            return_value=["93.184.216.34"],
        ) as resolve, patch(
            "scripts.public_http._PinnedHTTPSConnection",
            side_effect=lambda *_args, **_kwargs: FakeConnection(responses.pop(0)),
        ):
            payload = fetch_public_https_bytes("https://example.com/feed")
        self.assertEqual(payload, b"valid feed")
        self.assertEqual(
            [call.args[0] for call in resolve.call_args_list],
            ["example.com", "cdn.example.com"],
        )

    def test_public_https_fetch_rejects_redirect_to_loopback(self):
        class RedirectResponse:
            status = 302

            def getheader(self, name):
                return "https://127.0.0.1/private" if name == "Location" else None

        class FakeConnection:
            def request(self, *_args, **_kwargs):
                return None

            def getresponse(self):
                return RedirectResponse()

            def close(self):
                return None

        with patch(
            "scripts.public_http._public_addresses",
            side_effect=[["93.184.216.34"], PublicHTTPError("non-public")],
        ), patch(
            "scripts.public_http._PinnedHTTPSConnection",
            return_value=FakeConnection(),
        ):
            with self.assertRaisesRegex(PublicHTTPError, "remain absolute public HTTPS"):
                fetch_public_https_bytes("https://example.com/feed")

    def test_dashboard_query_token_is_one_time_and_logs_are_redacted(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), DashboardHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        log = io.StringIO()
        with patch.dict(
            "os.environ",
            {
                "DASHBOARD_ACCESS_TOKEN": "test-secret-token",
                "DASHBOARD_TRUST_HTTPS_PROXY": "1",
            },
            clear=False,
        ), redirect_stderr(log):
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(NoRedirect())
            try:
                opener.open(f"{base}/?token=test-secret-token")
            except urllib.error.HTTPError as error:
                self.assertEqual(error.code, 303)
                self.assertEqual(error.headers["Location"], "/")
                cookie = error.headers["Set-Cookie"]
                self.assertIn("Secure", cookie)
            else:  # pragma: no cover - defensive assertion
                self.fail("Token bootstrap did not return a clean redirect")

            request = urllib.request.Request(
                f"{base}/",
                headers={"Cookie": cookie.split(";", 1)[0]},
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("script-src 'self'", response.headers["Content-Security-Policy"])

            for endpoint in ("/api/live-quotes", "/api/source-updates?refresh=1"):
                blocked = urllib.request.Request(
                    f"{base}{endpoint}",
                    headers={"Cookie": cookie.split(";", 1)[0]},
                )
                with self.subTest(endpoint=endpoint), self.assertRaises(
                    urllib.error.HTTPError
                ) as blocked_error:
                    urllib.request.urlopen(blocked)
                self.assertEqual(blocked_error.exception.code, 403)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        self.assertNotIn("test-secret-token", log.getvalue())

    def test_nonlocal_dashboard_requires_trusted_https_proxy_and_token(self):
        with self.assertRaises(SystemExit):
            validate_dashboard_binding("0.0.0.0", "token", False)
        with self.assertRaises(SystemExit):
            validate_dashboard_binding("0.0.0.0", "", True)
        with self.assertRaises(SystemExit):
            validate_dashboard_binding("127.0.0.1", "", True)
        validate_dashboard_binding("0.0.0.0", "token", True)
        validate_dashboard_binding("127.0.0.1", "token", True)
        validate_dashboard_binding("127.0.0.1", "", False)

    def test_final_allocation_rationale_uses_canonical_guardrailed_values(self):
        config = copy.deepcopy(load_config())
        config["portfolio"]["learning_probe"]["enabled"] = False
        forecasts = []
        for symbol in ("AAPL", "MSFT", "JPM", "XOM", "LLY"):
            forecasts.append(
                {
                    "symbol": symbol,
                    "direction": "LONG",
                    "confidence_pct": 65,
                    "allocation_pct": 5,
                    "data_quality_passed": True,
                    "evidence_beyond_gap": symbol != "XOM",
                    "allocation_rationale": (
                        "The 5% allocation acknowledges the setup without overcommitting."
                    ),
                    "thesis": (
                        "A 5% allocation should proceed."
                        if symbol == "XOM"
                        else "Synthetic test thesis."
                    ),
                }
            )
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=20,
            capital_before_gbp=100,
        )
        xom = next(item for item in validated if item["symbol"] == "XOM")
        self.assertFalse(xom["allocated"])
        self.assertEqual(xom["allocation_pct"], 0)
        self.assertIn("remains in cash", xom["allocation_rationale"])
        self.assertIn("model requested 5.0%", xom["allocation_rationale"].lower())
        self.assertNotIn("acknowledges the setup", xom["allocation_rationale"])
        self.assertNotIn("5%", xom["thesis"])
        self.assertIn("code-owned allocation rationale", xom["thesis"])
        aapl = next(item for item in validated if item["symbol"] == "AAPL")
        self.assertEqual(aapl["thesis"], "Synthetic test thesis.")

    def test_mail_error_summary_never_contains_configured_addresses(self):
        sender = "private-sender@example.com"
        recipient = "private-recipient@example.com"
        errors = (
            smtplib.SMTPSenderRefused(550, b"rejected", sender),
            smtplib.SMTPRecipientsRefused({recipient: (550, b"rejected")}),
        )
        for error in errors:
            summary = delivery_error_summary(error)
            self.assertNotIn(sender, summary)
            self.assertNotIn(recipient, summary)
            self.assertNotIn("rejected", summary)

    def test_workflows_pin_actions_and_scope_service_secrets(self):
        scheduled = (
            ROOT / "examples/private-operations/ai-investor.yml"
        ).read_text()
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertEqual(
            sorted(path.name for path in (ROOT / ".github/workflows").glob("*.yml")),
            ["ci.yml"],
        )
        for workflow in (scheduled, ci):
            references = re.findall(r"uses:\s+([^\s#]+)", workflow)
            self.assertTrue(references)
            self.assertTrue(
                all(re.search(r"@[0-9a-f]{40}$", reference) for reference in references)
            )
        job_env = scheduled.split("    steps:", 1)[0]
        self.assertNotIn("FINNHUB_API_KEY", job_env)
        self.assertNotIn("SMTP_APP_PASSWORD", job_env)
        self.assertIn("contents: read", scheduled)
        self.assertIn("contents: write", scheduled)
        self.assertIn("data/provider_requests.jsonl", scheduled)
        self.assertIn("github.event.repository.default_branch", scheduled)
        self.assertEqual(scheduled.count("if: ${{ false &&"), 2)
        self.assertNotIn("github.event.schedule", scheduled)
        self.assertIn("group: ai-investor-ledger", scheduled)
        self.assertIn("always() && steps.checkout.outcome == 'success'", scheduled)
        self.assertIn("name: provider-budget", scheduled)

    def test_dashboard_has_no_remote_script_or_query_propagation(self):
        index = (ROOT / "dashboard/index.html").read_text()
        app = (ROOT / "dashboard/app.js").read_text()
        self.assertNotIn("unpkg.com", index)
        self.assertNotIn("window.location.search", app)
        self.assertIn("Network fetching is disabled in this public showcase", app)
        self.assertIn("safeExternalUrl", app)


if __name__ == "__main__":
    unittest.main()
