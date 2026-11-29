"""Grænsetilfælde for Predbats batteriværdi - ``Plan.battery_value`` og
``Varmeopt._battery_value``.

Fra 0.108.0 prissættes strøm fra batteriet med Predbats
``value_per_kwh_now``, når der ikke ligger et salg forude. Testene her går
efter kanterne: tomme planer, manglende priser, gratis og negativ import,
værdier der ikke er værdier, rækker hvor batteriet er bundet, og en
entitet der holder op med at svare.
"""

import asyncio
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from varmeopt.__main__ import BATTERY_VALUE_HOLD_SECONDS, Varmeopt
from varmeopt.cop import Cell, CopTable
from varmeopt.ha import HaError, State
from varmeopt.prices import BATTERY, BATTERY_ROUND_TRIP, EXPORT_FLOOR, NET, Grid, Plan
from varmeopt.store import Store

from tests.test_cycle import COP, FLOW, OUT, FakeHa, options

VALUE = "predbat.soc_kw_best"
T0 = 1_800_000_000.0


def row(state="", import_rate=200, export_rate=80, soc=50):
    return {
        "state": state,
        "import_rate": import_rate,
        "export_rate": export_rate,
        "soc_percent": soc,
    }


def plan(*rows, battery_value=None, raw_extra=None):
    raw = {"rows": list(rows), **(raw_extra or {})}
    return Plan.from_predbat({"raw": raw}, battery_value=battery_value)


# ---------------------------------------------------------------- planen


class EmptyAndUnpricedPlanTest(unittest.TestCase):
    def test_an_empty_plan_has_no_price_and_does_not_raise(self):
        p = Plan((), battery_value=2.0)

        self.assertEqual(len(p), 0)
        self.assertEqual(p.battery_value, 2.0)
        self.assertIsNone(p.marginal(0))
        self.assertIsNone(p.marginal(90))
        # Udtrækket til debug-filen og logbogen skal kunne laves af en tom plan.
        self.assertEqual(p.to_raw()["battery_value"], 2.0)
        again = Plan.from_replay(p.to_replay())
        self.assertIsNotNone(again)
        self.assertEqual(again.battery_value, 2.0)

    def test_an_empty_predbat_plan_keeps_the_value_through_aligned(self):
        p = plan(battery_value=2.0).aligned(T0)

        self.assertEqual(len(p), 0)
        self.assertEqual(p.battery_value, 2.0)
        self.assertIsNone(p.marginal(0))

    def test_without_any_import_price_predbat_s_value_stands_unscaled(self):
        # Ingen importpris at føre frem med og intet loft: tallet står som
        # Predbat siger det, i hver række.
        p = plan(
            row(import_rate=None),
            row(import_rate=None),
            row(import_rate=None),
            battery_value=2.10,
        )

        for minutes in (0, 30, 60):
            price = p.marginal(minutes)
            self.assertAlmostEqual(price.kr_per_kwh, 2.10, places=9)
            self.assertEqual(price.source, BATTERY)
            self.assertIn("Predbats batteriværdi", price.detail)
            self.assertNotIn("ført frem", price.detail)

    def test_without_any_import_price_and_no_value_it_is_the_export_floor(self):
        p = plan(row(import_rate=None), row(import_rate=None))

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, EXPORT_FLOOR, places=9)
        self.assertIn("genanskaffelse", price.detail)

    def test_missing_import_now_but_a_known_cheapest_later_is_not_a_crash(self):
        # Række 0 mangler sin pris, men den billigste fremover kendes. Så er
        # der hverken loft eller fremføring i række 0.
        p = plan(row(import_rate=None), row(import_rate=100), battery_value=1.50)

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, 1.50, places=9)


class FreeAndNegativeImportTest(unittest.TestCase):
    def test_a_free_cheapest_half_hour_does_not_divide_by_zero(self):
        p = plan(
            row(import_rate=300),
            row(import_rate=0),
            row(import_rate=300),
            battery_value=0.40,
        )

        now = p.marginal(0)
        free = p.marginal(30)
        after = p.marginal(60)

        self.assertAlmostEqual(now.kr_per_kwh, 0.40, places=9)
        # Halvtimen med gratis strøm: loftet er importen, 0.
        self.assertAlmostEqual(free.kr_per_kwh, 0.0, places=9)
        # Bagefter er den gratis halvtime forbi: at lægge strømmen tilbage
        # koster 3,00 mere end nu, og loftet - nettet - svarer. Fremføringen
        # er en forskel, ikke et forhold, så 0 sprænger den ikke.
        self.assertTrue(math.isfinite(after.kr_per_kwh))
        self.assertAlmostEqual(after.kr_per_kwh, 3.00, places=9)

    def test_a_negative_cheapest_half_hour_does_not_flip_the_sign(self):
        p = plan(
            row(import_rate=300),
            row(import_rate=-20),
            row(import_rate=300),
            battery_value=0.50,
        )

        now = p.marginal(0)
        after = p.marginal(60)

        # Et forhold (3,00 / -0,20) ville vende fortegnet. Forskellen gør
        # ikke: efter den negative halvtime koster det 3,20 mere at lægge
        # strømmen tilbage, og loftet - nettet - svarer.
        self.assertAlmostEqual(now.kr_per_kwh, 0.50, places=9)
        self.assertAlmostEqual(after.kr_per_kwh, 3.00, places=9)

    def test_a_negative_import_now_caps_the_value_at_the_import(self):
        # Koster det penge at *lade være* med at købe nu, er nettet billigere
        # end batteriet - loftet svarer, også under nul.
        p = plan(row(import_rate=-20), row(import_rate=200), battery_value=1.50)

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, -0.20, places=9)
        self.assertEqual(price.source, BATTERY)
        self.assertIn("loftet svarer", price.detail)


class UnknownValueTest(unittest.TestCase):
    ROWS = (row(import_rate=300), row(import_rate=100))

    def test_zero_and_negative_are_values(self):
        # Ved negative priser kan nul eller mindre være Predbats svar.
        for value in (0, 0.0, -1.5):
            with self.subTest(value=value):
                p = plan(*self.ROWS, battery_value=value)
                self.assertEqual(p.battery_value, value)
                self.assertAlmostEqual(p.marginal(0).kr_per_kwh, value, places=9)

    def test_none_nan_and_infinity_are_unknown(self):
        baseline = plan(*self.ROWS).marginal(0)
        for value in (None, float("nan"), float("inf")):
            with self.subTest(value=value):
                p = plan(*self.ROWS, battery_value=value)
                self.assertIsNone(p.battery_value)
                price = p.marginal(0)
                self.assertAlmostEqual(price.kr_per_kwh, baseline.kr_per_kwh, places=9)
                self.assertAlmostEqual(
                    price.kr_per_kwh, 1.00 / BATTERY_ROUND_TRIP, places=9
                )
                self.assertIn("genanskaffelse", price.detail)
                self.assertIsNone(p.to_raw()["battery_value"])

    def test_unknown_survives_a_replay_as_unknown(self):
        p = plan(*self.ROWS, battery_value=float("nan"))
        again = Plan.from_replay(p.to_replay())

        self.assertIsNone(again.battery_value)

    def test_a_replay_with_a_bad_stored_value_is_unknown(self):
        p = plan(*self.ROWS, battery_value=2.0)
        raw = p.to_replay()
        for bad in ("ukendt", None):
            with self.subTest(bad=bad):
                again = Plan.from_replay(dict(raw, batteriværdi=bad))
                self.assertIsNotNone(again)
                self.assertIsNone(again.battery_value)

    def test_a_replay_from_before_0_108_has_no_value(self):
        # Logbogslinjer skrevet før 0.108.0 har ingen «batteriværdi».
        raw = plan(*self.ROWS).to_replay()
        raw.pop("batteriværdi", None)

        again = Plan.from_replay(raw)

        self.assertIsNotNone(again)
        self.assertIsNone(again.battery_value)

    def test_a_replay_gives_the_same_price(self):
        p = plan(*self.ROWS, battery_value=2.40)
        again = Plan.from_replay(p.to_replay())

        self.assertEqual(again.battery_value, 2.40)
        for minutes in (0, 30):
            self.assertAlmostEqual(
                again.marginal(minutes).kr_per_kwh, p.marginal(minutes).kr_per_kwh, places=9
            )


class LockedAndEmptyRowsTest(unittest.TestCase):
    """Er batteriet bundet eller tomt, er Predbats værdi ligegyldig."""

    def test_a_charging_row_is_the_grid_s_price(self):
        p = plan(row(state="chrg", import_rate=150), row(import_rate=100), battery_value=2.50)

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, 1.50, places=9)
        self.assertEqual(price.source, NET)
        self.assertNotIn("batteriværdi", price.detail)

    def test_a_hold_row_is_the_grid_s_price(self):
        p = plan(row(state="holdchrg", import_rate=150), row(import_rate=100), battery_value=0.90)

        price = p.marginal(0)

        # 0,90 er billigere end nettet, men batteriet må ikke levere.
        self.assertAlmostEqual(price.kr_per_kwh, 1.50, places=9)
        self.assertEqual(price.source, NET)

    def test_a_hold_with_room_above_the_floor_is_predbat_s_value(self):
        # Gulvet skrevet til inverteren ligger under ladetilstanden: de point
        # er batteriets energi, og så er det batteriets værdi.
        p = plan(row(state="holdchrg", import_rate=250, soc=60), row(import_rate=100), battery_value=1.90)

        price = p.marginal(0, grid=Grid(discharge_floor=40))

        self.assertAlmostEqual(price.kr_per_kwh, 1.90, places=9)
        self.assertEqual(price.source, BATTERY)
        self.assertIn("Predbats batteriværdi", price.detail)

    def test_a_row_at_the_bottom_is_the_grid_s_price(self):
        p = plan(row(import_rate=150, soc=3), row(import_rate=100, soc=3), battery_value=0.90)

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, 1.50, places=9)
        self.assertEqual(price.source, NET)
        self.assertIn("tomt", price.detail)

    def test_a_later_charging_row_is_the_grid_s_price_too(self):
        p = plan(
            row(import_rate=300),
            row(state="chrg", import_rate=120),
            row(import_rate=300),
            battery_value=2.00,
        )

        self.assertAlmostEqual(p.marginal(30).kr_per_kwh, 1.20, places=9)
        self.assertEqual(p.marginal(30).source, NET)

    def test_a_value_above_the_import_is_capped(self):
        p = plan(row(import_rate=180), row(import_rate=100), battery_value=2.50)

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, 1.80, places=9)
        self.assertEqual(price.source, BATTERY)
        self.assertIn("Predbats batteriværdi er dyrere", price.detail)


class FrozenExportTest(unittest.TestCase):
    def test_a_frozen_export_row_is_predbat_s_value(self):
        # «frzexp» sælger ikke batteriet: halvtimen er en almindelig
        # halvtime, prissat af batteriets værdi - ikke eksportprisen.
        p = plan(row(state="frzexp", import_rate=300, export_rate=150), row(import_rate=100), battery_value=2.20)

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, 2.20, places=9)
        self.assertEqual(price.reason, BATTERY)

    def test_a_frozen_export_ahead_is_not_a_sale(self):
        p = plan(
            row(import_rate=300),
            row(state="frzexp", import_rate=300, export_rate=400),
            row(import_rate=100),
            battery_value=2.20,
        )

        price = p.marginal(0)

        self.assertAlmostEqual(price.kr_per_kwh, 2.20, places=9)
        self.assertNotEqual(price.reason, "eksport")

    def test_a_real_sale_ahead_still_beats_predbat_s_value(self):
        p = plan(
            row(import_rate=300, soc=80),
            row(state="exp", import_rate=300, export_rate=400, soc=70),
            row(import_rate=100, soc=30),
            battery_value=2.20,
        )

        price = p.marginal(0)

        self.assertNotIn("batteriværdi", price.detail)
        self.assertNotAlmostEqual(price.kr_per_kwh, 2.20, places=3)


class AlignedTest(unittest.TestCase):
    MIDNIGHT = "2026-11-29T00:00:00+0100"
    # 17:00 den 29. november, dansk vintertid.
    FIVE = 1_795_968_000.0

    def predbat(self, battery_value):
        rates = (100, 200, 300, 250)
        rows = [dict(row(import_rate=r), slot_minute=1020 + 30 * i) for i, r in enumerate(rates)]
        return Plan.from_predbat(
            {"raw": {"rows": rows, "time": self.MIDNIGHT}}, battery_value=battery_value
        )

    def test_the_start_is_17_00(self):
        # Vagt for selve testen: ellers prøver de andre ingenting.
        self.assertEqual(self.predbat(2.0).starts_at, self.FIVE)

    def test_after_the_cheapest_half_hour_the_value_is_not_scaled_from_it(self):
        # Kl. 17:30 er halvtimen til 1,00 forbi. Predbats værdi er læst nu og
        # gælder nu: den skal ikke føres frem fra den forbigangne pris.
        p = self.predbat(2.00).aligned(self.FIVE + 1800)

        self.assertEqual(len(p), 3)
        self.assertEqual(p.battery_value, 2.00)
        now = p.marginal(0)
        self.assertAlmostEqual(now.kr_per_kwh, 2.00, places=9)
        self.assertNotIn("ført frem", now.detail)

    def test_after_the_cheapest_half_hour_later_rows_scale_from_the_new_first(self):
        p = self.predbat(2.00).aligned(self.FIVE + 1800)

        # Billigst fra nu: 2,00. Fra halvtimen kl. 18:00: 2,50.
        later = p.marginal(30)
        self.assertAlmostEqual(later.kr_per_kwh, 2.00 + 0.50 / p.round_trip, places=9)
        self.assertIn("ført frem", later.detail)

    def test_without_alignment_the_same_row_scales_from_the_passed_price(self):
        # Kontrast: uden ``aligned`` står 1,00 stadig i række 0, og så
        # bliver halvtimen kl. 17:30 ført frem til 2 x værdien og loftet af
        # importen - præcis den forskydning ``aligned`` er der for.
        p = self.predbat(2.00)

        price = p.marginal(30)

        self.assertAlmostEqual(price.kr_per_kwh, 2.00, places=9)
        self.assertIn("loftet svarer", price.detail)

    def test_aligned_past_the_whole_plan_is_empty_with_the_value(self):
        p = self.predbat(2.00).aligned(self.FIVE + 10 * 1800)

        self.assertEqual(len(p), 0)
        self.assertEqual(p.battery_value, 2.00)
        self.assertIsNone(p.marginal(0))


# ------------------------------------------------------------- appen


class AppTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="varmeopt-test-"))
        self.app = Varmeopt(options(cop_learn_warmup_minutes=0), Store(tmp))
        self.app.table = CopTable({31: {17: Cell(cop=4.5, count=10.0)}})
        bt12 = self.app.options.entity_hp_flow
        self.ha = FakeHa(
            {
                FLOW: State(FLOW, "31.0", {}, "flow-1"),
                bt12: State(bt12, "31.0", {}, "bt12-1"),
                COP: State(COP, "4.4", {}, "måling-1"),
                OUT: State(OUT, "17.2", {}, "ude-1"),
            }
        )

    def predbat(self, state="2.5", **attributes):
        self.ha._states[VALUE] = State(VALUE, state, attributes, "v")

    def gone(self):
        self.ha._states.pop(VALUE, None)


class BatteryValueReadTest(AppTest):
    def read(self, at=T0):
        with mock.patch("varmeopt.__main__.time.time", return_value=at):
            return asyncio.run(self.app._battery_value(self.ha))

    def read_with(self, plan_now, at):
        with mock.patch("varmeopt.__main__.time.time", return_value=at):
            return asyncio.run(self.app._battery_value(self.ha, plan_now))

    def test_zero_and_negative_are_read_as_values(self):
        for oere, kr in ((0, 0.0), (-50, -0.50)):
            with self.subTest(oere=oere):
                self.predbat(value_per_kwh_now=oere)
                self.assertAlmostEqual(self.read(T0), kr, places=9)

    def test_a_held_value_follows_the_plan_s_cheapest_import(self):
        # Predbat sagde 2,10 mens nattens billigste halvtime kostede 1,90.
        # Så forsvinder tallet, og den billige halvtime passerer: billigst
        # er nu 2,30. At lægge strømmen tilbage koster 0,40 mere, ganget op
        # med tabet - den gamle 2,10 ville være for lav i op til tre timer.
        before = plan(row(import_rate=250), row(import_rate=190), row(import_rate=230))
        after = plan(row(import_rate=250), row(import_rate=230))
        self.predbat(value_per_kwh_now=210)
        self.assertAlmostEqual(self.read_with(before, T0), 2.10, places=9)

        self.gone()
        held = self.read_with(after, T0 + 3600)

        self.assertAlmostEqual(held, 2.10 + 0.40 / after.round_trip, places=9)

    def test_the_default_entity_is_predbat_s(self):
        self.assertEqual(self.app.options.entity_predbat_battery_value, VALUE)

    def test_oere_become_kroner(self):
        for raw, kr in ((210, 2.10), (210.5, 2.105), ("198", 1.98), (1, 0.01)):
            with self.subTest(raw=raw):
                self.predbat(value_per_kwh_now=raw)
                self.assertAlmostEqual(self.read(), kr, places=9)

    def test_nothing_ever_seen_is_none(self):
        for attributes in ({}, {"value_per_kwh_now": "unavailable"}, {"value_per_kwh_now": None}):
            with self.subTest(attributes=attributes):
                self.predbat(**attributes)
                self.assertIsNone(self.read())
        self.gone()
        self.assertIsNone(self.read())

    def test_a_missing_or_unreadable_value_holds_the_last_one(self):
        self.predbat(value_per_kwh_now=210)
        self.assertAlmostEqual(self.read(T0), 2.10, places=9)

        cases = {
            "attribut mangler": lambda: self.predbat(),
            "streng": lambda: self.predbat(value_per_kwh_now="ukendt"),
            "unavailable": lambda: self.ha._states.__setitem__(
                VALUE, State(VALUE, "unavailable", {}, "v")
            ),
            "attribut unavailable": lambda: self.predbat(value_per_kwh_now="unavailable"),
            "entitet væk": self.gone,
            "nan": lambda: self.predbat(value_per_kwh_now="nan"),
            "uendelig": lambda: self.predbat(value_per_kwh_now=float("inf")),
            "liste": lambda: self.predbat(value_per_kwh_now=[210]),
        }
        for name, set_up in cases.items():
            with self.subTest(name):
                set_up()
                self.assertAlmostEqual(self.read(T0 + 3600), 2.10, places=9)

    def test_ha_failing_holds_the_last_value(self):
        self.predbat(value_per_kwh_now=210)
        self.read(T0)

        async def fails(entity_id):
            raise HaError("forbindelsen er væk (prøve)")

        self.ha.get_state = fails
        with self.assertLogs("varmeopt", level="WARNING"):
            self.assertAlmostEqual(self.read(T0 + 60), 2.10, places=9)

    def test_the_hold_lasts_three_hours_and_not_a_second_more(self):
        self.assertEqual(BATTERY_VALUE_HOLD_SECONDS, 3 * 3600)
        self.predbat(value_per_kwh_now=210)
        self.read(T0)
        self.gone()

        self.assertAlmostEqual(self.read(T0 + BATTERY_VALUE_HOLD_SECONDS), 2.10, places=9)
        self.assertIsNone(self.read(T0 + BATTERY_VALUE_HOLD_SECONDS + 1))

    def test_a_held_value_does_not_renew_its_own_hold(self):
        # Hvert opslag i hullet må ikke flytte tidsstemplet - ellers holdes
        # værdien evigt så længe cyklussen kører.
        self.predbat(value_per_kwh_now=210)
        self.read(T0)
        self.gone()
        for hours in (1, 2, 3):
            self.assertAlmostEqual(self.read(T0 + hours * 3600), 2.10, places=9)

        self.assertIsNone(self.read(T0 + 3 * 3600 + 1))

    def test_a_new_value_replaces_and_restarts_the_hold(self):
        self.predbat(value_per_kwh_now=210)
        self.read(T0)
        self.predbat(value_per_kwh_now=190)
        self.assertAlmostEqual(self.read(T0 + 7200), 1.90, places=9)
        self.gone()

        self.assertAlmostEqual(self.read(T0 + 7200 + BATTERY_VALUE_HOLD_SECONDS), 1.90, places=9)
        self.assertIsNone(self.read(T0 + 7200 + BATTERY_VALUE_HOLD_SECONDS + 1))

    def test_the_value_comes_back_after_the_hold_ran_out(self):
        self.predbat(value_per_kwh_now=210)
        self.read(T0)
        self.gone()
        self.assertIsNone(self.read(T0 + 4 * 3600))

        self.predbat(value_per_kwh_now=220)
        self.assertAlmostEqual(self.read(T0 + 4 * 3600 + 60), 2.20, places=9)

    def test_an_empty_entity_id_is_none_and_asks_nobody(self):
        self.app.options = options(
            cop_learn_warmup_minutes=0, entity_predbat_battery_value=""
        )
        self.predbat(value_per_kwh_now=210)
        asked = []
        original = self.ha.get_state

        async def spy(entity_id):
            asked.append(entity_id)
            return await original(entity_id)

        self.ha.get_state = spy

        self.assertIsNone(self.read())
        self.assertNotIn(VALUE, asked)
        self.assertNotIn("", asked)


# ------------------------------------------------------------- cyklussen


class BatteryValueCycleTest(AppTest):
    def with_plan(self):
        o = self.app.options
        # Batteriet aflader målbart, ingen salg forude.
        self.ha._states[o.entity_battery_power] = State(o.entity_battery_power, "3000", {}, "b")
        self.ha._states[o.entity_predbat_plan] = State(
            o.entity_predbat_plan,
            "ok",
            {
                "raw": {
                    "rows": [
                        {"state": "", "import_rate": 300, "export_rate": 50},
                        {"state": "", "import_rate": 100, "export_rate": 50},
                    ]
                }
            },
            "plan-1",
        )

    def cycle(self, at=None):
        if at is None:
            asyncio.run(self.app.cycle(self.ha))
            return
        with mock.patch("varmeopt.__main__.time.time", return_value=at):
            asyncio.run(self.app.cycle(self.ha))

    def test_predbat_s_value_is_the_price_now(self):
        self.with_plan()
        self.predbat(value_per_kwh_now=214)
        self.cycle()

        price = self.app.status["price_now"]
        self.assertAlmostEqual(price.kr_per_kwh, 2.14, places=9)
        self.assertEqual(price.source, BATTERY)
        self.assertEqual(price.reason, BATTERY)
        self.assertIn("Predbats batteriværdi 2.14", price.detail)
        self.assertEqual(self.app.status["plan"].battery_value, 2.14)
        published = dict(self.ha.published)
        self.assertAlmostEqual(published["sensor.varmeopt_elpris"], 2.14, places=3)

    def test_without_predbat_s_value_it_is_our_own_replacement(self):
        # Kontrast til testen ovenfor - uden den viser den ingenting.
        self.with_plan()
        self.cycle()

        price = self.app.status["price_now"]
        self.assertAlmostEqual(price.kr_per_kwh, 1.00 / BATTERY_ROUND_TRIP, places=9)
        self.assertIn("genanskaffelse", price.detail)

    def test_the_logbook_replays_predbat_s_value(self):
        self.with_plan()
        self.predbat(value_per_kwh_now=214)
        self.cycle()

        seen = self.app.logbook._seen
        self.assertEqual(seen["plan"]["batteriværdi"], 2.14)
        again = Plan.from_replay(seen["plan"])
        self.assertAlmostEqual(again.marginal(0).kr_per_kwh, 2.14, places=9)

    def test_a_gap_in_predbat_keeps_the_price_steady(self):
        # Den 29. november var entiteten «unavailable» i to timer. Prisen
        # skal ikke springe til genanskaffelsen og tilbage.
        self.with_plan()
        self.predbat(value_per_kwh_now=214)
        self.cycle(T0)
        self.ha._states[VALUE] = State(VALUE, "unavailable", {}, "v2")

        self.cycle(T0 + 2 * 3600)
        self.assertAlmostEqual(self.app.status["price_now"].kr_per_kwh, 2.14, places=9)

        self.cycle(T0 + 3 * 3600 + 1)
        self.assertAlmostEqual(
            self.app.status["price_now"].kr_per_kwh, 1.00 / BATTERY_ROUND_TRIP, places=9
        )


if __name__ == "__main__":
    unittest.main()
