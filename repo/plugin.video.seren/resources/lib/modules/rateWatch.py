# -*- coding: utf-8 -*-
"""Rating popup after watching, Seren's half (service only): plays.player reports each finished play, this asks about the ones TMDb
Helper has not claimed. The queue and the dialog are in ratePopup.py."""
import json

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib.modules import ratePopup
from resources.lib.modules.globals import g

STR_HEADING, STR_SENT, STR_FAILED, STR_HEADING_EPISODE = 31860, 31861, 31862, 31867
STR_ALREADY, STR_SAME, STR_CURRENT = 31874, 31875, 31878
SERVICES = ("trakt", "mdblist", "wetrakr", "simkl")
NAMES = {"trakt": "Trakt", "mdblist": "MDBList", "wetrakr": "WeTrakr", "simkl": "Simkl"}


def log(text):
    g.log(text, "info")


def target(item):
    if item["kind"] == "movie":
        return "movie", item["tmdb_id"], None, None
    return "episode", item["tmdb_id"], item["season"], item["episode"]


def payload(item, rating):
    """The rating sits on the movie or on the EPISODE, never on the show."""
    from resources.lib.gui.wetrakr_manager import rating_payload

    return rating_payload(target(item), rating)


def services(kind):
    from resources.lib.modules.syncGateway import _wetrakr_configured
    from resources.lib.modules.syncGateway import configured_providers

    found = set(configured_providers())
    if _wetrakr_configured():
        found.add("wetrakr")
    return [s for s in SERVICES if s in found and not (s == "simkl" and kind != "movie")]


def rated(item):
    """{service: 1-10} from Trakt's and WeTrakr's saved ratings. MDBList and Simkl ratings are not kept by Seren."""
    found, values = services(item["kind"]), {}

    def keep(service, value):
        value = int(float(value or 0) + 0.5)
        if value >= 1:
            values[service] = min(value, 10)

    try:
        if "trakt" in found:
            from resources.lib.database.trakt_sync import TraktSyncDatabase

            if item["kind"] == "movie":
                row = TraktSyncDatabase().fetchone("SELECT user_rating FROM movies WHERE tmdb_id=?", (item["tmdb_id"],))
            else:
                row = TraktSyncDatabase().fetchone(
                    "SELECT e.user_rating AS user_rating FROM episodes e JOIN shows s ON e.trakt_show_id = s.trakt_id "
                    "WHERE s.tmdb_id=? AND e.season=? AND e.number=?", (item["tmdb_id"], item["season"], item["episode"]))
            keep("trakt", row and row["user_rating"])
        if "wetrakr" in found:
            from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

            keep("wetrakr", WeTrakrSyncDatabase().get_rating(item["kind"], item["tmdb_id"], item["season"], item["episode"]))
    except Exception as exc:
        log(f"RatePopup: saved rating not read - {type(exc).__name__}: {exc}")
    return values


def notice(item, kind, service):
    """The Trakt add-on's rating notices, with the service that applies."""
    if kind == "problem":
        from resources.lib.modules import outbox

        if service and outbox.saved_recently(service):  # the request limit notice already said so
            return
    number = {"sent": STR_SENT, "problem": STR_FAILED, "already": STR_ALREADY, "same": STR_SAME}[kind]
    xbmcgui.Dialog().notification(
        g.get_language_string(number).format(NAMES.get(service, "Seren")), ratePopup.item_name(item),
        xbmcaddon.Addon().getAddonInfo("icon"), 5000, sound=not g.disable_notification_sound)


def save_trakt_rating(item, rating):
    """Into the local copy at once, so the next popup shows the new value before a sync."""
    from resources.lib.database.trakt_sync import TraktSyncDatabase

    if item["kind"] == "movie":
        TraktSyncDatabase().execute_sql("UPDATE movies SET user_rating=? WHERE tmdb_id=?", (rating, item["tmdb_id"]))
    else:
        TraktSyncDatabase().execute_sql(
            "UPDATE episodes SET user_rating=? WHERE season=? AND number=? AND trakt_show_id IN "
            "(SELECT trakt_id FROM shows WHERE tmdb_id=?)", (rating, item["season"], item["episode"], item["tmdb_id"]))


def info_of(item):
    if item["kind"] == "movie":
        return {"mediatype": "movie", "tmdb_id": item["tmdb_id"]}
    return {"mediatype": "episode", "tmdb_show_id": item["tmdb_id"], "season": item["season"], "episode": item["episode"]}


def taken(response):
    """A sync endpoint answers success with the item listed under not_found when it did not take it."""
    if getattr(response, "status_code", None) not in (200, 201):
        return False
    try:
        missing = response.json().get("not_found") or {}
        return not any(missing.values())
    except (ValueError, AttributeError):
        return False


def _post(service, item, rating):
    body = payload(item, rating)
    if service == "trakt":
        from resources.lib.indexers.trakt import TraktAPI

        done = taken(TraktAPI().post("sync/ratings", body))
        if done:
            try:
                save_trakt_rating(item, rating)
            except Exception as exc:
                log(f"RatePopup: rating not saved locally - {type(exc).__name__}: {exc}")
        return done
    if service == "mdblist":
        from resources.lib.indexers.mdblist import MDBListAPI

        return taken(MDBListAPI().post("sync/ratings", body))
    if service == "simkl":
        from resources.lib.indexers.simkl import SimklAPI

        return taken(SimklAPI().post("sync/ratings", body))
    from resources.lib.gui.wetrakr_manager import read_outcome
    from resources.lib.indexers.wetrakr import WeTrakrAPI

    if read_outcome(WeTrakrAPI().user_request("POST", "/sync/ratings", body=body))[0] == "failed":
        return False
    from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

    WeTrakrSyncDatabase().set_rating_locally(item["kind"], item["tmdb_id"], item["season"], item["episode"], rating)
    return True


def primary_service(item):
    """The one service a rating goes to directly. Simkl only for a movie it already lists as watched: a rating would add it."""
    for service in services(item["kind"]):
        if service == "simkl":
            from resources.lib.database.simkl_sync import SimklSyncDatabase

            if not SimklSyncDatabase().is_movie_watched(item["tmdb_id"]):
                continue
        return service


def mirror(source, item, rating):
    """To the other services exactly as Cross-Service Sync's own rating mirrors would (their Off / log only / On settings)."""
    from resources.lib.modules import cross_sync
    from resources.lib.modules.syncGateway import _wetrakr_configured

    targets = cross_sync._targets(source)  # empty while Cross-Service Sync is off
    for service in ("trakt", "mdblist"):
        if service in targets:
            try:
                if not _post(service, item, rating):
                    log(f"RatePopup: {NAMES[service]} did not take the rating of {item['key']}")
            except Exception as exc:
                log(f"RatePopup: {NAMES[service]} - {type(exc).__name__}: {exc}")
    if source != "wetrakr" and _wetrakr_configured():
        cross_sync.mirror_rating_to_wetrakr(info_of(item), rating)  # does nothing unless its setting says so
    if source != "simkl" and item["kind"] == "movie" and "simkl" in targets:
        cross_sync.mirror_rating_to_simkl(target(item), rating)


def send(item, rating):
    source = primary_service(item)
    known = item.get("rated") or {}
    if source in known and all(v == rating for v in known.values()):
        log(f"RatePopup: {item['key']} already has the rating {rating}")
        notice(item, "same", source)
        return
    if xbmcgui.Window(10000).getProperty(ratePopup.DRYRUN):
        log(f"RatePopup: DRY RUN - {item['key']} rating {rating} would go to {source}; body {json.dumps(payload(item, rating))}")
        notice(item, "sent", source)
        return
    done = bool(source) and _post(source, item, rating)
    log(f"RatePopup: {item['key']} rating {rating} {'sent' if done else 'NOT sent'} ({source})")
    if done:
        mirror(source, item, rating)
    notice(item, "sent" if done else "problem", source)


class RateWatch:
    def __init__(self):
        self.runner = ratePopup.RateRunner(
            self.ask, rated, send, log, lambda: g.get_bool_setting("rating.popupRerate", False), notice)

    def ask(self, item, subline, during):
        heading = g.get_language_string(STR_HEADING if item["kind"] == "movie" else STR_HEADING_EPISODE)
        line = "   ".join(p for p in (item["title"], subline) if p)
        current = next(iter(item.get("rated", {}).values()), 0)
        return ratePopup.show_dialog(
            g.ADDON_DATA_PATH, "Default", heading, line, during, current, g.get_language_string(STR_CURRENT))

    def done(self, data):
        """data: what player.py reported - kind, tmdb_id, season, episode, title, name, position, total, next, ended"""
        total = data.get("total") or 0
        if total < ratePopup.MIN_LENGTH:
            return
        key = ratePopup.item_key(data.get("kind"), data.get("tmdb_id"), data.get("season"), data.get("episode"))
        percent = 100 * (data.get("position") or 0) / total
        item = None
        if key and g.get_bool_setting("rating.popup", False) and services(data["kind"]):
            minimum = g.get_int_setting("rating.popupMinimum", 80)
            if ratePopup.is_claimed(key):
                log(f"RatePopup: {key} left to TMDb Helper")
            elif percent < minimum:
                log(f"RatePopup: {key} skipped: {percent:.0f}% watched")
            elif ratePopup.trakt_addon_asks(data["kind"], percent):
                log(f"RatePopup: {key} skipped: the Trakt add-on asks")
            else:
                episode = data["kind"] == "episode"
                item = {
                    "key": key, "kind": data["kind"], "tmdb_id": int(data["tmdb_id"]),
                    "season": int(data["season"]) if episode else None, "episode": int(data["episode"]) if episode else None,
                    "title": data.get("title") or "", "name": data.get("name"), "year": data.get("year"),
                }
                if episode:
                    item["subline"] = f"{item['season']}x{item['episode']:02d}  {data.get('name') or ''}"
                log(f"RatePopup: {key} queued ({percent:.0f}%, next queued {data.get('next')})")
        self.runner.stopped(item, bool(data.get("ended")), bool(data.get("next")), not g.get_bool_setting("rating.popupHold", False))

    def close(self):
        self.runner.close()
