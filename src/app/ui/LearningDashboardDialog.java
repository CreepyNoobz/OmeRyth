package app.ui;

import app.services.LearningRewardService;

import javax.swing.*;
import javax.swing.border.EmptyBorder;
import javax.swing.table.DefaultTableCellRenderer;
import javax.swing.table.DefaultTableModel;
import java.awt.*;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Tableau de bord d'apprentissage par renforcement et visualisation de la mémoire IA.
 * Présente les scores de qualité des 6 composants, la répartition des erreurs parmi
 * les 13 catégories, ainsi que les règles lexicales et exemples de doublage appris.
 */
public class LearningDashboardDialog extends JDialog {

    private final LearningRewardService service = LearningRewardService.getInstance();

    private JLabel lblPositive;
    private JLabel lblNegative;
    private JLabel lblSatisfaction;
    private JLabel lblCorrections;

    private JProgressBar barStt;
    private JProgressBar barTrad;
    private JProgressBar barDoub;
    private JProgressBar barSeg;
    private JProgressBar barDiar;
    private JProgressBar barSync;

    private DefaultTableModel errorsTableModel;
    private DefaultTableModel replacementsTableModel;
    private DefaultTableModel referencesTableModel;

    public LearningDashboardDialog(Window owner) {
        super(owner, "Tableau de Bord — Apprentissage & Mémoire IA", ModalityType.APPLICATION_MODAL);
        setSize(820, 640);
        setLocationRelativeTo(owner);
        initComponents();
        refreshData();
    }

    private void initComponents() {
        JPanel contentPane = new JPanel(new BorderLayout(10, 10));
        contentPane.setBorder(new EmptyBorder(14, 16, 14, 16));

        // ── 1. HEADER ──
        JPanel headerPanel = new JPanel(new GridLayout(2, 1, 0, 4));
        JLabel titleLabel = new JLabel("Système d'Apprentissage par Récompense & Mémoire Locale IA");
        titleLabel.setFont(new Font("Segoe UI", Font.BOLD, 15));
        JLabel subtitleLabel = new JLabel("Visualisation des validations utilisateurs, scores des 6 composants et corrections appliquées.");
        subtitleLabel.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        subtitleLabel.setForeground(new Color(100, 100, 100));
        headerPanel.add(titleLabel);
        headerPanel.add(subtitleLabel);
        contentPane.add(headerPanel, BorderLayout.NORTH);

        // ── 2. CENTRE ──
        JPanel centerPanel = new JPanel();
        centerPanel.setLayout(new BoxLayout(centerPanel, BoxLayout.Y_AXIS));

        // KPI Summary Cards
        JPanel kpiPanel = new JPanel(new GridLayout(1, 4, 10, 0));
        kpiPanel.setMaximumSize(new Dimension(Integer.MAX_VALUE, 70));
        kpiPanel.setPreferredSize(new Dimension(780, 70));

        lblPositive = new JLabel("0", SwingConstants.CENTER);
        lblNegative = new JLabel("0", SwingConstants.CENTER);
        lblSatisfaction = new JLabel("100%", SwingConstants.CENTER);
        lblCorrections = new JLabel("0", SwingConstants.CENTER);

        kpiPanel.add(createKpiCard("👍 Validations", lblPositive, new Color(34, 139, 34)));
        kpiPanel.add(createKpiCard("👎 Signalements", lblNegative, new Color(205, 92, 92)));
        kpiPanel.add(createKpiCard("Satisfaction", lblSatisfaction, new Color(30, 144, 255)));
        kpiPanel.add(createKpiCard("Corrections", lblCorrections, new Color(147, 112, 219)));
        centerPanel.add(kpiPanel);
        centerPanel.add(Box.createVerticalStrut(12));

        // Gauges des 6 Composants
        JPanel gaugesPanel = new JPanel(new GridLayout(3, 2, 14, 8));
        gaugesPanel.setBorder(BorderFactory.createTitledBorder("Scores de Fiabilité par Composant"));
        gaugesPanel.setMaximumSize(new Dimension(Integer.MAX_VALUE, 130));
        gaugesPanel.setPreferredSize(new Dimension(780, 130));

        barStt = createProgressBar();
        barTrad = createProgressBar();
        barDoub = createProgressBar();
        barSeg = createProgressBar();
        barDiar = createProgressBar();
        barSync = createProgressBar();

        gaugesPanel.add(createGaugeRow("Reconnaissance Vocale (STT) :", barStt));
        gaugesPanel.add(createGaugeRow("Traduction Automatique :", barTrad));
        gaugesPanel.add(createGaugeRow("Adaptation Doublage & Labiale :", barDoub));
        gaugesPanel.add(createGaugeRow("Segmentation Rythmique :", barSeg));
        gaugesPanel.add(createGaugeRow("Diarisation (Locuteurs) :", barDiar));
        gaugesPanel.add(createGaugeRow("Synchronisation Temporelle :", barSync));
        centerPanel.add(gaugesPanel);
        centerPanel.add(Box.createVerticalStrut(12));

        // Onglets détaillés
        JTabbedPane tabbedPane = new JTabbedPane();
        tabbedPane.setFont(new Font("Segoe UI", Font.PLAIN, 12));

        // Tab 1 : Catégories d'erreurs
        errorsTableModel = new DefaultTableModel(new String[]{"Catégorie d'Erreur", "Signalements", "Part des Signalements", "Composant Impacté"}, 0) {
            @Override public boolean isCellEditable(int r, int c) { return false; }
        };
        JTable tableErrors = new JTable(errorsTableModel);
        tableErrors.getColumnModel().getColumn(0).setPreferredWidth(230);
        tableErrors.getColumnModel().getColumn(1).setPreferredWidth(90);
        tableErrors.getColumnModel().getColumn(2).setPreferredWidth(130);
        tableErrors.getColumnModel().getColumn(3).setPreferredWidth(170);
        tabbedPane.addTab("Catégories d'Erreurs (13)", new JScrollPane(tableErrors));

        // Tab 2 : Remplacements appris
        replacementsTableModel = new DefaultTableModel(new String[]{"Terme Original", "Remplacement Validé", "Contexte", "Occurrences", "Confiance"}, 0) {
            @Override public boolean isCellEditable(int r, int c) { return false; }
        };
        JTable tableReplacements = new JTable(replacementsTableModel);
        tableReplacements.getColumnModel().getColumn(0).setPreferredWidth(180);
        tableReplacements.getColumnModel().getColumn(1).setPreferredWidth(180);
        tableReplacements.getColumnModel().getColumn(2).setPreferredWidth(90);
        tableReplacements.getColumnModel().getColumn(3).setPreferredWidth(80);
        tableReplacements.getColumnModel().getColumn(4).setPreferredWidth(80);
        tabbedPane.addTab("Règles & Remplacements Appris", new JScrollPane(tableReplacements));

        // Tab 3 : Exemples de référence
        referencesTableModel = new DefaultTableModel(new String[]{"Source Anglaise", "Original FR", "Correction Validée", "Version", "Date"}, 0) {
            @Override public boolean isCellEditable(int r, int c) { return false; }
        };
        JTable tableReferences = new JTable(referencesTableModel);
        tableReferences.getColumnModel().getColumn(0).setPreferredWidth(180);
        tableReferences.getColumnModel().getColumn(1).setPreferredWidth(180);
        tableReferences.getColumnModel().getColumn(2).setPreferredWidth(200);
        tableReferences.getColumnModel().getColumn(3).setPreferredWidth(70);
        tableReferences.getColumnModel().getColumn(4).setPreferredWidth(110);
        tabbedPane.addTab("Exemples de Référence", new JScrollPane(tableReferences));

        centerPanel.add(tabbedPane);
        contentPane.add(centerPanel, BorderLayout.CENTER);

        // ── 3. BOUTONS BAS ──
        JPanel bottomPanel = new JPanel(new BorderLayout());
        JButton btnReset = new JButton("Réinitialiser la mémoire");
        btnReset.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        btnReset.setForeground(new Color(180, 50, 50));
        btnReset.addActionListener(e -> {
            int resp = JOptionPane.showConfirmDialog(
                    this,
                    "Êtes-vous sûr de vouloir réinitialiser la mémoire d'apprentissage locale ?\nToutes les statistiques et corrections personnalisées seront remises à zéro.",
                    "Confirmation de réinitialisation",
                    JOptionPane.YES_NO_OPTION,
                    JOptionPane.WARNING_MESSAGE
            );
            if (resp == JOptionPane.YES_OPTION) {
                service.resetMemory();
                refreshData();
                JOptionPane.showMessageDialog(this, "Mémoire locale réinitialisée avec succès !", "Information", JOptionPane.INFORMATION_MESSAGE);
            }
        });

        JButton btnClose = new JButton("Fermer");
        btnClose.setFont(new Font("Segoe UI", Font.PLAIN, 12));
        btnClose.addActionListener(e -> dispose());

        bottomPanel.add(btnReset, BorderLayout.WEST);
        bottomPanel.add(btnClose, BorderLayout.EAST);
        contentPane.add(bottomPanel, BorderLayout.SOUTH);

        setContentPane(contentPane);
    }

    private JPanel createKpiCard(String title, JLabel valueLabel, Color valColor) {
        JPanel p = new JPanel(new GridLayout(2, 1, 0, 2));
        p.setBorder(BorderFactory.createCompoundBorder(
                BorderFactory.createLineBorder(new Color(220, 220, 220), 1),
                new EmptyBorder(6, 6, 6, 6)
        ));
        p.setBackground(new Color(250, 250, 252));

        JLabel t = new JLabel(title, SwingConstants.CENTER);
        t.setFont(new Font("Segoe UI", Font.PLAIN, 11));
        t.setForeground(new Color(110, 110, 110));

        valueLabel.setFont(new Font("Segoe UI", Font.BOLD, 17));
        valueLabel.setForeground(valColor);

        p.add(t);
        p.add(valueLabel);
        return p;
    }

    private JPanel createGaugeRow(String label, JProgressBar bar) {
        JPanel p = new JPanel(new BorderLayout(8, 0));
        JLabel l = new JLabel(label);
        l.setPreferredSize(new Dimension(190, 22));
        l.setFont(new Font("Segoe UI", Font.PLAIN, 11));
        p.add(l, BorderLayout.WEST);
        p.add(bar, BorderLayout.CENTER);
        return p;
    }

    private JProgressBar createProgressBar() {
        JProgressBar bar = new JProgressBar(0, 100);
        bar.setStringPainted(true);
        bar.setFont(new Font("Segoe UI", Font.BOLD, 10));
        bar.setPreferredSize(new Dimension(140, 18));
        return bar;
    }

    private void updateProgressBar(JProgressBar bar, double score) {
        int val = (int) Math.round(score);
        bar.setValue(val);
        bar.setString(String.format(Locale.US, "%.1f %%", score));
        if (score >= 85.0) {
            bar.setForeground(new Color(40, 167, 69)); // Vert
        } else if (score >= 70.0) {
            bar.setForeground(new Color(255, 140, 0)); // Orange
        } else {
            bar.setForeground(new Color(220, 53, 69)); // Rouge
        }
    }

    public void refreshData() {
        service.loadMemory();

        Map<String, Integer> totals = service.getTotals();
        int pos = totals.getOrDefault("positive_rewards", 0);
        int neg = totals.getOrDefault("negative_rewards", 0);
        int corr = totals.getOrDefault("manual_corrections", 0);
        double sat = service.getSatisfactionRate();

        lblPositive.setText(String.valueOf(pos));
        lblNegative.setText(String.valueOf(neg));
        lblSatisfaction.setText(String.format(Locale.US, "%.1f %%", sat));
        lblCorrections.setText(String.valueOf(corr));

        Map<String, Double> scores = service.getComponentScores();
        updateProgressBar(barStt, scores.getOrDefault(LearningRewardService.COMP_STT, 92.0));
        updateProgressBar(barTrad, scores.getOrDefault(LearningRewardService.COMP_TRAD, 88.5));
        updateProgressBar(barDoub, scores.getOrDefault(LearningRewardService.COMP_DOUB, 90.0));
        updateProgressBar(barSeg, scores.getOrDefault(LearningRewardService.COMP_SEG, 86.0));
        updateProgressBar(barDiar, scores.getOrDefault(LearningRewardService.COMP_DIAR, 94.0));
        updateProgressBar(barSync, scores.getOrDefault(LearningRewardService.COMP_SYNC, 89.0));

        // Tab 1 : Catégories
        errorsTableModel.setRowCount(0);
        Map<String, Integer> errs = service.getErrorCategories();
        int totalErr = Math.max(1, neg);
        for (String cat : LearningRewardService.ERROR_CATEGORIES) {
            int cnt = errs.getOrDefault(cat, 0);
            double pct = (cnt * 100.0) / totalErr;
            String compName = mapCategoryToComponent(cat);
            errorsTableModel.addRow(new Object[]{
                    cat,
                    cnt + " fois",
                    neg > 0 ? String.format(Locale.US, "%.1f %%", pct) : "0.0 %",
                    compName
            });
        }

        // Tab 2 : Remplacements
        replacementsTableModel.setRowCount(0);
        List<Map<String, String>> reps = service.getLearnedReplacements();
        for (Map<String, String> r : reps) {
            replacementsTableModel.addRow(new Object[]{
                    r.getOrDefault("original", ""),
                    r.getOrDefault("replacement", ""),
                    r.getOrDefault("context", "en->fr"),
                    r.getOrDefault("count", "1") + " fois",
                    r.getOrDefault("confidence", "0.85")
            });
        }

        // Tab 3 : Exemples de référence
        referencesTableModel.setRowCount(0);
        List<Map<String, String>> refs = service.getReferenceExamples();
        for (Map<String, String> ref : refs) {
            referencesTableModel.addRow(new Object[]{
                    ref.getOrDefault("source_en", "—"),
                    ref.getOrDefault("original_fr", ""),
                    ref.getOrDefault("target_fr", ""),
                    ref.getOrDefault("context", "doublage"),
                    ref.getOrDefault("timestamp", "").replace("T", " ").replace("Z", "")
            });
        }
    }

    private static String mapCategoryToComponent(String cat) {
        String c = cat.toLowerCase(Locale.ROOT);
        if (c.contains("mot") || c.contains("retranscrite") || c.contains("inventée") || c.contains("manquante")) {
            return "Reconnaissance vocale (STT)";
        }
        if (c.contains("traduction") || c.contains("longue") || c.contains("courte")) {
            return "Traduction EN → FR";
        }
        if (c.contains("doublage")) {
            return "Adaptation doublage & labiale";
        }
        if (c.contains("segmentation")) {
            return "Segmentation rythmique";
        }
        if (c.contains("personnage")) {
            return "Diarisation (Locuteurs)";
        }
        if (c.contains("timestamp")) {
            return "Synchronisation temporelle";
        }
        return "Global / Ponctuation";
    }
}
