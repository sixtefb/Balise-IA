from __future__ import annotations

import duckdb
import pytest

from balise.storage import rankings


def _build_con(settings):
    """Connexion en écriture sur un fichier de travail (comme scripts/compute_rankings.py)."""
    con, build_path = rankings.start_build(settings)
    return con, build_path


def _store(con, *, code_insee, nom, code_departement, departement, code_region, region, global_score, verdict, population=10_000.0):
    rankings.upsert_commune_ranking(
        con,
        code_insee=code_insee,
        nom=nom,
        code_postal="00000",
        code_departement=code_departement,
        departement=departement,
        code_region=code_region,
        region=region,
        population=population,
        exercice=2024,
        strate_label="strate test",
        peer_group_size=20,
        global_score=global_score,
        verdict=verdict,
        audit={"commune": {"nom": nom}, "score": {"global": global_score, "verdict": verdict}},
    )


def _ain(con, code_insee, nom, score, verdict):
    _store(con, code_insee=code_insee, nom=nom, code_departement="01", departement="Ain",
           code_region="84", region="Auvergne-Rhône-Alpes", global_score=score, verdict=verdict)


# ---- Requêtes ----


def test_upsert_and_get_commune_ranking_audit(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "Testville", 42, "Vigilance")

    audit = rankings.get_commune_ranking_audit(con, "00001")
    assert audit is not None
    assert audit["commune"]["nom"] == "Testville"
    assert audit["score"]["global"] == 42
    assert "classement_computed_at" in audit


def test_get_commune_ranking_audit_none_when_missing(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    assert rankings.get_commune_ranking_audit(con, "99999") is None


def test_upsert_is_idempotent_and_overwrites(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "Testville", 42, "Vigilance")
    _ain(con, "00001", "Testville", 70, "Efficace")

    communes = rankings.query_communes_in_departement(con, "01")
    assert len(communes) == 1
    assert communes[0]["global_score"] == 70
    assert communes[0]["verdict"] == "Efficace"


def test_upsert_clears_previous_error(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    rankings.record_ranking_error(con, code_insee="00002", nom="Villeenpanne", code_postal="00000", error="Aucune donnée OFGL")
    assert rankings.get_ranking_coverage(con)["communes_en_echec"] == 1

    _ain(con, "00002", "Villeenpanne", 55, "Vigilance")

    coverage = rankings.get_ranking_coverage(con)
    assert coverage["communes_en_echec"] == 0
    assert coverage["communes_calculees"] == 1


def test_query_regions_summary_aggregates_and_sorts(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 80, "Efficace")
    _ain(con, "00002", "B", 20, "Alerte")
    _store(con, code_insee="00003", nom="C", code_departement="75", departement="Paris",
           code_region="11", region="Île-de-France", global_score=10, verdict="Alerte")

    summary = rankings.query_regions_summary(con)
    assert summary[0]["code_region"] == "11"  # score moyen le plus bas en tête
    assert summary[0]["score_moyen"] == 10.0
    ara = next(r for r in summary if r["code_region"] == "84")
    assert ara["nb_communes"] == 2
    assert ara["score_moyen"] == 50.0
    assert ara["nb_alerte"] == 1
    assert ara["nb_efficace"] == 1


def test_query_departements_summary_scoped_to_region(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 80, "Efficace")
    _store(con, code_insee="00003", nom="C", code_departement="75", departement="Paris",
           code_region="11", region="Île-de-France", global_score=10, verdict="Alerte")

    result = rankings.query_departements_summary(con, "84")
    assert len(result) == 1
    assert result[0]["code_departement"] == "01"


def test_query_communes_in_departement_order(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 80, "Efficace")
    _ain(con, "00002", "B", 20, "Alerte")

    assert [c["nom"] for c in rankings.query_communes_in_departement(con, "01", order="asc")] == ["B", "A"]
    assert [c["nom"] for c in rankings.query_communes_in_departement(con, "01", order="desc")] == ["A", "B"]


def test_query_national_ranking_respects_limit(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    for i in range(5):
        _ain(con, f"0000{i}", f"Ville{i}", 50 + i, "Vigilance")

    top2 = rankings.query_national_ranking(con, order="asc", limit=2)
    assert [c["nom"] for c in top2] == ["Ville0", "Ville1"]


# ---- Construction / publication / lecture seule ----


def test_open_published_none_when_never_built(settings_with_tmp_cache):
    with rankings.open_published(settings_with_tmp_cache) as con:
        assert con is None


def test_finish_build_publishes_and_cleans_up(settings_with_tmp_cache):
    con, build_path = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "Testville", 42, "Vigilance")
    rankings.finish_build(con, build_path, settings_with_tmp_cache)

    assert not build_path.exists()
    with rankings.open_published(settings_with_tmp_cache) as ro:
        assert ro is not None
        assert rankings.get_ranking_coverage(ro)["communes_calculees"] == 1


def test_publish_midway_is_visible_while_build_still_open(settings_with_tmp_cache):
    con, build_path = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 42, "Vigilance")
    rankings.publish(con, build_path, settings_with_tmp_cache)

    # Le site lit l'instantané publié pendant que le calcul continue d'écrire ailleurs.
    with rankings.open_published(settings_with_tmp_cache) as ro:
        assert [c["nom"] for c in rankings.query_national_ranking(ro)] == ["A"]

    _ain(con, "00002", "B", 10, "Alerte")
    rankings.finish_build(con, build_path, settings_with_tmp_cache)
    with rankings.open_published(settings_with_tmp_cache) as ro:
        assert [c["nom"] for c in rankings.query_national_ranking(ro)] == ["B", "A"]


def test_published_file_is_read_only(settings_with_tmp_cache):
    con, build_path = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 42, "Vigilance")
    rankings.finish_build(con, build_path, settings_with_tmp_cache)

    with rankings.open_published(settings_with_tmp_cache) as ro:
        with pytest.raises(duckdb.Error):
            ro.execute("DELETE FROM commune_rankings")


def test_new_build_keeps_previously_published_communes(settings_with_tmp_cache):
    # Un calcul partiel (un département) ne doit pas effacer le reste du classement.
    con, build_path = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 42, "Vigilance")
    rankings.finish_build(con, build_path, settings_with_tmp_cache)

    con, build_path = _build_con(settings_with_tmp_cache)
    _store(con, code_insee="00003", nom="C", code_departement="75", departement="Paris",
           code_region="11", region="Île-de-France", global_score=10, verdict="Alerte")
    rankings.finish_build(con, build_path, settings_with_tmp_cache)

    with rankings.open_published(settings_with_tmp_cache) as ro:
        assert {c["nom"] for c in rankings.query_national_ranking(ro)} == {"A", "C"}


def test_computed_codes_lists_ranked_communes_only(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 42, "Vigilance")
    rankings.record_ranking_error(con, code_insee="00002", nom="B", code_postal="00000", error="x")
    assert rankings.computed_codes(con) == {"00001"}


def test_build_lock_prevents_concurrent_builds(settings_with_tmp_cache):
    with rankings.build_lock(settings_with_tmp_cache):
        with pytest.raises(rankings.RankingsBuildInProgressError):
            with rankings.build_lock(settings_with_tmp_cache):
                pass
    # Libéré à la sortie : un nouveau calcul peut démarrer.
    with rankings.build_lock(settings_with_tmp_cache):
        pass


# ---- Version de méthode et exclusions ----


def test_old_method_rows_are_hidden_and_recomputed_on_resume(settings_with_tmp_cache):
    con, build_path = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "Nouvelle", 42, "Vigilance")
    _ain(con, "00002", "Ancienne", 10, "Alerte")
    con.execute("UPDATE commune_rankings SET methode_version = 1 WHERE code_insee = '00002'")

    assert rankings.computed_codes(con) == {"00001"}  # --resume recalculera "Ancienne"
    assert [c["nom"] for c in rankings.query_national_ranking(con)] == ["Nouvelle"]
    assert rankings.get_commune_ranking_audit(con, "00002") is None
    coverage = rankings.get_ranking_coverage(con)
    assert coverage["communes_calculees"] == 1
    assert coverage["communes_ancienne_methode"] == 1


def test_exclusion_removes_commune_from_ranking_and_lists_reason(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "75056", "Paris", 5, "Alerte")
    rankings.record_ranking_exclusion(con, code_insee="75056", nom="Paris", reason="Statut particulier")

    assert rankings.query_national_ranking(con) == []
    assert rankings.get_ranking_coverage(con)["communes_exclues"] == [
        {"code_insee": "75056", "nom": "Paris", "raison": "Statut particulier"}
    ]


def test_error_removes_stale_result(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    _ain(con, "00001", "A", 42, "Vigilance")
    rankings.record_ranking_error(con, code_insee="00001", nom="A", code_postal="00000", error="Aucune donnée OFGL")
    assert rankings.query_national_ranking(con) == []
    assert rankings.get_ranking_coverage(con)["communes_en_echec"] == 1


def test_sub_scores_are_stored_and_listed(settings_with_tmp_cache):
    con, _ = _build_con(settings_with_tmp_cache)
    rankings.upsert_commune_ranking(
        con, code_insee="00001", nom="A", code_postal="00000", code_departement="01", departement="Ain",
        code_region="84", region="ARA", population=10_000.0, exercice=2024, strate_label="s",
        peer_group_size=20, global_score=40, verdict="Alerte", audit={}, depenses_score=20, sante_score=60,
    )
    row = rankings.query_national_ranking(con)[0]
    assert (row["depenses_score"], row["sante_score"]) == (20, 60)


def test_open_published_ignores_file_from_previous_schema(settings_with_tmp_cache):
    """Un fichier publié par l'ancienne version (sans version de méthode) n'est pas affiché."""
    path = settings_with_tmp_cache.rankings_db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    old = duckdb.connect(str(path))
    old.execute("CREATE TABLE commune_rankings (code_insee VARCHAR, global_score INTEGER)")
    old.close()
    with rankings.open_published(settings_with_tmp_cache) as con:
        assert con is None
