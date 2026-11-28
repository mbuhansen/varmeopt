"""VP-backtesten sammenholder gemte prognoser med målte halvtimer."""

import unittest

from varmeopt.vpbacktest import VPForecastBacktest
from varmeopt.web import _vp_backtest_body


class VPForecastBacktestTest(unittest.TestCase):
    def test_actual_forecast_difference_is_reported(self):
        t = 1_800_000_000
        rows = []
        for day in range(8):
            for slot in range(48):
                at = t + day * 86400 + slot * 1800
                rows.append({
                    "t": at,
                    "dækning": 1.0,
                    "så": {
                        "vp_prognose": [
                            [0, 1.0, "varmepumpe"],
                            [30, 1.5, "varmepumpe"],
                        ]
                    },
                    "skete": {
                        "vp_el_kwh": 1.2,
                        "kilde_min": {"varmepumpe": 30.0},
                    },
                })

        backtest = VPForecastBacktest()
        summary = backtest.nightly(rows)

        self.assertEqual(summary["dage"], 8)
        self.assertGreater(summary["halvtimer"], 0)
        self.assertEqual(summary["horisonter"][0]["mae_kwh"], 0.2)
        self.assertEqual(summary["horisonter"][0]["kilde_andel"], 1.0)
        self.assertIn("VP-backtest", backtest.note)

    def test_incomplete_slots_are_ignored(self):
        backtest = VPForecastBacktest()
        summary = backtest.nightly([{
            "t": 1_800_000_000,
            "dækning": 0.5,
            "så": {"vp_prognose": [[0, 1.0, "varmepumpe"]]},
            "skete": {"vp_el_kwh": 2.0},
        }])

        self.assertIsNone(summary["mae_kwh"])
        self.assertEqual(summary["halvtimer"], 0)

    def test_web_page_shows_backtest_results(self):
        html = _vp_backtest_body({
            "vp_backtest_note": "VP-backtest: MAE 0.32 kWh",
            "vp_backtest": {
                "dage": 8,
                "halvtimer": 384,
                "mae_kwh": 0.32,
                "bias_kwh": -0.11,
                "horisonter": [{
                    "minutter": 60,
                    "mae_kwh": 0.28,
                    "bias_kwh": -0.09,
                    "kilde_andel": 0.85,
                    "halvtimer": 48,
                }],
            },
        })

        self.assertIn("VP-backtest", html)
        self.assertIn("384", html)
        self.assertIn("0.28 kWh", html)
        self.assertIn("85 %", html)
