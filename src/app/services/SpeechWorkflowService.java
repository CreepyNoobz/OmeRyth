package app.services;

import java.io.*;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.text.SimpleDateFormat;
import java.util.*;
import java.util.regex.*;
import app.ui.TextManager;

/**
 * Service orchestrant la transcription vocale haute fidélité pour le doublage.
 * <p>
 * Architecture technique :
 * <ul>
 *   <li><b>Moteur de reconnaissance :</b> Exécution asynchrone du script Python {@code whisperx_worker.py}
 *       basé sur <i>faster-whisper</i> (CTranslate2 int8) et <i>Silero VAD</i>.</li>
 *   <li><b>Protocole de communication IPC :</b> Dialogue bidirectionnel en temps réel via les flux standards (stdout/stdin)
 *       avec balises textuelles ({@code PROGRESS:step:total:msg}, {@code LIVE_SEGMENT:...}, {@code FINAL_SEGMENT:...}).</li>
 *   <li><b>Isolation & Sécurité :</b> Arbre de processus sous haute surveillance. En cas d'annulation ou de fermeture
 *       abrupte d'OmeRyth, un ShutdownHook Java déclenche une destruction récursive de l'arbre de processus
 *       via {@code ProcessHandle.descendants()} et la commande Windows {@code taskkill /F /T /PID} pour éliminer
 *       tout processus zombie en mémoire.</li>
 *   <li><b>Zéro dépendance Java :</b> Analyse syntaxique du flux JSON réalisée en interne par une machine à états finis
 *       comptabilisant la profondeur des accolades.</li>
 * </ul>
 * </p>
 */
public class SpeechWorkflowService {

    public static final double GRID_STEP_SEC = 0.1;
    public static final double MIN_PHRASE_GAP_SEC = 0.1;
    public static final double MIN_PHRASE_DUR_SEC = 0.2;

    /**
     * Arrondi half-up strict au dixième de seconde (0.1 s), float-safe (0.15 -> 0.2, 0.14 -> 0.1).
     */
    public static double snapTenth(double t) {
        return BigDecimal.valueOf(t).setScale(1, RoundingMode.HALF_UP).doubleValue();
    }

    private static final Set<Process> ACTIVE_PROCESSES = Collections.synchronizedSet(new HashSet<>());
    private Process currentProcess = null;
    private volatile boolean isCancelled = false;

    static {
        // Garantit qu'aucun processus Python ou FFmpeg ne reste orphelin en arrière-plan à la fermeture d'OmeRyth
        Runtime.getRuntime().addShutdownHook(new Thread(SpeechWorkflowService::killAllProcesses));
    }

    /**
     * Arrête immédiatement et sans délai tous les processus actifs enregistrés ainsi que leurs descendants.
     */
    public static void killAllProcesses() {
        synchronized (ACTIVE_PROCESSES) {
            for (Process p : ACTIVE_PROCESSES) {
                try {
                    killProcessTree(p);
                } catch (Exception ignored) {}
            }
            ACTIVE_PROCESSES.clear();
        }
    }

    /**
     * Détruit de manière récursive et immédiate un processus et tous ses sous-processus descendants.
     * <p>
     * Sous Windows, la création de sous-processus par Python (ex: workers PyTorch ou FFmpeg) échappe souvent
     * au simple {@link Process#destroy()}. Cette méthode combine donc l'API ProcessHandle de Java et l'utilitaire
     * système {@code taskkill /F /T} pour une terminaison garantie et sans résidu.
     * </p>
     *
     * @param p Le processus parent à neutraliser.
     */
    public static void killProcessTree(Process p) {
        if (p == null) return;
        try {
            long pid = -1;
            try {
                pid = p.pid();
            } catch (Throwable ignored) {}

            // 1. Tuer tous les sous-processus descendants via l'API ProcessHandle (Java 9+)
            try {
                p.descendants().forEach(h -> {
                    try { h.destroyForcibly(); } catch (Throwable ignored) {}
                });
            } catch (Throwable ignored) {}

            // 2. Sur Windows, taskkill /F /T /PID garantit l'élimination de tout arbre de processus
            if (pid > 0 && System.getProperty("os.name", "").toLowerCase().contains("win")) {
                try {
                    new ProcessBuilder("taskkill", "/F", "/T", "/PID", String.valueOf(pid))
                            .start()
                            .waitFor(2, java.util.concurrent.TimeUnit.SECONDS);
                } catch (Throwable ignored) {}
            }

            // 3. Forcer l'arrêt du processus lui-même
            if (p.isAlive()) {
                p.destroyForcibly();
            }
        } catch (Throwable ignored) {}
    }

    /**
     * Timing précis d'un mot unitaire dans la réplique.
     */
    public static class WordTiming {
        public String word;
        public double start;
        public double end;

        public WordTiming(String word, double start, double end) {
            this.word = word;
            this.start = start;
            this.end = end;
        }
    }

    /**
     * Séparateur rythmique interne (INNER) pour caler les mots rallongés et variations de débit.
     */
    public static class RhythmicSeparator {
        public double time;
        public int splitIndex;

        public RhythmicSeparator(double time, int splitIndex) {
            this.time = time;
            this.splitIndex = splitIndex;
        }

        public double getTime() { return time; }
        public int getSplitIndex() { return splitIndex; }
    }

    /**
     * Segment de transcription unitaire avec timecodes précis.
     */
    public static class TranscriptionSegment {
        public int id;
        public String speaker;
        public double startSeconds;
        public double endSeconds;
        public String text;
        public List<WordTiming> words = new ArrayList<>();
        public List<RhythmicSeparator> separators = new ArrayList<>();
        public String customRoleName = null;
        public String sourceText = null;
        public String characterLabel = null;
        public double speakerConfidence = 0.90;
        public String emotion = "neutre";
        public String register = "courant";
        public int syllables = 0;
        public int sourceSyllables = 0;
        public double estimatedDuration = 0.0;
        public String selectedVersion = "synchro";
        public String versionFidele = null;
        public String versionDoublage = null;
        public String versionSynchro = null;
        public String versionCourte = null;
        public double qualityScore = 90.0;
        public boolean qualityPassed = true;
        public int assignedBand = -1;
        public String userFeedback = null;
        public String userFeedbackCategory = null;
        public String userFeedbackComment = null;

        public TranscriptionSegment(int id, String speaker, double startSeconds, double endSeconds, String text) {
            this.id = id;
            this.speaker = speaker;
            this.startSeconds = startSeconds;
            this.endSeconds = endSeconds;
            this.text = text;
            this.syllables = estimateFrenchSyllables(text);
            this.versionFidele = text;
            this.versionDoublage = text;
            this.versionSynchro = text;
            this.versionCourte = text;
        }

        public int getId() { return id; }
        public String getSpeaker() { return speaker; }
        public double getStartSeconds() { return startSeconds; }
        public double getEndSeconds() { return endSeconds; }
        public String getText() { return text; }
        public double getDuration() { return Math.max(0, endSeconds - startSeconds); }
        public List<WordTiming> getWords() { return words; }
        public List<RhythmicSeparator> getSeparators() { return separators; }
        public String getSourceText() { return sourceText; }
        public double getSpeakerConfidence() { return speakerConfidence; }
        public String getEmotion() { return emotion != null ? emotion : "neutre"; }
        public int getSyllables() { return syllables > 0 ? syllables : estimateFrenchSyllables(text); }
        public double getQualityScore() { return qualityScore; }

        public String getAdaptationForVersion(String versionKey) {
            if (versionKey == null) return text;
            switch (versionKey.toLowerCase(Locale.ROOT).trim()) {
                case "fidele":
                case "fidèle":
                case "v1":
                    return (versionFidele != null && !versionFidele.isBlank()) ? versionFidele : text;
                case "doublage":
                case "adaptée doublage":
                case "adaptee doublage":
                case "v2":
                    return (versionDoublage != null && !versionDoublage.isBlank()) ? versionDoublage : text;
                case "synchro":
                case "synchronisation":
                case "v3":
                    return (versionSynchro != null && !versionSynchro.isBlank()) ? versionSynchro : text;
                case "courte":
                case "v4":
                    return (versionCourte != null && !versionCourte.isBlank()) ? versionCourte : text;
                default:
                    return text;
            }
        }

        public void selectAdaptationVersion(String versionKey) {
            String normalized = normalizeVersionKey(versionKey);
            String targetText = getAdaptationForVersion(normalized);
            this.selectedVersion = normalized;
            if (targetText != null && !targetText.isBlank()) {
                this.text = targetText.trim();
                this.syllables = estimateFrenchSyllables(this.text);
                retimeWordsForUpdatedText();
            }
        }

        public void retimeWordsForUpdatedText() {
            if (this.text == null || this.text.isBlank()) return;
            String[] tokens = this.text.trim().split("\\s+");
            List<String> validTokens = new ArrayList<>();
            for (String tok : tokens) {
                if (hasAlphanumeric(tok)) validTokens.add(tok.trim());
            }
            if (validTokens.isEmpty()) return;
            double s0 = this.startSeconds;
            double e0 = Math.max(s0 + 0.15, this.endSeconds);
            double dur = e0 - s0;
            double step = dur / validTokens.size();
            this.words.clear();
            for (int i = 0; i < validTokens.size(); i++) {
                double ws = Math.round((s0 + i * step) * 1000.0) / 1000.0;
                double we = Math.round((s0 + (i + 1) * step) * 1000.0) / 1000.0;
                this.words.add(new WordTiming(validTokens.get(i), ws, we));
            }
        }

        public int getSpeakerIndex() {
            if (speaker == null || speaker.isBlank()) return 0;
            Matcher m = Pattern.compile("(\\d+)").matcher(speaker);
            if (m.find()) {
                try {
                    return Integer.parseInt(m.group(1));
                } catch (Exception ignored) {}
            }
            return 0;
        }

        public String getSpeakerDisplayName() {
            if (customRoleName != null && !customRoleName.isBlank()) {
                return customRoleName;
            }
            if (characterLabel != null && !characterLabel.isBlank()) {
                return characterLabel;
            }
            return "Personnage " + (getSpeakerIndex() + 1);
        }

        public TranscriptionSegment copy() {
            TranscriptionSegment clone = new TranscriptionSegment(this.id, this.speaker, this.startSeconds, this.endSeconds, this.text);
            clone.customRoleName = this.customRoleName;
            clone.sourceText = this.sourceText;
            clone.characterLabel = this.characterLabel;
            clone.speakerConfidence = this.speakerConfidence;
            clone.emotion = this.emotion;
            clone.register = this.register;
            clone.syllables = this.syllables;
            clone.sourceSyllables = this.sourceSyllables;
            clone.estimatedDuration = this.estimatedDuration;
            clone.selectedVersion = this.selectedVersion;
            clone.versionFidele = this.versionFidele;
            clone.versionDoublage = this.versionDoublage;
            clone.versionSynchro = this.versionSynchro;
            clone.versionCourte = this.versionCourte;
            clone.qualityScore = this.qualityScore;
            clone.qualityPassed = this.qualityPassed;
            clone.assignedBand = this.assignedBand;
            if (this.words != null) {
                for (WordTiming w : this.words) {
                    if (w != null) clone.words.add(new WordTiming(w.word, w.start, w.end));
                }
            }
            if (this.separators != null) {
                for (RhythmicSeparator s : this.separators) {
                    if (s != null) clone.separators.add(new RhythmicSeparator(s.time, s.splitIndex));
                }
            }
            return clone;
        }
    }

    /**
     * Résultat global de la transcription.
     */
    public static class TranscriptionResult {
        public List<TranscriptionSegment> segments;
        public File reportFile;

        public TranscriptionResult(List<TranscriptionSegment> segments, File reportFile) {
            this.segments = segments;
            this.reportFile = reportFile;
        }
    }

    /**
     * Interface de rappel pour les événements de transcription.
     */
    public interface TranscriptionCallback {
        void onProgress(int percentage, String message);
        void onSegmentFound(TranscriptionSegment segment);
        void onComplete(TranscriptionResult result);
        void onError(String errorMessage);
    }

    /** Annule la transcription en cours et libère immédiatement toutes les ressources et processus. */
    public void cancel() {
        isCancelled = true;
        if (currentProcess != null) {
            killProcessTree(currentProcess);
            unregisterProcess(currentProcess);
            currentProcess = null;
        }
    }

    /**
     * Détecte l'exécutable Python embarqué, virtuel ou système.
     */
    private static volatile String cachedPython = null;
    private static volatile String cachedFfmpeg = null;

    public String findPython() {
        if (cachedPython != null && (new File(cachedPython).exists() || cachedPython.equals("python") || cachedPython.equals("python3") || cachedPython.equals("py"))) {
            return cachedPython;
        }

        // 1. Chercher d'abord un Python portable embarqué dans l'application
        File[] localCandidates = {
            new File("python/python.exe"),
            new File("whisperx_engine/python/python.exe"),
            new File("whisperx_engine/venv/Scripts/python.exe"),
            new File("venv/Scripts/python.exe"),
            new File("env/Scripts/python.exe")
        };
        for (File f : localCandidates) {
            if (f.exists() && f.isFile()) {
                cachedPython = f.getAbsolutePath();
                return cachedPython;
            }
        }

        // 2. Chercher dans les chemins d'installation standards Windows (AppData)
        String localAppData = System.getenv("LOCALAPPDATA");
        if (localAppData != null) {
            File pyPrograms = new File(localAppData, "Programs/Python");
            if (pyPrograms.exists() && pyPrograms.isDirectory()) {
                File[] pyDirs = pyPrograms.listFiles((dir, name) -> name.startsWith("Python"));
                if (pyDirs != null) {
                    // Trier par version la plus récente en premier
                    Arrays.sort(pyDirs, (a, b) -> b.getName().compareTo(a.getName()));
                    for (File d : pyDirs) {
                        File pyExe = new File(d, "python.exe");
                        if (pyExe.exists()) {
                            cachedPython = pyExe.getAbsolutePath();
                            return cachedPython;
                        }
                    }
                }
            }
        }

        // 3. Chercher dans le PATH système
        String[] candidates = {"python", "python3", "py"};
        for (String cmd : candidates) {
            try {
                ProcessBuilder pb = new ProcessBuilder(cmd, "--version");
                pb.redirectErrorStream(true);
                Process p = pb.start();
                try (InputStream is = p.getInputStream()) {
                    is.transferTo(OutputStream.nullOutputStream());
                }
                if (p.waitFor() == 0) {
                    cachedPython = cmd;
                    return cachedPython;
                }
            } catch (Exception ignored) {}
        }
        return null;
    }

    /**
     * Détecte le binaire FFmpeg embarqué ou système.
     */
    public String findFfmpeg() {
        if (cachedFfmpeg != null && (new File(cachedFfmpeg).exists() || cachedFfmpeg.equals("ffmpeg"))) {
            return cachedFfmpeg;
        }

        File localFfmpeg = new File("ffmpeg/ffmpeg.exe");
        if (localFfmpeg.exists()) {
            cachedFfmpeg = localFfmpeg.getAbsolutePath();
            return cachedFfmpeg;
        }

        File commonFfmpeg = new File("C:/ffmpeg/bin/ffmpeg.exe");
        if (commonFfmpeg.exists()) {
            cachedFfmpeg = commonFfmpeg.getAbsolutePath();
            return cachedFfmpeg;
        }

        try {
            ProcessBuilder pb = new ProcessBuilder("ffmpeg", "-version");
            pb.redirectErrorStream(true);
            Process p = pb.start();
            try (InputStream is = p.getInputStream()) {
                is.transferTo(OutputStream.nullOutputStream());
            }
            if (p.waitFor() == 0) {
                cachedFfmpeg = "ffmpeg";
                return cachedFfmpeg;
            }
        } catch (Exception ignored) {}

        return null;
    }

    /**
     * Détecte le script worker WhisperX.
     */
    public File findWorkerScript() {
        File f = new File("whisperx_engine/whisperx_worker.py");
        if (f.exists()) return f;
        return null;
    }

    private static volatile Boolean cachedCudaAvailable = null;

    /**
     * Vérifie de façon rigoureuse et rapide si un GPU compatible CUDA est présent
     * avec ctranslate2 sans bloquer l'application. Le résultat est mis en cache.
     */
    public static boolean isCudaAvailable() {
        if (cachedCudaAvailable != null) {
            return cachedCudaAvailable;
        }
        try {
            SpeechWorkflowService service = new SpeechWorkflowService();
            String py = service.findPython();
            if (py == null) {
                cachedCudaAvailable = false;
                return false;
            }
            ProcessBuilder pb = new ProcessBuilder(py, "-c",
                    "import ctranslate2; assert ctranslate2.get_cuda_device_count() > 0");
            pb.redirectErrorStream(true);
            Process p = pb.start();
            try (InputStream is = p.getInputStream()) {
                is.transferTo(OutputStream.nullOutputStream());
            }
            boolean ok = (p.waitFor() == 0);
            cachedCudaAvailable = ok;
            return ok;
        } catch (Exception e) {
            cachedCudaAvailable = false;
            return false;
        }
    }

    /**
     * Extrait l'audio de la vidéo en format WAV 16kHz mono, synchronisé précisément 1:1
     * avec la vidéo sans altération temporelle.
     * Utilise tous les cœurs CPU disponibles (-threads 0) pour une extraction ultra-rapide.
     */
    public boolean extractAudio(File videoFile, File outputWav) {
        String ffmpeg = findFfmpeg();
        if (ffmpeg == null) return false;

        // 1. Extraction 1:1 recalée sur first_pts=0 et canal principal 0:a:0 (synchronisation absolue avec VLC)
        ProcessBuilder ptsPb = new ProcessBuilder(
                ffmpeg, "-threads", "0", "-i", videoFile.getAbsolutePath(),
                "-map", "0:a:0?",
                "-vn", "-sn", "-dn", "-af", "aresample=async=1:first_pts=0",
                "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                outputWav.getAbsolutePath(), "-y"
        );
        ptsPb.redirectErrorStream(true);
        try {
            Process p0 = ptsPb.start();
            registerProcess(p0);
            try (InputStream is = p0.getInputStream()) {
                is.transferTo(OutputStream.nullOutputStream());
            }
            int exit0 = p0.waitFor();
            unregisterProcess(p0);
            if (exit0 == 0 && outputWav.exists() && outputWav.length() > 0) {
                return true;
            }
        } catch (Exception ignored) {}

        // 2. Repli extraction directe sans filtre
        ProcessBuilder pb = new ProcessBuilder(
                ffmpeg, "-threads", "0", "-i", videoFile.getAbsolutePath(),
                "-map", "0:a:0?",
                "-vn", "-sn", "-dn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                outputWav.getAbsolutePath(), "-y"
        );
        pb.redirectErrorStream(true);
        try {
            Process p = pb.start();
            registerProcess(p);
            try (InputStream is = p.getInputStream()) {
                is.transferTo(OutputStream.nullOutputStream());
            }
            int exit = p.waitFor();
            unregisterProcess(p);
            if (exit == 0 && outputWav.exists() && outputWav.length() > 0) {
                return true;
            }
        } catch (Exception ignored) {}

        // Repli avec normalisation douce de volume
        ProcessBuilder fallbackPb = new ProcessBuilder(
                ffmpeg, "-threads", "0", "-i", videoFile.getAbsolutePath(),
                "-vn", "-sn", "-dn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                "-af", "volume=1.1",
                outputWav.getAbsolutePath(), "-y"
        );
        fallbackPb.redirectErrorStream(true);
        try {
            Process p2 = fallbackPb.start();
            registerProcess(p2);
            try (InputStream is = p2.getInputStream()) {
                is.transferTo(OutputStream.nullOutputStream());
            }
            int exit = p2.waitFor();
            unregisterProcess(p2);
            return exit == 0 && outputWav.exists() && outputWav.length() > 0;
        } catch (Exception e) {
            return false;
        }
    }

    /**
     * Lance la transcription vocale haute précision WhisperX en tâche de fond (compatibilité).
     */
    public void transcribe(File videoFile, int numSpeakers, String language, String modelName,
                           int threadCount, TranscriptionCallback callback) {
        transcribe(videoFile, numSpeakers, language, modelName, threadCount, "auto", callback);
    }

    /**
     * Lance la transcription vocale haute précision avec choix d'accélération matérielle.
     */
    public void transcribe(File videoFile, int numSpeakers, String language, String modelName,
                           int threadCount, String hardwareDevice, TranscriptionCallback callback) {
        transcribe(videoFile, numSpeakers, language, modelName, threadCount, hardwareDevice, "whisper", null, callback);
    }

    /**
     * Normalise un nom de modèle Whisper vers l'ensemble léger de base ("tiny", "base", "small", "medium").
     */
    public static String normalizeWhisperModel(String modelName) {
        if (modelName == null || modelName.isBlank()) {
            return "medium";
        }
        String clean = modelName.toLowerCase().trim();
        if (clean.contains("base")) {
            return "base";
        }
        if (clean.contains("tiny")) {
            return "tiny";
        }
        if (clean.contains("small")) {
            return "small";
        }
        return "medium";
    }

    /**
     * Lance la transcription vocale avec sélection du moteur (Whisper local ou Gladia AI Cloud).
     */
    public void transcribe(File videoFile, int numSpeakers, String language, String modelName,
                           int threadCount, String hardwareDevice, String engine, String gladiaApiKey,
                           TranscriptionCallback callback) {
        isCancelled = false;
        new Thread(() -> {
            File tempDir = new File("temp");
            if (!tempDir.exists()) tempDir.mkdirs();

            File tempWav = new File(tempDir, "audio_" + System.currentTimeMillis() + ".wav");
            File resultJson = new File(tempDir, "result_" + System.currentTimeMillis() + ".json");
            String dateStr = new SimpleDateFormat("yyyyMMdd_HHmmss").format(new Date());
            File reportFile = new File(tempDir, "report_" + dateStr + ".json");

            try {
                // 1. Vérification FFmpeg & Python
                String ffmpeg = findFfmpeg();
                if (ffmpeg == null) {
                    callback.onError("FFmpeg introuvable.");
                    return;
                }

                String python = findPython();
                if (python == null) {
                    callback.onError("Python introuvable sur le système.");
                    return;
                }

                File workerScript = findWorkerScript();
                if (workerScript == null) {
                    callback.onError("Script whisperx_engine/whisperx_worker.py introuvable.");
                    return;
                }

                // 2. Extraction audio
                callback.onProgress(5, "Extraction audio haute vitesse de la vidéo...");
                if (!extractAudio(videoFile, tempWav)) {
                    if (isCancelled) return;
                    callback.onError("Échec de l'extraction audio.");
                    return;
                }

                if (isCancelled) return;

                // 3. Préparation de la commande
                String selectedEngine = (engine != null && engine.equalsIgnoreCase("gladia")) ? "gladia" : "whisper";
                String apiKey = (gladiaApiKey != null && !gladiaApiKey.isBlank()) ? gladiaApiKey.trim() : app.utils.FileUtils.loadGladiaApiKey();

                String cleanModel = normalizeWhisperModel(modelName);

                int safeThreads = threadCount > 0 ? threadCount : 4;
                String langCode = (language != null && !language.isBlank()) ? language.toLowerCase().trim() : "fr";
                if ((langCode.contains("fr") && langCode.contains("en")) || langCode.contains("auto") || langCode.contains("biling")) {
                    langCode = "fr+en";
                } else if (langCode.contains("en") || langCode.contains("ang")) {
                    langCode = "en";
                } else {
                    langCode = "fr";
                }

                String hw = (hardwareDevice != null && !hardwareDevice.isBlank()) ? hardwareDevice.toLowerCase().trim() : "auto";
                String devLabel = selectedEngine.equals("gladia") ? "Cloud Gladia API (Solaria)" : (hw.equals("cuda") ? "GPU NVIDIA CUDA" : "CPU Multi-cœurs");
                callback.onProgress(15, selectedEngine.equals("gladia") ? "Initialisation Gladia AI (API Cloud)..." : "Initialisation WhisperX (" + cleanModel.toUpperCase() + " sur " + devLabel + ")...");

                List<String> command = new ArrayList<>(Arrays.asList(
                        python, "-u", workerScript.getAbsolutePath(),
                        "--audio", tempWav.getAbsolutePath(),
                        "--num-speakers", String.valueOf(Math.max(0, numSpeakers)),
                        "--lang", langCode,
                        "--translate-to", "fr",
                        "--engine", selectedEngine,
                        "--gladia-key", apiKey,
                        "--model", cleanModel,
                        "--threads", String.valueOf(safeThreads),
                        "--device", hw,
                        "--output", resultJson.getAbsolutePath(),
                        "--report", reportFile.getAbsolutePath()
                ));

                ProcessBuilder pb = new ProcessBuilder(command);
                pb.environment().put("PYTHONIOENCODING", "utf-8");
                pb.environment().put("PYTHONUTF8", "1");
                pb.redirectErrorStream(true);
                currentProcess = pb.start();
                registerProcess(currentProcess);

                List<String> outputLogs = new ArrayList<>();
                List<TranscriptionSegment> liveSegments = new ArrayList<>();
                List<TranscriptionSegment> finalStreamedSegments = new ArrayList<>();

                try (BufferedReader reader = new BufferedReader(new InputStreamReader(currentProcess.getInputStream(), StandardCharsets.UTF_8))) {
                    String line;
                    while ((line = reader.readLine()) != null) {
                        if (isCancelled) break;
                        outputLogs.add(line);

                        if (line.startsWith("PROGRESS:")) {
                            String[] parts = line.split(":", 4);
                            if (parts.length >= 4) {
                                try {
                                    int step = Integer.parseInt(parts[1]);
                                    int total = Integer.parseInt(parts[2]);
                                    String msg = parts[3];
                                    callback.onProgress((step * 100) / total, msg);
                                } catch (NumberFormatException ignored) {}
                            }
                        } else if (line.startsWith("LIVE_SEGMENT:")) {
                            String jsonStr = line.substring(13).trim();
                            TranscriptionSegment seg = parseSingleSegment(jsonStr);
                            if (seg != null) {
                                liveSegments.add(seg);
                                callback.onSegmentFound(seg);
                            }
                        } else if (line.startsWith("FINAL_SEGMENT:")) {
                            String jsonStr = line.substring(14).trim();
                            TranscriptionSegment seg = parseSingleSegment(jsonStr);
                            if (seg != null) {
                                finalStreamedSegments.add(seg);
                            }
                        } else if (line.startsWith("SEGMENT:")) {
                            String jsonStr = line.substring(8).trim();
                            TranscriptionSegment seg = parseSingleSegment(jsonStr);
                            if (seg != null) {
                                finalStreamedSegments.add(seg);
                                if (liveSegments.isEmpty()) {
                                    callback.onSegmentFound(seg);
                                }
                            }
                        } else if (line.startsWith("INFO:")) {
                            callback.onProgress(-1, line.substring(5).trim());
                        } else if (line.startsWith("ERROR:")) {
                            callback.onError(line.substring(6));
                            if (tempWav.exists()) tempWav.delete();
                            return;
                        }
                    }
                }

                int exitCode = currentProcess.waitFor();
                unregisterProcess(currentProcess);

                if (isCancelled) return;

                if (exitCode != 0 && liveSegments.isEmpty() && finalStreamedSegments.isEmpty()) {
                    String errDetail = String.join("\n", outputLogs);
                    callback.onError("Échec du processus noScribe (code " + exitCode + ") :\n" + errDetail);
                    return;
                }

                // 4. Récupération des segments finaux avec garantie anti-doublon
                List<TranscriptionSegment> finalSegments = new ArrayList<>();
                if (resultJson.exists()) {
                    try {
                        String jsonContent = Files.readString(resultJson.toPath(), StandardCharsets.UTF_8);
                        List<TranscriptionSegment> parsed = parseResultJson(jsonContent, finalStreamedSegments);
                        if (parsed != null && !parsed.isEmpty()) {
                            finalSegments = parsed;
                        }
                    } catch (Exception ignored) {}
                }

                if (finalSegments.isEmpty()) {
                    if (!finalStreamedSegments.isEmpty()) {
                        finalSegments = new ArrayList<>(finalStreamedSegments);
                    } else if (!liveSegments.isEmpty()) {
                        finalSegments = new ArrayList<>(liveSegments);
                    }
                }

                callback.onProgress(100, "Transcription terminée !");
                callback.onComplete(new TranscriptionResult(finalSegments, reportFile));

            } catch (Exception e) {
                if (!isCancelled) {
                    callback.onError("Erreur : " + e.getMessage());
                }
            } finally {
                if (currentProcess != null) {
                    unregisterProcess(currentProcess);
                    killProcessTree(currentProcess);
                    currentProcess = null;
                }
                if (tempWav != null && tempWav.exists()) tempWav.delete();
                if (resultJson != null && resultJson.exists()) resultJson.delete();
                if (reportFile != null && reportFile.exists()) reportFile.delete();
            }
        }).start();
    }

    public static boolean hasAlphanumeric(String s) {
        if (s == null) return false;
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (Character.isLetterOrDigit(c)) return true;
        }
        return false;
    }

    public static boolean isPromptLeakOrHallucination(String text) {
        if (text == null || text.isBlank()) return true;
        String raw = text.trim();
        // Balises de sous-titrage / audio parasites de Whisper (ex: [Musique], (Music), [Rires], Dialogue anglais...)
        if (raw.matches("(?i)^[\\[\\(](?:musiques?|music|dialogue(?:\\s+anglais)?|english(?:\\s+dialogue)?|naturel|natural|applaudissements?|applause|rires?|laughter|bruits?|silence|cris?|chuchotements?)[\\]\\)]$")) {
            return true;
        }
        String clean = raw.toLowerCase();
        clean = clean.replaceAll("^[\\p{Punct}\\s]+|[\\p{Punct}\\s]+$", "");
        if (clean.equals("musique") || clean.equals("musiques") || clean.equals("music")
                || clean.equals("dialogue anglais") || clean.equals("english dialogue")
                || clean.equals("naturel") || clean.equals("natural")
                || clean.equals("applaudissements") || clean.equals("applause")
                || clean.equals("rires") || clean.equals("laughter")
                || clean.equals("silence") || clean.equals("bruit") || clean.equals("bruits")) {
            return true;
        }
        return clean.equals("transcription") || clean.equals("transcription fidele") || clean.equals("transcription fidèle")
                || clean.equals("transcription automatique") || clean.equals("transcription whisper") || clean.equals("transcription whisperx")
                || clean.equals("bande rythmo") || clean.equals("pour bande rythmo") || clean.equals("doublage")
                || clean.equals("sous-titres") || clean.equals("sous-titrage")
                || clean.equals("sous-titres realises") || clean.equals("sous-titres réalisés")
                || clean.equals("whisper") || clean.equals("whisperx")
                || clean.contains("amara.org") || clean.contains("amaraorg")
                || clean.contains("conserver impérativement") || clean.contains("bégaiements exacts")
                || clean.equals("transcription fidèle pour bande rythmo")
                || clean.equals("transcription fidele pour bande rythmo");
    }

    public static String cleanPromptLeakPrefix(String text) {
        if (text == null) return "";
        String s = text.replaceFirst("^(?i)(?:transcription(?:\\s+(?:fid[eèé]le|automatique|whisperx?))?|bande\\s+rythmo|doublage|sous-titres?(?:\\s+r[eé]alis[eé]s?.*)?)\\s*[:\\.\\-–—]?\\s*", "").trim();
        s = s.replaceFirst("^(?i)(?:pour\\s+bande\\s+rythmo(?:\\s+et\\s+doublage)?|et\\s+doublage|doublage)\\s*[:\\.\\-–—]?\\s*", "").trim();
        return s;
    }

    /**
     * Corrige les confusions acoustiques et hallucinations fréquentes de Whisper sur le français parlé/dialogué.
     * Exemples ciblés :
     * - "je te blague" / "j'te blague" -> "s'te plaît"
     * - "je t'en parie" / "j't'en parie" -> "je t'en prie" / "j't'en prie"
     */
    public static String correctSpokenFrenchMishearings(String text) {
        if (text == null || text.isBlank()) return text;
        String s = text;
        // 1. "je te blague" / "j'te blague" / "je te plaque" -> "s'te plaît" (ou "s'il te plaît")
        s = s.replaceAll("(?i)\\b(?:je\\s+te|j['’]?\\s*te|jte)\\s+blagues?\\b", "s'te plaît");
        s = s.replaceAll("(?i)\\b(?:je\\s+te|j['’]?\\s*te|jte)\\s+plaques?\\b", "s'te plaît");
        s = s.replaceAll("(?i)\\b(?:s['’]?\\s*te|ste)\\s+pla[iî]t\\b", "s'te plaît");
        s = s.replaceAll("(?i)\\b(?:s['’]?\\s*te|ste)\\s+pla[iî]s\\b", "s'te plaît");
        s = s.replaceAll("(?i)\\b(?:s['’]?\\s*il|sil)\\s+te\\s+pla[iî]s\\b", "s'il te plaît");

        // 2. "je t'en parie" / "j't'en parie" -> "je t'en prie" / "j't'en prie"
        s = s.replaceAll("(?i)\\b(?:j['’]?\\s*t['’]?|jt['’]?)\\s*en\\s+parie?s?\\b", "j't'en prie");
        s = s.replaceAll("(?i)\\bje\\s+t['’]?\\s*en\\s+parie?s?\\b", "je t'en prie");
        s = s.replaceAll("(?i)\\b(?:jt|j['’]t)['’]?\\s*en\\s+pri[eèé]s?\\b", "j't'en prie");
        s = s.replaceAll("(?i)\\bjten\\s+prie\\b", "j't'en prie");
        s = s.replaceAll("(?i)\\bje\\s+t['’]?\\s*en\\s+paris?\\b", "je t'en prie");
        s = s.replaceAll("(?i)\\b(?:j['’]?\\s*t['’]?|jt['’]?)\\s*en\\s+paris?\\b", "j't'en prie");
        s = s.replaceAll("(?i)\\bje\\s+vous\\s+en\\s+parie?s?\\b", "je vous en prie");
        s = s.replaceAll("(?i)\\bvous\\s+en\\s+parie?s?\\b", "vous en prie");

        // 3. Expressions orales courantes et homophonies Whisper
        s = s.replaceAll("(?i)\\bc['’]\\s*est\\s+en\\s+f[eê]te\\b", "c'est en fait");
        s = s.replaceAll("(?i)(^|[,;:\\s])en\\s+f[eê]te([,;:\\s.!?]|$)", "$1en fait$2");
        s = s.replaceAll("(?i)(^|[,;:\\s])aux?\\s+f[eê]tes([,;:\\s.!?]|$)", "$1au fait$2");
        s = s.replaceAll("(?i)\\bt['’]\\s*inqui[eèé]te?s?\\s+pas\\b", "t'inquiète pas");
        s = s.replaceAll("(?i)\\bt['’]\\s*inqui[eèé]te?s?\\b(?=[\\s,.;!?]|$)", "t'inquiète");
        s = s.replaceAll("(?i)\\b(?:ch[eéè]s?|j['’]?sais)\\s+pas\\b", "j'sais pas");
        s = s.replaceAll("(?i)\\bqu['’]\\s*est[- ]ce\\s+t['’]\\s*as\\b", "qu'est-ce que t'as");
        s = s.replaceAll("(?i)\\bqu['’]\\s*est[- ]ce\\s+tu\\s+fais\\b", "qu'est-ce que tu fais");
        s = s.replaceAll("(?i)\\b(?:y['’]?\\s*a|il\\s+y\\s+a)\\s+pas\\s+d['’]\\s*quoi\\b", "y a pas de quoi");
        s = s.replaceAll("(?i)\\bvas?\\s*[- ]\\s*y\\b", "vas-y");
        s = s.replaceAll("(?i)\\btout\\s+a\\s+l['’]\\s*heure\\b", "tout à l'heure");
        s = s.replaceAll("(?i)\\btout\\s+a\\s+fait\\b", "tout à fait");
        s = s.replaceAll("(?i)\\ba\\s+peu\\s+pr[eèé]s?\\b", "à peu près");
        s = s.replaceAll("(?i)\\ba\\s+tous\\s+les\\s+coups\\b", "à tous les coups");
        s = s.replaceAll("(?i)\\bd['’]\\s*t['’]\\s*façon\\b", "de toute façon");
        s = s.replaceAll("(?i)\\bd['’]\\s*façon\\b", "de toute façon");
        s = s.replaceAll("(?i)\\baide[- ]toi\\s+(?:arr[eê]te\\s+)?de\\s+te\\s+foutre\\b", "arrête de te foutre");
        s = s.replaceAll("(?i)\\bfoutre\\s+de\\s+gueule\\b", "foutre de ma gueule");
        s = s.replaceAll("(?i)\\bd[îi]le[- ]moi\\b", "dis-le-moi");

        // 4. Normalisation des indications d'émotions / bruits de bouche (BO = bouche ouverte, BF = bouche fermée)
        s = s.replaceAll("(?i)[\\[\\(]\\s*(?:rires?|soupirs?|hal[eè]tements?|essoufflements?|respirations?|souffles?|cris?|hurlements?|pleurs?|sanglots?|toux|raclements?|b[aâ]illements?|g[eé]missements?|laughs?|laughter|sighs?|gasps?|panting|breathing|breath|coughs?|crying|sobs?|screams?|groans?|yawns?|bruit\\s+bouche\\s+ouverte|bo)\\s*[\\]\\)]", "(BO)");
        s = s.replaceAll("(?i)[\\[\\(]\\s*(?:hum+|hmm+|mm+h*|grognements?|reniflements?|fredonnements?|sniffs?|grunts?|humming|mumbles?|bruit\\s+bouche\\s+ferm[eé]e|bf)\\s*[\\]\\)]", "(BF)");
        s = s.replaceAll("(?i)\\(bo\\)", "(BO)");
        s = s.replaceAll("(?i)\\(bf\\)", "(BF)");

        // 5. Élimination des boucles d'hallucination de répétitions (ex: "aller aller aller...")
        s = cleanRepetitiveWordLoops(s);

        return s;
    }

    /**
     * Supprime UNIQUEMENT les boucles d'hallucinations dégénérées d'un mot répété >= 5 fois (ex: "aller aller aller aller aller...")
     * tout en préservant intégralement les bégaiements et répétitions naturelles ("comme comme je l'entends", "je je je sais", "non non non non").
     */
    public static String cleanRepetitiveWordLoops(String text) {
        if (text == null || text.isBlank()) return text;
        String s = text;
        // 1. Mots uniques répétés >= 5 fois avec ponctuation ou espaces (boucle dégénérée)
        Pattern wordLoopPat = Pattern.compile("(?i)\\b(\\p{L}{2,})\\b(?:[\\s,.!?;:…—–-]+(?i)\\1\\b){4,}");
        Matcher m = wordLoopPat.matcher(s);
        StringBuilder sb = new StringBuilder();
        while (m.find()) {
            String word = m.group(1);
            String matched = m.group(0);
            Matcher countM = Pattern.compile("(?i)\\b" + Pattern.quote(word) + "\\b").matcher(matched);
            int count = 0;
            while (countM.find()) count++;
            if (count >= 7) {
                m.appendReplacement(sb, Matcher.quoteReplacement(word));
            } else {
                m.appendReplacement(sb, Matcher.quoteReplacement(word + " " + word + " " + word));
            }
        }
        m.appendTail(sb);
        s = sb.toString();

        // 2. Syntagmes/phrases courtes répétées >= 5 fois en boucle d'hallucination
        Pattern phraseLoopPat = Pattern.compile("(?i)\\b(\\p{L}{2,}(?:[\\s,.!?;:…—–-]+\\p{L}+){1,4})\\b(?:[\\s,.!?;:…—–-]+(?i)\\1\\b){4,}");
        s = phraseLoopPat.matcher(s).replaceAll("$1");
        return s.trim();
    }

    public static TranscriptionSegment parseSingleSegment(String jsonStr) {
        try {
            Matcher idM = Pattern.compile("\"id\"\\s*:\\s*(\\d+)").matcher(jsonStr);
            Matcher spkM = Pattern.compile("\"speaker\"\\s*:\\s*\"([^\"]+)\"").matcher(jsonStr);
            Matcher startM = Pattern.compile("\"start\"\\s*:\\s*([0-9.]+)").matcher(jsonStr);
            Matcher endM = Pattern.compile("\"end\"\\s*:\\s*([0-9.]+)").matcher(jsonStr);
            Matcher textM = Pattern.compile("\"text\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);

            int id = idM.find() ? Integer.parseInt(idM.group(1)) : 1;
            String spk = spkM.find() ? spkM.group(1) : "SPEAKER_00";
            double start = startM.find() ? Double.parseDouble(startM.group(1)) : 0.0;
            double end = endM.find() ? Double.parseDouble(endM.group(1)) : 0.0;
            String text = textM.find() ? unescape(textM.group(1)).trim() : "";
            text = cleanPromptLeakPrefix(text);
            text = correctSpokenFrenchMishearings(text);
            text = text.replaceAll("(^|\\s)['’](\\w+)", "$1$2").trim();

            if (!hasAlphanumeric(text) || isPromptLeakOrHallucination(text)) {
                return null;
            }

            TranscriptionSegment seg = new TranscriptionSegment(id, spk, start, end, text);

            // Extraction des métadonnées d'adaptation doublage, diarisation, émotions et contrôle qualité
            Matcher srcTextM = Pattern.compile("\"source_text\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (srcTextM.find()) {
                seg.sourceText = unescape(srcTextM.group(1)).trim();
            }
            Matcher charLblM = Pattern.compile("\"character_label\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (charLblM.find()) {
                seg.characterLabel = unescape(charLblM.group(1)).trim();
            }
            Matcher spkConfM = Pattern.compile("\"speaker_confidence\"\\s*:\\s*([0-9.]+)").matcher(jsonStr);
            if (spkConfM.find()) {
                seg.speakerConfidence = Double.parseDouble(spkConfM.group(1));
            }
            Matcher emoM = Pattern.compile("\"emotion\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (emoM.find()) {
                seg.emotion = unescape(emoM.group(1)).trim();
            }
            Matcher regM = Pattern.compile("\"register\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (regM.find()) {
                seg.register = unescape(regM.group(1)).trim();
            }
            Matcher sylM = Pattern.compile("\"syllables\"\\s*:\\s*(\\d+)").matcher(jsonStr);
            if (sylM.find()) {
                seg.syllables = Integer.parseInt(sylM.group(1));
            }
            Matcher srcSylM = Pattern.compile("\"source_syllables\"\\s*:\\s*(\\d+)").matcher(jsonStr);
            if (srcSylM.find()) {
                seg.sourceSyllables = Integer.parseInt(srcSylM.group(1));
            }
            Matcher estDurM = Pattern.compile("\"estimated_duration\"\\s*:\\s*([0-9.]+)").matcher(jsonStr);
            if (estDurM.find()) {
                seg.estimatedDuration = Double.parseDouble(estDurM.group(1));
            }
            Matcher selVerM = Pattern.compile("\"selected_version\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (selVerM.find()) {
                seg.selectedVersion = normalizeVersionKey(unescape(selVerM.group(1)).trim());
            }
            Matcher vFidM = Pattern.compile("\"version_fidele\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (vFidM.find()) {
                seg.versionFidele = unescape(vFidM.group(1)).trim();
            }
            Matcher vDoubM = Pattern.compile("\"version_doublage\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (vDoubM.find()) {
                seg.versionDoublage = unescape(vDoubM.group(1)).trim();
            }
            Matcher vSyncM = Pattern.compile("\"version_synchro\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (vSyncM.find()) {
                seg.versionSynchro = unescape(vSyncM.group(1)).trim();
            }
            Matcher vCourtM = Pattern.compile("\"version_courte\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(jsonStr);
            if (vCourtM.find()) {
                seg.versionCourte = unescape(vCourtM.group(1)).trim();
            }
            Matcher qScoreM = Pattern.compile("\"quality_score\"\\s*:\\s*([0-9.]+)").matcher(jsonStr);
            if (qScoreM.find()) {
                seg.qualityScore = Double.parseDouble(qScoreM.group(1));
            }
            Matcher qPassM = Pattern.compile("\"quality_passed\"\\s*:\\s*(true|false)").matcher(jsonStr);
            if (qPassM.find()) {
                seg.qualityPassed = Boolean.parseBoolean(qPassM.group(1));
            }

            // Extraction des mots unitaires (word timestamps)
            int wordsIdx = jsonStr.indexOf("\"words\"");
            if (wordsIdx != -1) {
                int arrStart = jsonStr.indexOf('[', wordsIdx);
                if (arrStart != -1) {
                    int arrEnd = findJsonArrayEnd(jsonStr, arrStart);
                    if (arrEnd != -1) {
                        String wordsArrayStr = jsonStr.substring(arrStart, arrEnd + 1);
                        Matcher objM = Pattern.compile("\\{([^}]+)\\}").matcher(wordsArrayStr);
                        while (objM.find()) {
                            String objBody = objM.group(1);
                            Matcher wM = Pattern.compile("\"word\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(objBody);
                            Matcher startM2 = Pattern.compile("\"start\"\\s*:\\s*([0-9.]+)").matcher(objBody);
                            Matcher endM2 = Pattern.compile("\"end\"\\s*:\\s*([0-9.]+)").matcher(objBody);
                            if (wM.find() && startM2.find() && endM2.find()) {
                                String wStr = unescape(wM.group(1)).trim();
                                if (hasAlphanumeric(wStr)) {
                                    double wStart = Double.parseDouble(startM2.group(1));
                                    double wEnd = Double.parseDouble(endM2.group(1));
                                    seg.words.add(new WordTiming(wStr, wStart, wEnd));
                                }
                            }
                        }
                    }
                }
            }

            // Nettoyage des éventuels mots parasites résiduels en tête (fuites de prompt ou "transcription")
            while (!seg.words.isEmpty()) {
                String fw = seg.words.get(0).word.replaceAll("^[\\p{Punct}\\s]+|[\\p{Punct}\\s]+$", "").toLowerCase();
                if (fw.equals("transcription") || isPromptLeakOrHallucination(fw)) {
                    seg.words.remove(0);
                } else {
                    break;
                }
            }

            // Si la liste des mots est vide, découper automatiquement le texte pour garantir la présence des mots
            if (seg.words.isEmpty() && hasAlphanumeric(text)) {
                String[] tokens = text.split("\\s+");
                double dur = Math.max(0.1, end - start);
                double step = dur / Math.max(1, tokens.length);
                for (int i = 0; i < tokens.length; i++) {
                    String tok = tokens[i].trim();
                    if (hasAlphanumeric(tok)) {
                        double wStart = Math.round((start + i * step) * 100.0) / 100.0;
                        double wEnd = Math.round((start + (i + 1) * step) * 100.0) / 100.0;
                        seg.words.add(new WordTiming(tok, wStart, wEnd));
                    }
                }
            }

            if (!seg.words.isEmpty()) {
                double firstWordStart = seg.words.get(0).start;
                seg.startSeconds = snapTenth((start > 0.0) ? start : firstWordStart);
                seg.words.get(0).start = seg.startSeconds;
                double lastWordEnd = seg.words.get(seg.words.size() - 1).end;
                double rawEnd = (end > seg.startSeconds) ? end : Math.max(seg.startSeconds + MIN_PHRASE_DUR_SEC, lastWordEnd);
                seg.endSeconds = Math.max(snapTenth(seg.startSeconds + MIN_PHRASE_DUR_SEC), snapTenth(rawEnd));
                seg.words.get(seg.words.size() - 1).end = Math.min(lastWordEnd, seg.endSeconds);
            } else {
                seg.startSeconds = snapTenth(Math.max(0.0, seg.startSeconds));
                seg.endSeconds = Math.max(snapTenth(seg.startSeconds + MIN_PHRASE_DUR_SEC), snapTenth(seg.endSeconds));
            }

            // Extraction des séparateurs rythmiques internes (INNER)
            int sepsIdx = jsonStr.indexOf("\"separators\"");
            if (sepsIdx != -1) {
                int arrStart = jsonStr.indexOf('[', sepsIdx);
                if (arrStart != -1) {
                    int arrEnd = findJsonArrayEnd(jsonStr, arrStart);
                    if (arrEnd != -1) {
                        String sepsArrayStr = jsonStr.substring(arrStart, arrEnd + 1);
                        Matcher objM = Pattern.compile("\\{([^}]+)\\}").matcher(sepsArrayStr);
                        while (objM.find()) {
                            String objBody = objM.group(1);
                            Matcher tM = Pattern.compile("\"time\"\\s*:\\s*([0-9.]+)").matcher(objBody);
                            Matcher sM = Pattern.compile("\"split_index\"\\s*:\\s*(\\d+)").matcher(objBody);
                            if (tM.find() && sM.find()) {
                                double sTime = snapTenth(Double.parseDouble(tM.group(1)));
                                int sIdx = Integer.parseInt(sM.group(1));
                                seg.separators.add(new RhythmicSeparator(sTime, sIdx));
                            }
                        }
                    }
                }
            }

            return seg;
        } catch (Exception e) {
            return null;
        }
    }

    /**
     * Parseur JSON robuste avec gestion de la profondeur d'accolades (supporte les sous-objets words).
     */
    private List<TranscriptionSegment> parseResultJson(String json, List<TranscriptionSegment> fallback) {
        List<TranscriptionSegment> list = new ArrayList<>();
        try {
            int segIndex = json.indexOf("\"segments\"");
            if (segIndex != -1) {
                int depth = 0;
                int objStart = -1;
                boolean inString = false;
                for (int i = segIndex; i < json.length(); i++) {
                    char c = json.charAt(i);
                    if (c == '"' && (i == 0 || json.charAt(i - 1) != '\\')) {
                        inString = !inString;
                    }
                    if (!inString) {
                        if (c == '{') {
                            depth++;
                            if (depth == 1) {
                                objStart = i;
                            }
                        } else if (c == '}') {
                            if (depth == 1 && objStart != -1) {
                                String objStr = json.substring(objStart, i + 1);
                                TranscriptionSegment s = parseSingleSegment(objStr);
                                if (s != null && hasAlphanumeric(s.text)) {
                                    s.id = list.size() + 1;
                                    list.add(s);
                                }
                                objStart = -1;
                            }
                            depth--;
                        }
                    }
                }
            }
        } catch (Exception e) {
            e.printStackTrace();
        }

        List<TranscriptionSegment> result = (list.isEmpty() && fallback != null && !fallback.isEmpty())
                ? new ArrayList<>(fallback)
                : list;
        return sanitizeAndMergeCompoundWords(result);
    }

    private static final Set<String> DANGLING_PROCLITICS_FR = new HashSet<>(Arrays.asList(
            "de", "du", "des", "à", "au", "aux", "en", "dans", "sur", "sous", "chez", "vers",
            "pour", "par", "avec", "sans", "entre", "contre",
            "le", "la", "les", "un", "une", "ce", "cet", "cette", "ces",
            "mon", "ton", "son", "ma", "ta", "sa", "mes", "tes", "ses", "notre", "votre", "leur",
            "je", "tu", "il", "ils", "on", "me", "te", "se", "ne", "que", "qu", "qui"
    ));

    private static final Set<String> TURN_RESPONSE_STARTERS_FR = new HashSet<>(Arrays.asList(
            "ouais", "oui", "non", "nan", "mouais", "d'accord", "daccord", "ok", "okay",
            "carrément", "exactement", "absolument", "grave", "bof",
            "euh", "euuh", "euhh", "euuuh", "hum", "mmh", "mh", "hm", "bah", "ben"
    ));

    /**
     * Garantit que les mots composés français (ex: "aujourd'hui"), contractions avec élision,
     * et compléments de prépositions ("... au royaume de" + "heart ouais" -> "... au royaume de Heart" + "Ouais")
     * ne sont jamais scindés entre plusieurs segments ou locuteurs distincts.
     */
    public static List<TranscriptionSegment> sanitizeAndMergeCompoundWords(List<TranscriptionSegment> segments) {
        if (segments == null || segments.isEmpty()) return segments != null ? segments : new ArrayList<>();
        List<TranscriptionSegment> merged = new ArrayList<>();
        for (TranscriptionSegment seg : segments) {
            if (seg == null || seg.text == null || !hasAlphanumeric(seg.text)) continue;
            seg.text = correctSpokenFrenchMishearings(seg.text);
            seg.text = seg.text.replaceAll("(^|\\s)['’](\\w+)", "$1$2").trim();

            if (!merged.isEmpty()) {
                TranscriptionSegment prev = merged.get(merged.size() - 1);
                String prevNorm = prev.text.toLowerCase().replaceAll("[^a-z0-9]", "");
                String currNorm = seg.text.toLowerCase().replaceAll("[^a-z0-9]", "");
                String prevRaw = prev.text.trim();
                String currRaw = seg.text.trim();

                boolean isAujourdHui = prevNorm.endsWith("aujourd") && (currNorm.startsWith("hui") || currNorm.equals("hui"));
                boolean isElision = prevRaw.matches(".*\\b([cCdDjJlLmMntTsqQ]|qu|Qu)['’]$");
                boolean isClitic = TextManager.isFrenchClitic(prevRaw);

                if (isAujourdHui || isElision || isClitic) {
                    if (isAujourdHui) {
                        String punct = currRaw.replaceAll("^['’a-zA-Z0-9à-ÿÀ-Ý]+", "");
                        prev.text = prevRaw.replaceAll("(?i)['’]?\\baujourd\\b", "aujourd'hui") + punct;
                    } else if (isElision) {
                        prev.text = prevRaw + currRaw.replaceAll("^['’]+", "");
                    } else {
                        prev.text = prevRaw + " " + currRaw;
                    }
                    prev.endSeconds = Math.max(prev.endSeconds, seg.endSeconds);
                    if (seg.words != null && !seg.words.isEmpty()) {
                        if (prev.words == null) prev.words = new ArrayList<>();
                        prev.words.addAll(seg.words);
                    }
                    continue;
                }

                // Réparation du vol de complément après une préposition/article en fin de segment
                // Ex: Perso 1: "Tu t'es amusé au royaume de" + Perso 2: "Heart ouais" ->
                //     Perso 1: "Tu t'es amusé au royaume de Heart" + Perso 2: "Ouais"
                String prevNoPunct = prevRaw.replaceAll("[.,!?;:…]+$", "").trim();
                String[] prevToks = prevNoPunct.split("\\s+");
                String lastPrevTok = prevToks.length > 0
                        ? prevToks[prevToks.length - 1].toLowerCase(Locale.ROOT).replaceAll("[^a-zà-ÿ0-9']", "")
                        : "";
                double gap = seg.startSeconds - prev.endSeconds;
                if (DANGLING_PROCLITICS_FR.contains(lastPrevTok) && gap <= 1.5) {
                    String[] currToks = currRaw.split("\\s+");
                    if (currToks.length >= 2) {
                        String firstCurrClean = currToks[0].toLowerCase(Locale.ROOT).replaceAll("[^a-zà-ÿ0-9']", "");
                        String secondCurrClean = currToks[1].toLowerCase(Locale.ROOT).replaceAll("[^a-zà-ÿ0-9']", "");
                        if (!TURN_RESPONSE_STARTERS_FR.contains(firstCurrClean) && TURN_RESPONSE_STARTERS_FR.contains(secondCurrClean)) {
                            String stolenWord = currToks[0].replaceAll("[,;:]+$", "");
                            prev.text = prevNoPunct + " " + stolenWord;
                            prev.syllables = estimateFrenchSyllables(prev.text);
                            prev.versionFidele = prev.text;
                            prev.versionDoublage = prev.text;
                            prev.versionSynchro = prev.text;
                            prev.versionCourte = prev.text;

                            StringBuilder remSb = new StringBuilder();
                            for (int k = 1; k < currToks.length; k++) {
                                if (remSb.length() > 0) remSb.append(" ");
                                remSb.append(currToks[k]);
                            }
                            String remText = remSb.toString().trim();
                            if (!remText.isEmpty() && Character.isLowerCase(remText.charAt(0))) {
                                remText = Character.toUpperCase(remText.charAt(0)) + remText.substring(1);
                            }
                            seg.text = remText;
                            seg.syllables = estimateFrenchSyllables(seg.text);
                            seg.versionFidele = seg.text;
                            seg.versionDoublage = seg.text;
                            seg.versionSynchro = seg.text;
                            seg.versionCourte = seg.text;

                            if (seg.words != null && seg.words.size() >= 2) {
                                WordTiming w0 = seg.words.remove(0);
                                if (prev.words == null) prev.words = new ArrayList<>();
                                prev.words.add(w0);
                                prev.endSeconds = snapTenth(Math.max(prev.startSeconds + MIN_PHRASE_DUR_SEC, w0.end));
                                seg.startSeconds = snapTenth(Math.max(prev.endSeconds + MIN_PHRASE_GAP_SEC, seg.words.get(0).start));
                                seg.endSeconds = Math.max(snapTenth(seg.startSeconds + MIN_PHRASE_DUR_SEC), seg.endSeconds);
                            } else {
                                double transferDur = Math.min(0.4, Math.max(0.2, seg.getDuration() * 0.35));
                                prev.endSeconds = snapTenth(prev.endSeconds + transferDur);
                                seg.startSeconds = snapTenth(Math.max(prev.endSeconds + MIN_PHRASE_GAP_SEC, seg.startSeconds + transferDur));
                                seg.endSeconds = Math.max(snapTenth(seg.startSeconds + MIN_PHRASE_DUR_SEC), seg.endSeconds);
                            }
                        }
                    } else if (currToks.length == 1) {
                        String onlyCurrClean = currToks[0].toLowerCase(Locale.ROOT).replaceAll("[^a-zà-ÿ0-9']", "");
                        if (!TURN_RESPONSE_STARTERS_FR.contains(onlyCurrClean)) {
                            prev.text = prevNoPunct + " " + currRaw;
                            prev.syllables = estimateFrenchSyllables(prev.text);
                            prev.endSeconds = Math.max(prev.endSeconds, seg.endSeconds);
                            if (seg.words != null && !seg.words.isEmpty()) {
                                if (prev.words == null) prev.words = new ArrayList<>();
                                prev.words.addAll(seg.words);
                            }
                            continue;
                        }
                    }
                }
            }
            merged.add(seg);
        }
        for (int i = 0; i < merged.size(); i++) {
            merged.get(i).id = i + 1;
        }
        return merged;
    }

    private static int findJsonArrayEnd(String json, int startBracketIdx) {
        if (json == null || startBracketIdx < 0 || startBracketIdx >= json.length()) return -1;
        int depth = 0;
        boolean inString = false;
        boolean escape = false;
        for (int i = startBracketIdx; i < json.length(); i++) {
            char c = json.charAt(i);
            if (inString) {
                if (escape) {
                    escape = false;
                } else if (c == '\\') {
                    escape = true;
                } else if (c == '"') {
                    inString = false;
                }
            } else {
                if (c == '"') {
                    inString = true;
                } else if (c == '[') {
                    depth++;
                } else if (c == ']') {
                    depth--;
                    if (depth == 0) {
                        return i;
                    }
                }
            }
        }
        return -1;
    }

    private static String unescape(String s) {
        if (s == null) return "";
        return s.replace("\\\\", "\u0000").replace("\\\"", "\"").replace("\\n", "\n").replace("\u0000", "\\");
    }

    private static String escapeJson(String s) {
        if (s == null) return "";
        return s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n").replace("\r", "");
    }

    public static String normalizeVersionKey(String versionKey) {
        if (versionKey == null) return "synchro";
        String low = versionKey.toLowerCase(Locale.ROOT).trim();
        if (low.contains("fidele") || low.contains("fidèle") || low.equals("v1")) return "fidele";
        if (low.contains("doublage") || low.equals("v2")) return "doublage";
        if (low.contains("courte") || low.equals("v4")) return "courte";
        return "synchro";
    }

    /**
     * Estime le nombre de syllabes phonétiques prononcées à l'oral en français (hors balises BO/BF).
     */
    public static int estimateFrenchSyllables(String text) {
        if (text == null || text.isBlank()) return 0;
        String cleaned = text.replaceAll("(?i)\\((?:BO|BF|Rire|Soupir|Cri|Toux|Silence)\\)|\\[[^\\]]*\\]", " ").trim();
        if (cleaned.isEmpty()) return 0;
        Matcher wordM = Pattern.compile("[\\p{L}]+(?:'[\\p{L}]+)?|\\d+").matcher(cleaned);
        Pattern vowelGroups = Pattern.compile(
                "(?i)(?:eau|oient|aient|eoi|oui|oue|iai|ieu|iou|oeu|œu|ai|ei|au|eu|ou|oi|ui|oe|œ|ae|æ|ay|ey|oy|uy|[aàâäeéèêëiîïoôöuùûüyÿ])"
        );
        int total = 0;
        boolean anyWord = false;
        while (wordM.find()) {
            anyWord = true;
            String w = wordM.group().toLowerCase(Locale.ROOT);
            if (w.matches("\\d+")) {
                total += Math.max(1, (w.length() + 1) / 2);
                continue;
            }
            if (w.contains("'")) {
                String[] parts = w.split("'");
                if (parts.length >= 2 && parts[0].length() <= 2) {
                    w = parts[parts.length - 1];
                }
            }
            if (w.length() > 3) {
                if (w.endsWith("aient") || w.endsWith("oient")) {
                    w = w.substring(0, w.length() - 5) + "ai";
                } else if (w.endsWith("ent") && !w.endsWith("ment") && !w.endsWith("cent") && !w.endsWith("vent") && !w.endsWith("dent") && !w.endsWith("lent")) {
                    w = w.substring(0, w.length() - 3);
                } else if (w.endsWith("es")) {
                    w = w.substring(0, w.length() - 2);
                } else if (w.endsWith("e") && !w.endsWith("ée") && !w.endsWith("ie") && !w.endsWith("ue")) {
                    w = w.substring(0, w.length() - 1);
                }
            }
            if (w.length() >= 6 && w.contains("ement")) {
                w = w.replace("ement", "ment");
            }
            Matcher vm = vowelGroups.matcher(w);
            int wSyl = 0;
            while (vm.find()) wSyl++;
            total += Math.max(1, wSyl);
        }
        return anyWord ? Math.max(1, total) : 0;
    }

    /**
     * Enregistre dans whisperx_engine/adaptation_memory.json une correction ou un choix de version
     * effectué par l'utilisateur afin que le système apprenne ses préférences de doublage (Section 11).
     */
    public static synchronized void recordUserAdaptationPreference(
            String sourceText,
            String previousFrText,
            String correctedFrText,
            String selectedVersion
    ) {
        if (correctedFrText == null || correctedFrText.isBlank()) return;
        try {
            File memFile = new File("whisperx_engine/adaptation_memory.json");
            String normVer = normalizeVersionKey(selectedVersion);
            String srcKey = (sourceText != null)
                    ? sourceText.replaceAll("(?i)\\((?:BO|BF)\\)", "").toLowerCase(Locale.ROOT).replaceAll("\\s+", " ").trim()
                    : "";

            // Appel léger au module Python d'apprentissage si disponible, sinon sauvegarde JSON directe
            Map<String, String> learned = new LinkedHashMap<>();
            if (memFile.exists()) {
                String existing = Files.readString(memFile.toPath(), StandardCharsets.UTF_8);
                int ltIdx = existing.indexOf("\"learned_translations\"");
                if (ltIdx != -1) {
                    int bStart = existing.indexOf('{', ltIdx);
                    int bEnd = existing.indexOf('}', bStart);
                    if (bStart != -1 && bEnd != -1) {
                        String body = existing.substring(bStart + 1, bEnd);
                        Matcher kvM = Pattern.compile("\"((?:\\\\\"|[^\"])*)\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"").matcher(body);
                        while (kvM.find()) {
                            learned.put(unescape(kvM.group(1)), unescape(kvM.group(2)));
                        }
                    }
                }
            }
            if (!srcKey.isEmpty()) {
                learned.put(srcKey, correctedFrText.trim());
            }

            StringBuilder sb = new StringBuilder();
            sb.append("{\n");
            sb.append("  \"version\": 1,\n");
            sb.append("  \"last_selected_version\": \"").append(escapeJson(normVer)).append("\",\n");
            sb.append("  \"learned_translations\": {\n");
            int idx = 0;
            for (Map.Entry<String, String> entry : learned.entrySet()) {
                sb.append("    \"").append(escapeJson(entry.getKey())).append("\": \"")
                  .append(escapeJson(entry.getValue())).append("\"");
                if (++idx < learned.size()) sb.append(",");
                sb.append("\n");
            }
            sb.append("  }\n");
            sb.append("}\n");

            if (memFile.getParentFile() != null) {
                memFile.getParentFile().mkdirs();
            }
            Files.writeString(memFile.toPath(), sb.toString(), StandardCharsets.UTF_8);
        } catch (Exception ignored) {}
    }

    private synchronized void registerProcess(Process p) {
        ACTIVE_PROCESSES.add(p);
    }

    private synchronized void unregisterProcess(Process p) {
        ACTIVE_PROCESSES.remove(p);
    }
}
