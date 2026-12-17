import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CLI = Path(__file__).with_name("alerts.py")
HEADER = "date,host,used_gb,total_gb,inode_pct\n"


def rule(kind, rule_id="1", host="db", **parameters):
    return {"id": rule_id, "host": host, "type": kind, **parameters}


def snapshots(*days):
    return [f"2026-09-{day:02},db,{used},{total},{inode}" for day, used, total, inode in days]


class AlertsCliTests(unittest.TestCase):
    def run_cli(self, rows, rules, *flags, expected_code=0, header=HEADER):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "snapshots.csv"
            config = Path(directory) / "rules.json"
            source.write_text(header + "\n".join(rows), encoding="utf-8-sig")
            config.write_text(json.dumps(rules), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(CLI), str(source), str(config), *flags],
                capture_output=True, text=True, timeout=10,
            )
        self.assertEqual(result.returncode, expected_code, result.stderr)
        return result.stdout.splitlines(), result.stderr

    def test_utilization_equality_and_strict_hysteresis(self):
        rows = snapshots((1, 85, 100, 5), (2, 82, 100, 5), (3, 85, 100, 5),
                         (4, 81.99, 100, 5), (5, 85, 100, 5))
        output, trace = self.run_cli(
            rows, [rule("utilization_pct", threshold_pct=85, hysteresis_pct=3)], "--trace",
        )
        self.assertEqual(output, ["2026-09-01\t1\tdb\tutilization_pct >= 85%",
                                  "2026-09-05\t1\tdb\tutilization_pct >= 85%"])
        self.assertIn("2026-09-02 db [TRACE SUPPRESSED]", trace)
        self.assertIn("2026-09-04 db [TRACE RESET]", trace)
        self.assertIn("active True -> False", trace)

    def test_utilization_stays_latched_across_a_gap(self):
        rows = snapshots((1, 85, 100, 5), (3, 90, 100, 5))
        output, warnings = self.run_cli(
            rows, [rule("utilization_pct", threshold_pct=85, hysteresis_pct=3)],
        )
        self.assertEqual(len(output), 1)
        self.assertEqual(warnings, "")

    def test_growth_streak_starts_once_and_a_gap_breaks_it(self):
        rows = snapshots((1, 0, 500, 5), (2, 40, 500, 5), (3, 80, 500, 5),
                         (4, 120, 500, 5), (5, 150, 500, 5), (6, 190, 500, 5),
                         (8, 300, 500, 5), (9, 340, 500, 5), (10, 380, 500, 5))
        output, trace = self.run_cli(
            rows[::-1], [rule("daily_growth_gb", min_delta_gb=40, streak_days=2)], "--trace",
        )
        self.assertEqual(output, ["2026-09-03\t1\tdb\tdaily_growth_gb >= 40GB (2d)",
                                  "2026-09-10\t1\tdb\tdaily_growth_gb >= 40GB (2d)"])
        self.assertIn("2026-09-04 db [TRACE SUPPRESSED]", trace)
        self.assertIn("2026-09-08 db [TRACE NOT_EVALUATED]", trace)

    def test_forecast_at_exact_limit_includes_a_negative_transition(self):
        rows = snapshots((1, 90, 110, 5), (2, 94, 110, 5), (3, 93, 110, 5),
                         (4, 100, 110, 5), (5, 103, 110, 5))
        output, trace = self.run_cli(
            rows, [rule("days_to_full", lookback_days=3, max_days_left=3)], "--trace",
        )
        self.assertEqual(output, ["2026-09-04\t1\tdb\tdays_to_full <= 3d (3d)"])
        self.assertIn("ETA 3.00 days", trace)
        self.assertIn("2026-09-03 db [TRACE NOT_EVALUATED]", trace)
        self.assertIn("2026-09-05 db [TRACE SUPPRESSED]", trace)

    def test_forecast_rearms_after_nonpositive_growth(self):
        rows = snapshots((1, 90, 100, 5), (2, 95, 100, 5), (3, 95, 100, 5),
                         (4, 94, 100, 5), (6, 97, 100, 5), (7, 99, 100, 5))
        output, trace = self.run_cli(
            rows, [rule("days_to_full", lookback_days=1, max_days_left=2)], "--trace",
        )
        self.assertEqual([line.split()[0] for line in output], ["2026-09-02", "2026-09-07"])
        self.assertIn("2026-09-03 db [TRACE RESET]", trace)
        self.assertIn("2026-09-04 db [TRACE NOT_TRIGGERED]", trace)
        self.assertIn("2026-09-06 db [TRACE NOT_EVALUATED]", trace)

    def test_inode_initial_equality_crossing_and_missing_prior_day(self):
        rows = snapshots((1, 50, 100, 75), (2, 50, 100, 76), (3, 50, 100, 74),
                         (5, 50, 100, 76), (6, 50, 100, 76),
                         (7, 50, 100, 74), (8, 50, 100, 75))
        output, trace = self.run_cli(
            rows, [rule("inode_divergence", min_gap_pct=25)], "--trace",
        )
        self.assertEqual(output, ["2026-09-01\t1\tdb\tinode_divergence >= 25%",
                                  "2026-09-08\t1\tdb\tinode_divergence >= 25%"])
        self.assertIn("2026-09-05 db [TRACE NOT_EVALUATED]", trace)

    def test_sorts_by_date_then_text_rule_id_and_isolates_hosts(self):
        rows = ["2026-09-02,db,99,100,99", "2026-09-01,app,99,100,99",
                "2026-09-01,db,10,100,10"]
        rules = [rule("utilization_pct", rule_id="2", threshold_pct=90, hysteresis_pct=0),
                 rule("utilization_pct", rule_id="10", threshold_pct=90, hysteresis_pct=0),
                 rule("utilization_pct", rule_id="a", host="app", threshold_pct=90, hysteresis_pct=0)]
        output, error = self.run_cli(rows, rules)
        self.assertEqual(output, ["2026-09-01\ta\tapp\tutilization_pct >= 90%",
                                  "2026-09-02\t10\tdb\tutilization_pct >= 90%",
                                  "2026-09-02\t2\tdb\tutilization_pct >= 90%"])
        self.assertEqual(error, "")

    def test_invalid_and_duplicate_rows_warn_and_cannot_complete_a_streak(self):
        rows = snapshots((1, 1, 100, 5), (2, 95, 100, 5), (2, 96, 100, 5),
                         (3, 3, 0, 5), (4, 55, 100, 5), (5, 99, 100, 5))
        rows.extend(["2026-09-06,db,NaN,100,5", "2026-02-30,db,95,100,5",
                     "2026-09-07,db,95,100,5,extra"])
        output, warnings = self.run_cli(
            rows, [rule("daily_growth_gb", min_delta_gb=40, streak_days=2),
                   rule("utilization_pct", rule_id="2", threshold_pct=90, hysteresis_pct=0)],
            "--trace", "--intelligent", expected_code=2,
        )
        self.assertEqual(output, ["2026-09-05\t2\tdb\tutilization_pct >= 90%"])
        for detail in ("duplicate CSV rows", "total_gb must be positive", "must be finite",
                       "wrong number of CSV columns", "TRACE NOT_EVALUATED",
                       "missing valid snapshots: 2026-09-02 to 2026-09-03"):
            self.assertIn(detail, warnings)
        self.assertEqual(warnings.count("DATA ERROR:"), 5)

    def test_fatal_input_errors_do_not_print_alerts(self):
        rows = snapshots((1, 99, 100, 5))
        bad_rule = rule("daily_growth_gb", min_delta_gb=40, streak_days=0)
        output, error = self.run_cli(rows, [bad_rule], expected_code=2)
        self.assertEqual(output, [])
        self.assertIn("streak_days must be a positive integer", error)
        output, error = self.run_cli(rows, [], expected_code=2, header="host,date\n")
        self.assertEqual(output, [])
        self.assertIn("CSV header", error)

    def test_intelligent_escalates_at_90_and_warns_when_data_stops(self):
        rows = snapshots((1, 50, 100, 5), (2, 75, 100, 5), (3, 85, 100, 5),
                         (4, 90, 100, 5), (5, 93, 100, 5), (6, 95, 100, 5),
                         (7, 98, 100, 5))
        rules = [rule("utilization_pct", threshold_pct=85, hysteresis_pct=3),
                 rule("utilization_pct", rule_id="2", host="app", threshold_pct=85, hysteresis_pct=3)]
        output, warnings = self.run_cli(rows, rules, "--intelligent", "--as-of", "2026-09-09")
        self.assertEqual(output, ["2026-09-03\t1\tdb\tutilization_pct >= 85%"])
        for date_code, text in [(2, "[EARLY_WARNING] capacity at 75.00%"),
                                (3, "[EARLY_WARNING] capacity at 85.00%"),
                                (4, "[HIGH] capacity at 90.00%"),
                                (6, "[CRITICAL] capacity at 95.00%"),
                                (7, "[EMERGENCY] capacity at 98.00%"),
                                (8, "[MONITORING_GAP] missing valid snapshots: "
                                    "2026-09-08 to 2026-09-09")]:
            self.assertIn(f"2026-09-{date_code:02} db {text}", warnings)
        self.assertIn("app [MONITORING_GAP] no valid snapshots", warnings)
        self.assertNotIn("2026-09-05 db", warnings)

    def test_intelligent_warns_about_header_only_feed_without_hosts(self):
        output, warnings = self.run_cli([], [], "--intelligent")
        self.assertEqual(output, [])
        self.assertIn("[MONITORING_GAP] no valid snapshots in feed", warnings)


if __name__ == "__main__":
    unittest.main()
