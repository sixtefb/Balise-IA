from __future__ import annotations

import json

import pytest

from balise.ingestion import _opendatasoft as ods


class FakeResponse:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise ods.requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload

    def iter_lines(self, chunk_size=None):
        return iter([json.dumps(row).encode() for row in self._payload])

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _fake_source(monkeypatch, rows, exports=None):
    """Portail simulé : `/records` rend 100 lignes au plus, `/exports/jsonl` rend tout (ou `exports`)."""
    calls = []
    exports = list(exports) if exports is not None else None

    def fake_get(url, params=None, timeout=None, stream=False):
        calls.append((url.rsplit("/some-dataset/", 1)[1], params))
        if url.endswith("/records"):
            return FakeResponse({"total_count": len(rows), "results": rows[: params["limit"]]})
        return FakeResponse(exports.pop(0) if exports is not None else rows)

    monkeypatch.setattr(ods.requests, "get", fake_get)
    return calls


def test_fetch_records_single_page(monkeypatch):
    calls = _fake_source(monkeypatch, [{"a": 1}, {"a": 2}])

    records = ods.fetch_records("https://example.org", "some-dataset", where='insee="27681"')

    assert records == [{"a": 1}, {"a": 2}]
    assert calls == [("records", {"where": 'insee="27681"', "limit": 100})]


def test_fetch_records_exports_everything_beyond_one_page(monkeypatch):
    rows = [{"a": i} for i in range(12_000)]
    calls = _fake_source(monkeypatch, rows)

    records = ods.fetch_records("https://example.org", "some-dataset", where="x", select="a")

    assert records == rows
    assert calls[1:] == [("exports/jsonl", {"where": "x", "select": "a"})]


def test_fetch_records_hands_rows_over_one_by_one(monkeypatch):
    _fake_source(monkeypatch, [{"a": i} for i in range(150)])

    total = ods.fetch_records("https://example.org", "some-dataset", consume=lambda rows: sum(r["a"] for r in rows))

    assert total == sum(range(150))


def test_fetch_records_retries_an_incomplete_export(monkeypatch):
    rows = [{"a": i} for i in range(150)]
    calls = _fake_source(monkeypatch, rows, exports=[rows[:90], rows])

    records = ods.fetch_records("https://example.org", "some-dataset", retry_backoff_seconds=0)

    assert records == rows
    assert len(calls) == 3


def test_fetch_records_never_returns_an_incomplete_export(monkeypatch):
    rows = [{"a": i} for i in range(150)]
    _fake_source(monkeypatch, rows, exports=[rows[:90]] * 2)

    with pytest.raises(ods.OpenDataSoftError):
        ods.fetch_records("https://example.org", "some-dataset", max_retries=2, retry_backoff_seconds=0)


def test_fetch_records_retries_then_raises(monkeypatch):
    attempts = []

    def fake_get(url, params=None, timeout=None, stream=False):
        attempts.append(1)
        raise ods.requests.ConnectionError("boom")

    monkeypatch.setattr(ods.requests, "get", fake_get)

    with pytest.raises(ods.OpenDataSoftError):
        ods.fetch_records(
            "https://example.org", "some-dataset", max_retries=2, retry_backoff_seconds=0
        )

    assert len(attempts) == 2
