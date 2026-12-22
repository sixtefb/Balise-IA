"""Résolution commune -> code INSEE + métadonnées, via l'API Découpage administratif.

Source : geo.api.gouv.fr (Etalab/DINUM), construite à partir du Code Officiel
Géographique de l'INSEE. Pas de clé d'API requise :

    GET {base_url}/communes?codePostal={code_postal}&fields=...
        -> communes du code postal, SIREN compris (désambiguïsation par nom en local)
    GET {base_url}/communes/{code_insee}?fields=nom,code,siren,population
        -> seulement si le SIREN manquait dans la première réponse

Les réponses brutes sont mises en cache localement (voir balise.storage.db)
pour éviter de re-solliciter l'API à chaque exécution.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import duckdb
import requests

from balise.config import SETTINGS, Settings
from balise.models import CommuneIdentity
from balise.normalization.strates import strate_for_population
from balise.storage.db import cached_query, execute_write, get_connection

LIST_FIELDS = (
    "nom,code,siren,codesPostaux,population,surface,"
    "codeDepartement,departement,codeRegion,region,codeEpci,epci"
)
DETAIL_FIELDS = "nom,code,siren,population"


class InseeError(Exception):
    """Erreur générique lors de la résolution d'une commune."""


class CommuneNotFoundError(InseeError):
    """Aucune commune ne correspond aux critères fournis."""


class CommuneAmbiguousError(InseeError):
    """Plusieurs communes correspondent aux critères fournis."""

    def __init__(self, message: str, candidates: list[tuple[str, str]]):
        super().__init__(message)
        self.candidates = candidates


def _normalize(text: str) -> str:
    """Normalise un nom de commune pour comparaison.

    Insensible aux accents, à la casse, aux tirets, aux apostrophes et à
    l'abréviation de Saint/Sainte : "st etienne du rouvray" désigne bien
    "Saint-Étienne-du-Rouvray".
    """
    decomposed = unicodedata.normalize("NFKD", text.replace("œ", "oe").replace("Œ", "oe"))
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    words = re.sub(r"[^a-z0-9]+", " ", without_accents.casefold()).split()
    return " ".join({"st": "saint", "ste": "sainte"}.get(word, word) for word in words)


def resolve_commune(
    nom: str,
    code_postal: str,
    settings: Settings = SETTINGS,
    use_cache: bool = True,
) -> CommuneIdentity:
    """Résout un couple (nom, code postal) vers une CommuneIdentity.

    Lève CommuneNotFoundError, CommuneAmbiguousError, ou InseeError (erreur
    réseau/API après épuisement des tentatives).
    """
    con = get_connection(settings)
    nom_key = _normalize(nom)

    if use_cache:
        cached_payload = _read_cache(con, nom_key, code_postal, settings.cache_ttl_days)
        if cached_payload is not None:
            return _identity_from_payload(cached_payload)

    candidates = _fetch_list_by_code_postal(code_postal, settings)
    selected = _select_result(candidates, nom, code_postal)
    payload = selected if selected.get("siren") else {**selected, **_fetch_detail_by_code_insee(selected["code"], settings)}

    _write_cache(con, nom_key, code_postal, payload)
    return _identity_from_payload(payload)


def list_communes_above_population(
    min_population: int = 10_000,
    settings: Settings = SETTINGS,
) -> list[dict]:
    """Communes françaises dont la population dépasse le seuil donné.

    Utilisé pour la sélection par carte de l'interface (choisir une région
    puis une commune dedans) : indépendant de toute résolution individuelle
    de commune. `geo.api.gouv.fr` ne supporte pas de filtre serveur par
    population (paramètre silencieusement ignoré, constaté en direct) — le
    filtrage se fait donc côté client sur la liste complète (~35 000
    communes, une seule requête, pas de pagination sur cette API). Mis en
    cache comme le reste (TTL `settings.cache_ttl_days`) : cette liste ne
    change quasiment jamais.

    Champs retournés par commune : nom, code (INSEE), codesPostaux,
    population, codeRegion, centre (point GeoJSON {type, coordinates}).
    """
    url = f"{settings.insee.base_url}/communes"
    params = {"fields": "nom,code,codesPostaux,population,codeRegion,centre", "format": "json"}

    def fetch() -> list[dict]:
        # 35 000 communes : la réponse met plusieurs secondes à arriver.
        all_communes = _get_json_with_retries(url, params, settings, timeouts=(60.0, 60.0))
        return [c for c in all_communes if (c.get("population") or 0) >= min_population]

    return cached_query(f"insee:communes_above:{min_population}", fetch, settings, source_errors=(InseeError,))


def _fetch_list_by_code_postal(code_postal: str, settings: Settings) -> list[dict]:
    url = f"{settings.insee.base_url}/communes"
    params = {"codePostal": code_postal, "fields": LIST_FIELDS, "format": "json"}
    return _get_json_with_retries(url, params, settings)


def _fetch_detail_by_code_insee(code_insee: str, settings: Settings) -> dict:
    url = f"{settings.insee.base_url}/communes/{code_insee}"
    params = {"fields": DETAIL_FIELDS, "format": "json"}
    return _get_json_with_retries(url, params, settings)


def _get_json_with_retries(url: str, params: dict, settings: Settings, timeouts: tuple[float, ...] | None = None):
    timeouts = timeouts or settings.insee.request_timeouts_seconds
    last_error: Exception | None = None
    for attempt, timeout in enumerate(timeouts, start=1):
        try:
            response = requests.get(url, params=params, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < len(timeouts):
                time.sleep(settings.insee.retry_backoff_seconds * attempt)

    raise InseeError(
        "L'annuaire officiel des communes (geo.api.gouv.fr) ne répond pas pour le moment. "
        "Réessayez dans quelques minutes."
    ) from last_error


def _select_result(results: list[dict], nom: str, code_postal: str) -> dict:
    if not results:
        raise CommuneNotFoundError(f"Aucune commune trouvée pour '{nom}' ({code_postal}).")

    if len(results) == 1:
        return results[0]

    exact_matches = [r for r in results if _normalize(r.get("nom", "")) == _normalize(nom)]
    if len(exact_matches) == 1:
        return exact_matches[0]

    candidates = [(r.get("nom", "?"), r.get("code", "?")) for r in results]
    raise CommuneAmbiguousError(
        f"{len(results)} communes correspondent à '{nom}' ({code_postal}) : "
        f"{', '.join(f'{n} ({c})' for n, c in candidates)}. "
        "Précisez le nom exact de la commune.",
        candidates=candidates,
    )


def _identity_from_payload(payload: dict) -> CommuneIdentity:
    population = payload.get("population")
    departement = payload.get("departement") or {}
    region = payload.get("region") or {}
    epci = payload.get("epci") or {}

    return CommuneIdentity(
        code_insee=payload["code"],
        nom=payload["nom"],
        codes_postaux=tuple(payload.get("codesPostaux", [])),
        siren=payload.get("siren"),
        population=population,
        surface_km2=payload.get("surface"),
        code_departement=payload.get("codeDepartement") or departement.get("code", ""),
        departement=departement.get("nom", ""),
        code_region=payload.get("codeRegion") or region.get("code", ""),
        region=region.get("nom", ""),
        code_epci=payload.get("codeEpci") or (epci.get("code") if epci else None),
        epci=epci.get("nom") if epci else None,
        strate_demographique=strate_for_population(population) if population is not None else None,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _read_cache(
    con: duckdb.DuckDBPyConnection,
    nom_key: str,
    code_postal: str,
    ttl_days: int,
) -> dict | None:
    row = con.execute(
        "SELECT payload_json, fetched_at FROM insee_commune_cache "
        "WHERE nom_recherche = ? AND code_postal = ?",
        [nom_key, code_postal],
    ).fetchone()
    if row is None:
        return None

    payload_json, fetched_at = row
    if fetched_at is None:
        return None
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - fetched_at > timedelta(days=ttl_days):
        return None

    return json.loads(payload_json)


def _write_cache(con: duckdb.DuckDBPyConnection, nom_key: str, code_postal: str, payload: dict) -> None:
    execute_write(
        con,
        """
        INSERT INTO insee_commune_cache (nom_recherche, code_postal, code_insee, payload_json, fetched_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (nom_recherche, code_postal) DO UPDATE SET
            code_insee = excluded.code_insee,
            payload_json = excluded.payload_json,
            fetched_at = excluded.fetched_at
        """,
        [nom_key, code_postal, payload.get("code"), json.dumps(payload, ensure_ascii=False), datetime.now(timezone.utc)],
    )
