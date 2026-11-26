# Idée d'amélioration — Diarisation neuronale multi-personnages (ECAPA-TDNN / x-vector)

**Date :** 27/11/2026  
**Statut :** À implémenter demain

## Constat actuel
- La diarisation biométrique locale (MFCC + pitch F0) fonctionne très bien pour :
  - Ne plus inventer de faux personnages sur un monologue (ex. `TESTMBAPPE.rythmo` → **1 personnage** détecté proprement).
  - Séparer des voix bien contrastées (ex. homme vs femme / voix télé sur `JJBA15.mp4`).
- **Limite** : sur une scène d'anime/doublage avec plusieurs comédiens de même tessiture (ex. Joseph, Kakyoin, Avdol, Jotaro dans `JJBA15.mp4`), les MFCC seuls regroupent encore plusieurs voix masculines proches sous un même personnage.

## Piste à implémenter
Remplacer (ou compléter) le vecteur MFCC de `diarize_clean_phrases` et `consolidate_same_voice_speakers` par un **modèle d'empreintes vocales neuronal léger 100 % hors-ligne** (pas besoin de token HuggingFace) :

1. **Option recommandée — WeSpeaker / ECAPA-TDNN ONNX (`onnxruntime` déjà installé !)**
   - Poids ultra-légers (~25–80 Mo en `.onnx`), exécutés en quelques millisecondes sur CPU/CUDA via `onnxruntime` (déjà présent dans l'environnement Python).
   - Extrait un **vecteur biométrique 192D / 256D** par réplique insensible au volume, à l'intonation et au bruit de fond.
   - Permet de distinguer finement 2, 3, 4+ comédiens masculins (ou féminins) différents tout en gardant **1 seul personnage** sur un monologue expressif.
2. **Option alternative — `speechbrain/spkrec-ecapa-voxceleb` (PyTorch)**
   - Très précis (~85 Mo), public sans token HF, directement compatible PyTorch CUDA.

## Plan d'intégration prévu
1. Ajouter un petit module `whisperx_engine/omeryth_diarizer.py` avec chargement paresseux dans `whisper/cache` et repli automatique sur MFCC+F0 si hors-ligne/indisponible.
2. Utiliser ces embeddings neuronaux dans :
   - `diarize_clean_phrases` (Whisper) avec clustering hiérarchique + seuil cosinus calibré (même personne `< 0.35`, personnes distinctes `>= 0.45`).
   - `consolidate_same_voice_speakers` (Gladia mode auto) pour fusionner les faux doublons de locuteurs tout en gardant tous les vrais personnages.
3. Valider sur `TESTMBAPPE.rythmo` (doit rester **1 personnage**) et `JJBA15.mp4` (doit distinguer les différents comédiens de la scène).
