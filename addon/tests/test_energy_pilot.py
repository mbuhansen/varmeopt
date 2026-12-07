"""Energy-pilots plan læst som Predbats - og valget mellem de to.

Rækkerne nedenfor er klippet ud af ``sensor.energipilot`` på anlægget den
7. december 2026 kl. 16:40: aftenen aflader ned til 5 %, natten holder og
lader fra nettet kl. 02-06, og næste dags formiddag holder på 91,4 % mens
solen sælges.
"""

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from varmeopt.__main__ import Varmeopt
from varmeopt.ha import State
from varmeopt.options import Options, _plan_source
from varmeopt.prices import BATTERY, DISCHARGE, EXPORT, LOCKED, NET, Plan
from varmeopt.store import Store

from tests.test_cycle import FakeHa, options

CET = timezone(timedelta(hours=1))


def row(hour: int, price: float, action=None, soc=None, sell=None, day=7):
    out = {"t": datetime(2026, 12, day, hour, tzinfo=CET).isoformat(), "price": price}
    if action is not None:
        out.update(action=action, soc=soc, sell=sell)
    return out


# Timerne før 16 er gået: kun pris, ingen handling.
LIVE = [
    row(14, 3.922),
    row(15, 4.032),
    row(16, 3.957, "discharge", 21.4, 2.607),
    row(17, 4.229, "discharge", 17.8, 2.133),
    row(18, 4.098, "discharge", 13.5, 2.028),
    row(19, 3.714, "discharge", 9.7, 1.72),
    row(20, 3.506, "discharge", 5.0, 1.554),
    row(21, 2.465, "hold", 5.0, 1.413),
    row(2, 0.982, "charge_grid", 29.0, 0.457, day=8),
]
# Rækken kl. 02 følger ikke efter 21 - den er med for at prøve hullet.

NIGHT = [
    row(1, 1.182, "hold", 5.0, 0.617, day=8),
    row(2, 0.982, "charge_grid", 29.0, 0.457, day=8),
    row(3, 1.063, "charge_grid", 52.0, 0.522, day=8),
    row(4, 0.702, "charge_grid", 76.0, 0.233, day=8),
    row(5, 0.989, "charge_grid", 100.0, 0.463, day=8),
    row(6, 1.915, "hold", 100.0, 0.973, day=8),
    row(7, 2.54, "discharge", 96.3, 1.473, day=8),
]

EXPORTING = [
    row(16, 3.757, "discharge", 82.6, 2.447, day=8),
    row(17, 4.68, "export", 56.6, 2.493, day=8),
    row(18, 4.753, "export", 30.6, 2.551, day=8),
    row(19, 4.58, "discharge", 24.2, 2.413, day=8),
]


def epoch(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=CET).timestamp()


class FromEnergyPilotTest(unittest.TestCase):
    def test_the_plan_starts_at_the_first_hour_with_an_action(self):
        plan = Plan.from_energy_pilot({"plan": LIVE})

        self.assertEqual(plan.starts_at, epoch(7, 16))
        # Seks timer fra 16 til 21, to halvtimer hver. Rækken kl. 02 kommer
        # efter et hul og er ikke med.
        self.assertEqual(len(plan), 12)
        self.assertEqual([s.index for s in plan.slots], list(range(12)))

    def test_each_hour_is_two_half_hours_with_the_hours_prices_in_kr(self):
        plan = Plan.from_energy_pilot({"plan": LIVE})

        first, second = plan.slots[0], plan.slots[1]
        self.assertEqual(first.import_price, 3.957)
        self.assertEqual(second.import_price, 3.957)
        self.assertEqual(first.export_price, 2.607)

    def test_actions_become_predbats_words(self):
        words = [s.state for s in Plan.from_energy_pilot({"plan": NIGHT}).slots[::2]]

        self.assertEqual(
            words, ["holdchrg", "chrg", "chrg", "chrg", "chrg", "holdchrg", "demand"]
        )
        modes = {s.state: s.mode for s in Plan.from_energy_pilot({"plan": EXPORTING}).slots}
        self.assertEqual(modes, {"demand": DISCHARGE, "exp": EXPORT})
        # Solen der lader batteriet låser det ikke.
        sun = Plan.from_energy_pilot({"plan": [row(10, 3.4, "charge_sun", 60, 2.2)]})
        self.assertEqual(sun.slots[0].mode, DISCHARGE)

    def test_the_soc_is_the_one_at_the_start_of_each_half_hour(self):
        # Energy-pilots ``soc`` er efter timen. Første halvtime af en time
        # begynder hvor timen før sluttede, anden halvtime midt imellem.
        slots = Plan.from_energy_pilot({"plan": NIGHT}).slots

        # Kl. 02:00 står batteriet på 5 % - der hvor holdet sluttede - og
        # ikke på 29, som er efter ladningen.
        self.assertEqual(slots[2].soc_percent, 5.0)
        self.assertEqual(slots[3].soc_percent, 17.0)
        self.assertEqual(slots[4].soc_percent, 29.0)
        # Den første time har ingen time før: dens eget tal.
        self.assertEqual(slots[0].soc_percent, 5.0)

    def test_only_a_charge_carries_its_soc_as_the_charge_limit(self):
        plan = Plan.from_energy_pilot({"plan": NIGHT})

        limits = dict(plan.charge_limits)
        self.assertEqual(limits[epoch(8, 2)], 29.0)
        # Holdet er ikke et gulv - se ``_EP_LIMIT_WORDS``.
        self.assertEqual(limits[epoch(8, 6)], 0.0)
        self.assertEqual(limits[epoch(8, 7)], 0.0)
        self.assertEqual(plan._floor(plan.slots[10]), plan.empty_percent)

    def test_energy_goes_through_a_hold_to_the_sale_after_it(self):
        # Morgendagens plan fra den 7. december: afladning til 91,4 %,
        # hold på 91,4 % mens solen sælges, salg om aftenen. En kWh brugt
        # kl. 08 flytter holdet ned og mangler i salget - prisen er salget.
        # Som gulv gav holdet 1,08 «genanskaffelse» her.
        rows = [
            row(8, 3.07, "discharge", 92.4, 1.897, day=8),
            row(9, 3.371, "discharge", 91.4, 2.138, day=8),
            row(10, 3.447, "hold", 91.4, 2.199, day=8),
            row(11, 3.405, "hold", 91.4, 2.165, day=8),
            row(12, 3.66, "discharge", 82.6, 2.4, day=8),
            row(13, 4.68, "export", 56.6, 2.493, day=8),
            row(14, 3.0, "charge_grid", 100.0, 1.0, day=8),
        ]
        plan = Plan.from_energy_pilot({"plan": rows}, trip=0.9, soc_now=93.0)

        now = plan.marginal(0)
        self.assertEqual(now.reason, "eksport", now.detail)

    def test_an_export_sells_down_to_the_soc_after_the_hour(self):
        plan = Plan.from_energy_pilot({"plan": EXPORTING})

        self.assertEqual(plan.slots[2].target, 56.6)
        self.assertEqual(plan.slots[2].soc_percent, 82.6)
        self.assertTrue(plan.sells(plan.slots[2]))
        self.assertIsNone(plan.slots[0].target)

    def test_an_export_in_the_hour_we_stand_in_is_a_sale(self):
        # Første række har ingen time før. Med timens eget tal som start
        # stod halvtimen på sit eget mål og solgte ikke - prisen blev
        # batteriets i stedet for salgets (gennemgangen den 7. december).
        rows = [
            row(17, 4.68, "export", 56.6, 2.493, day=8),
            row(18, 4.0, "discharge", 50.0, 2.0, day=8),
        ]
        plan = Plan.from_energy_pilot({"plan": rows}, soc_now=82.6)

        self.assertTrue(plan.sells(plan.slots[0]))
        self.assertTrue(plan.sells(plan.slots[1]))
        self.assertAlmostEqual(plan.marginal(0).kr_per_kwh, 2.493, places=3)

    def test_the_last_hour_before_the_bottom_is_the_battery(self):
        # Timen aflader fra 9,7 til 5 %. Med 5 % som start blev halvtimen
        # tom og prissat som nettet, mens batteriet leverede hele timen.
        rows = [
            row(20, 3.506, "discharge", 5.0, 1.554),
            row(21, 2.465, "hold", 5.0, 1.413),
        ]
        plan = Plan.from_energy_pilot({"plan": rows}, soc_now=9.7)

        self.assertEqual(plan.slots[0].soc_percent, 9.7)
        self.assertEqual(plan.marginal(0).source, BATTERY)

    def test_the_measured_soc_is_the_half_hour_we_stand_in(self):
        rows = [row(16, 3.957, "discharge", 21.4, 2.607), row(17, 4.229, "discharge", 17.8, 2.133)]
        plan = (
            Plan.from_energy_pilot({"plan": rows}, soc_now=24.0)
            .aligned(epoch(7, 16, 30))
            .with_soc_now(23.1)
        )

        self.assertEqual(plan.slots[0].soc_percent, 23.1)
        # Resten er planens egne tal.
        self.assertEqual(plan.slots[1].soc_percent, 21.4)

    def test_an_unknown_action_locks_and_is_said(self):
        with self.assertLogs("varmeopt.prices", level="WARNING") as logs:
            plan = Plan.from_energy_pilot({"plan": [row(16, 3.0, "boost", 50, 1.0)]})

        self.assertEqual(plan.slots[0].mode, LOCKED)
        self.assertIn("boost", logs.output[0])

    def test_nothing_readable_is_an_empty_plan(self):
        for attributes in (None, {}, {"plan": "x"}, {"plan": [row(14, 3.0)]}):
            self.assertEqual(len(Plan.from_energy_pilot(attributes)), 0)

    def test_a_time_without_a_zone_is_not_guessed(self):
        naive = [{"t": "2026-12-07T16:00:00", "price": 3.0, "action": "discharge", "soc": 50}]
        self.assertEqual(len(Plan.from_energy_pilot({"plan": naive})), 0)

    def test_aligned_drops_the_half_hours_that_have_gone(self):
        plan = Plan.from_energy_pilot({"plan": LIVE}).aligned(epoch(7, 16, 30))

        self.assertEqual(len(plan), 11)
        self.assertEqual(plan.slots[0].index, 0)
        self.assertEqual(plan.starts_at, epoch(7, 16, 30))

    def test_the_evening_is_priced_from_the_battery_until_it_runs_dry(self):
        # Aftenen aflader til 5 % kl. 20, og natten køber fra nettet til
        # 0,98. Prisen nu er batteriets - ikke nettets 3,96.
        plan = Plan.from_energy_pilot({"plan": LIVE[:-1] + NIGHT})
        now = plan.marginal(0)

        self.assertEqual(now.source, BATTERY)
        self.assertLess(now.kr_per_kwh, 3.957)
        # Holdet kl. 21 på 5 % er et tomt batteri: nettet.
        self.assertEqual(plan.marginal(5 * 60).source, NET)


class PlanSourceOptionTest(unittest.TestCase):
    def test_predbat_is_the_default(self):
        self.assertEqual(Options.load(Path("findes-ikke.json")).plan_source, "predbat")

    def test_the_words_are_read_kindly(self):
        for word in ("energy_pilot", "Energy-pilot", "energipilot", "energypilot"):
            self.assertEqual(_plan_source(word), "energy_pilot")
        for word in ("", None, "predbat", "noget andet"):
            self.assertEqual(_plan_source(word), "predbat")


def live_rows(start: datetime, hours: int = 8) -> list[dict]:
    """Rækker der begynder i timen vi står i, så ``aligned`` ikke tømmer dem."""
    out = []
    for i in range(hours):
        t = start + timedelta(hours=i)
        out.append(
            {"t": t.isoformat(), "price": 1.5, "action": "hold", "soc": 50.0, "sell": 0.5}
        )
    return out


class ReadPricesTest(unittest.TestCase):
    """Hele vejen gennem ``_read_prices`` med begge kilder sat."""

    def setUp(self):
        now = datetime.now(timezone.utc)
        hour = now.replace(minute=0, second=0, microsecond=0)
        stamp = now.isoformat()
        self.predbat_rows = [
            {"state": "", "import_rate": 400, "export_rate": 100} for _ in range(4)
        ]
        self.states = {
            "predbat.plan_html": State(
                "predbat.plan_html", "ok", {"raw": {"rows": self.predbat_rows}}, stamp, stamp
            ),
            "sensor.energipilot": State(
                "sensor.energipilot",
                "hold",
                {"plan": live_rows(hour)},
                stamp,
                stamp,
            ),
        }

    def read(self, **over):
        app = Varmeopt(options(**over), Store(Path(tempfile.mkdtemp(prefix="varmeopt-test-"))))
        return asyncio.run(app._read_prices(FakeHa(dict(self.states)), None))

    def test_predbat_rules_and_energy_pilot_is_only_shown(self):
        prices = self.read()

        self.assertEqual(prices["plan_source"], "predbat")
        self.assertAlmostEqual(prices["price_now"].kr_per_kwh, 4.0, places=3)
        compare = prices["plan_compare"]
        self.assertEqual(compare["kilde"], "energy_pilot")
        # Energy-pilot holder: batteriet er låst, og strømmen er nettets 1,50.
        self.assertAlmostEqual(compare["rækker"][0]["der"], 1.5, places=3)
        self.assertAlmostEqual(compare["rækker"][0]["her"], 4.0, places=3)

    def test_energy_pilot_rules_when_chosen(self):
        prices = self.read(plan_source="energy_pilot")

        self.assertEqual(prices["plan_source"], "energy_pilot")
        self.assertAlmostEqual(prices["price_now"].kr_per_kwh, 1.5, places=3)
        # Blokkene bekræftes i Energy-pilots takt, rundet til fem minutter.
        self.assertTrue(prices["plan_stamp"].endswith(":00+00:00"))
        self.assertEqual(int(prices["plan_stamp"][14:16]) % 5, 0)
        self.assertEqual(prices["plan_compare"]["kilde"], "predbat")

    def test_without_energy_pilot_there_is_nothing_to_compare(self):
        prices = self.read(entity_energy_pilot="")

        self.assertIsNone(prices["plan_compare"])
        self.assertAlmostEqual(prices["price_now"].kr_per_kwh, 4.0, places=3)

    def test_energy_pilots_stamp_moves_once_in_five_minutes(self):
        # Energy-pilot skriver sin sensor hvert halvandet minut. To
        # skrivninger i samme fem minutter er én plan for bekræftelserne.
        from varmeopt.__main__ import _five_minutes

        self.assertEqual(
            _five_minutes("2026-12-07T16:05:26.1+00:00"),
            _five_minutes("2026-12-07T16:08:47.9+00:00"),
        )
        self.assertNotEqual(
            _five_minutes("2026-12-07T16:08:47+00:00"),
            _five_minutes("2026-12-07T16:10:02+00:00"),
        )
        self.assertIsNone(_five_minutes(None))

    def test_predbats_status_is_only_shown_when_predbat_is_the_plan(self):
        self.states["predbat.status"] = State("predbat.status", "Demand", {}, None)

        self.assertEqual(self.read()["predbat_status"], "Demand")
        self.assertIsNone(self.read(plan_source="energy_pilot")["predbat_status"])

    def test_a_failing_comparison_does_not_take_the_price_with_it(self):
        from unittest import mock

        with mock.patch.object(Plan, "from_energy_pilot", side_effect=ValueError("prøve")):
            prices = self.read()

        self.assertIsNone(prices["plan_compare"])
        self.assertAlmostEqual(prices["price_now"].kr_per_kwh, 4.0, places=3)

    def test_an_old_energy_pilot_sensor_is_no_plan(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        ep = self.states["sensor.energipilot"]
        self.states["sensor.energipilot"] = State(ep.entity_id, ep.state, ep.attributes, old, old)

        self.assertEqual(self.read(plan_source="energy_pilot"), {})

    def test_a_missing_energy_pilot_plan_means_no_price(self):
        # Valgt som kilde, men ikke til at læse: ingen pris, og vagten
        # styrer ikke - ikke et stille fald tilbage til Predbat.
        prices = self.read(plan_source="energy_pilot", entity_energy_pilot="sensor.findes_ikke")

        self.assertEqual(prices, {})


if __name__ == "__main__":
    unittest.main()
