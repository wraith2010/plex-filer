"""Dashboard pages for shows, the show feed, backfill, fixes and people (followers).

Kept apart from web.py, which serves them: the handler there calls these with its App.
These forms post normally and redirect back with a message (no in-place updates).
"""
from __future__ import annotations

import hmac
import os
import time
from email.utils import formatdate
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

from .feed import Feed, last_run
from .fix import Fixer
from .followers import send_test
from .history import History
from .ledger import Ledger
from .naming import LibraryIndex, episode_tag
from .review import ActionError
from .shows import Show, ShowStore, StoreError
from .tvmaze import TVmazeError
from .web import badge, e, empty, flash, fpath, head, icon, size, when

STATE_CLASS = {"have": "ok", "grabbed": "info", "wanted": "muted", "not_found": "warn", "stalled": "warn",
               "missing": "muted"}
STATE_LABEL = {"not_found": "not found", "grabbed": "downloading"}


def _int(v, lo: int = 0, hi: int = 9999) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


def _post(action: str, path: str, hidden: dict, label: str, cls: str = "", ic: str = "", confirm: str = "") -> str:
    fields = "".join(f'<input type=hidden name="{e(k)}" value="{e(v)}">' for k, v in hidden.items())
    # A confirm needs the page script (click twice); the result then reloads the page like a plain post.
    conf = f' data-async data-reload data-confirm="{e(confirm)}"' if confirm else ""
    return (f'<form method=post action="{path}" class=inline{conf}><input type=hidden name=action value="{action}">'
            f'{fields}<button class="{cls}">{icon(ic) if ic else ""}{label}</button></form>')


def _ep(s: int, ep: int) -> str:
    return episode_tag(s, ep, None)


class ShowPages:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg

    def store(self) -> ShowStore:
        return ShowStore(self.cfg.db_path)

    def feed(self, store: ShowStore) -> Feed:
        return Feed(self.cfg, store)

    # ================================================================= pages
    def shows_page(self, q: dict) -> str:
        store = self.store()
        try:
            shows = store.shows()
            counts = store.follower_counts()
            progress = {s.id: self._progress(store, s) for s in shows}
            latest = {}
            for g in store.grabs(limit=300):
                latest.setdefault(g.show_id, g)
            run = last_run(store)
            week = store.grabs_since(time.time() - 7 * 86400)
        finally:
            store.close()
        known = {s.name for s in shows}
        folders = [n for n in LibraryIndex.from_dir(self.cfg.tv_library).names if n not in known]

        body = [flash(q), head("Shows", "Your own show feed for qBittorrent, backfill, and who follows what.",
                               '<form method=post action="/shows" class=row><input type=hidden name=action value=add>'
                               '<input name=name placeholder="Show (Year)" required>'
                               f'<button class=primary>{icon("check")}Add show</button></form>')]
        body.append(self._feed_info(q, run, week))
        if shows:
            rows = []
            for s in shows:
                feed = badge("on", "ok") if s.feed_enabled else badge("off", "muted")
                if s.feed_enabled and not s.start:
                    feed = badge("no start episode", "warn")
                bf = "–"
                if s.backfill:
                    have, aired = progress[s.id]
                    bf = (self._bar(have, aired) if aired else
                          badge("confirm TVmaze match", "warn") if not s.tvmaze_confirmed else badge("no episodes", "muted"))
                g = latest.get(s.id)
                pick = (f'{fpath(g.title)}<div class=note>{when(g.found)} · {e(g.kind)}</div>' if g else '<span class=dim>–</span>')
                rows.append(f'<tr><td><a href="/shows/{s.id}"><b>{e(s.name)}</b></a></td><td>{feed}</td><td>{bf}</td>'
                            f'<td class=num>{counts.get(s.id, 0) or "<span class=zero>–</span>"}</td><td>{pick}</td></tr>')
            body.append('<div class=panel><table><thead><tr><th>Show</th><th>Feed</th><th>Backfill</th>'
                        '<th class=num>Followers</th><th>Latest pick</th></tr></thead><tbody>'
                        + "".join(rows) + "</tbody></table></div>")
        else:
            body.append(empty("No shows set up yet. Add one above, or set up a show already in your library below.",
                              False))
        if folders:
            body.append(f"<h2>In the library, not set up · {len(folders)}</h2><div class='panel pad'><div class=checks>"
                        + "".join(_post("add", "/shows", {"name": n}, e(n), "ghost small") for n in folders)
                        + "</div></div>")
        return self.app.page("Shows", "".join(body), "/shows")

    def _feed_info(self, q: dict, run: dict | None, week: int) -> str:
        key = os.environ.get("FEED_KEY")
        host = q.get("_host") or "this-dashboard"
        if key:
            url = f"http://{host}/feed.xml?key={key}"
            feed = (f'<div class=k>qBittorrent RSS URL</div><pre class=copy>{e(url)}</pre>')
        else:
            feed = ('<div class=k>qBittorrent RSS URL</div><div class=note>Set <code>FEED_KEY</code> in the env file '
                    'and restart the dashboard to turn on <code>/feed.xml</code>.</div>')
        if not self.cfg.torznab_urls:
            src = '<div class=note>No indexer configured: set <code>torznab_urls</code> in the [feed] section.</div>'
        elif run:
            errs = run.get("errors") or []
            src = (f'<div class=note>Last search {when(run.get("ts"))}: {run.get("picked", 0)} new, '
                   f'{run.get("backfill", 0)} backfill, {run.get("not_found", 0)} not found'
                   + (f' · <span class=bad-text>{len(errs)} error(s): {e(errs[0])}</span>' if errs else "")
                   + f' · {week} picked this week</div>')
        else:
            src = '<div class=note>The feed has not searched yet (plex-filer-feed.timer).</div>'
        return f'<div class="panel pad feedinfo">{feed}{src}</div>'

    def _progress(self, store: ShowStore, show: Show) -> tuple[int, int]:
        day = time.strftime("%Y-%m-%d")
        aired = [x for x in store.episodes(show.id) if x.airdate and x.airdate <= day]
        return sum(1 for x in aired if x.state == "have"), len(aired)

    @staticmethod
    def _bar(have: int, total: int) -> str:
        pct = round(100 * have / total) if total else 0
        return (f'<div class=prog title="{have} of {total} aired episodes in the library"><span style="width:{pct}%">'
                f'</span></div><div class=note>have {have} / {total} aired</div>')

    def show_page(self, show_id: int, q: dict) -> str | None:
        store = self.store()
        try:
            show = store.show(show_id)
            if show is None:
                return None
            feed = self.feed(store)
            have = feed.have(show)
            eps = {(x.season, x.episode): x for x in store.episodes(show.id)}
            grabs = store.grabs(show.id, status=None, limit=2000)
            followers = store.followers(show.id, active_only=False)
            have_n, aired_n = self._progress(store, show)
        finally:
            store.close()
        active = {(g.season, g.episode): g for g in grabs if g.status == "active"}
        stall = time.time() - self.cfg.backfill_stall_hours * 3600

        sub = (f'{len(have)} episode(s) in the library · {len(followers)} follower(s)'
               + (f' · {e(", ".join(p.name for p in followers))}' if followers else ""))
        body = [flash(q), head(e(show.name), sub, '<a href="/shows">← All shows</a>')]

        # ---- settings
        start_s = "" if show.from_season is None else show.from_season
        start_e = "" if show.from_episode is None else show.from_episode
        chk = lambda b: " checked" if b else ""  # noqa: E731
        body.append(
            f'<form method=post action="/shows" class="panel pad settings"><input type=hidden name=action value=save>'
            f'<input type=hidden name=id value={show.id}>'
            f'<label class=cb><input type=checkbox name=feed_enabled value=1{chk(show.feed_enabled)}> '
            f'<b>Feed</b>: pick new episodes for qBittorrent</label>'
            f'<label class=cb><input type=checkbox name=backfill value=1{chk(show.backfill)}> '
            f'<b>Backfill</b>: fill in older episodes, {self.cfg.backfill_in_flight} at a time</label>'
            f'<div class=grid>'
            f'<label>Search for</label><input name=query value="{e(show.query)}" placeholder="{e(show.search_query)}">'
            f'<label>Quality</label><input name=quality value="{e(show.quality)}" '
            f'placeholder="{e(self.cfg.feed_quality or "any")} (default)">'
            f'<label>Skip releases with</label><input name=exclude value="{e(show.exclude)}" '
            f'placeholder="comma separated, e.g. x265, hdr">'
            f'<label>Start at</label><span class=row><span class=lbl>S</span><input class=n name=from_season '
            f'inputmode=numeric value="{e(start_s)}"><span class=lbl>E</span><input class=n name=from_episode '
            f'inputmode=numeric value="{e(start_e)}"><span class=note>The feed picks this episode and later ones; '
            f'backfill does the ones before. Blank = after the newest one in the library.</span></span>'
            f'</div><div class=row><button class=primary>{icon("check")}Save</button></div></form>')
        body.append('<div class=row style="margin-top:12px">'
                    + _post("search", "/shows", {"id": show.id}, "Search now", ic="search")
                    + '<span class=spacer></span>'
                    + _post("delete", "/shows", {"id": show.id}, "Remove show", "danger ghost", "trash",
                            "Click again to remove (the library is not touched)")
                    + "</div>")

        # ---- TVmaze match (backfill needs it)
        if show.backfill or show.tvmaze_id:
            if show.tvmaze_id:
                what = (f'<a href="https://www.tvmaze.com/shows/{show.tvmaze_id}" target=_blank rel=noopener>'
                        f'{e(show.tvmaze_name)}</a> <span class=dim>premiered {e(show.tvmaze_premiered or "?")} · '
                        f'TVmaze #{show.tvmaze_id}</span>')
                state = badge("confirmed", "ok") if show.tvmaze_confirmed else badge("not confirmed", "warn")
            else:
                what, state = '<span class=muted>no match found</span>', badge("missing", "warn")
            acts = ""
            if show.tvmaze_id and not show.tvmaze_confirmed:
                acts += _post("tvmaze_confirm", "/shows", {"id": show.id}, "That's the right show", "primary", "check")
            acts += (f'<form method=post action="/shows" class="inline row"><input type=hidden name=action '
                     f'value=tvmaze_set><input type=hidden name=id value={show.id}>'
                     f'<input class=n name=tvmaze_id placeholder="TVmaze #" inputmode=numeric>'
                     f'<button>Use this TVmaze show</button></form>')
            body.append(f'<h2>Episode list (TVmaze)</h2><div class="panel pad"><div class=row>{what} {state}</div>'
                        + ('<p class=note>Backfill starts once you confirm this is the right show. If it is wrong, '
                           'find the show on tvmaze.com and enter the number from its address.</p>'
                           if not show.tvmaze_confirmed else
                           f'<div style="margin-top:8px">{self._bar(have_n, aired_n)}</div>')
                        + f'<div class=row style="margin-top:10px">{acts}</div></div>')

        # ---- episodes
        keys = set(eps) | set(have) | set(active)
        rows = []
        day = time.strftime("%Y-%m-%d")
        for k in sorted(keys, reverse=True):
            s, n = k
            ep, g = eps.get(k), active.get(k)
            if k in have:
                state = "have"
            elif g and g.filed_ts is None and g.found < stall:
                state = "stalled"
            elif g:
                state = "grabbed"
            elif ep:
                state = ep.state if ep.airdate and ep.airdate <= day else "missing"
            else:
                state = "wanted"
            label = "not aired" if state == "missing" else STATE_LABEL.get(state, state)
            files = "".join(f'<div>{fpath(p.name)}</div>' for p in have.get(k, []))
            pick = (f'<div class=note>{icon("arrow")} {e(g.title)} · {e(g.kind)} · {when(g.found)}</div>' if g else "")
            retry = (f'<div class=note>next try {when(ep.next_try)}</div>'
                     if ep and state == "not_found" and ep.next_try else "")
            title = f'<div class=note>{e(ep.title)}</div>' if ep and ep.title else ""
            fix = (f'<a class=btn href="/shows/{show.id}/fix?{urlencode({"s": s, "e": n})}">{icon("retry")}Fix</a>'
                   if state != "missing" else "")
            rows.append(f'<tr><td><b>{_ep(s, n)}</b>{title}</td><td class=when>{e(ep.airdate) if ep and ep.airdate else ""}</td>'
                        f'<td>{badge(label, STATE_CLASS.get(state, "muted"))}{retry}</td><td>{files}{pick}</td>'
                        f'<td class=num>{fix}</td></tr>')
        body.append(f"<h2>Episodes · {len(keys)}</h2>")
        body.append('<div class=panel><table><thead><tr><th>Episode</th><th>Aired</th><th>State</th><th>File / pick</th>'
                    '<th></th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>" if rows
                    else empty("No episodes in the library or the feed yet.", False, True))

        bad = [g for g in grabs if g.status == "bad"]
        if bad:
            body.append(f"<h2>Marked bad · {len(bad)}</h2><div class=panel><table><tbody>" + "".join(
                f'<tr><td><b>{_ep(g.season, g.episode)}</b></td><td>{fpath(g.title)}</td><td class=when>{when(g.found)}</td></tr>'
                for g in bad) + "</tbody></table></div>")
        return self.app.page(show.name, "".join(body), "/shows")

    def fix_page(self, show_id: int, q: dict) -> str | None:
        s, n = _int(q.get("s")), _int(q.get("e"))
        if s is None or n is None:
            return None
        store = self.store()
        ledger = Ledger(self.cfg.db_path)
        try:
            if store.show(show_id) is None:
                return None
            v = Fixer(self.cfg, store, ledger).view(show_id, s, n)
        finally:
            store.close()
            ledger.close()
        hid = {"id": show_id, "s": s, "e": n}
        back = f'<a href="/shows/{show_id}">← {e(v.show.name)}</a>'
        body = [flash(q), head(f"Fix {e(v.show.name)} {_ep(s, n)}",
                               "Get this episode again: the same torrent, or a different one.", back)]
        facts = ['<div class=fact><div class=k>In the library</div><div class=v>'
                 + ("".join(fpath(p.name) for p in v.files) or '<span class=muted>not in the library</span>')
                 + "</div></div>",
                 '<div class=fact><div class=k>Current pick</div><div class=v>'
                 + (f'{fpath(v.grab.title)}' if v.grab else '<span class=muted>none: this episode didn\'t come '
                    'from the feed (or its pick was marked bad)</span>') + "</div></div>"]
        body.append(f'<div class=facts>{"".join(facts)}</div>')
        body.append('<p class=note>Each fix deletes the library copy of this episode, so the new download gets filed, '
                    + ('and removes the old torrent and its files from qBittorrent.' if self.cfg.qbit_url else
                       "but can't reach qBittorrent (qbit_url isn't set): remove the old torrent and its files there "
                       "yourself.") + "</p>")
        acts = []
        if v.history:
            acts.append(_post("redownload", "/fix", hid, "Redownload the same torrent", "", "retry",
                              "Click again: deletes the library copy"))
        acts.append(_post("next", "/fix", hid, "Pick the next best for me", "primary", "check",
                          "Click again: marks the current pick bad"))
        body.append(f'<div class=row>{"".join(acts)}</div>')

        body.append(f"<h2>Torrents for {_ep(s, n)} · {len(v.candidates)}</h2>")
        if v.search_error:
            body.append(f'<div class=alert>{icon("alert")}<div>Search failed: {e(v.search_error)}</div></div>')
        elif v.candidates:
            rows = []
            for c in v.candidates:
                r = c.release
                fields = {**hid, "title": r.title, "link": r.link, "guid": r.guid, "infohash": r.infohash or "",
                          "size": r.size or "", "seeders": r.seeders if r.seeders is not None else "",
                          "indexer": r.indexer or "", "episode_end": r.episode_end or ""}
                state = (badge("current", "info") if c.current else
                         badge(c.why_not, "bad" if c.why_not == "marked bad" else "muted") if c.why_not else
                         badge("acceptable", "ok"))
                use = "" if c.current else _post("use", "/fix", fields, "Use this", "small", "",
                                                 "Click again to switch")
                rows.append(f'<tr class="{"dimrow" if c.why_not else ""}"><td>{fpath(r.title)}'
                            f'<div class=note>{e(r.indexer or "")}</div></td><td>{state}</td>'
                            f'<td class=num>{r.seeders if r.seeders is not None else "?"}</td>'
                            f'<td class="num muted">{size(r.size) if r.size else ""}</td><td class=num>{use}</td></tr>')
            body.append('<div class=panel><table><thead><tr><th>Release</th><th></th><th class=num>Seeders</th>'
                        '<th class=num>Size</th><th></th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>")
        else:
            body.append(empty("The indexers have no torrent for this episode right now.", False, True))
        if v.history:
            body.append(f"<h2>Earlier picks · {len(v.history)}</h2><div class=panel><table><tbody>" + "".join(
                f'<tr><td>{fpath(g.title)}</td><td>{badge(g.status, {"active": "ok", "bad": "bad"}.get(g.status, "muted"))}</td>'
                f'<td class=when>{when(g.found)}</td></tr>' for g in v.history) + "</tbody></table></div>")
        return self.app.page(f"Fix {_ep(s, n)}", "".join(body), "/shows")

    def people_page(self, q: dict) -> str:
        store = self.store()
        try:
            people = store.people()
            shows = store.shows()
            follows = {p.id: store.follows_of(p.id) for p in people}
        finally:
            store.close()
        known = {s.name for s in shows}
        folders = [n for n in LibraryIndex.from_dir(self.cfg.tv_library).names if n not in known]
        body = [flash(q), head("People", "Who gets an email when new episodes of the shows they follow land in Plex.")]
        body.append('<form method=post action="/people" class="panel pad row"><input type=hidden name=action value=add>'
                    '<input name=name placeholder=Name required><input name=email type=email placeholder=Email required '
                    f'style="width:260px"><button class=primary>{icon("check")}Add person</button></form>')
        if not people:
            body.append(empty("Nobody yet. Add someone above, then tick the shows they follow.", False))
        for p in people:
            mine = follows[p.id]
            boxes = "".join(
                f'<label class=cb><input type=checkbox name=follow value="id:{s.id}"{" checked" if s.id in mine else ""}>'
                f' {e(s.name)}</label>' for s in shows) + "".join(
                f'<label class="cb dim"><input type=checkbox name=follow value="name:{e(n)}"> {e(n)}</label>'
                for n in folders)
            body.append(
                f'<div class="panel pad person"><form method=post action="/people" id=person-{p.id}>'
                f'<input type=hidden name=action value=save><input type=hidden name=id value={p.id}>'
                f'<div class=row><input name=name value="{e(p.name)}" required>'
                f'<input name=email type=email value="{e(p.email)}" required style="width:260px">'
                f'<label class=cb><input type=checkbox name=active value=1{" checked" if p.active else ""}> gets emails</label>'
                f'{"" if p.active else badge("paused", "muted")}</div>'
                f'<div class=k style="margin-top:12px">Follows ({len(mine)})</div>'
                f'<div class=checks>{boxes or "<span class=muted>No TV shows in the library yet.</span>"}</div></form>'
                f'<div class=row style="margin-top:12px">'
                f'<button class=primary form=person-{p.id}>{icon("check")}Save</button>'
                + _post("test", "/people", {"id": p.id}, "Send test email", "", "")
                + '<span class=spacer></span>'
                + _post("delete", "/people", {"id": p.id}, "Remove", "danger ghost", "trash", "Click again to remove")
                + "</div></div>")
        return self.app.page("People", "".join(body), "/people")

    # ================================================================ feed.xml
    def feed_xml(self, key: str) -> tuple[int, str]:
        want = os.environ.get("FEED_KEY")
        if not want:
            return 404, "Not found"
        if not hmac.compare_digest(key.encode(), want.encode()):
            return 403, "Forbidden"
        store = self.store()
        try:
            grabs = store.feed_grabs(self.cfg.feed_days)
            names = {s.id: s.name for s in store.shows()}
        finally:
            store.close()
        items = []
        for g in grabs:
            enc_type = "application/x-bittorrent"
            items.append(
                "<item>"
                f"<title>{xml_escape(g.title)}</title>"
                f"<link>{xml_escape(g.link)}</link>"
                f'<guid isPermaLink="false">{xml_escape(g.guid)}</guid>'
                f"<pubDate>{formatdate(g.found, usegmt=True)}</pubDate>"
                f"<category>{xml_escape(names.get(g.show_id, ''))}</category>"
                f"<description>{xml_escape(names.get(g.show_id, ''))} {_ep(g.season, g.episode)} ({g.kind})</description>"
                f'<enclosure url="{xml_escape(g.link, {chr(34): "&quot;"})}" length="{g.size or 0}" type="{enc_type}"/>'
                "</item>")
        return 200, ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
                     "<title>plex-filer show feed</title><link>/</link>"
                     "<description>Episodes picked by plex-filer for qBittorrent</description>"
                     f"<ttl>15</ttl>{''.join(items)}</channel></rss>")

    # ================================================================ actions
    def shows_action(self, form: dict, multi: dict) -> tuple[str, str, str]:
        """Returns (msg, err, back)."""
        action = form.get("action", "")
        show_id = _int(form.get("id"), 1, 10**9)
        store = self.store()
        back = f"/shows/{show_id}" if show_id else "/shows"
        try:
            if action == "add":
                show = store.add_show(form.get("name", ""))
                return f"Added {show.name}. Turn on its feed or backfill below.", "", f"/shows/{show.id}"
            show = store.show(show_id) if show_id else None
            if show is None:
                return "", "No such show", "/shows"
            feed = self.feed(store)
            if action == "save":
                return self._save(store, feed, show, form) + (back,)
            if action == "search":
                res = feed.run_show(show)
                err = "; ".join(res.errors)
                return (f"Search done for {show.name}: {res.summary()}", err, back)
            if action == "delete":
                store.delete_show(show.id)
                return f"Removed {show.name} (its library folder is untouched)", "", "/shows"
            if action == "tvmaze_confirm":
                store.update_show(show.id, tvmaze_confirmed=1)
                show = store.show(show.id)
                feed.refresh_episodes(show, force=True)
                feed.sync(show)
                return "TVmaze match confirmed; backfill starts on the next feed search.", "", back
            if action == "tvmaze_set":
                tid = _int(form.get("tvmaze_id"), 1, 10**8)
                if tid is None:
                    return "", "Enter the number from the show's tvmaze.com address", back
                t = feed.tvmaze.show(tid)
                if t is None:
                    return "", f"TVmaze has no show #{tid}", back
                store.clear_episodes(show.id)
                store.update_show(show.id, tvmaze_id=t.id, tvmaze_name=t.name, tvmaze_premiered=t.premiered,
                                  tvmaze_confirmed=1, episodes_refreshed=None)
                show = store.show(show.id)
                feed.refresh_episodes(show, force=True)
                feed.sync(show)
                return f"Using TVmaze's {t.name} ({t.premiered or '?'}).", "", back
            return "", f"Unknown action {action!r}", back
        except (StoreError, TVmazeError, ActionError) as ex:
            return "", str(ex), back
        finally:
            store.close()

    def _save(self, store: ShowStore, feed: Feed, show: Show, form: dict) -> tuple[str, str]:
        fs, fe = form.get("from_season", "").strip(), form.get("from_episode", "").strip()
        values = {
            "feed_enabled": int(form.get("feed_enabled") == "1"),
            "backfill": int(form.get("backfill") == "1"),
            "query": form.get("query", "").strip(),
            "quality": form.get("quality", "").strip(),
            "exclude": form.get("exclude", "").strip(),
            "from_season": _int(fs, 0, 999) if fs else None,
            "from_episode": _int(fe, 0, 9999) if fe else None,
        }
        if (fs and values["from_season"] is None) or (fe and values["from_episode"] is None):
            return "", "The start episode must be numbers"
        if (values["from_season"] is None) != (values["from_episode"] is None):
            return "", "Give both a season and an episode to start at, or neither"
        notes = []
        show = store.update_show(show.id, **values)
        if show.backfill and not show.tvmaze_id:
            t = feed.tvmaze.find(show.search_query)
            if t:
                store.update_show(show.id, tvmaze_id=t.id, tvmaze_name=t.name, tvmaze_premiered=t.premiered,
                                  tvmaze_confirmed=0)
                notes.append(f"TVmaze thinks this is {t.name} ({t.premiered or '?'}): confirm it below to start backfill.")
            else:
                notes.append("TVmaze didn't find this show: enter its TVmaze number below to start backfill.")
            show = store.show(show.id)
        if show.feed_enabled and show.start is None:
            start = feed.default_start(show)
            if start is None:
                store.update_show(show.id, feed_enabled=0)
                return "", ("Saved, but the feed stays off: there's nothing in the library to start after. "
                            "Set the episode to start at.")
            store.update_show(show.id, from_season=start[0], from_episode=start[1])
            notes.append(f"The feed starts at {_ep(*start)}.")
        return " ".join(["Saved.", *notes]), ""

    def people_action(self, form: dict, multi: dict) -> tuple[str, str, str]:
        action = form.get("action", "")
        pid = _int(form.get("id"), 1, 10**9)
        store = self.store()
        try:
            if action == "add":
                p = store.add_person(form.get("name", ""), form.get("email", ""))
                return f"Added {p.name}. Tick the shows they follow.", "", "/people"
            p = store.person(pid) if pid else None
            if p is None:
                return "", "No such person", "/people"
            if action == "save":
                store.update_person(p.id, form.get("name", ""), form.get("email", ""), form.get("active") == "1")
                ids = []
                for v in multi.get("follow", []):
                    kind, _, val = v.partition(":")
                    if kind == "id" and _int(val, 1, 10**9):
                        ids.append(int(val))
                    elif kind == "name" and val:
                        ids.append(store.add_show(val).id)
                store.set_follows(p.id, ids)
                return f"Saved {form.get('name', p.name).strip()}: follows {len(ids)} show(s)", "", "/people"
            if action == "test":
                ok = send_test(self.cfg, p)
                return (f"Test email sent to {p.email}", "", "/people") if ok else (
                    "", "Could not send the test email: see the dashboard's log (SMTP settings?)", "/people")
            if action == "delete":
                store.delete_person(p.id)
                return f"Removed {p.name}", "", "/people"
            return "", f"Unknown action {action!r}", "/people"
        except StoreError as ex:
            return "", str(ex), "/people"
        finally:
            store.close()

    def fix_action(self, form: dict) -> tuple[str, str, str]:
        action = form.get("action", "")
        show_id, s, n = _int(form.get("id"), 1, 10**9), _int(form.get("s")), _int(form.get("e"))
        if show_id is None or s is None or n is None:
            return "", "Bad request", "/shows"
        back = f"/shows/{show_id}/fix?{urlencode({'s': s, 'e': n})}"
        store, ledger, history = self.store(), Ledger(self.cfg.db_path), History(self.cfg.db_path)
        try:
            fx = Fixer(self.cfg, store, ledger, history)
            if action == "redownload":
                return fx.redownload(show_id, s, n), "", back
            if action == "next":
                return fx.next_best(show_id, s, n), "", back
            if action == "use":
                return fx.use(show_id, s, n, form), "", back
            return "", f"Unknown action {action!r}", back
        except ActionError as ex:
            return "", str(ex), back
        finally:
            store.close()
            ledger.close()
            history.close()
