"""Réglages gunicorn, lus automatiquement au démarrage depuis la racine du projet.

Les options de la ligne de commande (render.yaml, ou la Start Command saisie
dans Render) restent prioritaires : `--workers 1 --timeout 180` ne change pas.
"""

import ctypes

# Plusieurs requêtes en parallèle dans un même processus. DuckDB n'accepte
# qu'un processus en écriture sur le cache, donc pas plusieurs workers ; mais
# avec un worker "sync", l'analyse d'une nouvelle commune bloquait tout le site
# pour les autres visiteurs. Avec "gthread", une requête longue n'empêche pas
# non plus le worker de répondre au signal de vie du maître.
worker_class = "gthread"
threads = 8

# glibc réserve par défaut une zone de mémoire par thread et ne la rend pas :
# sur un scénario lourd, le pic passe de 450 à 350 Mo en se limitant à deux
# (l'offre Render "starter" en a 512). Même effet que MALLOC_ARENA_MAX=2.
M_ARENA_MAX = -8
try:
    ctypes.CDLL("libc.so.6").mallopt(M_ARENA_MAX, 2)
except (OSError, AttributeError):
    pass  # autre système que Linux/glibc (développement sur macOS, Windows)
