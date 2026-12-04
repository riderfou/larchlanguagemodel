"""Historique pluriannuel de la coloration des mélézins (Sentinel-2, depuis 2018).

Pour chaque zone et chaque automne, on résume la courbe satellite par deux dates :

- la **mi-coloration** : passage de l'indice d'or à 50 ;
- le **pic** : premier passage à 85, ou première image où les aiguilles sont
  tombées si l'indice n'a pas été vu aussi haut.

Sentinel-2 ne passe que tous les 2 à 5 jours et les nuages masquent une bonne
partie des images. Chaque date est donc encadrée par les deux observations qui
l'entourent (« entre le 12 et le 22 octobre ») ; la date affichée est interpolée
entre les deux, et l'encadrement dit ce qu'elle vaut.
"""
from __future__ import annotations

import html
import math
import statistics
from dataclasses import dataclass
from datetime import date, timedelta

from . import satsuivi
from .store import DailyPoint

MID, PEAK = 50.0, 85.0
MAX_GAP_DAYS = 21       # au-delà, l'encadrement ne dit plus rien : date non retenue
MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def fr(d: date | None) -> str:
    return f"{d.day} {MOIS[d.month - 1]}" if d else "—"


@dataclass
class Crossing:
    day: date            # date interpolée
    after: date          # première observation au-dessus du seuil (ou sans aiguilles)
    before: date | None  # dernière observation en dessous

    @property
    def gap(self) -> int | None:
        return (self.after - self.before).days if self.before else None

    @property
    def reliable(self) -> bool:
        return self.before is not None and self.gap <= MAX_GAP_DAYS

    def label(self) -> str:
        if self.before is None:
            return f"avant le {fr(self.after)}"
        return f"entre le {fr(self.before)} et le {fr(self.after)}"


@dataclass
class Season:
    year: int
    points: list[DailyPoint]     # tous les jours observés (y compris sans aiguilles)
    mid: Crossing | None
    peak: Crossing | None
    bare: date | None            # première observation sans aiguilles

    @property
    def n(self) -> int:
        return len(self.points)


def crossing(points: list[DailyPoint], level: float, bare_counts: bool = False) -> Crossing | None:
    """Premier franchissement durable de `level` (confirmé par l'observation suivante si elle existe)."""
    def above(p: DailyPoint) -> bool:
        return p.gold_index >= level or (bare_counts and p.veg_share < satsuivi.BARE_VEG)

    for i, p in enumerate(points):
        if not above(p):
            continue
        # Un passage haut suivi, dans les deux semaines, d'un retour nettement en dessous
        # est un artefact (neige précoce, voile) et non le franchissement du seuil.
        later = [q for q in points[i + 1:] if (q.day - p.day).days <= 14]
        if later and statistics.median(
                100.0 if q.veg_share < satsuivi.BARE_VEG else q.gold_index for q in later) < level - 15:
            continue
        prev = points[i - 1] if i else None
        if prev is None:
            return Crossing(p.day, p.day, None)
        if p.gold_index >= level > prev.gold_index:
            f = (level - prev.gold_index) / max(p.gold_index - prev.gold_index, 1e-6)
        else:           # franchissement « sans aiguilles » : milieu de l'intervalle
            f = 0.5
        return Crossing(prev.day + timedelta(days=round(f * (p.day - prev.day).days)), p.day, prev.day)
    return None


def season(rows: list[dict], key: str, year: int) -> Season:
    pts, _ = satsuivi.daily_points(rows, key, year)
    bare = next((p.day for p in pts if p.veg_share < satsuivi.BARE_VEG), None)
    return Season(year, pts, crossing(pts, MID, bare_counts=True), crossing(pts, PEAK, bare_counts=True), bare)


def years_in(rows: list[dict]) -> list[int]:
    return sorted({int(r["timestamp"][:4]) for r in rows if r["cam"].startswith(satsuivi.PREFIX)})


def summarize(rows: list[dict], zones) -> dict[str, dict[int, Season]]:
    ys = years_in(rows)
    return {z.id: {y: season(rows, z.key, y) for y in ys} for z in zones}


def doy(d: date) -> int:
    return d.timetuple().tm_yday


def anomalies(table: dict[str, dict[int, Season]], which: str = "mid") -> dict[int, tuple[float, int]]:
    """Par année : écart médian (jours) à la date habituelle de chaque zone, et nombre de zones."""
    out: dict[int, list[float]] = {}
    for seasons in table.values():
        ds = {y: doy(getattr(s, which).day) for y, s in seasons.items()
              if getattr(s, which) and getattr(s, which).reliable}
        if len(ds) < 3:
            continue
        ref = statistics.median(ds.values())
        for y, v in ds.items():
            out.setdefault(y, []).append(v - ref)
    return {y: (statistics.median(v), len(v)) for y, v in sorted(out.items())}


# --- Page -------------------------------------------------------------------

YEAR_COLORS = ["#b0a8f0", "#8f9ae6", "#6fa3d8", "#58b3b8", "#6dbb8a", "#a3bd5c", "#d6b441", "#e6923a", "#d9603b",
               "#b8433f", "#8d3350", "#5f2a5c"]


def _curve(seasons: dict[int, Season], w: int = 340, h: int = 120) -> str:
    start, end = (9, 1), (11, 30)

    def X(d: date) -> float:
        span = (date(d.year, *end) - date(d.year, *start)).days
        return 6 + (w - 12) * (d - date(d.year, *start)).days / span

    def Y(v: float) -> float:
        return h - 16 - (h - 24) * max(0, min(100, v)) / 100

    parts = [f'<svg viewBox="0 0 {w} {h}" class="curve" role="img" aria-label="Courbes par année">']
    for v in (50, 85):
        parts.append(f'<line x1="6" x2="{w - 6}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grid"/>')
    years = sorted(seasons)
    for k, y in enumerate(years):
        s = seasons[y]
        if len(s.points) < 3:
            continue
        col = YEAR_COLORS[k % len(YEAR_COLORS)]
        last = y == years[-1]
        line = " ".join(f"{X(p.day):.1f},{Y(p.gold_index):.1f}" for p in s.points)
        parts.append(f'<polyline points="{line}" fill="none" stroke="{col}" stroke-width="{2.2 if last else 1.2}" '
                     f'opacity="{1 if last else .75}"><title>{y}</title></polyline>')
    for m, lab in ((9, "1 sept."), (10, "1 oct."), (11, "1 nov.")):
        x = X(date(2001, m, 1))
        parts.append(f'<text x="{x:.1f}" y="{h - 3}" class="lbl" text-anchor="{"start" if m == 9 else "middle"}">{lab}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _cell(c: Crossing | None, ref: float | None) -> str:
    if c is None:
        return '<td class="na">—</td>'
    if not c.reliable:
        return f'<td class="na" title="{html.escape(c.label())}">?</td>'
    cls = ""
    if ref is not None:
        d = doy(c.day) - ref
        cls = "early" if d <= -5 else "late" if d >= 5 else ""
    return (f'<td class="{cls}" title="{html.escape(c.label())}">{fr(c.day)}'
            f'<small>± {max(1, round(c.gap / 2))} j</small></td>')


def _block(table: dict[str, dict[int, Season]], names: dict[str, str], which: str, title: str,
           intro: str, unit: str = "zones") -> str:
    e = html.escape
    # Seules les années où au moins une zone a une date fiable ont une colonne.
    years = sorted({y for s in table.values() for y, se in s.items()
                    if getattr(se, which) and getattr(se, which).reliable})
    rows = []
    for zid, seasons in table.items():
        ds = [doy(getattr(s, which).day) for s in seasons.values()
              if getattr(s, which) and getattr(s, which).reliable]
        ref = statistics.median(ds) if len(ds) >= 3 else None
        usual = fr(date(2001, 1, 1) + timedelta(days=round(ref) - 1)) if ref else "—"
        rows.append(f'<tr><th><a href="index.html#{e(zid)}">{e(names.get(zid, zid))}</a></th>'
                    + "".join(_cell(getattr(seasons[y], which) if y in seasons else None, ref) for y in years)
                    + f'<td class="usual">{usual}</td></tr>')
    an = anomalies(table, which)
    foot = "".join(
        f'<td class="{"early" if an[y][0] <= -3 else "late" if an[y][0] >= 3 else ""}">'
        f'{an[y][0]:+.0f} j<small>{an[y][1]} {unit}</small></td>' if y in an else '<td class="na">—</td>'
        for y in years)
    return (f'<h3>{title}</h3><p class="muted">{intro}</p><div class="scroll"><table><thead><tr><th>Zone</th>'
            + "".join(f"<th>{y}</th>" for y in years) + '<th>Habituel</th></tr></thead><tbody>'
            + "".join(rows) + f'</tbody><tfoot><tr><th>Écart de l\'année</th>{foot}<td class="usual"></td></tr></tfoot>'
            + '</table></div>')


MIN_ZONES_ANOMALY = 4     # en dessous, l'écart d'une année n'est pas affiché dans le graphique


def anomaly_chart(table: dict[str, dict[int, Season]], which: str = "mid", w: int = 1100, h: int = 230) -> str:
    """Écart de chaque année à la date habituelle (médiane des zones) : barres, plus tôt en bas."""
    an = {y: v for y, v in anomalies(table, which).items() if v[1] >= MIN_ZONES_ANOMALY}
    if len(an) < 3:
        return ""
    y0, y1 = min(an), max(an)
    lim = max(10, math.ceil(max(abs(v[0]) for v in an.values()) / 5) * 5)
    left, right, top, bottom = 44, 8, 12, 26
    bw = (w - left - right) / (y1 - y0 + 1)

    def X(y):
        return left + (y - y0) * bw

    def Y(v):
        return top + (h - top - bottom) * (lim - v) / (2 * lim)

    parts = [f'<svg viewBox="0 0 {w} {h}" class="anom" role="img" '
             f'aria-label="Écart annuel de la mi-coloration à la date habituelle">']
    for v in range(-lim, lim + 1, 5):
        parts.append(f'<line x1="{left}" x2="{w - right}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" '
                     f'class="{"zero" if v == 0 else "grid"}"/>')
        parts.append(f'<text x="{left - 6}" y="{Y(v) + 3:.1f}" class="lbl" text-anchor="end">{v:+d} j</text>')
    for y, (v, n) in an.items():
        top_y, bot_y = sorted((Y(v), Y(0)))
        parts.append(f'<rect x="{X(y) + bw * .15:.1f}" y="{top_y:.1f}" width="{bw * .7:.1f}" '
                     f'height="{max(bot_y - top_y, 1):.1f}" class="{"late" if v > 0 else "early"}">'
                     f'<title>{y} : {v:+.0f} jours ({n} zones)</title></rect>')
    for y in range(y0, y1 + 1):
        if y % 5 == 0 or y in (y0, y1):
            parts.append(f'<text x="{X(y) + bw / 2:.1f}" y="{h - 8}" class="lbl" text-anchor="middle">{y}</text>')
    # Tendance (moindres carrés), si la série est assez longue
    trend = ""
    if len(an) >= 10:
        xs = list(an)
        ys = [an[y][0] for y in xs]
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        slope = sum((x - mx) * (v - my) for x, v in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        a, b = my + slope * (y0 - mx), my + slope * (y1 - mx)
        parts.append(f'<line x1="{X(y0) + bw / 2:.1f}" y1="{Y(a):.1f}" x2="{X(y1) + bw / 2:.1f}" y2="{Y(b):.1f}" class="trend"/>')
        trend = (f'Tendance sur {len(xs)} années mesurées : {slope * 10:+.1f} jours par décennie '
                 f'({"plus tard" if slope > 0 else "plus tôt"}).')
    parts.append("</svg>")
    return "".join(parts) + (f'<p class="muted">{trend}</p>' if trend else "")


def webcam_season(rows: list[dict], cam_id: str, year: int, hours: tuple[int, int]) -> Season:
    """Saison d'une webcam : indice journalier lissé sur 3 jours (brouillard, contre-jour)."""
    from . import store
    pts = [p for p in store.daily(rows, cam_id, hours) if p.day.year == year and p.day.month >= 9]
    sm = []
    for i, p in enumerate(pts):
        near = [q.gold_index for q in pts[max(0, i - 2): i + 3] if abs((q.day - p.day).days) <= 2]
        sm.append(DailyPoint(p.day, round(statistics.median(near), 1), 1.0, p.gcc, p.mean_rgb, p.n))
    return Season(year, sm, crossing(sm, MID), crossing(sm, PEAK), None)


def webcam_table(rows: list[dict], cams, hours: tuple[int, int], min_days: int = 20) -> dict[str, dict[int, Season]]:
    years = sorted({int(r["timestamp"][:4]) for r in rows})
    out = {}
    for c in cams:
        seasons = {y: webcam_season(rows, c.id, y, hours) for y in years}
        seasons = {y: s for y, s in seasons.items() if s.n >= min_days}
        if seasons:
            out[c.id] = seasons
    return out


def render(table: dict[str, dict[int, Season]], names: dict[str, str], generated,
           webcams: dict[str, dict[int, Season]] | None = None, sources: str = "Sentinel-2") -> str:
    years = sorted({y for s in table.values() for y in s})
    e = html.escape
    recent = years[-10:]
    legend = " ".join(f'<span><i style="background:{YEAR_COLORS[k % len(YEAR_COLORS)]}"></i>{y}</span>'
                      for k, y in enumerate(recent))
    cards = "".join(
        f'<article><h3>{e(names.get(zid, zid))}</h3>{_curve({y: s for y, s in seasons.items() if y in recent})}'
        f'<p class="muted">Passages exploitables : '
        f'{" · ".join(f"{y} : {s.n}" for y, s in sorted(seasons.items()) if s.n and y in recent)}</p></article>'
        for zid, seasons in table.items())
    cam_html = ""
    if webcams:
        cam_html = ('<h2>Webcams</h2><p class="muted">Dates tirées des images de midi archivées, indice lissé '
                    'sur 3 jours. Une image par jour : les dates sont précises au jour près quand le temps le permet.</p>'
                    + _block(webcams, names, "mid", "Mi-coloration", "Indice d'or webcam à 50.", "webcams")
                    + _block(webcams, names, "peak", "Pic des couleurs", "Indice d'or webcam à 85.", "webcams"))
    chart = anomaly_chart(table)
    return f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Historique des mélèzes</title><style>
:root{{--bg:#f6f3ec;--card:#fff;--fg:#1f2421;--muted:#6b706b;--line:#e3ded2;--accent:#c9861a;
--early:#dcebf7;--late:#f7e3d2;--early-bar:#5b9bd0;--late-bar:#e08a4a}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#151815;--card:#1f231f;
--fg:#ecebe6;--muted:#9da39b;--line:#333a33;--early:#22384a;--late:#4a3222}}}}
:root[data-theme="dark"]{{--bg:#151815;--card:#1f231f;--fg:#ecebe6;--muted:#9da39b;--line:#333a33;
--early:#22384a;--late:#4a3222}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:1180px;margin:0 auto;padding:24px 16px 60px}}
h1{{font-size:1.7rem;margin:0 0 4px}}h2{{font-size:1.25rem;margin:34px 0 4px}}h3{{font-size:1rem;margin:18px 0 4px}}
a{{color:var(--accent)}}.muted{{color:var(--muted)}}
.scroll{{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:12px}}
table{{border-collapse:collapse;width:100%;font-size:.84rem;font-variant-numeric:tabular-nums}}
th,td{{padding:6px 8px;border-bottom:1px solid var(--line);text-align:center;white-space:nowrap}}
tbody th,tfoot th{{text-align:left;font-weight:500;position:sticky;left:0;background:var(--card)}}
tbody th a{{color:inherit;text-decoration:none}}
td small{{display:block;color:var(--muted);font-size:.72rem}}
td.early{{background:var(--early)}}td.late{{background:var(--late)}}td.na{{color:var(--muted)}}
td.usual{{font-weight:600;position:sticky;right:0;background:var(--card)}}
tfoot td,tfoot th{{border-bottom:0;font-weight:600}}
.key{{display:flex;gap:14px;flex-wrap:wrap;font-size:.82rem;margin:8px 0}}
.key i{{display:inline-block;width:14px;height:10px;border-radius:2px;margin-right:5px;vertical-align:0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:16px}}
article{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}}
article h3{{margin-top:0}}article p{{font-size:.75rem;margin:6px 0 0}}
.curve{{width:100%;height:auto}}.curve .grid,.anom .grid{{stroke:var(--line);stroke-dasharray:3 3;display:inline}}
.curve .lbl{{font-size:9px;fill:var(--muted)}}
.panel{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}}
.anom{{width:100%;height:auto}}.anom .lbl{{font-size:11px;fill:var(--muted)}}.anom .zero{{stroke:var(--muted)}}
.anom .early{{fill:var(--early-bar)}}.anom .late{{fill:var(--late-bar)}}
.anom .trend{{stroke:var(--fg);stroke-width:1.5;stroke-dasharray:6 4}}
</style></head><body><main>
<h1>Historique des mélèzes</h1>
<p class="muted">Coloration d'automne des mélézins mesurée par satellite ({e(sources)}), {years[0]}–{years[-1]}
· {generated:%d/%m/%Y} · <a href="index.html">← Météo des mélèzes</a> · <a href="carte.html">Carte</a></p>
{f'<h2>Années précoces, années tardives</h2><p class="muted">Écart de la mi-coloration à la date habituelle de chaque zone, médiane des zones mesurées cette année-là (au moins {MIN_ZONES_ANOMALY}). Vers le haut : plus tard.</p><div class="panel">{chart}</div>' if chart else ''}
<h2>Par zone et par année</h2>
<p>Chaque date est encadrée par les deux passages sans nuages qui l'entourent : « ± 5 j » signifie que
le seuil a été franchi quelque part dans un intervalle de 10 jours. « ? » : intervalle de plus de
{MAX_GAP_DAYS} jours, date non retenue. Survoler une case donne l'intervalle exact.</p>
<div class="key"><span><i style="background:var(--early)"></i>au moins 5 jours plus tôt que d'habitude dans la zone</span>
<span><i style="background:var(--late)"></i>au moins 5 jours plus tard</span></div>
{_block(table, names, "mid", "Mi-coloration", "Date où l'indice d'or atteint 50 : la moitié du jaunissement est faite.")}
{_block(table, names, "peak", "Pic des couleurs", "Date où l'indice atteint 85, ou première image où les aiguilles sont tombées.")}
{cam_html}
<h2>Courbes des dix dernières années</h2>
<div class="key">{legend}</div>
<section class="grid">{cards}</section>
</main></body></html>"""
