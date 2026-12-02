#!/usr/bin/env python3
"""Wave 14 — Wispral Arabic Intelligence & Adaptive Speech Engine Qualification Harness.

Evaluates MIT-licensed CTranslate2 int8 models across:
- Phase A (dev partition only): greedy baseline vs tuned Whisper decoding (beam=5, vad=True, condition_on_previous_text=False)
- Phase B (held_out_test partition, single locked pass): 4 models across FLEURS ar_eg, ClArTTS MSA, Lahgtna Levantine/CS, FLEURS en_us
- Phase C (local_edge_suite, separated from human corpora): entities, numerals, dialects, noise, silence hallucinations, short/long latency
- Phase D: compiled Rust `wispral.exe benchmark` (6 suites incl. WB-AR-INTELLIGENCE) & upgraded `wispral transcribe` CLI

License: Apache-2.0 (TheHalfMoon/Wispral).
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from faster_whisper import WhisperModel


FORBIDDEN_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    [
        ("windows_drive_path", re.compile(r"[A-Za-z]:\\")),
        ("windows_drive_fwd_path", re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z]:/(?!/)")),
        ("windows_users_dir", re.compile(r"(?i)\\users\\")),
        ("macos_users_dir", re.compile(r"/Users/")),
        ("linux_home_dir", re.compile(r"/home/")),
        ("workspace_root_name", re.compile(r"(?i)wispral" + r"[-_]master")),
    ]
    + (
        [("operator_home_name", re.compile(rf"(?i)(?:\\|/|\b){re.escape(Path.home().name.strip())}\b"))]
        if len(Path.home().name.strip()) >= 3
        and Path.home().name.strip().lower() not in {"runner", "root", "user", "admin", "default", "ubuntu"}
        else []
    )
)

DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED\u0640\u2068\u2069]")
TATWEEL_BIDI_RE = re.compile(r"[\u0640\u2068\u2069]")

ARABIC_FOLD_TRANS = str.maketrans(
    {
        "\u0622": "\u0627",  # آ -> ا
        "\u0623": "\u0627",  # أ -> ا
        "\u0625": "\u0627",  # إ -> ا
        "\u0671": "\u0627",  # ٱ -> ا
        "\u0629": "\u0647",  # ة -> ه
        "\u0649": "\u064A",  # ى -> ي
        "\u0624": "\u0648",  # ؤ -> و
        "\u0626": "\u064A",  # ئ -> ي
        "\u0660": "0",
        "\u0661": "1",
        "\u0662": "2",
        "\u0663": "3",
        "\u0664": "4",
        "\u0665": "5",
        "\u0666": "6",
        "\u0667": "7",
        "\u0668": "8",
        "\u0669": "9",
        "\u06F0": "0",
        "\u06F1": "1",
        "\u06F2": "2",
        "\u06F3": "3",
        "\u06F4": "4",
        "\u06F5": "5",
        "\u06F6": "6",
        "\u06F7": "7",
        "\u06F8": "8",
        "\u06F9": "9",
    }
)


def assert_no_host_paths(text: str, label: str) -> None:
    for rule_name, pattern in FORBIDDEN_HOST_PATH_PATTERNS:
        m = pattern.search(text)
        if m is not None:
            raise ValueError(f"{label} contains forbidden host pattern ({rule_name}): {m.group(0)!r}")


def _tokenize_alnum(s: str, *, keep_diacritics: bool) -> str:
    s = unicodedata.normalize("NFC", s)
    s = TATWEEL_BIDI_RE.sub("", s)
    if not keep_diacritics:
        s = DIACRITICS_RE.sub("", s)
    out: list[str] = []
    prev_space = True
    for ch in s:
        if ch.isalnum() or (keep_diacritics and 0x064B <= ord(ch) <= 0x06ED):
            out.append(ch.lower())
            prev_space = False
        elif not prev_space:
            out.append(" ")
            prev_space = True
    return "".join(out).strip()


def normalize_surface(s: str, mode: str) -> str:
    if mode == "raw":
        return _tokenize_alnum(s, keep_diacritics=True)
    if mode == "strip_diacritics":
        return _tokenize_alnum(s, keep_diacritics=False)
    if mode == "normalized":
        clean = _tokenize_alnum(s, keep_diacritics=False)
        return clean.translate(ARABIC_FOLD_TRANS)
    raise ValueError(f"Unknown mode: {mode}")


def levenshtein(a: list[Any], b: list[Any]) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, start=1):
            curr[j] = min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + (0 if ca == cb else 1))
        prev = curr
    return prev[-1]


def compute_dual_metrics(reference: str, hypothesis: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for mode in ("raw", "strip_diacritics", "normalized"):
        rs = normalize_surface(reference, mode)
        hs = normalize_surface(hypothesis, mode)
        rw = rs.split()
        hw = hs.split()
        rc = list(rs.replace(" ", ""))
        hc = list(hs.replace(" ", ""))
        wer = (levenshtein(rw, hw) / len(rw)) if rw else (0.0 if not hw else 1.0)
        cer = (levenshtein(rc, hc) / len(rc)) if rc else (0.0 if not hc else 1.0)
        out[f"{mode}_wer"] = round(wer, 4)
        out[f"{mode}_cer"] = round(cer, 4)
    return out


def has_repetition_loop(text: str) -> bool:
    tokens = normalize_surface(text, "normalized").split()
    for n in range(1, 5):
        for i in range(0, max(0, len(tokens) - 3 * n + 1)):
            pat = tokens[i : i + n]
            if tokens[i + n : i + 2 * n] == pat and tokens[i + 2 * n : i + 3 * n] == pat:
                return True
    return False


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, int(len(s) * p))
    return round(s[idx], 2)


def run_cli_with_rss(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> tuple[int, str, str, float, float]:
    import psutil

    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    peak_rss_mb = 0.0
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=merged_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ps = psutil.Process(proc.pid)
    stop = threading.Event()

    def _poll() -> None:
        nonlocal peak_rss_mb
        while not stop.is_set():
            try:
                rss = ps.memory_info().rss
                for ch in ps.children(recursive=True):
                    try:
                        rss += ch.memory_info().rss
                    except psutil.Error:
                        pass
                peak_rss_mb = max(peak_rss_mb, rss / (1024.0 * 1024.0))
            except psutil.Error:
                pass
            time.sleep(0.03)

    t = threading.Thread(target=_poll, daemon=True)
    t.start()
    out_b, err_b = proc.communicate()
    stop.set()
    t.join(timeout=1.0)
    wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return (
        proc.returncode,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
        wall_ms,
        round(peak_rss_mb, 2),
    )


def _load_wav_16k_mono(wav_path: Path) -> Any:
    import wave
    import numpy as np

    with wave.open(str(wav_path), "rb") as wf:
        sr, ch, sw = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise RuntimeError(f"unsupported WAV sample width: {sw}")
    audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1 and len(audio) > 0:
        audio = audio.reshape(-1, ch).mean(axis=1)
    if sr != 16000 and len(audio) > 0:
        n_out = max(1, int(round(len(audio) * 16000.0 / sr)))
        audio = np.interp(
            np.linspace(0, len(audio) - 1, n_out, dtype=np.float32),
            np.arange(len(audio), dtype=np.float32),
            audio,
        ).astype(np.float32)
    return audio


def _transcribe_one(model: WhisperModel, wav_path: Path, lang: str, decode_cfg: dict[str, Any]) -> tuple[str, float]:
    audio = _load_wav_16k_mono(wav_path)
    t0 = time.perf_counter()
    kwargs: dict[str, Any] = {
        "language": lang,
        "beam_size": int(decode_cfg["beam_size"]),
        "vad_filter": bool(decode_cfg["vad_filter"]),
        "condition_on_previous_text": bool(decode_cfg["condition_on_previous_text"]),
        "no_speech_threshold": float(decode_cfg["no_speech_threshold"]),
        "word_timestamps": False,
    }
    if decode_cfg.get("initial_prompt"):
        kwargs["initial_prompt"] = decode_cfg["initial_prompt"]
    segments, _ = model.transcribe(audio, **kwargs)
    text = " ".join(s.text.strip() for s in segments if s.text.strip()).strip()
    return text, round((time.perf_counter() - t0) * 1000.0, 2)


def evaluate_model_multi_partitions(
    model_name: str,
    model_dir: Path,
    eval_dir: Path,
    partition_entries: dict[str, list[dict[str, Any]]],
    decode_cfg: dict[str, Any],
    *,
    cpu_threads: int = 4,
) -> dict[str, dict[str, Any]]:
    import psutil
    from faster_whisper import WhisperModel

    proc = psutil.Process(os.getpid())
    rss_before_mb = round(proc.memory_info().rss / (1024.0 * 1024.0), 2)

    print(f"[W14-WORKER] Loading {model_name} (cpu int8, threads={cpu_threads})...", flush=True)
    t_load = time.perf_counter()
    model = WhisperModel(
        str(model_dir),
        device="cpu",
        compute_type="int8",
        cpu_threads=cpu_threads,
        num_workers=1,
        local_files_only=True,
    )
    load_ms = round((time.perf_counter() - t_load) * 1000.0, 2)
    rss_after_load_mb = round(proc.memory_info().rss / (1024.0 * 1024.0), 2)
    print(f"[W14-WORKER] Loaded {model_name} in {load_ms:.0f} ms (RSS={rss_after_load_mb:.1f} MB)", flush=True)

    # Warm-up 1 short call from first non-empty partition to initialize allocator/caches
    for entries in partition_entries.values():
        if entries:
            _ = _transcribe_one(model, eval_dir / entries[0]["relpath"], entries[0]["language"], decode_cfg)
            break

    model_bin = model_dir / "model.bin"
    model_size_mb = round(model_bin.stat().st_size / (1024.0 * 1024.0), 2)

    partition_outputs: dict[str, dict[str, Any]] = {}
    for part_name, entries in partition_entries.items():
        part_peak_rss_mb = max(rss_after_load_mb, round(proc.memory_info().rss / (1024.0 * 1024.0), 2))
        clip_results: list[dict[str, Any]] = []
        proc.cpu_percent(interval=None)
        total = len(entries)
        for idx, item in enumerate(entries, start=1):
            wav_path = eval_dir / item["relpath"]
            hyp, lat_ms = _transcribe_one(model, wav_path, item["language"], decode_cfg)
            part_peak_rss_mb = max(part_peak_rss_mb, round(proc.memory_info().rss / (1024.0 * 1024.0), 2))
            dual = compute_dual_metrics(item["reference_text"], hyp)
            dur_s = max(float(item["duration_s"]), 0.001)
            rtf = round((lat_ms / 1000.0) / dur_s, 4)

            ent_list = item.get("expected_entities") or []
            num_list = item.get("expected_numerals") or []
            hyp_norm = normalize_surface(hyp, "normalized")
            ent_hits = sum(1 for e in ent_list if normalize_surface(e, "normalized") in hyp_norm)
            num_hits = sum(1 for n in num_list if normalize_surface(n, "normalized") in hyp_norm)

            clip_results.append(
                {
                    "id": item["id"],
                    "partition": item["partition"],
                    "evidence_class": item["evidence_class"],
                    "dataset": item["dataset"],
                    "language": item["language"],
                    "variety": item["variety"],
                    "duration_s": item["duration_s"],
                    "reference_text": item["reference_text"],
                    "hypothesis": hyp,
                    "latency_ms": lat_ms,
                    "rtf": rtf,
                    **dual,
                    "repetition_loop_detected": has_repetition_loop(hyp),
                    "expected_entities_total": len(ent_list),
                    "expected_entities_matched": ent_hits,
                    "expected_numerals_total": len(num_list),
                    "expected_numerals_matched": num_hits,
                }
            )
            if idx % 10 == 0 or idx == total:
                print(
                    f"[W14-WORKER] {model_name} [{part_name}] {idx}/{total} clips done "
                    f"(last_lat={lat_ms:.0f}ms peak_rss={part_peak_rss_mb:.1f}MB)",
                    flush=True,
                )

        cpu_pct_sample = round(proc.cpu_percent(interval=None), 1)
        partition_outputs[part_name] = {
            "model_id": model_name,
            "runtime": "ctranslate2-cpu-int8",
            "license": "MIT",
            "model_size_mb": model_size_mb,
            "cold_load_ms": load_ms,
            "peak_rss_mb": part_peak_rss_mb,
            "rss_delta_mb": round(max(0.0, part_peak_rss_mb - rss_before_mb), 2),
            "fits_t0_1536mb_lease_cap": part_peak_rss_mb <= 1536.0,
            "cpu_util_pct_sample": cpu_pct_sample,
            "results": clip_results,
        }

    del model
    gc.collect()
    return partition_outputs


def evaluate_model_on_entries(
    model_name: str,
    model_dir: Path,
    eval_dir: Path,
    entries: list[dict[str, Any]],
    decode_cfg: dict[str, Any],
    *,
    cpu_threads: int = 4,
) -> dict[str, Any]:
    return evaluate_model_multi_partitions(
        model_name,
        model_dir,
        eval_dir,
        {"single": entries},
        decode_cfg,
        cpu_threads=cpu_threads,
    )["single"]


def summarize_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"count": 0}
    lats = [r["latency_ms"] for r in rows]
    return {
        "count": len(rows),
        "mean_raw_wer": round(statistics.mean(r["raw_wer"] for r in rows), 4),
        "mean_raw_cer": round(statistics.mean(r["raw_cer"] for r in rows), 4),
        "mean_strip_diacritics_wer": round(statistics.mean(r["strip_diacritics_wer"] for r in rows), 4),
        "mean_strip_diacritics_cer": round(statistics.mean(r["strip_diacritics_cer"] for r in rows), 4),
        "mean_normalized_wer": round(statistics.mean(r["normalized_wer"] for r in rows), 4),
        "mean_normalized_cer": round(statistics.mean(r["normalized_cer"] for r in rows), 4),
        "mean_rtf": round(statistics.mean(r["rtf"] for r in rows), 4),
        "p50_latency_ms": percentile(lats, 0.50),
        "p95_latency_ms": percentile(lats, 0.95),
        "repetition_loop_count": sum(1 for r in rows if r["repetition_loop_detected"]),
    }


def summarize_model_held_out(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ar_rows = [r for r in rows if r["language"] == "ar"]
    en_rows = [r for r in rows if r["language"] == "en"]
    fleurs_ar = [r for r in ar_rows if r["dataset"] == "google/fleurs"]
    clartts_ar = [r for r in ar_rows if r["dataset"] == "MBZUAI/ClArTTS"]
    lahgtna_ar = [r for r in ar_rows if r["dataset"] == "mohammedaly22/lahgtna-levantine-tts"]
    lahgtna_cs = [r for r in lahgtna_ar if "code_switching" in r["variety"]]
    return {
        "arabic_all_human": summarize_bucket(ar_rows),
        "arabic_fleurs_ar_eg": summarize_bucket(fleurs_ar),
        "arabic_clartts_msa": summarize_bucket(clartts_ar),
        "arabic_lahgtna_levantine": summarize_bucket(lahgtna_ar),
        "arabic_lahgtna_code_switching": summarize_bucket(lahgtna_cs),
        "english_fleurs_en_us": summarize_bucket(en_rows),
    }


def summarize_edge_suite(rows: list[dict[str, Any]]) -> dict[str, Any]:
    speech_rows = [r for r in rows if r["evidence_class"] == "LOCAL_NEURAL_TTS_ROUNDTRIP"]
    noisy_rows = [r for r in rows if r["evidence_class"] == "LOCAL_NOISY_FIXTURE"]
    silence_rows = [r for r in rows if r["evidence_class"] == "LOCAL_SILENCE_HALLUCINATION_PROBE"]
    short_rows = [r for r in speech_rows if float(r["duration_s"]) < 2.5]
    long_rows = [r for r in speech_rows if float(r["duration_s"]) > 10.0]

    ent_tot = sum(r["expected_entities_total"] for r in speech_rows)
    ent_hit = sum(r["expected_entities_matched"] for r in speech_rows)
    num_tot = sum(r["expected_numerals_total"] for r in speech_rows)
    num_hit = sum(r["expected_numerals_matched"] for r in speech_rows)
    sil_hall = sum(1 for r in silence_rows if bool(r["hypothesis"].strip()))

    return {
        "speech_clean_edge": summarize_bucket(speech_rows),
        "noisy_20db_10db": summarize_bucket(noisy_rows),
        "short_utterances": summarize_bucket(short_rows),
        "long_utterances": summarize_bucket(long_rows),
        "entity_exact_recall": round(ent_hit / ent_tot, 4) if ent_tot else None,
        "numeral_exact_recall": round(num_hit / num_tot, 4) if num_tot else None,
        "silence_clips_total": len(silence_rows),
        "silence_hallucination_count": sil_hall,
        "silence_hallucination_rate": round(sil_hall / len(silence_rows), 4) if silence_rows else 0.0,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    base = report["preserved_wave8_baselines"]
    lines = [
        "# Wave 14 — Wispral Arabic Intelligence & Adaptive Speech Qualification Report",
        "",
        f"**Generated:** `{report['generated_at_utc']}`",
        f"**Schema:** `{report['schema_version']}`",
        "**Machine-Readable Artifact:** [`docs/benchmarks/real_qual/w14-arabic-intelligence-qualification.json`](./w14-arabic-intelligence-qualification.json)",
        "",
        "> [!IMPORTANT]",
        "> Reported scores strictly separate `raw_wer`/`raw_cer` (full Arabic letter & diacritic fidelity), `strip_diacritics_wer` (optional harakat removed while retaining `أ`/`إ`/`آ`, `ة`/`ه`, `ى`/`ي`), and `normalized_wer` (`FullMatchFold`). `dev` was used exclusively for decode comparison (`Phase A`); `held_out_test` (`Phase B`, 56 `CC-BY-4.0` clips) was evaluated in a single locked pass. Frozen `000B2`/`B2R16` corpora remain untouched.",
        "",
        "## 1. Preserved Wave 8–13 Baselines",
        "",
        f"- Core `faster-whisper-tiny`: AR normalized WER `{base['core_faster_whisper_tiny_ar_wer']}` | EN WER `{base['core_faster_whisper_tiny_en_wer']}`",
        f"- Core `faster-whisper-base`: AR normalized WER `{base['core_faster_whisper_base_ar_wer']}` | EN WER `{base['core_faster_whisper_base_en_wer']}`",
        f"- WisprSide `ggml-tiny.bin`: AR FLEURS WER `{base['wisprside_ggml_tiny_ar_fleurs_wer']}` | EN WER `{base['wisprside_ggml_tiny_en_wer']}`",
        f"- Omalla AR WS human clips (`faster-whisper-tiny`): WER `{base['omalla_ar_ws_wer_range']}`",
        "",
        "## 2. Phase A — Dev Partition Decode Tuning (`30` `CC-BY-4.0` Clips)",
        "",
        "| Model | Decode Config | Dev AR Raw WER | Dev AR Strip-Diac WER | Dev AR Norm WER | Dev EN Norm WER |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in report["phase_a_dev_tuning"]:
        ar_s = item["summary"]["arabic_all_human"]
        en_s = item["summary"]["english_fleurs_en_us"]
        lines.append(
            f"| `{item['model_id']}` | `{item['decode_label']}` | `{ar_s['mean_raw_wer']}` | `{ar_s['mean_strip_diacritics_wer']}` | `{ar_s['mean_normalized_wer']}` | `{en_s['mean_normalized_wer']}` |"
        )

    lines.extend(
        [
            "",
            "## 3. Phase B — Locked Held-Out Test Evaluation (`56` `CC-BY-4.0` Clips, `int8` CPU)",
            "",
            "| Model | Size (MB) | Peak RSS (MB) | T0 1536MB | All AR Raw WER | All AR Strip-Diac WER | All AR Norm WER | FLEURS AR Norm WER | ClArTTS Strip-Diac WER | Lahgtna Lev Norm WER | EN Norm WER | AR p50 (ms) |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for m_id in report["evaluated_models"]:
        entry = report["phase_b_held_out_test"][m_id]
        s = entry["held_out_summary"]
        lines.append(
            f"| `{m_id}` | `{entry['model_size_mb']}` | `{entry['peak_rss_mb']}` | `{entry['fits_t0_1536mb_lease_cap']}` | "
            f"`{s['arabic_all_human']['mean_raw_wer']}` | `{s['arabic_all_human']['mean_strip_diacritics_wer']}` | "
            f"`{s['arabic_all_human']['mean_normalized_wer']}` | `{s['arabic_fleurs_ar_eg']['mean_normalized_wer']}` | "
            f"`{s['arabic_clartts_msa']['mean_strip_diacritics_wer']}` | `{s['arabic_lahgtna_levantine']['mean_normalized_wer']}` | "
            f"`{s['english_fleurs_en_us']['mean_normalized_wer']}` | `{s['arabic_all_human']['p50_latency_ms']}` |"
        )

    lines.extend(
        [
            "",
            "## 4. Phase C — Local Edge Suite (`20` Synthetic Entity, Numeral, Dialect, Noise & Silence Clips)",
            "",
            "| Model | Clean Edge AR/EN Norm WER | Noisy (20/10 dB) Norm WER | Entity Recall | Numeral Recall | Silence Hallucinations | Short Utterance p50 (ms) | Loop Count |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for m_id in report["evaluated_models"]:
        ed = report["phase_c_local_edge_suite"][m_id]["summary"]
        lines.append(
            f"| `{m_id}` | `{ed['speech_clean_edge']['mean_normalized_wer']}` | `{ed['noisy_20db_10db']['mean_normalized_wer']}` | "
            f"`{ed['entity_exact_recall']}` | `{ed['numeral_exact_recall']}` | `{ed['silence_hallucination_count']}/{ed['silence_clips_total']}` | "
            f"`{ed['short_utterances']['p50_latency_ms']}` | `{ed['speech_clean_edge']['repetition_loop_count'] + ed['noisy_20db_10db']['repetition_loop_count']}` |"
        )

    cli = report["phase_d_rust_cli_verification"]
    lines.extend(
        [
            "",
            "## 5. Phase D — Core Rust CLI & Engineering Targets Assessment",
            "",
            f"- **`wispral.exe benchmark`:** `status={cli['benchmark_status']}` (`{cli['benchmark_suites_passed']}/{cli['benchmark_suites_total']}` suites including `WB-AR-INTELLIGENCE`)",
            f"- **`wispral.exe transcribe` (`{cli['ar_cli_model']}` + `--beam-size 5 --vocab`):** AR FLEURS clip normalized WER `{cli['ar_cli_normalized_wer']}` (`raw={cli['ar_cli_raw_wer']}`), wall `{cli['ar_cli_wall_ms']} ms`, peak RSS `{cli['ar_cli_peak_rss_mb']} MB`",
            "",
            "| Engineering Target (§5) | Threshold | Measured Best Model (`held_out_test` / `edge`) | Attainment Status |",
            "| --- | --- | --- | --- |",
        ]
    )
    for tgt in report["engineering_targets_assessment"]:
        lines.append(
            f"| `{tgt['target']}` | `{tgt['threshold']}` | `{tgt['measured']}` | `{tgt['status']}` |"
        )
    lines.append("")
    return "\n".join(lines)


def verify_w14_artifacts(summary: dict[str, Any], report_md: str) -> None:
    if summary.get("schema_version") != "wispral.w14_arabic_qualification.v1":
        raise ValueError("Invalid Wave 14 schema_version")
    assert_no_host_paths(json.dumps(summary, ensure_ascii=False), "w14-arabic-intelligence-qualification.json")
    assert_no_host_paths(report_md, "W14-ARABIC-INTELLIGENCE-REPORT.md")
    base = summary.get("preserved_wave8_baselines", {})
    if base.get("core_faster_whisper_tiny_ar_wer") != 0.6118 or base.get("core_faster_whisper_base_ar_wer") != 0.3889:
        raise ValueError("Preserved Wave 8 baselines drifted")
    cli = summary.get("phase_d_rust_cli_verification", {})
    if (
        cli.get("benchmark_status") != "PASS"
        or cli.get("benchmark_suites_total", 0) < 6
        or cli.get("benchmark_suites_passed", 0) != cli.get("benchmark_suites_total", 0)
    ):
        raise ValueError("Rust wispral benchmark suites >= 6 did not all PASS")
    not_meas = summary.get("not_measured_or_external", {})
    if "FROZEN" not in str(not_meas.get("frozen_000b2_corpus", "")):
        raise ValueError("frozen_000b2_corpus invariant missing or altered")
    for tgt in summary.get("engineering_targets_assessment", []):
        if tgt.get("status") == "ACHIEVED_ON_SMALL_CPU":
            raise ValueError("Legacy inaccurate ACHIEVED_ON_SMALL_CPU status is forbidden")
    if report_md.replace("\r\n", "\n") != render_markdown_report(summary).replace("\r\n", "\n"):
        raise ValueError("W14-ARABIC-INTELLIGENCE-REPORT.md drifted from summary JSON")


def _run_worker_job(job_path: Path) -> None:
    job = json.loads(job_path.read_text(encoding="utf-8"))
    parts = evaluate_model_multi_partitions(
        job["model_name"],
        Path(job["model_dir"]),
        Path(job["eval_dir"]),
        job["partition_entries"],
        job["decode_cfg"],
        cpu_threads=int(job.get("cpu_threads", 4)),
    )
    out_path = Path(job["out_path"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp")
    payload = {
        "unit_key": job["unit_key"],
        "model_name": job["model_name"],
        "cpu_threads": int(job.get("cpu_threads", 4)),
        "decode_cfg": job["decode_cfg"],
        "partitions": parts,
    }
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    tmp_path.replace(out_path)
    print(f"[W14-WORKER] Completed unit {job['unit_key']} -> wrote result cleanly.", flush=True)


def _run_isolated_unit(
    python_exe: Path,
    cache_root: Path,
    unit_key: str,
    model_name: str,
    model_dir: Path,
    eval_dir: Path,
    partition_entries: dict[str, list[dict[str, Any]]],
    decode_cfg: dict[str, Any],
    *,
    cpu_threads: int,
    use_cache: bool,
) -> dict[str, dict[str, Any]]:
    out_path = cache_root / f"{unit_key}.json"
    if use_cache and out_path.is_file():
        try:
            cached = json.loads(out_path.read_text(encoding="utf-8"))
            if (
                cached.get("unit_key") == unit_key
                and cached.get("model_name") == model_name
                and cached.get("decode_cfg") == decode_cfg
                and int(cached.get("cpu_threads", 0)) == cpu_threads
                and all(k in cached.get("partitions", {}) for k in partition_entries)
            ):
                print(f"[CACHE HIT] {unit_key}", flush=True)
                return cached["partitions"]
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass

    job_path = cache_root / f"{unit_key}.job.json"
    job = {
        "unit_key": unit_key,
        "model_name": model_name,
        "model_dir": str(model_dir),
        "eval_dir": str(eval_dir),
        "partition_entries": partition_entries,
        "decode_cfg": decode_cfg,
        "cpu_threads": cpu_threads,
        "out_path": str(out_path),
    }
    job_path.write_text(json.dumps(job, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    print(f"[W14] Launching isolated worker unit {unit_key} ({model_name})...", flush=True)
    subprocess.run(
        [str(python_exe), "-u", str(Path(__file__).resolve()), "--worker-job-json", str(job_path)],
        check=True,
    )
    completed = json.loads(out_path.read_text(encoding="utf-8"))
    return completed["partitions"]


def run_qualification(
    wispral_dir: Path,
    models_dir: Path,
    python_exe: Path,
    *,
    cache_dir: Path | None = None,
    cpu_threads: int = 4,
) -> tuple[dict[str, Any], str]:
    wispral_dir = wispral_dir.resolve()
    models_dir = models_dir.resolve()
    eval_dir = models_dir / "fixtures" / "w14_arabic_eval"
    manifest = json.loads((eval_dir / "manifest.json").read_text(encoding="utf-8"))
    entries = manifest["entries"]

    dev_entries = [e for e in entries if e["partition"] == "dev"]
    test_entries = [e for e in entries if e["partition"] == "held_out_test"]
    edge_entries = [e for e in entries if e["partition"] == "local_edge_suite"]

    greedy_cfg = {
        "beam_size": 1,
        "vad_filter": False,
        "condition_on_previous_text": True,
        "no_speech_threshold": 0.6,
        "initial_prompt": None,
    }
    tuned_cfg = {
        "beam_size": 5,
        "vad_filter": True,
        "condition_on_previous_text": False,
        "no_speech_threshold": 0.6,
        "initial_prompt": None,
    }
    locked_decode_cfg = tuned_cfg

    model_specs = (
        "faster-whisper-tiny",
        "faster-whisper-base",
        "faster-whisper-small",
        "faster-whisper-large-v3-turbo",
    )

    use_cache = cache_dir is not None
    cache_root = cache_dir.resolve() if cache_dir is not None else Path(tempfile.mkdtemp(prefix="wispral_w14_"))
    if use_cache:
        cache_root.mkdir(parents=True, exist_ok=True)

    dev_runs = []
    held_out_results: dict[str, Any] = {}
    edge_results: dict[str, Any] = {}
    try:
        # Phase A: dev tuning comparison on faster-whisper-small (isolated subprocesses)
        for label, unit_key, cfg in (
            ("greedy_default", "dev_small_greedy", greedy_cfg),
            ("tuned_beam5_vad", "dev_small_tuned", tuned_cfg),
        ):
            parts = _run_isolated_unit(
                python_exe,
                cache_root,
                unit_key,
                "faster-whisper-small",
                models_dir / "faster-whisper-small",
                eval_dir,
                {"dev": dev_entries},
                cfg,
                cpu_threads=cpu_threads,
                use_cache=use_cache,
            )
            res = parts["dev"]
            dev_runs.append(
                {
                    "model_id": "faster-whisper-small",
                    "decode_label": label,
                    "decode_config": cfg,
                    "cold_load_ms": res["cold_load_ms"],
                    "peak_rss_mb": res["peak_rss_mb"],
                    "summary": summarize_model_held_out(res["results"]),
                }
            )

        # Phases B & C: 1 isolated worker + 1 model load per model across held_out_test & local_edge_suite
        unit_keys = {
            "faster-whisper-tiny": "eval_tiny",
            "faster-whisper-base": "eval_base",
            "faster-whisper-small": "eval_small",
            "faster-whisper-large-v3-turbo": "eval_large_v3_turbo",
        }
        for m_id in model_specs:
            m_dir = models_dir / m_id
            parts = _run_isolated_unit(
                python_exe,
                cache_root,
                unit_keys[m_id],
                m_id,
                m_dir,
                eval_dir,
                {"held_out_test": test_entries, "local_edge_suite": edge_entries},
                locked_decode_cfg,
                cpu_threads=cpu_threads,
                use_cache=use_cache,
            )
            test_eval = parts["held_out_test"]
            edge_eval = parts["local_edge_suite"]
            held_out_results[m_id] = {
                **{k: v for k, v in test_eval.items() if k != "results"},
                "held_out_summary": summarize_model_held_out(test_eval["results"]),
                "utterances": test_eval["results"],
            }
            edge_results[m_id] = {
                "cold_load_ms": edge_eval["cold_load_ms"],
                "peak_rss_mb": edge_eval["peak_rss_mb"],
                "summary": summarize_edge_suite(edge_eval["results"]),
                "utterances": edge_eval["results"],
            }
    finally:
        if not use_cache:
            shutil.rmtree(cache_root, ignore_errors=True)

    # Phase D: Core Rust CLI verification
    cli_bin = wispral_dir / "target" / "release" / ("wispral.exe" if os.name == "nt" else "wispral")
    if not cli_bin.is_file():
        raise FileNotFoundError(f"Release CLI missing: {cli_bin}")

    rc_b, out_b, err_b, wall_b, rss_b = run_cli_with_rss([str(cli_bin), "benchmark"], wispral_dir)
    if rc_b != 0:
        raise RuntimeError(f"wispral benchmark failed: {err_b}")
    bench_json = json.loads(out_b)
    suites_passed = sum(1 for s in bench_json["suites"] if s["cases_passed"] == s["cases_total"])

    ar_clip = next(e for e in test_entries if e["id"].startswith("test-fleurs-ar-eg"))
    en_clip = next(e for e in test_entries if e["id"].startswith("test-fleurs-en-us"))

    cli_model_dir = models_dir / "faster-whisper-small"
    rc_ar, out_ar, err_ar, wall_ar, rss_ar = run_cli_with_rss(
        [
            str(cli_bin),
            "transcribe",
            str(eval_dir / ar_clip["relpath"]),
            "--lang",
            "ar",
            "--engine",
            "faster-whisper",
            "--model",
            str(cli_model_dir),
            "--python",
            str(python_exe),
            "--beam-size",
            "5",
            "--vocab",
            "Wispral",
            "--json",
        ],
        wispral_dir,
    )
    if rc_ar != 0:
        raise RuntimeError(f"wispral CLI ar transcribe failed: {err_ar}")
    ar_cli_json = json.loads(out_ar)
    ar_cli_dual = compute_dual_metrics(ar_clip["reference_text"], ar_cli_json["transcript"])

    rc_en, out_en, err_en, wall_en, rss_en = run_cli_with_rss(
        [
            str(cli_bin),
            "transcribe",
            str(eval_dir / en_clip["relpath"]),
            "--lang",
            "en",
            "--engine",
            "faster-whisper",
            "--model",
            str(cli_model_dir),
            "--python",
            str(python_exe),
            "--beam-size",
            "5",
            "--json",
        ],
        wispral_dir,
    )
    if rc_en != 0:
        raise RuntimeError(f"wispral CLI en transcribe failed: {err_en}")
    en_cli_json = json.loads(out_en)
    en_cli_dual = compute_dual_metrics(en_clip["reference_text"], en_cli_json["transcript"])

    # Assess §5 engineering targets honestly against best model results
    best_ar_model = min(
        model_specs,
        key=lambda m: held_out_results[m]["held_out_summary"]["arabic_all_human"]["mean_normalized_wer"],
    )
    best_ar_wer = held_out_results[best_ar_model]["held_out_summary"]["arabic_all_human"]["mean_normalized_wer"]
    best_ar_raw_wer = held_out_results[best_ar_model]["held_out_summary"]["arabic_all_human"]["mean_raw_wer"]
    best_fleurs_ar_wer = held_out_results[best_ar_model]["held_out_summary"]["arabic_fleurs_ar_eg"]["mean_normalized_wer"]
    best_en_model = min(
        model_specs,
        key=lambda m: held_out_results[m]["held_out_summary"]["english_fleurs_en_us"]["mean_normalized_wer"],
    )
    best_en_wer = held_out_results[best_en_model]["held_out_summary"]["english_fleurs_en_us"]["mean_normalized_wer"]
    tiny_short_p50 = edge_results["faster-whisper-tiny"]["summary"]["short_utterances"]["p50_latency_ms"]
    small_short_p50 = edge_results["faster-whisper-small"]["summary"]["short_utterances"]["p50_latency_ms"]
    turbo_short_p50 = edge_results["faster-whisper-large-v3-turbo"]["summary"]["short_utterances"]["p50_latency_ms"]

    targets = [
        {
            "target": "ar_wer_50pct_relative_reduction_vs_tiny_0.6118",
            "threshold": "<= 0.3059",
            "measured": f"{best_ar_model}: norm={best_ar_wer} (raw={best_ar_raw_wer})",
            "status": "ACHIEVED" if best_ar_wer <= 0.3059 else "NOT_MET",
        },
        {
            "target": "ar_wer_50pct_relative_reduction_vs_base_0.3889",
            "threshold": "<= 0.1945",
            "measured": f"{best_ar_model}: norm={best_ar_wer} (fleurs={best_fleurs_ar_wer})",
            "status": "ACHIEVED" if best_ar_wer <= 0.1945 else "NOT_MET (FLEURS/dialect constraint documented)",
        },
        {
            "target": "ar_wer_below_15pct_clean_profile",
            "threshold": "< 0.15",
            "measured": f"{best_ar_model}: all_ar={best_ar_wer}, fleurs_ar={best_fleurs_ar_wer}, clean_edge_ar_en={edge_results[best_ar_model]['summary']['speech_clean_edge']['mean_normalized_wer']}",
            "status": "ACHIEVED" if best_ar_wer < 0.15 else (
                "PARTIAL (CLEAN_SYNTHETIC_ONLY)"
                if edge_results[best_ar_model]["summary"]["speech_clean_edge"]["mean_normalized_wer"] < 0.15
                else "NOT_MET (CPU baseline documented)"
            ),
        },
        {
            "target": "en_wer_below_8pct",
            "threshold": "< 0.08",
            "measured": f"{best_en_model}: en_us={best_en_wer}",
            "status": "ACHIEVED" if best_en_wer < 0.08 else "NOT_MET",
        },
        {
            "target": "subsecond_short_utterance_latency",
            "threshold": "< 1000 ms (on accelerated config)",
            "measured": (
                f"CPU int8 tiny={tiny_short_p50} ms; small={small_short_p50} ms; "
                f"large-v3-turbo={turbo_short_p50} ms (Vulkan0 iGPU evaluated in Wave 15)"
            ),
            "status": "ACHIEVED_ON_TINY_CPU_ONLY" if tiny_short_p50 < 1000.0 else "PENDING_VULKAN0_W15",
        },
        {
            "target": "low_resource_t0_cpu_fallback_fits_1536mb",
            "threshold": "<= 1536 MB RSS",
            "measured": f"small={held_out_results['faster-whisper-small']['peak_rss_mb']} MB, turbo={held_out_results['faster-whisper-large-v3-turbo']['peak_rss_mb']} MB",
            "status": "ACHIEVED" if held_out_results["faster-whisper-small"]["peak_rss_mb"] <= 1536.0 else "NOT_MET",
        },
    ]

    summary = {
        "schema_version": "wispral.w14_arabic_qualification.v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "evidence_policy": "AGENTS.md §3 — MEASURED_LOCAL_HARDWARE; raw + strip_diacritics + normalized reported separately; frozen 000B2 untouched",
        "corpus_metadata": {
            "manifest_schema": manifest["schema_version"],
            "partitions": manifest["partitions"],
            "datasets": [
                "google/fleurs (CC-BY-4.0)",
                "MBZUAI/ClArTTS (CC-BY-4.0)",
                "mohammedaly22/lahgtna-levantine-tts (CC-BY-4.0)",
                "local external-subprocess Piper edge probes (non-redistributed)",
            ],
            "weights": manifest["weights"],
        },
        "preserved_wave8_baselines": {
            "core_faster_whisper_tiny_ar_wer": 0.6118,
            "core_faster_whisper_tiny_en_wer": 0.1154,
            "core_faster_whisper_base_ar_wer": 0.3889,
            "core_faster_whisper_base_en_wer": 0.0958,
            "wisprside_ggml_tiny_ar_fleurs_wer": 0.6146,
            "wisprside_ggml_tiny_en_wer": 0.1007,
            "omalla_ar_ws_wer_range": "0.7222-0.7333",
        },
        "evaluated_models": list(model_specs),
        "locked_decode_config": locked_decode_cfg,
        "phase_a_dev_tuning": dev_runs,
        "phase_b_held_out_test": held_out_results,
        "phase_c_local_edge_suite": edge_results,
        "phase_d_rust_cli_verification": {
            "benchmark_status": bench_json["status"],
            "benchmark_suites_total": len(bench_json["suites"]),
            "benchmark_suites_passed": suites_passed,
            "benchmark_wall_ms": wall_b,
            "benchmark_peak_rss_mb": rss_b,
            "ar_cli_clip_id": ar_clip["id"],
            "ar_cli_model": "faster-whisper-small:int8",
            "ar_cli_transcript": ar_cli_json["transcript"],
            "ar_cli_raw_wer": ar_cli_dual["raw_wer"],
            "ar_cli_normalized_wer": ar_cli_dual["normalized_wer"],
            "ar_cli_wall_ms": wall_ar,
            "ar_cli_peak_rss_mb": rss_ar,
            "en_cli_clip_id": en_clip["id"],
            "en_cli_model": "faster-whisper-small:int8",
            "en_cli_transcript": en_cli_json["transcript"],
            "en_cli_raw_wer": en_cli_dual["raw_wer"],
            "en_cli_normalized_wer": en_cli_dual["normalized_wer"],
            "en_cli_wall_ms": wall_en,
            "en_cli_peak_rss_mb": rss_en,
        },
        "engineering_targets_assessment": targets,
        "not_measured_or_external": {
            "frozen_000b2_corpus": "RELEASE_GATE_TARGET (FROZEN — NOT EXECUTED)",
            "live_human_microphone_arabic_study": "RELEASE_GATE_TARGET (NOT_MEASURED)",
        },
    }
    report_md = render_markdown_report(summary)
    verify_w14_artifacts(summary, report_md)
    return summary, report_md


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Run or verify Wave 14 Arabic intelligence qualification.")
    parser.add_argument("--wispral-dir", type=Path, default=repo_root)
    parser.add_argument("--models-dir", type=Path, default=repo_root.parent / "models")
    parser.add_argument("--python-exe", type=Path, default=Path(sys.executable))
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--worker-job-json", type=Path, default=None)
    parser.add_argument("--cpu-threads", type=int, default=4)
    parser.add_argument(
        "--out-json",
        type=Path,
        default=repo_root / "docs" / "benchmarks" / "real_qual" / "w14-arabic-intelligence-qualification.json",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=repo_root / "docs" / "benchmarks" / "real_qual" / "W14-ARABIC-INTELLIGENCE-REPORT.md",
    )
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    if args.worker_job_json is not None:
        _run_worker_job(args.worker_job_json)
        return 0

    if args.verify:
        summary = json.loads(args.out_json.read_text(encoding="utf-8"))
        report_md = args.out_md.read_text(encoding="utf-8")
        verify_w14_artifacts(summary, report_md)
        print("W14_ARABIC_INTELLIGENCE_VERIFY_OK")
        return 0

    summary, report_md = run_qualification(
        args.wispral_dir,
        args.models_dir,
        args.python_exe,
        cache_dir=args.cache_dir,
        cpu_threads=args.cpu_threads,
    )
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    args.out_md.write_text(report_md, encoding="utf-8", newline="\n")
    print("W14_ARABIC_INTELLIGENCE_QUAL_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
