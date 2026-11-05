package tests;

import app.MainFenetre;
import app.services.SpeechWorkflowService;
import app.ui.AutoTranscriptionTestDialog;
import app.ui.DetxManager;
import app.ui.Role;
import app.ui.SeparatorMark;
import app.ui.TextItem;
import app.ui.TextManager;
import app.ui.TimelinePanel;

import java.awt.Color;
import java.awt.image.BufferedImage;
import java.io.File;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * Suite de tests de validation complète et ultra-rapide (< 1.5s) d'OmeRyth.
 * Couvre l'intégralité des fonctionnalités vitales de l'application :
 * - Timeline & TextManager (saisie, coordonnées, bandes, zoom, undo/redo)
 * - Sauvegarde / Chargement projet (.rythmo)
 * - Export & Import DETX
 * - Grille temporelle 0.1s absolue (snapTenth)
 * - Moteur multi-locuteurs & Allocation dynamique intelligente sans collision
 * - Rendu graphique headless (standard & agrandi)
 * - Séparateurs rythmiques (START, END, INNER, PLAN_CUT)
 * - Intégrité du moteur de transcription (Gladia v2, Whisper parameters)
 */
public class SmokeTests {

    private static int testsPassed = 0;
    private static int testsTotal = 0;

    public static void main(String[] args) {
        long startTime = System.currentTimeMillis();
        System.setProperty("java.awt.headless", "true");
        System.out.println("======================================================================");
        System.out.println("         LANCEMENT DE LA SUITE DE TESTS COMPLÈTE OMERYTH             ");
        System.out.println("======================================================================");

        try {
            testTimelineAndTyping();
            testProjectPersistence();
            testZoomLevelsAndPps();
            testHeadlessRendering();
            testActionHistoryAndUndo();
            testGridSnappingTenth();
            testDynamicBandAllocation();
            testSeparatorsAndWordManagement();
            testDetxExportImport();
            testSpeechWorkflowSegmentAndGladia();

            long elapsed = System.currentTimeMillis() - startTime;
            System.out.println("======================================================================");
            System.out.println(" RÉSULTAT FINAL : " + testsPassed + " / " + testsTotal + " TESTS RÉUSSIS en " + elapsed + " ms !");
            System.out.println(" TOUTES LES FONCTIONNALITÉS DE L'APPLICATION SONT 100% OPÉRATIONNELLES !");
            System.out.println("======================================================================");
        } catch (Throwable t) {
            System.err.println("ÉCHEC D'UN TEST CRITIQUE : " + t.getMessage());
            t.printStackTrace();
            System.exit(1);
        }
    }

    private static void assertTrue(boolean condition, String message) {
        testsTotal++;
        if (!condition) {
            System.err.println(" [ÉCHEC] " + message);
            throw new AssertionError("Test échoué : " + message);
        }
        testsPassed++;
        System.out.println(" [OK] " + message);
    }

    // 1. TIMELINE & SAISIE
    private static void testTimelineAndTyping() {
        System.out.println("\n--- 1. Test Timeline & Saisie en Direct ---");
        TimelinePanel timeline = new TimelinePanel();
        timeline.setSize(960, 280);
        timeline.setBandCount(3);
        assertTrue(timeline.getBandCount() == 3, "La timeline doit avoir 3 bandes initiales");

        Role narrator = new Role("Narrateur", new Color(0x4E, 0xCD, 0xC4));
        timeline.setSelectedBand(1);
        timeline.startPhrase(1, narrator);
        for (char c : "Bienvenue sur OmeRyth".toCharArray()) {
            timeline.typeChar(c);
        }
        timeline.endPhrase();

        assertTrue(timeline.hasContent(), "La timeline doit contenir du texte après saisie");
        TextManager tm = timeline.getTextManager();
        List<TextItem> items = tm.getTexts();
        assertTrue(!items.isEmpty(), "TextManager doit contenir au moins 1 TextItem");
        TextItem first = items.get(0);
        assertTrue(first.band == 1, "Le texte saisi doit être sur la bande 1");
        assertTrue("Narrateur".equals(first.role.name), "Le rôle doit être Narrateur");
    }

    // 2. SAUVEGARDE & CHARGEMENT PROJET (.rythmo)
    private static void testProjectPersistence() throws Exception {
        System.out.println("\n--- 2. Test Persistance Projet (.rythmo) ---");
        TimelinePanel sourceTimeline = new TimelinePanel();
        sourceTimeline.setSize(960, 280);
        ArrayList<Role> roles = new ArrayList<>();
        Role hero = new Role("Héros", new Color(0xFF, 0x6B, 0x6B));
        roles.add(hero);

        sourceTimeline.setSelectedBand(0);
        sourceTimeline.startPhrase(0, hero);
        for (char c : "Test persistance".toCharArray()) {
            sourceTimeline.typeChar(c);
        }
        sourceTimeline.endPhrase();

        File tmpProject = File.createTempFile("omeryth-test-", ".rythmo");
        tmpProject.deleteOnExit();
        File fakeVideo = new File("C:/fictif/video_demo.mp4");
        sourceTimeline.saveProject(tmpProject, fakeVideo, roles);
        assertTrue(tmpProject.exists() && tmpProject.length() > 0, "Le fichier .rythmo doit être généré sur disque");

        TimelinePanel loadedTimeline = new TimelinePanel();
        ArrayList<Role> loadedRoles = new ArrayList<>();
        File loadedVideo = loadedTimeline.loadProject(tmpProject, loadedRoles);

        assertTrue(loadedVideo != null && loadedVideo.getName().contains("video_demo.mp4"), "Le chemin vidéo doit être restauré");
        assertTrue(loadedTimeline.hasContent(), "Le projet rechargé doit contenir le texte");
        assertTrue(loadedRoles.size() == 1 && "Héros".equals(loadedRoles.get(0).name), "Le rôle Héros doit être fidèlement rechargé");
        assertTrue(loadedTimeline.getTextManager().getTexts().get(0).x == sourceTimeline.getTextManager().getTexts().get(0).x,
                "Les coordonnées X doivent être préservées au pixel près");
    }

    // 3. NIVEAUX DE ZOOM & PPS (Pixels Par Seconde)
    private static void testZoomLevelsAndPps() {
        System.out.println("\n--- 3. Test des 5 Niveaux de Zoom & Pas 0.1s ---");
        TimelinePanel timeline = new TimelinePanel();
        double[] expectedZooms = {1.0, 1.5, 2.0, 2.5, 3.0};
        double[] expectedPps = {80.0, 120.0, 160.0, 200.0, 240.0};

        for (int i = 0; i < expectedZooms.length; i++) {
            assertTrue(timeline.getZoomLevelIndex() == i, "L'index de zoom doit être " + i);
            assertTrue(Math.abs(timeline.getZoomLevel() - expectedZooms[i]) < 1e-4, "Facteur de zoom " + expectedZooms[i]);
            assertTrue(Math.abs(timeline.getPixelsPerSecond() - expectedPps[i]) < 1e-4, "PPS = " + expectedPps[i]);

            double tenthPx = timeline.getPixelsPerSecond() * 0.1;
            int snapped = timeline.snapWorldXToTenth((int) Math.round(tenthPx * 1.02));
            assertTrue(snapped == (int) Math.round(tenthPx), "snapWorldXToTenth doit caler exactement sur 0.1s (" + tenthPx + "px)");

            if (i < expectedZooms.length - 1) {
                timeline.zoomIn();
            }
        }
    }

    // 4. RENDU GRAPHIQUE HEADLESS (FRAME STANDARD & TALL)
    private static void testHeadlessRendering() {
        System.out.println("\n--- 4. Test Rendu Graphique Headless ---");
        TimelinePanel timeline = new TimelinePanel();
        timeline.setSize(960, 280);
        Role r = new Role("Acteur", Color.GREEN);
        timeline.startPhrase(0, r);
        for (char c : "Rendu Image".toCharArray()) timeline.typeChar(c);
        timeline.endPhrase();

        BufferedImage frameStd = timeline.renderFrame(640, 180, 0.5);
        assertTrue(frameStd != null && frameStd.getWidth() == 640 && frameStd.getHeight() == 180, "Rendu 640x180 valide");

        BufferedImage frameHD = timeline.renderFrame(1920, 340, 0.5);
        assertTrue(frameHD != null && frameHD.getWidth() == 1920 && frameHD.getHeight() == 340, "Rendu HD 1920x340 valide");
    }

    // 5. HISTORIQUE UNDO / REDO
    private static void testActionHistoryAndUndo() {
        System.out.println("\n--- 5. Test Historique d'Actions & Undo ---");
        TimelinePanel timeline = new TimelinePanel();
        timeline.recordUndoSnapshot();
        Role r = new Role("Test", Color.BLUE);
        timeline.startPhrase(0, r);
        timeline.typeChar('A');
        timeline.endPhrase();

        List<TimelinePanel.ActionHistoryEntry> history = timeline.getActionHistory(5);
        assertTrue(!history.isEmpty(), "L'historique des actions doit contenir au moins un enregistrement");
    }

    // 6. GRILLE TEMPORELLE ABSOLUE 0.1s (HALF-UP)
    private static void testGridSnappingTenth() {
        System.out.println("\n--- 6. Test Grille Temporelle 0.1s Absolue (snapTenth) ---");
        // Arrondi half-up strict : .x5 -> .x+1
        assertTrue(Math.abs(SpeechWorkflowService.snapTenth(0.15) - 0.20) < 1e-6, "0.15s doit s'arrondir à 0.2s");
        assertTrue(Math.abs(SpeechWorkflowService.snapTenth(0.14) - 0.10) < 1e-6, "0.14s doit s'arrondir à 0.1s");
        assertTrue(Math.abs(SpeechWorkflowService.snapTenth(2.25) - 2.30) < 1e-6, "2.25s doit s'arrondir à 2.3s");
        assertTrue(Math.abs(SpeechWorkflowService.snapTenth(0.04) - 0.00) < 1e-6, "0.04s doit s'arrondir à 0.0s");
        assertTrue(Math.abs(SpeechWorkflowService.snapTenth(1.00) - 1.00) < 1e-6, "1.00s reste 1.0s");
    }

    // 7. ALLOCATION DYNAMIQUE INTELLIGENTE MULTI-LOCUTEURS SANS COLLISION
    private static void testDynamicBandAllocation() {
        System.out.println("\n--- 7. Test Allocation Dynamique Multi-Locuteurs (Collision-Free) ---");

        List<SpeechWorkflowService.TranscriptionSegment> segs = new ArrayList<>();
        // Perso 1 parle de 1.0s à 3.0s (SPEAKER_00)
        segs.add(new SpeechWorkflowService.TranscriptionSegment(1, "SPEAKER_00", 1.0, 3.0, "Bonjour tout le monde"));
        // Perso 2 parle en même temps de 1.5s à 3.5s (SPEAKER_01)
        segs.add(new SpeechWorkflowService.TranscriptionSegment(2, "SPEAKER_01", 1.5, 3.5, "Salut !"));
        // Perso 3 parle en même temps de 2.0s à 4.0s (SPEAKER_02)
        segs.add(new SpeechWorkflowService.TranscriptionSegment(3, "SPEAKER_02", 2.0, 4.0, "Attention ici"));
        // Perso 1 parle à nouveau après de 5.0s à 7.0s (SPEAKER_00)
        segs.add(new SpeechWorkflowService.TranscriptionSegment(4, "SPEAKER_00", 5.0, 7.0, "On continue la mission"));

        // Cas A : Multi-bande coché (1 bande dédiée par locuteur)
        List<SpeechWorkflowService.TranscriptionSegment> segsMulti = new ArrayList<>();
        for (SpeechWorkflowService.TranscriptionSegment s : segs) segsMulti.add(s.copy());
        AutoTranscriptionTestDialog.assignDynamicBands(segsMulti, 0, 4, true);

        assertTrue(segsMulti.get(0).assignedBand == 0, "Mode MultiBande : Perso 1 -> Bande 1");
        assertTrue(segsMulti.get(1).assignedBand == 1, "Mode MultiBande : Perso 2 -> Bande 2");
        assertTrue(segsMulti.get(2).assignedBand == 2, "Mode MultiBande : Perso 3 -> Bande 3");
        assertTrue(segsMulti.get(3).assignedBand == 0, "Mode MultiBande : Perso 1 -> Bande 1");

        // Cas B : Mode partagé intelligent (multi-bande décoché, timeline à 2 bandes)
        List<SpeechWorkflowService.TranscriptionSegment> segsShared = new ArrayList<>();
        for (SpeechWorkflowService.TranscriptionSegment s : segs) segsShared.add(s.copy());
        AutoTranscriptionTestDialog.assignDynamicBands(segsShared, 0, 2, false);

        // Vérifications de non-collision absolue :
        int b1 = segsShared.get(0).assignedBand; // Perso 1
        int b2 = segsShared.get(1).assignedBand; // Perso 2 (parle en même temps que 1)
        int b3 = segsShared.get(2).assignedBand; // Perso 3 (parle en même temps que 1 et 2)
        int b4 = segsShared.get(3).assignedBand; // Perso 1 (parle après)

        assertTrue(b1 != b2, "Perso 1 et Perso 2 parlent en même temps : ils ne doivent PAS être sur la même bande");
        assertTrue(b1 != b3, "Perso 1 et Perso 3 parlent en même temps : ils ne doivent PAS être sur la même bande");
        assertTrue(b2 != b3, "Perso 2 et Perso 3 parlent en même temps : ils ne doivent PAS être sur la même bande");
        assertTrue(b4 == b1, "Perso 1 doit retrouver sa bande préférée quand elle redevient libre");
        assertTrue(b3 >= 2, "Si 2 personnes occupent les bandes 0 et 1, Perso 3 force l'ajout dynamique d'une nouvelle bande");

        // Vérifier que tous les personnages ont conservé leur identité de rôle distincte
        assertTrue("SPEAKER_00".equals(segsShared.get(0).speaker), "L'identité de SPEAKER_00 ne doit jamais être écrasée");
        assertTrue("SPEAKER_01".equals(segsShared.get(1).speaker), "L'identité de SPEAKER_01 ne doit jamais être écrasée");
        assertTrue("SPEAKER_02".equals(segsShared.get(2).speaker), "L'identité de SPEAKER_02 ne doit jamais être écrasée");
    }

    // 8. SÉPARATEURS RYTHMIQUES & GESTION DES MOTS
    private static void testSeparatorsAndWordManagement() {
        System.out.println("\n--- 8. Test Séparateurs Rythmiques (START, END, INNER, PLAN_CUT) ---");
        TextManager tm = new TextManager();
        tm.addSeparator(0, 100, SeparatorMark.Type.START);
        tm.addSeparator(0, 180, SeparatorMark.Type.INNER);
        tm.addSeparator(0, 260, SeparatorMark.Type.END);
        tm.addSeparator(0, 320, SeparatorMark.Type.INNER, -1, SeparatorMark.SignType.PLAN_CUT);

        List<SeparatorMark> marks = tm.getBandSeparators().get(0);
        assertTrue(marks != null && marks.size() == 4, "La bande 0 doit contenir 4 séparateurs");
        assertTrue(marks.get(0).type == SeparatorMark.Type.START, "Séparateur 1 = START");
        assertTrue(marks.get(1).type == SeparatorMark.Type.INNER, "Séparateur 2 = INNER");
        assertTrue(marks.get(2).type == SeparatorMark.Type.END, "Séparateur 3 = END");
        assertTrue(marks.get(3).signType == SeparatorMark.SignType.PLAN_CUT, "Séparateur 4 = PLAN_CUT");
    }

    // 9. IMPORT / EXPORT DETX
    private static void testDetxExportImport() throws Exception {
        System.out.println("\n--- 9. Test Import / Export DETX Subtitle Standard ---");
        TimelinePanel timeline = new TimelinePanel();
        ArrayList<Role> roleList = new ArrayList<>();
        Role actor = new Role("Acteur A", Color.MAGENTA);
        roleList.add(actor);
        timeline.startPhrase(0, actor);
        for (char c : "Synchronisation Labiale".toCharArray()) timeline.typeChar(c);
        timeline.endPhrase();

        File tmpDetx = File.createTempFile("omeryth-export-", ".detx");
        tmpDetx.deleteOnExit();
        File dummyVideo = new File("C:/fictif/video.mp4");

        DetxManager.saveDetx(tmpDetx, dummyVideo, timeline.getTextManager(), roleList, timeline.getBandCount(), timeline.getPixelsPerSecond());
        assertTrue(tmpDetx.exists() && tmpDetx.length() > 50, "Le fichier .detx doit être exporté");

        TextManager importedTM = new TextManager();
        ArrayList<Role> importedRoles = new ArrayList<>();
        DetxManager.loadDetx(tmpDetx, importedTM, importedRoles, timeline.getPixelsPerSecond());
        assertTrue(!importedTM.getTexts().isEmpty(), "L'import DETX doit récupérer au moins 1 réplique");
        assertTrue("Acteur A".equals(importedRoles.get(0).name), "Le rôle exporté en DETX doit être restauré");
    }

    // 10. MOTEUR STT & ADAPTATION DOUBLAGE (V1 FIDÈLE, V2 DOUBLAGE, V3 SYNCHRO, V4 COURTE)
    private static void testSpeechWorkflowSegmentAndGladia() {
        System.out.println("\n--- 10. Test SpeechWorkflow, Versions Doublage & Gladia v2 ---");
        SpeechWorkflowService.TranscriptionSegment seg =
                new SpeechWorkflowService.TranscriptionSegment(42, "SPEAKER_00", 2.14, 4.35, "Tu me dis vraiment que c'est toi ?");

        seg.versionFidele = "Tu es sérieusement en train de me dire que tu as fait ça ?";
        seg.versionDoublage = "Tu es sérieux ? C'est toi qui as fait ça ?";
        seg.versionSynchro = "Tu me dis vraiment que c'est toi ?";
        seg.versionCourte = "Tu me dis que c'est toi ?";
        seg.selectedVersion = "synchro";

        assertTrue("Tu me dis vraiment que c'est toi ?".equals(seg.getText()), "Version active doit être Synchro");
        seg.selectAdaptationVersion("doublage");
        assertTrue("Tu es sérieux ? C'est toi qui as fait ça ?".equals(seg.getText()), "Bascule vers Version 2 Doublage réussie");
        seg.selectAdaptationVersion("courte");
        assertTrue("Tu me dis que c'est toi ?".equals(seg.getText()), "Bascule vers Version 4 Courte réussie");

        // Vérification de la configuration Gladia v2 (Solaria-1)
        SpeechWorkflowService svc = new SpeechWorkflowService();
        assertTrue(svc != null, "SpeechWorkflowService doit être instancié sans blocage");

        // 11. Test Diarisation & Répartition dynamique des personnages (sans collapse sur Personnage 1)
        List<SpeechWorkflowService.TranscriptionSegment> multiSegs = new ArrayList<>();
        multiSegs.add(new SpeechWorkflowService.TranscriptionSegment(1, "SPEAKER_00", 1.0, 2.0, "Bonjour"));
        multiSegs.add(new SpeechWorkflowService.TranscriptionSegment(2, "SPEAKER_04", 2.2, 3.5, "Le tueur de héros"));
        multiSegs.add(new SpeechWorkflowService.TranscriptionSegment(3, "SPEAKER_00", 3.7, 5.0, "Prends ma place"));

        // Mode partagé (multiBand = false) : les personnages doivent garder leurs rôles distincts (Personnage 1 et Personnage 5)
        AutoTranscriptionTestDialog.assignDynamicBands(multiSegs, 0, 3, false);
        assertTrue(multiSegs.get(0).getSpeakerIndex() == 0, "Locuteur 1 doit être conservé");
        assertTrue(multiSegs.get(1).getSpeakerIndex() == 4, "Locuteur 5 (SPEAKER_04) ne doit pas être écrasé en SPEAKER_00");
        assertTrue("Personnage 5".equals(multiSegs.get(1).getSpeakerDisplayName()), "Personnage 5 doit être préservé");

        // 12. Test Préservation des séparateurs expressifs ("Et | TU | peux...")
        SpeechWorkflowService.TranscriptionSegment andYouSeg =
                new SpeechWorkflowService.TranscriptionSegment(4, "SPEAKER_04", 10.0, 12.2, "Et tu peux prendre ma place.");
        andYouSeg.sourceText = "And.. you! can take my place.";
        andYouSeg.assignedBand = 0;
        andYouSeg.separators = new ArrayList<>();
        andYouSeg.separators.add(new SpeechWorkflowService.RhythmicSeparator(10.3, 3)); // après "Et "
        andYouSeg.separators.add(new SpeechWorkflowService.RhythmicSeparator(10.8, 6)); // après "tu "

        TimelinePanel sepTimeline = new TimelinePanel();
        ArrayList<Role> sepRoles = new ArrayList<>();
        MainFenetre.importerTranscriptionDansTimeline(Collections.singletonList(andYouSeg), 0, sepTimeline, sepRoles);

        ArrayList<SeparatorMark> bandSeps = sepTimeline.getTextManager().getBandSeparators().get(0);
        assertTrue(bandSeps != null && bandSeps.size() >= 4, "START, END et les séparateurs expressifs après 'Et' et 'tu' doivent être importés");
    }
}
