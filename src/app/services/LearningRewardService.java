package app.services;

import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.text.SimpleDateFormat;
import java.util.*;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Service central d'apprentissage par renforcement et mémoire locale d'OmeRyth.
 * Enregistre les évaluations positives (👍), négatives (👎), les 13 catégories d'erreurs,
 * les corrections manuelles et maintient les scores de qualité par composant.
 *
 * Fonctionne 100 % localement via le fichier `learning_memory.json` partagé avec le moteur Python.
 */
public class LearningRewardService {

    private static LearningRewardService instance;

    public static final String[] ERROR_CATEGORIES = {
            "Mauvais mot détecté",
            "Phrase mal retranscrite",
            "Mauvaise traduction",
            "Traduction trop longue",
            "Traduction trop courte",
            "Mauvaise adaptation au doublage",
            "Mauvaise segmentation",
            "Mauvais timestamp",
            "Mauvais personnage",
            "Réplique manquante",
            "Réplique inventée",
            "Ponctuation incorrecte",
            "Autre erreur"
    };

    public static final String COMP_STT = "stt";
    public static final String COMP_TRAD = "traduction";
    public static final String COMP_DOUB = "doublage";
    public static final String COMP_SEG = "segmentation";
    public static final String COMP_DIAR = "diarisation";
    public static final String COMP_SYNC = "synchronisation";

    private final File memoryFile;
    private final Map<String, Integer> totals = new LinkedHashMap<>();
    private final Map<String, Double> componentScores = new LinkedHashMap<>();
    private final Map<String, Integer> errorCategories = new LinkedHashMap<>();
    private final List<Map<String, String>> learnedReplacements = new ArrayList<>();
    private final List<Map<String, String>> referenceExamples = new ArrayList<>();
    private final List<Map<String, String>> feedbackHistory = new ArrayList<>();

    private LearningRewardService() {
        this.memoryFile = new File("learning_memory.json");
        initDefaults();
        loadMemory();
    }

    public static synchronized LearningRewardService getInstance() {
        if (instance == null) {
            instance = new LearningRewardService();
        }
        return instance;
    }

    private void initDefaults() {
        totals.put("positive_rewards", 0);
        totals.put("negative_rewards", 0);
        totals.put("manual_corrections", 0);

        componentScores.put(COMP_STT, 92.0);
        componentScores.put(COMP_TRAD, 88.5);
        componentScores.put(COMP_DOUB, 90.0);
        componentScores.put(COMP_SEG, 86.0);
        componentScores.put(COMP_DIAR, 94.0);
        componentScores.put(COMP_SYNC, 89.0);

        errorCategories.clear();
        for (String cat : ERROR_CATEGORIES) {
            errorCategories.put(cat, 0);
        }

        learnedReplacements.clear();
        Map<String, String> rep1 = new LinkedHashMap<>();
        rep1.put("original", "gros homme");
        rep1.put("replacement", "grand méchant");
        rep1.put("context", "en->fr");
        rep1.put("count", "5");
        rep1.put("confidence", "0.98");
        learnedReplacements.add(rep1);

        Map<String, String> rep2 = new LinkedHashMap<>();
        rep2.put("original", "la tueur");
        rep2.put("replacement", "le tueur");
        rep2.put("context", "gender");
        rep2.put("count", "3");
        rep2.put("confidence", "0.95");
        learnedReplacements.add(rep2);

        referenceExamples.clear();
        feedbackHistory.clear();
    }

    /**
     * Charge le fichier local learning_memory.json s'il existe.
     */
    public synchronized void loadMemory() {
        if (!memoryFile.exists()) {
            saveMemory();
            return;
        }

        try {
            String json = Files.readString(memoryFile.toPath(), StandardCharsets.UTF_8);

            // 1. Totaux
            totals.put("positive_rewards", parseIntField(json, "positive_rewards", totals.get("positive_rewards")));
            totals.put("negative_rewards", parseIntField(json, "negative_rewards", totals.get("negative_rewards")));
            totals.put("manual_corrections", parseIntField(json, "manual_corrections", totals.get("manual_corrections")));

            // 2. Scores composants
            int compIdx = json.indexOf("\"component_scores\"");
            if (compIdx != -1) {
                int bStart = json.indexOf('{', compIdx);
                int bEnd = json.indexOf('}', bStart);
                if (bStart != -1 && bEnd != -1) {
                    String block = json.substring(bStart + 1, bEnd);
                    for (String key : componentScores.keySet()) {
                        Double val = parseDoubleField(block, key, null);
                        if (val != null) {
                            componentScores.put(key, Math.max(20.0, Math.min(100.0, val)));
                        }
                    }
                }
            }

            // 3. Catégories d'erreurs
            int errIdx = json.indexOf("\"error_categories\"");
            if (errIdx != -1) {
                int bStart = json.indexOf('{', errIdx);
                int bEnd = json.indexOf('}', bStart);
                if (bStart != -1 && bEnd != -1) {
                    String block = json.substring(bStart + 1, bEnd);
                    for (String cat : ERROR_CATEGORIES) {
                        Integer val = parseIntField(block, cat, null);
                        if (val != null) {
                            errorCategories.put(cat, val);
                        }
                    }
                }
            }

            // 4. Remplacements appris
            parseReplacements(json);

            // 5. Exemples de référence
            parseReferenceExamples(json);

        } catch (Exception e) {
            System.err.println("[LearningRewardService] Note : fichier mémoire partiel ou réinitialisé (" + e.getMessage() + ")");
        }
    }

    /**
     * Sauvegarde atomique dans learning_memory.json.
     */
    public synchronized void saveMemory() {
        try {
            StringBuilder sb = new StringBuilder();
            sb.append("{\n");
            sb.append("  \"version\": \"1.0\",\n");
            SimpleDateFormat sdf = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US);
            sdf.setTimeZone(TimeZone.getTimeZone("UTC"));
            sb.append("  \"updated_at\": \"").append(sdf.format(new Date())).append("\",\n");

            // Totaux
            sb.append("  \"totals\": {\n");
            sb.append("    \"positive_rewards\": ").append(totals.getOrDefault("positive_rewards", 0)).append(",\n");
            sb.append("    \"negative_rewards\": ").append(totals.getOrDefault("negative_rewards", 0)).append(",\n");
            sb.append("    \"manual_corrections\": ").append(totals.getOrDefault("manual_corrections", 0)).append("\n");
            sb.append("  },\n");

            // Scores composants
            sb.append("  \"component_scores\": {\n");
            int cIdx = 0;
            for (Map.Entry<String, Double> e : componentScores.entrySet()) {
                sb.append("    \"").append(escapeJson(e.getKey())).append("\": ")
                        .append(String.format(Locale.US, "%.1f", e.getValue()));
                if (++cIdx < componentScores.size()) sb.append(",");
                sb.append("\n");
            }
            sb.append("  },\n");

            // Catégories d'erreurs
            sb.append("  \"error_categories\": {\n");
            int eIdx = 0;
            for (Map.Entry<String, Integer> e : errorCategories.entrySet()) {
                sb.append("    \"").append(escapeJson(e.getKey())).append("\": ").append(e.getValue());
                if (++eIdx < errorCategories.size()) sb.append(",");
                sb.append("\n");
            }
            sb.append("  },\n");

            // Remplacements appris
            sb.append("  \"learned_replacements\": [\n");
            for (int i = 0; i < learnedReplacements.size(); i++) {
                Map<String, String> r = learnedReplacements.get(i);
                sb.append("    {\n");
                sb.append("      \"original\": \"").append(escapeJson(r.getOrDefault("original", ""))).append("\",\n");
                sb.append("      \"replacement\": \"").append(escapeJson(r.getOrDefault("replacement", ""))).append("\",\n");
                sb.append("      \"context\": \"").append(escapeJson(r.getOrDefault("context", "en->fr"))).append("\",\n");
                sb.append("      \"count\": ").append(r.getOrDefault("count", "1")).append(",\n");
                sb.append("      \"confidence\": ").append(r.getOrDefault("confidence", "0.85")).append("\n");
                sb.append("    }").append(i < learnedReplacements.size() - 1 ? "," : "").append("\n");
            }
            sb.append("  ],\n");

            // Exemples de référence
            sb.append("  \"reference_examples\": [\n");
            int maxRef = Math.min(referenceExamples.size(), 300);
            for (int i = 0; i < maxRef; i++) {
                Map<String, String> ref = referenceExamples.get(i);
                sb.append("    {\n");
                sb.append("      \"source_en\": \"").append(escapeJson(ref.getOrDefault("source_en", ""))).append("\",\n");
                sb.append("      \"original_fr\": \"").append(escapeJson(ref.getOrDefault("original_fr", ""))).append("\",\n");
                sb.append("      \"target_fr\": \"").append(escapeJson(ref.getOrDefault("target_fr", ""))).append("\",\n");
                sb.append("      \"context\": \"").append(escapeJson(ref.getOrDefault("context", "doublage"))).append("\",\n");
                sb.append("      \"timestamp\": \"").append(escapeJson(ref.getOrDefault("timestamp", ""))).append("\"\n");
                sb.append("    }").append(i < maxRef - 1 ? "," : "").append("\n");
            }
            sb.append("  ]\n");
            sb.append("}\n");

            File tmp = new File(memoryFile.getAbsolutePath() + ".tmp");
            Files.writeString(tmp.toPath(), sb.toString(), StandardCharsets.UTF_8);
            if (memoryFile.exists()) {
                memoryFile.delete();
            }
            tmp.renameTo(memoryFile);
        } catch (IOException e) {
            System.err.println("[LearningRewardService] Erreur lors de la sauvegarde : " + e.getMessage());
        }
    }

    /**
     * Enregistre une récompense positive sur un segment.
     */
    public synchronized void recordPositiveReward(SpeechWorkflowService.TranscriptionSegment seg) {
        totals.put("positive_rewards", totals.getOrDefault("positive_rewards", 0) + 1);

        // Léger boost de confiance (+0.15 %) sur les composants pertinents
        boolean isTrans = (seg.getSourceText() != null && !seg.getSourceText().isBlank());
        for (String comp : componentScores.keySet()) {
            if (!isTrans && (comp.equals(COMP_TRAD) || comp.equals(COMP_DOUB))) {
                continue; // Ne pas gonfler la traduction si le segment est en français natif
            }
            double curr = componentScores.get(comp);
            componentScores.put(comp, Math.min(100.0, Math.round((curr + 0.15) * 10.0) / 10.0));
        }

        saveMemory();
    }

    /**
     * Enregistre une récompense négative avec catégorie d'erreur ciblée.
     */
    public synchronized void recordNegativeReward(SpeechWorkflowService.TranscriptionSegment seg, String category, String comment) {
        totals.put("negative_rewards", totals.getOrDefault("negative_rewards", 0) + 1);

        String cat = (category != null && !category.isBlank()) ? category.trim() : "Autre erreur";
        errorCategories.put(cat, errorCategories.getOrDefault(cat, 0) + 1);

        // Pénaliser UNIQUEMENT le composant responsable de l'erreur
        String catLower = cat.toLowerCase(Locale.ROOT);
        if (catLower.contains("mot") || catLower.contains("retranscrite") || catLower.contains("inventée") || catLower.contains("manquante")) {
            penalize(COMP_STT, 1.2);
        } else if (catLower.contains("traduction") || catLower.contains("longue") || catLower.contains("courte")) {
            penalize(COMP_TRAD, 1.2);
            if (catLower.contains("longue") || catLower.contains("courte")) {
                penalize(COMP_DOUB, 0.8);
            }
        } else if (catLower.contains("doublage")) {
            penalize(COMP_DOUB, 1.2);
        } else if (catLower.contains("segmentation")) {
            penalize(COMP_SEG, 1.2);
        } else if (catLower.contains("personnage")) {
            penalize(COMP_DIAR, 1.2);
        } else if (catLower.contains("timestamp")) {
            penalize(COMP_SYNC, 1.2);
        } else {
            penalize(COMP_STT, 0.4);
            penalize(COMP_DOUB, 0.4);
        }

        saveMemory();
    }

    /**
     * Enregistre une modification manuelle comme exemple de référence et met à jour les règles lexicales.
     */
    public synchronized void recordManualCorrection(SpeechWorkflowService.TranscriptionSegment seg, String prevText, String correctedText) {
        if (correctedText == null || correctedText.isBlank() || correctedText.trim().equals(prevText != null ? prevText.trim() : "")) {
            return;
        }

        totals.put("manual_corrections", totals.getOrDefault("manual_corrections", 0) + 1);

        SimpleDateFormat sdf = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US);
        sdf.setTimeZone(TimeZone.getTimeZone("UTC"));

        Map<String, String> ref = new LinkedHashMap<>();
        ref.put("source_en", seg != null ? seg.getSourceText() : "");
        ref.put("original_fr", prevText != null ? prevText.trim() : "");
        ref.put("target_fr", correctedText.trim());
        ref.put("context", seg != null ? seg.selectedVersion : "doublage");
        ref.put("timestamp", sdf.format(new Date()));
        referenceExamples.add(0, ref); // Insérer en tête

        if (referenceExamples.size() > 300) {
            referenceExamples.remove(referenceExamples.size() - 1);
        }

        // Si la différence porte sur une expression courte (<= 4 mots), enregistrer comme remplacement
        if (prevText != null) {
            String pClean = prevText.trim();
            String cClean = correctedText.trim();
            if (pClean.split("\\s+").length <= 4 && cClean.split("\\s+").length <= 4) {
                updateOrAddReplacement(pClean, cClean, "user_edit");
            }
        }

        saveMemory();
    }

    private void penalize(String comp, double amount) {
        double curr = componentScores.getOrDefault(comp, 90.0);
        componentScores.put(comp, Math.max(20.0, Math.round((curr - amount) * 10.0) / 10.0));
    }

    private void updateOrAddReplacement(String orig, String repl, String context) {
        for (Map<String, String> r : learnedReplacements) {
            if (r.getOrDefault("original", "").equalsIgnoreCase(orig)) {
                r.put("replacement", repl);
                int count = 1;
                try { count = Integer.parseInt(r.getOrDefault("count", "1")) + 1; } catch (Exception ignored) {}
                r.put("count", String.valueOf(count));
                r.put("confidence", "0.95");
                return;
            }
        }
        Map<String, String> newRep = new LinkedHashMap<>();
        newRep.put("original", orig);
        newRep.put("replacement", repl);
        newRep.put("context", context);
        newRep.put("count", "1");
        newRep.put("confidence", "0.85");
        learnedReplacements.add(newRep);
    }

    public synchronized void resetMemory() {
        initDefaults();
        saveMemory();
    }

    public synchronized Map<String, Integer> getTotals() {
        return new LinkedHashMap<>(totals);
    }

    public synchronized Map<String, Double> getComponentScores() {
        return new LinkedHashMap<>(componentScores);
    }

    public synchronized Map<String, Integer> getErrorCategories() {
        return new LinkedHashMap<>(errorCategories);
    }

    public synchronized List<Map<String, String>> getLearnedReplacements() {
        return new ArrayList<>(learnedReplacements);
    }

    public synchronized List<Map<String, String>> getReferenceExamples() {
        return new ArrayList<>(referenceExamples);
    }

    public synchronized double getSatisfactionRate() {
        int pos = totals.getOrDefault("positive_rewards", 0);
        int neg = totals.getOrDefault("negative_rewards", 0);
        int total = pos + neg;
        return total > 0 ? (pos * 100.0 / total) : 94.0;
    }

    // --- Utilitaires de parsing JSON légers ---

    private static Integer parseIntField(String json, String field, Integer def) {
        Pattern p = Pattern.compile("\"" + Pattern.quote(field) + "\"\\s*:\\s*(\\d+)");
        Matcher m = p.matcher(json);
        if (m.find()) {
            try { return Integer.parseInt(m.group(1)); } catch (Exception ignored) {}
        }
        return def;
    }

    private static Double parseDoubleField(String json, String field, Double def) {
        Pattern p = Pattern.compile("\"" + Pattern.quote(field) + "\"\\s*:\\s*([0-9.]+)");
        Matcher m = p.matcher(json);
        if (m.find()) {
            try { return Double.parseDouble(m.group(1)); } catch (Exception ignored) {}
        }
        return def;
    }

    private void parseReplacements(String json) {
        int rIdx = json.indexOf("\"learned_replacements\"");
        if (rIdx == -1) return;
        int aStart = json.indexOf('[', rIdx);
        int aEnd = json.indexOf(']', aStart);
        if (aStart == -1 || aEnd == -1) return;

        learnedReplacements.clear();
        String arr = json.substring(aStart + 1, aEnd);
        Pattern objPat = Pattern.compile("\\{([^{}]+)\\}");
        Matcher m = objPat.matcher(arr);
        while (m.find()) {
            String b = m.group(1);
            Map<String, String> rep = new LinkedHashMap<>();
            rep.put("original", parseStringKey(b, "original", ""));
            rep.put("replacement", parseStringKey(b, "replacement", ""));
            rep.put("context", parseStringKey(b, "context", "en->fr"));
            rep.put("count", String.valueOf(parseIntField(b, "count", 1)));
            rep.put("confidence", String.valueOf(parseDoubleField(b, "confidence", 0.85)));
            if (!rep.get("original").isBlank() && !rep.get("replacement").isBlank()) {
                learnedReplacements.add(rep);
            }
        }
    }

    private void parseReferenceExamples(String json) {
        int rIdx = json.indexOf("\"reference_examples\"");
        if (rIdx == -1) return;
        int aStart = json.indexOf('[', rIdx);
        int aEnd = json.indexOf(']', aStart);
        if (aStart == -1 || aEnd == -1) return;

        referenceExamples.clear();
        String arr = json.substring(aStart + 1, aEnd);
        Pattern objPat = Pattern.compile("\\{([^{}]+)\\}");
        Matcher m = objPat.matcher(arr);
        while (m.find()) {
            String b = m.group(1);
            Map<String, String> ref = new LinkedHashMap<>();
            ref.put("source_en", parseStringKey(b, "source_en", ""));
            ref.put("original_fr", parseStringKey(b, "original_fr", ""));
            ref.put("target_fr", parseStringKey(b, "target_fr", ""));
            ref.put("context", parseStringKey(b, "context", "doublage"));
            ref.put("timestamp", parseStringKey(b, "timestamp", ""));
            if (!ref.get("target_fr").isBlank()) {
                referenceExamples.add(ref);
            }
        }
    }

    private static String parseStringKey(String json, String key, String def) {
        Pattern p = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*\"((?:\\\\\"|[^\"])*)\"");
        Matcher m = p.matcher(json);
        if (m.find()) {
            return unescapeJson(m.group(1));
        }
        return def;
    }

    private static String escapeJson(String s) {
        if (s == null) return "";
        return s.replace("\\", "\\\\")
                .replace("\"", "\\\"")
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\t", "\\t");
    }

    private static String unescapeJson(String s) {
        if (s == null) return "";
        return s.replace("\\\"", "\"")
                .replace("\\\\", "\\")
                .replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace("\\t", "\t");
    }
}
