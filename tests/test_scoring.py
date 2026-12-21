from __future__ import annotations

import pytest

from balise import scoring
from balise.ingestion.decp import DecpError

COMMUNE_DATA = {
    "code_insee": "99999",
    "population": 1000.0,
    "strate": "8",
    "charges_de_fonctionnement": 1_000_000.0,  # 1000 €/hab : pile la moyenne des pairs -> conforme
    "charges_de_personnel": 500_000.0,  # 500 €/hab : nettement sous les pairs -> efficient
    "achats_et_charges_externes": 300_000.0,  # identique à tous les pairs (sd=0) -> conforme
    "depenses_d_equipement": 300_000.0,  # identique à tous les pairs (sd=0) -> conforme
    "encours_de_dette": 1_600_000.0,  # 1600 €/hab : très au-dessus des pairs -> alerte
    "subventions_associations": 200_000.0,  # 200 €/hab : pile la moyenne des pairs -> conforme
}

PEERS = [
    {
        "code_insee": f"0000{i}",
        "nom": f"Peer{i}",
        "population": 1000.0,
        "charges_de_fonctionnement": (800_000 + i * 100_000),
        "charges_de_personnel": (700_000 + i * 100_000),
        "achats_et_charges_externes": 300_000.0,
        "depenses_d_equipement": 300_000.0,
        "encours_de_dette": (400_000 + i * 100_000),
        "subventions_associations": (150_000 + i * 25_000),
    }
    for i in range(5)
]

MAINTENANCE_TOTALS = {
    "99999": 50_000.0,  # 50 €/hab : pile la moyenne des pairs -> conforme
    "00000": 40_000.0,
    "00001": 45_000.0,
    "00002": 50_000.0,
    "00003": 55_000.0,
    "00004": 60_000.0,
}


ALL_COMMUNES_BY_CODE = {"99999": COMMUNE_DATA, **{p["code_insee"]: p for p in PEERS}}


@pytest.fixture
def mocked_sources_custom(monkeypatch):
    """Comme mocked_sources, mais get_financial_data répond pour n'importe lequel des PEERS
    (utilisé pour tester score_commune_custom, qui interroge chaque pair individuellement)."""
    monkeypatch.setattr(
        scoring.ofgl,
        "get_financial_data",
        lambda code_insee, exercice=None, settings=None: ALL_COMMUNES_BY_CODE.get(code_insee),
    )
    monkeypatch.setattr(
        scoring.decp,
        "get_maintenance_spending_by_commune",
        lambda settings=None: dict(MAINTENANCE_TOTALS),
    )


@pytest.fixture
def mocked_sources(monkeypatch):
    monkeypatch.setattr(scoring.ofgl, "get_financial_data", lambda code_insee, exercice=None, settings=None: (
        COMMUNE_DATA if code_insee == "99999" else None
    ))
    monkeypatch.setattr(
        scoring.ofgl,
        "get_peer_group_financial_data",
        lambda strate_value, **kwargs: list(PEERS),
    )
    monkeypatch.setattr(
        scoring.decp,
        "get_maintenance_spending_by_commune",
        lambda settings=None: dict(MAINTENANCE_TOTALS),
    )


def test_score_commune_qualifications(mocked_sources):
    card = scoring.score_commune("99999", exercice=2024)

    assert card.strate_value == "8"
    assert card.peer_group_size == 5
    assert len(card.items) == 7

    by_key = {it.key: it for it in card.items}
    assert by_key["charges_de_fonctionnement"].qualification == "conforme"
    assert by_key["charges_de_personnel"].qualification == "efficient"
    assert by_key["achats_et_charges_externes"].qualification == "conforme"
    assert by_key["achats_et_charges_externes"].z_score == 0.0
    assert by_key["depenses_d_equipement"].qualification == "conforme"
    assert by_key["encours_de_dette"].qualification == "alerte"
    assert by_key["encours_de_dette"].z_score > 2.0
    assert by_key["subventions_associations"].qualification == "conforme"
    assert by_key["subventions_associations"].z_score == 0.0
    assert by_key["entretien"].qualification == "conforme"
    assert by_key["entretien"].commune_par_habitant == pytest.approx(50.0)
    assert by_key["entretien"].peer_median_par_habitant == pytest.approx(50.0)


def test_score_commune_global_score_and_verdict(mocked_sources):
    card = scoring.score_commune("99999", exercice=2024)

    assert 0 <= card.global_score <= 100
    assert card.verdict in {"Efficace", "Vigilance", "Alerte"}
    # Score par poste : fonctionnement=50 (conforme), personnel=100 (très
    # efficient, plafonné), achats=50, équipement=50, dette=0 (très alerté,
    # plafonné), entretien=50 -> moyenne exactement 50, l'effet "personnel
    # très efficient" compense exactement l'effet "dette très alertée".
    assert card.global_score == 50
    assert card.verdict == "Vigilance"


def test_score_commune_peers_sorted_by_population_desc(mocked_sources):
    card = scoring.score_commune("99999", exercice=2024)

    populations = [p.population for p in card.peers]
    assert populations == sorted(populations, reverse=True)
    assert {p.code_insee for p in card.peers} == {p["code_insee"] for p in PEERS}


def test_score_commune_not_found(mocked_sources):
    with pytest.raises(scoring.ScoringError, match="Aucune donnée OFGL"):
        scoring.score_commune("00000", exercice=2024)


def test_score_commune_not_found_mentions_exercice(mocked_sources):
    with pytest.raises(scoring.ScoringError, match="exercice 2024"):
        scoring.score_commune("00000", exercice=2024)


def test_score_commune_missing_strate(monkeypatch):
    monkeypatch.setattr(
        scoring.ofgl,
        "get_financial_data",
        lambda code_insee, exercice=None, settings=None: {"code_insee": code_insee, "population": 1000.0},
    )
    with pytest.raises(scoring.ScoringError, match="Strate démographique"):
        scoring.score_commune("99999", exercice=2024)


def test_maintenance_item_degrades_gracefully_on_decp_error(monkeypatch):
    monkeypatch.setattr(scoring.ofgl, "get_financial_data", lambda code_insee, exercice=None, settings=None: (
        COMMUNE_DATA if code_insee == "99999" else None
    ))
    monkeypatch.setattr(scoring.ofgl, "get_peer_group_financial_data", lambda strate_value, **kwargs: list(PEERS))

    def raise_decp_error(settings=None):
        raise DecpError("panne DECP simulée")

    monkeypatch.setattr(scoring.decp, "get_maintenance_spending_by_commune", raise_decp_error)

    card = scoring.score_commune("99999", exercice=2024)
    entretien = next(it for it in card.items if it.key == "entretien")
    assert entretien.qualification == "donnee_absente"
    assert entretien.item_score is None


# ---- Affinement du groupe de pairs par population (strate OFGL "100 000+" ouverte) ----


def _make_peers_with_population(populations: list[float]) -> list[dict]:
    return [
        {"code_insee": f"peer{i}", "nom": f"Peer{i}", "population": pop}
        for i, pop in enumerate(populations)
    ]


def test_narrow_peer_group_no_narrowing_when_population_close_to_median():
    # Toutes les populations sont dans un facteur 3 de la commune (200_000) : pas d'affinement.
    peers = _make_peers_with_population([150_000.0 + i * 5_000 for i in range(20)])
    result, refined, heterogeneous = scoring._narrow_peer_group_by_population(
        200_000.0, peers, scoring.SETTINGS
    )
    assert result == peers
    assert refined is False
    assert heterogeneous is False


def test_narrow_peer_group_narrows_when_enough_similar_peers_remain():
    # 25 pairs très petites (tirent la médiane du groupe vers le bas, ratio > 3 avec la
    # commune) + 15 pairs proches en ordre de grandeur de la commune (2_000_000) : assez
    # pour resserrer sans repasser sous min_peer_group_size (15).
    far_peers = _make_peers_with_population([50_000.0] * 25)
    close_peers = _make_peers_with_population([1_000_000.0 + i * 10_000 for i in range(15)])
    peers = far_peers + close_peers
    result, refined, heterogeneous = scoring._narrow_peer_group_by_population(
        2_000_000.0, peers, scoring.SETTINGS
    )
    assert refined is True
    assert heterogeneous is False
    assert len(result) == 15
    assert all(p["population"] >= 1_000_000.0 for p in result)


def test_narrow_peer_group_falls_back_when_not_enough_similar_peers():
    # Seulement 3 pairs d'ordre de grandeur comparable à la commune (2_000_000) : pas assez
    # pour resserrer (min_peer_group_size=15) -> groupe complet conservé, signalé hétérogène.
    close_peers = _make_peers_with_population([1_800_000.0, 1_900_000.0, 2_100_000.0])
    far_peers = _make_peers_with_population([120_000.0 + i * 1_000 for i in range(20)])
    peers = close_peers + far_peers
    result, refined, heterogeneous = scoring._narrow_peer_group_by_population(
        2_000_000.0, peers, scoring.SETTINGS
    )
    assert result == peers
    assert refined is False
    assert heterogeneous is True


def test_narrow_peer_group_noop_when_too_few_peers_to_judge():
    # Moins de min_peer_group_size pairs au total : on ne tente même pas d'affiner.
    peers = _make_peers_with_population([5_000.0, 6_000.0])
    result, refined, heterogeneous = scoring._narrow_peer_group_by_population(
        2_000_000.0, peers, scoring.SETTINGS
    )
    assert result == peers
    assert refined is False
    assert heterogeneous is False


def test_score_commune_flags_heterogeneous_peer_group(monkeypatch):
    outlier_commune = {**COMMUNE_DATA, "population": 2_000_000.0}
    close_peers = _make_peers_with_population([1_800_000.0, 1_900_000.0])
    far_peers = [
        {**p, "population": 120_000.0 + i * 1_000}
        for i, p in enumerate(PEERS * 4)  # 20 pairs, toutes petites
    ]
    all_peers = close_peers + far_peers

    monkeypatch.setattr(scoring.ofgl, "get_financial_data", lambda code_insee, exercice=None, settings=None: (
        outlier_commune if code_insee == "99999" else None
    ))
    monkeypatch.setattr(scoring.ofgl, "get_peer_group_financial_data", lambda strate_value, **kwargs: all_peers)
    monkeypatch.setattr(scoring.decp, "get_maintenance_spending_by_commune", lambda settings=None: dict(MAINTENANCE_TOTALS))

    card = scoring.score_commune("99999", exercice=2024)
    assert card.peer_group_heterogeneous is True
    assert card.peer_group_refined is False
    assert card.peer_group_size == len(all_peers)


# ---- Groupe de comparaison choisi manuellement (score_commune_custom) ----


def test_score_commune_custom_uses_chosen_peers(mocked_sources_custom):
    card = scoring.score_commune_custom("99999", ["00000", "00001", "00002"], exercice=2024)

    assert card.custom_peer_group is True
    assert card.peer_group_size == 3
    assert card.custom_peer_unavailable == ()
    assert {p.code_insee for p in card.peers} == {"00000", "00001", "00002"}


def test_score_commune_custom_skips_unavailable_peers(mocked_sources_custom):
    card = scoring.score_commune_custom("99999", ["00000", "99998"], exercice=2024)

    assert card.peer_group_size == 1
    assert card.custom_peer_unavailable == ("99998",)


def test_score_commune_custom_ignores_self_and_duplicates(mocked_sources_custom):
    card = scoring.score_commune_custom("99999", ["00000", "00000", "99999"], exercice=2024)

    assert card.peer_group_size == 1


def test_score_commune_custom_donnee_absente_with_single_peer(mocked_sources_custom):
    # Avec un seul pair, pas de z-score fiable : _build_item_score retombe sur
    # "donnee_absente" pour chaque poste (comportement voulu, pas un bug).
    card = scoring.score_commune_custom("99999", ["00000"], exercice=2024)

    assert card.peer_group_size == 1
    assert all(it.qualification == "donnee_absente" for it in card.items)
    assert card.global_score == 50


def test_score_commune_custom_raises_when_commune_missing(monkeypatch):
    monkeypatch.setattr(scoring.ofgl, "get_financial_data", lambda code_insee, exercice=None, settings=None: None)
    with pytest.raises(scoring.ScoringError, match="Aucune donnée OFGL"):
        scoring.score_commune_custom("00000", ["00001"], exercice=2024)


# ---- Contexte OFGL (niveau de vie, rural/montagne/touristique/QPV) ----


def test_build_context_info_computes_shares_and_median():
    commune_data = {"touristique": True, "montagne": False, "rural": False, "qpv": True, "tranche_revenu": "5"}
    peers = [
        {"touristique": False, "montagne": False, "rural": True, "qpv": False, "tranche_revenu": "2"},
        {"touristique": False, "montagne": False, "rural": True, "qpv": False, "tranche_revenu": "3"},
        {"touristique": True, "montagne": False, "rural": False, "qpv": False, "tranche_revenu": "2"},
    ]
    context = scoring._build_context_info(commune_data, peers)

    assert context.commune_touristique is True
    assert context.commune_tranche_revenu == "5"
    assert context.peer_touristique_share == pytest.approx(1 / 3)
    assert context.peer_rural_share == pytest.approx(2 / 3)
    assert context.peer_qpv_share == pytest.approx(0.0)
    assert context.peer_revenu_median == pytest.approx(2.0)


def test_build_context_info_handles_missing_fields():
    context = scoring._build_context_info({}, [{}, {}])

    assert context.commune_touristique is None
    assert context.commune_tranche_revenu is None
    assert context.peer_touristique_share is None
    assert context.peer_revenu_median is None


def test_build_context_info_handles_non_numeric_revenu():
    # Constaté en direct sur data.ofgl.fr : le champ peut valoir "n.c."
    # (non communiqué) au lieu d'un code de tranche ou d'une valeur vide.
    commune_data = {"tranche_revenu": "n.c."}
    peers = [
        {"tranche_revenu": "n.c."},
        {"tranche_revenu": "2"},
        {"tranche_revenu": "4"},
    ]
    context = scoring._build_context_info(commune_data, peers)

    assert context.commune_tranche_revenu is None
    assert context.peer_revenu_median == pytest.approx(3.0)


def test_score_commune_populates_context(mocked_sources):
    # PEERS/COMMUNE_DATA (fixture mocked_sources) n'ont pas ces champs :
    # context doit rester présent mais avec des valeurs None, pas planter.
    card = scoring.score_commune("99999", exercice=2024)
    assert card.context is not None
    assert card.context.commune_touristique is None


# ---- Poste "entretien" hors score ----


def test_maintenance_item_is_displayed_but_not_scored(monkeypatch):
    """Un montant DECP aberrant sur l'entretien ne doit pas bouger le score."""
    monkeypatch.setattr(scoring.ofgl, "get_financial_data", lambda code_insee, exercice=None, settings=None: (
        COMMUNE_DATA if code_insee == "99999" else None
    ))
    monkeypatch.setattr(scoring.ofgl, "get_peer_group_financial_data", lambda strate_value, **kwargs: list(PEERS))
    baseline = dict(MAINTENANCE_TOTALS)
    monkeypatch.setattr(scoring.decp, "get_maintenance_spending_by_commune", lambda settings=None: baseline)
    card_normal = scoring.score_commune("99999", exercice=2024)

    aberrant = {**MAINTENANCE_TOTALS, "99999": 40_000_000_000.0}  # 40 milliards (cas réel constaté)
    monkeypatch.setattr(scoring.decp, "get_maintenance_spending_by_commune", lambda settings=None: aberrant)
    card_aberrant = scoring.score_commune("99999", exercice=2024)

    entretien = {it.key: it for it in card_aberrant.items}["entretien"]
    assert entretien.in_score is False
    assert entretien.qualification == "alerte"  # toujours affiché tel quel, jamais modifié
    assert entretien.commune_par_habitant == pytest.approx(40_000_000.0)
    assert card_aberrant.global_score == card_normal.global_score
    assert card_aberrant.spending_score == card_normal.spending_score


# ---- Santé financière ----


def _with_health(data: dict, epargne: float | None, recettes: float | None) -> dict:
    return {**data, "epargne_brute": epargne, "recettes_de_fonctionnement": recettes}


# Pairs : taux d'épargne de 8 %, 10 %, 12 %, 14 %, 16 % (moyenne 12 %).
PEERS_WITH_HEALTH = [_with_health(p, 80_000 + i * 20_000, 1_000_000) for i, p in enumerate(PEERS)]


def _health_sources(monkeypatch, commune):
    monkeypatch.setattr(scoring.ofgl, "get_financial_data", lambda code_insee, exercice=None, settings=None: (
        commune if code_insee == "99999" else None
    ))
    monkeypatch.setattr(
        scoring.ofgl, "get_peer_group_financial_data", lambda strate_value, **kwargs: list(PEERS_WITH_HEALTH)
    )
    monkeypatch.setattr(scoring.decp, "get_maintenance_spending_by_commune", lambda settings=None: dict(MAINTENANCE_TOTALS))


def test_financial_health_indicators(monkeypatch):
    # Épargne 160 000 / recettes 1 000 000 = 16 % ; dette 1 600 000 / 160 000 = 10 ans.
    _health_sources(monkeypatch, _with_health(COMMUNE_DATA, 160_000, 1_000_000))
    health = scoring.score_commune("99999", exercice=2024).health

    assert health.taux_epargne_brute == pytest.approx(0.16)
    assert health.peer_taux_epargne_median == pytest.approx(0.12)
    assert health.taux_epargne_note > 50  # plus d'épargne que les pairs = mieux
    assert health.capacite_desendettement_annees == pytest.approx(10.0)
    assert health.desendettement_note == round(100 * (1 - 10 / 12))
    assert health.desendettement_qualification == "a_surveiller"  # entre 8 et 12 ans
    assert health.score == round((health.taux_epargne_note + health.desendettement_note) / 2)


def test_debt_capacity_beyond_national_ceiling_is_alert(monkeypatch):
    # Dette 1 600 000 / épargne 100 000 = 16 ans > plafond de 12 ans.
    _health_sources(monkeypatch, _with_health(COMMUNE_DATA, 100_000, 1_000_000))
    health = scoring.score_commune("99999", exercice=2024).health
    assert health.capacite_desendettement_annees == pytest.approx(16.0)
    assert health.desendettement_note == 0
    assert health.desendettement_qualification == "alerte"


def test_negative_savings_with_debt_scores_zero(monkeypatch):
    _health_sources(monkeypatch, _with_health(COMMUNE_DATA, -50_000, 1_000_000))
    health = scoring.score_commune("99999", exercice=2024).health
    assert health.epargne_brute_negative is True
    assert health.capacite_desendettement_annees is None
    assert health.desendettement_note == 0
    assert health.desendettement_qualification == "alerte"


def test_no_debt_scores_full_marks_on_debt_capacity(monkeypatch):
    _health_sources(monkeypatch, _with_health({**COMMUNE_DATA, "encours_de_dette": 0.0}, 120_000, 1_000_000))
    health = scoring.score_commune("99999", exercice=2024).health
    assert health.capacite_desendettement_annees == 0.0
    assert health.desendettement_note == 100


def test_global_score_combines_spending_and_health(monkeypatch):
    _health_sources(monkeypatch, _with_health(COMMUNE_DATA, 160_000, 1_000_000))
    card = scoring.score_commune("99999", exercice=2024)
    assert card.global_score == round(0.5 * card.spending_score + 0.5 * card.health.score)


def test_wealthy_big_spender_is_not_ranked_like_an_indebted_one(monkeypatch):
    """Cas Gravelines : dépense beaucoup mais en a largement les moyens."""
    big_spender = {
        **COMMUNE_DATA,
        "charges_de_fonctionnement": 2_000_000.0,
        "charges_de_personnel": 1_300_000.0,
        "encours_de_dette": 300_000.0,
    }
    _health_sources(monkeypatch, _with_health(big_spender, 600_000, 2_600_000))  # 23 % d'épargne, 0,5 an de dette
    rich = scoring.score_commune("99999", exercice=2024)

    _health_sources(monkeypatch, _with_health({**big_spender, "encours_de_dette": 3_000_000.0}, 20_000, 2_000_000))
    indebted = scoring.score_commune("99999", exercice=2024)

    assert rich.global_score > rich.spending_score
    assert rich.global_score - indebted.global_score >= 25


def test_global_score_falls_back_to_spending_when_health_unavailable(mocked_sources):
    card = scoring.score_commune("99999", exercice=2024)  # COMMUNE_DATA n'a ni épargne ni recettes
    assert card.health.score is None
    assert card.global_score == card.spending_score
