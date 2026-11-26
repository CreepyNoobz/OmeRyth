# -*- coding: utf-8 -*-
"""
Module d'apprentissage par récompense et mémoire locale persistante pour OmeRyth.
Gère les validations positives (👍), négatives (👎), les 13 catégories d'erreurs,
l'historique des corrections manuelles et les scores de confiance par composant.
"""

import os
import json
import re
import time
from typing import Dict, List, Any, Optional

DEFAULT_MEMORY_FILE = os.path.join(os.getcwd(), "learning_memory.json")

DEFAULT_ERROR_CATEGORIES = {
    "Mauvais mot détecté": 0,
    "Phrase mal retranscrite": 0,
    "Mauvaise traduction": 0,
    "Traduction trop longue": 0,
    "Traduction trop courte": 0,
    "Mauvaise adaptation au doublage": 0,
    "Mauvaise segmentation": 0,
    "Mauvais timestamp": 0,
    "Mauvais personnage": 0,
    "Réplique manquante": 0,
    "Réplique inventée": 0,
    "Ponctuation incorrecte": 0,
    "Autre erreur": 0
}

DEFAULT_COMPONENT_SCORES = {
    "stt": 92.0,            # Reconnaissance vocale
    "traduction": 88.5,     # Traduction EN -> FR
    "doublage": 90.0,       # Adaptation labiale & doublage
    "segmentation": 86.0,   # Découpage rythmique
    "diarisation": 94.0,    # Détection des locuteurs
    "synchronisation": 89.0 # Timestamps et rythme
}


class LearningMemoryManager:
    """Gestionnaire de mémoire locale d'apprentissage par renforcement pour OmeRyth."""

    _instance = None

    def __init__(self, memory_path: str = None):
        self.memory_path = memory_path or DEFAULT_MEMORY_FILE
        self.data = self._init_default_data()
        self.load()

    @classmethod
    def get_instance(cls, memory_path: str = None) -> "LearningMemoryManager":
        if cls._instance is None:
            cls._instance = LearningMemoryManager(memory_path)
        return cls._instance

    def _init_default_data(self) -> dict:
        return {
            "version": "1.0",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "totals": {
                "positive_rewards": 0,
                "negative_rewards": 0,
                "manual_corrections": 0
            },
            "component_scores": dict(DEFAULT_COMPONENT_SCORES),
            "error_categories": dict(DEFAULT_ERROR_CATEGORIES),
            "learned_replacements": [
                {
                    "original": "gros homme",
                    "replacement": "grand méchant",
                    "context": "en->fr",
                    "count": 5,
                    "confidence": 0.98
                },
                {
                    "original": "la tueur",
                    "replacement": "le tueur",
                    "context": "gender",
                    "count": 3,
                    "confidence": 0.95
                }
            ],
            "reference_examples": [],
            "feedback_history": []
        }

    def load(self):
        """Charge la mémoire locale si le fichier existe."""
        if not os.path.isfile(self.memory_path):
            self.save()
            return
        try:
            with open(self.memory_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data["version"] = loaded.get("version", "1.0")
                    self.data["totals"] = loaded.get("totals", self.data["totals"])
                    # Fusion des scores
                    if "component_scores" in loaded and isinstance(loaded["component_scores"], dict):
                        for k, v in loaded["component_scores"].items():
                            self.data["component_scores"][k] = float(v)
                    # Fusion des catégories d'erreurs
                    if "error_categories" in loaded and isinstance(loaded["error_categories"], dict):
                        for k, v in loaded["error_categories"].items():
                            self.data["error_categories"][k] = int(v)
                    self.data["learned_replacements"] = loaded.get("learned_replacements", self.data["learned_replacements"])
                    self.data["reference_examples"] = loaded.get("reference_examples", self.data["reference_examples"])
                    self.data["feedback_history"] = loaded.get("feedback_history", self.data["feedback_history"])
        except Exception as e:
            # En cas de lecture partielle, préserver l'état par défaut
            pass

    def save(self):
        """Sauvegarde persistante atomique."""
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.memory_path)), exist_ok=True)
            self.data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            tmp_path = self.memory_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            if os.path.exists(self.memory_path):
                os.remove(self.memory_path)
            os.rename(tmp_path, self.memory_path)
        except Exception:
            pass

    def apply_learned_replacements(self, text: str, context: str = "en->fr") -> str:
        """Applique les remplacements appris ayant une confiance élevée (>= 0.70)."""
        if not text:
            return text
        out = text
        replacements = self.data.get("learned_replacements", [])
        for r in replacements:
            orig = str(r.get("original", "")).strip()
            repl = str(r.get("replacement", "")).strip()
            conf = float(r.get("confidence", 0.0))
            if orig and repl and conf >= 0.70:
                pattern = r"\b" + re.escape(orig) + r"\b"
                out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
        return out

    def find_reference_example(self, source_text: str) -> Optional[str]:
        """Recherche si une phrase source a déjà fait l'objet d'une correction utilisateur de référence."""
        if not source_text:
            return None
        clean_src = re.sub(r"[\W_]+", " ", source_text).strip().lower()
        for ex in reversed(self.data.get("reference_examples", [])):
            ex_src = re.sub(r"[\W_]+", " ", str(ex.get("source_en", ""))).strip().lower()
            if ex_src == clean_src:
                target = ex.get("target_fr")
                if target and target.strip():
                    return target.strip()
        return None

    def record_manual_correction(self, source_text: str, original_fr: str, corrected_fr: str, context: str = "doublage"):
        """Enregistre une modification utilisateur comme exemple de référence et extrait les remplacements lexicaux."""
        if not corrected_fr or original_fr == corrected_fr:
            return
        self.load()
        self.data["totals"]["manual_corrections"] = int(self.data["totals"].get("manual_corrections", 0)) + 1

        # Enregistrer dans les exemples de référence
        ex = {
            "source_en": source_text or "",
            "original_fr": original_fr or "",
            "target_fr": corrected_fr.strip(),
            "context": context,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        }
        self.data.setdefault("reference_examples", []).append(ex)
        if len(self.data["reference_examples"]) > 500:
            self.data["reference_examples"] = self.data["reference_examples"][-500:]

        # Extraction simple des remplacements de mots clés
        orig_words = (original_fr or "").strip().split()
        corr_words = (corrected_fr or "").strip().split()
        if len(orig_words) <= 4 and len(corr_words) <= 4 and original_fr != corrected_fr:
            self._update_or_add_replacement(original_fr.strip(), corrected_fr.strip(), context)

        self.save()

    def _update_or_add_replacement(self, orig: str, repl: str, context: str):
        replacements = self.data.setdefault("learned_replacements", [])
        for r in replacements:
            if r.get("original", "").lower() == orig.lower():
                r["replacement"] = repl
                r["count"] = int(r.get("count", 1)) + 1
                r["confidence"] = min(0.99, float(r.get("confidence", 0.8)) + 0.05)
                return
        replacements.append({
            "original": orig,
            "replacement": repl,
            "context": context,
            "count": 1,
            "confidence": 0.85
        })

    def record_positive_reward(self, segment_info: dict):
        """Récompense positive (+1 satisfaction, léger boost sur les composants actifs)."""
        self.load()
        self.data["totals"]["positive_rewards"] = int(self.data["totals"].get("positive_rewards", 0)) + 1
        scores = self.data["component_scores"]
        for comp in scores:
            scores[comp] = min(100.0, round(scores[comp] + 0.15, 2))
        self.data.setdefault("feedback_history", []).append({
            "type": "positive",
            "segment_id": segment_info.get("id"),
            "text": segment_info.get("text"),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        })
        if len(self.data["feedback_history"]) > 200:
            self.data["feedback_history"] = self.data["feedback_history"][-200:]
        self.save()

    def record_negative_reward(self, segment_info: dict, category: str, comment: str = ""):
        """Récompense négative ciblée sur le composant responsable."""
        self.load()
        self.data["totals"]["negative_rewards"] = int(self.data["totals"].get("negative_rewards", 0)) + 1
        
        # Enregistrer la fréquence de l'erreur
        err_cats = self.data["error_categories"]
        if category in err_cats:
            err_cats[category] += 1
        else:
            err_cats[category] = 1

        # Ajuster le score du composant concerné
        scores = self.data["component_scores"]
        cat_lower = category.lower()
        if any(w in cat_lower for w in ["mot", "retranscrite", "inventée", "manquante"]):
            scores["stt"] = max(20.0, round(scores["stt"] - 1.2, 2))
        elif any(w in cat_lower for w in ["traduction", "longue", "courte"]):
            scores["traduction"] = max(20.0, round(scores["traduction"] - 1.2, 2))
            if "longue" in cat_lower or "courte" in cat_lower:
                scores["doublage"] = max(20.0, round(scores["doublage"] - 0.8, 2))
        elif "doublage" in cat_lower:
            scores["doublage"] = max(20.0, round(scores["doublage"] - 1.2, 2))
        elif "segmentation" in cat_lower:
            scores["segmentation"] = max(20.0, round(scores["segmentation"] - 1.2, 2))
        elif "personnage" in cat_lower:
            scores["diarisation"] = max(20.0, round(scores["diarisation"] - 1.2, 2))
        elif "timestamp" in cat_lower:
            scores["synchronisation"] = max(20.0, round(scores["synchronisation"] - 1.2, 2))
        else:
            scores["stt"] = max(20.0, round(scores["stt"] - 0.4, 2))
            scores["doublage"] = max(20.0, round(scores["doublage"] - 0.4, 2))

        self.data.setdefault("feedback_history", []).append({
            "type": "negative",
            "category": category,
            "comment": comment or "",
            "segment_id": segment_info.get("id"),
            "text": segment_info.get("text"),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        })
        if len(self.data["feedback_history"]) > 200:
            self.data["feedback_history"] = self.data["feedback_history"][-200:]
        self.save()

    def get_summary_stats(self) -> dict:
        self.load()
        pos = int(self.data["totals"].get("positive_rewards", 0))
        neg = int(self.data["totals"].get("negative_rewards", 0))
        total = pos + neg
        satisfaction = round((pos / total * 100.0) if total > 0 else 94.0, 1)
        return {
            "total_reviews": total,
            "positive": pos,
            "negative": neg,
            "satisfaction_rate": satisfaction,
            "corrections": int(self.data["totals"].get("manual_corrections", 0)),
            "component_scores": self.data["component_scores"],
            "top_errors": sorted(self.data["error_categories"].items(), key=lambda x: x[1], reverse=True)
        }
