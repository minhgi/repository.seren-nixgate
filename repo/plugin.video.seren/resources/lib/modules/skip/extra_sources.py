"""Extra skip-segment sources, asked only for what TheIntroDB (and, for anime, AniSkip / Anime-Skip) did not supply.

- introdb.app    TV episodes, and the end credits of films. Spec: https://api.introdb.app/openapi.json
- introhater.com TV episodes only: its film entries are mostly unverified, and some film ids return a TV show's episodes.
  Spec: https://introhater.com/api-docs/

Both take the SHOW's IMDb id plus season and episode, need no key and publish their data under the ODbL.
Times are checked strictly, because a wrong segment makes playback jump when auto-skip is on.
"""

import re

import requests

from resources.lib.modules.globals import g

_TIMEOUT = (3.05, 5)  # connect, read
_IMDB_ID = re.compile(r"tt\d{7,8}")
_LENGTH = {"intro": (5, 300), "recap": (5, 480), "credits": (5, 600), "preview": (5, 300)}  # seconds: min, max
_FILM_CREDITS_MAX = 1800


def _get_json(name, url, params=None):
    try:
        resp = requests.get(
            url, params=params, headers={"Accept": "application/json", "User-Agent": "Seren"}, timeout=_TIMEOUT
        )
        if not resp.ok:
            g.log(f"{name}: HTTP {resp.status_code}", "debug")
            return None
        return resp.json()
    except (requests.RequestException, ValueError) as e:
        g.log(f"{name}: no usable reply: {e}", "debug")
        return None


def _number(value):
    """value as a float, 0.0 when it is not one."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _checked(seg_type, start, end, season, episode, runtime):
    """(start, end) in seconds, or None when the times cannot be right."""
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError):
        return None
    runtime = _number(runtime)
    shortest, longest = _LENGTH[seg_type]
    if seg_type == "credits" and season is None:  # a film
        longest = _FILM_CREDITS_MAX
    if not (start >= 0 and shortest <= end - start <= longest):
        return None
    if seg_type == "recap" and (season, episode) == (1, 1):
        return None  # nothing to recap yet
    if runtime > 0:
        if seg_type in ("intro", "recap") and start >= runtime * 0.5:
            return None
        if seg_type in ("credits", "preview") and start < runtime * 0.5:
            return None
    return start, end


def query_introdb(imdb_id, season, episode, is_movie, runtime):
    """({type: (start, end)}, {types the community says do not exist}) from introdb.app."""
    params = {"imdb_id": imdb_id}
    if is_movie:
        params["is_movie"] = "true"
    else:
        params.update(season=season, episode=episode)
    data = _get_json("introdb.app", "https://api.introdb.app/segments", params)
    if not isinstance(data, dict):
        return {}, set()

    found, absent = {}, set()
    post = data.get("post_credits")
    post_start = _number(post.get("start_sec")) if isinstance(post, dict) else 0.0
    for key, seg_type in (("intro", "intro"), ("recap", "recap"), ("outro", "credits")):
        if data.get(f"no_{key}") is True:
            absent.add(seg_type)
            continue
        seg = data.get(key)
        if not isinstance(seg, dict):
            continue
        start, end = seg.get("start_sec"), seg.get("end_sec")
        if seg_type == "credits" and post_start and _number(start) < post_start < _number(end):
            end = post_start  # do not skip the scene after the credits
        times = _checked(seg_type, start, end, season, episode, runtime)
        if times:
            found[seg_type] = times
    return found, absent


def query_introhater(imdb_id, season, episode, is_movie, runtime):
    """Same result shape from introhater.com: verified entries of exactly this episode, best first."""
    if is_movie:
        return {}, set()
    video_id = f"{imdb_id}:{season}:{episode}"
    data = _get_json("introhater.com", f"https://introhater.com/api/segments/{video_id}")
    if not isinstance(data, list):
        return {}, set()

    rows = [
        row for row in data
        if isinstance(row, dict)
        and row.get("verified") is True  # missing on some entries
        and not row.get("reportCount")
        and not row.get("seriesSkip")  # one time for every episode of the show: a guess for this one
        and row.get("videoId", video_id) == video_id
    ]
    rows.sort(key=lambda row: (_number(row.get("confidence")), _number(row.get("submissionCount"))), reverse=True)
    types = {"intro": "intro", "recap": "recap", "credits": "credits", "outro": "credits", "preview": "preview"}
    found = {}
    for row in rows:
        seg_type = types.get(str(row.get("label") or "").lower())
        if not seg_type or seg_type in found:
            continue
        times = _checked(seg_type, row.get("start"), row.get("end"), season, episode, runtime)
        if times:
            found[seg_type] = times
    return found, set()


# name (also the source label), on/off setting, query, segment types it can supply; in the order they are asked
SOURCES = (
    ("introdb.app", "skip.introDb", query_introdb, {"intro", "recap", "credits"}),
    ("introhater.com", "skip.introHater", query_introhater, {"intro", "recap", "credits", "preview"}),
)


def valid_imdb_id(imdb_id):
    """The id as text when it is an IMDb title id both services accept, else None."""
    text = str(imdb_id or "").strip()
    return text if _IMDB_ID.fullmatch(text) else None
