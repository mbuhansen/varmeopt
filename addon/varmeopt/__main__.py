"""Varmeopt — hovedløkke.

Add-on'en er den der regner: den læser sine målinger fra Home Assistant, lærer
i sin egen COP-tabel, slår op med den rettede interpolation og træffer valget.
Node-RED står tilbage som den hånd der rører anlægget — den følger
beslutningen når flaget siger ja — men den regner ikke med, og der læses
ingenting fra den.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import math
import signal
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from . import VERSION, selfupdate, vpforecast
from .capacity import ChargeRate
from .charge import MAX_DELIVERED_SHARE, NO_PLAN, ChargePlan, slot_start
from .cop import CopTable
from .curve import HeatCurve, plausible_outdoor
from .demand import Balance, Load
from .demandfix import DemandFactor
from .follow import FollowWatch
from .forecast import Forecast
from .guard import Guard
from .houseload import MAX_AGE_MINUTES, HouseLoad
from .ha import HaError, HomeAssistant, State
from .journal import install as install_journal
from .ledger import Ledger
from .logbook import Logbook, Reading, read_rows
from .radiator import RoomState, parse_rooms, room_state, snapshot
from .migrate import (
    COP_TABLE_BT12_FILE,
    CURVE_FILE,
    CAPACITY_FILE,
    CHARGE_FILE,
    GUARD_FILE,
    HOUSE_LOAD_FILE,
    LEDGER_FILE,
    OUTDOOR_BIAS_FILE,
    PELLET_LOAD_FILE,
    SOLAR_FILE,
    STANDBY_FILE,
    USAGE_FILE,
    load_cop_table,
    load_heat_curve,
    load_solar,
)
from .options import Options
from .outdoorbias import OutdoorBias
from .pelletload import PelletLoad
from .planner import Planner, choose_charge, minutes_until_hour, pellet_shown
from .prices import (
    BATTERY,
    BATTERY_LOSS,
    BATTERY_LOSS_DISCHARGE,
    DISCHARGE,
    EXPORT,
    INVERTER_LOSS,
    LOCKED,
    Grid,
    Limits,
    Plan,
    limit_series,
    round_trip,
)
from .solar import SUSPICIOUS, DayTracker, SolarModel
from .store import Store
from .standby import StandbyTest
from .tank import WH_PER_LITER_K, Buffer, Tank
from .usage import Usage
from .vpbacktest import VPForecastBacktest
from .web import WebUI

log = logging.getLogger("varmeopt")

SENSOR = "sensor.varmeopt_cop"
SENSOR_TANK = "sensor.varmeopt_lager"
SENSOR_DEMAND = "sensor.varmeopt_behov"
SENSOR_PRICE = "sensor.varmeopt_elpris"
SENSOR_DECISION = "sensor.varmeopt_beslutning"
# Husets forbrug som lageret måler det. Det står også som attribut på
# behovssensoren, men kun *nogle gange* som dens værdi - når flowmåleren
# tier. En attribut kommer ikke i Home Assistants langtidsstatistik, og så
# kan tallet ikke tegnes en måned tilbage. Derfor sin egen sensor.
SENSOR_HOUSE = "sensor.varmeopt_husforbrug"
# Døgnets forbrug ud af lageret, delt på de tre. Hver sin sensor, fordi det
# er sådan Home Assistant kan tegne dem hver for sig og lægge dem sammen i
# energi-panelet - en attribut kan ingen af delene. ``total_increasing``
# fortæller HA at tallet nulstilles ved midnat, så nulstillingen ikke bliver
# læst som et forbrug med omvendt fortegn.
SENSOR_USAGE = {
    "varme": "sensor.varmeopt_forbrug_varme",
    "vvb": "sensor.varmeopt_forbrug_vvb",
    "spa": "sensor.varmeopt_forbrug_spa",
}
SENSOR_USAGE_TOTAL = "sensor.varmeopt_forbrug_i_alt"
# Pillefyrets varme som den strøm varmepumpen ville have brugt. Tælleren står
# i Predbats ``load_today`` ved siden af husets måler, effekten i
# ``load_power`` - så en pilledag ikke læres som et hus der bruger mindre
# strøm. Predbat henter ``load_power`` i W, derfor W og ikke kW. Se
# ``pelletload``.
SENSOR_PELLET_LOAD = "sensor.varmeopt_pille_som_el"
SENSOR_PELLET_POWER = "sensor.varmeopt_pille_som_el_effekt"
# Varmepumpens forventede strøm, til Predbats ``load_forecast`` som
# ``sensor.varmeopt_vp_prognose$external``. Predbat trækker pumpens målte
# strøm ud af sin egen historik og lægger den her oveni - se vpforecast.py.
SENSOR_VP_FORECAST = "sensor.varmeopt_vp_prognose"
# Opladningen som sit eget flag. Den står også som attribut på
# beslutningen, men et flag man kan spørge direkte om, er lettere at koble
# videre end en attribut man skal grave ud - og en styring der er let at
# læse rigtigt, bliver oftere læst rigtigt.
SENSOR_CHARGE = "binary_sensor.varmeopt_lad_op"
# Den lave opladning: lageret ladet ved varmekurvens fremløb i stedet for 56
# grader. Sit eget flag, fordi UVR'en har sin egen funktion til det - «lad
# til nederste føler ved aktuelt fremløb» - og Node-RED kobler hvert flag til
# hver sin. De to er aldrig tændt samtidig. Se ``planner.choose_charge``.
SENSOR_CHARGE_LOW = "binary_sensor.varmeopt_lad_op_lav"

# Over den ladetemperatur er der ingen lav opladning: kalder kurven på næsten
# 56 grader, er den lave den høje.
LOW_CHARGE_MAX_TEMP = 53.0

# Følger anlægget ladeflaget? Se follow.py. Hændelserne og de målte
# startforsinkelser gemmes; den åbne hændelse ikke - efter en genstart
# begynder tællingen forfra, og det er det rigtige.
FOLLOW_FILE = "follow.json"
# Hvad planen så, og hvad der skete, pr. halvtime - se logbook.py. JSONL,
# ikke JSON: den vokser en linje ad gangen og skal ikke skrives om hver gang.
LOGBOOK_FILE = "logbook.jsonl"
# Behovets faktor - se demandfix.py.
DEMAND_FIX_FILE = "demand_fix.json"
# Nattens gennemgang kører første cyklus efter dette klokkeslæt. Midt om
# natten, så den ikke falder sammen med en morgenopladning.
NIGHTLY_HOUR = 3
# Så længe holdes Predbats batteriværdi, når entiteten ikke svarer. Den
# flytter sig kun når timen skifter eller nye priser kommer, og den 29.
# november var den væk i over en time ad gangen.
BATTERY_VALUE_HOLD_SECONDS = 3 * 3600


def _attribute_number(attributes: Any, key: str) -> float | None:
    """Et tal fra en attribut, eller ``None`` når det ikke er et tal."""
    if not isinstance(attributes, dict):
        return None
    try:
        value = float(attributes.get(key))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None

def _clock_ahead(minutes: float, now: float | None = None) -> str:
    """Så mange minutter frem som et klokkeslæt på væggen.

    Planlæggeren får den ind udefra i stedet for at kende uret selv, så
    den bliver ved med at være til at prøve af uden en systemklokke.

    Minutterne tæller fra starten af den halvtime vi står i, som planens
    rækker. Her stod ``datetime.now()`` som nulpunkt, og så blev rækken kl.
    19:00 skrevet «kl. 19:24» når uret stod på 13:24.
    """
    base = slot_start(time.time() if now is None else now)
    return "kl. " + (
        datetime.fromtimestamp(base).astimezone() + timedelta(minutes=minutes)
    ).strftime("%H:%M")


def _held_by_block(
    decision: Any, charging: bool, note: str, placed: bool = False
) -> Any:
    """Beslutningen rettet ind efter blokken, så siden ikke lover noget.

    Planlæggeren siger hvad den *vil*, blokken hvad der *sker*. Her blev kun
    flaget rettet, og begrundelsen og overskriften stod urørt. Den 30.
    september stod der derfor «lader 3,3 kWh op nu» og «lad 3,3 kWh til varmt
    vand nu» på plan-siden hele eftermiddagen, mens blokken sagde «allerede
    ladet op mod det her dyre stræk» og intet skete.

    Siger planlæggeren ja og blokken nej, er det blokkens note der står, og
    planlæggerens mængde står bagved som det den ønskede.

    Siger planlæggeren nej og der ligger en blok (``placed``), er det samme
    fejl den anden vej. En blok der er lagt, står ved magt når planlæggeren
    senere siger nej - se trin 4 i ``ChargePlan.update`` - og så tegnede
    planen «lad op», mens begrundelsen sagde «kun 0,03 kr/kWh at hente — for
    tæt til at flytte varme på». Så står blokkens note først, og
    planlæggerens nej bagved som det den ser nu.

    Siger begge ja, eller begge nej, er der ikke noget at rette.
    """
    # Kildevalget står før første semikolon - se ``source_now``.
    head, _, rest = decision.reason.partition("; ")
    if not decision.charge and placed:
        return replace(
            decision,
            charge=charging,
            charge_state=note,
            reason=(
                f"{head}; {note} — blokken er lagt og står, "
                f"selv om planen nu siger: {rest}"
                if rest
                else f"{head}; {note}"
            ),
        )
    if not decision.charge or charging:
        return replace(decision, charge=charging)
    wanted = decision.charge_kwh
    tail = (
        f" — planen ønsker {wanted:.1f} kWh"
        if isinstance(wanted, (int, float)) and math.isfinite(wanted)
        else ""
    )
    return replace(
        decision,
        charge=False,
        charge_state=note,
        reason=f"{head}; {note}{tail}",
    )


# Så lidt må mangle, før lageret regnes for at have nået målet. Samme
# størrelsesorden som følerstøjen på lagerets otte termometre - se
# ``DELIVERED_TOLERANCE_KWH`` i charge.py.
STORE_TARGET_TOLERANCE_KWH = 0.2


def _store_covers(decision: Any) -> bool | None:
    """Har lageret nu det strækket skal bruge - målt, ikke skønnet?

    Planlæggeren regner hver cyklus ud hvad lageret mangler til varmt vand
    over brugstemperaturen og til rumvarmen, og det regnes på tankenes egne
    termometre. Mangler ingen af dem noget, er målet nået.

    ``None`` når planlæggeren ikke har regnet det ud i den cyklus - så slutter
    blokken på pumpens kWh som før.
    """
    dhw, space = decision.dhw_short_kwh, decision.space_short_kwh
    if dhw is None and space is None:
        return None
    return (dhw or 0.0) <= STORE_TARGET_TOLERANCE_KWH and (
        space or 0.0
    ) <= STORE_TARGET_TOLERANCE_KWH


def _covers(short: Any, space_only: bool = False) -> bool | None:
    """Mangler lageret intet til nogen af de to - målt på tankene?

    ``space_only``: den lave blok måles kun på rumvarmen. Varmt vand kan den
    ikke lave, og målte man den på det, ville den aldrig nå målet.
    """
    if short is None:
        return None
    space_ok = short.space_kwh <= STORE_TARGET_TOLERANCE_KWH
    if space_only:
        return space_ok
    return short.dhw_kwh <= STORE_TARGET_TOLERANCE_KWH and space_ok


def _block_target(
    planner: Any, block: Any, now: float, store_known: bool, **inputs: Any
) -> bool | None:
    """Har lageret det *blokkens* stræk skal bruge?

    Ikke planlæggerens stræk: det kan være et andet end det blokken blev lagt
    mod, og svarer planlæggeren «intet at hente», har den slet ikke regnet
    manglen ud. Den 18. oktober var det svaret hele morgenen, og en blok på
    3,6 kWh kørte til den havde leveret 41,6.

    ``None`` når det ikke kan måles - tankene svarer ikke, eller husets
    forbrug kan ikke skønnes. Så tager blokkens egne udgange over.
    """
    if not store_known:
        return None
    base = slot_start(now)
    starts = max(0, int(round((block.dear_from - base) / 60)))
    # Over det spænd mængden blev regnet over - se ``Block.need_until``.
    ends = int(round((block.target_until - base) / 60))
    return _covers(
        planner.store_short(starts, ends - starts, **inputs),
        space_only=bool(getattr(block, "low", False)),
    )


def _stretch_of(decision: Any, now: float) -> tuple[float, float] | None:
    """Beslutningens dyre stræk som vægurstid - til en manuel opladning.

    Minutterne tæller fra halvtimens start, som planens rækker.
    """
    starts = decision.dear_starts_in
    ends = decision.dear_ends_in
    if ends is None and starts is not None and decision.dear_span_minutes:
        ends = starts + decision.dear_span_minutes
    if starts is None or ends is None or ends <= starts:
        return None
    base = slot_start(now)
    return base + starts * 60, base + ends * 60


def _elapsed_minutes(now: float) -> float:
    """Hvor langt inde i den halvtime vi står i, i minutter."""
    return (now - slot_start(now)) / 60


# Så længe en tavs tank må svare med sin sidste gode aflæsning. Lageret
# flytter sig ikke langt på en halv time - pumpen kan lægge 11 kW i, huset
# tager 1-3 - så et par kelvin er det værste der kan ske, og det ligger
# inden for støjen på «tre følere repræsenterer en tank». Derudover er
# tallet en fiktion, og så er «ved ikke» det ærlige svar.
TANK_HOLD_SECONDS = 30 * 60

# Tabellen gemmes højst så ofte, selv om der læres hvert minut. En skrivning
# pr. minut ville slide unødigt på lagringen uden at redde mere.
SAVE_INTERVAL_SECONDS = 300

# Højst så længe kører en opladning startet med knappen. Et fuldt lager
# afslutter den før; loftet er for når tankene ikke svarer, og pladsen derfor
# ikke kendes.
MANUAL_CHARGE_MAX_MINUTES = 180.0

# Intet BT12-vindue åbnet endnu. Ikke ``None``: det er stemplet fra en
# attrap uden ``last_changed``, og det lukker vinduet hver cyklus.
_NO_WINDOW = object()

# Over det trækker kompressoren strøm. I ro står pumpens elektronik på ~0,07 kW.
HP_RUNNING_KW = 0.2


class Varmeopt:
    def __init__(self, options: Options, store: Store) -> None:
        self.options = options
        self.store = store
        self.table = CopTable()
        self.curve = HeatCurve(dhw_setpoint=options.dhw_setpoint)
        self.solar = SolarModel(options.geometry)
        self.solar_day = DayTracker()
        self.forecast = Forecast()
        self._forecast_at: float | None = None
        # Vægurstiden udsigten blev hentet. Dens punkter tæller minutter fra
        # dengang, og den hentes kun hver halve time.
        self._forecast_wall: float | None = None
        # Udsigten er vejrtjenestens tal; alt der slås op i, er lært på BT1.
        # Se outdoorbias.py.
        self.outdoor_bias = OutdoorBias()
        self.guard = Guard(
            enabled=options.control_enabled,
            min_dwell_minutes=options.control_min_dwell_minutes,
            warmup_minutes=options.control_warmup_minutes,
            confirm_minutes=options.control_confirm_minutes,
            confirm_plans=options.control_confirm_plans,
        )
        self.planner = Planner(
            pellet_price=options.pellet_kwh_price,
            hysteresis=options.source_hysteresis,
            wear_kr_per_kwh=options.hp_wear_kr_per_kwh,
            min_charge_kwh=options.min_charge_kwh,
            charge_kw=options.hp_charge_kw,
            horizon_minutes=int(options.planner_horizon_hours * 60),
            dhw_temp=options.dhw_usable_temp,
            # Begrundelserne skriver klokkeslæt i stedet for minutter.
            # «kl. 13:26» kan læses; «om 510 min» skal regnes.
            clock=_clock_ahead,
            min_saving_kr=options.charge_min_saving_kr,
            min_runtime_minutes=options.hp_min_runtime_minutes,
        )
        self.status: dict[str, Any] = {"note": "starter", "lookup": None}
        # Ståtabsmålingen. Den måler kun når brugeren selv har åbnet et
        # vindue - se standby.py for hvorfor den ikke bare kan aflæse det.
        self.standby = StandbyTest()
        # Husets forbrug læst af lageret, som bagstopper når
        # flowmåleren ligger under sin bund - se houseload.py.
        self.house_load = HouseLoad()
        # Døgnets forbrug ud af lageret, delt på varme, varmt vand og spa,
        # fire døgn tilbage - se usage.py.
        self.usage = Usage()
        # Pillefyrets varme som strøm varmepumpen ville have brugt - se
        # pelletload.py.
        self.pellet_load = PelletLoad()
        # Typeskiltet siger 16 kW; maskinen bestemmer selv og lander omkring
        # 12. Raten måles derfor frem for at gættes - se capacity.py.
        self.charge_rate = ChargeRate(nameplate_kw=options.hp_charge_kw)
        # Opladningen som en blok: planlagt én gang, kørt én gang. Se
        # charge.py for hvorfor det ikke er en beslutning pr. minut.
        self.charge_plan = ChargePlan()
        # Bagefter-regnestykket for hver opladning - se ledger.py.
        self.ledger = Ledger()
        # Følges ladeflaget? Se follow.py.
        self.follow = FollowWatch()
        # Én linje pr. halvtime: hvad planen så, og hvad der skete. Uden sti
        # skrives intet - stien sættes i ``run`` når lageret kendes.
        self.logbook = Logbook(None)
        # Behovets faktor - se demandfix.py.
        self.demand = DemandFactor()
        # VP-prognosens efterprøvning mod målt strøm - se vpbacktest.py.
        # Resultatet gemmes ikke; det regnes igen fra logbogen ved opstart.
        self.vp_backtest = VPForecastBacktest()
        self._backtest_due = True
        # Radiatorernes ventiler og rum til logbogen - se radiator.py.
        self.radiator_rooms = parse_rooms(options.radiator_rooms)
        self._night: str | None = None
        self._night_task: Any = None
        # Sidste gode aflæsning pr. tank, så et enkelt minuts tavshed ikke
        # halverer lageret. Kun i hukommelsen: efter en genstart er svaret
        # «ved ikke», og det er det rigtige svar.
        self._tank_last: dict[str, tuple[float, Tank]] = {}
        self._tank_held: tuple[str, ...] = ()
        self._dirty = False
        # Sig det én gang pr. ny uenighed, ikke hvert minut.
        self._last_status_warning: str | None = None
        self._warned_limit_unit = False
        self._warned_limits: set[str] = set()
        # Predbats batteriværdi i kr og hvornår den sidst blev set - se
        # ``_battery_value``.
        self._battery_value_seen: tuple[float, float, float | None] | None = None
        self._warned_horizon = False
        self._warned_losses = False
        self._warned_hp_cop = False
        self._warned_outdoor = False
        self._hp_cop: float | None = None
        self._last_save = 0.0
        self._last_learned_stamp: str | None = None
        # Varmepumpens eget fremløb, BT12, samlet over den måling der er i
        # gang. COP-føleren giver én værdi for et helt vindue, og den hører
        # til det fremløb pumpen leverede i vinduet - ikke til et øjebliksbillede.
        self._bt12_sum = 0.0
        self._bt12_count = 0
        self._bt12_stamp: object = _NO_WINDOW
        self._bt12_note = "—"
        # Hvornår vinduet åbnede - se ``_learn_window``.
        self._bt12_opened_at: float | None = None
        # Hvornår kompressoren sidst startede. None når den står stille.
        self._pump_started_at: float | None = None
        self._pump_was_running = False
        # Kilden pr. halvtime i prognosen til Predbat, husket på tværs af
        # cyklusser - se ``vpforecast.SourceMemory``. Samme antal
        # Predbat-beregninger som styringen, men prognosens eget, bredere bånd,
        # som varmepumpens andel glider hen over.
        self.vp_memory = vpforecast.SourceMemory(
            band=max(options.source_hysteresis, vpforecast.FORECAST_BAND),
            confirm=options.control_confirm_plans,
        )
        self.vp_forecast: vpforecast.Forecast | None = None
        self._vp_inputs: vpforecast.Inputs | None = None

    # ------------------------------------------------------------------ cyklus

    async def cycle(self, ha: HomeAssistant | None) -> None:
        flow_temp = outdoor_temp = measured_cop = measured_stamp = None
        flow_measured = hp_flow = hp_return = None

        if ha is not None:
            flow_temp = await self._number(ha, self.options.entity_flow_temp)
            flow_measured = await self._number(ha, self.options.entity_flow_measured)
            hp_flow = await self._number(ha, self.options.entity_hp_flow)
            hp_return = await self._number(ha, self.options.entity_hp_return)
            outdoor_temp = self._plausible_outdoor(
                await self._number(ha, self.options.entity_outdoor_temp)
            )
            measured = await self._state(ha, self.options.entity_cop_measured)
            if measured is not None:
                measured_cop = measured.as_float()
                measured_stamp = measured.last_changed

        buffer = await self._read_tank(ha)
        # Bagstopperen er forrige cyklus' måling. Den er højst et minut
        # gammel mod et vindue på en halv time, og rækkefølgen kan ikke
        # vendes: målingen har brug for den balance vi er ved at bygge.
        balance = await self._read_balance(
            ha, measured_cop, self.house_load.kw_at(time.time(), outdoor_temp)
        )
        vessels = await self._read_vessels(ha)
        solar = await self._read_solar(ha, buffer)

        # Kalder varmtvandsbeholderen eller spabadet, overstyres varmekurven
        # med et fast setpunkt, og de målinger hører ikke til i kurven.
        # Udgangene siger det som en kendsgerning; setpunktet ville kun
        # være et gæt.
        room_temp = (
            await self._number(ha, self.options.entity_room_temp) if ha else None
        )
        dhw_active = await self._binary(ha, self.options.entity_dhw_active) if ha else None
        mode, is_dhw = _mode(
            dhw_active,
            vessels.get("spa_heating"),
            flow_temp,
            self.curve,
            outdoor_temp,
        )

        # Udgangen når den svarer, setpunktet når den ikke gør.
        dhw_fact = dhw_active if dhw_active is not None else is_dhw

        # Husets forbrug læst af lagerets energiændring. Den kører efter
        # brugsvandsflaget, for et bad tapper de samme tanke som huset, og en
        # energibalance kan ikke se forskel på de to.
        load_note = self.house_load.observe(
            time.time(),
            buffer.heat_kwh if buffer is not None else None,
            balance.sources if balance is not None else None,
            inputs_known=balance.inputs_known if balance is not None else False,
            # Samme kendsgerning som varmekurven bruger. Falder
            # varmtvandsudgangen ud, er det rå flag None, vinduet kasseres
            # ikke, og et bad på op til 8 kW bogføres som husets forbrug -
            # og læres varigt ind i forbrugskurven. ``is_dhw`` genkender
            # også setpunktet, så der er noget at falde tilbage på.
            dhw=dhw_fact,
            spa=vessels.get("spa_heating"),
            # De *målte* følere, ikke lagene. ``sensor_count`` tæller
            # ``len(layers)``, og ``layers`` interpolerer det manglende lag og
            # giver stadig tre - så én død føler ændrede ikke tallet, og
            # vagten mod at måle hen over et følerskift kunne aldrig
            # udløses. Når føleren kommer igen, springer ``heat_kwh``
            # næsten to kWh, og hældningen over vinduet bliver til flere kW
            # husforbrug der læres permanent ind i kurven.
            sensors=buffer.sensors_lost if buffer is not None else None,
            outdoor=outdoor_temp,
            meter_kw=balance.load.kw if balance is not None and balance.load.trustworthy else None,
            standby_kw=self.standby.loss_kw_at(
                buffer.mean_temp if buffer is not None else None, room_temp
            ),
            vessel_kw=self._vessel_kw(
                dhw_fact, vessels.get("spa_heating"), vessels.get("vvb_bottom")
            ),
        )
        if self.house_load.measured_at is not None:
            self._dirty = True

        # Døgnets forbrug ud af lageret. De tre tal kommer fra de samme to
        # kilder som lige har været brugt ovenfor - husets målte træk, og
        # skønnet over beholderen og spaen - så summen er lagerets samlede
        # træk uden at noget tælles dobbelt. Se ``usage``.
        vvb_kw, spa_kw = self._vessel_split(
            dhw_fact, vessels.get("spa_heating"), vessels.get("vvb_bottom")
        )
        # Ét tidsstempel til begge: kaldes ``time.time()`` to gange, kan
        # aflæsningen og det minut den bogføres i, høre til hver sin dag.
        measured_at = time.time()
        self.usage.observe(
            measured_at,
            self.house_load.kw_at(measured_at, outdoor_temp),
            vvb_kw,
            spa_kw,
        )
        self._dirty = True

        # Hvor hurtigt pumpen faktisk fylder lageret. Planlæggeren regner
        # både tid og mængde ud fra den, så et typeskilt der lyver en
        # tredjedel, får den til at starte for sent.
        self.charge_rate.observe(balance.heatpump_kw if balance is not None else None)
        self.planner.charge_kw = self.charge_rate.effective_kw
        # Og mindstetrækket med. Det er ét minimumstræk - de minutter
        # pumpen skal køre for ikke at kortcykle - og det er kun det samme
        # tal som typeskiltets når pumpen leverer typeskiltets kW. Den
        # leverer omkring 11, så de 4,0 kWh fra options svarede til 22
        # minutter og ikke til de 15 reglen handler om. Blokken lægges i
        # forvejen med den målte rate; nu regner begge ender med den samme.
        self.planner.min_charge_kwh = (
            self.charge_rate.effective_kw * self.options.hp_min_runtime_minutes / 60
        )

        curve_note = None
        if flow_temp is not None and outdoor_temp is not None:
            curve_note = self.curve.learn(outdoor_temp, flow_temp, is_dhw)
            if not curve_note.startswith("ignoreret"):
                self._dirty = True

        # Hvornår startede kompressoren? Elforbruget springer med det samme;
        # COP-føleren melder først et vindue senere. Kendes elforbruget ikke,
        # er COP-føleren det bedste vi har.
        hp_power = balance.hp_power_kw if balance is not None else None
        running_now = (
            hp_power > HP_RUNNING_KW
            if hp_power is not None and math.isfinite(hp_power)
            else _running(measured_cop)
        )
        # Kun en målt effekt kan sige om ordren blev fulgt. COP-føleren melder
        # først et vindue senere og kan ikke se en start.
        power_known = hp_power is not None and math.isfinite(hp_power)
        if running_now and not self._pump_was_running:
            self._pump_started_at = time.time()
        if not running_now:
            self._pump_started_at = None
        self._pump_was_running = running_now

        # Kun mens pumpen kører: står den stille, er BT12 bare vandet i røret,
        # og de minutter må ikke trække den næste målings fremløb ned.
        if hp_flow is not None and _running(measured_cop):
            self._bt12_sum += hp_flow
            self._bt12_count += 1

        # Læringen står på BT12 og udetemperaturen, ikke på setpunktet. Den
        # skal ikke tie fordi UVR'ens setpunkt ikke svarer - og vinduet må
        # ikke vokse videre og slå to målinger sammen imens.
        learn_note = "—"
        if outdoor_temp is not None and measured_cop is not None:
            learn_note = self._learn_window(outdoor_temp, measured_cop, measured_stamp)

        if flow_temp is not None and outdoor_temp is not None:
            # Opslaget står på det *forventede* fremløb - setpunktet - og ikke
            # på BT12. Det skal virke når pumpen står stille, og det må ikke
            # flytte sig mens en glidende opladning kravler op.
            lookup = self.table.lookup(flow_temp, outdoor_temp)
        else:
            lookup = None
            learn_note = "ignoreret: mangler temperaturdata"

        # Pillefyrets kg som den strøm pumpen ville have brugt på samme
        # varme. COP'en er rumvarmens - setpunktet kurven giver nu - også når
        # fyret dækker varmt vand; det lille undertal dér er valgt.
        heating_cop = None
        if outdoor_temp is not None:
            heating_setpoint = self.curve.predict(outdoor_temp)
            if heating_setpoint is not None:
                heating_cop = self.table.lookup(heating_setpoint, outdoor_temp).cop
        if ha is not None:
            added = self.pellet_load.observe(
                time.time(),
                await self._number(ha, self.options.entity_pellet_kg_today),
                heating_cop,
                self.options.pellet_kwh_per_kg,
                self.options.pellet_efficiency,
            )
            self._dirty = True
            if added > 0:
                log.info("pillefyr som el: +%.2f kWh | %s", added, self._pellet_note())
                # Gemt før den udgives. Ellers kan et hårdt stop tabe op til
                # fem minutters optælling, og den udgivne tæller falder ved
                # næste start - et fald Predbat ville læse som negativt forbrug.
                self._maybe_save(force=True)

        await self._refresh_forecast(ha)
        # Før priserne: de slår COP op gennem ``_temperature_at``, og den
        # skal regne med denne cyklus' afvigelse.
        wall = time.time()
        self.outdoor_bias.observe(wall, outdoor_temp, self._forecast_from(wall, 0))
        self.outdoor_bias.note_forecast(wall, lambda m: self._forecast_from(wall, m))
        self._dirty = True
        prices = await self._read_prices(ha, lookup)
        locked_minutes = await self._locked_minutes(ha)

        # Planlæggeren binder pris, COP, lager og sol sammen. Den svarer
        # også uden en plan - så er det bare kildevalget.
        # Lageret må kun *handles* på når alle tankene svarer. Svarer
        # kun den ene, er summen ikke en ringere måling - den er forkert, og
        # en halveret plads er præcis det der lagde en blok der ikke skulle
        # lægges. Vises må den gerne; det er en anden ting.
        store = buffer if buffer is not None and buffer.complete else None
        # Den del af lageret der er varm nok til at lade beholderen. Uden den
        # blev 13 kWh ved 45 grader talt med mod en aften der delvis er varmt
        # vand - og lageret kunne ikke lave et eneste bad.
        hot_kwh = (
            store.hot_water_kwh(
                self.options.dhw_usable_temp, self.options.dhw_return_temp
            )
            if store is not None
            else None
        )

        # Varmtvandet i det dyre vindue, ikke i de næste timer: profilen
        # læses fra vinduets begyndelse.
        def dhw_kwh_over(start_min: float, hours: float) -> float | None:
            return self.house_load.vessels.kwh_between(
                slot_start(time.time()) + start_min * 60, hours
            )

        # Og hvad det koster at få den varme til at *stå* der. Lagerets
        # fysik hører hjemme i tank.py, ikke i planlæggeren.
        dhw_input_for = (
            (
                lambda kwh: store.energy_to_reach(
                    kwh,
                    self.options.dhw_usable_temp,
                    self.options.dhw_return_temp,
                )
            )
            if store is not None
            else None
        )
        # Det de to opladninger har til fælles - se nedenfor.
        common = dict(
            plan=prices.get("plan"),
            cop_now=lookup.cop if lookup is not None else None,
            cop_later=self._cop_at,
            peak_headroom_kwh=store.peak_headroom_kwh if store is not None else None,
            stored_kwh=store.stored_kwh if store is not None else None,
            solar_expected_kwh=solar.get("solar_expected"),
            grid=prices.get("grid"),
            demand_kw=balance.load.kw if balance is not None else None,
            demand_kw_at=self._demand_at,
            # Fristen på uret. Den regnes her og ikke i planlæggeren:
            # planlæggeren får minutter, ikke et klokkeslæt, så den kan
            # prøves af uden at nogen skal stille en systemklokke.
            deadline_minutes=minutes_until_hour(
                self.options.store_full_by_hour, time.time()
            ),
            # Planens minutter tæller fra halvtimens start. Det her er hvor
            # langt inde i den vi er - se ``Planner.decide``.
            elapsed_minutes=_elapsed_minutes(time.time()),
            # Så langt frem priserne er endelige. Toppen, besparelsen og
            # låsen må ikke hvile på en prognose - se ``Planner.decide``.
            locked_minutes=locked_minutes,
            # Den kilde vagten står ved. Et tæt løb skal blive på den, ikke
            # vippe over til varmepumpen - se ``source_now``.
            current_source=self.guard.committed,
        )
        high = self.planner.decide(
            **common,
            charge_cop_at=self._charge_cop_at,
            # Pladsen måles op til den temperatur blokken lader ved, ikke op
            # til varmepumpens loft. De sidste grader op til 60 hører til
            # solvarmen og ACthor, og en blok kan ikke fylde dem.
            headroom_kwh=(
                store.room_to(self.options.hp_charge_temp)
                if store is not None
                else None
            ),
            # Den del af lageret der er varm nok til at lade beholderen. Uden
            # den blev 13 kWh ved 45 grader talt med mod en aften der delvis
            # er varmt vand - og lageret kunne ikke lave et eneste bad.
            hot_kwh=hot_kwh,
            dhw_kwh_over=dhw_kwh_over,
            dhw_input_for=dhw_input_for,
        )
        high = replace(high, charge_temp=self.options.hp_charge_temp)
        # Den lave opladning: samme spørgsmål, ved varmekurvens fremløb. COP'en
        # er rumvarmens, pladsen måles op til kurvens setpunkt, og varmt vand
        # tæller ikke - det kan lageret ikke lave ved 46 grader. Se
        # ``planner.choose_charge``.
        low = None
        low_temp = (
            self.curve.predict(outdoor_temp) if outdoor_temp is not None else None
        )
        if (
            store is not None
            and low_temp is not None
            and math.isfinite(low_temp)
            and low_temp <= LOW_CHARGE_MAX_TEMP
        ):
            low = self.planner.decide(
                **common,
                charge_cop_at=self._cop_at,
                headroom_kwh=store.room_to(low_temp),
                # Varmtvandet tælles, så badets del af lageret ikke regnes som
                # rumvarme - men den lave dimensioneres ikke efter det. Se
                # ``space_only``.
                hot_kwh=hot_kwh,
                dhw_kwh_over=dhw_kwh_over,
                dhw_input_for=None,
                space_only=True,
                min_saving_kr=self.options.low_charge_min_saving_kr,
            )
            low = replace(low, low=True, charge_temp=round(low_temp, 1))
        decision = choose_charge(
            high,
            low,
            high_open=self.charge_plan.may_place(time.time(), high),
            low_open=low is not None and self.charge_plan.may_place(time.time(), low),
        )
        # Planlæggerens valg, før blokken retter beslutningen ind - til logbogen.
        chosen_low = decision.low
        # Vagten siger ikke hvad der skal gøres - kun om nogen bør gøre
        # det. Siger den nej, står beslutningen der stadig, men flaget
        # siger nej, og Node-RED bruger sin egen logik.
        # Vægurstid, ikke monoton - kun den giver mening på tværs af en
        # genstart, og opholdstiden skal fortsætte hvor den slap.
        #
        # Vagten spørges *før* blokken. Blokken skal kende den kilde vagten
        # står ved, ikke planlæggerens rå svar: ladeflaget var det eneste
        # udgang i huset uden hviletid, så ét minuts udsving i COP eller pris
        # kunne afslutte en opladning som vagten samtidig holdt på
        # varmepumpen. Vagten læser kun ``source`` og ``heat_price``, aldrig
        # ``charge``, så den kan trygt gå først.
        command = self.guard.check(
            decision,
            lookup,
            prices.get("plan"),
            time.time(),
            # Prisen skifter i Predbats takt. Et skift af kilde skal overleve
            # en ny Predbat-beregning - se ``Guard.confirm_plans``.
            plan_stamp=prices.get("plan_stamp"),
        )

        # Opladningen er en blok, ikke en beslutning pr. minut. Den siger
        # ja eller nej for hele sit forløb, og beslutningens flag rettes ind
        # efter den, så flaget, attributterne og planen siger det samme.
        charging = self.charge_plan.update(
            time.time(),
            decision,
            prices.get("plan"),
            self.charge_rate.effective_kw,
            # Og «fuldt» må heller ikke afgøres på et halvt lager: det
            # afslutter en kørende blok. Samme loft som pladsen ovenfor -
            # ellers ville planlæggeren sige «ingen plads» mens blokken kunne
            # køre videre mod et loft den ikke kan nå. Den lave er fuld ved sin
            # egen temperatur.
            full=(
                store is not None
                and store.room_to(self._charge_temp(decision)) <= 0.01
            ),
            source=command.source,
            min_runtime_minutes=self.options.hp_min_runtime_minutes,
            # Den målte varmeydelse, så blokken kan slutte på den mængde den
            # blev lagt for og ikke bare på uret. Samme føler som
            # ``charge_rate`` måler hastigheden med.
            heat_kw=balance.heatpump_kw if balance is not None else None,
            # Samme måling som beslutningen bruger. Uden den ser blokken en
            # anden pris på nu-halvtimen end planlæggeren gør.
            grid=prices.get("grid"),
            # Predbat regner cirka hvert femte minut, vi hvert minut. Et ønske
            # skal overleve en ny Predbat-beregning, før det bliver en blok.
            plan_stamp=prices.get("plan_stamp"),
            confirm_plans=self.options.charge_confirm_plans,
            # Lagerets eget svar - det er det der skal være fyldt, ikke
            # pumpen der skal have leveret et tal. Se ``_store_covers``.
            target_met=self._block_target_met(
                decision,
                store,
                hot_kwh,
                dhw_kwh_over,
                dhw_input_for,
                balance.load.kw if balance is not None else None,
            ),
        )
        # Løftet skrives på blokken, så regnskabet har det, også når blokken
        # starter i et minut hvor beslutningen siger «venter».
        self.charge_plan.remember_promise(decision, time.time())
        # Regnskabet før beslutningen rettes: det er planlæggerens stræk og
        # løfte der skal stå på posten, ikke blokkens note.
        now_at = time.time()
        price_now = prices.get("price_now")
        running_block = self.charge_plan.block if self.charge_plan.running(now_at) else None
        self.ledger.observe(
            now_at,
            running_block,
            stretch=_stretch_of(decision, now_at),
            # Kun et løfte af blokkens egen slags - se ``remember_promise``.
            expected_kr=(
                decision.saving_kr
                if running_block is None or running_block.low == decision.low
                else None
            ),
            price_kr=price_now.kr_per_kwh if price_now is not None else None,
            el_kw=balance.hp_power_kw if balance is not None else None,
            heat_kw=balance.heatpump_kw if balance is not None else None,
            hp_heat_price=decision.heat_price,
            pellet_price=self.planner.pellet_price,
            wear=self.planner.wear,
        )
        decision = _held_by_block(
            decision,
            charging,
            self.charge_plan.note,
            placed=self.charge_plan.block is not None,
        )
        # Hvilket flag der tændes, afgøres af den blok der *kører* - ikke af
        # hvad planlæggeren foretrækker i dette minut. En lav blok kører til
        # ende som lav, også hvis varmt vand dukker op i behovet undervejs.
        running = self.charge_plan.block if charging else None
        decision = replace(
            decision,
            low=bool(running is not None and running.low),
            charge_temp=(
                running.temp
                if running is not None and running.low
                else (decision.charge_temp if not charging else self.options.hp_charge_temp)
            ),
        )
        projection = self.planner.project(
            prices.get("plan"),
            lookup.cop if lookup is not None else None,
            cop_later=self._cop_at,
            target_minutes=decision.window_minutes,
            grid=prices.get("grid"),
            charge_window=self._charge_window(),
            current_source=command.source,
            # Nu-rækkens COP er slået op på målingen, de andre på udsigten.
            outdoor_at=lambda m: outdoor_temp if m == 0 else self._temperature_at(m),
        )
        self._update_vp_forecast(
            projection, command, prices, balance, lookup, outdoor_temp, store, hot_kwh
        )

        self.status.update(
            flow_temp=flow_temp,
            outdoor_temp=outdoor_temp,
            measured_cop=measured_cop,
            lookup=lookup,
            tank=buffer,
            balance=balance,
            **vessels,
            **solar,
            **prices,
            decision=decision,
            command=command,
            forecast=self.forecast,
            outdoor_bias=self.outdoor_bias.to_status(),
            outdoor_bias_note=self.outdoor_bias.note,
            projection=projection,
            flow_measured=flow_measured,
            hp_flow=hp_flow,
            hp_return=hp_return,
            # Løftet over kondensatoren. Et løft nær nul betyder at pumpen
            # ikke laver noget, uanset hvad COP-føleren måtte påstå.
            hp_lift=_difference(hp_flow, hp_return),
            mode=mode,
            dhw_active=dhw_active,
            room_temp=room_temp,
            standby=self.standby.observe(
                time.time(),
                buffer.mean_temp if buffer is not None else None,
                room_temp,
                sum(t.liters for t in buffer.measured) if buffer is not None else 0.0,
                balance.sources if balance is not None else None,
            ),
            standby_ua=self.standby.ua_w_per_k,
            standby_loss_kw=self.standby.loss_kw_at(
                buffer.mean_temp if buffer is not None else None, room_temp
            ),
            hp_power_kw=balance.hp_power_kw if balance is not None else None,
            hp_heat_kw=balance.heatpump_kw if balance is not None else None,
            # Varmeydelse delt med elforbrug - anlæggets egen COP, regnet af
            # to målinger i stedet for læst af en føler.
            hp_cop_measured=self._hp_cop,
            house_load=load_note,
            house_load_kw=self.house_load.kw,
            house_load_curve_kw=(
                self.house_load.curve.predict(outdoor_temp)
                if outdoor_temp is not None
                else None
            ),
            charge_plan=self.charge_plan.note,
            # Anlæggets egne tal til regelkortet på plan-siden, så «gevinst
            # under 1,00 kr» står med den værdi der faktisk gælder.
            charge_rules={
                "store_full_by_hour": self.options.store_full_by_hour,
                "dhw_temp": self.options.dhw_usable_temp,
                "min_runtime_minutes": self.options.hp_min_runtime_minutes,
                "min_saving_kr": self.options.charge_min_saving_kr,
                "low_min_saving_kr": self.options.low_charge_min_saving_kr,
                "confirm_plans": self.options.charge_confirm_plans,
                "max_delivered_share": MAX_DELIVERED_SHARE,
            },
            charge_rate=self.charge_rate.note,
            charge_rate_kw=self.charge_rate.effective_kw,
            house_load_bias=self.house_load.bias_kw,
            house_load_points=self.house_load.curve.point_count,
            vessel_hours=self.house_load.vessels.known_hours,
            vessel_kwh_today=self.house_load.vessels.kwh_between(time.time(), 24.0),
            curve_note=curve_note,
            predicted_setpoint=(
                self.curve.predict(outdoor_temp) if outdoor_temp is not None else None
            ),
            learn_note=learn_note,
            pellet_load=self._pellet_note(),
            last_run=datetime.now(timezone.utc)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S"),
        )

        if ha is not None:
            # Flaget først. Det er den ene skrivning der er
            # sikkerhedskritisk, og før lå den sidst - efter fem andre
            # der hver kunne afbryde cyklussen før den blev nået.
            #
            # Loggen skriver den *udgivne* kilde, for det er den entiteten
            # står på. Den rå kommer i parentes når vagten holder noget
            # andet, så linjen viser både hvad planlæggeren mente og hvad
            # der faktisk stod.
            published = command.source or decision.source
            raw = "" if published == decision.source else f" (rå {decision.source})"
            # Og blokkens egen note, når den har noget at sige. Beslutningen
            # og blokken svarer på hver sit spørgsmål: planlæggeren skriver
            # hvad den *vil*, blokken hvad der *sker*. Den 12. september stod
            # der «lad 32,6 kWh nu» i hver eneste cyklus fra 10:35 til 12:00
            # mens sensoren var slukket, fordi strækket allerede var ladet op
            # imod - og loggen sagde ikke et ord om hvorfor. Noten fandtes
            # kun på web-siden og i entitetens attribut, hvor ingen kan læse
            # den bagud.
            plan_note = self.charge_plan.note
            plan_note = "" if plan_note == NO_PLAN else f" | opladning: {plan_note}"
            log.info(
                "beslutning: %s%s | %s | styring: %s%s",
                published,
                raw,
                decision.reason,
                command.note,
                plan_note,
            )
            await self._safely("beslutning", self._publish_decision(ha, decision, command))
            await self._safely(
                "opladningsflag", self._publish_charge(ha, decision, command)
            )
            # Nåede ordren frem? Flaget er skrevet; nu holdes det op mod
            # kompressorens strøm. Kun når HA svarer - uden HA er der intet
            # flag at følge. Kendes pumpens strøm ikke, dømmes der ikke:
            # COP-føleren melder først et vindue senere og kan ikke se en start.
            for line in self.follow.observe(
                time.time(),
                ordered=decision.charge,
                acting=command.acting,
                running=running_now if power_known else None,
                source=command.source or decision.source,
                low=decision.low,
            ):
                log.warning("ordren følges ikke: %s", line)
            self.status["follow"] = self.follow.active()
            self.status["follow_note"] = self.follow.note

        # Efter flagene: 15 opslag mere, og et HA der hænger, må ikke forsinke
        # ladeflaget for noget der kun skal i logbogen.
        radiators = snapshot(await self._read_radiators(ha))
        self.status["radiator_now"] = radiators.to_raw()
        self.logbook.observe(
            time.time(),
            Reading(
                vp_el=balance.hp_power_kw if balance is not None else None,
                vp_varme=balance.heatpump_kw if balance is not None else None,
                solvarme=balance.solar_kw if balance is not None else None,
                elpatron=balance.element_kw if balance is not None else None,
                pillefyr=balance.boiler_kw if balance is not None else None,
                behov=balance.load.kw if balance is not None else None,
                hus=self._house_measured(time.time()),
                lager_kwh=store.heat_kwh if store is not None else None,
                ude=outdoor_temp,
                kompressor=running_now if power_known else None,
                lad_op=bool(decision.charge and command.acting),
                lad_op_lav=bool(decision.charge and decision.low and command.acting),
                kilde=command.source or decision.source,
                vp_el_rum=self._room_heating_power(
                    hp_power, dhw_fact, vessels.get("spa_heating"),
                    bool(decision.charge and command.acting),
                ),
                ventil_max=radiators.top,
                ventil_anden=radiators.second,
                ventil_rum=radiators.top_room,
                frem_hus=flow_measured,
                rum_mangler=radiators.shortfall,
                rum_mangler_rum=radiators.shortfalls,
            ),
            lambda: self._logbook_seen(
                decision, command, prices, store, hot_kwh, locked_minutes,
                solar, outdoor_temp, balance, chosen_low,
            ),
        )

        if lookup is not None:
            log.info(
                "COP %.2f (%s: %s) | %s: setpunkt %.1f, målt %s, ude %.1f | læring: %s",
                lookup.cop,
                lookup.source,
                lookup.detail,
                mode or "?",
                flow_temp,
                f"{flow_measured:.1f}" if flow_measured is not None else "-",
                outdoor_temp,
                learn_note,
            )
            if ha is not None:
                await self._safely("COP", self._publish(ha, lookup))
        else:
            log.warning("springer cyklus over: %s", learn_note)

        if buffer is not None and ha is not None:
            log.info(
                "lager %.1f kWh (%.0f %% fuldt), plads til %.1f kWh | %s",
                buffer.stored_kwh,
                buffer.charge_percent or 0.0,
                buffer.headroom_kwh,
                _tank_summary(buffer),
            )
            await self._safely("lager", self._publish_tank(ha, buffer))

        if balance is not None and ha is not None:
            load_kw = balance.load.kw
            if load_kw is not None or balance.sources:
                horizon = ""
                if buffer is not None:
                    left = balance.hours_left(buffer.stored_kwh)
                    full = balance.hours_to_full(buffer.headroom_kwh)
                    if left is not None:
                        horizon = f" | rækker {left:.1f} t"
                    elif full is not None:
                        horizon = f" | fuld om {full:.1f} t"
                net = balance.net_kw
                log.info(
                    "behov %s | ind %.2f kW (%s) | netto %s%s",
                    f"{load_kw:.2f} kW" if load_kw is not None else "-",
                    balance.input_kw,
                    ", ".join(f"{k} {v:.2f}" for k, v in balance.sources.items())
                    or "ingen kilder",
                    f"{net:+.2f} kW" if net is not None else "-",
                    horizon,
                )
            await self._safely("behov", self._publish_demand(ha, balance, buffer))
            await self._safely("husforbrug", self._publish_house_load(ha))
            await self._safely("forbrug", self._publish_usage(ha))
        if ha is not None:
            await self._safely("pillefyr som el", self._publish_pellet_load(ha))
            await self._safely("vp-prognose", self._publish_vp_forecast(ha))

        if prices.get("price_now") is not None and ha is not None:
            price = prices["price_now"]
            heat = prices.get("heat_price")
            log.info(
                "el %.2f kr/kWh (%s) | varme %s mod pille %s",
                price.kr_per_kwh,
                price.reason,
                f"{heat:.2f}" if heat is not None else "-",
                pellet_shown(prices["pellet_price"]),
            )
            await self._safely(
                "elpris", self._publish_price(ha, prices, decision, command)
            )

        # Nattens gennemgang kører ved siden af. Cyklussen venter ikke på den:
        # logbogen er nogle megabyte, og imens skal blokkene stadig kunne
        # slutte og flagene skrives.
        if self._night_task is not None and self._night_task.done():
            self._night_task = None
            self._dirty = True
            self._maybe_save(force=True)
        if self._night_task is None:
            night = self._night_due(time.time())
            if night is not None:
                self._night_task = asyncio.ensure_future(
                    asyncio.to_thread(self._nightly, night)
                )
            elif self._backtest_due:
                # Efter en genstart venter efterprøvningen ikke til natten.
                self._backtest_due = False
                path = self.logbook.path
                if path is not None and path.exists():
                    self._night_task = asyncio.ensure_future(
                        asyncio.to_thread(self._startup_backtest, path)
                    )
        self.status["demand_note"] = self.demand.note
        self._maybe_save()

    async def _publish(self, ha: HomeAssistant, lookup: Any) -> None:
        await ha.set_state(
            SENSOR,
            round(lookup.cop, 2),
            {
                "friendly_name": "Varmeopt COP",
                "unit_of_measurement": "",
                "state_class": "measurement",
                "icon": "mdi:heat-pump",
                "kilde": lookup.source,
                "metode": lookup.detail,
                "lært_cop": lookup.learned_cop,
                "lært_antal": round(lookup.learned_count, 1),
                # "fremløb" hed det, men det er UVR'ens setpunkt, ikke en
                # måling. Nu står begge, så de ikke kan forveksles.
                "setpunkt": self.status.get("flow_temp"),
                "freml_målt": self.status.get("flow_measured"),
                "afvigelse": _round(_difference(
                    self.status.get("flow_measured"), self.status.get("flow_temp")
                ), 1),
                "tilstand": self.status.get("mode"),
                "vp_frem_bt12": self.status.get("hp_flow"),
                "vp_retur_bt3": self.status.get("hp_return"),
                "vp_løft": _round(self.status.get("hp_lift"), 1),
                "setpunkt_forudsagt": _round(self.status.get("predicted_setpoint"), 1),
                "ude": self.status.get("outdoor_temp"),
                "målt_cop": self.status.get("measured_cop"),
                "celler": self.table.cell_count,
                "målinger": round(self.table.sample_count),
                "målinger_setpunkt": (
                    round(self.table.fallback.sample_count)
                    if self.table.fallback is not None
                    else None
                ),
            },
        )

    # -------------------------------------------------------------- varmelager

    async def _read_tank(self, ha: HomeAssistant | None) -> Buffer | None:
        """Læs de otte tankfølere. None hvis ingen af dem svarer."""
        if ha is None:
            return None

        share = self.options.tank_liters / max(1, len(self.options.tanks))
        now = time.time()
        tanks: list[Tank] = []
        held: list[str] = []
        for name, top, mid, bottom, outlet in self.options.tanks:
            tank = Tank(
                name=name,
                liters=share,
                top=await self._number(ha, top),
                mid=await self._number(ha, mid),
                bottom=await self._number(ha, bottom),
                outlet=await self._number(ha, outlet),
            )
            if tank.covered:
                self._tank_last[name] = (now, tank)
            else:
                # En tank uden ét eneste svar er ikke en koldere tank, den er
                # en ukendt tank - og uden det her halverer summen sig i
                # tavshed. Natten til den 10. september skete det i ét minut:
                # 22,6 -> 11,8 kWh, og både opladningen og «lageret er
                # fuldt» læser den sum.
                #
                # Mangler den kun *nogle* følere, holdes den ikke. Det er
                # præcis det tilfælde gradientreglen i tank.py er skrevet
                # til, og en gammel aflæsning ville overtrumfe den.
                cached = self._tank_last.get(name)
                if cached is not None and now - cached[0] <= TANK_HOLD_SECONDS:
                    tank = cached[1]
                    held.append(name)
            tanks.append(tank)
        self._tank_held = tuple(held)
        buffer = Buffer(
            tuple(tanks),
            self.options.tank_reference_temp,
            self.options.tank_max_temp,
            self.options.tank_peak_temp,
            self.options.tank_cascade_temp,
        )
        return buffer if buffer.covered else None



    async def _publish_tank(self, ha: HomeAssistant, buffer: Buffer) -> None:
        attributes: dict[str, Any] = {
            "friendly_name": "Varmeopt lager",
            "unit_of_measurement": "kWh",
            "state_class": "measurement",
            "icon": "mdi:water-boiler",
            "plads_kwh": round(buffer.headroom_kwh, 2),
            "fyldning_pct": _round(buffer.charge_percent, 1),
            "middel_temp": _round(buffer.mean_temp, 1),
            "leverer_op_til": _round(buffer.deliverable, 1),
            "ubalance_k": _round(buffer.imbalance, 1),
            "følere": buffer.sensor_count,
            "reference_temp": buffer.reference,
            "loft_temp": buffer.ceiling,
            "plads_i_alt_kwh": round(buffer.peak_headroom_kwh, 2),
            "over_vp_loft": buffer.above_heatpump_ceiling,
            # En manglende dybdeføler gør lagerenergien til et skøn. Det
            # skal kunne ses, ikke bare regnes videre på.
            "følere_mangler": buffer.sensors_lost,
            # Og en helt tavs tank gør den til noget værre end et skøn.
            # Så længe den holdes på sin sidste gode aflæsning, står
            # tallet der stadig - men det er ikke målt lige nu, og
            # opladningen rører det ikke.
            "lager_komplet": buffer.complete,
            "lager_holdt": ", ".join(self._tank_held) or "—",
            # Rummet tankene står i. Ståtabet følger forskellen til det
            # her, ikke til en antaget kældertemperatur - og de to tal
            # sammen er råmaterialet til at måle tabet når der en nat
            # hverken tilføres eller trækkes noget.
            "rum_temp": _round(self.status.get("room_temp"), 1),
            "over_rummet_k": _round(
                None
                if self.status.get("room_temp") is None or buffer.mean_temp is None
                else buffer.mean_temp - self.status["room_temp"],
                1,
            ),
            # Hvor meget af varmepumpens bånd solen selv tager i dag, og hvad
            # der så er tilbage at lade uden at fortrænge gratis varme.
            "forventet_solvarme_kwh": _round(self.status.get("solar_expected"), 1),
            "vp_må_lade_kwh": _round(self.status.get("solar_may_charge"), 1),
            "solvarme_i_dag_kwh": self.status.get("solar_today"),
            "solar_k": _round(self.status.get("solar_scale"), 3),
            # Beholderne ved siden af: de deler varmekilder med tankene, men
            # ikke energi, og de må derfor ikke lægges sammen med dem.
            "vvb_top": self.status.get("vvb_top"),
            "vvb_bund": self.status.get("vvb_bottom"),
            "spa_temp": self.status.get("spa_temp"),
            "spa_mål": self.status.get("spa_target"),
            "spa_varmer": self.status.get("spa_heating"),
            "varmtvand_kører": self.status.get("dhw_active"),
        }
        for tank in buffer.measured:
            key = tank.name.lower()
            attributes[f"tank_{key}_top"] = tank.top
            attributes[f"tank_{key}_midt"] = tank.mid
            attributes[f"tank_{key}_bund"] = tank.bottom
            attributes[f"tank_{key}_afgang"] = tank.outlet
            attributes[f"tank_{key}_lagdeling"] = _round(tank.spread, 1)

        await ha.set_state(SENSOR_TANK, round(buffer.stored_kwh, 2), attributes)

    def _learn_window(
        self, outdoor_temp: float, measured_cop: float, stamp: str | None
    ) -> str:
        """Luk BT12-vinduet når der kommer en ny måling, og lær på det.

        Tabellen var lært på UVR'ens setpunkt. Under en glidende opladning
        styres varmepumpens eget setpunkt, og pumpen gik mod 60 °C, mens
        UVR'en viste 33 - kl. 08:56-09:10 den 14. september blev der lært ind
        under F34, mens fremløbet steg fra 35,6 til 41,7. Nu er aksen BT12,
        midlet over vinduet siden forrige måling.

        Mangler BT12, læres der ikke. Setpunktet er ikke en reserve - det er
        netop den forurening der skal ud af tabellen.
        """
        now = time.time()
        if self._bt12_stamp is _NO_WINDOW:
            # Første cyklus efter en start. Målingen der står på føleren, er
            # fra før genstarten og blev lært dengang - lærte vi den nu, kom den
            # med to gange, og på det BT12 der står *nu*, ikke det den blev
            # målt ved. Vinduet åbnes bare; dets første punkt er allerede talt.
            self._bt12_stamp = stamp
            self._bt12_opened_at = now
            self._bt12_note = "venter på første måling efter start"
            return self._bt12_note
        if stamp is not None and stamp == self._bt12_stamp:
            # Ingen ny måling. Står pumpen, siges det - ellers blev noten fra
            # sidste vindue stående: den 11. november stod der «pumpen har
            # kørt 6 min» hele eftermiddagen, mens effekten var 0.
            if not _running(measured_cop):
                return "ignoreret: pumpen står stille"
            return self._bt12_note

        flow = self._bt12_sum / self._bt12_count if self._bt12_count else None
        opened = self._bt12_opened_at
        self._bt12_sum, self._bt12_count = 0.0, 0
        self._bt12_opened_at = now
        self._bt12_stamp = stamp

        # Har pumpen kørt længe nok, da vinduet åbnede? De første minutter efter
        # en start fejer fremløbet fra ~41 til ~57 grader, og hver måling lander
        # i en ny celle med en COP der ikke har sat sig. Natten til den 20.
        # september: ny celle F53 = 1,92 kl. 21:10, mens BT12 sprang 43,9 ->
        # 53,3 i vinduet; fire nye celler (F44, F45, F49, F52) på ti minutter
        # kl. 01:32. Stabilt omkring BT12 57 og COP 4,3 efter ~10 minutter.
        #
        # Spærren er på tid og ikke på hvor meget BT12 flytter sig i vinduet.
        # En glidende opladning kravler også op, og den *skal* læres på
        # vinduets gennemsnit - det var hele pointen med BT12-aksen den 14.
        # september. Det der skiller en opstart fra en glidende opladning, er
        # ikke bevægelsen, men at COP'en ikke har sat sig endnu.
        warmup = self.options.cop_learn_warmup_minutes * 60
        started = self._pump_started_at
        warm = started is not None and opened is not None and opened - started >= warmup

        if flow is None:
            note = (
                "ignoreret: mangler BT12"
                if _running(measured_cop)
                else "ignoreret: pumpen står stille"
            )
        elif not warm:
            ran = (now - started) / 60 if started is not None else 0.0
            note = (
                f"ignoreret: pumpen har kørt {ran:.0f} min - COP'en har ikke sat "
                f"sig før {self.options.cop_learn_warmup_minutes:.0f}"
            )
        else:
            note = self._learn(flow, outdoor_temp, measured_cop, stamp)
            if not note.startswith("ignoreret"):
                note = f"BT12 {flow:.1f}: {note}"
        self._bt12_note = note
        return note

    def _learn(
        self,
        flow_temp: float,
        outdoor_temp: float,
        measured_cop: float,
        stamp: str | None,
    ) -> str:
        """Indarbejd en måling, men kun én gang pr. måling.

        Node-RED lærer hændelsesdrevet — dens ``Cop learning``-node fyrer når
        sensoren skifter. Vi poller i stedet, og uden det her ville en
        stillestående aflæsning blive lært om igen hver eneste cyklus.
        ``count`` ville så tælle minutter i stedet for målinger, og det er
        præcis det tal der afgør hvor meget en lært celle vejer mod TA-kurven.
        Et døgn i ét driftspunkt ville dermed drukne den migrerede historik.

        Uden ``last_changed`` (lokal afprøvning mod en attrap) kan vi ikke
        kende to målinger fra hinanden, og så lærer vi hellere for meget end
        for lidt.
        """
        if stamp is not None and stamp == self._last_learned_stamp:
            return "ignoreret: uændret måling, allerede lært"

        note = self.table.learn(flow_temp, outdoor_temp, measured_cop)
        if not note.startswith("ignoreret"):
            self._last_learned_stamp = stamp
            self._dirty = True
        return note

    @staticmethod
    async def _state(ha: HomeAssistant, entity_id: str) -> State | None:
        if not entity_id:
            return None
        try:
            return await ha.get_state(entity_id)
        except HaError as exc:
            log.warning("%s: %s", entity_id, exc)
            return None

    @classmethod
    async def _number(cls, ha: HomeAssistant, entity_id: str) -> float | None:
        state = await cls._state(ha, entity_id)
        return state.as_float() if state else None

    @classmethod
    async def _power_kw(cls, ha: HomeAssistant, entity_id: str) -> float | None:
        """Effekt i kW, uanset om føleren melder watt eller kilowatt.

        Enheden læses af entitetens egen attribut frem for at antages: ACthor
        melder watt, solvarmen kilowatt, og en faktor tusind det forkerte sted
        ville se ud som et anlæg der yder vanvittigt.
        """
        state = await cls._state(ha, entity_id)
        if state is None:
            return None
        value = state.as_float()
        if value is None:
            return None
        unit = str(state.attributes.get("unit_of_measurement", "")).strip().lower()
        return value / 1000 if unit in ("w", "watt") else value

    async def _round_trip(self, ha: HomeAssistant) -> float:
        """Hvor stor en del af en købt kWh der når ud af batteriet igen.

        Tabene læses af Predbats egne indstillinger i stedet for at skrives
        af. Så er der ét sted de står, og ændrer man dem dér, følger
        genanskaffelsesprisen med. Svarer entiteterne ikke, gælder
        ``prices.py``s standardværdier - det er et par procent, ikke en
        anden beslutning, så det må ikke standse en cyklus.
        """
        losses: list[float] = []
        for entity, fallback in (
            (self.options.entity_inverter_loss, INVERTER_LOSS),
            (self.options.entity_battery_loss, BATTERY_LOSS),
            (self.options.entity_battery_loss_discharge, BATTERY_LOSS_DISCHARGE),
        ):
            value = await self._number(ha, entity) if entity else None
            # Et tab er en brøkdel, ikke en procent. Melder entiteten 4 i
            # stedet for 0,04, ville rundturen blive negativ - og et
            # batteri der leverer mere end det får, er ikke en pris vi
            # skal regne videre på.
            if value is None or not 0 <= value < 1:
                if not self._warned_losses:
                    log.warning(
                        "kunne ikke læse Predbats tab fra %s - regner med "
                        "add-on'ens egne tal",
                        entity or "(ikke sat)",
                    )
                    self._warned_losses = True
                value = fallback
            losses.append(value)
        return round_trip(*losses)

    async def _charge_limit(self, ha: HomeAssistant) -> float | None:
        """Predbats grænse, som en ladetilstand i procent.

        Den skal kunne sammenlignes med planens ``soc_percent``, og de to er
        kun sammenlignelige hvis begge er procent. Melder entiteten kWh, kan
        vi ikke regne om uden batteriets størrelse, og så er det rigtige
        svar ingenting - sagt højt én gang, ikke gættet hver cyklus.
        """
        state = await self._state(ha, self.options.entity_predbat_charge_limit)
        if state is None:
            return None
        value = state.as_float()
        if value is None:
            return None
        unit = str(state.attributes.get("unit_of_measurement", "")).strip().lower()
        if unit not in ("", "%", "percent"):
            if not self._warned_limit_unit:
                log.warning(
                    "%s melder %r og ikke procent - grænsen bruges ikke",
                    self.options.entity_predbat_charge_limit,
                    unit,
                )
                self._warned_limit_unit = True
            return None
        return value

    async def _battery_value(
        self, ha: HomeAssistant, plan: Plan | None = None
    ) -> float | None:
        """Predbats værdi af en kilowatt-time på batteriet, i kr.

        Attributten ``value_per_kwh_now`` i øre. Predbat melder den
        «unavailable» i perioder - den 29. november i to af eftermiddagens
        timer - og et fald til vores egen genanskaffelse midt i en aften er
        selv et spring. Den sidste værdi holdes derfor i
        ``BATTERY_VALUE_HOLD_SECONDS``; den flytter sig kun når timen skifter
        eller morgendagens priser kommer.

        En holdt værdi følger planen: står Predbats tal stille mens nattens
        billige halvtime passerer, lægges stigningen i planens billigste
        import til, ganget op med tabet - samme fremføring som
        ``Plan._battery_value``. Nul og negativ er gyldige svar.
        """
        now = time.time()
        cheapest = plan.cheapest_import if plan is not None else None
        entity_id = self.options.entity_predbat_battery_value
        state = await self._state(ha, entity_id) if entity_id else None
        value = (
            _attribute_number(state.attributes, "value_per_kwh_now")
            if state is not None
            else None
        )
        if value is not None:
            self._battery_value_seen = (value / 100, now, cheapest)
            return value / 100
        if self._battery_value_seen is not None:
            kept, at, then = self._battery_value_seen
            if now - at <= BATTERY_VALUE_HOLD_SECONDS:
                if plan is not None and cheapest is not None and then is not None:
                    return kept + (cheapest - then) / plan.round_trip
                return kept
        return None

    async def _limits(self, ha: HomeAssistant, entity_id: str) -> Limits | None:
        """Predbats grænse som trappe over tid - se ``limit_series``.

        Uden den falder planen tilbage på reserven fra kurven, og det er
        værd at vide: sig det én gang pr. entitet.
        """
        if not entity_id:
            return None
        state = await self._state(ha, entity_id)
        series = limit_series(state.attributes) if state is not None else None
        if series is None and entity_id not in self._warned_limits:
            self._warned_limits.add(entity_id)
            log.warning(
                "%s har ingen grænser i procent under «results» - "
                "reserven findes på kurven i stedet",
                entity_id,
            )
        return series

    @classmethod
    async def _binary(cls, ha: HomeAssistant, entity_id: str) -> bool | None:
        state = await cls._state(ha, entity_id)
        return None if state is None else state.state.strip().lower() == "on"

    async def _read_vessels(self, ha: HomeAssistant | None) -> dict[str, Any]:
        """Varmtvandsbeholder og spa — de to lagre ved siden af buffertankene.

        Begge kalder med samme setpunkt som brugsvandet, så deres tilstand
        forklarer hvorfor varmekurven pludselig springer til 56 °C.
        """
        if ha is None:
            return {}
        return {
            "vvb_top": await self._number(ha, self.options.entity_vvb_top),
            "vvb_bottom": await self._number(ha, self.options.entity_vvb_bottom),
            "spa_temp": await self._number(ha, self.options.entity_spa_temp),
            "spa_target": await self._number(ha, self.options.entity_spa_target),
            "spa_heating": await self._binary(ha, self.options.entity_spa_heater),
        }

    # ------------------------------------------------------------ vejrudsigt

    async def _locked_minutes(self, ha: HomeAssistant) -> int | None:
        """Hvor mange minutter frem elpriserne er endelige.

        Nord Pools dag-i-morgen offentliggøres omkring kl. 13. Indtil da er
        dagen i dag endelig og resten af horisonten en prognose; bagefter
        rækker de endelige priser dagen i morgen ud.

        Sensoren er den brugeren allerede har -
        ``binary_sensor.stromligning_energifyn_tomorrow_available_vat`` - og
        den står «Available» når morgendagen er låst. Ordforrådet er ikke
        Home Assistants eget «on»/«off», så begge dele læses.

        ``None`` betyder «regn alt for låst», altså opførslen fra før. Det er
        svaret både når indstillingen er tom, og når sensoren ikke kan læses:
        et anlæg uden den må ikke holde op med at lade op, fordi en entitet
        er væk.

        Minutterne tæller fra halvtimens start, som planens rækker.
        """
        entity = self.options.entity_prices_locked
        if not entity:
            return None
        state = await self._state(ha, entity)
        if state is None:
            return None
        word = str(state.state).strip().lower()
        if word in ("unknown", "unavailable", "none", ""):
            log.debug("%s står «%s» - regner alle priser for låste", entity, word)
            return None
        tomorrow = word in ("available", "on", "true", "yes")

        # Midnat efter den sidste låste dag. Anlæggets egen tidszone, for
        # det er den elpriserne følger.
        now = datetime.now().astimezone()
        midnight = (now + timedelta(days=2 if tomorrow else 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        base = datetime.fromtimestamp(slot_start(time.time())).astimezone()
        return max(0, int((midnight - base).total_seconds() // 60))

    async def _refresh_forecast(self, ha: HomeAssistant | None) -> None:
        """Hent udsigten, men ikke hvert minut — den ændrer sig i timer."""
        if ha is None or not self.options.entity_weather:
            return
        now = asyncio.get_running_loop().time()
        if (
            self._forecast_at is not None
            and now - self._forecast_at < self.options.forecast_refresh_minutes * 60
        ):
            return

        self._forecast_at = now
        try:
            response = await ha.call_service(
                "weather",
                "get_forecasts",
                {"entity_id": self.options.entity_weather, "type": "hourly"},
            )
        except HaError as exc:
            log.warning("kunne ikke hente vejrudsigten: %s", exc)
            return

        fetched = datetime.now(timezone.utc)
        forecast = Forecast.from_response(
            response, self.options.entity_weather, fetched
        )
        if len(forecast):
            self.forecast = forecast
            self._forecast_wall = fetched.timestamp()
            log.info(
                "vejrudsigt: %d timer frem, %.1f til %.1f grader | korrektion: %s",
                forecast.horizon_minutes / 60,
                min(t for _, t in forecast.points),
                max(t for _, t in forecast.points),
                self.outdoor_bias.note,
            )
        else:
            # Sig hvad der kom tilbage. Stod der bare "kunne ikke læses",
            # var det umuligt at se om entiteten var forkert, eller om svaret
            # havde en anden form end den vi pakker ud.
            keys = sorted(response) if isinstance(response, dict) else type(response).__name__
            log.warning(
                "vejrudsigten fra %s kunne ikke læses - svaret indeholdt %s",
                self.options.entity_weather,
                keys,
            )

    def _plausible_outdoor(self, value: float | None) -> float | None:
        """Udetemperaturen, eller None hvis føleren melder en fejlkode.

        Ét sted, så varmekurven, forbrugskurven, COP-læringen og udsigtens
        korrektion alle står bag den samme grænse. Nibe melder -3276,8 når den
        ikke har en måling, og det tal blev engang lært som et punkt på kurven.
        """
        if value is None or plausible_outdoor(value):
            self._warned_outdoor = False
            return value
        if not self._warned_outdoor:
            log.warning(
                "%s melder %.1f °C - det er ikke en udetemperatur, og den "
                "bruges ikke før føleren melder noget rigtigt igen",
                self.options.entity_outdoor_temp,
                value,
            )
            self._warned_outdoor = True
        return None

    def _logbook_seen(
        self,
        decision: Any,
        command: Any,
        prices: dict[str, Any],
        store: Buffer | None,
        hot_kwh: float | None,
        locked_minutes: int | None,
        solar: dict[str, Any],
        outdoor_temp: float | None,
        balance: Balance | None,
        chosen_low: bool = False,
    ) -> dict[str, Any]:
        """Det planen så ved halvtimens start - logbogens første halvdel.

        Udsigten frem står som lister, én værdi pr. halvtime i horisonten,
        slået op *nu* med de modeller der gælder nu. Det er pointen: en
        genafspilning skal se det beslutningen blev truffet på, ikke det
        dagens modeller ville have sagt.
        """
        rows = max(1, int(self.options.planner_horizon_hours * 2))
        steps = [i * 30 for i in range(rows)]
        low_temp_now = (
            self.curve.predict(outdoor_temp) if outdoor_temp is not None else None
        )
        plan = prices.get("plan")
        price_now = prices.get("price_now")
        base = slot_start(time.time())

        def ahead(fn: Any, digits: int) -> list[Any]:
            return [_round(fn(m), digits) for m in steps]

        return {
            "set": round(time.time()),
            "version": VERSION,
            "kilde": command.source or decision.source,
            "rå_kilde": decision.source,
            # Prognosen Predbat fik, som [minutter frem, kWh, kilde] - se
            # vpbacktest.py. Nu-halvtimen er en måling og står ikke med.
            "vp_prognose": (
                [
                    [int((at - base) / 60), round(kwh, 3), source]
                    for at, source, kwh in self.vp_forecast.slots[:49]
                    if at > base
                ]
                if self.vp_forecast is not None
                else None
            ),
            "styrer": command.acting,
            "lad_op": decision.charge,
            # «lav» er den blok der kører, «lav_valgt» hvad planlæggeren valgte
            # i minuttet - de to er forskellige mens en lav blok venter.
            "lav": decision.low,
            "lav_valgt": chosen_low,
            "lade_temp": _round(decision.charge_temp, 1),
            "lad_kwh": _round(decision.charge_kwh, 2),
            "lovet_kr": _round(decision.saving_kr, 2),
            "ventet_betalt": _round(decision.expected_paid, 3),
            "ventet_ellers": _round(decision.expected_alt, 3),
            "dyrt_om_min": decision.dear_starts_in,
            "dyrt_min": decision.dear_span_minutes,
            "blok": self.charge_plan.note,
            "begrundelse": decision.reason,
            "el_kr": _round(price_now.kr_per_kwh, 4) if price_now is not None else None,
            "vp_varmepris": _round(decision.heat_price, 4),
            "pille_varmepris": _round(decision.pellet_price, 4),
            "låst_min": locked_minutes,
            "plan_stempel": prices.get("plan_stamp"),
            "lager_kwh": _round(store.heat_kwh, 2) if store is not None else None,
            "lager_plads_kwh": (
                _round(store.room_to(self.options.hp_charge_temp), 2)
                if store is not None
                else None
            ),
            "lager_varmt_kwh": _round(hot_kwh, 2),
            "lager_middel": _round(store.mean_temp, 1) if store is not None else None,
            "ude": _round(outdoor_temp, 1),
            "behov_kw": _round(balance.load.kw, 2) if balance is not None else None,
            "sol_forventet_kwh": _round(solar.get("solar_expected"), 2),
            "frem": {
                "minutter": steps,
                "ude": ahead(self._temperature_at, 1),
                "behov_kw": ahead(self._demand_at, 2),
                "cop": ahead(self._cop_at, 2),
                "lade_cop": ahead(self._charge_cop_at, 2),
                "vvb_kwh": ahead(
                    lambda m: self.house_load.vessels.kwh_between(base + m * 60, 0.5),
                    2,
                ),
            },
            # Planen som den kan bygges op igen - genafspilningen regner de
            # samme marginalpriser som beslutningen blev truffet på.
            # Hele planen, ikke kun horisonten: reserven og den billigste
            # genopladning regnes over alle rækker, og afkortet giver den
            # andre priser end beslutningen blev truffet på.
            "plan": plan.to_replay() if plan is not None else None,
            # Hvilken kilde planen kom fra - genafspilningen og selvkontrollen
            # skal kunne skille Predbat-linjer fra Energy-pilot-linjer.
            "plan_kilde": prices.get("plan_source"),
            "net": dataclasses.asdict(prices["grid"]) if prices.get("grid") is not None else None,
            # Det simulatoren af lageret skal have med fra start: pladsen
            # til begge ladetemperaturer, toppen til solvarmen, og den
            # kilde vagten stod ved.
            "lager_lagret_kwh": _round(store.stored_kwh, 2) if store is not None else None,
            "lager_top_plads_kwh": _round(store.peak_headroom_kwh, 2) if store is not None else None,
            "lav_temp": _round(low_temp_now, 1),
            "lager_plads_lav_kwh": (
                _round(store.room_to(low_temp_now), 2)
                if store is not None and low_temp_now is not None
                else None
            ),
            "vagt_kilde": self.guard.committed,
            "behov_faktor": _round(self.demand_factor, 3),
        }

    def _charge_cop_at(self, minutes: int) -> float | None:
        """COP'en ved ladetemperaturen om så mange minutter.

        Samme kæde som ``_cop_at``, men uden varmekurven: setpunktet er
        givet. En blok kører ``hp_charge_temp`` - 56 grader - og det er
        derfor varmen bagefter også kan lave et bad.

        Ikke ``dhw_setpoint``. Den er det setpunkt beholderen *kalder* med, og
        på anlægget her står den på 53. De to stod som ét i et døgn, og
        så blev COP'en slået op tre grader for lavt og pladsen målt til en
        temperatur lavere end den blokken når.
        """
        temp = self._temperature_at(minutes)
        if temp is None:
            return None
        return self.table.lookup(self.options.hp_charge_temp, temp).cop

    def _temperature_at(self, minutes: float) -> float | None:
        """Udsigtens temperatur i en af planens rækker.

        Planlæggerens minutter tæller fra halvtimens start; udsigtens fra da
        den blev hentet. Uden omregningen kunne COP og husforbrug blive læst
        af et punkt der lå op til en time forkert: op til en halvtime for hvor
        langt vi er inde i halvtimen, og op til en halvtime for hvor gammel
        udsigten er.

        Og oversat til BT1: alt der slås op med tallet, er lært på
        BT1-gennemsnittet, ikke på vejrtjenestens temperatur - se
        outdoorbias.py.
        """
        temp = self._forecast_from(slot_start(time.time()), minutes)
        if temp is None:
            return None
        return temp + self.outdoor_bias.correction(minutes)

    def _forecast_from(self, wall: float, minutes: float) -> float | None:
        """Udsigtens rå tal så mange minutter efter vægurstiden ``wall``."""
        if self._forecast_wall is not None:
            minutes = minutes + (wall - self._forecast_wall) / 60
        return self.forecast.temperature_at(minutes)

    def _block_target_met(
        self,
        decision: Any,
        store: Any,
        hot_kwh: float | None,
        dhw_kwh_over: Any,
        dhw_input_for: Any,
        demand_kw: float | None,
    ) -> bool | None:
        """Lagerets mål for den blok der er lagt - se ``_block_target``.

        Uden en automatisk blok er der intet stræk at måle mod, og så gælder
        planlæggerens eget svar som før.
        """
        block = self.charge_plan.block
        if block is None or block.manual:
            return _store_covers(decision)
        # Den lave måles kun på rumvarmen, men varmtvandet tælles stadig, så
        # badets del af lageret ikke regnes som rumvarme - se ``_covers``.
        return _block_target(
            self.planner,
            block,
            time.time(),
            store is not None,
            stored_kwh=store.stored_kwh if store is not None else None,
            hot_kwh=hot_kwh,
            dhw_kwh_over=dhw_kwh_over,
            dhw_input_for=None if block.low else dhw_input_for,
            demand_kw=demand_kw,
            demand_kw_at=self._demand_at,
        )

    def _charge_temp(self, decision: Any) -> float:
        """Den temperatur lageret lades til - og er fuldt ved.

        Den lagte blok går forud for planlæggerens svar: kører en lav blok,
        er den fuld ved sin egen temperatur, også hvis planlæggeren i dette
        minut ville foretrække den høje.
        """
        block = self.charge_plan.block
        if block is not None and not block.manual:
            if block.low and block.temp is not None:
                return block.temp
            return self.options.hp_charge_temp
        if getattr(decision, "low", False) and decision.charge_temp is not None:
            return decision.charge_temp
        return self.options.hp_charge_temp

    def _demand_at(self, minutes: int) -> float | None:
        """Hvad huset ventes at trække om så mange minutter.

        Samme kæde som ``_cop_at``, men den korte ende af den: forudsagt
        temperatur gennem den indlærte forbrugskurve. Udsigten klemmer fast
        på yderpunkterne i stedet for at svare ingenting, så når der
        overhovedet er en udsigt, er der også et svar - og kurven svarer kun
        ``None`` før den har lært sit første punkt.

        Den målte værdi står med vilje ikke her. Den hører til nuet, og
        det her er en udsigt - se ``Planner._displaced_kwh``.
        """
        temp = self._temperature_at(minutes)
        if temp is None:
            return None
        predicted = self.house_load.curve.predict(temp)
        # Rettet efter hvor meget udsigten plejer at ramme ved siden af - se
        # demandfix.py. 1 indtil der er data nok.
        return None if predicted is None else predicted * self.demand_factor

    def _house_measured(self, now: float) -> float | None:
        """Husets forbrug målt på lageret - kun en frisk og *ren* måling.

        Ren som i kurvens: i de vinduer hvor bad eller spa er trukket fra
        efter skøn, lærer kurven ikke, og så må behovets faktor heller ikke
        sammenligne med dem. Spaen kører hver dag kl. 12-17, og et skævt skøn
        ville gå lige ind i faktoren (gennemgangen den 24. november).
        """
        load = self.house_load
        if load.kw is None or load.measured_at is None or load.modelled:
            return None
        return load.kw if now - load.measured_at <= MAX_AGE_MINUTES * 60 else None

    @property
    def demand_factor(self) -> float:
        return self.demand.factor if self.options.demand_correction_enabled else 1.0

    def _night_due(self, now: float) -> str | None:
        """Er det tid til nattens gennemgang? Første cyklus efter ``NIGHTLY_HOUR``."""
        local = datetime.fromtimestamp(now)
        if local.hour < NIGHTLY_HOUR:
            return None
        night = local.strftime("%Y-%m-%d")
        if night == self._night:
            return None
        self._night = night
        path = self.logbook.path
        if path is None or not path.exists():
            return None
        return night

    def _nightly(self, night: str) -> None:
        """Nattens gennemgang: behovets faktor - se demandfix.py.

        Kører i en tråd for sig og efter flagene er skrevet. En fejl her må
        aldrig vælte cyklussen.

        Den natlige justering af knapperne (genafspilning mod en simulator af
        lageret) blev bygget og gennemgået to gange den 24. november, og
        parkeret på branchen ``simulator-parkeret``: gevinsten var få kroner om
        måneden, og simulatoren var ikke troværdig nok til at handle på.
        """
        path = self.logbook.path
        try:
            rows = read_rows(path)
        except Exception:  # noqa: BLE001 - nattens gennemgang vælter aldrig en cyklus
            log.exception("nattens gennemgang: logbogen kunne ikke læses")
            return
        try:
            self.demand.nightly(rows, night)
            log.info("behovets faktor: %s", self.demand.note)
        except Exception:  # noqa: BLE001
            log.exception("nattens gennemgang: behovets faktor fejlede")
        self._backtest(rows)

    def _startup_backtest(self, path: Any) -> None:
        """Efterprøvningen ved opstart, så siden ikke står tom til natten."""
        try:
            rows = read_rows(path)
        except Exception:  # noqa: BLE001
            log.exception("efterprøvningen af VP-prognosen: logbogen kunne ikke læses")
            return
        self._backtest(rows)

    def _backtest(self, rows: list[dict[str, Any]]) -> None:
        """VP-prognosen mod målt strøm - se vpbacktest.py. Kører i en tråd."""
        try:
            self.vp_backtest.nightly(rows)
            self.status["vp_backtest"] = self.vp_backtest.to_status()
            self.status["vp_backtest_note"] = self.vp_backtest.note
            log.info("VP-prognosen efterprøvet: %s", self.vp_backtest.note)
        except Exception:  # noqa: BLE001
            log.exception("efterprøvningen af VP-prognosen fejlede")

    async def _read_radiators(self, ha: HomeAssistant | None) -> list[RoomState]:
        """Rummenes termostater og ventiler. Tom uden HA eller uden rum."""
        if ha is None:
            return []
        out = []
        for room in self.radiator_rooms:
            state = await self._state(ha, room.climate)
            openings = [await self._number(ha, v) for v in room.valves]
            out.append(room_state(
                room.name,
                state.state if state is not None else None,
                state.attributes if state is not None else None,
                openings,
            ))
        return out

    @staticmethod
    def _room_heating_power(
        hp_power: float | None, dhw: bool | None, spa: bool | None, charging: bool
    ) -> float | None:
        """Varmepumpens strøm til rumvarme efter kurven.

        0 under varmt vand, spa og opladning - de kører ved deres egne
        temperaturer, og en lavere kurve ændrer ikke dem. Ukendt
        varmtvandsflag er ukendt, ikke rumvarme.
        """
        if hp_power is None or not math.isfinite(hp_power):
            return None
        if dhw is None:
            return None
        if dhw or spa or charging:
            return 0.0
        return max(0.0, hp_power)

    def _cop_at(self, minutes: int) -> float | None:
        """COP om så mange minutter, hele vejen gennem kæden.

        Forudsagt temperatur -> varmekurven giver setpunktet -> COP-tabellen
        giver virkningsgraden. Uden udsigt er der intet svar, og planlæggeren
        falder tilbage på den COP vi har nu.
        """
        temp = self._temperature_at(minutes)
        if temp is None:
            return None
        setpoint = self.curve.predict(temp)
        if setpoint is None:
            return None
        return self.table.lookup(setpoint, temp).cop

    # ---------------------------------------------------------------- pris

    async def _read_prices(
        self, ha: HomeAssistant | None, lookup: Any
    ) -> dict[str, Any]:
        """Marginalprisen nu og fremad, og hvad varmen dermed koster.

        Planen kommer fra den kilde ``plan_source`` vælger - Predbat eller
        Energy-pilot. Den anden regnes også, når den kan læses, men kun til
        sammenligningen under ``plan_compare``: den afgør intet.
        """
        if ha is None:
            return {}

        primary = self.options.plan_source
        other = "predbat" if primary == "energy_pilot" else "energy_pilot"
        read = await self._read_plan(ha, primary)
        if read is None:
            return {}
        # Den anden kilde afgør intet, så den må heller ikke kunne vælte den
        # rigtige pris. Én linje i loggen, og cyklussen kører videre.
        try:
            compare = await self._read_plan(ha, other, quiet=True)
        except Exception as exc:  # noqa: BLE001 - kun til visning
            log.debug("sammenligningen med %s fejlede: %s", other, exc)
            compare = None
        plan, stamp = read

        # Rækker planen længere end vi kigger, ser vi ikke enden på det
        # dyre. Så bliver strækket afkortet, behovet for lille, og blokken
        # for kort - og intet siger det. Sig det én gang.
        if plan.horizon_minutes > self.planner.horizon_minutes and not self._warned_horizon:
            self._warned_horizon = True
            log.warning(
                "planen rækker %.0f timer, men horisonten er %.0f - "
                "det dyre stræk bliver afkortet, og opladningen for lille. "
                "Sæt planner_horizon_hours op i add-on'ens indstillinger.",
                plan.horizon_minutes / 60,
                self.planner.horizon_minutes / 60,
            )

        measured = Grid(
            battery_power=await self._number(ha, self.options.entity_battery_power) or 0.0,
            grid_power=await self._number(ha, self.options.entity_grid_power) or 0.0,
            pv_power=await self._number(ha, self.options.entity_pv_power) or 0.0,
            inverter_ac=await self._number(ha, self.options.entity_inverter_ac) or 0.0,
        )
        # Gulvet er Predbats grænse lige nu - den Predbat har skrevet til
        # inverteren. Energy-pilot har ingen sådan entitet; dens hold står i
        # planens egen trappe (``Plan.from_energy_pilot``), og en Predbat-
        # grænse lagt oven på den ville være en anden plans gulv.
        predbat_floor = await self._charge_limit(ha)

        def grid_for(source: str) -> Grid:
            return replace(
                measured,
                discharge_floor=predbat_floor if source == "predbat" else None,
            )

        grid = grid_for(primary)
        now = plan.marginal(0, grid=grid)
        if now is None:
            return {}

        # Predbats egen tilstand lige nu. Planens rækker bruger samme
        # ordforråd pr. halvtime, så den her er den eneste måde at se hvad
        # *dette* anlægs Predbat faktisk skriver - i stedet for at gætte på
        # dokumentationen. Siger de to noget forskelligt om den halvtime vi
        # står i, er det os der læser planen forkert.
        status = await self._state(ha, self.options.entity_predbat_status)
        if status is not None and plan.slots and primary == "predbat":
            self._check_predbat_status(status.state, plan.slots[0], now)

        return {
            "plan": plan,
            # Hvornår planen sidst blev regnet. Den flytter sig hver gang, og
            # det er den takt en blok skal lægges i - se ``ChargePlan.update``.
            "plan_stamp": stamp,
            "plan_source": primary,
            "plan_compare": self._compare_safely(
                other, compare, plan, grid, grid_for(other)
            ),
            "price_now": now,
            "grid": grid,
            # Kun når Predbat er kilden. Ellers er det status for en plan der
            # ikke bruges, og den ville stå på elpris-sensoren som om den var.
            "predbat_status": (
                status.state if status is not None and primary == "predbat" else None
            ),
            "heat_price": self.planner.heat_price(
                now.kr_per_kwh, lookup.cop if lookup is not None else None
            ),
            "pellet_price": self.options.pellet_kwh_price,
        }

    async def _read_plan(
        self, ha: HomeAssistant, source: str, quiet: bool = False
    ) -> tuple[Plan, str | None] | None:
        """Planen fra én kilde, rettet ind efter halvtimen vi står i.

        Svaret er planen og dens tidsstempel - den takt en blok bekræftes i,
        se ``ChargePlan.update``. ``None`` når kilden ikke kan læses, er for
        gammel eller er tom. ``quiet`` er sammenligningen: den må ikke fylde
        loggen med advarsler om en kilde der ikke bruges.
        """
        entity_id = (
            self.options.entity_energy_pilot
            if source == "energy_pilot"
            else self.options.entity_predbat_plan
        )
        name = "Energy-pilots" if source == "energy_pilot" else "Predbats"
        if not entity_id:
            return None
        state = await self._state(ha, entity_id)
        if state is None:
            return None

        # En forældet plan er farligere end ingen plan: priserne ser
        # gyldige ud, så vagten går igennem alle porte på tal fra et
        # andet tidspunkt.
        #
        # Energy-pilot skriver kun sin sensor når noget har ændret sig. Det
        # gør planen ved hver omregning - ladetilstand og forbrug flytter
        # sig - så en sensor der står stille i en time, er en Energy-pilot
        # der er gået i stå.
        age = state.age_seconds()
        if age is not None and age > self.options.plan_max_age_minutes * 60:
            if not quiet:
                log.warning("%s plan er %.0f min gammel - regner uden den", name, age / 60)
            return None

        # Række 0 er den halvtime planen stod i da den blev regnet. Lige
        # efter et halvtimeskift er det den forrige, og planens minutter
        # tæller fra den halvtime vi står i - se ``Plan.aligned``.
        trip = await self._round_trip(ha)
        if source == "energy_pilot":
            # Rundturen læses stadig af Predbats tal: de beskriver det samme
            # fysiske batteri, og uden dem bruges add-on'ens egne.
            soc_now = (
                await self._number(ha, self.options.entity_battery_soc)
                if self.options.entity_battery_soc
                else None
            )
            if soc_now is not None and not 0 <= soc_now <= 100:
                soc_now = None
            plan = (
                Plan.from_energy_pilot(
                    state.attributes,
                    trip=trip,
                    empty_percent=self.options.battery_empty_percent,
                    soc_now=soc_now,
                    warn=not quiet,
                )
                .aligned(slot_start(time.time()))
                .with_soc_now(soc_now)
            )
            # Energy-pilot har ingen pendant til Predbats batteriværdi;
            # uden den regnes genanskaffelsen af planen selv.
        else:
            plan = Plan.from_predbat(
                state.attributes,
                trip=trip,
                empty_percent=self.options.battery_empty_percent,
                charge_limits=await self._limits(ha, self.options.entity_predbat_charge_limit),
                export_limits=await self._limits(ha, self.options.entity_predbat_export_limit),
                warn=not quiet,
            ).aligned(slot_start(time.time()))
            plan = plan.with_battery_value(await self._battery_value(ha, plan))
        if not len(plan):
            if not quiet:
                log.warning("kunne ikke læse %s plan fra %s", name, entity_id)
            return None
        stamp = state.last_updated or state.last_changed
        if source == "energy_pilot":
            stamp = _five_minutes(stamp)
        return plan, stamp

    def _compare_safely(self, *args: Any) -> dict[str, Any] | None:
        """``_plan_compare``, men en fejl i den vælter ikke cyklussen."""
        try:
            return self._plan_compare(*args)
        except Exception as exc:  # noqa: BLE001 - kun til visning
            log.debug("sammenligningen fejlede: %s", exc)
            return None

    @staticmethod
    def _plan_compare(
        source: str,
        read: tuple[Plan, str | None] | None,
        plan: Plan,
        grid: Grid,
        their_grid: Grid,
    ) -> dict[str, Any] | None:
        """Den anden kildes priser ved siden af de rigtige - kun til visning.

        Samme halvtimer og samme målinger, så forskellen er planerne og
        intet andet. Uden en anden kilde er der intet at sammenligne.
        """
        if read is None:
            return None
        theirs, stamp = read
        rows = []
        for hours in (0, 2, 4, 6, 12):
            ours = plan.marginal(hours * 60, grid=grid if hours == 0 else None)
            them = theirs.marginal(hours * 60, grid=their_grid if hours == 0 else None)
            rows.append(
                {
                    "timer": hours,
                    "her": _round(ours.kr_per_kwh, 3) if ours is not None else None,
                    "her_hvorfor": ours.reason if ours is not None else None,
                    "der": _round(them.kr_per_kwh, 3) if them is not None else None,
                    "der_hvorfor": them.reason if them is not None else None,
                }
            )
        return {
            "kilde": source,
            "tidsstempel": stamp,
            "horisont_timer": round(theirs.horizon_minutes / 60, 1),
            "rækker": rows,
            "plan": theirs.to_raw(),
        }

    @staticmethod
    def _status_mode(text: str) -> str | None:
        """Predbats statustekst oversat til de samme tre udfald som planen.

        Statussen er en sætning — «Hold charging» — hvor planens celle er ét
        ord: «holdchrg». Derfor delstrenge her, hvor planen har en tabel.
        Rækkefølgen er ikke til pynt: «Discharging» indeholder «charg».

        Et ord vi ikke tør oversætte, giver ``None``, og så siges der
        ingenting. En kontrol der gætter, er værre end ingen kontrol.
        """
        if "dischrg" in text or "discharg" in text:
            return DISCHARGE
        if "exp" in text:
            return EXPORT
        # «Freeze charging» er Demand på det her anlæg: freeze charge er slået
        # fra, og natten til den 18. oktober kl. 00:00-00:10 stod statussen
        # der, mens batteriet leverede. Samme fejl som «frzchrg» i planen -
        # se ``prices._STATES``. Den skal stå før «charg» nedenfor.
        if ("freeze" in text or "frz" in text) and ("charg" in text or "chrg" in text):
            return DISCHARGE
        if "chrg" in text or "charg" in text or "hold" in text:
            return LOCKED
        if "freeze" in text or "frz" in text:
            return LOCKED
        if "demand" in text:
            return DISCHARGE
        return None

    def _check_predbat_status(
        self, status: str, slot: Any, price: Any = None
    ) -> None:
        """Siger Predbat og vores læsning af planen det samme om nu?

        Kun en kontrol - der styres ikke efter den. Men er de uenige om
        indeværende halvtime, læser vi planens tilstandsstrenge forkert, og
        så er hver eneste pris i horisonten et gæt. Det skal stå i loggen,
        ikke opdages en vinter senere.
        """
        text = (status or "").strip().lower()
        if not text or text in ("unknown", "unavailable"):
            return
        theirs = self._status_mode(text)
        # Sammenlign med det vi faktisk regner med, ikke med rækkens rå ord.
        # «holdchrg» låser batteriet ved Predbats charge limit, men ligger
        # ladetilstanden over grænsen, aflader inverteren ned til den - og
        # så siger Predbat «Demand» med rette, og vi prissætter halvtimen som
        # batteri. Kl. 00:20 den 18. oktober advarede kontrollen om netop
        # det, mens begge sider var enige om at strømmen kom fra batteriet.
        ours = slot.mode
        if ours == LOCKED and getattr(price, "source", None) == BATTERY:
            ours = DISCHARGE
        # En frossen eksport - «frzexp», «holdexp» - sælger kun solens
        # overskud, og inverteren dækker huset fra batteriet. Den prissættes
        # som afladning, så «Demand» er enig med os. Kl. 08:00 og 14:00 den
        # 11. november advarede kontrollen om netop det.
        if ours == EXPORT and getattr(slot, "frozen", False):
            ours = DISCHARGE
        if theirs == ours:
            # Enige igen: næste uenighed skal siges, også med samme tekst.
            # Her blev ``_last_status_warning`` aldrig nulstillet, og efter
            # første «Demand» tav enhver senere Demand-uenighed i hele
            # processens levetid - også den farlige, hvor vi regner med
            # nettet mens batteriet leverer (gennemgangen den 18. oktober).
            self._last_status_warning = None
            return
        if theirs is None:
            return
        if text != self._last_status_warning:
            log.warning(
                "Predbat siger %r, men planens første række %r læses som "
                "%s - tjek tilstandsstrengene",
                status,
                slot.state,
                ours,
            )
            self._last_status_warning = text

    async def _publish_price(
        self,
        ha: HomeAssistant,
        prices: dict[str, Any],
        decision: Any = None,
        command: Any = None,
    ) -> None:
        price = prices["price_now"]
        plan: Plan = prices["plan"]

        attributes: dict[str, Any] = {
            "friendly_name": "Varmeopt elpris",
            "unit_of_measurement": "kr/kWh",
            "state_class": "measurement",
            "icon": "mdi:cash-clock",
            "begrundelse": price.reason,
            # Samme hold-note som på beslutningen. Den her sensor udgiver
            # de samme to varmepriser, så modsigelsen mellem tilstand og
            # tal ville ellers stå uforklaret to steder i stedet for ét.
            "kilde_grund": self._held_reason(decision, command)
            if decision is not None
            else None,
            "vp_varmepris": _round(prices.get("heat_price"), 3),
            "pille_varmepris": round(prices["pellet_price"], 3),
            "horisont_timer": round(plan.horizon_minutes / 60, 1),
            "predbat_status": prices.get("predbat_status"),
        }

        for hours in (2, 4, 6):
            ahead = plan.marginal(hours * 60)
            if ahead is not None:
                attributes[f"om_{hours}t"] = round(ahead.kr_per_kwh, 3)
                attributes[f"om_{hours}t_hvorfor"] = ahead.reason

        # Samme opslag som blokken lægges efter - med målingen og kun fra
        # nettet - så siden ikke viser et vindue blokken ikke må bruge.
        window = plan.cheapest_window(
            int(self.options.hp_min_runtime_minutes),
            grid=prices.get("grid"),
            grid_only=True,
        )
        if window is not None:
            start, average = window
            attributes["billigste_vindue_om_min"] = _round(self._from_now(start), 0)
            attributes["billigste_vindue_pris"] = round(average, 3)

        await ha.set_state(SENSOR_PRICE, round(price.kr_per_kwh, 3), attributes)

    async def _safely(self, what: str, coro: Any) -> None:
        """Kør en udgivelse, men lad den ikke vælte de andre.

        Før lå de seks skrivninger i én kæde, så en enkelt ``HaError`` i den
        første afbrød resten — inklusive beslutningsflaget, som er den ene der
        er sikkerhedskritisk.
        """
        try:
            await coro
        except HaError as exc:
            log.warning("kunne ikke udgive %s: %s", what, exc)

    async def release_control(self, ha: HomeAssistant) -> None:
        """Sæt begge flag falske, så Node-RED tager over igen.

        Kaldes ved nedlukning. De to skrives hver for sig og med hver sin
        fejlhåndtering: lå de i samme forsøg, ville en fejl på det
        første betyde at det andet aldrig blev sluppet — og så ville et
        stop efterlade præcis den frosne kommando det hele er til for at
        undgå.

        Opladningen slippes først, for den er den farligste at efterlade
        tændt. En frossen kilde ville bare fortsætte som den kørte; et
        frossent "lad op" ville blive ved med at fylde tankene efter vi er
        holdt op med at kunne se på dem.
        """
        self.guard.release()

        await self._release_one(
            ha,
            SENSOR_CHARGE_LOW,
            "off",
            {
                "friendly_name": "Varmeopt lad op lav",
                "icon": "mdi:battery-charging-medium",
                "styrer": False,
                "begrundelse": "add-on'en er stoppet",
            },
        )
        await self._release_one(
            ha,
            SENSOR_CHARGE,
            "off",
            {
                "friendly_name": "Varmeopt lad op",
                "icon": "mdi:battery-charging-high",
                "styrer": False,
                "begrundelse": "add-on'en er stoppet",
            },
        )
        # Den kilde entiteten stod på, ikke planlæggerens rå svar - ellers
        # ville et stop selv være et tilstandsskifte i HA's historik.
        # ``release()`` ovenfor har ryddet vagtens binding, men kommandoen fra
        # sidste cyklus står stadig i status og bærer kilden. Nøglen mangler
        # helt hvis vi stopper før første cyklus er færdig.
        decision = self.status.get("decision")
        command = self.status.get("command")
        last = command.source if command is not None else None
        if last is None and decision is not None:
            last = decision.source
        await self._release_one(
            ha,
            SENSOR_DECISION,
            last if last is not None else "ukendt",
            {
                "friendly_name": "Varmeopt beslutning",
                "icon": "mdi:scale-balance",
                "styrer": False,
                "styr_til": None,
                "styring_grund": "add-on'en er stoppet",
                "begrundelse": "add-on'en er stoppet",
            },
        )

        # Til sidst prognosen til Predbat - efter de to flag, der er de
        # farlige at efterlade. Den står ellers frosset på det sidst udgivne, og
        # Predbat har ingen aldersgrænse. Varmepumpe overalt er den sikre
        # side: Node-RED kører pumpen, når vi ikke gør.
        if self._vp_inputs is not None:
            try:
                await self._publish_vp_forecast(
                    ha, vpforecast.fallback(replace(self._vp_inputs, now=time.time()))
                )
            except Exception as err:  # noqa: BLE001 - et stop må ikke fejle her
                log.warning("kunne ikke skrive tilbagefaldet til vp-prognosen: %s", err)

    async def _release_one(
        self, ha: HomeAssistant, entity: str, state: Any, attributes: dict[str, Any]
    ) -> None:
        """Slip ét flag. Fejler det, er der ikke mere vi kan gøre end at råbe."""
        try:
            await ha.set_state(entity, state, attributes)
            log.info("gav slip på %s", entity)
        except HaError as exc:
            log.error(
                "KUNNE IKKE give slip på %s: %s - den kan stå med styrer=true",
                entity,
                exc,
            )

    async def _publish_charge(
        self, ha: HomeAssistant, decision: Any, command: Any
    ) -> None:
        """Opladningen som et flag, ikke som en attribut.

        Tilstanden er ``on``/``off`` som ethvert andet binary_sensor, så den
        kan spørges direkte i stedet for at skulle graves ud af
        beslutningens attributter.

        **Samme regel som på beslutningen:** tilstanden er hvad
        planlæggeren *vil*, og ``styrer`` siger om det må følges. De to er
        med vilje adskilt — flaget skal kunne ses også mens styringen er
        slået fra, ellers kan man ikke vurdere planen inden man kobler den
        til. Følg det kun når ``styrer`` er sand, præcis som med kilden.
        """
        high = decision.charge and not decision.low
        low = decision.charge and decision.low
        writes = [
            (
                SENSOR_CHARGE_LOW,
                low,
                {
                    "friendly_name": "Varmeopt lad op lav",
                    "icon": "mdi:battery-charging-medium",
                    "styrer": command.acting,
                    "begrundelse": decision.reason,
                    # Til UVR'ens «lad til nederste føler ved aktuelt fremløb».
                    # Temperaturen står her så det kan ses hvad planen regnede
                    # med; UVR'en bruger sin egen kurve.
                    "mål_temp": _round(decision.charge_temp, 1) if low else None,
                    "lad_kwh": _round(decision.charge_kwh, 1) if low else None,
                    "plan": self.charge_plan.note,
                },
            ),
            (
                SENSOR_CHARGE,
                high,
                {
                    "friendly_name": "Varmeopt lad op",
                    "icon": "mdi:battery-charging-high",
                    # Samme port som på beslutningen. Uden den ville flaget se
                    # ud som en ordre selv når ingen har lov at give den.
                    "styrer": command.acting,
                    "begrundelse": decision.reason,
                    "lad_kwh": _round(decision.charge_kwh, 1) if high else None,
                    "besparelse_kr": _round(decision.saving_kr, 2) if high else None,
                    "vindue_min": _round(self._from_now(decision.window_minutes), 0),
                    # Blokken: hvornår den ligger, og hvor meget den er sat til.
                    # Opladningen er planlagt én gang og køres én gang - se
                    # charge.py - så det her er et skema og ikke et øjebliksbud.
                    "plan": self.charge_plan.note,
                    "starter_om_min": _round(self._charge_minutes()[0], 0),
                    "slutter_om_min": _round(self._charge_minutes()[1], 0),
                },
            ),
        ]
        # **Det flag der skal slukkes, skrives først, og hvert for sig.** Lå
        # de i ét forsøg, kunne en fejl på det første efterlade det andet
        # tændt - og i en uheldig rækkefølge stå med begge tændt i HA. Kan et
        # flag ikke slukkes, tændes det andet ikke: hellere ingen opladning
        # i et minut end to ordrer til UVR'en på én gang.
        failed_off = False
        for entity, on, attributes in sorted(writes, key=lambda w: w[1]):
            if on and failed_off:
                log.warning(
                    "tænder ikke %s - det andet ladeflag kunne ikke slukkes", entity
                )
                continue
            try:
                await ha.set_state(entity, "on" if on else "off", attributes)
            except HaError as exc:
                log.warning("kunne ikke udgive %s: %s", entity, exc)
                if not on:
                    failed_off = True

    @staticmethod
    def _held_reason(decision: Any, command: Any) -> str:
        """Begrundelsen, med vagtens hold sat bagpå når den holder.

        Uden det her ville sensoren stå på ``pillefyr`` med teksten
        "VP 0.55 < pille 0.71" ved siden af, og det er værre end at vippe:
        tallene i attributterne beskriver stadig det rå svar, så der skal
        stå hvorfor tilstanden er en anden.
        """
        reason = decision.reason
        if command is None or command.source in (None, decision.source):
            return reason
        return f"{reason} — {command.reason}"

    async def _publish_decision(
        self, ha: HomeAssistant, decision: Any, command: Any
    ) -> None:
        await ha.set_state(
            SENSOR_DECISION,
            # Den kilde vagten står ved - ikke planlæggerens rå svar.
            #
            # Det er entitetens *tilstand*, og den er det Node-RED hænger
            # sin ``server-state-changed`` på. Stod den på det rå svar,
            # ville en enkelt cyklus med støj være et tilstandsskifte i
            # HA's historik: den 10. september blev det til fjorten på seks
            # timer. Det rå svar står i ``rå_kilde``, så man stadig kan
            # se hvad planlæggeren ville have sagt.
            command.source if command.source is not None else decision.source,
            {
                "friendly_name": "Varmeopt beslutning",
                "icon": "mdi:scale-balance",
                "begrundelse": self._held_reason(decision, command),
                "rå_kilde": decision.source,
                # Node-RED skal kun følge os når "styrer" er sand.
                # Ellers bruger den sin egen logik, og det er meningen.
                "styrer": command.acting,
                "styr_til": command.source,
                "styring_grund": command.reason,
                "vp_varmepris": _round(decision.heat_price, 3),
                "pille_varmepris": round(decision.pellet_price, 3),
                "lad_op": decision.charge and not decision.low,
                "lad_op_lav": decision.charge and decision.low,
                "lad_kwh": _round(decision.charge_kwh, 1),
                "besparelse_kr": _round(decision.saving_kr, 2),
                "vindue_min": _round(self._from_now(decision.window_minutes), 0),
            },
        )

    # ------------------------------------------------------------- solvarme

    async def _read_solar(
        self, ha: HomeAssistant | None, buffer: Buffer | None
    ) -> dict[str, Any]:
        """Følg døgnet, lær af det når det er slut, og forudsig resten af i dag."""
        if ha is None:
            return {}

        remaining = await self._number(ha, self.options.entity_solcast_remaining)
        tomorrow = await self._number(ha, self.options.entity_solcast_tomorrow)
        today = await self._number(ha, self.options.entity_solar_today)

        now = datetime.now().astimezone()
        # Mætningen skal ses undervejs. Ved midnat er tankene kølet af, og
        # en dag hvor solen bankede mod et fuldt lager ville se normal ud.
        #
        # Og den skal måles mod det *fysiske* loft. Stod der
        # above_heatpump_ceiling, ville hver eneste god soldag blive kasseret,
        # for solen presser rutinemæssigt tankene forbi varmepumpens 60 °C -
        # og det er netop de dage der bærer information.
        full_now = buffer.at_peak_ceiling if buffer is not None else False
        finished = self.solar_day.observe(
            now.strftime("%Y-%m-%d"), now.hour, remaining, today, store_full=full_now
        )

        note = None
        if finished is not None:
            thermal, forecast, date, saturated = finished
            day_of_year = datetime.strptime(date, "%Y-%m-%d").timetuple().tm_yday
            note = self.solar.learn(thermal, forecast, day_of_year, store_was_full=saturated)
            # En dag der ikke ligner modellen, skal råbes op. Se ``learn``.
            skriv = log.warning if note.startswith(SUSPICIOUS) else log.info
            skriv("solvarme, døgnet %s: %s", date, note)
            self._dirty = True

        day_of_year = now.timetuple().tm_yday
        expected = self.solar.expected_kwh(remaining, day_of_year)
        expected_tomorrow = self.solar.expected_kwh(tomorrow, day_of_year + 1)

        may_charge = worth_starting = None
        if expected is not None and buffer is not None:
            # Det varmepumpen kan lade uden at tage plads fra solen.
            may_charge = max(0.0, buffer.headroom_kwh - expected)
            # Men er der mindre plads end ét minimumstræk fylder, er svaret
            # "lad være". En start der straks følges af et stop er slid
            # uden udbytte.
            worth_starting = may_charge >= self.options.min_charge_kwh

        return {
            "solar_today": today,
            "solar_pv_remaining": remaining,
            "solar_pv_tomorrow": tomorrow,
            "solar_expected": expected,
            "solar_expected_tomorrow": expected_tomorrow,
            "solar_may_charge": may_charge,
            "solar_worth_starting": worth_starting,
            "solar_min_charge": self.options.min_charge_kwh,
            "solar_scale": self.solar.scale,
            "solar_days": self.solar.days,
            "solar_note": note,
        }

    # -------------------------------------------------------------- balance

    async def _read_balance(
        self,
        ha: HomeAssistant | None,
        measured_cop: float | None,
        fallback_kw: float | None = None,
    ) -> Balance | None:
        """Hvad huset trækker ud, og hvad de fire kilder lader ind."""
        if ha is None:
            return None

        load = Load(
            flow=await self._number(ha, self.options.entity_flow_measured),
            ret=await self._number(ha, self.options.entity_ch_return),
            litres_per_hour=await self._number(ha, self.options.entity_ch_flow_rate),
            meter_floor=self.options.ch_flow_meter_floor,
            fallback_kw=fallback_kw,
        )

        # Varmepumpens ydelse måles nu direkte. Før blev den udledt af
        # elforbrug gange målt COP — det var rigtigt regnet, men det bandt
        # hele energiregnskabet til COP-føleren, og tanktemperaturen kunne
        # ikke træde i stedet: solvarmen lader de samme tanke, så solen ville
        # blive krediteret varmepumpen.
        hp_power = await self._power_kw(ha, self.options.entity_hp_power)
        hp_heat = await self._power_kw(ha, self.options.entity_hp_heat)
        derived = (
            hp_power * measured_cop
            if hp_power is not None and measured_cop is not None and measured_cop > 0
            else None
        )
        heatpump_kw = hp_heat if hp_heat is not None else derived
        self._hp_cop = self._check_hp_cop(hp_power, hp_heat, measured_cop)

        return Balance(
            load=load,
            hp_power_kw=hp_power,
            solar_kw=await self._power_kw(ha, self.options.entity_solar_power),
            element_kw=await self._power_kw(ha, self.options.entity_element_power),
            boiler_kw=await self._power_kw(ha, self.options.entity_boiler_power),
            heatpump_kw=heatpump_kw,
            # Kører pumpen uden at vi kan sige hvad den laver, mangler der en
            # kilde i summen, og en energibalance bygget på den ville
            # tilskrive huset varmen. Måles ydelsen direkte, sker det ikke
            # længere fordi COP-føleren tier.
            inputs_known=not (
                hp_power is not None and hp_power > 0.05 and heatpump_kw is None
            ),
        )

    def _check_hp_cop(
        self,
        power_kw: float | None,
        heat_kw: float | None,
        measured_cop: float | None,
    ) -> float | None:
        """Anlæggets to tal mod dets egen COP-føler.

        ``varmeydelse / elforbrug`` *er* COP'en. Er den påfaldende langt fra
        det føleren melder, måler føleren noget andet end vi tror — og hele
        COP-tabellen er bygget på den. Det skal siges højt én gang pr. ny
        uenighed, ikke opdages en vinter senere.
        """
        if not power_kw or power_kw <= 0.2 or heat_kw is None or heat_kw <= 0:
            return None
        implied = heat_kw / power_kw
        if measured_cop is None or measured_cop <= 0:
            return implied
        off = abs(implied - measured_cop)
        if off <= max(0.5, 0.15 * measured_cop):
            self._warned_hp_cop = False
            return implied
        if not self._warned_hp_cop:
            log.warning(
                "varmepumpens egne tal giver COP %.2f (%.2f kW varme / %.2f kW el), "
                "men %s melder %.2f - tabellen er bygget på føleren",
                implied,
                heat_kw,
                power_kw,
                self.options.entity_cop_measured,
                measured_cop,
            )
            self._warned_hp_cop = True
        return implied

    def _charge_minutes(self) -> tuple[float | None, float | None]:
        """Blokkens start og slut i minutter frem *fra nu*, til attributterne.

        Ikke fra halvtimens start som ``_charge_window``. Attributterne hedder
        «starter om» og «slutter om», og kl. 16:17 sagde de 60 om en blok
        der slutter 17:00, mens noten ved siden af sagde «43 min tilbage».
        En blok der er i gang, starter om 0 minutter.
        """
        slots = self.charge_plan.slots()
        if slots is None:
            return None, None
        now = time.time()
        starts, ends = slots
        return max(0.0, (starts - now) / 60), (ends - now) / 60

    @staticmethod
    def _from_now(minutes: float | None) -> float | None:
        """Planens minutter - fra halvtimens start - som minutter fra nu."""
        if minutes is None:
            return None
        return max(0.0, minutes - _elapsed_minutes(time.time()))

    def _charge_window(self) -> tuple[int, int] | None:
        """Blokkens start og slut som minutter frem, til plan-tabellen.

        Regnet fra **halvtimens begyndelse**, ikke fra dette sekund. Planens
        rækker er nummereret sådan: række 0 er den halvtime vi står i, og
        web-siden skriver klokkeslættet som halvtimens start. Blokken ligger
        også på det gitter, så de to skal måles fra det samme nulpunkt.

        Her stod ``starts - now``, og det var rigtigt så længe blokkens
        start selv lå på ``now + offset``. Da starten blev lagt på
        halvtimen, kom de to ud af trit med hvor langt vi er inde i
        halvtimen: kl. 04:56 blev en blok kl. 13:00 til 484 minutter, og 484
        rammer rækken der hedder 12:30. Mærket stod én række for tidligt.
        """
        slots = self.charge_plan.slots()
        if slots is None:
            return None
        base = slot_start(time.time())
        starts, ends = slots
        return int((starts - base) / 60), int((ends - base) / 60)

    def _pellet_note(self) -> str:
        today = self.pellet_load.today
        if today is None or today.kg <= 0:
            return "pillefyret har ikke brændt i dag"
        cop = self.pellet_load.cop
        return (
            f"{today.kwh:.2f} kWh i dag ({today.kg:.2f} kg"
            + (f", COP {cop:.2f})" if cop is not None else ", ingen COP endnu)")
        )

    def _vessel_split(
        self, dhw: bool | None, spa: bool | None, vvb_bottom: float | None
    ) -> tuple[float | None, float | None]:
        """Beholderens og spaens træk hver for sig. ``None`` er «kører ikke».

        Et skøn, ikke en måling — der sidder ingen energimåler på nogen af
        dem — men uden det ville målingen af husets forbrug være tavs de fem
        timer om dagen hvor spaen kører. Beholderen tager mest når den er
        koldest, så den interpoleres mellem de to yderpunkter over det spænd
        den faktisk bevæger sig i.

        De to står hver for sig, fordi døgnets forbrug skal kunne vises delt
        på dem — se ``usage``. Det er vigtigt at det er *det samme* skøn der
        bliver trukket fra husets tal og lagt til beholderens: ellers ville de
        tre tal på forbrugssiden ikke kunne lægges sammen til lagerets træk.
        """
        vvb = None
        if dhw:
            cold, hot = self.options.vvb_kw_cold, self.options.vvb_kw_hot
            if vvb_bottom is None:
                vvb = (cold + hot) / 2
            else:
                # 40 °C er en tømt beholder, 55 en fuldt opvarmet. Uden for
                # spændet klemmes der fast på yderpunktet.
                share = min(1.0, max(0.0, (vvb_bottom - 40.0) / 15.0))
                vvb = cold + (hot - cold) * share
        return vvb, (self.options.spa_kw if spa else None)

    def _vessel_kw(
        self, dhw: bool | None, spa: bool | None, vvb_bottom: float | None
    ) -> float | None:
        """Hvad beholderen og spaen tilsammen trækker ud af tankene lige nu."""
        vvb, spa_kw = self._vessel_split(dhw, spa, vvb_bottom)
        total = (vvb or 0.0) + (spa_kw or 0.0)
        return total if total > 0 else None

    async def _publish_house_load(self, ha: HomeAssistant) -> None:
        """Husets forbrug som lageret måler det — som sit eget tal i HA."""
        now = time.time()
        outdoor = self.status.get("outdoor_temp")
        value = self.house_load.kw_at(now, outdoor)
        if value is None:
            return

        fresh = (
            self.house_load.measured_at is not None
            and now - self.house_load.measured_at <= MAX_AGE_MINUTES * 60
        )
        await ha.set_state(
            SENSOR_HOUSE,
            round(value, 2),
            {
                "friendly_name": "Varmeopt husforbrug",
                "unit_of_measurement": "kW",
                "device_class": "power",
                "state_class": "measurement",
                "icon": "mdi:home-thermometer",
                "kilde": "målt på lageret" if fresh else "forbrugskurven",
                "målt_kw": _round(self.house_load.kw, 2),
                "kurve_kw": _round(
                    self.house_load.curve.predict(outdoor)
                    if outdoor is not None
                    else None,
                    2,
                ),
                "kurvepunkter": self.house_load.curve.point_count,
                # Døgnprofilen for beholderen og spaen. Den er ikke husets
                # forbrug - den er det der skal trækkes fra for at finde det -
                # men den afgør hvor meget der skal lades op til aftenen.
                "varmtvand_timer_lært": self.house_load.vessels.known_hours,
                "varmtvand_kwh_i_døgn": _round(
                    self.house_load.vessels.kwh_between(now, 24.0), 1
                ),
                "afvigelse_mod_måler_kw": _round(self.house_load.bias_kw, 2),
                "note": self.house_load.note,
            },
        )

    async def _publish_usage(self, ha: HomeAssistant) -> None:
        """Døgnets forbrug ud af lageret — tre sensorer og en sum.

        ``total_increasing`` og ikke ``total``: tallet tæller op gennem døgnet
        og falder til nul ved midnat, og det er præcis den form Home Assistant
        bruger den klasse til. Med ``measurement`` ville der ingen
        langtidsstatistik være, og med ``total`` ville nulstillingen blive
        læst som et forbrug med omvendt fortegn.
        """
        today = self.usage.today
        if today is None:
            return

        yesterday = self.usage.yesterday
        names = {"varme": "rumvarme", "vvb": "varmt vand", "spa": "spa"}
        for part, entity in SENSOR_USAGE.items():
            await ha.set_state(
                entity,
                round(today.part(part), 2),
                {
                    "friendly_name": f"Varmeopt forbrug {names[part]}",
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                    "icon": "mdi:radiator",
                    "dato": today.date,
                    "i_går_kwh": (
                        None if yesterday is None else round(yesterday.part(part), 2)
                    ),
                },
            )

        await ha.set_state(
            SENSOR_USAGE_TOTAL,
            round(today.total, 2),
            {
                "friendly_name": "Varmeopt forbrug i alt",
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
                "icon": "mdi:home-thermometer",
                "dato": today.date,
                "varme_kwh": round(today.varme, 2),
                "vvb_kwh": round(today.vvb, 2),
                "spa_kwh": round(today.spa, 2),
                "i_går_kwh": None if yesterday is None else round(yesterday.total, 2),
                "note": "varmen ud af lageret, ikke det varmepumpen lavede",
            },
        )

    def _update_vp_forecast(
        self,
        projection: Any,
        command: Any,
        prices: dict[str, Any],
        balance: Any,
        lookup: Any,
        outdoor_temp: float | None,
        store: Buffer | None = None,
        hot_kwh: float | None = None,
    ) -> None:
        """Regn prognosen til Predbat - se vpforecast.py.

        Nu-halvtimen står med den kilde vagten faktisk holder, ikke
        projektionens. Resten går gennem hukommelsen, så en halvtime først
        skifter når to Predbat-beregninger har sagt det samme. Står
        styringen ikke til - slået fra, eller i opvarmningen efter en
        genstart - kører Node-RED pumpen, og så er prognosen varmepumpe
        overalt.
        """
        now = time.time()
        base = slot_start(now)
        rows = [
            (base + row.minutes * 60, row.source, row.heat_price)
            for row in projection
            if row.minutes > 0
        ]
        sources = self.vp_memory.update(
            base, rows, self.planner.pellet_price, prices.get("plan_stamp")
        )
        if command.source:
            sources[base] = command.source
        # En lav blok lader ved kurvens fremløb og har rumvarmens COP - ikke
        # COP'en ved 56 grader, der ville lægge ~18 % for meget strøm i
        # Predbats prognose. Kun i blokkens egne halvtimer: varmtvandet
        # udenfor regnes stadig ved ladetemperaturen.
        window = self._charge_window()
        block = self.charge_plan.block
        low_block = block is not None and block.low and window is not None

        def charge_cop_at(minutes: int) -> float | None:
            if low_block and window[0] <= minutes < window[1]:
                return self._cop_at(minutes)
            return self._charge_cop_at(minutes)

        inputs = vpforecast.Inputs(
            now=now,
            sources=sources,
            demand_kw_at=self._demand_at,
            cop_at=self._cop_at,
            charge_cop_at=charge_cop_at,
            vessel_kwh=self.house_load.vessels.kwh_between,
            acting=bool(command.acting and prices.get("plan") is not None),
            fallback_demand_kw=self.house_load.kw_at(now, outdoor_temp),
            cop_now=lookup.cop if lookup is not None else None,
            hp_power_kw=balance.hp_power_kw if balance is not None else None,
            charge_window=window,
            charge_kw=self.charge_rate.effective_kw,
            shares=self.vp_memory.shares(),
            **self._vp_store(store, balance, outdoor_temp),
        )
        self._vp_inputs = inputs
        self.vp_forecast = vpforecast.build(inputs)
        forecast = self.vp_forecast
        self.status["vp_forecast"] = {
            "kilde": forecast.reason,
            "24t_kwh": round(forecast.kwh_within(24), 2),
            "lager": forecast.store_note,
            "halvtimer": [
                [int((at - base) / 60), source, round(kwh, 3)]
                for at, source, kwh in forecast.slots[:48]
            ],
        }

    def _vp_store(
        self, store: Buffer | None, balance: Any, outdoor_temp: float | None
    ) -> dict[str, Any]:
        """Lageret som prognosen skal regne med - se ``vpforecast._Ledger``.

        Kun når alle tankene svarer: en tavs tank halverer summen, og så ville
        prognosen tro pumpen skulle starte straks. Grænserne er anlæggets egne:
        kreditten er det lageret kan give mens det stadig leverer varmekurvens
        fremløb (samme regel som til varmt vand - står top og midt på
        fremløbet, kan tanken give ned til referencen), og pumpen fylder til
        hele lageret står på fremløbet plus ``hp_flow_offset``.

        Brænder pillefyret, regnes alt på lageret som det står når fyret
        stopper: tank A's top og midt på ``pellet_stop_temp``. Det samme lager
        går med som ``boiler_after``, så prognosen kan lade fyret brænde i en
        pillefyrperiode, når lageret løber tør. Resten af tankene står som nu -
        efter en tømning er de koldere, så kreditten er snarere for stor end
        for lille, men det er tank A fyret fylder.
        """
        if store is None:
            return {}
        reference = store.reference
        flow_now = self.curve.predict(outdoor_temp) if outdoor_temp is not None else None
        if flow_now is None:
            return {}
        note = f"lager {store.stored_kwh:.1f} kWh"
        stop = self.options.pellet_stop_temp
        after = replace(
            store,
            tanks=tuple(
                replace(
                    t,
                    top=max(t.top, stop) if t.top is not None else stop,
                    mid=max(t.mid, stop) if t.mid is not None else stop,
                )
                if t.name == "A"
                else t
                for t in store.tanks
            ),
        )
        burning = (
            balance is not None
            and balance.boiler_kw is not None
            and math.isfinite(balance.boiler_kw)
            and balance.boiler_kw > vpforecast.BOILER_BURNING_KW
        )
        dhw = (self.options.dhw_usable_temp, self.options.dhw_return_temp)
        boiler_after = (
            after.stored_kwh,
            after.hot_water_kwh(flow_now, reference),
            after.hot_water_kwh(*dhw),
        )
        if burning:
            store = after
            note += f", pillefyret brænder - regnet til {stop:.0f}° i tank A: {store.stored_kwh:.1f}"

        kwh_per_k = sum(t.liters for t in store.measured) * WH_PER_LITER_K / 1000
        offset = self.options.hp_flow_offset

        def fill_to(minutes: int) -> float | None:
            temp = outdoor_temp if minutes == 0 else self._temperature_at(minutes)
            flow = self.curve.predict(temp) if temp is not None else None
            if flow is None:
                return None
            return kwh_per_k * max(0.0, flow + offset - reference)

        return {
            "stored_kwh": store.stored_kwh,
            "credit_kwh": store.hot_water_kwh(flow_now, reference),
            "hot_kwh": store.hot_water_kwh(*dhw),
            "fill_to_kwh_at": fill_to,
            "store_note": note,
            "boiler_after": boiler_after,
        }

    async def _publish_vp_forecast(
        self, ha: HomeAssistant, forecast: vpforecast.Forecast | None = None
    ) -> None:
        """Prognosen som Predbat læser den: ``$external`` i PredHeats format."""
        forecast = forecast if forecast is not None else self.vp_forecast
        if forecast is None:
            return
        on_vp = sum(1 for _, source, _ in forecast.slots[:48] if source == vpforecast.VP)
        shares = (self._vp_inputs.shares if self._vp_inputs is not None else None) or {}
        vp_share = sum(
            shares.get(at, 1.0 if source == vpforecast.VP else 0.0)
            for at, source, _ in forecast.slots[:48]
        ) / 48
        if forecast.reason != "projektionen":
            vp_share = 1.0
        await ha.set_state(
            SENSOR_VP_FORECAST,
            round(forecast.kwh_within(24), 2),
            {
                "friendly_name": "Varmeopt varmepumpe-prognose",
                "unit_of_measurement": "kWh",
                "icon": "mdi:heat-pump",
                "external": forecast.external(),
                "kilde": forecast.reason,
                "varmepumpe_halvtimer_24t": on_vp,
                "varmepumpe_andel_24t": round(vp_share, 2),
                "lager": forecast.store_note or None,
                "note": "varmepumpens forventede strøm de næste 24 t; "
                "Predbat læser attributten external",
            },
        )

    async def _publish_pellet_load(self, ha: HomeAssistant) -> None:
        """Pillefyrets varme som strøm - til Predbats ``load_today`` og ``load_power``.

        Tælleren nulstilles aldrig: Predbat lægger den til husets måler, og
        et fald ville blive læst som et negativt forbrug. Udgives hver cyklus,
        så den er tilbage et minut efter en genstart af Home Assistant.
        """
        load = self.pellet_load
        today = load.today
        yesterday = load.yesterday
        await ha.set_state(
            SENSOR_PELLET_LOAD,
            round(load.total_kwh, 3),
            {
                "friendly_name": "Varmeopt pillefyr som el",
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
                "icon": "mdi:fire",
                "i_dag_kwh": None if today is None else round(today.kwh, 2),
                "i_dag_kg": None if today is None else round(today.kg, 2),
                "i_går_kwh": None if yesterday is None else round(yesterday.kwh, 2),
                "i_går_kg": None if yesterday is None else round(yesterday.kg, 2),
                "cop": _round(load.cop, 2),
                "virkningsgrad": self.options.pellet_efficiency,
                "note": "den strøm varmepumpen ville have brugt på pillefyrets varme",
            },
        )
        await ha.set_state(
            SENSOR_PELLET_POWER,
            round(load.power_w(time.time())),
            {
                "friendly_name": "Varmeopt pillefyr som el, effekt",
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
                "icon": "mdi:fire",
                "note": "gennemsnit over det seneste kvarter",
            },
        )

    async def _publish_demand(
        self, ha: HomeAssistant, balance: Balance, buffer: Buffer | None
    ) -> None:
        if balance.load.kw is None:
            return

        stored = buffer.stored_kwh if buffer is not None else None
        headroom = buffer.headroom_kwh if buffer is not None else None

        attributes: dict[str, Any] = {
            "friendly_name": "Varmeopt varmebehov",
            "unit_of_measurement": "kW",
            "device_class": "power",
            "state_class": "measurement",
            "icon": "mdi:radiator",
            "frem": balance.load.flow,
            "retur": balance.load.ret,
            "delta_t": _round(balance.load.delta, 1),
            "flow_lh": balance.load.litres_per_hour,
            "cirkulerer": balance.load.circulating,
            # Hvor tallet kom fra. Flowmåleren måler huset direkte; lageret
            # regner sig frem til det gennem fire kilder og et energiregnskab,
            # og det står der så.
            "kilde": balance.load.source,
            "lager_kw": _round(self.house_load.kw, 2),
            "lager_alder_min": _round(
                (time.time() - self.house_load.measured_at) / 60
                if self.house_load.measured_at is not None
                else None,
                0,
            ),
            "lager_afvigelse_kw": _round(self.house_load.bias_kw, 2),
            "lager_note": self.house_load.note,
            "ind_kw": round(balance.input_kw, 2),
            "gratis_kw": round(balance.free_kw, 2),
            "netto_kw": _round(balance.net_kw, 2),
            "timer_tilbage": _round(balance.hours_left(stored), 1),
            "timer_til_fuld": _round(balance.hours_to_full(headroom), 1),
        }
        for name, kilowatt in balance.sources.items():
            attributes[f"kilde_{name}"] = round(kilowatt, 2)

        await ha.set_state(SENSOR_DEMAND, round(balance.load.kw, 2), attributes)

    # ------------------------------------------------------------------- lager

    def _maybe_save(self, force: bool = False) -> None:
        if not self._dirty:
            return
        now = asyncio.get_running_loop().time()
        if not force and now - self._last_save < SAVE_INTERVAL_SECONDS:
            return
        self.save()
        self._last_save = now

    def save(self) -> None:
        try:
            # Kun BT12-tabellen. Setpunkt-tabellen ligger i ``fallback`` og
            # skrives aldrig igen.
            self.store.save(COP_TABLE_BT12_FILE, self.table.to_raw())
            self.store.save(CURVE_FILE, self.curve.to_raw())
            self.store.save(
                SOLAR_FILE,
                {"model": self.solar.to_raw(), "day": self.solar_day.to_raw()},
            )
            self.store.save(STANDBY_FILE, self.standby.to_raw())
            self.store.save(HOUSE_LOAD_FILE, self.house_load.to_raw())
            self.store.save(USAGE_FILE, self.usage.to_raw())
            self.store.save(PELLET_LOAD_FILE, self.pellet_load.to_raw())
            self.store.save(CAPACITY_FILE, self.charge_rate.to_raw())
            self.store.save(CHARGE_FILE, self.charge_plan.to_raw())
            self.store.save(LEDGER_FILE, self.ledger.to_raw())
            self.store.save(FOLLOW_FILE, self.follow.to_raw())
            self.store.save(DEMAND_FIX_FILE, self.demand.to_raw())
            self.store.save(OUTDOOR_BIAS_FILE, self.outdoor_bias.to_raw())
            # Vagtens binding. Den blev aldrig gemt, så opholdstiden
            # overlevede ikke en genstart og loglinjen "vagten genoptager
            # binding" kunne aldrig udløses.
            self.store.save(GUARD_FILE, self.guard.to_raw())
            self._dirty = False
            log.debug(
                "gemt: %d COP-celler, %d kurvepunkter",
                self.table.cell_count,
                self.curve.point_count,
            )
        except OSError as exc:
            log.error("kunne ikke gemme COP-tabellen: %s", exc)


async def run() -> None:
    options = Options.load()
    logging.basicConfig(
        level=getattr(logging, options.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Efter basicConfig, ikke før: rod-loggerens niveau filtrerer records
    # inden håndtagene ser dem, og så ville journalen kun fange advarsler.
    journal = install_journal()
    log.info("varmeopt %s starter", VERSION)

    store = Store()
    app = Varmeopt(options, store)

    if selfupdate.boot_failed():
        # Sidste opstart nåede aldrig frem. Den hentede kode får ikke
        # lov at prøve igen.
        log.error("forrige opstart fejlede - ruller den hentede kode tilbage")
        selfupdate.rollback()
        selfupdate.clear_boot()

    async with aiohttp.ClientSession() as session:
        await _self_update_on_start(session, options)

        try:
            ha: HomeAssistant | None = HomeAssistant(session)
        except HaError as exc:
            # Uden HA er der ingen målinger at lære af og intet at udstille.
            # Add-on'en kører videre, så den kan prøves lokalt.
            log.warning("kører uden Home Assistant: %s", exc)
            ha = None

        if not options.entity_outdoor_temp:
            # Uden udetemperatur kan hverken varmekurven eller COP-tabellen
            # slå op, og hver cyklus springer over. Det skal stå i loggen
            # ved opstart og ikke opdages som en tavs række advarsler.
            log.error(
                "entity_outdoor_temp er ikke sat - uden udetemperatur kan der "
                "hverken læres eller slås op, og hver cyklus springes over"
            )

        app.table, note = load_cop_table(store)
        app.table.setpoint_offset = options.hp_flow_offset
        app.status["note"] = note
        log.info(note)

        # Kurven udledes af setpunkt-tabellen - den er indekseret på netop
        # setpunktet - og kun hvis der ikke allerede ligger en kurvefil.
        app.curve, curve_note = load_heat_curve(
            store, app.table.fallback or app.table, options.dhw_setpoint
        )
        log.info(curve_note)

        # Azimut har to gængse konventioner, og de er 180 grader fra
        # hinanden: kompassets med nord som 0, og den soltekniske med syd
        # som 0, som den her bruger. Solcast bruger den anden, så tal
        # kopieret derfra peger stik modsat. Derfor står retningerne i ord.
        geometry = options.geometry
        log.info(
            "solgeometri: solfangere %.0f grader mod %s, solceller %s",
            geometry.thermal.tilt,
            geometry.thermal.compass_name,
            ", ".join(
                f"{p.weight:.1f} kWp {p.tilt:.0f} grader mod {p.compass_name}"
                for p in geometry.pv
            ),
        )
        app.solar, app.solar_day, solar_note = load_solar(
            store, geometry, options.solar_scale
        )
        log.info(solar_note)

        app.guard.restore(store.load(GUARD_FILE, {}))
        app.standby = StandbyTest.from_raw(store.load(STANDBY_FILE, {}))
        app.house_load = HouseLoad.from_raw(store.load(HOUSE_LOAD_FILE, {}))
        app.usage = Usage.from_raw(store.load(USAGE_FILE, {}))
        app.pellet_load = PelletLoad.from_raw(store.load(PELLET_LOAD_FILE, {}))
        app.charge_rate = ChargeRate.from_raw(
            store.load(CAPACITY_FILE, {}), options.hp_charge_kw
        )
        app.charge_plan = ChargePlan.from_raw(store.load(CHARGE_FILE, {}))
        app.ledger = Ledger.from_raw(store.load(LEDGER_FILE, {}))
        app.follow = FollowWatch.from_raw(store.load(FOLLOW_FILE, {}))
        app.logbook = Logbook(store.path(LOGBOOK_FILE))
        app.demand = DemandFactor.from_raw(store.load(DEMAND_FIX_FILE, {}))
        app._night = app.demand.last_night
        app.outdoor_bias = OutdoorBias.from_raw(store.load(OUTDOOR_BIAS_FILE, {}))
        log.info("ladehastighed: %s", app.charge_rate.note)
        log.info("udsigtens korrektion: %s", app.outdoor_bias.note)
        if app.house_load.curve.point_count:
            log.info(
                "forbrugskurve fra eget lager: %d punkter, %.0f målinger",
                app.house_load.curve.point_count,
                app.house_load.curve.sample_count,
            )
        if app.guard.committed:
            log.info(
                "vagten genoptager binding: %s (hviletiden fortsætter hvor "
                "den slap - den gælder beslutningen, også når styringen "
                "er slået fra)",
                app.guard.committed,
            )

        loop = asyncio.get_running_loop()

        async def update() -> str:
            revision = await selfupdate.download(session)
            if revision is None:
                return "Kunne ikke hente koden. Se loggen for hvorfor."
            # Svar først, genstart bagefter - ellers dør forbindelsen
            # midt i, og brugeren ser en fejl i stedet for en kvittering.
            selfupdate.mark_boot()
            loop.call_later(1.0, selfupdate.restart)
            return f"Hentet {revision.short} - {revision.message}. Genstarter ..."

        web = WebUI(
            lambda: app.status,
            lambda: app.table,
            check=lambda: selfupdate.latest(session),
            update=update,
            curve=lambda: app.curve,
            journal=journal,
            options=options,
            standby=lambda: app.standby,
            on_standby=lambda arm: _toggle_standby(app, arm),
            charge_plan=lambda: app.charge_plan,
            ledger=lambda: app.ledger,
            follow=lambda: app.follow,
            selftrain=lambda: {
                "behov": app.demand.to_raw(),
                "radiator_nu": app.status.get("radiator_now"),
            },
            logbook=lambda: app.logbook,
            on_charge=lambda start: _toggle_charge(app, start),
            house_load=lambda: app.house_load,
            usage=lambda: app.usage,
        )
        await web.start()
        log.info("web-UI lytter på port %d (ingress)", web.port)
        # Nåede vi hertil, virker koden. Mærket kan ryddes.
        selfupdate.clear_boot()

        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stopping.set)

        try:
            while not stopping.is_set():
                try:
                    await app.cycle(ha)
                except Exception:
                    # En enkelt dårlig cyklus må aldrig vælte add-on'en.
                    log.exception("cyklus fejlede")
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        stopping.wait(), timeout=options.cycle_seconds
                    )
        finally:
            log.info("stopper, gemmer COP-tabellen")
            app.save()
            # Giv slip før vi dør. En HA-tilstand forsvinder ikke af sig
            # selv, så uden det her ville Node-RED følge en frossen
            # kommando indtil nogen opdagede det.
            if ha is not None:
                await app.release_control(ha)
            await web.stop()


async def _self_update_on_start(
    session: aiohttp.ClientSession, options: Options
) -> None:
    """Hent nyeste master ved opstart, hvis brugeren har bedt om det."""
    if not options.auto_update:
        return
    revision = await selfupdate.latest(session)
    if revision is None or not revision.sha:
        return
    if revision.sha == selfupdate.current():
        log.info("koden er nyeste på master (%s)", revision.short)
        return
    log.info("ny kode på master: %s - %s", revision.short, revision.message)
    if await selfupdate.download(session) is not None:
        selfupdate.mark_boot()
        selfupdate.restart()


def _mode(
    dhw: bool | None,
    spa: bool | None,
    setpoint: float | None,
    curve: HeatCurve,
    outdoor: float | None = None,
) -> tuple[str | None, bool | None]:
    """Hvad varmepumpen laver, og om det hører til i varmekurven.

    Udgangene fra anlægget er kendsgerninger, og de slår setpunktet: står
    varmtvandsudgangen tændt, *er* det varmt vand, uanset hvad setpunktet
    tilfældigvis viser. Kun når ingen af dem svarer, falder vi tilbage på at
    genkende varmtvandssetpunktet på tallet — og så siger tilstanden selv at
    den er gættet.

    Returnerer også om målingen skal holdes ude af kurven — men kun som et
    *ja*. Et nej herfra er ikke en kendsgerning på samme måde: udgangen kan
    stå på nul mens spaen varmer, og så er setpunktet stadig ikke husets.
    Derfor er svaret ``False`` og ikke ``None`` kun en oplysning om at
    flagene svarede; ``HeatCurve.learn`` afgør resten selv.
    """
    if dhw or spa:
        names = [n for n, on in (("varmt vand", dhw), ("spa", spa)) if on]
        return " + ".join(names), True
    if setpoint is None:
        return ("varme", False) if dhw is not None or spa is not None else (None, None)
    # Ordet på skærmen skal sige det samme som kurven gjorde ved sig selv.
    if curve.is_dhw(setpoint, outdoor):
        return "varmt vand / spa (gættet)", True
    return "varme", False


def _running(cop: float | None) -> bool:
    """Kører pumpen, efter COP-følerens seneste måling?"""
    return cop is not None and math.isfinite(cop) and cop > 0


def _five_minutes(stamp: str | None) -> str | None:
    """Energy-pilots tidsstempel rundet ned til fem minutter.

    Bekræftelserne tæller forskellige planer, og to Predbat-planer ligger
    cirka fem minutter fra hinanden. Energy-pilot skriver sin sensor hver
    gang noget ændrer sig - målt den 7. december hvert halvandet til andet
    minut - så «to planer» ville være to-fire minutter, og den dæmpning der
    blev lagt ind efter den 23. september, ville være halveret. Rundet ned
    tæller én omregning pr. fem minutter, som hos Predbat.
    """
    if not isinstance(stamp, str):
        return stamp
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    return when.replace(
        minute=when.minute - when.minute % 5, second=0, microsecond=0
    ).isoformat()


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _difference(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else a - b


def _tank_summary(buffer: Buffer) -> str:
    """Kompakt linje til loggen: "A 58/44/31° afg 57  B 55/43/30° afg 54"."""
    parts = []
    for tank in buffer.measured:
        temps = "/".join(f"{t:.0f}" for t in tank.layers)
        outlet = f" afg {tank.outlet:.0f}" if tank.outlet is not None else ""
        parts.append(f"{tank.name} {temps}°{outlet}")
    return "  ".join(parts)


def _toggle_charge(app: Any, start: bool) -> str:
    """Start eller stop en opladning med knappen på plan-siden.

    En manuel opladning kører til lageret er fuldt - regnet som pladsen op
    til ladetemperaturen delt med den målte ladeeffekt - dog mindst ét
    minimumstræk og højst ``MANUAL_CHARGE_MAX_MINUTES``. Svarer tankene ikke
    alle, kendes pladsen ikke, og så gælder loftet; «fuldt» afslutter den
    alligevel, når tankene svarer igen.

    Flaget tændes i næste cyklus, og planen gemmes med det samme, så en
    genstart ikke glemmer den.
    """
    now = time.time()
    if not start:
        note = app.charge_plan.stop(now)
    else:
        rate = app.charge_rate.effective_kw
        minutes = MANUAL_CHARGE_MAX_MINUTES
        buffer = app.status.get("tank")
        if buffer is not None and buffer.complete:
            room = buffer.room_to(app.options.hp_charge_temp)
            if room <= 0.01:
                return "lageret er fuldt — der er ikke noget at lade op i"
            if rate > 0:
                minutes = room / rate * 60
        minutes = min(
            MANUAL_CHARGE_MAX_MINUTES,
            max(app.options.hp_min_runtime_minutes, minutes),
        )
        note = app.charge_plan.start_manual(now, minutes, rate)
    log.info("opladning med knappen: %s", note)
    app._dirty = True
    app.save()
    return note


def _toggle_standby(app: Any, arm: bool) -> str:
    """Åbn eller luk et ståtabsvindue, og gem resultatet med det samme.

    Gemmes der ikke her, ville en måling der lige er afsluttet kunne gå
    tabt ved en genstart inden næste automatiske gemning - og den måling
    kostede en nat uden cirkulation.
    """
    now = time.time()
    note = app.standby.arm(now) if arm else app.standby.disarm(now)
    log.info("ståtabsmåling: %s", note)
    if not arm:
        app._dirty = True
        app.save()
    return note


# Skal stå sidst i filen. ``asyncio.run`` vender ikke tilbage så længe
# add-on'en kører, så intet der er defineret efter den her blok, findes på
# anlægget. Den 15. september stod den over ``_toggle_charge`` og
# ``_toggle_standby``: begge knapper gav «NameError» og en 500, mens testene -
# der importerer modulet og aldrig kører blokken - var grønne.
if __name__ == "__main__":
    if sys.platform == "win32":
        # Add-on'en kører på Linux, men lokal afprøvning på Windows kræver
        # SelectorEventLoop for at aiohttps DNS-resolver kan starte.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
