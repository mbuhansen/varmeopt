"""Hvorfor-kolonnen i planen.

Den siger hvad der gøres og hvorfor, ikke hvad det koster — tallene står i
detaljerne ovenfor. Reglerne er små, men de er dem brugeren læser tabellen
igennem, og de har været forkerte tre gange.
"""

import unittest
from dataclasses import dataclass

from varmeopt.web import _charge_because, _highlight_basis, _now_note, _switch_note


@dataclass
class FakeRow:
    reason: str = "net: import"
    power: str = "net"
    source: str = "varmepumpe"


@dataclass
class FakeDecision:
    charge: bool = False
    charge_kwh: float | None = None
    saving_kr: float | None = None


class BasisTest(unittest.TestCase):
    def test_net_is_set_in_red(self):
        # Den dyre vej: hverken batteri eller sol dækker, og hver kWh købes
        # til fuld importpris. Det skal kunne ses på een gang.
        self.assertIn("#c0392b", _highlight_basis("net · lader op"))

    def test_the_others_are_not(self):
        for text in ("batteri", "eksport · dyreste time", "sol"):
            with self.subTest(text=text):
                self.assertNotIn("#c0392b", _highlight_basis(text))

    def test_the_text_is_escaped(self):
        self.assertNotIn("<b>", _highlight_basis("net <b>x</b>"))


class NowNoteTest(unittest.TestCase):
    def test_it_says_when_nothing_is_being_done(self):
        note = _now_note(FakeDecision(charge=False), None)

        self.assertIn("ingen grund", note)

    def test_charging_says_why_the_dear_hour_is_dear(self):
        # De to grunde fører til samme handling, men er ikke samme historie.
        against_export = _now_note(
            FakeDecision(charge=True),
            FakeRow(power="batteri", reason="eksport: mistet indtjening"),
        )
        against_price = _now_note(FakeDecision(charge=True), FakeRow(power="net"))

        self.assertIn("eksport", against_export)
        self.assertIn("strøm", against_price)
        self.assertNotEqual(against_export, against_price)

    def test_no_price_appears_in_the_column(self):
        note = _now_note(FakeDecision(charge=True, charge_kwh=13.0, saving_kr=1.45), None)

        self.assertNotIn("13", note)
        self.assertNotIn("1.45", note)
        self.assertNotIn("kr", note)


class SwitchNoteTest(unittest.TestCase):
    def test_switching_to_pellets_says_so_not_the_two_prices(self):
        # Her stod "VP 0.84 > pille 0.71" - de tal hører i varmekolonnen ved
        # siden af, ikke i en kolonne der skal skimmes.
        note = _switch_note(FakeRow(power="net", source="pillefyr"))

        self.assertIn("pillefyr", note)
        self.assertNotIn(">", note)
        self.assertNotIn("0.", note)

    def test_the_three_reasons_are_told_apart(self):
        # Eksport er ikke en kilde men en grund - strømmen kommer fra
        # batteriet eller solen - så den læses af begrundelsen.
        notes = {
            "net": _switch_note(FakeRow(power="net", source="pillefyr")),
            "eksport": _switch_note(
                FakeRow(
                    power="batteri",
                    reason="eksport: mistet indtjening",
                    source="pillefyr",
                )
            ),
            "batteri": _switch_note(
                FakeRow(power="batteri", reason="batteri: frit", source="pillefyr")
            ),
        }

        self.assertEqual(len(set(notes.values())), 3)
        self.assertIn("VP er for dyr", notes["net"])
        self.assertIn("sælges", notes["eksport"])
        self.assertIn("batteriet", notes["batteri"])

    def test_switching_back_says_the_pump_took_over(self):
        note = _switch_note(FakeRow(power="net", source="varmepumpe"))

        self.assertIn("varmepumpen", note)


class ChargeBecauseTest(unittest.TestCase):
    def test_without_a_target_it_does_not_invent_one(self):
        self.assertIn("dyrere varme", _charge_because(None))



class PlanTableTest(unittest.TestCase):
    """Tabellen viser Predbats egen række ved siden af vores pris.

    Uden ladetilstanden og tilstandsordet kan man ikke se *hvorfor* kilden er
    som den er - at der står hold charge ved 16 % - uden at gå over i
    Predbats egen tabel og finde den samme halvtime.
    """

    def html(self, rows):
        import asyncio

        from varmeopt.web import WebUI

        ui = WebUI(lambda: {"projection": rows, "decision": None}, lambda: None)
        return asyncio.run(ui.plan(None)).text

    def row(self, **over):
        from varmeopt.planner import Projection

        values = dict(
            minutes=0,
            electricity=1.85,
            reason="net: afladning er slået fra",
            power="net",
            import_price=1.85,
            export_price=1.09,
            heat_price=0.58,
            state="holdchrg",
            soc_percent=16.0,
        )
        values.update(over)
        return Projection(**values)

    def test_the_plan_shows_the_plans_state_and_the_charge_level(self):
        # Kolonnen hed «Predbat» indtil 0.109.0; planen kan nu også komme
        # fra Energy-pilot, og ordet i den er stadig planens eget.
        html = self.html([self.row()])

        self.assertIn("<th>SOC</th>", html)
        self.assertIn("<th>Plan</th>", html)
        self.assertIn("holdchrg", html)
        self.assertIn("16 %", html)

    def test_the_outdoor_temperature_stands_between_heat_and_source(self):
        html = self.html([self.row(outdoor_temp=-3.25)])

        self.assertIn("<th>Varme</th><th>Ude</th><th>Kilde</th>", html)
        self.assertIn(">-3.2 °<", html)
        self.assertLess(html.index("0.58"), html.index("-3.2 °"))
        self.assertLess(html.index("-3.2 °"), html.index("varmepumpe</td>"))

    def test_without_a_temperature_the_cell_is_a_dash(self):
        html = self.html([self.row(outdoor_temp=None)])

        self.assertIn('<td class="raw">—</td><td style="color:', html)

    def test_a_charging_slot_just_says_lad_op(self):
        # Kort, som Predbats egen plan. Hvorfor der lades, står på
        # målrækken; her står bare at der bliver ladet.
        html = self.html([self.row(charging=True)])

        self.assertIn("lad op", html)

    def test_it_says_lad_op_even_on_the_row_we_stand_in(self):
        html = self.html([self.row(charging=True, minutes=0)])

        self.assertIn("lad op", html)
        self.assertNotIn("afventer", html)

    def test_the_why_column_names_the_source(self):
        # "net" sættes i rødt af _highlight_basis, så ordet står i sit
        # eget element - men det står der, og det kommer fra kildefeltet.
        html = self.html([self.row()])

        self.assertIn(">net</span> ·", html)

    def test_a_plain_row_says_the_source_and_nothing_else(self):
        # Ét ord. Begrundelsen kan være en anden - strømmen kommer fra
        # batteriet og er dyr fordi den skal købes tilbage - men den hører
        # i fejlsøgningsfilen. Kolonnen skal kunne skimmes.
        html = self.html([
            self.row(),
            self.row(
                minutes=30,
                power="batteri",
                reason="købes tilbage",
                state="demand",
                soc_percent=30.0,
            ),
        ])

        self.assertIn('<td class="why">batteri</td>', html)
        self.assertNotIn("købes tilbage", html)

    def test_a_row_without_a_plan_state_leaves_a_dash(self):
        html = self.html([self.row(state="", soc_percent=None)])

        self.assertIn('<td class="raw">—</td><td class="raw">—</td>', html)


class ChargeButtonTest(unittest.TestCase):
    """Knappen øverst til højre på plan-siden: lad op nu, eller stop."""

    class Post:
        method = "POST"

        def __init__(self, action):
            self.action = action

        async def post(self):
            return {"action": self.action}

    def setUp(self):
        from varmeopt.charge import ChargePlan

        self.charge = ChargePlan()
        self.pressed = []

    def ui(self):
        from varmeopt.web import WebUI

        def on_charge(start):
            self.pressed.append(start)
            if start:
                import time

                return self.charge.start_manual(time.time(), 60, 12.0)
            return "stoppet"

        return WebUI(
            lambda: {"projection": [], "decision": None},
            lambda: None,
            charge_plan=lambda: self.charge,
            on_charge=on_charge,
        )

    def html(self, request=None):
        import asyncio

        return asyncio.run(self.ui().plan(request)).text

    def test_the_page_has_a_start_button(self):
        html = self.html()

        self.assertIn('class="head"', html)
        self.assertIn('value="start">Lad op nu</button>', html)
        self.assertIn('method="post" action="./plan"', html)

    def test_pressing_it_starts_a_charge_and_turns_into_stop(self):
        html = self.html(self.Post("start"))

        self.assertEqual(self.pressed, [True])
        self.assertIn('value="stop">Stop opladning</button>', html)
        self.assertIn("opladning startet", html)

    def test_stop_is_passed_on(self):
        self.html(self.Post("stop"))

        self.assertEqual(self.pressed, [False])

    def test_a_failing_press_is_shown_on_the_page_not_as_a_500(self):
        import asyncio

        from varmeopt.web import WebUI

        def boom(_start):
            raise TypeError("noget gik galt")

        ui = WebUI(
            lambda: {"projection": [], "decision": None},
            lambda: None,
            charge_plan=lambda: self.charge,
            on_charge=boom,
        )
        with self.assertLogs("varmeopt", level="ERROR"):
            html = asyncio.run(ui.plan(self.Post("start"))).text

        self.assertIn("knappen fejlede: TypeError: noget gik galt", html)
        self.assertIn("test_web_why.py", html)

    def test_without_a_callback_there_is_no_button(self):
        import asyncio

        from varmeopt.web import WebUI

        ui = WebUI(lambda: {"projection": [], "decision": None}, lambda: None)

        self.assertNotIn("Lad op nu", asyncio.run(ui.plan(None)).text)


class UsagePageTest(unittest.TestCase):
    """Forbrugsfanen: hvad der er gået ud af lageret, og hvad huset trækker."""

    def html(self, model, status=None, counter=None):
        import asyncio

        from varmeopt.web import WebUI

        ui = WebUI(
            lambda: status or {},
            lambda: None,
            house_load=lambda: model,
            usage=None if counter is None else (lambda: counter),
        )
        return asyncio.run(ui.usage(None)).text

    def model(self):
        from varmeopt.houseload import HouseLoad

        load = HouseLoad()
        start = 1_757_000_000.0
        for step in range(8):
            load.history.append(
                (start + step * 1800.0, 2.0 + step * 0.1, 5.0, step == 3)
            )
        for outdoor, kw in ((-2, 6.0), (2, 5.0), (6, 4.0), (10, 3.0)):
            load.curve.learn(float(outdoor), kw)
        return load

    def test_the_measured_chart_is_drawn(self):
        html = self.html(self.model(), {"house_load_kw": 2.4})

        self.assertIn("Målt over tid", html)

    def test_the_temperature_chart_is_gone(self):
        # Kortet «forbrug mod udetemperatur» er taget af siden med vilje.
        # Kurven bruges stadig - planlæggeren spørger den hvert minut - men
        # den besvarede ikke det spørgsmål man står med på forbrugssiden.
        html = self.html(self.model(), {"house_load_kw": 2.4})

        self.assertNotIn("Mod udetemperatur", html)

    def test_a_modelled_window_is_drawn_open(self):
        # Et vindue hvor spaen kørte, skal kunne kendes fra et der er målt
        # rent - ellers ser et skøn ud som en måling.
        html = self.html(self.model())

        self.assertIn('fill="none" stroke="', html)

    def test_it_says_so_when_there_is_nothing_to_draw_yet(self):
        from varmeopt.houseload import HouseLoad

        html = self.html(HouseLoad())

        self.assertIn("For få målinger endnu", html)
        self.assertIn("Ingen døgn talt op endnu", html)


class BalanceCardTest(unittest.TestCase):
    """Effektbalancen siger hvor husets tal kommer fra."""

    def section(self, **over):
        from varmeopt.demand import Balance, Load
        from varmeopt.web import _balance_section

        load = Load(**over.pop("load", {}))
        status = over.pop("status", {})
        return _balance_section(Balance(load=load, **over), None, status)

    def test_the_meter_is_named_when_it_answers(self):
        html = self.section(load={"flow": 45.0, "ret": 30.0, "litres_per_hour": 300.0})

        self.assertIn("flowmåleren", html)

    def test_the_store_is_named_when_it_stands_in(self):
        # Under målerens bund træder lageret til, og det skal kunne ses -
        # de to er ikke lige sikre.
        html = self.section(
            load={"litres_per_hour": 0.0, "fallback_kw": 2.4},
            status={"house_load_kw": 2.4, "house_load": "målt 2,40 kW over 30 min"},
        )

        self.assertIn("lagerets energiændring", html)
        self.assertIn("2.40 kW", html)

    def test_the_bias_against_the_meter_is_shown_when_it_is_known(self):
        html = self.section(status={"house_load_bias": 0.18})

        self.assertIn("+0.18 kW", html)


class VesselCardTest(unittest.TestCase):
    """Brugsvand og spa: begge beholdere siger om de varmer lige nu."""

    FULL = {
        "vvb_top": 55.4, "vvb_bottom": 48.1, "spa_temp": 37.2,
        "spa_target": 38.0, "dhw_active": True, "spa_heating": False,
    }

    def labels(self, status):
        import re
        from varmeopt.web import _vessel_section
        return [k for k, _ in re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>",
                                         _vessel_section(status))]

    def value(self, status, label):
        import re
        from varmeopt.web import _vessel_section
        pairs = dict(re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>",
                                _vessel_section(status)))
        return re.sub("<[^>]+>", "", pairs[label])

    def test_both_vessels_say_whether_they_are_heating(self):
        self.assertEqual(self.value(self.FULL, "VVB varmer"), "ja")
        self.assertEqual(self.value(self.FULL, "Spa varmer"), "nej")

    def test_the_flag_sits_with_the_vessel_it_belongs_to(self):
        # Ikke nederst i en samlet klump - man læser beholderen, ikke listen.
        labels = self.labels(self.FULL)

        self.assertEqual(labels.index("VVB varmer"), labels.index("VVB bund") + 1)
        self.assertEqual(labels.index("Spa varmer"), labels.index("Spa mål") + 1)

    def test_a_vessel_that_does_not_answer_gets_no_row(self):
        without = dict(self.FULL)
        del without["dhw_active"]

        self.assertNotIn("VVB varmer", self.labels(without))
        self.assertIn("Spa varmer", self.labels(without))

    def test_a_flag_alone_is_not_worth_a_card(self):
        # Før talte flagene med i tomhedstjekket, så et enkelt spa-flag
        # kunne holde et ellers tomt kort i live.
        from varmeopt.web import _vessel_section

        self.assertEqual(_vessel_section({"spa_heating": True}), "")
        self.assertEqual(_vessel_section({"dhw_active": False}), "")


class ChargeCardTest(unittest.TestCase):
    """Kortet på lagersiden: hvorfor den vil lade op."""

    def card(self, **over):
        from varmeopt.planner import Decision
        from varmeopt.web import _charge_card

        fields = dict(
            source="varmepumpe",
            heat_price=0.42,
            pellet_price=0.706,
            charge=True,
            charge_kwh=21.3,
            saving_kr=12.40,
            window_starts_in=210,
            window_minutes=300,
            charge_state="lader 21,3 kWh op nu",
            dhw_need_kwh=6.0,
            dhw_have_kwh=0.0,
            dhw_short_kwh=21.3,
            space_need_kwh=5.2,
            space_have_kwh=13.3,
            space_short_kwh=0.0,
        )
        fields.update(over)
        return _charge_card({"decision": Decision(**fields)}, dhw_temp=55.0)

    def test_it_says_what_the_charge_is_for(self):
        card = self.card()

        self.assertIn("Varmt vand og spa", card)
        self.assertIn("skal bruge 6.0 kWh", card)
        self.assertIn("lageret har 0.0 over 55°", card)
        self.assertIn("mangler 21.3", card)

    def test_what_is_covered_says_so_instead_of_a_number(self):
        # Rumvarmen er dækket: 5,2 kWh mod 13,3 i lageret.
        self.assertIn("dækket", self.card())

    def test_the_window_is_a_clock_not_a_countdown(self):
        # «om 210 min» skal regnes; «kl. 17:30» kan læses.
        card = self.card()

        self.assertIn("Strømmen bliver dyr", card)
        self.assertIn("fra kl. ", card)
        self.assertNotIn("210 min", card)

    def test_the_clock_counts_from_the_half_hour(self):
        # Planens minutter tæller fra halvtimens start. Kl. 16:17 er 60
        # minutter frem rækken kl. 17:00 - her stod der «17:17».
        from datetime import datetime
        from unittest import mock

        from varmeopt.web import _clock

        at = datetime(2026, 9, 15, 16, 17, 40).timestamp()

        self.assertEqual(_clock(60, now=at), "17:00")
        with mock.patch("time.time", return_value=at):
            card = self.card(window_starts_in=60, window_minutes=180)
        self.assertIn("fra kl. 17:00", card)
        self.assertIn("dyrest kl. 19:00", card)

    def test_a_deadline_on_the_clock_does_not_claim_the_price_rises(self):
        # Fristen kan komme fra uret i stedet for fra prisrækken. Så er
        # "strømmen bliver dyr kl. 17" en påstand ingen har efterprøvet -
        # tidspunktet kommer fra at der bades om aftenen.
        card = self.card(deadline_on_the_clock=True)

        self.assertIn("Lageret skal være fyldt", card)
        self.assertNotIn("Strømmen bliver dyr", card)
        self.assertIn("dyrest kl. ", card)

    def test_it_also_answers_when_it_does_not_charge(self):
        card = self.card(
            charge=False,
            charge_kwh=None,
            saving_kr=None,
            charge_state="lageret rækker - der er ikke noget at lade op til",
            dhw_have_kwh=9.4,
            dhw_short_kwh=0.0,
        )

        self.assertIn("lageret rækker", card)
        self.assertNotIn("Værd at hente", card)

    def test_without_an_answer_there_is_no_card(self):
        # Før planlæggeren har svaret én gang, er der ingenting at vise -
        # og et tomt kort er værre end intet kort.
        self.assertEqual(self.card(charge_state=""), "")


if __name__ == "__main__":
    unittest.main()


class UsageChartTest(unittest.TestCase):
    """Dagskortet og savtakken over fire døgn."""

    @staticmethod
    def counter(days=4, until=1440):
        from datetime import datetime, timedelta, timezone

        from varmeopt.usage import Usage

        tz = timezone(timedelta(hours=2))
        u = Usage()
        for day in range(17 - days, 17):
            for minute in range(0, until if day == 16 else 1440, 5):
                now = datetime(2026, 9, day, minute // 60, minute % 60,
                               tzinfo=tz).timestamp()
                hour = minute // 60
                u.observe(
                    now,
                    1.2,
                    7.5 if hour in (7, 20) else None,
                    6.0 if 12 <= hour < 17 else None,
                )
        return u

    def test_today_shows_the_three_and_yesterday_beside_them(self):
        from varmeopt.web import _today_card

        html = _today_card(self.counter())

        for word in ("Rumvarme", "Varmt vand", "Spa", "i går"):
            self.assertIn(word, html)

    def test_yesterday_is_left_out_when_there_is_no_yesterday(self):
        # Første døgn efter en ny installation. Et "i går 0.0" ville ligne en
        # dag hvor der ikke blev brugt varme.
        from varmeopt.web import _today_card

        html = _today_card(self.counter(days=1))

        self.assertNotIn("i går", html)

    def test_the_chart_draws_one_band_per_day_with_three_layers(self):
        from varmeopt.web import _usage_chart

        html = _usage_chart(self.counter())

        self.assertEqual(html.count("<polygon"), 12, "fire døgn a tre lag")
        for label in ("13/9", "14/9", "15/9", "16/9"):
            self.assertIn(label, html)

    def test_the_curve_resets_at_midnight(self):
        # Savtakken er hele pointen: hver dag begynder ved nul igen. Uden det
        # er det en sum over fire døgn og ikke fire døgn ved siden af
        # hinanden.
        import re

        from varmeopt.web import _usage_chart

        html = _usage_chart(self.counter())
        lines = re.findall(r'<polyline fill="none"[^>]*points="([^"]+)"', html)
        starts = [float(line.split()[0].split(",")[1]) for line in lines]
        ends = [float(line.split()[-1].split(",")[1]) for line in lines]

        self.assertEqual(len(lines), 4)
        # y vokser nedad i SVG: dagens start er lavt nede, slutningen højt oppe.
        for first, last in zip(starts, ends):
            self.assertGreater(first, last, "kurven skal stige gennem døgnet")
        for first in starts[1:]:
            self.assertAlmostEqual(first, starts[0], delta=1.0, msg="hver dag fra nul")

    def test_a_day_without_measurements_is_left_out_not_drawn_as_zero(self):
        from varmeopt.web import _usage_chart

        html = _usage_chart(self.counter(days=2))

        self.assertEqual(html.count("<polygon"), 6)
        self.assertNotIn("13/9", html)

    def test_nothing_counted_says_so_instead_of_drawing_an_empty_box(self):
        from varmeopt.usage import Usage
        from varmeopt.web import _today_card, _usage_chart

        self.assertIn("ikke talt et helt døgn", _today_card(Usage()))
        self.assertIn("Ingen døgn talt op", _usage_chart(Usage()))
        self.assertIn("ikke talt et helt døgn", _today_card(None))


class HistoryWindowTest(unittest.TestCase):
    """«Målt over tid» viser de samme fire døgn som forbruget ovenfor.

    To grafer over hinanden læses som det samme spænd. Her stod fjorten døgn
    i den nederste, og en top i den lå så ti dage før den dag man kiggede på.
    """

    @staticmethod
    def history(days, step_hours=6):
        # Ét punkt hver sjette time, ældste først, med stigende forbrug så
        # det kan ses hvilken ende der blev klippet af.
        last = 1_757_000_000.0
        points = []
        count = int(days * 24 / step_hours)
        for index in range(count):
            at = last - (count - 1 - index) * step_hours * 3600
            points.append((at, 1.0 + index * 0.1, 5.0, False))
        return points

    def test_only_the_last_four_days_are_drawn(self):
        from varmeopt.web import _history_chart

        html = _history_chart(self.history(days=12))

        self.assertIn("over 4.0 døgn", html)
        # Fire punkter i døgnet i fire døgn, plus det der ligger præcis på
        # kanten: snittet er «ikke ældre end fire døgn», ikke «yngre end».
        self.assertEqual(html.count("<circle"), 17)

    def test_a_shorter_history_is_drawn_whole(self):
        from varmeopt.web import _history_chart

        html = _history_chart(self.history(days=2))

        # Otte punkter med seks timer imellem spænder 42 timer, ikke 48.
        self.assertIn("over 1.8 døgn", html)
        self.assertEqual(html.count("<circle"), 8)

    def test_the_window_follows_the_newest_measurement_not_the_clock(self):
        # Stod add-on'en stille en uge, er de sidste fire døgn med målinger
        # stadig det man vil se. En tom graf ville ligne at der ikke blev målt.
        from varmeopt.web import _history_chart

        gammel = [(at - 30 * 86400, kw, o, m) for at, kw, o, m in self.history(days=6)]
        html = _history_chart(gammel)

        self.assertIn("over 4.0 døgn", html)
        self.assertEqual(html.count("<circle"), 17)

    def test_two_points_left_after_clipping_still_draw(self):
        from varmeopt.web import _history_chart

        html = _history_chart(self.history(days=10, step_hours=48))

        self.assertIn("<svg", html)


class RulesCardTest(unittest.TestCase):
    """Regelkortet over plantabellen: prik ud for den regel der gælder."""

    SETTINGS = {
        "store_full_by_hour": 17,
        "dhw_temp": 55,
        "min_runtime_minutes": 15,
        "min_saving_kr": 1.0,
        "low_min_saving_kr": 0.4,
        "confirm_plans": 2,
        "max_delivered_share": 2.0,
    }

    def html(self, decision, charge=None, rows=True):
        import asyncio

        from varmeopt.charge import ChargePlan
        from varmeopt.planner import Projection
        from varmeopt.web import WebUI

        projection = (
            [
                Projection(
                    minutes=0,
                    electricity=1.54,
                    reason="net, lader op",
                    power="net",
                    import_price=1.54,
                    export_price=1.0,
                    heat_price=0.49,
                    state="chrg",
                    soc_percent=40.0,
                )
            ]
            if rows
            else []
        )
        charge = charge or ChargePlan()
        status = {
            "projection": projection,
            "decision": decision,
            "charge_rules": self.SETTINGS,
        }
        ui = WebUI(lambda: status, lambda: None, charge_plan=lambda: charge, on_charge=lambda s: "")
        return asyncio.run(ui.plan(None)).text

    @staticmethod
    def decision(**over):
        from varmeopt.planner import Decision

        values = dict(source="varmepumpe", heat_price=0.49, pellet_price=0.71)
        values.update(over)
        return Decision(**values)

    @staticmethod
    def marked(html):
        import re

        return [
            m.group(1)
            for m in re.finditer(r'<div class="rule on"><span class="dot">.</span>([^<]*)', html)
        ]

    def test_the_card_stands_above_the_plan_table(self):
        html = self.html(self.decision())

        self.assertIn("Reglerne", html)
        self.assertLess(html.index("Reglerne"), html.index('<table class="plan">'))

    def test_charging_for_hot_water_from_the_grid(self):
        html = self.html(
            self.decision(
                charge=True, charge_kwh=3.6, saving_kr=1.2, window_minutes=330,
                rule="charge_now", dhw_short_kwh=1.6, space_short_kwh=0.0,
            )
        )
        marked = self.marked(html)

        self.assertIn("Varmt vand over 55°", marked)
        self.assertIn("Kun fra nettet, når Predbat lader", marked)
        self.assertNotIn("Rumvarme i det dyre stræk", marked)
        self.assertIn("1.6 kWh mangler", html)

    def test_a_saving_under_the_floor(self):
        marked = self.marked(self.html(self.decision(rule="saving_small")))

        self.assertEqual(marked, ["Gevinst under 1.00 kr"])

    def test_the_deadline_on_the_clock(self):
        marked = self.marked(self.html(self.decision(deadline_on_the_clock=True)))

        self.assertIn("Lageret fyldt kl. 17:00", marked)

    def test_the_last_end_is_said(self):
        import time

        from varmeopt.charge import ChargePlan

        charge = ChargePlan()
        charge.last_end = {"at": time.time(), "code": "battery", "why": "Predbat tager nu strømmen af batteriet"}
        html = self.html(self.decision(), charge)

        self.assertIn("Seneste opladning sluttede kl.", html)
        self.assertIn("Predbat tager nu strømmen af batteriet", html)
        self.assertIn("Stopper, hvis Predbat tager af batteriet (2 planer)", self.marked(html))

    def test_a_running_block_is_not_contradicted_by_the_plans_no(self):
        # Gennemgangen: «Gevinst under 1 kr» og «Kører» stod markeret samtidig.
        from varmeopt.charge import ChargePlan

        charge = ChargePlan()
        charge.rule = "running"
        html = self.html(self.decision(rule="saving_small"), charge)
        marked = self.marked(html)

        self.assertIn("Kører, til lageret har målet", marked)
        self.assertNotIn("Gevinst under 1.00 kr", marked)
        self.assertIn("planen siger nu", html)

    def test_a_block_that_refuses_does_not_mark_the_grid_rule(self):
        from varmeopt.charge import ChargePlan

        charge = ChargePlan()
        charge.rule = "covered"
        marked = self.marked(self.html(self.decision(rule="charge_now"), charge))

        self.assertNotIn("Kun fra nettet, når Predbat lader", marked)
        self.assertIn("Allerede ladet op mod strækket — højst én blok til", marked)

    def test_an_old_last_end_does_not_mark_its_rule(self):
        import time

        from varmeopt.charge import ChargePlan

        charge = ChargePlan()
        charge.last_end = {"at": time.time() - 3 * 86400, "code": "battery", "why": "batteriet"}
        html = self.html(self.decision(), charge)

        self.assertNotIn("Stopper, hvis Predbat tager af batteriet (2 planer)", self.marked(html))
        self.assertIn("Seneste opladning sluttede", html)

    def test_a_half_hour_deadline_and_none_at_all(self):
        self.SETTINGS = dict(self.SETTINGS, store_full_by_hour=16.5)
        self.assertIn("Lageret fyldt kl. 16:30", self.html(self.decision()))

        self.SETTINGS = dict(self.SETTINGS, store_full_by_hour=-1)
        html = self.html(self.decision())
        self.assertIn("Ingen fast frist på uret", html)
        self.assertNotIn("kl. -1", html)

    def test_a_whole_number_setting_given_as_a_float(self):
        self.SETTINGS = dict(self.SETTINGS, confirm_plans=2.0)
        self.assertIn("Bekræftes af 2 Predbat-beregninger", self.html(self.decision()))

    def test_it_is_there_without_a_plan_too(self):
        self.assertIn("Reglerne", self.html(self.decision(rule="no_dear"), rows=False))


    def test_a_low_charge_shows_its_own_floor(self):
        html = self.html(self.decision(rule="saving_small", low=True))
        self.assertIn("Gevinst under 0.40 kr", self.marked(html))
        self.assertIn("Lavt, ved varmekurvens fremløb (lad op lav)", self.marked(html))

    def test_the_low_quota_has_its_own_line(self):
        from varmeopt.charge import ChargePlan

        charge = ChargePlan()
        charge.rule = "covered_low"
        html = self.html(self.decision(rule="charge_now"), charge=charge)
        self.assertIn(
            "Allerede ladet lavt op mod strækket — én lav pr. stræk", self.marked(html)
        )
        self.assertNotIn("Kun fra nettet, når Predbat lader", self.marked(html))

class BannerClockTest(unittest.TestCase):
    """Banneret fik et minuttal behandlet som tidsstempel: en anden ``_when``
    længere nede skyggede for den der tager minutter."""

    def test_the_banner_names_a_clock_time(self):
        from varmeopt.planner import Decision
        from varmeopt.web import _decision_banner, _when

        d = Decision(
            source="varmepumpe", heat_price=0.49, pellet_price=0.71,
            charge=True, charge_kwh=3.6, saving_kr=1.2, window_minutes=120,
        )

        self.assertTrue(_when(120).startswith("kl. "))
        self.assertIn("kr at hente mod kl. ", _decision_banner(d))


class LogbookDownloadTest(unittest.TestCase):
    """Hele logbogen kan hentes fra System-fanen - debug-filen har kun et døgn."""

    def ui(self, book):
        from varmeopt.web import WebUI

        return WebUI(lambda: {}, lambda: None, logbook=lambda: book)

    def fetch(self, book):
        import asyncio

        return asyncio.run(self.ui(book).logbook_file(None))

    def test_the_whole_file_comes_back_as_an_attachment(self):
        import tempfile
        from pathlib import Path

        from varmeopt.logbook import Logbook

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "logbook.jsonl"
            # Med planen og æøå - debug-filen skærer «frem» fra, det må den her ikke.
            text = (
                '{"t": 1, "så": {"frem": {"behov_kw": [1.0]}, "kilde": "varmepumpe"}}\n'
                '{"t": 2, "så": {}, "skete": {"kilde_min": {"pillefyr": 30.0}}}\n'
            )
            path.write_bytes(text.encode("utf-8"))

            response = self.fetch(Logbook(path))

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, text.encode("utf-8"))
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertIn("varmeopt-logbog-", response.headers["Content-Disposition"])

    def test_no_file_yet_is_a_404_not_a_500(self):
        import tempfile
        from pathlib import Path

        from varmeopt.logbook import Logbook

        with tempfile.TemporaryDirectory() as tmp:
            response = self.fetch(Logbook(Path(tmp) / "logbook.jsonl"))

        self.assertEqual(response.status, 404)

    def test_without_a_path_it_is_a_404(self):
        from varmeopt.logbook import Logbook

        self.assertEqual(self.fetch(Logbook(None)).status, 404)
        self.assertEqual(self.fetch(None).status, 404)

    def test_the_system_page_has_the_button(self):
        import asyncio

        from types import SimpleNamespace

        request = SimpleNamespace(method="GET", query={})
        html = asyncio.run(self.ui(None).system(request)).text

        self.assertIn('action="./logbook.jsonl"', html)
        self.assertIn("Hent logbogen", html)
