#!/usr/bin/env python3
"""Local paper-portfolio dashboard server.

The dashboard is read-only. It never submits brokerage orders and only exposes
ledger-derived metrics plus optional market-data observations.
"""

from __future__ import annotations

import csv
import hmac
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__:
    from .public_http import fetch_public_https_bytes, safe_public_https_url
else:  # pragma: no cover - direct script execution
    from public_http import fetch_public_https_bytes, safe_public_https_url


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_DIR = ROOT / "dashboard"
FINNHUB_URL = "https://finnhub.io/api/v1"
SOURCE_CACHE = ROOT / "data/source_updates.json"
NY = ZoneInfo("America/New_York")


def read_json(path: Path, default: Any) -> Any:
    if not path.exists() or not path.read_text().strip():
        return default
    return json.loads(path.read_text())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def read_csv(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def showcase_mode_enabled() -> bool:
    config = read_json(ROOT / "config/strategy.json", {})
    return (config.get("showcase") or {}).get("synthetic_data_only") is True


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value in ("", None):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def strip_markdown_links(text: str) -> str:
    """Keep prose readable in cards without rendering arbitrary markdown."""
    output = []
    index = 0
    while index < len(text):
        start = text.find("[", index)
        if start == -1:
            output.append(text[index:])
            break
        middle = text.find("](", start)
        end = text.find(")", middle + 2) if middle != -1 else -1
        if middle == -1 or end == -1:
            output.append(text[index:])
            break
        output.append(text[index:start])
        output.append(text[start + 1 : middle])
        index = end + 1
    return "".join(output).replace("  ", " ").strip()


def strip_markup(text: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", without_tags).strip()


def parse_feed_date(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    try:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.isoformat()
    except ValueError:
        return value


def outcome_return(outcome: dict[str, Any]) -> float:
    for key in (
        "signed_return",
        "open_to_close_return_pct_from_outcomes",
        "underlying_stock_open_to_close_return_pct_from_outcomes",
    ):
        if key in outcome:
            value = as_float(outcome[key])
            if abs(value) > 1:
                value /= 100
            return value
    return 0.0


def build_win_rate_economics(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    all_returns = []
    allocated_returns = []
    daily = []
    for review in reviews:
        day_returns = []
        day_allocated = []
        for outcome in review.get("outcomes", []):
            signed_return = outcome_return(outcome)
            all_returns.append(signed_return)
            day_returns.append(signed_return)
            if bool(
                outcome.get(
                    "allocated",
                    outcome.get("allocated_in_paper_session", False),
                )
            ):
                allocated_returns.append(signed_return)
                day_allocated.append(signed_return)
        daily.append(
            {
                "date": review.get("market_date"),
                "all": summarize_return_set(day_returns),
                "allocated": summarize_return_set(day_allocated),
            }
        )
    return {
        "all": summarize_return_set(all_returns),
        "allocated": summarize_return_set(allocated_returns),
        "daily": daily,
    }


def summarize_return_set(values: list[float]) -> dict[str, Any]:
    winners = [value for value in values if value > 0]
    losers = [value for value in values if value < 0]
    avg_winner_pct = (
        round(100 * sum(winners) / len(winners), 4) if winners else None
    )
    avg_loser_pct = round(100 * sum(losers) / len(losers), 4) if losers else None
    payoff_ratio = None
    breakeven_win_rate = None
    if avg_winner_pct is not None and avg_loser_pct not in (None, 0):
        loss_abs = abs(avg_loser_pct)
        payoff_ratio = round(avg_winner_pct / loss_abs, 4)
        breakeven_win_rate = round(loss_abs / (avg_winner_pct + loss_abs), 4)
    return {
        "forecasts": len(values),
        "wins": len(winners),
        "losses": len(losers),
        "flat": len(values) - len(winners) - len(losers),
        "winRate": round(len(winners) / len(values), 4) if values else None,
        "averageWinnerPct": avg_winner_pct,
        "averageLoserPct": avg_loser_pct,
        "payoffRatio": payoff_ratio,
        "breakevenWinRate": breakeven_win_rate,
    }


def parse_market_date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)[:10]).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def days_between(start: Any, end: Any) -> int | None:
    start_date = parse_market_date(start)
    end_date = parse_market_date(end)
    if not start_date or not end_date:
        return None
    return max(0, (end_date.date() - start_date.date()).days)


def build_performance(performance_rows: list[dict[str, Any]], starting_capital: float) -> list[dict[str, Any]]:
    series = []
    cumulative_after_cost = 0.0
    for row in performance_rows:
        net_pnl = as_float(row.get("net_pnl_gbp"))
        openai_cost = as_float(row.get("openai_api_cost_gbp"))
        cumulative_after_cost += as_float(row.get("net_pnl_after_openai_cost_gbp"), net_pnl - openai_cost)
        capital_after = as_float(row.get("capital_after_gbp"), starting_capital + net_pnl)
        series.append(
            {
                "date": row.get("market_date"),
                "capitalAfter": round(capital_after, 4),
                "dailyPnl": round(net_pnl, 4),
                "cumulativePnl": round(capital_after - starting_capital, 4),
                "afterApiCostPnl": round(cumulative_after_cost, 4),
                "apiCost": round(openai_cost, 4),
                "spyBenchmarkPnl": round(as_float(row.get("spy_benchmark_net_pnl_gbp")), 4),
                "excessVsSpy": round(as_float(row.get("excess_pnl_vs_spy_gbp")), 4),
                "equalWeightNetPnl": None,
                "drawdownPct": round(as_float(row.get("drawdown_pct")), 4),
                "hitRate": round(as_float(row.get("hit_rate")), 4),
                "brierScore": round(as_float(row.get("brier_score")), 4),
                "dataCoveragePct": round(as_float(row.get("data_coverage_pct"), 100.0), 4),
                "allocatedPicks": int(as_float(row.get("allocated_picks"))),
            }
        )
    return series


def build_benchmark_diagnostics(
    reviews: list[dict[str, Any]], performance: list[dict[str, Any]]
) -> dict[str, Any]:
    performance_by_date = {row.get("date"): row for row in performance}
    days = []
    totals = {
        "tradingPnl": 0.0,
        "spyPnl": 0.0,
        "equalWeightPnl": 0.0,
        "cashDrag": 0.0,
        "sizingAlpha": 0.0,
        "apiCost": 0.0,
        "beatSpyDays": 0,
        "beatEqualWeightDays": 0,
        "coveredApiCostDays": 0,
    }
    for review in reviews:
        date = review.get("market_date")
        portfolio = review.get("portfolio") or {}
        benchmarks = review.get("benchmarks") or {}
        allocation = review.get("allocation_analysis") or {}
        economics = review.get("economics") or {}
        trading_pnl = as_float(portfolio.get("net_pnl_gbp"))
        spy_pnl = as_float(benchmarks.get("spy_net_pnl_gbp"))
        equal_weight = as_float(
            allocation.get(
                "equal_weight_benchmark_net_pnl_gbp",
                benchmarks.get("equal_weight_net_pnl_gbp"),
            )
        )
        sizing_alpha = as_float(
            allocation.get(
                "sizing_alpha_vs_equal_weight_gbp",
                benchmarks.get("sizing_alpha_vs_equal_weight_gbp"),
            )
        )
        cash_gbp = as_float(portfolio.get("cash_gbp"))
        capital_before = as_float(portfolio.get("capital_before_gbp"))
        allocated = as_float(portfolio.get("allocated_notional_gbp"))
        invested_pct = allocated / capital_before if capital_before else 0.0
        api_cost = as_float(economics.get("openai_api_cost_gbp"))
        beat_spy = trading_pnl > spy_pnl
        beat_equal = trading_pnl > equal_weight
        covered_api = bool(economics.get("trading_profit_covered_api_cost"))
        totals["tradingPnl"] += trading_pnl
        totals["spyPnl"] += spy_pnl
        totals["equalWeightPnl"] += equal_weight
        totals["cashDrag"] += max(0.0, equal_weight - trading_pnl) if cash_gbp > 0 else 0.0
        totals["sizingAlpha"] += sizing_alpha
        totals["apiCost"] += api_cost
        totals["beatSpyDays"] += int(beat_spy)
        totals["beatEqualWeightDays"] += int(beat_equal)
        totals["coveredApiCostDays"] += int(covered_api)
        days.append(
            {
                "date": date,
                "tradingPnl": round(trading_pnl, 4),
                "spyPnl": round(spy_pnl, 4),
                "equalWeightPnl": round(equal_weight, 4),
                "excessVsSpy": round(trading_pnl - spy_pnl, 4),
                "sizingAlpha": round(sizing_alpha, 4),
                "apiCost": round(api_cost, 4),
                "netAfterApiCost": round(trading_pnl - api_cost, 4),
                "cashGbp": round(cash_gbp, 4),
                "investedPct": round(invested_pct * 100, 2),
                "beatSpy": beat_spy,
                "beatEqualWeight": beat_equal,
                "coveredApiCost": covered_api,
                "performanceRow": performance_by_date.get(date, {}),
            }
        )
    count = len(days)
    return {
        "summary": {
            **{key: round(value, 4) for key, value in totals.items() if isinstance(value, float)},
            "days": count,
            "beatSpyRate": round(totals["beatSpyDays"] / count, 4) if count else None,
            "beatEqualWeightRate": round(totals["beatEqualWeightDays"] / count, 4) if count else None,
            "coveredApiCostRate": round(totals["coveredApiCostDays"] / count, 4) if count else None,
            "beatSpyDays": totals["beatSpyDays"],
            "beatEqualWeightDays": totals["beatEqualWeightDays"],
            "coveredApiCostDays": totals["coveredApiCostDays"],
        },
        "days": days,
    }


def build_managed_portfolio_summary() -> dict[str, Any]:
    state = read_json(ROOT / "data/portfolio_state.json", {})
    events = read_jsonl(ROOT / "data/portfolio_events.jsonl")
    open_positions = state.get("open_positions", [])
    event_counts: dict[str, int] = {}
    realized_by_symbol: dict[str, float] = {}
    for event in events:
        event_type = str(event.get("event_type", "UNKNOWN"))
        event_counts[event_type] = event_counts.get(event_type, 0) + 1
        symbol = str(event.get("symbol", ""))
        realized_by_symbol[symbol] = realized_by_symbol.get(symbol, 0.0) + as_float(
            event.get("realized_pnl_gbp")
        )
    return {
        "state": {
            "cashGbp": round(as_float(state.get("cash_gbp")), 4),
            "equityGbp": round(as_float(state.get("equity_gbp")), 4),
            "realizedPnlGbp": round(as_float(state.get("realized_pnl_gbp")), 4),
            "unrealizedPnlGbp": round(as_float(state.get("unrealized_pnl_gbp")), 4),
            "openPositions": len(open_positions),
            "lastMarketDate": state.get("last_market_date"),
            "lastUpdated": state.get("last_updated"),
        },
        "openPositions": [
            {
                "positionId": position.get("position_id"),
                "symbol": position.get("symbol"),
                "direction": position.get("direction"),
                "openedDate": position.get("opened_market_date"),
                "latestAction": position.get("latest_action"),
                "remainingNotionalGbp": round(as_float(position.get("remaining_notional_gbp")), 4),
                "unrealizedPnlGbp": round(as_float(position.get("unrealized_pnl_gbp")), 4),
                "signedReturnPct": round(as_float(position.get("signed_return_since_entry")) * 100, 4),
                "intendedHoldingDays": position.get("intended_holding_days"),
                "thesis": strip_markdown_links(str(position.get("thesis", ""))),
                "invalidation": strip_markdown_links(str(position.get("invalidation_condition", ""))),
            }
            for position in open_positions
        ],
        "events": {
            "counts": event_counts,
            "recent": events[-12:],
            "realizedBySymbol": [
                {"symbol": symbol, "realizedPnlGbp": round(value, 4)}
                for symbol, value in sorted(
                    realized_by_symbol.items(), key=lambda item: item[1]
                )
                if symbol
            ],
        },
    }


def build_watchlist_impact(predictions: list[dict[str, Any]], reviews: list[dict[str, Any]]) -> dict[str, Any]:
    predictions_by_date = {row.get("market_date"): row for row in predictions}
    rows = []
    totals = {"forecasts": 0, "hits": 0, "allocated": 0, "wouldHavePnlGbp": 0.0}
    for review in reviews:
        prediction = predictions_by_date.get(review.get("market_date"), {})
        active_symbols = (prediction.get("opportunity_discovery") or {}).get("active_symbols", [])
        outcomes = []
        for outcome in review.get("outcomes", []):
            if outcome.get("universe_scope") != "opportunity_watchlist" and outcome.get("symbol") not in active_symbols:
                continue
            notional = as_float(
                outcome.get(
                    "equal_weight_notional_gbp",
                    outcome.get("notional_gbp"),
                )
            )
            signed_return = outcome_return(outcome)
            would_have = notional * signed_return
            totals["forecasts"] += 1
            totals["hits"] += int(bool(outcome.get("hit")))
            totals["allocated"] += int(bool(outcome.get("allocated")))
            totals["wouldHavePnlGbp"] += would_have
            outcomes.append(
                {
                    "symbol": outcome.get("symbol"),
                    "direction": outcome.get("direction"),
                    "hit": bool(outcome.get("hit")),
                    "allocated": bool(outcome.get("allocated")),
                    "signedReturnPct": round(signed_return * 100, 4),
                    "wouldHavePnlGbp": round(would_have, 4),
                    "allocationBlockReason": outcome.get("allocation_block_reason"),
                }
            )
        if active_symbols or outcomes:
            rows.append(
                {
                    "date": review.get("market_date"),
                    "activeSymbols": active_symbols,
                    "allocationsAllowed": (prediction.get("opportunity_discovery") or {}).get("allocations_allowed"),
                    "outcomes": outcomes,
                }
            )
    return {
        "summary": {
            "forecasts": totals["forecasts"],
            "hits": totals["hits"],
            "hitRate": round(totals["hits"] / totals["forecasts"], 4) if totals["forecasts"] else None,
            "allocated": totals["allocated"],
            "wouldHavePnlGbp": round(totals["wouldHavePnlGbp"], 4),
        },
        "days": rows,
    }


def build_readiness_score(
    config: dict[str, Any],
    performance: list[dict[str, Any]],
    benchmark: dict[str, Any],
    win_rate_economics: dict[str, Any],
) -> dict[str, Any]:
    milestones = config.get("testing_milestones", {})
    target = int(milestones.get("minimum_sessions_for_initial_verdict", 60))
    completed = len(performance)
    if (config.get("showcase") or {}).get("synthetic_data_only") is True:
        return {
            "scorePct": 0,
            "status": "synthetic_demo",
            "completedSessions": 0,
            "targetSessions": target,
            "checks": [
                {
                    "name": "Synthetic fixtures are not readiness evidence",
                    "passed": False,
                    "detail": (
                        "The invented scenario validates software paths only; "
                        "it contributes zero operational evaluation sessions."
                    ),
                }
            ],
        }
    latest = performance[-1] if performance else {}
    summary = benchmark.get("summary", {})
    checks = [
        {
            "name": "Enough live sessions",
            "passed": completed >= target,
            "detail": f"{completed}/{target} completed",
        },
        {
            "name": "Positive trading P/L",
            "passed": as_float(latest.get("cumulativePnl")) > 0,
            "detail": f"{latest.get('cumulativePnl', 0):+.2f} GBP before API cost",
        },
        {
            "name": "Positive after API cost",
            "passed": as_float(latest.get("afterApiCostPnl")) > 0,
            "detail": f"{latest.get('afterApiCostPnl', 0):+.2f} GBP after API cost",
        },
        {
            "name": "Beating SPY",
            "passed": as_float(summary.get("tradingPnl")) > as_float(summary.get("spyPnl")),
            "detail": f"Excess {as_float(summary.get('tradingPnl')) - as_float(summary.get('spyPnl')):+.2f} GBP",
        },
        {
            "name": "AI sizing adds value",
            "passed": as_float(summary.get("sizingAlpha")) > 0,
            "detail": f"Sizing alpha {as_float(summary.get('sizingAlpha')):+.2f} GBP",
        },
        {
            "name": "Drawdown inside limit",
            "passed": abs(as_float(latest.get("drawdownPct"))) <= float(milestones.get("maximum_acceptable_drawdown_pct", 10.0)),
            "detail": f"Latest drawdown {latest.get('drawdownPct', 0):+.2f}%",
        },
        {
            "name": "Allocated win-rate record exists",
            "passed": as_float(win_rate_economics.get("allocated", {}).get("forecasts")) >= 10,
            "detail": f"{win_rate_economics.get('allocated', {}).get('forecasts', 0)} allocated forecasts",
        },
    ]
    passed = sum(1 for check in checks if check["passed"])
    return {
        "scorePct": round(100 * passed / len(checks), 1) if checks else 0,
        "status": (
            "not_ready"
            if completed < target
            else "promising" if passed >= len(checks) - 1 else "needs_more_evidence"
        ),
        "completedSessions": completed,
        "targetSessions": target,
        "checks": checks,
    }


def build_daily_breakdown(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    days = []
    for review in reviews:
        outcomes = []
        for outcome in review.get("outcomes", []):
            outcomes.append(
                {
                    "symbol": outcome.get("symbol", ""),
                    "direction": outcome.get("direction", ""),
                    "hit": bool(outcome.get("hit")),
                    "allocated": bool(outcome.get("allocated", outcome.get("allocated_in_paper_session", False))),
                    "confidencePct": as_float(outcome.get("confidence_pct")),
                    "notionalGbp": as_float(outcome.get("notional_gbp")),
                    "signedReturnPct": round(outcome_return(outcome) * 100, 3),
                    "pnlGbp": round(as_float(outcome.get("net_pnl_gbp", outcome.get("pnl_gbp"))), 4),
                }
            )
        days.append(
            {
                "date": review.get("market_date"),
                "sessionType": review.get("session_type"),
                "portfolio": review.get("portfolio", {}),
                "economics": review.get("economics", {}),
                "benchmarks": review.get("benchmarks", {}),
                "outcomes": outcomes,
                "summary": strip_markdown_links(
                    str((review.get("research") or {}).get("market_summary", {}).get("forecast_review_from_supplied_outcomes", ""))
                ),
            }
        )
    return days


def build_decision_quality(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    bucket_counts: dict[str, int] = {}
    details = []
    for review in reviews:
        outcomes_by_symbol = {
            outcome.get("symbol"): outcome for outcome in review.get("outcomes", [])
        }
        raw_explanations = (review.get("research") or {}).get("explanations", [])
        if isinstance(raw_explanations, dict):
            explanations = [raw_explanations]
        elif isinstance(raw_explanations, list):
            explanations = [
                item for item in raw_explanations if isinstance(item, dict)
            ]
        else:
            explanations = []
        for explanation in explanations:
            bucket = explanation.get("primary_review_bucket") or "unclassified"
            bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
            symbol = explanation.get("symbol")
            outcome = outcomes_by_symbol.get(symbol, {})
            details.append(
                {
                    "date": review.get("market_date"),
                    "symbol": symbol,
                    "bucket": bucket,
                    "direction": explanation.get("forecast_direction") or outcome.get("direction"),
                    "hit": bool(outcome.get("hit")),
                    "allocated": bool(
                        explanation.get(
                            "allocated_in_paper_session",
                            outcome.get("allocated", False),
                        )
                    ),
                    "returnPct": round(outcome_return(outcome) * 100, 3),
                    "summary": strip_markdown_links(
                        " ".join(str(item) for item in explanation.get("causal_hypotheses", [])[:1])
                    ),
                }
            )
        if not explanations:
            for outcome in review.get("outcomes", []):
                bucket = "hit" if outcome.get("hit") else "miss_unclassified"
                bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
                details.append(
                    {
                        "date": review.get("market_date"),
                        "symbol": outcome.get("symbol"),
                        "bucket": bucket,
                        "direction": outcome.get("direction"),
                        "hit": bool(outcome.get("hit")),
                        "allocated": bool(outcome.get("allocated", False)),
                        "returnPct": round(outcome_return(outcome) * 100, 3),
                        "summary": "Older review did not log a decision-quality bucket.",
                    }
                )
    return {
        "buckets": [
            {"name": name, "count": count}
            for name, count in sorted(bucket_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        "details": list(reversed(details[-20:])),
    }


def build_source_usefulness(
    predictions: list[dict[str, Any]], reviews: list[dict[str, Any]]
) -> dict[str, Any]:
    outcomes_by_date: dict[str, dict[str, dict[str, Any]]] = {}
    for review in reviews:
        outcomes_by_date[review.get("market_date")] = {
            outcome.get("symbol"): outcome for outcome in review.get("outcomes", [])
        }
    sources: dict[str, dict[str, Any]] = {}

    def source_rows(value: object) -> list[dict[str, Any]]:
        if isinstance(value, dict):
            return [value]
        if isinstance(value, str):
            return [{"id": value, "title": value}] if value.strip() else []
        if isinstance(value, list):
            rows = []
            for item in value:
                if isinstance(item, dict):
                    rows.append(item)
                elif isinstance(item, str) and item.strip():
                    rows.append({"id": item, "title": item})
            return rows
        return []

    def key_for(source: dict[str, Any]) -> str:
        return (
            safe_public_https_url(source.get("url"))
            or source.get("id")
            or source.get("title")
            or "unknown"
        )

    def ensure_source(source: dict[str, Any]) -> dict[str, Any]:
        key = key_for(source)
        if key not in sources:
            sources[key] = {
                "key": key,
                "title": source.get("title") or source.get("publisher") or source.get("id") or "Untitled source",
                "publisher": source.get("publisher") or "",
                "url": safe_public_https_url(source.get("url")),
                "uses": 0,
                "helped": 0,
                "hurt": 0,
                "neutral": 0,
                "learningUses": 0,
                "marketUses": 0,
                "lastUsedDate": None,
                "usedFor": [],
            }
        return sources[key]

    for record in predictions:
        market_date = record.get("market_date")
        outcomes = outcomes_by_date.get(market_date, {})
        for source in source_rows(record.get("sources", [])):
            row = ensure_source(source)
            row["uses"] += 1
            row["lastUsedDate"] = market_date
            used_for = source.get("used_for", [])
            row["usedFor"].extend(str(item) for item in used_for)
            symbol_hits = [
                outcomes[item].get("hit")
                for item in used_for
                if isinstance(item, str) and item in outcomes
            ]
            if symbol_hits:
                if any(symbol_hits):
                    row["helped"] += 1
                else:
                    row["hurt"] += 1
            else:
                row["neutral"] += 1
            if any("market" in str(item).lower() for item in used_for):
                row["marketUses"] += 1

    for review in reviews:
        market_date = review.get("market_date")
        for source in source_rows((review.get("research") or {}).get("sources")):
            row = ensure_source(source)
            row["uses"] += 1
            row["lastUsedDate"] = market_date
            used_for = source.get("used_for", [])
            row["usedFor"].extend(str(item) for item in used_for)
            if any("strongest_learning" in str(item) for item in used_for):
                row["learningUses"] += 1
                row["helped"] += 1
            elif any("market_summary" in str(item) for item in used_for):
                row["marketUses"] += 1
                row["neutral"] += 1
            else:
                row["neutral"] += 1

    ranked = sorted(
        sources.values(),
        key=lambda row: (
            (row["helped"] - row["hurt"]) / max(1, row["uses"]),
            row["helped"],
            row["learningUses"],
            row["uses"],
        ),
        reverse=True,
    )
    for row in ranked:
        row["usedFor"] = sorted(set(row["usedFor"]))[:8]
        decisive = row["helped"] + row["hurt"]
        row["helpRate"] = round(row["helped"] / decisive, 4) if decisive else None
        row["usefulnessScore"] = round(
            100 * (row["helped"] - row["hurt"]) / max(1, row["uses"]), 2
        )
    return {
        "sources": ranked[:16],
        "summary": {
            "trackedSources": len(ranked),
            "totalUses": sum(row["uses"] for row in ranked),
            "helped": sum(row["helped"] for row in ranked),
            "hurt": sum(row["hurt"] for row in ranked),
            "neutral": sum(row["neutral"] for row in ranked),
        },
    }


def build_learnings(reviews: list[dict[str, Any]], learning_state: dict[str, Any]) -> dict[str, Any]:
    timeline = []
    for review in reviews:
        research = review.get("research") or {}
        strongest = research.get("strongest_learning") or {}
        learning_text = ""
        why_text = ""
        if strongest:
            causal_hypothesis = strongest.get("causal_hypothesis") or {}
            learning_text = str(
                strongest.get("candidate_learning")
                or strongest.get("hypothesis")
                or causal_hypothesis.get("hypothesis")
                or ""
            )
            why_text = str(
                strongest.get("why_only_provisional")
                or causal_hypothesis.get("basis")
                or ""
            )
        if learning_text.strip():
            timeline.append(
                {
                    "date": review.get("market_date"),
                    "title": (
                        "Candidate learning"
                        if strongest.get("provisional")
                        else "Review hypothesis"
                    ),
                    "status": (
                        "Not promoted yet"
                        if strongest.get("provisional")
                        else "Logged as review evidence"
                    ),
                    "learning": strip_markdown_links(learning_text),
                    "why": strip_markdown_links(why_text),
                }
            )
    state_blocks = []
    for name, label in (
        ("by_direction", "Direction"),
        ("by_sector", "Sector"),
        ("by_confidence", "Confidence"),
        ("by_symbol", "Symbol"),
    ):
        block = learning_state.get(name, {})
        entries = []
        for key, value in block.items():
            if isinstance(value, dict):
                entries.append(
                    {
                        "name": key,
                        "observations": int(
                            as_float(
                                value.get(
                                    "observations",
                                    value.get("forecasts", value.get("count")),
                                )
                            )
                        ),
                        "hitRate": as_float(value.get("hit_rate", value.get("hits", 0))),
                        "meanSignedReturn": as_float(value.get("mean_signed_return")) * 100,
                    }
                )
        state_blocks.append({"name": label, "entries": entries[:12]})
    return {
        "timeline": timeline,
        "stateBlocks": state_blocks,
        "calibration": [
            {
                "bucket": name,
                "forecasts": int(as_float(value.get("forecasts", value.get("observations")))),
                "hitRate": as_float(value.get("hit_rate")) * 100,
                "meanBrier": as_float(value.get("mean_brier")),
                "meanSignedReturn": as_float(value.get("mean_signed_return")) * 100,
            }
            for name, value in learning_state.get("by_confidence", {}).items()
            if isinstance(value, dict)
        ],
        "promotionGate": {
            "completedSessions": int(as_float(learning_state.get("completed_sessions"))),
            "minimumSessions": 20,
            "reason": (
                "Promotion requires at least 20 genuine paper sessions; "
                "synthetic fixtures do not count as evidence."
            ),
        },
    }


def latest_quotes_by_symbol() -> dict[str, dict[str, Any]]:
    rows = read_jsonl(ROOT / "data/daily_market.jsonl")
    quotes: dict[str, dict[str, Any]] = {}
    for row in rows:
        for symbol, quote in (row.get("quotes") or {}).items():
            provider_epoch = quote.get("provider_epoch_seconds") or quote.get("timestamp")
            observed_at = quote.get("observed_at")
            if not observed_at and provider_epoch:
                observed_at = datetime.fromtimestamp(
                    int(provider_epoch), tz=timezone.utc
                ).isoformat()
            quotes[symbol] = {
                "symbol": symbol,
                "provider": row.get("provider", "Finnhub"),
                "marketDate": row.get("market_date"),
                "price": quote.get("close"),
                "open": quote.get("open"),
                "previousClose": quote.get("previous_close"),
                "changePct": (
                    (as_float(quote.get("close")) - as_float(quote.get("previous_close")))
                    / as_float(quote.get("previous_close"), 1)
                    * 100
                    if quote.get("close") and quote.get("previous_close")
                    else None
                ),
                "observedAt": observed_at,
                "providerEpochSeconds": provider_epoch,
                "freshness": "cached end-of-day observation",
            }
    return quotes


def market_datetime(market_date: str, hour: int, minute: int) -> datetime:
    year, month, day = [int(part) for part in market_date.split("-")]
    return datetime(year, month, day, hour, minute, tzinfo=NY)


def cached_price_history(symbol: str, start_date: str | None, end_date: str | None) -> dict[str, Any]:
    rows = read_jsonl(ROOT / "data/daily_market.jsonl")
    context_start = start_date
    if start_date:
        start = parse_market_date(start_date)
        if start:
            context_start = (start.date() - timedelta(days=35)).isoformat()
    candles_by_date: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(ROOT / "data/historical_daily.jsonl"):
        if row.get("symbol") != symbol:
            continue
        market_date = row.get("date")
        if context_start and market_date < context_start:
            continue
        if end_date and market_date > end_date:
            continue
        candles_by_date[market_date] = {
            "time": market_date,
            "open": as_float(row.get("open")),
            "high": as_float(row.get("high")),
            "low": as_float(row.get("low")),
            "close": as_float(row.get("close")),
        }
    points = []
    for row in rows:
        market_date = row.get("market_date")
        if context_start and market_date < context_start:
            continue
        if end_date and market_date > end_date:
            continue
        quote = (row.get("quotes") or {}).get(symbol)
        if not quote:
            continue
        open_price = as_float(quote.get("open"))
        close_price = as_float(quote.get("close"))
        previous = candles_by_date.get(market_date, {})
        high_price = as_float(previous.get("high"), max(open_price, close_price))
        low_price = as_float(previous.get("low"), min(open_price, close_price))
        if open_price and close_price:
            candles_by_date[market_date] = {
                "time": market_date,
                "open": open_price,
                "high": max(high_price, open_price, close_price),
                "low": min(low_price, open_price, close_price),
                "close": close_price,
            }
        if open_price:
            points.append(
                {
                    "timestamp": market_datetime(market_date, 9, 30).isoformat(),
                    "price": open_price,
                    "label": f"{market_date} open",
                }
            )
        if close_price:
            points.append(
                {
                    "timestamp": market_datetime(market_date, 16, 0).isoformat(),
                    "price": close_price,
                    "label": f"{market_date} close",
                }
            )
    if not points:
        for row in read_jsonl(ROOT / "data/historical_daily.jsonl"):
            if row.get("symbol") != symbol:
                continue
            market_date = row.get("date")
            if start_date and market_date < start_date:
                continue
            if end_date and market_date > end_date:
                continue
            for hour, minute, key, label in (
                (9, 30, "open", "open"),
                (16, 0, "close", "close"),
            ):
                price = as_float(row.get(key))
                if price:
                    points.append(
                        {
                            "timestamp": market_datetime(market_date, hour, minute).isoformat(),
                            "price": price,
                            "label": f"{market_date} {label}",
                        }
                    )
            if row.get("date") not in candles_by_date and as_float(row.get("open")) and as_float(row.get("close")):
                candles_by_date[row.get("date")] = {
                    "time": row.get("date"),
                    "open": as_float(row.get("open")),
                    "high": as_float(row.get("high"), max(as_float(row.get("open")), as_float(row.get("close")))),
                    "low": as_float(row.get("low"), min(as_float(row.get("open")), as_float(row.get("close")))),
                    "close": as_float(row.get("close")),
                }
    candles = [
        candle
        for _, candle in sorted(candles_by_date.items())
        if all(candle.get(key) for key in ("open", "high", "low", "close"))
    ]
    if end_date:
        prior_and_held = [candle for candle in candles if candle["time"] <= end_date]
        future = [candle for candle in candles if candle["time"] > end_date]
        candles = prior_and_held[-8:] + future[:0]
    else:
        candles = candles[-8:]
    return {
        "symbol": symbol,
        "provider": "cached logged daily candles",
        "resolution": "previous 7 sessions plus held day closes",
        "candles": candles,
        "highlightFrom": start_date,
        "highlightTo": end_date,
        "points": sorted(points, key=lambda point: point["timestamp"]),
    }


def fetch_finnhub_candles(
    symbol: str, start_date: str, end_date: str, token: str
) -> dict[str, Any]:
    start = int(market_datetime(start_date, 9, 30).timestamp())
    end = int(market_datetime(end_date, 16, 0).timestamp())
    query = urllib.parse.urlencode(
        {
            "symbol": symbol,
            "resolution": "5",
            "from": start,
            "to": end,
            "token": token,
        }
    )
    url = f"{FINNHUB_URL}/stock/candle?{query}"
    with urllib.request.urlopen(url, timeout=12) as response:
        data = json.load(response)
    if data.get("s") != "ok":
        raise RuntimeError(f"Finnhub candle status: {data.get('s', 'unknown')}")
    points = [
        {
            "timestamp": datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(),
            "price": close,
            "label": datetime.fromtimestamp(timestamp, tz=NY).strftime("%Y-%m-%d %H:%M"),
        }
        for timestamp, close in zip(data.get("t", []), data.get("c", []))
    ]
    return {
        "symbol": symbol,
        "provider": "Finnhub stock/candle endpoint",
        "resolution": "5 minute",
        "points": points,
    }


def price_history(symbol: str, start_date: str | None, end_date: str | None) -> dict[str, Any]:
    end_date = end_date or start_date
    if showcase_mode_enabled():
        return cached_price_history(symbol, start_date, end_date)
    live_charts_enabled = os.getenv("DASHBOARD_ENABLE_LIVE_INTRADAY_CHARTS", "").strip() == "1"
    token = os.getenv("FINNHUB_API_KEY", "").strip()
    if not live_charts_enabled:
        return cached_price_history(symbol, start_date, end_date)
    if token and symbol and start_date and end_date:
        try:
            live = fetch_finnhub_candles(symbol, start_date, end_date, token)
            if live["points"]:
                return live
        except Exception as error:
            cached = cached_price_history(symbol, start_date, end_date)
            cached["provider"] = f"{cached['provider']} after intraday fetch failed: {error}"
            return cached
    return cached_price_history(symbol, start_date, end_date)


def active_shadow_positions(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not reviews:
        return []
    positions = []
    for action in ((reviews[-1].get("research") or {}).get("shadow_position_actions") or []):
        if action.get("action") in {"HOLD", "REDUCE"}:
            positions.append(
                {
                    "symbol": action.get("symbol"),
                    "action": action.get("action"),
                    "thesisStillValid": bool(action.get("thesis_still_valid", True)),
                    "rationale": strip_markdown_links(str(action.get("rationale", ""))),
                    "nextReviewTrigger": strip_markdown_links(str(action.get("next_review_trigger", ""))),
                }
            )
    return positions


def build_holding_theses(
    predictions: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    if not predictions or not reviews:
        return []
    latest_review = reviews[-1]
    latest_actions = {
        action.get("symbol"): action
        for action in ((latest_review.get("research") or {}).get("shadow_position_actions") or [])
    }
    forecast_by_symbol: dict[str, dict[str, Any]] = {}
    forecast_date_by_symbol: dict[str, str] = {}
    for prediction in predictions:
        market_date = prediction.get("market_date")
        for forecast in prediction.get("forecasts", []):
            forecast_by_symbol[forecast.get("symbol")] = forecast
            forecast_date_by_symbol[forecast.get("symbol")] = market_date
    theses = []
    for symbol, action in latest_actions.items():
        forecast = forecast_by_symbol.get(symbol, {})
        age = days_between(forecast_date_by_symbol.get(symbol), latest_review.get("market_date"))
        horizon = int(as_float(forecast.get("intended_holding_days"), 1))
        remaining = max(0, horizon - (age or 0))
        theses.append(
            {
                "symbol": symbol,
                "action": action.get("action"),
                "direction": forecast.get("direction"),
                "sector": forecast.get("sector"),
                "confidencePct": forecast.get("confidence_pct"),
                "openedDate": forecast_date_by_symbol.get(symbol),
                "latestReviewDate": latest_review.get("market_date"),
                "intendedHoldingDays": horizon,
                "daysElapsed": age,
                "daysRemaining": remaining,
                "thesis": strip_markdown_links(str(forecast.get("thesis", ""))),
                "managementPlan": strip_markdown_links(str(forecast.get("shadow_management_plan", ""))),
                "invalidation": strip_markdown_links(
                    str(forecast.get("shadow_exit_conditions") or forecast.get("invalidation_condition", ""))
                ),
                "latestRationale": strip_markdown_links(str(action.get("rationale", ""))),
                "quote": quotes.get(str(symbol), {}),
            }
        )
    return theses


def build_cost_edge(performance: list[dict[str, Any]]) -> dict[str, Any]:
    cumulative_trading = 0.0
    cumulative_api = 0.0
    covered_days = 0
    series = []
    for row in performance:
        daily_pnl = as_float(row.get("dailyPnl"))
        api_cost = as_float(row.get("apiCost"))
        cumulative_trading += daily_pnl
        cumulative_api += api_cost
        if daily_pnl >= api_cost and daily_pnl > 0:
            covered_days += 1
        series.append(
            {
                "date": row.get("date"),
                "dailyTradingPnl": round(daily_pnl, 4),
                "dailyApiCost": round(api_cost, 4),
                "cumulativeTradingPnl": round(cumulative_trading, 4),
                "cumulativeApiCost": round(cumulative_api, 4),
                "netAfterApiCost": round(cumulative_trading - cumulative_api, 4),
                "covered": daily_pnl >= api_cost and daily_pnl > 0,
            }
        )
    return {
        "summary": {
            "cumulativeTradingPnl": round(cumulative_trading, 4),
            "cumulativeApiCost": round(cumulative_api, 4),
            "netAfterApiCost": round(cumulative_trading - cumulative_api, 4),
            "coveredDays": covered_days,
            "totalDays": len(performance),
        },
        "series": series,
    }


def build_data_quality(
    config: dict[str, Any],
    performance: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    source_updates: dict[str, Any],
) -> dict[str, Any]:
    latest = performance[-1] if performance else {}
    synthetic = (config.get("showcase") or {}).get("synthetic_data_only") is True
    source_rows = source_updates.get("sources", [])
    source_failures = sum(row.get("status") == "fetch_failed" for row in source_rows)
    no_rss = sum(row.get("status") == "no_rss_configured" for row in source_rows)
    return {
        "synthetic": synthetic,
        "providers": (
            {
                "historical_daily": "Synthetic fixture",
                "current_quotes_and_calendar": "Synthetic fixture",
            }
            if synthetic
            else (config.get("data_quality") or {}).get("providers", {})
        ),
        "latestCoveragePct": latest.get("dataCoveragePct", latest.get("data_coverage_pct", 100.0)),
        "quoteSymbols": len(quotes),
        "expectedUniverse": len(quotes) if synthetic else len(config.get("universe", [])),
        "latestQuoteMarketDate": max(
            [str(quote.get("marketDate")) for quote in quotes.values() if quote.get("marketDate")],
            default=None,
        ),
        "sourceFeeds": {
            "configured": len(source_rows),
            "ok": sum(row.get("status") == "ok" for row in source_rows),
            "failed": source_failures,
            "noRss": no_rss,
        },
        "alphaVantageBudget": None if synthetic else (config.get("data_quality") or {}).get(
            "alpha_vantage_daily_request_budget"
        ),
        "alphaVantageLimit": None if synthetic else (config.get("data_quality") or {}).get(
            "alpha_vantage_free_daily_limit"
        ),
        "finnhubQuoteBudget": None if synthetic else (config.get("data_quality") or {}).get(
            "finnhub_quote_request_budget"
        ),
        "finnhubCandleBudget": None if synthetic else (config.get("data_quality") or {}).get(
            "finnhub_daily_candle_request_budget"
        ),
    }


def configured_source_updates() -> dict[str, Any]:
    config = read_json(ROOT / "config/source_intelligence.json", {})
    cached = read_json(SOURCE_CACHE, {})
    cached_sources = {row.get("id"): row for row in cached.get("sources", [])}
    sources = []
    for source in config.get("sources", []):
        cached_row = cached_sources.get(source.get("id"), {})
        articles = [
            {**article, "url": safe_public_https_url(article.get("url"))}
            for article in cached_row.get("articles", [])
        ]
        sources.append(
            {
                "id": source.get("id"),
                "name": source.get("name"),
                "url": safe_public_https_url(source.get("url")),
                "rss": safe_public_https_url(source.get("rss")),
                "sourceType": source.get("source_type"),
                "trustTier": source.get("trust_tier"),
                "bestFor": source.get("best_for", []),
                "notes": source.get("notes", ""),
                "lastCheckedAt": cached_row.get("lastCheckedAt"),
                "status": (
                    cached_row.get("status")
                    or ("ready" if source.get("rss") else "no_rss_configured")
                ),
                "error": cached_row.get("error"),
                "articles": articles,
            }
        )
    latest = sorted(
        [
            {**article, "sourceId": source["id"], "sourceName": source["name"]}
            for source in sources
            for article in source.get("articles", [])
        ],
        key=lambda item: item.get("publishedAt") or "",
        reverse=True,
    )
    return {
        "generatedAt": cached.get("generatedAt"),
        "lookbackDays": config.get("lookback_days"),
        "sources": sources,
        "latestArticles": latest[:24],
    }


def first_text(element: ET.Element, paths: list[str]) -> str:
    for path in paths:
        found = element.find(path, {"atom": "http://www.w3.org/2005/Atom", "dc": "http://purl.org/dc/elements/1.1/", "content": "http://purl.org/rss/1.0/modules/content/"})
        if found is not None and found.text:
            return found.text.strip()
    return ""


def first_link(element: ET.Element, paths: list[str]) -> str:
    for path in paths:
        found = element.find(path, {"atom": "http://www.w3.org/2005/Atom"})
        if found is None:
            continue
        href = found.attrib.get("href")
        if href:
            return href.strip()
        if found.text:
            return found.text.strip()
    return ""


def parse_feed(xml_bytes: bytes, limit: int = 5) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_bytes)
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "dc": "http://purl.org/dc/elements/1.1/",
        "content": "http://purl.org/rss/1.0/modules/content/",
    }
    items = root.findall("./channel/item")
    if not items:
        items = root.findall("./atom:entry", ns)
    articles = []
    for item in items[:limit]:
        title = first_text(item, ["title", "atom:title"])
        link = first_link(item, ["link", "atom:link"])
        published = first_text(
            item,
            ["pubDate", "published", "updated", "dc:date", "atom:published", "atom:updated"],
        )
        summary = first_text(
            item,
            ["description", "summary", "content:encoded", "atom:summary", "atom:content"],
        )
        if title or link:
            articles.append(
                {
                    "title": strip_markup(title),
                    "url": safe_public_https_url(link),
                    "publishedAt": parse_feed_date(published),
                    "summary": strip_markup(summary)[:280],
                }
            )
    return articles


def fetch_source_updates() -> dict[str, Any]:
    if showcase_mode_enabled():
        raise RuntimeError(
            "Public showcase mode disables network source refresh and fixture writes"
        )
    config = read_json(ROOT / "config/source_intelligence.json", {})
    rows = []
    for source in config.get("sources", []):
        now = datetime.now(timezone.utc).isoformat()
        row = {
            "id": source.get("id"),
            "name": source.get("name"),
            "url": safe_public_https_url(source.get("url")),
            "rss": safe_public_https_url(source.get("rss")),
            "lastCheckedAt": now,
            "status": "no_rss_configured",
            "articles": [],
        }
        if source.get("rss"):
            try:
                payload = fetch_public_https_bytes(
                    source["rss"],
                    headers={
                        "User-Agent": "AI-Investor-Dashboard/1.0 (+local research dashboard)"
                    },
                    timeout=8,
                )
                row["articles"] = parse_feed(payload)
                row["status"] = "ok"
            except Exception as error:
                row["status"] = "fetch_failed"
                row["error"] = str(error)[:240]
        rows.append(row)
    payload = {"generatedAt": datetime.now(timezone.utc).isoformat(), "sources": rows}
    SOURCE_CACHE.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return configured_source_updates()


def latest_forecasts(predictions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not predictions:
        return []
    return [
        {
            "symbol": forecast.get("symbol"),
            "direction": forecast.get("direction"),
            "confidencePct": forecast.get("confidence_pct"),
            "allocated": forecast.get("allocated"),
            "allocationPct": forecast.get("allocation_pct"),
            "notionalGbp": forecast.get("notional_gbp"),
            "learningProbe": forecast.get("learning_probe"),
            "allocationBlockReason": forecast.get("allocation_block_reason"),
            "standardAllocationBlockReason": forecast.get(
                "standard_allocation_block_reason"
            ),
            "allocationOverrideReason": forecast.get("allocation_override_reason"),
            "sector": forecast.get("sector"),
            "intendedHoldingDays": forecast.get("intended_holding_days"),
            "thesis": forecast.get("thesis"),
        }
        for forecast in predictions[-1].get("forecasts", [])
    ]


def build_candidate_board(
    predictions: list[dict[str, Any]], config: dict[str, Any]
) -> dict[str, Any]:
    opportunity = config.get("opportunity_discovery") or {}
    finnhub_expanded = config.get("finnhub_expanded_discovery") or {}
    configured = {
        "core": len(config.get("universe", [])),
        "alphaWatchlist": int(opportunity.get("max_daily_watchlist_symbols", 0) or 0),
        "finnhubExpanded": int(finnhub_expanded.get("max_daily_symbols", 0) or 0),
    }
    configured["total"] = (
        configured["core"]
        + configured["alphaWatchlist"]
        + configured["finnhubExpanded"]
    )
    if not predictions:
        return {
            "enabled": False,
            "configured": configured,
            "summary": {},
            "topCandidates": [],
            "alphaVantageSymbols": [],
            "finnhubExpandedRequestedSymbols": [],
            "finnhubExpandedSymbols": [],
        }
    latest = predictions[-1]
    prescreen = latest.get("candidate_prescreen") or {}
    opportunity = latest.get("opportunity_discovery") or {}
    candidates = prescreen.get("top_candidates") or []
    counts = {
        "total": len(candidates),
        "core": 0,
        "alphaWatchlist": 0,
        "finnhubExpanded": 0,
        "other": 0,
    }
    rows = []
    for candidate in candidates:
        scope = candidate.get("universe_scope") or "unknown"
        history = candidate.get("history_context") or {}
        provider = str(history.get("provider") or "unknown")
        is_finnhub_expanded = provider.startswith("Finnhub")
        if scope == "core_universe":
            counts["core"] += 1
            tier = "Core"
        elif is_finnhub_expanded:
            counts["finnhubExpanded"] += 1
            tier = "Finnhub expanded"
        elif scope == "opportunity_watchlist":
            counts["alphaWatchlist"] += 1
            tier = "Alpha watchlist"
        else:
            counts["other"] += 1
            tier = "Other"
        rows.append(
            {
                "symbol": candidate.get("symbol"),
                "sector": candidate.get("sector"),
                "tier": tier,
                "provider": provider,
                "preferredDirection": candidate.get("preferred_direction"),
                "score": candidate.get("prescreen_score"),
                "bias": candidate.get("suggested_bias"),
                "agreement": (candidate.get("technical_agreement") or {}).get("label"),
                "cautionFlags": candidate.get("caution_flags") or [],
                "return5dPct": history.get("return_5d_pct"),
                "return20dPct": history.get("return_20d_pct"),
                "return60dPct": history.get("return_60d_pct"),
                "alphaVantageSessions": history.get("alpha_vantage_history_sessions"),
                "finnhubSessions": history.get("finnhub_history_sessions"),
            }
        )
    return {
        "enabled": bool(prescreen.get("enabled")),
        "configured": configured,
        "marketDate": latest.get("market_date"),
        "generatedAt": prescreen.get("generated_at"),
        "summary": counts,
        "maxSymbolsForDeepReasoning": prescreen.get("max_symbols_for_deep_ai_reasoning"),
        "alphaVantageSymbols": opportunity.get("active_symbols") or [],
        "finnhubExpandedRequestedSymbols": (
            opportunity.get("finnhub_expanded_requested_symbols")
            or opportunity.get("finnhub_expanded_active_symbols")
            or []
        ),
        "finnhubExpandedSymbols": opportunity.get("finnhub_expanded_active_symbols") or [],
        "allocationsAllowed": opportunity.get("allocations_allowed"),
        "topCandidates": rows,
    }


def build_dashboard() -> dict[str, Any]:
    config = read_json(ROOT / "config/strategy.json", {})
    starting_capital = as_float(config.get("starting_capital_gbp"), 100.0)
    performance_rows = read_csv(ROOT / "data/performance.csv")
    reviews = read_jsonl(ROOT / "data/reviews.jsonl")
    predictions = read_jsonl(ROOT / "data/predictions.jsonl")
    learning_state = read_json(ROOT / "data/learning_state.json", {})
    performance = build_performance(performance_rows, starting_capital)
    latest = performance[-1] if performance else {}
    quotes = latest_quotes_by_symbol()
    win_rate_economics = build_win_rate_economics(reviews)
    benchmark_diagnostics = build_benchmark_diagnostics(reviews, performance)
    positions = active_shadow_positions(reviews)
    for position in positions:
        position["quote"] = quotes.get(str(position.get("symbol")), {})
    source_updates = configured_source_updates()
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "showcase": config.get("showcase", {}),
        "startingCapitalGbp": starting_capital,
        "baseCurrency": config.get("base_currency", "GBP"),
        "providerPolicy": (config.get("data_quality") or {}).get("providers", {}),
        "summary": {
            "completedSessions": len(performance),
            "capitalAfter": latest.get("capitalAfter", starting_capital),
            "totalPnl": latest.get("cumulativePnl", 0),
            "totalPnlPct": round((as_float(latest.get("capitalAfter"), starting_capital) / starting_capital - 1) * 100, 3),
            "afterApiCostPnl": latest.get("afterApiCostPnl", 0),
            "maxDrawdownPct": min([row["drawdownPct"] for row in performance], default=0),
            "latestHitRate": latest.get("hitRate", 0),
            "latestBrierScore": latest.get("brierScore", 0),
            "overallWinRate": win_rate_economics["all"].get("winRate"),
            "overallWins": win_rate_economics["all"].get("wins"),
            "overallForecasts": win_rate_economics["all"].get("forecasts"),
            "allocatedWinRate": win_rate_economics["allocated"].get("winRate"),
            "allocatedWins": win_rate_economics["allocated"].get("wins"),
            "allocatedForecasts": win_rate_economics["allocated"].get("forecasts"),
            "averageWinnerPct": win_rate_economics["allocated"].get("averageWinnerPct"),
            "averageLoserPct": win_rate_economics["allocated"].get("averageLoserPct"),
            "payoffRatio": win_rate_economics["allocated"].get("payoffRatio"),
        },
        "performance": performance,
        "dailyBreakdown": build_daily_breakdown(reviews),
        "benchmarkDiagnostics": benchmark_diagnostics,
        "managedPortfolio": build_managed_portfolio_summary(),
        "watchlistImpact": build_watchlist_impact(predictions, reviews),
        "learnings": build_learnings(reviews, learning_state),
        "decisionQuality": build_decision_quality(reviews),
        "sourceUsefulness": build_source_usefulness(predictions, reviews),
        "activeShadowPositions": positions,
        "holdingTheses": build_holding_theses(predictions, reviews, quotes),
        "costEdge": build_cost_edge(performance),
        "winRateEconomics": win_rate_economics,
        "readinessScore": build_readiness_score(
            config, performance, benchmark_diagnostics, win_rate_economics
        ),
        "dataQuality": build_data_quality(config, performance, quotes, source_updates),
        "latestForecasts": latest_forecasts(predictions),
        "candidateBoard": build_candidate_board(predictions, config),
        "sourceUpdates": source_updates,
    }


def fetch_finnhub_quote(symbol: str, token: str) -> dict[str, Any]:
    query = urllib.parse.urlencode({"symbol": symbol, "token": token})
    url = f"{FINNHUB_URL}/quote?{query}"
    with urllib.request.urlopen(url, timeout=10) as response:
        data = json.load(response)
    previous_close = as_float(data.get("pc"))
    current = as_float(data.get("c"))
    return {
        "symbol": symbol,
        "provider": "Finnhub quote endpoint",
        "price": current,
        "open": data.get("o"),
        "previousClose": previous_close,
        "changePct": round(((current - previous_close) / previous_close) * 100, 3) if previous_close else None,
        "observedAt": datetime.fromtimestamp(
            int(data.get("t") or 0), tz=timezone.utc
        ).isoformat()
        if data.get("t")
        else None,
        "providerEpochSeconds": data.get("t"),
        "freshness": "live provider observation",
    }


class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._set_auth_cookie = False
        super().__init__(*args, directory=str(DASHBOARD_DIR), **kwargs)

    def end_headers(self) -> None:
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if self._set_auth_cookie:
            secure = (
                "; Secure"
                if os.getenv("DASHBOARD_TRUST_HTTPS_PROXY", "").strip() == "1"
                else ""
            )
            self.send_header(
                "Set-Cookie",
                "dashboard_token="
                f"{urllib.parse.quote(self.access_token())}; Path=/; HttpOnly; "
                f"SameSite=Strict{secure}",
            )
        super().end_headers()

    def access_token(self) -> str:
        return os.getenv("DASHBOARD_ACCESS_TOKEN", "").strip()

    def authorized(self, parsed: urllib.parse.ParseResult) -> bool:
        token = self.access_token()
        if not token:
            return True
        query = urllib.parse.parse_qs(parsed.query)
        supplied = query.get("token", [""])[0]
        auth = self.headers.get("Authorization", "")
        header = self.headers.get("X-Dashboard-Token", "")
        cookie = self.headers.get("Cookie", "")
        if auth.startswith("Bearer "):
            supplied = auth.removeprefix("Bearer ").strip()
        if header:
            supplied = header.strip()
        if supplied and hmac.compare_digest(supplied, token):
            self._set_auth_cookie = True
            return True
        parsed_cookie = SimpleCookie()
        try:
            parsed_cookie.load(cookie)
        except CookieError:
            return False
        cookie_value = parsed_cookie.get("dashboard_token")
        return bool(
            cookie_value
            and hmac.compare_digest(
                urllib.parse.unquote(cookie_value.value), token
            )
        )

    def redirect_without_query_token(
        self, parsed: urllib.parse.ParseResult
    ) -> bool:
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not any(key == "token" for key, _ in pairs):
            return False
        clean_query = urllib.parse.urlencode(
            [(key, value) for key, value in pairs if key != "token"]
        )
        location = urllib.parse.urlunsplit(
            ("", "", parsed.path or "/", clean_query, "")
        )
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        return True

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        parsed = urllib.parse.urlparse(self.path)
        self.log_message(
            '"%s %s %s" %s %s',
            self.command,
            parsed.path,
            self.request_version,
            str(code),
            str(size),
        )

    def send_unauthorized(self) -> None:
        body = (
            b"Dashboard access token required. Add ?token=YOUR_TOKEN to the URL "
            b"or send Authorization: Bearer YOUR_TOKEN."
        )
        self.send_response(401)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if not self.authorized(parsed):
            self.send_unauthorized()
            return
        if self.redirect_without_query_token(parsed):
            return
        if parsed.path == "/api/dashboard":
            try:
                self.send_json(build_dashboard())
            except Exception as error:  # pragma: no cover - handler safety net
                self.send_json({"error": str(error)}, status=500)
            return
        if parsed.path == "/api/live-quotes":
            if showcase_mode_enabled():
                self.send_json(
                    {"error": "Live quote refresh is disabled in synthetic showcase mode"},
                    status=403,
                )
                return
            dashboard = build_dashboard()
            symbols = [p["symbol"] for p in dashboard["activeShadowPositions"] if p.get("symbol")]
            token = os.getenv("FINNHUB_API_KEY", "").strip()
            cached = latest_quotes_by_symbol()
            quotes = []
            for symbol in symbols:
                if token:
                    try:
                        quotes.append(fetch_finnhub_quote(symbol, token))
                        continue
                    except Exception as error:
                        fallback = cached.get(symbol, {"symbol": symbol})
                        fallback["freshness"] = f"cached fallback after live fetch failed: {error}"
                        quotes.append(fallback)
                        continue
                quotes.append(cached.get(symbol, {"symbol": symbol, "freshness": "no FINNHUB_API_KEY; no cached quote"}))
            self.send_json({"generatedAt": datetime.now(timezone.utc).isoformat(), "quotes": quotes})
            return
        if parsed.path == "/api/source-updates":
            query = urllib.parse.parse_qs(parsed.query)
            if (
                query.get("refresh", ["0"])[0] == "1"
                and showcase_mode_enabled()
            ):
                self.send_json(
                    {"error": "Source refresh is disabled in synthetic showcase mode"},
                    status=403,
                )
                return
            try:
                payload = (
                    fetch_source_updates()
                    if query.get("refresh", ["0"])[0] == "1"
                    else configured_source_updates()
                )
                self.send_json(payload)
            except Exception as error:  # pragma: no cover - handler safety net
                self.send_json({"error": str(error)}, status=500)
            return
        if parsed.path == "/api/price-history":
            query = urllib.parse.parse_qs(parsed.query)
            symbol = query.get("symbol", [""])[0].upper()
            start_date = query.get("from", [""])[0] or None
            end_date = query.get("to", [""])[0] or start_date
            try:
                self.send_json(price_history(symbol, start_date, end_date))
            except Exception as error:  # pragma: no cover - handler safety net
                self.send_json({"error": str(error)}, status=500)
            return
        super().do_GET()


def validate_dashboard_binding(host: str, token: str, trusted_https_proxy: bool) -> None:
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if trusted_https_proxy and not token:
        raise SystemExit(
            "Refusing trusted-proxy mode without DASHBOARD_ACCESS_TOKEN."
        )
    if host in local_hosts:
        return
    if not trusted_https_proxy:
        raise SystemExit(
            "Refusing direct non-local HTTP access. Use an HTTPS tunnel/proxy "
            "and set DASHBOARD_TRUST_HTTPS_PROXY=1."
        )
    if not token:
        raise SystemExit(
            "Refusing non-local dashboard access without DASHBOARD_ACCESS_TOKEN."
        )


def main() -> None:
    port = int(os.getenv("DASHBOARD_PORT", "8765"))
    host = os.getenv("DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1"
    token = os.getenv("DASHBOARD_ACCESS_TOKEN", "").strip()
    trusted_https_proxy = (
        os.getenv("DASHBOARD_TRUST_HTTPS_PROXY", "").strip() == "1"
    )
    validate_dashboard_binding(host, token, trusted_https_proxy)
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    token_note = " with token auth" if token else ""
    proxy_note = " behind a trusted HTTPS proxy" if trusted_https_proxy else ""
    print(
        f"AI Investor dashboard backend running at "
        f"http://{host}:{port}{token_note}{proxy_note}"
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
