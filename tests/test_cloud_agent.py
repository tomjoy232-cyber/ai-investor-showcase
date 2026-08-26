import json
import os
import io
import http.client
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from scripts.cloud_agent import (
    active_research_symbols,
    alphavantage_daily,
    alpha_vantage_requests_used,
    build_daily_review_html,
    build_candidate_prescreen,
    build_milestone_report,
    carried_capital,
    combine_openai_usage,
    compact_prompt_candidate,
    collect_histories,
    DEFAULT_OPENAI_MODEL,
    decision_review_due,
    discovery_symbols_for_date,
    finnhub_daily_candles,
    finnhub_expanded_symbols_for_date,
    confidence_bucket,
    extract_json,
    fetch_public_source_context,
    load_config,
    market_features,
    market_analyst_skill_text,
    markdownish_to_html,
    openai_usage,
    apply_managed_portfolio,
    parse_source_feed,
    position_signed_return,
    prompt_candidate_prescreen,
    prompt_weekend_source_context,
    quote_symbols_best_effort,
    quote_universe,
    request_json,
    score_forecast,
    source_forward_usefulness,
    source_intelligence_config,
    validate_forecasts,
    watchlist_allocations_allowed,
    win_loss_stats,
)
from scripts.dashboard_server import (
    active_shadow_positions,
    build_dashboard,
    build_decision_quality,
    build_source_usefulness,
    cached_price_history,
    configured_source_updates,
    main as dashboard_main,
    parse_feed,
)


SYNTHETIC_EPOCH = int(
    datetime(2040, 7, 10, 20, 0, tzinfo=timezone.utc).timestamp()
)


class CloudAgentTests(unittest.TestCase):
    def test_decision_quality_accepts_legacy_single_explanation_object(self):
        quality = build_decision_quality(
            [
                {
                    "market_date": "2040-07-10",
                    "outcomes": [
                        {
                            "symbol": "AAPL",
                            "direction": "LONG",
                            "hit": True,
                            "signed_return": 0.01,
                        }
                    ],
                    "research": {
                        "explanations": {
                            "symbol": "AAPL",
                            "forecast_direction": "LONG",
                            "primary_review_bucket": "legacy_single_object",
                            "causal_hypotheses": ["Synthetic legacy shape."],
                        }
                    },
                }
            ]
        )
        self.assertEqual(quality["buckets"][0]["name"], "legacy_single_object")
        self.assertEqual(quality["details"][0]["symbol"], "AAPL")

    def test_source_usefulness_accepts_legacy_source_id_strings(self):
        usefulness = build_source_usefulness(
            [{"market_date": "2040-07-10", "sources": ["source-a"]}],
            [],
        )
        self.assertEqual(usefulness["summary"]["trackedSources"], 1)
        self.assertEqual(usefulness["sources"][0]["title"], "source-a")

    def test_request_json_retries_remote_disconnect(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, *_args):
                return b'{"ok": true}'

        with patch(
            "scripts.cloud_agent.urllib.request.urlopen",
            side_effect=[
                http.client.RemoteDisconnected(
                    "Remote end closed connection without response"
                ),
                FakeResponse(),
            ],
        ) as urlopen, patch("scripts.cloud_agent.time.sleep", Mock()) as sleep:
            self.assertEqual(
                request_json("GET", "https://example.test/data", attempts=2),
                {"ok": True},
            )

        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_request_json_uses_retry_after_for_rate_limits(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, *_args):
                return b'{"ok": true}'

        rate_limit = urllib.error.HTTPError(
            "https://example.test/data",
            429,
            "Too Many Requests",
            {"Retry-After": "42"},
            io.BytesIO(b""),
        )
        with patch(
            "scripts.cloud_agent.urllib.request.urlopen",
            side_effect=[rate_limit, FakeResponse()],
        ) as urlopen, patch("scripts.cloud_agent.time.sleep", Mock()) as sleep:
            self.assertEqual(
                request_json("GET", "https://example.test/data", attempts=2),
                {"ok": True},
            )

        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(42)

    def test_extract_json_accepts_fenced_output(self):
        self.assertEqual(extract_json("```json\n{\"ok\":true}\n```"), {"ok": True})

    def test_market_analyst_skill_loads(self):
        skill = market_analyst_skill_text()
        self.assertIn("name: ai-investor-market-analyst", skill)
        self.assertIn("Timing discipline", skill)
        self.assertIn("Allocation workflow", skill)
        self.assertIn("Source intelligence workflow", skill)
        self.assertIn("daily_trade_thesis", skill)
        self.assertIn("multi_day_portfolio_thesis", skill)
        self.assertIn("same-day breadth confirmation", skill)

    def test_source_intelligence_config_loads(self):
        config = source_intelligence_config()
        self.assertGreaterEqual(len(config["sources"]), 10)
        self.assertLessEqual(len(config["sources"]), 20)
        self.assertIn("performance_policy", config)
        self.assertEqual(
            len({source["id"] for source in config["sources"]}),
            len(config["sources"]),
        )
        self.assertIn("copy-trading", config["use_policy"]["disallowed_uses"])
        scored = {
            source["id"]
            for source in config["sources"]
            if source.get("performance_tracking", {}).get(
                "published_stock_score_available"
            )
            or source.get("performance_tracking", {}).get(
                "published_win_rate_available"
            )
        }
        self.assertEqual(
            scored,
            {"example_scored_source_a", "example_scored_source_b"},
        )
        self.assertTrue(config["synthetic_template"])

    def test_source_feed_parser_normalizes_articles(self):
        xml = b"""<?xml version="1.0"?>
<rss><channel><item>
<title>Weekend Market Notes</title>
<link>https://example.com/weekend</link>
<pubDate>Sun, 12 Jul 2040 14:30:00 GMT</pubDate>
<description><![CDATA[<p>Rotation and breadth context.</p>]]></description>
</item></channel></rss>"""
        articles = parse_source_feed(xml)

        self.assertEqual(articles[0]["title"], "Weekend Market Notes")
        self.assertEqual(articles[0]["url"], "https://example.com/weekend")
        self.assertEqual(articles[0]["published_at"], "2040-07-12T14:30:00+00:00")
        self.assertEqual(articles[0]["summary"], "Rotation and breadth context.")

    def test_source_refresh_payload_is_public_context_not_picks(self):
        xml = b"""<?xml version="1.0"?>
<rss><channel><item>
<title>Sunday Trader Roundup</title>
<link>https://example.com/roundup</link>
<pubDate>Sun, 12 Jul 2040 16:00:00 GMT</pubDate>
<description>Fresh public context.</description>
</item></channel></rss>"""

        source_config = {
            "lookback_days": 7,
            "max_source_intelligence_articles_per_run": 3,
            "max_articles_per_source_per_run": 1,
            "sources": [
                {
                    "id": "tester",
                    "name": "Tester Source",
                    "url": "https://example.com",
                    "rss": "https://example.com/feed",
                    "source_type": "market_blog",
                    "trust_tier": "test",
                    "best_for": ["market regime"],
                }
            ],
        }
        with patch(
            "scripts.cloud_agent.source_intelligence_config",
            return_value=source_config,
        ), patch(
            "scripts.cloud_agent.fetch_public_https_bytes", return_value=xml
        ):
            payload = fetch_public_source_context(
                load_config(),
                now=datetime(2040, 7, 12, 18, 0, tzinfo=timezone.utc),
            )

        prompt_payload = prompt_weekend_source_context(payload)
        self.assertEqual(payload["run_id"], "source-refresh-2040-07-12")
        self.assertEqual(payload["article_count"], 1)
        self.assertIn("never copy-trade", payload["use_policy"])
        self.assertTrue(prompt_payload["available"])
        self.assertEqual(
            prompt_payload["articles"][0]["source_name"], "Tester Source"
        )

    def test_dashboard_builds_from_ledgers(self):
        dashboard = build_dashboard()
        self.assertGreaterEqual(dashboard["summary"]["completedSessions"], 1)
        self.assertIn("totalPnl", dashboard["summary"])
        self.assertIn("overallWinRate", dashboard["summary"])
        self.assertIn("allocatedWinRate", dashboard["summary"])
        self.assertIn("winRateEconomics", dashboard)
        self.assertTrue(dashboard["performance"])
        self.assertTrue(dashboard["dailyBreakdown"])
        self.assertIn("timeline", dashboard["learnings"])
        self.assertIn("benchmarkDiagnostics", dashboard)
        self.assertIn("managedPortfolio", dashboard)
        self.assertIn("watchlistImpact", dashboard)
        self.assertIn("readinessScore", dashboard)

    def test_dashboard_tracks_active_shadow_positions(self):
        reviews = [
            {
                "research": {
                    "shadow_position_actions": [
                        {"symbol": "AAPL", "action": "HOLD"},
                        {"symbol": "MSFT", "action": "REDUCE"},
                        {"symbol": "IWM", "action": "CLOSE"},
                    ]
                }
            }
        ]
        positions = active_shadow_positions(reviews)
        self.assertEqual([row["symbol"] for row in positions], ["AAPL", "MSFT"])

    def test_dashboard_includes_source_intelligence_sources(self):
        updates = configured_source_updates()
        self.assertGreaterEqual(len(updates["sources"]), 10)
        self.assertTrue(any(source["rss"] for source in updates["sources"]))
        self.assertIn("latestArticles", updates)

    def test_candidate_prescreen_ranks_existing_universe_without_ai(self):
        config = load_config()
        features = [
            {
                "symbol": "SPY",
                "sector": "Broad market",
                "universe_scope": "core_universe",
                "previous_close": 100.0,
                "latest_price": 100.5,
                "quote_timestamp": SYNTHETIC_EPOCH,
                "return_5d_pct": 1.0,
                "return_20d_pct": 2.0,
                "return_60d_pct": 4.0,
                "intraday_vol_20d_pct": 0.8,
                "alpha_vantage_history_sessions": 100,
                "history_last_date": "2040-07-07",
            },
            {
                "symbol": "JPM",
                "sector": "Financials",
                "universe_scope": "core_universe",
                "previous_close": 100.0,
                "latest_price": 101.0,
                "quote_timestamp": SYNTHETIC_EPOCH,
                "return_5d_pct": 3.0,
                "return_20d_pct": 8.0,
                "return_60d_pct": 12.0,
                "intraday_vol_20d_pct": 0.9,
                "alpha_vantage_history_sessions": 100,
                "history_last_date": "2040-07-07",
            },
            {
                "symbol": "NVDA",
                "sector": "Technology",
                "universe_scope": "core_universe",
                "previous_close": 100.0,
                "latest_price": 98.0,
                "quote_timestamp": SYNTHETIC_EPOCH,
                "return_5d_pct": -4.0,
                "return_20d_pct": -9.0,
                "return_60d_pct": -12.0,
                "intraday_vol_20d_pct": 3.0,
                "alpha_vantage_history_sessions": 100,
                "history_last_date": "2040-07-07",
            },
        ]
        learning_state = {
            "by_symbol": {
                "JPM": {
                    "forecasts": 20,
                    "hit_rate": 0.6,
                    "mean_signed_return": 0.004,
                }
            },
            "by_sector": {},
            "by_direction": {
                "LONG": {
                    "forecasts": 20,
                    "hit_rate": 0.55,
                    "mean_signed_return": 0.002,
                }
            },
        }
        scorecard = build_candidate_prescreen(
            config,
            features,
            learning_state,
            source_intelligence_config(),
        )
        self.assertTrue(scorecard["enabled"])
        self.assertEqual(scorecard["top_candidates"][0]["symbol"], "JPM")
        self.assertIn(
            scorecard["top_candidates"][0]["preferred_direction"], ("LONG", "SHORT")
        )
        self.assertIn("direction_scores", scorecard["top_candidates"][0])
        self.assertIn("scored_source_matches", scorecard["top_candidates"][0])
        self.assertIn("technical_agreement", scorecard["top_candidates"][0])
        self.assertIn("source_signal_quality", scorecard["top_candidates"][0])

    def test_market_features_labels_prior_session_quote_context(self):
        config = load_config()
        rows = [
            {
                "date": f"2040-05-{day:02d}",
                "open": 100.0,
                "close": 100.0 + day,
            }
            for day in range(1, 29)
        ] + [
            {
                "date": f"2040-06-{day:02d}",
                "open": 128.0,
                "close": 128.0 + day,
            }
            for day in range(1, 29)
        ] + [
            {
                "date": f"2040-07-{day:02d}",
                "open": 156.0,
                "close": 156.0 + day,
            }
            for day in range(1, 11)
        ]
        features = market_features(
            config,
            {"SPY": {"pc": 100.0, "c": 101.0, "o": 100.5, "t": SYNTHETIC_EPOCH}},
            {"SPY": rows},
            market_date="2040-07-13",
        )

        self.assertEqual(features[0]["quote_session_date"], "2040-07-10")
        self.assertFalse(features[0]["quote_is_current_session"])
        self.assertEqual(features[0]["quote_freshness"], "prior_session_context")
        self.assertAlmostEqual(features[0]["quote_change_pct"], 1.0)

    def test_prior_session_quotes_are_not_scored_as_same_day_gap(self):
        config = load_config()
        features = [
            {
                "symbol": "SPY",
                "sector": "Broad market",
                "universe_scope": "core_universe",
                "previous_close": 100.0,
                "latest_price": 101.0,
                "quote_is_current_session": False,
                "quote_freshness": "prior_session_context",
                "quote_session_date": "2040-07-10",
                "quote_change_pct": 1.0,
                "quote_observed_at": "2040-07-10T20:00:00+00:00",
                "return_5d_pct": 1.0,
                "return_20d_pct": 2.0,
                "return_60d_pct": 4.0,
                "intraday_vol_20d_pct": 0.8,
                "alpha_vantage_history_sessions": 100,
                "history_last_date": "2040-07-10",
            },
            {
                "symbol": "NVDA",
                "sector": "Technology",
                "universe_scope": "core_universe",
                "previous_close": 200.0,
                "latest_price": 210.0,
                "quote_is_current_session": False,
                "quote_freshness": "prior_session_context",
                "quote_session_date": "2040-07-10",
                "quote_change_pct": 5.0,
                "quote_observed_at": "2040-07-10T20:00:00+00:00",
                "return_5d_pct": 4.0,
                "return_20d_pct": 8.0,
                "return_60d_pct": 12.0,
                "intraday_vol_20d_pct": 1.4,
                "alpha_vantage_history_sessions": 100,
                "history_last_date": "2040-07-10",
            },
        ]
        scorecard = build_candidate_prescreen(
            config,
            features,
            {"by_symbol": {}, "by_sector": {}, "by_direction": {}},
            source_intelligence_config(),
        )
        nvda = next(
            item for item in scorecard["all_candidates"] if item["symbol"] == "NVDA"
        )
        compact = compact_prompt_candidate(nvda)

        self.assertIsNone(nvda["quote_context"]["gap_pct"])
        self.assertEqual(nvda["quote_context"]["quote_change_pct"], 5.0)
        self.assertEqual(
            nvda["direction_scores"]["LONG"]["components"]["gap_context"], 50.0
        )
        self.assertIn(
            "Finnhub quote is prior-session context; do not treat as same-day gap",
            nvda["caution_flags"],
        )
        self.assertEqual(
            compact["quote_context"]["quote_freshness"], "prior_session_context"
        )

    def test_quote_universe_rounds_required_coverage_up(self):
        config = load_config()

        def fake_quote(symbol):
            if symbol == config["universe"][-1]:
                raise RuntimeError("missing quote")
            return {"c": 100.0, "o": 99.0, "pc": 98.0, "t": SYNTHETIC_EPOCH}

        with patch("scripts.cloud_agent.quote", side_effect=fake_quote):
            with self.assertRaisesRegex(RuntimeError, "10 required"):
                quote_universe(config, config["universe"], min_coverage=0.95)

    def test_optional_finnhub_quotes_are_best_effort(self):
        config = load_config()

        def fake_quote(symbol):
            if symbol == "BAD":
                raise RuntimeError("missing quote")
            return {"c": 100.0, "o": 99.0, "pc": 98.0, "t": SYNTHETIC_EPOCH}

        with patch("scripts.cloud_agent.quote", side_effect=fake_quote), patch(
            "scripts.cloud_agent.time.sleep", Mock()
        ):
            quotes = quote_symbols_best_effort(config, ["AAPL", "BAD", "MSFT"])

        self.assertEqual(set(quotes), {"AAPL", "MSFT"})

    def test_prompt_candidate_prescreen_removes_duplicate_heavy_fields(self):
        scorecard = {
            "enabled": True,
            "generated_at": "2040-07-10T12:00:00+00:00",
            "method": "deterministic_local_score_v1",
            "advisory_only": True,
            "max_symbols_for_deep_ai_reasoning": 30,
            "weights": {"multi_horizon_momentum": 1.0},
            "cost_control_note": "test",
            "all_candidates": [{"symbol": "AAPL"}],
            "top_candidates": [
                {
                    "symbol": "AAPL",
                    "sector": "Technology",
                    "universe_scope": "core_universe",
                    "preferred_direction": "LONG",
                    "prescreen_score": 70.0,
                    "suggested_bias": "deep_research_candidate",
                    "direction_scores": {"LONG": {"score": 70.0}},
                    "scored_source_matches": [
                        {"source_id": "danelfin", "backtest_or_live_note": "long text"}
                    ],
                    "source_signal_quality": {
                        "label": "useful_scored_source_support",
                        "horizon_alignment": "multi_day_hold_context",
                    },
                    "technical_agreement": {
                        "label": "high_agreement",
                        "aligned_components": ["momentum"],
                        "opposed_components": [],
                    },
                    "caution_flags": [],
                    "contradiction_flags": [],
                    "quote_context": {
                        "latest_price": 100.0,
                        "previous_close": 98.0,
                        "gap_pct": 2.04,
                        "quote_observed_at": "2040-07-10T13:25:00+00:00",
                    },
                    "history_context": {
                        "provider": "Alpha Vantage",
                        "return_5d_pct": 1.0,
                        "return_20d_pct": 2.0,
                        "return_60d_pct": 3.0,
                        "alpha_vantage_history_sessions": 100,
                        "finnhub_history_sessions": 0,
                    },
                }
            ],
        }

        prompt_scorecard = prompt_candidate_prescreen(scorecard)
        serialized = json.dumps(prompt_scorecard)

        self.assertNotIn("all_candidates", prompt_scorecard)
        self.assertNotIn("direction_scores", serialized)
        self.assertNotIn("backtest_or_live_note", serialized)
        self.assertEqual(prompt_scorecard["top_candidates"][0]["symbol"], "AAPL")
        self.assertEqual(
            prompt_scorecard["top_candidates"][0]["scored_source_ids"],
            ["danelfin"],
        )

    def test_opportunity_discovery_selects_priority_symbols(self):
        config = load_config()
        selected = discovery_symbols_for_date(config, "2040-07-10")
        self.assertEqual(selected[:3], ["TSLA", "META", "GOOGL"])
        self.assertEqual(len(selected), 5)
        self.assertEqual(
            config["opportunity_discovery"]["max_daily_watchlist_symbols"], 5
        )
        self.assertTrue(set(selected).isdisjoint(config["universe"]))

    def test_research_board_respects_provider_specific_limits(self):
        config = load_config()
        alpha_slice = discovery_symbols_for_date(config, "2040-07-10")
        board = active_research_symbols(config, "2040-07-10")
        self.assertEqual(len(config["universe"]), 10)
        self.assertEqual(len(alpha_slice), 5)
        self.assertEqual(len(board), 25)
        self.assertEqual(
            config["data_quality"]["alpha_vantage_daily_request_budget"], 15
        )

    def test_collect_histories_fails_closed_before_exceeding_alpha_budget(self):
        config = load_config()
        symbols = [f"TEST{index}" for index in range(16)]
        with patch("scripts.cloud_agent.alphavantage_daily") as alpha:
            with self.assertRaisesRegex(RuntimeError, "budget would be exceeded"):
                collect_histories(config, symbols)
        alpha.assert_not_called()

    def test_alpha_vantage_daily_never_retries_within_the_daily_budget(self):
        config = load_config()
        response = {
            "Time Series (Daily)": {
                "2040-07-10": {
                    "1. open": "100",
                    "2. high": "102",
                    "3. low": "99",
                    "4. close": "101",
                    "5. volume": "1000",
                }
            }
        }
        with patch("scripts.cloud_agent.env", return_value="test-key"), patch(
            "scripts.cloud_agent.reserve_alpha_vantage_request"
        ) as reserve, patch(
            "scripts.cloud_agent.request_json", return_value=response
        ) as request:
            bars = alphavantage_daily(
                "AAPL", config, request_date="2040-07-10"
            )
        self.assertEqual(bars[0]["close"], 101.0)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.kwargs["attempts"], 1)
        reserve.assert_called_once_with(config, "AAPL", "2040-07-10")

    def test_aborted_runs_share_a_durable_alpha_vantage_daily_budget(self):
        config = load_config()
        symbols = config["universe"] + discovery_symbols_for_date(
            config, "2040-07-10"
        )
        with TemporaryDirectory() as temporary_directory:
            journal = Path(temporary_directory) / "provider_requests.jsonl"
            with patch(
                "scripts.cloud_agent.ALPHA_VANTAGE_REQUESTS_PATH", journal
            ), patch(
                "scripts.cloud_agent.env", return_value="test-key"
            ), patch(
                "scripts.cloud_agent.request_json",
                side_effect=RuntimeError("synthetic provider failure"),
            ) as request, patch(
                "scripts.cloud_agent.time.sleep", Mock()
            ), patch("builtins.print"):
                self.assertEqual(
                    collect_histories(
                        config,
                        symbols,
                        request_date="2040-07-10",
                    ),
                    {},
                )
                self.assertEqual(
                    alpha_vantage_requests_used("2040-07-10"), 15
                )
                with self.assertRaisesRegex(
                    RuntimeError, "daily request budget would be exceeded"
                ):
                    collect_histories(
                        config,
                        symbols,
                        request_date="2040-07-10",
                    )
                self.assertEqual(request.call_count, 15)
            records = [
                json.loads(line)
                for line in journal.read_text().splitlines()
                if line.strip()
            ]
        self.assertEqual(len(records), 15)
        self.assertTrue(
            all(record["event"] == "reserved_attempt" for record in records)
        )
        self.assertTrue(
            all(
                datetime.fromisoformat(record["reserved_at"]).tzinfo is not None
                for record in records
            )
        )

    def test_finnhub_expanded_symbols_do_not_duplicate_alpha_slice(self):
        config = load_config()
        alpha_slice = discovery_symbols_for_date(config, "2040-07-10")
        expanded = finnhub_expanded_symbols_for_date(
            config, "2040-07-10", alpha_slice
        )
        self.assertEqual(
            len(expanded),
            config["finnhub_expanded_discovery"]["max_daily_symbols"],
        )
        self.assertTrue(set(expanded).isdisjoint(config["universe"]))
        self.assertTrue(set(expanded).isdisjoint(alpha_slice))

    def test_finnhub_daily_candles_normalizes_rows(self):
        response = {
            "s": "ok",
            "o": [10, 11],
            "h": [12, 13],
            "l": [9, 10],
            "c": [11, 12],
            "t": [SYNTHETIC_EPOCH - 86400, SYNTHETIC_EPOCH],
            "v": [1000, 1200],
        }
        with patch("scripts.cloud_agent.finnhub", return_value=response):
            rows = finnhub_daily_candles("AAPL", sessions=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], 12.0)
        self.assertEqual(rows[0]["provider"], "Finnhub stock/candle daily")

    def test_watchlist_forecasts_are_observe_only_during_warmup(self):
        config = load_config()
        discovery = ["TSLA"]
        forecasts = [
            {
                "symbol": "TSLA",
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 35,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            }
        ] + [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            }
            for symbol in ("AAPL", "MSFT", "JPM", "XOM")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=3,
            capital_before_gbp=100,
            allowed_symbols=set(config["universe"]) | set(discovery),
            discovery_symbols=discovery,
        )
        by_symbol = {item["symbol"]: item for item in validated}
        self.assertFalse(watchlist_allocations_allowed(config, completed=3))
        self.assertFalse(by_symbol["TSLA"]["allocated"])
        self.assertEqual(by_symbol["TSLA"]["allocation_pct"], 0)
        self.assertIn("observe-only", by_symbol["TSLA"]["allocation_block_reason"])

    def test_missing_provider_data_forces_cash(self):
        config = load_config()
        forecasts = [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "allocation_rationale": "test",
                "thesis": "test",
            }
            for symbol in ("AAPL", "MSFT", "JPM", "XOM", "LLY")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=20,
            capital_before_gbp=100,
            provider_valid_symbols={"MSFT", "JPM", "XOM", "LLY"},
        )
        by_symbol = {item["symbol"]: item for item in validated}
        self.assertFalse(by_symbol["AAPL"]["allocated"])
        self.assertFalse(by_symbol["AAPL"]["data_quality_passed"])
        self.assertFalse(by_symbol["AAPL"]["provider_data_quality_passed"])
        self.assertIn("Finnhub quote", by_symbol["AAPL"]["allocation_block_reason"])

    def test_forecast_thesis_fields_are_separated_and_backfilled(self):
        config = load_config()
        forecasts = [
            {
                "symbol": "IWM",
                "direction": "LONG",
                "confidence_pct": 58,
                "allocation_pct": 5,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "daily_trade_thesis": "Breadth confirms today's open-to-close setup.",
                "multi_day_portfolio_thesis": "Small caps may still work over several sessions.",
                "daily_invalidation_condition": "IWM underperforms SPY today.",
                "portfolio_invalidation_condition": "Multi-day breadth trend breaks.",
                "same_day_confirmation": "IWM is outperforming SPY at the cutoff.",
                "intended_holding_days": 180,
            }
        ] + [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "legacy thesis",
                "invalidation_condition": "legacy invalidation",
            }
            for symbol in ("AAPL", "MSFT", "JPM", "XOM")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=20,
            capital_before_gbp=100,
        )
        by_symbol = {item["symbol"]: item for item in validated}

        self.assertEqual(
            by_symbol["IWM"]["daily_trade_thesis"],
            "Breadth confirms today's open-to-close setup.",
        )
        self.assertEqual(
            by_symbol["IWM"]["multi_day_portfolio_thesis"],
            "Small caps may still work over several sessions.",
        )
        self.assertEqual(
            by_symbol["IWM"]["shadow_exit_conditions"],
            ["Multi-day breadth trend breaks."],
        )
        self.assertEqual(by_symbol["IWM"]["intended_holding_days"], 180)
        self.assertEqual(by_symbol["AAPL"]["daily_trade_thesis"], "legacy thesis")
        self.assertEqual(
            by_symbol["AAPL"]["multi_day_portfolio_thesis"], "legacy thesis"
        )

    def test_watchlist_allocations_can_open_after_threshold(self):
        config = load_config()
        threshold = config["opportunity_discovery"][
            "allow_watchlist_allocations_after_completed_sessions"
        ]
        forecasts = [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            }
            for symbol in ("TSLA", "AAPL", "MSFT", "JPM", "XOM")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=threshold,
            capital_before_gbp=100,
            allowed_symbols=set(config["universe"]) | {"TSLA"},
            discovery_symbols=["TSLA"],
        )
        by_symbol = {item["symbol"]: item for item in validated}
        self.assertTrue(watchlist_allocations_allowed(config, completed=threshold))
        self.assertTrue(by_symbol["TSLA"]["allocated"])
        self.assertEqual(by_symbol["TSLA"]["allocation_pct"], 10)

    def test_candidate_prescreen_marks_long_horizon_scores_as_hold_context(self):
        config = load_config()
        features = [
            {
                "symbol": "NVDA",
                "sector": "Technology",
                "previous_close": 100.0,
                "latest_price": 104.0,
                "quote_timestamp": SYNTHETIC_EPOCH,
                "return_5d_pct": 4.0,
                "return_20d_pct": 8.0,
                "return_60d_pct": 18.0,
                "intraday_vol_20d_pct": 2.0,
                "alpha_vantage_history_sessions": 100,
                "history_last_date": "2040-07-07",
            }
        ]
        source_config = {
            "sources": [
                {
                    "id": "danelfin",
                    "name": "Danelfin",
                    "source_type": "ai_stock_scoring_platform",
                    "best_for": ["AI", "semiconductors", "NVDA"],
                    "notes": "AI Score source",
                    "performance_tracking": {
                        "published_stock_score_available": True,
                        "published_win_rate_available": False,
                        "metric_names": ["AI Score"],
                        "metric_scope": "ticker-level",
                        "published_metric_confidence": "medium",
                        "preferred_horizon_sessions": 60,
                        "backtest_or_live_note": "three-month score",
                    },
                }
            ]
        }
        scorecard = build_candidate_prescreen(
            config,
            features,
            {"by_symbol": {}, "by_sector": {}, "by_direction": {}},
            source_config,
        )
        candidate = scorecard["top_candidates"][0]
        self.assertEqual(
            candidate["source_signal_quality"]["horizon_alignment"],
            "multi_day_hold_context",
        )
        self.assertTrue(
            any("multi-day" in flag for flag in candidate["contradiction_flags"])
        )

    def test_source_forward_usefulness_scores_used_sources(self):
        predictions = [
            {
                "market_date": "2040-07-08",
                "sources": [
                    {
                        "id": "tipranks",
                        "used_for": ["AAPL"],
                    }
                ],
            }
        ]
        reviews = [
            {
                "market_date": "2040-07-08",
                "outcomes": [
                    {
                        "symbol": "AAPL",
                        "hit": True,
                        "signed_return": 0.01,
                    }
                ],
            }
        ]
        leaderboard = source_forward_usefulness(predictions, reviews)
        self.assertEqual(leaderboard["tipranks"]["uses"], 1)
        self.assertEqual(leaderboard["tipranks"]["help_rate"], 1.0)

    def test_parse_rss_feed_article(self):
        feed = b"""<?xml version="1.0"?>
        <rss><channel><item>
          <title>Market breadth check</title>
          <link>https://example.com/breadth</link>
          <pubDate>Wed, 08 Jul 2040 12:00:00 GMT</pubDate>
          <description><![CDATA[<p>Useful context for today's tape.</p>]]></description>
        </item></channel></rss>"""
        articles = parse_feed(feed)
        self.assertEqual(articles[0]["title"], "Market breadth check")
        self.assertEqual(articles[0]["url"], "https://example.com/breadth")
        self.assertTrue(articles[0]["publishedAt"].endswith("+00:00"))

    def test_cached_price_history_uses_open_close_points(self):
        history = cached_price_history("AAPL", "2040-01-02", "2040-01-03")
        self.assertEqual(history["symbol"], "AAPL")
        self.assertGreaterEqual(len(history["points"]), 2)
        self.assertIn("cached logged daily", history["provider"])
        self.assertGreaterEqual(len(history["candles"]), 2)
        self.assertLessEqual(len(history["candles"]), 8)

    def test_price_history_defaults_to_cached_without_live_chart_flag(self):
        previous = os.environ.pop("DASHBOARD_ENABLE_LIVE_INTRADAY_CHARTS", None)
        try:
            from scripts.dashboard_server import price_history

            history = price_history("AAPL", "2040-01-02", "2040-01-03")
            self.assertIn("cached logged daily", history["provider"])
        finally:
            if previous is not None:
                os.environ["DASHBOARD_ENABLE_LIVE_INTRADAY_CHARTS"] = previous

    def test_dashboard_refuses_remote_bind_without_trusted_https_proxy(self):
        with patch.dict(
            os.environ,
            {
                "DASHBOARD_HOST": "0.0.0.0",
                "DASHBOARD_ACCESS_TOKEN": "test-token",
                "DASHBOARD_TRUST_HTTPS_PROXY": "",
            },
            clear=False,
        ):
            with self.assertRaises(SystemExit):
                dashboard_main()

    def test_short_scoring_probability(self):
        result = score_forecast(
            {"direction": "SHORT", "confidence_pct": 60, "allocated": True},
            -0.02,
        )
        self.assertTrue(result["hit"])
        self.assertAlmostEqual(result["signed_return"], 0.02)
        self.assertAlmostEqual(result["brier"], 0.16)

    def test_managed_portfolio_signed_returns(self):
        self.assertAlmostEqual(position_signed_return("LONG", 100, 110), 0.10)
        self.assertAlmostEqual(position_signed_return("SHORT", 100, 90), 0.10)
        self.assertAlmostEqual(position_signed_return("SHORT", 100, 110), -0.10)

    def test_win_loss_stats_reports_payoff(self):
        stats = win_loss_stats(
            [
                {"signed_return": 0.02, "allocated": True},
                {"signed_return": -0.01, "allocated": True},
                {"signed_return": 0.01, "allocated": False},
            ],
            allocated_only=True,
        )
        self.assertEqual(stats["wins"], 1)
        self.assertEqual(stats["losses"], 1)
        self.assertEqual(stats["forecasts"], 2)
        self.assertEqual(stats["win_rate"], 0.5)
        self.assertAlmostEqual(stats["average_winner_pct"], 2.0)
        self.assertAlmostEqual(stats["average_loser_pct"], -1.0)
        self.assertAlmostEqual(stats["payoff_ratio"], 2.0)

    def test_managed_portfolio_opens_reduces_and_closes(self):
        config = load_config()
        state = {
            "schema_version": 1,
            "mode": "managed_paper_portfolio",
            "base_currency": "GBP",
            "cash_gbp": 100.0,
            "realized_pnl_gbp": 0.0,
            "unrealized_pnl_gbp": 0.0,
            "equity_gbp": 100.0,
            "open_positions": [],
        }
        quotes = {
            "AAPL": {"o": 100.0, "c": 110.0, "t": SYNTHETIC_EPOCH},
            "MSFT": {"o": 100.0, "c": 90.0, "t": SYNTHETIC_EPOCH},
        }
        outcomes = [
            {
                "symbol": "AAPL",
                "direction": "LONG",
                "allocated": True,
                "notional_gbp": 20.0,
                "sector": "Technology",
                "paper_entry_price": 100.0,
                "intended_holding_days": 5,
                "thesis": "test",
                "daily_trade_thesis": "daily timing test",
                "multi_day_portfolio_thesis": "portfolio trend test",
                "invalidation_condition": "test",
                "daily_invalidation_condition": "daily timing broke",
                "portfolio_invalidation_condition": "portfolio trend broke",
                "same_day_confirmation": "confirmed",
            },
            {
                "symbol": "MSFT",
                "direction": "LONG",
                "allocated": True,
                "notional_gbp": 20.0,
                "sector": "Technology",
                "paper_entry_price": 100.0,
                "intended_holding_days": 5,
                "thesis": "test",
                "invalidation_condition": "test",
            },
        ]
        managed = apply_managed_portfolio(
            market_date="2040-07-08",
            prediction={},
            outcomes=outcomes,
            quotes=quotes,
            shadow_actions=[
                {"symbol": "AAPL", "action": "HOLD", "rationale": "still good"},
                {"symbol": "MSFT", "action": "CLOSE", "rationale": "broken"},
            ],
            config=config,
            state=state,
            persist=False,
        )
        self.assertTrue(managed["enabled"])
        self.assertEqual(managed["state_after"]["open_positions_count"], 1)
        self.assertAlmostEqual(managed["state_after"]["cash_gbp"], 78.0)
        self.assertAlmostEqual(managed["state_after"]["equity_gbp"], 100.0)
        open_position = managed["state_after"]["open_positions"][0]
        self.assertEqual(open_position["daily_trade_thesis"], "daily timing test")
        self.assertEqual(
            open_position["multi_day_portfolio_thesis"], "portfolio trend test"
        )
        self.assertEqual(
            open_position["portfolio_invalidation_condition"],
            "portfolio trend broke",
        )

        reduced = apply_managed_portfolio(
            market_date="2040-07-09",
            prediction={},
            outcomes=[],
            quotes={"AAPL": {"o": 110.0, "c": 120.0, "t": SYNTHETIC_EPOCH + 86400}},
            shadow_actions=[
                {"symbol": "AAPL", "action": "REDUCE", "rationale": "trim"}
            ],
            config=config,
            state={
                "schema_version": 1,
                "mode": "managed_paper_portfolio",
                "base_currency": "GBP",
                "cash_gbp": 78.0,
                "realized_pnl_gbp": -2.0,
                "unrealized_pnl_gbp": 2.0,
                "equity_gbp": 100.0,
                "open_positions": managed["state_after"]["open_positions"],
            },
            persist=False,
        )
        self.assertEqual(reduced["state_after"]["open_positions_count"], 1)
        self.assertAlmostEqual(reduced["state_after"]["cash_gbp"], 90.0)
        self.assertAlmostEqual(reduced["state_after"]["realized_pnl_gbp"], 0.0)

    def test_managed_portfolio_skips_already_applied_review(self):
        config = load_config()
        state = {
            "schema_version": 2,
            "mode": "managed_paper_portfolio",
            "base_currency": "GBP",
            "cash_gbp": 100.0,
            "realized_pnl_gbp": 0.0,
            "unrealized_pnl_gbp": 0.0,
            "equity_gbp": 100.0,
            "applied_review_ids": ["postmarket-2040-07-08"],
            "open_positions": [],
        }
        managed = apply_managed_portfolio(
            market_date="2040-07-08",
            prediction={},
            outcomes=[
                {
                    "symbol": "AAPL",
                    "direction": "LONG",
                    "allocated": True,
                    "notional_gbp": 20.0,
                    "sector": "Technology",
                    "paper_entry_price": 100.0,
                }
            ],
            quotes={"AAPL": {"o": 100.0, "c": 110.0, "t": SYNTHETIC_EPOCH}},
            shadow_actions=[{"symbol": "AAPL", "action": "HOLD"}],
            config=config,
            state=state,
            persist=False,
        )
        self.assertTrue(managed["already_applied"])
        self.assertEqual(managed["state_after"]["open_positions_count"], 0)
        self.assertEqual(managed["state_after"]["cash_gbp"], 100.0)

    def test_warmup_caps_confidence_and_keeps_cash(self):
        config = load_config()
        forecasts = []
        for rank, symbol in enumerate(("AAPL", "MSFT", "JPM", "XOM", "LLY"), 1):
            forecasts.append(
                {
                    "rank": rank,
                    "symbol": symbol,
                    "direction": "LONG",
                    "confidence_pct": 90,
                    "data_quality_passed": rank != 5,
                    "evidence_beyond_gap": rank != 4,
                    "thesis": "test",
                }
            )
        validated = validate_forecasts({"forecasts": forecasts}, config, completed=0)
        self.assertTrue(all(item["confidence_pct"] == 65 for item in validated))
        self.assertEqual(sum(item["allocated"] for item in validated), 3)
        self.assertEqual(sum(item["notional_gbp"] for item in validated), 60)

    def test_allocation_scales_with_compounded_balance(self):
        config = load_config()
        forecasts = [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 60,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            }
            for symbol in ("AAPL", "MSFT", "JPM", "XOM", "LLY")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts}, config, completed=20, notional_per_pick_gbp=22
        )
        self.assertEqual(sum(item["notional_gbp"] for item in validated), 110)
        self.assertTrue(
            all(item["intended_holding_days"] == 1 for item in validated)
        )

    def test_discretionary_allocation_is_guardrailed(self):
        config = load_config()
        forecasts = [
            {
                "symbol": "AAPL",
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 80,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            },
            {
                "symbol": "MSFT",
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 35,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            },
            {
                "symbol": "JPM",
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 30,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            },
            {
                "symbol": "XOM",
                "direction": "SHORT",
                "confidence_pct": 65,
                "allocation_pct": 4,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "thesis": "test",
            },
            {
                "symbol": "LLY",
                "direction": "LONG",
                "confidence_pct": 65,
                "allocation_pct": 20,
                "data_quality_passed": False,
                "evidence_beyond_gap": True,
                "thesis": "test",
            },
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts}, config, completed=20, capital_before_gbp=100
        )
        by_symbol = {item["symbol"]: item for item in validated}
        self.assertEqual(by_symbol["AAPL"]["allocation_pct"], 35)
        self.assertEqual(by_symbol["MSFT"]["allocation_pct"], 15)
        self.assertEqual(by_symbol["JPM"]["allocation_pct"], 30)
        self.assertFalse(by_symbol["XOM"]["allocated"])
        self.assertFalse(by_symbol["LLY"]["allocated"])
        self.assertEqual(sum(item["notional_gbp"] for item in validated), 80)

    def test_learning_probe_funds_small_core_positions_after_all_cash(self):
        config = load_config()
        forecasts = [
            {
                "symbol": symbol,
                "direction": direction,
                "confidence_pct": confidence,
                "allocation_pct": 0,
                "data_quality_passed": True,
                "evidence_beyond_gap": False,
                "allocation_rationale": "standard gate prefers cash",
                "thesis": "test",
            }
            for symbol, direction, confidence in (
                ("AAPL", "LONG", 54),
                ("JPM", "LONG", 53),
                ("SPY", "LONG", 52),
                ("NVDA", "LONG", 51),
                ("XOM", "LONG", 50),
            )
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=12,
            capital_before_gbp=100,
        )
        funded = [item for item in validated if item["allocated"]]
        self.assertEqual([item["symbol"] for item in funded], ["AAPL", "JPM"])
        self.assertTrue(all(item["learning_probe"] for item in funded))
        self.assertEqual(sum(item["allocation_pct"] for item in funded), 10)
        self.assertEqual(sum(item["notional_gbp"] for item in funded), 10)
        self.assertIn(
            "same-day evidence",
            funded[0]["standard_allocation_block_reason"],
        )
        self.assertIsNone(funded[0]["allocation_block_reason"])

    def test_learning_probe_does_not_bypass_provider_quality(self):
        config = load_config()
        forecasts = [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 54,
                "allocation_pct": 0,
                "data_quality_passed": True,
                "evidence_beyond_gap": False,
                "allocation_rationale": "test",
                "thesis": "test",
            }
            for symbol in ("AAPL", "MSFT", "JPM", "XOM", "LLY")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=12,
            capital_before_gbp=100,
            provider_valid_symbols=set(),
        )
        self.assertFalse(any(item["allocated"] for item in validated))
        self.assertTrue(
            all(
                "Finnhub quote" in item["allocation_block_reason"]
                for item in validated
            )
        )

    def test_same_day_denial_string_does_not_pass_normal_allocation_gate(self):
        config = load_config()
        forecasts = [
            {
                "symbol": "AAPL",
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": "Yes for multi-session only; no same-day direction.",
                "allocation_rationale": "test",
                "thesis": "test",
            },
            {
                "symbol": "MSFT",
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "allocation_rationale": "test",
                "thesis": "test",
            },
            {
                "symbol": "JPM",
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "allocation_rationale": "test",
                "thesis": "test",
            },
            {
                "symbol": "XOM",
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "allocation_rationale": "test",
                "thesis": "test",
            },
            {
                "symbol": "LLY",
                "direction": "LONG",
                "confidence_pct": 60,
                "allocation_pct": 10,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "allocation_rationale": "test",
                "thesis": "test",
            },
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts},
            config,
            completed=20,
            capital_before_gbp=100,
        )
        by_symbol = {item["symbol"]: item for item in validated}
        self.assertFalse(by_symbol["AAPL"]["allocated"])
        self.assertIn("same-day evidence", by_symbol["AAPL"]["allocation_block_reason"])

    def test_shadow_holding_horizon_is_bounded(self):
        config = load_config()
        forecasts = [
            {
                "symbol": symbol,
                "direction": "LONG",
                "confidence_pct": 60,
                "data_quality_passed": True,
                "evidence_beyond_gap": True,
                "intended_holding_days": 999,
                "shadow_management_plan": "Hold while evidence remains valid.",
                "shadow_exit_conditions": ["Evidence reverses."],
                "thesis": "test",
            }
            for symbol in ("AAPL", "MSFT", "JPM", "XOM", "LLY")
        ]
        validated = validate_forecasts(
            {"forecasts": forecasts}, config, completed=20
        )
        max_hold = config["shadow_position_training"]["maximum_holding_days"]
        self.assertGreaterEqual(max_hold, 252)
        self.assertTrue(
            all(item["intended_holding_days"] == max_hold for item in validated)
        )

    def test_carried_capital_uses_latest_closing_balance(self):
        config = load_config()
        self.assertEqual(carried_capital(config, []), 100)
        reviews = [{"portfolio": {"capital_after_gbp": 110.25}}]
        self.assertEqual(carried_capital(config, reviews), 110.25)

    def test_combines_daily_openai_costs(self):
        usage = combine_openai_usage(
            [
                {
                    "input_tokens": 100,
                    "cached_input_tokens": 20,
                    "output_tokens": 50,
                    "reasoning_tokens_in_output": 30,
                    "web_search_calls": 1,
                    "estimated_cost_usd": 0.02,
                    "estimated_cost_gbp": 0.015,
                },
                {
                    "input_tokens": 200,
                    "cached_input_tokens": 0,
                    "output_tokens": 75,
                    "reasoning_tokens_in_output": 40,
                    "web_search_calls": 2,
                    "estimated_cost_usd": 0.04,
                    "estimated_cost_gbp": 0.03,
                },
            ]
        )
        self.assertEqual(usage["calls"], 2)
        self.assertEqual(usage["web_search_calls"], 3)
        self.assertAlmostEqual(usage["estimated_cost_gbp"], 0.045)

    def test_openai_usage_applies_dashboard_calibration(self):
        config = load_config()
        response = {
            "model": "gpt-5.4-2040-03-05",
            "usage": {
                "input_tokens": 1000,
                "input_tokens_details": {"cached_tokens": 100},
                "output_tokens": 200,
                "output_tokens_details": {"reasoning_tokens": 50},
            },
            "output": [
                {"type": "web_search_call"},
                {"type": "web_search_call"},
            ],
        }
        usage = openai_usage(response, config)
        raw = (900 * 2.50 + 100 * 0.25 + 200 * 15.00) / 1_000_000 + 0.02
        adjusted = raw * config["openai_cost_reporting"]["dashboard_adjustment_factor"]
        self.assertAlmostEqual(usage["raw_estimated_cost_usd"], raw, places=6)
        self.assertAlmostEqual(usage["estimated_cost_usd"], adjusted, places=6)
        self.assertEqual(usage["cost_source"], "dashboard-calibrated estimate")

    def test_openai_usage_prices_default_terra_model(self):
        config = load_config()
        response = {
            "model": DEFAULT_OPENAI_MODEL,
            "usage": {
                "input_tokens": 1000,
                "input_tokens_details": {"cached_tokens": 100},
                "output_tokens": 200,
            },
            "output": [],
        }
        usage = openai_usage(response, config)
        raw = (900 * 2.50 + 100 * 0.25 + 200 * 15.00) / 1_000_000
        adjusted = raw * config["openai_cost_reporting"]["dashboard_adjustment_factor"]
        self.assertEqual(usage["model"], "gpt-5.6-terra")
        self.assertAlmostEqual(usage["raw_estimated_cost_usd"], raw, places=6)
        self.assertAlmostEqual(usage["estimated_cost_usd"], adjusted, places=6)

    def test_sixty_session_milestone_reports_economics(self):
        config = load_config()
        reviews = []
        for session in range(60):
            reviews.append(
                {
                    "portfolio": {
                        "capital_after_gbp": 100 + (session + 1) * 0.20,
                        "drawdown_pct": -2.0,
                    },
                    "outcomes": [
                        {
                            "direction": "LONG",
                            "hit": True,
                            "brier": 0.16,
                            "signed_return": 0.002,
                        }
                    ],
                    "economics": {
                        "openai_api_cost_gbp": 0.05,
                        "trading_profit_covered_api_cost": True,
                    },
                    "benchmarks": {"excess_vs_spy_gbp": 0.10},
                    "openai_api_usage": {"calls": 2, "web_search_calls": 2},
                    "research": {
                        "shadow_position_actions": [
                            {"symbol": "AAPL", "action": "HOLD"}
                        ]
                    },
                }
            )
        subject, body = build_milestone_report(config, reviews)
        self.assertIn("60 sessions", subject)
        self.assertIn("PROMISING", subject)
        self.assertIn("All-in P/L after OpenAI cost: £9.00", body)
        self.assertIn("HOLD recommendations: 60", body)

    def test_november_decision_review_runs_once(self):
        config = load_config()
        self.assertFalse(decision_review_due(config, "2040-11-27", []))
        self.assertTrue(decision_review_due(config, "2040-11-30", []))
        prior = [{"decision_review_email_status": "sent"}]
        self.assertFalse(decision_review_due(config, "2040-12-01", prior))

    def test_confidence_buckets(self):
        self.assertEqual(confidence_bucket(52), "50-54")
        self.assertEqual(confidence_bucket(57), "55-59")
        self.assertEqual(confidence_bucket(63), "60-65")
        self.assertEqual(confidence_bucket(70), "66+")

    def test_email_markdown_renderer_escapes_html(self):
        html = markdownish_to_html("# Report\n\n- **AAPL** <script>")
        self.assertIn("<h1>Report</h1>", html)
        self.assertIn("<strong>AAPL</strong> &lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_daily_review_html_contains_summary_and_table(self):
        body = build_daily_review_html(
            market_date="2040-07-06",
            session_type="late_start_intraday",
            capital_before=100.0,
            net=1.23,
            capital=101.23,
            api_cost_usd=0.69,
            api_cost_gbp=0.52,
            cost_adjusted_pnl=0.71,
            profit_covered_api_cost=True,
            hit_rate=0.6,
            brier=0.22,
            spy_net=0.50,
            excess_vs_spy=0.73,
            cash_gbp=0.0,
            outcomes=[
                {
                    "symbol": "AAPL",
                    "direction": "LONG",
                    "confidence_pct": 61,
                    "allocated": True,
                    "signed_return": 0.01,
                    "hit": True,
                }
            ],
            market_summary="Test summary",
            shadow_actions=[
                {"symbol": "AAPL", "action": "HOLD", "rationale": "Still valid"}
            ],
        )
        self.assertIn("<html>", body)
        self.assertIn("Tomorrow starts with", body)
        self.assertIn("<td>AAPL</td>", body)
        self.assertIn("Profit covered API cost", body)
        self.assertIn("Win rate", body)
        self.assertIn("Average winner", body)


if __name__ == "__main__":
    unittest.main()
