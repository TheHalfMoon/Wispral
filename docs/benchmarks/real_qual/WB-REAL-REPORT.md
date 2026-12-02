# WB-REAL — Wispral Ecosystem Real-Hardware & Competitive Qualification Report

**Generated:** `2026-12-02T03:58:19Z`
**Schema:** `wispral.wb_real_summary.v1`
**Machine-Readable Summary:** [`docs/benchmarks/real_qual/wb-real-summary.json`](./wb-real-summary.json)
**Evidence Policy:** `AGENTS.md §3 — MEASURED_LOCAL_HARDWARE vs RELEASE_GATE_TARGET (NOT_MEASURED)`

> [!IMPORTANT]
> Every metric below is aggregated verbatim from local-hardware qualification runs across zero-cost offline weights (`faster-whisper-tiny`/`base`, `ggml-tiny`, `piper`), real local WASAPI/WebRTC/SIP-SRTP loopback harnesses, Chromium Playwright journeys, and cross-platform CI suites. Unrun external panels (`000B2` frozen corpus, blinded human MOS listening, live PSTN trunks, live production CSAT, live room-mic dictation, and external competitor head-to-head runs) remain explicitly flagged `RELEASE_GATE_TARGET (NOT_MEASURED)`.

---

## 1. Qualified Repository Revisions & License Isolation

| Repository | Pillar(s) | License | Baseline / Qualified `main` SHA | Code Copied Across License Boundaries |
| --- | --- | --- | --- | --- |
| `TheHalfMoon/Wispral` | `Wispral Core, Wispral Connect, Klaint, Omalla, Governance` | `Apache-2.0` | `c4977ad6557974b84ce047d45453916ae6157790` | `false` |
| `TheHalfMoon/wisprside` | `WisprSide Desktop Voice Productivity Application` | `MIT` | `b51e8fb8603f4e2f2c1bf1ecc5838549d8f7ad73` | `false` |
| `TheHalfMoon/wisprstudio` | `WisprStudio Isolated Audio & Voice Production Application` | `AGPL-3.0-only` | `24fab8404fd0771305eeac73737bc8732df9b07b` | `false` |

- **Source Artifact Digests Verified:** Core (`9ef91b02b2d0...`), Klaint (`d584f33f61fe...`), Omalla (`10a15a352261...`), WisprSide (`302d8812d756...`), WisprStudio (`50626d09105c...`).

---

## 2. Per-Pillar Real-Hardware Qualification Results

### 2.1 Wispral Core & Connect (`TheHalfMoon/Wispral`, `Apache-2.0`)

| Metric / Suite | Observed Value | Evidence Classification |
| --- | --- | --- |
| `wispral benchmark` (`5` suites) | `PASS` (`260.09 ms` wall) | `MEASURED_LOCAL_HARDWARE` |
| `wispral doctor --json` | `healthy` (cold `329.78 ms`, warm p50 `38.88 ms`, p95 `42.84 ms`) | `MEASURED_LOCAL_HARDWARE` |
| `faster-whisper-tiny` (`ctranslate2-cpu-int8`) | EN human WER `0.1154`, AR human WER `0.6118`, warm p50 `471.84 ms`, peak RSS `153.15 MB` | `MEASURED_LOCAL_HARDWARE` |
| `faster-whisper-base` (`ctranslate2-cpu-int8`) | EN human WER `0.0958`, AR human WER `0.3889`, warm p50 `817.74 ms`, peak RSS `197.81 MB` | `MEASURED_LOCAL_HARDWARE` |
| `MCP stdio` neural roundtrip (`6` tools) | Wall `5209.38 ms`, peak RSS `227.88 MB`, WER `0.2857` | `MEASURED_LOCAL_HARDWARE` |

### 2.2 WisprSide (`TheHalfMoon/wisprside`, `MIT`)

| Metric / Gate | Observed Value | Evidence Classification |
| --- | --- | --- |
| Native `transcribe-rs` C++ / `ggml-tiny.bin` (`10` clips) | EN human mean WER `0.1007`, AR FLEURS WER `0.6146` (CER `0.2134`), warm p50 `8189.5 ms`, p95 `11356.0 ms`, peak RSS `203.67 MB` | `MEASURED_LOCAL_HARDWARE` |
| Compute Backend Speedup (`en-human-01`) | CPU `8092 ms` (`0.724x` real-time) vs `Vulkan0` `541 ms` (`10.823x` real-time, RSS `222.22 MB`) | `MEASURED_LOCAL_HARDWARE` |
| Rust & WASAPI Qualification | `cargo test --lib` `346 passed` (`0 failed`, `18 ignored`), WASAPI `in=1/out=1` (`allowed`) | `MEASURED_LOCAL_HARDWARE` |
| Frontend, Translations & Playwright E2E | `5` Playwright E2E tests passed; lint/build/catalog/translations/keyboard all `ok=true` | `MEASURED_LOCAL_HARDWARE` |

### 2.3 WisprStudio (`TheHalfMoon/wisprstudio`, `AGPL-3.0-only`)

| Metric / Gate | Observed Value | Evidence Classification |
| --- | --- | --- |
| Real Piper Neural TTS + `faster-whisper-base` Roundtrip (`8` clips) | EN WER `0.1159` (CER `0.033`), AR WER `0.1056` (CER `0.0262`), peak RSS `606.43 MB` | `AUTOMATED_SUPPLEMENTARY_NOT_HUMAN_MOS` |
| Production Watermark (`wispral-qim-v1`) | `8` clips verified, carrier SNR `56.09 dB`, tamper fail-closed `True` | `MEASURED_LOCAL_HARDWARE` |
| Consent Ledger, Provenance, Lexicon, Smart Fit, Diarization, Store | Grant epoch `0 -> 1` (purged `1`), provenance verified `True`, Smart Fit `15.2866 s`, diarization `2` anonymous speakers (`identity_verified=False`), `.bak` crash recovery `True` | `MEASURED_LOCAL_HARDWARE` |
| UI, Locales & Cross-Platform Suites | `22` locales (`1923` keys), `11` Chromium routes (`0` page/console/5xx errors), `186` Python CI tests (`0 skipped`) | `MEASURED_LOCAL_HARDWARE` + Ubuntu CI |

### 2.4 Klaint (`TheHalfMoon/Wispral` `services/klaint/`, `Apache-2.0`)

| Metric / Gate | Observed Value | Evidence Classification |
| --- | --- | --- |
| `tau2` External ERP DB-State Simulation (`tau2-external-erp-db-state-sha256`) | `36/36 PASS` across `6` varieties (`ar-EG, ar-Gulf, ar-Levantine, ar-MSA, ar-en-codeswitch, en`), `synthetic_disclosure=True` | `MEASURED_LOCAL_HARDWARE_AND_SYNTHETIC_ERP` |
| Resolution, Safety & Latency Metrics | `verified_resolution_rate=1.0`, `incorrect_action_rate=0.0`, `false_commitment_rate=0.0`, `duplicate_mutation_rate=0.0`, `cross_tenant_violation_count=0`, turn p50 `61.84 ms` / p95 `174.71 ms` | `MEASURED_LOCAL_HARDWARE_AND_SYNTHETIC_ERP` |
| Studio + Widget Playwright RTL UI | `all_ui_checks_passed=True`, 8-stage Why panel `True`, audit chain `True`, `zero_fabricated_csat=True`, errors `0`/`0` | `MEASURED_LOCAL_HARDWARE` |

### 2.5 Omalla (`TheHalfMoon/Wispral` `services/omalla/`, `Apache-2.0`)

| Metric / Gate | Observed Value | Evidence Classification |
| --- | --- | --- |
| Real Voice-to-Voice WebSocket Duplex (EN & AR) | EN `T2` halt `0.72 ms` (`0.1333` TTS-RT WER), AR `T2` halt `0.58 ms` (`0.1667` TTS-RT WER, `0.0299` CER), `0` clipped samples | `MEASURED_LOCAL_HARDWARE` |
| Real Human Public Clips over Live WS (`4` clips) | EN WER `0.0588–0.2727`; AR FLEURS WER `0.7222–0.7333` (CER `0.1404–0.2424`) via `FasterWhisperStt (faster-whisper tiny int8 local_files_only=True)` | `MEASURED_LOCAL_HARDWARE` |
| WebRTC ICE-lite/STUN/SRTP & SIP/SRTP Loopback | WebRTC `iceState=connected`, first frame `2065.83 ms`; SIP `34.84 ms` RTT (`25/25` frames, `udp-srtp-aes_cm_128_hmac_sha1_80`, DTMF deduped `5, #`) | `MEASURED_LOCAL_HARDWARE` |
| Concurrency, PLC Sweep, Studio UI & SDKs | `12` concurrent mixed sessions (`92.29 ms`), 2%/5%/10% loss PLC verified, `8` Studio views (`0` errors), TS/Py/Rust SDKs verified | `MEASURED_LOCAL_HARDWARE` |

---

## 3. Architectural Competitive Capability Matrix (Honest Boundary)

| Pillar | Category Targets | Verified Local Capabilities | External Head-to-Head Runs |
| --- | --- | --- | --- |
| `WisprSide` | Wispr Flow, Superwhisper, VoiceInk, Handy | Local offline native C++/Vulkan0+CPU ASR (0.1007 EN WER; 10.823x real-time Vulkan0 throughput on en-human-01 vs 0.724x CPU), WASAPI capture (1 in/1 out), 346 Rust lib tests (covering session-bound UIA, clipboard paste, 6 writing modes, Arabic proclitics & terminal safety), 5 Playwright UI E2E checks | `RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/binary runs performed)` |
| `WisprStudio` | Commercial Voice & Dubbing Studios | AGPL-3.0-only self-hosted Piper TTS EN (0.1159 WER / 0.033 CER) & AR (0.1056 WER / 0.0262 CER), wispral-qim-v1 watermarking (56.09 dB carrier SNR), Ed25519 consent ledger (2 events, instant revocation epoch 1, export provenance verified=True), 22 locales, 11 Chromium routes (0 errors) | `RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/MOS runs performed)` |
| `Klaint` | Decagon, Parloa, Lorikeet | tau2-external-erp-db-state-sha256 against ExternalBusinessSystemServer(loopback-http+external-sqlite-wal): 36/36 tau2 scenarios PASS across 6 EN/AR varieties (verified_resolution_rate=1.0, incorrect_action_rate=0.0, false_commitment_rate=0.0, cross_tenant_violation_count=0), Studio+Widget RTL UI passed (0 fabricated CSAT) | `RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/production CX runs performed)` |
| `Omalla` | Vapi, Programmable Voice-Agent Platforms | Apache-2.0 self-hosted V2V WebSocket (EN 0.72 ms / AR 0.58 ms T2 barge-in halt), WebRTC ICE-lite/STUN/SRTP (2065.83 ms first frame), 127.0.0.1 SIP/SRTP loopback (34.84 ms RTT, udp-srtp-aes_cm_128_hmac_sha1_80), 12 mixed sessions (92.29 ms), 2%/5%/10% PLC sweep, TS + Py + Rust SDKs, 8 Studio views (0 errors) | `RELEASE_GATE_TARGET (NOT_MEASURED — no external competitor API/paid PSTN trunk runs performed)` |

---

## 4. Explicit Release-Gate Boundaries (`NOT_MEASURED`)

| Gate Key | Status |
| --- | --- |
| `frozen_000b2_corpus` | `RELEASE_GATE_TARGET (FROZEN — NOT EXECUTED)` |
| `human_mos_listening_evaluation` | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| `live_paid_pstn_carriers` | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| `production_csat` | `RELEASE_GATE_TARGET (NOT_MEASURED — requires real customer interactions)` |
| `live_human_room_mic_dictation_panel` | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| `live_cross_app_desktop_typing_study` | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| `external_competitor_head_to_head_runs` | `RELEASE_GATE_TARGET (NOT_MEASURED — zero external commercial API or competitor binary runs performed)` |
