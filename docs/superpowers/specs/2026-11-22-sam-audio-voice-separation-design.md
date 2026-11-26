# Architecture Séparation Vocale IA : Support Multi-Moteur (Demucs & Meta SAM-Audio)

**Date** : 2026-11-22  
**Statut** : Validé avec l'utilisateur  

## 1. Contexte & Objectif
Actuellement, OmeRyth propose la suppression des dialogues et l'isolation des ambiances/musiques uniquement via le modèle neuronal **Demucs** (ou repli acoustique FFmpeg).  
L'objectif est d'ajouter le support de **SAM-Audio** de Meta (`facebookresearch/sam-audio`), permettant à l'utilisateur de choisir entre **Demucs** et **SAM-Audio** lors du filtrage des voix, tout en garantissant :
1. L'isolation propre du fond sonore (musique + bruitages) sans aucune voix via le prompt de séparation (`speech, dialogue, vocal` -> extraction de la piste résiduelle sans voix).
2. La compatibilité totale avec les **balises temporelles** (`voiceKeepZones`, mode coupure ciblée ou conservation) de la timeline de montage.

---

## 2. Analyse Technique & Points Clés

### 2.1 Moteur Python (`sam_audio_worker.py`)
- Un nouveau script Python `whisperx_engine/sam_audio_worker.py` implémente le worker pour SAM-Audio, calqué sur le protocole IPC textuel de `demucs_worker.py` :
  - `PROGRESS:<step>:<total>:<message>`
  - `SUCCESS:<path>`
  - `ERROR:<message>`
- Paramètres :
  - `--input` : fichier vidéo ou audio source (conversion en WAV 44.1/48kHz si nécessaire).
  - `--output` : fichier WAV de destination.
  - `--prompt` : prompt textuel de ciblage (défaut : `"speech, dialogue, voice"`).
  - `--stem` : `"residual"` (par défaut, conserve 100% du son sans les voix) ou `"target"` (voix isolées).
  - `--device` : `"auto"`, `"cuda"` ou `"cpu"`.
  - `--model` : `"facebook/sam-audio-base"` (défaut) ou `"facebook/sam-audio-large"`.

### 2.2 Intégration Java (`MediaWorkflowService` & `ExportVideoDialog`)
- **Configuration d'export (`ExportConfig`)** :
  - Ajout du champ `public String voiceSeparationEngine = "DEMUCS";` ("DEMUCS" ou "SAM_AUDIO").
  - Ajout du champ `public String samAudioPrompt = "speech, dialogue, voice";`.
- **Interface Utilisateur (`ExportVideoDialog`)** :
  - À côté ou en sous-option de la case à cocher « Retirer les voix », ajout d'un sélecteur déroulant `JComboBox<String>` :
    - `Demucs IA (Facebook Research)`
    - `SAM-Audio IA (Meta AI)`
  - Affichage conditionnel d'un champ prompt personnalisable si SAM-Audio est sélectionné (avec valeur par défaut `"speech, dialogue, voice"` / `"voix, paroles, dialogue"`).
- **Compatibilité Balises (`voiceKeepZones`)** :
  - `MediaWorkflowService` exécute le worker choisi (Demucs ou SAM-Audio) pour produire le fichier temporaire `separatedAudio.wav`.
  - Le filtre complexe FFmpeg existant combine ensuite `[2:a]` (le son nettoyé) et `[1:a]` (l'audio original) aux coordonnées temporelles définies par les balises. Aucun changement n'est requis sur le filtre FFmpeg, garantissant une compatibilité immédiate et parfaite.

---

## 3. Plan de Réalisation
1. Création du worker Python `whisperx_engine/sam_audio_worker.py`.
2. Ajout de la détection et des méthodes d'appel dans `MediaWorkflowService.java` (`isSamAudioAvailable()`, `runSamAudioSeparation()`).
3. Mise à jour de l'interface `ExportVideoDialog.java` avec le sélecteur de moteur et le prompt.
4. Validation de la compilation Java et tests de non-régression.
