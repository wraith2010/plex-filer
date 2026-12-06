"""Web dashboard: run history, per-file outcomes and logs, and the review queue with fixes.

    python -m plex_filer.web -c /etc/plex-filer/config.toml

Standard library only. Set WEB_PASSWORD (env file) to require a login: any user
name, that password. POSTs must come from the dashboard's own pages.

Buttons work in place: the page's script POSTs with Accept: application/json and
gets {"msg": ..., "err": ...} back; without the script, forms fall back to a
redirect with the message in the query string.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import html
import json
import logging
import os
import posixpath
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
from .feed import last_run
from .history import History
from .ledger import Ledger
from .naming import parse_episode_tag
from .review import ActionError, Held, ReviewQueue
from .shows import ShowStore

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
        return '<span class=dim>–</span>'
    return (f'<time data-ts="{ts:.0f}">'
            f'{time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))}</time>')


def duration(a: float | None, b: float | None) -> str:
    if not (a and b):
        return "–"
    s = int(b - a)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def size(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.0f} MB"
    return f"{n / 1024:.0f} KB"


def fpath(p: str | Path | None) -> str:
    """A path with its folder dimmed and its file name bright."""
    if not p:
        return ""
    s = Path(p).as_posix() if isinstance(p, Path) else str(p).replace("\\", "/")
    d, name = posixpath.split(s)
    return f'<span class=path><span class=dim>{e(d + "/" if d else "")}</span>{e(name)}</span>'


OUTCOME_CLASS = {
    "filed": "ok", "web:filed": "ok", "duplicate": "muted", "junk": "muted",
    "source_deleted": "muted", "review": "warn", "retry_later": "warn",
    "error": "bad", "web:retry": "info", "web:deleted": "muted", "web:refetch": "info",
}
OUTCOME_LABEL = {
    "web:filed": "filed by you", "web:retry": "retried by you", "web:deleted": "deleted by you",
    "web:refetch": "re-fetched by you",
    "source_deleted": "source deleted", "retry_later": "retry later",
}


def badge(text: str, cls: str | None = None, label: str | None = None) -> str:
    return (f'<span class="badge {cls or OUTCOME_CLASS.get(text, "muted")}">'
            f'{e(label or OUTCOME_LABEL.get(text, text))}</span>')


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


def meter(conf: float, need: float) -> str:
    cls = "ok" if conf >= need else "warn" if conf >= need * 0.6 else "bad"
    pct = max(0, min(100, round(conf * 100)))
    return (f'<span class="meter {cls}" title="confidence {conf:.2f} (needs {need:.2f})">'
            f'<span style="width:{pct}%"></span><i style="left:{round(need * 100)}%"></i></span>'
            f'<span class="conf {cls}">{conf:.2f}</span>')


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


def review_count(cfg: Config) -> int:
    root = cfg.review_dir
    if not root.is_dir():
        return 0
    return sum(1 for p in root.rglob("*")
               if p.is_file() and p.suffix != ".json" and not p.name.startswith("."))


def _iso_ts(parts: list[str]) -> float | None:
    if not parts:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(parts[0]).timestamp()
    except ValueError:
        return None


# -------------------------------------------------------------------- icons
def icon(name: str, cls: str = "ic") -> str:
    paths = {
        "overview": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/>'
                    '<rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
        "review": '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6'
                  'l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/>',
        "runs": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
        "pending": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
        "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
        "play": '<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>',
        "check": '<path d="M20 6 9 17l-5-5"/>',
        "alert": '<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
        "film": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M7 3v18M17 3v18M3 7.5h4M17 7.5h4M3 12h18M3 16.5h4M17 16.5h4"/>',
        "tv": '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="m17 2-5 5-5-5"/>',
        "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
        "retry": '<path d="M3 12a9 9 0 0 1 15.5-6.2L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15.5 6.2L3 16"/><path d="M3 21v-5h5"/>',
        "trash": '<path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/>',
        "edit": '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
        "terminal": '<path d="m4 17 6-6-6-6M12 19h8"/>',
        "people": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/>'
                  '<path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.3a6.5 6.5 0 0 1 3.5 5.7"/>',
        "rss": '<path d="M4 11a9 9 0 0 1 9 9M4 4a16 16 0 0 1 16 16"/><circle cx="5" cy="19" r="1.2" fill="currentColor"/>',
    }
    return (f'<svg class="{cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths[name]}</svg>')


# ------------------------------------------------------------------- layout
# The sidebar logo as the tab icon: rounded square, violet-to-pink, white play triangle.
FAVICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#7b6cff"/><stop offset="1" stop-color="#c56bff"/></linearGradient></defs>'
    '<rect width="32" height="32" rx="8" fill="url(#g)"/>'
    '<path d="M12.5 9.5v13l10.5-6.5z" fill="#fff" stroke="#fff" stroke-width="1.5" stroke-linejoin="round"/>'
    '</svg>')

CSS = """
:root{color-scheme:light dark;
--bg:#f4f5f9;--surface:#fff;--surface2:#f0f2f7;--line:#e2e5ee;--line2:#d5d9e4;--text:#151821;--muted:#677089;--dim:#9aa1b4;
--accent:#6a5cff;--accent2:#8a7dff;--accent-ink:#fff;--ok:#119a62;--warn:#c27a06;--bad:#df3f3a;--info:#2f78e6;
--shadow:0 1px 2px rgba(16,24,40,.05),0 4px 16px rgba(16,24,40,.05);--radius:14px}
@media (prefers-color-scheme:dark){:root{
--bg:#0c0e13;--surface:#14171f;--surface2:#1a1e28;--line:#232836;--line2:#2e3445;--text:#e8eaf0;--muted:#8d95aa;--dim:#5d6579;
--accent:#8b7cff;--accent2:#a99dff;--accent-ink:#fff;--ok:#3ecf8e;--warn:#f3b04a;--bad:#ff6b6b;--info:#62a6ff;
--shadow:0 1px 2px rgba(0,0,0,.3),0 8px 24px rgba(0,0,0,.25)}}
*{box-sizing:border-box}
html,body{margin:0}
body{font:14px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);
-webkit-font-smoothing:antialiased;font-feature-settings:"tnum" 1,"cv11" 1}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.ic{width:18px;height:18px;flex:none}

/* shell */
.app{display:grid;grid-template-columns:236px 1fr;min-height:100vh}
.side{position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:6px;padding:18px 14px;
background:var(--surface);border-right:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px;padding:4px 8px 16px;color:var(--text);font-weight:650;font-size:15px;letter-spacing:-.01em}
.brand:hover{text-decoration:none}
.logo{width:30px;height:30px;border-radius:9px;display:grid;place-items:center;color:#fff;
background:linear-gradient(135deg,var(--accent),#c56bff);box-shadow:0 4px 14px color-mix(in srgb,var(--accent) 40%,transparent)}
.logo .ic{width:14px;height:14px;margin-left:2px}
.nav{display:flex;flex-direction:column;gap:2px}
.nav a{display:flex;align-items:center;gap:11px;padding:8px 10px;border-radius:9px;color:var(--muted);font-weight:500}
.nav a:hover{background:var(--surface2);color:var(--text);text-decoration:none}
.nav a.on{background:color-mix(in srgb,var(--accent) 13%,transparent);color:var(--text)}
.nav a.on .ic{color:var(--accent)}
.nav .count{margin-left:auto;min-width:22px;padding:0 7px;border-radius:20px;font-size:12px;font-weight:600;text-align:center;
background:color-mix(in srgb,var(--warn) 18%,transparent);color:var(--warn)}
.nav .count:empty,.nav .count[data-n="0"]{display:none}
.side-foot{margin-top:auto;display:flex;flex-direction:column;gap:10px}
.status{display:flex;gap:11px;align-items:flex-start;padding:12px;border-radius:12px;background:var(--surface2);border:1px solid var(--line)}
.status .dot{width:9px;height:9px;border-radius:50%;margin-top:6px;background:var(--dim);flex:none;position:relative}
.status[data-state=idle] .dot{background:var(--ok)}
.status[data-state=off] .dot{background:var(--warn)}
.status[data-state=running] .dot,.status[data-state=starting] .dot{background:var(--info)}
.status[data-state=running] .dot::after,.status[data-state=starting] .dot::after{content:"";position:absolute;inset:-4px;border-radius:50%;
border:2px solid var(--info);animation:ping 1.4s cubic-bezier(0,0,.2,1) infinite}
@keyframes ping{75%,100%{transform:scale(1.9);opacity:0}}
.status .t{font-weight:600}.status .s{color:var(--muted);font-size:12.5px}
.build{color:var(--dim);font-size:12px;padding:0 4px}
.main{min-width:0}
main{padding:30px 36px 60px;max-width:1240px}

/* progress bar */
.progress{position:fixed;top:0;left:0;right:0;height:2px;z-index:50;overflow:hidden;opacity:0;transition:opacity .2s}
.progress.on{opacity:1}
.progress::before{content:"";position:absolute;inset:0;width:40%;background:linear-gradient(90deg,transparent,var(--accent),transparent);
animation:slide 1.1s ease-in-out infinite}
@keyframes slide{from{transform:translateX(-100%)}to{transform:translateX(260%)}}

/* page head */
.head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:22px;flex-wrap:wrap}
h1{font-size:24px;line-height:1.2;letter-spacing:-.02em;margin:0;font-weight:680}
.sub{color:var(--muted);margin:4px 0 0}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:600;margin:34px 0 12px}

/* stat cards */
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px}
.stat{position:relative;display:block;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);
padding:16px 18px;box-shadow:var(--shadow);color:var(--text);transition:border-color .15s,transform .15s}
a.stat:hover{text-decoration:none;border-color:var(--line2);transform:translateY(-1px)}
.stat .k{color:var(--muted);font-size:12.5px;font-weight:500}
.stat .v{font-size:28px;font-weight:680;letter-spacing:-.02em;margin-top:6px;line-height:1.15}
.stat .s{color:var(--muted);font-size:12.5px;margin-top:4px}
.stat .ic{position:absolute;right:16px;top:16px;color:var(--dim)}
.stat.warn{border-color:color-mix(in srgb,var(--warn) 45%,var(--line))}.stat.warn .v,.stat.warn .ic{color:var(--warn)}
.stat.bad .v,.stat.bad .ic{color:var(--bad)}
.stat.ok .ic{color:var(--ok)}

/* panels & tables */
.panel{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);overflow:hidden}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:11px 16px;vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:500;border-bottom:1px solid var(--line);background:var(--surface)}
td{border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:0}
tbody tr{transition:background .12s}tbody tr:hover{background:var(--surface2)}
td.num,th.num{text-align:right}
td.when{white-space:nowrap;color:var(--muted)}
td.when a{color:inherit}
.zero{color:var(--dim)}
.path{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;word-break:break-all}
.dim{color:var(--dim)}.muted{color:var(--muted)}
.dest{display:flex;gap:6px;align-items:flex-start;margin-top:3px;color:var(--muted)}
.dest .ic{width:14px;height:14px;margin-top:2px;color:var(--dim)}
.note{color:var(--muted);font-size:13px;margin-top:2px}

/* badges */
.badge{display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:20px;font-size:12px;font-weight:550;white-space:nowrap;
color:var(--muted);background:color-mix(in srgb,currentColor 13%,transparent)}
.badge::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.badge.ok{color:var(--ok)}.badge.warn{color:var(--warn)}.badge.bad{color:var(--bad)}.badge.info{color:var(--info)}
.badge.plain::before{display:none}
.chip{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--muted);padding:2px 8px;border-radius:7px;background:var(--surface2);border:1px solid var(--line)}
.chip .ic{width:13px;height:13px}

/* buttons & inputs */
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;font:inherit;font-weight:550;font-size:13.5px;
height:34px;padding:0 14px;border-radius:9px;border:1px solid var(--line2);background:var(--surface);color:var(--text);cursor:pointer;
transition:background .15s,border-color .15s,box-shadow .15s,transform .05s,opacity .15s;white-space:nowrap}
button:hover{background:var(--surface2)}
button:active{transform:translateY(1px)}
button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:none;box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}
button .ic{width:15px;height:15px}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);
box-shadow:0 2px 10px color-mix(in srgb,var(--accent) 35%,transparent)}
button.primary:hover{background:var(--accent2);border-color:var(--accent2)}
button.ghost{border-color:transparent;background:transparent;color:var(--muted)}
button.ghost:hover{background:var(--surface2);color:var(--text)}
button.danger{color:var(--bad)}
button.danger:hover{background:color-mix(in srgb,var(--bad) 10%,transparent);border-color:color-mix(in srgb,var(--bad) 40%,var(--line2))}
button.danger.armed{background:var(--bad);border-color:var(--bad);color:#fff}
button.block{width:100%}
button:disabled{opacity:.55;cursor:default;transform:none}
.spin{width:14px;height:14px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;animation:rot .7s linear infinite;flex:none}
@keyframes rot{to{transform:rotate(360deg)}}
input,select{font:inherit;font-size:13.5px;height:34px;padding:0 11px;border-radius:9px;border:1px solid var(--line2);background:var(--surface);color:var(--text);
transition:border-color .15s,box-shadow .15s}
input::placeholder{color:var(--dim)}
input:focus,select:focus{border-color:var(--accent)}
.group{display:inline-flex}
.group input{border-top-right-radius:0;border-bottom-right-radius:0;border-right:0;width:230px}
.group button{border-top-left-radius:0;border-bottom-left-radius:0}

/* review cards */
.rv{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);margin-bottom:16px;
overflow:hidden;transition:opacity .3s,transform .3s,max-height .35s ease,margin .35s ease,border-color .2s}
.rv.busy{border-color:color-mix(in srgb,var(--accent) 50%,var(--line))}
.rv.gone{opacity:0;transform:translateX(24px) scale(.98);max-height:0!important;margin-bottom:0;border-width:0}
.rv-head{padding:16px 20px 0;display:flex;gap:14px;align-items:flex-start}
.rv-ic{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;background:var(--surface2);color:var(--muted);flex:none}
.rv-title{min-width:0;flex:1}
.fname{font-weight:620;font-size:15px;word-break:break-all;letter-spacing:-.005em}
.meta{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:6px;color:var(--muted);font-size:12.5px}
.rv-body{padding:14px 20px 4px 72px}
.problem{color:var(--text);margin:0 0 12px}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.fact{background:var(--surface2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;min-width:0}
.fact .k{font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600;margin-bottom:4px}
.fact .v{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.quote{color:var(--muted);font-size:13px;margin-top:5px;font-style:italic}
.meter{position:relative;width:70px;height:6px;border-radius:6px;background:var(--line2);overflow:visible}
.meter span{position:absolute;inset:0 auto 0 0;border-radius:6px;background:currentColor}
.meter i{position:absolute;top:-3px;bottom:-3px;width:2px;background:var(--text);opacity:.45;border-radius:2px}
.meter.ok,.conf.ok{color:var(--ok)}.meter.warn,.conf.warn{color:var(--warn)}.meter.bad,.conf.bad{color:var(--bad)}
.conf{font-weight:600;font-size:12.5px}
.rv-actions{display:flex;flex-wrap:wrap;gap:8px;padding:14px 20px 16px 72px;align-items:center}
.rv-actions form{margin:0}
.rv-actions .spacer{flex:1}
.rv-more{border-top:1px solid var(--line)}
.rv-more summary{list-style:none;cursor:pointer;padding:11px 20px 11px 72px;color:var(--muted);font-size:13px;font-weight:500;
display:flex;align-items:center;gap:8px;user-select:none}
.rv-more summary::-webkit-details-marker{display:none}
.rv-more summary:hover{color:var(--text);background:var(--surface2)}
.rv-more summary::after{content:"";margin-left:auto;width:7px;height:7px;border-right:2px solid currentColor;border-bottom:2px solid currentColor;
transform:rotate(45deg);transition:transform .2s;opacity:.6}
.rv-more[open] summary::after{transform:rotate(-135deg)}
.rv-more .inner{padding:4px 20px 18px 72px}
.fileas{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.fileas input.t{width:260px}.fileas input.n{width:76px}
.fileas .lbl{color:var(--muted);font-size:12.5px}
.preview{display:flex;gap:6px;align-items:center;margin-top:10px;min-height:20px;font-size:13px}
.preview.err{color:var(--bad)}
pre{background:var(--surface2);border:1px solid var(--line);border-radius:9px;padding:9px 12px;overflow-x:auto;font-size:12.5px;margin:4px 0 12px;
font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace}
.cmd-label{color:var(--muted);font-size:12.5px}

/* misc */
.toolbar{display:flex;gap:10px;align-items:center}
.seg{display:inline-flex;background:var(--surface2);border:1px solid var(--line);border-radius:10px;padding:3px}
.seg a{padding:5px 12px;border-radius:7px;color:var(--muted);font-weight:500;font-size:13px}
.seg a.on{background:var(--surface);color:var(--text);box-shadow:var(--shadow)}
.seg a:hover{text-decoration:none;color:var(--text)}
.empty{display:flex;flex-direction:column;align-items:center;gap:8px;color:var(--muted);padding:44px 20px;text-align:center;
background:var(--surface);border:1px dashed var(--line2);border-radius:var(--radius)}
.empty .ic{width:28px;height:28px;color:var(--ok)}
.empty.small{padding:22px}
.alert{display:flex;gap:10px;align-items:flex-start;padding:12px 14px;border-radius:11px;margin-bottom:18px;
background:color-mix(in srgb,var(--bad) 10%,transparent);border:1px solid color-mix(in srgb,var(--bad) 35%,transparent);color:var(--text)}
.alert .ic{color:var(--bad);margin-top:1px}
.errors li{margin:4px 0}
.log{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;line-height:1.65;
background:#0b0d12;color:#cfd5e2;border-radius:var(--radius);padding:14px 0;overflow-x:auto;border:1px solid var(--line)}
.log div{padding:0 16px;white-space:pre-wrap;word-break:break-all}
.log div:hover{background:rgba(255,255,255,.04)}
.log .t{color:#5d6579}.log .lv{display:inline-block;width:68px;color:#7f8aa3}
.log .WARNING .lv,.log .WARNING{color:#f3b04a}.log .ERROR .lv,.log .ERROR,.log .CRITICAL{color:#ff7b7b}
.search{position:relative;max-width:620px}
.search .ic{position:absolute;left:13px;top:12px;color:var(--dim)}
.search input{width:100%;height:44px;padding-left:40px;font-size:15px;border-radius:12px;box-shadow:var(--shadow)}
.pager{margin-top:14px}

/* shows, people, fixes */
.pad{padding:16px 20px}
.panel.pad + .panel.pad,.panel.pad + .panel,.panel + .panel.pad{margin-top:14px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.row .spacer{flex:1}
form.inline{display:inline-flex;margin:0}
.cb{display:inline-flex;gap:7px;align-items:center;cursor:pointer}
input[type=checkbox]{height:auto;width:16px;height:16px;padding:0;accent-color:var(--accent)}
.checks{display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:6px}
.settings{display:flex;flex-direction:column;gap:12px}
.settings .grid{display:grid;grid-template-columns:150px minmax(0,1fr);gap:10px 14px;align-items:center;max-width:820px}
.settings .grid label{color:var(--muted);font-size:13px}
.settings input:not([type]),.settings input[name]{max-width:420px}
input.n{width:76px}
.lbl{color:var(--muted);font-size:12.5px}
.prog{width:160px;height:7px;border-radius:7px;background:var(--line2);overflow:hidden}
.prog span{display:block;height:100%;background:var(--ok);border-radius:7px}
.feedinfo .k,.person .k{font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600}
.feedinfo{margin-bottom:18px}
.bad-text{color:var(--bad)}
button.small{height:28px;padding:0 10px;font-size:12.5px}
a.btn{color:var(--text);height:30px;font-size:13px}
a.btn:hover{text-decoration:none;background:var(--surface2)}
a.btn .ic{width:14px;height:14px}
tr.dimrow td{opacity:.6}
.note .ic{width:13px;height:13px;vertical-align:-2px}
code{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}

/* toasts */
#toasts{position:fixed;right:20px;bottom:20px;display:flex;flex-direction:column;gap:10px;z-index:60;width:min(400px,calc(100vw - 40px))}
.toast{display:flex;gap:11px;align-items:flex-start;padding:12px 14px;border-radius:12px;background:var(--surface);color:var(--text);
border:1px solid var(--line2);box-shadow:0 10px 30px rgba(0,0,0,.18);animation:tin .25s ease-out;transition:opacity .25s,transform .25s}
.toast.out{opacity:0;transform:translateY(8px)}
@keyframes tin{from{opacity:0;transform:translateY(10px)}}
.toast .ic{margin-top:1px}
.toast.ok .ic{color:var(--ok)}.toast.bad .ic{color:var(--bad)}.toast.info .ic{color:var(--info)}
.toast .body{flex:1;min-width:0;word-break:break-word}
.toast .acts{display:flex;gap:12px;margin-top:6px;font-weight:550}
.toast .x{background:none;border:0;height:auto;padding:0 2px;color:var(--dim);font-size:18px;line-height:1}
.toast .x:hover{color:var(--text);background:none}

@media (max-width:860px){
.app{grid-template-columns:1fr}
.side{position:sticky;height:auto;flex-direction:row;align-items:center;flex-wrap:wrap;padding:10px 14px;z-index:20;border-right:0;border-bottom:1px solid var(--line)}
.brand{padding:0 6px 0 0}.brand span:last-child{display:none}
.nav{flex-direction:row;overflow-x:auto}.nav a{padding:6px 9px}.nav a span.l{display:none}
.side-foot{margin:0 0 0 auto;flex-direction:row;align-items:center}
.status{padding:6px 10px}.status .s,.build{display:none}
main{padding:22px 16px 50px}
.rv-body,.rv-actions,.rv-more summary,.rv-more .inner{padding-left:20px}
.rv-ic{display:none}
}
"""

JS = r"""
const $=(s,r=document)=>r.querySelector(s),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const IC={ok:'<path d="M20 6 9 17l-5-5"/>',bad:'<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
 info:'<circle cx="12" cy="12" r="9"/><path d="M12 8h.01M11 12h1v4h1"/>'};
const svg=p=>`<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${p}</svg>`;
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function rel(ts){const d=Date.now()/1000-ts,a=Math.abs(d);
 if(a<45)return d<0?'in a moment':'just now';
 const s=a<3600?Math.round(a/60)+' min':a<86400?Math.round(a/3600)+' h':Math.round(a/86400)+' d';
 return d<0?'in '+s:s+' ago';}
function stamps(){for(const t of $$('time[data-ts]')){const ts=+t.dataset.ts,d=new Date(ts*1000);
 t.title=d.toLocaleString();t.textContent=Math.abs(Date.now()/1000-ts)<172800?rel(ts):d.toLocaleString([],{dateStyle:'medium',timeStyle:'short'});}}
stamps();setInterval(stamps,30000);

function toast(kind,text,acts=[],ms){const el=document.createElement('div');el.className='toast '+kind;
 el.innerHTML=svg(IC[kind]||IC.info)+`<div class="body"><div>${esc(text)}</div>${acts.length?'<div class="acts"></div>':''}</div><button class="x" aria-label="Dismiss">×</button>`;
 for(const a of acts){const l=document.createElement('a');l.textContent=a.label;l.href=a.href||'#';
  if(a.fn)l.onclick=ev=>{ev.preventDefault();a.fn();};$('.acts',el).append(l);}
 const close=()=>{el.classList.add('out');setTimeout(()=>el.remove(),260);};
 $('.x',el).onclick=close;$('#toasts').append(el);
 if(ms!==0)setTimeout(close,ms||(kind==='bad'?12000:6000));return el;}
for(const f of $$('[data-flash]')){toast(f.dataset.flash,f.textContent);f.remove();}
if(location.search.match(/[?&](msg|err)=/)){const u=new URL(location);u.searchParams.delete('msg');u.searchParams.delete('err');history.replaceState(null,'',u);}

let busy=0;function progress(on){busy+=on?1:-1;$('#progress').classList.toggle('on',busy>0);}

function setCount(n){for(const c of $$('[data-review-count]')){c.textContent=n;c.dataset.n=n;}}

// --- buttons that work in place
document.addEventListener('submit',async ev=>{
 const f=ev.target;if(!f.matches('form[data-async]'))return;
 ev.preventDefault();
 const btn=ev.submitter||$('button',f);
 if(f.dataset.confirm&&!btn.classList.contains('armed')){
  btn.classList.add('armed');btn.dataset.label=btn.innerHTML;btn.innerHTML=esc(f.dataset.confirm);
  clearTimeout(btn._t);btn._t=setTimeout(()=>{btn.classList.remove('armed');btn.innerHTML=btn.dataset.label;},4000);return;}
 clearTimeout(btn._t);
 const scope=f.closest('[data-item]')||f;
 const btns=$$('button',scope);btns.forEach(b=>b.disabled=true);scope.classList.add('busy');
 const label=btn.dataset.label||btn.innerHTML;btn.innerHTML=`<span class="spin"></span>${esc(f.dataset.busy||'Working…')}`;
 progress(true);
 if(f.dataset.kind==='run'){runBase=state.last?state.last.id:0;setStatus({...state,starting:true});}
 let r;
 // getAttribute: these forms have a field named "action", which shadows form.action
 try{const res=await fetch(f.getAttribute('action'),{method:'POST',body:new URLSearchParams(new FormData(f)),headers:{'Accept':'application/json'}});
  r=(res.headers.get('Content-Type')||'').includes('json')?await res.json()
   :{err:res.status===401?'Your login expired: reload the page.':`The dashboard answered ${res.status}: ${(await res.text()).slice(0,200)}`};}
 catch(e){r={err:'Could not reach the dashboard: '+e.message};}
 progress(false);
 btn.classList.remove('armed');
 if(r.err){toast('bad',r.err);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);scope.classList.remove('busy');
  if(f.dataset.kind==='run'){runBase=null;setStatus({...state,starting:false});}return;}
 if(f.dataset.reload!==undefined){const to=r.back||location.pathname+location.search;
  location.href=to+(to.includes('?')?'&':'?')+'msg='+encodeURIComponent(r.msg);return;}
 if(scope.matches('[data-item]')){toast('ok',r.msg);removeItem(scope);}
 else if(f.dataset.kind==='run'){toast('info',r.msg);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);scope.classList.remove('busy');
  fast=40;clearTimeout(timer);timer=setTimeout(poll,1500);}
 else{toast('ok',r.msg);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);}
});

function removeItem(el){el.style.maxHeight=el.scrollHeight+'px';requestAnimationFrame(()=>{el.classList.add('gone');});
 setTimeout(()=>{el.remove();const left=$$('[data-item]').length;setCount(left);
  const h=$('#review-n');if(h)h.textContent=left;
  if(!left&&$('#queue'))$('#queue').innerHTML='<div class="empty">'+svg(IC.ok)+'<div><b>All clear.</b> Nothing waiting for review.</div></div>';},380);}

// --- live preview for "file under another name"
for(const f of $$('form.fileas')){const out=$('.preview',f.parentNode),kind=$('select[name=kind]',f);
 const sync=()=>{for(const el of $$('.ep',f))el.style.display=kind.value==='episode'?'':'none';};
 let t;const go=()=>{sync();clearTimeout(t);t=setTimeout(async()=>{
  const q=new URLSearchParams(new FormData(f));q.delete('action');
  try{const r=await (await fetch('/api/preview?'+q)).json();
   out.classList.toggle('err',!r.dest);
   out.innerHTML=r.dest?svg('<path d="M5 12h14M13 6l6 6-6 6"/>')+`<span class="path">${esc(r.dest)}</span>`:esc(r.error||'');}catch(e){}},220);};
 f.addEventListener('input',go);go();}

// --- live filer status
let state=JSON.parse($('#status-data').textContent),timer,fast=0,runBase=null;
function setStatus(s){state=s;const el=$('#status');let st,t,sub;
 if(s.running){st='running';t='Filing now';sub=s.started?'started '+rel(s.started):'in progress';}
 else if(s.starting){st='starting';t='Starting…';sub='waiting for the run to begin';}
 else if(s.timer&&s.timer!=='active'){st='off';t='Timer off';sub='runs only when started by hand';}
 else{st='idle';t='Idle';sub=s.next?'next run '+rel(s.next):(s.systemd?'no run scheduled':'timer status unavailable');}
 el.dataset.state=st;$('.t',el).textContent=t;$('.s',el).textContent=sub;setCount(s.review);}
async function poll(){let n;try{n=await (await fetch('/api/status',{headers:{'Accept':'application/json'}})).json();}catch(e){}
 if(n){
  if(!state.running&&n.running&&!state.starting)toast('info','A filing run has started.');
  // finished: we saw it running, or Run now was clicked and a newer run is done (even a 2-second one)
  if(n.last&&n.last.finished&&!n.running&&(state.running||(runBase!==null&&n.last.id>runBase))){
   const st=n.last.stats||{},parts=[];
   if(st.filed)parts.push(st.filed+' filed');if(st.review)parts.push(st.review+' for review');
   if(st.duplicate)parts.push(st.duplicate+' duplicate');if(n.last.errors)parts.push(n.last.errors+' error'+(n.last.errors>1?'s':''));
   toast(n.last.errors?'bad':'ok','Run finished: '+(parts.join(' · ')||'nothing new'),
    [{label:'View run',href:'/runs/'+n.last.id},{label:'Reload page',fn:()=>location.reload()}],0);
   runBase=null;fast=0;}
  let starting=runBase!==null&&!n.running;
  if(starting&&fast<=1){toast('bad','The run did not start. Check journalctl -u plex-filer.');runBase=null;starting=false;}
  setStatus({...n,starting});}
 fast=Math.max(0,fast-1);
 timer=setTimeout(poll,(state.running||state.starting||fast)?2500:20000);}
setStatus(state);timer=setTimeout(poll,20000);
"""


def flash(q: dict[str, str]) -> str:
    out = ""
    if q.get("msg"):
        out += f'<div hidden data-flash=ok>{e(q["msg"])}</div>'
    if q.get("err"):
        out += f'<div hidden data-flash=bad>{e(q["err"])}</div>'
    return out


def empty(text: str, ok: bool = True, small: bool = False) -> str:
    ic = icon("check") if ok else ""
    return f'<div class="empty{" small" if small else ""}">{ic}<div>{text}</div></div>'


def head(title: str, sub: str = "", right: str = "") -> str:
    return (f'<div class=head><div><h1>{title}</h1>{f"<p class=sub>{sub}</p>" if sub else ""}</div>'
            f'<div class=toolbar>{right}</div></div>')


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
    def status(self, units: dict | None = None) -> dict:
        """What the sidebar shows; also served as /api/status for the page to poll."""
        units = systemd_state() if units is None else units
        svc, tmr = units.get(SERVICE, {}), units.get(TIMER, {})
        with self.stores() as (_, history):
            last = history.last_run()
        if units:
            running = svc.get("ActiveState") in ("activating", "active")
        else:  # no systemd (development): an unfinished, recent run counts as running
            running = bool(last and not last["finished"] and time.time() - last["started"] < 6 * 3600)
        return {
            "running": running,
            "started": last["started"] if running and last and not last["finished"] else None,
            "next": unix_ts(tmr.get("NextElapseUSecRealtime")),
            "timer": tmr.get("ActiveState"),
            "systemd": bool(units),
            "review": review_count(self.cfg),
            "last": None if not last else {
                "id": last["id"], "started": last["started"], "finished": last["finished"],
                "stats": last["stats"], "errors": len(last["errors"])},
        }

    def page(self, title: str, body: str, active: str = "", status: dict | None = None) -> str:
        status = status or self.status()
        tabs = [("/", "Overview", "overview"), ("/review", "Review", "review"), ("/runs", "Runs", "runs"),
                ("/pending", "Pending", "pending"), ("/shows", "Shows", "tv"), ("/people", "People", "people"),
                ("/search", "Search", "search")]
        nav = "".join(
            f'<a href="{h}" class="{"on" if h == active else ""}">{icon(i)}<span class=l>{t}</span>'
            + (f'<span class=count data-review-count data-n="{status["review"]}">{status["review"]}</span>'
               if i == "review" else "") + "</a>" for h, t, i in tabs)
        deployed = DEPLOYED_FILE.read_text().split() if DEPLOYED_FILE.is_file() else []
        build = (f'<div class=build>build {e(deployed[0][:7])} · {when(_iso_ts(deployed[1:]))}</div>'
                 if deployed else "")
        data = json.dumps(status).replace("</", "<\\/")
        return (
            "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            '<link rel=icon type="image/svg+xml" href="/favicon.svg">'
            f"<title>{e(title)} · plex-filer</title><style>{CSS}</style></head><body>"
            "<div class=progress id=progress></div><div class=app>"
            f'<aside class=side><a class=brand href="/"><span class=logo>{icon("play")}</span>'
            f"<span>plex-filer</span></a><nav class=nav>{nav}</nav>"
            "<div class=side-foot>"
            '<div class=status id=status data-state=idle><span class=dot></span>'
            "<div><div class=t>Idle</div><div class=s></div></div></div>"
            '<form method=post action="/run-now" data-async data-kind=run data-busy="Starting…">'
            f'<button class="primary block" title="Start a filing run now">{icon("play")}Run now</button></form>'
            f"{build}</div></aside>"
            f"<div class=main><main>{body}</main></div></div>"
            "<div id=toasts></div>"
            f"<script type=application/json id=status-data>{data}</script>"
            f"<script>{JS}</script></body></html>")

    # ---------------------------------------------------------------- pages
    def overview(self, q: dict) -> str:
        units = systemd_state()
        status = self.status(units)
        with self.stores() as (_, history):
            last = history.last_run()
            active = history.runs(limit=1)
            errors = history.recent_errors(days=7)
            week = history.totals(days=7)
            recent = [ev for ev in history.recent_events(limit=40) if ev["outcome"] != "source_deleted"][:25]

        def stat(k, v, s="", href=None, ic="", cls=""):
            tag, attr = ("a", f' href="{href}"') if href else ("div", "")
            return (f'<{tag} class="stat {cls}"{attr}>{icon(ic) if ic else ""}<div class=k>{k}</div>'
                    f'<div class=v>{v}</div><div class=s>{s}</div></{tag}>')

        n_review = status["review"]
        cards = [stat("Needs review", f'<span id=review-n>{n_review}</span>',
                      "files waiting for you" if n_review else "all clear", "/review", "review",
                      "warn" if n_review else "ok")]
        if last:
            st = last["stats"]
            res = ("still running, or it died" if not last["finished"] else
                   f'{st.get("filed", 0)} filed · {st.get("review", 0)} review · {len(last["errors"])} errors')
            cards.append(stat("Last run", when(last["started"]), e(res), f'/runs/{last["id"]}', "runs",
                              "bad" if last["errors"] else ""))
        else:
            cards.append(stat("Last run", "never", "no runs recorded yet", ic="runs"))
        cards.append(stat("Filed this week", week.get("filed", 0),
                          f'{week.get("review", 0)} review · {week.get("duplicate", 0)} duplicate · '
                          f'{week["runs"]} runs', "/runs", "check"))
        store = ShowStore(self.cfg.db_path)
        try:
            feed_on = any(s.feed_enabled or s.backfill for s in store.shows())
            picks, searched = store.grabs_since(time.time() - 7 * 86400), last_run(store)
        finally:
            store.close()
        if feed_on:
            bad = bool(searched and searched.get("errors"))
            cards.append(stat("Show feed", picks, "picked this week · last search "
                              + (when(searched["ts"]) if searched else "never")
                              + (" · errors" if bad else ""), "/shows", "rss", "bad" if bad else ""))
        if active and last and active[0]["id"] != last["id"]:
            a = active[0]
            cards.append(stat("Last run with activity", when(a["started"]),
                              f'{a["stats"].get("filed", 0)} filed · {a["stats"].get("review", 0)} review',
                              f'/runs/{a["id"]}', "pending"))

        body = [flash(q), head("Overview", "What the filer has been doing."),
                '<div class=stats>', *cards, "</div>"]
        body.append("<h2>Errors · last 7 days</h2>")
        if errors:
            body.append('<div class=panel><table><thead><tr><th>When</th><th>Error</th></tr></thead><tbody>' + "".join(
                f'<tr><td class=when><a href="/runs/{x["run_id"]}">{when(x["ts"])}</a></td><td>{e(x["msg"])}</td></tr>'
                for x in errors[:30]) + "</tbody></table></div>")
        else:
            body.append(empty("No errors this week.", small=True))
        body.append("<h2>Recent activity</h2>")
        body.append(self.events_table(recent, show_run=True) if recent else empty("Nothing filed yet.", False))
        return self.page("Overview", "".join(body), "/", status)

    def _fix_link(self, ev: dict, shows: dict[str, int]) -> str:
        """A Fix link for an episode filed into the TV library of a show that is set up."""
        dest = ev.get("dest")
        if ev["outcome"] not in ("filed", "web:filed", "duplicate") or not dest:
            return ""
        try:
            rel = Path(dest).relative_to(self.cfg.tv_library)
        except ValueError:
            return ""
        tag = parse_episode_tag(rel.name)
        show_id = shows.get(rel.parts[0]) if len(rel.parts) >= 2 else None
        if not (tag and show_id):
            return ""
        q = urlencode({"s": tag[0], "e": tag[1]})
        return f'<div><a class=btn href="/shows/{show_id}/fix?{q}">{icon("retry")}Fix</a></div>'

    def events_table(self, events: list[dict], show_run: bool = False) -> str:
        rows = []
        store = ShowStore(self.cfg.db_path)
        try:
            shows = {s.name: s.id for s in store.shows()}
        finally:
            store.close()
        for ev in events:
            run = ""
            if show_run:
                run = (f'<div><a href="/runs/{ev["run_id"]}">run {ev["run_id"]}</a></div>' if ev.get("run_id")
                       else '<div class=dim>dashboard</div>')
            dest = f'<div class=dest>{icon("arrow")}{fpath(ev["dest"])}</div>' if ev.get("dest") else ""
            claude = (f'<div class=note>Claude: {e(guess_text(ev["ident"]))}</div>'
                      if ev.get("ident") and ev["outcome"] != "source_deleted" else "")
            mode = f'<span class=chip>{icon("tv" if ev.get("mode") == "tv" else "film")}{e(ev.get("mode"))}</span>' \
                if ev.get("mode") else ""
            rows.append(
                f'<tr><td class=when>{when(ev["ts"])}{run}</td>'
                f'<td>{badge(ev["outcome"])}</td>'
                f'<td>{fpath(ev.get("source"))}{dest}</td>'
                f'<td>{e(ev.get("detail") or "")}{claude}</td><td>{mode}{self._fix_link(ev, shows)}</td></tr>')
        return ('<div class=panel><table><thead><tr><th>When</th><th>Outcome</th><th>File</th><th>Detail</th>'
                '<th></th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>")

    def runs_page(self, q: dict) -> str:
        quiet = q.get("quiet") == "1"
        before = int(q["before"]) if q.get("before", "").isdigit() else None
        with self.stores() as (_, history):
            runs = history.runs(limit=50, before=before, include_quiet=quiet)

        def n(v, cls=""):
            return f'<td class="num {cls}">{v}</td>' if v else '<td class="num zero">–</td>'
        rows = []
        for r in runs:
            st = r["stats"]
            status = (badge("unfinished", "warn") if not r["finished"] else
                      badge("errors", "bad") if r["errors"] else
                      badge("ok", "ok") if not r["quiet"] else badge("quiet", "muted"))
            rows.append(
                f'<tr><td class=when><a href="/runs/{r["id"]}">{when(r["started"])}</a></td><td>{status}</td>'
                f'<td class="num muted">{duration(r["started"], r["finished"])}</td>'
                + "".join(n(st.get(k, 0)) for k in ("filed", "review", "duplicate", "junk", "source_deleted"))
                + n(len(r["errors"])) + "</tr>")
        seg = (f'<div class=seg><a href="/runs" class="{"" if quiet else "on"}">With activity</a>'
               f'<a href="/runs?quiet=1" class="{"on" if quiet else ""}">All runs</a></div>')
        more = ""
        if len(runs) == 50:
            more = (f'<div class=pager><a href="/runs?{urlencode({"before": runs[-1]["id"], "quiet": int(quiet)})}">'
                    "Older runs →</a></div>")
        table = ('<div class=panel><table><thead><tr><th>Started</th><th>Result</th><th class=num>Took</th>'
                 '<th class=num>Filed</th><th class=num>Review</th><th class=num>Duplicate</th><th class=num>Junk</th>'
                 '<th class=num>Source deleted</th><th class=num>Errors</th></tr></thead><tbody>'
                 + "".join(rows) + "</tbody></table></div>") if rows else empty("No runs yet.", False)
        body = head("Runs", "Every filing run. Open one for its files and full log.", seg) + table + more
        return self.page("Runs", body, "/runs")

    def run_page(self, run_id: int) -> str | None:
        with self.stores() as (_, history):
            r = history.run(run_id)
            if r is None:
                return None
            events, logs = history.events(run_id), history.logs(run_id)
        st = r["stats"]
        summary = " · ".join(f"{v} {k.replace('_', ' ')}" for k, v in st.items() if v) or "nothing to do"
        body = [head(f"Run {r['id']}", f'{when(r["started"])} on {e(r["host"])} · took '
                                       f'{duration(r["started"], r["finished"])} · {e(summary)}',
                     '<a href="/runs">← All runs</a>')]
        if not r["finished"]:
            body.append(f'<div class=alert>{icon("alert")}<div>This run has not finished: it is still going, or it '
                        'was killed. Check <code>journalctl -u plex-filer</code>.</div></div>')
        if r["errors"]:
            body.append(f'<div class=alert>{icon("alert")}<div><b>{len(r["errors"])} error(s)</b><ul class=errors>'
                        + "".join(f"<li>{e(x)}</li>" for x in r["errors"]) + "</ul></div></div>")
        body.append(f"<h2>Files · {len(events)}</h2>")
        body.append(self.events_table(events) if events else empty("No files handled in this run.", False, True))
        body.append(f"<h2>Log · {len(logs)} lines</h2><div class=log>" + "".join(
            f'<div class="{e(x["level"])}"><span class=t>{time.strftime("%H:%M:%S", time.localtime(x["ts"]))}</span> '
            f'<span class=lv>{e(x["level"])}</span>{e(x["msg"])}</div>' for x in logs) + "</div>")
        return self.page(f"Run {run_id}", "".join(body), "/runs")

    def review_page(self, q: dict) -> str:
        with self.stores() as (ledger, _):
            items = ReviewQueue(self.cfg, ledger).items()
        body = [flash(q), head(f'Review queue <span class=dim>·</span> <span id=review-n>{len(items)}</span>',
                               "Files the filer wasn't sure about. Pick a fix for each.")]
        body.append('<div id=queue>')
        body.append("".join(self.review_item(h) for h in items) if items
                    else empty("<b>All clear.</b> Nothing waiting for review."))
        body.append("</div>")
        return self.page("Review", "".join(body), "/review")

    def review_item(self, h: Held) -> str:
        it, ident = h.item, h.item.ident
        hid = f'<input type=hidden name=id value="{e(h.id)}">'

        def button(action: str, label: str, busy: str, cls: str = "", extra: str = "", confirm: str = "",
                   ic: str = "") -> str:
            conf = f' data-confirm="{e(confirm)}"' if confirm else ""
            return (f'<form method=post action="/review" data-async data-busy="{e(busy)}"{conf}>{hid}'
                    f'<input type=hidden name=action value="{action}">{extra}'
                    f'<button class="{cls}">{icon(ic) if ic else ""}{label}</button></form>')

        actions = []
        if h.suggested:
            actions.append(button("file_suggested", "File as suggested", "Filing…", "primary", ic="check"))
        if it.mode == "tv":
            actions.append(button("retry", "Retry", "Re-queuing…", ic="retry"))
            if ident and ident.kind == "movie":
                actions.append(button("retry_movie", "Send to movie filer", "Moving…", ic="film"))
        else:
            actions.append(
                f'<form method=post action="/review" data-async data-busy="Moving back…">{hid}'
                f'<input type=hidden name=action value="retry"><span class=group>'
                f'<input name=new_name placeholder="Rename first? Title (Year)" title="Optional: rename before retrying">'
                f'<button>{icon("retry")}Retry</button></span></form>')
        actions.append('<span class=spacer></span>')
        actions.append(button("delete", "Delete", "Deleting…", "danger ghost", confirm="Click again to delete",
                              ic="trash"))

        g = ident
        kind = "episode" if (g and g.kind == "episode") or (not g and it.mode == "tv") else "movie"

        def val(v):
            return "" if v is None else e(v)
        fileas = (
            f'<details class=rv-more><summary>{icon("edit")}File under another name</summary><div class=inner>'
            f'<form method=post action="/review" class=fileas data-async data-busy="Filing…">{hid}'
            f'<input type=hidden name=action value="file_as">'
            f'<select name=kind><option value=movie {"selected" if kind == "movie" else ""}>Movie</option>'
            f'<option value=episode {"selected" if kind == "episode" else ""}>Episode</option></select>'
            f'<input class=t name=title placeholder=Title value="{val(g.title if g else None)}" required>'
            f'<input class=n name=year placeholder=Year inputmode=numeric value="{val(g.year if g else None)}">'
            f'<span class=ep><span class=lbl>S</span> <input class=n name=season inputmode=numeric '
            f'value="{val(g.season if g else None)}"></span>'
            f'<span class=ep><span class=lbl>E</span> <input class=n name=episode inputmode=numeric '
            f'value="{val(g.episode if g else None)}"></span>'
            f'<span class=ep><span class=lbl>to</span> <input class=n name=episode_end placeholder="opt." '
            f'inputmode=numeric value="{val(g.episode_end if g else None)}"></span>'
            f'<button class=primary>{icon("check")}File it</button></form>'
            f'<div class=preview></div></div></details>')

        shell = "".join(f"<div class=cmd-label>{e(label)}</div><pre>{e(cmd)}</pre>" for label, cmd in h.commands)
        mode_note = "" if h.mode_known else ' <span class=dim title="old item: guessed from Claude\'s answer">(guessed)</span>'
        guess = (f'<div class=v><span>{e(guess_text(ident.__dict__).rsplit(", ", 1)[0])}</span>'
                 f'{meter(ident.confidence, self.cfg.min_confidence)}</div>'
                 + (f'<div class=quote>“{e(ident.notes)}”</div>' if ident.notes else "")
                 ) if ident else '<div class="v muted">no answer</div>'
        sugg = (f'<div class=v>{fpath(h.suggested)}</div>' if h.suggested
                else '<div class="v muted">none: use “File under another name”</div>')
        return (
            f'<article class=rv data-item>'
            f'<div class=rv-head><div class=rv-ic>{icon("tv" if it.mode == "tv" else "film")}</div>'
            f'<div class=rv-title><div class=fname>{e(posixpath.basename(it.source))}</div>'
            f'<div class=meta>{badge(it.reason, "warn")}'
            f'<span class=chip>{e(it.mode)}{mode_note}</span>'
            + (f'<span class="dim path">{e(posixpath.dirname(it.source))}/</span>' if "/" in it.source else "")
            + f'<span>{size(h.size)}</span><span>held {when(h.mtime)}</span></div></div></div>'
            f'<div class=rv-body><p class=problem>{e(h.problem)}</p><div class=facts>'
            f'<div class=fact><div class=k>Claude’s guess</div>{guess}</div>'
            f'<div class=fact><div class=k>Would be filed as</div>{sugg}</div></div></div>'
            f'<div class=rv-actions>{"".join(actions)}</div>{fileas}'
            f'<details class=rv-more><summary>{icon("terminal")}Details &amp; shell commands</summary><div class=inner>'
            f'<div class=cmd-label>Held at</div><pre>{e(h.path.as_posix())}</pre>{shell}</div></details>'
            f'</article>')

    def pending_page(self) -> str:
        with self.stores() as (ledger, _):
            rows = pending(self.cfg, ledger)
        cls = {"downloading": "info", "queued": "ok", "junk": "muted", "stuck": "warn", "missing": "bad"}
        table = ('<div class=panel><table><thead><tr><th>State</th><th>File</th><th class=num>Size</th>'
                 '<th>Modified</th><th>Detail</th><th></th></tr></thead><tbody>' + "".join(
                     f'<tr><td>{badge(r["state"], cls.get(r["state"]))}</td>'
                     f'<td>{fpath(r["rel"])}</td><td class="num muted">{size(r["size"]) if r["size"] else ""}</td>'
                     f'<td class=when>{when(r["mtime"])}</td><td>{r["note"]}</td>'
                     f'<td><span class=chip>{icon("tv" if r["mode"] == "tv" else "film")}{e(r["mode"])}</span></td></tr>'
                     for r in rows) + "</tbody></table></div>"
                 ) if rows else empty("Every video in the source folders has been handled.")
        body = head("Pending", f"Videos in the source folders the filer hasn't dealt with yet, and why. "
                               f"Files must sit untouched for {self.cfg.age_minutes} min first.") + table
        return self.page("Pending", body, "/pending")

    def search_page(self, q: dict) -> str:
        text = q.get("q", "").strip()
        body = [head("Search", "Where did a file go? Searches the run history and the ledger."),
                f'<form class=search method=get action="/search">{icon("search")}'
                f'<input name=q value="{e(text)}" placeholder="Part of a file name…" autofocus></form>']
        if text:
            with self.stores() as (ledger, history):
                events = history.search_events(text)
                handled = ledger.search(text)
            body.append(f"<h2>History · {len(events)}</h2>")
            body.append(self.events_table(events, show_run=True) if events
                        else empty(f"No history mentions that (history goes back {self.cfg.history_days} days).",
                                   False, True))
            body.append(f"<h2>Ledger · {len(handled)}</h2>")
            if handled:
                body.append('<div class=panel><table><thead><tr><th>Handled</th><th>Status</th><th>Source file</th>'
                            '<th>Copy</th></tr></thead><tbody>' + "".join(
                                f'<tr><td class=when>{when(h["ts"])}</td><td>{badge(h["status"])}</td>'
                                f'<td>{fpath(h["rel"])}<div class=note>{e(h["mode"])} · {size(h["size"])}</div></td>'
                                f'<td>{fpath(h["dest"])}'
                                f'{"" if not h["dest"] or Path(h["dest"]).exists() else " " + badge("missing", "bad")}'
                                f'</td></tr>' for h in handled) + "</tbody></table></div>")
            else:
                body.append(empty("Not in the ledger: the filer has never handled it.", False, True))
        return self.page("Search", "".join(body), "/search")

    # -------------------------------------------------------------- actions
    def review_action(self, form: dict[str, str]) -> tuple[str, str]:
        """Returns (msg, err)."""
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
        return "Filing run requested. You'll get a note here when it finishes.", ""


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
                        note = (f"was {e(status)} to {fpath(dest)} but that copy is missing, "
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
        headers = headers or {}
        if "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "img-src 'self' data:; frame-ancestors 'none'; form-action 'self'")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj: dict, status: int = 200) -> None:
        self._send(status, json.dumps(obj), "application/json")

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

    def _wants_json(self) -> bool:
        return "application/json" in self.headers.get("Accept", "")

    def _guard(self) -> bool:
        if self._authorized():
            return True
        self._send(HTTPStatus.UNAUTHORIZED, "Login required",
                   "text/plain", {"WWW-Authenticate": 'Basic realm="plex-filer"'})
        return False

    def _not_found(self, what: str = "Not found") -> None:
        body = head(what, '<a href="/">← Back to the overview</a>')
        try:
            self._send(404, self.app.page(what, body))
        except Exception:
            self._send(404, what, "text/plain")

    def _shows(self):
        from .web_shows import ShowPages  # imports this module's helpers
        return ShowPages(self.app)

    def do_GET(self) -> None:  # noqa: N802
        path, q = self._query()
        if path == "/feed.xml":  # for qBittorrent: its own key instead of the login (see web_shows.feed_xml)
            try:
                status, body = self._shows().feed_xml(q.get("key", ""))
            except Exception:
                log.exception("error serving the feed")
                status, body = 500, "error"
            return self._send(status, body, "application/rss+xml; charset=utf-8" if status == 200 else "text/plain")
        if not self._guard():
            return
        app = self.app
        try:
            if path == "/shows":
                return self._send(200, self._shows().shows_page({**q, "_host": self.headers.get("Host", "")}))
            parts = path.strip("/").split("/")
            if parts[0] == "shows" and len(parts) in (2, 3) and parts[1].isdigit():
                pages = self._shows()
                out = (pages.show_page(int(parts[1]), q) if len(parts) == 2 else
                       pages.fix_page(int(parts[1]), q) if parts[2] == "fix" else None)
                return self._send(200, out) if out else self._not_found("No such show or episode")
            if path == "/people":
                return self._send(200, self._shows().people_page(q))
            if path == "/":
                return self._send(200, app.overview(q))
            if path == "/review":
                return self._send(200, app.review_page(q))
            if path == "/runs":
                return self._send(200, app.runs_page(q))
            if path.startswith("/runs/") and path[6:].isdigit():
                out = app.run_page(int(path[6:]))
                return self._send(200, out) if out else self._not_found("No such run")
            if path == "/pending":
                return self._send(200, app.pending_page())
            if path == "/search":
                return self._send(200, app.search_page(q))
            if path == "/api/preview":
                return self._json(app.preview(q))
            if path == "/api/status":
                return self._json(app.status())
            if path in ("/favicon.svg", "/favicon.ico"):  # .ico: tools that ask without reading the page
                return self._send(200, FAVICON, "image/svg+xml", {"Cache-Control": "max-age=86400"})
            self._not_found()
        except Exception:
            log.exception("error serving %s", self.path)
            self._send(500, "Something went wrong; see the service log (journalctl -u plex-filer-web).",
                       "text/plain")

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
        multi = parse_qs(raw)
        form = {k: v[-1] for k, v in multi.items()}
        path, _ = self._query()
        try:
            if path == "/shows":
                msg, err, back = self._shows().shows_action(form, multi)
            elif path == "/people":
                msg, err, back = self._shows().people_action(form, multi)
            elif path == "/fix":
                msg, err, back = self._shows().fix_action(form)
            elif path == "/review":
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
        if self._wants_json():
            return self._json({"ok": not err, "msg": msg, "err": err, "back": back})
        params = {k: v for k, v in (("msg", msg), ("err", err)) if v}
        sep = "&" if "?" in back else "?"
        self._redirect(back + (sep + urlencode(params, quote_via=quote) if params else ""))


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
