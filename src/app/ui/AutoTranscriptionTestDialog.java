package app.ui;

import app.services.LearningRewardService;
import app.services.SpeechWorkflowService;

import javax.swing.*;
import javax.swing.Timer;
import javax.swing.event.TableModelEvent;
import javax.swing.table.DefaultTableCellRenderer;
import javax.swing.table.DefaultTableModel;
import java.awt.*;
import java.awt.event.WindowAdapter;
import java.awt.event.WindowEvent;
import java.io.File;
import java.util.*;
import java.util.List;
import java.util.function.BiConsumer;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Boîte de dialogue pour la transcription automatique vocale.
 * Moteur faster-whisper + Silero VAD haute précision.
 *
 * Permet de choisir la bande de destination (bande active par défaut)
 * et injecte les répliques avec des séparateurs Début / Fin pour une
 * lisibilité maximale sur la bande rythmo.
 */
public class AutoTranscriptionTestDialog extends JDialog {

    private final Frame parentFrame;
    private final File videoFile;
    private final int timelineBandCount;
    /** Callback: (segments, targetBand) → inject into timeline. */
    private final BiConsumer<List<SpeechWorkflowService.TranscriptionSegment>, Integer> onInjectCallback;
    private final SpeechWorkflowService service = new SpeechWorkflowService();

    private JComboBox<String> comboEngine;
    private JTextField txtGladiaKey;
    private JLabel labelGladiaKeyPrompt;
    private JPanel gladiaKeyRow;
    private JLabel labelCpuPrompt;
    private JPanel cpuSliderPanel;
    private JLabel labelEngineHelp;

    private JComboBox<String> comboSpeakers;
    private JComboBox<String> comboLanguage;
    private JSlider sliderCpuCores;
    private JLabel labelCpuValue;
    private JComboBox<String> comboBandTarget;
    private JCheckBox checkMultiBandPerSpeaker;

    private JPanel progressPanel;
    private JProgressBar progressBar;
    private JLabel labelStatus;
    private JLabel labelTime;

    private JPanel resultsPanel;
    private JLabel labelScanSummary;
    private JButton btnSwapSpeakers;
    private JButton btnRenameRoles;
    private JButton btnAddSpeaker;
    private JComboBox<String> comboGlobalVersion;
    private JComboBox<String> speakerComboEditor;
    private JComboBox<String> versionComboEditor;
    private final Map<Integer, String> customSpeakerNames = new HashMap<>();
    private boolean isUpdatingTable = false;
    private JTable tableResults;
    private DefaultTableModel tableModel;

    private JButton btnStart;
    private JButton btnCancel;
    private JButton btnInject;
    private JButton btnClose;

    private Timer timer;
    private long startTime;
    private List<SpeechWorkflowService.TranscriptionSegment> currentSegments;
    private final List<SpeechWorkflowService.TranscriptionSegment> liveSegments = Collections.synchronizedList(new ArrayList<>());
    private JCheckBox checkAutoInject;
    private boolean isRunning = false;

    /**
     * Constructeur compatible avec l'ancien callback (sans choix de bande).
     * La bande de destination sera toujours 0.
     */
    public AutoTranscriptionTestDialog(Frame parent, File videoFile,
                                       java.util.function.Consumer<List<SpeechWorkflowService.TranscriptionSegment>> legacyCallback) {
        this(parent, videoFile, (segments, band) -> legacyCallback.accept(segments), 0, 4);
    }

    /**
     * Constructeur principal avec choix de bande.
     *
     * @param parent        Fenêtre parente.
     * @param videoFile     Vidéo chargée.
     * @param onInject      Callback (segments, targetBand).
     * @param activeBand    Bande actuellement sélectionnée dans la timeline.
     * @param bandCount     Nombre total de bandes disponibles.
     */
    public AutoTranscriptionTestDialog(Frame parent, File videoFile,
                                       BiConsumer<List<SpeechWorkflowService.TranscriptionSegment>, Integer> onInject,
                                       int activeBand, int bandCount) {
        super(parent, "Transcription Vocale - Haute Precision & Multi-Locuteurs", true);
        this.parentFrame = parent;
        this.videoFile = videoFile;
        this.onInjectCallback = onInject;
        this.timelineBandCount = Math.max(1, bandCount);

        initComponents(activeBand, bandCount);
        layoutComponents();
        setupListeners();

        setSize(960, 730);
        setLocationRelativeTo(parent);
        setResizable(true);

        // Anti-processus fantômes : Arrêter le moteur si on ferme la fenêtre
        addWindowListener(new WindowAdapter() {
            @Override
            public void windowClosing(WindowEvent e) {
                cancelAnalysis();
            }
        });
    }

    private void initComponents(int activeBand, int bandCount) {
        // Moteur de transcription (Whisper ou Gladia)
        String savedEngine = app.utils.FileUtils.loadTranscriptionEngine();
        comboEngine = new JComboBox<>(new String[]{
                "Gladia AI (API Cloud - Haute Précision)",
                "Whisper (Local / Hors-ligne - faster-whisper)"
        });
        comboEngine.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        comboEngine.setSelectedIndex("whisper".equalsIgnoreCase(savedEngine) ? 1 : 0);

        txtGladiaKey = new JTextField(app.utils.FileUtils.loadGladiaApiKey());
        txtGladiaKey.setFont(new Font("Segoe UI", Font.PLAIN, 11));
        txtGladiaKey.setToolTipText("Clé API Gladia v2 (Solaria-1 / Diarisation)");

        gladiaKeyRow = new JPanel(new BorderLayout(6, 0));
        gladiaKeyRow.setOpaque(false);
        gladiaKeyRow.add(txtGladiaKey, BorderLayout.CENTER);
        JLabel keyBadge = new JLabel("✓ Active");
        keyBadge.setFont(new Font("Segoe UI", Font.BOLD, 10));
        keyBadge.setForeground(new Color(0, 140, 0));
        gladiaKeyRow.add(keyBadge, BorderLayout.EAST);

        labelGladiaKeyPrompt = new JLabel("Clé API Gladia :");
        labelCpuPrompt = new JLabel("Cœurs processeur (CPU) :");

        labelEngineHelp = new JLabel();
        labelEngineHelp.setFont(new Font("Segoe UI", Font.ITALIC, 11));
        labelEngineHelp.setForeground(new Color(90, 90, 90));

        comboEngine.addActionListener(e -> {
            boolean isGladia = comboEngine.getSelectedIndex() == 0;
            labelGladiaKeyPrompt.setVisible(isGladia);
            gladiaKeyRow.setVisible(isGladia);
            labelCpuPrompt.setVisible(!isGladia);
            if (cpuSliderPanel != null) {
                cpuSliderPanel.setVisible(!isGladia);
            }
            if (isGladia) {
                labelEngineHelp.setText("Gladia AI : Transcription Solaria haute fidélité dans le cloud + alignement phonétique Wav2Vec2 CTC mot par mot.");
            } else {
                labelEngineHelp.setText("Whisper : Exécution 100% locale hors-ligne (modèle Medium direct + alignement & bégaiements Wav2Vec2 CTC).");
            }
            app.utils.FileUtils.saveTranscriptionEngine(isGladia ? "gladia" : "whisper");
            revalidate();
            repaint();
        });

        // Paramètres
        comboSpeakers = new JComboBox<>(new String[]{
                "Auto-detection (Trouver tous les personnages differents)",
                "1 personne (Solo - 1 bande)",
                "2 personnes (Dialogue - 2 bandes)",
                "3 personnes (3 bandes)",
                "4 personnes (4 bandes)",
                "5 personnes (5 bandes)",
                "6 personnes (6 bandes)",
                "8 personnes (8 bandes)"
        });
        comboSpeakers.setSelectedIndex(0);

        checkMultiBandPerSpeaker = new JCheckBox("Forcer 1 bande fixe par personnage (décoché = compact intelligent avec règle 1s)", false);
        checkMultiBandPerSpeaker.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        checkMultiBandPerSpeaker.setToolTipText("Par défaut (décoché) : utilise uniquement les bandes nécessaires (changement de bande si un autre perso parle à <= 1s, retour sur Bande 1 après > 1s).");

        comboLanguage = new JComboBox<>(new String[]{
                "Français (fr)",
                "Anglais → Français (en)",
                "Français + Anglais (fr+en)"
        });
        comboLanguage.setToolTipText("Langue des voix dans la vidéo (les répliques anglaises sont automatiquement traduites et calées en français)");
        String savedLang = app.utils.FileUtils.loadTranscriptionLanguage();
        if ("en".equalsIgnoreCase(savedLang)) {
            comboLanguage.setSelectedIndex(1);
        } else if ("fr+en".equalsIgnoreCase(savedLang)) {
            comboLanguage.setSelectedIndex(2);
        } else {
            comboLanguage.setSelectedIndex(0);
        }
        comboLanguage.addActionListener(e -> {
            Object sel = comboLanguage.getSelectedItem();
            if (sel != null) {
                String code = sel.toString().replaceAll(".*\\((.+)\\)", "$1");
                app.utils.FileUtils.saveTranscriptionLanguage(code);
            }
        });

        int totalCores = Runtime.getRuntime().availableProcessors();
        sliderCpuCores = new JSlider(1, totalCores, totalCores);
        sliderCpuCores.setPaintTicks(true);
        sliderCpuCores.setMinorTickSpacing(1);
        int majorTick = (totalCores >= 16) ? 4 : (totalCores >= 8 ? 2 : 1);
        sliderCpuCores.setMajorTickSpacing(majorTick);
        sliderCpuCores.setPaintLabels(true);
        sliderCpuCores.setFont(new Font("Segoe UI", Font.PLAIN, 10));

        labelCpuValue = new JLabel(totalCores + " cœurs (100% - Vitesse Max)");
        labelCpuValue.setFont(new Font("Segoe UI", Font.BOLD, 11));
        labelCpuValue.setPreferredSize(new Dimension(175, 20));

        sliderCpuCores.addChangeListener(e -> {
            int val = sliderCpuCores.getValue();
            int pct = (int) Math.round((val * 100.0) / totalCores);
            String text = (val == totalCores)
                    ? val + " cœurs (100% - Vitesse Max)"
                    : val + " cœurs (" + pct + "%)";
            labelCpuValue.setText(text);
        });

        // Destination band selector
        int safeBandCount = Math.max(1, bandCount);
        String[] bandOptions = new String[safeBandCount];
        for (int i = 0; i < safeBandCount; i++) {
            String label = "Bande " + (i + 1);
            if (i == activeBand) label += " (active)";
            bandOptions[i] = label;
        }
        comboBandTarget = new JComboBox<>(bandOptions);
        comboBandTarget.setSelectedIndex(Math.max(0, Math.min(activeBand, safeBandCount - 1)));

        checkAutoInject = new JCheckBox("Injection directe sans validation des la fin du scan", false);
        checkAutoInject.setFont(new Font("Segoe UI", Font.PLAIN, 12));

        // Progression
        progressPanel = new JPanel(new BorderLayout(5, 5));
        progressPanel.setBorder(BorderFactory.createTitledBorder("Progression en direct"));
        progressBar = new JProgressBar(0, 100);
        progressBar.setStringPainted(true);
        labelStatus = new JLabel("En attente...", SwingConstants.CENTER);
        labelTime = new JLabel("00:00", SwingConstants.CENTER);
        progressPanel.add(progressBar, BorderLayout.CENTER);
        JPanel statusTimePanel = new JPanel(new GridLayout(2, 1));
        statusTimePanel.add(labelStatus);
        statusTimePanel.add(labelTime);
        progressPanel.add(statusTimePanel, BorderLayout.SOUTH);
        progressPanel.setVisible(false);

        // Résultats — avec colonnes Locuteur interactive et Bande
        resultsPanel = new JPanel(new BorderLayout(5, 5));
        resultsPanel.setBorder(BorderFactory.createTitledBorder("Répliques & Personnages"));

        labelScanSummary = new JLabel("Scan non démarré.");
        labelScanSummary.setFont(new Font("Segoe UI", Font.PLAIN, 12));

        btnSwapSpeakers = new JButton("Inverser (1 / 2)");
        btnSwapSpeakers.setToolTipText("Inverser toutes les répliques entre Locuteur 1 et Locuteur 2 en 1 clic");
        btnSwapSpeakers.setEnabled(false);

        btnRenameRoles = new JButton("Renommer les rôles...");
        btnRenameRoles.setToolTipText("Donner un vrai nom aux personnages (ex: Mbappé, Journaliste...)");
        btnRenameRoles.setEnabled(false);

        btnAddSpeaker = new JButton("Ajouter personnage");
        btnAddSpeaker.setToolTipText("Créer un nouveau rôle personnage pour lui assigner des répliques");
        btnAddSpeaker.setEnabled(false);

        comboGlobalVersion = new JComboBox<>(new String[]{
                "Version : Synchro (V3)",
                "Version : Doublage (V2)",
                "Version : Fidèle (V1)",
                "Version : Courte (V4)"
        });
        comboGlobalVersion.setFont(new Font("Segoe UI", Font.PLAIN, 11));
        comboGlobalVersion.setToolTipText("Choisir globalement la version d'adaptation doublage (Fidèle, Adaptée Doublage, Synchronisation, Courte)");
        comboGlobalVersion.addActionListener(e -> applyGlobalVersionSelection());

        JPanel scanHeaderPanel = new JPanel(new BorderLayout(5, 5));
        scanHeaderPanel.setBorder(BorderFactory.createEmptyBorder(2, 4, 6, 4));
        scanHeaderPanel.add(labelScanSummary, BorderLayout.CENTER);

        JPanel speakerTools = new JPanel(new FlowLayout(FlowLayout.RIGHT, 4, 0));
        speakerTools.add(comboGlobalVersion);
        speakerTools.add(btnSwapSpeakers);
        speakerTools.add(btnRenameRoles);
        speakerTools.add(btnAddSpeaker);

        JButton btnMemHeader = new JButton("Mémoire IA...");
        btnMemHeader.setFont(new Font("Segoe UI", Font.PLAIN, 11));
        btnMemHeader.setToolTipText("Consulter les scores d'apprentissage par récompense et les règles apprises");
        btnMemHeader.addActionListener(e -> new LearningDashboardDialog(this).setVisible(true));
        speakerTools.add(btnMemHeader);

        scanHeaderPanel.add(speakerTools, BorderLayout.EAST);

        resultsPanel.add(scanHeaderPanel, BorderLayout.NORTH);

        tableModel = new DefaultTableModel(new String[]{"#", "Locuteur", "Bande", "Début", "Fin", "Durée / Syll.", "Version", "Texte", "Avis"}, 0) {
            @Override
            public boolean isCellEditable(int row, int column) {
                return column == 1 || column == 6 || column == 7; // Locuteur, Version d'adaptation et Texte sont modifiables !
            }
        };
        tableResults = new JTable(tableModel);
        tableResults.getColumnModel().getColumn(0).setPreferredWidth(28);
        tableResults.getColumnModel().getColumn(1).setPreferredWidth(125);
        tableResults.getColumnModel().getColumn(2).setPreferredWidth(58);
        tableResults.getColumnModel().getColumn(3).setPreferredWidth(75);
        tableResults.getColumnModel().getColumn(4).setPreferredWidth(75);
        tableResults.getColumnModel().getColumn(5).setPreferredWidth(85);
        tableResults.getColumnModel().getColumn(6).setPreferredWidth(100);
        tableResults.getColumnModel().getColumn(7).setPreferredWidth(280);
        tableResults.getColumnModel().getColumn(8).setPreferredWidth(80);
        tableResults.setDefaultRenderer(Object.class, new AlternateRowRenderer());

        tableResults.addMouseListener(new java.awt.event.MouseAdapter() {
            @Override
            public void mouseClicked(java.awt.event.MouseEvent e) {
                int row = tableResults.rowAtPoint(e.getPoint());
                int col = tableResults.columnAtPoint(e.getPoint());
                if (row < 0 || col != 8) return;

                List<SpeechWorkflowService.TranscriptionSegment> segs =
                        (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
                if (segs == null || row >= segs.size()) return;
                SpeechWorkflowService.TranscriptionSegment seg = segs.get(row);

                Rectangle cellRect = tableResults.getCellRect(row, col, false);
                int clickX = e.getX() - cellRect.x;
                boolean isThumbsUp = (clickX <= cellRect.width / 2);

                if (isThumbsUp) {
                    handlePositiveFeedback(row, seg);
                } else {
                    handleNegativeFeedback(row, seg);
                }
            }
        });

        speakerComboEditor = new JComboBox<>();
        tableResults.getColumnModel().getColumn(1).setCellEditor(new DefaultCellEditor(speakerComboEditor));

        versionComboEditor = new JComboBox<>(new String[]{
                "V3 - Synchro",
                "V2 - Doublage",
                "V1 - Fidèle",
                "V4 - Courte"
        });
        tableResults.getColumnModel().getColumn(6).setCellEditor(new DefaultCellEditor(versionComboEditor));

        tableModel.addTableModelListener(e -> {
            if (isUpdatingTable || e.getType() != TableModelEvent.UPDATE) return;
            int row = e.getFirstRow();
            int col = e.getColumn();
            List<SpeechWorkflowService.TranscriptionSegment> segs =
                    (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
            if (row >= 0 && segs != null && row < segs.size()) {
                Object val = tableModel.getValueAt(row, col);
                if (val != null) {
                    if (col == 1) {
                        handleSpeakerCellEdited(row, val.toString());
                    } else if (col == 6) {
                        handleVersionCellEdited(row, val.toString());
                    } else if (col == 7) {
                        handleTextCellEdited(row, val.toString());
                    }
                }
            }
        });

        JScrollPane scrollPane = new JScrollPane(tableResults);
        scrollPane.setPreferredSize(new Dimension(880, 220));
        resultsPanel.add(scrollPane, BorderLayout.CENTER);
        resultsPanel.setVisible(false);

        // Boutons
        btnStart = new JButton("Lancer l'analyse");
        btnStart.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        btnStart.setForeground(new Color(0, 120, 0));

        btnCancel = new JButton("Annuler");
        btnCancel.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        btnCancel.setEnabled(false);

        btnInject = new JButton("Injecter dans la bande rythmo");
        btnInject.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        btnInject.setEnabled(false);

        btnClose = new JButton("Fermer");
        btnClose.setFont(new Font("Segoe UI", Font.PLAIN, 12));

        timer = new Timer(1000, e -> updateTime());
    }

    private void layoutComponents() {
        JPanel mainPanel = new JPanel(new BorderLayout(10, 10));
        mainPanel.setBorder(BorderFactory.createEmptyBorder(12, 12, 12, 12));

        // Header
        JPanel headerPanel = new JPanel(new GridLayout(2, 1));
        JLabel titleLabel = new JLabel("Transcription Vocale Haute Precision & Multi-Locuteurs");
        titleLabel.setFont(new Font("Segoe UI", Font.PLAIN, 15));
        JLabel subtitleLabel = new JLabel("BETA - possibilité de mauvaise détection des répliques ou des locuteurs selon la qualité audio et le bruit de fond.");
        subtitleLabel.setFont(new Font("Segoe UI", Font.PLAIN, 11));
        headerPanel.add(titleLabel);
        headerPanel.add(subtitleLabel);
        mainPanel.add(headerPanel, BorderLayout.NORTH);

        // Centre
        JPanel centerPanel = new JPanel();
        centerPanel.setLayout(new BoxLayout(centerPanel, BoxLayout.Y_AXIS));

        JPanel paramsPanel = new JPanel(new GridBagLayout());
        paramsPanel.setBorder(BorderFactory.createTitledBorder("Paramètres d'analyse"));
        GridBagConstraints gbc = new GridBagConstraints();
        gbc.insets = new Insets(5, 5, 5, 5);
        gbc.anchor = GridBagConstraints.WEST;
        gbc.fill = GridBagConstraints.HORIZONTAL;

        int row = 0;
        gbc.gridx = 0; gbc.gridy = row; paramsPanel.add(new JLabel("Moteur de transcription :"), gbc);
        gbc.gridx = 1; gbc.gridy = row; paramsPanel.add(comboEngine, gbc);
        row++;

        gbc.gridx = 0; gbc.gridy = row; paramsPanel.add(labelGladiaKeyPrompt, gbc);
        gbc.gridx = 1; gbc.gridy = row; paramsPanel.add(gladiaKeyRow, gbc);
        row++;

        gbc.gridx = 0; gbc.gridy = row; paramsPanel.add(new JLabel("Nombre d'interlocuteurs :"), gbc);
        gbc.gridx = 1; gbc.gridy = row; paramsPanel.add(comboSpeakers, gbc);
        row++;

        gbc.gridx = 0; gbc.gridy = row; gbc.gridwidth = 2;
        paramsPanel.add(checkMultiBandPerSpeaker, gbc);
        gbc.gridwidth = 1;
        row++;

        gbc.gridx = 0; gbc.gridy = row; paramsPanel.add(new JLabel("Bande de départ :"), gbc);
        gbc.gridx = 1; gbc.gridy = row; paramsPanel.add(comboBandTarget, gbc);
        row++;

        gbc.gridx = 0; gbc.gridy = row; paramsPanel.add(new JLabel("Langue :"), gbc);
        gbc.gridx = 1; gbc.gridy = row; paramsPanel.add(comboLanguage, gbc);
        row++;

        cpuSliderPanel = new JPanel(new BorderLayout(8, 0));
        cpuSliderPanel.setOpaque(false);
        cpuSliderPanel.add(sliderCpuCores, BorderLayout.CENTER);
        cpuSliderPanel.add(labelCpuValue, BorderLayout.EAST);
        gbc.gridx = 0; gbc.gridy = row; paramsPanel.add(labelCpuPrompt, gbc);
        gbc.gridx = 1; gbc.gridy = row; paramsPanel.add(cpuSliderPanel, gbc);
        row++;

        gbc.gridx = 0; gbc.gridy = row; gbc.gridwidth = 2;
        paramsPanel.add(labelEngineHelp, gbc);
        row++;

        gbc.gridx = 0; gbc.gridy = row; gbc.gridwidth = 2;
        paramsPanel.add(checkAutoInject, gbc);

        // Définir l'état initial des éléments selon le moteur actif
        boolean isGladia = comboEngine.getSelectedIndex() == 0;
        labelGladiaKeyPrompt.setVisible(isGladia);
        gladiaKeyRow.setVisible(isGladia);
        labelCpuPrompt.setVisible(!isGladia);
        cpuSliderPanel.setVisible(!isGladia);
        if (isGladia) {
            labelEngineHelp.setText("Gladia AI : Transcription Solaria haute fidélité dans le cloud + alignement phonétique Wav2Vec2 CTC mot par mot.");
        } else {
            labelEngineHelp.setText("Whisper : Exécution 100% locale hors-ligne (modèle Medium direct + alignement & bégaiements Wav2Vec2 CTC).");
        }

        centerPanel.add(paramsPanel);
        centerPanel.add(Box.createVerticalStrut(10));
        centerPanel.add(progressPanel);
        centerPanel.add(Box.createVerticalStrut(10));
        centerPanel.add(resultsPanel);

        mainPanel.add(centerPanel, BorderLayout.CENTER);

        // Boutons
        JPanel buttonsPanel = new JPanel(new BorderLayout());
        JPanel leftButtons = new JPanel(new FlowLayout(FlowLayout.LEFT));
        leftButtons.add(btnCancel);

        JButton btnDashboardBottom = new JButton("Mémoire & Apprentissage IA...");
        btnDashboardBottom.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        btnDashboardBottom.setToolTipText("Ouvrir le tableau de bord d'apprentissage par renforcement et statistiques IA");
        btnDashboardBottom.addActionListener(e -> new LearningDashboardDialog(this).setVisible(true));
        leftButtons.add(btnDashboardBottom);

        JPanel rightButtons = new JPanel(new FlowLayout(FlowLayout.RIGHT));
        rightButtons.add(btnStart);
        rightButtons.add(btnInject);
        rightButtons.add(btnClose);

        buttonsPanel.add(leftButtons, BorderLayout.WEST);
        buttonsPanel.add(rightButtons, BorderLayout.EAST);

        mainPanel.add(buttonsPanel, BorderLayout.SOUTH);

        setContentPane(mainPanel);
    }

    private void setupListeners() {
        setDefaultCloseOperation(DISPOSE_ON_CLOSE);
        addWindowListener(new WindowAdapter() {
            @Override
            public void windowClosing(WindowEvent e) {
                cancelAnalysis();
            }

            @Override
            public void windowClosed(WindowEvent e) {
                cancelAnalysis();
            }
        });

        btnClose.addActionListener(e -> {
            cancelAnalysis();
            dispose();
        });

        btnCancel.addActionListener(e -> cancelAnalysis());

        checkMultiBandPerSpeaker.addActionListener(e -> {
            if (currentSegments != null && !currentSegments.isEmpty()) populateTable(currentSegments);
        });
        comboBandTarget.addActionListener(e -> {
            if (currentSegments != null && !currentSegments.isEmpty()) populateTable(currentSegments);
        });

        btnStart.addActionListener(e -> startAnalysis());

        btnSwapSpeakers.addActionListener(e -> swapSpeakers());
        btnRenameRoles.addActionListener(e -> renameRolesDialog());
        btnAddSpeaker.addActionListener(e -> addSpeakerDialog());

        btnInject.addActionListener(e -> {
            try {
                if (tableResults != null && tableResults.isEditing()) {
                    tableResults.getCellEditor().stopCellEditing();
                }
            } catch (Throwable ignored) {}

            if (isRunning) {
                cancelAnalysis();
            }

            List<SpeechWorkflowService.TranscriptionSegment> toInject =
                    (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;

            if ((toInject == null || toInject.isEmpty()) && tableModel.getRowCount() > 0) {
                toInject = extractSegmentsFromTable();
            }

            if (toInject != null && !toInject.isEmpty()) {
                int targetBand = Math.max(0, comboBandTarget.getSelectedIndex());
                boolean multiBand = checkMultiBandPerSpeaker.isSelected();

                List<SpeechWorkflowService.TranscriptionSegment> finalSegments = new ArrayList<>();
                for (SpeechWorkflowService.TranscriptionSegment s : toInject) {
                    finalSegments.add(s.copy());
                }
                assignDynamicBands(finalSegments, targetBand, timelineBandCount, multiBand);

                // Libérer immédiatement le modal Swing pour débloquer la fenêtre principale
                dispose();

                SwingUtilities.invokeLater(() -> {
                    try {
                        onInjectCallback.accept(finalSegments, targetBand);
                    } catch (Throwable ex) {
                        ex.printStackTrace();
                        JOptionPane.showMessageDialog(parentFrame,
                                "Erreur lors de l'injection dans la bande rythmo :\n" + ex.getMessage(),
                                "Erreur d'injection", JOptionPane.ERROR_MESSAGE);
                    }
                });
            } else {
                JOptionPane.showMessageDialog(this, "Aucune réplique disponible à injecter.", "Information", JOptionPane.WARNING_MESSAGE);
            }
        });
    }

    private void startAnalysis() {
        boolean isGladia = comboEngine != null && comboEngine.getSelectedIndex() == 0;
        if (!isGladia) {
            if (!app.services.DependencyManagerService.isWhisperInstalled()) {
                boolean procede = app.services.DependencyManagerService.demanderInstallationWhisper(this);
                if (!procede && !app.services.DependencyManagerService.isWhisperInstalled()) {
                    return;
                }
            }
        }

        if (videoFile == null || !videoFile.exists()) {
            JOptionPane.showMessageDialog(this, "Aucune vidéo chargée.", "Erreur", JOptionPane.ERROR_MESSAGE);
            return;
        }

        // Sauvegarder la clé Gladia et le moteur
        String gladiaKey = (txtGladiaKey != null) ? txtGladiaKey.getText().trim() : "";
        if (gladiaKey.isBlank()) {
            gladiaKey = app.utils.FileUtils.DEFAULT_GLADIA_KEY;
        }
        app.utils.FileUtils.saveGladiaApiKey(gladiaKey);
        app.utils.FileUtils.saveTranscriptionEngine(isGladia ? "gladia" : "whisper");

        isRunning = true;
        btnStart.setEnabled(false);
        btnCancel.setEnabled(true);
        btnInject.setEnabled(false);
        progressPanel.setVisible(true);
        resultsPanel.setVisible(true);
        tableModel.setRowCount(0);
        liveSegments.clear();
        currentSegments = null;

        startTime = System.currentTimeMillis();
        timer.start();
        customSpeakerNames.clear();
        labelScanSummary.setText("Analyse en cours... Recherche des répliques et des locuteurs...");
        btnSwapSpeakers.setEnabled(false);
        btnRenameRoles.setEnabled(false);
        btnAddSpeaker.setEnabled(false);

        int spkSelection = comboSpeakers.getSelectedIndex();
        int numSpeakers = switch (spkSelection) {
            case 0 -> 0; // Auto-détection (Trouver tous les personnages différents)
            case 1 -> 1; // 1 personne (Solo)
            case 2 -> 2; // 2 personnes (Dialogue)
            case 3 -> 3; // 3 personnes
            case 4 -> 4; // 4 personnes
            case 5 -> 5; // 5 personnes
            case 6 -> 6; // 6 personnes
            case 7 -> 8; // 8 personnes
            default -> 0; // Auto-détection
        };

        String langDisplay = comboLanguage.getSelectedItem().toString();
        String language = langDisplay.replaceAll(".*\\((.+)\\)", "$1");
        app.utils.FileUtils.saveTranscriptionLanguage(language);

        String model = "medium";
        int threads = (sliderCpuCores != null) ? sliderCpuCores.getValue() : Runtime.getRuntime().availableProcessors();
        String device = "auto";

        service.transcribe(videoFile, numSpeakers, language, model, threads, device, (isGladia ? "gladia" : "whisper"), gladiaKey, new SpeechWorkflowService.TranscriptionCallback() {
            @Override
            public void onProgress(int percentage, String message) {
                SwingUtilities.invokeLater(() -> {
                    if (percentage >= 0) {
                        progressBar.setValue(percentage);
                    }
                    progressBar.setString(message);
                    labelStatus.setText(message);
                });
            }

            @Override
            public void onSegmentFound(SpeechWorkflowService.TranscriptionSegment segment) {
                if (segment == null || !SpeechWorkflowService.hasAlphanumeric(segment.getText())
                        || SpeechWorkflowService.isPromptLeakOrHallucination(segment.getText())) {
                    return;
                }
                SwingUtilities.invokeLater(() -> {
                    liveSegments.add(segment);
                    btnInject.setEnabled(true);
                    String durationStr = String.format("%.2fs (%d syl)", segment.getDuration(), segment.getSyllables());
                    int baseBand = comboBandTarget.getSelectedIndex();
                    boolean multiBand = checkMultiBandPerSpeaker.isSelected();
                    assignDynamicBands(liveSegments, baseBand, timelineBandCount, multiBand);
                    int targetBand = (segment.assignedBand >= 0) ? segment.assignedBand : (multiBand ? (baseBand + segment.getSpeakerIndex()) : baseBand);
                    isUpdatingTable = true;
                    try {
                        tableModel.addRow(new Object[]{
                                segment.getId(),
                                formatSpeakerCellDisplay(segment),
                                "Bande " + (targetBand + 1),
                                formatTimecode(segment.getStartSeconds()),
                                formatTimecode(segment.getEndSeconds()),
                                durationStr,
                                formatVersionLabel(segment.selectedVersion),
                                segment.getText(),
                                formatFeedbackDisplay(segment.userFeedback)
                        });
                    } finally {
                        isUpdatingTable = false;
                    }
                    updateScanSummary();
                    // Auto-scroll vers le dernier élément détecté
                    int lastRow = tableModel.getRowCount() - 1;
                    if (lastRow >= 0) {
                        tableResults.scrollRectToVisible(tableResults.getCellRect(lastRow, 0, true));
                    }
                });
            }

            @Override
            public void onComplete(SpeechWorkflowService.TranscriptionResult result) {
                SwingUtilities.invokeLater(() -> {
                    isRunning = false;
                    timer.stop();
                    if (result.segments != null && !result.segments.isEmpty()) {
                        currentSegments = result.segments;
                    } else if (!liveSegments.isEmpty()) {
                        currentSegments = new ArrayList<>(liveSegments);
                    }
                    refreshSpeakerNamesAndTable();
                    int count = currentSegments != null ? currentSegments.size() : tableModel.getRowCount();
                    btnInject.setEnabled(count > 0);
                    btnStart.setEnabled(true);
                    btnCancel.setEnabled(false);
                    progressBar.setValue(100);
                    labelStatus.setText("Terminé ! Scan complet prêt pour révision.");

                    if (checkAutoInject.isSelected() && count > 0) {
                        int targetBand = Math.max(0, comboBandTarget.getSelectedIndex());
                        boolean multiBand = checkMultiBandPerSpeaker.isSelected();
                        List<SpeechWorkflowService.TranscriptionSegment> finalSegments = new ArrayList<>();
                        List<SpeechWorkflowService.TranscriptionSegment> source =
                                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
                        if (source == null || source.isEmpty()) {
                            source = extractSegmentsFromTable();
                        }
                        for (SpeechWorkflowService.TranscriptionSegment s : source) {
                            finalSegments.add(s.copy());
                        }
                        assignDynamicBands(finalSegments, targetBand, timelineBandCount, multiBand);
                        dispose();
                        SwingUtilities.invokeLater(() -> {
                            try {
                                onInjectCallback.accept(finalSegments, targetBand);
                            } catch (Throwable ex) {
                                ex.printStackTrace();
                            }
                        });
                    } else {
                        JOptionPane.showMessageDialog(AutoTranscriptionTestDialog.this,
                                count + " répliques analysées et adaptées pour le doublage !\n\n" +
                                "- Choisissez la version d'adaptation (Synchro, Doublage, Fidèle, Courte) globalement ou par réplique,\n" +
                                "- Modifiez directement le texte ou le personnage dans le tableau (vos préférences sont mémorisées),\n" +
                                "- Survolez une ligne pour comparer les 4 versions, l'émotion et le score qualité.\n\n" +
                                "Cliquez sur 'Injecter dans la bande rythmo' pour valider.",
                                "Scan terminé - Révision & Adaptation disponibles", JOptionPane.INFORMATION_MESSAGE);
                    }
                });
            }

            @Override
            public void onError(String message) {
                SwingUtilities.invokeLater(() -> {
                    isRunning = false;
                    timer.stop();
                    btnStart.setEnabled(true);
                    btnCancel.setEnabled(false);
                    labelStatus.setText("Erreur");
                    List<SpeechWorkflowService.TranscriptionSegment> segs =
                            (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
                    btnInject.setEnabled((segs != null && !segs.isEmpty()) || tableModel.getRowCount() > 0);
                    JOptionPane.showMessageDialog(AutoTranscriptionTestDialog.this,
                            message, "Erreur d'analyse", JOptionPane.ERROR_MESSAGE);
                });
            }
        });
    }

    private void cancelAnalysis() {
        try {
            service.cancel();
        } catch (Throwable ignored) {}
        if (isRunning) {
            isRunning = false;
            timer.stop();
            btnStart.setEnabled(true);
            btnCancel.setEnabled(false);
            labelStatus.setText("Analyse annulée.");
            progressBar.setValue(0);
        }
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        btnInject.setEnabled((segs != null && !segs.isEmpty()) || tableModel.getRowCount() > 0);
    }

    private void updateScanSummary() {
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || segs.isEmpty()) {
            labelScanSummary.setText("Scan : En attente de répliques...");
            btnSwapSpeakers.setEnabled(false);
            btnRenameRoles.setEnabled(false);
            btnAddSpeaker.setEnabled(false);
            return;
        }

        Map<Integer, Integer> countPerSpeaker = new TreeMap<>();
        double avgScore = 0.0;
        List<SpeechWorkflowService.TranscriptionSegment> snapshot = new ArrayList<>(segs);
        for (SpeechWorkflowService.TranscriptionSegment s : snapshot) {
            if (s == null) continue;
            countPerSpeaker.put(s.getSpeakerIndex(), countPerSpeaker.getOrDefault(s.getSpeakerIndex(), 0) + 1);
            avgScore += s.getQualityScore();
        }
        avgScore = snapshot.isEmpty() ? 0.0 : (avgScore / snapshot.size());

        StringBuilder sb = new StringBuilder("Scan : ");
        sb.append(segs.size()).append(" réplique(s) - ");
        sb.append(countPerSpeaker.size()).append(" personnage(s) [QC moy. ").append(String.format("%.0f%%", avgScore)).append("] : ");
        boolean first = true;
        for (Map.Entry<Integer, Integer> entry : countPerSpeaker.entrySet()) {
            if (!first) sb.append(", ");
            int idx = entry.getKey();
            String name = customSpeakerNames.getOrDefault(idx, "Personnage " + (idx + 1));
            sb.append(name).append(" (").append(entry.getValue()).append(")");
            first = false;
        }
        labelScanSummary.setText(sb.toString());

        btnSwapSpeakers.setEnabled(countPerSpeaker.size() >= 2);
        btnRenameRoles.setEnabled(!countPerSpeaker.isEmpty());
        btnAddSpeaker.setEnabled(true);
    }

    private void refreshSpeakerNamesAndTable() {
        isUpdatingTable = true;
        try {
            Set<Integer> allIndices = new TreeSet<>();
            List<SpeechWorkflowService.TranscriptionSegment> segs =
                    (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
            if (segs != null) {
                for (SpeechWorkflowService.TranscriptionSegment s : segs) {
                    allIndices.add(s.getSpeakerIndex());
                }
            }
            allIndices.addAll(customSpeakerNames.keySet());
            if (allIndices.isEmpty()) {
                allIndices.add(0);
                allIndices.add(1);
            } else if (allIndices.size() == 1) {
                allIndices.add(1);
            }

            speakerComboEditor.removeAllItems();
            for (int idx : allIndices) {
                String custom = customSpeakerNames.get(idx);
                if (custom != null && !custom.isBlank()) {
                    speakerComboEditor.addItem(custom + " (Personnage " + (idx + 1) + ")");
                } else {
                    speakerComboEditor.addItem("Personnage " + (idx + 1));
                }
            }

            if (segs != null) {
                for (SpeechWorkflowService.TranscriptionSegment s : segs) {
                    if (customSpeakerNames.containsKey(s.getSpeakerIndex())) {
                        s.customRoleName = customSpeakerNames.get(s.getSpeakerIndex());
                    }
                }
            }

            populateTable(segs);
            updateScanSummary();
        } finally {
            isUpdatingTable = false;
        }
    }

    private void handleSpeakerCellEdited(int row, String selectedValue) {
        if (isUpdatingTable || selectedValue == null) return;
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || row < 0 || row >= segs.size()) return;

        SpeechWorkflowService.TranscriptionSegment seg = segs.get(row);
        int targetIdx = -1;

        Matcher m = Pattern.compile("(?:Personnage|Locuteur)\\s*(\\d+)").matcher(selectedValue);
        if (m.find()) {
            try {
                targetIdx = Integer.parseInt(m.group(1)) - 1;
            } catch (Exception ignored) {}
        } else {
            for (Map.Entry<Integer, String> entry : customSpeakerNames.entrySet()) {
                if (selectedValue.trim().equalsIgnoreCase(entry.getValue().trim())) {
                    targetIdx = entry.getKey();
                    break;
                }
            }
        }

        if (targetIdx >= 0) {
            seg.speaker = String.format("SPEAKER_%02d", targetIdx);
            seg.customRoleName = customSpeakerNames.get(targetIdx);

            int baseBand = comboBandTarget.getSelectedIndex();
            boolean multiBand = checkMultiBandPerSpeaker.isSelected();
            assignDynamicBands(segs, baseBand, timelineBandCount, multiBand);

            isUpdatingTable = true;
            try {
                for (int r = 0; r < segs.size() && r < tableModel.getRowCount(); r++) {
                    SpeechWorkflowService.TranscriptionSegment s = segs.get(r);
                    int b = (s.assignedBand >= 0) ? s.assignedBand : (multiBand ? (baseBand + s.getSpeakerIndex()) : baseBand);
                    tableModel.setValueAt("Bande " + (b + 1), r, 2);
                }
            } finally {
                isUpdatingTable = false;
            }

            updateScanSummary();
        }
    }

    private void handleVersionCellEdited(int row, String selectedVersionLabel) {
        if (isUpdatingTable || selectedVersionLabel == null) return;
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || row < 0 || row >= segs.size()) return;

        SpeechWorkflowService.TranscriptionSegment seg = segs.get(row);
        String prevText = seg.getText();
        seg.selectAdaptationVersion(selectedVersionLabel);
        SpeechWorkflowService.recordUserAdaptationPreference(
                seg.getSourceText(), prevText, seg.getText(), seg.selectedVersion
        );

        isUpdatingTable = true;
        try {
            tableModel.setValueAt(String.format("%.2fs (%d syl)", seg.getDuration(), seg.getSyllables()), row, 5);
            tableModel.setValueAt(formatVersionLabel(seg.selectedVersion), row, 6);
            tableModel.setValueAt(seg.getText(), row, 7);
        } finally {
            isUpdatingTable = false;
        }
    }

    private void handleTextCellEdited(int row, String newText) {
        if (isUpdatingTable || newText == null || newText.isBlank()) return;
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || row < 0 || row >= segs.size()) return;

        SpeechWorkflowService.TranscriptionSegment seg = segs.get(row);
        String prevText = seg.getText();
        seg.text = newText.trim();
        seg.syllables = SpeechWorkflowService.estimateFrenchSyllables(seg.text);
        seg.retimeWordsForUpdatedText();

        SpeechWorkflowService.recordUserAdaptationPreference(
                seg.getSourceText(), prevText, seg.text, seg.selectedVersion
        );
        LearningRewardService.getInstance().recordManualCorrection(seg, prevText, seg.text);
        seg.userFeedback = "corrected";

        isUpdatingTable = true;
        try {
            tableModel.setValueAt(String.format("%.2fs (%d syl)", seg.getDuration(), seg.getSyllables()), row, 5);
            tableModel.setValueAt("✏️ Corrigé", row, 8);
        } finally {
            isUpdatingTable = false;
        }
    }

    private void applyGlobalVersionSelection() {
        if (isUpdatingTable || comboGlobalVersion == null) return;
        Object sel = comboGlobalVersion.getSelectedItem();
        if (sel == null) return;
        String verKey = SpeechWorkflowService.normalizeVersionKey(sel.toString());
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || segs.isEmpty()) return;

        for (SpeechWorkflowService.TranscriptionSegment seg : segs) {
            seg.selectAdaptationVersion(verKey);
        }
        populateTable(segs);
    }

    private static String formatVersionLabel(String versionKey) {
        String norm = SpeechWorkflowService.normalizeVersionKey(versionKey);
        switch (norm) {
            case "fidele":
                return "V1 - Fidèle";
            case "doublage":
                return "V2 - Doublage";
            case "courte":
                return "V4 - Courte";
            default:
                return "V3 - Synchro";
        }
    }

    private String formatSpeakerCellDisplay(SpeechWorkflowService.TranscriptionSegment seg) {
        int spkIdx = seg.getSpeakerIndex();
        String custom = customSpeakerNames.get(spkIdx);
        int confPct = (int) Math.round(Math.max(0.0, Math.min(1.0, seg.getSpeakerConfidence())) * 100.0);
        if (custom != null && !custom.isBlank()) {
            return custom + " (Personnage " + (spkIdx + 1) + ")";
        }
        return seg.getSpeakerDisplayName() + (confPct > 0 ? " [" + confPct + "%]" : "");
    }

    private void swapSpeakers() {
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || segs.isEmpty()) return;

        for (SpeechWorkflowService.TranscriptionSegment seg : segs) {
            int idx = seg.getSpeakerIndex();
            if (idx == 0) {
                seg.speaker = "SPEAKER_01";
                seg.customRoleName = customSpeakerNames.get(1);
            } else if (idx == 1) {
                seg.speaker = "SPEAKER_00";
                seg.customRoleName = customSpeakerNames.get(0);
            }
        }

        String name0 = customSpeakerNames.get(0);
        String name1 = customSpeakerNames.get(1);
        if (name0 != null || name1 != null) {
            if (name1 != null) customSpeakerNames.put(0, name1); else customSpeakerNames.remove(0);
            if (name0 != null) customSpeakerNames.put(1, name0); else customSpeakerNames.remove(1);
        }

        refreshSpeakerNamesAndTable();
        JOptionPane.showMessageDialog(this,
                "Les répliques du Personnage 1 et du Personnage 2 ont été inversées avec succès !",
                "Inversion effectuée", JOptionPane.INFORMATION_MESSAGE);
    }

    private void renameRolesDialog() {
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs == null || segs.isEmpty()) return;

        Set<Integer> activeSpeakers = new TreeSet<>();
        for (SpeechWorkflowService.TranscriptionSegment s : segs) {
            activeSpeakers.add(s.getSpeakerIndex());
        }
        activeSpeakers.addAll(customSpeakerNames.keySet());

        JPanel panel = new JPanel(new GridLayout(0, 2, 8, 8));
        panel.setBorder(BorderFactory.createEmptyBorder(10, 10, 10, 10));

        Map<Integer, JTextField> fields = new HashMap<>();
        for (int idx : activeSpeakers) {
            String currentName = customSpeakerNames.getOrDefault(idx, "Personnage " + (idx + 1));
            panel.add(new JLabel("Personnage " + (idx + 1) + " :"));
            JTextField tf = new JTextField(currentName, 15);
            fields.put(idx, tf);
            panel.add(tf);
        }

        int res = JOptionPane.showConfirmDialog(this, panel,
                "Renommer les personnages / rôles", JOptionPane.OK_CANCEL_OPTION, JOptionPane.PLAIN_MESSAGE);

        if (res == JOptionPane.OK_OPTION) {
            for (Map.Entry<Integer, JTextField> entry : fields.entrySet()) {
                String val = entry.getValue().getText().trim();
                if (!val.isBlank()) {
                    customSpeakerNames.put(entry.getKey(), val);
                }
            }
            refreshSpeakerNamesAndTable();
        }
    }

    private void addSpeakerDialog() {
        String name = JOptionPane.showInputDialog(this,
                "Entrez le nom du nouveau personnage à ajouter :\n(Il sera immédiatement disponible dans la liste déroulante)",
                "Nouveau Personnage", JOptionPane.QUESTION_MESSAGE);
        if (name != null && !name.trim().isBlank()) {
            int nextIdx = getNextSpeakerIndex();
            customSpeakerNames.put(nextIdx, name.trim());
            refreshSpeakerNamesAndTable();
            JOptionPane.showMessageDialog(this,
                    "Personnage '" + name.trim() + "' ajouté (assigné au Personnage " + (nextIdx + 1) + ").\n" +
                    "Vous pouvez maintenant l'attribuer aux répliques dans la colonne 'Locuteur'.",
                    "Personnage ajouté", JOptionPane.INFORMATION_MESSAGE);
        }
    }

    private int getNextSpeakerIndex() {
        int max = -1;
        List<SpeechWorkflowService.TranscriptionSegment> segs =
                (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
        if (segs != null) {
            for (SpeechWorkflowService.TranscriptionSegment s : segs) {
                max = Math.max(max, s.getSpeakerIndex());
            }
        }
        for (int k : customSpeakerNames.keySet()) {
            max = Math.max(max, k);
        }
        return max + 1;
    }

    /**
     * Alloue dynamiquement les bandes de destination :
     * - Ne crée JAMAIS de bande supplémentaire inutilisée (7 personnages qui parlent à > 1s d'intervalle
     *   tiennent tous sur la Bande 1 tout en gardant chacun leur rôle et leur couleur).
     * - Règle de clarté d'enchaînement (1 seconde) :
     *   Si Perso 1 parle puis Perso 2 enchaîne dans un délai <= 1.0s (ou chevauchement), Perso 2 est placé
     *   sur la bande suivante disponible. Dès que le délai avec la réplique précédente dépasse 1.0s (> 1.0s),
     *   on revient automatiquement sur la Bande 1 (baseTargetBand).
     */
    public static final double SPEAKER_SWITCH_BAND_DELAY_SEC = 1.0;

    public static void assignDynamicBands(List<SpeechWorkflowService.TranscriptionSegment> segments,
                                          int baseTargetBand, int currentBandCount, boolean multiBandPerSpeaker) {
        if (segments == null || segments.isEmpty()) return;
        if (multiBandPerSpeaker) {
            for (SpeechWorkflowService.TranscriptionSegment s : segments) {
                if (s != null) {
                    s.assignedBand = baseTargetBand + s.getSpeakerIndex();
                }
            }
            return;
        }

        List<SpeechWorkflowService.TranscriptionSegment> sorted = new ArrayList<>(segments);
        sorted.sort(Comparator.comparingDouble(SpeechWorkflowService.TranscriptionSegment::getStartSeconds));

        Map<Integer, Double> bandLastEndTime = new HashMap<>();
        Map<Integer, Integer> bandLastSpeaker = new HashMap<>();
        int maxAllocatedBand = baseTargetBand;

        int prevSpeaker = -1;
        double prevEnd = -999.0;
        int prevBand = baseTargetBand;

        for (SpeechWorkflowService.TranscriptionSegment seg : sorted) {
            if (seg == null) continue;
            int spk = seg.getSpeakerIndex();
            double s = seg.getStartSeconds();
            double e = Math.max(s + 0.15, seg.getEndSeconds());
            double gapFromPrev = (prevSpeaker >= 0) ? (s - prevEnd) : 999.0;

            int chosenBand = -1;

            // Si le MÊME personnage enchaîne rapidement (<= 1.0s) et que sa bande actuelle est libre,
            // il reste sur sa bande courante pour ne pas sauter de ligne au milieu d'une même prise de parole.
            if (prevSpeaker == spk && gapFromPrev <= SPEAKER_SWITCH_BAND_DELAY_SEC) {
                double lastEndOnPrev = bandLastEndTime.getOrDefault(prevBand, -999.0);
                if (s >= lastEndOnPrev - 0.02) {
                    chosenBand = prevBand;
                }
            }

            // Sinon, on cherche en partant de Bande 1 (baseTargetBand) la première bande disponible :
            // - sans collision physique (s >= lastEnd - 0.02)
            // - respectant la règle de 1.0s : si un AUTRE personnage vient de parler sur cette bande
            //   il y a <= 1.0s, on passe à la bande suivante ; dès que le délai est > 1.0s, Bande 1 est reprise.
            if (chosenBand < 0) {
                for (int b = baseTargetBand; b <= maxAllocatedBand; b++) {
                    double lastEnd = bandLastEndTime.getOrDefault(b, -999.0);
                    int lastSpk = bandLastSpeaker.getOrDefault(b, -1);

                    // 1. Pas de chevauchement physique sur la bande b
                    if (s < lastEnd - 0.02) {
                        continue;
                    }
                    // 2. Si un personnage différent parlait sur cette bande dans un délai <= 1.0s, passer à la bande suivante
                    if (lastSpk >= 0 && lastSpk != spk && (s - lastEnd) <= SPEAKER_SWITCH_BAND_DELAY_SEC) {
                        continue;
                    }
                    // 3. Si changement d'interlocuteur global à <= 1.0s, ne pas rester sur la bande du locuteur précédent
                    if (prevSpeaker >= 0 && prevSpeaker != spk && gapFromPrev <= SPEAKER_SWITCH_BAND_DELAY_SEC && b == prevBand) {
                        continue;
                    }

                    chosenBand = b;
                    break;
                }
            }

            // On ne crée une bande supplémentaire QUE si toutes les bandes existantes sont occupées / dans le délai <= 1s
            if (chosenBand < 0) {
                maxAllocatedBand++;
                chosenBand = maxAllocatedBand;
            }

            seg.assignedBand = chosenBand;
            bandLastEndTime.put(chosenBand, Math.max(e, bandLastEndTime.getOrDefault(chosenBand, -999.0)));
            bandLastSpeaker.put(chosenBand, spk);

            prevSpeaker = spk;
            prevEnd = Math.max(prevEnd, e);
            prevBand = chosenBand;
        }
    }

    private void populateTable(List<SpeechWorkflowService.TranscriptionSegment> segments) {
        isUpdatingTable = true;
        try {
            tableModel.setRowCount(0);
            if (segments == null) return;
            int baseBand = comboBandTarget.getSelectedIndex();
            boolean multiBand = checkMultiBandPerSpeaker.isSelected();
            assignDynamicBands(segments, baseBand, timelineBandCount, multiBand);
            for (SpeechWorkflowService.TranscriptionSegment seg : segments) {
                if (seg == null || !SpeechWorkflowService.hasAlphanumeric(seg.getText())
                        || SpeechWorkflowService.isPromptLeakOrHallucination(seg.getText())) {
                    continue;
                }
                String durationStr = String.format("%.2fs (%d syl)", seg.getDuration(), seg.getSyllables());
                int targetBand = (seg.assignedBand >= 0) ? seg.assignedBand : (multiBand ? (baseBand + seg.getSpeakerIndex()) : baseBand);
                tableModel.addRow(new Object[]{
                        seg.getId(),
                        formatSpeakerCellDisplay(seg),
                        "Bande " + (targetBand + 1),
                        formatTimecode(seg.getStartSeconds()),
                        formatTimecode(seg.getEndSeconds()),
                        durationStr,
                        formatVersionLabel(seg.selectedVersion),
                        seg.getText(),
                        formatFeedbackDisplay(seg.userFeedback)
                });
            }
        } finally {
            isUpdatingTable = false;
        }
        btnInject.setEnabled(tableModel.getRowCount() > 0);
    }

    private List<SpeechWorkflowService.TranscriptionSegment> extractSegmentsFromTable() {
        List<SpeechWorkflowService.TranscriptionSegment> list = new ArrayList<>();
        for (int r = 0; r < tableModel.getRowCount(); r++) {
            try {
                int id = r + 1;
                Object idVal = tableModel.getValueAt(r, 0);
                if (idVal instanceof Number) id = ((Number) idVal).intValue();

                String spkCol = String.valueOf(tableModel.getValueAt(r, 1));
                String startStr = String.valueOf(tableModel.getValueAt(r, 3));
                String endStr = String.valueOf(tableModel.getValueAt(r, 4));
                int txtColIdx = tableModel.getColumnCount() >= 8 ? 7 : 6;
                String txt = String.valueOf(tableModel.getValueAt(r, txtColIdx));

                double sStart = parseTimecode(startStr);
                double sEnd = parseTimecode(endStr);
                if (sEnd <= sStart) sEnd = sStart + 1.0;

                SpeechWorkflowService.TranscriptionSegment seg =
                        new SpeechWorkflowService.TranscriptionSegment(id, "SPEAKER_00", sStart, sEnd, txt);

                Matcher m = Pattern.compile("(?:Personnage|Locuteur)\\s*(\\d+)").matcher(spkCol);
                if (m.find()) {
                    int spkIdx = Math.max(0, Integer.parseInt(m.group(1)) - 1);
                    seg.speaker = String.format("SPEAKER_%02d", spkIdx);
                    if (customSpeakerNames.containsKey(spkIdx)) {
                        seg.customRoleName = customSpeakerNames.get(spkIdx);
                    }
                } else if (!spkCol.isBlank()) {
                    seg.customRoleName = spkCol.replaceAll("\\s*\\[\\d+%\\]$", "").trim();
                }

                list.add(seg);
            } catch (Throwable ignored) {}
        }
        return list;
    }

    private static double parseTimecode(String tc) {
        if (tc == null || tc.isBlank()) return 0.0;
        try {
            String[] parts = tc.trim().split(":");
            if (parts.length == 3) {
                double h = Double.parseDouble(parts[0]);
                double m = Double.parseDouble(parts[1]);
                double s = Double.parseDouble(parts[2].replace(',', '.'));
                return h * 3600.0 + m * 60.0 + s;
            } else if (parts.length == 2) {
                double m = Double.parseDouble(parts[0]);
                double s = Double.parseDouble(parts[1].replace(',', '.'));
                return m * 60.0 + s;
            } else {
                return Double.parseDouble(tc.replace(',', '.'));
            }
        } catch (Exception e) {
            return 0.0;
        }
    }

    private void updateTime() {
        long elapsed = (System.currentTimeMillis() - startTime) / 1000;
        long m = elapsed / 60;
        long s = elapsed % 60;
        labelTime.setText(String.format("Temps écoulé : %02d:%02d", m, s));
    }

    private static String formatTimecode(double seconds) {
        int h = (int) (seconds / 3600);
        int m = (int) ((seconds % 3600) / 60);
        int s = (int) (seconds % 60);
        int ms = (int) ((seconds * 1000) % 1000);
        return String.format("%02d:%02d:%02d.%03d", h, m, s, ms);
    }

    /** Alternating row renderer with rich dubbing & QC tooltip. */
    private static String formatFeedbackDisplay(String userFeedback) {
        if (userFeedback == null || userFeedback.isBlank()) {
            return "👍  👎";
        }
        if ("positive".equalsIgnoreCase(userFeedback)) {
            return "👍 Validé";
        }
        if (userFeedback.startsWith("negative:")) {
            return "👎 " + userFeedback.substring(9);
        }
        if ("corrected".equalsIgnoreCase(userFeedback)) {
            return "✏️ Corrigé";
        }
        return "👍  👎";
    }

    private void handlePositiveFeedback(int row, SpeechWorkflowService.TranscriptionSegment seg) {
        LearningRewardService.getInstance().recordPositiveReward(seg);
        seg.userFeedback = "positive";
        isUpdatingTable = true;
        try {
            tableModel.setValueAt("👍 Validé", row, 8);
        } finally {
            isUpdatingTable = false;
        }
    }

    private void handleNegativeFeedback(int row, SpeechWorkflowService.TranscriptionSegment seg) {
        JComboBox<String> comboCat = new JComboBox<>(LearningRewardService.ERROR_CATEGORIES);
        comboCat.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        if (seg.getSourceText() != null && !seg.getSourceText().isBlank()) {
            comboCat.setSelectedItem("Mauvaise traduction");
        } else {
            comboCat.setSelectedItem("Mauvais mot détecté");
        }

        JTextField txtComment = new JTextField(24);
        txtComment.setFont(new Font("Segoe UI", Font.PLAIN, 12));

        JPanel form = new JPanel(new GridLayout(4, 1, 4, 4));
        form.add(new JLabel("Type d'erreur constatée sur la réplique #" + seg.getId() + " :"));
        form.add(comboCat);
        form.add(new JLabel("Commentaire / Précision (facultatif) :"));
        form.add(txtComment);

        int res = JOptionPane.showConfirmDialog(
                this,
                form,
                "Signalement d'erreur — Réplique #" + seg.getId(),
                JOptionPane.OK_CANCEL_OPTION,
                JOptionPane.PLAIN_MESSAGE
        );

        if (res == JOptionPane.OK_OPTION) {
            String chosenCat = (String) comboCat.getSelectedItem();
            String comment = txtComment.getText().trim();
            LearningRewardService.getInstance().recordNegativeReward(seg, chosenCat, comment);
            seg.userFeedback = "negative:" + chosenCat;
            isUpdatingTable = true;
            try {
                tableModel.setValueAt("👎 " + chosenCat, row, 8);
            } finally {
                isUpdatingTable = false;
            }
        }
    }

    private class AlternateRowRenderer extends DefaultTableCellRenderer {
        @Override
        public Component getTableCellRendererComponent(JTable table, Object value,
                                                       boolean isSelected, boolean hasFocus,
                                                       int row, int column) {
            Component c = super.getTableCellRendererComponent(table, value, isSelected, hasFocus, row, column);
            if (!isSelected) {
                c.setBackground(row % 2 == 0 ? new Color(0xF7, 0xF7, 0xF7) : Color.WHITE);
                c.setForeground(Color.BLACK);
            }
            if (c instanceof JComponent) {
                List<SpeechWorkflowService.TranscriptionSegment> segs =
                        (currentSegments != null && !currentSegments.isEmpty()) ? currentSegments : liveSegments;
                if (segs != null && row >= 0 && row < segs.size()) {
                    SpeechWorkflowService.TranscriptionSegment seg = segs.get(row);
                    StringBuilder tip = new StringBuilder("<html><b>Réplique #").append(seg.getId()).append("</b>");
                    tip.append(" — ").append(seg.getSpeakerDisplayName())
                       .append(String.format(" (Confiance : %.0f%%)", seg.getSpeakerConfidence() * 100.0));
                    tip.append(" — Émotion : <b>").append(seg.getEmotion()).append("</b>");
                    tip.append(" — Score QC : <b>").append(String.format("%.0f/100", seg.getQualityScore())).append("</b><br>");
                    if (seg.getSourceText() != null && !seg.getSourceText().isBlank()) {
                        tip.append("<i>VO : ").append(seg.getSourceText()).append("</i><br>");
                    }
                    tip.append("• <b>V1 Fidèle :</b> ").append(seg.getAdaptationForVersion("fidele")).append("<br>");
                    tip.append("• <b>V2 Doublage :</b> ").append(seg.getAdaptationForVersion("doublage")).append("<br>");
                    tip.append("• <b>V3 Synchro :</b> ").append(seg.getAdaptationForVersion("synchro")).append("<br>");
                    tip.append("• <b>V4 Courte :</b> ").append(seg.getAdaptationForVersion("courte"));
                    tip.append("</html>");
                    ((JComponent) c).setToolTipText(tip.toString());
                }
            }
            if (column == 8) {
                ((JLabel) c).setHorizontalAlignment(SwingConstants.CENTER);
                String valStr = value != null ? value.toString() : "";
                if (valStr.contains("Validé")) {
                    c.setForeground(new Color(34, 139, 34));
                } else if (valStr.contains("👎")) {
                    c.setForeground(new Color(205, 92, 92));
                } else if (valStr.contains("Corrigé")) {
                    c.setForeground(new Color(147, 112, 219));
                } else {
                    c.setForeground(Color.DARK_GRAY);
                }
                ((JComponent) c).setToolTipText("Cliquez sur 👍 (gauche) pour valider ou 👎 (droite) pour signaler une erreur");
            }
            return c;
        }
    }
}
