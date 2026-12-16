"""Tests for the JS-callable pywebview API bridge."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from conftest import ConfigManagerTestCase
from src.favorites_manager import FavoritesManager
from src.status_monitor import StatusMonitor
from src.webapi import TwitchViewerAPI


class FakeStreamService:
    def __init__(self, *_args, **_kwargs):
        self.state = {
            "active": False,
            "channel": None,
            "quality": "best",
            "playback_url": None,
            "status": "idle",
            "recording": False,
            "clip_ready": False,
            "clip_ready_seconds": 0.0,
            "clip_warmup_reason": None,
            "last_error": None,
        }
        self.shutdown_called = False

    def get_state(self):
        return self.state.copy()

    def start(self, channel, quality):
        self.state.update(
            {
                "active": True,
                "channel": channel,
                "quality": quality,
                "playback_url": "http://127.0.0.1:1234/playlist/abc.m3u8",
                "status": "live",
                "recording": True,
                "clip_ready": True,
                "clip_ready_seconds": 60.0,
                "clip_warmup_reason": None,
            }
        )
        return self.get_state()

    def stop(self):
        self.state.update(
            {
                "active": False,
                "channel": None,
                "status": "idle",
                "recording": False,
                "clip_ready": False,
                "clip_ready_seconds": 0.0,
                "clip_warmup_reason": None,
            }
        )
        return self.get_state()

    def create_clip(
        self,
        duration_seconds,
        behind_live_seconds=0.0,
        *,
        prepare_provisional_preview=True,
    ):
        self.last_clip_args = (
            duration_seconds,
            behind_live_seconds,
            prepare_provisional_preview,
        )
        return {"ok": True, "path": f"clips/test-{duration_seconds}.mp4"}

    def get_recent_clip(self):
        return {"ok": True, "clip": {"id": "recent"}}

    def request_clip_tail_extension(self, clip_id, seconds=5.0):
        self.last_tail_args = (clip_id, seconds)
        return {"ok": True, "clip": {"id": clip_id, "tail_seconds": seconds}}

    def retry_clip_edit_preparation(self, clip_id):
        self.last_retry_clip_id = clip_id
        return {"ok": True, "clip": {"id": clip_id, "preview_verified": True}}

    def save_clip_edit(self, clip_id, start_seconds, end_seconds, title=""):
        self.last_edit_args = (clip_id, start_seconds, end_seconds, title)
        return {"ok": True, "path": "clips/edited.mp4", "clip": {"id": clip_id}}

    def shutdown(self):
        self.shutdown_called = True

    def purge_expired_recordings(self):
        pass

    def get_recording_segments(self, channel):
        self.last_segments_channel = channel
        return {
            "channel": channel,
            "stream_created_at": None,
            "segments": [],
            "now": "2026-07-18T00:00:00",
        }


class TestTwitchViewerAPI(ConfigManagerTestCase):
    def setUp(self):
        super().setUp()
        self.favorites_path = Path(self.temp_dir) / "favorites.json"

    def make_api(self, **kwargs):
        manager = FavoritesManager(self.favorites_path)
        patches = [
            patch("src.webapi.FavoritesManager", return_value=manager),
            patch("src.webapi.WebStreamService", FakeStreamService),
        ]
        self.preview_fetch = Mock(
            return_value=Mock(
                channel="testuser",
                is_live=True,
                title="Live title",
                preview_image_url=None,
                profile_image_url="https://example.com/profile.jpg",
                viewer_count=1234,
            )
        )
        patches.append(patch("src.webapi.fetch_stream_preview_info", self.preview_fetch))
        # Default to "check failed" ({}), matching add_favorite's/refresh_favorites'
        # own graceful fallback - keeps every existing add_favorite() call in this
        # file hermetic (no real network) without changing its observed behavior.
        # Tests that care about the live-check result override this per-call via
        # patch.object(api._status_monitor, "check_channels", ...).
        self.status_check = Mock(return_value={})
        patches.append(patch.object(StatusMonitor, "check_channels", self.status_check))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return TwitchViewerAPI(self.config, **kwargs)

    def test_initial_state_contains_clean_settings_and_launch_channel(self):
        api = self.make_api(launch_channel="TestUser")

        state = api.get_initial_state()

        self.assertEqual(state["selected_channel"], "testuser")
        self.assertEqual(state["preview"]["title"], "Live title")
        self.assertEqual(state["preview"]["profile_image_url"], "https://example.com/profile.jpg")
        for retired in ("player", "player_path", "player_args", "cache_duration"):
            self.assertNotIn(retired, state["settings"])

    def test_initial_favorite_payload_uses_cached_profile_image(self):
        api = self.make_api()
        api.add_favorite("TestUser")

        state = api.get_initial_state()

        self.assertEqual(state["favorites"][0]["channel_name"], "testuser")
        self.assertEqual(
            state["favorites"][0]["profile_image_url"],
            "https://example.com/profile.jpg",
        )

    def test_select_channel_does_not_fetch_preview(self):
        api = self.make_api()
        self.preview_fetch.reset_mock()

        result = api.select_channel("TestUser")

        self.assertTrue(result["ok"])
        self.assertEqual(result["selected_channel"], "testuser")
        self.assertIsNone(result["preview"]["profile_image_url"])
        self.preview_fetch.assert_not_called()

    def test_get_preview_caches_profile_for_favorite_payload(self):
        api = self.make_api()
        api.add_favorite("TestUser")

        preview = api.get_preview("testuser")
        favorites = api.get_favorites()

        self.assertTrue(preview["ok"])
        self.assertEqual(preview["preview"]["profile_image_url"], "https://example.com/profile.jpg")
        self.assertEqual(preview["preview"]["viewer_count"], 1234)
        self.assertEqual(favorites[0]["profile_image_url"], "https://example.com/profile.jpg")

    def test_failed_preview_keeps_last_known_profile_image(self):
        api = self.make_api()
        api.add_favorite("TestUser")
        api.get_preview("testuser")
        self.preview_fetch.return_value = Mock(
            channel="testuser",
            is_live=False,
            title=None,
            preview_image_url=None,
            profile_image_url=None,
            viewer_count=None,
        )

        preview = api.get_preview("testuser")
        favorites = api.get_favorites()

        self.assertEqual(preview["preview"]["profile_image_url"], "https://example.com/profile.jpg")
        self.assertEqual(favorites[0]["profile_image_url"], "https://example.com/profile.jpg")

    def test_favorites_crud_and_pin(self):
        api = self.make_api()

        added = api.add_favorite("TestUser")
        pinned = api.toggle_pin("testuser")
        removed = api.remove_favorite("testuser")

        self.assertTrue(added["ok"])
        self.assertTrue(pinned["is_pinned"])
        self.assertTrue(removed["ok"])
        self.assertEqual(removed["favorites"], [])

    def test_add_favorite_checks_live_status_immediately(self):
        api = self.make_api()

        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            result = api.add_favorite("TestUser")

        self.assertTrue(result["ok"])
        self.assertTrue(result["favorites"][0]["is_live"])

    def test_add_favorite_still_succeeds_when_status_check_fails(self):
        api = self.make_api()

        with patch.object(api._status_monitor, "check_channels", return_value={}):
            result = api.add_favorite("TestUser")

        self.assertTrue(result["ok"])
        self.assertFalse(result["favorites"][0]["is_live"])

    def test_start_stop_and_clip_delegate_to_stream_service(self):
        api = self.make_api(launch_channel="testuser")

        started = api.start_stream(quality="best")
        clipped = api.create_clip(60)
        stopped = api.stop_stream()

        self.assertTrue(started["ok"])
        self.assertEqual(started["stream"]["channel"], "testuser")
        self.assertTrue(started["stream"]["clip_ready"])
        self.assertEqual(started["stream"]["clip_ready_seconds"], 60.0)
        self.assertEqual(clipped["path"], "clips/test-60.mp4")
        self.assertFalse(stopped["stream"]["active"])

    def test_auto_stop_on_unfocus_ignores_activity_elsewhere(self):
        # The whole point of checking real system idle time (not just window
        # focus) is that staying active in another window - clicking around,
        # typing, etc. - must never trigger a stop just because this app's
        # window isn't the focused one.
        api = self.make_api(launch_channel="testuser")
        api.start_stream(quality="best")

        with patch("src.webapi.get_system_idle_seconds", return_value=1.0):
            result = api.check_auto_stop_on_unfocus()

        self.assertTrue(result["ok"])
        self.assertFalse(result["stopped"])
        self.assertTrue(api.get_stream_state()["active"])

    def test_auto_stop_on_unfocus_stops_once_truly_idle(self):
        api = self.make_api(launch_channel="testuser")
        api.start_stream(quality="best")
        window = Mock()
        api.set_window(window)

        with patch("src.webapi.get_system_idle_seconds", return_value=301.0):
            result = api.check_auto_stop_on_unfocus()

        self.assertTrue(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertFalse(api.get_stream_state()["active"])
        toast_calls = [
            call.args[0]
            for call in window.evaluate_js.call_args_list
            if "__onToast" in call.args[0]
        ]
        self.assertEqual(len(toast_calls), 1)
        self.assertIn("testuser", toast_calls[0])

    def test_auto_stop_on_unfocus_respects_disabled_setting(self):
        api = self.make_api(launch_channel="testuser")
        api.start_stream(quality="best")
        api.save_settings({"auto_stop_on_unfocus_enabled": False})

        with patch("src.webapi.get_system_idle_seconds", return_value=301.0):
            result = api.check_auto_stop_on_unfocus()

        self.assertFalse(result["stopped"])
        self.assertTrue(api.get_stream_state()["active"])

    def test_auto_stop_on_unfocus_noop_when_nothing_playing(self):
        api = self.make_api()

        with patch("src.webapi.get_system_idle_seconds", return_value=301.0):
            result = api.check_auto_stop_on_unfocus()

        self.assertFalse(result["stopped"])

    def test_create_clip_forwards_behind_live_seconds(self):
        api = self.make_api(launch_channel="testuser")

        clipped = api.create_clip(60, 12.5)

        self.assertTrue(clipped["ok"])
        self.assertEqual(api._stream_service.last_clip_args, (60, 12.5, True))

    def test_create_clip_can_skip_the_provisional_editor_preview(self):
        api = self.make_api(launch_channel="testuser")

        clipped = api.create_clip(60, 12.5, False)

        self.assertTrue(clipped["ok"])
        self.assertEqual(api._stream_service.last_clip_args, (60, 12.5, False))

    def test_recent_clip_edit_methods_delegate_to_stream_service(self):
        api = self.make_api()

        recent = api.get_recent_clip()
        extended = api.request_clip_tail_extension("recent", 5)
        retried = api.retry_clip_edit_preparation("recent")
        saved = api.save_clip_edit("recent", 1.25, 34.5, "Batman Cape look")

        self.assertEqual(recent["clip"]["id"], "recent")
        self.assertTrue(extended["ok"])
        self.assertTrue(retried["ok"])
        self.assertTrue(saved["ok"])
        self.assertEqual(api._stream_service.last_tail_args, ("recent", 5))
        self.assertEqual(api._stream_service.last_retry_clip_id, "recent")
        self.assertEqual(
            api._stream_service.last_edit_args,
            ("recent", 1.25, 34.5, "Batman Cape look"),
        )

    def test_get_recording_segments_forwards_selected_channel(self):
        api = self.make_api(launch_channel="testuser")

        result = api.get_recording_segments()

        self.assertTrue(result["ok"])
        self.assertEqual(api._stream_service.last_segments_channel, "testuser")
        self.assertEqual(result["segments"]["channel"], "testuser")

    def test_get_recording_segments_requires_a_channel(self):
        api = self.make_api()

        result = api.get_recording_segments()

        self.assertFalse(result["ok"])

    def test_settings_validation_rejects_unknown_or_retired_keys(self):
        api = self.make_api()

        self.assertFalse(api.validate_setting("player", "vlc")["ok"])
        self.assertFalse(api.save_settings({"player_args": "--fullscreen"})["ok"])
        self.assertTrue(api.save_settings({"preferred_quality": "480p"})["ok"])

    def test_shutdown_suppresses_js_push_to_avoid_ui_thread_deadlock(self):
        # shutdown() runs synchronously on the closing event's UI thread; any JS
        # push during/after it would call evaluate_js and deadlock waiting on a
        # continuation only that same (blocked) thread could deliver.
        api = self.make_api()
        window = Mock()
        api.set_window(window)

        api.shutdown()
        window.evaluate_js.reset_mock()
        api._add_activity("info", "late push", "TEST")
        api._on_stream_event({"type": "stopped", "state": {}})

        window.evaluate_js.assert_not_called()

    def test_refresh_favorites_updates_status_and_pushes_update(self):
        api = self.make_api()
        api.add_favorite("TestUser")
        window = Mock()
        api.set_window(window)
        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            result = api.refresh_favorites()

        self.assertTrue(result["ok"])
        self.assertTrue(result["favorites"][0]["is_live"])
        self.assertTrue(
            any(
                "__onFavoritesUpdated" in call.args[0] for call in window.evaluate_js.call_args_list
            )
        )

    def test_refresh_favorites_pushes_came_online_for_newly_live_channels(self):
        api = self.make_api()
        api.add_favorite("TestUser")
        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": False}):
            api.refresh_favorites()
        window = Mock()
        api.set_window(window)

        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            api.refresh_favorites()

        came_online = [
            call.args[0]
            for call in window.evaluate_js.call_args_list
            if "__onFavoritesCameOnline" in call.args[0]
        ]
        self.assertEqual(len(came_online), 1)
        self.assertIn("testuser", came_online[0])

        window.evaluate_js.reset_mock()
        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            api.refresh_favorites()

        self.assertFalse(
            any(
                "__onFavoritesCameOnline" in call.args[0]
                for call in window.evaluate_js.call_args_list
            )
        )

    def test_live_signals_respect_their_configured_scope(self):
        api = self.make_api()
        api.add_favorite("PinnedUser")
        api.add_favorite("UnpinnedUser")
        api.toggle_pin("pinneduser")
        offline = {"pinneduser": False, "unpinneduser": False}
        online = {"pinneduser": True, "unpinneduser": True}

        def go_live():
            """Reset both channels to offline, then push them live, and report pushes."""
            with patch.object(api._status_monitor, "check_channels", return_value=offline):
                api.refresh_favorites()
            window = Mock()
            api.set_window(window)
            with patch.object(api._status_monitor, "check_channels", return_value=online):
                api.refresh_favorites()
            return [call.args[0] for call in window.evaluate_js.call_args_list]

        # Default scopes: everyone animates, only the pinned channel makes noise.
        pushes = go_live()
        animation = [push for push in pushes if "__onFavoritesCameOnline" in push]
        sound = [push for push in pushes if "__onFavoriteLiveSound" in push]
        self.assertEqual(len(animation), 1)
        self.assertIn("unpinneduser", animation[0])
        self.assertEqual(len(sound), 1)
        self.assertIn("pinneduser", sound[0])
        self.assertNotIn("unpinneduser", sound[0])

        # "off" silences a signal entirely, even for pinned channels.
        api._config.set("favorite_live_sound_scope", "off")
        api._config.set("favorite_live_animation_scope", "pinned")
        pushes = go_live()
        self.assertFalse(any("__onFavoriteLiveSound" in push for push in pushes))
        animation = [push for push in pushes if "__onFavoritesCameOnline" in push]
        self.assertEqual(len(animation), 1)
        self.assertNotIn("unpinneduser", animation[0])

    def test_highlight_test_mode_refires_for_already_live_channels(self):
        api = self.make_api()
        api.add_favorite("TestUser")
        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            api.refresh_favorites()
        api._config.set("favorite_live_highlight_test_mode", True)
        window = Mock()
        api.set_window(window)

        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            api.refresh_favorites()

        self.assertTrue(
            any(
                "__onFavoritesCameOnline" in call.args[0]
                for call in window.evaluate_js.call_args_list
            )
        )

    def test_refresh_favorites_pinned_only_checks_only_pinned_channels(self):
        api = self.make_api()
        api.add_favorite("PinnedUser")
        api.add_favorite("UnpinnedUser")
        api.toggle_pin("pinneduser")

        check = Mock(return_value={"pinneduser": True})
        with patch.object(api._status_monitor, "check_channels", check):
            result = api.refresh_favorites(pinned_only=True)

        check.assert_called_once_with(["pinneduser"])
        self.assertTrue(result["ok"])
        favorites_by_name = {f["channel_name"]: f for f in result["favorites"]}
        self.assertTrue(favorites_by_name["pinneduser"]["is_live"])
        self.assertFalse(favorites_by_name["unpinneduser"]["is_live"])

    def test_refresh_favorites_preserves_status_on_check_failure(self):
        api = self.make_api()
        api.add_favorite("TestUser")
        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            api.refresh_favorites()
        window = Mock()
        api.set_window(window)

        with patch.object(api._status_monitor, "check_channels", return_value={}):
            result = api.refresh_favorites()

        self.assertFalse(result["ok"])
        favorites = api.get_favorites()
        self.assertTrue(favorites[0]["is_live"])
        # Only the activity-log entry is pushed - no favorites update on failure.
        pushed = " ".join(str(call.args[0]) for call in window.evaluate_js.call_args_list)
        self.assertNotIn("__onFavoritesUpdated", pushed)

    def test_refresh_favorites_failure_reports_reason_and_logs_once_per_streak(self):
        api = self.make_api()
        api.add_favorite("TestUser")
        window = Mock()
        api.set_window(window)

        with patch.object(api._status_monitor, "check_channels", return_value={}):
            api._status_monitor.last_error_kind = "offline"
            first = api.refresh_favorites()
            second = api.refresh_favorites()
        self.assertFalse(first["ok"])
        self.assertEqual(first["reason"], "offline")
        self.assertIn("connection", first["error"])
        warnings = [a for a in api._activity if a["level"] == "warning"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(second["reason"], "offline")

        with patch.object(api._status_monitor, "check_channels", return_value={"testuser": True}):
            recovered = api.refresh_favorites()
        self.assertTrue(recovered["ok"])
        self.assertTrue(any("recovered" in a["message"] for a in api._activity))

    def test_window_push_uses_json_payload(self):
        api = self.make_api()
        window = Mock()
        api.set_window(window)

        api._add_activity("info", "hello", "TEST")

        script = window.evaluate_js.call_args.args[0]
        self.assertIn("window.__onActivity", script)
        self.assertIn('"message": "hello"', script)


if __name__ == "__main__":
    unittest.main()
