//! Wispral Connect (`wispral`): unified local CLI and MCP JSON-RPC 2.0 `stdio` server.
//!
//! Subcommands:
//! - `wispral doctor`: inspects environment, CAS model root, privacy posture, and zero-egress defaults;
//! - `wispral models`: lists or stages SHA-256 verified local model bundles;
//! - `wispral transcribe`: transcribes bounded local WAV files offline;
//! - `wispral speak`: synthesizes local WAV audio with Arabic/multilingual pronunciation support;
//! - `wispral translate`: runs entity- and negation-preserving bilingual translation;
//! - `wispral mcp`: starts the zero-listener Model Context Protocol JSON-RPC 2.0 `stdio` server;
//! - `wispral benchmark`: executes `WispralBench` and writes JSON/Markdown reports.

use std::io::{BufRead, Read as _, Write};
use std::path::{Path, PathBuf};

use clap::{Parser, Subcommand, ValueEnum};
use serde_json::{json, Value};
use wispral_adaptive::{ensure_not_reparse_or_symlink, HardwareTier, ModelCasStore};
use wispral_arabic::{
    build_arabic_initial_prompt, detect_dialect_hint, postprocess_transcript, ArabicDialectHint,
    ArabicPostProcessConfig, VerbatimTranscript,
};
use wispral_audio::{analyze_audio_quality, decode_wav_pcm16_bounded, resample_mono};
use wispral_bench::{render_markdown_report, run_core_benchmarks};
use wispral_memory::{MemoryPrivacyConfig, MemoryStore};
use wispral_policy::{compose_layers, CandidateDecision, LayerSource, PolicyLayer};
use wispral_speech::{
    sha256_file_hex, DeterministicFormantTts, DeterministicLocalStt, FasterWhisperDecodeOptions,
    OfflineGlossaryTranslator, SpeechToTextEngine, SubprocessFasterWhisperStt, SubprocessPiperTts,
    SubprocessWhisperCpp, SynthesisRequest, TextToSpeechEngine, TranscriptHypothesis,
};

#[derive(Parser, Debug)]
#[command(
    name = "wispral",
    version,
    about = "Wispral Connect — local-first voice intelligence CLI and MCP server"
)]
struct Cli {
    /// Override `$WISPRAL_HOME` state directory.
    #[arg(long, global = true)]
    wispral_home: Option<PathBuf>,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Copy, Clone, Debug, Eq, PartialEq, ValueEnum)]
enum SttEngineChoice {
    Auto,
    FasterWhisper,
    WhisperCpp,
    Deterministic,
}

#[derive(Copy, Clone, Debug, Eq, PartialEq, ValueEnum)]
enum TtsEngineChoice {
    Auto,
    Piper,
    Deterministic,
}

#[derive(Subcommand, Debug)]
enum Commands {
    /// Inspect local Wispral environment, storage safety, and offline defaults.
    Doctor {
        #[arg(long)]
        json: bool,
    },
    /// Inspect or verify local CAS model artifacts.
    Models {
        #[arg(long)]
        stage_file: Option<PathBuf>,
        #[arg(long)]
        expected_sha256: Option<String>,
    },
    /// Transcribe a local 16-bit PCM WAV file offline.
    Transcribe {
        wav_path: PathBuf,
        #[arg(long, default_value = "en")]
        lang: String,
        #[arg(long, value_enum, default_value_t = SttEngineChoice::Auto)]
        engine: SttEngineChoice,
        #[arg(long)]
        model: Option<PathBuf>,
        #[arg(long)]
        python: Option<PathBuf>,
        #[arg(long, default_value_t = 5)]
        beam_size: u8,
        #[arg(long)]
        no_vad: bool,
        #[arg(long)]
        initial_prompt: Option<String>,
        #[arg(long = "vocab")]
        vocab: Vec<String>,
        #[arg(long)]
        json: bool,
    },
    /// Synthesize speech into a local 16-bit PCM WAV file.
    Speak {
        text: String,
        #[arg(long, short = 'o')]
        output: PathBuf,
        #[arg(long, default_value = "catalog:wispral:default")]
        voice: String,
        #[arg(long, default_value = "en")]
        lang: String,
        #[arg(long, value_enum, default_value_t = TtsEngineChoice::Auto)]
        engine: TtsEngineChoice,
        #[arg(long)]
        piper_bin: Option<PathBuf>,
        #[arg(long)]
        model: Option<PathBuf>,
    },
    /// Translate text while preserving technical entities, CLI flags, and negations.
    Translate {
        text: String,
        #[arg(long, default_value = "en")]
        to: String,
    },
    /// Run Model Context Protocol (MCP) JSON-RPC 2.0 server over stdio (zero network sockets).
    Mcp,
    /// Run reproducible WispralBench suites and output JSON / Markdown reports.
    Benchmark {
        #[arg(long)]
        output_json: Option<PathBuf>,
        #[arg(long)]
        output_md: Option<PathBuf>,
    },
}

fn find_in_path(names: &[&str]) -> Option<PathBuf> {
    let path_env = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_env) {
        for name in names {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn non_empty_env_path(key: &str) -> Option<PathBuf> {
    let val = std::env::var(key).ok()?;
    let trimmed = val.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(PathBuf::from(trimmed))
    }
}

fn detect_local_engines() -> Value {
    let ffmpeg = find_in_path(&["ffmpeg.exe", "ffmpeg"]);
    let piper_bin =
        non_empty_env_path("WISPRAL_PIPER_BIN").or_else(|| find_in_path(&["piper.exe", "piper"]));
    let piper_model = non_empty_env_path("WISPRAL_PIPER_MODEL");
    let whisper_cli = non_empty_env_path("WISPRAL_WHISPER_CLI")
        .or_else(|| find_in_path(&["whisper-cli.exe", "whisper-cli"]));
    let whisper_model = non_empty_env_path("WISPRAL_WHISPER_MODEL");
    let fw_python = non_empty_env_path("WISPRAL_FASTER_WHISPER_PYTHON");
    let fw_model = non_empty_env_path("WISPRAL_FASTER_WHISPER_MODEL");

    json!({
        "ffmpeg": { "available": ffmpeg.is_some(), "path": ffmpeg.map(|p| p.display().to_string()) },
        "piper": {
            "available": piper_bin.as_ref().is_some_and(|p| p.is_file()) && piper_model.as_ref().is_some_and(|p| p.is_file()),
            "binary_found": piper_bin.is_some(),
            "model_configured": piper_model.is_some(),
        },
        "whisper_cli": {
            "available": whisper_cli.as_ref().is_some_and(|p| p.is_file()) && whisper_model.as_ref().is_some_and(|p| p.is_file()),
            "binary_found": whisper_cli.is_some(),
            "model_configured": whisper_model.is_some(),
        },
        "faster_whisper_python_env": {
            "available": fw_python.as_ref().is_some_and(|p| p.is_file()) && fw_model.as_ref().is_some_and(|p| p.is_dir()),
            "python_configured": fw_python.is_some(),
            "model_configured": fw_model.is_some(),
        }
    })
}

fn resolve_and_transcribe_samples(
    samples: &[f32],
    sr: u32,
    lang: Option<&str>,
    engine: SttEngineChoice,
    model_override: Option<PathBuf>,
    python_override: Option<PathBuf>,
    decode: FasterWhisperDecodeOptions,
) -> Result<(TranscriptHypothesis, &'static str), String> {
    let fw_python = python_override.or_else(|| non_empty_env_path("WISPRAL_FASTER_WHISPER_PYTHON"));
    let fw_model = model_override
        .clone()
        .or_else(|| non_empty_env_path("WISPRAL_FASTER_WHISPER_MODEL"));
    let wc_bin = non_empty_env_path("WISPRAL_WHISPER_CLI")
        .or_else(|| find_in_path(&["whisper-cli.exe", "whisper-cli"]));
    let wc_model = model_override.or_else(|| non_empty_env_path("WISPRAL_WHISPER_MODEL"));

    let run_faster_whisper = |py: PathBuf, mdl: PathBuf| -> Result<TranscriptHypothesis, String> {
        let pcm16k = resample_mono(samples, sr, 16000).map_err(|e| e.to_string())?;
        let mut adapter = SubprocessFasterWhisperStt::new(py, mdl, "int8");
        adapter.decode = decode.clone();
        adapter
            .transcribe(&pcm16k, 16000, lang)
            .map_err(|e| e.to_string())
    };

    let run_whisper_cpp = |bin: PathBuf, mdl: PathBuf| -> Result<TranscriptHypothesis, String> {
        let model_sha256 = sha256_file_hex(&mdl).map_err(|e| e.to_string())?;
        let pcm16k = resample_mono(samples, sr, 16000).map_err(|e| e.to_string())?;
        let adapter = SubprocessWhisperCpp {
            binary_path: bin,
            model_path: mdl,
            model_sha256,
        };
        adapter
            .transcribe(&pcm16k, 16000, lang)
            .map_err(|e| e.to_string())
    };

    match engine {
        SttEngineChoice::Deterministic => {
            let hyp = DeterministicLocalStt::new()
                .transcribe(samples, sr, lang)
                .map_err(|e| e.to_string())?;
            Ok((hyp, "deterministic_fallback"))
        }
        SttEngineChoice::FasterWhisper => {
            let py = fw_python.ok_or_else(|| {
                "faster-whisper requires --python or WISPRAL_FASTER_WHISPER_PYTHON".to_owned()
            })?;
            let mdl = fw_model.ok_or_else(|| {
                "faster-whisper requires --model or WISPRAL_FASTER_WHISPER_MODEL".to_owned()
            })?;
            Ok((run_faster_whisper(py, mdl)?, "local_neural"))
        }
        SttEngineChoice::WhisperCpp => {
            let bin = wc_bin.ok_or_else(|| {
                "whisper-cpp requires whisper-cli on PATH or WISPRAL_WHISPER_CLI".to_owned()
            })?;
            let mdl = wc_model.ok_or_else(|| {
                "whisper-cpp requires --model or WISPRAL_WHISPER_MODEL".to_owned()
            })?;
            Ok((run_whisper_cpp(bin, mdl)?, "local_neural"))
        }
        SttEngineChoice::Auto => {
            if let (Some(py), Some(mdl)) = (fw_python, fw_model) {
                if py.is_file() && mdl.is_dir() {
                    return Ok((run_faster_whisper(py, mdl)?, "local_neural"));
                }
            }
            if let (Some(bin), Some(mdl)) = (wc_bin, wc_model) {
                if bin.is_file() && mdl.is_file() {
                    return Ok((run_whisper_cpp(bin, mdl)?, "local_neural"));
                }
            }
            let hyp = DeterministicLocalStt::new()
                .transcribe(samples, sr, lang)
                .map_err(|e| e.to_string())?;
            Ok((hyp, "deterministic_fallback"))
        }
    }
}

fn resolve_and_speak(
    req: &SynthesisRequest,
    engine: TtsEngineChoice,
    piper_bin_override: Option<PathBuf>,
    model_override: Option<PathBuf>,
) -> Result<(wispral_speech::SynthesisArtifact, &'static str), String> {
    let piper_bin = piper_bin_override
        .or_else(|| non_empty_env_path("WISPRAL_PIPER_BIN"))
        .or_else(|| find_in_path(&["piper.exe", "piper"]));
    let piper_model = model_override.or_else(|| non_empty_env_path("WISPRAL_PIPER_MODEL"));

    let run_piper =
        |bin: PathBuf, mdl: PathBuf| -> Result<wispral_speech::SynthesisArtifact, String> {
            if !bin.is_file() {
                return Err(format!("piper binary not found: {}", bin.display()));
            }
            let model_sha256 = sha256_file_hex(&mdl).map_err(|e| e.to_string())?;
            let adapter = SubprocessPiperTts {
                binary_path: bin,
                model_path: mdl,
                model_sha256,
            };
            adapter.synthesize(req).map_err(|e| e.to_string())
        };

    match engine {
        TtsEngineChoice::Deterministic => {
            let art = DeterministicFormantTts
                .synthesize(req)
                .map_err(|e| e.to_string())?;
            Ok((art, "deterministic_fallback"))
        }
        TtsEngineChoice::Piper => {
            let bin = piper_bin.ok_or_else(|| {
                "piper engine requires --piper-bin or WISPRAL_PIPER_BIN".to_owned()
            })?;
            let mdl = piper_model
                .ok_or_else(|| "piper engine requires --model or WISPRAL_PIPER_MODEL".to_owned())?;
            Ok((run_piper(bin, mdl)?, "local_neural"))
        }
        TtsEngineChoice::Auto => {
            if let (Some(bin), Some(mdl)) = (piper_bin, piper_model) {
                if bin.is_file() && mdl.is_file() {
                    return Ok((run_piper(bin, mdl)?, "local_neural"));
                }
            }
            let art = DeterministicFormantTts
                .synthesize(req)
                .map_err(|e| e.to_string())?;
            Ok((art, "deterministic_fallback"))
        }
    }
}

fn resolve_wispral_home(override_dir: Option<PathBuf>) -> PathBuf {
    if let Some(p) = override_dir {
        return p;
    }
    if let Ok(env_home) = std::env::var("WISPRAL_HOME") {
        if !env_home.trim().is_empty() {
            return PathBuf::from(env_home);
        }
    }
    let base = std::env::var("LOCALAPPDATA")
        .or_else(|_| std::env::var("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(|_| std::env::temp_dir());
    base.join("Wispral")
}

fn build_doctor_payload(home: &Path) -> Value {
    let reparse_check = ensure_not_reparse_or_symlink(home).is_ok();
    let cas_ready = ModelCasStore::open(home).is_ok();
    let mem_ready = MemoryStore::open(home, MemoryPrivacyConfig::default()).is_ok();
    json!({
        "product_family": ["Wispral Core", "WisprSide", "WisprStudio", "Klaint", "Omalla"],
        "status": if reparse_check && cas_ready && mem_ready { "healthy" } else { "degraded" },
        "os": std::env::consts::OS,
        "arch": std::env::consts::ARCH,
        "wispral_home": home.display().to_string(),
        "cas_reparse_safe": reparse_check,
        "cas_store_ready": cas_ready,
        "memory_store_ready": mem_ready,
        "default_keep_audio": false,
        "default_telemetry": "off",
        "mandatory_cloud_account": false,
        "default_tier_budget_mb": HardwareTier::T1StandardCpu.ram_budget_mb(),
        "detected_local_engines": detect_local_engines(),
        "lease_cap_disclaimer": "1536 MB T0LowResourceCpu lease cap is an enforcement limit; each model/runtime must be individually qualified for peak RSS.",
    })
}

fn read_bounded_wav_bytes(path: &Path, limit: usize) -> Result<Vec<u8>, String> {
    ensure_not_reparse_or_symlink(path).map_err(|e| e.to_string())?;
    let file = std::fs::File::open(path).map_err(|e| e.to_string())?;
    let mut raw = Vec::new();
    file.take((limit as u64).saturating_add(1))
        .read_to_end(&mut raw)
        .map_err(|e| e.to_string())?;
    Ok(raw)
}

pub fn handle_mcp_request(home: &Path, req: &Value) -> Option<Value> {
    // Notifications (no `id`) receive no response frame per JSON-RPC 2.0
    let id_val = req.get("id")?.clone();
    let Some(method) = req.get("method").and_then(Value::as_str) else {
        return Some(json!({
            "jsonrpc": "2.0",
            "id": id_val,
            "error": {
                "code": -32600,
                "message": "Invalid Request: missing string method"
            }
        }));
    };

    match method {
        "initialize" => Some(json!({
            "jsonrpc": "2.0",
            "id": id_val,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": { "tools": {} },
                "serverInfo": {
                    "name": "wispral-connect-mcp",
                    "version": env!("CARGO_PKG_VERSION")
                }
            }
        })),
        "ping" => Some(json!({
            "jsonrpc": "2.0",
            "id": id_val,
            "result": {}
        })),
        "tools/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": id_val,
            "result": {
                "tools": [
                    {
                        "name": "wispral_doctor",
                        "description": "Inspect local Wispral voice intelligence health, CAS storage, and privacy defaults.",
                        "inputSchema": { "type": "object", "properties": {} }
                    },
                    {
                        "name": "wispral_analyze_arabic",
                        "description": "Analyze Arabic/multilingual text into verbatim, FSI..PDI bidi-isolated display, match key, and dialect hint.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["text"],
                            "properties": { "text": { "type": "string" } }
                        }
                    },
                    {
                        "name": "wispral_translate",
                        "description": "Translate text offline while preserving protected code entities and negations.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["text", "target_lang"],
                            "properties": {
                                "text": { "type": "string" },
                                "target_lang": { "type": "string" }
                            }
                        }
                    },
                    {
                        "name": "wispral_speak_wav",
                        "description": "Synthesize spoken audio into a local WAV file.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["text", "output_path"],
                            "properties": {
                                "text": { "type": "string" },
                                "output_path": { "type": "string" },
                                "language": { "type": "string" }
                            }
                        }
                    },
                    {
                        "name": "wispral_transcribe_wav",
                        "description": "Transcribe a local 16-bit PCM WAV file offline.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["wav_path"],
                            "properties": {
                                "wav_path": { "type": "string" },
                                "language": { "type": "string" }
                            }
                        }
                    },
                    {
                        "name": "wispral_compose_policy",
                        "description": "Compose ordered Sentrdel/Wispral policy layers with monotone narrowing enforcement.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["decisions"],
                            "properties": {
                                "decisions": {
                                    "type": "array",
                                    "items": { "type": "string" }
                                }
                            }
                        }
                    }
                ]
            }
        })),
        "tools/call" => {
            let params = req.get("params").cloned().unwrap_or_else(|| json!({}));
            let tool_name = params.get("name").and_then(Value::as_str).unwrap_or("");
            let args = params
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| json!({}));

            let tool_res: Result<Value, String> = match tool_name {
                "wispral_doctor" => Ok(build_doctor_payload(home)),
                "wispral_analyze_arabic" => {
                    let text = args.get("text").and_then(Value::as_str).unwrap_or("");
                    let vt = VerbatimTranscript::new(text);
                    Ok(json!({
                        "verbatim": vt.as_str(),
                        "bidi_isolated": vt.to_bidi_isolated().as_str(),
                        "match_key": vt.to_match_key().as_key_str(),
                        "dialect_hint": detect_dialect_hint(text),
                    }))
                }
                "wispral_translate" => {
                    let text = args.get("text").and_then(Value::as_str).unwrap_or("");
                    let to = args
                        .get("target_lang")
                        .and_then(Value::as_str)
                        .unwrap_or("en");
                    OfflineGlossaryTranslator
                        .translate(text, to)
                        .map(|vt| {
                            json!({
                                "translated": vt.as_str(),
                                "bidi_isolated": vt.to_bidi_isolated().as_str()
                            })
                        })
                        .map_err(|e| e.to_string())
                }
                "wispral_speak_wav" => {
                    let text = args.get("text").and_then(Value::as_str).unwrap_or("");
                    let out_path = args
                        .get("output_path")
                        .and_then(Value::as_str)
                        .ok_or_else(|| "missing output_path".to_owned());
                    let lang = args.get("language").and_then(Value::as_str).unwrap_or("en");
                    out_path.and_then(|p| {
                        let out_p = Path::new(p);
                        if let Some(parent) = out_p.parent() {
                            if !parent.as_os_str().is_empty() {
                                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
                            }
                        }
                        ensure_not_reparse_or_symlink(out_p).map_err(|e| e.to_string())?;
                        let req = SynthesisRequest {
                            text: VerbatimTranscript::new(text),
                            voice_id: "catalog:wispral:mcp".into(),
                            language: lang.to_owned(),
                            sample_rate_hz: 16000,
                            pronunciation_overrides: vec![],
                        };
                        let (art, engine_mode) =
                            resolve_and_speak(&req, TtsEngineChoice::Auto, None, None)?;
                        std::fs::write(out_p, art.to_wav_bytes()).map_err(|e| e.to_string())?;
                        Ok(json!({
                            "output_path": p,
                            "duration_ms": art.duration_ms,
                            "sample_rate_hz": art.sample_rate_hz,
                            "model_id": art.model_id,
                            "artifact_sha256": art.artifact_sha256,
                            "engine_mode": engine_mode,
                        }))
                    })
                }
                "wispral_transcribe_wav" => {
                    let wav_p = args
                        .get("wav_path")
                        .and_then(Value::as_str)
                        .ok_or_else(|| "missing wav_path".to_owned());
                    let lang = args.get("language").and_then(Value::as_str);
                    wav_p.and_then(|p| {
                        let limit = 32 * 1024 * 1024;
                        let wav_path = Path::new(p);
                        let raw = read_bounded_wav_bytes(wav_path, limit)?;
                        let (samples, sr) =
                            decode_wav_pcm16_bounded(&raw, limit).map_err(|e| e.to_string())?;
                        let audio_quality = analyze_audio_quality(&samples, sr);
                        let (hyp, engine_mode) = resolve_and_transcribe_samples(
                            &samples,
                            sr,
                            lang,
                            SttEngineChoice::Auto,
                            None,
                            None,
                            FasterWhisperDecodeOptions::default(),
                        )?;
                        Ok(json!({
                            "transcript": hyp.transcript.as_str(),
                            "language": hyp.language,
                            "model_id": hyp.model_id,
                            "artifact_sha256": hyp.artifact_sha256,
                            "engine_mode": engine_mode,
                            "audio_quality": audio_quality,
                        }))
                    })
                }
                "wispral_compose_policy" => {
                    let arr = args
                        .get("decisions")
                        .and_then(Value::as_array)
                        .cloned()
                        .unwrap_or_default();
                    let parsed: Result<Vec<PolicyLayer>, String> = arr
                        .into_iter()
                        .map(|v| {
                            let d: CandidateDecision =
                                serde_json::from_value(v).map_err(|e| e.to_string())?;
                            Ok(PolicyLayer {
                                source: LayerSource::Tenant,
                                decision: d,
                            })
                        })
                        .collect();
                    parsed.and_then(|layers| {
                        compose_layers(&layers)
                            .map(|cand| json!({ "candidate_decision": cand }))
                            .map_err(|e| e.to_string())
                    })
                }
                other => Err(format!("unknown MCP tool `{other}`")),
            };

            match tool_res {
                Ok(val) => Some(json!({
                    "jsonrpc": "2.0",
                    "id": id_val,
                    "result": {
                        "content": [{ "type": "text", "text": serde_json::to_string(&val).unwrap_or_default() }],
                        "isError": false
                    }
                })),
                Err(err_msg) => Some(json!({
                    "jsonrpc": "2.0",
                    "id": id_val,
                    "result": {
                        "content": [{ "type": "text", "text": err_msg }],
                        "isError": true
                    }
                })),
            }
        }
        other => Some(json!({
            "jsonrpc": "2.0",
            "id": id_val,
            "error": {
                "code": -32601,
                "message": format!("Method not found: {other}")
            }
        })),
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let cli = Cli::parse();
    let home = resolve_wispral_home(cli.wispral_home);

    match cli.command {
        Commands::Doctor { json: as_json } => {
            let payload = build_doctor_payload(&home);
            if as_json {
                println!("{}", serde_json::to_string_pretty(&payload)?);
            } else {
                println!(
                    "Wispral Connect Doctor: {} (home: {})",
                    payload["status"].as_str().unwrap_or("unknown"),
                    payload["wispral_home"].as_str().unwrap_or("")
                );
            }
        }
        Commands::Models {
            stage_file,
            expected_sha256,
        } => {
            let store = ModelCasStore::open(&home)?;
            match (stage_file, expected_sha256) {
                (Some(src), Some(sha)) => {
                    let staged = store.stage_verified_blob(&src, &sha)?;
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&json!({
                            "status": "staged",
                            "blob_path": staged.display().to_string(),
                            "sha256": sha
                        }))?
                    );
                }
                (None, None) => {
                    let models_root = home.join("models");
                    let list_names = |sub: &str| -> Vec<String> {
                        let mut names: Vec<String> = std::fs::read_dir(models_root.join(sub))
                            .ok()
                            .into_iter()
                            .flatten()
                            .flatten()
                            .filter_map(|e| e.file_name().into_string().ok())
                            .collect();
                        names.sort();
                        names
                    };
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&json!({
                            "status": "ready",
                            "models_root": models_root.display().to_string(),
                            "manifests": list_names("manifests"),
                            "blobs": list_names("blobs"),
                        }))?
                    );
                }
                _ => {
                    return Err(
                        "--stage-file and --expected-sha256 must be provided together".into(),
                    );
                }
            }
        }
        Commands::Transcribe {
            wav_path,
            lang,
            engine,
            model,
            python,
            beam_size,
            no_vad,
            initial_prompt,
            vocab,
            json: as_json,
        } => {
            let limit = 64 * 1024 * 1024;
            let raw = read_bounded_wav_bytes(&wav_path, limit)?;
            let (samples, sr) = decode_wav_pcm16_bounded(&raw, limit)?;
            let audio_quality = analyze_audio_quality(&samples, sr);
            let lang_lower = lang.to_ascii_lowercase();
            let prompt = initial_prompt.or_else(|| {
                if !vocab.is_empty() || lang_lower.starts_with("ar") {
                    let dialect = if lang_lower.contains("sa") || lang_lower.contains("gulf") {
                        ArabicDialectHint::SaudiGulf
                    } else if lang_lower.contains("eg") {
                        ArabicDialectHint::Egyptian
                    } else if lang_lower.contains("lev") {
                        ArabicDialectHint::Levantine
                    } else if lang_lower.starts_with("ar") {
                        ArabicDialectHint::MsaOrGeneral
                    } else {
                        ArabicDialectHint::EnglishOrOther
                    };
                    Some(build_arabic_initial_prompt(dialect, &vocab, None))
                } else {
                    None
                }
            });
            let decode = FasterWhisperDecodeOptions {
                beam_size: beam_size.clamp(1, 10),
                vad_filter: !no_vad,
                condition_on_previous_text: false,
                no_speech_threshold: 0.6,
                initial_prompt: prompt,
            };
            let (mut hyp, engine_mode) = resolve_and_transcribe_samples(
                &samples,
                sr,
                Some(&lang),
                engine,
                model,
                python,
                decode,
            )
            .map_err(std::io::Error::other)?;
            let raw_transcript = hyp.transcript.as_str().to_owned();
            let post = postprocess_transcript(
                &raw_transcript,
                &ArabicPostProcessConfig {
                    glossary_terms: vocab,
                    ..Default::default()
                },
            );
            hyp.transcript = post.transcript.clone();
            if as_json {
                let mut obj = serde_json::to_value(&hyp)?;
                if let Some(map) = obj.as_object_mut() {
                    map.insert("raw_transcript".into(), json!(raw_transcript));
                    map.insert("engine_mode".into(), json!(engine_mode));
                    map.insert("dialect_hint".into(), json!(post.dialect_hint));
                    map.insert(
                        "postprocess".into(),
                        json!({
                            "glossary_replacements": post.glossary_replacements,
                            "repetition_tokens_removed": post.repetition_tokens_removed,
                        }),
                    );
                    map.insert(
                        "audio_quality".into(),
                        serde_json::to_value(&audio_quality)?,
                    );
                }
                println!("{}", serde_json::to_string_pretty(&obj)?);
            } else {
                println!("{}", hyp.transcript.to_bidi_isolated().as_str());
            }
        }
        Commands::Speak {
            text,
            output,
            voice,
            lang,
            engine,
            piper_bin,
            model,
        } => {
            let req = SynthesisRequest {
                text: VerbatimTranscript::new(text),
                voice_id: voice,
                language: lang,
                sample_rate_hz: 16000,
                pronunciation_overrides: vec![],
            };
            let (art, engine_mode) =
                resolve_and_speak(&req, engine, piper_bin, model).map_err(std::io::Error::other)?;
            if let Some(parent) = output.parent() {
                if !parent.as_os_str().is_empty() {
                    std::fs::create_dir_all(parent)?;
                }
            }
            ensure_not_reparse_or_symlink(&output)?;
            std::fs::write(&output, art.to_wav_bytes())?;
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "status": "ok",
                    "output": output.display().to_string(),
                    "duration_ms": art.duration_ms,
                    "sample_rate_hz": art.sample_rate_hz,
                    "model_id": art.model_id,
                    "artifact_sha256": art.artifact_sha256,
                    "engine_mode": engine_mode,
                }))?
            );
        }
        Commands::Translate { text, to } => {
            let out = OfflineGlossaryTranslator.translate(&text, &to)?;
            println!("{}", out.to_bidi_isolated().as_str());
        }
        Commands::Mcp => {
            let stdin = std::io::stdin();
            let mut stdout = std::io::stdout().lock();
            for line in stdin.lock().lines() {
                let line = line?;
                if line.trim().is_empty() {
                    continue;
                }
                let parsed: Value = match serde_json::from_str(&line) {
                    Ok(v) => v,
                    Err(e) => {
                        let err = json!({
                            "jsonrpc": "2.0",
                            "id": Value::Null,
                            "error": { "code": -32700, "message": format!("Parse error: {e}") }
                        });
                        writeln!(stdout, "{}", serde_json::to_string(&err)?)?;
                        stdout.flush()?;
                        continue;
                    }
                };
                if let Some(resp) = handle_mcp_request(&home, &parsed) {
                    writeln!(stdout, "{}", serde_json::to_string(&resp)?)?;
                    stdout.flush()?;
                }
            }
        }
        Commands::Benchmark {
            output_json,
            output_md,
        } => {
            let rep = run_core_benchmarks();
            let json_str = serde_json::to_string_pretty(&rep)?;
            let md_str = render_markdown_report(&rep);
            if let Some(jp) = output_json {
                if let Some(parent) = jp.parent() {
                    if !parent.as_os_str().is_empty() {
                        std::fs::create_dir_all(parent)?;
                    }
                }
                std::fs::write(jp, &json_str)?;
            }
            if let Some(mp) = output_md {
                if let Some(parent) = mp.parent() {
                    if !parent.as_os_str().is_empty() {
                        std::fs::create_dir_all(parent)?;
                    }
                }
                std::fs::write(mp, &md_str)?;
            }
            println!("{json_str}");
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mcp_stdio_handler_serves_initialize_tools_list_and_arabic_and_wav_tools() {
        let dir = std::env::temp_dir().join(format!("wispral-mcp-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);

        let init = handle_mcp_request(
            &dir,
            &json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        )
        .unwrap();
        assert_eq!(init["result"]["serverInfo"]["name"], "wispral-connect-mcp");

        // Notifications return None
        assert!(handle_mcp_request(
            &dir,
            &json!({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        )
        .is_none());

        let list = handle_mcp_request(
            &dir,
            &json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        )
        .unwrap();
        assert_eq!(list["result"]["tools"].as_array().unwrap().len(), 6);

        let wav_out = dir.join("test_out.wav");
        let speak = handle_mcp_request(
            &dir,
            &json!({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "wispral_speak_wav",
                    "arguments": {
                        "text": "مرحباً بكم في Wispral",
                        "output_path": wav_out.display().to_string(),
                        "language": "ar"
                    }
                }
            }),
        )
        .unwrap();
        assert_eq!(speak["result"]["isError"], false);
        assert!(wav_out.exists());

        let trans = handle_mcp_request(
            &dir,
            &json!({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "wispral_transcribe_wav",
                    "arguments": {
                        "wav_path": wav_out.display().to_string(),
                        "language": "ar"
                    }
                }
            }),
        )
        .unwrap();
        assert_eq!(trans["result"]["isError"], false);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_reports_local_engines_and_fail_closed_neural_engine_choices() {
        let dir = std::env::temp_dir().join(format!("wispral-doc-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let payload = build_doctor_payload(&dir);
        assert!(payload["detected_local_engines"].is_object());
        assert!(payload["lease_cap_disclaimer"]
            .as_str()
            .unwrap()
            .contains("1536 MB"));

        let req = SynthesisRequest {
            text: VerbatimTranscript::new("test fallback"),
            voice_id: "catalog:wispral:en".into(),
            language: "en".into(),
            sample_rate_hz: 16000,
            pronunciation_overrides: vec![],
        };
        let (art, mode) = resolve_and_speak(&req, TtsEngineChoice::Deterministic, None, None)
            .expect("deterministic speak");
        assert_eq!(mode, "deterministic_fallback");
        assert!(resolve_and_speak(
            &req,
            TtsEngineChoice::Piper,
            Some(PathBuf::from("nonexistent-piper.exe")),
            Some(PathBuf::from("nonexistent-model.onnx")),
        )
        .is_err());

        let (hyp, stt_mode) = resolve_and_transcribe_samples(
            &art.samples,
            art.sample_rate_hz,
            Some("en"),
            SttEngineChoice::Deterministic,
            None,
            None,
            FasterWhisperDecodeOptions::default(),
        )
        .expect("deterministic stt");
        assert_eq!(stt_mode, "deterministic_fallback");
        assert!(!hyp.transcript.as_str().is_empty());

        let _ = std::fs::remove_dir_all(&dir);
    }
}
