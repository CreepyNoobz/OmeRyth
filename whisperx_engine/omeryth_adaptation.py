#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
omeryth_adaptation.py — Moteur professionnel d'adaptation doublage, prosodie,
synchronisation labiale, diarisation vocale contextuelle, contrôle qualité (QC)
et apprentissage des préférences utilisateur pour bande rythmo OmeRyth.

Conçu pour fonctionner 100 % hors-ligne en complément de faster-whisper et
ct2fast-opus-mt-en-fr, sans aucune dépendance cloud externe.
"""

import json
import math
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

try:
    from whisperx_engine.omeryth_learning import LearningMemoryManager
except ImportError:
    try:
        from omeryth_learning import LearningMemoryManager
    except ImportError:
        LearningMemoryManager = None


# ==============================================================================
# 1. ANALYSE PHONÉTIQUE, SYLLABIQUE, DURÉE & SYNCHRONISATION LABIALE (SECTIONS 2 & 3)
# ==============================================================================

_TAG_STRIP_RE = re.compile(r"\((?:BO|BF|Rire|Soupir|Cri|Toux|Silence)\)|\[[^\]]*\]", re.IGNORECASE)
_WORD_EXTRACT_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿœŒæÆ']+", re.UNICODE)

# Voyelles phonétiques françaises (y compris nasales et digrammes/trigrammes)
_FR_VOWEL_GROUPS_RE = re.compile(
    r"(?:eau|oient|aient|eoi|oui|oue|iai|ieu|iou|oeu|œu|"
    r"ai|ei|au|eu|ou|oi|ui|oe|œ|ae|æ|ay|ey|oy|uy|"
    r"[aàâäeéèêëiîïoôöuùûüyÿ])",
    re.IGNORECASE,
)

# Voyelles phonétiques anglaises
_EN_VOWEL_GROUPS_RE = re.compile(
    r"(?:eau|iou|eer|ear|our|oor|air|ure|ire|ore|are|"
    r"ai|ay|ea|ee|ei|ey|ie|oa|oe|oi|oo|ou|ow|oy|ue|ui|"
    r"[aeiouy])",
    re.IGNORECASE,
)

# Consonnes bilabiales (fermeture des lèvres très visible à l'écran : P, B, M)
_BILABIAL_RE = re.compile(r"\b[pbm]|[pbm]", re.IGNORECASE)
# Consonnes labio-dentales (incisives sur lèvre inférieure : F, V, PH)
_LABIODENTAL_RE = re.compile(r"(?:ph|[fv])", re.IGNORECASE)
# Voyelles à grande ouverture buccale (A, O ouvert, AN, ON, WA/OI)
_OPEN_VOWEL_RE = re.compile(r"(?:oi|ou?[aàâ]|an|am|en|em|on|om|[aàâäoô])", re.IGNORECASE)

# Dictionnaire de syllabes exactes pour les mots anglais fréquents ou irréguliers
_EN_SYLLABLE_EXCEPTIONS: Dict[str, int] = {
    "are": 1, "were": 1, "you": 1, "your": 1, "you're": 1, "they're": 1, "we're": 1,
    "seriously": 4, "actually": 3, "basically": 3, "literally": 3, "probably": 3,
    "definitely": 4, "absolutely": 4, "completely": 3, "immediately": 5, "especially": 4,
    "business": 2, "every": 2, "everything": 3, "everyone": 3, "everybody": 4,
    "something": 2, "nothing": 2, "anything": 3, "someone": 2, "anyone": 3,
    "different": 2, "interest": 2, "interesting": 3, "family": 3, "history": 3,
    "comfortable": 3, "vegetable": 3, "chocolate": 2, "camera": 2, "favorite": 2,
    "quiet": 2, "science": 2, "client": 2, "giant": 2, "poem": 2, "chaos": 2,
    "hour": 1, "our": 1, "fire": 1, "tired": 1, "hire": 1, "wire": 1, "desire": 2,
    "sure": 1, "pure": 1, "cure": 1, "there": 1, "where": 1, "here": 1, "care": 1,
    "share": 1, "before": 2, "more": 1, "score": 1, "door": 1, "floor": 1,
    "one": 1, "once": 1, "done": 1, "gone": 1, "come": 1, "some": 1, "none": 1,
    "love": 1, "move": 1, "prove": 1, "give": 1, "live": 1, "have": 1, "haven't": 2,
    "doesn't": 2, "didn't": 2, "wouldn't": 2, "couldn't": 2, "shouldn't": 2,
    "isn't": 2, "aren't": 1, "wasn't": 2, "weren't": 1, "don't": 1, "won't": 1,
    "can't": 1, "shan't": 1, "let's": 1, "that's": 1, "what's": 1, "it's": 1,
    "he's": 1, "she's": 1, "there's": 1, "where's": 1, "who's": 1, "how's": 1,
    "i'm": 1, "i've": 1, "i'll": 1, "i'd": 1, "we've": 1, "we'll": 1, "they've": 1,
    "yeah": 1, "yep": 1, "nope": 1, "okay": 2, "ok": 2, "uh": 1, "um": 1, "hmm": 1,
    "gonna": 2, "wanna": 2, "gotta": 2, "kinda": 2, "sorta": 2, "outta": 2, "lemme": 2,
    "gimme": 2, "dunno": 2, "ain't": 1, "c'mon": 2, "y'know": 2,
}

# Dictionnaire de syllabes orales pour les mots et contractions françaises courantes
_FR_SYLLABLE_EXCEPTIONS: Dict[str, int] = {
    "je": 1, "tu": 1, "il": 1, "elle": 1, "on": 1, "nous": 1, "vous": 1, "ils": 1, "elles": 1,
    "le": 1, "la": 1, "les": 1, "un": 1, "une": 1, "des": 1, "du": 1, "au": 1, "aux": 1,
    "ce": 1, "ça": 1, "c'est": 1, "s'est": 1, "j'ai": 1, "j'suis": 1, "chuis": 1, "j'sais": 1,
    "t'es": 1, "t'as": 1, "t'inquiète": 2, "y'a": 1, "qu'est-ce": 1, "qu'il": 1, "qu'elle": 1,
    "qu'on": 1, "d'un": 1, "d'une": 1, "n'est": 1, "n'a": 1, "m'a": 1, "t'a": 1, "l'a": 1,
    "oui": 1, "non": 1, "ouais": 1, "ben": 1, "bah": 1, "euh": 1, "hein": 1, "quoi": 1,
    "vraiment": 2, "sérieusement": 4, "franchement": 2, "carrément": 3, "exactement": 4,
    "absolument": 4, "complètement": 3, "maintenant": 2, "seulement": 2, "tellement": 2,
    "peut-être": 2, "pourtant": 2, "toujours": 2, "jamais": 2, "rien": 1, "bien": 1,
    "hier": 1, "monsieur": 2, "madame": 2, "mademoiselle": 3, "aujourd'hui": 3,
}


class ProsodyAndLabialAnalyzer:
    """
    Analyseur phonétique, syllabique, temporel et labial pour l'adaptation rythmo.
    """

    @staticmethod
    def clean_text_for_phonetics(text: str) -> str:
        if not text:
            return ""
        cleaned = _TAG_STRIP_RE.sub(" ", text)
        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def count_french_syllables(cls, text: str) -> int:
        """
        Estime le nombre de syllabes phonétiques prononcées à l'oral en français.
        Gère le 'e' muet final, les terminaisons verbales (-ent), les élisions,
        les groupes vocaliques et l'apocope orale courante en doublage.
        """
        cleaned = cls.clean_text_for_phonetics(text)
        if not cleaned:
            return 0

        # Découpage en tokens en conservant les contractions d'élision liées
        raw_tokens = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿœŒæÆ]+(?:'[A-Za-zÀ-ÖØ-öø-ÿœŒæÆ]+)?|\d+", cleaned)
        total = 0

        for idx, token in enumerate(raw_tokens):
            low = token.lower()
            if low in _FR_SYLLABLE_EXCEPTIONS:
                total += _FR_SYLLABLE_EXCEPTIONS[low]
                continue

            if low.isdigit():
                # Les nombres courts ont 1 à 2 syllabes par tranche
                total += max(1, (len(low) + 1) // 2)
                continue

            # Si élision (ex: l'homme, d'accord, j'arrive, qu'elle), la consonne élidée
            # fusionne avec la première syllabe du mot suivant
            if "'" in low:
                parts = [p for p in low.split("'") if p]
                if len(parts) >= 2:
                    # Le préfixe d'1-2 lettres (j', l', d', qu', s', m', t', c', n') ne crée pas de syllabe propre
                    prefix, stem = parts[0], "'".join(parts[1:])
                    if prefix in ("j", "l", "d", "s", "m", "t", "c", "n", "qu"):
                        low = stem
                    elif prefix == "jusqu":
                        total += 1
                        low = stem

            if low in _FR_SYLLABLE_EXCEPTIONS:
                total += _FR_SYLLABLE_EXCEPTIONS[low]
                continue

            # Retrait des terminaisons muettes françaises avant comptage des noyaux vocaliques
            work = low
            if len(work) > 3:
                # Pluriel verbal -ent muet (sauf adverbes en -ment ou noms en -ment)
                if work.endswith("aient") or work.endswith("oient"):
                    work = work[:-5] + "ai"
                elif work.endswith("ent") and not work.endswith("ment") and not work.endswith("cent") and not work.endswith("vent") and not work.endswith("dent") and not work.endswith("lent"):
                    work = work[:-3]
                elif work.endswith("es") and len(work) > 3:
                    work = work[:-2]
                elif work.endswith("e") and not work.endswith("ée") and not work.endswith("ie") and not work.endswith("ue"):
                    work = work[:-1]

            # En français oral de doublage, le 'e' caduc interne (ex: maint'nant, sam'di, lent'ment)
            # entre deux consonnes simples tombe souvent
            if len(work) >= 6 and "ement" in work:
                work = work.replace("ement", "ment")

            groups = _FR_VOWEL_GROUPS_RE.findall(work)
            word_syl = max(1, len(groups))

            # Hiatus connus (ex: "créer", "réel", "oasis", "théâtre", "bruit" vs "lion")
            if re.search(r"[éè][aeéèi]", low):
                word_syl += 1

            total += word_syl

        return max(1, total) if raw_tokens else 0

    @classmethod
    def count_english_syllables(cls, text: str) -> int:
        """
        Estime le nombre de syllabes phonétiques prononcées en anglais.
        """
        cleaned = cls.clean_text_for_phonetics(text)
        if not cleaned:
            return 0

        raw_tokens = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?|\d+", cleaned)
        total = 0

        for token in raw_tokens:
            low = token.lower()
            if low in _EN_SYLLABLE_EXCEPTIONS:
                total += _EN_SYLLABLE_EXCEPTIONS[low]
                continue

            if low.isdigit():
                total += max(1, (len(low) + 1) // 2)
                continue

            # Nettoyage possessif / contractions finales
            work = re.sub(r"'(?:s|d|ll|ve|re|m|t)$", "", low)
            suffix_bonus = 0
            if low.endswith("n't") and len(low) > 4 and low not in ("don't", "won't", "can't", "ain't", "shan't"):
                suffix_bonus = 1

            # Retrait du 'e' muet final anglais (sauf -le après consonne, ex: table, little)
            if len(work) > 3 and work.endswith("e") and not work.endswith("ee") and not work.endswith("ye"):
                if work.endswith("le") and len(work) > 3 and work[-3] not in "aeiouy":
                    pass  # syllabic 'le'
                else:
                    work = work[:-1]

            # -ed final muet sauf après t/d
            if len(work) > 3 and work.endswith("ed") and work[-3] not in "td":
                work = work[:-2]

            # -es final muet sauf après s, z, x, ch, sh
            if len(work) > 3 and work.endswith("es") and not re.search(r"(?:s|z|x|ch|sh)es$", work):
                work = work[:-2]

            groups = _EN_VOWEL_GROUPS_RE.findall(work)
            total += max(1, len(groups)) + suffix_bonus

        return max(1, total) if raw_tokens else 0

    @classmethod
    def count_syllables(cls, text: str, lang: str = "fr") -> int:
        if (lang or "fr").lower().startswith("en"):
            return cls.count_english_syllables(text)
        return cls.count_french_syllables(text)

    @classmethod
    def analyze_pronounceability(cls, fr_text: str) -> Dict[str, Any]:
        """
        Évalue la facilité d'articulation pour un comédien de doublage (0..100).
        Détecte les cacophonies, les groupes consonantiques lourds, les hiatus
        difficiles, les répétitions involontaires et les phrases sans respiration.
        """
        cleaned = cls.clean_text_for_phonetics(fr_text)
        if not cleaned:
            return {"score": 100.0, "issues": [], "pause_count": 0, "tonic_accents": 0}

        score = 96.0
        issues: List[str] = []

        # 1. Groupes de 4+ consonnes consécutives difficiles à articuler rapidement
        hard_clusters = re.findall(r"[bcdfghjklmnpqrstvwxz]{4,}", cleaned.lower())
        # Filtre les digrammes normaux comme 'sch', 'phr', 'chr', 'str'
        real_hard = [
            c for c in hard_clusters
            if c not in ("stch", "schm", "rstr", "nstr", "xtrm")
            and not re.fullmatch(r"(?:ch|ph|th|gn|qu|tr|pr|br|cr|dr|fr|gr|vr|pl|bl|cl|fl|gl)+", c)
        ]
        if real_hard:
            score -= min(18.0, 6.0 * len(real_hard))
            issues.append("groupes_consonantiques_lourds")

        # 2. Lourdeurs syntaxiques typiques des traductions littérales scolaires
        if re.search(r"\ben train de\b", cleaned, re.IGNORECASE):
            score -= 14.0
            issues.append("lourdeur_en_train_de")
        if re.search(r"\best-ce que tu es\b|\best-ce que vous êtes\b", cleaned, re.IGNORECASE):
            score -= 8.0
            issues.append("lourdeur_interrogative")
        if re.search(r"\bcela\b", cleaned, re.IGNORECASE):
            score -= 5.0
            issues.append("pronom_littéraire_cela")

        # 3. Répétition cacophonique de "que ... que" ou "de ... de ... de" rapprochés
        if re.search(r"\bque\b[^,.!?]{1,18}\bque\b", cleaned, re.IGNORECASE):
            score -= 8.0
            issues.append("repetition_que")

        # 4. Longueur sans ponctuation respiratoire (> 18 syllabes d'une traite)
        clauses = [c.strip() for c in re.split(r"[,;:.!?—…]+", cleaned) if c.strip()]
        max_clause_syl = max((cls.count_french_syllables(c) for c in clauses), default=0)
        if max_clause_syl > 18:
            score -= min(18.0, (max_clause_syl - 18) * 1.8)
            issues.append("clause_trop_longue_sans_respiration")

        # 5. Nombre de groupes rythmiques / accents toniques (fin de groupe syntaxique)
        pause_count = len(re.findall(r"[,;:.!?—…]+", cleaned))
        words = _WORD_EXTRACT_RE.findall(cleaned)
        tonic_accents = max(1, pause_count + max(1, len(words) // 4))

        return {
            "score": round(max(15.0, min(100.0, score)), 1),
            "issues": issues,
            "pause_count": pause_count,
            "tonic_accents": tonic_accents,
            "max_clause_syllables": max_clause_syl,
        }

    @classmethod
    def estimate_speaking_duration(
        cls,
        text: str,
        lang: str = "fr",
        ref_syllables_per_sec: float = 0.0,
        emotion: str = "neutre",
    ) -> Dict[str, float]:
        """
        Estime la durée orale de prononciation d'une réplique en tenant compte :
        - du nombre de syllabes phonétiques
        - du débit de référence du personnage (s'il est connu)
        - des pauses internes (virgules, points de suspension, tirets)
        - des respirations explicites (BO/BF)
        - de l'émotion du personnage (colère/surprise plus rapide, tristesse/hésitation plus lent)
        """
        syl = cls.count_syllables(text, lang=lang)
        cleaned = cls.clean_text_for_phonetics(text)
        words = _WORD_EXTRACT_RE.findall(cleaned)

        # Débit syllabique moyen en doublage :
        # Français : ~4.8 syllabes/s (conversation naturelle)
        # Anglais  : ~4.3 syllabes/s
        default_rate = 4.8 if not lang.lower().startswith("en") else 4.3
        if ref_syllables_per_sec and 2.2 <= ref_syllables_per_sec <= 8.2:
            # En français, pour une même durée, le débit syllabique naturel est ~1.08x celui de l'anglais
            base_rate = ref_syllables_per_sec * (1.06 if not lang.lower().startswith("en") else 1.0)
            base_rate = max(3.0, min(7.2, base_rate))
        else:
            base_rate = default_rate

        # Ajustement émotionnel du débit
        emotion_rate_mult = {
            "colère": 1.12,
            "cri": 1.08,
            "surprise": 1.10,
            "peur": 1.08,
            "joie": 1.06,
            "ironie": 0.96,
            "sarcasme": 0.95,
            "doute": 0.92,
            "tristesse": 0.88,
            "hésitation": 0.85,
            "chuchotement": 0.90,
            "neutre": 1.00,
        }.get((emotion or "neutre").lower(), 1.00)

        effective_rate = base_rate * emotion_rate_mult

        # Durée des pauses internes
        short_pauses = len(re.findall(r"[,;]", cleaned))
        long_pauses = len(re.findall(r"(?:\.\.\.|…|—|--|[.!?](?=\s+\S))", cleaned))
        breath_tags = len(re.findall(r"\((?:BO|BF)\)", text or ""))

        pause_duration = (short_pauses * 0.14) + (long_pauses * 0.24) + (breath_tags * 0.12)
        phonation_duration = (syl / max(2.0, effective_rate)) if syl > 0 else 0.0
        total_duration = round(phonation_duration + pause_duration, 2)

        return {
            "syllables": syl,
            "word_count": len(words),
            "estimated_duration_s": max(0.25, total_duration) if syl > 0 else 0.0,
            "phonation_duration_s": round(phonation_duration, 2),
            "pause_duration_s": round(pause_duration, 2),
            "effective_syllables_per_sec": round(effective_rate, 2),
        }

    @classmethod
    def extract_labial_profile(cls, text: str) -> Dict[str, Any]:
        """
        Analyse les consonnes labiales (P/B/M, F/V), les ouvertures de bouche (A/O/AN/ON)
        et la fermeture labiale en début et fin de réplique.
        """
        cleaned = cls.clean_text_for_phonetics(text)
        words = _WORD_EXTRACT_RE.findall(cleaned.lower())
        if not words:
            return {
                "bilabial_count": 0,
                "labiodental_count": 0,
                "open_vowel_count": 0,
                "starts_bilabial": False,
                "ends_bilabial": False,
                "starts_open": False,
                "ends_closed": bool(re.search(r"\((?:BF)\)\s*$", text or "")),
                "labial_density": 0.0,
                "anchor_positions": [],
            }

        bilabials = len(_BILABIAL_RE.findall(cleaned))
        labiodentals = len(_LABIODENTAL_RE.findall(cleaned))
        open_vowels = len(_OPEN_VOWEL_RE.findall(cleaned))

        first_word = words[0]
        last_word = words[-1]

        starts_bilabial = bool(re.match(r"^[pbm]", first_word))
        ends_bilabial = bool(re.search(r"[pbm]e?s?$", last_word))
        starts_open = bool(re.match(r"^(?:[aàâäoô]|oi|ou|an|en|on)", first_word))
        ends_closed = ends_bilabial or bool(re.search(r"\((?:BF)\)\s*$", text or ""))

        # Positions relatives (0.0 .. 1.0) des bilabiales dans la phrase pour la synchro labiale
        anchor_positions: List[float] = []
        n_words = len(words)
        for idx, w in enumerate(words):
            if re.search(r"[pbm]", w):
                anchor_positions.append(round((idx + 0.5) / n_words, 2))

        syl = max(1, cls.count_french_syllables(cleaned))
        return {
            "bilabial_count": bilabials,
            "labiodental_count": labiodentals,
            "open_vowel_count": open_vowels,
            "starts_bilabial": starts_bilabial,
            "ends_bilabial": ends_bilabial,
            "starts_open": starts_open,
            "ends_closed": ends_closed,
            "labial_density": round((bilabials + 0.5 * labiodentals) / syl, 2),
            "anchor_positions": anchor_positions[:8],
        }

    @classmethod
    def compute_lip_sync_compatibility(
        cls,
        src_text: str,
        fr_text: str,
        target_duration: float,
        fr_estimated_duration: float,
    ) -> float:
        """
        Calcule un score (0..100) de compatibilité labiale et temporelle entre
        la réplique originale et l'adaptation française.
        """
        src_prof = cls.extract_labial_profile(src_text)
        fr_prof = cls.extract_labial_profile(fr_text)

        score = 82.0

        # 1. Attaque et fermeture de bouche (début/fin de phrase)
        if src_prof["starts_bilabial"] == fr_prof["starts_bilabial"]:
            score += 5.0
        if src_prof["ends_closed"] == fr_prof["ends_closed"]:
            score += 5.0
        if src_prof["starts_open"] == fr_prof["starts_open"]:
            score += 3.0

        # 2. Densité de bilabiales (P, B, M) et ouvertures vocaliques
        bilabial_diff = abs(src_prof["bilabial_count"] - fr_prof["bilabial_count"])
        if bilabial_diff == 0:
            score += 5.0
        elif bilabial_diff <= 2:
            score += 2.0
        else:
            score -= min(12.0, (bilabial_diff - 2) * 2.5)

        # 3. Cohérence temporelle des pauses internes
        src_pauses = len(re.findall(r"[,;:.!?—…]+", cls.clean_text_for_phonetics(src_text)))
        fr_pauses = len(re.findall(r"[,;:.!?—…]+", cls.clean_text_for_phonetics(fr_text)))
        if abs(src_pauses - fr_pauses) > 2:
            score -= 6.0

        # 4. Pénalité si l'adaptation déborde la fermeture de bouche finale (fin de réplique)
        if target_duration > 0.25 and fr_estimated_duration > 0.0:
            ratio = fr_estimated_duration / target_duration
            if ratio > 1.22:
                score -= min(28.0, (ratio - 1.22) * 55.0)
            elif ratio < 0.58 and target_duration >= 1.2:
                score -= min(18.0, (0.58 - ratio) * 40.0)

        return round(max(20.0, min(100.0, score)), 1)


# ==============================================================================
# 2. ANALYSE DU CONTEXTE, DES ÉMOTIONS & DU REGISTRE (SECTIONS 6, 8 & 12)
# ==============================================================================

_EMOTION_LEXICON: Dict[str, List[str]] = {
    "colère": [
        "shut up", "damn", "hell", "fuck", "fucking", "idiot", "stupid", "bastard",
        "hate", "furious", "sick of", "enough", "stop it", "get out", "how dare",
        "tais-toi", "ferme-la", "putain", "merde", "con", "connard", "abruti",
        "marre", "assez", "dégage", "hors de", "déteste", "furieux",
    ],
    "surprise": [
        "what?!", "seriously", "no way", "unbelievable", "are you kidding",
        "you're kidding", "oh my god", "wait what", "impossible", "really?!",
        "quoi ?!", "sérieux", "pas possible", "incroyable", "tu rigoles", "sans blague",
        "oh mon dieu", "attends quoi",
    ],
    "joie": [
        "awesome", "amazing", "great", "wonderful", "fantastic", "happy", "love it",
        "thank god", "yes!", "yay", "brilliant", "génial", "super", "magnifique",
        "formidable", "heureux", "content", "bravo", "ouais !",
    ],
    "tristesse": [
        "sorry", "so sorry", "miss you", "crying", "tears", "lost", "dead", "gone",
        "hurt", "alone", "forgive me", "never again", "désolé", "tellement désolé",
        "tu me manques", "pleure", "larmes", "perdu", "mort", "seul", "pardonne-moi",
    ],
    "peur": [
        "help", "scared", "afraid", "terrified", "watch out", "run!", "danger",
        "don't shoot", "please don't", "au secours", "aide-moi", "peur", "terrifié",
        "attention", "fuis", "courez", "ne tirez pas", "pitié",
    ],
    "ironie": [
        "oh really", "sure thing", "yeah right", "of course you did", "brilliant idea",
        "nice job", "congratulations", "oh vraiment", "bien sûr", "c'est ça oui",
        "belle réussite", "bravo champion",
    ],
    "sarcasme": [
        "as if", "whatever", "big deal", "shocking", "genius", "oh great",
        "ben voyons", "comme si", "sans déconner", "quel génie", "super, vraiment",
    ],
    "doute": [
        "maybe", "perhaps", "not sure", "i don't know", "do you think", "suppose",
        "wonder", "peut-être", "pas sûr", "je sais pas", "j'sais pas", "tu crois",
    ],
    "hésitation": [
        "uh", "um", "er", "well...", "i mean...", "euh", "ben...", "bah...",
        "enfin...", "disons...",
    ],
}

_FAMILIER_MARKERS = re.compile(
    r"\b(?:gonna|wanna|gotta|ain't|yeah|yep|nope|dude|bro|man|guys|hell|damn|shit|fuck|crap|"
    r"kinda|sorta|dunno|lemme|gimme|y'all|bullshit|freaking|friggin|"
    r"ouais|nan|j'sais|t'es|t'as|y'a|chuis|t'inquiète|putain|merde|bordel|mec|meuf|truc|machin|boulot|fric)\b",
    re.IGNORECASE,
)

_SOUTENU_MARKERS = re.compile(
    r"\b(?:furthermore|nevertheless|consequently|indeed|shall|whom|perhaps|certainly|majesty|"
    r"your honor|sir|madam|gentlemen|ladies|therefore|henceforth|"
    r"cependant|néanmoins|toutefois|veuillez|auriez-vous|permettez|monsieur le|madame la|Excellence|Majesté)\b",
    re.IGNORECASE,
)


class ContextAndEmotionAnalyzer:
    """
    Analyse acoustique et lexicale des émotions, intentions, registre de langue
    et relations contextuelles entre personnages (noms prononcés, tour de parole, tu/vous).
    """

    @classmethod
    def detect_emotion_and_register(
        cls,
        text: str,
        src_text: str = "",
        words: Optional[List[Dict[str, Any]]] = None,
        audio_rms: float = 0.0,
        f0_median: float = 0.0,
        f0_iqr: float = 0.0,
        spectral_flatness: float = 0.0,
        hnr_db: float = 10.0,
        scene_rms_median: float = 0.03,
    ) -> Dict[str, Any]:
        """
        Combine les indices acoustiques (énergie RMS, pitch F0, dynamique F0, souffle/chuchotement)
        et les indices lexicaux/ponctuationnels pour identifier :
        - l'émotion dominante (colère, joie, tristesse, peur, surprise, ironie, sarcasme,
          doute, hésitation, chuchotement, cri, rire, neutre)
        - l'intensité émotionnelle (0.0 .. 1.0)
        - le registre de langage (familier, courant, soutenu)
        """
        combined_text = f"{src_text or ''} {text or ''}".strip()
        low = combined_text.lower()
        cleaned = ProsodyAndLabialAnalyzer.clean_text_for_phonetics(combined_text)

        scores: Dict[str, float] = {
            "neutre": 0.35,
            "colère": 0.0,
            "joie": 0.0,
            "tristesse": 0.0,
            "peur": 0.0,
            "surprise": 0.0,
            "ironie": 0.0,
            "sarcasme": 0.0,
            "doute": 0.0,
            "hésitation": 0.0,
            "chuchotement": 0.0,
            "cri": 0.0,
            "rire": 0.0,
        }

        # 1. Indices lexicaux
        for emo, keywords in _EMOTION_LEXICON.items():
            for kw in keywords:
                if kw in low:
                    scores[emo] += 0.42

        # 2. Indices de ponctuation et tags
        if re.search(r"\b(?:haha|hehe|hihi|ahaha)\b|\(rire\)", low):
            scores["rire"] += 0.75
            scores["joie"] += 0.35
        if "?!" in combined_text or "!?" in combined_text:
            scores["surprise"] += 0.50
            scores["colère"] += 0.25
        elif "!" in combined_text:
            exclam_count = combined_text.count("!")
            scores["colère"] += 0.22 * min(3, exclam_count)
            scores["surprise"] += 0.18
            scores["cri"] += 0.15 * min(3, exclam_count)
        if "..." in combined_text or "…" in combined_text:
            scores["hésitation"] += 0.38
            scores["doute"] += 0.28
            scores["tristesse"] += 0.18
        if re.search(r"\b(\w+)\s*,\s*\1\b|\b(\w+)\.\.\.\s*\2\b", low):
            scores["hésitation"] += 0.40

        # 3. Indices acoustiques (énergie, souffle, dynamique mélodique)
        if scene_rms_median > 1e-5 and audio_rms > 1e-5:
            rel_energy = audio_rms / scene_rms_median
            if rel_energy >= 2.2:
                scores["cri"] += 0.65
                scores["colère"] += 0.40
            elif rel_energy >= 1.55:
                scores["colère"] += 0.30
                scores["surprise"] += 0.20
            elif rel_energy <= 0.38 and spectral_flatness >= 0.08:
                scores["chuchotement"] += 0.72
            elif rel_energy <= 0.48:
                scores["tristesse"] += 0.25
                scores["chuchotement"] += 0.32

        if f0_iqr >= 55.0:
            scores["surprise"] += 0.25
            scores["joie"] += 0.20
        elif 0.0 < f0_iqr <= 12.0 and audio_rms > 0 and (scene_rms_median == 0 or audio_rms <= scene_rms_median * 0.85):
            scores["tristesse"] += 0.20
            scores["sarcasme"] += 0.15

        # Sélection de l'émotion dominante
        best_emo = max(scores.items(), key=lambda kv: kv[1])
        emotion = best_emo[0] if best_emo[1] >= 0.38 else "neutre"
        intensity = round(min(1.0, max(0.2, best_emo[1])), 2)

        # Registre de langue
        if _SOUTENU_MARKERS.search(combined_text):
            register = "soutenu"
        elif _FAMILIER_MARKERS.search(combined_text):
            register = "familier"
        else:
            register = "courant"

        return {
            "emotion": emotion,
            "emotion_intensity": intensity,
            "register": register,
        }

    @classmethod
    def extract_dialogue_context(cls, phrases: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Analyse globale de la scène (Section 6) :
        - Détection des prénoms/titres prononcés en apostrophe (vocatifs)
          pour identifier à qui s'adresse une réplique ou qui se présente.
        - Détection des paires Question -> Réponse et des interruptions.
        - Détermination du registre relationnel (tutoiement vs vouvoiement).
        """
        vocative_hints: Dict[int, str] = {}
        self_intro_hints: Dict[int, str] = {}

        # Motifs d'auto-présentation ("I'm Sarah", "My name is John", "Je m'appelle Marc")
        intro_re = re.compile(
            r"\b(?:i\s+am|i'm|my\s+name\s+is|this\s+is|je\s+suis|je\s+m'appelle|moi\s+c'est)\s+([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{2,15})\b"
        )
        # Motifs d'apostrophe ("Listen, Sarah", "Hey John,", "Sarah, listen to me")
        voc_end_re = re.compile(r",\s*([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{2,15})\s*[.!?…]*$")
        voc_start_re = re.compile(r"^(?:hey|listen|wait|look|sorry|thanks|thank you|dis|écoute|attends|merci|pardon)?\s*,?\s*([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{2,15})\s*,")

        excluded_capitals = {
            "The", "This", "That", "There", "What", "When", "Where", "Why", "How", "Who",
            "Yes", "Yeah", "Nope", "Well", "Look", "Listen", "Wait", "Sorry", "Please",
            "Thank", "Thanks", "God", "Jesus", "Hell", "Damn", "Monday", "Tuesday",
            "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "Oui", "Non",
            "Mais", "Alors", "Bon", "Ben", "Bah", "Attends", "Écoute", "Regarde", "Merci",
        }

        formal_clues = 0
        informal_clues = 0

        for idx, p in enumerate(phrases):
            txt = ProsodyAndLabialAnalyzer.clean_text_for_phonetics(
                str(p.get("source_text") or p.get("text") or "")
            )
            if not txt:
                continue

            m_intro = intro_re.search(txt)
            if m_intro and m_intro.group(1) not in excluded_capitals:
                self_intro_hints[idx] = m_intro.group(1)

            m_voc_end = voc_end_re.search(txt)
            if m_voc_end and m_voc_end.group(1) not in excluded_capitals:
                vocative_hints[idx] = m_voc_end.group(1)
            else:
                m_voc_start = voc_start_re.search(txt)
                if m_voc_start and m_voc_start.group(1) not in excluded_capitals:
                    vocative_hints[idx] = m_voc_start.group(1)

            if _SOUTENU_MARKERS.search(txt):
                formal_clues += 1
            if _FAMILIER_MARKERS.search(txt):
                informal_clues += 1

        prefer_vous = formal_clues > informal_clues and formal_clues >= 1

        return {
            "self_intro_hints": self_intro_hints,
            "vocative_hints": vocative_hints,
            "prefer_vous": prefer_vous,
        }


# ==============================================================================
# 3. APPRENTISSAGE DES CORRECTIONS UTILISATEUR (SECTION 11)
# ==============================================================================

class AdaptationMemory:
    """
    Mémoire persistante d'apprentissage des préférences et corrections de l'utilisateur
    (stockée dans adaptation_memory.json).
    Ne modifie jamais silencieusement les répliques déjà validées, mais enrichit
    les futures propositions avec :
    - les remplacements lexicaux/idiomatiques appris des corrections utilisateur
    - la version préférée par défaut (synchro, doublage, fidele, courte)
    - le biais de longueur préféré (plus concis vs plus étoffé)
    """

    def __init__(self, memory_path: Optional[str] = None):
        if not memory_path:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            memory_path = os.path.join(base_dir, "adaptation_memory.json")
        self.memory_path = memory_path
        self.data: Dict[str, Any] = {
            "version": 1,
            "preferred_version_counts": {
                "synchro": 5,
                "doublage": 4,
                "fidele": 2,
                "courte": 2,
            },
            "length_bias_factor": 1.0,
            "prefer_oral_contractions": True,
            "learned_translations": {},
            "expression_replacements": {},
            "validated_segments": {},
        }
        self.load()

    def load(self) -> None:
        if os.path.isfile(self.memory_path):
            try:
                with open(self.memory_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                            self.data[k].update(v)
                        else:
                            self.data[k] = v
            except Exception:
                pass

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.memory_path)), exist_ok=True)
            with open(self.memory_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    @staticmethod
    def normalize_key(text: str) -> str:
        cleaned = ProsodyAndLabialAnalyzer.clean_text_for_phonetics(text).lower()
        return re.sub(r"\s+", " ", cleaned).strip()

    def get_preferred_default_version(self) -> str:
        counts = self.data.get("preferred_version_counts") or {}
        if not counts:
            return "synchro"
        return max(counts.items(), key=lambda kv: float(kv[1]))[0]

    def record_user_correction(
        cls_or_self,
        source_text: str,
        previous_fr_text: str,
        corrected_fr_text: str,
        selected_version: str = "synchro",
        target_duration: float = 0.0,
    ) -> None:
        if not corrected_fr_text or not corrected_fr_text.strip():
            return

        src_key = cls_or_self.normalize_key(source_text) if source_text else ""
        if src_key:
            cls_or_self.data.setdefault("learned_translations", {})[src_key] = corrected_fr_text.strip()

        if selected_version in ("fidele", "doublage", "synchro", "courte"):
            counts = cls_or_self.data.setdefault("preferred_version_counts", {})
            counts[selected_version] = int(counts.get(selected_version, 1)) + 1

        # Apprentissage du biais de longueur (si l'utilisateur raccourcit ou allonge)
        if previous_fr_text and previous_fr_text.strip() != corrected_fr_text.strip():
            prev_syl = ProsodyAndLabialAnalyzer.count_french_syllables(previous_fr_text)
            new_syl = ProsodyAndLabialAnalyzer.count_french_syllables(corrected_fr_text)
            if prev_syl > 0 and new_syl > 0:
                ratio = max(0.75, min(1.25, new_syl / float(prev_syl)))
                cur_bias = float(cls_or_self.data.get("length_bias_factor", 1.0))
                cls_or_self.data["length_bias_factor"] = round(0.85 * cur_bias + 0.15 * ratio, 3)

        cls_or_self.save()

    def apply_learned_preferences(self, source_text: str, candidate_fr: str) -> str:
        if not candidate_fr:
            return candidate_fr
        src_key = self.normalize_key(source_text) if source_text else ""
        learned_map = self.data.get("learned_translations") or {}
        if src_key and src_key in learned_map:
            return learned_map[src_key]

        out = candidate_fr
        for old_expr, new_expr in (self.data.get("expression_replacements") or {}).items():
            if old_expr and new_expr:
                out = re.sub(re.escape(old_expr), new_expr, out, flags=re.IGNORECASE)
        return out


# ==============================================================================
# 4. MOTEUR D'ADAPTATION DOUBLAGE ANGLAIS → FRANÇAIS & 4 VERSIONS (SECTIONS 1, 2, 3, 4)
# ==============================================================================

# Banque d'adaptations idiomatiques et d'expressions anglaises courantes en doublage
# Chaque entrée associe un motif regex anglais aux 4 registres d'adaptation :
# (pattern, {"fidele": ..., "doublage": ..., "synchro": ..., "courte": ...})
_IDIOMATIC_DUBBING_PATTERNS: List[Tuple[re.Pattern, Dict[str, str]]] = [
    # Exemple clé du cahier des charges : "Are you seriously telling me that you did this?"
    (
        re.compile(r"^are you seriously telling me (?:that )?you did (?:this|that)\s*\??$", re.IGNORECASE),
        {
            "fidele": "Tu me dis sérieusement que c'est toi qui as fait ça ?",
            "doublage": "Tu es sérieux ? C'est toi qui as fait ça ?",
            "synchro": "Tu me dis vraiment que c'est toi qui as fait ça ?",
            "courte": "Tu me dis vraiment que c'est toi ?",
        },
    ),
    (
        re.compile(r"^are you (?:seriously|really) telling me (?:that )?(.+?)\s*\??$", re.IGNORECASE),
        {
            "fidele": "Tu es vraiment en train de me dire que \\1 ?",
            "doublage": "Tu me dis sérieusement que \\1 ?",
            "synchro": "Tu veux vraiment me faire croire que \\1 ?",
            "courte": "Tu me dis vraiment que \\1 ?",
        },
    ),
    (
        re.compile(r"^are you kidding(?: me)?\s*\??$", re.IGNORECASE),
        {
            "fidele": "Est-ce que tu te moques de moi ?",
            "doublage": "Tu te fiches de moi ?",
            "synchro": "Tu plaisantes, là ?",
            "courte": "Tu rigoles ?",
        },
    ),
    (
        re.compile(r"^you've got to be kidding(?: me)?\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Tu dois forcément plaisanter !",
            "doublage": "Non mais tu te fiches de moi !",
            "synchro": "C'est une blague ou quoi ?!",
            "courte": "C'est une blague !",
        },
    ),
    (
        re.compile(r"^what the hell (?:is going on|is happening)(?: here)?\s*[?!.]*$", re.IGNORECASE),
        {
            "fidele": "Mais qu'est-ce qui se passe ici à la fin ?",
            "doublage": "Mais qu'est-ce qui se passe ici, bon sang ?",
            "synchro": "Qu'est-ce qui se passe ici ?!",
            "courte": "Qu'est-ce qui se passe ?!",
        },
    ),
    (
        re.compile(r"^what the hell are you doing\s*[?!.]*$", re.IGNORECASE),
        {
            "fidele": "Mais qu'est-ce que tu es en train de faire ?",
            "doublage": "Mais qu'est-ce que tu fabriques, bon sang ?",
            "synchro": "Mais qu'est-ce que tu fous là ?!",
            "courte": "Tu fais quoi, là ?!",
        },
    ),
    (
        re.compile(r"^i have no idea what you(?:'re| are) talking about\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Je n'ai aucune idée de ce dont tu parles.",
            "doublage": "Je ne vois vraiment pas de quoi tu parles.",
            "synchro": "Je vois pas du tout de quoi tu parles.",
            "courte": "Je vois pas de quoi tu parles.",
        },
    ),
    (
        re.compile(r"^i don't know what to do(?: anymore)?\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Je ne sais plus quoi faire.",
            "doublage": "Je ne sais vraiment plus quoi faire.",
            "synchro": "J'sais plus quoi faire, moi.",
            "courte": "J'sais plus quoi faire.",
        },
    ),
    (
        re.compile(r"^take it easy\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Prends les choses calmement.",
            "doublage": "Du calme, détends-toi.",
            "synchro": "Calme-toi un peu.",
            "courte": "Du calme.",
        },
    ),
    (
        re.compile(r"^give me a break\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Laisse-moi un peu respirer.",
            "doublage": "Oh, lâche-moi un peu !",
            "synchro": "Arrête ton char, va !",
            "courte": "Lâche-moi !",
        },
    ),
    (
        re.compile(r"^it's up to you\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "C'est à toi de décider.",
            "doublage": "C'est toi qui vois.",
            "synchro": "Comme tu le sens.",
            "courte": "À toi de voir.",
        },
    ),
    (
        re.compile(r"^make up your mind\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Prends enfin une décision.",
            "doublage": "Il faut que tu te décides.",
            "synchro": "Décide-toi, à la fin !",
            "courte": "Décide-toi !",
        },
    ),
    (
        re.compile(r"^we need to get out of here(?: right now| now)?\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Nous devons sortir d'ici tout de suite !",
            "doublage": "Il faut qu'on parte d'ici tout de suite !",
            "synchro": "Faut qu'on file d'ici maintenant !",
            "courte": "On se tire d'ici !",
        },
    ),
    (
        re.compile(r"^don't worry about it\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Ne t'inquiète pas pour ça.",
            "doublage": "T'en fais pas pour ça.",
            "synchro": "T'inquiète pas pour ça.",
            "courte": "T'inquiète pas.",
        },
    ),
    (
        re.compile(r"^i told you so\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Je te l'avais bien dit.",
            "doublage": "Je t'avais prévenu !",
            "synchro": "J'te l'avais bien dit !",
            "courte": "Je l'avais dit !",
        },
    ),
    (
        re.compile(r"^what are you talking about\s*\??$", re.IGNORECASE),
        {
            "fidele": "De quoi est-ce que tu parles ?",
            "doublage": "De quoi tu parles, là ?",
            "synchro": "Mais de quoi tu me parles ?",
            "courte": "Tu parles de quoi ?",
        },
    ),
    (
        re.compile(r"^i can't take (?:it|this) anymore\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Je ne peux plus supporter cette situation.",
            "doublage": "Je n'en peux vraiment plus !",
            "synchro": "J'en peux plus de tout ça !",
            "courte": "J'en peux plus !",
        },
    ),
    (
        re.compile(r"^let's get out of here\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Sortons d'ici maintenant.",
            "doublage": "Allez, on file d'ici !",
            "synchro": "Viens, on se tire d'ici !",
            "courte": "On s'en va !",
        },
    ),
    (
        re.compile(r"^you have to trust me\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Tu dois me faire confiance.",
            "doublage": "Il faut que tu me fasses confiance.",
            "synchro": "Fais-moi confiance, je t'en prie.",
            "courte": "Fais-moi confiance.",
        },
    ),
    (
        re.compile(r"^there is no way out\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Il n'y a aucune issue possible.",
            "doublage": "On n'a aucun moyen de sortir.",
            "synchro": "Y'a pas moyen de sortir d'ici.",
            "courte": "Aucune issue.",
        },
    ),
    (
        re.compile(r"^(?:(?:but|and|so)\s+)?(?:i've got|i got|i have got|i have)\s+your back\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Mais je te couvre.",
            "doublage": "Je couvre tes arrières.",
            "synchro": "Mais je couvre tes arrières.",
            "courte": "Je te couvre.",
        },
    ),
    (
        re.compile(r"^(?:it'?s\s+)?showtime\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "C'est l'heure du spectacle.",
            "doublage": "Place au spectacle !",
            "synchro": "À nous de jouer !",
            "courte": "C'est parti !",
        },
    ),
    (
        re.compile(r"^(?:and\s+)?you can take my place\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Et tu peux prendre ma place.",
            "doublage": "Et tu peux prendre la relève.",
            "synchro": "Et tu peux prendre ma place.",
            "courte": "Prends ma place.",
        },
    ),
    (
        re.compile(r"^(?:the\s+)?(?:hero killer|heroes killer|slayer of the hero|slayer of heroes)\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Le tueur de héros.",
            "doublage": "Le tueur de héros.",
            "synchro": "Le tueur de héros.",
            "courte": "Tueur de héros.",
        },
    ),
    (
        re.compile(r"^(?:the\s+)?(?:unstoppable\s+(?:hero killer|heroes killer)|slayer of the unstoppable hero)\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Le tueur de héros inarrêtable.",
            "doublage": "Le tueur de héros inarrêtable.",
            "synchro": "Le tueur de héros inarrêtable.",
            "courte": "Tueur de héros inarrêtable.",
        },
    ),
    (
        re.compile(r"^i[\s,]+the\s+big[\s.,…-]+bad[\s,]+am\s+dying\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Moi, le grand méchant, je suis en train de mourir.",
            "doublage": "Moi, le grand méchant, je meurs.",
            "synchro": "Moi, le grand méchant, je meurs.",
            "courte": "Le grand méchant meurt.",
        },
    ),
    (
        re.compile(r"^(?:the\s+)?(?:next\s+)?big[\s.,…-]+bad\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Le prochain grand méchant.",
            "doublage": "Le prochain grand méchant.",
            "synchro": "Le prochain grand méchant.",
            "courte": "Grand méchant.",
        },
    ),
    (
        re.compile(r"^(?:the\s+)?big[\s.,…-]+bad\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Le grand méchant.",
            "doublage": "Le grand méchant.",
            "synchro": "Le grand méchant.",
            "courte": "Grand méchant.",
        },
    ),
    (
        re.compile(r"^come\s+(?:to|through)\s+my\s+lair\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Venez dans mon repaire.",
            "doublage": "Venez dans mon repaire.",
            "synchro": "Rejoignez mon repaire.",
            "courte": "Dans mon repaire.",
        },
    ),
    (
        re.compile(r"^train\s+as\s+my\s+apprentice\s*[.!?]*$", re.IGNORECASE),
        {
            "fidele": "Entraînez-vous comme mon apprenti.",
            "doublage": "Devenez mon apprenti.",
            "synchro": "Entraînez-vous comme mon apprenti.",
            "courte": "Devenez mon apprenti.",
        },
    ),
    (
        re.compile(r"^will\s+you\s+answer\s+the\s+call\s*\??$", re.IGNORECASE),
        {
            "fidele": "Répondrez-vous à l'appel ?",
            "doublage": "Répondras-tu à l'appel ?",
            "synchro": "Vas-tu répondre à l'appel ?",
            "courte": "Tu réponds à l'appel ?",
        },
    ),
]

# Pré-normalisation des expressions idiomatiques anglaises avant traduction neuronale
# pour éviter que MarianMT ne les traduise mot à mot.
_EN_IDIOM_PRE_NORMALIZATIONS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\bpiece of cake\b", re.IGNORECASE), "very easy"),
    (re.compile(r"\bbreak a leg\b", re.IGNORECASE), "good luck"),
    (re.compile(r"\bhit the road\b", re.IGNORECASE), "leave now"),
    (re.compile(r"\bunder the weather\b", re.IGNORECASE), "feeling sick"),
    (re.compile(r"\bspill the beans\b", re.IGNORECASE), "tell the secret"),
    (re.compile(r"\bpulling my leg\b", re.IGNORECASE), "joking with me"),
    (re.compile(r"\bpulling your leg\b", re.IGNORECASE), "joking with you"),
    (re.compile(r"\bcut to the chase\b", re.IGNORECASE), "get to the point"),
    (re.compile(r"\bbeating around the bush\b", re.IGNORECASE), "hesitating to say it"),
    (re.compile(r"\bcall it a day\b", re.IGNORECASE), "stop for today"),
    (re.compile(r"\bon the same page\b", re.IGNORECASE), "in agreement"),
    (re.compile(r"\bout of the blue\b", re.IGNORECASE), "suddenly"),
    (re.compile(r"\bonce in a blue moon\b", re.IGNORECASE), "very rarely"),
    (re.compile(r"\bbite the bullet\b", re.IGNORECASE), "face the situation"),
    (re.compile(r"\bget cold feet\b", re.IGNORECASE), "hesitate at the last moment"),
    (re.compile(r"\blose your mind\b", re.IGNORECASE), "go crazy"),
    (re.compile(r"\blost your mind\b", re.IGNORECASE), "gone crazy"),
    (re.compile(r"\bkeep an eye on\b", re.IGNORECASE), "watch closely"),
    (re.compile(r"\bmake ends meet\b", re.IGNORECASE), "survive financially"),
    (re.compile(r"\bno big deal\b", re.IGNORECASE), "not serious"),
    (re.compile(r"\bhang in there\b", re.IGNORECASE), "hold on"),
    (re.compile(r"\bso far so good\b", re.IGNORECASE), "everything is going well"),
    (re.compile(r"\b(?:i've got|i got|have got|have|has)\s+(?:your|his|her|their)\s+back\b", re.IGNORECASE), "cover back"),
    (re.compile(r"\b(?:it's\s+)?showtime\b", re.IGNORECASE), "time for the show"),
    (re.compile(r"\bi[\s,]+the\s+big[\s.,…-]+bad[\s,]+am\s+dying\b", re.IGNORECASE), "I, the grand villain, am dying"),
    (re.compile(r"\b(?:the\s+)?(?:next\s+)?big[\s.,…-]+bad\b", re.IGNORECASE), "the next grand villain"),
    (re.compile(r"\b(?:the\s+)?big[\s.,…-]+bad\b", re.IGNORECASE), "the grand villain"),
    (re.compile(r"\bslayer of the unstoppable hero\b", re.IGNORECASE), "killer of the unstoppable hero"),
    (re.compile(r"\bhero killer\b", re.IGNORECASE), "hero hunter"),
    (re.compile(r"\bseeking glorious purpose\b", re.IGNORECASE), "seeking a glorious destiny"),
    (re.compile(r"\bdisturbing the peace prize\b", re.IGNORECASE), "prize for disturbing the peace"),
    (re.compile(r"\bi\s+(?:put|approve)\s+this\s+message\b", re.IGNORECASE), "I approve this message"),
    (re.compile(r"\bwill rise\b", re.IGNORECASE), "will conquer"),
]

# Règles de réécriture pour transformer une traduction française littérale/scolaire
# en un français oral naturel de doublage (Version 2 : Adaptée Doublage)
_NATURAL_DUBBING_REWRITES: List[Tuple[re.Pattern, str]] = [
    # Suppression des "en train de" lourds
    (re.compile(r"\b(?:tu es|t'es) sérieusement en train de me dire que\b", re.IGNORECASE), "tu me dis vraiment que"),
    (re.compile(r"\b(?:tu es|t'es) en train de me dire que\b", re.IGNORECASE), "tu me dis que"),
    (re.compile(r"\bje suis en train de\s+(\w+er)\b", re.IGNORECASE), "je suis à \\1"),
    (re.compile(r"\best-ce que tu es en train de\s+", re.IGNORECASE), "tu es vraiment à "),
    (re.compile(r"\bqu'est-ce que tu es en train de faire\b", re.IGNORECASE), "qu'est-ce que tu fabriques"),
    (re.compile(r"\bqu'est-ce que vous êtes en train de faire\b", re.IGNORECASE), "qu'est-ce que vous faites"),
    (re.compile(r"\s+en train de\s+", re.IGNORECASE), " à "),

    # Inversions littéraires fréquentes d'Opus-MT -> français oral naturel de doublage
    (re.compile(r"\bque fais-tu\b", re.IGNORECASE), "qu'est-ce que tu fais"),
    (re.compile(r"\bque faites-vous\b", re.IGNORECASE), "qu'est-ce que vous faites"),
    (re.compile(r"\bque dis-tu\b", re.IGNORECASE), "qu'est-ce que tu dis"),
    (re.compile(r"\bque dites-vous\b", re.IGNORECASE), "qu'est-ce que vous dites"),
    (re.compile(r"\bque veux-tu dire\b", re.IGNORECASE), "qu'est-ce que tu veux dire"),
    (re.compile(r"\bque voulez-vous dire\b", re.IGNORECASE), "qu'est-ce que vous voulez dire"),
    (re.compile(r"\bque veux-tu\b", re.IGNORECASE), "qu'est-ce que tu veux"),
    (re.compile(r"\bque voulez-vous\b", re.IGNORECASE), "qu'est-ce que vous voulez"),
    (re.compile(r"\bque se passe-t-il\b", re.IGNORECASE), "qu'est-ce qui se passe"),
    (re.compile(r"\boù vas-tu\b", re.IGNORECASE), "où tu vas"),
    (re.compile(r"\boù allez-vous\b", re.IGNORECASE), "où vous allez"),
    (re.compile(r"\bpourquoi as-tu\b", re.IGNORECASE), "pourquoi tu as"),
    (re.compile(r"\bpourquoi avez-vous\b", re.IGNORECASE), "pourquoi vous avez"),
    (re.compile(r"\bpourquoi fais-tu\b", re.IGNORECASE), "pourquoi tu fais"),
    (re.compile(r"\bpourquoi dis-tu\b", re.IGNORECASE), "pourquoi tu dis"),
    (re.compile(r"\bcomment as-tu\b", re.IGNORECASE), "comment tu as"),
    (re.compile(r"\bcomment peux-tu\b", re.IGNORECASE), "comment tu peux"),
    (re.compile(r"\bas-tu\b", re.IGNORECASE), "tu as"),
    (re.compile(r"\bes-tu\b", re.IGNORECASE), "tu es"),
    (re.compile(r"\bveux-tu\b", re.IGNORECASE), "tu veux"),
    (re.compile(r"\bpeux-tu\b", re.IGNORECASE), "tu peux"),
    (re.compile(r"\bsais-tu\b", re.IGNORECASE), "tu sais"),
    (re.compile(r"\bcrois-tu\b", re.IGNORECASE), "tu crois"),

    # Tournures idiomatiques et expressions orales de doublage
    (re.compile(r"\bj'ai ton dos\b", re.IGNORECASE), "je couvre tes arrières"),
    (re.compile(r"\bj'ai tes arrières\b", re.IGNORECASE), "je couvre tes arrières"),
    (re.compile(r"\bj'ai votre dos\b", re.IGNORECASE), "je couvre vos arrières"),
    (re.compile(r"\bj'ai vos arrières\b", re.IGNORECASE), "je couvre vos arrières"),
    (re.compile(r"\b(?:c'est\s+)?afficher\b", re.IGNORECASE), "place au spectacle"),
    (re.compile(r"\bc'est l'heure du spectacle\b", re.IGNORECASE), "place au spectacle !"),
    (re.compile(r"\b(?:le\s+)?(?:prochain|suivant|nouveau)\s+gros\s+homme\b", re.IGNORECASE), "le prochain grand méchant"),
    (re.compile(r"\bgros\s+homme\b", re.IGNORECASE), "grand méchant"),
    (re.compile(r"\bbig\s+bad\b", re.IGNORECASE), "grand méchant"),
    (re.compile(r"\ble\s+grand\s+mal\b", re.IGNORECASE), "le grand méchant"),
    (re.compile(r"\b(?:grand|gros)\s+méchant\s+méchant\b", re.IGNORECASE), "grand méchant"),
    (re.compile(r"\bméchant\s+méchant\b", re.IGNORECASE), "grand méchant"),
    (re.compile(r"\bgrand\s+vilain\b", re.IGNORECASE), "grand méchant"),
    (re.compile(r"\bnoble\s+dérangeant\s+le\s+prix\s+de\s+la\s+paix\b", re.IGNORECASE), "prix Nobel du trouble à l'ordre public"),
    (re.compile(r"\bprix\s+de\s+la\s+paix\s+troubl(?:ante|ée)\b", re.IGNORECASE), "prix du trouble à l'ordre public"),
    (re.compile(r"\btroublant\s+le\s+prix\s+de\s+la\s+paix\b", re.IGNORECASE), "prix du trouble à l'ordre public"),
    (re.compile(r"\b(?:la|le|du|de la|au|à la)\s+tueuse(?:\s+du|\s+de)?\s+héros\b", re.IGNORECASE), "le tueur de héros"),
    (re.compile(r"\b(?:la|le)\s+tueur(?:\s+du|\s+de)?\s+héros\b", re.IGNORECASE), "le tueur de héros"),
    (re.compile(r"\bla\s+tueur\b", re.IGNORECASE), "le tueur"),
    (re.compile(r"\bune\s+tueur\b", re.IGNORECASE), "un tueur"),
    (re.compile(r"\btueuse du héros\b", re.IGNORECASE), "tueur de héros"),
    (re.compile(r"\btueur du héros\b", re.IGNORECASE), "tueur de héros"),
    (re.compile(r"\bla terreur régnera\b", re.IGNORECASE), "la terreur va régner"),
    (re.compile(r"\bcela n'a pas d'importance\b", re.IGNORECASE), "ça n'a pas d'importance"),
    (re.compile(r"\bcela ne fait rien\b", re.IGNORECASE), "ce n'est rien"),
    (re.compile(r"\bcela\b", re.IGNORECASE), "ça"),
    (re.compile(r"\best-ce que tu vas bien\s*\?", re.IGNORECASE), "ça va ?"),
    (re.compile(r"\best-ce que vous allez bien\s*\?", re.IGNORECASE), "vous allez bien ?"),
    (re.compile(r"\bje n'ai aucune idée de\b", re.IGNORECASE), "je ne sais pas du tout"),
    (re.compile(r"\bs'il te plaît\b", re.IGNORECASE), "je t'en prie"),
    (re.compile(r"\bje suis désolé(?:e)? de\b", re.IGNORECASE), "désolé de"),
    (re.compile(r"\bnous devons\b", re.IGNORECASE), "on doit"),
    (re.compile(r"\bnous allons\b", re.IGNORECASE), "on va"),
    (re.compile(r"\bnous avons\b", re.IGNORECASE), "on a"),
    (re.compile(r"\bnous sommes\b", re.IGNORECASE), "on est"),
    (re.compile(r"\bnous pouvons\b", re.IGNORECASE), "on peut"),
    (re.compile(r"\bil faut que nous\b", re.IGNORECASE), "il faut qu'on"),
    (re.compile(r"\bqu'est-ce qui ne va pas avec toi\b", re.IGNORECASE), "qu'est-ce qui te prend"),
    (re.compile(r"\bqu'est-ce qui ne va pas chez toi\b", re.IGNORECASE), "qu'est-ce qui te prend"),
    (re.compile(r"\btu dois plaisanter\b", re.IGNORECASE), "tu plaisantes"),
    (re.compile(r"\bprends soin de toi\b", re.IGNORECASE), "fais attention à toi"),
    (re.compile(r"\bpour l'amour du ciel\b", re.IGNORECASE), "bon sang"),
    (re.compile(r"\bmon dieu\b", re.IGNORECASE), "bon sang"),
]

# Règles de condensation pour raccourcir une phrase française trop longue (Version 4 : Courte & Synchro serrée)
_CONDENSATION_REWRITES: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\best-ce que tu peux\b", re.IGNORECASE), "tu peux"),
    (re.compile(r"\best-ce que vous pouvez\b", re.IGNORECASE), "vous pouvez"),
    (re.compile(r"\best-ce que tu veux\b", re.IGNORECASE), "tu veux"),
    (re.compile(r"\best-ce que tu sais\b", re.IGNORECASE), "tu sais"),
    (re.compile(r"\best-ce que tu as\b", re.IGNORECASE), "tu as"),
    (re.compile(r"\best-ce que tu es\b", re.IGNORECASE), "tu es"),
    (re.compile(r"\best-ce que c'est\b", re.IGNORECASE), "c'est"),
    (re.compile(r"\bqu'est-ce que tu fais\b", re.IGNORECASE), "tu fais quoi"),
    (re.compile(r"\bqu'est-ce que tu veux\b", re.IGNORECASE), "tu veux quoi"),
    (re.compile(r"\bqu'est-ce que c'est que ça\b", re.IGNORECASE), "c'est quoi, ça"),
    (re.compile(r"\bqu'est-ce qui se passe\b", re.IGNORECASE), "il se passe quoi"),
    (re.compile(r"\bc'est toi qui as fait ça\b", re.IGNORECASE), "c'est toi"),
    (re.compile(r"\bje ne sais pas du tout\b", re.IGNORECASE), "j'en sais rien"),
    (re.compile(r"\bje ne sais pas\b", re.IGNORECASE), "j'sais pas"),
    (re.compile(r"\bje ne peux pas\b", re.IGNORECASE), "je peux pas"),
    (re.compile(r"\bje ne veux pas\b", re.IGNORECASE), "je veux pas"),
    (re.compile(r"\bje n'ai pas\b", re.IGNORECASE), "j'ai pas"),
    (re.compile(r"\btu n'as pas\b", re.IGNORECASE), "t'as pas"),
    (re.compile(r"\btu n'es pas\b", re.IGNORECASE), "t'es pas"),
    (re.compile(r"\bce n'est pas\b", re.IGNORECASE), "c'est pas"),
    (re.compile(r"\bil n'y a pas\b", re.IGNORECASE), "y'a pas"),
    (re.compile(r"\bil faut qu'on\b", re.IGNORECASE), "faut qu'on"),
    (re.compile(r"\bil faut que tu\b", re.IGNORECASE), "faut que tu"),
    (re.compile(r"\bne t'inquiète pas\b", re.IGNORECASE), "t'inquiète pas"),
    (re.compile(r"\btout de suite\b", re.IGNORECASE), "maintenant"),
    (re.compile(r"\bimmédiatement\b", re.IGNORECASE), "tout de suite"),
    (re.compile(r"\bsérieusement\b", re.IGNORECASE), "vraiment"),
    (re.compile(r"\babsolument\b", re.IGNORECASE), "vraiment"),
    (re.compile(r"\bcomplètement\b", re.IGNORECASE), "totalement"),
]


class DubbingAdaptationEngine:
    """
    Moteur d'adaptation dialoguée Anglais → Français et Français → Français Rythmo.
    Génère les 4 versions d'adaptation pour chaque réplique :
    - VERSION 1 — FIDÈLE (`fidele`)
    - VERSION 2 — ADAPTÉE DOUBLAGE (`doublage`)
    - VERSION 3 — SYNCHRONISATION (`synchro`)
    - VERSION 4 — COURTE (`courte`)
    """

    def __init__(self, adaptation_memory: Optional[AdaptationMemory] = None):
        self.memory = adaptation_memory or AdaptationMemory()

    @staticmethod
    def split_tags(text: str) -> Tuple[str, str, str]:
        """
        Isole les tags de début `(BO)` et de fin `(BF)` du corps de la réplique.
        """
        if not text:
            return "", "", ""
        s = text.strip()
        prefix = ""
        suffix = ""
        m_pre = re.match(r"^(\((?:BO|BF)\)\s*)+", s)
        if m_pre:
            prefix = m_pre.group(0).strip() + " "
            s = s[m_pre.end():].strip()
        m_suf = re.search(r"(\s*\((?:BO|BF)\))+$", s)
        if m_suf:
            suffix = " " + m_suf.group(0).strip()
            s = s[:m_suf.start()].strip()
        return prefix, s, suffix

    @staticmethod
    def capitalize_sentence(text: str) -> str:
        if not text:
            return ""
        s = re.sub(r"\s+", " ", text).strip()
        # Espaces insécables/typographiques français devant ? ! : ;
        s = re.sub(r"\s*([?!:;]+)", r" \1", s)
        s = re.sub(r"\s+([,.])", r"\1", s)
        s = re.sub(r"\s+", " ", s).strip()
        for idx, ch in enumerate(s):
            if ch.isalpha():
                return s[:idx] + ch.upper() + s[idx + 1:]
        return s

    @classmethod
    def pre_normalize_english_idioms(cls, en_text: str) -> str:
        """
        Prépare une variante anglaise clarifiée pour le traducteur neuronal
        lorsqu'une expression idiomatique anglaise figée est détectée.
        """
        out = en_text
        for pat, repl in _EN_IDIOM_PRE_NORMALIZATIONS:
            out = pat.sub(repl, out)
        return out

    @classmethod
    def harmonize_tu_vous(cls, fr_text: str, prefer_vous: bool = False) -> str:
        """
        Évite le mélange incohérent de 'tu' et 'vous' au sein d'une même réplique
        et applique le niveau de politesse de la scène si demandé.
        """
        if not fr_text:
            return fr_text
        has_tu = bool(re.search(r"\b(?:tu|t'es|t'as|te|toi|ton|ta|tes)\b", fr_text, re.IGNORECASE))
        has_vous = bool(re.search(r"\b(?:vous|votre|vos)\b", fr_text, re.IGNORECASE))

        out = fr_text
        # Si la phrase mélange accidentellement tu et vous ou si on préfère le tutoiement en doublage courant
        if has_tu and has_vous and not prefer_vous:
            out = re.sub(r"\bvous êtes\b", "tu es", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous avez\b", "tu as", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous allez\b", "tu vas", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous pouvez\b", "tu peux", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous voulez\b", "tu veux", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous savez\b", "tu sais", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous faites\b", "tu fais", out, flags=re.IGNORECASE)
            out = re.sub(r"\bvous dites\b", "tu dis", out, flags=re.IGNORECASE)
        return out

    @classmethod
    def make_natural_dubbing_version(
        cls,
        raw_fr: str,
        src_en: str = "",
        emotion: str = "neutre",
        register: str = "courant",
        prefer_vous: bool = False,
    ) -> str:
        """
        Transforme une traduction fidèle en VERSION 2 — ADAPTÉE DOUBLAGE :
        fluide, idiomatique et naturelle dans la bouche d'un comédien français.
        """
        out = raw_fr
        for pat, repl in _NATURAL_DUBBING_REWRITES:
            out = pat.sub(repl, out)

        out = cls.harmonize_tu_vous(out, prefer_vous=prefer_vous)

        # En registre familier ou émotion vive, allègement du 'ne' de négation rigide
        if register == "familier" or emotion in ("colère", "surprise", "peur", "cri"):
            out = re.sub(r"\bje ne sais pas\b", "je sais pas", out, flags=re.IGNORECASE)
            out = re.sub(r"\bje ne peux pas\b", "je peux pas", out, flags=re.IGNORECASE)
            out = re.sub(r"\bce n'est pas\b", "c'est pas", out, flags=re.IGNORECASE)
            out = re.sub(r"\btu n'es pas\b", "t'es pas", out, flags=re.IGNORECASE)
            out = re.sub(r"\btu n'as pas\b", "t'as pas", out, flags=re.IGNORECASE)

        # Contextes spécifiques basés sur la VO anglaise
        if src_en:
            src_low = src_en.lower()
            if "will rise" in src_low or "shall rise" in src_low:
                out = re.sub(r"\b(?:levez-vous|levez vous)\b", "s'élèvera", out, flags=re.IGNORECASE)
            if "got your back" in src_low or "have your back" in src_low:
                if re.search(r"\b(?:dos|arrières|derrière)\b", out, re.IGNORECASE):
                    out = re.sub(r"\b(?:j'ai|je tiens)\s+(?:ton\s+dos|tes\s+arrières|votre\s+dos)\b", "je couvre tes arrières", out, flags=re.IGNORECASE)
            if "showtime" in src_low:
                out = re.sub(r"\b(?:c'est\s+)?afficher\b", "place au spectacle !", out, flags=re.IGNORECASE)
            if re.search(r"\bbig[\s.,…-]+bad\b", src_low):
                out = re.sub(r"\b(?:le\s+)?(?:prochain|suivant|nouveau)\s+gros\s+homme\b", "le prochain grand méchant", out, flags=re.IGNORECASE)
                out = re.sub(r"\bgros\s+homme\b", "grand méchant", out, flags=re.IGNORECASE)
            if "hero killer" in src_low:
                out = re.sub(r"\b(?:la|le|du|de la|au|à la)\s+tueuse(?:\s+du|\s+de)?\s+héros\b", "le tueur de héros", out, flags=re.IGNORECASE)
                out = re.sub(r"\b(?:la|le)\s+tueur(?:\s+du|\s+de)?\s+héros\b", "le tueur de héros", out, flags=re.IGNORECASE)
                out = re.sub(r"\btueuse du héros\b", "tueur de héros", out, flags=re.IGNORECASE)
                out = re.sub(r"\btueur du héros\b", "tueur de héros", out, flags=re.IGNORECASE)

        # Nettoyages universels : suppression absolue de "gros homme" et "la tueur"
        out = re.sub(r"\b(?:le\s+)?(?:prochain|suivant|nouveau)\s+gros\s+homme\b", "le prochain grand méchant", out, flags=re.IGNORECASE)
        out = re.sub(r"\bgros\s+homme\b", "grand méchant", out, flags=re.IGNORECASE)
        out = re.sub(r"\bla\s+tueur(?:\s+du|\s+de)?\s+héros\b", "le tueur de héros", out, flags=re.IGNORECASE)
        out = re.sub(r"\bla\s+tueur\b", "le tueur", out, flags=re.IGNORECASE)
        out = re.sub(r"\bune\s+tueur\b", "un tueur", out, flags=re.IGNORECASE)

        return cls.capitalize_sentence(out)

    @classmethod
    def apply_gender_agreement(cls, fr_text: str, gender: str = "M") -> str:
        """
        Applique l'accord grammatical selon le genre du locuteur (M = masculin, F = féminin).
        Résout les confusions de genre fréquentes des traducteurs automatiques
        (ex: 'la tueuse' -> 'le tueur' si locuteur masculin, accords d'adjectifs ou participes).
        """
        if not fr_text:
            return fr_text
        out = fr_text
        # Nettoyage universel impératif : "la tueur" n'existe pas en français
        out = re.sub(r"\bla\s+tueur(?:\s+du|\s+de)?\s+héros\b", "le tueur de héros", out, flags=re.IGNORECASE)
        out = re.sub(r"\bla\s+tueur\b", "le tueur", out, flags=re.IGNORECASE)
        out = re.sub(r"\bune\s+tueur\b", "un tueur", out, flags=re.IGNORECASE)

        if gender not in ("M", "F"):
            return out

        if gender == "M":
            # Si le locuteur est un homme, corriger les féminisations erronées :
            out = re.sub(r"\b(?:la|le|du|de la)\s+tueuse(?:\s+du|\s+de)?\s+héros\b", "le tueur de héros", out, flags=re.IGNORECASE)
            out = re.sub(r"\bla tueuse\b", "le tueur", out, flags=re.IGNORECASE)
            out = re.sub(r"\bune tueuse\b", "un tueur", out, flags=re.IGNORECASE)
            out = re.sub(r"\bà la tueuse\b", "au tueur", out, flags=re.IGNORECASE)
            out = re.sub(r"\bde la tueuse\b", "du tueur", out, flags=re.IGNORECASE)
            # Accords adjectifs / participes à la première personne :
            out = re.sub(r"\b(?:je suis|j'suis)\s+prête\b", "je suis prêt", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+seule\b", "je suis seul", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+désolée\b", "je suis désolé", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+contente\b", "je suis content", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+ravie\b", "je suis ravi", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+fatiguée\b", "je suis fatigué", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+partie\b", "je suis parti", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+venue\b", "je suis venu", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+sûre\b", "je suis sûr", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+certaine\b", "je suis certain", out, flags=re.IGNORECASE)
        elif gender == "F":
            # Si le locuteur est une femme :
            out = re.sub(r"\ble tueur du héros\b", "la tueuse de héros", out, flags=re.IGNORECASE)
            out = re.sub(r"\ble tueur de héros\b", "la tueuse de héros", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+prêt\b", "je suis prête", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+seul\b", "je suis seule", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+désolé\b", "je suis désolée", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+content\b", "je suis contente", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+ravi\b", "je suis ravie", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+fatigué\b", "je suis fatiguée", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+parti\b", "je suis partie", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+venu\b", "je suis venue", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+sûr\b", "je suis sûre", out, flags=re.IGNORECASE)
            out = re.sub(r"\b(?:je suis|j'suis)\s+certain\b", "je suis certaine", out, flags=re.IGNORECASE)
        return cls.capitalize_sentence(out)

    @classmethod
    def make_short_version(
        cls,
        base_fr: str,
        target_syllables: int = 0,
        register: str = "courant",
    ) -> str:
        """
        Génère la VERSION 4 — COURTE :
        Condense la formulation sans jamais supprimer d'information essentielle.
        """
        out = base_fr
        for pat, repl in _CONDENSATION_REWRITES:
            out = pat.sub(repl, out)

        # Suppression des adverbes de remplissage non essentiels si la phrase reste longue
        cur_syl = ProsodyAndLabialAnalyzer.count_french_syllables(out)
        if target_syllables <= 0 or cur_syl > max(3, target_syllables - 1):
            out = re.sub(r"\b(?:en fait,\s*|à vrai dire,\s*|eh bien,\s*|écoute,\s*|dis-moi,\s*)", "", out, flags=re.IGNORECASE)
            out = re.sub(r"\s+du tout\b", "", out, flags=re.IGNORECASE)
            out = re.sub(r"\s+vraiment\b", "", out, flags=re.IGNORECASE)

        out = cls.capitalize_sentence(out)
        if not out or len(_WORD_EXTRACT_RE.findall(out)) == 0:
            return cls.capitalize_sentence(base_fr)
        return out

    @classmethod
    def expand_naturally_for_duration(
        cls,
        fr_text: str,
        src_en: str,
        target_syllables: int,
        emotion: str = "neutre",
        register: str = "courant",
        src_starts_bilabial: bool = False,
    ) -> str:
        """
        Allonge naturellement une phrase française lorsqu'elle est trop courte
        par rapport à la durée et aux mouvements de bouche de l'original (Section 1 & 2).
        Privilégie des appuis labiaux (P, B, M) si l'original commence par une bilabiale.
        """
        cur_syl = ProsodyAndLabialAnalyzer.count_french_syllables(fr_text)
        deficit = target_syllables - cur_syl
        if deficit < 2:
            return fr_text

        out = fr_text.strip()

        # 1. Dé-contraction naturelle si la phrase avait été trop contractée
        if deficit >= 2:
            out = re.sub(r"\bJ'sais pas\b", "Je ne sais vraiment pas", out)
            out = re.sub(r"\bj'sais pas\b", "je ne sais vraiment pas", out)
            out = re.sub(r"\bT'inquiète pas\b", "Ne t'inquiète surtout pas", out)
            out = re.sub(r"\bC'est pas\b", "Ce n'est vraiment pas", out)
            out = re.sub(r"\bc'est pas\b", "ce n'est vraiment pas", out)

        cur_syl = ProsodyAndLabialAnalyzer.count_french_syllables(out)
        deficit = target_syllables - cur_syl
        if deficit < 2:
            return cls.capitalize_sentence(out)

        # 2. Ajout d'un modalisateur oral naturel adapté à l'émotion et aux bilabiales
        low_out = out.lower()
        if "?" in out:
            if src_starts_bilabial and not low_out.startswith(("mais", "pardon", "ben", "bon")):
                out = f"Mais dis-moi, {out[0].lower() + out[1:]}" if len(out) > 1 else out
            elif deficit >= 3 and not low_out.startswith(("franchement", "sérieusement", "dis-moi")):
                prefix = "Franchement, " if emotion not in ("tristesse", "peur") else "Dis-moi, "
                out = prefix + (out[0].lower() + out[1:] if len(out) > 1 else out)
        else:
            if src_starts_bilabial and not low_out.startswith(("mais", "bon", "ben", "pourtant")):
                prefix = "Mais franchement, " if deficit >= 3 else "Mais "
                out = prefix + (out[0].lower() + out[1:] if len(out) > 1 else out)
            elif emotion == "colère" and not low_out.endswith("bon sang !"):
                out = re.sub(r"[.!]*$", ", bon sang !", out)
            elif emotion in ("hésitation", "doute") and not low_out.startswith(("enfin", "écoute")):
                out = "Écoute, " + (out[0].lower() + out[1:] if len(out) > 1 else out)
            elif deficit >= 3 and not low_out.startswith(("à vrai dire", "franchement", "écoute")):
                out = "À vrai dire, " + (out[0].lower() + out[1:] if len(out) > 1 else out)

        return cls.capitalize_sentence(out)

    @classmethod
    def preserve_internal_pauses_and_interruptions(cls, src_text: str, fr_text: str) -> str:
        """
        Préserve les hésitations, points de suspension et interruptions brusques (`—` / `...`)
        présents dans le dialogue original (Sections 2, 7 & 12).
        """
        if not src_text or not fr_text:
            return fr_text

        clean_src = ProsodyAndLabialAnalyzer.clean_text_for_phonetics(src_text)
        out = fr_text.strip()

        # Si l'original est interrompu en fin de phrase ("Wait, I—", "Listen to me--")
        if re.search(r"(?:—|--|-)\s*$", clean_src) and not re.search(r"(?:—|--|\.\.\.|…)\s*$", out):
            out = re.sub(r"[.!?]+\s*$", "", out) + " —"
        elif re.search(r"(?:\.\.\.|…)\s*$", clean_src) and not re.search(r"(?:\.\.\.|…)\s*$", out):
            out = re.sub(r"[.]+\s*$", "", out) + "..."

        # Si l'original commence par une hésitation ("Uh,", "Um,", "Well...")
        if re.match(r"^(?:uh|um|er)\b", clean_src, re.IGNORECASE) and not re.match(r"^(?:euh|ben|bah)\b", out, re.IGNORECASE):
            out = "Euh... " + (out[0].lower() + out[1:] if len(out) > 1 else out)

        return cls.capitalize_sentence(out)

    def generate_adaptations_for_segment(
        self,
        src_text: str,
        neural_candidates: List[str],
        duration: float,
        emotion: str = "neutre",
        register: str = "courant",
        prefer_vous: bool = False,
        source_lang: str = "en",
        speaker_gender: str = "M",
    ) -> Dict[str, Any]:
        """
        Génère les 4 versions d'adaptation pour un segment :
        - `fidele`   : VERSION 1 — FIDÈLE
        - `doublage` : VERSION 2 — ADAPTÉE DOUBLAGE
        - `synchro`  : VERSION 3 — SYNCHRONISATION
        - `courte`   : VERSION 4 — COURTE
        Calcule les scores des 7 critères pour chacune et applique le Contrôle Qualité (10 points).
        """
        prefix_tag, clean_src, suffix_tag = self.split_tags(src_text)
        src_syl = ProsodyAndLabialAnalyzer.count_syllables(clean_src, lang=source_lang)

        # Débit de référence de la réplique originale
        ref_rate = (src_syl / duration) if duration > 0.25 and src_syl > 0 else 4.6
        # Cible syllabique idéale en français pour la durée et le rythme de l'original
        length_bias = float(self.memory.data.get("length_bias_factor", 1.0))
        if duration > 0.3:
            # Équilibre entre le nombre de syllabes prononcées par l'acteur original
            # et la capacité temporelle réelle du segment sur la bande rythmo
            time_capacity_syl = max(1, round(duration * min(5.4, max(3.6, ref_rate * 1.05))))
            target_syl = max(1, round((0.60 * src_syl + 0.40 * time_capacity_syl) * length_bias))
        else:
            target_syl = max(1, round(src_syl * length_bias))

        src_labials = ProsodyAndLabialAnalyzer.extract_labial_profile(clean_src)

        # 1. Vérifier si la réplique correspond à un patron idiomatique calibré
        matched_idiom: Optional[Dict[str, str]] = None
        if source_lang.lower().startswith("en"):
            for pat, templates in _IDIOMATIC_DUBBING_PATTERNS:
                m = pat.match(clean_src.strip())
                if m:
                    matched_idiom = {}
                    for k, tpl in templates.items():
                        try:
                            expanded = m.expand(tpl)
                        except Exception:
                            expanded = tpl
                        matched_idiom[k] = self.capitalize_sentence(expanded)
                    break

        # Apprentissage par renforcement & mémoire locale d'adaptation
        learning_mgr = LearningMemoryManager.get_instance() if LearningMemoryManager else None
        learned_ref = learning_mgr.find_reference_example(clean_src) if learning_mgr else None

        # Nettoyage des candidats neuronaux (retrait des tags s'ils étaient inclus)
        cleaned_candidates: List[str] = []
        if learned_ref:
            cleaned_candidates.append(self.capitalize_sentence(learned_ref))

        for cand in (neural_candidates or []):
            _, c_body, _ = self.split_tags(cand)
            c_body = self.capitalize_sentence(c_body)
            if learning_mgr:
                c_body = learning_mgr.apply_learned_replacements(c_body)
            if c_body and c_body not in cleaned_candidates:
                cleaned_candidates.append(c_body)

        if not cleaned_candidates:
            cleaned_candidates = [self.capitalize_sentence(clean_src)]

        primary_cand = self.memory.apply_learned_preferences(clean_src, cleaned_candidates[0])

        if matched_idiom:
            v_fidele = matched_idiom["fidele"]
            v_doublage = matched_idiom["doublage"]
            v_synchro = matched_idiom["synchro"]
            v_courte = matched_idiom["courte"]
        elif not source_lang.lower().startswith("en"):
            # Français natif : la fidèle conserve exactement le parlé transcrit,
            # doublage soigne la fluidité orale, synchro ajuste le rythme, courte condense.
            v_fidele = primary_cand
            v_doublage = self.make_natural_dubbing_version(
                primary_cand, src_en="", emotion=emotion, register=register, prefer_vous=prefer_vous
            )
            v_courte = self.make_short_version(v_doublage, target_syllables=max(1, target_syl - 2), register=register)
            v_synchro = v_doublage
        else:
            # Anglais -> Français général avec multi-hypothèses et calibrage syllabique/labial
            v_fidele = self.harmonize_tu_vous(primary_cand, prefer_vous=prefer_vous)
            v_fidele = self.preserve_internal_pauses_and_interruptions(clean_src, v_fidele)

            v_doublage = self.make_natural_dubbing_version(
                v_fidele, src_en=clean_src, emotion=emotion, register=register, prefer_vous=prefer_vous
            )
            v_doublage = self.preserve_internal_pauses_and_interruptions(clean_src, v_doublage)

            v_courte = self.make_short_version(v_doublage, target_syllables=max(1, target_syl - 2), register=register)
            v_courte = self.preserve_internal_pauses_and_interruptions(clean_src, v_courte)

            # Construction d'un pool de candidats pour choisir ou synthétiser la meilleure VERSION 3 — SYNCHRONISATION
            synchro_pool: List[str] = [v_doublage, v_fidele, v_courte]
            for alt in cleaned_candidates[1:]:
                alt_nat = self.make_natural_dubbing_version(
                    alt, src_en=clean_src, emotion=emotion, register=register, prefer_vous=prefer_vous
                )
                alt_short = self.make_short_version(alt_nat, target_syllables=target_syl, register=register)
                for item in (alt, alt_nat, alt_short):
                    item_p = self.preserve_internal_pauses_and_interruptions(clean_src, item)
                    if item_p and item_p not in synchro_pool:
                        synchro_pool.append(item_p)

            # Si tous les candidats sont trop courts par rapport à la cible syllabique,
            # générer une variante étoffée naturellement
            expanded_cand = self.expand_naturally_for_duration(
                v_doublage,
                src_en=clean_src,
                target_syllables=target_syl,
                emotion=emotion,
                register=register,
                src_starts_bilabial=bool(src_labials.get("starts_bilabial")),
            )
            if expanded_cand and expanded_cand not in synchro_pool:
                synchro_pool.append(expanded_cand)

            # Choisir pour `synchro` la variante qui minimise l'écart syllabique/durée et maximise le lip-sync
            def _synchro_rank(cand_txt: str) -> float:
                est = ProsodyAndLabialAnalyzer.estimate_speaking_duration(
                    cand_txt, lang="fr", ref_syllables_per_sec=ref_rate, emotion=emotion
                )
                c_syl = est["syllables"]
                c_dur = est["estimated_duration_s"]
                syl_err = abs(c_syl - target_syl) / max(1.0, float(target_syl))
                dur_err = abs(c_dur - duration) / max(0.35, float(duration)) if duration > 0.25 else syl_err
                # Forte pénalité si la phrase déborde le temps disponible (> 1.12x)
                overflow_pen = max(0.0, (c_dur - duration * 1.08) * 35.0) if duration > 0.25 else 0.0
                lip = ProsodyAndLabialAnalyzer.compute_lip_sync_compatibility(
                    clean_src, cand_txt, duration, c_dur
                )
                pron = ProsodyAndLabialAnalyzer.analyze_pronounceability(cand_txt)["score"]
                return (100.0 - syl_err * 42.0 - dur_err * 38.0 - overflow_pen) + 0.25 * lip + 0.20 * pron

            v_synchro = max(synchro_pool, key=_synchro_rank)

            # Si `v_synchro` est encore trop longue (> target_syl + 2), on condense progressivement
            syn_syl = ProsodyAndLabialAnalyzer.count_french_syllables(v_synchro)
            if syn_syl > target_syl + 2 and ProsodyAndLabialAnalyzer.count_french_syllables(v_courte) <= syn_syl:
                v_synchro = v_courte

        # Application de l'accord grammatical selon le genre du locuteur (M/F)
        v_fidele = self.apply_gender_agreement(v_fidele, gender=speaker_gender)
        v_doublage = self.apply_gender_agreement(v_doublage, gender=speaker_gender)
        v_synchro = self.apply_gender_agreement(v_synchro, gender=speaker_gender)
        v_courte = self.apply_gender_agreement(v_courte, gender=speaker_gender)

        # Ré-attachement propre des tags de bouche `(BO)` / `(BF)` à chaque version
        raw_versions = {
            "fidele": f"{prefix_tag}{v_fidele}{suffix_tag}".strip(),
            "doublage": f"{prefix_tag}{v_doublage}{suffix_tag}".strip(),
            "synchro": f"{prefix_tag}{v_synchro}{suffix_tag}".strip(),
            "courte": f"{prefix_tag}{v_courte}{suffix_tag}".strip(),
        }

        # Évaluation détaillée de chaque version avec le moteur de scoring 7 critères + QC 10 points
        adaptations_detail: Dict[str, Dict[str, Any]] = {}
        for ver_key, ver_text in raw_versions.items():
            eval_res = QualityControlEngine.evaluate_adaptation(
                src_text=src_text,
                fr_text=ver_text,
                target_duration=duration,
                target_syllables=target_syl,
                src_syllables=src_syl,
                ref_syllables_per_sec=ref_rate,
                emotion=emotion,
                version_type=ver_key,
            )
            adaptations_detail[ver_key] = eval_res

        # Sélection intelligente de la meilleure version selon le contrôle qualité
        preferred_ver = "synchro" if source_lang.lower().startswith("en") else "fidele"
        selected_eval = adaptations_detail[preferred_ver]

        # Point 10 du Contrôle Qualité : "Une meilleure adaptation est-elle possible ?"
        if source_lang.lower().startswith("en"):
            best_ver_key = max(
                ("synchro", "doublage", "courte", "fidele"),
                key=lambda k: adaptations_detail[k]["scores"]["global_score"]
                + (2.5 if k == "synchro" else 0.0),
            )
            if (
                not selected_eval["qc"]["passed"]
                or adaptations_detail[best_ver_key]["scores"]["global_score"]
                > selected_eval["scores"]["global_score"] + 3.0
            ):
                preferred_ver = best_ver_key
                selected_eval = adaptations_detail[preferred_ver]
                selected_eval["qc"]["auto_selected_best"] = True

        return {
            "selected_version": preferred_ver,
            "selected_text": selected_eval["text"],
            "source_text": src_text,
            "source_syllables": src_syl,
            "target_syllables": target_syl,
            "syllables": selected_eval["syllables"],
            "estimated_duration": selected_eval["estimated_duration"],
            "scores": selected_eval["scores"],
            "qc": selected_eval["qc"],
            "labial_profile": selected_eval["labial_profile"],
            "adaptations": {
                k: {
                    "text": v["text"],
                    "syllables": v["syllables"],
                    "estimated_duration": v["estimated_duration"],
                    "global_score": v["scores"]["global_score"],
                }
                for k, v in adaptations_detail.items()
            },
        }


# ==============================================================================
# 5. CONTRÔLE QUALITÉ AUTOMATIQUE (10 POINTS) & SCORING INTERNE (7 CRITÈRES) (SECTIONS 10 & 14)
# ==============================================================================

class QualityControlEngine:
    """
    Évalue chaque proposition selon les 7 critères du cahier des charges (Section 14)
    et valide les 10 vérifications du Contrôle Qualité Automatique (Section 10).
    """

    @classmethod
    def evaluate_adaptation(
        cls,
        src_text: str,
        fr_text: str,
        target_duration: float,
        target_syllables: int,
        src_syllables: int,
        ref_syllables_per_sec: float,
        emotion: str = "neutre",
        speaker_confidence: float = 0.85,
        version_type: str = "synchro",
    ) -> Dict[str, Any]:
        dur_info = ProsodyAndLabialAnalyzer.estimate_speaking_duration(
            fr_text, lang="fr", ref_syllables_per_sec=ref_syllables_per_sec, emotion=emotion
        )
        pron_info = ProsodyAndLabialAnalyzer.analyze_pronounceability(fr_text)
        labial_prof = ProsodyAndLabialAnalyzer.extract_labial_profile(fr_text)

        fr_syl = dur_info["syllables"]
        est_dur = dur_info["estimated_duration_s"]

        # 1. Fidélité au sens (0..100)
        clean_src = ProsodyAndLabialAnalyzer.clean_text_for_phonetics(src_text)
        clean_fr = ProsodyAndLabialAnalyzer.clean_text_for_phonetics(fr_text)
        fidelity = 92.0
        if not clean_fr and clean_src:
            fidelity = 0.0
        else:
            # Cohérence question / exclamation / négation
            if ("?" in clean_src) != ("?" in clean_fr):
                fidelity -= 12.0
            # Si la phrase est réduite de plus de 65 % en syllabes alors que l'original est long
            if src_syllables >= 6 and fr_syl < max(2, int(src_syllables * 0.38)):
                fidelity -= 22.0
            if version_type == "fidele":
                fidelity = min(100.0, fidelity + 5.0)
            elif version_type == "courte":
                fidelity = max(72.0, fidelity - 4.0)

        # 2. Naturel en français (0..100)
        naturalness = pron_info["score"]
        if "lourdeur_en_train_de" in pron_info["issues"]:
            naturalness -= 10.0
        if version_type in ("doublage", "synchro"):
            naturalness = min(100.0, naturalness + 3.0)

        # 3. Compatibilité avec la durée (0..100)
        if target_duration > 0.25 and est_dur > 0:
            dur_ratio = est_dur / target_duration
            if 0.78 <= dur_ratio <= 1.08:
                duration_compat = 96.0 - abs(1.0 - dur_ratio) * 35.0
            elif dur_ratio > 1.08:
                # Dépasser la durée disponible est très pénalisant sur une bande rythmo
                duration_compat = max(15.0, 88.0 - (dur_ratio - 1.08) * 115.0)
            else:
                duration_compat = max(35.0, 88.0 - (0.78 - dur_ratio) * 85.0)
        else:
            duration_compat = 90.0

        # 4. Compatibilité syllabique (0..100)
        ref_syl = max(1, target_syllables or src_syllables or fr_syl)
        syl_diff = abs(fr_syl - ref_syl)
        syl_rel_err = syl_diff / float(ref_syl)
        if syl_diff <= 1:
            syllable_compat = 97.0 - syl_diff * 3.0
        else:
            syllable_compat = max(20.0, 94.0 - syl_rel_err * 75.0)

        # 5. Facilité de prononciation (0..100)
        pronounceability = pron_info["score"]

        # 6. Synchronisation labiale (0..100)
        lip_sync = ProsodyAndLabialAnalyzer.compute_lip_sync_compatibility(
            src_text=src_text,
            fr_text=fr_text,
            target_duration=target_duration,
            fr_estimated_duration=est_dur,
        )

        # 7. Cohérence émotionnelle (0..100)
        emotional_coherence = 90.0
        if emotion in ("colère", "cri", "surprise") and "!" not in fr_text and "?" not in fr_text:
            emotional_coherence -= 8.0
        if emotion == "hésitation" and "..." not in fr_text and "…" not in fr_text and "," not in fr_text:
            emotional_coherence -= 6.0

        # Score global pondéré
        global_score = (
            0.18 * fidelity
            + 0.18 * naturalness
            + 0.20 * duration_compat
            + 0.16 * syllable_compat
            + 0.10 * pronounceability
            + 0.10 * lip_sync
            + 0.08 * emotional_coherence
        )

        scores = {
            "fidelity": round(max(0.0, min(100.0, fidelity)), 1),
            "naturalness": round(max(0.0, min(100.0, naturalness)), 1),
            "duration_compatibility": round(max(0.0, min(100.0, duration_compat)), 1),
            "syllable_compatibility": round(max(0.0, min(100.0, syllable_compat)), 1),
            "pronounceability": round(max(0.0, min(100.0, pronounceability)), 1),
            "lip_sync": round(max(0.0, min(100.0, lip_sync)), 1),
            "emotional_coherence": round(max(0.0, min(100.0, emotional_coherence)), 1),
            "global_score": round(max(0.0, min(100.0, global_score)), 1),
        }

        # Les 10 vérifications du Contrôle Qualité Automatique (Section 10)
        src_pauses = len(re.findall(r"[,;:.!?—…]+", clean_src))
        fr_pauses = len(re.findall(r"[,;:.!?—…]+", clean_fr))
        checks = {
            "1_sens_fidele": scores["fidelity"] >= 70.0,
            "2_naturel_oral": scores["naturalness"] >= 72.0,
            "3_prononcabilite": scores["pronounceability"] >= 72.0,
            "4_duree_compatible": scores["duration_compatibility"] >= 68.0,
            "5_rythme_naturel": dur_info["effective_syllables_per_sec"] <= 6.8,
            "6_integration_rythmo": (target_duration <= 0.25) or (est_dur <= target_duration * 1.18),
            "7_personnage_coherent": speaker_confidence >= 0.55,
            "8_ton_emotion_respectes": scores["emotional_coherence"] >= 75.0,
            "9_pauses_respectees": abs(src_pauses - fr_pauses) <= 2,
            "10_optimisation_maximale": scores["global_score"] >= 76.0,
        }

        warnings = [k for k, ok in checks.items() if not ok]
        passed = len(warnings) <= 1 and checks["1_sens_fidele"] and checks["6_integration_rythmo"]

        return {
            "text": fr_text,
            "syllables": fr_syl,
            "estimated_duration": est_dur,
            "scores": scores,
            "labial_profile": labial_prof,
            "qc": {
                "passed": passed,
                "checks": checks,
                "warnings": warnings,
                "auto_selected_best": False,
            },
        }


# ==============================================================================
# 6. DIARISATION AVANCÉE, MÉMOIRE DES PROFILS VOCAUX & CHEVAUCHEMENTS (SECTIONS 5 & 6)
# ==============================================================================

class VocalProfileMemory:
    """
    Mémoire de session des profils vocaux détectés (Section 5).
    Permet :
    - de conserver une identité vocale cohérente pendant toute la séquence/session
    - de reconnaître un personnage qui reprend la parole plusieurs minutes plus tard
    - d'attribuer un niveau de confiance (`speaker_confidence`) à chaque réplique
    - d'utiliser `Personnage 1`, `Personnage 2`, `Personnage 3` pour les intervenants
      sans jamais attribuer arbitrairement une réplique incertaine à un profil éloigné.
    """

    def __init__(self, similarity_threshold: float = 0.60):
        self.similarity_threshold = similarity_threshold
        # speaker_id -> dict(centroid_emb, f0_median, f0_iqr, rate_median, count, name_hint)
        self.profiles: Dict[int, Dict[str, Any]] = {}
        self.next_speaker_id: int = 1

    @staticmethod
    def _l2_normalize(vec: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(vec))
        return vec / (norm + 1e-8) if norm > 1e-8 else vec

    def compute_similarity(
        self,
        emb: np.ndarray,
        f0_hz: float,
        speech_rate: float,
        profile: Dict[str, Any],
    ) -> float:
        """
        Calcule une similarité vocale multi-critères (0.0 .. 1.0) entre un segment
        et un profil vocal mémorisé (timbre + hauteur F0 + débit).
        """
        u = self._l2_normalize(emb)
        v = self._l2_normalize(profile["centroid_emb"])
        cos_sim = float(np.clip(np.dot(u, v), -1.0, 1.0))
        timbre_sim = 0.5 * (cos_sim + 1.0)

        p_f0 = float(profile.get("f0_median", 0.0))
        if f0_hz > 50.0 and p_f0 > 50.0:
            semitone_diff = abs(12.0 * math.log2(f0_hz / p_f0))
            pitch_sim = max(0.0, 1.0 - (semitone_diff / 9.5))
        else:
            pitch_sim = 0.72

        p_rate = float(profile.get("rate_median", 0.0))
        if speech_rate > 0.5 and p_rate > 0.5:
            rate_diff = abs(speech_rate - p_rate) / max(1.0, p_rate)
            rate_sim = max(0.2, 1.0 - rate_diff * 0.8)
        else:
            rate_sim = 0.78

        return float(np.clip(0.68 * timbre_sim + 0.24 * pitch_sim + 0.08 * rate_sim, 0.0, 1.0))

    def update_or_register_profile(
        self,
        speaker_id: int,
        emb: np.ndarray,
        f0_hz: float,
        speech_rate: float,
        duration: float = 1.0,
        name_hint: Optional[str] = None,
    ) -> None:
        u = self._l2_normalize(emb)
        weight = max(0.4, min(3.0, duration))
        if speaker_id not in self.profiles:
            self.profiles[speaker_id] = {
                "speaker_id": speaker_id,
                "centroid_emb": u.copy(),
                "f0_median": f0_hz if f0_hz > 50.0 else 0.0,
                "rate_median": speech_rate if speech_rate > 0.5 else 4.2,
                "total_weight": weight,
                "count": 1,
                "name_hint": name_hint,
            }
            if speaker_id >= self.next_speaker_id:
                self.next_speaker_id = speaker_id + 1
        else:
            prof = self.profiles[speaker_id]
            w_old = float(prof["total_weight"])
            w_new = w_old + weight
            prof["centroid_emb"] = self._l2_normalize((prof["centroid_emb"] * w_old + u * weight) / w_new)
            if f0_hz > 50.0:
                if prof["f0_median"] > 50.0:
                    prof["f0_median"] = (prof["f0_median"] * w_old + f0_hz * weight) / w_new
                else:
                    prof["f0_median"] = f0_hz
            if speech_rate > 0.5:
                prof["rate_median"] = (prof["rate_median"] * w_old + speech_rate * weight) / w_new
            prof["total_weight"] = w_new
            prof["count"] = int(prof["count"]) + 1
            if name_hint and not prof.get("name_hint"):
                prof["name_hint"] = name_hint

    def match_best_profile(
        self,
        emb: np.ndarray,
        f0_hz: float,
        speech_rate: float,
    ) -> Tuple[Optional[int], float]:
        if not self.profiles:
            return None, 0.0
        best_spk = None
        best_sim = -1.0
        for spk_id, prof in self.profiles.items():
            sim = self.compute_similarity(emb, f0_hz, speech_rate, prof)
            if sim > best_sim:
                best_sim = sim
                best_spk = spk_id
        return best_spk, round(float(max(0.0, best_sim)), 3)


def split_overlapping_and_interrupted_phrases(
    phrases: List[Dict[str, Any]],
    word_pitch_fn: Optional[Callable[[float, float], float]] = None,
) -> List[Dict[str, Any]]:
    """
    Détecte lorsqu'une même phrase fusionne par erreur deux locuteurs qui
    s'interrompent ou se répondent rapidement (Section 5 — Dialogue simultané).
    Isole chaque prise de parole avec ses propres timestamps.
    """
    if not phrases:
        return phrases

    refined: List[Dict[str, Any]] = []
    for p in phrases:
        words = p.get("words") or []
        if len(words) < 4:
            refined.append(p)
            continue

        split_idx: Optional[int] = None
        split_reason: Optional[str] = None

        for i in range(1, len(words)):
            prev_w = words[i - 1]
            curr_w = words[i]
            prev_txt = str(prev_w.get("word") or "").strip()
            curr_txt = str(curr_w.get("word") or "").strip()
            gap = max(0.0, float(curr_w.get("start", 0.0)) - float(prev_w.get("end", 0.0)))

            # Cas 1 : Tiret de dialogue explicite ou interruption "--" / "—" suivi d'une majuscule
            if curr_txt.startswith(("-", "—", "–")) and len(curr_txt) > 1:
                words[i]["word"] = curr_txt.lstrip("-—– ").strip() or curr_txt
                split_idx = i
                split_reason = "dialogue_dash"
                break

            # Cas 2 : Question ("?") au milieu d'un segment suivie d'une réponse immédiate
            # (ex: "Where are you going? Stop right there!")
            if prev_txt.endswith("?") and i >= 2 and (len(words) - i) >= 2:
                if word_pitch_fn is not None:
                    p1_start = float(words[0].get("start", 0.0))
                    p1_end = float(prev_w.get("end", p1_start + 0.3))
                    p2_start = float(curr_w.get("start", p1_end))
                    p2_end = float(words[-1].get("end", p2_start + 0.3))
                    f0_1 = word_pitch_fn(p1_start, p1_end)
                    f0_2 = word_pitch_fn(p2_start, p2_end)
                    if f0_1 > 50.0 and f0_2 > 50.0:
                        st_jump = abs(12.0 * math.log2(f0_2 / f0_1))
                        if st_jump >= 2.6 or gap >= 0.14:
                            split_idx = i
                            split_reason = "question_response_turn"
                            break
                elif gap >= 0.18:
                    split_idx = i
                    split_reason = "question_response_gap"
                    break

            # Cas 3 : Saut brutal de hauteur vocale (F0 >= 4.2 demi-tons) sur une fin de phrase
            if (
                word_pitch_fn is not None
                and prev_txt.endswith((".", "!", "?", "…", "—"))
                and i >= 2
                and (len(words) - i) >= 2
            ):
                p1_start = float(words[0].get("start", 0.0))
                p1_end = float(prev_w.get("end", p1_start + 0.3))
                p2_start = float(curr_w.get("start", p1_end))
                p2_end = float(words[-1].get("end", p2_start + 0.3))
                f0_1 = word_pitch_fn(p1_start, p1_end)
                f0_2 = word_pitch_fn(p2_start, p2_end)
                if f0_1 > 50.0 and f0_2 > 50.0:
                    st_jump = abs(12.0 * math.log2(f0_2 / f0_1))
                    if st_jump >= 4.2:
                        split_idx = i
                        split_reason = "f0_speaker_jump"
                        break

        if split_idx is not None and 0 < split_idx < len(words):
            w_left = words[:split_idx]
            w_right = words[split_idx:]
            txt_left = " ".join(str(w.get("word") or "").strip() for w in w_left).strip()
            txt_right = " ".join(str(w.get("word") or "").strip() for w in w_right).strip()
            if txt_left and txt_right:
                p_left = dict(p)
                p_left["start"] = round(float(w_left[0].get("start", p.get("start", 0.0))), 2)
                p_left["end"] = round(float(w_left[-1].get("end", p_left["start"] + 0.3)), 2)
                p_left["text"] = txt_left
                p_left["words"] = w_left
                p_left["force_speaker_change_after"] = True
                p_left["split_reason"] = split_reason

                p_right = dict(p)
                p_right["start"] = round(float(w_right[0].get("start", p_left["end"])), 2)
                p_right["end"] = round(float(w_right[-1].get("end", p.get("end", p_right["start"] + 0.3))), 2)
                p_right["text"] = txt_right
                p_right["words"] = w_right
                p_right["split_reason"] = split_reason

                refined.append(p_left)
                refined.append(p_right)
                continue

        refined.append(p)

    return refined


# ==============================================================================
# 7. AMÉLIORATION DE LA TRANSCRIPTION FRANÇAISE NATIVE (SECTION 7)
# ==============================================================================

_FR_ORAL_PRESERVATION_RULES: List[Tuple[re.Pattern, str]] = [
    # Préservation de la ponctuation expressive et des interjections françaises
    (re.compile(r"\boh la la\b", re.IGNORECASE), "oh là là"),
    (re.compile(r"\baie\b", re.IGNORECASE), "aïe"),
    (re.compile(r"\bs'il te plait\b", re.IGNORECASE), "s'il te plaît"),
    (re.compile(r"\bs'il vous plait\b", re.IGNORECASE), "s'il vous plaît"),
    (re.compile(r"\bpeut etre\b", re.IGNORECASE), "peut-être"),
    (re.compile(r"\bc'est a dire\b", re.IGNORECASE), "c'est-à-dire"),
    (re.compile(r"\bqu'est ce que\b", re.IGNORECASE), "qu'est-ce que"),
    (re.compile(r"\bqu'est ce qui\b", re.IGNORECASE), "qu'est-ce qui"),
    (re.compile(r"\best ce que\b", re.IGNORECASE), "est-ce que"),
]


def refine_french_native_transcription(text: str, emotion: str = "neutre") -> str:
    """
    Améliore la ponctuation, les interjections et les contractions orales
    d'une transcription française native sans jamais forcer un registre soutenu
    sur un parler familier (ex: conserve « J'sais pas », « T'inquiète », « Y'a pas »).
    """
    if not text:
        return text

    prefix_tag, body, suffix_tag = DubbingAdaptationEngine.split_tags(text)
    out = body

    for pat, repl in _FR_ORAL_PRESERVATION_RULES:
        out = pat.sub(repl, out)

    # Ponctuation expressive selon l'émotion acoustique détectée
    if emotion in ("colère", "cri", "surprise") and out.endswith("."):
        out = out[:-1] + " !"
    elif emotion == "hésitation" and out.endswith(".") and len(out.split()) <= 5:
        out = out[:-1] + "..."

    out = DubbingAdaptationEngine.capitalize_sentence(out)
    return f"{prefix_tag}{out}{suffix_tag}".strip()
