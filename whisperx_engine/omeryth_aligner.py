"""
================================================================================
OmeRyth — Aligneur Phonétique Forcé Wav2Vec2 CTC (Pur PyTorch + Transformers)
================================================================================
Aligne les mots transcrits (Whisper ou Gladia) au cadre audio réel (~20 ms par
trame acoustique) grâce à des modèles CTC Wav2Vec2 entraînés par langue :
- Français : `facebook/wav2vec2-base-10k-voxpopuli-ft-fr` (~378 Mo, léger) avec
  repli hors-ligne éventuel sur `jonatasgrosman/wav2vec2-large-xlsr-53-french`
- Anglais  : `facebook/wav2vec2-base-960h` (~378 Mo)

Injecte un stub léger `torchaudio` avant d'importer `transformers` afin d'éviter
le crash Windows C++ `OSError: [WinError 127]` sur `libtorchaudio.pyd`.
En cas d'indisponibilité réseau/cache ou d'échec sur une tranche, les timings
initiaux sont intégralement conservés sans jamais bloquer la transcription.
================================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
import difflib
import os
import re
import sys
import types
import unicodedata
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import torch


DEFAULT_CTC_MODELS: Dict[str, List[str]] = {
    "fr": [
        "facebook/wav2vec2-base-10k-voxpopuli-ft-fr",
        "jonatasgrosman/wav2vec2-large-xlsr-53-french",
    ],
    "en": [
        "facebook/wav2vec2-base-960h",
    ],
}

_ALIGNER_CACHE: Dict[Tuple[str, str], dict] = {}


def _ensure_torchaudio_stub_for_transformers():
    """Évite WinError 127 sur Windows lorsque transformers inspecte torchaudio."""
    if "torchaudio" in sys.modules:
        return
    try:
        import torchaudio  # noqa: F401
    except Exception:
        mod = types.ModuleType("torchaudio")
        mod.__version__ = "2.8.0"
        mod.__spec__ = types.SimpleNamespace(name="torchaudio", loader=None, origin="stub")
        sys.modules["torchaudio"] = mod


@dataclass
class Point:
    token_index: int
    time_index: int
    score: float
    emitted: bool = True


@dataclass
class Segment:
    label: str
    start: int
    end: int
    score: float

    @property
    def length(self) -> int:
        return max(1, self.end - self.start)


def get_trellis(emission: torch.Tensor, tokens: List[int], blank_id: int = 0) -> torch.Tensor:
    """Construit la matrice de programmation dynamique CTC (T+1 x J+1)."""
    num_frame = int(emission.size(0))
    num_tokens = len(tokens)

    trellis = torch.empty((num_frame + 1, num_tokens + 1), dtype=torch.float32)
    trellis[0, 0] = 0.0
    if num_frame > 0:
        trellis[1:, 0] = torch.cumsum(emission[:, blank_id], 0)
    trellis[0, 1:] = -float("inf")

    tokens_t = torch.as_tensor(tokens, dtype=torch.long)
    for t in range(num_frame):
        stay_emit = torch.maximum(emission[t, blank_id], emission[t, tokens_t])
        trellis[t + 1, 1:] = torch.maximum(
            trellis[t, 1:] + stay_emit,
            trellis[t, :-1] + emission[t, tokens_t],
        )
    return trellis


def backtrack(
    trellis: torch.Tensor,
    emission: torch.Tensor,
    tokens: List[int],
    blank_id: int = 0,
) -> Optional[List[Point]]:
    """Retrace le chemin CTC optimal (Viterbi) sur la matrice trellis."""
    j = int(trellis.size(1)) - 1
    if j <= 0 or trellis.size(0) <= 1:
        return None
    t_start = int(trellis.size(0)) - 1
    if t_start <= 0 or torch.isinf(trellis[t_start, j]):
        return None

    path: List[Point] = []
    for t in range(t_start, 0, -1):
        stay_tok = tokens[j - 1] if emission[t - 1, tokens[j - 1]] > emission[t - 1, blank_id] else blank_id
        stayed = trellis[t - 1, j] + emission[t - 1, stay_tok]
        changed = trellis[t - 1, j - 1] + emission[t - 1, tokens[j - 1]]
        is_change = bool(changed > stayed)
        tok_id = tokens[j - 1] if is_change else stay_tok
        emitted = bool(is_change or stay_tok != blank_id)
        prob = float(emission[t - 1, tok_id].exp().item())
        path.append(Point(j - 1, t - 1, prob, emitted=emitted))

        if is_change:
            j -= 1
            if j == 0:
                break
    else:
        return None

    return path[::-1]


def merge_repeats(path: List[Point], transcript_chars: List[str]) -> List[Segment]:
    """Regroupe les trames consécutives affectées au même caractère cible."""
    i1, i2 = 0, 0
    segments: List[Segment] = []
    n_p = len(path)
    while i1 < n_p:
        while i2 < n_p and path[i1].token_index == path[i2].token_index:
            i2 += 1
        emitted_pts = [path[k] for k in range(i1, i2) if path[k].emitted]
        if not emitted_pts:
            emitted_pts = path[i1:i2]
        score = sum(p.score for p in emitted_pts) / max(1, len(emitted_pts))
        segments.append(
            Segment(
                label=transcript_chars[path[i1].token_index],
                start=emitted_pts[0].time_index,
                end=emitted_pts[-1].time_index + 1,
                score=score,
            )
        )
        i1 = i2
    return segments


def _strip_accents(char: str) -> str:
    decomposed = unicodedata.normalize("NFKD", char)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _normalize_word_for_vocab(word_text: str, vocab: Dict[str, int], lang: str = "fr") -> List[str]:
    """Convertit un mot en séquence de symboles alignables sur `vocab` (en minuscule)."""
    raw = (word_text or "").strip()
    if not raw or raw.upper() in ("(BO)", "(BF)"):
        return []
    raw = raw.replace("’", "'")
    out: List[str] = []
    for ch in raw.lower():
        if ch in (" ", "\t", "\n"):
            continue
        if ch in (".", ",", "!", "?", ";", ":", "…", "«", "»", "\"", "(", ")", "[", "]", "—", "–", "*"):
            continue
        if ch in vocab:
            out.append(ch)
            continue
        if ch in ("œ", "æ"):
            exp = "oe" if ch == "œ" else "ae"
            for ec in exp:
                if ec in vocab or ec.isalnum():
                    out.append(ec)
            continue
        if ch == "-":
            if "|" in vocab:
                out.append("|")
            continue
        stripped = _strip_accents(ch)
        if stripped and stripped in vocab:
            out.append(stripped)
        elif ch.isalnum():
            # Chiffre ou caractère rare -> sera mappé vers wildcard
            out.append(ch)
    return out


_REDUPLICATED_WORDS = frozenset({
    "papa", "maman", "mama", "bebe", "meme", "pepe", "tonton", "tata",
    "bonbon", "dodo", "coucou", "bobo", "coco", "toto", "gaga", "nana",
    "loulou", "toutou", "chouchou", "blabla", "froufrou", "dada", "baba",
    "haha", "hehe", "hihi", "hoho", "sos", "lol", "pipi", "caca", "fifi",
    "zizi", "lili", "kiki", "mimi", "bibi", "nono", "popo", "yoyo", "sisi",
    "tintin", "cancan", "fanfan", "pampam", "boumboum", "tictac", "flipflop",
    "bonbons", "papas", "mamans", "bebes", "tontons", "tatas", "dodos",
})


def _clean_alpha_deelongated(word_text: str) -> str:
    s = _strip_accents((word_text or "").lower())
    s = re.sub(r"[^a-z]+", "", s)
    return re.sub(r"([a-z])\1{2,}", r"\1", s)


def _deelongate_display_word(word_text: str) -> str:
    raw = (word_text or "").strip()
    if not raw:
        return raw
    return re.sub(r"([a-zA-Zà-ÿÀ-Ý])\1{2,}", r"\1", raw)


def _phonetic_key(word_text: str, lang: str = "fr") -> str:
    s = _clean_alpha_deelongated(word_text)
    if not s:
        return ""
    # Réduire les consonnes/voyelles doublées (mm -> m, ss -> s, ll -> l)
    s = re.sub(r"([a-z])\1+", r"\1", s)
    if lang.startswith("fr"):
        s = s.replace("eau", "o").replace("au", "o")
        s = s.replace("ph", "f").replace("qu", "k")
        s = re.sub(r"c(?=[aou])", "k", s)
        s = re.sub(r"c(?=[eiy])", "s", s)
        s = s.replace("ai", "e").replace("ei", "e").replace("eu", "e").replace("ou", "u")
        if len(s) >= 3 and s[-1] in "stxdz":
            s = s[:-1]
        if len(s) >= 3 and s.endswith("e"):
            s = s[:-1]
    return s


def _ctc_matches_word(ctc_tok: str, target_clean: str, lang: str = "fr") -> bool:
    c_clean = _clean_alpha_deelongated(ctc_tok)
    t_clean = _clean_alpha_deelongated(target_clean)
    if len(c_clean) < 2 or len(t_clean) < 2:
        return False
    pk_c = _phonetic_key(c_clean, lang=lang)
    pk_t = _phonetic_key(t_clean, lang=lang)
    if not pk_c or not pk_t:
        return False
    if pk_c[0] != pk_t[0]:
        return False
    if pk_c == pk_t:
        return True
    if abs(len(c_clean) - len(t_clean)) <= 2:
        if difflib.SequenceMatcher(None, c_clean, t_clean).ratio() >= 0.72:
            return True
    if len(pk_c) >= 3 and len(pk_t) >= 3:
        if difflib.SequenceMatcher(None, pk_c, pk_t).ratio() >= 0.75:
            return True
    return False


def _decode_ctc_greedy_words(
    emission: torch.Tensor,
    vocab: Dict[str, int],
    blank_id: int,
    slice_start: float,
    slice_dur: float,
    gap_split_frames: int = 7,
) -> List[dict]:
    """
    Décode en glouton (argmax) la matrice d'émissions Wav2Vec2 CTC en mots phonétiques bruts,
    en séparant sur le jeton `|` OU sur tout silence CTC interne >= `gap_split_frames` (~100 ms).
    """
    if emission is None or emission.ndim != 2 or emission.size(0) < 2 or slice_dur <= 0.02:
        return []
    em = emission.detach().float().cpu()
    t_frames = int(em.size(0))
    ratio = float(slice_dur) / float(t_frames)
    probs = em.exp()
    pred_ids = em.argmax(dim=-1).tolist()
    id2tok = {v: k for k, v in vocab.items()}

    # Regrouper les trames identiques consécutives non-blank
    char_events: List[Tuple[str, int, int, float]] = []
    i = 0
    while i < t_frames:
        tok_id = pred_ids[i]
        j = i + 1
        while j < t_frames and pred_ids[j] == tok_id:
            j += 1
        if tok_id != blank_id:
            ch = id2tok.get(tok_id, "")
            if ch and not (ch.startswith("<") and ch.endswith(">")):
                mean_p = float(probs[i:j, tok_id].mean().item())
                char_events.append((ch, i, j, mean_p))
        i = j

    words_out: List[dict] = []
    cur: List[Tuple[str, int, int, float]] = []

    def _flush(items: List[Tuple[str, int, int, float]]):
        if not items:
            return
        txt = "".join(x[0] for x in items)
        if not any(c.isalpha() for c in txt):
            return
        w_s = round(slice_start + items[0][1] * ratio, 3)
        w_e = round(slice_start + items[-1][2] * ratio, 3)
        if w_e <= w_s + 0.02:
            w_e = round(w_s + 0.05, 3)
        conf = sum(x[3] for x in items) / float(len(items))
        char_times = [(x[0], round(slice_start + x[1] * ratio, 3), round(slice_start + x[2] * ratio, 3)) for x in items]
        words_out.append({
            "text": txt,
            "start": w_s,
            "end": w_e,
            "conf": round(conf, 3),
            "char_times": char_times,
        })

    for ev in char_events:
        ch, s_f, e_f, p_val = ev
        if ch == "|":
            _flush(cur)
            cur = []
            continue
        if cur and (s_f - cur[-1][2]) >= gap_split_frames:
            _flush(cur)
            cur = []
        cur.append(ev)
    _flush(cur)
    return words_out


def recover_stutters_from_ctc_emissions(
    emission: torch.Tensor,
    window_words: List[dict],
    vocab: Dict[str, int],
    blank_id: int,
    slice_start: float,
    slice_dur: float,
    audio_seg: Optional[np.ndarray] = None,
    sr: int = 16000,
    lang: str = "fr",
    log: Optional[Callable[[str], None]] = None,
) -> List[dict]:
    """
    Récupère les bégaiements supprimés ou fusionnés par Whisper ou Gladia (ex: "mais mais" -> "mais" ou "maisss",
    "comme comme" -> "comme", "je je" -> "je") en comparant les mots transcrits au décodage phonétique
    pur (sans modèle de langage) déjà calculé par Wav2Vec2 CTC sur la même fenêtre audio.
    """
    if not window_words or emission is None or emission.ndim != 2 or emission.size(0) < 4:
        return window_words

    ctc_words = _decode_ctc_greedy_words(emission, vocab, blank_id, slice_start, slice_dur, gap_split_frames=7)
    if not ctc_words:
        return window_words

    slice_end = slice_start + slice_dur
    win_rms = float(np.sqrt(np.mean(audio_seg ** 2))) if (audio_seg is not None and len(audio_seg) > 0) else 0.0

    def _has_voice_energy(t_s: float, t_e: float) -> bool:
        if audio_seg is None or len(audio_seg) == 0 or sr <= 0 or win_rms < 1e-5:
            return True
        i0 = max(0, int(round((t_s - slice_start) * sr)))
        i1 = min(len(audio_seg), int(round((t_e - slice_start) * sr)))
        if i1 <= i0 + 16:
            return True
        seg_rms = float(np.sqrt(np.mean(audio_seg[i0:i1] ** 2)))
        return seg_rms >= max(0.0025, 0.22 * win_rms)

    def _make_stutter_copies(orig_w: dict, spans: List[Tuple[float, float]]) -> List[dict]:
        raw_txt = str(orig_w.get("word", "")).strip()
        m_punct = re.search(r"([.,!?;:…]+)$", raw_txt)
        trail_punct = m_punct.group(1) if m_punct else ""
        core_raw = raw_txt[: -len(trail_punct)] if trail_punct else raw_txt
        core_clean = _deelongate_display_word(core_raw) or core_raw

        copies: List[dict] = []
        n_sp = len(spans)
        for k, (bs, be) in enumerate(spans):
            w_copy = dict(orig_w)
            if k == 0:
                tok = core_clean
            else:
                # Minuscule sur la reprise sauf si sigle tout en majuscules
                tok = core_clean.lower() if (len(core_clean) >= 2 and not core_clean.isupper()) else core_clean
            if k == n_sp - 1 and trail_punct:
                tok = tok + trail_punct
            w_copy["word"] = tok
            w_copy["start"] = round(float(bs), 3)
            w_copy["end"] = round(max(float(bs) + 0.05, float(be)), 3)
            w_copy["stutter_recovered"] = True
            copies.append(w_copy)
        return copies

    recovered: List[dict] = []
    n_w = len(window_words)
    used_ctc_indices = set()

    for wi, w in enumerate(window_words):
        raw_w = str(w.get("word", "")).strip()
        if not raw_w or raw_w.upper() in ("(BO)", "(BF)"):
            recovered.append(w)
            continue

        clean_w = _clean_alpha_deelongated(raw_w)
        if len(clean_w) < 2 or clean_w in _REDUPLICATED_WORDS:
            recovered.append(w)
            continue

        # Si le mot est déjà bégayé/répété dans la transcription d'origine, ne rien dupliquer
        prev_clean = _clean_alpha_deelongated(window_words[wi - 1].get("word", "")) if wi > 0 else ""
        next_clean = _clean_alpha_deelongated(window_words[wi + 1].get("word", "")) if wi + 1 < n_w else ""
        if clean_w == prev_clean or clean_w == next_clean:
            recovered.append(w)
            continue

        ws = float(w.get("start", slice_start))
        we = float(w.get("end", ws + 0.10))
        prev_e = float(window_words[wi - 1].get("end", slice_start)) if wi > 0 else slice_start
        next_s = float(window_words[wi + 1].get("start", slice_end)) if wi + 1 < n_w else slice_end

        zone_s = max(slice_start, prev_e - 0.04) if wi > 0 else slice_start
        zone_e = min(slice_end, next_s + 0.04) if wi + 1 < n_w else slice_end
        if zone_e <= zone_s + 0.14:
            recovered.append(w)
            continue

        zone_ctc = [
            (ci, cw) for ci, cw in enumerate(ctc_words)
            if ci not in used_ctc_indices
            and cw["conf"] >= 0.45
            and zone_s <= 0.5 * (cw["start"] + cw["end"]) <= zone_e
        ]

        # Cas 1 : 2 ou 3 occurrences CTC phonétiquement identiques (ex: "comme" + "comme", "jeu" + "je", "mais" + "mas")
        best_run: List[Tuple[int, dict]] = []
        cur_run: List[Tuple[int, dict]] = []
        for ci, cw in zone_ctc:
            if _ctc_matches_word(cw["text"], clean_w, lang=lang):
                if cur_run and (cw["start"] - cur_run[-1][1]["end"]) > 0.65:
                    if len(cur_run) > len(best_run):
                        best_run = cur_run
                    cur_run = [(ci, cw)]
                else:
                    cur_run.append((ci, cw))
            else:
                if len(cur_run) > len(best_run):
                    best_run = cur_run
                cur_run = []
        if len(cur_run) > len(best_run):
            best_run = cur_run

        if len(best_run) >= 2:
            chosen = best_run[:3]
            spans = [(cw["start"], cw["end"]) for _, cw in chosen]
            if all(_has_voice_energy(bs, be) for bs, be in spans):
                for ci, _ in chosen:
                    used_ctc_indices.add(ci)
                copies = _make_stutter_copies(w, spans)
                recovered.extend(copies)
                if log:
                    log(f"[Bégaiement CTC] Récupéré ({len(copies)}x) : « {' '.join(c['word'] for c in copies)} » ({spans[0][0]:.2f}s-{spans[-1][1]:.2f}s)")
                continue

        # Cas 2 : Un seul jeton CTC collé doublé (bégaiement ultra-rapide < 100 ms sans '|', ex: "maismas", "commecomme")
        doubled_done = False
        for ci, cw in zone_ctc:
            cw_alpha = _clean_alpha_deelongated(cw["text"])
            cw_dur = cw["end"] - cw["start"]
            if (
                cw["conf"] >= 0.50
                and cw_dur >= 0.22
                and len(cw_alpha) >= max(4, int(1.55 * len(clean_w)))
                and len(cw_alpha) >= len(clean_w) + 2
                and difflib.SequenceMatcher(None, cw_alpha, clean_w).ratio() < 0.78
            ):
                best_split = None
                half = len(cw_alpha) // 2
                for mid in range(max(2, half - 1), min(len(cw_alpha) - 1, half + 2)):
                    left_part = cw_alpha[:mid]
                    right_part = cw_alpha[mid:]
                    if _ctc_matches_word(left_part, clean_w, lang=lang) and _ctc_matches_word(right_part, clean_w, lang=lang):
                        best_split = mid
                        break
                if best_split is not None:
                    ct = cw.get("char_times") or []
                    if len(ct) >= best_split + 1:
                        t_mid_end = ct[best_split - 1][2]
                        t_mid_start = ct[best_split][1]
                        if t_mid_start < t_mid_end:
                            mid_t = round(0.5 * (t_mid_end + t_mid_start), 3)
                            s1, e1, s2, e2 = cw["start"], mid_t, mid_t, cw["end"]
                        else:
                            s1, e1, s2, e2 = cw["start"], t_mid_end, t_mid_start, cw["end"]
                    else:
                        mid_t = round(0.5 * (cw["start"] + cw["end"]), 3)
                        s1, e1, s2, e2 = cw["start"], mid_t, mid_t, cw["end"]
                    if (e1 - s1) >= 0.06 and (e2 - s2) >= 0.06 and _has_voice_energy(s1, e1) and _has_voice_energy(s2, e2):
                        used_ctc_indices.add(ci)
                        copies = _make_stutter_copies(w, [(s1, e1), (s2, e2)])
                        recovered.extend(copies)
                        doubled_done = True
                        if log:
                            log(f"[Bégaiement CTC] Bégaiement rapide dédoublé : « {' '.join(c['word'] for c in copies)} » ({s1:.2f}s-{e2:.2f}s)")
                        break
        if doubled_done:
            continue

        recovered.append(w)

    return recovered


def align_window_emissions(
    emission: torch.Tensor,
    window_words: List[dict],
    vocab: Dict[str, int],
    blank_id: int,
    slice_start: float,
    slice_dur: float,
    lang: str = "fr",
) -> List[dict]:
    """
    Projette la matrice `emission` [T_frames, Vocab] sur `window_words` via Viterbi CTC.
    Met à jour `start`, `end`, `aligned=True`, `align_score` pour chaque mot aligné
    de manière monotone et bornée, en laissant les mots non alignables intacts.
    """
    if not window_words or emission is None or emission.ndim != 2 or emission.size(0) < 2 or slice_dur <= 0.02:
        return window_words

    flat_chars: List[str] = []
    word_ranges: Dict[int, Tuple[int, int]] = {}
    sep_tok = "|" if "|" in vocab else None

    for w_idx, w in enumerate(window_words):
        chars = _normalize_word_for_vocab(w.get("word", ""), vocab, lang=lang)
        if not chars:
            continue
        if flat_chars and sep_tok is not None:
            flat_chars.append(sep_tok)
        c_start = len(flat_chars)
        flat_chars.extend(chars)
        c_end = len(flat_chars)
        word_ranges[w_idx] = (c_start, c_end)

    if not word_ranges or not flat_chars or emission.size(0) <= len(flat_chars):
        return window_words

    em = emission.detach().float().cpu()
    has_wildcard = any(c not in vocab for c in flat_chars)
    if has_wildcard:
        non_blank_mask = torch.ones(em.size(1), dtype=torch.bool)
        if 0 <= blank_id < em.size(1):
            non_blank_mask[blank_id] = False
        wildcard_col = em[:, non_blank_mask].max(dim=1).values
        em = torch.cat([em, wildcard_col.unsqueeze(1)], dim=1)
        wildcard_id = int(em.size(1)) - 1
        tokens = [vocab.get(c, wildcard_id) for c in flat_chars]
    else:
        tokens = [vocab[c] for c in flat_chars]

    trellis = get_trellis(em, tokens, blank_id=blank_id)
    path = backtrack(trellis, em, tokens, blank_id=blank_id)
    if path is None:
        return window_words

    char_segs = merge_repeats(path, flat_chars)
    if len(char_segs) != len(flat_chars):
        return window_words

    ratio = float(slice_dur) / float(em.size(0))
    slice_end = slice_start + slice_dur
    candidates: Dict[int, Tuple[float, float, float]] = {}

    for w_idx, (c_start, c_end) in word_ranges.items():
        sub = char_segs[c_start:c_end]
        if not sub:
            continue
        ws = round(slice_start + sub[0].start * ratio, 3)
        we = round(slice_start + sub[-1].end * ratio, 3)
        tot_len = sum(s.length for s in sub)
        score = sum(s.score * s.length for s in sub) / max(1, tot_len)

        orig_ws = float(window_words[w_idx].get("start", ws))
        orig_we = float(window_words[w_idx].get("end", max(orig_ws + 0.08, we)))
        orig_dur = max(0.08, orig_we - orig_ws)

        if we <= ws + 0.02:
            we = round(ws + 0.05, 3)
        if ws < slice_start - 0.05 or we > slice_end + 0.05:
            continue
        if abs(ws - orig_ws) > max(0.85, orig_dur * 1.2):
            continue
        if (we - ws) > max(1.2, orig_dur * 2.2):
            continue
        candidates[w_idx] = (ws, we, round(score, 3))

    if not candidates:
        return window_words

    # Appliquer en garantissant l'ordre chronologique strict entre mots alignés et non alignés
    prev_end = -1e9
    for w_idx, w in enumerate(window_words):
        if w_idx in candidates:
            ws, we, sc = candidates[w_idx]
            if ws < prev_end:
                ws = round(prev_end, 3)
            if we <= ws + 0.03:
                we = round(ws + 0.04, 3)
            w["start"] = ws
            w["end"] = we
            w["aligned"] = True
            w["align_score"] = sc
            prev_end = we
        else:
            ws = float(w.get("start", 0.0))
            we = float(w.get("end", ws + 0.08))
            if ws < prev_end:
                ws = round(prev_end, 3)
                we = round(max(ws + 0.04, we), 3)
                w["start"] = ws
                w["end"] = we
            prev_end = we

    return window_words


def _load_ctc_aligner(lang: str, device_str: str = "auto", cache_dir: Optional[str] = None, log: Optional[Callable[[str], None]] = None) -> Optional[dict]:
    lang_key = "en" if str(lang or "fr").lower().startswith("en") else "fr"
    if device_str == "auto":
        dev = "cuda" if torch.cuda.is_available() else "cpu"
    else:
        dev = device_str

    cache_key = (lang_key, dev)
    if cache_key in _ALIGNER_CACHE:
        return _ALIGNER_CACHE[cache_key]

    _ensure_torchaudio_stub_for_transformers()
    try:
        from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor
    except Exception as e:
        if log:
            log(f"[Aligneur CTC] transformers indisponible ({e}) : timings bruts conservés.")
        return None

    model_candidates = DEFAULT_CTC_MODELS.get(lang_key, DEFAULT_CTC_MODELS["en"])
    hf_cache = cache_dir if (cache_dir and os.path.isdir(cache_dir)) else None

    attempts = [(mid, True) for mid in model_candidates]
    if model_candidates:
        attempts.append((model_candidates[0], False))

    for model_id, local_only in attempts:
        try:
            processor = Wav2Vec2Processor.from_pretrained(
                model_id, cache_dir=hf_cache, local_files_only=local_only
            )
            model = Wav2Vec2ForCTC.from_pretrained(
                model_id, cache_dir=hf_cache, local_files_only=local_only
            )
            model.eval()
            model = model.to(dev)
            raw_vocab = processor.tokenizer.get_vocab()
            vocab = {str(k).lower(): int(v) for k, v in raw_vocab.items()}
            blank_id = getattr(processor.tokenizer, "pad_token_id", None)
            if blank_id is None:
                blank_id = vocab.get("<pad>", vocab.get("[pad]", 0))
            bundle = {
                "model": model,
                "vocab": vocab,
                "blank_id": int(blank_id),
                "device": dev,
                "model_id": model_id,
            }
            _ALIGNER_CACHE[cache_key] = bundle
            if log:
                log(f"[Aligneur CTC {lang_key.upper()}] Modèle chargé : {model_id} sur {dev.upper()}")
            return bundle
        except Exception:
            continue

    if log:
        log(f"[Aligneur CTC {lang_key.upper()}] Modèle hors-ligne indisponible : timings Whisper conservés.")
    return None


def _group_words_into_windows(words: List[dict], default_lang: str = "fr", max_gap: float = 0.65, max_span: float = 18.0) -> List[List[dict]]:
    if not words:
        return []
    sorted_words = sorted(words, key=lambda w: (float(w.get("start", 0.0)), float(w.get("end", 0.0))))
    windows: List[List[dict]] = []
    for w in sorted_words:
        ws = float(w.get("start", 0.0))
        we = float(w.get("end", ws + 0.08))
        w_lang = str(w.get("lang") or default_lang or "fr")[:2].lower()
        w_spk = w.get("speaker")
        if windows:
            cur = windows[-1]
            prev = cur[-1]
            cur_lang = str(cur[0].get("lang") or default_lang or "fr")[:2].lower()
            cur_spk = cur[0].get("speaker")
            gap = ws - float(prev.get("end", 0.0))
            span = we - float(cur[0].get("start", ws))
            if (
                w_lang == cur_lang
                and (w_spk == cur_spk or w_spk is None or cur_spk is None)
                and gap <= max_gap
                and span <= max_span
            ):
                cur.append(w)
                continue
        windows.append([w])
    return windows


def align_words_ctc(
    words: List[dict],
    audio_data: np.ndarray,
    sr: int = 16000,
    default_lang: str = "fr",
    device: str = "auto",
    cache_dir: Optional[str] = None,
    log: Optional[Callable[[str], None]] = None,
) -> List[dict]:
    """
    Effectue un alignement forcé phonétique Wav2Vec2 CTC sur les mots détectés.
    Ne lève jamais d'exception bloquante : en cas d'indisponibilité d'un modèle
    ou d'échec sur une fenêtre, les horodatages originaux sont préservés.
    """
    if not words or audio_data is None or len(audio_data) == 0 or sr <= 0:
        return words

    if sr != 16000:
        try:
            from math import gcd
            import scipy.signal as ss
            g = gcd(int(sr), 16000)
            audio_16k = ss.resample_poly(np.asarray(audio_data, dtype=np.float32), 16000 // g, int(sr) // g).astype(np.float32)
            sr = 16000
        except Exception:
            return words
    else:
        audio_16k = np.asarray(audio_data, dtype=np.float32)

    total_samples = len(audio_16k)
    total_dur = total_samples / float(sr)
    windows = _group_words_into_windows(words, default_lang=default_lang)
    if not windows:
        return words

    aligned_count = 0
    all_out_words: List[dict] = []
    for wi, win_words in enumerate(windows):
        win_lang = str(win_words[0].get("lang") or default_lang or "fr")[:2].lower()
        if win_lang not in ("fr", "en"):
            all_out_words.extend(win_words)
            continue
        bundle = _load_ctc_aligner(win_lang, device_str=device, cache_dir=cache_dir, log=log)
        if bundle is None:
            all_out_words.extend(win_words)
            continue

        raw_s = max(0.0, float(win_words[0].get("start", 0.0)))
        raw_e = min(total_dur, float(win_words[-1].get("end", raw_s + 0.1)))
        prev_win_end = float(windows[wi - 1][-1].get("end", 0.0)) if wi > 0 else 0.0
        next_win_start = float(windows[wi + 1][0].get("start", total_dur)) if wi + 1 < len(windows) else total_dur

        pad_left = min(0.85, max(0.0, 0.75 * (raw_s - prev_win_end))) if wi > 0 else min(0.85, raw_s)
        pad_right = min(0.30, max(0.0, 0.5 * (next_win_start - raw_e))) if wi + 1 < len(windows) else min(0.30, total_dur - raw_e)
        slice_start = max(0.0, raw_s - pad_left)
        slice_end = min(total_dur, raw_e + pad_right)
        slice_dur = slice_end - slice_start
        if slice_dur < 0.08:
            all_out_words.extend(win_words)
            continue

        i0 = max(0, int(round(slice_start * sr)))
        i1 = min(total_samples, int(round(slice_end * sr)))
        seg_np = audio_16k[i0:i1]
        if len(seg_np) < 400:
            all_out_words.extend(win_words)
            continue

        mean = float(np.mean(seg_np))
        std = float(np.std(seg_np))
        norm_np = (seg_np - mean) / (std + 1e-7)
        wav_t = torch.from_numpy(norm_np).unsqueeze(0).to(bundle["device"])

        try:
            use_amp = (bundle["device"] == "cuda")
            with torch.inference_mode():
                with torch.amp.autocast("cuda", dtype=torch.float16, enabled=use_amp):
                    logits = bundle["model"](wav_t).logits
                emissions = torch.log_softmax(logits[0].float(), dim=-1).cpu()
            # Récupération phonétique des bégaiements supprimés/fusionnés par Whisper ou Gladia
            win_words = recover_stutters_from_ctc_emissions(
                emissions,
                win_words,
                vocab=bundle["vocab"],
                blank_id=bundle["blank_id"],
                slice_start=slice_start,
                slice_dur=slice_dur,
                audio_seg=seg_np,
                sr=sr,
                lang=win_lang,
                log=log,
            )
            before_flags = [bool(w.get("aligned")) for w in win_words]
            align_window_emissions(
                emissions,
                win_words,
                vocab=bundle["vocab"],
                blank_id=bundle["blank_id"],
                slice_start=slice_start,
                slice_dur=slice_dur,
                lang=win_lang,
            )
            aligned_count += sum(
                1 for idx, w in enumerate(win_words) if w.get("aligned") and not before_flags[idx]
            )
        except Exception as e_win:
            if log:
                log(f"[Aligneur CTC] Fenêtre {wi + 1} conservée telle quelle ({e_win})")
        all_out_words.extend(win_words)

    if log and aligned_count > 0:
        log(f"[Aligneur CTC] {aligned_count}/{len(all_out_words)} mot(s) recalé(s) phonétiquement au frame près.")

    return sorted(all_out_words, key=lambda w: (float(w.get("start", 0.0)), float(w.get("end", 0.0))))
