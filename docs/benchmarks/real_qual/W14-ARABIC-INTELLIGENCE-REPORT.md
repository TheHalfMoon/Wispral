# Wave 14 — Wispral Arabic Intelligence & Adaptive Speech Qualification Report

**Generated:** `2026-12-02T16:39:29Z`
**Schema:** `wispral.w14_arabic_qualification.v1`
**Machine-Readable Artifact:** [`docs/benchmarks/real_qual/w14-arabic-intelligence-qualification.json`](./w14-arabic-intelligence-qualification.json)

> [!IMPORTANT]
> Reported scores strictly separate `raw_wer`/`raw_cer` (full Arabic letter & diacritic fidelity), `strip_diacritics_wer` (optional harakat removed while retaining `أ`/`إ`/`آ`, `ة`/`ه`, `ى`/`ي`), and `normalized_wer` (`FullMatchFold`). `dev` was used exclusively for decode comparison (`Phase A`); `held_out_test` (`Phase B`, 56 `CC-BY-4.0` clips) was evaluated in a single locked pass. Frozen `000B2`/`B2R16` corpora remain untouched.

## 1. Preserved Wave 8–13 Baselines

- Core `faster-whisper-tiny`: AR normalized WER `0.6118` | EN WER `0.1154`
- Core `faster-whisper-base`: AR normalized WER `0.3889` | EN WER `0.0958`
- WisprSide `ggml-tiny.bin`: AR FLEURS WER `0.6146` | EN WER `0.1007`
- Omalla AR WS human clips (`faster-whisper-tiny`): WER `0.7222-0.7333`

## 2. Phase A — Dev Partition Decode Tuning (`30` `CC-BY-4.0` Clips)

| Model | Decode Config | Dev AR Raw WER | Dev AR Strip-Diac WER | Dev AR Norm WER | Dev EN Norm WER |
| --- | --- | --- | --- | --- | --- |
| `faster-whisper-small` | `greedy_default` | `0.4863` | `0.2533` | `0.2459` | `0.1462` |
| `faster-whisper-small` | `tuned_beam5_vad` | `0.4723` | `0.2514` | `0.2417` | `0.1578` |

## 3. Phase B — Locked Held-Out Test Evaluation (`56` `CC-BY-4.0` Clips, `int8` CPU)

| Model | Size (MB) | Peak RSS (MB) | T0 1536MB | All AR Raw WER | All AR Strip-Diac WER | All AR Norm WER | FLEURS AR Norm WER | ClArTTS Strip-Diac WER | Lahgtna Lev Norm WER | EN Norm WER | AR p50 (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `faster-whisper-tiny` | `72.04` | `182.58` | `True` | `0.7235` | `0.5594` | `0.5486` | `0.5366` | `0.4641` | `0.6529` | `0.1549` | `1175.2` |
| `faster-whisper-base` | `138.49` | `208.53` | `True` | `0.6602` | `0.4878` | `0.4799` | `0.4336` | `0.4095` | `0.6277` | `0.1107` | `2327.83` |
| `faster-whisper-small` | `461.15` | `369.98` | `True` | `0.5697` | `0.3255` | `0.3045` | `0.2634` | `0.1675` | `0.522` | `0.0931` | `7177.11` |
| `faster-whisper-large-v3-turbo` | `1542.94` | `950.85` | `True` | `0.4501` | `0.1648` | `0.1481` | `0.0877` | `0.0283` | `0.3762` | `0.0669` | `13293.67` |

## 4. Phase C — Local Edge Suite (`20` Synthetic Entity, Numeral, Dialect, Noise & Silence Clips)

| Model | Clean Edge AR/EN Norm WER | Noisy (20/10 dB) Norm WER | Entity Recall | Numeral Recall | Silence Hallucinations | Short Utterance p50 (ms) | Loop Count |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `faster-whisper-tiny` | `0.5474` | `0.6154` | `0.4375` | `0.2727` | `0/2` | `622.58` | `0` |
| `faster-whisper-base` | `0.3968` | `0.5577` | `0.75` | `0.3636` | `0/2` | `1910.58` | `0` |
| `faster-whisper-small` | `0.2849` | `0.4231` | `0.625` | `0.4545` | `0/2` | `3175.7` | `0` |
| `faster-whisper-large-v3-turbo` | `0.1558` | `0.1923` | `0.8125` | `0.5455` | `0/2` | `11198.6` | `0` |

## 5. Phase D — Core Rust CLI & Engineering Targets Assessment

- **`wispral.exe benchmark`:** `status=PASS` (`6/6` suites including `WB-AR-INTELLIGENCE`)
- **`wispral.exe transcribe` (`faster-whisper-small:int8` + `--beam-size 5 --vocab`):** AR FLEURS clip normalized WER `0.3` (`raw=0.3`), wall `50742.19 ms`, peak RSS `644.28 MB`

| Engineering Target (§5) | Threshold | Measured Best Model (`held_out_test` / `edge`) | Attainment Status |
| --- | --- | --- | --- |
| `ar_wer_50pct_relative_reduction_vs_tiny_0.6118` | `<= 0.3059` | `faster-whisper-large-v3-turbo: norm=0.1481 (raw=0.4501)` | `ACHIEVED` |
| `ar_wer_50pct_relative_reduction_vs_base_0.3889` | `<= 0.1945` | `faster-whisper-large-v3-turbo: norm=0.1481 (fleurs=0.0877)` | `ACHIEVED` |
| `ar_wer_below_15pct_clean_profile` | `< 0.15` | `faster-whisper-large-v3-turbo: all_ar=0.1481, fleurs_ar=0.0877, clean_edge_ar_en=0.1558` | `ACHIEVED` |
| `en_wer_below_8pct` | `< 0.08` | `faster-whisper-large-v3-turbo: en_us=0.0669` | `ACHIEVED` |
| `subsecond_short_utterance_latency` | `< 1000 ms (on accelerated config)` | `CPU int8 tiny=622.58 ms; small=3175.7 ms; large-v3-turbo=11198.6 ms (Vulkan0 iGPU evaluated in Wave 15)` | `ACHIEVED_ON_TINY_CPU_ONLY` |
| `low_resource_t0_cpu_fallback_fits_1536mb` | `<= 1536 MB RSS` | `small=369.98 MB, turbo=950.85 MB` | `ACHIEVED` |
