import hashlib
import threading
import time
from functools import cached_property
from urllib import parse

import xbmc
import xbmcgui

from resources.lib.common import tools
from resources.lib.indexers.apibase import ApiBase
from resources.lib.modules.exceptions import LockTimeout
from resources.lib.modules.global_lock import GlobalLock
from resources.lib.modules import account_rows, account_window, api_limit
from resources.lib.modules.globals import g
from resources.lib.modules.settings_cache import _fresh_addon

# Registered at mdblist.com/developer/ for the Seren application itself
# (public OAuth client - device-code and refresh grants only, no
# client_secret involved). Overridable via the mdblist.clientid setting,
# mirroring trakt.clientid.
MDBLIST_CLIENT_ID = "J8KrAgKjNIFGXvK1f9QZUuHsXmTb25d6KBnuVOLX"

REFRESH_BACKOFF = 900  # seconds without a new refresh after one that failed but was not refused
BACKOFF_KEY = "mdblist.refresh.backoff"
SIGNED_OUT_NOTICE = "mdblist.signedout.notified"
# Home window properties shared with Account Manager
AM_RUN_PROP = "accountmgr.mdblist.sync.running"  # start time of a run that renews this login and writes it here
AM_RUN_STALE = 120  # Account Manager ignores a run older than this, so does Seren
AM_WAIT = 25  # longest wait for such a run
REFUSED_PROP = "MDBList.Shared.RefusedLogin"  # fingerprint of a refresh token MDBList refused


class MDBListAPI(ApiBase):
    """
    Class to handle interactions with the MDBList API
    """

    ApiUrl = "https://api.mdblist.com/"
    OAuthUrl = "https://api.mdblist.com/oauth/"

    username_setting_key = "mdblist.username"
    is_supporter_setting_key = "mdblist.is_supporter"

    def __init__(self):
        self.api_key = None
        self.client_id = None
        self.access_token = None
        self.refresh_token = None
        self.token_expires = 0.0
        self.username = None
        self._load_settings()

    @cached_property
    def session(self):
        import requests

        from resources.lib.indexers import limit_session

        session = requests.Session()
        # MDBList's Retry-After can be up to 12 hours: a server error's wait is capped at 15 s, and a 429 is never slept through
        limit_session.mount(session, [429, 500, 502, 503, 504], max_retry_after=15)
        return session

    # region Auth
    def authorize(self):
        """
        Performs OAuth device-code authorization with MDBList: shows a
        scannable QR code alongside the verification URL + code (also
        copied to clipboard), polls until the user approves on another
        device, then stores the resulting access/refresh tokens
        :return: None
        """
        self.username = None
        response = self._oauth_post(
            "device-authorization/", {"client_id": self.client_id, "scope": "read write"}
        )
        if response is None or not response.ok:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31163))
            return
        try:
            device_data = response.json()
            device_code = device_data["device_code"]
            user_code = device_data["user_code"]
            verification_url = device_data.get("verification_uri", "https://mdblist.com/oauth/device/")
            interval = int(device_data.get("interval", 5))
            expiry = int(device_data.get("expires_in", 300))
        except (KeyError, ValueError):
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31163))
            return

        tools.copy2clip(user_code)
        qr_image = tools.make_code_qr(device_data.get("verification_uri_complete") or verification_url, "mdblist_qr.png")

        from resources.lib.gui.windows.qr_auth_window import QRAuthWindow

        window = QRAuthWindow("qr_auth_window.xml", g.ADDON_PATH)
        window.set_title(g.get_language_string(30948))
        window.set_qr_image(qr_image)
        window.set_details(
            g.get_language_string(30018).format(verification_url),
            g.get_language_string(30019).format(user_code),
        )
        window_thread = threading.Thread(target=window.doModal)
        window_thread.start()

        failed = False
        token_ttl = expiry
        try:
            while (
                not failed
                and self.username is None
                and token_ttl > 0
                and not window.canceled_by_user
            ):
                xbmc.sleep(1000)
                if token_ttl % interval == 0:
                    failed = self._auth_poll(device_code)
                minutes, seconds = divmod(max(token_ttl, 0), 60)
                window.set_status(f"{minutes:02d}:{seconds:02d}")
                token_ttl -= 1
        finally:
            canceled = window.canceled_by_user
            window.close()
            window_thread.join(5)
            del window

        if self.username:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30952))
            xbmc.executebuiltin(f'RunPlugin("{g.BASE_URL}?action=syncMDBListActivities")')
        elif not canceled:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31163))

    def _auth_poll(self, device_code):
        """
        Polls the token endpoint once. Returns True if polling should stop
        (success or unrecoverable failure), False to keep waiting.
        """
        response = self._oauth_post(
            "token/",
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code,
                "client_id": self.client_id,
            },
        )
        if response is None:
            return True
        if response.status_code == 200:
            return self._auth_success(response)
        try:
            error = response.json().get("error")
        except ValueError:
            error = None
        if response.status_code == 404 or error in ("expired_token", "access_denied"):
            return True
        if error == "slow_down":
            xbmc.sleep(5 * 1000)
        elif response.status_code == 429:
            xbmc.sleep(1 * 1000)
        return False

    def _auth_success(self, response):
        self._save_oauth_settings(response.json())
        username = self.get_username()
        if not username:
            return True
        self.username = username
        g.set_setting(self.username_setting_key, username)
        g.clear_runtime_setting(BACKOFF_KEY)
        g.clear_runtime_setting(SIGNED_OUT_NOTICE)
        return False

    @staticmethod
    def _account_manager_busy():
        try:
            started = float(xbmcgui.Window(10000).getProperty(AM_RUN_PROP) or 0)
        except (TypeError, ValueError):
            return False
        return bool(started) and 0 <= time.time() - started < AM_RUN_STALE

    def _wait_for_account_manager(self):
        """
        Account Manager renews this login from another process and MDBList rotates the refresh token with it: until the new one
        is written here, the one stored here is refused. Returns False when it is still at it after AM_WAIT seconds.
        """
        deadline = time.monotonic() + AM_WAIT
        while self._account_manager_busy():
            if time.monotonic() >= deadline or g.wait_for_abort(0.25):
                return False
        return True

    def try_refresh_token(self, force=False):
        """
        Attempts to refresh the current MDBList OAuth token. The login is removed only when MDBList itself refuses the
        refresh token; any other failure (no reply, rate limit, server error) keeps it and waits before the next try.
        :param force: Set to True to force refresh regardless of cached expiry
        :return: True if a usable access token is available after this call
        """
        if not self.refresh_token:
            return False
        if not force and self.token_expires > float(time.time()):
            return True
        seen = self.access_token  # taken before the lock: another thread may renew while this one waits for it
        try:
            with GlobalLock(self.__class__.__name__, timeout=30):
                # Account Manager renews this login ahead of expiry, from another process. This instance may still hold the
                # login it loaded earlier, whose refresh token MDBList has already rotated: refreshing with it would be
                # refused. If the saved login differs from the one in hand, use the saved one instead.
                renewal_over = self._wait_for_account_manager()
                stored = self._stored_login()
                if not stored[3]:
                    g.log("MDBList: the settings file cannot be read, not refreshing now", "warning")
                    return False
                if stored[0] and stored[0] != seen:
                    g.log("MDBList login was renewed elsewhere - using the saved one")
                    self._adopt_stored_login(stored)
                    return True
                if not stored[1]:  # signed out elsewhere: the token in hand is not sent again
                    self._adopt_stored_login(stored)
                    return False
                if not renewal_over:
                    g.log("MDBList: Account Manager is still renewing the login, not refreshing now")
                    return False
                if (g.get_float_runtime_setting(BACKOFF_KEY) or 0) > time.time():
                    return False
                sent_refresh_token = self.refresh_token
                g.log("MDBList Token requires refreshing...")
                response = self._oauth_post(
                    "token/",
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": sent_refresh_token,
                        "client_id": self.client_id,
                    },
                )
                status = None if response is None else response.status_code
                data = self._reply_json(response)
                if status == 200 and data.get("access_token"):
                    self._save_oauth_settings(data)
                    self._check_rotated_login_saved(sent_refresh_token)
                    g.clear_runtime_setting(BACKOFF_KEY)
                    g.log("Refreshed MDBList Token")
                    return True
                refused = status in (400, 401) and data.get("error") == "invalid_grant"
                # a run that started while the request was out may still be writing the new login
                renewal_over = self._wait_for_account_manager() if refused else True
                stored = self._stored_login()
                if stored[1] and stored[1] != sent_refresh_token:
                    # the login was rotated by someone else while this refresh was in flight - theirs is the live one, keep it
                    g.log("MDBList login was renewed elsewhere during the refresh - using the saved one")
                    self._adopt_stored_login(stored)
                    return bool(self.access_token)
                if not stored[3]:
                    g.log("MDBList token refresh failed and the saved login cannot be read, keeping it", "warning")
                    return False
                if refused:
                    if not renewal_over:
                        g.log("MDBList: Account Manager is still renewing the login, keeping it", "warning")
                        return False
                    if stored[1] == sent_refresh_token:
                        self._signed_out(sent_refresh_token)
                    else:
                        self._adopt_stored_login(stored)
                    return False
                g.set_runtime_setting(BACKOFF_KEY, time.time() + REFRESH_BACKOFF)
                reason = "no answer" if status is None else f"HTTP {status}"
                g.log(f"MDBList token refresh: {reason}, login kept", "warning")
                return False
        except LockTimeout:
            g.log("MDBList token refresh: another refresh is still running, giving up for now", "warning")
            stored = self._stored_login()
            if stored[0] and stored[0] != seen:
                self._adopt_stored_login(stored)
                return bool(self.access_token)
            return False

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
    def _stored_login():
        """The MDBList login saved in Kodi right now - (access token, refresh token, expiry, readable) - read straight from
        the add-on, not through Seren's settings cache, because Account Manager writes it from another process. readable is
        False, with no login, while settings.xml is being written: every value would read as empty then."""
        addon, whole = _fresh_addon()
        if not whole:
            return None, None, "", False
        return (
            addon.getSetting("mdblist.auth") or None,
            addon.getSetting("mdblist.refresh") or None,
            addon.getSetting("mdblist.expires"),
            True,
        )

    def _check_rotated_login_saved(self, sent_refresh_token):
        """MDBList has just replaced the refresh token. A save made while settings.xml was being written is dropped, so
        save again while the file still holds the token that was sent (never over a newer login from elsewhere)."""
        access, refresh, expires = self.access_token, self.refresh_token, self.token_expires
        for _ in range(5):
            stored = self._stored_login()
            if stored[3]:
                if stored[0] == access and stored[1] == refresh:  # each value is saved on its own: check both
                    return
                if stored[1] not in (sent_refresh_token, refresh):
                    return  # a newer login, or a sign-out, from elsewhere
            time.sleep(0.5)
            addon, whole = _fresh_addon()  # not g.set_setting: Seren's cache already holds these values and would skip them
            if whole:
                addon.setSetting("mdblist.auth", access)
                addon.setSetting("mdblist.refresh", refresh)
                addon.setSetting("mdblist.expires", str(int(expires)))
        g.log("MDBList login did NOT save - authorize again if MDBList stops working", "warning")

    def _adopt_stored_login(self, stored):
        self.access_token, self.refresh_token = stored[0], stored[1]
        try:
            self.token_expires = float(stored[2] or 0)
        except ValueError:
            self.token_expires = 0.0

    def revoke_auth(self):
        """
        Clears all stored MDBList authorization state (typed API key and/or OAuth tokens)
        :return:
        """
        self._clear_auth_settings()
        xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(30950))

    def _clear_auth_settings(self):
        """Everything, the typed API key included (sign out)."""
        g.clear_setting("mdblist.apikey")
        self.api_key = None
        self._clear_login()

    def _clear_login(self):
        """The device sign-in only: the API key the user typed stays."""
        g.clear_setting("mdblist.auth")
        g.clear_setting("mdblist.refresh")
        g.clear_setting("mdblist.expires")
        g.clear_setting(self.username_setting_key)
        g.clear_setting(self.is_supporter_setting_key)
        self.access_token = None
        self.refresh_token = None
        self.token_expires = 0.0
        self.username = None

    def _signed_out(self, refused_refresh_token):
        """MDBList refused the refresh token: remove the sign-in, tell Account Manager which one, and say so once per login."""
        mark = hashlib.sha256(refused_refresh_token.encode("utf-8")).hexdigest()[:16]
        xbmcgui.Window(10000).setProperty(REFUSED_PROP, mark)  # Account Manager then stops sending this login back
        self._clear_login()
        g.log("MDBList signed out: the refresh token was refused (invalid_grant)", "warning")
        if g.get_runtime_setting(SIGNED_OUT_NOTICE) == mark:
            return
        g.set_runtime_setting(SIGNED_OUT_NOTICE, mark)
        xbmcgui.Dialog().notification(g.ADDON_NAME, g.get_language_string(31911))

    def _save_oauth_settings(self, response):
        if "access_token" in response:
            g.set_setting("mdblist.auth", response["access_token"])
            self.access_token = response["access_token"]
        if "refresh_token" in response:
            g.set_setting("mdblist.refresh", response["refresh_token"])
            self.refresh_token = response["refresh_token"]
        if "expires_in" in response:
            expires_at = time.time() + response["expires_in"]
            g.set_setting("mdblist.expires", str(int(expires_at)))
            self.token_expires = expires_at

    def _load_settings(self):
        self.api_key = g.get_setting("mdblist.apikey") or None
        self.client_id = g.get_setting("mdblist.clientid", MDBLIST_CLIENT_ID)
        self.access_token = g.get_setting("mdblist.auth") or None
        self.refresh_token = g.get_setting("mdblist.refresh") or None
        self.token_expires = g.get_float_setting("mdblist.expires")
        self.username = g.get_setting(self.username_setting_key) or None

    # endregion

    def _oauth_post(self, url, data):
        """
        POSTs form-encoded data to an MDBList OAuth endpoint. MDBList's
        OAuth endpoints reject JSON bodies outright (confirmed live against
        the real API: "Content-Type must be application/x-www-form-urlencoded"),
        so this deliberately bypasses post()/post_json(), which send JSON
        for the regular REST API.
        :return: request response, or None on failure
        """
        try:
            return self.session.post(
                parse.urljoin(self.OAuthUrl, url),
                data=data,
                headers={"User-Agent": g.USER_AGENT},
                timeout=20,
            )
        except Exception as e:
            g.log(f"Failed to contact MDBList OAuth endpoint: {e}", "error")
            return None

    def _get_headers(self):
        headers = {"Content-Type": "application/json", "User-Agent": g.USER_AGENT}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _request(self, method, url, params=None, data=None, timeout=10):
        """
        Shared verb dispatcher: sends Authorization: Bearer when an OAuth
        token is held, otherwise falls back to the legacy apikey= query
        param, so upgrading users with a saved typed key keep working
        until they choose to re-authorize. On a 401 with a live OAuth
        token, tries one token refresh and retries the request once.
        """
        params = dict(params or {})
        if not self.access_token:
            params.setdefault("apikey", self.api_key)
        kwargs = {"params": params, "headers": self._get_headers(), "timeout": timeout}
        if data is not None:
            kwargs["json"] = data
        try:
            response = getattr(self.session, method)(parse.urljoin(self.ApiUrl, url), **kwargs)
            if response.status_code == 401 and self.access_token and self.try_refresh_token(force=True):
                kwargs["headers"] = self._get_headers()
                response = getattr(self.session, method)(parse.urljoin(self.ApiUrl, url), **kwargs)
            return response
        except Exception as e:
            g.log(f"Failed to contact MDBList: {e}", "error")
            return None

    def get(self, url, **params):
        """
        Performs a GET request to specified endpoint and returns response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: request response
        """
        timeout = params.pop("timeout", 10)
        return self._request("get", url, params=params, timeout=timeout)

    def get_json(self, url, **params):
        """
        Performs a GET request to specified endpoint and returns JSON response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: JSON response, or None on failure
        """
        try:
            response = self.get(url, **params)
        except Exception as e:
            g.log(f"Failed to contact MDBList: {e}", "error")
            return None
        if response is None or not response.ok:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def post(self, url, data, **params):
        """
        Performs a POST request to specified endpoint and returns response
        :param url: endpoint to perform request against
        :param data: POST data to send to endpoint
        :param params: URL params for request
        :return: request response, or None on failure
        """
        timeout = params.pop("timeout", 10)
        return self._request("post", url, params=params, data=data, timeout=timeout)

    def post_json(self, url, data, **params):
        """
        Performs a POST request to specified endpoint and returns JSON response
        :param url: endpoint to perform request against
        :param data: POST data to send to endpoint
        :param params: URL params for request
        :return: JSON response, or None on failure
        """
        response = self.post(url, data, **params)
        if response is None or not response.ok:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def put(self, url, data, **params):
        """
        Performs a PUT request to specified endpoint and returns response
        :param url: endpoint to perform request against
        :param data: PUT data to send to endpoint
        :param params: URL params for request
        :return: request response, or None on failure
        """
        timeout = params.pop("timeout", 10)
        return self._request("put", url, params=params, data=data, timeout=timeout)

    def delete(self, url, **params):
        """
        Performs a DELETE request to specified endpoint and returns response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: request response, or None on failure
        """
        timeout = params.pop("timeout", 10)
        return self._request("delete", url, params=params, timeout=timeout)

    def get_username(self):
        """
        Fetch the username linked to the currently held credentials (typed API key or OAuth token)
        :return: string username, or None if invalid/unreachable
        """
        user_details = self.get_json("user")
        if not user_details:
            return None
        return user_details.get("username")

    def _fetch_account_info(self):
        """
        One-shot GET /user for the account-info screen. Deliberately bypasses the shared session: its retry
        adapter treats 429 as retryable, so on an exhausted daily quota (the very case this screen explains) it
        would stall for about a minute, then raise and discard the response with its X-RateLimit-* headers.
        Same auth as _request: Bearer when an OAuth token is held (one refresh-and-retry on 401), else apikey=.
        :return: requests.Response of any status, or None if the request itself failed
        """
        import requests

        def _send():
            params = {} if self.access_token else {"apikey": self.api_key}
            return requests.get(
                parse.urljoin(self.ApiUrl, "user"), params=params, headers=self._get_headers(), timeout=10
            )

        try:
            response = _send()
            if response.status_code == 401 and self.access_token and self.try_refresh_token(force=True):
                response = _send()
            return response
        except Exception as e:
            # type name only - a requests exception's text carries the full URL, apikey= included
            g.log(f"MDBList account info request failed: {type(e).__name__}", "error")
            return None

    def _account_stats(self):
        """GET /user/stats (not in MDBList's API docs): {} when it cannot be read, which only leaves the watched rows out"""
        import requests

        url = parse.urljoin(self.ApiUrl, "user/stats")
        params = {} if self.access_token else {"apikey": self.api_key}
        try:
            response = requests.get(url, params=params, headers=self._get_headers(), timeout=8)
            if response.status_code == 429:
                api_limit.observe(url, response)
            return account_window.reply(response) if response.status_code == 200 else {}
        except Exception as e:
            g.log(f"MDBList account numbers not read: {type(e).__name__}", "info")
            return {}

    def account_info_to_dialog(self):
        """
        Shows the account: plan, the day's API requests (so it is visible why MDBList sync goes quiet once they are used up) and what
        was watched. The rows and their order are those of the other three account windows (account_rows). On a 429 the numbers come
        from the X-RateLimit-* / Retry-After headers and the account rows from the last read.
        """
        who = ""

        def _login():
            return account_rows.login(self.token_expires) if self.access_token else ""

        def _offline(reason):
            account_window.offline("MDBList Account", "mdblist", who, reason, self.username or "", _login())

        try:
            if not (self.access_token or self.api_key):
                xbmcgui.Dialog().ok(g.ADDON_NAME, "MDBList: Not authorized - authorize from settings.")
                return
            who = account_window.who(self.access_token or self.api_key)
            response = self._fetch_account_info()
            if response is None:
                _offline("MDBList unreachable")
                return
            who = account_window.who(self.access_token or self.api_key)
            status = response.status_code
            if not (response.ok or status == 429):
                g.log(f"MDBList account info: HTTP {status}", "warning")
                if status != 401:
                    _offline(f"HTTP {status} from MDBList")
                elif self.refresh_token:  # kept: the renewal did not get through, MDBList has not refused the login
                    _offline("sign-in not renewed yet - trying again later")
                else:
                    _offline("sign-in refused - authorise again")
                return
            data = account_window.reply(response)
            stats = {}
            spent = account_rows.mdblist_values(status, data, response.headers, {})[1]
            if status == 200 and not spent and not api_limit.blocked_until("mdblist"):
                stats = self._account_stats()
            values, spent = account_rows.mdblist_values(status, data, response.headers, stats)
            values["username"] = values.get("username") or self.username
            values["login"] = _login()
            if spent:
                values["status"] = "Daily limit reached"
            if status == 429 or spent or api_limit.blocked_until("mdblist"):  # the watch numbers were not read: show the ones of the last read
                kept = account_rows.remembered(account_window.path("mdblist"), who)[0]
                values = {**kept, **{k: v for k, v in values.items() if v not in (None, "", [])}}
            account_window.show("MDBList Account", "mdblist", who, values)
        except Exception as e:
            g.log(f"MDBList account_info_to_dialog error: {type(e).__name__}", "error")
            _offline("MDBList unreachable")

    def is_supporter(self):
        """
        Whether the current account has MDBList supporter status (gates the
        rating-threshold filters on list-item browsing, which the API rejects
        for non-supporters). Cached after the first check since this rarely
        changes - avoids a GET /user round-trip every time the filter menu opens.
        Accounts authorized before this setting existed have no cached value yet,
        so this lazily backfills on first use rather than requiring re-auth.
        Fails closed (treated as non-supporter) if never cached and the live
        check fails, so a transient API error just hides the feature instead of
        exposing params the server would reject.
        :return: bool
        """
        cached = g.get_setting(self.is_supporter_setting_key)
        if cached:
            return cached == "true"
        user_details = self.get_json("user") or {}
        supporter = bool(user_details.get("is_supporter"))
        if user_details:
            g.set_setting(self.is_supporter_setting_key, "true" if supporter else "false")
        return supporter
