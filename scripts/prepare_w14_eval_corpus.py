#!/usr/bin/env python3
"""Prepare authorized local MIT ASR weights and CC-BY-4.0 / local edge eval corpus for Wave 14.

License: Apache-2.0 (TheHalfMoon/Wispral).
Distributed/redistributed ASR weights (MIT) and public human evaluation datasets (CC-BY-4.0)
strictly avoid gated, non-commercial (CC-BY-NC), and frozen 000B2/B2R16 artifacts.
Optional local synthetic edge probes invoke the external `piper` CLI subprocess (GPL-3.0 runtime
isolated in its own OS process; never imported/linked in-process) using local ONNX voices
(Blizzard-2013-NC / unverified upstream provenance) strictly as non-redistributed local test fixtures.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from huggingface_hub import hf_hub_download, snapshot_download
from scipy import signal


MIT_CT2_MODELS: tuple[dict[str, str], ...] = (
    {
        "repo_id": "Systran/faster-whisper-small",
        "local_subdir": "faster-whisper-small",
        "license": "MIT",
    },
    {
        "repo_id": "deepdml/faster-whisper-large-v3-turbo-ct2",
        "local_subdir": "faster-whisper-large-v3-turbo",
        "license": "MIT",
    },
)

MIT_GGML_MODELS: tuple[dict[str, str], ...] = (
    {
        "repo_id": "ggerganov/whisper.cpp",
        "filename": "ggml-small-q5_1.bin",
        "license": "MIT",
    },
    {
        "repo_id": "ggerganov/whisper.cpp",
        "filename": "ggml-large-v3-turbo-q5_0.bin",
        "license": "MIT",
    },
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_mit_weights(models_dir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {"ctranslate2": {}, "ggml": {}}
    for spec in MIT_CT2_MODELS:
        dest = models_dir / spec["local_subdir"]
        model_bin = dest / "model.bin"
        if not model_bin.is_file() or model_bin.stat().st_size < 10_000_000:
            dest.mkdir(parents=True, exist_ok=True)
            snapshot_download(
                repo_id=spec["repo_id"],
                local_dir=str(dest),
                allow_patterns=["*.bin", "*.json", "*.txt"],
            )
        results["ctranslate2"][spec["local_subdir"]] = {
            "repo_id": spec["repo_id"],
            "license": spec["license"],
            "size_mb": round(model_bin.stat().st_size / (1024 * 1024), 2),
            "model_bin_sha256": sha256_file(model_bin),
        }

    ggml_dir = models_dir / "ggml"
    ggml_dir.mkdir(parents=True, exist_ok=True)
    for spec in MIT_GGML_MODELS:
        dest_file = ggml_dir / spec["filename"]
        if not dest_file.is_file() or dest_file.stat().st_size < 10_000_000:
            hf_hub_download(
                repo_id=spec["repo_id"],
                filename=spec["filename"],
                local_dir=str(ggml_dir),
            )
        results["ggml"][spec["filename"]] = {
            "repo_id": spec["repo_id"],
            "license": spec["license"],
            "size_mb": round(dest_file.stat().st_size / (1024 * 1024), 2),
            "sha256": sha256_file(dest_file),
        }
    return results


def _http_get_bytes(url: str, *, retries: int = 4) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "wispral-w14-eval"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Failed fetching {url}: {last_err}")


def fetch_hf_rows(dataset: str, config: str, split: str, offset: int, length: int) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode(
        {
            "dataset": dataset,
            "config": config,
            "split": split,
            "offset": str(offset),
            "length": str(length),
        }
    )
    url = f"https://datasets-server.huggingface.co/rows?{params}"
    payload = json.loads(_http_get_bytes(url).decode("utf-8"))
    return payload["rows"]


def resample_to_16k_mono(samples: np.ndarray, src_sr: int) -> np.ndarray:
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=1)
    if src_sr != 16000 and len(arr) > 0:
        arr = signal.resample_poly(arr, 16000, src_sr).astype(np.float32)
    return np.clip(arr, -1.0, 1.0)


def write_pcm16_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> float:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    return round(len(pcm16) / float(sr), 4)


def synthesize_piper_16k(piper_bin: Path, voice_onnx: Path, text: str) -> np.ndarray:
    if not piper_bin.is_file():
        raise FileNotFoundError(f"Missing external piper CLI binary: {piper_bin}")
    if not voice_onnx.is_file():
        raise FileNotFoundError(f"Missing piper voice model: {voice_onnx}")
    with tempfile.TemporaryDirectory(prefix="wispral_piper_w14_") as tmp:
        tmp_dir = Path(tmp)
        in_txt = tmp_dir / "input.txt"
        out_wav = tmp_dir / "output.wav"
        in_txt.write_text(text + "\n", encoding="utf-8", newline="\n")
        subprocess.run(
            [str(piper_bin), "-m", str(voice_onnx), "-i", str(in_txt), "-f", str(out_wav)],
            check=True,
            capture_output=True,
        )
        data, sr = sf.read(out_wav, dtype="float32")
    return resample_to_16k_mono(data, sr)


def add_noise_at_snr(clean: np.ndarray, snr_db: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    sig_power = float(np.mean(clean.astype(np.float64) ** 2)) + 1e-12
    noise = rng.normal(0.0, 1.0, size=len(clean)).astype(np.float64)
    noise_power = float(np.mean(noise**2)) + 1e-12
    target_noise_power = sig_power / (10.0 ** (snr_db / 10.0))
    scaled = noise * np.sqrt(target_noise_power / noise_power)
    mixed = clean.astype(np.float64) + scaled
    peak = float(np.max(np.abs(mixed)))
    if peak > 0.98:
        mixed = mixed * (0.98 / peak)
    return mixed.astype(np.float32)


def _decode_row_audio_16k(row: dict[str, Any]) -> np.ndarray:
    audio_field = row["audio"]
    if isinstance(audio_field, list) and audio_field and isinstance(audio_field[0], dict) and "src" in audio_field[0]:
        raw = _http_get_bytes(audio_field[0]["src"])
        data, sr = sf.read(io.BytesIO(raw), dtype="float32")
        return resample_to_16k_mono(data, sr)
    if isinstance(audio_field, list):
        sr = int(row.get("sampling_rate", 16000))
        return resample_to_16k_mono(np.asarray(audio_field, dtype=np.float32), sr)
    raise ValueError(f"Unsupported audio format in row keys: {list(row.keys())}")


def _add_public_entries(
    entries: list[dict[str, Any]],
    audio_dir: Path,
    *,
    dataset: str,
    config: str,
    split: str,
    partition: str,
    language: str,
    variety: str,
    license_name: str,
    offset: int,
    length: int,
    id_prefix: str,
) -> None:
    rows = fetch_hf_rows(dataset, config, split, offset, length)
    for item in rows:
        idx = int(item["row_idx"])
        row = item["row"]
        text = str(row.get("raw_transcription") or row.get("text") or "").strip()
        if not text:
            continue
        clip_id = f"{id_prefix}-{idx:04d}"
        rel = f"audio/{partition}/{clip_id}.wav"
        dest = audio_dir / rel
        if dest.is_file():
            data, sr = sf.read(dest, dtype="float32")
            duration_s = round(len(data) / float(sr), 4)
        else:
            samples = _decode_row_audio_16k(row)
            duration_s = write_pcm16_wav(dest, samples, 16000)
        entry_variety = variety
        if row.get("sentence_type"):
            entry_variety = f"{variety}:{row['sentence_type']}"
        entries.append(
            {
                "id": clip_id,
                "partition": partition,
                "evidence_class": "REAL_HUMAN_PUBLIC_CLIP",
                "dataset": dataset,
                "config": config,
                "split": split,
                "row_idx": idx,
                "license": license_name,
                "language": language,
                "variety": entry_variety,
                "duration_s": duration_s,
                "relpath": rel,
                "sha256": sha256_file(dest),
                "reference_text": text,
                "expected_entities": [],
                "expected_numerals": [],
            }
        )


def _read_wav_as_16k_float(path: Path) -> tuple[np.ndarray, float]:
    data, sr = sf.read(path, dtype="float32")
    mono_16k = resample_to_16k_mono(data, sr)
    return mono_16k, round(len(mono_16k) / 16000.0, 4)


def _build_local_edge_suite(
    models_dir: Path,
    eval_dir: Path,
    piper_bin: Path,
    *,
    rebuild_edge: bool = False,
) -> list[dict[str, Any]]:
    ar_voice_path = models_dir / "piper" / "ar_JO-kareem-medium.onnx"
    en_voice_path = models_dir / "piper" / "en_US-lessac-medium.onnx"
    edge_probe_license = (
        "LOCAL_EVAL_ONLY_PIPER_GPL3_SUBPROCESS "
        "(upstream Blizzard-2013-NC / unverified voice provenance; not redistributed)"
    )

    edge_specs: list[dict[str, Any]] = [
        {
            "id": "edge-ar-saudi-01",
            "voice": "ar",
            "variety": "ar-SA",
            "language": "ar",
            "text": "أبشر طال عمرك، بنشوف وش صار على الفاتورة رقم 2450 الحين في الرياض.",
            "expected_entities": ["الرياض"],
            "expected_numerals": ["2450"],
        },
        {
            "id": "edge-ar-gulf-01",
            "voice": "ar",
            "variety": "ar-Gulf",
            "language": "ar",
            "text": "شلون أقدر أعدل موعد الشحنة من دبي إلى الدمام يوم 15 يناير؟",
            "expected_entities": ["دبي", "الدمام", "يناير"],
            "expected_numerals": ["15"],
        },
        {
            "id": "edge-ar-eg-01",
            "voice": "ar",
            "variety": "ar-EG",
            "language": "ar",
            "text": "عايز أعرف حالة الطلب رقم 9082 في القاهرة دلوقتي لو سمحت.",
            "expected_entities": ["القاهرة"],
            "expected_numerals": ["9082"],
        },
        {
            "id": "edge-ar-lev-01",
            "voice": "ar",
            "variety": "ar-Levantine",
            "language": "ar",
            "text": "بدي أتأكد وين وصلت الرسالة تبع مكتب عمان قبل الساعة 4 العصر.",
            "expected_entities": ["عمان"],
            "expected_numerals": ["4"],
        },
        {
            "id": "edge-ar-medical-01",
            "voice": "ar",
            "variety": "ar-medical",
            "language": "ar",
            "text": "يرجى متابعة جرعة الإنسولين 20 وحدة قبل الفطور وفحص ضغط الدم.",
            "expected_entities": ["الإنسولين"],
            "expected_numerals": ["20"],
        },
        {
            "id": "edge-ar-tech-01",
            "voice": "ar",
            "variety": "ar-technical",
            "language": "ar",
            "text": "تأكد من ضبط قاعدة البيانات ومحرك الصوت قبل تشغيل النسخة رقم 4.",
            "expected_entities": [],
            "expected_numerals": ["4"],
        },
        {
            "id": "edge-ar-names-dates-01",
            "voice": "ar",
            "variety": "ar-names-dates",
            "language": "ar",
            "text": "اجتمع المهندس خالد العتيبي مع سارة الحربي في جدة بتاريخ 2026.",
            "expected_entities": ["خالد", "العتيبي", "سارة", "الحربي", "جدة"],
            "expected_numerals": ["2026"],
        },
        {
            "id": "edge-en-tech-01",
            "voice": "en",
            "variety": "en-technical",
            "language": "en",
            "text": "Run cargo test on the PostgreSQL migration branch before opening pull request 172.",
            "expected_entities": ["PostgreSQL"],
            "expected_numerals": ["172"],
        },
        {
            "id": "edge-en-numerals-01",
            "voice": "en",
            "variety": "en-numerals",
            "language": "en",
            "text": "Approve refund order 4821 for 145 dollars by March 18.",
            "expected_entities": ["March"],
            "expected_numerals": ["4821", "145", "18"],
        },
        {
            "id": "edge-ar-short-01",
            "voice": "ar",
            "variety": "ar-short-command",
            "language": "ar",
            "text": "احفظ الملف الآن.",
            "expected_entities": [],
            "expected_numerals": [],
        },
        {
            "id": "edge-en-short-01",
            "voice": "en",
            "variety": "en-short-command",
            "language": "en",
            "text": "Cancel the current run.",
            "expected_entities": [],
            "expected_numerals": [],
        },
        {
            "id": "edge-ar-long-01",
            "voice": "ar",
            "variety": "ar-long-utterance",
            "language": "ar",
            "text": (
                "أهلاً بكم في منصة ويسبرال لإدارة الصوت والذكاء المحلي. "
                "نعمل اليوم على تحسين دقة التعرف على الكلام باللغة العربية والفصحى واللهجات السعودية والخليجية والمصرية والشامية. "
                "كما نحافظ على الخصوصية الكاملة وتنفيذ النماذج محلياً بدون إرسال البيانات الصوتية إلى خدمات سحابية مدفوعة."
            ),
            "expected_entities": [],
            "expected_numerals": [],
        },
        {
            "id": "edge-en-long-01",
            "voice": "en",
            "variety": "en-long-utterance",
            "language": "en",
            "text": (
                "Welcome to the Wispral local voice intelligence platform. "
                "Today we are benchmarking speech recognition accuracy, punctuation stability, entity preservation, and memory efficiency "
                "across local quantized neural models without relying on any mandatory paid cloud APIs."
            ),
            "expected_entities": [],
            "expected_numerals": [],
        },
    ]

    entries: list[dict[str, Any]] = []
    synthesized_cache: dict[str, np.ndarray] = {}
    for spec in edge_specs:
        voice_path = ar_voice_path if spec["voice"] == "ar" else en_voice_path
        rel = f"audio/local_edge_suite/{spec['id']}.wav"
        dest = eval_dir / rel
        if dest.is_file() and not rebuild_edge:
            samples, dur = _read_wav_as_16k_float(dest)
        else:
            samples = synthesize_piper_16k(piper_bin, voice_path, spec["text"])
            dur = write_pcm16_wav(dest, samples, 16000)
        synthesized_cache[spec["id"]] = samples
        entries.append(
            {
                "id": spec["id"],
                "partition": "local_edge_suite",
                "evidence_class": "LOCAL_NEURAL_TTS_ROUNDTRIP",
                "dataset": f"piper_subprocess:{spec['voice']}_local",
                "license": edge_probe_license,
                "language": spec["language"],
                "variety": spec["variety"],
                "duration_s": dur,
                "relpath": rel,
                "sha256": sha256_file(dest),
                "reference_text": spec["text"],
                "expected_entities": spec["expected_entities"],
                "expected_numerals": spec["expected_numerals"],
            }
        )

    # Bilingual concatenated AR -> EN -> AR code-switch fixture
    cs_rel = "audio/local_edge_suite/edge-ar-en-codeswitch-01.wav"
    cs_dest = eval_dir / cs_rel
    if cs_dest.is_file() and not rebuild_edge:
        cs_samples, cs_dur = _read_wav_as_16k_float(cs_dest)
    else:
        p1 = synthesize_piper_16k(piper_bin, ar_voice_path, "افتح مشروع")
        p2 = synthesize_piper_16k(piper_bin, en_voice_path, "Ecra code review")
        p3 = synthesize_piper_16k(piper_bin, ar_voice_path, "وبعدها شغّل الاختبارات")
        pause = np.zeros(int(0.18 * 16000), dtype=np.float32)
        cs_samples = np.concatenate([p1, pause, p2, pause, p3])
        cs_dur = write_pcm16_wav(cs_dest, cs_samples, 16000)
    entries.append(
        {
            "id": "edge-ar-en-codeswitch-01",
            "partition": "local_edge_suite",
            "evidence_class": "LOCAL_NEURAL_TTS_ROUNDTRIP",
            "dataset": "piper_subprocess:ar+en_concat",
            "license": edge_probe_license,
            "language": "ar",
            "variety": "ar-en-codeswitch",
            "duration_s": cs_dur,
            "relpath": cs_rel,
            "sha256": sha256_file(cs_dest),
            "reference_text": "افتح مشروع Ecra code review وبعدها شغّل الاختبارات",
            "expected_entities": ["code", "review"],
            "expected_numerals": [],
        }
    )

    # Noise robustness fixtures (20 dB and 10 dB SNR)
    noise_sources = [
        ("edge-ar-saudi-01", 20.0, 101),
        ("edge-ar-saudi-01", 10.0, 102),
        ("edge-en-tech-01", 20.0, 201),
        ("edge-en-tech-01", 10.0, 202),
    ]
    for base_id, snr_db, seed in noise_sources:
        base_entry = next(e for e in entries if e["id"] == base_id)
        noisy = add_noise_at_snr(synthesized_cache[base_id], snr_db, seed)
        cid = f"{base_id}-snr{int(snr_db)}"
        rel = f"audio/local_edge_suite/{cid}.wav"
        dest = eval_dir / rel
        if dest.is_file() and not rebuild_edge:
            _, dur = _read_wav_as_16k_float(dest)
        else:
            dur = write_pcm16_wav(dest, noisy, 16000)
        entries.append(
            {
                "id": cid,
                "partition": "local_edge_suite",
                "evidence_class": "LOCAL_NOISY_FIXTURE",
                "dataset": "piper_subprocess+additive_noise",
                "license": edge_probe_license,
                "language": base_entry["language"],
                "variety": f"{base_entry['variety']}:snr{int(snr_db)}",
                "duration_s": dur,
                "relpath": rel,
                "sha256": sha256_file(dest),
                "reference_text": base_entry["reference_text"],
                "expected_entities": base_entry["expected_entities"],
                "expected_numerals": base_entry["expected_numerals"],
            }
        )

    # Silence hallucination fixtures (exact silence & -60 dBFS room noise)
    rng = np.random.default_rng(777)
    silence_specs = [
        ("edge-silence-zero-01", "silence-zero", np.zeros(3 * 16000, dtype=np.float32)),
        (
            "edge-silence-ambient-01",
            "silence-ambient-neg60dbfs",
            (rng.normal(0.0, 0.001, size=3 * 16000)).astype(np.float32),
        ),
    ]
    for cid, variety, s_arr in silence_specs:
        rel = f"audio/local_edge_suite/{cid}.wav"
        dest = eval_dir / rel
        dur = write_pcm16_wav(dest, s_arr, 16000)
        entries.append(
            {
                "id": cid,
                "partition": "local_edge_suite",
                "evidence_class": "LOCAL_SILENCE_HALLUCINATION_PROBE",
                "dataset": "synthetic_silence",
                "license": "Apache-2.0",
                "language": "ar",
                "variety": variety,
                "duration_s": dur,
                "relpath": rel,
                "sha256": sha256_file(dest),
                "reference_text": "",
                "expected_entities": [],
                "expected_numerals": [],
            }
        )

    return entries


def prepare_all(
    models_dir: Path,
    *,
    piper_bin: Path | None = None,
    rebuild_edge: bool = False,
) -> dict[str, Any]:
    models_dir = models_dir.resolve()
    eval_dir = models_dir / "fixtures" / "w14_arabic_eval"
    eval_dir.mkdir(parents=True, exist_ok=True)

    weights = ensure_mit_weights(models_dir)
    entries: list[dict[str, Any]] = []

    # DEV partition (used ONLY for decode configuration selection)
    _add_public_entries(
        entries,
        eval_dir,
        dataset="google/fleurs",
        config="ar_eg",
        split="validation",
        partition="dev",
        language="ar",
        variety="ar-EG",
        license_name="CC-BY-4.0",
        offset=0,
        length=12,
        id_prefix="dev-fleurs-ar-eg",
    )
    _add_public_entries(
        entries,
        eval_dir,
        dataset="MBZUAI/ClArTTS",
        config="default",
        split="train",
        partition="dev",
        language="ar",
        variety="ar-MSA-Classical",
        license_name="CC-BY-4.0",
        offset=0,
        length=6,
        id_prefix="dev-clartts-ar",
    )
    _add_public_entries(
        entries,
        eval_dir,
        dataset="mohammedaly22/lahgtna-levantine-tts",
        config="default",
        split="train",
        partition="dev",
        language="ar",
        variety="ar-Levantine",
        license_name="CC-BY-4.0",
        offset=0,
        length=6,
        id_prefix="dev-lahgtna-lev",
    )
    _add_public_entries(
        entries,
        eval_dir,
        dataset="google/fleurs",
        config="en_us",
        split="validation",
        partition="dev",
        language="en",
        variety="en-US",
        license_name="CC-BY-4.0",
        offset=0,
        length=6,
        id_prefix="dev-fleurs-en-us",
    )

    # HELD-OUT TEST partition (never tuned on; evaluated once with locked config)
    # Note: google/fleurs test split parquets exceed HF Datasets Server's 300MB row-group scan limit,
    # so we take a strictly non-overlapping held-out slice (offset>=100) from validation alongside ClArTTS test & Lahgtna offset>=200.
    _add_public_entries(
        entries,
        eval_dir,
        dataset="google/fleurs",
        config="ar_eg",
        split="validation",
        partition="held_out_test",
        language="ar",
        variety="ar-EG",
        license_name="CC-BY-4.0",
        offset=100,
        length=20,
        id_prefix="test-fleurs-ar-eg",
    )
    _add_public_entries(
        entries,
        eval_dir,
        dataset="MBZUAI/ClArTTS",
        config="default",
        split="test",
        partition="held_out_test",
        language="ar",
        variety="ar-MSA-Classical",
        license_name="CC-BY-4.0",
        offset=0,
        length=12,
        id_prefix="test-clartts-ar",
    )
    _add_public_entries(
        entries,
        eval_dir,
        dataset="mohammedaly22/lahgtna-levantine-tts",
        config="default",
        split="train",
        partition="held_out_test",
        language="ar",
        variety="ar-Levantine",
        license_name="CC-BY-4.0",
        offset=200,
        length=12,
        id_prefix="test-lahgtna-lev",
    )
    _add_public_entries(
        entries,
        eval_dir,
        dataset="google/fleurs",
        config="en_us",
        split="validation",
        partition="held_out_test",
        language="en",
        variety="en-US",
        license_name="CC-BY-4.0",
        offset=100,
        length=12,
        id_prefix="test-fleurs-en-us",
    )

    # LOCAL EDGE SUITE (entities, numerals, Gulf/Saudi/EG/Lev/Med/Tech, noise, silence, short/long)
    resolved_piper = piper_bin or (Path(sys.executable).parent / ("piper.exe" if os.name == "nt" else "piper"))
    entries.extend(_build_local_edge_suite(models_dir, eval_dir, resolved_piper, rebuild_edge=rebuild_edge))

    manifest = {
        "schema_version": "wispral.w14_eval_manifest.v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "frozen_000b2_untouched": True,
        "weights": weights,
        "partitions": {
            "dev": sum(1 for e in entries if e["partition"] == "dev"),
            "held_out_test": sum(1 for e in entries if e["partition"] == "held_out_test"),
            "local_edge_suite": sum(1 for e in entries if e["partition"] == "local_edge_suite"),
        },
        "total_clips": len(entries),
        "entries": entries,
    }
    manifest_path = eval_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage Wave 14 authorized weights and eval corpus.")
    default_models = Path(__file__).resolve().parents[2] / "models"
    default_piper = Path(sys.executable).parent / ("piper.exe" if os.name == "nt" else "piper")
    parser.add_argument("--models-dir", type=Path, default=default_models)
    parser.add_argument("--piper-bin", type=Path, default=default_piper)
    parser.add_argument("--rebuild-edge", action="store_true")
    args = parser.parse_args()
    manifest = prepare_all(args.models_dir, piper_bin=args.piper_bin, rebuild_edge=args.rebuild_edge)
    print(
        json.dumps(
            {
                "status": "W14_CORPUS_AND_WEIGHTS_READY",
                "total_clips": manifest["total_clips"],
                "partitions": manifest["partitions"],
                "ct2_models": list(manifest["weights"]["ctranslate2"].keys()),
                "ggml_models": list(manifest["weights"]["ggml"].keys()),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
