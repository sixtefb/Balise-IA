from __future__ import annotations

import pytest

import server
from balise import pipeline
from balise.ingestion import decp, insee_demographie, ofgl
from balise.models import CommuneIdentity


@pytest.fixture
def client():
    return server.app.test_client()


@pytest.fixture
def commune(monkeypatch):
    identity = CommuneIdentity(**{f: None for f in CommuneIdentity.__dataclass_fields__})
    object.__setattr__(identity, "code_insee", "27681")
    object.__setattr__(identity, "nom", "Vernon")
    monkeypatch.setattr(pipeline, "resolve_commune", lambda *a, **k: identity)
    monkeypatch.setattr(insee_demographie, "get_age_breakdown", lambda *a, **k: None)


@pytest.mark.parametrize("route", ["/api/audit", "/api/audit/pdf", "/api/audit/history"])
def test_ofgl_outage_gives_a_readable_message(client, commune, monkeypatch, route):
    def down(*args, **kwargs):
        raise ofgl.OfglError("https://data.ofgl.fr/... 503")

    monkeypatch.setattr(ofgl, "latest_exercice", down)

    response = client.get(route, query_string={"commune": "Vernon", "code_postal": "27200"})

    assert response.status_code == 503
    assert "OFGL" in response.json["error"]
    assert "http" not in response.json["error"]


def test_unexpected_error_is_still_json_for_the_api(client, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("détail interne")

    monkeypatch.setattr(server, "run_audit", broken)

    response = client.get("/api/audit", query_string={"commune": "Vernon", "code_postal": "27200"})

    assert response.status_code == 500
    assert "détail interne" not in response.json["error"]


def test_unknown_routes(client):
    assert client.get("/api/inconnu").json["error"]
    assert client.get("/inconnu.html").status_code == 404


def test_decp_outage_is_not_presented_as_an_absence_of_markets(monkeypatch, settings_with_tmp_cache):
    def down(*args, **kwargs):
        raise decp.DecpError("panne")

    monkeypatch.setattr(decp, "get_markets_for_commune", down)

    assert pipeline._markets_or_none("212706816", settings_with_tmp_cache) is None
    assert "n'a pas répondu" in pipeline.decp_coverage_note(0, indisponible=True)
    assert "Aucun marché" in pipeline.decp_coverage_note(0)


def test_year_without_accounts_is_not_a_server_failure(client, commune, monkeypatch):
    monkeypatch.setattr(ofgl, "get_financial_data", lambda *a, **k: None)

    response = client.get(
        "/api/audit", query_string={"commune": "Vernon", "code_postal": "27200", "exercice": "1999"}
    )

    assert response.status_code == 422
    assert "1999" in response.json["error"]


@pytest.mark.parametrize("error, status", [
    (server.CommuneNotFoundError("x"), 404),
    (server.CommuneAmbiguousError("x", candidates=[]), 409),
    (server.InseeError("x"), 503),
])
def test_commune_lookup_errors(client, monkeypatch, error, status):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(server, "run_audit", fail)

    response = client.get("/api/audit", query_string={"commune": "Vernon", "code_postal": "27200"})

    assert (response.status_code, response.json) == (status, {"error": "x"})
