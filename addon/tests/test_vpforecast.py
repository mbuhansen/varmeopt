import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from varmeopt import vpforecast
from varmeopt.vpforecast import (
    CREDIT_SHARE,
    FORECAST_BAND,
    HORIZON_SLOTS,
    MID_SHARE,
    PELLET,
    SLOT_SECONDS,
    STANDBY_KW,
    VP,
    Inputs,
    SourceMemory,
    build,
    fallback,
    vp_share,
)

PELLET_PRICE = 0.71
# En halvtimes start - 1. januar 2027 kl. 17:00 UTC.
T0 = 1_798_822_800.0


def inputs(**over):
    base = Inputs(
        now=T0,
        sources={},
        demand_kw_at=lambda m: 3.0,
        cop_at=lambda m: 4.0,
        charge_cop_at=lambda m: 3.0,
        vessel_kwh=lambda at, hours: 0.6,
        acting=True,
        cop_now=4.0,
    )
    return replace(base, **over)


class SourceMemoryTest(unittest.TestCase):
    """En halvtime skifter først når båndet er krydset og to beregninger er enige."""

    def test_a_new_half_hour_takes_the_projections_word(self):
        memory = SourceMemory(band=0.05, confirm=2)

        held = memory.update(T0, [(T0 + SLOT_SECONDS, VP, 0.69)], PELLET_PRICE, "plan-1")

        self.assertEqual(held[T0 + SLOT_SECONDS], VP)

    def test_a_switch_waits_for_two_predbat_plans(self):
        # Rundgangen: varmeopt melder varmepumpe, Predbat holder strøm, og
        # næste beregning siger pillefyr. Én beregning er ikke nok.
        memory = SourceMemory(band=0.05, confirm=2)
        slot = T0 + SLOT_SECONDS
        memory.update(T0, [(slot, VP, 0.60)], PELLET_PRICE, "plan-1")

        once = memory.update(T0, [(slot, PELLET, 0.80)], PELLET_PRICE, "plan-2")
        again = memory.update(T0, [(slot, PELLET, 0.80)], PELLET_PRICE, "plan-2")
        twice = memory.update(T0, [(slot, PELLET, 0.80)], PELLET_PRICE, "plan-3")

        self.assertEqual(once[slot], VP)
        self.assertEqual(again[slot], VP, "samme Predbat-beregning tæller én gang")
        self.assertEqual(twice[slot], PELLET)

    def test_a_price_inside_the_band_does_not_switch(self):
        # 0,69 mod 0,76 den 11. november: begge ligger tæt ved pillefyret. Et
        # skift inden for båndet er netop den vippen dæmpningen skal holde ude.
        memory = SourceMemory(band=0.05, confirm=2)
        slot = T0 + SLOT_SECONDS
        memory.update(T0, [(slot, VP, 0.69)], PELLET_PRICE, "plan-1")
        for stamp in ("plan-2", "plan-3", "plan-4"):
            held = memory.update(T0, [(slot, PELLET, 0.74)], PELLET_PRICE, stamp)

        self.assertEqual(held[slot], VP)

    def test_a_returning_word_cancels_the_pending_switch(self):
        memory = SourceMemory(band=0.05, confirm=2)
        slot = T0 + SLOT_SECONDS
        memory.update(T0, [(slot, VP, 0.60)], PELLET_PRICE, "plan-1")
        memory.update(T0, [(slot, PELLET, 0.80)], PELLET_PRICE, "plan-2")
        memory.update(T0, [(slot, VP, 0.60)], PELLET_PRICE, "plan-3")
        held = memory.update(T0, [(slot, PELLET, 0.80)], PELLET_PRICE, "plan-4")

        self.assertEqual(held[slot], VP)

    def test_past_half_hours_are_forgotten(self):
        memory = SourceMemory()
        memory.update(T0, [(T0, VP, 0.6)], PELLET_PRICE, "plan-1")

        held = memory.update(T0 + SLOT_SECONDS, [], PELLET_PRICE, "plan-2")

        self.assertNotIn(T0, held)


class BuildTest(unittest.TestCase):
    def test_a_heat_pump_half_hour_is_demand_and_vessels_over_cop(self):
        slot = T0 + SLOT_SECONDS
        forecast = build(inputs(sources={slot: VP}))

        _, source, kwh = forecast.slots[1]
        self.assertEqual(source, VP)
        # 3 kW ÷ 4 i en halv time, plus 0,6 kWh beholder ÷ lade-COP 3.
        self.assertAlmostEqual(kwh, 3.0 / 4.0 * 0.5 + 0.6 / 3.0, places=9)

    def test_a_pellet_half_hour_is_standby_only(self):
        slot = T0 + SLOT_SECONDS
        forecast = build(inputs(sources={slot: PELLET}))

        self.assertAlmostEqual(forecast.slots[1][2], STANDBY_KW * 0.5, places=9)

    def test_a_charge_block_is_its_own_draw(self):
        # En blok lader ved 56 grader med ladeeffekten, ikke husets behov.
        forecast = build(inputs(charge_window=(30, 90), charge_kw=11.0))

        self.assertAlmostEqual(forecast.slots[1][2], 11.0 / 3.0 * 0.5, places=9)
        self.assertAlmostEqual(forecast.slots[2][2], 11.0 / 3.0 * 0.5, places=9)
        self.assertNotAlmostEqual(forecast.slots[3][2], 11.0 / 3.0 * 0.5, places=3)

    def test_behind_the_projection_it_is_the_heat_pump(self):
        # Fejlene er skæve: mangler varmepumpen, sælger Predbat batteriet tomt.
        forecast = build(inputs(sources={}))

        self.assertTrue(all(source == VP for _, source, _ in forecast.slots))

    def test_without_control_it_is_the_heat_pump_everywhere(self):
        # Slået fra eller i opvarmning efter en genstart: Node-RED kører pumpen.
        slot = T0 + SLOT_SECONDS
        forecast = build(inputs(sources={slot: PELLET}, acting=False))

        self.assertEqual(forecast.slots[1][1], VP)
        self.assertIn("tilbagefald", forecast.reason)

    def test_the_current_half_hour_counts_only_what_is_left(self):
        # Ti minutter inde i halvtimen, pumpen trækker 1,5 kW målt.
        forecast = build(inputs(now=T0 + 600, hp_power_kw=1.5))

        self.assertAlmostEqual(forecast.slots[0][2], 1.5 * 0.5 * (20 / 30), places=9)

    def test_the_measured_now_draw_updates_the_following_store_state(self):
        common = dict(
            now=T0 + 600,
            vessel_kwh=lambda at, hours: 0.0,
            stored_kwh=24.0,
            credit_kwh=15.0,
            hot_kwh=10.0,
            charge_kw=8.0,
            fill_to_kwh_at=lambda m: 14.0,
        )
        predicted = build(inputs(**common))
        measured = build(inputs(**common, hp_power_kw=4.0))

        def first_draw(forecast):
            return next(
                i
                for i, (_, _, kwh) in enumerate(forecast.slots)
                if i > 0 and kwh > STANDBY_KW * 0.5 + 1e-9
            )

        self.assertGreater(first_draw(predicted), 1)
        self.assertGreater(first_draw(measured), first_draw(predicted))

    def test_a_pump_running_below_its_target_keeps_filling(self):
        # Lageret står på 10 af 14 kWh, men kan levere fremløbet igen - der
        # er kredit. Pumpen kører: den er midt i en opfyldning og stopper
        # først ved målet, så næste halvtime bruger strøm, ikke standby.
        forecast = build(
            inputs(
                now=T0 + 600,
                vessel_kwh=lambda at, hours: 0.0,
                stored_kwh=10.0,
                credit_kwh=5.0,
                hot_kwh=10.0,
                charge_kw=8.0,
                fill_to_kwh_at=lambda m: 14.0,
                hp_power_kw=2.0,
            )
        )

        self.assertGreater(forecast.slots[1][2], STANDBY_KW * 0.5 + 1e-9)

    def test_the_measured_now_draw_leaves_the_store_alone_on_pellets(self):
        # Pumpen kan køre på pillefyr - til varmt vand eller i det tætte løb.
        # Den strøm hører til nu-halvtimen, men lageret efter en brænding står
        # i ``boiler_after``; resten af prognosen må ikke flytte sig.
        common = dict(
            now=T0 + 600,
            vessel_kwh=lambda at, hours: 0.0,
            stored_kwh=20.0,
            credit_kwh=12.0,
            hot_kwh=10.0,
            charge_kw=8.0,
            fill_to_kwh_at=lambda m: 14.0,
            boiler_after=(25.0, 15.0, 10.0),
            sources={T0: PELLET},
        )
        quiet = build(inputs(**common))
        running = build(inputs(**common, hp_power_kw=4.0))

        self.assertEqual(
            [kwh for _, _, kwh in running.slots[1:]],
            [kwh for _, _, kwh in quiet.slots[1:]],
        )

    def test_missing_lookups_fall_back_rather_than_vanish(self):
        forecast = build(
            inputs(
                demand_kw_at=lambda m: None,
                cop_at=lambda m: None,
                charge_cop_at=lambda m: None,
                vessel_kwh=lambda at, hours: None,
                fallback_demand_kw=2.0,
                cop_now=None,
            )
        )

        _, _, kwh = forecast.slots[1]
        self.assertAlmostEqual(kwh, 2.0 / vpforecast.FALLBACK_COP * 0.5, places=9)

    def test_fallback_on_stop_is_the_heat_pump(self):
        slot = T0 + SLOT_SECONDS
        forecast = fallback(inputs(sources={slot: PELLET}, hp_power_kw=0.0))

        self.assertEqual(forecast.slots[1][1], VP)
        self.assertIn("stoppet", forecast.reason)


class TightRaceTest(unittest.TestCase):
    """Det tætte løb: inde i båndet glider varmepumpens andel med prisen."""

    def test_the_share_runs_from_one_through_the_middle_to_zero(self):
        band = FORECAST_BAND
        self.assertAlmostEqual(vp_share(PELLET_PRICE - band, PELLET_PRICE, band), 1.0)
        self.assertAlmostEqual(vp_share(PELLET_PRICE, PELLET_PRICE, band), MID_SHARE)
        self.assertAlmostEqual(vp_share(PELLET_PRICE + band, PELLET_PRICE, band), 0.0)
        self.assertAlmostEqual(
            vp_share(PELLET_PRICE - band / 2, PELLET_PRICE, band), (1 + MID_SHARE) / 2
        )
        self.assertAlmostEqual(vp_share(PELLET_PRICE + band / 2, PELLET_PRICE, band), MID_SHARE / 2)
        self.assertIsNone(vp_share(None, PELLET_PRICE, band))

    def test_the_middle_leans_towards_the_heat_pump(self):
        # Fejlene er skæve, og varmepumpen foretrækkes.
        self.assertGreater(MID_SHARE, 0.5)

    def test_a_small_shift_across_the_pellet_price_moves_the_day_a_little(self):
        # Den 22. november kl. 16: alle halvtimer lå tæt ved pillefyret, et ryk
        # på et par øre i en ny Predbat-beregning flyttede døgnsummen fra 1,7
        # til 24,6 kWh. Her må det samme ryk kun flytte den en smule.
        memory = SourceMemory(band=FORECAST_BAND, confirm=2)
        slots = [T0 + i * SLOT_SECONDS for i in range(1, 49)]
        above = PELLET_PRICE + 0.02
        below = PELLET_PRICE - 0.02

        memory.update(T0, [(at, PELLET, above) for at in slots], PELLET_PRICE, "plan-1")
        before = build(inputs(sources={at: PELLET for at in slots}, shares=memory.shares()))
        held = memory.update(T0, [(at, VP, below) for at in slots], PELLET_PRICE, "plan-2")
        after = build(inputs(sources=held, shares=memory.shares()))

        full = build(inputs(sources={at: VP for at in slots})).kwh_within(24)
        swing = abs(after.kwh_within(24) - before.kwh_within(24))
        self.assertLess(swing, 0.2 * full, "et ryk på 4 øre må ikke vende hele døgnet")
        self.assertGreater(before.kwh_within(24), 0.3 * full)

    def test_a_jump_across_the_whole_band_still_waits_for_two_plans(self):
        memory = SourceMemory(band=FORECAST_BAND, confirm=2)
        slot = T0 + SLOT_SECONDS
        memory.update(T0, [(slot, PELLET, PELLET_PRICE + 0.3)], PELLET_PRICE, "plan-1")

        memory.update(T0, [(slot, VP, PELLET_PRICE - 0.3)], PELLET_PRICE, "plan-2")
        once = memory.shares()[slot]
        memory.update(T0, [(slot, VP, PELLET_PRICE - 0.3)], PELLET_PRICE, "plan-3")
        twice = memory.shares()[slot]

        self.assertEqual(once, 0.0)
        self.assertEqual(twice, 1.0)

    def test_a_share_scales_the_heat_pump_draw_but_not_below_standby(self):
        slot = T0 + SLOT_SECONDS
        full = build(inputs(sources={slot: VP})).slots[1][2]

        half = build(inputs(sources={slot: VP}, shares={slot: 0.5})).slots[1][2]
        none = build(inputs(sources={slot: VP}, shares={slot: 0.0})).slots[1][2]

        self.assertAlmostEqual(half, full * 0.5, places=9)
        self.assertAlmostEqual(none, STANDBY_KW * 0.5, places=9)

    def test_the_current_half_hour_follows_the_guard_not_the_share(self):
        forecast = build(inputs(sources={T0: VP}, shares={T0: 0.0}))

        self.assertGreater(forecast.slots[0][2], STANDBY_KW * 0.5)

    def test_without_control_the_shares_are_ignored(self):
        slot = T0 + SLOT_SECONDS
        forecast = build(inputs(sources={slot: VP}, shares={slot: 0.0}, acting=False))

        self.assertGreater(forecast.slots[1][2], STANDBY_KW * 0.5)


class StoreLedgerTest(unittest.TestCase):
    """Lageret: huset brænder det af først, så fylder pumpen, så jævnt.

    Rammen er ``inputs()``: behov 3 kW, COP 4. Her uden beholder, så kun
    rumvarmen tæller. Pumpen fylder med 8 kW til ``FILL_TO`` kWh.
    """

    FILL_TO = 14.0

    def ledger(self, **over):
        base = dict(
            vessel_kwh=lambda at, hours: 0.0,
            charge_kw=8.0,
            hot_kwh=10.0,
            fill_to_kwh_at=lambda m: self.FILL_TO,
        )
        base.update(over)
        return build(inputs(**base))

    def test_a_full_store_is_burnt_off_before_the_pump_starts(self):
        # 20/11 kl. 00: 3,5 kWh i de første tre timer, målt 0. Lageret stod
        # fyldt af pillefyret, og pumpen startede først kl. 04.
        forecast = self.ledger(stored_kwh=24.0, credit_kwh=15.0)

        idle = int(CREDIT_SHARE * 15.0 / (3.0 * 0.5))
        for index in range(1, idle):
            self.assertAlmostEqual(forecast.slots[index][2], STANDBY_KW * 0.5, places=9)
        self.assertGreater(forecast.slots[idle + 2][2], STANDBY_KW * 0.5)

    def test_the_credit_is_what_the_store_delivers_at_the_flow_not_its_size(self):
        # Samme kWh i lageret, men et lager der ikke kan levere fremløbet,
        # starter pumpen med det samme.
        lukewarm = self.ledger(stored_kwh=24.0, credit_kwh=0.0)

        self.assertGreater(lukewarm.slots[1][2], STANDBY_KW * 0.5)

    def test_a_store_that_cannot_deliver_draws_more_than_demand_over_cop(self):
        # 26/11 om natten: lageret var tomt, pumpen skulle både varme og fylde.
        forecast = self.ledger(stored_kwh=3.0, credit_kwh=0.0)
        flat = 3.0 / 4.0 * 0.5

        first = sum(kwh for _, _, kwh in forecast.slots[1:5])
        self.assertGreater(first, 4 * flat)

    def test_the_fill_stops_at_the_flow_the_curve_asks_for(self):
        # Koldere vejr, højere fremløb, mere at fylde: pumpen kører længere.
        mild = self.ledger(stored_kwh=3.0, credit_kwh=0.0, fill_to_kwh_at=lambda m: 10.0)
        cold = self.ledger(stored_kwh=3.0, credit_kwh=0.0, fill_to_kwh_at=lambda m: 20.0)

        self.assertGreater(cold.kwh_within(6), mild.kwh_within(6))
        self.assertAlmostEqual(mild.slots[40][2], 3.0 / 4.0 * 0.5, places=9)

    def test_hot_water_starts_the_pump_even_when_the_store_is_warm(self):
        # 28/11 kl. 12: «der skal 2,7 kWh varmt vand, og lageret har 1,1» -
        # pumpen startede med 14,7 kWh i lageret.
        forecast = self.ledger(
            stored_kwh=15.0, credit_kwh=8.0, hot_kwh=0.0, vessel_kwh=lambda at, hours: 0.9
        )

        self.assertAlmostEqual(forecast.slots[1][2], 0.9 / 3.0, places=9)

    def test_pellet_half_hours_stay_standby_whatever_the_store(self):
        slot = T0 + SLOT_SECONDS
        forecast = self.ledger(stored_kwh=3.0, credit_kwh=0.0, sources={slot: PELLET})

        self.assertAlmostEqual(forecast.slots[1][2], STANDBY_KW * 0.5, places=9)

    def test_a_charge_block_is_not_counted_twice(self):
        # Blokkens varme står i lageret bagefter - ikke behov ÷ COP oven i.
        forecast = self.ledger(stored_kwh=self.FILL_TO, credit_kwh=0.0, charge_window=(30, 120))

        self.assertAlmostEqual(forecast.slots[4][2], STANDBY_KW * 0.5, places=9)

    def test_without_a_measured_store_nothing_changes(self):
        with_none = build(inputs(stored_kwh=None, credit_kwh=None))
        plain = build(inputs())

        self.assertEqual(
            [kwh for _, _, kwh in with_none.slots], [kwh for _, _, kwh in plain.slots]
        )

    def test_the_fallback_ignores_the_store(self):
        forecast = fallback(
            inputs(stored_kwh=30.0, credit_kwh=20.0, vessel_kwh=lambda at, hours: 0.0)
        )

        self.assertAlmostEqual(forecast.slots[1][2], 3.0 / 4.0 * 0.5, places=9)


class PelletOnDemandTest(unittest.TestCase):
    """Pillefyret starter efter behov ligesom varmepumpen: lageret tømmes også
    på pillefyr, og først når det løber tør, brænder fyret og fylder."""

    AFTER = (25.0, 15.0, 10.0)

    def ledger(self, pellet_slots, **over):
        sources = {T0 + i * SLOT_SECONDS: PELLET for i in pellet_slots}
        base = dict(
            vessel_kwh=lambda at, hours: 0.0,
            charge_kw=8.0,
            hot_kwh=10.0,
            fill_to_kwh_at=lambda m: 14.0,
            boiler_after=self.AFTER,
            sources=sources,
        )
        base.update(over)
        return build(inputs(**base))

    @staticmethod
    def first_draw(forecast):
        return next(
            i for i, (_, _, kwh) in enumerate(forecast.slots) if i > 0 and kwh > STANDBY_KW * 0.5 + 1e-9
        )

    def test_a_short_pellet_spell_drains_the_store_like_the_heat_pump_would(self):
        # Fyret tænder ikke fordi kilden skifter. Rækker lageret, brænder det
        # slet ikke, og huset har brugt af lageret imens - pumpen starter når
        # den ville have gjort uden pillefyrperioden.
        all_vp = self.ledger([], stored_kwh=20.0, credit_kwh=12.0)
        spell = self.ledger([1, 2, 3], stored_kwh=20.0, credit_kwh=12.0)

        self.assertEqual(self.first_draw(spell), self.first_draw(all_vp))
        for index in (1, 2, 3):
            self.assertAlmostEqual(spell.slots[index][2], STANDBY_KW * 0.5, places=9)

    def pellet_ledger(self, pellet_slots, **over):
        """Lagerets regnskab efter ``pellet_slots`` halvtimer på pillefyr."""
        base = dict(
            vessel_kwh=lambda at, hours: 0.0,
            charge_kw=8.0,
            hot_kwh=10.0,
            fill_to_kwh_at=lambda m: 14.0,
            boiler_after=self.AFTER,
        )
        base.update(over)
        given = inputs(**base)
        ledger = vpforecast._Ledger.start(given)
        for index in range(1, pellet_slots + 1):
            ledger.step(given, T0 + index * SLOT_SECONDS, index * 30, 0.0, 1.0)
        return ledger

    def test_a_long_pellet_spell_burns_again_each_time_the_store_runs_dry(self):
        # 20 timer på pillefyr med 1,5 kWh pr. halvtime: én brænding giver
        # 0,85 x 15 kWh kredit og rækker ikke. Fyret brænder igen, og når
        # strækket slutter, står lageret på en nylig brænding - ikke tømt.
        ledger = self.pellet_ledger(40, stored_kwh=20.0, credit_kwh=12.0)

        self.assertEqual(ledger.phase, "drain")
        self.assertGreater(ledger.credit, 0.0)
        self.assertGreater(ledger.level, self.AFTER[0] - self.AFTER[1])

    def test_missing_hot_water_burns_even_with_credit_left(self):
        # Beholderen tager 2 kWh, og den varme del er tom. Kreditten rækker
        # til rumvarmen, men ikke til varmt vand: fyret brænder og fylder
        # den varme del, så pumpen ikke skal lade beholderen bagefter.
        ledger = self.pellet_ledger(
            1,
            stored_kwh=20.0,
            credit_kwh=12.0,
            hot_kwh=0.0,
            vessel_kwh=lambda at, hours: 2.0,
        )

        self.assertAlmostEqual(ledger.hot, self.AFTER[2], places=9)
        self.assertAlmostEqual(ledger.level, self.AFTER[0], places=9)

    def test_a_pellet_spell_on_an_empty_store_burns_and_holds_off_the_pump(self):
        # Lageret er tomt: fyret brænder til tank A's midt står på 65, og
        # bagefter står varmepumpen stille mens den varme bruges.
        spell = self.ledger([1, 2], stored_kwh=3.0, credit_kwh=0.0)
        all_vp = self.ledger([], stored_kwh=3.0, credit_kwh=0.0)

        idle = int(CREDIT_SHARE * self.AFTER[1] / (3.0 * 0.5))
        for index in range(3, 3 + idle - 1):
            self.assertAlmostEqual(spell.slots[index][2], STANDBY_KW * 0.5, places=9)
        self.assertGreater(all_vp.slots[3][2], STANDBY_KW * 0.5)

    def test_without_the_burn_state_pellet_stays_as_before(self):
        forecast = self.ledger([1], stored_kwh=3.0, credit_kwh=0.0, boiler_after=None)

        self.assertAlmostEqual(forecast.slots[1][2], STANDBY_KW * 0.5, places=9)
        self.assertGreater(forecast.slots[2][2], STANDBY_KW * 0.5)

    def shared(self, share, **over):
        """Samme varmepumpe-andel i hele horisonten."""
        shares = {T0 + i * SLOT_SECONDS: share for i in range(1, HORIZON_SLOTS)}
        return self.ledger([], shares=shares, **over)

    def test_the_share_crossing_one_half_moves_the_day_a_little(self):
        # Den 13. december: andelen gled over 0,5, og så tog pillefyrsgrenen
        # hele halvtimen og fyldte tank A - døgnsummen sprang 11 <-> 26 kWh
        # fra halvtime til halvtime, uden at fyret brændte én gang.
        above = self.shared(0.51, stored_kwh=18.0, credit_kwh=8.0)
        below = self.shared(0.49, stored_kwh=18.0, credit_kwh=8.0)

        day = above.kwh_within(24)
        self.assertLess(abs(day - below.kwh_within(24)), 0.1 * day)

    def test_inside_the_band_the_day_is_the_shares_blend_of_the_two_sources(self):
        # Andelen vægter de to forløb: varmepumpe hele vejen, med lageret, og
        # pillefyr hele vejen, hvor pumpen kun står på standby.
        store = dict(stored_kwh=18.0, credit_kwh=8.0)
        heat_pump = self.shared(1.0, **store).kwh_within(24)
        pellet = self.shared(0.0, **store).kwh_within(24)

        for share in (0.2, 0.49, 0.51, 0.8):
            blend = self.shared(share, **store).kwh_within(24)
            self.assertAlmostEqual(blend, share * heat_pump + (1 - share) * pellet, places=6)

    def test_the_edge_at_share_zero_moves_the_day_by_at_most_one_burn(self):
        # Springet er flyttet ud til andel 0: på ren pillefyr brænder fyret og
        # fylder lageret, med den mindste andel gør det ikke. Det må højst
        # koste det én brænding lægger i lageret ÷ COP - 25 / 4 kWh her; det
        # faktiske er knap 4 (kredit plus den fyldning pumpen slipper for).
        first = T0 + SLOT_SECONDS
        store = dict(stored_kwh=10.0, credit_kwh=3.0)
        burnt = self.ledger([], shares={first: 0.0}, **store).kwh_within(24)
        barely = self.ledger([], shares={first: 1e-6}, **store).kwh_within(24)

        self.assertLess(abs(burnt - barely), self.AFTER[0] / 4.0)


class StoreFromPlantTest(unittest.TestCase):
    """Lageret som cyklussen giver prognosen: anlæggets egne grænser."""

    def setUp(self):
        from types import SimpleNamespace

        from tests.test_cycle import options
        from varmeopt.__main__ import Varmeopt
        from varmeopt.store import Store
        from varmeopt.tank import Buffer, Tank

        self.ns = SimpleNamespace
        self.app = Varmeopt(options(), Store(Path(tempfile.mkdtemp(prefix="varmeopt-vp-"))))
        self.app.curve.predict = lambda outdoor: 40.0
        self.store = Buffer(
            (Tank("A", 500, 50.0, 42.0, 31.0), Tank("B", 500, 36.0, 33.0, 30.0)),
            30.0,
            60.0,
            90.0,
            55.0,
        )

    def test_a_burning_boiler_counts_tank_a_as_filled_to_the_stop_temp(self):
        # 21/11 kl. 17: fyret brændte, men pumpen startede først kl. 22. Fyret
        # stopper når tank A's midterste føler når pellet_stop_temp.
        cold = self.app._vp_store(self.store, self.ns(boiler_kw=0.0), 5.0)
        burning = self.app._vp_store(self.store, self.ns(boiler_kw=15.0), 5.0)

        stop = self.app.options.pellet_stop_temp
        liters = 500 / 3 * 1.149 / 1000
        lifted = ((stop - 50.0) + (stop - 42.0)) * liters
        self.assertAlmostEqual(burning["stored_kwh"] - cold["stored_kwh"], lifted, places=6)
        self.assertGreater(burning["credit_kwh"], cold["credit_kwh"])
        self.assertIn("pillefyret brænder", burning["store_note"])

    def test_the_credit_follows_the_flow_the_curve_asks_for(self):
        self.app.curve.predict = lambda outdoor: 40.0
        mild = self.app._vp_store(self.store, None, 5.0)
        mild_target = mild["fill_to_kwh_at"](0)
        self.app.curve.predict = lambda outdoor: 45.0
        cold = self.app._vp_store(self.store, None, 5.0)
        cold_target = cold["fill_to_kwh_at"](0)

        self.assertGreater(mild["credit_kwh"], cold["credit_kwh"])
        self.assertGreater(cold_target, mild_target)

    def test_the_fill_target_is_the_whole_store_at_flow_plus_offset(self):
        target = self.app._vp_store(self.store, None, 5.0)["fill_to_kwh_at"](0)

        offset = self.app.options.hp_flow_offset
        self.assertAlmostEqual(target, 1000 * 1.149 / 1000 * (40.0 + offset - 30.0), places=6)

    def test_the_state_after_a_burn_is_always_handed_on(self):
        cold = self.app._vp_store(self.store, self.ns(boiler_kw=0.0), 5.0)
        burning = self.app._vp_store(self.store, self.ns(boiler_kw=15.0), 5.0)

        self.assertEqual(cold["boiler_after"][0], burning["stored_kwh"])
        self.assertGreater(cold["boiler_after"][1], cold["credit_kwh"])

    def test_without_a_complete_store_there_is_no_ledger(self):
        self.assertEqual(self.app._vp_store(None, None, 5.0), {})


class ExternalFormatTest(unittest.TestCase):
    """PredHeats format, som Predbat læser det (fetch.py: fetch_extra_load_forecast)."""

    def test_it_starts_at_zero_now_and_only_grows(self):
        points = build(inputs(now=T0 + 600)).external()

        self.assertEqual(points[0]["energy"], 0.0)
        energies = [p["energy"] for p in points]
        self.assertEqual(energies, sorted(energies))
        self.assertTrue(all(set(p) == {"last_updated", "energy"} for p in points))

    def test_it_reaches_past_predbats_48_and_a_half_hours(self):
        points = build(inputs()).external()

        last = datetime.strptime(points[-1]["last_updated"], vpforecast.TIME_FORMAT)
        first = datetime.strptime(points[0]["last_updated"], vpforecast.TIME_FORMAT)
        self.assertGreaterEqual((last - first).total_seconds() / 3600, 49)
        self.assertEqual(len(points), HORIZON_SLOTS + 1)

    def test_the_stamps_carry_an_offset(self):
        stamp = build(inputs()).external()[0]["last_updated"]

        self.assertIsNotNone(datetime.strptime(stamp, vpforecast.TIME_FORMAT).tzinfo)


class PublishTest(unittest.TestCase):
    """Sensoren kommer ud af en cyklus, og et stop efterlader varmepumpe overalt."""

    def setUp(self):
        from tests.test_cycle import COP, FLOW, OUT, FakeHa, options
        from varmeopt.__main__ import SENSOR_VP_FORECAST, Varmeopt
        from varmeopt.ha import State
        from varmeopt.store import Store

        self.sensor = SENSOR_VP_FORECAST
        self.app = Varmeopt(options(), Store(Path(tempfile.mkdtemp(prefix="varmeopt-vp-"))))
        self.ha = FakeHa(
            {
                FLOW: State(FLOW, "40.0", {}, "f"),
                COP: State(COP, "0", {}, "c"),
                OUT: State(OUT, "7.0", {}, "u"),
            }
        )

    def test_a_cycle_publishes_the_forecast(self):
        asyncio.run(self.app.cycle(self.ha))

        attributes = self.ha.attributes[self.sensor]
        self.assertEqual(attributes["unit_of_measurement"], "kWh")
        self.assertEqual(len(attributes["external"]), HORIZON_SLOTS + 1)
        # Ingen Predbat-plan i prøven: så står varmeopt ikke inde for andet.
        self.assertIn("tilbagefald", attributes["kilde"])
        self.assertIn("vp_forecast", self.app.status)

    def test_a_stop_writes_the_fallback(self):
        asyncio.run(self.app.cycle(self.ha))
        self.ha.attributes.pop(self.sensor)

        asyncio.run(self.app.release_control(self.ha))

        self.assertIn("stoppet", self.ha.attributes[self.sensor]["kilde"])


if __name__ == "__main__":
    unittest.main()
