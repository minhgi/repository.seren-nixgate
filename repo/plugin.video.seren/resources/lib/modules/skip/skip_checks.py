"""Skip segment checks shared by SerenPlayer and the playback watchdog.

SkipChecks is a plain mixin: the class using it supplies item_information, current_time, total_time, dialogs_enabled,
dialogs_triggered and seekTime(). EarlySkip offers intro and recap while the watchdog still watches a new stream.
"""
import xbmc

from resources.lib.modules.globals import g


class SkipChecks:
    def _init_skip(self):
        # Skip segment handler (intro/recap/credits/preview across anime/TV/movies)
        self._skip_handler = None
        # Per-segment-type one-shot trigger guard. Resets if user seeks back into a segment.
        self._skip_state = {
            "intro": {"inside": False, "shown": False, "last_t": None},
            "recap": {"inside": False, "shown": False, "last_t": None},
            "credits": {"inside": False, "shown": False, "last_t": None},
            "preview": {"inside": False, "shown": False, "last_t": None},
        }

        # Per-type enable toggles (introduced in 3.3.92 — replaces anime.skip* names).
        self._skip_enabled = {
            "intro": g.get_bool_setting("skip.intro"),
            "recap": g.get_bool_setting("skip.recap"),
            "credits": g.get_bool_setting("skip.credits"),
            "preview": g.get_bool_setting("skip.preview"),
        }
        self._skip_auto = {
            "intro":   g.get_bool_setting("skip.autoIntro"),
            "recap":   g.get_bool_setting("skip.autoRecap"),
            "credits": g.get_bool_setting("skip.autoCredits"),
            "preview": g.get_bool_setting("skip.autoPreview"),
        }
        self._skip_offset = g.get_int_setting("skip.offset")
        # (type, index) of credits/preview segments the first-half guard dropped, so each is logged once
        self._skip_guard_logged = set()
        # Auto-skip counts down this many seconds on the overlay before seeking (0 = skip at once, as before 3.9.119)
        self._skip_countdown = max(0, min(15, g.get_int_setting("skip.autoCountdown", 5)))
        # Films with a scene during/after the credits get a "Stay seated" card as the credits begin
        self._stay_seated_enabled = g.get_bool_setting("skip.staySeated", True)
        self._stay_seated_done = False

        # Anime-only fallback timer (used when AniSkip/Anime-Skip have no data)
        self._skip_fallback_delay = g.get_int_setting("anime.skipFallbackDelay")
        self._skip_fallback_duration = g.get_int_setting("anime.skipFallbackDuration")
        self._skip_fallback_offset = g.get_int_setting("anime.skipFallbackOffset")

        # Master switch: off = no lookup (no handler is started), no overlay, no Stay seated card, no anime fallback
        if not g.get_bool_setting("skip.enabled", False):
            self._skip_enabled = dict.fromkeys(self._skip_enabled, False)
            self._stay_seated_enabled = False
            self._skip_fallback_duration = 0

    def _check_skip(self):
        """Check if current playback position is in any enabled skip segment.

        Handles up to four segment types in chronological order:
        - intro:   start..end → "Skip Intro" overlay (or auto-skip when enabled)
        - recap:   start..end → "Skip Recap" overlay
        - credits: start..end → mid-file credits "Skip Credits" overlay
                   start..None (runs to end of media) → trigger Playing Next
        - preview: same dual behaviour as credits

        Re-entry on seek-back is detected and re-shows the overlay once per entry.
        Anime fallback timer (anime.skipFallback*) still applies when no API data
        is available once every source has been asked and the content is anime.
        """
        if not self._skip_handler or not self._skip_handler.ready:
            return

        from resources.lib.modules.skip.skip_handler import end_segment_plausible

        current = int(self.current_time)
        # read before the segments: once True, everything the sources will ever supply is in them
        lookup_done = self._skip_handler.lookup_done
        segments = self._skip_handler.segments

        # Stay seated card for films (own branch: works even when every skip type is switched off)
        if self._stay_seated_enabled and not self._stay_seated_done:
            self._check_stay_seated(current, segments)
        hold_credits = self._holds_credits_skip()

        # Walk segment types in chronological order so the right overlay fires when
        # ranges overlap. A real episode plays as: recap → intro → … → credits → preview.
        for seg_type in ("recap", "intro", "credits", "preview"):
            if not self._skip_enabled.get(seg_type):
                continue

            # A film with a scene during/after the credits: no "Skip Credits" (the Stay seated card says why)
            if seg_type == "credits" and hold_credits:
                continue

            seg_list = segments.get(seg_type) or []
            base_offset = self._skip_offset

            # Anime intro fallback: AniSkip/Anime-Skip miss → use timer
            if (
                seg_type == "intro"
                and not seg_list
                and self._skip_handler.is_anime
                and lookup_done
                and self._skip_fallback_duration > 0
            ):
                seg_list = [(self._skip_fallback_delay,
                             self._skip_fallback_delay + self._skip_fallback_duration)]
                base_offset = self._skip_fallback_offset

            for idx, seg_tup in enumerate(seg_list):
                offset = base_offset
                start, end = seg_tup

                if start is not None and not self._extra_segment_ok(seg_type, start):
                    if (seg_type, idx) not in self._skip_guard_logged:
                        self._skip_guard_logged.add((seg_type, idx))
                        g.log(f"Skip: {seg_type} segment at {start}s ignored (wrong place for the length of the video)", "debug")
                    continue

                # Credits/preview in the first half of the video are bad data (at 0:00 they would open Playing Next or
                # auto-skip at once): ignored, as is every one while the length of the video is unknown
                if seg_type in ("credits", "preview") and not end_segment_plausible(start, self._skip_reference_duration()):
                    self._log_skip_guard(seg_type, idx, start)
                    continue

                # credits/preview with end=None means "runs to end of media" — handle below
                ends_at_media_end = end is None or self._runs_to_media_end(seg_type, end)
                if ends_at_media_end:
                    try:
                        end = max(0, int(self.total_time) - 10)
                    except Exception:
                        continue

                if start is None or end is None or end <= start:
                    continue

                if not self._segment_entry_check((seg_type, idx), current, start, end):
                    continue

                # We've entered the segment for the first time (or re-entered after seek-back)
                self._dispatch_segment(seg_type, start, end, offset, ends_at_media_end)

    def _extra_segment_ok(self, seg_type, start):
        """Times from the extra sources are also held against the length of the video: intro and recap start in its first
        half, credits and preview in its last quarter. Segments of other sources pass."""
        if self._skip_handler.sources.get(seg_type) not in ("introdb.app", "introhater.com"):
            return True
        total = self._skip_reference_duration()
        if total <= 0:
            return True
        if seg_type in ("intro", "recap"):
            return start < total * 0.5
        return start >= total * 0.75

    def _runs_to_media_end(self, seg_type, end):
        """Credits/preview from the extra sources always carry an end time (TheIntroDB leaves it open at the end of the
        file): within 15 s of the end of the video they count as running to the end, so Playing Next handles them."""
        if seg_type not in ("credits", "preview"):
            return False
        if self._skip_handler.sources.get(seg_type) not in ("introdb.app", "introhater.com"):
            return False
        try:
            total = float(self.total_time or 0)
        except (TypeError, ValueError):
            return False
        return total > 0 and end >= total - 15

    def _skip_reference_duration(self):
        """Video length in seconds for the credits guard: the player's, else the metadata runtime, else 0 (unknown)."""
        try:
            if self.total_time and float(self.total_time) > 0:
                return float(self.total_time)
        except (TypeError, ValueError):
            pass
        try:
            return float((self.item_information.get("info") or {}).get("duration") or 0)
        except (TypeError, ValueError, AttributeError):
            return 0

    def _log_skip_guard(self, seg_type, idx, start):
        if (seg_type, idx) in self._skip_guard_logged:
            return
        self._skip_guard_logged.add((seg_type, idx))
        g.log(f"Skip: {seg_type} segment at {start}s ignored (first half of the video, or its length unknown)", "debug")

    def _holds_credits_skip(self):
        """True for a film TMDB says has a scene during/after the credits, while the Stay seated card is switched on.

        While the TMDB lookup is still pending the credits skip waits too (a film resumed at its credits could otherwise
        flash "Skip Credits" before the answer arrives); it fires on a later tick if the film turns out to have no scene."""
        handler = self._skip_handler
        if not (self._stay_seated_enabled and handler and handler.is_movie):
            return False
        if not handler.stingers_ready:
            return True
        return bool(handler.stingers and any(handler.stingers))

    def _check_stay_seated(self, current, segments):
        """Show the Stay seated card once, when the credits of a film with a credits scene begin.

        The credits start comes from TheIntroDB or introdb.app (a credits segment in the second half of the film); without one there is
        no card (nothing tells us where the credits begin). The card only shows within two minutes after that start."""
        handler = self._skip_handler
        if not handler.is_movie or not handler.stingers_ready:
            return
        stingers = handler.stingers
        if not stingers or not any(stingers):
            self._stay_seated_done = True  # no scene, or TMDB could not be asked: nothing more to do this playback
            return

        total = int(self.total_time)
        start = None
        if total >= 600:
            for seg_start, _seg_end in segments.get("credits") or []:
                if (seg_start is not None and total * 0.5 < seg_start < total
                        and self._extra_segment_ok("credits", seg_start)):
                    start = seg_start
                    break
        if start is None:
            self._stay_seated_done = True
            g.log("Stay seated: no source knows where the credits begin, no card", "debug")
            return

        if current < start or current > start + 120:
            return  # not there yet, or resumed/jumped well past the start of the credits (seeking back into it shows the card)
        self._stay_seated_done = True
        g.set_runtime_setting("seren.staySeatedDuring", "1" if stingers[0] else "0")
        g.set_runtime_setting("seren.staySeatedAfter", "1" if stingers[1] else "0")
        xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=showStaySeated")')
        g.log(f"Stay seated: card shown at {current}s (credits from {start}s, during/after={stingers})", "debug")

    def _auto_skip_countdown(self, target):
        """Seconds the overlay counts down before an auto-skip. 0 = skip at once (setting 0, or too little of the segment left)."""
        if self._skip_countdown <= 0:
            return 0
        try:
            room = int(target - self.current_time) - 2  # leave time for the window to open and the last tick
        except Exception:
            return 0
        return max(0, min(self._skip_countdown, room))

    def _show_skip_overlay(self, seg_type, target, src, countdown=0):
        """Open the Skip overlay (through the router, like Playing Next); with countdown it skips by itself at zero."""
        g.set_runtime_setting("seren.skipSegmentEnd", str(int(target)))
        g.set_runtime_setting("seren.skipSegmentType", seg_type)
        if countdown:
            g.set_runtime_setting("seren.skipSegmentCountdown", str(int(countdown)))
        xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=showSkipIntro")')
        extra = f", auto-skip in {countdown}s" if countdown else ""
        g.log(f"Skip: showing {seg_type} overlay (target={target}s, src={src}{extra})", "debug")

    def _segment_entry_check(self, state_key, current, seg_start, seg_end, margin=0.25):
        """One-shot-per-entry guard. Mirrors TheIntroDB addon's re-entry logic.

        Returns True the first poll after the playhead enters the segment range,
        and False on every subsequent poll until the playhead leaves it. If the
        user seeks back into the segment, the next entry yields True again.
        """
        state = self._skip_state.setdefault(
            state_key, {"inside": False, "shown": False, "last_t": None}
        )

        inside = seg_start <= current < (seg_end - margin)
        prev_t = state.get("last_t")

        if not inside:
            state["inside"] = False
            state["shown"] = False
            state["last_t"] = current
            return False

        reentered = (not state["inside"])
        if prev_t is not None and current + margin < prev_t:
            reentered = True

        if reentered:
            state["shown"] = False

        state["inside"] = True
        state["last_t"] = current

        if state["shown"]:
            return False

        state["shown"] = True
        return True

    def _dispatch_segment(self, seg_type, start, end, offset, ends_at_media_end):
        """Auto-skip, fire Playing Next, or show the Skip overlay for a segment."""
        target = end + offset
        src = self._skip_handler.sources.get(seg_type, "?")

        if self._skip_auto.get(seg_type, False):
            # credits/preview at end-of-media with auto-skip on → trigger Playing Next silently
            if seg_type in ("credits", "preview") and ends_at_media_end:
                if self.dialogs_enabled and not self.dialogs_triggered:
                    g.set_runtime_setting("anime.skipOutroEnd", str(int(end)))
                    xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=runPlayerDialogs")')
                    self.dialogs_triggered = True
                    g.log(f"Skip: auto-triggered Playing Next from {seg_type} ({src})", "debug")
            else:
                countdown = self._auto_skip_countdown(target)
                if countdown:
                    self._show_skip_overlay(seg_type, target, src, countdown)
                else:
                    self.seekTime(target)
                    g.log(f"Skip: auto-skipped {seg_type} ({src}) → {target}s", "debug")
            return

        # credits/preview that run to the end of media → use Playing Next dialog
        if seg_type in ("credits", "preview") and ends_at_media_end:
            if self.dialogs_enabled and not self.dialogs_triggered:
                g.set_runtime_setting("anime.skipOutroEnd", str(int(end)))
                xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=runPlayerDialogs")')
                self.dialogs_triggered = True
                g.log(f"Skip: triggered Playing Next from {seg_type} ({src})", "debug")
            return

        # Otherwise show the Skip overlay (intro/recap, or mid-file credits/preview)
        self._show_skip_overlay(seg_type, target, src)


class EarlySkip(SkipChecks):
    """Intro and recap offers while the playback watchdog still watches a new stream; SerenPlayer takes over at commit.

    Deliberately not an xbmc.Player subclass: it must not receive Kodi's playback callbacks. Credits, preview, the Stay
    seated card and the anime fallback timer stay with SerenPlayer."""

    def __init__(self, item_information):
        self.item_information = item_information or {}
        self.current_time = self.total_time = 0
        self.dialogs_enabled, self.dialogs_triggered = False, False
        self._init_skip()
        self._skip_enabled["credits"] = self._skip_enabled["preview"] = False
        self._stay_seated_enabled = False
        self._skip_fallback_duration = 0
        self._fresh_state = self._skip_state
        self.begin_attempt()

    def begin_attempt(self):
        """A new source plays from the start (or the resume point): what the last one offered no longer counts."""
        self._skip_state = {name: dict(value) for name, value in self._fresh_state.items()}
        self._last_position = None
        self._overlay_target = 0
        self._landing = None  # where a skip just put the position, until it plays on from there
        g.clear_runtime_setting("seren.skipSegmentEnd")
        g.clear_runtime_setting("seren.skipSegmentCountdown")

    def start(self):
        """Look the times up, once per item."""
        if self._skip_handler or not (self._skip_enabled["intro"] or self._skip_enabled["recap"]):
            return
        info = self.item_information.get("info") or {}
        mediatype, episode = info.get("mediatype"), info.get("episode") or 0
        if mediatype != g.MEDIA_MOVIE and not (mediatype == g.MEDIA_EPISODE and episode):
            return
        from resources.lib.modules.skip.skip_handler import SkipHandler

        handler = SkipHandler(self.item_information, episode if mediatype == g.MEDIA_EPISODE else 0)
        handler.start()
        self._skip_handler = handler

    def tick(self, position, total, paused):
        """One poll of the watchdog. Nothing is offered while paused or until the position has moved forward."""
        if self._landing is not None and position > self._landing + 0.5:
            self._landing = None
        if paused or not self._skip_handler:
            return
        last, self._last_position = self._last_position, position
        if last is None or position <= last:
            return
        if self._overlay_target and position - last > 5 and position >= self._overlay_target - 15:
            self._landing = position  # the overlay's skip just landed
        self.current_time, self.total_time = position, total
        self._check_skip()

    def overlay_open(self):
        """True while an offered segment is still running, so its overlay may be on screen."""
        try:
            return xbmc.Player().getTime() < self._overlay_target
        except RuntimeError:
            return False

    def buffering_after_skip(self):
        """True from an offered skip until the video plays on: the stream may be buffering at the new position."""
        return self._landing is not None

    def seekTime(self, target):
        self._landing = target
        try:
            xbmc.Player().seekTime(target)
        except RuntimeError:
            pass

    def _show_skip_overlay(self, seg_type, target, src, countdown=0):
        super()._show_skip_overlay(seg_type, target, src, countdown)
        self._overlay_target = target
