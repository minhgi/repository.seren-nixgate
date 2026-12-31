"""Tell a release of ANOTHER entry of an anime franchise (another season with its own name, a spin-off, a film), or a pack
of only the first season, from the one being watched, by the AniDB titles dump. Pure logic plus two offline database reads;
anything uncertain keeps the release.
A season 1 episode of a later entry (a show numbered as one long season) is located first and treated the same way.
split_pack_files does the same for the files inside a pack; contexts_for_item builds both contexts for an item."""
import html
import re
import unicodedata

_COLON_LIKE = dict.fromkeys(map(ord, "\u02d0\u02d1\ua789"), " ")   # letters used as a colon in file names
_FILM_WORDS = re.compile(r"\b(?:gekijouban|gekijoban|the movie|movie)\b(?: \d{1,2}(?= [^\W\d]))?")    # "Movie 04 - You're Next"
_YEAR_TAIL = re.compile(r" (?:19|20)\d\d$")
# What is left of a title after the show's name when it is only a number or a generic word: numbering differs between AniDB,
# TMDb and fansubs, and the season checks already deal with it
_GENERIC_WORD = re.compile(r"(?:the|season|seasons|part|cour|tv|ovas?|oads?|onas?|specials?|sp|movies?|films?|s?\d+|\d+(?:st|nd|rd|th))$")
_PART_LIST = re.compile(r"(?i)\b(?:part|cour)s?\s*\d+\s*[&+-]\s*\d+")
_SEVERAL = re.compile(
    # not "S2 - 04" or "S2 - 01-13": a spaced dash before a two-digit number is that season's episode
    r"(?i)\b(?!s(?:eason)?[ ._\[(]*(?:0?[2-9]|[1-9]\d)[\])]?\s+-\s+\d{2})s(?:easons?)?[ ._\[(]*0?\d{1,2}\s*(?:[-+&,~]|to|and)\s*(?:s(?:easons?)?[ ._]*)?0?\d{1,2}(?!\d)"
    r"|\bseasons?[ ._]?\d{1,2}(?:\s\d{1,2}(?!\d))+|\bs\d{1,2}(?:[ ._]+s\d{1,2}(?!\d))+"
    r"|\b(?:collection|complete series|all seasons)\b"
    r"|[+&]\s*(?:s(?:eason)?[ ._]?\d|[ivx]{1,4}\b)")


def norm(text):
    text = html.unescape(text or "").translate(_COLON_LIKE)
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text).casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _FILM_WORDS.sub(" ", re.sub(r"[\W_]+", " ", text))
    return re.sub(r" +", " ", text).strip()


def _forms(title):
    name = norm(title)
    return {f for f in (name, _YEAR_TAIL.sub("", name)) if f}


def build_context(show_names, wanted_names, wanted_anidb_id, find_titles):
    """show_names: the show's title + the titles of its first entry; wanted_names: titles of the entry being watched;
    find_titles(word) -> [(anidb_id, title)] of dump titles holding that word. None when there is nothing to compare with."""
    base = {f for n in show_names for f in _forms(n) if len(f.replace(" ", "")) >= 3 and not f.isdigit()}
    wanted = {f for n in wanted_names for f in _forms(n)}
    if not base or not wanted:
        return None
    others = set()
    for word in {max(b.split(), key=len) for b in base}:
        for anidb_id, title in find_titles(word):
            for form in _forms(title):
                padded = f" {form} "
                rests = [padded.replace(f" {b} ", " ", 1).split() for b in base if f" {b} " in padded]
                if not rests:
                    continue
                if int(anidb_id) == int(wanted_anidb_id):
                    wanted.add(form)
                elif form not in base and not any(all(_GENERIC_WORD.match(w) for w in r) for r in rests):
                    others.add(form)
    others = {o for o in others if o not in wanted and not any(w.startswith(o + " ") for w in wanted)}
    if not others:
        return None
    specific = {w for w in wanted if w not in base}
    return {"others": others, "names": sorted(others | specific, key=len, reverse=True)}


def names_other_entry(release_title, context):
    """The other entry's name when the release names one and nothing of the entry being watched, else None."""
    if not context or not release_title:
        return None
    if _SEVERAL.search(_PART_LIST.sub(" ", release_title)):
        return None    # a collection of several seasons
    return _scan(release_title, context)[1]


_LEAD_GROUP = re.compile(r"^(?:\s*(?:\[[^\]]*\]|\{[^}]*\}))+")
_BRACKETS = re.compile(r"\[[^\[\]]*\]|\([^()]*\)|\{[^{}]*\}")
_RANGE = re.compile(r"(?<![\w.])0*(\d{1,4})\s*[-~\u2013]\s*0*(\d{1,4})(?![\w.])")
_CODEC = re.compile(r"(?i)\b(?:(?:8|10)[ ._-]?bits?|[xh][ ._]?26[45])\b")
# Anything here may mean more, or other, than the first season: the pack is kept
_NOT_PLAIN = re.compile(
    r"(?i)\b(?:s\d+|\d+(?:st|nd|rd|th)|seasons?|saisons?|temporadas?|stagion[ei]|staffeln?|parts?|cours?|arc|movies?|films?|ovas?|oads?|onas?"
    r"|collection|complete|series|all|full|saga|trilogy|tvdbid|tvdb|tmdb\w*|imdb\w*|i[iv]|iii|vi{0,3}|(?:19|20)\d\d)\b"
    r"|\u0442\u0432|\u0441\u0435\u0437\u043e\u043d|[\u7b2c\u5b63\u671f]|\+|[\[(]\s*\d{1,2}\s*[\])]")
_QUALITY_WORD = re.compile(
    r"(?:\d{3,4}[pi]|\d{2,3}fps|\d{3,4}x\d{3,4}|bd|bdrip|bdremux|blu|ray|bluray|rip|web|webrip|dl|dvd|dvdrip|remux|hevc|avc|av1|xvid"
    r"|hi10p?|aac|flac|ac3|opus|dts|truehd|dual|multi|audio|batch|tv|uncensored|hdr|sdr|eng|english|dub|dubbed|subs?|subbed|v\d)$")


_SEASON_ONE = re.compile(r"(?i)\b(?:s(?:eason)?[ ._]?0?1|1st[ ._]season)\b(?![ ._]*[-~&,][ ._]*\d)")


def _numbers(name):
    """Every free-standing or SxxExx episode number in a file name."""
    return {int(n) for n in re.findall(r"(?:^| )(?:s\d+)?(?:ep?)?0*(\d{1,4})(?:v\d)?(?= |$)", norm(name))}


def _scan(text, context):
    """(names the entry being watched, the other entry's name or None)."""
    rest, found = f" {norm(text)} ", None
    for name in context["names"]:
        if f" {name} " in rest:
            if name not in context["others"]:
                return True, None
            found = found or name
            rest = rest.replace(f" {name} ", " | ")
    return False, found


def build_first_season(first_names, wanted_names, episodes_before, season_episodes=0, episode=0, entry_episode=0):
    """What first_season_verdict needs, or None. first_names: titles of the show's first entry; episodes_before: episodes of all
    seasons before the watched one; season_episodes: episodes of the watched season; episode / entry_episode: the watched
    episode's number in its season / AniDB entry. 0 = unknown."""
    first = {f for n in first_names for f in _forms(n) if len(f.replace(" ", "")) >= 3 and not f.isdigit()}
    wanted = {f for n in wanted_names for f in _forms(n)}
    if not first or not wanted:
        return None
    numbers = [n for n in (episode, entry_episode) if n]
    return {"names": sorted(first, key=len, reverse=True), "before": episodes_before, "shared": bool(wanted & first),
            "count": season_episodes, "episode": episode, "lowest": min(numbers) if numbers else 0}


def first_season_verdict(release_title, package, context):
    """'hide': certainly a pack of only earlier episodes (a lone 'I', or a range that ends before this season).
    'doubt': probably (the bare show name, or a range that may be this season's own numbering). None: leave it alone."""
    if not context or not release_title:
        return None
    text = _LEAD_GROUP.sub(" ", html.unescape(release_title)).replace("_", " ")
    ranges = [(int(low), int(high)) for low, high in _RANGE.findall(text)]
    text = _CODEC.sub(" ", _RANGE.sub(" ", text))
    stated = False
    if context.get("later"):
        text, stated = _SEASON_ONE.subn(" | ", text, count=1)
        if stated:    # after 'S01' come quality and group words; the name before it decides, unless something speaks of more
            if _NOT_PLAIN.search(text):
                return None
            text = text.split(" | ", 1)[0]
    if len(ranges) > 1 or _NOT_PLAIN.search(text):
        return None
    rest, named = f" {norm(_BRACKETS.sub(' ', text))} ", False
    for name in context["names"]:
        if f" {name} " in rest:
            named, rest = True, rest.replace(f" {name} ", " | ")
    words = [w for w in rest.split() if w != "|" and not _QUALITY_WORD.match(w)]
    if not named or any(w != "i" for w in words):
        return None
    is_pack = package in ("season", "show")
    if ranges:
        low, high = ranges[0]
        if not (is_pack and low <= 1 and low < high <= context["before"]):
            return None
        if not context["shared"] or stated or 0 < context["count"] < high or high < context["lowest"]:
            return "hide"
        return "doubt"
    if words:
        return "hide"
    return "doubt" if is_pack else None


_CJK_NUMBER = "\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u4e03\u516b\u4e5d"


def _states_season(text, seasons):
    for n in seasons:
        cjk = f"|{_CJK_NUMBER[n - 1]}" if 1 <= n <= 9 else ""
        if re.search(rf"(?i)(?<![a-z0-9])s(?:eason)?[ ._]*0?{n}(?!\d)|(?<!\d){n}(?:st|nd|rd|th)[ ._]season"
                     rf"|\u7b2c\s*(?:0?{n}{cjk})\s*[\u5b63\u671f]", text):
            return True
    return False


def _first_season_folder(name, files, context):
    verdict = first_season_verdict(name, "show", context)
    # A bare name is the first season only when the folder is too small to run on to the watched episode
    return verdict == "hide" or (
        verdict == "doubt" and not context["shared"] and 0 < files < context["before"] + context["episode"])


def split_pack_files(paths, release_title, doubtful, seasons, episode_title, context, first_season):
    """(kept, sure): indexes of the pack files that may belong to the entry being watched, and of those that say they do.
    The folders all files share are the pack's own name and tell nothing, except for a pack marked doubtful."""
    parts = [[p for p in path.split("/") if p] for path in paths]
    shared = 0
    while parts and all(len(p) > shared + 1 for p in parts) and len({p[shared] for p in parts}) == 1:
        shared += 1
    sizes = {}
    for p in parts:
        for depth in range(shared, len(p)):
            sizes[tuple(p[:depth])] = sizes.get(tuple(p[:depth]), 0) + 1
    title = norm(episode_title)
    if len(title) < 6 or any(title in name for name in (context or {}).get("others", ())):
        title = None

    later = (first_season or {}).get("later")    # (season name, number in the long season) of an entry inside a long season 1
    folder_numbers = {}
    for p in parts if later else ():
        folder_numbers.setdefault(tuple(p[:-1]), set()).update(_numbers(p[-1]))

    def long_season_verdict(p):
        has_number = later[1] in _numbers(p[-1])
        if title and f" {title} " in f" {norm(p[-1])} ":
            return True
        for depth in range(len(p) - 1, shared - 1, -1):
            if _states_season(p[depth], {later[0]}):
                return True
            if _states_season(p[depth], {1}):
                return has_number
        numbers = folder_numbers[tuple(p[:-1])]
        if later[1] in numbers or (doubtful and _states_season(release_title, {1})):
            return None if has_number else False
        inner = len(p) - 1 > shared    # else the files lie in the pack's own folder and the release name counts
        if not inner and not doubtful:
            return None
        name, files = (p[-2], sizes[tuple(p[:-1])]) if inner else (release_title, len(parts))
        if _first_season_folder(name, files, first_season):
            return False
        # A plain name whose files run to the last earlier episode, past the length of the watched entry
        past = 0 < first_season["count"] < first_season["before"] and first_season["before"] in numbers
        return False if past and first_season_verdict(name, "show", first_season) else None

    def verdict(p):
        levels = range(len(p) - 1, shared - 1, -1)    # the file, then its folders from the nearest up
        for depth in levels if context else ():
            if depth == len(p) - 1 or not _SEVERAL.search(p[depth]):
                wanted, other = _scan(p[depth], context)
                if wanted or other:
                    return wanted
        if later:
            return long_season_verdict(p)
        for depth in levels:
            if _states_season(p[depth], seasons) or (title and depth == len(p) - 1 and f" {title} " in f" {norm(p[depth])} "):
                return True
            if depth < len(p) - 1 and _first_season_folder(p[depth], sizes[tuple(p[:depth + 1])], first_season):
                return False
        return False if doubtful and _first_season_folder(release_title, len(parts), first_season) else None

    verdicts = [verdict(p) for p in parts]
    return [i for i, v in enumerate(verdicts) if v is not False], [i for i, v in enumerate(verdicts) if v]


def contexts_for_item(item_information):
    """(build_context, build_first_season) results for an anime episode; (None, None) when it is not one or its entry is not certain."""
    from resources.lib.common import tools
    from resources.lib.modules.globals import g
    info = item_information["info"]
    if (info.get("mediatype") != g.MEDIA_EPISODE or not tools.is_anime_by_genre(item_information)
            or not g.get_bool_setting('general.smartSearch', True)
            or not g.get_bool_setting('general.smartSearch.anime', True)):
        return None, None
    from resources.lib.database.animeCache import AnimeCache
    from resources.lib.modules.anime.anilist_mapping import get_anime_ids_for_item, locate_later_entry, resolve_episode_entry
    resolved = resolve_episode_entry(item_information)
    # without 'anime_episode' it is the show-level fallback, not a confirmed entry
    if not resolved or "anime_episode" not in resolved[0] or not resolved[0].get("anidb_id"):
        g.log("Other entries: the anime entry of this episode is not known, nothing hidden", "info")
        return None, None
    located = locate_later_entry(item_information, resolved)
    if located and located[0].get("anidb_id"):
        resolved = located[:2]
    else:
        located = None
    wanted_id = resolved[0]["anidb_id"]
    first_id = (get_anime_ids_for_item(item_information) or {}).get("anidb_id")
    cache = AnimeCache()
    wanted_names = cache.get_dump_titles_for_id(wanted_id)
    if not wanted_names:
        g.log(f"Other entries: no titles for AniDB {wanted_id} (title list missing), nothing hidden", "info")
        return None, None
    first_names = cache.get_dump_titles_for_id(first_id) if first_id else []
    season, episode = _number(info.get("season")), _number(info.get("episode"))
    first_season = None
    if first_id and int(first_id) != int(wanted_id) and season >= 2:
        before = max(_number(item_information.get("absoluteNumber")) - episode, 0)
        first_season = build_first_season(first_names, wanted_names, before, _number(item_information.get("episode_count")),
                                          episode, _number(resolved[1]))
    elif located and first_id and int(first_id) != int(wanted_id) and _number(located[0].get("thetvdb_season")) >= 2:
        first_season = build_first_season(first_names, wanted_names, located[2], located[3], located[1], located[1])
        if first_season:
            first_season["later"] = (_number(located[0]["thetvdb_season"]), episode)
    show_names = [info.get("tvshowtitle", "")] + first_names
    return build_context(show_names, wanted_names, wanted_id, cache.find_dump_titles), first_season


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
