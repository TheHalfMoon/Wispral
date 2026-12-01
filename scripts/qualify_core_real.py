#!/usr/bin/env python3
"""Wispral Core & Connect — Real Local Hardware Speech Qualification Harness."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import psutil
import soundfile as sf


ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640\u2068\u2069]")


def normalize_text(text: str, *, arabic_fold: bool = True) -> str:
    s = unicodedata.normalize("NFC", text)
    if arabic_fold:
        s = ARABIC_DIACRITICS_RE.sub("", s)
        trans = str.maketrans(
            {
                "\u0623": "\u0627",
                "\u0625": "\u0627",
                "\u0622": "\u0627",
                "\u0671": "\u0627",
                "\u0629": "\u0647",
                "\u0649": "\u064A",
                "\u0624": "\u0648",
                "\u0626": "\u064A",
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
        s = s.translate(trans)
    s = s.lower()
    cleaned = "".join(ch if ch.isalnum() else " " for ch in s)
    return " ".join(cleaned.split())


def levenshtein(seq_a: list[Any], seq_b: list[Any]) -> int:
    if not seq_a:
        return len(seq_b)
    if not seq_b:
        return len(seq_a)
    prev = list(range(len(seq_b) + 1))
    for i, a in enumerate(seq_a, start=1):
        curr = [i] + [0] * len(seq_b)
        for j, b in enumerate(seq_b, start=1):
            cost = 0 if a == b else 1
            curr[j] = min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[-1]


def compute_wer_cer(reference: str, hypothesis: str, *, arabic_fold: bool = True) -> dict[str, float]:
    n_ref = normalize_text(reference, arabic_fold=arabic_fold)
    n_hyp = normalize_text(hypothesis, arabic_fold=arabic_fold)
    rw = n_ref.split()
    hw = n_hyp.split()
    rc = [c for c in n_ref if not c.isspace()]
    hc = [c for c in n_hyp if not c.isspace()]
    wer = (levenshtein(rw, hw) / len(rw)) if rw else (0.0 if not hw else 1.0)
    cer = (levenshtein(rc, hc) / len(rc)) if rc else (0.0 if not hc else 1.0)
    return {"wer": round(wer, 4), "cer": round(cer, 4)}


def measure_subprocess_peak_rss(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    cwd: Path | None = None,
) -> tuple[int, str, str, float, float]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    peak_bytes = 0
    stop_flag = threading.Event()

    def sampler() -> None:
        nonlocal peak_bytes
        while not stop_flag.is_set():
            try:
                p = psutil.Process(proc.pid)
                total = p.memory_info().rss
                for ch in p.children(recursive=True):
                    try:
                        total += ch.memory_info().rss
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                if total > peak_bytes:
                    peak_bytes = total
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                break
            time.sleep(0.02)

    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=180)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        stop_flag.set()
        th.join(timeout=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc.returncode, stdout, stderr, elapsed_ms, peak_bytes / (1024.0 * 1024.0)


def synthesize_sapi_clips(scratch: Path) -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    phrases = [
        ("sapi-en-01", "Open Wispral terminal and review pull request one hundred sixty eight."),
        ("sapi-en-02", "Verify PostgreSQL connection pool timeout and retry policy."),
    ]
    out: list[dict[str, Any]] = []
    for cid, text in phrases:
        wav_path = scratch / f"{cid}.wav"
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.SetOutputToWaveFile($env:WISPRAL_SAPI_OUT); "
            "$s.Speak($env:WISPRAL_SAPI_TEXT); "
            "$s.Dispose()"
        )
        t0 = time.perf_counter()
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            env={
                **os.environ,
                "WISPRAL_SAPI_TEXT": text,
                "WISPRAL_SAPI_OUT": str(wav_path),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if res.returncode == 0 and wav_path.is_file():
            data, sr = sf.read(str(wav_path), dtype="float32")
            if data.ndim > 1:
                data = np.mean(data, axis=1)
            sf.write(str(wav_path), data, sr, subtype="PCM_16")
            dur_ms = (len(data) / sr) * 1000.0
            out.append(
                {
                    "id": cid,
                    "wav_path": wav_path,
                    "language": "en",
                    "variety": "en-US-SAPI",
                    "reference_text": text,
                    "duration_s": round(dur_ms / 1000.0, 3),
                    "synth_ms": round(elapsed_ms, 2),
                    "evidence_class": "OS_SAPI_SPEECH_CLIP",
                }
            )
    return out


def add_white_noise_snr(src_wav: Path, dst_wav: Path, target_snr_db: float, seed: int = 17) -> None:
    samples, sr = sf.read(str(src_wav), dtype="float32")
    if samples.ndim > 1:
        samples = np.mean(samples, axis=1)
    sig_rms = float(np.sqrt(np.mean(np.square(samples))))
    if sig_rms <= 1e-6:
        sf.write(str(dst_wav), samples, sr, subtype="PCM_16")
        return
    noise_rms = sig_rms / (10.0 ** (target_snr_db / 20.0))
    rng = np.random.default_rng(seed)
    noisy = np.clip(samples + rng.normal(0.0, noise_rms, size=samples.shape), -1.0, 1.0)
    sf.write(str(dst_wav), noisy.astype(np.float32), sr, subtype="PCM_16")


def run_qualification(args: argparse.Namespace) -> dict[str, Any]:
    wispral_bin = args.wispral_bin.resolve()
    qual_python = args.qual_python.resolve()
    models_dir = args.models_dir.resolve()
    piper_bin = (
        args.piper_bin.resolve()
        if args.piper_bin
        else qual_python.parent / ("piper.exe" if os.name == "nt" else "piper")
    )

    if not wispral_bin.is_file():
        raise FileNotFoundError(f"Missing wispral binary: {wispral_bin}")
    if not qual_python.is_file():
        raise FileNotFoundError(f"Missing qual python: {qual_python}")
    if not piper_bin.is_file():
        raise FileNotFoundError(f"Missing piper binary: {piper_bin}")

    scratch = Path(tempfile.mkdtemp(prefix="wispral-core-qual-"))
    try:
        wispral_home = scratch / "wispral_home"
        wispral_home.mkdir(parents=True, exist_ok=True)
        en_piper_model = models_dir / "piper" / "en_US-lessac-medium.onnx"
        ar_piper_model = models_dir / "piper" / "ar_JO-kareem-medium.onnx"
        fw_tiny_dir = models_dir / "faster-whisper-tiny"
        fw_base_dir = models_dir / "faster-whisper-base"

        # 1. Release binary startup + doctor --json check
        doctor_env = {
            **os.environ,
            "WISPRAL_PIPER_BIN": str(piper_bin),
            "WISPRAL_PIPER_MODEL": str(en_piper_model),
            "WISPRAL_FASTER_WHISPER_PYTHON": str(qual_python),
            "WISPRAL_FASTER_WHISPER_MODEL": str(fw_base_dir),
        }
        cold_code, cold_out, _, cold_doctor_ms, _ = measure_subprocess_peak_rss(
            [str(wispral_bin), "--wispral-home", str(wispral_home), "doctor", "--json"],
            env=doctor_env,
        )
        if cold_code != 0:
            raise RuntimeError("wispral doctor --json failed")
        doctor_payload = json.loads(cold_out)
        warm_times = []
        for _ in range(5):
            rc, _, _, ms, _ = measure_subprocess_peak_rss(
                [str(wispral_bin), "--wispral-home", str(wispral_home), "doctor", "--json"],
                env=doctor_env,
            )
            if rc != 0:
                raise RuntimeError("warm wispral doctor --json failed")
            warm_times.append(ms)
        warm_times.sort()

        # 2. Core benchmark suite via release binary
        b_code, b_out, _, bench_ms, _ = measure_subprocess_peak_rss(
            [str(wispral_bin), "--wispral-home", str(wispral_home), "benchmark"]
        )
        if b_code != 0:
            raise RuntimeError("wispral benchmark failed")
        core_bench_report = json.loads(b_out)

        # 3. Piper real neural TTS synthesis (EN + AR varieties)
        piper_prompts = [
            {
                "id": "piper-en-01",
                "text": "Wispral runs completely offline on local CPU without paid cloud APIs.",
                "lang": "en",
                "variety": "en-US",
                "model": en_piper_model,
            },
            {
                "id": "piper-en-02",
                "text": "Please run cargo test and check pull request status.",
                "lang": "en",
                "variety": "en-US",
                "model": en_piper_model,
            },
            {
                "id": "piper-ar-msa-01",
                "text": "مرحباً بكم في منصة ويسبرال لإدارة الصوت والذكاء المحلي.",
                "lang": "ar",
                "variety": "ar-MSA",
                "model": ar_piper_model,
            },
            {
                "id": "piper-ar-gulf-01",
                "text": "هلا والله، أبغى أشوف حالة الطلبية حقتي الحين.",
                "lang": "ar",
                "variety": "ar-Gulf",
                "model": ar_piper_model,
            },
            {
                "id": "piper-ar-eg-01",
                "text": "مساء الخير، عايز أعرف ميعاد وصول الشحنة بتاعتي لو سمحت.",
                "lang": "ar",
                "variety": "ar-EG",
                "model": ar_piper_model,
            },
            {
                "id": "piper-ar-lev-01",
                "text": "مرحبا كيفك، بدي عدل موعد الحجز بكرا الصبح.",
                "lang": "ar",
                "variety": "ar-Lev",
                "model": ar_piper_model,
            },
        ]

        piper_results: list[dict[str, Any]] = []
        tts_clips_for_stt: list[dict[str, Any]] = []
        for item in piper_prompts:
            wav_out = scratch / f"{item['id']}.wav"
            rc, stdout, stderr, wall_ms, peak_mb = measure_subprocess_peak_rss(
                [
                    str(wispral_bin),
                    "--wispral-home",
                    str(wispral_home),
                    "speak",
                    item["text"],
                    "-o",
                    str(wav_out),
                    "--lang",
                    item["lang"],
                    "--engine",
                    "piper",
                    "--piper-bin",
                    str(piper_bin),
                    "--model",
                    str(item["model"]),
                ]
            )
            if rc != 0:
                raise RuntimeError(f"piper speak failed for {item['id']}: {stderr}")
            speak_json = json.loads(stdout)
            dur_ms = max(1, int(speak_json["duration_ms"]))
            piper_results.append(
                {
                    "id": item["id"],
                    "language": item["lang"],
                    "variety": item["variety"],
                    "model_id": speak_json["model_id"],
                    "artifact_sha256": speak_json["artifact_sha256"],
                    "engine_mode": speak_json["engine_mode"],
                    "sample_rate_hz": speak_json["sample_rate_hz"],
                    "audio_duration_ms": dur_ms,
                    "wall_latency_ms": round(wall_ms, 2),
                    "rtf": round(wall_ms / dur_ms, 4),
                    "peak_rss_mb": round(peak_mb, 2),
                }
            )
            tts_clips_for_stt.append(
                {
                    "id": item["id"],
                    "wav_path": wav_out,
                    "language": item["lang"],
                    "variety": item["variety"],
                    "reference_text": item["text"],
                    "duration_s": round(dur_ms / 1000.0, 3),
                    "evidence_class": "LOCAL_NEURAL_TTS_ROUNDTRIP",
                }
            )

        # 4. Generate 20 dB and 10 dB SNR noise-corrupted fixtures on EN & AR neural clips
        noisy_clips: list[dict[str, Any]] = []
        for base_clip in [tts_clips_for_stt[0], tts_clips_for_stt[2]]:
            for snr_db in (20.0, 10.0):
                dst = scratch / f"{base_clip['id']}-snr{int(snr_db)}.wav"
                add_white_noise_snr(base_clip["wav_path"], dst, snr_db, seed=int(snr_db) + 7)
                noisy_clips.append(
                    {
                        "id": f"{base_clip['id']}-snr{int(snr_db)}",
                        "wav_path": dst,
                        "language": base_clip["language"],
                        "variety": base_clip["variety"],
                        "snr_db": snr_db,
                        "reference_text": base_clip["reference_text"],
                        "duration_s": base_clip["duration_s"],
                        "evidence_class": "LOCAL_NOISY_FIXTURE",
                    }
                )

        # 5. Gather Windows SAPI & CC-BY-4.0 Human Public Speech clips
        sapi_clips = synthesize_sapi_clips(scratch)
        human_clips: list[dict[str, Any]] = []
        human_manifest_path = models_dir / "fixtures" / "human" / "manifest.json"
        if human_manifest_path.is_file():
            hdata = json.loads(human_manifest_path.read_text(encoding="utf-8"))
            for c in hdata.get("clips", []):
                wpath = human_manifest_path.parent / c["file"]
                if wpath.is_file():
                    human_clips.append(
                        {
                            "id": c["id"],
                            "wav_path": wpath,
                            "language": c["language"],
                            "variety": c["variety"],
                            "reference_text": c["reference_text"],
                            "duration_s": c["duration_s"],
                            "source_dataset": c.get("source_dataset"),
                            "license": c.get("license"),
                            "evidence_class": "REAL_HUMAN_PUBLIC_CLIP",
                        }
                    )

        all_eval_clips = human_clips + tts_clips_for_stt + sapi_clips + noisy_clips

        # 6. CLI subprocess round-trip test via `wispral.exe transcribe --engine faster-whisper`
        cli_stt_probe: list[dict[str, Any]] = []
        for probe_clip, mdl_dir, mdl_tag in [
            (tts_clips_for_stt[0], fw_tiny_dir, "faster-whisper-tiny"),
            (tts_clips_for_stt[2], fw_base_dir, "faster-whisper-base"),
        ]:
            rc, stdout, stderr, wall_ms, peak_mb = measure_subprocess_peak_rss(
                [
                    str(wispral_bin),
                    "--wispral-home",
                    str(wispral_home),
                    "transcribe",
                    str(probe_clip["wav_path"]),
                    "--lang",
                    probe_clip["language"],
                    "--engine",
                    "faster-whisper",
                    "--model",
                    str(mdl_dir),
                    "--python",
                    str(qual_python),
                    "--json",
                ]
            )
            if rc != 0:
                raise RuntimeError(f"CLI transcribe failed for {mdl_tag}: {stderr}")
            parsed = json.loads(stdout)
            scores = compute_wer_cer(
                probe_clip["reference_text"],
                parsed["transcript"],
                arabic_fold=(probe_clip["language"] == "ar"),
            )
            cli_stt_probe.append(
                {
                    "clip_id": probe_clip["id"],
                    "model": mdl_tag,
                    "engine_mode": parsed["engine_mode"],
                    "artifact_sha256": parsed["artifact_sha256"],
                    "hypothesis": parsed["transcript"],
                    "wer": scores["wer"],
                    "cer": scores["cer"],
                    "cold_cli_wall_ms": round(wall_ms, 2),
                    "peak_rss_mb": round(peak_mb, 2),
                    "audio_quality": parsed["audio_quality"],
                    "fits_t0_1536mb_lease_cap": peak_mb <= 1536.0,
                }
            )

        # 7. Warm resident model benchmark across faster-whisper-tiny and faster-whisper-base
        # Run in an isolated child Python process so RSS delta / peak RSS per model is unpolluted!
        warm_manifest_in = scratch / "eval_clips.json"
        serializable_clips = [
            {
                "id": c["id"],
                "wav_path": str(c["wav_path"]),
                "language": c["language"],
                "variety": c["variety"],
                "reference_text": c["reference_text"],
                "duration_s": c["duration_s"],
                "evidence_class": c["evidence_class"],
                "snr_db": c.get("snr_db"),
            }
            for c in all_eval_clips
        ]
        warm_manifest_in.write_text(
            json.dumps(serializable_clips, ensure_ascii=False), encoding="utf-8"
        )

        worker_code = r"""import json, psutil, sys, time, wave
import numpy as np
from faster_whisper import WhisperModel

def load_16k_mono(wav_path):
    with wave.open(wav_path, "rb") as wf:
        sr, ch, sw = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise RuntimeError(f"unsupported WAV sample width: {sw}")
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)
    if sr != 16000 and len(arr) > 0:
        n_out = max(1, int(round(len(arr) * 16000.0 / sr)))
        arr = np.interp(np.linspace(0, len(arr) - 1, n_out, dtype=np.float32), np.arange(len(arr), dtype=np.float32), arr).astype(np.float32)
    return arr

model_dir, clips_json = sys.argv[1], sys.argv[2]
with open(clips_json, encoding="utf-8") as fh:
    clips = json.load(fh)
proc = psutil.Process()
rss_before_mb = proc.memory_info().rss / (1024.0 * 1024.0)
t_load = time.perf_counter()
model = WhisperModel(model_dir, device="cpu", compute_type="int8", local_files_only=True)
load_ms = (time.perf_counter() - t_load) * 1000.0
peak_rss_mb = proc.memory_info().rss / (1024.0 * 1024.0)

results = []
streaming_probe = None
for idx, c in enumerate(clips):
    audio = load_16k_mono(c["wav_path"])
    t0 = time.perf_counter()
    segs, info = model.transcribe(audio, language=c["language"], beam_size=1, vad_filter=False)
    text = " ".join(s.text.strip() for s in segs if s.text.strip()).strip()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    rss_now = proc.memory_info().rss / (1024.0 * 1024.0)
    if rss_now > peak_rss_mb:
        peak_rss_mb = rss_now
    results.append({
        "id": c["id"],
        "language": c["language"],
        "variety": c["variety"],
        "evidence_class": c["evidence_class"],
        "snr_db": c.get("snr_db"),
        "duration_s": c["duration_s"],
        "reference_text": c["reference_text"],
        "hypothesis": text,
        "latency_ms": round(elapsed_ms, 2),
        "rtf": round((elapsed_ms / 1000.0) / max(0.05, c["duration_s"]), 4),
    })
    if idx == 0:
        partial_audio = audio[: min(len(audio), 24000)]
        tp0 = time.perf_counter()
        psegs, _ = model.transcribe(partial_audio, language=c["language"], beam_size=1, vad_filter=False)
        ptext = " ".join(s.text.strip() for s in psegs if s.text.strip()).strip()
        pms = (time.perf_counter() - tp0) * 1000.0
        streaming_probe = {"clip_id": c["id"], "window_s": 1.5, "partial_latency_ms": round(pms, 2), "partial_text": ptext}

print(json.dumps({
    "rss_before_mb": round(rss_before_mb, 2),
    "cold_load_ms": round(load_ms, 2),
    "peak_rss_mb": round(peak_rss_mb, 2),
    "streaming_partial_probe": streaming_probe,
    "utterances": results,
}, ensure_ascii=True))
"""
        model_evaluations: dict[str, Any] = {}
        for tag, mdl_dir in [("faster-whisper-tiny", fw_tiny_dir), ("faster-whisper-base", fw_base_dir)]:
            rc, w_out, w_err, _, _ = measure_subprocess_peak_rss(
                [str(qual_python), "-c", worker_code, str(mdl_dir), str(warm_manifest_in)],
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONSAFEPATH": "1"},
            )
            if rc != 0:
                raise RuntimeError(f"Warm worker failed for {tag}: {w_err}")
            wdata = json.loads(w_out.splitlines()[-1])

            # Score WER/CER per utterance and aggregate by (evidence_class, language)
            buckets: dict[str, list[dict[str, Any]]] = {}
            latencies = []
            for u in wdata["utterances"]:
                sc = compute_wer_cer(
                    u["reference_text"],
                    u["hypothesis"],
                    arabic_fold=(u["language"] == "ar"),
                )
                u["wer"] = sc["wer"]
                u["cer"] = sc["cer"]
                latencies.append(u["latency_ms"])
                bkey = f"{u['evidence_class']}:{u['language']}"
                buckets.setdefault(bkey, []).append(u)

            summary_by_bucket: dict[str, Any] = {}
            for bkey, items in buckets.items():
                lats = sorted(x["latency_ms"] for x in items)
                summary_by_bucket[bkey] = {
                    "count": len(items),
                    "mean_wer": round(sum(x["wer"] for x in items) / len(items), 4),
                    "mean_cer": round(sum(x["cer"] for x in items) / len(items), 4),
                    "mean_rtf": round(sum(x["rtf"] for x in items) / len(items), 4),
                    "p50_latency_ms": round(lats[len(lats) // 2], 2),
                    "p95_latency_ms": round(lats[min(len(lats) - 1, (len(lats) * 95) // 100)], 2),
                }

            all_lats = sorted(latencies)
            model_evaluations[tag] = {
                "runtime": "ctranslate2-cpu-int8",
                "cold_load_ms": wdata["cold_load_ms"],
                "rss_before_mb": wdata["rss_before_mb"],
                "peak_rss_mb": wdata["peak_rss_mb"],
                "fits_t0_1536mb_lease_cap": wdata["peak_rss_mb"] <= 1536.0,
                "warm_p50_latency_ms": round(all_lats[len(all_lats) // 2], 2),
                "warm_p95_latency_ms": round(all_lats[min(len(all_lats) - 1, (len(all_lats) * 95) // 100)], 2),
                "streaming_partial_probe": wdata["streaming_partial_probe"],
                "summary_by_evidence_and_language": summary_by_bucket,
                "utterances": wdata["utterances"],
            }

        # 8. Live `wispral mcp` JSON-RPC 2.0 session using real local neural engines
        mcp_wav = scratch / "mcp_neural.wav"
        mcp_requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "wispral_doctor", "arguments": {}}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "wispral_speak_wav",
                    "arguments": {
                        "text": "Wispral Connect serves local neural MCP tools.",
                        "output_path": str(mcp_wav),
                        "language": "en",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "wispral_transcribe_wav",
                    "arguments": {"wav_path": str(mcp_wav), "language": "en"},
                },
            },
        ]
        mcp_stdin = "\n".join(json.dumps(r) for r in mcp_requests) + "\n"
        mcp_rc, mcp_out, mcp_err, mcp_ms, mcp_peak_mb = measure_subprocess_peak_rss(
            [str(wispral_bin), "--wispral-home", str(wispral_home), "mcp"],
            stdin_text=mcp_stdin,
            env={
                **os.environ,
                "WISPRAL_PIPER_BIN": str(piper_bin),
                "WISPRAL_PIPER_MODEL": str(en_piper_model),
                "WISPRAL_FASTER_WHISPER_PYTHON": str(qual_python),
                "WISPRAL_FASTER_WHISPER_MODEL": str(fw_tiny_dir),
            },
        )
        if mcp_rc != 0:
            raise RuntimeError(f"MCP session failed: {mcp_err}")
        mcp_responses = [json.loads(line) for line in mcp_out.splitlines() if line.strip()]
        speak_res = json.loads(mcp_responses[3]["result"]["content"][0]["text"])
        trans_res = json.loads(mcp_responses[4]["result"]["content"][0]["text"])
        mcp_scores = compute_wer_cer(
            "Wispral Connect serves local neural MCP tools.", trans_res["transcript"], arabic_fold=False
        )

        # Build scrubbed public qualification report (zero local paths!)
        report = {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "pillar": "Wispral Core & Connect",
            "host_environment": {
                "os": platform.platform(),
                "arch": platform.machine(),
                "cpu_count_logical": os.cpu_count(),
                "total_ram_gb": round(psutil.virtual_memory().total / (1024.0 ** 3), 2),
                "binary_size_bytes": wispral_bin.stat().st_size,
            },
            "cli_startup_and_doctor": {
                "cold_doctor_ms": round(cold_doctor_ms, 2),
                "warm_doctor_p50_ms": round(warm_times[len(warm_times) // 2], 2),
                "warm_doctor_p95_ms": round(warm_times[-1], 2),
                "status": doctor_payload["status"],
                "detected_engine_flags": {
                    k: v.get("available")
                    for k, v in doctor_payload["detected_local_engines"].items()
                },
                "lease_cap_disclaimer": doctor_payload["lease_cap_disclaimer"],
            },
            "core_benchmark_report": core_bench_report,
            "core_benchmark_wall_ms": round(bench_ms, 2),
            "piper_neural_tts": {
                "evidence_class": "LOCAL_NEURAL_TTS_SYNTHESIS",
                "voices": ["en_US-lessac-medium", "ar_JO-kareem-medium"],
                "utterances": piper_results,
            },
            "cli_neural_stt_roundtrip": cli_stt_probe,
            "faster_whisper_cpu_qualification": model_evaluations,
            "mcp_stdio_neural_roundtrip": {
                "tools_count": len(mcp_responses[1]["result"]["tools"]),
                "session_wall_ms": round(mcp_ms, 2),
                "peak_rss_mb": round(mcp_peak_mb, 2),
                "tts_model_id": speak_res["model_id"],
                "tts_artifact_sha256": speak_res["artifact_sha256"],
                "tts_engine_mode": speak_res["engine_mode"],
                "stt_model_id": trans_res["model_id"],
                "stt_artifact_sha256": trans_res["artifact_sha256"],
                "stt_engine_mode": trans_res["engine_mode"],
                "transcript": trans_res["transcript"],
                "wer": mcp_scores["wer"],
                "cer": mcp_scores["cer"],
            },
            "evidence_boundaries": {
                "real_human_public_clips": {
                    "count": len(human_clips),
                    "sources": sorted(
                        {
                            f"{c['source_dataset']} ({c['license']})"
                            for c in human_clips
                            if c.get("source_dataset")
                        }
                    ),
                },
                "frozen_000b2_corpus": "RELEASE_GATE_TARGET (FROZEN — NOT EXECUTED)",
                "human_mos_panel": "RELEASE_GATE_TARGET (NOT_MEASURED)",
            },
        }

        rendered = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        # Enforce zero leaked host paths or user directories
        for forbidden in ("C:\\", "D:\\", "/Users/", "\\Users\\", "Wispral-Master"):
            if forbidden in rendered:
                raise RuntimeError(f"Scrub check failed: found forbidden host path substring {forbidden!r}")

        out_path = args.output_json.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(rendered.encode("utf-8"))
        return report
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(
        description="Run real local neural speech qualification on Wispral Core & Connect."
    )
    ap.add_argument("--qual-python", type=Path, required=True)
    ap.add_argument("--piper-bin", type=Path, default=None)
    ap.add_argument("--models-dir", type=Path, required=True)
    ap.add_argument(
        "--wispral-bin",
        type=Path,
        default=default_root / "target" / "release" / ("wispral.exe" if os.name == "nt" else "wispral"),
    )
    ap.add_argument(
        "--output-json",
        type=Path,
        default=default_root / "docs" / "benchmarks" / "real_qual" / "core-real-qualification.json",
    )
    args = ap.parse_args(argv)
    rep = run_qualification(args)
    print(
        json.dumps(
            {
                "status": "PASS",
                "output_json": args.output_json.name,
                "doctor_warm_p50_ms": rep["cli_startup_and_doctor"]["warm_doctor_p50_ms"],
                "tiny_peak_rss_mb": rep["faster_whisper_cpu_qualification"]["faster-whisper-tiny"]["peak_rss_mb"],
                "base_peak_rss_mb": rep["faster_whisper_cpu_qualification"]["faster-whisper-base"]["peak_rss_mb"],
                "mcp_wer": rep["mcp_stdio_neural_roundtrip"]["wer"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
