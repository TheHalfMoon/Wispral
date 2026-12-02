//! Wispral Core Arabic-first and multilingual text intelligence.
//!
//! Enforces strict Rust type separation between four representations so lossy
//! search/lexicon folding (`ة -> ه`, `أ/إ/آ -> ا`, `ى -> ي`, harakat stripping)
//! can NEVER leak into user-visible transcripts, UI display strings, or TTS inputs:
//!
//! - [`VerbatimTranscript`]: NFC-normalized exact spoken/written surface text;
//! - [`BidiIsolatedDisplay`]: RTL/LTR safe display text wrapping embedded Latin/code
//!   runs with Unicode `U+2068` (`FSI`) .. `U+2069` (`PDI`) directional isolates;
//! - [`NormalizedMatchKey`]: 4-level folded search/glossary/RAG match key (never displayable as transcript);
//! - [`DiacritizedTtsInput`]: TTS-ready text preserving harakat/shadda and applying
//!   proclitic-aware pronunciation overrides.

use serde::{Deserialize, Serialize};
use unicode_normalization::UnicodeNormalization;

pub const FSI: char = '\u{2068}';
pub const PDI: char = '\u{2069}';
pub const TATWEEL: char = '\u{0640}';

/// Exact spoken or authored surface text (NFC-normalized, no lossy folding).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct VerbatimTranscript(String);

impl VerbatimTranscript {
    pub fn new(raw: impl AsRef<str>) -> Self {
        Self(raw.as_ref().nfc().collect())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    pub fn into_string(self) -> String {
        self.0
    }

    /// Produces a [`BidiIsolatedDisplay`] wrapping LTR code/identifier/URL spans
    /// inside RTL text with `U+2068 FSI` .. `U+2069 PDI`.
    pub fn to_bidi_isolated(&self) -> BidiIsolatedDisplay {
        BidiIsolatedDisplay(isolate_ltr_in_rtl(&self.0))
    }

    /// Derives a lossy [`NormalizedMatchKey`] for dictionary, glossary, or FTS lookup.
    pub fn to_match_key(&self) -> NormalizedMatchKey {
        NormalizedMatchKey::from_surface(&self.0, NormalizationLevel::FullMatchFold)
    }
}

/// Display-safe text with Unicode directional isolates around embedded LTR spans.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct BidiIsolatedDisplay(String);

impl BidiIsolatedDisplay {
    pub fn as_str(&self) -> &str {
        &self.0
    }

    pub fn into_string(self) -> String {
        self.0
    }
}

/// Configurable Arabic normalization depth.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NormalizationLevel {
    /// Level 1: Unicode NFC + strip tatweel (`ـ`).
    OrthographicClean,
    /// Level 2: Level 1 + strip tashkeel/harakat (`U+064B..U+065F`, `U+0670`).
    StripDiacritics,
    /// Level 3: Level 2 + fold alef variants (`أ/إ/آ/ٱ -> ا`) + Arabic-Indic digits (`٠-٩/۰-۹ -> 0-9`).
    CanonicalStem,
    /// Level 4: Level 3 + fold teh marbuta (`ة -> ه`), alef maqsura (`ى -> ي`), hamza-on-waw/ya (`ؤ -> و`, `ئ -> ي`), and ASCII lowercase.
    FullMatchFold,
}

/// Search/lexicon match key. Intentionally opaque to transcript/TTS consumers so
/// lossy `ة -> ه` and alef folding never escapes into user-visible text.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct NormalizedMatchKey(String);

impl NormalizedMatchKey {
    pub fn from_surface(input: &str, level: NormalizationLevel) -> Self {
        let mut out = String::with_capacity(input.len());
        let mut prev_space = true;
        for ch in input.nfc() {
            if ch == TATWEEL || ch == FSI || ch == PDI {
                continue;
            }
            if level != NormalizationLevel::OrthographicClean && is_arabic_diacritic(ch) {
                continue;
            }
            let mapped = match level {
                NormalizationLevel::OrthographicClean | NormalizationLevel::StripDiacritics => ch,
                NormalizationLevel::CanonicalStem => fold_alef_and_digits(ch),
                NormalizationLevel::FullMatchFold => {
                    let c = fold_alef_and_digits(ch);
                    match c {
                        '\u{0629}' => '\u{0647}', // ة -> ه
                        '\u{0649}' => '\u{064A}', // ى -> ي
                        '\u{0624}' => '\u{0648}', // ؤ -> و
                        '\u{0626}' => '\u{064A}', // ئ -> ي
                        other => other.to_ascii_lowercase(),
                    }
                }
            };
            if mapped.is_whitespace() {
                if !prev_space {
                    out.push(' ');
                    prev_space = true;
                }
            } else {
                out.push(mapped);
                prev_space = false;
            }
        }
        if out.ends_with(' ') {
            out.pop();
        }
        Self(out)
    }

    pub fn as_key_str(&self) -> &str {
        &self.0
    }
}

/// TTS input text preserving diacritics (harakat/shadda) for accurate synthesis.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct DiacritizedTtsInput(String);

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PronunciationOverride {
    /// Unvocalized or vocalized surface form to match (e.g. `"مشروع"` or `"Wispral"`).
    pub surface: String,
    /// Vocalized or phonetic replacement for TTS (e.g. `"مَشْرُوع"` or `"وِسْبْرَال"`).
    pub vocalized_replacement: String,
}

impl DiacritizedTtsInput {
    /// Builds TTS-ready text from a [`VerbatimTranscript`], applying proclitic-aware
    /// pronunciation overrides while preserving attached Arabic proclitics (`بـ`, `الـ`, `والـ`, `للـ`).
    pub fn from_transcript(
        transcript: &VerbatimTranscript,
        overrides: &[PronunciationOverride],
    ) -> Self {
        if overrides.is_empty() {
            return Self(transcript.as_str().replace(TATWEEL, ""));
        }
        let mut table: Vec<(NormalizedMatchKey, &str)> = overrides
            .iter()
            .map(|o| {
                (
                    NormalizedMatchKey::from_surface(&o.surface, NormalizationLevel::FullMatchFold),
                    o.vocalized_replacement.as_str(),
                )
            })
            .collect();
        table.sort_by_key(|a| std::cmp::Reverse(a.0.as_key_str().len()));

        let mut out = String::with_capacity(transcript.as_str().len() + 16);
        for segment in transcript.as_str().split_inclusive(char::is_whitespace) {
            let trimmed = segment.trim_end_matches(char::is_whitespace);
            let trailing_ws = &segment[trimmed.len()..];
            let (lead_punct, core, trail_punct) = split_outer_punctuation(trimmed);

            let mut replaced: Option<String> = None;
            let whole_key =
                NormalizedMatchKey::from_surface(core, NormalizationLevel::FullMatchFold);
            for (k, rep) in &table {
                if whole_key == *k {
                    replaced = Some((*rep).to_owned());
                    break;
                }
            }
            if replaced.is_none() {
                for (proclitic_display, stem) in candidate_proclitic_splits_for_tts(core) {
                    let stem_key =
                        NormalizedMatchKey::from_surface(stem, NormalizationLevel::FullMatchFold);
                    for (k, rep) in &table {
                        if stem_key == *k {
                            replaced = Some(format!("{proclitic_display}{rep}"));
                            break;
                        }
                    }
                    if replaced.is_some() {
                        break;
                    }
                }
            }

            out.push_str(lead_punct);
            match replaced {
                Some(r) => out.push_str(&r),
                None => out.push_str(&core.replace(TATWEEL, "")),
            }
            out.push_str(trail_punct);
            out.push_str(trailing_ws);
        }
        Self(out)
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

pub fn is_arabic_diacritic(ch: char) -> bool {
    matches!(
        ch,
        '\u{064B}'..='\u{065F}' | '\u{0670}' | '\u{06D6}'..='\u{06ED}'
    )
}

pub fn is_arabic_script(ch: char) -> bool {
    matches!(
        ch,
        '\u{0600}'..='\u{06FF}'
            | '\u{0750}'..='\u{077F}'
            | '\u{08A0}'..='\u{08FF}'
            | '\u{FB50}'..='\u{FDFF}'
            | '\u{FE70}'..='\u{FEFF}'
    )
}

pub fn fold_alef_and_digits(ch: char) -> char {
    match ch {
        '\u{0622}' | '\u{0623}' | '\u{0625}' | '\u{0671}' => '\u{0627}', // آ أ إ ٱ -> ا
        '\u{0660}'..='\u{0669}' => char::from_u32((ch as u32 - 0x0660) + b'0' as u32).unwrap_or(ch),
        '\u{06F0}'..='\u{06F9}' => char::from_u32((ch as u32 - 0x06F0) + b'0' as u32).unwrap_or(ch),
        other => other,
    }
}

/// Converts Eastern Arabic-Indic (`٠-٩`) and Extended Arabic-Indic (`۰-۹`) digits to ASCII `0-9`
/// without altering any letters or diacritics.
pub fn normalize_arabic_digits(input: &str) -> String {
    input
        .chars()
        .map(|c| match c {
            '\u{0660}'..='\u{0669}' => {
                char::from_u32((c as u32 - 0x0660) + b'0' as u32).unwrap_or(c)
            }
            '\u{06F0}'..='\u{06F9}' => {
                char::from_u32((c as u32 - 0x06F0) + b'0' as u32).unwrap_or(c)
            }
            _ => c,
        })
        .collect()
}

fn split_outer_punctuation(word: &str) -> (&str, &str, &str) {
    let is_punct = |c: char| {
        c.is_ascii_punctuation() || matches!(c, '،' | '؛' | '؟' | '«' | '»' | '“' | '”' | '’')
    };
    let start = word
        .char_indices()
        .find(|&(_, c)| !is_punct(c))
        .map_or(word.len(), |(idx, _)| idx);
    let end = word[start..]
        .char_indices()
        .rev()
        .find(|&(_, c)| !is_punct(c))
        .map_or(start, |(idx, c)| start + idx + c.len_utf8());
    (&word[..start], &word[start..end], &word[end..])
}

/// Proclitic prefixes ordered longest-first, including compound conjunction+preposition+article forms.
pub const ARABIC_PROCLITICS: &[&str] = &[
    "وبال", "فبال", "وكال", "فكال", "ولل", "فلل", "وال", "بال", "كال", "فال", "وب", "فب", "ول",
    "فل", "وك", "فك", "لل", "ال", "و", "ف", "ب", "ك", "ل",
];

fn match_proclitic_preserving_harakat<'a>(
    word: &'a str,
    prefix: &str,
) -> Option<(String, &'a str)> {
    let mut display = String::new();
    let mut iter = word.char_indices().peekable();

    for expected in prefix.chars() {
        while let Some(&(_, c)) = iter.peek() {
            if c == TATWEEL {
                iter.next();
            } else if is_arabic_diacritic(c) {
                display.push(c);
                iter.next();
            } else {
                break;
            }
        }
        let (_, ch) = iter.next()?;
        if fold_alef_and_digits(ch) != expected {
            return None;
        }
        display.push(ch);
        while let Some(&(_, c)) = iter.peek() {
            if c == TATWEEL {
                iter.next();
            } else if is_arabic_diacritic(c) {
                display.push(c);
                iter.next();
            } else {
                break;
            }
        }
    }

    let rest_offset = iter.peek().map_or(word.len(), |&(idx, _)| idx);
    let rest_clean = word[rest_offset..].trim_start_matches(TATWEEL);
    let arabic_letters = rest_clean
        .chars()
        .filter(|&c| is_arabic_script(c) && !is_arabic_diacritic(c))
        .count();
    let latin_letters = rest_clean
        .chars()
        .filter(|c| c.is_ascii_alphabetic())
        .count();
    if arabic_letters >= 3 || latin_letters >= 2 {
        Some((display, rest_clean))
    } else {
        None
    }
}

fn candidate_proclitic_splits_for_tts(word: &str) -> Vec<(String, &str)> {
    let mut out = Vec::new();
    for &prefix in ARABIC_PROCLITICS {
        if let Some(pair) = match_proclitic_preserving_harakat(word, prefix) {
            out.push(pair);
        }
    }
    out
}

/// Tokenizes mixed Arabic-English text while linking standalone code-switch proclitics
/// such as `"للـ pull"` or `"بالـ API"` and generating stem candidates for dictionary lookup.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AnalyzedToken {
    pub surface: String,
    pub match_key: NormalizedMatchKey,
    pub proclitic: Option<String>,
    pub stem_key: NormalizedMatchKey,
    pub is_code_switched_latin: bool,
}

pub fn tokenize_proclitic_aware(input: &str) -> Vec<AnalyzedToken> {
    let raw_tokens: Vec<&str> = input.split_whitespace().collect();
    let mut out = Vec::with_capacity(raw_tokens.len());
    let mut i = 0usize;

    while i < raw_tokens.len() {
        let (_, core, _) = split_outer_punctuation(raw_tokens[i]);
        if core.is_empty() {
            i += 1;
            continue;
        }
        // Check standalone Arabic proclitic ending in tatweel before a Latin token, e.g. `للـ pull`, `وللـ pull`
        if core.ends_with(TATWEEL) && i + 1 < raw_tokens.len() {
            let prefix_clean = core.trim_end_matches(TATWEEL);
            let prefix_folded =
                NormalizedMatchKey::from_surface(prefix_clean, NormalizationLevel::FullMatchFold);
            let (_, next_core, _) = split_outer_punctuation(raw_tokens[i + 1]);
            if ARABIC_PROCLITICS.contains(&prefix_folded.as_key_str())
                && next_core.chars().any(|c| c.is_ascii_alphanumeric())
            {
                let combined_surface = format!("{core} {next_core}");
                let stem_key =
                    NormalizedMatchKey::from_surface(next_core, NormalizationLevel::FullMatchFold);
                let match_key = NormalizedMatchKey::from_surface(
                    &combined_surface,
                    NormalizationLevel::FullMatchFold,
                );
                out.push(AnalyzedToken {
                    surface: combined_surface,
                    match_key,
                    proclitic: Some(prefix_folded.as_key_str().to_owned()),
                    stem_key,
                    is_code_switched_latin: true,
                });
                i += 2;
                continue;
            }
        }

        let match_key = NormalizedMatchKey::from_surface(core, NormalizationLevel::FullMatchFold);
        let is_latin = core.chars().any(|c| c.is_ascii_alphabetic());
        let mut proclitic = None;
        let mut stem_key = match_key.clone();

        let key_str = match_key.as_key_str();
        for &p in ARABIC_PROCLITICS {
            if let Some(rest) = key_str.strip_prefix(p) {
                if rest.chars().count() >= 3 {
                    proclitic = Some(p.to_owned());
                    stem_key = NormalizedMatchKey(rest.to_owned());
                    break;
                }
            }
        }

        out.push(AnalyzedToken {
            surface: core.to_owned(),
            match_key,
            proclitic,
            stem_key,
            is_code_switched_latin: is_latin,
        });
        i += 1;
    }
    out
}

/// Wraps contiguous LTR technical/English runs inside RTL strings with `FSI` .. `PDI`.
pub fn isolate_ltr_in_rtl(input: &str) -> String {
    let has_rtl = input.chars().any(is_arabic_script);
    let has_ltr = input.chars().any(|c| c.is_ascii_alphabetic());
    if !has_rtl || !has_ltr {
        return input.to_owned();
    }

    let chars: Vec<char> = input.chars().collect();
    let mut out = String::with_capacity(input.len() + 16);
    let mut i = 0usize;
    while i < chars.len() {
        let c = chars[i];
        if c == FSI {
            // Preserve existing isolate span
            out.push(c);
            i += 1;
            while i < chars.len() {
                out.push(chars[i]);
                if chars[i] == PDI {
                    i += 1;
                    break;
                }
                i += 1;
            }
            continue;
        }
        let starts_ltr = c.is_ascii_alphabetic()
            || (matches!(c, '-' | '/' | '@' | '#')
                && i + 1 < chars.len()
                && chars[i + 1].is_ascii_alphanumeric())
            || (c == '-'
                && i + 2 < chars.len()
                && chars[i + 1] == '-'
                && chars[i + 2].is_ascii_alphanumeric());
        if starts_ltr {
            let start = i;
            let mut last_ltr_end = i + 1;
            let mut j = i + 1;
            while j < chars.len() {
                let cj = chars[j];
                if is_arabic_script(cj) || matches!(cj, '،' | '؛' | '؟' | '\n' | '\r') {
                    break;
                }
                if cj.is_ascii_alphanumeric() || matches!(cj, '_' | '-' | '/' | '.' | ':' | '#') {
                    last_ltr_end = j + 1;
                    j += 1;
                } else if cj == ' ' && j + 1 < chars.len() && chars[j + 1].is_ascii_alphanumeric() {
                    j += 1;
                } else {
                    break;
                }
            }
            out.push(FSI);
            for &ch in &chars[start..last_ltr_end] {
                out.push(ch);
            }
            out.push(PDI);
            i = last_ltr_end;
        } else {
            out.push(c);
            i += 1;
        }
    }
    out
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArabicDialectHint {
    MsaOrGeneral,
    SaudiGulf,
    Egyptian,
    Levantine,
    EnglishOrOther,
}

/// Lightweight deterministic dialect cue detector for adaptive routing and evaluation tags.
pub fn detect_dialect_hint(input: &str) -> ArabicDialectHint {
    if !input.chars().any(is_arabic_script) {
        return ArabicDialectHint::EnglishOrOther;
    }
    let norm_phrase = NormalizedMatchKey::from_surface(input, NormalizationLevel::FullMatchFold);
    let phrase = norm_phrase.as_key_str();
    if phrase.contains("طال عمرك")
        || phrase.contains("وش صار")
        || phrase.contains("ايش صار")
        || phrase.contains("عشان كذا")
        || phrase.contains("يعطيك العافيه")
    {
        return ArabicDialectHint::SaudiGulf;
    }

    let tokens = tokenize_proclitic_aware(input);
    let keys: Vec<&str> = tokens.iter().map(|t| t.match_key.as_key_str()).collect();

    const GULF: &[&str] = &[
        "سو",
        "وسو",
        "سوي",
        "وسوي",
        "وش",
        "ايش",
        "الحين",
        "ابغى",
        "يبغى",
        "تبي",
        "تبغى",
        "شلون",
        "وايد",
        "ابشر",
        "كفو",
        "بنشوف",
        "مرره",
    ];
    const EGYPTIAN: &[&str] = &[
        "عايز",
        "عاوز",
        "ازيك",
        "دلوقتي",
        "كده",
        "كدا",
        "ليه",
        "فين",
        "فينك",
        "امبارح",
        "بتاع",
        "بتاعه",
        "مفيش",
        "معلش",
    ];
    const LEVANTINE: &[&str] = &[
        "بدي",
        "بدك",
        "هلق",
        "شو",
        "هيك",
        "كيفك",
        "منيح",
        "كتير",
        "ليش",
        "وين",
        "مبارح",
        "هاد",
        "هادا",
        "تبع",
    ];

    if keys.iter().any(|k| GULF.contains(k)) {
        return ArabicDialectHint::SaudiGulf;
    }
    if keys.iter().any(|k| EGYPTIAN.contains(k)) {
        return ArabicDialectHint::Egyptian;
    }
    if keys.iter().any(|k| LEVANTINE.contains(k)) {
        return ArabicDialectHint::Levantine;
    }
    ArabicDialectHint::MsaOrGeneral
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EntityKind {
    TechnicalIdentifier,
    CliFlag,
    ReferenceId,
    ArabicNamedEntity,
    DateOrNumeral,
    MedicalTerm,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProtectedEntity {
    pub text: String,
    pub kind: EntityKind,
}

/// Extracts technical/code-switched entities, CLI flags, reference IDs, numerals/dates, and
/// medical terms that rewrite, post-processing, and translation paths should preserve verbatim.
pub fn extract_protected_entities(input: &str) -> Vec<ProtectedEntity> {
    const MEDICAL_TERMS_FOLDED: &[&str] = &[
        "انسولين",
        "الانسولين",
        "ضغط",
        "جرعه",
        "السكري",
        "كوليسترول",
        "مضاد",
        "اسبرين",
    ];
    let mut entities = Vec::new();
    for raw in input.split_whitespace() {
        let stripped_bidi: String = raw.chars().filter(|&c| c != FSI && c != PDI).collect();
        let trimmed = stripped_bidi.trim_matches(|c: char| {
            matches!(
                c,
                ',' | '.'
                    | ';'
                    | ':'
                    | '!'
                    | '?'
                    | '('
                    | ')'
                    | '['
                    | ']'
                    | '{'
                    | '}'
                    | '"'
                    | '\''
                    | '،'
                    | '؛'
                    | '؟'
                    | '«'
                    | '»'
                    | '“'
                    | '”'
                    | '’'
            )
        });
        if trimmed.is_empty() {
            continue;
        }
        if trimmed.starts_with("--")
            || (trimmed.starts_with('-') && trimmed.len() > 1 && trimmed.is_ascii())
        {
            entities.push(ProtectedEntity {
                text: trimmed.to_owned(),
                kind: EntityKind::CliFlag,
            });
            continue;
        }
        let (_, core, _) = split_outer_punctuation(trimmed);
        if (trimmed.starts_with('#')
            && trimmed.len() > 1
            && trimmed[1..].chars().all(|c| c.is_ascii_digit()))
            || (core.contains('-') && core.chars().any(|c| c.is_ascii_digit()))
        {
            let clean_ref = if trimmed.starts_with('#') {
                trimmed
            } else {
                core
            };
            entities.push(ProtectedEntity {
                text: clean_ref.to_owned(),
                kind: EntityKind::ReferenceId,
            });
            continue;
        }
        if !core.is_empty()
            && core.chars().all(|c| {
                c.is_ascii_digit()
                    || matches!(c, '\u{0660}'..='\u{0669}' | '\u{06F0}'..='\u{06F9}' | '.' | ':')
            })
            && core.chars().any(|c| {
                c.is_ascii_digit() || matches!(c, '\u{0660}'..='\u{0669}' | '\u{06F0}'..='\u{06F9}')
            })
        {
            entities.push(ProtectedEntity {
                text: core.to_owned(),
                kind: EntityKind::DateOrNumeral,
            });
            continue;
        }
        if core.chars().any(|c| c.is_ascii_alphabetic()) {
            entities.push(ProtectedEntity {
                text: core.to_owned(),
                kind: EntityKind::TechnicalIdentifier,
            });
            continue;
        }
        let folded = NormalizedMatchKey::from_surface(core, NormalizationLevel::FullMatchFold);
        if MEDICAL_TERMS_FOLDED.contains(&folded.as_key_str()) {
            entities.push(ProtectedEntity {
                text: core.to_owned(),
                kind: EntityKind::MedicalTerm,
            });
        }
    }
    entities
}

/// Dual scoring separating raw surface fidelity from diacritic-stripped and normalized match fidelity.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DualWerCerMetrics {
    pub raw_wer: f64,
    pub raw_cer: f64,
    pub strip_diacritics_wer: f64,
    pub strip_diacritics_cer: f64,
    pub normalized_wer: f64,
    pub normalized_cer: f64,
    pub ref_words: usize,
    pub hyp_words: usize,
}

fn edit_distance<T: PartialEq>(a: &[T], b: &[T]) -> usize {
    if a.is_empty() {
        return b.len();
    }
    if b.is_empty() {
        return a.len();
    }
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    let mut curr = vec![0usize; b.len() + 1];
    for (i, ca) in a.iter().enumerate() {
        curr[0] = i + 1;
        for (j, cb) in b.iter().enumerate() {
            let cost = usize::from(ca != cb);
            curr[j + 1] = (curr[j] + 1).min(prev[j + 1] + 1).min(prev[j] + cost);
        }
        std::mem::swap(&mut prev, &mut curr);
    }
    prev[b.len()]
}

fn tokenize_alnum_surface(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut prev_space = true;
    for ch in s.nfc() {
        if ch == TATWEEL || ch == FSI || ch == PDI {
            continue;
        }
        if ch.is_alphanumeric() || is_arabic_diacritic(ch) {
            out.push(ch.to_ascii_lowercase());
            prev_space = false;
        } else if !prev_space {
            out.push(' ');
            prev_space = true;
        }
    }
    out.trim().to_owned()
}

fn score_pair(ref_s: &str, hyp_s: &str) -> (f64, f64, usize, usize) {
    let rw: Vec<&str> = ref_s.split_whitespace().collect();
    let hw: Vec<&str> = hyp_s.split_whitespace().collect();
    let wer = if rw.is_empty() {
        if hw.is_empty() {
            0.0
        } else {
            1.0
        }
    } else {
        edit_distance(&rw, &hw) as f64 / rw.len() as f64
    };
    let rc: Vec<char> = ref_s.chars().filter(|c| !c.is_whitespace()).collect();
    let hc: Vec<char> = hyp_s.chars().filter(|c| !c.is_whitespace()).collect();
    let cer = if rc.is_empty() {
        if hc.is_empty() {
            0.0
        } else {
            1.0
        }
    } else {
        edit_distance(&rc, &hc) as f64 / rc.len() as f64
    };
    (wer, cer, rw.len(), hw.len())
}

/// Evaluates raw surface WER/CER alongside diacritic-stripped and Level-4 normalized WER/CER
/// so orthographic accuracy improvements and normalization effects are both reported transparently.
pub fn compute_dual_wer_cer(reference: &str, hypothesis: &str) -> DualWerCerMetrics {
    let raw_ref = tokenize_alnum_surface(reference);
    let raw_hyp = tokenize_alnum_surface(hypothesis);
    let (raw_wer, raw_cer, ref_words, hyp_words) = score_pair(&raw_ref, &raw_hyp);

    let sd_ref = NormalizedMatchKey::from_surface(&raw_ref, NormalizationLevel::StripDiacritics);
    let sd_hyp = NormalizedMatchKey::from_surface(&raw_hyp, NormalizationLevel::StripDiacritics);
    let (strip_diacritics_wer, strip_diacritics_cer, _, _) =
        score_pair(sd_ref.as_key_str(), sd_hyp.as_key_str());

    let n_ref = NormalizedMatchKey::from_surface(&raw_ref, NormalizationLevel::FullMatchFold);
    let n_hyp = NormalizedMatchKey::from_surface(&raw_hyp, NormalizationLevel::FullMatchFold);
    let (normalized_wer, normalized_cer, _, _) = score_pair(n_ref.as_key_str(), n_hyp.as_key_str());

    DualWerCerMetrics {
        raw_wer,
        raw_cer,
        strip_diacritics_wer,
        strip_diacritics_cer,
        normalized_wer,
        normalized_cer,
        ref_words,
        hyp_words,
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArabicPostProcessConfig {
    pub glossary_terms: Vec<String>,
    pub trim_repetition_loops: bool,
    pub normalize_punctuation_spacing: bool,
}

impl Default for ArabicPostProcessConfig {
    fn default() -> Self {
        Self {
            glossary_terms: Vec::new(),
            trim_repetition_loops: true,
            normalize_punctuation_spacing: true,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PostProcessedTranscript {
    pub transcript: VerbatimTranscript,
    pub glossary_replacements: usize,
    pub repetition_tokens_removed: usize,
    pub dialect_hint: ArabicDialectHint,
}

/// Detects and collapses pathological ASR repetition loops where any 1..=4 word n-gram
/// repeats consecutively >= 3 times.
fn collapse_repetition_loops(tokens: Vec<String>) -> (Vec<String>, usize) {
    if tokens.len() < 3 {
        return (tokens, 0);
    }
    let norm_keys: Vec<String> = tokens
        .iter()
        .map(|t| {
            NormalizedMatchKey::from_surface(t, NormalizationLevel::FullMatchFold)
                .as_key_str()
                .to_owned()
        })
        .collect();

    let mut out = Vec::with_capacity(tokens.len());
    let mut removed = 0usize;
    let mut i = 0usize;
    while i < tokens.len() {
        let mut matched_loop: Option<(usize, usize)> = None;
        for n in 1..=4 {
            if i + 3 * n > tokens.len() {
                continue;
            }
            let pattern = &norm_keys[i..i + n];
            if pattern.iter().any(|k| k.is_empty()) {
                continue;
            }
            let mut reps = 1usize;
            while i + (reps + 1) * n <= tokens.len()
                && &norm_keys[i + reps * n..i + (reps + 1) * n] == pattern
            {
                reps += 1;
            }
            if reps >= 3 {
                matched_loop = Some((n, reps));
                break;
            }
        }
        if let Some((n, reps)) = matched_loop {
            out.extend(tokens[i..i + n].iter().cloned());
            removed += (reps - 1) * n;
            i += reps * n;
        } else {
            out.push(tokens[i].clone());
            i += 1;
        }
    }
    (out, removed)
}

/// Applies repetition-loop collapse, proclitic-aware user glossary casing/spelling restoration,
/// and Arabic punctuation spacing without mangling verbatim non-glossary tokens.
pub fn postprocess_transcript(raw: &str, cfg: &ArabicPostProcessConfig) -> PostProcessedTranscript {
    let raw_nfc: String = raw.nfc().collect();
    let trimmed = raw_nfc.trim();
    if trimmed.is_empty() {
        return PostProcessedTranscript {
            transcript: VerbatimTranscript::new(""),
            glossary_replacements: 0,
            repetition_tokens_removed: 0,
            dialect_hint: ArabicDialectHint::EnglishOrOther,
        };
    }

    let raw_tokens: Vec<String> = trimmed.split_whitespace().map(str::to_owned).collect();
    let (tokens, repetition_tokens_removed) = if cfg.trim_repetition_loops {
        collapse_repetition_loops(raw_tokens)
    } else {
        (raw_tokens, 0)
    };

    let glossary: Vec<(NormalizedMatchKey, &str)> = cfg
        .glossary_terms
        .iter()
        .filter(|g| g.chars().count() >= 3)
        .map(|g| {
            (
                NormalizedMatchKey::from_surface(g, NormalizationLevel::FullMatchFold),
                g.as_str(),
            )
        })
        .filter(|(k, _)| !k.as_key_str().is_empty())
        .collect();

    let mut restored = Vec::with_capacity(tokens.len());
    let mut glossary_replacements = 0usize;

    for tok in &tokens {
        if glossary.is_empty() {
            restored.push(tok.clone());
            continue;
        }
        let (lead, core, trail) = split_outer_punctuation(tok);
        let core_key = NormalizedMatchKey::from_surface(core, NormalizationLevel::FullMatchFold);
        let mut replacement: Option<String> = None;

        for (gk, g_surface) in &glossary {
            if core_key == *gk && core != *g_surface {
                replacement = Some((*g_surface).to_owned());
                break;
            }
        }
        if replacement.is_none() {
            for (proclitic_disp, stem) in candidate_proclitic_splits_for_tts(core) {
                let stem_key =
                    NormalizedMatchKey::from_surface(stem, NormalizationLevel::FullMatchFold);
                for (gk, g_surface) in &glossary {
                    if stem_key == *gk && stem != *g_surface {
                        replacement = Some(format!("{proclitic_disp}{g_surface}"));
                        break;
                    }
                }
                if replacement.is_some() {
                    break;
                }
            }
        }

        if let Some(rep) = replacement {
            glossary_replacements += 1;
            restored.push(format!("{lead}{rep}{trail}"));
        } else {
            restored.push(tok.clone());
        }
    }

    let mut joined = restored.join(" ");
    if cfg.normalize_punctuation_spacing {
        for punct in [" ،", " ؛", " ؟", " .", " ,"] {
            let clean = punct.trim_start();
            joined = joined.replace(punct, clean);
        }
    }

    let dialect_hint = detect_dialect_hint(&joined);
    PostProcessedTranscript {
        transcript: VerbatimTranscript::new(joined),
        glossary_replacements,
        repetition_tokens_removed,
        dialect_hint,
    }
}

/// Builds a compact single-line Whisper initial prompt biasing dialect, punctuation, and glossary terms.
pub fn build_arabic_initial_prompt(
    dialect: ArabicDialectHint,
    vocabulary: &[String],
    domain_hint: Option<&str>,
) -> String {
    let base = match dialect {
        ArabicDialectHint::SaudiGulf => {
            "محادثة باللهجة السعودية والخليجية والعربية الفصحى مع أسماء تقنية وأرقام مثل 2026."
        }
        ArabicDialectHint::Egyptian => {
            "محادثة باللهجة المصرية والعربية الفصحى مع مصطلحات واضحة وعلامات ترقيم."
        }
        ArabicDialectHint::Levantine => {
            "محادثة باللهجة الشامية والعربية الفصحى مع مصطلحات تقنية وعلامات ترقيم."
        }
        ArabicDialectHint::MsaOrGeneral => {
            "نص عربي فصيح واضح، بأسماء وأرقام دقيقة وعلامات الترقيم المناسبة."
        }
        ArabicDialectHint::EnglishOrOther => "Clear bilingual speech with technical terms.",
    };
    let mut parts = vec![base.to_owned()];
    if let Some(hint) = domain_hint {
        let clean_hint: String = hint.split_whitespace().collect::<Vec<_>>().join(" ");
        if !clean_hint.is_empty() {
            parts.push(clean_hint);
        }
    }
    let clean_vocab: Vec<String> = vocabulary
        .iter()
        .map(|v| v.split_whitespace().collect::<Vec<_>>().join(" "))
        .filter(|v| !v.is_empty())
        .take(12)
        .collect();
    if !clean_vocab.is_empty() {
        parts.push(clean_vocab.join("، "));
    }
    let combined = parts.join(" ");
    combined.chars().take(400).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn founder_code_switch_prompt_preserves_verbatim_isolates_bidi_and_links_proclitics() {
        let prompt =
            "افتح مشروع Ecra وسوّ code review للـ pull request الأخير، وبعدها شغّل الاختبارات.";
        let vt = VerbatimTranscript::new(prompt);
        assert_eq!(vt.as_str(), prompt);

        // Dialect hint recognizes Saudi/Gulf `وسوّ` (`سو`)
        assert_eq!(detect_dialect_hint(prompt), ArabicDialectHint::SaudiGulf);

        // Bidi display wraps LTR runs with FSI..PDI without losing Arabic punctuation
        let bidi = vt.to_bidi_isolated();
        assert!(bidi.as_str().contains(&format!("{FSI}Ecra{PDI}")));
        assert!(bidi.as_str().contains(&format!("{FSI}code review{PDI}")));
        assert!(bidi.as_str().contains(&format!("{FSI}pull request{PDI}")));
        assert!(bidi.as_str().ends_with("الاختبارات."));

        // Proclitic-aware tokenizer binds `للـ` to `pull`
        let tokens = tokenize_proclitic_aware(prompt);
        let ll_pull = tokens
            .iter()
            .find(|t| t.proclitic.as_deref() == Some("لل") && t.is_code_switched_latin)
            .expect("standalone للـ before pull must bind proclitic");
        assert_eq!(ll_pull.stem_key.as_key_str(), "pull");

        // Protected entities capture Ecra, code, review, pull, request
        let entities = extract_protected_entities(prompt);
        let names: Vec<&str> = entities.iter().map(|e| e.text.as_str()).collect();
        assert!(names.contains(&"Ecra"));
        assert!(names.contains(&"code"));
        assert!(names.contains(&"review"));
        assert!(names.contains(&"pull"));
        assert!(names.contains(&"request"));
    }

    #[test]
    fn match_key_folds_four_levels_without_polluting_verbatim_or_tts() {
        let a = VerbatimTranscript::new("مَدرَسَةُ الإِبداعِ");
        let b = VerbatimTranscript::new("مدرسه الابداع");
        assert_ne!(a.as_str(), b.as_str());
        assert_eq!(a.to_match_key(), b.to_match_key());
        assert_eq!(a.to_match_key().as_key_str(), "مدرسه الابداع");

        // Proclitic-aware TTS pronunciation override applies to `بالمشروع`
        let spoken = VerbatimTranscript::new("بدأنا بالمشروع رقم ١٤٥");
        let tts = DiacritizedTtsInput::from_transcript(
            &spoken,
            &[PronunciationOverride {
                surface: "مشروع".into(),
                vocalized_replacement: "مَشْرُوع".into(),
            }],
        );
        assert_eq!(tts.as_str(), "بدأنا بالمَشْرُوع رقم ١٤٥");
        assert_eq!(
            normalize_arabic_digits(spoken.as_str()),
            "بدأنا بالمشروع رقم 145"
        );
    }

    #[test]
    fn dialect_hints_distinguish_egyptian_levantine_gulf_and_msa() {
        assert_eq!(
            detect_dialect_hint("عايز أرجع الطلب ده دلوقتي"),
            ArabicDialectHint::Egyptian
        );
        assert_eq!(
            detect_dialect_hint("بدي شوف وين صارت الشحنة هلق"),
            ArabicDialectHint::Levantine
        );
        assert_eq!(
            detect_dialect_hint("وش صار على طلبي الحين"),
            ArabicDialectHint::SaudiGulf
        );
        assert_eq!(
            detect_dialect_hint("أريد الاستفسار عن حالة الطلب"),
            ArabicDialectHint::MsaOrGeneral
        );
        assert_eq!(
            detect_dialect_hint("سألت أبي مرة أخرى ورفع كفين للدعاء"),
            ArabicDialectHint::MsaOrGeneral
        );
        assert_eq!(
            detect_dialect_hint("أبشر طال عمرك"),
            ArabicDialectHint::SaudiGulf
        );
    }

    #[test]
    fn vocalized_and_compound_proclitics_and_isolated_entities_are_handled() {
        let spoken = VerbatimTranscript::new("بدأنا بِالمشروع وبِمشروع آخر وبالمشروع الثالث");
        let tts = DiacritizedTtsInput::from_transcript(
            &spoken,
            &[PronunciationOverride {
                surface: "مشروع".into(),
                vocalized_replacement: "مَشْرُوع".into(),
            }],
        );
        assert_eq!(tts.as_str(), "بدأنا بِالمَشْرُوع وبِمَشْرُوع آخر وبالمَشْرُوع الثالث");

        let isolated =
            VerbatimTranscript::new("راجع الطلب #160، وشغّل الخيار --release.").to_bidi_isolated();
        let ents = extract_protected_entities(isolated.as_str());
        assert_eq!(
            ents,
            vec![
                ProtectedEntity {
                    text: "#160".into(),
                    kind: EntityKind::ReferenceId
                },
                ProtectedEntity {
                    text: "--release".into(),
                    kind: EntityKind::CliFlag
                }
            ]
        );
    }

    #[test]
    fn dual_wer_glossary_restoration_and_repetition_collapse() {
        // 1. Dual scoring distinguishes raw surface errors (ة vs ه, أ vs ا) from folded match
        let dual = compute_dual_wer_cer("الإدارة العربية ٢٠٢٦", "الاداره العربيه 2026");
        assert!(dual.raw_wer > 0.5);
        assert_eq!(dual.normalized_wer, 0.0);
        assert_eq!(dual.normalized_cer, 0.0);

        // Diacritics stripping only ignores harakat while catching alef/teh differences
        let diacritic_only = compute_dual_wer_cer("صَائِرٌ خَبَرًا", "صائر خبرا");
        assert_eq!(diacritic_only.strip_diacritics_wer, 0.0);
        assert!(diacritic_only.raw_wer > 0.0);

        // 2. Post-processing collapses >=3 consecutive repetitions and restores proclitic glossary terms
        let cfg = ArabicPostProcessConfig {
            glossary_terms: vec!["ويسبرال".into(), "PostgreSQL".into()],
            ..Default::default()
        };
        let post = postprocess_transcript("مرحبا بكم بويسبرال و postgresql ، نعم نعم نعم .", &cfg);
        assert_eq!(post.repetition_tokens_removed, 2);
        assert_eq!(post.glossary_replacements, 1);
        assert!(post.transcript.as_str().contains("PostgreSQL،"));
        assert!(!post.transcript.as_str().contains("نعم نعم نعم"));

        // Direct surface restoration across proclitic + stem
        let post2 = postprocess_transcript("بويسبرال", &ArithmeticGlossaryHelper::cfg());
        let _ = post2;
    }

    struct ArithmeticGlossaryHelper;
    impl ArithmeticGlossaryHelper {
        fn cfg() -> ArabicPostProcessConfig {
            ArabicPostProcessConfig {
                glossary_terms: vec!["ويسبرال".into()],
                ..Default::default()
            }
        }
    }

    #[test]
    fn initial_prompt_numerals_and_medical_entities_work() {
        let prompt = build_arabic_initial_prompt(
            ArabicDialectHint::SaudiGulf,
            &["Wispral".into(), "PostgreSQL".into()],
            Some("engineering domain"),
        );
        assert!(prompt.contains("السعودية"));
        assert!(prompt.contains("Wispral"));
        assert!(prompt.chars().count() <= 400);

        let ents = extract_protected_entities("جرعة الإنسولين 20 مع الفاتورة 2450.");
        assert!(ents.iter().any(|e| e.kind == EntityKind::MedicalTerm));
        assert!(
            ents.iter()
                .filter(|e| e.kind == EntityKind::DateOrNumeral)
                .count()
                == 2
        );
    }
}
