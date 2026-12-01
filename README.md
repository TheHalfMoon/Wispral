<div align="center">

# Wispral

### Independent Voice Intelligence Ecosystem by Halfmoon

**Local-first voice typing · AI audio production · Verified customer resolution · Programmable real-time voice & telephony**

</div>

---

**Wispral** (built by **Halfmoon**) is a modular, zero-mandatory-cost voice intelligence platform spanning people, AI coding agents, creators, customer-experience teams, and telephony engineers.

Every product in the Wispral family runs **locally on user hardware** (`WisprSide`, `WisprStudio`) or **self-hosted on operator infrastructure** (`Klaint`, `Omalla`) without requiring a Wispral cloud account, mandatory paid AI inference, hosted desktop databases, or default telemetry.

## Official Product Family

| Pillar | Repository / Path | License | Role & Qualified Capabilities |
| --- | --- | --- | --- |
| **Wispral Core & Connect** | [`crates/wispral-*`](./crates/) | `Apache-2.0` | 12 Rust crates (`contracts`, `journal`, `policy`, `arabic`, `audio`, `adaptive`, `context`, `memory`, `speech`, `live`, `bench`, `cli`), `wispral` CLI, zero-listener `stdio` MCP server, and `WispralBench`. |
| **WisprSide** | [`TheHalfMoon/wisprside`](https://github.com/TheHalfMoon/wisprside) | `MIT` | Local-first cross-application voice typing, MTA UIA + `WM_RENDERFORMAT` target-bound delivery, 6 writing modes (`Dictation`, `Compose`, `Edit`, `Translate`, `Command`, `Aside`), 8 app profiles (`Terminal` auto-submit blocked), Arabic proclitic lexicon, fail-closed personal memory, and structured coding-agent control (`ACP` `stdio` + CLI adapters). |
| **WisprStudio** | [`TheHalfMoon/wisprstudio`](https://github.com/TheHalfMoon/wisprstudio) | `AGPL-3.0-only` *(strictly isolated)* | Local-first AI voice & audio production, permissive default TTS (`Kokoro` / `Piper`), pure-DSP offline watermarking (`wispral-qim-v1`, `64.63 dB` SNR) + Ed25519 `.provenance.json` sidecars, 4-point `consent_epoch` verification & instant revocation, `127.0.0.1` `stdin` launch auth, Smart Fit dubbing guard, and Arabic proclitic pronunciation overrides. |
| **Klaint** | [`services/klaint/`](./services/klaint/) | `Apache-2.0` | Self-hostable verified customer-resolution platform: out-of-process `klaint-broker` (Ed25519 single-use `<=60s` argument-bound capabilities, physical per-tenant SQLite WAL DBs, SHA-256 hash-chained Audit Log, idempotent Action Ledger), EN/AR Commitment Output Gate, 4-eyes Procedures compiler, 8-Stage Resolution Engine, Cited Tenant-ACL FTS5+RRF Knowledge, RTL/LTR Klaint Studio + `/widget`, and `tau2` DB-hash simulation (`11/11` scenarios). |
| **Omalla** | [`services/omalla/`](./services/omalla/) | `Apache-2.0` | Self-hostable programmable real-time voice-agent & telephony platform (`Node >=24` `node:sqlite` WAL): `OM-T1..OM-T8` multi-tenant/ANI/raw-webhook/pinned-DNS-SSRF/JCS-idempotency/outbound-policy hardening, full-duplex `/v1/realtime/ws` + WebRTC ICE-lite/STUN/SRTP + 20 ms pacer + jitter buffer + `T0..T6` telemetry, RFC 3261 UDP/TCP/TLS (`sips:`) SIP + RFC 3550 RTP + RFC 4733 DTMF + RFC 3711/4568 SRTP + `127.0.0.1` loopback simulator, Omalla Studio live console, and TS/Python/Rust SDKs. |

## Architecture Overview

```text
                       ┌───────────────────────────────────────────────┐
                       │                 Wispral Core                  │
                       │  contracts · journal · policy · arabic · dsp  │
                       │  adaptive · context · memory · speech · live  │
                       └───────┬───────────────────────────────┬───────┘
          Native Rust Crates   │                               │  JSON Schemas / JCS / Ed25519
      ┌────────────────────────┴─────┐                   ┌─────┴────────────────────────┐
      ▼                              ▼                   ▼                              ▼
┌───────────┐                  ┌───────────┐       ┌───────────┐                  ┌───────────┐
│ WisprSide │                  │  Wispral  │       │  Klaint   │◄──Voice Bridge──►│  Omalla   │
│  Desktop  │                  │  Connect  │       │ CX Engine │                  │ Telephony │
│   (MIT)   │                  │ (CLI/MCP) │       │(Apache-2) │                  │(Apache-2) │
└───────────┘                  └───────────┘       └───────────┘                  └───────────┘

                               ┌───────────────────────────────────┐
                               │     WisprStudio (AGPL-3.0-only)   │
                               │ Strictly isolated repo & runtime; │
                               │ consumes public JSON schemas only │
                               └───────────────────────────────────┘
```

## Quickstart & Health Checks

See [`QUICKSTART.md`](./QUICKSTART.md) for step-by-step local and self-hosted installation, zero-paid-service demo workspaces, and `doctor` verification commands across all five pillars:

```bash
# 1. Wispral Core & Connect (Rust)
cargo run -p wispral-cli -- doctor --json
cargo run -p wispral-cli -- benchmark

# 2. Klaint CX Platform (Python >=3.12)
python -m pip install -e "services/klaint[dev]"
klaint doctor --json
klaint simulate --json

# 3. Omalla Real-Time Voice & Telephony (Node >=22.6; Node 24 LTS recommended)
cd services/omalla && npm ci && npm run build
node packages/cli/dist/bin.js doctor --json
npm test
```

## Evidence Honesty & Qualification Status

Per [`AGENTS.md`](./AGENTS.md) §3 and [`CONSTITUTION.md`](./CONSTITUTION.md) Version 2.0.0, repository truth outranks narrative:

- **Qualified In-Repository (`MEASURED_LOCAL_HARNESS` + GitHub Actions CI):** All 12 `Wispral Core` crates, `WisprSide`, `WisprStudio`, `Klaint`, and `Omalla` have passed automated unit/integration/security suites, contract conformance (`154` cases), WCAG contrast verification (`check_contrast.mjs`), Alibaba `ocr` (`v1.14.4`) diff review, and fresh-context 4-bar PStack code reviews (`0 must-fix`). Full measurements are published in [`docs/benchmarks/WISPRALBENCH_REPORT.md`](./docs/benchmarks/WISPRALBENCH_REPORT.md) and [`docs/benchmarks/wispralbench-latest.json`](./docs/benchmarks/wispralbench-latest.json).
- **External Hardware / Corpus / Carrier Boundaries (`RELEASE_GATE_TARGET (NOT_MEASURED)`):** External multi-speaker public speech-recognition WER benchmarks (`000B2` remains frozen pending external corpus execution), human Mean Opinion Score (MOS) listening panels, live third-party PSTN carrier calls (requires operator SIP trunk/carrier credentials), and live production CSAT metrics are explicitly labeled `RELEASE_GATE_TARGET (NOT_MEASURED)` rather than fabricated from synthetic harnesses.

## Canonical Authority & Governance

Read in this order before modifying the ecosystem:

1. [`AGENTS.md`](./AGENTS.md) — repository engineering and evidence rules
2. [`CONSTITUTION.md`](./CONSTITUTION.md) — Wispral Platform Constitution (v2.0.0)
3. [`docs/canonical/EXECUTION_REGISTRY.md`](./docs/canonical/EXECUTION_REGISTRY.md) — live multi-wave PR, review, and commit ledger
4. [`docs/canonical/ACCEPTANCE_MATRIX.md`](./docs/canonical/ACCEPTANCE_MATRIX.md) — requirement-by-requirement qualification matrix
5. [`docs/architecture/WISPRAL_ECOSYSTEM_ARCHITECTURE_V2.md`](./docs/architecture/WISPRAL_ECOSYSTEM_ARCHITECTURE_V2.md) — EGM-hardened ecosystem architecture
6. [`docs/engineering/WISPRAL_SECURITY_ARCHITECTURE.md`](./docs/engineering/WISPRAL_SECURITY_ARCHITECTURE.md) — threat model (`SI-1..SI-9`, `KL-T*`, `OM-T1..OM-T8`)
7. [`docs/benchmarks/WISPRALBENCH_REPORT.md`](./docs/benchmarks/WISPRALBENCH_REPORT.md) — reproducible `WispralBench` measurements

## License & Provenance Isolation

- **`TheHalfMoon/Wispral`** (`Wispral Core`, `Wispral Connect`, `Klaint`, `Omalla`): [`Apache-2.0`](./LICENSE) with full donor provenance in [`NOTICE`](./NOTICE).
- **`TheHalfMoon/wisprside`** (`WisprSide`): `MIT` (adapts `cjpais/Handy` under MIT with preserved attribution).
- **`TheHalfMoon/wisprstudio`** (`WisprStudio`): `AGPL-3.0-only` (adapts `debpalash/VoiceStudio` under AGPL-3.0-only in a strictly isolated repository; zero `AGPL-3.0` or `FSL-1.1-MIT` code enters `Wispral` or `wisprside`, verified by [`scripts/identity_census.py`](./scripts/identity_census.py)).
