# Architecture Découplée « Îlots Vocaux Acoustiques + Blancs à Deux Barres » (Approche 1)

**Date** : 2026-11-17  
**Statut** : Approuvé par l'utilisateur  

## 1. Problème résolu
Lorsqu'une transcription ou une traduction française est améliorée ou reformulée :
1. Les mots traduits pouvaient déborder de leur groupe vocal (`_map_group_along_src_trajectory`) et mordre sur les silences suivants.
2. Lorsqu'un silence interne (`0.1s` à `5.0s`) n'avait qu'une seule barre blanche (`INNER`) à la reprise (`pause_end`), `TimelineRenderer` étirait le mot précédent sur toute la durée du silence jusqu'à la barre, donnant des mots trop longs et décalés par rapport à la waveform.

## 2. Règles métier validées
- **Silence > 5.0 s** (ou changement de locuteur) : découpage en **deux répliques distinctes** (flèche rouge `END`, puis flèche verte `START`).
- **Silence de 0.1 s à 5.0 s** (même locuteur) : conservé dans la **même réplique**, matérialisé par **deux barres blanches (`INNER`) encadrant un vrai vide (`|   |`)** :
  - **Barre 1 (fermeture du mot avant le blanc)** : placée à `t1 = snap_tenth(pause_start)` avec `split_index = end_word_pos` (juste avant l'espace `' '`).
  - **Barre 2 (ouverture du mot après le blanc)** : placée à `t2 = snap_tenth(pause_end)` avec `split_index = next_start_pos` (juste après l'espace `' '`).
  - Le tronçon entre `t1` et `t2` correspond à `t.text.substring(end_word_pos, next_start_pos) == " "` (`.trim().isEmpty() == true`), ce que `TimelineRenderer.java` laisse **totalement vide** au-dessus du plat de la waveform tout en permettant à l'utilisateur de déplacer chacune des deux barres à la souris.

## 3. Architecture en 3 couches découplées
1. **Couche 1 — Squelette Acoustique (Îlots Vocaux sur Waveform 100 Hz)** :
   - `compute_java_waveform_peaks` et `align_words_to_waveform_envelope` calent les débuts et fins des mots/îlots vocaux sur l'enveloppe 100 Hz identique à `AudioWaveformService.java`, et détectent également les creux silencieux internes ($\ge 0.10\text{s}$) entre mots collés par Whisper.
2. **Couche 2 — Texte & Traduction par Îlot Vocal (Invariance des Ancres)** :
   - `_map_group_along_src_trajectory` (`omeryth_lang.py`) projette et compresse les mots français **strictement à l'intérieur** des bornes `[gs, real_ge]` de chaque îlot vocal acoustique (`out[0]["start"] = gs`, `out[-1]["end"] = real_ge`). Changer un mot ou une variante de traduction ne déplace jamais les bornes des îlots vocaux ni les silences.
3. **Couche 3 — Double Barre Blanche `|   |` sur Silences + Appuis Rythmiques Internes** :
   - `compute_translated_rhythmic_separators` et `compute_rhythmic_separators` émettent la paire `(t1, end_word_pos)` + `(t2, next_start_pos)` sur chaque silence $\ge 0.1\text{s}$ entre deux îlots vocaux, ainsi qu'un séparateur d'appui interne au cœur des longs îlots continus ($\ge 1.3\text{s}$, $\ge 4$ mots) pour éviter toute dérive de vitesse à l'intérieur d'un même débit.
