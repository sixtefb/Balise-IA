"""Client générique pour l'API OpenDataSoft v2.1, utilisé par OFGL et DECP.

Deux points d'accès du même jeu :

- `/records` : une page de 100 lignes au plus, avec `total_count` ;
- `/exports/jsonl` : toutes les lignes en un seul appel, sans plafond, une par ligne.

La première page suffit quand elle contient tout. Au-delà, on demande
l'export, jamais la page suivante : sans ordre de tri, le serveur ne garantit
pas que deux pages successives se complètent. Constaté en direct sur DECP
(codecpv 45233140) : 8 358 lignes paginées contenaient 369 doublons, donc 369
lignes manquantes, alors que l'export n'en contient aucun. La pagination
demandait en plus un aller-retour par centaine de lignes et s'arrêtait à 10 000.

L'export est lu au fil de l'eau : un groupe de 11 000 villages x 8 agrégats
gardé en entier ferait dépasser les 512 Mo de mémoire du serveur.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Callable, Iterable, Iterator, TypeVar

import requests

ODS_MAX_LIMIT = 100
# Appels simultanés aux portails, tous modules confondus : assez pour ne pas
# attendre les agrégats un par un, assez peu pour ne pas être limité par la
# source ni saturer la mémoire du serveur.
MAX_CONCURRENT_CALLS = 6
_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)


T = TypeVar("T")


class OpenDataSoftError(Exception):
    """Erreur générique d'appel à une API OpenDataSoft (réseau, HTTP, ou format de réponse)."""


class _IncompleteExportError(ValueError):
    """L'export ne contient pas le nombre de lignes annoncé par la source."""


def fetch_records(
    base_url: str,
    dataset_id: str,
    where: str | None = None,
    select: str | None = None,
    timeout: float = 30.0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 1.0,
    consume: Callable[[Iterable[dict]], T] = list,
) -> T:
    """Récupère tous les enregistrements correspondant à `where` (clause ODSQL), sans plafond.

    `select` limite les champs demandés (utile quand il y a beaucoup de lignes).
    `consume` reçoit les enregistrements un par un et son résultat est
    retourné ; par défaut, la liste complète.
    """
    url = f"{base_url}/api/explore/v2.1/catalog/datasets/{dataset_id}"
    params: dict = {}
    if where:
        params["where"] = where
    if select:
        params["select"] = select
    retry = (timeout, max_retries, retry_backoff_seconds)

    first_page = _with_retries(f"{url}/records", {**params, "limit": ODS_MAX_LIMIT}, _read_json, *retry)
    results = first_page.get("results", [])
    total_count = first_page.get("total_count", len(results))
    if total_count <= len(results):
        return consume(results)

    def read(response: requests.Response) -> T:
        return _consume_export(response, consume, total_count)

    return _with_retries(f"{url}/exports/jsonl", params, read, *retry, stream=True)


def _read_json(response: requests.Response) -> dict:
    return response.json()


def _consume_export(response: requests.Response, consume: Callable[[Iterable[dict]], T], expected_count: int) -> T:
    received = 0

    def rows() -> Iterator[dict]:
        nonlocal received
        for line in response.iter_lines(chunk_size=64 * 1024):
            if line:
                received += 1
                yield json.loads(line)

    result = consume(rows())
    if received != expected_count:
        raise _IncompleteExportError(f"{received} lignes reçues sur {expected_count}")
    return result


def _with_retries(
    url: str,
    params: dict,
    read: Callable[[requests.Response], T],
    timeout: float,
    max_retries: int,
    retry_backoff_seconds: float,
    stream: bool = False,
) -> T:
    last_error: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            with _slots, requests.get(url, params=params, timeout=timeout, stream=stream) as response:
                response.raise_for_status()
                return read(response)
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < max_retries:
                time.sleep(retry_backoff_seconds * attempt)
    raise OpenDataSoftError(
        f"Échec de l'appel à {url} (params={params}) après {max_retries} tentatives : {last_error}"
    ) from last_error
