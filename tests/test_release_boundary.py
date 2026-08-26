import json
import re
import unittest
from pathlib import Path

from scripts.cloud_agent import load_config, validate_forecasts
from scripts.generate_synthetic_fixtures import derive_fixtures, verify_fixtures


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


class PublicReleaseBoundaryTests(unittest.TestCase):
    def test_derived_fixtures_reconcile_through_real_code_paths(self):
        verify_fixtures(derive_fixtures())

    def test_forbidden_operational_paths_are_absent(self):
        forbidden = (
            "AGENTS.md",
            "CORRECTIONS.md",
            "GITHUB_DEPLOYMENT.md",
            "LEARNINGS.md",
            "PUBLIC_RELEASE.md",
            "READINESS.md",
            "reports",
        )
        self.assertEqual(
            [name for name in forbidden if (ROOT / name).exists()],
            [],
        )
        self.assertEqual(list(ROOT.glob("LICEN[CS]E*")), [])

    def test_only_offline_ci_is_an_active_workflow(self):
        workflows = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertEqual([path.name for path in workflows], ["ci.yml"])
        ci = workflows[0].read_text()
        self.assertNotRegex(ci, r"(?m)^\s*schedule\s*:")
        self.assertNotRegex(ci, r"\$\{\{\s*secrets\.")
        self.assertIn("permissions:\n  contents: read", ci)

    def test_fixture_manifest_exactly_matches_runtime_data(self):
        manifest = json.loads((DATA / "FIXTURE_MANIFEST.json").read_text())
        self.assertEqual(
            manifest["fixture_kind"], "independently_invented_synthetic"
        )
        for key in (
            "contains_provider_data",
            "contains_model_outputs",
            "contains_operational_history",
        ):
            self.assertIs(manifest[key], False)
        actual = sorted(
            path.relative_to(DATA).as_posix()
            for path in DATA.rglob("*")
            if path.is_file()
            and path.relative_to(DATA).as_posix()
            not in {"README.md", "FIXTURE_MANIFEST.json"}
        )
        self.assertEqual(manifest["files"], actual)
        self.assertTrue(all("/" not in name for name in actual))

    def test_prediction_fixture_passes_real_code_guardrails(self):
        prediction = json.loads((DATA / "predictions.jsonl").read_text())
        validated = validate_forecasts(
            {"forecasts": prediction["forecasts"]},
            load_config(),
            completed=0,
            capital_before_gbp=100.0,
        )
        self.assertEqual(len(validated), 5)
        self.assertEqual(
            {row["symbol"] for row in validated},
            {"AAPL", "MSFT", "JPM", "XOM", "LLY"},
        )

    def test_fixture_records_are_explicitly_synthetic(self):
        for name in (
            "daily_market.jsonl",
            "historical_daily.jsonl",
            "portfolio_events.jsonl",
            "skipped_sessions.jsonl",
        ):
            for line in (DATA / name).read_text().splitlines():
                if line.strip():
                    self.assertIs(json.loads(line)["synthetic"], True)
        for name in ("predictions.jsonl", "reviews.jsonl"):
            for line in (DATA / name).read_text().splitlines():
                if line.strip():
                    self.assertEqual(
                        json.loads(line)["provenance"]["kind"],
                        "synthetic_fixture",
                    )
        for name in ("learning_state.json", "portfolio_state.json"):
            self.assertIs(json.loads((DATA / name).read_text())["synthetic"], True)

    def test_fixtures_contain_no_links_or_provider_labels(self):
        runtime_text = "\n".join(
            (DATA / name).read_text()
            for name in json.loads((DATA / "FIXTURE_MANIFEST.json").read_text())["files"]
        )
        self.assertNotRegex(runtime_text, r"https?://")
        self.assertNotRegex(runtime_text, r"Alpha Vantage|Finnhub|Alpaca")
        self.assertNotRegex(runtime_text, r"@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

    def test_no_workstation_paths_or_credential_assignments(self):
        text_files = [
            path
            for path in ROOT.rglob("*")
            if path.is_file()
            and ".git" not in path.parts
            and "__pycache__" not in path.parts
        ]
        combined = "\n".join(
            path.read_text(errors="ignore") for path in text_files
        )
        self.assertNotIn("/" + "Users/", combined)
        forbidden_workstation_owner = "kimber" + "ley" + "bain" + "bridge"
        self.assertNotIn(forbidden_workstation_owner, combined.lower())
        secret_assignment = re.compile(
            r"(?im)^(?:OPENAI_API_KEY|FINNHUB_API_KEY|ALPHAVANTAGE_API_KEY|SMTP_APP_PASSWORD)[ \t]*=[ \t]*[^ \t\r\n#]+"
        )
        self.assertIsNone(secret_assignment.search(combined))


if __name__ == "__main__":
    unittest.main()
