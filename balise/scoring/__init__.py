"""Groupe de comparaison et calcul des écarts par poste de dépense.

- `build_peer_group` : communes de même strate démographique OFGL
  (`tranche_population`), à l'échelle nationale, hors la commune auditée.
  Pas d'élargissement géographique supplémentaire à ce stade : à l'échelle
  nationale le groupe est déjà largement > `ScoringThresholds.min_peer_group_size`
  en pratique (voir `CommuneScoreCard.peer_group_size`, exposé pour que
  l'appelant puisse alerter si ce n'était pas le cas).
- `score_commune` : score global 0-100 = moyenne pondérée de deux
  sous-scores (poids : `settings.financial_health.weight`) :
  1. "niveau de dépense" : pour chacun des 6 postes OFGL
     (`settings.spending_items`), z-score de la commune vs son groupe de
     comparaison (en €/habitant), converti en note 0-100 ; moyenne des notes ;
  2. "santé financière" (`FinancialHealth`) : taux d'épargne brute (comparé
     aux pairs) et capacité de désendettement (échelle absolue ancrée sur le
     plafond national de référence de 12 ans).
  Sans le second, une commune qui dépense beaucoup parce qu'elle en a
  largement les moyens (ex. forte base fiscale industrielle) était classée
  comme une commune qui dépense trop et s'endette.

  Le poste "entretien" (voirie, espaces verts, bâtiments, nettoyage),
  reconstruit depuis les marchés publics DECP, reste calculé et affiché
  mais N'ENTRE PAS dans le score (`SpendingItemScore.in_score=False`) :
  donnée absente pour plus de la moitié des communes, et montants DECP
  déclarés souvent égaux au plafond d'un accord-cadre, voire erronés (un
  marché de 40 milliards d'euros constaté à Nice). Voir
  `balise.ingestion.decp.get_maintenance_spending_by_commune`.

Hypothèse simplificatrice assumée : pour chaque poste de dépense, dépenser
moins que le groupe de comparaison est considéré "efficient" et dépenser
plus est considéré "à surveiller"/"alerte". C'est une lecture raisonnable
pour un premier score global, mais elle ne capture pas les cas où une
dépense plus faible refléterait un sous-investissement (ex. dépenses
d'équipement) plutôt qu'une efficience réelle - à affiner si besoin.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from statistics import mean, median, pstdev

from balise.config import SETTINGS, Settings
from balise.ingestion import decp, ofgl
from balise.ingestion.decp import DecpError
from balise.normalization.spending import normalize_financial_data

MAINTENANCE_ITEM_KEY = "entretien"
MAINTENANCE_ITEM_LABEL = "Entretien (voirie, espaces verts, bâtiments)"


class ScoringError(Exception):
    """Erreur générique du module de scoring."""


@dataclass(frozen=True)
class SpendingItemScore:
    """Comparaison d'un poste de dépense (en €/habitant) à son groupe de pairs."""

    key: str
    label: str
    commune_par_habitant: float | None
    peer_median_par_habitant: float | None
    peer_count: int
    peer_values: tuple[float, ...]  # €/habitant de chaque pair, pour affichage de distribution
    z_score: float | None
    delta_pct: float | None  # (commune - médiane pairs) / médiane pairs
    qualification: str  # "efficient" | "conforme" | "a_surveiller" | "alerte" | "donnee_absente"
    item_score: int | None  # 0-100, None si donnee_absente
    in_score: bool = True  # False : poste affiché à titre informatif, hors score (poste "entretien")


@dataclass(frozen=True)
class FinancialHealth:
    """Santé financière de la commune : sa capacité à financer ses dépenses.

    - Taux d'épargne brute = épargne brute / recettes de fonctionnement : la
      part des recettes courantes qui reste une fois les dépenses courantes
      payées (pour rembourser la dette et investir). Comparé aux pairs
      (z-score inversé : plus d'épargne = meilleure note).
    - Capacité de désendettement = encours de dette / épargne brute : le
      nombre d'années d'épargne qu'il faudrait pour rembourser toute la
      dette. Note absolue : 0 an -> 100, plafond national de référence
      (12 ans) ou plus -> 0. Épargne brute nulle ou négative avec de la
      dette -> 0 (la commune ne dégage aucune ressource pour rembourser).

    Tous les montants viennent tels quels des agrégats OFGL ("Epargne
    brute", "Recettes de fonctionnement", "Encours de dette").
    """

    epargne_brute_par_habitant: float | None
    recettes_fonctionnement_par_habitant: float | None
    encours_dette_par_habitant: float | None
    taux_epargne_brute: float | None  # fraction (0.12 = 12 %)
    peer_taux_epargne_values: tuple[float, ...]
    peer_taux_epargne_median: float | None
    taux_epargne_qualification: str
    taux_epargne_note: int | None
    capacite_desendettement_annees: float | None  # None si épargne brute <= 0 ou donnée absente
    peer_capacite_desendettement_median: float | None
    desendettement_qualification: str
    desendettement_note: int | None
    epargne_brute_negative: bool
    score: int | None  # moyenne des notes disponibles, None si aucune


@dataclass(frozen=True)
class PeerCommune:
    """Une commune du groupe de comparaison (identité minimale, pour affichage)."""

    code_insee: str
    nom: str | None
    population: float | None


@dataclass(frozen=True)
class ContextInfo:
    """Contexte OFGL de la commune auditée vs son groupe de pairs (niveau de vie,
    caractère rural/touristique/montagne, présence de quartier prioritaire).

    Purement informatif : ces champs (OFGL_COLUMN_ALIASES: rural, montagne,
    touristique, qpv, tranche_revenu) sont présents dans la réponse OFGL mais
    n'influencent ni le groupe de comparaison ni le calcul du score lui-même
    - contrairement à _narrow_peer_group_by_population, on ne resserre pas le
    groupe sur ces critères (risque de le faire fondre sous
    min_peer_group_size en cumulant deux resserrements). On se contente de
    prévenir l'utilisateur quand le contexte diffère fortement de celui du
    groupe (voir balise.pipeline.context_note), pour l'aider à interpréter
    les écarts avec discernement plutôt que de les prendre au pied de la
    lettre.
    """

    commune_touristique: bool | None
    commune_montagne: bool | None
    commune_rural: bool | None
    commune_qpv: bool | None
    commune_tranche_revenu: str | None
    peer_touristique_share: float | None  # proportion de pairs touristiques (0-1), parmi ceux où le champ est connu
    peer_montagne_share: float | None
    peer_rural_share: float | None
    peer_qpv_share: float | None
    peer_revenu_median: float | None  # médiane des tranches de revenu (valeur numérique 0-5) des pairs


@dataclass(frozen=True)
class CommuneScoreCard:
    """Résultat complet du scoring d'une commune pour un exercice donné."""

    code_insee: str
    exercice: int | None
    strate_value: str
    peer_group_size: int
    global_score: int
    verdict: str  # "Efficace" | "Vigilance" | "Alerte"
    items: tuple[SpendingItemScore, ...]
    peers: tuple[PeerCommune, ...]
    peer_group_refined: bool = False  # groupe resserré par population (voir _narrow_peer_group_by_population)
    peer_group_heterogeneous: bool = False  # resserrement souhaitable mais impossible (pas assez de pairs)
    custom_peer_group: bool = False  # groupe choisi manuellement (score_commune_custom), pas la strate automatique
    custom_peer_unavailable: tuple[str, ...] = ()  # code_insee demandés mais sans donnée OFGL pour l'exercice
    context: ContextInfo | None = None
    spending_score: int | None = None  # sous-score "niveau de dépense" (postes in_score)
    health: FinancialHealth | None = None  # sous-score "santé financière"


def _qualify(z_score: float, thresholds=SETTINGS.scoring) -> str:
    if z_score >= thresholds.alert_abs_zscore:
        return "alerte"
    if z_score >= thresholds.watch_abs_zscore:
        return "a_surveiller"
    if z_score <= -thresholds.watch_abs_zscore:
        return "efficient"
    return "conforme"


def _item_score(z_score: float) -> int:
    """Convertit un z-score en note 0-100 (50 = moyenne du groupe de pairs)."""
    return round(max(0.0, min(100.0, 50 - 20 * z_score)))


def _verdict(global_score: int) -> str:
    if global_score < 45:
        return "Alerte"
    if global_score >= 70:
        return "Efficace"
    return "Vigilance"


def _build_item_score(
    key: str,
    label: str,
    commune_value: float | None,
    peer_values: list[float],
    settings: Settings,
) -> SpendingItemScore:
    """Compare une valeur (commune, en €/habitant) à son groupe de pairs (même unité)."""
    if commune_value is None or len(peer_values) < 2:
        return SpendingItemScore(
            key=key,
            label=label,
            commune_par_habitant=commune_value,
            peer_median_par_habitant=median(peer_values) if peer_values else None,
            peer_count=len(peer_values),
            peer_values=tuple(peer_values),
            z_score=None,
            delta_pct=None,
            qualification="donnee_absente",
            item_score=None,
        )

    peer_mean = mean(peer_values)
    peer_sd = pstdev(peer_values)
    z_score = 0.0 if peer_sd == 0 else (commune_value - peer_mean) / peer_sd
    peer_median = median(peer_values)
    delta_pct = None if peer_median == 0 else (commune_value - peer_median) / peer_median

    return SpendingItemScore(
        key=key,
        label=label,
        commune_par_habitant=commune_value,
        peer_median_par_habitant=peer_median,
        peer_count=len(peer_values),
        peer_values=tuple(peer_values),
        z_score=z_score,
        delta_pct=delta_pct,
        qualification=_qualify(z_score, settings.scoring),
        item_score=_item_score(z_score),
    )


def _maintenance_item_score(
    code_insee: str,
    commune_population: float | None,
    peers: list[dict],
    settings: Settings,
) -> SpendingItemScore:
    """6e poste, hors OFGL : dépenses d'entretien reconstruites depuis les marchés DECP.

    Contrairement aux 5 postes OFGL, ce n'est pas une dépense annuelle mais
    un cumul de marchés notifiés (voir balise.ingestion.decp.get_maintenance_spending_by_commune)
    — comparé aux pairs sur la même base, donc cohérent en relatif, mais à
    ne pas lire comme un flux budgétaire annuel.
    """
    try:
        totals = decp.get_maintenance_spending_by_commune(settings=settings)
    except DecpError:
        totals = {}

    commune_total = totals.get(code_insee)
    commune_value = (
        commune_total / commune_population if commune_total is not None and commune_population else None
    )

    peer_values: list[float] = []
    for peer in peers:
        peer_total = totals.get(peer["code_insee"])
        peer_population = peer.get("population")
        if peer_total is not None and peer_population:
            peer_values.append(peer_total / peer_population)

    item = _build_item_score(MAINTENANCE_ITEM_KEY, MAINTENANCE_ITEM_LABEL, commune_value, peer_values, settings)
    return replace(item, in_score=False)


def _taux_epargne(data: dict) -> float | None:
    epargne, recettes = data.get("epargne_brute"), data.get("recettes_de_fonctionnement")
    if epargne is None or recettes is None or recettes <= 0:
        return None
    return epargne / recettes


def _capacite_desendettement(data: dict) -> float | None:
    """Années (encours / épargne brute) ; 0 sans dette ; None si épargne <= 0 avec dette, ou donnée absente."""
    encours, epargne = data.get("encours_de_dette"), data.get("epargne_brute")
    if encours is None or epargne is None:
        return None
    if encours <= 0:
        return 0.0
    if epargne <= 0:
        return None
    return encours / epargne


def _build_financial_health(commune_data: dict, peers: list[dict], settings: Settings) -> FinancialHealth:
    cfg = settings.financial_health
    population = commune_data.get("population")

    def per_hab(key: str) -> float | None:
        value = commune_data.get(key)
        return value / population if value is not None and population else None

    # Taux d'épargne brute, comparé aux pairs (plus d'épargne = mieux : z inversé).
    taux = _taux_epargne(commune_data)
    peer_taux = [t for p in peers if (t := _taux_epargne(p)) is not None]
    taux_note: int | None = None
    taux_qualification = "donnee_absente"
    if taux is not None and len(peer_taux) >= 2:
        sd = pstdev(peer_taux)
        z = 0.0 if sd == 0 else (taux - mean(peer_taux)) / sd
        taux_note = _item_score(-z)
        taux_qualification = _qualify(-z, settings.scoring)

    # Capacité de désendettement, échelle absolue (plafond national de référence).
    encours, epargne = commune_data.get("encours_de_dette"), commune_data.get("epargne_brute")
    epargne_negative = epargne is not None and epargne <= 0 and (encours or 0) > 0
    annees = _capacite_desendettement(commune_data)
    peer_annees = [a for p in peers if (a := _capacite_desendettement(p)) is not None]
    dette_note: int | None = None
    dette_qualification = "donnee_absente"
    if epargne_negative:
        dette_note, dette_qualification = 0, "alerte"
    elif annees is not None:
        dette_note = round(max(0.0, min(100.0, 100 * (1 - annees / cfg.debt_capacity_ceiling_years))))
        if annees >= cfg.debt_capacity_ceiling_years:
            dette_qualification = "alerte"
        elif annees >= cfg.debt_capacity_watch_years:
            dette_qualification = "a_surveiller"
        else:
            dette_qualification = "conforme"

    notes = [n for n in (taux_note, dette_note) if n is not None]
    return FinancialHealth(
        epargne_brute_par_habitant=per_hab("epargne_brute"),
        recettes_fonctionnement_par_habitant=per_hab("recettes_de_fonctionnement"),
        encours_dette_par_habitant=per_hab("encours_de_dette"),
        taux_epargne_brute=taux,
        peer_taux_epargne_values=tuple(peer_taux),
        peer_taux_epargne_median=median(peer_taux) if peer_taux else None,
        taux_epargne_qualification=taux_qualification,
        taux_epargne_note=taux_note,
        capacite_desendettement_annees=annees,
        peer_capacite_desendettement_median=median(peer_annees) if peer_annees else None,
        desendettement_qualification=dette_qualification,
        desendettement_note=dette_note,
        epargne_brute_negative=epargne_negative,
        score=round(mean(notes)) if notes else None,
    )


def _combine_scores(spending_score: int, health_score: int | None, settings: Settings) -> int:
    if health_score is None:
        return spending_score
    w = settings.financial_health.weight
    return round((1 - w) * spending_score + w * health_score)


def build_peer_group(
    code_insee: str,
    strate_value: str,
    exercice: int | None,
    settings: Settings = SETTINGS,
    code_departement: str | None = None,
    code_region: str | None = None,
) -> list[dict]:
    """Communes de même strate démographique OFGL, hors la commune auditée."""
    return ofgl.get_peer_group_financial_data(
        strate_value,
        exercice=exercice,
        code_departement=code_departement,
        code_region=code_region,
        exclude_code_insee=code_insee,
        settings=settings,
    )


def _narrow_peer_group_by_population(
    commune_population: float | None,
    peers: list[dict],
    settings: Settings,
) -> tuple[list[dict], bool, bool]:
    """Affine le groupe de pairs (même strate OFGL) par proximité de population.

    La strate OFGL la plus haute ("100 000 habitants et plus") est ouverte :
    elle mélange sans distinction une ville de 100 000 habitants et Paris
    (2,1M), deux réalités budgétaires sans rapport. Quand la commune auditée
    s'écarte de plus de `peer_population_ratio_window` de la population
    médiane de son propre groupe de pairs, on resserre la comparaison aux
    communes d'ordre de grandeur comparable, à condition qu'il en reste
    assez pour rester statistiquement valable (`min_peer_group_size`). Si ce
    n'est pas possible (ex. Paris : aucune autre ville française n'est dans
    son ordre de grandeur), le groupe complet est conservé mais signalé
    comme hétérogène plutôt que de silencieusement produire une comparaison
    bancale.

    Retourne (groupe_retenu, a_ete_affine, est_heterogene_non_affinable).
    """
    peers_with_population = [p for p in peers if p.get("population")]
    if commune_population is None or len(peers_with_population) < settings.scoring.min_peer_group_size:
        return peers, False, False

    peer_median_population = median(p["population"] for p in peers_with_population)
    ratio = max(commune_population, peer_median_population) / max(
        1.0, min(commune_population, peer_median_population)
    )
    window = settings.scoring.peer_population_ratio_window
    if ratio <= window:
        return peers, False, False

    lo, hi = commune_population / window, commune_population * window
    narrowed = [p for p in peers if p.get("population") and lo <= p["population"] <= hi]
    if len(narrowed) >= settings.scoring.min_peer_group_size:
        return narrowed, True, False

    # Pas assez de communes d'ordre de grandeur comparable pour resserrer :
    # on garde le groupe complet, mais on le signale comme hétérogène.
    return peers, False, True


def _peer_flag_share(peers: list[dict], flag_key: str) -> float | None:
    """Proportion de pairs à True sur `flag_key`, parmi ceux où le champ est connu (non None)."""
    known = [p[flag_key] for p in peers if p.get(flag_key) is not None]
    if not known:
        return None
    return sum(1 for v in known if v) / len(known)


def _parse_revenu_tranche(raw_value) -> float | None:
    """Tranche de revenu OFGL (0-5) sous forme numérique, ou None si absente/non communiquée.

    Constaté en direct sur un lot réel de communes : le champ contient
    parfois "n.c." (non communiqué) plutôt qu'un code de tranche ou une
    valeur vide — une commune dont la donnée est juste absente, pas une
    erreur à faire remonter.
    """
    if raw_value in (None, ""):
        return None
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        return None


def _build_context_info(commune_data: dict, peers: list[dict]) -> ContextInfo:
    peer_revenus = [
        parsed for p in peers if (parsed := _parse_revenu_tranche(p.get("tranche_revenu"))) is not None
    ]
    commune_revenu = _parse_revenu_tranche(commune_data.get("tranche_revenu"))

    return ContextInfo(
        commune_touristique=commune_data.get("touristique"),
        commune_montagne=commune_data.get("montagne"),
        commune_rural=commune_data.get("rural"),
        commune_qpv=commune_data.get("qpv"),
        commune_tranche_revenu=str(int(commune_revenu)) if commune_revenu is not None else None,
        peer_touristique_share=_peer_flag_share(peers, "touristique"),
        peer_montagne_share=_peer_flag_share(peers, "montagne"),
        peer_rural_share=_peer_flag_share(peers, "rural"),
        peer_qpv_share=_peer_flag_share(peers, "qpv"),
        peer_revenu_median=median(peer_revenus) if peer_revenus else None,
    )


def _build_score_card(
    code_insee: str,
    commune_data: dict,
    peers: list[dict],
    exercice: int | None,
    settings: Settings,
    strate_value: str,
    peer_group_refined: bool = False,
    peer_group_heterogeneous: bool = False,
    custom_peer_group: bool = False,
    custom_peer_unavailable: tuple[str, ...] = (),
) -> CommuneScoreCard:
    """Calcule les écarts par poste et le score global à partir d'une commune + un groupe de pairs déjà résolu.

    Partagé par `score_commune` (groupe automatique par strate démographique)
    et `score_commune_custom` (groupe choisi manuellement) : les deux ne
    diffèrent que par la façon dont `peers` est constitué en amont.
    """
    commune_norm = normalize_financial_data(commune_data, settings=settings)
    peers_norm = [normalize_financial_data(p, settings=settings) for p in peers]

    items: list[SpendingItemScore] = []
    for item in settings.spending_items:
        commune_value = commune_norm[item.key]
        peer_values = [v[item.key] for v in peers_norm if v[item.key] is not None]
        items.append(_build_item_score(item.key, item.label, commune_value, peer_values, settings))

    items.append(_maintenance_item_score(code_insee, commune_data.get("population"), peers, settings))

    scored = [it.item_score for it in items if it.in_score and it.item_score is not None]
    spending_score = round(mean(scored)) if scored else 50
    health = _build_financial_health(commune_data, peers, settings)
    global_score = _combine_scores(spending_score, health.score, settings)

    peer_communes = tuple(
        sorted(
            (
                PeerCommune(code_insee=p["code_insee"], nom=p.get("nom"), population=p.get("population"))
                for p in peers
            ),
            key=lambda p: p.population or 0,
            reverse=True,
        )
    )

    return CommuneScoreCard(
        code_insee=code_insee,
        exercice=exercice,
        strate_value=strate_value,
        peer_group_size=len(peers),
        global_score=global_score,
        verdict=_verdict(global_score),
        items=tuple(items),
        peers=peer_communes,
        peer_group_refined=peer_group_refined,
        peer_group_heterogeneous=peer_group_heterogeneous,
        context=_build_context_info(commune_data, peers),
        custom_peer_group=custom_peer_group,
        custom_peer_unavailable=custom_peer_unavailable,
        spending_score=spending_score,
        health=health,
    )


def score_commune(
    code_insee: str,
    exercice: int | None = None,
    settings: Settings = SETTINGS,
) -> CommuneScoreCard:
    """Calcule le score d'efficacité budgétaire d'une commune vs son groupe de pairs (strate OFGL)."""
    commune_data = ofgl.get_financial_data(code_insee, exercice=exercice, settings=settings)
    if commune_data is None:
        if exercice is not None:
            raise ScoringError(
                f"Aucune donnée OFGL pour la commune {code_insee} sur l'exercice {exercice}. "
                "Les comptes OFGL démarrent en général en 2014-2017 et s'arrêtent 1 à 2 ans "
                "avant l'année en cours (délai de publication)."
            )
        raise ScoringError(f"Aucune donnée OFGL pour la commune {code_insee}.")

    strate_value = commune_data.get("strate")
    if not strate_value:
        raise ScoringError(f"Strate démographique OFGL introuvable pour la commune {code_insee}.")

    peers = build_peer_group(code_insee, strate_value, exercice, settings=settings)
    peers, peer_group_refined, peer_group_heterogeneous = _narrow_peer_group_by_population(
        commune_data.get("population"), peers, settings
    )

    return _build_score_card(
        code_insee=code_insee,
        commune_data=commune_data,
        peers=peers,
        exercice=exercice,
        settings=settings,
        strate_value=str(strate_value),
        peer_group_refined=peer_group_refined,
        peer_group_heterogeneous=peer_group_heterogeneous,
    )


def score_commune_custom(
    code_insee: str,
    peer_codes_insee: list[str],
    exercice: int | None = None,
    settings: Settings = SETTINGS,
) -> CommuneScoreCard:
    """Calcule le score d'une commune contre un groupe de comparaison choisi manuellement.

    Contrairement à `score_commune` (groupe automatique par strate
    démographique OFGL), les pairs sont ici fournis explicitement par
    l'appelant (ex. l'utilisateur, via l'interface). Avec peu de communes
    choisies, `_build_item_score` retombe sur "donnee_absente" dès qu'il y a
    moins de 2 valeurs de pairs exploitables (pas de z-score fiable à partir
    d'une seule comparaison) : c'est intentionnel, pas un bug. Les codes
    INSEE demandés mais sans donnée OFGL pour l'exercice sont exclus du
    groupe et listés dans `CommuneScoreCard.custom_peer_unavailable`, plutôt
    que de faire échouer tout le calcul.
    """
    commune_data = ofgl.get_financial_data(code_insee, exercice=exercice, settings=settings)
    if commune_data is None:
        if exercice is not None:
            raise ScoringError(
                f"Aucune donnée OFGL pour la commune {code_insee} sur l'exercice {exercice}. "
                "Les comptes OFGL démarrent en général en 2014-2017 et s'arrêtent 1 à 2 ans "
                "avant l'année en cours (délai de publication)."
            )
        raise ScoringError(f"Aucune donnée OFGL pour la commune {code_insee}.")

    peers: list[dict] = []
    unavailable: list[str] = []
    seen: set[str] = set()
    for peer_code in peer_codes_insee:
        if peer_code == code_insee or peer_code in seen:
            continue
        seen.add(peer_code)
        peer_data = ofgl.get_financial_data(peer_code, exercice=exercice, settings=settings)
        if peer_data is None:
            unavailable.append(peer_code)
            continue
        peers.append(peer_data)

    return _build_score_card(
        code_insee=code_insee,
        commune_data=commune_data,
        peers=peers,
        exercice=exercice,
        settings=settings,
        strate_value=str(commune_data.get("strate") or ""),
        custom_peer_group=True,
        custom_peer_unavailable=tuple(unavailable),
    )
