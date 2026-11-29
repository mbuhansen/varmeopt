import time
import unittest

from varmeopt.planner import Decision, Planner, minutes_until_hour, source_now
from varmeopt.prices import Grid, Plan

PELLET = 0.706


def plan(*rates):
    """En plan hvor batteriet er bundet, så importprisen gælder direkte."""
    rows = [
        {"state": "holdchrg", "import_rate": rate, "export_rate": 50} for rate in rates
    ]
    return Plan.from_predbat({"raw": {"rows": rows}})


def planner(**over):
    values = dict(
        pellet_price=PELLET,
        hysteresis=0.05,
        wear_kr_per_kwh=0.15,
        min_charge_kwh=4.0,
        charge_kw=16.0,
    )
    values.update(over)
    return Planner(**values)


class SourceTest(unittest.TestCase):
    def test_the_heat_pump_wins_when_it_is_cheaper(self):
        source, why = source_now(0.30, PELLET, 0.05)

        self.assertEqual(source, "varmepumpe")
        self.assertIn("≤", why)

    def test_the_boiler_wins_when_the_pump_is_dearer(self):
        source, _ = source_now(1.20, PELLET, 0.05)

        self.assertEqual(source, "pillefyr")

    def test_a_close_race_goes_to_the_heat_pump(self):
        source, why = source_now(PELLET + 0.02, PELLET, 0.05)

        self.assertEqual(source, "varmepumpe")
        self.assertIn("tæt", why)

    def test_the_pellet_price_is_shown_rounded_down(self):
        # 29. november: «VP 0.76, pille 0.76» mens varmepumpen lå over
        # pillefyrets 0,7559. Rundet ned er forskellen til at se.
        source, why = source_now(0.7604, 0.7559, 0.05, current="pillefyr")

        self.assertEqual(source, "pillefyr")
        self.assertIn("VP 0.76, pille 0.75", why)
        _, why = source_now(0.74, 0.7559, 0.05)
        self.assertIn("≤ pille 0.75", why)
        _, why = source_now(0.90, 0.71, 0.05)
        self.assertIn("pille 0.71", why)

    def test_a_close_race_stays_on_the_running_source(self):
        # 29. oktober kl. 18:00: VP 0,74 mod pille 0,71. Pillefyret kørte, og
        # varmepumpen var tre øre dyrere - den må ikke vinde båndet.
        source, why = source_now(0.738, PELLET, 0.05, current="pillefyr")

        self.assertEqual(source, "pillefyr")
        self.assertIn("bliver på pillefyr", why)

        source, _ = source_now(PELLET + 0.02, PELLET, 0.05, current="varmepumpe")
        self.assertEqual(source, "varmepumpe")

    def test_the_heat_pump_takes_over_again_at_the_pellet_price(self):
        # 3. november: VP 0,68 mod pille 0,71 fra kl. 22, og projektionen blev
        # på pillefyret natten igennem, fordi båndet krævede VP under 0,656.
        # Strøm købes på nettet; piller skal hentes hos forhandleren.
        source, why = source_now(PELLET - 0.01, PELLET, 0.05, current="pillefyr")
        self.assertEqual(source, "varmepumpe")
        self.assertIn("≤", why)

        source, _ = source_now(PELLET, PELLET, 0.05, current="pillefyr")
        self.assertEqual(source, "varmepumpe")

        source, _ = source_now(PELLET + 0.01, PELLET, 0.05, current="pillefyr")
        self.assertEqual(source, "pillefyr")

    def test_outside_the_band_the_running_source_does_not_matter(self):
        source, _ = source_now(PELLET - 0.06, PELLET, 0.05, current="pillefyr")
        self.assertEqual(source, "varmepumpe")

        source, _ = source_now(PELLET + 0.06, PELLET, 0.05, current="varmepumpe")
        self.assertEqual(source, "pillefyr")

    def test_without_a_cop_we_assume_the_heat_pump(self):
        source, why = source_now(None, PELLET, 0.05)

        self.assertEqual(source, "varmepumpe")
        self.assertIn("ingen COP", why)


class CheapestHeatTest(unittest.TestCase):
    def test_the_boiler_caps_the_price(self):
        # Uanset hvor dyr strømmen bliver, betaler man aldrig mere end pille.
        self.assertAlmostEqual(planner().cheapest_heat(20.0, 4.0), PELLET, places=9)

    def test_the_pump_wins_when_it_is_cheaper(self):
        # 1,20/4 = 0,30 i strøm, plus 0,15 i slitage. Varmepumpevarme
        # koster mere end elprisen alene siger.
        self.assertAlmostEqual(planner().cheapest_heat(1.20, 4.0), 0.45, places=9)

    def test_wear_belongs_to_the_pump_and_not_to_the_boiler(self):
        # Pillefyret bærer ikke tallet - der er brændslet og
        # virkningsgraden hele historien.
        self.assertAlmostEqual(planner().cheapest_heat(20.0, 4.0), PELLET, places=9)

    def test_wear_can_decide_the_source(self):
        # 2,50/4 = 0,625 i ren strøm: klart under pillefyrets 0,706, og så
        # havde varmepumpen vundet. Med slitagen er varmen 0,775, og så er
        # pillefyret billigst. Det er hele pointen i at flytte tallet - de
        # to regnestykker gav før to forskellige svar.
        p = planner()

        self.assertLess(p.heat_price(2.50, 4.0) - 0.15, PELLET - p.hysteresis)
        self.assertGreater(p.heat_price(2.50, 4.0), PELLET + p.hysteresis)

        self.assertEqual(p.decide(plan(250), cop_now=4.0).source, "pillefyr")

    def test_no_cop_falls_back_to_the_boiler(self):
        self.assertAlmostEqual(planner().cheapest_heat(1.20, None), PELLET, places=9)


class CloseRaceTest(unittest.TestCase):
    """Salget den 29. oktober: eksportprisen faldt fra 4,08 til 3,44 og 3,14.

    Ved COP 5,86 blev det VP 0,85, 0,74, 0,69 og 0,61 mod pille 0,71. 0,74
    ligger i båndet over pillefyret, og dér skal pillefyret blive stående.
    0,69 er under pillefyrets pris, og så tager varmepumpen over igen - båndet
    giver ikke pillefyret et forspring nedad (3. november).
    """

    RATES = (408.3, 344.3, 313.5, 266.5)
    COP = 5.86

    def test_the_projection_stays_on_the_boiler_through_the_band(self):
        rows = planner().project(plan(*self.RATES), self.COP, current_source="pillefyr")

        self.assertEqual(
            [row.source for row in rows],
            ["pillefyr", "pillefyr", "varmepumpe", "varmepumpe"],
        )

    def test_the_projection_carries_the_row_before(self):
        # Ingen kendt kilde nu: første række er klart pillefyr, og så skal
        # båndet arve den - ikke falde til varmepumpen.
        rows = planner().project(plan(*self.RATES), self.COP)

        self.assertEqual(rows[1].source, "pillefyr")

    def test_the_decision_keeps_the_source_the_guard_holds(self):
        p = planner()

        held = p.decide(plan(344.3), cop_now=self.COP, current_source="pillefyr")
        fresh = p.decide(plan(344.3), cop_now=self.COP)

        self.assertEqual(held.source, "pillefyr")
        self.assertEqual(fresh.source, "varmepumpe")


class DecideTest(unittest.TestCase):
    def test_no_plan_still_gives_a_source(self):
        # Predbat kan være nede. Styringen skal stadig kunne vælge.
        decision = planner().decide(plan=None, cop_now=4.0)

        self.assertEqual(decision.source, "varmepumpe")
        self.assertFalse(decision.charge)

    def test_flat_prices_give_nothing_to_gain(self):
        decision = planner().decide(plan(100, 100, 100), cop_now=4.0, headroom_kwh=20)

        self.assertFalse(decision.charge)
        self.assertIn("intet at hente", decision.reason)

    def test_a_margin_inside_the_noise_is_not_worth_moving_heat_for(self):
        # 1,00 -> 1,16 kr/kWh strøm ved COP 4 er 0,04 kr/kWh varme. Det er
        # under hysteresen: de to halvtimer er ikke til at skelne med de tal
        # vi har, og så sættes 20 kWh ikke i bevægelse på forskellen.
        decision = planner().decide(plan(100, 116), cop_now=4.0, headroom_kwh=20)

        self.assertFalse(decision.charge)
        self.assertIn("for tæt", decision.reason)

    def test_a_margin_above_the_noise_still_charges(self):
        # 0,06 kr/kWh varme er over snittet, og så lades der.
        decision = planner().decide(plan(100, 125), cop_now=4.0, headroom_kwh=20)

        self.assertTrue(decision.charge)

    def test_a_dearer_hour_ahead_is_worth_charging_for(self):
        # 0,40 kr nu mod 2,40 senere ved COP 4: 0,10 mod 0,60 pr. kWh varme.
        decision = planner().decide(plan(40, 240), cop_now=4.0, headroom_kwh=20)

        self.assertTrue(decision.charge)
        self.assertEqual(decision.window_minutes, 30)
        self.assertGreater(decision.saving_kr, 0)

    def test_the_boiler_caps_what_is_worth_avoiding(self):
        # To absurde elpriser senere. Begge ligger over pillevarmen, så begge
        # klemmes til den - og så er der præcis lige meget at spare.
        høj = planner().decide(plan(40, 4000), cop_now=4.0, headroom_kwh=20)
        højere = planner().decide(plan(40, 8000), cop_now=4.0, headroom_kwh=20)

        self.assertAlmostEqual(høj.saving_kr, højere.saving_kr, places=9)

    def test_below_the_cap_a_dearer_hour_is_worth_more(self):
        # Under loftet slår prisen stadig igennem. Loftet ligger nu ved
        # 0,706 - 0,15 = 0,556 kr/kWh varme, altså 2,22 kr/kWh strøm ved
        # COP 4; begge rækker her er under.
        mild = planner().decide(plan(40, 180), cop_now=4.0, headroom_kwh=20)
        værre = planner().decide(plan(40, 210), cop_now=4.0, headroom_kwh=20)

        self.assertGreater(værre.saving_kr, mild.saving_kr)

    def test_moving_pump_heat_in_time_costs_no_extra_wear(self):
        # 0,40 -> 0,80 kr/kWh strøm ved COP 4. Slitagen er den samme om
        # pumpen kører nu eller om en halv time - den samme kWh går
        # igennem den samme maskine - så de 0,10 kr er en ægte gevinst.
        #
        # Før blev slitagen trukket fra her *og* talt i varmeprisen, og så
        # blev det til -0,05 og ingen opladning.
        decision = planner(wear_kr_per_kwh=0.15).decide(
            plan(40, 80), cop_now=4.0, headroom_kwh=20
        )

        self.assertTrue(decision.charge)

    def test_but_displacing_pellet_heat_does_pay_the_wear(self):
        # Her er den senere varme pillefyrets, og så står slitagen
        # tilbage i marginen: 0,706 - (0,40/4 + 0,15) = 0,456, ikke 0,606.
        decision = planner(wear_kr_per_kwh=0.15).decide(
            plan(40, 300), cop_now=4.0, cop_later=4.0, headroom_kwh=20, demand_kw=None
        )

        self.assertTrue(decision.charge)
        self.assertAlmostEqual(decision.saving_kr / decision.charge_kwh, 0.456, places=6)

    def test_solar_gets_its_share_first(self):
        # 20 kWh plads, men solen venter med 18. Så er der 2 tilbage, og det
        # er under minimumstrækket.
        decision = planner().decide(
            plan(40, 240), cop_now=4.0, headroom_kwh=20, solar_expected_kwh=18.0
        )

        self.assertFalse(decision.charge)
        self.assertIn("under minimumstrækket", decision.reason)

    def test_a_full_store_cannot_be_charged(self):
        decision = planner().decide(plan(40, 240), cop_now=4.0, headroom_kwh=0.0)

        self.assertFalse(decision.charge)

    def test_the_charge_rate_limits_a_short_window(self):
        # 16 kW i en halv time er 8 kWh, uanset at der er 40 kWh plads.
        decision = planner().decide(plan(40, 240), cop_now=4.0, headroom_kwh=40)

        self.assertAlmostEqual(decision.charge_kwh, 8.0, places=9)

    def test_a_worse_cop_later_makes_charging_more_attractive(self):
        # Samme priser, men COP falder til aften: så er der mere at hente.
        same = planner().decide(plan(40, 100), cop_now=4.0, cop_later=4.0, headroom_kwh=20)
        worse = planner().decide(plan(40, 100), cop_now=4.0, cop_later=2.5, headroom_kwh=20)

        self.assertTrue(worse.charge)
        self.assertGreater(worse.saving_kr, same.saving_kr)

    def test_the_reason_says_what_was_decided(self):
        decision = planner().decide(plan(40, 240), cop_now=4.0, headroom_kwh=20)

        self.assertIn("lad", decision.reason)
        self.assertIn("spar", decision.reason)
        self.assertIn("kWh", decision.charging_note)


class ChargingSlotsTest(unittest.TestCase):
    """«Lad op» ud for blokkens egne halvtimer.

    Her stod et gæt: de N billigste halvtimer inden toppen, rekonstrueret af
    mængden og pumpens ydelse. Nu lægger ``charge.py`` blokken, og tabellen
    tegner den - så det den viser, er den plan der faktisk køres.
    """

    RATES = [90, 90, 90, 90, 35, 35, 35, 35, 90, 155, 155, 155]

    def marked(self, window):
        rows = planner().project(
            plan(*self.RATES), cop_now=4.5, target_minutes=270, charge_window=window
        )
        return [r.minutes for r in rows if r.charging]

    def test_the_blocks_own_half_hours_are_marked(self):
        # Blokken ligger 120-210 minutter frem: tre halvtimer.
        self.assertEqual(self.marked((120, 210)), [120, 150, 180])

    def test_a_block_that_starts_now_marks_the_row_we_stand_in(self):
        self.assertIn(0, self.marked((0, 45)))

    def test_each_row_carries_its_own_outdoor_temperature(self):
        rows = planner().project(plan(90, 90, 90), cop_now=4.5, outdoor_at=lambda m: -m / 30)

        self.assertEqual([r.outdoor_temp for r in rows], [0.0, -1.0, -2.0])

    def test_without_a_lookup_the_rows_have_no_temperature(self):
        rows = planner().project(plan(90, 90), cop_now=4.5)

        self.assertEqual([r.outdoor_temp for r in rows], [None, None])

    def test_no_block_marks_nothing(self):
        self.assertEqual(self.marked(None), [])
        self.assertEqual(self.marked((120, 120)), [])


class WaitingStillHasAnIntentTest(unittest.TestCase):
    def test_a_waiting_decision_still_says_how_much(self):
        # Før stod vent-grenen før mængden blev regnet, og så var
        # hensigten ukendt mens den ventede - så planen kunne ikke tegne
        # "lad op" på netop de halvtimer den ventede på.
        d = planner().decide(
            plan(90, 30, 30, 300), cop_now=4.0, headroom_kwh=8.0, stored_kwh=0.0
        )

        self.assertFalse(d.charge)
        self.assertIn("venter", d.reason)
        self.assertIsNotNone(d.planned_kwh)
        self.assertGreater(d.planned_kwh, 0)


class ExportWindowTest(unittest.TestCase):
    """Hele det dyre vindue skal dækkes, ikke kun toppen.

    Formålet med at lade op i forvejen er at holde varmepumpen ude af
    eksportvinduet: kører den mens der sælges til 1,57 kr/kWh, er det tabt
    indtjening. Og koden har ingen «kør ikke»-udgang - kildevalget kan kun
    vælge mellem varmepumpe og pillefyr, og ved 1,57 vinder varmepumpen. Den
    eneste vej udenom er et lager der rækker hele vinduet igennem.
    """

    # Billigt nu, 1,20 i to halvtimer, så 1,57 i fire. Det dyre begynder
    # altså 60 minutter frem og varer tre timer.
    RATES = (37, 37, 120, 120, 157, 157, 157, 157, 37)

    def window(self):
        p = planner()
        pl = plan(*self.RATES)
        vp_now = p.heat_price(0.37, 4.5)
        return p._dear_window(pl, vp_now, 4.5, None)

    def test_it_begins_where_it_gets_dear_not_where_it_is_dearest(self):
        # Her stod ``best_when`` - den dyreste halvtime - som startpunkt, og
        # så blev spændet to timer i stedet for tre. Lageret blev ladet til
        # to, tømt fra den første dyre time, og løb tørt midt i den
        # dyreste eksport. Så starter UVR'en pumpen selv.
        starts, span = self.window()

        self.assertEqual(starts, 60)
        self.assertEqual(span, 180)

    def test_a_single_cheap_half_hour_does_not_split_the_window(self):
        # Huset trækker videre af lageret i den billige halvtime, så
        # vinduet er ét vindue.
        p = planner()
        pl = plan(37, 157, 157, 37, 157, 157, 37)
        vp_now = p.heat_price(0.37, 4.5)

        starts, span = p._dear_window(pl, vp_now, 4.5, None)

        self.assertEqual(starts, 30)
        self.assertEqual(span, 150)

    def test_the_amount_is_sized_to_the_whole_window(self):
        # Tre timers vindue ved 2 kW husforbrug er 6 kWh fortrængt varme -
        # ikke de 4 to timer ville give.
        d = planner().decide(
            plan(*self.RATES),
            cop_now=4.5,
            cop_later=4.5,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

        self.assertTrue(d.charge, d.reason)
        self.assertGreaterEqual(d.charge_kwh, 6.0)


class SolarRoomTest(unittest.TestCase):
    """Solen og varmepumpen konkurrerer kun om pladsen under 60 grader."""

    def test_solar_that_fits_above_the_ceiling_blocks_nothing(self):
        # Solfangeren kan presse til 90 hvor pumpen stopper ved 60, så der er
        # 20 kWh plads derover. Den forventede sol kan ligge der, og en billig
        # formiddag behøver derfor ikke stå tom.
        d = planner().decide(
            plan(40, 240),
            cop_now=4.0,
            headroom_kwh=20,
            peak_headroom_kwh=40,
            solar_expected_kwh=18.0,
            stored_kwh=0.0,
        )

        self.assertTrue(d.charge, d.reason)

    def test_solar_that_does_not_fit_still_gets_its_share_first(self):
        # Er der kun 2 kWh plads over pumpens loft, kan solen ikke lægges
        # derover, og så skal den have sin plads under det.
        d = planner().decide(
            plan(40, 240),
            cop_now=4.0,
            headroom_kwh=20,
            peak_headroom_kwh=22,
            solar_expected_kwh=19.0,
            stored_kwh=0.0,
        )

        self.assertFalse(d.charge)
        self.assertIn("under minimumstrækket", d.reason)


class SavingTest(unittest.TestCase):
    def test_the_saving_follows_what_is_actually_charged(self):
        # Behovet er større end pladsen. Så kan gevinsten kun gælde det der
        # kommer i tanken - her stod behovet, og det lovede en besparelse på
        # varme der aldrig blev lavet.
        d = planner().decide(
            plan(40, 240, 240, 240),
            cop_now=4.0,
            headroom_kwh=6.0,
            demand_kw=10.0,
            stored_kwh=0.0,
        )

        self.assertTrue(d.charge, d.reason)
        margin = 0.706 - (0.40 / 4.0 + 0.15)
        self.assertAlmostEqual(d.saving_kr, margin * d.charge_kwh, places=6)

    def test_the_promise_carries_the_two_prices_it_is_made_of(self):
        # Regnskabet måler begge priser bagefter. Uden de forudsagte ved
        # siden af kan det ikke ses hvilken side der ramte ved siden af.
        d = planner().decide(
            plan(40, 240, 240, 240),
            cop_now=4.0,
            headroom_kwh=6.0,
            demand_kw=10.0,
            stored_kwh=0.0,
        )

        self.assertTrue(d.charge, d.reason)
        self.assertAlmostEqual(d.expected_paid, 0.40 / 4.0 + 0.15, places=6)
        self.assertAlmostEqual(d.expected_alt, 0.706, places=6)
        self.assertAlmostEqual(
            d.saving_kr, (d.expected_alt - d.expected_paid) * d.charge_kwh, places=6
        )


class SixthOfSeptemberTest(unittest.TestCase):
    """Dagen hvor den ikke ladede op, og brugeren måtte gøre det selv.

    Strømmen var billig fra 10 til 17 og dyr om aftenen - så dyr at der blev
    eksporteret til 1,57 kr/kWh. Varmen kostede 0,23 kr/kWh om formiddagen mod
    0,50 om aftenen. Planlæggeren sagde «der bruges 1,3 kWh mens det er dyrt,
    og lageret har 13,3 - intet at lade op til».

    De 13,3 kWh var varme over 30 grader. Der stod nul over 50, og aftenen er
    delvis varmt vand.
    """

    def buffer(self, a, b):
        from varmeopt.tank import Buffer, Tank

        return Buffer(
            (Tank("A", 500.0, *a), Tank("B", 500.0, *b)),
            reference=30.0,
            ceiling=60.0,
            peak_ceiling=90.0,
        )

    def decide(self, buf, dhw_kwh, rates=(36, 37, 37, 37, 37, 37, 157, 157, 157)):
        # 0,37 kr/kWh formiddagen igennem mod 1,57 om aftenen, COP 4,47 som
        # den var. Der er timer at lade i inden prisen stiger - det var der
        # også den 6. september.
        return planner().decide(
            plan(*rates),
            cop_now=4.47,
            cop_later=4.47,
            headroom_kwh=buf.headroom_kwh,
            peak_headroom_kwh=buf.peak_headroom_kwh,
            stored_kwh=buf.stored_kwh,
            hot_kwh=buf.usable_kwh(55.0),
            dhw_kwh_over=lambda start_min, hours: dhw_kwh,
            dhw_input_for=lambda kwh: buf.energy_to_reach(kwh, 55.0),
            demand_kw=0.37,
        )

    def test_the_morning_tanks_could_not_make_hot_water(self):
        # Det er hele sagen: 13,3 kWh der kan varme et gulv, og ingenting der
        # kan lave et bad.
        morning = self.buffer((45.0, 45.0, 43.0), (47.0, 39.0, 31.0))

        self.assertAlmostEqual(morning.stored_kwh, 13.4, delta=0.2)
        self.assertEqual(morning.usable_kwh(55.0), 0.0)

    def test_and_so_it_charges(self):
        morning = self.buffer((45.0, 45.0, 43.0), (47.0, 39.0, 31.0))

        d = self.decide(morning, dhw_kwh=6.0)

        self.assertTrue(d.charge, d.reason)
        self.assertIn("til varmt vand", d.reason)
        # Og mængden skal være den der faktisk giver 6 kWh over 55 grader.
        # 6 kWh ind hæver lageret fem grader og efterlader nul deroppe; det
        # rigtige tal er hele pladsen.
        self.assertGreater(d.charge_kwh, 15.0)

    def test_it_says_so_when_it_cannot_cover_the_window(self):
        # Bliver det dyrt om en halv time, er der kun tid til 8 kWh. Så
        # dækker opladningen ikke vinduet, og det skal stå der frem for at
        # mængden bare bliver kappet.
        morning = self.buffer((45.0, 45.0, 43.0), (47.0, 39.0, 31.0))

        d = self.decide(morning, dhw_kwh=6.0, rates=(37, 157, 157, 157))

        self.assertTrue(d.charge, d.reason)
        self.assertIn("dækker ikke vinduet", d.reason)

    def test_after_the_charge_the_tanks_are_simply_full(self):
        # Brugerens egen opladning kl. 15 gav 33,7 kWh i lageret, hvoraf
        # 5,0 er varme nok til beholderen - og så er der ikke mere plads.
        afternoon = self.buffer((62.0, 63.0, 62.0), (57.0, 56.0, 56.0))

        self.assertAlmostEqual(afternoon.stored_kwh, 33.7, delta=0.2)
        self.assertAlmostEqual(afternoon.usable_kwh(55.0), 5.0, delta=0.2)

        d = self.decide(afternoon, dhw_kwh=4.0)

        self.assertFalse(d.charge, d.reason)

    def test_a_hot_tank_with_room_left_still_says_no(self):
        # Tank A er varm nok til aftenens bad, tank B er kold og har masser af
        # plads. Der er altså plads at lade i - og alligevel ingen grund,
        # fordi behovet er dækket. Det er selve testen af opdelingen.
        covered = self.buffer((60.0, 60.0, 60.0), (35.0, 33.0, 31.0))

        self.assertGreater(covered.headroom_kwh, 10.0)
        self.assertAlmostEqual(covered.usable_kwh(55.0), 2.9, delta=0.2)

        d = self.decide(covered, dhw_kwh=2.0)

        self.assertFalse(d.charge, d.reason)
        self.assertIn("intet at lade op til", d.reason)

    def test_without_a_profile_it_falls_back_to_the_house_alone(self):
        # Er døgnprofilen ikke lært endnu, er nul det eneste ærlige tal for
        # varmtvandet - og så opfører den sig som før.
        morning = self.buffer((45.0, 45.0, 43.0), (47.0, 39.0, 31.0))

        d = self.decide(morning, dhw_kwh=None)

        self.assertFalse(d.charge)


class DecisionShapeTest(unittest.TestCase):
    def test_a_plain_decision_reads_sensibly(self):
        decision = Decision(source="pillefyr", heat_price=1.0, pellet_price=PELLET)

        self.assertEqual(decision.charging_note, "lad ikke op")


if __name__ == "__main__":
    unittest.main()


class WaitForTheCheapestTest(unittest.TestCase):
    """Prisen falder før den stiger. Så er nu ikke tidspunktet."""

    def setUp(self):
        # 1,00 -> 0,30 -> 0,30 -> 3,00 kr/kWh. COP 3 hele vejen.
        self.plan = plan(100, 30, 30, 300)
        self.planner = planner()

    def test_it_waits_for_the_cheap_slot_instead_of_charging_now(self):
        # Én halvtimes opladning, så den billige halvtime kan bære den. Med
        # 24 kWh (tre halvtimer) er der kun plads fra nu, og så har blokken
        # altid ladet nu - planlæggerens «venter» var kun tekst.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=8.0
        )

        self.assertFalse(d.charge)
        self.assertIn("venter", d.reason)

    def test_and_charges_once_the_cheap_slot_is_the_one_it_stands_in(self):
        # Samme række set et kvarter senere: nu *er* 0,30 den billigste.
        d = self.planner.decide(
            plan(30, 30, 300), cop_now=3.0, cop_later=3.0, headroom_kwh=24.0
        )

        self.assertTrue(d.charge)

    def test_a_cheaper_slot_too_late_to_use_is_not_worth_waiting_for(self):
        # Når den billige halvtime først kommer lige inden toppen, er der
        # ikke tid til mindstetrækket, og så er den uden værdi.
        d = planner(charge_kw=2.0).decide(
            plan(100, 30, 300), cop_now=3.0, cop_later=3.0, headroom_kwh=24.0
        )

        self.assertNotIn("venter", d.reason)


class SavingIsWhatGetsDisplacedTest(unittest.TestCase):
    """Gevinsten gælder den fortrængte varme, ikke hele lagerpladsen."""

    def setUp(self):
        # Een dyr halvtime forude. Huset bruger 3 kW.
        self.plan = plan(30, 300, 30)
        self.planner = planner()

    def test_the_saving_counts_only_the_dear_half_hour(self):
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0, demand_kw=12.0
        )

        self.assertTrue(d.charge)
        # 12 kW i en halv time er 6 kWh fortrængt - ikke de 24 der er plads
        # til. Marginen er den samme; det er gangefaktoren der var forkert.
        self.assertAlmostEqual(d.charge_kwh, 6.0, places=9)
        self.assertAlmostEqual(d.saving_kr, 0.456 * 6, places=6)

    def test_two_dear_half_hours_displace_twice_as_much(self):
        # 8 kW, så begge mængder holder sig under de 8 kWh der er tid til at
        # lade inden det bliver dyrt - ellers måler testen loftet og ikke
        # fortrængningen.
        one = self.planner.decide(
            plan(30, 300, 30), cop_now=3.0, cop_later=3.0,
            headroom_kwh=24.0, demand_kw=8.0,
        )
        two = self.planner.decide(
            plan(30, 300, 300, 30), cop_now=3.0, cop_later=3.0,
            headroom_kwh=24.0, demand_kw=8.0,
        )

        self.assertAlmostEqual(two.saving_kr, 2 * one.saving_kr, places=6)

    def test_a_store_that_covers_the_dear_hours_is_not_charged(self):
        # 3 kW gennem to dyre halvtimer er 3 kWh varme, og lageret har 5. Den
        # varme er lavet og betalt, og den bliver brugt først - der er
        # ingenting at lade op til.
        d = self.planner.decide(
            plan(30, 300, 300, 30), cop_now=3.0, cop_later=3.0,
            headroom_kwh=24.0, stored_kwh=5.0, demand_kw=3.0,
        )

        self.assertFalse(d.charge)
        self.assertIn("intet at lade op til", d.reason)

    def test_only_what_the_store_is_short_of_is_charged(self):
        # 6 kW gennem to dyre halvtimer er 6 kWh, og lageret har 1: der
        # mangler 5. Der lades de 5 - hverken de 8 der er tid til, eller
        # mindstetrækket på 4 - og gevinsten gælder de samme 5.
        d = self.planner.decide(
            plan(30, 300, 300, 30), cop_now=3.0, cop_later=3.0,
            headroom_kwh=24.0, stored_kwh=1.0, demand_kw=6.0,
        )

        self.assertTrue(d.charge)
        self.assertAlmostEqual(d.charge_kwh, 5.0, places=9)
        self.assertAlmostEqual(d.saving_kr, 0.456 * 5, places=6)

    def test_a_shortfall_under_one_minimum_draw_is_left_to_the_uvr(self):
        # Samme to halvtimer ved 3 kW: der bruges 3 kWh, lageret har 1, og så
        # mangler der 2 - mindre end mindstetrækket på 4.
        #
        # Her stod der før en opladning på 4 kWh. Gulvet løftede behovet op
        # til et minimumstræk, og det er ikke en opladning, det er en start:
        # den 12. september blev det til et kvarter kl. 00:56 og et kl.
        # 10:19, begge på strøm fra batteriet. Varmeopt planlægger store
        # opladninger inden en dyr periode; resten starter UVR'en selv efter
        # behov.
        d = self.planner.decide(
            plan(30, 300, 300, 30), cop_now=3.0, cop_later=3.0,
            headroom_kwh=24.0, stored_kwh=1.0, demand_kw=3.0,
        )

        self.assertFalse(d.charge)
        self.assertIsNone(d.planned_kwh)
        self.assertIn("UVR'en tager det selv", d.reason)
        self.assertIn("2.0 kWh", d.reason)

    def test_a_shortfall_of_exactly_one_minimum_draw_is_charged(self):
        # Grænsen skal gå ét sted, og den går her: mangler der præcis
        # mindstetrækket, er det en opladning der kan køres ud i ét.
        # 5 kW gennem to dyre halvtimer er 5 kWh, og lageret har 1.
        d = self.planner.decide(
            plan(30, 300, 300, 30), cop_now=3.0, cop_later=3.0,
            headroom_kwh=24.0, stored_kwh=1.0, demand_kw=5.0,
        )

        self.assertTrue(d.charge)
        self.assertAlmostEqual(d.charge_kwh, 4.0, places=9)

    def test_without_a_demand_it_says_so_by_not_pretending(self):
        # Uden et behov kan spørgsmålet ikke besvares. Så står det gamle
        # tal - men det er nu det eneste tilfælde, ikke reglen.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0, demand_kw=None
        )

        self.assertTrue(d.charge)
        self.assertGreater(d.saving_kr, 0.0)



class ChargeCopTest(unittest.TestCase):
    """Opladningen kører 56 grader, ikke rumvarmens setpunkt."""

    def setUp(self):
        # 1,00 nu, 3,00 om en halv time. COP 4,8 ved rumvarmens setpunkt,
        # 4,2 ved ladetemperaturen - tabellens egne tal ved 13 grader ude.
        self.plan = plan(100, 300, 300, 30)
        self.planner = planner()

    def decide(self, **over):
        values = dict(cop_now=4.8, cop_later=4.8, headroom_kwh=24.0)
        values.update(over)
        return self.planner.decide(self.plan, **values)

    def test_the_margin_is_measured_against_the_charge_price(self):
        # Uden lade-COP'en regnes nu-benet på 4,8: 1,00/4,8 + 0,15 = 0,358.
        # Med den på 4,2: 1,00/4,2 + 0,15 = 0,388. Marginen er tre øre
        # mindre, og det er de tre øre der findes.
        loose = self.decide()
        honest = self.decide(charge_cop_at=lambda m: 4.2)

        self.assertLess(honest.saving_kr, loose.saving_kr)

    def test_the_source_choice_keeps_the_room_temperature(self):
        # Kildevalget handler om den varme huset vil have *nu*, ved kurvens
        # setpunkt. Den må ladetemperaturen ikke røre.
        loose = self.decide()
        honest = self.decide(charge_cop_at=lambda m: 4.2)

        self.assertEqual(honest.heat_price, loose.heat_price)
        self.assertEqual(honest.source, loose.source)

    def test_without_a_charge_cop_nothing_changes(self):
        blind = self.decide(charge_cop_at=lambda m: None)
        old = self.decide()

        self.assertAlmostEqual(blind.saving_kr, old.saving_kr, places=9)


class DemandTest(unittest.TestCase):
    """Behovet i vinduet regnes af kurven, ikke af ét minut ganget op."""

    def setUp(self):
        # Een dyr halvtime forude, så der er et stræk at regne over.
        self.plan = plan(30, 300, 300, 30)
        self.planner = planner()

    def decide(self, **over):
        values = dict(
            cop_now=3.0, cop_later=3.0, headroom_kwh=24.0,
            stored_kwh=0.0, hot_kwh=0.0, demand_kw=0.69,
        )
        values.update(over)
        return self.planner.decide(self.plan, **values)

    def test_the_window_is_read_from_the_curve_and_not_the_meter(self):
        # Flowmåleren stod på 0,69 kW kl. 01:53 mens den indlærte kurve
        # lå på 1,34. Det er kurven der skal gange op over timerne.
        meter = self.decide()
        curve = self.decide(demand_kw_at=lambda m: 1.34)

        self.assertGreater(curve.space_need_kwh, meter.space_need_kwh)
        self.assertAlmostEqual(
            curve.space_need_kwh / meter.space_need_kwh, 1.34 / 0.69, places=6
        )

    def test_a_single_unanswered_half_hour_does_not_empty_the_answer(self):
        # ``None`` betyder «kan ikke besvares», og så bliver mængden til
        # hele lagerpladsen. Ét hul i udsigten må ikke gøre det.
        holes = self.decide(demand_kw_at=lambda m: None if m == 30 else 1.34)

        self.assertIsNotNone(holes.space_need_kwh)
        self.assertGreater(holes.space_need_kwh, 0)

    def test_without_a_curve_the_meter_still_answers(self):
        blind = self.decide(demand_kw_at=lambda m: None)
        meter = self.decide()

        self.assertAlmostEqual(blind.space_need_kwh, meter.space_need_kwh, places=9)

    def test_the_curve_is_asked_over_the_stretch_not_from_now(self):
        asked = []

        def curve(minutes):
            asked.append(minutes)
            return 1.34

        self.decide(demand_kw_at=curve)

        # Strækket begynder 30 min ude - ikke nu.
        self.assertTrue(asked)
        self.assertGreaterEqual(min(asked), 30)


class DeadlineTest(unittest.TestCase):
    """Fristen på uret: lageret skal være fyldt kl. 17.

    Prisen kender ikke badetiden. Den ser kun at aftenen er dyrere end nu,
    og den slutning kommer for sent hvis den billigste halvtime ligger lige
    inden - eller lige efter - det tidspunkt tankene skal være fulde.
    """

    def setUp(self):
        # 1,00 nu og de næste to halvtimer, så 0,30 kl. 90 min, og
        # 3,00 kl. 120. COP 3: varmen koster 0,48 nu og 0,25 i den billige.
        self.plan = plan(100, 100, 100, 30, 300)
        self.planner = planner()

    def test_without_a_deadline_it_waits_for_the_cheap_half_hour(self):
        # Den billige halvtime ligger før toppen, og der er tid nok. Så
        # venter den - og det er rigtigt, når uret ikke siger andet.
        # Én halvtimes opladning, så den billige halvtime kan bære den. Med
        # 24 kWh (tre halvtimer) er der kun plads fra nu, og så har blokken
        # altid ladet nu - planlæggerens «venter» var kun tekst.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=8.0
        )

        self.assertFalse(d.charge)
        self.assertIn("venter", d.reason)
        self.assertEqual(d.window_starts_in, 120)

    def test_the_clock_can_be_stricter_than_the_price(self):
        # Skal lageret være fyldt om 90 minutter, er den billige halvtime
        # der ligger *på* fristen uden værdi: varmen når ikke i tankene
        # inden der bades. Så lades der nu.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0,
            deadline_minutes=90,
        )

        self.assertTrue(d.charge)
        self.assertEqual(d.window_starts_in, 90)

    def test_a_deadline_beyond_the_price_changes_nothing(self):
        # Ligger fristen længere ude end det tidspunkt hvor det bliver
        # dyrt, er det stadig prisen der binder.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=8.0,
            deadline_minutes=600,
        )

        self.assertFalse(d.charge)
        self.assertEqual(d.window_starts_in, 120)

    def test_the_sun_does_not_wait_for_a_cheaper_hour(self):
        # Er det solen der bærer huset, er der ikke en billigere time at
        # vente på - tankene skal bare være fulde inden fristen. Det er
        # kun når der lades fra nettet at timen skal være den billigste.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0,
            grid=Grid(pv_power=3000.0),
        )

        self.assertTrue(d.charge)


    def test_the_bath_is_counted_over_the_stretch_even_with_a_deadline(self):
        # Fristen siger hvornår lageret skal være klart, ikke hvor meget der
        # skal i det. Her stod det modsatte fra den 9. september: har uret
        # sat fristen, læses profilen fra fristen. Den 23. september gav det
        # en blok kl. 16 til 0,53 for at dække timer mellem fristen og
        # strækket, som pumpen kunne klare efter behov til 0,48.
        asked = []

        def profile(start_min, hours):
            asked.append((start_min, hours))
            return 5.0

        self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0,
            stored_kwh=0.0, hot_kwh=0.0, demand_kw=3.0,
            dhw_kwh_over=profile, deadline_minutes=90,
        )

        # Vinduet er dyrt fra 120; fristen er 90. Profilen læses fra 120.
        self.assertEqual(asked[0][0], 120)

    def test_without_a_deadline_the_bath_is_counted_over_the_dear_window(self):
        asked = []

        def profile(start_min, hours):
            asked.append((start_min, hours))
            return 5.0

        self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0,
            stored_kwh=0.0, hot_kwh=0.0, demand_kw=3.0,
            dhw_kwh_over=profile,
        )

        self.assertEqual(asked[0][0], 120)


class ClockTest(unittest.TestCase):
    """Begrundelsen skriver klokkeslæt, ikke minutter."""

    def setUp(self):
        self.plan = plan(100, 100, 100, 30, 300)
        self.planner = planner(clock=lambda m: f"kl. {6 + int(m) // 60:02d}:00")

    def test_the_waiting_reason_says_a_clock_time(self):
        # Én halvtimes opladning, så den billige halvtime kan bære den, og
        # søgningen faktisk venter på den.
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=8.0
        )

        self.assertIn("venter", d.reason)
        self.assertIn("kl. ", d.reason)
        self.assertNotIn(" min ", d.reason)

    def test_the_charge_state_says_it_too(self):
        d = self.planner.decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=8.0
        )

        self.assertIn("kl. ", d.charge_state)

    def test_the_thin_margin_reason_says_it_too(self):
        d = self.planner.decide(
            plan(100, 110), cop_now=3.0, cop_later=3.0, headroom_kwh=24.0
        )

        self.assertIn("for tæt", d.reason)
        self.assertIn("kl. ", d.reason)

    def test_without_a_clock_it_falls_back_to_minutes(self):
        d = planner().decide(
            self.plan, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0
        )

        self.assertIn("min", d.reason)


class HorizonTest(unittest.TestCase):
    """Et døgn frem, så næste aften altid er i syne."""

    def test_the_default_horizon_is_a_day(self):
        from varmeopt.planner import DEFAULT_HORIZON_MINUTES

        self.assertEqual(DEFAULT_HORIZON_MINUTES, 24 * 60)
        self.assertEqual(Planner(pellet_price=PELLET).horizon_minutes, 24 * 60)

    def test_a_dear_stretch_beyond_twelve_hours_is_seen_whole(self):
        # Fjorten timer billigt, så fire timer dyrt. Med tolv timers
        # horisont fandtes strækket slet ikke.
        rates = [30] * 28 + [300] * 8
        short = planner(horizon_minutes=12 * 60)
        long = planner(horizon_minutes=24 * 60)
        p = plan(*rates)

        self.assertEqual(short._dear_period(p, 3.0, 3.0), (0, 0))
        starts, span = long._dear_period(p, 3.0, 3.0)
        self.assertEqual(starts, 28 * 30)
        self.assertEqual(span, 8 * 30)

    def test_two_stretches_with_cheap_hours_between_are_not_merged(self):
        # Hultolerancen er en time. To dyre stræk med tre timers billige
        # timer imellem er to stræk - ellers ville en dyr morgen og en dyr
        # aften spærre for hinanden.
        rates = [30] * 2 + [300] * 4 + [30] * 6 + [300] * 4 + [30] * 4
        starts, span = planner()._dear_period(plan(*rates), 3.0, 3.0)

        self.assertEqual(starts, 2 * 30)
        self.assertEqual(span, 4 * 30)


class FallbackStretchTest(unittest.TestCase):
    """Den 15. september: et døgn uden timer hvor pumpen taber til pillefyret.

    Den dyreste varme lå på 0,61 under eksporten kl. 19-21 - under
    pillefyrets 0,656 - så strækket kom fra tilbagefaldet, «dyrere end nu».
    Kl. 11:56 sprang COP'en nu fra 4,95 til 5,48, og halvtimen kl. 12 til 0,78
    blev 0,2 øre dyrere end nu. Fristen faldt til 30 minutter, blokken til
    5,6 kWh, og da den var kørt, var strækket brændt til næste formiddag.
    """

    # Batteri nu, Predbats ladevindue kl. 12-15:30, strøm gemt til salget,
    # eksporten til 2,09 og natten på batteri.
    RATES = (94, 78, 78, 69, 69, 81, 81) + (188,) * 7 + (209,) * 2 + (143,) * 30

    def decide(self):
        return planner().decide(
            plan(*self.RATES),
            cop_now=5.48,
            cop_later=4.5,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_there_is_no_absolute_stretch_that_day(self):
        self.assertEqual(planner()._dear_period(plan(*self.RATES), 5.48, 4.5), (0, 0))

    def test_a_fraction_of_an_ore_does_not_make_the_charging_window_dear(self):
        # Varmen kl. 12 kostede 0,323 mod 0,3215 nu. Uden hysteresen var det
        # dyrt, og fristen blev en halv time.
        p = planner()
        vp_now = p.heat_price(0.94, 5.48)

        starts, _span = p._dear_window(plan(*self.RATES), vp_now, 5.48, 4.5)

        self.assertEqual(starts, 7 * 30)
        self.assertEqual(self.decide().window_starts_in, 7 * 30)

    def test_a_sale_just_above_the_battery_price_is_not_a_stretch(self):
        # Formiddagen den 15. september: to blokke på 3,6 og 3,9 kWh, begge
        # «nu», begge mod et stræk på én halv time. Batteriets strøm prissættes
        # til 0,90 x det næste salg, så salgshalvtimen er altid lidt dyrere -
        # ved COP 4,4 kun 2-3 øre i varme. Uden hysteresen var det et stræk,
        # fristen blev en halv time, og der blev ladet på batteristrøm lige før
        # et salg til næsten samme pris.
        tail = (78, 78, 69, 69, 81, 81) + (188,) * 7 + (209,) * 2 + (143,) * 25
        for when, now, sale, cop in (("08:46", 133, 148, 4.47), ("10:02", 94, 100, 4.4)):
            with self.subTest(when):
                rates = (now, sale, now) + tail
                d = planner().decide(
                    plan(*rates), cop_now=cop, cop_later=cop, headroom_kwh=30.0,
                    stored_kwh=0.0, demand_kw=2.0,
                )

                self.assertNotEqual(d.window_starts_in, 30)
                self.assertEqual(d.dear_starts_in, 9 * 30)

    def test_the_lock_ends_with_the_peak_not_with_the_horizon(self):
        # Strækket «dyrere end nu» rækker til horisontens kant, for natten på
        # batteri er også dyrere end ladevinduet. Det er rigtigt til mængden,
        # men låsen må ikke hænge på det: en halv time på uret brændte hele
        # døgnet. Den slutter med eksporten, halvtime 14-15.
        d = self.decide()

        self.assertEqual(d.dear_ends_in, 16 * 30)
        self.assertGreater(d.dear_starts_in + d.dear_span_minutes, d.dear_ends_in)

    def test_the_stretch_is_measured_against_what_charging_costs(self):
        # Marginen regnes mod opladningens pris (COP 4 ved ladetemperaturen),
        # strækket blev regnet mod rumvarmens pris nu (COP 3). Varmen kl. 2-5
        # koster 0,52 - 12 øre over opladningens 0,40, men under rumvarmens
        # 0,48 + hysteresen. Så var der ingen stræk, intet fortrængt, og svaret
        # blev «intet at lade op til» med 12 øre at hente.
        d = planner().decide(
            # Nu-halvtimen én øre billigere: søgningen tager ellers den seneste
            # af de lige billige, som blokken altid har gjort.
            plan(*((99,) + (100,) * 3 + (148,) * 6 + (100,) * 38)),
            cop_now=3.0,
            cop_later=4.0,
            charge_cop_at=4.0,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

        self.assertTrue(d.charge, d.reason)
        self.assertEqual(d.dear_starts_in, 4 * 30)
        self.assertEqual(d.dear_span_minutes, 6 * 30)

    def test_the_lock_ends_with_the_first_peak_not_the_highest(self):
        # To toppe næsten lige høje: 1,80 om to timer, 1,79 om tretten, med
        # en dal til 0,60 imellem. Vejrudsigtens COP falder 0,1 undervejs, og
        # så er den fjerne top en halv øre dyrere i varme. Låsen fulgte den
        # dyreste og rakte fjorten timer - hen over dalen, hvor der skulle
        # lades op igen.
        rates = (30,) * 4 + (180,) * 2 + (60,) * 20 + (179,) * 2 + (120,) * 40

        d = planner().decide(
            plan(*rates),
            cop_now=4.5,
            cop_later=lambda minutes: 4.5 if minutes < 600 else 4.4,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

        # Og overskriften følger strækket, ikke horisonten. Her stod
        # ``26 * 30`` - den fjerne top - så planen lagde en blok mod toppen om
        # to timer og skrev «at hente om tretten timer» ved siden af.
        self.assertEqual(d.window_minutes, 4 * 30, "toppen ligger i strækket")
        self.assertEqual(d.dear_starts_in, 4 * 30)
        self.assertEqual(d.dear_ends_in, 6 * 30)

    def test_an_absolute_stretch_keeps_its_own_end(self):
        rates = [30] * 2 + [300] * 4 + [30] * 6
        d = planner().decide(
            plan(*rates), cop_now=3.0, cop_later=3.0, headroom_kwh=30.0,
            stored_kwh=0.0, demand_kw=2.0,
        )

        self.assertEqual(d.dear_ends_in, d.dear_starts_in + d.dear_span_minutes)


class BatteryPlateauTest(unittest.TestCase):
    """Batteriets genkøb lægger natten fladt oven på aftenen.

    Den 16. september kl. 11:47 stod der på plan-siden: «Lad 10,6 kWh op nu —
    0,77 kr at hente mod kl. 07:00», mens anlægget lagde varme op til
    aftentoppen kl. 19. Kl. 19 er der eksport til 1,80; kl. 07 er importen
    1,85 - et tal der slet ikke stikker op nogen steder.

    Forklaringen er at batteriets marginalpris er den samme hele vejen fra det
    begynder at aflade til det løber tørt: hver halvtime får «købes tilbage til
    1,85», fordi det er den samme manglende kilowatt-time der bliver købt til
    sidst. Kl. 21 til kl. 07 lå derfor på nøjagtig den samme pris, ti timer i
    træk, og de ti timer er fem øre over aftenens eksport.

    Oven på det flade lå vejrudsigten: 13,4 grader kl. 07 mod 15,5 kl. 19
    gør COP'en en anelse ringere om morgenen. Det afgjorde hele spørgsmålet
    «hvornår er det dyrest» med 0,0008 kr/kWh - to graders udsigt mod et helt
    døgns priser.

    Planen her har den samme form: en billig formiddag, en eksport til 1,78 om
    aftenen, og derefter en flad strækning på 1,90 hvor batteriet er disponeret
    frem til det løber tørt.
    """

    @staticmethod
    def battery_plan():
        rows = []

        def add(count, state, import_rate, export_rate, soc):
            for _ in range(count):
                rows.append(
                    {
                        "state": state,
                        "import_rate": import_rate,
                        "export_rate": export_rate,
                        "soc_percent": soc,
                    }
                )

        add(3, "demand", 153, 72, 25)
        add(2, "chrg", 127, 63, 40)
        add(6, "demand", 150, 80, 65)
        add(4, "frzexp", 270, 150, 80)
        add(4, "exp", 305, 178, 60)
        for soc in (24, 22, 20, 19, 18, 17, 16, 15, 14, 13, 12, 11):
            add(1, "demand", 150, 90, soc)
        # Bunden. Her bliver den kilowatt-time vi bruger i aften, købt igen.
        add(4, "demand", 190, 110, 10)
        add(8, "chrg", 108, 50, 40)
        return Plan.from_predbat({"raw": {"rows": rows}})

    @staticmethod
    def cop(minutes):
        """Det bliver køligere natten igennem, som vejrudsigten den dag."""
        return 4.485 - 0.085 * min(minutes, 1100) / 1100

    def decide(self):
        return planner(horizon_minutes=1440).decide(
            self.battery_plan(),
            cop_now=4.485,
            cop_later=self.cop,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_the_plateau_is_flat_at_the_battery_s_value(self):
        # Siden 0.108.0 er natten ikke længere «købes tilbage til 1,90» i
        # bunden, men batteriets værdi: den billigste import der er tilbage
        # (ladningen til 1,08) plus tabet. Den er stadig flad natten igennem,
        # og nu under aftenens eksport - så plateauet kan slet ikke trække
        # strækket med sig.
        p = self.battery_plan()
        aften = p.marginal(450)
        natten = [p.marginal(m) for m in range(570, 901, 30)]

        self.assertEqual(aften.reason, "eksport")
        self.assertEqual({pris.reason for pris in natten}, {"batteri"})
        self.assertEqual(
            {round(pris.kr_per_kwh, 6) for pris in natten},
            {round(1.08 / p.round_trip, 6)},
        )
        self.assertLess(natten[0].kr_per_kwh, aften.kr_per_kwh)

    def test_an_export_and_a_buy_back_are_not_one_peak(self):
        # Låsen slutter med eksporten kl. 19-21, ikke med plateauet. Uden
        # bruddet på begrundelsen rakte den til kl. 09:30 - hele natten på
        # én blok - fordi de ti flade timer ligger inden for hysteresen af
        # hinanden og af aftenen.
        #
        # Siden 21. september når den slet ikke dertil: ligger der en
        # eksport forude, *er* den strækket, og plateauet kan slet ikke komme
        # med. Samme svar, ad en kortere vej - og ``_peak_end`` bevogtes nu
        # af ``RelativeStretchTest``, hvor der ingen eksport er.
        d = self.decide()

        self.assertEqual(d.dear_starts_in, 450, "eksporten begynder kl. 19")
        self.assertEqual(d.dear_ends_in, 570, "og slutter kl. 21")
        self.assertEqual(d.dear_span_minutes, 120, "strækket *er* de to timer")

    def test_the_peak_named_is_the_one_being_charged_for(self):
        # Her stod plateauets sidste halvtime - den koldeste, ikke den
        # dyreste - og den lå syv timer efter det stræk blokken blev lagt mod.
        d = self.decide()

        self.assertEqual(d.window_minutes, 450)
        self.assertIn("om 450 min", d.reason)
        # Og siden 23. september lades der ikke af batteriet: nu-timen er
        # «demand», så planen venter på Predbats egen ladning fra nettet.
        self.assertIn("fra nettet", d.reason)


class StretchTopTest(unittest.TestCase):
    """Ties brydes hvor elprisen står stille - ikke hvor varmen ligner sig selv.

    Første forsøg brød ties på hysteresen, og den er for løs. Den 16. september
    kl. 12:35 gik strækket fra kl. 15, hvor eksporten er 1,6244, op til kl. 19,
    hvor den er 1,8049. De 18 øre strøm er ved COP 4,4 kun 4 øre i varme - lige
    under hysteresen på 5 - og så rakte reglen hen over springet og skrev
    «dyrest kl. 15:00» på en dag hvor aftenen kl. 19 er det dyre.

    Et spring på 18 øre er ikke to tal der ikke kan skelnes. Det er netop det
    der gør kl. 19 til aftenens dyre time.
    """

    # Nu, så to timer til 1,62, så en time til 1,80, så billigt igen.
    RATES = (110, 110, 162, 162, 162, 162, 180, 180, 90, 90, 90, 90)

    def decide(self):
        return planner().decide(
            plan(*self.RATES),
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_the_step_is_smaller_than_the_hysteresis_in_heat(self):
        # Forudsætningen. Er springet større end hysteresen, siger testen
        # nedenfor ingenting - så ville enhver regel finde kl. 19.
        p = planner()
        lav = p.cheapest_heat(1.62, 4.4)
        høj = p.cheapest_heat(1.80, 4.4)

        self.assertGreater(høj, lav)
        self.assertLess(høj - lav, p.hysteresis)

    def test_the_top_is_the_step_and_not_the_start_of_the_stretch(self):
        d = self.decide()

        self.assertEqual(d.dear_starts_in, 2 * 30, "strækket begynder ved 1,62")
        self.assertEqual(d.window_minutes, 6 * 30, "men toppen er springet til 1,80")

    def test_a_plateau_at_one_price_still_answers_with_its_first_half_hour(self):
        # Og den strammere regel må ikke tage det oprindelige fund med sig:
        # står elprisen stille, er det kun COP'en der skiller halvtimerne, og
        # så er den første svaret. Her falder COP'en hen over de to 1,80-timer.
        d = planner().decide(
            plan(*self.RATES),
            cop_now=4.4,
            cop_later=lambda minutes: 4.4 if minutes < 210 else 4.3,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

        self.assertEqual(d.window_minutes, 6 * 30)


class RisingEveningTest(unittest.TestCase):
    """Et skifte i begrundelsen midt i en stigende aften er ikke to toppe.

    Den 17. september kl. 09:30 stod der på plan-siden «spar 2,16 kr mod
    kl. 16:00», og «hertil» sad på kl. 16. Men kl. 16 er hold charge til 1,07;
    eksporten begynder kl. 19, og toppen ligger kl. 20 til 1,42.

    Hold charge gør halvtimen til «net»: afladning er slået fra, og huset
    køber. Fra kl. 17 er batteriet i stedet værdisat af den eksport der
    kommer - «eksport» - og dér brød ``_peak_end`` toppen, uanset at prisen
    springer 21 øre *opad* hen over skiftet. Låsen regnede blokken for brugt
    kl. 17, før aftenen overhovedet var begyndt, og ``_stretch_top`` fik kun
    kl. 16-16:30 at vælge imellem.

    Bruddet på begrundelsen skal blive - se ``RelativeStretchTest`` - men det
    skal kun gælde når der ikke ligger noget dyrere forude.

    Siden 21. september er svaret her to gange rigtigt: eksporten kl. 19-21
    *er* strækket, så kl. 16 kan slet ikke blive toppen, og inde i eksporten
    er kl. 20 den dyreste halvtime.
    """

    @staticmethod
    def evening_plan():
        rows = []

        def add(count, state, import_rate, export_rate, soc):
            for _ in range(count):
                rows.append(
                    {
                        "state": state,
                        "import_rate": import_rate,
                        "export_rate": export_rate,
                        "soc_percent": soc,
                    }
                )

        add(5, "demand", 139, 73, 10)
        add(8, "chrg", 50, 1, 60)
        # Kl. 16: hold charge, og så er begrundelsen «net».
        add(2, "holdchrg", 107, 47, 99)
        # Kl. 17: eksporten forude værdisætter batteriet - «eksport» til 1,28.
        add(4, "demand", 205, 98, 99)
        # Kl. 19 og kl. 20: selve salget, og toppen.
        add(2, "exp", 256, 139, 96)
        add(2, "exp", 261, 142, 69)
        # Kl. 21 falder det tilbage, og aftenen er forbi.
        add(12, "demand", 107, 30, 20)
        return Plan.from_predbat({"raw": {"rows": rows}})

    def decide(self):
        return planner(horizon_minutes=1440).decide(
            self.evening_plan(),
            cop_now=4.28,
            cop_later=4.28,
            headroom_kwh=30.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_the_reason_really_does_change_where_the_price_climbs(self):
        # Forudsætningen. Skifter begrundelsen ikke kl. 17, siger de to
        # næste ingenting.
        p = self.evening_plan()
        seksten = p.marginal(13 * 30)
        sytten = p.marginal(15 * 30)
        tyve = p.marginal(21 * 30)

        self.assertEqual(seksten.reason, "net")
        self.assertEqual(sytten.reason, "eksport")
        self.assertGreater(sytten.kr_per_kwh, seksten.kr_per_kwh + 0.20)
        self.assertGreater(tyve.kr_per_kwh, sytten.kr_per_kwh)

    def test_the_top_is_the_evening_and_not_the_half_hour_before_it(self):
        d = self.decide()

        self.assertEqual(d.dear_starts_in, 19 * 30, "strækket er eksporten kl. 19")
        self.assertEqual(d.window_minutes, 21 * 30, "og toppen i den ligger kl. 20")

    def test_the_lock_covers_the_evening_it_was_charged_for(self):
        # Låsen slutter når salget er forbi kl. 21 - ikke kl. 17, hvor
        # aftenen knap er begyndt.
        d = self.decide()

        self.assertEqual(d.dear_ends_in, 23 * 30)


class ExportStretchTest(unittest.TestCase):
    """Ligger der en eksport forude, er det den der regnes imod.

    Det er der pengene tjenes: hver kilowatt-time varmepumpen bruger mens der
    eksporteres, er en kilowatt-time der ikke blev solgt, og tabet er hele
    eksportprisen - ikke en forskel op til pillefyret.

    Natten til den 21. september kl. 03:00 viste hvad alternativet koster.
    Batteriet lå på 75 % med hold charge ned til 48 %, så det måtte stadig
    aflade, og nu-prisen blev derfor *selv* en eksportpris: batteriet blev
    værdisat mod salget kl. 08. Morgeneksporten lå kun et par øre over den -
    under hysteresen - så med «dyrt = dyrere end lige nu» faldt morgenen helt
    ud af strækket, der i stedet hoppede frem til eftermiddagen. Spærren så
    med rette et nyt stræk og lagde en blok mere kl. 03:10, midt om natten,
    til den eksport den lige havde ladet op til.

    Planen her har samme form: nu er værdisat mod salget, salget ligger i
    række 7-10, og der ligger en dyrere ikke-eksport-strækning bagefter.
    """

    @staticmethod
    def plan_rows(export_state="exp"):
        rows = []

        def add(count, state, import_rate, export_rate, soc):
            for _ in range(count):
                rows.append(
                    {
                        "state": state,
                        "import_rate": import_rate,
                        "export_rate": export_rate,
                        "soc_percent": soc,
                    }
                )

        # Nu: batteriet leverer, og det værdisættes mod salget forude.
        add(1, "demand", 94, 39, 75)
        # Natten er billig net-strøm under hold charge.
        add(6, "holdchrg", 40, 12, 70)
        # Kl. 07-09: salget. Det er her pengene er.
        add(4, export_state, 103, 103, 60)
        # Og bagefter en dyrere strækning der *ikke* er et salg.
        add(10, "holdchrg", 160, 60, 40)
        add(12, "holdchrg", 40, 12, 40)
        return rows

    def plan(self, export_state="exp"):
        return Plan.from_predbat({"raw": {"rows": self.plan_rows(export_state)}})

    def decide(self, export_state="exp"):
        return planner(horizon_minutes=1440).decide(
            self.plan(export_state),
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_the_sale_is_barely_dearer_than_now(self):
        # Forudsætningen, og hele grunden til at det gik galt: nu er selv
        # værdisat mod salget, så de to ligger tæt. Er springet stort, siger
        # testen nedenfor ingenting - så ville enhver regel finde salget.
        p = planner()
        plan = self.plan()
        nu = p.cheapest_heat(plan.marginal(0).kr_per_kwh, 4.4)
        salg = p.cheapest_heat(plan.marginal(7 * 30).kr_per_kwh, 4.4)
        senere = p.cheapest_heat(plan.marginal(11 * 30).kr_per_kwh, 4.4)

        self.assertEqual(plan.marginal(0).reason, "eksport")
        self.assertLess(salg - nu, p.hysteresis, "salget er ikke «dyrere end nu»")
        self.assertGreater(senere - nu, p.hysteresis, "men den senere top er")

    def test_the_export_is_the_stretch_and_not_the_later_peak(self):
        d = self.decide()

        self.assertEqual(d.dear_starts_in, 7 * 30, "salget begynder i række 7")
        self.assertEqual(d.dear_span_minutes, 4 * 30, "og varer fire halvtimer")
        self.assertEqual(d.dear_ends_in, 11 * 30, "spærren dækker hele salget")

    def test_a_frozen_export_is_not_a_sale(self):
        # «frzexp» tømmer ikke batteriet ud på nettet, så der er ingen
        # indtægt at give afkald på. Samme regel som prissætningen følger.
        d = self.decide(export_state="frzexp")

        self.assertNotEqual(d.dear_starts_in, 7 * 30)

    def test_the_store_must_be_full_before_the_sale_begins(self):
        # Og når der *er* noget at hente ved at lade op - her er nu billig
        # net-strøm i stedet - er fristen salgets begyndelse.
        rows = self.plan_rows()
        rows[0] = {
            "state": "holdchrg",
            "import_rate": 40,
            "export_rate": 12,
            "soc_percent": 75,
        }
        d = planner(horizon_minutes=1440).decide(
            Plan.from_predbat({"raw": {"rows": rows}}),
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

        self.assertEqual(d.dear_starts_in, 7 * 30)
        self.assertEqual(d.window_starts_in, 7 * 30, "fyldt inden der sælges")


class RelativeStretchTest(unittest.TestCase):
    """Uden en eksport gælder det relative stræk - og ``_peak_end`` med det.

    Toppen må ikke brydes hvor prisens begrundelse skifter, hvis prisen
    stadig stiger bagved. Her går planen fra «net, lader op» til «net» midt i
    en stigning: hold charge afløser ladningen, og ordet skifter, mens prisen
    går 1,07 -> 1,28 -> 1,42.

    Det er formen fra den 17. september, hvor 0.70.1 svarede med den
    halvtime *før* stigningen. Dengang lå der en eksport i planen, og siden
    den 21. september ville den derfor blive taget af eksportreglen i stedet
    - så reglen her skal bevogtes et sted hvor der ingen eksport er, eller
    den er ikke bevogtet.
    """

    @staticmethod
    def rising_plan():
        rows = []

        def add(count, state, rate):
            for _ in range(count):
                rows.append(
                    {"state": state, "import_rate": rate, "export_rate": rate - 30}
                )

        add(4, "chrg", 40)
        add(2, "chrg", 107)
        add(4, "holdchrg", 128)
        add(2, "holdchrg", 142)
        add(12, "holdchrg", 40)
        return Plan.from_predbat({"raw": {"rows": rows}})

    def decide(self):
        return planner(horizon_minutes=1440).decide(
            self.rising_plan(),
            cop_now=4.28,
            cop_later=4.28,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_there_is_no_export_to_take_it(self):
        # Forudsætningen. Ligger der et salg i planen, siger de næste
        # ingenting - så er det eksportreglen der svarer.
        plan = self.rising_plan()
        self.assertFalse(
            any(s.exporting and not s.frozen for s in plan.slots),
            "planen må ikke indeholde et salg",
        )

    def test_the_reason_changes_where_the_price_climbs(self):
        plan = self.rising_plan()

        self.assertEqual(plan.marginal(5 * 30).reason, "net, lader op")
        self.assertEqual(plan.marginal(6 * 30).reason, "net")
        self.assertGreater(
            plan.marginal(6 * 30).kr_per_kwh, plan.marginal(5 * 30).kr_per_kwh + 0.20
        )

    def test_the_top_is_the_climb_and_not_the_word(self):
        d = self.decide()

        self.assertEqual(d.window_minutes, 10 * 30, "toppen er de 1,42")
        self.assertEqual(d.dear_ends_in, 12 * 30, "og låsen slutter ved faldet")


class LockedPricesTest(unittest.TestCase):
    """En prognose må sætte fristen, men ikke toppen, besparelsen eller låsen.

    Nord Pools dag-i-morgen offentliggøres omkring kl. 13. Den 17. september
    kl. 12:02 lå toppen kl. 22:00 på et genkøbsplateau til 1,955 - et tal der
    alene kom af en prognosebund kl. 07:30 næste morgen. Da priserne blev
    låst kl. 13:26, var kl. 22 i stedet 1,224, toppen flyttede til kl. 20:00
    (1,423), låsen fra kl. 07:30 til kl. 02:00, og den lovede besparelse faldt
    fra 6,26 til 3,59 kr.

    At der *kommer* et salg, er planstruktur og ligger nogenlunde fast. Hvad
    halvtimen koster, gør ikke. Derfor beskæres kun de tre.
    """

    # En billig nutid, og så ét sammenhængende dyrt stræk fra række 6 der
    # stiger til sit højeste i række 14-15 - ude i prognosen.
    RATES = (40,) * 6 + (150,) * 8 + (190,) * 2

    def decide(self, locked=None, rates=None):
        return planner(horizon_minutes=1440).decide(
            plan(*(rates or self.RATES)),
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
            locked_minutes=locked,
        )

    def test_without_the_sensor_everything_counts_as_locked(self):
        # Opførslen fra før, og svaret når sensoren ikke kan læses.
        d = self.decide(locked=None)

        self.assertEqual(d.window_minutes, 14 * 30, "prognosens top vinder")

    def test_a_forecast_peak_cannot_be_named(self):
        # Låst til og med række 13. Så er det de 150 der er toppen, ikke de
        # 190 der endnu ikke er endelige.
        d = self.decide(locked=13 * 30)

        self.assertEqual(d.window_minutes, 6 * 30)
        self.assertIn("om 180 min", d.reason)

    def test_the_saving_is_counted_at_the_locked_top(self):
        # Nu-halvtimen én øre billigere: søgningen tager ellers den seneste af
        # de lige billige, og så er der ingen opladning nu at måle på.
        now = (39,) + self.RATES[1:]
        låst = self.decide(locked=13 * 30, rates=now)
        alt = self.decide(locked=None, rates=now)

        self.assertIsNotNone(låst.saving_kr)
        self.assertLess(låst.saving_kr, alt.saving_kr, "ingen prognose-gevinst")

    def test_the_lock_does_not_reach_into_the_forecast(self):
        # Låsen rækker til og med den sidste låste halvtime, ikke videre.
        låst = self.decide(locked=13 * 30)
        alt = self.decide(locked=None)

        self.assertEqual(låst.dear_ends_in, 14 * 30)
        self.assertLess(låst.dear_ends_in, alt.dear_ends_in)

    def test_the_deadline_still_knows_the_stretch(self):
        # Fristen er et *tidspunkt*, og den må gerne komme fra prognosen.
        # Ellers ville planlæggeren glemme at der kommer noget dyrt.
        d = self.decide(locked=13 * 30)

        self.assertEqual(d.dear_starts_in, 6 * 30)

    def test_nothing_dear_inside_the_lock_means_no_charge(self):
        # Konsekvensen, sagt lige ud: ligger alt det dyre bag låsen, lades
        # der ikke op. Det er det rigtige svar - der er mange timer til, og
        # prisen er ikke kendt endnu.
        d = self.decide(locked=4 * 30)

        self.assertFalse(d.charge)
        self.assertIn("ingen dyrere timer forude", d.charge_state)


class ChargeFromTheGridTest(unittest.TestCase):
    """Planlæggeren lader kun fra nettet - og siger det samme som blokken."""

    @staticmethod
    def rows(*spec):
        return Plan.from_predbat(
            {
                "raw": {
                    "rows": [
                        {"state": s, "import_rate": i, "export_rate": e, "soc_percent": 60}
                        for s, i, e in spec
                    ]
                }
            }
        )

    def decide(self, p, **over):
        values = dict(
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )
        values.update(over)
        return planner(horizon_minutes=1440).decide(p, **values)

    def test_a_battery_hour_now_waits_for_the_grid(self):
        # Nu leverer batteriet («demand»), og Predbat lader fra nettet om en
        # time. Kl. 08:11 den 23. september blev der ladet i sådan en halvtime.
        p = self.rows(
            *[("demand", 90, 10)] * 2,
            *[("chrg", 40, 10)] * 4,
            *[("holdchrg", 200, 60)] * 8,
        )

        d = self.decide(p)

        self.assertFalse(d.charge)
        self.assertIn("fra nettet", d.reason)
        self.assertEqual(d.planned_kwh is not None, True, "blokken skal kunne lægges")

    def test_no_grid_before_the_deadline_is_no_charge(self):
        p = self.rows(*[("exp", 150, 150)] * 6, *[("holdchrg", 250, 60)] * 8)

        d = self.decide(p)

        self.assertFalse(d.charge)
        self.assertIsNone(d.planned_kwh)
        self.assertIn("ingen halvtime fra nettet", d.charge_state)

    def test_the_gain_is_counted_where_it_is_charged(self):
        # Nu ser billigt ud - men det er batteriets pris. Net-halvtimerne før
        # salget koster næsten det samme som salget selv, så der er intet at
        # hente ved at lade. Målt mod nu-timen ville gevinsten se stor ud.
        p = self.rows(
            ("exp", 40, 40),
            *[("holdchrg", 195, 60)] * 3,
            *[("exp", 210, 210)] * 4,
            *[("holdchrg", 100, 60)] * 6,
        )

        d = self.decide(p, demand_kw=3.0)

        self.assertFalse(d.charge)
        self.assertIsNone(d.planned_kwh)
        self.assertIn("fra nettet", d.reason)
        self.assertIn("for tæt", d.reason)

    def test_a_clock_driven_charge_says_what_it_saves(self):
        # Ellers er en opladning der intet sparer, usynlig.
        d = planner().decide(
            plan(40, 40, 40, 40, 180, 180, 180, 180),
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
            deadline_minutes=60,
        )

        self.assertTrue(d.charge, d.reason)
        self.assertIn("lageret skal være fyldt", d.reason)
        self.assertIn("spar", d.reason)


class GridReachTest(unittest.TestCase):
    """Kun det der kan lades fra nettet, inden batteriet tager over, tæller.

    Den 18. oktober kl. 04:45 var der 15 minutter tilbage af Predbats sidste
    nethalvtime. Planlæggeren så 30, lagde 3,6 kWh og regnede løftet på dem.
    """

    # Net nu, batteriet i tre halvtimer der ikke er dyre, så det dyre stræk.
    P = ChargeFromTheGridTest.rows(
        ("chrg", 40, 10),
        *[("demand", 90, 10)] * 3,
        *[("holdchrg", 250, 60)] * 8,
    )

    def decide(self, elapsed, **over):
        return planner(horizon_minutes=1440, **over).decide(
            self.P,
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=1.75,
            elapsed_minutes=elapsed,
        )

    def test_the_whole_half_hour_left_is_a_charge(self):
        d = self.decide(0)

        self.assertTrue(d.charge, d.reason)
        self.assertLessEqual(d.charge_kwh, 16.0 * 30 / 60 + 1e-6)

    def test_what_is_left_of_it_is_what_counts(self):
        d = self.decide(15)

        self.assertTrue(d.charge, d.reason)
        self.assertAlmostEqual(d.charge_kwh, 16.0 * 15 / 60, places=6)

    def test_less_than_one_minimum_run_left_is_no_charge(self):
        d = self.decide(20)

        self.assertFalse(d.charge)
        self.assertIsNone(d.planned_kwh)
        self.assertIn("minimumstræk", d.charge_state)


class MinSavingTest(unittest.TestCase):
    """En opladning skal spare et beløb, der er en kompressorstart værd."""

    # Nu-halvtimen én øre billigere, så «nu» er søgningens eget valg.
    P = plan(39, 40, 40, 40, 180, 180, 180, 180)

    def decide(self, floor, p=None):
        return planner(min_saving_kr=floor, horizon_minutes=1440).decide(
            p or self.P,
            cop_now=4.4,
            cop_later=4.4,
            headroom_kwh=20.0,
            stored_kwh=0.0,
            demand_kw=2.0,
        )

    def test_without_a_floor_it_charges(self):
        self.assertTrue(self.decide(0.0).charge)

    def test_a_saving_under_the_floor_is_no_charge(self):
        saving = self.decide(0.0).saving_kr

        d = self.decide(saving + 0.1)

        self.assertFalse(d.charge)
        self.assertIsNone(d.planned_kwh, "der må heller ikke lægges en blok")
        self.assertIn("gevinsten er for lille", d.charge_state)

    def test_a_saving_over_the_floor_charges(self):
        saving = self.decide(0.0).saving_kr

        self.assertTrue(self.decide(saving - 0.1).charge)

    def test_the_floor_also_stops_a_block_that_waits_for_the_grid(self):
        # Venteudgangene lægger også en blok, så gulvet skal stå før dem.
        p = ChargeFromTheGridTest.rows(
            *[("demand", 90, 10)] * 2,
            *[("chrg", 40, 10)] * 4,
            *[("holdchrg", 200, 60)] * 8,
        )
        self.assertIsNotNone(self.decide(0.0, p).planned_kwh)

        d = self.decide(1000.0, p)

        self.assertIsNone(d.planned_kwh)
        self.assertIn("gevinsten er for lille", d.charge_state)


class HalfHourFrameTest(unittest.TestCase):
    """Minutterne tæller fra halvtimens start, som planens rækker.

    Kl. 16:17 er række 2 halvtimen kl. 17:00 - 43 minutter frem, ikke 60.
    """

    def test_the_amount_fits_the_time_that_is_actually_left(self):
        # Billigt i de to halvtimer vi har, dyrt fra kl. 17. Klokken er 16:17,
        # så der er 43 minutter at lade i, ikke 60.
        d = planner().decide(
            plan(40, 40, 300, 300, 300, 300),
            cop_now=4.0, cop_later=4.0, headroom_kwh=40.0, stored_kwh=0.0,
            demand_kw=10.0, elapsed_minutes=17,
        )

        self.assertTrue(d.charge, d.reason)
        self.assertEqual(d.window_starts_in, 60)
        self.assertAlmostEqual(d.charge_kwh, 16.0 * 43 / 60, places=6)

    def test_a_deadline_on_the_hour_lands_on_a_row(self):
        # Fristen kl. 17 er 43 minutter fra 16:17 - og i planens ramme række 2.
        # Før blev den lagt op mod rækkerne som 43, og så kunne ingen blok
        # passe ind i den: to halvtimer mod én.
        d = planner().decide(
            plan(40, 40, 40, 40, 300, 300, 300, 300),
            cop_now=4.0, cop_later=4.0, headroom_kwh=40.0, stored_kwh=0.0,
            demand_kw=10.0, deadline_minutes=43, elapsed_minutes=17,
        )

        self.assertTrue(d.deadline_on_the_clock)
        self.assertEqual(d.window_starts_in, 60)
        self.assertAlmostEqual(d.charge_kwh, 16.0 * 43 / 60, places=6)

    def test_without_elapsed_time_nothing_changes(self):
        d = planner().decide(
            plan(40, 40, 300, 300, 300, 300),
            cop_now=4.0, cop_later=4.0, headroom_kwh=40.0, stored_kwh=0.0,
            demand_kw=10.0,
        )

        self.assertAlmostEqual(d.charge_kwh, 16.0, places=6)


class ThinMarginTest(unittest.TestCase):
    """Fristen siger hvornår, ikke at der skal lades."""

    def test_a_thin_margin_is_not_charged_even_against_the_clock(self):
        # Den 9. september: hele døgnet på samme pris, tre øre at hente
        # (1,10/3 + 0,15 = 0,517 mod 0,483). Før tvang fristen en opladning
        # igennem på dem.
        p = plan(100, 110)

        d = planner().decide(
            p, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0, deadline_minutes=30
        )

        self.assertFalse(d.charge)
        self.assertIn("for tæt", d.reason)

    def test_the_deadline_still_tightens_a_real_margin(self):
        # Og modstykket: er marginen rigtig, binder fristen stadig - den er
        # bare en frist og ikke en grund.
        p = plan(100, 100, 100, 30, 300)

        d = planner().decide(
            p, cop_now=3.0, cop_later=3.0, headroom_kwh=24.0, deadline_minutes=90
        )

        self.assertTrue(d.charge)
        self.assertEqual(d.window_starts_in, 90)


class DeadlineOnTheClockTest(unittest.TestCase):
    """``minutes_until_hour`` - fristen som minutter, i lokal tid."""

    def test_a_time_later_today_is_the_hours_between(self):
        now = time.time()
        local = time.localtime(now)
        ahead = minutes_until_hour((local.tm_hour + 2) % 24, now)

        self.assertGreater(ahead, 60)
        self.assertLessEqual(ahead, 120)

    def test_a_time_already_passed_is_tomorrows(self):
        # Fristen binder kun den del af døgnet hvor den er foran os. Er den
        # passeret, ligger den længere ude end nogen horisont.
        now = time.time()
        local = time.localtime(now)
        ahead = minutes_until_hour((local.tm_hour - 1) % 24, now)

        self.assertGreater(ahead, 22 * 60)

    def test_a_time_outside_the_day_turns_the_deadline_off(self):
        now = time.time()

        self.assertIsNone(minutes_until_hour(-1, now))
        self.assertIsNone(minutes_until_hour(24, now))
        self.assertIsNone(minutes_until_hour(None, now))


class RuleCodeTest(unittest.TestCase):
    """Hver udgang siger hvilken regel der afgjorde den - som en kode, så
    regelkortet på plan-siden ikke skal genkende sætninger."""

    def test_charging_now(self):
        self.assertEqual(MinSavingTest("test_without_a_floor_it_charges").decide(0.0).rule, "charge_now")

    def test_under_the_saving_floor(self):
        t = MinSavingTest("test_without_a_floor_it_charges")
        self.assertEqual(t.decide(1000.0).rule, "saving_small")

    def test_too_little_left_from_the_grid(self):
        t = GridReachTest("test_less_than_one_minimum_run_left_is_no_charge")
        self.assertEqual(t.decide(20).rule, "grid_below_min")

    def test_waiting_for_the_grid(self):
        t = ChargeFromTheGridTest("test_a_battery_hour_now_waits_for_the_grid")
        p = ChargeFromTheGridTest.rows(
            *[("demand", 90, 10)] * 2,
            *[("chrg", 40, 10)] * 4,
            *[("holdchrg", 200, 60)] * 8,
        )
        self.assertEqual(t.decide(p).rule, "wait_grid")

    def test_no_grid_before_the_deadline(self):
        t = ChargeFromTheGridTest("test_no_grid_before_the_deadline_is_no_charge")
        p = ChargeFromTheGridTest.rows(*[("exp", 150, 150)] * 6, *[("holdchrg", 250, 60)] * 8)
        self.assertEqual(t.decide(p).rule, "no_grid")

    def test_a_full_store(self):
        t = MinSavingTest("test_without_a_floor_it_charges")
        d = planner(horizon_minutes=1440).decide(
            t.P, cop_now=4.4, cop_later=4.4, headroom_kwh=20.0,
            stored_kwh=40.0, demand_kw=2.0,
        )
        self.assertEqual(d.rule, "store_covers")

    def test_nothing_dear_ahead(self):
        d = planner().decide(plan(100, 100, 100, 100), cop_now=4.4, cop_later=4.4)
        self.assertEqual(d.rule, "no_dear")
