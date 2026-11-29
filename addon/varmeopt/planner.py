"""Beslutningen: hvilken kilde nu, og skal der lades ud over behovet.

Det er fristende at lade en planlægger lægge et helt døgns skema. Den fristelse
er værd at modstå. Et skema er svært at gennemskue når det er forkert, det
forældes i samme øjeblik en pris eller en vejrudsigt flytter sig, og en styring
skal alligevel kun bruge det første skridt. Så den svarer i stedet på tre
spørgsmål hver cyklus:

1. Hvilken kilde er billigst til behovet lige nu?
2. Er der en senere time hvor varmen bliver dyrere — nok til at det betaler sig
   at lave den nu og gemme den?
3. Hvor meget må der så lades, når solen har fået sit, og lageret har plads?

Spørgsmål 1 kan besvares uden nogen plan overhovedet, og det er med vilje: er
Predbat nede eller planen forældet, falder styringen tilbage på det, i stedet
for at stå uden svar.

**Om fremtidige COP.** Vi kender ikke vejrudsigten, så COP fremad regnes på den
nuværende udetemperatur. Over nogle timer flytter den sig nogle få grader og
COP nogle procent, mens prisen kan fordoble sig — så prisen dominerer, og
tilnærmelsen holder. ``outdoor_later`` findes for den dag en vejrudsigt kobles
på; indtil da er den lig med nu.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from dataclasses import dataclass
from typing import Any

from .prices import BATTERY, SUN

# Hvor langt frem det giver mening at gemme varme.
#
# Her stod 12 timer, med ståtabet som begrundelse. Det holdt ikke: Predbats
# plan rækker 35 timer, og kl. 01:53 den 10. september kunne planlæggeren
# ikke se eksporten kl. 19:23 til 3,38 kr/kWh. Værre var det at
# ``_dear_window`` scannede til den samme kant, så det dyre stræk blev
# *afkortet* og voksede efterhånden som horisonten skred frem — det er
# derfor «der bruges X kWh mens det er dyrt» svingede mellem 2,0 og 8,9 kWh
# fra minut til minut.
#
# Et døgn dækker altid næste aften, uanset hvornår på dagen der spørges.
# Ståtabet over den lagring er stadig ikke trukket fra marginen — det er
# målt (``standby.loss_kw_at``), men bevidst ikke koblet på endnu — så
# gevinsten på et langt træk er en anelse for optimistisk. Det er kendt.
DEFAULT_HORIZON_MINUTES = 24 * 60

SLOT_MINUTES = 30

# Så lang en billig pause må der være midt i et dyrt vindue, før det
# tæller som to vinduer. Huset trækker videre af lageret i pausen, så en
# enkelt halvtime deler ikke en aften i to.
MAX_GAP_IN_WINDOW = 60

# Hvornår to marginalpriser er den samme pris. Ikke en tolerance for hvad
# der er «tæt nok» - det er hysteresens arbejde - men en gardering mod at
# det samme regnestykke lander en flydertusindedel fra sig selv. Batteriets
# genkøb giver bogstavelig talt det samme tal i hver halvtime, og det er
# den lighed ``_stretch_top`` bryder ties på.
PRICE_EPSILON = 1e-9


@dataclass(frozen=True)
class Decision:
    """Svaret. ``reason`` er en del af svaret, ikke en note ved siden af."""

    source: str  # "varmepumpe" | "pillefyr"
    heat_price: float | None
    pellet_price: float
    charge: bool = False
    charge_kwh: float | None = None
    # Hvad der skal lades i alt, også når svaret er "vent". ``charge_kwh``
    # er hvad der lades *nu*; det her er hensigten, og det er den planen
    # tegner "lad op" efter.
    planned_kwh: float | None = None
    # Hvor mange minutter der er til det *bliver* dyrt - ikke til det er
    # dyrest. Det er den frist en opladning skal være færdig inden.
    window_starts_in: int | None = None
    # Hvem satte den frist: prisen eller uret. De to betyder ikke det samme
    # på en skærm. "Strømmen bliver dyr kl. 17" er en påstand om
    # priserne, og den er forkert når det er badevandet der har sat
    # tidspunktet.
    deadline_on_the_clock: bool = False
    # Det dyre stræk der lades op imod: hvornår det begynder, og hvor
    # længe det varer. Det er ikke det samme som ``window_minutes``, som er
    # den *dyreste* halvtime i strækket - og forskellen er hele grunden til
    # at flaget flimrede. En blok hører til et stræk, ikke til en halvtime, og
    # ``charge.py`` bruger de to tal til at kende strækket igen næste minut.
    dear_starts_in: int | None = None
    dear_span_minutes: int | None = None
    # Hvornår strækket regnes for dækket, set fra spærren i ``charge.py``.
    # For et ægte stræk er det dets ende. For et stræk fra tilbagefaldet er
    # det enden på toppen: «dyrere end nu» kan række til horisontens kant, og
    # den 15. september brændte en halv time på uret derfor hele døgnet.
    dear_ends_in: int | None = None
    saving_kr: float | None = None
    # Og hvad løftet er regnet af: varmeprisen opladningen ventes at koste, og
    # den varmepris den ventes at fortrænge. Regnskabet måler begge bagefter,
    # og først med de forudsagte ved siden af kan man se *hvilken* side af
    # regnestykket der ramte ved siden af.
    expected_paid: float | None = None
    expected_alt: float | None = None
    # Den dyreste halvtime. Findes der et stræk, er det strækkets egen top -
    # ikke horisontens. De to er ikke det samme når batteriets marginalpris
    # lægger timerne fladt oven på hinanden, og så er horisontens top valgt af
    # vejrudsigtens COP. ``saving_kr`` hører til den her halvtime.
    window_minutes: int | None = None
    reason: str = ""
    # Svaret i ét kort udsagn, sat af den gren der ved hvad der skete.
    # ``reason`` er hele historien; det her er den linje der kan stå på en
    # skærm uden at nogen skal læse sig frem til pointen.
    charge_state: str = ""
    # Hvilken regel der afgjorde svaret, som en kode - til regelkortet på
    # plan-siden. ``charge_state`` og ``reason`` er sætninger, og en side der
    # genkendte dem på ordlyden, ville knække ved første omformulering.
    rule: str | None = None
    # Hvad opladningen er *til*: hvor meget lageret mangler til hver af de to,
    # talt ved hver sin temperatur. Varmt vand og spa kan kun tage af den del
    # af lageret der er varm nok til dem; rumvarmen kan tage af det hele.
    # ``None`` betyder "ikke regnet ud", nul betyder "der er nok".
    dhw_short_kwh: float | None = None
    space_short_kwh: float | None = None
    # Og hvad regnestykket bestod af: hvad de to ventes at bruge i det dyre
    # vindue, og hvad lageret har til hver af dem.
    dhw_need_kwh: float | None = None
    dhw_have_kwh: float | None = None
    space_need_kwh: float | None = None
    space_have_kwh: float | None = None
    # Den lave opladning: lageret ladet ved varmekurvens fremløb i stedet for
    # 56 grader - se ``choose_charge``. ``charge_temp`` er den temperatur
    # opladningen er regnet ved, uanset slags.
    low: bool = False
    charge_temp: float | None = None

    @property
    def charging_note(self) -> str:
        if self.charge and self.charge_kwh is not None:
            return f"lad {self.charge_kwh:.1f} kWh"
        return "lad ikke op"


@dataclass(frozen=True)
class Shortfall:
    """Hvad lageret mangler, delt på de to der skal bruge det.

    De to tal kan ikke lægges sammen før de er talt ved hver sin temperatur —
    se ``Planner._shortfall``. ``told`` er sætningen til begrundelsen, og
    ``driver`` det led der hænges på «lad 8,2 kWh …».
    """

    # Hvad de to ventes at bruge i det dyre vindue.
    dhw_need: float = 0.0
    space_need: float = 0.0
    # Hvad lageret har til hver af dem, talt ved hver sin temperatur.
    dhw_have: float = 0.0
    space_have: float = 0.0
    # Og hvad der så mangler. Ikke bare differensen: varmtvandets mangel
    # måles over brugstemperaturen, men det der skal lades, er energi *ind
    # i* lageret - se ``Planner._shortfall``.
    dhw_kwh: float = 0.0
    space_kwh: float = 0.0
    told: str = ""
    driver: str = ""

    @property
    def total(self) -> float:
        return self.dhw_kwh + self.space_kwh


@dataclass(frozen=True)
class Projection:
    """Én halvtime, set forfra. Til at vise, ikke til at handle på.

    Forskellen er vigtig. Styringen spørger planlæggeren igen hvert minut og
    handler kun på svaret for *nu* — et fastlåst skema ville forældes i samme
    øjeblik en pris flyttede sig. Men uden en fremskrivning kan man ikke se
    *hvorfor* den svarer som den gør, og så er den umulig at stole på.
    """

    minutes: int
    # Marginalprisen: den af råpriserne der faktisk gælder i timen.
    # Råpriserne følger med, så man kan se hvor den kommer fra i stedet
    # for at skulle regne det ud af begrundelsen.
    electricity: float
    reason: str
    # Hvor strømmen kommer fra i den halvtime: "net", "batteri" eller
    # "eksport". Den står her som sit eget felt, så skærmen ikke skal
    # udlede en kilde ved at klippe begrundelsen ved et kolon.
    power: str = "net"
    import_price: float | None = None
    export_price: float | None = None
    heat_price: float | None = None
    # Temperaturen COP'en i rækken er regnet på. Uden den ligner en billig
    # halvtime på pillefyr en fejl, når det er frosten der gør varmen dyr.
    outdoor_temp: float | None = None
    # Predbats egen række: hvad planen siger, og ved hvilken ladetilstand.
    # Uden de to kan man ikke se *hvorfor* kilden er som den er - at der fx
    # står hold charge ved 37 % - uden at gå over i Predbats egen tabel.
    state: str = ""
    soc_percent: float | None = None
    source: str = "varmepumpe"
    # Regner planlæggeren med at lade op i den her halvtime? Det er en
    # hensigt og ikke et løfte: den regnes forfra hvert minut, og bliver
    # lageret fuldt hurtigere end ventet, forsvinder mærkerne af sig selv.
    charging: bool = False
    # Hvorfor *den kilde* - ikke hvor prisen kommer fra. Det er den
    # forklaring der hører hjemme på en række hvor noget ændrer sig.
    note: str = ""
    target: bool = False

    @property
    def now(self) -> bool:
        return self.minutes == 0


# De svar der lægger en blok: lad nu, eller vent på en billigere halvtime.
# ``charge.py`` lægger blokken efter ``planned_kwh`` og ``window_starts_in``,
# og begge dele står kun på de tre.
PLACING_RULES = frozenset({"charge_now", "wait_cheaper", "wait_grid"})


def choose_charge(
    high: Decision,
    low: Decision | None,
    high_open: bool = True,
    low_open: bool = True,
) -> Decision:
    """Den høje opladning eller den lave - én blok, ikke to.

    Den høje lader til ``hp_charge_temp``, 56 grader, og er den eneste der
    kan lave varmt vand og spa. Den lave lader ved varmekurvens fremløb - det
    UVR'en alligevel ville have kørt senere - og kan kun dække rumvarmen. Til
    gengæld har den ingen COP-straf: ved 2 grader ude er COP'en 4,1 ved
    kurvens 46,5 mod 3,45 ved 57,5.

    Den 24. november var natten 2,17 kr fra nettet og morgenen 2,3-3,1 af
    batteriet. Lageret løb tørt kl. 6, og pumpen kørte to timer i det dyre.
    Den høje opladning kunne ikke betale sig - natten ved 56 grader kostede
    0,63 kr/kWh varme mod morgenens 0,64 - men den lave havde kostet 0,53.

    Reglen:

    * Mangler der varmt vand eller spa, og kan den høje lægge en blok, er det
      den høje. Kun den kan lave det.
    * Ellers den lave, hvis den kan lægge en blok. Samme behov, billigere varme.
    * Ellers den høje som den er - også når den ikke lægger noget, for så er
      det dens svar der skal stå på siden.

    ``high_open``/``low_open`` er kvoterne fra ``ChargePlan.may_place``. En
    slags hvis kvote er brugt, lægger ikke noget - og så må den ikke tage
    pladsen fra den anden. Uden det valgtes den høje hver gang der manglede
    varmt vand, også når den var brugt, og den lave kom aldrig til.
    """
    if low is None or not low_open or low.rule not in PLACING_RULES:
        return high
    if high_open and high.rule in PLACING_RULES and (high.dhw_short_kwh or 0.0) > 0:
        return high
    return low


def _finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def minutes_until_hour(hour: float | None, now: float) -> int | None:
    """Minutter til næste gang klokken slår ``hour`` — i lokal tid.

    Lokal tid, ikke UTC: fristen er et klokkeslæt på en væg, og den skal
    flytte sig med sommertiden ligesom badevandet gør.

    Et klokkeslæt uden for døgnet slår fristen fra - det er sådan
    indstillingen siges fra. Er tidspunktet passeret i dag, gælder fristen i
    morgen, og så ligger den længere ude end planlægningshorisonten: den
    binder kun den del af døgnet hvor den er foran os.
    """
    if hour is None or not _finite(hour) or not 0 <= hour < 24:
        return None
    local = time.localtime(now)
    minutes_now = local.tm_hour * 60 + local.tm_min
    ahead = (int(round(hour * 60)) - minutes_now) % (24 * 60)
    # Står vi præcis på fristen, er den her døgns frist forbi.
    return ahead or 24 * 60


SOURCES = ("varmepumpe", "pillefyr")


def pellet_shown(pellet_price: float) -> str:
    """Pillefyrets varmepris som den står på skærmen: rundet *ned*.

    Varmepumpen vinder først når den er lig med eller under pillefyret.
    Med to decimaler blev pillefyrets 0,7559 til «0,76», og den 29. november
    stod der «tæt løb — bliver på pillefyr (VP 0.76, pille 0.76)» mens
    varmepumpen faktisk lå et par tiendedele øre over. Rundet ned står der
    «pille 0.75», og så er det til at se at varmepumpen skal ned. Kun
    teksten - beslutningen regner med det fulde tal.
    """
    return f"{math.floor(pellet_price * 100 + 1e-9) / 100:.2f}"


def source_now(
    heat_price: float | None,
    pellet_price: float,
    hysteresis: float,
    current: str | None = None,
) -> tuple[str, str]:
    """Spørgsmål 1: hvilken kilde er billigst til behovet nu?

    Hysteresen er der for at valget ikke vipper frem og tilbage på nogle
    ører, og derfor skal den kende den kilde der står nu: inden for båndet
    bliver ``current`` stående. Kun uden en kendt kilde - ved opstart -
    vinder varmepumpen et tæt løb, som Node-RED også gør.

    Her var båndet uden hukommelse, og så var det ikke en hysterese men et
    forspring til varmepumpen på hele båndets bredde. Den 29. oktober skiftede
    projektionen fra pillefyr til varmepumpe kl. 18:00 midt i salget, da
    eksportprisen faldt til 3,44: VP 0,74 mod pille 0,71 - tre øre dyrere,
    og alligevel valgt.

    Båndet ligger skævt: det går fra pillefyrets pris og ``hysteresis`` op.
    Ved lige pris er varmepumpen at foretrække - strømmen kommer af sig selv
    fra nettet, mens piller skal hentes hos forhandleren. Lå båndet
    symmetrisk om pillefyret, fik pillefyret et forspring i stedet: den 3.
    november blev projektionen på pillefyret natten igennem med VP 0,68 mod
    pille 0,71, fordi varmepumpen skulle under 0,656 for at komme tilbage.
    Bredden er den samme, så valget vipper stadig ikke på nogle ører.
    """
    if heat_price is None:
        return "varmepumpe", "ingen COP — antager varmepumpe"
    shown = pellet_shown(pellet_price)
    # Slitagen står med i tallet, men ikke i teksten. At varmepumpevarme
    # koster det den koster, er en egenskab ved prisen - ikke en oplysning der
    # hører hjemme i hver eneste linje.
    if heat_price > pellet_price + hysteresis:
        return "pillefyr", f"VP {heat_price:.2f} > pille {shown}"
    if heat_price <= pellet_price:
        return "varmepumpe", f"VP {heat_price:.2f} ≤ pille {shown}"
    if current in SOURCES:
        return current, (
            f"tæt løb — bliver på {current} "
            f"(VP {heat_price:.2f}, pille {shown})"
        )
    return "varmepumpe", "tæt løb — varmepumpen foretrækkes"


class Planner:
    """Binder pris, COP, lager og sol sammen til ét svar."""

    def __init__(
        self,
        pellet_price: float,
        hysteresis: float = 0.05,
        wear_kr_per_kwh: float = 0.15,
        min_charge_kwh: float = 4.0,
        charge_kw: float = 16.0,
        horizon_minutes: int = DEFAULT_HORIZON_MINUTES,
        dhw_temp: float = 55.0,
        clock: Any = None,
        min_saving_kr: float = 0.0,
        min_runtime_minutes: float = 0.0,
    ) -> None:
        self.pellet_price = pellet_price
        self.hysteresis = hysteresis
        # At køre varmepumpen koster noget ud over strømmen. Tallet kommer
        # fra den ukoblede v4-node i Node-RED, hvor det var en konstant - her
        # er det en indstilling, så det kan efterprøves mod virkeligheden.
        self.wear = wear_kr_per_kwh
        self.min_charge_kwh = min_charge_kwh
        # Det mindste en blok skal spare i kroner, for at kompressoren
        # startes for den. Marginen pr. kWh siger om forskellen kan skelnes
        # fra støj; det her siger om den samlede gevinst er en start værd.
        self.min_saving_kr = min_saving_kr
        # Mindstekørselstiden. Blokken holder en reserve før fristen, der er
        # mindst så lang, og planlæggeren skal lede med den samme - se
        # ``charge.block_window``.
        self.min_runtime_minutes = min_runtime_minutes
        self.charge_kw = charge_kw
        self.horizon_minutes = horizon_minutes
        # Kun til begrundelsen: hvilken temperatur lageret blev talt ved.
        self.dhw_temp = dhw_temp
        # Hvordan et tidspunkt forude skrives. Se ``_when``.
        self.clock = clock

    # ------------------------------------------------------------------ pris

    def _when(self, minutes: float) -> str:
        """Et tidspunkt forude, skrevet så det kan læses.

        «kl. 13:26» kan læses; «om 510 min» skal regnes - og så bliver det
        ikke læst. Uret kommer udefra, så planlæggeren bliver ved med at
        være til at prøve af uden at nogen skal stille en systemklokke; uden
        et ur svarer den som før.

        Ét sted at formatere, så loggen, sensorens attributter og nu-siden
        bliver ved med at sige det samme.
        """
        if self.clock is not None:
            text = self.clock(minutes)
            if text:
                return str(text)
        return f"om {minutes:.0f} min"

    def _cop_for(self, minutes: int, cop_now: float | None, cop_later: Any) -> float | None:
        """COP i en given time.

        ``cop_later`` må gerne være et opslag frem for et tal. Med en
        vejrudsigt får hver time sin egen: forudsagt temperatur gennem
        varmekurven giver setpunktet, og setpunktet giver COP'en. Uden
        udsigt falder vi tilbage på den vi har nu.
        """
        if callable(cop_later):
            value = cop_later(minutes)
            return value if value is not None else cop_now
        return cop_later if cop_later is not None else cop_now

    def heat_price(self, electricity_price: float | None, cop: float | None) -> float | None:
        """Hvad en kWh varme fra varmepumpen koster — strøm plus slitage.

        Slitagen hører med her og ikke kun i opladningen. At køre
        varmepumpen koster noget ud over strømmen, og den omkostning følger
        varmen: laver den en kWh, er den kWh dyrere end elprisen alene siger.
        Pillefyret bærer ikke tallet — der er brændslet og virkningsgraden
        hele historien.

        Før stod slitagen kun i opladningen, hvor den blev trukket fra
        marginen. Så blev den samme omkostning talt i det ene regnestykke og
        ignoreret i det andet, og kildevalget kunne vælge varmepumpen på en
        pris der ikke fandtes.

        Til gengæld skal den *ikke* trækkes fra marginen længere: står den i
        begge led, går den ud af sig selv når varmen alligevel skulle laves
        af varmepumpen — og det skal den, for slitagen er den samme uanset
        hvornår på aftenen pumpen kører.
        """
        if not _finite(electricity_price) or not _finite(cop) or cop <= 0:
            return None
        return electricity_price / cop + self.wear

    def cheapest_heat(self, electricity_price: float | None, cop: float | None) -> float:
        """Den billigste varme man kan lave i en given time.

        Pillefyret sætter loftet: uanset hvor dyr strømmen bliver, behøver man
        aldrig betale mere end pillevarmen koster. Det er derfor en plan aldrig
        skal jagte ekstreme priser — der findes en anden udvej.
        """
        vp = self.heat_price(electricity_price, cop)
        return self.pellet_price if vp is None else min(vp, self.pellet_price)

    # -------------------------------------------------------------- beslutning

    def decide(
        self,
        plan: Any,
        cop_now: float | None,
        cop_later: Any = None,
        charge_cop_at: Any = None,
        headroom_kwh: float | None = None,
        peak_headroom_kwh: float | None = None,
        stored_kwh: float | None = None,
        hot_kwh: float | None = None,
        dhw_kwh_over: Any = None,
        dhw_input_for: Any = None,
        solar_expected_kwh: float | None = None,
        grid: Any = None,
        demand_kw: float | None = None,
        demand_kw_at: Any = None,
        deadline_minutes: float | None = None,
        elapsed_minutes: float = 0.0,
        locked_minutes: int | None = None,
        current_source: str | None = None,
        min_saving_kr: float | None = None,
        space_only: bool = False,
    ) -> Decision:
        """Hele svaret: kilde nu, og om der skal lades ud over behovet.

        **Minutterne tæller fra starten af den halvtime vi står i**, ikke fra
        nu. Det er planens egen ramme: række 0 er den halvtime vi står i, og
        «60 minutter frem» er rækken der begynder en hel time efter den - kl.
        17:00, når uret står på 16:17. ``elapsed_minutes`` er hvor langt inde i
        halvtimen vi er, og det er kun hvor der skal bruges en *varighed* at
        den trækkes fra: kl. 16:17 er der 43 minutter til 17:00, ikke 60.

        Her regnede planlæggeren som om række 0 begyndte nu. Så blev mængden
        op til 29 minutters ladning for stor, blokken løb ind i den dyre
        halvtime, og fristen på uret - den eneste af tallene der faktisk talte
        fra nu - kunne ikke lægges op mod rækkerne: kl. 16:14 svarede den
        «ingen plads til 46 min» til en frist der lå præcis på en halvtime.

        ``deadline_minutes`` er fristen på uret: minutter *fra nu* til
        lageret skal være fyldt. Den regnes om til planens ramme her. Den er
        ikke et prisargument og skal ikke udledes af et - se ``_frist``.

        ``demand_kw`` er husets forbrug *nu*, målt. ``demand_kw_at`` er et
        opslag: hvad huset ventes at trække om så mange minutter. Se
        ``_displaced_kwh`` for hvorfor de to ikke er det samme spørgsmål.

        ``charge_cop_at`` er COP'en ved *ladetemperaturen*. En blok kører
        56 grader fremløb - derfor kan varmen bagefter også bruges til bad -
        og det er en anden virkningsgrad end den rumvarmen køres på. Se
        ``_charge_cop``.

        ``locked_minutes`` er hvor langt frem priserne er **endelige**.
        Nord Pools dag-i-morgen offentliggøres omkring kl. 13, og indtil da er
        resten af horisonten en prognose. Forskellen er ikke akademisk: den
        17. september lå toppen kl. 22 på et genkøbsplateau til 1,955, der
        alene kom af en prognosebund kl. 07:30 næste morgen. Med låste priser
        blev toppen kl. 20:00 til 1,423, låsen gik fra kl. 07:30 til kl.
        02:00, og den lovede besparelse faldt 43 %.

        **En ulåst halvtime må sætte fristen, men ikke toppen, besparelsen
        eller låsen.** At der kommer et salg kl. 07 i morgen, er Predbats
        planstruktur og ligger nogenlunde fast; hvad den halvtime *koster*,
        gør ikke. Derfor beskæres kun de tre: ``window_minutes``,
        ``saving_kr`` og ``dear_ends_in``. ``dear_starts_in`` står som den er,
        så fristen og spærren stadig kender salget.

        Konsekvensen skal siges lige ud: ligger alt det dyre bag låsen -
        typisk mellem kl. 09 og kl. 13, hvor dagens eget salg er forbi og
        morgendagens endnu ikke er endeligt - svarer planlæggeren «ingen
        dyrere timer forude» og lader ikke op. Det er det rigtige svar: der
        er mange timer til salget, og prisen er ikke kendt endnu.

        ``None`` betyder at alt regnes for låst, altså opførslen som før.
        **Det er også svaret når sensoren ikke kan læses** - et anlæg uden
        den må ikke holde op med at lade op.

        ``grid`` er den fysiske strømretning. Den gælder kun indeværende
        halvtime, og den *skal* med: uden den falder prissætningen af nu-timen
        tilbage på batteriets genanskaffelsespris, og beslutningen ville så
        bruge en anden pris end den sensoren viser.

        ``current_source`` er den kilde vagten står ved. Den afgør et tæt løb
        - se ``source_now``.

        ``min_saving_kr`` erstatter planlæggerens eget gulv for den ene
        beslutning. Den lave opladning har sit eget: den er ikke en ekstra
        start, men en start UVR'en ellers ville have lavet senere - se
        ``choose_charge``.

        ``space_only`` er den lave opladning: varmtvandet i strækket *tælles*,
        så den del af lageret der går til bad ikke regnes med som rumvarme,
        men opladningen dimensioneres kun til rumvarmens mangel - den kan ikke
        lave varmt vand ved kurvens fremløb.
        """
        floor_kr = self.min_saving_kr if min_saving_kr is None else min_saving_kr
        price_now = plan.marginal(0, grid=grid) if plan is not None else None
        now = price_now.kr_per_kwh if price_now is not None else None

        vp_now = self.heat_price(now, cop_now)
        source, why = source_now(
            vp_now, self.pellet_price, self.hysteresis, current=current_source
        )

        decision = Decision(
            source=source,
            heat_price=vp_now,
            pellet_price=self.pellet_price,
            reason=why,
        )
        if plan is None or vp_now is None:
            return decision

        # Hvad det koster at fylde *lageret* nu. Det er et andet tal end
        # ``vp_now``, som er hvad den varme huset vil have nu, koster.
        vp_charge = self._charge_price(0, now, cop_now, cop_later, charge_cop_at)

        # Spørgsmål 2: findes der en senere time hvor varmen bliver dyrere?
        #
        # Nu-benet er opladningens egen pris, ikke rumvarmens. Marginen er
        # forskellen mellem at *fylde lageret nu* og at lave varmen når den
        # skal bruges - to forskellige temperaturer, to forskellige COP'er.
        # Så langt priserne er endelige. Alt hvad der navngives, prissættes
        # eller låses, holder sig inden for den - se docstringen.
        locked = self.horizon_minutes
        if locked_minutes is not None and _finite(locked_minutes):
            locked = max(0, min(self.horizon_minutes, int(locked_minutes)))

        best_gap = 0.0
        best_when = None
        for minutes in range(SLOT_MINUTES, locked + 1, SLOT_MINUTES):
            price = plan.marginal(minutes)
            if price is None:
                break
            cop = self._cop_for(minutes, cop_now, cop_later)
            gap = self.cheapest_heat(price.kr_per_kwh, cop) - vp_charge
            if gap > best_gap:
                best_gap, best_when = gap, minutes

        # Slitagen er allerede inde i begge led gennem ``heat_price``, så
        # den må ikke trækkes fra igen. Skal varmen alligevel laves af
        # varmepumpen, går den ud af sig selv - det er den samme slitage
        # om pumpen kører nu eller om tre timer. Skal den ellers laves af
        # pillefyret, står den tilbage i marginen, hvor den hører hjemme.
        margin = best_gap

        # Strækket der skal dækkes, og fristen det skal være klart inden.
        # Begge dele hører til her, hvor de kan regnes én gang og bruges af
        # alle spørgsmålene nedenfor: om det kan vente, hvor meget der er
        # tid til, og hvor meget der skal bruges.
        #
        # Det regnes *før* den første udgang, og det er med vilje. Står vi
        # inde i et dyrt stræk, er der ingen dyrere time forude, og så går
        # turen ud ad den her dør - men det er præcis dér ``charge.py``
        # skal kunne se hvilket stræk vi er inde i. Uden det ville spærren
        # miste hukommelsen på de eneste cyklusser den findes for.
        # Strækket måles mod opladningens pris, ligesom marginen ovenfor. Her
        # stod ``vp_now`` - rumvarmens pris nu - og når den lå over
        # opladningens, kunne en top med 12 øre at hente ligge under snittet:
        # intet stræk, intet fortrængt, «intet at lade op til».
        starts, span, ends = self._dear_stretch(
            plan, vp_charge, cop_now, cop_later, locked
        )
        stretch: dict[str, Any] = (
            {"dear_starts_in": starts, "dear_span_minutes": span, "dear_ends_in": ends}
            if span > 0
            else {}
        )

        # Den halvtime der skal stå på skærmen, og hvad der er at hente *der*.
        #
        # Marginen ovenfor bliver stående som den er: den svarer på om der
        # overhovedet er noget at hente i horisonten, og det spørgsmål skal
        # ikke kunne lukkes af at det bedste bud ligger uden for det første
        # stræk. Men når blokken først er lagt mod et stræk, er det strækkets
        # egen top der skal nævnes - se ``_stretch_top``.
        top_gap = None
        if span > 0:
            # Toppen skal være en pris vi kan stole på. Rækker strækket ind
            # i prognosen, er det kun den låste del der kan navngives - og
            # ligger hele strækket derude, er der ingen top at nævne.
            top = self._stretch_top(
                plan, starts, min(ends, locked), cop_now, cop_later
            )
            if top is not None:
                best_when, top_heat = top
                top_gap = top_heat - vp_charge

        if best_when is None or margin <= 0:
            return _with(
                decision,
                **stretch,
                rule="no_dear",
                charge_state="ingen dyrere timer forude at gemme varme til",
                reason=f"{why}; intet at hente ved at gemme",
            )

        elapsed = (
            min(max(0.0, elapsed_minutes), SLOT_MINUTES)
            if _finite(elapsed_minutes)
            else 0.0
        )
        deadline = (
            deadline_minutes + elapsed
            if deadline_minutes is not None and _finite(deadline_minutes)
            else None
        )
        priced = starts or best_when
        frist = self._frist(priced, deadline)
        on_the_clock = frist != priced

        # Spørgsmål 2a: er forskellen stor nok til at handle på?
        #
        # Her stod intet, og så var enhver positiv forskel nok. En margin
        # på 0,04 kr/kWh mod en halvtime ti timer ude satte 13 kWh i
        # bevægelse - og de 0,04 er mindre end usikkerheden på de tal de er
        # regnet af: batteriets genanskaffelsespris, en COP fra en tabel og
        # Predbats plan for i morgen tidlig.
        #
        # Snittet er det samme som kildevalget bruger. Under det kan tallene
        # ikke skelne de to muligheder, og en plan der handler på støj,
        # handler hele tiden - hver aften får man flyttet en lagerfuld varme
        # rundt for at hente en forskel der ikke er der.
        #
        # Og den gælder også når uret har sat fristen. Her stod
        # ``and not on_the_clock``, så en frist kunne tvinge en opladning
        # igennem på en margin ingen kunne skelne fra støj. Det blev
        # skrevet den 9. september, hvor hele døgnet lå på 1,18 kr og der
        # kun var 0,03 at hente - men den flade dag var selv en fejl: prisen
        # var forkert, og horisonten på 12 timer kunne ikke se aftenen.
        #
        # Begge dele er rettet, og så står valget rent: fristen siger
        # *hvornår* en opladning skal være færdig, ikke *at* der skal
        # lades. Kan det ikke svare sig, lades der ikke - heller ikke selv om
        # klokken nærmer sig sytten. Konsekvensen skal stå her: på et
        # virkelig fladt døgn bliver lageret ikke fyldt på forhånd, og så
        # starter UVR'en selv pumpen ved det setpunkt fremløbet kræver. Det
        # er billigere end at flytte en lagerfuld varme for tre øre.
        if margin <= self.hysteresis:
            return _with(
                decision,
                **stretch,
                window_minutes=best_when,
                rule="margin_small",
                charge_state=(
                    f"forskellen er for lille - kun {margin:.2f} kr/kWh at hente"
                ),
                reason=(
                    f"{why}; kun {margin:.2f} kr/kWh at hente "
                    f"{self._when(best_when)} — for tæt til at flytte varme på"
                ),
            )

        # Spørgsmål 3: hvor meget må der lades?
        room = headroom_kwh if _finite(headroom_kwh) else 0.0
        if _finite(solar_expected_kwh):
            # Solen får sit først - dens varme er gratis. Men de to
            # konkurrerer kun om pladsen under varmepumpens loft: solfangeren
            # kan presse videre til 90 grader, hvor pumpen stopper ved 60, og
            # den plads kan en opladning ikke tage fra den.
            #
            # Her stod hele den forventede solvarme, og det kostede en billig
            # formiddag hver gang eftermiddagen tegnede til sol. Den 6.
            # september steg lageret 11,5 -> 25 kWh på sol alene, og der var
            # plads til både den og en opladning hele dagen.
            above = 0.0
            if _finite(peak_headroom_kwh) and _finite(headroom_kwh):
                above = max(0.0, peak_headroom_kwh - headroom_kwh)
            room = max(0.0, room - max(0.0, solar_expected_kwh - above))
        window = min(frist, self.horizon_minutes)
        # Tiden til fristen, ikke fristens minuttal: den halvtime vi står i,
        # er allerede delvis gået.
        room = min(room, self.charge_kw * max(0.0, window - elapsed) / 60)

        if room < self.min_charge_kwh:
            return _with(
                decision,
                **stretch,
                window_minutes=best_when,
                rule="no_room",
                charge_state=f"der er kun {room:.1f} kWh plads i lageret",
                reason=(
                    f"{why}; {margin:.2f} kr/kWh at hente "
                    f"{self._when(best_when)}, men kun {room:.1f} kWh plads "
                    "— under minimumstrækket"
                ),
            )

        # Gevinsten gælder kun den varme der faktisk bliver fortrængt mens
        # prisen er høj - ikke hele lagerpladsen. Her stod ``margin * room``,
        # og det overdrev 2-3 gange: 24 kWh lagerplads mod en dyr halvtime
        # hvor huset bruger 3 kW er 1,5 kWh fortrængt varme, ikke 24.
        displaced = self._displaced_kwh(span, demand_kw, demand_kw_at, starts)
        # Varmt vand og spa over det samme spænd. Døgnprofilen ved hvornår
        # de kører; her spørges den bare om de timer der er dyre.
        dhw_kwh = None
        if dhw_kwh_over is not None and span > 0:
            # Profilen skal læses over *vinduet*, ikke fra nu. Lades der kl.
            # 11 mod en eksport kl. 18-20, er det de to timers varmtvand der
            # skal dækkes - ikke de næste to timers.
            #
            # Og kun over *strækket*, ligesom rumvarmen - også når uret har
            # sat fristen. Fristen siger hvornår lageret skal være klart, ikke
            # hvor meget der skal i det.
            #
            # Her stod fra den 9. september at profilen skulle læses fra
            # fristen og frem, fordi «der bades kl. 19, og et lager der først
            # skal kunne lave badevand fra kl. 21, kan ikke lave det bad».
            # Præmissen var at badet skal komme fra lageret. Det skal det ikke:
            # timerne mellem fristen og strækket er billige - ellers var de en
            # del af strækket - og pumpen laver badet på stedet, ved den bedre
            # COP der hører til når den kører efter behov. Den 23. september
            # regnede reglen varmtvand over kl. 17-21:30, hvor kun 19:30-21:30
            # var dyrt, og lagde en blok kl. 16 i eksporthalvtimer til 0,53 for
            # at dække timer der kostede 0,48 at klare efter behov.
            #
            # Risikoen skal stå her: beholderen lades af lagerets varme lag. Et
            # bad før strækket kan tømme det, og UVR'en genopvarmer ved
            # rumvarmens setpunkt, ikke ved 56 grader. Varmtvandet *inde i*
            # strækket tælles stadig, så lageret bliver dimensioneret til det
            # - men ser man strækket begynde uden varme over 55, er det her
            # man skal kigge.
            dhw_kwh = dhw_kwh_over(starts, span / 60)

        # Og kun den del af den varme der ikke allerede står i tankene. Den
        # varme er lavet og betalt, og den bliver brugt først.
        #
        # Men den må tælles ved den temperatur den skal bruges ved, og det
        # er her det gik galt den 6. september. Tankene stod på 45/45/43 og
        # 47/39/31 grader: 13,3 kWh over de 30 radiatorkredsen kører på, og
        # *nul* over 50. Koden lagde de 13,3 op mod en aften der delvis er
        # varmt vand og sagde "intet at lade op til" - mens lageret ikke
        # kunne lave et eneste bad. Strømmen kostede 0,37 om formiddagen og
        # 1,57 om aftenen, hvor den kunne være solgt.
        need = displaced
        driver = ""
        short = None
        if displaced is not None:
            short = self._shortfall(
                displaced, stored_kwh, hot_kwh, dhw_kwh, dhw_input_for
            )
            if space_only:
                # Varmtvandet er trukket fra rumvarmens «har» i
                # ``_shortfall``; dets egen mangel kan den lave ikke dække.
                short = replace(
                    short,
                    dhw_kwh=0.0,
                    driver=" til rumvarme" if short.space_kwh > 0 else "",
                )
            need, driver = short.total, short.driver
            # Under ét minimumstræk er det ikke en opladning - det er en
            # start. Her stod `need <= 0`, og mængden blev derefter løftet op
            # til `min_charge_kwh`: et behov på nogle tiendedele blev til et
            # kvarter på kompressoren. Den 12. september blev det til to, kl.
            # 00:56 og kl. 10:19, begge på strøm fra batteriet, og
            # begrundelsen lovede 0,06 og 0,14 kr.
            #
            # Værre endnu flyttede gulvet blokken: 32,5 kWh kræver 157
            # sammenhængende minutter, og de lå kl. 12, mens 3,1 kWh kun
            # kræver 15 - og dem er den halvtime vi står i god nok til. Ét
            # minuts udsving i behovet forvandlede altså en lang blok senere
            # til et kvarter med det samme, og bagefter var strækket brændt.
            #
            # Anlæggets regel er en anden: varmeopt kigger kun på behovet når
            # der kan laves en *stor* opladning der giver en besparelse inden
            # en dyr periode. Mangler der mindre end det, starter UVR'en selv
            # pumpen efter behov - ved rumvarmens setpunkt og den bedre COP
            # der hører til, og kun med den varme huset beder om.
            if need < self.min_charge_kwh:
                told = (
                    "intet at lade op til"
                    if need <= 0
                    else (
                        f"der mangler {need:.1f} kWh, under ét "
                        "minimumstræk: UVR'en tager det selv"
                    )
                )
                return _with(
                    decision,
                    **stretch,
                    window_minutes=best_when,
                    rule="store_covers" if need <= 0 else "below_min_need",
                    charge_state=(
                        "lageret rækker - der er ikke noget at lade op til"
                        if need <= 0
                        else (
                            f"der mangler {need:.1f} kWh — mindre end ét "
                            "minimumstræk"
                        )
                    ),
                    dhw_short_kwh=short.dhw_kwh,
                    space_short_kwh=short.space_kwh,
                    dhw_need_kwh=short.dhw_need,
                    dhw_have_kwh=short.dhw_have,
                    space_need_kwh=short.space_need,
                    space_have_kwh=short.space_have,
                    reason=f"{why}; {short.told} — {told}",
                )

        # Der lades det der skal bruges - ikke hele lagerpladsen, og ikke et
        # minimumstræk der er større end behovet.
        #
        # `min_charge_kwh` er grænsen for **om** der handles, ikke et gulv
        # under **hvor meget**. Spærren ovenfor har allerede sagt fra ved et
        # behov under den, og pladsen er sikret mod den samme grænse længere
        # oppe - så `want` kan alligevel aldrig blive kortere end
        # minimumstrækket. Det er den invariant der gør gulvet overflødigt.
        #
        # `need is None` beholder sin gamle opførsel: uden et behov kan
        # spørgsmålet ikke besvares, og så er hele pladsen det eneste ærlige
        # svar.
        want = room if need is None else min(room, need)

        # Spørgsmål 3a: hvor kan der lades fra nettet - og kan det betale sig?
        #
        # Skal der lades op, skal det ske fra nettet i de halvtimer hvor
        # Predbat selv køber. Batteriets energi er Predbats at disponere; en
        # kilowatt-time taget derfra skal lades ind igen og trækkes ud med tab
        # begge veje, og ligger batteriet tæt på bunden, kommer den slet ikke
        # derfra men fra nettet til fuld pris.
        #
        # Den 23. september blev en blok lagt kl. 08:11, fordi nu-timen stod
        # prissat som «batteri» til 1,55 - genkøbsprisen. Batteriet var
        # næsten tomt, strømmen kom fra nettet til ~2,55, og varmen kostede
        # ~0,74 - over pillefyrets. Der fandtes net-halvtimer senere samme
        # dag; de blev aldrig spurgt.
        #
        # Og gevinsten regnes mod *den* halvtime der faktisk lades i, ikke mod
        # nu-timens pris. Er nu-timen en batteripris, siger den ingenting om
        # hvad opladningen kommer til at koste.
        grid_window = self._grid_window(
            plan, want, window, grid, cop_now, cop_later, charge_cop_at, elapsed
        )
        short_fields = dict(
            dhw_short_kwh=None if short is None else short.dhw_kwh,
            space_short_kwh=None if short is None else short.space_kwh,
            dhw_need_kwh=None if short is None else short.dhw_need,
            dhw_have_kwh=None if short is None else short.dhw_have,
            space_need_kwh=None if short is None else short.space_need,
            space_have_kwh=None if short is None else short.space_have,
        )
        if grid_window is None:
            return _with(
                decision,
                **stretch,
                window_minutes=best_when,
                rule="no_grid",
                charge_state="ingen halvtime fra nettet inden fristen",
                **short_fields,
                reason=(
                    f"{why}; ingen halvtime fra nettet inden "
                    f"{self._when(frist)} — lader ikke af batteriet"
                ),
            )
        grid_when, grid_heat, reach_kwh = grid_window
        # Kun det der kan lades fra nettet, inden batteriet tager over, tæller
        # - både for om det er en opladning, og for hvad den sparer.
        if reach_kwh + 1e-6 < want:
            want = reach_kwh
            if want < self.min_charge_kwh:
                return _with(
                    decision,
                    **stretch,
                    window_minutes=best_when,
                    rule="grid_below_min",
                    charge_state=(
                        f"kun {want:.1f} kWh kan lades fra nettet — under ét "
                        "minimumstræk"
                    ),
                    **short_fields,
                    reason=(
                        f"{why}; kun {want:.1f} kWh kan lades fra nettet "
                        f"{self._when(grid_when)}, inden batteriet tager over "
                        "— under ét minimumstræk"
                    ),
                )
        target_heat = vp_charge + (
            top_gap if top_gap is not None and top_gap > 0 else margin
        )
        grid_gain = target_heat - grid_heat
        if grid_gain <= self.hysteresis:
            return _with(
                decision,
                **stretch,
                window_minutes=best_when,
                rule="grid_gain_small",
                charge_state=(
                    f"forskellen er for lille - kun {grid_gain:.2f} kr/kWh at "
                    "hente ved at lade fra nettet"
                ),
                **short_fields,
                reason=(
                    f"{why}; fra nettet {self._when(grid_when)} kun "
                    f"{grid_gain:.2f} kr/kWh at hente {self._when(best_when)} "
                    "— for tæt til at flytte varme på"
                ),
            )
        # Spørgsmål 3c: er den samlede gevinst en start værd?
        #
        # Den 18. oktober kl. 04:45 lå marginen på 0,07 kr/kWh - over snittet
        # på 0,05 - og 3,6 kWh lovede 0,25 kr. Opstarten alene kostede ca. 2
        # kWh varme den morgen, før pumpen og rørene var oppe på 56 grader.
        # Snittet pr. kWh fanger en forskel der ikke kan skelnes; det her
        # fanger en forskel der godt kan, men ikke er en kompressorstart
        # værd. Det står *før* venteudgangene, for de lægger også en blok.
        expected = grid_gain * (want if need is None else min(want, need))
        if expected < floor_kr:
            return _with(
                decision,
                **stretch,
                window_minutes=best_when,
                rule="saving_small",
                charge_state=(
                    f"gevinsten er for lille - {expected:.2f} kr, under "
                    f"{floor_kr:.2f}"
                ),
                **short_fields,
                reason=(
                    f"{why}; {want:.1f} kWh fra nettet {self._when(grid_when)} "
                    f"sparer kun {expected:.2f} kr {self._when(best_when)} — "
                    f"under {floor_kr:.2f} kr, ikke en start værd"
                ),
            )

        # Spørgsmål 3b: er *nu* det rigtige tidspunkt?
        #
        # Svaret er søgningens, ikke et regnestykke for sig. Her stod to
        # regler blokken ikke kendte: «vent på en billigere halvtime» og «er
        # det solen, lades der nu». Blokken lægges altid efter sin egen
        # søgning, så de flyttede aldrig en opladning - de fik kun teksten
        # til at modsige den. Gennemgangen den 18. oktober fandt 47 af 696
        # tilfældige planer, hvor planlæggeren sagde «lad nu», mens blokken
        # lagde sig senere. Nu ligger begge regler i ``charge.block_window``,
        # og «lader nu» står præcis når søgningen siger nu.
        #
        # Det oprindelige argument - 1,00 -> 0,30 -> 0,30 -> 3,00, vent på de
        # billige - bærer søgningen kun når mængden kan være i de billige
        # halvtimer. Skal der tre halvtimer til, er der kun plads fra nu, og så
        # lades der nu; det gjorde blokken også før, mens teksten sagde
        # «venter». At lade *mindre* i de billige halvtimer i stedet for mere
        # nu, er en anden regel, og den findes ikke endnu.
        if grid_when > 0:
            now_from_grid = price_now is not None and price_now.source != BATTERY
            return _with(
                decision,
                **stretch,
                planned_kwh=want,
                window_minutes=best_when,
                window_starts_in=window,
                deadline_on_the_clock=on_the_clock,
                rule="wait_cheaper" if now_from_grid else "wait_grid",
                charge_state=(
                    f"venter - {self._when(grid_when)} kan der lades fra nettet"
                ),
                **short_fields,
                reason=(
                    f"{why}; venter - {self._when(grid_when)} lades der fra "
                    f"nettet til {grid_heat:.2f} mod {target_heat:.2f} "
                    f"{self._when(best_when)}"
                ),
            )

        # Gevinsten gælder det der faktisk bliver ladet. Her stod ``need``,
        # og når pladsen var mindre end behovet, lovede den en besparelse på
        # varme der aldrig kom i tanken: "lad 5,9 kWh nu og spar 13,02 kr" er
        # 2,2 kr/kWh, hvor marginen højst kan være forskellen op til
        # pillefyret.
        # Og gevinsten regnes mod den halvtime der bliver nævnt. Her stod
        # ``margin``, og med toppen flyttet ind i strækket ville tallet og
        # klokkeslættet i «0,77 kr at hente mod kl. 19:00» komme fra hver sit
        # sted i døgnet. Er der intet at hente på strækkets top - det kan et
        # absolut stræk have, hvor grænsen er pillefyrets og ikke vores egen
        # pris - står marginen tilbage som før.
        #
        # Og siden 23. september regnes den mod det net-vindue der faktisk
        # lades i - se spørgsmål 3a.
        gain = grid_gain
        saving = gain * (want if need is None else min(want, need))

        # Rækker det ikke hele vejen, skal det stå der. Her blev mængden
        # kappet i stilhed af pladsen eller af tiden inden prisen stiger, og
        # så så en halv løsning ud som en hel: lageret løber tørt midt i
        # det dyre vindue, og UVR'en starter varmepumpen selv - præcis det
        # opladningen var sat i verden for at undgå.
        shortfall = ""
        if need is not None and want + 0.05 < need:
            shortfall = f" — dækker ikke vinduet, mangler {need - want:.1f} kWh"

        return _with(
            decision,
            **stretch,
            charge=True,
            charge_kwh=want,
            planned_kwh=want,
            window_starts_in=window,
            deadline_on_the_clock=on_the_clock,
            saving_kr=saving,
            expected_paid=grid_heat,
            expected_alt=target_heat,
            window_minutes=best_when,
            rule="charge_now",
            charge_state=f"lader {want:.1f} kWh op nu",
            dhw_short_kwh=None if short is None else short.dhw_kwh,
            space_short_kwh=None if short is None else short.space_kwh,
            dhw_need_kwh=None if short is None else short.dhw_need,
            dhw_have_kwh=None if short is None else short.dhw_have,
            space_need_kwh=None if short is None else short.space_need,
            space_have_kwh=None if short is None else short.space_have,
            reason=(
                f"{why}; lad {want:.1f} kWh{driver} nu og spar {saving:.2f} kr "
                f"— lageret skal være fyldt {self._when(frist)}{shortfall}"
                if on_the_clock
                else (
                    f"{why}; lad {want:.1f} kWh{driver} nu og spar "
                    f"{saving:.2f} kr mod {self._when(best_when)}{shortfall}"
                )
            ),
        )

    # ------------------------------------------------------- hjælp til valget

    def _charge_cop(
        self, minutes: int, cop_now: Any, cop_later: Any, charge_cop_at: Any
    ) -> float | None:
        """COP'en ved ladetemperaturen, om så mange minutter.

        En blok kører 56 grader fremløb, og det er derfor varmen bagefter
        også kan bruges til bad. Men ``_cop_at`` går udetemperatur ->
        varmekurven -> setpunkt, altså **rumvarmens** setpunkt - 38,4 grader
        den 10. september. Hele opladningens økonomi blev regnet på en
        virkningsgrad anlægget ikke kører med når det lader op.

        I mildt vejr er forskellen få procent: ved 13 grader ude står
        tabellen på 4,20 ved 56 og 4,82 ved 38. Om vinteren, hvor kurven
        kalder på 30-35, bliver spændet stort - og så lover regnestykket en
        billigere opladning end der findes.

        Svarer opslaget ikke, falder vi tilbage på rumvarmens COP. Det er
        det gamle svar, og det er bedre end ingenting.
        """
        if charge_cop_at is not None:
            value = charge_cop_at(minutes) if callable(charge_cop_at) else charge_cop_at
            if _finite(value) and value > 0:
                return value
        return self._cop_for(minutes, cop_now, cop_later)

    def _charge_price(
        self,
        minutes: int,
        electricity: float | None,
        cop_now: Any,
        cop_later: Any,
        charge_cop_at: Any,
    ) -> float:
        """Hvad det koster at lægge en kWh i lageret i den halvtime."""
        price = self.heat_price(
            electricity, self._charge_cop(minutes, cop_now, cop_later, charge_cop_at)
        )
        if price is not None:
            return price
        fallback = self.heat_price(electricity, self._cop_for(minutes, cop_now, cop_later))
        return fallback if fallback is not None else 0.0

    def _grid_window(
        self,
        plan: Any,
        want: float,
        window: int,
        grid: Any,
        cop_now: Any,
        cop_later: Any,
        charge_cop_at: Any = None,
        elapsed: float = 0.0,
    ) -> tuple[int, float, float] | None:
        """Hvor en blok kan lades fra nettet, og hvad varmen koster der.

        Returnerer (minutter frem til vinduet, opladningens varmepris i det,
        kWh der kan nås fra nettet) eller ``None`` hvis der ingen
        sammenhængende net-halvtimer er inden fristen. Søgningen er
        ``charge.block_window`` - den samme blokken lægges efter - så
        planlæggeren og blokken kan ikke sige hver sit. Det kunne de før:
        blokken holdt en reserve før fristen, planlæggeren ikke.

        **Det der kan nås, tælles fra nu.** ``cheapest_window`` regner i hele
        halvtimer, og den 18. oktober kl. 04:45 så den 30 minutter fra nettet
        hvor der var 15 tilbage: blokken blev lagt for 3,6 kWh og løftet
        regnet på dem. Nu tælles nethalvtimerne fra vinduet og frem til den
        første der tager af batteriet, og står vi i den første, trækkes det
        der er gået af den, fra.
        """
        from .charge import block_window

        if self.charge_kw <= 0 or not _finite(want) or want <= 0:
            return None
        # Samme søgning som blokken, med den mængde blokken får. Mængden
        # kappes til det der kan nås fra nettet, og en mindre mængde kan
        # flytte vinduet - så der søges igen, til de to står stille. Uden
        # det ville blokken lede med en anden mængde end planlæggeren, og
        # finde en anden halvtime.
        amount = float(want)
        found = None
        for _ in range(4):
            found = block_window(
                plan,
                amount,
                self.charge_kw,
                int(window),
                self.min_runtime_minutes,
                grid,
                elapsed,
            )
            if found is None:
                return None
            capped = min(float(want), self.charge_kw * found[1] / 60)
            if abs(capped - amount) < 1e-6:
                break
            if capped <= 0:
                break
            amount = capped
        assert found is not None
        offset, reach = found
        reach_kwh = self.charge_kw * reach / 60
        needed = min(int(math.ceil(max(1.0, amount / self.charge_kw * 60))), max(1, int(window)))
        heats: list[float] = []
        for index in range(max(1, math.ceil(needed / SLOT_MINUTES))):
            at = offset + index * SLOT_MINUTES
            price = plan.marginal(at, grid=grid if at == 0 else None)
            if price is None:
                break
            heats.append(
                self._charge_price(
                    at, price.kr_per_kwh, cop_now, cop_later, charge_cop_at
                )
            )
        if not heats:
            return None
        return offset, sum(heats) / len(heats), reach_kwh

    def store_short(
        self,
        starts: int,
        span: int,
        stored_kwh: float | None = None,
        hot_kwh: float | None = None,
        dhw_kwh_over: Any = None,
        dhw_input_for: Any = None,
        demand_kw: float | None = None,
        demand_kw_at: Any = None,
    ) -> Shortfall | None:
        """Hvad lageret mangler til et *givet* stræk - samme regnestykke som
        ``decide``.

        ``decide`` regner kun manglen ud til det stræk den selv ser, og kun
        når den når så langt. Svarer den «intet at hente», er manglen ukendt -
        og den 18. oktober var det præcis det svar en kørende blok fik hele
        morgenen. Blokken skal vide om lageret er fyldt til *sit* stræk, ikke
        til planlæggerens, så den spørger her.

        ``starts`` og ``span`` er minutter i planens ramme, fra halvtimens
        start. ``None`` når husets forbrug ikke kan skønnes.
        """
        if span <= 0:
            return None
        displaced = self._displaced_kwh(span, demand_kw, demand_kw_at, starts)
        if displaced is None:
            return None
        dhw_kwh = dhw_kwh_over(starts, span / 60) if dhw_kwh_over is not None else None
        return self._shortfall(displaced, stored_kwh, hot_kwh, dhw_kwh, dhw_input_for)

    def _shortfall(
        self,
        displaced: float,
        stored_kwh: float | None,
        hot_kwh: float | None,
        dhw_kwh: float | None,
        dhw_input_for: Any = None,
    ) -> Shortfall:
        """Hvor meget lageret mangler — talt ved hver sin temperatur.

        To spor, og de deler det samme vand. Varmt vand og spa kan kun tages
        fra den del af lageret der er varm nok til dem; rumvarmen kan tages
        fra det hele. Derfor får varmtvandet sit først, og gulvet får resten:
        varme over 55 grader kan begge dele, varme over 30 kan kun det ene.

        ``displaced`` er husets eget forbrug i det dyre vindue, målt på
        flowmåleren efter tankene. ``dhw_kwh`` er hvad beholderen og spaen
        tager i det samme vindue, læst af døgnprofilen. De to lægges ikke
        sammen ukritisk — de skal dækkes af hver sin del af lageret.
        """
        warm = stored_kwh if _finite(stored_kwh) else 0.0
        hot = hot_kwh if _finite(hot_kwh) else 0.0
        # Uden en profil ved vi ikke hvor meget varmt vand der kommer, og så
        # er nul det eneste ærlige - men så siger begrundelsen det også.
        dhw = dhw_kwh if _finite(dhw_kwh) else 0.0

        # Varmtvandets underskud måles over 55 grader, men det der skal
        # lades, er energi *ind i* lageret - og de to er ikke det samme tal.
        # Vil man have 6 kWh stående over 55 i et lager på 45, skal man
        # både betale løftet fra 45 til 55 og de 6 kWh ovenpå. Her stod
        # forskellen, og opladningen blev derfor systematisk for lille
        # præcis når varmt vand var det der drev den.
        missing = max(0.0, dhw - hot)
        if missing <= 0:
            dhw_short = 0.0
        elif dhw_input_for is not None:
            dhw_short = max(missing, dhw_input_for(dhw))
        else:
            dhw_short = missing
        # Den varme del tæller med i den lune: bruges den til bad, er den
        # ikke også til rådighed for gulvet.
        space_have = max(0.0, warm - min(dhw, hot))
        space_short = max(0.0, displaced - space_have)

        if dhw_short > 0 and space_short > 0:
            told = (
                f"varmt vand kræver {dhw_short:.1f} kWh ind i lageret, "
                f"rumvarmen {space_short:.1f}"
            )
            driver = " til varmt vand og rumvarme"
        elif dhw_short > 0:
            told = (
                f"der skal {dhw:.1f} kWh varmt vand, og lageret har {hot:.1f} "
                f"i lag på {self.dhw_temp:.0f}° og derover"
            )
            driver = " til varmt vand"
        else:
            told = (
                f"der bruges {displaced:.1f} kWh mens det er dyrt, og lageret "
                f"har {space_have:.1f}"
            )
            driver = " til rumvarme" if space_short > 0 else ""
        return Shortfall(
            dhw_need=dhw,
            space_need=displaced,
            dhw_have=hot,
            space_have=space_have,
            dhw_kwh=dhw_short,
            space_kwh=space_short,
            told=told,
            driver=driver,
        )

    def _frist(self, priced: int, deadline_minutes: float | None) -> int:
        """Hvornår skal opladningen være færdig?

        To ting kan sætte fristen, og den strammeste vinder.

        Prisen sætter den ene: der hvor det *bliver* dyrt. Uret sætter den
        anden, og den kender prisen ikke. Lageret skal være fyldt kl. 17,
        fordi der bades om aftenen og resten af døgnet køres på
        restvarmen - og om vinteren er tankene alligevel tømt når natten,
        og dermed den billige strøm, kommer. Den frist kan ikke udledes af
        en prisrække, og den skal derfor stå som en indstilling.

        Her stod ``best_when`` - den *dyreste* halvtime - i både
        tidsregnestykket og ventegrenen, og det var for løst. Med et dyrt
        vindue fra 17 til 22, dyrest kl. 20:30, ventede planen gerne på en
        billigere halvtime kl. 18: den ligger jo før den dyreste. Så stod
        lageret tomt fra sytten, midt i badetiden, og UVR'en startede
        varmepumpen selv.
        """
        # ``None`` først og for sig: ``_finite`` svarer rigtigt på den, men
        # den er en almindelig funktion, så hverken en typetjekker eller en
        # læser får noget at vide om hvad der står tilbage bagefter.
        if deadline_minutes is None or not _finite(deadline_minutes):
            return priced
        return int(deadline_minutes) if 0 < deadline_minutes < priced else priced

    def _displaced_kwh(
        self,
        span: int,
        demand_kw: float | None,
        demand_kw_at: Any = None,
        starts: int = 0,
    ) -> float | None:
        """Hvor meget varme der faktisk bliver hentet fra lageret i det dyre.

        Regnes over strækkets egne halvtimer, ikke af ét minut ganget op.

        Her stod ``demand_kw * span / 60``, hvor ``demand_kw`` er
        flowmålerens aflæsning i det sekund cyklussen kørte. Den blev ganget
        op over et vindue på flere timer, og resultatet svingede derefter: i
        loggen natten til den 10. september stod «der bruges X kWh mens det er
        dyrt» skiftevis på 2,0 og 8,9 kWh, mens den indlærte vejrkurve lå
        roligt på 1,34 kW.

        **Og her slår det målte *ikke* det modellerede.** Den regel gælder
        i ``houseload.kw_at`` og er rigtig dér, for spørgsmålet er hvad
        huset trækker *nu*. Men en flowmåleraflæsning er en måling af
        nuet, og nuet er ikke en udsigt. Til et vindue der ligger timer ude,
        er kurven ved den forudsagte temperatur det bedste svar, og måleren
        er kun bagstopperen.

        Svarer opslaget ikke for en enkelt halvtime, udelades den af
        middelværdien. Den må ikke gøre hele svaret ukendt: ``None``
        betyder «kan ikke besvares», og så bliver ``want`` til hele
        lagerpladsen.
        """
        if demand_kw_at is not None and span > 0:
            known = []
            for minutes in range(starts, starts + span, SLOT_MINUTES):
                value = demand_kw_at(minutes)
                if _finite(value) and value > 0:
                    known.append(value)
            if known:
                return sum(known) / len(known) * span / 60
        if demand_kw is None or not _finite(demand_kw) or demand_kw <= 0:
            return None
        return demand_kw * span / 60

    def _dear_window(
        self,
        plan: Any,
        vp_now: float,
        cop_now: Any,
        cop_later: Any,
    ) -> tuple[int, int]:
        """Hvornår bliver det dyrt, og hvor længe bliver det ved?

        Returnerer (minutter frem til det bliver dyrt, vinduets længde).

        Her stod ``best_when`` som startpunkt, altså den *dyreste* halvtime —
        og det er ikke der det bliver dyrt, det er der det er dyrest. Med
        eksport til 1,20 kl. 17-18 og 1,57 kl. 18-20 begyndte spændet kl. 18
        og blev to timer i stedet for tre. Lageret blev ladet til to timer,
        tømt fra sytten, og løb tørt omkring nitten — midt i den dyreste
        eksport. Så starter UVR'en varmepumpen selv, og hele øvelsen er
        spildt: strømmen sælges til 1,57 samtidig med at den bruges.

        En enkelt billig halvtime midt i et vindue afslutter det heller ikke.
        Huset trækker jo videre af lageret i den, og et eksportvindue delt af
        en halv time blev ellers halveret.

        «Dyrere» betyder dyrere med mindst hysteresen - samme snit som
        ``_dear_period`` og kildevalget. Her stod ``heat > vp_now``, og den
        15. september kl. 11:56 var det nok at COP'en nu sprang fra 4,95 til
        5,48: Predbats ladevindue til 0,78 kostede 0,323 i varme mod 0,3215 nu,
        og så var det «dyrt». Fristen faldt til en halv time, blokken til 5,6
        kWh, og tre timers billig strøm lå ubrugt bagefter.
        """
        first = last = None
        gap = 0
        for minutes in range(SLOT_MINUTES, self.horizon_minutes + 1, SLOT_MINUTES):
            price = plan.marginal(minutes)
            if price is None:
                break
            heat = self.cheapest_heat(
                price.kr_per_kwh, self._cop_for(minutes, cop_now, cop_later)
            )
            if heat > vp_now + self.hysteresis:
                if first is None:
                    first = minutes
                last = minutes
                gap = 0
            elif first is not None:
                gap += SLOT_MINUTES
                if gap > MAX_GAP_IN_WINDOW:
                    break
        if first is None or last is None:
            return 0, 0
        return first, last - first + SLOT_MINUTES

    def _dear_period(
        self,
        plan: Any,
        cop_now: Any,
        cop_later: Any,
    ) -> tuple[int, int]:
        """Det første stræk hvor varmepumpen taber til pillefyret.

        Returnerer (minutter frem til det begynder, strækkets længde).

        Forskellen fra ``_dear_window`` er hvem der bestemmer hvad «dyrt» er.
        Der er det *dyrere end lige nu*, og det gør strækket til en egenskab
        ved **hvornår man spørger** i stedet for ved priserne. Spørger man
        kl. 04 fra nattens bund, er svaret ét stræk fra kl. 05 til midnat —
        tyve timer — fordi intet undervejs er billigere end natten. Alt hvad
        man hænger på det stræk, arver den egenskab: mængden, fristen, og
        enhver spærre der skal huske «det her stræk har vi ladet op til».

        Her er grænsen anlæggets egen og står stille: over pillefyrets pris
        taber varmepumpen, og så er det pillefyret der laver varmen. Det er
        også præcis den varme lageret kan fortrænge — hver kWh det bærer
        derinde, sparer en kWh pillevarme. En eksport til 3,38 løfter varmen
        til 0,94 og er dermed dyr; Predbats ladevindue til 0,96 er det ikke.

        Uden hysteresen ville et stræk kunne begynde og slutte på nogle
        ører, så den trækkes fra - samme snit som kildevalget bruger.
        Hultolerancen er den samme som i ``_dear_window``: huset trækker
        videre af lageret i en enkelt billig halvtime.
        """
        threshold = self.pellet_price - self.hysteresis
        first = last = None
        gap = 0
        for minutes in range(SLOT_MINUTES, self.horizon_minutes + 1, SLOT_MINUTES):
            price = plan.marginal(minutes)
            if price is None:
                break
            # Den *uloftede* pris. ``cheapest_heat`` klemmer ved pillefyret,
            # og så ville sammenligningen være sand for hver eneste time.
            heat = self.heat_price(
                price.kr_per_kwh, self._cop_for(minutes, cop_now, cop_later)
            )
            if heat is not None and heat >= threshold:
                if first is None:
                    first = minutes
                last = minutes
                gap = 0
            elif first is not None:
                gap += SLOT_MINUTES
                if gap > MAX_GAP_IN_WINDOW:
                    break
        if first is None or last is None:
            return 0, 0
        return first, last - first + SLOT_MINUTES

    def _export_stretch(self, plan: Any) -> tuple[int, int]:
        """Den næste blok hvor planen faktisk sælger.

        Returnerer (minutter til den begynder, længden).

        **Det er her pengene tjenes, og derfor er det her der regnes imod.**
        Hver kilowatt-time varmepumpen bruger mens der eksporteres, er en
        kilowatt-time der ikke blev solgt - og tabet er hele eksportprisen,
        ikke en forskel op til pillefyret. Hele opladningen findes for at
        holde pumpen ude af det vindue; så skal vinduet også være det den
        sigter mod.

        Uden den her var strækket «alt hvad der er dyrere end lige nu», og
        det gjorde det til en egenskab ved *hvornår man spørger*. Natten til
        den 21. september kl. 03:00 var nu-prisen selv en eksportpris -
        batteriet lå på 75 % med hold charge ned til 48 %, så den næste
        kilowatt-time blev værdisat mod salget kl. 08. Morgeneksporten kl.
        07-09 kostede 0,367 i varme mod nuets 0,344: 2,3 øre, under
        hysteresen. Så faldt morgenen ud af strækket, som hoppede til kl. 15,
        og spærren sagde med rette «det er et nyt stræk» og lagde en blok
        mere - midt om natten, før den eksport den lige havde ladet op til.

        En frossen eksport tæller ikke. «frzexp» sælger ikke batteriet, så
        der er ingen indtægt at give afkald på - samme regel som
        ``_next_sale`` og prissætningen følger.

        Hultolerancen er den samme som i de to andre stræk: huset trækker
        videre af lageret i en enkelt halvtime uden salg, og et eksportvindue
        delt af en halv time er stadig ét vindue.
        """
        first = last = None
        gap = 0
        for minutes in range(SLOT_MINUTES, self.horizon_minutes + 1, SLOT_MINUTES):
            slot = plan.at(minutes)
            if slot is None:
                break
            # En eksporthalvtime der står på sin grænse, sælger intet - se
            # ``Plan.sells``.
            if plan.sells(slot):
                if first is None:
                    first = minutes
                last = minutes
                gap = 0
            elif first is not None:
                gap += SLOT_MINUTES
                if gap > MAX_GAP_IN_WINDOW:
                    break
        if first is None or last is None:
            return 0, 0
        return first, last - first + SLOT_MINUTES

    def _dear_stretch(
        self,
        plan: Any,
        vp_now: float,
        cop_now: Any,
        cop_later: Any,
        locked: int | None = None,
    ) -> tuple[int, int, int]:
        """Strækket der lades op imod.

        Returnerer (minutter til det begynder, længden, minutter til spærren
        regner det for dækket).

        Tre kilder, i den rækkefølge:

        1. **Ligger der en eksport forude, er det den.** Det er der pengene
           tjenes - se ``_export_stretch``.
        2. Ellers de timer hvor pumpen taber til pillefyret. *De* timer er
           strækket, og det slutter hvor de slutter.
        3. Ellers det relative: hvad der er dyrere end nu.

        Rækkefølgen mellem 1 og 2 er brugerens valg, truffet den 21.
        september: under en eksport er tabet hele salgsprisen, mens det i en
        pilletime kun er forskellen op til pillefyret. Ligger en pilletime
        *før* eksporten, bliver den ikke dækket af det her - og det er ikke
        set på anlægget endnu, fordi ingen time i horisonten når pillefyrets
        pris. Sker det, er svaret at lade strækket begynde ved den tidligste
        af de to, ikke at bytte om på rækkefølgen.

        Her stod at tilbagefaldet var ufarligt, fordi den dyreste halvtime
        er entydig når ingen rammer pilleloftet. Det holdt for toppen, men
        spærren fik ikke toppen - den fik hele det relative spænd. Og det er en
        egenskab ved **hvornår man spørger**: set fra et ladevindue er natten
        på batteri også dyrere, så spændet rakte til horisontens kant. Den 15.
        september kørte en blok på 5,6 kWh en halv time, og bagefter stod der
        «allerede ladet op» til næste formiddag.

        Så mængden regnes stadig over hele spændet, men spærren slutter med
        den første top i strækket - se ``_peak_end``. Er toppen forbi, er det
        den blokken blev lagt imod, der er forbi.
        """
        starts, span = self._export_stretch(plan)
        if span > 0:
            return starts, span, starts + span
        starts, span = self._dear_period(plan, cop_now, cop_later)
        if span > 0:
            return starts, span, starts + span
        starts, span = self._dear_window(plan, vp_now, cop_now, cop_later)
        if span <= 0:
            return 0, 0, 0
        ends = starts + span
        peak = self._peak_end(plan, starts, cop_now, cop_later, locked)
        if peak is not None and starts < peak < ends:
            ends = peak
        return starts, span, ends

    def _peak_end(
        self,
        plan: Any,
        starts: int,
        cop_now: Any,
        cop_later: Any,
        locked: int | None = None,
    ) -> int | None:
        """Minutter til den første top i strækket er forbi.

        ``locked`` er så langt priserne er endelige. Låsen må ikke hvile på en
        prognose - se ``decide``.

        Fra strækkets start og frem: toppen fortsætter så længe varmen ligger
        inden for hysteresen af det højeste den har nået, og slutter ved det
        første fald ud over den. Uden tolerancen ville to halvtimer i samme
        time, der kun skilles af vejrudsigtens COP, kunne bytte plads og flytte
        enden.

        Her stod den *dyreste* halvtime i hele horisonten som udgangspunkt.
        Ligger der to næsten lige høje toppe - en i aften og en i morgen - kan
        en COP-forskel på 0,1 i udsigten gøre den fjerne dyrest, og så rakte
        låsen hen over dalen imellem, hvor der skulle lades op igen.

        Toppen slutter også hvor prisens **begrundelse** skifter, og den del
        er der ikke af bekvemmelighed. Batteriets marginalpris er flad hele
        vejen fra det begynder at aflade til det løber tørt: hver eneste
        halvtime får den samme «købes tilbage til 1,85», fordi det er den
        samme kilowatt-time der mangler til sidst. Den 16. september lå den
        flade strækning fra kl. 21 til kl. 07 — ti timer på nøjagtig
        1,8527 kr/kWh — og aftenens eksport til 1,80 lå fem øre under. Uden
        bruddet fandt prisfaldet aldrig sted: hele plateauet ligger inden for
        hysteresen, låsen rakte til kl. 07:30, og én blok om formiddagen
        brændte hele natten. En eksport og et genkøb er to forskellige
        begivenheder, og de skal ikke lægges sammen til én top, selv om de
        tilfældigvis koster det samme. (Siden 0.108.0 findes «købes tilbage»
        ikke længere - batteriet prissættes af sin værdi - men bruddet på
        begrundelsen gælder stadig mellem eksport, net og batteri.)

        **Men kun når de tilfældigvis koster det samme.** Her brød
        begrundelsen toppen uanset hvad der lå bagved, og det kostede den
        17. september. Kl. 09:30 stod strækket fra kl. 16, hvor hold charge
        gør halvtimen til «net» til 1,07, og fra kl. 17 værdisætter den
        kommende eksport batteriet til «eksport». Det er et spring på 21 øre
        strøm *opad* - og alligevel sluttede toppen kl. 17, før aftenen
        begyndte. Låsen regnede blokken for brugt kl. 17, og overskriften
        udnævnte kl. 16:00 til den dyreste time på en dag hvor eksporten
        begynder kl. 19 og toppen ligger kl. 20 til 1,42.

        Skiftet afslutter derfor kun toppen når der ikke ligger noget
        dyrere forude: er der stadig en halvtime der stikker mere end
        hysteresen op over det højeste vi har nået, er det én stigende top,
        og den er ikke nået endnu. Det er den samme sondring som før, bare
        stillet som et spørgsmål til priserne i stedet for til ordene.

        Ligger resten af horisonten på et plateau inden for hysteresen,
        rækker toppen til kanten. Det er ufarligt: inden for plateauet er der
        intet at hente ved at lade op igen, og en dal bagved afslutter det.
        """
        # Første gennemløb: halvtimerne frem til det første rigtige prisfald.
        # Begrundelsen holdes udenfor her, for at spørge om den skal bryde,
        # skal man kunne se hvad der ligger bagved skiftet.
        rows: list[tuple[int, float, str]] = []
        top: float | None = None
        limit = (
            self.horizon_minutes
            if locked is None
            else min(self.horizon_minutes, locked)
        )
        for minutes in range(starts, limit + 1, SLOT_MINUTES):
            price = plan.marginal(minutes)
            if price is None:
                break
            heat = self.cheapest_heat(
                price.kr_per_kwh, self._cop_for(minutes, cop_now, cop_later)
            )
            if top is not None and heat < top - self.hysteresis:
                break
            top = heat if top is None else max(top, heat)
            rows.append((minutes, heat, price.reason))

        # Andet gennemløb: det er her begrundelsen får lov at afslutte
        # toppen - men kun hvis resten ikke stiger over den.
        top = None
        last: int | None = None
        reason: str | None = None
        for index, (minutes, heat, why) in enumerate(rows):
            if (
                reason is not None
                and why != reason
                and top is not None
                and max(h for _, h, _ in rows[index:]) <= top + self.hysteresis
            ):
                break
            top = heat if top is None else max(top, heat)
            reason = why
            last = minutes
        return None if last is None else last + SLOT_MINUTES

    def _stretch_top(
        self,
        plan: Any,
        starts: int,
        ends: int,
        cop_now: Any,
        cop_later: Any,
    ) -> tuple[int, float] | None:
        """Den dyreste halvtime *inde i strækket*, og hvad varmen koster der.

        Her stod den dyreste halvtime i hele horisonten, og det er et andet
        spørgsmål. Blokken lægges mod ét stræk; overskriften skal pege på det
        stræk, ikke på en halvtime et andet sted i døgnet.

        Den 16. september kl. 11:47 stod der «0,77 kr at hente mod kl. 07:00»
        mens anlægget lagde varme op til aftenen kl. 19. De to halvtimer
        kostede det samme i strøm - 1,8527, plateauet fra ``_peak_end`` - og
        kl. 07 vandt med 0,0008 kr/kWh, fordi vejrudsigten lover 13,4 grader i
        morgen tidlig mod 15,5 i aften. Overskriften blev altså valgt af to
        graders udsigt og ikke af en eneste pris.

        Toppen er altså den dyreste halvtime, og ties brydes tilbage så længe
        **elprisen er den samme**. Kun dér er der ingenting at vælge imellem:
        marginalprisen står stille, og det eneste der skiller halvtimerne, er
        vejrudsigtens COP. Så er den første af dem det brugbare svar, for det
        er det tidspunkt opladningen skal nå.

        Her stod hysteresen som snit i stedet, og den er for løs. Kl. 12:35
        samme dag gik strækket fra kl. 15, hvor eksporten er 1,6244, op til
        kl. 19, hvor den er 1,8049. De 18 øre strøm er ved COP 4,4 kun 4 øre i
        varme - lige under hysteresen på 5 - og så rakte reglen hen over
        springet og udnævnte kl. 15 til toppen. Et prisspring på 18 øre er
        ikke to tal man ikke kan skelne; det er netop det der gør kl. 19 til
        aftenens dyre time.
        """
        rows: list[tuple[int, float, float]] = []
        top: int | None = None
        for minutes in range(starts, ends, SLOT_MINUTES):
            price = plan.marginal(minutes)
            if price is None:
                break
            heat = self.cheapest_heat(
                price.kr_per_kwh, self._cop_for(minutes, cop_now, cop_later)
            )
            rows.append((minutes, price.kr_per_kwh, heat))
            if top is None or heat > rows[top][2]:
                top = len(rows) - 1
        if top is None:
            return None
        # Tilbage gennem plateauet, ikke gennem hele strækket: det er den
        # sammenhængende række halvtimer med toppens egen elpris.
        first = top
        while first > 0 and abs(rows[first - 1][1] - rows[top][1]) < PRICE_EPSILON:
            first -= 1
        return rows[first][0], rows[first][2]

    # ------------------------------------------------------------ fremskrivning

    def project(
        self,
        plan: Any,
        cop_now: float | None,
        cop_later: Any = None,
        target_minutes: int | None = None,
        grid: Any = None,
        charge_window: tuple[int, int] | None = None,
        current_source: str | None = None,
        outdoor_at: Any = None,
    ) -> list[Projection]:
        """Halvtime for halvtime: pris, varmepris og hvilken kilde der vinder.

        COP fremad kommer fra ``cop_later`` og falder tilbage på den vi har
        nu, når der ingen udsigt er. ``outdoor_at`` er temperaturen bag samme
        tal; den vises kun og indgår ikke i valget af kilde.

        Hysteresen følger rækkerne: et tæt løb afgøres af rækken før, og
        første række af ``current_source``, den kilde der står nu.
        """
        if plan is None:
            return []

        rows: list[Projection] = []
        source = current_source
        for minutes in range(0, self.horizon_minutes + 1, SLOT_MINUTES):
            # Måleren gælder kun nu-timen; marginal() ser selv bort fra den
            # for alt andet, men vi sender den kun hvor den hører hjemme.
            price = plan.marginal(minutes, grid=grid if minutes == 0 else None)
            if price is None:
                break
            slot = plan.at(minutes)
            cop = cop_now if minutes == 0 else self._cop_for(minutes, cop_now, cop_later)
            heat = self.heat_price(price.kr_per_kwh, cop)
            source, note = source_now(
                heat, self.pellet_price, self.hysteresis, current=source
            )
            rows.append(
                Projection(
                    minutes=minutes,
                    electricity=price.kr_per_kwh,
                    reason=price.reason,
                    power=price.source,
                    import_price=slot.import_price if slot else None,
                    export_price=slot.export_price if slot else None,
                    heat_price=heat,
                    outdoor_temp=outdoor_at(minutes) if outdoor_at else None,
                    state=slot.state if slot else "",
                    soc_percent=slot.soc_percent if slot else None,
                    source=source,
                    note=note,
                    target=target_minutes is not None and minutes == target_minutes,
                )
            )
        return self._mark_charging(rows, charge_window)

    def _mark_charging(
        self,
        rows: list[Projection],
        charge_window: tuple[int, int] | None,
    ) -> list[Projection]:
        """Sæt «lad op» på blokkens egne halvtimer.

        Her stod et gæt: de N billigste halvtimer inden toppen, rekonstrueret
        af mængden og pumpens ydelse. Nu findes den rigtige liste — blokken
        er lagt, og den her tegner den. Samme tekst, men det er ikke længere
        en hensigt der genskabes, det er den plan der faktisk køres.
        """
        if not rows or charge_window is None:
            return rows
        starts, ends = charge_window
        if ends <= starts:
            return rows
        return [
            replace(row, charging=True)
            if starts - SLOT_MINUTES < row.minutes < ends
            else row
            for row in rows
        ]


def _with(decision: Decision, **changes: Any) -> Decision:
    from dataclasses import replace

    return replace(decision, **changes)
