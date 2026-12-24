"""3.9.351: tells whether a page Kodi kept for Back was built before the watch data changed (same purpose as TMDb Helper 7.5.151's WatchStamp).

The stamp is a fingerprint of the watched data the lists show, not a time: it moves only when that data really changed, whoever changed it
(a play, a mark, a sync, the cross-service sync), and not when a sync finds nothing new."""
import contextlib
import os
import pathlib
import sqlite3

from resources.lib.modules.globals import g

STAMP_PROPERTY = "Seren.WatchStamp"  # Container.Property(Seren.WatchStamp)
# While one of these syncs runs, the watched data can be half written (Trakt clears every mark, then sets them again).
SYNC_LOCKS = ("trakt.sync", "mdblist.sync", "simkl.sync", "wetrakr.sync")
# Only plain lists: never a search, a picker, a bulk restore, or anything that plays. New list actions must be added by hand.
REFRESH_ACTIONS = frozenset((
    "genericEndpoint", "showSeasons", "seasonEpisodes", "flatEpisodes", "traktList",
    "moviesUpdated", "moviesRecommended", "moviesMyCollection", "moviesMyWatchlist", "moviesMyFavorites", "moviesRelated",
    "myWatchedMovies", "onDeckMovies", "moviePopularRecent", "movieTrendingRecent",
    "showsMyCollection", "showsMyWatchlist", "showsMyFavorites", "showsMyProgress", "showsMyRecentEpisodes", "showsRecommended",
    "showsUpdated", "showsRelated", "showsNextUp", "showsNew", "showsNetworkShows", "onDeckShows", "myUpcomingEpisodes",
    "myWatchedEpisodes", "traktDroppedShows", "showsPopularRecent", "showsTrendingRecent", "showsRecentlyWatched",
    "mdblistRecentMovies", "mdblistRecentShows", "mdblistRecentEpisodes", "mdblistUpcomingEpisodes", "mdblistWatchedEpisodes",
    "mdblistUnfinishedShows", "mdblistNextUp", "mdblistInProgressMovies", "mdblistInProgressEpisodes", "mdblistInProgressShows",
    "mdblistListItems", "mdblistCollectionMovies", "mdblistCollectionShows", "mdblistDroppedShows", "mdblistWatchlistMovies",
    "mdblistWatchlistShows",
    "simklRecentMovies", "simklRecentShows", "simklRecentEpisodes", "simklUpcomingEpisodes", "simklWatchedEpisodes",
    "simklInProgressMovies", "simklInProgressEpisodes", "simklNextUp", "simklPlanToWatchMovies", "simklCompletedMovies",
    "simklDroppedMovies", "simklWatchingShows", "simklPlanToWatchShows", "simklHoldShows", "simklCompletedShows", "simklDroppedShows",
    "wetrakrRecentMovies", "wetrakrRecentShows", "wetrakrInProgressMovies", "wetrakrInProgressEpisodes", "wetrakrNextUp",
    "wetrakrPlanToWatchMovies", "wetrakrDroppedMovies", "wetrakrWatchingShows", "wetrakrPlanToWatchShows", "wetrakrHoldShows",
    "wetrakrDroppedShows", "wetrakrRecentEpisodes", "wetrakrUpcomingEpisodes", "wetrakrWatchedEpisodes",
    "mergeWatchedMovies", "mergeWatchedShows", "mergeInProgressMovies", "mergeInProgressShows", "mergeInProgressTVShows",
))
# These show a picker or a plain menu when opened without an argument
REFRESH_ACTIONS_WITH_ARGS = frozenset(("showYears", "movieYearsMovies", "showGenresGet", "movieGenresGet"))

_EP = "(trakt_show_id*1000003+season*10007+number)"
_WATCHED_SQL = (
    f"SELECT count(*), sum({_EP}), sum(({_EP}%1000003)*({_EP}%999983)) FROM episodes WHERE watched>0",
    "SELECT count(*), sum(trakt_id), sum((trakt_id%1000003)*(trakt_id%999983)) FROM movies WHERE watched>0",
    # the totals are written just after the episodes: a page built in between must count as old
    "SELECT count(*), sum(watched_episodes), sum(trakt_id*watched_episodes) FROM shows WHERE watched_episodes>0",
    "SELECT count(*), sum(watched_episodes), sum(trakt_id*watched_episodes) FROM seasons WHERE watched_episodes>0",
)
_RESUME_SQL = "SELECT count(*), sum(trakt_id), sum(cast(percent_played AS INTEGER)*trakt_id) FROM bookmarks"

_run = None  # (watched, resume) of the page this run builds, None when it may not be refreshed
_seen = None  # the fingerprint at the start of the newest listed run of this interpreter (it is reused, and so is its list cache)


def may_refresh(action, has_args):
    return action in REFRESH_ACTIONS or (action in REFRESH_ACTIONS_WITH_ARGS and bool(has_args))


def sync_running():
    return any(g.get_bool_runtime_setting(f"{g.ADDON_NAME}.GlobalLock.{name}.Running") for name in SYNC_LOCKS)


def _read():
    """(watched, resume) or None when the database cannot be read: then nothing is stamped or refreshed."""
    path = g.TRAKT_SYNC_DB_PATH
    if not path or not os.path.isfile(path):
        return None
    try:
        # its own short connection: no integrity check, never creates the file, usable in the service thread
        with contextlib.closing(sqlite3.connect(f"{pathlib.Path(path).absolute().as_uri()}?mode=rw", uri=True, timeout=2)) as connection:
            connection.execute("PRAGMA query_only = ON")
            watched = [connection.execute(sql).fetchone() for sql in _WATCHED_SQL]
            resume = connection.execute(_RESUME_SQL).fetchone()
    except Exception as e:  # pylint: disable=broad-except
        g.log(f"WatchStamp: watch data not read: {e}", "debug")
        return None
    return "-".join(str(v or 0) for row in watched for v in row), "-".join(str(v or 0) for v in resume)


def begin(action, has_args):
    """Start of every plugin run, before any list data is read: rows this reused interpreter kept from older watch data are dropped."""
    global _run, _seen
    _run = None
    if not may_refresh(action, has_args):
        return
    _run = _read()
    if _run is None or _run == _seen:
        return
    from resources.lib.database.trakt_sync import clear_list_cache

    clear_list_cache()
    _seen = _run


def loaded():
    """The rows of the page are loaded (loading may itself fill in episodes and recount them): the stamp is what they were read from."""
    global _run
    if _run is not None:
        _run = _read()


def stamp_for(content_type):
    """Text for the page being built, "" for one that is not to be refreshed. "w" = watched data only, "a" = resume points too."""
    if _run is None:
        return ""
    if content_type in (g.CONTENT_SHOW, g.CONTENT_SEASON):
        return f"w|{_run[0]}"
    if content_type in (g.CONTENT_EPISODE, g.CONTENT_MOVIE):
        return f"a|{_run[0]}|{_run[1]}"
    return ""


def current_like(stamp):
    """What `stamp` would be now, "" when unknown."""
    data = _read()
    if data is None:
        return ""
    return f"w|{data[0]}" if stamp.startswith("w|") else f"a|{data[0]}|{data[1]}"
