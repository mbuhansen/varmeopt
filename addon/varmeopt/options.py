"""Add-on-indstillinger.

Home Assistant skriver brugerens valg til ``/data/options.json`` efter skemaet
i ``config.yaml``. Uden for add-on'en (lokal udvikling, test) falder vi tilbage
på miljøvariabler og defaults, så koden kan køres uden en HA-instans.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_OPTIONS_PATH = Path("/data/options.json")

_DEFAULTS: dict[str, object] = {
    "log_level": "info",
    "cycle_seconds": 60,
    # UVR'ens beregnede setpunkt, ikke en måling: det er kurven anlægget
    # styrer efter, og den akse COP-tabellen er indekseret på.
    "entity_flow_temp": "sensor.node_1_analog_logging_13",
    # Centralvarmens fremløb ud mod huset. Den sidder *efter* tankene og måler
    # altså forbrugssiden, ikke hvad varmepumpen laver — og den er derfor ikke
    # en akse COP kan indekseres på.
    #
    # Afvigelsen fra setpunktet er heller ikke en diagnose så længe
    # vejrkompenseringsventilen efter tankene er sat ud af spil: så *er*
    # fremløbet tanktoppen, og forskellen er ventilens manglende blanding,
    # ikke et anlæg der ikke kan følge med.
    "entity_flow_measured": "sensor.node_1_dl_bus_1",
    # Varmepumpens egne følere. BT12 er kondensatorafgangen — den fysisk
    # rigtige temperatur for COP, målt før hydraulikken blander noget — og
    # BT12 minus BT3 er løftet over kondensatoren, altså hvor hårdt den kører.
    "entity_hp_flow": "sensor.nibe_eb101_ep14_bt12_condensor_out",
    "entity_hp_return": "sensor.nibe_eb101_ep14_bt3_return_temp",
    # Varmepumpens to egne tal: hvad den bruger, og hvad den laver.
    #
    # Ydelsen blev før *udledt* som elforbrug gange målt COP. Det virkede, men
    # det bandt hele energiregnskabet til COP-føleren: manglede den, manglede
    # varmepumpens bidrag, og så kunne lagerbalancen ikke måle husets forbrug.
    # Måles ydelsen direkte, er den udledning ikke nødvendig — og de to tal
    # tilsammen giver en COP vi kan holde føleren op imod.
    "entity_hp_power": "sensor.node_1_input_15",
    "entity_hp_heat": "sensor.node_1_analog_logging_24",
    # Husets forbrug: retur og flow hører til fremløbet ovenfor, alle tre
    # efter tankene.
    "entity_ch_return": "sensor.node_1_dl_bus_2",
    "entity_ch_flow_rate": "sensor.node_1_dl_bus_3",
    # Flowmålerens bund. Under den kan den vise nul selv om der løber
    # vand, så en aflæsning derunder siger "højst så meget" og ikke
    # "så meget" - og behovet er dermed ukendt, ikke nul.
    "ch_flow_meter_floor": 100.0,
    # Rummet hvor tankene står. Ståtabet følger forskellen til det her,
    # ikke til en antaget kældertemperatur.
    "entity_room_temp": "sensor.sadelrum_temperature",
    # De øvrige kilder ind i lageret. Solvarmen er gratis varme, og den skal
    # kunne skelnes fra den købte.
    #
    # Bemærk at solvarmeproduktionen er *modelleret*, ikke målt: en flowkurve
    # i UVR'en der følger pumpens PWM-signal og et analogt flow. Der er ingen
    # digital flowmåler, så tallet er mindre sikkert end husets forbrug.
    "entity_solar_power": "sensor.solvarme_produktion",
    "entity_element_power": "sensor.my_pv_ac_thor_9s_effekt",
    "entity_boiler_power": "sensor.nbe_boiler_49812_power_kw",
    # Pillefyrets kg i dag, nulstilles ved midnat. Det regnes om til den
    # strøm varmepumpen ville have brugt, så Predbat ikke lærer en pilledag
    # som et hus der bruger mindre strøm - se pelletload.py.
    "entity_pellet_kg_today": "sensor.nbe_boiler_49812_consumption_daily",
    # Predbats plan, læst direkte fra HA. Vi bruger raw.rows, den
    # strukturerede udgave - ikke HTML-tabellen, som ville være skrøbelig.
    # Home Assistants egen vejrudsigt. Med den får hver time i planen sin
    # egen COP i stedet for at arve den vi har nu.
    "entity_weather": "weather.hjem",
    "forecast_refresh_minutes": 30,
    "entity_predbat_plan": "predbat.plan_html",
    # Predbats nuværende tilstand. Planens rækker bruger samme ordforråd
    # pr. halvtime, så den her er den eneste måde at se hvad anlæggets
    # egen Predbat faktisk skriver - uden at gætte på dokumentationen.
    "entity_predbat_status": "predbat.status",
    # Er morgendagens elpriser endelige? Nord Pools dag-i-morgen
    # offentliggøres omkring kl. 13; indtil da er resten af horisonten en
    # prognose. Sensoren står «Available» når de er låst.
    #
    # Tom som standard, og det er med vilje: uden den regnes alt for låst,
    # altså opførslen fra før 0.74.0. Et anlæg uden sensoren må ikke holde
    # op med at lade op.
    "entity_prices_locked": "",
    # Grænsen Predbat lige nu har skrevet til inverteren: den ladetilstand
    # der lades op til, eller - under hold charge - den der må aflades ned
    # til. Uden den ser et hold ud som en total låsning, og de point ned til
    # gulvet ville blive købt fra nettet selv om de står i batteriet.
    "entity_predbat_charge_limit": "predbat.best_charge_limit",
    # Hvor langt Predbat sælger ned til, pr. tidspunkt i ``results``. 100
    # betyder at der ikke sælges. Det er gulvet for et salg: energi under
    # den bliver aldrig solgt, og så er salget ikke et alternativ til at
    # bruge den.
    "entity_predbat_export_limit": "predbat.best_export_limit",
    # Predbats egen værdi af en kilowatt-time på batteriet, i øre, som
    # attributten ``value_per_kwh_now``. Det er den batteriets strøm prissættes
    # med, når der ikke ligger et salg forude - se ``Plan.battery_value``.
    "entity_predbat_battery_value": "predbat.soc_kw_best",
    # Hvor planen og priserne kommer fra: «predbat» eller «energy_pilot».
    # Energy-pilots plan læses af ``entity_energy_pilot``. Den anden kilde
    # regnes alligevel, når den kan læses, og vises ved siden af - så de
    # to kan sammenlignes før der skiftes.
    "plan_source": "predbat",
    # Energy-pilots egen sensor. Planen står i attributten ``plan``, én
    # række pr. time. Tom betyder at Energy-pilot ikke læses.
    "entity_energy_pilot": "sensor.energipilot",
    # Batteriets målte ladetilstand i procent. Energy-pilots rækker kender
    # kun ladetilstanden *efter* hver time, så halvtimen vi står i, får den
    # her - se ``Plan.from_energy_pilot``. Predbats plan bruger den ikke.
    "entity_battery_soc": "sensor.hostname_scb_5313dd_battery_soc",
    # Hvornår batteriet er tomt. Det er anlæggets eget nulpunkt og ikke
    # Predbats reserve: reserven på 12-15 % er energi der er gemt til
    # uplanlagt forbrug, og en varmepumpe der starter, er uplanlagt forbrug.
    # Predbat vil bare ikke *sælge* den.
    "battery_empty_percent": 5.0,
    # Er planen ældre end det her, er priserne fra et andet tidspunkt.
    # Så hellere ingen plan end en gammel: uden plan er der ingen pris,
    # og uden pris nægter vagten at styre.
    "plan_max_age_minutes": 60,
    # Anlæggets fire elektriske målinger, og deres fortegn:
    #   batteriet   positiv når det aflader
    #   nettet      negativ når der sælges, positiv når der købes
    #   solcellerne jævnstrøm ind fra panelerne, aldrig under nul
    #   inverteren  vekselstrøm ud - sol plus batteri - negativ ved ladning
    # De to sidste afgør ingen pris. De er der for at balancen kan
    # efterprøves, og for at begrundelsen kan sige at solen dækker huset.
    "entity_battery_power": "sensor.hostname_scb_5313dd_battery_power",
    "entity_grid_power": "sensor.hostname_scb_5313dd_grid_power",
    "entity_pv_power": "sensor.hostname_scb_5313dd_sum_power_of_all_pv_dc_inputs",
    "entity_inverter_ac": "sensor.hostname_scb_5313dd_ac_power",
    # Tabene ind i og ud af batteriet, læst af Predbats egne indstillinger.
    # De står dermed ét sted: ændrer man dem i Predbat, følger
    # genanskaffelsesprisen med. Svarer de ikke, gælder prices.py's egne tal.
    "entity_inverter_loss": "input_number.predbat_inverter_loss",
    "entity_battery_loss": "input_number.predbat_battery_loss",
    "entity_battery_loss_discharge": "input_number.predbat_battery_loss_discharge",
    # Døgntæller for solvarmen, og Solcasts prognose for solcellerne. De to
    # kalibrerer hinanden: solfangerne og cellerne ser samme sol.
    "entity_solar_today": "sensor.solvarme_produktion_idag",
    "entity_solcast_remaining": "sensor.solcast_pv_forecast_forecast_remaining_today",
    "entity_solcast_tomorrow": "sensor.solcast_pv_forecast_forecast_tomorrow",
    # Anlæggets geometri. Solfangerne står stejlere end cellerne, og
    # forholdet mellem dem svinger derfor med en faktor 2,5 hen over året -
    # det regnes, det læres ikke.
    "latitude": 55.4,
    "solar_thermal_tilt": 45,
    "solar_thermal_azimuth": 0,
    "pv_a_kwp": 6.4,
    "pv_a_tilt": 20,
    "pv_a_azimuth": 0,
    "pv_b_kwp": 4.0,
    "pv_b_tilt": 15,
    "pv_b_azimuth": 90,
    # Startværdi for skalafaktoren, kalibreret på 24. august 2026: PV 60,9
    # kWh mod 29 kWh solvarme. Modellen retter den selv når den har set et
    # helt døgn.
    # Nul betyder "regn startværdien ud af kalibreringsdagen med den
    # geometri der gælder nu". Et fast tal her holder kun så længe
    # geometrien er uændret - se solar.seed_scale.
    "solar_scale": 0,
    # UVR'en har en minimums gangtid på varmepumpen. Er der mindre plads end
    # ét sådant træk fylder, er svaret "lad være" - ikke "lad lidt".
    # Kortcykling slider og koster virkningsgrad ved hver opstart.
    "hp_min_runtime_minutes": 15,
    "hp_charge_kw": 16.0,
    # At køre varmepumpen koster noget ud over strømmen. Tallet kommer
    # fra den ukoblede v4-node i Node-RED, hvor det var en konstant - her
    # er det en indstilling, så det kan efterprøves mod virkeligheden.
    "hp_wear_kr_per_kwh": 0.15,
    # Hvor langt frem det giver mening at gemme varme. Et døgn dækker altid
    # næste aften, uanset hvornår på dagen der spørges - se
    # DEFAULT_HORIZON_MINUTES for hvorfor de 12 timer ikke rakte.
    "planner_horizon_hours": 24,
    # Fremløbstemperaturen en blokopladning kører ved. Den er højere end
    # rumvarmens setpunkt, og det er med vilje: varmen skal bagefter også
    # kunne lave et bad.
    #
    # Ikke det samme som ``dhw_setpoint``, selv om de ligner hinanden. Den er
    # det setpunkt *beholderen kalder med*, og den bruges af curve.py til at
    # kende et varmtvandskald fra en rumvarmemåling. Her står hvad
    # opladningen sigter efter - to spørgsmål, to indstillinger. De stod
    # som ét i et døgn, og så blev COP'en slået op tre grader for lavt.
    "hp_charge_temp": 56,
    # Hvor meget over UVR'ens setpunkt varmepumpen kører - et bevidst valg
    # på pumpen, så den passer med systemets andre følere. Gælder alle
    # setpunkter, også varmt vand. COP-tabellen er lært på BT12, så det er
    # setpunktet plus det her den slås op ved.
    "hp_flow_offset": 1.5,
    # Klokkeslættet lageret skal være fyldt til. Det er en frist på uret
    # og ikke et prisargument: der bades om aftenen, og huset kører på
    # restvarmen natten igennem. Prisrækken kender hverken badetiden eller
    # at UVR'en starter varmepumpen selv når tankene er kolde - den ser kun
    # at aftenen er dyrere end nu, og den slutning kan være for svag til at
    # handle på i tide.
    #
    # Om vinteren passer den sig selv: er natten den billige tid, er
    # tankene alligevel tømt når den kommer, og så lades der dér.
    #
    # Et tal uden for døgnet slår fristen fra - så er det prisen alene
    # der bestemmer hvornår opladningen skal være færdig.
    "store_full_by_hour": 17,
    # Varmtvandsbeholderen er sit eget lager ved siden af buffertankene.
    "entity_vvb_top": "sensor.node_1_input_7",
    "entity_vvb_bottom": "sensor.node_1_input_8",
    # Tænder varmepumpen for brugsvandet? En kendsgerning, i modsætning
    # til at gætte det ud af at setpunktet ligger på 56. Sammen med
    # spaets egen kan de to også skelnes fra hinanden.
    "entity_dhw_active": "binary_sensor.node_1_output_7",
    # Spabadet kalder med samme setpunkt som brugsvandet, så dets tilstand
    # forklarer hvorfor varmekurven pludselig springer til 56 °C.
    "entity_spa_temp": "sensor.tub_temperature",
    "entity_spa_target": "sensor.target_tub_temp",
    "entity_spa_heater": "binary_sensor.heater",
    # Beholderens rumfang kendes ikke. Nul betyder "regn ikke energi på den" —
    # to temperaturer er mere ærligt end en kWh-værdi bygget på et gæt.
    "vvb_liters": 0,
    # Hvad beholderen og spaen trækker ud af buffertankene mens de varmer.
    #
    # De to tapper de samme tanke som huset, og en energibalance kan ikke se
    # forskel på et bad og en radiator. Uden et bud på deres træk må de
    # minutter kasseres helt - og spaen kører fem timer hver dag, så det er
    # en stor del af døgnet at være blind i. Tallene er anlæggets ejers
    # skøn, og et vindue der bruger dem, mærkes som modelleret og lærer
    # ikke ind i forbrugskurven.
    #
    # Beholderen svinger med hvor kold den er: koldest tager den mest.
    "spa_kw": 3.5,
    "vvb_kw_cold": 8.0,
    "vvb_kw_hot": 3.0,
    # Under den her temperatur kan lageret ikke lade beholderen, og så må
    # varmepumpen gøre det - også hvis strømmen er dyr netop da. Det er den
    # temperatur beholderen lades med. At pumpen først kobler ind når toppen
    # er under 53, er UVR'ens hysterese og ikke en anden grænse.
    #
    # Ikke det samme som ``tank_cascade_temp``, selv om de to tilfældigvis
    # står på samme tal i dag: kaskaden styrer *ladningens* rækkefølge
    # mellem de to tanke, det her er hvad lageret kan *levere*. To
    # spørgsmål, to indstillinger.
    "dhw_usable_temp": 55.0,
    # Returen fra varmtvandsbeholderens spiral. Et lag på mindst
    # ``dhw_usable_temp`` kan give beholderen sin varme helt ned hertil -
    # ikke kun det der ligger over de 55. Se ``Buffer.hot_water_kwh``.
    "dhw_return_temp": 44.0,
    "entity_cop_measured": "sensor.node_1_analog_logging_12",
    # Udetemperaturen. Den er ikke til pynt: uden den kan hverken varmekurven
    # eller COP-tabellen slå op, og cyklussen springer over. Den kom før fra
    # Node-REDs flow-context som bagstopper; den vej findes ikke mere, så den
    # her *skal* være sat.
    #
    # Nibes egen BT1, midlet. Middelværdien er med vilje: den rå føler
    # svinger med solen på væggen, og tabellen er indekseret på hele grader.
    "entity_outdoor_temp": "sensor.nibe_bt1_average",
    # Kalder varmtvandsbeholderen eller spabadet, overstyres varmekurven med
    # dette setpunkt. De målinger hører ikke til i kurven.
    "dhw_setpoint": 56,
    # Tre dybdefølere pr. tank plus én på hvert afgangsrør. Rækkefølgen top /
    # midt / bund bærer betydning: lagdelingen kan ikke regnes uden at vide
    # hvilken føler der sidder hvor.
    "entity_tank_a_top": "sensor.node_1_input_4",
    "entity_tank_a_mid": "sensor.node_1_input_5",
    "entity_tank_a_bottom": "sensor.node_1_input_6",
    "entity_tank_a_outlet": "sensor.node_1_input_9",
    "entity_tank_b_top": "sensor.my_pv_ac_thor_9s_temperature_1",
    "entity_tank_b_mid": "sensor.my_pv_ac_thor_9s_temperature_2",
    "entity_tank_b_bottom": "sensor.my_pv_ac_thor_9s_temperature_3",
    "entity_tank_b_outlet": "sensor.node_1_input_10",
    "tank_liters": 1000,
    # Under referencen er varmen ikke til nogen nytte — radiatorkredsen kører
    # på godt 31 °C fremløb. Loftet er hvad varmepumpen realistisk når.
    "tank_reference_temp": 30,
    "tank_max_temp": 60,
    # Solvarmen og ACthors elpatroner kan begge nå 90 grader, langt over
    # varmepumpens rækkevidde. Det er anlæggets fysiske top, ikke
    # varmepumpens.
    "tank_peak_temp": 90,
    # Afspærringsventilen til tank 2 åbner når tank 1 er over det her på
    # topføleren. Indtil da er tankene *ment* at stå skævt: solvarmen lader
    # fra bunden af tank 1, og ved kun at varme de første 500 L når lageret
    # hurtigere en brugbar temperatur. Nul slår kaskaden fra.
    "tank_cascade_temp": 55,
    # Pillefyret stopper når tank A's midterste føler når det her - top og
    # midt, to tredjedele af tanken, er så fyldt. Prognosen til Predbat regner
    # med det lager en brænding efterlader (ejeren den 28. november).
    "pellet_stop_temp": 65,
    # Hent nyeste kode fra master ved opstart. Slået fra som udgangspunkt:
    # det kører kode fra internettet uden et menneske imellem.
    # Pillefyret. Brændværdi og virkningsgrad som Node-RED regner med.
    "pellet_price_per_kg": 2.88,
    "pellet_kwh_per_kg": 4.8,
    "pellet_efficiency": 0.85,
    # Et tillæg pr. kWh pillevarme ud over brændslet: aske der skal tømmes,
    # sække der skal bæres, slid på sneglen og tænding. Varmepumpen har sit
    # eget i hp_wear_kr_per_kwh; uden et modstykke her skiftede anlægget til
    # pillefyret lidt for tidligt.
    "pellet_wear_kr_per_kwh": 0.05,
    # Hysterese på kildevalget, så den ikke vipper frem og tilbage på
    # nogle ører. Samme værdi som Node-RED bruger.
    "source_hysteresis": 0.05,
    # Styring. Slået fra: add-on'en udstiller sin beslutning og et flag,
    # og Node-RED følger den kun når flaget siger ja. Så er der ét sted
    # der styrer, og det sted kan altid sige nej til os.
    "control_enabled": False,
    # Mindste tid en kilde skal stå, før den må skifte igen. Gælder
    # også selve beslutnings-entiteten, ikke kun styringen.
    "control_min_dwell_minutes": 15,
    # Hvor længe en ny kilde skal holde, før den overhovedet tæller.
    # Hviletiden alene gør et ét-minuts udsving *værre*: er den udløbet,
    # binder vagten sig til fejlen og holder den et kvarter.
    "control_confirm_minutes": 3,
    # Og hvor mange Predbat-beregninger den skal have holdt på. Prisen skifter
    # i Predbats takt, cirka hvert femte minut: den 16. oktober tændte en plan
    # der kun stod i fire minutter, pillefyret.
    "control_confirm_plans": 2,
    # Efter opstart: lad tabellerne komme på plads før der styres.
    "control_warmup_minutes": 5,
    # Hvor mange Predbat-beregninger et ønske om at lade skal holde på, før
    # det bliver til en blok. Add-on'en regner hvert minut, Predbat cirka hvert
    # femte; to betyder at ønsket skal overleve én ny beregning. Den 23.
    # september bandt ét minuts prisskift en blok på 24,5 kWh.
    "charge_confirm_plans": 2,
    # Det mindste en opladning skal spare i kroner, før kompressoren startes
    # for den. Den 18. oktober lovede en blok på 3,6 kWh 0,25 kr, og opstarten
    # kostede mere varme end den hentede. 0 slår gulvet fra.
    "charge_min_saving_kr": 1.0,
    # Det samme gulv for den lave opladning - lageret ladet ved varmekurvens
    # fremløb. Den er ikke en ekstra start, men en start UVR'en ellers ville
    # have lavet senere, så opstartstabet bag ``charge_min_saving_kr`` gælder
    # ikke på samme måde. Står på det samme indtil brugeren vælger andet.
    "low_charge_min_saving_kr": 1.0,
    # Hvor længe varmepumpen skal have kørt, før dens COP læres. De første
    # minutter efter en start fejer fremløbet fra ~41 til ~57 grader, og hver
    # måling lander i en ny celle med en COP der ikke har sat sig - den 20.
    # september blev en ny celle F53 sået med 1,92. Brugerens erfaring: COP'en
    # kan først regnes med ti minutter efter start.
    "cop_learn_warmup_minutes": 10,
    "auto_update": False,
    # Behovets faktor - se demandfix.py. Samler data fra første dag og virker
    # først når der er nok; den kan slås fra her.
    "demand_correction_enabled": True,
    # Radiatorernes ventiler og rum til logbogen - se radiator.py. Pr. rum: termostaten der
    # kender mål og temperatur, og rummets ventiler, adskilt med «;».
    # Danfoss Ally-ventilerne, med setpunkter fra RoomMind. Ally-navnene
    # «Kontor» og «Værelse» er byttet om i forhold til områderne; parringen
    # her følger området. Gangen styres ikke af RoomMind, så dens egen
    # termostat bruges. Badeværelset har gulvvarme og er ikke med.
    "radiator_rooms": (
        "climate.roommind_stue=sensor.stue_valve_opening,sensor.stue_valve_opening_2;"
        "climate.roommind_spisestue=sensor.spisestue_valve_opening;"
        "climate.roommind_kokken=sensor.kokken_valve_opening;"
        "climate.roommind_kontor=sensor.magnus_vaerelse_valve_opening;"
        "climate.roommind_magnus_vaerelse=sensor.kontor_valve_opening;"
        "climate.roommind_sovevaerelse=sensor.sovevaerelse_valve_opening;"
        "climate.gang=sensor.gang_valve_opening"
    ),
}


def _as_bool(value: object) -> bool:
    """HA giver en rigtig bool; en miljøvariabel giver strengen "false"."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "ja")


PLAN_SOURCES = ("predbat", "energy_pilot")


def _plan_source(value: object) -> str:
    """Planens kilde. Et ord vi ikke kender, er Predbat - som før."""
    word = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if word in ("energypilot", "energipilot"):
        word = "energy_pilot"
    return word if word in PLAN_SOURCES else "predbat"


@dataclass(frozen=True)
class Options:
    log_level: str
    cycle_seconds: int
    entity_flow_temp: str
    entity_flow_measured: str
    entity_hp_flow: str
    entity_hp_return: str
    entity_hp_power: str
    entity_hp_heat: str
    entity_ch_return: str
    entity_ch_flow_rate: str
    ch_flow_meter_floor: float
    entity_room_temp: str
    entity_solar_power: str
    entity_element_power: str
    entity_boiler_power: str
    entity_pellet_kg_today: str
    entity_weather: str
    forecast_refresh_minutes: float
    entity_predbat_plan: str
    entity_predbat_status: str
    entity_prices_locked: str
    entity_predbat_charge_limit: str
    entity_predbat_export_limit: str
    entity_predbat_battery_value: str
    plan_source: str
    entity_energy_pilot: str
    entity_battery_soc: str
    battery_empty_percent: float
    plan_max_age_minutes: float
    entity_battery_power: str
    entity_grid_power: str
    entity_pv_power: str
    entity_inverter_ac: str
    entity_inverter_loss: str
    entity_battery_loss: str
    entity_battery_loss_discharge: str
    entity_solar_today: str
    entity_solcast_remaining: str
    entity_solcast_tomorrow: str
    latitude: float
    solar_thermal_tilt: float
    solar_thermal_azimuth: float
    pv_a_kwp: float
    pv_a_tilt: float
    pv_a_azimuth: float
    pv_b_kwp: float
    pv_b_tilt: float
    pv_b_azimuth: float
    solar_scale: float
    hp_min_runtime_minutes: float
    hp_charge_kw: float
    hp_wear_kr_per_kwh: float
    planner_horizon_hours: float
    hp_charge_temp: float
    hp_flow_offset: float
    store_full_by_hour: float
    pellet_price_per_kg: float
    pellet_kwh_per_kg: float
    pellet_efficiency: float
    pellet_wear_kr_per_kwh: float
    source_hysteresis: float

    @property
    def pellet_kwh_price(self) -> float:
        """Pillevarme i kr pr. kWh leveret varme, tillægget medregnet.

        Ved en umulig konfiguration falder vi tilbage på standardværdierne
        og siger det højt. Der stod 0,0, og gratis pillevarme vinder hver
        eneste sammenligning: anlægget ville stå og fyre med træpiller
        døgnet rundt, tavst, fordi nogen havde skrevet et nul i et felt.
        """
        if self.pellet_kwh_per_kg <= 0 or self.pellet_efficiency <= 0:
            log.error(
                "brændværdi %.3g kWh/kg og virkningsgrad %.3g giver ingen "
                "meningsfuld pillepris - bruger standardværdierne i stedet",
                self.pellet_kwh_per_kg,
                self.pellet_efficiency,
            )
            return (
                float(_DEFAULTS["pellet_price_per_kg"])
                / float(_DEFAULTS["pellet_kwh_per_kg"])
                / float(_DEFAULTS["pellet_efficiency"])
                + self.pellet_wear_kr_per_kwh
            )
        return (
            (self.pellet_price_per_kg / self.pellet_kwh_per_kg) / self.pellet_efficiency
            + self.pellet_wear_kr_per_kwh
        )

    @property
    def min_charge_kwh(self) -> float:
        """Mindste opladning der er værd at starte for.

        Ét minimumstræk. Er der mindre plads end det, fylder varmepumpen det
        og slukker igen — og en start der straks efterfølges af et stop er
        slid uden udbytte.
        """
        return self.hp_charge_kw * self.hp_min_runtime_minutes / 60
    entity_vvb_top: str
    entity_vvb_bottom: str
    entity_dhw_active: str
    entity_spa_temp: str
    entity_spa_target: str
    entity_spa_heater: str
    vvb_liters: int
    spa_kw: float
    vvb_kw_cold: float
    vvb_kw_hot: float
    dhw_usable_temp: float
    dhw_return_temp: float
    entity_cop_measured: str
    entity_outdoor_temp: str
    dhw_setpoint: float
    entity_tank_a_top: str
    entity_tank_a_mid: str
    entity_tank_a_bottom: str
    entity_tank_a_outlet: str
    entity_tank_b_top: str
    entity_tank_b_mid: str
    entity_tank_b_bottom: str
    entity_tank_b_outlet: str
    auto_update: bool
    demand_correction_enabled: bool
    radiator_rooms: str
    control_enabled: bool
    control_min_dwell_minutes: float
    control_confirm_minutes: float
    control_confirm_plans: int
    control_warmup_minutes: float
    charge_confirm_plans: int
    charge_min_saving_kr: float
    low_charge_min_saving_kr: float
    cop_learn_warmup_minutes: float
    tank_liters: int
    tank_reference_temp: float
    tank_max_temp: float
    tank_peak_temp: float
    tank_cascade_temp: float
    pellet_stop_temp: float

    @property
    def tanks(self) -> tuple[tuple[str, str, str, str, str], ...]:
        """Pr. tank: navn, top, midt, bund, afgang."""
        return (
            (
                "A",
                self.entity_tank_a_top,
                self.entity_tank_a_mid,
                self.entity_tank_a_bottom,
                self.entity_tank_a_outlet,
            ),
            (
                "B",
                self.entity_tank_b_top,
                self.entity_tank_b_mid,
                self.entity_tank_b_bottom,
                self.entity_tank_b_outlet,
            ),
        )

    @property
    def geometry(self) -> Any:
        """Solfangerens flade mod solcellernes, som ``solar.Geometry``."""
        from .solar import Geometry, Plane

        return Geometry(
            latitude=self.latitude,
            thermal=Plane(self.solar_thermal_tilt, self.solar_thermal_azimuth),
            pv=(
                Plane(self.pv_a_tilt, self.pv_a_azimuth, self.pv_a_kwp),
                Plane(self.pv_b_tilt, self.pv_b_azimuth, self.pv_b_kwp),
            ),
        )

    @classmethod
    def load(cls, path: Path | None = None) -> Options:
        values = dict(_DEFAULTS)

        source = path or DEFAULT_OPTIONS_PATH
        if source.exists():
            try:
                values.update(json.loads(source.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                # En ulæselig optionsfil må ikke forhindre add-on'en i at
                # starte — så kører den bare på defaults og siger det i loggen.
                pass

        for key in _DEFAULTS:
            env = os.environ.get("VARMEOPT_" + key.upper())
            if env is not None:
                values[key] = env

        return cls(
            log_level=str(values["log_level"]),
            cycle_seconds=int(values["cycle_seconds"]),
            charge_confirm_plans=int(values["charge_confirm_plans"]),
            charge_min_saving_kr=float(values["charge_min_saving_kr"]),
            low_charge_min_saving_kr=float(values["low_charge_min_saving_kr"]),
            control_confirm_plans=int(values["control_confirm_plans"]),
            auto_update=_as_bool(values["auto_update"]),
            demand_correction_enabled=_as_bool(values["demand_correction_enabled"]),
            radiator_rooms=str(values["radiator_rooms"] or ""),
            plan_source=_plan_source(values["plan_source"]),
            control_enabled=_as_bool(values["control_enabled"]),
            dhw_setpoint=float(values["dhw_setpoint"]),
            tank_liters=int(values["tank_liters"]),
            vvb_liters=int(values["vvb_liters"]),
            tank_reference_temp=float(values["tank_reference_temp"]),
            tank_max_temp=float(values["tank_max_temp"]),
            tank_peak_temp=float(values["tank_peak_temp"]),
            tank_cascade_temp=float(values["tank_cascade_temp"]),
            # Geometri og skalafaktor er alle tal, så de kan tages under ét.
            # Solvarmens *entiteter* hedder entity_solar_* og fanges af
            # entity-linjen nedenfor, ikke af denne.
            **{
                key: float(values[key])
                for key in _DEFAULTS
                if key == "latitude"
                or key.startswith(
                    ("solar_", "pv_", "hp_", "pellet_", "source_", "planner_")
                )
                or key in (
                    "control_min_dwell_minutes",
                    "control_confirm_minutes",
                    "control_warmup_minutes",
                    "cop_learn_warmup_minutes",
                    "forecast_refresh_minutes",
                    "plan_max_age_minutes",
                    "ch_flow_meter_floor",
                    "battery_empty_percent",
                    "spa_kw",
                    "vvb_kw_cold",
                    "vvb_kw_hot",
                    "dhw_usable_temp",
                    "dhw_return_temp",
                    "store_full_by_hour",
                )
            },
            # Alle entity_*-felter er strenge, så de kan tages under ét i
            # stedet for at gentage den samme linje tolv gange.
            **{k: str(values[k]) for k in _DEFAULTS if k.startswith("entity_")},
        )
