import sys


def _stdlib_first():
    # Kodi puts every add-on library folder ahead of the standard library. On Android those folders are on slow
    # external storage and a fresh interpreter lists each one on its first import, so look in the standard library
    # and Seren's own folders first. Same reorder TMDb Helper 7.0.6 ships; harmless when run again under
    # reuselanguageinvoker (already in order). Seren's Shield gain is unmeasured.
    try:
        import os

        std = os.path.normcase(os.path.normpath(os.path.dirname(os.__file__)))
        zipdir = os.path.dirname(std)

        def in_std(p):
            n = os.path.normcase(os.path.normpath(p))
            if "packages" in os.path.basename(n):
                return False  # site-packages / dist-packages hold third-party code that add-on libraries must override
            return n == std or n.startswith(std + os.sep) or (n.endswith(".zip") and os.path.dirname(n) == zipdir)

        own = ("plugin.video.seren", "script.module.requests", "script.module.beautifulsoup4", "script.module.unidecode",
               "script.module.myconnpy", "script.module.curl_cffi")
        front = [p for p in sys.path if in_std(p)]
        need = [p for p in sys.path if p not in front and any(name in p for name in own)]
        sys.path[:] = front + need + [p for p in sys.path if p not in front and p not in need]
    except Exception:
        pass


_stdlib_first()
del _stdlib_first

import sqlite3
from random import randint

import xbmc
import xbmcgui

from resources.lib.common import tools

if tools.is_stub():
    # noinspection PyUnresolvedReferences
    from mock_kodi import MOCK

from resources.lib.modules.globals import g

from resources.lib.modules.seren_version import do_version_change
from resources.lib.modules.serenMonitor import SerenMonitor
from resources.lib.modules.update_news import do_update_news
from resources.lib.modules.manual_timezone import validate_timezone_detected
from resources.lib.modules.locale_playback import recover_orphaned_locale_override
from resources.lib.modules.accountmgr_sync import sync_accountmgr_credentials, snapshot_enabled_flags, protect_enabled_flags

g.init_globals(sys.argv)

# A damaged cache.db is replaced now, before anything else has it open
try:
    g.CACHE.check_damage()
except Exception as e:
    g.log(f"Cache damage check failed: {type(e).__name__}", "warning")

do_version_change()

# Snapshot user's intended enabled/disabled state BEFORE Account Manager runs its own
# startup sync, which re-enables services the user has intentionally disabled in Seren.
snapshot_enabled_flags()

# Sync credentials from Account Manager / sibling addons before pre-warming settings
# so all subsequent reads see the correct tokens without requiring manual re-auth.
sync_accountmgr_credentials()

# Pre-warm all settings into memory cache so plugin calls never hit the settings lock
_prewarm_count = g.SETTINGS_CACHE.pre_warm_settings(g.SETTINGS_PATH)

# Store immutable state in window properties so plugin calls skip full re-init
g._store_service_state()

# The most read items into memory, before the widgets ask for them
g.CACHE.preload()

# Pre-warm studio icons into window property so first list render doesn't block on listdir
_ = g.studio_icons

g.log("##################  STARTING SERVICE  ######################")
g.log(f"### {g.ADDON_ID} {g.VERSION}")
g.log(f"### Platform: {g.PLATFORM}")
g.log(f"### Python: {sys.version.split(' ', 1)[0]}")
g.log(f"### SQLite: {sqlite3.sqlite_version}")  # pylint: disable=no-member
g.log(f"### Detected Kodi Version: {g.KODI_VERSION}")
g.log(f"### Detected timezone: {repr(g.LOCAL_TIMEZONE.zone)}")
g.log(f"### Settings pre-warmed: {_prewarm_count}")
g.log("#############  SERVICE ENTERED KEEP ALIVE  #################")

monitor = SerenMonitor()
try:
    # Signal to Account Manager (and any other addon) that Seren's service is ready.
    # Inside try so clearProperty() in finally is always paired with this setProperty.
    xbmcgui.Window(10000).setProperty('seren.service.ready', g.VERSION)
    xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=longLifeServiceManager")')

    try:  # rating popup: the monitor hands it the finished plays
        from resources.lib.modules.rateWatch import RateWatch

        monitor.rate_watch = RateWatch()
    except Exception as e:
        g.log(f"RatePopup: not available - {type(e).__name__}: {e}", "warning")

    do_update_news()
    validate_timezone_detected()
    recover_orphaned_locale_override()
    try:
        g.clear_kodi_bookmarks()
    except TypeError:
        g.log(
            "Unable to clear bookmarks on service init. This is not a problem if it occurs immediately after install.",
            "warning",
        )

    # One interpreter runs the torrent cache cleanup, undesirables and anime mapping steps in turn
    # (three RunPlugins 15 s apart before 3.9.55 - each paid the 4.6-8.5 s interpreter start-up on the Shield).
    xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=startupHousekeeping")')

    # replaces a switched-off service's page with the main menu; started before the wait so a reopen right after startup works
    from resources.lib.modules.menu_redirect import MenuRedirect

    menu_redirect = MenuRedirect()
    menu_redirect.start()

    g.wait_for_abort(45)  # Let widget loads settle; same 45 s the three staggered ticks used to take before the first maintenance run

    # Restore any enabled flags Account Manager re-enabled against the user's intent.
    # AM's startup sync runs within the first 30s; this fires after it has finished.
    protect_enabled_flags()

    # Runs the cross-service sync after a change made in Seren and when a service reports new activity (crosssync.dynamic);
    # does no network work itself, it only starts plugin interpreters (modules/bridgeTrigger.py).
    from resources.lib.modules.bridgeTrigger import BridgeTrigger

    bridge_trigger = BridgeTrigger()
    bridge_trigger.start()

    # Looks every 3 minutes (two small files, no network) whether a paused service may answer again or a saved change can go out
    try:
        from resources.lib.modules.limitWatch import LimitWatch

        limit_watch = LimitWatch()
        limit_watch.start()
    except Exception as e:  # the watcher is an extra: the maintenance cycle still does the same work, only less often
        g.log(f"LimitWatch not started: {e}", "warning")

    loop_number = 0
    while not monitor.abortRequested():
        xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=runMaintenance")')
        if not g.wait_for_abort(15):  # Sleep to make sure tokens refreshed during maintenance
            xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=syncTraktActivities")')
        if not g.wait_for_abort(15):  # Stagger the provider syncs onto separate ticks so their plugin
            xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=syncMDBListActivities")')
        if not g.wait_for_abort(15):  # interpreters are never created all at once (deadlock risk under RLI)
            xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=syncSimklActivities")')
        # WeTrakr's sync on its own tick too, only when signed in and enabled: no extra wait or interpreter for anyone else. Every second
        # loop (the first one included): its daily request limit is shared by all users.
        if loop_number % 2 == 0 and g.wetrakr_active():
            if not g.wait_for_abort(15):
                xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=syncWeTrakrActivities")')
        if not g.wait_for_abort(15):  # Sleep to let the provider syncs above actually complete first
            xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=bridgeSync")')
        if not g.wait_for_abort(30):  # Sleep to make sure we don't possibly clobber settings (the timezone check writes one)
            # Orphaned-metadata cleanup (at most once a day) then the local timezone check, in one interpreter.
            # 30 s = the gap the timezone check had after bridgeSync when it was its own RunPlugin.
            xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=cycleHousekeeping")')
        loop_number += 1
        if g.wait_for_abort(60 * randint(13, 17)):
            break
finally:
    if getattr(monitor, "rate_watch", None):
        monitor.rate_watch.close()
    try:
        bridge_trigger.stop()
        bridge_trigger.join(5)
    except NameError:
        pass  # the service stopped before the trigger was started
    try:
        menu_redirect.stop()
        menu_redirect.join(5)
    except NameError:
        pass  # the service stopped before this watcher was started
    try:
        limit_watch.stop()
        limit_watch.join(5)
    except NameError:
        pass  # the service stopped before the watcher was started
    xbmcgui.Window(10000).clearProperty('seren.service.ready')
    del monitor
    try:
        from resources.lib.database.cache import write_behind

        write_behind.flush()
    except Exception:
        pass
    g.deinit()
