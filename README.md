# Varmeopt

Home Assistant add-on der optimerer varmekilder efter elpris: varmepumpe,
pillefyr og elpatroner på en ACthor 9S, planlagt sammen med Predbats batteriplan.

Anlægget er en 16 kW Nibe varmepumpe, et 16 kW pillefyr, 2×500 L parallelle
akkumuleringstanke, solvarme og elpatroner, styret hydraulisk af en TA UVR16.
Node-RED er protokol-gateway mellem UVR'en, varmepumpen og Home Assistant.

**Formålet** er at flytte varmeproduktionen hen hvor strømmen er billig — lade
tankene op i ét sammenhængende blok når prisen er lav, så den lagrede varme
dækker de dyre timer og aftenens varme vand.

## Status

Add-on'en er den der regner. Den læser alle sine målinger fra Home Assistant,
lærer i sin egen COP-tabel og træffer valget. Node-RED står tilbage som den
hånd der rører anlægget — og der læses ikke længere noget fra den.

Sammenligningen mod Node-RED er væk, og med vilje: Node-RED kan ikke regne en
horisont, en blokopladning eller en marginalpris, så en optælling af hvor tit
de to er uenige måler ikke hvem der har ret. Den ville kun sige hvor langt
add-on'en er fra en modpart der ikke prøver på det samme.

Køreplanen frem herfra:

1. **`guard.py`** — afgør om beslutningen må handles på. ✔ bygget
2. **Kobl den til.** Add-on'en skriver ikke selv til UVR'en: den udstiller sin
   beslutning og et flag, `styrer`, og Node-RED følger den kun når flaget siger
   ja. Dermed er der ét sted der styrer, og det sted kan altid sige nej til os.
   Mangler kun en `server-state-changed` på `sensor.varmeopt_beslutning`.
3. **Blokopladning.** Den nye evne, og den farligste: at starte varmepumpen når
   ingen har bedt om varme. Bør vente til ståtabet er målt — med to kroners
   margin kan det led vende fortegnet.

Hvad der virker nu:

- Fører den indlærte COP-tabel i `/data` — 333 celler og godt 17.000
  målinger, flyttet ud af Node-RED dengang og siden holdt ved lige her, med de
  defekte `NaN`-nøgler renset fra.
- Lærer videre i sin egen tabel, med et delta-T-afhængigt plausibilitetsfilter
  i stedet for det flade 1,0–7,0 tabellen kom fra. Hver måling tælles **én
  gang**: add-on'en poller, hvor den gamle læring lyttede på hændelser, så uden
  det ville en stillestående aflæsning blive lært om igen hvert minut og
  `count` tælle minutter i stedet for målinger.
- Slår COP op med **rettet 2D-interpolation.** Den gamle udgave satte
  `count: 0` på alt interpoleret, hvorfor blandingsgrenene aldrig udløste og
  opslaget faldt tilbage på fabrikkens TA-kurve overalt undtagen ved eksakte
  celletræf. Her føres et effektivt målingsantal med gennem interpolationen.
- Måler **husets varmebehov** direkte, af centralvarmens frem, retur og flow
  efter tankene. Formlen er efterprøvet mod anlæggets eget display: 130 l/h ved
  18,2 K giver 2,72 kW her, hvor UVR'en skriver 2,73. Uden det tal er lagerets
  fyldning ikke til at handle på — 11,6 kWh er to timer eller tyve.
- Stiller de **fire kilder** op mod forbruget: varmepumpe (elforbrug × målt
  COP), solvarme, elpatroner og pillefyr. Så bliver svaret **«lageret rækker
  6,4 timer»** i stedet for en procentdel. Kilderne holdes adskilt, fordi
  solvarme er gratis og resten ikke er: en blokopladning med varmepumpen oven i
  solen fortrænger fri varme med købt.
- Skelner mellem **to lofter over lageret.** Varmepumpen når 60 °C; solvarme og
  ACthor kan presse tankene til 90. «Plads til varmepumpe» og «plads i alt» er
  derfor to forskellige tal, og er tankene allerede over 60, er en
  blokopladning ikke bare unødvendig — den er umulig.
- Regner **marginalprisen** på strøm — nu og i hver halvtime fremad — af
  Predbats plan, læst direkte fra HA. Spotprisen er ikke svaret: strøm fra
  nettet, strøm fra et batteri der alligevel lades billigt om to timer, og
  strøm man kunne have solgt er tre forskellige tal i det samme minut. De syv
  prisgrene fra Node-RED er generaliseret fra «hvad koster den nu» til «hvad
  koster den kl. 18» — og uden det kan man vælge kilde, men ikke lægge en blok.
- Prissætter **batteriet på hvad energien koster at lægge tilbage**, ikke på
  hvad den kostede engang. Gennemsnitsprisen er sunk cost: en kilowatt-time
  solen lagde i batteriet gratis, er ikke gratis at *bruge*, for den skal
  skaffes igen. Prisen er derfor den billigste import der er tilbage i
  horisonten, ganget op med tabet hele vejen rundt — 0,832 med anlæggets egne
  tab, læst fra Predbats indstillinger — og aldrig dyrere end at købe den
  samme kilowatt-time nu. Det er den samme definition Predbat selv regner
  efter i `battery_value_rate`.
- **Træffer valget selv**, på den rettede COP og hele horisonten, og udstiller
  det sammen med begrundelsen. Om nogen handler på det, afgøres af `styrer`.
- Giver **hver time i planen sin egen COP** af Home Assistants vejrudsigt.
  Kæden bruger alt det andet: forudsagt temperatur → varmekurven giver
  setpunktet → COP-tabellen giver virkningsgraden. Uden den arvede alle
  fremtidige timer den temperatur der var *nu* — og netop for brugsvand var
  det skævt, for aftenen er koldere end middagen, og det var hele argumentet
  for at lade op i forvejen.
- Svarer på **om det betaler sig at lade op på forhånd** — ikke med et døgnskema,
  men med tre spørgsmål hver cyklus: hvilken kilde nu, er der en senere time hvor
  varmen bliver dyrere nok til at dække slitagen, og hvor meget må der så lades
  når solen har fået sit. Et skema forældes i samme øjeblik en pris flytter sig,
  og en styring bruger alligevel kun det første skridt.
- Modellerer **UVR'ens varmekurve**: udetemperatur ind, fremløbssetpunkt ud.
  `sensor.node_1_analog_logging_13` er ikke en måling, men det setpunkt UVR'en
  regner sig frem til — det kan ses direkte i de indlærte data, hvor det falder
  glat fra 49 °C ved −5 °C ude til 24 °C ved +24 °C og så lægger sig fladt.
  Kurven udledes af de 17.176 migrerede målinger og behøver derfor ikke læres
  forfra over uger. Sammen med COP-tabellen oversætter den en vejrudsigt til en
  forventet virkningsgrad — byggestenen under blokplanlægning.
- Holder varmtvand og spa udenfor kurven, og **skelner de to fra hinanden**.
  Anlæggets egne udgange siger det som en kendsgerning — setpunktet på 56 °C
  ville kun være et gæt, og et gæt der fejlede den dag setpunktet blev ændret.
  Tilsammen står de for **7.857 af de 17.176 målinger** — næsten halvdelen af
  varmepumpens drift, og den halvdel med lavest COP. Hvor stor en del der er
  spa frem for brugsvand, viser sig nu i data.
- Læser varmepumpens egne følere, BT12 kondensatorafgang og BT3 retur, og fører
  løftet over kondensatoren med. Et løft nær nul betyder at pumpen ikke laver
  noget, uanset hvad den beregnede COP måtte påstå.
- Læser de otte tankfølere og regner lageret om til **kWh brugbar varme** over
  radiatorkredsens fremløb, samt hvor meget plads der er tilbage op til loftet.
  Tre dybdefølere pr. tank gør lagdelingen synlig — en tank med 58 °C i toppen
  og 31 °C i bunden rummer noget helt andet end en der er 58 °C hele vejen ned,
  og en enkelt temperatur kan ikke skelne. Falder en føler ud, dækker de
  resterende lag tanken i stedet for at tælle som iskolde.
- Fører forskellen mellem de to tankes middeltemperatur med. To parallelle
  tanke bør lagdele ens; gør de ikke det, er det flowfordelingen der er skæv,
  ikke varmen.
- **Plan-siden** viser fremskrivningen halvtime for halvtime — pris, varmepris,
  hvilken kilde der vinder, og hvorfor — med prisbjælker så de dyre timer
  springer i øjnene. «Nu» og «hertil» markerer den time planlæggeren regner
  imod. Den er til at *se* på, ikke til at handle på: styringen spørger
  planlæggeren igen hvert minut og bruger kun svaret for nu. Men uden
  fremskrivningen kan man ikke se hvorfor den svarer som den gør — og så er
  den umulig at stole på.
- **Holder øje med om ladeflaget følges.** Står «lad op» tændt med
  `styrer` sand, men kompressoren trækker ikke strøm efter 20 minutter, siger
  forsiden og loggen det — ordren når ikke frem gennem Node-RED og UVR'en. Det
  er ikke skyggedriften om igen: den spurgte om Node-RED var enig, det her om
  en ordre blev udført. Starter pumpen inden fristen, gemmes ventetiden, så
  det kan ses hvor lang tid kæden faktisk tager. Kører pumpen mens kilden er
  pillefyr og der ingen opladning er, står det som en bemærkning — men først
  efter 30 minutter: UVR'en lader med vilje pumpen køre op til 20 minutter
  efter et skift, mens fyret varmer op, så varmt vand ikke falder.
- **Lader lavt op, når den høje opladning ikke kan betale sig.** Ved 56 grader
  koster opladningen en COP-straf — ved 2 grader ude 3,45 mod 4,09 ved kurvens
  46,5 — og den æder ofte hele prisforskellen. Den lave opladning lader i
  stedet ved varmekurvens fremløb: den flytter bare en kørsel UVR'en ellers
  ville have lavet senere, til en halvtime hvor strømmen kommer fra nettet.
  Den har sit eget flag, `binary_sensor.varmeopt_lad_op_lav` (også attributten
  `lad_op_lav` på beslutningen), som Node-RED kobler til UVR'ens «lad til
  nederste føler ved aktuelt fremløb». `lad_op` betyder stadig 56 grader, og de
  to er aldrig tændt samtidig. Mangler der varmt vand eller spa i det dyre
  stræk, er det den høje — kun den kan lave det. Den lave tæller ikke i «én
  blok og én efteropladning pr. stræk», men har sin egen grænse: én pr.
  stræk.
- **Fører logbog pr. halvtime** i `/data/logbook.jsonl`, 21 dage tilbage:
  hvad planen så ved halvtimens start (Predbats plan, låste priser, lagerets
  indhold og udsigten frem for behov, COP og udetemperatur) og hvad der
  faktisk skete (strøm og varme pr. kilde, husets træk, lageret ved
  slutningen). Det er råmaterialet til at måle hvor meget behovsudsigten
  rammer ved siden af, og til en senere genafspilning af planlæggeren på det
  den vidste dengang. Debug-filen har nu også regnskabet, ordrevagten og
  logbogens sidste døgn.
- **Lærer af sig selv, når der er data nok** — og kun da. To ting samler fra
  første dag og virker af sig selv bagefter:
  - *Ordretjekkets frist* følger de målte starter, når der er fem for et flag:
    den næstlængste af de seneste plus 10 minutter, mellem 15 og 45. Den
    næstlængste, så én fejl ikke flytter den; alle starter tæller, så den kan
    stige igen når pumpen om vinteren starter langsommere.
  - *Behovets faktor* (`demandfix.py`): hver nat holdes logbogens udsigt, lavet
    1-12 timer før, op mod husets forbrug målt på lageret i rene vinduer —
    det kurven selv lærer af. Rammer den skævt, ganges behovet med en faktor
    mellem 0,8 og 1,3, først efter 14 brugbare dage. Både den lærte og den
    brugte faktor flytter en femtedel pr. nat, også når den bliver aktiv. En
    faktor og ikke en margin: den retter en skævhed, men gør ikke hver
    opladning større.
  Status står i Selvkontrol-boksen på forsiden og i `debug.json` under
  `selvtræning`. Faktoren kan slås fra med `demand_correction_enabled`.

  `debug.json` har kun logbogens sidste døgn, og uden plan, udsigt og
  VP-prognose. Hele logbogen (21 dage, nogle megabyte) hentes med knappen
  **Hent logbogen** på System-fanen, `/logbook.jsonl`. Den ligger i
  add-on'ens `/data`, som Samba ikke når.

  En natlig justering af knapperne (genafspilning mod en simulator af
  lageret) blev bygget og gennemgået to gange, og parkeret på branchen
  `simulator-parkeret`: gevinsten var få kroner om måneden, og simulatoren var
  ikke troværdig nok til at handle på. Knapperne vurderes i stedet i hånden
  ud fra logbogen og regnskabet.
- Web-UI gennem HA's ingress: aktuel COP med hele begrundelseskæden, et
  varmekort over den indlærte tabel hvor huller i dækningen er synlige, og en
  lagerside der tegner begge tanke lag for lag.

## Strategi: de to bånd

Varmepumpen kan kun løfte tankene til omkring 60 °C. Solvarmen og ACthor når
90. Det deler lageret i to bånd på hver ca. 34,5 kWh, og det er **ikke** ligegyldigt
hvem der tager hvilket.

Lader solen 30–60-båndet først, står varmepumpen tilbage uden plads og kan
ikke bidrage. Lader varmepumpen derimod sit eget bånd mens strømmen er billig,
har solen stadig 60–90 tilbage — som kun den kan nå. To kilder i hvert sit
bånd giver reelt 69 kWh lager i stedet for 34,5.

**Men det står og falder med lagdelingen.** Solvarmens virkningsgrad falder med
kollektortemperaturen, og den arbejder mod tankens bund. Fylder varmepumpen
hele tanken til 60 °C, ser solen 60 °C i bunden i stedet for godt 30, og dens
ydelse kollapser.

Derfor: **lad varmepumpen fylde oppefra, og stop mens bunden stadig er kold.**
Det er den regel de seks dybdefølere er nødvendige for — uden dem kan man ikke
skelne «tanken er 50 °C» fra «toppen er 60, bunden er 35», og det er præcis den
forskel der afgør om solen har noget at arbejde med.

**Hvor meget** varmepumpen må tage, afhænger af hvor meget sol der kommer. Er
dagen overskyet, laver solvarmen ikke nok til at fylde noget bånd, og
varmepumpen kan tage hele 30–60 uden at fortrænge en kilowatt-time. Bliver det
en klar dag, skal der stå plads tilbage.

Det tal kommer fra Solcasts PV-prognose. Solfangerne og
solcellerne ser den samme sol, men ikke fra samme vinkel: fire paneler i syd med
45° hældning mod 6,4 kW syd/20° plus 4 kW vest/15°. Regnet på indfaldsvinklen
svinger forholdet mellem de to flader med en faktor 2,5 hen over året — fra 0,90
i juni til 2,28 i december, fordi 45° møder den lave vintersol nær vinkelret.

En fast omregningsfaktor ville derfor være groft forkert det halve af året. Men
**geometrien kan regnes, ikke læres.** Tilbage står ét enkelt tal: en skalafaktor
for kollektorareal, virkningsgrad og Solcasts egen skævhed.

```
forventet solvarme  =  Solcast kWh  ×  geometrisk forhold(dagen)  ×  k
varmepumpen må lade =  plads til 60 °C  −  forventet solvarme
```

Skalafaktoren er kalibreret på en rigtig dag — 24. august 2026, hvor solcellerne
lavede 60,9 kWh mod solvarmens 29 — og giver **k ≈ 0,43**. Modellen retter selv
tallet efter hvert helt døgn den ser.

Læringen er **med vilje skæv**, og det er den vigtigste beslutning i modellen. En
dag hvor lageret var fuldt, får kollektoren til at holde igen, og målingen bliver
for lav; en dag kan aldrig komme til at yde *mere* end solen gav. Fejlen er
ensidig, så modellen tror hurtigt på en god dag og kun langsomt på en dårlig.

Det er ikke teori. To dage fra anlægget: 24. august gav 60,9 kWh PV og 29 kWh
solvarme med en top på 5,4 kW. Tre dage senere gav 55,4 kWh PV — kun 9 % mindre
— men solvarmen faldt 34 % til 19 kWh, og toppen nåede kun 3,6 kW. Solen var der;
kollektoren fik ikke lov. Symmetrisk læring ville have givet k = 0,397 af de to
dage. Asymmetrisk giver 0,422, mod den frie dags 0,428.

## Sådan skal styringen tænke

Anlægget skal to ting: skifte mellem pillefyr og varmepumpe, og regne ud om det
betaler sig at lade tankene op på forhånd. Det er fristende at bygge dem som to
styringer. Det ville være forkert.

**Kilde-valget er blokplanen med horisonten sat til nul.** «Hvad er billigst lige
nu» er det samme spørgsmål som «hvad skal der ske i det næste minut» — bare uden
fremsyn. To adskilte styringer kan blive uenige (planen siger lad op, øjebliks-
reglen siger pillefyr), og så skal noget tredje afgøre hvem der vinder. Én
planlægger, hvis output også indeholder «kør det her nu», kan ikke komme i
konflikt med sig selv.

Node-REDs `INTELLIGENT VARMESTYRING 2D` *er* allerede den planlægger. Den har
bare nul timers horisont.

### Ligningen for at lade op på forhånd

```
gevinst = E × ( P_aften / COP_aften  −  P_nu / COP_nu )  −  ståtab  −  slid
```

`P_aften` er ikke importprisen, men **eksportprisen**: de kilowatt-timer
varmepumpen bruger om aftenen, er kilowatt-timer der ellers var gået ud gennem
inverteren.

Tre ting gør ligningen mindre skræmmende end den ser ud:

**Brugsvand vender COP-leddet om.** Skal der bades kl. 18, kører varmepumpen
56 °C om aftenen alligevel. Så sammenlignes 56 mod 56, ikke 56 mod varmekurvens
setpunkt — og der er intet tab ved at gemme. Målt på anlæggets egen tabel er
COP'en ved 56 °C endda 4,07 midt på dagen mod 3,86 om aftenen, fordi det er
varmere ude. For-opladning af brugsvand er 5 % *bedre*, ikke 19 % værre.

**Pillefyret sætter et loft.** Varmepumpen om aftenen koster
`eksportpris ÷ COP` pr. kWh varme; pillefyret koster 0,706 kr. Pillefyret vinder
først når eksportprisen passerer **2,72 kr/kWh** — og over det er svaret «brænd
piller og eksportér alt», ikke «lad hurtigere op». Planen skal aldrig jagte
ekstreme priser.

**Men marginen er lille.** Bufferen fra 44 til 56 °C er 13,8 kWh varme, altså
3,4 kWh strøm ved COP 4,07, og den frigør 3,6 kWh inverterkapacitet om aftenen.
Ved 0,50 kr/kWh ind og 1,00 kr/kWh eksport er det knap to kroner. Kommer
middagsstrømmen derimod fra batteriet, koster den hvad den koster at lægge
tilbage — og så er det tæt på et nulsumsspil. Derfor er `P_nu` ikke en pris man slår op, men en man udleder af
Predbats plan.

Og derfor er **ståtabet ikke en detalje.** Med to kroners margin kan seks timers
tab fra en 56-graders buffer vende fortegnet. Det er det ene led der endnu ikke
er målt.

## Installation

Add-on'en installeres som et eget add-on-repository:

1. **Indstillinger → Tilføjelser → Tilføjelsesbutik → ⋮ → Repositories**
2. Tilføj URL'en til dette repo
3. Installér **Varmeopt** og start den

Add-on'en læser ikke fra Node-RED. Alt hvad den regner på, kommer fra Home
Assistant, og alt hvad den har lært, ligger i `/data`.

**`entity_outdoor_temp` skal være sat.** Uden udetemperatur kan hverken
varmekurven eller COP-tabellen slå op, og hver cyklus springes over — det
siges i loggen ved opstart.

### Indstillinger

| Nøgle | Standard | Betydning |
|-------|----------|-----------|
| `cycle_seconds` | 60 | Hvor ofte der læres og slås op |
| `entity_flow_temp` | `sensor.node_1_analog_logging_13` | UVR'ens **beregnede** fremløbssetpunkt. Det er den akse COP-tabellen er indekseret på |
| `entity_flow_measured` | `sensor.node_1_dl_bus_1` | Centralvarmens fremløb ud mod huset, målt **efter** tankene. Forbrugsside, ikke kildeside |
| `entity_hp_flow` | `sensor.nibe_eb101_ep14_bt12_condensor_out` | Varmepumpens kondensatorafgang |
| `entity_hp_return` | `sensor.nibe_eb101_ep14_bt3_return_temp` | Varmepumpens retur |
| `entity_cop_measured` | `sensor.node_1_analog_logging_12` | COP beregnet i UVR'en af to følere og en flowmåler, placeret **før** tankene. Måler derfor varmepumpens egen ydelse, urørt af solvarmen |
| `dhw_setpoint` | 56 | Setpunktet varmtvandsbeholder og spabad kalder med. Målinger derpå holdes ude af varmekurven |
| `entity_outdoor_temp` | `sensor.nibe_bt1_average` | Udetemperatur — Nibes BT1, midlet. **Skal være sat**: uden den er der intet at slå op på, og hver cyklus springes over |
| `entity_tank_a_*` / `entity_tank_b_*` | *(udfyldt)* | Tre dybdefølere pr. tank — `top`, `mid`, `bottom` — plus `outlet` på afgangsrøret. Rækkefølgen bærer betydning: lagdelingen kan ikke regnes uden at vide hvilken føler der sidder hvor |
| `tank_liters` | 1000 | Samlet volumen, fordelt ligeligt på tankene |
| `tank_reference_temp` | 30 | Under den er varmen ikke til nogen nytte — radiatorkredsen kører på godt 31 °C |
| `tank_max_temp` | 60 | Så højt kan varmepumpen presse tankene |
| `tank_peak_temp` | 90 | Anlæggets fysiske loft — solvarme og ACthor når så højt |
| `entity_ch_return`, `entity_ch_flow_rate` | `sensor.node_1_dl_bus_2`, `_3` | Centralvarmens retur og flow. Sammen med fremløbet giver de husets behov i kW |
| `entity_hp_power` | `sensor.node_1_input_15` | Varmepumpens elforbrug. Gange målt COP giver dens varmeydelse |
| `entity_solar_power` | `sensor.solvarme_produktion` | Solvarmens ydelse. **Modelleret**, ikke målt: en flowkurve i UVR'en efter pumpens PWM-signal, uden digital flowmåler |
| `entity_element_power`, `entity_boiler_power` | ACthor, NBE-fyr | Elpatroner og pillefyr melder selv deres effekt |
| `entity_pellet_kg_today` | `sensor.nbe_boiler_49812_consumption_daily` | Pillefyrets kg i dag. Regnes om til den strøm varmepumpen ville have brugt (kg × `pellet_kwh_per_kg` × `pellet_efficiency` ÷ rumvarmens COP) og udgives som `sensor.varmeopt_pille_som_el` (kWh, nulstilles aldrig) og `sensor.varmeopt_pille_som_el_effekt` (W). **Læg dem ikke i Predbat længere** — fra 0.99.0 får Predbat i stedet varmepumpens forventede strøm, se «Predbat: varmepumpens strøm» nedenfor. Sensorerne bliver ved med at blive udgivet til statistik |
| `entity_vvb_top`, `entity_vvb_bottom` | `sensor.node_1_input_7`, `_8` | Varmtvandsbeholderen — eget lager ved siden af buffertankene |
| `vvb_liters` | 0 | Beholderens rumfang. Nul betyder «regn ikke energi på den» — to temperaturer er mere ærligt end en kWh-værdi bygget på et gæt |
| `entity_solar_today` | `sensor.solvarme_produktion_idag` | Døgntæller for solvarmen. Sammen med Solcast kalibrerer den skalafaktoren |
| `entity_solcast_*` | Solcast-integrationen | Prognose for resten af i dag og for i morgen |
| `latitude`, `solar_thermal_*`, `pv_a_*`, `pv_b_*` | Fyn, 45° syd, 6,4 kW syd/20° + 4 kW vest/15° | Anlæggets geometri. Årstidsvariationen regnes heraf i stedet for at læres |
| `solar_scale` | 0,43 | Startværdi for skalafaktoren, kalibreret på 24. august 2026. Modellen retter den selv |
| `entity_dhw_active` | `binary_sensor.node_1_output_7` | Kører varmepumpen for brugsvandet? En kendsgerning frem for et gæt ud fra setpunktet |
| `entity_spa_*` | `sensor.tub_temperature` m.fl. | Spabadets tilstand. Det kalder med samme setpunkt som brugsvandet og forklarer hvorfor kurven springer til 56 °C |
| `entity_predbat_plan` | `predbat.plan_html` | Predbats plan. Vi læser `raw.rows`, den strukturerede udgave — ikke HTML-tabellen |
| `entity_inverter_loss`, `entity_battery_loss`, `entity_battery_loss_discharge` | Predbats tre `input_number` | Tabene ind i og ud af batteriet, læst fra Predbat så de kun står ét sted. Tilsammen 0,832 hele vejen rundt. Svarer de ikke, gælder `prices.py`s egne tal |
| `pellet_*` | 2,88 kr/kg, 4,8 kWh/kg, 85 % | Pillefyrets pris pr. kWh varme |
| `pellet_stop_temp` | 65 | Pillefyret stopper når tank A's midterste føler når det her. Prognosen til Predbat regner med det lager en brænding efterlader |
| `pellet_wear_kr_per_kwh` | 0,05 | Tillæg pr. kWh pillevarme ud over brændslet — aske, sække, slid. Modstykket til `hp_wear_kr_per_kwh`, så pillefyret ikke vinder for tidligt |
| `source_hysteresis` | 0,05 | Så valget ikke vipper frem og tilbage på nogle ører |
| `hp_wear_kr_per_kwh` | 0,15 | At køre varmepumpen koster noget ud over strømmen. Tallet kommer fra den ukoblede `v4`-node, hvor det var en konstant — her kan det efterprøves |
| `hp_charge_temp` | 56 | Fremløbstemperaturen en blokopladning kører ved. Højere end rumvarmens setpunkt med vilje: varmen skal bagefter også kunne lave et bad. Ikke det samme som `dhw_setpoint`, som er hvad beholderen *kalder* med |
| `planner_horizon_hours` | 24 | Hvor langt frem det giver mening at gemme varme. Et døgn dækker altid næste aften, uanset hvornår på dagen der spørges |
| `store_full_by_hour` | 17 | Klokkeslættet lageret skal være fyldt til. En frist på uret, ikke et prisargument: der bades om aftenen, og huset kører på restvarmen natten igennem. Et tal uden for døgnet slår fristen fra |
| `entity_prices_locked` | tom | Sensoren der siger om **morgendagens** elpriser er endelige — på anlægget her `binary_sensor.stromligning_energifyn_tomorrow_available_vat`, der står `Available` når Nord Pool har offentliggjort, typisk omkring kl. 13. Toppen, besparelsen og låsen må ikke hvile på en prognose; fristen må gerne, for *at* der kommer et salg, ligger fastere end hvad det koster. Tom eller ulæselig betyder «regn alt for låst» — et anlæg uden sensoren må ikke holde op med at lade op |
| `entity_weather` | `weather.hjem` | Home Assistants egen vejrudsigt. Uden den arver hver time i planen den COP vi har nu |
| `forecast_refresh_minutes` | 30 | Udsigten ændrer sig i timer, ikke i minutter |
| `control_enabled` | `false` | Må Node-RED følge vores beslutning? Slået fra indtil du kobler den til |
| `control_min_dwell_minutes` | 15 | Mindste tid en kilde skal stå før den må skifte igen. Gælder også `sensor.varmeopt_beslutning`, ikke kun styringen |
| `charge_confirm_plans` | 2 | Hvor mange Predbat-beregninger et ønske om at lade op skal holde på, før det bliver til en blok. Add-on'en regner hvert minut, Predbat cirka hvert femte — med 2 skal ønsket overleve én ny beregning, så et enkelt minuts prisskift ikke binder en to-timers opladning. 1 lægger blokken straks |
| `charge_min_saving_kr` | 1.0 | Det mindste en opladning skal spare i kroner, før kompressoren startes for den — regnet på det der faktisk kan lades fra nettet, inden batteriet tager over. Den 18. oktober lovede en blok på 3,6 kWh 0,25 kr, og opstarten kostede mere varme end den hentede. 0 slår gulvet fra |
| `low_charge_min_saving_kr` | 1.0 | Samme gulv for den lave opladning (`binary_sensor.varmeopt_lad_op_lav`). Den er ikke en ekstra start, men en start UVR'en ellers ville have lavet senere, så opstartstabet bag `charge_min_saving_kr` gælder ikke på samme måde. Morgenen den 24. november ville have sparet ~0,7 kr — under 1,0 |
| `demand_correction_enabled` | true | Ret behovsudsigten med den faktor logbogen viser — virker først efter 14 dage |
| `cop_learn_warmup_minutes` | 10 | Hvor længe varmepumpen skal have kørt, før dens COP læres. Lige efter en start fejer fremløbet op gennem tabellen med en COP der ikke har sat sig. |
| `control_confirm_minutes` | 3 | Hvor længe en ny kilde skal holde før den tæller. Uden den gør hviletiden et ét-minuts udsving til et kvarters fejl |
| `control_confirm_plans` | 2 | Hvor mange Predbat-beregninger en ny kilde skal holde på, før den tæller. Prisen skifter i Predbats takt, cirka hvert femte minut, så tre minutter kan ikke skelne en plan der kun står i fire minutter fra en der bliver stående. 1 slår det fra |
| `control_warmup_minutes` | 5 | Efter opstart: lad tabellerne komme på plads før der styres |
| `auto_update` | `false` | Hent nyeste kode fra master ved hver opstart |

### Predbat: varmepumpens strøm

Predbat planlægger batteriet efter det forbrug den forventer. Varmeopt
fortæller den hvad varmepumpen faktisk kommer til at bruge, så Predbat
hverken sælger batteriet tomt før en aften på varmepumpe eller holder strøm
tilbage til en aften på pillefyr. Det sker i to led, og begge er efterprøvet
i Predbats kode:

1. **Varmepumpens målte strøm trækkes ud af Predbats historik.** Predbats
   ML lærer så huset uden varmepumpe. Det gøres med `iboost_energy_today`,
   som Predbat trækker fra lasten før ML'en træner — også når `iboost_enable`
   er slået fra (`load_ml_component.py: iboost_subtract_active`). Tælleren
   skal være kWh og nulstilles hver nat. ACthor'en bruger allerede pladsen,
   så den får summen af begge: en `utility_meter`-hjælper (daglig, kl. 00)
   på UVR'ens «VP dagsforbrug», `sensor.uvr16x2_vp_forbrug_i_dag`, og en
   `min_max`-hjælper (sum) af den og `sensor.acthor_9s_forbrug_today`,
   `sensor.iboost_og_vp_forbrug_i_dag`. UVR-tælleren lægges ikke direkte i
   summen: den nulstilles kl. 23:57, og efter faldet ville Predbat læse
   ACthor'ens dagstal som nyt forbrug.
2. **Varmeopts prognose lægges oveni.** `sensor.varmeopt_vp_prognose` bærer
   attributten `external` i PredHeats format: kumuleret kWh pr. halvtime, 50
   timer frem. Predbat lægger den til ML-prognosen (`fetch.py:
   fetch_extra_load_forecast`) og ganger med `load_scaling` som resten.

```yaml
  load_today:
    - sensor.hostname_scb_5313dd_home_consumption_total
  load_power:
    - sensor.hostname_scb_5313dd_home_power
  iboost_energy_today: sensor.iboost_og_vp_forbrug_i_dag
  load_forecast:
    - sensor.varmeopt_vp_prognose$external
```

**Genstart Predbat** efter ændringen. ML'ens egen database kasseres, fordi
udtrækket skifter (`load_ml_component.py`: «iBoost subtraction mismatch»), og
ML'en starter forfra på den historik Home Assistant har — omkring ti dage.
De første dage er Predbats prognose mere usikker.

Prognosen pr. halvtime: på varmepumpe husets varmebehov ÷ COP plus det
beholderen og spaen tager ud af lageret ÷ COP'en ved ladetemperatur; i en
opladningsblok blokkens ladeeffekt ÷ lade-COP; på pillefyr kun standby
(kompressorens varmelegeme). Inde i et bånd på ±0,10 kr om pillefyrets
varmepris er prognosen ikke enten-eller: varmepumpens andel glider fra 1 ved
den billige kant over 0,7 lige på pillefyrets pris til 0 ved den dyre kant.
Midten hælder mod varmepumpen, fordi fejlene er skæve og fordi den er den
foretrukne kilde. Uden andelen vippede et ryk på et par øre i batteriets
værdi alle halvtimer på én gang — den 22. november gik døgnsummen fra 1,7 til
24,6 kWh på fem kvarter. Et spring helt over båndet venter stadig på
`control_confirm_plans` Predbat-beregninger — ellers skubber de to til
hinanden, fordi varmeopts valg bygger på Predbats priser og omvendt. Uden plan, med
styringen slået fra, bag projektionen og når add-on'en stopper, er
prognosen **varmepumpe overalt**: mangler pumpen i Predbats plan, sælges
batteriet tomt; står den der for meget, koster det et hold på næsten
ingenting.

**Lageret flytter strømmen i tid.** Huset trækker jævnt fra tankene, men
pumpen bruger først strøm når de skal fyldes. Efter en pillefyrsbrænding gik
der typisk 4-6 timer, før kompressoren startede. Prognosen fører derfor
regnskab fra det målte lager (kun når alle tanke svarer), og grænserne er
anlæggets egne, ikke faste tal:

- **Tøm.** Pumpen står stille så længe lageret kan levere det fremløb
  varmekurven beder om ved udsigtens temperatur. Det er samme regel som til
  varmt vand: står top og midt i en tank på fremløbet, kan tanken give ned
  til referencen, ellers kun det der ligger over. Kun 80 % af det regnes
  med, fordi for lidt varmepumpe i prognosen er den dyre fejl.
- **Fyld.** Derefter kører pumpen med sin målte ydelse, til hele lageret står
  på fremløbet plus `hp_flow_offset` - halvtime for halvtime, for fremløbet
  følger udetemperaturen. Kører pumpen under målet når prognosen regnes,
  er den midt i en opfyldning og fortsætter, selv om lageret kan levere
  fremløbet igen.
- **Jævnt.** Bagefter er det behov ÷ COP.

Varmt vand kan kun tages fra den varme del; mangler den, starter pumpen
alligevel. Brænder pillefyret (`entity_boiler_power`), regnes lageret som det
står når fyret stopper: tank A's top og midt på `pellet_stop_temp`, 65 °C. En
opladningsbloks varme lægges i lageret, så den ikke også tælles som behov ÷
COP bagefter. Sensoren viser startpunktet i attributten `lager`.

Pillefyret starter efter behov ligesom pumpen og brænder mindst en time. I en
pillefyrhalvtime trækker huset derfor stadig fra lageret, og prognosen tæller
kun standby. Løber lageret tør, brænder fyret, og lageret står derefter som
efter et stop på `pellet_stop_temp`. En kort periode på pillefyr flytter
derfor ingenting, så længe lageret rækker, og en brænding udskyder pumpen.

I nu-halvtimen står varmepumpens målte effekt i stedet for den regnede, og
på varmepumpe lægges forskellen gange COP'en i lageret: kører pumpen nu,
fortsætter resten af prognosen fra det lager den efterlader. På pillefyr
rører målingen ikke lageret: det regnes allerede fra fyrets stop på
`pellet_stop_temp`.

**Prognose mod målt.** Logbogen gemmer hver halvtime den prognose Predbat
fik, og ved opstart og hver nat lægges den op mod varmepumpens målte strøm
(`vpbacktest.py`). Fanen *Prognose mod målt* viser den gennemsnitlige
afvigelse og skævheden pr. horisont fra en halv time til et døgn frem, og
hvor ofte kilden ramte. Nu-halvtimen tæller ikke med: den er en måling.

UVR'ens dagsforbrug nulstilles kl. 23:57; `utility_meter`-hjælperen fanger
nulstillingen og nulstiller selv kl. 00, så Predbat ser én ren nulstilling.

## Opdatering

Supervisor er langsom til at opdage et push, og under udvikling er ventetiden
den dyreste del af en rettelse. Fanen **System** i web-UI'et henter derfor
Python-koden direkte fra master og starter add-on'en forfra — uden at
Supervisor skal bygge et image.

Koden lægges i `/data/code`, som står før `/app` på `PYTHONPATH`, så en hentet
udgave vinder over den indbyggede. Siden viser hvilken af de to der kører.

**Det dækker kun Python-koden.** Nye indstillinger i `config.yaml`, nye pakker
i `requirements.txt` og ændringer i Dockerfilen hører til imaget og kræver
stadig en almindelig opdatering gennem butikken.

Tre sikkerhedsnet, fordi en fejl her ellers kun kan rettes fra en terminal:

1. **Koden oversættes før der skiftes til den**, så en halv commit aldrig
   bliver det der starter. Arkivets stier filtreres også — det kommer fra vores
   eget repo, men et tar-arkiv er stadig fremmed input.
2. **Et mærke sættes før genstarten** og ryddes når web-UI'et er oppe. Står det
   der stadig efter tre minutter, er opstarten aldrig lykkedes, og forrige
   udgave hentes frem igen. Henstanden er nødvendig: mærket sættes lige før
   genstarten, så den nye proces finder sit *eget* mærke et sekund senere.
3. **Startskallen `bootstrap.py` ligger i imaget** og hentes aldrig ned. Den
   kører før pakken importeres, så den kan rydde op selv når den hentede kode
   ikke engang kan importeres — det er det tilfælde app'ens egen genopretning
   ikke kan nå at gribe.

`auto_update` gør det samme ved hver opstart. Den er slået fra som
udgangspunkt: det kører kode fra internettet uden et menneske imellem, og den
der kan pushe til master, kan køre kode i containeren.

## Udvikling

Sproget i koden er dansk med æ, ø og å — i kommentarer, docstrings, tekst,
attributnavne og commit-beskeder. Se [CLAUDE.md](CLAUDE.md) for reglen og de
få ord hvor `oe`/`aa` er ægte.

Ingen afhængigheder ud over `aiohttp`. Testene bruger kun standardbiblioteket:

```bash
cd addon
python -m unittest discover -s tests -t .
```

`cop.py` er ren beregning uden I/O og er dækket af tests — det er hele grunden
til at logikken ligger her og ikke i Node-RED-funktionsnoder: en fortegnsfejl i
varmeøkonomi koster penge og opdages først efter dage, så den skal kunne fanges
af en test i stedet for af en regning.

Kørsel uden for HA (læser intet, publicerer intet — den siger det i loggen og
kører videre):

```bash
cd addon
VARMEOPT_DATA_DIR=./data python -m varmeopt
```

## Opbygning

| Fil | Ansvar |
|-----|--------|
| `cop.py` | COP-tabel, læring, 2D-interpolation. Ren, testet |
| `curve.py` | UVR'ens varmekurve: udetemperatur → setpunkt. Ren, testet |
| `demand.py` | Effektbalancen: husets forbrug mod de fire kilder. Ren, testet |
| `prices.py` | Marginalpris pr. halvtime af Predbats plan. Ren, testet |
| `guard.py` | Om beslutningen må handles på. Ren, testet |
| `forecast.py` | Udetemperatur time for time fra HA's vejrudsigt. Ren, testet |
| `journal.py` | De sidste loglinjer, til fejlsøgningsfilen |
| `follow.py` | Følges ladeflaget — starter kompressoren? Ren, testet |
| `logbook.py` | Hvad planen så, og hvad der skete, pr. halvtime. Testet |
| `demandfix.py` | Behovsudsigtens faktor, lært af logbogen. Ren, testet |
| `planner.py` | Kilde nu, og om der skal lades ud over behovet. Ren, testet |
| `solar.py` | Solvarmeprognose af Solcast: geometri regnet, skalafaktor lært |
| `tank.py` | Lagerets fysik: lagdeling, energi, plads. Ren, testet |
| `selfupdate.py` | Henter kode fra master, med oversættelses- og boot-kontrol |
| `bootstrap.py` | Startskal i imaget; rydder op efter en mislykket selvopdatering |
| `store.py` | Atomisk JSON-lager i `/data` |
| `migrate.py` | Indlæsning af det lærte fra `/data` |
| `ha.py` | HA REST-klient via `supervisor/core` |
| `web.py` | Web-UI gennem ingress |
| `__main__.py` | Hovedløkken |

Kommende faser tilføjer `guard.py` (sessionslås og
sikkerhed). Tankenergien, der stod på listen som `thermal.py`, ligger nu i
`tank.py`, og `prices.py` er på plads.
