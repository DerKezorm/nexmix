"""A partial run that took in nothing leaves the search index and the browser's catalogue as they are: before, every
quarter of an hour wrote the index of every track anew and built the view again, for each server (two libraries of
64,000 tracks held some 700 MB that way, and wrote gigabytes a day). A run that took something in still renews both."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import SessionLocal
from app.services import catalog_view

from .fakeplex import FakePlex
from .test_catalog_sync import partial, synced  # noqa: F401  (the fixture)

Synced = FakePlex


@pytest.fixture
def reindexed(monkeypatch: pytest.MonkeyPatch) -> list[int | None]:
    calls: list[int | None] = []
    original = catalog_view.reindex

    def counted(db: object, server_id: int | None = None) -> int:
        calls.append(server_id)
        return original(db, server_id)  # type: ignore[arg-type]

    monkeypatch.setattr(catalog_view, "reindex", counted)
    return calls


def _found(title: str) -> list[int]:
    view = catalog_view.current()
    assert view is not None
    with SessionLocal() as db:
        return [track["id"] for track in catalog_view.search_tracks(db, view, title, catalog_view.search.Filters(),
                                                                    10)["tracks"]]


def test_a_partial_run_that_took_in_nothing_keeps_index_and_view(client: TestClient, synced: Synced,  # noqa: F811
                                                                 reindexed: list[int | None]) -> None:
    view = catalog_view.current()
    assert view is not None
    partial()
    partial()
    assert reindexed == []
    # The very same view: not built again, not even with the same content.
    assert catalog_view.current() is view
    assert _found("Fever Glass") == [3017]


def test_a_partial_run_that_took_something_in_renews_both(client: TestClient, synced: Synced,  # noqa: F811
                                                          reindexed: list[int | None]) -> None:
    view = catalog_view.current()
    assert view is not None
    synced.touch(3017, title="Quillmoor Glow")
    partial()
    assert reindexed == [1]
    renewed = catalog_view.current()
    assert renewed is not view and renewed is not None and renewed.etag != view.etag
    assert _found("Quillmoor") == [3017]


def test_an_empty_index_is_made_even_when_the_run_took_in_nothing(client: TestClient, synced: Synced,  # noqa: F811
                                                                  reindexed: list[int | None]) -> None:
    """After an update that brings the index, it is empty until a run makes it: a quiet library must not wait for the
    night."""
    with SessionLocal() as db:
        db.execute(text("DELETE FROM track_search"))
        db.commit()
        assert not catalog_view.indexed(db, 1)
    partial()
    assert reindexed == [1]
    with SessionLocal() as db:
        assert catalog_view.indexed(db, 1)
