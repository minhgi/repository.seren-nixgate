import xbmcgui

from resources.lib.modules.globals import g


def configured_providers():
    providers = []
    if g.get_setting('trakt.auth') and g.get_bool_setting('trakt.enabled', False):
        providers.append('trakt')
    if g.get_setting('mdblist.enabled') == "true" and (g.get_setting('mdblist.auth') or g.get_setting('mdblist.apikey')):
        providers.append('mdblist')
    if g.simkl_signed_in() and g.get_bool_setting('simkl.enabled'):
        providers.append('simkl')
    return providers


def _wetrakr_configured():
    """WeTrakr has its own local copy (database/wetrakr_sync) but is NOT a bridge service: it never counts towards the two services the
    cross-service sync needs, so it is kept out of configured_providers()"""
    return bool(g.get_setting('wetrakr.auth')) and g.get_bool_setting('wetrakr.enabled', True)


def clear_all_sync():
    """Clear-button gateway: resets each configured provider's sync cursor via its
    existing bare primitive, not clear_last_sync() - that already notifies per-provider,
    and firing 2-3 near-identical "Seren" toasts back to back (no submenu context left to
    tell them apart) would read as a duplicate-fire bug. One combined notification instead."""
    providers = configured_providers()
    cleared = []

    if 'trakt' in providers:
        from resources.lib.database.trakt_sync import TraktSyncDatabase

        TraktSyncDatabase().flush_activities()
        cleared.append("Trakt")

    if 'mdblist' in providers:
        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        MDBListSyncDatabase().set_base_activities()
        cleared.append("MDBList")

    if 'simkl' in providers:
        from resources.lib.database.simkl_sync import SimklSyncDatabase

        SimklSyncDatabase().set_base_activities()
        cleared.append("Simkl")

    if _wetrakr_configured():
        from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

        WeTrakrSyncDatabase().set_base_activities()
        cleared.append("WeTrakr")

    if cleared:
        g.notification(g.ADDON_NAME, g.get_language_string(31127).format(", ".join(cleared)))


def force_all_sync():
    """Force-button gateway: calls each configured provider's existing, unchanged
    force-sync entry point and lets its own notification fire naturally - each is
    already content-differentiated by item count, so unlike Clear there's no
    identical-toast ambiguity to solve here."""
    providers = configured_providers()

    if 'trakt' in providers:
        from resources.lib.database.trakt_sync.activities import TraktSyncDatabase

        trakt_db = TraktSyncDatabase()
        trakt_db.flush_activities()
        trakt_db.sync_activities()

    if 'mdblist' in providers:
        from resources.lib.database.mdblist_sync.activities import MDBListSyncDatabase

        MDBListSyncDatabase().force_sync()

    if 'simkl' in providers:
        from resources.lib.database.simkl_sync.activities import SimklSyncDatabase

        SimklSyncDatabase().force_sync()

    if _wetrakr_configured():
        from resources.lib.database.wetrakr_sync.activities import WeTrakrSyncDatabase

        WeTrakrSyncDatabase().force_sync()

    if len(providers) >= 2:
        from resources.lib.modules.bridgeSync import run as run_bridge_sync

        run_bridge_sync(force=True)


def clean_mdblist_progress():
    """Clean up MDBList In Progress: remove the resume points of titles already watched. The list is shown first, and
    nothing is removed unless MDBList's resume points and the whole watched history could be read."""
    if "mdblist" not in configured_providers():
        return

    from resources.lib.indexers.mdblist import MDBListAPI
    from resources.lib.modules import playback_cleanup

    from resources.lib.modules import bridgeSync

    if bridgeSync.is_running():
        xbmcgui.Dialog().ok(g.get_language_string(31903), g.get_language_string(31910))
        return

    def fetch(*path, **query):
        return api.get_json("/".join(path), **query)

    api = MDBListAPI()
    title = g.get_language_string(31903)
    g.show_busy_dialog()
    try:
        found = playback_cleanup.find(fetch)
    finally:
        g.close_busy_dialog()
    if found is None:
        xbmcgui.Dialog().ok(title, g.get_language_string(31905))
        return
    if not found:
        xbmcgui.Dialog().ok(title, g.get_language_string(31906))
        return

    labels = [f"{item['title']}  ({item['progress']:.0f}%)" for item in found]
    picked = xbmcgui.Dialog().multiselect(g.get_language_string(31907), labels, preselect=playback_cleanup.preticked(found))
    if not picked:
        return
    if not xbmcgui.Dialog().yesno(title, g.get_language_string(31908).format(len(picked))):
        return

    g.show_busy_dialog()
    try:
        still = playback_cleanup.unchanged(fetch, [found[index] for index in picked])
        removed = sum(1 for item in still or [] if _clear_mdblist_resume_point(api, item))
    finally:
        g.close_busy_dialog()
    g.log(f"MDBList clean up: {len(found)} finished, {len(picked)} chosen, {removed} removed", "info")
    xbmcgui.Dialog().ok(title, g.get_language_string(31909).format(removed, len(picked)))
    g.container_refresh()
    g.trigger_widget_refresh()  # last: it waits for the Home window


def _clear_mdblist_resume_point(api, item):
    """POST /scrobble/clear for one entry of playback_cleanup.find(). True when MDBList accepted it. The local
    resume point goes too, unless another one of the same title is being kept."""
    try:
        response = api.post("scrobble/clear", {"id": item["id"]})
    except Exception as e:
        g.log(f"MDBList clean up: not removed - {type(e).__name__}", "warning")
        return False
    if response is None or not response.ok:
        return False
    if item["shared"]:
        return True

    from resources.lib.database.mdblist_sync.activities import MDBListSyncDatabase
    from resources.lib.modules import resumeCleared

    media, tmdb_id = item["key"][0], item["key"][1]
    season, number = item["key"][2:] if media == "episode" else (None, None)
    try:
        MDBListSyncDatabase().remove_bookmark(tmdb_id, media, season, number)
    except Exception as e:
        g.log(f"MDBList clean up: local resume point not cleared - {type(e).__name__}", "warning")
    resumeCleared.note("movie" if media == "movie" else "tv", tmdb_id, season, number)
    resumeCleared.note_other_addon("movie" if media == "movie" else "tv", tmdb_id, season, number)
    return True


def rebuild_all_sync():
    """Rebuild-button gateway: physically drops and recreates each configured provider's
    database tables (a heavier reset than Force/Clear's cursor-only reset - see each
    provider's re_build_database()), then resyncs. One confirm dialog up front covers
    every provider about to be wiped, since this is destructive; each provider then runs
    silently and lets its own resync notification fire naturally, same reasoning as
    force_all_sync() above."""
    providers = configured_providers()
    if not providers and not _wetrakr_configured():
        return

    if not xbmcgui.Dialog().yesno(g.ADDON_NAME, g.get_language_string(30179)):
        return

    if 'trakt' in providers:
        from resources.lib.database.trakt_sync import TraktSyncDatabase

        TraktSyncDatabase().re_build_database(silent=True)

    if 'mdblist' in providers:
        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        MDBListSyncDatabase().re_build_database(silent=True)

    if 'simkl' in providers:
        from resources.lib.database.simkl_sync import SimklSyncDatabase

        SimklSyncDatabase().re_build_database(silent=True)

    if _wetrakr_configured():
        from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

        WeTrakrSyncDatabase().re_build_database(silent=True)

    if len(providers) >= 2:
        from resources.lib.modules.bridgeSync import run as run_bridge_sync

        run_bridge_sync(force=True)
