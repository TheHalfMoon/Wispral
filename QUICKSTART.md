# Wispral Ecosystem Quickstart

Zero-mandatory-cost local and self-hosted setup, `doctor` diagnostics, and offline/loopback verification across all five official Wispral pillars.

> [!NOTE]
> No Wispral cloud account, paid LLM key, hosted database, or carrier account is required for any command below. Optional external AI providers (`OpenAI`, `Anthropic`, `Gemini`, `Ollama`, etc.) and PSTN SIP trunks are configured strictly via operator-supplied credentials (BYOK).

---

## Prerequisites

| Pillar | Runtime Toolchain |
| --- | --- |
| **Wispral Core & Connect** | Rust `>= 1.82` (`1.85+` recommended; `cargo`, `rustfmt`, `clippy`) |
| **WisprSide** | Rust `>= 1.85`, Bun `>= 1.2`, platform Tauri v2 prerequisites |
| **WisprStudio** | Python `>= 3.11` (`uv` recommended), Node `>= 22` / Bun `>= 1.2` |
| **Klaint** | Python `>= 3.12` (stdlib `sqlite3` with WAL + FTS5) |
| **Omalla** | Node.js `>= 22.6` (`Node 24 LTS` recommended; built-in `node:sqlite` `DatabaseSync` WAL) |

---

## 1. Wispral Core & Wispral Connect (`TheHalfMoon/Wispral`)

```bash
git clone https://github.com/TheHalfMoon/Wispral.git
cd Wispral

# Verify contracts, Quiet Signal WCAG contrast, and Rust workspace
python -I docs/engineering/contracts/run_conformance.py
node docs/design/tokens/check_contrast.mjs
cargo test --workspace --locked

# Run environment diagnostics and reproducible WispralBench suites
cargo run -p wispral-cli -- doctor --json
cargo run -p wispral-cli -- models
cargo run -p wispral-cli -- benchmark

# Launch zero-listener stdio MCP server for coding agents (Antigravity, Claude Code, Codex, Gemini CLI, Cursor)
cargo run -p wispral-cli -- mcp
```

---

## 2. Klaint — Self-Hosted Verified Customer Resolution (`services/klaint/`)

Klaint runs an out-of-process Ed25519 capability broker (`klaint-broker`), physical per-tenant SQLite WAL databases, an EN/AR Commitment Output Gate, Cited FTS5+RRF RAG, and the RTL/LTR Klaint Studio SPA + customer `/widget`.

```bash
# From the Wispral repository root:
python -m pip install -e "services/klaint[dev]"

# Run full broker, JCS float-rejection, commitment-gate, SHA-256 audit-chain & Studio asset diagnostics
klaint doctor --json

# Run the 11-scenario tau2 DB-state-hash multilingual & adversarial simulation suite
klaint simulate --json

# Run the full pytest security & resolution suite
python -m pytest services/klaint/tests -v

# Start local Klaint Studio & Customer Widget on http://127.0.0.1:8090
klaint-server --host 127.0.0.1 --port 8090
```

---

## 3. Omalla — Self-Hosted Real-Time Voice & Telephony (`services/omalla/`)

Omalla runs on Node 24's built-in `node:sqlite` (`DatabaseSync` WAL) with full-duplex `/v1/realtime/ws`, WebRTC ICE-lite/STUN/SRTP, a pure-TypeScript RFC 3261 SIP + RFC 3550 RTP + RFC 3711 SRTP stack, a `127.0.0.1` SIP loopback simulator, and the Quiet Signal Omalla Studio browser console.

```bash
cd services/omalla
npm ci
npm run build

# Run environment diagnostics (zero-cost local mode requires no external API keys)
node packages/cli/dist/bin.js doctor --json

# Execute all 84 TS multi-tenant security, WebRTC/WS duplex, and SIP/SRTP loopback tests
npm test

# Optional: verify Python and Rust SDKs
npm run test:python
cargo test --manifest-path sdks/rust/Cargo.toml

# Start Omalla server + Omalla Studio live console (seeds local SQLite workspace & api-key.txt on first boot)
node packages/cli/dist/bin.js start
```

---

## 4. WisprSide — Local-First Voice Typing & Agent Control (`TheHalfMoon/wisprside`)

WisprSide (`MIT`) delivers cross-application voice dictation, 6 writing modes (`Dictation`, `Compose`, `Edit`, `Translate`, `Command`, `Aside`), 8 application profiles (`Terminal` auto-submit unconditionally blocked), Arabic proclitic custom words, fail-closed personal memory (`keep_audio = false` default), and ACP/CLI coding-agent dispatch.

```bash
git clone https://github.com/TheHalfMoon/wisprside.git
cd wisprside

bun install
bun run check:translations
bun run lint
bun run build

# Run Rust backend tests (on Windows, include staged transcribe-cpp DLLs on PATH)
cd src-tauri
cargo test --lib --bins

# Launch desktop development mode
cd ..
bun run tauri dev
```

---

## 5. WisprStudio — Local-First AI Voice & Audio Production (`TheHalfMoon/wisprstudio`)

WisprStudio (`AGPL-3.0-only`, strictly isolated repository) provides local voice production with permissive default TTS (`Kokoro` / `Piper`), mandatory pure-DSP invisible watermarking (`wispral-qim-v1`) + Ed25519 `<artifact>.provenance.json` sidecars, 4-point cryptographic `consent_epoch` enforcement & instant revocation, `127.0.0.1` `stdin` launch authentication, Smart Fit dubbing guard, and Arabic proclitic pronunciation overrides.

```bash
git clone https://github.com/TheHalfMoon/wisprstudio.git
cd wisprstudio

# Verify lockfile, sync CPU-first environment (omit --group cpu --no-group cuda on NVIDIA CUDA hosts), and run qualification suites
uv lock --check
uv sync --group cpu --no-group cuda
uv run pytest tests/test_wisprstudio_st1_foundation.py tests/test_wisprstudio_qualification.py tests/test_tts_model_licence_gate.py -v

# Verify Electron desktop & locale gates
cd electron
bun install
bun run locale:check
bun run test
```
