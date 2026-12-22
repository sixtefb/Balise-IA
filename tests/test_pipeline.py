from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from balise import pipeline
from balise.config import SETTINGS
from balise.ingestion import ofgl
from balise.scoring import CommuneScoreCard, ContextInfo, PeerCommune, SpendingItemScore


def _card(
    peer_group_refined=False,
    peer_group_heterogeneous=False,
    custom_peer_group=False,
    custom_peer_unavailable=(),
    peer_group_size=41,
    context=None,
) -> CommuneScoreCard:
    return CommuneScoreCard(
        code_insee="99999",
        exercice=2023,
        strate_value="10",
        peer_group_size=peer_group_size,
        global_score=50,
        verdict="Vigilance",
        items=(),
        peers=(),
        peer_group_refined=peer_group_refined,
        peer_group_heterogeneous=peer_group_heterogeneous,
        custom_peer_group=custom_peer_group,
        custom_peer_unavailable=custom_peer_unavailable,
        context=context,
    )


def _context(**overrides) -> ContextInfo:
    defaults = dict(
        commune_touristique=None,
        commune_montagne=None,
        commune_rural=None,
        commune_qpv=None,
        commune_tranche_revenu=None,
        peer_touristique_share=None,
        peer_montagne_share=None,
        peer_rural_share=None,
        peer_qpv_share=None,
        peer_revenu_median=None,
    )
    defaults.update(overrides)
    return ContextInfo(**defaults)


def test_peer_group_note_none_by_default():
    assert pipeline.peer_group_note(_card()) is None


def test_peer_group_note_when_refined():
    note = pipeline.peer_group_note(_card(peer_group_refined=True))
    assert note is not None
    assert "resserrée" in note


def test_peer_group_note_when_heterogeneous():
    note = pipeline.peer_group_note(_card(peer_group_heterogeneous=True))
    assert note is not None
    assert "prudence" in note


def test_decp_coverage_note_none_above_threshold():
    assert pipeline.decp_coverage_note(pipeline.DECP_LOW_COVERAGE_THRESHOLD) is None
    assert pipeline.decp_coverage_note(pipeline.DECP_LOW_COVERAGE_THRESHOLD + 10) is None


def test_decp_coverage_note_zero_markets():
    note = pipeline.decp_coverage_note(0)
    assert note is not None
    assert "Aucun marché" in note


def test_decp_coverage_note_few_markets():
    note = pipeline.decp_coverage_note(2)
    assert note is not None
    assert "2 marché" in note


# ---- Signalement des montants exceptionnels (marchés DECP) ----


def test_flag_outlier_markets_flags_montant_above_annual_budget():
    markets = [
        {"montant": 500_000.0},  # sous le budget de référence -> pas signalé
        {"montant": 99_999_997_952.0},  # très au-dessus -> signalé
    ]
    result = pipeline._flag_outlier_markets(markets, budget_reference=10_000_000.0)

    assert result[0]["montant_exceptionnel"] is False
    assert result[1]["montant_exceptionnel"] is True
    # Le montant lui-même n'est jamais modifié.
    assert result[1]["montant"] == 99_999_997_952.0


def test_flag_outlier_markets_no_flag_when_budget_reference_missing():
    markets = [{"montant": 99_999_997_952.0}]
    result = pipeline._flag_outlier_markets(markets, budget_reference=None)

    assert result[0]["montant_exceptionnel"] is False
    assert result[0]["montant"] == 99_999_997_952.0


def test_flag_outlier_markets_no_flag_when_budget_reference_zero():
    markets = [{"montant": 1_000_000.0}]
    result = pipeline._flag_outlier_markets(markets, budget_reference=0.0)

    assert result[0]["montant_exceptionnel"] is False


def test_flag_outlier_markets_exactly_at_threshold_not_flagged():
    markets = [{"montant": 10_000_000.0}]
    result = pipeline._flag_outlier_markets(markets, budget_reference=10_000_000.0)

    assert result[0]["montant_exceptionnel"] is False


# ---- Groupe de comparaison choisi manuellement (custom_compare_note, strate_label) ----


def test_strate_label_custom_group():
    assert pipeline.strate_label(_card(custom_peer_group=True)) == "groupe personnalisé"


def test_peer_group_note_none_when_custom_group():
    # custom_compare_note prend le relais dans ce cas, pas peer_group_note.
    card = _card(custom_peer_group=True, peer_group_heterogeneous=True)
    assert pipeline.peer_group_note(card) is None


def test_custom_compare_note_none_for_automatic_group():
    assert pipeline.custom_compare_note(_card(custom_peer_group=False)) is None


def test_custom_compare_note_too_few_peers():
    note = pipeline.custom_compare_note(_card(custom_peer_group=True, peer_group_size=1))
    assert note is not None
    assert "moins de deux communes" in note


def test_custom_compare_note_below_min_group_size():
    card = _card(custom_peer_group=True, peer_group_size=3)
    note = pipeline.custom_compare_note(card, settings=SETTINGS)
    assert note is not None
    assert "peu représentatif" in note


def test_custom_compare_note_enough_peers_no_caveat():
    card = _card(custom_peer_group=True, peer_group_size=SETTINGS.scoring.min_peer_group_size)
    note = pipeline.custom_compare_note(card, settings=SETTINGS)
    assert note is not None
    assert "peu représentatif" not in note
    assert "communes choisies manuellement" in note


def test_custom_compare_note_lists_unresolved_and_unavailable():
    card = _card(custom_peer_group=True, peer_group_size=5, custom_peer_unavailable=("00099",))
    note = pipeline.custom_compare_note(card, unresolved_names=["Villeinconnue (99999)"], settings=SETTINGS)
    assert "Villeinconnue (99999)" in note
    assert "00099" in note


# ---- Contexte OFGL (context_note) ----


def test_context_note_none_without_context():
    assert pipeline.context_note(_card(context=None)) is None


def test_context_note_none_when_context_matches_peers():
    card = _card(context=_context(commune_touristique=False, peer_touristique_share=0.8))
    assert pipeline.context_note(card) is None


def test_context_note_flags_touristique_mismatch():
    card = _card(context=_context(commune_touristique=True, peer_touristique_share=0.05))
    note = pipeline.context_note(card)
    assert note is not None
    assert "touristique" in note


def test_context_note_flags_revenu_mismatch():
    card = _card(context=_context(commune_tranche_revenu="5", peer_revenu_median=1.0))
    note = pipeline.context_note(card)
    assert note is not None
    assert "niveau de vie" in note
    assert "30 000" in note


def test_context_note_no_flag_when_revenu_gap_small():
    card = _card(context=_context(commune_tranche_revenu="2", peer_revenu_median=1.0))
    assert pipeline.context_note(card) is None


def test_context_note_combines_multiple_mismatches():
    card = _card(
        context=_context(
            commune_touristique=True,
            peer_touristique_share=0.0,
            commune_qpv=True,
            peer_qpv_share=0.0,
        )
    )
    note = pipeline.context_note(card)
    assert "touristique" in note
    assert "quartier prioritaire" in note


def _item(key: str, qualification: str, in_score: bool = True) -> SpendingItemScore:
    return SpendingItemScore(
        key=key,
        label=key,
        commune_par_habitant=100.0,
        peer_median_par_habitant=100.0,
        peer_count=10,
        peer_values=(90.0, 110.0),
        delta_pct=0.0,
        z_score=0.0,
        qualification=qualification,
        item_score=50,
        in_score=in_score,
    )


def _card_with_items(exercice: int, dette: str, **overrides) -> CommuneScoreCard:
    items = (_item("encours_de_dette", dette), _item("entretien", "conforme", in_score=False))
    return dataclasses.replace(_card(**overrides), exercice=exercice, items=items)


@pytest.fixture
def cached_years(monkeypatch):
    """Simule un cache qui contient 2021, 2023 et 2024 (2022 manque), rapport sur 2025."""
    demandes = []
    monkeypatch.setattr(ofgl, "get_financial_data", lambda *a, **k: {"strate": "20000-49999"})
    monkeypatch.setattr(ofgl, "peer_group_is_cached", lambda strate, exercice, **k: exercice in (2021, 2023, 2024))

    def fake_score(code_insee, exercice, settings):
        demandes.append(exercice)
        return _card_with_items(exercice, "alerte" if exercice == 2024 else "a_surveiller")

    monkeypatch.setattr(pipeline, "score_commune", fake_score)
    return demandes


def test_statuses_by_exercice_stops_at_the_first_year_not_in_cache(cached_years):
    result = SimpleNamespace(score_card=_card_with_items(2025, "conforme"))

    points = pipeline.statuses_by_exercice(result)

    # 2022 n'est pas en cache : ni requête, ni trou dans la grille, même si 2021 y est.
    assert [p["exercice"] for p in points] == [2023, 2024, 2025]
    assert [p["statuts"]["encours_de_dette"] for p in points] == ["a_surveiller", "alerte", "conforme"]
    assert cached_years == [2024, 2023]


def test_statuses_by_exercice_shows_entretien_only_for_the_report_year(cached_years):
    points = pipeline.statuses_by_exercice(SimpleNamespace(score_card=_card_with_items(2025, "conforme")))

    assert ["entretien" in p["statuts"] for p in points] == [False, False, True]


def test_statuses_by_exercice_never_exceeds_the_cover_grid(cached_years, monkeypatch):
    monkeypatch.setattr(ofgl, "peer_group_is_cached", lambda *a, **k: True)

    points = pipeline.statuses_by_exercice(SimpleNamespace(score_card=_card_with_items(2025, "conforme")))

    assert [p["exercice"] for p in points] == [2021, 2022, 2023, 2024, 2025]


def test_statuses_by_exercice_keeps_the_same_custom_group(monkeypatch):
    groupes = []

    def fake_custom(code_insee, pairs, exercice, settings):
        groupes.append((exercice, pairs))
        if exercice == 2023:
            raise pipeline.ScoringError("pas de compte")
        return _card_with_items(exercice, "efficient", custom_peer_group=True)

    monkeypatch.setattr(pipeline, "score_commune_custom", fake_custom)
    card = _card_with_items(2025, "conforme", custom_peer_group=True, custom_peer_unavailable=("76540",))
    card = dataclasses.replace(card, peers=(PeerCommune(code_insee="27229", nom="Évreux", population=47000.0),))

    points = pipeline.statuses_by_exercice(SimpleNamespace(score_card=card))

    assert [p["exercice"] for p in points] == [2024, 2025]
    assert groupes == [(2024, ["27229", "76540"]), (2023, ["27229", "76540"])]
