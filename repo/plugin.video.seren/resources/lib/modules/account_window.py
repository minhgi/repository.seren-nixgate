"""The select dialog of the four Account Info windows. The rows come from modules/account_rows.py (the same file as TMDb Helper's).
One small file per service in addon_data keeps the rows of the last read, to show while the service is paused or unreachable."""
import os

import xbmcgui

from resources.lib.modules import account_rows, api_limit, outbox
from resources.lib.modules.globals import g


def path(service):
    return os.path.join(api_limit._folder(), f"account_info_{service}.json")  # pylint: disable=protected-access


def who(secret):
    """Who a sign-in belongs to, without keeping it ('' = unknown: nothing is kept or shown for it)."""
    return outbox.fingerprint(secret)


def reply(response):
    """The dict a reply holds, {} when there is none."""
    try:
        data = response.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def show(title, service, token_owner, values):
    """values = the window's rows by key; the Status row is filled here when the service gave none."""
    values["status"] = api_limit.paused_text(service) or values.get("status") or "Online"
    if values["status"] == "Online":
        account_rows.remember(path(service), values, token_owner)
    xbmcgui.Dialog().select(f"{g.ADDON_NAME}: {title}", account_rows.rows(values))


def offline(title, service, token_owner, reason, username="", login=""):
    status = api_limit.paused_text(service) or f"Offline ({reason})"
    items = account_rows.offline_rows(path(service), token_owner, status, username, login)
    xbmcgui.Dialog().select(f"{g.ADDON_NAME}: {title}", items)
