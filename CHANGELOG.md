# Changelog — OmeRyth

Historique complet des modifications du projet **OmeRyth**, classé par date de commit (du plus récent au plus ancien).

---

## [2026-11-27] — Transcription Verbatim (Whisper Direct + Gladia + Wav2Vec2 CTC), Blancs 0.2s, Diarisation Biométrique & BS-RoFormer
- **`7d8715b`** — Transcription verbatim, alignement CTC, diarisation biométrique & séparation vocale avancée :
  - **Transcription verbatim (Whisper Local & Gladia AI)** :
    - Décodage Whisper Local (`medium`) en mode direct séquentiel (`--decoding full`, `patience=1.0`, `temperature=[0.0, 0.2]`, `hallucination_silence_threshold=2.0`) avec préservation des bégaiements et répétitions naturelles (2× à 4×), tout en éliminant uniquement les boucles dégénérées (≥ 5×/7×).
    - Récupération des bégaiements par émissions CTC Wav2Vec2 (`recover_stutters_from_ctc_emissions`, modèle `facebook/wav2vec2-base-10k-voxpopuli-ft-fr`) afin que Whisper Local atteigne la même précision verbatim que Gladia `Solaria-1`.
  - **Détection des blancs acoustiques (`0.2s`)** :
    - Analyse fine des silences inter-mots (`analyze_interword_acoustic_blanks`) avec gestion des clitiques, paires atomiques `|   |` dans `compute_rhythmic_separators` et préservation des blancs de `0.2s` dans `_snap_pause_pair`.
  - **Diarisation biométrique corrigée** :
    - Suppression de la normalisation Z-score CMVN globale destructrice dans `diarize_clean_phrases`, correction du calcul de pitch (`extract_local_pitch`) et ajout de `consolidate_same_voice_speakers` pour le mode auto de Gladia (évite la sur-segmentation d'un locuteur unique).
    - Ajout de la note de conception [docs/idee_diarisation_neuronale.md](docs/idee_diarisation_neuronale.md) pour la future diarisation neuronale (ECAPA-TDNN / WeSpeaker ONNX).
  - **Séparation vocale multi-moteurs & apprentissage** :
    - Intégration des workers **BS-RoFormer** (`bs_roformer_worker.py`) et **Meta SAM-Audio** (`sam_audio_worker.py`) en complément de Demucs.
    - Ajout du système d'apprentissage par récompense (`RewardStore`, `RewardSignal`).
  - **Tests & Build** : 34/34 tests unitaires Python (`test_timing.py`, `test_sam_audio_worker.py`, `test_bs_roformer_worker.py`) et 115/115 `SmokeTests` Java validés ; rebuild de `OmeRyth.jar` et `OmeRyth.exe`.

---

## [2026-11-05] — Traduction EN → FR Hors-Ligne, Adaptation Doublage & QoL (BETA)
- **`edd977e`** — Ajout fonctionnalité de transcription anglais → français + correctifs + nouvelles fonctionnalités + QoL (BETA) :
  - Traduction automatique hors-ligne Anglais → Français (MarianMT) et adaptation pour le doublage.
  - Améliorations d'ergonomie (QoL) et correctifs de stabilité sur la transcription et l'interface.

---

## [2026-11-04] — Synchronisation & Fusion de Branche
- **`283957b`** — Merge branch `develop` of `https://github.com/CreepyNoobz/OmeRyth` into `develop`.
- **`7b8956d`** — Synchronisation (`pull to ometitz`).

---

## [2026-11-01] — Version 1.4.0 : Étiquettes Rôles (10%-200%), Translucidité & Filigrane Interactif
- **`fdb5b0a`** — v1.4.0 : Slider de taille des étiquettes de rôles (10 %–200 %), translucidité automatique (`45 %`) lors d'un chevauchement avec une phrase, gizmo watermark interactif (déplacement, redimensionnement, rotation), miroir vidéo horizontal et améliorations d'export.

---

## [2026-10-25] — Restructuration
- **`4ffe008`** — Séparation des projets.

---

## [2026-10-11] — Fiabilisation Export, Clôture Manuelle & Calage Vocal
- **`7dd4d7c`** — Export : correction du blocage lors du clic *Exporter* (sécurisation try-catch, élimination des classes anonymes fermées, repli `FileUtils` et arrêt propre du build).
- **`1821750`** — Rythmo : correction de la clôture manuelle des phrases (`Entrée` en mode édition et hors édition).
- **`b23fdf1`** — Export : champ de recherche de mots pour pose automatique des balises et coupure ciblée des voix par réplique ou comédien.
- **`e04cb90`** — Transcription & Lecture : calage instantané de l'attaque vocale, séparateurs fermant les temps suivis d'un blanc et arrondi à `0.1s` à la pause.

---

## [2026-10-10] — Rendu 60 FPS Fluide, Aperçu Export & Balises Vocales Demucs
- **`903557a`** — Mise à jour des propriétés de personnalisation par défaut.
- **`791ade1`** — Suppression des saccades résiduelles : élimination du jitter VLC, pré-mise à l'échelle du snapshot vidéo/flou et texture de grille.
- **`bfd9f96`** — Optimisation lecture aperçu export : rendu direct haute vitesse 60 FPS sans réallocation, horloge `nanoTime` fluide.
- **`5c2d735`** — Export : optimisation de la barre de balises voix (textes en noir, suppression des icônes `[]` et retrait du texte sous les boutons).
- **`210440f`** — Transcription : fusion des répliques contiguës (`< 0.1s`) avec séparateur et écart minimal de `0.1s` entre phrases distinctes.
- **`9f6ef49`** — Ajout des balises d'exclusion de suppression vocale (Demucs) et lecteur de prévisualisation dans l'export vidéo.
- **`8bc419a`** — Fix positionnement du curseur lors d'un clic sur un mot dans la bande rythmo (alignement `FontMetrics` sans décalage).

---

## [2026-10-09] — Version 1.3.5 : NVENC, Demucs Haute Fidélité, Multi-Cœurs & Allègement Disque
- **`014e0ff`** — Optimisation export vidéo : Demucs ultra-rapide sans blocage à 90 %, accélération GPU NVENC et fix annulation erreur `null`.
- **`43f1b2b`** — Fix rollback et recul visuel de la bande rythmo lors de marche/arrêt avec `Espace`.
- **`d05b17c`** — Fix menu contextuel clic droit sur signes et support des signes fusionnés (suppression et défusionnement).
- **`c133c2a`** — Fix décalage audio et délai 1s à la reprise de pause vidéo (optimisation seek et buffering VLC).
- **`51c190c`** — Transcription : suppression sélection modèle (`medium` fixe) et ajout slider cœurs CPU.
- **`95cf3ac`** — Amélioration voice remover Demucs haute fidélité (`htdemucs_ft`, `shifts=2`, méthode minus et multi-threads).
- **`b4ebf02`** — Support performances max et sélection du nombre de cœurs CPU pour export vidéo et transcription.
- **`10a9074`** — Fix coupure audio stricte à la mise en pause et fin de vidéo.

---

## [2026-10-08] — Version 1.3.0 : Gap Typing, Presets d'Export & Optimisation Bande
- **`1a4ebf7`** — Ajout améliorations et bugfixes.
- **`103f05c`** — Merge pull request #1 from `CreepyNoobz/bugfixes`.
- **`1ef7132`** — Ajout correctifs et optimisation de la bande rythmo.

---

## [2026-10-07] — Correctifs Transcription
- **`7e6570d`** — Fix transcription part 0.5/2.
- **`c73bde5`** — Ajouts correctifs.

---

## [2026-09-30] — Correctifs
- **`39e34fa`** — Ajout bugfix.

---

## [2026-09-29] — Correctifs Transcription
- **`114c7ec`** — Ajout fix transcription.

---

## [2026-09-28] — Tests
- **`61d61f7`** — Ajout tests.

---

## [2026-09-25] — Ajouts Divers
- **`5fafa75`** — Ajout annexe.
- **`1306cfb`** — Ajout divers.
- **`aa9714c`** — Ajout.

---

## [2026-09-24] — Correctifs Transcription
- **`78e7dd8`** — Ajout fix transcription.

---

## [2026-09-23] — Synchronisation & Tests Web
- **`03fe944`** — Merge branch `develop` of `https://github.com/CreepyNoobz/OmeRyth` into `develop`.
- **`3a529be`** — Ajout modifications web test.

---

## [2026-09-22] — Synchronisation IA, Vitesse Whisper & Packaging
- **`b39f5a8`** — Correction synchronisation et transcription IA, optimisation vitesse Whisper et packaging OmeRyth.

---

## [2026-09-18] — Version 1.2.0 : Studio Web & Transcription IA Whisper
- **`1261ce6`** — Merge remote `origin/develop` with Web Studio and bug fixes.
- **`27af98f`** — Studio Web complet, transcription IA Whisper, édition dynamique au clic et calage rythmo.

---

## [2026-09-15] — Séparation du Projet Web
- **`fb85e23`** — Ajout changements et séparation du web vers un autre dépôt.

---

## [2026-09-14] — Export Vidéo, Suppression Vocale & Filtres
- **`d004598`** — Ajout site web test.
- **`1ed6524`** — Fix bugs.
- **`e4d8a68`** — Ajout.
- **`0549f1a`** — Ajout filtres, flèches début/fin, bugfixes et export vidéo.
- **`818f8ef`** — Ajout fichiers manquants.
- **`f832b26`** — Ajout de l'export en vidéo + enlèvement des voix lors de l'export + bugfixes.

---

## [2026-08-23] — Version 1.0.0 : Lancement Initial d'OmeRyth
- **`e00fe8e`** — Fix : retrait des 3 DLLs VLC corrompues du tracking (résidus LFS).
- **`8454a04`** — MAJ README.
- **`74ec66c`** — MAJ README.
- **`dddb3b0`** — MAJ changelog.
- **`8065d34`** — Version complète initiale du projet OmeRyth (bande rythmo 60 FPS, éditeur synchronisé, LibVLC, projets `.ome`).

---

## [2026-02-04] — Initialisation du Dépôt
- **`720d2d4`** — Initial commit.
