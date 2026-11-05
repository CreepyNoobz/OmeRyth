"""
Tests unitaires de non-régression pour la fiabilisation des timings EN -> FR d'OmeRyth :
1. Arrondi strict half-up au 0.1 s (`snap_tenth`) : 0.15->0.2, 0.14->0.1, 0.05->0.1, 2.25->2.3, 0.1499999->0.1, 0.35->0.4.
2. Mot « Coffee? » étiré à 8.0 s + audio synthétique (0.7 s de voix puis 7.3 s de bruit/ambiance) -> fin <= 1.2 s.
3. Réplique traduite : séparateurs INNER uniquement sur les vraies pauses acoustiques sources, jamais en milieu de mot, jamais avant « ? », aucun INNER sur réplique courte.
4. Grille 0.1 s et non-chevauchement entre répliques consécutives (`snap_segments_to_tenth_grid`).
"""

import os
import sys
import unittest
from decimal import Decimal
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import omeryth_lang as ol
import whisperx_worker as ww


class TestOmeRythTiming(unittest.TestCase):

    def test_snap_tenth_half_up(self):
        cases = [
            (0.15, 0.2),
            (0.14, 0.1),
            (0.05, 0.1),
            (2.25, 2.3),
            (0.1499999, 0.1),
            (0.35, 0.4),
            (0.0, 0.0),
            (1.05, 1.1),
            (1.04, 1.0),
        ]
        for inp, expected in cases:
            self.assertEqual(ww.snap_tenth(inp), expected, f"ww.snap_tenth({inp}) != {expected}")
            self.assertEqual(ol.snap_tenth(inp), expected, f"ol.snap_tenth({inp}) != {expected}")

    def test_coffee_stretched_8s_trimmed_under_1_2s(self):
        sr = 16000
        total_dur = 8.5
        t = np.linspace(0.0, total_dur, int(sr * total_dur), endpoint=False, dtype=np.float32)

        # 0.0s -> 0.7s : voix synthétique riche en harmoniques dans la bande 200-3400 Hz ("Coffee?")
        voice = (
            0.35 * np.sin(2 * np.pi * 220.0 * t)
            + 0.25 * np.sin(2 * np.pi * 440.0 * t)
            + 0.18 * np.sin(2 * np.pi * 880.0 * t)
            + 0.10 * np.sin(2 * np.pi * 1500.0 * t)
        ).astype(np.float32)
        envelope = np.where((t >= 0.05) & (t <= 0.70), 1.0, 0.0).astype(np.float32)

        # 0.7s -> 8.0s : bruit / fond musical continu modéré
        rng = np.random.default_rng(42)
        bg_noise = (0.025 * rng.standard_normal(len(t)) + 0.03 * np.sin(2 * np.pi * 110.0 * t)).astype(np.float32)
        audio = np.clip(voice * envelope + bg_noise, -1.0, 1.0).astype(np.float32)

        # Mot "Coffee?" étiré par la DTW de Whisper de 0.05s à 8.00s
        stretched_words = [{"word": "Coffee?", "start": 0.05, "end": 8.00, "lang": "en"}]

        # 1. Test sanitize_words
        sanitized = ww.sanitize_words(stretched_words, audio_data=audio, sr=sr)
        self.assertEqual(len(sanitized), 1)
        self.assertLessEqual(sanitized[0]["end"] - sanitized[0]["start"], 1.2)
        self.assertLessEqual(sanitized[0]["end"], 1.2)

        # 2. Test refine_word_boundaries_acoustically directement sur le mot étiré à 8.0s
        refined = ww.refine_word_boundaries_acoustically(
            [{"word": "Coffee?", "start": 0.05, "end": 8.00, "lang": "en"}], audio, sr=sr
        )
        self.assertLessEqual(refined[0]["end"], 1.2)

        # 3. Test d'une réplique traduite "Du café ?" ayant hérité d'une fin étirée à 8.0s
        phrase = {
            "start": 0.05,
            "end": 8.00,
            "text": "Du café ?",
            "source_text": "Coffee?",
            "lang": "fr",
            "translated": True,
            "words": [
                {"word": "Du", "start": 0.05, "end": 0.23},
                {"word": "café?", "start": 0.23, "end": 8.00},
            ],
        }
        ww.clamp_phrase_duration_safeguard(phrase, audio_data=audio, sr=sr, stage="test")
        self.assertLessEqual(phrase["end"] - phrase["start"], 1.2)
        self.assertLessEqual(phrase["end"], 1.2)

    def test_translated_inner_separators_only_on_real_pauses_and_clean_boundaries(self):
        # Cas 1 : Réplique courte ("Du café ?") -> AUCUN séparateur INNER
        short_fr_words = [
            {"word": "Du", "start": 0.10, "end": 0.28},
            {"word": "café?", "start": 0.28, "end": 0.72},
        ]
        short_src_words = [{"word": "Coffee?", "start": 0.10, "end": 0.72, "lang": "en"}]
        seps_short = ww.compute_rhythmic_separators(
            "Du café ?",
            short_fr_words,
            translated=True,
            source_words=short_src_words,
            phrase_start=0.10,
            phrase_end=0.72,
        )
        self.assertEqual(seps_short, [])

        # Cas 2 : Réplique traduite avec une vraie pause source (0.40s après "Coffee?")
        # puis parole continue sans pause sur la 2e proposition :
        # "Coffee? ... No, I prefer some tea right now." -> "Du café ? Non, je préfère prendre du thé maintenant."
        src_words = [
            {"word": "Coffee?", "start": 1.00, "end": 1.55, "lang": "en"},
            # Vraie pause source de 0.45 s (1.55 -> 2.00)
            {"word": "No,", "start": 2.00, "end": 2.30, "lang": "en"},
            # Pas de pause franche ensuite (écarts <= 0.03 s)
            {"word": "I", "start": 2.32, "end": 2.44, "lang": "en"},
            {"word": "prefer", "start": 2.45, "end": 2.80, "lang": "en"},
            {"word": "some", "start": 2.81, "end": 3.00, "lang": "en"},
            {"word": "tea", "start": 3.01, "end": 3.28, "lang": "en"},
            {"word": "right", "start": 3.29, "end": 3.52, "lang": "en"},
            {"word": "now.", "start": 3.53, "end": 3.90, "lang": "en"},
        ]
        fr_text = "Du café ? Non, je préfère prendre du thé maintenant."
        tokens = ol.split_tokens(fr_text)
        retimed_words, pause_bounds = ol.retime_words(src_words, tokens, return_groups=True)

        seps = ww.compute_rhythmic_separators(
            fr_text,
            retimed_words,
            translated=True,
            source_words=src_words,
            source_pause_boundaries=pause_bounds,
            phrase_start=1.00,
            phrase_end=3.90,
        )
        # Seule la vraie pause source à 2.0s doit produire un séparateur INNER
        self.assertEqual(len(seps), 1, f"Attendu 1 séparateur sur la vraie pause, obtenu: {seps}")
        sep = seps[0]
        self.assertEqual(sep["time"], 2.0)
        s_idx = sep["split_index"]
        # Vérifier que la coupure tombe exactement avant "Non," et APRES "Du café ? "
        self.assertEqual(fr_text[:s_idx], "Du café ? ")
        self.assertTrue(fr_text[s_idx:].startswith("Non,"))
        self.assertTrue(ww._is_valid_french_split_index(fr_text, s_idx))

        # Vérifier les interdictions de _is_valid_french_split_index :
        # - jamais avant '?' ("Du café " | "? Non...")
        q_idx = fr_text.index("?")
        self.assertFalse(ww._is_valid_french_split_index(fr_text, q_idx))
        # - jamais au milieu d'un mot ("préf" | "ère")
        mid_idx = fr_text.index("préfère") + 3
        self.assertFalse(ww._is_valid_french_split_index(fr_text, mid_idx))
        # - jamais après un clitique ("je " | "préfère", "du " | "thé")
        after_je_idx = fr_text.index("préfère")
        self.assertFalse(ww._is_valid_french_split_index(fr_text, after_je_idx))
        after_du_idx = fr_text.index("thé")
        self.assertFalse(ww._is_valid_french_split_index(fr_text, after_du_idx))

    def test_grid_0_1s_and_no_overlap_between_replicas(self):
        raw_segments = [
            {
                "id": 1,
                "speaker": "SPEAKER_00",
                "start": 0.1499999,
                "end": 2.25,
                "text": "Du café ? Non, merci beaucoup.",
                "translated": True,
                "words": [
                    {"word": "Du", "start": 0.15, "end": 0.40},
                    {"word": "merci", "start": 1.80, "end": 2.25},
                ],
                "separators": [
                    {"time": 0.15, "split_index": 3},    # Trop proche de START -> doit être jeté
                    {"time": 1.15, "split_index": 10},   # Valide ("Non, merci beaucoup.") -> 1.2s
                    {"time": 1.24, "split_index": 15},   # Trop proche du précédent (< 0.3s) -> doit être jeté
                    {"time": 2.26, "split_index": 21},   # Trop proche de END -> doit être jeté
                ],
            },
            {
                "id": 2,
                "speaker": "SPEAKER_00",
                "start": 2.26,  # Conflit avec fin de réplique 1 (2.3s) -> réplique 1 doit reculer à 2.2s
                "end": 3.55,
                "text": "D'accord, on y va maintenant.",
                "translated": True,
                "words": [
                    {"word": "D'accord,", "start": 2.26, "end": 2.70},
                    {"word": "maintenant.", "start": 3.10, "end": 3.55},
                ],
                "separators": [
                    {"time": 2.85, "split_index": 10},
                ],
            },
        ]

        snapped = ww.snap_segments_to_tenth_grid(raw_segments)
        self.assertEqual(len(snapped), 2)

        def is_on_tenth_grid(val: float) -> bool:
            d = Decimal(str(val))
            return d == d.quantize(Decimal("0.1"))

        for idx, seg in enumerate(snapped):
            self.assertTrue(is_on_tenth_grid(seg["start"]), f"start hors grille 0.1s: {seg['start']}")
            self.assertTrue(is_on_tenth_grid(seg["end"]), f"end hors grille 0.1s: {seg['end']}")
            self.assertGreaterEqual(round(seg["end"] - seg["start"], 2), 0.2)

            prev_t = seg["start"]
            for sep in seg["separators"]:
                self.assertTrue(is_on_tenth_grid(sep["time"]), f"sep hors grille 0.1s: {sep['time']}")
                self.assertGreater(sep["time"], prev_t)
                self.assertLess(sep["time"], seg["end"])
                prev_t = sep["time"]

            if idx > 0:
                prev_seg = snapped[idx - 1]
                gap = round(seg["start"] - prev_seg["end"], 2)
                self.assertGreaterEqual(gap, 0.1, f"Chevauchement ou écart < 0.1s entre répliques: {prev_seg['end']} -> {seg['start']}")

        # Vérifications précises des valeurs arrondies
        self.assertEqual(snapped[0]["start"], 0.1)
        self.assertEqual(snapped[1]["start"], 2.3)
        self.assertEqual(snapped[0]["end"], 2.2)  # Reculé de 2.3 à 2.2 pour respecter 0.1s avant 2.3
        self.assertEqual(snapped[1]["end"], 3.6)
        self.assertEqual(len(snapped[0]["separators"]), 1)
        self.assertEqual(snapped[0]["separators"][0]["time"], 1.2)

    def test_marian_long_text_no_position_encoding_crash(self):
        """Vérifie que les textes dépassant 512 tokens SentencePiece sont traduits sans lever d'erreur de position."""
        translator = ol.EnFrTranslator()
        if not translator.load():
            self.skipTest("Modèle de traduction EnFrTranslator non chargé (hors-ligne).")

        # 300 répétitions de 'hello world' génèrent 600 tokens SentencePiece (> 512)
        very_long_english = "Hello world! " * 200
        # Vérification traduction plain
        out_plain = translator._translate_plain([very_long_english])
        self.assertIsNotNone(out_plain[0])
        self.assertGreater(len(out_plain[0]), 50)

        # Vérification candidats
        cands = translator._translate_plain_candidates([very_long_english], num_hypotheses=4)
        self.assertGreater(len(cands[0]), 0)

    def test_hero_killer_gender_agreement(self):
        """Vérifie que 'hero killer' est traduit par 'Le tueur de héros' et jamais 'La tueur'."""
        import omeryth_adaptation as oa
        engine = oa.DubbingAdaptationEngine()
        res = engine.generate_adaptations_for_segment(
            "The unstoppable hero killer",
            ["La tueuse du héros inarrêtable."],
            2.0,
            speaker_gender="M"
        )
        for ver_name, ver_info in res.get("adaptations", {}).items():
            txt = ver_info.get("text", "")
            self.assertNotIn("La tueur", txt)
            self.assertIn("tueur de héros", txt.lower())

    def test_and_you_retiming_and_separators(self):
        """Vérifie que 'AND.. YOU! can take my place' préserve les blancs et séparateurs après 'Et' et 'tu'."""
        src_words = [
            {"word": "And..", "start": 0.10, "end": 0.35},
            {"word": "you!", "start": 0.55, "end": 0.85},
            {"word": "can", "start": 1.10, "end": 1.30},
            {"word": "take", "start": 1.32, "end": 1.60},
            {"word": "my", "start": 1.62, "end": 1.80},
            {"word": "place.", "start": 1.82, "end": 2.20},
        ]
        tokens = ["Et", "tu", "peux", "prendre", "ma", "place."]
        retimed, bounds = ol.retime_words(src_words, tokens, return_groups=True)
        self.assertEqual(retimed[0]["word"], "Et")
        self.assertLessEqual(retimed[0]["end"], 0.40)
        self.assertGreaterEqual(retimed[1]["start"], 0.50)  # Silence entre "Et" et "tu"
        self.assertEqual(retimed[1]["word"], "tu")
        self.assertLessEqual(retimed[1]["end"], 0.90)
        self.assertGreaterEqual(retimed[2]["start"], 1.05)  # Silence entre "tu" et "peux"

        phrase_text = "Et tu peux prendre ma place."
        seps = ww.compute_translated_rhythmic_separators(
            phrase_text, retimed, source_words=src_words,
            source_pause_boundaries=bounds, phrase_start=0.10, phrase_end=2.20
        )
        # Deux séparateurs : après "Et " (split_index=3) et après "tu " (split_index=6)
        split_indices = [s["split_index"] for s in seps]
        self.assertIn(3, split_indices)
        self.assertIn(6, split_indices)


if __name__ == "__main__":
    unittest.main()
