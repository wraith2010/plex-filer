"""Web dashboard: run history, per-file outcomes and logs, and the review queue with fixes.

    python -m plex_filer.web -c /etc/plex-filer/config.toml

Standard library only. Set WEB_PASSWORD (env file) to require a login: any user
name, that password. POSTs must come from the dashboard's own pages.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import html
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .config import Config, load_config
from .history import History
from .ledger import Ledger
from .review import ActionError, Held, ReviewQueue

log = logging.getLogger("plex-filer.web")

DEPLOYED_FILE = Path(__file__).resolve().parent.parent / "DEPLOYED"
SERVICE, TIMER = "plex-filer.service", "plex-filer.timer"
MAX_BODY = 64 * 1024


# ------------------------------------------------------------------ helpers
def e(v) -> str:
    return "" if v is None else html.escape(str(v), quote=True)


def when(ts: float | None) -> str:
    """A timestamp the page's script turns into local time + 'x min ago'."""
    if not ts:
        return "-"
    return (f'<time data-ts="{ts:.0f}">'
            f'{time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))}</time>')


def duration(a: float | None, b: float | None) -> str:
    if not (a and b):
        return "-"
    s = int(b - a)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def size(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.0f} MB"
    return f"{n / 1024:.0f} KB"


OUTCOME_CLASS = {
    "filed": "ok", "web:filed": "ok", "duplicate": "muted", "junk": "muted",
    "source_deleted": "muted", "review": "warn", "retry_later": "warn",
    "error": "bad", "web:retry": "info", "web:deleted": "muted",
}


def badge(text: str, cls: str | None = None) -> str:
    return f'<span class="badge {cls or OUTCOME_CLASS.get(text, "muted")}">{e(text)}</span>'


def guess_text(ident: dict | None) -> str:
    if not ident:
        return "no answer"
    kind, title = ident.get("kind"), ident.get("title")
    out = kind or "?"
    if title:
        out += f" “{title}"
        if ident.get("year"):
            out += f" ({ident['year']})"
        if kind == "episode" and ident.get("season") is not None and ident.get("episode") is not None:
            out += f" S{ident['season']:02d}E{ident['episode']:02d}"
            if ident.get("episode_end"):
                out += f"-E{ident['episode_end']:02d}"
        out += "”"
    if ident.get("confidence") is not None:
        out += f", {float(ident['confidence']):.2f}"
    return out


def systemd_state() -> dict[str, dict[str, str]]:
    """{unit: {property: value}} for the filer's service and timer; {} when systemd isn't there."""
    try:
        r = subprocess.run(
            ["systemctl", "show", SERVICE, TIMER, "--timestamp=unix",
             "-p", "Id", "-p", "ActiveState", "-p", "NextElapseUSecRealtime",
             "-p", "ExecMainStartTimestamp"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    units: dict[str, dict[str, str]] = {}
    for block in r.stdout.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in props:
            units[props["Id"]] = props
    return units


def unix_ts(v: str | None) -> float | None:
    if v and v.startswith("@"):
        try:
            return float(v[1:])
        except ValueError:
            return None
    return None


# ------------------------------------------------------------------- layout
CSS = """
:root{--bg:#f6f7f9;--fg:#1d2330;--card:#fff;--line:#e2e5ea;--muted:#6b7280;--accent:#2f6fde;
--ok:#1f8a4c;--warn:#b26a00;--bad:#c62828;--info:#2f6fde;--code:#f0f2f5}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--fg:#e4e7ec;--card:#1a1e24;--line:#2b3038;
--muted:#9aa3af;--accent:#6aa0ff;--ok:#4cc47f;--warn:#f0a43a;--bad:#ff6b6b;--info:#6aa0ff;--code:#232830}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:20px;padding:10px 24px;background:var(--card);border-bottom:1px solid var(--line);flex-wrap:wrap}
header .brand{font-weight:600}
nav a{margin-right:14px;color:var(--muted);text-decoration:none;padding:4px 0}
nav a.on{color:var(--fg);border-bottom:2px solid var(--accent)}
header .status{margin-left:auto;display:flex;gap:12px;align-items:center;color:var(--muted)}
main{padding:20px 24px;max-width:1300px}
h1{font-size:20px;margin:4px 0 16px}h2{font-size:15px;margin:24px 0 8px}
a{color:var(--accent)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.card .k{color:var(--muted);font-size:12px}.card .v{font-size:20px;font-weight:600;margin-top:2px}
.card .s{color:var(--muted);font-size:12px;margin-top:2px}
table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:500;background:var(--bg)}
tr:last-child td{border-bottom:0}
td:first-child{white-space:nowrap}
td.num{text-align:right;font-variant-numeric:tabular-nums}
.path{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12.5px;word-break:break-all}
.muted{color:var(--muted)}
.badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;border:1px solid currentColor;white-space:nowrap}
.badge.ok{color:var(--ok)}.badge.warn{color:var(--warn)}.badge.bad{color:var(--bad)}.badge.info{color:var(--info)}.badge.muted{color:var(--muted)}
.flash{padding:10px 14px;border-radius:8px;margin-bottom:14px;border:1px solid}
.flash.ok{color:var(--ok)}.flash.bad{color:var(--bad)}
.item{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin-bottom:14px}
.item h3{margin:0 0 6px;font-size:15px;word-break:break-all}
.item dl{display:grid;grid-template-columns:110px 1fr;gap:3px 12px;margin:8px 0}
.item dt{color:var(--muted)}.item dd{margin:0}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px;align-items:flex-start}
.actions form{margin:0}
button,.btn{font:inherit;padding:5px 12px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--fg);cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.danger{color:var(--bad);border-color:var(--bad);background:transparent}
input,select{font:inherit;padding:4px 8px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
details{margin-top:10px}summary{cursor:pointer;color:var(--accent)}
.fileas{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:8px}
.fileas input.t{width:260px}.fileas input.n{width:70px}
output{display:block;margin-top:6px}
pre,code{background:var(--code);border-radius:6px}
pre{padding:8px 10px;overflow-x:auto;font-size:12.5px;margin:4px 0}
.log{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12.5px;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 10px;white-space:pre-wrap;word-break:break-all}
.log .WARNING{color:var(--warn)}.log .ERROR,.log .CRITICAL{color:var(--bad)}
.toolbar{display:flex;gap:12px;align-items:center;margin-bottom:12px}
.empty{color:var(--muted);padding:20px;text-align:center;background:var(--card);border:1px dashed var(--line);border-radius:8px}
"""

JS = """
function rel(ts){const d=(Date.now()/1000-ts),a=Math.abs(d),f=d<0;
 const s=a<60?'just now':a<3600?Math.round(a/60)+' min':a<86400?Math.round(a/3600)+' h':Math.round(a/86400)+' d';
 return s==='just now'?s:(f?'in '+s:s+' ago');}
for(const t of document.querySelectorAll('time[data-ts]')){const ts=+t.dataset.ts,d=new Date(ts*1000);
 t.title=d.toLocaleString();t.textContent=(Math.abs(Date.now()/1000-ts)<86400*2?rel(ts):d.toLocaleString([], {dateStyle:'medium',timeStyle:'short'}));}
for(const f of document.querySelectorAll('form.fileas')){const out=f.querySelector('output');
 const kind=f.querySelector('select[name=kind]');
 const sync=()=>{for(const el of f.querySelectorAll('.ep'))el.style.display=kind.value==='episode'?'':'none';};
 let timer;const go=()=>{sync();clearTimeout(timer);timer=setTimeout(async()=>{
  const q=new URLSearchParams(new FormData(f));q.delete('action');
  try{const r=await (await fetch('/api/preview?'+q)).json();
   out.textContent=r.dest?('→ '+r.dest):(r.error||'');out.className=r.dest?'path':'muted';}catch(e){}},250);};
 f.addEventListener('input',go);go();}
"""


def page(title: str, body: str, active: str = "", status: str = "") -> str:
    tabs = [("/", "Overview"), ("/review", "Review"), ("/runs", "Runs"),
            ("/pending", "Pending"), ("/search", "Search")]
    nav = "".join(f'<a href="{h}" class="{"on" if h == active else ""}">{e(t)}</a>' for h, t in tabs)
    return (f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{e(title)} · plex-filer</title><style>{CSS}</style></head><body>"
            f"<header><span class=brand>plex-filer</span><nav>{nav}</nav>"
            f"<div class=status>{status}</div></header>"
            f"<main>{body}</main><script>{JS}</script></body></html>")


def flash(q: dict[str, str]) -> str:
    out = ""
    if q.get("msg"):
        out += f'<div class="flash ok">{e(q["msg"])}</div>'
    if q.get("err"):
        out += f'<div class="flash bad">{e(q["err"])}</div>'
    return out


# ---------------------------------------------------------------- the app
class App:
    def __init__(self, cfg: Config, password: str | None = None):
        self.cfg = cfg
        self.password = password

    @contextmanager
    def stores(self) -> Iterator[tuple[Ledger, History]]:
        ledger, history = Ledger(self.cfg.db_path), History(self.cfg.db_path)
        try:
            yield ledger, history
        finally:
            ledger.close()
            history.close()

    # --------------------------------------------------------------- status
    def status_bar(self, units: dict) -> str:
        svc, tmr = units.get(SERVICE, {}), units.get(TIMER, {})
        parts = []
        if svc.get("ActiveState") in ("activating", "active"):
            parts.append(badge("filing now", "info"))
        nxt = unix_ts(tmr.get("NextElapseUSecRealtime"))
        if nxt:
            parts.append(f"next run {when(nxt)}")
        elif tmr and tmr.get("ActiveState") != "active":
            parts.append(badge("timer off", "warn"))
        parts.append('<form method=post action="/run-now" style="margin:0">'
                     '<button title="Start a filing run now">Run now</button></form>')
        return " ".join(parts)

    # ---------------------------------------------------------------- pages
    def overview(self, q: dict) -> str:
        units = systemd_state()
        with self.stores() as (ledger, history):
            last = history.last_run()
            active = history.runs(limit=1)
            errors = history.recent_errors(days=7)
            recent = [ev for ev in history.recent_events(limit=40) if ev["outcome"] != "source_deleted"][:25]
            queue = ReviewQueue(self.cfg, ledger).items()
        deployed = DEPLOYED_FILE.read_text().split() if DEPLOYED_FILE.is_file() else []

        def card(k, v, s="", href=None):
            v = f'<a href="{href}">{v}</a>' if href else v
            return f'<div class=card><div class=k>{k}</div><div class=v>{v}</div><div class=s>{s}</div></div>'

        cards = [card("Needs review", len(queue), "files in the review folder", "/review")]
        if last:
            st = last["stats"]
            res = ("running or died" if not last["finished"] else
                   f'{st.get("filed", 0)} filed, {st.get("review", 0)} review, {len(last["errors"])} errors')
            cards.append(card("Last run", when(last["started"]), e(res), f'/runs/{last["id"]}'))
        else:
            cards.append(card("Last run", "never", "no runs recorded yet"))
        if active and last and active[0]["id"] != last["id"]:
            a = active[0]
            cards.append(card("Last run with activity", when(a["started"]),
                              f'{a["stats"].get("filed", 0)} filed', f'/runs/{a["id"]}'))
        nxt = unix_ts(units.get(TIMER, {}).get("NextElapseUSecRealtime"))
        cards.append(card("Next run", when(nxt) if nxt else "-",
                          "timer" + ("" if units else " status unavailable")))
        if deployed:
            cards.append(card("Deployed", e(deployed[0][:8]), when(_iso_ts(deployed[1:]))))

        body = [flash(q), '<h1>Overview</h1><div class=cards>', *cards, "</div>"]
        body.append("<h2>Errors in the last 7 days</h2>")
        if errors:
            body.append("<table><tr><th>When</th><th>Error</th></tr>" + "".join(
                f'<tr><td><a href="/runs/{x["run_id"]}">{when(x["ts"])}</a></td><td>{e(x["msg"])}</td></tr>'
                for x in errors[:30]) + "</table>")
        else:
            body.append('<div class=empty>No errors.</div>')
        body.append("<h2>Recent activity</h2>")
        body.append(self.events_table(recent, show_run=True) if recent
                    else '<div class=empty>Nothing filed yet.</div>')
        return page("Overview", "".join(body), "/", self.status_bar(units))

    def events_table(self, events: list[dict], show_run: bool = False) -> str:
        rows = []
        for ev in events:
            run = (f'<a href="/runs/{ev["run_id"]}">run {ev["run_id"]}</a>' if ev.get("run_id")
                   else '<span class=muted>dashboard</span>')
            dest = f'<div class="path muted">→ {e(ev["dest"])}</div>' if ev.get("dest") else ""
            claude = (f'<div class=muted>Claude: {e(guess_text(ev["ident"]))}</div>'
                      if ev.get("ident") and ev["outcome"] not in ("source_deleted",) else "")
            rows.append(
                f'<tr><td>{when(ev["ts"])}{"<br>" + run if show_run else ""}</td>'
                f'<td>{badge(ev["outcome"])}</td><td>{e(ev.get("mode") or "")}</td>'
                f'<td><div class=path>{e(ev.get("source") or "")}</div>{dest}</td>'
                f'<td>{e(ev.get("detail") or "")}{claude}</td></tr>')
        return ("<table><tr><th>When</th><th>Outcome</th><th></th><th>File</th><th>Detail</th></tr>"
                + "".join(rows) + "</table>")

    def runs_page(self, q: dict) -> str:
        quiet = q.get("quiet") == "1"
        before = int(q["before"]) if q.get("before", "").isdigit() else None
        with self.stores() as (_, history):
            runs = history.runs(limit=50, before=before, include_quiet=quiet)
        rows = []
        for r in runs:
            st = r["stats"]
            status = (badge("unfinished", "warn") if not r["finished"] else
                      badge("errors", "bad") if r["errors"] else
                      badge("ok", "ok") if not r["quiet"] else badge("quiet", "muted"))
            rows.append(
                f'<tr><td><a href="/runs/{r["id"]}">{when(r["started"])}</a></td><td>{status}</td>'
                f'<td class=num>{duration(r["started"], r["finished"])}</td>'
                + "".join(f'<td class=num>{st.get(k, 0) or ""}</td>'
                          for k in ("filed", "review", "duplicate", "junk", "source_deleted"))
                + f'<td class=num>{len(r["errors"]) or ""}</td></tr>')
        toggle = ('<a href="/runs">hide quiet runs</a>' if quiet
                  else '<a href="/runs?quiet=1">show quiet runs</a>')
        more = ""
        if len(runs) == 50:
            more = f'<p><a href="/runs?{urlencode({"before": runs[-1]["id"], "quiet": int(quiet)})}">Older →</a></p>'
        table = ("<table><tr><th>Started</th><th>Result</th><th>Took</th><th>Filed</th><th>Review</th>"
                 "<th>Duplicate</th><th>Junk</th><th>Source deleted</th><th>Errors</th></tr>"
                 + "".join(rows) + "</table>") if rows else '<div class=empty>No runs.</div>'
        body = f'<h1>Runs</h1><div class=toolbar>{toggle}</div>{table}{more}'
        return page("Runs", body, "/runs", self.status_bar(systemd_state()))

    def run_page(self, run_id: int) -> str | None:
        with self.stores() as (_, history):
            r = history.run(run_id)
            if r is None:
                return None
            events, logs = history.events(run_id), history.logs(run_id)
        st = r["stats"]
        summary = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in st.items() if v) or "nothing to do"
        body = [f'<h1>Run {r["id"]}</h1>',
                f'<p>{when(r["started"])} on {e(r["host"])} · took {duration(r["started"], r["finished"])}'
                f' · {e(summary)}</p>']
        if not r["finished"]:
            body.append('<div class="flash bad">This run has not finished: it is still going, or it was '
                        'killed (check <code>journalctl -u plex-filer</code>).</div>')
        if r["errors"]:
            body.append("<h2>Errors</h2><ul>" + "".join(f"<li>{e(x)}</li>" for x in r["errors"]) + "</ul>")
        body.append(f"<h2>Files ({len(events)})</h2>")
        body.append(self.events_table(events) if events else '<div class=empty>No files handled.</div>')
        body.append(f"<h2>Log ({len(logs)} lines)</h2><div class=log>" + "\n".join(
            f'<span class="{e(x["level"])}">{time.strftime("%H:%M:%S", time.localtime(x["ts"]))} '
            f'{e(x["level"]):<7} {e(x["msg"])}</span>' for x in logs) + "</div>")
        return page(f"Run {run_id}", "".join(body), "/runs", self.status_bar(systemd_state()))

    def review_page(self, q: dict) -> str:
        with self.stores() as (ledger, _):
            items = ReviewQueue(self.cfg, ledger).items()
        body = [flash(q), f"<h1>Review queue ({len(items)})</h1>"]
        if not items:
            body.append('<div class=empty>Nothing waiting for review.</div>')
        body += [self.review_item(h) for h in items]
        return page("Review", "".join(body), "/review", self.status_bar(systemd_state()))

    def review_item(self, h: Held) -> str:
        it, ident = h.item, h.item.ident
        hid = f'<input type=hidden name=id value="{e(h.id)}">'

        def button(action: str, label: str, cls: str = "", extra: str = "", confirm: str = "") -> str:
            onsubmit = f' onsubmit="return confirm(\'{confirm}\')"' if confirm else ""
            return (f'<form method=post action="/review"{onsubmit}>{hid}'
                    f'<input type=hidden name=action value="{action}">{extra}'
                    f'<button class="{cls}">{label}</button></form>')

        actions = []
        if h.suggested:
            actions.append(button("file_suggested", "File as Claude suggests", "primary"))
        if it.mode == "tv":
            actions.append(button("retry", "Retry"))
            if ident and ident.kind == "movie":
                actions.append(button("retry_movie", "Send to the movie filer"))
        else:
            actions.append(button(
                "retry", "Retry", extra='<input name=new_name placeholder="optional: Correct Title (Year)" '
                                        'size=28 title="Rename before retrying">'))
        actions.append(button("delete", "Delete", "danger", confirm="Delete this file for good?"))

        g = ident or None
        kind = "episode" if (g and g.kind == "episode") or (not g and it.mode == "tv") else "movie"

        def val(v):
            return "" if v is None else e(v)
        fileas = (
            f'<details><summary>File under another name</summary>'
            f'<form method=post action="/review" class=fileas>{hid}'
            f'<input type=hidden name=action value="file_as">'
            f'<select name=kind><option value=movie {"selected" if kind == "movie" else ""}>Movie</option>'
            f'<option value=episode {"selected" if kind == "episode" else ""}>Episode</option></select>'
            f'<input class=t name=title placeholder=Title value="{val(g.title if g else None)}" required>'
            f'<input class=n name=year placeholder=Year value="{val(g.year if g else None)}">'
            f'<span class=ep>S <input class=n name=season value="{val(g.season if g else None)}"></span>'
            f'<span class=ep>E <input class=n name=episode value="{val(g.episode if g else None)}"></span>'
            f'<span class=ep>to E <input class=n name=episode_end placeholder="(opt)" '
            f'value="{val(g.episode_end if g else None)}"></span>'
            f'<button class=primary>File it</button><output class=muted></output></form></details>')

        shell = "".join(f"<div class=muted>{e(label)}</div><pre>{e(cmd)}</pre>" for label, cmd in h.commands)
        mode_note = "" if h.mode_known else ' <span class=muted title="old item: guessed from Claude\'s answer">(guessed)</span>'
        notes = f'<div class=muted>“{e(ident.notes)}”</div>' if ident and ident.notes else ""
        sugg = f'<dd class=path>{e(h.suggested)}</dd>' if h.suggested else '<dd class=muted>none</dd>'
        return (
            f'<div class=item><h3>{e(it.source)}</h3>'
            f'{badge(it.mode)}{mode_note} {badge(it.reason, "warn")} '
            f'<span class=muted>{size(h.size)} · held since {when(h.mtime)}</span>'
            f'<dl><dt>Problem</dt><dd>{e(h.problem)}</dd>'
            f'<dt>Claude</dt><dd>{e(guess_text(ident.__dict__ if ident else None))}{notes}</dd>'
            f'<dt>Suggested</dt>{sugg}'
            f'<dt>Held at</dt><dd class=path>{e(h.path.as_posix())}</dd></dl>'
            f'<div class=actions>{"".join(actions)}</div>{fileas}'
            f'<details><summary>Shell equivalents</summary>{shell}</details></div>')

    def pending_page(self) -> str:
        with self.stores() as (ledger, _):
            rows = pending(self.cfg, ledger)
        cls = {"downloading": "info", "queued": "ok", "junk": "muted", "stuck": "warn", "missing": "bad"}
        table = ("<table><tr><th>State</th><th></th><th>File</th><th>Size</th><th>Modified</th><th>Detail</th></tr>"
                 + "".join(
                     f'<tr><td>{badge(r["state"], cls.get(r["state"]))}</td><td>{e(r["mode"])}</td>'
                     f'<td class=path>{e(r["rel"])}</td><td class=num>{size(r["size"]) if r["size"] else ""}</td>'
                     f'<td>{when(r["mtime"])}</td><td>{r["note"]}</td></tr>' for r in rows)
                 + "</table>") if rows else '<div class=empty>Every video in the source folders has been handled.</div>'
        body = ("<h1>Pending</h1><p class=muted>Videos in the source folders that the filer has not dealt with "
                f"yet, and why. Files must be untouched for {self.cfg.age_minutes} min before they are "
                "picked up.</p>" + table)
        return page("Pending", body, "/pending", self.status_bar(systemd_state()))

    def search_page(self, q: dict) -> str:
        text = q.get("q", "").strip()
        body = [f'<h1>Search</h1><form class=toolbar method=get action="/search">'
                f'<input name=q value="{e(text)}" placeholder="part of a file name" size=50 autofocus>'
                f'<button class=primary>Search</button></form>']
        if text:
            with self.stores() as (ledger, history):
                events = history.search_events(text)
                handled = ledger.search(text)
            body.append(f"<h2>History ({len(events)})</h2>")
            body.append(self.events_table(events, show_run=True) if events
                        else f'<div class=empty>No history mentions that (history goes back '
                             f'{self.cfg.history_days} days).</div>')
            body.append(f"<h2>Ledger ({len(handled)})</h2><p class=muted>Every file the filer has ever "
                        "handled, keyed by path, size and modification time.</p>")
            if handled:
                body.append("<table><tr><th>Handled</th><th>Status</th><th></th><th>Source file</th>"
                            "<th>Copy</th></tr>" + "".join(
                                f'<tr><td>{when(h["ts"])}</td><td>{badge(h["status"])}</td><td>{e(h["mode"])}</td>'
                                f'<td class=path>{e(h["rel"])}<div class=muted>{size(h["size"])}</div></td>'
                                f'<td class=path>{e(h["dest"] or "")}'
                                f'{"" if not h["dest"] or Path(h["dest"]).exists() else " <span class=badge bad>missing</span>"}'
                                f'</td></tr>' for h in handled) + "</table>")
            else:
                body.append('<div class=empty>Not in the ledger: never handled.</div>')
        return page("Search", "".join(body), "/search", self.status_bar(systemd_state()))

    # -------------------------------------------------------------- actions
    def review_action(self, form: dict[str, str]) -> tuple[str, str]:
        """Returns (msg, err) for the redirect."""
        action, item_id = form.get("action", ""), form.get("id", "")
        fields = {k: form.get(k) for k in ("kind", "title", "year", "season", "episode", "episode_end")}
        try:
            with self.stores() as (ledger, history):
                rq = ReviewQueue(self.cfg, ledger, history)
                if action == "file_suggested":
                    return rq.file_suggested(item_id), ""
                if action == "file_as":
                    return rq.file_as(item_id, **fields), ""
                if action == "retry":
                    return rq.retry(item_id, new_name=form.get("new_name", "")), ""
                if action == "retry_movie":
                    return rq.retry(item_id, as_movie=True), ""
                if action == "delete":
                    return rq.delete(item_id), ""
                return "", f"Unknown action {action!r}"
        except ActionError as ex:
            return "", str(ex)

    def preview(self, q: dict) -> dict:
        fields = {k: q.get(k) for k in ("kind", "title", "year", "season", "episode", "episode_end")}
        try:
            with self.stores() as (ledger, _):
                return {"dest": ReviewQueue(self.cfg, ledger).preview(q.get("id", ""), **fields).as_posix()}
        except ActionError as ex:
            return {"error": str(ex)}

    def run_now(self) -> tuple[str, str]:
        try:
            r = subprocess.run(["systemctl", "start", "--no-block", "--no-ask-password", SERVICE],
                               capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as ex:
            return "", f"Could not start the filer: {ex}"
        if r.returncode:
            return "", ("Could not start the filer: " + (r.stderr.strip() or f"exit {r.returncode}")
                        + " (see 'Run now' in deploy/SETUP.md for the polkit rule)")
        return "Filing run started. Refresh in a minute to see it.", ""


def _iso_ts(parts: list[str]) -> float | None:
    if not parts:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(parts[0]).timestamp()
    except ValueError:
        return None


def pending(cfg: Config, ledger: Ledger) -> list[dict]:
    """Videos in the sources not yet dealt with (or stuck), mirroring Filer.scan's rules."""
    now = time.time()
    cutoff = now - cfg.age_minutes * 60
    min_bytes = cfg.min_video_mb * 1024 * 1024
    out: list[dict] = []
    for mode, source in (("tv", cfg.tv_source), ("movie", cfg.movie_source)):
        if not source.is_dir():
            out.append({"mode": mode, "rel": source.as_posix(), "state": "missing", "size": 0,
                        "mtime": None, "note": "source folder missing or unmounted"})
            continue
        for p in source.rglob("*"):
            try:
                if not p.is_file() or p.suffix.lower() not in cfg.video_extensions:
                    continue
                st = p.stat()
            except OSError:
                continue
            rel = p.relative_to(source).as_posix()
            row = {"mode": mode, "rel": rel, "size": st.st_size, "mtime": st.st_mtime}
            if st.st_mtime > cutoff:
                out.append(row | {"state": "downloading",
                                  "note": f"too new: picked up {when(st.st_mtime + cfg.age_minutes * 60)}"})
                continue
            handled = ledger.get(Ledger.key(mode, rel, st.st_size, st.st_mtime))
            if handled:
                status, dest = handled
                if mode == "movie" and cfg.delete_movie_source:
                    if status in ("filed", "duplicate", "review") and not (dest and Path(dest).exists()):
                        note = (f"was {e(status)} to <span class=path>{e(dest)}</span> but that copy is missing, "
                                "so the source is kept. Touch it to re-queue.")
                    else:
                        note = f"already {e(status)}; the source is deleted on the next run"
                    out.append(row | {"state": "stuck", "note": note})
                continue
            if any(m in p.name.lower() for m in cfg.sample_markers) or st.st_size < min_bytes:
                out.append(row | {"state": "junk", "note": "sample or too small: will be skipped"})
            else:
                out.append(row | {"state": "queued", "note": "will be identified on the next run"})
    order = {"missing": 0, "stuck": 1, "queued": 2, "downloading": 3, "junk": 4}
    return sorted(out, key=lambda r: (order[r["state"]], r["mode"], r["rel"]))


# ------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "plex-filer"
    app: App  # bound per server by serve()

    def log_message(self, fmt, *args):  # keep the journal quiet: requests are logged at debug
        log.debug("%s " + fmt, self.address_string(), *args)

    def _send(self, status: int, body: str | bytes, ctype: str = "text/html; charset=utf-8",
              headers: dict[str, str] | None = None) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "frame-ancestors 'none'; form-action 'self'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to: str) -> None:
        self._send(HTTPStatus.SEE_OTHER, "", headers={"Location": to})

    def _authorized(self) -> bool:
        pw = self.app.password
        if not pw:
            return True
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            _, _, given = base64.b64decode(h[6:]).decode().partition(":")
        except ValueError:
            return False
        return hmac.compare_digest(given.encode(), pw.encode())

    def _same_origin(self) -> bool:
        """POSTs only from our own pages (stops other sites submitting forms with your login)."""
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if not origin:
            return site == "same-origin"
        return urlsplit(origin).netloc == self.headers.get("Host")

    def _query(self) -> tuple[str, dict[str, str]]:
        u = urlsplit(self.path)
        return u.path, {k: v[-1] for k, v in parse_qs(u.query).items()}

    def _guard(self) -> bool:
        if self._authorized():
            return True
        self._send(HTTPStatus.UNAUTHORIZED, "Login required",
                   "text/plain", {"WWW-Authenticate": 'Basic realm="plex-filer"'})
        return False

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path, q = self._query()
        app = self.app
        try:
            if path == "/":
                return self._send(200, app.overview(q))
            if path == "/review":
                return self._send(200, app.review_page(q))
            if path == "/runs":
                return self._send(200, app.runs_page(q))
            if path.startswith("/runs/") and path[6:].isdigit():
                out = app.run_page(int(path[6:]))
                return self._send(200, out) if out else self._send(404, page("Not found", "<h1>No such run</h1>"))
            if path == "/pending":
                return self._send(200, app.pending_page())
            if path == "/search":
                return self._send(200, app.search_page(q))
            if path == "/api/preview":
                return self._send(200, json.dumps(app.preview(q)), "application/json")
            if path == "/favicon.ico":
                return self._send(204, "")
            self._send(404, page("Not found", "<h1>Not found</h1>"))
        except Exception:
            log.exception("error serving %s", self.path)
            self._send(500, page("Error", "<h1>Something went wrong</h1><p>See the service log.</p>"))

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            return self._send(413, "Too large", "text/plain")
        # Read the body before any refusal: closing with it unread resets the connection.
        raw = self.rfile.read(length).decode("utf-8", "replace")
        if not self._guard():
            return
        if not self._same_origin():
            return self._send(403, "Cross-site request refused", "text/plain")
        form = {k: v[-1] for k, v in parse_qs(raw).items()}
        path, _ = self._query()
        try:
            if path == "/review":
                msg, err = self.app.review_action(form)
                back = "/review"
            elif path == "/run-now":
                msg, err = self.app.run_now()
                ref = urlsplit(self.headers.get("Referer", "")).path
                back = ref if ref.startswith("/") and not ref.startswith("//") else "/"
            else:
                return self._send(404, "Not found", "text/plain")
        except Exception as ex:
            log.exception("error handling %s", self.path)
            msg, err, back = "", f"Unexpected error: {ex}", "/review" if path == "/review" else "/"
        params = {k: v for k, v in (("msg", msg), ("err", err)) if v}
        self._redirect(back + ("?" + urlencode(params, quote_via=quote) if params else ""))


def serve(cfg: Config, bind: str, port: int, password: str | None) -> ThreadingHTTPServer:
    handler = type("AppHandler", (Handler,), {"app": App(cfg, password)})
    return ThreadingHTTPServer((bind, port), handler)


def main() -> int:
    ap = argparse.ArgumentParser(prog="plex-filer-web", description="plex-filer web dashboard")
    ap.add_argument("-c", "--config", type=Path, default=Path("/etc/plex-filer/config.toml"))
    ap.add_argument("--bind", help="address to listen on (default: web_bind from the config)")
    ap.add_argument("--port", type=int, help="port (default: web_port from the config)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)

    cfg = load_config(args.config if args.config.exists() else None)
    password = os.environ.get("WEB_PASSWORD") or None
    bind, port = args.bind or cfg.web_bind, args.port or cfg.web_port
    server = serve(cfg, bind, port, password)
    if not password:
        log.warning("WEB_PASSWORD is not set: anyone who can reach port %d can file and delete "
                    "review items", port)
    log.info("Dashboard listening on http://%s:%d/", bind, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
