"""Cache local DuckDB.

Objectif : ne pas re-solliciter inutilement les API externes (INSEE, OFGL,
DECP) à chaque requête. Toutes les tables de cache vivent dans le même
fichier DuckDB.

- `insee_commune_cache` : cache dédié à la résolution commune -> identité
  (une ligne par (nom, code postal), avec son propre `fetched_at`).
- `api_query_cache` : cache générique par requête (clé arbitraire ->
  liste d'enregistrements JSON), utilisé par les clients OFGL et DECP qui
  interrogent l'API OpenDataSoft "records" avec des clauses `where`
  variables plutôt que de télécharger un jeu de données complet.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator

import duckdb

from balise.config import SETTINGS, Settings

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS insee_commune_cache (
        nom_recherche VARCHAR NOT NULL,
        code_postal VARCHAR NOT NULL,
        code_insee VARCHAR,
        payload_json VARCHAR NOT NULL,
        fetched_at TIMESTAMP NOT NULL,
        PRIMARY KEY (nom_recherche, code_postal)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS api_query_cache (
        cache_key VARCHAR PRIMARY KEY,
        payload_json VARCHAR NOT NULL,
        fetched_at TIMESTAMP NOT NULL
    )
    """,
)


# Le serveur traite plusieurs requêtes en parallèle (gunicorn.conf.py) et les
# modules d'ingestion interrogent les sources avec plusieurs threads. Une seule
# connexion mère par fichier, un curseur par appel (c'est l'usage prévu par
# DuckDB pour le multi-thread), et un verrou pour les écritures : deux
# écritures simultanées de la même clé lèveraient une erreur de transaction.
_connections: dict[str, duckdb.DuckDBPyConnection] = {}
_connections_lock = threading.Lock()
_write_lock = threading.Lock()
_key_locks: dict[tuple[str, str], list] = {}
_key_locks_guard = threading.Lock()


def get_connection(settings: Settings = SETTINGS) -> duckdb.DuckDBPyConnection:
    """Curseur sur la base de cache locale (créée au besoin, avec son schéma)."""
    path = str(settings.cache_db_path)
    with _connections_lock:
        root = _connections.get(path)
        if root is None:
            settings.cache_db_path.parent.mkdir(parents=True, exist_ok=True)
            # Par défaut DuckDB s'autorise 80 % de la mémoire de la machine.
            root = duckdb.connect(path, config={"memory_limit": "96MB", "threads": 2})
            for statement in _SCHEMA_STATEMENTS:
                root.execute(statement)
            _connections[path] = root
        return root.cursor()


def execute_write(con: duckdb.DuckDBPyConnection, statement: str, params: list) -> None:
    """Exécute une écriture, une seule à la fois dans le processus."""
    with _write_lock:
        con.execute(statement, params)


@contextmanager
def _key_lock(path: str, cache_key: str) -> Iterator[None]:
    """Verrou propre à une clé de cache, oublié dès que plus personne ne l'attend."""
    key = (path, cache_key)
    with _key_locks_guard:
        entry = _key_locks.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _key_locks_guard:
            entry[1] -= 1
            if entry[1] == 0:
                _key_locks.pop(key, None)


def cached_query(
    cache_key: str,
    fetch: Callable[[], list[dict]],
    settings: Settings = SETTINGS,
    source_errors: tuple[type[Exception], ...] = (),
) -> list[dict]:
    """Enregistrements de `cache_key`, demandés à la source (`fetch`) seulement si besoin.

    - Deux demandes simultanées de la même clé ne font qu'un appel : la
      seconde attend et lit le cache.
    - Si la source échoue (`source_errors`) et qu'une copie périmée existe,
      c'est elle qui est servie : sa date réelle reste affichée dans la ligne
      "Fraîcheur des données". Sans copie, l'erreur remonte.
    """
    con = get_connection(settings)
    cached = read_query_cache(con, cache_key, settings.cache_ttl_days)
    if cached is not None:
        return cached
    with _key_lock(str(settings.cache_db_path), cache_key):
        cached = read_query_cache(con, cache_key, settings.cache_ttl_days)
        if cached is not None:
            return cached
        try:
            records = fetch()
        except source_errors:
            stale = read_query_cache(con, cache_key, None)
            if stale is None:
                raise
            return stale
        write_query_cache(con, cache_key, records)
        return records


def read_query_cache(
    con: duckdb.DuckDBPyConnection,
    cache_key: str,
    ttl_days: int | None,
) -> list[dict] | None:
    """Retourne les enregistrements en cache pour `cache_key`, ou None si absent/expiré.

    `ttl_days=None` : quelle que soit leur ancienneté.
    """
    row = con.execute(
        "SELECT payload_json, fetched_at FROM api_query_cache WHERE cache_key = ?",
        [cache_key],
    ).fetchone()
    if row is None:
        return None

    payload_json, fetched_at = row
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    if ttl_days is not None and datetime.now(timezone.utc) - fetched_at > timedelta(days=ttl_days):
        return None

    return json.loads(payload_json)


def read_query_cache_timestamp(con: duckdb.DuckDBPyConnection, cache_key: str) -> datetime | None:
    """Date de dernière écriture en cache pour `cache_key`, sans vérifier le TTL.

    Sert à afficher la fraîcheur des données à l'utilisateur (ex. "comptes
    OFGL récupérés le ..."), y compris quand l'entrée est encore dans le
    cache mais ancienne — contrairement à `read_query_cache`, qui renvoie
    None dès que le TTL est dépassé.
    """
    row = con.execute(
        "SELECT fetched_at FROM api_query_cache WHERE cache_key = ?",
        [cache_key],
    ).fetchone()
    if row is None:
        return None
    fetched_at = row[0]
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    return fetched_at


def write_query_cache(con: duckdb.DuckDBPyConnection, cache_key: str, records: list[dict]) -> None:
    """Enregistre le résultat d'une requête (liste de dicts JSON-sérialisables) en cache."""
    execute_write(
        con,
        """
        INSERT INTO api_query_cache (cache_key, payload_json, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT (cache_key) DO UPDATE SET
            payload_json = excluded.payload_json,
            fetched_at = excluded.fetched_at
        """,
        [cache_key, json.dumps(records, ensure_ascii=False), datetime.now(timezone.utc)],
    )


def purge_query_cache(prefixes: tuple[str, ...], settings: Settings = SETTINGS) -> None:
    """Oublie les entrées d'un ancien format de clé (l'espace est réutilisé par DuckDB)."""
    con = get_connection(settings)
    for prefix in prefixes:
        execute_write(con, "DELETE FROM api_query_cache WHERE starts_with(cache_key, ?)", [prefix])
