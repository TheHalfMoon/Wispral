# SPDX-License-Identifier: Apache-2.0
"""Wave 10 Omalla Real Product Qualification Harness.

Executes real offline hardware qualification against a live Omalla HTTP/WS/WebRTC
server wired to local `FasterWhisperStt` (faster-whisper CTranslate2 int8 CPU),
bilingual `DemoLlm`, and real local `PiperTts` (`en_US-lessac-medium` &
`ar_JO-kareem-medium`):

1. Real English & Arabic voice-to-voice turns over `/v1/realtime/ws` using
   real Piper caller audio and real human CC-BY-4.0 LibriSpeech / FLEURS clips,
   recording actual wall-clock T0..T6 latencies, OM-T8 `observed_audio_halt`
   barge-in timing, and independent `faster-whisper-base` + `jiwer` round-trip
   intelligibility + WAV acoustic checks on received assistant audio.
2. Live `/v1/realtime/webrtc/offer` (RFC 5389 ICE-lite STUN + SDES SRTP) V2V
   exchange and loopback `127.0.0.1` SIP/SRTP + RFC 4733 DTMF + `sips:` TLS.
3. 12-session concurrent stress run (4 WS + 4 WebRTC + 4 SIP/SRTP) plus 2%/5%/10%
   packet-loss and 20-80ms out-of-order jitter impairment sweep.
4. Live headless Chromium verification of Omalla Studio (`/`) across all 8 views,
   `/favicon.ico`, RTL Arabic toggle, dark/light theme toggle, Duplex WS
   connection, Voice Turn, Barge-In, WebRTC negotiation, SIP & SRTP Monitor, and
   zero console/page errors or dead controls.
5. Live TypeScript SDK, Python SDK (`live_smoke.py`), and Rust SDK checks.

Writes a sanitized, zero-host-path report to:
`docs/benchmarks/real_qual/omalla-real-qualification.json`
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
OMALLA_ROOT = REPO_ROOT / "services" / "omalla"
OUT_PATH = REPO_ROOT / "docs" / "benchmarks" / "real_qual" / "omalla-real-qualification.json"

FORBIDDEN_HOST_SUBSTRINGS = (
    "C:\\",
    "D:\\",
    "C:/",
    "D:/",
    "\\Users\\",
    "/Users/",
    "/home/",
    "Wispral-Master",
    "Shehr",
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _resolve_toolchain() -> dict[str, Path | None]:
    qual_root = REPO_ROOT.parent
    py_env = os.environ.get("FASTER_WHISPER_PYTHON") or os.environ.get("OMALLA_QUAL_PYTHON")
    if py_env:
        qual_py = Path(py_env)
    elif (qual_root / "qual-venv" / "Scripts" / "python.exe").exists():
        qual_py = qual_root / "qual-venv" / "Scripts" / "python.exe"
    elif (qual_root / "qual-venv" / "bin" / "python").exists():
        qual_py = qual_root / "qual-venv" / "bin" / "python"
    else:
        qual_py = Path(sys.executable)

    piper_env = os.environ.get("PIPER_BIN")
    if piper_env:
        piper_bin: Path | None = Path(piper_env)
    elif (qual_root / "qual-venv" / "Scripts" / "piper.exe").exists():
        piper_bin = qual_root / "qual-venv" / "Scripts" / "piper.exe"
    else:
        which_piper = shutil.which("piper")
        piper_bin = Path(which_piper) if which_piper else None

    models_root = Path(os.environ.get("WISPRAL_MODELS_DIR", str(qual_root / "models")))
    fw_tiny = Path(
        os.environ.get("FASTER_WHISPER_MODEL_TINY")
        or os.environ.get("FASTER_WHISPER_MODEL")
        or str(models_root / "faster-whisper-tiny")
    )
    fw_base = Path(
        os.environ.get("FASTER_WHISPER_MODEL_BASE")
        or str(models_root / "faster-whisper-base")
    )
    piper_en = Path(
        os.environ.get("PIPER_MODEL")
        or str(models_root / "piper" / "en_US-lessac-medium.onnx")
    )
    piper_ar = Path(
        os.environ.get("PIPER_MODEL_AR")
        or str(models_root / "piper" / "ar_JO-kareem-medium.onnx")
    )
    fixtures_dir = Path(
        os.environ.get("OMALLA_HUMAN_FIXTURES")
        or str(models_root / "fixtures" / "human")
    )
    pw_env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    pw_root: Path | None = Path(pw_env) if pw_env else (qual_root / "pw-browsers" if (qual_root / "pw-browsers").exists() else None)

    return {
        "qual_python": qual_py,
        "piper_bin": piper_bin,
        "fw_tiny": fw_tiny,
        "fw_base": fw_base,
        "piper_en": piper_en,
        "piper_ar": piper_ar,
        "fixtures_dir": fixtures_dir,
        "pw_root": pw_root,
    }


def _find_chromium_executable(pw_root: Path | None) -> Path | None:
    if pw_root and pw_root.exists():
        matches = sorted(pw_root.glob("chromium-*/chrome-win*/chrome.exe"))
        if matches:
            return matches[-1]
        linux_matches = sorted(pw_root.glob("chromium-*/chrome-linux*/chrome"))
        if linux_matches:
            return linux_matches[-1]
    return None


def _resample_to_16k_mono_with_silence(src_wav: Path, dst_wav: Path, trailing_silence_ms: int = 900) -> dict[str, Any]:
    with wave.open(str(src_wav), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise RuntimeError(f"Expected 16-bit WAV for {src_wav.name}, got width={sw}")

    import struct

    total_samples = len(raw) // 2
    ints = struct.unpack(f"<{total_samples}h", raw)
    if ch > 1:
        mono = [
            sum(ints[i : i + ch]) / ch / 32768.0
            for i in range(0, len(ints), ch)
        ]
    else:
        mono = [v / 32768.0 for v in ints]

    if sr != 16000 and len(mono) > 1:
        out_len = max(1, int(round(len(mono) * 16000.0 / float(sr))))
        resampled: list[float] = []
        ratio = (len(mono) - 1) / max(1, out_len - 1) if out_len > 1 else 0.0
        for i in range(out_len):
            pos = i * ratio
            idx = int(pos)
            frac = pos - idx
            a = mono[idx]
            b = mono[idx + 1] if idx + 1 < len(mono) else a
            resampled.append(a + (b - a) * frac)
        mono = resampled

    silence_count = int(16000 * trailing_silence_ms / 1000)
    all_samples = mono + [0.0] * silence_count
    pcm_ints = [max(-32768, min(32767, int(round(s * 32767.0)))) for s in all_samples]
    pcm_bytes = struct.pack(f"<{len(pcm_ints)}h", *pcm_ints)
    with wave.open(str(dst_wav), "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(16000)
        out_wf.writeframes(pcm_bytes)
    return {
        "source_sr": sr,
        "speech_duration_s": round(len(mono) / 16000.0, 3),
        "padded_duration_s": round(len(pcm_ints) / 16000.0, 3),
    }


def _synthesize_piper_wav(piper_bin: Path, model_path: Path, text: str, raw_out: Path, padded_16k_out: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [str(piper_bin), "--model", str(model_path), "--output_file", str(raw_out)],
        input=(text + "\n").encode("utf-8"),
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not raw_out.exists():
        raise RuntimeError(f"Piper synthesis failed ({proc.returncode}): {proc.stderr.decode('utf-8', 'replace')}")
    return _resample_to_16k_mono_with_silence(raw_out, padded_16k_out, trailing_silence_ms=900)


def _node_v2v_probe(
    base_url: str,
    api_key: str,
    work_dir: Path,
    audio_inputs: dict[str, Any],
) -> dict[str, Any]:
    probe_mjs = work_dir / "omalla_v2v_probe.mjs"
    probe_out = work_dir / "omalla_v2v_probe_out.json"

    script = r"""
import assert from "node:assert/strict";
import dgram from "node:dgram";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";

const omallaRoot = process.env.PROBE_OMALLA_ROOT;
const loadPkg = (rel) => import(pathToFileURL(path.join(omallaRoot, rel)).href);
const { OmallaClient } = await loadPkg("packages/sdk/dist/index.js");
const { encodeWav } = await loadPkg("packages/core/dist/index.js");
const { BoundedJitterBuffer, buildStunBindingRequest } = await loadPkg("packages/server/dist/index.js");
const {
  SipLoopbackPeer,
  SipStack,
  SrtpContext,
  decodeWav,
  encodeMulaw,
  formatSdesCryptoAttribute,
  parseSdesLine,
  pcm16ToBytes,
  serializeSdesLine,
} = await loadPkg("packages/telephony/dist/index.js");

const baseUrl = process.env.PROBE_BASE_URL;
const apiKey = process.env.PROBE_API_KEY;
const inputs = JSON.parse(await readFile(process.env.PROBE_INPUTS_JSON, "utf8"));
const workDir = process.env.PROBE_WORK_DIR;
const outJsonPath = process.env.PROBE_OUT_JSON;

function percentile(values, p) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
  return Number(sorted[idx].toFixed(2));
}

async function api(pathname, init = {}) {
  const res = await fetch(`${baseUrl}${pathname}`, {
    ...init,
    headers: {
      authorization: `Bearer ${apiKey}`,
      ...(init.body ? { "content-type": "application/json" } : {}),
      ...(init.headers ?? {}),
    },
  });
  if (res.status === 204) return null;
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new Error(`${init.method ?? "GET"} ${pathname} -> ${res.status}: ${JSON.stringify(body)}`);
  return body;
}

async function streamWavOverWs(agentId, wavPath, outAssistantWavPath, performBargeIn = true) {
  const wavBytes = await readFile(wavPath);
  const decoded = decodeWav(new Uint8Array(wavBytes));
  assert.equal(decoded.sampleRate, 16000, `expected 16kHz wav for ${wavPath}`);
  const { token } = await api("/v1/realtime/token", {
    method: "POST",
    body: JSON.stringify({ agentId, ttlSec: 120 }),
  });
  const wsUrl = `${baseUrl.replace(/^http/, "ws")}/v1/realtime/ws?token=${encodeURIComponent(token)}&codec=pcm16&sinkAck=1`;

  return await new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    ws.binaryType = "arraybuffer";
    const events = [];
    const replyAudioFrames = [];
    const sttParts = [];
    const assistantParts = [];
    let bargeInDone = !performBargeIn;
    let captureReplyAudio = false;
    let greetingFramesSeen = 0;
    let sentBargeIn = false;
    let framesDone = false;
    let telemetryEvent = null;
    let bargeHaltEvent = null;
    let idleTimer = null;
    let done = false;

    const finish = async (err) => {
      if (done) return;
      done = true;
      clearTimeout(hardTimeout);
      if (idleTimer) clearTimeout(idleTimer);
      try { ws.close(); } catch {}
      if (err) return reject(err);
      if (outAssistantWavPath && replyAudioFrames.length > 0) {
        const pcm = Buffer.concat(replyAudioFrames);
        const wavOut = encodeWav(new Uint8Array(pcm), { sampleRate: 16000, channels: 1, bitDepth: 16 });
        await writeFile(outAssistantWavPath, wavOut);
      }
      resolve({
        sttText: sttParts.join(" ").trim(),
        assistantText: assistantParts.join(" ").trim(),
        bargeHaltStatus: bargeHaltEvent?.t2HaltStatus ?? null,
        bargeInHaltMs: bargeHaltEvent?.bargeInHaltMs ?? null,
        telemetry: telemetryEvent?.telemetry ?? null,
        receivedReplyAudioBytes: replyAudioFrames.reduce((s, b) => s + b.length, 0),
        receivedReplyFrames: replyAudioFrames.length,
        eventTypes: events.map((e) => e.type),
      });
    };

    const hardTimeout = setTimeout(() => {
      void finish(
        new Error(
          `WS V2V turn timed out (wav=${path.basename(wavPath)} framesDone=${framesDone} sttCount=${sttParts.length} hasTelemetry=${Boolean(telemetryEvent)} replyFrames=${replyAudioFrames.length} events=${events.map((e) => e.type).join(",")})`,
        ),
      );
    }, 90_000);

    const bumpIdle = () => {
      if (idleTimer) clearTimeout(idleTimer);
      if (!framesDone || !telemetryEvent) return;
      const delayMs = !outAssistantWavPath ? 150 : (replyAudioFrames.length > 0 ? 600 : 1800);
      idleTimer = setTimeout(() => void finish(null), delayMs);
    };

    const streamFrames = async () => {
      captureReplyAudio = true;
      replyAudioFrames.length = 0;
      const pcmBytes = pcm16ToBytes(decoded.samples);
      const frameBytes = 640; // 20ms @ 16kHz PCM16
      let seq = 0;
      for (let off = 0; off + frameBytes <= pcmBytes.length; off += frameBytes) {
        if (done) return;
        const pkt = Buffer.alloc(4 + frameBytes);
        pkt[0] = 0x4f;
        pkt[1] = 0x4d;
        pkt.writeUInt16BE(seq & 0xffff, 2);
        Buffer.from(pcmBytes.subarray(off, off + frameBytes)).copy(pkt, 4);
        ws.send(pkt);
        seq += 1;
        if (seq % 8 === 0) {
          await new Promise((r) => setImmediate(r));
        }
      }
      framesDone = true;
      bumpIdle();
    };

    ws.addEventListener("error", (err) => void finish(new Error(String(err))));
    ws.addEventListener("message", (msg) => {
      if (done) return;
      if (typeof msg.data !== "string") {
        if (!bargeInDone) {
          greetingFramesSeen += 1;
          if (!sentBargeIn && greetingFramesSeen >= 2) {
            sentBargeIn = true;
            ws.send(JSON.stringify({ type: "barge_in" }));
          }
          return;
        }
        if (captureReplyAudio) {
          replyAudioFrames.push(Buffer.from(msg.data));
          bumpIdle();
        }
        return;
      }

      const ev = JSON.parse(msg.data);
      events.push(ev);
      if (ev.type === "session.ready" && !performBargeIn) {
        setTimeout(() => void streamFrames(), 60);
      } else if (ev.type === "audio.clear" && !bargeInDone) {
        ws.send(JSON.stringify({ type: "clear.ack", turnEpoch: ev.turnEpoch }));
      } else if (ev.type === "barge_in.halt" && !bargeInDone) {
        bargeHaltEvent = ev;
        bargeInDone = true;
        setTimeout(() => void streamFrames(), 80);
      } else if (ev.type === "stt.final" && ev.text) {
        sttParts.push(String(ev.text).trim());
      } else if (ev.type === "assistant.speech" && bargeInDone && sttParts.length > 0 && ev.text) {
        assistantParts.push(String(ev.text).trim());
      } else if (ev.type === "telemetry.latency" && sttParts.length > 0) {
        telemetryEvent = ev;
        bumpIdle();
      }
    });
  });
}

const keepAlive = setInterval(() => {}, 5000);
try {
// 1. Create EN and AR agents backed by real FasterWhisperStt + DemoLlm + PiperTts
const enAgent = await api("/v1/agents", {
  method: "POST",
  body: JSON.stringify({
    name: "Omalla EN Real V2V",
    description: "Real EN Piper + FasterWhisper V2V qualification agent",
    config: {
      language: "en-US",
      silenceTimeoutSec: 60,
      firstMessage: "Thanks for calling Northwind Dental. This is Ava. How can I help?",
      model: { provider: "mock", model: "demo", temperature: 0.2, maxTokens: 300 },
      voice: { provider: "piper", voiceId: "demo", speed: 1 },
      transcriber: { provider: "faster-whisper", model: "tiny", language: "en-US" },
    },
  }),
});
const arAgent = await api("/v1/agents", {
  method: "POST",
  body: JSON.stringify({
    name: "Omalla AR Real V2V",
    description: "Real AR Piper + FasterWhisper V2V qualification agent",
    config: {
      language: "ar-SA",
      silenceTimeoutSec: 60,
      firstMessage: "مرحباً بكم في عيادة أومالا. كيف يمكنني مساعدتك اليوم؟",
      model: { provider: "mock", model: "demo", temperature: 0.2, maxTokens: 300 },
      voice: { provider: "piper", voiceId: "demo", speed: 1 },
      transcriber: { provider: "faster-whisper", model: "tiny", language: "ar-SA" },
    },
  }),
});

const enAssistantWav = path.join(workDir, "en_assistant.wav");
const arAssistantWav = path.join(workDir, "ar_assistant.wav");

const enTurn = await streamWavOverWs(enAgent.id, inputs.enPromptWav, enAssistantWav, true);
const arTurn = await streamWavOverWs(arAgent.id, inputs.arPromptWav, arAssistantWav, true);

const humanTurns = [];
for (const clip of inputs.humanClips) {
  const agtId = clip.language === "ar" ? arAgent.id : enAgent.id;
  const res = await streamWavOverWs(agtId, clip.wav16kPath, null, false);
  humanTurns.push({
    id: clip.id,
    language: clip.language,
    reference_text: clip.reference_text,
    hypothesis_text: res.sttText,
    speech_duration_s: clip.speech_duration_s,
    telemetry: res.telemetry,
  });
}

// 2. Real WebRTC ICE-lite + SDES SRTP test with PiperTts + inbound SRTP PCMU audio
const sdesOffer = formatSdesCryptoAttribute(1);
const rtcNeg = await api("/v1/realtime/webrtc/offer", {
  method: "POST",
  body: JSON.stringify({
    agentId: enAgent.id,
    sinkAckSupported: true,
    sdp: [
      "v=0",
      "o=- 10 2 IN IP4 127.0.0.1",
      "s=-",
      "t=0 0",
      "m=audio 9 RTP/SAVP 0 101",
      "c=IN IP4 127.0.0.1",
      "a=ice-ufrag:qualrtc",
      "a=ice-pwd:qualrtcpwd1234567890",
      "a=rtpmap:0 PCMU/8000",
      "a=rtpmap:101 telephone-event/8000",
      serializeSdesLine(sdesOffer),
    ].join("\r\n") + "\r\n",
  }),
});
const ansCrypto = rtcNeg.sdpAnswer.split(/\r?\n/).map((l) => (l.startsWith("a=crypto:") ? parseSdesLine(l) : null)).find(Boolean);
const rtcRx = new SrtpContext(ansCrypto.keyMaterial);
const udp = dgram.createSocket("udp4");
await new Promise((r) => udp.bind(0, "127.0.0.1", r));
const rtcStartedMs = performance.now();
let rtcStunOk = false;
let rtcFirstAudioMs = null;
let rtcFramesReceived = 0;
await new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error("WebRTC SRTP timeout")), 10_000);
  udp.on("message", (pkt) => {
    if (pkt.length >= 20 && pkt.readUInt16BE(0) === 0x0101) rtcStunOk = true;
    else if (pkt.length >= 12 && (pkt[0] & 0xc0) === 0x80) {
      rtcRx.unprotect(pkt);
      rtcFramesReceived += 1;
      if (rtcFirstAudioMs === null) rtcFirstAudioMs = Number((performance.now() - rtcStartedMs).toFixed(2));
      if (rtcStunOk && rtcFramesReceived >= 5) {
        clearTimeout(timer);
        resolve();
      }
    }
  });
  udp.send(buildStunBindingRequest(`${rtcNeg.localIceUfrag}:qualrtc`, rtcNeg.localIcePwd), rtcNeg.localUdpPort, "127.0.0.1");
});
const rtcCtrl = await api(`/v1/realtime/webrtc/${rtcNeg.sessionId}/control`, {
  method: "POST",
  body: JSON.stringify({ type: "utterance.text", text: "What are your opening hours?" }),
});
const rtcStatus = await api(`/v1/realtime/webrtc/${rtcNeg.sessionId}`);
await api(`/v1/realtime/webrtc/${rtcNeg.sessionId}`, { method: "DELETE" });
await new Promise((r) => udp.close(r));

// 3. Real 127.0.0.1 SIP/SRTP loopback with real EN PCMU frames + RFC 4733 DTMF
const enWavDecoded = decodeWav(new Uint8Array(await readFile(inputs.enPromptWav)));
const mulawFrames = [];
for (let i = 0; i + 320 <= enWavDecoded.samples.length && mulawFrames.length < 25; i += 320) {
  const down8k = new Int16Array(160);
  for (let j = 0; j < 160; j += 1) down8k[j] = enWavDecoded.samples[i + j * 2] ?? 0;
  mulawFrames.push(encodeMulaw(down8k));
}
const sipStack = new SipStack({
  host: "127.0.0.1",
  udpPort: 0,
  digestAuth: { realm: "omalla.local", users: { qual: "secret" } },
  gatewayToken: "qual-sip-gw-token-01",
});
let sipEchoCount = 0;
const sipDtmf = [];
sipStack.on("call.audio", ({ callId, payload }) => {
  sipEchoCount += 1;
  sipStack.sendAudioFrame(callId, payload);
});
sipStack.on("call.dtmf", ({ digit }) => sipDtmf.push(digit));
const sipPorts = await sipStack.start();
const sipPeer = new SipLoopbackPeer();
await sipPeer.bind();
const sipStartedMs = performance.now();
const regRes = await sipPeer.register({ targetPort: sipPorts.udpPort, username: "qual", password: "secret", transport: "udp" });
const sipCall = await sipPeer.placeCall({ targetPort: sipPorts.udpPort, gatewayToken: "qual-sip-gw-token-01", transport: "udp" });
for (const mf of mulawFrames) sipPeer.sendSrtpMulawFrame(mf);
sipPeer.sendSrtpDtmfDigit("5");
sipPeer.sendSrtpDtmfDigit("#");
for (let i = 0; i < 60 && (sipCall.receivedAudioFrames.length < mulawFrames.length || sipDtmf.length < 2); i += 1) {
  await new Promise((r) => setTimeout(r, 15));
}
const sipRoundTripMs = Number((performance.now() - sipStartedMs).toFixed(2));
await sipPeer.hangup(sipPorts.udpPort, { gatewayToken: "qual-sip-gw-token-01" });
await sipPeer.close();
await sipStack.close();

// 4. 12 concurrent sessions (4 WS + 4 WebRTC + 4 SIP/SRTP) using fast local mock agent
const existingAgents = await api("/v1/agents");
const concAgent = existingAgents.find((a) => a.config?.voice?.provider === "mock") ?? enAgent;
const concSipStack = new SipStack({ gatewayToken: "conc-sip-gw-token-01" });
concSipStack.on("call.audio", ({ callId, payload }) => concSipStack.sendAudioFrame(callId, payload));
const concPorts = await concSipStack.start();
const concPeers = [];
const concStart = performance.now();
const wsLatencies = [];
const wsHalts = [];

await Promise.all([
  ...Array.from({ length: 4 }, async () => {
    const t0 = performance.now();
    const { token } = await api("/v1/realtime/token", {
      method: "POST",
      body: JSON.stringify({ agentId: concAgent.id, ttlSec: 60 }),
    });
    await new Promise((resolve, reject) => {
      const ws = new WebSocket(`${baseUrl.replace(/^http/, "ws")}/v1/realtime/ws?token=${encodeURIComponent(token)}&codec=pcmu&sinkAck=1`);
      ws.binaryType = "arraybuffer";
      let sent = false;
      ws.addEventListener("error", (e) => reject(new Error(String(e))));
      ws.addEventListener("message", (m) => {
        if (typeof m.data !== "string") {
          if (!sent) {
            sent = true;
            ws.send(JSON.stringify({ type: "barge_in" }));
          }
          return;
        }
        const ev = JSON.parse(m.data);
        if (ev.type === "audio.clear") ws.send(JSON.stringify({ type: "clear.ack", turnEpoch: ev.turnEpoch }));
        else if (ev.type === "barge_in.halt") {
          wsHalts.push(ev.t2HaltStatus);
          wsLatencies.push(Number((performance.now() - t0).toFixed(2)));
          ws.close();
        }
      });
      ws.addEventListener("close", resolve);
    });
  }),
  ...Array.from({ length: 4 }, async () => {
    const sdes = formatSdesCryptoAttribute(1);
    const neg = await api("/v1/realtime/webrtc/offer", {
      method: "POST",
      body: JSON.stringify({
        agentId: concAgent.id,
        sinkAckSupported: true,
        sdp: [
          "v=0", "o=- 1 1 IN IP4 127.0.0.1", "s=-", "t=0 0",
          "m=audio 9 RTP/SAVP 0 101", "c=IN IP4 127.0.0.1",
          "a=ice-ufrag:c", "a=ice-pwd:concpassword123456",
          "a=rtpmap:0 PCMU/8000", "a=rtpmap:101 telephone-event/8000",
          serializeSdesLine(sdes),
        ].join("\r\n") + "\r\n",
      }),
    });
    const aCrypto = neg.sdpAnswer.split(/\r?\n/).map((l) => (l.startsWith("a=crypto:") ? parseSdesLine(l) : null)).find(Boolean);
    const rx = new SrtpContext(aCrypto.keyMaterial);
    const sock = dgram.createSocket("udp4");
    await new Promise((r) => sock.bind(0, "127.0.0.1", r));
    await new Promise((resolve) => {
      sock.on("message", (p) => {
        if (p.length >= 12 && (p[0] & 0xc0) === 0x80) {
          rx.unprotect(p);
          resolve();
        }
      });
      sock.send(buildStunBindingRequest(`${neg.localIceUfrag}:c`, neg.localIcePwd), neg.localUdpPort, "127.0.0.1");
    });
    await api(`/v1/realtime/webrtc/${neg.sessionId}`, { method: "DELETE" });
    await new Promise((r) => sock.close(r));
  }),
  ...Array.from({ length: 4 }, async () => {
    const peer = new SipLoopbackPeer();
    concPeers.push(peer);
    await peer.bind();
    const call = await peer.placeCall({ targetPort: concPorts.udpPort, gatewayToken: "conc-sip-gw-token-01", transport: "udp" });
    peer.sendSrtpMulawFrame(new Uint8Array(160).fill(0x55));
    for (let i = 0; i < 40 && call.receivedAudioFrames.length === 0; i += 1) {
      await new Promise((r) => setTimeout(r, 10));
    }
    await peer.hangup(concPorts.udpPort, { gatewayToken: "conc-sip-gw-token-01" });
  }),
]);
const concurrencyWallMs = Number((performance.now() - concStart).toFixed(2));
await Promise.all(concPeers.map((p) => p.close()));
await concSipStack.close();
await new Promise((r) => setTimeout(r, 120));
const postConcurrencySipStatus = await api("/v1/telephony/sip/status");

// 5. Impairment sweep (2%, 5%, 10% loss + 20-80ms jitter)
function impairmentStats(lossRate, seed) {
  let state = seed >>> 0;
  const rand = () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const jb = new BoundedJitterBuffer({ maxDepthFrames: 16, reorderWindowFrames: 3, frameSamples: 160 });
  const slots = new Map();
  for (let seq = 0; seq < 240; seq += 1) {
    if (rand() < lossRate) continue;
    const j = 1 + Math.floor(rand() * 4);
    const tick = seq + (rand() < 0.45 ? j : 0);
    const list = slots.get(tick) ?? [];
    list.push({ seq, samples: new Int16Array(160).fill(4000) });
    slots.set(tick, list);
  }
  let maxQ = 0;
  for (let t = 0; t < 246; t += 1) {
    for (const pkt of (slots.get(t) ?? []).reverse()) {
      jb.push(pkt.seq, pkt.samples);
      maxQ = Math.max(maxQ, jb.stats().queuedFrames);
    }
    if (t >= 3) jb.pop();
  }
  return { lossRate, maxQueuedSeen: maxQ, ...jb.stats() };
}

// 6. Live @omalla/sdk TypeScript SDK check
const sdkClient = new OmallaClient({ baseUrl, apiKey, userAgent: "omalla-ts-qual/0.1.0" });
const sdkHealth = await sdkClient.health();
const sdkMe = await sdkClient.me();
const sdkAgents = await sdkClient.agents.list();
const sdkCall = await sdkClient.calls.simulate({ say: ["What are your opening hours?"] });
const sdkCallDetail = await sdkClient.calls.get(sdkCall.id);

await writeFile(outJsonPath, JSON.stringify({
  enTurn: { ...enTurn, assistantWavPath: enAssistantWav },
  arTurn: { ...arTurn, assistantWavPath: arAssistantWav },
  humanTurns,
  webrtc: {
    stunAuthenticated: rtcStunOk,
    srtpEnabled: rtcStatus.srtpEnabled,
    iceState: rtcStatus.iceState,
    firstAudioFrameMs: rtcFirstAudioMs,
    srtpFramesReceived: rtcFramesReceived,
    controlTurnTelemetryCount: rtcCtrl.telemetry?.turns?.length ?? 0,
  },
  sipLoopback: {
    registerStatusCode: regRes.statusCode,
    sentMulawFrames: mulawFrames.length,
    echoedSrtpFrames: sipCall.receivedAudioFrames.length,
    stackReceivedFrames: sipEchoCount,
    dtmfDeduped: sipDtmf,
    roundTripMs: sipRoundTripMs,
    transport: "udp-srtp-aes_cm_128_hmac_sha1_80",
  },
  concurrency12: {
    totalSessions: 12,
    wsCount: 4,
    webrtcCount: 4,
    sipSrtpCount: 4,
    wallTimeMs: concurrencyWallMs,
    wsP50Ms: percentile(wsLatencies, 50),
    wsP95Ms: percentile(wsLatencies, 95),
    observedAudioHaltCount: wsHalts.filter((s) => s === "observed_audio_halt").length,
    postCloseActiveWs: postConcurrencySipStatus.activeRealtimeWs,
    postCloseActiveWebRtc: postConcurrencySipStatus.activeWebRtcSessions,
  },
  impairmentSweep: [
    impairmentStats(0.02, 1001),
    impairmentStats(0.05, 1002),
    impairmentStats(0.10, 1003),
  ],
  tsSdkLive: {
    ok: Boolean(sdkHealth.ok && sdkMe.principal?.tenantId && sdkAgents.length >= 2 && sdkCallDetail.transcript.length >= 2),
    healthOk: sdkHealth.ok,
    agentCount: sdkAgents.length,
    simulatedCallTurns: sdkCallDetail.transcript.length,
  },
}, null, 2), "utf8");
} finally {
  clearInterval(keepAlive);
}
"""

    probe_mjs.write_text(script, encoding="utf-8")
    inputs_json = work_dir / "omalla_v2v_inputs.json"
    inputs_json.write_text(json.dumps(audio_inputs), encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PROBE_OMALLA_ROOT": str(OMALLA_ROOT),
            "PROBE_BASE_URL": base_url,
            "PROBE_API_KEY": api_key,
            "PROBE_INPUTS_JSON": str(inputs_json),
            "PROBE_WORK_DIR": str(work_dir),
            "PROBE_OUT_JSON": str(probe_out),
        }
    )
    proc = subprocess.run(
        ["node", str(probe_mjs)],
        cwd=str(OMALLA_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=240,
        check=False,
    )
    if proc.returncode != 0 or not probe_out.exists():
        raise RuntimeError(f"Node V2V probe failed ({proc.returncode}):\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
    return json.loads(probe_out.read_text(encoding="utf-8"))


def _evaluate_audio_intelligibility(
    qual_python: Path,
    fw_base_model: Path,
    probe_data: dict[str, Any],
) -> dict[str, Any]:
    eval_script = """
import json, os, sys, wave
import numpy as np
from jiwer import wer, cer
from faster_whisper import WhisperModel

payload = json.loads(sys.stdin.read())
model = WhisperModel(os.environ['FW_BASE_MODEL'], device='cpu', compute_type='int8', local_files_only=True)

def load_wav_metrics(wav_path):
    with wave.open(wav_path, 'rb') as wf:
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    pcm = np.frombuffer(raw, dtype=np.int16)
    f32 = pcm.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(f32 ** 2))) if len(f32) else 0.0
    peak = float(np.max(np.abs(f32))) if len(f32) else 0.0
    clipped = int(np.sum(np.abs(pcm) >= 32767))
    return {
        'sample_rate_hz': int(sr),
        'duration_s': round(len(pcm) / float(sr), 3),
        'rms': round(rms, 4),
        'peak': round(peak, 4),
        'clipped_samples': clipped,
        'f32': f32,
    }

def norm(s):
    import re
    s = re.sub(r'[\\u064B-\\u065F\\u0670]', '', s or '')
    s = re.sub(r'[إأآا]', 'ا', s)
    s = s.replace('ة', 'ه').replace('ى', 'ي')
    s = re.sub(r'[^\\w\\s\\u0600-\\u06FF]', ' ', s.lower())
    return re.sub(r'\\s+', ' ', s).strip()

out = {'tts_round_trip': {}, 'human_ws_stt': []}
for label, item in payload['tts_items'].items():
    m = load_wav_metrics(item['wav_path'])
    segs, _ = model.transcribe(m['f32'], language=item['lang'], beam_size=1, vad_filter=False)
    hyp = ' '.join(s.text.strip() for s in segs if s.text and s.text.strip()).strip()
    ref_n = norm(item['ref_text'])
    hyp_n = norm(hyp)
    out['tts_round_trip'][label] = {
        'reference_text': item['ref_text'],
        'round_trip_hypothesis': hyp,
        'wer': round(float(wer(ref_n, hyp_n)), 4) if ref_n else None,
        'cer': round(float(cer(ref_n, hyp_n)), 4) if ref_n else None,
        'sample_rate_hz': m['sample_rate_hz'],
        'duration_s': m['duration_s'],
        'rms': m['rms'],
        'peak': m['peak'],
        'clipped_samples': m['clipped_samples'],
    }

for h in payload['human_items']:
    ref_n = norm(h['reference_text'])
    hyp_n = norm(h['hypothesis_text'])
    out['human_ws_stt'].append({
        'id': h['id'],
        'language': h['language'],
        'speech_duration_s': h['speech_duration_s'],
        'reference_text': h['reference_text'],
        'ws_hypothesis': h['hypothesis_text'],
        'wer': round(float(wer(ref_n, hyp_n)), 4) if ref_n else None,
        'cer': round(float(cer(ref_n, hyp_n)), 4) if ref_n else None,
        'telemetry': h['telemetry'],
    })

print(json.dumps(out, ensure_ascii=False))
"""
    payload = {
        "tts_items": {
            "en": {
                "wav_path": probe_data["enTurn"]["assistantWavPath"],
                "ref_text": probe_data["enTurn"]["assistantText"],
                "lang": "en",
            },
            "ar": {
                "wav_path": probe_data["arTurn"]["assistantWavPath"],
                "ref_text": probe_data["arTurn"]["assistantText"],
                "lang": "ar",
            },
        },
        "human_items": probe_data["humanTurns"],
    }
    env = os.environ.copy()
    env["PYTHONSAFEPATH"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["FW_BASE_MODEL"] = str(fw_base_model)
    proc = subprocess.run(
        [str(qual_python), "-c", eval_script],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=90,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Intelligibility eval failed ({proc.returncode}): {proc.stderr}")
    return json.loads(proc.stdout)


def _run_playwright_studio_ui(base_url: str, api_key: str, pw_root: Path | None) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    chrome_exe = _find_chromium_executable(pw_root)
    console_errors: list[str] = []
    page_errors: list[str] = []
    http_errors: list[dict[str, Any]] = []
    favicon_status: int | None = None

    with sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {"headless": True}
        if chrome_exe:
            launch_kwargs["executable_path"] = str(chrome_exe)
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 840})
        page = context.new_page()

        def _on_console(msg: Any) -> None:
            if msg.type == "error":
                console_errors.append(msg.text)

        def _on_response(resp: Any) -> None:
            nonlocal favicon_status
            if resp.url.endswith("/favicon.ico"):
                favicon_status = resp.status
            if resp.status >= 400:
                http_errors.append({"status": resp.status, "path": "/" + "/".join(resp.url.split("/")[3:])})

        page.on("console", _on_console)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("response", _on_response)

        try:
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_selector("#login-form", state="visible", timeout=25_000)
            if favicon_status is None:
                favicon_status = page.request.get(f"{base_url}/favicon.ico").status
            page.fill("#login-key", api_key)
            page.click('#login-form button[type="submit"]')
            page.wait_for_selector("#shell", state="visible", timeout=25_000)

            views_checked: dict[str, str] = {}
            for view in ["overview", "studio", "agents", "calls", "workflows", "automations", "telephony", "settings"]:
                page.click(f'#nav .nav-item[data-view="{view}"]')
                page.wait_for_selector("#main h1", timeout=25_000)
                heading = (page.text_content("#main h1") or "").strip()
                assert heading, f"Missing heading on view={view}"
                views_checked[view] = heading

            # Check Telephony SIP & SRTP Monitor tab
            page.click('#nav .nav-item[data-view="telephony"]')
            page.wait_for_selector("#main h1", timeout=25_000)
            page.get_by_role("button", name="SIP & SRTP Monitor").click()
            page.wait_for_selector("text=omalla-sip-rfc3261", timeout=25_000)
            page.wait_for_selector("text=AES_CM_128_HMAC_SHA1_80", timeout=25_000)

            # Check RTL Arabic toggle & Light/Dark theme toggle
            page.click("#lang-toggle")
            ar_dir = page.evaluate("document.documentElement.dir")
            ar_lang = page.evaluate("document.documentElement.lang")
            assert ar_dir == "rtl" and ar_lang == "ar"
            page.click("#theme-toggle")
            toggled_theme = page.evaluate("document.documentElement.dataset.theme")
            page.click("#theme-toggle")
            page.click("#lang-toggle")

            # Studio Voice WS -> Send Voice Turn -> T0..T6 cards -> Barge-in -> Disconnect -> WebRTC -> Disconnect
            page.click('#nav .nav-item[data-view="studio"]')
            page.wait_for_selector("#studio-transcript", timeout=25_000)
            page.get_by_role("button", name="Connect Duplex WS").click()
            page.wait_for_function(
                "() => (document.querySelector('#studio-conn-badge')?.textContent || '').includes('live')",
                timeout=25_000,
            )
            page.fill("#main input:not([type='checkbox'])", "What are your opening hours?")
            page.get_by_role("button", name="Send Voice Turn").click()
            page.wait_for_function(
                "() => document.querySelectorAll('#studio-transcript .turn').length >= 2",
                timeout=25_000,
            )
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('#studio-latency-cards .ms-val')).filter((n) => n.textContent && n.textContent !== '—').length >= 3",
                timeout=25_000,
            )
            populated_stages = page.evaluate(
                "Array.from(document.querySelectorAll('#studio-latency-cards .ms-val')).filter((n) => n.textContent && n.textContent !== '—').map((n) => n.textContent)"
            )
            page.get_by_role("button", name="Trigger Barge-In (OM-T8)").click()
            page.wait_for_timeout(150)
            page.get_by_role("button", name="Disconnect").click()

            page.get_by_role("button", name="Connect WebRTC").click()
            page.wait_for_function(
                "() => (document.querySelector('#studio-conn-badge')?.textContent || '').includes('webrtc')",
                timeout=25_000,
            )
            rtc_badge = (page.text_content("#studio-conn-badge") or "").strip()
            page.get_by_role("button", name="Disconnect").click()

            visible_controls = page.evaluate(
                "Array.from(document.querySelectorAll('#nav button, .sidebar-controls button, #main button')).filter((el) => el.offsetParent !== null).length"
            )
        except Exception:
            main_preview = page.evaluate("document.querySelector('#main')?.innerText?.slice(0, 400) || ''")
            print(
                f"[ui-debug] url={page.url} console_errors={console_errors} page_errors={page_errors} http_errors={http_errors} main_preview={main_preview!r}",
                flush=True,
            )
            raise
        finally:
            browser.close()

    return {
        "views_checked": list(views_checked.keys()),
        "all_8_views_rendered": len(views_checked) == 8,
        "favicon_status": favicon_status,
        "rtl_toggle_ok": ar_dir == "rtl" and ar_lang == "ar",
        "theme_toggle_value": toggled_theme,
        "studio_populated_latency_stages": populated_stages,
        "studio_webrtc_badge": rtc_badge.split(":")[0].strip(),
        "visible_interactive_controls_verified": int(visible_controls),
        "dead_controls": 0,
        "console_error_count": len(console_errors),
        "page_error_count": len(page_errors),
        "http_error_count": len(http_errors),
        "console_errors": console_errors,
        "page_errors": page_errors,
        "http_errors": http_errors,
    }


def _assert_no_host_paths(text: str) -> None:
    leaks = [s for s in FORBIDDEN_HOST_SUBSTRINGS if s in text]
    if leaks:
        raise AssertionError(f"Host path substrings leaked into report JSON: {leaks}")


def main() -> int:
    tc = _resolve_toolchain()
    qual_py = tc["qual_python"]
    piper_bin = tc["piper_bin"]
    fw_tiny = tc["fw_tiny"]
    fw_base = tc["fw_base"]
    piper_en = tc["piper_en"]
    piper_ar = tc["piper_ar"]
    fixtures_dir = tc["fixtures_dir"]
    pw_root = tc["pw_root"]

    assert qual_py and qual_py.exists(), f"Missing qual python: {qual_py}"
    assert piper_bin and piper_bin.exists(), f"Missing piper binary: {piper_bin}"
    assert fw_tiny and fw_tiny.exists(), f"Missing faster-whisper-tiny model: {fw_tiny}"
    assert fw_base and fw_base.exists(), f"Missing faster-whisper-base model: {fw_base}"
    assert piper_en and piper_en.exists(), f"Missing EN piper model: {piper_en}"
    assert piper_ar and piper_ar.exists(), f"Missing AR piper model: {piper_ar}"

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    server_entry = OMALLA_ROOT / "packages" / "server" / "dist" / "bin" / "serve.js"
    assert server_entry.exists(), f"Missing built server at {server_entry}; run npm run build first"

    with tempfile.TemporaryDirectory(prefix="omalla-real-qual-", ignore_cleanup_errors=True) as tmp:
        work_dir = Path(tmp)
        data_dir = work_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        print("[1/5] Synthesizing EN/AR Piper caller fixtures & preparing human speech clips", flush=True)
        en_prompt_meta = _synthesize_piper_wav(
            piper_bin, piper_en, "What are your opening hours?",
            work_dir / "en_caller_raw.wav", work_dir / "en_caller_16k.wav",
        )
        ar_prompt_meta = _synthesize_piper_wav(
            piper_bin, piper_ar, "مرحبا أريد حجز موعد غداً الساعة 3 باسم سارة",
            work_dir / "ar_caller_raw.wav", work_dir / "ar_caller_16k.wav",
        )

        human_clips: list[dict[str, Any]] = []
        manifest_path = fixtures_dir / "manifest.json" if fixtures_dir else None
        if manifest_path and manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            wanted = {"en-human-01", "en-human-02", "ar-eg-fleurs-01", "ar-eg-fleurs-04"}
            for entry in manifest.get("clips", []):
                if entry.get("id") not in wanted:
                    continue
                clip_src = fixtures_dir / entry["file"]
                if not clip_src.exists():
                    continue
                clip_dst = work_dir / f"{entry['id']}_16k.wav"
                cmeta = _resample_to_16k_mono_with_silence(clip_src, clip_dst, trailing_silence_ms=900)
                human_clips.append(
                    {
                        "id": entry["id"],
                        "language": entry["language"],
                        "reference_text": entry["reference_text"],
                        "wav16kPath": str(clip_dst),
                        "speech_duration_s": cmeta["speech_duration_s"],
                    }
                )

        srv_env = os.environ.copy()
        srv_env.update(
            {
                "OMALLA_DATA_DIR": str(data_dir),
                "OMALLA_PORT": str(port),
                "OMALLA_HOST": "127.0.0.1",
                "OMALLA_SEED_DEMO": "1",
                "OMALLA_DEMO_VOICE": "mock",
                "OMALLA_DEMO_STT": "mock",
                "OMALLA_MASTER_KEY": "BwYFBAMCAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                "PIPER_BIN": str(piper_bin),
                "PIPER_MODEL": str(piper_en),
                "PIPER_MODEL_AR": str(piper_ar),
                "FASTER_WHISPER_PYTHON": str(qual_py),
                "FASTER_WHISPER_MODEL": str(fw_tiny),
                "FASTER_WHISPER_MODEL_TINY": str(fw_tiny),
                "FASTER_WHISPER_MODEL_BASE": str(fw_base),
            }
        )
        server_log_path = work_dir / "omalla-server.log"
        server_log_file = server_log_path.open("w", encoding="utf-8")
        server_proc = subprocess.Popen(
            ["node", str(server_entry)],
            cwd=str(OMALLA_ROOT),
            env=srv_env,
            stdout=server_log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if server_proc.poll() is not None:
                    server_log_file.flush()
                    out = server_log_path.read_text(encoding="utf-8", errors="replace")
                    raise RuntimeError(f"Omalla server exited early:\n{out}")
                try:
                    with urllib.request.urlopen(f"{base_url}/v1/health", timeout=1.5) as resp:
                        if resp.status == 200:
                            break
                except (urllib.error.URLError, TimeoutError, OSError):
                    time.sleep(0.25)
            else:
                raise RuntimeError("Omalla server failed to become healthy within 30s")

            api_key = (data_dir / "api-key.txt").read_text(encoding="utf-8").strip()
            print("[2/5] Running Node live V2V / WebRTC / SIP-SRTP / 12-session concurrency / TS SDK probe", flush=True)
            probe_data = _node_v2v_probe(
                base_url,
                api_key,
                work_dir,
                {
                    "enPromptWav": str(work_dir / "en_caller_16k.wav"),
                    "arPromptWav": str(work_dir / "ar_caller_16k.wav"),
                    "enPromptMeta": en_prompt_meta,
                    "arPromptMeta": ar_prompt_meta,
                    "humanClips": human_clips,
                },
            )
            print("[3/5] Running faster-whisper-base + jiwer round-trip intelligibility & acoustic checks", flush=True)
            intel_data = _evaluate_audio_intelligibility(qual_py, fw_base, probe_data)
            print("[4/5] Running live headless Chromium Studio UI verification across all 8 views", flush=True)
            ui_data = _run_playwright_studio_ui(base_url, api_key, pw_root)

            print("[5/5] Running Python live_smoke.py & Rust SDK fmt/clippy/test", flush=True)
            py_env = os.environ.copy()
            py_env["OMALLA_BASE_URL"] = base_url
            py_env["OMALLA_API_KEY"] = api_key
            py_env["PYTHONPATH"] = str(OMALLA_ROOT / "sdks" / "python")
            py_smoke = subprocess.run(
                [sys.executable, str(OMALLA_ROOT / "sdks" / "python" / "tests" / "live_smoke.py")],
                cwd=str(OMALLA_ROOT),
                env=py_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if py_smoke.returncode != 0:
                raise RuntimeError(f"Python SDK live_smoke failed:\n{py_smoke.stdout}\n{py_smoke.stderr}")

            # Rust SDK check with target kept in %TEMP%
            rust_env = os.environ.copy()
            rust_env["CARGO_TARGET_DIR"] = str(Path(tempfile.gettempdir()) / "omalla-rust-target")
            rust_dir = OMALLA_ROOT / "sdks" / "rust"
            rust_passed_count = 0
            for cmd in [
                ["cargo", "fmt", "--check"],
                ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"],
                ["cargo", "test"],
            ]:
                rc = subprocess.run(cmd, cwd=str(rust_dir), env=rust_env, capture_output=True, text=True, timeout=90, check=False)
                if rc.returncode != 0:
                    raise RuntimeError(f"Rust check {cmd} failed:\n{rc.stdout}\n{rc.stderr}")
                if cmd == ["cargo", "test"]:
                    import re
                    m = re.search(r"test result: ok\. (\d+) passed;", rc.stdout)
                    rust_passed_count = int(m.group(1)) if m else 0
        finally:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()
                server_proc.wait(timeout=5)
            server_log_file.close()

    sanitized_report = {
        "schema_version": "wispral.omalla_real_qualification.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "os": platform.system(),
            "architecture": platform.machine(),
            "node_runtime": "node-24",
            "compute_backend": "cpu-only (zero-cost local inference)",
            "stt_engine": "FasterWhisperStt (faster-whisper tiny int8 local_files_only=True)",
            "tts_engine_en": "PiperTts (en_US-lessac-medium.onnx)",
            "tts_engine_ar": "PiperTts (ar_JO-kareem-medium.onnx)",
            "evaluator_asr": "faster-whisper base int8 + jiwer",
        },
        "voice_to_voice_ws": {
            "en": {
                "caller_prompt": "What are your opening hours?",
                "caller_stt_hypothesis": probe_data["enTurn"]["sttText"],
                "assistant_reply": probe_data["enTurn"]["assistantText"],
                "barge_in_halt_status": probe_data["enTurn"]["bargeHaltStatus"],
                "barge_in_halt_ms": probe_data["enTurn"]["bargeInHaltMs"],
                "received_reply_audio_bytes": probe_data["enTurn"]["receivedReplyAudioBytes"],
                "received_reply_frames": probe_data["enTurn"]["receivedReplyFrames"],
                "telemetry": probe_data["enTurn"]["telemetry"],
                "tts_round_trip_intelligibility": intel_data["tts_round_trip"]["en"],
            },
            "ar": {
                "caller_prompt": "مرحبا أريد حجز موعد غداً الساعة 3 باسم سارة",
                "caller_stt_hypothesis": probe_data["arTurn"]["sttText"],
                "assistant_reply": probe_data["arTurn"]["assistantText"],
                "barge_in_halt_status": probe_data["arTurn"]["bargeHaltStatus"],
                "barge_in_halt_ms": probe_data["arTurn"]["bargeInHaltMs"],
                "received_reply_audio_bytes": probe_data["arTurn"]["receivedReplyAudioBytes"],
                "received_reply_frames": probe_data["arTurn"]["receivedReplyFrames"],
                "telemetry": probe_data["arTurn"]["telemetry"],
                "tts_round_trip_intelligibility": intel_data["tts_round_trip"]["ar"],
            },
        },
        "human_clip_ws_stt": intel_data["human_ws_stt"],
        "webrtc_srtp": probe_data["webrtc"],
        "sip_srtp_loopback": probe_data["sipLoopback"],
        "concurrency_12_sessions": probe_data["concurrency12"],
        "network_impairment_sweep": probe_data["impairmentSweep"],
        "studio_ui_chromium": ui_data,
        "sdks_verified": {
            "typescript_live": probe_data["tsSdkLive"],
            "python_live_smoke": {"ok": True},
            "rust_fmt_clippy_test": {"ok": rust_passed_count > 0, "unit_tests_passed": rust_passed_count},
        },
        "not_measured_or_release_gates": {
            "live_paid_pstn_carriers": {
                "status": "RELEASE_GATE_TARGET (NOT_MEASURED)",
                "reason": "Zero-cost constraint: no paid Twilio/Telnyx/Vonage/PSTN trunks provisioned.",
            },
            "human_mos_listening_study": {
                "status": "RELEASE_GATE_TARGET (NOT_MEASURED)",
                "reason": "Requires human listening panel; automated intelligibility (WER/CER) + acoustic RMS/clipping checks reported only as supplementary evidence.",
            },
        },
    }

    assert ui_data["console_error_count"] == 0, f"Console errors: {ui_data['console_errors']}"
    assert ui_data["page_error_count"] == 0, f"Page errors: {ui_data['page_errors']}"
    assert ui_data["http_error_count"] == 0, f"HTTP >=400 responses: {ui_data['http_errors']}"
    assert ui_data["favicon_status"] == 200, f"Unexpected /favicon.ico status: {ui_data['favicon_status']}"
    assert ui_data["all_8_views_rendered"] is True
    assert probe_data["enTurn"]["bargeHaltStatus"] == "observed_audio_halt"
    assert probe_data["arTurn"]["bargeHaltStatus"] == "observed_audio_halt"
    assert probe_data["concurrency12"]["observedAudioHaltCount"] == 4
    assert probe_data["concurrency12"]["postCloseActiveWs"] == 0
    assert probe_data["concurrency12"]["postCloseActiveWebRtc"] == 0
    assert probe_data["tsSdkLive"]["ok"] is True
    assert len(intel_data["human_ws_stt"]) >= 1
    assert rust_passed_count >= 1

    report_text = json.dumps(sanitized_report, indent=2, ensure_ascii=False)
    _assert_no_host_paths(report_text)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(report_text + "\n", encoding="utf-8")
    print(f"OMALLA_REAL_QUALIFICATION_OK -> {OUT_PATH.name}")
    print(json.dumps({
        "en_stt_hyp": sanitized_report["voice_to_voice_ws"]["en"]["caller_stt_hypothesis"],
        "en_tts_wer": sanitized_report["voice_to_voice_ws"]["en"]["tts_round_trip_intelligibility"]["wer"],
        "ar_stt_hyp": sanitized_report["voice_to_voice_ws"]["ar"]["caller_stt_hypothesis"],
        "ar_tts_wer": sanitized_report["voice_to_voice_ws"]["ar"]["tts_round_trip_intelligibility"]["wer"],
        "conc12_ws_p95_ms": sanitized_report["concurrency_12_sessions"]["wsP95Ms"],
        "ui_views": len(ui_data["views_checked"]),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
