"""Unwatched Seasons / Unwatched Episodes: tick the seasons or episodes of one show to mark as unwatched.

Trakt, MDBList and Simkl entries of the item context menu. For Trakt and MDBList what can be ticked comes from that service's LOCAL sync
data (nothing is asked of the service while the menu is built or while the picker opens). The removal goes out as ONE request per service (a loop of single-item
requests would run into Trakt's write rate limit part-way): to the service whose menu it is first, then, when cross-sync is on, as one
request to each other connected service (cross_sync.mirror_bulk_unwatched). Simkl has no local season / episode rows: its entry is offered
from the local show totals, and its list is Simkl's own answer, asked when the entry is picked, reduced to the seasons / episodes that
are numbered there as on TMDb.

A removal is written to the local database only after the service has confirmed it removed something.

The WeTrakr manager has the same two entries: its list is brought up to date when an entry is picked, and it ends with a result dialog.
"""
import xbmcgui

from resources.lib.modules.globals import g

STR_SEASONS = 31664
STR_EPISODES = 31665
STR_PICK_SEASONS = 31666
STR_PICK_EPISODES = 31667
STR_SEASON_WATCHED = 31668
STR_SPECIALS_WATCHED = 31669
STR_SEASON_WHOLE = 31670
STR_SPECIALS_WHOLE = 31671
STR_WHOLE_SHOW = 31672

STR_MARKED_UNWATCHED = 30289
STR_FAILED = 30287

KIND_SEASONS = "seasons"
KIND_EPISODES = "episodes"


# region helpers shared with cross_sync


def season_entries(seasons, episodes):
    """Season / episode part of a removal payload. seasons = season numbers removed whole; episodes = {season: [numbers]}
    (the seasons already removed whole are left out of it)."""
    whole = {int(s) for s in seasons}
    entries = [{"number": int(s)} for s in sorted(whole)]
    entries += [
        {"number": int(s), "episodes": [{"number": int(e)} for e in sorted(eps)]}
        for s, eps in sorted(episodes.items())
        if int(s) not in whole and eps
    ]
    return entries


def tmdb_payload(show_tmdb_id, seasons, episodes, whole=False):
    """The tmdb-keyed {"shows": [...]} body Trakt sync/history/remove, MDBList sync/watched/remove and Simkl sync/history/remove all take."""
    show = {"ids": {"tmdb": int(show_tmdb_id)}}
    if not whole:
        entries = season_entries(seasons, episodes)
        if not entries:
            return None
        show["seasons"] = entries
    return {"shows": [show]}


def mdblist_clear_local(show_tmdb_id, seasons, episodes, whole=False):
    """Writes a confirmed MDBList removal to the local MDBList sync tables (no schema change: only rows that exist are updated or deleted)."""
    from resources.lib.database.mdblist_sync import MDBListSyncDatabase

    db = MDBListSyncDatabase()
    show_tmdb_id = int(show_tmdb_id)
    try:
        if whole:
            db.execute_sql("UPDATE episodes SET watched=0, last_watched_at=NULL WHERE show_tmdb_id=?", (show_tmdb_id,))
            db.execute_sql("DELETE FROM bulk_watched_shows WHERE show_tmdb_id=?", (show_tmdb_id,))
            db.execute_sql("DELETE FROM bulk_watched_seasons WHERE show_tmdb_id=?", (show_tmdb_id,))
            return
        for season in seasons:
            db.execute_sql(
                "UPDATE episodes SET watched=0, last_watched_at=NULL WHERE show_tmdb_id=? AND season=?", (show_tmdb_id, int(season))
            )
            db.execute_sql("DELETE FROM bulk_watched_seasons WHERE show_tmdb_id=? AND season=?", (show_tmdb_id, int(season)))
        for season, numbers in episodes.items():
            for number in numbers:
                db.execute_sql(
                    "UPDATE episodes SET watched=0, last_watched_at=NULL WHERE show_tmdb_id=? AND season=? AND number=?",
                    (show_tmdb_id, int(season), int(number)),
                )
    except Exception:
        g.log_stacktrace()


# endregion

# region local data (what can be ticked)


def trakt_watched(show_trakt_id):
    """({season: watched count}, [(season, number, title or None)]) of the show's watched episodes in the local Trakt sync data."""
    from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

    rows = TraktSyncDatabase().fetchall(
        "SELECT season, number, info FROM episodes WHERE trakt_show_id=? AND watched=1 ORDER BY season, number", (show_trakt_id,)
    )
    counts, episodes = {}, []
    for row in rows or []:
        season, number = row["season"], row["number"]
        if season is None or number is None:
            continue
        info = row["info"]
        title = info.get("title") if isinstance(info, dict) else None
        counts[int(season)] = counts.get(int(season), 0) + 1
        episodes.append((int(season), int(number), title))
    return counts, episodes


def trakt_has_watched(show_trakt_id):
    """Menu gate: does the local Trakt data hold any watched episode of this show? (one local query, no request)"""
    from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

    row = TraktSyncDatabase().fetchone(
        "SELECT COUNT(*) AS count FROM episodes WHERE trakt_show_id=? AND watched=1", (show_trakt_id,)
    )
    return bool(row and row["count"])


def mdblist_watched(show_tmdb_id):
    """(counts, episodes, bulk_seasons, whole_show) from the local MDBList sync data. A season or the whole show that was marked
    watched as a whole on MDBList has no episode rows: bulk_seasons = those season numbers, whole_show = True for a whole-show mark."""
    from resources.lib.database.mdblist_sync import MDBListSyncDatabase

    db = MDBListSyncDatabase()
    rows = db.fetchall(
        "SELECT season, number FROM episodes WHERE show_tmdb_id=? AND watched=1 ORDER BY season, number", (show_tmdb_id,)
    )
    counts, episodes = {}, []
    for row in rows or []:
        season, number = row["season"], row["number"]
        if season is None or number is None:
            continue
        counts[int(season)] = counts.get(int(season), 0) + 1
        episodes.append((int(season), int(number), None))
    bulk_seasons = {int(s) for s in db.get_bulk_watched_seasons().get(show_tmdb_id, set())}
    whole_show = show_tmdb_id in db.get_bulk_watched_shows()
    return counts, episodes, bulk_seasons, whole_show


def mdblist_has_watched(show_tmdb_id):
    """Menu gate: any watched episode, whole-season mark or whole-show mark of this show in the local MDBList data?"""
    if not show_tmdb_id:
        return False
    counts, episodes, bulk_seasons, whole_show = mdblist_watched(show_tmdb_id)
    return bool(episodes or bulk_seasons or whole_show)


def simkl_has_watched(show_tmdb_id):
    """Menu gate, no request: Simkl's local show totals (Watching and Completed shows only; there are no season / episode rows)."""
    if not show_tmdb_id:
        return False
    from resources.lib.database.simkl_sync import SimklSyncDatabase

    row = SimklSyncDatabase().fetchone("SELECT MAX(watched_episodes_count) AS watched FROM shows WHERE tmdb_id=?", (show_tmdb_id,))
    return bool(row and row["watched"])


def simkl_rows(tmdb_id, kind):
    """(counts {season: watched}, [(season, number, title)], how many watched seasons / episodes are left out) from Simkl's answer about
    the show, or None when it cannot be told. Only what is numbered on Simkl as on TMDb is listed: a season by its episode count, an
    episode by title and air date. Specials are never listed."""
    from resources.lib.modules import watched_picker

    state = watched_picker.simkl_state(tmdb_id)
    if state is None:
        return None
    watched = state[0]
    if not watched:
        return {}, [], 0
    seasons = sorted({s for s, _ in watched if s > 0})
    if kind == KIND_SEASONS:
        from resources.lib.modules import cross_sync
        from resources.lib.modules.bridgeSync import _SEASON_TOLERANCE

        lists = {}
        if seasons:  # every season in one check
            try:
                lists = cross_sync._simkl_check()._numbering_lists(int(tmdb_id), seasons)
            except Exception:
                g.log_stacktrace()
                return None
        if lists is None:
            return None
        counts = {}
        for season in seasons:
            ours, theirs = lists[season]
            if ours and theirs and abs(len(ours) - len(theirs)) <= _SEASON_TOLERANCE:
                counts[season] = sum(1 for s, _ in watched if s == season)
        return counts, [], len({s for s, _ in watched}) - len(counts)
    aired = watched_picker.aired_episodes(tmdb_id)
    if aired is None:
        return None
    same = watched_picker.simkl_same_seasons(tmdb_id, seasons)
    rows = [x for x in aired if x[0] > 0 and (x[0], x[1]) in watched and x[1] in same.get(x[0], ())]
    return {}, rows, len(watched) - len(rows)


def wetrakr_watched(show_tmdb_id):
    """({season: watched count}, [(season, number, None)]) of the show's episodes in the local copy of WeTrakr's watched marks (every
    row there is a watched episode; no titles are stored)."""
    from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

    keys = WeTrakrSyncDatabase().get_watched_episode_keys([int(show_tmdb_id)])
    counts, episodes = {}, []
    for _, season, number in sorted(k for k in keys if k[1] is not None and k[2] is not None):
        counts[int(season)] = counts.get(int(season), 0) + 1
        episodes.append((int(season), int(number), None))
    return counts, episodes


def wetrakr_has_watched(show_tmdb_id):
    """Menu gate, no request. Before the first sync of the watched marks the copy says nothing: the entries are offered then."""
    if not show_tmdb_id:
        return False
    from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

    db = WeTrakrSyncDatabase()
    db.refresh_activities()
    if not (db.activities or {}).get("watched_at"):
        return True
    return bool(db.get_watched_episode_keys([int(show_tmdb_id)]))


# endregion

# region dialogs


def _season_label(season, count=None):
    if count is None:
        return g.get_language_string(STR_SPECIALS_WHOLE if season == 0 else STR_SEASON_WHOLE).format(season)
    if season == 0:  # the Specials string has ONE placeholder (the count): formatting it with (season, count) printed the season number
        return g.get_language_string(STR_SPECIALS_WATCHED).format(count)
    return g.get_language_string(STR_SEASON_WATCHED).format(season, count)


def _heading(string_id, skipped):
    return g.get_language_string(string_id) + (f" ({skipped} not listed)" if skipped else "")


def pick_seasons(counts, bulk_seasons=(), whole_show=False, skipped=0):
    """Multi-select of the watched seasons. Returns (seasons, whole_show) or None when nothing was ticked."""
    rows = []  # (label, season or None for the whole-show row)
    if whole_show:
        rows.append((g.get_language_string(STR_WHOLE_SHOW), None))
    for season in sorted(set(counts) | set(bulk_seasons)):
        rows.append((_season_label(season, counts[season]) if season in counts else _season_label(season), season))
    if not rows:
        return None
    chosen = xbmcgui.Dialog().multiselect(_heading(STR_PICK_SEASONS, skipped), [label for label, _ in rows])
    if not chosen:
        return None
    picked = [rows[i][1] for i in chosen]
    if None in picked:  # the whole-show row: nothing else needs listing
        return [], True
    return picked, False


def pick_episodes(episodes, skipped=0):
    """Multi-select of the watched episodes. Returns {season: [numbers]} or None when nothing was ticked."""
    if not episodes:
        return None
    labels = []
    for season, number, title in episodes:
        code = f"{season}x{number:02d}"
        labels.append(f"{code}. {title}" if title else code)
    chosen = xbmcgui.Dialog().multiselect(_heading(STR_PICK_EPISODES, skipped), labels)
    if not chosen:
        return None
    result = {}
    for i in chosen:
        season, number, _ = episodes[i]
        result.setdefault(season, []).append(number)
    return result


# endregion

# region removal


def _failed(header, response, service):
    g.notification(header, g.get_language_string(STR_FAILED))
    g.log(f"Failed to mark seasons / episodes as unwatched on {service}\nResponse: {response}")
    return False


def _removed_count(response, key):
    """Number the service says it removed (Trakt answers {"deleted": {...}}, MDBList {"removed": {...}}), 0 for anything else."""
    if not isinstance(response, dict):
        return 0
    counts = response.get(key)
    if not isinstance(counts, dict):
        return 0
    try:
        if isinstance(counts.get("episodes"), (int, float)):
            return int(counts["episodes"])
        return sum(int(v) for v in counts.values() if isinstance(v, (int, float)))
    except (TypeError, ValueError):
        return 0


def remove_from_trakt(api, header, show_trakt_id, seasons, episodes):
    entries = season_entries(seasons, episodes)
    if not entries:
        return False
    response = api.post_json("sync/history/remove", {"shows": [{"ids": {"trakt": show_trakt_id}, "seasons": entries}]})
    if _removed_count(response, "deleted") <= 0:
        return _failed(header, response, "Trakt")
    from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

    db = TraktSyncDatabase()
    for season in seasons:
        db.mark_season_watched(show_trakt_id, int(season), 0)
    for season, numbers in episodes.items():
        if int(season) in {int(s) for s in seasons}:
            continue
        for number in numbers:
            db.mark_episode_unwatched(show_trakt_id, int(season), int(number))
    return True


def remove_from_mdblist(api, header, show_tmdb_id, seasons, episodes, whole=False):
    payload = tmdb_payload(show_tmdb_id, seasons, episodes, whole)
    if payload is None:
        return False
    response = api.post_json("sync/watched/remove", payload)
    if _removed_count(response, "removed") <= 0:
        from resources.lib.modules import outbox

        if outbox.saved_recently("mdblist"):  # paused with the queue on: saved (the pop-up said so) and shown as unwatched: redraw the list
            if not outbox.saved_popup_just_shown("mdblist"):  # the first saved change of a pause already got its own "saved" pop-up
                g.notification(header, "Saved - it will be sent when MDBList answers again")  # TMDb Helper's picker says the same
            g.container_refresh()
            g.trigger_widget_refresh()
            return False
        return _failed(header, response, "MDBList")
    mdblist_clear_local(show_tmdb_id, seasons, episodes, whole)
    return True


def _unwatch_from_wetrakr(tmdb_id, seasons, episodes):
    """WeTrakr first; the copies follow the rules of its own 'Set as unwatched': menu setting On and a real change."""
    from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase
    from resources.lib.gui.wetrakr_manager import WeTrakrManager
    from resources.lib.modules import cross_sync

    episodes = {int(s): list(n) for s, n in episodes.items() if n}  # an empty season entry would remove the whole season
    api = cross_sync._wetrakr_client()
    if not api:
        return [("wetrakr", False, "not available")]
    ok, text, changed = cross_sync.send_bulk_unwatched_to_wetrakr(api, tmdb_id, seasons, episodes)
    if not ok:
        return [("wetrakr", False, f"{text} - nothing else was changed")]
    results = [("wetrakr", True, text)]
    if not changed:
        try:
            WeTrakrManager("")._resync_watched()  # WeTrakr had nothing to remove: the local list is behind, read it again
        except Exception:
            g.log_stacktrace()
        return results
    try:
        whole = {int(s) for s in seasons}
        manager = WeTrakrManager("")
        for _, season, number in WeTrakrSyncDatabase().get_watched_episode_keys([int(tmdb_id)]):
            if season in whole or number in episodes.get(season, ()):
                manager._write_through_watched(("episode", int(tmdb_id), season, number), False)
        manager._resync_watched()
    except Exception:
        g.log_stacktrace()
    targets = sorted(cross_sync._targets("wetrakr") - {"wetrakr"})
    mode = cross_sync._wetrakr_menu_mode() if targets else 0
    if mode == 1:
        g.log(f"unwatched_picker: log only: On would remove these picks of show {tmdb_id} from {', '.join(targets)}")
    elif mode == 2:
        results += cross_sync.mirror_bulk_unwatched("wetrakr", tmdb_id, seasons, episodes)
    return results


def _run_wetrakr(info, kind, header):
    from resources.lib.modules import outbox
    from resources.lib.modules import watched_picker

    tmdb_id = info.get("tmdb_id") if info["mediatype"] == "tvshow" else info.get("tmdb_show_id")
    dialog = xbmcgui.Dialog()
    counts, rows, read = {}, [], False
    if tmdb_id:
        g.show_busy_dialog()
        try:
            read = watched_picker.fresh_wetrakr() or outbox.would_save("wetrakr")  # paused with the queue on: the local copy
            if read:
                counts, rows = wetrakr_watched(tmdb_id)
        finally:
            g.close_busy_dialog()
    if not read:
        dialog.ok(header, "The list could not be read. Nothing was changed.")
        return
    if not rows:
        dialog.ok(header, "Nothing is marked as watched on WeTrakr for this show.")
        return
    seasons, episodes = [], {}
    if kind == KIND_SEASONS:
        picked = pick_seasons(counts)
        if picked is None:
            return
        seasons = picked[0]
    else:
        episodes = pick_episodes(rows)
        if episodes is None:
            return
    g.show_busy_dialog()
    try:
        results = _unwatch_from_wetrakr(tmdb_id, seasons, episodes)
    finally:
        g.close_busy_dialog()
    dialog.ok(header, "\n".join(f"{watched_picker.SERVICE_NAMES[key]}: {text}" for key, _, text in results))
    g.container_refresh()
    g.trigger_widget_refresh()


def _unwatch_from_simkl(tmdb_id, seasons, episodes):
    """Simkl first; the copies only after Simkl says it removed something. Never a whole show."""
    from resources.lib.database.simkl_sync import SimklSyncDatabase
    from resources.lib.indexers.simkl import SimklAPI
    from resources.lib.modules import cross_sync
    from resources.lib.modules import outbox

    episodes = {int(s): list(n) for s, n in episodes.items() if n}  # an empty season entry would remove the whole season
    refused = any(int(s) == 0 for s in list(seasons) + list(episodes))
    payload = None if refused else tmdb_payload(tmdb_id, seasons, episodes)
    if payload is None:
        return [("simkl", False, "nothing was sent")]
    response = SimklAPI().post_json("sync/history/remove", payload)
    removed = _removed_count(response, "deleted")
    if removed <= 0:
        if response and not (isinstance(response, dict) and isinstance(response.get("deleted"), dict)):
            return [("simkl", False, "Simkl did not say what it removed - not copied to the other services")]
        if response:
            text = "nothing to remove there"
        elif outbox.saved_recently("simkl"):
            text = "saved - it will be sent when Simkl answers again"
        else:
            text = "failed"
        return [("simkl", False, f"{text} - nothing else was changed")]
    SimklSyncDatabase().lower_show_watched_locally(tmdb_id, removed)
    return [("simkl", True, f"{removed} removed")] + cross_sync.mirror_bulk_unwatched("simkl", tmdb_id, seasons, episodes)


def _run_simkl(info, kind, header):
    from resources.lib.modules import watched_picker

    tmdb_id = info.get("tmdb_id") if info["mediatype"] == "tvshow" else info.get("tmdb_show_id")
    dialog = xbmcgui.Dialog()
    found = None
    if tmdb_id:
        g.show_busy_dialog()
        try:
            found = simkl_rows(tmdb_id, kind)
        finally:
            g.close_busy_dialog()
    if found is None:
        dialog.ok(header, "The list could not be read. Nothing was changed.")
        return
    counts, rows, skipped = found
    if not (counts if kind == KIND_SEASONS else rows):
        if skipped and kind == KIND_SEASONS:
            dialog.ok(header, "No season can be listed: Simkl numbers this show differently, or it could not be checked. Nothing was changed.")
        elif skipped:
            dialog.ok(header, g.get_language_string(watched_picker.STR_NONE_LISTABLE))
        else:
            dialog.ok(header, "Nothing is marked as watched on Simkl for this show.")
        return
    seasons, episodes = [], {}
    if kind == KIND_SEASONS:
        picked = pick_seasons(counts, skipped=skipped)
        if picked is None:
            return
        seasons = picked[0]
    else:
        episodes = pick_episodes(rows, skipped)
        if episodes is None:
            return
    g.show_busy_dialog()
    try:
        results = _unwatch_from_simkl(tmdb_id, seasons, episodes)
    finally:
        g.close_busy_dialog()
    dialog.ok(header, "\n".join(f"{watched_picker.SERVICE_NAMES[key]}: {text}" for key, _, text in results))
    g.container_refresh()
    g.trigger_widget_refresh()


def run(service, info, kind, api, header):
    """Entry point of the context menu. service = "trakt" / "mdblist" / "simkl" / "wetrakr"; info = the item's info dict;
    kind = KIND_SEASONS / KIND_EPISODES; api = that service's API object (None for "simkl" and "wetrakr"); header = the heading."""
    if service == "wetrakr":
        return _run_wetrakr(info, kind, header)
    if service == "simkl":
        return _run_simkl(info, kind, header)
    mediatype = info["mediatype"]
    show_tmdb_id = info.get("tmdb_id") if mediatype == "tvshow" else info.get("tmdb_show_id")
    whole = False
    if service == "trakt":
        show_trakt_id = info["trakt_id"] if mediatype == "tvshow" else info["trakt_show_id"]
        counts, episode_rows = trakt_watched(show_trakt_id)
        bulk_seasons, whole_show = (), False
    else:
        counts, episode_rows, bulk_seasons, whole_show = mdblist_watched(show_tmdb_id)

    seasons, episodes = [], {}
    if kind == KIND_SEASONS:
        picked = pick_seasons(counts, bulk_seasons, whole_show)
        if picked is None:
            return
        seasons, whole = picked
    else:
        episodes = pick_episodes(episode_rows)
        if episodes is None:
            return

    if service == "trakt":
        done = remove_from_trakt(api, header, show_trakt_id, seasons, episodes)
    else:
        done = remove_from_mdblist(api, header, show_tmdb_id, seasons, episodes, whole)
    if not done:
        return

    g.notification(header, g.get_language_string(STR_MARKED_UNWATCHED))
    if show_tmdb_id:
        from resources.lib.modules import cross_sync

        cross_sync.mirror_bulk_unwatched(service, show_tmdb_id, seasons, episodes, whole)
    g.container_refresh()
    g.trigger_widget_refresh()


# endregion
