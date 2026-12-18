"""A finished brief as a standalone HTML page (to email or share) or as Markdown (to paste).

Rendered server-side with everything escaped: the text comes from scraped pages and the model.
The page needs no network beyond the font; filters and expanding cards are a few lines of JS.
"""

from html import escape
from typing import Any

from app.models import AnalysisRun, Organization
from app.scraper import is_web_url
from app.services.periods import as_utc

LEVEL_LABEL = {"critical": "CRITICAL", "high": "HIGH", "watch": "WATCH", "low": "LOW"}
TEAM_LABEL = {"product": "Product team", "sales": "Sales & PMM team", "marketing": "Marketing team", "leadership": "Leadership"}
PRESET_LABEL = {"week": "Weekly", "month": "Monthly", "quarter": "Quarterly", "year": "Yearly", "custom": "Custom"}


def verdict_label(verdict: str, company: str) -> str:
    return {"win": f"{company.upper()} WINS", "gap": "GAP", "parity": "PARITY", "watch": "WATCH"}.get(verdict, verdict.upper())


def brief_title(org: Organization) -> str:
    market = (org.market or "").split("(")[-1].split(")")[0] if "(" in (org.market or "") else ""
    return f"{market + ' ' if market and len(market) <= 12 else ''}Competitive Intelligence Brief"


def _e(v: Any) -> str:
    return escape(str(v or ""))


_CSS = """
:root{--bg:#fafaf9;--bg-surface:#fff;--bg-surface-alt:#f5f4f2;--fg:#1c1917;--fg-muted:#78716c;--fg-faint:#a8a29e;--border:#e7e5e4;--border-strong:#d6d3d1;
--accent:#1d4ed8;--t5:#dc2626;--t5b:#fef2f2;--t4:#ea580c;--t4b:#fff7ed;--t3:#ca8a04;--t3b:#fefce8;--t2:#65a30d;--t2b:#f7fee7;--t1:#6b7280;--t1b:#f9fafb;
--product:#1d4ed8;--productb:#eff6ff;--strategy:#0891b2;--strategyb:#ecfeff;--analyst:#be185d;--analystb:#fdf2f8;--partnership:#059669;--partnershipb:#ecfdf5;
--methodology:#0f766e;--methodologyb:#f0fdfa;--customer:#b45309;--customerb:#fffbeb;--event:#475569;--eventb:#f1f5f9;
--win:#15803d;--winb:#f0fdf4;--gap:#b91c1c;--gapb:#fef2f2;--parity:#ca8a04;--parityb:#fefce8;--watch:#475569;--watchb:#f1f5f9;
--radius:8px;font-family:'DM Sans',system-ui,sans-serif;font-size:15px;line-height:1.55;color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#0c0a09;--bg-surface:#1c1917;--bg-surface-alt:#292524;--fg:#e7e5e4;--fg-muted:#a8a29e;--fg-faint:#78716c;--border:#292524;--border-strong:#44403c;
--accent:#60a5fa;--t5:#f87171;--t5b:#2a1515;--t4:#fb923c;--t4b:#2a1d10;--t3:#facc15;--t3b:#2a2510;--t2:#a3e635;--t2b:#1a2a10;--t1:#9ca3af;--t1b:#1f2025;
--product:#60a5fa;--productb:#14213d;--strategy:#22d3ee;--strategyb:#0c2a30;--analyst:#f472b6;--analystb:#2a1525;--partnership:#34d399;--partnershipb:#0c2a20;
--methodology:#2dd4bf;--methodologyb:#0c2a28;--customer:#fbbf24;--customerb:#2a2110;--event:#94a3b8;--eventb:#1e2530;
--win:#4ade80;--winb:#0c2a15;--gap:#f87171;--gapb:#2a1515;--parity:#fbbf24;--parityb:#2a2510;--watch:#94a3b8;--watchb:#1e2530;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0 auto;max-width:960px;padding:0 16px;background:var(--bg);color:var(--fg)}
.header{padding:32px 0 24px;border-bottom:1px solid var(--border);margin-bottom:24px}
.header h1{font-size:1.6rem;font-weight:700;margin:0 0 4px;letter-spacing:-.02em}
.sub{color:var(--fg-muted);font-size:.85rem}.sub strong{color:var(--fg)}.report-date{font-size:.75rem;color:var(--fg-faint);margin-top:6px}
.exec{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius);padding:18px 20px;margin-bottom:24px;font-size:.85rem;line-height:1.65;color:var(--fg-muted)}
.exec strong{color:var(--fg)}.kpi-row{display:flex;flex-wrap:wrap;gap:16px 28px;margin-top:12px;padding-top:12px;border-top:1px solid var(--border)}
.kpi .v{font-size:1.1rem;font-weight:700;color:var(--fg)}.kpi .l{font-size:.68rem;color:var(--fg-faint);text-transform:uppercase;letter-spacing:.04em}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:28px}
.stat{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px 16px}
.stat .val{font-size:1.5rem;font-weight:700;line-height:1.2}.stat .label{font-size:.72rem;text-transform:uppercase;letter-spacing:.06em;color:var(--fg-muted);margin-top:2px}
.stat.critical .val{color:var(--t5)}.stat.high .val{color:var(--t4)}.stat.watch .val{color:var(--t3)}
.section-head{font-size:.72rem;text-transform:uppercase;letter-spacing:.08em;color:var(--fg-faint);font-weight:600;margin:28px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--border);display:flex;gap:8px;align-items:center}
.count{background:var(--bg-surface-alt);border-radius:10px;padding:1px 7px;font-size:.7rem;color:var(--fg-muted)}
.filters{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:16px}
.filters button{background:var(--bg-surface);border:1px solid var(--border);border-radius:20px;padding:4px 12px;font-size:.75rem;color:var(--fg-muted);cursor:pointer;font-family:inherit}
.filters button.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.news-list{display:flex;flex-direction:column;gap:8px}
.card{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px 16px;display:grid;grid-template-columns:1fr auto;gap:8px 16px;align-items:start;cursor:pointer}
.card:hover{border-color:var(--border-strong)}.card.static{cursor:default}.competitor{font-weight:600;font-size:.85rem}
.headline{font-size:.82rem;color:var(--fg-muted);grid-column:1/-1}.meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;grid-column:1/-1}
.date{font-size:.7rem;color:var(--fg-faint)}
.tag{font-size:.65rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;padding:2px 7px;border-radius:3px}
.tag-product{color:var(--product);background:var(--productb)}.tag-strategy{color:var(--strategy);background:var(--strategyb)}.tag-analyst{color:var(--analyst);background:var(--analystb)}
.tag-partnership{color:var(--partnership);background:var(--partnershipb)}.tag-methodology{color:var(--methodology);background:var(--methodologyb)}
.tag-customer{color:var(--customer);background:var(--customerb)}.tag-event{color:var(--event);background:var(--eventb)}.tag-standing{color:var(--fg-muted);background:var(--bg-surface-alt)}
.threat{font-size:.7rem;font-weight:600;padding:2px 8px;border-radius:10px;white-space:nowrap}
.threat-5{color:var(--t5);background:var(--t5b)}.threat-4{color:var(--t4);background:var(--t4b)}.threat-3{color:var(--t3);background:var(--t3b)}.threat-2{color:var(--t2);background:var(--t2b)}.threat-1{color:var(--t1);background:var(--t1b)}
.detail{display:none;grid-column:1/-1;font-size:.8rem;color:var(--fg-muted);line-height:1.6;padding-top:8px;border-top:1px solid var(--border)}
.card.open .detail,.card.static .detail{display:block}.detail h4{font-size:.75rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--fg);margin:10px 0 4px}
.detail h4:first-child{margin-top:0}.detail p{margin:0 0 4px}.detail a{color:var(--accent)}
.delta{display:inline-block;font-size:.68rem;font-weight:600;padding:2px 7px;border-radius:3px;margin-right:4px}
.delta-win{color:var(--win);background:var(--winb)}.delta-gap{color:var(--gap);background:var(--gapb)}.delta-parity{color:var(--parity);background:var(--parityb)}.delta-watch{color:var(--watch);background:var(--watchb)}
.rec-grid{display:grid;gap:12px}.rec{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px 16px}
.team{font-size:.68rem;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--accent);margin-bottom:6px}
.rec ul{margin:0;padding-left:18px;font-size:.82rem;color:var(--fg-muted)}.rec li{margin-bottom:4px}.rec li strong{color:var(--fg)}
.footer{margin-top:40px;padding:16px 0;border-top:1px solid var(--border);font-size:.7rem;color:var(--fg-faint);text-align:center}
@media (max-width:600px){.header h1{font-size:1.3rem}.stats{grid-template-columns:repeat(2,1fr)}.card{grid-template-columns:1fr}}
"""

_JS = """
document.querySelectorAll('.card:not(.static)').forEach(c=>c.addEventListener('click',e=>{if(e.target.closest('a'))return;c.classList.toggle('open')}));
const f=document.getElementById('filters');
if(f)f.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
f.querySelectorAll('button').forEach(x=>x.classList.toggle('active',x===b));const v=b.dataset.filter;let n=0;
document.querySelectorAll('#news .card').forEach(c=>{const show=v==='all'||c.dataset.level===v||c.dataset.category===v;c.hidden=!show;if(show)n++});
document.getElementById('news-count').textContent=n});
"""


def _delta(d: dict[str, Any], company: str) -> str:
    v = d.get("verdict", "watch")
    return f'<span class="delta delta-{_e(v)}">{_e(verdict_label(v, company))}</span> {_e(d.get("text"))} '


def _card(c: dict[str, Any], company: str) -> str:
    detail = [f"<h4>What happened</h4><p>{_e(c['claim'])}</p>"] if c.get("claim") else []
    if c.get("our_equivalent"):
        detail.append(f"<h4>{_e(company)} equivalent</h4><p>{_e(c['our_equivalent'])}</p>")
    if c.get("deltas"):
        detail.append("<h4>Delta</h4><p>" + "".join(_delta(d, company) for d in c["deltas"]) + "</p>")
    if c.get("sales_line"):
        detail.append(f"<h4>Sales line</h4><p>{_e(c['sales_line'])}</p>")
    if c.get("sources"):
        links = " · ".join(
            f'<a href="{_e(s["url"])}" target="_blank" rel="noopener noreferrer">{_e(s["title"])}</a>' if is_web_url(s.get("url")) else _e(s["title"])
            for s in c["sources"]
        )
        detail.append(f"<h4>Sources</h4><p>{links}</p>")
    standing = '<span class="tag tag-standing">standing</span>' if c.get("standing") else ""
    return (
        f'<div class="card" data-level="{_e(c["level"])}" data-category="{_e(c["category"])}">'
        f'<div class="competitor">{_e(c["competitor"])}</div>'
        f'<span class="threat threat-{int(c["threat"])}">{LEVEL_LABEL.get(c["level"], "")} {int(c["threat"])}/5</span>'
        f'<div class="headline">{_e(c["headline"])}</div>'
        f'<div class="meta"><span class="tag tag-{_e(c["category"])}">{_e(c["category"])}</span>{standing}<span class="date">{_e(c["date"])}</span></div>'
        f'<div class="detail">{"".join(detail)}</div></div>'
    )


def _dive(d: dict[str, Any], company: str) -> str:
    v = d.get("verdict", "watch")
    return (
        f'<div class="card static"><div class="competitor" style="grid-column:1/-1">{_e(d["title"])}</div><div class="detail">'
        f'<h4>{_e(d["them_label"])}</h4><p>{_e(d["them"])}</p><h4>{_e(d["us_label"])}</h4><p>{_e(d["us"])}</p>'
        f'<h4>Verdict</h4><p><span class="delta delta-{_e(v)}">{_e(verdict_label(v, company))}</span> {_e(d["verdict_text"])}</p></div></div>'
    )


def _rec(t: dict[str, Any]) -> str:
    items = []
    for r in t["items"]:
        prio = {"high": "HIGH", "medium": "MED", "low": "LOW"}.get(r["priority"], "")
        lead = f"{prio} — {r['lead']}" if r.get("lead") else prio
        items.append(f"<li><strong>{_e(lead)}:</strong> {_e(r['text'])}</li>")
    return f'<div class="rec"><div class="team">{_e(TEAM_LABEL.get(t["team"], t["team"]))}</div><ul>{"".join(items)}</ul></div>'


def html_export(run: AnalysisRun, org: Organization) -> str:
    c = run.content or {}
    company = org.company
    cards = c.get("cards") or []
    counts = c.get("counts") or {}
    present = [cat for cat in ("product", "strategy", "partnership", "analyst", "methodology", "customer", "event") if any(x["category"] == cat for x in cards)]
    levels = [lv for lv in ("critical", "high", "watch") if counts.get(lv)]
    buttons = '<button class="active" data-filter="all">All</button>' + "".join(
        f'<button data-filter="{x}">{x.capitalize()}</button>' for x in [*levels, *present]
    )
    figures = "".join(f'<div class="kpi"><div class="v">{_e(f["value"])}</div><div class="l">{_e(f["label"])}</div></div>' for f in c.get("key_figures") or [])
    when = as_utc(run.finished_at or run.created_at)
    standing = " plus standing items" if any(x.get("standing") for x in cards) else ""
    watch = "".join(f"<li>{_e(w)}</li>" for w in c.get("watch_next") or [])
    quiet = f"<p class='date'>No activity captured for: {_e(', '.join(c['quiet']))}</p>" if c.get("quiet") else ""
    body = f"""
<div class="header"><h1>{_e(brief_title(org))}</h1>
<div class="sub">{_e(company)} &mdash; <strong>{_e(org.market or "the competitive landscape")}</strong></div>
<div class="report-date">Generated {when:%B} {when.day}, {when.year} &middot; {_e(PRESET_LABEL.get(run.preset, ""))} run covering {_e(run.period_label)}{standing}</div></div>
<div class="exec"><strong>Market snapshot.</strong> {_e(c.get("snapshot"))}{f'<div class="kpi-row">{figures}</div>' if figures else ""}</div>
<div class="stats">
<div class="stat critical"><div class="val">{counts.get("critical", 0)}</div><div class="label">Critical (5)</div></div>
<div class="stat high"><div class="val">{counts.get("high", 0)}</div><div class="label">High (4)</div></div>
<div class="stat watch"><div class="val">{counts.get("watch", 0)}</div><div class="label">Watch (3)</div></div>
<div class="stat"><div class="val">{counts.get("low", 0)}</div><div class="label">Low (1-2)</div></div></div>
<div class="section-head">Competitor news matrix <span class="count" id="news-count">{len(cards)}</span></div>
<div class="filters" id="filters">{buttons}</div>
<div class="news-list" id="news">{"".join(_card(x, company) for x in cards)}</div>{quiet}
{f'<div class="section-head">Deep-dive delta analysis <span class="count">{len(c["deep_dives"])}</span></div><div class="news-list">' + "".join(_dive(d, company) for d in c["deep_dives"]) + "</div>" if c.get("deep_dives") else ""}
{f'<div class="section-head">Strategic recommendations <span class="count">{len(c["recommendations"])}</span></div><div class="rec-grid">' + "".join(_rec(t) for t in c["recommendations"]) + "</div>" if c.get("recommendations") else ""}
{f'<div class="section-head">Watch next</div><div class="rec"><ul>{watch}</ul></div>' if watch else ""}
<div class="footer">{_e(company)} Competitive Intelligence &middot; Confidential &middot; Generated by WatchBot</div>"""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(brief_title(org))} · {_e(run.period_label)}</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400;9..40,600;9..40,700&display=swap">
<style>{_CSS}</style></head><body>{body}<script>{_JS}</script></body></html>
"""


def markdown_export(run: AnalysisRun, org: Organization) -> str:
    c = run.content or {}
    company = org.company
    counts = c.get("counts") or {}
    lines = [
        f"# {brief_title(org)}: {run.period_label}",
        "",
        f"**Market snapshot.** {c.get('snapshot', '')}",
    ]
    if c.get("key_figures"):
        lines += [""] + [f"- **{f['value']}** {f['label']}" for f in c["key_figures"]]
    lines += [
        "",
        f"Critical: {counts.get('critical', 0)} · High: {counts.get('high', 0)} · Watch: {counts.get('watch', 0)} · Low: {counts.get('low', 0)}",
        "",
        "## Competitor news matrix",
    ]
    for x in c.get("cards") or []:
        first = (x.get("sources") or [{}])[0].get("url")
        src = f" ([source](<{first}>))" if is_web_url(first) and not any(ch in first for ch in "<> ") else ""
        standing = " · standing" if x.get("standing") else ""
        lines += ["", f"### {x['competitor']}: {x['headline']}", f"_{LEVEL_LABEL.get(x['level'], '')} {x['threat']}/5 · {x['category']} · {x['date']}{standing}_{src}", ""]
        if x.get("claim"):
            lines.append(x["claim"])
        if x.get("our_equivalent"):
            lines += ["", f"**{company} equivalent:** {x['our_equivalent']}"]
        lines += [f"- **{verdict_label(d['verdict'], company)}** {d['text']}" for d in x.get("deltas") or []]
    if c.get("deep_dives"):
        lines += ["", "## Deep-dive delta analysis"]
        for d in c["deep_dives"]:
            lines += ["", f"### {d['title']}", f"- **{d['them_label']}:** {d['them']}", f"- **{d['us_label']}:** {d['us']}", f"- **{verdict_label(d['verdict'], company)}** {d['verdict_text']}"]
    if c.get("recommendations"):
        lines += ["", "## Strategic recommendations"]
        for t in c["recommendations"]:
            lines += ["", f"**{TEAM_LABEL.get(t['team'], t['team'])}**"]
            lines += [f"- **{r['priority'].upper()}{' — ' + r['lead'] if r.get('lead') else ''}:** {r['text']}" for r in t["items"]]
    if c.get("watch_next"):
        lines += ["", "## Watch next"] + [f"- {w}" for w in c["watch_next"]]
    if c.get("quiet"):
        lines += ["", f"_No activity captured for: {', '.join(c['quiet'])}_"]
    return "\n".join(lines).strip() + "\n"
