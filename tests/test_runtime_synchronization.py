"""Isolated Phase 4 synchronization regressions; never control a real host."""

from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vision_cli.config import RuntimeConfig
from vision_cli.domains import runtime as rt
from vision_cli.errors import ValidationError


BASE = "http://stub.invalid/mvp/"
COUNTER = "相机-1.发送帧数"
METRIC = "检测器-1.耗时"


class CounterTrackerTests(unittest.TestCase):
    def test_integral_spellings_are_normalized(self) -> None:
        for value in (1, 1.0, "1", "1.0", "01", " +001.000 ", "1e0"):
            with self.subTest(value=value):
                self.assertEqual(rt._parse_counter(value), 1)
        tracker = rt._CounterTracker()
        self.assertEqual(tracker.observe("01")["counter"], "01")
        for value in (1, 1.0, "1.0", "01", "1e0"):
            self.assertIsNone(tracker.observe(value))
        self.assertEqual(tracker.observe("02")["counter_delta"], 1)

    def test_large_counters_do_not_round_through_float(self) -> None:
        tracker = rt._CounterTracker()
        for value in (2**53, 2**53 + 1, 2**64 - 2, 2**64 - 1):
            with self.subTest(value=value):
                self.assertEqual(rt._parse_counter(str(value)), value)
                self.assertEqual(rt._parse_counter(f"{value}.0"), value)
        tracker.observe(str(2**64 - 2))
        self.assertEqual(tracker.observe(str(2**64 - 1))["counter_delta"], 1)
        wrapped = tracker.observe("0")
        self.assertTrue(wrapped["counter_reset"])
        self.assertEqual(wrapped["counter_delta"], -(2**64 - 1))
        self.assertEqual(wrapped["counter_gap"], 0)
        self.assertEqual(tracker.observe("1")["counter_delta"], 1)

    def test_invalid_numeric_evidence_is_not_rounded_or_nonfinite(self) -> None:
        for value in (None, True, False, "", " ", "unknown", "1.5", "NaN", "sNaN", "Infinity", float("inf")):
            with self.subTest(value=value):
                self.assertIsNone(rt._parse_counter(value))

    def test_initial_zero_is_idle_but_zero_after_progress_is_recorded(self) -> None:
        tracker = rt._CounterTracker()
        for value in (None, "", " ", 0, 0.0, "00", "0.0", "-0"):
            self.assertIsNone(tracker.observe(value))
        self.assertIsNone(tracker.observe("1")["counter_delta"])
        reset = tracker.observe(0)
        self.assertEqual(reset, {"counter": "0", "counter_delta": -1, "counter_gap": 0, "counter_reset": True})
        self.assertIsNone(tracker.observe("00.0"))
        self.assertEqual(tracker.observe("01")["counter_delta"], 1)

    def test_reset_to_previously_seen_nonzero_count_is_not_dropped(self) -> None:
        tracker = rt._CounterTracker()
        observations = [tracker.observe(value) for value in (1, 2, 1, 2, 1, 2)]
        self.assertTrue(all(row is not None for row in observations))
        self.assertEqual([row["counter_delta"] for row in observations], [None, 1, -1, 1, -1, 1])
        self.assertEqual([row["counter_reset"] for row in observations], [False, False, True, False, True, False])

    def test_gaps_and_opaque_tags_keep_only_supported_evidence(self) -> None:
        tracker = rt._CounterTracker()
        tracker.observe("1")
        self.assertEqual(tracker.observe("5")["counter_gap"], 3)
        self.assertIsNone(tracker.observe("opaque")["counter_delta"])
        self.assertIsNone(tracker.observe("opaque"))
        self.assertIsNone(tracker.observe("1")["counter_delta"])
        self.assertIsNone(tracker.observe(None))
        self.assertEqual(tracker.observe("2")["counter_delta"], 1)

    def test_trackers_do_not_share_counter_state(self) -> None:
        first, second = rt._CounterTracker(), rt._CounterTracker()
        first.observe("100")
        self.assertIsNone(second.observe("1")["counter_delta"])
        self.assertTrue(first.observe("1")["counter_reset"])
        self.assertEqual(second.observe("2")["counter_delta"], 1)


class CollectSynchronizationTests(unittest.TestCase):
    def collect(self, counters, *, frames, partial=False, **kwargs):
        values = [{COUNTER: value, METRIC: str(index)} for index, value in enumerate(counters, 1)]
        responses = [{"values": value, "missing": [], "errors": []} for value in values] if partial else values
        read_name = "get_attributes_partial" if partial else "get_attributes"
        clock = itertools.count(step=0.001)
        with (
            patch.object(rt.hc, read_name, side_effect=responses) as read,
            patch.object(rt.time, "monotonic", side_effect=lambda: next(clock)),
            patch.object(rt.time, "sleep"),
        ):
            result = rt.collect_frame_samples(
                BASE, [METRIC], frames=frames, sync_counter=COUNTER,
                partial=partial, interval=0.05, timeout=10, **kwargs,
            )
        self.assertEqual(read.call_count, result["polls"])
        self.assertEqual(result["schema_version"], 2)
        self.assertEqual(result["frames_collected"], frames)
        self.assertTrue(result["synchronization"]["deduplicated"])
        self.assertEqual(result["synchronization"]["mode"], "counter")
        return result

    def test_repeated_reset_cycles_are_retained_in_both_read_modes(self) -> None:
        for partial in (False, True):
            with self.subTest(partial=partial):
                result = self.collect([1, 2, 1, 2, 1, 2], frames=6, partial=partial)
                self.assertEqual([row["counter"] for row in result["frames"]], ["1", "2", "1", "2", "1", "2"])
                self.assertEqual(result["synchronization"]["counter_reset_count"], 2)
                self.assertEqual(result["synchronization"]["counter_gap_total"], 0)

    def test_wrap_and_formatted_duplicates_do_not_drop_reused_counts(self) -> None:
        # Two idle zeros plus two duplicate spellings leave six distinct rows.
        result = self.collect([0, "00", 1, "1.0", "01", 2, 255, 0, "0.0", 1, "01", 2], frames=6)
        self.assertEqual(result["polls"], 12)
        self.assertEqual([row["counter"] for row in result["frames"]], ["1", "2", "255", "0", "1", "2"])

    def test_large_counter_steps_have_no_false_gaps(self) -> None:
        result = self.collect([str(2**64 - 2), str(2**64 - 1), "0", "1"], frames=4)
        self.assertEqual([row["counter_delta"] for row in result["frames"]], [None, 1, -(2**64 - 1), 1])
        self.assertEqual(result["synchronization"]["counter_gap_total"], 0)
        self.assertEqual(result["synchronization"]["counter_reset_count"], 1)

    def test_warmup_and_callbacks_preserve_reset_and_gap_accounting(self) -> None:
        callback = Mock()
        result = self.collect([1, 4, 1, "1.0", 3], frames=2, warmup_frames=2, on_sample=callback)
        self.assertEqual([row["counter"] for row in result["discarded_frames"]], ["1", "4"])
        self.assertEqual([row["counter"] for row in result["frames"]], ["1", "3"])
        self.assertEqual([row["index"] for row in result["frames"]], [1, 2])
        self.assertTrue(result["frames"][0]["counter_reset"])
        self.assertEqual(result["raw_frames_collected"], 4)
        self.assertEqual([call.args[0] for call in callback.call_args_list], result["frames"])
        sync = result["synchronization"]
        self.assertEqual((sync["counter_gap_count"], sync["counter_gap_total"], sync["max_counter_gap"]), (2, 3, 2))
        self.assertEqual(sync["counter_reset_count"], 1)
        self.assertEqual(result["summary"]["numeric"][METRIC]["mean"], 4)

    def test_stalled_counter_honors_timeout(self) -> None:
        with (
            patch.object(rt.hc, "get_attributes", return_value={COUNTER: "1", METRIC: "2"}),
            patch.object(rt.time, "monotonic", side_effect=[0, 0, 0.1, 0.2, 0.3, 1.0]),
            patch.object(rt.time, "sleep"),
        ):
            result = rt.collect_frame_samples(BASE, [METRIC], frames=2, sync_counter=COUNTER, partial=False, timeout=1)
        self.assertEqual(result["frames_collected"], 1)
        self.assertEqual(result["polls"], 2)

    def test_stop_event_does_not_read_host(self) -> None:
        stop = Mock()
        stop.is_set.return_value = True
        with patch.object(rt.hc, "get_attributes") as read:
            result = rt.collect_frame_samples(BASE, [METRIC], sync_counter=COUNTER, partial=False, stop_event=stop)
        read.assert_not_called()
        self.assertEqual(result["frames_collected"], 0)

    def test_missing_counter_still_falls_back_to_polling(self) -> None:
        with patch.object(rt.hc, "get_attributes_partial", return_value={
            "values": {METRIC: "2"}, "missing": [COUNTER], "errors": [],
        }):
            result = rt.collect_frame_samples(BASE, [METRIC], frames=1, sync_counter=COUNTER)
        self.assertEqual(result["synchronization"]["mode"], "polling")
        self.assertFalse(result["synchronization"]["deduplicated"])
        self.assertEqual(result["frames"][0]["counter"], "")
        self.assertTrue(result["warnings"])


class SnapshotSynchronizationTests(unittest.TestCase):
    def test_native_png_is_already_encoded(self) -> None:
        png = rt._encode_png(64, 64, 1, bytes(4096))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(bin_dir=tmp, project_dir=tmp, state_dir=tmp)
            out = Path(tmp) / "native.png"
            with (
                patch.object(rt.hc, "discover_base", return_value="native://127.0.0.1:18066"),
                patch.object(rt.hc, "get_component_info", return_value={"attributes": [{"name": "输出图像"}]}),
                patch.object(rt.nc, "snap_component_image", return_value=(png, {"width": 64, "height": 64})),
            ):
                rt.snap(cfg, "检测器-1", png=True, out=str(out))
            self.assertEqual(out.read_bytes(), png)

    def test_polling_window_tiers_never_claim_atomic_capture(self) -> None:
        cases = [
            (1, 2, 2, False, "capture_window_stable", None),
            (1, 2, 2, True, "native_verified", None),
            (1, 3, 3, False, "counter_jump", None),
            (1, 2, 3, False, "counter_changed_during_capture", "counter_changed_during_capture"),
            (1, 2, 3, True, "counter_changed_during_capture", "counter_changed_during_capture"),
            (2, 0, 0, False, "unverified", "counter_reset"),
        ]
        comp = "检测器-1"
        counter = f"{comp}.处理帧数"
        native_key = f"{comp}.帧序号"
        for before, advanced, after, native, tier, failure in cases:
            with self.subTest(tier=tier, native=native), tempfile.TemporaryDirectory() as tmp:
                cfg = RuntimeConfig.load(bin_dir=tmp, project_dir=tmp, state_dir=tmp)
                attributes = ["处理帧数", "是否合格", "输出图像"] + (["帧序号"] if native else [])
                native_values = {native_key: "77"} if native else {}
                with (
                    patch.object(rt.hc, "discover_base", return_value=BASE),
                    patch.object(rt.hc, "get_component_info", return_value={"attributes": [{"name": name} for name in attributes]}),
                    patch.object(rt.hc, "get_attributes", side_effect=[
                        {counter: str(before)}, {counter: str(advanced)},
                        {f"{comp}.是否合格": "true", **native_values},
                        {counter: str(after), **native_values},
                    ]),
                    patch.object(rt.hc, "get_image", return_value=SimpleNamespace(width=1, height=1, raw_bytes=b"\x01\x02\x03")),
                ):
                    kwargs = dict(attrs=["是否合格"], png=True, out=str(Path(tmp) / "snap.png"), wait=1, url=BASE)
                    if failure:
                        with self.assertRaises(ValidationError) as raised:
                            rt.snap(cfg, comp, **kwargs)
                        data = raised.exception.details
                        self.assertEqual(data["failure"]["reason"], failure)
                    else:
                        data = rt.snap(cfg, comp, **kwargs).data
                identity = data["frame_identity"]
                self.assertEqual(identity["tier"], tier)
                self.assertIs(identity["atomic"], False)
                self.assertEqual(identity["verified"], failure is None)
                self.assertEqual(identity["stable_during_capture"], advanced == after)
                self.assertNotEqual(identity["tier"], "native_atomic")
                self.assertTrue(Path(data["image"]["path"]).is_file())


if __name__ == "__main__":
    unittest.main()
