import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import dgram from "node:dgram";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { ConversationEngine, silenceWav, silentLogger, newId, nowIso } from "@omalla/core";
import type { Agent, Call } from "@omalla/core";
import {
  DemoLlm,
  FasterWhisperStt,
  MockStt,
  WispralCoreTts,
  buildWispralCoreSpeakArgs,
  resolveProviders,
  shutdownFasterWhisperWorkers,
} from "@omalla/providers";
import {
  BoundedJitterBuffer,
  OmallaRuntime,
  RealtimeDuplexSession,
  buildApp,
  buildStunBindingRequest,
  loadConfig,
} from "@omalla/server";
import {
  RTP_PT_PCMU,
  Rfc4733DtmfReceiver,
  SipLoopbackPeer,
  SipStack,
  SrtpContext,
  buildRfc4733DigitBurst,
  decodeRtpPacket,
  encodeMulaw,
  encodeRtpPacket,
  formatSdesCryptoAttribute,
  parseSdesLine,
  serializeSdesLine,
} from "@omalla/telephony";

interface NativeWs {
  binaryType: string;
  send(data: string | Uint8Array | Buffer): void;
  close(): void;
  addEventListener(type: "message", listener: (ev: { data: string | ArrayBuffer }) => void): void;
  addEventListener(type: "close", listener: (ev: { code: number }) => void): void;
  addEventListener(type: "error", listener: (ev: unknown) => void): void;
}
const NativeWebSocket = (globalThis as unknown as { WebSocket: new (url: string) => NativeWs }).WebSocket;

function mulberry32(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function makeSpeechFrame8k(amplitude = 8000): Int16Array {
  const frame = new Int16Array(160);
  for (let i = 0; i < 160; i += 1) {
    frame[i] = Math.round(Math.sin((2 * Math.PI * 440 * i) / 8000) * amplitude);
  }
  return frame;
}

function runImpairedPacketSchedule(lossRate: number, seed: number) {
  const rand = mulberry32(seed);
  const jb = new BoundedJitterBuffer({
    maxDepthFrames: 16,
    reorderWindowFrames: 3,
    frameSamples: 160,
  });

  const totalFrames = 240;
  const deliverySlots = new Map<number, Array<{ seq: number; samples: Int16Array }>>();
  let dropped = 0;

  for (let seq = 0; seq < totalFrames; seq += 1) {
    if (rand() < lossRate) {
      dropped += 1;
      continue;
    }
    // 20-80ms out-of-order jitter (1 to 4 20ms frame slots)
    const jitterSlots = 1 + Math.floor(rand() * 4);
    const deliverAt = seq + (rand() < 0.45 ? jitterSlots : 0);
    const list = deliverySlots.get(deliverAt) ?? [];
    list.push({ seq, samples: makeSpeechFrame8k(6000 + (seq % 7) * 400) });
    deliverySlots.set(deliverAt, list);
  }

  let duplicateInjected = false;
  let maxQueuedSeen = 0;
  const orderedFrames: Int16Array[] = [];

  for (let tick = 0; tick < totalFrames + 6; tick += 1) {
    const arrivals = deliverySlots.get(tick) ?? [];
    for (let i = arrivals.length - 1; i >= 0; i -= 1) {
      const pkt = arrivals[i]!;
      const res = jb.push(pkt.seq, pkt.samples);
      if (res.accepted && !duplicateInjected) {
        duplicateInjected = true;
        const dup = jb.push(pkt.seq, pkt.samples);
        assert.equal(dup.accepted, false);
        assert.equal(dup.reason, "duplicate");
      }
      maxQueuedSeen = Math.max(maxQueuedSeen, jb.stats().queuedFrames);
    }
    if (tick >= 3) {
      orderedFrames.push(jb.pop().samples);
    }
  }
  return { stats: jb.stats(), dropped, maxQueuedSeen, orderedFrames };
}

function makeTestAgent(tenantId: string, id = "agt_impair"): Agent {
  const now = nowIso();
  return {
    id,
    tenantId,
    name: "Impairment Test Agent",
    description: "Offline V2V test agent",
    status: "published",
    version: 1,
    createdAt: now,
    updatedAt: now,
    config: {
      firstMessage: "Welcome to Omalla support, please tell me how I can help you today.",
      systemPrompt: "Be concise.",
      model: { provider: "mock", model: "demo", temperature: 0.2, maxTokens: 200 },
      voice: { provider: "mock", voiceId: "demo", speed: 1 },
      transcriber: { provider: "mock", language: "en-US" },
      language: "en-US",
      tools: [],
      knowledgeBaseIds: [],
      maxDurationSec: 300,
      silenceTimeoutSec: 12,
      endCallPhrases: ["goodbye"],
      interruption: { enabled: true, minWords: 1 },
      recording: { enabled: false, consentAnnouncement: false },
      variables: {},
    },
  };
}

test("Impairment: BoundedJitterBuffer & RealtimeDuplexSession handle 2%/5%/10% packet loss + 20-80ms jitter safely", async () => {
  const r2 = runImpairedPacketSchedule(0.02, 1001);
  const r5 = runImpairedPacketSchedule(0.05, 1002);
  const r10 = runImpairedPacketSchedule(0.10, 1003);

  assert.ok(r2.maxQueuedSeen <= 16 && r5.maxQueuedSeen <= 16 && r10.maxQueuedSeen <= 16);
  assert.ok(r2.stats.plcCount > 0, `expected >0 PLC under 2% loss, got ${r2.stats.plcCount}`);
  assert.ok(
    r10.stats.plcCount > r5.stats.plcCount && r5.stats.plcCount > r2.stats.plcCount,
    `expected monotonic PLC counts: 2%=${r2.stats.plcCount}, 5%=${r5.stats.plcCount}, 10%=${r10.stats.plcCount}`,
  );
  assert.equal(r2.stats.duplicateCount, 1);

  // Feed 10% impaired PCMU frames out-of-order directly into a live RealtimeDuplexSession
  const agent = makeTestAgent("ten_impair");
  const now = nowIso();
  const call: Call = {
    id: newId("call"),
    tenantId: "ten_impair",
    direction: "inbound",
    status: "in_progress",
    from: "test",
    to: `agent:${agent.id}`,
    agentId: agent.id,
    agentVersion: 1,
    startedAt: now,
    transcript: [],
    messages: [],
    variables: {},
    metadata: {},
    metrics: { turnCount: 0, turnLatenciesMs: [], totalTokensIn: 0, totalTokensOut: 0, toolCalls: 0, interruptions: 0 },
    simulation: true,
  };

  let fakeNowMs = 0;
  const engine = new ConversationEngine({
    call,
    agent,
    llm: new DemoLlm(),
    tts: { id: "mock", synthesize: async () => ({ mimeType: "audio/wav", data: silenceWav(400), durationMs: 400 }) },
    tools: { execute: async () => ({ ok: true }) },
    logger: silentLogger,
    clock: () => fakeNowMs,
  });

  const events: Array<Record<string, unknown>> = [];
  const session = new RealtimeDuplexSession({
    engine,
    stt: new MockStt(["What are your opening hours?"]),
    codec: "pcmu",
    sampleRate: 8000,
    sinkAckSupported: true,
    autoPace: false,
    clock: () => fakeNowMs,
    logger: silentLogger,
    sink: {
      bufferedAmount: 0,
      sendJson: (ev) => events.push(ev),
      sendBinaryAudio: () => {},
      close: () => {},
    },
  });

  await session.start();
  const rand = mulberry32(42);
  for (let seq = 0; seq < 60; seq += 1) {
    if (rand() < 0.1) continue;
    const wireSeq = seq % 2 === 1 && seq > 1 ? seq - 1 : seq;
    session.handleBinaryFrame(encodeMulaw(makeSpeechFrame8k(500)), wireSeq);
  }
  fakeNowMs = 500;
  await session.handleControlMessage({ type: "utterance.text", text: "What are your opening hours?" });
  fakeNowMs = 525;
  assert.equal(session.pacer.tick(), true);
  const tlm = session.telemetrySnapshot().turns[0];
  assert.ok(tlm && tlm.t4FinalSttMs !== null && tlm.t5FirstTokenMs !== null && tlm.t6FirstAudioFrameMs !== null);
  assert.ok(events.some((e) => e.type === "telemetry.latency"));
  await session.close();
});

test("Offline V2V resilience: mid-call WS drop + 4401 token replay block + reconnect, RFC4733 & webhook replay, 12 concurrent calls, and restart persistence", async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), "omalla-impair-e2e-"));
  const prevVoice = process.env.OMALLA_DEMO_VOICE;
  const prevStt = process.env.OMALLA_DEMO_STT;
  process.env.OMALLA_DEMO_VOICE = "mock";
  process.env.OMALLA_DEMO_STT = "mock";

  const masterKey = Buffer.alloc(32, 13).toString("base64");
  let runtime = await OmallaRuntime.open(
    loadConfig({ dataDir: dir, seedDemo: true, masterKey }),
    { offlineProviders: true },
  );
  let app = await buildApp(runtime);
  let address = await app.listen({ host: "127.0.0.1", port: 0 });
  const wsBase = address.replace(/^http/, "ws");

  const tenant = runtime.db.col("tenants").list()[0]!;
  const agent = runtime.db.col("agents").list((a: Agent) => a.tenantId === tenant.id)[0]!;
  const apiKey = (await runtime.issueApiKey(tenant.id, "resilience-test", "owner")).token;

  try {
    // 1. Mid-call WS drop + single-use token replay denial (4401) + fresh-token reconnect
    const tok1Res = await app.inject({
      method: "POST",
      url: "/v1/realtime/token",
      headers: { authorization: `Bearer ${apiKey}` },
      payload: { agentId: agent.id, ttlSec: 60 },
    });
    assert.equal(tok1Res.statusCode, 201);
    const { token: tok1 } = tok1Res.json() as { token: string };

    await new Promise<void>((resolve, reject) => {
      const ws = new NativeWebSocket(`${wsBase}/v1/realtime/ws?token=${encodeURIComponent(tok1)}&codec=pcm16`);
      ws.addEventListener("error", (err) => reject(new Error(String(err))));
      ws.addEventListener("message", (msg) => {
        if (typeof msg.data !== "string") return;
        const ev = JSON.parse(msg.data) as { type: string };
        if (ev.type === "session.ready") {
          ws.send(JSON.stringify({ type: "utterance.text", text: "hours" }));
          // Abruptly drop socket mid-turn before turn finishes
          setTimeout(() => ws.close(), 15);
        }
      });
      ws.addEventListener("close", () => resolve());
    });

    const replayCode = await new Promise<number>((resolve) => {
      const wsReplay = new NativeWebSocket(`${wsBase}/v1/realtime/ws?token=${encodeURIComponent(tok1)}`);
      wsReplay.addEventListener("close", (ev) => resolve(ev.code));
    });
    assert.equal(replayCode, 4401);

    const tok2Res = await app.inject({
      method: "POST",
      url: "/v1/realtime/token",
      headers: { authorization: `Bearer ${apiKey}` },
      payload: { agentId: agent.id, ttlSec: 60 },
    });
    const { token: tok2 } = tok2Res.json() as { token: string };
    const reconnectedTelemetry = await new Promise<boolean>((resolve, reject) => {
      let sawTelemetry = false;
      const ws = new NativeWebSocket(`${wsBase}/v1/realtime/ws?token=${encodeURIComponent(tok2)}&codec=pcm16`);
      ws.addEventListener("error", (err) => reject(new Error(String(err))));
      ws.addEventListener("message", (msg) => {
        if (typeof msg.data !== "string") return;
        const ev = JSON.parse(msg.data) as { type: string };
        if (ev.type === "session.ready") {
          ws.send(JSON.stringify({ type: "utterance.text", text: "What are your opening hours?" }));
        } else if (ev.type === "telemetry.latency") {
          sawTelemetry = true;
          ws.close();
        }
      });
      ws.addEventListener("close", () => resolve(sawTelemetry));
    });
    assert.equal(reconnectedTelemetry, true);

    // 2. Duplicate RFC 4733 DTMF & Standard Webhooks replay rejection (409)
    const dtmfReceiver = new Rfc4733DtmfReceiver();
    const digitsOut: string[] = [];
    let dSeq = 1;
    let dTs = 160;
    for (const d of ["4", "2", "#"]) {
      const burst = buildRfc4733DigitBurst({ digit: d, ssrc: 0x22334455, startSeq: dSeq, eventTimestamp: dTs });
      dSeq = burst.nextSeq;
      dTs = burst.nextTimestamp;
      for (const raw of burst.packets) {
        const pkt = decodeRtpPacket(raw);
        digitsOut.push(...dtmfReceiver.push(pkt));
        digitsOut.push(...dtmfReceiver.push(pkt));
      }
    }
    assert.equal(digitsOut.join(""), "42#");

    const wfRes = await app.inject({
      method: "POST",
      url: "/v1/workflows",
      headers: { authorization: `Bearer ${apiKey}` },
      payload: {
        name: "Impairment Hook Flow",
        status: "active",
        trigger: { type: "webhook", config: { path: "orders" } },
      },
    });
    assert.equal(wfRes.statusCode, 201);

    const secretRaw = Buffer.from("fedcba9876543210fedcba9876543210", "utf8");
    await app.inject({
      method: "PUT",
      url: "/v1/credentials/WEBHOOK_SECRET",
      headers: { authorization: `Bearer ${apiKey}` },
      payload: { value: `whsec_${secretRaw.toString("base64")}`, provider: "standard-webhooks" },
    });
    const whBody = '{"event":"call.sync","seq":1}';
    const whTs = String(Math.floor(Date.now() / 1000));
    const whId = "msg_impair_persist_1";
    const whSig = createHmac("sha256", secretRaw)
      .update(Buffer.concat([Buffer.from(`${whId}.${whTs}.`, "utf8"), Buffer.from(whBody, "utf8")]))
      .digest("base64");
    const whHeaders = {
      authorization: `Bearer ${apiKey}`,
      "content-type": "application/json",
      "webhook-id": whId,
      "webhook-timestamp": whTs,
      "webhook-signature": `v1,${whSig}`,
    };
    assert.equal((await app.inject({ method: "POST", url: "/v1/hooks/orders", headers: whHeaders, payload: whBody })).statusCode, 202);
    assert.equal((await app.inject({ method: "POST", url: "/v1/hooks/orders", headers: whHeaders, payload: whBody })).statusCode, 409);

    // 3. 12 concurrent live sessions: 4 WS + 4 WebRTC + 4 SIP/SRTP loopback
    const sipStack = new SipStack({ gatewayToken: "impair-gw-token-123456" });
    sipStack.on("call.audio", ({ callId, payload }) => sipStack.sendAudioFrame(callId, payload));
    const sipPorts = await sipStack.start();
    assert.ok(sipPorts.udpPort, "sip UDP port should bind on loopback");
    const sipUdpPort = sipPorts.udpPort;
    const sipPeers: SipLoopbackPeer[] = [];

    try {
      const wsTasks = Array.from({ length: 4 }, async () => {
        const tRes = await app.inject({
          method: "POST",
          url: "/v1/realtime/token",
          headers: { authorization: `Bearer ${apiKey}` },
          payload: { agentId: agent.id, ttlSec: 60 },
        });
        const { token } = tRes.json() as { token: string };
        return new Promise<string | null>((resolve, reject) => {
          let haltStatus: string | null = null;
          let sentBargeIn = false;
          const ws = new NativeWebSocket(`${wsBase}/v1/realtime/ws?token=${encodeURIComponent(token)}&codec=pcmu&sinkAck=1`);
          ws.binaryType = "arraybuffer";
          ws.addEventListener("error", (err) => reject(new Error(String(err))));
          ws.addEventListener("message", (msg) => {
            if (typeof msg.data !== "string") {
              if (!sentBargeIn) {
                sentBargeIn = true;
                ws.send(JSON.stringify({ type: "barge_in" }));
              }
              return;
            }
            const ev = JSON.parse(msg.data) as { type: string; turnEpoch?: number; t2HaltStatus?: string };
            if (ev.type === "audio.clear") {
              ws.send(JSON.stringify({ type: "clear.ack", turnEpoch: ev.turnEpoch }));
            } else if (ev.type === "barge_in.halt") {
              haltStatus = ev.t2HaltStatus ?? null;
              ws.close();
            }
          });
          ws.addEventListener("close", () => resolve(haltStatus));
        });
      });

      const rtcTasks = Array.from({ length: 4 }, async () => {
        const sdesOffer = formatSdesCryptoAttribute(1);
        const offerRes = await app.inject({
          method: "POST",
          url: "/v1/realtime/webrtc/offer",
          headers: { authorization: `Bearer ${apiKey}` },
          payload: {
            agentId: agent.id,
            sinkAckSupported: true,
            sdp: [
              "v=0",
              "o=- 1 1 IN IP4 127.0.0.1",
              "s=-",
              "t=0 0",
              "m=audio 9 RTP/SAVP 0 101",
              "c=IN IP4 127.0.0.1",
              "a=ice-ufrag:uclient",
              "a=ice-pwd:pclient1234567890",
              "a=rtpmap:0 PCMU/8000",
              "a=rtpmap:101 telephone-event/8000",
              serializeSdesLine(sdesOffer),
            ].join("\r\n") + "\r\n",
          },
        });
        assert.equal(offerRes.statusCode, 201);
        const neg = offerRes.json() as {
          sessionId: string;
          localUdpPort: number;
          localIceUfrag: string;
          localIcePwd: string;
          sdpAnswer: string;
        };
        const ansCrypto = neg.sdpAnswer.split(/\r?\n/).map((l) => (l.startsWith("a=crypto:") ? parseSdesLine(l) : null)).find(Boolean);
        assert.ok(ansCrypto);
        const rx = new SrtpContext(ansCrypto.keyMaterial);
        const tx = new SrtpContext(sdesOffer.keyMaterial);
        const udp = dgram.createSocket("udp4");
        await new Promise<void>((r) => udp.bind(0, "127.0.0.1", () => r()));
        try {
          let receivedSrtpAudio = 0;
          const gotAudio = new Promise<void>((resolve) => {
            udp.on("message", (pkt) => {
              if (pkt.length >= 12 && ((pkt[0] ?? 0) & 0xc0) === 0x80) {
                rx.unprotect(pkt);
                receivedSrtpAudio += 1;
                if (receivedSrtpAudio >= 1) resolve();
              }
            });
          });
          udp.send(buildStunBindingRequest(`${neg.localIceUfrag}:uclient`, neg.localIcePwd), neg.localUdpPort, "127.0.0.1");
          await gotAudio;
          const rtp = encodeRtpPacket({ marker: true, payloadType: RTP_PT_PCMU, sequenceNumber: 1, timestamp: 160, ssrc: 0x3344 }, encodeMulaw(makeSpeechFrame8k()));
          udp.send(tx.protect(rtp), neg.localUdpPort, "127.0.0.1");
          const status = await app.inject({ method: "GET", url: `/v1/realtime/webrtc/${neg.sessionId}`, headers: { authorization: `Bearer ${apiKey}` } });
          assert.equal((status.json() as { iceState: string }).iceState, "connected");
          return receivedSrtpAudio;
        } finally {
          await app.inject({ method: "DELETE", url: `/v1/realtime/webrtc/${neg.sessionId}`, headers: { authorization: `Bearer ${apiKey}` } });
          await new Promise<void>((r) => udp.close(() => r()));
        }
      });

      const sipTasks = Array.from({ length: 4 }, async (_, idx) => {
        const peer = new SipLoopbackPeer();
        sipPeers.push(peer);
        await peer.bind();
        const call = await peer.placeCall({
          targetPort: sipUdpPort,
          gatewayToken: "impair-gw-token-123456",
          transport: "udp",
        });
        const frame = new Uint8Array(160).fill(0x40 + idx);
        peer.sendSrtpMulawFrame(frame);
        for (let i = 0; i < 40 && call.receivedAudioFrames.length === 0; i += 1) {
          await new Promise((r) => setTimeout(r, 10));
        }
        assert.ok(call.receivedAudioFrames.length >= 1);
        await peer.hangup(sipUdpPort, { gatewayToken: "impair-gw-token-123456" });
        return call.receivedAudioFrames.length;
      });

      const [wsHalts, rtcFrames, sipFrames] = await Promise.all([
        Promise.all(wsTasks),
        Promise.all(rtcTasks),
        Promise.all(sipTasks),
      ]);
      assert.equal(wsHalts.length, 4);
      assert.ok(wsHalts.every((s) => s === "observed_audio_halt"));
      assert.ok(rtcFrames.every((n) => n >= 1));
      assert.ok(sipFrames.every((n) => n >= 1));
    } finally {
      await Promise.all(sipPeers.map((p) => p.close().catch(() => {})));
      await sipStack.close();
    }

    // Verify 0 leaked WS or WebRTC sessions after concurrency fan-out (allow brief server close tick)
    let sipJson = { activeRealtimeWs: -1, activeWebRtcSessions: -1 };
    for (let i = 0; i < 30; i += 1) {
      const sipStatus = await app.inject({
        method: "GET",
        url: "/v1/telephony/sip/status",
        headers: { authorization: `Bearer ${apiKey}` },
      });
      sipJson = sipStatus.json() as { activeRealtimeWs: number; activeWebRtcSessions: number };
      if (sipJson.activeRealtimeWs === 0 && sipJson.activeWebRtcSessions === 0) break;
      await new Promise((r) => setTimeout(r, 15));
    }
    assert.equal(sipJson.activeRealtimeWs, 0);
    assert.equal(sipJson.activeWebRtcSessions, 0);

    // 4. Close and reopen persistence recovery check
    const simCallRes = await app.inject({
      method: "POST",
      url: "/v1/calls",
      headers: { authorization: `Bearer ${apiKey}` },
      payload: { agentId: agent.id, say: ["What are your opening hours?"] },
    });
    assert.equal(simCallRes.statusCode, 201);
    const persistedCallId = (simCallRes.json() as { id: string }).id;

    await app.close();
    await runtime.close();

    runtime = await OmallaRuntime.open(loadConfig({ dataDir: dir, seedDemo: false, masterKey }), { offlineProviders: true });
    app = await buildApp(runtime);
    address = await app.listen({ host: "127.0.0.1", port: 0 });

    const callAfterRestart = await app.inject({
      method: "GET",
      url: `/v1/calls/${persistedCallId}`,
      headers: { authorization: `Bearer ${apiKey}` },
    });
    assert.equal(callAfterRestart.statusCode, 200);
    assert.equal((callAfterRestart.json() as { id: string }).id, persistedCallId);

    // Durable replay claim MUST survive close/reopen
    const replayAfterRestart = await app.inject({
      method: "POST",
      url: "/v1/hooks/orders",
      headers: whHeaders,
      payload: whBody,
    });
    assert.equal(replayAfterRestart.statusCode, 409);
  } finally {
    if (prevVoice === undefined) delete process.env.OMALLA_DEMO_VOICE;
    else process.env.OMALLA_DEMO_VOICE = prevVoice;
    if (prevStt === undefined) delete process.env.OMALLA_DEMO_STT;
    else process.env.OMALLA_DEMO_STT = prevStt;
    await app.close();
    await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("FasterWhisperStt contract & path-injection guards + Bilingual Arabic DemoLlm", async () => {
  await assert.rejects(() => new FasterWhisperStt({ modelPath: "" }).transcribe(new Uint8Array(44)), /invalid faster-whisper modelPath/);
  await assert.rejects(() => new FasterWhisperStt({ modelPath: "-flag" }).transcribe(new Uint8Array(44)), /invalid faster-whisper modelPath/);
  await assert.rejects(() => new FasterWhisperStt({ modelPath: "ok", pythonPath: "py\n-bad" }).transcribe(new Uint8Array(44)), /invalid faster-whisper pythonPath/);

  const providerCtx = { logger: silentLogger, resolveCredential: async () => undefined };
  const badAgent: Agent = makeTestAgent("ten_sec");
  badAgent.config.transcriber = { provider: "faster-whisper", model: "/etc/passwd" };
  await assert.rejects(() => resolveProviders(badAgent, providerCtx), /invalid faster-whisper model identifier/);

  badAgent.config.transcriber = { provider: "faster-whisper", model: "..\\models\\tiny" };
  await assert.rejects(() => resolveProviders(badAgent, providerCtx), /invalid faster-whisper model identifier/);

  // Principle XXI: local faster-whisper MUST NOT fall back to paid OpenAI
  badAgent.config.transcriber = {
    provider: "faster-whisper",
    model: "tiny",
    fallbacks: [{ provider: "openai", credentialRef: "OPENAI_KEY" }],
  };
  await assert.rejects(() => resolveProviders(badAgent, providerCtx), /cannot configure paid fallback/i);

  // Bilingual DemoLlm Arabic booking slot extraction + tool execution
  const demo = new DemoLlm({ bookingTool: "book_appointment" });
  let reply1 = "";
  for await (const ev of demo.chat({
    messages: [{ role: "user", content: "مرحبا أريد حجز موعد غداً الساعة 3 باسم سارة" }],
    tools: [],
  })) {
    if (ev.type === "text") reply1 += ev.text;
  }
  assert.match(reply1, /سارة/);
  assert.match(reply1, /هل أحجز/);

  let toolCalled: { name: string; arguments: string } | null = null;
  for await (const ev of demo.chat({
    messages: [
      { role: "user", content: "مرحبا أريد حجز موعد غداً الساعة 3 باسم سارة" },
      { role: "assistant", content: reply1 },
      { role: "user", content: "نعم" },
    ],
    tools: [],
  })) {
    if (ev.type === "tool_call") toolCalled = ev.toolCall;
  }
  assert.equal(toolCalled?.name, "book_appointment");
  const args = JSON.parse(toolCalled!.arguments) as { name: string; when: string };
  assert.equal(args.name, "سارة");
  assert.match(args.when, /غداً/);
});

test("Auth rate limiter allows bursts of valid API requests while throttling invalid auth attempts (429)", async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), "omalla-authlim-"));
  const runtime = await OmallaRuntime.open(
    loadConfig({ dataDir: dir, seedDemo: true, masterKey: Buffer.alloc(32, 17).toString("base64") }),
    { offlineProviders: true },
  );
  const tenant = runtime.db.col("tenants").list()[0]!;
  const apiKey = (await runtime.issueApiKey(tenant.id, "burst-test", "owner")).token;
  const app = await buildApp(runtime);
  try {
    // 35 consecutive valid requests MUST all return 200 (never 429 from authLimiter)
    for (let i = 0; i < 35; i += 1) {
      const okRes = await app.inject({
        method: "GET",
        url: "/v1/me",
        headers: { authorization: `Bearer ${apiKey}` },
      });
      assert.equal(okRes.statusCode, 200, `valid request #${i + 1} failed with ${okRes.statusCode}`);
    }

    // 30 failed attempts with rotating prefixes return 401, 31st returns 429
    for (let i = 0; i < 30; i += 1) {
      const badRes = await app.inject({
        method: "GET",
        url: "/v1/me",
        headers: { authorization: `Bearer omk_badprefix_${i}_invalidsecret` },
      });
      assert.equal(badRes.statusCode, 401);
    }
    const throttled = await app.inject({
      method: "GET",
      url: "/v1/me",
      headers: { authorization: `Bearer omk_badprefix_30_invalidsecret` },
    });
    assert.equal(throttled.statusCode, 429);
    assert.match(throttled.body, /too many authentication attempts/i);
  } finally {
    await app.close();
    await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("WispralCoreTts Clap CLI arg builder & FasterWhisperStt shutdown/abort safety", async () => {
  const args = buildWispralCoreSpeakArgs("-dash-prefixed text", "/tmp/out.wav", {
    voiceId: "catalog:wispral:ar-01",
    language: "ar-SA",
  });
  assert.deepEqual(args, [
    "speak",
    "--output",
    "/tmp/out.wav",
    "--voice",
    "catalog:wispral:ar-01",
    "--lang",
    "ar-SA",
    "--",
    "-dash-prefixed text",
  ]);
  const tts = new WispralCoreTts({
    baseUrl: "http://127.0.0.1:9999",
    fetchImpl: async () => new Response(silenceWav(480), { status: 200 }),
  });
  const ac = new AbortController();
  ac.abort();
  await assert.rejects(() => tts.synthesize("hi", { voiceId: "demo", signal: ac.signal }), /aborted/i);

  // Queue two requests against a worker with nonexistent python binary and call shutdownFasterWhisperWorkers
  const fw = new FasterWhisperStt({ pythonPath: "nonexistent-python-binary-xyz", modelPath: "tiny" });
  const p1 = fw.transcribe(silenceWav(100));
  const p2 = fw.transcribe(silenceWav(100));
  await shutdownFasterWhisperWorkers();
  await Promise.all([
    assert.rejects(p1, /faster-whisper/),
    assert.rejects(p2, /faster-whisper/),
  ]);
});
