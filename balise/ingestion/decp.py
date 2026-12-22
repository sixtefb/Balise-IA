"""Ingestion des marchés publics DECP (data.economie.gouv.fr, API OpenDataSoft v2.1).

Endpoints "records" (JSON, sans clé), interrogés directement :

    GET {base_url}/api/explore/v2.1/catalog/datasets/decp_augmente/records
        ?where=startswith(idacheteur, "{siren}")

Remarque : le jeu `decp_augmente` est signalé "obsolète" sur certaines pages
data.gouv.fr recensant les sources DECP (une alternative plus récente, le
fichier consolidé "format tabulaire", existe sur data.gouv.fr). Utilisé ici
sur demande explicite.

Champ confirmé par appel réel (voir scripts/probe_apis.py) : le champ
acheteur s'appelle `idacheteur` (pas `acheteur_id`) et contient un SIRET
(14 chiffres), pas un SIREN (9 chiffres) — d'où le filtrage par préfixe via
`startswith()` plutôt qu'une égalité stricte. L'opérateur ODSQL `like` ne
supporte pas les wildcards `%` façon SQL (il fait une recherche plein texte
tokenisée) : il faut utiliser `startswith()` pour un filtrage par préfixe.
Le reste du schéma se résout par correspondance tolérante
(balise.config.DECP_COLUMN_ALIASES) qui échoue explicitement, avec la liste
des champs réellement présents, plutôt que de produire silencieusement un
résultat erroné. Utiliser describe_schema() pour valider/corriger ces alias
au fil de l'eau.
"""

from __future__ import annotations

import threading
import unicodedata
from datetime import datetime, timedelta, timezone

from balise.config import DECP_COLUMN_ALIASES, SETTINGS, Settings
from balise.ingestion._opendatasoft import OpenDataSoftError, fetch_records
from balise.storage.db import cached_query, get_connection, read_query_cache_timestamp


class DecpError(Exception):
    """Erreur générique du module d'ingestion DECP."""


class DecpSchemaError(DecpError):
    """Un champ attendu n'a pas pu être identifié dans les enregistrements DECP reçus."""

    def __init__(self, canonical_field: str, available_fields: list[str]):
        super().__init__(
            f"Impossible d'identifier le champ correspondant à '{canonical_field}' dans "
            f"la réponse DECP. Champs disponibles : {available_fields}. "
            "Complétez balise.config.DECP_COLUMN_ALIASES avec le nom exact constaté."
        )
        self.canonical_field = canonical_field
        self.available_fields = available_fields


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text))
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return without_accents.strip().lower()


def _resolve_field(available_fields: list[str], canonical: str) -> str:
    normalized_map = {_normalize(f): f for f in available_fields}
    candidates = [_normalize(c) for c in DECP_COLUMN_ALIASES.get(canonical, ())]

    for candidate in candidates:
        if candidate in normalized_map:
            return normalized_map[candidate]

    for norm_field, orig_field in normalized_map.items():
        if any(candidate in norm_field for candidate in candidates):
            return orig_field

    raise DecpSchemaError(canonical, available_fields)


def _try_resolve_field(available_fields: list[str], canonical: str) -> str | None:
    try:
        return _resolve_field(available_fields, canonical)
    except DecpSchemaError:
        return None


def _parse_number(raw_value) -> float | None:
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, (int, float)):
        return float(raw_value)
    cleaned = str(raw_value).strip().replace(" ", "").replace("\xa0", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


# Champs lus dans chaque marché (noms confirmés, premiers alias de
# DECP_COLUMN_ALIASES). Paris en a 6 000, avec une quarantaine de champs chacun.
_MARKET_SELECT = ",".join(names[0] for key, names in DECP_COLUMN_ALIASES.items() if key != "commune_acheteur")
_MAINTENANCE_SELECT = ",".join(DECP_COLUMN_ALIASES[key][0] for key in ("commune_acheteur", "montant"))


def _fetch_cached(where: str, settings: Settings, select: str | None = None) -> list[dict]:
    def fetch() -> list[dict]:
        try:
            return fetch_records(
                settings.decp.base_url,
                settings.decp.dataset_marches,
                where=where,
                select=select,
                timeout=settings.decp.request_timeout_seconds,
                max_retries=settings.decp.max_retries,
                retry_backoff_seconds=settings.decp.retry_backoff_seconds,
            )
        except OpenDataSoftError as exc:
            raise DecpError(str(exc)) from exc

    return cached_query(_cache_key(where, settings, select), fetch, settings, source_errors=(DecpError,))


def _cache_key(where: str, settings: Settings, select: str | None = None) -> str:
    # "v2" : les réponses paginées d'avant pouvaient contenir des doublons.
    return f"decp:v2:{settings.decp.dataset_marches}:{where}:{select or '*'}"


def _normalize_records(records: list[dict], montant_minimum: float) -> list[dict]:
    if not records:
        return []

    sample_fields = list(records[0].keys())
    field_map = {
        "id": _try_resolve_field(sample_fields, "id"),
        "acheteur_id": _try_resolve_field(sample_fields, "acheteur_id"),
        "acheteur_nom": _try_resolve_field(sample_fields, "acheteur_nom"),
        "objet": _try_resolve_field(sample_fields, "objet"),
        "code_cpv": _try_resolve_field(sample_fields, "code_cpv"),
        "montant": _resolve_field(sample_fields, "montant"),
        "date_notification": _try_resolve_field(sample_fields, "date_notification"),
        "titulaire_id": _try_resolve_field(sample_fields, "titulaire_id"),
        "titulaire_denomination": _try_resolve_field(sample_fields, "titulaire_denomination"),
    }

    normalized = []
    for record in records:
        montant = _parse_number(record.get(field_map["montant"]))
        if montant is None or montant < montant_minimum:
            continue
        entry = {
            canonical: (record.get(field) if field else None)
            for canonical, field in field_map.items()
            if canonical != "montant"
        }
        entry["montant"] = montant
        normalized.append(entry)
    return normalized


def get_markets_for_commune(siret_acheteur: str, settings: Settings = SETTINGS) -> list[dict]:
    """Retourne les marchés passés par une commune (SIRET/SIREN acheteur), montant >= seuil configuré."""
    where = f'startswith(idacheteur, "{siret_acheteur}")'
    records = _fetch_cached(where, settings, select=_MARKET_SELECT)
    return _normalize_records(records, settings.decp.montant_minimum_pertinent)


def get_markets_freshness(siret_acheteur: str, settings: Settings = SETTINGS) -> datetime | None:
    """Date de dernière récupération (cache) des marchés DECP de cette commune.

    Purement informatif, ne déclenche aucune requête réseau (voir
    ofgl.get_data_freshness pour le même principe côté OFGL).
    """
    where = f'startswith(idacheteur, "{siret_acheteur}")'
    con = get_connection(settings)
    return read_query_cache_timestamp(con, _cache_key(where, settings, _MARKET_SELECT))


def get_comparable_markets(code_cpv_prefix: str, settings: Settings = SETTINGS) -> list[dict]:
    """Retourne les marchés d'une même famille CPV, passés par différentes communes."""
    where = f'startswith(codecpv, "{code_cpv_prefix}")'
    records = _fetch_cached(where, settings)
    return _normalize_records(records, settings.decp.montant_minimum_pertinent)


def get_maintenance_spending_by_commune(settings: Settings = SETTINGS) -> dict[str, float]:
    """Dépenses d'entretien (voirie, espaces verts, bâtiments, nettoyage), sommées par
    commune acheteuse, à l'échelle nationale (`balise.config.DEFAULT_MAINTENANCE_CPV_CODES`).

    Lève DecpError si l'un des codes est injoignable et absent du cache : une
    somme partielle ressemblerait à une vraie dépense, en plus basse.

    Requête indépendante de toute commune particulière : une requête par
    code CPV configuré (chacune mise en cache séparément), pas une requête
    par commune. Sert de table de référence nationale réutilisée pour
    comparer n'importe quelle commune à sa strate (balise.scoring). Une
    quinzaine de secondes au premier appel, puis mise en cache
    (balise.storage.db, TTL `settings.cache_ttl_days`).

    Limite méthodologique assumée : la date disponible est celle de
    notification du marché, pas une exécution annuelle — un accord-cadre
    pluriannuel notifié une année pèse tout son montant sur cette
    "photographie", sans répartition dans le temps. Le total retourné est
    donc un indicateur d'exposition contractuelle cumulée à l'entretien, pas
    une dépense annuelle au sens strict (contrairement aux agrégats OFGL).
    """
    memo_key = str(settings.cache_db_path)
    version = _maintenance_version(settings)
    with _maintenance_memo_lock:
        memo = _maintenance_memo.get(memo_key)
    if memo is not None and version is not None and memo[0] == version:
        return memo[1]

    totals: dict[str, float] = {}
    for cpv in settings.maintenance_cpv_codes:
        records = _fetch_cached(_maintenance_where(cpv.prefix), settings, select=_MAINTENANCE_SELECT)
        if not records:
            continue

        sample_fields = list(records[0].keys())
        commune_field = _try_resolve_field(sample_fields, "commune_acheteur")
        montant_field = _try_resolve_field(sample_fields, "montant")
        if commune_field is None or montant_field is None:
            continue

        for record in records:
            code_insee = _parse_code_insee(record.get(commune_field))
            if code_insee is None:
                continue
            montant = _parse_number(record.get(montant_field))
            if montant is None:
                continue
            totals[code_insee] = totals.get(code_insee, 0.0) + montant

    version = _maintenance_version(settings)
    if version is not None:
        with _maintenance_memo_lock:
            _maintenance_memo[memo_key] = (version, totals)
    return totals


# Cette table sert à chaque analyse et relire ses 12 000 lignes prend près
# d'une seconde : elle est gardée en mémoire tant que le cache dont elle est
# tirée est le même et n'a pas expiré.
_maintenance_memo: dict[str, tuple[tuple, dict[str, float]]] = {}
_maintenance_memo_lock = threading.Lock()


def _maintenance_where(cpv_prefix: str) -> str:
    return f'startswith(codecpv, "{cpv_prefix}")'


def _maintenance_version(settings: Settings) -> tuple | None:
    """Dates de récupération des codes CPV du poste "Entretien", ou None si l'une manque ou a expiré."""
    con = get_connection(settings)
    plus_ancien_valable = datetime.now(timezone.utc) - timedelta(days=settings.cache_ttl_days)
    dates = []
    for cpv in settings.maintenance_cpv_codes:
        fetched_at = read_query_cache_timestamp(
            con, _cache_key(_maintenance_where(cpv.prefix), settings, _MAINTENANCE_SELECT)
        )
        if fetched_at is None or fetched_at < plus_ancien_valable:
            return None
        dates.append(fetched_at)
    return tuple(dates)


def get_maintenance_freshness(settings: Settings = SETTINGS) -> datetime | None:
    """Date de la récupération la plus ancienne parmi les codes CPV du poste "Entretien".

    La table nationale d'entretien est composée d'une requête par code CPV
    configuré (voir get_maintenance_spending_by_commune, une entrée de cache
    par code) : on retourne la plus ancienne des dates de récupération,
    prudente/représentative de la fraîcheur réelle de l'ensemble.
    """
    con = get_connection(settings)
    timestamps = [
        ts
        for cpv in settings.maintenance_cpv_codes
        if (
            ts := read_query_cache_timestamp(
                con, _cache_key(_maintenance_where(cpv.prefix), settings, _MAINTENANCE_SELECT)
            )
        )
        is not None
    ]
    return min(timestamps) if timestamps else None


def _parse_code_insee(raw_value) -> str | None:
    """Valide un code INSEE commune (5 caractères, "2A"/"2B" pour la Corse).

    `codecommuneacheteur` contient parfois une valeur manquante sérialisée
    en flottant NaN par la source ; `str(float('nan'))` vaut "nan", une
    chaîne non vide qui passerait un simple test de troncature/vide et
    agrégerait à tort des enregistrements sans rapport sous une fausse
    "commune" (constaté en direct : plusieurs milliards d'euros cumulés sous
    la clé "nan").
    """
    if raw_value is None:
        return None
    code = str(raw_value).strip()
    if len(code) != 5:
        return None
    if code[:2] in ("2A", "2B"):
        return code if code[2:].isdigit() else None
    return code if code.isdigit() else None


def describe_schema(siret_acheteur: str, settings: Settings = SETTINGS) -> dict:
    """Diagnostic : champs réels reçus pour les marchés d'un acheteur donné.

    À utiliser après un premier appel réel pour valider/corriger
    balise.config.DECP_COLUMN_ALIASES.
    """
    where = f'startswith(idacheteur, "{siret_acheteur}")'
    records = _fetch_cached(where, settings)
    if not records:
        return {"fields": [], "sample_record": None}
    return {"fields": list(records[0].keys()), "sample_record": records[0]}
