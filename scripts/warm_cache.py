#!/usr/bin/env python3
"""Pré-chauffe les caches nationaux avant mise en service.

Le poste de dépense "Entretien" (voir balise.ingestion.decp) est reconstruit
depuis une requête DECP nationale indépendante de toute commune (4 requêtes,
une par code CPV), puis mis en cache 30 jours et réutilisé pour absolument
toutes les communes. La liste des communes de la carte vient elle aussi d'un
appel national. Ce script fait ce travail au démarrage du service, juste avant
gunicorn, plutôt que pendant la requête du premier visiteur.

Lancé par la startCommand de render.yaml ("python scripts/warm_cache.py &&
gunicorn ..."). PAS en preDeployCommand : sur Render, celle-ci tourne sur une
instance sans accès au disque persistant, donc le cache qu'elle remplissait
était perdu aussitôt. Volontairement silencieux sur les erreurs réseau : un
échec ici ne doit pas empêcher le site de démarrer — le cache sera
simplement reconstruit (plus lentement) à la première requête réelle.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

# `python scripts/warm_cache.py` place scripts/ (pas la racine du projet)
# en tête de sys.path : sans ceci, "from balise.ingestion import decp"
# échoue avec ModuleNotFoundError dès que le script est lancé depuis un
# autre répertoire de travail que la racine (constaté en direct en testant
# la commande exacte utilisée par render.yaml).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from balise.ingestion import decp, insee  # noqa: E402
from balise.storage.db import purge_query_cache  # noqa: E402

# Clés des versions précédentes du cache (voir ofgl._cache_key, decp._cache_key).
OLD_CACHE_PREFIXES = ("ofgl:ofgl-", "decp:decp_")


def main() -> int:
    print("[warm_cache] Pré-chauffage des caches nationaux (entretien DECP, liste des communes)...")
    started = time.time()
    try:
        purge_query_cache(OLD_CACHE_PREFIXES)
        totals = decp.get_maintenance_spending_by_commune()
        insee.list_communes_above_population()
    except Exception as exc:  # noqa: BLE001 - lancé avant gunicorn avec "&&" : ne doit JAMAIS empêcher le site de démarrer
        print(f"[warm_cache] Échec (non bloquant, le cache se remplira à la première requête réelle) : {exc!r}")
        return 0

    elapsed = time.time() - started
    print(f"[warm_cache] OK : {len(totals)} communes en cache en {elapsed:.0f}s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
