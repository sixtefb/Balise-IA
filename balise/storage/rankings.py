"""Stockage du classement national (calcul en masse), séparé du cache générique.

`balise.storage.db` gère le cache brut des appels API (clé -> JSON, TTL).
Ce module gère autre chose : le résultat déjà calculé (score complet) d'un
lot de communes, pour qu'un classement national/régional/départemental
puisse être interrogé instantanément (tri, agrégats) sans refaire tourner
`balise.pipeline.run_audit` à chaque consultation.

Deux processus, deux rôles, jamais le même fichier en écriture :

- Le calcul en masse (`scripts/compute_rankings.py`, processus à part —
  jamais dans le worker gunicorn, voir le crash WORKER TIMEOUT documenté
  dans server.py) construit le classement dans un fichier de travail privé
  (`start_build`), puis publie régulièrement un instantané complet par
  copie + renommage atomique (`publish`) vers `settings.rankings_db_path`.
- Le serveur web n'ouvre que ce fichier publié, en lecture seule et le temps
  d'une requête (`open_published`).

Pourquoi : DuckDB refuse qu'un second processus ouvre un fichier tenu en
écriture par un autre (échec immédiat "Could not set lock on file",
constaté en direct). Un calcul en masse qui tiendrait le fichier pendant
toute sa durée (jusqu'à l'heure pour ~1000 communes) ferait échouer toutes
les requêtes du site pendant ce temps. Avec ce schéma, le site continue de
servir le dernier classement publié, qui s'enrichit au fil de l'eau.
"""

from __future__ import annotations

import json
import os
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import duckdb

from balise.config import SETTINGS, Settings


class RankingsBuildInProgressError(Exception):
    """Un autre calcul en masse est déjà en cours (verrou tenu)."""

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS commune_rankings (
        code_insee VARCHAR PRIMARY KEY,
        nom VARCHAR NOT NULL,
        code_postal VARCHAR,
        code_departement VARCHAR,
        departement VARCHAR,
        code_region VARCHAR,
        region VARCHAR,
        population DOUBLE,
        exercice INTEGER,
        strate_label VARCHAR,
        peer_group_size INTEGER,
        global_score INTEGER NOT NULL,
        verdict VARCHAR NOT NULL,
        audit_json VARCHAR NOT NULL,
        computed_at TIMESTAMP NOT NULL
    )
    """,
    # Communes du lot (>= seuil de population) pour lesquelles le calcul a
    # échoué (pas de données OFGL pour l'exercice, commune ambiguë...) :
    # consignées plutôt que silencieusement ignorées, pour que la
    # couverture réelle du classement reste vérifiable (même logique que
    # decp_coverage_note : ne jamais cacher un trou de données).
    """
    CREATE TABLE IF NOT EXISTS commune_rankings_errors (
        code_insee VARCHAR PRIMARY KEY,
        nom VARCHAR,
        code_postal VARCHAR,
        error VARCHAR NOT NULL,
        attempted_at TIMESTAMP NOT NULL
    )
    """,
    # Communes volontairement hors classement (balise.config.ranking_exclusion_reason),
    # listées avec leur raison sur la page du classement.
    """
    CREATE TABLE IF NOT EXISTS commune_rankings_excluded (
        code_insee VARCHAR PRIMARY KEY,
        nom VARCHAR,
        reason VARCHAR NOT NULL,
        recorded_at TIMESTAMP NOT NULL
    )
    """,
    # Colonnes ajoutées après la première version (fichiers déjà publiés).
    "ALTER TABLE commune_rankings ADD COLUMN IF NOT EXISTS depenses_score INTEGER",
    "ALTER TABLE commune_rankings ADD COLUMN IF NOT EXISTS sante_score INTEGER",
    "ALTER TABLE commune_rankings ADD COLUMN IF NOT EXISTS methode_version INTEGER",
)

# Version de la méthode de calcul du score. À incrémenter à chaque changement
# de méthode : `--resume` recalcule alors les communes calculées avec une
# version antérieure au lieu de les garder, pour qu'un même classement ne
# mélange jamais deux méthodes.
#   1 : 7 postes (6 OFGL + entretien DECP), moyenne simple.
#   2 : 6 postes OFGL (entretien hors score) + santé financière, 50/50.
METHOD_VERSION = 2


def ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    for statement in _SCHEMA_STATEMENTS:
        con.execute(statement)


@contextmanager
def open_published(settings: Settings = SETTINGS) -> Iterator[duckdb.DuckDBPyConnection | None]:
    """Classement publié, en lecture seule, le temps d'un bloc `with` (None si jamais calculé).

    Ouvert puis refermé à chaque requête : un instantané publié entre deux
    requêtes est donc vu dès la suivante, sans redémarrer le serveur.
    """
    path = settings.rankings_db_path
    if not path.exists():
        yield None
        return
    con = duckdb.connect(str(path), read_only=True)
    try:
        has_version = con.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_name = 'commune_rankings' AND column_name = 'methode_version'"
        ).fetchone()[0]
        # Fichier publié par une version antérieure du code (schéma sans
        # version de méthode) : rien d'affichable avec la méthode actuelle.
        yield con if has_version else None
    finally:
        con.close()


@contextmanager
def build_lock(settings: Settings = SETTINGS) -> Iterator[None]:
    """Empêche deux calculs en masse simultanés (ils s'écraseraient leurs publications)."""
    import fcntl  # POSIX uniquement (Linux/macOS) : importé ici pour ne pas casser l'import du module ailleurs

    lock_path = settings.rankings_db_path.with_name(settings.rankings_db_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RankingsBuildInProgressError(
                "Un calcul du classement est déjà en cours (verrou "
                f"{lock_path}). Attendez sa fin avant d'en relancer un."
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def start_build(settings: Settings = SETTINGS) -> tuple[duckdb.DuckDBPyConnection, Path]:
    """Ouvre un fichier de travail privé, initialisé avec le dernier classement publié.

    Partir du classement publié (plutôt que d'une base vide) permet les
    calculs partiels (un département, un échantillon) sans effacer le reste
    du classement. À appeler sous `build_lock`.
    """
    live = settings.rankings_db_path
    live.parent.mkdir(parents=True, exist_ok=True)
    for leftover in live.parent.glob(f"{live.name}.build-*"):
        leftover.unlink(missing_ok=True)  # restes d'un calcul précédent interrompu

    build = live.with_name(f"{live.name}.build-{os.getpid()}")
    if live.exists():
        shutil.copyfile(live, build)
    con = duckdb.connect(str(build))
    ensure_schema(con)
    return con, build


def publish(con: duckdb.DuckDBPyConnection, build_path: Path, settings: Settings = SETTINGS) -> None:
    """Remplace d'un bloc le classement publié par l'état courant du fichier de travail.

    CHECKPOINT d'abord : toutes les écritures sont alors dans le fichier
    principal (pas dans le journal .wal), donc sa copie est un instantané
    complet. Le renommage final est atomique : un lecteur voit soit l'ancien
    classement, soit le nouveau, jamais un fichier à moitié écrit.
    """
    con.execute("CHECKPOINT")
    live = settings.rankings_db_path
    staging = live.with_name(f"{live.name}.staging-{os.getpid()}")
    shutil.copyfile(build_path, staging)
    os.replace(staging, live)


def finish_build(con: duckdb.DuckDBPyConnection, build_path: Path, settings: Settings = SETTINGS) -> None:
    publish(con, build_path, settings)
    con.close()
    build_path.unlink(missing_ok=True)
    build_path.with_name(build_path.name + ".wal").unlink(missing_ok=True)


def upsert_commune_ranking(
    con: duckdb.DuckDBPyConnection,
    *,
    code_insee: str,
    nom: str,
    code_postal: str | None,
    code_departement: str | None,
    departement: str | None,
    code_region: str | None,
    region: str | None,
    population: float | None,
    exercice: int | None,
    strate_label: str,
    peer_group_size: int,
    global_score: int,
    verdict: str,
    audit: dict,
    depenses_score: int | None = None,
    sante_score: int | None = None,
) -> None:
    """Enregistre (ou remplace) le résultat calculé pour une commune."""
    con.execute(
        """
        INSERT INTO commune_rankings (
            code_insee, nom, code_postal, code_departement, departement,
            code_region, region, population, exercice, strate_label,
            peer_group_size, global_score, verdict, audit_json, computed_at,
            depenses_score, sante_score, methode_version
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (code_insee) DO UPDATE SET
            depenses_score = excluded.depenses_score,
            sante_score = excluded.sante_score,
            methode_version = excluded.methode_version,
            nom = excluded.nom,
            code_postal = excluded.code_postal,
            code_departement = excluded.code_departement,
            departement = excluded.departement,
            code_region = excluded.code_region,
            region = excluded.region,
            population = excluded.population,
            exercice = excluded.exercice,
            strate_label = excluded.strate_label,
            peer_group_size = excluded.peer_group_size,
            global_score = excluded.global_score,
            verdict = excluded.verdict,
            audit_json = excluded.audit_json,
            computed_at = excluded.computed_at
        """,
        [
            code_insee, nom, code_postal, code_departement, departement,
            code_region, region, population, exercice, strate_label,
            peer_group_size, global_score, verdict,
            json.dumps(audit, ensure_ascii=False), datetime.now(timezone.utc),
            depenses_score, sante_score, METHOD_VERSION,
        ],
    )
    con.execute("DELETE FROM commune_rankings_errors WHERE code_insee = ?", [code_insee])
    con.execute("DELETE FROM commune_rankings_excluded WHERE code_insee = ?", [code_insee])


def record_ranking_error(
    con: duckdb.DuckDBPyConnection, *, code_insee: str, nom: str, code_postal: str | None, error: str
) -> None:
    """Consigne un échec. Retire aussi l'éventuel ancien résultat de la commune :
    un résultat qu'on ne sait plus recalculer (ou calculé par une ancienne
    méthode) ne doit pas rester affiché comme s'il était à jour."""
    con.execute("DELETE FROM commune_rankings WHERE code_insee = ?", [code_insee])
    con.execute(
        """
        INSERT INTO commune_rankings_errors (code_insee, nom, code_postal, error, attempted_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (code_insee) DO UPDATE SET
            nom = excluded.nom,
            code_postal = excluded.code_postal,
            error = excluded.error,
            attempted_at = excluded.attempted_at
        """,
        [code_insee, nom, code_postal, error, datetime.now(timezone.utc)],
    )


def record_ranking_exclusion(con: duckdb.DuckDBPyConnection, *, code_insee: str, nom: str, reason: str) -> None:
    """Sort une commune du classement (raison affichée), sans toucher à son rapport individuel."""
    con.execute("DELETE FROM commune_rankings WHERE code_insee = ?", [code_insee])
    con.execute("DELETE FROM commune_rankings_errors WHERE code_insee = ?", [code_insee])
    con.execute(
        """
        INSERT INTO commune_rankings_excluded (code_insee, nom, reason, recorded_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (code_insee) DO UPDATE SET
            nom = excluded.nom, reason = excluded.reason, recorded_at = excluded.recorded_at
        """,
        [code_insee, nom, reason, datetime.now(timezone.utc)],
    )


def computed_codes(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Codes INSEE déjà calculés AVEC LA MÉTHODE ACTUELLE (pour reprendre un calcul interrompu)."""
    rows = con.execute(
        "SELECT code_insee FROM commune_rankings WHERE methode_version = ?", [METHOD_VERSION]
    ).fetchall()
    return {row[0] for row in rows}


def query_excluded(con: duckdb.DuckDBPyConnection) -> list[dict]:
    rows = con.execute("SELECT code_insee, nom, reason FROM commune_rankings_excluded ORDER BY nom").fetchall()
    return [{"code_insee": c, "nom": n, "raison": r} for c, n, r in rows]


def get_ranking_coverage(con: duckdb.DuckDBPyConnection) -> dict:
    """Nombre de communes calculées / en échec / exclues, et date du calcul le plus ancien."""
    ok_count, oldest, old_method = con.execute(
        "SELECT SUM(CASE WHEN methode_version = ? THEN 1 ELSE 0 END), "
        "MIN(CASE WHEN methode_version = ? THEN computed_at END), "
        "SUM(CASE WHEN methode_version IS DISTINCT FROM ? THEN 1 ELSE 0 END) FROM commune_rankings",
        [METHOD_VERSION, METHOD_VERSION, METHOD_VERSION],
    ).fetchone()
    error_count = con.execute("SELECT COUNT(*) FROM commune_rankings_errors").fetchone()[0]
    return {
        "communes_calculees": int(ok_count or 0),
        "communes_en_echec": error_count or 0,
        "communes_ancienne_methode": int(old_method or 0),
        "communes_exclues": query_excluded(con),
        "plus_ancien_calcul": oldest.replace(tzinfo=timezone.utc).isoformat() if oldest else None,
    }


# Le site n'affiche que les communes calculées avec la méthode actuelle : pendant
# un recalcul après changement de méthode, les anciennes lignes restent dans le
# fichier (comptées à part dans la couverture) mais ne sont jamais mélangées
# aux nouvelles dans un même classement.
_CURRENT = f"methode_version = {METHOD_VERSION}"

_SUMMARY_COLUMNS = """
    COUNT(*) AS nb_communes,
    ROUND(AVG(global_score), 1) AS score_moyen,
    SUM(CASE WHEN verdict = 'Alerte' THEN 1 ELSE 0 END) AS nb_alerte,
    SUM(CASE WHEN verdict = 'Vigilance' THEN 1 ELSE 0 END) AS nb_vigilance,
    SUM(CASE WHEN verdict = 'Efficace' THEN 1 ELSE 0 END) AS nb_efficace
"""


def query_regions_summary(con: duckdb.DuckDBPyConnection) -> list[dict]:
    """Une ligne par région : nombre de communes calculées, score moyen, répartition des verdicts."""
    rows = con.execute(
        f"""
        SELECT code_region, region, {_SUMMARY_COLUMNS}
        FROM commune_rankings
        WHERE {_CURRENT} AND code_region IS NOT NULL
        GROUP BY code_region, region
        ORDER BY score_moyen ASC
        """
    ).fetchall()
    cols = ["code_region", "region", "nb_communes", "score_moyen", "nb_alerte", "nb_vigilance", "nb_efficace"]
    return [dict(zip(cols, row)) for row in rows]


def query_departements_summary(con: duckdb.DuckDBPyConnection, code_region: str) -> list[dict]:
    """Une ligne par département d'une région donnée, même agrégats que query_regions_summary."""
    rows = con.execute(
        f"""
        SELECT code_departement, departement, {_SUMMARY_COLUMNS}
        FROM commune_rankings
        WHERE {_CURRENT} AND code_region = ? AND code_departement IS NOT NULL
        GROUP BY code_departement, departement
        ORDER BY score_moyen ASC
        """,
        [code_region],
    ).fetchall()
    cols = ["code_departement", "departement", "nb_communes", "score_moyen", "nb_alerte", "nb_vigilance", "nb_efficace"]
    return [dict(zip(cols, row)) for row in rows]


_COMMUNE_ROW_COLUMNS = [
    "code_insee", "nom", "code_postal", "code_departement", "departement",
    "code_region", "region", "population", "global_score", "verdict", "computed_at",
    "depenses_score", "sante_score",
]


def _rows_to_communes(rows: list[tuple]) -> list[dict]:
    communes = []
    for row in rows:
        entry = dict(zip(_COMMUNE_ROW_COLUMNS, row))
        computed_at = entry["computed_at"]
        entry["computed_at"] = computed_at.replace(tzinfo=timezone.utc).isoformat() if computed_at else None
        communes.append(entry)
    return communes


def query_communes_in_departement(con: duckdb.DuckDBPyConnection, code_departement: str, order: str = "asc") -> list[dict]:
    """Communes calculées d'un département, triées par score (asc = pires en tête)."""
    direction = "DESC" if order == "desc" else "ASC"
    rows = con.execute(
        f"""
        SELECT {", ".join(_COMMUNE_ROW_COLUMNS)}
        FROM commune_rankings
        WHERE {_CURRENT} AND code_departement = ?
        ORDER BY global_score {direction}
        """,
        [code_departement],
    ).fetchall()
    return _rows_to_communes(rows)


def query_national_ranking(con: duckdb.DuckDBPyConnection, order: str = "asc", limit: int = 50) -> list[dict]:
    """Classement national plat (toutes régions confondues), pour le palmarès de tête."""
    direction = "DESC" if order == "desc" else "ASC"
    rows = con.execute(
        f"""
        SELECT {", ".join(_COMMUNE_ROW_COLUMNS)}
        FROM commune_rankings
        WHERE {_CURRENT}
        ORDER BY global_score {direction}
        LIMIT ?
        """,
        [limit],
    ).fetchall()
    return _rows_to_communes(rows)


def get_commune_ranking_audit(con: duckdb.DuckDBPyConnection, code_insee: str) -> dict | None:
    """Rapport complet (même format que `audit_to_dict`) déjà calculé pour cette commune."""
    row = con.execute(
        f"SELECT audit_json, computed_at FROM commune_rankings WHERE {_CURRENT} AND code_insee = ?",
        [code_insee],
    ).fetchone()
    if row is None:
        return None
    audit_json, computed_at = row
    audit = json.loads(audit_json)
    audit["classement_computed_at"] = computed_at.replace(tzinfo=timezone.utc).isoformat()
    return audit
