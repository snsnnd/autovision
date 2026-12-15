"""Cooperative stop/pause control for runtime sampling primitives.

Covers ``collect_frame_samples`` / ``collect_shm_samples`` directly; no host,
no SHM segment and no file writes are used.
"""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from vision_cli.domains import runtime as rt
from vision_cli.shm_bundle import AtomicShmFrame

SYNC = "Comp.处理帧数"
KEY = "Comp.值"


def _values(keys: list[str], poll: int) -> dict[str, str]:
    return {
        key: (str(poll) if key == SYNC else "1")
        for key in keys
    }


class FrameSampleControlTests(unittest.TestCase):
    def test_stop_event_set_before_poll_returns_partial_with_marker(self) -> None:
        calls: list[list[str]] = []

        def fake_partial(_base: str, keys: list[str]):
            calls.append(list(keys))
            return {"values": _values(keys, 1), "missing": [], "errors": {}}

        stop = threading.Event()
        stop.set()
        with mock.patch.object(rt.hc, "get_attributes_partial", side_effect=fake_partial):
            result = rt.collect_frame_samples(
                "BASE",
                [KEY],
                frames=50,
                sync_counter=SYNC,
                interval=0.01,
                timeout=5.0,
                stop_event=stop,
            )

        self.assertIs(result.get("cancelled"), True)
        self.assertEqual(result["frames_collected"], 0)
        self.assertEqual(calls, [])
        self.assertTrue(any("取消" in line for line in result["warnings"]))
        # The cancellation warning is mirrored on the synchronization block.
        self.assertEqual(result["synchronization"]["warnings"], result["warnings"])

    def test_stop_event_interrupts_a_long_poll_quickly(self) -> None:
        calls: list[float] = []

        def fake_partial(_base: str, keys: list[str]):
            calls.append(time.monotonic())
            return {"values": _values(keys, len(calls)), "missing": [], "errors": {}}

        stop = threading.Event()
        timer = threading.Timer(0.15, stop.set)
        timer.start()
        started = time.monotonic()
        try:
            with mock.patch.object(rt.hc, "get_attributes_partial", side_effect=fake_partial):
                result = rt.collect_frame_samples(
                    "BASE",
                    [KEY],
                    frames=100000,
                    sync_counter=SYNC,
                    interval=0.01,
                    timeout=10.0,
                    stop_event=stop,
                )
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 2.0)
        self.assertIs(result.get("cancelled"), True)
        self.assertGreater(result["frames_collected"], 0)
        self.assertLess(result["frames_collected"], 100000)
        self.assertTrue(calls)

    def test_pause_event_blocks_between_frames_and_resume_continues(self) -> None:
        calls: list[float] = []

        def fake_partial(_base: str, keys: list[str]):
            calls.append(time.monotonic())
            return {"values": _values(keys, len(calls)), "missing": [], "errors": {}}

        pause = threading.Event()  # clear = paused
        resume_timer = threading.Timer(0.2, pause.set)
        resume_timer.start()
        started = time.monotonic()
        try:
            with mock.patch.object(rt.hc, "get_attributes_partial", side_effect=fake_partial):
                result = rt.collect_frame_samples(
                    "BASE",
                    [KEY],
                    frames=3,
                    sync_counter=SYNC,
                    interval=0.01,
                    timeout=5.0,
                    pause_event=pause,
                )
        finally:
            resume_timer.cancel()
        elapsed = time.monotonic() - started

        # Nothing is sampled while paused, so the very first poll is delayed.
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertGreaterEqual(calls[0] - started, 0.15)
        self.assertEqual(len(calls), 3)
        self.assertEqual(result["frames_collected"], 3)
        self.assertNotIn("cancelled", result)

    def test_stop_wins_over_a_cleared_pause_event(self) -> None:
        def fake_partial(_base: str, keys: list[str]):
            return {"values": _values(keys, 1), "missing": [], "errors": {}}

        stop = threading.Event()
        pause = threading.Event()  # paused and never resumed
        cancel_timer = threading.Timer(0.1, stop.set)
        cancel_timer.start()
        started = time.monotonic()
        try:
            with mock.patch.object(rt.hc, "get_attributes_partial", side_effect=fake_partial):
                result = rt.collect_frame_samples(
                    "BASE",
                    [KEY],
                    frames=5,
                    sync_counter=SYNC,
                    interval=0.01,
                    timeout=5.0,
                    stop_event=stop,
                    pause_event=pause,
                )
        finally:
            cancel_timer.cancel()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 2.0)
        self.assertIs(result.get("cancelled"), True)
        self.assertEqual(result["frames_collected"], 0)

    def test_no_events_preserves_the_legacy_shape(self) -> None:
        calls: list[float] = []

        def fake_partial(_base: str, keys: list[str]):
            calls.append(time.monotonic())
            return {"values": _values(keys, len(calls)), "missing": [], "errors": {}}

        with mock.patch.object(rt.hc, "get_attributes_partial", side_effect=fake_partial):
            result = rt.collect_frame_samples(
                "BASE",
                [KEY],
                frames=3,
                sync_counter=SYNC,
                interval=0.01,
                timeout=5.0,
            )

        self.assertEqual(result["frames_collected"], 3)
        self.assertNotIn("cancelled", result)
        self.assertNotIn("partial", result)


class _FakeShmReader:
    """Context-manager stand-in for ``ShmRingReader`` (returns no frames)."""

    def __init__(self, _name: str) -> None:
        self.drained = 0

    def __enter__(self) -> "_FakeShmReader":
        return self

    def __exit__(self, *_exc_info: object) -> bool:
        return False

    def drain_new(self) -> list[AtomicShmFrame]:
        self.drained += 1
        return []


class ShmSampleControlTests(unittest.TestCase):
    def test_shm_stop_event_returns_cancelled_marker(self) -> None:
        stop = threading.Event()
        stop.set()
        with mock.patch("vision_cli.shm_bundle.ShmRingReader", _FakeShmReader):
            result = rt.collect_shm_samples(
                "demo",
                [KEY],
                frames=10,
                timeout=1.0,
                stop_event=stop,
            )

        self.assertIs(result.get("cancelled"), True)
        self.assertEqual(result["frames_collected"], 0)
        # A deliberate stop is not reported as a timeout with no frames.
        self.assertFalse(any("超时窗口" in line for line in result["warnings"]))

    def test_shm_without_events_is_unchanged(self) -> None:
        with mock.patch("vision_cli.shm_bundle.ShmRingReader", _FakeShmReader):
            result = rt.collect_shm_samples("demo", [KEY], frames=1, timeout=0.05)

        self.assertNotIn("cancelled", result)
        self.assertTrue(any("超时窗口" in line for line in result["warnings"]))


class AttrSampleForwardingTests(unittest.TestCase):
    def test_attr_sample_forwards_control_events_to_frame_collector(self) -> None:
        stop = threading.Event()
        pause = threading.Event()

        with mock.patch.object(rt, "collect_frame_samples", return_value={
            "schema_version": 2,
            "base": "BASE",
            "keys": [KEY],
            "sync_key": None,
            "frames_collected": 0,
            "polls": 0,
            "missing": [],
            "warnings": [],
            "synchronization": {"warnings": []},
            "summary": {"numeric": {}, "categorical": {}},
            "discarded_frames": [],
            "frames": [],
            "cancelled": True,
        }) as collector, mock.patch.object(rt.hc, "discover_base", return_value="BASE"):
            result = rt.attr_sample(
                mock.Mock(exe_path="x"),
                [KEY],
                stop_event=stop,
                pause_event=pause,
            )

        self.assertEqual(collector.call_args.kwargs["stop_event"], stop)
        self.assertEqual(collector.call_args.kwargs["pause_event"], pause)
        self.assertTrue(result.data["cancelled"])
        self.assertTrue(result.data["partial"])


if __name__ == "__main__":
    unittest.main()
