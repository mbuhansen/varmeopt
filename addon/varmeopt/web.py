"""Web-UI, serveret gennem Home Assistants ingress.

Ingress betyder at HA proxyer siden ind under sin egen sti og står for login,
så der åbnes ingen port på netværket. Til gengæld kender vi ikke vores egen
sti-præfiks, og **alle links skal derfor være relative**.

Grafik tegnes som ren HTML og inline SVG. Ingen matplotlib: der er ingen grund
til at rendere billeder på serveren når browseren kan tegne selv, og en
Alpine-container skal ikke slæbe rundt på den afhængighed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import html
import json
import logging
import math
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from aiohttp import web

from . import VERSION, selfupdate
from .charge import slot_start
from .cop import CopTable
from .curve import HeatCurve
from .usage import KEEP_DAYS, MINUTES_PER_DAY

PORT = 8099

# Samme logger som hovedløkken, så en fejl her også står i fejlsøgningsfilens log.
log = logging.getLogger("varmeopt")

_CSS = """
:root {
  color-scheme: light dark;
  --bg: #fbfbfa; --fg: #1a1a18; --muted: #6b6b66;
  --line: #e3e3df; --card: #ffffff; --accent: #b4530a;
}
@media (prefers-color-scheme: dark) {
  :root { --bg:#191917; --fg:#e9e9e4; --muted:#9a9a92;
          --line:#333330; --card:#211f1d; --accent:#e0894a; }
}
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font:14px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif; }
main { max-width: 1100px; margin: 0 auto; padding: 20px 22px 60px; }
nav { display:flex; gap:4px; border-bottom:1px solid var(--line); margin-bottom:22px; }
nav a { padding:9px 14px; text-decoration:none; color:var(--muted);
        border-bottom:2px solid transparent; font-weight:500; }
nav a.on { color:var(--fg); border-bottom-color:var(--accent); }
h1 { font-size:19px; margin:0 0 4px; letter-spacing:-.01em; }
h2 { font-size:13px; text-transform:uppercase; letter-spacing:.07em;
     color:var(--muted); margin:26px 0 10px; font-weight:600; }
.sub { color:var(--muted); margin:0 0 22px; }
.card { background:var(--card); border:1px solid var(--line);
        border-radius:10px; padding:16px 18px; margin-bottom:14px; }
.big { font-size:30px; font-weight:600; letter-spacing:-.02em; }
.badge { display:inline-block; padding:2px 9px; border-radius:20px;
         font-size:12px; font-weight:600; border:1px solid var(--line); }
dl { display:grid; grid-template-columns:auto 1fr; gap:7px 18px; margin:0; }
dt { color:var(--muted); }
dd { margin:0; font-variant-numeric:tabular-nums; }
table { border-collapse:collapse; font-variant-numeric:tabular-nums;
        font-size:11px; }
th, td { border:1px solid var(--line); padding:2px 4px; text-align:center;
         white-space:nowrap; }
th { background:var(--card); font-weight:600; position:sticky; }
thead th { top:0; z-index:2; }
tbody th { left:0; z-index:1; }
.scroll { overflow-x:auto; border:1px solid var(--line); border-radius:10px;
          background:var(--card); }
.legend { display:flex; gap:14px; align-items:center; color:var(--muted);
          font-size:12px; margin:10px 0 0; flex-wrap:wrap; }
.swatch { display:inline-block; width:13px; height:13px; border-radius:3px;
          vertical-align:-2px; margin-right:5px; border:1px solid #0002; }
.was { color:var(--muted); font-size:12px; margin-left:8px; }
code { font:12px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace;
       background:#8881; padding:1px 5px; border-radius:4px; }
.warn { color:var(--accent); }
.tanks { display:flex; gap:16px; flex-wrap:wrap; align-items:flex-start; }
.tank { flex:1 1 220px; min-width:200px; }
.tank h3 { font-size:13px; margin:0 0 8px; letter-spacing:.03em; }
.vessel { border:1px solid var(--line); border-radius:10px; overflow:hidden;
          box-shadow:0 1px 2px #0001; }
.layer { padding:15px 13px; color:#fff; display:flex;
         justify-content:space-between; align-items:baseline;
         font-weight:600; font-variant-numeric:tabular-nums; }
.layer span { font-size:12px; letter-spacing:.05em; text-transform:uppercase;
              opacity:.9; font-weight:500; }
.layer b { font-size:17px; font-weight:600; }
.layer.none { background:#8883; color:var(--muted); }
.foot { display:grid; grid-template-columns:auto 1fr; gap:5px 14px;
        margin:10px 2px 0; font-size:12px; }
.foot dt { color:var(--muted); }
.foot dd { margin:0; font-variant-numeric:tabular-nums; }
button { font:inherit; font-weight:600; padding:9px 16px; border-radius:8px;
         border:1px solid var(--line); background:var(--accent); color:#fff;
         cursor:pointer; }
button:hover { filter:brightness(1.08); }
button.plain { background:var(--card); color:var(--fg); }
button:focus-visible, a:focus-visible { outline:2px solid var(--accent);
         outline-offset:2px; }
.actions { display:flex; gap:10px; flex-wrap:wrap; margin:4px 0 16px; }
.note { border-left:3px solid var(--accent); padding:8px 0 8px 14px;
        margin:0 0 16px; }
table.plan { width:100%; font-size:13px; }
table.plan th, table.plan td { border:0; border-bottom:1px solid var(--line);
        text-align:left; padding:6px 10px; }
table.plan thead th { background:var(--card); color:var(--muted);
        font-size:11px; text-transform:uppercase; letter-spacing:.06em; }
table.plan tr.now { background:#8881; }
table.plan td.clock { font-variant-numeric:tabular-nums; white-space:nowrap; }
table.plan td.bar { position:relative; min-width:130px;
        font-variant-numeric:tabular-nums; }
table.plan td.bar span { position:absolute; left:10px; top:50%;
        transform:translateY(-50%); height:16px; border-radius:3px;
        opacity:.22; }
table.plan td.bar b { position:relative; font-weight:600; }
table.plan td.why { color:var(--muted); font-size:12px; }
table.plan td.raw { color:var(--muted); font-variant-numeric:tabular-nums; }
.tag { display:inline-block; margin-left:7px; padding:1px 6px;
        border-radius:10px; font-size:10px; font-weight:600;
        background:var(--fg); color:var(--bg); vertical-align:1px; }
.tag.target { background:var(--accent); color:#fff; }
.head { display:flex; justify-content:space-between; align-items:flex-start;
        gap:12px; flex-wrap:wrap; }
.head form { margin:0; text-align:right; }
.head .hint { color:var(--muted); font-size:12px; margin:5px 0 0; }
.rules { display:grid;
        grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));
        gap:6px 26px; }
.rules h3 { font-size:11px; text-transform:uppercase; letter-spacing:.06em;
        color:var(--muted); margin:4px 0 4px; font-weight:600; }
.rule { display:flex; gap:8px; align-items:baseline; padding:2px 0;
        color:var(--muted); }
.rule .dot { width:1em; flex:none; text-align:center; }
.rule.on { color:var(--fg); font-weight:600; }
.rule.on .dot { color:var(--accent); }
.rule small { margin-left:auto; padding-left:8px; font-weight:400;
        color:var(--muted); font-variant-numeric:tabular-nums; white-space:nowrap; }
.lastend { margin:10px 0 0; padding-top:8px; border-top:1px solid var(--line);
        font-size:12px; color:var(--muted); }
"""

# Kurvens egen farve. Fast frem for currentColor, fordi linjen er det ene
# element på siden der bærer betydning — valgt så den holder på både lys og
# mørk bund.
_CURVE_INK = "#4a90c2"

# Kilderne har hver sin farve hele vejen gennem UI'et, så en række
# kan læses på farven alene.
_SOURCE_INK = {"varmepumpe": "#1f7a4d", "pillefyr": "#b4530a"}

# Forbrugets tre lag. Farverne er de samme som resten af siden bruger — grøn
# til varmepumpens varme, blå til det interpolerede, orange til pillefyret —
# så der ikke kommer tre nye farver ind i et hus der kun har tre i forvejen.
_USAGE_INK = {"varme": "#1f7a4d", "vvb": "#2f6ea8", "spa": "#b4530a"}

_SOURCE_LABEL = {
    "exact": ("Indlært", "#1f7a4d"),
    "interp": ("Interpoleret", "#2f6ea8"),
    "blend": ("Delvist lært", "#b4530a"),
    "curve": ("TA-kurve", "#8a8a82"),
    "fallback": ("Setpunkt-tabel", "#6b6b8a"),
}


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _page(title: str, active: str, body: str) -> web.Response:
    nav = "".join(
        f'<a href="{href}" class="{"on" if key == active else ""}">{label}</a>'
        for key, href, label in (
            ("now", "./", "Nu"),
            ("tank", "./tank", "Lager"),
            ("plan", "./plan", "Plan"),
            ("ledger", "./ledger", "Regnskab"),
            ("vp_backtest", "./vp-backtest", "Prognose mod målt"),
            ("usage", "./usage", "Forbrug"),
            ("curve", "./curve", "Varmekurve"),
            ("cop", "./cop", "COP-tabel"),
            ("standby", "./standby", "Ståtab"),
            ("system", "./system", "System"),
        )
    )
    doc = (
        "<!doctype html><html lang=da><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>{_esc(title)} · Varmeopt</title><style>{_CSS}</style>"
        f"<main><nav>{nav}</nav>{body}</main></html>"
    )
    return web.Response(text=doc, content_type="text/html", charset="utf-8")


def _temp_colour(temp: float) -> str:
    """Blå ved 25 °C, rød ved 65 °C. Lagdelingen skal kunne ses på farven alene."""
    t = max(0.0, min(1.0, (temp - 25.0) / 40.0))
    r = int(56 + (196 - 56) * t)
    g = int(108 + (76 - 108) * t)
    b = int(166 + (56 - 166) * t)
    return f"rgb({r},{g},{b})"


def _cop_colour(cop: float) -> str:
    """Rød ved COP 2, grøn ved COP 5,5. Lineær derimellem."""
    t = max(0.0, min(1.0, (cop - 2.0) / 3.5))
    r = int(203 + (31 - 203) * t)
    g = int(93 + (122 - 93) * t)
    b = int(58 + (77 - 58) * t)
    return f"rgb({r},{g},{b})"


class WebUI:
    def __init__(
        self,
        status: Callable[[], dict[str, Any]],
        table: Callable[[], CopTable],
        port: int = PORT,
        check: Callable[[], Awaitable[Any]] | None = None,
        update: Callable[[], Awaitable[str]] | None = None,
        curve: Callable[[], HeatCurve] | None = None,
        journal: Any = None,
        options: Any = None,
        standby: Callable[[], Any] | None = None,
        on_standby: Callable[[bool], str] | None = None,
        house_load: Callable[[], Any] | None = None,
        usage: Callable[[], Any] | None = None,
        charge_plan: Callable[[], Any] | None = None,
        ledger: Callable[[], Any] | None = None,
        on_charge: Callable[[bool], str] | None = None,
        follow: Callable[[], Any] | None = None,
        logbook: Callable[[], Any] | None = None,
        selftrain: Callable[[], Any] | None = None,
    ) -> None:
        self._selftrain = selftrain
        self._charge_plan = charge_plan
        self._ledger = ledger
        self._follow = follow
        self._logbook = logbook
        self._on_charge = on_charge
        self._status = status
        self._table = table
        self._port = port
        self._check = check
        self._update = update
        self._curve = curve
        self._standby = standby
        self._on_standby = on_standby
        self._house_load = house_load
        self._usage = usage
        self._journal = journal
        self._options = options
        self._runner: web.AppRunner | None = None

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/", self.now)
        app.router.add_get("/tank", self.tank)
        app.router.add_get("/cop", self.cop)
        app.router.add_get("/plan", self.plan)
        app.router.add_post("/plan", self.plan)
        app.router.add_get("/curve", self.curve)
        app.router.add_get("/usage", self.usage)
        app.router.add_get("/ledger", self.ledger)
        app.router.add_get("/vp-backtest", self.vp_backtest)
        app.router.add_get("/system", self.system)
        app.router.add_get("/debug.json", self.debug)
        app.router.add_get("/logbook.jsonl", self.logbook_file)
        app.router.add_post("/system", self.system)
        app.router.add_get("/standby", self.standby)
        app.router.add_post("/standby", self.standby)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self._port)
        await site.start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    # ------------------------------------------------------------------ sider

    async def now(self, _request: web.Request) -> web.Response:
        s = self._status()
        lookup = s.get("lookup")

        if lookup is None:
            body = (
                "<h1>Venter på første cyklus</h1>"
                f'<p class="sub">{_esc(s.get("note", ""))}</p>'
            )
            return _page("Nu", "now", body)

        label, colour = _SOURCE_LABEL.get(lookup.source, (lookup.source, "#888"))
        learned = (
            f"{lookup.learned_cop:.2f} (n={lookup.learned_count:.1f})"
            if lookup.learned_cop is not None
            else "—"
        )

        rows = [
            ("Fremløb", _fmt(s.get("flow_temp"), "°C")),
            ("Udetemperatur", _fmt(s.get("outdoor_temp"), "°C")),
            ("Målt COP nu", _fmt(s.get("measured_cop"))),
            ("Kilde", f'<span class="badge" style="color:{colour}">{_esc(label)}</span>'),
            ("Opslagsmetode", f"<code>{_esc(lookup.detail)}</code>"),
            ("Lært værdi", _esc(learned)),
            ("Sidste læring", _esc(s.get("learn_note", "—"))),
            ("Sidste cyklus", _esc(s.get("last_run", "—"))),
        ]
        dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)

        body = (
            "<h1>Aktuel COP</h1>"
            f'<p class="sub">{_esc(s.get("note", ""))}</p>'
            f'<div class="card"><div class="big">{lookup.cop:.2f}</div>'
            f'<div class="sub" style="margin:0">{_esc(label)} · {_esc(lookup.detail)}</div></div>'
            + _selfcheck_section(s, self._logbook() if self._logbook else None)
            + f'<h2>Detaljer</h2><div class="card"><dl>{dl}</dl></div>'
            + _price_section(s)
        )
        return _page("Nu", "now", body)

    async def tank(self, _request: web.Request) -> web.Response:
        status = self._status()
        buffer = status.get("tank")

        if buffer is None:
            return _page(
                "Lager",
                "tank",
                "<h1>Varmelager</h1><p class='sub'>Ingen af tankfølerne svarer "
                "endnu. Tjek entity-id'erne i add-on-konfigurationen.</p>",
            )

        cards = []
        for t in buffer.tanks:
            bands = []
            for label, temp in (("Top", t.top), ("Midt", t.mid), ("Bund", t.bottom)):
                if temp is None:
                    bands.append(f'<div class="layer none"><span>{label}</span><b>—</b></div>')
                else:
                    bands.append(
                        f'<div class="layer" style="background:{_temp_colour(temp)}">'
                        f"<span>{label}</span><b>{temp:.1f}°</b></div>"
                    )
            foot = [
                ("Afgang", _fmt(t.outlet, "°C", 1)),
                ("Lagdeling", _fmt(t.spread, "K", 1)),
                ("Middel", _fmt(t.mean_temp, "°C", 1)),
                ("Lagret", f"{t.stored_kwh(buffer.reference):.1f} kWh" if t.covered else "—"),
            ]
            cards.append(
                f'<div class="tank"><h3>Tank {_esc(t.name)}</h3>'
                f'<div class="vessel">{"".join(bands)}</div>'
                f'<dl class="foot">'
                + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in foot)
                + "</dl></div>"
            )

        rows = [
            ("Plads til varmepumpe", f"{buffer.headroom_kwh:.1f} kWh"),
            (
                "Plads i alt",
                f"{buffer.peak_headroom_kwh:.1f} kWh"
                f" <span style='color:var(--muted)'>solvarme og ACthor,"
                f" op til {buffer.peak_ceiling:.0f} °C</span>",
            ),
            ("Fyldning", _fmt(buffer.charge_percent, "%", 0)),
            ("Middeltemperatur", _fmt(buffer.mean_temp, "°C", 1)),
            ("Leverer op til", _fmt(buffer.deliverable, "°C", 1)),
            ("Ubalance mellem tanke", _fmt(buffer.imbalance, "K", 1)),
            ("Følere der svarer", f"{buffer.sensor_count} af {3 * len(buffer.tanks)} i dybden"),
            ("Regnet over", f"{buffer.reference:.0f}–{buffer.ceiling:.0f} °C"),
        ]
        dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)

        # En stor forskel mellem tankene er kun værd at sige noget om hvis
        # den er en fejl. Lades de i rækkefølge, er forskellen netop det
        # ventilen er sat til at lave, og så står tallet i tabellen - det
        # er rigeligt. At forklare anlægget for den der har bygget det, er
        # støj, og støj der står hver gang bliver til støj man ikke ser.
        warn = ""
        if (
            buffer.imbalance is not None
            and buffer.imbalance > 5
            and not buffer.imbalance_is_by_design
        ):
            warn = (
                f'<p class="legend warn">Tankene står {buffer.imbalance:.1f} K fra '
                "hinanden, og tank 1 er ladet så langt varmepumpen kan tage "
                "den. Rækkefølgen er altså kørt til ende uden at forskellen "
                "rettede sig — det peger på flowet, ikke på varmen.</p>"
            )

        body = (
            "<h1>Varmelager</h1>"
            f'<p class="sub">{buffer.sensor_count} dybdefølere i {len(buffer.tanks)} tanke · '
            f"{sum(t.liters for t in buffer.tanks):.0f} liter</p>"
            f'<div class="card"><div class="big">{buffer.stored_kwh:.1f} kWh</div>'
            '<div class="sub" style="margin:0">brugbar varme over '
            f'{buffer.reference:.0f} °C</div></div>'
            f'<div class="tanks">{"".join(cards)}</div>'
            f'<h2>Samlet</h2><div class="card"><dl>{dl}</dl></div>{warn}'
            + _charge_card(
                status,
                self._options.dhw_usable_temp if self._options is not None else None,
                self._options.dhw_return_temp if self._options is not None else None,
            )
            + _balance_section(status.get("balance"), buffer, status)
            + _solar_section(status, buffer)
            + _vessel_section(status)
        )
        return _page("Lager", "tank", body)

    async def plan(self, request: web.Request | None) -> web.Response:
        note = ""
        if (
            request is not None
            and request.method == "POST"
            and self._on_charge is not None
        ):
            try:
                form = await request.post()
                note = self._on_charge(form.get("action") == "start")
            except Exception as exc:  # noqa: BLE001 - en knap må ikke give en 500
                # Den 16. september gav knappen en 500 på anlægget, som ikke
                # kunne genskabes lokalt. En fejl her skal stå på siden - med
                # hvor den skete - og i loggen, ikke gemme sig bag «Server got
                # itself in trouble».
                log.exception("knappen på plan-siden fejlede")
                note = f"knappen fejlede: {_where(exc)}"

        status = self._status()
        rows = status.get("projection") or []
        decision = status.get("decision")
        heading = self._plan_head(note)

        if not rows:
            return _page(
                "Plan",
                "plan",
                f"{heading}<p class='sub'>Ingen plan endnu. "
                "Kildevalget står stadig — det kræver ingen plan.</p>"
                + self._rules(status, decision)
                + (_price_section(status) if status.get("price_now") else ""),
            )

        top = max(r.electricity for r in rows) or 1.0

        # Predbats rækker følger urets hele og halve timer, og den første er
        # den vi står midt i — den er altså kortere end en halv time. Derfor
        # rundes der ned til slottets begyndelse i stedet for at regne fra nu,
        # ellers ville tabellen vise 14:17, 14:47, 15:17.
        clock_now = datetime.now().astimezone()
        start = clock_now.replace(
            minute=0 if clock_now.minute < 30 else 30, second=0, microsecond=0
        )
        left = 30 - (clock_now.minute % 30)

        # Varmepumpen er default. En række hvor den bare kører videre, skal
        # ikke fortælle en historie om prissætning - der blev jo ikke gjort
        # noget. Den fulde begrundelse hører hjemme hvor noget ændrer sig:
        # når kilden skifter, når vi står i rækken, eller når den er den
        # planlæggeren regner imod.
        # Hvorfor der lades, er ikke det samme som hvornår. Er den dyre time
        # dyr fordi strømmen koster mere, eller fordi vi *eksporterer* der og
        # dermed giver afkald på en indtægt? De to fører til samme
        # handling nu, men de er ikke samme historie, og forskellen er den
        # brugeren skal kunne se uden at læse hele tabellen.
        target = next((r for r in rows if r.target), None)
        cells = []
        previous_source = None
        for row in rows:
            changed = previous_source is not None and row.source != previous_source
            previous_source = row.source
            if row.charging:
                # Kort og godt, som Predbats egen plan. Hvorfor der lades,
                # står på målrækken; her står bare at der bliver ladet.
                why = f"{row.power} · lad op"
            elif row.now:
                why = f"{row.power} · {_now_note(decision, target)}"
            elif changed:
                # Kilden skifter. Det er det eneste sted i tabellen hvor der
                # sker noget, og så skal der stå hvad - ikke hvilke to tal
                # der blev sammenlignet.
                why = f"{row.power} · {_switch_note(row)}"
            elif row.target:
                # Grundlaget med, så hele kolonnen kan skimmes efter hvor
                # prisen kommer fra - også på den række der forklarer
                # hvorfor der lades.
                why = f"{row.power} · dyreste time, der regnes herimod"
            else:
                # Kilden, og kun den. Her stod et forsøg på at skrive
                # begrundelsen med - "batteri · købes tilbage" - så en dyr
                # batterirække kunne forklare sig selv. Men en række der
                # skal læses, er en række der ikke bliver skimmet, og
                # kolonnen skal kunne skimmes: hvor kommer strømmen fra.
                # Prisen står ved siden af og siger resten; hele
                # regnestykket står i fejlsøgningsfilen.
                why = row.power
            clock = (start + timedelta(minutes=row.minutes)).strftime("%H:%M")
            width = max(2.0, 100 * row.electricity / top)
            colour = _SOURCE_INK["varmepumpe" if row.source == "varmepumpe" else "pillefyr"]

            mark = ""
            if row.now:
                # Hvor længe der er tilbage af den halvtime vi står i — altså
                # hvor længe prisen holder.
                mark = f'<span class="tag">nu · {left} min</span>'
            elif row.target:
                mark = '<span class="tag target">hertil</span>'

            cells.append(
                f'<tr class="{"now" if row.now else ""}">'
                f"<td class=\"clock\">{clock}{mark}</td>"
                f'<td class="bar"><span style="width:{width:.0f}%;'
                f'background:{colour}"></span>'
                f"<b>{row.electricity:.2f}</b></td>"
                f"<td class=\"raw\">{_fmt(row.import_price, '', 2)}</td>"
                f"<td class=\"raw\">{_fmt(row.export_price, '', 2)}</td>"
                f"<td class=\"raw\">{_fmt(row.soc_percent, '%', 0)}</td>"
                f'<td class="raw">{_esc(row.state) or "—"}</td>'
                f"<td>{_fmt(row.heat_price, '', 2)}</td>"
                f"<td class=\"raw\">{_fmt(row.outdoor_temp, '°', 1)}</td>"
                f'<td style="color:{colour};font-weight:600">'
                f"{_esc(row.source)}</td>"
                f'<td class="why">{_highlight_basis(why)}</td></tr>'
            )

        head = (
            "<thead><tr><th>Tid</th><th>Marginal</th><th>Import</th>"
            "<th>Eksport</th><th>SOC</th><th>Plan</th><th>Varme</th>"
            "<th>Ude</th><th>Kilde</th><th>Hvorfor</th></tr></thead>"
        )
        summary = _decision_banner(decision, status.get("command"))
        hours = rows[-1].minutes / 60

        body = (
            f"{heading}"
            f'<p class="sub">{len(rows)} halvtimer frem, {hours:.0f} timer · '
            "priserne er Predbats, COP fremad regnes på vejrudsigten</p>"
            f"{summary}"
            f"{self._rules(status, decision)}"
            f'<div class="scroll"><table class="plan">{head}'
            f"<tbody>{''.join(cells)}</tbody></table></div>"
            '<p class="legend">Alle priser i kr/kWh. <b>Marginal</b> er hvad en ekstra kilowatt-time reelt koster i den time — den er hverken import eller eksport, men den af dem der gælder, og «hvorfor» siger hvilken. <b>SOC</b> og <b>Plan</b> er planens egne: ladetilstanden og hvad Predbat har tænkt sig, så det kan ses hvorfor strømmen kommer hvor den kommer fra — «holdchrg» er afladning slået fra, og så køber huset fra nettet. <b>Ude</b> er den temperatur COP er regnet på: målt i nu-rækken, ellers vejrudsigten korrigeret til BT1. Jo koldere, jo lavere COP og jo dyrere varme ved samme strømpris, så en billig time kan godt gå til pillefyret, hvis den er kold nok. Bjælken viser marginalen i forhold til den dyreste time i vinduet. «Hertil» markerer den time planlæggeren regner imod, og «lad op» de halvtimer opladningen ventes at ligge i — en hensigt der regnes forfra hvert minut, ikke et skema.</p>'
        )
        return _page("Plan", "plan", body)

    def _rules(self, status: dict[str, Any], decision: Any) -> str:
        """Regelkortet - over plantabellen, så det er det første man ser."""
        charge = self._charge_plan() if self._charge_plan is not None else None
        return _rules_card(decision, charge, status.get("charge_rules"))

    def _plan_head(self, note: str = "") -> str:
        """Overskriften med knappen til en manuel opladning i højre hjørne.

        Kører der en opladning - startet med knappen eller lagt af
        planlæggeren - bliver knappen til «Stop». Svaret fra et tryk står
        under knappen, og ellers hvad opladningen er i gang med.
        """
        title = "<h1>Plan</h1>"
        if self._on_charge is None or self._charge_plan is None:
            return f'<div class="head">{title}</div>'
        charge = self._charge_plan()
        if charge.running(time.time()):
            button = (
                '<button class="plain" name="action" value="stop">'
                "Stop opladning</button>"
            )
            hint = note or charge.note
        else:
            button = '<button name="action" value="start">Lad op nu</button>'
            hint = note or "lader til lageret er fuldt"
        return (
            f'<div class="head">{title}'
            f'<form method="post" action="./plan">{button}'
            f'<p class="hint">{_esc(hint)}</p></form></div>'
        )

    async def usage(self, _request: web.Request) -> web.Response:
        """Forbruget: hvad der er gået ud af lageret i dag og de sidste døgn."""
        status = self._status()
        model = self._house_load() if self._house_load is not None else None
        counter = self._usage() if self._usage is not None else None

        if model is None:
            return _page(
                "Forbrug",
                "usage",
                "<h1>Forbrug</h1><p class='sub'>Ingen måling endnu.</p>",
            )

        cards = [
            ("Lige nu", _fmt(status.get("house_load_kw"), "kW", 2)),
            ("Forbrugskurven", _fmt(status.get("house_load_curve_kw"), "kW", 2)),
            ("Kurvepunkter", f"{model.curve.point_count}"),
        ]
        if model.bias_kw is not None:
            cards.append(("Mod flowmåleren", f"{model.bias_kw:+.2f} kW i gennemsnit"))
        if status.get("pellet_load"):
            # Det Predbat får lagt til husets måler - se pelletload.py.
            cards.append(("Pillefyr som el", _esc(status["pellet_load"])))
        dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in cards)

        body = (
            "<h1>Forbrug</h1>"
            '<p class="sub">Varmen <em>ud af lageret</em> — ikke den varmepumpen '
            "lavede. Pumpen kan fylde tankene om formiddagen til en aften hvor "
            "den står stille, og et regnskab på produktionen ville lægge "
            "aftenens bad om formiddagen.</p>"
            f"{_today_card(counter)}"
            f"{_usage_chart(counter)}"
            f'<h2>Husets træk</h2><div class="card"><dl>{dl}</dl></div>'
            f"{_history_chart(model.history)}"
            f'<p class="legend">{_esc(model.note)}</p>'
        )
        return _page("Forbrug", "usage", body)

    async def ledger(self, _request: web.Request) -> web.Response:
        """Regnskabet: hvad opladningerne kostede, og hvad de sparede."""
        ledger = self._ledger() if self._ledger is not None else None
        return _page("Regnskab", "ledger", _ledger_body(ledger, time.time()))

    async def vp_backtest(self, _request: web.Request) -> web.Response:
        """VP-prognosen mod varmepumpens målte strøm - se vpbacktest.py."""
        return _page("Prognose mod målt", "vp_backtest", _vp_backtest_body(self._status()))

    async def curve(self, _request: web.Request) -> web.Response:
        curve = self._curve() if self._curve is not None else None

        if curve is None or curve.point_count < 2:
            return _page(
                "Varmekurve",
                "curve",
                "<h1>Varmekurve</h1><p class='sub'>For få punkter til at tegne "
                "en kurve endnu.</p>",
            )

        temps = curve.outdoor_temps
        lo, hi = temps[0], temps[-1]
        setpoints = [curve.point(u).setpoint for u in temps]
        ymin = math.floor(min(setpoints)) - 2
        ymax = math.ceil(max(setpoints)) + 2

        width, height = 720, 300
        left, right, top, bottom = 46, 14, 14, 34

        def sx(outdoor: float) -> float:
            return left + (outdoor - lo) / (hi - lo) * (width - left - right)

        def sy(temp: float) -> float:
            return top + (ymax - temp) / (ymax - ymin) * (height - top - bottom)

        grid = []
        for value in range(ymin, ymax + 1):
            if value % 5:
                continue
            y = sy(value)
            grid.append(
                f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" '
                'stroke="currentColor" stroke-opacity=".13"/>'
                f'<text x="{left - 7}" y="{y + 3.5:.1f}" text-anchor="end" '
                'font-size="10" fill="currentColor" opacity=".55">'
                f"{value}</text>"
            )

        ticks = []
        for outdoor in temps:
            if outdoor % 5:
                continue
            ticks.append(
                f'<text x="{sx(outdoor):.1f}" y="{height - bottom + 17}" '
                'text-anchor="middle" font-size="10" fill="currentColor" '
                f'opacity=".55">{outdoor}</text>'
            )

        # Linjen er den kurve opslagene bruger - holdt faldende. Prikkerne er
        # de lærte punkter, så et punkt der stikker op, stadig kan ses.
        line = " ".join(f"{sx(u):.1f},{sy(curve.predict(u)):.1f}" for u in temps)
        dots = []
        for outdoor in temps:
            point = curve.point(outdoor)
            # Punkter med få målinger tegnes svagt, så tynde steder ses.
            alpha = min(1.0, 0.28 + point.count / 300)
            dots.append(
                f'<circle cx="{sx(outdoor):.1f}" cy="{sy(point.setpoint):.1f}" r="3.2" '
                f'fill="{_CURVE_INK}" opacity="{alpha:.2f}">'
                f"<title>Ude {outdoor} °C: setpunkt {point.setpoint:.1f} °C, "
                f"n={point.count:.0f}</title></circle>"
            )

        chart = (
            f'<svg viewBox="0 0 {width} {height}" role="img" '
            'aria-label="UVR-ens varmekurve: fremløbssetpunkt som funktion af '
            'udetemperatur, med antal målinger bag hvert punkt">'
            f'{"".join(grid)}'
            f'<polyline points="{line}" fill="none" stroke="{_CURVE_INK}" '
            'stroke-width="2" stroke-linejoin="round"/>'
            f'{"".join(dots)}{"".join(ticks)}'
            f'<text x="{left}" y="{height - 4}" font-size="10" fill="currentColor" '
            'opacity=".55">udetemperatur °C</text></svg>'
        )

        # Selve pointen: kurven plus COP-tabellen giver et gæt på COP ved en
        # udetemperatur vi endnu ikke har haft — det en vejrudsigt skal bruge.
        table = self._table()
        rows = []
        for outdoor in range(lo, hi + 1):
            if outdoor % 5:
                continue
            setpoint = curve.predict(outdoor)
            if setpoint is None:
                continue
            lookup = table.lookup(setpoint, outdoor)
            label, colour = _SOURCE_LABEL.get(lookup.source, (lookup.source, "#888"))
            rows.append(
                f"<tr><td>{outdoor} °C</td><td>{setpoint:.1f} °C</td>"
                f"<td>{lookup.cop:.2f}</td>"
                f'<td style="color:{colour}">{_esc(label)}</td>'
                f"<td>{curve.confidence(outdoor):.0f}</td></tr>"
            )

        status = self._status()
        now_rows = [
            ("Udetemperatur nu", _fmt(status.get("outdoor_temp"), "°C", 1)),
            ("Udsigten mod BT1", _esc(status.get("outdoor_bias_note") or "—")),
            ("Setpunkt nu", _fmt(status.get("flow_temp"), "°C", 1)),
            ("Kurven forudsiger", _fmt(status.get("predicted_setpoint"), "°C", 1)),
            ("Målt fremløb, centralvarme", _fmt(status.get("flow_measured"), "°C", 1)),
            ("Varmepumpe frem, BT12", _fmt(status.get("hp_flow"), "°C", 1)),
            ("Varmepumpe retur, BT3", _fmt(status.get("hp_return"), "°C", 1)),
            ("Løft over kondensator", _fmt(status.get("hp_lift"), "K", 1)),
            ("Tilstand", _esc(status.get("mode") or "—")),
            ("Sidste kurvelæring", _esc(status.get("curve_note") or "—")),
        ]
        dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in now_rows)

        body = (
            "<h1>Varmekurve</h1>"
            f'<p class="sub">{curve.point_count} punkter fra {lo} til {hi} °C ude · '
            f"{curve.sample_count:.0f} målinger bag · varmtvand ved "
            f"{curve.dhw_setpoint:.0f} °C er holdt udenfor</p>"
            f'<div class="card">{chart}</div>'
            f'<h2>Nu</h2><div class="card"><dl>{dl}</dl></div>'
            "<h2>Forudsagt COP</h2>"
            '<div class="scroll"><table style="font-size:13px">'
            "<thead><tr><th>Ude</th><th>Setpunkt</th><th>COP</th>"
            "<th>Kilde</th><th>n</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
            '<p class="legend">Kurven oversætter en vejrudsigt til et fremløb, og '
            "COP-tabellen oversætter fremløbet til en virkningsgrad. Sammen er de "
            "det, en blokplan skal bruge for at vide hvad varmen kommer til at koste "
            "i morgen.</p>"
        )
        return _page("Varmekurve", "curve", body)

    async def debug(self, _request: web.Request) -> web.Response:
        """Hele tilstanden som én fil, til at sende videre eller gemme.

        Der er ingen hemmeligheder i den: indstillingerne rummer entity-id'er
        og en LAN-adresse, mens tokens kommer fra miljøet og aldrig herind.
        """
        status = {k: _plain(v) for k, v in self._status().items()}
        table = self._table()
        payload: dict[str, Any] = {
            "version": VERSION,
            "hentet_kode": selfupdate.current(),
            "tidspunkt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "status": status,
            # BT12-tabellen, og setpunkt-tabellen den falder tilbage på.
            "cop_tabel": table.to_raw(),
            "cop_celler": table.cell_count,
            "cop_målinger": round(table.sample_count),
            "cop_tabel_setpunkt": (
                table.fallback.to_raw() if table.fallback is not None else None
            ),
        }
        if self._curve is not None:
            payload["varmekurve"] = self._curve().to_raw()
        if self._options is not None:
            payload["indstillinger"] = _plain(self._options)
        if self._journal is not None:
            payload["log"] = self._journal.dump()
        # Regnskabet, ordrevagten og logbogens sidste døgn. Regnskabet stod
        # kun i /data på boksen og kunne ikke hentes uden at skrabe siden.
        if self._ledger is not None:
            ledger = self._ledger()
            if ledger is not None:
                payload["regnskab"] = ledger.to_raw()
        if self._follow is not None:
            payload["ordre"] = self._follow().to_raw()
        if self._logbook is not None:
            payload["logbog"] = self._logbook().light()
        if self._selftrain is not None:
            payload["selvtræning"] = self._selftrain()

        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M")
        return web.Response(
            text=json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            content_type="application/json",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="varmeopt-{stamp}.json"'
            },
        )

    async def logbook_file(self, _request: web.Request) -> web.Response:
        """Hele logbogen fra ``/data``, som den ligger - til efterprøvning.

        Debug-filen har kun det sidste døgn og uden plan, udsigt og
        VP-prognose. Resten lå i add-on'ens ``/data``, som hverken Samba
        eller SSH når uden omveje. Filen læses i en tråd, for den er nogle
        megabyte. En halvt skrevet sidste linje kommer med som den er;
        ``read_rows`` springer den over.
        """
        book = self._logbook() if self._logbook is not None else None
        path = getattr(book, "path", None)
        if path is None:
            return web.Response(status=404, text="logbogen føres ikke", charset="utf-8")
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            return web.Response(status=404, text="logbogen er tom endnu", charset="utf-8")
        except OSError as exc:
            log.warning("logbogen kunne ikke hentes: %s", exc)
            return web.Response(
                status=500, text=f"logbogen kunne ikke læses: {exc}", charset="utf-8"
            )
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M")
        return web.Response(
            body=data,
            content_type="application/x-ndjson",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="varmeopt-logbog-{stamp}.jsonl"'
            },
        )

    async def standby(self, request: web.Request) -> web.Response:
        """Ståtabsmålingen: forklaring, knap og de målinger der er taget."""
        note = ""
        if request.method == "POST" and self._on_standby is not None:
            form = await request.post()
            note = self._on_standby(form.get("action") == "start")

        test = self._standby() if self._standby is not None else None
        if test is None:
            return _page("Ståtab", "standby", "<h1>Ståtab</h1><p>Ikke tilgængelig.</p>")

        s = self._status()
        buffer = s.get("tank")
        running = test.armed
        button = (
            '<button name="action" value="stop">Stop målingen</button>'
            if running
            else '<button name="action" value="start">Start målingen</button>'
        )

        rows = [
            ("Tilstand", "<b>måler</b>" if running else "står stille"),
            ("Status", _esc(s.get("standby") or test.note)),
            (
                "Middeltemperatur",
                _fmt(buffer.mean_temp, "°C") if buffer is not None else "—",
            ),
            ("Rumtemperatur", _fmt(s.get("room_temp"), "°C")),
            (
                "Tabskoefficient",
                _fmt(test.ua_w_per_k, " W/K", 1) if test.ua_w_per_k is not None else "—",
            ),
            (
                "Ståtab lige nu",
                _fmt(s.get("standby_loss_kw"), " kW", 3)
                if s.get("standby_loss_kw") is not None
                else "—",
            ),
        ]
        dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)

        if test.windows:
            body_rows = "".join(
                f"<tr><td>{_esc(w.date)}</td><td>{w.hours:.1f} t</td>"
                f"<td>{w.delta_k:.1f} K</td><td>{w.loss_kw * 1000:.0f} W</td>"
                f"<td>{w.ua_w_per_k:.1f} W/K</td></tr>"
                for w in test.windows
            )
            table = (
                "<h2>Målinger</h2><table><thead><tr><th>Dato</th><th>Længde</th>"
                "<th>Over rummet</th><th>Tab</th><th>Koefficient</th></tr></thead>"
                f"<tbody>{body_rows}</tbody></table>"
            )
        else:
            table = "<h2>Målinger</h2><p class=sub>Ingen endnu.</p>"

        body = (
            "<h1>Ståtab</h1>"
            "<p class=sub>Lageret taber varme til rummet hele tiden, og det tal "
            "er det ene led der kan vende fortegnet på en for-opladning: varme "
            "der lades ind klokken fire og bruges klokken ni, har fem timer til "
            "at sive ud.</p>"
            "<p class=sub><b>Sådan måles det.</b> Sluk cirkulationspumpen til "
            "huset, så du selv ved at der hverken går noget ind eller ud — "
            "flowmåleren kan vise nul ved strømme op mod 100 l/h, så dens nul "
            "er ikke et bevis. Tryk så start. Tryk stop om morgenen. Kører en "
            "varmekilde undervejs, begynder vinduet forfra af sig selv.</p>"
            "<p class=sub>Én nat er nok: tabet er proportionalt med forskellen "
            "til rummet, så et enkelt vindue giver koefficienten i W/K direkte. "
            "Flere nætter ved forskellig tanktemperatur gør den bedre.</p>"
            + (f'<p class="sub"><b>{_esc(note)}</b></p>' if note else "")
            + f"<dl>{dl}</dl>"
            + f'<form method="post">{button}</form>'
            + table
        )
        return _page("Ståtab", "standby", body)

    async def system(self, request: web.Request) -> web.Response:
        note = ""
        if request.method == "POST":
            note = (
                await self._update()
                if self._update is not None
                else "Selvopdatering er ikke tilgængelig i denne udgave."
            )

        # GitHub spørges kun når der bliver bedt om det. Et opslag pr.
        # sidevisning ville brænde den uautentificerede kvote på en time.
        latest = "Ikke tjekket"
        if request.query.get("check") and self._check is not None:
            revision = await self._check()
            if revision is None:
                latest = "GitHub svarede ikke"
            elif revision.sha == selfupdate.current():
                latest = f"{revision.short} — du har den nyeste"
            else:
                latest = f"{revision.short} — {_esc(revision.message)}"

        command = self._status().get("command")
        running = selfupdate.current()
        rows = [
            (
                "Styring",
                (
                    f'<b style="color:{_SOURCE_INK.get(command.source, "")}">'
                    f"STYRER {_esc((command.source or '').upper())}</b>"
                    if command is not None and command.acting
                    else "<b>styrer ikke</b>"
                )
                + (f' <span style="color:var(--muted)">{_esc(command.reason)}</span>'
                   if command is not None else ""),
            ),
            ("Add-on-version", _esc(VERSION)),
            (
                "Kører kode fra",
                "master, hentet her" if selfupdate.running_downloaded() else "add-on-imaget",
            ),
            ("Hentet udgave", _esc(running[:8]) if running else "ingen"),
            ("Nyeste på master", latest),
        ]
        dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)

        body = (
            "<h1>System</h1>"
            '<p class="sub">Hent nyeste kode direkte fra master uden at vente på '
            "at add-on-butikken opdager et push.</p>"
            + (f'<p class="note">{_esc(note)}</p>' if note else "")
            + f'<div class="card"><dl>{dl}</dl></div>'
            '<div class="actions">'
            '<form method="get" action="./system">'
            '<input type="hidden" name="check" value="1">'
            '<button class="plain" type="submit">Tjek master</button></form>'
            '<form method="post" action="./system">'
            '<button type="submit">Hent nyeste og genstart</button></form>'
            '<form method="get" action="./debug.json">'
            '<button class="plain" type="submit">Hent fejlsøgningsfil</button>'
            '</form>'
            '<form method="get" action="./logbook.jsonl">'
            '<button class="plain" type="submit">Hent logbogen</button>'
            '</form>'
            "</div>"
            '<p class="legend">Henter kun Python-koden. Nye indstillinger, nye '
            "pakker og ændringer i Dockerfilen hører til add-on-imaget og kræver "
            "stadig en almindelig opdatering gennem butikken.</p>"
        )
        return _page("System", "system", body)

    async def cop(self, _request: web.Request) -> web.Response:
        table = self._table()
        flows = table.flow_temps
        # Tabellen læres på varmepumpens eget fremløb, BT12. Setpunkt-tabellen
        # svarer hvor den endnu ikke ved nok, og det skal kunne ses.
        fallback = table.fallback
        fallback_note = (
            '<p class="legend">Læres på varmepumpens eget fremløb (BT12). '
            f"Setpunkt-tabellen bruges som fald: {fallback.cell_count} celler, "
            f"{fallback.sample_count:.0f} målinger.</p>"
            if fallback is not None
            else ""
        )

        if not flows:
            return _page(
                "COP-tabel",
                "cop",
                "<h1>COP-tabel</h1><p class='sub'>Tabellen er tom.</p>" + fallback_note,
            )

        outdoors = sorted({o for f in flows for o in table.row(f)})

        head = "".join(f"<th>{o}</th>" for o in outdoors)
        rows = []
        for f in reversed(flows):
            row = table.row(f)
            cells = []
            for o in outdoors:
                cell = row.get(o)
                if cell is None:
                    cells.append("<td></td>")
                    continue
                # Gennemsigtighed efter belægning: tynde celler skal se tynde
                # ud, så hullerne i dækningen springer i øjnene.
                alpha = min(1.0, 0.25 + cell.count / 20)
                cells.append(
                    f'<td style="background:{_cop_colour(cell.cop)};opacity:{alpha:.2f};'
                    f'color:#fff" title="F{f}° U{o}°: COP {cell.cop:.2f}, n={cell.count:.0f}">'
                    f"{cell.cop:.1f}</td>"
                )
            rows.append(f"<tr><th>{f}°</th>{''.join(cells)}</tr>")

        body = (
            "<h1>Indlært COP</h1>"
            f'<p class="sub">{table.cell_count} celler · {table.sample_count:.0f} målinger · '
            f"fremløb {min(flows)}–{max(flows)} °C · ude {min(outdoors)}–{max(outdoors)} °C</p>"
            '<div class="scroll"><table><thead><tr><th>F \\ U</th>'
            f"{head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
            '<p class="legend">'
            f'<span><span class="swatch" style="background:{_cop_colour(2.0)}"></span>COP 2,0</span>'
            f'<span><span class="swatch" style="background:{_cop_colour(3.75)}"></span>COP 3,8</span>'
            f'<span><span class="swatch" style="background:{_cop_colour(5.5)}"></span>COP 5,5</span>'
            "<span>Blegere farve = færre målinger bag tallet</span></p>"
            f"{fallback_note}"
        )
        return _page("COP-tabel", "cop", body)


def _plain(value: Any) -> Any:
    """Gør vilkårlig tilstand til noget json kan skrive.

    Dataklasser foldes ud, modeller har deres eget ``to_raw``, og alt andet
    ender som tekst frem for at vælte hele filen. En fejlsøgningsfil der ikke
    kan hentes fordi ét felt var mærkeligt, er værdiløs.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {k: _plain(v) for k, v in dataclasses.asdict(value).items()}
    if hasattr(value, "to_raw"):
        try:
            return value.to_raw()
        except Exception:
            return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    return str(value)


# Kilden står nu som sit eget felt på rækken (``Projection.power``), og
# skærmen læser den derfra. Før blev den udledt ved at klippe begrundelsen
# ved det første kolon - det virkede, så længe hver eneste begrundelse
# huskede at starte med et kildeord, og det gjorde "balanceret" ikke.


# Nettet er den dyre vej: der er hverken batteri eller sol til at dække, og
# hver kilowatt-time køber vi til fuld importpris. Den skal kunne ses på
# een gang henover en tabel med fireogtyve rækker.
_NET_INK = "#c0392b"


def _now_note(decision: Any, target: Any) -> str:
    """Hvad der sker lige nu — det er den eneste række hvor noget besluttes."""
    if decision is None:
        return "afventer"
    if decision.charge:
        return _charge_because(target)
    return "ingen grund til at lade op nu"


def _switch_note(row: Any) -> str:
    """Hvad skiftet betyder, og hvad der driver det.

    Prisen bag skiftet står i varmekolonnen ved siden af. Her hører
    handlingen hjemme: hvilken kilde der overtager, og hvad der gjorde den
    anden for dyr — for de tre grunde er ikke ens. At strømmen koster meget
    er noget andet end at den kunne sælges, og noget andet end at batteriet
    er tomt for billig energi.
    """
    if row.source != "pillefyr":
        return "tilbage på varmepumpen"
    # Eksport er ikke en kilde men en grund: strømmen kommer fra batteriet
    # eller solen, og det der gør den dyr, er at den kunne være solgt.
    if row.reason.startswith("eksport"):
        return "skifter til pillefyr, strømmen sælges hellere"
    if row.power == "batteri":
        return "skifter til pillefyr, batteriet er for dyrt"
    return "skifter til pillefyr, VP er for dyr"


def _charge_because(target: Any) -> str:
    """Hvorfor den dyre time er dyr — det er grunden til at der lades nu.

    Prisen kan være høj af to helt forskellige grunde, og de fører til
    samme handling men ikke samme historie: enten koster strømmen mere, eller
    også sælger vi på det tidspunkt, og så er varmen dyr fordi den koster
    en indtægt vi ellers ville have haft.
    """
    if target is None:
        return "lader op mod dyrere varme"
    if target.reason.startswith("eksport"):
        return "lader op mod eksport senere"
    if target.power == "batteri":
        return "lader op mod dyrere batteri"
    return "lader op mod dyrere strøm"


def _highlight_basis(why: str) -> str:
    """Sæt «net» i rødt. Resten står som det er."""
    text = _esc(why)
    lowered = text.lower()
    if not lowered.startswith("net"):
        return text
    head = text[:3]
    return f'<span style="color:{_NET_INK};font-weight:600">{head}</span>{text[3:]}'


def _held_source(decision: Any, command: Any) -> tuple[str, str]:
    """Den kilde der står på entiteten, og teksten der forklarer den.

    Skærmen skal vise det samme som ``sensor.varmeopt_beslutning``. Stod
    der planlæggerens rå svar her, ville UI'et og entiteten sige hver sit
    i hvert minut hvor vagten holder.
    """
    raw = decision.source
    if command is None or command.source is None or command.source == raw:
        return raw, decision.reason
    return command.source, f"{decision.reason} — {command.reason}"


def _rules_card(decision: Any, charge: Any, settings: dict[str, Any] | None) -> str:
    """Reglerne for opladningen, med en prik ud for dem der gælder nu.

    Opladningen styres af mange regler efterhånden, og det var svært at se
    hvilken der afgjorde den. Den 18. oktober kørte en blok fire timer på
    batteriets strøm, og intet på siden sagde hvorfor. Prikkerne sættes på
    regelkoderne - ``Decision.rule`` og ``ChargePlan.rule`` - ikke på
    ordlyden af en begrundelse, så en omformulering ikke flytter dem.
    """
    settings = settings or {}
    d_rule = getattr(decision, "rule", None)
    c_rule = getattr(charge, "rule", None)
    block = getattr(charge, "block", None)
    last = getattr(charge, "last_end", None)
    last_code = last.get("code") if isinstance(last, dict) else None
    dhw = getattr(decision, "dhw_short_kwh", None)
    space = getattr(decision, "space_short_kwh", None)

    def number(key: str, fmt: str) -> str:
        value = settings.get(key)
        if not _finite_number(value):
            return "?"
        # «d» vil have et heltal; en indstilling kan komme som 2.0.
        return format(int(value) if fmt == "d" else value, fmt)

    def clock(hour: float) -> str:
        # Fristen kan være en halv time - 16,5 er 16:30, ikke 16.
        whole = int(hour)
        minutes = int(round((hour - whole) * 60))
        return f"{whole:02d}:{minutes:02d}"

    def line(text: str, on: bool, value: str = "") -> str:
        small = f"<small>{_esc(value)}</small>" if value else ""
        dot = "●" if on else "○"
        cls = "rule on" if on else "rule"
        return f'<div class="{cls}"><span class="dot">{dot}</span>{_esc(text)}{small}</div>'

    running = c_rule in ("running", "manual")
    # Holder blokken sit eget svar - den kører eller er lagt - er
    # planlæggerens nej ikke det der gælder. Uden det stod «Gevinst under 1
    # kr» og «Kører» markeret på samme tid, og man læste det som om
    # gevinsten stoppede en opladning der kørte (gennemgangen den 18.
    # oktober). Planens nej står stadig, men som «planen siger nu».
    held = c_rule in ("running", "manual", "waiting")
    # Blokken afviser selv, hvad planlæggeren beder om.
    refused = c_rule in (
        "covered",
        "covered_low",
        "below_min_runtime",
        "no_room_minutes",
        "no_grid_minutes",
        "dropped_battery",
    )
    # Den seneste slutning gælder kun som prik, indtil der sker noget nyt:
    # ingen blok, og ikke ældre end seks timer. Ellers hang prikken ved
    # «batteriet» fast i dagevis, også mens en ny blok kørte.
    fresh_end = (
        last_code is not None
        and block is None
        and _finite_number(last.get("at"))
        and time.time() - last["at"] < 6 * 3600
    )

    def plan_says(codes: tuple[str, ...], text: str, value: str = "") -> str:
        """Linje for planlæggerens nej: prik, eller «planen siger nu»."""
        if d_rule in codes and held:
            return line(text, False, "planen siger nu")
        return line(text, d_rule in codes, value)
    # Den lave opladning - kører, venter eller er planlæggerens valg nu.
    low_now = bool(
        (block is not None and getattr(block, "low", False))
        or getattr(decision, "low", False)
    )
    delivered = ""
    if running and block is not None:
        delivered = (
            "manuel"
            if block.manual
            else f"{block.delivered_kwh:.1f} af {block.kwh:.1f} kWh"
        )
    groups = [
        (
            "Hvad lades der til",
            [
                line(
                    f"Varmt vand over {number('dhw_temp', '.0f')}°",
                    bool(dhw and dhw > 0.01),
                    f"{dhw:.1f} kWh mangler" if dhw and dhw > 0.01 else "",
                ),
                line(
                    "Rumvarme i det dyre stræk",
                    bool(space and space > 0.01),
                    f"{space:.1f} kWh mangler" if space and space > 0.01 else "",
                ),
                line(
                    "Lavt, ved varmekurvens fremløb (lad op lav)",
                    low_now,
                    (
                        f"{block.temp:.1f}°"
                        if block is not None
                        and getattr(block, "low", False)
                        and _finite_number(getattr(block, "temp", None))
                        else ""
                    ),
                ),
                (
                    line(
                        f"Lageret fyldt kl. {clock(settings['store_full_by_hour'])}",
                        bool(getattr(decision, "deadline_on_the_clock", False)),
                    )
                    if _finite_number(settings.get("store_full_by_hour"))
                    and settings["store_full_by_hour"] >= 0
                    else line("Ingen fast frist på uret", False)
                ),
            ],
        ),
        (
            "Hvornår",
            [
                line(
                    "Kun fra nettet, når Predbat lader",
                    running
                    or c_rule == "waiting"
                    or (
                        d_rule in ("charge_now", "wait_grid", "wait_cheaper")
                        and not refused
                    ),
                ),
                line(
                    "Venter på en senere halvtime fra nettet",
                    d_rule == "wait_cheaper",
                ),
                line(
                    f"Bekræftes af {number('confirm_plans', 'd')} Predbat-beregninger",
                    c_rule == "waiting_predbat",
                ),
                line("Blokken er lagt og venter", c_rule == "waiting"),
            ],
        ),
        (
            "Hvorfor ikke",
            [
                plan_says(
                    ("no_dear", "margin_small", "grid_gain_small"),
                    "Ingen dyrere timer, eller for lille forskel pr. kWh",
                ),
                plan_says(
                    ("saving_small",),
                    f"Gevinst under "
                    f"{number('low_min_saving_kr' if low_now else 'min_saving_kr', '.2f')} kr",
                ),
                (
                    line(
                        f"Under ét minimumstræk ({number('min_runtime_minutes', '.0f')} min)",
                        True,
                    )
                    if c_rule in ("below_min_runtime", "no_room_minutes")
                    else plan_says(
                        ("below_min_need", "grid_below_min", "no_room"),
                        f"Under ét minimumstræk ({number('min_runtime_minutes', '.0f')} min)",
                    )
                ),
                (
                    line("Ingen halvtime fra nettet før fristen", True)
                    if c_rule in ("no_grid_minutes", "dropped_battery")
                    else plan_says(("no_grid",), "Ingen halvtime fra nettet før fristen")
                ),
                plan_says(("store_covers",), "Lageret rækker"),
                line(
                    "Allerede ladet op mod strækket — højst én blok til",
                    c_rule == "covered",
                ),
                line(
                    "Allerede ladet lavt op mod strækket — én lav pr. stræk",
                    c_rule == "covered_low",
                ),
            ],
        ),
        (
            "Blokken",
            [
                line("Kører, til lageret har målet", running, delivered),
                line(
                    "Stopper, hvis Predbat tager af batteriet "
                    f"({number('confirm_plans', 'd')} planer)",
                    fresh_end and last_code == "battery",
                ),
                line(
                    f"Højst {number('max_delivered_share', '.0f')} gange mængden",
                    fresh_end and last_code == "cap",
                ),
            ],
        ),
    ]
    body = "".join(
        f"<div><h3>{_esc(title)}</h3>{''.join(lines)}</div>" for title, lines in groups
    )
    end = ""
    if isinstance(last, dict) and _finite_number(last.get("at")):
        stamp = datetime.fromtimestamp(last["at"]).astimezone()
        today = datetime.now().astimezone().date()
        clock = stamp.strftime("%H:%M" if stamp.date() == today else "%d/%m %H:%M")
        end = (
            f'<p class="lastend">Seneste opladning sluttede kl. {clock} — '
            f"{_esc(last.get('why', ''))}</p>"
        )
    return f'<h2>Reglerne</h2><div class="card"><div class="rules">{body}</div>{end}</div>'


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
        and value not in (float("inf"), float("-inf"))
    )


def _decision_banner(decision: Any, command: Any = None) -> str:
    """Hvad den vil gøre, med det samme og med store bogstaver."""
    if decision is None:
        return ""
    source, reason = _held_source(decision, command)
    colour = _SOURCE_INK.get(source, "#8a8a82")
    extra = ""
    if decision.charge and decision.charge_kwh is not None:
        extra = (
            f'<div class="sub" style="margin:6px 0 0">Lad {decision.charge_kwh:.1f} kWh '
            f"op nu — {decision.saving_kr:.2f} kr at hente mod "
            f"{_when(decision.window_minutes)}</div>"
        )
    else:
        extra = '<div class="sub" style="margin:6px 0 0">Lader ikke op</div>'
    return (
        f'<div class="card"><div class="big" style="color:{colour}">'
        f"{_esc(source.upper())}</div>"
        f'<div class="sub" style="margin:0">{_esc(reason)}</div>{extra}</div>'
    )


def _price_section(status: dict[str, Any]) -> str:
    """Marginalprisen nu, og hvad varmen dermed koster."""
    price = status.get("price_now")
    if price is None:
        return ""

    heat = status.get("heat_price")
    pellet = status.get("pellet_price")
    decision = status.get("decision")

    rows = [
        ("Marginal elpris", f"{price.kr_per_kwh:.2f} kr/kWh"),
        ("Kommer fra", _esc(price.reason)),
        ("Varmepumpevarme", _fmt(heat, "kr/kWh", 3)),
        ("Pillevarme", _fmt(pellet, "kr/kWh", 3)),
    ]

    plan = status.get("plan")
    if plan is not None:
        for hours in (2, 4, 6):
            ahead = plan.marginal(hours * 60)
            if ahead is not None:
                rows.append(
                    (
                        f"Om {hours} timer",
                        f"{ahead.kr_per_kwh:.2f} kr/kWh "
                        f"<span style='color:var(--muted)'>{_esc(ahead.reason)}</span>",
                    )
                )
        rows.append(("Planens horisont", f"{plan.horizon_minutes / 60:.1f} timer"))

    badge = ""
    if decision is not None:
        source, reason = _held_source(decision, status.get("command"))
        colour = "#1f7a4d" if source == "varmepumpe" else "#b4530a"
        badge = (
            f'<div class="card"><div class="big" style="color:{colour}">'
            f"{_esc(source.upper())}</div>"
            f'<div class="sub" style="margin:0">{_esc(reason)}</div></div>'
        )
        rows.append(("Lad op", _esc(decision.charging_note)))
        if decision.saving_kr is not None:
            rows.append(
                (
                    "At hente",
                    f"{decision.saving_kr:.2f} kr mod {_when(decision.window_minutes)}",
                )
            )

    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows)
    return (
        f'<h2>Pris og valg</h2>{badge}<div class="card"><dl>{dl}</dl></div>'
        + _compare_section(status)
    )


_SOURCE_NAMES = {"predbat": "Predbat", "energy_pilot": "Energy-pilot"}


def _compare_section(status: dict[str, Any]) -> str:
    """Den anden plans marginalpris ved siden af den der bruges.

    Kun til at se på: tallene i højre kolonne afgør intet. De er regnet med
    de samme målinger og den samme kode, så en forskel er planernes - ikke
    to måder at regne på.
    """
    compare = status.get("plan_compare")
    if not isinstance(compare, dict) or not compare.get("rækker"):
        return ""
    ours = _SOURCE_NAMES.get(str(status.get("plan_source")), "Planen")
    theirs = _SOURCE_NAMES.get(str(compare.get("kilde")), "Den anden")

    def cell(value: Any, why: Any) -> str:
        if value is None:
            return "<td>–</td>"
        return (
            f"<td>{value:.2f} <span style='color:var(--muted)'>"
            f"{_esc(why or '')}</span></td>"
        )

    def label(hours: Any) -> str:
        return "Nu" if hours == 0 else f"Om {hours} t"

    body = "".join(
        f"<tr><td>{label(r.get('timer'))}</td>"
        + cell(r.get("her"), r.get("her_hvorfor"))
        + cell(r.get("der"), r.get("der_hvorfor"))
        + "</tr>"
        for r in compare["rækker"]
    )
    return (
        f"<h2>{_esc(ours)} mod {_esc(theirs)}</h2>"
        '<div class="card"><table>'
        f"<tr><th></th><th>{_esc(ours)} (bruges)</th><th>{_esc(theirs)}</th></tr>"
        f"{body}</table>"
        f'<p class="sub">Marginalpris i kr/kWh. {_esc(theirs)}s plan rækker '
        f"{compare.get('horisont_timer', 0):.0f} timer og vises kun til "
        "sammenligning - kilden vælges med <code>plan_source</code> i "
        "add-on'ens indstillinger.</p></div>"
    )



def _history_chart(history: Any) -> str:
    """De sidste fire døgns målinger, som de faldt.

    Samme vindue som forbruget ovenfor, og det er hele grunden til at der
    klippes: to grafer over hinanden på siden, den ene over fire døgn og den
    anden over fjorten, læses som det samme spænd. Toppen i den nederste lå
    så ti dage før den dag man kiggede på.

    Der klippes mod den **nyeste måling** og ikke mod uret. Har add-on'en
    stået stille en uge, er de sidste fire døgn med målinger stadig det man
    vil se — en tom graf ville bare se ud som om der ikke blev målt. Datoerne
    står under kurven, så der er ikke noget at tage fejl af.

    Historikken på disken beholder sine fjorten døgn. Den koster nogle få
    kilobyte, og med dem kan vinduet udvides igen uden at vente fire dage på
    at der er noget at tegne.

    Modellerede vinduer — dem hvor spaen eller beholderen kørte og deres træk
    er trukket fra efter et skøn — tegnes åbne. De er med, fordi et hul i
    grafen er sværere at læse end et punkt med et forbehold, men de skal kunne
    kendes fra dem der er målt rent.
    """
    points = [h for h in (history or []) if h[1] is not None]
    if points:
        cutoff = points[-1][0] - KEEP_DAYS * 86400
        points = [h for h in points if h[0] >= cutoff]
    if len(points) < 2:
        return (
            '<h2>Målt over tid</h2><p class="legend">For få målinger endnu — '
            "der gemmes ét punkt pr. halve time.</p>"
        )

    first, last = points[0][0], points[-1][0]
    span = max(1.0, last - first)
    top = max(2.0, max(p[1] for p in points)) * 1.15

    width, height = 720, 240
    left, right, upper, lower = 46, 14, 14, 34

    def sx(at: float) -> float:
        return left + (at - first) / span * (width - left - right)

    def sy(kw: float) -> float:
        return upper + (1 - kw / top) * (height - upper - lower)

    grid = []
    step = 1 if top <= 6 else 2
    for value in range(0, int(top) + 1, step):
        y = sy(value)
        grid.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" '
            'stroke="currentColor" stroke-opacity=".13"/>'
            f'<text x="{left - 7}" y="{y + 3.5:.1f}" text-anchor="end" '
            'font-size="10" fill="currentColor" opacity=".55">'
            f"{value}</text>"
        )

    days = []
    seen = set()
    for at, _kw, _outdoor, _modelled in points:
        try:
            stamp = datetime.fromtimestamp(at).astimezone()
        except (OSError, OverflowError, ValueError):
            # Et tidsstempel fra en maskine med et forkert ur må koste en
            # manglende datomærkat, ikke hele siden.
            continue
        label = stamp.strftime("%d/%m")
        if label in seen or stamp.hour > 1:
            continue
        seen.add(label)
        days.append(
            f'<text x="{sx(at):.1f}" y="{height - lower + 17}" '
            'text-anchor="middle" font-size="10" fill="currentColor" '
            f'opacity=".55">{label}</text>'
        )

    line = " ".join(f"{sx(at):.1f},{sy(kw):.1f}" for at, kw, _o, _m in points)
    dots = [
        f'<circle cx="{sx(at):.1f}" cy="{sy(kw):.1f}" r="2.4" '
        f'fill="{"none" if modelled else _SOURCE_INK["varmepumpe"]}" '
        f'stroke="{_SOURCE_INK["varmepumpe"]}" stroke-width="1"/>'
        for at, kw, _o, modelled in points
    ]
    hours = span / 3600
    return (
        f"<h2>Målt over tid</h2>"
        f'<div class="card"><svg viewBox="0 0 {width} {height}" '
        f'width="100%" role="img">{"".join(grid)}{"".join(days)}'
        f'<polyline fill="none" stroke="{_SOURCE_INK["varmepumpe"]}" '
        f'stroke-width="1.5" stroke-opacity=".55" points="{line}"/>'
        f'{"".join(dots)}</svg></div>'
        f'<p class="legend">{len(points)} målinger over {hours / 24:.1f} døgn. '
        "Åbne punkter er vinduer hvor spaen eller beholderen kørte, og deres "
        "træk er trukket fra efter et skøn — de tæller ikke med i kurven.</p>"
    )


def _today_card(counter: Any) -> str:
    """Dagens forbrug, delt på de tre — med gårsdagens som skrift ved siden af.

    Tallet tæller op gennem døgnet og nulstilles ved midnat. Uden i går ved
    siden af siger det ingenting: 14 kWh er meget om sommeren og ingenting i
    februar, og den eneste målestok man har ved hånden, er det samme hus i
    forgårs.
    """
    today = counter.today if counter is not None else None
    if today is None:
        return (
            '<h2>I dag</h2><p class="legend">Der er ikke talt et helt døgn '
            "endnu — tallene begynder ved næste midnat.</p>"
        )

    yesterday = counter.yesterday if counter is not None else None
    rows = []
    for part, label in (("varme", "Rumvarme"), ("vvb", "Varmt vand"), ("spa", "Spa")):
        before = (
            ""
            if yesterday is None
            else f'<span class="was">i går {yesterday.part(part):.1f}</span>'
        )
        rows.append(
            f'<dt><span class="swatch" style="background:{_USAGE_INK[part]}"></span>'
            f"{label}</dt><dd>{today.part(part):.1f} kWh {before}</dd>"
        )

    total_before = (
        ""
        if yesterday is None
        else f'<div class="sub" style="margin:0">i går {yesterday.total:.1f} kWh</div>'
    )
    return (
        "<h2>I dag</h2>"
        f'<div class="card"><div class="big">{today.total:.1f} kWh</div>'
        f"{total_before}"
        f'<dl style="margin-top:10px">{"".join(rows)}</dl></div>'
    )


def _usage_chart(counter: Any) -> str:
    """Fire døgn, kumuleret. Kurven stiger gennem dagen og falder ved midnat.

    Ét sammenhængende tidsforløb, ikke fire kurver oven på hinanden: savtakken
    viser både hvor meget hver dag endte på, og hvornår på døgnet varmen gik.
    De tre lag er stablede, så **overkanten er det samlede forbrug** og
    afstanden mellem lagene er hvad hver af de tre tog.

    Dage uden målinger springes over frem for at tegnes som nul. Et nul er en
    påstand om at der ikke blev brugt varme; et hul er sandheden når add-on'en
    stod stille.
    """
    days = [d for d in (counter.days if counter is not None else []) if d.samples]
    if not days:
        return (
            '<h2>Fire døgn</h2><p class="legend">Ingen døgn talt op endnu.</p>'
        )

    top = max(2.0, max(day.total for day in days)) * 1.15
    width, height = 720, 260
    left, right, upper, lower = 46, 14, 14, 34
    band = (width - left - right) / len(days)

    def sx(index: int, minute: int) -> float:
        return left + band * (index + min(minute, MINUTES_PER_DAY) / MINUTES_PER_DAY)

    def sy(kwh: float) -> float:
        return upper + (1 - kwh / top) * (height - upper - lower)

    grid = []
    step = max(1, int(top) // 5)
    for value in range(0, int(top) + 1, step):
        y = sy(value)
        grid.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" '
            'stroke="currentColor" stroke-opacity=".13"/>'
            f'<text x="{left - 7}" y="{y + 3.5:.1f}" text-anchor="end" '
            'font-size="10" fill="currentColor" opacity=".55">'
            f"{value}</text>"
        )

    bands, areas = [], []
    for index, day in enumerate(days):
        if index:
            x = sx(index, 0)
            bands.append(
                f'<line x1="{x:.1f}" y1="{upper}" x2="{x:.1f}" '
                f'y2="{height - lower}" stroke="currentColor" '
                'stroke-opacity=".18"/>'
            )
        bands.append(
            f'<text x="{sx(index, MINUTES_PER_DAY // 2):.1f}" '
            f'y="{height - lower + 17}" text-anchor="middle" font-size="10" '
            f'fill="currentColor" opacity=".55">{_esc(_day_label(day.date))}</text>'
        )

        # Stablet nedefra: rumvarme, så varmt vand, så spa. Hvert lag tegnes
        # som et bånd mellem sin egen overkant og den forrige.
        floor = [0.0] * len(day.samples)
        for part, column in (("varme", 1), ("vvb", 2), ("spa", 3)):
            upper_edge = [floor[i] + point[column] for i, point in enumerate(day.samples)]
            top_line = " ".join(
                f"{sx(index, point[0]):.1f},{sy(upper_edge[i]):.1f}"
                for i, point in enumerate(day.samples)
            )
            bottom_line = " ".join(
                f"{sx(index, point[0]):.1f},{sy(floor[i]):.1f}"
                for i, point in reversed(list(enumerate(day.samples)))
            )
            areas.append(
                f'<polygon fill="{_USAGE_INK[part]}" fill-opacity=".55" '
                f'points="{top_line} {bottom_line}"/>'
            )
            floor = upper_edge
        # Overkanten er det samlede forbrug, og den skal kunne følges.
        total_line = " ".join(
            f"{sx(index, point[0]):.1f},{sy(floor[i]):.1f}"
            for i, point in enumerate(day.samples)
        )
        areas.append(
            f'<polyline fill="none" stroke="{_USAGE_INK["varme"]}" '
            f'stroke-width="1.5" points="{total_line}"/>'
        )

    keys = " ".join(
        f'<span><span class="swatch" style="background:'
        f'{_USAGE_INK[part]}"></span>{label}</span>'
        for part, label in (
            ("varme", "rumvarme"),
            ("vvb", "varmt vand"),
            ("spa", "spa"),
        )
    )
    return (
        "<h2>Fire døgn</h2>"
        f'<div class="card"><svg viewBox="0 0 {width} {height}" '
        f'width="100%" role="img">{"".join(grid)}{"".join(bands)}'
        f'{"".join(areas)}</svg>'
        f'<p class="legend" style="margin-bottom:0">{keys}</p></div>'
        '<p class="legend">Kilowatt-timer talt op siden midnat. Overkanten er '
        "det samlede forbrug; lagene er hvad hver af de tre tog. Kurven "
        "falder til nul ved hvert døgnskifte.</p>"
    )


def _day_label(date: str) -> str:
    """«16/9» ud af «2026-09-16». En dato der ikke kan læses, står som den er."""
    parts = date.split("-")
    if len(parts) != 3:
        return date
    try:
        return f"{int(parts[2])}/{int(parts[1])}"
    except ValueError:
        return date


def _clock(minutes: float, now: float | None = None) -> str:
    """Minutter frem som et klokkeslæt. «kl. 17:30» kan læses; «om 210 min» skal regnes.

    Minutterne er planens og tæller fra starten af den halvtime vi står i.
    Her stod ``datetime.now()`` som nulpunkt, så kl. 16:17 blev et stræk der
    begynder 17:00, skrevet «fra kl. 17:17».
    """
    base = slot_start(time.time() if now is None else now)
    return (datetime.fromtimestamp(base).astimezone() + timedelta(minutes=minutes)).strftime(
        "%H:%M"
    )


def _where(exc: BaseException) -> str:
    """En undtagelse i én linje: hvad, og i hvilken fil og linje den skete."""
    import traceback

    frames = traceback.extract_tb(exc.__traceback__)
    place = ""
    if frames:
        last = frames[-1]
        place = f" ({last.filename.rsplit('/', 1)[-1]}:{last.lineno} i {last.name})"
    return f"{type(exc).__name__}: {exc}{place}"


def _when(minutes: float | None) -> str:
    """«kl. 19:00», eller en tankestreg når der ikke er noget tidspunkt."""
    return "—" if minutes is None else f"kl. {_clock(minutes)}"


def _need_line(
    need: float | None, have: float | None, short: float | None, over: str = ""
) -> str:
    """Én linje: hvad der skal bruges, hvad der står, og hvad der så mangler."""
    if need is None:
        return "—"
    line = f"skal bruge {need:.1f} kWh"
    if have is not None:
        line += f" · lageret har {have:.1f}{over}"
    if short is not None:
        line += f" · <b>mangler {short:.1f}</b>" if short > 0.05 else " · dækket"
    return line


def _charge_card(
    status: dict[str, Any],
    dhw_temp: float | None = None,
    return_temp: float | None = None,
) -> str:
    """Hvorfor den vil lade op — eller hvorfor den lader være.

    Beslutningen har hele historien i sin ``reason``, men den er en sætning
    man skal læse til ende. Her står regnestykket i stedet som det er: hvad
    varmt vand og rumvarme ventes at bruge mens strømmen er dyr, hvad lageret
    har til hver af dem, og hvad der derfor mangler.

    De to tælles hver for sig med vilje, og det er ikke en detalje: et bad kan
    kun tages fra den del af lageret der er varmt nok til et bad, mens
    radiatorerne kan tage af det hele. Et lager på 45 grader kan være fuldt af
    brugbar varme og stadig ikke kunne lave ét bad.
    """
    decision = status.get("decision")
    if decision is None or not getattr(decision, "charge_state", ""):
        return ""

    # Varmen til beholderen tælles fra de lag der er varme nok, ned til
    # returen - se ``Buffer.hot_water_kwh``.
    if dhw_temp is not None and return_temp is not None:
        over = f" ved {dhw_temp:.0f}° og derover, ned til {return_temp:.0f}°"
    elif dhw_temp is not None:
        over = f" over {dhw_temp:.0f}°"
    else:
        over = ""
    rows: list[tuple[str, str]] = []
    if decision.dhw_need_kwh is not None:
        rows.append(
            (
                "Varmt vand og spa",
                _need_line(
                    decision.dhw_need_kwh,
                    decision.dhw_have_kwh,
                    decision.dhw_short_kwh,
                    over,
                ),
            )
        )
    if decision.space_need_kwh is not None:
        rows.append(
            (
                "Rumvarme",
                _need_line(
                    decision.space_need_kwh,
                    decision.space_have_kwh,
                    decision.space_short_kwh,
                ),
            )
        )
    if decision.window_starts_in is not None:
        # Fristen kan komme to steder fra, og rækken skal sige hvilket. Er
        # det uret der har sat den, er "strømmen bliver dyr kl. 17" en
        # påstand om priserne som ingen har efterprøvet - tidspunktet kommer
        # fra at der bades om aftenen.
        if decision.deadline_on_the_clock:
            when = f"kl. {_clock(decision.window_starts_in)}"
            if decision.window_minutes is not None:
                when += f" — dyrest kl. {_clock(decision.window_minutes)}"
            rows.append(("Lageret skal være fyldt", when))
        else:
            when = f"fra kl. {_clock(decision.window_starts_in)}"
            if decision.window_minutes is not None:
                when += f", dyrest kl. {_clock(decision.window_minutes)}"
            rows.append(("Strømmen bliver dyr", when))
    elif decision.window_minutes is not None:
        rows.append(("Dyreste time", f"kl. {_clock(decision.window_minutes)}"))
    if decision.saving_kr is not None:
        rows.append(("Værd at hente", f"{decision.saving_kr:.2f} kr"))

    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows)
    legend = ""
    if decision.dhw_need_kwh is not None:
        legend = (
            '<p class="legend">Varmt vand og spa kan kun tages fra den del af '
            "lageret der er varmt nok til et bad; rumvarmen kan tages fra det "
            "hele. Derfor tælles de hver for sig — et lager på 45 grader kan "
            "være fuldt af brugbar varme og stadig ikke kunne lave ét bad.</p>"
        )
    return (
        "<h2>Hvorfor lade op</h2>"
        f'<div class="card"><div class="big" style="font-size:20px">'
        f"{_esc(decision.charge_state)}</div>"
        + (f"<dl>{dl}</dl>" if dl else "")
        + "</div>"
        + legend
    )


def _balance_section(balance: Any, buffer: Any, status: Any = None) -> str:
    """Effekt ind mod effekt ud — og hvor længe det holder."""
    if balance is None:
        return ""
    status = status or {}

    sources = balance.sources
    rows = [(name.capitalize(), f"{kilowatt:.2f} kW") for name, kilowatt in sources.items()]
    if not rows:
        rows = [("Kilder", "ingen leverer lige nu")]

    load_kw = balance.load.kw
    # Hvor tallet kom fra. Flowmåleren har en bund den ikke måler under, og
    # så svarer lageret i stedet - det skal kunne ses, for de to er ikke
    # lige sikre.
    source = balance.load.source
    told = {"flowmåler": "flowmåleren", "lager": "lagerets energiændring"}
    rows += [
        (
            "Husets behov",
            _fmt(load_kw, "kW", 2)
            + (f' <span class="tag">{told[source]}</span>' if source in told else ""),
        ),
        (
            "Frem / retur",
            f"{_fmt(balance.load.flow, '°C', 1)} / {_fmt(balance.load.ret, '°C', 1)}"
            f" · {_fmt(balance.load.litres_per_hour, 'l/h', 0)}",
        ),
        ("Netto", _fmt(balance.net_kw, "kW", 2)),
    ]

    measured = status.get("house_load_kw")
    if measured is not None or status.get("house_load"):
        rows.append(("Målt på lageret", _fmt(measured, "kW", 2)))
    curve_kw = status.get("house_load_curve_kw")
    if curve_kw is not None:
        points = status.get("house_load_points") or 0
        rows.append(
            ("Forbrugskurven siger", f"{curve_kw:.2f} kW · {points} punkt(er)")
        )
    bias = status.get("house_load_bias")
    if bias is not None:
        rows.append(("Mod flowmåleren", f"{bias:+.2f} kW i gennemsnit"))

    if buffer is not None:
        left = balance.hours_left(buffer.stored_kwh)
        full = balance.hours_to_full(buffer.headroom_kwh)
        if left is not None:
            rows.append(("Lageret rækker", f"{left:.1f} timer"))
        elif full is not None:
            rows.append(("Fuldt om", f"{full:.1f} timer"))
        else:
            rows.append(("Vandret", "hverken fyldes eller tømmes nævneværdigt"))

    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows)
    free = balance.free_kw
    note = ""
    load_note = status.get("house_load")
    if load_note:
        note += (
            f'<p class="legend">Lagermålingen: {_esc(str(load_note))}. '
            "Den er bagstopper for flowmåleren, som ikke måler under 100 l/h — "
            "og indtil ståtabet er målt, tilskrives de par hundrede watt huset.</p>"
        )
    if free > 0.05:
        note = (
            f'<p class="legend">Heraf {free:.2f} kW fra solvarmen, som er gratis. '
            "En opladning med varmepumpen oven i den fortrænger fri varme med købt.</p>"
        )
    return f'<h2>Effektbalance</h2><div class="card"><dl>{dl}</dl></div>{note}'


def _solar_section(status: dict[str, Any], buffer: Any) -> str:
    """Hvor meget af varmepumpens bånd solen selv tager i dag."""
    expected = status.get("solar_expected")
    if expected is None and status.get("solar_pv_remaining") is None:
        return ""

    def pv(value: Any) -> str:
        return f"<span style='color:var(--muted)'>af {_fmt(value, 'kWh PV', 1)}</span>"

    rows = [
        (
            "Forventet solvarme, resten af i dag",
            f"{_fmt(expected, 'kWh', 1)} {pv(status.get('solar_pv_remaining'))}",
        ),
        (
            "Forventet solvarme i morgen",
            f"{_fmt(status.get('solar_expected_tomorrow'), 'kWh', 1)} "
            f"{pv(status.get('solar_pv_tomorrow'))}",
        ),
        ("Solvarme indtil nu i dag", _fmt(status.get("solar_today"), "kWh", 1)),
    ]

    may = status.get("solar_may_charge")
    worth = status.get("solar_worth_starting")
    if may is not None and buffer is not None:
        verdict = ""
        if worth is False:
            minimum = status.get("solar_min_charge") or 0
            verdict = (
                f" <span style='color:var(--accent)'>for lidt til at starte, "
                f"mindst {minimum:.1f}</span>"
            )
        rows.append(("Varmepumpen må lade", f"{may:.1f} kWh{verdict}"))

    scale = status.get("solar_scale")
    days = status.get("solar_days") or 0
    if scale is not None:
        seen = f"{days:.0f} egne døgn" if days else "startværdi, endnu ingen egne døgn"
        rows.append(("Skalafaktor", f"{scale:.3f} <span style='color:var(--muted)'>{seen}</span>"))

    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows)
    note = ""
    if may is not None and buffer is not None:
        if worth is False:
            note = (
                f'<p class="legend">Af varmepumpens {buffer.headroom_kwh:.1f} kWh plads '
                f"venter solen at tage {expected:.1f}, og der er kun {may:.1f} kWh "
                "tilbage. Det fylder varmepumpen på under ét minimumstræk, hvorefter "
                "den slukker igen — og en start der straks følges af et stop er slid "
                "uden udbytte. Lad den stå.</p>"
            )
        else:
            note = (
                f'<p class="legend">Af varmepumpens {buffer.headroom_kwh:.1f} kWh plads '
                f"venter solen at tage {expected:.1f}. Lader varmepumpen mere end "
                f"{may:.1f} kWh, fortrænger den gratis varme — og skal den lade, så "
                "oppefra, så bunden bliver kold nok til at solfangeren kan arbejde.</p>"
            )
    return f'<h2>Solprognose</h2><div class="card"><dl>{dl}</dl></div>{note}'


def _heating_row(label: str, on: Any) -> list[tuple[str, str]]:
    """Varmer den lige nu? Tom liste hvis anlægget ikke svarer på det."""
    if on is None:
        return []
    ink = "#c0392b" if on else "var(--muted)"
    text = "ja" if on else "nej"
    return [(label, f'<b style="color:{ink}">{text}</b>')]


def _vessel_section(status: dict[str, Any]) -> str:
    """Varmtvandsbeholder og spa: egne lagre, samme varmekilder."""
    temperatures = [
        ("VVB top", _fmt(status.get("vvb_top"), "°C", 1)),
        ("VVB bund", _fmt(status.get("vvb_bottom"), "°C", 1)),
        ("Spa", _fmt(status.get("spa_temp"), "°C", 1)),
        ("Spa mål", _fmt(status.get("spa_target"), "°C", 1)),
    ]
    # Kortet er tomt hvis der ikke er en eneste temperatur. Et ja/nej alene
    # er ikke et kort værd — og det tæller derfor ikke med her. Før stod
    # tjekket på hele listen, så et enkelt spa-flag kunne holde et ellers
    # tomt kort i live.
    if all(value == "—" for _, value in temperatures):
        return ""

    rows: list[tuple[str, str]] = []
    for label, value in temperatures:
        rows.append((label, value))
        # Varmer-flaget hører sammen med den beholder det gælder, ikke
        # nederst i en samlet klump.
        if label == "VVB bund":
            rows += _heating_row("VVB varmer", status.get("dhw_active"))
        elif label == "Spa mål":
            rows += _heating_row("Spa varmer", status.get("spa_heating"))

    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows)
    return (
        f'<h2>Brugsvand og spa</h2><div class="card"><dl>{dl}</dl></div>'
        '<p class="legend">Egne lagre ved siden af buffertankene — de deler '
        "varmekilder, men ikke energi, og lægges derfor ikke sammen med dem. "
        "Det er dem der kalder med 56 °C.</p>"
    )


def _fmt(value: Any, unit: str = "", digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}{' ' + unit if unit else ''}"
    return f"{_esc(value)}{' ' + unit if unit else ''}"


def _when_at(at: float) -> str:
    # Hed før ``_when`` og skyggede for minut-udgaven længere oppe: banneret
    # på plan-siden sendte minutter ind og fik «01/01 01:02» tilbage.
    return datetime.fromtimestamp(at).astimezone().strftime("%d/%m %H:%M")


def _hhmm(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().strftime("%H:%M")


def _kr(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _forecast_vs_measured(ledger: Any, now: float) -> tuple[str, str] | None:
    """«Ellers» som ventet mod som målt, vægtet med varmen.

    Det er den side af regnestykket regnskabet fra oktober viste ramte ved
    siden af: strækkene blev lagt mod timer hvor varmepumpen skulle tabe til
    pillefyret, og målt bagefter lå de mellem 0,24 og 0,69.
    """
    pairs = [
        e
        for e in ledger.entries
        if e.settled(now)
        and e.expected_alt is not None
        and e.alt_per_kwh is not None
        and e.heat_kwh > 0
    ]
    heat = sum(e.heat_kwh for e in pairs)
    if heat <= 0:
        return None
    expected = sum(e.expected_alt * e.heat_kwh for e in pairs) / heat
    measured = sum(e.alt_per_kwh * e.heat_kwh for e in pairs) / heat
    return (
        "Ellers, ventet mod målt",
        f"{expected:.2f} mod {measured:.2f} kr over {len(pairs)} opladninger",
    )


def _vp_backtest_body(status: dict[str, Any]) -> str:
    """VP-prognosen mod målt strøm: overblik og afvigelsen pr. horisont.

    Regnes ved opstart og hver nat fra logbogen - se vpbacktest.py.
    """
    backtest = status.get("vp_backtest") or {}
    note = status.get("vp_backtest_note") or "regnes når logbogen er læst"
    days = backtest.get("dage") or 0
    slots = backtest.get("halvtimer") or 0

    summary = (
        "<h1>VP-prognosen mod målt</h1>"
        f'<p class="sub">{_esc(note)}</p>'
        '<div class="card"><dl>'
        f"<dt>Gennemsnitlig afvigelse</dt>"
        f"<dd>{_fmt(backtest.get('mae_kwh'), 'kWh pr. halvtime')}</dd>"
        f"<dt>Skævhed</dt><dd>{_signed(backtest.get('bias_kwh'))}</dd>"
        f"<dt>Grundlag</dt><dd>{days} dage, {slots} halvtimer med både prognose og måling</dd>"
        "</dl></div>"
        '<p class="sub">Afvigelsen er målt minus prognose. Positiv skævhed er en '
        "prognose der var for lav. Nu-halvtimen tæller ikke: den er en måling.</p>"
    )

    horizons = backtest.get("horisonter") or []
    if not horizons:
        return summary + (
            "<h2>Afvigelsen frem i tiden</h2>"
            '<p class="sub">Ingen halvtimer endnu. Prognosen og målingen skal '
            "begge dække halvtimen.</p>"
        )

    rows = []
    for item in horizons:
        minutes = item.get("minutter")
        if not isinstance(minutes, (int, float)):
            continue
        share = item.get("kilde_andel")
        rows.append(
            "<tr>"
            f"<td>{minutes / 60:.1f} timer</td>"
            f"<td>{_fmt(item.get('mae_kwh'), 'kWh')}</td>"
            f"<td>{_signed(item.get('bias_kwh'))}</td>"
            f"<td>{'—' if share is None else f'{share * 100:.0f} %'}</td>"
            f"<td>{item.get('halvtimer') or 0}</td>"
            "</tr>"
        )

    table = (
        "<h2>Afvigelsen frem i tiden</h2>"
        '<div class="scroll"><table><thead><tr>'
        "<th>Frem</th><th>Afvigelse</th><th>Skævhed</th>"
        "<th>Kilde ramt</th><th>Halvtimer</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )
    return summary + table


def _signed(value: Any) -> str:
    return f"{value:+.2f} kWh" if isinstance(value, (int, float)) else "—"


def _selfcheck_section(s: dict[str, Any], logbook: Any) -> str:
    """Selvkontrollen: følges ordren, og samler logbogen?

    Én boks på forsiden, så en advarsel ikke gemmer sig på en fane man ikke
    åbner. Står der intet galt, er den én linje.
    """
    active = s.get("follow") or []
    items = "".join(
        f'<p class="{"warn" if level == "advarsel" else "sub"}" style="margin:0 0 6px">'
        f"<b>{_esc(level.capitalize())}:</b> {_esc(text)}</p>"
        for level, text in active
    )
    rows = [("Ordren", _esc(s.get("follow_note") or "—"))]
    if logbook is not None:
        recent = getattr(logbook, "recent", []) or []
        whole = sum(
            1
            for r in recent
            if isinstance(r.get("dækning"), (int, float)) and r["dækning"] >= 0.95
        )
        rows.append((
            "Logbog",
            _esc(
                f"{len(recent)} halvtimer i hukommelsen, {whole} hele"
                if recent
                else "samler - første linje skrives når halvtimen skifter"
            ),
        ))
    if s.get("demand_note"):
        rows.append(("Behovets faktor", _esc(s["demand_note"])))
    if s.get("vp_backtest_note"):
        rows.append(("VP-prognosen mod målt", _esc(s["vp_backtest_note"])))
    # Radiatorerne - se radiator.py. Kun nu-billedet; et forsøg med kurven
    # læses i logbogen.
    now = s.get("radiator_now") or {}
    if now.get("ventil_max") is not None:
        rows.append((
            "Radiatorventiler nu",
            _esc(
                f"mest åben {now['ventil_max']:.0f} % ({now.get('ventil_rum') or '?'})"
                + (f", næst {now['ventil_anden']:.0f} %" if now.get("ventil_anden") is not None else "")
                + (f", udeladt: {', '.join(now['udeladt'])}" if now.get("udeladt") else "")
            ),
        ))
    dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
    return f'<h2>Selvkontrol</h2><div class="card">{items}<dl>{dl}</dl></div>'


def _ledger_body(ledger: Any, now: float) -> str:
    """Siden bag fanen «Regnskab».

    Tallene er bagefter-tal: strømmen pumpen faktisk trak, til den pris den
    havde i minuttet, mod den varmepris der faktisk var i det dyre stræk. Se
    ``ledger.py`` for hvad der er regnet med, og hvad der ikke er.
    """
    intro = (
        "<h1>Regnskab</h1>"
        '<p class="sub">Kunne opladningerne svare sig? For hver opladning: '
        "hvad varmen kostede at lade, mod hvad den samme varme ville have "
        "kostet i det dyre stræk den blev lagt imod — lavet af den billigste "
        "af varmepumpen og pillefyret, målt mens strækket stod på.</p>"
    )
    if ledger is None or not ledger.entries:
        return intro + (
            '<p class="sub">Ingen opladninger talt endnu. Regnskabet begynder '
            "med den første opladning efter opdateringen.</p>"
        )

    total = ledger.totals(now)
    month = ledger.totals(now, since=now - 30 * 86400)
    paid = total["paid_kr"] / total["heat_kwh"] if total["heat_kwh"] > 0 else None
    alt = total["alt_kr"] / total["heat_kwh"] if total["heat_kwh"] > 0 else None
    colour = "#1f7a4d" if total["saving_kr"] >= 0 else "#b4530a"
    rows = [
        ("Sidste 30 dage", f"{month['saving_kr']:.2f} kr over {month['count']:.0f} opladninger"),
        ("Varme ladet", f"{total['heat_kwh']:.1f} kWh"),
        ("Betalt pr. kWh varme", f"{_kr(paid)} kr"),
        ("Ellers pr. kWh varme", f"{_kr(alt)} kr"),
        ("Planlæggeren lovede", f"{total['expected_kr']:.2f} kr"),
    ]
    forecast = _forecast_vs_measured(ledger, now)
    if forecast is not None:
        rows.append(forecast)
    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows)
    summary = (
        "<h2>Afregnet</h2>"
        f'<div class="card"><div class="big" style="color:{colour}">'
        f"{total['saving_kr']:.2f} kr</div>"
        f'<div class="sub" style="margin:0">sparet på {total["count"]:.0f} '
        "opladninger hvis stræk er forbi</div>"
        f'<dl style="margin-top:10px">{dl}</dl></div>'
    )

    body_rows = []
    for entry in reversed(ledger.entries):
        kind = (
            "manuel" if entry.manual
            else "lav" if getattr(entry, "low", False)
            else ("efter" if entry.top_up else "auto")
        )
        span = _when_at(entry.started) + (
            f"–{_hhmm(entry.ended)}" if entry.ended is not None else "–"
        )
        if entry.ended is None:
            state = "lader nu"
        elif entry.stretch_until is None:
            state = "intet stræk at regne mod"
        elif entry.settled(now):
            state = "afregnet"
        else:
            state = (
                f"venter på strækket {_hhmm(entry.stretch_from)}"
                f"–{_hhmm(entry.stretch_until)}"
            )
        saving = entry.saving_kr
        saving_txt = _kr(saving)
        if saving is not None and not entry.settled(now):
            saving_txt = f'<span style="color:var(--muted)">{saving_txt}*</span>'
        cop = f" ({entry.cop:.1f})" if entry.cop is not None else ""
        expected = (
            f"{_kr(entry.expected_paid)} / {_kr(entry.expected_alt)}"
            if entry.expected_alt is not None
            else "—"
        )
        body_rows.append(
            f"<tr><td class=clock>{_esc(span)}</td><td>{kind}</td>"
            f"<td>{entry.heat_kwh:.1f}</td><td>{entry.el_kwh:.1f}{cop}</td>"
            f"<td>{_kr(entry.paid_per_kwh)}</td><td>{_kr(entry.alt_per_kwh)}</td>"
            f"<td>{_esc(expected)}</td>"
            f"<td>{saving_txt}</td><td>{_kr(entry.expected_kr)}</td>"
            f'<td class="why">{_esc(state)}</td></tr>'
        )
    table = (
        "<h2>Opladningerne</h2>"
        '<div class="scroll"><table class="plan"><thead><tr>'
        "<th>Tid</th><th>Slags</th><th>Varme kWh</th><th>El kWh (COP)</th>"
        "<th>Betalt kr/kWh</th><th>Ellers kr/kWh</th>"
        "<th>Ventet betalt / ellers</th><th>Sparet kr</th>"
        "<th>Lovet kr</th><th>Status</th></tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table></div>"
    )
    legend = (
        '<p class="legend">«Betalt» er varmepumpens målte strøm til '
        "minuttets marginalpris — batteriets værdi når strømmen kom derfra — "
        "plus slitagen, delt med den leverede varme. «Ellers» er den billigste "
        "varme der kunne laves på stedet i strækket. «Ventet» er de to samme "
        "priser som planlæggeren regnede med, da den lovede besparelsen. "
        "* betyder foreløbig: "
        "strækket er ikke forbi. <b>Ikke trukket fra:</b> ståtabet mens "
        "varmen venter, og at noget af den måske først bruges efter "
        "strækket. Tallet er derfor lidt for pænt.</p>"
    )
    return intro + summary + table + legend
