"""Hvad en kilowatt-time strøm reelt koster — nu og i hver halvtime fremad.

Spotprisen er ikke svaret. Strøm fra nettet, strøm fra et batteri der alligevel
lades billigt om to timer, og strøm man kunne have solgt til eksportpris er
tre forskellige tal i det samme minut. Det er derfor Node-REDs
``INTELLIGENT VARMESTYRING 2D`` har syv prisgrene i stedet for ét opslag, og
den logik er rigtig — den kan bare kun svare på *nu*.

Her er den generaliseret til en vilkårlig halvtime i Predbats plan. Det er
forskellen mellem at kunne vælge kilde og at kunne lægge en blok: uden en pris
for kl. 18 kan man ikke afgøre om det betaler sig at lade op kl. 12.

**Om fortegn og retning.** For *nu* kender vi den fysiske strømretning på
nettet, og den slår planen: planen siger hvad der burde ske, måleren siger hvad
der sker. For fremtidige halvtimer har vi kun planen, og så er batteriets
tilstand det bedste vi har.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

log = logging.getLogger(__name__)

# Under denne eksportpris regnes batteriets energi ikke for billigere end som
# så: der er altid den mulighed at sælge den. Samme gulv som Node-RED bruger.
EXPORT_FLOOR = 0.80

# Rabat på den fremtidige eksportpris. Den er fra Node-RED, hvor den var en
# forsigtighed: et salg er et gæt om fremtiden og skulle ikke løfte energiens
# værdi helt op til gættet. Den er stadig den eneste dæmpning på et salg der
# ligger mange timer ude, og den skelner ikke mellem en halv time og elleve.
EXPORT_DISCOUNT = 0.90

# Hvor tomt batteriet er, når det er tomt. Det her er anlæggets eget tal og
# ikke Predbats reserve - se ``Plan.reserve`` for forskellen. Under det kan
# inverteren ikke levere, og så kommer den næste kilowatt-time fra nettet
# eller fra solen.
BATTERY_EMPTY_PERCENT = 5.0

# Så mange halvtimer skal planen ligge i bund, før bunden er Predbats
# reserve og ikke bare et dyk.
RESERVE_SLOTS = 2

# Predbats ladetilstande er hele procenter, så en halv procent er rigeligt
# til at afgøre om en halvtime ligger i bund.
FLOOR_TOLERANCE = 0.5

# Under hold charge er tolerancen større. Planen holder batteriet et par
# point over Predbats grænse - afrundet til hele procent - og de point er
# under 1 kWh på anlæggets 42 kWh. En varmepumpe der kører en aften, bruger
# flere kilowatt-timer end det, og så nås grænsen i den første
# hold-halvtime, ikke der hvor planen tilfældigvis rammer den på procenten.
#
# Den 10. november kl. 09:20 lå planen på 10 % mod en grænse på 8 % fra
# kl. 21, og først kl. 00 på 9 mod 9. Strømmen kl. 17-21 blev «købt
# tilbage» til 2,26 ved midnat, mens den reelt manglede kl. 21 til 3,25.
HOLD_TOLERANCE = 2.5

# Over den her ladetilstand er en flad kurve ikke en reserve. Ligger planen
# stille på 70 %, er det fordi solen dækker huset. En reserve er et lavt tal.
MAX_RESERVE = 25.0

# Tabene ind i og ud af batteriet. Det er de samme tre tal Predbat regner
# med - ``input_number.predbat_inverter_loss``,
# ``input_number.predbat_battery_loss`` og
# ``input_number.predbat_battery_loss_discharge`` - og add-on'en læser dem
# levende derfra. Værdierne her gælder kun når entiteterne ikke svarer.
INVERTER_LOSS = 0.05
BATTERY_LOSS = 0.04
BATTERY_LOSS_DISCHARGE = 0.04


def round_trip(
    inverter_loss: float = INVERTER_LOSS,
    charge_loss: float = BATTERY_LOSS,
    discharge_loss: float = BATTERY_LOSS_DISCHARGE,
) -> float:
    """Hvor stor en del af en købt kilowatt-time der når ud igen.

    Strømmen gennem inverteren to gange, plus batteriets eget tab hver vej.
    Med anlæggets tal - 5 % i inverteren, 4 % ind og 4 % ud - når 0,832 kWh
    ud til varmepumpen af hver kWh der blev købt.

    Det er ikke en detalje. Det er præcis grunden til at det kan betale sig
    at lade *tankene* op mens Predbat lader batteriet: varme lagret i vand
    taber en brøkdel over en aften, hvor den samme kWh gennem batteriet
    taber en sjettedel hver eneste gang.
    """
    into = (1 - inverter_loss) * (1 - charge_loss)
    out_of = (1 - inverter_loss) * (1 - discharge_loss)
    trip = into * out_of
    return trip if 0 < trip <= 1 else 0.85


BATTERY_ROUND_TRIP = round_trip()

# Kender vi ikke ladetilstanden, antages den samme værdi som Node-RED bruger.
ASSUMED_SOC = 50.0

SLOT_MINUTES = 30

# Hvad inverteren gør i en halvtime. Det er det eneste spørgsmål planens
# tilstandsord skal besvare, for det afgør hvor varmepumpens næste
# kilowatt-time kommer fra.
DISCHARGE = "discharge"   # inverteren dækker forbruget fra batteriet
LOCKED = "locked"         # afladning sat til 0, eller der lades fra nettet
EXPORT = "export"         # der eksporteres

# Predbats ordforråd oversat til hvad inverteren gør.
#
# De fem første er anlæggets egne, bekræftet af ejeren: "demand" er
# inverteren der dækker forbruget, "chrg" er ladning fra nettet, "holdchrg"
# er Predbat der sætter afladningen til 0 (solen dækker huset, resten kommer
# fra nettet), og "exp"/"frzexp" er eksport. Resten er stavemåder af de
# samme fire handlinger, sat konservativt: alt der ikke er en afladning,
# låser batteriet.
#
# Det stod før som delstrengstest - "frzchrg" blev fanget fordi den
# indeholder "chrg", og "frzexp" fordi den indeholder "exp". Det virkede, men
# det var held, og hvert ord vi ikke kendte, faldt igennem til "batteriet er
# frit". Netop den antagelse har kostet mest.
_STATES: dict[str, str] = {
    "demand": DISCHARGE,
    "chrg": LOCKED,
    "holdchrg": LOCKED,
    "exp": EXPORT,
    "frzexp": EXPORT,
    # «holdexp»: Predbat sætter batteriets ladning til 0, så solens overskud
    # går ud på nettet. Afladningen er ikke slået fra - inverteren dækker
    # huset som i «demand». Ejeren, 11. november, efter at ordet låste
    # planen kl. 15:15 som ukendt. Det er samme handling som «frzexp»: en
    # eksport der ikke sælger batteriet - se ``_FROZEN_EXPORTS``.
    "holdexp": EXPORT,
    "dischrg": DISCHARGE,
    "discharge": DISCHARGE,
    "charge": LOCKED,
    "export": EXPORT,
    # «frzchrg» er en fejl i Predbat på det her anlæg. Ejeren har slået
    # freeze charge fra (18. oktober), men planen skriver ordet alligevel, og
    # inverteren kører Demand: kl. 00:00 den 18. sagde Predbats status
    # «Demand» mens række 0 sagde «frzchrg». Som låst blev halvtimen prissat
    # af hold-gulvet - og ligger ladetilstanden mellem reserven og gulvet,
    # blev den regnet som net, mens batteriet leverede. Som afladning er
    # det batteriet, og der lades ikke op på dens strøm.
    "frzchrg": DISCHARGE,
    "frzdischrg": LOCKED,
    "frzdis": LOCKED,
    "hold": LOCKED,
    "freeze": LOCKED,
    "frz": LOCKED,
}

# Ord hvor Predbat selv *regner* med at batteriet holdes, selv om inverteren
# kører Demand. Til prisen er de afladning (se «frzchrg» ovenfor), men
# ladetilstanden i de rækker er Predbats hold-tal: den står fladt, fordi
# Predbat tror batteriet er låst. En flad strækning dér er derfor ikke en
# bund, og den må ikke udnævne en reserve. Gennemgangen den 18. oktober: som
# afladning blev fem frzchrg-halvtimer på 22 % til reserven, og aftenens
# pris sprang fra 1,08 til 2,50 «købes tilbage».
_HELD_IN_PLAN = frozenset({"frzchrg"})

# Eksporter der ikke sælger batteriet, uden at ordet begynder med «frz».
# «holdexp» sælger kun solens overskud; batteriet lades ikke, men tømmes
# heller ikke ud på nettet - se ``Slot.frozen``.
_FROZEN_EXPORTS = frozenset({"holdexp"})

# Ordene for hold charge: der hvor ``best_charge_limit`` er et gulv - se
# ``Plan._floor``.
_HOLD_WORDS = frozenset({"holdchrg", "hold"})

# Bemærk hvad der *ikke* står der. Predbat har flere ord - "ecoo" (Eco, no
# discharge) og "idle" blandt dem - men de forekommer ikke på det her
# anlæg, og hvad de præcis betyder, ville være et gæt. Et gæt i den
# tabel er værre end ingenting: det ville se ud som viden. De låser derfor
# som ethvert andet ukendt ord, og halvtimen siger det på skærmen.

# Kilder en kilowatt-time kan komme fra. Ordet står på skærmen, så
# hvorfor-kolonnen kan skrive kilden i stedet for at klippe en tekst ved
# kolon og håbe at det første ord var en kilde.
NET = "net"
BATTERY = "batteri"
SUN = "sol"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _or(value: Any, default: float) -> float:
    """Tallet, eller standarden når det mangler - men 0 er et tal."""
    number = _number(value)
    return default if number is None else number


def _stamp(value: Any) -> float | None:
    """Predbats tidsstempel («2026-09-15T00:00:00+0200») som epoch-sekunder."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def _iso(value: Any) -> float | None:
    """Energy-pilots tidsstempel («2026-12-07T16:00:00+01:00») som epoch-sekunder."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    # Uden tidszone er tallet maskinens lokale tid og ikke anlæggets - så
    # hellere intet tidspunkt end et der kan være en time forskudt.
    return moment.timestamp() if moment.tzinfo is not None else None


# Energy-pilots handling pr. time oversat til det ord Predbat ville have
# skrevet for det samme, så resten af prisberegningen er den samme vej:
#
# * ``discharge`` - batteriet forsyner huset: Demand.
# * ``charge_sun`` - solen lader batteriet og dækker huset; batteriet er
#   ikke låst, så det er også Demand.
# * ``charge_grid`` - der lades fra nettet: «chrg», som fylder batteriet.
# * ``hold`` - afladning slået fra ved timens ladetilstand: «holdchrg», med
#   den ladetilstand som grænse - se ``Plan.from_energy_pilot``.
# * ``export`` - batteriet sælges ned til timens ladetilstand: «exp».
#
# En handling der ikke står her, går igennem som sit eget ord. Det kender
# ``_STATES`` ikke, og så låses batteriet og planen siger det - samme
# forsigtige vej som et ukendt Predbat-ord.
_EP_ACTIONS = {
    "discharge": "demand",
    "charge_sun": "demand",
    "charge_grid": "chrg",
    "hold": "holdchrg",
    "export": "exp",
}

# Ordene hvor timens ladetilstand er Predbats ladegrænse: en ladning lader
# op til den. Alle andre timer har grænsen 0 - intet hold-gulv.
#
# Holdet er med vilje *ikke* her. Predbats «holdchrg» har en fast grænse:
# bruges der mere før, købes der fra nettet ved grænsen. Energy-pilots
# «hold» er det trin hvor niveauet står stille (``engine.py``: ``k == j``),
# og planen regnes forfra med den målte ladetilstand. En kilowatt-time
# brugt før holdet, flytter hele holdet ned og mangler ved det næste salg -
# så holdet er ikke en bund, energien går igennem det. Som gulv skar det
# morgendagens salg kl. 17 væk, og kl. 08 blev 1,08 «genanskaffelse» i
# stedet for salget (gennemgangen den 7. december).
_EP_LIMIT_WORDS = frozenset({"chrg"})


Limits = tuple[tuple[float, float], ...]


def limit_series(attributes: Any) -> Limits | None:
    """Predbats grænse pr. tidspunkt, læst af ``results``.

    ``predbat.best_charge_limit`` og ``predbat.best_export_limit`` bærer
    begge en trappe: et tidsstempel og den ladetilstand der gælder derfra og
    til det næste. Ladegrænsen er hvor hold charge slår til - 0 betyder
    intet hold, og så må der aflades til anlæggets nulpunkt. Eksportgrænsen
    er hvor langt der sælges ned til - 100 betyder at der ikke sælges.

    Kun procent. Melder entiteten noget andet, kan den ikke sammenlignes med
    planens ``soc_percent``, og så er svaret ingenting.
    """
    if not isinstance(attributes, dict):
        return None
    unit = str(attributes.get("unit_of_measurement", "")).strip().lower()
    if unit not in ("", "%", "percent"):
        return None
    results = attributes.get("results")
    if not isinstance(results, dict):
        return None
    steps = []
    for key, value in results.items():
        at, percent = _stamp(key), _number(value)
        if at is not None and percent is not None:
            steps.append((at, percent))
    return tuple(sorted(steps)) or None


def _first_half_hour(attributes: Any, rows: Any) -> float | None:
    """Hvornår række 0 i Predbats plan begynder.

    Hver række bærer ``slot_minute`` - minutter efter midnat, rundet ned til
    halvtimen - og planen bærer midnat i ``time``. Rækkens egen ``time`` er
    ikke svaret for række 0: den står på det minut Predbat regnede (16:55),
    ikke på halvtimen (16:30). Fra række 1 er den halvtimen, så den er
    tilbagefaldet.
    """
    if not isinstance(rows, list) or not rows:
        return None
    raw = attributes.get("raw") if isinstance(attributes, dict) else None
    midnight = _stamp(raw.get("time")) if isinstance(raw, dict) else None
    first = rows[0] if isinstance(rows[0], dict) else {}
    minute = _number(first.get("slot_minute"))
    if midnight is not None and minute is not None:
        return midnight + minute * 60
    if len(rows) > 1 and isinstance(rows[1], dict):
        second = _stamp(rows[1].get("time"))
        if second is not None:
            return second - SLOT_MINUTES * 60
    return None


@dataclass(frozen=True)
class Slot:
    """En halv time i Predbats plan. Index 0 er den vi står i."""

    index: int
    state: str
    import_price: float | None
    export_price: float | None
    soc_percent: float | None
    # Rækkens eget mål - ``state_target`` i Predbats plan. I en
    # eksporthalvtime er det hvor langt der sælges ned til. Det er det
    # samme tal som ``best_export_limit``, men den har kun trin på hele
    # timer, og en enkelt eksporthalvtime kl. 09:30 eller 17:30 stod der
    # som 100: intet salg. Rækken siger det for hver halvtime.
    target: float | None = None

    @property
    def minutes_ahead(self) -> int:
        return self.index * SLOT_MINUTES

    @property
    def word(self) -> str:
        """Tilstanden som ét renset ord — det er sådan den slås op."""
        return self.state.strip().lower()

    @property
    def mode(self) -> str:
        """Hvad inverteren gør i den halvtime.

        En tom tilstand er «ingenting planlagt», og så kører anlægget som det
        plejer: inverteren dækker forbruget. Et ord vi ikke kender, låser
        batteriet — så koster halvtimen importprisen i stedet for at blive
        læst som et frit batteri. Det er den forsigtige vej og den rigtige: en
        for høj pris koster en opladning vi kunne have taget, en for lav
        tømmer batteriet på en løgn.
        """
        if not self.word:
            return DISCHARGE
        return _STATES.get(self.word, LOCKED)

    @property
    def understood(self) -> bool:
        """Kunne vi overhovedet tyde hvad Predbat har planlagt her?"""
        return not self.word or self.word in _STATES

    @property
    def refills(self) -> bool:
        """Bliver batteriet *fyldt op* i den halvtime?

        Ikke det samme som at være bundet. «Hold charge» låser afladningen og
        holder ladetilstanden, men den hæver den ikke — batteriet får ikke
        mere i sig, og en halvtime der venter på at blive toppet op, venter
        forgæves på den. Kun en rigtig ladning tæller.
        """
        return self.word in ("chrg", "charge")

    @property
    def locked(self) -> bool:
        """Batteriet er bundet — enten lades det, eller afladning er slået fra."""
        return self.mode == LOCKED

    @property
    def exporting(self) -> bool:
        return self.mode == EXPORT

    @property
    def frozen(self) -> bool:
        """Er det en frossen tilstand - «frzexp», «frzchrg» og slægtninge?

        Forskellen mellem «exp» og «frzexp» er om batteriet faktisk sælges:
        en almindelig eksport tømmer det ud på nettet, en frossen gør ikke.
        Derfor tæller en frossen eksport hverken som salg i sin egen halvtime
        eller som det salg batteriets strøm gemmes til.
        """
        return (
            self.word.startswith("frz")
            or "freeze" in self.word
            or self.word in _FROZEN_EXPORTS
        )


@dataclass(frozen=True)
class Price:
    """En marginalpris med to begrundelser, en kort og en lang.

    ``reason`` er det ene ord der skal stå på skærmen: hvor kilowatt-timen
    kommer fra, eller — når det er derfor den er dyr — at den kan sælges.
    Ordforrådet er med vilje lille, for en plan man skal læse en forklaring
    for at forstå, bliver ikke læst:

    ``net`` · ``net, lader op`` · ``batteri`` · ``sol`` · ``eksport``

    («købes tilbage» var et sjette ord indtil 0.108.0, hvor batteriets pris
    holdt op med at læse planens bund - se ``Plan._battery_value``.)

    ``detail`` er regnestykket bag: hvilken gren der svarede, og med hvilket
    tal. Den står i fejlsøgningsfilen og ingen andre steder. Uden den kan man
    ikke bagefter se forskel på "0,26 kr fordi batteriet lades billigt om en
    time" og "0,26 kr fordi vi smider strøm ud til den pris netop nu" — og de
    to fører til helt forskellige beslutninger en time senere.
    """

    kr_per_kwh: float
    reason: str
    # Hvor kilowatt-timen kommer fra: ``NET``, ``BATTERY`` eller ``SUN``.
    # Begrundelsen forklarer *hvorfor* den koster det den koster; kilden er
    # hvor strømmen fysisk kommer fra, og de to er ikke det samme. En
    # halvtime hvor der eksporteres, henter strømmen i batteriet og koster
    # den mistede indtægt - kilde ``BATTERY``, begrundelse "eksport".
    source: str = NET
    # Regnestykket bag. Kun til fejlsøgningsfilen.
    detail: str = ""


@dataclass(frozen=True)
class Grid:
    """Det anlægget måler lige nu. Kendes kun for indeværende halvtime.

    **Ingen af målingerne afgør en pris.** Det er værd at sige lige ud, for
    to af dem gjorde, og det var fejlen bag de fjorten kildeskift den
    10. september: retningen på én stikprøve fik lov at slå en stabil,
    planbaseret pris ihjel hvert minut. Priserne kommer fra planen; målingerne
    er til balancen i debug-filen og til at begrundelsen kan sige at solen
    dækker huset når den gør.

    Fortegnene er anlæggets:

    * ``grid_power`` — **negativ når der sælges til nettet, positiv når der
      købes.** Rent balancetal.
    * ``battery_power`` — positiv når batteriet aflader. Bruges kun af
      ``solar_covering``.
    * ``inverter_ac`` — vekselstrøm ud af inverteren, altså sol plus batteri.
      **Negativ når batteriet lades.** Rent balancetal.
    * ``pv_power`` — jævnstrøm ind fra panelerne, aldrig under nul.
    * ``discharge_floor`` — ikke en måling, men den grænse Predbat lige nu
      har skrevet til inverteren: ladetilstanden der må aflades ned til.
      Under hold charge er det den, ikke reserven, der binder. Den kommer fra
      planen, ikke fra en måler, og den afgør derfor gerne en pris.
    """

    battery_power: float = 0.0
    grid_power: float = 0.0
    pv_power: float = 0.0
    inverter_ac: float = 0.0
    discharge_floor: float | None = None

    @property
    def battery_discharging(self) -> bool:
        return self.battery_power > 500

    @property
    def importing(self) -> bool:
        return self.grid_power > 200

    @property
    def solar_covering(self) -> bool:
        """Dækker solcellerne huset lige nu?

        Målt, ikke udledt: panelerne leverer, batteriet aflader ikke, og der
        købes ikke.

        Det gør ikke solen til kilden for den *næste* kilowatt-time. Er der
        intet overskud, kommer den fra batteriet eller nettet; er der
        overskud, går det til eksport, og så er prisen den mistede indtægt.
        Men det hører med i begrundelsen, for det er det man ser på anlægget.
        """
        return (
            self.pv_power > 200
            and not self.battery_discharging
            and not self.importing
        )


class Plan:
    """Predbats plan, læst som en række marginalpriser."""

    def __init__(
        self,
        slots: tuple[Slot, ...],
        trip: float = BATTERY_ROUND_TRIP,
        export_floor: float = EXPORT_FLOOR,
        empty_percent: float = BATTERY_EMPTY_PERCENT,
        starts_at: float | None = None,
        charge_limits: Limits | None = None,
        export_limits: Limits | None = None,
        battery_value: float | None = None,
    ) -> None:
        self.slots = slots
        # Predbats egen værdi af en kilowatt-time på batteriet i halvtimen vi
        # står i, i kr - ``value_per_kwh_now``. ``None`` når den ikke kendes;
        # så regnes genanskaffelsen selv. Se ``_battery_value``.
        #
        # Nul og negativ er gyldige tal - ved negative priser kan det være
        # Predbats svar - så kun et tal der slet ikke er et tal, er ukendt.
        self.battery_value = (
            float(battery_value)
            if isinstance(battery_value, (int, float)) and math.isfinite(battery_value)
            else None
        )
        # Hvornår række 0 begynder, som epoch-sekunder - halvtimen Predbat
        # stod i da den regnede. ``None`` når planen ikke siger det.
        self.starts_at = starts_at
        # Predbats egne grænser pr. tidspunkt - se ``limit_series``. Når de
        # kendes, er det dem gulvet og salget måles mod, og reserven nedenfor
        # er kun tilbagefaldet.
        self.charge_limits = charge_limits
        self.export_limits = export_limits
        # Hvornår batteriet er tomt. Anlæggets tal, ikke Predbats reserve.
        self.empty_percent = empty_percent
        self.round_trip = trip if 0 < trip <= 1 else BATTERY_ROUND_TRIP
        self.export_floor = export_floor
        # Predbats reserve står ikke i planen, men den kan læses af den.
        self.reserve = self._find_reserve()
        # Billigste importpris fra hver halvtime og resten af horisonten ud.
        # Regnet én gang bagfra; genanskaffelsesprisen slår op i den.
        self._cheapest_ahead = self._suffix_min_import()

    def _suffix_min_import(self) -> tuple[float | None, ...]:
        cheapest: list[float | None] = [None] * len(self.slots)
        best: float | None = None
        for index in range(len(self.slots) - 1, -1, -1):
            price = self.slots[index].import_price
            if price is not None and (best is None or price < best):
                best = price
            cheapest[index] = best
        return tuple(cheapest)

    def replacement_cost(self, index: int = 0) -> float:
        """Hvad en kilowatt-time fra batteriet koster at lægge tilbage.

        Ikke hvad energien kostede engang. Det tal — gennemsnitsprisen — er
        sunk cost, og det var kilden til de fleste forkerte valg vi har set:
        en kWh solen lagde i batteriet gratis, er ikke gratis at *bruge*, for
        den skal skaffes igen.

        Prisen er derfor den billigste import der er tilbage i horisonten,
        ganget op med tabet hele vejen rundt: bruger vi en kWh nu, skal der
        købes 1/0,832 for at have den igen. Det er den samme tanke som
        Predbats ``value_per_kwh_now`` bygger på - se ``_battery_value``,
        hvor den er tilbagefaldet når Predbats tal mangler.

        Aldrig under eksportgulvet: der er altid den mulighed at sælge.

        Salgssiden ligger med vilje ikke her. Et planlagt salg er den anden
        udvej - sælg en kilowatt-time mindre - og det gælder kun hvis energien
        stadig er der når salget kommer, og over reserven. De betingelser
        hører hjemme i ``_sold_price``, hvor de kan stilles.
        """
        cheapest = self._cheapest_ahead[index] if 0 <= index < len(self._cheapest_ahead) else None
        if cheapest is None:
            return self.export_floor
        return max(cheapest / self.round_trip, self.export_floor)

    @property
    def cheapest_import(self) -> float | None:
        """Den billigste import i hele planen fra halvtime 0."""
        return self._cheapest_ahead[0] if self._cheapest_ahead else None

    def with_battery_value(self, value: float | None) -> Plan:
        """Den samme plan med Predbats batteriværdi sat - se ``_battery_value``."""
        return Plan(
            self.slots,
            self.round_trip,
            self.export_floor,
            self.empty_percent,
            starts_at=self.starts_at,
            charge_limits=self.charge_limits,
            export_limits=self.export_limits,
            battery_value=value,
        )

    def with_soc_now(self, soc: float | None) -> Plan:
        """Den samme plan med den målte ladetilstand i halvtime 0.

        Kun til Energy-pilot: dens rækker kender ladetilstanden efter hver
        time, ikke nu. Predbats række 0 bærer sin egen, og den røres ikke.
        """
        if soc is None or not self.slots:
            return self
        return Plan(
            (replace(self.slots[0], soc_percent=soc),) + self.slots[1:],
            self.round_trip,
            self.export_floor,
            self.empty_percent,
            starts_at=self.starts_at,
            charge_limits=self.charge_limits,
            export_limits=self.export_limits,
            battery_value=self.battery_value,
        )

    def __len__(self) -> int:
        return len(self.slots)

    # ------------------------------------------------------ genafspilning

    def to_replay(self, rows: int | None = None) -> dict[str, Any]:
        """Planen som den kan bygges op igen - til logbogen.

        ``to_raw`` er et udtræk til skærmen; der mangler grænsernes trapper, og
        en genafspilning ville regne andre priser end dem beslutningen blev
        truffet på. Her står præcis det ``__init__`` tager, så
        ``from_replay(to_replay())`` giver den samme marginalpris i hver række.
        """
        slots = self.slots if rows is None else self.slots[:rows]
        return {
            "rækker": [
                [s.state, s.import_price, s.export_price, s.soc_percent, s.target]
                for s in slots
            ],
            "tur": self.round_trip,
            "eksportgulv": self.export_floor,
            "tom": self.empty_percent,
            "start": self.starts_at,
            "ladegrænser": [list(x) for x in self.charge_limits] if self.charge_limits else None,
            "salgsgrænser": [list(x) for x in self.export_limits] if self.export_limits else None,
            "batteriværdi": self.battery_value,
        }

    @classmethod
    def from_replay(cls, raw: Any) -> Plan | None:
        """Planen fra logbogen. ``None`` når linjen ikke kan læses."""
        if not isinstance(raw, dict) or not isinstance(raw.get("rækker"), list):
            return None
        # Logbogen fra 0.101.0 havde også «rækker», men med skærmudtrækkets
        # kolonner (minutter, tilstand, import …). Læst her ville tilstanden
        # blive «0» og eksportprisen importprisen - uden en fejl.
        if "kolonner" in raw or any(
            not isinstance(r, list) or len(r) != 5 or not isinstance(r[0], str)
            for r in raw["rækker"]
        ):
            return None
        try:
            slots = tuple(
                Slot(
                    index=i,
                    state=str(r[0]),
                    import_price=_number(r[1]),
                    export_price=_number(r[2]),
                    soc_percent=_number(r[3]),
                    target=_number(r[4]),
                )
                for i, r in enumerate(raw["rækker"])
            )

            def limits(value: Any) -> Limits | None:
                if not isinstance(value, list) or not value:
                    return None
                return tuple((float(a), float(b)) for a, b in value)

            return cls(
                slots,
                trip=_or(raw.get("tur"), BATTERY_ROUND_TRIP),
                export_floor=_or(raw.get("eksportgulv"), EXPORT_FLOOR),
                empty_percent=_or(raw.get("tom"), BATTERY_EMPTY_PERCENT),
                starts_at=_number(raw.get("start")),
                charge_limits=limits(raw.get("ladegrænser")),
                export_limits=limits(raw.get("salgsgrænser")),
                battery_value=_number(raw.get("batteriværdi")),
            )
        except (TypeError, ValueError, IndexError):
            return None

    @property
    def horizon_minutes(self) -> int:
        return len(self.slots) * SLOT_MINUTES

    # ----------------------------------------------------------------- indlæs

    @classmethod
    def from_predbat(
        cls,
        attributes: Any,
        trip: float = BATTERY_ROUND_TRIP,
        export_floor: float = EXPORT_FLOOR,
        empty_percent: float = BATTERY_EMPTY_PERCENT,
        charge_limits: Limits | None = None,
        export_limits: Limits | None = None,
        battery_value: float | None = None,
        warn: bool = True,
    ) -> Plan:
        """Læs ``predbat.plan_html``'s ``raw.rows``.

        Priserne kommer i øre og skal divideres med 100 — samme antagelse som
        Node-RED gør, og den er efterprøvet mod det kørende anlæg.
        """
        rows: Any = []
        if isinstance(attributes, dict):
            raw = attributes.get("raw")
            if isinstance(raw, dict):
                rows = raw.get("rows") or []

        slots = []
        for index, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            import_rate = _number(row.get("import_rate"))
            export_rate = _number(row.get("export_rate"))
            slots.append(
                Slot(
                    index=index,
                    state=str(row.get("state") or "").lower(),
                    import_price=import_rate / 100 if import_rate is not None else None,
                    export_price=export_rate / 100 if export_rate is not None else None,
                    soc_percent=_number(row.get("soc_percent")),
                    target=_number(row.get("state_target")),
                )
            )
        plan = cls(
            tuple(slots),
            trip,
            export_floor,
            empty_percent,
            starts_at=_first_half_hour(attributes, rows),
            charge_limits=charge_limits,
            export_limits=export_limits,
            battery_value=battery_value,
        )
        unknown = sorted({s.state for s in plan.slots if not s.understood})
        if unknown and warn:
            # Sig det én gang pr. plan, ikke én gang pr. halvtime.
            log.warning(
                "ukendte Predbat-tilstande i planen: %s - batteriet låses "
                "konservativt, og prisen kan derfor være for høj",
                ", ".join(repr(u) for u in unknown),
            )
        return plan

    @classmethod
    def from_energy_pilot(
        cls,
        attributes: Any,
        trip: float = BATTERY_ROUND_TRIP,
        export_floor: float = EXPORT_FLOOR,
        empty_percent: float = BATTERY_EMPTY_PERCENT,
        soc_now: float | None = None,
        warn: bool = True,
    ) -> Plan:
        """Læs ``sensor.energipilot``'s ``plan`` - én række pr. time.

        Rækkerne begynder ved midnat i dag. De timer der er gået, har kun
        pris og sol; planen begynder ved den første række med en
        ``action``, og den slutter ved den første række bagefter der ikke
        har en - eller hvor timerne ikke længere følger hinanden.

        Hver time bliver til to halvtimer med samme pris, så resten af
        add-on'en kan regne som den gør med Predbat. Priserne er i kr, ikke
        øre.

        ``soc`` i en række er ladetilstanden *efter* timen; halvtimens
        ``soc_percent`` er den ved halvtimens *begyndelse*. Første halvtime
        får derfor timen før's tal, og anden halvtime midtpunktet. Den
        første time har ingen time før, og så bruges ``soc_now`` - den målte
        ladetilstand. Timens eget tal er ikke et svar: det er *efter* timen,
        og en eksporttime der sælger ned til netop det tal, ville ikke se ud
        som et salg, og den sidste afladningstime før bunden ville stå på
        bunden og blive prissat som nettet (gennemgangen den 7. december).
        Kun uden måling falder vi tilbage på det.

        Energy-pilot har ingen ladegrænse-entitet. Trappen bygges af
        rækkerne - se ``_EP_LIMIT_WORDS``.

        ``warn`` er fra når planen kun vises: en kilde der ikke bruges, skal
        ikke fylde loggen hvert minut.
        """
        rows: Any = attributes.get("plan") if isinstance(attributes, dict) else None
        if not isinstance(rows, list):
            rows = []

        slots: list[Slot] = []
        limits: list[tuple[float, float]] = []
        starts_at: float | None = None
        expected: float | None = None
        last_t: Any = None
        previous: float | None = None
        for row in rows:
            if not isinstance(row, dict):
                if starts_at is not None:
                    break
                continue
            action = str(row.get("action") or "").strip().lower()
            at = _iso(row.get("t"))
            if not action or at is None:
                # Før planen: en time der er gået. Efter: planens ende.
                if starts_at is not None:
                    break
                continue
            if expected is not None and abs(at - expected) > 60:
                # Et hul i timerne ville forskyde alt efter det. Hellere en
                # kortere plan end en der står forkert på uret - men sagt
                # højt, for skifter Energy-pilot til kvarterer, ville planen
                # ellers stille blive én time lang.
                if warn:
                    log.warning(
                        "Energy-pilots plan springer fra %s til %s - planen "
                        "afkortes dér",
                        last_t,
                        row.get("t"),
                    )
                break
            if starts_at is None:
                starts_at = at
            expected = at + 2 * SLOT_MINUTES * 60
            last_t = row.get("t")

            word = _EP_ACTIONS.get(action, action)
            price = _number(row.get("price"))
            sell = _number(row.get("sell"))
            after = _number(row.get("soc"))
            if previous is not None:
                before = previous
            elif soc_now is not None:
                before = soc_now
            else:
                before = after
            middle = (
                (before + after) / 2
                if before is not None and after is not None
                else after
            )
            target = after if word == "exp" else None
            for soc in (before, middle):
                slots.append(
                    Slot(
                        index=len(slots),
                        state=word,
                        import_price=price,
                        export_price=sell,
                        soc_percent=soc,
                        target=target,
                    )
                )
            limits.append(
                (at, after if word in _EP_LIMIT_WORDS and after is not None else 0.0)
            )
            previous = after

        plan = cls(
            tuple(slots),
            trip,
            export_floor,
            empty_percent,
            starts_at=starts_at,
            charge_limits=tuple(limits) or None,
        )
        unknown = sorted({s.state for s in plan.slots if not s.understood})
        if unknown and warn:
            log.warning(
                "ukendte Energy-pilot-handlinger i planen: %s - batteriet "
                "låses konservativt, og prisen kan derfor være for høj",
                ", ".join(repr(u) for u in unknown),
            )
        return plan

    def aligned(self, half_hour: float) -> Plan:
        """Planen med række 0 i den halvtime der begynder ``half_hour``.

        Predbat regner ca. hvert femte minut, og række 0 er den halvtime den
        stod i da den regnede. Den 15. september var planen skrevet 16:55:14
        med første række i halvtimen 16:30 - så læst kl. 17:02 var række 0
        en halvtime der var forbi, og alt blev forskudt en halv time: prisen
        nu var den gamle, og en blok kunne løbe ind i den dyre halvtime.

        Rækker der er forbi, springes over. Kender planen ikke sin første
        halvtime, eller ligger den ikke bagud, står den som den er.
        """
        if self.starts_at is None:
            return self
        behind = int(round((half_hour - self.starts_at) / (SLOT_MINUTES * 60)))
        if behind <= 0:
            return self
        slots = tuple(replace(s, index=s.index - behind) for s in self.slots[behind:])
        return Plan(
            slots,
            self.round_trip,
            self.export_floor,
            self.empty_percent,
            starts_at=self.starts_at + behind * SLOT_MINUTES * 60,
            charge_limits=self.charge_limits,
            export_limits=self.export_limits,
            battery_value=self.battery_value,
        )

    # ------------------------------------------------------------------ opslag

    def to_raw(self) -> dict[str, Any]:
        """Planen som almindelige tal — til debug-filen."""
        return {
            "replacement_cost": self.replacement_cost(),
            "battery_value": self.battery_value,
            "round_trip": self.round_trip,
            "export_floor": self.export_floor,
            "reserve": self.reserve,
            "empty_percent": self.empty_percent,
            "horizon_minutes": self.horizon_minutes,
            "slots": [
                {
                    "minutes": s.minutes_ahead,
                    "state": s.state,
                    "import": s.import_price,
                    "export": s.export_price,
                    "soc": s.soc_percent,
                    "floor": self._floor(s),
                    "export_limit": self._limit_at(self.export_limits, s),
                    "target": s.target,
                    "sells": self.sells(s),
                }
                for s in self.slots
            ],
        }

    def at(self, minutes_ahead: int = 0) -> Slot | None:
        index = max(0, minutes_ahead) // SLOT_MINUTES
        return self.slots[index] if index < len(self.slots) else None

    def _next_where(self, predicate: Any, after: int = 0) -> Slot | None:
        for slot in self.slots[after:]:
            if predicate(slot):
                return slot
        return None

    # -------------------------------------------------------------- reserven

    def _find_reserve(self) -> float | None:
        """Predbats reserve: den ladetilstand planen falder ned til og bliver
        liggende på.

        **Den er ikke en bund for varmepumpen.** Anlægget er først tomt ved
        5 %, og reserven på 12-15 % er 5 kWh Predbat holder tilbage til
        uplanlagt forbrug — og en varmepumpe der starter, *er* uplanlagt
        forbrug. Den energi må bruges; Predbat vil bare ikke sælge den.

        Derfor er reserven et loft over hvad der kan **eksporteres**, ikke et
        gulv under hvad der kan bruges, og det er kun dér den bruges: en
        kommende eksport er ikke et alternativ til den energi der ligger
        under reserven, for den bliver aldrig solgt.

        Tre krav, og de holder tre andre ting ude: bunden skal ligge lavt (en
        flad kurve i 70 % er solen der dækker), den skal holde i mere end én
        halvtime (et dyk er ikke en bund), og en af halvtimerne skal være en
        hvor batteriet måtte aflade. Står ladetilstanden stille fordi Predbat
        holder batteriet, er det et hold og ikke en reserve.

        En eksport tæller derimod med, når den ligger dernede sammen med en
        afladning: Predbat sælger ikke under reserven, så en frossen eksport
        på bunden ligger der netop fordi det *er* bunden. Kravet er kun at
        bunden også ses ét sted hvor batteriet havde lov at levere — ellers
        kunne et hold alene udnævne en reserve.
        """
        levels = [s.soc_percent for s in self.slots if s.soc_percent is not None]
        if not levels:
            return None
        floor = min(levels)
        if floor > MAX_RESERVE:
            return None
        resting = [
            s
            for s in self.slots
            if s.soc_percent is not None
            and s.soc_percent <= floor + FLOOR_TOLERANCE
            and s.mode != LOCKED
            and s.word not in _HELD_IN_PLAN
        ]
        if len(resting) < RESERVE_SLOTS:
            return None
        return floor if any(s.mode == DISCHARGE for s in resting) else None

    def _at_bottom(self, slot: Slot) -> bool:
        """Er batteriet tomt i den halvtime?

        Tomt, ikke «på reserven». Anlægget kan aflade til 5 %, og de 12-15 %
        Predbat planlægger efter, er penge på bogen og ikke en mur — se
        ``_find_reserve``. Under det punkt kan inverteren ikke levere, og så
        kommer den næste kilowatt-time fra nettet eller fra solen.
        """
        if slot.soc_percent is None:
            return False
        return slot.soc_percent <= self.empty_percent

    def _depleted(self, slot: Slot) -> bool:
        """Er planen nået ned til sit gulv i den halvtime?

        Gulvet er halvtimens eget - se ``_floor``: Predbats hold-grænse når
        der er en, ellers anlæggets nulpunkt. Forskellen på den her og
        ``_at_bottom`` er hvem der spørger: ``_at_bottom`` spørger om
        inverteren kan levere *nu*, og der er 5 % svaret. Den her spørger om
        planen har mere at give af - når kurven rammer gulvet, er der ikke
        mere tilbage af den energi der ligger i batteriet i dag.
        """
        if slot.soc_percent is None:
            return False
        floor = self._floor(slot)
        # Kun et rigtigt hold-gulv får den store tolerance - se
        # ``HOLD_TOLERANCE``. Er gulvet anlæggets nulpunkt, er det de 5 %.
        held = slot.word in _HOLD_WORDS and floor > self.empty_percent
        tolerance = HOLD_TOLERANCE if held else FLOOR_TOLERANCE
        return slot.soc_percent <= floor + tolerance

    def _sale_floor(self, slot: Slot) -> float:
        """Hvor langt der sælges ned til i en eksporthalvtime.

        Rækkens eget mål først, så Predbats trappe, og først uden nogen af
        dem reserven fra kurven eller anlæggets nulpunkt.
        """
        if slot.target is not None:
            return slot.target
        limit = self._limit_at(self.export_limits, slot)
        if limit is not None:
            return limit
        return self.reserve if self.reserve is not None else self.empty_percent

    def sells(self, slot: Slot) -> bool:
        """Sælger halvtimen faktisk noget af batteriet?

        «exp» er ikke nok. Står ladetilstanden allerede på eller under
        grænsen, sælges der intet, og så er halvtimen en almindelig
        halvtime hvor inverteren dækker huset. Uden ladetilstand kan det
        ikke afgøres her, og så er ordet svaret.
        """
        if not slot.exporting or slot.frozen or slot.export_price is None:
            return False
        if slot.soc_percent is None:
            return True
        return slot.soc_percent > self._sale_floor(slot)

    def _limit_at(self, limits: Limits | None, slot: Slot) -> float | None:
        """Grænsen der gælder når halvtimen begynder, eller ``None``.

        Trappen gælder fra hvert tidsstempel til det næste. Ligger halvtimen
        før det første trin, eller kender planen ikke sin egen tid, er der
        intet at slå op.
        """
        if limits is None or self.starts_at is None:
            return None
        at = self.starts_at + slot.index * SLOT_MINUTES * 60
        value = None
        for stamp, percent in limits:
            if stamp > at:
                break
            value = percent
        return value

    def _floor(self, slot: Slot) -> float:
        """Hvor langt planen aflader i den halvtime - Predbats ord for det.

        ``best_charge_limit`` er ladetilstanden hvor hold charge slår til -
        Predbats sikkerhedsgulv. Planen bygger på en solprognose, og bruges
        der mere end ventet, når batteriet grænsen tidligere; så stopper
        Predbat det, og resten købes fra nettet, så energien gemmes til de
        dyre timer. En kilowatt-time brugt før, er altså købt dér.

        Grænsen er kun et gulv i en hold-halvtime. I alle andre er tallet
        enten 0 (intet hold), målet for en ladning eller et trin der står
        tilbage efter planens sidste vindue - og så må inverteren aflade til
        anlæggets nulpunkt. Det samme gælder før seriens første trin: findes
        serien, er der intet hold dér.

        Her stod reserven, fundet på kurven alene, og den 18. oktober
        udnævnte den 21 % til bund - det sted hvor solen begyndte at bære
        huset kl. 09. Strømmen kl. 06-09 blev «købt tilbage» til 3,02 i
        stedet for at lades om natten til 1,80, og huset kørte pillefyr.
        Predbats grænse stod hele formiddagen på 0. Kurven kan ikke skelne en
        reserve fra en solopgang; grænsen kan.

        Kun uden serien falder vi tilbage på reserven fra kurven.
        """
        if self.charge_limits is None or self.starts_at is None:
            return self.reserve if self.reserve is not None else self.empty_percent
        # Et hold står *på* sin grænse eller over den - ellers ville Predbat
        # lade og ikke holde. En grænse over planens ladetilstand er derfor
        # ikke et gulv men et trin der står tilbage, og 100 % over et
        # batteri på 38 % ville gøre hver nat til en bund.
        limit = self._limit_at(self.charge_limits, slot)
        if (
            slot.word in _HOLD_WORDS
            and limit is not None
            and limit > 0
            and (slot.soc_percent is None or limit <= slot.soc_percent + FLOOR_TOLERANCE)
        ):
            return max(limit, self.empty_percent)
        return self.empty_percent

    def _runs_dry(self, slot: Slot) -> Slot | None:
        """Hvornår planen bruger den energi der ligger i batteriet nu.

        Energi kan ikke krydse en bund. Falder ladetilstanden ned til gulvet
        inden batteriet fyldes igen, er den kilowatt-time der ligger der nu,
        allerede lovet til huset før da - og hvad der sker på den anden side
        af bunden, er en anden energi.

        Ligger vi *allerede* på gulvet, løber der ikke noget tørt forude:
        så er der ingen nedstigning at datere, og prisen hører til de andre
        grene. Det er også det der holder reserven fra at blive en mur -
        se ``_find_reserve``.
        """
        if slot.soc_percent is None or self._depleted(slot):
            return None
        return self._next_where(self._depleted, slot.index + 1)

    def _may_still_discharge(self, slot: Slot, floor: float | None) -> bool:
        """Er «bundet» alligevel ikke helt bundet?

        Hold charge låser ikke batteriet fast — Predbat skriver et gulv til
        inverteren, og over det gulv leverer batteriet stadig. Sættes holdet
        ti point under ladetilstanden, er de ti point batteriets energi, og
        den næste kilowatt-time kommer derfra og ikke fra nettet.

        Gælder kun hold, ikke en rigtig ladning: mens der lades fra nettet,
        aflader inverteren ikke uanset hvor fyldt batteriet er. Og kun for
        den halvtime vi står i — gulvet er hvad der er skrevet til
        inverteren *nu*, ikke et løfte om klokken 18. Kender vi ikke gulvet
        for en halvtime længere fremme, er nettet det forsigtige svar.
        """
        if floor is None or slot.refills or slot.soc_percent is None:
            return False
        return slot.soc_percent > floor

    def _grid_or_sun(self, grid: Grid | None) -> str:
        """Nettet — eller solen, når vi kan måle at det er den der bærer.

        Er batteriet ude af spillet, kommer den næste kilowatt-time fra
        nettet eller fra solcellerne, og de to kan ikke skelnes af planen
        alene. Måler vi at panelerne bærer huset uden at der købes, er det
        solen; ellers er nettet det ærlige svar. For en halvtime længere
        fremme er der ingen måling, og så er det nettet.
        """
        return SUN if grid is not None and grid.solar_covering else NET

    # ---------------------------------------------------------- marginalpris

    def marginal(self, minutes_ahead: int = 0, grid: Grid | None = None) -> Price | None:
        """Hvad en ekstra kilowatt-time koster i den halvtime.

        ``grid`` gælder kun indeværende halvtime: den fysiske måling slår
        planen, fordi planen siger hvad der burde ske, og måleren hvad der sker.
        """
        slot = self.at(minutes_ahead)
        if slot is None:
            return None

        # Målingen beskriver kun den halvtime vi står i. Lod vi den gælde
        # fremad, ville "der går strøm ud lige nu" blive til en påstand om
        # klokken 18 — og hele pointen med at læse planen ville være tabt.
        if slot.index > 0:
            grid = None

        # Gulvet Predbat har skrevet til inverteren. Som målingerne gælder
        # det kun den halvtime vi står i.
        floor = grid.discharge_floor if grid is not None else None

        # 1. Sælger planen i den halvtime, er prisen den indtægt vi giver
        #    afkald på. Kilden er derimod ikke «eksport», for eksport er
        #    ikke et sted strøm kommer fra: en almindelig eksport tømmer
        #    batteriet ud på nettet, så den kilowatt-time varmepumpen tager,
        #    er batteriets.
        #
        #    En frossen eksport er ikke et salg. Her fik «frzexp» før
        #    eksportprisen med solen som kilde, og den 15. september kl. 10:30
        #    blev en frzexp-halvtime til 1,00 derfor 1,7 øre dyrere i varme end
        #    batteriets 0,94 omkring den - nok til at være et dyrt stræk, og
        #    der blev ladet op mod det. Anlæggets ejer har afgjort at den ikke
        #    tæller som en rigtig eksport, så den prissættes som enhver anden
        #    halvtime hvor inverteren dækker huset: af batteriets værdi
        #    nedenfor. Det er samme regel som ``_next_sale`` allerede fulgte.
        #
        #    Her stod før ``physical_export or slot.exporting``, så måleren
        #    kunne udløse grenen på egen hånd. Det var forkert: måleren
        #    kender kun det aktuelle øjeblik, og grenen svarer med den
        #    *aktuelle* halvtimes rå tarif. Den 10. september lå den på 1,31
        #    mens batterigrenen med rette værdisatte energien til 3,04 mod
        #    aftenens top - så hvert minut hvor huset tilfældigvis sendte
        #    strøm ud, faldt prisen til under det halve og beslutningen vippede.
        #
        #    Og en eksport der ikke sælger noget, er heller ikke et salg -
        #    se ``sells``.
        if self.sells(slot):
            if slot.export_price is not None:
                return Price(
                    slot.export_price,
                    "eksport",
                    BATTERY,
                    detail="der sælges i den halvtime - prisen er den "
                    "indtægt vi giver afkald på",
                )

        # 2. Batteriet er bundet. Varmepumpen kører på nettet.
        #
        #    Det er "hold charge": Predbat sætter afladningen til 0, solen
        #    dækker huset så langt den rækker, og resten kommer fra nettet.
        #    Det er også "chrg", hvor der oven i købet lades fra nettet.
        #    Men "hold charge" er ikke det samme som "ingen strøm": Predbat
        #    skriver et gulv til inverteren, og ligger ladetilstanden over
        #    det, leverer batteriet stadig. Så falder vi igennem til
        #    batterigrenen - de point ned til gulvet er rigtig energi.
        if slot.locked and not self._may_still_discharge(slot, floor):
            if slot.import_price is not None:
                # Lades der fra nettet, kommer ekstra forbrug også derfra -
                # solen går jo i batteriet. Er afladningen bare slået fra,
                # kan solen dække huset så langt den rækker.
                source = NET if slot.refills else self._grid_or_sun(grid)
                why = "net, lader op" if slot.refills else source
                detail = (
                    "batteriet lades fra nettet"
                    if slot.refills
                    else "afladning er slået fra"
                )
                if not slot.understood:
                    # En tilstand vi ikke kender, låses - men så skal det
                    # også stå der, i stedet for at se ud som en beslutning
                    # Predbat har truffet.
                    why = f"{source}, ukendt tilstand"
                    detail = f"ukendt Predbat-tilstand «{slot.state}» - låst"
                return Price(slot.import_price, why, source, detail=detail)

        # Her lå en gren mere: "ser måleren import, står inverteren på
        # sit loft, og så kan ekstra forbrug kun komme fra nettet". Den er
        # fjernet, og begrundelsen skal stå her, så ingen indfører den igen
        # på samme præmis.
        #
        # Præmissen var en enhedsfejl. Den blev skrevet som "12 kW inverter
        # mod 16 kW varmepumpe", men de 16 kW er ``hp_charge_kw`` - tankenes
        # ladeeffekt i *varme*. Pumpens elforbrug er varmen delt med COP:
        # anlæggets egen måling er 6,23 kW varme for 1,79 kW el, så selv
        # ved fuld ydelse trækker den under 5 kW. En 12 kW inverter når
        # aldrig sit loft af den, og der er ingen halvtime hvor batteriet
        # aflader alt hvad det kan *og* varmepumpen er grunden til at der
        # købes.
        #
        # Tilbage målte ``grid_power > 200`` bare husets almindelige vippen
        # omkring nul, og den vippen slog en stabil, planbaseret pris ihjel
        # med en 60-sekunders stikprøve. Målingerne afgør herefter ingen
        # pris; det gør planen.

        # 3b. Er batteriet i bund, kommer den næste kWh fra nettet - og det
        #     er ligegyldigt hvad der er planlagt senere.
        #
        #     Den her stod inde i batterigrenen, *efter* "lades snart", og
        #     så vandt den planlagte ladning over den tomme tank: fra 11:18
        #     til 12:48 blev strømmen prissat til 1,00 fordi batteriet ville
        #     blive fyldt kl. 13:18 - mens batteriet lå på 16 % og huset
        #     købte hver eneste kilowatt-time fra nettet til 1,09. Løftet om
        #     billig ladning om to timer gør ikke energien billig nu; den er
        #     der ikke.
        #
        #     Den skal også ligge før batterigrenen nedenfor: det er ikke
        #     energiens værdi der er spørgsmålet, når der ikke er nogen
        #     energi at tage af.
        if self._at_bottom(slot) and slot.import_price is not None:
            source = self._grid_or_sun(grid)
            return Price(
                slot.import_price,
                source,
                source,
                detail=f"batteriet er tomt ({slot.soc_percent:.0f} %)",
            )

        # 4. Tilbage er der kun én mulighed: inverteren må aflade, og der er
        #    noget over reserven. Så kommer den næste kilowatt-time fra
        #    batteriet - også hvis batteriet lige nu står stille, fordi
        #    solen dækker huset præcis. Det er anlæggets egen regel: som
        #    udgangspunkt leverer inverteren, og nettet kommer først ind når
        #    der ikke er mere at tage af, eller når Predbat har låst.
        #
        #    Her stod før en gren mere - "balanceret" - som slog til når
        #    måleren hverken så import, eksport eller en afladning over
        #    500 W. Den svarede med den laveste af importprisen og batteriets
        #    gennemsnit, og det tal svarer ikke til nogen kilde: kl. 08:18 den
        #    4. september leverede batteriet 389 W, og halvtimen blev prissat
        #    til 0,97 kr mens batteriet lå på reserven og huset købte til
        #    1,85. Spørgsmålet er ikke hvor mange watt der tilfældigvis
        #    løber i det sekund, men om inverteren må aflade og om der er
        #    noget tilbage.
        price = self._battery_price(slot)
        if price is None:
            return None
        # De to her hører til regnestykket, ikke til skærmen: de ændrer
        # hverken prisen eller hvor strømmen kommer fra.
        if slot.locked and floor is not None:
            price = replace(
                price,
                detail=f"{price.detail} (hold charge ned til {floor:.0f} %)",
            )
        if grid is not None and grid.solar_covering:
            price = replace(price, detail=f"{price.detail} (solen dækker huset)")
        return price

    def _next_sale(
        self,
        after: int,
        next_charge: Slot | None,
        runs_dry: Slot | None = None,
    ) -> Slot | None:
        """Den dyreste halvtime i den næste salgsblok, før batteriet fyldes
        eller tømmes.

        Predbat eksporterer kun ned til det forventede aften- og natforbrug,
        så forbruget indtil et salg er mindre indtjening. Er der en dyr
        eksport, er det den der skal fokuseres på. Men det er den *næste*
        blok - de sammenhængende salgshalvtimer der kommer først - for et
        billigt salg kl. 07 bliver mindre af forbruget kl. 06, før aftenens
        dyre salg gør.

        Her stod undervejs både det bedst betalte salg i hele strækket og det
        dårligst betalte. Det bedste prissatte strømmen kl. 06 den 14.
        september til 4,73 - salget kl. 19 - mens der lå et salg kl. 07 til
        2,26 imellem. Det dårligste prissatte eftermiddagen til 2,65 op til
        en salgsblok hvor halvtimen kl. 19 betalte 5,26.

        Frosne eksporter tæller ikke. «frzexp» sælger ikke batteriet, så det
        salg bliver ikke mindre af at batteriet har en kilowatt-time færre.

        Grænsen er opladningen, ikke uret: fyldes batteriet inden, er det ikke
        *den her* kilowatt-time der bliver solgt bagefter. Bunden er den anden
        grænse. Natten til den 9. september lå batteriet på 32 % kl. 03:20, og
        planen kørte det ned til reserven på 9 % kl. 07:20 — men et salg kl.
        21:20 til 1,31, atten timer og en bund senere, prissatte hele døgnet
        til 1,18. Det salg er solens energi, ikke nattens.
        """
        best: Slot | None = None
        best_price: float | None = None
        for candidate in self.slots[after:]:
            if next_charge is not None and candidate.index >= next_charge.index:
                break
            if runs_dry is not None and candidate.index > runs_dry.index:
                break
            price = candidate.export_price
            # En eksporthalvtime der allerede står på sin grænse, sælger
            # intet og er ikke et salg. Den 10. november kl. 09:20 var den
            # næste «blok» én halvtime kl. 09:30 som - læst af den timevise
            # trappe - stod på 100, og så blev salget kl. 16 til 3,94 aldrig
            # set: strømmen faldt igennem til genkøbet på 2,26.
            selling = self.sells(candidate)
            if not selling:
                # Blokken er slut ved første halvtime der ikke sælger.
                if best is not None:
                    break
                continue
            assert price is not None
            if best_price is None or price > best_price:
                best, best_price = candidate, price
        return best

    def _battery_price(self, slot: Slot) -> Price | None:
        """Hvad det koster at bruge en kilowatt-time af batteriet.

        Predbat eksporterer kun ned til det forventede aften- og natforbrug,
        så forbruget indtil et planlagt salg er mindre indtjening. Ligger der
        et salg forude, er prisen det salg - den næste salgsblok, på dens
        dyreste halvtime. Ellers er det batteriets værdi - se
        ``_battery_value``.

        Her stod en dag det billigste af salget og genkøbet, og den 14.
        september kl. 12 blev strømmen prissat til 1,84 - genkøbet i morgen
        tidlig - op til en salgsblok kl. 18:30 med halvtimer til 5,26. Huset
        kørte varmepumpe på strøm der ellers var solgt. Genkøbet kan først
        komme på tale når salget er overstået.
        """
        after = slot.index + 1
        next_charge = self._next_where(lambda s: s.refills, after)
        runs_dry = self._runs_dry(slot)

        sold = self._sold_price(slot, next_charge, runs_dry)
        if sold is not None:
            return sold
        return self._battery_value(slot)

    def _sold_price(
        self, slot: Slot, next_charge: Slot | None, runs_dry: Slot | None
    ) -> Price | None:
        """Prisen når der ligger et salg forude: det salg der bliver mindre.

        Det er en *værdisættelse*, ikke en beslutning. Om energien faktisk
        bliver gemt, afgøres af hvad den så bruges til: kan varmepumpen lave
        varme til under pillefyrets pris af den, er det bedre at bruge den end
        at sælge den, og så bliver den brugt.
        """
        # Uden ladetilstand kan ``_runs_dry`` ikke datere bunden, og så
        # stoppede intet ved den: et salg efter at planen havde været nede på
        # reserven og solen havde fyldt batteriet igen, prissatte strømmen.
        # Grænsen er så den første halvtime hvor planen ligger i bund.
        bottom = runs_dry
        if slot.soc_percent is None:
            bottom = self._next_where(self._depleted, slot.index + 1)
        export = self._next_sale(slot.index + 1, next_charge, bottom)
        if export is None or export.export_price is None:
            return None
        # Ladetilstanden når salget begynder, ikke nu. Det er dér det afgøres
        # om der er noget over grænsen at sælge. Her stod halvtimen nu, og et
        # batteri på 25 % som solen fylder til 80 % før et salg ned til 30 %,
        # blev regnet for ikke at sælge noget - prisen faldt fra salget til
        # genkøbet, selv om den kilowatt-time vi bruger nu, er én mindre solgt.
        soc = next(
            (s.soc_percent for s in (export, slot) if s.soc_percent is not None),
            ASSUMED_SOC,
        )
        # Under bunden bliver energien aldrig solgt, og så er eksporten ikke
        # et alternativ til at bruge den. Bunden er Predbats reserve når den
        # kan læses af planen - Predbat eksporterer ikke derunder - ellers
        # anlæggets eget nulpunkt.
        #
        # Her stod ``MIN_SOC_FOR_EXPORT = 40`` som skøn, og de 40 % slog
        # netop værdisættelsen fra når batteriet var lavt: så blev energien
        # *billigere* af at være knap.
        #
        # Kender vi Predbats eksportgrænse, er det den: ``best_export_limit``
        # er hvor langt der sælges ned til i salgets halvtime. Reserven fra
        # kurven er kun tilbagefaldet.
        #
        # Rækkens eget mål går forud for trappen - se ``Slot.target``.
        floor_for_sale = self._sale_floor(export)
        if soc <= floor_for_sale:
            return None
        minutes = export.minutes_ahead - slot.minutes_ahead
        # Eksportgulvet gælder også her. Et salg Predbat har lagt til 0,60,
        # gør ikke energien billigere end det gulv resten af prisen står på.
        return Price(
            max(export.export_price * EXPORT_DISCOUNT, self.export_floor),
            "eksport",
            BATTERY,
            detail=f"sælges ellers om {minutes} min (SOC "
            + (f"{slot.soc_percent:.0f} % nu, " if slot.soc_percent is not None else "")
            + f"{soc:.0f} % ved salget)",
        )

    def _bought_back(self, slot: Slot) -> tuple[float, str] | None:
        """Hvor batteriet fyldes igen, når planen løber tør først.

        Den første række efter ``slot`` hvor Predbat lader fra nettet
        (``chrg``), eller hvor batteriet er tomt. Senere end dér kan den
        kilowatt-time vi bruger nu, ikke vente: den mangler i batteriet,
        og Predbat lader den ind i den række - eller huset køber den direkte,
        når batteriet er tomt. En billigere halvtime før rækken kan også
        bære ladningen og tæller med.

        Tallet er en importpris *før* tab, så kalderen kan dividere med
        rundturen som for al anden ladning. En tom række uden ladning købes
        direkte og ganges derfor med rundturen her: ingen kilowatt-time
        lades ind og ud igen.

        Den 7. december kl. 16 stod Predbats værdi på 0,77 - billigste import
        0,70 kl. 04:30 plus tabet. Planen tømte batteriet til 6 % kl. 21:30
        og ladede derfra til 2,47 og 2,34 for at holde gulvet. Varmepumpen
        kørte på 0,77-strøm, der blev købt tilbage til 2,47.

        Udløseren er Predbats eget valg - en ladning, eller 5 % hvor
        inverteren ikke kan levere mere - og ikke et hold-gulv med
        tolerance. Det var hold-gulvet der vippede den 29. november (se
        ``_battery_value``), og det er bevidst holdt ude her.
        """
        start = slot.index + 1
        for index in range(start, len(self.slots)):
            hit = self.slots[index]
            if hit.refills or self._at_bottom(hit):
                break
        else:
            return None
        minutes = hit.minutes_ahead - slot.minutes_ahead
        candidates = [s.import_price for s in self.slots[start:index] if s.import_price is not None]
        if hit.import_price is not None:
            candidates.append(
                hit.import_price if hit.refills else hit.import_price * self.round_trip
            )
        if not candidates:
            return None
        at = f" til {hit.import_price:.2f}" if hit.import_price is not None else ""
        if hit.refills:
            why = f"batteriet lades fra nettet om {minutes} min{at}"
        else:
            why = f"batteriet er tomt om {minutes} min og købes{at}"
        return min(candidates), why

    def _battery_value(self, slot: Slot) -> Price:
        """Batteriets værdi når der ikke ligger et salg forude.

        Det er Predbats egen værdi - ``value_per_kwh_now`` på
        ``predbat.soc_kw_best``: den billigste import fremover plus tabet ind
        og ud. Den hænger på de kendte elpriser, ikke på hvor planens kurve
        tilfældigvis lander.

        Her stod tre grene der læste kurven: «lades om X min» (næste ladning
        divideret med rundturen), «købes tilbage om X min» (importprisen der
        hvor kurven når hold-gulvet, uden tab) og genanskaffelsen. Hver for
        sig rigtige, men hvilken der gjaldt, afhang af om kurven ramte gulvet
        inden for 2,5 point. Den 29. november kl. 17-18:30 lå Predbats kurve
        kl. 05:30 skiftevis på 48 og 50 % mod et gulv på 47, og prisen
        sprang med hver ny plan mellem 2,06 og 2,42 - lige hen over
        varmepumpens grænse på 2,15. Huset skiftede kilde tre gange på en
        time og en halv, og pillefyret brændte aftenen igennem. Predbats egen
        værdi lå i samme tidsrum stille på 2,14 og 2,10.

        Predbats tal gælder nu. Længere fremme lægges forskellen i billigste
        import til, ganget op med tabet: når de billige timer er passeret,
        koster det mere at lægge strømmen tilbage. En forskel og ikke et
        forhold - et forhold sprænges når den billigste time koster 0 eller
        mindre, og negative timepriser forekommer. Uden Predbats tal er det
        vores egen genanskaffelse - samme tanke med vores rundtur.

        Løber planen tør før den billige ladning, er det dér batteriet fyldes
        igen - se ``_bought_back``. Det lægges til på samme måde som
        fremføringen: forskellen til den billigste import, ganget op med
        tabet. Rammer påfyldningen selv den billigste import, er tillægget
        nul, og så står Predbats tal uændret.

        Aldrig dyrere end at købe den samme kilowatt-time fra nettet i den
        samme halvtime.
        """
        here = self._cheapest_ahead[slot.index] if 0 <= slot.index < len(self) else None
        back = self._bought_back(slot)
        if self.battery_value is not None:
            first = self.cheapest_import
            value = self.battery_value
            detail = f"Predbats batteriværdi {self.battery_value:.2f}"
            if here is not None and first is not None and here != first:
                value = self.battery_value + (here - first) / self.round_trip
                detail += f", ført frem med billigste import ({first:.2f} → {here:.2f})"
            if back is not None and first is not None:
                refill, why = back
                bought = self.battery_value + (refill - first) / self.round_trip
                if bought > value:
                    value = bought
                    detail = f"Predbats batteriværdi {self.battery_value:.2f}, men {why}"
            # Intet eksportgulv her: Predbat har sit eget, og tallet er
            # Predbats.
        else:
            value = self.replacement_cost(slot.index)
            detail = f"genanskaffelse: billigste import forude / {self.round_trip:.3f}"
            if back is not None:
                refill, why = back
                if refill / self.round_trip > value:
                    value = refill / self.round_trip
                    detail = f"genanskaffelse: {why}"
        if slot.import_price is not None and slot.import_price < value:
            what = "Predbats batteriværdi" if self.battery_value is not None else "genanskaffelsen"
            return Price(
                slot.import_price,
                BATTERY,
                BATTERY,
                detail=f"{what} er dyrere end at købe den nu - "
                f"loftet svarer ({slot.import_price:.2f})",
            )
        return Price(value, BATTERY, BATTERY, detail=detail)

    # -------------------------------------------------------------- planlæg

    def grid_run(
        self, offset_minutes: int, limit_minutes: float, grid: Grid | None = None
    ) -> float:
        """Hvor mange minutter fra ``offset_minutes`` strømmen kommer fra
        nettet uden afbrydelse, højst til ``limit_minutes``.

        Tæller hele halvtimer og stopper ved den første der tager af
        batteriet, eller hvor planen slutter - en halvtime vi ikke kender, er
        ikke en nethalvtime. Planlæggeren og blokken tæller begge her, så de
        ikke kan nå to forskellige svar.
        """
        reach = 0.0
        at = offset_minutes
        while at < limit_minutes:
            price = self.marginal(at, grid=grid if at == 0 else None)
            if price is None or price.source == BATTERY:
                break
            reach += SLOT_MINUTES
            at += SLOT_MINUTES
        return min(reach, max(0.0, limit_minutes - offset_minutes))

    def cheapest_window(
        self,
        duration_minutes: int,
        before_minutes: int | None = None,
        grid: Grid | None = None,
        grid_only: bool = False,
        not_before_minutes: int = 0,
    ) -> tuple[int, float] | None:
        """Find det billigste sammenhængende vindue.

        ``not_before_minutes`` udelukker vinduer der starter tidligere - til
        at springe en nu-halvtime over, der næsten er gået.

        Returnerer (minutter frem til start, gennemsnitspris). Det er dette
        opslag en blokplan er bygget på: «hvornår ligger de billigste 45
        minutter mellem nu og klokken 18?»

        Er flere vinduer lige billige, vinder det **seneste** - se løkken.

        ``grid_only`` udelukker ethvert vindue hvor bare én halvtime tager
        strømmen fra batteriet. Den 23. september blev en blok lagt kl. 08:11
        i en halvtime prissat som «batteri» til 1,55 - genkøbsprisen for en
        kilowatt-time Predbat fylder på igen senere. Men batteriet var næsten
        tomt, og en blok trækker omkring 5 kW el i to timer: strømmen kom fra
        nettet til ~2,55, og varmen kostede mere end pillefyrets.

        Og selv når batteriet *har* energien, er den Predbats at disponere. En
        kilowatt-time taget derfra skal lades ind igen og trækkes ud med tab
        begge veje; en kilowatt-time fra nettet i Predbats egne
        ladehalvtimer betales én gang. Brugerens regel: skal der lades op,
        skal det ske fra nettet når Predbat selv lader.

        Sol er tilladt, men findes kun i række 0 - længere fremme er en
        solhalvtime en eksport eller et «demand», og det er batteriets.

        ``grid`` gælder række 0, præcis som i ``marginal``. Den stod her ikke,
        og det satte planlæggeren og blokken op mod hinanden på den samme
        halvtime. Natten til den 21. september kl. 03:00 lå batteriet på 75 %
        med hold charge ned til 48 %, så det *måtte* stadig aflade: med
        målingen koster den næste kilowatt-time 0,94 - eksporten kl. 08 den
        ellers ville være blevet solgt til - og uden den 0,39, fordi en låst
        halvtime købes fra nettet. Planlæggeren sagde «venter, nu er dyrt»,
        mens det her opslag svarede «nu er det billigste vindue», og blokken
        blev lagt oven på netop den halvtime. To priser for det samme
        kvarter, to modsatte svar, i den samme cyklus.
        """
        needed = max(1, math.ceil(duration_minutes / SLOT_MINUTES))
        limit = len(self.slots)
        if before_minutes is not None:
            limit = min(limit, max(0, before_minutes) // SLOT_MINUTES)
        if needed > limit:
            return None

        # Bagfra, og det er hele forskellen. Uafgjort skal gå til det
        # **seneste** vindue, ikke det første.
        #
        # Natten til den 20. september var strømmen billig hele vejen, og
        # blokken landede kl. 22 - ni timer før det dyre kl. 07. Ikke fordi
        # kl. 22 var bedre, men fordi den var først: løkken gik forfra og
        # krævede *strengt* billigere for at flytte sig.
        #
        # To ting koster ved at lade for tidligt. Varmen står og taber sig
        # natten igennem. Og imens kører huset af lageret i stedet for af en
        # varmepumpe ved rumvarmens setpunkt, hvor COP'en er markant bedre
        # end ved de 56 grader en blok kører ved. Begge dele vokser med hver
        # time blokken ligger for tidligt.
        #
        # Der er ingen modsatrettet grund: er prisen den samme, er sent
        # altid mindst lige så godt. En tidligere halvtime skal derfor være
        # strengt billigere for at vinde, og det er den med scanningen vendt
        # om - uden en tærskel nogen skal vedligeholde.
        best: tuple[int, float] | None = None
        first = max(0, math.ceil(not_before_minutes / SLOT_MINUTES))
        for start in range(limit - needed, first - 1, -1):
            prices = [
                self.marginal(s * SLOT_MINUTES, grid=grid if s == 0 else None)
                for s in range(start, start + needed)
            ]
            if any(p is None for p in prices):
                continue
            if grid_only and any(p.source == BATTERY for p in prices):  # type: ignore[union-attr]
                continue
            average = sum(p.kr_per_kwh for p in prices) / needed  # type: ignore[union-attr]
            if best is None or average < best[1]:
                best = (start * SLOT_MINUTES, average)
        return best
