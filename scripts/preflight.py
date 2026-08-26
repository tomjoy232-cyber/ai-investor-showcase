#!/usr/bin/env python3
"""Validate the public showcase configuration and synthetic runtime fixtures."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime
from pathlib import Path

if __package__:
    from .generate_synthetic_fixtures import derive_fixtures, verify_fixtures
else:  # pragma: no cover - direct script execution
    from generate_synthetic_fixtures import derive_fixtures, verify_fixtures


ROOT = Path(__file__).resolve().parents[1]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {message}")


def require_iso_timestamp(value: object, label: str) -> None:
    text = str(value or "")
    require(bool(text), f"{label} is missing")
    require(
        text.endswith("Z") or "+" in text[10:] or "-" in text[10:],
        f"{label} must include a timezone offset",
    )
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise SystemExit(f"FAIL: {label} is not valid ISO 8601: {text}") from error


def numeric_timestamp_paths(value: object, prefix: str = "") -> list[str]:
    paths: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if "timestamp" in str(key).lower() and isinstance(child, (int, float)):
                paths.append(path)
            paths.extend(numeric_timestamp_paths(child, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            paths.extend(numeric_timestamp_paths(child, f"{prefix}[{index}]"))
    return paths


def require_no_numeric_timestamps(record: dict, label: str) -> None:
    paths = numeric_timestamp_paths(record)
    require(not paths, f"{label} contains numeric timestamp fields: {', '.join(paths[:5])}")


def main() -> None:
    required = [
        "README.md",
        "ARCHITECTURE.md",
        "DATA_PROVENANCE.md",
        "SECURITY.md",
        "config/strategy.json",
        "config/source_intelligence.json",
        "skills/ai-investor-market-analyst/SKILL.md",
        "data/README.md",
        "data/FIXTURE_MANIFEST.json",
        "data/predictions.jsonl",
        "data/reviews.jsonl",
        "data/skipped_sessions.jsonl",
        "data/daily_market.jsonl",
        "data/historical_daily.jsonl",
        "data/learning_state.json",
        "data/portfolio_state.json",
        "data/portfolio_events.jsonl",
        "data/performance.csv",
        "data/baseline_open_close.csv",
    ]
    for relative in required:
        path = ROOT / relative
        require(path.exists(), f"missing {relative}")
        require(path.is_file(), f"{relative} is not a file")

    config = json.loads((ROOT / "config/strategy.json").read_text())
    source_config = json.loads((ROOT / "config/source_intelligence.json").read_text())
    showcase = config.get("showcase", {})
    require(
        showcase.get("synthetic_data_only") is True,
        "public showcase must keep synthetic_data_only enabled",
    )
    require(
        showcase.get("performance_claims_allowed") is False,
        "public showcase must forbid performance claims",
    )
    require(
        source_config.get("synthetic_template") is True,
        "source intelligence must remain an illustrative template",
    )
    source_rows = source_config.get("sources", [])
    require(10 <= len(source_rows) <= 20, "source intelligence must contain 10-20 sources")
    require(source_config.get("performance_policy"), "source performance policy is missing")
    require(
        len({row.get("id") for row in source_rows}) == len(source_rows),
        "source intelligence contains duplicate source ids",
    )
    for source in source_rows:
        require(source.get("id"), "source intelligence entry missing id")
        require(source.get("name"), f"source intelligence entry missing name: {source}")
        require(
            str(source.get("url", "")).startswith("https://"),
            f"source intelligence source has invalid URL: {source.get('id')}",
        )
        require(
            source.get("trust_tier"),
            f"source intelligence source missing trust_tier: {source.get('id')}",
        )
        tracking = source.get("performance_tracking")
        if tracking:
            require(
                isinstance(tracking.get("metric_names", []), list),
                f"source performance metric_names must be a list: {source.get('id')}",
            )
            require(
                tracking.get("published_metric_confidence"),
                f"source performance confidence missing: {source.get('id')}",
            )
    scored_sources = [
        row
        for row in source_rows
        if (row.get("performance_tracking") or {}).get("published_stock_score_available")
        or (row.get("performance_tracking") or {}).get("published_win_rate_available")
    ]
    require(len(scored_sources) >= 2, "at least two scored-source schema examples are required")
    market_skill = (ROOT / "skills/ai-investor-market-analyst/SKILL.md").read_text()
    require(
        "name: ai-investor-market-analyst" in market_skill,
        "market analyst skill name is missing",
    )
    require(
        "paper simulation" in market_skill.lower()
        and "no brokerage orders" in market_skill.lower(),
        "market analyst skill is missing paper-only guardrails",
    )
    require(
        "allocation" in market_skill.lower()
        and "postmarket review" in market_skill.lower(),
        "market analyst skill is missing allocation or review guidance",
    )
    require(
        "source intelligence" in market_skill.lower(),
        "market analyst skill is missing source intelligence guidance",
    )
    portfolio = config["portfolio"]
    shadow_rules = config.get("shadow_position_training", {})
    managed_portfolio = config.get("managed_paper_portfolio", {})
    candidate_prescreen = config.get("candidate_prescreen", {})
    opportunity_discovery = config.get("opportunity_discovery", {})
    finnhub_expanded_discovery = config.get("finnhub_expanded_discovery", {})
    cost_reporting = config["openai_cost_reporting"]
    rules = config["selection_rules"]
    weights = config["feature_weights"]

    require(config["starting_capital_gbp"] == 100.0, "starting capital is not £100")
    require(
        len(config["universe"]) == 10,
        "core universe must contain exactly 10 symbols",
    )
    require(
        portfolio["maximum_active_positions"] * portfolio["notional_per_pick_gbp"]
        <= config["starting_capital_gbp"],
        "equal-weight fallback allocation exceeds starting capital",
    )
    require(
        portfolio.get("allocation_mode")
        in ("equal_weight", "ai_discretionary_guardrailed"),
        "unsupported allocation mode",
    )
    require(
        0
        <= float(portfolio.get("minimum_position_pct", 0))
        <= float(portfolio.get("maximum_position_pct", 100))
        <= float(portfolio.get("maximum_total_allocation_pct", 100))
        <= 100,
        "position allocation percentage caps are inconsistent",
    )
    require(
        0 < float(portfolio.get("maximum_sector_pct", 100)) <= 100,
        "sector allocation cap is invalid",
    )
    require(portfolio["allow_cash"] is True, "cash abstention is disabled")
    learning_probe = portfolio.get("learning_probe", {})
    require(learning_probe.get("enabled") is True, "learning probe is disabled")
    require(
        learning_probe.get("paper_only") is True,
        "learning probe must remain paper-only",
    )
    probe_positions = int(learning_probe.get("target_positions", 0))
    probe_pct = float(learning_probe.get("allocation_pct_per_position", 0))
    probe_max_total = float(learning_probe.get("maximum_total_allocation_pct", 0))
    probe_min_confidence = float(learning_probe.get("minimum_confidence_pct", 0))
    require(
        1 <= probe_positions <= int(portfolio["maximum_active_positions"]),
        "learning probe target_positions is invalid",
    )
    require(
        float(portfolio["minimum_position_pct"])
        <= probe_pct
        <= float(portfolio["maximum_position_pct"]),
        "learning probe allocation_pct_per_position is outside position caps",
    )
    require(
        probe_pct * probe_positions
        <= probe_max_total
        <= float(portfolio["maximum_total_allocation_pct"]),
        "learning probe total allocation cap is inconsistent",
    )
    require(
        float(config["selection_rules"]["minimum_forecast_confidence_pct"])
        <= probe_min_confidence
        <= float(config["selection_rules"]["minimum_allocation_confidence_pct"]),
        "learning probe confidence threshold is outside forecast/allocation bounds",
    )
    require(
        learning_probe.get("core_universe_only") is True,
        "learning probe must stay in the core universe",
    )
    require(
        learning_probe.get("requires_model_data_quality") is True
        and learning_probe.get("requires_provider_data_quality") is True,
        "learning probe must require model and provider data quality",
    )
    min_hold = int(shadow_rules.get("minimum_holding_days", 0))
    max_hold = int(shadow_rules.get("maximum_holding_days", 0))
    require(shadow_rules.get("enabled") is True, "shadow position training is disabled")
    require(
        1 <= min_hold <= max_hold,
        "shadow position training holding-period bounds are invalid",
    )
    require(
        max_hold >= 252,
        "shadow position training horizon is shorter than one trading year",
    )
    require(
        managed_portfolio.get("enabled") is True,
        "managed paper portfolio is disabled",
    )
    require(
        managed_portfolio.get("paper_only") is True,
        "managed portfolio must remain paper-only",
    )
    require(
        0 < float(managed_portfolio.get("reduce_fraction", 0)) <= 1,
        "managed portfolio reduce_fraction is invalid",
    )
    require(
        candidate_prescreen.get("enabled") is True,
        "candidate prescreen is disabled",
    )
    require(
        candidate_prescreen.get("advisory_only") is True,
        "candidate prescreen must remain advisory-only",
    )
    source_quality_rules = candidate_prescreen.get("source_quality_rules", {})
    for rule in (
        "require_horizon_match",
        "require_price_source_catalyst_agreement_for_large_allocation",
        "require_same_day_breadth_confirmation_for_small_cap_allocations",
        "score_horizon_mismatch_as_hold_context_not_day_trade",
    ):
        require(
            source_quality_rules.get(rule) is True,
            f"candidate prescreen source-quality rule disabled: {rule}",
        )
    require(
        5 <= int(candidate_prescreen.get("max_symbols_for_deep_ai_reasoning", 0))
        <= len(config["universe"])
        + int(opportunity_discovery.get("max_daily_watchlist_symbols", 0))
        + int(finnhub_expanded_discovery.get("max_daily_symbols", 0)),
        "candidate prescreen deep-reasoning limit is invalid",
    )
    require(
        opportunity_discovery.get("enabled") is True,
        "opportunity discovery is disabled",
    )
    watchlist = opportunity_discovery.get("watchlist", [])
    require(
        isinstance(watchlist, list) and len(watchlist) >= 20,
        "opportunity discovery watchlist must contain at least 20 symbols",
    )
    require(
        len({str(symbol).upper() for symbol in watchlist}) == len(watchlist),
        "opportunity discovery watchlist contains duplicates",
    )
    require(
        all(str(symbol).upper() not in set(config["universe"]) for symbol in watchlist),
        "opportunity discovery watchlist must not duplicate core universe",
    )
    require(
        1 <= int(opportunity_discovery.get("max_daily_watchlist_symbols", 0)) <= 5,
        "opportunity discovery daily symbol limit is invalid",
    )
    require(
        0 <= int(opportunity_discovery.get("max_watchlist_candidates_in_prompt", 0))
        <= int(opportunity_discovery.get("max_daily_watchlist_symbols", 0)),
        "opportunity discovery prompt candidate limit is invalid",
    )
    require(
        int(opportunity_discovery.get("allow_watchlist_allocations_after_completed_sessions", 0)) >= 0,
        "opportunity discovery allocation threshold is invalid",
    )
    require(
        finnhub_expanded_discovery.get("enabled") is True,
        "Finnhub expanded discovery is disabled",
    )
    require(
        0 <= int(finnhub_expanded_discovery.get("max_daily_symbols", 0)) <= 10,
        "Finnhub expanded discovery daily symbol limit is invalid",
    )
    require(
        int(finnhub_expanded_discovery.get("minimum_history_sessions", 0)) >= 20,
        "Finnhub expanded discovery minimum history is too low",
    )
    all_configured_symbols = set(config["universe"]) | {str(symbol).upper() for symbol in watchlist}
    require(
        all(symbol in config["symbol_sectors"] for symbol in all_configured_symbols),
        "symbol_sectors missing at least one configured core/watchlist symbol",
    )
    require(
        int(config["data_quality"].get("alpha_vantage_daily_request_budget", 0))
        >= len(config["universe"]) + int(opportunity_discovery.get("max_daily_watchlist_symbols", 0)),
        "Alpha Vantage daily budget cannot hydrate core plus discovery symbols",
    )
    require(
        int(config["data_quality"].get("alpha_vantage_daily_request_budget", 0))
        <= 15,
        "Alpha Vantage daily budget exceeds the 15-request project boundary",
    )
    require(
        int(config["data_quality"].get("alpha_vantage_free_daily_limit", 0)) == 25,
        "Alpha Vantage configured free daily limit must be 25",
    )
    require(
        int(config["data_quality"].get("alpha_vantage_free_daily_limit", 0))
        - int(config["data_quality"].get("alpha_vantage_daily_request_budget", 0))
        >= 10,
        "Alpha Vantage daily reserve is below 10 requests",
    )
    require(
        int(config["data_quality"].get("finnhub_daily_candle_request_budget", 0))
        >= int(finnhub_expanded_discovery.get("max_daily_symbols", 0)),
        "Finnhub candle budget cannot hydrate expanded discovery symbols",
    )
    require(
        int(config["data_quality"].get("finnhub_quote_request_budget", 0))
        >= len(config["universe"])
        + int(opportunity_discovery.get("max_daily_watchlist_symbols", 0))
        + int(finnhub_expanded_discovery.get("max_daily_symbols", 0)),
        "Finnhub quote budget cannot hydrate the full research board",
    )
    provider_request_path = ROOT / "data/provider_requests.jsonl"
    require(
        not provider_request_path.exists(),
        "provider request journals must not be committed to the public showcase",
    )
    if provider_request_path.exists():
        alpha_requests_by_date: dict[str, int] = {}
        for line_number, line in enumerate(
            provider_request_path.read_text().splitlines(), 1
        ):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                raise SystemExit(
                    "FAIL: provider request journal contains invalid JSON at "
                    f"line {line_number}"
                ) from error
            require(
                record.get("provider") == "Alpha Vantage"
                and record.get("endpoint") == "TIME_SERIES_DAILY"
                and record.get("event") == "reserved_attempt",
                f"provider request journal line {line_number} is unsupported",
            )
            request_date = str(record.get("request_date") or "")
            try:
                date.fromisoformat(request_date)
            except ValueError as error:
                raise SystemExit(
                    "FAIL: provider request journal has an invalid request_date at "
                    f"line {line_number}"
                ) from error
            require_iso_timestamp(
                record.get("reserved_at"),
                f"provider request journal line {line_number} reserved_at",
            )
            require(
                bool(record.get("symbol")),
                f"provider request journal line {line_number} has no symbol",
            )
            alpha_requests_by_date[request_date] = (
                alpha_requests_by_date.get(request_date, 0) + 1
            )
        for request_date, count in alpha_requests_by_date.items():
            require(
                count
                <= int(
                    config["data_quality"].get(
                        "alpha_vantage_daily_request_budget", 0
                    )
                ),
                "Alpha Vantage request journal exceeds the configured daily "
                f"budget on {request_date}: {count}",
            )
    prescreen_weights = candidate_prescreen.get("weights", {})
    require(
        abs(sum(float(value) for value in prescreen_weights.values()) - 1.0) < 1e-9,
        "candidate prescreen weights do not sum to 1",
    )
    require(
        0 < float(cost_reporting["usd_to_gbp"]) < 2,
        "USD to GBP assumption is invalid",
    )
    require(
        0 < float(cost_reporting.get("dashboard_adjustment_factor", 1.0)) <= 2,
        "OpenAI dashboard adjustment factor is invalid",
    )
    require(abs(sum(weights.values()) - 1.0) < 1e-9, "feature weights do not sum to 1")
    require(
        rules["minimum_forecast_confidence_pct"]
        <= rules["minimum_allocation_confidence_pct"]
        <= rules["warmup_maximum_confidence_pct"]
        <= rules["maximum_confidence_pct"],
        "confidence thresholds are inconsistent",
    )

    ledgers: dict[str, list[dict]] = {}
    for name in (
        "predictions.jsonl",
        "reviews.jsonl",
        "skipped_sessions.jsonl",
        "daily_market.jsonl",
        "historical_daily.jsonl",
        "portfolio_events.jsonl",
    ):
        rows_for_file = []
        for line_number, line in enumerate(
            (ROOT / "data" / name).read_text().splitlines(), start=1
        ):
            if line.strip():
                try:
                    rows_for_file.append(json.loads(line))
                except json.JSONDecodeError as error:
                    raise SystemExit(
                        f"FAIL: data/{name}:{line_number}: {error}"
                    ) from error
        ledgers[name] = rows_for_file

    for name in ("predictions.jsonl", "reviews.jsonl"):
        for record in ledgers[name]:
            require(
                (record.get("provenance") or {}).get("kind") == "synthetic_fixture",
                f"data/{name} contains a record without synthetic provenance",
            )
    for name in (
        "daily_market.jsonl",
        "historical_daily.jsonl",
        "portfolio_events.jsonl",
        "skipped_sessions.jsonl",
    ):
        for record in ledgers[name]:
            require(
                record.get("synthetic") is True,
                f"data/{name} contains a record without synthetic=true",
            )

    prediction_dates = [row.get("market_date") for row in ledgers["predictions.jsonl"]]
    review_dates = [row.get("market_date") for row in ledgers["reviews.jsonl"]]
    require(
        len(prediction_dates) == len(set(prediction_dates)),
        "predictions.jsonl contains duplicate market_date records",
    )
    require(
        len(review_dates) == len(set(review_dates)),
        "reviews.jsonl contains duplicate market_date records",
    )
    require(
        set(review_dates).issubset(set(prediction_dates)),
        "reviews.jsonl contains a market_date without a matching prediction",
    )

    required_forecast_fields = {
        "symbol",
        "direction",
        "confidence_pct",
        "allocation_rationale",
        "thesis",
        "bull_case",
        "bear_case",
        "invalidation_condition",
        "known_catalysts",
        "data_quality_passed",
        "evidence_beyond_gap",
        "intended_holding_days",
        "shadow_management_plan",
        "shadow_exit_conditions",
    }
    for record in ledgers["predictions.jsonl"]:
        if int(record.get("schema_version", 0) or 0) < 5:
            continue
        label = f"prediction {record.get('market_date')}"
        require_iso_timestamp(record.get("prediction_timestamp"), f"{label} prediction_timestamp")
        require_iso_timestamp(record.get("data_cutoff_timestamp"), f"{label} data_cutoff_timestamp")
        require_no_numeric_timestamps(record, label)
        forecasts = record.get("forecasts", [])
        require(
            len(forecasts) == int(config["portfolio"]["forecast_count"]),
            f"{label} must contain exactly configured forecast_count forecasts",
        )
        require(
            len({row.get("symbol") for row in forecasts}) == len(forecasts),
            f"{label} contains duplicate forecast symbols",
        )
        for forecast in forecasts:
            missing = required_forecast_fields - set(forecast)
            require(
                not missing,
                f"{label} {forecast.get('symbol')} missing fields: {', '.join(sorted(missing))}",
            )
            require(
                not forecast.get("allocated") or forecast.get("data_quality_passed") is True,
                f"{label} {forecast.get('symbol')} allocated despite failed data quality",
            )
            require(
                forecast.get("provider_data_quality_passed", True) is True
                or not forecast.get("allocated"),
                f"{label} {forecast.get('symbol')} allocated despite missing provider data",
            )
            symbol = str(forecast.get("symbol") or "").upper()
            require(symbol in config["universe"], f"{label} has out-of-universe symbol {symbol}")
            require(
                forecast.get("sector") == config["symbol_sectors"].get(symbol),
                f"{label} {symbol} sector does not match code-owned strategy mapping",
            )

    for record in ledgers["reviews.jsonl"]:
        if int(record.get("schema_version", 0) or 0) < 5:
            continue
        label = f"review {record.get('market_date')}"
        require_iso_timestamp(record.get("review_timestamp"), f"{label} review_timestamp")
        require_no_numeric_timestamps(record, label)
        require(
            len(record.get("outcomes", [])) == int(config["portfolio"]["forecast_count"]),
            f"{label} must contain exactly configured forecast_count outcomes",
        )

    for record in ledgers["daily_market.jsonl"]:
        if int(record.get("schema_version", 0) or 0) < 2:
            continue
        label = f"daily_market {record.get('market_date')}"
        require_no_numeric_timestamps(record, label)
        for symbol, quote in (record.get("quotes") or {}).items():
            require_iso_timestamp(
                quote.get("observed_at"),
                f"{label} {symbol} observed_at",
            )

    for record in ledgers["portfolio_events.jsonl"]:
        if int(record.get("schema_version", 0) or 0) < 2:
            continue
        label = f"portfolio event {record.get('market_date')}"
        require_iso_timestamp(record.get("timestamp"), f"{label} timestamp")
        require(record.get("review_id"), f"{label} missing review_id")
        require(record.get("idempotency_key"), f"{label} missing idempotency_key")

    learning_state = json.loads((ROOT / "data/learning_state.json").read_text())
    require(learning_state.get("synthetic") is True, "learning_state.json is not synthetic")
    require(
        all(
            key in learning_state
            for key in (
                "completed_sessions",
                "by_symbol",
                "by_sector",
                "by_direction",
                "by_confidence",
            )
        ),
        "learning_state.json schema is incomplete",
    )
    portfolio_state = json.loads((ROOT / "data/portfolio_state.json").read_text())
    require(portfolio_state.get("synthetic") is True, "portfolio_state.json is not synthetic")
    require(
        portfolio_state.get("mode") == "managed_paper_portfolio",
        "portfolio_state.json mode is invalid",
    )
    require(
        isinstance(portfolio_state.get("open_positions"), list),
        "portfolio_state.json open_positions must be a list",
    )
    require(
        float(portfolio_state.get("cash_gbp", 0.0)) >= 0,
        "portfolio_state.json cash cannot be negative",
    )
    require(
        portfolio_state.get("last_updated")
        and ("+" in portfolio_state["last_updated"] or portfolio_state["last_updated"].endswith("Z")),
        "portfolio_state.json last_updated must include a timezone offset",
    )
    if int(portfolio_state.get("schema_version", 0) or 0) >= 2:
        require_no_numeric_timestamps(portfolio_state, "portfolio_state.json")
        require_iso_timestamp(portfolio_state.get("last_updated"), "portfolio_state.json last_updated")

    expected_header = [
        "market_date",
        "forecasts",
        "allocated_picks",
        "capital_before_gbp",
        "allocated_notional_gbp",
        "cash_gbp",
        "hits",
        "hit_rate",
        "avg_confidence_pct",
        "brier_score",
        "log_loss",
        "gross_pnl_gbp",
        "trading_costs_gbp",
        "net_pnl_gbp",
        "capital_after_gbp",
        "openai_api_cost_gbp",
        "net_pnl_after_openai_cost_gbp",
        "trading_profit_covered_api_cost",
        "spy_open_to_close_pct",
        "spy_benchmark_net_pnl_gbp",
        "excess_pnl_vs_spy_gbp",
        "drawdown_pct",
        "data_coverage_pct",
    ]
    with (ROOT / "data/performance.csv").open(newline="") as handle:
        rows = [row for row in csv.reader(handle) if row]
    require(bool(rows), "performance.csv has no header")
    require(rows[0] == expected_header, "performance.csv header does not match schema")
    require(all(len(row) == len(expected_header) for row in rows), "bad CSV row width")
    require(
        len(rows) - 1 == len(ledgers["reviews.jsonl"]),
        "performance.csv row count does not match reviews.jsonl",
    )

    baseline = list(csv.DictReader((ROOT / "data/baseline_open_close.csv").open()))
    require(bool(baseline), "synthetic baseline must contain at least one row")
    require(
        len({(row["date"], row["symbol"]) for row in baseline}) == len(baseline),
        "historical baseline contains duplicate date/symbol rows",
    )
    require(
        all(row.get("source") == "Synthetic fixture" for row in baseline),
        "baseline contains a non-synthetic source label",
    )

    data_dir = ROOT / "data"
    manifest = json.loads((data_dir / "FIXTURE_MANIFEST.json").read_text())
    require(
        manifest.get("fixture_kind") == "independently_invented_synthetic",
        "fixture manifest kind is invalid",
    )
    for flag in ("contains_provider_data", "contains_model_outputs", "contains_operational_history"):
        require(manifest.get(flag) is False, f"fixture manifest must set {flag}=false")
    declared = sorted(manifest.get("files", []))
    actual = sorted(
        path.relative_to(data_dir).as_posix()
        for path in data_dir.rglob("*")
        if path.is_file()
        and path.relative_to(data_dir).as_posix()
        not in {"README.md", "FIXTURE_MANIFEST.json"}
    )
    require(declared == actual, "fixture manifest does not match committed runtime files")
    require(all("/" not in item for item in actual), "nested data files are forbidden")

    scenario_date = str(manifest.get("scenario_date") or "")
    require(
        set(prediction_dates) == {scenario_date},
        "prediction date does not match fixture scenario_date",
    )
    require(
        set(review_dates) == {scenario_date},
        "review date does not match fixture scenario_date",
    )
    require(
        {row[0] for row in rows[1:]} == {scenario_date},
        "performance date does not match fixture scenario_date",
    )
    require(
        {row["date"] for row in baseline} == {scenario_date},
        "baseline date does not match fixture scenario_date",
    )
    require(
        portfolio_state.get("last_market_date") == scenario_date,
        "portfolio state date does not match fixture scenario_date",
    )

    for record in ledgers["historical_daily.jsonl"]:
        require(
            record.get("provider") == "Synthetic fixture",
            "historical_daily contains a non-synthetic provider label",
        )
    for record in ledgers["daily_market.jsonl"]:
        require(
            record.get("provider") == "Synthetic fixture",
            "daily_market contains a non-synthetic provider label",
        )

    verify_fixtures(derive_fixtures())
    print(
        "PASS: synthetic showcase config, fixtures, guardrails, schemas, "
        "and derived accounting reconcile"
    )


if __name__ == "__main__":
    main()
