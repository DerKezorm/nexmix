"""The catalogue as the browser gets it: compact, packed, built once per state of the catalogue of a server.

**The compact catalogue** (``GET /api/v1/catalog``) is a JSON object of lists, places instead of names:

* ``moods``, ``genres``, ``styles``: the names, sorted.
* ``artists``: ``[id, name, [moods], [styles]]``.
* ``albums``: ``[id, title, artist, year, cover, [genres], [styles], [moods], added]``; ``artist`` is a place in
  ``artists`` (-1: unknown), ``cover`` 1 when the server has one, ``added`` the server's time.
* ``tracks``: ``[id, title, album, own artist, seconds, listeners, plays, [moods], disc, number, song, original year]``;
  ``album`` a place in ``albums``, ``own artist`` empty where it is the album's, ``song`` the id of the version shown
  for the song (the track *is* that version when ``song`` equals its id), ``original year`` the earliest album year
  among the versions (0: none).

Each media server has its own: a playlist is searched in the catalogue of its source server. It is built when first
asked for after the catalogue changed (and right after each run), kept in memory with its packed form, and named by
its content (``etag``, which names the server too): an unchanged catalogue after a partial run keeps its name, and the
browser's copy stays good (``304``). A partial run that took in nothing leaves the view as it is: it is not even built
again (every quarter of an hour, for each server, that cost a second index in memory and seconds of work).

**The search index** (``track_search``, a full-text table cut in threes) holds the live tracks' folded texts with the
server of each; the server's search (``search_tracks``) takes from it the tracks worth looking at and then applies the
same rules as the browser (``search.py``).
"""

from __future__ import annotations

import ctypes
import gc
import gzip
import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, func, or_, select, text
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import SessionLocal
from ..models import (
    AlbumTag,
    ArtistTag,
    CatalogAlbum,
    CatalogArtist,
    CatalogTag,
    CatalogTrack,
    MediaServer,
    SyncRun,
    TrackTag,
)
from . import media, search

logger = logging.getLogger("nexmix.catalog")

FORMAT = 1


@dataclass(frozen=True)
class View:
    """One state of the catalogue of one server: what it was made from (server, generation, last run), the compact
    JSON (plain and packed), its name, the index."""

    stamp: tuple[int, int, str]
    body: bytes
    packed: bytes
    etag: str
    index: search.Index
    built_seconds: float
    tracks: int

    @property
    def server(self) -> int:
        return self.stamp[0]


_lock = threading.Lock()
#: The views, by server.
_views: dict[int, View] = {}


def forget() -> None:
    with _lock:
        _views.clear()


def _stamp(db: Session, server_id: int | None) -> tuple[int, int, str] | None:
    """The server (None: the first one connected), its live generation and what names the state of the catalogue in it,
    in one fixed state of the database (``catalog.hold``): every query of the session after it sees that state, whatever
    a run switches or writes meanwhile.

    The state is the last full run and the last partial run that took something in (``changed``, ``removed``); a partial
    run that found nothing new changes neither. Without runs (a catalogue written straight into the tables) the time of
    the last run of any kind stands for it."""
    from . import catalog

    catalog.hold(db)
    row = media.get(db, server_id) if server_id is not None else media.primary(db)
    if row is None or not row.active or not row.generation:
        return None
    synced, full = db.execute(select(MediaServer.synced_at, MediaServer.full_at)
                              .where(MediaServer.id == row.id)).one()
    runs = db.execute(select(func.count(SyncRun.id), func.max(SyncRun.id).filter(
        SyncRun.kind == "partial", or_(SyncRun.changed > 0, SyncRun.removed > 0)))
        .where(SyncRun.server_id == row.id, SyncRun.state == "done")).one()
    if not runs[0]:
        return row.id, int(row.generation), synced.isoformat() if synced else ""
    return row.id, int(row.generation), f"{full.isoformat() if full else ''}|{runs[1] or ''}"


def compact(db: Session, generation: int, server_id: int | None = None) -> dict[str, Any]:
    """The compact catalogue of one generation of a server (None: the first one connected; see the top of this
    file)."""
    if server_id is None:
        first = media.primary(db)
        server_id = first.id if first is not None else 0
    tags = {row.id: (row.kind, row.name) for row in db.execute(
        select(CatalogTag.id, CatalogTag.kind, CatalogTag.name).where(CatalogTag.server_id == server_id,
                                                                      CatalogTag.generation == generation))}
    names: dict[str, list[str]] = {"mood": [], "genre": [], "style": []}
    for kind, name in tags.values():
        if kind in names:
            names[kind].append(name)
    for values in names.values():
        values.sort()
    place = {kind: {name: number for number, name in enumerate(values)} for kind, values in names.items()}
    tag_place = {tag_id: (kind, place[kind][name]) for tag_id, (kind, name) in tags.items() if kind in place}

    def links(model: type[Any]) -> dict[int, dict[str, list[int]]]:
        found: dict[int, dict[str, list[int]]] = {}
        for item, tag in db.execute(select(model.item_id, model.tag_id).where(model.server_id == server_id,
                                                                               model.generation == generation)):
            known = tag_place.get(tag)
            if known is not None:
                found.setdefault(item, {}).setdefault(known[0], []).append(known[1])
        for kinds in found.values():
            for values in kinds.values():
                values.sort()
        return found

    artist_tags, album_tags, track_tags = links(ArtistTag), links(AlbumTag), links(TrackTag)
    artists = db.execute(select(CatalogArtist.id, CatalogArtist.title).where(
        CatalogArtist.server_id == server_id, CatalogArtist.generation == generation).order_by(CatalogArtist.id)).all()
    artist_place = {row.id: number for number, row in enumerate(artists)}
    albums = db.execute(select(CatalogAlbum.id, CatalogAlbum.artist_id, CatalogAlbum.title, CatalogAlbum.year,
                               CatalogAlbum.thumb, CatalogAlbum.added_at)
                        .where(CatalogAlbum.server_id == server_id, CatalogAlbum.generation == generation)
                        .order_by(CatalogAlbum.id)).all()
    album_place = {row.id: number for number, row in enumerate(albums)}
    tracks = db.execute(select(
        CatalogTrack.id, CatalogTrack.title, CatalogTrack.album_id, CatalogTrack.artist, CatalogTrack.duration,
        CatalogTrack.rating_count, CatalogTrack.view_count, CatalogTrack.disc, CatalogTrack.number,
        CatalogTrack.song_key, CatalogTrack.shown, CatalogTrack.original_year,
    ).where(CatalogTrack.server_id == server_id, CatalogTrack.generation == generation)
        .order_by(CatalogTrack.id)).all()
    shown: dict[str, int] = {}
    for row in tracks:
        if row.shown and row.song_key not in shown:
            shown[row.song_key] = row.id
    for row in tracks:
        shown.setdefault(row.song_key, row.id)
    return {
        "format": FORMAT,
        "generation": generation,
        "moods": names["mood"],
        "genres": names["genre"],
        "styles": names["style"],
        "artists": [[row.id, row.title, artist_tags.get(row.id, {}).get("mood", []),
                     artist_tags.get(row.id, {}).get("style", [])] for row in artists],
        "albums": [[row.id, row.title, artist_place.get(row.artist_id, -1), row.year or 0, 1 if row.thumb else 0,
                    album_tags.get(row.id, {}).get("genre", []), album_tags.get(row.id, {}).get("style", []),
                    album_tags.get(row.id, {}).get("mood", []), row.added_at or 0] for row in albums],
        "tracks": [[row.id, row.title, album_place.get(row.album_id, -1), row.artist or "",
                    round((row.duration or 0) / 1000), row.rating_count or 0, row.view_count or 0,
                    track_tags.get(row.id, {}).get("mood", []), row.disc or 0, row.number or 0,
                    shown[row.song_key], row.original_year or 0] for row in tracks],
    }


def current(db: Session | None = None, server_id: int | None = None) -> View | None:
    """The view of the live catalogue of a server (None: the first one connected), built now when the catalogue changed
    since; None before its first run. The generation is read once (``catalog.hold``), and everything else of it in the
    same read transaction."""
    if db is None:
        with SessionLocal() as own:
            return current(own, server_id)
    db.rollback()
    stamp = _stamp(db, server_id)
    view = _views.get(stamp[0]) if stamp is not None else None
    if stamp is None or (view is not None and view.stamp == stamp):
        db.rollback()
        return None if stamp is None else view
    with _lock:
        view = _views.get(stamp[0])
        if view is not None and view.stamp == stamp:
            db.rollback()
            return view
        started = time.monotonic()
        data = compact(db, stamp[1], stamp[0])
        db.rollback()
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        index = search.prepare(data)
        digest = hashlib.sha256(body).hexdigest()[:20]
        view = View(stamp=stamp, body=body, packed=gzip.compress(body, compresslevel=6, mtime=0),
                    etag=f'"c{stamp[0]}-{stamp[1]}-{digest}"', index=index,
                    built_seconds=round(time.monotonic() - started, 3), tracks=len(data["tracks"]))
        _views[stamp[0]] = view
        logger.info("Catalogue prepared server=%s tracks=%s bytes=%s packed=%s seconds=%s", stamp[0], view.tracks,
                    len(body), len(view.packed), view.built_seconds)
        return view


def warm(server_id: int | None = None) -> None:
    """Built ahead, after a run: the first browser to ask does not wait for it. Then what the run and the old view
    left behind goes back to the system (``give_back``)."""
    try:
        current(server_id=server_id)
    except Exception:
        logger.exception("Catalogue could not be prepared")
    give_back()


def give_back() -> bool:
    """Hands memory that is free again back to the system: after a whole run of a large library the C library keeps
    some 50 MB of it otherwise (measured with 50,000 tracks). glibc only; elsewhere nothing happens."""
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return False
    gc.collect()
    trim(0)
    return True


def search_mode(tracks: int) -> str:
    """Where the interface searches: in the browser, or past ``NEXMIX_SERVER_SEARCH_FROM`` tracks on the server."""
    return "server" if tracks > get_settings().server_search_from else "browser"


# --- The search index ------------------------------------------------------------------------------------------------


def _texts(connection: Connection, server_id: int, generation: int) -> list[tuple[int, str]]:
    values = {"s": server_id, "g": generation}
    album = {row[0]: (row[1], row[2]) for row in connection.execute(
        text("SELECT id, title, artist_id FROM albums WHERE server_id = :s AND generation = :g"), values)}
    artist = dict(connection.execute(text("SELECT id, title FROM artists WHERE server_id = :s AND generation = :g"),
                                     values).all())
    found = []
    for track_id, title, album_id, own in connection.execute(
            text("SELECT id, title, album_id, artist FROM tracks WHERE server_id = :s AND generation = :g"), values):
        album_title, artist_id = album.get(album_id, ("", 0))
        parts = (title, own, artist.get(artist_id, ""), album_title)
        found.append((int(track_id), search.fold(" ".join(part for part in parts if part))))
    return found


def reindex_connection(connection: Connection, server_id: int) -> int:
    """The search index of a server made anew from its live generation, on a connection inside its transaction."""
    generation = connection.execute(text("SELECT generation FROM media_servers WHERE id = :s AND active"),
                                    {"s": server_id}).scalar() or 0
    connection.execute(text("DELETE FROM track_search WHERE server_id = :s"), {"s": server_id})
    if not generation:
        return 0
    rows = _texts(connection, server_id, int(generation))
    for start in range(0, len(rows), 5000):
        connection.execute(text("INSERT INTO track_search (rowid, text, server_id) VALUES (:id, :text, :s)"),
                           [{"id": track_id, "text": folded, "s": server_id}
                            for track_id, folded in rows[start:start + 5000]])
    return len(rows)


def reindex(db: Session, server_id: int | None = None) -> int:
    """The search index of a server (None: of every server) made anew."""
    started = time.monotonic()
    chosen = [server_id] if server_id is not None else [row.id for row in media.every(db)]
    count = sum(reindex_connection(db.connection(), ident) for ident in chosen)
    db.commit()
    logger.info("Search index made tracks=%s seconds=%s", count, round(time.monotonic() - started, 2))
    return count


def indexed(db: Session, server_id: int) -> bool:
    """Whether the search index holds tracks of a server (it is empty for one until a run made it)."""
    return db.execute(text("SELECT 1 FROM track_search WHERE server_id = :s LIMIT 1"),
                      {"s": server_id}).first() is not None


def candidates(db: Session, view: View, query: str) -> list[int] | None:
    """The tracks (places in the index) whose text holds every word of three letters or more; None when the query has
    none (the search looks at every track then)."""
    long_words = [word for word in search.words(query) if len(word) >= 3]
    if not long_words:
        return None
    # The words are folded: letters and digits only, nothing that means anything to the full-text syntax.
    match = " AND ".join(f'"{word}"' for word in long_words)
    found = db.execute(text("SELECT rowid FROM track_search WHERE track_search MATCH :m AND server_id = :s"),
                       {"m": match, "s": view.server}).scalars()
    position = view.index.position
    return [position[track_id] for track_id in found if track_id in position]


def search_tracks(db: Session, view: View, query: str, filters: search.Filters, limit: int) -> dict[str, Any]:
    """The server's search: the index names the tracks that hold the long words, the rules do the rest."""
    return search.search_tracks(view.index, query, filters, limit, candidates(db, view, query))
