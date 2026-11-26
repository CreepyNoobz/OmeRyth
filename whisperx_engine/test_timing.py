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
        # La vraie pause source (1.55s -> 2.00s) doit produire 2 barres blanches encadrant l'espace " "
        self.assertEqual(len(seps), 2, f"Attendu 2 barres blanches encadrant la vraie pause, obtenu: {seps}")
        sep_open, sep_close = seps[0], seps[1]
        self.assertEqual(sep_open["time"], 1.6)
        self.assertEqual(sep_close["time"], 2.0)
        self.assertEqual(fr_text[:sep_open["split_index"]], "Du café ?")
        self.assertEqual(fr_text[sep_open["split_index"]:sep_close["split_index"]], " ")
        self.assertTrue(fr_text[sep_close["split_index"]:].startswith("Non,"))
        self.assertTrue(ww._is_valid_french_split_index(fr_text, sep_open["split_index"]))
        self.assertTrue(ww._is_valid_french_split_index(fr_text, sep_close["split_index"]))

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


    def test_same_speaker_5s_continuation_merge(self):
        """Vérifie que deux répliques du même locuteur séparées par <= 5.0s sont fusionnées avec séparateur interne."""
        p1 = {
            "start": 1.0,
            "end": 2.0,
            "text": "Do you want to.",
            "speaker": "SPEAKER_05",
            "lang": "en",
            "words": [
                {"word": "Do", "start": 1.0, "end": 1.2},
                {"word": "you", "start": 1.2, "end": 1.4},
                {"word": "want", "start": 1.4, "end": 1.7},
                {"word": "to.", "start": 1.7, "end": 2.0},
            ]
        }
        p2 = {
            "start": 3.2,
            "end": 4.5,
            "text": "answer the call?",
            "speaker": "SPEAKER_05",
            "lang": "en",
            "words": [
                {"word": "answer", "start": 3.2, "end": 3.6},
                {"word": "the", "start": 3.6, "end": 3.8},
                {"word": "call?", "start": 3.8, "end": 4.5},
            ]
        }
        merged = ww.merge_consecutive_same_speaker_phrases([p1, p2], max_gap=5.0)
        self.assertEqual(len(merged), 1, "Les deux fragments du même locuteur avec gap <= 5s doivent être fusionnés")
        self.assertEqual(merged[0]["start"], 1.0)
        self.assertAlmostEqual(merged[0]["end"], 4.23, places=1)
        self.assertIn("Do you want to answer the call?", merged[0]["text"])
        self.assertGreaterEqual(len(merged[0].get("source_pause_boundaries", [])), 1)

        # Gap > 5.0s : doivent rester deux phrases distinctes
        p3 = {
            "start": 10.0,
            "end": 11.2,
            "text": "Are you there?",
            "speaker": "SPEAKER_05",
            "lang": "en",
            "words": [{"word": "Are", "start": 10.0, "end": 10.3}, {"word": "there?", "start": 10.3, "end": 11.2}]
        }
        merged_separate = ww.merge_consecutive_same_speaker_phrases([p1, p3], max_gap=5.0)
        self.assertEqual(len(merged_separate), 2, "Un écart de 8.0s (> 5.0s) doit conserver 2 phrases séparées")

    def test_the_next_big_bad_translation(self):
        """Vérifie que 'The next big... bad...' est traduit par 'Le prochain grand méchant' et jamais 'gros homme'."""
        import omeryth_adaptation as oa
        engine = oa.DubbingAdaptationEngine()
        res = engine.generate_adaptations_for_segment(
            "The next big... bad...",
            ["Le prochain gros homme."],
            2.5,
            speaker_gender="M"
        )
        selected = res.get("selected_text", "")
        self.assertNotIn("gros homme", selected.lower())
        self.assertIn("grand méchant", selected.lower())

    def test_learning_memory_application(self):
        """Vérifie que la mémoire locale d'apprentissage par renforcement applique les corrections utilisateur."""
        from omeryth_learning import LearningMemoryManager
        mem = LearningMemoryManager.get_instance()
        mem.load()

        # Remplacement lexical appris
        replaced = mem.apply_learned_replacements("C'est le gros homme.")
        self.assertIn("grand méchant", replaced)
        self.assertNotIn("gros homme", replaced)

        # Exemple de référence
        mem.record_manual_correction("The next big evil", "Le prochain gros méchant", "Le souverain suprême")
        found = mem.find_reference_example("The next big evil")
        self.assertEqual(found, "Le souverain suprême")


    def test_separator_created_on_0_1s_pause(self):
        """Vérifie que deux barres blanches encadrent systématiquement un vrai vide dès que l'acteur se tait >= 0.1s."""
        # Français natif avec pause de 0.10s (gap = 1.10 - 1.00 = 0.10s)
        words = [
            {"word": "Regarde", "start": 0.50, "end": 1.00},
            {"word": "maintenant", "start": 1.10, "end": 1.70},
        ]
        text_fr = "Regarde maintenant"
        seps = ww.compute_rhythmic_separators(
            text_fr, words, translated=False, phrase_start=0.50, phrase_end=1.70
        )
        self.assertEqual(len(seps), 2, f"Un écart de 0.10s de silence doit générer 2 barres blanches, obtenu: {seps}")
        self.assertEqual(seps[0]["time"], 1.0)
        self.assertEqual(seps[1]["time"], 1.1)
        self.assertEqual(text_fr[seps[0]["split_index"]:seps[1]["split_index"]], " ")

        # Anglais traduit avec pause source de 0.10s
        src_words = [
            {"word": "Look", "start": 0.50, "end": 1.00, "lang": "en"},
            {"word": "now", "start": 1.10, "end": 1.70, "lang": "en"},
        ]
        tokens = ["Regarde", "maintenant"]
        retimed, bounds = ol.retime_words(src_words, tokens, return_groups=True)
        seps_tr = ww.compute_rhythmic_separators(
            text_fr, retimed, translated=True, source_words=src_words,
            source_pause_boundaries=bounds, phrase_start=0.50, phrase_end=1.70
        )
        self.assertEqual(len(seps_tr), 2, f"Un écart source de 0.10s doit générer 2 barres blanches en traduction, obtenu: {seps_tr}")
        self.assertEqual(seps_tr[0]["time"], 1.0)
        self.assertEqual(seps_tr[1]["time"], 1.1)
        self.assertEqual(text_fr[seps_tr[0]["split_index"]:seps_tr[1]["split_index"]], " ")

    def test_vocal_islands_translation_invariance_and_two_bars_blank(self):
        """Vérifie l'Approche 1 : changer la traduction ne déplace jamais les bornes des îlots vocaux ni les 2 barres des silences."""
        src_words = [
            {"word": "Who", "start": 0.80, "end": 1.10, "lang": "en"},
            {"word": "am", "start": 1.12, "end": 1.30, "lang": "en"},
            {"word": "I?", "start": 1.32, "end": 1.60, "lang": "en"},
            # Silence acoustique de 0.50s (1.60s -> 2.10s)
            {"word": "The", "start": 2.10, "end": 2.30, "lang": "en"},
            {"word": "Big", "start": 2.32, "end": 2.65, "lang": "en"},
            {"word": "Bad.", "start": 2.67, "end": 3.10, "lang": "en"},
        ]
        # Variante 1 (courte) vs Variante 2 (plus étoffée)
        fr_short = "Qui suis-je ? Le grand méchant."
        fr_long = "Mais qui suis-je donc ? Le véritable grand méchant."

        ret_short, b_short = ol.retime_words(src_words, ol.split_tokens(fr_short), return_groups=True)
        ret_long, b_long = ol.retime_words(src_words, ol.split_tokens(fr_long), return_groups=True)

        seps_short = ww.compute_translated_rhythmic_separators(
            fr_short, ret_short, source_words=src_words,
            source_pause_boundaries=b_short, phrase_start=0.80, phrase_end=3.10
        )
        seps_long = ww.compute_translated_rhythmic_separators(
            fr_long, ret_long, source_words=src_words,
            source_pause_boundaries=b_long, phrase_start=0.80, phrase_end=3.10
        )

        # Les deux variantes doivent produire exactement les mêmes timestamps de silence [1.6, 2.1]
        self.assertEqual([s["time"] for s in seps_short], [1.6, 2.1])
        self.assertEqual([s["time"] for s in seps_long], [1.6, 2.1])
        # Et encadrer chacune l'espace vide " " entre les deux îlots
        self.assertEqual(fr_short[seps_short[0]["split_index"]:seps_short[1]["split_index"]], " ")
        self.assertEqual(fr_long[seps_long[0]["split_index"]:seps_long[1]["split_index"]], " ")

    def test_ctc_viterbi_forced_alignment_exact_word_placement(self):
        """Vérifie que l'aligneur CTC Wav2Vec2 cale exactement chaque mot sur ses trames acoustiques."""
        import torch
        import omeryth_aligner as oal

        vocab = {"<pad>": 0, "|": 1, "b": 2, "o": 3, "n": 4, "j": 5, "u": 6, "r": 7, "m": 8, "a": 9, "i": 10}
        t_frames = 150  # 3.0s à 50 Hz (20ms/trame)
        emission = torch.full((t_frames, len(vocab)), -9.0, dtype=torch.float32)
        emission[:, 0] = -0.2  # <pad> par défaut

        def _paint(seq_chars, start_f, end_f):
            step = max(1, (end_f - start_f) // len(seq_chars))
            for k, ch in enumerate(seq_chars):
                f0 = start_f + k * step
                f1 = end_f if k == len(seq_chars) - 1 else (start_f + (k + 1) * step)
                emission[f0:f1, vocab[ch]] = -0.05
                emission[f0:f1, 0] = -5.0

        # "bonjour" (0.20s-0.80s -> trames 10..40), "mon" (1.60s-1.90s -> 80..95), "ami" (2.10s-2.70s -> 105..135)
        _paint("bonjour", 10, 40)
        emission[42:78, 1] = -0.1
        _paint("mon", 80, 95)
        emission[97:103, 1] = -0.1
        _paint("ami", 105, 135)

        words = [
            {"word": "Bonjour", "start": 0.05, "end": 0.55, "lang": "fr"},
            {"word": "mon", "start": 1.20, "end": 1.50, "lang": "fr"},
            {"word": "ami", "start": 1.90, "end": 2.85, "lang": "fr"},
        ]
        out = oal.align_window_emissions(emission, words, vocab, blank_id=0, slice_start=0.0, slice_dur=3.0, lang="fr")
        self.assertTrue(all(w.get("aligned") for w in out))
        self.assertAlmostEqual(out[0]["start"], 0.20, delta=0.08)
        self.assertAlmostEqual(out[0]["end"], 0.80, delta=0.08)
        self.assertAlmostEqual(out[1]["start"], 1.60, delta=0.08)
        self.assertAlmostEqual(out[2]["start"], 2.10, delta=0.08)
        self.assertAlmostEqual(out[2]["end"], 2.70, delta=0.08)

    def test_aligned_words_protected_from_waveform_teleportation(self):
        """Vérifie qu'un mot aligné phonétiquement (aligned=True) n'est pas téléporté vers un pic voisin."""
        sr = 16000
        t = np.linspace(0.0, 2.0, 2 * sr, endpoint=False, dtype=np.float32)
        loud_other = np.where((t >= 0.10) & (t <= 0.40), 0.85 * np.sin(2 * np.pi * 350.0 * t), 0.0)
        quiet_target = np.where((t >= 0.85) & (t <= 1.15), 0.04 * np.sin(2 * np.pi * 260.0 * t), 0.0)
        audio = (loud_other + quiet_target).astype(np.float32)

        words = [{"word": "calme", "start": 0.85, "end": 1.15, "aligned": True, "lang": "fr"}]
        ww.align_words_to_waveform_envelope(words, audio, sr=sr)
        self.assertAlmostEqual(words[0]["start"], 0.85, delta=0.05)
        self.assertAlmostEqual(words[0]["end"], 1.15, delta=0.05)

    def test_recursive_word_sync_anchors_uneven_tempo(self):
        """Vérifie que l'algorithme récursif place des ancres INNER lorsque le débit varie fortement."""
        phrase_text = "Bonjour tout le monde comment ça va"
        words = [
            {"word": "Bonjour", "start": 0.00, "end": 1.80},
            {"word": "tout", "start": 1.80, "end": 1.95},
            {"word": "le", "start": 1.95, "end": 2.10},
            {"word": "monde", "start": 2.10, "end": 2.40},
            {"word": "comment", "start": 2.40, "end": 2.65},
            {"word": "ça", "start": 2.65, "end": 2.80},
            {"word": "va", "start": 2.80, "end": 3.00},
        ]
        seps = ww.compute_rhythmic_separators(
            phrase_text, words, translated=False, phrase_start=0.00, phrase_end=3.00
        )
        self.assertGreaterEqual(len(seps), 1, f"Attendu au moins 1 ancre word-sync, obtenu: {seps}")
        for s in seps:
            self.assertTrue(ww._is_valid_french_split_index(phrase_text, s["split_index"], allow_emphatic_pause=False))
            self.assertFalse(phrase_text[s["split_index"]].isspace())
        # L'ancre principale doit caler 'tout' autour de 1.8s
        self.assertTrue(any(abs(s["time"] - 1.8) <= 0.1 and phrase_text[s["split_index"]:].startswith("tout") for s in seps), seps)

    def test_translated_long_island_tempo_drift_anchor(self):
        """Vérifie l'insertion d'un appui interne sur un long îlot traduit (>=1.45s, >=4 mots) avec rupture de débit."""
        fr_text = "Attends vraiment maintenant on continue vite ensemble."
        # 2 premiers mots très étirés (0.00 -> 1.70s), 5 mots suivants rapides (1.71 -> 2.40s)
        fr_words = [
            {"word": "Attends", "start": 0.00, "end": 0.85},
            {"word": "vraiment", "start": 0.86, "end": 1.70},
            {"word": "maintenant", "start": 1.71, "end": 1.88},
            {"word": "on", "start": 1.89, "end": 1.98},
            {"word": "continue", "start": 1.99, "end": 2.15},
            {"word": "vite", "start": 2.16, "end": 2.27},
            {"word": "ensemble.", "start": 2.28, "end": 2.40},
        ]
        seps = ww.compute_translated_rhythmic_separators(
            fr_text,
            fr_words,
            source_words=fr_words,
            source_pause_boundaries=[],
            phrase_start=0.00,
            phrase_end=2.40,
        )
        self.assertGreaterEqual(len(seps), 1, f"Un long îlot avec rupture de débit doit recevoir un appui interne, obtenu: {seps}")
        for s in seps:
            self.assertTrue(ww._is_valid_french_split_index(fr_text, s["split_index"], allow_emphatic_pause=False))

    def test_build_transcribe_options_no_meta_prompt_and_rolling_context(self):
        """Vérifie les options Whisper alignées sur la branche GitHub develop (direct, patience=1.0, anti-écho)."""
        opts_default = ww.build_transcribe_options("fr", 5, model_name="medium")
        self.assertEqual(opts_default.get("initial_prompt"), "Dialogue en français, ponctuation naturelle.")
        self.assertNotIn("transcription", opts_default.get("initial_prompt", "").lower())
        self.assertNotIn("bande rythmo", opts_default.get("initial_prompt", "").lower())
        self.assertAlmostEqual(opts_default["patience"], 1.0, delta=0.01)
        self.assertAlmostEqual(opts_default["compression_ratio_threshold"], 2.4, delta=0.01)
        self.assertAlmostEqual(opts_default["hallucination_silence_threshold"], 2.0, delta=0.01)
        self.assertEqual(opts_default["temperature"], [0.0, 0.2])
        self.assertAlmostEqual(opts_default["repetition_penalty"], 1.0, delta=0.01)
        self.assertEqual(opts_default["no_repeat_ngram_size"], 0)

        opts_no_style = ww.build_transcribe_options("fr", 5, model_name="medium", use_style_prompt=False)
        self.assertNotIn("initial_prompt", opts_no_style)

        opts_ctx = ww.build_transcribe_options("fr", 5, model_name="medium", context_prompt="Bonjour tout le monde.")
        self.assertIn(ol.LANG_PROMPTS["fr"], opts_ctx.get("initial_prompt", ""))
        self.assertTrue(opts_ctx.get("initial_prompt", "").endswith("Bonjour tout le monde."))

        # Protection anti-écho sur l'amorce de style (exacte ou partielle >= 4 mots)
        self.assertTrue(ww.is_known_hallucination(ol.LANG_PROMPTS["fr"]))
        self.assertTrue(ww.is_known_hallucination("Dialogue en français ponctuation naturelle"))
        self.assertFalse(ww.is_known_hallucination("Tu vois ce que je veux dire ?"))

    def test_ctc_aligner_lightweight_french_model_and_ligatures(self):
        """Vérifie le modèle léger Wav2Vec2 FR (base VoxPopuli ~378 Mo) et l'alignement natif de œ/æ."""
        import omeryth_aligner as oal
        self.assertEqual(oal.DEFAULT_CTC_MODELS["fr"][0], "facebook/wav2vec2-base-10k-voxpopuli-ft-fr")
        self.assertEqual(oal.DEFAULT_CTC_MODELS["en"][0], "facebook/wav2vec2-base-960h")

        vocab_native = {"<pad>": 0, "|": 1, "c": 2, "œ": 3, "u": 4, "r": 5}
        self.assertEqual(oal._normalize_word_for_vocab("cœur", vocab_native, "fr"), ["c", "œ", "u", "r"])

        vocab_fallback = {"<pad>": 0, "|": 1, "c": 2, "o": 3, "e": 4, "u": 5, "r": 6}
        self.assertEqual(oal._normalize_word_for_vocab("cœur", vocab_fallback, "fr"), ["c", "o", "e", "u", "r"])

    def test_normalize_chunk_audio_preserves_clean_peaks_without_clipping(self):
        """Vérifie que la normalisation audio reste linéaire sans distorsion tanh et bornée dans [-1, 1]."""
        sr = 16000
        t = np.linspace(0.0, 2.0, 2 * sr, endpoint=False, dtype=np.float32)
        loud = np.where(t < 0.8, 0.70 * np.sin(2 * np.pi * 220.0 * t), 0.0)
        quiet = np.where((t >= 1.0) & (t < 1.8), 0.04 * np.sin(2 * np.pi * 300.0 * t), 0.0)
        clip = (loud + quiet).astype(np.float32)

        out = ol.normalize_chunk_audio(clip, sr=sr)
        self.assertTrue(np.all(np.isfinite(out)))
        self.assertLessEqual(float(np.max(np.abs(out))), 1.0)
        # Sous 0.88 la zone forte reste fidèle (gain ~1.0, aucune compression tanh systématique)
        self.assertGreater(float(np.max(np.abs(out[: int(0.7 * sr)]))), 0.65)
        # La zone faible est relevée sans écraser les silences
        rms_quiet_in = float(np.sqrt(np.mean(clip[int(1.1 * sr) : int(1.6 * sr)] ** 2)))
        rms_quiet_out = float(np.sqrt(np.mean(out[int(1.1 * sr) : int(1.6 * sr)] ** 2)))
        self.assertGreater(rms_quiet_out, rms_quiet_in * 1.15)

    def test_verbatim_stutters_and_repetitions_preserved(self):
        """Vérifie que les bégaiements ('Comme comme je l'entends', 'Je je je sais', 'Non non non non') sont préservés verbatim."""
        import omeryth_adaptation as oa

        # 1. clean_text préserve 2x, 3x, 4x mais réduit une boucle dégénérée (>= 7x)
        self.assertEqual(ww.clean_text("comme comme je l'entends", "fr"), "Comme comme je l'entends")
        self.assertEqual(ww.clean_text("je je je sais pas", "fr"), "Je je je sais pas")
        self.assertEqual(ww.clean_text("non non non non !", "fr"), "Non non non non !")
        loop_cleaned = ww.clean_text("aller aller aller aller aller aller aller aller", "fr")
        self.assertEqual(loop_cleaned.lower(), "aller")

        # 2. deduplicate_adjacent_words préserve les bégaiements rapides (2x, 3x, 4x et bi-mots)
        stutter_words = [
            {"word": "Comme", "start": 0.10, "end": 0.24, "lang": "fr"},
            {"word": "comme", "start": 0.28, "end": 0.44, "lang": "fr"},
            {"word": "je", "start": 0.46, "end": 0.56, "lang": "fr"},
            {"word": "l'entends", "start": 0.58, "end": 0.98, "lang": "fr"},
        ]
        deduped = ww.deduplicate_adjacent_words(stutter_words)
        self.assertEqual([w["word"] for w in deduped], ["Comme", "comme", "je", "l'entends"])

        triple_fast = [
            {"word": "Je", "start": 0.10, "end": 0.20, "lang": "fr"},
            {"word": "je", "start": 0.22, "end": 0.32, "lang": "fr"},
            {"word": "je", "start": 0.34, "end": 0.44, "lang": "fr"},
            {"word": "sais", "start": 0.46, "end": 0.68, "lang": "fr"},
        ]
        deduped_triple = ww.deduplicate_adjacent_words(triple_fast)
        self.assertEqual([w["word"] for w in deduped_triple], ["Je", "je", "je", "sais"])

        # Boucle dégénérée 8x sans pause -> doit rester nettoyée
        loop_words = [
            {"word": "aller", "start": 0.10 + k * 0.08, "end": 0.17 + k * 0.08, "lang": "fr"}
            for k in range(8)
        ]
        self.assertEqual(len(ww.deduplicate_adjacent_words(loop_words)), 1)

        # 3. segment_words_into_clean_phrases garde "Comme [0.24s] comme je l'entends" en une seule réplique verbatim
        stutter_with_pause = [
            {"word": "Comme", "start": 0.10, "end": 0.32, "lang": "fr"},
            {"word": "comme", "start": 0.56, "end": 0.78, "lang": "fr"},
            {"word": "je", "start": 0.80, "end": 0.92, "lang": "fr"},
            {"word": "l'entends", "start": 0.94, "end": 1.38, "lang": "fr"},
        ]
        phrases = ww.segment_words_into_clean_phrases(stutter_with_pause, lang="fr")
        self.assertEqual(len(phrases), 1)
        self.assertEqual(phrases[0]["text"], "Comme comme je l'entends")
        self.assertEqual(oa.refine_french_native_transcription(phrases[0]["text"]), "Comme comme je l'entends")

    def test_interword_0_2s_acoustic_blank_detection_and_clitic_separators(self):
        """Vérifie la détection acoustique d'un blanc de ~0.2s même masqué par des timings collés et après un clitique."""
        sr = 16000
        total_dur = 2.0
        t = np.linspace(0.0, total_dur, int(sr * total_dur), endpoint=False, dtype=np.float32)

        def _voice_burst(s_t: float, e_t: float, amp: float = 0.45):
            sig = (
                amp * np.sin(2 * np.pi * 240.0 * t)
                + (amp * 0.6) * np.sin(2 * np.pi * 480.0 * t)
                + (amp * 0.35) * np.sin(2 * np.pi * 1100.0 * t)
            )
            return np.where((t >= s_t) & (t <= e_t), sig, 0.0).astype(np.float32)

        # Voix réelle :
        # "Comme"   : 0.10 -> 0.32
        # BLANC     : 0.32 -> 0.56 (0.24s de vrai silence !)
        # "comme"   : 0.56 -> 0.78
        # "je"      : 0.79 -> 0.92 (parole continue sans blanc)
        # "l'entends" : 0.93 -> 1.45
        audio = (
            _voice_burst(0.10, 0.32)
            + _voice_burst(0.56, 0.78)
            + _voice_burst(0.79, 1.45)
        ).astype(np.float32)

        # Horodatages Whisper/Gladia volontairement collés à travers le blanc de 0.24s !
        glued_words = [
            {"word": "Comme", "start": 0.10, "end": 0.44, "lang": "fr"},
            {"word": "comme", "start": 0.45, "end": 0.78, "lang": "fr"},
            {"word": "je", "start": 0.79, "end": 0.92, "lang": "fr"},
            {"word": "l'entends", "start": 0.93, "end": 1.45, "lang": "fr"},
        ]

        refined = ww.analyze_interword_acoustic_blanks(glued_words, audio, sr=sr, min_blank_sec=0.18)
        exposed_gap = refined[1]["start"] - refined[0]["end"]
        self.assertGreaterEqual(exposed_gap, 0.18, f"Le blanc réel de 0.24s doit être dégagé, obtenu: {exposed_gap:.3f}s")
        self.assertAlmostEqual(refined[0]["end"], 0.33, delta=0.05)
        self.assertAlmostEqual(refined[1]["start"], 0.55, delta=0.05)

        phrase_text = "Comme comme je l'entends"
        seps = ww.compute_rhythmic_separators(
            phrase_text,
            refined,
            audio_data=audio,
            sr=sr,
            translated=False,
            phrase_start=0.10,
            phrase_end=1.45,
        )
        # Doit encadrer l'espace entre "Comme" et "comme" par 2 barres blanches |   |
        self.assertGreaterEqual(len(seps), 2, f"Deux barres blanches attendues sur le blanc de 0.24s, obtenu: {seps}")
        self.assertEqual(phrase_text[:seps[0]["split_index"]], "Comme")
        self.assertEqual(phrase_text[seps[0]["split_index"]:seps[1]["split_index"]], " ")
        self.assertTrue(phrase_text[seps[1]["split_index"]:].startswith("comme"))
        self.assertGreaterEqual(round(seps[1]["time"] - seps[0]["time"], 2), 0.2)

        # Clitique "Je" suivi d'un vrai blanc de 0.25s -> doit aussi recevoir |   |
        audio_clitic = (_voice_burst(0.10, 0.30) + _voice_burst(0.55, 1.10)).astype(np.float32)
        clitic_words = [
            {"word": "Je", "start": 0.10, "end": 0.42, "lang": "fr"},
            {"word": "sais", "start": 0.43, "end": 0.78, "lang": "fr"},
            {"word": "pas", "start": 0.79, "end": 1.10, "lang": "fr"},
        ]
        seps_clitic = ww.compute_rhythmic_separators(
            "Je sais pas",
            clitic_words,
            audio_data=audio_clitic,
            sr=sr,
            translated=False,
            phrase_start=0.10,
            phrase_end=1.10,
        )
        self.assertEqual(len(seps_clitic), 2, f"Un vrai blanc de 0.25s après 'Je' doit être encadré par |   |, obtenu: {seps_clitic}")
        self.assertEqual("Je sais pas"[seps_clitic[0]["split_index"]:seps_clitic[1]["split_index"]], " ")

        # Clitique "Je" en parole CONTINUE (aucun blanc) -> AUCUNE coupure après "Je" et AUCUN faux blanc |   |
        audio_cont = _voice_burst(0.10, 1.00).astype(np.float32)
        cont_words = [
            {"word": "Je", "start": 0.10, "end": 0.25, "lang": "fr"},
            {"word": "sais", "start": 0.26, "end": 0.62, "lang": "fr"},
            {"word": "pas", "start": 0.63, "end": 1.00, "lang": "fr"},
        ]
        seps_cont = ww.compute_rhythmic_separators(
            "Je sais pas",
            cont_words,
            audio_data=audio_cont,
            sr=sr,
            translated=False,
            phrase_start=0.10,
            phrase_end=1.00,
        )
        self.assertTrue(all(s["split_index"] not in (2, 3) for s in seps_cont), f"Aucune coupure attendue après le clitique 'Je' en continu : {seps_cont}")
        self.assertTrue(all(not "Je sais pas"[s["split_index"]].isspace() for s in seps_cont), f"Aucun faux blanc |   | attendu en parole continue : {seps_cont}")

    def test_ctc_stutter_recovery_from_emissions(self):
        """Vérifie que Wav2Vec2 CTC récupère les bégaiements supprimés/fusionnés (Whisper & Gladia) sans faux positifs."""
        import torch
        import omeryth_aligner as oal

        vocab = {
            "<pad>": 0, "|": 1, "m": 2, "a": 3, "i": 4, "s": 5, "c": 6, "o": 7, "e": 8,
            "j": 9, "u": 10, "p": 11, "r": 12, "t": 13,
        }
        t_frames = 150  # 3.0s à 50 Hz (20ms/trame)
        emission = torch.full((t_frames, len(vocab)), -9.0, dtype=torch.float32)
        emission[:, 0] = -0.15

        def _paint(seq_chars, start_f, end_f):
            step = max(1, (end_f - start_f) // len(seq_chars))
            for k, ch in enumerate(seq_chars):
                f0 = start_f + k * step
                f1 = end_f if k == len(seq_chars) - 1 else (start_f + (k + 1) * step)
                emission[f0:f1, vocab[ch]] = -0.05
                emission[f0:f1, 0] = -5.0

        # Audio CTC réel : "mais" (10..22), silence 10 trames (200ms), "mas" (32..44), "|" (45..47), "arrete" (48..70)
        # puis "comme" (80..95), "|" (96..106), "comme" (107..122), "|" (123..125), "papa" (126..142)
        _paint("mais", 10, 22)
        _paint("mas", 32, 44)
        emission[45:47, 1] = -0.1
        _paint("arrete", 48, 70)
        emission[72:78, 1] = -0.1
        _paint("comme", 80, 95)
        emission[96:106, 1] = -0.1
        _paint("comme", 107, 122)
        emission[123:125, 1] = -0.1
        _paint("papa", 126, 142)

        # Transcription Gladia/Whisper ayant fusionné "mais mais" en "Maisss" et omis le 1er "comme"
        collapsed = [
            {"word": "Maisss", "start": 0.20, "end": 0.90, "lang": "fr"},
            {"word": "arrête", "start": 0.95, "end": 1.40, "lang": "fr"},
            {"word": "Comme", "start": 2.10, "end": 2.45, "lang": "fr"},
            {"word": "papa", "start": 2.50, "end": 2.86, "lang": "fr"},
        ]

        out = oal.recover_stutters_from_ctc_emissions(
            emission, collapsed, vocab=vocab, blank_id=0, slice_start=0.0, slice_dur=3.0, lang="fr"
        )
        words_txt = [w["word"] for w in out]
        self.assertEqual(words_txt, ["Mais", "mais", "arrête", "Comme", "comme", "papa"])

    def test_diarization_single_speaker_vs_two_speakers(self):
        """Vérifie qu'un seul locuteur (même expressif) reste 1 personnage et que 2 voix distinctes font bien 2 personnages."""
        import tempfile
        import soundfile as sf

        sr = 16000
        def _synth_voice(dur_s: float, f0: float, f1: float, f2: float):
            t = np.linspace(0.0, dur_s, int(sr * dur_s), endpoint=False, dtype=np.float32)
            # Harmoniques glottales modulées par 2 résonances formantiques distinctes
            sig = (
                0.45 * np.sin(2 * np.pi * f0 * t)
                + 0.30 * np.sin(2 * np.pi * (2 * f0) * t)
                + 0.25 * np.sin(2 * np.pi * f1 * t)
                + 0.18 * np.sin(2 * np.pi * f2 * t)
            )
            return (sig * np.hanning(len(t))).astype(np.float32)

        sil = np.zeros(int(0.3 * sr), dtype=np.float32)

        # Cas 1 : 1 seul locuteur (même timbre/formants, pitch modulé de 115 à 140 Hz) -> 1 personnage
        chunks_1, phrases_1 = [], []
        t_cur = 0.0
        for idx, f0 in enumerate([115.0, 122.0, 138.0, 118.0, 128.0, 120.0]):
            seg = _synth_voice(1.0, f0=f0, f1=520.0, f2=1420.0)
            s_t, e_t = round(t_cur, 3), round(t_cur + 1.0, 3)
            phrases_1.append({"start": s_t, "end": e_t, "text": f"Phrase {idx}", "words": [{"word": "test", "start": s_t, "end": e_t}], "lang": "fr", "speaker": f"SPEAKER_0{idx % 2}"})
            chunks_1.extend([seg, sil])
            t_cur += 1.3
        audio_1 = np.concatenate(chunks_1)

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf1:
            wav1 = tf1.name
        try:
            sf.write(wav1, audio_1, sr)
            res_1 = ww.diarize_clean_phrases(wav1, [dict(p) for p in phrases_1], num_speakers=0)
            self.assertEqual(len({p["speaker"] for p in res_1}), 1, f"Un locuteur seul ne doit donner qu'1 personnage: {[p['speaker'] for p in res_1]}")
            cons_1 = ww.consolidate_same_voice_speakers([dict(p) for p in phrases_1], audio_1, sr=sr)
            self.assertEqual(len({p["speaker"] for p in cons_1}), 1, "consolidate_same_voice_speakers doit fusionner les faux locuteurs d'une même voix")
        finally:
            if os.path.exists(wav1):
                os.remove(wav1)

        # Cas 2 : 2 locuteurs réellement distincts (voix grave homme vs voix aiguë femme) -> 2 personnages
        chunks_2, phrases_2 = [], []
        t_cur = 0.0
        specs = [
            (115.0, 480.0, 1250.0),
            (235.0, 820.0, 2450.0),
            (120.0, 500.0, 1280.0),
            (245.0, 850.0, 2500.0),
            (112.0, 470.0, 1230.0),
            (230.0, 810.0, 2420.0),
        ]
        for idx, (f0, f1, f2) in enumerate(specs):
            seg = _synth_voice(1.0, f0=f0, f1=f1, f2=f2)
            s_t, e_t = round(t_cur, 3), round(t_cur + 1.0, 3)
            phrases_2.append({"start": s_t, "end": e_t, "text": f"Réplique {idx}", "words": [{"word": "test", "start": s_t, "end": e_t}], "lang": "fr"})
            chunks_2.extend([seg, sil])
            t_cur += 1.3
        audio_2 = np.concatenate(chunks_2)

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf2:
            wav2 = tf2.name
        try:
            sf.write(wav2, audio_2, sr)
            res_2 = ww.diarize_clean_phrases(wav2, phrases_2, num_speakers=0)
            self.assertEqual(len({p["speaker"] for p in res_2}), 2, f"2 voix distinctes doivent donner 2 personnages: {[p['speaker'] for p in res_2]}")
        finally:
            if os.path.exists(wav2):
                os.remove(wav2)


if __name__ == "__main__":
    unittest.main()
