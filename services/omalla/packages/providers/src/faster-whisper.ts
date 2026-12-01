import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { OmallaError, type SttProvider, type TranscriptResult, type TtsOptions } from "@omalla/core";

const DEFAULT_IDLE_TIMEOUT_MS = 10_000;
const DEFAULT_REQUEST_TIMEOUT_MS = 45_000;

const FASTER_WHISPER_WORKER_SCRIPT = [
  "import json, os, sys, wave",
  "import numpy as np",
  "from faster_whisper import WhisperModel",
  "model_dir = os.environ['OMALLA_FW_MODEL']",
  "beam = int(os.environ.get('OMALLA_FW_BEAM', '1'))",
  "model = WhisperModel(model_dir, device='cpu', compute_type='int8', local_files_only=True)",
  "sys.stdout.write(json.dumps({'ready': True}) + '\\n')",
  "sys.stdout.flush()",
  "for raw in sys.stdin:",
  "    line = raw.strip()",
  "    if not line:",
  "        continue",
  "    req_id = None",
  "    try:",
  "        req = json.loads(line)",
  "        req_id = req.get('id')",
  "        wav_path = req['wav_path']",
  "        lang = req.get('language') or None",
  "        with wave.open(wav_path, 'rb') as wf:",
  "            ch = wf.getnchannels()",
  "            sw = wf.getsampwidth()",
  "            sr = wf.getframerate()",
  "            frames = wf.readframes(wf.getnframes())",
  "        if sw != 2:",
  "            raise ValueError(f'unsupported WAV sample width: {sw}')",
  "        pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0",
  "        if ch > 1:",
  "            pcm = pcm.reshape(-1, ch).mean(axis=1)",
  "        if sr != 16000 and len(pcm) > 1:",
  "            target_len = max(1, int(round(len(pcm) * 16000.0 / float(sr))))",
  "            xp = np.linspace(0.0, 1.0, num=len(pcm), endpoint=False)",
  "            x = np.linspace(0.0, 1.0, num=target_len, endpoint=False)",
  "            pcm = np.interp(x, xp, pcm).astype(np.float32)",
  "        segments, info = model.transcribe(pcm, language=lang, beam_size=beam, vad_filter=False)",
  "        text = ' '.join(s.text.strip() for s in segments if s.text and s.text.strip()).strip()",
  "        sys.stdout.write(json.dumps({'id': req_id, 'text': text, 'language': getattr(info, 'language', lang)}, ensure_ascii=False) + '\\n')",
  "    except Exception as exc:",
  "        sys.stdout.write(json.dumps({'id': req_id, 'error': str(exc)}) + '\\n')",
  "    sys.stdout.flush()",
].join("\n");

export interface FasterWhisperOptions {
  pythonPath?: string;
  modelPath?: string;
  language?: string;
  beamSize?: number;
  timeoutMs?: number;
  idleTimeoutMs?: number;
}

interface WorkerRequest {
  wavPath: string;
  language?: string;
  timeoutMs: number;
  signal?: AbortSignal;
  resolve: (result: { text: string; language?: string }) => void;
  reject: (err: Error) => void;
}

class WarmFasterWhisperWorker {
  private proc: ChildProcessWithoutNullStreams | null = null;
  private readyPromise: Promise<void> | null = null;
  private pendingLines: Array<(line: string | Error) => void> = [];
  private queue: WorkerRequest[] = [];
  private pumping = false;
  private closed = false;
  private idleTimer: ReturnType<typeof setTimeout> | null = null;
  private stderrTail = "";
  private nextReqId = 1;

  constructor(
    private readonly pythonBin: string,
    private readonly modelPath: string,
    private readonly beamSize: number,
    private readonly idleTimeoutMs: number,
  ) {}

  get isClosed(): boolean {
    return this.closed;
  }

  transcribeFile(
    wavPath: string,
    language: string | undefined,
    timeoutMs: number,
    signal?: AbortSignal,
  ): Promise<{ text: string; language?: string }> {
    return new Promise((resolve, reject) => {
      if (this.closed) {
        reject(new OmallaError("provider_error", "faster-whisper worker shutdown", 503));
        return;
      }
      if (signal?.aborted) {
        const err = new Error("aborted");
        err.name = "AbortError";
        reject(err);
        return;
      }
      this.clearIdleTimer();
      this.queue.push({ wavPath, ...(language ? { language } : {}), timeoutMs, ...(signal ? { signal } : {}), resolve, reject });
      void this.pump();
    });
  }

  async close(permanent = false): Promise<void> {
    if (permanent) {
      this.closed = true;
      for (const req of this.queue.splice(0)) {
        req.reject(new OmallaError("provider_error", "faster-whisper worker shutdown", 503));
      }
    }
    this.clearIdleTimer();
    const proc = this.proc;
    this.proc = null;
    this.readyPromise = null;
    const waiters = this.pendingLines.splice(0);
    for (const w of waiters) w(new OmallaError("provider_error", "faster-whisper worker closed", 502));
    if (proc && proc.exitCode === null && !proc.killed) {
      try {
        proc.stdin.end();
      } catch {
        // ignore
      }
      proc.kill();
    }
  }

  private clearIdleTimer(): void {
    if (this.idleTimer) {
      clearTimeout(this.idleTimer);
      this.idleTimer = null;
    }
  }

  private scheduleIdleTimer(): void {
    this.clearIdleTimer();
    if (this.closed || this.idleTimeoutMs <= 0) return;
    this.idleTimer = setTimeout(() => {
      if (!this.pumping && this.queue.length === 0) {
        void this.close(false);
      }
    }, this.idleTimeoutMs);
    this.idleTimer.unref?.();
  }

  private ensureStarted(): Promise<void> {
    if (this.closed) {
      return Promise.reject(new OmallaError("provider_error", "faster-whisper worker shutdown", 503));
    }
    if (this.readyPromise && this.proc && this.proc.exitCode === null) {
      return this.readyPromise;
    }
    this.stderrTail = "";
    const child = spawn(this.pythonBin, ["-u", "-c", FASTER_WHISPER_WORKER_SCRIPT], {
      env: {
        ...process.env,
        PYTHONSAFEPATH: "1",
        PYTHONIOENCODING: "utf-8",
        OMALLA_FW_MODEL: this.modelPath,
        OMALLA_FW_BEAM: String(this.beamSize),
      },
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    this.proc = child;
    child.stdin.on("error", () => {});
    const rl = createInterface({ input: child.stdout, crlfDelay: Infinity });
    rl.on("line", (line) => {
      const next = this.pendingLines.shift();
      if (next) next(line);
    });
    child.stderr.on("data", (chunk) => {
      this.stderrTail = (this.stderrTail + String(chunk)).slice(-1200);
    });
    const failAll = (err: Error) => {
      rl.close();
      if (this.proc === child) {
        this.proc = null;
        this.readyPromise = null;
      }
      const waiters = this.pendingLines.splice(0);
      for (const w of waiters) w(err);
    };
    child.once("error", (err) => failAll(new OmallaError("provider_error", `faster-whisper spawn failed: ${err.message}`, 502)));
    child.once("exit", (code) =>
      failAll(new OmallaError("provider_error", `faster-whisper worker exited (${code ?? "signal"}): ${this.stderrTail.trim()}`, 502)),
    );

    this.readyPromise = this.nextLine(60_000).then((line) => {
      const parsed = JSON.parse(line) as { ready?: boolean; error?: string };
      if (!parsed.ready) {
        throw new OmallaError("provider_error", parsed.error ?? "faster-whisper worker failed to initialize", 502);
      }
    });
    return this.readyPromise;
  }

  private nextLine(timeoutMs: number, signal?: AbortSignal): Promise<string> {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        const err = new Error("aborted");
        err.name = "AbortError";
        reject(err);
        return;
      }
      let settled = false;
      const waiter = (msg: string | Error) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        signal?.removeEventListener("abort", onAbort);
        if (msg instanceof Error) reject(msg);
        else resolve(msg);
      };
      const removeWaiter = () => {
        const idx = this.pendingLines.indexOf(waiter);
        if (idx >= 0) this.pendingLines.splice(idx, 1);
      };
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        removeWaiter();
        signal?.removeEventListener("abort", onAbort);
        reject(new OmallaError("provider_error", `faster-whisper timed out after ${timeoutMs}ms`, 504));
      }, timeoutMs);
      timer.unref?.();

      const onAbort = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        removeWaiter();
        const err = new Error("aborted");
        err.name = "AbortError";
        reject(err);
      };
      signal?.addEventListener("abort", onAbort, { once: true });

      this.pendingLines.push(waiter);
    });
  }

  private async pump(): Promise<void> {
    if (this.pumping) return;
    this.pumping = true;
    try {
      while (this.queue.length > 0 && !this.closed) {
        const req = this.queue.shift()!;
        if (req.signal?.aborted) {
          const err = new Error("aborted");
          err.name = "AbortError";
          req.reject(err);
          continue;
        }
        let writtenToStdin = false;
        try {
          await this.ensureStarted();
          if (this.closed) {
            throw new OmallaError("provider_error", "faster-whisper worker shutdown", 503);
          }
          if (req.signal?.aborted) {
            const err = new Error("aborted");
            err.name = "AbortError";
            throw err;
          }
          if (!this.proc || this.proc.exitCode !== null || !this.proc.stdin.writable) {
            throw new OmallaError("provider_error", "faster-whisper worker stdin unavailable", 502);
          }
          const reqId = this.nextReqId++;
          const linePromise = this.nextLine(req.timeoutMs, req.signal);
          linePromise.catch(() => {});
          writtenToStdin = true;
          this.proc.stdin.write(
            `${JSON.stringify({ id: reqId, wav_path: req.wavPath, ...(req.language ? { language: req.language } : {}) })}\n`,
            "utf8",
          );
          const raw = await linePromise;
          const parsed = JSON.parse(raw) as { id?: number; text?: string; language?: string; error?: string };
          if (parsed.id !== reqId) {
            throw new OmallaError("provider_error", `faster-whisper worker response ID mismatch (${String(parsed.id)} != ${reqId})`, 502);
          }
          if (parsed.error) {
            req.reject(new OmallaError("provider_error", `faster-whisper inference failed: ${parsed.error}`, 502));
          } else {
            req.resolve({
              text: String(parsed.text ?? "").replace(/\s+/g, " ").trim(),
              ...(parsed.language ? { language: String(parsed.language) } : {}),
            });
          }
        } catch (err) {
          if (writtenToStdin || (!this.closed && err instanceof Error && err.name !== "AbortError")) {
            await this.close(false);
          }
          req.reject(err instanceof Error ? err : new Error(String(err)));
        }
      }
    } finally {
      this.pumping = false;
      if (!this.closed) this.scheduleIdleTimer();
    }
  }
}

const workerPool = new Map<string, WarmFasterWhisperWorker>();

export async function shutdownFasterWhisperWorkers(): Promise<void> {
  const workers = [...workerPool.values()];
  workerPool.clear();
  await Promise.all(workers.map((w) => w.close(true)));
}

function normalizeIsoLanguage(raw?: string): string | undefined {
  if (!raw) return undefined;
  const base = raw.trim().split(/[-_]/)[0]?.toLowerCase();
  if (!base || !/^[a-z]{2,3}$/.test(base)) return undefined;
  return base;
}

function assertSafeLocalArg(value: string, label: string): string {
  if (!value || value.length > 512 || /[\r\n\0]/.test(value) || value.startsWith("-")) {
    throw new OmallaError("validation", `invalid ${label}`, 400);
  }
  return value;
}

/**
 * Local offline CTranslate2 neural STT via Python `faster-whisper`.
 * Keeps a warm model worker per `(pythonPath, modelPath)` to eliminate repeat
 * load latency while remaining strict local-files-only (`local_files_only=True`).
 */
export class FasterWhisperStt implements SttProvider {
  readonly id = "faster-whisper";

  constructor(private readonly options: FasterWhisperOptions = {}) {}

  async transcribe(
    audio: Uint8Array,
    options?: Pick<TtsOptions, "language" | "signal"> & { mimeType?: string },
  ): Promise<TranscriptResult> {
    if (options?.signal?.aborted) {
      const err = new Error("aborted");
      err.name = "AbortError";
      throw err;
    }
    const pythonBin = assertSafeLocalArg(
      this.options.pythonPath ?? process.env.FASTER_WHISPER_PYTHON ?? "python",
      "faster-whisper pythonPath",
    );
    const modelPath = assertSafeLocalArg(
      this.options.modelPath ?? process.env.FASTER_WHISPER_MODEL ?? "",
      "faster-whisper modelPath",
    );
    const beamSize = Math.max(1, Math.min(5, Math.trunc(this.options.beamSize ?? 1)));
    const timeoutMs = this.options.timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;
    const idleTimeoutMs = this.options.idleTimeoutMs ?? DEFAULT_IDLE_TIMEOUT_MS;

    const key = `${pythonBin}\0${modelPath}\0${beamSize}`;
    let worker = workerPool.get(key);
    if (!worker || worker.isClosed) {
      worker = new WarmFasterWhisperWorker(pythonBin, modelPath, beamSize, idleTimeoutMs);
      workerPool.set(key, worker);
    }

    const dir = await mkdtemp(path.join(tmpdir(), "omalla-fw-"));
    const wavPath = path.join(dir, "input.wav");
    try {
      await writeFile(wavPath, audio);
      const isoLang = normalizeIsoLanguage(options?.language ?? this.options.language);
      const res = await worker.transcribeFile(wavPath, isoLang, timeoutMs, options?.signal);
      return {
        text: res.text,
        confidence: res.text.length > 0 ? 0.94 : 0,
        isFinal: true,
        ...(res.language ? { language: res.language } : {}),
      };
    } finally {
      await rm(dir, { recursive: true, force: true }).catch(() => {});
    }
  }
}
