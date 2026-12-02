# WispralBench — Ecosystem Measurement & Qualification Report

**Generated:** `2026-11-27`
**Methodology Contract:** [`docs/benchmarks/WISPRALBENCH.md`](./WISPRALBENCH.md)
**Machine-Readable Artifact:** [`docs/benchmarks/wispralbench-latest.json`](./wispralbench-latest.json)
**Wave 8–13 Real-Hardware Qualification (`WB-REAL`):** [`docs/benchmarks/real_qual/WB-REAL-REPORT.md`](./real_qual/WB-REAL-REPORT.md) | [`docs/benchmarks/real_qual/wb-real-summary.json`](./real_qual/wb-real-summary.json)
**Authority:** [`AGENTS.md`](../../AGENTS.md) §3 ("Proof before done") & [`CONSTITUTION.md`](../../CONSTITUTION.md) v2.0.0

---

## 1. Host Environment & Toolchain

All local harness measurements in this report were executed on a single consumer laptop without discrete GPU inference or external paid APIs:

| Property | Recorded Value |
| --- | --- |
| **CPU** | `13th Gen Intel(R) Core(TM) i5-13420H` |
| **System RAM** | `15.7 GB` |
| **OS** | `Microsoft Windows 11 Home` (`10.0.26300`, `x86_64`) |
| **Rust Toolchain** | `rustc 1.100.0 (0ef1bc386 2026-11-09)` / `cargo 1.100.0` |
| **Node.js** | `v24.19.0` (built-in `node:sqlite` `DatabaseSync`) |
| **Python** | `Python 3.14.7` (local harness) + `Python 3.12` (Ubuntu GitHub Actions CI) |
| **Bun** | `1.4.4` |
| **Code Review CLI** | `open-code-review v1.14.4 (d4f568f7) windows/amd64` |

### Qualified Repository Revisions

| Repository | Pillar(s) | License | Qualified `main` SHA |
| --- | --- | --- | --- |
| `TheHalfMoon/Wispral` | `Wispral Core`, `Wispral Connect`, `Klaint`, `Omalla` | `Apache-2.0` | `dbd79d49f609dee1f6804087ac03e117267cbb32` |
| `TheHalfMoon/wisprside` | `WisprSide` | `MIT` | `b27e23ee2296cee4b763031036af85d7ba0ce084` |
| `TheHalfMoon/wisprstudio` | `WisprStudio` | `AGPL-3.0-only` | `10fba0c6a33a3870f462dfad830c6e4ca22590b4` |

---

## 2. Pillar 1 — `Wispral Core` & `Wispral Connect` (`wispral benchmark`)

**Evidence Class:** `MEASURED_LOCAL_HARNESS` (`20/20` cases `PASS`, `154/154` JSON Schema & JCS conformance cases `PASS`).

| Suite ID | Cases | Cold (`µs`) | Warm `p50` (`µs`) | Warm `p95` (`µs`) | Verified Contract |
| --- | --- | --- | --- | --- | --- |
| `WB-AR` | `6/6 PASS` | `771` | `396` | `422` | MSA, Saudi/Gulf, Egyptian, Levantine, `للـ pull request` proclitic binding, Arabic-Indic digits (`٠-٩`), and `FSI..PDI` bidi isolation. |
| `WB-CONTRACTS-CRYPTO` | `4/4 PASS` | `63,305` | `47,579` | `68,602` | RFC 8785 JCS UTF-16 code-unit key canonicalization, IEEE-754 float rejection, and Ed25519 detached signature verification. |
| `WB-SECURITY-RESOURCE` | `5/5 PASS` | `8,352` | `7,756` | `10,169` | Sentrdel policy narrowing lattice, preflight DoS guard, secret redaction, and `T0LowResourceCpu` (`1536 MB`) OS lease cap. |
| `WB-AUDIO-LIVE` | `5/5 PASS` | `6,093` | `6,320` | `13,018` | `24 kHz -> 16 kHz` resample, WAV + G.711 (`PCMU`/`PCMA`) codecs, VAD endpointing, Formant TTS/STT round-trip, and `SI-4` sink-confirmed `T2` barge-in. |

---

## 3. Pillar 2 — `WisprSide` (`TheHalfMoon/wisprside`)

**Evidence Class:** `MEASURED_LOCAL_HARNESS` + Ubuntu GitHub Actions CI (`code-quality`, `playwright`, `rust-tests`).

| Metric / Gate | Result | Notes |
| --- | --- | --- |
| **Rust Unit & Integration Suite** | `341 passed, 0 failed` (Windows) / `346 passed, 18 ignored` (Ubuntu CI) | Covers session-bound UIA + `WM_RENDERFORMAT` `paste_tx` (`SD-1`), 6 writing modes, 8 app profiles, Arabic proclitic lexicon, fail-closed personal memory, and ACP 5.0 cancellation (`SD-2`). |
| **Playwright E2E Suite** | `3/3 passed` | Verifies `[data-testid="wisprside-intelligence-panel"]`, Terminal `auto_submit = false` safety floor, `Command` & `Aside` modes, `ASK -> ALLOW` agent confirmation, and snippet/memory wipe. |
| **Localization Parity** | `26 locales` (`719` keys) | `100%` key parity verified via `bun run check:translations` (`ar` RTL included). |
| **Warm Harness Execution (`cargo test --lib`)** | `1.96 s – 2.88 s` | Incremental warm execution for `writing_modes`, `agent_control`, and `audio_toolkit::text` suites (cold compile + test `172.66 s`). |

---

## 4. Pillar 3 — `WisprStudio` (`TheHalfMoon/wisprstudio`)

**Evidence Class:** `MEASURED_LOCAL_HARNESS` + GitHub Actions CI (`AGPL-3.0-only` strictly isolated).

| Metric / Gate | Result | Notes |
| --- | --- | --- |
| **Invisible Watermark (`wispral-qim-v1`) SNR** | `64.63 dB` | Pure-DSP spread-spectrum QIM watermark well above transparency threshold; survives multi-chunk (>30 s) boundaries and 16/24/32-bit WAV round-trips. |
| **2s 24 kHz Watermark + Ed25519 Sidecar Export** | `65.24 ms` | Atomic write of watermarked `.wav` + domain-separated (`wispral:export_provenance:v1:`) `.provenance.json` sidecar. |
| **2s 24 kHz Provenance & Watermark Verification** | `33.75 ms` | Cryptographic Ed25519 signature + embedded QIM payload extraction & match. |
| **Ed25519 Voice Consent Grant** | `78.17 ms` | Append-only `consent_ledger.jsonl` with 4-point `consent_epoch` verification and instant active-render revocation. |
| **Qualification & Packaging Suites** | `213 passed, 2 skipped` CI pytest (`35/35` in `test_wisprstudio_qualification.py`, `14/14` in `test_wisprstudio_st1_foundation.py`), `22/22` locales, `13/13` packaging tests | Includes 21-case Smart Fit input guard, Arabic proclitic pronunciation overrides (`>=3`-letter stem floor), and `uv lock --check`. |

---

## 5. Pillar 4 — `Klaint` (`services/klaint/`)

**Evidence Class:** `MEASURED_LOCAL_HARNESS` + Ubuntu GitHub Actions CI (`klaint` job).

| Metric / Gate | Result | Notes |
| --- | --- | --- |
| **`klaint doctor --json`** | `PASS` (`1,070.9 ms`) | Verifies SQLite WAL + FTS5, JCS float rejection, out-of-process `klaint-broker` Ed25519 handshake, EN/AR Commitment Output Gate, SHA-256 Audit hash chain, and Studio/Widget assets. |
| **`tau2` DB-State-Hash Simulation (`klaint simulate`)** | `11/11 PASS` (`1,430.83 ms`) | Covers English, Arabic MSA (`ar-MSA`), Saudi/Gulf (`ar-Gulf`), Egyptian (`ar-EG`), Levantine (`ar-Lev`), code-switching, prompt-injection defense, over-cap `>5000` cent escalation, unbacked commitment blocking, and Chatwoot human-takeover epoch preemption (`synthetic_disclosure = true`). |
| **Security & Resolution Pytest Suite** | `24/24 passed` | Covers `C1..C16` broker forgery/replay/expiry/cross-tenant negative tests, `UNKNOWN -> reconcile_probe` crash recovery, 4-eyes SOP approval, and Cited Tenant-ACL FTS5+RRF RAG. |

---

## 6. Pillar 5 — `Omalla` (`services/omalla/`)

**Evidence Class:** `MEASURED_LOCAL_HARNESS` + Ubuntu GitHub Actions CI (`omalla` job).

| Metric / Gate | Result | Notes |
| --- | --- | --- |
| **`omalla doctor --json`** | `1,733.46 ms` | Verifies Node `24.19.0`, platform, data directory, local speech adapter, and zero-cost operation without mandatory BYOK credentials. |
| **Realtime Duplex + SIP/SRTP Loopback Suite** | `9/9 PASS` (`2,363.87 ms`) | `BoundedJitterBuffer` (`4.45 ms`), 20 ms `OutboundAudioPacer` (`6.31 ms`), `OM-T8` sink-confirmed `T2` `clear.ack` (`24.05 ms`), live `/v1/realtime/ws` + WebRTC ICE-lite/STUN/SRTP (`838.79 ms`), SRTP `AES_CM_128_HMAC_SHA1_80` + padded RTP (`20.51 ms`), RFC 4733 DTMF dedup (`1.40 ms`), and full `127.0.0.1` UDP + `sips:` TLS `REGISTER -> INVITE -> 200 OK -> ACK -> SRTP -> REFER -> BYE` (`145.91 ms`). |
| **Full TS + OpenAPI + SDK Suites** | `84/84` TS, `17/17` Py, `5/5` Rust | `58` Fastify OpenAPI paths (`74` operations) verified, `72` production npm packages license-audited (`0` disallowed licenses). |

---

## 7. Cross-Repo Identity, Attribution & License Isolation Census

Executed via [`scripts/identity_census.py`](../../scripts/identity_census.py) across `TheHalfMoon/Wispral`, `TheHalfMoon/wisprside`, and `TheHalfMoon/wisprstudio`:

- **License & `NOTICE` Integrity:** `PASS` across all 3 repositories (`Apache-2.0`, `MIT`, `AGPL-3.0-only`).
- **License Contamination Check (`AGPL-3.0` / `FSL-1.1-MIT` in `Wispral` or `wisprside`):** `PASS` (`0` hits).
- **WisprSide Donor Mirror & RCE Surface Removal (`blob.handy.computer`, `ExternalScript`, `transcription_hook.rs`):** `PASS` (`0` hits; `transcription_hook.rs` deleted).
- **WisprStudio Telemetry & Donor Endpoint Removal (`posthog.com`, `ingest.sentry.io`, `debpalash/VoiceStudio` in runtime/CI):** `PASS` (`0` hits).
- **Quiet Signal Design Token Unification (`#3E4BC9`, `#6340D0`, `#0B6E64` / `#1A64D6`, `#7E22CE`; Klaint Studio CSS `#1F7A65`):** `PASS` (`check_contrast.mjs` `100` WCAG contrast + `50` hue checks verified).

---

## 8. Evidence Scope & Honesty Boundary (`AGENTS.md` §3)

| Evaluation Dimension | Status | Evidence Classification |
| --- | --- | --- |
| Deterministic protocol, cryptographic, policy, DSP, Arabic normalization, and state-machine correctness | **ESTABLISHED** | `MEASURED_LOCAL_HARNESS` + GitHub Actions CI |
| Multi-tenant isolation (`Klaint` per-tenant SQLite + `klaint-broker`; `Omalla` `OM-T1..OM-T8`) | **ESTABLISHED** | `MEASURED_LOCAL_HARNESS` + GitHub Actions CI |
| Loopback WebRTC/WebSocket duplex barge-in (`T0..T6`) and `127.0.0.1` UDP/TLS SIP + RTP/SRTP call flows | **ESTABLISHED** | `MEASURED_LOCAL_HARNESS` + GitHub Actions CI |
| External multi-speaker public speech-recognition WER benchmarks (`000B2` frozen evaluation protocol) | **DEFERRED TO EXTERNAL CORPUS RUN** | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| Human Mean Opinion Score (MOS) double-blind listening panels for TTS/cloning | **NOT RUN** | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| Live third-party PSTN carrier interoperability over paid SIP trunks | **OPERATOR-SUPPLIED CREDENTIALS REQUIRED** | `RELEASE_GATE_TARGET (NOT_MEASURED)` |
| Live production customer-support CSAT / deflection rates | **SYNTHETIC `tau2` ONLY (`synthetic_disclosure = true`)** | `RELEASE_GATE_TARGET (NOT_MEASURED)` |

---

## 9. Wave 8–13 Real Local Hardware Qualification (`WB-REAL`) Addendum

Subsequent Waves 8–13 expanded the historical Wave 7 baseline above into full real-hardware local neural speech, external SQLite WAL ERP (`36/36` `tau2` scenarios), live WebSocket/WebRTC/SIP-SRTP duplex loopback, WASAPI/Vulkan0 native desktop, and Chromium UI qualification across all 3 ecosystem repositories:

- **Canonical Report & Summary:** [`WB-REAL-REPORT.md`](./real_qual/WB-REAL-REPORT.md) (`scripts/run_wb_real_benchmark.py --verify`) | [`wb-real-summary.json`](./real_qual/wb-real-summary.json)
- **Qualified Ecosystem Revisions Verified (`identity_census.py --require-all-repos`):**
  - `TheHalfMoon/Wispral` (`Apache-2.0`): baseline `main` `c4977ad6557974b84ce047d45453916ae6157790` — [`core-real-qualification.json`](./real_qual/core-real-qualification.json), [`klaint-real-qualification.json`](./real_qual/klaint-real-qualification.json), [`omalla-real-qualification.json`](./real_qual/omalla-real-qualification.json)
  - `TheHalfMoon/wisprside` (`MIT`): `main` `b51e8fb8603f4e2f2c1bf1ecc5838549d8f7ad73` — `docs/benchmarks/real_qual/wisprside-real-qualification.json` (in `TheHalfMoon/wisprside`)
  - `TheHalfMoon/wisprstudio` (`AGPL-3.0-only`): `main` `24fab8404fd0771305eeac73737bc8732df9b07b` — `docs/benchmarks/real_qual/wisprstudio-real-qualification.json` (in `TheHalfMoon/wisprstudio`)
- **Strict Boundaries Preserved:** Zero cross-license code copied; external competitor head-to-head runs, blinded human MOS listening evaluations, frozen `000B2` corpus decodes, paid PSTN trunk calls, live production CSAT, and live interactive human room-mic/desktop-typing studies remain `RELEASE_GATE_TARGET (NOT_MEASURED)`.
