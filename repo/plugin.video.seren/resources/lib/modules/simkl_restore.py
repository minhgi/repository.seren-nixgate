"""'Restore Dropped Shows (Simkl)': pick several shows off Simkl's dropped list.

Simkl has no call that only clears a status, and history/remove also wipes the watch history and the rating. So a show with any history
or rating goes to Watching (add-to-list); only a show with neither leaves Simkl through history/remove. Both lists are read live.
"""
import xbmcgui

from resources.lib.modules.globals import g

DROPPED = ("dropped", "notinteresting")
STR_HEADER = 31854


def dropped_rows(api):
    """Dropped shows and anime series, or None when either list could not be read. Rows are checked by status: asked with a word it
    does not know, Simkl answers the WHOLE library."""
    rows = []
    for bucket in ("shows", "anime"):
        try:
            response = api.get(f"sync/all-items/{bucket}/dropped")
            if response is None or not response.ok:
                return None
            body = response.json()  # "null" = an empty list
        except Exception:
            g.log_stacktrace()
            return None
        rows += [
            r
            for r in (body or {}).get(bucket) or []
            if (r or {}).get("status") in DROPPED and r.get("anime_type") != "movie"
        ]
    return rows


def is_empty(row):
    """True only when the row SAYS there is nothing to lose. A missing field counts as something to lose."""
    keys = ("watched_episodes_count", "last_watched_at", "user_rating")
    return (
        all(k in row for k in keys)
        and row["watched_episodes_count"] == 0
        and row["last_watched_at"] is None
        and row["user_rating"] is None
    )


def _restored(response, sent):
    if response is None:
        return 0
    missing = response.get("not_found") or {}
    lost = sum(len(v) if isinstance(v, (list, dict)) else int(v or 0) for v in missing.values())
    return max(0, sent - lost)


def restore(api):
    from resources.lib.modules import outbox

    dialog = xbmcgui.Dialog()
    title = g.get_language_string(STR_HEADER)
    g.show_busy_dialog()
    try:
        rows = dropped_rows(api)
    finally:
        g.close_busy_dialog()
    if rows is None:
        g.log("Simkl restore: the dropped list could not be read", "error")
        g.notification(g.ADDON_NAME, g.get_language_string(30287))
        return
    choices = []
    for row in rows:
        show = row.get("show") or {}
        simkl_id = (show.get("ids") or {}).get("simkl")
        if simkl_id:
            year = show.get("year")
            label = f"{show.get('title') or simkl_id}" + (f" ({year})" if year else "")
            choices.append((int(simkl_id), label, row))
    choices.sort(key=lambda c: c[1].lower())
    if not choices:
        g.notification(g.ADDON_NAME, g.get_language_string(31550))
        return
    picked = dialog.multiselect(title, [c[1] for c in choices])
    if not picked:
        return
    keep = [choices[i][0] for i in picked if not is_empty(choices[i][2])]
    empty = [choices[i][0] for i in picked if is_empty(choices[i][2])]
    total = 0
    if keep:  # history or a rating: never history/remove
        body = {"shows": [{"to": "watching", "ids": {"simkl": i}} for i in keep]}
        total += _restored(api.post_json("sync/add-to-list", body), len(keep))
    if empty:
        with outbox.list_change():  # it must never be saved as a whole-show unwatch if Simkl pauses right here
            total += _restored(api.post_json("sync/history/remove", {"shows": [{"ids": {"simkl": i}} for i in empty]}), len(empty))
    if total:
        if total < len(picked):
            g.log(f"Simkl restore: {total} of {len(picked)} restored", "warning")
        g.notification(g.ADDON_NAME, g.get_language_string(31549).format(total))
    elif not outbox.saved_recently("simkl"):  # saved for later: that pop-up has already said so
        g.log("Simkl restore: nothing was restored", "error")
        g.notification(g.ADDON_NAME, g.get_language_string(30287))
    g.container_refresh()  # never trigger_widget_refresh here: it deadlocked the other restore actions (3.9.7)
