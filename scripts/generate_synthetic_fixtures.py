#!/usr/bin/env python3
"""Derive the public fixture ledgers through the real scoring/accounting code.

The default mode is read-only and fails when a committed derived fixture has
drifted. ``--write`` is an explicit maintainer action for regenerating only the
independently invented public fixture files.
"""

from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import statistics
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if __package__:
    from . import cloud_agent as agent
else:  # pragma: no cover - direct script execution
    import cloud_agent as agent


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def load_single_jsonl(name: str) -> dict:
    rows = [
        json.loads(line)
        for line in (DATA / name).read_text().splitlines()
        if line.strip()
    ]
    if len(rows) != 1:
        raise RuntimeError(f"data/{name} must contain exactly one fixture record")
    return rows[0]


def compact_jsonl(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


def derive_fixtures() -> dict[str, object]:
    config = json.loads((ROOT / "config/strategy.json").read_text())
    prediction = load_single_jsonl("predictions.jsonl")
    review = load_single_jsonl("reviews.jsonl")
    market = load_single_jsonl("daily_market.jsonl")
    market_date = str(prediction["market_date"])
    capital_before = float(
        prediction.get("allocation_summary", {}).get("capital_before_gbp", 100.0)
    )

    forecasts = agent.validate_forecasts(
        {"forecasts": copy.deepcopy(prediction["forecasts"])},
        config,
        completed=int(prediction.get("completed_live_sessions_before_run", 0)),
        capital_before_gbp=capital_before,
    )
    prediction["forecasts"] = forecasts
    allocated = [row for row in forecasts if row["allocated"]]
    allocated_notional = sum(float(row["notional_gbp"]) for row in allocated)
    equal_weight_notional = sum(
        float(row["equal_weight_notional_gbp"]) for row in forecasts
    )
    prediction["allocation_summary"] = {
        "forecast_count": len(forecasts),
        "allocated_count": len(allocated),
        "learning_probe_count": 0,
        "learning_probe_allocation_pct": 0.0,
        "allocation_mode": config["portfolio"]["allocation_mode"],
        "capital_before_gbp": round(capital_before, 4),
        "notional_per_pick_gbp": round(
            float(config["portfolio"]["notional_per_pick_gbp"]), 4
        ),
        "allocated_notional_gbp": round(allocated_notional, 4),
        "cash_gbp": round(capital_before - allocated_notional, 4),
        "equal_weight_benchmark_notional_gbp": round(equal_weight_notional, 4),
    }

    quote_rows = market["quotes"]
    outcomes = []
    for forecast in forecasts:
        quote = quote_rows[forecast["symbol"]]
        raw_return = float(quote["close"]) / float(quote["open"]) - 1
        outcome = agent.score_forecast(copy.deepcopy(forecast), raw_return)
        outcome["net_pnl_gbp"] = round(
            float(outcome["notional_gbp"]) * float(outcome["signed_return"]),
            2,
        )
        outcomes.append(outcome)

    allocated_outcomes = [row for row in outcomes if row["allocated"]]
    gross = sum(
        float(row["notional_gbp"]) * float(row["signed_return"])
        for row in allocated_outcomes
    )
    trading_costs = allocated_notional * float(
        config["portfolio"]["round_trip_cost_bps"]
    ) / 10_000
    net = gross - trading_costs
    capital_after = capital_before + net
    equal_weight_gross = sum(
        float(row["equal_weight_notional_gbp"]) * float(row["signed_return"])
        for row in outcomes
    )
    equal_weight_costs = equal_weight_notional * float(
        config["portfolio"]["round_trip_cost_bps"]
    ) / 10_000
    equal_weight_net = equal_weight_gross - equal_weight_costs

    with (DATA / "baseline_open_close.csv").open(newline="") as handle:
        baseline_rows = list(csv.DictReader(handle))
    benchmark = next(
        row
        for row in baseline_rows
        if row["date"] == market_date and row["symbol"] == "SPY"
    )
    spy_return = float(benchmark["close"]) / float(benchmark["open"]) - 1
    spy_cost = capital_before * float(
        config["portfolio"]["round_trip_cost_bps"]
    ) / 10_000
    spy_net = capital_before * spy_return - spy_cost

    hit_rate = sum(bool(row["hit"]) for row in outcomes) / len(outcomes)
    avg_confidence_pct = statistics.mean(
        float(row["confidence_pct"]) for row in outcomes
    )
    brier = statistics.mean(float(row["brier"]) for row in outcomes)
    log_loss = statistics.mean(float(row["log_loss"]) for row in outcomes)
    api_cost_gbp = float((review.get("economics") or {}).get("openai_api_cost_gbp", 0.2))

    review.update(
        {
            "run_id": f"postmarket-{market_date}",
            "outcomes": outcomes,
            "metrics": {
                "hits": sum(bool(row["hit"]) for row in outcomes),
                "hit_rate": hit_rate,
                "avg_confidence_pct": avg_confidence_pct,
                "brier_score": brier,
                "log_loss": log_loss,
                "calibration_gap": hit_rate - avg_confidence_pct / 100,
                "data_coverage_pct": 100.0,
                "win_loss": {
                    "all_forecasts": agent.win_loss_stats(outcomes),
                    "allocated": agent.win_loss_stats(
                        outcomes, allocated_only=True
                    ),
                },
            },
            "portfolio": {
                "capital_before_gbp": round(capital_before, 4),
                "allocated_picks": len(allocated_outcomes),
                "allocated_notional_gbp": round(allocated_notional, 4),
                "cash_gbp": round(capital_before - allocated_notional, 4),
                "gross_pnl_gbp": round(gross, 4),
                "trading_costs_gbp": round(trading_costs, 4),
                "net_pnl_gbp": round(net, 4),
                "capital_after_gbp": round(capital_after, 4),
                "drawdown_pct": 0.0,
            },
            "allocation_analysis": {
                "mode": config["portfolio"]["allocation_mode"],
                "ai_discretionary_net_pnl_gbp": round(net, 4),
                "equal_weight_benchmark_net_pnl_gbp": round(
                    equal_weight_net, 4
                ),
                "sizing_alpha_vs_equal_weight_gbp": round(
                    net - equal_weight_net, 4
                ),
                "equal_weight_allocated_notional_gbp": round(
                    equal_weight_notional, 4
                ),
            },
            "benchmarks": {
                "spy_open_to_close_pct": 100 * spy_return,
                "spy_net_pnl_gbp": round(spy_net, 4),
                "equal_weight_net_pnl_gbp": round(equal_weight_net, 4),
            },
            "economics": {
                "openai_api_cost_gbp": api_cost_gbp,
                "net_pnl_after_openai_cost_gbp": round(net - api_cost_gbp, 4),
                "trading_profit_covered_api_cost": net >= api_cost_gbp,
            },
        }
    )

    agent_quotes = {
        symbol: {
            "o": float(quote["open"]),
            "c": float(quote["close"]),
            "t": int(datetime.fromisoformat(quote["observed_at"]).timestamp()),
        }
        for symbol, quote in quote_rows.items()
    }
    initial_state = {
        "schema_version": 2,
        "synthetic": True,
        "mode": "managed_paper_portfolio",
        "base_currency": config.get("base_currency", "GBP"),
        "cash_gbp": capital_before,
        "equity_gbp": capital_before,
        "realized_pnl_gbp": 0.0,
        "unrealized_pnl_gbp": 0.0,
        "open_positions": [],
        "applied_review_ids": [],
    }
    managed = agent.apply_managed_portfolio(
        market_date=market_date,
        prediction=prediction,
        outcomes=outcomes,
        quotes=agent_quotes,
        shadow_actions=(review.get("research") or {}).get(
            "shadow_position_actions", []
        ),
        config=config,
        state=initial_state,
        persist=False,
    )
    fixed_timestamp = str(review["review_timestamp"])
    events = []
    for event in managed["events"]:
        event = copy.deepcopy(event)
        event["synthetic"] = True
        event["timestamp"] = fixed_timestamp
        events.append(event)

    state_after = managed["state_after"]
    actions = {
        row["symbol"]: row["action"]
        for row in (review.get("research") or {}).get(
            "shadow_position_actions", []
        )
    }
    positions = []
    for position in state_after["open_positions"]:
        position = copy.deepcopy(position)
        position["latest_action"] = actions.get(position["symbol"], "HOLD")
        position["signed_return_since_entry"] = round(
            agent.position_signed_return(
                position["direction"],
                float(position["entry_price"]),
                float(position["last_price"]),
            ),
            8,
        )
        positions.append(position)
    portfolio_state = {
        "schema_version": 2,
        "synthetic": True,
        "mode": "managed_paper_portfolio",
        "base_currency": config.get("base_currency", "GBP"),
        "cash_gbp": state_after["cash_gbp"],
        "equity_gbp": state_after["equity_gbp"],
        "realized_pnl_gbp": state_after["realized_pnl_gbp"],
        "unrealized_pnl_gbp": state_after["unrealized_pnl_gbp"],
        "open_positions": positions,
        "applied_review_ids": [review["run_id"]],
        "last_market_date": market_date,
        "last_updated": fixed_timestamp,
        "notes": (
            "Independently invented carried-paper state; daily trading costs "
            "are evaluated separately."
        ),
    }

    empty_learning = {
        "synthetic": True,
        "completed_sessions": 0,
        "cumulative_net_pnl_gbp": 0.0,
        "by_symbol": {},
        "by_sector": {},
        "by_direction": {},
        "by_confidence": {},
    }
    with TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)
        (temp_root / "data").mkdir()
        (temp_root / "data/learning_state.json").write_text(
            json.dumps(empty_learning) + "\n"
        )
        with patch.object(agent, "ROOT", temp_root):
            agent.update_learning_state(market_date, outcomes, net)
        learning_state = json.loads(
            (temp_root / "data/learning_state.json").read_text()
        )

    performance_header = next(
        csv.reader((DATA / "performance.csv").read_text().splitlines())
    )
    performance_row = [
        market_date,
        len(outcomes),
        len(allocated_outcomes),
        capital_before,
        allocated_notional,
        capital_before - allocated_notional,
        sum(bool(row["hit"]) for row in outcomes),
        hit_rate,
        avg_confidence_pct,
        brier,
        log_loss,
        gross,
        trading_costs,
        net,
        capital_after,
        api_cost_gbp,
        net - api_cost_gbp,
        net >= api_cost_gbp,
        100 * spy_return,
        spy_net,
        net - spy_net,
        0.0,
        100.0,
    ]
    performance_buffer = io.StringIO(newline="")
    writer = csv.writer(performance_buffer, lineterminator="\n")
    writer.writerow(performance_header)
    writer.writerow(performance_row)

    return {
        "predictions.jsonl": prediction,
        "reviews.jsonl": review,
        "portfolio_events.jsonl": events,
        "portfolio_state.json": portfolio_state,
        "learning_state.json": learning_state,
        "performance.csv": performance_buffer.getvalue(),
    }


def write_fixtures(derived: dict[str, object]) -> None:
    (DATA / "predictions.jsonl").write_text(
        compact_jsonl(derived["predictions.jsonl"])
    )
    (DATA / "reviews.jsonl").write_text(compact_jsonl(derived["reviews.jsonl"]))
    (DATA / "portfolio_events.jsonl").write_text(
        "".join(compact_jsonl(row) for row in derived["portfolio_events.jsonl"])
    )
    for name in ("portfolio_state.json", "learning_state.json"):
        (DATA / name).write_text(
            json.dumps(derived[name], indent=2, sort_keys=True) + "\n"
        )
    (DATA / "performance.csv").write_text(str(derived["performance.csv"]))


def verify_fixtures(derived: dict[str, object]) -> None:
    actual = {
        "predictions.jsonl": load_single_jsonl("predictions.jsonl"),
        "reviews.jsonl": load_single_jsonl("reviews.jsonl"),
        "portfolio_events.jsonl": [
            json.loads(line)
            for line in (DATA / "portfolio_events.jsonl").read_text().splitlines()
            if line.strip()
        ],
        "portfolio_state.json": json.loads(
            (DATA / "portfolio_state.json").read_text()
        ),
        "learning_state.json": json.loads(
            (DATA / "learning_state.json").read_text()
        ),
        "performance.csv": (DATA / "performance.csv").read_text(),
    }
    drifted = [name for name in derived if actual[name] != derived[name]]
    if drifted:
        raise SystemExit(
            "FAIL: derived synthetic fixtures drifted from code-owned calculations: "
            + ", ".join(drifted)
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--write",
        action="store_true",
        help="regenerate only the independently invented derived fixture files",
    )
    args = parser.parse_args()
    derived = derive_fixtures()
    if args.write:
        write_fixtures(derived)
        derived = derive_fixtures()
    verify_fixtures(derived)
    print("PASS: synthetic fixture ledgers reconcile through real code paths")


if __name__ == "__main__":
    main()
