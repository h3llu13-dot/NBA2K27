"""Unit tests: Learn Word / Learn Meter Early=+5 Late=−5 Excellent=0. No hue invent."""

from __future__ import annotations

import os
import unittest

# Preview flag is harmless on Windows; keeps non-Win CI from needing a pad.
os.environ.setdefault("SHOT_TIMER_PREVIEW", "1")

from shot_timer import (  # noqa: E402
    AdaptiveLearner,
    GRADE_NUDGE_S,
    Settings,
    _grade_family,
    _learn_nudge_label,
    fuse_learn_grade,
    fuse_timing_grade,
    grade_meter_tip_bgr,
    parse_timing_grade,
)


def _settings(release=0.500, learn_word=False, learn_meter=False, ocr_learn=None):
    learn = bool(ocr_learn) if ocr_learn is not None else bool(learn_word or learn_meter)
    cfg = {
        "release": release,
        "button": "X",
        "offset_ms": 0,
        "sound": False,
        "flash": False,
        "hold_ms": 80,
        "enabled": True,
        "archetype": "custom",
        "animation_speed": 1.0,
        "auto_release": True,
        "xbox_macro": True,
        "keyboard_shoot": "X",
        "cue_mode": "timer",
        "adaptive_learn": False,
        "learn_word": learn,
        "learn_meter": learn,
        "ocr_learn": learn,
        "ocr_roi": [0.25, 0.14, 0.75, 0.44],
        "motion_extra_ms": 140,
        "contested_hold": False,
    }
    return Settings(cfg), cfg


class ParseTimingGradeTests(unittest.TestCase):
    def test_early_late_excellent(self):
        self.assertEqual(parse_timing_grade("Early")[0], "early")
        self.assertEqual(parse_timing_grade("LATE")[0], "late")
        self.assertEqual(parse_timing_grade("Excellent")[0], "excellent")
        self.assertEqual(parse_timing_grade("Slightly Late")[0], "slightly_late")

    def test_late_ocr_slips(self):
        self.assertEqual(parse_timing_grade("Iate")[0], "late")
        self.assertEqual(parse_timing_grade("1ate")[0], "late")
        self.assertEqual(parse_timing_grade("Lat e")[0], "late")

    def test_nudge_table_signs(self):
        self.assertEqual(GRADE_NUDGE_S["early"], 0.005)
        self.assertEqual(GRADE_NUDGE_S["late"], -0.005)
        self.assertEqual(GRADE_NUDGE_S["excellent"], 0.0)
        self.assertEqual(_learn_nudge_label("early"), "+5 ms")
        self.assertEqual(_learn_nudge_label("late"), "−5 ms")
        self.assertEqual(_learn_nudge_label("excellent"), "0 ms")


class FuseHueBlockedTests(unittest.TestCase):
    def test_hue_alone_never_grades(self):
        # Old bug: yellow flash invented Early (+5) while Late was on screen.
        g, c, t, src = fuse_timing_grade((None, 0.0, ""), (None, 0.90, "(flash:yellow)"))
        self.assertIsNone(g)
        self.assertEqual(src, "hue-blocked")

    def test_text_late_with_flash(self):
        g, c, t, src = fuse_timing_grade(
            ("late", 0.70, "Late"), (None, 0.88, "(flash:yellow)")
        )
        self.assertEqual(_grade_family(g), "late")
        self.assertIn(src, ("agree", "text"))


class LearnWordDeltaTests(unittest.TestCase):
    def test_early_plus_5(self):
        s, cfg = _settings(0.500, learn_word=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(s, cfg, "early", 0.82, text="Early")
        self.assertTrue(ok)
        self.assertAlmostEqual(s.release, 0.505, places=3)
        self.assertIn("Early → +5", learner.note)

    def test_late_minus_5(self):
        s, cfg = _settings(0.500, learn_word=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(s, cfg, "late", 0.82, text="Late+(flash:yellow)")
        self.assertTrue(ok)
        self.assertAlmostEqual(s.release, 0.495, places=3)
        self.assertIn("Late → -5", learner.note.replace("−", "-"))

    def test_excellent_zero(self):
        s, cfg = _settings(0.500, learn_word=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(s, cfg, "excellent", 0.90, text="Excellent")
        self.assertFalse(ok)
        self.assertAlmostEqual(s.release, 0.500, places=3)
        self.assertIn("0 ms", learner.note)

    def test_hue_only_blocked(self):
        s, cfg = _settings(0.500, learn_word=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(s, cfg, "early", 0.90, text="(flash:yellow)")
        self.assertFalse(ok)
        self.assertAlmostEqual(s.release, 0.500, places=3)
        self.assertIn("hue-only blocked", learner.note)


class FuseLearnGradeTests(unittest.TestCase):
    def test_word_late_overrides_meter_early(self):
        g, c, t, src = fuse_learn_grade(
            ("early", 0.90, "(meter:tip=50<80 green=80-100)"),
            ("late", 0.80, "Late"),
        )
        self.assertEqual(g, "late")
        self.assertEqual(src, "word-late")

    def test_meter_late_alone(self):
        g, c, t, src = fuse_learn_grade(
            ("late", 0.80, "(meter:tip=120>100 green=80-100)"),
            (None, 0.0, ""),
        )
        self.assertEqual(g, "late")
        self.assertEqual(src, "meter-late")

    def test_meter_green_excellent_zero_path(self):
        g, c, t, src = fuse_learn_grade(
            ("excellent", 0.90, "(meter:tip=90 green=80-100)"),
            ("late", 0.80, "Late"),
        )
        self.assertEqual(g, "excellent")
        self.assertEqual(src, "meter-green")

    def test_refuse_meter_early_alone(self):
        g, c, t, src = fuse_learn_grade(
            ("early", 0.92, "(meter:tip=50<80 green=80-100)"),
            (None, 0.0, ""),
        )
        self.assertIsNone(g)
        self.assertEqual(src, "refuse-early")

    def test_word_early_confirms(self):
        g, c, t, src = fuse_learn_grade(
            ("early", 0.80, "(meter:tip=50<80 green=80-100)"),
            ("early", 0.82, "Early"),
        )
        self.assertEqual(g, "early")
        self.assertEqual(src, "fuse-agree")

    def test_word_fallback_when_no_tip(self):
        g, c, t, src = fuse_learn_grade(
            (None, 0.0, "meter: no tip"),
            ("late", 0.82, "Late"),
        )
        self.assertEqual(g, "late")
        self.assertEqual(src, "word-late")

    def test_one_learn_per_shot(self):
        s, cfg = _settings(0.500, learn_word=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        self.assertTrue(learner.observe_grade(s, cfg, "late", 0.82, text="Late"))
        self.assertFalse(learner.observe_grade(s, cfg, "late", 0.82, text="Late"))
        self.assertAlmostEqual(s.release, 0.495, places=3)
        self.assertIn("debounce", learner.note)


class LearnMeterDeltaTests(unittest.TestCase):
    def test_meter_late_minus_5(self):
        s, cfg = _settings(0.500, learn_meter=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(
            s, cfg, "late", 0.92, text="(meter:tip=120>100 green=80-100)"
        )
        self.assertTrue(ok)
        self.assertAlmostEqual(s.release, 0.495, places=3)
        self.assertIn("Late → -5", learner.note.replace("−", "-"))

    def test_late_grade_never_increases_dial(self):
        """HARD-BLOCK: grade Late must apply −5 even if tip detail looks Early."""
        s, cfg = _settings(0.500, learn_meter=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(
            s, cfg, "late", 0.90, text="(meter:tip=50<80 green=80-100)"
        )
        self.assertTrue(ok)
        self.assertLess(s.release, 0.500)
        self.assertAlmostEqual(s.release, 0.495, places=3)
        self.assertIn("Late → -5", learner.note.replace("−", "-"))

    def test_excellent_grade_never_nudges(self):
        """HARD-BLOCK: grade Excellent → 0 even if tip detail looks Early."""
        s, cfg = _settings(0.500, ocr_learn=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(
            s, cfg, "excellent", 0.90, text="(meter:tip=50<80 green=80-100)"
        )
        self.assertFalse(ok)
        self.assertAlmostEqual(s.release, 0.500, places=3)
        self.assertIn("0 ms", learner.note)
        self.assertIn("HARD-BLOCK", learner.note)

    def test_meter_early_alone_refused(self):
        s, cfg = _settings(0.500, ocr_learn=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(
            s, cfg, "early", 0.90, text="(meter:tip=60<80 green=80-100)"
        )
        self.assertFalse(ok)
        self.assertAlmostEqual(s.release, 0.500, places=3)
        self.assertIn("refuse meter-Early alone", learner.note)

    def test_early_plus_5_needs_word(self):
        s, cfg = _settings(0.500, ocr_learn=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(
            s, cfg, "early", 0.80, text="Early+(meter:tip=60<80 green=80-100)"
        )
        self.assertTrue(ok)
        self.assertAlmostEqual(s.release, 0.505, places=3)


class MeterTipSyntheticTests(unittest.TestCase):
    def _paint(self, w, h, paint_fn):
        buf = bytearray(w * h * 3)
        paint_fn(buf)
        return bytes(buf)

    def test_tip_past_green_is_late(self):
        w, h = 200, 100

        def paint(buf):
            # Neon green window columns 80-100, white tip columns 110-130 (past = Late).
            for y in range(40, 90):
                for x in range(80, 101):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 200, 40])  # BGR neon green
                for x in range(110, 131):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([220, 220, 220])

        data = self._paint(w, h, paint)
        g, c, d = grade_meter_tip_bgr(w, h, data, roi=[0.0, 0.0, 1.0, 1.0])
        self.assertEqual(g, "late", msg=d)
        self.assertGreaterEqual(c, 0.50)

    def test_red_overshoot_tip_is_late(self):
        """White fill stops in green; red tip past green must still be Late (−5 path)."""
        w, h = 200, 100

        def paint(buf):
            for y in range(40, 90):
                for x in range(80, 101):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 200, 40])
                # White fill only through green (would look Excellent without overshoot).
                for x in range(70, 100):
                    i = (y * w + x) * 3
                    if x < 80:
                        buf[i:i + 3] = bytes([220, 220, 220])
                # Red/amber tip past green_hi — real 2K Late overshoot.
                for x in range(105, 125):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 90, 210])  # BGR warm red

        data = self._paint(w, h, paint)
        g, c, d = grade_meter_tip_bgr(w, h, data, roi=[0.0, 0.0, 1.0, 1.0])
        self.assertEqual(g, "late", msg=d)
        self.assertGreaterEqual(c, 0.50)

    def test_tip_under_green_is_early(self):
        w, h = 200, 100

        def paint(buf):
            for y in range(40, 90):
                for x in range(80, 101):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 200, 40])
                for x in range(30, 55):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([220, 220, 220])

        data = self._paint(w, h, paint)
        g, c, d = grade_meter_tip_bgr(w, h, data, roi=[0.0, 0.0, 1.0, 1.0])
        self.assertEqual(g, "early", msg=d)

    def test_tip_in_green_is_excellent(self):
        w, h = 200, 100

        def paint(buf):
            # Neon green on upper band (keeps contiguous green_lo..hi).
            for y in range(40, 60):
                for x in range(80, 101):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 200, 40])
            # White tip on lower band inside the same X span → Excellent.
            for y in range(65, 90):
                for x in range(85, 96):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([230, 230, 230])

        data = self._paint(w, h, paint)
        g, c, d = grade_meter_tip_bgr(w, h, data, roi=[0.0, 0.0, 1.0, 1.0])
        self.assertEqual(g, "excellent", msg=d)

    def test_green_colored_tip_near_window_is_excellent(self):
        """White fill stops short; tip itself is neon — must be Excellent (0), not Early +5."""
        w, h = 200, 100

        def paint(buf):
            for y in range(40, 90):
                for x in range(80, 101):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 200, 40])  # neon sweet spot
                # White body ends a few px before green (tip turned green).
                for x in range(60, 78):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([220, 220, 220])

        data = self._paint(w, h, paint)
        g, c, d = grade_meter_tip_bgr(w, h, data, roi=[0.0, 0.0, 1.0, 1.0])
        self.assertEqual(g, "excellent", msg=d)

    def test_far_right_neon_does_not_force_early(self):
        """False neon on the far right must not make a tip-in-green shot Early."""
        w, h = 200, 100

        def paint(buf):
            # Real sweet spot + white tip in it (perfect).
            for y in range(40, 70):
                for x in range(80, 101):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([40, 200, 40])
            for y in range(55, 90):
                for x in range(85, 96):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([230, 230, 230])
            # Far-right decoy neon (UI / court) — stronger peak.
            for y in range(40, 90):
                for x in range(170, 185):
                    i = (y * w + x) * 3
                    buf[i:i + 3] = bytes([30, 255, 30])

        data = self._paint(w, h, paint)
        g, c, d = grade_meter_tip_bgr(w, h, data, roi=[0.0, 0.0, 1.0, 1.0])
        self.assertEqual(g, "excellent", msg=d)

    def test_meter_excellent_never_nudges_dial(self):
        s, cfg = _settings(0.500, learn_meter=True)
        learner = AdaptiveLearner()
        learner.begin_shot()
        ok = learner.observe_grade(
            s, cfg, "excellent", 0.92, text="(meter:tip=90 green=80-100)"
        )
        self.assertFalse(ok)
        self.assertAlmostEqual(s.release, 0.500, places=3)
        self.assertIn("0 ms", learner.note)
        self.assertIn("0 ms", learner.note)


if __name__ == "__main__":
    unittest.main(verbosity=2)
