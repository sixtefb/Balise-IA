"""Ingestion des agrégats financiers OFGL (data.ofgl.fr, API OpenDataSoft v2.1).

Endpoints "records" (JSON, sans clé), interrogés directement plutôt que par
téléchargement de fichier complet :

    GET {base_url}/api/explore/v2.1/catalog/datasets/{dataset_id}/records
        ?where=insee="{code_insee}"
    GET {base_url}/api/explore/v2.1/catalog/datasets/{dataset_id}/records
        ?where=tranche_population="{valeur_strate}"

Les jeux "ofgl-base-communes" / "ofgl-base-communes-consolidee" sont publiés
au format long (une ligne par commune x exercice x agrégat).

Champs confirmés par appel réel (voir scripts/probe_apis.py) : `insee` et
`tranche_population` (le champ démographique s'appelle `tranche_population`
dans ce dataset, pas `strate`). Le reste du schéma (agrégats, montants,
population, département/région) se résout par correspondance tolérante
(balise.config.OFGL_COLUMN_ALIASES / OFGL_AGGREGATE_ALIASES) qui échoue
explicitement, avec la liste des champs réellement présents, plutôt que de
produire silencieusement un résultat erroné. Utiliser describe_schema()
pour valider/corriger ces alias au fil de l'eau.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import chain

from balise.config import (
    OFGL_AGGREGATE_ALIASES,
    OFGL_AGGREGATE_QUERY_LABELS,
    OFGL_BUDGET_PRINCIPAL_LABEL,
    OFGL_BUDGET_PRINCIPAL_VALUE,
    OFGL_COLUMN_ALIASES,
    OFGL_PEER_FIELDS,
    SETTINGS,
    Settings,
)
from balise.ingestion._opendatasoft import OpenDataSoftError, fetch_records
from balise.storage.db import cached_query, get_connection, read_query_cache_timestamp


class OfglError(Exception):
    """Erreur générique du module d'ingestion OFGL."""


class OfglSchemaError(OfglError):
    """Un champ attendu n'a pas pu être identifié dans les enregistrements OFGL reçus."""

    def __init__(self, canonical_field: str, available_fields: list[str]):
        super().__init__(
            f"Impossible d'identifier le champ correspondant à '{canonical_field}' dans "
            f"la réponse OFGL. Champs disponibles : {available_fields}. "
            "Complétez balise.config.OFGL_COLUMN_ALIASES avec le nom exact constaté."
        )
        self.canonical_field = canonical_field
        self.available_fields = available_fields


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text))
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return without_accents.strip().lower()


def _resolve_field(available_fields: list[str], canonical: str) -> str:
    normalized_map = {_normalize(f): f for f in available_fields}
    candidates = [_normalize(c) for c in OFGL_COLUMN_ALIASES.get(canonical, ())]

    for candidate in candidates:
        if candidate in normalized_map:
            return normalized_map[candidate]

    for norm_field, orig_field in normalized_map.items():
        if any(candidate in norm_field for candidate in candidates):
            return orig_field

    raise OfglSchemaError(canonical, available_fields)


def _try_resolve_field(available_fields: list[str], canonical: str) -> str | None:
    try:
        return _resolve_field(available_fields, canonical)
    except OfglSchemaError:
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


def _parse_oui_non(raw_value) -> bool | None:
    if raw_value is None:
        return None
    normalized = _normalize(str(raw_value))
    if normalized == "oui":
        return True
    if normalized == "non":
        return False
    return None


def _match_aggregate(agregat_label) -> str | None:
    """Match un libellé d'agrégat OFGL à un poste de dépense canonique.

    Comparaison exacte (et non par sous-chaîne) : le jeu réel contient des
    libellés qui se chevauchent en sous-chaîne (ex. "Dépenses de
    fonctionnement" vs "Autres dépenses de fonctionnement", "Encours de
    dette" vs "Encours de dette - Dettes bancaires et assimilées"). Une
    correspondance par sous-chaîne ferait écraser la valeur totale par une
    valeur de sous-catégorie selon l'ordre d'arrivée des enregistrements.
    """
    if not agregat_label:
        return None
    normalized_label = _normalize(agregat_label)
    for item_key, aliases in OFGL_AGGREGATE_ALIASES.items():
        if any(_normalize(alias) == normalized_label for alias in aliases):
            return item_key
    return None


def _dataset_id(dataset: str, settings: Settings) -> str:
    return getattr(settings.ofgl, f"dataset_{dataset}")


def _cache_key(dataset_id: str, where: str) -> str:
    # "v2" : les groupes de plus de 6 000 communes étaient tronqués avant.
    return f"ofgl:v2:{dataset_id}:{where}"


def _fetch(dataset_id: str, where: str, settings: Settings, **options):
    try:
        return fetch_records(
            settings.ofgl.base_url,
            dataset_id,
            where=where,
            timeout=settings.ofgl.request_timeout_seconds,
            max_retries=settings.ofgl.max_retries,
            retry_backoff_seconds=settings.ofgl.retry_backoff_seconds,
            **options,
        )
    except OpenDataSoftError as exc:
        raise OfglError(str(exc)) from exc


def _fetch_cached(dataset_id: str, where: str, settings: Settings) -> list[dict]:
    return cached_query(
        _cache_key(dataset_id, where),
        lambda: _fetch(dataset_id, where, settings),
        settings,
        source_errors=(OfglError,),
    )


def _pivot_records(records: Iterable[dict], exercice: int | None = None) -> dict[str, dict]:
    """Une entrée par commune, à partir d'une ligne par commune et par agrégat."""
    records = iter(records)
    first = next(records, None)
    if first is None:
        return {}

    sample_fields = list(first.keys())
    code_insee_field = _resolve_field(sample_fields, "code_insee")
    siren_field = _try_resolve_field(sample_fields, "siren")
    population_field = _try_resolve_field(sample_fields, "population")
    dep_field = _try_resolve_field(sample_fields, "code_departement")
    reg_field = _try_resolve_field(sample_fields, "code_region")
    exercice_field = _try_resolve_field(sample_fields, "exercice")
    strate_field = _try_resolve_field(sample_fields, "strate")
    nom_field = _try_resolve_field(sample_fields, "commune_nom")
    type_budget_field = _try_resolve_field(sample_fields, "type_de_budget")
    agregat_field = _resolve_field(sample_fields, "agregat")
    montant_field = _resolve_field(sample_fields, "montant")
    rural_field = _try_resolve_field(sample_fields, "rural")
    montagne_field = _try_resolve_field(sample_fields, "montagne")
    touristique_field = _try_resolve_field(sample_fields, "touristique")
    qpv_field = _try_resolve_field(sample_fields, "qpv")
    revenu_field = _try_resolve_field(sample_fields, "tranche_revenu")

    by_commune: dict[str, dict] = {}
    for record in chain((first,), records):
        if exercice is not None and exercice_field is not None:
            record_exercice = _parse_number(record.get(exercice_field))
            if record_exercice is not None and int(record_exercice) != int(exercice):
                continue

        # Ne retenir que le budget principal pour les agrégats financiers de
        # la commune : un budget annexe (régie, portage de repas...) partage
        # les mêmes libellés d'agrégat, avec ses propres montants (souvent 0
        # ou sans rapport), et écraserait silencieusement la valeur du budget
        # principal si les deux étaient mélangés dans la même entrée.
        if type_budget_field is not None:
            budget_value = _normalize(record.get(type_budget_field) or "")
            if budget_value != OFGL_BUDGET_PRINCIPAL_VALUE:
                continue

        code_insee_value = str(record.get(code_insee_field) or "").strip()
        if not code_insee_value:
            continue

        entry = by_commune.setdefault(
            code_insee_value,
            {
                "code_insee": code_insee_value,
                "siren": record.get(siren_field) if siren_field else None,
                "population": _parse_number(record.get(population_field)) if population_field else None,
                "code_departement": (
                    str(record.get(dep_field)).strip() if dep_field and record.get(dep_field) is not None else None
                ),
                "code_region": (
                    str(record.get(reg_field)).strip() if reg_field and record.get(reg_field) is not None else None
                ),
                "strate": record.get(strate_field) if strate_field else None,
                "nom": record.get(nom_field) if nom_field else None,
                "rural": _parse_oui_non(record.get(rural_field)) if rural_field else None,
                "montagne": _parse_oui_non(record.get(montagne_field)) if montagne_field else None,
                "touristique": _parse_oui_non(record.get(touristique_field)) if touristique_field else None,
                "qpv": _parse_oui_non(record.get(qpv_field)) if qpv_field else None,
                "tranche_revenu": record.get(revenu_field) if revenu_field else None,
            },
        )

        item_key = _match_aggregate(record.get(agregat_field))
        if item_key is not None:
            entry[item_key] = _parse_number(record.get(montant_field))

    return by_commune


def _agregats_and_budget_where_clause() -> str:
    """Clause commune 'même agrégats que le scoring + budget principal seulement'.

    Sans cette restriction, `where=insee="..."` seul renvoie TOUTES les
    lignes de la commune (tous exercices x tous agrégats OFGL x budget
    principal ET tous les budgets annexes) : plus de 6 000 lignes pour Paris.
    Restreindre la requête aux seuls agrégats utilisés par le scoring ramène
    le volume à quelques dizaines de lignes : une seule page suffit.
    """
    agregat_values = ", ".join(f'"{label}"' for label in OFGL_AGGREGATE_QUERY_LABELS.values())
    return f'type_de_budget="{OFGL_BUDGET_PRINCIPAL_LABEL}" and agregat in ({agregat_values})'


def get_financial_data(
    code_insee: str,
    exercice: int | None = None,
    dataset: str = "communes",
    settings: Settings = SETTINGS,
) -> dict | None:
    """Retourne les agrégats financiers d'une commune (éventuellement filtrés sur un exercice).

    Sans `exercice`, `_pivot_records` ne filtre pas par année : pour un
    agrégat donné, la valeur retenue serait celle du dernier enregistrement
    rencontré dans la réponse API, pas nécessairement le plus récent. Passer
    `exercice` explicitement (voir `latest_exercice`) pour un résultat
    déterministe.
    """
    dataset_id = _dataset_id(dataset, settings)
    where = f'insee="{code_insee}" and {_agregats_and_budget_where_clause()}'
    records = _fetch_cached(dataset_id, where, settings)
    by_commune = _pivot_records(records, exercice=exercice)
    return by_commune.get(str(code_insee))


def get_data_freshness(code_insee: str, dataset: str = "communes", settings: Settings = SETTINGS) -> datetime | None:
    """Date de dernière récupération (cache) des données OFGL de cette commune.

    Purement informatif (affiché sur le rapport pour la transparence sur la
    provenance des données) : ne déclenche aucune requête réseau, se
    contente de lire le timestamp déjà associé à la même clé de cache que
    `get_financial_data`.
    """
    dataset_id = _dataset_id(dataset, settings)
    where = f'insee="{code_insee}" and {_agregats_and_budget_where_clause()}'
    con = get_connection(settings)
    return read_query_cache_timestamp(con, _cache_key(dataset_id, where))


def latest_exercice(code_insee: str, dataset: str = "communes", settings: Settings = SETTINGS) -> int | None:
    """Exercice budgétaire le plus récent disponible (budget principal) pour cette commune."""
    dataset_id = _dataset_id(dataset, settings)
    where = f'insee="{code_insee}" and {_agregats_and_budget_where_clause()}'
    records = _fetch_cached(dataset_id, where, settings)
    if not records:
        return None

    sample_fields = list(records[0].keys())
    exercice_field = _try_resolve_field(sample_fields, "exercice")
    type_budget_field = _try_resolve_field(sample_fields, "type_de_budget")
    if exercice_field is None:
        return None

    years: list[int] = []
    for record in records:
        if type_budget_field is not None:
            if _normalize(record.get(type_budget_field) or "") != OFGL_BUDGET_PRINCIPAL_VALUE:
                continue
        value = _parse_number(record.get(exercice_field))
        if value is not None:
            years.append(int(value))
    return max(years) if years else None


def _peer_group_where_clauses(strate_value: str, exercice: int | None) -> list[str]:
    """Une clause `where` par agrégat suivi (voir get_peer_group_financial_data)."""
    base_where = f'tranche_population="{strate_value}" and type_de_budget="{OFGL_BUDGET_PRINCIPAL_LABEL}"'
    if exercice is not None:
        base_where += f" and year(exer)={int(exercice)}"
    return [f'{base_where} and agregat="{label}"' for label in OFGL_AGGREGATE_QUERY_LABELS.values()]


def peer_group_is_cached(
    strate_value: str, exercice: int, dataset: str = "communes", settings: Settings = SETTINGS
) -> bool:
    """True si les comptes de toute la strate pour cet exercice sont déjà en cache et encore valables.

    Permet de se servir d'un exercice déjà chargé sans risquer de déclencher
    les requêtes nationales d'un exercice qui ne l'est pas.
    """
    con = get_connection(settings)
    fetched_at = read_query_cache_timestamp(con, _peer_group_cache_key(_dataset_id(dataset, settings), strate_value, exercice))
    if fetched_at is None:
        return False
    return fetched_at >= datetime.now(timezone.utc) - timedelta(days=settings.cache_ttl_days)


def _peer_group_cache_key(dataset_id: str, strate_value: str, exercice: int | None) -> str:
    return _cache_key(dataset_id, f"strate={strate_value}:exercice={exercice}")


def _fetch_peer_group(dataset_id: str, strate_value: str, exercice: int | None, settings: Settings) -> list[dict]:
    """Une entrée par commune de la strate, agrégats fusionnés au fil de leur réception."""

    def load(where: str) -> dict[str, dict]:
        return _fetch(
            dataset_id,
            where,
            settings,
            select=OFGL_PEER_FIELDS,
            consume=lambda records: _pivot_records(records, exercice=exercice),
        )

    by_commune: dict[str, dict] = {}
    clauses = _peer_group_where_clauses(strate_value, exercice)
    with ThreadPoolExecutor(max_workers=len(clauses)) as pool:
        for partial in pool.map(load, clauses):
            for code, entry in partial.items():
                known = by_commune.setdefault(code, entry)
                if known is not entry:
                    known.update({k: v for k, v in entry.items() if k in OFGL_AGGREGATE_ALIASES})
    return list(by_commune.values())


def get_peer_group_financial_data(
    strate_value: str,
    exercice: int | None = None,
    code_departement: str | None = None,
    code_region: str | None = None,
    exclude_code_insee: str | None = None,
    dataset: str = "communes",
    settings: Settings = SETTINGS,
) -> list[dict]:
    """Retourne les agrégats financiers des communes de la même strate OFGL (`where=strate=...`).

    Le filtrage par département/région se fait côté client (après réception),
    faute de connaître avec certitude le nom exact du champ correspondant
    pour l'inclure dans la clause `where` envoyée à l'API.

    La requête est volontairement restreinte côté serveur (budget principal
    uniquement, exercice si fourni, champs utiles seulement) et découpée en
    une requête par agrégat, lancées en parallèle. Le cache garde le résultat
    fusionné (une entrée par commune), pas les lignes reçues : les strates de
    villages comptent jusqu'à 11 000 communes.
    """
    dataset_id = _dataset_id(dataset, settings)
    peers = cached_query(
        _peer_group_cache_key(dataset_id, strate_value, exercice),
        lambda: _fetch_peer_group(dataset_id, strate_value, exercice, settings),
        settings,
        source_errors=(OfglError,),
    )
    if code_departement is not None:
        peers = [p for p in peers if p.get("code_departement") == code_departement]
    if code_region is not None:
        peers = [p for p in peers if p.get("code_region") == code_region]
    if exclude_code_insee is not None:
        peers = [p for p in peers if p["code_insee"] != exclude_code_insee]
    return peers


def describe_schema(code_insee: str, dataset: str = "communes", settings: Settings = SETTINGS) -> dict:
    """Diagnostic : champs réels + valeurs distinctes de l'agrégat, pour une commune donnée.

    À utiliser après un premier appel réel pour valider/corriger
    balise.config.OFGL_COLUMN_ALIASES et OFGL_AGGREGATE_ALIASES.
    """
    dataset_id = _dataset_id(dataset, settings)
    where = f'insee="{code_insee}"'
    records = _fetch_cached(dataset_id, where, settings)
    if not records:
        return {"fields": [], "agregat_distinct_values": [], "sample_record": None}

    fields = list(records[0].keys())
    result: dict = {"fields": fields, "sample_record": records[0]}
    agregat_field = _try_resolve_field(fields, "agregat")
    if agregat_field is not None:
        result["agregat_field"] = agregat_field
        result["agregat_distinct_values"] = sorted({r.get(agregat_field) for r in records if r.get(agregat_field)})
    return result
