"""Efterprøvningen lægger logbogens gemte prognoser op mod de målte halvtimer."""

import unittest

from varmeopt.vpbacktest import MIN_DAYS, VPForecastBacktest
from varmeopt.web import _vp_backtest_body

T0 = 1_800_000_000 - 1_800_000_000 % 1800
VP = "varmepumpe"
PELLET = "pillefyr"


def measured(at, kwh, source=VP, coverage=1.0):
    return {
        "t": at,
        "dækning": coverage,
        "skete": {"vp_el_kwh": kwh, "kilde_min": {source: 30.0}},
    }


class VPForecastBacktestTest(unittest.TestCase):
    def test_each_horizon_is_held_against_its_own_half_hour(self):
        # Halvtime n måler n/10 kWh. Prognosen fra halvtime 0 rammer en halv
        # time frem og ligger 0,5 for højt to timer frem. Var horisonterne
        # byttet om eller lagt op mod den forkerte halvtime, ville de to
        # rækker ikke se sådan ud.
        rows = [measured(T0 + n * 1800, n / 10) for n in range(6)]
        rows[0]["så"] = {"vp_prognose": [[30, 0.1, VP], [120, 0.9, PELLET]]}

        summary = VPForecastBacktest().nightly(rows)

        by_horizon = {h["minutter"]: h for h in summary["horisonter"]}
        self.assertEqual(sorted(by_horizon), [30, 120])
        self.assertEqual(by_horizon[30]["mae_kwh"], 0.0)
        self.assertEqual(by_horizon[30]["kilde_andel"], 1.0)
        self.assertEqual(by_horizon[120]["bias_kwh"], -0.5)
        self.assertEqual(by_horizon[120]["kilde_andel"], 0.0)

    def test_the_now_half_hour_and_a_late_cycle_do_not_count(self):
        # 0 er nu-halvtimens måling. -30 er en prognose bygget i halvtimen
        # før logbogen skiftede; den rammer den forrige halvtime med en
        # rest på næsten 0 kWh og ville tælle som en stor afvigelse.
        rows = [measured(T0, 1.0), measured(T0 + 1800, 1.0)]
        rows[1]["så"] = {"vp_prognose": [[-30, 0.0, VP], [0, 0.0, VP]]}

        summary = VPForecastBacktest().nightly(rows)

        self.assertEqual(summary["halvtimer"], 0)
        self.assertIsNone(summary["mae_kwh"])

    def test_a_poorly_covered_half_hour_is_not_measured(self):
        rows = [measured(T0, 1.0), measured(T0 + 1800, 2.0, coverage=0.5)]
        rows[0]["så"] = {"vp_prognose": [[30, 1.0, VP]]}

        summary = VPForecastBacktest().nightly(rows)

        self.assertEqual(summary["halvtimer"], 0)

    def test_the_note_names_the_direction_of_the_error(self):
        # Målt over prognosen er en prognose der var for lav.
        rows = []
        for n in range(MIN_DAYS * 48 + 1):
            row = measured(T0 + n * 1800, 1.2)
            row["så"] = {"vp_prognose": [[30, 1.0, VP]]}
            rows.append(row)

        backtest = VPForecastBacktest()
        summary = backtest.nightly(rows)

        self.assertGreaterEqual(summary["dage"], MIN_DAYS)
        self.assertIn("for lav", backtest.note)


class VPBacktestPageTest(unittest.TestCase):
    def test_the_page_shows_the_horizons(self):
        html = _vp_backtest_body({
            "vp_backtest_note": "afviger 0.32 kWh",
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

        self.assertIn("384", html)
        self.assertIn("0.28 kWh", html)
        self.assertIn("-0.09 kWh", html)
        self.assertIn("85 %", html)

    def test_missing_numbers_show_a_dash_rather_than_fail(self):
        html = _vp_backtest_body({
            "vp_backtest": {
                "horisonter": [{"minutter": 30, "mae_kwh": None, "bias_kwh": None}],
            },
        })

        self.assertIn("—", html)

    def test_an_empty_status_says_it_is_waiting(self):
        html = _vp_backtest_body({})

        self.assertIn("Ingen halvtimer endnu", html)


if __name__ == "__main__":
    unittest.main()
