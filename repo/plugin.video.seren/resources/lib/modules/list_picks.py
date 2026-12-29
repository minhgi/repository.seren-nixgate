"""Genre and Sort by on the movie and TV show lists (3.9.378).

Two context menu entries, each with its own switch (off by default), reopen a list with list_genre / list_sort in its address. Your own lists
(WHOLE) are read in full, filtered and sorted, then cut into pages. The public lists (PAGE) keep their pages: genre goes to Trakt where Trakt
can filter and is checked again here; sort orders the titles of each page. "Remember sort and genre choice" (off) keeps the picks per list.

The interpreter is reused, so everything about one run lives in one object that begin() replaces."""

import json
import os
import re
import threading
import time
from urllib import parse

import xbmc
import xbmcgui

from resources.lib.common import tools
from resources.lib.modules.globals import g

SORT_PARAM = "list_sort"
GENRE_PARAM = "list_genre"
PICKED = "picked_list"
MEDIA = "picked_media"
NO_SORT = "default"
NO_GENRE = "all"

SWITCH_GENRE = "general.contextmenu.genre"
SWITCH_SORT = "general.contextmenu.sortby"
REMEMBER = "general.listpicks.remember"

MAX_TITLES = 500  # the most titles of one of your own lists that are read to filter or sort it
MAX_LOOKUPS = 100  # titles nothing is known about yet that are looked up for one list
MAX_SAVED = 300
FILL_PAGES = 25  # Trakt pages read at most to fill one genre page of a public list
FILL_SECONDS = 6

WHOLE = frozenset(
    "moviesMyCollection moviesMyWatchlist moviesMyFavorites myWatchedMovies onDeckMovies showsMyCollection showsMyWatchlist showsMyFavorites "
    "showsMyProgress traktDroppedShows traktList mdblistRecentMovies mdblistListItems mdblistCollectionMovies mdblistCollectionShows "
    "mdblistDroppedShows mdblistWatchlistMovies mdblistWatchlistShows simklRecentMovies simklPlanToWatchMovies simklCompletedMovies "
    "simklDroppedMovies simklWatchingShows simklPlanToWatchShows simklHoldShows simklCompletedShows simklDroppedShows wetrakrRecentMovies "
    "wetrakrPlanToWatchMovies wetrakrDroppedMovies wetrakrWatchingShows wetrakrPlanToWatchShows wetrakrHoldShows wetrakrDroppedShows".split()
)
PAGE = frozenset(
    "genericEndpoint moviesUpdated moviesRecommended moviesRelated moviePopularRecent movieTrendingRecent movieYearsMovies movieGenresGet "
    "movieByActor moviesSearchResults showsUpdated showsRecommended showsRelated showsPopularRecent showsTrendingRecent showYears "
    "showGenresGet showsByActor showsSearchResults showsNew showsNetworkShows showsRecentlyWatched mdblistRecentShows mdblistUnfinishedShows "
    "mdblistInProgressMovies mdblistInProgressShows simklRecentShows simklInProgressMovies wetrakrRecentShows wetrakrInProgressMovies "
    "mergeWatchedMovies mergeWatchedShows mergeInProgressMovies mergeInProgressTVShows".split()
)
# without action_args these open a picker, a keyboard or a list of lists
NEEDS_ARGS = frozenset(
    "movieYearsMovies movieGenresGet movieByActor moviesSearchResults showYears showGenresGet showsByActor showsSearchResults "
    "showsNetworkShows".split()
)
# these lists show titles that have not aired; the others drop them when general.hideUnAired is on
KEEPS_UNAIRED = frozenset("moviesMyWatchlist showsMyWatchlist moviesMyFavorites showsMyFavorites traktDroppedShows".split())
# the lists whose titles say when they were added
ADDED = frozenset("moviesMyWatchlist showsMyWatchlist moviesMyFavorites showsMyFavorites traktList".split())

# Trakt's genre names -> Seren's own string for each. Never anime, "none", adult or an Asian set
_BOTH = {
    "action": 30491, "adventure": 30492, "animation": 30493, "comedy": 30497, "crime": 30498, "documentary": 30499, "drama": 30500,
    "family": 30501, "fantasy": 30502, "history": 30504, "holiday": 30505, "horror": 30507, "music": 30509, "musical": 30510,
    "mystery": 30511, "romance": 30515, "science-fiction": 30516, "superhero": 30521, "suspense": 30522, "thriller": 30524, "war": 30526,
    "western": 30527,
}
_MOVIES = {"short": 30517, "tv-movie": 30525, "sporting-event": 30520}
_SHOWS = {
    "biography": 30495, "children": 30496, "game-show": 30503, "home-and-garden": 30506, "mini-series": 30508, "news": 30512,
    "reality": 30514, "soap": 30518, "special-interest": 30519, "talk-show": 30523,
}
GENRES = dict(_BOTH, **_MOVIES, **_SHOWS)
_ALIASES = {
    "sci-fi": ("science-fiction",), "sci-fi-&-fantasy": ("science-fiction", "fantasy"), "action-&-adventure": ("action", "adventure"),
    "war-&-politics": ("war",), "war-politics": ("war",), "kids": ("children",), "talk": ("talk-show",), "talkshow": ("talk-show",),
}

# key -> (label, what is compared, highest first)
SORTS = {
    "added_new": (31890, "added", True),
    "release_new": (31891, "release", True),
    "title_az": (31892, "title", False),
    "rating": (31893, "rating", True),
    "popularity": (31894, "popularity", True),
    "runtime_short": (31895, "runtime", False),
    "votes": (31896, "votes", True),
    "release_old": (31897, "release", False),
    "added_old": (31898, "added", False),
    "title_za": (31899, "title", True),
    "runtime_long": (31900, "runtime", True),
}
ADDED_SORTS = frozenset(("added_new", "added_old"))

STRING_SORT_BY = 31885
STRING_ALL = 31886
STRING_DEFAULT = 31887
STRING_NONE = 31888
STRING_NONE_CHECKED = 31889

_REPLACE = "Seren.ListReplace"  # the next build of this list takes the old list's place in Kodi's history
_START = "Seren.ListStart"  # the address the Videos window was opened with; Back leaves the window only from there
_LAST = "Seren.ListLast"  # the last of these lists built in that window
_VIEW_PARAMS = ("page", SORT_PARAM, GENRE_PARAM, "special_sort")


class _Run:
    def __init__(self):
        self.registered = False
        self.params = {}
        self.action = None
        self.sort = None
        self.genre = None
        self.whole = False
        self.applied = False  # the list has been filtered and sorted as a whole
        self.genre_done = False  # its pages were filtered while they were read
        self.has_more = None  # None: the menu builder decides about Next Page as it always has
        self.partial = False  # not every title of the list was looked at
        self.read_ok = False  # the service answered, so an empty result is the genre's doing
        self.replacing = False  # this listing takes the place of the one on screen


_run = _Run()


def _registered(params):
    action = params.get("action")
    if action not in WHOLE and action not in PAGE:
        return False
    return action not in NEEDS_ARGS or bool(params.get("action_args"))


def _switch(setting):
    return g.get_bool_setting(setting)


def browsing():
    """The list being built is open in the video window (not a home screen row, not the next page prefetch)"""
    return g.PLUGIN_HANDLE >= 0 and xbmc.getCondVisibility("Window.IsVisible(MyVideoNav.xml)")


def begin(params):
    """Called once for every run, before the list code. Puts a remembered pick into params (the run's REQUEST_PARAMS)"""
    global _run
    _run = _Run()
    if not params or not _registered(params):
        return
    _run.registered = True
    _run.params = params
    _run.action = params.get("action")
    _run.whole = _run.action in WHOLE
    sort_on, genre_on = _switch(SWITCH_SORT), _switch(SWITCH_GENRE)
    if browsing():
        if (sort_on or genre_on) and _switch(REMEMBER):
            saved = _load().get(list_id(params)) or {}
            for on, param, half in ((sort_on, SORT_PARAM, "sort"), (genre_on, GENRE_PARAM, "genre")):
                if on and param not in params and saved.get(half):
                    params[param] = saved[half]
    sort, genre = params.get(SORT_PARAM), params.get(GENRE_PARAM)
    if sort_on and sort in SORTS and (sort not in ADDED_SORTS or _run.action in ADDED):
        _run.sort = sort
    if genre_on and genre in GENRES:
        _run.genre = genre


def current():
    """This run's picks, or None when the list is shown as it always was"""
    return _run if _run.registered and (_run.sort or _run.genre) else None


# region what is known about each title


def _own_info(item):
    obj = item.get("trakt_object")
    if isinstance(obj, dict) and obj.get("info"):
        return obj["info"]
    return item.get("info") or {}


def _ident(item):
    return item.get("trakt_id") or _own_info(item).get("trakt_id")


def _database(media):
    if media in ("movies", "movie"):
        from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

        return TraktSyncDatabase(), "movies", "get_movie_list"
    from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

    return TraktSyncDatabase(), "shows", "get_show_list"


def _facts(items, media, use_own):
    """{trakt_id: info}. The first source that knows a genre wins: the item itself, the sync database, then a metadata read"""
    facts, fallback, missing = {}, {}, {}
    for item in items:
        trakt_id = _ident(item)
        info = _own_info(item) if use_own else {}
        if info.get("genre"):
            facts[trakt_id] = info
        else:
            fallback[trakt_id] = info
            missing[trakt_id] = item
    if not missing:
        return facts
    database, table, getter = _database(media)
    ids = [int(i) for i in missing if i is not None]
    for start in range(0, len(ids), 500):
        query = f"SELECT trakt_id, info FROM {table} WHERE trakt_id IN ({','.join(str(i) for i in ids[start:start + 500])})"
        for row in database.fetchall(query) or []:
            info = row.get("info")
            if info and info.get("genre"):
                facts[row["trakt_id"]] = info
                missing.pop(row["trakt_id"], None)
    if missing:
        unknown = [dict(i, trakt_id=t) for t, i in list(missing.items())[:MAX_LOOKUPS] if t is not None]
        for row in getattr(database, getter)(unknown, hide_unaired=False, hide_watched=False) or []:
            info = (row or {}).get("info") or {}
            trakt_id = (row or {}).get("trakt_id") or info.get("trakt_id")
            if trakt_id in missing and info.get("genre"):
                facts[trakt_id] = info
                missing.pop(trakt_id)
    for trakt_id in missing:
        if fallback.get(trakt_id):
            facts[trakt_id] = fallback[trakt_id]
    return facts


def _localized_genres():
    return {g.get_language_string(string).lower(): slug for slug, string in GENRES.items()}


def _slugs(info, localized):
    names = info.get("genre") or []
    if isinstance(names, str):
        names = re.split(r"\s*[/,]\s*", names)
    slugs = set()
    for name in names:
        name = str(name).strip().lower()
        slug = name.replace(" ", "-")
        if slug not in GENRES and slug not in _ALIASES:
            slug = localized.get(name, slug)
        slugs.update(_ALIASES.get(slug, (slug,)))
    return slugs


def _value(field, info, added):
    """What a title is ordered by, or None when that is not known"""
    if field == "added":
        return added or None  # only what this list says: stored details may hold the date from another list
    if field == "release":
        return info.get("premiered") or info.get("aired") or (str(info["year"]) if info.get("year") else None)
    if field == "title":
        # order by the name on screen (modules/list_builder.py shows the original title with that setting on)
        shown = g.get_bool_setting("general.meta.showoriginaltitle") and info.get("originaltitle")
        title = shown or info.get("sorttitle") or info.get("title")
        return tools.SORT_TOKEN_REGEX.sub("", str(title).lower()) if title else None
    try:
        if field == "popularity":
            value = float(info.get("rating") or 0) * int(info.get("votes") or 0)
        else:
            value = float(info.get({"runtime": "duration"}.get(field, field)) or 0)
    except (TypeError, ValueError):
        return None
    return value or None


def arrange(items, media, genre=True, sort=True, use_own=True):
    """items filtered by the picked genre and put in the picked order. Unknown values go last; ties keep the list's order"""
    run = _run
    want_genre = run.genre if genre else None
    want_sort = run.sort if sort else None
    items = [i for i in items if i]
    if not use_own:  # these queries can return the same title twice
        seen = set()
        items = [i for i in items if not (_ident(i) in seen or seen.add(_ident(i)))]
    if not items or not (want_genre or want_sort):
        return items
    # a list not drawn yet holds Trakt's details only: the original title shown with that setting is in the stored ones
    originals = want_sort and SORTS[want_sort][1] == "title" and g.get_bool_setting("general.meta.showoriginaltitle")
    facts = _facts(items, media, use_own and not originals)
    if want_genre:
        localized = _localized_genres()
        kept = []
        for item in items:
            info = facts.get(_ident(item))
            if info is None or not info.get("genre"):
                run.partial = run.partial or info is None
                continue
            if want_genre in _slugs(info, localized):
                kept.append(item)
        items = kept
    if want_sort:
        _, field, reverse = SORTS[want_sort]
        known, unknown = [], []
        for item in items:
            added = _own_info(item).get("listed_at") or item.get("listed_at")
            value = _value(field, {**_own_info(item), **(facts.get(_ident(item)) or {})}, added)
            (unknown if value is None else known).append((value, item))
        known.sort(key=lambda pair: pair[0], reverse=reverse)  # sort() keeps the order of equal values, reversed too
        items = [item for _, item in known + unknown]
    return items


def _aired(items, media):
    """items without those the sync database knows have not aired yet (the test get_movie_list / get_show_list use)"""
    database, table, _ = _database(media)
    ids = [int(i) for i in map(_ident, items) if i is not None]
    now = database._get_datetime_now()
    later = set()
    for start in range(0, len(ids), 500):
        query = (
            f"SELECT trakt_id FROM {table} WHERE trakt_id IN ({','.join(str(i) for i in ids[start:start + 500])}) "
            f"AND air_date IS NOT NULL AND Datetime(air_date) >= Datetime('{now}')"
        )
        later.update(row["trakt_id"] for row in database.fetchall(query) or [])
    return [i for i in items if _ident(i) not in later]


def cut(items, media, page, limit, hide, use_own=True):
    """One page of one of your own lists, taken after Hide Watched, the genre and the sort"""
    run = _run
    if items:
        run.read_ok = True  # an empty read keeps the list's own "nothing to show" row
    if hide:
        database, table, _ = _database(media)
        items = database.filter_unwatched(items, table)
    if run.action not in KEEPS_UNAIRED and g.get_bool_setting("general.hideUnAired"):
        items = _aired(items, media)  # the list builder would drop them after the cut, leaving short or blank pages
    items = arrange(items, media, use_own=use_own)
    run.applied = True
    run.has_more = len(items) > page * limit
    return items[(page - 1) * limit : page * limit], run.has_more


# endregion
# region remembered picks


def _path():
    return os.path.join(g.ADDON_USERDATA_PATH, "list_picks.json")


def list_id(params):
    """The same list has the same id on every page and whatever is picked for it"""
    from resources.lib.gui.mdblistMenus import _FILTER_KEYS

    drop = set(_VIEW_PARAMS) | {PICKED, MEDIA} | set(_FILTER_KEYS)
    kept = {k: v for k, v in params.items() if k not in drop}
    args = kept.get("action_args")
    if args is not None:
        if isinstance(args, str):
            args = tools.deconstruct_action_args(args)  # the same value however often it was encoded (search history: twice)
        kept["action_args"] = args if isinstance(args, str) else json.dumps(args, sort_keys=True)
    return parse.urlencode(sorted(kept.items()))


def _load():
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def _save(key, half, value):
    """Keep or forget one half ("sort" / "genre") of one list's picks"""
    data = _load()
    entry = data.pop(key, {})
    if value:
        entry[half] = value
    else:
        entry.pop(half, None)
    if entry:
        data[key] = entry  # newest last
    while len(data) > MAX_SAVED:
        data.pop(next(iter(data)))
    temp = f"{_path()}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        for attempt in range(10):
            try:
                os.replace(temp, _path())
                return
            except PermissionError:  # Windows: another process is reading it
                if attempt == 9:
                    raise
                time.sleep(0.05)
    except OSError as error:
        g.log(f"List picks could not be saved: {error}", "warning")


# endregion
# region menu entries and the pick dialogs


def _media_of(content_type):
    return "movies" if content_type in (g.CONTENT_MOVIE, "movies") else "shows"


def _picked_address():
    return "&".join(p for p in g.PARAM_STRING.split("&") if p and not p.startswith("page="))


def _action_url(action, media):
    return g.create_url(g.BASE_URL, {"action": action, PICKED: _picked_address(), MEDIA: media})


def menu_entries(content_type):
    """[(label, command)] for the titles of this list: Genre above Sort by, each only with its switch on"""
    if not _run.registered or content_type not in (g.CONTENT_MOVIE, g.CONTENT_SHOW) or not browsing():
        return []
    media = _media_of(content_type)
    entries = []
    if _switch(SWITCH_GENRE):
        entries.append((g.get_language_string(515, addon=False), f'RunPlugin("{_action_url("pickListGenre", media)}")'))
    if _switch(SWITCH_SORT):
        entries.append((g.get_language_string(STRING_SORT_BY), f'RunPlugin("{_action_url("pickListSort", media)}")'))
    return entries


def _pick(half, param, none, heading, keys, labels, first):
    """The dialog for one half. keys and labels are the choices after "first" """
    params = dict(parse.parse_qsl(g.REQUEST_PARAMS.get(PICKED) or ""))
    if not _registered(params):
        return
    remember = _switch(REMEMBER)
    now = params.get(param)
    if now is None and remember:
        now = (_load().get(list_id(params)) or {}).get(half)
    now = now if now in keys else None
    chosen = xbmcgui.Dialog().select(
        f"{g.ADDON_NAME}: {heading}", [g.get_language_string(first)] + labels, preselect=keys.index(now) + 1 if now else 0
    )
    if chosen == -1:
        return
    key = keys[chosen - 1] if chosen else None
    if remember:
        _save(list_id(params), half, key)
    if key == now:
        return
    params.pop("page", None)
    params[param] = key or none
    reopen(params)


def pick_genre():
    media = g.REQUEST_PARAMS.get(MEDIA)
    table = dict(_BOTH, **(_MOVIES if media == "movies" else _SHOWS))
    choices = sorted(((g.get_language_string(string), slug) for slug, string in table.items()), key=lambda c: c[0].lower())
    _pick(
        "genre", GENRE_PARAM, NO_GENRE, g.get_language_string(515, addon=False), [c[1] for c in choices], [c[0] for c in choices], STRING_ALL
    )


def pick_sort():
    picked = dict(parse.parse_qsl(g.REQUEST_PARAMS.get(PICKED) or ""))
    keys = [k for k in SORTS if k not in ADDED_SORTS or picked.get("action") in ADDED]
    labels = [g.get_language_string(SORTS[k][0]) for k in keys]
    _pick("sort", SORT_PARAM, NO_SORT, g.get_language_string(STRING_SORT_BY), keys, labels, STRING_DEFAULT)


def failed():
    """An error ended the run: the list's own "nothing to show" handling applies, not the genre row"""
    _run.read_ok = False


def empty_row(content_type=None):
    """(label, params, context menu) for the one row of a list the genre left empty, else None. Never a dead end: it reopens the picker"""
    run = _run
    if not (run.registered and run.genre and run.read_ok):
        return None
    media = _media_of(content_type) if content_type else ("shows" if "show" in str(run.action).lower() else "movies")
    content = g.CONTENT_MOVIE if media == "movies" else g.CONTENT_SHOW
    label = g.get_language_string(STRING_NONE_CHECKED if run.partial else STRING_NONE).format(g.get_language_string(GENRES[run.genre]))
    params = {"action": "pickListGenre", PICKED: _picked_address(), MEDIA: media, "is_folder": False}
    return label, params, menu_entries(content)


# endregion
# region showing the list again, so that Back goes where it went before


def _prop(name, value=None):
    window = xbmcgui.Window(10000)
    if value is None:
        return window.getProperty(name)
    if value:
        window.setProperty(name, value)
    else:
        window.clearProperty(name)


def _query(address):
    return dict(parse.parse_qsl(str(address or "").partition("?")[2]))


def note_opened():
    """For every directory shown (menus too, or the mark would go stale): remember the address the Videos window was opened with"""
    if (_switch(SWITCH_SORT) or _switch(SWITCH_GENRE)) and browsing():
        _note_opened()


def _note_opened():
    folder = xbmc.getInfoLabel("Container.FolderPath") or ""
    own = f"?{g.PARAM_STRING}"
    last = _prop(_LAST)
    _prop(_LAST, own)
    if not folder.startswith(g.BASE_URL):
        _prop(_START, "")  # came in from another add-on or from Kodi's own lists
        return
    if _query(folder) != _query(own) or (xbmc.getInfoLabel("Container.NumItems") or "0") not in ("", "0"):
        return  # opened from another of these lists, or a refresh
    if last == own:
        return  # back from a video or another window, or the window was reopened where it was left
    _prop(_START, folder)


def opened_directly():
    """The list on screen (any page of it) is the one the Videos window was opened with"""
    start, folder = _prop(_START), xbmc.getInfoLabel("Container.FolderPath")
    if not start or not folder:
        return False
    if xbmcgui.Window(10000).getProperty("BaseWindow"):  # Bingie's own: closing the window would open its information dialog again
        return False
    same = [{k: v for k, v in _query(i).items() if k not in _VIEW_PARAMS} for i in (start, folder)]
    return start == folder or same[0] == same[1]


def reopen(params):
    """Show the list with the picks in params in place of the one on screen"""
    path = g.create_url(g.BASE_URL, dict(params))
    if not xbmc.getCondVisibility("Window.IsVisible(MyVideoNav.xml)"):
        xbmc.executebuiltin(f'ActivateWindow(Videos,"{path}",return)')
        return
    # Back leaves the window only from its start address, so a list the window was opened with moves that address along.
    # Not to the start address itself: Kodi would reopen the window on the page it was left on
    if opened_directly() and _query(path) != _query(_prop(_START)):
        _prop(_REPLACE, "")
        _prop(_START, path)
        xbmc.executebuiltin(f'ReplaceWindow(Videos,"{path}",return)')
        return
    _prop(_REPLACE, f"{time.time()}|{path.partition('?')[2]}")
    xbmc.executebuiltin(f'Container.Update("{path}")')  # never ",replace": that wipes Kodi's history, so Back would go to the root


def take_replace():
    """True once, for the listing a pick has just asked for, so Back still goes where it went before"""
    if g.PLUGIN_HANDLE >= 0 and _run.replacing:
        return True
    value = _prop(_REPLACE)
    if not value or g.PLUGIN_HANDLE < 0:
        return False
    stamp, _, query = value.partition("|")
    try:
        old = time.time() - float(stamp) > 30
    except ValueError:
        old = True
    if old:
        _prop(_REPLACE, "")
        return False
    if _query(f"?{query}") != _query(f"?{g.PARAM_STRING}"):
        return False
    _prop(_REPLACE, "")
    _run.replacing = True
    return True


def keep_fresh():
    """Kodi must not keep a copy of this page. A saved copy is shown without running the add-on, so a pick made again would not take
    the old list's place (Back then steps through old picks), and with Remember on any address can show a different pick next time"""
    if not (_run.registered and (_switch(SWITCH_SORT) or _switch(SWITCH_GENRE))):
        return False
    named = _query(f"?{g.PARAM_STRING}")
    return _switch(REMEMBER) or SORT_PARAM in named or GENRE_PARAM in named


# endregion
