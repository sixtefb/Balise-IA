#!/usr/bin/env python3
"""Pré-chauffe le cache national "Entretien" (DECP) avant mise en service.

Le poste de dépense "Entretien" (voir balise.ingestion.decp) est reconstruit
depuis une requête DECP nationale indépendante de toute commune : ~2 min au
premier appel (4 requêtes, une par code CPV), puis mis en cache 30 jours et
réutilisé pour absolument toutes les communes. Sans pré-chauffage, c'est la
toute première requête /api/audit reçue par le service en production qui
paierait ces ~2 min en plein milieu d'une requête HTTP (risque de dépasser
le timeout du proxy). Ce script fait ce travail au démarrage du service,
juste avant gunicorn, plutôt que pendant une requête utilisateur.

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

from balise.ingestion import decp  # noqa: E402


def main() -> int:
    print("[warm_cache] Pré-chauffage du cache national 'Entretien' (DECP)...")
    started = time.time()
    try:
        totals = decp.get_maintenance_spending_by_commune()
    except Exception as exc:  # noqa: BLE001 - lancé avant gunicorn avec "&&" : ne doit JAMAIS empêcher le site de démarrer
        print(f"[warm_cache] Échec (non bloquant, le cache se remplira à la première requête réelle) : {exc!r}")
        return 0

    elapsed = time.time() - started
    print(f"[warm_cache] OK : {len(totals)} communes en cache en {elapsed:.0f}s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
