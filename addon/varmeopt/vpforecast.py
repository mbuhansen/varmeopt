"""Varmepumpens forventede strøm - den last Predbat skal planlægge efter.

Predbat planlægger batteriet efter det forbrug den forventer. Indtil den
11. november lærte dens ML det af husets måler plus pillefyrets varme
omregnet til strøm (``pelletload``): varmen talte altid som strøm, uanset
hvem der lavede den. Så holdt Predbat 7 kWh tilbage til aftenen - solgte
ned til 37 % i stedet for 20 % kl. 17 til 3,29 - og bagefter valgte
varmeopt pillefyr, fordi strømmen nu kun var værd hvad den ville koste at
købe kl. 22. Reservationen blev aldrig brugt til varme.

Her siger varmeopt i stedet hvad varmepumpen faktisk kommer til at bruge.
Predbat trækker varmepumpens målte strøm ud af sin ML-historik
(``iboost_energy_today``) og lægger den her oveni sin prognose
(``load_forecast``). Begge dele er efterprøvet i Predbats kode, se README.

**Formatet** er PredHeats: en liste af ``{"last_updated", "energy"}``, hvor
energien er kumuleret. Predbat bruger kun tilvæksten, så kurven starter ved
0 i dette øjeblik.

**Rundgangen.** Varmeopts valg bygger på Predbats priser, og Predbats priser
bygger på den last varmeopt melder. Uden dæmpning skubber de til hinanden
hvert femte minut. En halvtime skifter derfor først kilde i prognosen, når
varmeprisen er krydset helt over båndet om pillefyrets pris *og* to
Predbat-beregninger i træk har sagt det samme - samme regel som
``control_confirm_plans`` for styringen.

**Det tætte løb.** Inde i båndet er prognosen ikke enten-eller: varmepumpens
andel glider fra 1 ved den billige kant til 0 ved den dyre, og midt i båndet
står den på ``MID_SHARE``. Gennemgangen den 28. november viste hvorfor:
varmepumpens varmepris lå 0,69-0,82 mod pillefyrets 0,756 nat og morgen, og
fordi batteriets værdi er stort set ét tal over mange timer, flyttede et ryk
på et par øre i en ny Predbat-beregning *alle* halvtimer over kanten på én
gang - den 22. november gik døgnsummen fra 1,7 til 24,6 kWh på fem kvarter.
Prognosen svingede mest dér hvor valget var mindst værd. Nu flytter et lille
prisryk prognosen lidt, og rundgangen med Predbat forstærker sig svagere.

**Lageret.** Huset trækker jævnt fra tankene, men varmepumpen bruger først
strøm når de skal fyldes op igen. Gennemgangen den 28. november: efter et
skift fra pillefyr til varmepumpe gik der typisk 4-6 timer, før kompressoren
startede - pillefyret brænder 2-3 timer og efterlader 18-32 kWh i lageret,
også når beslutningen kun stod på pillefyr i en time. Prognosen lagde
strømmen i den første halvtime. Derfor fører den nu regnskab med lageret fra
det målte indhold. Grænserne er ikke faste tal men anlæggets egne: pumpen
starter når lageret ikke længere kan levere det fremløb varmekurven beder
om, og den fylder indtil hele lageret står på det fremløb plus det pumpen
kører over setpunktet. Først tømmes lageret (kun standby), så fyldes det med
pumpens målte ydelse, og derefter er det behov ÷ COP. Brænder pillefyret
lige nu, regnes lageret som det står når fyret stopper: tank A's top og midt
på ``pellet_stop_temp``. Uden en måling af hele lageret er det som før: behov
÷ COP fra første halvtime.

**Pillefyret starter også efter behov.** Det tænder ikke fordi kilden skifter,
men når tankene kalder - præcis som varmepumpen - og det brænder mindst en
time og til tank A's midterste føler står på ``pellet_stop_temp``. I en
pillefyrhalvtime trækker huset derfor stadig fra lageret; først når det løber
tør, brænder fyret, og så står lageret fyldt bagefter. En kort periode på
pillefyr flytter dermed ingenting så længe lageret rækker, og en brænding
udskyder varmepumpen bagefter.

**Fejl er skæve.** Mangler varmepumpen i Predbats prognose, sælger Predbat
batteriet tomt, og så kører pumpen på genkøbt strøm. Står den der for
meget, holder Predbat lidt for meget tilbage, og det koster næsten intet.
Derfor er tilbagefaldet *varmepumpe overalt*, ikke nul: bag projektionen,
uden plan, når styringen er slået fra (så kører Node-RED pumpen), og når
add-on'en stopper.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable

SLOT_MINUTES = 30
SLOT_SECONDS = SLOT_MINUTES * 60

# Predbat planlægger 48 timer og en halv frem, og bag sidste punkt sætter
# den tilvæksten til 0. Halvtreds timer rækker hen over det.
HORIZON_SLOTS = 100

# Pumpens elektronik i ro. Den står med i UVR'ens dagsforbrug, og den bliver
# derfor trukket ud af Predbats historik sammen med resten - så den skal
# også være her, ellers mangler den i Predbats plan.
STANDBY_KW = 0.07

# Prognosens bånd om pillefyrets varmepris, kr/kWh varme. Bredere end
# styringens ``source_hysteresis``, så det dækker det tætte løb der faktisk
# ses (0,69-0,82 mod 0,756 den 28. november).
FORECAST_BAND = 0.10

# Varmepumpens andel når varmeprisen står lige på pillefyrets. Over en halv,
# fordi fejlene er skæve (se ovenfor), og fordi varmepumpen er den kilde der
# foretrækkes: pillefyret kræver at der købes og bæres piller.
MID_SHARE = 0.7

# Pillefyrets målte ydelse over den her regnes som en brænding i gang.
BOILER_BURNING_KW = 2.0
# Kun så stor en del af lageret over starttærsklen regnes som kredit. En
# prognose der tror lageret rækker længere end det gør, siger for lidt
# varmepumpe - og det er den dyre retning: Predbat sælger batteriet tomt.
CREDIT_SHARE = 0.8

# Kendes COP'en slet ikke, regnes der med den her. Det er et skøn, men et
# forsigtigt et: hellere for meget strøm i Predbats plan end for lidt.
FALLBACK_COP = 3.5

VP = "varmepumpe"
PELLET = "pillefyr"

TIME_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@dataclass
class _Held:
    """Den kilde en halvtime står med i prognosen, og et skifte der venter."""

    source: str
    heat: float | None = None
    pending: str | None = None
    seen: set[Any] = field(default_factory=set)


class SourceMemory:
    """Kilden pr. halvtime på væguret - på tværs af cyklusser.

    Projektionen husker intet fra den ene cyklus til den næste; dens
    hysterese går fra række til række. Prognosen skal kunne holde fast i
    hvad den sagde sidst, ellers er der ingen dæmpning at tale om.
    """

    def __init__(self, band: float = 0.05, confirm: int = 2) -> None:
        self.band = max(0.0, band)
        self.confirm = max(1, int(confirm))
        self._held: dict[float, _Held] = {}
        self._cycle = 0
        self._pellet: float | None = None

    def update(
        self,
        now_slot: float,
        rows: list[tuple[float, str, float | None]],
        pellet_price: float,
        plan_stamp: Any = None,
    ) -> dict[float, str]:
        """Læg projektionens svar ind, og giv kilden pr. halvtime tilbage.

        ``rows`` er ``(halvtimens start, kilde, varmepris)``. Uden et
        stempel fra Predbat tæller hver cyklus som en ny beregning.
        """
        self._cycle += 1
        self._pellet = pellet_price
        stamp = plan_stamp if plan_stamp is not None else ("cyklus", self._cycle)
        for at in [at for at in self._held if at < now_slot]:
            del self._held[at]

        for at, source, heat in rows:
            held = self._held.get(at)
            if held is None:
                self._held[at] = _Held(source, heat)
                continue
            held.heat = heat
            if source == held.source or not self._crossed(source, heat, pellet_price):
                held.pending, held.seen = None, set()
                continue
            if held.pending != source:
                held.pending, held.seen = source, set()
            held.seen.add(stamp)
            if len(held.seen) >= self.confirm:
                self._held[at] = _Held(source, heat)
        return {at: held.source for at, held in self._held.items()}

    def shares(self) -> dict[float, float]:
        """Varmepumpens andel pr. halvtime, 0-1.

        Inde i båndet glider den med varmeprisen - se ``vp_share``. Uden for
        båndet er det den holdte kilde: et spring helt over båndet venter
        stadig på de to Predbat-beregninger.
        """
        out = {}
        for at, held in self._held.items():
            share = None
            if _finite(self._pellet):
                share = vp_share(held.heat, self._pellet, self.band)
            if share is None or share in (0.0, 1.0):
                share = 1.0 if held.source == VP else 0.0
            out[at] = share
        return out

    def _crossed(self, source: str, heat: float | None, pellet: float) -> bool:
        """Er varmeprisen helt over på den anden side af båndet?"""
        if not _finite(heat):
            return False
        if source == VP:
            return heat < pellet - self.band
        return heat > pellet + self.band


def vp_share(
    heat: float | None, pellet: float, band: float, mid: float = MID_SHARE
) -> float | None:
    """Varmepumpens andel ved en varmepris: 1 ved den billige kant af båndet,
    ``mid`` lige på pillefyrets pris, 0 ved den dyre kant. Lineært imellem.
    None uden en brugbar pris."""
    if not _finite(heat) or not _finite(pellet):
        return None
    if band <= 0:
        return 1.0 if heat <= pellet else 0.0
    d = heat - pellet
    if d <= -band:
        return 1.0
    if d >= band:
        return 0.0
    if d <= 0:
        return 1.0 - (1.0 - mid) * (d + band) / band
    return mid * (1.0 - d / band)


@dataclass(frozen=True)
class Inputs:
    """Det prognosen regnes af. Alt er opslag på planens minutter."""

    now: float
    sources: dict[float, str]
    demand_kw_at: Callable[[int], float | None]
    cop_at: Callable[[int], float | None]
    charge_cop_at: Callable[[int], float | None]
    vessel_kwh: Callable[[float, float], float | None]
    acting: bool
    fallback_demand_kw: float | None = None
    cop_now: float | None = None
    hp_power_kw: float | None = None
    charge_window: tuple[int, int] | None = None
    charge_kw: float | None = None
    # Varmepumpens andel pr. halvtime - se ``SourceMemory.shares``. Mangler
    # en halvtime, gælder kilden: 1 på varmepumpe, 0 på pillefyr.
    shares: dict[float, float] | None = None
    # Lageret nu - kun når alle tankene svarer. ``stored_kwh`` er varmen over
    # referencen, ``credit_kwh`` det lageret kan give mens det stadig leverer
    # varmekurvens fremløb, ``hot_kwh`` den del der kan lade
    # varmtvandsbeholderen. Brænder pillefyret, er de tre regnet på lageret
    # som det står når fyret stopper.
    stored_kwh: float | None = None
    credit_kwh: float | None = None
    hot_kwh: float | None = None
    # Hvad ``stored_kwh`` er, når hele lageret står på det fremløb pumpen
    # fylder til - om så mange minutter, for fremløbet følger udetemperaturen.
    fill_to_kwh_at: Callable[[int], float | None] | None = None
    store_note: str = ""
    # Lageret efter en pillefyrsbrænding: (lager, kredit, varmt vand) med tank
    # A's top og midt på ``pellet_stop_temp``. Uden den rører
    # pillefyrhalvtimer ikke lageret.
    boiler_after: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class Forecast:
    """Strømmen pr. halvtime, og det Predbat skal have."""

    start: float
    slots: list[tuple[float, str, float]]
    reason: str
    # Hvad lagerregnskabet startede fra - til sensoren og web-siden.
    store_note: str = ""

    def external(self) -> list[dict[str, Any]]:
        """PredHeats format: kumuleret kWh fra nu, ét punkt pr. halvtime."""
        points = [{"last_updated": _stamp(self.start), "energy": 0.0}]
        total = 0.0
        for at, _, kwh in self.slots:
            total += kwh
            points.append({"last_updated": _stamp(at + SLOT_SECONDS), "energy": round(total, 3)})
        return points

    def kwh_within(self, hours: float) -> float:
        until = self.start + hours * 3600
        return sum(kwh for at, _, kwh in self.slots if at < until)


def _stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().strftime(TIME_FORMAT)


def build(inputs: Inputs) -> Forecast:
    """Varmepumpens strøm pr. halvtime, 50 timer frem.

    Pr. halvtime: på varmepumpe husets varmebehov ÷ COP plus det
    beholderen og spaen tager ud af lageret ÷ COP'en ved ladetemperatur; i
    en opladningsblok blokkens egen ladeeffekt ÷ lade-COP; på pillefyr kun
    standby. Den halvtime vi står i, regnes kun fra nu, og med det målte
    elforbrug når det kendes.

    Er lageret målt, flyttes strømmen derhen hvor pumpen faktisk kører - se
    ``_Ledger``.

    **Andelen og lageret.** Med lageret er andelen ikke bare en faktor på
    halvtimens strøm: en halvtime på pillefyr kan brænde og fylde tank A, og
    så står pumpen stille i timevis bagefter. Indtil 18. december tog
    regnskabet hele halvtimen som pillefyr så snart andelen var under en
    halv, og den 13. december sprang døgnsummen derfor 11 <-> 26 kWh fra
    halvtime til halvtime, når varmeprisen gled et par øre over 0,78. Nu
    regner lagerregnskabet varmepumpe i hver halvtime den har andel i, og
    halvtimens strøm er andelens vægtning af det og af pillefyrets strøm -
    som kun er standby (eller blokkens ladning): varmepumpen kører ikke på
    pillefyr. Med andel 0 eller 1 er det det samme som før.

    Springet er ikke helt væk, det er flyttet ud til andel 0: en halvtime på
    ren pillefyr kan brænde og nulstille lageret, en halvtime med den
    mindste andel regnes som varmepumpe og gør det ikke. Den halvtime vejer
    næsten intet selv, men lageret bagefter er et andet. Det koster højst
    omkring det én brænding lægger i lageret ÷ COP - genkørt på logbogens
    dage op til 5 kWh i døgnet - mod 9-15 kWh ved andel 0,5 før.
    """
    base = math.floor(inputs.now / SLOT_SECONDS) * SLOT_SECONDS
    elapsed = (inputs.now - base) / SLOT_SECONDS
    slots: list[tuple[float, str, float]] = []
    reason = "projektionen" if inputs.acting else "tilbagefald: styringen er ikke koblet til"
    ledger = _Ledger.start(inputs) if inputs.acting else None
    for index in range(HORIZON_SLOTS):
        at = base + index * SLOT_SECONDS
        minutes = index * SLOT_MINUTES
        source = inputs.sources.get(at, VP) if inputs.acting else VP
        share = 1.0 if source == VP else 0.0
        if inputs.acting and inputs.shares and index > 0:
            share = inputs.shares.get(at, share)
        share = min(1.0, max(0.0, share))
        fraction = max(0.0, 1.0 - elapsed) if index == 0 else 1.0
        if ledger is not None:
            kwh = ledger.step(inputs, at, minutes, 1.0 if share > 0 else 0.0, fraction)
            if share < 1.0:
                pellet = _slot_kwh(inputs, at, minutes, 0.0) * fraction
                kwh = share * kwh + (1.0 - share) * pellet
        else:
            kwh = _slot_kwh(inputs, at, minutes, share) * fraction
        if index == 0 and _finite(inputs.hp_power_kw):
            measured = max(inputs.hp_power_kw, STANDBY_KW) * SLOT_MINUTES / 60 * fraction
            # Kun på varmepumpe: på pillefyr dækker fyret huset, og lageret
            # efter en brænding står allerede i ``boiler_after``. Nu-halvtimen
            # har andel 0 eller 1, så ``kwh`` er regnskabets eget tal.
            if ledger is not None and share >= 0.5:
                ledger.observe(inputs, minutes, kwh, measured)
            kwh = measured
        slots.append((at, source, kwh))
    note = ledger.note if ledger is not None else ""
    return Forecast(start=inputs.now, slots=slots, reason=reason, store_note=note)


@dataclass
class _Ledger:
    """Lagerets regnskab hen over prognosen: tøm, fyld, glat.

    ``drain``: huset tager fra lageret, og pumpen står stille - kun standby -
    indtil kreditten er brugt: det lageret kan give mens det stadig leverer
    varmekurvens fremløb. Varmt vand kan kun tages fra den varme del;
    mangler den, starter pumpen alligevel (``Planner._shortfall``'s to spor).
    ``fill``: lageret kan ikke længere levere fremløbet, og pumpen kører med
    sin målte ydelse indtil hele lageret står på det den fylder til. ``steady``: derefter behov ÷ COP som før -
    cyklussernes fase kan ikke forudsiges så langt frem, så de regnes jævnt.

    Pillefyr-halvtimer (``_pellet``) tømmer også lageret, og først når det
    løber tør, brænder fyret og står lageret på ``boiler_after``. Uden
    ``boiler_after`` er en pillefyrhalvtime kun standby og rører ikke lageret.
    ``build`` lader regnskabet regne varmepumpe i hver halvtime med andel
    over 0 og blander strømmen med pillefyrets standby efter andelen.
    """

    level: float
    hot: float
    credit: float
    phase: str
    note: str

    @classmethod
    def start(cls, inputs: Inputs) -> "_Ledger | None":
        if not _finite(inputs.stored_kwh) or not _finite(inputs.credit_kwh):
            return None
        level = max(0.0, float(inputs.stored_kwh))
        hot = max(0.0, float(inputs.hot_kwh)) if _finite(inputs.hot_kwh) else 0.0
        credit = CREDIT_SHARE * max(0.0, float(inputs.credit_kwh))
        note = inputs.store_note or f"lager {level:.1f} kWh"
        running = _finite(inputs.hp_power_kw) and inputs.hp_power_kw > STANDBY_KW * 3
        # Pumpen fylder fra den starter, til lageret står på målet. Kører den
        # under målet, er den midt i en opfyldning og fortsætter - også selv om
        # lageret allerede kan levere fremløbet igen. Over målet kører den til
        # noget andet (varmt vand), og lageret tømmes som ellers.
        target = cls._target(inputs, 0)
        if running and (credit <= 0 or (target is not None and level < target)):
            return cls(level, hot, 0.0, "fill", note + ", pumpen kører")
        if credit <= 0:
            return cls(level, hot, 0.0, "fill", note)
        return cls(level, hot, credit, "drain", note + f", kredit {credit:.1f} kWh")

    @staticmethod
    def _target(inputs: Inputs, minutes: int) -> float | None:
        fill_to = inputs.fill_to_kwh_at
        target = fill_to(minutes) if fill_to is not None else None
        return float(target) if _finite(target) else None

    @staticmethod
    def _cops(inputs: Inputs, minutes: int) -> tuple[float, float]:
        """COP'en for rumvarme og for opladning i halvtimen ``minutes`` frem."""
        cop = _first(inputs.cop_at(minutes) if minutes else None, inputs.cop_now, FALLBACK_COP)
        return cop, _first(inputs.charge_cop_at(minutes), cop)

    @staticmethod
    def _charging(inputs: Inputs, minutes: int) -> bool:
        window = inputs.charge_window
        return window is not None and window[0] <= minutes < window[1] and _finite(inputs.charge_kw)

    def step(
        self, inputs: Inputs, at: float, minutes: int, share: float, fraction: float
    ) -> float:
        hours = SLOT_MINUTES / 60 * fraction
        standby = STANDBY_KW * hours
        cop, charge_cop = self._cops(inputs, minutes)
        demand = max(0.0, _first(inputs.demand_kw_at(minutes), inputs.fallback_demand_kw, 0.0))
        vessel = inputs.vessel_kwh(at, SLOT_MINUTES / 60)
        vessel = max(0.0, vessel) * fraction if _finite(vessel) else 0.0
        space = demand * hours

        if self._charging(inputs, minutes):
            # Blokkens varme går i lageret. Bagefter står den som kredit,
            # ikke som behov ÷ COP oven i blokken - så tælles den ikke to gange.
            heat = inputs.charge_kw * hours
            self.level = max(0.0, self.level + heat - space - vessel)
            self.hot = max(0.0, self.hot + heat - space - vessel)
            # Kun varmen over det pumpen ellers fylder til, står som kredit:
            # resten ville den alligevel have lagt der.
            target = self._target(inputs, minutes)
            if target is not None and self.level > target:
                self.phase = "drain"
                self.credit = CREDIT_SHARE * (self.level - target)
            return max(heat / charge_cop, standby)

        share = min(1.0, max(0.0, share))
        if share < 0.5 and inputs.boiler_after is not None:
            return self._pellet(inputs, share, space, vessel, cop, charge_cop, standby)
        if share <= 0:
            return standby
        space *= share
        vessel *= share

        if self.phase == "drain":
            from_hot = min(vessel, self.hot)
            self.hot -= from_hot
            dhw_vp = vessel - from_hot
            take = min(space + from_hot, self.credit)
            self.credit -= take
            self.level = max(0.0, self.level - take)
            uncovered = space + from_hot - take
            if self.credit <= 1e-9:
                self.phase = "fill"
            return max(uncovered / cop + dhw_vp / charge_cop, standby)

        target = self._target(inputs, minutes) if self.phase == "fill" else None
        if target is not None and _finite(inputs.charge_kw) and inputs.charge_kw > 0:
            heat = max(inputs.charge_kw * hours * share, space + vessel)
            self.level += heat - space - vessel
            if self.level >= target:
                self.phase = "steady"
            dhw_part = min(vessel, heat)
            return max(dhw_part / charge_cop + (heat - dhw_part) / cop, standby)

        self.phase = "steady"
        return max(space / cop + vessel / charge_cop, standby)

    def observe(
        self, inputs: Inputs, minutes: int, predicted_kwh: float, measured_kwh: float
    ) -> None:
        """Ret lageret for forskellen mellem målt og regnet strøm i nu-halvtimen.

        ``step`` har allerede flyttet lageret med det regnede forbrug for
        resten af halvtimen. Kører pumpen mere eller mindre end regnet, lægges
        forskellen gange COP'en i lageret, så næste halvtime fortsætter fra
        det lager pumpen faktisk efterlader. I en ladeblok gælder lade-COP'en.
        """
        correction = measured_kwh - predicted_kwh
        if abs(correction) < 1e-9:
            return
        cop, charge_cop = self._cops(inputs, minutes)
        heat = correction * (charge_cop if self._charging(inputs, minutes) else cop)
        self.level = max(0.0, self.level + heat)
        if self.phase == "drain":
            self.credit = max(0.0, self.credit + CREDIT_SHARE * heat)
            if self.credit <= 1e-9:
                self.phase = "fill"
        target = self._target(inputs, minutes)
        if self.phase == "fill" and target is not None and self.level >= target:
            self.phase = "steady"

    def _pellet(
        self,
        inputs: Inputs,
        share: float,
        space: float,
        vessel: float,
        cop: float,
        charge_cop: float,
        standby: float,
    ) -> float:
        """En halvtime på pillefyr: huset tager fra lageret, og fyret brænder
        først når det løber tør - for rumvarme eller for varmt vand.

        Varmepumpens del er den andel det tætte løb giver den, og den bruger
        kun strøm hvis lageret faktisk mangler varme.
        """
        if self.phase == "drain":
            from_hot = min(vessel, self.hot)
            self.hot -= from_hot
            take = min(space + from_hot, self.credit)
            self.credit -= take
            self.level = max(0.0, self.level - take)
            if self.credit > 1e-9 and vessel - from_hot <= 1e-9:
                return standby
        vp = share * (space / cop + vessel / charge_cop)
        level, credit, hot = inputs.boiler_after
        self.level = max(0.0, level)
        self.hot = max(0.0, hot)
        self.credit = CREDIT_SHARE * max(0.0, credit)
        self.phase = "drain" if self.credit > 0 else "fill"
        return max(vp, standby)


def fallback(inputs: Inputs) -> Forecast:
    """Varmepumpe overalt - når varmeopt ikke står inde for andet."""
    forecast = build(
        replace(
            inputs,
            acting=False,
            charge_window=None,
            hp_power_kw=None,
            shares=None,
            stored_kwh=None,
            credit_kwh=None,
        )
    )
    return Forecast(forecast.start, forecast.slots, "tilbagefald: add-on'en er stoppet")


def _slot_kwh(inputs: Inputs, at: float, minutes: int, share: float) -> float:
    hours = SLOT_MINUTES / 60
    standby = STANDBY_KW * hours
    cop = _first(inputs.cop_at(minutes) if minutes else None, inputs.cop_now, FALLBACK_COP)
    charge_cop = _first(inputs.charge_cop_at(minutes), cop)

    window = inputs.charge_window
    if window is not None and window[0] <= minutes < window[1] and _finite(inputs.charge_kw):
        return max(inputs.charge_kw / charge_cop * hours, standby)

    if share <= 0:
        return standby

    demand = _first(inputs.demand_kw_at(minutes), inputs.fallback_demand_kw, 0.0)
    vessel = inputs.vessel_kwh(at, hours)
    kwh = max(0.0, demand) / cop * hours
    if _finite(vessel) and vessel > 0:
        kwh += vessel / charge_cop
    return max(kwh * min(1.0, share), standby)


def _first(*values: Any) -> float:
    """Den første brugbare værdi. COP'er skal være positive."""
    for value in values:
        if _finite(value) and value > 0:
            return float(value)
    return float(values[-1])
