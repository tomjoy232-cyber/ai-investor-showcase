# Private operations architecture notes

This public repository is an offline, synthetic showcase. It is **not** a drop-in provider-backed deployment. `showcase.synthetic_data_only=true` deliberately blocks provider, model, email, live-chart and operational-ledger paths.

The YAML file under `examples/private-operations/` is a non-runnable authority-separation sketch. Do not copy it into `.github/workflows/` as-is: the public preflight accepts synthetic fixtures only, and the operational ledgers, reports, learning file and bootstrap contract are intentionally absent.

## Work required for a separate private implementation

A private operator would need to design, test and review all of the following before setting `showcase.synthetic_data_only` to `false`:

1. An operational configuration and preflight profile separate from the public fixture validator.
2. A bootstrap process for empty append-only ledgers, `LEARNINGS.md`, report directories and rollback-safe migrations.
3. Provider licence, redistribution, retention and current-quota review.
4. Repository secrets, branch protection, workflow permissions and concurrency controls.
5. A secret-bearing analysis job with read-only repository access.
6. A separate secretless persistence job with narrowly scoped write access and artifact validation.
7. Failure recovery for a runner terminated before its provider-request journal is uploaded.
8. Private-network dashboard deployment behind an authenticated HTTPS proxy if remote access is required.

Only after those controls exist should a private implementation enable live modes. None of that work should add operational data, provider responses or secrets to this public repository.

## Environment interface shown by the code

- `ALPHAVANTAGE_API_KEY`
- `FINNHUB_API_KEY`
- `OPENAI_API_KEY`
- `SMTP_USERNAME` and `SMTP_APP_PASSWORD` for optional email delivery
- `REPORT_TO_EMAIL` for optional email delivery

These are interface names, not configured values. The public demo ignores them for side-effecting operations.

## Quota-control design

The implementation reserves each Alpha Vantage daily-history attempt in a locked, date-scoped journal before a request and disables endpoint retries. The illustrative configuration caps reservations at 15 per date. A forced hosted-runner termination before journal persistence still makes external usage unknown; a private operator must reconcile the provider console before retrying.

## Dashboard boundary

Local showcase access binds to loopback. A private remote design must keep the Python backend on a private network behind a trusted HTTPS proxy with authentication and rate limiting. `DASHBOARD_TRUST_HTTPS_PROXY=1` is only an assertion; it does not add TLS.
