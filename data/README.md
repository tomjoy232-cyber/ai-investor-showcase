# Synthetic runtime fixtures

Every value in this directory is independently invented for software demonstration and test coverage. The files contain no provider-derived observations, model output, news content or operational history.

The records use familiar public ticker identifiers so the actual strategy guardrails can validate them end to end. Every attached value remains independently invented; the 2040 dates further distinguish this fixture scenario from an operational record.

Derived forecasts, scores, learning aggregates, portfolio state, lifecycle events and performance rows are reconciled by `scripts/generate_synthetic_fixtures.py`. Its default mode is read-only; maintainers must pass `--write` explicitly to regenerate these synthetic files.

See `FIXTURE_MANIFEST.json` for the machine-checked runtime allowlist and the repository-level `DATA_PROVENANCE.md` for the release statement.
