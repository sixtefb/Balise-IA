"""Génération du rapport d'audit en PDF (téléchargeable depuis l'interface web).

Choix : `fpdf2`, pur Python, sans dépendance système (contrairement à une
conversion HTML->PDF via WeasyPrint, qui nécessite Pango/Cairo, absents de
l'environnement de déploiement actuel - voir la discussion produit). Les
graphiques (barres, histogrammes de distribution) sont dessinés directement
avec les primitives de dessin de `fpdf2` (rect/polygon/line), en reprenant la
même logique que `static/app.js`, pour rester cohérent avec le rapport web
plutôt que d'ajouter une seconde façon de représenter les mêmes chiffres.

Habillage : identité Balise IA. Mêmes couleurs que `static/styles.css`, une
seule famille de caractères (Archivo, licence OFL, fichiers embarqués dans
`balise/report/fonts/`), et les mêmes formes de statut que l'interface.
L'orange est réservé à ce qui dépasse la norme et au triangle du haut du logo.

Ce module ne fait AUCUN calcul : il met en forme le dictionnaire produit par
`balise.pipeline.audit_to_dict`, chiffres inchangés.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from fontTools.ttLib import TTFont
from fpdf import FPDF
from fpdf.enums import MethodReturnValue, XPos, YPos

# Mêmes valeurs que :root dans static/styles.css.
BLEU_NUIT = (16, 40, 74)
ORANGE = (255, 90, 31)
ORANGE_TEXTE = (194, 63, 8)  # le même message, en texte sur fond clair (lisibilité)
BLANC = (255, 255, 255)
BLEU_PALE = (238, 242, 247)
BORDURE = (213, 221, 232)
GRIS_BLEU = (86, 103, 127)
GRIS_BLEU_CLAIR = (157, 176, 204)  # textes secondaires sur fond bleu nuit

STATUTS = {
    "alerte": "Alerte",
    "a_surveiller": "À surveiller",
    "conforme": "Conforme",
    "efficient": "Efficient",
    "donnee_absente": "Donnée indisponible",
}
# Seuls ces deux statuts allument l'orange : le poste dépasse la norme.
AU_DESSUS = ("alerte", "a_surveiller")

# Libellés courts de la grille de couverture (mêmes mots que static/app.js).
LIBELLES_COURTS = {
    "charges_de_fonctionnement": "Fonctionnement",
    "charges_de_personnel": "Personnel",
    "achats_et_charges_externes": "Achats externes",
    "depenses_d_equipement": "Équipement",
    "encours_de_dette": "Dette",
    "subventions_associations": "Associations",
    "entretien": "Entretien",
}

# Zones de l'échelle du score, reprises de balise.scoring._verdict.
VERDICTS = (("Alerte", 0, 45, "moins de 45"), ("Vigilance", 45, 70, "45 à 69"), ("Efficace", 70, 100, "70 et plus"))

ENTRETIEN_NOTE = (
    "Entretien : affiché à titre d'information, n'entre pas dans le score. Source différente des 6 autres "
    "postes : cumul des marchés publics DECP notifiés (voirie, espaces verts, bâtiments, nettoyage), pas une "
    "dépense annuelle. Donnée absente pour plus de la moitié des communes, et montants déclarés souvent égaux "
    "au plafond d'un accord-cadre, voire erronés."
)

PAGE_W = 210.0
PAGE_H = 297.0
MARGIN = 16.0
CONTENT_W = PAGE_W - 2 * MARGIN
DROITE = PAGE_W - MARGIN
HAUT = 30.0  # début du contenu, sous l'en-tête
BAS = 277.0  # fin du contenu, au-dessus du pied de page

PT = 25.4 / 72  # millimètres par point typographique
CAPITALE = 0.686  # hauteur des capitales et des chiffres d'Archivo, en fraction du corps

FONTS_DIR = Path(__file__).with_name("fonts")
POLICE_TITRE = FONTS_DIR / "Archivo-ExpandedExtraBold.ttf"


@lru_cache(maxsize=1)
def _caracteres_couverts() -> frozenset[int]:
    return frozenset(TTFont(FONTS_DIR / "Archivo-Regular.ttf").getBestCmap())


@lru_cache(maxsize=1)
def _marges_chiffres() -> dict[str, float]:
    """Blanc à gauche de chaque chiffre, en fraction du corps : le très grand score s'aligne au trait près."""
    police = TTFont(FONTS_DIR / "Archivo-SemiBold.ttf")
    return {c: police["glyf"][police.getBestCmap()[ord(c)]].xMin / 1000 for c in "0123456789"}


@lru_cache(maxsize=1)
def _crenage_titres() -> dict[str, int]:
    """Paires de crénage des capitales dans la police des titres, en millièmes de cadratin.

    fpdf2 ne crène que si l'extension compilée `uharfbuzz` est installée. Or
    un « LT » ou un « AT » non crénés se voient en grand sur la couverture :
    on lit donc les paires directement dans la police.
    """
    police = TTFont(POLICE_TITRE)
    glyphes = {nom: chr(code) for code, nom in police.getBestCmap().items() if chr(code) in "-’ " or chr(code).isupper()}
    paires: dict[str, int] = {}
    for lookup in police["GPOS"].table.LookupList.Lookup:
        for table in lookup.SubTable:
            for i, gauche in enumerate(table.Coverage.glyphs):
                if gauche not in glyphes:
                    continue
                if table.Format == 1:  # paires nommées une par une : prioritaires
                    valeurs = {r.SecondGlyph: r.Value1 for r in table.PairSet[i].PairValueRecord if r.SecondGlyph in glyphes}
                else:  # paires par classes de lettres
                    rangee = table.Class1Record[table.ClassDef1.classDefs.get(gauche, 0)].Class2Record
                    valeurs = {g: rangee[table.ClassDef2.classDefs.get(g, 0)].Value1 for g in glyphes}
                for droite, valeur in valeurs.items():
                    paires.setdefault(glyphes[gauche] + glyphes[droite], getattr(valeur, "XAdvance", 0) or 0)
    return {paire: k for paire, k in paires.items() if k}


def _typo(text: str) -> str:
    """Apostrophe typographique et espaces insécables, à l'affichage seulement (donnée inchangée)."""
    text = re.sub(r"(?<=[^\W\d_])'(?=[^\W\d_])", "’", text)
    return re.sub(r"(?<=\d) (?=\d{3}(?!\d))| (?=[:;?!%»])|(?<=«) ", "\u00a0", text)


def _fmt_nombre(v: float) -> str:
    return f"{round(v):,}".replace(",", "\u00a0").replace("-", "−")


def _fmt_eur(v: float | None) -> str:
    return "n/d" if v is None else f"{_fmt_nombre(v)}\u00a0€"


def _fmt_pct(v: float | None) -> str:
    if v is None:
        return "n/d"
    pct = round(v * 100)
    return f"{'+' if pct >= 0 else '−'}{_fmt_nombre(abs(pct))}\u00a0%"


def _fmt_pop(v: float | None) -> str:
    return "n/d" if v is None else f"{_fmt_nombre(v)}\u00a0hab."


def _fmt_taux(v: float | None) -> str:
    return "n/d" if v is None else f"{v * 100:.1f}\u00a0%".replace(".", ",").replace("-", "−")


def _fmt_annees(v: float | None) -> str:
    if v is None:
        return "n/d"
    return f"{v:.1f}\u00a0an{'s' if v >= 2 else ''}".replace(".", ",")


def _fmt_short_date(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return iso


def _format_freshness_line(freshness: dict | None) -> str | None:
    """Ligne de fraîcheur des données (mêmes libellés que static/app.js::buildFreshnessLine)."""
    if not freshness:
        return None
    parts = []
    if freshness.get("ofgl"):
        parts.append(f"comptes OFGL récupérés le {_fmt_short_date(freshness['ofgl'])}")
    if freshness.get("decp_marches"):
        parts.append(f"marchés DECP récupérés le {_fmt_short_date(freshness['decp_marches'])}")
    if freshness.get("decp_entretien"):
        parts.append(f"poste « Entretien » récupéré le {_fmt_short_date(freshness['decp_entretien'])}")
    if not parts:
        return None
    return "Fraîcheur des données : " + ", ".join(parts) + "."


class _ReportPDF(FPDF):
    def __init__(self, commune_nom: str, exercice: int | None = None):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.add_font("Archivo", "", FONTS_DIR / "Archivo-Regular.ttf")
        self.add_font("Archivo", "B", FONTS_DIR / "Archivo-SemiBold.ttf")
        self.add_font("ArchivoTitre", "", POLICE_TITRE)
        self._entete = commune_nom + (f", exercice {exercice}" if exercice else "")
        self._bandeau = 0.0  # hauteur du bandeau bleu nuit en haut de la page à venir (0 : aucun)
        self.set_auto_page_break(auto=True, margin=PAGE_H - BAS)
        self.set_margins(MARGIN, HAUT, MARGIN)
        self.c_margin = 0  # le texte courant s'aligne sur les titres et les formes
        self.alias_nb_pages()
        self.set_title(f"Balise IA, rapport d’audit : {commune_nom}")
        self.set_lang("fr-FR")

    def normalize_text(self, text: str) -> str:
        # Certains libellés DECP contiennent des caractères mal encodés en amont
        # (source ouverte, pas de contrôle possible) qui n'existent pas dans la
        # police : on les remplace par "?" plutôt que de laisser un trou. Aucune
        # valeur numérique n'est concernée, uniquement l'affichage de texte libre.
        text = unicodedata.normalize("NFC", text)
        text = text.replace("\u202f", "\u00a0").replace("\u2011", "-").replace("\t", " ")
        couverts = _caracteres_couverts()
        return "".join(c if ord(c) in couverts or c in "\r\n" else "?" for c in text)

    # ---- En-tête et pied de page ----

    def header(self) -> None:
        if self.page_no() == 1:
            return  # couverture : voir _cover_page
        nuit = self._bandeau > 0
        if nuit:
            self.aplat(0, 0, PAGE_W, self._bandeau, BLEU_NUIT)
        self.logo(MARGIN, 11, 7, nuit)
        self.police(9, GRIS_BLEU_CLAIR if nuit else GRIS_BLEU)
        self.ligne(DROITE, 15.6, self._entete, "R")
        if not nuit:
            self.aplat(MARGIN, 21.8, CONTENT_W, 0.2, BORDURE)
        self.set_y(HAUT)

    def footer(self) -> None:
        if self.page_no() == 1:
            return
        self.set_y(-14)
        self.police(9, GRIS_BLEU)
        self.cell(0, 5, f"Page {self.page_no()}/{{nb}}", align="C")

    # ---- Texte ----

    def police(self, taille: float, couleur, graisse: str = "") -> None:
        """"" : texte (400). "B" : libellés et chiffres (600). "T" : titres (800, élargi)."""
        self.set_font(*(("ArchivoTitre", "") if graisse == "T" else ("Archivo", graisse)), taille)
        self.set_text_color(*couleur)

    def ligne(self, x: float, y: float, text: str, align: str = "L") -> None:
        """Écrit une ligne dont `y` est la ligne de base et `x` le bord gauche (L), le centre (C) ou le bord droit (R)."""
        text = self.normalize_text(_typo(text))
        decalage = {"L": 0.0, "C": 0.5, "R": 1.0}[align]
        self.text(x - self.get_string_width(text) * decalage, y, text)

    def paragraphe(self, text: str, taille: float = 10, couleur=BLEU_NUIT, interligne: float = 5.2,
                   x: float = MARGIN, w: float = CONTENT_W, graisse: str = "") -> None:
        """Texte courant à partir de la position verticale courante, aligné à gauche."""
        self.police(taille, couleur, graisse)
        self.set_x(x)
        self.multi_cell(w, interligne, _typo(text), align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def hauteur(self, text: str, taille: float, interligne: float, w: float, graisse: str = "") -> float:
        self.police(taille, BLEU_NUIT, graisse)
        lignes = self.multi_cell(w, interligne, _typo(text), align="L", dry_run=True, output=MethodReturnValue.LINES)
        return len(lignes) * interligne

    def largeur_titre(self, text: str, taille: float) -> float:
        text = self.normalize_text(_typo(text)).upper()
        self.police(taille, BLEU_NUIT, "T")
        creneaux = sum(_crenage_titres().get(a + b, 0) for a, b in zip(text, text[1:]))
        return self.get_string_width(text) + creneaux * taille * PT / 1000

    def titre(self, x: float, y: float, text: str, taille: float, couleur=BLEU_NUIT) -> None:
        """Titre en capitales, crénage compris. `y` est la ligne de base."""
        text = self.normalize_text(_typo(text)).upper()
        self.police(taille, couleur, "T")
        morceau = ""
        for i, lettre in enumerate(text):
            morceau += lettre
            k = _crenage_titres().get(text[i:i + 2], 0)
            if k or i == len(text) - 1:
                self.text(x, y, morceau)
                x += self.get_string_width(morceau) + k * taille * PT / 1000
                morceau = ""

    def section_title(self, text: str, subtitle: str = "") -> None:
        y = self.get_y() + 19 * PT * CAPITALE
        self.titre(MARGIN, y, text, 19)
        self.set_y(y + 4)
        if subtitle:
            self.paragraphe(subtitle, 10, GRIS_BLEU, 5, w=150)
        self.ln(5 if subtitle else 2)

    def intertitre(self, text: str, x: float = MARGIN) -> None:
        y = self.get_y() + 11 * PT * CAPITALE
        self.titre(x, y, text, 11)
        self.set_y(y + 3)

    # ---- Dessin ----

    def aplat(self, x: float, y: float, w: float, h: float, couleur) -> None:
        self.set_fill_color(*couleur)
        self.rect(x, y, w, h, style="F")

    def trace(self, points, couleur) -> None:
        self.set_fill_color(*couleur)
        self.polygon(points, style="F")

    def logo(self, x: float, y: float, h: float, sur_nuit: bool = False) -> None:
        """Symbole et nom, tracés exacts de l'identité (version à barre épaissie sous 32 px, soit 8,5 mm)."""
        total, barre, epaisseur, bas = (132, 56, 20, 86) if h < 8.5 else (123, 53, 17, 77)
        u = h / total
        couleur = BLANC if sur_nuit else BLEU_NUIT
        self.trace([(x + 46 * u, y), (x + 92 * u, y + 46 * u), (x, y + 46 * u)], ORANGE)
        self.aplat(x, y + barre * u, 92 * u, epaisseur * u, couleur)
        self.trace([(x + 46 * u, y + h), (x + 92 * u, y + bas * u), (x, y + bas * u)], couleur)
        corps = 0.72 * h  # taille du nom : 0,72 fois la hauteur du symbole ; espace : 0,2 fois
        self.police(corps / PT, couleur, "T")
        self.set_char_spacing(0.01 * corps / PT)
        self.text(x + 92 * u + 0.2 * h, y + h / 2 + corps * CAPITALE / 2, "BALISE IA")
        self.set_char_spacing(0)

    def forme(self, statut: str, x: float, y: float, w: float = 8.0, fond=BLANC) -> None:
        """Forme du statut, centrée en hauteur sur `y` (triangles deux fois plus larges que hauts).

        `donnee_absente` n'a pas de forme : le mot suffit.
        """
        u = w / 32
        haut, bas = y - 8 * u, y + 8 * u
        nuit = fond == BLEU_NUIT
        if statut in AU_DESSUS:
            self.trace([(x + 16 * u, haut), (x + w, bas), (x, bas)], ORANGE)
            if statut == "a_surveiller":  # contour : le même triangle, évidé
                self.trace([(x + 16 * u, haut + 2.83 * u), (x + 27.17 * u, haut + 14 * u), (x + 4.83 * u, haut + 14 * u)], fond)
        elif statut == "conforme":
            self.aplat(x, y - 3 * u, w, 6 * u, GRIS_BLEU_CLAIR if nuit else GRIS_BLEU)
        elif statut == "efficient":
            self.trace([(x, haut), (x + w, haut), (x + 16 * u, bas)], BLANC if nuit else BLEU_NUIT)


def generate_pdf(audit: dict, generated_on: date | None = None) -> bytes:
    """Rapport PDF complet (10 pages maximum) à partir du dict `audit_to_dict()`.

    Ne modifie ni ne filtre aucune valeur : reprend exactement les chiffres
    calculés par `balise.scoring`/`balise.pipeline`.

    `audit["statuts_par_exercice"]` (facultatif, voir
    `balise.pipeline.statuses_by_exercice`) remplit la grille de couverture ;
    sans lui, la grille ne montre que l'exercice du rapport.
    """
    generated_on = generated_on or date.today()
    categories = audit["categories"]

    pdf = _ReportPDF(_typo(audit["commune"]["nom"]), audit.get("exercice"))
    _cover_page(pdf, audit)
    _result_page(pdf, audit, generated_on)
    _methodology_page(pdf, audit)
    _overview_page(pdf, categories)
    if audit.get("sante_financiere"):
        _health_page(pdf, audit["sante_financiere"])
    _weakness_page(pdf, [c for c in categories if c.get("in_score", True)])
    if audit.get("marches_notables"):
        _markets_page(pdf, audit["marches_notables"])
    pdf.add_page()
    if audit.get("demographie") and audit["demographie"].get("brackets"):
        _demographie_section(pdf, audit["demographie"])
    _sources_section(pdf, audit)

    out = pdf.output()
    return bytes(out)


# ---- Couverture ----


def _couper_nom(pdf: _ReportPDF, nom: str, taille: float) -> list[str]:
    """Répartit le nom sur des lignes de la largeur utile, coupées après une espace ou un trait d'union."""
    lignes = [""]
    for morceau in re.findall(r"[^\s-]+[\s-]*", nom):
        if lignes[-1] and pdf.largeur_titre((lignes[-1] + morceau).strip(), taille) > CONTENT_W:
            lignes.append("")
        lignes[-1] += morceau
    return [ligne.strip() for ligne in lignes]


def _composer_nom(pdf: _ReportPDF, nom: str) -> tuple[list[str], int]:
    """Plus grand corps possible : une ligne jusqu'à 80 pt, sinon deux lignes jusqu'à 56 pt."""
    for taille in range(80, 20, -1):
        lignes = _couper_nom(pdf, nom, taille)
        if len(lignes) > 2 or (len(lignes) == 2 and taille > 56):
            continue
        if max(pdf.largeur_titre(ligne, taille) for ligne in lignes) <= CONTENT_W:
            break
    return lignes, taille


def _cover_page(pdf: _ReportPDF, audit: dict) -> None:
    pdf.add_page()
    pdf.aplat(0, 0, PAGE_W, PAGE_H, BLEU_NUIT)
    pdf.logo(MARGIN, 15.5, 15.7, sur_nuit=True)

    lignes, taille = _composer_nom(pdf, audit["commune"]["nom"])
    y = 48.8 + taille * PT * CAPITALE
    for i, ligne in enumerate(lignes):
        pdf.titre(MARGIN, y + i * taille * PT, ligne, taille, BLANC)
    y += (len(lignes) - 1) * taille * PT

    categories = audit["categories"]
    exercices = audit.get("statuts_par_exercice") or [
        {"exercice": audit.get("exercice"), "statuts": {c["key"]: c["qualification"] for c in categories}}
    ]
    annees = [str(e["exercice"] or "n/d") for e in exercices]
    periode = annees[0] if len(annees) == 1 else f"{annees[0]} à {annees[-1]}"
    pdf.police(20, GRIS_BLEU_CLAIR)
    pdf.ligne(MARGIN, y + 16, f"Comptes {periode}, comparés")

    # Une colonne par exercice réellement disponible, aux positions de la plaquette.
    x0, pas_x, y0, pas_y, w = 82.6, 25.9, 141.3, 19.84, 18.0
    pdf.police(16, BLANC, "B")
    for j, annee in enumerate(annees):
        pdf.ligne(x0 + j * pas_x, 122.4, annee, "C")
    for i, categorie in enumerate(categories):
        yc = y0 + i * pas_y
        pdf.police(17.5, BLANC, "B")
        nom = LIBELLES_COURTS.get(categorie["key"]) or _truncate_to_width(pdf, categorie["label"], x0 - w / 2 - MARGIN - 4)
        hors_score = not categorie.get("in_score", True)
        pdf.ligne(MARGIN, yc + (0.6 if hors_score else 2.1), nom)
        if hors_score:
            pdf.police(9.5, GRIS_BLEU_CLAIR)
            pdf.ligne(MARGIN, yc + 5.6, "hors score, cumul de marchés")
        for j, exercice in enumerate(exercices):
            statut = exercice["statuts"].get(categorie["key"])
            xc = x0 + j * pas_x
            if statut is None:
                continue  # poste sans mesure annuelle (Entretien) : rien à montrer pour cet exercice
            pdf.forme(statut, xc - w / 2, yc, w, BLEU_NUIT)
            if len(exercices) == 1:  # la place permet d'écrire le mot à côté de chaque forme
                pdf.police(15, BLANC)
                pdf.ligne(xc + (w / 2 + 6 if statut != "donnee_absente" else -w / 2), yc + 1.8, STATUTS.get(statut, statut))
            elif statut == "donnee_absente":
                pdf.police(13, GRIS_BLEU_CLAIR)
                pdf.ligne(xc, yc + 1.6, "n/d", "C")

    x = MARGIN
    for statut in ("alerte", "a_surveiller", "conforme", "efficient"):
        pdf.forme(statut, x, 282.4, 8.8, BLEU_NUIT)
        pdf.police(14, BLANC)
        mot = STATUTS[statut].lower()
        pdf.ligne(x + 11.6, 284.1, mot)
        x += 11.6 + pdf.get_string_width(mot) + 9.5


# ---- Résultat ----


def _result_page(pdf: _ReportPDF, audit: dict, generated_on: date) -> None:
    commune, score = audit["commune"], audit["score"]
    x_droite, w_droite = 113.0, DROITE - 113.0
    synthese = _build_synthese(audit)

    cp_list = commune.get("codes_postaux") or []
    codes_postaux = (", ".join(cp_list[:5]) + (f" (+{len(cp_list) - 5})" if len(cp_list) > 5 else "")) if cp_list else "n/d"
    taille_groupe = audit.get("peer_group_size", 0)
    groupe = (
        f"{_fmt_nombre(taille_groupe)} commune{'s' if taille_groupe > 1 else ''} choisie{'s' if taille_groupe > 1 else ''}"
        if audit.get("custom_peer_group")
        else f"{_fmt_nombre(taille_groupe)} communes de la même strate, {audit.get('strate_label', '')}"
    )
    identite = (
        f"{commune['nom']}, {commune.get('departement', 'n/d')} ({commune.get('code_departement', '')}). "
        f"Code postal {codes_postaux}, INSEE {commune['code_insee']}.\n"
        f"Exercice {audit.get('exercice', 'n/d')}, comparé à {groupe}.\n"
        f"Rapport généré le {generated_on.strftime('%d/%m/%Y')}."
    )

    # Le bandeau est peint avant le texte : on mesure d'abord les deux colonnes.
    y_bloc = 42 + pdf.hauteur(identite, 10, 5.2, CONTENT_W) + 12
    y_synthese = y_bloc + 12
    y_notes = y_synthese + pdf.hauteur(synthese, 10.5, 5.5, w_droite) + 6
    pdf._bandeau = max(y_notes + 27, y_bloc + 78) + 10
    pdf.add_page()
    fin_bandeau, pdf._bandeau = pdf._bandeau, 0.0

    pdf.titre(MARGIN, HAUT + 19 * PT * CAPITALE, "Résultat", 19, BLANC)
    pdf.set_y(42)
    pdf.paragraphe(identite, 10, GRIS_BLEU_CLAIR, 5.2)

    # Le score en très grand, puis l'échelle des trois verdicts.
    note = str(score["global"])
    corps = 182 if len(note) < 3 else 120
    base = y_bloc + 182 * PT * CAPITALE
    pdf.police(corps, BLANC, "B")
    x_note = MARGIN - corps * PT * _marges_chiffres().get(note[0], 0)
    pdf.text(x_note, base, note)
    x_sur = x_note + pdf.get_string_width(note) + 2
    pdf.police(20, GRIS_BLEU_CLAIR, "B")
    pdf.ligne(x_sur, base, "/100")
    _echelle(pdf, MARGIN, base + 13, 80, score["global"], score["verdict"])

    pdf.titre(x_droite, y_bloc + 28 * PT * CAPITALE, score["verdict"], 28, BLANC)
    pdf.set_y(y_synthese)
    pdf.paragraphe(synthese, 10.5, BLANC, 5.5, x_droite, w_droite)
    if score.get("depenses") is not None:
        pdf.aplat(x_droite, y_notes, w_droite, 0.2, GRIS_BLEU)
        sous_scores = (
            ("Niveau de dépense", score["depenses"], "6 postes comparés"),
            ("Santé financière", score.get("sante_financiere"), "épargne et endettement"),
        )
        for i, (nom, valeur, detail) in enumerate(sous_scores):
            x = x_droite + i * (w_droite / 2 + 1)
            pdf.police(10, BLANC, "B")
            pdf.ligne(x, y_notes + 7, nom)
            pdf.police(22, BLANC, "B")
            texte = "n/d" if valeur is None else str(valeur)
            pdf.ligne(x, y_notes + 17, texte)
            if valeur is not None:
                w_note = pdf.get_string_width(texte)
                pdf.police(11, GRIS_BLEU_CLAIR, "B")
                pdf.ligne(x + w_note + 0.6, y_notes + 17, "/100")
            pdf.police(9, GRIS_BLEU_CLAIR)
            pdf.ligne(x, y_notes + 23, detail)

    pdf.set_y(fin_bandeau + 8)
    active_note = audit.get("custom_compare_note") or audit.get("peer_group_note")
    if active_note:
        _draw_note_box(pdf, active_note)
    if audit.get("context_note"):
        _draw_note_box(pdf, audit["context_note"])
    if audit.get("ranking_exclusion_note"):
        _draw_note_box(pdf, "Hors classement national : " + audit["ranking_exclusion_note"])

    scored = [c for c in audit["categories"] if c.get("in_score", True)]
    vigilance = [c for c in scored if c["qualification"] in AU_DESSUS]
    efficient = [c for c in scored if c["qualification"] == "efficient"]
    y = pdf.get_y() + 4
    col_w = (CONTENT_W - 10) / 2
    # Le pas se resserre un peu si besoin ; quand les notes ont pris la place (Paris), page suivante.
    pas = (BAS + 3 - y - 7) / max(1, len(vigilance), len(efficient))
    if pas < 9.4:
        pdf.add_page()
        y, pas = pdf.get_y(), 12.6
    pas = min(12.6, pas)
    _mini_list(pdf, MARGIN, y, col_w, "Points de vigilance", sorted(vigilance, key=lambda c: -(c["delta_pct"] or 0)), pas)
    _mini_list(pdf, MARGIN + col_w + 10, y, col_w, "Points forts", sorted(efficient, key=lambda c: c["delta_pct"] or 0), pas)


def _echelle(pdf: _ReportPDF, x: float, y: float, w: float, score: int, verdict: str) -> None:
    """Échelle 0-100 sur fond bleu nuit, avec les seuils de verdict existants."""
    pdf.aplat(x, y, w, 3.6, GRIS_BLEU)
    pdf.aplat(x, y, w * max(0, min(100, score)) / 100, 3.6, BLANC)
    for mot, debut, _fin, plage in VERDICTS:
        xd = x + w * debut / 100
        if debut:
            pdf.aplat(xd - 0.5, y, 1.0, 3.6, BLEU_NUIT)
        couleur = BLANC if mot == verdict else GRIS_BLEU_CLAIR
        pdf.police(9, couleur, "B")
        pdf.ligne(xd, y + 8.8, mot)
        pdf.police(9, couleur)
        pdf.ligne(xd, y + 13, plage)


def _draw_note_box(pdf: _ReportPDF, text: str) -> None:
    """Encart sur fond bleu très pâle, à la hauteur de son texte."""
    y, h = pdf.get_y(), pdf.hauteur(text, 9.5, 4.8, CONTENT_W - 12)
    pdf.aplat(MARGIN, y, CONTENT_W, h + 7, BLEU_PALE)
    pdf.set_y(y + 3.5)
    pdf.paragraphe(text, 9.5, BLEU_NUIT, 4.8, MARGIN + 6, CONTENT_W - 12)
    pdf.set_y(y + h + 10)


def _mini_list(pdf: _ReportPDF, x: float, y: float, w: float, title: str, items: list[dict], pas: float) -> None:
    pdf.titre(x, y + 11 * PT * CAPITALE, title, 11)
    y += 7
    if not items:
        pdf.aplat(x, y, w, 0.2, BORDURE)
        pdf.set_y(y + 2.5)
        pdf.paragraphe("Aucun poste concerné.", 10, GRIS_BLEU, x=x, w=w)
        return
    for item in items:
        pdf.aplat(x, y, w, 0.2, BORDURE)
        yc = y + pas / 2
        pdf.forme(item["qualification"], x, yc)
        pdf.police(10, BLEU_NUIT, "B")
        pdf.ligne(x + 11.5, yc - 0.9, _truncate_to_width(pdf, item["label"], w - 30))
        pdf.ligne(x + w, yc + 1.2, _fmt_pct(item["delta_pct"]), "R")
        pdf.police(9, ORANGE_TEXTE if item["qualification"] in AU_DESSUS else GRIS_BLEU)
        pdf.ligne(x + 11.5, yc + 3.3, STATUTS.get(item["qualification"], ""))
        y += pas


def _build_synthese(audit: dict) -> str:
    score = audit["score"]
    categories = [c for c in audit["categories"] if c.get("in_score", True)]
    vigilance = [c for c in categories if c["qualification"] in AU_DESSUS]
    efficient = [c for c in categories if c["qualification"] == "efficient"]

    peer_group_size = audit.get("peer_group_size", 0)
    if audit.get("custom_peer_group"):
        group_desc = f"aux {_fmt_nombre(peer_group_size)} communes choisies" if peer_group_size > 1 else "à la commune choisie"
    else:
        group_desc = f"aux {_fmt_nombre(peer_group_size)} communes de sa strate démographique"
    text = (
        f"La commune présente un indice d'efficacité budgétaire de {score['global']}/100 "
        f"({score['verdict'].lower()}) par rapport {group_desc}."
    )
    if vigilance:
        labels = ", ".join(c["label"].lower() for c in vigilance)
        nombre = f"{len(vigilance)} postes" if len(vigilance) > 1 else "un poste"
        text += f" Les écarts se concentrent sur {nombre} au-dessus de la médiane du groupe : {labels}."
    if efficient:
        labels = ", ".join(c["label"].lower() for c in efficient)
        nombre = f"{len(efficient)} postes apparaissent maîtrisés" if len(efficient) > 1 else "un poste apparaît maîtrisé"
        # « À l'inverse » n'a de sens qu'après une phrase sur les dépassements.
        debut = "À\u00a0l'inverse" if vigilance else "Face à ce groupe"
        text += f" {debut}, {nombre} : {labels}."
    health = audit.get("sante_financiere") or {}
    if health.get("score") is not None:
        taux, annees = _fmt_taux(health.get("taux_epargne_brute")), _fmt_annees(health.get("capacite_desendettement_annees"))
        if health["score"] >= 70:
            text += (
                f" Sa santé financière est solide (taux d'épargne brute {taux}, dette remboursable en {annees}) : "
                "la commune a les moyens de son niveau de dépense."
            )
        elif health["score"] < 45:
            text += (
                " Sa santé financière est dégradée : épargne brute nulle ou négative."
                if health.get("epargne_brute_negative")
                else f" Sa santé financière est dégradée (taux d'épargne brute {taux}, dette remboursable en {annees})."
            )
    return text


# ---- Méthode ----


def _methodology_page(pdf: _ReportPDF, audit: dict) -> None:
    pdf.add_page()
    pdf.section_title("Comment le score est calculé")
    y0 = pdf.get_y()
    w = 108.0
    if audit.get("custom_peer_group"):
        n = audit.get("peer_group_size", 0)
        intro = (
            "Pour chaque poste de dépense, Balise IA compare la commune au groupe de "
            f"{_fmt_nombre(n)} commune{'s' if n > 1 else ''} choisie{'s' if n > 1 else ''} manuellement pour ce rapport, "
            "à la place du groupe automatique par strate démographique. La comparaison se fait en "
            "euros par habitant, pour que la taille de la commune n'influence pas l'écart mesuré."
        )
    else:
        intro = (
            "Pour chaque poste de dépense, Balise IA compare la commune à un groupe de "
            f"{_fmt_nombre(audit.get('peer_group_size', 0))} communes de même strate démographique "
            f"({audit.get('strate_label', 'n/d')}), à l'échelle nationale. La comparaison se fait en "
            "euros par habitant, pour que la taille de la commune n'influence pas l'écart mesuré."
        )
    for text in (
        intro,
        "L'écart est résumé par un z-score : le nombre d'écarts-types séparant la commune de la "
        "moyenne de son groupe de comparaison. Un z-score de 0 signifie une dépense dans la moyenne "
        "du groupe ; un z-score positif signifie une dépense supérieure à la moyenne du groupe.",
        "Chaque poste reçoit ensuite une note sur 100 (50 = dépense moyenne du groupe, note qui "
        "diminue quand la dépense s'écarte au-dessus de la moyenne). La moyenne des notes des 6 postes "
        "OFGL donne le sous-score « niveau de dépense ».",
        "Dépenser plus que ses voisines n'est pas en soi une mauvaise gestion si les recettes suivent. "
        "Le sous-score « santé financière » repose sur deux indicateurs utilisés par les chambres "
        "régionales des comptes : le taux d'épargne brute (épargne brute / recettes de fonctionnement, "
        "comparé au groupe) et la capacité de désendettement (encours de dette / épargne brute, en "
        "années : 0 an = 100, plafond national de référence de 12 ans ou plus = 0).",
        "Score global = moyenne des deux sous-scores (50 % / 50 %). Le poste « Entretien » (marchés "
        "publics DECP) est affiché à titre d'information mais n'entre pas dans le score : donnée "
        "absente pour plus de la moitié des communes et montants déclarés peu fiables.",
    ):
        pdf.paragraphe(text, 9.5, BLEU_NUIT, 4.9, w=w)
        pdf.ln(2.6)
    y_texte = pdf.get_y()

    # À droite : ce que veut dire chaque forme, puis les trois verdicts.
    x, w_carte = MARGIN + w + 10, CONTENT_W - w - 10
    h_carte = 101
    pdf.aplat(x, y0, w_carte, h_carte, BLEU_PALE)
    pdf.set_y(y0 + 7)
    pdf.intertitre("Par poste", x + 7)
    y = pdf.get_y() + 5
    for statut, regle in (
        ("alerte", "z-score ≥ 2"),
        ("a_surveiller", "1 ≤ z-score < 2"),
        ("conforme", "−1 < z-score < 1"),
        ("efficient", "z-score ≤ −1"),
    ):
        pdf.forme(statut, x + 7, y, 8, BLEU_PALE)
        pdf.police(10, BLEU_NUIT, "B")
        pdf.ligne(x + 19, y - 0.4, STATUTS[statut])
        pdf.police(9.5, GRIS_BLEU)
        pdf.ligne(x + 19, y + 4, regle)
        y += 12
    pdf.set_y(y + 1)
    pdf.intertitre("Score global", x + 7)
    y = pdf.get_y() + 5
    for mot, _debut, _fin, plage in VERDICTS:
        pdf.police(10, BLEU_NUIT, "B")
        pdf.ligne(x + 7, y, mot)
        pdf.police(9.5, GRIS_BLEU)
        pdf.ligne(x + w_carte - 7, y, plage, "R")
        y += 7.4

    pdf.set_y(max(y_texte, y0 + h_carte) + 5)
    pdf.intertitre("D’où viennent les données")
    pdf.ln(1)
    sources = (
        ("Identité de la commune", "geo.api.gouv.fr (INSEE, Code Officiel Géographique)"),
        ("6 postes de dépense (fonctionnement, personnel, achats, équipement, dette, subventions)",
         "data.ofgl.fr, comptes individuels des communes (DGFiP/OFGL)"),
        ("Santé financière (épargne brute, recettes de fonctionnement, encours de dette)",
         "data.ofgl.fr, comptes individuels des communes (DGFiP/OFGL)"),
        ("Entretien (voirie, espaces verts, bâtiments), informatif, hors score",
         "data.economie.gouv.fr, marchés publics DECP, reconstruit faute de ligne dédiée dans OFGL"),
        ("Démographie (contexte, hors score)", "api.insee.fr, recensement de la population"),
    )
    w_col = (CONTENT_W - 18) / 2
    for i, (label, source) in enumerate(sources):
        y = pdf.get_y()
        h = max(pdf.hauteur(label, 9, 4.4, w_col, "B"), pdf.hauteur(source, 9, 4.4, w_col))
        if i % 2 == 0:
            pdf.aplat(MARGIN, y, CONTENT_W, h + 4.4, BLEU_PALE)
        pdf.set_y(y + 2.2)
        pdf.paragraphe(label, 9, BLEU_NUIT, 4.4, MARGIN + 5, w_col, "B")
        pdf.set_y(y + 2.2)
        pdf.paragraphe(source, 9, GRIS_BLEU, 4.4, MARGIN + 13 + w_col, w_col)
        pdf.set_y(y + h + 4.4)
    pdf.ln(4)
    pdf.paragraphe(
        "Ces écarts statistiques ne constituent pas, en eux-mêmes, la preuve d'une malversation : "
        "ce sont des pistes de vérification.",
        9, GRIS_BLEU, 4.6,
    )


# ---- Les 7 postes ----


def _etendue_barres(categories: list[dict]) -> float:
    """Étendue commune aux barres, en multiples de la médiane (même règle que static/app.js::etendueBarres).

    Le repère tombe ainsi au même endroit sur chaque ligne. Bornée à 3 :
    au-delà, la barre est coupée d'un trait, le chiffre exact reste écrit.
    """
    ratios = [
        c["commune_par_habitant"] / c["peer_median_par_habitant"]
        for c in categories
        if c.get("in_score", True) and (c["peer_median_par_habitant"] or 0) > 0 and c["commune_par_habitant"] is not None
    ]
    return min(3.0, max([2.0, *(r * 1.04 for r in ratios)]))


def _draw_bar(pdf: _ReportPDF, x: float, y: float, w: float, valeur, norme, depasse: bool, etendue: float,
              h: float = 4.2, piste=BLEU_PALE, fond=BLANC) -> None:
    """Barre bleu nuit, repère fin à la norme ; la partie qui la dépasse en orange si `depasse`."""
    pdf.aplat(x, y, w, h, piste)
    if valeur is None or not norme or norme <= 0:
        return
    ratio = max(0.0, valeur / norme)

    def place(r: float) -> float:
        return w * min(r, etendue) / etendue

    pdf.aplat(x, y, place(min(ratio, 1.0) if depasse else ratio), h, BLEU_NUIT)
    if depasse and ratio > 1:
        pdf.aplat(x + place(1), y, place(ratio) - place(1), h, ORANGE)
    pdf.aplat(x + place(1) - 0.75, y - 2.2, 1.5, h + 4.4, fond)
    pdf.aplat(x + place(1) - 0.25, y - 2.2, 0.5, h + 4.4, BLEU_NUIT)
    if ratio > etendue:
        xc = x + w - 5
        pdf.trace([(xc + 1.4, y - 0.2), (xc + 2.8, y - 0.2), (xc + 1.4, y + h + 0.2), (xc, y + h + 0.2)], fond)


def _overview_page(pdf: _ReportPDF, categories: list[dict]) -> None:
    pdf.add_page()
    pdf.section_title(
        f"Les {len(categories)} postes de dépense",
        "Du plus gros dépassement au plus petit, en euros par habitant, face à la médiane du groupe de comparaison.",
    )
    y = pdf.get_y()
    x = MARGIN
    for couleur, largeur, hauteur, mot in (
        (BLEU_NUIT, 7, 3, "Cette commune"),
        (BLEU_NUIT, 0.5, 6, "Médiane du groupe"),
        (ORANGE, 7, 3, "Dépassement, postes à surveiller ou en alerte"),
    ):
        pdf.aplat(x, y + 3 - hauteur / 2, largeur, hauteur, couleur)
        pdf.police(9.5, GRIS_BLEU)
        pdf.ligne(x + largeur + 2.6, y + 4.2, mot)
        x += largeur + 2.6 + pdf.get_string_width(mot) + 8

    x_barre, w_barre = 78.0, 48.0
    x_commune, x_groupe = 147.0, 170.0
    y += 17
    pdf.police(9, BLEU_NUIT, "B")
    pdf.ligne(MARGIN, y, "Poste")
    pdf.ligne(x_commune, y, "Commune", "R")
    pdf.ligne(x_groupe, y, "Médiane", "R")
    pdf.ligne(DROITE, y, "Écart", "R")
    y += 3
    pdf.aplat(MARGIN, y, CONTENT_W, 0.5, BLEU_NUIT)

    tri = sorted(categories, key=lambda c: (c["delta_pct"] is None, -(c["delta_pct"] or 0)))
    etendue = _etendue_barres(categories)
    row_h, coupee = 20.5, False
    for i, c in enumerate(tri):
        if y + row_h > BAS:
            pdf.add_page()
            y = pdf.get_y()
        elif i:
            pdf.aplat(MARGIN, y, CONTENT_W, 0.2, BORDURE)
        yc = y + row_h / 2
        depasse = c["qualification"] in AU_DESSUS
        pdf.forme(c["qualification"], MARGIN, yc)
        pdf.police(10.5, BLEU_NUIT, "B")
        noms = pdf.multi_cell(x_barre - MARGIN - 15, 4.6, _typo(c["label"]), align="L", dry_run=True, output=MethodReturnValue.LINES)[:2]
        haut = yc - (len(noms) * 4.6 + 4.4) / 2
        for k, ligne in enumerate(noms):
            pdf.ligne(MARGIN + 11.5, haut + 3.5 + k * 4.6, ligne)
        pdf.police(9, ORANGE_TEXTE if depasse else GRIS_BLEU)
        mot = STATUTS.get(c["qualification"], c["qualification"]) + ("" if c.get("in_score", True) else ", hors score")
        pdf.ligne(MARGIN + 11.5, haut + 3.3 + len(noms) * 4.6, mot)

        _draw_bar(pdf, x_barre, yc - 2.1, w_barre, c["commune_par_habitant"], c["peer_median_par_habitant"], depasse, etendue)
        if (c["peer_median_par_habitant"] or 0) > 0 and (c["commune_par_habitant"] or 0) / c["peer_median_par_habitant"] > etendue:
            coupee = True
        pdf.police(11, BLEU_NUIT, "B")
        pdf.ligne(x_commune, yc + 1.4, _fmt_eur(c["commune_par_habitant"]), "R")
        pdf.police(11, GRIS_BLEU, "B")
        pdf.ligne(x_groupe, yc + 1.4, _fmt_eur(c["peer_median_par_habitant"]), "R")
        ecart = _fmt_pct(c["delta_pct"])
        petit = c["delta_pct"] is None or len(ecart) > 7  # un montant DECP aberrant peut dépasser +10 000 %
        pdf.police(11 if petit else 15, GRIS_BLEU if c["delta_pct"] is None else (ORANGE_TEXTE if depasse else BLEU_NUIT), "B")
        pdf.ligne(DROITE, yc + (1.4 if petit else 1.9), ecart, "R")
        y += row_h

    pdf.set_y(y + 4)
    if coupee:
        pdf.paragraphe("Barre coupée : l'écart dépasse l'échelle du graphique, le chiffre exact est écrit à côté.", 9, GRIS_BLEU, 4.6)
        pdf.ln(2)
    if any(not c.get("in_score", True) for c in categories):
        _draw_note_box(pdf, ENTRETIEN_NOTE)


# ---- Santé financière ----


def _health_page(pdf: _ReportPDF, health: dict) -> None:
    pdf.add_page()
    score = health.get("score")
    pdf.section_title(
        "Santé financière",
        "La commune a-t-elle les moyens de ses dépenses ? Indicateurs issus des comptes OFGL. "
        + (
            f"Sous-score santé financière : {score}/100." if score is not None
            else "Sous-score santé financière indisponible (données OFGL manquantes) : le score global repose "
            "sur le seul niveau de dépense."
        ),
    )

    # Taux d'épargne : le statut est écrit sans forme ni orange. C'est une valeur
    # BASSE qui alerte ici, un triangle vers le haut se lirait à l'envers.
    taux, mediane = health.get("taux_epargne_brute"), health.get("peer_taux_epargne_median")
    etendue = min(3.0, max(2.0, (taux or 0) / mediane * 1.04)) if mediane and mediane > 0 else 2.0
    _carte_sante(
        pdf, "Taux d’épargne brute", _fmt_taux(taux), None,
        STATUTS.get(health.get("taux_epargne_qualification"), STATUTS["donnee_absente"]),
        "Part des recettes de fonctionnement qui reste une fois les dépenses courantes payées, pour rembourser la "
        "dette et investir. Plus c'est haut, mieux c'est. "
        f"Épargne brute : {_fmt_eur(health.get('epargne_brute_par_habitant'))}/hab. pour "
        f"{_fmt_eur(health.get('recettes_fonctionnement_par_habitant'))}/hab. de recettes.",
        (taux, mediane, False, etendue), [(1 / etendue, f"médiane du groupe {_fmt_taux(mediane)}")],
        histogramme=(health.get("peer_taux_epargne_values"), taux),
    )

    plafond = health.get("plafond_desendettement_annees") or 12
    annees = health.get("capacite_desendettement_annees")
    negative = bool(health.get("epargne_brute_negative"))
    statut = health.get("desendettement_qualification")
    statut = statut if statut in STATUTS else "donnee_absente"
    detail = (
        "Épargne brute nulle ou négative : la commune ne dégage aucune ressource pour rembourser sa dette."
        if negative
        else f"Il faudrait {_fmt_annees(annees)} d'épargne brute pour rembourser toute la dette "
        f"({_fmt_eur(health.get('encours_dette_par_habitant'))}/hab.)."
    )
    pdf.ln(7)
    _carte_sante(
        pdf, "Capacité de désendettement", "Non soutenable" if negative else _fmt_annees(annees), statut, STATUTS[statut],
        f"{detail} Médiane du groupe : {_fmt_annees(health.get('peer_capacite_desendettement_median'))}. "
        f"Plafond national de référence : {plafond:g} ans pour les communes de plus de 10 000 habitants "
        "(loi de programmation des finances publiques 2018-2022).",
        (plafond * 2.01 if negative else annees, plafond, statut in AU_DESSUS, 2.0),
        [(0, "0 an"), (0.5, f"plafond {plafond:g} ans"), (1, f"{plafond * 2:g} ans et +")],
    )


def _carte_sante(pdf: _ReportPDF, titre: str, chiffre: str, forme: str | None, mot: str, texte: str,
                 barre: tuple, reperes: list[tuple[float, str]], histogramme: tuple | None = None) -> None:
    """Carte d'un indicateur : chiffre, statut, explication, barre et, au besoin, répartition du groupe."""
    y, x, w = pdf.get_y(), MARGIN + 8, CONTENT_W - 16
    h_texte = pdf.hauteur(texte, 9.5, 4.9, w)
    h = 30 + h_texte + 26 + (32 if histogramme else 0)
    pdf.aplat(MARGIN, y, CONTENT_W, h, BLEU_PALE)
    pdf.police(11.5, BLEU_NUIT, "B")
    pdf.ligne(x, y + 11, titre)
    pdf.police(32, BLEU_NUIT, "B")
    pdf.ligne(x, y + 24, chiffre)
    pdf.police(12, ORANGE_TEXTE if forme in AU_DESSUS else BLEU_NUIT, "B")
    pdf.ligne(DROITE - 8, y + 22, mot, "R")
    if forme:
        pdf.forme(forme, DROITE - 8 - pdf.get_string_width(mot) - 11.5, y + 20.6, 8, BLEU_PALE)
    pdf.set_y(y + 30)
    pdf.paragraphe(texte, 9.5, GRIS_BLEU, 4.9, x, w)
    yb = y + 30 + h_texte + 7
    valeur, norme, depasse, etendue = barre
    _draw_bar(pdf, x, yb, w, valeur, norme, depasse, etendue, piste=BLANC, fond=BLEU_PALE)
    for position, libelle in reperes:
        norme_ici = 0 < position < 1
        pdf.police(9, BLEU_NUIT if norme_ici else GRIS_BLEU, "B" if norme_ici else "")
        pdf.ligne(x + w * position, yb + 10.6, libelle, "L" if position == 0 else ("R" if position == 1 else "C"))
    if histogramme:
        valeurs, marque = histogramme
        pdf.police(9, GRIS_BLEU)
        pdf.ligne(x, yb + 18.6, f"Répartition des {len(valeurs or [])} communes comparées, le trait marque la commune.")
        _draw_histogram(pdf, x, yb + 22.4, w, 20, valeurs, marque, False, BLANC)
    pdf.set_y(y + h)


# ---- Points de vigilance ----


def _weakness_page(pdf: _ReportPDF, categories: list[dict]) -> None:
    weak = sorted(
        [c for c in categories if c["qualification"] in AU_DESSUS],
        key=lambda c: -(c["delta_pct"] or 0),
    )
    if not weak:
        if pdf.get_y() > 235:
            pdf.add_page()
        else:
            pdf.ln(10)
        pdf.section_title("Points de vigilance")
        pdf.paragraphe(
            "Aucun poste de dépense n'est actuellement qualifié « à surveiller » ou "
            "« alerte » pour cette commune : tous les postes comparés sont dans la "
            "moyenne ou en dessous de la médiane de leur groupe de pairs."
        )
        return

    pdf.add_page()
    pdf.section_title(
        "Points de vigilance",
        "Ces écarts statistiques ne sont pas en eux-mêmes la preuve d'un problème : ce sont des pistes à vérifier "
        "(marché surdimensionné, prestation exceptionnelle sur l'exercice, retard de publication des comptes...). "
        "Chaque graphique répartit les communes comparées, de la valeur la plus basse à la plus haute. "
        "Le trait orange marque la commune.",
    )
    # Tous les postes tiennent sur la page : la hauteur des histogrammes s'adapte à leur nombre.
    pas = min(90.0, (BAS - pdf.get_y()) / len(weak))
    for cat in weak:
        y = pdf.get_y()
        pdf.aplat(MARGIN, y, CONTENT_W, 0.2, BORDURE)
        pdf.forme(cat["qualification"], MARGIN, y + 7.6)
        pdf.police(11.5, BLEU_NUIT, "B")
        pdf.ligne(MARGIN + 12, y + 7, _truncate_to_width(pdf, cat["label"], 120))
        pdf.police(9.5, ORANGE_TEXTE)
        mot = STATUTS[cat["qualification"]]
        pdf.ligne(MARGIN + 12, y + 11.8, mot)
        x = MARGIN + 12 + pdf.get_string_width(mot) + 5
        pdf.police(9.5, GRIS_BLEU)
        pdf.ligne(
            x, y + 11.8,
            f"{_fmt_eur(cat['commune_par_habitant'])}/hab., contre {_fmt_eur(cat['peer_median_par_habitant'])}/hab. "
            f"de médiane pour {_fmt_nombre(cat['peer_count'])} communes",
        )
        pdf.police(20, ORANGE_TEXTE, "B")
        pdf.ligne(DROITE, y + 9.6, _fmt_pct(cat["delta_pct"]), "R")
        _draw_histogram(pdf, MARGIN, y + 16, CONTENT_W, pas - 22, cat["peer_values"], cat["commune_par_habitant"], True)
        pdf.set_y(y + pas)


def _draw_histogram(pdf: _ReportPDF, x: float, y: float, w: float, h: float, peer_values, commune_value,
                    depasse: bool, piste=BLEU_PALE, bins: int = 16) -> None:
    values = [v for v in (peer_values or []) if v is not None]
    pdf.aplat(x, y, w, h, piste)
    if len(values) < 2:
        pdf.police(9, GRIS_BLEU)
        pdf.ligne(x + w / 2, y + h / 2 + 1, "Distribution indisponible.", "C")
        return

    lo, hi = min(values), max(values)
    if commune_value is not None:
        lo, hi = min(lo, commune_value), max(hi, commune_value)
    span = (hi - lo) or 1.0
    lo -= span * 0.05
    hi += span * 0.05
    span = hi - lo

    counts = [0] * bins
    for v in values:
        idx = min(bins - 1, int((v - lo) / span * bins))
        counts[idx] += 1
    max_count = max(counts) or 1

    bar_w = w / bins
    for i, count in enumerate(counts):
        if count:
            bar_h = (count / max_count) * (h - 3)
            pdf.aplat(x + i * bar_w + 0.3, y + h - bar_h, bar_w - 0.6, bar_h, GRIS_BLEU)

    if commune_value is not None:
        marker_x = max(x + 0.5, min(x + w - 0.5, x + (commune_value - lo) / span * w))
        pdf.aplat(marker_x - 1, y, 2, h, piste)
        pdf.aplat(marker_x - 0.5, y - 1.5, 1, h + 1.5, ORANGE if depasse else BLEU_NUIT)


def _truncate_to_width(pdf: _ReportPDF, text: str, max_w: float) -> str:
    """Tronque `text` (police déjà sélectionnée) pour tenir dans `max_w` mm, avec '…'."""
    text = pdf.normalize_text(text)
    if pdf.get_string_width(text) <= max_w:
        return text
    while text and pdf.get_string_width(text + "…") > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


# ---- Marchés publics ----


def _markets_page(pdf: _ReportPDF, marches: list[dict]) -> None:
    pdf.add_page()
    pdf.section_title(
        "Marchés publics notables",
        "Marchés les plus importants notifiés par la commune (source : DECP, data.economie.gouv.fr).",
    )
    w_texte = CONTENT_W - 60
    for m in marches[:10]:
        outlier = bool(m.get("montant_exceptionnel"))
        pdf.police(10, BLEU_NUIT, "B")
        objet = pdf.normalize_text(_typo(" ".join((m.get("objet") or "Marché sans objet renseigné").split())))
        lignes = pdf.multi_cell(w_texte, 4.6, objet, align="L", dry_run=True, output=MethodReturnValue.LINES)
        if len(lignes) > 2:
            lignes = [lignes[0], _truncate_to_width(pdf, lignes[1] + " " + lignes[2], w_texte)]
        avertissement = (
            "Montant exceptionnel, supérieur au budget de fonctionnement annuel de la commune : "
            "probablement une anomalie de saisie de la source, à vérifier."
        )
        h_texte = 15.6 + 4.6 * len(lignes)
        card_h = h_texte + (pdf.hauteur(avertissement, 9, 4.4, CONTENT_W - 10) + 3 if outlier else 0)
        y = pdf.get_y()
        if y + card_h > BAS:
            pdf.add_page()
            y = pdf.get_y()
        pdf.aplat(MARGIN, y, CONTENT_W, card_h, BLEU_PALE)
        if outlier:
            # Cadre bleu nuit, pas d'orange : un montant pareil est probablement une
            # erreur de saisie de la source, pas une dépense au-dessus de la norme.
            pdf.set_draw_color(*BLEU_NUIT)
            pdf.set_line_width(0.5)
            pdf.rect(MARGIN + 0.25, y + 0.25, CONTENT_W - 0.5, card_h - 0.5, style="D")

        pdf.police(10, BLEU_NUIT, "B")
        for k, ligne in enumerate(lignes):
            pdf.ligne(MARGIN + 5, y + 6.4 + k * 4.6, ligne)
        yl = y + 6.4 + (len(lignes) - 1) * 4.6
        pdf.police(9, GRIS_BLEU)
        titulaires = ", ".join(m.get("titulaires") or []) or "Titulaire non renseigné"
        pdf.ligne(MARGIN + 5, yl + 5, _truncate_to_width(pdf, titulaires, w_texte))
        ref_line = ", ".join(filter(None, [
            f"Réf. {m['reference']}" if m.get("reference") else None,
            _fmt_short_date(m.get("date_notification")),
            f"{m['lot_count']} lots" if (m.get("lot_count") or 1) > 1 else None,
        ]))
        pdf.ligne(MARGIN + 5, yl + 9.4, _truncate_to_width(pdf, ref_line, w_texte))
        pdf.police(13, BLEU_NUIT, "B")
        pdf.ligne(DROITE - 5, y + 7, _fmt_eur(m.get("montant")), "R")
        if outlier:
            pdf.set_y(y + h_texte - 0.6)
            pdf.paragraphe(avertissement, 9, BLEU_NUIT, 4.4, MARGIN + 5, CONTENT_W - 10)
        pdf.set_y(y + card_h + 3)


# ---- Démographie, sources et limites ----


def _demographie_section(pdf: _ReportPDF, demographie: dict) -> None:
    pdf.section_title(
        "Contexte démographique",
        f"Recensement {demographie.get('millesime', 'n/d')}, hors score : une population plus "
        "âgée ou plus jeune n'est ni un point fort ni un point de vigilance en soi, elle explique certains "
        "écarts de dépense (social, scolaire...).",
    )
    brackets = demographie.get("brackets") or []
    total = demographie.get("population_totale") or 1
    max_pop = max((b["population"] for b in brackets), default=1) or 1
    label_w, bar_w = 32.0, CONTENT_W - 32.0 - 46.0
    for b in brackets:
        y = pdf.get_y()
        pdf.police(10, BLEU_NUIT)
        pdf.ligne(MARGIN, y + 5.2, b["label"])
        pdf.aplat(MARGIN + label_w, y + 1.8, bar_w, 4.2, BLEU_PALE)
        pdf.aplat(MARGIN + label_w, y + 1.8, bar_w * b["population"] / max_pop, 4.2, BLEU_NUIT)
        pdf.police(10, BLEU_NUIT, "B")
        pdf.ligne(DROITE - 14, y + 5.2, _fmt_pop(b["population"]), "R")
        pdf.police(10, GRIS_BLEU)
        pdf.ligne(DROITE, y + 5.2, f"{b['population'] / total * 100:.0f}\u00a0%", "R")
        pdf.set_y(y + 8)
    pdf.ln(12)


def _sources_section(pdf: _ReportPDF, audit: dict) -> None:
    if pdf.get_y() > 200:
        pdf.add_page()
    pdf.section_title("Sources et limites")
    pdf.paragraphe(
        "Ce rapport est généré automatiquement à partir de données publiques ouvertes (open data), "
        "sans intervention manuelle sur les valeurs. Aucun plafond ni filtre n'est appliqué aux montants "
        "publiés par les sources : les chiffres affichés sont ceux communiqués par les administrations.",
        9.5, BLEU_NUIT, 4.9,
    )
    pdf.ln(4)
    limites = [
        "Le poste « Entretien » est reconstruit depuis les marchés publics notifiés (DECP) et "
        "n'est pas une dépense annuelle comme les 6 autres postes : c'est un cumul de marchés, comparable "
        "entre communes mais pas à lire comme un budget annuel.",
        "Un écart statistique par rapport au groupe de pairs n'est pas, en lui-même, la preuve d'une "
        "malversation ou d'une mauvaise gestion : c'est une piste de vérification (contexte local, "
        "investissement exceptionnel, retard de publication des comptes...).",
        "Dépenser moins que le groupe de comparaison est ici lu comme « efficient » : cette lecture "
        "ne distingue pas un sous-investissement (ex. dépenses d'équipement trop faibles) d'une réelle "
        "maîtrise budgétaire.",
        "Les comptes OFGL démarrent en 2018 et s'arrêtent 1 à 2 ans avant l'année en cours "
        "(délai de publication des comptes administratifs).",
    ]
    if audit.get("decp_coverage_note"):
        limites.append(audit["decp_coverage_note"])
    for limite in limites:
        h = pdf.hauteur(limite, 9.5, 4.8, CONTENT_W - 6)
        if pdf.get_y() + h > BAS:
            pdf.add_page()
        y = pdf.get_y()
        pdf.aplat(MARGIN, y + 2.1, 3, 0.6, BLEU_NUIT)
        pdf.paragraphe(limite, 9.5, BLEU_NUIT, 4.8, MARGIN + 6, CONTENT_W - 6)
        pdf.ln(2)

    pied = [
        "Comptes individuels des communes (DGFiP/OFGL) : data.ofgl.fr. Marchés publics (DECP) : "
        "data.economie.gouv.fr. Référentiel administratif et démographie : geo.api.gouv.fr, api.insee.fr (INSEE).",
    ]
    freshness_line = _format_freshness_line(audit.get("data_freshness"))
    if freshness_line:
        pied.append(freshness_line)
    pied.append(
        f"Généré par Balise IA : {audit['commune']['nom']} ({audit['commune']['code_insee']}), "
        f"exercice {audit.get('exercice', 'n/d')}."
    )
    if pdf.get_y() + 6 + sum(pdf.hauteur(t, 9, 4.6, CONTENT_W) + 1.5 for t in pied) > BAS:
        pdf.add_page()
    pdf.ln(2)
    pdf.aplat(MARGIN, pdf.get_y(), CONTENT_W, 0.2, BORDURE)
    pdf.ln(4)
    for text in pied:
        pdf.paragraphe(text, 9, GRIS_BLEU, 4.6)
        pdf.ln(1.5)
