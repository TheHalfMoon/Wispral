//! Wispral Adaptive: CAS model store, OS-locked RAM leases, and deterministic mode router.
//!
//! Enforces three non-negotiable platform invariants:
//! 1. Symlink / Windows reparse-point rejection on `$WISPRAL_HOME/models` staging and reads;
//! 2. Cross-process RAM lease reservations (`leases.json`) so 8 GB (`T0`) laptops never OOM;
//! 3. Zero silent cloud fallback: when `allow_cloud == false` or `AdaptiveMode::Offline` is
//!    active, network/provider-API models are never selected even if every local model is busy.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use sha2::{Digest as _, Sha256};
use thiserror::Error;
use wispral_arabic::{detect_dialect_hint, ArabicDialectHint};
use wispral_contracts::{validate_runtime, validate_shape, ModelManifest};
use wispral_journal::{read_lines, rewrite, with_lock};

#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum AdaptiveError {
    #[error("path `{0}` is a symlink or reparse point, which is forbidden in CAS storage")]
    SymlinkOrReparseRejected(String),
    #[error("model manifest rejected: {0}")]
    InvalidManifest(String),
    #[error("artifact SHA-256 mismatch: expected {expected}, got {actual}")]
    DigestMismatch { expected: String, actual: String },
    #[error("insufficient RAM headroom: requested {requested_mb} MB, available {available_mb} MB")]
    InsufficientMemory {
        requested_mb: u64,
        available_mb: u64,
    },
    #[error("no admitted model satisfies mode={mode:?}, modality={modality}, offline_only={offline_only}")]
    NoSuitableModel {
        mode: AdaptiveMode,
        modality: String,
        offline_only: bool,
    },
    #[error("I/O or lock error: {0}")]
    Io(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HardwareTier {
    /// 8 GB RAM CPU-only laptop (`max_voice_ram_mb = 1536`).
    T0LowResourceCpu,
    /// 16 GB RAM multi-core CPU (`max_voice_ram_mb = 4096`).
    T1StandardCpu,
    /// Unified-memory NPU / Apple Silicon (`max_voice_ram_mb = 6144`).
    T2UnifiedAccelerator,
    /// Desktop discrete GPU >= 8 GB (`max_voice_ram_mb = 8192`).
    T3DesktopGpu,
    /// Server node (`max_voice_ram_mb = 24576`).
    T4ServerGpu,
}

impl HardwareTier {
    pub fn ram_budget_mb(self) -> u64 {
        match self {
            Self::T0LowResourceCpu => 1536,
            Self::T1StandardCpu => 4096,
            Self::T2UnifiedAccelerator => 6144,
            Self::T3DesktopGpu => 8192,
            Self::T4ServerGpu => 24576,
        }
    }

    pub fn has_gpu(self) -> bool {
        matches!(
            self,
            Self::T2UnifiedAccelerator | Self::T3DesktopGpu | Self::T4ServerGpu
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AdaptiveMode {
    Fast,
    Precision,
    Realtime,
    Arabic,
    Multilingual,
    Meeting,
    Technical,
    Offline,
    LowResource,
}

/// Rejects symlinks and Windows NTFS reparse points (`FILE_ATTRIBUTE_REPARSE_POINT = 0x0400`).
pub fn ensure_not_reparse_or_symlink(path: &Path) -> Result<(), AdaptiveError> {
    let meta = match std::fs::symlink_metadata(path) {
        Ok(m) => m,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(AdaptiveError::Io(e.to_string())),
    };
    if meta.file_type().is_symlink() {
        return Err(AdaptiveError::SymlinkOrReparseRejected(
            path.display().to_string(),
        ));
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt as _;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(AdaptiveError::SymlinkOrReparseRejected(
                path.display().to_string(),
            ));
        }
    }
    Ok(())
}

/// Content-Addressed Model Store (`$WISPRAL_HOME/models/blobs/<sha256>`).
#[derive(Debug, Clone)]
pub struct ModelCasStore {
    root: PathBuf,
}

impl ModelCasStore {
    pub fn open(wispral_home: impl AsRef<Path>) -> Result<Self, AdaptiveError> {
        let root = wispral_home.as_ref().join("models");
        ensure_not_reparse_or_symlink(wispral_home.as_ref())?;
        ensure_not_reparse_or_symlink(&root)?;
        std::fs::create_dir_all(root.join("blobs"))
            .map_err(|e| AdaptiveError::Io(e.to_string()))?;
        std::fs::create_dir_all(root.join("manifests"))
            .map_err(|e| AdaptiveError::Io(e.to_string()))?;
        Ok(Self { root })
    }

    pub fn stage_verified_blob(
        &self,
        source_file: &Path,
        expected_sha256: &str,
    ) -> Result<PathBuf, AdaptiveError> {
        ensure_not_reparse_or_symlink(source_file)?;
        let bytes = std::fs::read(source_file).map_err(|e| AdaptiveError::Io(e.to_string()))?;
        let mut hasher = Sha256::new();
        hasher.update(&bytes);
        let actual = hex::encode(hasher.finalize());
        if actual != expected_sha256 {
            return Err(AdaptiveError::DigestMismatch {
                expected: expected_sha256.to_owned(),
                actual,
            });
        }
        let dest = self.root.join("blobs").join(&actual);
        ensure_not_reparse_or_symlink(&dest)?;
        if !dest.exists() {
            let tmp = self
                .root
                .join("blobs")
                .join(format!("{actual}.tmp-{}", std::process::id()));
            std::fs::write(&tmp, &bytes).map_err(|e| AdaptiveError::Io(e.to_string()))?;
            std::fs::rename(&tmp, &dest).map_err(|e| AdaptiveError::Io(e.to_string()))?;
        }
        Ok(dest)
    }

    pub fn register_manifest(&self, manifest: &ModelManifest) -> Result<PathBuf, AdaptiveError> {
        let val = serde_json::to_value(manifest)
            .map_err(|e| AdaptiveError::InvalidManifest(e.to_string()))?;
        validate_shape("model_manifest", &val).map_err(AdaptiveError::InvalidManifest)?;
        validate_runtime("model_manifest", &val, &std::collections::HashMap::new())
            .map_err(AdaptiveError::InvalidManifest)?;
        if manifest.admission_state != "admitted" {
            return Err(AdaptiveError::InvalidManifest(
                "only admitted manifests can be registered for active routing".into(),
            ));
        }
        if manifest.revision.is_empty()
            || manifest.revision.contains("..")
            || !manifest
                .revision
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
        {
            return Err(AdaptiveError::InvalidManifest(
                "manifest.revision contains forbidden path characters".into(),
            ));
        }
        let safe_id: String = manifest
            .model_id
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                    c
                } else {
                    '_'
                }
            })
            .collect();
        let path = self
            .root
            .join("manifests")
            .join(format!("{safe_id}--{}.json", manifest.revision));
        ensure_not_reparse_or_symlink(&path)?;
        let encoded = serde_json::to_vec_pretty(&val)
            .map_err(|e| AdaptiveError::InvalidManifest(e.to_string()))?;
        std::fs::write(&path, encoded).map_err(|e| AdaptiveError::Io(e.to_string()))?;
        Ok(path)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MemoryLease {
    pub lease_id: String,
    pub product: String,
    pub model_id: String,
    pub pid: u32,
    pub start_generation: String,
    pub ram_mb: u64,
    pub expires_at_ms: u64,
}

/// Cross-process OS-locked memory reservation ledger (`$WISPRAL_HOME/leases.jsonl`).
#[derive(Debug, Clone)]
pub struct MemoryLeaseManager {
    ledger_path: PathBuf,
    budget_mb: u64,
}

impl MemoryLeaseManager {
    pub fn new(wispral_home: impl AsRef<Path>, tier: HardwareTier) -> Self {
        Self {
            ledger_path: wispral_home.as_ref().join("leases.jsonl"),
            budget_mb: tier.ram_budget_mb(),
        }
    }

    pub fn acquire(&self, lease: MemoryLease, now_ms: u64) -> Result<MemoryLease, AdaptiveError> {
        let mut out_err: Option<AdaptiveError> = None;
        let path = self.ledger_path.clone();
        let budget = self.budget_mb;
        let candidate = lease.clone();

        with_lock(&path, Duration::from_secs(2), || {
            let mut active: Vec<MemoryLease> = read_lines::<MemoryLease>(&path)?
                .lines
                .into_iter()
                .filter(|l| l.expires_at_ms > now_ms && l.lease_id != candidate.lease_id)
                .collect();
            let used_mb: u64 = active.iter().map(|l| l.ram_mb).sum();
            let available_mb = budget.saturating_sub(used_mb);
            if candidate.ram_mb > available_mb {
                out_err = Some(AdaptiveError::InsufficientMemory {
                    requested_mb: candidate.ram_mb,
                    available_mb,
                });
                rewrite(&path, &active)?;
                return Ok(());
            }
            active.push(candidate);
            rewrite(&path, &active)
        })
        .map_err(|e| AdaptiveError::Io(e.to_string()))?;

        if let Some(err) = out_err {
            return Err(err);
        }
        Ok(lease)
    }

    pub fn release(&self, lease_id: &str, now_ms: u64) -> Result<bool, AdaptiveError> {
        let path = self.ledger_path.clone();
        let mut removed = false;
        with_lock(&path, Duration::from_secs(2), || {
            let before = read_lines::<MemoryLease>(&path)?.lines;
            let after: Vec<MemoryLease> = before
                .into_iter()
                .filter(|l| {
                    if l.lease_id == lease_id {
                        removed = true;
                        false
                    } else {
                        l.expires_at_ms > now_ms
                    }
                })
                .collect();
            rewrite(&path, &after)
        })
        .map_err(|e| AdaptiveError::Io(e.to_string()))?;
        Ok(removed)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExecutionBackend {
    Cpu,
    CpuInt8,
    Vulkan,
    Cuda,
    Metal,
}

impl ExecutionBackend {
    pub fn is_gpu(self) -> bool {
        matches!(self, Self::Vulkan | Self::Cuda | Self::Metal)
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Cpu => "cpu",
            Self::CpuInt8 => "cpu_int8",
            Self::Vulkan => "vulkan",
            Self::Cuda => "cuda",
            Self::Metal => "metal",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum QualityProfile {
    LowResource,
    #[default]
    Balanced,
    HighAccuracy,
    UltraLowLatency,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum SpeechTask {
    #[default]
    Dictation,
    RealtimeConversation,
    ProductionBatch,
    TechnicalCodeSwitch,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HardwareCapabilities {
    pub tier: HardwareTier,
    pub available_ram_mb: u64,
    pub available_vram_mb: u64,
    pub supported_backends: Vec<ExecutionBackend>,
    pub cpu_cores: u16,
}

impl HardwareCapabilities {
    pub fn has_gpu_backend(&self) -> bool {
        self.supported_backends.iter().any(|b| b.is_gpu())
    }
}

#[derive(Debug, Clone)]
pub struct RouteRequest<'a> {
    pub modality: &'a str,
    pub mode: AdaptiveMode,
    pub tier: HardwareTier,
    pub language_hint: Option<&'a str>,
    pub sample_text: Option<&'a str>,
    pub allow_cloud_byok: bool,
    pub available_ram_mb: u64,
    pub available_vram_mb: u64,
    pub supported_backends: &'a [ExecutionBackend],
    pub quality_profile: QualityProfile,
    pub task: SpeechTask,
    pub max_latency_ms: Option<u64>,
}

impl<'a> RouteRequest<'a> {
    pub fn with_defaults(
        modality: &'a str,
        mode: AdaptiveMode,
        tier: HardwareTier,
        available_ram_mb: u64,
    ) -> Self {
        Self {
            modality,
            mode,
            tier,
            language_hint: None,
            sample_text: None,
            allow_cloud_byok: false,
            available_ram_mb,
            available_vram_mb: 0,
            supported_backends: &[ExecutionBackend::CpuInt8, ExecutionBackend::Cpu],
            quality_profile: QualityProfile::Balanced,
            task: SpeechTask::Dictation,
            max_latency_ms: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RouteDecision {
    pub model_id: String,
    pub revision: String,
    pub offline: bool,
    pub selected_backend: ExecutionBackend,
    pub fallback_chain: Vec<String>,
    pub reason: String,
}

fn select_execution_backend(m: &ModelManifest, req: &RouteRequest<'_>) -> Option<ExecutionBackend> {
    let available = if req.supported_backends.is_empty() {
        &[ExecutionBackend::Cpu][..]
    } else {
        req.supported_backends
    };

    let accel = m.requirements.accelerator.as_str();
    if accel == "apple_silicon_only" {
        return available
            .iter()
            .copied()
            .find(|&b| b == ExecutionBackend::Metal);
    }

    let prefer_gpu = matches!(
        req.quality_profile,
        QualityProfile::HighAccuracy | QualityProfile::UltraLowLatency
    ) || matches!(
        req.task,
        SpeechTask::RealtimeConversation | SpeechTask::TechnicalCodeSwitch
    ) || matches!(req.mode, AdaptiveMode::Realtime | AdaptiveMode::Arabic)
        || req.max_latency_ms.is_some_and(|ms| ms <= 1000);

    let supported_gpu_backends: &[ExecutionBackend] = match m.runtime.as_str() {
        "ggml" => &[
            ExecutionBackend::Cuda,
            ExecutionBackend::Vulkan,
            ExecutionBackend::Metal,
        ],
        "onnx" => &[ExecutionBackend::Cuda, ExecutionBackend::Vulkan],
        "pytorch" => &[ExecutionBackend::Cuda, ExecutionBackend::Metal],
        "ctranslate2" => &[ExecutionBackend::Cuda],
        "mlx" => &[ExecutionBackend::Metal],
        _ => &[],
    };

    let gpu_candidate = if req.available_vram_mb >= 512 {
        supported_gpu_backends
            .iter()
            .copied()
            .find(|b| available.contains(b))
    } else {
        None
    };

    if accel == "gpu_required" {
        return gpu_candidate;
    }

    if prefer_gpu && accel == "optional_gpu" {
        if let Some(gpu) = gpu_candidate {
            return Some(gpu);
        }
    }

    if matches!(m.runtime.as_str(), "ctranslate2" | "ggml" | "onnx")
        && available.contains(&ExecutionBackend::CpuInt8)
    {
        return Some(ExecutionBackend::CpuInt8);
    }
    if available.contains(&ExecutionBackend::Cpu) {
        return Some(ExecutionBackend::Cpu);
    }
    available.iter().copied().find(|b| !b.is_gpu())
}

fn dialect_tag_matches(variety: Option<&str>, dialect: ArabicDialectHint) -> bool {
    let Some(v) = variety.map(str::to_ascii_lowercase) else {
        return false;
    };
    match dialect {
        ArabicDialectHint::SaudiGulf => v.contains("sa") || v.contains("gulf"),
        ArabicDialectHint::Egyptian => v.contains("eg"),
        ArabicDialectHint::Levantine => v.contains("lev"),
        ArabicDialectHint::MsaOrGeneral => v.contains("msa") || v.contains("classical"),
        ArabicDialectHint::EnglishOrOther => false,
    }
}

/// Deterministic model & backend selector across registered manifests.
pub fn select_model(
    manifests: &[ModelManifest],
    req: &RouteRequest<'_>,
) -> Result<RouteDecision, AdaptiveError> {
    let offline_only = !req.allow_cloud_byok
        || matches!(req.mode, AdaptiveMode::Offline | AdaptiveMode::LowResource);

    let detected_dialect = req
        .sample_text
        .map(detect_dialect_hint)
        .unwrap_or(ArabicDialectHint::EnglishOrOther);
    let inferred_arabic = req
        .language_hint
        .is_some_and(|l| l == "ar" || l.starts_with("ar-"))
        || detected_dialect != ArabicDialectHint::EnglishOrOther
        || req.mode == AdaptiveMode::Arabic;

    let mut scored: Vec<(i64, ExecutionBackend, &ModelManifest)> = Vec::new();
    for m in manifests {
        if m.admission_state != "admitted" || m.modality != req.modality {
            continue;
        }
        if offline_only && (!m.offline_capable || m.requirements.network_required) {
            continue;
        }
        let needed_ram = m.requirements.min_ram_mb.unwrap_or(256);
        if needed_ram > req.available_ram_mb {
            continue;
        }
        let Some(backend) = select_execution_backend(m, req) else {
            continue;
        };

        let ar_langs: Vec<_> = m
            .languages
            .iter()
            .filter(|l| (l.code == "ar" || l.code.starts_with("ar-")) && l.support != "unsupported")
            .collect();
        if inferred_arabic && ar_langs.is_empty() {
            continue;
        }
        let supports_en = m
            .languages
            .iter()
            .any(|l| (l.code == "en" || l.code.starts_with("en-")) && l.support != "unsupported");

        let mut score = 0i64;
        if m.offline_capable {
            score += 50; // Local-first preference
        }
        if backend.is_gpu() {
            score += 65;
        } else if backend == ExecutionBackend::CpuInt8 {
            score += 20;
        }

        if inferred_arabic {
            if ar_langs.iter().any(|l| l.support == "measured") {
                score += 140;
            } else {
                score += 60;
            }
            if ar_langs
                .iter()
                .any(|l| dialect_tag_matches(l.variety.as_deref(), detected_dialect))
            {
                score += 40;
            }
        }
        if req.task == SpeechTask::TechnicalCodeSwitch && !ar_langs.is_empty() && supports_en {
            score += 45;
        }

        let low_latency_pressure = matches!(
            req.mode,
            AdaptiveMode::Fast | AdaptiveMode::LowResource | AdaptiveMode::Realtime
        ) || matches!(
            req.quality_profile,
            QualityProfile::LowResource | QualityProfile::UltraLowLatency
        ) || req.max_latency_ms.is_some_and(|ms| ms <= 1000);

        match req.quality_profile {
            QualityProfile::LowResource => {
                score += (4096i64 - needed_ram as i64) / 16;
            }
            QualityProfile::UltraLowLatency => {
                if backend.is_gpu() {
                    score += 80;
                }
                score += (4096i64 - needed_ram as i64) / 24;
            }
            QualityProfile::Balanced => {
                if !low_latency_pressure {
                    score += (needed_ram as i64).min(2048) / 32;
                } else {
                    score += (4096i64 - needed_ram as i64) / 64;
                }
            }
            QualityProfile::HighAccuracy => {
                score += (needed_ram as i64).min(4096) / 16;
            }
        }

        match req.mode {
            AdaptiveMode::Fast | AdaptiveMode::LowResource => {
                score += (4096i64 - needed_ram as i64) / 32;
            }
            AdaptiveMode::Realtime => {
                if matches!(
                    m.streaming_mode.as_deref(),
                    Some("native_streaming" | "full_duplex")
                ) {
                    score += 80;
                }
                score += (4096i64 - needed_ram as i64) / 64;
            }
            AdaptiveMode::Precision | AdaptiveMode::Meeting | AdaptiveMode::Technical => {
                score += (needed_ram as i64).min(4096) / 32;
            }
            AdaptiveMode::Arabic | AdaptiveMode::Multilingual => {
                if !ar_langs.is_empty() {
                    score += 100;
                }
            }
            AdaptiveMode::Offline => {
                score += 100;
            }
        }

        scored.push((score, backend, m));
    }

    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.2.model_id.cmp(&b.2.model_id)));
    let Some((_, selected_backend, chosen)) = scored.first() else {
        return Err(AdaptiveError::NoSuitableModel {
            mode: req.mode,
            modality: req.modality.to_owned(),
            offline_only,
        });
    };

    let fallback_chain: Vec<String> = scored
        .iter()
        .skip(1)
        .map(|(_, _, m)| m.model_id.clone())
        .collect();

    Ok(RouteDecision {
        model_id: chosen.model_id.clone(),
        revision: chosen.revision.clone(),
        offline: chosen.offline_capable,
        selected_backend: *selected_backend,
        fallback_chain,
        reason: format!(
            "selected `{}` (backend={}, mode={:?}, profile={:?}, arabic={}, offline={})",
            chosen.model_id,
            selected_backend.as_str(),
            req.mode,
            req.quality_profile,
            inferred_arabic,
            chosen.offline_capable
        ),
    })
}

/// Deterministic LRU resident-model cache tracker that respects active RAM budgets.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CachedModelEntry {
    pub model_id: String,
    pub ram_mb: u64,
    pub last_used_ms: u64,
    pub pinned: bool,
}

#[derive(Debug, Clone)]
pub struct ModelCacheEvictor {
    max_ram_mb: u64,
    entries: Vec<CachedModelEntry>,
}

impl ModelCacheEvictor {
    pub fn new(max_ram_mb: u64) -> Self {
        Self {
            max_ram_mb,
            entries: Vec::new(),
        }
    }

    pub fn used_ram_mb(&self) -> u64 {
        self.entries
            .iter()
            .fold(0u64, |acc, e| acc.saturating_add(e.ram_mb))
    }

    pub fn resident_model_ids(&self) -> Vec<String> {
        self.entries.iter().map(|e| e.model_id.clone()).collect()
    }

    pub fn set_pinned(&mut self, model_id: &str, pinned: bool) {
        if let Some(entry) = self.entries.iter_mut().find(|e| e.model_id == model_id) {
            entry.pinned = pinned;
        }
    }

    /// Admits or refreshes a model, returning IDs of LRU unpinned models evicted to stay within `max_ram_mb`.
    pub fn admit_or_touch(
        &mut self,
        model_id: &str,
        ram_mb: u64,
        now_ms: u64,
        pinned: bool,
    ) -> Result<Vec<String>, AdaptiveError> {
        if let Some(existing) = self.entries.iter_mut().find(|e| e.model_id == model_id) {
            existing.last_used_ms = now_ms;
            existing.pinned = pinned;
            return Ok(Vec::new());
        }
        let pinned_mb = self
            .entries
            .iter()
            .filter(|e| e.pinned)
            .fold(0u64, |acc, e| acc.saturating_add(e.ram_mb));
        if pinned_mb.saturating_add(ram_mb) > self.max_ram_mb {
            return Err(AdaptiveError::InsufficientMemory {
                requested_mb: ram_mb,
                available_mb: self.max_ram_mb.saturating_sub(pinned_mb),
            });
        }
        let mut evicted = Vec::new();
        while self.used_ram_mb().saturating_add(ram_mb) > self.max_ram_mb {
            let candidate_idx = self
                .entries
                .iter()
                .enumerate()
                .filter(|(_, e)| !e.pinned)
                .min_by_key(|(_, e)| e.last_used_ms)
                .map(|(idx, _)| idx);
            let Some(idx) = candidate_idx else {
                let avail = self.max_ram_mb.saturating_sub(self.used_ram_mb());
                return Err(AdaptiveError::InsufficientMemory {
                    requested_mb: ram_mb,
                    available_mb: avail,
                });
            };
            let removed = self.entries.remove(idx);
            evicted.push(removed.model_id);
        }
        self.entries.push(CachedModelEntry {
            model_id: model_id.to_owned(),
            ram_mb,
            last_used_ms: now_ms,
            pinned,
        });
        Ok(evicted)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn sample_manifest(
        id: &str,
        offline: bool,
        ram_mb: u64,
        arabic: bool,
        streaming: &str,
    ) -> ModelManifest {
        let mut langs = vec![json!({"code": "en", "support": "documented"})];
        if arabic {
            langs.push(json!({"code": "ar", "variety": "MSA", "support": "documented"}));
        }
        let val = if offline {
            json!({
                "model_id": id,
                "revision": "v1",
                "source_url": "https://example.invalid/m",
                "source_revision": "r1",
                "modality": "stt",
                "artifact": {
                    "files": [{"path": "m.gguf", "sha256": "b".repeat(64), "size_bytes": 1024}],
                    "bundle_sha256": "d".repeat(64)
                },
                "languages": langs,
                "runtime": "ggml",
                "serialization": "gguf",
                "trust_remote_code": false,
                "offline_capable": true,
                "network_hosts": [],
                "acquisition": "pre_staged",
                "code_license": "MIT",
                "weight_license": "Apache-2.0",
                "commercial_use": "allowed",
                "requires_consent": false,
                "effect_classes": ["text_hypothesis"],
                "authority_ceiling": "evidence_only",
                "requirements": {"process_isolation": "subprocess", "network_required": false, "accelerator": "none", "min_ram_mb": ram_mb},
                "admission_state": "admitted",
                "streaming_mode": streaming
            })
        } else {
            json!({
                "model_id": id,
                "revision": "v1",
                "source_url": "https://example.invalid/cloud",
                "source_revision": "r1",
                "modality": "stt",
                "artifact": {"provider_managed_digest_unavailable": true, "provider": "byok"},
                "languages": langs,
                "runtime": "provider_api",
                "serialization": "provider_managed",
                "trust_remote_code": false,
                "offline_capable": false,
                "network_hosts": ["api.example.invalid"],
                "acquisition": "pre_staged",
                "code_license": "MIT",
                "weight_license": "proprietary",
                "commercial_use": "conditional",
                "commercial_conditions": "User BYOK",
                "requires_consent": false,
                "effect_classes": ["text_hypothesis"],
                "authority_ceiling": "evidence_only",
                "requirements": {"process_isolation": "subprocess", "network_required": true, "accelerator": "none", "min_ram_mb": 32},
                "admission_state": "admitted",
                "streaming_mode": streaming
            })
        };
        serde_json::from_value(val).unwrap()
    }

    #[test]
    fn adaptive_router_never_silently_falls_back_to_cloud_and_enforces_t0_leases() {
        let dir = std::env::temp_dir().join(format!("wispral-adaptive-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let leases = MemoryLeaseManager::new(&dir, HardwareTier::T0LowResourceCpu); // 1536 MB budget

        leases
            .acquire(
                MemoryLease {
                    lease_id: "l1".into(),
                    product: "wisprside".into(),
                    model_id: "whisper-small".into(),
                    pid: 100,
                    start_generation: "1".into(),
                    ram_mb: 1024,
                    expires_at_ms: 50_000,
                },
                1_000,
            )
            .unwrap();

        // Second 1024 MB lease exceeds 1536 MB T0 budget -> refused!
        assert!(matches!(
            leases.acquire(
                MemoryLease {
                    lease_id: "l2".into(),
                    product: "wisprstudio".into(),
                    model_id: "kokoro".into(),
                    pid: 101,
                    start_generation: "1".into(),
                    ram_mb: 1024,
                    expires_at_ms: 50_000,
                },
                1_000,
            ),
            Err(AdaptiveError::InsufficientMemory { .. })
        ));
        assert!(leases.release("l1", 1_500).unwrap());

        // Routing: cloud model available, local model too big for remaining RAM, allow_cloud_byok = false -> MUST FAIL CLOSED, never silently route to cloud!
        let models = vec![
            sample_manifest("local-large-ar", true, 2048, true, "chunked"),
            sample_manifest("cloud-byok-ar", false, 32, true, "full_duplex"),
        ];
        let mut req = RouteRequest::with_defaults(
            "stt",
            AdaptiveMode::Arabic,
            HardwareTier::T0LowResourceCpu,
            1024,
        );
        req.language_hint = Some("ar-SA");
        assert!(matches!(
            select_model(&models, &req),
            Err(AdaptiveError::NoSuitableModel {
                offline_only: true,
                ..
            })
        ));

        // Add compact local Arabic model -> selected deterministically!
        let mut with_compact = models;
        with_compact.push(sample_manifest(
            "local-compact-ar",
            true,
            512,
            true,
            "native_streaming",
        ));
        let chosen = select_model(&with_compact, &req).unwrap();
        assert_eq!(chosen.model_id, "local-compact-ar");
        assert!(chosen.offline);
        assert_eq!(chosen.selected_backend, ExecutionBackend::CpuInt8);

        // Revision traversal must be rejected
        let cas = ModelCasStore::open(&dir).unwrap();
        let mut bad_rev = sample_manifest("local-compact-ar", true, 512, true, "chunked");
        bad_rev.revision = "../escape".into();
        assert!(matches!(
            cas.register_manifest(&bad_rev),
            Err(AdaptiveError::InvalidManifest(_))
        ));
        let _ = std::fs::remove_dir_all(&dir);
    }

    fn measured_arabic_manifest(
        id: &str,
        runtime: &str,
        accel: &str,
        ram_mb: u64,
        variety: &str,
    ) -> ModelManifest {
        serde_json::from_value(json!({
            "model_id": id,
            "revision": "v1",
            "source_url": "https://example.invalid/m",
            "source_revision": "r1",
            "modality": "stt",
            "artifact": {
                "files": [{"path": "m.bin", "sha256": "c".repeat(64), "size_bytes": 1024}],
                "bundle_sha256": "e".repeat(64)
            },
            "languages": [
                {"code": "en", "support": "measured", "evidence": "FLEURS en_us"},
                {"code": "ar", "variety": variety, "support": "measured", "evidence": "FLEURS+ClArTTS"}
            ],
            "runtime": runtime,
            "serialization": "gguf",
            "trust_remote_code": false,
            "offline_capable": true,
            "network_hosts": [],
            "acquisition": "pre_staged",
            "code_license": "MIT",
            "weight_license": "MIT",
            "commercial_use": "allowed",
            "requires_consent": false,
            "effect_classes": ["text_hypothesis"],
            "authority_ceiling": "evidence_only",
            "requirements": {"process_isolation": "subprocess", "network_required": false, "accelerator": accel, "min_ram_mb": ram_mb},
            "admission_state": "admitted",
            "streaming_mode": "chunked"
        }))
        .unwrap()
    }

    #[test]
    fn arabic_quality_and_gpu_routing_prefers_accelerated_or_cpu_int8_fallback() {
        let tiny = measured_arabic_manifest("fw-tiny", "ctranslate2", "none", 300, "ar-MSA");
        let turbo_vulkan = measured_arabic_manifest(
            "whisper-large-v3-turbo-q5",
            "ggml",
            "optional_gpu",
            1200,
            "ar-SA",
        );
        let cuda_only =
            measured_arabic_manifest("cuda-only-ar", "pytorch", "gpu_required", 2048, "ar-SA");
        let models = vec![tiny, turbo_vulkan, cuda_only];

        // 1. HighAccuracy Arabic on Windows iGPU Vulkan -> selects turbo on Vulkan with tiny fallback
        let gpu_backends = [
            ExecutionBackend::Vulkan,
            ExecutionBackend::CpuInt8,
            ExecutionBackend::Cpu,
        ];
        let mut req = RouteRequest::with_defaults(
            "stt",
            AdaptiveMode::Arabic,
            HardwareTier::T2UnifiedAccelerator,
            4096,
        );
        req.available_vram_mb = 4096;
        req.supported_backends = &gpu_backends;
        req.quality_profile = QualityProfile::HighAccuracy;
        req.task = SpeechTask::TechnicalCodeSwitch;
        req.sample_text = Some("أبشر طال عمرك شيك على الكود");

        let gpu_decision = select_model(&models, &req).unwrap();
        assert_eq!(gpu_decision.model_id, "whisper-large-v3-turbo-q5");
        assert_eq!(gpu_decision.selected_backend, ExecutionBackend::Vulkan);
        assert!(gpu_decision.fallback_chain.contains(&"fw-tiny".to_owned()));
        assert!(!gpu_decision
            .fallback_chain
            .contains(&"cuda-only-ar".to_owned()));

        // 2. LowResource 8 GB CPU-only T0 -> excludes cuda_only and 1200 MB turbo when only 800 MB RAM free
        req.tier = HardwareTier::T0LowResourceCpu;
        req.available_ram_mb = 800;
        req.available_vram_mb = 0;
        req.supported_backends = &[ExecutionBackend::CpuInt8, ExecutionBackend::Cpu];
        req.quality_profile = QualityProfile::LowResource;
        let cpu_decision = select_model(&models, &req).unwrap();
        assert_eq!(cpu_decision.model_id, "fw-tiny");
        assert_eq!(cpu_decision.selected_backend, ExecutionBackend::CpuInt8);
    }

    #[test]
    fn model_cache_evictor_evicts_lru_unpinned_and_protects_pinned_leases() {
        let mut cache = ModelCacheEvictor::new(2048);
        assert!(cache
            .admit_or_touch("piper-ar", 400, 10, true)
            .unwrap()
            .is_empty());
        assert!(cache
            .admit_or_touch("fw-small", 900, 20, false)
            .unwrap()
            .is_empty());
        assert!(cache
            .admit_or_touch("fw-tiny", 300, 30, false)
            .unwrap()
            .is_empty());
        assert_eq!(cache.used_ram_mb(), 1600);

        // Touch fw-small so fw-tiny becomes LRU
        cache.admit_or_touch("fw-small", 900, 40, false).unwrap();

        // Admit 1200 MB turbo -> evicts fw-tiny (300 MB) and fw-small (900 MB), keeps pinned piper-ar (400 MB)
        let evicted = cache.admit_or_touch("fw-turbo", 1200, 50, false).unwrap();
        assert_eq!(evicted, vec!["fw-tiny".to_owned(), "fw-small".to_owned()]);
        assert_eq!(cache.used_ram_mb(), 1600);
        assert_eq!(
            cache.resident_model_ids(),
            vec!["piper-ar".to_owned(), "fw-turbo".to_owned()]
        );

        // Pin fw-turbo too -> 1600 MB pinned; unpinned candidate must NOT be evicted if pinned + req > cap
        cache.set_pinned("fw-turbo", true);
        cache
            .admit_or_touch("unpinned-small", 200, 55, false)
            .unwrap();
        assert!(matches!(
            cache.admit_or_touch("extra-model", 600, 60, false),
            Err(AdaptiveError::InsufficientMemory {
                requested_mb: 600,
                available_mb: 448,
            })
        ));
        assert_eq!(
            cache.resident_model_ids(),
            vec![
                "piper-ar".to_owned(),
                "fw-turbo".to_owned(),
                "unpinned-small".to_owned()
            ]
        );
    }
}
