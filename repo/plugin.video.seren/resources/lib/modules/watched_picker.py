"""'Watched Seasons' and 'Watched Episodes': tick several seasons or episodes of one show and mark them watched at once (Trakt, MDBList,
Simkl and WeTrakr context menus). Seasons are only a way of ticking: exactly the listed episodes are sent, never a bare season.

The list holds the show's aired episodes that are not watched on the service whose menu it is. ONE request per service: to that service
first, then, when cross-sync is on, to the others (and to WeTrakr). Trakt adds a second play for an episode that is already watched, so
Trakt only ever gets episodes a live read shows as unwatched there, and a read that fails means nothing is sent. Simkl is asked about
the one show (one request) and lists only the episodes it numbers the same way as TMDb.
"""
import datetime

import xbmcgui

from resources.lib.modules.globals import g
from resources.lib.modules.unwatched_picker import tmdb_payload

STR_TITLE = 31851
STR_PICK = 31852
STR_ALL_WATCHED = 31853
STR_NOT_LISTED = 31855
STR_NONE_LISTABLE = 31856
STR_ALL_CHECKED = 31857
STR_SEASONS_TITLE, STR_PICK_SEASONS, STR_SEASON, STR_SPECIALS, STR_SEASON_PART, STR_SPECIALS_PART, STR_NO_SEASON = range(31914, 31921)

SERVICE_NAMES = {"trakt": "Trakt", "mdblist": "MDBList", "simkl": "Simkl", "wetrakr": "WeTrakr"}


def aired_episodes(tmdb_id):
    """[(season, episode, title)] of every episode with an air date up to today, or None when any season could not be read."""
    try:
        from resources.lib.indexers.tmdb import TMDBAPI

        api, today = TMDBAPI(), datetime.date.today().isoformat()

        def read(url):
            response = api.get(url)
            return response.json() if response is not None and response.status_code == 200 else None

        details = read(f"tv/{int(tmdb_id)}")
        if not details or not details.get("seasons"):
            return None
        found = []
        for number in sorted(int(s["season_number"]) for s in details["seasons"] if s.get("season_number") is not None):
            season = read(f"tv/{int(tmdb_id)}/season/{number}")
            if not season or season.get("episodes") is None:
                return None
            for item in season["episodes"]:
                aired = item.get("air_date")
                if aired and aired <= today and item.get("episode_number") is not None:
                    found.append((number, int(item["episode_number"]), item.get("name")))
        return found
    except Exception:
        g.log_stacktrace()
        return None


def trakt_show_id(tmdb_id):
    from resources.lib.modules import cross_sync

    return cross_sync._resolve_trakt_id({"mediatype": "season", "tmdb_show_id": tmdb_id})


def trakt_state(tmdb_id):
    """(listed, watched) sets of (season, episode) from one live read of Trakt's progress, or None when it cannot be told."""
    try:
        from resources.lib.indexers.trakt import TraktAPI

        trakt_id = trakt_show_id(tmdb_id)
        if not trakt_id:
            return None
        response = TraktAPI().get(f"shows/{trakt_id}/progress/watched", hidden="true", specials="true", count_specials="false")
        if response is None or response.status_code != 200:
            return None
        seasons = response.json().get("seasons")
        if not isinstance(seasons, list) or not seasons:
            return None
        listed, watched = set(), set()
        for season in seasons:
            for episode in season.get("episodes") or []:
                key = (int(season["number"]), int(episode["number"]))
                listed.add(key)
                if episode.get("completed"):
                    watched.add(key)
        return listed, watched
    except Exception:
        g.log_stacktrace()
        return None


def fresh_mdblist():
    """Bring MDBList's watched data up to date. One activity read; the watched list (100 a page, many requests for a long history) is
    pulled only when its stamp has moved, the same test sync_activities() makes. False when a read failed."""
    try:
        from resources.lib.database.mdblist_sync.activities import MDBListSyncDatabase
        from resources.lib.modules.global_lock import GlobalLock

        with GlobalLock("mdblist.sync"):
            db = MDBListSyncDatabase()
            db.refresh_activities()
            remote = db.mdblist_api.get_json("sync/last_activities")
            if not remote:
                return False
            stamps = (("watched_at", "watched_at"), ("episode_watched_at", "episode_watched_at"), ("journal_at", "watched_at"))
            if any(db.requires_update(remote.get(theirs) or db.base_date, db.activities[ours]) for theirs, ours in stamps):
                now = db._get_datetime_now()
                db._sync_watched()
                db._update_activity_record("watched_at", now)
                db._update_activity_record("episode_watched_at", now)
        return True
    except Exception:
        g.log_stacktrace()
        return False


def mdblist_unwatched(tmdb_id, episodes):
    from resources.lib.modules import unwatched_picker

    seen = {(s, e) for s, e, _ in unwatched_picker.mdblist_watched(int(tmdb_id))[1]}
    return [x for x in episodes if (x[0], x[1]) not in seen]


def simkl_state(tmdb_id):
    """(watched, listed) sets of (season, episode) from Simkl's answer about this show, one request; listed None = not in the library.
    None when anything cannot be told, so nothing is ever read as unwatched by mistake."""
    try:
        from resources.lib.indexers.simkl import SimklAPI

        response = SimklAPI().post("sync/watched", [{"tmdb": int(tmdb_id), "type": "tv"}], extended="episodes")
        if response is None or not response.ok:
            return None
        reply = response.json()
        if not isinstance(reply, list) or len(reply) != 1:
            return None
        entry = reply[0]
        result = entry.get("result")
        if result is False or result == "not_found":
            return set(), None
        if result is not True:
            return None
        watched, listed = set(), set()
        for season in entry.get("seasons") or []:
            for episode in season.get("episodes") or []:
                if not isinstance(episode.get("watched"), bool):
                    return None
                key = (int(season["number"]), int(episode["number"]))
                listed.add(key)
                if episode["watched"]:
                    watched.add(key)
        if not listed or (not watched and int(entry.get("episodes_watched") or 0) > 0):
            return None
        return watched, listed
    except Exception:
        g.log_stacktrace()
        return None


def simkl_same_seasons(tmdb_id, seasons):
    """{season: episode numbers that are the same episode on TMDb and Simkl}, every season in one check. {} when nothing can be said."""
    if not seasons:
        return {}
    try:
        from resources.lib.modules import cross_sync
        from resources.lib.modules.simkl_numbering import same_numbers

        lists = cross_sync._simkl_check()._numbering_lists(int(tmdb_id), seasons)
        return {} if lists is None else {s: same_numbers(*lists[s]) for s in seasons}
    except Exception:
        g.log_stacktrace()
        return {}


def _leave_out(left_out, aired, usable):
    """Collect in `left_out` (a list, or None = not wanted) the aired episodes that cannot be sent to the service."""
    if left_out is not None:
        kept = {(x[0], x[1]) for x in usable}
        left_out.extend(x for x in aired if (x[0], x[1]) not in kept)


def simkl_candidates(tmdb_id, aired, left_out=None):
    """(aired episodes Simkl shows as unwatched, how many could not be checked), or (None, 0)."""
    numbered = [x for x in aired if x[0] > 0]
    same = simkl_same_seasons(tmdb_id, sorted({x[0] for x in numbered}))
    agreed = [x for x in numbered if x[1] in same.get(x[0], ())]
    if not agreed:
        _leave_out(left_out, aired, [])
        return [], len(aired)
    state = simkl_state(tmdb_id)
    if state is None:
        return None, 0
    watched, listed = state
    listable = [x for x in agreed if listed is None or (x[0], x[1]) in listed]
    _leave_out(left_out, aired, listable)
    return [x for x in listable if (x[0], x[1]) not in watched], len(aired) - len(listable)


def fresh_wetrakr():
    """Bring the local copy of WeTrakr's watched episodes up to date: one change check, a read only when it moved. False = not read."""
    try:
        from resources.lib.database.wetrakr_sync.activities import WATCHED_KEYS
        from resources.lib.database.wetrakr_sync.activities import WeTrakrSyncDatabase
        from resources.lib.database.wetrakr_sync.activities import newest_stamp
        from resources.lib.modules.global_lock import GlobalLock

        with GlobalLock("wetrakr.sync"):
            db = WeTrakrSyncDatabase()
            db.refresh_activities()
            stamp = newest_stamp(db.wetrakr_api.get_json("/sync/last_activities"), WATCHED_KEYS)
            if stamp is None:
                return False
            if stamp != db.activities["watched_at"]:
                _, saved = db._sync_watched(stamp)
                db._update_activity_record("watched_at", saved)
        return True
    except Exception:
        g.log_stacktrace()
        return False


def wetrakr_unwatched(tmdb_id, episodes):
    from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

    seen = {(s, e) for _, s, e in WeTrakrSyncDatabase().get_watched_episode_keys([int(tmdb_id)])}
    return [x for x in episodes if (x[0], x[1]) not in seen]


def candidates(service, tmdb_id, aired, left_out=None):
    """(aired episodes not watched on `service` (the menu's own), how many could not be checked). The list is None when it cannot be told."""
    if service == "simkl":
        return simkl_candidates(tmdb_id, aired, left_out)
    if service == "trakt":
        state = trakt_state(tmdb_id)
        if state is None:
            return None, 0
        listed, watched = state
        _leave_out(left_out, aired, [x for x in aired if (x[0], x[1]) in listed])
        return [x for x in aired if (x[0], x[1]) in listed and (x[0], x[1]) not in watched], 0
    if not (fresh_wetrakr() if service == "wetrakr" else fresh_mdblist()):
        from resources.lib.modules import outbox

        if not outbox.would_save(service):  # paused with the queue on: the local copy is the best there is
            return None, 0
    return (wetrakr_unwatched if service == "wetrakr" else mdblist_unwatched)(tmdb_id, aired), 0


def order(episodes, season=None):
    """The season the menu was opened on first, then the rest in order; Specials after the numbered seasons."""
    return sorted(episodes, key=lambda x: (season is None or x[0] != int(season), x[0] == 0, x[0], x[1]))


def season_rows(found, left_out=()):
    """([(label, [episodes])], seasons without a row that hold episodes which cannot be sent). Seasons keep the order of `found`; a label
    counts what will be sent, so a season that can only be sent in part is never shown as a whole one."""
    groups, missing = {}, {}
    for x in found:
        groups.setdefault(x[0], []).append(x)
    for x in left_out:
        missing[x[0]] = missing.get(x[0], 0) + 1
    rows = []
    for season, episodes in groups.items():
        values = [len(episodes)] + ([missing[season]] if season in missing else [])
        if season:
            string_id, values = (STR_SEASON_PART if season in missing else STR_SEASON), [season] + values
        else:
            string_id = STR_SPECIALS_PART if season in missing else STR_SPECIALS
        rows.append((g.get_language_string(string_id).format(*values), episodes))
    return rows, len(set(missing) - set(groups))


def without_bulk(tmdb_id, episodes):
    """MDBList keeps a season or show marked as a whole without episode rows: those are watched, not open. It also sends a show and
    season row for anything with watch history (3.9.53), so a row counts only where no single episode is watched, as in TMDb Helper."""
    from resources.lib.modules import unwatched_picker

    _, rows, seasons, whole_show = unwatched_picker.mdblist_watched(int(tmdb_id))
    if whole_show and not rows:
        return []
    marked = set(seasons) - {row[0] for row in rows}
    return [x for x in episodes if x[0] not in marked]


def nest(episodes):
    nested = {}
    for season, episode, *_ in episodes:
        nested.setdefault(season, []).append(episode)
    return nested


def target_episodes(target, tmdb_id, episodes):
    """(episodes to copy to a mirror, note). None instead of a list = it could not be checked."""
    if target == "trakt":
        state = trakt_state(tmdb_id)
        if state is None:
            return None, ""
        listed, watched = state
        return [x for x in episodes if (x[0], x[1]) in listed and (x[0], x[1]) not in watched], ""
    if target == "mdblist":
        return mdblist_unwatched(tmdb_id, episodes), ""
    from resources.lib.modules import cross_sync

    check = cross_sync._simkl_check()
    agreed = [x for x in episodes if x[0] > 0 and cross_sync._simkl_episode_agrees(tmdb_id, x[0], x[1], check)]
    skipped = len(episodes) - len(agreed)
    return agreed, f", {skipped} skipped - numbered differently or not checked" if skipped else ""


def _write_local(service, tmdb_id, episodes, sent):
    try:
        if service == "trakt":
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id, db = trakt_show_id(tmdb_id), TraktSyncDatabase()
            for season, number, *_ in episodes if trakt_id else []:
                db.mark_episode_watched(trakt_id, season, number)
        elif service == "mdblist":
            from resources.lib.database.mdblist_sync import MDBListSyncDatabase

            db = MDBListSyncDatabase()
            for season, number, *_ in episodes:
                db.write_watched_locally("episode", {"tmdb_show_id": int(tmdb_id), "season": season, "episode": number})
            if sent:
                from resources.lib.modules import cross_sync

                cross_sync.clear_resume_mdblist_episodes(int(tmdb_id), [(season, number) for season, number, *_ in episodes])
        elif service == "simkl" and sent:
            from resources.lib.modules import cross_sync

            for season, number, *_ in episodes:
                cross_sync.clear_resume_simkl({"mediatype": "episode", "tmdb_show_id": int(tmdb_id), "season": season, "episode": number})
    except Exception:
        g.log_stacktrace()


def _post(service, payload):
    if service == "trakt":
        from resources.lib.indexers.trakt import TraktAPI

        return TraktAPI().post_json("sync/history", payload)
    if service == "mdblist":
        from resources.lib.indexers.mdblist import MDBListAPI

        return MDBListAPI().post_json("sync/watched", payload)
    from resources.lib.indexers.simkl import SimklAPI

    return SimklAPI().post_json("sync/history", payload)


def send(service, tmdb_id, episodes):
    """One request for the ticked episodes. Returns (ok, text)."""
    payload = tmdb_payload(tmdb_id, [], nest(episodes))  # None = nothing ticked: a body without seasons would mark the whole show
    if payload is None:
        return False, "nothing to send"
    try:
        response = _post(service, payload)
    except Exception:
        g.log_stacktrace()
        response = None
    if response:
        counts = response.get("added") or response.get("updated") if isinstance(response, dict) else None
        number = counts.get("episodes") if isinstance(counts, dict) else None
        if not (number == 0 and any((response.get("not_found") or {}).values())):
            _write_local(service, tmdb_id, episodes, True)
            return True, f"{number} marked as watched" if isinstance(number, int) else "done"
    from resources.lib.modules import outbox

    if outbox.saved_recently(service):
        _write_local(service, tmdb_id, episodes, False)
        return False, f"saved - it will be sent when {SERVICE_NAMES[service]} answers again"
    return False, "failed"


def mark(origin, tmdb_id, episodes):
    """Mark `episodes` [(season, episode, title)] on `origin`, then mirror. Returns [(service, ok, text)]."""
    from resources.lib.modules import cross_sync

    if origin == "wetrakr":
        return _mark_from_wetrakr(tmdb_id, episodes)
    ok, text = send(origin, tmdb_id, episodes)
    if not ok:
        return [(origin, False, f"{text} - nothing else was changed")]
    results = [(origin, ok, text)]
    _mirror(results, sorted(cross_sync._targets(origin) - {"wetrakr"}), tmdb_id, episodes)
    answer = cross_sync.mirror_bulk_watched_to_wetrakr(tmdb_id, nest(episodes))
    if answer:
        results.append(("wetrakr", *answer))
    return results


def _mark_from_wetrakr(tmdb_id, episodes):
    """WeTrakr's own entry always sends there; copies follow the rules of the single 'Set as watched': menu setting On, a real change."""
    from resources.lib.gui.wetrakr_manager import WeTrakrManager
    from resources.lib.modules import cross_sync

    api = cross_sync._wetrakr_client()
    if not api:
        return [("wetrakr", False, "not available")]
    ok, text, changed = cross_sync.send_bulk_watched_to_wetrakr(api, tmdb_id, nest(episodes))
    if not ok:
        return [("wetrakr", False, f"{text} - nothing else was changed")]
    results = [("wetrakr", ok, text)]
    if not changed:
        return results
    try:
        manager = WeTrakrManager("")
        for season, number, *_ in episodes:
            manager._write_through_watched(("episode", int(tmdb_id), season, number), True)
        manager._resync_watched()
    except Exception:
        g.log_stacktrace()
    targets = sorted(cross_sync._targets("wetrakr") - {"wetrakr"})
    mode = cross_sync._wetrakr_menu_mode() if targets else 0
    if mode == 1:
        g.log(f"watched_picker: log only: On would send these episodes of show {tmdb_id} to {', '.join(targets)}")
    elif mode == 2:
        _mirror(results, targets, tmdb_id, episodes)
    return results


def _mirror(results, targets, tmdb_id, episodes):
    for target in targets:
        if target not in ("trakt", "mdblist", "simkl"):
            continue
        try:
            todo, note = target_episodes(target, tmdb_id, episodes)
            if not todo:
                reason = "skipped - could not be checked" if todo is None else (note.lstrip(", ") or "already watched there")
                results.append((target, None, reason))
                continue
            ok, text = send(target, tmdb_id, todo)
            results.append((target, ok, text + note))
        except Exception:
            g.log_stacktrace()
            results.append((target, False, "failed"))


def run(service, info, header, seasons=False):
    """Entry point of the context menu. service = "trakt" / "mdblist" / "simkl" / "wetrakr"; info = the item's info dict.
    seasons = "Watched Seasons": the same unwatched episodes, ticked by season."""
    tmdb_id = info.get("tmdb_id") if info["mediatype"] == "tvshow" else info.get("tmdb_show_id")
    dialog = xbmcgui.Dialog()
    title = g.get_language_string(STR_SEASONS_TITLE if seasons else STR_TITLE)
    if not tmdb_id:
        dialog.ok(title, "The list could not be read. Nothing was changed.")
        return
    left_out = []
    g.show_busy_dialog()
    try:
        aired = aired_episodes(tmdb_id)
        found, skipped = (None, 0) if aired is None else candidates(service, tmdb_id, aired, left_out)
        if seasons and service == "mdblist" and found:
            found = without_bulk(tmdb_id, found)
    finally:
        g.close_busy_dialog()
    if found is None:
        dialog.ok(title, "The list could not be read. Nothing was changed.")
        return
    not_listed = g.get_language_string(STR_NOT_LISTED).format(skipped) if skipped else ""
    if not found:
        if seasons:
            if not left_out:
                text = g.get_language_string(STR_ALL_WATCHED)
            elif len(left_out) < len(aired):
                text = f"{g.get_language_string(STR_ALL_CHECKED)}. {len(left_out)} left out."
            else:
                text = g.get_language_string(STR_NO_SEASON)
        elif not skipped:
            text = g.get_language_string(STR_ALL_WATCHED)
        elif skipped < len(aired):
            text = f"{g.get_language_string(STR_ALL_CHECKED)}. {not_listed}."
        else:
            text = g.get_language_string(STR_NONE_LISTABLE)
        dialog.ok(title, text)
        return
    found = order(found, info.get("season"))
    if seasons:
        rows, hidden = season_rows(found, left_out)
        heading = g.get_language_string(STR_PICK_SEASONS) + (f" ({hidden} not listed)" if hidden else "")
    else:
        rows = [(f"{s}x{e:02d}" + (f". {t}" if t else ""), [(s, e, t)]) for s, e, t in found]
        heading = g.get_language_string(STR_PICK) + (f" ({skipped} not listed)" if skipped else "")
    picked = dialog.multiselect(heading, [label for label, _ in rows])
    if not picked:
        return
    g.show_busy_dialog()
    try:
        results = mark(service, tmdb_id, [x for i in picked for x in rows[i][1]])
    finally:
        g.close_busy_dialog()
    dialog.ok(header, "\n".join(f"{SERVICE_NAMES[key]}: {text}" for key, _, text in results))
    g.container_refresh()
    g.trigger_widget_refresh()
