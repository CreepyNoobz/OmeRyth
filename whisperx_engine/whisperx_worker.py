"""
================================================================================
OmeRyth — Moteur de Transcription Vocale Haute Précision & Calage Rythmo
================================================================================
Ce composant Python constitue le cœur de détection vocale pour la bande rythmo.
Il orchestre :
1. L'inférence rapide via `faster-whisper` (implémentation optimisée CTranslate2
   utilisant les instructions vectorielles AVX2/AVX-512 sur CPU et Tensor Cores sur GPU).
2. Le filtrage de l'activité vocale (VAD Silero) pour éliminer les silences, bruits
   de fond et respirations parasites sans jamais amputer les syllabes d'attaque.
3. L'extraction d'horodatages précis au niveau du mot unitaire (Word Timestamps).
4. Le découpage intelligent en phrases naturelles pour le doublage avec séparateurs
   début (vert ▶) et fin (rouge ◀), respectant scrupuleusement la règle des pauses
   de 0.5 seconde.
5. La diarisation vocale acoustique : séparation automatique des personnages
   par analyse du pitch fondamental (F0), du timbre spectral (MFCCs) et de la brillance.

Fonctionne 100% hors-ligne une fois les modèles téléchargés dans whisper/cache.
================================================================================
"""

import argparse
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import re
import sys
import time
import urllib.request
import uuid
import warnings
from datetime import datetime, timezone
import numpy as np

# Outils linguistiques (mode bilingue FR/EN, VAD, traduction EN->FR) : même dossier que ce script
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import omeryth_lang as ol
import omeryth_adaptation as oa

# ─────────────────────────────────────────────────────────────────────────────
# Constantes configurables (Grille 0.1s, garde-fous syllabiques & séparateurs)
# ─────────────────────────────────────────────────────────────────────────────

GRID_STEP_SEC = 0.1
MAX_SYLLABLE_DUR_SEC = 0.18
WORD_BASE_SLACK_SEC = 0.25
MIN_WORD_MAX_DUR_SEC = 0.35
PHRASE_MAX_SYL_FACTOR_SEC = 0.30
PHRASE_MAX_BASE_SLACK_SEC = 0.60
MIN_PHRASE_GAP_SEC = 0.1
MIN_PHRASE_DUR_SEC = 0.2
INNER_PAUSE_MIN_SEC = 0.10
INNER_PUNCT_PAUSE_MIN_SEC = 0.06
INNER_MIN_INTERVAL_SEC = 0.20
INNER_DENSITY_WINDOW_SEC = 0.35
RECOVER_MIN_LEN_SEC = 0.20


def snap_tenth(t: float) -> float:
    """Arrondi half-up strict au dixième de seconde (0.1 s), float-safe (0.15 -> 0.2, 0.14 -> 0.1)."""
    val = float(Decimal(str(t)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    return 0.0 if val == 0.0 else val


def max_plausible_word_duration(word_text: str, lang: str = "en") -> float:
    """
    Durée maximale plausible d'un mot basée sur son nombre de syllabes phonétiques :
    max(MIN_WORD_MAX_DUR_SEC, MAX_SYLLABLE_DUR_SEC * syllabes + WORD_BASE_SLACK_SEC).
    """
    return ol.max_plausible_word_duration(word_text, lang)


# ─────────────────────────────────────────────────────────────────────────────
# Configuration de l'environnement d'exécution Windows
# ─────────────────────────────────────────────────────────────────────────────

# Forcer l'encodage UTF-8 sur stdout et stderr pour éviter tout plantage lié aux accents
# français sur les terminaux Windows (qui sont historiquement configurés en cp1252)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Masquer les avertissements de bas niveau (PyTorch, HuggingFace, ThreadPool)
# pour garantir que seules les lignes de protocole OmeRyth transitent sur stdout
warnings.filterwarnings("ignore")

# Détection et enregistrement de FFmpeg local dans le PATH système
ffmpeg_dir = os.path.abspath("ffmpeg")
if os.path.exists(ffmpeg_dir):
    os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ["PATH"]

# Enregistrement dynamique des bibliothèques d'exécution NVIDIA CUDA (cuBLAS, cuDNN)
# si elles sont présentes dans l'environnement Python
try:
    import site
    site_packages = site.getsitepackages() if hasattr(site, "getsitepackages") else []
    for sp in site_packages:
        nvidia_path = os.path.join(sp, "nvidia")
        if os.path.isdir(nvidia_path):
            for sub in os.listdir(nvidia_path):
                sub_dir = os.path.join(nvidia_path, sub)
                for candidate in ("bin", "lib", ""):
                    target_dir = os.path.join(sub_dir, candidate) if candidate else sub_dir
                    if os.path.isdir(target_dir) and target_dir not in os.environ["PATH"]:
                        os.environ["PATH"] = target_dir + os.pathsep + os.environ["PATH"]
                        if hasattr(os, "add_dll_directory"):
                            try:
                                os.add_dll_directory(target_dir)
                            except Exception:
                                pass
except Exception:
    pass

# Neutralisation des avertissements de privilèges de liens symboliques Windows pour HuggingFace
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"
os.environ["LOKY_MAX_CPU_COUNT"] = "4"

# ─────────────────────────────────────────────────────────
# Communication protocol with Java (stdout lines)
# ─────────────────────────────────────────────────────────

def print_progress(step: int, total: int, message: str):
    """Envoie la progression vers Java via stdout."""
    print(f"PROGRESS:{step}:{total}:{message}", flush=True)

def print_error(message: str):
    """Envoie une erreur vers Java via stdout."""
    print(f"ERROR:{message}", flush=True)

def print_info(message: str):
    """Envoie un message informatif vers Java via stdout."""
    print(f"INFO:{message}", flush=True)

def print_live_segment(seg_dict: dict):
    """Envoie un segment intermédiaire détecté en temps réel vers Java."""
    line = json.dumps(seg_dict, ensure_ascii=False)
    print(f"LIVE_SEGMENT:{line}", flush=True)

def print_segment(seg_dict: dict):
    """Envoie un segment détecté en temps réel vers Java."""
    line = json.dumps(seg_dict, ensure_ascii=False)
    print(f"SEGMENT:{line}", flush=True)

def format_timecode(seconds: float) -> str:
    """Formate des secondes en timecode HH:MM:SS.mmm."""
    if seconds < 0:
        seconds = 0.0
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int(round((seconds - int(seconds)) * 1000))
    if millis >= 1000:
        millis -= 1000
        secs += 1
        if secs >= 60:
            secs -= 60
            minutes += 1
            if minutes >= 60:
                minutes -= 60
                hours += 1
    return f"{hours:02}:{minutes:02}:{secs:02}.{millis:03}"


# ─────────────────────────────────────────────────────────
# Text cleanup, French phonetic corrections & typography
# ─────────────────────────────────────────────────────────

# Patterns for Whisper hallucination artefacts (préserve (BO) et (BF))
_BRACKET_RE = re.compile(r"\[.*?\]|\((?!BO\)|BF\)).*?\)")
_OPEN_MOUTH_ANNOTATION_RE = re.compile(
    r"[\[\(]\s*(?:rires?|soupirs?|hal[eè]tements?|essoufflements?|respirations?|souffles?|"
    r"cris?|hurlements?|pleurs?|sanglots?|toux|raclements?|b[aâ]illements?|g[eé]missements?|"
    r"laughs?|laughter|sighs?|gasps?|panting|breathing|breath|coughs?|coughing|crying|sobs?|screams?|groans?|yawns?|"
    r"bruit\s+bouche\s+ouverte|bo)\s*[\]\)]",
    re.IGNORECASE
)
_CLOSED_MOUTH_ANNOTATION_RE = re.compile(
    r"[\[\(]\s*(?:hum+|hmm+|mm+h*|grognements?|reniflements?|fredonnements?|"
    r"sniffs?|grunts?|humming|mumbles?|bruit\s+bouche\s+ferm[eé]e|bf)\s*[\]\)]",
    re.IGNORECASE
)
_CLOSED_MOUTH_TOKEN_RE = re.compile(
    r"(?:^|(?<=\s))(?:mm+h*|hm+p?f+|mh+m+|mpf+|hmpf+|pff+f*|brr+r*|grr+r*)(?=$|[\s,.!?;:…])",
    re.IGNORECASE
)
_OPEN_MOUTH_TOKEN_RE = re.compile(
    r"(?:^|(?<=\s))(?:ha+h+a+[ha]*|he+h+e+[he]*|hi+h+i+[hi]*|aa*rgh+|ugh+|atchoum)(?=$|[\s,.!?;:…])",
    re.IGNORECASE
)
# Ne cible QUE les boucles d'hallucinations dégénérées (mots répétés 3+ fois ou séquences répétées)
# Préserve intégralement les répétitions naturelles en doublage ("oui oui", "non non", "attends attends", "très très", etc.)
_REPEATED_WORD_LOOP_RE = re.compile(r"\b(\w{2,})\b(?:[\s,.!?;:…—–-]+(?:\1\b)){2,}", re.IGNORECASE)
_REPEATED_PHRASE_LOOP_RE = re.compile(r"\b(\w{2,}(?:[\s,.!?;:…—–-]+\w+){1,4})\b(?:[\s,.!?;:…—–-]+(?:\1\b)){2,}", re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"  +")

FRENCH_PHONETIC_CORRECTIONS = [
    (re.compile(r"\bla\s+tête\s+d['’]homme\b", re.IGNORECASE), "la tête de oim"),
    (re.compile(r"\bla\s+tête\s+de\s+homme\b", re.IGNORECASE), "la tête de oim"),
    (re.compile(r"\bla\s+tête\s+d['’]oim\b", re.IGNORECASE), "la tête de oim"),
    (re.compile(r"\bla\s+tête\s+d['’]oit\b", re.IGNORECASE), "la tête de oit"),
    (re.compile(r"\bla\s+tête\s+de\s+ouam\b", re.IGNORECASE), "la tête de oim"),
    # Salutations & expressions urbaines / familières
    (re.compile(r"\b[Dd]io les gens\b", re.IGNORECASE), "Yo les gens"),
    (re.compile(r"\byo les Jean\b", re.IGNORECASE), "Yo les gens"),
    (re.compile(r"\b(y['’]?a\s+)?salam\s+elle\s+est\s+comme\b", re.IGNORECASE), "salam aleykoum"),
    (re.compile(r"\bsalam\s+al[eé]y?k[ou]+m\b", re.IGNORECASE), "salam aleykoum"),
    (re.compile(r"\bal[eé]y?k[ou]+m\s+salam\b", re.IGNORECASE), "aleykoum salam"),
    (re.compile(r"\b(insulter|insulte|insulté|insultais|insultait|insulterai|insultera)\s+des\s+mers\b", re.IGNORECASE), r"\1 des mères"),
    (re.compile(r"\b(niquer|nique|niqué)\s+des\s+mers\b", re.IGNORECASE), r"\1 des mères"),
    (re.compile(r"\bbaise\s+des\s+mers\b", re.IGNORECASE), "baise des mères"),
    # Reconstruction des contractions françaises détachées (avec espaces éventuels avant/après apostrophe)
    (re.compile(r"\b([cCdDjJlLmMntTsqQ]|qu|Qu)\s+['’]\s*(\w+)", re.IGNORECASE), r"\1'\2"),
    (re.compile(r"\b([Tt])\s*['’]\s*([aA]s?)\b"), r"t'as"),
    (re.compile(r"\b([Jj])\s*['’]\s*([aA]i)\b"), r"j'ai"),
    (re.compile(r"\b([Cc])\s*['’]\s*([eE]st)\b"), r"c'est"),
    (re.compile(r"\b([Cc])\s*['’]\s*([eéEÉ]tait)\b"), r"c'était"),
    (re.compile(r"\b([Dd])\s*['’]\s*accord\b", re.IGNORECASE), "d'accord"),
    (re.compile(r"\b([Qq]u)\s*['’]\s*est[- ]ce\s+que\b", re.IGNORECASE), "qu'est-ce que"),
    (re.compile(r"\b([Qq]u)\s*['’]\s*on\b", re.IGNORECASE), "qu'on"),
    (re.compile(r"\b([Dd])\s*['’]\s*un\b", re.IGNORECASE), "d'un"),
    (re.compile(r"\b([Dd])\s*['’]\s*une\b", re.IGNORECASE), "d'une"),
    (re.compile(r"\b([Ss])\s*['’]\s*il\s+te\s+pla[iî]t\b", re.IGNORECASE), "s'il te plaît"),
    (re.compile(r"\b([Ss])\s*['’]\s*il\s+vous\s+pla[iî]t\b", re.IGNORECASE), "s'il vous plaît"),
    (re.compile(r"\b([Ss])\s*['’]\s*il\b", re.IGNORECASE), "s'il"),
    # Rectification des confusions acoustiques fréquentes de Whisper en français oral/doublage :
    # "je te blague" / "j'te blague" / "je te plaque" -> "s'te plaît" (ou "s'il te plaît")
    (re.compile(r"\b(?:je\s+te|j['’]?\s*te|jte)\s+blagues?\b", re.IGNORECASE), "s'te plaît"),
    (re.compile(r"\b(?:je\s+te|j['’]?\s*te|jte)\s+plaques?\b", re.IGNORECASE), "s'te plaît"),
    (re.compile(r"\b(?:s['’]?\s*te|ste)\s+pla[iî]t\b", re.IGNORECASE), "s'te plaît"),
    (re.compile(r"\b(?:s['’]?\s*te|ste)\s+pla[iî]s\b", re.IGNORECASE), "s'te plaît"),
    (re.compile(r"\b(?:s['’]?\s*il|sil)\s+te\s+pla[iî]s\b", re.IGNORECASE), "s'il te plaît"),
    # "je t'en parie" / "j't'en parie" -> "je t'en prie" / "j't'en prie"
    (re.compile(r"\b(?:j['’]?\s*t['’]?|jt['’]?)\s*en\s+parie?s?\b", re.IGNORECASE), "j't'en prie"),
    (re.compile(r"\bje\s+t['’]?\s*en\s+parie?s?\b", re.IGNORECASE), "je t'en prie"),
    (re.compile(r"\b(?:jt|j['’]t)['’]?\s*en\s+pri[eèé]s?\b", re.IGNORECASE), "j't'en prie"),
    (re.compile(r"\bjten\s+prie\b", re.IGNORECASE), "j't'en prie"),
    (re.compile(r"\bje\s+t['’]?\s*en\s+paris?\b", re.IGNORECASE), "je t'en prie"),
    (re.compile(r"\b(?:j['’]?\s*t['’]?|jt['’]?)\s*en\s+paris?\b", re.IGNORECASE), "j't'en prie"),
    (re.compile(r"\bje\s+vous\s+en\s+parie?s?\b", re.IGNORECASE), "je vous en prie"),
    (re.compile(r"\bvous\s+en\s+parie?s?\b", re.IGNORECASE), "vous en prie"),
    # Expressions orales et béquilles de langage
    (re.compile(r"\bc['’]\s*est\s+en\s+f[eê]te\b", re.IGNORECASE), "c'est en fait"),
    (re.compile(r"(^|[,;:\s])en\s+f[eê]te([,;:\s.!?]|$)", re.IGNORECASE), r"\1en fait\2"),
    (re.compile(r"(^|[,;:\s])aux?\s+f[eê]tes([,;:\s.!?]|$)", re.IGNORECASE), r"\1au fait\2"),
    (re.compile(r"\bt['’]\s*inqui[eèé]te?s?\s+pas\b", re.IGNORECASE), "t'inquiète pas"),
    (re.compile(r"\bt['’]\s*inqui[eèé]te?s?\b(?=[\s,.;!?]|$)", re.IGNORECASE), "t'inquiète"),
    (re.compile(r"\b(?:ch[eéè]s?|j['’]?sais)\s+pas\b", re.IGNORECASE), "j'sais pas"),
    (re.compile(r"\bqu['’]\s*est[- ]ce\s+t['’]\s*as\b", re.IGNORECASE), "qu'est-ce que t'as"),
    (re.compile(r"\bqu['’]\s*est[- ]ce\s+tu\s+fais\b", re.IGNORECASE), "qu'est-ce que tu fais"),
    (re.compile(r"\b(?:y['’]?\s*a|il\s+y\s+a)\s+pas\s+d['’]\s*quoi\b", re.IGNORECASE), "y a pas de quoi"),
    (re.compile(r"\bd['’]\s*t['’]\s*façon\b", re.IGNORECASE), "de toute façon"),
    (re.compile(r"\bd['’]\s*façon\b", re.IGNORECASE), "de toute façon"),
    (re.compile(r"\btout\s+a\s+l['’]\s*heure\b", re.IGNORECASE), "tout à l'heure"),
    (re.compile(r"\btout\s+a\s+fait\b", re.IGNORECASE), "tout à fait"),
    (re.compile(r"\ba\s+peu\s+pr[eèé]s?\b", re.IGNORECASE), "à peu près"),
    (re.compile(r"\ba\s+tous\s+les\s+coups\b", re.IGNORECASE), "à tous les coups"),
    (re.compile(r"\b([Ll])\s*['’]\s*entends?\b", re.IGNORECASE), "l'entends"),
    (re.compile(r"\b([Ee]t)\s+uhm\b", re.IGNORECASE), "Et euh"),
    # Mots français articulés / syllabes découpées sur plusieurs temps
    (re.compile(r"\bou\s+bli\s*[eéè](e?s?)\b", re.IGNORECASE), r"oublié\1"),
    (re.compile(r"\bou\s+bli\b", re.IGNORECASE), "oubli"),
    (re.compile(r"\bta\s+m[eèé]\s*re\b", re.IGNORECASE), "ta mère"),
    (re.compile(r"\bma\s+m[eèé]\s*re\b", re.IGNORECASE), "ma mère"),
    (re.compile(r"\bsa\s+m[eèé]\s*re\b", re.IGNORECASE), "sa mère"),
    (re.compile(r"\bton\s+p[eèé]\s*re\b", re.IGNORECASE), "ton père"),
    (re.compile(r"\bmon\s+p[eèé]\s*re\b", re.IGNORECASE), "mon père"),
    (re.compile(r"\bm[eèé]\s+re(s)?\b", re.IGNORECASE), r"mère\1"),
    (re.compile(r"\bp[eèé]\s+re(s)?\b", re.IGNORECASE), r"père\1"),
    (re.compile(r"\bfr[eèé]\s+re(s)?\b", re.IGNORECASE), r"frère\1"),
    (re.compile(r"\bat\s+tends?\b", re.IGNORECASE), "attends"),
    (re.compile(r"\bre\s+gar\s+de(r?)\b", re.IGNORECASE), r"regarde\1"),
    (re.compile(r"\bpour\s+quoi\b", re.IGNORECASE), "pourquoi"),
    (re.compile(r"\bpar\s+ce\s+que\b", re.IGNORECASE), "parce que"),
    (re.compile(r"\bmain\s+te\s+nant\b", re.IGNORECASE), "maintenant"),
    (re.compile(r"\b([dD])\s*['’]\s*au\s*jourd['’]?\s*hui\b", re.IGNORECASE), r"\1'aujourd'hui"),
    (re.compile(r"\b([dD])\s+au\s*jourd['’]?\s*hui\b", re.IGNORECASE), r"\1'aujourd'hui"),
    (re.compile(r"(?<![dD])['’]?\bau\s*jourd['’]?\s*hui\b", re.IGNORECASE), "aujourd'hui"),
    (re.compile(r"\baujourd\s*['’]?\s*hui\b", re.IGNORECASE), "aujourd'hui"),
    (re.compile(r"(^|\s)['’]\s*(aujourd'hui|d'aujourd'hui)\b", re.IGNORECASE), r"\1\2"),
    (re.compile(r"\btou\s+jours\b", re.IGNORECASE), "toujours"),
    (re.compile(r"\bvrai\s+ment\b", re.IGNORECASE), "vraiment"),
    (re.compile(r"\bcom\s+pren\s+dre\b", re.IGNORECASE), "comprendre"),
    (re.compile(r"\bbon\s+jour\b", re.IGNORECASE), "bonjour"),
    (re.compile(r"\bbon\s+soir\b", re.IGNORECASE), "bonsoir"),
    (re.compile(r"\bdé\s+so\s+l[eé]\b", re.IGNORECASE), "désolé"),
    (re.compile(r"\bab\s+so\s+lu\s+ment\b", re.IGNORECASE), "absolument"),
    (re.compile(r"\bquel\s+qu['’]\s*un\b", re.IGNORECASE), "quelqu'un"),
    # Réparer les '?' parasites introduits par de mauvais encodages sur les accents
    (re.compile(r"(^|\s)\?\s*tous\b", re.IGNORECASE), r"\1à tous"),
    (re.compile(r"(^|\s)\?\s*chaque\b", re.IGNORECASE), r"\1à chaque"),
    (re.compile(r"(^|\s)\?\s*moi\b", re.IGNORECASE), r"\1à moi"),
    (re.compile(r"(^|\s)\?\s*lui\b", re.IGNORECASE), r"\1à lui"),
    (re.compile(r"(^|\s)\?\s*vous\b", re.IGNORECASE), r"\1à vous"),
    (re.compile(r"(^|\s)\?\s*eux\b", re.IGNORECASE), r"\1à eux"),
    # Homophones et expressions idiomatiques fréquentes en doublage
    (re.compile(r"\b(j['’]ai|tu\s+as|il\s+a|elle\s+a|on\s+a|nous\s+avons|vous\s+avez|ils\s+ont|elles\s+ont)\s+hubo\b", re.IGNORECASE), r"\1 eu beau"),
    (re.compile(r"\b(eu\s+beau\s+)cherch[eé]\b", re.IGNORECASE), r"\1chercher"),
    (re.compile(r"\bins[eé]portable(s?)\b", re.IGNORECASE), r"insupportable\1"),
    (re.compile(r"\btsubaru\b", re.IGNORECASE), "Subaru"),
    (re.compile(r"\bje\s+vois\s+pas\s+encore\s+qu['’]il\b", re.IGNORECASE), "je vois pas en quoi il"),
    (re.compile(r"\baide[- ]toi\s+(?:arr[eê]te\s+)?de\s+te\s+foutre\b", re.IGNORECASE), "arrête de te foutre"),
    (re.compile(r"\bfoutre\s+de\s+gueule\b", re.IGNORECASE), "foutre de ma gueule"),
    (re.compile(r"\bd[îi]le[- ]moi\b", re.IGNORECASE), "dis-le-moi"),
    (re.compile(r"\bl['’]\s*ajfu?\b", re.IGNORECASE), "la JFU"),
    (re.compile(r"\ben\s+s['’]audressant\b", re.IGNORECASE), "en se dressant"),
    (re.compile(r"\bmon\s+standait\b", re.IGNORECASE), "mon stand est"),
    (re.compile(r"\bmon\s+stord\b", re.IGNORECASE), "mon stand"),
    (re.compile(r"\ble\s+juge\s+mort\b", re.IGNORECASE), "le jugement"),
    (re.compile(r"\bliquifi([eéaè][a-z]*)\b", re.IGNORECASE), r"liquéfi\1"),
    (re.compile(r"\bde\s+rôtir?\s+de\s+ses\s+flammes\b", re.IGNORECASE), "de rôtir de ses flammes"),
]

_PROMPT_LEAK_WORDS = {
    "transcription", "transcription.", "transcription...", "transcription :",
    "transcription fidèle", "transcription fidele", "transcription automatique",
    "transcription whisper", "transcription whisperx", "bande rythmo", "doublage",
    "conserver impérativement", "bégaiements exacts", "sous-titres", "sous-titrage",
    "sous-titres réalisés", "amara.org"
}
_PROMPT_LEAK_PREFIX_RE = re.compile(
    r"^(?:transcription(?:\s+(?:fid[eèé]le|automatique|whisperx?))?|bande\s+rythmo|doublage|sous-titres?(?:\s+r[eé]alis[eé]s?.*)?)\s*[:\.\-–—]?\s*",
    re.IGNORECASE
)

def clean_text(raw: str, lang: str = "fr") -> str:
    """
    Nettoie et formate le texte transcrit pour une lisibilité maximale
    sur la bande rythmo (sans artéfacts, avec accents, ponctuation propre et repères (BO)/(BF)).
    """
    text = raw.strip()
    if not text:
        return ""

    # 1. Convertir les annotations d'émotions / bruits vocaux en (BO) ou (BF), puis supprimer les annotations parasites [Musique], etc.
    text = _OPEN_MOUTH_ANNOTATION_RE.sub(" (BO) ", text)
    text = _CLOSED_MOUTH_ANNOTATION_RE.sub(" (BF) ", text)
    text = _BRACKET_RE.sub("", text).strip()

    # 1b. Éliminer toute fuite accidentelle de métadonnées ou de consignes de prompt
    text = _PROMPT_LEAK_PREFIX_RE.sub("", text).strip()
    norm_leak = re.sub(r"[^\w\s]", "", text).lower().strip()
    if norm_leak in _PROMPT_LEAK_WORDS or norm_leak == "transcription" or "amaraorg" in re.sub(r"[^\w]", "", text).lower():
        return ""
    for leak in ["transcription fidèle", "conserver impérativement", "bégaiements exacts", "sous-titres réalisés par", "amara.org"]:
        text = re.sub(rf"(?:^|\b){re.escape(leak)}(?:\b|$)", "", text, flags=re.IGNORECASE)

    # 2. Supprimer les boucles d'hallucination réelles Whisper (>= 3 mots ou >= 3 phrases)
    def _clean_word_loop_match(m):
        w = m.group(1)
        full = m.group(0)
        count = len(re.findall(rf"\b{re.escape(w)}\b", full, flags=re.IGNORECASE))
        if count >= 3:
            return w if count >= 4 else f"{w} {w}"
        return full

    text = _REPEATED_WORD_LOOP_RE.sub(_clean_word_loop_match, text)
    text = _REPEATED_PHRASE_LOOP_RE.sub(r"\1", text)

    # 2b. Convertir les onomatopées non-verbales explicites (soupirs, grognements bouche fermée/ouverte) en (BO) / (BF)
    text = _CLOSED_MOUTH_TOKEN_RE.sub("(BF)", text)
    text = _OPEN_MOUTH_TOKEN_RE.sub("(BO)", text)
    text = re.sub(r"\(bo\)", "(BO)", text, flags=re.IGNORECASE)
    text = re.sub(r"\(bf\)", "(BF)", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:\(BO\)\s*){2,}", "(BO) ", text)
    text = re.sub(r"(?:\(BF\)\s*){2,}", "(BF) ", text)

    # 3. Normaliser les espaces multiples
    text = _MULTI_SPACE_RE.sub(" ", text).strip()

    # 4. Corrections phonétiques et rétablissement des accents français
    if lang.startswith("fr"):
        for pattern, repl in FRENCH_PHONETIC_CORRECTIONS:
            text = pattern.sub(repl, text)

        # Raccordement des traits d'union français (qu'est-ce, est-ce, dis-moi, peut-être...)
        text = re.sub(r"\s+-\s*(ce|tu|il|elle|ils|elles|on|vous|nous|je|moi|toi|lui|leur|y|en)\b", r"-\1", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(qu['’]est|est)\s*-\s*ce\b", r"\1-ce", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(peut)\s*-\s*(être)\b", r"\1-\2", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(rendez)\s*-\s*(vous)\b", r"\1-\2", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(celui|celle|ceux|celles)\s*-\s*(ci|là)\b", r"\1-\2", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(dis|dites)\s*-\s*(moi|lui|leur|nous)\b", r"\1-\2", text, flags=re.IGNORECASE)
        text = re.sub(r"\b(vas|allez)\s*-\s*(y)\b", r"\1-\2", text, flags=re.IGNORECASE)

        # Typographie française : un espace propre avant ? ! : ;
        text = re.sub(r"\s*([?!:;])", r" \1", text)
        # Pas d'espace avant virgule et point
        text = re.sub(r"\s*([,.])", r"\1", text)
        # Nettoyage des apostrophes isolées en début de mot (ex: 'aujourd ou 'hui)
        text = re.sub(r"(^|\s)['’](\w+)", r"\1\2", text)

    # 5. Points de suspension normalisés
    text = text.replace("...", "…")
    text = re.sub(r"\.{2,}", "…", text)

    # 6. Guillemets français alternés (« ouvrants et » fermants)
    quote_parts = text.split('"')
    if len(quote_parts) > 1:
        reconstructed = []
        for q_idx, part in enumerate(quote_parts):
            reconstructed.append(part)
            if q_idx < len(quote_parts) - 1:
                reconstructed.append("« " if q_idx % 2 == 0 else " »")
        text = "".join(reconstructed)

    # 7. Suppression des symboles musicaux ou de bruit isolés (♪, ♫, *, _, #)
    text = re.sub(r"[♪♫\*_~#\^]+", " ", text)

    # 8. Première lettre en majuscule
    if text and text[0].islower():
        text = text[0].upper() + text[1:]

    # 9. Nettoyer les espaces résiduels
    text = _MULTI_SPACE_RE.sub(" ", text).strip()

    # 10. Si le texte ne contient aucune lettre ni aucun chiffre, ce n'est pas une phrase valable
    if not any(c.isalnum() for c in text):
        return ""

    return text


# ─────────────────────────────────────────────────────────
# Phrase Segmentation & Acoustic Pause Detection (0.5s Check)
# ─────────────────────────────────────────────────────────

def load_audio(audio_path: str):
    """Charge le signal audio 16kHz mono sous forme de tableau numpy float32."""
    import numpy as np
    try:
        import soundfile as sf
        data, sr = sf.read(audio_path, dtype="float32")
        if data.ndim > 1:
            data = np.mean(data, axis=1)
        return data, sr
    except Exception:
        pass
    try:
        import wave
        with wave.open(audio_path, "rb") as wf:
            sr = wf.getframerate()
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
            if sw == 2:
                data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            elif sw == 4:
                data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
            else:
                data = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) / 128.0 - 1.0
            if n_ch > 1:
                data = data.reshape(-1, n_ch).mean(axis=1)
            return data, sr
    except Exception:
        pass
    try:
        import subprocess
        ffmpeg_bin = "ffmpeg"
        local_ffmpeg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ffmpeg", "ffmpeg.exe")
        if os.path.isfile(local_ffmpeg):
            ffmpeg_bin = local_ffmpeg
        cmd = [ffmpeg_bin, "-threads", "0", "-i", audio_path, "-vn", "-sn", "-dn", "-ar", "16000", "-ac", "1", "-f", "f32le", "-"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = proc.communicate()
        if proc.returncode == 0 and len(out) >= 4:
            data = np.frombuffer(out, dtype=np.float32)
            return data, 16000
    except Exception:
        pass
    return np.zeros(16000, dtype=np.float32), 16000


def get_voice_band_audio(audio, sr: int = 16000):
    """
    Extrait la bande fréquentielle fondamentale et harmonique de la voix humaine (180-3800 Hz)
    pour rejeter les ronflements graves (<180 Hz) et souffles/sifflements aigus (>3800 Hz).
    """
    if audio is None or len(audio) == 0 or sr <= 0:
        return audio
    try:
        import scipy.signal as signal
        nyq = sr / 2.0
        low = max(80.0, min(180.0, nyq * 0.8))
        high = max(low + 200.0, min(3800.0, nyq * 0.94))
        sos = signal.butter(3, [low, high], btype="bandpass", fs=sr, output="sos")
        return signal.sosfiltfilt(sos, audio).astype(np.float32)
    except Exception:
        return audio


def get_speech_envelope_audio(audio, sr: int = 16000):
    """
    Extrait la bande complète de la parole articulée (160-7200 Hz : formants + consonnes fricatives/plosives)
    en éliminant les basses fréquences parasites (bruit de salle, musique grave, pop micro < 160 Hz).
    """
    if audio is None or len(audio) == 0 or sr <= 0:
        return audio
    try:
        import scipy.signal as signal
        nyq = sr / 2.0
        low = max(80.0, min(160.0, nyq * 0.8))
        high = max(low + 400.0, min(7200.0, nyq * 0.95))
        sos = signal.butter(3, [low, high], btype="bandpass", fs=sr, output="sos")
        return signal.sosfiltfilt(sos, audio).astype(np.float32)
    except Exception:
        return audio


def classify_mouth_noise_bo_bf(audio_data, start_sec: float, end_sec: float, sr: int = 16000, hint_text: str = "") -> str:
    """
    Classifie un bruit vocal non-verbal / émotionnel en :
    - '(BO)' : Bruit Bouche Ouverte (soupir, respiration, halètement, rire, cri, bâillement, toux, râle ouvert)
    - '(BF)' : Bruit Bouche Fermée (hum, mmh, grognement bouche fermée, reniflement, souffle labial pff/mpf)
    Combine l'indice textuel (si non-ambigu) et l'analyse spectrale (ratio d'énergie nasale basse 90-500 Hz
    vs formants ouverts et souffle 550-5500 Hz + centroïde spectral).
    """
    h_clean = re.sub(r"[^\w]", "", (hint_text or "")).lower()
    if h_clean in ("bf", "bruitbouchefermee"):
        return "(BF)"
    if h_clean in ("bo", "bruitboucheouverte"):
        return "(BO)"
    if re.fullmatch(r"(?:mm+h*|hm+p?f*|mh+m*|uhm+|hum+|mpf+|hmpf+|pff+f*|brr+r*|grr+r*)", h_clean):
        return "(BF)"
    if re.fullmatch(r"(?:ha+h+a+[ha]*|he+h+e+[he]*|hi+h+i+[hi]*|aa*rgh+|ugh+|ouf+|aie|aïe|ouh+)", h_clean):
        return "(BO)"

    if audio_data is not None and len(audio_data) > 0 and sr > 0 and end_sec > start_sec:
        s_idx = max(0, int(start_sec * sr))
        e_idx = min(len(audio_data), int(end_sec * sr))
        chunk = audio_data[s_idx:e_idx]
        if len(chunk) >= int(sr * 0.03):
            chunk = chunk - float(np.mean(chunk))
            win = np.hanning(len(chunk))
            spec = np.abs(np.fft.rfft(chunk * win)) ** 2
            freqs = np.fft.rfftfreq(len(chunk), 1.0 / sr)
            total_e = float(np.sum(spec[(freqs >= 80) & (freqs <= 6500)])) + 1e-12
            closed_band_e = float(np.sum(spec[(freqs >= 90) & (freqs <= 500)]))
            open_band_e = float(np.sum(spec[(freqs >= 550) & (freqs <= 5500)]))
            mag = np.sqrt(spec)
            centroid = float(np.sum(freqs * mag) / (np.sum(mag) + 1e-12))
            # Un son bouche fermée (murmure nasal, hum, grognement lèvres closes) concentre > 62% de son énergie
            # sous 500 Hz avec un centroïde spectral bas (< 680 Hz).
            if (closed_band_e / total_e) >= 0.62 and centroid < 680.0 and closed_band_e > open_band_e * 1.4:
                return "(BF)"
            return "(BO)"

    return "(BO)"


# Sons d'hésitation ou souffles courts parfois hallucinés par Whisper dans le silence complet
_PHANTOM_SHORT_INTERJECTIONS = {
    "eh", "euh", "euuh", "euhh", "uh", "um", "er", "hum", "mmh", "mh", "hm"
}


def filter_hallucinated_and_classify_emotional_words(words: list, audio_data, sr: int = 16000) -> list:
    """
    1. Élimine uniquement les hallucinations fantômes d'hésitation ('eh', 'euh', 'uh', 'mmh')
       posées par Whisper dans un silence acoustique quasi total.
    2. Convertit les onomatopées non-verbales explicites en '(BO)' ou '(BF)' sans jamais
       altérer les vrais mots du dialogue.
    """
    if not words:
        return []
    if audio_data is None or len(audio_data) == 0 or sr <= 0:
        return words

    voice_band = get_voice_band_audio(audio_data, sr=sr)
    total_samples = len(voice_band)
    total_dur = total_samples / float(sr)

    word_voice_rms_list = []
    for w in words:
        ws = max(0.0, float(w.get("start", 0.0)))
        we = min(total_dur, float(w.get("end", ws + 0.08)))
        s_i, e_i = int(ws * sr), int(we * sr)
        if e_i > s_i + 16:
            r_val = float(np.sqrt(np.mean(voice_band[s_i:e_i] ** 2)))
            if len(norm_word(w.get("word", ""))) >= 3:
                word_voice_rms_list.append(r_val)

    ref_speech_rms = float(np.median(word_voice_rms_list)) if word_voice_rms_list else 0.025
    global_floor = float(np.percentile(np.abs(voice_band), 20)) if total_samples > 0 else 0.001

    filtered = []
    n_w = len(words)
    for idx, w in enumerate(words):
        w_txt = str(w.get("word", "")).strip()
        if not w_txt:
            continue
        w_upper = w_txt.upper()
        if w_upper in ("(BO)", "(BF)"):
            filtered.append(w)
            continue

        clean_w = norm_word(w_txt)
        ws = max(0.0, float(w.get("start", 0.0)))
        we = min(total_dur, float(w.get("end", ws + 0.08)))
        dur = max(0.01, we - ws)
        prob = float(w.get("prob", 0.85))
        no_speech_p = float(w.get("no_speech_prob", 0.0))

        # Onomatopées non-verbales explicites -> conversion directe en (BO) / (BF)
        if _CLOSED_MOUTH_TOKEN_RE.fullmatch(clean_w):
            w_copy = dict(w)
            w_copy["word"] = "(BF)"
            filtered.append(w_copy)
            continue
        if _OPEN_MOUTH_TOKEN_RE.fullmatch(clean_w):
            w_copy = dict(w)
            w_copy["word"] = "(BO)"
            filtered.append(w_copy)
            continue

        gap_before = (ws - float(words[idx - 1].get("end", 0.0))) if idx > 0 else 999.0
        gap_after = (float(words[idx + 1].get("start", total_dur)) - we) if idx < n_w - 1 else 999.0
        is_isolated = (gap_before >= 0.30 and gap_after >= 0.30)

        s_i = max(0, int(ws * sr))
        e_i = min(total_samples, int(we * sr))
        if e_i <= s_i + 16:
            continue

        v_chunk = voice_band[s_i:e_i]
        word_v_rms = float(np.sqrt(np.mean(v_chunk ** 2)))

        bg_samples = []
        bg1_s, bg1_e = max(0, int((ws - 0.55) * sr)), max(0, int((ws - 0.06) * sr))
        bg2_s, bg2_e = min(total_samples, int((we + 0.06) * sr)), min(total_samples, int((we + 0.55) * sr))
        if bg1_e - bg1_s >= int(sr * 0.05):
            bg_samples.append(voice_band[bg1_s:bg1_e])
        if bg2_e - bg2_s >= int(sr * 0.05):
            bg_samples.append(voice_band[bg2_s:bg2_e])
        if bg_samples:
            bg_cat = np.concatenate(bg_samples)
            local_bg_rms = float(np.percentile(np.abs(bg_cat), 65))
        else:
            local_bg_rms = global_floor

        snr_ratio = word_v_rms / max(1e-5, local_bg_rms)
        rel_to_speech = word_v_rms / max(1e-5, ref_speech_rms)

        is_short_interj = (
            clean_w in _PHANTOM_SHORT_INTERJECTIONS
            or bool(re.fullmatch(r"(?:e+u+h+|u+h+|h+m+|m+h+)", clean_w))
        )

        # Filtrage uniquement des 'eh'/'euh'/'uh' isolés dans le silence avec très faible probabilité
        if is_short_interj and is_isolated:
            w_lang = str(w.get("lang") or "fr")
            prob_cutoff = 0.35 if w_lang == "en" else 0.45
            nospeech_cutoff = 0.75 if w_lang == "en" else 0.65
            if (word_v_rms < 0.0030 and rel_to_speech < 0.09) or (prob < prob_cutoff and snr_ratio < 1.6 and rel_to_speech < 0.15) or (no_speech_p > nospeech_cutoff and prob < prob_cutoff + 0.05):
                print_info(f"[Filtre mot] Interjection fantôme supprimée : « {w_txt} » ({ws:.2f}s-{we:.2f}s, prob={prob:.2f}, snr={snr_ratio:.2f})")
                continue

        filtered.append(w)

    return filtered


def detect_silence_intervals(audio, sr: int = 16000, min_silence_sec: float = 0.10, frame_ms: int = 15) -> list:
    """
    Vérifie le signal audio filtré dans la bande de parole (160-7200 Hz) pour détecter toutes
    les fenêtres de silence (dès 0.10s) où la personne s'arrête de parler.
    Retourne les intervalles de silence [(start_sec, end_sec), ...] avec précision au milliseconde.
    """
    if audio is None or len(audio) == 0:
        return []
    import numpy as np
    speech_sig = get_speech_envelope_audio(audio, sr=sr)
    frame_len = max(16, int(sr * (frame_ms / 1000.0)))
    hop_len = max(8, frame_len // 3)
    num_frames = max(1, 1 + (len(speech_sig) - frame_len) // hop_len)
    if num_frames < 2:
        return []

    idx_mat = np.arange(frame_len)[None, :] + (np.arange(num_frames) * hop_len)[:, None]
    rms = np.sqrt(np.mean(speech_sig[idx_mat] ** 2, axis=1))

    p10 = float(np.percentile(rms, 10))
    p85 = float(np.percentile(rms, 85))
    silence_thresh = max(0.0025, p10 + 0.08 * (p85 - p10))

    min_silence_frames = max(1, int(min_silence_sec / (hop_len / sr)))
    is_silent = (rms < silence_thresh)

    silence_ranges = []
    in_silence = False
    start_f = 0
    for idx, s in enumerate(is_silent):
        if s and not in_silence:
            in_silence = True
            start_f = idx
        elif not s and in_silence:
            in_silence = False
            if (idx - start_f) >= min_silence_frames:
                silence_ranges.append((round(start_f * hop_len / sr, 3), round(idx * hop_len / sr, 3)))
    if in_silence and (len(is_silent) - start_f) >= min_silence_frames:
        silence_ranges.append((round(start_f * hop_len / sr, 3), round(len(is_silent) * hop_len / sr, 3)))

    return silence_ranges


def detect_vocal_onset(audio, start_sec: float, prev_end_sec: float = 0.0, sr: int = 16000, max_lookback: float = 0.18, max_lookahead: float = 0.25) -> float:
    """
    Rabat avec haute précision le début d'une réplique (ou d'un mot) sur l'attaque acoustique
    réelle de la voix :
    - Si Whisper a posé le début trop tôt dans un silence/souffle (jusqu'à +0.25s d'avance),
      avance le début jusqu'à la vraie attaque vocale.
    - Si Whisper a posé le début trop tard après la première consonne/voyelle (jusqu'à -0.18s de retard),
      recule le début sur le vrai départ du son.
    """
    if audio is None or len(audio) == 0 or sr <= 0 or start_sec <= 0.02:
        return max(0.0, round(float(start_sec), 3))

    min_bound = max(0.0, float(prev_end_sec) + 0.04) if prev_end_sec > 0 else 0.0
    search_start = max(min_bound, float(start_sec) - max_lookback)
    search_end = min(len(audio) / sr, float(start_sec) + max_lookahead)

    if search_end <= search_start + 0.025:
        return max(min_bound, round(float(start_sec), 3))

    import numpy as np
    idx_s = int(search_start * sr)
    idx_e = int(search_end * sr)
    chunk = audio[idx_s:idx_e]
    if len(chunk) < 64:
        return max(min_bound, round(float(start_sec), 3))

    # Filtrer les basses fréquences parasites (<160 Hz) pour ne détecter que la vraie voix/articulation
    chunk = get_speech_envelope_audio(chunk - np.mean(chunk), sr=sr)

    flen = int(sr * 0.012)  # 12ms
    hop = int(sr * 0.004)   # 4ms
    n_frames = max(1, 1 + (len(chunk) - flen) // hop)
    if n_frames < 3:
        return max(min_bound, round(float(start_sec), 3))

    idx_mat = np.arange(flen)[None, :] + (np.arange(n_frames) * hop)[:, None]
    frames = chunk[idx_mat]
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    times = search_start + (np.arange(n_frames) * hop) / float(sr)

    p10 = float(np.percentile(rms, 10))
    p90 = float(np.percentile(rms, 90))
    peak_val = float(np.max(rms))

    if peak_val < 0.0022 or (p90 - p10) < 0.0012:
        return max(min_bound, round(float(start_sec), 3))

    # Seuil d'attaque vocale sensible aux consonnes initiales douces (/ð/ dans "The", /h/, /s/, /f/)
    # Plafonné par rapport au plancher de bruit local pour ne pas sauter la consonne avant une voyelle forte
    onset_thresh = max(0.0022, min(p10 * 3.5 + 0.0015, p10 + 0.08 * (p90 - p10)))

    # Garde-fou musique de fond / bruit ambiant sur le lead-in :
    # Si les premières trames du lookback sont déjà au-dessus du seuil, il s'agit d'un fond continu
    # et NON d'une attaque vocale. On exige alors un sursaut d'énergie au-dessus du bruit ambiant
    # et on ne recule pas de plus de 0.06s pour ne pas caler la réplique dans la musique.
    lead_frames = min(len(rms), max(2, int(0.035 * sr / hop)))
    lead_rms = float(np.median(rms[:lead_frames]))
    if lead_rms >= onset_thresh:
        effective_thresh = max(onset_thresh * 1.35, lead_rms * 1.35 + 0.0015)
        min_onset_time = max(min_bound, float(start_sec) - 0.06)
    else:
        effective_thresh = onset_thresh
        min_onset_time = min_bound

    # Chercher le premier franchissement de seuil soutenu (au moins 2 trames consécutives)
    for fi in range(n_frames - 1):
        if rms[fi] >= effective_thresh and rms[fi + 1] >= effective_thresh:
            t_onset = float(times[fi]) - 0.012
            if t_onset >= min_onset_time:
                t_clamped = max(min_bound, min(float(start_sec) + max_lookahead, t_onset))
                return max(0.0, round(t_clamped, 3))

    return max(min_bound, round(float(start_sec), 3))


def trim_speech_start_acoustically(audio_data, start_sec: float, end_sec: float, sr: int = 16000, blank_thresh_sec: float = 0.10, frame_ms: int = 20) -> float:
    """Alias rétro-compatible redirigeant vers detect_vocal_onset."""
    return detect_vocal_onset(audio_data, start_sec, prev_end_sec=max(0.0, start_sec - 0.35), sr=sr, max_lookback=0.25, max_lookahead=min(0.30, max(0.08, (end_sec - start_sec) * 0.6)))


def trim_speech_end_acoustically(audio_data, start_sec: float, end_sec: float, sr: int = 16000, blank_thresh_sec: float = 0.10, frame_ms: int = 15, max_expected_dur: float = None) -> float:
    """
    Vérifie le signal audio dans la bande vocale (200-3400 Hz) pour détecter tout blanc,
    musique de fond ou temps mort situé à la fin d'une réplique ou d'un mot.
    Si la personne a fini de parler plus tôt que l'horodatage Whisper, rabat précisément
    la fin sur la dernière trame vocale active (+ marge naturelle de 0.025s).
    """
    if audio_data is None or sr <= 0 or end_sec <= start_sec + 0.08:
        if max_expected_dur is not None and end_sec - start_sec > max_expected_dur:
            return round(start_sec + max_expected_dur, 3)
        return round(end_sec, 3)
    import numpy as np

    s_idx = max(0, int(start_sec * sr))
    e_idx = min(len(audio_data), int(end_sec * sr))
    if e_idx <= s_idx:
        return round(end_sec, 3)

    voice_chunk = get_voice_band_audio(audio_data[s_idx:e_idx], sr=sr)
    frame_len = max(16, int(sr * (frame_ms / 1000.0)))
    hop_len = max(8, frame_len // 3)
    num_frames = max(1, 1 + (len(voice_chunk) - frame_len) // hop_len)
    if num_frames < 2:
        return round(min(end_sec, start_sec + max_expected_dur) if max_expected_dur else end_sec, 3)

    idx_mat = np.arange(frame_len)[None, :] + (np.arange(num_frames) * hop_len)[:, None]
    rms = np.sqrt(np.mean(voice_chunk[idx_mat] ** 2, axis=1))
    hop_sec = hop_len / float(sr)

    # Référence vocale calculée sur la tête active (évite que 7s de musique/bruit post-mot n'écrasent p85)
    ref_dur = min(1.2, max(0.35, max_expected_dur or 1.0))
    head_frames = min(num_frames, max(4, int(ref_dur / hop_sec)))
    head_peak = float(np.percentile(rms[:head_frames], 92)) if head_frames >= 2 else float(np.max(rms))
    global_p95 = float(np.percentile(rms, 95))
    voice_peak = max(head_peak, global_p95)
    p10 = float(np.percentile(rms, 10))

    # Si la fenêtre dépasse la tête vocale et que la queue a une énergie nettement plus faible (musique/ambiance),
    # relever le seuil au-dessus du fond sonore pour rabattre la fin sur l'extinction de la voix.
    if num_frames > head_frames + 8:
        tail = rms[head_frames:]
        tail_p80 = float(np.percentile(tail, 80))
        if tail_p80 < voice_peak * 0.58:
            silence_thresh = max(0.0025, float(np.percentile(tail, 90)) * 1.12, p10 + 0.25 * (voice_peak - p10))
        else:
            silence_thresh = max(0.0025, p10 + 0.14 * (voice_peak - p10))
    else:
        silence_thresh = max(0.0025, p10 + 0.12 * (voice_peak - p10))

    blank_frames = max(1, int(blank_thresh_sec / hop_sec))

    # Recherche de la dernière trame vocale soutenue (>= 2 trames consécutives au-dessus du seuil)
    search_end_f = num_frames - 1
    if max_expected_dur is not None:
        max_f = min(num_frames - 1, max(4, int((max_expected_dur * 1.35) / hop_sec)))
        if max_f < num_frames - 1:
            # Si aucune reprise vocale franche (>= 60% du pic vocal) n'existe au-delà, borner la recherche
            if float(np.max(rms[max_f:])) < voice_peak * 0.60:
                search_end_f = max_f

    last_voice_frame = search_end_f
    found_voice = False
    for f in range(search_end_f, -1, -1):
        prev_f = max(0, f - 1)
        if rms[f] >= silence_thresh and rms[prev_f] >= silence_thresh * 0.85:
            last_voice_frame = f
            found_voice = True
            break

    trimmed_sec = end_sec
    if found_voice and (num_frames - 1 - last_voice_frame) >= blank_frames:
        trimmed_sec = start_sec + (last_voice_frame * hop_sec) + 0.025
    elif not found_voice and max_expected_dur is not None:
        trimmed_sec = start_sec + max_expected_dur

    if max_expected_dur is not None:
        trimmed_sec = min(trimmed_sec, start_sec + max_expected_dur)

    return round(max(start_sec + 0.08, min(end_sec, trimmed_sec)), 3)


DIALOGUE_STARTERS = {
    "mais", "oui", "non", "ouais", "nan", "ah", "oh", "bah", "ben", "hein",
    "euh", "euuuh", "euhh", "euhhh", "hum", "mmh", "mh", "et",
    "attends", "regarde", "écoute", "pourquoi", "comment", "alors", "donc",
    "c'est", "ce", "tu", "je", "il", "elle", "on", "nous", "vous", "ils", "elles",
    "d'accord", "exactement", "absolument", "jamais", "toujours", "bien", "voilà",
    "merci", "pardon", "s'il", "salut", "bonjour", "bonsoir"
}

FILLER_WORDS = {
    "euh", "euuuh", "euhh", "euhhh", "euuh",
    "et", "ettt", "etttt", "ett",
    "hum", "mmh", "mh", "euhm", "hem",
    "bah", "ben", "ba",
    "ah", "ahh", "ahhh",
    "oh", "ohh", "ohhh",
    "ouais", "nan", "hein",
    "mais", "maiiis", "maiiiseuhhh", "maiseuh", "maiis",
    "mouais", "bof",
    "uh", "um", "er"
}

# Mots-outils et mots de liaison courts qui ne doivent JAMAIS être étirés sur la bande rythmo
# même si Whisper leur assigne une longue durée (artéfact de bégaiement ou timing imprécis)
NEVER_PROLONGED = {
    # prépositions
    "sur", "de", "du", "des", "en", "à", "au", "aux", "par", "pour",
    "dans", "avec", "sans", "sous", "vers", "chez", "entre", "contre",
    # articles et déterminants
    "le", "la", "les", "un", "une", "ce", "cet", "cette", "ces",
    "mon", "ton", "son", "ma", "ta", "sa", "mes", "tes", "ses",
    "notre", "votre", "leur", "nos", "vos", "leurs",
    # pronoms courants
    "il", "elle", "ils", "elles", "je", "tu", "on", "nous", "vous",
    "se", "y", "lui", "me", "te",
    # conjonctions
    "et", "ou", "ni", "que", "qui", "si", "car",
    # adverbes et auxiliaires courts FR
    "ne", "pas", "plus", "très", "bien", "va", "vas", "vont", "est", "sont", "ai", "as", "a", "ont",
    # mots-outils et auxiliaires courts EN
    "the", "an", "to", "of", "in", "on", "at", "by", "for", "from", "with", "into", "over", "under",
    "and", "or", "but", "if", "so", "as", "than", "that",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her", "us", "them",
    "my", "your", "his", "its", "our", "their", "this", "these", "those",
    "am", "is", "are", "was", "were", "be", "been", "do", "does", "did",
    "have", "has", "had", "will", "would", "can", "could", "shall", "should", "may", "might", "must", "not"
}

# Clitiques et pronoms conjoints français phonétiquement liés au mot suivant (jamais de coupure rythmique)
FRENCH_CLITICS = {
    # Pronoms personnels sujets et conjoints
    "je", "j", "tu", "t", "il", "ils", "elle", "elles", "on", "nous", "vous",
    # Pronoms compléments et réfléchis
    "me", "m", "te", "se", "s", "lui", "leur", "y", "en", "moi", "toi",
    # Articles définis, indéfinis et partitifs
    "le", "la", "les", "l", "un", "une", "des", "du", "de", "d",
    # Démonstratifs et possessifs courts
    "ce", "cet", "cette", "ces", "c",
    "mon", "ton", "son", "ma", "ta", "sa", "mes", "tes", "ses",
    "notre", "votre", "nos", "vos", "leurs",
    # Conjonctions et prépositions brèves
    "que", "qu", "qui", "ne", "n", "si", "et", "ou", "ni", "car", "à", "au", "aux"
}


def norm_word(w: str) -> str:
    """Normalise un mot pour comparaison sans ponctuation ni casse."""
    return re.sub(r'[\W_]+', '', str(w)).lower()


def refine_word_boundaries_acoustically(words: list, audio_data, sr: int = 16000) -> list:
    """
    Calibre acoustiquement le DÉBUT et la FIN des mots uniquement lorsqu'un mot est
    étiré par l'alignement DTW de Whisper sur un silence adjacent (début ou fin de segment),
    sans jamais raccourcir les mots prononcés en continu ni créer de faux blancs inter-mots.
    """
    if not words or audio_data is None or len(audio_data) == 0 or sr <= 0:
        return words

    import numpy as np

    speech_sig = get_speech_envelope_audio(audio_data, sr=sr)
    total_samples = len(speech_sig)
    frame_len = int(sr * 0.015)  # fenêtre 15ms
    hop_len = int(sr * 0.005)    # saut 5ms

    n_w = len(words)
    for idx_w, w in enumerate(words):
        w_txt = str(w.get("word", "")).strip()
        clean = norm_word(w_txt)
        w_start = float(w.get("start", 0.0))
        w_end = float(w.get("end", 0.0))
        dur = w_end - w_start
        if dur <= 0.08:
            continue

        gap_before = (w_start - float(words[idx_w - 1]["end"])) if idx_w > 0 else 999.0
        gap_after = (float(words[idx_w + 1]["start"]) - w_end) if idx_w < n_w - 1 else 999.0

        L = max(1, len(clean))
        w_lang = str(w.get("lang") or "en")
        max_nat_dur = max_plausible_word_duration(w_txt, w_lang)
        if clean in FRENCH_CLITICS or clean in ol.EN_PROCLITICS or L <= 2:
            min_dur = 0.08
        elif clean in NEVER_PROLONGED or L <= 4:
            min_dur = 0.11
        else:
            min_dur = 0.15

        # 1. Mot précédé d'un silence/pause ou anormalement étiré vers l'avant :
        #    avancer w["start"] uniquement si un vrai silence initial (>= 60ms) précède l'attaque vocale
        if (gap_before >= 0.14 or dur > max_nat_dur * 1.15) and dur > max_nat_dur:
            s_samp = max(0, int(w_start * sr))
            e_samp = min(total_samples, int(w_end * sr))
            if e_samp - s_samp >= frame_len * 2:
                chunk = speech_sig[s_samp:e_samp]
                nf = 1 + (len(chunk) - frame_len) // hop_len
                idx_mat = np.arange(frame_len)[None, :] + (np.arange(nf) * hop_len)[:, None]
                rms = np.sqrt(np.mean(chunk[idx_mat] ** 2, axis=1))
                tail_start_f = max(0, int((dur - max_nat_dur) / 0.005))
                voice_ref = rms[tail_start_f:] if len(rms[tail_start_f:]) > 0 else rms
                peak_rms = float(np.percentile(voice_ref, 90)) if len(voice_ref) > 2 else float(np.max(rms))
                p10 = float(np.percentile(rms, 10))
                thresh = max(0.0022, min(p10 * 3.5 + 0.0015, p10 + 0.08 * (peak_rms - p10)))
                onset_f = 0
                for fi in range(nf - 1):
                    if rms[fi] >= thresh and rms[fi + 1] >= thresh:
                        onset_f = fi
                        break
                if (onset_f * hop_len / float(sr)) >= 0.06:
                    acoustic_start = w_start + (onset_f * hop_len / float(sr)) - 0.012
                    min_expected_dur = max(min_dur, min(0.85, 0.055 * L))
                    max_allowed_start = w_end - min_expected_dur
                    new_ws = max(w_start, min(max_allowed_start, acoustic_start))
                    w["start"] = round(min(w_end - min_dur, new_ws), 3)
                    w_start = float(w["start"])
                    dur = w_end - w_start
        # 1b. Mot précédé d'un grand blanc (gap_before >= 0.18s) mais dont Whisper a placé le début
        #     trop tard en sautant les premières syllabes ou la consonne d'attaque :
        #     reculer w["start"] sur la vraie attaque vocale après le silence inter-répliques.
        elif gap_before >= 0.18 and L >= 3 and dur < min(0.85, 0.068 * L):
            prev_e = float(words[idx_w - 1]["end"]) if idx_w > 0 else 0.0
            search_s = max(prev_e + 0.10 if idx_w > 0 else 0.0, w_end - max_nat_dur, w_start - 0.45)
            if w_start > search_s + 0.04:
                s_samp = max(0, int(search_s * sr))
                e_samp = min(total_samples, int(w_end * sr))
                if e_samp - s_samp >= frame_len * 3:
                    chunk = speech_sig[s_samp:e_samp]
                    nf = 1 + (len(chunk) - frame_len) // hop_len
                    idx_mat = np.arange(frame_len)[None, :] + (np.arange(nf) * hop_len)[:, None]
                    rms = np.sqrt(np.mean(chunk[idx_mat] ** 2, axis=1))
                    w_start_f = max(0, min(nf - 1, int((w_start - search_s) / 0.005)))
                    voice_ref = rms[w_start_f:] if len(rms[w_start_f:]) > 0 else rms
                    peak_rms = float(np.percentile(voice_ref, 90)) if len(voice_ref) > 2 else float(np.max(rms))
                    p10 = float(np.percentile(rms, 10))
                    thresh = max(0.0022, min(p10 * 3.5 + 0.0015, p10 + 0.08 * (peak_rms - p10)))
                    for fi in range(w_start_f):
                        if rms[fi] >= thresh and rms[min(nf - 1, fi + 1)] >= thresh:
                            cand_s = search_s + (fi * hop_len / float(sr)) - 0.012
                            w["start"] = round(max(search_s, min(w_start, cand_s)), 3)
                            w_start = float(w["start"])
                            dur = w_end - w_start
                            break

        # 2. Mot suivi d'un silence/pause OU étiré au-delà de sa durée maximale syllabique plausible :
        #    On rabat w["end"] sur la dernière activité vocale réelle (bande 200-3400 Hz)
        #    sans jamais dépasser w_start + max_nat_dur.
        if dur > max_nat_dur:
            trimmed_w_end = trim_speech_end_acoustically(
                audio_data, w_start, w_end, sr=sr, blank_thresh_sec=0.08, max_expected_dur=max_nat_dur
            )
            w["end"] = round(max(w_start + min_dur, min(w_end, trimmed_w_end, w_start + max_nat_dur)), 3)

    return words


def extract_local_pitch(audio_data, start_sec: float, end_sec: float, sr: int = 16000) -> float:
    """Estime rapidement le pitch F0 médian local sur une fenêtre temporelle restreinte."""
    if audio_data is None or sr <= 0 or end_sec <= start_sec:
        return 0.0
    import numpy as np
    import scipy.signal as signal
    s_idx = max(0, int(start_sec * sr))
    e_idx = min(len(audio_data), int(end_sec * sr))
    if e_idx - s_idx < int(sr * 0.04):
        return 0.0
    chunk = audio_data[s_idx:e_idx]
    try:
        sos = signal.butter(3, [65, 450], btype="bandpass", fs=sr, output="sos")
        filt = signal.sosfilt(sos, chunk)
        min_lag = int(sr / 450)
        max_lag = int(sr / 65)
        corr = signal.correlate(filt, filt, mode="full")
        corr = corr[len(corr) // 2:]
        if len(corr) > max_lag:
            pk = min_lag + int(np.argmax(corr[min_lag:max_lag]))
            if corr[0] > 1e-5 and (corr[pk] / corr[0]) > 0.25:
                return float(sr / pk)
    except Exception:
        pass
    return 0.0


def align_words_to_text(phrase_text: str, words: list) -> list:
    """
    Associe chaque mot horodaté Whisper à ses coordonnées exactes (start_pos, end_pos, end_word_pos, w)
    dans le texte de la réplique, de manière insensible à la casse et robuste aux contractions,
    aux repères (BO)/(BF) et à la ponctuation normalisée.
    """
    phrase_lower = phrase_text.lower()
    word_spans = []
    search_idx = 0
    for w in words:
        w_txt = w.get("word", "").strip()
        if not w_txt:
            continue
        # Cas spécial pour (BO) et (BF) : inclure les parenthèses dans le span du mot
        if w_txt.upper() in ("(BO)", "(BF)"):
            target_tag = w_txt.lower()
            idx = phrase_lower.find(target_tag, search_idx)
            if idx != -1:
                start_pos = idx
                end_word_pos = idx + len(target_tag)
                while end_word_pos < len(phrase_text) and phrase_text[end_word_pos] in ('.', ',', '…', ';', '!', '?', ':', '-'):
                    end_word_pos += 1
                end_pos = end_word_pos
                while end_pos < len(phrase_text) and phrase_text[end_pos] in " \t":
                    end_pos += 1
                word_spans.append((start_pos, end_pos, end_word_pos, w))
                search_idx = end_pos
                continue

        core = re.sub(r"^[^\w'’-]+|[^\w'’-]+$", "", w_txt).lower()
        if not core:
            continue
        m = None
        # 1. Correspondance exacte tenant compte des frontières de mot
        pattern = re.compile(r"(?:^|\b|\s|\()" + re.escape(core) + r"(?:\b|\s|\)|[.,;:!?'’…\-]|$)", re.IGNORECASE)
        m = pattern.search(phrase_lower, search_idx)
        if m:
            start_pos = m.start()
            while start_pos < len(phrase_text) and phrase_text[start_pos] in " \t\n\r":
                start_pos += 1
            end_word_pos = start_pos + len(core)
            if start_pos > 0 and phrase_text[start_pos - 1] == '(' and end_word_pos < len(phrase_text) and phrase_text[end_word_pos] == ')':
                start_pos -= 1
                end_word_pos += 1
            while end_word_pos < len(phrase_text) and phrase_text[end_word_pos] in ('.', ',', '…', ';', '!', '?', ':', '-', ')', '»'):
                end_word_pos += 1
            # Consommer aussi la ponctuation française précédée d'une espace (« café ? », « Non ! »)
            look_p = end_word_pos
            while look_p < len(phrase_text) and phrase_text[look_p] in " \t":
                look_p += 1
            if look_p < len(phrase_text) and phrase_text[look_p] in ('?', '!', ';', ':', '»', '…'):
                while look_p < len(phrase_text) and phrase_text[look_p] in ('?', '!', ';', ':', '»', '.', '…'):
                    look_p += 1
                end_word_pos = look_p
            end_pos = end_word_pos
            while end_pos < len(phrase_text) and phrase_text[end_pos] in " \t":
                end_pos += 1
            word_spans.append((start_pos, end_pos, end_word_pos, w))
            search_idx = end_pos
            continue
        # 2. Recherche par sous-chaîne directe en repli
        idx = phrase_lower.find(core, search_idx)
        if idx != -1:
            start_pos = idx
            end_word_pos = idx + len(core)
            if start_pos > 0 and phrase_text[start_pos - 1] == '(' and end_word_pos < len(phrase_text) and phrase_text[end_word_pos] == ')':
                start_pos -= 1
                end_word_pos += 1
            while end_word_pos < len(phrase_text) and phrase_text[end_word_pos] in ('.', ',', '…', ';', '!', '?', ':', '-', ')', '»'):
                end_word_pos += 1
            look_p = end_word_pos
            while look_p < len(phrase_text) and phrase_text[look_p] in " \t":
                look_p += 1
            if look_p < len(phrase_text) and phrase_text[look_p] in ('?', '!', ';', ':', '»', '…'):
                while look_p < len(phrase_text) and phrase_text[look_p] in ('?', '!', ';', ':', '»', '.', '…'):
                    look_p += 1
                end_word_pos = look_p
            end_pos = end_word_pos
            while end_pos < len(phrase_text) and phrase_text[end_pos] in " \t":
                end_pos += 1
            word_spans.append((start_pos, end_pos, end_word_pos, w))
            search_idx = end_pos
        else:
            word_spans.append((search_idx, search_idx, search_idx, w))
    return word_spans


def _is_valid_french_split_index(phrase_text: str, split_idx: int, allow_emphatic_pause: bool = False) -> bool:
    """
    Vérifie qu'un split_index coupe proprement entre deux mots français :
    - jamais au milieu d'un mot ;
    - jamais avant une ponctuation (« café | ? » interdit) ;
    - jamais après un proclitique/clitique (« de | café », « je | veux » interdits) ;
    - jamais sur une élision ou un trait d'union (« l'|homme », « vas-|tu » interdits).
    """
    if not phrase_text or split_idx <= 1 or split_idx >= len(phrase_text) - 1:
        return False
    # Le caractère précédent doit être une espace (début franc du mot suivant)
    if phrase_text[split_idx - 1] not in (" ", "\t"):
        return False
    # Le caractère courant ne doit être ni une espace, ni une ponctuation, ni une apostrophe/tiret
    if phrase_text[split_idx] in (" ", "\t", "?", "!", ".", ",", ";", ":", "…", "»", ")", "'", "’", "-"):
        return False
    # Interdire si ce qui suit immédiatement est une ponctuation après espace
    rem = phrase_text[split_idx:].lstrip()
    if not rem or rem[0] in ("?", "!", ".", ",", ";", ":", "…", "»", ")", "'", "’", "-"):
        return False
    # Vérifier le token précédant la coupure
    left_part = phrase_text[:split_idx].rstrip()
    if not left_part:
        return False
    if left_part[-1] in ("'", "’", "-", "«", "("):
        return False
    # Si le mot précédent ne se termine pas par une ponctuation forte/intermédiaire,
    # vérifier que ce n'est pas un clitique/proclitique isolé
    if left_part[-1] not in (".", "!", "?", ",", ";", ":", "…", ")", "»"):
        last_tok = re.split(r"[\s'’\-]+", left_part)[-1]
        clean_last = re.sub(r"[\W_]+", "", last_tok).lower()
        if clean_last in FRENCH_CLITICS or clean_last in ol.EN_PROCLITICS:
            emphatic_allowed = {"et", "ou", "mais", "tu", "moi", "toi", "lui", "elle", "nous", "vous", "non", "oui", "alors", "donc"}
            if allow_emphatic_pause and clean_last in emphatic_allowed:
                return True
            return False
    return True


def compute_translated_rhythmic_separators(
    phrase_text: str,
    fr_words: list,
    source_words: list = None,
    source_pause_boundaries: list = None,
    phrase_start: float = None,
    phrase_end: float = None,
) -> list:
    """
    Calcule les séparateurs INNER pour une réplique anglaise traduite en français :
    - Basé exclusivement sur les pauses acoustiques réelles des mots sources anglais
      (pause >= INNER_PAUSE_MIN_SEC = 0.25s, ou ponctuation + pause >= INNER_PUNCT_PAUSE_MIN_SEC = 0.12s).
    - Aucune règle artificielle de point d'appui toutes les 1.05s ni de dérive linéaire.
    - Réplique courte (<= 2 mots français ou durée <= 1.0s) : aucun séparateur INNER.
    - Projection sur une frontière de mot français propre (jamais au milieu d'un mot,
      jamais avant '?', '!', jamais après un clitique ou une élision).
    - Densité max : au plus 1 INNER par 0.8s de réplique, et >= 0.3s entre deux INNER (après snap 0.1s).
    """
    if not fr_words or len(fr_words) <= 2 or not phrase_text:
        return []

    p_start = float(phrase_start if phrase_start is not None else fr_words[0].get("start", 0.0))
    p_end = float(phrase_end if phrase_end is not None else fr_words[-1].get("end", p_start))
    dur = p_end - p_start
    if dur <= 1.0:
        return []

    word_spans = align_words_to_text(phrase_text, fr_words)
    valid_spans = [s for s in word_spans if s[0] < s[1]]
    if len(valid_spans) < 2:
        return []

    if source_pause_boundaries is None and source_words:
        tokens = [str(w.get("word", "")) for w in fr_words]
        _, source_pause_boundaries = ol.retime_words(source_words, tokens, return_groups=True)

    # Si source_pause_boundaries est disponible, filtrer les vraies pauses acoustiques sources
    candidates = []
    if source_pause_boundaries:
        for b in source_pause_boundaries:
            p_dur = float(b.get("pause_dur", 0.0))
            has_punct = bool(b.get("has_punct", False))
            if p_dur < INNER_PAUSE_MIN_SEC and not (has_punct and p_dur >= INNER_PUNCT_PAUSE_MIN_SEC):
                continue
            left_idx = int(b.get("left_token_idx", -1))
            right_idx = int(b.get("right_token_idx", -1))
            if left_idx < 0 or right_idx <= left_idx or right_idx >= len(word_spans):
                continue

            # Choisir une frontière de mot français valide (éviter les clitiques non accentués)
            chosen_right = None
            for cand_r in (right_idx, right_idx + 1, right_idx - 1):
                if 1 <= cand_r < len(word_spans):
                    s_pos = word_spans[cand_r][0]
                    is_emph = (p_dur >= 0.10 or has_punct)
                    if _is_valid_french_split_index(phrase_text, s_pos, allow_emphatic_pause=is_emph):
                        chosen_right = cand_r
                        break
            if chosen_right is None:
                continue

            split_idx = word_spans[chosen_right][0]
            sep_t = snap_tenth(float(b.get("pause_end", fr_words[chosen_right].get("start", p_start))))
            candidates.append({
                "time": sep_t,
                "split_index": split_idx,
                "pause_dur": p_dur,
            })

    # Filet d'appui sur les ponctuations fortes / respiratoires françaises si aucun candidat trouvé ou réplique longue (>1.6s)
    if not candidates or dur >= 1.6:
        for i in range(len(word_spans) - 1):
            start_pos, end_pos, end_word_pos, w_curr = word_spans[i]
            next_start_pos, _, _, w_next = word_spans[i + 1]
            w_end = float(w_curr.get("end", 0.0))
            next_start = float(w_next.get("start", w_end))
            gap = next_start - w_end
            word_slice = phrase_text[start_pos:end_word_pos]
            has_punct = any(word_slice.rstrip().endswith(p) for p in (".", "!", "?", ",", ";", ":", "—", "…"))
            if not has_punct or gap < INNER_PUNCT_PAUSE_MIN_SEC:
                continue
            is_emph = (gap >= 0.10 or has_punct)
            if not _is_valid_french_split_index(phrase_text, next_start_pos, allow_emphatic_pause=is_emph):
                continue
            cand_t = snap_tenth(next_start)
            if not any(abs(c["time"] - cand_t) < 0.20 or c["split_index"] == next_start_pos for c in candidates):
                candidates.append({
                    "time": cand_t,
                    "split_index": next_start_pos,
                    "pause_dur": max(gap, 0.15),
                })
    else:
        # Repli sur les écarts réels présents dans fr_words si source_words n'a pas été fourni
        for i in range(len(word_spans) - 1):
            start_pos, end_pos, end_word_pos, w_curr = word_spans[i]
            next_start_pos, _, _, w_next = word_spans[i + 1]
            w_end = float(w_curr.get("end", 0.0))
            next_start = float(w_next.get("start", w_end))
            gap = next_start - w_end
            word_slice = phrase_text[start_pos:end_word_pos]
            has_punct = any(word_slice.rstrip().endswith(p) for p in (".", "!", "?", ",", ";", ":", "—", "…"))
            if gap < INNER_PAUSE_MIN_SEC and not (has_punct and gap >= INNER_PUNCT_PAUSE_MIN_SEC):
                continue
            is_emph = (gap >= 0.10 or has_punct)
            if not _is_valid_french_split_index(phrase_text, next_start_pos, allow_emphatic_pause=is_emph):
                continue
            candidates.append({
                "time": snap_tenth(next_start),
                "split_index": next_start_pos,
                "pause_dur": gap,
            })

    if not candidates:
        return []

    # Plafond de densité : au plus 1 INNER par 0.8s de réplique (ex: 1.5s -> max 1 INNER, 2.4s -> max 3 INNER)
    max_inners = max(1, int(dur / INNER_DENSITY_WINDOW_SEC))
    # Prioriser les pauses les plus franches si le nombre de candidats dépasse max_inners
    candidates_by_strength = sorted(candidates, key=lambda c: (-c["pause_dur"], c["time"]))
    p_start_snap = snap_tenth(p_start)
    p_end_snap = snap_tenth(p_end)

    selected = []
    for cand in candidates_by_strength:
        if len(selected) >= max_inners:
            break
        t = cand["time"]
        s_idx = cand["split_index"]
        # Doit être à >= 0.1s (et même >= 0.2s) de START et END après snap 0.1s
        if t < snap_tenth(p_start_snap + MIN_PHRASE_GAP_SEC) or t > snap_tenth(p_end_snap - MIN_PHRASE_GAP_SEC):
            continue
        # Au moins INNER_MIN_INTERVAL_SEC (0.3s) entre deux INNER, et ordre strict temps/texte
        conflict = False
        for ex in selected:
            if abs(t - ex["time"]) < INNER_MIN_INTERVAL_SEC - 1e-6 or s_idx == ex["split_index"]:
                conflict = True
                break
            if (t < ex["time"] and s_idx >= ex["split_index"]) or (t > ex["time"] and s_idx <= ex["split_index"]):
                conflict = True
                break
        if not conflict:
            selected.append({"time": t, "split_index": s_idx})

    selected.sort(key=lambda s: (s["time"], s["split_index"]))
    return selected


def compute_rhythmic_separators(
    phrase_text: str,
    words: list,
    audio_data=None,
    sr: int = 16000,
    translated: bool = False,
    source_words: list = None,
    source_pause_boundaries: list = None,
    phrase_start: float = None,
    phrase_end: float = None,
) -> list:
    """
    Calcule les séparateurs rythmiques internes (INNER) au sein d'une réplique :
    - Si `translated=True` ou `source_words` est fourni : délègue à `compute_translated_rhythmic_separators`
      (uniquement les vraies pauses acoustiques sources mappées sur des frontières de mots français propres).
    - Sinon (français natif) : conserve le comportement natif sur les pauses acoustiques et articulations.
    """
    if not words or len(words) < 2 or not phrase_text:
        return []

    if translated or source_words is not None or source_pause_boundaries is not None:
        return compute_translated_rhythmic_separators(
            phrase_text,
            words,
            source_words=source_words,
            source_pause_boundaries=source_pause_boundaries,
            phrase_start=phrase_start,
            phrase_end=phrase_end,
        )

    word_spans = align_words_to_text(phrase_text, words)
    valid_spans = [s for s in word_spans if s[0] < s[1]]
    if len(valid_spans) < max(1, len(words) // 2):
        return []

    separators = []
    p_len = len(phrase_text)
    phrase_start = float(phrase_start if phrase_start is not None else words[0].get("start", 0.0))
    phrase_end = float(phrase_end if phrase_end is not None else words[-1].get("end", phrase_start + 1.0))
    if len(words) <= 2 or (phrase_end - phrase_start) <= 1.0:
        return []
    last_sep_time = phrase_start

    def add_sep(t, s_idx, min_time_gap: float = 0.25, allow_adjacent_split: bool = False):
        nonlocal last_sep_time
        if s_idx <= 1 or s_idx >= p_len - 1:
            return False
        if not allow_adjacent_split and s_idx < p_len and phrase_text[s_idx] not in (" ", "(", "'", "’", "-", ",", ";", ":", ".", "!", "?"):
            if s_idx > 0 and phrase_text[s_idx - 1] != " ":
                left_space = phrase_text.rfind(" ", 0, s_idx)
                right_space = phrase_text.find(" ", s_idx)
                if left_space != -1 and (s_idx - left_space) <= 4:
                    s_idx = left_space + 1
                elif right_space != -1 and (right_space - s_idx) <= 4:
                    s_idx = right_space + 1

        if s_idx > 0 and s_idx < p_len:
            if phrase_text[s_idx - 1] in ("'", "’", "-") or phrase_text[s_idx] in ("'", "’", "-"):
                return False
            # Interdire de couper juste avant une ponctuation isolée (« café | ? »)
            rem = phrase_text[s_idx:].lstrip()
            if not rem or rem[0] in ("?", "!", ".", ",", ";", ":", "…", "»", ")"):
                return False

        t_round = round(float(t), 3)
        if (t_round - phrase_start) < 0.25 or (phrase_end - t_round) < 0.25:
            return False
        for s in separators:
            if s["split_index"] == s_idx:
                return False
            if not allow_adjacent_split and abs(s["split_index"] - s_idx) <= 1:
                return False
            if abs(s["time"] - t_round) < min_time_gap:
                return False
        separators.append({"time": t_round, "split_index": s_idx})
        last_sep_time = max(last_sep_time, t_round)
        return True

    for i in range(len(word_spans)):
        start_pos, end_pos, end_word_pos, w_curr = word_spans[i]
        if start_pos >= end_pos:
            continue
        w_start = float(w_curr.get("start", 0.0))
        w_end = float(w_curr.get("end", 0.0))
        dur = max(0.0, w_end - w_start)
        w_clean = re.sub(r"^[^\w]+|[^\w]+$", "", w_curr.get("word", "")).lower()
        is_clitic = (w_clean in FRENCH_CLITICS)

        if i < len(word_spans) - 1:
            next_start_pos, next_end_pos, next_end_word_pos, w_next = word_spans[i + 1]
            if next_start_pos <= end_word_pos:
                next_start_pos = end_word_pos + 1
            if next_start_pos < p_len:
                next_start = float(w_next.get("start", w_end))
                gap = next_start - w_end

                w_raw = w_curr.get("word", "")
                slice_between = phrase_text[start_pos:next_start_pos]
                word_slice = phrase_text[start_pos:end_word_pos]
                is_ellipsis = (
                    "..." in slice_between
                    or "…" in slice_between
                    or "..." in word_slice
                    or "…" in word_slice
                    or w_raw.endswith("...")
                    or w_raw.endswith("…")
                )
                is_punct = is_ellipsis or any(
                    w_raw.endswith(p) for p in [".", "!", "?", ",", ";", ":", "—"]
                ) or any(
                    word_slice.endswith(p) for p in [".", "!", "?", ",", ";", ":", "—"]
                )
                next_clean = re.sub(r"^[^\w]+|[^\w]+$", "", w_next.get("word", "")).lower()
                is_repetition = (w_clean == next_clean and len(w_clean) >= 2)
                is_bo_bf = w_curr.get("word", "").strip().upper() in ("(BO)", "(BF)") or w_next.get("word", "").strip().upper() in ("(BO)", "(BF)")

                if is_clitic or w_clean in ol.EN_PROCLITICS:
                    continue

                if gap >= 0.16 or (gap >= 0.12 and is_punct):
                    add_sep(round(float(w_end), 3), end_word_pos, min_time_gap=0.10, allow_adjacent_split=True)
                    add_sep(round(float(next_start), 3), next_start_pos, min_time_gap=0.10, allow_adjacent_split=True)
                    continue

                last_anchor_t = separators[-1]["time"] if separators else phrase_start
                last_anchor_i = separators[-1]["split_index"] if separators else 0
                span_chars = max(1, p_len - last_anchor_i)
                t_lin = last_anchor_t + ((next_start_pos - last_anchor_i) / float(span_chars)) * max(0.05, phrase_end - last_anchor_t)
                drift = abs(next_start - t_lin)

                if gap >= 0.10 or is_punct or is_bo_bf or is_repetition or drift >= 0.14:
                    if (next_start - last_sep_time) >= 0.28 and (phrase_end - next_start) >= 0.25:
                        add_sep(round(float(next_start), 3), next_start_pos, min_time_gap=0.26)
                elif (next_start - last_sep_time) >= 1.05 and (phrase_end - next_start) >= 0.45:
                    if w_clean not in NEVER_PROLONGED and len(w_clean) >= 3 and (dur >= 0.20 or gap >= 0.03):
                        add_sep(round(float(next_start), 3), next_start_pos, min_time_gap=0.42)

    separators.sort(key=lambda s: (s["split_index"], s["time"]))
    return separators


def deduplicate_adjacent_words(words: list) -> list:
    """
    Élimine les dédoublements accidentels de tokens générés par Whisper ainsi que les
    boucles d'hallucinations dégénérées (ex: 'aller' répété 15 fois), tout en préservant
    scrupuleusement les vraies répétitions naturelles du doublage (ex: 'très très', 'non non', 'no, no').
    """
    if not words or len(words) < 2:
        return words

    # Étape 1 : Fusion des micro-tokens accidentels de Whisper (<0.035s sans ponctuation)
    step1 = []
    i = 0
    while i < len(words):
        w = words[i]
        if i < len(words) - 1:
            w_next = words[i + 1]
            raw1 = str(w.get("word", ""))
            raw2 = str(w_next.get("word", ""))
            t1 = norm_word(raw1)
            t2 = norm_word(raw2)
            dur1 = float(w.get("end", 0.0)) - float(w.get("start", 0.0))
            dur2 = float(w_next.get("end", 0.0)) - float(w_next.get("start", 0.0))
            gap = float(w_next.get("start", 0.0)) - float(w.get("end", 0.0))
            has_punct1 = any(p in raw1 for p in (",", ".", "!", "?", ";", ":"))

            if t1 and t2 and t1 == t2 and not has_punct1:
                if min(dur1, dur2) < 0.035 and gap < 0.04:
                    print_info(f"[Déduplication] Micro-token doublon fusionné : « {raw1} » + « {raw2} » ({w.get('start', 0):.2f}s)")
                    chosen_word = raw2
                    if chosen_word.endswith("...") or chosen_word.endswith("…"):
                        chosen_word = raw1.rstrip(".…")
                    if not chosen_word:
                        chosen_word = raw2.rstrip(".…")
                    merged_word = {
                        "word": chosen_word,
                        "start": min(float(w["start"]), float(w_next["start"])),
                        "end": max(float(w["end"]), float(w_next["end"])),
                        "prob": max(float(w.get("prob", 0.85)), float(w_next.get("prob", 0.85))),
                    }
                    if "speaker" in w or "speaker" in w_next:
                        merged_word["speaker"] = w.get("speaker") or w_next.get("speaker")
                    if "lang" in w or "lang" in w_next:
                        merged_word["lang"] = w.get("lang") or w_next.get("lang")
                    step1.append(merged_word)
                    i += 2
                    continue
        step1.append(w)
        i += 1

    # Étape 2 : Élimination des boucles d'hallucination de mots uniques répétés (>= 3 fois consécutives)
    step2 = []
    i = 0
    while i < len(step1):
        nw_curr = norm_word(step1[i].get("word", ""))
        run_len = 1
        while (i + run_len) < len(step1) and norm_word(step1[i + run_len].get("word", "")) == nw_curr and len(nw_curr) >= 2:
            run_len += 1

        # Préservation stricte des répétitions intentionnelles (exclamations, avertissements, cris)
        # Ex: "Non ! Non ! Non !" ou "Run ! Run !" ou "Attention ! Attention !"
        run_words = step1[i:i + run_len]
        has_run_punct = any(any(p in str(w.get("word", "")) for p in ("!", "?", ".", ",", "—", "…")) for w in run_words)
        has_run_pauses = any(
            (float(run_words[k + 1].get("start", 0.0)) - float(run_words[k].get("end", 0.0))) >= 0.08
            for k in range(len(run_words) - 1)
        ) if len(run_words) > 1 else False
        is_intentional_repetition = has_run_punct or has_run_pauses or any(
            (float(w.get("end", 0.0)) - float(w.get("start", 0.0))) >= 0.25 for w in run_words
        )

        if run_len >= 3 and not is_intentional_repetition:
            max_keep = 1 if run_len >= 4 else 2
            print_info(f"[Déduplication] Boucle de répétition réduite ({run_len}x -> {max_keep}x) : « {step1[i].get('word', '')} »")
            for k in range(max_keep):
                step2.append(step1[i + k])
            i += run_len
        else:
            # Conserver toutes les occurrences intentionnelles (jusqu'à 6)
            keep_count = min(run_len, 6)
            for k in range(keep_count):
                step2.append(step1[i + k])
            i += run_len

    # Étape 3 : Élimination des boucles d'hallucination de séquences/n-grammes répétés (ex: "c'est bon c'est bon c'est bon")
    out = step2
    for n in (2, 3, 4):
        j = 0
        filtered_ngram = []
        while j < len(out):
            if j + 2 * n <= len(out):
                ngram1 = [norm_word(x.get("word", "")) for x in out[j : j + n]]
                if all(len(k) >= 2 for k in ngram1):
                    repeats = 1
                    while j + (repeats + 1) * n <= len(out):
                        ngram_next = [norm_word(x.get("word", "")) for x in out[j + repeats * n : j + (repeats + 1) * n]]
                        if ngram_next == ngram1:
                            repeats += 1
                        else:
                            break
                    if repeats >= 2:
                        keep_repeats = 1 if repeats >= 3 else 2
                        filtered_ngram.extend(out[j : j + keep_repeats * n])
                        j += repeats * n
                        continue
            filtered_ngram.append(out[j])
            j += 1
        out = filtered_ngram

    return out


def merge_split_french_words(words: list) -> list:
    """
    Rassemble les mots composés français et les contractions avec apostrophes
    qui ont été découpés par inadvertance en plusieurs tokens par Whisper.
    Les mots étiquetés anglais (lang == "en") ne sont jamais fusionnés ni modifiés :
    les règles d'élision françaises y casseraient « 'cause », « 'em », « I'm »...
    """
    if not words or len(words) < 2:
        return words

    def _combine(a: dict, b: dict, text: str, prob: float) -> dict:
        out = {
            "word": text,
            "start": min(float(a.get("start", 0.0)), float(b.get("start", 0.0))),
            "end": max(float(a.get("end", 0.0)), float(b.get("end", 0.0))),
            "prob": prob,
        }
        if "lang" in a or "lang" in b:
            out["lang"] = a.get("lang") or b.get("lang")
        return out

    changed = True
    passes = 0
    curr_words = words
    while changed and passes < 3:
        changed = False
        passes += 1
        merged = []
        i = 0
        while i < len(curr_words):
            w = dict(curr_words[i])
            is_en = (w.get("lang") == "en")
            if i < len(curr_words) - 1:
                w_next = dict(curr_words[i + 1])
                w1_txt = w.get("word", "").strip()
                w2_txt = w_next.get("word", "").strip()
                w1_clean = re.sub(r"[^\w]", "", w1_txt).lower()
                w2_clean = re.sub(r"[^\w]", "", w2_txt).lower()
                comb_prob = max(float(w.get("prob", 0.85)), float(w_next.get("prob", 0.85)))

                # 0. Contractions anglaises coupées en deux tokens (ex: "I" + "'m", "don" + "'t", "we" + "'ll")
                if re.match(r"^['’](?:m|re|ve|ll|d|s|t)\b", w2_txt, flags=re.IGNORECASE) or re.match(r"^n['’]t\b", w2_txt, flags=re.IGNORECASE):
                    merged.append(_combine(w, w_next, f"{w1_txt}{w2_txt.replace(chr(8217), chr(39))}", comb_prob))
                    changed = True
                    i += 2
                    continue

                if not is_en and w_next.get("lang") != "en":
                    # 1. aujourd + hui (ou d'aujourd + hui)
                    if (w1_clean == "aujourd" or w1_clean.endswith("aujourd")) and (w2_clean.startswith("hui") or w2_clean == "hui"):
                        punct = re.sub(r"^['’\w]+", "", w2_txt)
                        prefix = "d'" if (w1_clean.startswith("d") or w1_txt.lower().startswith("d'")) else ""
                        merged.append(_combine(w, w_next, f"{prefix}aujourd'hui{punct}", comb_prob))
                        changed = True
                        i += 2
                        continue

                    # 2. Contractions françaises avec élision (c', d', l', j', m', t', s', n', qu', etc.)
                    elision_match = re.match(r"^([cCdDjJlLmMntTsqQ]|qu|Qu|jusqu|lorsqu|puisqu|presqu|quelqu)['’]$", w1_txt)
                    if elision_match:
                        merged.append(_combine(w, w_next, f"{w1_txt}{w2_txt.lstrip(chr(39) + chr(8217))}", comb_prob))
                        changed = True
                        i += 2
                        continue

                    # 3. Mot débutant par une apostrophe collée au mot précédent (ex: "d" + "'accord" ou "c" + "'est")
                    if (w2_txt.startswith("'") or w2_txt.startswith("’")) and w1_clean in {"c", "d", "l", "j", "m", "t", "s", "n", "qu"}:
                        merged.append(_combine(w, w_next, f"{w1_clean}'{w2_txt.lstrip(chr(39) + chr(8217))}", comb_prob))
                        changed = True
                        i += 2
                        continue

                    # 4. Trait d'union coupé en deux tokens (ex: "est-" + "ce", "peut-" + "être", "rendez-" + "vous", etc.)
                    if w1_txt.endswith("-") or w2_txt.startswith("-"):
                        merged.append(_combine(w, w_next, f"{w1_txt.rstrip('-')}-{w2_txt.lstrip('-')}", comb_prob))
                        changed = True
                        i += 2
                        continue

                    # 5. Inversion interrogative / mots composés fréquents sans trait d'union explicite dans Whisper
                    gap = float(w_next.get("start", 0.0)) - float(w.get("end", 0.0))
                    if gap < 0.20:
                        if (w1_clean in {"est", "quest"} and w2_clean == "ce") or \
                           (w1_clean == "peut" and w2_clean in {"être", "etre"}) or \
                           (w1_clean == "rendez" and w2_clean == "vous") or \
                           (w1_clean in {"vas", "va"} and w2_clean == "y"):
                            punct = re.sub(r"^['’\w]+", "", w2_txt)
                            merged.append(_combine(w, w_next, f"{w1_txt}-{w2_clean}{punct}", comb_prob))
                            changed = True
                            i += 2
                            continue

            w_txt = w.get("word", "")
            if (not is_en) and (w_txt.startswith("'") or w_txt.startswith("’")) and not any(w_txt.lower().startswith(p) for p in ["c'", "d'", "l'", "j'", "m'", "t'", "s'", "n'", "qu'"]):
                w["word"] = w_txt.lstrip("'’")

            merged.append(w)
            i += 1
        curr_words = merged
    return curr_words


def align_phrase_words_with_cleaned_text(phrase_words: list, cleaned_text: str) -> list:
    """
    Resynchronise les mots unitaires horodatés avec le texte nettoyé SANS JAMAIS écraser
    les pauses/blancs acoustiques entre les mots (utilise SequenceMatcher localement sur les
    seuls tokens modifiés et conserve intacts les horodatages des mots non modifiés).
    """
    if not cleaned_text or not phrase_words:
        return phrase_words

    compact_cleaned = re.sub(r"\s+([?!:;]+)", r"\1", cleaned_text)
    cleaned_tokens = [t for t in compact_cleaned.split() if any(c.isalnum() for c in t)]
    if not cleaned_tokens:
        return phrase_words

    if len(phrase_words) == len(cleaned_tokens):
        for idx, w in enumerate(phrase_words):
            w["word"] = cleaned_tokens[idx]
        return phrase_words

    import difflib
    norm_cleaned = [re.sub(r"[^\w]", "", t).lower() for t in cleaned_tokens]
    norm_curr = [re.sub(r"[^\w]", "", w.get("word", "")).lower() for w in phrase_words]

    matcher = difflib.SequenceMatcher(None, norm_curr, norm_cleaned)
    new_words = []
    p_start = float(phrase_words[0].get("start", 0.0))
    p_end = float(phrase_words[-1].get("end", p_start + 0.3))

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                src_w = phrase_words[i1 + k]
                new_words.append({
                    "word": cleaned_tokens[j1 + k],
                    "start": round(float(src_w.get("start", p_start)), 3),
                    "end": round(float(src_w.get("end", p_end)), 3),
                })
        elif tag in ("replace", "insert"):
            if i1 < i2:
                span_s = float(phrase_words[i1].get("start", p_start))
                span_e = float(phrase_words[i2 - 1].get("end", span_s + 0.12))
            elif i1 > 0 and i1 <= len(phrase_words):
                span_s = float(phrase_words[i1 - 1].get("end", p_start))
                span_e = float(phrase_words[i1].get("start", span_s + 0.12)) if i1 < len(phrase_words) else max(span_s + 0.10, p_end)
            else:
                span_s = p_start
                span_e = min(p_end, p_start + 0.20)
            if span_e <= span_s + 0.02:
                span_e = span_s + 0.10 * max(1, j2 - j1)
            count = max(1, j2 - j1)
            step = (span_e - span_s) / count
            for k in range(count):
                new_words.append({
                    "word": cleaned_tokens[j1 + k],
                    "start": round(span_s + k * step, 3),
                    "end": round(span_s + (k + 1) * step, 3),
                })

    return new_words if new_words else phrase_words


def _phrase_lang(words: list, default: str = "fr") -> str:
    """Langue d'une réplique = langue majoritaire (pondérée par la durée) de ses mots étiquetés."""
    weight = {}
    for w in words:
        lg = w.get("lang")
        if lg:
            weight[lg] = weight.get(lg, 0.0) + max(0.05, float(w.get("end", 0.0)) - float(w.get("start", 0.0)))
    return max(weight, key=weight.get) if weight else (default or "fr")


def _build_phrase(current_words: list, phrase_start: float, phrase_end: float, lang: str):
    """
    Construit une réplique (texte nettoyé + mots horodatés réalignés) à partir d'une liste de mots.
    Retourne None si le texte nettoyé ne contient rien d'exploitable.
    """
    if not current_words:
        return None
    phrase_start = float(current_words[0].get("start", phrase_start))
    phrase_end = float(current_words[-1].get("end", phrase_end))
    current_words[0]["start"] = round(phrase_start, 3)
    current_words[-1]["end"] = round(phrase_end, 3)

    phrase_lang = _phrase_lang(current_words, lang)
    raw_text = " ".join(cw.get("word", "").strip() for cw in current_words)
    cleaned = re.sub(r"[\s,;]+$", "", clean_text(raw_text, phrase_lang)).strip()
    if not cleaned or not any(c.isalnum() for c in cleaned):
        return None

    start_sec = round(phrase_start, 3)
    end_sec = round(max(phrase_start + 0.15, phrase_end), 3)
    if end_sec <= start_sec:
        end_sec = round(start_sec + 0.20, 3)

    phrase_words = []
    for cw in current_words:
        w_str = cw.get("word", "").strip()
        if w_str and any(c.isalnum() for c in w_str):
            pw = {
                "word": w_str,
                "start": round(float(cw.get("start", 0.0)), 3),
                "end": round(min(end_sec, float(cw.get("end", 0.0))), 3),
            }
            if "speaker" in cw:
                pw["speaker"] = cw["speaker"]
            if "lang" in cw:
                pw["lang"] = cw["lang"]
            phrase_words.append(pw)
    if phrase_words:
        phrase_words = align_phrase_words_with_cleaned_text(phrase_words, cleaned)
        phrase_words[-1]["word"] = re.sub(r"[,;]+$", "", phrase_words[-1]["word"]).strip() or phrase_words[-1]["word"]
        phrase_words[-1]["end"] = min(phrase_words[-1]["end"], end_sec)
    else:
        tokens = [t for t in cleaned.split() if any(c.isalnum() for c in t)]
        if tokens:
            step = max(0.1, end_sec - start_sec) / len(tokens)
            for ti, tok in enumerate(tokens):
                phrase_words.append({
                    "word": tok,
                    "start": round(start_sec + ti * step, 3),
                    "end": round(start_sec + (ti + 1) * step, 3),
                })
    if not phrase_words:
        return None
    return {"start": start_sec, "end": end_sec, "text": cleaned, "words": phrase_words, "lang": phrase_lang}


_ABBREVIATIONS = {"m", "mr", "mrs", "ms", "mme", "mlle", "dr", "jr", "sr", "st", "ste"}


def segment_words_into_clean_phrases(words: list, silence_intervals: list = None, pause_threshold: float = 0.38, lang: str = "fr", audio_data=None, sr: int = 16000) -> list:
    """
    Découpe les mots en répliques naturelles et complètes pour la bande rythmo :
    - Pause de respiration naturelle (>= 0.32s).
    - Ponctuation forte (?, !, ., :) marquant la fin d'une phrase complète ou suivie d'un décrochage.
    - Ponctuation intermédiaire (virgule, point-virgule) avec pause nette (>= 0.25s).
    La langue de chaque réplique (clé "lang") est déduite des mots étiquetés, ce qui permet de
    mélanger français et anglais dans un même fichier.
    """
    if not words:
        return []

    phrases = []
    current_words = []
    phrase_start = None

    for w in words:
        w_text = w.get("word", "").strip()
        if not w_text:
            continue

        w_start = float(w.get("start", 0.0))
        w_end = float(w.get("end", w_start + 0.05))

        w["start"] = round(w_start, 3)
        w["end"] = round(w_end, 3)

        if not current_words:
            phrase_start = w_start
            current_words.append(w)
            continue

        prev_end = float(current_words[-1].get("end", 0.0))
        gap = round(w_start - prev_end, 3)
        phrase_duration = prev_end - phrase_start
        prev_word_text = current_words[-1].get("word", "").strip()
        p_norm = norm_word(prev_word_text)
        w_norm = norm_word(w_text)
        prev_is_en = (current_words[-1].get("lang") == "en")

        # 1. Seuil de pause naturelle (>= 0.32s est une vraie pause / respiration entre répliques)
        is_pause = (gap >= 0.32)

        # 2. Ponctuation forte (?, !, ., :, ...)
        is_ellipsis = prev_word_text.endswith("…") or prev_word_text.endswith("...")
        is_abbrev = prev_word_text.endswith(".") and p_norm in _ABBREVIATIONS
        is_strong_punct = any(prev_word_text.endswith(p) for p in ["?", "!", ".", ":"]) and not is_abbrev
        split_strong_punct = (
            (is_strong_punct and not is_ellipsis and (gap >= 0.06 or (len(current_words) >= 2 and phrase_duration >= 0.65)))
            or (is_ellipsis and gap >= 0.28)
        )

        # 2b. Ponctuation intermédiaire (virgule, point-virgule, tiret) avec pause
        is_soft_punct = any(prev_word_text.endswith(p) for p in [",", ";", "—", "-"])
        split_soft_punct = (is_soft_punct and gap >= 0.25)

        # 3. Limites de durée de phrase pour le doublage (éviter les répliques trop longues > 5.2s si pause nette)
        split_long_phrase = (phrase_duration >= 5.2 and gap >= 0.16)

        # 4. Détection acoustique de changement d'interlocuteur sur pause brève (0.10s <= gap < 0.32s)
        split_speaker_turn = False
        if audio_data is not None and sr > 0 and 0.10 <= gap < 0.32 and phrase_duration >= 0.45 and len(current_words) >= 2:
            if is_strong_punct or is_soft_punct or gap >= 0.14:
                prev_win_s = max(phrase_start, prev_end - 0.75)
                next_win_e = min(len(audio_data) / float(sr), max(w_end, w_start + 0.45))
                if (prev_end - prev_win_s) >= 0.22 and (next_win_e - w_start) >= 0.18:
                    p_f0 = extract_local_pitch(audio_data, prev_win_s, prev_end, sr=sr)
                    n_f0 = extract_local_pitch(audio_data, w_start, next_win_e, sr=sr)
                    if p_f0 > 65.0 and n_f0 > 65.0:
                        semitone_jump = abs(12.0 * float(np.log2(n_f0 / p_f0)))
                        if semitone_jump >= 3.8:
                            split_speaker_turn = True

        should_split = is_pause or split_strong_punct or split_soft_punct or split_long_phrase or split_speaker_turn

        # Si une courte interjection/mot d'attaque ('alors', 'sinon', 'mais', 'donc', 'enfin', 'bon', 'ben', 'bah')
        # est suivie d'une pause modérée (< 0.48s) et que la phrase débute à peine (<= 2 mots),
        # les garder ensemble dans la même réplique pour former 'alors | (blanc) | sinon' !
        if len(current_words) <= 2 and gap < 0.48 and not (is_strong_punct and not is_ellipsis):
            if p_norm in {"alors", "sinon", "mais", "donc", "enfin", "bon", "ben", "bah", "écoute", "attends", "dis", "voyons", "eh", "euh"} or \
               w_norm in {"sinon", "alors", "donc", "enfin", "quand", "comment", "pourquoi"}:
                should_split = False

        # Répétition mot à mot (ex: comme... comme, on a, on a) : ne jamais couper en deux répliques distinctes
        is_word_repetition = (w_norm == p_norm and len(w_norm) >= 2)
        if is_word_repetition and gap < 0.65 and (phrase_duration + gap) <= 6.5 and not (is_strong_punct and not is_ellipsis):
            should_split = False

        # Règle absolue de doublage : NE JAMAIS couper au milieu d'un mot composé, d'une élision,
        # ou après un proclitique non ponctué (mais autoriser la coupe après une ponctuation ou une pause franche !)
        if (p_norm.endswith("aujourd") and w_norm.startswith("hui")) or \
           (prev_word_text.endswith("'") or prev_word_text.endswith("’")) or \
           (w_text.startswith("'") or w_text.startswith("’")) or \
           (p_norm in {"c", "d", "l", "j", "m", "t", "s", "n", "qu", "jusqu", "lorsqu", "puisqu", "presqu", "quelqu"} and gap < 0.45):
            should_split = False
        elif (p_norm in FRENCH_CLITICS and p_norm not in {"moi", "toi", "lui", "vous", "nous", "elle", "elles", "un", "une"}) and \
             not prev_is_en and not is_strong_punct and not is_soft_punct and not is_ellipsis and gap < 0.35:
            should_split = False
        elif prev_is_en and p_norm in ol.EN_PROCLITICS and \
             not is_strong_punct and not is_soft_punct and not is_ellipsis and gap < 0.35:
            should_split = False

        if should_split:
            built = _build_phrase(current_words, phrase_start, prev_end, lang)
            if built:
                phrases.append(built)
            current_words = [w]
            phrase_start = w_start
        else:
            current_words.append(w)

    # Fermer la dernière phrase
    if current_words:
        built = _build_phrase(current_words, phrase_start, float(current_words[-1].get("end", 0.0)), lang)
        if built:
            phrases.append(built)

    return phrases


# =========================================================================
# EXTRACTION DES CARACTÉRISTIQUES ACOUSTIQUES (MFCC & TIMBRE VOCAL)
# =========================================================================

def extract_advanced_vocal_profile(y, target_sr=16000, n_fft=512, hop_len=160, n_mels=40, n_mfcc=20):
    """
    Extrait l'empreinte vocale biométrique haute fidélité (indépendante du pitch F0) :
    1. Résonances fréquentielles sous-bandes (6 bandes critiques du conduit vocal)
    2. Contraste spectral harmonique (qualité de vibration des cordes vocales)
    3. 19 coefficients MFCCs avec CMS (Cepstral Mean Subtraction, invariant au microphone)
    4. Dynamique spectrale temporelle (écart-type et delta-MFCCs d'articulation)
    5. Descripteurs spectraux globaux (centroïde, rolloff 85%, platitude spectrale de Wiener)
    6. Hauteur F0 auxiliaire douce (ne servant qu'à 12% max du score global).
    """
    import numpy as np
    import scipy.signal as signal
    try:
        from scipy.fft import dct
    except Exception:
        dct = None

    if len(y) < n_fft:
        y = np.pad(y, (0, n_fft - len(y)))

    num_frames = max(1, 1 + (len(y) - n_fft) // hop_len)
    frames = np.lib.stride_tricks.as_strided(
        y,
        shape=(num_frames, n_fft),
        strides=(y.strides[0] * hop_len, y.strides[0])
    )

    # Filtrage strict des trames silencieuses pour ne garder que la voix active
    frame_energies = np.sum(frames ** 2, axis=1)
    max_e = float(np.max(frame_energies)) if len(frame_energies) > 0 else 0.0
    active_mask = frame_energies > max(1e-5, 0.04 * max_e)
    if np.sum(active_mask) >= 2:
        frames = frames[active_mask]

    window = np.hanning(n_fft)
    spec = np.abs(np.fft.rfft(frames * window, n=n_fft))
    power_spec = spec ** 2

    # 1. Énergies et contrastes sous-bandes (conduit vocal & résonances anatomiques)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / target_sr)
    band_edges = [50, 300, 800, 1800, 3200, 5500, 8000]
    subband_energies = []
    subband_contrasts = []
    for b in range(len(band_edges) - 1):
        idx = np.where((freqs >= band_edges[b]) & (freqs < band_edges[b + 1]))[0]
        if len(idx) > 0:
            b_spec = spec[:, idx]
            b_mean = np.mean(b_spec, axis=1) + 1e-9
            b_peak = np.percentile(b_spec, 90, axis=1) + 1e-9
            b_valley = np.percentile(b_spec, 10, axis=1) + 1e-9
            subband_energies.append(float(np.mean(np.log1p(b_mean))))
            subband_contrasts.append(float(np.mean(np.log1p(b_peak / b_valley))))
        else:
            subband_energies.append(0.0)
            subband_contrasts.append(0.0)

    subband_energies = np.array(subband_energies, dtype=np.float32)
    se_norm = subband_energies / (np.linalg.norm(subband_energies) + 1e-9)
    subband_contrasts = np.array(subband_contrasts, dtype=np.float32)
    sc_norm = subband_contrasts / (np.linalg.norm(subband_contrasts) + 1e-9)

    # 2. MFCCs avec CMS (Cepstral Mean Subtraction pour éliminer l'effet du microphone)
    low_mel = 0.0
    high_mel = 2595.0 * np.log10(1.0 + (target_sr / 2.0) / 700.0)
    mel_pts = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_pts = 700.0 * (10.0 ** (mel_pts / 2595.0) - 1.0)
    bin_pts = np.floor((n_fft + 1) * hz_pts / target_sr).astype(int)

    fbank = np.zeros((n_mels, int(n_fft // 2 + 1)))
    for m in range(1, n_mels + 1):
        for k in range(bin_pts[m - 1], bin_pts[m]):
            fbank[m - 1, k] = (k - bin_pts[m - 1]) / max(1, bin_pts[m] - bin_pts[m - 1])
        for k in range(bin_pts[m], bin_pts[m + 1]):
            fbank[m - 1, k] = (bin_pts[m + 1] - k) / max(1, bin_pts[m + 1] - bin_pts[m])

    mel_energies = np.dot(power_spec, fbank.T)
    mel_energies = np.maximum(mel_energies, 1e-10)
    log_mel = np.log(mel_energies)

    if dct is not None:
        mfcc = dct(log_mel, type=2, axis=-1, norm="ortho")[:, :n_mfcc]
    else:
        k_idx = np.arange(n_mfcc)[:, None]
        n_idx = np.arange(n_mels)
        dct_mat = np.cos(np.pi / n_mels * (n_idx + 0.5) * k_idx)
        mfcc = np.dot(log_mel, dct_mat.T)

    # On retient les coefficients 1 à n_mfcc-1 (hors énergie globale MFCC 0)
    # IMPORTANT : la moyenne cepstrale (mfcc_raw_mean) doit être calculée AVANT soustraction intra-phrase,
    # sinon np.mean(mfcc - np.mean(mfcc, axis=0), axis=0) est mathématiquement nul (0.0) !
    mfcc_raw_active = mfcc[:, 1:]
    mfcc_raw_mean = np.median(mfcc_raw_active, axis=0) if len(mfcc_raw_active) > 2 else np.mean(mfcc_raw_active, axis=0)
    mfcc_raw_norm = mfcc_raw_mean / (np.linalg.norm(mfcc_raw_mean) + 1e-9)

    mfcc_cms = mfcc - np.mean(mfcc, axis=0, keepdims=True)
    mfcc_active = mfcc_cms[:, 1:]
    mfcc_std = np.std(mfcc_active, axis=0) if len(mfcc_active) > 1 else np.zeros(n_mfcc - 1)
    mfcc_std_norm = mfcc_std / (np.linalg.norm(mfcc_std) + 1e-9)
    mfcc_delta = np.mean(np.abs(np.diff(mfcc_active, axis=0)), axis=0) if len(mfcc_active) > 2 else np.zeros(n_mfcc - 1)
    mfcc_delta_norm = mfcc_delta / (np.linalg.norm(mfcc_delta) + 1e-9)

    # 3. Descripteurs spectraux globaux & ratios formants (F1/F2/F3)
    avg_spec = np.mean(spec, axis=0) + 1e-9
    spec_sum = np.sum(avg_spec)
    centroid = float(np.sum(freqs * avg_spec) / spec_sum) / 4000.0
    cum_spec = np.cumsum(avg_spec)
    rolloff85 = float(freqs[min(np.searchsorted(cum_spec, 0.85 * spec_sum), len(freqs) - 1)]) / 4000.0
    geom_mean = np.exp(np.mean(np.log(avg_spec + 1e-12)))
    arith_mean = np.mean(avg_spec)
    flatness = float(geom_mean / (arith_mean + 1e-12))

    f1_e = float(np.mean(avg_spec[(freqs >= 280) & (freqs < 850)])) + 1e-9 if np.any((freqs >= 280) & (freqs < 850)) else 1e-9
    f2_e = float(np.mean(avg_spec[(freqs >= 850) & (freqs < 2400)])) + 1e-9 if np.any((freqs >= 850) & (freqs < 2400)) else 1e-9
    f3_e = float(np.mean(avg_spec[(freqs >= 2400) & (freqs < 3800)])) + 1e-9 if np.any((freqs >= 2400) & (freqs < 3800)) else 1e-9
    formant_ratios = np.array([
        np.log1p(f1_e / f2_e),
        np.log1p(f2_e / f3_e),
        np.log1p(f1_e / f3_e)
    ], dtype=np.float32)
    formant_ratios = formant_ratios / (np.linalg.norm(formant_ratios) + 1e-9)

    shape_feats = np.array([centroid, rolloff85, flatness], dtype=np.float32)

    # Assemblage de l'empreinte biométrique complète
    vocal_vec = np.hstack([
        mfcc_raw_norm * 2.6,     # 19 valeurs : enveloppe cepstrale du conduit vocal (MFCC 1..19)
        se_norm * 2.0,           # 6 valeurs : résonance sous-bandes
        sc_norm * 1.4,           # 6 valeurs : contraste spectral harmonique
        formant_ratios * 1.5,    # 3 valeurs : ratios inter-formants F1/F2/F3
        mfcc_std_norm * 0.9,     # 19 valeurs : modulation spectrale
        mfcc_delta_norm * 0.7,   # 19 valeurs : vitesse d'articulation
        shape_feats * 1.2        # 3 valeurs : brillance & platitude
    ])
    vocal_vec_norm = vocal_vec / (np.linalg.norm(vocal_vec) + 1e-9)

    # 4. Extraction pitch F0, texture vocale (jitter, shimmer, HNR) & énergie RMS
    sos_pitch = signal.butter(4, [65, 450], btype="bandpass", fs=target_sr, output="sos")
    y_filt = signal.sosfilt(sos_pitch, y)
    min_lag = int(target_sr / 450)
    max_lag = int(target_sr / 65)
    pitches = []
    hnr_vals = []
    frame_peaks = []
    for i in range(0, len(y_filt) - int(target_sr * 0.03), int(target_sr * 0.015)):
        fr = y_filt[i:i + int(target_sr * 0.03)]
        corr = signal.correlate(fr, fr, mode="full")[len(fr) - 1:]
        if len(corr) > max_lag:
            pk = min_lag + int(np.argmax(corr[min_lag:max_lag]))
            if corr[0] > 1e-5:
                r_voicing = float(np.clip(corr[pk] / corr[0], 0.0, 0.995))
                if r_voicing > 0.38:
                    f0 = target_sr / max(1.0, float(pk))
                    if 65 <= f0 <= 450:
                        pitches.append(f0)
                        hnr_vals.append(10.0 * np.log10(max(1e-4, r_voicing / (1.0 - r_voicing))))
                        frame_peaks.append(float(np.max(np.abs(fr))))
    has_pitch = len(pitches) >= 3
    med_pitch = float(np.median(pitches)) if has_pitch else 0.0
    pitch_iqr = float(np.percentile(pitches, 75) - np.percentile(pitches, 25)) if len(pitches) >= 4 else 0.0
    jitter = float(np.mean(np.abs(np.diff(pitches))) / (med_pitch + 1e-6)) if len(pitches) >= 4 else 0.0
    shimmer = float(np.mean(np.abs(np.diff(frame_peaks))) / (np.mean(frame_peaks) + 1e-6)) if len(frame_peaks) >= 4 else 0.0
    hnr_db = float(np.median(hnr_vals)) if hnr_vals else 8.0
    active_rms = float(np.sqrt(np.mean(frames ** 2))) if len(frames) > 0 else 0.0

    return {
        "timbre": vocal_vec_norm,
        "raw_mfcc": mfcc_raw_mean.astype(np.float32),
        "pitch": med_pitch,
        "pitch_iqr": pitch_iqr,
        "has_pitch": has_pitch,
        "pitch_semitones": (12.0 * np.log2(med_pitch / 65.0)) if has_pitch else 0.0,
        "jitter": jitter,
        "shimmer": shimmer,
        "hnr_db": hnr_db,
        "rms": active_rms,
        "flatness": flatness,
    }



# =========================================================================
# DIARISATION VOCALE SUR PHRASES COMPLÈTES (PITCH F0 + MFCCs + MÉMOIRE + CONTEXTE)
# =========================================================================

def diarize_clean_phrases(audio_path: str, phrases: list, num_speakers: int = 0) -> list:
    """
    Attribue un locuteur distinct (SPEAKER_00, SPEAKER_01... / Personnage 1, Personnage 2...)
    à chaque phrase complète par analyse acoustique et contextuelle avancée :
    - Séparation des interruptions et dialogues simultanés au sein d'un segment
    - Hauteur fondamentale de la voix (Pitch F0 médian + dynamique IQR)
    - Empreinte spectrale et texture vocale (MFCCs + CMVN + formants + jitter/shimmer/HNR)
    - Exploitation du contexte de scène (alternance Question/Réponse, prénoms prononcés)
    - Mémoire de session des profils vocaux (VocalProfileMemory) et niveau de confiance (speaker_confidence)
    """
    if not phrases:
        return []

    if num_speakers == 1 or len(phrases) < 2:
        for p in phrases:
            p["speaker"] = "SPEAKER_00"
            p["character_label"] = "Personnage 1"
            p["speaker_confidence"] = 0.95
        return phrases

    try:
        import numpy as np
        audio_data, sr = load_audio(audio_path)
        if audio_data is None or len(audio_data) == 0:
            import soundfile as sf
            audio_data, sr = sf.read(audio_path, dtype="float32")
            if audio_data.ndim > 1:
                audio_data = np.mean(audio_data, axis=1)

        import scipy.signal as signal
        from sklearn.cluster import AgglomerativeClustering

        target_sr = 16000
        if sr != target_sr and len(audio_data) > 0:
            num_samples = int(len(audio_data) * target_sr / sr)
            audio_data = signal.resample(audio_data, num_samples).astype(np.float32)
            sr = target_sr

        # Étape 0 : Isolation des répliques simultanées ou interrompues dans un même segment (Section 5)
        phrases = oa.split_overlapping_and_interrupted_phrases(
            phrases,
            word_pitch_fn=lambda t0, t1: compute_segment_median_f0(audio_data, t0, t1, sr=sr),
        )

        frame_len = int(target_sr * 0.030)  # 30 ms
        phrase_features = []

        for p in phrases:
            s_idx = max(0, int(p["start"] * sr))
            e_idx = min(len(audio_data), int(p["end"] * sr))
            y = audio_data[s_idx:e_idx] if e_idx > s_idx else np.zeros(frame_len, dtype=np.float32)
            if len(y) < frame_len:
                y = np.pad(y, (0, frame_len - len(y)))

            prof = extract_advanced_vocal_profile(y, target_sr=target_sr)
            dur = max(0.15, float(p["end"]) - float(p["start"]))
            prof["duration"] = dur
            syl = oa.ProsodyAndLabialAnalyzer.count_syllables(p.get("text", ""), lang=p.get("lang", "fr"))
            prof["speech_rate"] = syl / dur
            p["_acoustic_profile"] = {
                "rms": prof["rms"],
                "pitch": prof["pitch"],
                "pitch_iqr": prof["pitch_iqr"],
                "flatness": prof["flatness"],
                "hnr_db": prof["hnr_db"],
                "speech_rate": prof["speech_rate"],
            }
            phrase_features.append(prof)

        n_p = len(phrases)
        # Normalisation cepstrale globale (CMVN sur l'ensemble du fichier) pour supprimer l'empreinte du canal/micro
        # tout en amplifiant les différences anatomiques de conduit vocal entre locuteurs :
        if n_p >= 2:
            raw_mfcc_mat = np.array([f["raw_mfcc"] for f in phrase_features], dtype=np.float32)
            global_mfcc_mean = np.mean(raw_mfcc_mat, axis=0, keepdims=True)
            global_mfcc_std = np.std(raw_mfcc_mat, axis=0, keepdims=True) + 1e-6
            cmvn_mfcc_mat = (raw_mfcc_mat - global_mfcc_mean) / global_mfcc_std
            for idx_f, f in enumerate(phrase_features):
                cmvn_v = cmvn_mfcc_mat[idx_f]
                cmvn_v = cmvn_v / (np.linalg.norm(cmvn_v) + 1e-9)
                texture_v = np.array([
                    min(1.0, f.get("jitter", 0.0) * 12.0),
                    min(1.0, f.get("shimmer", 0.0) * 4.0),
                    np.clip(f.get("hnr_db", 8.0) / 25.0, -0.5, 1.0),
                ], dtype=np.float32)
                combined = np.hstack([f["timbre"] * 1.4, cmvn_v * 1.6, texture_v * 0.45])
                f["timbre"] = combined / (np.linalg.norm(combined) + 1e-9)

        dist_matrix = np.zeros((n_p, n_p), dtype=np.float32)

        for i in range(n_p):
            for j in range(i + 1, n_p):
                f_i = phrase_features[i]
                f_j = phrase_features[j]
                dot_val = np.clip(float(np.dot(f_i["timbre"], f_j["timbre"])), -1.0, 1.0)
                d_timbre = max(0.0, 1.0 - dot_val)
                if f_i["has_pitch"] and f_j["has_pitch"]:
                    d_pitch = min(1.0, abs(f_i["pitch_semitones"] - f_j["pitch_semitones"]) / 10.0)
                    dist = 0.68 * d_timbre + 0.32 * d_pitch
                else:
                    dist = d_timbre

                # Contrainte contextuelle (Section 6) : si deux phrases adjacentes sont issues d'une
                # scission d'interruption ou d'un tour Question -> Réponse avec écart de hauteur vocale,
                # on renforce légèrement leur répulsion mutuelle pour éviter la fusion des interlocuteurs
                if j == i + 1:
                    if phrases[i].get("force_speaker_change_after"):
                        dist = min(1.0, dist + 0.22)
                    elif str(phrases[i].get("text", "")).strip().endswith("?") and dist >= 0.14:
                        dist = min(1.0, dist + 0.07)

                dist_matrix[i, j] = dist
                dist_matrix[j, i] = dist

        # Détermination du nombre de locuteurs
        if num_speakers > 1:
            target_k = min(num_speakers, n_p)
            clusterer = AgglomerativeClustering(n_clusters=target_k, metric="precomputed", linkage="average")
            raw_labels = list(clusterer.fit_predict(dist_matrix))
            print_info(f"Diarisation vocale : {target_k} personnage(s) assigné(s) selon consigne utilisateur.")
        else:
            from sklearn.metrics import silhouette_score
            best_k = 1
            best_labels = [0] * n_p
            best_score = -1.0

            if n_p >= 2:
                max_k = min(8, max(2, n_p // 2))
                for k in range(2, max_k + 1):
                    cl = AgglomerativeClustering(n_clusters=k, metric="precomputed", linkage="average")
                    lbls = list(cl.fit_predict(dist_matrix))

                    counts = [lbls.count(c) for c in set(lbls)]
                    min_cluster_size = min(counts)
                    if min_cluster_size < 1 or (n_p >= 8 and min_cluster_size < 2 and (min_cluster_size / n_p) < 0.01):
                        continue
                    centroids = []
                    for c in set(lbls):
                        c_idx = [idx for idx, l in enumerate(lbls) if l == c]
                        c_mean = np.mean([phrase_features[idx]["timbre"] for idx in c_idx], axis=0)
                        c_mean /= (np.linalg.norm(c_mean) + 1e-9)
                        centroids.append(c_mean)

                    min_c_dist = 999.0
                    for ca_idx in range(len(centroids)):
                        for cb_idx in range(ca_idx + 1, len(centroids)):
                            c_dist = max(0.0, float(1.0 - np.dot(centroids[ca_idx], centroids[cb_idx])))
                            min_c_dist = min(min_c_dist, c_dist)

                    try:
                        sil = float(silhouette_score(dist_matrix, lbls, metric="precomputed"))
                    except Exception:
                        sil = 0.0

                    # Un partitionnement est valide dès lors que la silhouette est au-dessus du bruit (>= -0.05)
                    # et que les centroïdes présentent une séparation minimale (> 0.012)
                    if sil >= -0.05 and min_c_dist > 0.012:
                        combined_eval = sil + min_c_dist * 2.5
                        if combined_eval > best_score:
                            best_score = combined_eval
                            best_k = k
                            best_labels = lbls

            if best_k <= 1 and n_p >= 4:
                # Si le score silhouette n'a pas retenu k >= 2 mais que la dispersion acoustique
                # (ex: écart-type du pitch F0 >= 18 Hz) révèle des timbres et hauteurs distincts,
                # retenir un découpage naturel en 2 personnages pour éviter d'écraser les dialogues.
                voiced_pitches = [feat["pitch"] for feat in phrase_features if feat["pitch"] > 60]
                pitch_std = float(np.std(voiced_pitches)) if len(voiced_pitches) >= 4 else 0.0
                if pitch_std >= 18.0:
                    fallback_k = min(max_k, 2)
                    cl_fb = AgglomerativeClustering(n_clusters=fallback_k, metric="precomputed", linkage="average")
                    best_labels = list(cl_fb.fit_predict(dist_matrix))
                    best_k = fallback_k
                    print_info(f"Auto-détection vocale : {best_k} personnages identifiés par contraste de tessiture (F0 std={pitch_std:.1f} Hz).")

            if best_k <= 1:
                for p in phrases:
                    p["speaker"] = "SPEAKER_00"
                    p["character_label"] = "Personnage 1"
                    p["speaker_confidence"] = 0.92
                print_info("Auto-détection vocale : 1 personnage détecté.")
                return phrases

            raw_labels = best_labels
            print_info(f"Auto-détection vocale : {best_k} personnages distincts identifiés (séparation biométrique validée).")

        # Re-rattachement des micro-répliques très courtes (< 0.4s) au centroïde de timbre le plus proche
        active_clusters = sorted(list(set(raw_labels)))
        cluster_centroids = {}
        for c in active_clusters:
            c_idxes = [i for i, l in enumerate(raw_labels) if l == c]
            c_t = np.mean([phrase_features[i]["timbre"] for i in c_idxes], axis=0)
            c_t /= (np.linalg.norm(c_t) + 1e-9)
            cluster_centroids[c] = c_t

        for i in range(n_p):
            if phrase_features[i]["duration"] < 0.4:
                best_c = raw_labels[i]
                best_sim = -1.0
                for c, c_vec in cluster_centroids.items():
                    sim = float(np.dot(phrase_features[i]["timbre"], c_vec))
                    if sim > best_sim:
                        best_sim = sim
                        best_c = c
                raw_labels[i] = best_c

        # Réassignation chronologique (premier intervenant entendu = SPEAKER_00 / Personnage 1)
        label_map = {}
        next_speaker_id = 0
        for lbl in raw_labels:
            if lbl not in label_map:
                label_map[lbl] = next_speaker_id
                next_speaker_id += 1

        # Mémoire des profils vocaux (Section 5) + Indices contextuels de noms (Section 6)
        ctx_info = oa.ContextAndEmotionAnalyzer.extract_dialogue_context(phrases)
        self_intros = ctx_info.get("self_intro_hints") or {}
        vocatives = ctx_info.get("vocative_hints") or {}
        vocal_memory = oa.VocalProfileMemory()

        for i, p in enumerate(phrases):
            spk_num = label_map.get(raw_labels[i], 0)
            f_i = phrase_features[i]
            name_hint = self_intros.get(i)
            # Si la réplique précédente interpelle un nom ("Écoute, Sarah") et que le locuteur change
            if not name_hint and i > 0 and (i - 1) in vocatives:
                prev_spk = label_map.get(raw_labels[i - 1], 0)
                if spk_num != prev_spk:
                    name_hint = vocatives[i - 1]
            vocal_memory.update_or_register_profile(
                speaker_id=spk_num + 1,
                emb=f_i["timbre"],
                f0_hz=f_i["pitch"],
                speech_rate=f_i["speech_rate"],
                duration=f_i["duration"],
                name_hint=name_hint,
            )

        for i, p in enumerate(phrases):
            spk_num = label_map.get(raw_labels[i], 0)
            f_i = phrase_features[i]
            prof = vocal_memory.profiles.get(spk_num + 1)
            sim = vocal_memory.compute_similarity(f_i["timbre"], f_i["pitch"], f_i["speech_rate"], prof) if prof else 0.80
            # Calcul de la marge vis-à-vis du 2e locuteur le plus proche pour la confiance
            other_sims = [
                vocal_memory.compute_similarity(f_i["timbre"], f_i["pitch"], f_i["speech_rate"], o_prof)
                for o_id, o_prof in vocal_memory.profiles.items()
                if o_id != (spk_num + 1)
            ]
            best_other = max(other_sims) if other_sims else 0.45
            margin = max(0.0, sim - best_other)
            confidence = round(float(np.clip(0.62 * sim + 0.38 * min(1.0, 0.55 + margin * 2.2), 0.45, 0.99)), 2)

            p["speaker"] = f"SPEAKER_{spk_num:02d}"
            p["speaker_confidence"] = confidence
            char_num = spk_num + 1
            char_name = prof.get("name_hint") if (prof and confidence >= 0.65) else None
            p["character_label"] = f"Personnage {char_num} ({char_name})" if char_name else f"Personnage {char_num}"

        return phrases

    except Exception as e:
        print_info(f"Diarisation vocale : mode locuteur par défaut ({e})")
        for p in phrases:
            if "speaker" not in p:
                p["speaker"] = "SPEAKER_00"
            p.setdefault("character_label", "Personnage 1")
            p.setdefault("speaker_confidence", 0.75)
        return phrases


def clamp_phrase_duration_safeguard(phrase: dict, audio_data=None, sr: int = 16000, stage: str = "") -> dict:
    """
    Garde-fou global de durée par mot et par réplique :
    1. Plafonne le dernier mot à sa durée syllabique maximale plausible (et recale acoustiquement sur la voix).
    2. Si `durée > nb_syllabes_source * PHRASE_MAX_SYL_FACTOR_SEC + PHRASE_MAX_BASE_SLACK_SEC` (sans compter
       les vraies pauses internes détectées), re-trimme acoustiquement la fin et journalise un warning.
    """
    if not phrase:
        return phrase
    p_words = phrase.get("words") or []
    p_lang = "en" if phrase.get("source_text") else str(phrase.get("lang") or "en")

    # 1. Garde-fou sur le dernier mot (et les mots internes étirés)
    if p_words:
        last_w = p_words[-1]
        ws = float(last_w.get("start", phrase.get("start", 0.0)))
        we = float(last_w.get("end", phrase.get("end", ws + 0.1)))
        max_w_dur = max_plausible_word_duration(last_w.get("word", ""), str(last_w.get("lang") or p_lang))
        if we - ws > max_w_dur:
            if audio_data is not None and sr > 0:
                we = trim_speech_end_acoustically(
                    audio_data, ws, min(we, ws + max_w_dur * 1.35), sr=sr, max_expected_dur=max_w_dur
                )
            else:
                we = round(ws + max_w_dur, 3)
            last_w["end"] = round(max(ws + 0.08, min(we, ws + max_w_dur)), 3)

    p_start = float(phrase.get("start", p_words[0]["start"] if p_words else 0.0))
    p_end = float(phrase.get("end", p_words[-1]["end"] if p_words else p_start + 0.2))
    if p_words:
        p_end = min(p_end, float(p_words[-1]["end"]))
    dur = p_end - p_start

    # 2. Garde-fou global sur la réplique (basé sur les syllabes sources)
    src_text = str(phrase.get("source_text") or phrase.get("text") or "").strip()
    src_lang = "en" if phrase.get("source_text") else str(phrase.get("lang") or "en")
    src_syl = max(1, oa.ProsodyAndLabialAnalyzer.count_syllables(src_text, "en" if src_lang == "en" else "fr"))

    ref_words = phrase.get("source_words") or p_words
    internal_pause_sum = 0.0
    for k in range(len(ref_words) - 1):
        w_cur = ref_words[k]
        w_nxt = ref_words[k + 1]
        cur_s = float(w_cur.get("start", 0.0))
        cur_max = max_plausible_word_duration(w_cur.get("word", ""), src_lang)
        cur_e = min(float(w_cur.get("end", cur_s)), cur_s + cur_max)
        gap_k = float(w_nxt.get("start", cur_e)) - cur_e
        if gap_k >= 0.18:
            internal_pause_sum += gap_k

    max_phrase_dur = round(src_syl * PHRASE_MAX_SYL_FACTOR_SEC + PHRASE_MAX_BASE_SLACK_SEC + internal_pause_sum, 3)
    if dur > max_phrase_dur:
        old_end = float(phrase.get("end", p_end))
        if audio_data is not None and sr > 0:
            new_end = trim_speech_end_acoustically(
                audio_data, p_start, p_end, sr=sr, blank_thresh_sec=0.08, max_expected_dur=max_phrase_dur
            )
        else:
            new_end = round(p_start + max_phrase_dur, 3)
        new_end = round(max(p_start + MIN_PHRASE_DUR_SEC, min(p_end, new_end, p_start + max_phrase_dur)), 3)
        print_info(
            f"[Garde-fou durée{(' ' + stage) if stage else ''}] Réplique recalée « {phrase.get('text', '')} » : "
            f"{p_start:.2f}s-{old_end:.2f}s ({old_end - p_start:.2f}s) -> {p_start:.2f}s-{new_end:.2f}s "
            f"(max plausible={max_phrase_dur:.2f}s pour {src_syl} syll.)"
        )
        p_end = new_end

    phrase["start"] = round(p_start, 3)
    phrase["end"] = round(max(p_start + 0.15, p_end), 3)
    if p_words:
        p_words[-1]["end"] = round(min(float(p_words[-1]["end"]), phrase["end"]), 3)
        if p_words[-1]["end"] <= float(p_words[-1]["start"]) + 0.04:
            p_words[-1]["end"] = round(min(phrase["end"], float(p_words[-1]["start"]) + 0.08), 3)
    return phrase


def merge_consecutive_same_speaker_phrases(phrases: list, silence_intervals: list = None, max_gap: float = 0.15, max_duration: float = 6.5, max_words: int = 25, audio_data=None, sr: int = 16000) -> list:
    """
    Fusionne les micro-fragments immédiatement contigus appartenant au même locuteur :
    - Règle stricte OmeRyth : Si gap < 0.10s entre deux répliques du même locuteur,
      NE JAMAIS créer de nouvelle phrase ! Toujours fusionner en une seule phrase (un séparateur rythmique
      sera positionné au point de jonction).
    - Si gap >= 0.10s : laisser au moins 0.10s d'écart entre la fin de la première et le début de la suivante.
    """
    if not phrases:
        return []

    merged = []
    for p in phrases:
        clamp_phrase_duration_safeguard(p, audio_data=audio_data, sr=sr, stage="pré-fusion")
        if not merged:
            merged.append(p)
            continue

        prev = merged[-1]
        gap = p["start"] - prev["end"]
        combined_dur = p["end"] - prev["start"]
        combined_words = len(prev.get("words", [])) + len(p.get("words", []))

        same_speaker = (prev.get("speaker") == p.get("speaker")) and (prev.get("lang", "fr") == p.get("lang", "fr"))
        prev_text = prev.get("text", "").strip()
        ends_with_strong_punct = any(prev_text.endswith(pt) for pt in [".", "!", "?", ":"]) and not prev_text.endswith("...")

        # Si un silence acoustique marqué (>= 0.16s) existe entre les répliques
        has_silence = False
        if silence_intervals:
            for s_start, s_end in silence_intervals:
                if s_start < (p["start"] + 0.04) and s_end > (prev["end"] - 0.04) and (s_end - s_start) >= 0.16:
                    has_silence = True
                    break

        # Ne fusionner que si gap est quasi nul (< 0.04s), même locuteur, et AUCUNE ponctuation de fin de phrase
        must_merge_due_to_gap = same_speaker and (gap < 0.04) and not ends_with_strong_punct and not has_silence

        # Hésitation "Je crois..." sans silence marqué
        soft_continue = (
            same_speaker and
            not has_silence and
            not ends_with_strong_punct and
            gap < 0.18 and
            combined_dur <= max_duration and
            (prev_text.endswith("...") or prev_text.endswith("…"))
        )

        if must_merge_due_to_gap or soft_continue:
            prev["end"] = max(prev["end"], p["end"])
            prev["text"] = (prev["text"] + " " + p["text"]).strip()
            prev["words"] = prev.get("words", []) + p.get("words", [])
            if prev.get("source_words") or p.get("source_words"):
                prev["source_words"] = (prev.get("source_words") or []) + (p.get("source_words") or [])
            clamp_phrase_duration_safeguard(prev, audio_data=audio_data, sr=sr, stage="fusion")
        else:
            # Phrases distinctes : garantir AU MOINS 0.10s de décalage
            if same_speaker and prev["end"] > p["start"] - MIN_PHRASE_GAP_SEC:
                prev["end"] = max(prev["start"] + MIN_PHRASE_DUR_SEC, p["start"] - MIN_PHRASE_GAP_SEC)
                if prev.get("words"):
                    prev["words"][-1]["end"] = min(prev["words"][-1]["end"], prev["end"])
            merged.append(p)

    return merged


ORPHAN_CONNECTORS = {
    "et", "mais", "ou", "donc", "or", "ni", "car", "si", "que", "qui", "qu", "c", "d", "l", "j", "on",
    "je", "tu", "il", "ils", "elle", "elles", "le", "la", "les", "un", "une", "des", "du", "de", "ce", "cet", "cette",
    "and", "but", "so", "if", "to", "the", "a", "an", "in", "on", "at", "of", "for", "with",
    "i", "you", "he", "she", "it", "we", "they", "my", "your", "his", "her", "our", "their", "this", "that"
}


def resolve_orphan_phrases(phrases: list, max_duration: float = 6.5, audio_data=None, sr: int = 16000) -> list:
    """
    Élimine les répliques orphelines (ex: 'Et' isolé de 0.16s entre deux pauses).
    Une réplique constituée d'un seul mot de liaison / connecteur / clitique est rattachée :
    - soit à la phrase suivante (obligatoire pour les pronoms et articles clitiques 'je', 'tu', 'le'...),
    - soit à la phrase précédente,
    à condition d'appartenir au même locuteur et de ne pas dépasser max_duration.
    """
    if not phrases or len(phrases) < 2:
        return phrases

    changed = True
    iteration = 0
    while changed and iteration < 5:
        changed = False
        iteration += 1
        new_phrases = []
        i = 0
        while i < len(phrases):
            p = phrases[i]
            p_words = p.get("words", [])
            p_text = norm_word(p.get("text", ""))

            prev_p = new_phrases[-1] if len(new_phrases) > 0 else None
            if prev_p is not None:
                prev_text_raw = prev_p.get("text", "").strip()
                p_text_raw = p.get("text", "").strip()
                prev_norm = norm_word(prev_text_raw)
                p_norm = norm_word(p_text_raw)

                # Règle absolue 1 : Reconnexion de 'aujourd'hui' fragmenté accidentellement
                if prev_norm.endswith("aujourd") and (p_norm.startswith("hui") or p_norm == "hui"):
                    punct = re.sub(r"^['’\w]+", "", p_text_raw)
                    prev_p["text"] = re.sub(r"['’]?\baujourd\b", "aujourd'hui", prev_p["text"], flags=re.IGNORECASE)
                    if punct and not prev_p["text"].endswith(punct):
                        prev_p["text"] += punct
                    prev_p["end"] = max(prev_p["end"], p["end"])
                    prev_p["words"] = prev_p.get("words", []) + p_words
                    clamp_phrase_duration_safeguard(prev_p, audio_data=audio_data, sr=sr, stage="orphelin")
                    changed = True
                    i += 1
                    continue

                # Règle absolue 2 : Reconnexion des contractions avec élision (c', d', l', j', etc.)
                if re.search(r"\b([cCdDjJlLmMntTsqQ]|qu|Qu)['’]$", prev_text_raw):
                    clean_curr = p_text_raw.lstrip("'’")
                    prev_p["text"] = f"{prev_text_raw}{clean_curr}"
                    prev_p["end"] = max(prev_p["end"], p["end"])
                    prev_p["words"] = prev_p.get("words", []) + p_words
                    clamp_phrase_duration_safeguard(prev_p, audio_data=audio_data, sr=sr, stage="élision")
                    changed = True
                    i += 1
                    continue

            is_single_word = len(p_words) == 1
            w_single_norm = norm_word(p_words[0].get("word", "")) if len(p_words) == 1 else ""
            is_clitic_single = (
                p_text in FRENCH_CLITICS or w_single_norm in FRENCH_CLITICS
                or p_text in ol.EN_PROCLITICS or w_single_norm in ol.EN_PROCLITICS
            )
            is_connector = p_text in ORPHAN_CONNECTORS or (w_single_norm in ORPHAN_CONNECTORS) or is_clitic_single
            is_short = (p["end"] - p["start"]) < 0.90 or is_clitic_single

            if is_single_word and is_connector and is_short:
                has_prev = len(new_phrases) > 0
                has_next = (i < len(phrases) - 1)
                next_p = phrases[i + 1] if has_next else None

                same_spk_prev = (
                    prev_p is not None
                    and prev_p.get("speaker") == p.get("speaker")
                    and prev_p.get("lang", "fr") == p.get("lang", "fr")
                )
                same_spk_next = (
                    next_p is not None
                    and next_p.get("speaker") == p.get("speaker")
                    and next_p.get("lang", "fr") == p.get("lang", "fr")
                )

                gap_prev = (p["start"] - prev_p["end"]) if same_spk_prev else 999.0
                gap_next = (next_p["start"] - p["end"]) if same_spk_next else 999.0

                attach_to = None
                if is_clitic_single and same_spk_next and (next_p["end"] - p["start"]) <= max_duration and gap_next <= 0.60:
                    attach_to = "next"
                elif is_clitic_single and same_spk_prev and (p["end"] - prev_p["start"]) <= max_duration and gap_prev <= 0.60:
                    attach_to = "prev"
                else:
                    if same_spk_prev and (p["end"] - prev_p["start"]) <= max_duration and gap_prev <= 0.60:
                        if not same_spk_next or gap_prev <= gap_next:
                            attach_to = "prev"
                    if attach_to is None and same_spk_next and gap_next <= 0.60:
                        if (next_p["end"] - p["start"]) <= max_duration:
                            attach_to = "next"

                if attach_to == "prev":
                    p_text_raw = p.get("text", "").strip()
                    word_clean = p_text_raw.lower() if p_text_raw.lower() in ORPHAN_CONNECTORS else p_text_raw
                    prev_text = prev_p["text"].rstrip()
                    if not prev_text.endswith(",") and not prev_text.endswith(";"):
                        prev_p["text"] = f"{prev_text}, {word_clean}"
                    else:
                        prev_p["text"] = f"{prev_text} {word_clean}"
                    prev_p["end"] = p["end"]
                    prev_p["words"] = prev_p.get("words", []) + p_words
                    if prev_p.get("source_text") and p.get("source_text"):
                        prev_p["source_text"] = f"{prev_p['source_text']} {p['source_text']}".strip()
                    if prev_p.get("source_words") or p.get("source_words"):
                        prev_p["source_words"] = (prev_p.get("source_words") or []) + (p.get("source_words") or [])
                    clamp_phrase_duration_safeguard(prev_p, audio_data=audio_data, sr=sr, stage="orphelin-prev")
                    changed = True
                    i += 1
                    continue
                elif attach_to == "next":
                    p_text_raw = p.get("text", "").strip()
                    word_clean = p_text_raw.capitalize()
                    next_p["start"] = p["start"]
                    next_p["text"] = (word_clean + " " + next_p["text"]).strip()
                    next_p["words"] = p_words + next_p.get("words", [])
                    if p.get("source_text") and next_p.get("source_text"):
                        next_p["source_text"] = f"{p['source_text']} {next_p['source_text']}".strip()
                    if p.get("source_words") or next_p.get("source_words"):
                        next_p["source_words"] = (p.get("source_words") or []) + (next_p.get("source_words") or [])
                    clamp_phrase_duration_safeguard(next_p, audio_data=audio_data, sr=sr, stage="orphelin-next")
                    changed = True
                    i += 1
                    continue

            new_phrases.append(p)
            i += 1
        phrases = new_phrases

    return phrases


# ─────────────────────────────────────────────────────────

# Main transcription pipeline
# ─────────────────────────────────────────────────────────

_KNOWN_HALLUCINATIONS = (
    "merci d'avoir regardé", "merci davoir regardé", "sous-titrage", "sous-titres", "sous titres",
    "abonnez-vous", "abonnez vous", "thanks for watching", "thank you for watching",
    "please subscribe", "subtitles by", "amara.org", "www.",
    "like and subscribe", "transcribed by", "captions by", "translated by",
    "thank you for listening", "see you in the next video",
    "musique", "musiques", "dialogue anglais", "english dialogue",
    "applaudissements", "applause", "naturel", "natural", "rires", "laughter",
    "bruits", "ambient", "silence",
)


INFORMAL_PROMPTS = {
    "fr": "Nan, euh, ouais !",
    "en": "Nah, uh, yeah!",
}


def is_known_hallucination(text: str) -> bool:
    """
    Détecte les hallucinations typiques de Whisper (outros YouTube, écho du prompt...)
    sans jamais rejeter une vraie réplique contenant un mot commun (ex: « thank you »).
    """
    t = (text or "").strip().lower()
    if not t:
        return True
    norm_t = re.sub(r"[^\w]", "", t)
    if not norm_t:
        return True
    for h in _KNOWN_HALLUCINATIONS:
        if h in t:
            norm_h = re.sub(r"[^\w]", "", h)
            # N'éliminer le segment que si l'hallucination représente l'essentiel du segment (>= 65%)
            # ou s'il s'agit d'une URL/signature explicite (amara.org, www., subtitles by)
            if h in ("amara.org", "www.", "subtitles by", "transcribed by", "captions by") or len(norm_h) >= 0.65 * len(norm_t):
                print_info(f"[Filtre hallucination] Segment rejeté : « {text} » (motif={h})")
                return True
    for pr in list(INFORMAL_PROMPTS.values()) + list(ol.LANG_PROMPTS.values()):
        if norm_t == re.sub(r"[^\w]", "", pr.lower()):
            print_info(f"[Filtre hallucination] Écho du prompt rejeté : « {text} »")
            return True
    return False


def prepare_whisper_audio(audio, sr: int):
    """
    Prépare le signal envoyé à Whisper : mono float32 16 kHz, sans composante continue,
    avec amplification douce (max x6) des enregistrements très faibles. Jamais de compression
    ni de filtrage destructif : les rires, souffles et interjections restent intacts.
    """
    a = np.asarray(audio, dtype=np.float32)
    if a.size == 0:
        return np.zeros(16000, dtype=np.float32), 16000
    if sr != 16000:
        try:
            from math import gcd
            import scipy.signal as ss
            g = gcd(int(sr), 16000)
            a = ss.resample_poly(a, 16000 // g, int(sr) // g).astype(np.float32)
        except Exception:
            n = int(len(a) * 16000 / sr)
            a = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype(np.float32)
        sr = 16000
    a = a - float(np.mean(a))
    peak = float(np.percentile(np.abs(a), 99.8))
    if 1e-4 < peak < 0.25:
        a = a * min(6.0, 0.5 / peak)
    return np.clip(a, -1.0, 1.0).astype(np.float32), sr


def sanitize_words(words: list, audio_data=None, sr: int = 16000) -> list:
    """
    Nettoie la liste de mots : ordre chronologique strict, durées valides, pas de mot vide,
    et plafonne chaque mot à sa durée maximale syllabique plausible (`max_plausible_word_duration`)
    avec recalage sur la dernière activité vocale réelle lorsque l'audio est disponible.
    """
    out = []
    for w in sorted(words, key=lambda x: (float(x["start"]), float(x["end"]))):
        txt = str(w.get("word", "")).strip()
        if not txt or not any(c.isalnum() for c in txt):
            continue
        s = max(0.0, float(w["start"]))
        e = float(w["end"])
        if e <= s + 0.001:
            e = s + 0.08
        w_lang = str(w.get("lang") or "en")
        max_w_dur = max_plausible_word_duration(txt, w_lang)
        if e - s > max_w_dur:
            if audio_data is not None and sr > 0:
                e = trim_speech_end_acoustically(
                    audio_data, s, min(e, s + max_w_dur * 1.35), sr=sr, blank_thresh_sec=0.08, max_expected_dur=max_w_dur
                )
            else:
                e = s + max_w_dur
            e = min(e, s + max_w_dur)
        if out:
            prev = out[-1]
            if s < prev["end"]:
                prev["end"] = round(max(float(prev["start"]) + 0.04, s), 3)
                if s < prev["end"]:
                    s = prev["end"]
                    if e <= s + 0.04:
                        e = s + 0.08
        entry = {"word": txt, "start": round(s, 3), "end": round(e, 3)}
        if "prob" in w:
            entry["prob"] = float(w["prob"])
        if "no_speech_prob" in w:
            entry["no_speech_prob"] = float(w["no_speech_prob"])
        if "lang" in w:
            entry["lang"] = w["lang"]
        if "speaker" in w:
            entry["speaker"] = w["speaker"]
        out.append(entry)
    return out


def find_uncovered_speech_regions(audio, sr: int, words: list, min_len: float = RECOVER_MIN_LEN_SEC, margin: float = 0.10) -> list:
    """
    Repère les zones nettement vocales (énergie proche de celle des mots déjà transcrits,
    spectre dominé par la bande de la voix 200-3400 Hz) où aucun mot n'a été transcrit :
    mots courts (« Yes. », « Hey! » >= 0.20s), rires parlés, interjections que le VAD a ignorés.
    """
    if audio is None or sr <= 0 or len(audio) < sr or not words:
        return []
    frame = int(sr * 0.03)
    hop = int(sr * 0.015)
    n = 1 + (len(audio) - frame) // hop
    if n < 8:
        return []
    idx = np.arange(frame)[None, :] + (np.arange(n) * hop)[:, None]
    frames = audio[idx]
    rms = np.sqrt(np.mean(frames ** 2, axis=1))

    covered = np.zeros(n, dtype=bool)
    for w in words:
        ws = float(w["start"])
        max_w_dur = max_plausible_word_duration(w.get("word", ""), str(w.get("lang") or "en"))
        we = min(float(w["end"]), ws + max_w_dur)
        s = int(max(0.0, ws - margin) * sr / hop)
        e = int((we + margin) * sr / hop) + 1
        covered[max(0, s):min(n, e)] = True
    if not covered.any():
        return []

    ref = float(np.median(rms[covered]))   # niveau typique de la voix déjà transcrite
    floor = float(np.percentile(rms, 20))
    thresh = max(0.014, floor * 2.8, 0.32 * ref)
    todo = (rms > thresh) & ~covered

    regions = []
    start = None
    holes = 0
    for i in range(n):
        if todo[i]:
            if start is None:
                start = i
            holes = 0
        elif start is not None:
            holes += 1
            if holes > 4:
                end = i - holes
                if (end - start) * hop / sr >= min_len:
                    regions.append((start * hop / sr, (end + 1) * hop / sr))
                start = None
                holes = 0
    if start is not None and (n - 1 - start) * hop / sr >= min_len:
        regions.append((start * hop / sr, n * hop / sr))

    # Filtre spectral : la voix doit dominer (rejette musique basse fréquence, bruits secs)
    kept = []
    for r_s, r_e in regions:
        seg = audio[int(r_s * sr):int(r_e * sr)]
        if len(seg) < 256:
            continue
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)))) ** 2
        freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
        total = float(np.sum(spec)) + 1e-12
        voice = float(np.sum(spec[(freqs >= 200) & (freqs <= 3400)]))
        if voice / total >= 0.34:
            kept.append((r_s, r_e))
    return kept


def recover_missed_speech(model, audio, sr: int, words: list, lang_resolver, beam: int) -> list:
    """
    Seconde passe prudente (sans VAD) sur les zones vocales non transcrites (dès 0.20s).
    Un résultat n'est gardé que s'il est court, confiant et pas une hallucination connue ni un 'eh' fantôme.
    """
    if sr != 16000:
        return []
    regions = find_uncovered_speech_regions(audio, sr, words, min_len=RECOVER_MIN_LEN_SEC)
    if not regions:
        return []
    new_words = []
    total = len(audio) / sr
    max_regions = max(60, int(total / 1.5))
    for r_start, r_end in regions[:max_regions]:
        s = max(0.0, r_start - 0.16)
        e = min(total, r_end + 0.16)
        chunk = ol.normalize_chunk_audio(audio[int(s * sr):int(e * sr)])
        if len(chunk) < int(0.18 * sr):
            continue
        zone_lang = lang_resolver(0.5 * (r_start + r_end))
        try:
            segs, _info = model.transcribe(
                chunk, language=zone_lang, beam_size=beam, best_of=beam, word_timestamps=True,
                vad_filter=False, condition_on_previous_text=False,
                initial_prompt=ol.prompt_for_lang(zone_lang),
                no_speech_threshold=0.60, log_prob_threshold=-1.0, compression_ratio_threshold=2.4,
                temperature=[0.0, 0.2],
            )
            max_toks = max(10, int((e - s) * 6))
            for seg in segs:
                seg_no_speech = float(getattr(seg, "no_speech_prob", 0.0))
                seg_logprob = float(getattr(seg, "avg_logprob", 0.0))
                if seg_no_speech > 0.65 or seg_logprob < -1.1:
                    continue
                cleaned = clean_text(seg.text or "", zone_lang)
                if not cleaned or is_known_hallucination(cleaned):
                    continue
                toks = [t for t in cleaned.split() if any(c.isalnum() for c in t)]
                if not toks or len(toks) > max_toks:
                    continue
                for w in (seg.words or []):
                    w_str = (w.word or "").strip()
                    w_str = _OPEN_MOUTH_ANNOTATION_RE.sub("(BO)", w_str)
                    w_str = _CLOSED_MOUTH_ANNOTATION_RE.sub("(BF)", w_str)
                    if not w_str or not any(c.isalnum() for c in w_str):
                        continue
                    w_prob = float(getattr(w, "probability", 0.75))
                    w_norm_c = norm_word(w_str)
                    if w_norm_c in _PHANTOM_SHORT_INTERJECTIONS and (len(toks) == 1 and w_prob < 0.75):
                        continue
                    ws = s + float(w.start if w.start is not None else seg.start)
                    we = s + float(w.end if w.end is not None else seg.end)
                    if we <= ws + 0.001:
                        we = ws + 0.08
                    max_w_dur = max_plausible_word_duration(w_str, zone_lang)
                    if we - ws > max_w_dur:
                        we = ws + max_w_dur

                    # Ne pas rejeter un mot rattrapé s'il chevauche <= 50 ms un mot existant (recaler la borne)
                    severe_overlap = False
                    for x in words:
                        xs = float(x["start"])
                        xe = min(float(x["end"]), xs + max_plausible_word_duration(x.get("word", ""), str(x.get("lang") or zone_lang)))
                        ov = min(we, xe) - max(ws, xs)
                        if ov > 0.05:
                            severe_overlap = True
                            break
                        elif ov > 0.0:
                            if ws < xs:
                                we = min(we, xs)
                            else:
                                ws = max(ws, xe)
                    if severe_overlap or we - ws < 0.06:
                        continue
                    new_words.append({
                        "word": w_str,
                        "start": round(ws, 3),
                        "end": round(we, 3),
                        "prob": w_prob,
                        "no_speech_prob": seg_no_speech,
                        "lang": zone_lang,
                    })
        except Exception:
            continue
    if new_words:
        print_info(f"[Rattrapage vocal] {len(new_words)} mot(s) récupéré(s) dans les zones non couvertes.")
    return new_words


def build_transcribe_options(lang_param, beam: int) -> dict:
    """
    Options de décodage haute fidélité pour faster-whisper :
    - Décodage séquentiel complet (vad_filter=False, sans hallucination_silence_threshold destructif)
      afin de ne jamais amputer les attaques de phrases ni les répliques sur fond musical.
    - Alignement DTW unitaire (word_timestamps=True) avec ponctuation naturelle.
    - AUCUNE pénalité de répétition ni interdiction de n-grammes : elles pénalisent « the », « to »,
      « je », « de »... déjà prononcés dans la phrase et provoquaient des mots manquants/substitués.
      Les vraies boucles d'hallucination restent contenues par compression_ratio_threshold, la cascade
      de températures et la déduplication aval (deduplicate_adjacent_words).
    - Amorce de style uniquement dans la langue réellement décodée (jamais de prompt français sur
      de l'anglais ou en détection automatique : il pousse Whisper à traduire/déformer).
    """
    opts = dict(
        language=lang_param,
        beam_size=beam,
        best_of=beam,
        patience=1.0,
        word_timestamps=True,
        vad_filter=False,
        condition_on_previous_text=False,
        no_speech_threshold=0.60,
        log_prob_threshold=-1.0,
        compression_ratio_threshold=2.4,
        temperature=[0.0, 0.2, 0.4],
        hallucination_silence_threshold=None,
    )
    prompt = ol.prompt_for_lang(lang_param)
    if prompt:
        opts["initial_prompt"] = prompt
    return opts


def process_whisper_segment(segment, seg_lang: str, offset: float, audio_data, audio_sr: int) -> list:
    """
    Convertit un segment faster-whisper en mots horodatés nettoyés (échelle de temps globale) :
    nettoyage du texte, rejet des hallucinations/fuites de prompt, conversion des onomatopées en
    (BO)/(BF), repli de découpage si Whisper n'a fourni aucun mot, étiquetage de langue.
    `offset` = début (s) du bloc audio décodé dans le fichier complet.
    """
    seg_text = (segment.text or "").strip()
    if not seg_text or not any(c.isalnum() for c in seg_text):
        return []
    seg_no_speech_p = float(getattr(segment, "no_speech_prob", 0.0))
    cleaned_seg = clean_text(seg_text, seg_lang)
    if not cleaned_seg or not any(c.isalnum() for c in cleaned_seg):
        return []
    norm_seg = re.sub(r"[^\w]", "", cleaned_seg).lower()
    if norm_seg in _PROMPT_LEAK_WORDS or norm_seg == "transcription" or "amaraorg" in norm_seg:
        print_info(f"[Filtre segment] Fuite de prompt rejetée : « {cleaned_seg} »")
        return []
    if is_known_hallucination(cleaned_seg):
        return []

    seg_start = float(segment.start) + offset
    seg_end = float(segment.end) + offset
    seg_words = []
    for w in (segment.words or []):
        w_str = (w.word or "").strip()
        w_str = _OPEN_MOUTH_ANNOTATION_RE.sub("(BO)", w_str)
        w_str = _CLOSED_MOUTH_ANNOTATION_RE.sub("(BF)", w_str)
        w_str = _CLOSED_MOUTH_TOKEN_RE.sub("(BF)", w_str)
        w_str = _OPEN_MOUTH_TOKEN_RE.sub("(BO)", w_str)
        if w_str and not any(c.isalnum() for c in w_str):
            if seg_words and re.fullmatch(r"[?!.…,;:]+", w_str):
                seg_words[-1]["word"] = seg_words[-1]["word"].rstrip(",;:") + w_str
            continue
        if not w_str:
            continue
        clean_w = re.sub(r"[^\w]", "", w_str).lower()
        if clean_w in _PROMPT_LEAK_WORDS or clean_w in ("transcription", "transcriptionfidele"):
            continue
        seg_words.append({
            "word": w_str,
            "start": (float(w.start) + offset) if w.start is not None else seg_start,
            "end": (float(w.end) + offset) if w.end is not None else seg_end,
            "prob": float(getattr(w, "probability", 0.85)),
            "no_speech_prob": seg_no_speech_p,
            "lang": seg_lang,
        })

    if not seg_words:
        toks = [t for t in cleaned_seg.split() if any(c.isalnum() for c in t)]
        if toks:
            step = max(0.1, seg_end - seg_start) / len(toks)
            for i, tok in enumerate(toks):
                seg_words.append({
                    "word": tok,
                    "start": seg_start + i * step,
                    "end": seg_start + (i + 1) * step,
                    "prob": 0.75,
                    "no_speech_prob": seg_no_speech_p,
                    "lang": seg_lang,
                })
    if not seg_words:
        return []

    seg_words = sanitize_words(merge_split_french_words(seg_words), audio_data=audio_data, sr=audio_sr)
    if audio_data is not None and audio_sr > 0:
        seg_words = filter_hallucinated_and_classify_emotional_words(seg_words, audio_data, sr=audio_sr)
    return seg_words


def translate_phrases_inplace(phrases: list, translator, audio_data=None, sr: int = 16000) -> int:
    """
    Traduit et adapte en français pour le doublage les répliques anglaises (phrase["lang"] == "en")
    en générant les 4 versions d'adaptation (Fidèle, Adaptée Doublage, Synchronisation, Courte),
    les scores des 7 critères et le contrôle qualité (10 vérifications), puis recale les mots
    sur la trajectoire temporelle de la voix d'origine.
    Le texte source est conservé dans phrase["source_text"] et les mots sources anglais
    calibrés dans phrase["source_words"].
    Retourne le nombre de répliques traduites.
    """
    if translator is None or not phrases:
        return 0
    idx = [i for i, p in enumerate(phrases) if p.get("lang") == "en" and not p.get("translated")]
    if not idx:
        return 0

    ctx_info = oa.ContextAndEmotionAnalyzer.extract_dialogue_context(phrases)
    prefer_vous = bool(ctx_info.get("prefer_vous", False))
    rms_vals = [float(p.get("_acoustic_profile", {}).get("rms", 0.0)) for p in phrases if p.get("_acoustic_profile")]
    scene_rms_med = float(np.median([r for r in rms_vals if r > 1e-5])) if any(r > 1e-5 for r in rms_vals) else 0.03

    # Profilage de genre par locuteur basé sur la fréquence fondamentale (F0 pitch médian)
    speaker_pitches = {}
    for p in phrases:
        spk = p.get("speaker") or "SPEAKER_00"
        pitch = float(p.get("_acoustic_profile", {}).get("pitch", 0.0))
        if pitch > 60:
            speaker_pitches.setdefault(spk, []).append(pitch)

    speaker_genders = {}
    for spk, plist in speaker_pitches.items():
        med_pitch = float(np.median(plist))
        speaker_genders[spk] = "M" if med_pitch < 165 else "F"

    src_texts = [phrases[i]["text"] for i in idx]
    if hasattr(translator, "translate_candidates_many"):
        cand_lists = translator.translate_candidates_many(src_texts, num_hypotheses=4)
    else:
        single_outs = translator.translate_many(src_texts)
        cand_lists = [[s] if s else [] for s in single_outs]

    engine = oa.DubbingAdaptationEngine()
    done = 0
    for i, raw_cands in zip(idx, cand_lists):
        if not raw_cands:
            continue
        try:
            cleaned_cands = []
            for rc in raw_cands:
                c_fr = finalize_phrase_text(clean_text(rc, "fr"))
                if c_fr and c_fr not in cleaned_cands:
                    cleaned_cands.append(c_fr)
            if not cleaned_cands:
                continue

            p = phrases[i]
            clamp_phrase_duration_safeguard(p, audio_data=audio_data, sr=sr, stage="avant-traduction")
            src_en = p["text"]
            dur = max(0.15, float(p.get("end", 0.0)) - float(p.get("start", 0.0)))
            ac = p.get("_acoustic_profile") or {}
            emo_info = oa.ContextAndEmotionAnalyzer.detect_emotion_and_register(
                text=cleaned_cands[0],
                src_text=src_en,
                words=p.get("words"),
                audio_rms=float(ac.get("rms", 0.0)),
                f0_median=float(ac.get("pitch", 0.0)),
                f0_iqr=float(ac.get("pitch_iqr", 0.0)),
                spectral_flatness=float(ac.get("flatness", 0.0)),
                hnr_db=float(ac.get("hnr_db", 10.0)),
                scene_rms_median=scene_rms_med,
            )
            emotion = emo_info["emotion"]
            register = emo_info["register"]

            spk_code = p.get("speaker") or "SPEAKER_00"
            spk_gender = speaker_genders.get(spk_code, "M")
            adapt_res = engine.generate_adaptations_for_segment(
                src_text=src_en,
                neural_candidates=cleaned_cands,
                duration=dur,
                emotion=emotion,
                register=register,
                prefer_vous=prefer_vous,
                source_lang="en",
                speaker_gender=spk_gender,
            )
            chosen_fr = finalize_phrase_text(adapt_res["selected_text"])
            tokens = ol.split_tokens(chosen_fr)
            if not chosen_fr or not tokens:
                continue

            src_words_snapshot = [dict(w) for w in p.get("words", [])]
            retimed_words, pause_boundaries = ol.retime_words(src_words_snapshot, tokens, return_groups=True)

            p["source_text"] = src_en
            p["source_words"] = src_words_snapshot
            p["source_pause_boundaries"] = pause_boundaries
            p["text"] = chosen_fr
            p["words"] = retimed_words
            if p["words"]:
                p["words"][-1]["word"] = re.sub(r"[,;]+$", "", p["words"][-1]["word"]).strip() or p["words"][-1]["word"]
                p["end"] = round(max(float(p["start"]) + 0.15, float(p["words"][-1]["end"])), 3)
            p["lang"] = "fr"
            p["translated"] = True
            p["emotion"] = emotion
            p["register"] = register
            p["adaptation_bundle"] = adapt_res
            clamp_phrase_duration_safeguard(p, audio_data=audio_data, sr=sr, stage="après-traduction")
            done += 1
        except Exception as e_ph:
            print_info(f"Avertissement adaptation réplique {i} ({e_ph}) : réplique conservée.")
    return done


def transcribe_chunked(mdl, audio_data, audio_sr: int, silence_intervals: list, fixed_lang, allowed,
                       beam: int, translator=None, ensure_translator=None) -> tuple:
    """
    Moteur de transcription par blocs de parole (remplace le décodage « fichier entier ») :
      1. zones de parole (Silero VAD + îlots vocaux 180-3600 Hz) -> unités ;
      2. langue : imposée (avec garde-fou bilingue automatique), ou identifiée par unité (FR/EN ou libre) puis lissée ;
      3. blocs de même langue (< 26 s) normalisés localement et décodés séparément dans LEUR langue ;
      4. mots recalés sur la parole réelle (plus de mots étirés dans les silences) ;
      5. passe de rattrapage sur les zones vocales non transcrites.
    Retourne (mots, langue_dominante, nb_segments_live, stats_langues).
    """
    total = len(audio_data) / float(audio_sr)
    core, padded = ol.detect_speech_regions(audio_data, audio_sr, silence_intervals)
    if not padded:
        return [], (fixed_lang or "fr"), 0, {}

    last_pct = [12]

    def _lid_progress(i, n):
        pct = 12 + int(16 * i / max(1, n))
        if pct > last_pct[0]:
            last_pct[0] = pct
            print_progress(pct, 100, f"Identification des langues ({i}/{n})...")

    chunks = ol.resolve_chunks_for_audio(
        mdl, audio_data, audio_sr, padded, fixed_lang, allowed,
        on_progress=(_lid_progress if not fixed_lang else None), log=print_info
    )

    lang_time = {}
    for cs, ce, cl, _ in chunks:
        lang_time[cl] = lang_time.get(cl, 0.0) + (ce - cs)
    dominant = max(lang_time, key=lang_time.get) if lang_time else (fixed_lang or "fr")
    if len(lang_time) > 1 or not fixed_lang:
        tot_t = sum(lang_time.values()) or 1.0
        print_info("Langues détectées : " + " / ".join(
            f"{k.upper()} {100.0 * v / tot_t:.0f}%" for k, v in sorted(lang_time.items(), key=lambda kv: -kv[1])))

    if "en" in lang_time and translator is None and ensure_translator is not None:
        translator = ensure_translator()

    def _decode(clip, lang):
        segs = list(mdl.transcribe(clip, **build_transcribe_options(lang, beam))[0])
        dur = sum(max(0.01, s.end - s.start) for s in segs)
        score = (sum(float(getattr(s, "avg_logprob", -1.0)) * max(0.01, s.end - s.start) for s in segs) / dur) if segs else -9.0
        return segs, score

    collected, seg_counter = [], 0
    ok_chunks, failed_chunks = 0, 0
    n_chunks = len(chunks)
    for ci, (cs, ce, c_lang, c_weak) in enumerate(chunks):
        a0 = max(0.0, cs - 0.16)
        a1 = min(total, ce + 0.16)
        clip = ol.normalize_chunk_audio(audio_data[int(a0 * audio_sr):int(a1 * audio_sr)])
        if len(clip) < int(0.2 * audio_sr):
            continue
        pct = 30 + int(55 * (ci + 1) / n_chunks)
        print_progress(min(85, pct), 100, f"Transcription en cours ({format_timecode(min(total, ce))[:8]} / {format_timecode(total)[:8]})...")
        try:
            segs, score = _decode(clip, c_lang)
            # Passage ambigu : on décode aussi dans l'autre langue et on garde la plus plausible
            if c_weak and allowed and len(allowed) > 1:
                alt = next((l for l in allowed if l != c_lang), None)
                if alt:
                    alt_segs, alt_score = _decode(clip, alt)
                    if alt_score > score + 0.10:
                        segs, c_lang = alt_segs, alt
                        if c_lang == "en" and translator is None and ensure_translator is not None:
                            translator = ensure_translator()
            ok_chunks += 1
        except Exception as e:
            failed_chunks += 1
            # Erreur systématique (ex: CUDA/cuDNN défaillant) : on remonte pour laisser le repli CPU agir
            if ok_chunks == 0 and failed_chunks >= 2:
                raise
            print_info(f"Bloc {ci + 1}/{n_chunks} ignoré ({e})")
            continue

        for segment in segs:
            seg_words = process_whisper_segment(segment, c_lang, a0, audio_data, audio_sr)
            if not seg_words:
                continue
            collected.extend(seg_words)
            live_words = refine_word_boundaries_acoustically([dict(x) for x in seg_words], audio_data, sr=audio_sr)
            live_phrases = segment_words_into_clean_phrases(
                live_words, silence_intervals=silence_intervals, pause_threshold=0.45,
                lang=c_lang, audio_data=audio_data, sr=audio_sr)
            translate_phrases_inplace(live_phrases, translator)
            for lp in live_phrases:
                seg_counter += 1
                print_live_segment({
                    "id": seg_counter, "speaker": "SPEAKER_00",
                    "start": lp["start"], "end": lp["end"],
                    "text": lp["text"], "words": lp.get("words", []),
                })

    # Rattrapage des zones vocales ignorées (langue = celle du bloc le plus proche)
    mids = [0.5 * (c[0] + c[1]) for c in chunks]

    def _lang_at(t):
        if not chunks:
            return fixed_lang or "fr"
        return chunks[min(range(len(mids)), key=lambda k: abs(mids[k] - t))][2]

    try:
        print_progress(86, 100, "Rattrapage des passages non transcrits...")
        collected_sorted = sorted(collected, key=lambda x: x["start"])
        extra = recover_missed_speech(mdl, audio_data, audio_sr, collected_sorted, _lang_at, beam)
        if extra:
            collected.extend(extra)
    except Exception:
        pass

    collected = sanitize_words(collected, audio_data=audio_data, sr=audio_sr)
    collected = ol.snap_words_to_speech(collected, core)
    collected = deduplicate_adjacent_words(collected)
    collected = sanitize_words(merge_split_french_words(collected), audio_data=audio_data, sr=audio_sr)
    collected = filter_hallucinated_and_classify_emotional_words(collected, audio_data, sr=audio_sr)
    collected = refine_word_boundaries_acoustically(collected, audio_data, sr=audio_sr)
    return collected, dominant, seg_counter, lang_time


def finalize_phrase_text(text: str) -> str:
    """Retire la virgule/point-virgule traînants en fin de réplique (conserve ? ! … . et (BO)/(BF))."""
    return re.sub(r"[\s,;]+$", "", text).strip()


def tighten_phrase_boundaries_acoustically(p_start: float, p_end: float, p_words: list,
                                           silence_intervals: list = None,
                                           audio_data=None, sr: int = 16000,
                                           prev_end_sec: float = 0.0,
                                           next_start_sec: float = None,
                                           max_expected_dur: float = None) -> tuple:
    """
    Synchronise les bornes de la réplique (p_start, p_end) sur l'enveloppe acoustique
    réelle de la voix (attaque et extinction vocales) et les bornes calibrées des mots,
    en garantissant la séparation minimale avec les répliques voisines.
    """
    if not p_words:
        return p_start, p_end

    raw_start = max(0.0, float(p_words[0]["start"]))
    last_start = float(p_words[-1]["start"])
    raw_end = max(raw_start + MIN_PHRASE_DUR_SEC, last_start + 0.08, float(p_words[-1]["end"]))

    # 1. Calage acoustique fin sur l'attaque vocale (début de parole) et l'extinction vocale (fin de parole)
    if audio_data is not None and len(audio_data) > 0 and sr > 0:
        max_la = min(0.22, max(0.04, (raw_end - raw_start) * 0.40))
        refined_start = detect_vocal_onset(
            audio_data, raw_start, prev_end_sec=prev_end_sec, sr=sr,
            max_lookback=0.08, max_lookahead=max_la
        )
        first_word_end = float(p_words[0].get("end", raw_end))
        if refined_start < first_word_end - 0.05:
            raw_start = refined_start

        trimmed_end = trim_speech_end_acoustically(
            audio_data, raw_start, raw_end, sr=sr, blank_thresh_sec=0.10, max_expected_dur=max_expected_dur
        )
        raw_end = max(raw_start + MIN_PHRASE_DUR_SEC, last_start + 0.06, trimmed_end)

    # 2. Respect des intervalles de silence franc détectés en bordure de phrase
    if silence_intervals:
        for s_s, s_e in silence_intervals:
            if s_s <= raw_start + 0.02 and s_e > raw_start + 0.03 and s_e < raw_end - 0.12:
                raw_start = max(raw_start, s_e - 0.01)
            if s_s > raw_start + 0.12 and s_s < raw_end - 0.02 and s_e >= raw_end - 0.02:
                raw_end = max(raw_start + MIN_PHRASE_DUR_SEC, last_start + 0.06, min(raw_end, s_s + 0.02))

    p_start = round(max(0.0, raw_start), 3)
    p_end = round(max(p_start + MIN_PHRASE_DUR_SEC, last_start + 0.08, raw_end), 3)

    if next_start_sec is not None and next_start_sec < 900000.0:
        if p_end > next_start_sec - MIN_PHRASE_GAP_SEC:
            p_end = max(p_start + MIN_PHRASE_DUR_SEC, round(next_start_sec - MIN_PHRASE_GAP_SEC, 3))

    p_words[0]["start"] = p_start
    p_words[-1]["end"] = round(min(float(p_words[-1]["end"]), p_end), 3)
    if p_words[-1]["end"] <= p_words[-1]["start"] + 0.04:
        p_words[-1]["end"] = round(min(p_end, p_words[-1]["start"] + 0.08), 3)

    return p_start, p_end


def snap_segments_to_tenth_grid(segments: list) -> list:
    """
    Arrondit en toute fin de pipeline (règle absolue 0.1 s half-up via `snap_tenth`) :
    - `start`, `end`, `duration` de chaque réplique ;
    - chaque séparateur `INNER` ;
    - résout tout conflit de chevauchement par pas de 0.1 s (écart min = 0.1 s entre répliques,
      durée min = 0.2 s par réplique) ;
    - garantit `start < inner_1 < ... < inner_n < end` avec >= 0.1 s des bornes START/END
      et >= 0.3 s entre deux INNER traduits (>= 0.1 s en natif).
    """
    if not segments:
        return segments

    def _filter_seps_on_grid(seps, s_val, e_val, text_val, is_translated):
        if not seps or (e_val - s_val) <= 1.0:
            return []
        min_inner_step = INNER_MIN_INTERVAL_SEC if is_translated else MIN_PHRASE_GAP_SEC
        kept = []
        for sep in seps:
            t_sep = snap_tenth(float(sep.get("time", 0.0)))
            s_idx = int(sep.get("split_index", 0))
            if t_sep < snap_tenth(s_val + MIN_PHRASE_GAP_SEC) or t_sep > snap_tenth(e_val - MIN_PHRASE_GAP_SEC):
                continue
            if text_val and is_translated and not _is_valid_french_split_index(text_val, s_idx, allow_emphatic_pause=True):
                continue
            if kept:
                if t_sep < snap_tenth(kept[-1]["time"] + min_inner_step) or s_idx <= kept[-1]["split_index"]:
                    continue
            kept.append({"time": t_sep, "split_index": s_idx})
        return kept

    for idx, seg in enumerate(segments):
        s = max(0.0, snap_tenth(float(seg.get("start", 0.0))))
        e = snap_tenth(float(seg.get("end", s + MIN_PHRASE_DUR_SEC)))
        if e < snap_tenth(s + MIN_PHRASE_DUR_SEC):
            e = snap_tenth(s + MIN_PHRASE_DUR_SEC)

        if idx > 0:
            prev = segments[idx - 1]
            # Écart minimal de 0.1 s sur la grille 0.1 s (en reculant d'abord la fin de la réplique précédente)
            max_prev_end = snap_tenth(s - MIN_PHRASE_GAP_SEC)
            if prev["end"] > max_prev_end:
                min_prev_end = snap_tenth(prev["start"] + MIN_PHRASE_DUR_SEC)
                if max_prev_end >= min_prev_end:
                    prev["end"] = max_prev_end
                else:
                    prev["end"] = min_prev_end
                    s = snap_tenth(prev["end"] + MIN_PHRASE_GAP_SEC)
                    if e < snap_tenth(s + MIN_PHRASE_DUR_SEC):
                        e = snap_tenth(s + MIN_PHRASE_DUR_SEC)
                prev["duration"] = snap_tenth(max(MIN_PHRASE_DUR_SEC, prev["end"] - prev["start"]))
                prev["end_timecode"] = format_timecode(prev["end"])
                if prev.get("words"):
                    prev["words"][-1]["end"] = min(prev["words"][-1]["end"], prev["end"])
                prev["separators"] = _filter_seps_on_grid(
                    prev.get("separators", []), prev["start"], prev["end"],
                    prev.get("text", ""), bool(prev.get("source_text") or prev.get("translated"))
                )

        seg["start"] = s
        seg["end"] = e
        seg["duration"] = snap_tenth(max(MIN_PHRASE_DUR_SEC, e - s))
        seg["start_timecode"] = format_timecode(s)
        seg["end_timecode"] = format_timecode(e)
        if seg.get("words"):
            seg["words"][0]["start"] = s
            seg["words"][-1]["end"] = min(e, snap_tenth(float(seg["words"][-1]["end"])))
            if seg["words"][-1]["end"] <= float(seg["words"][-1]["start"]):
                seg["words"][-1]["end"] = e
        is_trans = bool(seg.get("source_text") or seg.get("translated"))
        seg["separators"] = _filter_seps_on_grid(
            seg.get("separators", []), s, e, seg.get("text", ""), is_trans
        )

    return segments


def transcribe_with_gladia(audio_path: str, api_key: str, lang_param: str, num_speakers: int, total_duration: float = 0.0) -> tuple:
    """
    Exécute la transcription vocale via l'API Gladia v2 (modèle Solaria).
    Prend en charge le téléversement multipart, le lancement du job asynchrone,
    le suivi de progression en direct, la diarisation et l'extraction des horodatages de mots.
    """
    clean_key = (api_key or "").strip()
    if not clean_key:
        clean_key = "sk_gladia_329ab1b6be0948b59240530dee458a2b"

    print_progress(10, 100, "Préparation de l'audio pour l'API Gladia...")
    if not os.path.isfile(audio_path):
        raise FileNotFoundError(f"Fichier audio introuvable : {audio_path}")

    # 1. Téléversement multipart du fichier audio vers Gladia v2/upload
    boundary = uuid.uuid4().hex
    filename = os.path.basename(audio_path)
    file_size = os.path.getsize(audio_path)
    print_progress(15, 100, f"Téléversement vers Gladia AI ({file_size / (1024*1024):.1f} Mo)...")

    with open(audio_path, "rb") as f:
        file_bytes = f.read()

    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(f'Content-Disposition: form-data; name="audio"; filename="{filename}"\r\n'.encode("utf-8"))
    body.extend(b"Content-Type: audio/wav\r\n\r\n")
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    upload_req = urllib.request.Request("https://api.gladia.io/v2/upload", data=bytes(body), headers={
        "x-gladia-key": clean_key,
        "Content-Type": f"multipart/form-data; boundary={boundary}"
    })

    try:
        with urllib.request.urlopen(upload_req, timeout=120) as resp:
            upload_res = json.loads(resp.read().decode("utf-8"))
    except Exception as e_up:
        raise RuntimeError(f"Échec de l'envoi du fichier à Gladia : {e_up}")

    audio_url = upload_res.get("audio_url")
    if not audio_url:
        raise RuntimeError("Gladia n'a pas renvoyé d'audio_url valide.")

    # 2. Lancement du job de transcription v2/pre-recorded
    print_progress(25, 100, "Initialisation de la transcription Gladia (IA Solaria)...")
    payload = {
        "audio_url": audio_url,
        "model": "solaria-1",
        "diarization": True,
        "sentences": True,
    }
    if num_speakers > 0:
        payload["diarization_config"] = {
            "number_of_speakers": num_speakers
        }

    # Configuration des langues conforme Gladia API v2 (language_config)
    lang_clean = (lang_param or "").strip().lower()
    if "+" in lang_clean:
        langs = [l.strip().lower() for l in lang_clean.split("+") if l.strip()]
        payload["language_config"] = {
            "languages": langs,
            "code_switching": True
        }
    elif lang_clean and lang_clean not in ("auto", "libre", ""):
        payload["language_config"] = {
            "languages": [lang_clean],
            "code_switching": False
        }
    else:
        payload["language_config"] = {
            "languages": [],
            "code_switching": True
        }

    job_req = urllib.request.Request("https://api.gladia.io/v2/pre-recorded",
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers={
                                         "x-gladia-key": clean_key,
                                         "Content-Type": "application/json"
                                     })
    job_res = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(job_req, timeout=30) as resp2:
                job_res = json.loads(resp2.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as e_job:
            err_body = ""
            try:
                err_body = e_job.read().decode("utf-8")
            except Exception:
                pass
            if attempt < 3 and ("Failed to fetch audio" in err_body or "not ready" in err_body.lower() or e_job.code == 400):
                time.sleep(2.0)
                continue
            raise RuntimeError(f"Échec d'initialisation du job Gladia ({e_job}) : {err_body}")
        except Exception as e_job:
            if attempt < 3:
                time.sleep(2.0)
                continue
            raise RuntimeError(f"Échec d'initialisation du job Gladia : {e_job}")

    result_url = job_res.get("result_url")
    if not result_url:
        raise RuntimeError("Gladia n'a pas renvoyé de result_url.")

    # 3. Boucle de suivi de progression
    poll_pct = 30
    poll_start = time.time()
    final_res = None
    while True:
        time.sleep(2.0)
        p_req = urllib.request.Request(result_url, headers={"x-gladia-key": clean_key})
        try:
            with urllib.request.urlopen(p_req, timeout=30) as p_resp:
                p_data = json.loads(p_resp.read().decode("utf-8"))
        except Exception as e_poll:
            print_info(f"Attente réseau Gladia : {e_poll}")
            continue

        status = p_data.get("status")
        elapsed = int(time.time() - poll_start)
        if status == "done":
            final_res = p_data
            print_progress(90, 100, f"Transcription Gladia terminée en {elapsed}s ! Synchronisation...")
            break
        elif status == "error":
            err_code = p_data.get("error_code") or str(p_data)
            raise RuntimeError(f"Erreur Gladia : {err_code}")
        else:
            poll_pct = min(88, poll_pct + 4)
            print_progress(poll_pct, 100, f"Transcription Gladia en cours ({elapsed}s)...")

    # 4. Traitement des répliques et des mots
    res_obj = final_res.get("result", {})
    trans_obj = res_obj.get("transcription", {})
    langs = trans_obj.get("languages", [])
    det_lang = langs[0] if langs else (lang_param or "fr")

    utterances = trans_obj.get("utterances", [])
    if not utterances:
        sent_results = trans_obj.get("sentences", {})
        if isinstance(sent_results, dict):
            utterances = sent_results.get("results", [])
        elif isinstance(sent_results, list):
            utterances = sent_results

    collected_words = []
    seg_counter = 0

    for utt in utterances:
        spk = utt.get("speaker", 0)
        if isinstance(spk, (int, float)) or (isinstance(spk, str) and spk.isdigit()):
            spk_label = f"SPEAKER_{int(spk):02d}"
        else:
            spk_label = str(spk or "SPEAKER_00")

        utt_words = utt.get("words", [])
        utt_lang = str(utt.get("language") or det_lang or "fr")[:2].lower()
        raw_u_text = utt.get("text") or utt.get("sentence") or ""
        u_text = clean_text(raw_u_text, utt_lang)

        live_seg_words = []
        for w in utt_words:
            w_str = (w.get("word") or "").strip()
            if not w_str or not any(c.isalnum() for c in w_str):
                continue
            w_s_raw = w.get("start") if w.get("start") is not None else w.get("time_begin", 0.0)
            w_e_raw = w.get("end") if w.get("end") is not None else w.get("time_end", float(w_s_raw) + 0.08)
            w_start = round(float(w_s_raw), 3)
            w_end = round(float(w_e_raw), 3)
            w_prob = round(float(w.get("confidence", 0.95)), 2)
            w_dict = {
                "word": w_str,
                "start": w_start,
                "end": max(w_start + 0.04, w_end),
                "prob": w_prob,
                "speaker": spk_label,
                "lang": str(w.get("language") or utt_lang)[:2].lower()
            }
            collected_words.append(w_dict)
            live_seg_words.append(w_dict)

        if not live_seg_words and u_text:
            u_start = round(float(utt.get("start", 0.0)), 3)
            u_end = round(float(utt.get("end", u_start + 0.5)), 3)
            toks = [t for t in u_text.split() if any(c.isalnum() for c in t)]
            if toks:
                dur = max(0.1, u_end - u_start)
                step = dur / len(toks)
                for ti, tok in enumerate(toks):
                    w_dict = {
                        "word": tok,
                        "start": round(u_start + ti * step, 3),
                        "end": round(u_start + (ti + 1) * step, 3),
                        "prob": 0.90,
                        "speaker": spk_label,
                        "lang": utt_lang
                    }
                    collected_words.append(w_dict)
                    live_seg_words.append(w_dict)

        if live_seg_words:
            seg_counter += 1
            print_live_segment({
                "id": seg_counter,
                "speaker": spk_label,
                "start": live_seg_words[0]["start"],
                "end": live_seg_words[-1]["end"],
                "text": u_text if u_text else " ".join(w["word"] for w in live_seg_words),
                "words": live_seg_words
            })

    collected_words = sanitize_words(collected_words)
    collected_words = deduplicate_adjacent_words(collected_words)
    collected_words = sanitize_words(merge_split_french_words(collected_words))
    return collected_words, det_lang, seg_counter


def main():
    parser = argparse.ArgumentParser(description="OmeRyth STT Worker – Haute Précision")
    parser.add_argument("--audio", required=True, help="Chemin du fichier audio WAV")
    parser.add_argument("--num-speakers", type=int, default=0, help="Nombre de locuteurs attendus (0 = auto)")
    parser.add_argument("--lang", default="fr", help="Langue : fr, en, es..., auto (détection libre par passage) ou fr+en (bilingue : FR/EN détectés réplique par réplique)")
    parser.add_argument("--translate-to", default="fr", choices=["none", "fr"], help="fr = traduit automatiquement les répliques anglaises en français (hors-ligne)")
    parser.add_argument("--decoding", default="chunked", choices=["chunked", "full"], help="chunked = décodage par blocs de parole (recommandé) ; full = fichier entier (ancien mode)")
    parser.add_argument("--engine", default="whisper", choices=["whisper", "gladia"], help="Moteur de transcription")
    parser.add_argument("--gladia-key", default="sk_gladia_329ab1b6be0948b59240530dee458a2b", help="Clé API Gladia")
    parser.add_argument("--model", default="medium", help="Modèle faster-whisper (tiny, base, small, medium, large-v2, large-v3)")
    parser.add_argument("--threads", type=int, default=4, help="Nombre de threads CPU")
    parser.add_argument("--device", default="auto", help="Périphérique de calcul (auto, cuda, cpu)")
    parser.add_argument("--compute-type", default="auto", help="Type de calcul (auto, float16, int8_float16, int8)")
    parser.add_argument("--batch-size", type=int, default=16, help="(conservé pour compatibilité, inutilisé)")
    parser.add_argument("--output", required=True, help="Fichier JSON de sortie principal")
    parser.add_argument("--report", required=True, help="Fichier JSON de rapport complet")
    args = parser.parse_args()

    start_time = time.time()
    print_progress(5, 100, f"Initialisation du moteur STT ({args.engine.upper()})...")

    if args.engine == "whisper":
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            print_error(f"Bibliothèque faster-whisper manquante : {e}")
            sys.exit(1)

    model_name = args.model.lower().strip()
    if model_name not in ("tiny", "base", "small", "medium", "large-v2", "large-v3"):
        model_name = "small"
    total_sys_cores = os.cpu_count() or 4
    cpu_threads = max(1, min(args.threads, total_sys_cores * 2))
    try:
        import torch
        torch.set_num_threads(cpu_threads)
    except Exception:
        pass
    lang_param, allowed_langs = ol.parse_lang_mode(args.lang)
    lang_stats = {}

    # ── Traducteur EN -> FR (chargement immédiat si EN/bilingue demandé, ou à la demande si détecté) ──
    translator_box = [None, False]

    def ensure_translator():
        if args.translate_to != "fr":
            return None
        if not translator_box[1]:
            translator_box[1] = True
            local_cache_mt = os.path.abspath("whisper/cache")
            tr = ol.EnFrTranslator(
                cache_dir=local_cache_mt if os.path.isdir(local_cache_mt) else None,
                threads=cpu_threads, log=print_info)
            if tr.load():
                translator_box[0] = tr
        return translator_box[0]

    if args.translate_to == "fr" and lang_param in (None, "en"):
        ensure_translator()
    translator = translator_box[0]

    if not os.path.exists(args.audio):
        print_error(f"Fichier audio introuvable : {args.audio}")
        sys.exit(1)

    # ── Audio : chargement + préparation 16 kHz ──
    raw_audio, raw_sr = load_audio(args.audio)
    audio_data, audio_sr = prepare_whisper_audio(raw_audio, raw_sr)
    total_duration = len(audio_data) / float(audio_sr)
    silence_intervals = detect_silence_intervals(audio_data, sr=audio_sr, min_silence_sec=0.14)
    if silence_intervals:
        print_info(f"Analyse vocale : {len(silence_intervals)} temps morts/silences détectés pour découpage.")

    # ── Choix du périphérique ──
    req_device = args.device.lower().strip()
    req_compute = args.compute_type.lower().strip()
    device, compute_type = "cpu", "int8"
    if req_device in ("auto", "cuda"):
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                device = "cuda"
                supported = ctranslate2.get_supported_compute_types("cuda")
                if req_compute in supported:
                    compute_type = req_compute
                elif "float16" in supported:
                    compute_type = "float16"
                elif "int8_float16" in supported:
                    compute_type = "int8_float16"
                elif "int8" in supported:
                    compute_type = "int8"
                else:
                    compute_type = "float32"
        except Exception:
            device, compute_type = "cpu", "int8"
    else:
        compute_type = "int8" if req_compute == "auto" else req_compute

    def perform_transcription(dev, comp_type):
        nonlocal model_name
        local_cache = os.path.abspath("whisper/cache")
        download_root = local_cache if os.path.isdir(local_cache) else None
        print_progress(10, 100, f"Chargement du modèle {model_name.upper()} sur {dev.upper()} ({comp_type})...")
        try:
            mdl = WhisperModel(model_name, device=dev, compute_type=comp_type,
                               cpu_threads=cpu_threads, download_root=download_root)
        except Exception as e_mdl:
            if model_name != "small":
                print_info(f"Modèle {model_name.upper()} non disponible hors-ligne ({e_mdl}) : repli sur SMALL...")
                model_name = "small"
                mdl = WhisperModel(model_name, device=dev, compute_type=comp_type,
                                   cpu_threads=cpu_threads, download_root=download_root)
            else:
                raise
        beam = 5 if dev == "cuda" else (3 if model_name in ("tiny", "base") else 5)

        # ── Moteur par blocs de parole (par défaut) : langue correcte par réplique, timings sans dérive ──
        if args.decoding == "chunked":
            try:
                words, dom_lang, n_live, stats = transcribe_chunked(
                    mdl, audio_data, audio_sr, silence_intervals, lang_param, allowed_langs, beam,
                    translator_box[0], ensure_translator=ensure_translator)
                lang_stats.update(stats)
                return words, dom_lang, n_live
            except Exception as e_chunk:
                print_info(f"Moteur par blocs indisponible ({e_chunk}) : repli sur le décodage classique...")

        # ── Décodage classique « fichier entier » (repli) ──
        opts = build_transcribe_options(lang_param, beam)
        print_progress(20, 100, f"Transcription en cours ({model_name.upper()} sur {dev.upper()})...")
        seg_iter, inf = mdl.transcribe(audio_data, **opts)
        det_lang = inf.language if inf.language else (lang_param or "fr")
        tot_dur = total_duration

        collected_words = []
        seg_counter = 0
        last_pct = 20

        for segment in seg_iter:
            if tot_dur > 0:
                cur_sec = min(segment.end, tot_dur)
                pct = int(20 + (cur_sec / tot_dur) * 65)
                if pct > last_pct:
                    last_pct = pct
                    print_progress(pct, 100, f"Transcription en cours ({format_timecode(cur_sec)[:8]} / {format_timecode(tot_dur)[:8]})...")

            seg_words = process_whisper_segment(segment, det_lang, 0.0, audio_data, audio_sr)
            if not seg_words:
                continue
            collected_words.extend(seg_words)

            live_words = refine_word_boundaries_acoustically([dict(x) for x in seg_words], audio_data, sr=audio_sr)
            live_phrases = segment_words_into_clean_phrases(
                live_words, silence_intervals=silence_intervals,
                pause_threshold=0.45, lang=det_lang, audio_data=audio_data, sr=audio_sr)
            translate_phrases_inplace(live_phrases, translator)
            for lp in live_phrases:
                seg_counter += 1
                print_live_segment({
                    "id": seg_counter, "speaker": "SPEAKER_00",
                    "start": lp["start"], "end": lp["end"],
                    "text": lp["text"], "words": lp.get("words", []),
                })

        collected_words = sanitize_words(collected_words)
        collected_words = deduplicate_adjacent_words(collected_words)
        collected_words = sanitize_words(merge_split_french_words(collected_words))
        collected_words = filter_hallucinated_and_classify_emotional_words(collected_words, audio_data, sr=audio_sr)
        collected_words = refine_word_boundaries_acoustically(collected_words, audio_data, sr=audio_sr)
        lang_stats[det_lang] = total_duration
        return collected_words, det_lang, seg_counter

    all_words = []
    detected_lang = lang_param or "fr"
    raw_segment_count = 0
    used_device = "cpu"
    used_compute_type = compute_type

    if args.engine == "gladia":
        used_device = "cloud"
        used_compute_type = "api"
        all_words, detected_lang, raw_segment_count = transcribe_with_gladia(
            args.audio, args.gladia_key, lang_param, args.num_speakers, total_duration
        )
    elif device == "cuda":
        try:
            all_words, detected_lang, raw_segment_count = perform_transcription("cuda", compute_type)
            used_device, used_compute_type = "cuda", compute_type
        except Exception as e:
            print_info(f"Notification CUDA ({e}) : bascule automatique sur CPU...")
            try:
                all_words, detected_lang, raw_segment_count = perform_transcription("cpu", "int8")
                used_device, used_compute_type = "cpu", "int8"
            except Exception as e2:
                print_error(f"Échec de la transcription sur CPU : {e2}")
                sys.exit(1)
    else:
        try:
            all_words, detected_lang, raw_segment_count = perform_transcription("cpu", compute_type)
            used_compute_type = compute_type
        except Exception as e:
            print_error(f"Échec de la transcription : {e}")
            sys.exit(1)

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)

    if not all_words:
        print_progress(100, 100, "Aucune parole détectée dans le fichier.")
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump({"segments": []}, f, ensure_ascii=False, indent=2)
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump({"metadata": {"engine": ("OmeRyth STT Cloud (Gladia Solaria-1 API)" if args.engine == "gladia" else "OmeRyth STT (faster-whisper)"),
                                    "audio_file": os.path.abspath(args.audio),
                                    "model": ("Solaria-1" if args.engine == "gladia" else model_name), "language": detected_lang, "total_segments": 0},
                       "segments": []}, f, ensure_ascii=False, indent=2)
        sys.exit(0)

    # ── 1. Découpage en répliques ──
    print_progress(88, 100, "Découpage en phrases naturelles pour la bande rythmo...")
    phrases = segment_words_into_clean_phrases(
        all_words, silence_intervals=silence_intervals, pause_threshold=0.45,
        lang=detected_lang, audio_data=audio_data, sr=audio_sr)

    # ── 2. Diarisation (exécutée avant traduction pour préserver l'intégrité des phrases par locuteur) ──
    num_spk = args.num_speakers
    if num_spk != 1 and len(phrases) > 1:
        if args.engine == "gladia":
            spk_to_id = {}
            for p in phrases:
                spk_candidates = [w.get("speaker") for w in p.get("words", []) if w.get("speaker") is not None]
                if spk_candidates:
                    chosen_spk = max(set(spk_candidates), key=spk_candidates.count)
                else:
                    chosen_spk = p.get("speaker") or "SPEAKER_00"
                m_spk_num = re.search(r"(\d+)", str(chosen_spk))
                if m_spk_num:
                    spk_idx = int(m_spk_num.group(1))
                else:
                    if chosen_spk not in spk_to_id:
                        spk_to_id[chosen_spk] = len(spk_to_id)
                    spk_idx = spk_to_id[chosen_spk]
                p["speaker"] = f"SPEAKER_{spk_idx:02d}"
                p["character_label"] = f"Personnage {spk_idx + 1}"
                p["speaker_confidence"] = 0.92
        else:
            print_progress(89, 100, "Diarisation des répliques (pitch F0 & timbre)...")
            phrases = diarize_clean_phrases(args.audio, phrases, num_spk)
    else:
        for p in phrases:
            p["speaker"] = "SPEAKER_00"
            p.setdefault("character_label", "Personnage 1")
            p.setdefault("speaker_confidence", 0.95)

    # ── 3. Fusion des micro-fragments et mots orphelins (dans la langue source) ──
    phrases = merge_consecutive_same_speaker_phrases(phrases, silence_intervals=silence_intervals,
                                                     max_gap=0.15, max_duration=6.5, max_words=25,
                                                     audio_data=audio_data, sr=audio_sr)
    phrases = resolve_orphan_phrases(phrases, max_duration=6.5, audio_data=audio_data, sr=audio_sr)

    phrases = [p for p in phrases if p.get("text") and any(c.isalnum() for c in p["text"])]
    for p in phrases:
        p_words = [w for w in p.get("words", []) if w.get("word") and any(c.isalnum() for c in w["word"])]
        if not p_words:
            toks = [t for t in p["text"].split() if any(c.isalnum() for c in t)]
            if toks:
                dur = max(0.1, p["end"] - p["start"])
                step = dur / len(toks)
                p_words = [{"word": t, "start": round(p["start"] + i * step, 3),
                            "end": round(p["start"] + (i + 1) * step, 3)} for i, t in enumerate(toks)]
        p["words"] = p_words
    phrases = [p for p in phrases if p.get("words")]

    # ── 3b. Calage acoustique fin des bornes de phrases AVANT traduction (pour que le recalage EN->FR
    #        parte des vraies attaques et extinctions vocales de la voix anglaise) ──
    prev_tight_end = 0.0
    for ph_idx, phrase in enumerate(phrases):
        clamp_phrase_duration_safeguard(phrase, audio_data=audio_data, sr=audio_sr, stage="3b-pré")
        p_words = phrase["words"]
        p_start = round(max(0.0, float(p_words[0]["start"])), 3)
        p_end = round(max(p_start + MIN_PHRASE_DUR_SEC, float(p_words[-1]["end"])), 3)
        next_ph_start = float(phrases[ph_idx + 1].get("start", 999999.0)) if (ph_idx + 1 < len(phrases)) else None
        p_start, p_end = tighten_phrase_boundaries_acoustically(
            p_start, p_end, p_words, silence_intervals=silence_intervals,
            audio_data=audio_data, sr=audio_sr, prev_end_sec=prev_tight_end, next_start_sec=next_ph_start
        )
        phrase["start"] = p_start
        phrase["end"] = p_end
        clamp_phrase_duration_safeguard(phrase, audio_data=audio_data, sr=audio_sr, stage="3b-post")
        prev_tight_end = phrase["end"]

    # ── 3c. Traduction automatique EN -> FR des répliques anglaises (timings recalés sur la trajectoire source) ──
    translated_count = 0
    has_en_phrases = any(p.get("lang") == "en" for p in phrases)
    active_translator = ensure_translator() if has_en_phrases else translator_box[0]
    if active_translator is not None and has_en_phrases:
        print_progress(92, 100, "Traduction des répliques anglaises en français...")
        translated_count = translate_phrases_inplace(phrases, active_translator, audio_data=audio_data, sr=audio_sr)
        en_left = sum(1 for p in phrases if p.get("lang") == "en")
        if translated_count:
            print_info(f"{translated_count} réplique(s) anglaise(s) traduite(s) en français.")
            phrases = resolve_orphan_phrases(phrases, max_duration=6.5, audio_data=audio_data, sr=audio_sr)
        if en_left:
            print_info(f"{en_left} réplique(s) anglaise(s) conservée(s) en version originale (traduction impossible).")

    # ── 4. Segments finaux ──
    print_progress(95, 100, "Génération des repères, contrôle qualité et envoi vers OmeRyth...")
    adaptation_engine = oa.DubbingAdaptationEngine()
    ctx_global = oa.ContextAndEmotionAnalyzer.extract_dialogue_context(phrases)
    prefer_vous_global = bool(ctx_global.get("prefer_vous", False))
    rms_all = [float(p.get("_acoustic_profile", {}).get("rms", 0.0)) for p in phrases if p.get("_acoustic_profile")]
    scene_rms_med = float(np.median([r for r in rms_all if r > 1e-5])) if any(r > 1e-5 for r in rms_all) else 0.03

    # Détection acoustique globale du genre de chaque personnage (M/F)
    spk_pitches_all = {}
    for p in phrases:
        spk = p.get("speaker") or "SPEAKER_00"
        pitch = float(p.get("_acoustic_profile", {}).get("pitch", 0.0))
        if pitch > 60:
            spk_pitches_all.setdefault(spk, []).append(pitch)
    spk_genders_all = {
        spk: ("M" if float(np.median(plist)) < 165 else "F")
        for spk, plist in spk_pitches_all.items()
    }

    final_segments = []
    prev_end = 0.0
    for ph_idx, phrase in enumerate(phrases):
        clamp_phrase_duration_safeguard(phrase, audio_data=audio_data, sr=audio_sr, stage="étape-4-pré")
        p_words = phrase["words"]
        p_start = round(max(0.0, float(p_words[0]["start"])), 3)
        p_end = round(max(p_start + MIN_PHRASE_DUR_SEC, float(p_words[-1]["end"])), 3)

        prev_end_bound = final_segments[-1]["end"] if final_segments else 0.0
        next_ph_start = float(phrases[ph_idx + 1].get("start", 999999.0)) if (ph_idx + 1 < len(phrases)) else None
        # Toujours recaler acoustiquement sur l'audio réel (même pour les répliques traduites)
        p_start, p_end = tighten_phrase_boundaries_acoustically(
            p_start, p_end, p_words, silence_intervals=silence_intervals,
            audio_data=audio_data, sr=audio_sr, prev_end_sec=prev_end_bound, next_start_sec=next_ph_start
        )
        phrase["start"] = p_start
        phrase["end"] = p_end
        clamp_phrase_duration_safeguard(phrase, audio_data=audio_data, sr=audio_sr, stage="étape-4-post")
        p_start = float(phrase["start"])
        p_end = float(phrase["end"])

        # Si la réplique précédente empiète sur les 0.10s d'écart requis :
        # Raccourcir la fin de la réplique précédente sans retarder le début de la nouvelle réplique !
        if final_segments and final_segments[-1]["end"] > round(p_start - MIN_PHRASE_GAP_SEC, 3):
            prev_seg = final_segments[-1]
            prev_seg["end"] = round(max(prev_seg["start"] + MIN_PHRASE_DUR_SEC, round(p_start - MIN_PHRASE_GAP_SEC, 3)), 3)
            prev_seg["end_timecode"] = format_timecode(prev_seg["end"])
            prev_seg["duration"] = round(max(MIN_PHRASE_DUR_SEC, prev_seg["end"] - prev_seg["start"]), 3)
            if prev_seg.get("words"):
                prev_seg["words"][-1]["end"] = min(prev_seg["words"][-1]["end"], prev_seg["end"])

        if p_words:
            p_words[0]["start"] = p_start

        for w_idx in range(1, len(p_words)):
            w = p_words[w_idx]
            prev_w = p_words[w_idx - 1]
            w_s = round(float(w["start"]), 3)
            prev_e = round(float(prev_w["end"]), 3)
            if prev_e > w_s:
                prev_w["end"] = round(max(float(prev_w["start"]) + 0.05, w_s), 3)
                prev_e = round(float(prev_w["end"]), 3)
            w["start"] = max(prev_e, w_s)
            w["end"] = round(max(float(w["end"]), float(w["start"]) + 0.05), 3)

        p_end = round(max(p_start + MIN_PHRASE_DUR_SEC, min(p_end, float(p_words[-1]["end"]))), 3)
        if next_ph_start is not None and next_ph_start < 900000.0:
            if p_end > round(next_ph_start - MIN_PHRASE_GAP_SEC, 3):
                p_end = max(p_start + MIN_PHRASE_DUR_SEC, round(next_ph_start - MIN_PHRASE_GAP_SEC, 3))
                if p_words:
                    p_words[-1]["end"] = min(p_words[-1]["end"], p_end)

        clean_p_words = [
            {"word": w["word"], "start": round(float(w["start"]), 3), "end": round(float(w["end"]), 3)}
            for w in p_words
        ]

        seg_duration = round(max(MIN_PHRASE_DUR_SEC, p_end - p_start), 3)
        ac_prof = phrase.get("_acoustic_profile") or {}
        if not phrase.get("emotion"):
            emo_res = oa.ContextAndEmotionAnalyzer.detect_emotion_and_register(
                text=phrase.get("text", ""),
                src_text=phrase.get("source_text", ""),
                words=clean_p_words,
                audio_rms=float(ac_prof.get("rms", 0.0)),
                f0_median=float(ac_prof.get("pitch", 0.0)),
                f0_iqr=float(ac_prof.get("pitch_iqr", 0.0)),
                spectral_flatness=float(ac_prof.get("flatness", 0.0)),
                hnr_db=float(ac_prof.get("hnr_db", 10.0)),
                scene_rms_median=scene_rms_med,
            )
            phrase["emotion"] = emo_res["emotion"]
            phrase["register"] = emo_res["register"]

        emotion = phrase.get("emotion", "neutre")
        register = phrase.get("register", "courant")

        if not phrase.get("translated"):
            refined_fr = oa.refine_french_native_transcription(phrase["text"], emotion=emotion)
            phrase["text"] = refined_fr

        text = finalize_phrase_text(phrase["text"])
        if not text:
            continue

        adapt_bundle = phrase.get("adaptation_bundle")
        if not adapt_bundle:
            src_lang_seg = "en" if phrase.get("source_text") else (phrase.get("lang") or "fr")
            cur_spk_code = phrase.get("speaker", "SPEAKER_00")
            cur_spk_gender = spk_genders_all.get(cur_spk_code, "M")
            adapt_bundle = adaptation_engine.generate_adaptations_for_segment(
                src_text=phrase.get("source_text") or text,
                neural_candidates=[text],
                duration=seg_duration,
                emotion=emotion,
                register=register,
                prefer_vous=prefer_vous_global,
                source_lang=src_lang_seg,
                speaker_gender=cur_spk_gender,
            )

        adapts_map = adapt_bundle.get("adaptations") or {}
        v_fidele = (adapts_map.get("fidele") or {}).get("text") or text
        v_doublage = (adapts_map.get("doublage") or {}).get("text") or text
        v_synchro = (adapts_map.get("synchro") or {}).get("text") or text
        v_courte = (adapts_map.get("courte") or {}).get("text") or text
        scores_map = adapt_bundle.get("scores") or {}
        qc_map = adapt_bundle.get("qc") or {}

        spk_code = phrase.get("speaker", "SPEAKER_00")
        spk_conf = float(phrase.get("speaker_confidence", 0.90))
        char_label = phrase.get("character_label")
        if not char_label:
            m_spk = re.search(r"(\d+)$", str(spk_code))
            spk_idx = (int(m_spk.group(1)) + 1) if m_spk else 1
            char_label = f"Personnage {spk_idx}"

        is_trans = bool(phrase.get("translated") or phrase.get("source_text"))
        seg_seps = compute_rhythmic_separators(
            text,
            clean_p_words,
            audio_data=audio_data,
            sr=audio_sr,
            translated=is_trans,
            source_words=phrase.get("source_words"),
            source_pause_boundaries=phrase.get("source_pause_boundaries"),
            phrase_start=p_start,
            phrase_end=p_end,
        )

        seg_data = {
            "id": len(final_segments) + 1,
            "speaker": spk_code,
            "character_label": char_label,
            "speaker_confidence": round(spk_conf, 2),
            "start": p_start,
            "end": p_end,
            "start_timecode": format_timecode(p_start),
            "end_timecode": format_timecode(p_end),
            "duration": seg_duration,
            "text": text,
            "syllables": int(adapt_bundle.get("syllables") or oa.ProsodyAndLabialAnalyzer.count_french_syllables(text)),
            "source_syllables": int(adapt_bundle.get("source_syllables") or 0),
            "estimated_duration": float(adapt_bundle.get("estimated_duration") or seg_duration),
            "emotion": emotion,
            "register": register,
            "selected_version": str(adapt_bundle.get("selected_version") or "synchro"),
            "version_fidele": v_fidele,
            "version_doublage": v_doublage,
            "version_synchro": v_synchro,
            "version_courte": v_courte,
            "quality_score": float(scores_map.get("global_score", 90.0)),
            "quality_passed": bool(qc_map.get("passed", True)),
            "words": clean_p_words,
            "separators": seg_seps,
            "adaptations": adapts_map,
            "scores": scores_map,
            "qc": qc_map,
        }
        if phrase.get("lang"):
            seg_data["lang"] = phrase["lang"]
        if phrase.get("source_text"):
            seg_data["source_text"] = phrase["source_text"]
        if phrase.get("translated"):
            seg_data["translated"] = True
        final_segments.append(seg_data)
        prev_end = p_end

    # Arrondi final sur la grille 0.1 s (START, END, INNER et résolution de conflits par pas de 0.1 s)
    final_segments = snap_segments_to_tenth_grid(final_segments)
    for seg_data in final_segments:
        print_segment(seg_data)

    print_progress(98, 100, "Sauvegarde du rapport final...")
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump({"segments": final_segments}, f, ensure_ascii=False, indent=2)

    processing_time = round(time.time() - start_time, 2)
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump({
            "metadata": {
                "engine": ("OmeRyth STT Cloud (Gladia Solaria-1 API)" if args.engine == "gladia" else "OmeRyth STT (faster-whisper séquentiel + Silero VAD + Word Timestamps)"),
                "audio_file": os.path.abspath(args.audio),
                "model": ("Solaria-1" if args.engine == "gladia" else model_name),
                "language": detected_lang,
                "language_mode": args.lang,
                "language_share_seconds": {k: round(v, 2) for k, v in lang_stats.items()},
                "translated_phrases": translated_count,
                "device": used_device,
                "compute_type": used_compute_type,
                "threads": cpu_threads,
                "total_segments": len(final_segments),
                "total_words": len(all_words),
                "raw_whisper_segments": raw_segment_count,
                "processing_time_seconds": processing_time,
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
            "full_transcript": " ".join(s["text"] for s in final_segments),
            "segments": final_segments,
        }, f, ensure_ascii=False, indent=2)

    print_progress(100, 100, f"Transcription terminée ! {len(final_segments)} répliques détectées en {processing_time}s")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        traceback.print_exc()
        print_error(f"Erreur interne STT : {e}")
        sys.exit(1)
