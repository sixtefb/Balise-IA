"""Orchestration complète d'un audit : identité + score + marchés notables.

Point d'entrée unique utilisé par `audit.py` (CLI) et le serveur HTTP
(`server.py`), pour éviter que les deux ne divergent sur l'enchaînement des
appels aux modules d'ingestion/scoring.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from balise.config import OFGL_REVENU_LABELS, OFGL_STRATE_LABELS, SETTINGS, Settings, ranking_exclusion_reason
from balise.ingestion import decp, insee_demographie
from balise.ingestion.decp import DecpError
from balise.ingestion.insee import (
    CommuneAmbiguousError,
    CommuneNotFoundError,
    InseeError,
    resolve_commune,
)
from balise.models import CommuneIdentity
from balise.scoring import (
    CommuneScoreCard,
    FinancialHealth,
    ScoringError,
    score_commune,
    score_commune_custom,
)

__all__ = [
    "AuditError",
    "AuditResult",
    "CommuneAmbiguousError",
    "CommuneNotFoundError",
    "DECP_LOW_COVERAGE_THRESHOLD",
    "InseeError",
    "MAX_HISTORY_YEARS",
    "ScoringError",
    "SourceUnavailableError",
    "audit_to_dict",
    "context_note",
    "custom_compare_note",
    "decp_coverage_note",
    "peer_group_note",
    "run_audit",
    "run_history",
    "statuses_by_exercice",
    "strate_label",
]

# Seuil de partage minimal (proportion de pairs partageant le même
# caractère touristique/montagne/QPV) en dessous duquel on considère que la
# commune s'écarte du contexte de son groupe de comparaison.
CONTEXT_FLAG_SHARE_THRESHOLD = 0.2
# Écart minimal (en nombre de tranches, sur une échelle 0-5) de revenu
# imposable par habitant à partir duquel on signale un contexte de niveau
# de vie différent.
CONTEXT_REVENU_TRANCHE_GAP = 2

# Chaque année d'historique = les comptes de toute la strate pour cet exercice
# (quelques secondes si le cache ne les a pas). Chargé à la demande côté interface (bouton "Voir
# l'évolution"), pas automatiquement à chaque audit.
MAX_HISTORY_YEARS = 10
# Nombre maximal de colonnes de la grille de couverture du PDF.
MAX_COVER_YEARS = 5


class AuditError(Exception):
    """Erreur générique lors de la constitution d'un audit (enveloppe ScoringError/DecpError)."""


class SourceUnavailableError(AuditError):
    """Une source indispensable au score ne répond pas : à réessayer plus tard."""


@dataclass(frozen=True)
class AuditResult:
    commune: CommuneIdentity
    score_card: CommuneScoreCard
    marches_notables: tuple[dict, ...]
    marches_total_count: int
    demographie: dict | None
    generated_at: str
    data_freshness: dict[str, str | None]
    custom_compare_note: str | None = None
    marches_indisponibles: bool = False


def strate_label(score_card: CommuneScoreCard) -> str:
    """Libellé humain de la strate démographique OFGL utilisée pour le groupe de pairs."""
    if score_card.custom_peer_group:
        return "groupe personnalisé"
    return OFGL_STRATE_LABELS.get(score_card.strate_value, f"strate {score_card.strate_value}")


def custom_compare_note(
    score_card: CommuneScoreCard,
    unresolved_names: list[str] | None = None,
    settings: Settings = SETTINGS,
) -> str | None:
    """Explication à afficher quand la comparaison se fait contre un groupe choisi manuellement.

    Contrairement au groupe automatique (strate démographique OFGL), rien ne
    garantit que le nombre de communes choisies soit statistiquement
    représentatif : avec moins de deux pairs exploitables, chaque poste
    retombe sur "donnee_absente" (voir score_commune_custom) plutôt que
    d'afficher un écart trompeur.
    """
    if not score_card.custom_peer_group:
        return None

    parts: list[str] = []
    if score_card.peer_group_size < 2:
        parts.append(
            "Comparaison à un groupe choisi manuellement, mais avec moins de deux communes "
            "exploitables : aucun écart n'est calculé (il faut au moins deux communes de "
            "comparaison pour un écart significatif), au lieu du groupe automatique par strate "
            "démographique."
        )
    elif score_card.peer_group_size < settings.scoring.min_peer_group_size:
        parts.append(
            f"Comparaison à {score_card.peer_group_size} commune(s) choisie(s) manuellement, au lieu "
            "du groupe automatique par strate démographique : avec aussi peu de communes, l'écart-type "
            "est peu représentatif — à lire comme une comparaison directe plutôt qu'un signal "
            "statistique robuste."
        )
    else:
        parts.append(
            f"Comparaison à {score_card.peer_group_size} communes choisies manuellement, au lieu du "
            "groupe automatique par strate démographique."
        )
    if unresolved_names:
        parts.append(f"Introuvable(s), donc ignorée(s) : {', '.join(unresolved_names)}.")
    if score_card.custom_peer_unavailable:
        parts.append(
            "Pas de données OFGL pour cet exercice, donc ignorée(s) : "
            f"{', '.join(score_card.custom_peer_unavailable)}."
        )
    return " ".join(parts)


def peer_group_note(score_card: CommuneScoreCard) -> str | None:
    """Explication à afficher quand le groupe de comparaison a été affiné ou reste hétérogène.

    Voir balise.scoring._narrow_peer_group_by_population : la strate OFGL la
    plus haute ("100 000 habitants et plus") est ouverte et peut mélanger
    des villes de tailles très différentes. Ne s'applique pas à un groupe
    choisi manuellement (voir custom_compare_note dans ce cas).
    """
    if score_card.custom_peer_group:
        return None
    if score_card.peer_group_refined:
        return (
            "Comparaison resserrée aux communes de la strate dont la population est du même "
            "ordre de grandeur (la strate complète est trop large pour rester pertinente pour "
            "les grandes villes)."
        )
    if score_card.peer_group_heterogeneous:
        return (
            "Cette commune est nettement plus grande ou plus petite que la médiane de sa strate "
            "démographique, et il n'y a pas assez d'autres communes d'ordre de grandeur comparable "
            "pour resserrer la comparaison : les écarts mesurés sont à interpréter avec prudence."
        )
    return None


_CONTEXT_FLAG_LABELS = {
    "touristique": "touristique",
    "montagne": "de montagne",
    "qpv": "avec quartier prioritaire de la ville",
    "rural": "rurale",
}


def context_note(score_card: CommuneScoreCard, settings: Settings = SETTINGS) -> str | None:
    """Avertissement quand le contexte OFGL de la commune (niveau de vie, caractère
    rural/touristique/montagne, présence de QPV) diffère fortement de celui de son
    groupe de comparaison — informatif seulement, n'a pas influencé le score lui-même
    (voir balise.scoring.ContextInfo). Une commune touristique comparée à des communes
    qui ne le sont pas peut par exemple avoir des dépenses d'entretien plus élevées sans
    que ce soit un signe d'inefficacité (population saisonnière non comptée dans le
    recensement).
    """
    context = score_card.context
    if context is None:
        return None

    mismatches = []
    for flag_key, label in _CONTEXT_FLAG_LABELS.items():
        commune_flag = getattr(context, f"commune_{flag_key}")
        peer_share = getattr(context, f"peer_{flag_key}_share")
        if commune_flag is True and peer_share is not None and peer_share < CONTEXT_FLAG_SHARE_THRESHOLD:
            mismatches.append(f"commune {label} (contrairement à la plupart de son groupe de comparaison)")

    if (
        context.commune_tranche_revenu is not None
        and context.peer_revenu_median is not None
        and abs(float(context.commune_tranche_revenu) - context.peer_revenu_median) >= CONTEXT_REVENU_TRANCHE_GAP
    ):
        commune_label = OFGL_REVENU_LABELS.get(context.commune_tranche_revenu, context.commune_tranche_revenu)
        mismatches.append(f"niveau de vie ({commune_label} de revenu imposable par habitant) sensiblement différent de la médiane de son groupe de comparaison")

    if not mismatches:
        return None
    return "Contexte à prendre en compte pour interpréter les écarts : " + " ; ".join(mismatches) + "."


# DECP est un système déclaratif : rien n'oblige une commune à publier tous
# ses marchés, et la rigueur de publication varie énormément d'une commune à
# l'autre. Sous ce seuil (nombre de marchés distincts retrouvés, tous
# exercices confondus), une valeur basse au poste "Entretien" (ou peu de
# marchés notables) est probablement le signe d'une faible couverture
# déclarative plutôt que d'une réelle absence de dépense - seuil empirique,
# pas une mesure statistique rigoureuse.
DECP_LOW_COVERAGE_THRESHOLD = 3


def decp_coverage_note(marches_total_count: int, indisponible: bool = False) -> str | None:
    """Avertissement de complétude déclarative DECP, si peu de marchés ont été retrouvés.

    Ne modifie ni ne filtre aucune donnée : signale seulement que l'absence
    de marchés notables peut refléter une faible publication par la commune
    plutôt qu'une absence réelle de dépense (DECP est déclaratif, pas
    exhaustif par construction).
    """
    if indisponible:
        return (
            "La source des marchés publics (DECP) n'a pas répondu au moment de l'analyse : les marchés "
            "de la commune ne sont pas affichés. Relancez l'analyse dans quelques minutes."
        )
    if marches_total_count >= DECP_LOW_COVERAGE_THRESHOLD:
        return None
    if marches_total_count == 0:
        return (
            "Aucun marché public trouvé dans les données DECP pour cette commune. DECP est "
            "un système déclaratif : cette absence peut refléter une faible publication par la "
            "commune plutôt qu'une absence réelle de marchés (notamment pour le poste "
            "\"Entretien\", reconstruit à partir de ces mêmes données)."
        )
    return (
        f"Seulement {marches_total_count} marché(s) public(s) trouvé(s) dans les données DECP pour "
        "cette commune. DECP est un système déclaratif : ce nombre peut refléter une couverture "
        "déclarative incomplète plutôt qu'une réelle sobriété (notamment pour le poste "
        "\"Entretien\", reconstruit à partir de ces mêmes données)."
    )


# Un marché dont le montant dépasse le budget de fonctionnement annuel
# entier de la commune (agrégat OFGL "charges_de_fonctionnement", en valeur
# absolue, pas €/habitant) est presque certainement une anomalie de saisie
# (unité, décimale...) plutôt qu'un marché réel - constaté en direct sur un
# cas concret (~99,999 milliards d'euros pour de la maintenance
# d'équipements hospitaliers). Ne PAS filtrer/plafonner cette valeur (le
# montant affiché reste celui de la source) : seulement la signaler, pour
# que l'utilisateur sache qu'elle mérite une vérification avant d'être prise
# au pied de la lettre.
MARKET_OUTLIER_BUDGET_RATIO = 1.0


def _flag_outlier_markets(grouped_markets: list[dict], budget_reference: float | None) -> list[dict]:
    """Ajoute `montant_exceptionnel: bool` à chaque marché groupé, sans modifier `montant`."""
    if not budget_reference or budget_reference <= 0:
        return [{**m, "montant_exceptionnel": False} for m in grouped_markets]
    threshold = budget_reference * MARKET_OUTLIER_BUDGET_RATIO
    return [{**m, "montant_exceptionnel": (m.get("montant") or 0) > threshold} for m in grouped_markets]


# Beaucoup de marchés DECP sont allotis : un même marché à bons de commande
# ou accord-cadre ("2023/004", "2020-053"...) est décliné en plusieurs lots
# (un par corps de métier), chacun publié comme un enregistrement séparé.
# Ce n'est pas un doublon de données, mais ça se présente comme tel à
# l'affichage si on liste chaque lot individuellement — on les regroupe donc
# sous une seule entrée par référence de marché détectée dans l'objet.
_MARKET_REFERENCE_RE = re.compile(r"\b(\d{4}[/-]\d{2,4})\b")
_PLACEHOLDER_ID = "0000000000000000"


def _market_group_key(market: dict, index: int) -> str:
    match = _MARKET_REFERENCE_RE.search(market.get("objet") or "")
    if match:
        return match.group(1)
    market_id = market.get("id")
    if market_id and market_id != _PLACEHOLDER_ID:
        return market_id
    # Ni référence détectable dans l'objet, ni id fiable (beaucoup de
    # marchés DECP partagent le même id "0000000000000000") : on garde ce
    # marché seul plutôt que de risquer de le mélanger à un autre sans lien.
    return f"__singleton_{index}"


def _group_markets(markets: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for i, market in enumerate(markets):
        groups.setdefault(_market_group_key(market, i), []).append(market)

    grouped = []
    for reference, lots in groups.items():
        lots_by_montant = sorted(lots, key=lambda lot: lot.get("montant") or 0, reverse=True)
        titulaires = sorted({lot["titulaire_denomination"] for lot in lots if lot.get("titulaire_denomination")})
        dates = [lot["date_notification"] for lot in lots if lot.get("date_notification")]
        grouped.append(
            {
                "reference": None if reference.startswith("__singleton_") else reference,
                "objet": lots_by_montant[0].get("objet"),
                "montant": sum(lot.get("montant") or 0 for lot in lots),
                "lot_count": len(lots),
                "titulaires": titulaires,
                "date_notification": min(dates) if dates else None,
            }
        )
    return sorted(grouped, key=lambda g: g["montant"] or 0, reverse=True)


OFGL_UNAVAILABLE_MESSAGE = (
    "La source des comptes des communes (OFGL) ne répond pas pour le moment. Réessayez dans quelques minutes."
)


def _markets_or_none(siren: str | None, settings: Settings) -> list[dict] | None:
    """Marchés de la commune, ou None si la source n'a pas répondu."""
    if not siren:
        return []
    try:
        return decp.get_markets_for_commune(siren, settings=settings)
    except DecpError:
        return None


def run_audit(
    commune_nom: str,
    code_postal: str,
    exercice: int | None = None,
    settings: Settings = SETTINGS,
    use_cache: bool = True,
    markets_limit: int = 8,
    compare_to: list[tuple[str, str]] | None = None,
) -> AuditResult:
    """Résout la commune, calcule son score budgétaire et récupère ses marchés notables.

    `compare_to` (optionnel) : liste de (nom, code_postal) de communes
    choisies manuellement pour remplacer le groupe de comparaison
    automatique (strate démographique OFGL) par un groupe personnalisé (voir
    balise.scoring.score_commune_custom). Les communes introuvables sont
    ignorées silencieusement au niveau de la résolution (signalées ensuite
    via `custom_compare_note`) plutôt que de faire échouer tout l'audit.

    Lève CommuneNotFoundError/CommuneAmbiguousError/InseeError (résolution
    commune) ou AuditError (score OFGL indisponible pour cette commune).
    """
    commune = resolve_commune(commune_nom, code_postal, settings=settings, use_cache=use_cache)

    from balise.ingestion import ofgl  # import tardif : évite un cycle avec balise.scoring

    # Marchés et démographie viennent d'autres sources que les comptes : on
    # les demande pendant que le score se calcule.
    with ThreadPoolExecutor(max_workers=2) as pool:
        marches_future = pool.submit(_markets_or_none, commune.siren, settings)
        demographie_future = pool.submit(insee_demographie.get_age_breakdown, commune.code_insee, settings=settings)
        try:
            score_card, compare_note, budget_reference = _score_for_audit(
                commune, exercice, compare_to, settings, use_cache
            )
        except ScoringError as exc:
            raise AuditError(str(exc)) from exc
        except ofgl.OfglError as exc:
            raise SourceUnavailableError(OFGL_UNAVAILABLE_MESSAGE) from exc
        marches = marches_future.result()
        demographie = demographie_future.result()

    marches_grouped = _flag_outlier_markets(_group_markets(marches or []), budget_reference)
    marches_notables = tuple(marches_grouped[:markets_limit])

    ofgl_freshness = ofgl.get_data_freshness(commune.code_insee, settings=settings)
    decp_freshness = decp.get_markets_freshness(commune.siren, settings=settings) if commune.siren else None
    entretien_freshness = decp.get_maintenance_freshness(settings=settings)
    data_freshness = {
        "ofgl": ofgl_freshness.isoformat() if ofgl_freshness else None,
        "decp_marches": decp_freshness.isoformat() if decp_freshness else None,
        "decp_entretien": entretien_freshness.isoformat() if entretien_freshness else None,
    }

    return AuditResult(
        commune=commune,
        score_card=score_card,
        marches_notables=marches_notables,
        marches_total_count=len(marches_grouped),
        demographie=demographie,
        generated_at=datetime.now(timezone.utc).isoformat(),
        data_freshness=data_freshness,
        custom_compare_note=compare_note,
        marches_indisponibles=marches is None,
    )


def _score_for_audit(
    commune: CommuneIdentity,
    exercice: int | None,
    compare_to: list[tuple[str, str]] | None,
    settings: Settings,
    use_cache: bool,
) -> tuple[CommuneScoreCard, str | None, float | None]:
    """Score, note du groupe choisi et budget de fonctionnement (repère des montants exceptionnels)."""
    from balise.ingestion import ofgl  # import tardif : évite un cycle avec balise.scoring

    resolved_exercice = exercice if exercice is not None else ofgl.latest_exercice(
        commune.code_insee, settings=settings
    )

    compare_note: str | None = None
    if compare_to:
        peer_codes: list[str] = []
        unresolved_names: list[str] = []

        def load_peer(pair: tuple[str, str]) -> str | None:
            """Code INSEE d'une commune choisie, ses comptes déjà mis en cache pour la suite."""
            try:
                code_insee = resolve_commune(*pair, settings=settings, use_cache=use_cache).code_insee
            except (CommuneNotFoundError, CommuneAmbiguousError):
                return None
            ofgl.get_financial_data(code_insee, exercice=resolved_exercice, settings=settings)
            return code_insee

        with ThreadPoolExecutor(max_workers=4) as pool:
            for (nom, cp), code_insee in zip(compare_to, pool.map(load_peer, compare_to)):
                if code_insee is None:
                    unresolved_names.append(f"{nom} ({cp})")
                else:
                    peer_codes.append(code_insee)

        score_card = score_commune_custom(
            commune.code_insee, peer_codes, exercice=resolved_exercice, settings=settings
        )
        compare_note = custom_compare_note(score_card, unresolved_names, settings=settings)
    else:
        score_card = score_commune(commune.code_insee, exercice=resolved_exercice, settings=settings)

    commune_financials = ofgl.get_financial_data(commune.code_insee, exercice=resolved_exercice, settings=settings)
    budget_reference = (commune_financials or {}).get("charges_de_fonctionnement")
    return score_card, compare_note, budget_reference


def run_history(
    commune_nom: str,
    code_postal: str,
    years: int = 5,
    settings: Settings = SETTINGS,
    use_cache: bool = True,
) -> dict:
    """Évolution du score sur plusieurs exercices, du plus récent en remontant.

    Coûteux (une requête nationale OFGL par exercice manquant du cache) :
    à déclencher explicitement (bouton dans l'interface), pas à chaque audit.
    Les exercices sans donnée OFGL exploitable sont silencieusement omis.
    """
    years = max(1, min(years, MAX_HISTORY_YEARS))
    commune = resolve_commune(commune_nom, code_postal, settings=settings, use_cache=use_cache)

    from balise.ingestion import ofgl  # import tardif : évite un cycle avec balise.scoring

    def score_for(exercice: int) -> CommuneScoreCard | None:
        try:
            return score_commune(commune.code_insee, exercice=exercice, settings=settings)
        except ScoringError:
            return None

    try:
        latest = ofgl.latest_exercice(commune.code_insee, settings=settings)
        if latest is None:
            raise AuditError(f"Aucun exercice OFGL disponible pour la commune {commune.code_insee}.")
        exercices = range(latest, latest - years, -1)
        with ThreadPoolExecutor(max_workers=3) as pool:
            cards = list(pool.map(score_for, exercices))
    except ofgl.OfglError as exc:
        raise SourceUnavailableError(OFGL_UNAVAILABLE_MESSAGE) from exc

    points = []
    for exercice, card in zip(exercices, cards):
        if card is None:
            continue
        points.append(
            {
                "exercice": exercice,
                "global_score": card.global_score,
                "verdict": card.verdict,
                "depenses_score": card.spending_score,
                "sante_financiere_score": card.health.score if card.health else None,
                "peer_group_size": card.peer_group_size,
                "categories": [
                    {
                        "key": it.key,
                        "label": it.label,
                        "commune_par_habitant": it.commune_par_habitant,
                        "peer_median_par_habitant": it.peer_median_par_habitant,
                        "delta_pct": it.delta_pct,
                        "qualification": it.qualification,
                    }
                    for it in card.items
                ],
            }
        )
    points.sort(key=lambda p: p["exercice"])

    return {
        "commune": {"nom": commune.nom, "code_insee": commune.code_insee},
        "years": points,
    }


def statuses_by_exercice(result: AuditResult, settings: Settings = SETTINGS) -> list[dict]:
    """Statut de chaque poste pour l'exercice du rapport et les précédents déjà chargés.

    Alimente la grille de couverture du PDF, du plus ancien au plus récent.
    Même calcul que `run_audit`/`run_history` (`score_commune` ou
    `score_commune_custom`), mais sans jamais appeler le réseau : on remonte
    les exercices un par un et on s'arrête au premier qui n'est pas en cache.
    Le bouton "Voir l'évolution" est ce qui les charge.

    Les postes hors score ("entretien") ne figurent que dans l'exercice du
    rapport : ce sont des cumuls de marchés, pas des dépenses annuelles.
    """
    from balise.ingestion import ofgl  # import tardif : évite un cycle avec balise.scoring

    card = result.score_card
    points = [{"exercice": card.exercice, "statuts": {it.key: it.qualification for it in card.items}}]
    if card.exercice is None:
        return points
    pairs_choisis = [p.code_insee for p in card.peers] + list(card.custom_peer_unavailable)
    for exercice in range(card.exercice - 1, card.exercice - MAX_COVER_YEARS, -1):
        try:
            if card.custom_peer_group:
                precedente = score_commune_custom(card.code_insee, pairs_choisis, exercice=exercice, settings=settings)
            else:
                donnees = ofgl.get_financial_data(card.code_insee, exercice=exercice, settings=settings)
                strate = (donnees or {}).get("strate")
                if not strate or not ofgl.peer_group_is_cached(strate, exercice, settings=settings):
                    break
                precedente = score_commune(card.code_insee, exercice=exercice, settings=settings)
        except (ScoringError, ofgl.OfglError):
            break
        points.append(
            {"exercice": exercice, "statuts": {it.key: it.qualification for it in precedente.items if it.in_score}}
        )
    return points[::-1]


def financial_health_to_dict(health: FinancialHealth | None) -> dict | None:
    if health is None:
        return None
    return {
        "score": health.score,
        "epargne_brute_par_habitant": health.epargne_brute_par_habitant,
        "recettes_fonctionnement_par_habitant": health.recettes_fonctionnement_par_habitant,
        "encours_dette_par_habitant": health.encours_dette_par_habitant,
        "taux_epargne_brute": health.taux_epargne_brute,
        "peer_taux_epargne_median": health.peer_taux_epargne_median,
        "peer_taux_epargne_values": list(health.peer_taux_epargne_values),
        "taux_epargne_qualification": health.taux_epargne_qualification,
        "taux_epargne_note": health.taux_epargne_note,
        "capacite_desendettement_annees": health.capacite_desendettement_annees,
        "peer_capacite_desendettement_median": health.peer_capacite_desendettement_median,
        "desendettement_qualification": health.desendettement_qualification,
        "desendettement_note": health.desendettement_note,
        "epargne_brute_negative": health.epargne_brute_negative,
        "plafond_desendettement_annees": SETTINGS.financial_health.debt_capacity_ceiling_years,
    }


def audit_to_dict(result: AuditResult) -> dict:
    """Sérialise un AuditResult pour l'API HTTP / le rendu du rapport."""
    commune = result.commune
    card = result.score_card
    return {
        "commune": {
            "nom": commune.nom,
            "code_insee": commune.code_insee,
            "siren": commune.siren,
            "codes_postaux": list(commune.codes_postaux),
            "population": commune.population,
            "departement": commune.departement,
            "code_departement": commune.code_departement,
            "region": commune.region,
            "code_region": commune.code_region,
            "epci": commune.epci,
        },
        "exercice": card.exercice,
        "strate_label": strate_label(card),
        "peer_group_size": card.peer_group_size,
        "peer_group_note": peer_group_note(card),
        "context_note": context_note(card),
        "custom_peer_group": card.custom_peer_group,
        "custom_compare_note": result.custom_compare_note,
        "score": {
            "global": card.global_score,
            "verdict": card.verdict,
            "depenses": card.spending_score,
            "sante_financiere": card.health.score if card.health else None,
            "poids_sante_financiere": SETTINGS.financial_health.weight,
        },
        "sante_financiere": financial_health_to_dict(card.health),
        "ranking_exclusion_note": ranking_exclusion_reason(commune.code_insee),
        "categories": [
            {
                "key": it.key,
                "label": it.label,
                "commune_par_habitant": it.commune_par_habitant,
                "peer_median_par_habitant": it.peer_median_par_habitant,
                "delta_pct": it.delta_pct,
                "peer_count": it.peer_count,
                "peer_values": list(it.peer_values),
                "qualification": it.qualification,
                "in_score": it.in_score,
            }
            for it in card.items
        ],
        "peer_communes": [
            {"code_insee": p.code_insee, "nom": p.nom, "population": p.population} for p in card.peers
        ],
        "marches_notables": [
            {
                "reference": m.get("reference"),
                "objet": m.get("objet"),
                "montant": m.get("montant"),
                "lot_count": m.get("lot_count"),
                "date_notification": m.get("date_notification"),
                "titulaires": m.get("titulaires") or [],
                "montant_exceptionnel": m.get("montant_exceptionnel", False),
            }
            for m in result.marches_notables
        ],
        "marches_total_count": result.marches_total_count,
        "decp_coverage_note": decp_coverage_note(result.marches_total_count, result.marches_indisponibles),
        "demographie": result.demographie,
        "generated_at": result.generated_at,
        "data_freshness": result.data_freshness,
    }
