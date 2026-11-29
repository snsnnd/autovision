# -*- coding: utf-8 -*-
import unittest

from mvpcli import frameops


class DerivedFrameIdentityContracts(unittest.TestCase):
    def test_stable_single_increment_gets_high_confidence_reproducible_id(self):
        kwargs = dict(
            component="检测结果综合-4",
            counter_attributes=["检测总数"],
            before={"检测结果综合-4.检测总数": "4"},
            after_wait={"检测结果综合-4.检测总数": "5"},
            after_image={"检测结果综合-4.检测总数": "5"},
            image={"attribute": "输出图像", "width": 120, "height": 120,
                    "sha256": "abc"},
            wait=5.0,
            fresh=True,
        )
        first = frameops.derive_frame_identity(**kwargs)
        second = frameops.derive_frame_identity(**kwargs)
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(first["id"].startswith("mvpcli-derived-"))
        self.assertEqual(first["confidence"], "high")
        self.assertTrue(first["stable_during_capture"])
        self.assertFalse(first["native"])

    def test_counter_change_during_capture_is_not_high_confidence(self):
        identity = frameops.derive_frame_identity(
            component="检测结果综合-4",
            counter_attributes=["检测总数"],
            before={"检测结果综合-4.检测总数": "4"},
            after_wait={"检测结果综合-4.检测总数": "5"},
            after_image={"检测结果综合-4.检测总数": "6"},
            image={"attribute": "输出图像", "width": 120, "height": 120,
                    "sha256": "abc"},
            wait=5.0,
            fresh=True,
        )
        self.assertEqual(identity["confidence"], "none")
        self.assertIsNotNone(identity["id"])
        self.assertFalse(identity["stable_during_capture"])
        self.assertEqual(identity["reason"], "counter_changed_during_capture")

    def _identity(self, old="4", new="5", captured="5", counters=None):
        return frameops.derive_frame_identity(
            component="综合-1",
            counter_attributes=["检测总数"] if counters is None else counters,
            before={"综合-1.检测总数": old},
            after_wait={"综合-1.检测总数": new},
            after_image={"综合-1.检测总数": captured},
            image={"attribute": "输出图像", "width": 2, "height": 2,
                   "sha256": "fixture"},
            wait=1.0,
            fresh=True,
        )

    def test_missing_or_invalid_counter_is_never_verified(self):
        for invalid in (None, "", "unknown", "NaN", "inf", "1.5", "-1", True):
            for stage in ("old", "new", "captured"):
                with self.subTest(invalid=invalid, stage=stage):
                    identity = self._identity(**{stage: invalid})
                    self.assertFalse(identity["verified"])
                    self.assertEqual(identity["confidence"], "none")
                    self.assertEqual(identity["reason"], "invalid_counter_evidence")

    def test_counter_list_must_identify_real_frame_counters(self):
        for counters in ([], ["总处理时间"], ["不合格数"]):
            with self.subTest(counters=counters):
                identity = self._identity(counters=counters)
                self.assertFalse(identity["verified"])
                self.assertIsNone(identity["id"])
                self.assertEqual(identity["reason"], "no_frame_counter")

    def test_unchanged_or_reset_counter_is_not_new_frame_proof(self):
        for new in ("4", "0"):
            with self.subTest(new=new):
                identity = self._identity(new=new, captured=new)
                self.assertFalse(identity["verified"])
                self.assertIsNone(identity["id"])
                self.assertEqual(identity["reason"], "counter_not_advanced")

    def test_counter_jump_keeps_only_unverified_candidate(self):
        identity = self._identity(new="7", captured="7")
        self.assertFalse(identity["verified"])
        self.assertEqual(identity["confidence"], "low")
        self.assertEqual(identity["basis"]["primary_delta"], 3)
        self.assertIsNotNone(identity["id"])

    def test_large_integer_counter_does_not_lose_precision(self):
        old = 2 ** 53
        identity = self._identity(old=str(old), new=str(old + 1),
                                  captured=str(old + 1))
        self.assertTrue(identity["verified"])
        self.assertEqual(identity["basis"]["primary_delta"], 1)

    def test_identical_image_on_new_frame_gets_distinct_identity(self):
        first = self._identity()
        second = self._identity(old="5", new="6", captured="6")
        self.assertEqual(first["basis"]["image"], second["basis"]["image"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertTrue(first["verified"])
        self.assertTrue(second["verified"])

    def test_without_fresh_counter_does_not_allocate_id(self):
        identity = frameops.derive_frame_identity(
            component="检测结果综合-4",
            counter_attributes=["检测总数"],
            before={"检测结果综合-4.检测总数": "4"},
            after_wait=None,
            after_image={"检测结果综合-4.检测总数": "4"},
            image={"attribute": "输出图像", "width": 120, "height": 120,
                    "sha256": "abc"},
            wait=5.0,
            fresh=False,
        )
        self.assertIsNone(identity["id"])
        self.assertEqual(identity["kind"], "none")


if __name__ == "__main__":
    unittest.main()
