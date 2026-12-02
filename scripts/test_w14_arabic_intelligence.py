#!/usr/bin/env python3
"""Unit tests for Wave 14 Arabic intelligence qualification artifacts and metrics (CI-safe)."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import qualify_arabic_intelligence_w14 as w14  # noqa: E402


class TestW14ArabicIntelligence(unittest.TestCase):
    def test_dual_metrics_preserves_raw_surface_and_measures_diacritics_separately(self) -> None:
        m_fold = w14.compute_dual_metrics("الإدارة العربية ٢٠٢٦", "الاداره العربيه 2026")
        self.assertGreater(m_fold["raw_wer"], 0.5)
        self.assertGreater(m_fold["strip_diacritics_wer"], 0.5)
        self.assertEqual(m_fold["normalized_wer"], 0.0)
        self.assertEqual(m_fold["normalized_cer"], 0.0)

        m_harakat = w14.compute_dual_metrics("صَائِرٌ خَبَرًا", "صائر خبرا")
        self.assertGreater(m_harakat["raw_wer"], 0.0)
        self.assertEqual(m_harakat["strip_diacritics_wer"], 0.0)
        self.assertEqual(m_harakat["normalized_wer"], 0.0)

    def test_repetition_loop_detection(self) -> None:
        self.assertTrue(w14.has_repetition_loop("اشكرك اشكرك اشكرك جدا"))
        self.assertTrue(w14.has_repetition_loop("Thank you thank you thank you very much"))
        self.assertFalse(w14.has_repetition_loop("افتح مشروع Ecra وسو code review الآن"))

    def test_committed_w14_artifacts_verify_and_reject_tamper(self) -> None:
        json_path = (
            REPO_ROOT
            / "docs"
            / "benchmarks"
            / "real_qual"
            / "w14-arabic-intelligence-qualification.json"
        )
        md_path = (
            REPO_ROOT
            / "docs"
            / "benchmarks"
            / "real_qual"
            / "W14-ARABIC-INTELLIGENCE-REPORT.md"
        )
        summary = json.loads(json_path.read_text(encoding="utf-8"))
        report_md = md_path.read_text(encoding="utf-8")
        w14.verify_w14_artifacts(summary, report_md)

        # Must fail closed on host path leaks
        with self.assertRaises(ValueError):
            w14.assert_no_host_paths(r"C:\Users\alice\models", "leak")

        # Must fail closed if preserved Wave 8 baselines are overwritten
        mutated = copy.deepcopy(summary)
        mutated["preserved_wave8_baselines"]["core_faster_whisper_tiny_ar_wer"] = 0.05
        with self.assertRaises(ValueError):
            w14.verify_w14_artifacts(mutated, report_md)

        # Must fail closed if Markdown drifts from summary JSON
        with self.assertRaises(ValueError):
            w14.verify_w14_artifacts(summary, report_md + "\nDRIFT\n")

        # Must fail closed on suite mismatch or frozen-000b2 tampering
        bad_suite = copy.deepcopy(summary)
        bad_suite["phase_d_rust_cli_verification"]["benchmark_suites_passed"] = 5
        with self.assertRaises(ValueError):
            w14.verify_w14_artifacts(bad_suite, w14.render_markdown_report(bad_suite))


if __name__ == "__main__":
    unittest.main()
