#!/usr/bin/env python3
"""Calcule en masse le score de toutes les communes >= un seuil de population.

Remplit le classement (balise.storage.rankings) en appelant, pour chaque
commune, exactement le même `balise.pipeline.run_audit` que l'écran de
recherche individuel — aucune logique de score dupliquée : le classement
n'est rien d'autre que ce même calcul, répété et stocké.

Peut tourner PENDANT que le site est en ligne, sans le perturber :
- jamais dans le worker gunicorn (un calcul de cette durée le ferait tuer
  par le maître : WORKER TIMEOUT -> SIGKILL, crash déjà rencontré, voir
  server.py) — c'est un processus à part ;
- son propre fichier de cache API (`settings.batch_cache_db_path`), distinct
  de celui du serveur web : DuckDB refuse qu'un second processus ouvre un
  fichier tenu en écriture par un autre ;
- il construit le classement dans un fichier de travail privé et en publie
  un instantané toutes les `--publish-every` communes (copie + renommage
  atomique) : le site affiche le classement qui s'enrichit au fil de l'eau,
  et un calcul interrompu ne perd que les communes depuis la dernière
  publication.

Sur Render, seul le service web a accès au disque persistant (ni la
commande pre-deploy, ni les cron jobs, ni les jobs ponctuels — voir le
README) : lancer ce script depuis le Shell du service web.

Usage :
    python scripts/compute_rankings.py                       # toutes les communes >= 10 000 hab.
    python scripts/compute_rankings.py --limit 20             # test rapide, 20 communes
    python scripts/compute_rankings.py --code-departement 27  # un seul département
    python scripts/compute_rankings.py --min-population 20000 # relever le seuil
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from balise.config import SETTINGS, ranking_exclusion_reason  # noqa: E402
from balise.ingestion.insee import (  # noqa: E402
    CommuneAmbiguousError,
    CommuneNotFoundError,
    InseeError,
    list_communes_above_population,
)
from balise.pipeline import AuditError, AuditResult, audit_to_dict, run_audit  # noqa: E402
from balise.storage import rankings  # noqa: E402


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--min-population", type=int, default=10_000, help="Seuil de population (défaut 10 000).")
    parser.add_argument("--code-departement", default=None, help="Ne calculer qu'un seul département.")
    parser.add_argument("--limit", type=int, default=None, help="Ne traiter que les N premières communes (test).")
    parser.add_argument("--exercice", type=int, default=None, help="Exercice précis (défaut : le plus récent par commune).")
    parser.add_argument("--publish-every", type=int, default=25, help="Publier un instantané toutes les N communes (défaut 25).")
    parser.add_argument("--workers", type=int, default=3, help="Communes analysées en même temps (défaut 3).")
    parser.add_argument(
        "--resume",
        action="store_true",
        help=(
            "Reprendre un calcul interrompu : sauter les communes déjà calculées avec la méthode actuelle "
            "(les échecs et les communes calculées avec une ancienne méthode sont recalculés)."
        ),
    )
    return parser.parse_args()


def _audit_one(commune: dict, exercice: int | None, settings) -> AuditResult | Exception | None:
    """Analyse d'une commune (dans un thread) : résultat, erreur, ou None si elle n'est pas à calculer."""
    code_postal = (commune.get("codesPostaux") or [None])[0]
    if ranking_exclusion_reason(commune.get("code") or "") or not code_postal:
        return None
    try:
        return run_audit(commune.get("nom") or "", code_postal, exercice=exercice, settings=settings)
    except (CommuneNotFoundError, CommuneAmbiguousError, InseeError, AuditError) as exc:
        return exc


def _record_one(con, commune: dict, result: AuditResult | Exception | None) -> str:
    """Enregistre le résultat d'une commune ; retourne une ligne de log."""
    nom = commune.get("nom") or ""
    code_insee = commune.get("code") or ""
    code_postal = (commune.get("codesPostaux") or [None])[0]
    reason = ranking_exclusion_reason(code_insee)
    if reason:
        rankings.record_ranking_exclusion(con, code_insee=code_insee, nom=nom, reason=reason)
        return f"{nom} : HORS CLASSEMENT ({reason[:70]}...)"
    if not code_postal:
        rankings.record_ranking_error(con, code_insee=code_insee, nom=nom, code_postal=None, error="Aucun code postal connu")
        return f"{nom} : ÉCHEC (aucun code postal connu)"

    if isinstance(result, Exception):
        rankings.record_ranking_error(con, code_insee=code_insee, nom=nom, code_postal=code_postal, error=str(result))
        return f"{nom} : ÉCHEC ({result})"

    audit = audit_to_dict(result)
    card, c = result.score_card, result.commune
    rankings.upsert_commune_ranking(
        con,
        code_insee=c.code_insee,
        nom=c.nom,
        code_postal=code_postal,
        code_departement=c.code_departement,
        departement=c.departement,
        code_region=c.code_region,
        region=c.region,
        population=c.population,
        exercice=card.exercice,
        strate_label=audit["strate_label"],
        peer_group_size=card.peer_group_size,
        global_score=card.global_score,
        verdict=card.verdict,
        audit=audit,
        depenses_score=card.spending_score,
        sante_score=card.health.score if card.health else None,
    )
    sante = card.health.score if card.health and card.health.score is not None else "n/d"
    return f"{nom} : {card.global_score}/100 ({card.verdict}) — dépenses {card.spending_score}, santé financière {sante}"


def main() -> int:
    args = _parse_args()
    # Cache API propre au calcul en masse : jamais le fichier du serveur web.
    batch_settings = dataclasses.replace(SETTINGS, cache_db_path=SETTINGS.batch_cache_db_path)

    try:
        with rankings.build_lock(SETTINGS):
            print(f"[compute_rankings] Liste des communes >= {args.min_population} habitants...")
            communes = list_communes_above_population(args.min_population, settings=batch_settings)
            if args.code_departement:
                communes = [c for c in communes if str(c.get("code")).startswith(args.code_departement)]
            con, build_path = rankings.start_build(SETTINGS)
            # Publie tout de suite le schéma à jour : le site masque ainsi dès
            # maintenant les résultats d'une ancienne méthode, au lieu de les
            # afficher jusqu'au premier instantané.
            rankings.publish(con, build_path, SETTINGS)
            if args.resume:
                done = rankings.computed_codes(con)
                before = len(communes)
                communes = [c for c in communes if c.get("code") not in done]
                print(f"[compute_rankings] Reprise : {before - len(communes)} commune(s) déjà calculée(s), ignorée(s).")
            if args.limit:
                communes = communes[: args.limit]
            total = len(communes)
            print(f"[compute_rankings] {total} commune(s) à calculer.", flush=True)
            started = time.time()
            failures = excluded = 0
            with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
                results = pool.map(lambda c: _audit_one(c, args.exercice, batch_settings), communes)
                for i, (commune, result) in enumerate(zip(communes, results), start=1):
                    line = _record_one(con, commune, result)
                    failures += "ÉCHEC" in line
                    excluded += "HORS CLASSEMENT" in line
                    print(f"  [{i}/{total}] {line}", flush=True)
                    if i % args.publish_every == 0 and i < total:
                        rankings.publish(con, build_path, SETTINGS)
                        print(f"[compute_rankings] Instantané publié ({i}/{total}).", flush=True)
            rankings.finish_build(con, build_path, SETTINGS)
    except rankings.RankingsBuildInProgressError as exc:
        print(f"[compute_rankings] {exc}")
        return 1

    elapsed = time.time() - started
    print(f"[compute_rankings] Terminé en {elapsed:.0f}s : {total - failures - excluded} commune(s) calculée(s), {failures} échec(s), {excluded} hors classement.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
