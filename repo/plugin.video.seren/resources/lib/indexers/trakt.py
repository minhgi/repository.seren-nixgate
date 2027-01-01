import hashlib
import threading
import time
from functools import cached_property
from functools import wraps
from urllib import parse

import xbmc
import xbmcaddon
import xbmcgui

from . import valid_id_or_none
from resources.lib.common import tools
from resources.lib.database.cache import use_cache
from resources.lib.indexers.apibase import ApiBase
from resources.lib.indexers.apibase import handle_single_item_or_list
from resources.lib.modules.exceptions import AuthFailure
from resources.lib.modules.exceptions import RanOnceAlready
from resources.lib.modules.global_lock import GlobalLock
from resources.lib.modules import account_rows, account_window, api_limit
from resources.lib.modules.globals import g
from resources.lib.modules.settings_cache import _fresh_addon

CLOUDFLARE_ERROR_MSG = "Service Unavailable - Cloudflare error"


class _Headers(dict):
    """Case-insensitive read access to the response headers (keys are stored lower case)."""

    def __getitem__(self, key):
        return super().__getitem__(str(key).lower())

    def __contains__(self, key):
        return super().__contains__(str(key).lower())

    def get(self, key, default=None):
        return super().get(str(key).lower(), default)


class _CachedResponse:
    """What Seren reads from a cached Trakt page (status, headers, body) without holding a requests.Response:
    loading a cached requests.Response imports `requests` (and urllib3), a large share of the time a cached list took."""

    __slots__ = ("status_code", "headers", "content", "url")

    def __init__(self, status_code, headers, content, url):
        self.status_code = status_code
        self.headers = _Headers((str(k).lower(), v) for k, v in dict(headers).items())
        self.content = content
        self.url = url

    @classmethod
    def from_response(cls, response):
        if response is None:
            return None
        return cls(response.status_code, response.headers, response.content, response.url)

    @property
    def ok(self):
        return self.status_code < 400

    def __bool__(self):
        return self.ok

    def json(self):
        import json

        return json.loads(self.content)

TRAKT_STATUS_CODES = {
    200: "Success",
    201: "Success - new resource created (POST)",
    204: "Success - no content to return (DELETE)",
    400: "Bad Request - request couldn't be parsed",
    401: "Unauthorized - OAuth must be provided",
    403: "Forbidden - invalid API key or unapproved app",
    404: "Not Found - method exists, but no record found",
    405: "Method Not Found - method doesn't exist",
    409: "Conflict - resource already created",
    412: "Precondition Failed - use application/json content type",
    420: "Limit Exceeded - reached max allowed items (e.g. Favorites cap)",
    422: "Unprocessable Entity - validation errors",
    423: "Locked User Account - Contact Trakt support",
    426: "VIP Only - user must upgrade to VIP",
    429: "Rate Limit Exceeded",
    500: "Server Error - please open a support issue",
    502: "Service Unavailable - server overloaded (try again in 30s)",
    503: "Service Unavailable - server overloaded (try again in 30s)",
    504: "Service Unavailable - server overloaded (try again in 30s)",
    520: CLOUDFLARE_ERROR_MSG,
    521: CLOUDFLARE_ERROR_MSG,
    522: CLOUDFLARE_ERROR_MSG,
    524: CLOUDFLARE_ERROR_MSG,
    530: CLOUDFLARE_ERROR_MSG,
}


def _log_connection_error(args, kwarg, e):
    g.log(f"Connection Error to Trakt: {args} - {kwarg}", "error")
    g.log(e, "error")


def _connection_failure_dialog():
    if (
        g.get_float_setting("general.trakt.failure.timeout") + (2 * 60 * (60 * 60)) < time.time()
        and not xbmc.Player().isPlaying()
    ):
        xbmcgui.Dialog().notification(g.ADDON_NAME, g.get_language_string(30024).format("Trakt"))
        g.set_setting("general.trakt.failure.timeout", str(time.time()))


def _reset_trakt_auth(notify=True):
    settings = ["trakt.refresh", "trakt.auth", "trakt.expires", "trakt.username"]
    for i in settings:
        g.clear_setting(i)
    if notify and g.get_bool_setting("general.watchAccountNotifications", True):
        xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30536))


def trakt_guard_response(func):
    """
    Decorator for Trakt API requests, handles retries and error responses
    :param func:
    :return:
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        """
        Wrapper method for decorator
        :param args: method args
        :param kwargs: method kwargs
        :return:
        """
        method_class = args[0]
        method_class._load_settings()
        import requests
        from resources.lib.indexers.limit_session import LimitPaused

        try:
            response = func(*args, **kwargs)
            if response.status_code in [200, 201, 204]:
                return response

            if response.status_code == 400 and response.url in _OAUTH_DEVICE_TOKEN_URLS:
                return response
            if response.status_code in (400, 401) and len(args) > 1 and str(args[1]).strip("/") == "oauth/token":
                return response  # a renewal: try_refresh_token decides what the refusal means for the login

            if response.status_code == 403:
                # a refused request (a block, a wrong app key) says nothing about the login: it is kept
                g.log(f"Trakt: request refused (HTTP 403), login kept: {response.url}", "error")
                g.cancel_directory()
                return None

            if response.status_code == 401:
                used_token = method_class.access_token
                try:
                    with GlobalLock("trakt.oauth", run_once=True, check_sum=used_token) as lock:
                        if method_class.refresh_token is not None:
                            method_class.try_refresh_token(True)
                            if method_class.refresh_token is not None and method_class.access_token == used_token:
                                lock.allow_rerun()  # the login was kept but not renewed: a later request may try again
                        if method_class.refresh_token is None and method_class.username is not None:
                            if g.get_bool_setting("general.watchAccountNotifications", True):
                                xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30340))
                except RanOnceAlready:
                    method_class._load_settings()  # renewed by another thread: retry with its login
                if method_class.refresh_token is not None:
                    return func(*args, **kwargs)

            if response.status_code == 423:
                xbmcgui.Dialog().notification(g.ADDON_NAME, TRAKT_STATUS_CODES.get(response.status_code))
                g.log(
                    "Locked User Account - Contact Trakt support",
                    "error",
                )

            g.log(
                f"Trakt returned a {response.status_code} "
                f"({TRAKT_STATUS_CODES.get(response.status_code, '*Unknown status code*')}): "
                f"while requesting {response.url}",
                "error",
            )

            return response
        except AuthFailure:
            raise  # signed out, already said: no "cannot reach Trakt" pop-up
        except LimitPaused:
            raise  # its own notice has been shown (modules/api_limit.py): no "cannot reach Trakt" pop-up
        except requests.exceptions.ConnectionError as e:
            _log_connection_error(args, kwargs, e)
            raise
        except Exception as e:
            _connection_failure_dialog()
            _log_connection_error(args, kwargs, e)
            raise

    return wrapper


# Seren's own Trakt app ("Seren for Kodi", registered 2026-12-01 on the maintainer's Trakt developer account, GitHub linked); it has no client secret.
# This is the PRODUCTION app (granted 2026-12-01); the Development app of the same name only allows its owner and 16 invited people.
TRAKT_CLIENT_ID = "u4ss4r2mFxzXNktzkcZ9DdaLqzV0auaYDlqlIBTCg_Q"
_GONE_CLIENT_ID = "264f8ecd14c879e372548c61545f1d27ff56fccfc043c4fa2a49346df4b6e36f"  # the shared app that was deleted
_DEV_CLIENT_ID = "z1yQtWkeJj6CwT4rXrDeCXMkqnZVf51rwlB_WzVVGaQ"  # the Development app (3.9.277-3.9.278)
_RETIRED_CLIENT_IDS = (_GONE_CLIENT_ID, _DEV_CLIENT_ID)  # a stored copy of one of them, and any login made with it, is dropped on load
_OAUTH_DEVICE_TOKEN_URLS = ("https://auth.trakt.tv/oauth/device/token", "https://api.trakt.tv/oauth/device/token")
REFRESH_BACKOFF = 300  # seconds without a new renewal after one that failed but was not a refusal
BACKOFF_KEY = "trakt.refresh.backoff"
REFUSED_KEY = "trakt.refresh.refused"  # "<fingerprint>|<time>": first refusal of a login while Account Manager was starting
PROBLEM_KEY = "trakt.refresh.problem"  # fingerprint of the login a "problem with your authorization" notice was shown for
# Home window properties of Account Manager
AM_RUN_PROP = "accountmgr.trakt.renew.running"  # start time of a run that renews this login and writes it here
AM_RUN_STALE = 120  # Account Manager ignores a run older than this, so does Seren
AM_WAIT = 25  # longest wait for such a run
AM_START_PROP = "accountmgr.trakt.repair"  # "starting" until its start-up renewal (which sets no AM_RUN_PROP) has been written here
AM_START_LIMIT = 600  # a refused login is kept no longer than this because of it
AM_ID = "script.module.accountmgr"
AM_ASK = f"RunScript({AM_ID},action=traktRenew)"  # its 6-hourly check, now: takes over TMDb Helper's login if newer and saves it here
AM_ASK_WAIT = 30  # seconds for that login to arrive; Account Manager does not say when it has nothing to send
ASKED_KEY = "trakt.refresh.asked"  # fingerprint of the refused login Account Manager was asked about

class TraktAPI(ApiBase):
    """
    Class to handle interactions with Trakt API
    """

    ApiUrl = "https://api.trakt.tv/"
    AuthUrl = "https://auth.trakt.tv/"  # every oauth/... route (device code, token, refresh, revoke) lives here; Trakt enforces it from 2027-02-01

    username_setting_key = "trakt.username"

    TranslationNormalization = [
        ("title", ("title", "originaltitle", "sorttitle"), None),
        ("language", "language", None),
        ("overview", ("plot", "plotoutline"), None),
    ]

    ReleaseNormalization = [
        ("country", "country", lambda c: c.upper()),
        ("release_date", "release_date", lambda rd: g.validate_date(rd)),
        ("release_type", "release_type", None),
        ("certification", "mpaa", None),
    ]

    UserRatingNormalization = [
        (
            "rating",
            "user_rating",
            lambda t: tools.safe_round(tools.get_clean_number(t), 2),
        ),
        ("rated_at", "rated_at", lambda t: g.validate_date(t)),
    ]

    PlayBackNormalization = [
        ("progress", "percentplayed", None),
        ("paused_at", "paused_at", lambda t: g.validate_date(t)),
        ("id", "playback_id", None),
    ]

    PlayBackHistoryNormalization = [
        ("action", "action", None),
        ("watched_at", "watched_at", lambda t: g.validate_date(t)),
        ("id", "playback_id", None),
    ]

    CalendarNormalization = [("first_aired", "first_aired", lambda t: g.validate_date(t))]

    Normalization = tools.extend_array(
        [
            ("certification", "mpaa", None),
            ("genres", "genre", None),
            (("ids", "imdb"), ("imdbnumber", "imdb_id"), lambda i: valid_id_or_none(i)),
            (("ids", "trakt"), "trakt_id", None),
            (("ids", "slug"), "trakt_slug", None),
            (("ids", "tvdb"), "tvdb_id", lambda i: valid_id_or_none(i)),
            (("ids", "tmdb"), "tmdb_id", lambda i: valid_id_or_none(i)),
            ("playback_id", "playback_id", None),
            (("show", "ids", "trakt"), "trakt_show_id", None),
            ("network", "studio", lambda n: [n]),
            ("runtime", "duration", lambda d: d * 60),
            ("progress", "percentplayed", None),
            ("percentplayed", "percentplayed", None),
            ("updated_at", "dateadded", lambda t: g.validate_date(t)),
            ("last_updated_at", "dateadded", lambda t: g.validate_date(t)),
            ("last_watched_at", "last_watched_at", lambda t: g.validate_date(t)),
            ("watched_at", "watched_at", lambda t: g.validate_date(t)),
            ("paused_at", "paused_at", lambda t: g.validate_date(t)),
            (
                "rating",
                "rating",
                lambda t: tools.safe_round(tools.get_clean_number(t), 2),
            ),
            ("votes", "votes", lambda t: tools.get_clean_number(t)),
            (
                None,
                "rating.trakt",
                (
                    ("rating", "votes"),
                    lambda r, v: {
                        "rating": tools.safe_round(tools.get_clean_number(r), 2),
                        "votes": tools.get_clean_number(v),
                    },
                ),
            ),
            ("tagline", "tagline", None),
            (
                "trailer",
                "trailer",
                lambda t: tools.youtube_url.format(t.split("?v=")[-1]) if t else None,
            ),
            ("type", "mediatype", lambda t: t if "show" not in t else "tvshow"),
            ("available_translations", "available_translations", None),
            ("score", "score", None),
            ("action", "action", None),
            ("added", "added", None),
            ("rank", "rank", None),
            ("listed_at", "listed_at", None),
            (
                "country",
                "country_origin",
                lambda t: t.upper() if t is not None else None,
            ),
            ("user_rating", "user_rating", None),
            ("rated_at", "rated_at", None),
        ],
        TranslationNormalization,
    )

    MoviesNormalization = tools.extend_array(
        [
            ("plays", "playcount", None),
            ("year", "year", None),
            ("released", ("premiered", "aired"), lambda t: g.validate_date(t)),
            ("collected_at", "collected_at", lambda t: g.validate_date(t)),
        ],
        Normalization,
    )

    ShowNormalization = tools.extend_array(
        [
            ("status", "status", None),
            ("status", "is_airing", lambda t: not t == "ended"),
            ("title", "tvshowtitle", None),
            ("first_aired", "year", lambda t: g.validate_date(t)[:4] if g.validate_date(t) else None),
            (
                "first_aired",
                ("premiered", "aired"),
                lambda t: g.validate_date(t),
            ),
            ("last_collected_at", "last_collected_at", lambda t: g.validate_date(t)),
            ("reset_at", "reset_at", lambda t: g.validate_date(t)),
        ],
        Normalization,
    )

    SeasonNormalization = tools.extend_array(
        [
            ("number", ("season", "sortseason"), None),
            ("episode_count", "episode_count", None),
            ("aired_episodes", "aired_episodes", None),
            ("first_aired", "year", lambda t: g.validate_date(t)[:4] if g.validate_date(t) else None),
            (
                "first_aired",
                ("premiered", "aired"),
                lambda t: g.validate_date(t),
            ),
            ("last_collected_at", "last_collected_at", lambda t: g.validate_date(t)),
        ],
        Normalization,
    )

    EpisodeNormalization = tools.extend_array(
        [
            ("number", ("episode", "sortepisode"), None),
            ("season", ("season", "sortseason"), None),
            ("collected_at", "collected", lambda t: 1),
            ("plays", "playcount", None),
            ("first_aired", "year", lambda t: g.validate_date(t)[:4] if g.validate_date(t) else None),
            (
                "first_aired",
                ("premiered", "aired"),
                lambda t: g.validate_date(t),
            ),
            ("collected_at", "collected_at", lambda t: g.validate_date(t)),
        ],
        Normalization,
    )

    ListNormalization = [
        ("updated_at", "dateadded", lambda t: g.validate_date(t)),
        (("ids", "trakt"), "trakt_id", None),
        (("ids", "slug"), "slug", None),
        ("sort_by", "sort_by", None),
        ("sort_how", "sort_how", None),
        (("user", "ids", "slug"), "username", None),
        ("name", ("name", "title"), None),
        ("type", "mediatype", None),
    ]

    MixedEpisodeNormalization = [
        (("show", "ids", "trakt"), "trakt_show_id", None),
        (("episode", "ids", "trakt"), "trakt_id", None),
    ]

    MixedSeasonNormalization = [
        (("show", "ids", "trakt"), "trakt_show_id", None),
        (("season", "ids", "trakt"), "trakt_id", None),
    ]

    MetaNormalization = {
        "movie": MoviesNormalization,
        "list": ListNormalization,
        "show": ShowNormalization,
        "season": SeasonNormalization,
        "episode": EpisodeNormalization,
        "mixedepisode": MixedEpisodeNormalization,
        "mixedseason": MixedSeasonNormalization,
        "playback": PlayBackNormalization,
        "playbackhistory": PlayBackHistoryNormalization,
        "user_rating": UserRatingNormalization,
        "calendar": CalendarNormalization,
        "releases": ReleaseNormalization,
    }

    MetaObjects = ("movie", "tvshow", "show", "season", "episode", "list")

    MetaCollections = ("movies", "shows", "seasons", "episodes", "cast")

    def __init__(self):
        self.access_token = None
        self.refresh_token = None
        self.token_expires = 0
        self.username = None
        self._load_settings()
        self.redirect_uri = "urn:ietf:wg:oauth:2.0:oob"
        self.try_refresh_token()
        self.language = g.get_language_code()
        self.country = g.get_language_code(True).split("-")[-1].lower()

    @cached_property
    def meta_hash(self):
        return tools.md5_hash((self.language, self.ApiUrl, self.username))

    @cached_property
    def trakt_db(self):
        from resources.lib.database import trakt_sync

        return trakt_sync.TraktSyncDatabase()

    @cached_property
    def session(self):
        import requests
        from resources.lib.indexers import limit_session

        session = requests.Session()
        limit_session.mount(session, [429, 500, 502, 503, 504, 520, 521, 522, 524, 530])
        return session

    # region Auth
    def _endpoint(self, url):
        """Full URL of a request: oauth/... routes go to the auth host, everything else to the API host"""
        return parse.urljoin(self.AuthUrl if url.lstrip("/").startswith("oauth/") else self.ApiUrl, url)

    def _secret_data(self):
        """The app has no client secret (PKCE style app): send one only when a user-supplied one is stored"""
        return {"client_secret": self.client_secret} if self.client_secret else {}

    def _get_headers(self):
        headers = {
            "Content-Type": "application/json",
            "trakt-api-key": self.client_id,
            "trakt-api-version": "2",
            "User-Agent": g.USER_AGENT,
        }
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def revoke_auth(self):
        """
        Revokes current authorisation if present
        :return:
        """
        post_data = {"token": self.access_token, "client_id": self.client_id, **self._secret_data()}
        if self.access_token:
            url = "oauth/revoke"
            self.post(url, post_data)
        _reset_trakt_auth(notify=False)
        self.access_token = None
        self.refresh_token = None
        self.token_expires = 0
        self.username = None
        xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30021))

    def auth(self):
        """
        Performs OAuth with Trakt
        :return: None
        """
        self.username = None
        response = self.post("oauth/device/code", data={"client_id": self.client_id})
        if not response.ok:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30162))
            return
        try:
            response = response.json()
            user_code = response["user_code"]
            device = response["device_code"]
            interval = int(response["interval"])
            token_ttl = int(response["expires_in"])
        except (KeyError, ValueError):
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30023))
            raise

        tools.copy2clip(user_code)

        verification_url = response.get("verification_url") or "https://auth.trakt.tv/activate"
        qr_image = tools.make_code_qr(f"{verification_url}/{user_code}", "trakt_qr.png")

        from resources.lib.gui.windows.qr_auth_window import QRAuthWindow

        window = QRAuthWindow("qr_auth_window.xml", g.ADDON_PATH)
        window.set_title(g.get_language_string(30022))
        window.set_qr_image(qr_image)
        window.set_details(
            g.get_language_string(30018).format(verification_url),
            g.get_language_string(30019).format(user_code),
        )
        window_thread = threading.Thread(target=window.doModal)
        window_thread.start()

        failed = False
        try:
            while not failed and self.username is None and token_ttl > 0 and not window.canceled_by_user:
                xbmc.sleep(1000)
                if token_ttl % interval == 0:
                    failed = self._auth_poll(device)
                minutes, seconds = divmod(max(token_ttl, 0), 60)
                window.set_status(f"{minutes:02d}:{seconds:02d}")
                token_ttl -= 1
        finally:
            window.close()
            window_thread.join(5)
            del window

        if not failed and self.username:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30273))
            self._sync_trakt_user_data_if_required()

    def _auth_poll(self, device):
        response = self.post(
            "oauth/device/token",
            data={
                "code": device,
                "client_id": self.client_id,
                **self._secret_data(),
            },
        )
        if response.status_code == 200:
            return self._auth_success(response)
        elif response.status_code in [404, 410]:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30023))
            return True
        elif response.status_code == 409:
            return True
        elif response.status_code == 429:
            xbmc.sleep(1 * 1000)
        return False

    def _auth_success(self, response):
        response = response.json()
        self._save_settings(response)
        username = self.get_username()
        self.username = username
        g.set_setting(self.username_setting_key, username)
        return False

    def _sync_trakt_user_data_if_required(self):
        # Synchronise Trakt Database with new user
        from resources.lib.database.trakt_sync import activities

        database = activities.TraktSyncDatabase()
        if database.activities["trakt_username"] != self.username:
            database.clear_user_information(bool(database.activities["trakt_username"]))
            database.flush_activities(False)
            database.set_trakt_user(self.username)
            xbmc.executebuiltin(f'RunPlugin("{g.BASE_URL}?action=syncTraktActivities")')

    def try_refresh_token(self, force=False):
        """
        Attempts to refresh current Trakt Auth Token. The login is removed only when Trakt refuses the refresh token that is
        still the saved one; any other failure keeps it and waits before the next try.
        :param force: Set to True to force refresh
        :return: None
        """
        if not self.refresh_token:
            return
        if not force and self.token_expires > float(time.time()):
            return

        if (g.get_float_runtime_setting(BACKOFF_KEY) or 0) > time.time():
            return

        seen = self.access_token
        try:
            lock = GlobalLock(self.__class__.__name__, True, seen)
            with lock:
                if (g.get_float_runtime_setting(BACKOFF_KEY) or 0) > time.time():
                    lock.allow_rerun()  # it failed in another thread while this one waited: not done, but not now
                    return
                # Account Manager and TMDb Helper renew this login too, and Trakt then refuses the older refresh token: what
                # counts is the login saved now, not the one this object (or the settings cache) holds
                renewal_over = self._wait_for_account_manager()
                stored = self._stored_login()
                if not stored[3]:
                    self._keep_login(lock, "the settings file cannot be read", 30)
                    return
                if not stored[1] or (stored[0] and stored[0] != seen) or (not force and stored[2] > time.time()):
                    g.log("Trakt login was changed elsewhere - using the saved one")
                    self._adopt_stored_login(lock, stored)
                    return
                if not renewal_over:
                    self._keep_login(lock, "Account Manager is still renewing the login", 30)
                    return
                sent = stored[1]
                g.log("Trakt Token requires refreshing...")
                try:
                    response = self.post(
                        "/oauth/token",
                        {
                            "refresh_token": sent,
                            "client_id": self.client_id,
                            **self._secret_data(),
                            "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                            "grant_type": "refresh_token",
                        },
                    )
                except Exception:
                    self._keep_login(lock, "no answer")
                    raise
                status = None if response is None else response.status_code
                data = self._reply_json(response)
                if status in (200, 201) and data.get("access_token"):
                    self._save_settings(data)
                    self._check_rotated_login_saved(sent)
                    g.log("Refreshed Trakt Token")
                    return
                refused = status in (400, 401) and data.get("error") == "invalid_grant"
                # a run that started while the request was out may still be writing the new login
                renewal_over = self._wait_for_account_manager() if refused else True
                stored = self._stored_login()
                if stored[3] and (stored[1] != sent or (stored[0] and stored[0] != seen)):
                    g.log("Trakt login was changed elsewhere during the renewal - using the saved one")
                    self._adopt_stored_login(lock, stored)
                    return
                if not refused:
                    self._keep_login(lock, "no usable reply" if status is None else f"HTTP {status}")
                    if status in (400, 401):
                        self._notify_problem(sent)
                    return
                if not stored[3]:
                    self._keep_login(lock, "refused, but the saved login cannot be read")
                    return
                if not renewal_over or self._account_manager_starting(sent):
                    self._keep_login(lock, "refused, but Account Manager may be about to save a newer login", 30)
                    return
                newer, decided = self._ask_account_manager(seen, sent)
                if newer:
                    g.log("Trakt login was renewed elsewhere - using the one Account Manager sent")
                    self._adopt_stored_login(lock, newer)
                    return
                if not decided:
                    self._keep_login(lock, "refused, and Account Manager cannot be asked yet or has not finished", 30)
                    return
                g.log("Trakt signed out: the refresh token was refused (invalid_grant)", "warning")
                self.access_token = self.refresh_token = self.username = None
                self.token_expires = 0
                _reset_trakt_auth()
                raise AuthFailure("Unable to refresh Trakt auth")
        except RanOnceAlready:
            self._load_settings()
            return

    @staticmethod
    def _keep_login(lock, reason, pause=REFRESH_BACKOFF):
        g.set_runtime_setting(BACKOFF_KEY, time.time() + pause)
        lock.allow_rerun()
        g.log(f"Trakt token refresh: {reason}, login kept", "warning")

    @staticmethod
    def _reply_json(response):
        """The reply body as a dict; {} when there is no reply or the body is not a JSON object."""
        if response is None:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _fingerprint(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]

    def _notify_problem(self, sent):
        """Trakt rejected the renewal for another reason than the login itself: say so once per login."""
        mark = self._fingerprint(sent)
        if g.get_runtime_setting(PROBLEM_KEY) == mark:
            return
        g.set_runtime_setting(PROBLEM_KEY, mark)
        if g.get_bool_setting("general.watchAccountNotifications", True):
            xbmcgui.Dialog().notification(g.ADDON_NAME, g.get_language_string(30340))

    @staticmethod
    def _wait_for_account_manager():
        """Account Manager renews this login from another process; until the new one is written here, the one saved here is
        refused. Returns False when it is still at it after AM_WAIT seconds."""
        deadline = time.monotonic() + AM_WAIT
        while True:
            try:
                started = float(xbmcgui.Window(10000).getProperty(AM_RUN_PROP) or 0)
            except (TypeError, ValueError):
                return True
            if not started or not 0 <= time.time() - started < AM_RUN_STALE:
                return True
            if time.monotonic() >= deadline or g.wait_for_abort(0.25):
                return False

    def _account_manager_starting(self, sent):
        """True while Account Manager's start-up renewal has yet to be written here, for AM_START_LIMIT at most per login."""
        if xbmcgui.Window(10000).getProperty(AM_START_PROP) != "starting":
            return False
        mark, _, since = str(g.get_runtime_setting(REFUSED_KEY) or "").partition("|")
        if mark != self._fingerprint(sent):
            g.set_runtime_setting(REFUSED_KEY, f"{self._fingerprint(sent)}|{int(time.time())}")
            return True
        return time.time() - int(since or 0) < AM_START_LIMIT

    def _ask_account_manager(self, seen, sent):
        """TMDb Helper may have renewed this login first, and Account Manager passes that on only every 6 hours: ask it to do so
        now, once per refused login, and wait. Returns (the newer saved login or None, False when it is too early to sign out)."""
        mark = self._fingerprint(sent)
        if g.get_runtime_setting(ASKED_KEY) == mark:
            return None, True
        try:
            if xbmcaddon.Addon(AM_ID).getSetting("sync.tk.service") != "true":
                return None, True  # its Trakt sync is off: the request would do nothing
        except RuntimeError:
            return None, True  # not installed, or disabled
        if xbmc.getCondVisibility("Window.IsVisible(addonsettings)"):
            return None, False  # Account Manager skips its run while a settings window is open: ask at the next refusal
        g.set_runtime_setting(ASKED_KEY, mark)
        g.log("Trakt refused the login - asking Account Manager for a newer one")
        xbmc.executebuiltin(AM_ASK)
        deadline = time.monotonic() + AM_ASK_WAIT
        while time.monotonic() < deadline:
            if g.wait_for_abort(0.5):
                return None, False
            stored = self._stored_login()
            if stored[3] and stored[0] != seen and stored[1] != sent:  # both: each value is saved on its own
                return stored, True
        renewal_over = self._wait_for_account_manager()  # near its expiry Account Manager renews the login itself
        stored = self._stored_login()
        if stored[3] and (stored[1] != sent or (stored[0] and stored[0] != seen)):
            return stored, True
        return None, renewal_over and stored[3]

    @staticmethod
    def _stored_login():
        """The Trakt login saved in Kodi right now - (access token, refresh token, expiry, readable) - read straight from the
        file, not through Seren's settings cache. readable is False, with no login, while settings.xml is being written."""
        addon, whole = _fresh_addon()
        if not whole:
            return None, None, 0.0, False
        try:
            expires = float(addon.getSetting("trakt.expires") or 0)
        except ValueError:
            expires = 0.0
        return addon.getSetting("trakt.auth") or None, addon.getSetting("trakt.refresh") or None, expires, True

    def _adopt_stored_login(self, lock, stored):
        self.access_token, self.refresh_token, self.token_expires = stored[:3]
        if not self.refresh_token:
            self.username = None
        g.SETTINGS_CACHE.clear_cache()  # every request loads the login from the cache, which may still hold the old one
        lock.allow_rerun()  # nothing was renewed: this login still has its own renewal to come

    def _check_rotated_login_saved(self, sent):
        """Trakt has just replaced the refresh token. A save made while settings.xml was being written is dropped, so save
        again while the file still holds the token that was sent (never over a newer login from elsewhere)."""
        access, refresh, expires = self.access_token, self.refresh_token, self.token_expires
        for _ in range(5):
            stored = self._stored_login()
            if stored[3]:
                if stored[0] == access and stored[1] == refresh:  # each value is saved on its own: check both
                    return
                if stored[1] not in (sent, refresh):
                    return  # a newer login, or a sign-out, from elsewhere
            time.sleep(0.5)
            addon, whole = _fresh_addon()  # not g.set_setting: Seren's cache already holds these values and would skip them
            if whole:
                addon.setSetting("trakt.auth", access)
                addon.setSetting("trakt.refresh", refresh)
                addon.setSetting("trakt.expires", str(int(expires)))
        g.log("Trakt login did NOT save - authorize again if Trakt stops working", "warning")

    # endregion

    # region settings
    def _save_settings(self, response):
        if "access_token" in response:
            g.set_setting("trakt.auth", response["access_token"])
            self.access_token = response["access_token"]
        if "refresh_token" in response:
            g.set_setting("trakt.refresh", response["refresh_token"])
            self.refresh_token = response["refresh_token"]
        if "expires_in" in response and "created_at" in response:
            g.set_setting("trakt.expires", str(response["created_at"] + response["expires_in"]))
            self.token_expires = float(response["created_at"] + response["expires_in"])

    def _load_settings(self):
        stored_id = g.get_setting("trakt.clientid", "") or ""
        self.client_secret = g.get_setting("trakt.secret", "")
        has_login = bool(g.get_setting("trakt.auth"))
        if stored_id in _RETIRED_CLIENT_IDS or (not stored_id and has_login):
            # The stored id belongs to an app that is gone (deleted, or the Development app) or, when empty with a login present, the login was
            # made with the default id of an earlier build. A login only refreshes with the id that made it, so it is dropped and the user
            # signs in again (once). It must not stay: Account Manager would adopt it as a login of the current app.
            if has_login:
                g.log("Trakt: the saved login was made with a retired Trakt app id - removing it, sign in again", "warning")
                _reset_trakt_auth(notify=False)
            self.client_secret = ""
            g.set_setting("trakt.secret", "")
            g.set_setting("trakt.clientid", TRAKT_CLIENT_ID)
            stored_id = TRAKT_CLIENT_ID
        elif not stored_id:
            # no login yet: record the app this install signs in with, so a later change of the app can tell which login belongs to which
            g.set_setting("trakt.clientid", TRAKT_CLIENT_ID)
            stored_id = TRAKT_CLIENT_ID
        self.client_id = stored_id
        self.access_token = g.get_setting("trakt.auth")
        self.refresh_token = g.get_setting("trakt.refresh")
        self.token_expires = g.get_float_setting("trakt.expires")
        self.default_limit = g.get_int_setting("item.limit")
        self.username = g.get_setting(self.username_setting_key)

    # endregion

    @trakt_guard_response
    def get(self, url, **params):
        """
        Performs a GET request to specified endpoint and returns response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: request response
        """
        timeout = params.pop("timeout", 10)
        self._try_add_default_paging(params)
        self._clean_params(params)
        return self.session.get(
            self._endpoint(url),
            params=params,
            headers=self._get_headers(),
            timeout=timeout,
        )

    def _try_add_default_paging(self, params):
        if "page" not in params and "limit" in params:
            params.update({"page": 1})
        if "page" in params and "limit" not in params:
            params.update({"limit": self.default_limit})

    @staticmethod
    def _clean_params(params):
        if "hide_watched" in params:
            del params["hide_watched"]
        if "hide_unaired" in params:
            del params["hide_unaired"]
        if "no_paging" in params:
            del params["no_paging"]
        if "pull_all" in params:
            del params["pull_all"]

    def get_json(self, url, **params):
        """
        Performs a GET request to specified endpoint, sorts results and returns JSON response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: JSON response
        """
        response = self.get(url=url, **params)
        if response is None:
            return None
        try:
            return self._handle_response(
                self._try_sort(
                    response.headers.get("X-Sort-By"),
                    response.headers.get("X-Sort-How"),
                    response.json(),
                )
            )
        except (ValueError, AttributeError) as e:
            g.log(
                f"Failed to receive JSON from Trakt response - response: {response} - error - {e}",
                "error",
            )
            return None

    @use_cache()
    def get_cached(self, url, **params):
        """
        Performs a GET request to specified endpoint, caches and returns response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: request response (a _CachedResponse: status, headers, json())
        """
        return _CachedResponse.from_response(self.get(url, **params))

    @handle_single_item_or_list
    def _handle_response(self, item):
        item = self._try_detect_type(item)
        item = self._try_flatten_if_single_type(item)

        if isinstance(item, list):
            return self._handle_response(item)

        if not item.get("type") or item.get("type") not in self.MetaNormalization:
            return item

        if item["type"].startswith("mixed"):
            return self._handle_mixed_type(item)

        result = self._handle_single_type(item)
        return (
            self._create_trakt_object(result)
            if result.get("type", result.get("mediatype")) in self.MetaObjects
            else result
        )

    @staticmethod
    def _create_trakt_object(item):
        result = {"trakt_object": {"info": item}}
        [result.update({key: value}) for key, value in item.items() if key.endswith("_id")]
        return result

    def _handle_single_type(self, item):
        translated = self._handle_translation(item)
        collections = {key: self._handle_response(translated[key]) for key in self.MetaCollections if key in translated}
        normalized = self._normalize_info(self.MetaNormalization[item["type"]], translated)
        normalized.update(collections)
        return normalized

    def _handle_mixed_type(self, item):
        mixed_type = item["type"].replace("mixed", "")
        result = self._handle_single_type(item)
        [
            result.update({meta: self._handle_response(item.pop(meta, {}))})
            for meta in self.MetaNormalization
            if meta in item
        ]
        single_type = self._try_detect_type(item)
        single_type = self._handle_single_type(single_type)
        result.update(single_type)
        result[mixed_type]["trakt_object"]["info"].update(single_type)
        result[mixed_type]["trakt_object"]["info"].update({"trakt_show_id": result.get("trakt_show_id")})
        return result

    @staticmethod
    def _get_all_pages(func, url, **params):
        progress_callback = params.pop("progress", None)
        response = func(url, **params)
        yield response
        if "X-Pagination-Page-Count" not in response.headers:
            return
        for i in range(2, int(response.headers["X-Pagination-Page-Count"]) + 1):
            params["page"] = i
            if "limit" not in params:
                params["limit"] = int(response.headers["X-Pagination-Limit"])
            if callable(progress_callback):
                progress_callback(  # pylint: disable=not-callable
                    (i / (int(response.headers["X-Pagination-Page-Count"]) + 1)) * 100
                )
            yield func(url, **params)

    def get_all_pages_json(self, url, **params):
        """
        Iterates of all available pages from a trakt endpoint and yields the normalised results
        :param url: endpoint to call against
        :param params: any params for the url
        :return: Yields trakt pages
        """
        ignore_cache = params.pop("ignore_cache", False)
        get_method = self.get if ignore_cache else self.get_cached

        for response in self._get_all_pages(get_method, url, **params):
            if not response:
                return
            yield self._handle_response(
                self._try_sort(
                    response.headers.get("X-Sort-By"),
                    response.headers.get("X-Sort-How"),
                    response.json(),
                )
            )

    def get_all_pages_json_complete(self, url, **params):
        """
        Like get_all_pages_json, but tells a page that could not be read from the end of the list. get_all_pages_json just stops on
        a failed page, so a caller that clears a local table first and refills it from the pages cannot tell "Trakt has nothing" from
        "the request failed".
        :param url: endpoint to call against
        :param params: any params for the url (ignore_cache as in get_all_pages_json)
        :return: list of the normalised pages when every page was read (a 200 with an empty list gives [[]]), None when any page
        failed: no answer, an error status, or a body that is not JSON. An exception from the request is not caught here.
        """
        ignore_cache = params.pop("ignore_cache", False)
        get_method = self.get if ignore_cache else self.get_cached
        pages = []
        for response in self._get_all_pages(get_method, url, **params):
            if not response:
                return None
            try:
                pages.append(
                    self._handle_response(
                        self._try_sort(
                            response.headers.get("X-Sort-By"),
                            response.headers.get("X-Sort-How"),
                            response.json(),
                        )
                    )
                )
            except (ValueError, AttributeError) as e:
                g.log(f"Failed to receive JSON from Trakt page of {url} - {e}", "error")
                return None
        return pages

    def get_page_json(self, url, **params):
        """
        Reads ONE page of a paged trakt endpoint without the cache and returns (normalised page, number of pages).
        (None, 0) when the request failed, so a caller can tell "nothing there" from "could not read it".
        :param url: endpoint to call against
        :param params: any params for the url (page and limit included)
        :return: tuple of the normalised page and the page count the endpoint reports (1 when it does not page)
        """
        response = self.get(url, **params)
        if not response:
            return None, 0
        try:
            page = self._handle_response(
                self._try_sort(
                    response.headers.get("X-Sort-By"),
                    response.headers.get("X-Sort-How"),
                    response.json(),
                )
            )
            return page, int(response.headers.get("X-Pagination-Page-Count") or 1)
        except (ValueError, AttributeError, TypeError) as e:
            g.log(f"Failed to read a page of {url} from Trakt: {e}", "warning")
            return None, 0

    @use_cache()
    def get_json_cached(self, url, **params):
        """
        Performs a get request to endpoint, caches and returns a json response from a trakt enpoint
        :param url: URL endpoint to perform request to
        :param params: url parameters
        :return: json response from Trakt
        """
        return self.get_json(url, **params)

    @trakt_guard_response
    def post(self, url, data):
        """
        Performs a post request to the specified endpoint and returns response
        :param url: URL endpoint to perform request to
        :param data: POST Data to send to endpoint
        :return: requests response
        """
        return self.session.post(
            self._endpoint(url), json=data, headers=self._get_headers(), timeout=10
        )

    def post_json(self, url, data):
        """
        Performs a post request to the specified endpoint and returns response
        :param url: URL endpoint to perform request to
        :param data: POST Data to send to endpoint
        :return: JSON response from trakt endpoint
        """
        return self.post(url, data).json()

    @trakt_guard_response
    def put(self, url, data):
        """
        Performs a put request to the specified endpoint and returns response
        :param url: URL endpoint to perform request to
        :param data: PUT Data to send to endpoint
        :return: requests response
        """
        return self.session.put(
            self._endpoint(url), json=data, headers=self._get_headers(), timeout=10
        )

    @trakt_guard_response
    def delete_request(self, url):
        """
        Performs a delete request to the specified endpoint and returns response
        :param url: URL endpoint to perform request to
        :return: requests response
        """
        return self.session.delete(self._endpoint(url), headers=self._get_headers(), timeout=10)

    def _account_read(self, path, **params):
        """(HTTP status or None, response) for the account window's detail reads, without the guard: a refused detail must never
        sign the user out. The session's limit adapter still holds a paused service."""
        from resources.lib.indexers.limit_session import LimitPaused

        try:
            response = self.session.get(self._endpoint(path), params=params, headers=self._get_headers(), timeout=20)
        except LimitPaused:
            return 429, None
        except Exception as e:
            g.log(f"Trakt account detail not read: {type(e).__name__}", "info")
            return None, None
        return response.status_code, response

    def account_info_to_dialog(self):
        """
        Shows the signed-in Trakt account. The rows and their order are those of the other three account windows (account_rows).
        A private profile returns HTTP 204 (no body) for the stats call, so the watched rows are simply left out. Stats that are all
        zeros are replaced by counts from the account's lists.
        """
        saved_user = g.get_setting(self.username_setting_key)
        who = ""

        def _offline(reason):
            login = account_rows.login(g.get_setting("trakt.expires"))
            account_window.offline("Trakt Account", "trakt", who, reason, saved_user, login)

        try:
            if not self.access_token:
                xbmcgui.Dialog().ok(g.ADDON_NAME, "Trakt: Not authorized - authorize from settings.")
                return
            who = account_window.who(self.access_token)
            response = self.get("users/settings")
            if response is None or response.status_code != 200:
                status = getattr(response, "status_code", None)
                g.log(f"Trakt account info unavailable: HTTP {status}", "warning")
                _offline(f"HTTP {status} from Trakt" if status else "no response from Trakt")
                return
            settings = account_window.reply(response)
            if not isinstance(settings.get("user"), dict):
                _offline("unreadable response from Trakt")
                return
            who = account_window.who(self.access_token)
            status, response = self._account_read("users/me/stats")
            stats = account_window.reply(response) if status == 200 else {}
            if account_rows.trakt_all_zero(stats):
                stats = account_rows.trakt_from_lists(self._account_read)
            values = account_rows.trakt_values(settings, stats)
            values["username"] = values.get("username") or saved_user
            values["login"] = account_rows.login(g.get_setting("trakt.expires"))
            account_window.show("Trakt Account", "trakt", who, values)
        except Exception as e:
            g.log(f"Trakt account_info_to_dialog error: {type(e).__name__}", "error")
            _offline("Trakt unreachable")

    def get_username(self):
        """
        Fetch current signed in users username
        :return: string username
        """
        user_details = self.get_json("users/me")
        return user_details["username"]

    # region Sorting
    def _try_sort(self, sort_by, sort_how, items):
        if not items or not isinstance(items, (set, list)):
            return items

        if sort_by is None or sort_how is None:
            return items

        supported_sorts = [
            "added",
            "rank",
            "title",
            "released",
            "runtime",
            "popularity",
            "votes",
            "random",
            "runtime",
            "percentage",
            "watched",
            "collected",
            "my_rating",
        ]

        if sort_by not in supported_sorts:
            g.log(f"Error sorting trakt response: Unsupported sort_by ({sort_by})", "error")
            return items

        if sort_by == "added":
            items = sorted(items, key=lambda x: x.get("listed_at") or "")
        elif sort_by == "rank":
            items = sorted(items, key=lambda x: x.get("rank") or 0)
        elif sort_by == "title":
            items = sorted(items, key=self._title_sorter)
        elif sort_by == "released":
            items = sorted(items, key=self._released_sorter)
        elif sort_by == "runtime":
            items = sorted(items, key=lambda x: self._number_sorter(x, "runtime"))
        elif sort_by == "popularity":
            items = sorted(
                items,
                key=lambda x: self._number_sorter(x, "rating") * self._number_sorter(x, "votes"),
            )
        elif sort_by == "votes":
            items = sorted(items, key=lambda x: self._number_sorter(x, "votes"))
        elif sort_by == "percentage":
            items = sorted(items, key=lambda x: self._number_sorter(x, "rating"))
        elif sort_by == "random":
            import random

            random.shuffle(items)
        elif sort_by == "watched":
            items = self._watched_sort(items)
        elif sort_by == "collected":
            items = self._collected_sort(items)
        elif sort_by == "my_rating":
            items = self._rating_sort(items)

        if sort_how == "desc":
            items.reverse()

        return items

    @staticmethod
    def _number_sorter(item, field):
        # Trakt has no value for some titles (null or left out): they count as 0, as in TMDb Helper
        return item[item["type"]].get(field) or 0

    @staticmethod
    def _title_sorter(item):
        return tools.SORT_TOKEN_REGEX.sub("", (item[item["type"]].get("title") or "").lower())

    @staticmethod
    def _released_sorter(item):
        if item_type := item.get("type"):
            return item[item_type].get("released") or item[item_type].get("first_aired") or ""
        return ""

    def __get_sorted_items(self, sort_field, item_type, items, default_sort_key):
        sort_items = self.trakt_db.fetchall(
            f"""
            SELECT trakt_id, COALESCE({sort_field}, {repr(default_sort_key)}) AS {sort_field}
            FROM {item_type}s
            WHERE trakt_id IN ({','.join(map(lambda i: str(i[item_type]['ids']['trakt']), items))})
            """
        )
        sort_items = {i['trakt_id']: i[sort_field] for i in sort_items}
        return sorted(items, key=lambda i: sort_items.get(i[item_type]["ids"]["trakt"], default_sort_key))

    def _watched_sort(self, items):
        item_type = items[0]["type"]
        return self.__get_sorted_items("last_watched_at", item_type, items, "")

    def _collected_sort(self, items):
        item_type = items[0]["type"]
        collected_field = "last_collected_at" if item_type in ["show", "season"] else "collected_at"
        return self.__get_sorted_items(collected_field, item_type, items, "")

    def _rating_sort(self, items):
        item_type = items[0]["type"]
        return self.__get_sorted_items("user_rating", item_type, items, 0)

    # endregion

    @handle_single_item_or_list
    def _try_flatten_if_single_type(self, item):
        media_type = item.get("type")
        if media_type and media_type in item:
            key = media_type
        else:
            keys = [meta for meta in self.MetaNormalization if meta in item]
            if len(keys) == 1:
                key = keys[0]
            else:
                return item

        if isinstance(item[key], dict):
            single_item = item.pop(key)
            if media_type and media_type in self.MetaNormalization:
                item = self._normalize_info(self.MetaNormalization[media_type], item)
            item.update(single_item)
            item.update({"type": key})
        elif isinstance(item[key], list):
            return item[key]
        return item

    @handle_single_item_or_list
    def _try_detect_type(self, item):
        item_types = [
            ("list", lambda x: "item_count" in x and "sort_by" in x),
            ("mixedepisode", lambda x: "show" in x and "episode" in x),
            ("mixedseason", lambda x: "show" in x and "season" in x),
            (
                "movie",
                lambda x: "title" in x and "year" in x and "network" not in x,
            ),
            ("show", lambda x: "title" in x and "year" in x and "network" in x),
            (
                "episode",
                lambda x: "number" in x
                and ("season" in x or ("last_watched_at" in x and "plays" in x) or ("collected_at" in x)),
            ),
            ("season", lambda x: "number" in x),
            ("playback", lambda x: "paused_at" in x),
            ("playbackhistory", lambda x: "action" in x),
            ("user_rating", lambda x: "rated_at" in x),
            ("calendar", lambda x: "first_aired" in x),
            ("cast", lambda x: "cast" in x),
            ("genre", lambda x: "name" in x and "slug" in x),
            ("network", lambda x: "name" in x),
            ("alias", lambda x: "title" in x and "country" in x),
            ("translation", lambda x: "title" in x and "language" in x),
            ("people", lambda x: "character" in x and "characters" in x),
            ("anticipated", lambda x: "list_count" in x),
            ("box_office", lambda x: "revenue" in x),
            ("collected", lambda x: "watcher_count" in x and "collected_count" in x and "play_count" in x),
            ("lists", lambda x: "like_count" in x and "comment_count" in x),
            ("updated", lambda x: "updated_at" in x and ("movie" in x or "show" in x)),
            ("trending", lambda x: "watchers" in x),
            ("sync_activities", lambda x: "all" in x),
            ("sync_watched", lambda x: "last_watched_at" in x),
            ("sync_collected", lambda x: "last_collected_at" in x),
            ("releases", lambda x: "country" in x and "release_date" in x),
        ]
        for item_type in item_types:
            if item_type[1](item):
                item.update({"type": item_type[0]})
                break
        if "type" not in item:
            # A single wrapped meta object (e.g. {"movie": {...}, "released": ...} from calendars/all/movies) gets its
            # type from _try_flatten_if_single_type() right after this, so it is not an unrecognised item.
            wrapped = [meta for meta in self.MetaNormalization if meta in item]
            if not (len(wrapped) == 1 and isinstance(item[wrapped[0]], dict)):
                g.log(f"Error detecting trakt item type for: {item}", "error")
        return item

    # Asian drama countries for alias inclusion (Sessions 38-47 added JP for anime;
    # Session 48 extends to all CJK/SEA countries for drama content)
    ASIAN_ALIAS_COUNTRIES = {'cn', 'kr', 'tw', 'th', 'hk', 'vn', 'ph', 'my', 'in', 'sg', 'id'}

    def search_by_tmdb_id(self, tmdb_id, media_type):
        """
        Resolves an external TMDb ID to a Trakt object via Trakt's ID lookup search.
        Does not require personal OAuth - works with just the app client_id, so it
        resolves items regardless of the user's own trakt.auth state.
        :param tmdb_id: TMDb ID of the movie or show
        :param media_type: "movie" or "show"
        :return: Normalized trakt object dict (same shape get_movie_list/get_show_list
                 expect as input), or None if Trakt has no match for this ID
        """
        results = self.get_json_cached(f"search/tmdb/{tmdb_id}", type=media_type)
        return results[0] if results else None

    def get_show_aliases(self, trakt_show_id):
        """
        Fetches aliases for a show
        :param trakt_show_id: Trakt ID of show item
        :return: list of aliases
        """
        return sorted(
            {
                i["title"]
                for i in self.get_json_cached(f"/shows/{trakt_show_id}/aliases")
                if i["country"] in {self.country, 'us', 'jp'} | self.ASIAN_ALIAS_COUNTRIES
            }
        )

    def get_show_translation(self, trakt_id):
        return self._normalize_info(
            self.TranslationNormalization,
            self.get_json_cached(f"shows/{trakt_id}/translations/{self.language}")[0],
        )

    def get_movie_translation(self, trakt_id):
        return self._normalize_info(
            self.TranslationNormalization,
            self.get_json_cached(f"movies/{trakt_id}/translations/{self.language}")[0],
        )

    @handle_single_item_or_list
    def _handle_translation(self, item):
        if "language" in item and item.get("language") == self.language:
            return item

        if "translations" in item:
            for translation in item.get("translations", []):
                self._apply_translation(item, translation)
        return item

    def _apply_translation(self, item, translation):
        if not item or not translation:
            return
        if translation.get("language") == self.language:
            [
                item.update({k: v})
                for k, v in list(translation.items())
                if v
                and str(item.get("number", 0)) not in v
                and item.get("title")
                and str(item.get("number", 0)) not in item.get("title")
            ]

    def get_movie_release_info(self, trakt_id):
        release_list = self.get_json_cached(f"movies/{trakt_id}/releases")
        return {
            country.upper(): [i for i in release_list if i['country'] == country]
            for country in {c['country'] for c in release_list}
        }
