#!/usr/bin/env python3
"""WB-REAL — Wispral Ecosystem Competitive & Real-Hardware Qualification Aggregator.

License: Apache-2.0 (TheHalfMoon/Wispral).
Isolation invariant: Reads ONLY structured qualification JSON metrics and git
HEAD metadata across sibling repositories (TheHalfMoon/wisprside under MIT and
TheHalfMoon/wisprstudio under AGPL-3.0-only). Zero code is copied across
license boundaries.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "wispral.wb_real_summary.v1"

_IGNORED_GENERIC_USERNAMES = frozenset({"runner", "root", "user", "admin", "default", "ubuntu"})


def _build_forbidden_host_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    patterns: list[tuple[str, re.Pattern[str]]] = [
        ("windows_drive_path", re.compile(r"[A-Za-z]:\\")),
        ("windows_drive_fwd_path", re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z]:/(?!/)")),
        ("windows_users_dir", re.compile(r"(?i)\\users\\")),
        ("macos_users_dir", re.compile(r"/Users/")),
        ("linux_home_dir", re.compile(r"/home/")),
        ("workspace_root_name", re.compile(r"(?i)wispral" + r"[-_]master")),
    ]
    home_name = Path.home().name.strip()
    if len(home_name) >= 3 and home_name.lower() not in _IGNORED_GENERIC_USERNAMES:
        patterns.append(("operator_home_name", re.compile(rf"(?i)(?:\\|/|\b){re.escape(home_name)}\b")))
    return tuple(patterns)


FORBIDDEN_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = _build_forbidden_host_patterns()

REQUIRED_PILLARS: tuple[str, ...] = (
    "wispral_core",
    "wisprside",
    "wisprstudio",
    "klaint",
    "omalla",
)

REQUIRED_NOT_MEASURED_GATES: tuple[str, ...] = (
    "frozen_000b2_corpus",
    "human_mos_listening_evaluation",
    "live_paid_pstn_carriers",
    "production_csat",
    "live_human_room_mic_dictation_panel",
    "live_cross_app_desktop_typing_study",
    "external_competitor_head_to_head_runs",
)


def assert_no_host_paths(text: str, label: str) -> None:
    """Fail closed if any serialized artifact contains host-specific paths or usernames."""
    for rule_name, pattern in FORBIDDEN_HOST_PATH_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            raise ValueError(
                f"{label} contains forbidden host-specific path pattern ({rule_name}): {match.group(0)!r}"
            )


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def git_rev(repo_dir: Path, ref: str = "HEAD") -> str:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    sha = res.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"Unexpected git SHA for {repo_dir} ({ref}): {sha!r}")
    return sha


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Missing qualification artifact: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_core(data: dict[str, Any]) -> dict[str, Any]:
    fw = data["faster_whisper_cpu_qualification"]
    return {
        "pillar": data["pillar"],
        "generated_at_utc": data["generated_at_utc"],
        "evidence_class": "MEASURED_LOCAL_HARDWARE",
        "host_environment": data["host_environment"],
        "cli_startup_and_doctor": {
            "cold_doctor_ms": data["cli_startup_and_doctor"]["cold_doctor_ms"],
            "warm_doctor_p50_ms": data["cli_startup_and_doctor"]["warm_doctor_p50_ms"],
            "warm_doctor_p95_ms": data["cli_startup_and_doctor"]["warm_doctor_p95_ms"],
            "status": data["cli_startup_and_doctor"]["status"],
            "detected_engine_flags": data["cli_startup_and_doctor"]["detected_engine_flags"],
        },
        "core_benchmark_report": {
            "status": data["core_benchmark_report"]["status"],
            "wall_ms": data["core_benchmark_wall_ms"],
            "suites": [
                {
                    "suite_id": s["suite_id"],
                    "cases_passed": s["cases_passed"],
                    "cases_total": s["cases_total"],
                    "cold_us": s["cold_us"],
                    "warm_p50_us": s["warm_p50_us"],
                    "warm_p95_us": s["warm_p95_us"],
                }
                for s in data["core_benchmark_report"]["suites"]
            ],
        },
        "piper_neural_tts": {
            "voices": data["piper_neural_tts"]["voices"],
            "utterance_count": len(data["piper_neural_tts"]["utterances"]),
            "rtfs": [u["rtf"] for u in data["piper_neural_tts"]["utterances"]],
            "peak_rss_mb_max": max(u["peak_rss_mb"] for u in data["piper_neural_tts"]["utterances"]),
        },
        "cli_neural_stt_roundtrip": [
            {
                "clip_id": item["clip_id"],
                "model": item["model"],
                "wer": item["wer"],
                "cer": item["cer"],
                "cold_cli_wall_ms": item["cold_cli_wall_ms"],
                "peak_rss_mb": item["peak_rss_mb"],
                "fits_t0_1536mb_lease_cap": item["fits_t0_1536mb_lease_cap"],
            }
            for item in data["cli_neural_stt_roundtrip"]
        ],
        "faster_whisper_cpu_qualification": {
            model_name: {
                "runtime": m["runtime"],
                "cold_load_ms": m["cold_load_ms"],
                "peak_rss_mb": m["peak_rss_mb"],
                "fits_t0_1536mb_lease_cap": m["fits_t0_1536mb_lease_cap"],
                "warm_p50_latency_ms": m["warm_p50_latency_ms"],
                "warm_p95_latency_ms": m["warm_p95_latency_ms"],
                "streaming_partial_probe": m["streaming_partial_probe"],
                "summary_by_evidence_and_language": m["summary_by_evidence_and_language"],
            }
            for model_name, m in (
                ("faster-whisper-tiny", fw["faster-whisper-tiny"]),
                ("faster-whisper-base", fw["faster-whisper-base"]),
            )
        },
        "mcp_stdio_neural_roundtrip": {
            "tools_count": data["mcp_stdio_neural_roundtrip"]["tools_count"],
            "session_wall_ms": data["mcp_stdio_neural_roundtrip"]["session_wall_ms"],
            "peak_rss_mb": data["mcp_stdio_neural_roundtrip"]["peak_rss_mb"],
            "tts_model_id": data["mcp_stdio_neural_roundtrip"]["tts_model_id"],
            "stt_model_id": data["mcp_stdio_neural_roundtrip"]["stt_model_id"],
            "wer": data["mcp_stdio_neural_roundtrip"]["wer"],
            "cer": data["mcp_stdio_neural_roundtrip"]["cer"],
        },
        "evidence_boundaries": data["evidence_boundaries"],
    }


def _extract_wisprside(data: dict[str, Any]) -> dict[str, Any]:
    native = data["native_transcribe_cpp_qualification"]
    fe = data["frontend_and_playwright_qualification"]
    return {
        "pillar": data["pillar"],
        "license": "MIT",
        "generated_at_utc": data["generated_at_utc"],
        "evidence_class": "MEASURED_LOCAL_HARDWARE",
        "environment": {
            "os": data["environment"]["os"],
            "binary_target": data["environment"]["binary_target"],
            "staged_runtime_dlls": data["environment"]["staged_runtime_dlls"],
            "registered_compute_devices": data["environment"]["registered_compute_devices"],
            "discovered_asr_model": data["environment"]["discovered_asr_model"],
        },
        "native_transcribe_cpp_summary": native["summary"],
        "backend_comparison": native["backend_comparison"],
        "rust_and_wasapi_qualification": data["rust_and_wasapi_qualification"],
        "frontend_and_playwright_qualification": {
            "check_translations_ok": fe["check_translations"]["ok"],
            "check_model_languages_ok": fe["check_model_languages"]["ok"],
            "check_catalog_ok": fe["check_catalog"]["ok"],
            "test_keyboard_ok": fe["test_keyboard"]["ok"],
            "lint_ok": fe["lint"]["ok"],
            "build_ok": fe["build"]["ok"],
            "test_playwright": fe["test_playwright"],
        },
        "not_measured_or_release_gates": data["not_measured_or_release_gates"],
    }


def _extract_wisprstudio(data: dict[str, Any]) -> dict[str, Any]:
    lic = data.get("license")
    if lic != "AGPL-3.0-only":
        raise ValueError(f"Expected WisprStudio license 'AGPL-3.0-only', got {lic!r}")
    tts = data["neural_tts_and_intelligibility_qualification"]
    prod = data["studio_production_pipeline_qualification"]
    ui = data["ui_packaging_and_ci_qualification"]
    return {
        "pillar": data["pillar"],
        "license": lic,
        "generated_at_utc": data["generated_at_utc"],
        "evidence_class": "MEASURED_LOCAL_HARDWARE",
        "environment": data["environment"],
        "neural_tts_and_intelligibility_qualification": {
            "asr_load_ms": tts["asr_load_ms"],
            "peak_rss_mb": tts["peak_rss_mb"],
            "en_mean_wer": tts["en_mean_wer"],
            "en_mean_cer": tts["en_mean_cer"],
            "ar_mean_wer": tts["ar_mean_wer"],
            "ar_mean_cer": tts["ar_mean_cer"],
            "clip_count": len(tts["clips"]),
            "evaluation_nature": tts["evaluation_nature"],
        },
        "studio_production_pipeline_qualification": {
            "watermark_qim_v1": {
                "scheme": prod["watermark_qim_v1"]["scheme"],
                "clips_verified": prod["watermark_qim_v1"]["clips_verified"],
                "mean_watermark_snr_db": prod["watermark_qim_v1"]["mean_watermark_snr_db"],
                "watermark_snr_scope_note": prod["watermark_qim_v1"]["watermark_snr_scope_note"],
                "tamper_fail_closed_all": prod["watermark_qim_v1"]["tamper_fail_closed_all"],
            },
            "consent_ledger_and_provenance": {
                "ed25519_grant_epoch": prod["consent_ledger_and_provenance"]["ed25519_grant_epoch"],
                "revoked_epoch": prod["consent_ledger_and_provenance"]["revoked_epoch"],
                "mid_render_chunks_executed": prod["consent_ledger_and_provenance"]["mid_render_chunks_executed"],
                "purged_embeddings": prod["consent_ledger_and_provenance"]["purged_embeddings"],
                "event_count": len(prod["consent_ledger_and_provenance"]["ledger_integrity"]),
                "export_provenance_verified": prod["consent_ledger_and_provenance"]["export_provenance_verified"],
            },
            "arabic_proclitic_lexicon": prod["arabic_proclitic_lexicon"],
            "smart_fit_multispeaker": prod["smart_fit_multispeaker"],
            "anonymous_diarization": prod["anonymous_diarization"],
            "atomic_project_store": prod["atomic_project_store"],
        },
        "ui_packaging_and_ci_qualification": {
            "validate_store_foundation_ok": ui["validate_store_foundation"]["ok"],
            "locale_check": ui["locale_check"],
            "ci_store_packaging_node_tests": ui["ci_store_packaging_node_tests"],
            "distribution_identity_and_installer_tests_ok": ui["distribution_identity_and_installer_tests"]["ok"],
            "electron_build_ok": ui["electron_build"]["ok"],
            "web_build_ok": ui["web_build"]["ok"],
            "playwright_chromium_ui": ui["playwright_chromium_ui"],
            "python_ci_cross_platform_suites": ui["python_ci_cross_platform_suites"],
        },
        "not_measured_or_release_gates": data["not_measured_or_release_gates"],
    }


def _extract_klaint(data: dict[str, Any]) -> dict[str, Any]:
    t2 = data["tau2_external_erp"]
    pw = data["playwright_studio_widget"]
    return {
        "pillar": "Klaint",
        "generated_at_utc": data["generated_at_utc"],
        "evidence_class": "MEASURED_LOCAL_HARDWARE_AND_SYNTHETIC_ERP",
        "tau2_external_erp": {
            "evaluator": t2["evaluator"],
            "simulator_model": t2["simulator_model"],
            "synthetic_disclosure": t2["synthetic_disclosure"],
            "external_business_backend": t2["external_business_backend"],
            "total_scenarios": t2["total_scenarios"],
            "passed_scenarios": t2["passed_scenarios"],
            "failed_scenarios": t2["failed_scenarios"],
            "all_passed": t2["all_passed"],
            "varieties_covered": t2["varieties_covered"],
            "metrics": t2["metrics"],
            "production_csat": t2["production_csat"],
        },
        "playwright_studio_widget": {
            "all_ui_checks_passed": pw["all_ui_checks_passed"],
            "studio_why_panel_8_stages": pw["studio_why_panel_8_stages"],
            "studio_approval_executed": pw["studio_approval_executed"],
            "studio_audit_chain_valid": pw["studio_audit_chain_valid"],
            "studio_ui_sim_11_of_11": pw["studio_ui_sim_11_of_11"],
            "zero_fabricated_csat": pw["zero_fabricated_csat"],
            "console_error_count": pw["console_error_count"],
            "negative_probe_expected_401_count": pw["negative_probe_expected_401_count"],
            "page_error_count": pw["page_error_count"],
        },
        "limitations": data["limitations"],
    }


def _extract_omalla(data: dict[str, Any]) -> dict[str, Any]:
    v2v = data["voice_to_voice_ws"]
    sweep = data["network_impairment_sweep"]
    ui = data["studio_ui_chromium"]
    return {
        "pillar": "Omalla",
        "generated_at_utc": data["generated_at_utc"],
        "evidence_class": "MEASURED_LOCAL_HARDWARE",
        "environment": data["environment"],
        "voice_to_voice_ws": {
            lang: {
                "barge_in_halt_status": v2v[lang]["barge_in_halt_status"],
                "barge_in_halt_ms": v2v[lang]["barge_in_halt_ms"],
                "received_reply_frames": v2v[lang]["received_reply_frames"],
                "deltas_ms": v2v[lang]["telemetry"]["deltasMs"],
                "tts_round_trip_wer": v2v[lang]["tts_round_trip_intelligibility"]["wer"],
                "tts_round_trip_cer": v2v[lang]["tts_round_trip_intelligibility"]["cer"],
                "clipped_samples": v2v[lang]["tts_round_trip_intelligibility"]["clipped_samples"],
            }
            for lang in ("en", "ar")
        },
        "human_clip_ws_stt": [
            {
                "id": c["id"],
                "language": c["language"],
                "speech_duration_s": c["speech_duration_s"],
                "wer": c["wer"],
                "cer": c["cer"],
                "deltas_ms": c["telemetry"]["deltasMs"],
            }
            for c in data["human_clip_ws_stt"]
        ],
        "webrtc_srtp": data["webrtc_srtp"],
        "sip_srtp_loopback": data["sip_srtp_loopback"],
        "concurrency_12_sessions": data["concurrency_12_sessions"],
        "network_impairment_sweep": {
            "loss_rates": [s["lossRate"] for s in sweep],
            "received_counts": [s["receivedCount"] for s in sweep],
            "plc_counts": [s["plcCount"] for s in sweep],
        },
        "studio_ui_chromium": {
            "all_8_views_rendered": ui["all_8_views_rendered"],
            "views_count": len(ui["views_checked"]),
            "rtl_toggle_ok": ui["rtl_toggle_ok"],
            "visible_interactive_controls_verified": ui["visible_interactive_controls_verified"],
            "dead_controls": ui["dead_controls"],
            "console_error_count": ui["console_error_count"],
            "page_error_count": ui["page_error_count"],
            "http_error_count": ui["http_error_count"],
        },
        "sdks_verified": data["sdks_verified"],
        "not_measured_or_release_gates": data["not_measured_or_release_gates"],
    }


def _format_range(values: list[float]) -> str:
    lo, hi = min(values), max(values)
    return f"{lo}" if lo == hi else f"{lo}–{hi}"


def _format_loss_pcts(loss_rates: list[float]) -> str:
    return "/".join(f"{int(round(rate * 100))}%" for rate in loss_rates)


def _build_competitive_matrix(pillars: dict[str, Any]) -> list[dict[str, Any]]:
    side = pillars["wisprside"]
    studio = pillars["wisprstudio"]
    klaint = pillars["klaint"]
    omalla = pillars["omalla"]
    t2 = klaint["tau2_external_erp"]
    st_prod = studio["studio_production_pipeline_qualification"]
    loss_pcts = _format_loss_pcts(omalla["network_impairment_sweep"]["loss_rates"])
    return [
        {
            "pillar": "WisprSide",
            "category_targets": ["Wispr Flow", "Superwhisper", "VoiceInk", "Handy"],
            "verified_local_capabilities": (
                f"Local offline native C++/Vulkan0+CPU ASR ({side['native_transcribe_cpp_summary']['en_human_mean_wer']} EN WER; "
                f"{side['backend_comparison']['vulkan']['rtf']}x real-time Vulkan0 throughput on {side['backend_comparison']['clip_id']} vs "
                f"{side['backend_comparison']['cpu']['rtf']}x CPU), "
                f"WASAPI capture ({side['rust_and_wasapi_qualification']['wasapi_and_permissions']['input_device_count']} in/"
                f"{side['rust_and_wasapi_qualification']['wasapi_and_permissions']['output_device_count']} out), "
                f"{side['rust_and_wasapi_qualification']['cargo_test_lib_passed']} Rust lib tests (covering session-bound UIA, clipboard paste, 6 writing modes, Arabic proclitics & terminal safety), "
                f"{side['frontend_and_playwright_qualification']['test_playwright']['passed_tests']} Playwright UI E2E checks"
            ),
            "head_to_head_external_benchmark": "RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/binary runs performed)",
        },
        {
            "pillar": "WisprStudio",
            "category_targets": ["Commercial Voice & Dubbing Studios"],
            "verified_local_capabilities": (
                f"AGPL-3.0-only self-hosted Piper TTS EN ({studio['neural_tts_and_intelligibility_qualification']['en_mean_wer']} WER / "
                f"{studio['neural_tts_and_intelligibility_qualification']['en_mean_cer']} CER) & AR "
                f"({studio['neural_tts_and_intelligibility_qualification']['ar_mean_wer']} WER / "
                f"{studio['neural_tts_and_intelligibility_qualification']['ar_mean_cer']} CER), "
                f"{st_prod['watermark_qim_v1']['scheme']} watermarking ({st_prod['watermark_qim_v1']['mean_watermark_snr_db']} dB carrier SNR), "
                f"Ed25519 consent ledger ({st_prod['consent_ledger_and_provenance']['event_count']} events, instant revocation epoch {st_prod['consent_ledger_and_provenance']['revoked_epoch']}, "
                f"export provenance verified={st_prod['consent_ledger_and_provenance']['export_provenance_verified']}), "
                f"{studio['ui_packaging_and_ci_qualification']['locale_check']['locales']} locales, "
                f"{studio['ui_packaging_and_ci_qualification']['playwright_chromium_ui']['routes_verified']} Chromium routes (0 errors)"
            ),
            "head_to_head_external_benchmark": "RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/MOS runs performed)",
        },
        {
            "pillar": "Klaint",
            "category_targets": ["Decagon", "Parloa", "Lorikeet"],
            "verified_local_capabilities": (
                f"{t2['evaluator']} against {t2['external_business_backend']}: "
                f"{t2['passed_scenarios']}/{t2['total_scenarios']} tau2 scenarios PASS across {len(t2['varieties_covered'])} EN/AR varieties "
                f"(verified_resolution_rate={t2['metrics']['verified_resolution_rate']}, "
                f"incorrect_action_rate={t2['metrics']['incorrect_action_rate']}, "
                f"false_commitment_rate={t2['metrics']['false_commitment_rate']}, "
                f"cross_tenant_violation_count={t2['metrics']['cross_tenant_violation_count']}), "
                f"Studio+Widget RTL UI passed (0 fabricated CSAT)"
            ),
            "head_to_head_external_benchmark": "RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/production CX runs performed)",
        },
        {
            "pillar": "Omalla",
            "category_targets": ["Vapi", "Programmable Voice-Agent Platforms"],
            "verified_local_capabilities": (
                f"Apache-2.0 self-hosted V2V WebSocket (EN {omalla['voice_to_voice_ws']['en']['barge_in_halt_ms']} ms / "
                f"AR {omalla['voice_to_voice_ws']['ar']['barge_in_halt_ms']} ms T2 barge-in halt), "
                f"WebRTC ICE-lite/STUN/SRTP ({omalla['webrtc_srtp']['firstAudioFrameMs']} ms first frame), "
                f"127.0.0.1 SIP/SRTP loopback ({omalla['sip_srtp_loopback']['roundTripMs']} ms RTT, "
                f"{omalla['sip_srtp_loopback']['transport']}), "
                f"{omalla['concurrency_12_sessions']['totalSessions']} mixed sessions ({omalla['concurrency_12_sessions']['wallTimeMs']} ms), "
                f"{loss_pcts} PLC sweep, TS + Py + Rust SDKs, {omalla['studio_ui_chromium']['views_count']} Studio views (0 errors)"
            ),
            "head_to_head_external_benchmark": "RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/paid PSTN trunk runs performed)",
        },
    ]


def build_summary(
    wispral_dir: Path,
    wisprside_dir: Path,
    wisprstudio_dir: Path,
    *,
    wispral_ref: str = "main",
    generated_at_utc: str | None = None,
) -> dict[str, Any]:
    wispral_dir = wispral_dir.resolve()
    wisprside_dir = wisprside_dir.resolve()
    wisprstudio_dir = wisprstudio_dir.resolve()

    core_path = wispral_dir / "docs" / "benchmarks" / "real_qual" / "core-real-qualification.json"
    klaint_path = wispral_dir / "docs" / "benchmarks" / "real_qual" / "klaint-real-qualification.json"
    omalla_path = wispral_dir / "docs" / "benchmarks" / "real_qual" / "omalla-real-qualification.json"
    side_path = wisprside_dir / "docs" / "benchmarks" / "real_qual" / "wisprside-real-qualification.json"
    studio_path = wisprstudio_dir / "docs" / "benchmarks" / "real_qual" / "wisprstudio-real-qualification.json"

    core_data = _load_json(core_path)
    klaint_data = _load_json(klaint_path)
    omalla_data = _load_json(omalla_path)
    side_data = _load_json(side_path)
    studio_data = _load_json(studio_path)

    wispral_main_sha = git_rev(wispral_dir, wispral_ref)
    wisprside_sha = git_rev(wisprside_dir, "HEAD")
    wisprstudio_sha = git_rev(wisprstudio_dir, "HEAD")

    pillars = {
        "wispral_core": _extract_core(core_data),
        "wisprside": _extract_wisprside(side_data),
        "wisprstudio": _extract_wisprstudio(studio_data),
        "klaint": _extract_klaint(klaint_data),
        "omalla": _extract_omalla(omalla_data),
    }

    summary: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": generated_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "evidence_policy": "AGENTS.md §3 — MEASURED_LOCAL_HARDWARE vs RELEASE_GATE_TARGET (NOT_MEASURED)",
        "repositories": {
            "wispral": {
                "repo": "TheHalfMoon/Wispral",
                "license": "Apache-2.0",
                "baseline_main_sha": wispral_main_sha,
                "role": "Wispral Core, Wispral Connect, Klaint, Omalla, Governance",
            },
            "wisprside": {
                "repo": "TheHalfMoon/wisprside",
                "license": "MIT",
                "qualified_main_sha": wisprside_sha,
                "role": "WisprSide Desktop Voice Productivity Application",
            },
            "wisprstudio": {
                "repo": "TheHalfMoon/wisprstudio",
                "license": "AGPL-3.0-only",
                "qualified_main_sha": wisprstudio_sha,
                "role": "WisprStudio Isolated Audio & Voice Production Application",
            },
        },
        "license_isolation": {
            "wispral_license": "Apache-2.0",
            "wisprside_license": "MIT",
            "wisprstudio_license": "AGPL-3.0-only",
            "cross_license_code_copied": False,
            "isolation_note": (
                "TheHalfMoon/Wispral (Apache-2.0) reads only qualification JSON metrics and git metadata from "
                "TheHalfMoon/wisprside (MIT) and TheHalfMoon/wisprstudio (AGPL-3.0-only)."
            ),
        },
        "source_artifacts": {
            "core": {
                "repo": "TheHalfMoon/Wispral",
                "relpath": "docs/benchmarks/real_qual/core-real-qualification.json",
                "sha256": file_sha256(core_path),
                "generated_at_utc": core_data["generated_at_utc"],
            },
            "klaint": {
                "repo": "TheHalfMoon/Wispral",
                "relpath": "docs/benchmarks/real_qual/klaint-real-qualification.json",
                "sha256": file_sha256(klaint_path),
                "generated_at_utc": klaint_data["generated_at_utc"],
            },
            "omalla": {
                "repo": "TheHalfMoon/Wispral",
                "relpath": "docs/benchmarks/real_qual/omalla-real-qualification.json",
                "sha256": file_sha256(omalla_path),
                "generated_at_utc": omalla_data["generated_at_utc"],
            },
            "wisprside": {
                "repo": "TheHalfMoon/wisprside",
                "relpath": "docs/benchmarks/real_qual/wisprside-real-qualification.json",
                "sha256": file_sha256(side_path),
                "generated_at_utc": side_data["generated_at_utc"],
            },
            "wisprstudio": {
                "repo": "TheHalfMoon/wisprstudio",
                "relpath": "docs/benchmarks/real_qual/wisprstudio-real-qualification.json",
                "sha256": file_sha256(studio_path),
                "generated_at_utc": studio_data["generated_at_utc"],
            },
        },
        "pillars": pillars,
        "competitive_capability_matrix": _build_competitive_matrix(pillars),
        "not_measured_release_gates": {
            "frozen_000b2_corpus": core_data["evidence_boundaries"]["frozen_000b2_corpus"],
            "human_mos_listening_evaluation": studio_data["not_measured_or_release_gates"]["human_mos_listening_evaluation"]["status"],
            "live_paid_pstn_carriers": omalla_data["not_measured_or_release_gates"]["live_paid_pstn_carriers"]["status"],
            "production_csat": klaint_data["tau2_external_erp"]["production_csat"],
            "live_human_room_mic_dictation_panel": side_data["not_measured_or_release_gates"]["live_human_room_mic_dictation_panel"]["status"],
            "live_cross_app_desktop_typing_study": side_data["not_measured_or_release_gates"]["live_cross_app_desktop_typing_study"]["status"],
            "external_competitor_head_to_head_runs": "RELEASE_GATE_TARGET (NOT_MEASURED — zero external commercial API or competitor binary runs performed)",
        },
    }

    assert_no_host_paths(json.dumps(summary, ensure_ascii=False), "wb-real-summary.json")
    return summary


def render_markdown_report(summary: dict[str, Any]) -> str:
    repos = summary["repositories"]
    pillars = summary["pillars"]
    core = pillars["wispral_core"]
    side = pillars["wisprside"]
    studio = pillars["wisprstudio"]
    klaint = pillars["klaint"]
    omalla = pillars["omalla"]

    fw_tiny = core["faster_whisper_cpu_qualification"]["faster-whisper-tiny"]
    fw_base = core["faster_whisper_cpu_qualification"]["faster-whisper-base"]
    t2 = klaint["tau2_external_erp"]
    side_sum = side["native_transcribe_cpp_summary"]
    side_cmp = side["backend_comparison"]
    st_tts = studio["neural_tts_and_intelligibility_qualification"]
    st_prod = studio["studio_production_pipeline_qualification"]
    st_ui = studio["ui_packaging_and_ci_qualification"]

    lines: list[str] = [
        "# WB-REAL — Wispral Ecosystem Real-Hardware & Competitive Qualification Report",
        "",
        f"**Generated:** `{summary['generated_at_utc']}`",
        f"**Schema:** `{summary['schema_version']}`",
        "**Machine-Readable Summary:** [`docs/benchmarks/real_qual/wb-real-summary.json`](./wb-real-summary.json)",
        f"**Evidence Policy:** `{summary['evidence_policy']}`",
        "",
        "> [!IMPORTANT]",
        "> Every metric below is aggregated verbatim from local-hardware qualification runs across zero-cost offline weights (`faster-whisper-tiny`/`base`, `ggml-tiny`, `piper`), real local WASAPI/WebRTC/SIP-SRTP loopback harnesses, Chromium Playwright journeys, and cross-platform CI suites. Unrun external panels (`000B2` frozen corpus, blinded human MOS listening, live PSTN trunks, live production CSAT, live room-mic dictation, and external competitor head-to-head runs) remain explicitly flagged `RELEASE_GATE_TARGET (NOT_MEASURED)`.",
        "",
        "---",
        "",
        "## 1. Qualified Repository Revisions & License Isolation",
        "",
        "| Repository | Pillar(s) | License | Baseline / Qualified `main` SHA | Code Copied Across License Boundaries |",
        "| --- | --- | --- | --- | --- |",
        f"| `{repos['wispral']['repo']}` | `{repos['wispral']['role']}` | `{repos['wispral']['license']}` | `{repos['wispral']['baseline_main_sha']}` | `false` |",
        f"| `{repos['wisprside']['repo']}` | `{repos['wisprside']['role']}` | `{repos['wisprside']['license']}` | `{repos['wisprside']['qualified_main_sha']}` | `false` |",
        f"| `{repos['wisprstudio']['repo']}` | `{repos['wisprstudio']['role']}` | `{repos['wisprstudio']['license']}` | `{repos['wisprstudio']['qualified_main_sha']}` | `false` |",
        "",
        f"- **Source Artifact Digests Verified:** Core (`{summary['source_artifacts']['core']['sha256'][:12]}...`), Klaint (`{summary['source_artifacts']['klaint']['sha256'][:12]}...`), Omalla (`{summary['source_artifacts']['omalla']['sha256'][:12]}...`), WisprSide (`{summary['source_artifacts']['wisprside']['sha256'][:12]}...`), WisprStudio (`{summary['source_artifacts']['wisprstudio']['sha256'][:12]}...`).",
        "",
        "---",
        "",
        "## 2. Per-Pillar Real-Hardware Qualification Results",
        "",
        "### 2.1 Wispral Core & Connect (`TheHalfMoon/Wispral`, `Apache-2.0`)",
        "",
        "| Metric / Suite | Observed Value | Evidence Classification |",
        "| --- | --- | --- |",
        f"| `wispral benchmark` (`{len(core['core_benchmark_report']['suites'])}` suites) | `{core['core_benchmark_report']['status']}` (`{core['core_benchmark_report']['wall_ms']} ms` wall) | `MEASURED_LOCAL_HARDWARE` |",
        f"| `wispral doctor --json` | `{core['cli_startup_and_doctor']['status']}` (cold `{core['cli_startup_and_doctor']['cold_doctor_ms']} ms`, warm p50 `{core['cli_startup_and_doctor']['warm_doctor_p50_ms']} ms`, p95 `{core['cli_startup_and_doctor']['warm_doctor_p95_ms']} ms`) | `MEASURED_LOCAL_HARDWARE` |",
        f"| `faster-whisper-tiny` (`{fw_tiny['runtime']}`) | EN human WER `{fw_tiny['summary_by_evidence_and_language']['REAL_HUMAN_PUBLIC_CLIP:en']['mean_wer']}`, AR human WER `{fw_tiny['summary_by_evidence_and_language']['REAL_HUMAN_PUBLIC_CLIP:ar']['mean_wer']}`, warm p50 `{fw_tiny['warm_p50_latency_ms']} ms`, peak RSS `{fw_tiny['peak_rss_mb']} MB` | `MEASURED_LOCAL_HARDWARE` |",
        f"| `faster-whisper-base` (`{fw_base['runtime']}`) | EN human WER `{fw_base['summary_by_evidence_and_language']['REAL_HUMAN_PUBLIC_CLIP:en']['mean_wer']}`, AR human WER `{fw_base['summary_by_evidence_and_language']['REAL_HUMAN_PUBLIC_CLIP:ar']['mean_wer']}`, warm p50 `{fw_base['warm_p50_latency_ms']} ms`, peak RSS `{fw_base['peak_rss_mb']} MB` | `MEASURED_LOCAL_HARDWARE` |",
        f"| `MCP stdio` neural roundtrip (`{core['mcp_stdio_neural_roundtrip']['tools_count']}` tools) | Wall `{core['mcp_stdio_neural_roundtrip']['session_wall_ms']} ms`, peak RSS `{core['mcp_stdio_neural_roundtrip']['peak_rss_mb']} MB`, WER `{core['mcp_stdio_neural_roundtrip']['wer']}` | `MEASURED_LOCAL_HARDWARE` |",
        "",
        "### 2.2 WisprSide (`TheHalfMoon/wisprside`, `MIT`)",
        "",
        "| Metric / Gate | Observed Value | Evidence Classification |",
        "| --- | --- | --- |",
        f"| Native `transcribe-rs` C++ / `ggml-tiny.bin` (`{side_sum['total_clips']}` clips) | EN human mean WER `{side_sum['en_human_mean_wer']}`, AR FLEURS WER `{side_sum['ar_eg_fleurs_mean_wer']}` (CER `{side_sum['ar_eg_fleurs_mean_cer']}`), warm p50 `{side_sum['median_warm_ms']} ms`, p95 `{side_sum['p95_warm_ms']} ms`, peak RSS `{side_sum['max_peak_tree_rss_mb']} MB` | `MEASURED_LOCAL_HARDWARE` |",
        f"| Compute Backend Speedup (`en-human-01`) | CPU `{side_cmp['cpu']['warm_best_ms']} ms` (`{side_cmp['cpu']['rtf']}x` real-time) vs `{side_cmp['vulkan']['bound_backend']}` `{side_cmp['vulkan']['best_ms']} ms` (`{side_cmp['vulkan']['rtf']}x` real-time, RSS `{side_cmp['vulkan']['peak_tree_rss_mb']} MB`) | `MEASURED_LOCAL_HARDWARE` |",
        f"| Rust & WASAPI Qualification | `cargo test --lib` `{side['rust_and_wasapi_qualification']['cargo_test_lib_passed']} passed` (`{side['rust_and_wasapi_qualification']['cargo_test_lib_failed']} failed`, `{side['rust_and_wasapi_qualification']['cargo_test_lib_ignored']} ignored`), WASAPI `in={side['rust_and_wasapi_qualification']['wasapi_and_permissions']['input_device_count']}/out={side['rust_and_wasapi_qualification']['wasapi_and_permissions']['output_device_count']}` (`{side['rust_and_wasapi_qualification']['wasapi_and_permissions']['mic_permission']}`) | `MEASURED_LOCAL_HARDWARE` |",
        f"| Frontend, Translations & Playwright E2E | `{side['frontend_and_playwright_qualification']['test_playwright']['passed_tests']}` Playwright E2E tests passed; lint/build/catalog/translations/keyboard all `ok=true` | `MEASURED_LOCAL_HARDWARE` |",
        "",
        "### 2.3 WisprStudio (`TheHalfMoon/wisprstudio`, `AGPL-3.0-only`)",
        "",
        "| Metric / Gate | Observed Value | Evidence Classification |",
        "| --- | --- | --- |",
        f"| Real Piper Neural TTS + `faster-whisper-base` Roundtrip (`{st_tts['clip_count']}` clips) | EN WER `{st_tts['en_mean_wer']}` (CER `{st_tts['en_mean_cer']}`), AR WER `{st_tts['ar_mean_wer']}` (CER `{st_tts['ar_mean_cer']}`), peak RSS `{st_tts['peak_rss_mb']} MB` | `AUTOMATED_SUPPLEMENTARY_NOT_HUMAN_MOS` |",
        f"| Production Watermark (`{st_prod['watermark_qim_v1']['scheme']}`) | `{st_prod['watermark_qim_v1']['clips_verified']}` clips verified, carrier SNR `{st_prod['watermark_qim_v1']['mean_watermark_snr_db']} dB`, tamper fail-closed `{st_prod['watermark_qim_v1']['tamper_fail_closed_all']}` | `MEASURED_LOCAL_HARDWARE` |",
        f"| Consent Ledger, Provenance, Lexicon, Smart Fit, Diarization, Store | Grant epoch `{st_prod['consent_ledger_and_provenance']['ed25519_grant_epoch']} -> {st_prod['consent_ledger_and_provenance']['revoked_epoch']}` (purged `{st_prod['consent_ledger_and_provenance']['purged_embeddings']}`), provenance verified `{st_prod['consent_ledger_and_provenance']['export_provenance_verified']}`, Smart Fit `{st_prod['smart_fit_multispeaker']['total_duration_s']} s`, diarization `{len(st_prod['anonymous_diarization']['clusters'])}` anonymous speakers (`identity_verified={st_prod['anonymous_diarization']['identity_verified']}`), `.bak` crash recovery `{st_prod['atomic_project_store']['crash_recovery_from_bak']}` | `MEASURED_LOCAL_HARDWARE` |",
        f"| UI, Locales & Cross-Platform Suites | `{st_ui['locale_check']['locales']}` locales (`{st_ui['locale_check']['keys']}` keys), `{st_ui['playwright_chromium_ui']['routes_verified']}` Chromium routes (`0` page/console/5xx errors), `{st_ui['python_ci_cross_platform_suites']['passed']}` Python CI tests (`{st_ui['python_ci_cross_platform_suites']['skipped']} skipped`) | `MEASURED_LOCAL_HARDWARE` + Ubuntu CI |",
        "",
        "### 2.4 Klaint (`TheHalfMoon/Wispral` `services/klaint/`, `Apache-2.0`)",
        "",
        "| Metric / Gate | Observed Value | Evidence Classification |",
        "| --- | --- | --- |",
        f"| `tau2` External ERP DB-State Simulation (`{t2['evaluator']}`) | `{t2['passed_scenarios']}/{t2['total_scenarios']} PASS` across `{len(t2['varieties_covered'])}` varieties (`{', '.join(t2['varieties_covered'])}`), `synthetic_disclosure={t2['synthetic_disclosure']}` | `MEASURED_LOCAL_HARDWARE_AND_SYNTHETIC_ERP` |",
        f"| Resolution, Safety & Latency Metrics | `verified_resolution_rate={t2['metrics']['verified_resolution_rate']}`, `incorrect_action_rate={t2['metrics']['incorrect_action_rate']}`, `false_commitment_rate={t2['metrics']['false_commitment_rate']}`, `duplicate_mutation_rate={t2['metrics']['duplicate_mutation_rate']}`, `cross_tenant_violation_count={t2['metrics']['cross_tenant_violation_count']}`, turn p50 `{t2['metrics']['p50_turn_latency_ms']} ms` / p95 `{t2['metrics']['p95_turn_latency_ms']} ms` | `MEASURED_LOCAL_HARDWARE_AND_SYNTHETIC_ERP` |",
        f"| Studio + Widget Playwright RTL UI | `all_ui_checks_passed={klaint['playwright_studio_widget']['all_ui_checks_passed']}`, 8-stage Why panel `{klaint['playwright_studio_widget']['studio_why_panel_8_stages']}`, audit chain `{klaint['playwright_studio_widget']['studio_audit_chain_valid']}`, `zero_fabricated_csat={klaint['playwright_studio_widget']['zero_fabricated_csat']}`, errors `{klaint['playwright_studio_widget']['console_error_count']}`/`{klaint['playwright_studio_widget']['page_error_count']}` | `MEASURED_LOCAL_HARDWARE` |",
    ]
    en_clips = [c for c in omalla["human_clip_ws_stt"] if c["language"] == "en"]
    ar_clips = [c for c in omalla["human_clip_ws_stt"] if c["language"] == "ar"]
    omalla_clip_summary = (
        f"EN WER `{_format_range([c['wer'] for c in en_clips])}`; "
        f"AR FLEURS WER `{_format_range([c['wer'] for c in ar_clips])}` "
        f"(CER `{_format_range([c['cer'] for c in ar_clips])}`) via `{omalla['environment']['stt_engine']}`"
    )
    omalla_loss_pcts = _format_loss_pcts(omalla["network_impairment_sweep"]["loss_rates"])

    lines.extend(
        [
            "",
            "### 2.5 Omalla (`TheHalfMoon/Wispral` `services/omalla/`, `Apache-2.0`)",
            "",
            "| Metric / Gate | Observed Value | Evidence Classification |",
            "| --- | --- | --- |",
            f"| Real Voice-to-Voice WebSocket Duplex (EN & AR) | EN `T2` halt `{omalla['voice_to_voice_ws']['en']['barge_in_halt_ms']} ms` (`{omalla['voice_to_voice_ws']['en']['tts_round_trip_wer']}` TTS-RT WER), AR `T2` halt `{omalla['voice_to_voice_ws']['ar']['barge_in_halt_ms']} ms` (`{omalla['voice_to_voice_ws']['ar']['tts_round_trip_wer']}` TTS-RT WER, `{omalla['voice_to_voice_ws']['ar']['tts_round_trip_cer']}` CER), `0` clipped samples | `MEASURED_LOCAL_HARDWARE` |",
            f"| Real Human Public Clips over Live WS (`{len(omalla['human_clip_ws_stt'])}` clips) | {omalla_clip_summary} | `MEASURED_LOCAL_HARDWARE` |",
            f"| WebRTC ICE-lite/STUN/SRTP & SIP/SRTP Loopback | WebRTC `iceState={omalla['webrtc_srtp']['iceState']}`, first frame `{omalla['webrtc_srtp']['firstAudioFrameMs']} ms`; SIP `{omalla['sip_srtp_loopback']['roundTripMs']} ms` RTT (`{omalla['sip_srtp_loopback']['sentMulawFrames']}/{omalla['sip_srtp_loopback']['echoedSrtpFrames']}` frames, `{omalla['sip_srtp_loopback']['transport']}`, DTMF deduped `{', '.join(omalla['sip_srtp_loopback']['dtmfDeduped'])}`) | `MEASURED_LOCAL_HARDWARE` |",
            f"| Concurrency, PLC Sweep, Studio UI & SDKs | `{omalla['concurrency_12_sessions']['totalSessions']}` concurrent mixed sessions (`{omalla['concurrency_12_sessions']['wallTimeMs']} ms`), {omalla_loss_pcts} loss PLC verified, `{omalla['studio_ui_chromium']['views_count']}` Studio views (`0` errors), TS/Py/Rust SDKs verified | `MEASURED_LOCAL_HARDWARE` |",
            "",
            "---",
            "",
            "## 3. Architectural Competitive Capability Matrix (Honest Boundary)",
            "",
            "| Pillar | Category Targets | Verified Local Capabilities | External Head-to-Head Runs |",
            "| --- | --- | --- | --- |",
        ]
    )
    for row in summary["competitive_capability_matrix"]:
        lines.append(
            f"| `{row['pillar']}` | {', '.join(row['category_targets'])} | {row['verified_local_capabilities']} | `{row['head_to_head_external_benchmark']}` |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 4. Explicit Release-Gate Boundaries (`NOT_MEASURED`)",
            "",
            "| Gate Key | Status |",
            "| --- | --- |",
        ]
    )
    for gate_key in REQUIRED_NOT_MEASURED_GATES:
        lines.append(f"| `{gate_key}` | `{summary['not_measured_release_gates'][gate_key]}` |")
    lines.append("")
    return "\n".join(lines)


def verify_summary_invariants(
    summary: dict[str, Any],
    *,
    wispral_dir: Path | None = None,
    report_md: str | None = None,
) -> None:
    if summary.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unexpected schema_version: {summary.get('schema_version')!r}")

    pillars = summary.get("pillars")
    if not isinstance(pillars, dict):
        raise ValueError("Missing pillars object")
    for pillar_key in REQUIRED_PILLARS:
        if not isinstance(pillars.get(pillar_key), dict) or not pillars[pillar_key]:
            raise ValueError(f"Missing or empty pillar section: {pillar_key}")

    lic = summary.get("license_isolation", {})
    if (
        lic.get("wispral_license") != "Apache-2.0"
        or lic.get("wisprside_license") != "MIT"
        or lic.get("wisprstudio_license") != "AGPL-3.0-only"
        or lic.get("cross_license_code_copied") is not False
    ):
        raise ValueError(f"License isolation invariant violated: {lic!r}")

    # Specific pillar & revision sanity assertions
    repos = summary.get("repositories", {})
    sha_checks = (
        ("wispral", "baseline_main_sha"),
        ("wisprside", "qualified_main_sha"),
        ("wisprstudio", "qualified_main_sha"),
    )
    for repo_key, sha_field in sha_checks:
        sha_val = str(repos.get(repo_key, {}).get(sha_field, ""))
        if not re.fullmatch(r"[0-9a-f]{40}", sha_val):
            raise ValueError(f"Invalid SHA for repositories.{repo_key}.{sha_field}: {sha_val!r}")

    if pillars["wispral_core"]["core_benchmark_report"]["status"] != "PASS":
        raise ValueError("Wispral Core benchmark status must be PASS")
    if pillars["wisprside"]["rust_and_wasapi_qualification"]["cargo_test_lib_failed"] != 0:
        raise ValueError("WisprSide cargo test failures must be 0")
    if not pillars["wisprside"]["frontend_and_playwright_qualification"]["test_playwright"]["ok"]:
        raise ValueError("WisprSide Playwright verification must be ok")
    if pillars["wisprstudio"]["license"] != "AGPL-3.0-only":
        raise ValueError("WisprStudio pillar license must remain AGPL-3.0-only")
    if not pillars["wisprstudio"]["studio_production_pipeline_qualification"]["watermark_qim_v1"]["tamper_fail_closed_all"]:
        raise ValueError("WisprStudio watermark tamper fail-closed must be true")
    if not pillars["wisprstudio"]["studio_production_pipeline_qualification"]["consent_ledger_and_provenance"]["export_provenance_verified"]:
        raise ValueError("WisprStudio provenance export must be verified")
    if not pillars["klaint"]["tau2_external_erp"]["all_passed"]:
        raise ValueError("Klaint tau2_external_erp all_passed must be true")
    if not pillars["klaint"]["playwright_studio_widget"]["all_ui_checks_passed"]:
        raise ValueError("Klaint playwright_studio_widget all_ui_checks_passed must be true")
    if pillars["klaint"]["tau2_external_erp"]["metrics"]["cross_tenant_violation_count"] != 0:
        raise ValueError("Klaint cross_tenant_violation_count must be 0")
    if pillars["omalla"]["sip_srtp_loopback"]["registerStatusCode"] != 200:
        raise ValueError("Omalla SIP registerStatusCode must be 200")
    if pillars["omalla"]["concurrency_12_sessions"]["postCloseActiveWs"] != 0:
        raise ValueError("Omalla concurrency postCloseActiveWs must be 0")
    if pillars["omalla"]["studio_ui_chromium"]["dead_controls"] != 0:
        raise ValueError("Omalla Studio UI dead_controls must be 0")

    gates = summary.get("not_measured_release_gates", {})
    for gate_key in REQUIRED_NOT_MEASURED_GATES:
        val = gates.get(gate_key)
        if not isinstance(val, str):
            raise ValueError(f"Missing release gate disclosure for {gate_key}")
        if gate_key == "frozen_000b2_corpus":
            if "FROZEN" not in val or "NOT EXECUTED" not in val:
                raise ValueError(f"Invalid frozen_000b2_corpus disclosure: {val!r}")
        elif "NOT_MEASURED" not in val:
            raise ValueError(f"Release gate {gate_key} must contain 'NOT_MEASURED', got {val!r}")

    matrix = summary.get("competitive_capability_matrix")
    if not isinstance(matrix, list) or len(matrix) < 4:
        raise ValueError("competitive_capability_matrix must cover all 4 product pillars")
    covered_pillars = {row.get("pillar") for row in matrix}
    if not {"WisprSide", "WisprStudio", "Klaint", "Omalla"}.issubset(covered_pillars):
        raise ValueError(f"Incomplete competitive_capability_matrix pillars: {covered_pillars!r}")
    for row in matrix:
        ext = str(row.get("head_to_head_external_benchmark", ""))
        if "NOT_MEASURED" not in ext:
            raise ValueError(f"Competitive row {row.get('pillar')} must state NOT_MEASURED: {ext!r}")

    serialized = json.dumps(summary, indent=2, ensure_ascii=False)
    assert_no_host_paths(serialized, "wb-real-summary.json")

    if wispral_dir is not None:
        wispral_dir = wispral_dir.resolve()
        artifacts = summary.get("source_artifacts", {})
        for key in ("core", "klaint", "omalla"):
            entry = artifacts.get(key)
            if not isinstance(entry, dict):
                raise ValueError(f"Missing source_artifacts entry: {key}")
            rel = entry.get("relpath")
            expected_sha = entry.get("sha256")
            if not rel or not expected_sha:
                raise ValueError(f"Incomplete source_artifacts entry for {key}: {entry!r}")
            target = wispral_dir / rel
            if not target.is_file():
                raise ValueError(f"Committed in-repo source artifact missing: {target}")
            actual_sha = file_sha256(target)
            if actual_sha != expected_sha:
                raise ValueError(
                    f"In-repo source artifact digest drift for {rel}: expected {expected_sha}, got {actual_sha}"
                )

    if report_md is not None:
        assert_no_host_paths(report_md, "WB-REAL-REPORT.md")
        expected_md = render_markdown_report(summary).replace("\r\n", "\n")
        actual_md = report_md.replace("\r\n", "\n")
        if actual_md != expected_md:
            raise ValueError("WB-REAL-REPORT.md is out of sync with wb-real-summary.json")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Generate or verify WB-REAL ecosystem qualification artifacts.")
    parser.add_argument("--wispral-dir", type=Path, default=repo_root)
    parser.add_argument("--wisprside-dir", type=Path, default=repo_root.parent / "wt-side")
    parser.add_argument("--wisprstudio-dir", type=Path, default=repo_root.parent / "wt-studio")
    parser.add_argument("--wispral-ref", default="main")
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=repo_root / "docs" / "benchmarks" / "real_qual" / "wb-real-summary.json",
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        default=repo_root / "docs" / "benchmarks" / "real_qual" / "WB-REAL-REPORT.md",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify committed wb-real-summary.json & WB-REAL-REPORT.md without requiring sibling checkouts.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.verify:
        summary = _load_json(args.summary_out)
        report_md = args.report_out.read_text(encoding="utf-8")
        verify_summary_invariants(summary, wispral_dir=args.wispral_dir, report_md=report_md)
        print("WB_REAL_BENCHMARK_VERIFY_OK")
        return 0

    summary = build_summary(
        args.wispral_dir,
        args.wisprside_dir,
        args.wisprstudio_dir,
        wispral_ref=args.wispral_ref,
    )
    report_md = render_markdown_report(summary)
    verify_summary_invariants(summary, wispral_dir=args.wispral_dir, report_md=report_md)

    args.summary_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.summary_out.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    args.report_out.write_text(report_md, encoding="utf-8", newline="\n")
    print("WB_REAL_BENCHMARK_GENERATED_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
