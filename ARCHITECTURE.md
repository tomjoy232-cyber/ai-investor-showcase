# Architecture

## Objective

The system is a paper-market research and evaluation loop. It is designed to make AI-assisted decisions inspectable: deterministic code collects and checks inputs, a model contributes structured analysis, code applies the final safety rules, and later observations are scored without rewriting the original prediction.

## Control flow

1. **Collect** — provider adapters retrieve daily history, current quote observations, market-calendar state and selected public-source context.
2. **Validate** — timestamps, history length, quote freshness and suspected corporate-action discontinuities are checked before a symbol is eligible.
3. **Prescreen** — deterministic momentum, relative-strength, gap, volatility and empirical-learning features rank a bounded board.
4. **Analyse** — the market-analyst contract asks for both sides of the thesis, explicit invalidation, evidence timestamps and calibrated confidence.
5. **Enforce** — model JSON is parsed as untrusted input. Code applies confidence gates, paper-only allocation limits, sector caps and cash rules, then replaces allocation commentary with canonical code-owned rationale.
6. **Persist** — pre-session predictions and post-session reviews are appended to one-line JSONL records. Idempotency keys prevent repeated portfolio events.
7. **Evaluate** — directional accuracy, Brier score, log loss, costs, drawdown and benchmark-relative P/L are derived from the ledgers.
8. **Inspect** — the local dashboard exposes the result, decision quality, evidence use and readiness gates.

## Trust boundaries

| Input or boundary | Assumption | Enforcement |
|---|---|---|
| Provider APIs | Remote payloads can be missing, stale or malformed | Timeouts, schema checks, explicit provider labels and abstention on failed quality |
| Public feeds | URLs and responses are attacker-controlled | HTTPS-only normalisation, credential rejection, public-IP DNS checks on every redirect and a 1 MB response limit |
| Model output | JSON and prose are untrusted | Strict parsing, field validation, code-owned sizing and canonical allocation rationale |
| GitHub Actions | A secret-reading job must not also persist with write authority | Read-only analysis job, secretless write job, SHA-pinned actions and constrained concurrency |
| Dashboard client | Query strings and external links may leak or execute content | One-time token redirect, redacted request logs, credential-free HTTPS links and a restrictive CSP |
| Remote dashboard access | Plain direct exposure is unsafe | Loopback default; remote binding requires a token and a separately managed trusted HTTPS proxy |

## Provider-budget invariant

Before each Alpha Vantage daily-history request, the process takes an exclusive file lock and appends a date-scoped `reserved_attempt` record. A reservation is consumed even if the request fails. The configured boundary is 15 attempts per date; retries for this endpoint are disabled. This makes repeated process starts fail closed once the budget has been reserved.

A hard runner termination before the journal is uploaded remains an external-state limitation. The non-runnable authority-separation sketch illustrates an `always()` journal artifact step; a real private implementation must add an operational preflight/bootstrap contract and manual provider-console reconciliation after forced cancellation.

## Public showcase boundary

The public repository includes the implementation and an independently invented fixture set. It excludes operational ledgers, reports, learning notes, provider responses and prior Git history. Showcase mode blocks side effects, and the private workflow sketch is outside `.github/workflows/`, so only offline CI is active.

The fixture metrics exist to exercise UI and evaluation paths. They are not a backtest, historical sample, strategy result or claim of predictive edge.

## Deliberate limits

- No brokerage client or order endpoint is implemented.
- No production secrets are stored or loaded from repository files.
- The built-in server does not terminate TLS.
- Source-intelligence configuration is a research allowlist, not an endorsement or copy-trading signal.
- A valid CI run establishes software behaviour against fixtures, not financial efficacy.
