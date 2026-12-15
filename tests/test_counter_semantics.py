"""Counter synchronization semantics for runtime attribute sampling."""

from __future__ import annotations

import unittest
from unittest import mock

from vision_cli.domains import runtime as rt_dom


SYNC = "检测器-1.发送帧数"
ATTR = "检测器-1.均值数字"


def _sample(values: list[str], frames: int, **kwargs) -> dict:
    calls = {"index": 0}

    def fake_get(_base: str, _keys: list[str]) -> dict[str, str]:
        index = min(calls["index"], len(values) - 1)
        calls["index"] += 1
        return {SYNC: values[index], ATTR: str(index)}

    with mock.patch.object(rt_dom.hc, "get_attributes", side_effect=fake_get):
        return rt_dom.collect_frame_samples(
            "stub",
            [ATTR],
            frames=frames,
            sync_counter=SYNC,
            interval=0.01,
            timeout=3.0,
            partial=False,
            **kwargs,
        )


class CounterTrackerUnitTests(unittest.TestCase):
    def test_numeric_spellings_normalize_to_one_frame(self) -> None:
        tracker = rt_dom._CounterTracker()
        first = tracker.observe("1")
        self.assertIsNotNone(first)
        self.assertIsNone(tracker.observe("1.0"))
        self.assertIsNone(tracker.observe("01"))
        self.assertIsNone(tracker.observe("1"))
        second = tracker.observe("2")
        self.assertIsNotNone(second)
        self.assertEqual(first["counter"], "1")
        self.assertEqual(second["counter"], "2")
        self.assertEqual(second["counter_delta"], 1)

    def test_only_adjacent_observations_are_deduplicated(self) -> None:
        tracker = rt_dom._CounterTracker()
        observed = [tracker.observe(value) for value in ("5", "6", "5", "6")]
        self.assertTrue(all(row is not None for row in observed))
        self.assertEqual([row["counter"] for row in observed], ["5", "6", "5", "6"])
        self.assertEqual([row["counter_reset"] for row in observed], [False, False, True, False])

    def test_initial_zero_is_still_an_idle_observation(self) -> None:
        tracker = rt_dom._CounterTracker()
        self.assertIsNone(tracker.observe("0"))
        row = tracker.observe("1")
        self.assertIsNotNone(row)
        self.assertIsNone(row["counter_delta"])
        self.assertFalse(row["counter_reset"])

    def test_opaque_tags_have_no_numeric_evidence(self) -> None:
        tracker = rt_dom._CounterTracker()
        self.assertIsNotNone(tracker.observe("frame-a"))
        row = tracker.observe("frame-b")
        self.assertIsNotNone(row)
        self.assertIsNone(row["counter_delta"])
        self.assertEqual(row["counter_gap"], 0)
        self.assertFalse(row["counter_reset"])
        self.assertIsNone(tracker.observe("frame-b"))


class CollectFrameSamplesCounterTests(unittest.TestCase):
    def test_reset_or_wrap_reuses_earlier_counter_without_losing_frames(self) -> None:
        result = _sample(["5", "6", "5", "6"], frames=4)
        self.assertEqual(result["frames_collected"], 4)
        self.assertEqual([row["counter"] for row in result["frames"]], ["5", "6", "5", "6"])
        sync = result["synchronization"]
        self.assertEqual(sync["mode"], "counter")
        self.assertEqual(sync["counter_reset_count"], 1)
        self.assertTrue(sync["counter_regression_unclassified"])
        self.assertFalse(sync["atomic"])

    def test_normalized_duplicates_count_as_one_frame(self) -> None:
        result = _sample(["1", "1.0", "01", "2"], frames=2)
        self.assertEqual(result["frames_collected"], 2)
        self.assertEqual([row["counter"] for row in result["frames"]], ["1", "2"])
        self.assertEqual(result["polls"], 4)

    def test_counter_sampling_is_not_marked_atomic(self) -> None:
        result = _sample(["10", "11"], frames=2)
        sync = result["synchronization"]
        self.assertEqual(sync["mode"], "counter")
        self.assertEqual(sync["sync_status"], "counter_transition")
        self.assertFalse(sync["atomic"])

    def test_polling_mode_is_explicitly_not_atomic(self) -> None:
        calls = {"index": 0}

        def fake_get(_base: str, _keys: list[str]) -> dict[str, str]:
            calls["index"] += 1
            return {ATTR: str(calls["index"])}

        with mock.patch.object(rt_dom.hc, "get_attributes", side_effect=fake_get):
            result = rt_dom.collect_frame_samples(
                "stub",
                [ATTR],
                frames=2,
                interval=0.01,
                timeout=3.0,
                partial=False,
            )
        self.assertEqual(result["frames_collected"], 2)
        sync = result["synchronization"]
        self.assertEqual(sync["mode"], "polling")
        self.assertEqual(sync["sync_status"], "polling")
        self.assertFalse(sync["atomic"])


if __name__ == "__main__":
    unittest.main()
