"""Focused unit tests for lane.status disk-backed persistence and lifecycle."""

import json
import os
import pathlib
import re
import stat
import tempfile
import unittest
import unittest.mock

from lane import reasons, status

_UTC_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class StatusHelpers(unittest.TestCase):
    def test_utc_now_returns_iso8601_utc_timestamp(self):
        """Return a second-precision ISO-8601 UTC timestamp string."""
        ts = status.utc_now()
        self.assertRegex(ts, _UTC_ISO_RE)

    def test_status_path_joins_workdir_and_filename(self):
        """Build the status file path inside the given workdir."""
        with tempfile.TemporaryDirectory() as d:
            expected = os.path.join(d, status.STATUS_FILENAME)
            self.assertEqual(status.status_path(d), expected)

    def test_empty_active_returns_fresh_independent_dicts(self):
        """Return a fresh empty active-state dict with None fields on each call."""
        expected = {
            "issue_number": None,
            "stage": None,
            "started_at": None,
            "last_heartbeat_at": None,
        }
        first = status._empty_active()
        second = status._empty_active()
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        self.assertIsNot(first, second)
        first["issue_number"] = 42
        first["stage"] = "agent"
        self.assertEqual(second, expected)

    def test_resolve_reason_maps_known_unknown_and_none_codes(self):
        """Resolve failure, skip, unknown non-None, and None reason codes."""
        self.assertEqual(
            status._resolve_reason("missing_tests"),
            ("missing_tests", reasons.FAILURE_REASONS["missing_tests"]),
        )
        self.assertEqual(
            status._resolve_reason("edited_after_label"),
            ("edited_after_label", reasons.SKIP_REASONS["edited_after_label"]),
        )
        for unknown in ("not_allowlisted", "", 123):
            with self.subTest(unknown=unknown):
                self.assertEqual(
                    status._resolve_reason(unknown),
                    ("internal_error", reasons.FAILURE_REASONS["internal_error"]),
                )
        self.assertEqual(status._resolve_reason(None), (None, None))

    def test_default_state_returns_fresh_empty_snapshot(self):
        """Return a fresh default state dict without shared mutable state."""
        first = status._default_state()
        second = status._default_state()
        self.assertFalse(first["busy"])
        self.assertEqual(
            first["active"],
            {
                "issue_number": None,
                "stage": None,
                "started_at": None,
                "last_heartbeat_at": None,
            },
        )
        self.assertEqual(
            first["last"],
            {
                "outcome": None,
                "issue_number": None,
                "reason_code": None,
                "reason_summary": None,
                "finished_at": None,
            },
        )
        self.assertEqual(first["reported_skips"], {})
        first["reported_skips"]["1"] = {"reason_code": "no_label_event"}
        self.assertEqual(second["reported_skips"], {})

    def test_does_not_expose_retired_reason_reexports(self):
        """Retired reason symbols are absent on lane.status and live in lane.reasons."""
        retired = (
            "FAILURE_REASONS",
            "SKIP_REASONS",
            "_EXACT_SKIP_REASONS",
            "_PREFIX_SKIP_REASONS",
            "classify_error",
            "_match_skip_code",
            "classify_skip",
        )
        for name in retired:
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(status, name))
                self.assertTrue(hasattr(reasons, name))


class StatusNormalization(unittest.TestCase):
    def test_normalize_skips_rejects_non_dict_inputs(self):
        """Return an empty dict when raw_skips is not a mapping."""
        for bad in (None, [], "invalid", 42, True):
            with self.subTest(bad=bad):
                self.assertEqual(status._normalize_skips(bad), {})

    def test_normalize_skips_filters_malformed_entries_and_enforces_summary(self):
        """Drop invalid skip entries and replace summaries from SKIP_REASONS."""
        raw = {
            123: {"reason_code": "no_label_event", "reported_at": "t1"},
            "1": "not-a-dict",
            "2": {"reason_code": "not_allowlisted", "reported_at": "t2"},
            "3": {},
            "4": {
                "reason_code": "edited_after_label",
                "reason_summary": "tampered raw text",
                "reported_at": "2026-01-01T00:00:00Z",
                "extra": "ignored",
            },
            "5": {"reason_code": "no_label_event"},
        }
        normalized = status._normalize_skips(raw)
        self.assertEqual(
            normalized,
            {
                "4": {
                    "reason_code": "edited_after_label",
                    "reason_summary": reasons.SKIP_REASONS["edited_after_label"],
                    "reported_at": "2026-01-01T00:00:00Z",
                },
                "5": {
                    "reason_code": "no_label_event",
                    "reason_summary": reasons.SKIP_REASONS["no_label_event"],
                    "reported_at": None,
                },
            },
        )

    def test_normalize_rejects_non_dict_root(self):
        """Fall back to default state when the loaded JSON root is not a dict."""
        expected = status._default_state()
        for bad in (None, [], "text", 7, False):
            with self.subTest(bad=bad):
                self.assertEqual(status._normalize(bad), expected)

    def test_normalize_merges_partial_sections_and_drops_unknown_keys(self):
        """Merge known fields, coerce busy to bool, and drop unknown keys."""
        raw = {
            "busy": 1,
            "active": {"issue_number": 9, "unknown_key": "drop-me"},
            "last": "not-a-dict",
            "reported_skips": {
                "9": {
                    "reason_code": "retitled_after_label",
                    "reason_summary": "raw",
                    "reported_at": "2026-01-02T03:04:05Z",
                }
            },
            "extra_root_key": True,
        }
        got = status._normalize(raw)
        self.assertIs(got["busy"], True)
        self.assertEqual(
            got["active"],
            {
                "issue_number": 9,
                "stage": None,
                "started_at": None,
                "last_heartbeat_at": None,
            },
        )
        self.assertEqual(got["last"], status._default_state()["last"])
        self.assertEqual(
            got["reported_skips"],
            {
                "9": {
                    "reason_code": "retitled_after_label",
                    "reason_summary": reasons.SKIP_REASONS["retitled_after_label"],
                    "reported_at": "2026-01-02T03:04:05Z",
                }
            },
        )
        self.assertNotIn("extra_root_key", got)


class StatusPersistence(unittest.TestCase):
    def test_persists_atomically_with_mode_0600_and_no_temp_leftovers(self):
        """Persist status atomically with 0600 permissions and no temp files."""
        with tempfile.TemporaryDirectory() as d:
            status.start_tick(d, stage="queue")
            path = status.status_path(d)
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual([f for f in os.listdir(d) if f.startswith(".status.")], [])

            active = status.update_active(d, issue_number=17, stage="agent")
            self.assertTrue(active["busy"])
            self.assertEqual(active["active"]["issue_number"], 17)
            self.assertEqual(active["active"]["stage"], "agent")
            self.assertIsNotNone(active["active"]["started_at"])
            self.assertIsNotNone(active["active"]["last_heartbeat_at"])

            done = status.finish_tick(
                d, outcome="stopped", issue_number=17, reason_code="missing_tests"
            )
            self.assertFalse(done["busy"])
            self.assertIsNone(done["active"]["issue_number"])
            self.assertEqual(done["last"]["outcome"], "stopped")
            self.assertEqual(done["last"]["issue_number"], 17)
            self.assertEqual(done["last"]["reason_code"], "missing_tests")
            self.assertEqual(
                done["last"]["reason_summary"],
                reasons.FAILURE_REASONS["missing_tests"],
            )
            self.assertIsNotNone(done["last"]["finished_at"])

            reloaded = status.load(d)
            self.assertEqual(reloaded, done)

    def test_recovers_cleanly_from_missing_or_corrupt_status_file(self):
        """Return default state when the status file is missing or corrupt."""
        with tempfile.TemporaryDirectory() as d:
            fresh = status.load(os.path.join(d, "missing"))
            self.assertFalse(fresh["busy"])
            self.assertIsNone(fresh["last"]["outcome"])
            pathlib.Path(d, status.STATUS_FILENAME).write_text("{not valid json")
            recovered = status.load(d)
            self.assertFalse(recovered["busy"])
            self.assertEqual(recovered["reported_skips"], {})

    def test_recovers_cleanly_from_non_object_json_file(self):
        """Return default state when status.json contains a JSON list."""
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, status.STATUS_FILENAME).write_text(json.dumps([1, 2, 3]))
            recovered = status.load(d)
            self.assertEqual(recovered, status._default_state())

    def test_save_unlocked_creates_missing_workdir(self):
        """Create nested workdir directories when saving status."""
        with tempfile.TemporaryDirectory() as d:
            nested = os.path.join(d, "deep", "workdir")
            state = status._default_state()
            saved = status._save_unlocked(nested, state)
            self.assertEqual(saved, state)
            self.assertTrue(os.path.isfile(status.status_path(nested)))

    def test_save_unlocked_cleans_up_temp_file_on_replace_failure(self):
        """Remove temporary status file and re-raise if os.replace fails."""
        with tempfile.TemporaryDirectory() as d:
            state = status._default_state()
            with (
                unittest.mock.patch.object(
                    status.os, "replace", side_effect=OSError("replace failed")
                ),
                self.assertRaisesRegex(OSError, "replace failed"),
            ):
                status._save_unlocked(d, state)
            self.assertEqual([f for f in os.listdir(d) if f.startswith(".status.")], [])
            self.assertFalse(os.path.exists(status.status_path(d)))

    def test_save_unlocked_propagates_replace_error_when_unlink_also_fails(self):
        """Re-raise the original replace error even if temp unlink raises OSError."""
        with tempfile.TemporaryDirectory() as d:
            state = status._default_state()
            real_unlink = os.unlink
            created_tmps = []

            def failing_unlink(path):
                created_tmps.append(path)
                raise OSError("unlink failed")

            with (
                unittest.mock.patch.object(
                    status.os, "replace", side_effect=OSError("replace failed")
                ),
                unittest.mock.patch.object(
                    status.os, "unlink", side_effect=failing_unlink
                ),
                self.assertRaisesRegex(OSError, "replace failed"),
            ):
                status._save_unlocked(d, state)

            self.assertEqual(len(created_tmps), 1)
            real_unlink(created_tmps[0])


class WriteAtomicTests(unittest.TestCase):
    """Direct unit tests for lane.status._write_atomic."""

    def test_writes_new_file_and_replaces_existing_target_atomically(self):
        """Write new bytes and replace an existing file with mode 0600 and no tmps."""
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "snapshot.json")
            first_payload = b'{"step": 1}\n'
            status._write_atomic(d, target, first_payload)

            self.assertEqual(pathlib.Path(target).read_bytes(), first_payload)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            self.assertEqual([f for f in os.listdir(d) if f.startswith(".status.")], [])

            second_payload = b'{"step": 2}\n'
            status._write_atomic(d, target, second_payload)

            self.assertEqual(pathlib.Path(target).read_bytes(), second_payload)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            self.assertEqual([f for f in os.listdir(d) if f.startswith(".status.")], [])

    def test_unlinks_temp_file_and_preserves_existing_target_on_replace_error(self):
        """Clean up temp file, propagate error, and leave prior target intact."""
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "snapshot.json")
            original = b'{"version": 1}\n'
            pathlib.Path(target).write_bytes(original)

            with (
                unittest.mock.patch.object(
                    status.os, "replace", side_effect=OSError("replace failed")
                ),
                self.assertRaisesRegex(OSError, "replace failed"),
            ):
                status._write_atomic(d, target, b'{"version": 2}\n')

            self.assertEqual(pathlib.Path(target).read_bytes(), original)
            self.assertEqual([f for f in os.listdir(d) if f.startswith(".status.")], [])

    def test_propagates_original_error_when_cleanup_unlink_also_raises(self):
        """Propagate the original exception even if cleanup os.unlink raises OSError."""
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "snapshot.json")
            original = b'{"version": 1}\n'
            pathlib.Path(target).write_bytes(original)
            real_unlink = os.unlink
            created_tmps = []

            def failing_unlink(path):
                """Record temp path and simulate unlink failure."""
                created_tmps.append(path)
                raise OSError("unlink failed")

            with (
                unittest.mock.patch.object(
                    status.os, "replace", side_effect=OSError("replace failed")
                ),
                unittest.mock.patch.object(
                    status.os, "unlink", side_effect=failing_unlink
                ),
                self.assertRaisesRegex(OSError, "replace failed"),
            ):
                status._write_atomic(d, target, b'{"version": 2}\n')

            self.assertEqual(len(created_tmps), 1)
            self.assertEqual(pathlib.Path(target).read_bytes(), original)
            real_unlink(created_tmps[0])


class TickLifecycle(unittest.TestCase):
    def test_start_tick_uses_default_stage_and_preserves_history(self):
        """Start a tick with default queue stage while keeping last and skips."""
        with tempfile.TemporaryDirectory() as d:
            status.record_skip(d, 4, "no_label_event", "raw")
            status.finish_tick(d, outcome="idle")
            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T10:00:00Z"
            ):
                started = status.start_tick(d)
            self.assertTrue(started["busy"])
            self.assertEqual(
                started["active"],
                {
                    "issue_number": None,
                    "stage": "queue",
                    "started_at": "2026-05-01T10:00:00Z",
                    "last_heartbeat_at": "2026-05-01T10:00:00Z",
                },
            )
            self.assertEqual(started["last"]["outcome"], "idle")
            self.assertIn("4", started["reported_skips"])

    def test_update_active_initializes_started_at_and_respects_ellipsis(self):
        """Initialize started_at when unset and only update provided fields."""
        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T10:00:00Z"
            ):
                first = status.update_active(d, issue_number=12, stage="cloning")
            self.assertTrue(first["busy"])
            self.assertEqual(first["active"]["issue_number"], 12)
            self.assertEqual(first["active"]["stage"], "cloning")
            self.assertEqual(first["active"]["started_at"], "2026-05-01T10:00:00Z")
            self.assertEqual(
                first["active"]["last_heartbeat_at"], "2026-05-01T10:00:00Z"
            )

            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T10:01:00Z"
            ):
                second = status.update_active(d, stage="verifying")
            self.assertEqual(second["active"]["issue_number"], 12)
            self.assertEqual(second["active"]["stage"], "verifying")
            self.assertEqual(second["active"]["started_at"], "2026-05-01T10:00:00Z")
            self.assertEqual(
                second["active"]["last_heartbeat_at"], "2026-05-01T10:01:00Z"
            )

            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T10:02:00Z"
            ):
                third = status.update_active(d, issue_number=None)
            self.assertIsNone(third["active"]["issue_number"])
            self.assertEqual(third["active"]["stage"], "verifying")
            self.assertEqual(third["active"]["started_at"], "2026-05-01T10:00:00Z")
            self.assertEqual(
                third["active"]["last_heartbeat_at"], "2026-05-01T10:02:00Z"
            )

    def test_touch_heartbeat_refreshes_only_last_heartbeat_at(self):
        """Update last_heartbeat_at while preserving all other active fields."""
        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T10:00:00Z"
            ):
                status.start_tick(d, stage="agent")
                status.update_active(d, issue_number=21, stage="agent")

            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T10:05:00Z"
            ):
                touched = status.touch_heartbeat(d)

            self.assertTrue(touched["busy"])
            self.assertEqual(touched["active"]["issue_number"], 21)
            self.assertEqual(touched["active"]["stage"], "agent")
            self.assertEqual(touched["active"]["started_at"], "2026-05-01T10:00:00Z")
            self.assertEqual(
                touched["active"]["last_heartbeat_at"], "2026-05-01T10:05:00Z"
            )
            self.assertEqual(status.load(d), touched)

    def test_finish_tick_enforces_allowlisted_reasons_and_strips_raw_summary(self):
        """Map failure, skip, unknown, and None reason codes safely."""
        with tempfile.TemporaryDirectory() as d:
            skip_done = status.finish_tick(
                d,
                outcome="idle",
                issue_number=3,
                reason_code="edited_after_label",
                reason_summary="raw caller text",
            )
            self.assertEqual(skip_done["last"]["reason_code"], "edited_after_label")
            self.assertEqual(
                skip_done["last"]["reason_summary"],
                reasons.SKIP_REASONS["edited_after_label"],
            )

            unknown_done = status.finish_tick(
                d,
                outcome="stopped",
                issue_number=4,
                reason_code="not_allowlisted",
                reason_summary="raw caller text",
            )
            self.assertEqual(unknown_done["last"]["reason_code"], "internal_error")
            self.assertEqual(
                unknown_done["last"]["reason_summary"],
                reasons.FAILURE_REASONS["internal_error"],
            )

            summary_only = status.finish_tick(
                d,
                outcome="pr_opened",
                issue_number=5,
                reason_code=None,
                reason_summary="should never be persisted",
            )
            self.assertIsNone(summary_only["last"]["reason_code"])
            self.assertIsNone(summary_only["last"]["reason_summary"])

            clean = status.finish_tick(d, outcome="idle")
            self.assertFalse(clean["busy"])
            self.assertEqual(clean["active"], status._default_state()["active"])
            self.assertIsNone(clean["last"]["reason_code"])
            self.assertIsNone(clean["last"]["reason_summary"])


class SkipTracking(unittest.TestCase):
    def test_record_skip_deduplicates_same_reason_and_updates_on_change(self):
        """Return False for duplicate skips and True when a skip is new or changed."""
        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T11:00:00Z"
            ):
                first = status.record_skip(
                    d, 10, "edited_after_label", "raw unsanitized detail"
                )
            self.assertTrue(first)
            persisted = status.load(d)["reported_skips"]["10"]
            self.assertEqual(persisted["reason_code"], "edited_after_label")
            self.assertEqual(
                persisted["reason_summary"],
                reasons.SKIP_REASONS["edited_after_label"],
            )
            self.assertEqual(persisted["reported_at"], "2026-05-01T11:00:00Z")

            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T11:05:00Z"
            ):
                dup = status.record_skip(d, 10, "edited_after_label", "other raw")
            self.assertFalse(dup)
            self.assertEqual(
                status.load(d)["reported_skips"]["10"]["reported_at"],
                "2026-05-01T11:00:00Z",
            )

            with unittest.mock.patch.object(
                status, "utc_now", return_value="2026-05-01T11:10:00Z"
            ):
                changed = status.record_skip(d, 10, "retitled_after_label", "raw")
            self.assertTrue(changed)
            updated = status.load(d)["reported_skips"]["10"]
            self.assertEqual(updated["reason_code"], "retitled_after_label")
            self.assertEqual(
                updated["reason_summary"],
                reasons.SKIP_REASONS["retitled_after_label"],
            )
            self.assertEqual(updated["reported_at"], "2026-05-01T11:10:00Z")

    def test_record_skip_falls_back_to_untrusted_issue_for_unknown_code(self):
        """Coerce unlisted skip reason codes to untrusted_issue and deduplicate."""
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(status.record_skip(d, 15, "mystery_reason", "raw"))
            entry = status.load(d)["reported_skips"]["15"]
            self.assertEqual(entry["reason_code"], "untrusted_issue")
            self.assertEqual(
                entry["reason_summary"], reasons.SKIP_REASONS["untrusted_issue"]
            )
            self.assertFalse(status.record_skip(d, 15, "another_unknown", "raw"))

    def test_clear_skip_removes_present_key_and_noops_on_absent_key(self):
        """Delete an existing skip key and skip writing when key is absent."""
        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(
                status, "_save_unlocked", wraps=status._save_unlocked
            ) as save_spy:
                status.clear_skip(d, 99)
                save_spy.assert_not_called()
            self.assertFalse(os.path.exists(status.status_path(d)))

            status.record_skip(d, 7, "no_label_event", "raw")
            status.record_skip(d, 8, "edited_after_label", "raw")
            status.clear_skip(d, 7)
            skips = status.load(d)["reported_skips"]
            self.assertNotIn("7", skips)
            self.assertIn("8", skips)

            with unittest.mock.patch.object(
                status, "_save_unlocked", wraps=status._save_unlocked
            ) as save_spy:
                status.clear_skip(d, 7)
                save_spy.assert_not_called()

    def test_prune_skips_drops_stale_keys_and_noops_when_nothing_pruned(self):
        """Prune unlisted issue numbers and avoid rewriting when unchanged."""
        with tempfile.TemporaryDirectory() as d:
            status.record_skip(d, 1, "no_label_event", "raw")
            status.record_skip(d, 2, "edited_after_label", "raw")
            status.record_skip(d, 3, "retitled_after_label", "raw")

            with unittest.mock.patch.object(
                status, "_save_unlocked", wraps=status._save_unlocked
            ) as save_spy:
                status.prune_skips(d, [1, 2, 3, 99])
                save_spy.assert_not_called()

            status.prune_skips(d, [2])
            self.assertEqual(list(status.load(d)["reported_skips"].keys()), ["2"])

            status.prune_skips(d, [])
            self.assertEqual(status.load(d)["reported_skips"], {})


if __name__ == "__main__":
    unittest.main()
