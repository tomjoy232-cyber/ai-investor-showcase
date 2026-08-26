# AI Investor Showcase

A sanitised, paper-only market-research pipeline built to demonstrate production-minded AI engineering: deterministic screening, evidence-aware model prompts, code-owned risk controls, append-only evaluation, and a local audit dashboard.

> **Portfolio showcase, not investment performance.** Every bundled market value, forecast, outcome and P/L figure is independently invented synthetic fixture data. Nothing in `data/` came from Alpha Vantage, Finnhub, Alpaca, OpenAI output, news articles, or the private operational repository.

## What this demonstrates

- A deterministic candidate prescreen narrows the research board before an LLM call.
- The model produces balanced bull/bear cases, timestamps evidence and may leave cash unallocated.
- Python—not model prose—enforces paper-only sizing, data-quality gates, concentration caps and daily provider budgets.
- Predictions, reviews, request reservations and portfolio events use append-only ledgers with idempotency checks.
- Post-session scoring measures calibration, costs, drawdown and benchmark-relative results.
- A dependency-light dashboard exposes outcomes, decision quality, source use and audit state.
- Security tests cover SSRF-resistant feed fetching, credential-safe logs, dashboard access boundaries and pinned CI actions.

```mermaid
flowchart LR
    A["Market and public-source adapters"] --> B["Deterministic quality checks"]
    B --> C["Candidate prescreen"]
    C --> D["Evidence-aware model analysis"]
    D --> E["Code-owned allocation guardrails"]
    E --> F["Append-only paper ledgers"]
    F --> G["Evaluation and dashboard"]
    G --> C
```

The repository contains provider adapters, but showcase mode blocks every provider-, model-, email- and operational-ledger command plus live dashboard refresh. The only active GitHub Actions workflow runs CI. A deliberately **non-runnable** authority-separation sketch sits under `examples/private-operations/`; it is documentation, not a workflow to copy or enable. The separate fixture-maintenance tool can rewrite only the invented public fixtures and requires an explicit `--write` flag.

## Run the showcase

Requirements: Python 3.12+, Node.js, GNU Make. No API keys are required.

```bash
make ci
make serve
```

Then open `http://127.0.0.1:8765`.

The dashboard binds to loopback by default. A non-loopback bind fails closed unless both an access token and an explicit trusted-HTTPS-proxy assertion are supplied. See [Security](SECURITY.md) before changing that boundary.

## Repository map

- `scripts/cloud_agent.py` — collection, prescreening, model orchestration, guardrails and review logic.
- `scripts/public_http.py` — bounded, redirect-aware public HTTPS fetching with DNS/IP validation.
- `scripts/generate_synthetic_fixtures.py` — read-only drift check by default; explicit regeneration derives scoring, learning and portfolio ledgers through the real code paths.
- `scripts/dashboard_server.py` — local JSON API and dashboard server.
- `dashboard/` — repository-local HTML, CSS and JavaScript; no remote runtime scripts.
- `data/` — deliberately synthetic fixtures used by the offline demo and CI.
- `tests/` — behavioural, quota, provenance and security-boundary tests.
- `skills/` — the structured market-analyst instruction contract.
- `examples/private-operations/` — non-runnable sketch of private job and permission separation.

## Design boundaries

- Paper simulation only; there is no broker or order-placement integration.
- Model output is treated as untrusted input and revalidated before persistence.
- Public showcase mode fails closed before provider, model, email or operational-ledger commands, even if credentials are present.
- The Alpha Vantage adapter reserves at most 15 daily-history attempts per date in a locked local journal, leaving 10 requests against the configured 25-request allowance.
- Current quote fields are recorded as provider observations, not official exchange auction prints.
- Suspected split discontinuities are quarantined instead of silently treated as returns.
- No claim of profitability, predictive edge or live-money readiness is made from the synthetic demo.

For the reasoning behind these choices, see [Architecture](ARCHITECTURE.md). For the public/private data boundary, see [Data provenance](DATA_PROVENANCE.md). Non-runnable architecture considerations for a separate private implementation are documented in [Private operations](docs/PRIVATE_OPERATIONS.md).

## Verification

`make ci` runs the unit suite, JavaScript syntax validation, Python compilation and an offline runtime/schema preflight. CI has read-only repository permissions and pins third-party actions to commit SHAs.

This project is educational software and is not personalised financial advice.
