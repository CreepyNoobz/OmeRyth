package app.ui;

/**
 * Représente un segment de texte (réplique ou portion de dialogue) sur la bande rythmo.
 * 
 * Chaque TextItem est ancré à une coordonnée temporelle 'x' (en coordonnées monde)
 * sur une piste/bande spécifique, et peut être associé à un comédien/personnage ('role').
 */
public class TextItem {

    /** Contenu textuel de la réplique ou du fragment */
    public String text;

    /** Coordonnée horizontale temporelle (en pixels monde) */
    public int x;

    /** Indice de la piste (bande) sur laquelle repose le texte (0 = première bande) */
    public int band;

    /** Mise en cache de la largeur calculée pour optimiser le rendu à 60 FPS */
    public double cachedWidth;

    /** Code clavier associé pour déclenchement rapide (optionnel) */
    public int keyCode = -1;

    /** Rôle / personnage assigné à cette réplique (couleur, nom du comédien) */
    public Role role = null;

    /** Métadonnées d'adaptation doublage (Section 9 — Bande Rythmo) */
    public String sourceText = null;
    public String emotion = null;
    public int syllables = 0;
    public double speakerConfidence = 0.0;
    public String selectedVersion = null;
    public String versionFidele = null;
    public String versionDoublage = null;
    public String versionSynchro = null;
    public String versionCourte = null;
    public double qualityScore = 0.0;

    public TextItem(String text, int x, int band) {
        this.text = text;
        this.x = x;
        this.band = band;
    }
}
