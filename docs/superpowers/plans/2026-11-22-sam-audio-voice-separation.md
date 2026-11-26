# Intégration Meta SAM-Audio pour la Séparation Vocale Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Permettre à l'utilisateur de choisir entre Demucs et Meta SAM-Audio pour filtrer les voix et conserver le fond sonore dans OmeRyth, avec compatibilité totale des balises temporelles.

**Architecture:** Un worker Python `whisperx_engine/sam_audio_worker.py` exécute l'inférence SAM-Audio avec un prompt textuel ciblant la voix et extrait le flux résiduel (musique/ambiance sans voix). L'application Java (`MediaWorkflowService` et `ExportVideoDialog`) intègre le sélecteur de moteur et achemine le fichier audio séparé dans le graphe de mixage FFmpeg existant qui applique les balises (`voiceKeepZones`).

**Tech Stack:** Java Swing, Python 3.12+, PyTorch, Meta SAM-Audio (`facebookresearch/sam-audio`), FFmpeg.

**Spec:** `docs/superpowers/specs/2026-11-22-sam-audio-voice-separation-design.md`

## Global Constraints

- Respect strict du protocole de communication IPC textuel `PROGRESS:step:100:message`, `SUCCESS:path` et `ERROR:message`.
- Préservation de la compatibilité avec les balises temporelles (`voiceKeepZones`) et les deux modes (`voiceCutMode` coupure ou conservation).
- Gestion transparente des cas où SAM-Audio n'est pas encore installé (message clair guidant l'utilisateur sans faire crasher l'export).
- Code Java compilant sans avertissements bloquants avec JDK 17+.

## Review Focus

1. **Absence du package `sam_audio` sur la machine** : le worker doit renvoyer une erreur explicite avec la commande `pip install git+https://github.com/facebookresearch/sam-audio.git` au lieu d'un crash brut.
2. **Gestion des balises temporelles** : le pipeline FFmpeg doit recevoir le fichier WAV extrait par SAM-Audio exactement comme avec Demucs (`separatedAudio`) pour appliquer le mixage temporel des balises.
3. **Format audio source non-WAV (ex: MP4)** : le worker doit extraire automatiquement un WAV studio temporaire via FFmpeg avant de le passer au modèle.
4. **Persistance des presets de montage** : l'ajout des champs `voiceSeparationEngine` et `samAudioPrompt` dans `ExportConfig` ne doit pas corrompre les presets existants dans `montage_presets.properties`.
5. **Prompt personnalisé** : si l'utilisateur saisit un prompt vide, utiliser la valeur par défaut `"speech, dialogue, voice"`.

---

### Task 1: Création du worker Python `whisperx_engine/sam_audio_worker.py`

**Files:**
- Create: `whisperx_engine/sam_audio_worker.py`
- Test: `whisperx_engine/sam_audio_worker.py` (exécution `--help` et mock/dry-run)

**Interfaces:**
- CLI Arguments :
  - `--input <str>` (requis) : chemin média source
  - `--output <str>` (requis) : chemin WAV généré
  - `--prompt <str>` (défaut : `"speech, dialogue, voice"`) : prompt textuel
  - `--stem <str>` (choix : `residual`, `target`, défaut : `residual`)
  - `--device <str>` (choix : `auto`, `cuda`, `cpu`, défaut : `auto`)
  - `--model <str>` (défaut : `"facebook/sam-audio-base"`)
- Sorties stdout :
  - `PROGRESS:<step>:<total>:<message>`
  - `SUCCESS:<path>`
  - `ERROR:<message>`

- [ ] **Step 1: Créer le script `whisperx_engine/sam_audio_worker.py` avec extraction audio FFmpeg, parsing des arguments et protocole IPC**
- [ ] **Step 2: Implémenter l'inférence SAM-Audio avec fallback informatif si les dépendances ne sont pas installées**
- [ ] **Step 3: Vérifier l'exécution CLI du worker avec `python whisperx_engine/sam_audio_worker.py --help`**

---

### Task 2: Mise à jour du service média `MediaWorkflowService.java`

**Files:**
- Modify: `src/app/services/MediaWorkflowService.java`

**Interfaces:**
- Méthodes ajoutées :
  - `public File findSamAudioWorkerScript()`
  - `public boolean isSamAudioAvailable()`
  - `public boolean runSamAudioSeparation(File inputFile, File outputFile, String prompt, java.util.function.BiConsumer<Integer, String> progressCallback, java.util.function.BooleanSupplier cancelChecker, AtomicReference<Process> activeProcessRef)`
- Modifications :
  - Dans la boucle d'export vidéo (`exportVideoMontageStreamDirect`), vérifier `config.voiceSeparationEngine`. Si `"SAM_AUDIO"`, appeler `runSamAudioSeparation` au lieu de `runDemucsSeparation`.
  - Assurer que `separatedAudio` est assigné avec le fichier produit et passé à FFmpeg pour le mixage des balises (`voiceKeepZones`).

- [ ] **Step 1: Ajouter `findSamAudioWorkerScript()` et `isSamAudioAvailable()` dans `MediaWorkflowService.java`**
- [ ] **Step 2: Ajouter la méthode `runSamAudioSeparation(...)` dans `MediaWorkflowService.java` avec communication par pipes et suivi de progression**
- [ ] **Step 3: Brancher le choix du moteur dans `exportVideoMontageStreamDirect` et dans `extraireAudioSansVoix`**

---

### Task 3: Mise à jour de l'interface `ExportVideoDialog.java`

**Files:**
- Modify: `src/app/ui/ExportVideoDialog.java`

**Interfaces:**
- Champs dans `ExportConfig` :
  - `public String voiceSeparationEngine = "DEMUCS";` // "DEMUCS" ou "SAM_AUDIO"
  - `public String samAudioPrompt = "speech, dialogue, voice";`
- Composants UI dans `ExportVideoDialog` :
  - `JComboBox<String> cboVoiceSeparationEngine` : options "Demucs IA (Facebook Research)" et "SAM-Audio IA (Meta AI)"
  - `JTextField txtSamAudioPrompt` : visible/activé quand SAM-Audio est choisi
- Persistance :
  - Rétro-compatibilité lors de la lecture des presets de montage (défaut à "DEMUCS" si absent).

- [ ] **Step 1: Ajouter `voiceSeparationEngine` et `samAudioPrompt` dans `ExportConfig` et `MontagePreset`**
- [ ] **Step 2: Ajouter les composants UI de sélection du moteur et du prompt sous l'option « Retirer les voix »**
- [ ] **Step 3: Relier la sélection à l'affichage dynamique du champ prompt et au rafraîchissement des balises**
- [ ] **Step 4: Mettre à jour la sérialisation/désérialisation des presets de montage pour préserver les nouveaux réglages**

---

### Task 4: Compilation, Validation et Tests

**Files:**
- Compile: Tout le projet Java via `build.bat` ou script de build
- Run verification tests

- [ ] **Step 1: Compiler le projet avec `build.bat` ou `javac` et vérifier l'absence d'erreurs**
- [ ] **Step 2: Tester l'appel de `sam_audio_worker.py` en ligne de commande avec simulation d'arguments**
- [ ] **Step 3: Vérifier que le JAR ou les classes se lancent correctement**
