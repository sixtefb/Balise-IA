from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from balise.storage import db


class SourceError(Exception):
    pass


def _age_entry(settings, key, days):
    db.get_connection(settings).execute(
        "UPDATE api_query_cache SET fetched_at = ? WHERE cache_key = ?",
        [datetime.now(timezone.utc) - timedelta(days=days), key],
    )


def test_cached_query_asks_the_source_once_for_simultaneous_requests(settings_with_tmp_cache):
    calls = []

    def fetch():
        calls.append(1)
        time.sleep(0.05)
        return [{"a": 1}]

    results = []
    threads = [
        threading.Thread(target=lambda: results.append(db.cached_query("k", fetch, settings_with_tmp_cache)))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == [[{"a": 1}]] * 8
    assert len(calls) == 1
    assert db._key_locks == {}


def test_parallel_writes_do_not_conflict(settings_with_tmp_cache):
    errors = []

    def write(i):
        try:
            for n in range(10):
                db.write_query_cache(db.get_connection(settings_with_tmp_cache), f"k{n}", [{"i": i}])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []


def test_cached_query_serves_the_expired_copy_when_the_source_is_down(settings_with_tmp_cache):
    settings = settings_with_tmp_cache
    db.cached_query("k", lambda: [{"a": 1}], settings)
    _age_entry(settings, "k", settings.cache_ttl_days + 1)
    old_date = db.read_query_cache_timestamp(db.get_connection(settings), "k")

    def down():
        raise SourceError

    assert db.cached_query("k", down, settings, source_errors=(SourceError,)) == [{"a": 1}]
    # La date affichée reste celle des données servies.
    assert db.read_query_cache_timestamp(db.get_connection(settings), "k") == old_date


def test_cached_query_refreshes_an_expired_copy(settings_with_tmp_cache):
    settings = settings_with_tmp_cache
    db.cached_query("k", lambda: [{"a": 1}], settings)
    _age_entry(settings, "k", settings.cache_ttl_days + 1)

    assert db.cached_query("k", lambda: [{"a": 2}], settings) == [{"a": 2}]


def test_cached_query_raises_when_there_is_nothing_to_serve(settings_with_tmp_cache):
    def down():
        raise SourceError

    with pytest.raises(SourceError):
        db.cached_query("k", down, settings_with_tmp_cache, source_errors=(SourceError,))


def test_purge_query_cache_only_removes_the_given_prefixes(settings_with_tmp_cache):
    con = db.get_connection(settings_with_tmp_cache)
    for key in ("ofgl:ofgl-base:x", "ofgl:v2:ofgl-base:x"):
        db.write_query_cache(con, key, [])

    db.purge_query_cache(("ofgl:ofgl-",), settings_with_tmp_cache)

    assert con.execute("SELECT cache_key FROM api_query_cache").fetchall() == [("ofgl:v2:ofgl-base:x",)]
