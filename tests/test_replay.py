"""Regression tests for the 2026-11-10 pre-listing offline replay."""
import csv
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_replay_2026_11_10 import (  # noqa: E402
    FORBIDDEN_OUTCOME_MARKERS,
    MAIN_FORECAST_SHA256,
    MODEL_WEIGHT,
    N_PATHS,
    SEED,
)
from model_core import blend_logodds  # noqa: E402


REPLAY = ROOT / "data" / "replay" / "2026-11-10"
RAW = ROOT / "data" / "raw" / "backfill" / "2026-11-10"
MAIN = ROOT / "data" / "processed" / "forecast.json"


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fc = json.loads((REPLAY / "forecast.json").read_text(encoding="utf-8"))
        cls.rv = json.loads((REPLAY / "replay_variants.json").read_text(encoding="utf-8"))
        cls.checks = json.loads((REPLAY / "checks.json").read_text(encoding="utf-8"))
        cls.sources_payload = json.loads((REPLAY / "sources.json").read_text(encoding="utf-8"))
        cls.main = json.loads(MAIN.read_text(encoding="utf-8"))
        cls.snapshot = read_csv(RAW / "snapshot.csv")
        cls.manifest = json.loads((RAW / "manifest.json").read_text(encoding="utf-8"))
        cls.term = read_csv(REPLAY / "market_term_structure.csv")
        cls.contribution = read_csv(REPLAY / "contribution.csv")
        cls.by_id = {v["id"]: v for v in cls.rv["variants"]}

    def test_scope_and_provenance(self):
        fc = self.fc
        self.assertEqual(fc["as_of"], "2026-11-10")
        self.assertEqual(fc["information_cutoff_utc_exclusive"], "2026-11-11T05:00:00+00:00")
        self.assertEqual(fc["status"], "retrospective_offline_replay_not_live_forecast")
        self.assertEqual(fc["provenance"]["seed"], SEED)
        self.assertEqual(fc["provenance"]["paths"], N_PATHS)
        self.assertTrue(fc["provenance"]["main_forecast_untouched"])
        self.assertFalse(fc["provenance"]["outcome_record_read"])
        self.assertEqual(self.rv["as_of"], "2026-11-10")
        self.assertEqual(self.rv["n_paths"], 400_000)
        self.assertEqual(self.rv["model_weight"], MODEL_WEIGHT)
        self.assertEqual(self.manifest["as_of"], "2026-11-10")
        self.assertEqual(self.manifest["cutoff_utc_exclusive"], fc["information_cutoff_utc_exclusive"])

    def test_replay_sources_are_pre_listing_only(self):
        cutoff = dt.datetime.fromisoformat(self.fc["information_cutoff_utc_exclusive"])
        as_of = dt.date(2026, 11, 10)
        sources = self.sources_payload["sources"]
        self.assertEqual(len(sources), 10)
        self.assertEqual(len(sources), self.fc["sources_count"])
        self.assertEqual({s["first_included_in"] for s in sources}, {"V1", "V2", "V3"})
        for source in sources:
            self.assertLessEqual(dt.date.fromisoformat(source["published_date"]), as_of)
            self.assertIsNone(source["published_utc"])
            self.assertTrue(source["used_for_forecast"])
            if source.get("published_utc"):
                stamp = dt.datetime.fromisoformat(source["published_utc"].replace("Z", "+00:00"))
                self.assertLess(stamp, cutoff)
            text = f"{source.get('title', '')} {source.get('facts', '')}".lower()
            for marker in FORBIDDEN_OUTCOME_MARKERS:
                self.assertNotIn(marker, text)

    def test_snapshot_quotes_before_cutoff_and_pava(self):
        cutoff = dt.datetime.fromisoformat(self.fc["information_cutoff_utc_exclusive"])
        self.assertEqual(len(self.snapshot), 4)
        for row in self.snapshot:
            quote = dt.datetime.fromisoformat(row["quote_utc"].replace("Z", "+00:00"))
            self.assertLess(quote, cutoff)
            self.assertEqual(row["quote_source"], "data_api_v2_hourly_history")
        by_label = {row["deadline"]: row for row in self.term}
        self.assertAlmostEqual(float(by_label["December 15, 2026"]["raw_yes_price"]), 0.976)
        self.assertAlmostEqual(float(by_label["December 15, 2026"]["yes_price"]), 0.97575)
        self.assertAlmostEqual(float(by_label["December 31, 2026"]["raw_yes_price"]), 0.9755)
        self.assertAlmostEqual(float(by_label["December 31, 2026"]["yes_price"]), 0.97575)
        self.assertAlmostEqual(
            float(by_label["December 15, 2026"]["monotonic_adjustment_pp"]), -0.025
        )
        adjusted = [float(by_label[label]["yes_price"]) for label in (
            "November 15, 2026", "November 30, 2026",
            "December 15, 2026", "December 31, 2026",
        )]
        self.assertTrue(all(0 <= p <= 1 for p in adjusted))
        self.assertTrue(all(a <= b for a, b in zip(adjusted, adjusted[1:])))
        self.assertAlmostEqual(self.fc["market"]["raw_yes_price"], 0.976)
        self.assertAlmostEqual(self.fc["market"]["yes_price_pava"], 0.97575)
        self.assertEqual(
            self.fc["market"]["implied_linear_quantiles"],
            {"p25": "2026-11-19", "p50": "2026-11-23", "p75": "2026-11-27"},
        )

    def test_variants_params_and_probability_mass(self):
        self.assertEqual([v["id"] for v in self.rv["variants"]], ["V0", "V1", "V2", "V3", "V4"])
        for variant in self.rv["variants"]:
            mass = variant["metrics"]["probability_mass_partition"]
            self.assertAlmostEqual(sum(mass), 1.0, places=12)
            self.assertTrue(all(0 <= p <= 1 for p in mass))
        v4p = self.by_id["V4"]["params"]
        self.assertEqual(v4p["investor_day"], "2026-11-10")
        self.assertEqual(v4p["gap"], [0.0, 0.0, 1.0])
        self.assertEqual(v4p["roadshow"], [7.0, 8.0, 10.0])
        self.assertEqual(v4p["listing_lag"], [1.0, 1.0, 2.0])
        self.assertEqual(v4p["slip"], [3.0, 7.0, 14.0])
        self.assertAlmostEqual(v4p["slip_share"], 0.10)
        self.assertAlmostEqual(v4p["stall_prob"], 0.05)
        self.assertEqual(self.by_id["V0"]["params"]["stall_prob"], 0.12)

    def test_key_replay_metrics(self):
        expected_target = {
            "V0": 0.81997, "V1": 0.84747, "V2": 0.909985,
            "V3": 0.909985, "V4": 0.9503575,
        }
        for vid, value in expected_target.items():
            self.assertAlmostEqual(
                self.by_id[vid]["metrics"]["p_by_target_2026_12_15"], value, places=6
            )
        m4 = self.by_id["V4"]["metrics"]
        self.assertAlmostEqual(m4["p_by_2026_11_19"], 0.327345, places=6)
        self.assertAlmostEqual(m4["p_on_2026_11_19"], 0.28752, places=6)
        self.assertAlmostEqual(m4["p_on_2026_11_19_or_11_20"], 0.62592, places=6)
        self.assertEqual(
            m4["conditional_quantiles"],
            {"p25": "2026-11-19", "p50": "2026-11-20", "p75": "2026-11-23"},
        )

    def test_contribution_table_matches_variants(self):
        self.assertEqual([r["step"] for r in self.contribution], ["V0→V1", "V1→V2", "V2→V3", "V3→V4"])
        expected_delta_target = [2.75, 6.2515, 0.0, 4.03725]
        expected_delta_actual = [0.0015, 0.07875, 31.15875, 1.3885]
        for row, d_target, d_actual in zip(
            self.contribution, expected_delta_target, expected_delta_actual
        ):
            prev_id, curr_id = row["step"].split("→")
            prev, curr = self.by_id[prev_id]["metrics"], self.by_id[curr_id]["metrics"]
            self.assertAlmostEqual(
                float(row["delta_p_by_2026_12_15_pp"]),
                (curr["p_by_target_2026_12_15"] - prev["p_by_target_2026_12_15"]) * 100,
                places=8,
            )
            self.assertAlmostEqual(
                float(row["delta_p_by_2026_11_19_pp"]),
                (curr["p_by_2026_11_19"] - prev["p_by_2026_11_19"]) * 100,
                places=8,
            )
            self.assertAlmostEqual(float(row["delta_p_by_2026_12_15_pp"]), d_target, places=6)
            self.assertAlmostEqual(float(row["delta_p_by_2026_11_19_pp"]), d_actual, places=6)

    def test_v0_reproduces_main_and_main_hash_is_unchanged(self):
        digest = hashlib.sha256(MAIN.read_bytes()).hexdigest()
        self.assertEqual(digest, MAIN_FORECAST_SHA256)
        self.assertEqual(self.fc["provenance"]["main_forecast_sha256"], MAIN_FORECAST_SHA256)
        self.assertAlmostEqual(
            self.by_id["V0"]["metrics"]["p_by_target_2026_12_15"],
            self.main["evidence_model"]["p_by_target"],
            places=12,
        )

    def test_replay_final_pool_and_audit_checks(self):
        v4_p = self.by_id["V4"]["metrics"]["p_by_target_2026_12_15"]
        market_p = self.fc["market"]["yes_price_pava"]
        expected = blend_logodds(v4_p, market_p, MODEL_WEIGHT)
        self.assertAlmostEqual(self.fc["final"]["p_final"], expected, places=12)
        self.assertAlmostEqual(expected, 0.9687749047013577, places=9)
        self.assertEqual(self.fc["final"]["call"], "Yes")
        self.assertAlmostEqual(self.fc["final"]["edge_vs_market_pp"], -0.6975095298642264, places=6)
        self.assertTrue(self.checks["all_checks_passed"])
        self.assertTrue(len(self.checks["checks"]) == 6)
        for check in self.checks["checks"]:
            self.assertTrue(check["passed"], check["id"])

    def test_replay_figures_exist(self):
        for name in ("fig7_prediction_vs_actual.png", "fig8_evidence_contribution.png"):
            path = ROOT / "figures" / name
            self.assertTrue(path.exists(), name)
            self.assertGreater(path.stat().st_size, 10_000, name)


if __name__ == "__main__":
    unittest.main()
