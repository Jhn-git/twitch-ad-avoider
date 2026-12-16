"""JS-callable API surface for the pywebview-based Twitch viewer."""

from __future__ import annotations

import base64
import binascii
import json
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from src.config_manager import ConfigManager
from src.constants import CLIPS_DIR, DEFAULT_SETTINGS, QUALITY_OPTIONS
from src.exceptions import ValidationError
from src.favorites_manager import FavoriteChannelInfo, FavoritesManager
from src.logging_config import get_logger, reconfigure_logging_from_config
from src.status_monitor import StatusMonitor
from src.stream_preview import StreamPreviewInfo, fetch_stream_preview_info
from src.system_idle import get_system_idle_seconds
from src.validators import validate_channel_name
from src.web_stream_service import (
    WebStreamService,
    open_path_in_explorer,
    reveal_path_in_explorer,
)

logger = get_logger(__name__)

STATUS_CHECK_ERROR_MESSAGES = {
    "offline": "Can't reach Twitch - check your connection (showing last known status)",
    "timeout": "Twitch status check timed out (showing last known status)",
    "server": "Twitch is having issues right now (showing last known status)",
    "other": "Status check failed, showing last known status",
}


class TwitchViewerAPI:
    """Single Python bridge object exposed as ``window.pywebview.api``."""

    def __init__(
        self,
        config: ConfigManager,
        launch_channel: Optional[str] = None,
        launch_quality: str = "best",
    ):
        self._config = config
        self._window = None
        self._shutting_down = False
        self._favorites = FavoritesManager()
        self._status_monitor = StatusMonitor(
            check_timeout=self._int_setting("favorites_check_timeout", 5)
        )
        self._status_check_failing = False
        self._selected_channel = self._normalize_optional_channel(launch_channel)
        self._launch_quality = launch_quality if launch_quality in QUALITY_OPTIONS else "best"
        self._activity: list[dict[str, Any]] = []
        self._preview_cache: dict[str, dict[str, Any]] = {}
        self._stream_service = WebStreamService(
            config,
            push_event=self._on_stream_event,
            add_activity=self._add_activity,
        )
        threading.Thread(target=self._stream_service.purge_expired_recordings, daemon=True).start()

    # ------------------------------------------------------------------
    # Window and pushes
    # ------------------------------------------------------------------

    def set_window(self, window) -> None:
        self._window = window

    def toggle_fullscreen(self) -> dict:
        if not self._window:
            return {"ok": False, "error": "Window not ready"}
        self._window.toggle_fullscreen()
        return {"ok": True}

    def shutdown(self) -> None:
        # Runs synchronously on the UI thread via window.events.closing. Must be set
        # before stopping the stream service, since stop()/_add_activity() still push
        # JS events; evaluate_js() blocks on a continuation that can only be delivered
        # by this same (currently blocked) UI thread, deadlocking the close.
        self._shutting_down = True
        self._stream_service.shutdown()

    def _push(self, js_global: str, data: Any) -> None:
        if not self._window or self._shutting_down:
            return
        try:
            payload = json.dumps(data)
            self._window.evaluate_js(f"window.{js_global} && window.{js_global}({payload})")
        except Exception:
            logger.debug("JS push failed for %s", js_global, exc_info=True)

    def _on_stream_event(self, event: dict) -> None:
        self._push("__onStreamEvent", event)

    def _add_activity(self, level: str, message: str, category: Optional[str] = None) -> None:
        entry = {
            "id": f"a{int(time.time() * 1000)}-{len(self._activity)}",
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "message": message,
            "category": category or "APP",
        }
        self._activity.append(entry)
        self._activity = self._activity[-500:]
        self._push("__onActivity", entry)

    # ------------------------------------------------------------------
    # Bootstrap
    # ------------------------------------------------------------------

    def get_initial_state(self) -> dict:
        settings = self._config.get_all()
        if self._selected_channel is None:
            favorites = self._favorites.get_favorites_with_status()
            if favorites:
                self._selected_channel = favorites[0].channel_name
        preview = self._preview_payload(self._selected_channel) if self._selected_channel else None

        return {
            "settings": settings,
            "qualities": QUALITY_OPTIONS,
            "favorites": self._favorites_payload(),
            "selected_channel": self._selected_channel,
            "launch_quality": self._launch_quality,
            "preview": preview,
            "stream": self._stream_service.get_state(),
            "ui_state": self._ui_state_payload(settings),
            "activity": self._activity[-100:],
        }

    def _ui_state_payload(self, settings: dict) -> dict:
        return {
            "stream_manager_left_sidebar_open": settings.get(
                "stream_manager_left_sidebar_open", True
            ),
            "stream_manager_right_sidebar_open": settings.get(
                "stream_manager_right_sidebar_open", True
            ),
            "stream_manager_activity_drawer_open": settings.get(
                "stream_manager_activity_drawer_open", False
            ),
            "stream_manager_clip_duration_seconds": settings.get(
                "stream_manager_clip_duration_seconds", 30
            ),
            "stream_manager_edit_after_clip": settings.get("stream_manager_edit_after_clip", True),
            "volume": settings.get("volume", 0.2),
        }

    # ------------------------------------------------------------------
    # Favorites and preview
    # ------------------------------------------------------------------

    def get_favorites(self) -> list[dict]:
        return self._favorites_payload()

    def add_favorite(self, channel: str) -> dict:
        try:
            normalized = validate_channel_name(channel)
        except ValidationError as exc:
            return {"ok": False, "error": str(exc)}
        if not self._favorites.add_favorite(normalized):
            return {"ok": False, "error": "Favorite already exists"}
        # New favorites default to is_live=False and would otherwise sit that
        # way until the next scheduled favorites_refresh_interval tick - check
        # the new channel immediately so an already-live streamer shows live
        # right away instead of looking offline for up to that whole interval.
        # Best-effort: an empty result means the check itself failed (network
        # error), so leave the default False rather than fail the whole add.
        self._status_monitor.update_timeout(self._int_setting("favorites_check_timeout", 5))
        status_results = self._status_monitor.check_channels([normalized])
        if status_results:
            self._favorites.update_channel_statuses(status_results)
        self._add_activity("info", f"Added favorite: {normalized}", "FAVORITES")
        payload = self._favorites_payload()
        self._push("__onFavoritesUpdated", payload)
        return {"ok": True, "favorites": payload}

    def remove_favorite(self, channel: str) -> dict:
        if not self._favorites.remove_favorite(channel):
            return {"ok": False, "error": "Favorite not found"}
        if self._selected_channel == channel:
            self._selected_channel = None
        self._add_activity("info", f"Removed favorite: {channel}", "FAVORITES")
        payload = self._favorites_payload()
        self._push("__onFavoritesUpdated", payload)
        return {"ok": True, "favorites": payload, "selected_channel": self._selected_channel}

    def toggle_pin(self, channel: str) -> dict:
        new_state = self._favorites.toggle_pin(channel)
        payload = self._favorites_payload()
        self._push("__onFavoritesUpdated", payload)
        return {"ok": True, "is_pinned": new_state, "favorites": payload}

    def refresh_favorites(self, pinned_only: bool = False) -> dict:
        if pinned_only:
            favorites = [
                info.channel_name
                for info in self._favorites.get_favorites_with_status()
                if info.is_pinned
            ]
        else:
            favorites = self._favorites.get_favorites()
        if not favorites:
            return {"ok": True, "favorites": []}
        self._status_monitor.update_timeout(self._int_setting("favorites_check_timeout", 5))
        status_results = self._status_monitor.check_channels(favorites)
        if not status_results:
            reason = self._status_monitor.last_error_kind or "other"
            message = STATUS_CHECK_ERROR_MESSAGES.get(reason, STATUS_CHECK_ERROR_MESSAGES["other"])
            # Only log the first failure of a streak; the frontend retries on a short
            # backoff while the network is down and would otherwise flood the drawer.
            if not self._status_check_failing:
                self._status_check_failing = True
                self._add_activity("warning", message, "FAVORITES")
            return {"ok": False, "error": message, "reason": reason}
        if self._status_check_failing:
            self._status_check_failing = False
            self._add_activity("info", "Twitch status check recovered", "FAVORITES")
        highlight_test_mode = bool(self._config.get("favorite_live_highlight_test_mode", False))
        newly_live: list[str] = []
        for channel, is_live in status_results.items():
            if not is_live:
                continue
            previous = self._favorites.get_channel_info(channel)
            # Test mode re-fires every live channel each refresh so the rail animations
            # and notification tone can be exercised without waiting for a real go-live.
            if highlight_test_mode or (previous and not previous.is_live):
                newly_live.append(channel)
        self._favorites.update_channel_statuses(status_results)
        payload = self._favorites_payload()
        self._push("__onFavoritesUpdated", payload)
        live_count = sum(1 for is_live in status_results.values() if is_live)
        scope_label = "Pinned refresh" if pinned_only else "Refresh"
        self._add_activity(
            "info",
            f"{scope_label} complete: {live_count}/{len(status_results)} live",
            "FAVORITES",
        )
        pinned = {item["channel_name"] for item in payload if item.get("is_pinned")}
        toast_channels = self._scoped_channels(
            newly_live, pinned, "favorite_live_notification_scope"
        )
        if toast_channels:
            self._push(
                "__onToast",
                {"kind": "success", "message": ", ".join(toast_channels) + " live"},
            )
        sound_channels = self._scoped_channels(newly_live, pinned, "favorite_live_sound_scope")
        if sound_channels:
            self._push("__onFavoriteLiveSound", {"channels": sound_channels})
        animated_channels = self._scoped_channels(
            newly_live, pinned, "favorite_live_animation_scope"
        )
        if animated_channels:
            self._push("__onFavoritesCameOnline", {"channels": animated_channels})
        return {"ok": True, "favorites": payload}

    def _scoped_channels(
        self,
        channels: list[str],
        pinned: set[str],
        setting_key: str,
    ) -> list[str]:
        """Narrow a newly-live channel list to the scope configured for one signal."""
        scope = self._config.get(setting_key, DEFAULT_SETTINGS[setting_key])
        if scope == "off":
            return []
        if scope == "pinned":
            return [channel for channel in channels if channel in pinned]
        return list(channels)

    def select_channel(self, channel: str) -> dict:
        try:
            normalized = validate_channel_name(channel)
        except ValidationError as exc:
            return {"ok": False, "error": str(exc)}
        self._selected_channel = normalized
        preview = self._cached_preview_payload(normalized)
        return {"ok": True, "selected_channel": normalized, "preview": preview}

    def get_preview(self, channel: str) -> dict:
        try:
            normalized = validate_channel_name(channel)
        except ValidationError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "preview": self._preview_payload(normalized)}

    def _favorites_payload(self) -> list[dict]:
        return [
            self._favorite_payload(info) for info in self._favorites.get_favorites_with_status()
        ]

    def _favorite_payload(self, info: FavoriteChannelInfo) -> dict:
        return {
            "channel_name": info.channel_name,
            "is_live": info.is_live,
            "is_pinned": info.is_pinned,
            "profile_image_url": self._profile_image_for_channel(info.channel_name),
            "last_checked": self._datetime_payload(info.last_checked),
            "last_seen_live": self._datetime_payload(info.last_seen_live),
        }

    def _preview_payload(self, channel: Optional[str]) -> Optional[dict]:
        if not channel:
            return None
        info = fetch_stream_preview_info(
            channel,
            timeout=self._int_setting("network_timeout", 30),
        )
        payload = self._stream_preview_payload(info)
        # A failed fetch (DNS blip, GQL 503, timeout) degrades to a result with
        # no profile image. Keep the last known avatar instead of caching None,
        # otherwise the next favorites payload blanks an avatar that had loaded.
        if not payload["profile_image_url"]:
            payload["profile_image_url"] = self._profile_image_for_channel(payload["channel"])
        self._preview_cache[payload["channel"]] = payload
        return payload

    def _cached_preview_payload(self, channel: str) -> dict:
        return self._preview_cache.get(
            channel,
            {
                "channel": channel,
                "is_live": False,
                "title": None,
                "preview_image_url": None,
                "profile_image_url": None,
                "viewer_count": None,
            },
        )

    def _stream_preview_payload(self, info: StreamPreviewInfo) -> dict:
        return {
            "channel": info.channel,
            "is_live": info.is_live,
            "title": info.title,
            "preview_image_url": self._cache_busted_preview_url(info.preview_image_url),
            "profile_image_url": info.profile_image_url,
            "viewer_count": info.viewer_count,
        }

    def _cache_busted_preview_url(self, url: Optional[str]) -> Optional[str]:
        """Append a cache-busting query param so repeated fetches of the same
        channel produce a visually distinct URL.

        Twitch's GQL previewImageURL is a stable, templated CDN URL for a
        given channel+resolution - the URL text itself never changes between
        calls even though Twitch refreshes the image bytes behind it
        periodically. Without this, the <img src> never changes, so React
        never re-renders it and the browser's own HTTP image cache would
        serve stale bytes for that exact URL even if it did.
        """
        if not url:
            return url
        separator = "&" if "?" in url else "?"
        return f"{url}{separator}_t={int(time.time())}"

    def _profile_image_for_channel(self, channel: str) -> Optional[str]:
        cached = self._preview_cache.get(channel)
        if not cached:
            return None
        value = cached.get("profile_image_url")
        return value if isinstance(value, str) and value else None

    # ------------------------------------------------------------------
    # Stream and clip actions
    # ------------------------------------------------------------------

    def start_stream(self, channel: Optional[str] = None, quality: Optional[str] = None) -> dict:
        target_channel = channel or self._selected_channel
        if not target_channel:
            return {"ok": False, "error": "No channel selected"}
        target_quality = quality or self._config.get("preferred_quality", "best")
        try:
            state = self._stream_service.start(target_channel, target_quality)
            self._selected_channel = state.get("channel") or target_channel
            return {"ok": True, "stream": state}
        except Exception as exc:
            logger.error("Failed to start stream", exc_info=True)
            self._add_activity("error", f"Stream error: {exc}", "STREAM")
            return {"ok": False, "error": str(exc), "stream": self._stream_service.get_state()}

    def stop_stream(self) -> dict:
        return {"ok": True, "stream": self._stream_service.stop()}

    def check_auto_stop_on_unfocus(self) -> dict:
        """Stop playback if truly away from the PC while unfocused.

        Called by the frontend on a short poll while the app window lacks OS
        focus. Only stops once real system-wide input idle time (not just
        window focus) clears the configured threshold - staying active in
        another window keeps resetting idle time, so this never fires just
        because the user is busy elsewhere.
        """
        if not self._config.get("auto_stop_on_unfocus_enabled", True):
            return {"ok": True, "stopped": False}
        state = self._stream_service.get_state()
        if not state.get("active"):
            return {"ok": True, "stopped": False}
        threshold = self._int_setting("auto_stop_on_unfocus_seconds", 300)
        if get_system_idle_seconds() < threshold:
            return {"ok": True, "stopped": False}

        channel = state.get("channel")
        self._stream_service.stop()
        self._push(
            "__onToast",
            {
                "kind": "info",
                "message": (
                    f"{channel} stopped - away from PC"
                    if channel
                    else "Stream stopped - away from PC"
                ),
            },
        )
        return {"ok": True, "stopped": True}

    def get_stream_state(self) -> dict:
        return self._stream_service.get_state()

    def get_recording_segments(self, channel: Optional[str] = None) -> dict:
        target_channel = channel or self._selected_channel
        if not target_channel:
            return {"ok": False, "error": "No channel selected"}
        try:
            segments = self._stream_service.get_recording_segments(target_channel)
        except ValidationError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "segments": segments}

    def create_clip(
        self,
        duration_seconds: Optional[int] = None,
        behind_live_seconds: float = 0.0,
        edit_after_clipping: bool = True,
    ) -> dict:
        seconds = duration_seconds or self._int_setting("stream_manager_clip_duration_seconds", 30)
        if not self._config.set("stream_manager_clip_duration_seconds", seconds):
            return {"ok": False, "error": "Invalid clip duration"}
        result = self._stream_service.create_clip(
            seconds,
            behind_live_seconds,
            prepare_provisional_preview=edit_after_clipping is not False,
        )
        if not result.get("ok"):
            self._add_activity("error", result.get("error", "Clip failed"), "CLIP")
        return result

    def get_recent_clip(self) -> dict:
        return self._stream_service.get_recent_clip()

    def request_clip_tail_extension(self, clip_id: str, seconds: float = 5.0) -> dict:
        return self._stream_service.request_clip_tail_extension(clip_id, seconds)

    def retry_clip_edit_preparation(self, clip_id: str) -> dict:
        return self._stream_service.retry_clip_edit_preparation(clip_id)

    def save_clip_edit(
        self,
        clip_id: str,
        start_seconds: float,
        end_seconds: float,
        title: str = "",
    ) -> dict:
        return self._stream_service.save_clip_edit(
            clip_id,
            start_seconds,
            end_seconds,
            title,
        )

    def open_channel(self, channel: Optional[str] = None) -> dict:
        target = channel or self._selected_channel
        if not target:
            return {"ok": False, "error": "No channel selected"}
        webbrowser.open(f"https://www.twitch.tv/{target}")
        return {"ok": True}

    def open_chat(self, channel: Optional[str] = None) -> dict:
        target = channel or self._selected_channel
        if not target:
            return {"ok": False, "error": "No channel selected"}
        webbrowser.open(f"https://www.twitch.tv/popout/{target}/chat?popout=")
        return {"ok": True}

    def open_clips_folder(self) -> dict:
        open_path_in_explorer(Path(self._config.get("clip_directory", str(CLIPS_DIR))))
        return {"ok": True}

    def save_screenshot(self, data_url: str, channel: Optional[str] = None) -> dict:
        target = channel or self._selected_channel or "screenshot"
        _header, _, encoded = (data_url or "").partition(",")
        if not encoded:
            return {"ok": False, "error": "Invalid image data"}
        try:
            image_bytes = base64.b64decode(encoded)
        except (binascii.Error, ValueError):
            return {"ok": False, "error": "Invalid image data"}

        clip_dir = Path(self._config.get("clip_directory", str(CLIPS_DIR)))
        screenshot_dir = clip_dir / "screenshots"
        try:
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = screenshot_dir / f"{target}_{timestamp}.png"
            output_path.write_bytes(image_bytes)
        except OSError as exc:
            self._add_activity("error", f"Screenshot failed: {exc}", "SCREENSHOT")
            return {"ok": False, "error": str(exc)}

        self._add_activity("success", f"Screenshot saved: {output_path}", "SCREENSHOT")
        self._on_stream_event({"type": "screenshot_created", "path": str(output_path)})
        return {"ok": True, "path": str(output_path)}

    def reveal_in_explorer(self, path: str) -> dict:
        reveal_path_in_explorer(Path(path))
        return {"ok": True}

    # ------------------------------------------------------------------
    # Settings and UI state
    # ------------------------------------------------------------------

    def get_settings(self) -> dict:
        return self._config.get_all()

    def validate_setting(self, key: str, value: Any) -> dict:
        failed_keys = self._config.validate_update({key: value})
        return {"ok": key not in failed_keys}

    def save_settings(self, patch: dict) -> dict:
        if not self._config.update(patch):
            failed_keys = self._config.validate_update(patch)
            return {"ok": False, "error": f"Invalid values for: {', '.join(failed_keys)}"}
        if not self._config.save_settings():
            return {"ok": False, "error": "Failed to write settings file"}
        reconfigure_logging_from_config(self._config)
        self._push("__onSettingsUpdated", self._config.get_all())
        return {"ok": True, "settings": self._config.get_all()}

    def reset_settings_to_defaults(self) -> dict:
        self._config.reset_to_defaults()
        self._config.save_settings()
        reconfigure_logging_from_config(self._config)
        self._push("__onSettingsUpdated", self._config.get_all())
        return {"ok": True, "settings": self._config.get_all()}

    def set_ui_state(self, key: str, value: Any) -> dict:
        if not self._config.set(key, value):
            return {"ok": False}
        self._config.save_settings()
        return {"ok": True}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _int_setting(self, key: str, default: int) -> int:
        value = self._config.get(key, default)
        return value if isinstance(value, int) else default

    def _normalize_optional_channel(self, channel: Optional[str]) -> Optional[str]:
        if not channel:
            return None
        try:
            return validate_channel_name(channel)
        except ValidationError:
            logger.warning("Ignoring invalid launch channel: %s", channel)
            return None

    def _datetime_payload(self, value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)
