#!/usr/bin/env python3
"""Unattended, paper-only market research loop using Finnhub free endpoints."""

from __future__ import annotations

import csv
import copy
import fcntl
import http.client
import html
import json
import math
import os
import re
import smtplib
import socket
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__:
    from .public_http import fetch_public_https_bytes, safe_public_https_url
else:  # pragma: no cover - direct script execution
    from public_http import fetch_public_https_bytes, safe_public_https_url


ROOT = Path(__file__).resolve().parents[1]
NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
FINNHUB_URL = "https://finnhub.io/api/v1"
ALPHAVANTAGE_URL = "https://www.alphavantage.co/query"
OPENAI_URL = "https://api.openai.com/v1/responses"
MARKET_ANALYST_SKILL = ROOT / "skills/ai-investor-market-analyst/SKILL.md"
SOURCE_INTELLIGENCE_CONFIG = ROOT / "config/source_intelligence.json"
PORTFOLIO_STATE_PATH = ROOT / "data/portfolio_state.json"
PORTFOLIO_EVENTS_PATH = ROOT / "data/portfolio_events.jsonl"
WEEKEND_SOURCE_CONTEXT_PATH = ROOT / "data/weekend_source_context.jsonl"
ALPHA_VANTAGE_REQUESTS_PATH = ROOT / "data/provider_requests.jsonl"
CURRENT_LEDGER_SCHEMA_VERSION = 5
CURRENT_PORTFOLIO_STATE_SCHEMA_VERSION = 2
CURRENT_PORTFOLIO_EVENT_SCHEMA_VERSION = 2
MIN_ALPHA_VANTAGE_HISTORY_SESSIONS = 60
DEFAULT_OPENAI_MODEL = "gpt-5.6-terra"
OPENAI_TOKEN_PRICES_USD_PER_MILLION = {
    "gpt-5.6-sol": {"input": 5.00, "cached_input": 0.50, "output": 30.00},
    "gpt-5.6-terra": {"input": 2.50, "cached_input": 0.25, "output": 15.00},
    "gpt-5.6-luna": {"input": 1.00, "cached_input": 0.10, "output": 6.00},
    "gpt-5.4": {"input": 2.50, "cached_input": 0.25, "output": 15.00},
    "gpt-5.4-mini": {"input": 0.75, "cached_input": 0.075, "output": 4.50},
    "gpt-5.5": {"input": 5.00, "cached_input": 0.50, "output": 30.00},
}


def env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable {name} is missing")
    return value


def alpha_vantage_request_date(request_date: str | None = None) -> str:
    value = request_date or datetime.now(NY).date().isoformat()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as error:
        raise RuntimeError("Alpha Vantage request date must be YYYY-MM-DD") from error


def _alpha_vantage_request_count(handle: Any, request_date: str) -> int:
    handle.seek(0)
    count = 0
    for line_number, line in enumerate(handle, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                "Alpha Vantage request journal is invalid at "
                f"line {line_number}"
            ) from error
        if (
            record.get("provider") == "Alpha Vantage"
            and record.get("endpoint") == "TIME_SERIES_DAILY"
            and record.get("request_date") == request_date
            and record.get("event") == "reserved_attempt"
        ):
            count += 1
    return count


def alpha_vantage_requests_used(request_date: str | None = None) -> int:
    request_date = alpha_vantage_request_date(request_date)
    path = ALPHA_VANTAGE_REQUESTS_PATH
    if not path.exists():
        return 0
    with path.open("r", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        try:
            return _alpha_vantage_request_count(handle, request_date)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def reserve_alpha_vantage_request(
    config: dict[str, Any], symbol: str, request_date: str | None = None
) -> None:
    request_date = alpha_vantage_request_date(request_date)
    budget = int(
        config.get("data_quality", {}).get("alpha_vantage_daily_request_budget", 0)
    )
    if budget <= 0:
        raise RuntimeError("Alpha Vantage daily request budget is not configured")
    path = ALPHA_VANTAGE_REQUESTS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            used = _alpha_vantage_request_count(handle, request_date)
            if used >= budget:
                raise RuntimeError(
                    "Alpha Vantage daily request budget is exhausted for "
                    f"{request_date}: {used}/{budget} attempts already reserved"
                )
            record = {
                "schema_version": 1,
                "provider": "Alpha Vantage",
                "endpoint": "TIME_SERIES_DAILY",
                "event": "reserved_attempt",
                "request_date": request_date,
                "reserved_at": datetime.now(UTC).isoformat(),
                "symbol": str(symbol).upper(),
                "run_mode": os.getenv("RUN_MODE", "local").strip() or "local",
            }
            handle.seek(0, os.SEEK_END)
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 120,
    attempts: int = 4,
) -> Any:
    body = json.dumps(payload).encode() if payload is not None else None
    last_error: BaseException | None = None
    retryable_http_statuses = {408, 429, 500, 502, 503, 504}
    retryable_errors = (
        TimeoutError,
        socket.timeout,
        ConnectionError,
        http.client.RemoteDisconnected,
        http.client.IncompleteRead,
        urllib.error.URLError,
    )
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(url, data=body, method=method)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in retryable_http_statuses or attempt >= attempts:
                raise
            last_error = error
        except retryable_errors as error:
            if attempt >= attempts:
                raise
            last_error = error
        retry_after = None
        if isinstance(last_error, urllib.error.HTTPError):
            retry_after_header = last_error.headers.get("Retry-After")
            if retry_after_header and retry_after_header.isdigit():
                retry_after = int(retry_after_header)
        if isinstance(last_error, urllib.error.HTTPError) and last_error.code == 429:
            backoff_seconds = min(180, retry_after or 30 * attempt)
        else:
            backoff_seconds = min(30, 2 ** (attempt - 1))
        print(
            f"Transient API request failure on attempt {attempt}/{attempts}; "
            f"retrying in {backoff_seconds}s: {last_error}",
            file=sys.stderr,
        )
        time.sleep(backoff_seconds)
    if last_error is not None:
        raise last_error
    raise RuntimeError("API request failed without a captured exception")


def finnhub(path: str, params: dict[str, Any] | None = None) -> Any:
    query = urllib.parse.urlencode(params or {})
    url = f"{FINNHUB_URL}{path}" + (f"?{query}" if query else "")
    return request_json(
        "GET", url, headers={"X-Finnhub-Token": env("FINNHUB_API_KEY")}
    )


def alphavantage_daily(
    symbol: str,
    config: dict[str, Any],
    *,
    request_date: str | None = None,
) -> list[dict[str, Any]]:
    api_key = env("ALPHAVANTAGE_API_KEY")
    params = {
        "function": "TIME_SERIES_DAILY",
        "symbol": symbol,
        "outputsize": "compact",
        "apikey": api_key,
    }
    # One HTTP attempt per symbol keeps the complete run within the explicit
    # Alpha Vantage daily request budget. Failed symbols retain cached history
    # and are retried on the next scheduled run.
    reserve_alpha_vantage_request(config, symbol, request_date)
    result = request_json(
        "GET",
        f"{ALPHAVANTAGE_URL}?{urllib.parse.urlencode(params)}",
        attempts=1,
    )
    series = result.get("Time Series (Daily)")
    if not isinstance(series, dict):
        message = result.get("Note") or result.get("Information") or result.get("Error Message")
        raise RuntimeError(f"Alpha Vantage daily history unavailable for {symbol}: {message}")
    bars = []
    for day, values in sorted(series.items()):
        bars.append(
            {
                "date": day,
                "open": float(values["1. open"]),
                "high": float(values["2. high"]),
                "low": float(values["3. low"]),
                "close": float(values["4. close"]),
                "volume": float(values["5. volume"]),
            }
        )
    return bars


def finnhub_daily_candles(symbol: str, *, sessions: int = 100) -> list[dict[str, Any]]:
    end = int(datetime.now(UTC).timestamp())
    start = end - 220 * 24 * 60 * 60
    result = finnhub(
        "/stock/candle",
        {"symbol": symbol, "resolution": "D", "from": start, "to": end},
    )
    if result.get("s") != "ok":
        raise RuntimeError(
            f"Finnhub daily candles unavailable for {symbol}: {result.get('s')}"
        )
    rows = []
    for opened, high, low, close, timestamp, volume in zip(
        result.get("o", []),
        result.get("h", []),
        result.get("l", []),
        result.get("c", []),
        result.get("t", []),
        result.get("v", []),
    ):
        rows.append(
            {
                "date": datetime.fromtimestamp(int(timestamp), tz=UTC)
                .date()
                .isoformat(),
                "open": float(opened),
                "high": float(high),
                "low": float(low),
                "close": float(close),
                "volume": float(volume),
                "provider": "Finnhub stock/candle daily",
            }
        )
    return rows[-sessions:]


def load_config() -> dict[str, Any]:
    return json.loads((ROOT / "config/strategy.json").read_text())


def enforce_showcase_boundary(config: dict[str, Any], mode: str) -> bool:
    """Fail closed before any live or mutating mode in the public showcase."""
    if (config.get("showcase") or {}).get("synthetic_data_only") is not True:
        return False
    if mode != "check":
        raise SystemExit(
            "Public showcase mode blocks provider, model, email, and ledger-writing "
            "commands. Use make ci or make serve; enable operations only in a "
            "separately reviewed private repository."
        )
    return True


def market_analyst_skill_text() -> str:
    return MARKET_ANALYST_SKILL.read_text()


def source_intelligence_config() -> dict[str, Any]:
    return json.loads(SOURCE_INTELLIGENCE_CONFIG.read_text())


def strip_markup(text: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(without_tags)).strip()


def parse_feed_date(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.isoformat()
    except ValueError:
        return value


def feed_first_text(element: ET.Element, paths: list[str]) -> str:
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "dc": "http://purl.org/dc/elements/1.1/",
        "content": "http://purl.org/rss/1.0/modules/content/",
    }
    for path in paths:
        found = element.find(path, ns)
        if found is not None and found.text:
            return found.text.strip()
    return ""


def feed_first_link(element: ET.Element, paths: list[str]) -> str:
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for path in paths:
        found = element.find(path, ns)
        if found is None:
            continue
        href = found.attrib.get("href")
        if href:
            return href.strip()
        if found.text:
            return found.text.strip()
    return ""


def parse_source_feed(xml_bytes: bytes, limit: int = 5) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_bytes)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    items = root.findall("./channel/item")
    if not items:
        items = root.findall("./atom:entry", ns)
    articles = []
    for item in items[:limit]:
        title = feed_first_text(item, ["title", "atom:title"])
        link = feed_first_link(item, ["link", "atom:link"])
        published = feed_first_text(
            item,
            [
                "pubDate",
                "published",
                "updated",
                "dc:date",
                "atom:published",
                "atom:updated",
            ],
        )
        summary = feed_first_text(
            item,
            [
                "description",
                "summary",
                "content:encoded",
                "atom:summary",
                "atom:content",
            ],
        )
        if title or link:
            articles.append(
                {
                    "title": strip_markup(title),
                    "url": safe_public_https_url(link),
                    "published_at": parse_feed_date(published),
                    "summary": strip_markup(summary)[:280],
                }
            )
    return articles


def jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")


def append_jsonl_once(path: Path, record: dict[str, Any], key: str) -> bool:
    value = record.get(key)
    if value is not None:
        for row in jsonl(path):
            if row.get(key) == value:
                return False
    append_jsonl(path, record)
    return True


def iso_from_epoch_seconds(value: Any) -> str | None:
    try:
        epoch = int(float(value))
    except (TypeError, ValueError):
        return None
    if epoch <= 0:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def datetime_from_iso(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def fetch_public_source_context(
    config: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    source_config = source_intelligence_config()
    now = now or datetime.now(UTC)
    lookback_days = int(source_config.get("lookback_days", 7))
    max_total = int(source_config.get("max_source_intelligence_articles_per_run", 6))
    max_per_source = int(source_config.get("max_articles_per_source_per_run", 1))
    cutoff = now - timedelta(days=lookback_days)
    source_rows = []
    articles = []
    for source in source_config.get("sources", []):
        rss = str(source.get("rss") or "")
        row = {
            "id": source.get("id"),
            "name": source.get("name"),
            "url": source.get("url"),
            "rss": rss,
            "status": "no_rss_configured",
            "articles_found": 0,
        }
        if not rss:
            source_rows.append(row)
            continue
        try:
            payload = fetch_public_https_bytes(
                rss,
                headers={
                    "User-Agent": "AI-Investor-SourceRefresh/1.0 (+paper research)"
                },
                timeout=12,
            )
            parsed_articles = parse_source_feed(
                payload, limit=max(5, max_per_source * 3)
            )
            fresh_articles = []
            for article in parsed_articles:
                published_at = datetime_from_iso(article.get("published_at"))
                if published_at is not None and published_at < cutoff:
                    continue
                fresh_articles.append(article)
            for article in fresh_articles[:max_per_source]:
                articles.append(
                    {
                        "source_id": source.get("id"),
                        "source_name": source.get("name"),
                        "source_url": source.get("url"),
                        "source_type": source.get("source_type"),
                        "trust_tier": source.get("trust_tier"),
                        "best_for": source.get("best_for", []),
                        **article,
                    }
                )
            row["status"] = "ok"
            row["articles_found"] = len(fresh_articles)
        except Exception as error:
            row["status"] = "fetch_failed"
            row["error"] = str(error)[:240]
        source_rows.append(row)
    articles = sorted(
        articles,
        key=lambda item: item.get("published_at") or "",
        reverse=True,
    )[:max_total]
    return {
        "schema_version": 1,
        "run_id": f"source-refresh-{now.astimezone(NY).date().isoformat()}",
        "context_date": now.astimezone(NY).date().isoformat(),
        "generated_at": now.isoformat(),
        "lookback_days": lookback_days,
        "sources_checked": len(source_rows),
        "sources_ok": sum(1 for row in source_rows if row.get("status") == "ok"),
        "sources": source_rows,
        "articles": articles,
        "article_count": len(articles),
        "use_policy": (
            "Public source context only. Use for Monday market-regime, sector, "
            "risk, and catalyst framing; never copy-trade or treat as standalone picks."
        ),
    }


def latest_weekend_source_context(market_date: str) -> dict[str, Any] | None:
    try:
        target = date.fromisoformat(market_date)
    except ValueError:
        return None
    candidates = []
    for row in jsonl(WEEKEND_SOURCE_CONTEXT_PATH):
        try:
            context_date = date.fromisoformat(str(row.get("context_date")))
        except ValueError:
            continue
        age_days = (target - context_date).days
        if 0 <= age_days <= int(row.get("lookback_days", 7)) + 1:
            candidates.append(row)
    if not candidates:
        return None
    return sorted(candidates, key=lambda row: row.get("generated_at") or "")[-1]


def prompt_weekend_source_context(record: dict[str, Any] | None) -> dict[str, Any]:
    if not record:
        return {"available": False}
    articles = []
    for article in record.get("articles", [])[:8]:
        articles.append(
            {
                "source_id": article.get("source_id"),
                "source_name": article.get("source_name"),
                "title": article.get("title"),
                "url": article.get("url"),
                "published_at": article.get("published_at"),
                "summary": article.get("summary"),
                "best_for": article.get("best_for", []),
            }
        )
    return {
        "available": True,
        "context_date": record.get("context_date"),
        "generated_at": record.get("generated_at"),
        "article_count": record.get("article_count", len(articles)),
        "use_policy": record.get("use_policy"),
        "articles": articles,
    }


def source_refresh(config: dict[str, Any]) -> None:
    now = datetime.now(UTC)
    context = fetch_public_source_context(config, now=now)
    if any(
        row.get("run_id") == context["run_id"]
        for row in jsonl(WEEKEND_SOURCE_CONTEXT_PATH)
    ):
        print("Source refresh already exists; idempotent skip")
        return
    append_jsonl(WEEKEND_SOURCE_CONTEXT_PATH, context)
    lines = [
        f"# Source refresh — {context['context_date']}",
        "",
        (
            f"Checked {context['sources_checked']} sources; "
            f"{context['sources_ok']} RSS feeds returned successfully; "
            f"{context['article_count']} articles kept."
        ),
        "",
        "Use policy: public context only; not picks, not copy-trading.",
        "",
        "## Articles",
    ]
    if context["articles"]:
        for article in context["articles"]:
            lines.append(
                "- "
                f"{article.get('source_name')}: {article.get('title')} "
                f"({article.get('published_at') or 'date unknown'}) - "
                f"{article.get('url')}"
            )
    else:
        lines.append("- No fresh public RSS articles were captured.")
    (ROOT / f"reports/{context['context_date']}-source-refresh.md").write_text(
        "\n".join(lines) + "\n"
    )
    print(
        f"Source refresh captured {context['article_count']} articles "
        f"from {context['sources_ok']}/{context['sources_checked']} sources"
    )


def carried_capital(config: dict[str, Any], reviews: list[dict[str, Any]]) -> float:
    """Return the most recently completed paper balance, or the initial stake."""
    if reviews:
        latest = reviews[-1].get("portfolio", {}).get("capital_after_gbp")
        if latest is not None:
            return float(latest)
    return float(config["starting_capital_gbp"])


def managed_portfolio_enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("managed_paper_portfolio", {}).get("enabled"))


def latest_completed_market_date(reviews: list[dict[str, Any]]) -> str | None:
    if not reviews:
        return None
    return str(reviews[-1].get("market_date") or "") or None


def initial_portfolio_state(config: dict[str, Any]) -> dict[str, Any]:
    reviews = jsonl(ROOT / "data/reviews.jsonl")
    cash = carried_capital(config, reviews)
    market_date = latest_completed_market_date(reviews)
    timestamp = datetime.now(UTC).isoformat()
    return {
        "schema_version": CURRENT_PORTFOLIO_STATE_SCHEMA_VERSION,
        "mode": "managed_paper_portfolio",
        "base_currency": config.get("base_currency", "GBP"),
        "cash_gbp": round(cash, 4),
        "realized_pnl_gbp": 0.0,
        "unrealized_pnl_gbp": 0.0,
        "equity_gbp": round(cash, 4),
        "open_positions": [],
        "last_market_date": market_date,
        "last_updated": timestamp,
        "notes": (
            "Initialized from the latest completed daily paper balance. "
            "Historical shadow decisions were not backfilled."
        ),
    }


def load_portfolio_state(config: dict[str, Any]) -> dict[str, Any]:
    if PORTFOLIO_STATE_PATH.exists():
        state = json.loads(PORTFOLIO_STATE_PATH.read_text())
    else:
        state = initial_portfolio_state(config)
    state.setdefault("schema_version", 1)
    state.setdefault("mode", "managed_paper_portfolio")
    state.setdefault("base_currency", config.get("base_currency", "GBP"))
    state.setdefault("cash_gbp", float(config["starting_capital_gbp"]))
    state.setdefault("realized_pnl_gbp", 0.0)
    state.setdefault("unrealized_pnl_gbp", 0.0)
    state.setdefault("equity_gbp", float(state.get("cash_gbp", 0.0)))
    state.setdefault("open_positions", [])
    return state


def save_portfolio_state(state: dict[str, Any]) -> None:
    state["schema_version"] = CURRENT_PORTFOLIO_STATE_SCHEMA_VERSION
    PORTFOLIO_STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def summarize_portfolio_state(state: dict[str, Any]) -> dict[str, Any]:
    open_positions = state.get("open_positions", [])
    return {
        "cash_gbp": round(float(state.get("cash_gbp", 0.0)), 4),
        "equity_gbp": round(float(state.get("equity_gbp", 0.0)), 4),
        "realized_pnl_gbp": round(float(state.get("realized_pnl_gbp", 0.0)), 4),
        "unrealized_pnl_gbp": round(float(state.get("unrealized_pnl_gbp", 0.0)), 4),
        "open_positions_count": len(open_positions),
        "open_positions": [
            {
                "position_id": position.get("position_id"),
                "symbol": position.get("symbol"),
                "direction": position.get("direction"),
                "sector": position.get("sector"),
                "opened_market_date": position.get("opened_market_date"),
                "remaining_notional_gbp": round(
                    float(position.get("remaining_notional_gbp", 0.0)), 4
                ),
                "entry_price": position.get("entry_price"),
                "last_price": position.get("last_price"),
                "unrealized_pnl_gbp": round(
                    float(position.get("unrealized_pnl_gbp", 0.0)), 4
                ),
                "intended_holding_days": position.get("intended_holding_days"),
                "thesis": str(position.get("thesis") or "")[:400],
                "daily_trade_thesis": str(
                    position.get("daily_trade_thesis") or ""
                )[:400],
                "multi_day_portfolio_thesis": str(
                    position.get("multi_day_portfolio_thesis") or ""
                )[:500],
                "invalidation_condition": str(
                    position.get("invalidation_condition") or ""
                )[:300],
                "daily_invalidation_condition": str(
                    position.get("daily_invalidation_condition") or ""
                )[:300],
                "portfolio_invalidation_condition": str(
                    position.get("portfolio_invalidation_condition") or ""
                )[:300],
                "same_day_confirmation": str(
                    position.get("same_day_confirmation") or ""
                )[:300],
            }
            for position in open_positions
        ],
    }


def position_signed_return(direction: str, entry_price: float, current_price: float) -> float:
    if entry_price <= 0 or current_price <= 0:
        return 0.0
    raw = current_price / entry_price - 1
    return raw if str(direction).upper() == "LONG" else -raw


def mark_portfolio_to_market(
    state: dict[str, Any],
    quotes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    unrealized = 0.0
    for position in state.get("open_positions", []):
        entry_epoch = position.get("entry_epoch_seconds") or position.get("entry_timestamp")
        if entry_epoch and not position.get("entry_at"):
            position["entry_at"] = iso_from_epoch_seconds(entry_epoch)
        if entry_epoch:
            position["entry_epoch_seconds"] = int(entry_epoch)
        position.pop("entry_timestamp", None)
        quote_row = quotes.get(str(position.get("symbol", "")).upper())
        if not quote_row:
            continue
        current_price = float(quote_row.get("c") or 0.0)
        entry_price = float(position.get("entry_price") or 0.0)
        remaining_notional = float(position.get("remaining_notional_gbp") or 0.0)
        signed_return = position_signed_return(
            str(position.get("direction", "LONG")),
            entry_price,
            current_price,
        )
        position_unrealized = remaining_notional * signed_return
        position["last_price"] = current_price
        quote_epoch = int(quote_row.get("t") or 0)
        position["last_marked_at"] = iso_from_epoch_seconds(quote_epoch)
        position["last_mark_epoch_seconds"] = quote_epoch
        position.pop("last_mark_timestamp", None)
        position["unrealized_pnl_gbp"] = round(position_unrealized, 4)
        position["signed_return_since_entry"] = round(signed_return, 8)
        unrealized += position_unrealized
    state["unrealized_pnl_gbp"] = round(unrealized, 4)
    state["equity_gbp"] = round(float(state.get("cash_gbp", 0.0)) + sum(
        float(position.get("remaining_notional_gbp", 0.0))
        + float(position.get("unrealized_pnl_gbp", 0.0))
        for position in state.get("open_positions", [])
    ), 4)
    return state


def apply_managed_portfolio(
    *,
    market_date: str,
    prediction: dict[str, Any],
    outcomes: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    shadow_actions: list[dict[str, Any]],
    config: dict[str, Any],
    state: dict[str, Any] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Apply paper HOLD/REDUCE/CLOSE decisions to a carried portfolio ledger."""
    if not managed_portfolio_enabled(config):
        return {"enabled": False}

    working_state = copy.deepcopy(state) if state is not None else load_portfolio_state(config)
    review_id = f"postmarket-{market_date}"
    if review_id in set(working_state.get("applied_review_ids", [])):
        marked_state = mark_portfolio_to_market(working_state, quotes)
        existing_events = [
            event
            for event in jsonl(PORTFOLIO_EVENTS_PATH)
            if event.get("review_id") == review_id
        ]
        summary = summarize_portfolio_state(marked_state)
        return {
            "enabled": True,
            "already_applied": True,
            "accounting_policy": (
                "Separate carried paper portfolio. Daily open-to-close results remain "
                "the primary benchmark; this ledger tests multi-day HOLD/REDUCE/CLOSE management."
            ),
            "state_before": summary,
            "state_after": summary,
            "events": existing_events,
        }

    working_state = mark_portfolio_to_market(working_state, quotes)
    before = summarize_portfolio_state(working_state)
    timestamp = datetime.now(UTC).isoformat()
    reduce_fraction = float(
        config.get("managed_paper_portfolio", {}).get("reduce_fraction", 0.5)
    )
    actions_by_symbol = {
        str(item.get("symbol", "")).upper(): item for item in shadow_actions
    }
    events: list[dict[str, Any]] = []

    def add_event(event: dict[str, Any]) -> None:
        event_key_parts = [
            review_id,
            str(event.get("event_type", "")),
            str(event.get("position_id", "")),
            str(event.get("symbol", "")),
            str(event.get("direction", "")),
        ]
        full_event = {
            "schema_version": CURRENT_PORTFOLIO_EVENT_SCHEMA_VERSION,
            "review_id": review_id,
            "idempotency_key": "|".join(event_key_parts),
            "timestamp": timestamp,
            "market_date": market_date,
            **event,
        }
        events.append(full_event)
        if persist:
            append_jsonl_once(PORTFOLIO_EVENTS_PATH, full_event, "idempotency_key")

    # Close or reduce existing positions first. Unmentioned open positions default to HOLD.
    retained_positions = []
    for position in working_state.get("open_positions", []):
        symbol = str(position.get("symbol", "")).upper()
        action = str(actions_by_symbol.get(symbol, {}).get("action", "HOLD")).upper()
        quote_row = quotes.get(symbol, {})
        exit_price = float(quote_row.get("c") or position.get("last_price") or 0.0)
        entry_price = float(position.get("entry_price") or 0.0)
        remaining = float(position.get("remaining_notional_gbp") or 0.0)
        signed_return = position_signed_return(
            str(position.get("direction", "LONG")),
            entry_price,
            exit_price,
        )
        if action == "CLOSE":
            realized = remaining * signed_return
            working_state["cash_gbp"] = float(working_state.get("cash_gbp", 0.0)) + remaining + realized
            working_state["realized_pnl_gbp"] = float(working_state.get("realized_pnl_gbp", 0.0)) + realized
            add_event(
                {
                    "event_type": "CLOSE",
                    "position_id": position.get("position_id"),
                    "symbol": symbol,
                    "direction": position.get("direction"),
                    "notional_gbp": round(remaining, 4),
                    "price": exit_price,
                    "realized_pnl_gbp": round(realized, 4),
                    "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
                }
            )
        elif action == "REDUCE":
            reduction = round(remaining * reduce_fraction, 4)
            realized = reduction * signed_return
            position["remaining_notional_gbp"] = round(remaining - reduction, 4)
            working_state["cash_gbp"] = float(working_state.get("cash_gbp", 0.0)) + reduction + realized
            working_state["realized_pnl_gbp"] = float(working_state.get("realized_pnl_gbp", 0.0)) + realized
            retained_positions.append(position)
            add_event(
                {
                    "event_type": "REDUCE",
                    "position_id": position.get("position_id"),
                    "symbol": symbol,
                    "direction": position.get("direction"),
                    "notional_gbp": reduction,
                    "price": exit_price,
                    "realized_pnl_gbp": round(realized, 4),
                    "remaining_notional_gbp": position["remaining_notional_gbp"],
                    "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
                }
            )
        else:
            retained_positions.append(position)
            add_event(
                {
                    "event_type": "HOLD",
                    "position_id": position.get("position_id"),
                    "symbol": symbol,
                    "direction": position.get("direction"),
                    "notional_gbp": round(remaining, 4),
                    "price": exit_price,
                    "unrealized_pnl_gbp": position.get("unrealized_pnl_gbp", 0.0),
                    "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
                }
            )
    working_state["open_positions"] = retained_positions

    # Open new allocated forecasts, then apply the review action at the close.
    existing_keys = {
        (str(position.get("symbol", "")).upper(), str(position.get("direction", "")).upper())
        for position in working_state.get("open_positions", [])
    }
    for outcome in outcomes:
        symbol = str(outcome["symbol"]).upper()
        direction = str(outcome["direction"]).upper()
        action = str(actions_by_symbol.get(symbol, {}).get("action", "CLOSE")).upper()
        if not outcome.get("allocated"):
            continue
        if (symbol, direction) in existing_keys:
            continue
        desired_notional = float(outcome.get("notional_gbp") or 0.0)
        available_cash = float(working_state.get("cash_gbp", 0.0))
        open_notional = round(min(desired_notional, max(0.0, available_cash)), 4)
        if open_notional <= 0:
            add_event(
                {
                    "event_type": "SKIP_OPEN_NO_CASH",
                    "symbol": symbol,
                    "direction": direction,
                    "desired_notional_gbp": round(desired_notional, 4),
                    "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
                }
            )
            continue
        entry_price = float(outcome.get("paper_entry_price") or quotes[symbol]["o"])
        entry_epoch = int(
            outcome.get("paper_entry_epoch_seconds")
            or outcome.get("paper_entry_timestamp")
            or quotes[symbol].get("t")
            or 0
        )
        position_id = f"{symbol}-{direction}-{market_date}"
        position = {
            "position_id": position_id,
            "symbol": symbol,
            "direction": direction,
            "sector": outcome.get("sector"),
            "opened_market_date": market_date,
            "entry_price": entry_price,
            "entry_at": outcome.get("paper_entry_at") or iso_from_epoch_seconds(entry_epoch),
            "entry_epoch_seconds": entry_epoch,
            "remaining_notional_gbp": open_notional,
            "intended_holding_days": outcome.get("intended_holding_days"),
            "thesis": outcome.get("thesis"),
            "daily_trade_thesis": outcome.get("daily_trade_thesis"),
            "multi_day_portfolio_thesis": outcome.get("multi_day_portfolio_thesis"),
            "invalidation_condition": outcome.get("invalidation_condition"),
            "daily_invalidation_condition": outcome.get(
                "daily_invalidation_condition"
            ),
            "portfolio_invalidation_condition": outcome.get(
                "portfolio_invalidation_condition"
            ),
            "same_day_confirmation": outcome.get("same_day_confirmation"),
            "latest_action": action,
        }
        working_state["cash_gbp"] = round(available_cash - open_notional, 4)
        add_event(
            {
                "event_type": "OPEN",
                "position_id": position_id,
                "symbol": symbol,
                "direction": direction,
                "notional_gbp": open_notional,
                "price": entry_price,
                "action_that_keeps_it_open": action,
                "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
            }
        )
        close_price = float(quotes[symbol].get("c") or entry_price)
        signed_return = position_signed_return(direction, entry_price, close_price)
        if action == "CLOSE":
            realized = open_notional * signed_return
            working_state["cash_gbp"] = round(
                float(working_state.get("cash_gbp", 0.0)) + open_notional + realized,
                4,
            )
            working_state["realized_pnl_gbp"] = round(
                float(working_state.get("realized_pnl_gbp", 0.0)) + realized,
                4,
            )
            add_event(
                {
                    "event_type": "CLOSE",
                    "position_id": position_id,
                    "symbol": symbol,
                    "direction": direction,
                    "notional_gbp": open_notional,
                    "price": close_price,
                    "realized_pnl_gbp": round(realized, 4),
                    "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
                }
            )
        elif action == "REDUCE":
            reduction = round(open_notional * reduce_fraction, 4)
            realized = reduction * signed_return
            position["remaining_notional_gbp"] = round(open_notional - reduction, 4)
            working_state["cash_gbp"] = round(
                float(working_state.get("cash_gbp", 0.0)) + reduction + realized,
                4,
            )
            working_state["realized_pnl_gbp"] = round(
                float(working_state.get("realized_pnl_gbp", 0.0)) + realized,
                4,
            )
            working_state.setdefault("open_positions", []).append(position)
            existing_keys.add((symbol, direction))
            add_event(
                {
                    "event_type": "REDUCE",
                    "position_id": position_id,
                    "symbol": symbol,
                    "direction": direction,
                    "notional_gbp": reduction,
                    "price": close_price,
                    "realized_pnl_gbp": round(realized, 4),
                    "remaining_notional_gbp": position["remaining_notional_gbp"],
                    "rationale": actions_by_symbol.get(symbol, {}).get("rationale"),
                }
            )
        else:
            working_state.setdefault("open_positions", []).append(position)
            existing_keys.add((symbol, direction))

    working_state = mark_portfolio_to_market(working_state, quotes)
    working_state["cash_gbp"] = round(float(working_state.get("cash_gbp", 0.0)), 4)
    working_state["realized_pnl_gbp"] = round(
        float(working_state.get("realized_pnl_gbp", 0.0)), 4
    )
    working_state["last_market_date"] = market_date
    working_state["last_updated"] = timestamp
    applied_review_ids = list(working_state.get("applied_review_ids", []))
    if review_id not in applied_review_ids:
        applied_review_ids.append(review_id)
    working_state["applied_review_ids"] = applied_review_ids
    working_state["schema_version"] = CURRENT_PORTFOLIO_STATE_SCHEMA_VERSION
    after = summarize_portfolio_state(working_state)
    if persist:
        save_portfolio_state(working_state)
    return {
        "enabled": True,
        "accounting_policy": (
            "Separate carried paper portfolio. Daily open-to-close results remain "
            "the primary benchmark; this ledger tests multi-day HOLD/REDUCE/CLOSE management."
        ),
        "state_before": before,
        "state_after": after,
        "events": events,
    }


def openai_usage(response: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Extract billable usage and estimate its GBP cost at configured rates."""
    usage = response.get("usage", {})
    input_tokens = int(usage.get("input_tokens", 0))
    cached_tokens = int(
        usage.get("input_tokens_details", {}).get("cached_tokens", 0)
    )
    output_tokens = int(usage.get("output_tokens", 0))
    reasoning_tokens = int(
        usage.get("output_tokens_details", {}).get("reasoning_tokens", 0)
    )
    web_search_calls = sum(
        item.get("type") == "web_search_call" for item in response.get("output", [])
    )
    model = str(
        response.get("model") or os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
    )
    price_key = next(
        (
            name
            for name in sorted(
                OPENAI_TOKEN_PRICES_USD_PER_MILLION, key=len, reverse=True
            )
            if model.startswith(name)
        ),
        None,
    )
    prices = OPENAI_TOKEN_PRICES_USD_PER_MILLION.get(price_key or "", {})
    raw_estimated_cost_usd = None
    estimated_cost_usd = None
    estimated_cost_gbp = None
    if prices:
        regular_input = max(0, input_tokens - cached_tokens)
        search_price = float(
            config["openai_cost_reporting"]["web_search_usd_per_call"]
        )
        adjustment_factor = float(
            config["openai_cost_reporting"].get("dashboard_adjustment_factor", 1.0)
        )
        raw_estimated_cost_usd = (
            regular_input * prices["input"]
            + cached_tokens * prices["cached_input"]
            + output_tokens * prices["output"]
        ) / 1_000_000 + web_search_calls * search_price
        estimated_cost_usd = raw_estimated_cost_usd * adjustment_factor
        estimated_cost_gbp = estimated_cost_usd * float(
            config["openai_cost_reporting"]["usd_to_gbp"]
        )
    return {
        "model": model,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens_in_output": reasoning_tokens,
        "web_search_calls": web_search_calls,
        "raw_estimated_cost_usd": (
            round(raw_estimated_cost_usd, 6)
            if raw_estimated_cost_usd is not None
            else None
        ),
        "estimated_cost_usd": (
            round(estimated_cost_usd, 6) if estimated_cost_usd is not None else None
        ),
        "estimated_cost_gbp": (
            round(estimated_cost_gbp, 6) if estimated_cost_gbp is not None else None
        ),
        "pricing_verified_date": config["openai_cost_reporting"][
            "pricing_verified_date"
        ],
        "usd_to_gbp_assumption": config["openai_cost_reporting"]["usd_to_gbp"],
        "dashboard_adjustment_factor": config["openai_cost_reporting"].get(
            "dashboard_adjustment_factor", 1.0
        ),
        "cost_source": "dashboard-calibrated estimate",
    }


def combine_openai_usage(usages: list[dict[str, Any]]) -> dict[str, Any]:
    valid_raw_costs_usd = [row.get("raw_estimated_cost_usd") for row in usages]
    valid_costs_usd = [row.get("estimated_cost_usd") for row in usages]
    valid_costs_gbp = [row.get("estimated_cost_gbp") for row in usages]
    cost_available = bool(usages) and all(value is not None for value in valid_costs_gbp)
    return {
        "calls": len(usages),
        "input_tokens": sum(int(row.get("input_tokens", 0)) for row in usages),
        "cached_input_tokens": sum(
            int(row.get("cached_input_tokens", 0)) for row in usages
        ),
        "output_tokens": sum(int(row.get("output_tokens", 0)) for row in usages),
        "reasoning_tokens_in_output": sum(
            int(row.get("reasoning_tokens_in_output", 0)) for row in usages
        ),
        "web_search_calls": sum(
            int(row.get("web_search_calls", 0)) for row in usages
        ),
        "raw_estimated_cost_usd": (
            round(sum(float(value) for value in valid_raw_costs_usd), 6)
            if bool(usages)
            and all(value is not None for value in valid_raw_costs_usd)
            else None
        ),
        "estimated_cost_usd": (
            round(sum(float(value) for value in valid_costs_usd), 6)
            if cost_available
            else None
        ),
        "estimated_cost_gbp": (
            round(sum(float(value) for value in valid_costs_gbp), 6)
            if cost_available
            else None
        ),
        "cost_source": (
            usages[-1].get("cost_source", "estimated") if usages else "estimated"
        ),
        "usd_to_gbp_assumption": (
            usages[-1].get("usd_to_gbp_assumption") if usages else None
        ),
        "dashboard_adjustment_factor": (
            usages[-1].get("dashboard_adjustment_factor") if usages else None
        ),
    }


def unique_symbols(symbols: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for symbol in symbols:
        normalized = str(symbol).upper()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def opportunity_discovery_config(config: dict[str, Any]) -> dict[str, Any]:
    return config.get("opportunity_discovery", {})


def finnhub_expanded_discovery_config(config: dict[str, Any]) -> dict[str, Any]:
    return config.get("finnhub_expanded_discovery", {})


def opportunity_discovery_enabled(config: dict[str, Any]) -> bool:
    return bool(opportunity_discovery_config(config).get("enabled", False))


def finnhub_expanded_discovery_enabled(config: dict[str, Any]) -> bool:
    return bool(finnhub_expanded_discovery_config(config).get("enabled", False))


def discovery_symbols_for_date(config: dict[str, Any], market_date: str) -> list[str]:
    discovery = opportunity_discovery_config(config)
    if not discovery.get("enabled", False):
        return []
    core = set(unique_symbols(config["universe"]))
    watchlist = [
        symbol
        for symbol in unique_symbols(discovery.get("watchlist", []))
        if symbol not in core
    ]
    maximum = int(discovery.get("max_daily_watchlist_symbols", 0))
    if maximum <= 0 or not watchlist:
        return []
    selected = [
        symbol
        for symbol in unique_symbols(discovery.get("priority_symbols", []))
        if symbol in watchlist
    ][:maximum]
    remaining = [symbol for symbol in watchlist if symbol not in selected]
    if remaining and len(selected) < maximum:
        try:
            offset = date.fromisoformat(market_date).toordinal() % len(remaining)
        except ValueError:
            offset = 0
        rotated = remaining[offset:] + remaining[:offset]
        selected.extend(rotated[: maximum - len(selected)])
    return selected[:maximum]


def finnhub_expanded_symbols_for_date(
    config: dict[str, Any], market_date: str, excluded_symbols: list[str] | None = None
) -> list[str]:
    expanded = finnhub_expanded_discovery_config(config)
    if not expanded.get("enabled", False):
        return []
    core = set(unique_symbols(config["universe"]))
    excluded = core | set(unique_symbols(excluded_symbols or []))
    watchlist = [
        symbol
        for symbol in unique_symbols(opportunity_discovery_config(config).get("watchlist", []))
        if symbol not in excluded
    ]
    maximum = int(expanded.get("max_daily_symbols", 0))
    if maximum <= 0 or not watchlist:
        return []
    try:
        offset = (date.fromisoformat(market_date).toordinal() * 3) % len(watchlist)
    except ValueError:
        offset = 0
    rotated = watchlist[offset:] + watchlist[:offset]
    return rotated[:maximum]


def active_research_symbols(config: dict[str, Any], market_date: str) -> list[str]:
    alpha_discovery = discovery_symbols_for_date(config, market_date)
    finnhub_discovery = finnhub_expanded_symbols_for_date(
        config, market_date, alpha_discovery
    )
    return unique_symbols(config["universe"] + alpha_discovery + finnhub_discovery)


def forecastable_symbols(config: dict[str, Any]) -> set[str]:
    return set(
        unique_symbols(
            config["universe"]
            + opportunity_discovery_config(config).get("watchlist", [])
        )
    )


def symbol_scope(config: dict[str, Any], symbol: str, discovery_symbols: list[str]) -> str:
    normalized = str(symbol).upper()
    if normalized in set(discovery_symbols):
        return "opportunity_watchlist"
    if normalized in set(unique_symbols(config["universe"])):
        return "core_universe"
    return "outside_configured_scope"


def watchlist_allocations_allowed(config: dict[str, Any], completed: int) -> bool:
    discovery = opportunity_discovery_config(config)
    if not discovery.get("enabled", False):
        return False
    threshold = int(discovery.get("allow_watchlist_allocations_after_completed_sessions", 20))
    return completed >= threshold


def collect_histories(
    config: dict[str, Any],
    symbols: list[str] | None = None,
    *,
    request_date: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    histories = {}
    requested_symbols = unique_symbols(symbols or config["universe"])
    budget = int(config.get("data_quality", {}).get("alpha_vantage_daily_request_budget", 10))
    if len(requested_symbols) > budget:
        raise RuntimeError(
            "Alpha Vantage request budget would be exceeded: "
            f"{len(requested_symbols)} symbols requested with a budget of {budget}"
        )
    normalized_request_date = alpha_vantage_request_date(request_date)
    used = alpha_vantage_requests_used(normalized_request_date)
    if used + len(requested_symbols) > budget:
        raise RuntimeError(
            "Alpha Vantage daily request budget would be exceeded for "
            f"{normalized_request_date}: {used} already reserved plus "
            f"{len(requested_symbols)} requested, budget {budget}"
        )
    for index, symbol in enumerate(requested_symbols):
        try:
            histories[symbol] = alphavantage_daily(
                symbol,
                config,
                request_date=normalized_request_date,
            )
        except Exception as error:
            print(f"History unavailable for {symbol}: {str(error)[:240]}")
        if index < len(requested_symbols) - 1:
            time.sleep(13)
    return histories


def collect_finnhub_histories(
    config: dict[str, Any], symbols: list[str] | None = None
) -> dict[str, list[dict[str, Any]]]:
    histories = {}
    expanded = finnhub_expanded_discovery_config(config)
    requested_symbols = unique_symbols(symbols or [])
    budget = int(config.get("data_quality", {}).get("finnhub_daily_candle_request_budget", 0))
    if budget > 0 and len(requested_symbols) > budget:
        requested_symbols = requested_symbols[:budget]
    minimum = int(expanded.get("minimum_history_sessions", 60))
    pause = float(config.get("data_quality", {}).get("finnhub_request_pause_seconds", 0))
    for index, symbol in enumerate(requested_symbols):
        try:
            bars = finnhub_daily_candles(symbol)
            if len(bars) >= minimum:
                histories[symbol] = bars
            else:
                print(
                    f"Finnhub candle history thin for {symbol}: "
                    f"{len(bars)}/{minimum} sessions"
                )
        except Exception as error:
            print(f"Finnhub candle history unavailable for {symbol}: {str(error)[:240]}")
        if pause > 0 and index < len(requested_symbols) - 1:
            time.sleep(pause)
    return histories


def save_histories(histories: dict[str, list[dict[str, Any]]]) -> None:
    path = ROOT / "data/historical_daily.jsonl"
    existing = {
        (row["date"], row["symbol"]): row
        for row in jsonl(path)
    }
    for symbol, bars in histories.items():
        for bar in bars:
            existing[(bar["date"], symbol)] = {
                "date": bar["date"],
                "symbol": symbol,
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "close": bar["close"],
                "volume": bar["volume"],
                "provider": "Alpha Vantage",
            }
    records = [existing[key] for key in sorted(existing)]
    path.write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in records)
    )


def bootstrap_history(config: dict[str, Any]) -> None:
    histories = collect_histories(config)
    save_histories(histories)
    print(
        f"Saved {sum(len(rows) for rows in histories.values())} "
        f"daily bars across {len(histories)} symbols"
    )


def cached_histories(
    config: dict[str, Any], symbols: list[str] | None = None
) -> dict[str, list[dict[str, Any]]]:
    grouped = {symbol: [] for symbol in unique_symbols(symbols or config["universe"])}
    for row in jsonl(ROOT / "data/historical_daily.jsonl"):
        if row["symbol"] in grouped:
            grouped[row["symbol"]].append(row)
    return {symbol: rows for symbol, rows in grouped.items() if rows}


def parse_hours(value: str) -> tuple[str, str]:
    value = value.strip()
    if not value:
        return "09:30", "16:00"
    first = value.split(",", 1)[0].strip()
    opened, closed = (part.strip()[:5] for part in first.split("-", 1))
    return opened, closed


def today_session() -> tuple[str, dict[str, Any] | None]:
    market_date = datetime.now(NY).date().isoformat()
    if datetime.now(NY).weekday() >= 5:
        return market_date, None
    holidays = finnhub("/stock/market-holiday", {"exchange": "US"})
    holiday = next(
        (row for row in holidays.get("data", []) if row.get("atDate") == market_date),
        None,
    )
    if holiday and not holiday.get("tradingHour", "").strip():
        return market_date, None
    opened, closed = parse_hours(holiday.get("tradingHour", "") if holiday else "")
    return market_date, {
        "open": opened,
        "close": closed,
        "holiday": holiday,
        "provider": "Finnhub",
    }


def session_time(market_date: str, hhmm: str) -> datetime:
    return datetime.fromisoformat(f"{market_date}T{hhmm}:00").replace(tzinfo=NY)


def assert_run_window(mode: str, market_date: str, session: dict[str, Any] | None) -> None:
    if not session:
        print(f"{market_date} is not a US trading day; clean skip")
        raise SystemExit(0)
    now = datetime.now(NY)
    opened = session_time(market_date, session["open"])
    closed = session_time(market_date, session["close"])
    if mode == "premarket" and now < opened - timedelta(minutes=90):
        print("Fallback premarket run arrived too early; clean skip")
        raise SystemExit(0)
    if mode == "premarket" and now >= opened:
        print("Premarket run arrived after the open; clean skip to prevent look-ahead")
        raise SystemExit(0)
    if mode == "late-start" and not (opened <= now < closed):
        print("Late-start mode requires an open regular market session; clean skip")
        raise SystemExit(0)
    if mode == "postmarket" and now < session_time(market_date, session["close"]):
        raise SystemExit("Postmarket run arrived before the close; refusing early scoring")


def quote(symbol: str) -> dict[str, Any]:
    result = finnhub("/quote", {"symbol": symbol})
    required = ("c", "o", "pc", "t")
    if any(key not in result for key in required) or float(result.get("c", 0)) <= 0:
        raise RuntimeError(f"Invalid Finnhub quote for {symbol}")
    return result


def quote_universe(
    config: dict[str, Any],
    symbols: list[str] | None = None,
    *,
    min_coverage: float = 0.95,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    requested_symbols = unique_symbols(symbols or config["universe"])
    pause = float(config.get("data_quality", {}).get("finnhub_request_pause_seconds", 0))
    for index, symbol in enumerate(requested_symbols):
        try:
            results[symbol] = quote(symbol)
        except Exception as error:
            print(f"Quote unavailable for {symbol}: {type(error).__name__}")
        if pause > 0 and index < len(requested_symbols) - 1:
            time.sleep(pause)
    required = math.ceil(min_coverage * len(requested_symbols))
    if len(results) < required:
        raise RuntimeError(
            f"Only {len(results)}/{len(requested_symbols)} Finnhub quotes passed; "
            f"{required} required"
        )
    return results


def quote_symbols_best_effort(
    config: dict[str, Any], symbols: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    requested_symbols = unique_symbols(symbols or [])
    budget = int(config.get("data_quality", {}).get("finnhub_quote_request_budget", 0))
    if budget > 0 and len(requested_symbols) > budget:
        requested_symbols = requested_symbols[:budget]
    pause = float(config.get("data_quality", {}).get("finnhub_request_pause_seconds", 0))
    for index, symbol in enumerate(requested_symbols):
        try:
            results[symbol] = quote(symbol)
        except Exception as error:
            print(
                f"Optional Finnhub quote unavailable for {symbol}: "
                f"{type(error).__name__}"
            )
        if pause > 0 and index < len(requested_symbols) - 1:
            time.sleep(pause)
    return results


def market_features(
    config: dict[str, Any],
    quotes: dict[str, dict[str, Any]],
    histories: dict[str, list[dict[str, Any]]],
    *,
    discovery_symbols: list[str] | None = None,
    market_date: str | None = None,
) -> list[dict[str, Any]]:
    features = []
    discovery_symbols = discovery_symbols or []
    for symbol, item in quotes.items():
        bars = histories.get(symbol, [])
        closes = [float(bar["close"]) for bar in bars]
        intraday = [
            bar["close"] / bar["open"] - 1
            for bar in bars[-20:]
            if float(bar["open"]) > 0
        ]

        def momentum(sessions: int) -> float | None:
            if len(closes) <= sessions or closes[-sessions - 1] <= 0:
                return None
            return round(100 * (closes[-1] / closes[-sessions - 1] - 1), 3)

        quote_epoch = int(item["t"])
        quote_observed_at = iso_from_epoch_seconds(quote_epoch)
        quote_session_date = (
            datetime.fromtimestamp(quote_epoch, tz=NY).date().isoformat()
            if quote_epoch > 0
            else None
        )
        quote_is_current_session = (
            None if market_date is None else quote_session_date == market_date
        )
        quote_change_pct = None
        if float(item.get("pc") or 0) > 0:
            quote_change_pct = round(
                100 * (float(item["c"]) / float(item["pc"]) - 1),
                3,
            )

        features.append(
            {
                "symbol": symbol,
                "sector": config["symbol_sectors"][symbol],
                "universe_scope": symbol_scope(config, symbol, discovery_symbols),
                "history_provider": (
                    bars[-1].get("provider", "Alpha Vantage") if bars else None
                ),
                "quote_provider": "Finnhub quote",
                "previous_close": item["pc"],
                "latest_price": item["c"],
                "quote_observed_at": quote_observed_at,
                "quote_epoch_seconds": quote_epoch,
                "quote_session_date": quote_session_date,
                "quote_is_current_session": quote_is_current_session,
                "quote_freshness": (
                    "unknown"
                    if quote_is_current_session is None
                    else (
                        "current_session"
                        if quote_is_current_session
                        else "prior_session_context"
                    )
                ),
                "quote_change_pct": quote_change_pct,
                "return_5d_pct": momentum(5),
                "return_20d_pct": momentum(20),
                "return_60d_pct": momentum(60),
                "intraday_vol_20d_pct": (
                    round(100 * statistics.stdev(intraday), 3)
                    if len(intraday) >= 2
                    else None
                ),
                "alpha_vantage_history_sessions": (
                    len(bars)
                    if bars
                    and not str(bars[-1].get("provider", "")).startswith("Finnhub")
                    else 0
                ),
                "finnhub_history_sessions": (
                    len(bars)
                    if bars
                    and str(bars[-1].get("provider", "")).startswith("Finnhub")
                    else 0
                ),
                "history_last_date": bars[-1]["date"] if bars else None,
            }
        )
    return features


def bounded_score(value: float | None, low: float, high: float) -> float:
    """Map a signal to 0-100 while safely treating missing values as neutral."""
    if value is None or high <= low:
        return 50.0
    return max(0.0, min(100.0, 100.0 * (float(value) - low) / (high - low)))


def inverse_bounded_score(value: float | None, low: float, high: float) -> float:
    return 100.0 - bounded_score(value, low, high)


def learning_component(
    learning_state: dict[str, Any],
    *,
    symbol: str,
    sector: str,
    direction: str,
) -> tuple[float, list[str]]:
    """Turn empirical learning stats into a conservative 0-100 signal."""
    reasons: list[str] = []
    weighted_scores: list[tuple[float, float]] = []

    def add(scope: str, name: str, weight: float) -> None:
        block = learning_state.get(scope, {}).get(name, {})
        observations = int(float(block.get("forecasts", block.get("observations", 0)) or 0))
        if observations <= 0:
            return
        hit_rate = block.get("hit_rate")
        mean_return = float(block.get("mean_signed_return", 0.0) or 0.0)
        score_parts = []
        if hit_rate is not None:
            score_parts.append(bounded_score(float(hit_rate), 0.35, 0.65))
        score_parts.append(bounded_score(100 * mean_return, -1.0, 1.0))
        evidence_scale = min(1.0, observations / 20.0)
        score = statistics.mean(score_parts)
        weighted_scores.append((score, weight * evidence_scale))
        reasons.append(
            f"{scope.replace('by_', '')} {name}: {observations} obs, "
            f"hit {float(hit_rate or 0):.0%}, mean signed {100 * mean_return:.2f}%"
        )

    add("by_symbol", symbol, 0.40)
    add("by_sector", sector, 0.25)
    add("by_direction", direction, 0.25)
    if not weighted_scores:
        return 50.0, ["no live empirical history yet"]
    total_weight = sum(weight for _, weight in weighted_scores)
    if total_weight <= 0:
        return 50.0, ["empirical history too thin to move score"]
    score = sum(score * weight for score, weight in weighted_scores) / total_weight
    return round(score, 2), reasons[:3]


def source_relevance_component(
    source_config: dict[str, Any],
    *,
    symbol: str,
    sector: str,
    source_forward_scores: dict[str, Any] | None = None,
) -> tuple[float, list[str], list[dict[str, Any]]]:
    """Score whether curated public sources are likely useful for this name."""
    haystacks = []
    matched: list[str] = []
    scored_matches: list[dict[str, Any]] = []
    source_forward_scores = source_forward_scores or {}
    sector_terms = {
        "Technology": ["technology", "semiconductors", "AI", "mega-cap tech", symbol],
        "Consumer": ["consumer", "discretionary", symbol],
        "Communication": ["technology", "platform", "media", symbol],
        "Financials": ["financial", "banks", "rates", "earnings", symbol],
        "Energy": ["energy", "oil", "macro", symbol],
        "Healthcare": ["healthcare", "biotech", symbol],
        "Broad market": ["market regime", "breadth", "macro", "risk", symbol],
    }.get(sector, [sector, symbol])
    needles = [term.lower() for term in sector_terms]
    for source in source_config.get("sources", []):
        text = " ".join(
            str(value)
            for value in (
                source.get("id", ""),
                source.get("name", ""),
                source.get("source_type", ""),
                " ".join(source.get("best_for", [])),
                source.get("notes", ""),
            )
        ).lower()
        haystacks.append(text)
        if any(needle in text for needle in needles):
            matched.append(str(source.get("id")))
            tracking = source.get("performance_tracking", {})
            if tracking.get("published_stock_score_available") or tracking.get(
                "published_win_rate_available"
            ):
                source_id = str(source.get("id"))
                forward = source_forward_scores.get(source_id, {})
                scored_matches.append(
                    {
                        "source_id": source_id,
                        "metric_names": tracking.get("metric_names", []),
                        "metric_scope": tracking.get("metric_scope", "unknown"),
                        "published_win_rate_available": bool(
                            tracking.get("published_win_rate_available", False)
                        ),
                        "published_average_return_available": bool(
                            tracking.get("published_average_return_available", False)
                        ),
                        "published_stock_score_available": bool(
                            tracking.get("published_stock_score_available", False)
                        ),
                        "published_metric_confidence": tracking.get(
                            "published_metric_confidence", "unknown"
                        ),
                        "preferred_horizon_sessions": tracking.get(
                            "preferred_horizon_sessions"
                        ),
                        "backtest_or_live_note": tracking.get(
                            "backtest_or_live_note", ""
                        ),
                        "our_forward_uses": forward.get("uses", 0),
                        "our_forward_help_rate": forward.get("help_rate"),
                        "our_forward_mean_signed_return": forward.get(
                            "mean_signed_return"
                        ),
                    }
                )
    score = min(100.0, 45.0 + 8.0 * len(matched))
    score += min(18.0, 6.0 * len(scored_matches))
    if not matched and haystacks:
        score = 50.0
    return (
        round(min(100.0, score), 2),
        matched[:5] or ["general market sources only"],
        scored_matches[:5],
    )


def source_signal_quality(scored_matches: list[dict[str, Any]]) -> dict[str, Any]:
    if not scored_matches:
        return {
            "label": "unscored_sources_only",
            "score": 50.0,
            "horizon_alignment": "unknown",
            "notes": ["No public source score/rating found for this setup."],
        }
    scores = []
    notes = []
    horizons = []
    for match in scored_matches:
        score = 50.0
        confidence = str(match.get("published_metric_confidence", "unknown")).lower()
        if confidence == "high":
            score += 15
        elif confidence == "medium":
            score += 8
        elif "low" in confidence:
            score += 2
        if match.get("published_win_rate_available"):
            score += 10
        if match.get("published_average_return_available"):
            score += 6
        if match.get("published_stock_score_available"):
            score += 5
        if "backtest" in str(match.get("backtest_or_live_note", "")).lower():
            score -= 6
        uses = int(float(match.get("our_forward_uses", 0) or 0))
        help_rate = match.get("our_forward_help_rate")
        if uses >= 5 and help_rate is not None:
            score += bounded_score(float(help_rate), 0.35, 0.65) / 10 - 5
        scores.append(max(0.0, min(100.0, score)))
        if match.get("preferred_horizon_sessions"):
            horizons.append(int(match["preferred_horizon_sessions"]))
        notes.append(
            f"{match.get('source_id')}: {', '.join(match.get('metric_names', [])[:3])}"
        )
    max_horizon = max(horizons) if horizons else None
    if max_horizon and max_horizon > 20:
        horizon_alignment = "multi_day_hold_context"
    elif max_horizon and max_horizon > 1:
        horizon_alignment = "swing_context"
    else:
        horizon_alignment = "same_day_or_unknown"
    mean_score = round(statistics.mean(scores), 2)
    if mean_score >= 70:
        label = "strong_scored_source_support"
    elif mean_score >= 58:
        label = "useful_scored_source_support"
    else:
        label = "weak_or_backtest_only_source_support"
    return {
        "label": label,
        "score": mean_score,
        "horizon_alignment": horizon_alignment,
        "notes": notes[:5],
    }


def source_forward_usefulness(
    predictions: list[dict[str, Any]], reviews: list[dict[str, Any]]
) -> dict[str, Any]:
    """Build a lightweight live paper source leaderboard from existing ledgers."""
    outcomes_by_date = {
        review.get("market_date"): {
            outcome.get("symbol"): outcome for outcome in review.get("outcomes", [])
        }
        for review in reviews
    }
    rows: dict[str, dict[str, Any]] = {}

    def ensure(source_id: str) -> dict[str, Any]:
        if source_id not in rows:
            rows[source_id] = {
                "source_id": source_id,
                "uses": 0,
                "helped": 0,
                "hurt": 0,
                "neutral": 0,
                "signed_return_sum": 0.0,
                "mean_signed_return": None,
                "help_rate": None,
            }
        return rows[source_id]

    for prediction in predictions:
        market_date = prediction.get("market_date")
        outcomes = outcomes_by_date.get(market_date, {})
        for source in prediction.get("sources", []):
            source_id = str(source.get("id") or source.get("publisher") or "").strip()
            if not source_id:
                continue
            row = ensure(source_id)
            row["uses"] += 1
            used_for = source.get("used_for", [])
            symbol_outcomes = [
                outcomes[item]
                for item in used_for
                if isinstance(item, str) and item in outcomes
            ]
            if not symbol_outcomes:
                row["neutral"] += 1
                continue
            if any(item.get("hit") for item in symbol_outcomes):
                row["helped"] += 1
            else:
                row["hurt"] += 1
            row["signed_return_sum"] += sum(
                float(item.get("signed_return", 0.0) or 0.0)
                for item in symbol_outcomes
            ) / len(symbol_outcomes)
    for row in rows.values():
        decisive = row["helped"] + row["hurt"]
        if decisive:
            row["help_rate"] = round(row["helped"] / decisive, 4)
        if row["uses"]:
            row["mean_signed_return"] = round(row["signed_return_sum"] / row["uses"], 8)
    return rows


def technical_agreement(
    *,
    direction: str,
    momentum: float,
    relative: float,
    gap: float,
    volatility_risk: float,
    gap_pct: float | None,
) -> dict[str, Any]:
    components = {
        "momentum": momentum,
        "relative_strength_vs_spy": relative,
        "gap_context": gap,
    }
    aligned = [name for name, score in components.items() if score >= 58]
    opposed = [name for name, score in components.items() if score <= 42]
    contradiction_flags = []
    if aligned and opposed:
        contradiction_flags.append("price signals disagree across horizons")
    if volatility_risk < 35:
        contradiction_flags.append("volatility makes same-day signal fragile")
    if gap_pct is not None and abs(gap_pct) > 1.5:
        contradiction_flags.append("large gap requires fresh catalyst confirmation")
    if len(aligned) >= 2 and not opposed:
        label = "high_agreement"
    elif len(aligned) >= 2:
        label = "mixed_agreement"
    elif opposed:
        label = "conflicted"
    else:
        label = "neutral"
    return {
        "direction": direction,
        "label": label,
        "aligned_components": aligned,
        "opposed_components": opposed,
        "contradiction_flags": contradiction_flags,
    }


def build_candidate_prescreen(
    config: dict[str, Any],
    features: list[dict[str, Any]],
    learning_state: dict[str, Any],
    source_config: dict[str, Any],
    source_forward_scores: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prescreen_config = config.get("candidate_prescreen", {})
    if not prescreen_config.get("enabled", False):
        return {"enabled": False}
    weights = prescreen_config.get("weights", {})
    spy = next((item for item in features if item.get("symbol") == "SPY"), {})

    def feature_value(item: dict[str, Any], key: str) -> float | None:
        value = item.get(key)
        return float(value) if value is not None else None

    scored: list[dict[str, Any]] = []
    for item in features:
        symbol = str(item["symbol"])
        sector = str(item["sector"])
        quote_is_current_session = item.get("quote_is_current_session")
        gap_pct = None
        if (
            quote_is_current_session is not False
            and float(item.get("previous_close") or 0) > 0
        ):
            gap_pct = 100 * (
                float(item["latest_price"]) / float(item["previous_close"]) - 1
            )
        momentum_long = statistics.mean(
            [
                bounded_score(feature_value(item, "return_5d_pct"), -4.0, 4.0),
                bounded_score(feature_value(item, "return_20d_pct"), -10.0, 10.0),
                bounded_score(feature_value(item, "return_60d_pct"), -18.0, 18.0),
            ]
        )
        momentum_short = 100.0 - momentum_long
        rel_values = []
        for key, low, high in (
            ("return_5d_pct", -4.0, 4.0),
            ("return_20d_pct", -10.0, 10.0),
            ("return_60d_pct", -18.0, 18.0),
        ):
            current = feature_value(item, key)
            spy_value = feature_value(spy, key)
            rel_values.append(
                bounded_score(
                    None if current is None or spy_value is None else current - spy_value,
                    low,
                    high,
                )
            )
        relative_long = statistics.mean(rel_values)
        relative_short = 100.0 - relative_long
        gap_long = bounded_score(gap_pct, -1.5, 1.5)
        gap_short = 100.0 - gap_long
        volatility = feature_value(item, "intraday_vol_20d_pct")
        volatility_risk = inverse_bounded_score(volatility, 0.4, 3.5)
        source_score, source_matches, scored_source_matches = source_relevance_component(
            source_config,
            symbol=symbol,
            sector=sector,
            source_forward_scores=source_forward_scores,
        )
        source_quality = source_signal_quality(scored_source_matches)

        directions: dict[str, dict[str, Any]] = {}
        for direction, momentum, relative, gap in (
            ("LONG", momentum_long, relative_long, gap_long),
            ("SHORT", momentum_short, relative_short, gap_short),
        ):
            empirical_score, empirical_reasons = learning_component(
                learning_state,
                symbol=symbol,
                sector=sector,
                direction=direction,
            )
            composite = (
                float(weights.get("multi_horizon_momentum", 0.0)) * momentum
                + float(weights.get("relative_strength_vs_spy", 0.0)) * relative
                + float(weights.get("gap_context", 0.0)) * gap
                + float(weights.get("volatility_risk", 0.0)) * volatility_risk
                + float(weights.get("empirical_learning", 0.0)) * empirical_score
                + float(weights.get("source_relevance", 0.0)) * source_score
            )
            directions[direction] = {
                "score": round(composite, 2),
                "components": {
                    "momentum": round(momentum, 2),
                    "relative_strength_vs_spy": round(relative, 2),
                    "gap_context": round(gap, 2),
                    "volatility_risk": round(volatility_risk, 2),
                    "empirical_learning": empirical_score,
                    "source_relevance": source_score,
                },
                "empirical_reasons": empirical_reasons,
                "technical_agreement": technical_agreement(
                    direction=direction,
                    momentum=momentum,
                    relative=relative,
                    gap=gap,
                    volatility_risk=volatility_risk,
                    gap_pct=gap_pct,
                ),
            }
        preferred_direction = max(directions, key=lambda key: directions[key]["score"])
        preferred = directions[preferred_direction]
        caution_flags = []
        if volatility is None:
            caution_flags.append("missing volatility estimate")
        elif volatility > 2.5:
            caution_flags.append("high 20-session intraday volatility")
        if item.get("alpha_vantage_history_sessions", 0) < 60:
            caution_flags.append("thin Alpha Vantage history")
        if item.get("history_provider") == "Finnhub stock/candle daily":
            caution_flags.append(
                "Finnhub-expanded history; lower allocation quality than Alpha Vantage-backed names"
            )
        if abs(float(gap_pct or 0.0)) > 1.5:
            caution_flags.append("large quote-vs-previous-close gap; require catalyst")
        if quote_is_current_session is False:
            caution_flags.append(
                "Finnhub quote is prior-session context; do not treat as same-day gap"
            )
        preferred_agreement = preferred.get("technical_agreement", {})
        contradiction_flags = list(preferred_agreement.get("contradiction_flags", []))
        if source_quality.get("horizon_alignment") == "multi_day_hold_context":
            contradiction_flags.append(
                "scored source horizon is multi-day; do not use as same-day proof"
            )
        if preferred_agreement.get("label") in ("conflicted", "mixed_agreement"):
            caution_flags.append("technical agreement is mixed")
        suggested_bias = "avoid_or_cash"
        if preferred["score"] >= 66:
            suggested_bias = "deep_research_candidate"
        elif preferred["score"] >= 58:
            suggested_bias = "watchlist_candidate"
        scored.append(
            {
                "symbol": symbol,
                "sector": sector,
                "universe_scope": item.get("universe_scope", "core_universe"),
                "preferred_direction": preferred_direction,
                "prescreen_score": preferred["score"],
                "suggested_bias": suggested_bias,
                "direction_scores": directions,
                "source_matches": source_matches,
                "scored_source_matches": scored_source_matches,
                "source_signal_quality": source_quality,
                "technical_agreement": preferred_agreement,
                "contradiction_flags": contradiction_flags,
                "caution_flags": caution_flags,
                "quote_context": {
                    "latest_price": item.get("latest_price"),
                    "previous_close": item.get("previous_close"),
                    "gap_pct": round(gap_pct, 3) if gap_pct is not None else None,
                    "quote_change_pct": item.get("quote_change_pct"),
                    "quote_observed_at": item.get("quote_observed_at"),
                    "quote_epoch_seconds": item.get("quote_epoch_seconds"),
                    "quote_session_date": item.get("quote_session_date"),
                    "quote_freshness": item.get("quote_freshness"),
                },
                "history_context": {
                    "provider": item.get("history_provider"),
                    "return_5d_pct": item.get("return_5d_pct"),
                    "return_20d_pct": item.get("return_20d_pct"),
                    "return_60d_pct": item.get("return_60d_pct"),
                    "intraday_vol_20d_pct": item.get("intraday_vol_20d_pct"),
                    "history_last_date": item.get("history_last_date"),
                    "alpha_vantage_history_sessions": item.get(
                        "alpha_vantage_history_sessions"
                    ),
                    "finnhub_history_sessions": item.get("finnhub_history_sessions"),
                },
            }
        )
    ranked = sorted(scored, key=lambda row: float(row["prescreen_score"]), reverse=True)
    max_deep = int(prescreen_config.get("max_symbols_for_deep_ai_reasoning", 7))
    return {
        "enabled": True,
        "generated_at": datetime.now(UTC).isoformat(),
        "method": "deterministic_local_score_v1",
        "advisory_only": bool(prescreen_config.get("advisory_only", True)),
        "max_symbols_for_deep_ai_reasoning": max_deep,
        "weights": weights,
        "cost_control_note": (
            "Use the scorecard to focus expensive model reasoning on the strongest "
            "setups. OpenAI may override only with fresh, citable evidence."
        ),
        "top_candidates": ranked[:max_deep],
        "all_candidates": ranked,
    }


def compact_prompt_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    history = candidate.get("history_context") or {}
    quote_context = candidate.get("quote_context") or {}
    source_quality = candidate.get("source_signal_quality") or {}
    technical = candidate.get("technical_agreement") or {}
    return {
        "symbol": candidate.get("symbol"),
        "sector": candidate.get("sector"),
        "universe_scope": candidate.get("universe_scope"),
        "preferred_direction": candidate.get("preferred_direction"),
        "prescreen_score": candidate.get("prescreen_score"),
        "suggested_bias": candidate.get("suggested_bias"),
        "technical_agreement": {
            "label": technical.get("label"),
            "aligned_components": technical.get("aligned_components") or [],
            "opposed_components": technical.get("opposed_components") or [],
        },
        "source_signal_quality": {
            "label": source_quality.get("label"),
            "horizon_alignment": source_quality.get("horizon_alignment"),
        },
        "scored_source_ids": [
            match.get("source_id")
            for match in candidate.get("scored_source_matches", [])
            if match.get("source_id")
        ],
        "caution_flags": candidate.get("caution_flags") or [],
        "contradiction_flags": candidate.get("contradiction_flags") or [],
        "quote_context": {
            "latest_price": quote_context.get("latest_price"),
            "previous_close": quote_context.get("previous_close"),
            "gap_pct": quote_context.get("gap_pct"),
            "quote_change_pct": quote_context.get("quote_change_pct"),
            "quote_observed_at": quote_context.get("quote_observed_at"),
            "quote_session_date": quote_context.get("quote_session_date"),
            "quote_freshness": quote_context.get("quote_freshness"),
        },
        "history_context": {
            "provider": history.get("provider"),
            "return_5d_pct": history.get("return_5d_pct"),
            "return_20d_pct": history.get("return_20d_pct"),
            "return_60d_pct": history.get("return_60d_pct"),
            "intraday_vol_20d_pct": history.get("intraday_vol_20d_pct"),
            "history_last_date": history.get("history_last_date"),
            "alpha_vantage_history_sessions": history.get(
                "alpha_vantage_history_sessions"
            ),
            "finnhub_history_sessions": history.get("finnhub_history_sessions"),
        },
    }


def prompt_candidate_prescreen(scorecard: dict[str, Any]) -> dict[str, Any]:
    if not scorecard.get("enabled"):
        return {"enabled": False}
    return {
        "enabled": True,
        "generated_at": scorecard.get("generated_at"),
        "method": scorecard.get("method"),
        "advisory_only": scorecard.get("advisory_only"),
        "max_symbols_for_deep_ai_reasoning": scorecard.get(
            "max_symbols_for_deep_ai_reasoning"
        ),
        "weights": scorecard.get("weights"),
        "cost_control_note": scorecard.get("cost_control_note"),
        "top_candidates": [
            compact_prompt_candidate(candidate)
            for candidate in scorecard.get("top_candidates", [])
        ],
    }


def extract_output_text(response: dict[str, Any]) -> str:
    texts = []
    for item in response.get("output", []):
        if item.get("type") == "message":
            texts.extend(
                part.get("text", "")
                for part in item.get("content", [])
                if part.get("type") == "output_text"
            )
    if not texts:
        raise RuntimeError("OpenAI response contained no output text")
    return "\n".join(texts)


def extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise RuntimeError("Model output did not contain a JSON object")
    return json.loads(text[start : end + 1])


def ask_agent(
    prompt: str, config: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    response = request_json(
        "POST",
        OPENAI_URL,
        headers={"Authorization": f"Bearer {env('OPENAI_API_KEY')}"},
        payload={
            "model": os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL),
            "reasoning": {"effort": "high"},
            "tools": [{"type": "web_search", "search_context_size": "medium"}],
            "input": prompt,
        },
        timeout=600,
    )
    return extract_json(extract_output_text(response)), openai_usage(response, config)


def boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if not text:
        return False
    if text in {"true", "yes", "y", "1", "pass", "passed", "ok"}:
        return True
    if text in {
        "false",
        "no",
        "n",
        "0",
        "none",
        "null",
        "na",
        "n/a",
        "fail",
        "failed",
    }:
        return False
    if (
        text.startswith(("no ", "not "))
        or " no same-day" in text
        or " no fresh" in text
        or " no current" in text
        or " no live" in text
        or "not same-day" in text
        or "not sufficient" in text
        or "insufficient" in text
        or "missing" in text
    ):
        return False
    return True


def apply_learning_probe_allocations(
    forecasts: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    capital_before_gbp: float,
    discovery_symbols: list[str],
) -> None:
    probe = (config.get("portfolio") or {}).get("learning_probe") or {}
    if not probe.get("enabled") or any(row.get("allocated") for row in forecasts):
        return

    target_positions = max(0, int(probe.get("target_positions", 0)))
    if target_positions <= 0:
        return

    max_position_pct = float(config["portfolio"].get("maximum_position_pct", 100.0))
    max_sector_pct = float(config["portfolio"].get("maximum_sector_pct", 100.0))
    min_position_pct = float(config["portfolio"].get("minimum_position_pct", 0.0))
    max_total_pct = min(
        float(config["portfolio"].get("maximum_total_allocation_pct", 100.0)),
        float(probe.get("maximum_total_allocation_pct", 0.0)),
    )
    per_position_pct = min(
        float(probe.get("allocation_pct_per_position", 0.0)),
        max_position_pct,
    )
    min_confidence_pct = float(probe.get("minimum_confidence_pct", 0.0))
    core_only = boolish(probe.get("core_universe_only", True))
    require_model_quality = boolish(probe.get("requires_model_data_quality", True))
    require_provider_quality = boolish(
        probe.get("requires_provider_data_quality", True)
    )
    discovery_set = set(discovery_symbols)
    core_universe = set(config["universe"])

    used_total_pct = 0.0
    sector_pct: dict[str, float] = {}
    sector_count: dict[str, int] = {}
    selected = 0
    for forecast in forecasts:
        if selected >= target_positions:
            break
        symbol = str(forecast.get("symbol", "")).upper()
        if core_only and symbol not in core_universe:
            continue
        if symbol in discovery_set:
            continue
        if float(forecast.get("confidence_pct", 0.0)) < min_confidence_pct:
            continue
        if require_model_quality and not boolish(
            forecast.get("model_data_quality_passed", False)
        ):
            continue
        if require_provider_quality and not boolish(
            forecast.get("provider_data_quality_passed", False)
        ):
            continue
        standard_block = str(forecast.get("allocation_block_reason") or "")
        if "observe-only" in standard_block or "missing" in standard_block:
            continue

        sector = str(forecast.get("sector") or config["symbol_sectors"].get(symbol, ""))
        if (
            sector_count.get(sector, 0)
            >= config["selection_rules"]["maximum_picks_per_sector"]
        ):
            continue
        remaining_total = max(0.0, max_total_pct - used_total_pct)
        remaining_sector = max(0.0, max_sector_pct - sector_pct.get(sector, 0.0))
        allocation_pct = min(per_position_pct, remaining_total, remaining_sector)
        if allocation_pct < min_position_pct:
            continue

        notional_gbp = round(capital_before_gbp * allocation_pct / 100, 4)
        if notional_gbp <= 0:
            continue

        override_reason = (
            "learning_probe: paper-only minimum exposure applied after the model "
            "returned an all-cash day; candidate passed configured confidence and "
            "data-quality thresholds"
        )
        forecast.update(
            {
                "allocated": True,
                "learning_probe": True,
                "standard_allocation_block_reason": standard_block or None,
                "allocation_block_reason": None,
                "allocation_override_reason": override_reason,
                "allocation_pct": round(allocation_pct, 4),
                "notional_gbp": notional_gbp,
            }
        )
        used_total_pct += allocation_pct
        sector_pct[sector] = sector_pct.get(sector, 0.0) + allocation_pct
        sector_count[sector] = sector_count.get(sector, 0) + 1
        selected += 1


def canonical_allocation_rationale(forecast: dict[str, Any]) -> str:
    """Describe final code-owned sizing without retaining contradictory prose."""

    allocation_pct = float(forecast.get("allocation_pct", 0.0))
    notional_gbp = float(forecast.get("notional_gbp", 0.0))
    requested_pct = float(forecast.get("allocation_pct_requested", 0.0))
    if forecast.get("learning_probe"):
        return (
            f"Guardrails assigned {allocation_pct:.1f}% (£{notional_gbp:.2f}) "
            "as a paper-only learning probe after standard allocation was zero."
        )
    if forecast.get("allocated"):
        rationale = (
            f"Guardrails approved {allocation_pct:.1f}% (£{notional_gbp:.2f}) "
            "for this paper forecast."
        )
        if abs(requested_pct - allocation_pct) > 1e-9:
            rationale += (
                f" The model requested {requested_pct:.1f}% before portfolio caps."
            )
        return rationale
    rationale = "Guardrails assigned 0.0% (£0.00); this forecast remains in cash."
    if requested_pct > 0:
        rationale += f" The model requested {requested_pct:.1f}% before guardrails."
    block_reason = str(forecast.get("allocation_block_reason") or "").strip()
    if block_reason:
        rationale += f" Reason: {block_reason}."
    return rationale


ALLOCATION_LANGUAGE = re.compile(
    r"(?i)(?:\ballocat(?:e|ed|es|ing|ion|ions)\b|\bnotional\b|"
    r"\bposition\s+siz(?:e|ing)\b|\bcash\b|£\s*\d|"
    r"\b\d+(?:\.\d+)?\s*%\s*(?:of\s+(?:paper\s+)?capital|position|invested))"
)
FORECAST_NARRATIVE_FIELDS = (
    "thesis",
    "daily_trade_thesis",
    "multi_day_portfolio_thesis",
    "bull_case",
    "bear_case",
    "invalidation_condition",
    "daily_invalidation_condition",
    "portfolio_invalidation_condition",
    "same_day_confirmation",
    "shadow_management_plan",
)


def allocation_neutral_model_prose(value: Any) -> str:
    """Keep model narrative from making claims about code-owned sizing."""

    prose = str(value or "").strip()
    if ALLOCATION_LANGUAGE.search(prose):
        return (
            "Model narrative omitted because it contained sizing language; "
            "the code-owned allocation rationale records the final paper allocation."
        )
    return prose


def neutralize_forecast_allocation_prose(forecast: dict[str, Any]) -> None:
    for field in FORECAST_NARRATIVE_FIELDS:
        if field in forecast:
            forecast[field] = allocation_neutral_model_prose(forecast[field])
    exit_conditions = forecast.get("shadow_exit_conditions")
    if isinstance(exit_conditions, list):
        forecast["shadow_exit_conditions"] = [
            allocation_neutral_model_prose(item) for item in exit_conditions
        ]
    elif exit_conditions is not None:
        forecast["shadow_exit_conditions"] = allocation_neutral_model_prose(
            exit_conditions
        )


def validate_forecasts(
    result: dict[str, Any],
    config: dict[str, Any],
    completed: int,
    notional_per_pick_gbp: float | None = None,
    capital_before_gbp: float | None = None,
    allowed_symbols: set[str] | None = None,
    discovery_symbols: list[str] | None = None,
    provider_valid_symbols: set[str] | None = None,
) -> list[dict[str, Any]]:
    forecasts = result.get("forecasts", [])
    if len(forecasts) != config["portfolio"]["forecast_count"]:
        raise RuntimeError("Agent must return exactly five forecasts")
    seen: set[str] = set()
    sectors: dict[str, int] = {}
    cap = (
        config["selection_rules"]["warmup_maximum_confidence_pct"]
        if completed < config["selection_rules"]["warmup_completed_sessions"]
        else config["selection_rules"]["maximum_confidence_pct"]
    )
    if notional_per_pick_gbp is None:
        notional_per_pick_gbp = float(config["portfolio"]["notional_per_pick_gbp"])
    if capital_before_gbp is None:
        capital_before_gbp = (
            notional_per_pick_gbp * int(config["portfolio"]["maximum_active_positions"])
        )
    discretionary = (
        config["portfolio"].get("allocation_mode") == "ai_discretionary_guardrailed"
    )
    max_position_pct = float(config["portfolio"].get("maximum_position_pct", 100.0))
    max_sector_pct = float(config["portfolio"].get("maximum_sector_pct", 100.0))
    min_position_pct = float(config["portfolio"].get("minimum_position_pct", 0.0))
    max_total_pct = float(
        config["portfolio"].get("maximum_total_allocation_pct", 100.0)
    )
    used_total_pct = 0.0
    used_sector_pct: dict[str, float] = {}
    shadow_rules = config["shadow_position_training"]
    allowed_symbols = allowed_symbols or set(config["universe"])
    if provider_valid_symbols is None:
        provider_valid_symbols = set(allowed_symbols)
    discovery_symbols = discovery_symbols or []
    discovery_set = set(discovery_symbols)
    watchlist_allocation_allowed = watchlist_allocations_allowed(config, completed)
    for rank, forecast in enumerate(forecasts, 1):
        symbol = str(forecast["symbol"]).upper()
        if symbol not in allowed_symbols or symbol in seen:
            raise RuntimeError(f"Invalid or duplicate forecast symbol: {symbol}")
        seen.add(symbol)
        direction = str(forecast["direction"]).upper()
        if direction not in ("LONG", "SHORT"):
            raise RuntimeError(f"Invalid direction for {symbol}")
        confidence = max(50.0, min(cap, float(forecast["confidence_pct"])))
        sector = config["symbol_sectors"][symbol]
        model_data_quality_passed = boolish(forecast.get("data_quality_passed", False))
        provider_data_quality_passed = symbol in provider_valid_symbols
        evidence_beyond_gap_passed = boolish(
            forecast.get("evidence_beyond_gap", False)
        )
        min_allocation_confidence = config["selection_rules"][
            "minimum_allocation_confidence_pct"
        ]
        allocation_block_reasons = []
        eligible = confidence >= min_allocation_confidence
        if confidence < min_allocation_confidence:
            allocation_block_reasons.append(
                f"confidence below {min_allocation_confidence}% allocation threshold"
            )
        eligible &= model_data_quality_passed
        if not model_data_quality_passed:
            allocation_block_reasons.append("model marked data quality incomplete")
        eligible &= provider_data_quality_passed
        if not provider_data_quality_passed:
            allocation_block_reasons.append(
                "required Alpha Vantage history or Finnhub quote is missing"
            )
        eligible &= evidence_beyond_gap_passed
        if not evidence_beyond_gap_passed:
            allocation_block_reasons.append(
                "thesis lacks independent same-day evidence beyond gap/context"
            )
        sector_slot_available = (
            sectors.get(sector, 0)
            < config["selection_rules"]["maximum_picks_per_sector"]
        )
        eligible &= sector_slot_available
        if not sector_slot_available:
            allocation_block_reasons.append("sector pick limit reached")
        if symbol in discovery_set and not watchlist_allocation_allowed:
            eligible = False
            allocation_block_reasons.append(
                "opportunity watchlist allocations are observe-only until "
                f"{opportunity_discovery_config(config).get('allow_watchlist_allocations_after_completed_sessions', 20)} "
                "completed sessions"
            )
        equal_weight_notional = round(notional_per_pick_gbp, 4) if eligible else 0.0
        requested_pct = float(
            forecast.get(
                "allocation_pct",
                100
                / int(config["portfolio"]["maximum_active_positions"])
                if eligible
                else 0,
            )
        )
        allocation_pct = 0.0
        if eligible:
            if discretionary:
                requested_pct = max(0.0, min(max_position_pct, requested_pct))
                remaining_total = max(0.0, max_total_pct - used_total_pct)
                remaining_sector = max(
                    0.0, max_sector_pct - used_sector_pct.get(sector, 0.0)
                )
                allocation_pct = min(requested_pct, remaining_total, remaining_sector)
                if allocation_pct < min_position_pct:
                    allocation_block_reasons.append(
                        f"model sizing below {min_position_pct}% minimum position"
                    )
                    allocation_pct = 0.0
            else:
                allocation_pct = 100 / int(
                    config["portfolio"]["maximum_active_positions"]
                )
        if eligible and requested_pct <= 0 and discretionary:
            allocation_block_reasons.append("model requested 0% allocation")
        notional_gbp = round(capital_before_gbp * allocation_pct / 100, 4)
        if allocation_pct <= 0 or notional_gbp <= 0:
            eligible = False
            allocation_pct = 0.0
            notional_gbp = 0.0
        if eligible:
            sectors[sector] = sectors.get(sector, 0) + 1
            used_total_pct += allocation_pct
            used_sector_pct[sector] = used_sector_pct.get(sector, 0.0) + allocation_pct
        intended_holding_days = max(
            int(shadow_rules["minimum_holding_days"]),
            min(
                int(shadow_rules["maximum_holding_days"]),
                int(forecast.get("intended_holding_days", 1)),
            ),
        )
        daily_trade_thesis = str(
            forecast.get("daily_trade_thesis")
            or forecast.get("thesis")
            or "No daily trade thesis supplied."
        )
        multi_day_portfolio_thesis = str(
            forecast.get("multi_day_portfolio_thesis")
            or forecast.get("portfolio_thesis")
            or forecast.get("thesis")
            or daily_trade_thesis
        )
        daily_invalidation_condition = str(
            forecast.get("daily_invalidation_condition")
            or forecast.get("invalidation_condition")
            or "Daily thesis invalidated."
        )
        portfolio_invalidation_condition = str(
            forecast.get("portfolio_invalidation_condition")
            or forecast.get("invalidation_condition")
            or daily_invalidation_condition
        )
        summary_thesis = str(
            forecast.get("thesis") or daily_trade_thesis or multi_day_portfolio_thesis
        )
        summary_invalidation = str(
            forecast.get("invalidation_condition") or daily_invalidation_condition
        )
        forecast.update(
            {
                "rank": rank,
                "symbol": symbol,
                "direction": direction,
                "sector": sector,
                "universe_scope": symbol_scope(config, symbol, discovery_symbols),
                "confidence_pct": round(confidence, 1),
                "model_data_quality_passed": model_data_quality_passed,
                "provider_data_quality_passed": provider_data_quality_passed,
                "evidence_beyond_gap_passed": evidence_beyond_gap_passed,
                "data_quality_passed": model_data_quality_passed
                and provider_data_quality_passed,
                "allocated": eligible,
                "learning_probe": False,
                "allocation_block_reason": "; ".join(allocation_block_reasons)
                if allocation_block_reasons
                else None,
                "standard_allocation_block_reason": "; ".join(
                    allocation_block_reasons
                )
                if allocation_block_reasons
                else None,
                "allocation_override_reason": None,
                "allocation_pct_requested": round(requested_pct, 4),
                "allocation_pct": round(allocation_pct, 4),
                "notional_gbp": notional_gbp,
                "equal_weight_notional_gbp": equal_weight_notional,
                "intended_holding_days": intended_holding_days,
                "thesis": summary_thesis,
                "daily_trade_thesis": daily_trade_thesis,
                "multi_day_portfolio_thesis": multi_day_portfolio_thesis,
                "invalidation_condition": summary_invalidation,
                "daily_invalidation_condition": daily_invalidation_condition,
                "portfolio_invalidation_condition": portfolio_invalidation_condition,
                "same_day_confirmation": str(
                    forecast.get("same_day_confirmation")
                    or forecast.get("daily_trade_confirmation")
                    or ""
                ),
                "shadow_management_plan": str(
                    forecast.get(
                        "shadow_management_plan",
                        "Reassess the thesis at the next scheduled review.",
                    )
                ),
                "shadow_exit_conditions": forecast.get(
                    "shadow_exit_conditions",
                    [portfolio_invalidation_condition],
                ),
            }
        )
        neutralize_forecast_allocation_prose(forecast)
    apply_learning_probe_allocations(
        forecasts,
        config,
        capital_before_gbp=capital_before_gbp,
        discovery_symbols=discovery_symbols,
    )
    for forecast in forecasts:
        forecast["allocation_rationale"] = canonical_allocation_rationale(forecast)
    return forecasts


def premarket(
    market_date: str, config: dict[str, Any], *, late_start: bool = False
) -> None:
    path = ROOT / "data/predictions.jsonl"
    if any(row.get("market_date") == market_date for row in jsonl(path)):
        print("Prediction already exists; idempotent skip")
        return
    reviews = jsonl(ROOT / "data/reviews.jsonl")
    completed = len({row["market_date"] for row in reviews})
    capital_before = carried_capital(config, reviews)
    managed_state = load_portfolio_state(config)
    managed_summary = summarize_portfolio_state(managed_state)
    notional_per_pick = capital_before / int(
        config["portfolio"]["maximum_active_positions"]
    )
    discovery_symbols = discovery_symbols_for_date(config, market_date)
    requested_finnhub_discovery_symbols = finnhub_expanded_symbols_for_date(
        config, market_date, discovery_symbols
    )
    alpha_vantage_symbols = unique_symbols(config["universe"] + discovery_symbols)
    alpha_quotes = quote_universe(config, alpha_vantage_symbols)
    finnhub_quote_observations = quote_symbols_best_effort(
        config, requested_finnhub_discovery_symbols
    )
    quoted_finnhub_discovery_symbols = [
        symbol
        for symbol in requested_finnhub_discovery_symbols
        if symbol in finnhub_quote_observations
    ]
    fresh_histories = collect_histories(
        config,
        alpha_vantage_symbols,
        request_date=market_date,
    )
    save_histories(fresh_histories)
    finnhub_histories = collect_finnhub_histories(
        config, quoted_finnhub_discovery_symbols
    )
    finnhub_discovery_symbols = [
        symbol
        for symbol in quoted_finnhub_discovery_symbols
        if symbol in finnhub_histories
    ]
    active_symbols = unique_symbols(
        [symbol for symbol in alpha_vantage_symbols if symbol in alpha_quotes]
        + finnhub_discovery_symbols
    )
    quotes = dict(alpha_quotes)
    quotes.update(
        {
            symbol: finnhub_quote_observations[symbol]
            for symbol in finnhub_discovery_symbols
        }
    )
    histories = cached_histories(config, active_symbols)
    histories.update(
        {
            symbol: rows
            for symbol, rows in fresh_histories.items()
            if symbol in active_symbols
        }
    )
    histories.update(finnhub_histories)
    provider_valid_symbols = {
        symbol
        for symbol in alpha_vantage_symbols
        if symbol in alpha_quotes
        and len(histories.get(symbol, [])) >= MIN_ALPHA_VANTAGE_HISTORY_SESSIONS
    }
    if len(histories) < int(0.8 * len(active_symbols)):
        print(
            f"Warning: only {len(histories)}/{len(active_symbols)} symbols "
            "have usable history; confidence and allocations must be compressed"
        )
    features = market_features(
        config,
        quotes,
        histories,
        discovery_symbols=discovery_symbols + finnhub_discovery_symbols,
        market_date=market_date,
    )
    learning_state = json.loads((ROOT / "data/learning_state.json").read_text())
    source_config = source_intelligence_config()
    source_leaderboard = source_forward_usefulness(
        jsonl(ROOT / "data/predictions.jsonl"), reviews
    )
    weekend_source_context = prompt_weekend_source_context(
        latest_weekend_source_context(market_date)
    )
    candidate_prescreen = build_candidate_prescreen(
        config,
        features,
        learning_state,
        source_config,
        source_forward_scores=source_leaderboard,
    )
    candidate_prescreen_for_prompt = prompt_candidate_prescreen(candidate_prescreen)
    feature_payload_for_prompt = [] if candidate_prescreen.get("enabled") else features
    data_cutoff = datetime.now(UTC).isoformat()
    session_type = "late_start_intraday" if late_start else "regular_open_to_close"
    hold_range = (
        f"{int(config['shadow_position_training']['minimum_holding_days'])}-"
        f"{int(config['shadow_position_training']['maximum_holding_days'])} sessions"
    )
    timing_instruction = (
        "The regular session is already open. Make a fresh intraday forecast using only "
        "information available at the timestamp. Entry is the captured live Finnhub quote; "
        "evaluate only the remaining session and do not claim to have predicted earlier moves."
        if late_start
        else "This is a premarket forecast for the full regular open-to-close session."
    )
    result, api_usage = ask_agent(
        f"""You are a cautious US-equity paper analyst.
Use the ai-investor-market-analyst API skill below as binding process guidance.
<ai-investor-market-analyst-skill>
{market_analyst_skill_text()}
</ai-investor-market-analyst-skill>

Timestamp and strict data cutoff: {data_cutoff}. Market date: {market_date}.
Session type: {session_type}. {timing_instruction}
Return one JSON object only with market_regime, source_intelligence, forecasts, sources.
Use the curated source intelligence config below for reasoning inspiration and
source-quality checks. Search recent public posts from relevant whitelisted
sources only when they add useful reasoning. Do not copy trades. Treat source
views as opinion/sentiment unless independently verified. If source reasoning
influences a forecast, record it in source_intelligence.used_sources and in that
forecast's thesis. If it influences proposed sizing, record that separately in
allocation_rationale. If no source adds useful
edge, say so in source_intelligence.summary.
When a source exposes public scoring or performance metrics, such as expert
success rate, average return, Smart Score, AI Score, Quant Rating, Star Rating,
or Zacks Rank, capture the visible metric, URL, timestamp/date and whether it is
expert-level, ticker-level, article-level, platform-level, live tracked or
backtested. Never invent a win rate for unscored blogs.
Use the candidate prescreen scorecard as your low-cost triage layer. Give
priority to top_candidates for expensive deep reasoning, sizing and web search.
The core universe remains the clean benchmark. Opportunity-watchlist candidates
are a cautious discovery layer: they may appear in the five forecasts when their
setup is genuinely superior, but before the configured completed-session
threshold they are observe-only and will be forced to zero new allocation by
code. You may choose a lower-scored symbol only when a fresh, timestamp-valid
public catalyst or portfolio-risk reason justifies the override; document the
research reason in the thesis and proposed sizing reason in allocation_rationale.
Do not treat the scorecard as a trade signal by itself.
Use the source_signal_quality, technical_agreement and contradiction_flags fields
to avoid gullible trades: large allocations require price action, source score,
and catalyst evidence to agree. If the score source horizon is multi-day, use it
mainly for HOLD/REDUCE patience rather than same-day open-to-close confidence.
For regular premarket runs, Finnhub quote fields can be the last completed
regular-session observation rather than live premarket prices. Treat
quote_freshness=prior_session_context as valid historical context, not as a
workflow failure and not as today's same-day gap. Require fresh news, macro,
calendar, breadth, or same-day source evidence before allocating; leave cash
when that fresh evidence is missing.
Apply the stale-catalyst rule: news older than 24 hours or already fully repriced
needs fresh confirmation before it can justify a same-day allocation.
Separate the daily trade from the multi-day portfolio thesis. Evidence can
support a longer hold without supporting today's open-to-close allocation. For
IWM, small-cap, rotation, or breadth trades, a multi-day broadening narrative is
not same-day proof: require same-day breadth/relative-strength confirmation
before allocating more than 5% to the daily benchmark, otherwise leave it at
0-5% or use SPY as the cleaner daily expression.
Return exactly 5 unique ranked forecasts. Each needs symbol, direction LONG/SHORT,
confidence_pct 50-{65 if completed < 20 else 82}, allocation_pct 0-35,
allocation_rationale, thesis, daily_trade_thesis, multi_day_portfolio_thesis,
bull_case, bear_case, invalidation_condition, daily_invalidation_condition,
portfolio_invalidation_condition, same_day_confirmation, known_catalysts,
data_quality_passed, evidence_beyond_gap, intended_holding_days,
shadow_management_plan and shadow_exit_conditions.
Keep every thesis, evidence, catalyst and management field allocation-neutral:
do not put percentages, notional amounts, cash decisions or claims that sizing
was approved or blocked in those fields. Put proposed sizing commentary only in
allocation_rationale; deterministic code owns and replaces the final wording.
Allocate the current paper capital however you think is best, including leaving
capital in cash. Use larger allocations only when confidence, data quality,
liquidity, catalyst quality and risk/reward justify them. Respect these hard
paper limits: no more than 35% in one symbol, no more than 50% in one sector,
and no more than 100% invested overall. Do not force five active positions.
If every normal allocation would be 0%, the code may apply the configured
paper-only learning_probe to a tiny number of core-universe, data-quality-passed
candidates. Treat that as measurement scaffolding for the paper learner, not as
a stronger thesis or a real-money recommendation.
Think like a multi-day portfolio manager: choose an intended holding period of
{hold_range} and describe how a strong position would be managed across days.
Multi-month holds are allowed when the portfolio thesis remains valid; do not
close a carried paper position solely because the daily open-to-close setup
missed.
The daily open-to-close benchmark still closes exposure at each session close,
but a separate managed paper portfolio carries positions when postmarket review
actions say HOLD or REDUCE. Give the daily benchmark and the managed portfolio
separate invalidation conditions. Consider the current managed paper portfolio
when choosing new ideas, sizing, and invalidation conditions. Never present this
as real trading or financial advice.
Use web search only for information available before the timestamp and provide direct
URLs with publication times. Never recommend real trades. Providers: Alpha Vantage
TIME_SERIES_DAILY compact history for core/Alpha-backed discovery, Finnhub quote
observations, and Finnhub stock/candle daily bars for expanded-discovery names.
Treat Finnhub quote/candle fields as provider observations, not official auction
prints. Alpha Vantage historical values are raw/as-traded; treat suspected
corporate-action discontinuities as a data-quality failure.
Strategy: {json.dumps(config, separators=(',', ':'))}
Core universe: {json.dumps(config['universe'], separators=(',', ':'))}
Opportunity discovery symbols active today: {json.dumps(discovery_symbols, separators=(',', ':'))}
Finnhub-expanded discovery symbols active today: {json.dumps(finnhub_discovery_symbols, separators=(',', ':'))}
Finnhub-expanded discovery symbols requested today: {json.dumps(requested_finnhub_discovery_symbols, separators=(',', ':'))}
Watchlist allocations allowed today: {json.dumps(watchlist_allocations_allowed(config, completed))}
Managed paper portfolio before forecast: {json.dumps(managed_summary, separators=(',', ':'))}
Source intelligence config: {json.dumps(source_config, separators=(',', ':'))}
Forward-tested source usefulness: {json.dumps(source_leaderboard, separators=(',', ':'))}
Cached weekend/public source context: {json.dumps(weekend_source_context, separators=(',', ':'))}
Candidate prescreen scorecard: {json.dumps(candidate_prescreen_for_prompt, separators=(',', ':'))}
Fallback feature rows if candidate prescreen is disabled: {json.dumps(feature_payload_for_prompt, separators=(',', ':'))}
Learnings: {(ROOT / 'LEARNINGS.md').read_text()[-10000:]}
Structured calibration: {json.dumps(learning_state, separators=(',', ':'))}""",
        config,
    )
    forecasts = validate_forecasts(
        result,
        config,
        completed,
        notional_per_pick_gbp=notional_per_pick,
        capital_before_gbp=capital_before,
        allowed_symbols=set(active_symbols),
        discovery_symbols=discovery_symbols + finnhub_discovery_symbols,
        provider_valid_symbols=provider_valid_symbols,
    )
    if late_start:
        for forecast in forecasts:
            entry_quote = quotes[forecast["symbol"]]
            forecast["paper_entry_price"] = float(entry_quote["c"])
            forecast["paper_entry_at"] = iso_from_epoch_seconds(entry_quote["t"])
            forecast["paper_entry_epoch_seconds"] = int(entry_quote["t"])
    allocated = sum(item["allocated"] for item in forecasts)
    allocated_notional = sum(float(item["notional_gbp"]) for item in forecasts)
    learning_probe_count = sum(1 for item in forecasts if item.get("learning_probe"))
    learning_probe_allocation_pct = sum(
        float(item.get("allocation_pct", 0.0))
        for item in forecasts
        if item.get("learning_probe")
    )
    cash = capital_before - allocated_notional
    timestamp = datetime.now(UTC).isoformat()
    record = {
        "schema_version": CURRENT_LEDGER_SCHEMA_VERSION,
        "run_id": f"{'late-start' if late_start else 'premarket'}-{market_date}",
        "market_date": market_date,
        "session_type": session_type,
        "prediction_timestamp": timestamp,
        "data_cutoff_timestamp": data_cutoff,
        "completed_live_sessions_before_run": completed,
        "market_regime": result.get("market_regime", {}),
        "source_intelligence": result.get("source_intelligence", {}),
        "weekend_source_context": weekend_source_context,
        "candidate_prescreen": candidate_prescreen,
        "opportunity_discovery": {
            "enabled": opportunity_discovery_enabled(config),
            "active_symbols": discovery_symbols,
            "finnhub_expanded_requested_symbols": requested_finnhub_discovery_symbols,
            "finnhub_expanded_quote_symbols": quoted_finnhub_discovery_symbols,
            "finnhub_expanded_active_symbols": finnhub_discovery_symbols,
            "allocations_allowed": watchlist_allocations_allowed(config, completed),
            "completed_sessions_before_run": completed,
        },
        "forecasts": forecasts,
        "allocation_summary": {
            "forecast_count": 5,
            "allocated_count": allocated,
            "learning_probe_count": learning_probe_count,
            "learning_probe_allocation_pct": round(learning_probe_allocation_pct, 4),
            "allocation_mode": config["portfolio"].get("allocation_mode", "equal_weight"),
            "capital_before_gbp": round(capital_before, 4),
            "notional_per_pick_gbp": round(notional_per_pick, 4),
            "allocated_notional_gbp": round(allocated_notional, 4),
            "cash_gbp": round(cash, 4),
            "equal_weight_benchmark_notional_gbp": round(
                sum(float(item["equal_weight_notional_gbp"]) for item in forecasts), 4
            ),
        },
        "openai_api_usage": api_usage,
        "strategy_version": config["version"],
        "api_skill": {
            "name": "ai-investor-market-analyst",
            "path": "skills/ai-investor-market-analyst/SKILL.md",
        },
        "data_quality_summary": {
            "providers": ["Alpha Vantage", "Finnhub"],
            "historical_endpoint": (
                "Alpha Vantage TIME_SERIES_DAILY compact; "
                "Finnhub stock/candle daily for expanded discovery"
            ),
            "live_endpoint": "Finnhub quote",
            "symbols_valid": len(quotes),
            "histories_valid": len(histories),
            "provider_valid_symbols": len(provider_valid_symbols),
            "minimum_history_sessions_for_allocation": MIN_ALPHA_VANTAGE_HISTORY_SESSIONS,
            "alpha_vantage_history_symbols": len(
                [symbol for symbol in alpha_vantage_symbols if symbol in histories]
            ),
            "finnhub_history_symbols": len(finnhub_histories),
            "core_symbols": len(config["universe"]),
            "opportunity_symbols": len(discovery_symbols),
            "finnhub_expanded_requested_symbols": len(
                requested_finnhub_discovery_symbols
            ),
            "finnhub_expanded_quote_symbols": len(quoted_finnhub_discovery_symbols),
            "finnhub_expanded_symbols": len(finnhub_discovery_symbols),
        },
        "sources": result.get("sources", []),
    }
    if late_start:
        record["benchmark_entry_price"] = float(quotes["SPY"]["c"])
        record["benchmark_entry_at"] = iso_from_epoch_seconds(quotes["SPY"]["t"])
        record["benchmark_entry_epoch_seconds"] = int(quotes["SPY"]["t"])
    append_jsonl(path, record)
    lines = [
        f"# {'Late-start intraday' if late_start else 'Premarket'} forecasts — {market_date}",
        "",
        f"Session type: {session_type}",
        "",
        f"Starting balance: £{capital_before:.2f} · "
        f"Allocated: £{allocated_notional:.2f} · Cash: £{cash:.2f}",
        "",
    ]
    if opportunity_discovery_enabled(config):
        lines.extend(
            [
                "## Opportunity discovery",
                "",
                "Active watchlist symbols today: "
                + (", ".join(discovery_symbols) if discovery_symbols else "none"),
                "",
                "Watchlist paper allocations allowed today: "
                + ("yes" if watchlist_allocations_allowed(config, completed) else "no"),
                "",
            ]
        )
    if candidate_prescreen.get("enabled"):
        lines.extend(
            [
                "## Candidate prescreen",
                "",
                "| Symbol | Scope | Direction | Score | Bias | Agreement | Source quality | Scored sources | Key cautions |",
                "|---|---|---|---:|---|---|---|---|---|",
            ]
        )
        for row in candidate_prescreen.get("top_candidates", [])[:5]:
            cautions = ", ".join(
                row.get("caution_flags", []) + row.get("contradiction_flags", [])
            ) or "none"
            scored_sources = ", ".join(
                match.get("source_id", "")
                for match in row.get("scored_source_matches", [])
                if match.get("source_id")
            ) or "none"
            agreement = (row.get("technical_agreement") or {}).get("label", "unknown")
            source_quality = (row.get("source_signal_quality") or {}).get(
                "label", "unknown"
            )
            lines.append(
                f"| {row['symbol']} | {row.get('universe_scope', 'core_universe')} | "
                f"{row['preferred_direction']} | "
                f"{float(row['prescreen_score']):.1f} | "
                f"{row['suggested_bias']} | {agreement} | {source_quality} | "
                f"{scored_sources} | {cautions} |"
            )
        lines.append("")
    learning_probe_forecasts = [
        item for item in forecasts if item.get("learning_probe")
    ]
    if learning_probe_forecasts:
        lines.extend(
            [
                "## Learning probe",
                "",
                (
                    "Normal AI sizing returned an all-cash daily benchmark. "
                    "The configured paper-only learning probe funded "
                    f"{len(learning_probe_forecasts)} core-universe candidate(s) "
                    "so reviews keep measuring live allocation outcomes."
                ),
                "",
            ]
        )
    if weekend_source_context.get("available"):
        lines.extend(
            [
                "## Weekend source context",
                "",
                (
                    f"Cached articles: {weekend_source_context.get('article_count', 0)} "
                    f"from {weekend_source_context.get('context_date')}"
                ),
            ]
        )
        for article in weekend_source_context.get("articles", [])[:5]:
            lines.append(
                "- "
                f"{article.get('source_name')}: {article.get('title')} "
                f"({article.get('published_at') or 'date unknown'})"
            )
        lines.append("")
    lines.extend(
        [
            "## Forecasts",
            "",
            "| Rank | Symbol | Direction | Confidence | Allocation | Code-owned allocation rationale | Shadow horizon | Thesis |",
            "|---:|---|---|---:|---:|---|---:|---|",
        ]
    )
    for item in forecasts:
        sizing_note = str(
            item.get("allocation_rationale", "No sizing rationale supplied.")
        )
        lines.append(
            f"| {item['rank']} | {item['symbol']} | {item['direction']} | "
            f"{item['confidence_pct']:.1f}% | "
            f"{item['allocation_pct']:.1f}% / £{item['notional_gbp']:.2f} | "
            f"{sizing_note} | "
            f"{item['intended_holding_days']} sessions | {item['thesis']} |"
        )
    (ROOT / f"reports/{market_date}-premarket.md").write_text("\n".join(lines) + "\n")


def score_forecast(forecast: dict[str, Any], raw_return: float) -> dict[str, Any]:
    signed = raw_return if forecast["direction"] == "LONG" else -raw_return
    confidence = float(forecast["confidence_pct"]) / 100
    p_up = confidence if forecast["direction"] == "LONG" else 1 - confidence
    y = 1.0 if raw_return > 0 else 0.0
    clipped = min(1 - 1e-9, max(1e-9, p_up))
    scored = {
        **forecast,
        "raw_return": raw_return,
        "signed_return": signed,
        "hit": signed > 0,
        "brier": (p_up - y) ** 2,
        "log_loss": -(y * math.log(clipped) + (1 - y) * math.log(1 - clipped)),
    }
    entry_epoch = scored.pop("paper_entry_timestamp", None)
    if entry_epoch and not scored.get("paper_entry_at"):
        scored["paper_entry_at"] = iso_from_epoch_seconds(entry_epoch)
        scored["paper_entry_epoch_seconds"] = int(entry_epoch)
    return scored


def confidence_bucket(confidence_pct: float) -> str:
    if confidence_pct < 55:
        return "50-54"
    if confidence_pct < 60:
        return "55-59"
    if confidence_pct < 66:
        return "60-65"
    return "66+"


def win_loss_stats(
    outcomes: list[dict[str, Any]], *, allocated_only: bool = False
) -> dict[str, Any]:
    rows = [
        row
        for row in outcomes
        if not allocated_only or bool(row.get("allocated", False))
    ]
    signed_returns = [float(row.get("signed_return", 0.0)) for row in rows]
    winners = [value for value in signed_returns if value > 0]
    losers = [value for value in signed_returns if value < 0]
    average_winner_pct = (
        round(100 * statistics.mean(winners), 4) if winners else None
    )
    average_loser_pct = (
        round(100 * statistics.mean(losers), 4) if losers else None
    )
    payoff_ratio = None
    breakeven_win_rate = None
    if average_winner_pct is not None and average_loser_pct not in (None, 0):
        average_loss_abs = abs(average_loser_pct)
        payoff_ratio = round(average_winner_pct / average_loss_abs, 4)
        breakeven_win_rate = round(
            average_loss_abs / (average_winner_pct + average_loss_abs),
            4,
        )
    return {
        "scope": "allocated" if allocated_only else "all_forecasts",
        "forecasts": len(rows),
        "wins": len(winners),
        "losses": len(losers),
        "flat": len(rows) - len(winners) - len(losers),
        "win_rate": round(len(winners) / len(rows), 4) if rows else None,
        "average_winner_pct": average_winner_pct,
        "average_loser_pct": average_loser_pct,
        "payoff_ratio": payoff_ratio,
        "breakeven_win_rate": breakeven_win_rate,
    }


def update_learning_state(
    market_date: str,
    outcomes: list[dict[str, Any]],
    net_pnl: float,
) -> None:
    path = ROOT / "data/learning_state.json"
    state = json.loads(path.read_text())

    def update_group(group: str, key: str, outcome: dict[str, Any]) -> None:
        stats = state.setdefault(group, {}).setdefault(
            key,
            {
                "forecasts": 0,
                "hits": 0,
                "brier_sum": 0.0,
                "signed_return_sum": 0.0,
            },
        )
        stats["forecasts"] += 1
        stats["hits"] += int(outcome["hit"])
        stats["brier_sum"] += float(outcome["brier"])
        stats["signed_return_sum"] += float(outcome["signed_return"])
        stats["hit_rate"] = stats["hits"] / stats["forecasts"]
        stats["mean_brier"] = stats["brier_sum"] / stats["forecasts"]
        stats["mean_signed_return"] = stats["signed_return_sum"] / stats["forecasts"]

    for outcome in outcomes:
        update_group("by_symbol", outcome["symbol"], outcome)
        update_group("by_sector", outcome["sector"], outcome)
        update_group("by_direction", outcome["direction"], outcome)
        update_group(
            "by_confidence",
            confidence_bucket(float(outcome["confidence_pct"])),
            outcome,
        )
    state["completed_sessions"] = int(state.get("completed_sessions", 0)) + 1
    state["cumulative_net_pnl_gbp"] = (
        float(state.get("cumulative_net_pnl_gbp", 0.0)) + net_pnl
    )
    state["last_updated_market_date"] = market_date
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def markdownish_to_html(text: str) -> str:
    """Small safe renderer for the Markdown-style reports sent by email."""

    def inline(value: str) -> str:
        escaped = html.escape(value)
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)

    parts: list[str] = []
    in_list = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line:
            if in_list:
                parts.append("</ul>")
                in_list = False
            continue
        if line.startswith("# "):
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<h1>{inline(line[2:].strip())}</h1>")
        elif line.startswith("## "):
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<h2>{inline(line[3:].strip())}</h2>")
        elif line.startswith("- "):
            if not in_list:
                parts.append("<ul>")
                in_list = True
            parts.append(f"<li>{inline(line[2:].strip())}</li>")
        else:
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<p>{inline(line)}</p>")
    if in_list:
        parts.append("</ul>")
    return "\n".join(parts)


def email_html_shell(title: str, content_html: str) -> str:
    return f"""<!doctype html>
<html>
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
      body {{ margin:0; background:#f6f8fb; color:#152033; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif; }}
      .wrap {{ max-width:760px; margin:0 auto; padding:24px 14px; }}
      .card {{ background:#ffffff; border:1px solid #e4e9f2; border-radius:16px; padding:22px; box-shadow:0 2px 10px rgba(21,32,51,0.06); }}
      h1 {{ margin:0 0 16px; font-size:24px; line-height:1.25; }}
      h2 {{ margin:24px 0 10px; font-size:17px; }}
      p {{ line-height:1.55; margin:10px 0; }}
      ul {{ margin:10px 0 0 20px; padding:0; }}
      li {{ margin:7px 0; line-height:1.45; }}
      table {{ width:100%; border-collapse:collapse; margin:14px 0; font-size:14px; }}
      th, td {{ border-bottom:1px solid #e8edf5; padding:10px 8px; text-align:left; vertical-align:top; }}
      th {{ color:#5b667a; font-size:12px; text-transform:uppercase; letter-spacing:.04em; }}
      .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:10px; margin:14px 0 18px; }}
      .metric {{ background:#f8fafc; border:1px solid #e8edf5; border-radius:12px; padding:12px; }}
      .label {{ color:#5b667a; font-size:12px; margin-bottom:5px; }}
      .value {{ font-size:19px; font-weight:700; }}
      .good {{ color:#137a38; }}
      .bad {{ color:#b42318; }}
      .note {{ color:#5b667a; font-size:13px; }}
    </style>
  </head>
  <body>
    <div class="wrap">
      <div class="card">
        {content_html}
        <p class="note">Paper simulation only; not financial advice.</p>
      </div>
    </div>
  </body>
</html>"""


def send_email(subject: str, body: str, html_body: str | None = None) -> None:
    message = EmailMessage()
    message["From"] = env("SMTP_USERNAME")
    message["To"] = env("REPORT_TO_EMAIL")
    message["Subject"] = subject
    message.set_content(body)
    message.add_alternative(
        html_body or email_html_shell(subject, markdownish_to_html(body)),
        subtype="html",
    )
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(env("SMTP_USERNAME"), env("SMTP_APP_PASSWORD"))
        smtp.send_message(message)


def delivery_error_summary(error: BaseException) -> str:
    """Return a ledger-safe mail failure category without addresses or prose."""

    label = type(error).__name__
    code = getattr(error, "smtp_code", None)
    try:
        numeric_code = int(code) if code is not None else None
    except (TypeError, ValueError):
        numeric_code = None
    return f"{label} (SMTP {numeric_code})" if numeric_code else label


def build_milestone_report(
    config: dict[str, Any],
    reviews: list[dict[str, Any]],
    report_name: str = "testing milestone",
) -> tuple[str, str]:
    sessions = len(reviews)
    outcomes = [
        outcome
        for review in reviews
        for outcome in review.get("outcomes", [])
    ]
    starting_capital = float(config["starting_capital_gbp"])
    closing_capital = float(
        reviews[-1].get("portfolio", {}).get("capital_after_gbp", starting_capital)
    )
    trading_pnl = closing_capital - starting_capital
    api_cost_values = [
        review.get("economics", {}).get("openai_api_cost_gbp")
        for review in reviews
    ]
    api_cost_usd_values = [
        review.get("economics", {}).get("openai_api_cost_usd")
        or review.get("openai_api_usage", {}).get("estimated_cost_usd")
        for review in reviews
    ]
    known_api_costs = [
        float(value) for value in api_cost_values if value is not None
    ]
    known_api_costs_usd = [
        float(value) for value in api_cost_usd_values if value is not None
    ]
    total_api_cost = sum(known_api_costs)
    total_api_cost_usd = sum(known_api_costs_usd)
    all_in_pnl = trading_pnl - total_api_cost
    hits = sum(bool(outcome.get("hit")) for outcome in outcomes)
    hit_rate = hits / len(outcomes) if outcomes else 0.0
    brier_values = [
        float(outcome["brier"]) for outcome in outcomes if outcome.get("brier") is not None
    ]
    mean_brier = statistics.mean(brier_values) if brier_values else 0.0
    max_drawdown = min(
        (
            float(review.get("portfolio", {}).get("drawdown_pct", 0.0))
            for review in reviews
        ),
        default=0.0,
    )
    excess_vs_spy = sum(
        float(review.get("benchmarks", {}).get("excess_vs_spy_gbp", 0.0))
        for review in reviews
    )
    covered_days = sum(
        review.get("economics", {}).get("trading_profit_covered_api_cost") is True
        for review in reviews
    )
    api_calls = sum(
        int(review.get("openai_api_usage", {}).get("calls", 0))
        for review in reviews
    )
    web_search_calls = sum(
        int(review.get("openai_api_usage", {}).get("web_search_calls", 0))
        for review in reviews
    )

    direction_lines = []
    for direction in ("LONG", "SHORT"):
        rows = [row for row in outcomes if row.get("direction") == direction]
        if rows:
            direction_hits = sum(bool(row.get("hit")) for row in rows)
            mean_return = statistics.mean(float(row["signed_return"]) for row in rows)
            direction_lines.append(
                f"- {direction}: {direction_hits}/{len(rows)} hits "
                f"({100 * direction_hits / len(rows):.1f}%), "
                f"mean signed return {100 * mean_return:.3f}%"
            )

    shadow_counts = {action: 0 for action in ("HOLD", "REDUCE", "CLOSE")}
    for review in reviews:
        for item in review.get("research", {}).get("shadow_position_actions", []):
            action = str(item.get("action", "")).upper()
            if action in shadow_counts:
                shadow_counts[action] += 1

    milestone_rules = config["testing_milestones"]
    if sessions < int(milestone_rules["minimum_sessions_for_initial_verdict"]):
        verdict = "EARLY DATA — verify operation and data quality; no performance verdict yet."
    else:
        promising = (
            trading_pnl > 0
            and all_in_pnl > 0
            and excess_vs_spy > 0
            and mean_brier < 0.25
            and max_drawdown
            >= -float(milestone_rules["maximum_acceptable_drawdown_pct"])
        )
        if promising:
            verdict = (
                "PROMISING — continue paper testing. This is not clearance for live trading."
            )
        elif trading_pnl <= 0 or all_in_pnl <= 0:
            verdict = (
                "NOT YET ECONOMIC — trading and operating results do not support live use."
            )
        else:
            verdict = (
                "INCONCLUSIVE — some metrics are positive, but the evidence is not robust."
            )

    subject = (
        f"AI Investor {report_name} — {sessions} sessions — "
        f"{verdict.split(' — ')[0]}"
    )
    body = "\n".join(
        [
            f"# AI Investor {report_name} — {sessions} completed sessions",
            "",
            f"Verdict: **{verdict}**",
            "",
            "## Portfolio economics",
            "",
            f"- Starting paper capital: £{starting_capital:.2f}",
            f"- Closing paper capital: £{closing_capital:.2f}",
            f"- Net trading P/L: £{trading_pnl:.2f} "
            f"({100 * trading_pnl / starting_capital:.2f}%)",
            f"- Estimated OpenAI cost: ${total_api_cost_usd:.2f} / £{total_api_cost:.2f} "
            f"({len(known_api_costs)}/{sessions} sessions measured)",
            f"- All-in P/L after OpenAI cost: £{all_in_pnl:.2f}",
            f"- Profit covered API cost on {covered_days}/{sessions} sessions",
            f"- Excess P/L versus daily SPY benchmark: £{excess_vs_spy:.2f}",
            f"- Maximum drawdown: {max_drawdown:.2f}%",
            "",
            "## Forecast quality",
            "",
            f"- Forecasts scored: {len(outcomes)}",
            f"- Directional hit rate: {100 * hit_rate:.1f}%",
            f"- Mean Brier score: {mean_brier:.3f} (0.250 is the no-skill baseline)",
            *direction_lines,
            "",
            "## Shadow multi-day management",
            "",
            f"- HOLD recommendations: {shadow_counts['HOLD']}",
            f"- REDUCE recommendations: {shadow_counts['REDUCE']}",
            f"- CLOSE recommendations: {shadow_counts['CLOSE']}",
            "- These are training decisions, not executed positions or realised returns.",
            "",
            "## Operating usage",
            "",
            f"- OpenAI calls recorded: {api_calls}",
            f"- Web-search calls recorded: {web_search_calls}",
            "",
            "Paper simulation only; not financial advice.",
        ]
    )
    return subject, body + "\n"


def decision_review_due(
    config: dict[str, Any],
    market_date: str,
    prior_reviews: list[dict[str, Any]],
) -> bool:
    target = config["testing_milestones"].get("decision_review_on_or_after")
    if not target or market_date < str(target):
        return False
    return not any(
        review.get("decision_review_email_status") == "sent"
        for review in prior_reviews
    )


def build_daily_review_html(
    *,
    market_date: str,
    session_type: str,
    capital_before: float,
    net: float,
    capital: float,
    api_cost_usd: float | None,
    api_cost_gbp: float | None,
    cost_adjusted_pnl: float | None,
    profit_covered_api_cost: bool | None,
    hit_rate: float,
    brier: float,
    spy_net: float,
    excess_vs_spy: float,
    equal_weight_net: float | None = None,
    sizing_alpha: float | None = None,
    cash_gbp: float,
    outcomes: list[dict[str, Any]],
    market_summary: str,
    shadow_actions: list[dict[str, Any]],
    managed_portfolio: dict[str, Any] | None = None,
    win_loss: dict[str, Any] | None = None,
) -> str:
    pnl_class = "good" if net >= 0 else "bad"
    cost_class = (
        "good" if profit_covered_api_cost else "bad"
        if profit_covered_api_cost is not None
        else ""
    )
    api_value = (
        (
            f"${api_cost_usd:.2f} / £{api_cost_gbp:.2f}"
            if api_cost_usd is not None
            else f"£{api_cost_gbp:.2f}"
        )
        if api_cost_gbp is not None
        else "Unavailable"
    )
    after_cost_value = (
        f"£{cost_adjusted_pnl:.2f}"
        if cost_adjusted_pnl is not None
        else "Unavailable"
    )
    covered_value = (
        "YES" if profit_covered_api_cost else "NO"
        if profit_covered_api_cost is not None
        else "Unknown"
    )
    equal_weight_value = (
        f"£{equal_weight_net:.2f}" if equal_weight_net is not None else "Unavailable"
    )
    sizing_alpha_value = (
        f"£{sizing_alpha:.2f}" if sizing_alpha is not None else "Unavailable"
    )
    win_loss = win_loss or {}
    all_win_loss = win_loss.get("all_forecasts", {})
    allocated_win_loss = win_loss.get("allocated", {})

    def rate_label(value: float | None) -> str:
        return f"{100 * value:.1f}%" if value is not None else "n/a"

    def pct_label(value: float | None) -> str:
        return f"{value:.2f}%" if value is not None else "n/a"

    def ratio_label(value: float | None) -> str:
        return f"{value:.2f}x" if value is not None else "n/a"

    managed_after = (managed_portfolio or {}).get("state_after", {})
    managed_html = ""
    if managed_after:
        managed_html = f"""
<div class="grid">
  <div class="metric"><div class="label">Managed paper equity</div><div class="value">£{float(managed_after.get('equity_gbp', 0.0)):.2f}</div></div>
  <div class="metric"><div class="label">Managed paper cash</div><div class="value">£{float(managed_after.get('cash_gbp', 0.0)):.2f}</div></div>
  <div class="metric"><div class="label">Open managed positions</div><div class="value">{int(managed_after.get('open_positions_count', 0))}</div></div>
  <div class="metric"><div class="label">Managed unrealised P/L</div><div class="value">£{float(managed_after.get('unrealized_pnl_gbp', 0.0)):.2f}</div></div>
</div>
"""

    def allocation_label(row: dict[str, Any]) -> str:
        notional = float(row.get("notional_gbp", 0.0))
        allocation_pct = row.get("allocation_pct")
        if allocation_pct is None and capital_before > 0:
            allocation_pct = 100 * notional / capital_before
        return f"{float(allocation_pct or 0.0):.1f}% / £{notional:.2f}"

    rows = "\n".join(
        "<tr>"
        f"<td>{html.escape(str(row['symbol']))}</td>"
        f"<td>{html.escape(str(row['direction']))}</td>"
        f"<td>{float(row['confidence_pct']):.0f}%</td>"
        f"<td>{allocation_label(row)}</td>"
        f"<td>{float(row.get('signed_return', 0.0)) * 100:.2f}%</td>"
        f"<td>{'Hit' if row.get('hit') else 'Miss'}</td>"
        "</tr>"
        for row in outcomes
    )
    shadow_rows = "\n".join(
        "<li>"
        f"<strong>{html.escape(str(item['symbol']))}: {html.escape(str(item['action']))}</strong>"
        f" — {html.escape(str(item.get('rationale', 'No rationale supplied.')))}"
        "</li>"
        for item in shadow_actions
    )
    content = f"""
<h1>AI Investor daily review — {html.escape(market_date)}</h1>
<p class="note">Session type: <strong>{html.escape(session_type)}</strong></p>
<div class="grid">
  <div class="metric"><div class="label">Starting balance</div><div class="value">£{capital_before:.2f}</div></div>
  <div class="metric"><div class="label">Net trading P/L</div><div class="value {pnl_class}">£{net:.2f}</div></div>
  <div class="metric"><div class="label">Closing balance</div><div class="value">£{capital:.2f}</div></div>
  <div class="metric"><div class="label">Tomorrow starts with</div><div class="value">£{capital:.2f}</div></div>
</div>
<div class="grid">
  <div class="metric"><div class="label">OpenAI cost</div><div class="value">{api_value}</div></div>
  <div class="metric"><div class="label">P/L after API cost</div><div class="value {cost_class}">{after_cost_value}</div></div>
  <div class="metric"><div class="label">Profit covered API cost</div><div class="value {cost_class}">{covered_value}</div></div>
  <div class="metric"><div class="label">Cash left unallocated</div><div class="value">£{cash_gbp:.2f}</div></div>
</div>
<div class="grid">
  <div class="metric"><div class="label">Win rate</div><div class="value">{rate_label(all_win_loss.get('win_rate', hit_rate))}</div></div>
  <div class="metric"><div class="label">Allocated win rate</div><div class="value">{rate_label(allocated_win_loss.get('win_rate'))}</div></div>
  <div class="metric"><div class="label">Brier score</div><div class="value">{brier:.3f}</div></div>
  <div class="metric"><div class="label">SPY benchmark P/L</div><div class="value">£{spy_net:.2f}</div></div>
</div>
<div class="grid">
  <div class="metric"><div class="label">Average winner</div><div class="value good">{pct_label(allocated_win_loss.get('average_winner_pct'))}</div></div>
  <div class="metric"><div class="label">Average loser</div><div class="value bad">{pct_label(allocated_win_loss.get('average_loser_pct'))}</div></div>
  <div class="metric"><div class="label">Win/loss payoff</div><div class="value">{ratio_label(allocated_win_loss.get('payoff_ratio'))}</div></div>
  <div class="metric"><div class="label">Excess vs SPY</div><div class="value {'good' if excess_vs_spy >= 0 else 'bad'}">£{excess_vs_spy:.2f}</div></div>
</div>
<div class="grid">
  <div class="metric"><div class="label">Equal-weight benchmark</div><div class="value">{equal_weight_value}</div></div>
  <div class="metric"><div class="label">AI sizing alpha</div><div class="value {'good' if (sizing_alpha or 0) >= 0 else 'bad'}">{sizing_alpha_value}</div></div>
</div>
{managed_html}
<h2>Forecast outcomes</h2>
<table>
  <thead><tr><th>Symbol</th><th>Direction</th><th>Confidence</th><th>AI allocation</th><th>Return</th><th>Result</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
<h2>Market summary</h2>
<p>{html.escape(str(market_summary or 'No market summary supplied.'))}</p>
<h2>Shadow multi-day training</h2>
<ul>{shadow_rows or '<li>No valid shadow actions supplied.</li>'}</ul>
"""
    return email_html_shell(f"AI Investor daily review — {market_date}", content)


def credential_check(config: dict[str, Any]) -> None:
    live_quote = quote("SPY")
    daily_history = alphavantage_daily("SPY", config)
    model_result, _ = ask_agent(
        'Return exactly this JSON object and nothing else: {"status":"ok"}',
        config,
    )
    if model_result.get("status") != "ok":
        raise RuntimeError("OpenAI credential check returned an unexpected response")
    if len(daily_history) < 60:
        raise RuntimeError("Alpha Vantage returned insufficient SPY history")
    body = (
        "AI Investor cloud credential check passed.\n\n"
        f"Finnhub SPY price: {live_quote['c']}\n"
        f"Alpha Vantage daily records: {len(daily_history)}\n"
        f"OpenAI model: {os.getenv('OPENAI_MODEL', DEFAULT_OPENAI_MODEL)}\n\n"
        "The scheduled workflow is ready. Paper simulation only."
    )
    send_email("AI Investor setup check passed", body)
    print("All provider, OpenAI, and Gmail credentials passed")


def postmarket(market_date: str, config: dict[str, Any]) -> None:
    review_path = ROOT / "data/reviews.jsonl"
    if any(row.get("market_date") == market_date for row in jsonl(review_path)):
        print("Review already exists; idempotent skip")
        return
    prediction = next(
        (
            row
            for row in jsonl(ROOT / "data/predictions.jsonl")
            if row.get("market_date") == market_date
        ),
        None,
    )
    if not prediction:
        skipped_path = ROOT / "data/skipped_sessions.jsonl"
        if any(row.get("market_date") == market_date for row in jsonl(skipped_path)):
            print("Skipped-session record already exists; idempotent skip")
            return
        skipped = {
            "market_date": market_date,
            "reason": "No valid prediction was created before or during the session.",
            "timestamp": datetime.now(UTC).isoformat(),
            "email_status": "pending",
        }
        try:
            send_email(
                f"AI Investor session skipped — {market_date}",
                "No valid paper prediction was available, so no performance result "
                "was manufactured for this session. This protects the test from "
                "look-ahead bias.\n",
            )
            skipped["email_status"] = "sent"
        except Exception as error:
            skipped["email_status"] = "failed"
            skipped["email_error"] = delivery_error_summary(error)
        append_jsonl(skipped_path, skipped)
        print(f"Session skipped cleanly: no prediction exists for {market_date}")
        return
    quote_symbols = unique_symbols(
        ["SPY"]
        + [str(forecast.get("symbol", "")).upper() for forecast in prediction["forecasts"]]
        + [
            str(position.get("symbol", "")).upper()
            for position in load_portfolio_state(config).get("open_positions", [])
        ]
    )
    quotes = quote_universe(config, quote_symbols)
    outcomes = []
    for forecast in prediction["forecasts"]:
        item = quotes[forecast["symbol"]]
        opened = float(forecast.get("paper_entry_price", item["o"]))
        closed = float(item["c"])
        if opened <= 0 or closed <= 0:
            continue
        outcomes.append(score_forecast(forecast, closed / opened - 1))
    if len(outcomes) < 5:
        raise RuntimeError(f"Only {len(outcomes)}/5 forecasts could be scored")
    spy = quotes["SPY"]
    spy_entry = float(prediction.get("benchmark_entry_price", spy["o"]))
    spy_return = float(spy["c"]) / spy_entry - 1
    allocated = [row for row in outcomes if row["allocated"]]
    capital_before = float(
        prediction.get("allocation_summary", {}).get(
            "capital_before_gbp", carried_capital(config, jsonl(review_path))
        )
    )
    gross = sum(float(row["notional_gbp"]) * row["signed_return"] for row in allocated)
    allocated_notional = sum(float(row["notional_gbp"]) for row in allocated)
    costs = allocated_notional * float(
        config["portfolio"]["round_trip_cost_bps"]
    ) / 10_000
    net = gross - costs
    def equal_weight_notional_for(row: dict[str, Any]) -> float:
        if "equal_weight_notional_gbp" in row:
            return float(row.get("equal_weight_notional_gbp") or 0.0)
        if row.get("allocated"):
            return float(row.get("notional_gbp", 0.0))
        return 0.0

    equal_weight_notional = sum(equal_weight_notional_for(row) for row in outcomes)
    equal_weight_gross = sum(
        equal_weight_notional_for(row) * row["signed_return"]
        for row in outcomes
    )
    equal_weight_costs = equal_weight_notional * float(
        config["portfolio"]["round_trip_cost_bps"]
    ) / 10_000
    equal_weight_net = equal_weight_gross - equal_weight_costs
    prior = jsonl(review_path)
    capital = capital_before + net
    initial_capital = float(config["starting_capital_gbp"])
    peak = max(
        [initial_capital, capital]
        + [float(row["portfolio"]["capital_after_gbp"]) for row in prior]
    )
    drawdown = 100 * (capital / peak - 1)
    spy_cost = capital_before * float(
        config["portfolio"]["round_trip_cost_bps"]
    ) / 10_000
    spy_net = capital_before * spy_return - spy_cost
    managed_state_before_review = load_portfolio_state(config)
    managed_summary_before_review = summarize_portfolio_state(
        mark_portfolio_to_market(copy.deepcopy(managed_state_before_review), quotes)
    )
    research, postmarket_api_usage = ask_agent(
        f"""Use the ai-investor-market-analyst API skill below as binding review process guidance.
<ai-investor-market-analyst-skill>
{market_analyst_skill_text()}
</ai-investor-market-analyst-skill>

Research and explain this US session using web search. Return JSON only with
market_summary, explanations (one per symbol), shadow_position_actions (one per
forecast and one per already-open managed paper position), source_intelligence_review,
strongest_learning and sources.
Use the curated source intelligence config below when reviewing whether any
blog/article reasoning helped or hurt. Do not reward a source for a lucky hit
unless the reasoning was specific, timestamp-valid, and connected to the outcome.
For each source or score that influenced the prediction, classify it as helped,
hurt, neutral, or unknown. Include whether any published metric was live-tracked
or backtested, whether its horizon matched the trade, and whether price action,
source score, and catalyst evidence agreed or contradicted each other.
Source intelligence config: {json.dumps(source_intelligence_config(), separators=(',', ':'))}
Separate documented facts from causal hypotheses; include URLs and publication times.
Each shadow_position_action needs symbol, action HOLD/REDUCE/CLOSE, rationale,
daily_trade_thesis_valid, portfolio_thesis_valid, thesis_still_valid and
next_review_trigger. Act as a multi-day portfolio manager deciding what it
would do next. The daily benchmark still closes exposure at the end of this
session, while the separate managed paper portfolio can carry, reduce, or close
paper positions according to your actions. A daily open-to-close miss should
not force a managed-paper CLOSE unless the separate multi-day portfolio thesis
or portfolio invalidation condition is also broken. Use REDUCE when daily timing
failed but the portfolio thesis remains plausible. Never describe it as
real-money trading.
Date: {market_date}; prediction: {json.dumps(prediction, separators=(',', ':'))};
outcomes: {json.dumps(outcomes, separators=(',', ':'))}; SPY return: {spy_return}.
Managed paper portfolio before review: {json.dumps(managed_summary_before_review, separators=(',', ':'))}.
This is retrospective paper research, not financial advice.""",
        config,
    )
    usage_rows = [postmarket_api_usage]
    premarket_api_usage = prediction.get("openai_api_usage")
    if isinstance(premarket_api_usage, dict):
        usage_rows.insert(0, premarket_api_usage)
    daily_api_usage = combine_openai_usage(usage_rows)
    api_cost_usd = daily_api_usage["estimated_cost_usd"]
    api_cost_gbp = daily_api_usage["estimated_cost_gbp"]
    cost_adjusted_pnl = net - api_cost_gbp if api_cost_gbp is not None else None
    profit_covered_api_cost = (
        net >= api_cost_gbp if api_cost_gbp is not None else None
    )
    shadow_actions = []
    valid_symbols = {row["symbol"] for row in outcomes} | {
        str(position.get("symbol", "")).upper()
        for position in managed_state_before_review.get("open_positions", [])
    }
    allowed_shadow_actions = set(
        config["shadow_position_training"]["allowed_actions"]
    )
    for item in research.get("shadow_position_actions", []):
        symbol = str(item.get("symbol", "")).upper()
        action = str(item.get("action", "")).upper()
        if symbol in valid_symbols and action in allowed_shadow_actions:
            shadow_actions.append({**item, "symbol": symbol, "action": action})
    research["shadow_position_actions"] = shadow_actions
    managed_portfolio = apply_managed_portfolio(
        market_date=market_date,
        prediction=prediction,
        outcomes=outcomes,
        quotes=quotes,
        shadow_actions=shadow_actions,
        config=config,
        state=managed_state_before_review,
    )
    brier = statistics.mean(row["brier"] for row in outcomes)
    log_loss = statistics.mean(row["log_loss"] for row in outcomes)
    hit_rate = sum(row["hit"] for row in outcomes) / len(outcomes)
    daily_win_loss = {
        "all_forecasts": win_loss_stats(outcomes),
        "allocated": win_loss_stats(outcomes, allocated_only=True),
    }
    avg_conf = statistics.mean(float(row["confidence_pct"]) for row in outcomes) / 100
    portfolio = {
        "capital_before_gbp": round(capital_before, 4),
        "allocated_picks": len(allocated),
        "allocated_notional_gbp": round(allocated_notional, 4),
        "cash_gbp": round(capital_before - allocated_notional, 4),
        "gross_pnl_gbp": round(gross, 4),
        "trading_costs_gbp": round(costs, 4),
        "net_pnl_gbp": round(net, 4),
        "capital_after_gbp": round(capital, 4),
        "drawdown_pct": round(drawdown, 4),
    }
    record = {
        "schema_version": CURRENT_LEDGER_SCHEMA_VERSION,
        "run_id": f"postmarket-{market_date}",
        "market_date": market_date,
        "session_type": prediction.get("session_type", "regular_open_to_close"),
        "review_timestamp": datetime.now(UTC).isoformat(),
        "outcomes": outcomes,
        "metrics": {
            "hits": sum(row["hit"] for row in outcomes),
            "hit_rate": hit_rate,
            "avg_confidence_pct": avg_conf * 100,
            "brier_score": brier,
            "log_loss": log_loss,
            "calibration_gap": hit_rate - avg_conf,
            "data_coverage_pct": 100.0,
            "win_loss": daily_win_loss,
        },
        "portfolio": portfolio,
        "allocation_analysis": {
            "mode": prediction.get("allocation_summary", {}).get(
                "allocation_mode", "equal_weight_legacy"
            ),
            "ai_discretionary_net_pnl_gbp": round(net, 4),
            "equal_weight_benchmark_net_pnl_gbp": round(equal_weight_net, 4),
            "sizing_alpha_vs_equal_weight_gbp": round(net - equal_weight_net, 4),
            "equal_weight_allocated_notional_gbp": round(equal_weight_notional, 4),
        },
        "openai_api_usage": daily_api_usage,
        "economics": {
            "openai_api_cost_usd": api_cost_usd,
            "openai_api_cost_gbp": api_cost_gbp,
            "openai_api_raw_estimate_usd": daily_api_usage.get(
                "raw_estimated_cost_usd"
            ),
            "openai_api_cost_source": daily_api_usage.get("cost_source"),
            "usd_to_gbp_assumption": daily_api_usage.get("usd_to_gbp_assumption"),
            "dashboard_adjustment_factor": daily_api_usage.get(
                "dashboard_adjustment_factor"
            ),
            "trading_profit_covered_api_cost": profit_covered_api_cost,
            "net_pnl_after_openai_cost_gbp": (
                round(cost_adjusted_pnl, 4)
                if cost_adjusted_pnl is not None
                else None
            ),
        },
        "benchmarks": {
            "spy_open_to_close_pct": 100 * spy_return,
            "spy_net_pnl_gbp": spy_net,
            "excess_vs_spy_gbp": net - spy_net,
            "equal_weight_net_pnl_gbp": equal_weight_net,
            "sizing_alpha_vs_equal_weight_gbp": net - equal_weight_net,
            "cash_net_pnl_gbp": 0.0,
            "no_skill_brier": 0.25,
        },
        "research": research,
        "managed_paper_portfolio": managed_portfolio,
        "data_provider": "Finnhub quote endpoint",
        "email_status": "pending",
    }
    record["source_usefulness_snapshot"] = source_forward_usefulness(
        jsonl(ROOT / "data/predictions.jsonl"), prior + [record]
    )

    def report_rate(stats: dict[str, Any]) -> str:
        value = stats.get("win_rate")
        return "n/a" if value is None else f"{100 * float(value):.1f}%"

    def report_pct(value: float | None) -> str:
        return "n/a" if value is None else f"{float(value):.2f}%"

    def report_ratio(value: float | None) -> str:
        return "n/a" if value is None else f"{float(value):.2f}x"

    watchlist_outcomes = [
        row for row in outcomes if row.get("universe_scope") == "opportunity_watchlist"
    ]
    watchlist_hits = sum(row["hit"] for row in watchlist_outcomes)
    watchlist_would_have_pnl = sum(
        float(row.get("equal_weight_notional_gbp") or row.get("notional_gbp") or 0.0)
        * float(row.get("signed_return") or 0.0)
        for row in watchlist_outcomes
    )
    invested_pct = (
        100 * allocated_notional / capital_before if capital_before > 0 else 0.0
    )
    managed_after = managed_portfolio.get("state_after", {})

    report = [
        f"# Daily review — {market_date}",
        "",
        f"Session type: **{prediction.get('session_type', 'regular_open_to_close')}**",
        "",
        f"Starting balance: **£{capital_before:.2f}** · "
        f"Net trading P/L: **£{net:.2f}** · Closing balance: **£{capital:.2f}**",
        "",
        (
            f"Estimated OpenAI cost: **${api_cost_usd:.2f} / £{api_cost_gbp:.2f}** · "
            f"P/L after API cost: **£{cost_adjusted_pnl:.2f}** · "
            f"Trading profit covered API cost: "
            f"**{'YES' if profit_covered_api_cost else 'NO'}**"
            if api_cost_usd is not None and api_cost_gbp is not None
            else "Estimated OpenAI cost unavailable for the configured model."
        ),
        "",
        f"Tomorrow's paper starting balance: **£{capital:.2f}** · "
        f"Win rate: **{100 * hit_rate:.1f}%** · Brier: **{brier:.3f}**",
        "",
        (
            "Win-rate economics: "
            f"all forecasts **{daily_win_loss['all_forecasts']['wins']}/"
            f"{daily_win_loss['all_forecasts']['forecasts']}** "
            f"({report_rate(daily_win_loss['all_forecasts'])}) · "
            f"allocated picks **{daily_win_loss['allocated']['wins']}/"
            f"{daily_win_loss['allocated']['forecasts']}** "
            f"({report_rate(daily_win_loss['allocated'])}) · "
            f"average allocated winner **"
            f"{report_pct(daily_win_loss['allocated']['average_winner_pct'])}** · "
            f"average allocated loser **"
            f"{report_pct(daily_win_loss['allocated']['average_loser_pct'])}** · "
            f"payoff ratio **"
            f"{report_ratio(daily_win_loss['allocated']['payoff_ratio'])}**"
        ),
        "",
        f"SPY benchmark: £{spy_net:.2f} · Excess: £{net - spy_net:.2f} · "
        f"Cash: £{portfolio['cash_gbp']:.2f}",
        "",
        f"Equal-weight benchmark: £{equal_weight_net:.2f} · "
        f"AI sizing alpha: £{net - equal_weight_net:.2f}",
        "",
        "Benchmark verdicts: "
        f"{'beat' if net > spy_net else 'lagged'} SPY by £{net - spy_net:.2f} · "
        f"{'beat' if net > equal_weight_net else 'lagged'} equal-weight by £{net - equal_weight_net:.2f} · "
        f"{'beat' if net > 0 else 'lagged'} cash by £{net:.2f} · "
        f"{'covered' if profit_covered_api_cost else 'did not cover'} OpenAI cost",
        "",
        f"Cash/investment decision: invested **{invested_pct:.1f}%** of capital and left "
        f"**£{portfolio['cash_gbp']:.2f}** in cash. Cash helped if low-quality setups were avoided; "
        f"it hurt if equal-weight outperformed discretionary sizing.",
        "",
        (
            f"Opportunity watchlist impact: {len(watchlist_outcomes)} watchlist forecasts · "
            f"{watchlist_hits}/{len(watchlist_outcomes)} hit · "
            f"equal-weight would-have P/L £{watchlist_would_have_pnl:.2f}."
            if watchlist_outcomes
            else "Opportunity watchlist impact: no watchlist forecast was reviewed in this session yet."
        ),
        "",
        (
            "Managed paper portfolio: "
            f"equity £{managed_after.get('equity_gbp', 0.0):.2f} · "
            f"cash £{managed_after.get('cash_gbp', 0.0):.2f} · "
            f"open positions {managed_after.get('open_positions_count', 0)} · "
            f"realised P/L £{managed_after.get('realized_pnl_gbp', 0.0):.2f} · "
            f"unrealised P/L £{managed_after.get('unrealized_pnl_gbp', 0.0):.2f}"
            if managed_portfolio.get("enabled")
            else "Managed paper portfolio disabled."
        ),
        "",
        str(research.get("market_summary", "")),
        "",
        "Managed paper decisions — paper-only and separate from the daily benchmark:",
        *[
            f"- {item['symbol']}: {item['action']} — "
            f"{item.get('rationale', 'No rationale supplied.')}"
            for item in shadow_actions
        ],
        "",
        "Paper simulation only; not financial advice.",
    ]
    report_text = "\n".join(report) + "\n"
    (ROOT / f"reports/{market_date}-review.md").write_text(report_text)
    report_html = build_daily_review_html(
        market_date=market_date,
        session_type=prediction.get("session_type", "regular_open_to_close"),
        capital_before=capital_before,
        net=net,
        capital=capital,
        api_cost_usd=api_cost_usd,
        api_cost_gbp=api_cost_gbp,
        cost_adjusted_pnl=cost_adjusted_pnl,
        profit_covered_api_cost=profit_covered_api_cost,
        hit_rate=hit_rate,
        brier=brier,
        spy_net=spy_net,
        excess_vs_spy=net - spy_net,
        equal_weight_net=equal_weight_net,
        sizing_alpha=net - equal_weight_net,
        cash_gbp=portfolio["cash_gbp"],
        outcomes=outcomes,
        market_summary=str(research.get("market_summary", "")),
        shadow_actions=shadow_actions,
        managed_portfolio=managed_portfolio,
        win_loss=daily_win_loss,
    )
    try:
        send_email(
            f"AI Investor daily review — {market_date} — £{net:.2f} trading P/L",
            report_text,
            report_html,
        )
        record["email_status"] = "sent"
    except Exception as error:
        record["email_status"] = "failed"
        record["email_error"] = delivery_error_summary(error)
    completed_reviews = prior + [record]
    if len(completed_reviews) in config["testing_milestones"][
        "completed_trading_sessions"
    ]:
        milestone_subject, milestone_body = build_milestone_report(
            config, completed_reviews
        )
        try:
            send_email(milestone_subject, milestone_body)
            record["milestone_email_status"] = "sent"
        except Exception as error:
            record["milestone_email_status"] = "failed"
            record["milestone_email_error"] = delivery_error_summary(error)
    if decision_review_due(config, market_date, prior):
        decision_subject, decision_body = build_milestone_report(
            config,
            completed_reviews,
            report_name="November decision review",
        )
        decision_body += (
            "\nThis report supports a manual decision only. "
            "It does not enable or authorise live trading.\n"
        )
        try:
            send_email(decision_subject, decision_body)
            record["decision_review_email_status"] = "sent"
        except Exception as error:
            record["decision_review_email_status"] = "failed"
            record["decision_review_email_error"] = delivery_error_summary(error)
    append_jsonl(review_path, record)
    update_learning_state(market_date, outcomes, net)
    with (ROOT / "data/performance.csv").open("a", newline="") as handle:
        csv.writer(handle).writerow(
            [
                market_date,
                5,
                len(allocated),
                capital_before,
                allocated_notional,
                portfolio["cash_gbp"],
                record["metrics"]["hits"],
                hit_rate,
                avg_conf * 100,
                brier,
                log_loss,
                gross,
                costs,
                net,
                capital,
                api_cost_gbp if api_cost_gbp is not None else "",
                cost_adjusted_pnl if cost_adjusted_pnl is not None else "",
                profit_covered_api_cost if profit_covered_api_cost is not None else "",
                100 * spy_return,
                spy_net,
                net - spy_net,
                drawdown,
                100.0,
            ]
        )
    append_jsonl(
        ROOT / "data/daily_market.jsonl",
        {
            "schema_version": 2,
            "market_date": market_date,
            "provider": "Finnhub",
            "quotes": {
                symbol: {
                    "open": item["o"],
                    "close": item["c"],
                    "previous_close": item["pc"],
                    "observed_at": iso_from_epoch_seconds(item["t"]),
                    "provider_epoch_seconds": int(item["t"]),
                }
                for symbol, item in quotes.items()
            },
        },
    )
    with (ROOT / "LEARNINGS.md").open("a") as handle:
        handle.write(
            f"\n## Live review {market_date}\n\n- "
            f"{research.get('strongest_learning', 'No defensible learning identified.')}\n"
        )


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in (
        "check",
        "bootstrap",
        "premarket",
        "late-start",
        "postmarket",
        "source-refresh",
    ):
        raise SystemExit(
            "Usage: cloud_agent.py check|bootstrap|premarket|late-start|postmarket|source-refresh"
        )
    mode = sys.argv[1]
    config = load_config()
    if enforce_showcase_boundary(config, mode):
        print(
            "PASS: public showcase mode is synthetic and operational "
            "side-effecting commands are disabled"
        )
        return
    if mode == "check":
        credential_check(config)
        return
    if mode == "bootstrap":
        bootstrap_history(config)
        return
    if mode == "source-refresh":
        source_refresh(config)
        return
    market_date, session = today_session()
    if not session:
        print(f"{market_date} is not a US trading day; clean skip")
        return
    assert_run_window(mode, market_date, session)
    if mode in ("premarket", "late-start"):
        premarket(market_date, config, late_start=mode == "late-start")
    else:
        postmarket(market_date, config)


if __name__ == "__main__":
    main()
