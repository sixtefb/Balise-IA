#!/usr/bin/env python3
"""Serveur HTTP Balise IA : sert l'interface (static/) et l'API d'audit.

Usage :
    python server.py                 # http://127.0.0.1:5000
    PORT=8000 python server.py       # autre port (ex. macOS : AirPlay Receiver
                                      # occupe le 5000 par défaut depuis Monterey)
    FLASK_DEBUG=1 python server.py   # rechargement auto pendant le développement
"""

from __future__ import annotations

import os
import re
import unicodedata

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from balise.ingestion.insee import list_communes_above_population
from balise.pipeline import (
    AuditError,
    CommuneAmbiguousError,
    CommuneNotFoundError,
    InseeError,
    SourceUnavailableError,
    audit_to_dict,
    run_audit,
    run_history,
    statuses_by_exercice,
)
from balise.report.pdf import generate_pdf
from balise.storage import rankings

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="")

# Le pré-chauffage du cache national "Entretien" (DECP) se fait avant le
# démarrage du serveur, dans un processus à part : voir scripts/warm_cache.py
# et la startCommand de render.yaml. Les réglages de gunicorn (plusieurs
# requêtes traitées en parallèle) sont dans gunicorn.conf.py.


@app.errorhandler(Exception)
def handle_unexpected_error(exc: Exception):
    """L'interface attend toujours du JSON des routes /api, même en cas d'erreur imprévue."""
    if not request.path.startswith("/api/"):
        if isinstance(exc, HTTPException):
            return exc
        app.logger.exception("Erreur imprévue sur %s", request.path)
        return "Erreur interne.", 500
    if isinstance(exc, HTTPException):
        return jsonify({"error": f"Requête refusée ({exc.code})."}), exc.code
    app.logger.exception("Erreur imprévue sur %s", request.path)
    return jsonify({"error": "Une erreur imprévue est survenue. Réessayez dans quelques instants."}), 500


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


def _audit_error_response(exc: InseeError | AuditError):
    """Message et code HTTP d'une analyse impossible.

    Jamais 502 ni 504 : les hébergeurs (Render, Cloudflare) peuvent remplacer
    ces réponses par leur propre page, et le message serait perdu.
    """
    if isinstance(exc, CommuneAmbiguousError):
        status = 409
    elif isinstance(exc, CommuneNotFoundError):
        status = 404
    elif isinstance(exc, AuditError) and not isinstance(exc, SourceUnavailableError):
        status = 422  # la commune existe, mais sans comptes exploitables
    else:
        status = 503
    return jsonify({"error": str(exc)}), status


def _parse_compare_to(req) -> list[tuple[str, str]] | None:
    """Communes de comparaison choisies manuellement (paramètres répétés, appariés par position)."""
    noms = req.args.getlist("compare_commune")
    codes_postaux = req.args.getlist("compare_code_postal")
    pairs = [
        (nom.strip(), cp.strip())
        for nom, cp in zip(noms, codes_postaux)
        if nom.strip() and cp.strip()
    ]
    return pairs or None


@app.get("/api/audit")
def api_audit():
    commune_nom = (request.args.get("commune") or "").strip()
    code_postal = (request.args.get("code_postal") or "").strip()
    exercice_raw = request.args.get("exercice")

    if not commune_nom or not code_postal:
        return jsonify({"error": "Paramètres 'commune' et 'code_postal' requis."}), 400

    exercice = None
    if exercice_raw:
        try:
            exercice = int(exercice_raw)
        except ValueError:
            return jsonify({"error": "'exercice' doit être un entier (ex. 2023)."}), 400

    try:
        result = run_audit(commune_nom, code_postal, exercice=exercice, compare_to=_parse_compare_to(request))
    except (InseeError, AuditError) as exc:
        return _audit_error_response(exc)

    return jsonify(audit_to_dict(result))


def _pdf_filename(commune_nom: str) -> str:
    slug = unicodedata.normalize("NFKD", commune_nom)
    slug = "".join(c for c in slug if not unicodedata.combining(c))
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", slug).strip("-").lower() or "commune"
    return f"balise-ia-{slug}.pdf"


@app.get("/api/audit/pdf")
def api_audit_pdf():
    commune_nom = (request.args.get("commune") or "").strip()
    code_postal = (request.args.get("code_postal") or "").strip()
    exercice_raw = request.args.get("exercice")

    if not commune_nom or not code_postal:
        return jsonify({"error": "Paramètres 'commune' et 'code_postal' requis."}), 400

    exercice = None
    if exercice_raw:
        try:
            exercice = int(exercice_raw)
        except ValueError:
            return jsonify({"error": "'exercice' doit être un entier (ex. 2023)."}), 400

    try:
        result = run_audit(commune_nom, code_postal, exercice=exercice, compare_to=_parse_compare_to(request))
    except (InseeError, AuditError) as exc:
        return _audit_error_response(exc)

    audit = {**audit_to_dict(result), "statuts_par_exercice": statuses_by_exercice(result)}
    pdf_bytes = generate_pdf(audit)
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{_pdf_filename(result.commune.nom)}"'},
    )


@app.get("/api/audit/history")
def api_audit_history():
    commune_nom = (request.args.get("commune") or "").strip()
    code_postal = (request.args.get("code_postal") or "").strip()
    years_raw = request.args.get("years", "5")

    if not commune_nom or not code_postal:
        return jsonify({"error": "Paramètres 'commune' et 'code_postal' requis."}), 400

    try:
        years = int(years_raw)
    except ValueError:
        return jsonify({"error": "'years' doit être un entier."}), 400

    try:
        result = run_history(commune_nom, code_postal, years=years)
    except (InseeError, AuditError) as exc:
        return _audit_error_response(exc)

    return jsonify(result)


@app.get("/api/communes")
def api_communes():
    """Communes de plus de 10 000 habitants (par défaut), pour la sélection par carte."""
    min_population_raw = request.args.get("min_population", "10000")
    try:
        min_population = int(min_population_raw)
    except ValueError:
        return jsonify({"error": "'min_population' doit être un entier."}), 400

    try:
        communes = list_communes_above_population(min_population)
    except InseeError as exc:
        return _audit_error_response(exc)

    return jsonify(
        [
            {
                "code_insee": c.get("code"),
                "nom": c.get("nom"),
                "code_postal": (c.get("codesPostaux") or [None])[0],
                "population": c.get("population"),
                "code_region": c.get("codeRegion"),
                "lon": (c.get("centre") or {}).get("coordinates", [None, None])[0],
                "lat": (c.get("centre") or {}).get("coordinates", [None, None])[1],
            }
            for c in communes
        ]
    )


def _order_param(req) -> str:
    order = (req.args.get("tri") or "asc").strip().lower()
    return "desc" if order == "desc" else "asc"


# Le classement est calculé en masse par scripts/compute_rankings.py (un autre
# processus) et publié dans son propre fichier : ici on ne fait que le lire, en
# lecture seule et le temps d'une requête (rankings.open_published). Tant que
# rien n'a été calculé, les listes sont simplement vides.


@app.get("/api/classement/regions")
def api_classement_regions():
    """Classement agrégé par région, du score moyen le plus bas au plus haut."""
    with rankings.open_published() as con:
        return jsonify(rankings.query_regions_summary(con) if con else [])


@app.get("/api/classement/departements")
def api_classement_departements():
    code_region = (request.args.get("code_region") or "").strip()
    if not code_region:
        return jsonify({"error": "Paramètre 'code_region' requis."}), 400
    with rankings.open_published() as con:
        return jsonify(rankings.query_departements_summary(con, code_region) if con else [])


@app.get("/api/classement/communes")
def api_classement_communes():
    code_departement = (request.args.get("code_departement") or "").strip()
    if not code_departement:
        return jsonify({"error": "Paramètre 'code_departement' requis."}), 400
    with rankings.open_published() as con:
        if con is None:
            return jsonify([])
        return jsonify(rankings.query_communes_in_departement(con, code_departement, order=_order_param(request)))


@app.get("/api/classement/national")
def api_classement_national():
    limit_raw = request.args.get("limit", "50")
    try:
        limit = max(1, min(500, int(limit_raw)))
    except ValueError:
        return jsonify({"error": "'limit' doit être un entier."}), 400
    with rankings.open_published() as con:
        if con is None:
            return jsonify([])
        return jsonify(rankings.query_national_ranking(con, order=_order_param(request), limit=limit))


@app.get("/api/classement/coverage")
def api_classement_coverage():
    """Transparence sur la couverture du calcul en masse (communes calculées vs en échec) :
    jamais caché, même logique que les avertissements de complétude DECP du rapport individuel."""
    with rankings.open_published() as con:
        if con is None:
            return jsonify({
                "communes_calculees": 0,
                "communes_en_echec": 0,
                "communes_ancienne_methode": 0,
                "communes_exclues": [],
                "plus_ancien_calcul": None,
            })
        return jsonify(rankings.get_ranking_coverage(con))


@app.get("/api/classement/commune/<code_insee>")
def api_classement_commune(code_insee: str):
    """Rapport déjà calculé en masse pour une commune — instantané, pas de recalcul.

    Pour une analyse rafraîchie ou une commune sous le seuil du classement,
    utiliser GET /api/audit (recherche individuelle), qui recalcule en direct.
    """
    with rankings.open_published() as con:
        audit = rankings.get_commune_ranking_audit(con, code_insee) if con else None
    if audit is None:
        return jsonify({"error": "Aucun classement calculé pour cette commune. Utilisez la recherche individuelle."}), 404
    return jsonify(audit)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="127.0.0.1", port=port, debug=bool(os.environ.get("FLASK_DEBUG")))
