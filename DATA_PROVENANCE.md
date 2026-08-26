# Data provenance

## Public release statement

All committed files under `data/` are independently invented synthetic fixtures created solely to exercise parsing, evaluation and dashboard code. They were not copied, sampled, perturbed, averaged, rescaled, anonymised or otherwise derived from:

- Alpha Vantage, Finnhub, Alpaca or another market-data provider;
- OpenAI model output or usage records;
- news articles, RSS content or publisher excerpts;
- a live account, person, employer or customer; or
- the private operational AI Investor repository.

The symbols in configuration and tests are public identifiers used as software examples. Any values attached to them in `data/` are fictional.

## How fixtures are identified

- `data/FIXTURE_MANIFEST.json` declares the complete fixture allowlist.
- Market records use `Synthetic fixture` as the provider/source label.
- Prediction and review records carry `provenance.kind = synthetic_fixture`.
- CI preflight rejects a missing manifest, undeclared fixture file, provider-request journal or non-synthetic market-data label while showcase mode is enabled.
- The dashboard displays a permanent synthetic-data banner.

## What is intentionally absent

- No operational prediction or review ledger.
- No generated reports or private learning log.
- No provider request/response cache.
- No email address, access token, API key or account identifier.
- No inherited Git commit history from the operational repository.

## Interpretation

Fixture returns, hit rates, costs and P/L are arbitrary test values. They must not be cited as historical performance, validation, backtest evidence or proof of investable edge.

Anyone adapting this code for a private deployment is responsible for reviewing provider licences, redistribution restrictions and retention requirements before storing or publishing real observations.
