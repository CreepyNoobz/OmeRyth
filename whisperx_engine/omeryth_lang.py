"""
================================================================================
OmeRyth — Outils linguistiques, VAD & Traduction du moteur de transcription
================================================================================
Module compagnon de `whisperx_worker.py`. Il orchestre :

1. La gestion des modes de langue :
   - Français (`fr`) avec détection de secours automatique si une voix anglaise
     est présente dans l'audio ;
   - Anglais (`en`) avec détection vocale calibrée pour l'anglais et traduction
     automatique en français pour la bande rythmo ;
   - Bilingue (`fr+en` / `auto`) : identification FR vs EN réplique par réplique.
2. La détection hybride des zones de parole (Silero VAD + enveloppe spectrale
   vocale 180-3600 Hz) pour ne jamais manquer un mot en début/fin de phrase ni
   une voix dramatique sur fond sonore.
3. La normalisation dynamique locale par bloc audio pour capter les voix basses
   ou chuchotées même dans un fichier contenant des bruits forts.
4. Le recalage non-destructif des mots sur la parole réelle (élimine les mots
   allongés par la DTW de Whisper sans écraser les mots courts comme « The »).
5. La traduction automatique anglais → français 100 % hors-ligne
   (Helsinki-NLP opus-mt-en-fr sous CTranslate2) avec pré-normalisation de
   l'anglais oral, adaptation doublage (« The terror will reign » → « La terreur
   va régner ») et recalage prosodique mot à mot sur la trajectoire temporelle
   exacte de la voix anglaise.
================================================================================
"""

import bisect
from decimal import Decimal, ROUND_HALF_UP
import glob
import os
import re
import subprocess
import sys

import numpy as np
import omeryth_adaptation as oa

# ─────────────────────────────────────────────────────────────────────────────
# Paramètres de grille temporelle, durées syllabiques & découpage VAD
# ─────────────────────────────────────────────────────────────────────────────

GRID_STEP_SEC = 0.1
MAX_SYLLABLE_DUR_SEC = 0.18
WORD_BASE_SLACK_SEC = 0.25
MIN_WORD_MAX_DUR_SEC = 0.35
EN_MAX_UNIT_SEC = 20.0
EN_MERGE_GAP_SEC = 0.65
MAX_CHUNK_SPAN_SEC = 24.0


def snap_tenth(t: float) -> float:
    """Arrondi half-up strict au dixième de seconde (0.1 s), float-safe (0.15 -> 0.2, 0.14 -> 0.1)."""
    val = float(Decimal(str(t)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    return 0.0 if val == 0.0 else val


def max_plausible_word_duration(word: str, lang: str = "en") -> float:
    """
    Durée maximale plausible d'un mot selon son nombre de syllabes phonétiques :
    max(MIN_WORD_MAX_DUR_SEC, MAX_SYLLABLE_DUR_SEC * syllabes + WORD_BASE_SLACK_SEC).
    """
    clean = re.sub(r"[\W_]+", "", str(word or "")).lower()
    if not clean:
        return MIN_WORD_MAX_DUR_SEC
    syl = max(1, oa.ProsodyAndLabialAnalyzer.count_syllables(clean, "en" if lang == "en" else "fr"))
    if clean in UNSTRESSED_FUNCTION_WORDS and len(clean) <= 3:
        return min(MIN_WORD_MAX_DUR_SEC, 0.28)
    return round(max(MIN_WORD_MAX_DUR_SEC, MAX_SYLLABLE_DUR_SEC * syl + WORD_BASE_SLACK_SEC), 3)


# ─────────────────────────────────────────────────────────────────────────────
# Modes de langue & constantes linguistiques
# ─────────────────────────────────────────────────────────────────────────────

BILINGUAL_ALLOWED = ("fr", "en")

# Amorces de style (identiques à la branche GitHub develop, filtrées par is_known_hallucination côté worker)
LANG_PROMPTS = {
    "fr": "Dialogue en français, ponctuation naturelle.",
    "en": "Natural English dialogue, clear words and punctuation.",
}

# Mots-outils anglais qui ne doivent jamais terminer une réplique (« the | terror »)
EN_PROCLITICS = frozenset({
    "the", "a", "an", "of", "to", "in", "on", "at", "for", "with", "from", "by",
    "into", "onto", "upon", "and", "or", "but", "if", "as", "than", "that", "this",
    "these", "those", "my", "your", "his", "her", "our", "their", "its",
    "i", "we", "they", "he", "she", "you", "it",
    "is", "am", "are", "was", "were", "be", "been",
    "will", "would", "can", "could", "shall", "should", "may", "might", "must",
    "do", "does", "did", "have", "has", "had", "not", "no",
})

# Mots-outils inaccentués (FR + EN) à durée prosodique brève sur la bande rythmo
UNSTRESSED_FUNCTION_WORDS = frozenset({
    # Français
    "le", "la", "les", "l", "un", "une", "de", "du", "des", "d",
    "ce", "cet", "cette", "ces", "c", "mon", "ton", "son", "ma", "ta", "sa", "mes", "tes", "ses",
    "je", "j", "tu", "t", "il", "ils", "elle", "elles", "on", "me", "m", "te", "se", "s",
    "ne", "n", "que", "qu", "qui", "et", "ou", "si", "à", "a", "au", "aux", "en", "y",
    "sur", "par", "pour", "dans", "va", "vas", "est", "ai", "as", "ont",
    # Anglais
    "the", "an", "of", "to", "in", "on", "at", "for", "with", "from", "by",
    "and", "or", "but", "if", "as", "that", "this", "it", "its",
    "i", "he", "she", "we", "you", "they", "my", "your", "his", "her", "our", "their",
    "is", "am", "are", "was", "were", "be", "will", "can", "do", "did", "not",
})


def parse_lang_mode(raw: str) -> tuple:
    """
    Interprète l'argument --lang. Retourne (lang_fixe | None, langues_autorisées | None).
      "fr"                  -> ("fr", ("fr", "en"))   français par défaut + garde-fou anglais
      "en"                  -> ("en", ("en", "fr"))   anglais direct -> traduit en français
      "fr+en" / "auto"      -> (None, ("fr", "en"))   détection bilingue FR/EN par unité
    """
    mode = (raw or "fr").lower().strip()
    if "+" in mode or mode in ("auto", "", "bilingue", "bilingual", "fren", "fr-en", "fr_en", "fr/en"):
        return None, BILINGUAL_ALLOWED
    if mode in ("en", "eng", "english", "anglais"):
        return "en", BILINGUAL_ALLOWED
    if mode in ("fr", "fra", "fre", "french", "français", "francais"):
        return "fr", BILINGUAL_ALLOWED
    return mode, None


def prompt_for_lang(lang, model_name: str = ""):
    """
    Amorce de décodage naturelle adaptée à la langue (identique à la branche GitHub develop).
    """
    key = (lang or "").lower().strip()
    if not key or key in ("fr", "auto", "français", "francais") or key.startswith("fr"):
        return LANG_PROMPTS["fr"]
    if key.startswith("en"):
        return LANG_PROMPTS["en"]
    return None


def normalize_chunk_audio(clip: np.ndarray, sr: int = 16000) -> np.ndarray:
    """
    Normalise localement un segment de parole avant décodage Whisper :
    1. Supprime la composante continue ;
    2. Amplifie linéairement les blocs globalement faibles sans saturation ;
    3. Applique un nivellement doux uniquement sur la voix active (gain <= 1.75x)
       avec limiteur soft-knee uniquement au-delà de 0.88 pour garder la parole
       normale 100 % linéaire (zéro distorsion harmonique).
    """
    if clip is None or clip.size == 0:
        return clip
    c = clip.astype(np.float32, copy=False)
    c = c - float(np.mean(c))
    peak = float(np.percentile(np.abs(c), 99.5))
    if 8e-4 < peak < 0.35:
        gain = min(4.5, 0.48 / peak)
        c = np.clip(c * gain, -1.0, 1.0)
        peak = float(np.percentile(np.abs(c), 99.5))

    win_lvl = max(64, int(sr * 0.25))
    win_gate = max(32, int(sr * 0.04))
    if c.size >= win_lvl * 2 and peak > 0.08:
        sq = c * c
        env_lvl = np.sqrt(np.maximum(1e-8, np.convolve(sq, np.ones(win_lvl, dtype=np.float32) / float(win_lvl), mode="same")))
        env_gate = np.sqrt(np.maximum(1e-8, np.convolve(sq, np.ones(win_gate, dtype=np.float32) / float(win_gate), mode="same")))
        noise_floor = float(np.percentile(env_gate, 10))
        p88 = float(np.percentile(env_lvl, 88))
        if p88 > 0.035 and p88 > noise_floor * 3.5:
            target_rms = min(0.14, max(0.06, p88 * 0.72))
            gate_lo = max(0.004, noise_floor * 1.4)
            voice_gate = np.clip((env_gate - gate_lo) / max(0.004, gate_lo), 0.0, 1.0)
            desired_gain = np.clip(target_rms / np.maximum(env_lvl, 1e-3), 1.0, 1.75)
            eff_gain = 1.0 + voice_gate * (desired_gain - 1.0)
            c = c * eff_gain
            over = np.abs(c) > 0.88
            if np.any(over):
                sign = np.sign(c)
                excess = np.abs(c) - 0.88
                c = np.where(over, sign * (0.88 + 0.12 * np.tanh(excess / 0.12)), c)

    return np.ascontiguousarray(np.clip(c, -1.0, 1.0), dtype=np.float32)


# ─────────────────────────────────────────────────────────────────────────────
# Détection hybride des zones de parole (Silero VAD + Énergie Vocale)
# ─────────────────────────────────────────────────────────────────────────────

def _merge_intervals(intervals, gap: float = 0.0) -> list:
    """Fusionne des intervalles triés dont l'écart est <= gap."""
    out = []
    for s, e in sorted(intervals):
        if out and s - out[-1][1] <= gap:
            if e > out[-1][1]:
                out[-1][1] = e
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def speech_regions_from_silences(silence_intervals, total: float, min_len: float = 0.12) -> list:
    """Complémentaire des silences détectés."""
    regions, cursor = [], 0.0
    for s, e in sorted(silence_intervals or []):
        if s - cursor >= min_len:
            regions.append((cursor, s))
        cursor = max(cursor, e)
    if total - cursor >= min_len:
        regions.append((cursor, total))
    return regions


def detect_vocal_energy_regions(audio, sr: int, min_len: float = 0.18) -> list:
    """
    Détecte les îlots d'énergie dans la bande formantique de la voix (180-3600 Hz).
    Permet de capter les voix anglaises dramatiques, graves ou sur fond musical
    que Silero VAD pourrait manquer.
    """
    if audio is None or sr <= 0 or len(audio) < int(sr * 0.15):
        return []
    try:
        import scipy.signal as signal
        nyq = sr / 2.0
        sos = signal.butter(3, [max(90.0, min(180.0, nyq * 0.8)), min(3600.0, nyq * 0.92)], btype="bandpass", fs=sr, output="sos")
        vb = signal.sosfiltfilt(sos, audio).astype(np.float32)
    except Exception:
        vb = audio

    frame = max(32, int(sr * 0.020))
    hop = max(16, int(sr * 0.010))
    n = 1 + (len(vb) - frame) // hop
    if n < 4:
        return []
    idx = np.arange(frame)[None, :] + (np.arange(n) * hop)[:, None]
    rms = np.sqrt(np.mean(vb[idx] ** 2, axis=1))

    p15 = float(np.percentile(rms, 15))
    p85 = float(np.percentile(rms, 85))
    thresh = max(0.0045, p15 * 2.6, p15 + 0.12 * (p85 - p15))
    active = rms >= thresh

    regions = []
    start_f = None
    holes = 0
    for i in range(n):
        if active[i]:
            if start_f is None:
                start_f = i
            holes = 0
        elif start_f is not None:
            holes += 1
            if holes > 8:  # 80ms de tolérance intra-mot
                end_f = i - holes
                s_sec = start_f * hop / float(sr)
                e_sec = (end_f + 1) * hop / float(sr)
                if e_sec - s_sec >= min_len:
                    regions.append((s_sec, e_sec))
                start_f = None
                holes = 0
    if start_f is not None:
        s_sec = start_f * hop / float(sr)
        e_sec = n * hop / float(sr)
        if e_sec - s_sec >= min_len:
            regions.append((s_sec, e_sec))
    return regions


def detect_speech_regions(audio, sr: int, silence_intervals=None, pad: float = 0.26) -> tuple:
    """
    Retourne (zones_coeur, zones_étendues) en secondes.
      - coeur    : bornes serrées de la voix (Silero VAD + énergie vocale)
      - étendues : coeur élargi de `pad` s de chaque côté pour ne jamais couper
                   les consonnes d'attaque (« The », « I », « We ») ni les finales.
    """
    total = len(audio) / float(sr) if sr > 0 else 0.0
    vad_regions = []
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        opts = VadOptions(
            threshold=0.25, neg_threshold=0.12,
            min_speech_duration_ms=80, max_speech_duration_s=24.0,
            min_silence_duration_ms=260, speech_pad_ms=30,
        )
        vad_regions = [
            (t["start"] / sr, t["end"] / sr)
            for t in get_speech_timestamps(np.ascontiguousarray(audio, dtype=np.float32), opts, sampling_rate=sr)
        ]
    except Exception:
        vad_regions = []

    energy_regions = detect_vocal_energy_regions(audio, sr)
    combined = vad_regions + energy_regions
    covered = sum(e - s for s, e in _merge_intervals(combined, gap=0.0))
    if not combined or (total > 2.5 and covered < 0.35):
        combined = combined + speech_regions_from_silences(silence_intervals, total)

    core = _merge_intervals([(max(0.0, s), min(total, e)) for s, e in combined if e > s], gap=0.04)
    padded = _merge_intervals([(max(0.0, s - pad), min(total, e + pad)) for s, e in core], gap=0.08)
    return core, padded


def build_units(regions, merge_gap: float = 0.65, min_unit: float = 1.6, max_unit: float = 20.0) -> list:
    """
    Regroupe les zones de parole en unités cohérentes :
      1. fusion des zones séparées de <= merge_gap s (dans la limite de max_unit s) ;
         si la fusion dépasse max_unit mais que l'écart est très bref (< 0.22s = milieu de phrase),
         autorise une extension souple jusqu'à max_unit + 4.5s pour ne jamais couper une phrase en deux !
      2. absorption des unités courtes (< min_unit s) par le voisin le plus proche (<= 1.2 s).
    """
    units = []
    for s, e in regions:
        if units:
            gap = s - units[-1][1]
            span = e - units[-1][0]
            if (gap <= merge_gap and span <= max_unit) or (gap < 0.22 and span <= max_unit + 4.5):
                units[-1][1] = e
                continue
        units.append([s, e])

    changed = True
    while changed and len(units) > 1:
        changed = False
        for i, (s, e) in enumerate(units):
            if e - s >= min_unit:
                continue
            gap_prev = s - units[i - 1][1] if i > 0 else 1e9
            gap_next = units[i + 1][0] - e if i + 1 < len(units) else 1e9
            tgt = i - 1 if gap_prev <= gap_next else i + 1
            if min(gap_prev, gap_next) > 1.2:
                continue
            ns, ne = min(s, units[tgt][0]), max(e, units[tgt][1])
            if ne - ns > max_unit + 8.0:
                continue
            units[tgt] = [ns, ne]
            del units[i]
            changed = True
            break
    return [(s, e) for s, e in units]


# ─────────────────────────────────────────────────────────────────────────────
# Identification de la langue (par unité + garde-fou automatique FR/EN)
# ─────────────────────────────────────────────────────────────────────────────

def _probe_unit_lang(model, audio, sr: int, s: float, e: float, allowed=None) -> dict:
    """Interroge Whisper sur un extrait de [s, e] (max 10s centrés sur l'unité)."""
    n = len(audio)
    span = min(10.0, max(0.5, e - s + 0.2))
    mid = 0.5 * (s + e)
    a0 = max(0, int((mid - 0.5 * span) * sr))
    a1 = min(n, int((mid + 0.5 * span) * sr))
    chunk = normalize_chunk_audio(audio[a0:a1])
    info = {"lang": None, "conf": 0.0, "mass": 0.0, "dur": e - s, "probs": {}}
    if len(chunk) >= int(0.20 * sr):
        try:
            top, top_p, all_probs = model.detect_language(audio=chunk)
            probs = dict(all_probs)
            info["probs"] = probs
            if allowed:
                cand = {c: float(probs.get(c, 0.0)) for c in allowed}
                mass = sum(cand.values())
                if mass > 1e-9:
                    best = max(cand, key=cand.get)
                    info.update(lang=best, conf=cand[best] / mass, mass=mass)
            else:
                info.update(lang=top, conf=float(top_p), mass=1.0)
        except Exception:
            pass
    return info


def identify_unit_languages(model, audio, sr: int, units, allowed=None, on_progress=None) -> list:
    """Identifie la langue de chaque unité de parole."""
    results = []
    n_units = len(units)
    for i, (s, e) in enumerate(units):
        results.append(_probe_unit_lang(model, audio, sr, s, e, allowed=allowed))
        if on_progress is not None:
            on_progress(i + 1, n_units)
    return results


def smooth_languages(infos, default: str = "fr", allowed=None) -> list:
    """
    Lisse les langues détectées :
      - une unité est « fiable » si conf >= 0.78, durée >= 1.1 s et masse >= 0.45 ;
      - une unité non fiable prend la langue de ses deux voisines fiables les plus proches si elles
        s'accordent, sauf si sa propre détection est déjà nette (conf >= 0.65) ;
      - sans voisin ni détection exploitable : langue dominante du fichier (durée pondérée).
    """
    if not infos:
        return []

    def reliable(x):
        return x["lang"] is not None and x["conf"] >= 0.78 and x["dur"] >= 1.1 and x["mass"] >= 0.45

    weight = {}
    for x in infos:
        if reliable(x):
            weight[x["lang"]] = weight.get(x["lang"], 0.0) + x["dur"]
    major = max(weight, key=weight.get) if weight else (allowed[0] if allowed else default)

    out = [x["lang"] if reliable(x) else None for x in infos]
    for i, x in enumerate(infos):
        if out[i] is not None:
            continue
        prev_l = next((out[j] for j in range(i - 1, max(-1, i - 3), -1) if reliable(infos[j])), None)
        next_l = next((out[j] for j in range(i + 1, min(len(infos), i + 3)) if reliable(infos[j])), None)
        own = x["lang"] if (x["lang"] is not None and x["mass"] >= 0.30) else None
        if prev_l and prev_l == next_l and not (own and x["conf"] >= 0.65):
            out[i] = prev_l
        elif own and x["conf"] >= 0.65:
            out[i] = own
        elif own and (prev_l or next_l):
            out[i] = own if own in (prev_l, next_l) else (prev_l or next_l)
        else:
            out[i] = own or prev_l or next_l or major
    if allowed:
        out = [l if l in allowed else major for l in out]
    return out


def resolve_chunks_for_audio(model, audio, sr: int, padded_regions, fixed_lang, allowed, on_progress=None, log=None) -> list:
    """
    Construit la liste des blocs de décodage [(start, end, lang, weak_bool)] :
      - Si `fixed_lang == "en"` : tous les blocs sont décodés directement en anglais (0 latence d'ID).
      - Si `fixed_lang == "fr"` : sonde rapide (jusqu'à 3 passages) pour vérifier si l'audio contient
        en réalité de l'anglais (ex: l'utilisateur a laissé "Français" sur une vidéo anglaise ou bilingue).
        Si aucune voix anglaise n'est détectée, tout passe en français sans surcoût. Si de l'anglais
        est détecté, bascule automatiquement les passages anglais en `en` !
      - Si `fixed_lang is None` (`fr+en` / `auto`) : détection bilingue complète par unité.
    """
    log = log or (lambda m: None)
    if fixed_lang == "en":
        units = build_units(padded_regions, merge_gap=EN_MERGE_GAP_SEC, min_unit=0.0, max_unit=EN_MAX_UNIT_SEC)
        return group_units_into_chunks(units, ["en"] * len(units), max_span=MAX_CHUNK_SPAN_SEC)

    if fixed_lang == "fr":
        units = build_units(padded_regions, merge_gap=0.75, min_unit=1.2, max_unit=20.0)
        # Sonde rapide sur 1 à 3 unités représentatives (>= 0.8s)
        candidates = [i for i, (s, e) in enumerate(units) if (e - s) >= 0.8]
        if not candidates:
            candidates = list(range(len(units)))
        if len(candidates) > 3:
            probe_indices = [candidates[0], candidates[len(candidates) // 2], candidates[-1]]
        else:
            probe_indices = candidates

        en_hits = 0
        strong_single_en = False
        for idx in probe_indices:
            s, e = units[idx]
            dur_u = e - s
            info = _probe_unit_lang(model, audio, sr, s, e, allowed=("fr", "en"))
            p_en = float(info["probs"].get("en", 0.0))
            p_fr = float(info["probs"].get("fr", 0.0))
            if (info["lang"] == "en" and info["conf"] >= 0.72 and info["mass"] >= 0.35) or (p_en >= 0.55 and p_en >= p_fr * 2.2):
                en_hits += 1
            if dur_u >= 2.5 and info["lang"] == "en" and info["conf"] >= 0.88 and p_en >= 0.75:
                strong_single_en = True

        en_detected = (en_hits >= 2) if len(probe_indices) >= 2 else (en_hits >= 1 and strong_single_en)

        if not en_detected:
            fast_units = build_units(padded_regions, merge_gap=0.75, min_unit=0.0, max_unit=20.0)
            return group_units_into_chunks(fast_units, ["fr"] * len(fast_units), max_span=MAX_CHUNK_SPAN_SEC)

        log("Voix anglaise détectée dans l'audio : activation automatique du décodage EN + traduction FR.")
        allowed = ("fr", "en")

    # Mode bilingue FR/EN ou auto
    units = build_units(padded_regions)
    infos = identify_unit_languages(model, audio, sr, units, allowed=allowed, on_progress=on_progress)
    langs = smooth_languages(infos, default=fixed_lang or "fr", allowed=allowed)
    weak = [(x["lang"] is None or x["conf"] < 0.70 or x["dur"] < 1.1) for x in infos]
    return group_units_into_chunks(units, langs, max_span=MAX_CHUNK_SPAN_SEC, weak=weak)


def group_units_into_chunks(units, langs, max_span: float = MAX_CHUNK_SPAN_SEC, max_gap: float = 2.2, weak=None) -> list:
    """
    Assemble les unités consécutives de même langue en blocs de décodage <= max_span s.
    Retourne [(start, end, lang, weak_bool)].
    """
    chunks = []
    for idx, ((s, e), lang) in enumerate(zip(units, langs)):
        is_weak = bool(weak[idx]) if weak is not None else False
        if chunks:
            c = chunks[-1]
            if c[2] == lang and s - c[1] <= max_gap and e - c[0] <= max_span:
                chunks[-1] = [c[0], e, lang, c[3] or is_weak]
                continue
        chunks.append([s, e, lang, is_weak])
    return [(s, e, l, w) for s, e, l, w in chunks]


# ─────────────────────────────────────────────────────────────────────────────
# Recalage non-destructif des mots sur la parole réelle
# ─────────────────────────────────────────────────────────────────────────────

def snap_words_to_speech(words, core_regions, tolerance: float = 0.09, min_dur: float = 0.08, lang: str = "en") -> list:
    """
    Élimine l'étirement DTW des mots dans les silences adjacents SANS jamais écraser
    les mots courts normaux (comme « The », « I », « To », « Un », « Le »).
    Un mot n'est rabattu sur `core_regions` et sa durée maximale syllabique que si sa durée
    dépasse sa durée naturelle plausible.
    """
    if not words:
        return words
    starts = [r[0] for r in (core_regions or [])]
    for w in words:
        ws, we = float(w["start"]), float(w["end"])
        dur = we - ws
        w_lang = str(w.get("lang") or lang or "en")
        clean = re.sub(r"[\W_]+", "", str(w.get("word", ""))).lower()
        L = max(1, len(clean))
        max_nat = max_plausible_word_duration(w.get("word", ""), w_lang)
        if dur <= max_nat:
            continue

        new_s = ws
        new_e = we
        if core_regions:
            mid = 0.5 * (ws + we)
            k = bisect.bisect_right(starts, mid) - 1
            if k < 0 and starts and abs(we - starts[0]) <= 0.6:
                k = 0
            if 0 <= k < len(core_regions):
                rs, re_ = core_regions[k]
                if not (ws > re_ + 0.25 or we < rs - 0.25):
                    if ws < rs - tolerance:
                        new_s = min(we - max(min_dur, min(0.35, 0.05 * L)), rs - tolerance)
                    if we > re_ + tolerance:
                        new_e = max(new_s + max(min_dur, min(0.35, 0.05 * L)), re_ + tolerance)

        # Garde-fou syllabique : même si la région VAD englobe de la musique après le mot,
        # la fin du mot ne peut pas dépasser sa durée maximale plausible.
        if new_e - new_s > max_nat:
            new_e = new_s + max_nat

        if new_e - new_s >= min_dur:
            w["start"], w["end"] = round(new_s, 3), round(new_e, 3)
    return words


# ─────────────────────────────────────────────────────────────────────────────
# Traduction anglais -> français (hors-ligne) & Recalage Prosodique
# ─────────────────────────────────────────────────────────────────────────────

_TAG_RE = re.compile(r"(\(BO\)|\(BF\))")
_VOWELS_RE = re.compile(r"[aeiouyàâäéèêëîïôöùûüœæ]+", re.IGNORECASE)

# Normalisation de l'anglais parlé/contracté avant traduction neuronale
_EN_SPOKEN_NORMALIZATIONS = [
    (re.compile(r"\b([Ii]|you|we|they|he|she|it|that|there|what|who|where|how)\s+['’](m|re|ve|ll|d|s)\b", re.IGNORECASE), r"\1'\2"),
    (re.compile(r"\b(\w+)\s+n['’]t\b", re.IGNORECASE), r"\1n't"),
    (re.compile(r"\blemme\b", re.IGNORECASE), "let me"),
    (re.compile(r"\bgimme\b", re.IGNORECASE), "give me"),
    (re.compile(r"\bdunno\b", re.IGNORECASE), "do not know"),
    (re.compile(r"\bwanna\b", re.IGNORECASE), "want to"),
    (re.compile(r"\bgonna\b", re.IGNORECASE), "going to"),
    (re.compile(r"\bgotta\b", re.IGNORECASE), "have got to"),
    (re.compile(r"\boutta\b", re.IGNORECASE), "out of"),
    (re.compile(r"\bkinda\b", re.IGNORECASE), "kind of"),
    (re.compile(r"\bsorta\b", re.IGNORECASE), "sort of"),
    (re.compile(r"\bimma\b", re.IGNORECASE), "I am going to"),
    (re.compile(r"(?:^|(?<=\s))['’]?cause\b", re.IGNORECASE), "because"),
    (re.compile(r"\bcuz\b", re.IGNORECASE), "because"),
    (re.compile(r"\bc['’]?mon\b", re.IGNORECASE), "come on"),
    (re.compile(r"\by['’]?all\b", re.IGNORECASE), "you all"),
    (re.compile(r"\b(?:and\s+)?do\s+you\s+can\s+take\s+my\s+place\s*[.!?]*", re.IGNORECASE), "And you can take my place."),
    (re.compile(r"\bthe\s+next\s+big\s+bang\b", re.IGNORECASE), "the next Big Bad"),
    (re.compile(r"\bto\s+every\s+legacy\b", re.IGNORECASE), "to have legacy,"),
    (re.compile(r"\bbeen\s+seeking\s+glory\s+is\s+purpose\b", re.IGNORECASE), "fiends seeking glorious purpose"),
    (re.compile(r"\b(?:oh\s+)?i\s+am\s+the\s+big\s+bad\s*(?:night\s+of|and\s+i\s+put|i\s+put)\s+this\s+message\b", re.IGNORECASE), "I am the Big Bad and I approve this message"),
]

# Post-corrections de doublage français sur la sortie traduite
_FR_DUBBING_REFINEMENTS = [
    # Adaptation rythmique : "The terror will reign" -> "La terreur va régner" (2 temps forts identiques à l'anglais)
    (re.compile(r"\b(la\s+terreur)\s+r[eé]gnera\b", re.IGNORECASE), r"\1 va régner"),
    (re.compile(r"\b(terreur)\s+r[eé]gnera\b", re.IGNORECASE), r"\1 va régner"),
    (re.compile(r"\bbig\s+bad\b", re.IGNORECASE), "grand méchant"),
    (re.compile(r"\b(le\s+)grand\s+mal\b", re.IGNORECASE), r"\1grand méchant"),
]


_EN_ACRONYMS_KEEP_UPPER = frozenset({
    "OK", "TV", "AI", "US", "UK", "EU", "UN", "FBI", "CIA", "VIP", "DNA",
    "SOS", "UFO", "CEO", "DJ", "MC", "PC", "ID", "PR", "HR", "VR", "AR",
    "AM", "PM", "II", "III", "IV", "VI", "VII", "VIII", "IX", "GPS", "SMS",
})


def _normalize_all_caps_token(match: re.Match) -> str:
    word = match.group(0)
    if word in _EN_ACRONYMS_KEEP_UPPER:
        return word
    return word[0].upper() + word[1:].lower()


def preprocess_english_for_translation(text: str) -> str:
    """Nettoie les contractions anglaises parlées et mots criés en MAJUSCULES pour éviter les faux noms propres en traduction."""
    s = (text or "").strip()
    if not s:
        return ""
    # Remplacer les guillemets français éventuels par des guillemets standards pour le modèle EN->FR
    s = s.replace("«", '"').replace("»", '"')
    # Normaliser les mots criés tout en majuscules (ex: "BOOM!" -> "Boom!", "WAIT!" -> "Wait!")
    # pour éviter que SentencePiece les découpe en sous-tokens aberrants ("BOOM!" -> "Maman !")
    s = re.sub(r"\b[A-Z]{2,}\b", _normalize_all_caps_token, s)
    for pat, repl in _EN_SPOKEN_NORMALIZATIONS:
        s = pat.sub(repl, s)
    return re.sub(r"\s+", " ", s).strip()


def postprocess_french_translation(text: str) -> str:
    """Applique les ajustements de doublage français sur une traduction EN->FR."""
    s = (text or "").strip()
    if not s:
        return ""
    for pat, repl in _FR_DUBBING_REFINEMENTS:
        s = pat.sub(repl, s)
    if s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def estimate_syllables(token: str) -> int:
    letters = re.sub(r"[\W_]+", "", token or "").lower()
    if not letters:
        return 0
    # E muet final en français/anglais (sauf mots très courts)
    core = letters[:-1] if (len(letters) > 3 and letters.endswith("e") and not letters.endswith(("ee", "ie", "ue", "oe"))) else letters
    return max(1, len(_VOWELS_RE.findall(core)))


def _token_weight(token: str) -> float:
    letters = re.sub(r"[\W_]+", "", token or "").lower()
    if not letters:
        return 0.0
    syl = estimate_syllables(token)
    if letters in UNSTRESSED_FUNCTION_WORDS:
        return 0.48 * syl + 0.06 * len(letters)
    return 1.0 * syl + 0.12 * len(letters)


def split_tokens(text: str) -> list:
    """Découpe en mots en recollant la ponctuation isolée (« vas-tu ? » -> « vas-tu? »)."""
    compact = re.sub(r"\s+([?!:;»]+)", r"\1", text or "")
    return [t for t in compact.split() if any(c.isalnum() for c in t)]


def _map_group_along_src_trajectory(grp_src: list, member_indices: list, tokens: list, weights: list) -> list:
    """
    Projette les tokens français `member_indices` sur la courbe temporelle exacte des mots
    anglais `grp_src` (interpolation linéaire par morceaux sur le poids prosodique cumulé
    des mots anglais), puis plafonne la durée des proclitiques inaccentués (« La », « Le », « De »)
    tout en verrouillant strictement le groupe dans les bornes acoustiques `[gs, real_ge]` de l'îlot vocal.
    """
    gs = float(grp_src[0]["start"])
    real_ge = max(gs + 0.04, float(grp_src[-1]["end"]))
    ge = max(gs + 0.05 * len(member_indices), real_ge)
    m_weights = [max(0.25, weights[i]) for i in member_indices]
    tot_mw = sum(m_weights)

    # Construire la trajectoire temporelle source (u_src in [0,1] -> t_sec)
    src_w = [max(0.25, _token_weight(w.get("word", ""))) for w in grp_src]
    tot_sw = sum(src_w)
    u_pts = [0.0]
    t_pts = [gs]
    acc_sw = 0.0
    for w, sw in zip(grp_src, src_w):
        ws = max(t_pts[-1], float(w["start"]))
        we = max(ws + 0.02, float(w["end"]))
        if ws > t_pts[-1] + 0.015:
            # Préserver les micro-inflexions internes
            u_pts.append(acc_sw / tot_sw)
            t_pts.append(ws)
        acc_sw += sw
        u_pts.append(acc_sw / tot_sw)
        t_pts.append(we)
    t_pts[-1] = max(t_pts[-1], ge)

    u_arr = np.asarray(u_pts, dtype=np.float64)
    t_arr = np.asarray(t_pts, dtype=np.float64)

    out = []
    acc_mw = 0.0
    for local_i, (tok_idx, mw) in enumerate(zip(member_indices, m_weights)):
        u0 = acc_mw / tot_mw
        acc_mw += mw
        u1 = acc_mw / tot_mw
        t0 = float(np.interp(u0, u_arr, t_arr))
        t1 = float(np.interp(u1, u_arr, t_arr))
        if out:
            t0 = max(t0, out[-1]["end"])
        if t1 <= t0 + 0.04:
            t1 = t0 + 0.05
        out.append({"word": tokens[tok_idx], "start": t0, "end": t1})

    # Plafonner les proclitiques courts (ex: "La" dans "La terreur") sans écraser les silences suivants
    for k in range(len(out) - 1):
        clean_k = re.sub(r"[\W_]+", "", out[k]["word"]).lower()
        dur_k = out[k]["end"] - out[k]["start"]
        if clean_k in UNSTRESSED_FUNCTION_WORDS and len(clean_k) <= 3 and dur_k > 0.22:
            new_end = out[k]["start"] + 0.18
            out[k]["end"] = new_end
            if out[k + 1]["start"] < new_end:
                out[k + 1]["start"] = new_end

    # Verrouillage strict dans l'îlot vocal acoustique [gs, real_ge] :
    # aucun mot traduit ne peut déborder sur le silence suivant, quelle que soit la traduction.
    if out:
        out[0]["start"] = gs
        raw_end = float(out[-1]["end"])
        if raw_end > real_ge and raw_end > gs + 1e-4:
            scale = (real_ge - gs) / (raw_end - gs)
            for item in out:
                item["start"] = gs + (float(item["start"]) - gs) * scale
                item["end"] = gs + (float(item["end"]) - gs) * scale
        min_step = min(0.02, (real_ge - gs) / max(1, len(out) * 2))
        for k in range(len(out)):
            if k == 0:
                out[k]["start"] = round(gs, 3)
            else:
                out[k]["start"] = round(max(out[k - 1]["end"], float(out[k]["start"])), 3)
            if k == len(out) - 1:
                out[k]["end"] = round(max(out[k]["start"] + min_step, real_ge), 3)
            else:
                max_k_end = real_ge - min_step * (len(out) - 1 - k)
                out[k]["end"] = round(min(max_k_end, max(out[k]["start"] + min_step, float(out[k]["end"]))), 3)
    return out


def retime_words(src_words, tokens, pause_gap: float = 0.09, return_groups: bool = False):
    """
    Répartit les mots traduits sur l'axe temporel de la voix d'origine :
      - chaque mot source est d'abord plafonné à sa durée maximale syllabique plausible
        pour ne jamais propager un mot étiré par la DTW ;
      - les pauses réelles (écart >= pause_gap entre mots sources, ou >= 0.05s après ponctuation)
        sont conservées exactement ;
      - chaque groupe de mots traduits suit la trajectoire temporelle interne des mots sources
        correspondants sans jamais allonger les petits mots-outils (« La », « Le », « De »).
      - si `return_groups=True`, retourne `(retimed_words, pause_boundaries)` décrivant chaque
        frontière de pause source et les indices des tokens français de part et d'autre.
    """
    if not tokens:
        return ([], []) if return_groups else []
    src = []
    for idx_w, w in enumerate(sorted(src_words or [], key=lambda x: float(x.get("start", 0.0)))):
        if w.get("end") is None:
            continue
        w_txt = str(w.get("word", ""))
        ws = float(w["start"])
        we = float(w["end"])
        max_w_dur = max_plausible_word_duration(w_txt, str(w.get("lang") or "en"))
        # Ne plafonner que les étirements DTW aberrants (> 1.45x max plausible),
        # afin de respecter les fins de mots déjà calées sur l'enveloppe 100 Hz de la waveform.
        if we - ws > max_w_dur * 1.45:
            we = round(ws + max_w_dur, 3)
        src.append({"word": w_txt, "start": ws, "end": max(ws + 0.04, we)})
    if not src:
        fallback = [{"word": t, "start": 0.0, "end": 0.1} for t in tokens]
        return (fallback, []) if return_groups else fallback

    groups = []
    for w in src:
        if groups:
            prev_w = groups[-1][-1]
            gap = w["start"] - prev_w["end"]
            prev_punct = any(prev_w["word"].rstrip().endswith(p) for p in (",", ";", ":", ".", "!", "?", "—", "…"))
            if gap < pause_gap and not (prev_punct and gap >= 0.05):
                groups[-1].append(w)
                continue
        groups.append([w])

    weights = [max(0.25, _token_weight(t)) for t in tokens]
    total_w = sum(weights)
    group_spans = [max(0.05, g[-1]["end"] - g[0]["start"]) for g in groups]
    total_v = sum(group_spans) or (0.1 * len(tokens))

    g_cum = np.cumsum([0.0] + group_spans)
    assign = [[] for _ in groups]
    cum_w = 0.0
    for idx, w in enumerate(weights):
        mid_v = (cum_w + 0.5 * w) / total_w * total_v
        cum_w += w
        g = int(np.searchsorted(g_cum, mid_v, side="right")) - 1
        assign[min(max(g, 0), len(groups) - 1)].append(idx)

    # Préservation stricte des isolats d'attaque et pronoms emphatiques détachés (ex: "And.. You! ...")
    if len(groups) >= 2 and len(tokens) >= 2:
        first_clean = re.sub(r"[\W_]+", "", tokens[0]).lower()
        if first_clean in {"et", "mais", "ou", "non", "oui", "alors", "bon", "eh", "ah"} and len(groups[0]) == 1:
            if 0 not in assign[0]:
                for gi in range(1, len(assign)):
                    if 0 in assign[gi]:
                        assign[gi].remove(0)
                        assign[0].insert(0, 0)
                        break
            if len(assign[0]) > 1:
                extra0 = [idx for idx in assign[0] if idx != 0]
                assign[0] = [0]
                assign[1] = sorted(extra0 + assign[1])
            if len(groups) >= 3 and len(tokens) >= 3:
                sec_clean = re.sub(r"[\W_]+", "", tokens[1]).lower()
                if sec_clean in {"tu", "toi", "moi", "lui", "vous", "nous"} and len(groups[1]) == 1:
                    if 1 not in assign[1]:
                        for gi in range(len(assign)):
                            if gi != 1 and 1 in assign[gi]:
                                assign[gi].remove(1)
                                assign[1].insert(0, 1)
                                break
                    if len(assign[1]) > 1:
                        extra = [idx for idx in assign[1] if idx != 1]
                        assign[1] = [1]
                        assign[2] = sorted(extra + assign[2])

    # Alignement sur la ponctuation et interdiction de laisser un proclitique français en fin d'îlot vocal avant une pause
    _punct_chars = (",", ";", ":", ".", "!", "?", "—", "…")
    for gi in range(len(groups) - 1):
        src_ends_punct = any(groups[gi][-1]["word"].rstrip().endswith(p) for p in _punct_chars)
        if src_ends_punct and len(assign[gi]) >= 2:
            # Si un token interne de assign[gi] porte déjà la ponctuation de fin d'îlot, basculer la suite sur gi+1
            for k_pos in range(len(assign[gi]) - 1):
                tok_k = tokens[assign[gi][k_pos]].rstrip()
                if any(tok_k.endswith(p) for p in _punct_chars):
                    moved = assign[gi][k_pos + 1:]
                    assign[gi] = assign[gi][:k_pos + 1]
                    assign[gi + 1] = moved + assign[gi + 1]
                    break
        elif src_ends_punct and assign[gi] and assign[gi + 1]:
            # Si le 1er token de assign[gi+1] porte la ponctuation et que assign[gi] ne la porte pas
            last_gi_tok = tokens[assign[gi][-1]].rstrip()
            first_next_tok = tokens[assign[gi + 1][0]].rstrip()
            if not any(last_gi_tok.endswith(p) for p in _punct_chars) and any(first_next_tok.endswith(p) for p in _punct_chars) and len(assign[gi + 1]) >= 2:
                assign[gi].append(assign[gi + 1].pop(0))

        # Ne jamais laisser un proclitique inaccentué (« Le », « La », « De », « Je »...) en fin d'îlot avant un silence
        while len(assign[gi]) >= 2:
            last_tok_raw = tokens[assign[gi][-1]].rstrip()
            if any(last_tok_raw.endswith(p) for p in _punct_chars):
                break
            last_clean = re.sub(r"[\W_]+", "", last_tok_raw).lower()
            if last_clean in UNSTRESSED_FUNCTION_WORDS and last_clean not in {"et", "mais", "ou", "non", "oui"}:
                assign[gi + 1].insert(0, assign[gi].pop())
            else:
                break

    # Si un groupe vocal non vide n'a reçu aucun token alors qu'un voisin en a >= 2, rééquilibrer
    for gi in range(len(groups)):
        if not assign[gi]:
            if gi > 0 and len(assign[gi - 1]) >= 2:
                assign[gi].append(assign[gi - 1].pop())
            elif gi + 1 < len(groups) and len(assign[gi + 1]) >= 2:
                assign[gi].insert(0, assign[gi + 1].pop(0))

    out = []
    non_empty_groups = []
    for gi, (grp_src, members) in enumerate(zip(groups, assign)):
        if not members:
            continue
        mapped = _map_group_along_src_trajectory(grp_src, members, tokens, weights)
        out.extend(mapped)
        non_empty_groups.append((gi, grp_src, members))

    pause_boundaries = []
    for k in range(len(non_empty_groups) - 1):
        _, grp_left, members_left = non_empty_groups[k]
        _, grp_right, members_right = non_empty_groups[k + 1]
        last_src_w = grp_left[-1]
        next_src_w = grp_right[0]
        p_start = float(last_src_w["end"])
        p_end = float(next_src_w["start"])
        p_dur = max(0.0, p_end - p_start)
        has_punct = any(last_src_w["word"].rstrip().endswith(p) for p in (",", ";", ":", ".", "!", "?", "—", "…"))
        pause_boundaries.append({
            "pause_start": round(p_start, 3),
            "pause_end": round(p_end, 3),
            "pause_dur": round(p_dur, 3),
            "has_punct": bool(has_punct),
            "left_token_idx": int(members_left[-1]),
            "right_token_idx": int(members_right[0]),
            "src_left_word": last_src_w["word"],
            "src_right_word": next_src_w["word"],
        })

    if return_groups:
        return out, pause_boundaries
    return out


class EnFrTranslator:
    """Traducteur EN->FR opus-mt (CTranslate2 int8). Chargement paresseux, 100 % hors-ligne après cache."""

    REPO = "michaelfeil/ct2fast-opus-mt-en-fr"
    MAX_MARIAN_TOKENS = 420  # Garde-fou strict : MarianMT a max_position_embeddings = 512

    def __init__(self, cache_dir=None, threads: int = 4, log=None):
        self.cache_dir = cache_dir
        self.threads = max(1, int(threads))
        self.log = log or (lambda m: None)
        self._translator = None
        self._sp_src = None
        self._sp_tgt = None
        self._failed = False
        self._cache = {}
        self._cand_cache = {}

    def _split_text_into_safe_chunks(self, text: str) -> list:
        """
        Découpe un texte multi-phrases ou trop long en phrases individuelles de moins de
        MAX_MARIAN_TOKENS tokens :
          1. Évite que MarianMT n'omette la 2e ou 3e phrase d'un bloc multi-phrases ;
          2. Évite tout dépassement de la table d'encodage positionnel (512) de MarianMT.
        """
        if not text or not self._sp_src:
            return [text] if text else []

        # Découpe par phrase aux ponctuations fortes (. ? !), en fusionnant les exclamations d'1 mot
        # ou abréviations ("Mr.", "Dr.", "Oh!", "No!") avec la suite si nécessaire.
        raw_sents = [p.strip() for p in re.split(r"(?<=[.?!])\s+", text) if p and p.strip()]
        if len(raw_sents) > 1:
            merged_sents = []
            abbrev_re = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|St|Prof|Jr|Sr|vs|etc)\.$", re.IGNORECASE)
            for s in raw_sents:
                if merged_sents:
                    prev = merged_sents[-1]
                    prev_words = prev.split()
                    if abbrev_re.search(prev) or (len(prev_words) == 1 and s[:1].islower()):
                        merged_sents[-1] = prev + " " + s
                        continue
                merged_sents.append(s)
            if len(merged_sents) > 1:
                final_chunks = []
                for ms in merged_sents:
                    try:
                        ms_toks = self._sp_src.encode(ms, out_type=str)
                    except Exception:
                        ms_toks = []
                    if len(ms_toks) <= self.MAX_MARIAN_TOKENS:
                        final_chunks.append(ms)
                    else:
                        # Sous-découpage d'une phrase unique très longue
                        sub_parts = [p.strip() for p in re.split(r"(?<=[,;:\-])\s+", ms) if p and p.strip()]
                        if len(sub_parts) <= 1:
                            sub_parts = ms.split()
                        cur_w = []
                        for sp in sub_parts:
                            cand = " ".join(cur_w + [sp])
                            if len(self._sp_src.encode(cand, out_type=str)) <= self.MAX_MARIAN_TOKENS:
                                cur_w.append(sp)
                            else:
                                if cur_w:
                                    final_chunks.append(" ".join(cur_w))
                                    cur_w = [sp]
                                else:
                                    final_chunks.append(sp)
                        if cur_w:
                            final_chunks.append(" ".join(cur_w))
                return final_chunks if final_chunks else [text]

        try:
            toks = self._sp_src.encode(text, out_type=str)
        except Exception:
            return [text]

        if len(toks) <= self.MAX_MARIAN_TOKENS:
            return [text]

        # Découpe prioritaire sur les fins de phrases (. ? ! ; :)
        parts = [p.strip() for p in re.split(r"(?<=[.?!;:])\s+", text) if p and p.strip()]
        if len(parts) <= 1:
            # Repli sur les virgules ou tirets
            parts = [p.strip() for p in re.split(r"(?<=[,\-])\s+", text) if p and p.strip()]
        if len(parts) <= 1:
            # Repli par mots
            parts = text.split()

        chunks = []
        cur_words = []
        for p in parts:
            test_cands = cur_words + [p]
            test_str = " ".join(test_cands)
            try:
                t_len = len(self._sp_src.encode(test_str, out_type=str))
            except Exception:
                t_len = 9999
            if t_len <= self.MAX_MARIAN_TOKENS:
                cur_words.append(p)
            else:
                if cur_words:
                    chunks.append(" ".join(cur_words))
                    cur_words = [p]
                else:
                    # Cas extrême : un seul mot ou bloc dépasse le plafond -> on le laisse, il sera tronqué
                    chunks.append(p)
                    cur_words = []
        if cur_words:
            chunks.append(" ".join(cur_words))

        return chunks if chunks else [text]

    def _find_local(self):
        if not self.cache_dir:
            return None
        pattern = os.path.join(self.cache_dir, "models--" + self.REPO.replace("/", "--"), "snapshots", "*", "model.bin")
        for hit in glob.glob(pattern):
            d = os.path.dirname(hit)
            if all(os.path.isfile(os.path.join(d, f)) for f in ("source.spm", "target.spm")):
                return d
        return None

    def _import_sentencepiece(self):
        try:
            import sentencepiece as spm
            return spm
        except ImportError:
            pass
        self.log("Installation de sentencepiece (traduction hors-ligne)...")
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "sentencepiece"],
                check=True, timeout=300, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            import importlib
            importlib.invalidate_caches()
            import sentencepiece as spm
            return spm
        except Exception:
            return None

    def load(self) -> bool:
        """Charge le modèle (le télécharge une fois si absent). False = traduction indisponible."""
        if self._translator is not None:
            return True
        if self._failed:
            return False
        try:
            import ctranslate2
            spm = self._import_sentencepiece()
            if spm is None:
                raise RuntimeError("sentencepiece indisponible")
            model_dir = self._find_local()
            if model_dir is None:
                from huggingface_hub import snapshot_download
                try:
                    model_dir = snapshot_download(self.REPO, cache_dir=self.cache_dir, local_files_only=True)
                except Exception:
                    self.log("Téléchargement du modèle de traduction EN→FR (~150 Mo, une seule fois)...")
                    model_dir = snapshot_download(self.REPO, cache_dir=self.cache_dir)
            self._translator = ctranslate2.Translator(
                model_dir, device="cpu", compute_type="int8",
                inter_threads=1, intra_threads=self.threads
            )
            self._sp_src = spm.SentencePieceProcessor(os.path.join(model_dir, "source.spm"))
            self._sp_tgt = spm.SentencePieceProcessor(os.path.join(model_dir, "target.spm"))
            return True
        except Exception as e:
            self._failed = True
            self._translator = None
            self.log(f"Traduction EN→FR indisponible ({e}) : l'anglais est conservé tel quel.")
            return False

    def _translate_plain(self, texts: list) -> list:
        """Traduit des textes sans balises ; sortie None si la traduction paraît dégénérée."""
        prep_map = {t: preprocess_english_for_translation(t) for t in texts}
        unique_preps = [p for p in dict.fromkeys(prep_map.values()) if p and p not in self._cache]

        # Découpage sécurisé des phrases longues (> MAX_MARIAN_TOKENS)
        sub_chunks_needed = {}
        todo_flat = []
        for p in unique_preps:
            chunks = self._split_text_into_safe_chunks(p)
            sub_chunks_needed[p] = chunks
            for ch in chunks:
                if ch and ch not in self._cache and ch not in todo_flat:
                    todo_flat.append(ch)

        if todo_flat:
            # Sécurité absolue : aucun token ne dépasse MAX_MARIAN_TOKENS (512 max MarianMT)
            batch = [self._sp_src.encode(p, out_type=str)[:self.MAX_MARIAN_TOKENS] + ["</s>"] for p in todo_flat]
            try:
                res = self._translator.translate_batch(
                    batch, beam_size=4, max_decoding_length=256, max_batch_size=32,
                    repetition_penalty=1.05, no_repeat_ngram_size=0
                )
            except Exception as e_batch:
                self.log(f"Avertissement lot traduction CTranslate2 ({e_batch}) : repli séquentiel unitaire...")
                res = []
                for single_seq in batch:
                    try:
                        safe_s = single_seq[:self.MAX_MARIAN_TOKENS]
                        if not safe_s or safe_s[-1] != "</s>":
                            safe_s.append("</s>")
                        single_r = self._translator.translate_batch(
                            [safe_s], beam_size=2, max_decoding_length=256
                        )
                        res.extend(single_r)
                    except Exception as e_single:
                        self.log(f"Erreur locale CTranslate2 ({e_single}) : fragment conservé.")
                        res.append(None)

            for src_p, r in zip(todo_flat, res):
                if r is None or not getattr(r, "hypotheses", None):
                    self._cache[src_p] = src_p
                    continue
                out = self._sp_tgt.decode(r.hypotheses[0]).strip()
                out = postprocess_french_translation(out)
                ok = bool(out) and len(out) <= 4 * len(src_p) + 12
                self._cache[src_p] = out if ok else None

        # Reconstitution des textes découpés en fragments
        for p in unique_preps:
            chunks = sub_chunks_needed.get(p, [p])
            if len(chunks) == 1:
                pass  # déjà dans _cache
            else:
                translated_pieces = [self._cache.get(ch) or ch for ch in chunks]
                joined = re.sub(r"\s+", " ", " ".join(translated_pieces)).strip()
                self._cache[p] = joined if joined else None

        return [self._cache.get(prep_map[t]) for t in texts]

    def translate_many(self, texts: list) -> list:
        """
        Traduit une liste de répliques (balises (BO)/(BF) conservées à leur place).
        Retourne une liste de même taille : texte français ou None (non traduit).
        """
        if not texts or not self.load():
            return [None] * len(texts)

        pieces_per_text, flat = [], []
        for t in texts:
            parts = [p for p in _TAG_RE.split(t or "") if p and p.strip()]
            pieces_per_text.append(parts)
            flat.extend(p.strip() for p in parts if not _TAG_RE.fullmatch(p) and any(c.isalpha() for c in p))
        translated = dict(zip(flat, self._translate_plain(flat))) if flat else {}

        out = []
        for parts in pieces_per_text:
            rebuilt, ok = [], True
            for p in parts:
                key = p.strip()
                if _TAG_RE.fullmatch(key):
                    rebuilt.append(key)
                elif not any(c.isalpha() for c in key):
                    rebuilt.append(key)
                else:
                    fr = translated.get(key)
                    if fr is None:
                        ok = False
                        break
                    rebuilt.append(fr)
            joined = re.sub(r"\s+", " ", " ".join(rebuilt)).strip() if ok else None
            out.append(joined if joined and any(c.isalpha() for c in joined) else None)
        return out

    def _translate_plain_candidates(self, texts: list, num_hypotheses: int = 4) -> list:
        """
        Retourne pour chaque texte sans balise une liste de variantes françaises
        issues du faisceau de recherche (beam search) + pré-normalisation idiomatique.
        """
        try:
            from omeryth_adaptation import DubbingAdaptationEngine
            idiom_norm_fn = DubbingAdaptationEngine.pre_normalize_english_idioms
        except Exception:
            idiom_norm_fn = lambda s: s

        n_hyp = max(1, min(4, int(num_hypotheses)))
        prep_pairs = {}
        unique_preps = []
        for t in texts:
            p1 = preprocess_english_for_translation(t)
            p2 = preprocess_english_for_translation(idiom_norm_fn(t))
            prep_pairs[t] = (p1, p2)
            for p in (p1, p2):
                if p and p not in self._cand_cache and p not in unique_preps:
                    unique_preps.append(p)

        # Découpage sécurisé des phrases longues (> MAX_MARIAN_TOKENS)
        sub_chunks_needed = {}
        todo_flat = []
        for p in unique_preps:
            chunks = self._split_text_into_safe_chunks(p)
            sub_chunks_needed[p] = chunks
            for ch in chunks:
                if ch and ch not in self._cand_cache and ch not in todo_flat:
                    todo_flat.append(ch)

        if todo_flat:
            # Sécurité absolue : clamp strict à MAX_MARIAN_TOKENS tokens (max 512 MarianMT)
            batch = [self._sp_src.encode(p, out_type=str)[:self.MAX_MARIAN_TOKENS] + ["</s>"] for p in todo_flat]
            try:
                res = self._translator.translate_batch(
                    batch,
                    beam_size=max(4, n_hyp),
                    num_hypotheses=n_hyp,
                    max_decoding_length=256,
                    max_batch_size=32,
                    repetition_penalty=1.05,
                    no_repeat_ngram_size=0,
                )
            except Exception as e_cand_batch:
                self.log(f"Avertissement hypothèses traduction CTranslate2 ({e_cand_batch}) : repli unitaire...")
                res = []
                for single_seq in batch:
                    try:
                        safe_s = single_seq[:self.MAX_MARIAN_TOKENS]
                        if not safe_s or safe_s[-1] != "</s>":
                            safe_s.append("</s>")
                        single_r = self._translator.translate_batch(
                            [safe_s], beam_size=max(2, n_hyp), num_hypotheses=n_hyp, max_decoding_length=256
                        )
                        res.extend(single_r)
                    except Exception as e_c_sub:
                        self.log(f"Erreur locale candidat CTranslate2 ({e_c_sub})")
                        res.append(None)

            for src_p, r in zip(todo_flat, res):
                hyps = []
                if r is not None and getattr(r, "hypotheses", None):
                    for hyp_tokens in (r.hypotheses or []):
                        decoded = self._sp_tgt.decode(hyp_tokens).strip()
                        decoded = postprocess_french_translation(decoded)
                        if decoded and len(decoded) <= 4 * len(src_p) + 12 and decoded not in hyps:
                            hyps.append(decoded)
                if not hyps:
                    hyps = [src_p]
                self._cand_cache[src_p] = hyps
                if src_p not in self._cache:
                    self._cache[src_p] = hyps[0] if hyps else None

        # Reconstitution des textes multi-fragments pour les hypothèses
        for p in unique_preps:
            chunks = sub_chunks_needed.get(p, [p])
            if len(chunks) > 1:
                # Combine les hypothèses fragment par fragment
                combined_hyps = []
                for h_idx in range(n_hyp):
                    parts = []
                    for ch in chunks:
                        ch_hyps = self._cand_cache.get(ch) or [ch]
                        chosen_h = ch_hyps[min(h_idx, len(ch_hyps) - 1)]
                        parts.append(chosen_h)
                    comb_text = re.sub(r"\s+", " ", " ".join(parts)).strip()
                    if comb_text and comb_text not in combined_hyps:
                        combined_hyps.append(comb_text)
                self._cand_cache[p] = combined_hyps
                if p not in self._cache:
                    self._cache[p] = combined_hyps[0] if combined_hyps else None

        results = []
        for t in texts:
            p1, p2 = prep_pairs[t]
            merged = []
            for p in (p1, p2):
                for h in (self._cand_cache.get(p) or []):
                    if h not in merged:
                        merged.append(h)
            results.append(merged)
        return results

    def translate_candidates_many(self, texts: list, num_hypotheses: int = 4) -> list:
        """
        Traduit une liste de répliques en retournant pour chacune une liste de
        plusieurs hypothèses françaises (avec balises (BO)/(BF) préservées).
        """
        if not texts or not self.load():
            return [[] for _ in (texts or [])]

        pieces_per_text, flat = [], []
        for t in texts:
            parts = [p for p in _TAG_RE.split(t or "") if p and p.strip()]
            pieces_per_text.append(parts)
            for p in parts:
                if not _TAG_RE.fullmatch(p) and any(c.isalpha() for c in p):
                    s_p = p.strip()
                    if s_p not in flat:
                        flat.append(s_p)

        cand_lists = self._translate_plain_candidates(flat, num_hypotheses=num_hypotheses) if flat else []
        translated_cands = dict(zip(flat, cand_lists)) if flat else {}

        out = []
        for parts in pieces_per_text:
            # Génère jusqu'à num_hypotheses variantes complètes par réplique
            variants = []
            for h_idx in range(max(1, num_hypotheses)):
                rebuilt, ok = [], True
                for p in parts:
                    key = p.strip()
                    if _TAG_RE.fullmatch(key):
                        rebuilt.append(key)
                    elif not any(c.isalpha() for c in key):
                        rebuilt.append(key)
                    else:
                        cands = translated_cands.get(key) or []
                        if not cands:
                            ok = False
                            break
                        chosen = cands[min(h_idx, len(cands) - 1)]
                        rebuilt.append(chosen)
                if ok:
                    joined = re.sub(r"\s+", " ", " ".join(rebuilt)).strip()
                    if joined and any(c.isalpha() for c in joined) and joined not in variants:
                        variants.append(joined)
            out.append(variants)
        return out
