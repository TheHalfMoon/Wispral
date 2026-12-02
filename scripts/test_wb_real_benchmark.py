#!/usr/bin/env python3
"""Unit tests for scripts/run_wb_real_benchmark.py (CI-safe, stdlib-only)."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_wb_real_benchmark as wb  # noqa: E402


def _git_init_and_commit(repo_dir: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "ci@example.com"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "CI Fixture"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, timeout=30)
    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "commit.gpgsign=false", "commit", "-q", "-m", message],
        check=True,
        timeout=30,
    )
    return wb.git_rev(repo_dir, "HEAD")


class TestWbRealBenchmark(unittest.TestCase):
    def test_committed_wb_real_artifacts_verify(self) -> None:
        summary_path = REPO_ROOT / "docs" / "benchmarks" / "real_qual" / "wb-real-summary.json"
        report_path = REPO_ROOT / "docs" / "benchmarks" / "real_qual" / "WB-REAL-REPORT.md"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        report_md = report_path.read_text(encoding="utf-8")
        wb.verify_summary_invariants(summary, wispral_dir=REPO_ROOT, report_md=report_md)

    def test_host_path_sanitizer_rejects_local_paths(self) -> None:
        wb.assert_no_host_paths("docs/benchmarks/real_qual/wb-real-summary.json", "repo-relative")
        wb.assert_no_host_paths("https://github.com/TheHalfMoon/Wispral", "https-url")
        bad_samples = [
            r"C:\Users\alice\repo",
            r"D:\ExampleWorkspace\Wispral",
            "D:/ExampleWorkspace/Wispral",
            "/Users/alice/workspace",
            "/home/bob/project",
            "local-dir-wispral" + "-master-test",
        ]
        home_name = Path.home().name.strip()
        if len(home_name) >= 3 and home_name.lower() not in wb._IGNORED_GENERIC_USERNAMES:
            bad_samples.append(f"/tmp/{home_name}/leak")
        for bad in bad_samples:
            with self.assertRaises(ValueError, msg=f"Should reject host pattern in {bad!r}"):
                wb.assert_no_host_paths(bad, "test-sample")

    def test_invariants_reject_fabricated_measured_gates_and_md_drift(self) -> None:
        summary_path = REPO_ROOT / "docs" / "benchmarks" / "real_qual" / "wb-real-summary.json"
        report_path = REPO_ROOT / "docs" / "benchmarks" / "real_qual" / "WB-REAL-REPORT.md"
        base_summary = json.loads(summary_path.read_text(encoding="utf-8"))
        base_md = report_path.read_text(encoding="utf-8")

        # 1. Relabeling an unmeasured gate as MEASURED must fail closed
        mutated_gate = copy.deepcopy(base_summary)
        mutated_gate["not_measured_release_gates"]["human_mos_listening_evaluation"] = "MEASURED (4.9)"
        with self.assertRaises(ValueError):
            wb.verify_summary_invariants(mutated_gate, wispral_dir=REPO_ROOT)

        # 2. Claiming external competitor head-to-head is MEASURED must fail closed
        mutated_comp = copy.deepcopy(base_summary)
        mutated_comp["competitive_capability_matrix"][0]["head_to_head_external_benchmark"] = "MEASURED BEATS ALL"
        with self.assertRaises(ValueError):
            wb.verify_summary_invariants(mutated_comp, wispral_dir=REPO_ROOT)

        # 3. License isolation breach must fail closed
        mutated_lic = copy.deepcopy(base_summary)
        mutated_lic["license_isolation"]["cross_license_code_copied"] = True
        with self.assertRaises(ValueError):
            wb.verify_summary_invariants(mutated_lic, wispral_dir=REPO_ROOT)

        # 4. Invalid repo SHA or leaked WS session must fail closed
        mutated_sha = copy.deepcopy(base_summary)
        mutated_sha["repositories"]["wispral"]["baseline_main_sha"] = "not-a-sha"
        with self.assertRaises(ValueError):
            wb.verify_summary_invariants(mutated_sha, wispral_dir=REPO_ROOT)

        mutated_ws = copy.deepcopy(base_summary)
        mutated_ws["pillars"]["omalla"]["concurrency_12_sessions"]["postCloseActiveWs"] = 1
        with self.assertRaises(ValueError):
            wb.verify_summary_invariants(mutated_ws, wispral_dir=REPO_ROOT)

        # 5. Markdown drift from canonical renderer must fail closed
        with self.assertRaises(ValueError):
            wb.verify_summary_invariants(base_summary, wispral_dir=REPO_ROOT, report_md=base_md + "\nDRIFT\n")

    def test_build_summary_end_to_end_with_fixture_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            w_dir = root / "wispral"
            side_dir = root / "side"
            studio_dir = root / "studio"

            # Copy committed in-repo core/klaint/omalla fixtures
            (w_dir / "docs" / "benchmarks" / "real_qual").mkdir(parents=True)
            for fname in (
                "core-real-qualification.json",
                "klaint-real-qualification.json",
                "omalla-real-qualification.json",
            ):
                shutil.copy2(
                    REPO_ROOT / "docs" / "benchmarks" / "real_qual" / fname,
                    w_dir / "docs" / "benchmarks" / "real_qual" / fname,
                )

            # Minimal fixture matching WisprSide schema
            (side_dir / "docs" / "benchmarks" / "real_qual").mkdir(parents=True)
            side_fixture = {
                "schema_version": "wispral.wisprside_real_qualification.v1",
                "generated_at_utc": "2026-12-02T01:00:00Z",
                "pillar": "WisprSide",
                "environment": {
                    "os": "linux",
                    "binary_target": "handy",
                    "staged_runtime_dlls": 0,
                    "registered_compute_devices": [{"index": 0, "kind": "cpu", "name": "CI CPU", "vram": "4096MB"}],
                    "discovered_asr_model": {"id": "ggml-tiny", "filename": "ggml-tiny.bin", "size_mb": 74, "is_custom": True},
                },
                "native_transcribe_cpp_qualification": {
                    "summary": {
                        "total_clips": 10,
                        "en_human_mean_wer": 0.1,
                        "ar_eg_fleurs_mean_wer": 0.6,
                        "ar_eg_fleurs_mean_cer": 0.2,
                        "median_warm_ms": 5000.0,
                        "p95_warm_ms": 9000.0,
                        "median_rtf": 1.2,
                        "max_peak_tree_rss_mb": 200.0,
                        "note": "fixture",
                    },
                    "backend_comparison": {
                        "clip_id": "en-human-01",
                        "cpu": {"bound_backend": "CPU", "load_ms": 400, "warm_best_ms": 5000, "rtf": 1.1, "peak_tree_rss_mb": 200.0},
                        "vulkan": {"bound_backend": "Vulkan0", "load_ms": 300, "best_ms": 500, "rtf": 10.0, "peak_tree_rss_mb": 210.0},
                    },
                    "clips": [],
                },
                "rust_and_wasapi_qualification": {
                    "cargo_test_lib_passed": 346,
                    "cargo_test_lib_failed": 0,
                    "cargo_test_lib_ignored": 18,
                    "wasapi_and_permissions": {
                        "input_device_count": 1,
                        "input_enumeration_ok": True,
                        "mic_permission": "allowed",
                        "output_device_count": 1,
                        "output_enumeration_ok": True,
                        "supported": True,
                    },
                },
                "frontend_and_playwright_qualification": {
                    "check_translations": {"ok": True, "duration_ms": 100.0},
                    "check_model_languages": {"ok": True, "duration_ms": 100.0},
                    "check_catalog": {"ok": True, "duration_ms": 100.0},
                    "test_keyboard": {"ok": True, "duration_ms": 100.0},
                    "lint": {"ok": True, "duration_ms": 100.0},
                    "build": {"ok": True, "duration_ms": 100.0},
                    "test_playwright": {"ok": True, "duration_ms": 100.0, "passed_tests": 5},
                },
                "not_measured_or_release_gates": {
                    "live_human_room_mic_dictation_panel": {"status": "RELEASE_GATE_TARGET (NOT_MEASURED)", "reason": "fixture"},
                    "live_cross_app_desktop_typing_study": {"status": "RELEASE_GATE_TARGET (NOT_MEASURED)", "reason": "fixture"},
                },
            }
            (side_dir / "docs" / "benchmarks" / "real_qual" / "wisprside-real-qualification.json").write_text(
                json.dumps(side_fixture), encoding="utf-8"
            )

            # Minimal fixture matching WisprStudio schema
            (studio_dir / "docs" / "benchmarks" / "real_qual").mkdir(parents=True)
            studio_fixture = {
                "schema_version": "wispral.wisprstudio_real_qualification.v1",
                "generated_at_utc": "2026-12-02T02:00:00Z",
                "pillar": "WisprStudio",
                "license": "AGPL-3.0-only",
                "environment": {
                    "os": "posix",
                    "tts_engine": "PiperBackend",
                    "tts_voices": ["en_US-lessac-medium", "ar_JO-kareem-medium"],
                    "asr_roundtrip_engine": "faster-whisper-base",
                    "browsers": "chromium headless",
                },
                "neural_tts_and_intelligibility_qualification": {
                    "asr_load_ms": 1000.0,
                    "peak_rss_mb": 500.0,
                    "en_mean_wer": 0.11,
                    "en_mean_cer": 0.03,
                    "ar_mean_wer": 0.10,
                    "ar_mean_cer": 0.02,
                    "clips": [{}] * 8,
                    "evaluation_nature": "AUTOMATED_SUPPLEMENTARY_NOT_HUMAN_MOS",
                },
                "studio_production_pipeline_qualification": {
                    "watermark_qim_v1": {
                        "scheme": "wispral-qim-v1",
                        "clips_verified": 8,
                        "mean_watermark_snr_db": 56.0,
                        "watermark_snr_scope_note": "fixture",
                        "tamper_fail_closed_all": True,
                    },
                    "consent_ledger_and_provenance": {
                        "ed25519_grant_epoch": 0,
                        "revoked_epoch": 1,
                        "mid_render_chunks_executed": 1,
                        "purged_embeddings": 1,
                        "ledger_integrity": [{}, {}],
                        "export_provenance_verified": True,
                    },
                    "arabic_proclitic_lexicon": {"ok": True, "input": "x", "output": "y"},
                    "smart_fit_multispeaker": {"overlapping_segments_allowed": True, "planned_segments": 3, "total_duration_s": 15.0},
                    "anonymous_diarization": {"clusters": ["SPEAKER_00", "SPEAKER_01"], "identity_verified": False},
                    "atomic_project_store": {"crash_recovery_from_bak": True, "undo_redo_verified": True},
                },
                "ui_packaging_and_ci_qualification": {
                    "validate_store_foundation": {"ok": True, "duration_ms": 10.0},
                    "locale_check": {"ok": True, "duration_ms": 10.0, "locales": 22, "keys": 1923},
                    "ci_store_packaging_node_tests": {"ok": True, "duration_ms": 10.0, "passed": 11, "skipped_squashfs_tools": 2},
                    "distribution_identity_and_installer_tests": {"ok": True, "duration_ms": 10.0},
                    "electron_build": {"ok": True, "duration_ms": 10.0},
                    "web_build": {"ok": True, "duration_ms": 10.0},
                    "playwright_chromium_ui": {
                        "ok": True,
                        "backend_mode": "fixture",
                        "title": "WisprStudio",
                        "routes_verified": 11,
                        "viewports": ["1440x900", "640x720"],
                        "page_errors": 0,
                        "server_5xx": 0,
                        "console_errors": 0,
                        "duration_ms": 10.0,
                    },
                    "python_ci_cross_platform_suites": {
                        "ok": True,
                        "suites_run": 10,
                        "passed": 186,
                        "skipped": 0,
                        "duration_ms": 10.0,
                        "test_electron_transition_ubuntu_bash": "VERIFIED_ON_UBUNTU_CI",
                    },
                },
                "not_measured_or_release_gates": {
                    "human_mos_listening_evaluation": {"status": "RELEASE_GATE_TARGET (NOT_MEASURED)", "reason": "fixture"},
                    "native_live_electron_gpu_installer_smoke": {"status": "RELEASE_GATE_TARGET (NOT_MEASURED)", "reason": "fixture"},
                },
            }
            (studio_dir / "docs" / "benchmarks" / "real_qual" / "wisprstudio-real-qualification.json").write_text(
                json.dumps(studio_fixture), encoding="utf-8"
            )

            w_sha = _git_init_and_commit(w_dir, "fixture wispral")
            side_sha = _git_init_and_commit(side_dir, "fixture side")
            studio_sha = _git_init_and_commit(studio_dir, "fixture studio")

            summary = wb.build_summary(
                w_dir,
                side_dir,
                studio_dir,
                wispral_ref="HEAD",
                generated_at_utc="2026-12-02T03:50:00Z",
            )
            self.assertEqual(summary["repositories"]["wispral"]["baseline_main_sha"], w_sha)
            self.assertEqual(summary["repositories"]["wisprside"]["qualified_main_sha"], side_sha)
            self.assertEqual(summary["repositories"]["wisprstudio"]["qualified_main_sha"], studio_sha)
            md = wb.render_markdown_report(summary)
            wb.verify_summary_invariants(summary, wispral_dir=w_dir, report_md=md)


if __name__ == "__main__":
    unittest.main()
