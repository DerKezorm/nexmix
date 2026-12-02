"""The search index of a large library stays small: the weights of the moods as plain arrays, the weights of tracks
alike as one dict, and only the last ``MOOD_CACHE`` mood filters kept. Built as lists of tuples and a dict per track, a
library of 64,000 tracks took some 230 MB per server, and every mood ever filtered for stayed (up to 400)."""

from __future__ import annotations

from array import array
from typing import Any

import pytest

from app.services import search


def _catalog(albums: int = 30, per_album: int = 12) -> dict[str, Any]:
    moods = [f"Mood {number:02d}" for number in range(60)]
    artists = [[1 + number, f"Artist {number}", [number % 60, (number + 7) % 60], []] for number in range(6)]
    album_rows = [[100 + number, f"Album {number}", number % 6, 1970 + number, 1, [0], [], [(number * 3) % 60], 0]
                  for number in range(albums)]
    tracks = []
    for album in range(albums):
        for place in range(per_album):
            track_id = 1000 + album * per_album + place
            # Every fourth track has moods of its own.
            own = [(album + place) % 60] if place % 4 == 0 else []
            tracks.append([track_id, f"Song {album} {place}", album, "", 200, place * 10, 0, own, 1, place + 1,
                           track_id, 0])
    return {"format": 1, "generation": 1, "moods": moods, "genres": ["Pop"], "styles": [], "artists": artists,
            "albums": album_rows, "tracks": tracks}


def _weights_by_hand(catalog: dict[str, Any], position: int) -> dict[int, float]:
    """The rule as the browser has it: the track's own moods 1, the album's 0.7, the artist's 0.4."""
    track = catalog["tracks"][position]
    album = catalog["albums"][track[2]]
    artist = catalog["artists"][album[2]]
    found: dict[int, float] = {}
    for mood in artist[2]:
        found[mood] = search.ARTIST_WEIGHT
    for mood in album[7]:
        found[mood] = search.ALBUM_WEIGHT
    for mood in track[7]:
        found[mood] = search.TRACK_WEIGHT
    return found


def test_the_moods_are_kept_as_plain_arrays_with_the_same_weights() -> None:
    catalog = _catalog()
    ix = search.prepare(catalog)
    assert all(type(places) is array for places in ix.by_mood.values())
    assert all(type(levels) is bytearray for levels in ix.by_mood_level.values())
    for position in range(ix.size):
        assert ix.mood_weights[position] == _weights_by_hand(catalog, position)
    for mood, places in ix.by_mood.items():
        weights = [search.LEVELS[level] for level in ix.by_mood_level[mood]]
        assert list(zip(places, weights, strict=True)) == [(position, ix.mood_weights[position][mood])
                                              for position in range(ix.size) if mood in ix.mood_weights[position]]


def test_tracks_alike_share_one_dict_of_weights() -> None:
    ix = search.prepare(_catalog())
    # Album 0: places 1, 2, 3 have no moods of their own, place 0 has.
    assert ix.mood_weights[1] is ix.mood_weights[2] is ix.mood_weights[3]
    assert ix.mood_weights[0] is not ix.mood_weights[1]
    # 30 albums: one dict for the tracks without moods of their own, one per track with some (3 per album).
    assert len({id(weights) for weights in ix.mood_weights}) == 30 * 4


def test_only_the_last_mood_filters_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search, "MOOD_CACHE", 5)
    ix = search.prepare(_catalog())
    first = search.search_tracks(ix, "", search.Filters(mood="Mood 03"), 20)
    kept = ix.mood_cache["Mood 03"]
    for number in range(10, 30):
        search.search_tracks(ix, "", search.Filters(mood=f"Mood {number}"), 20)
        # The one used again and again stays.
        search.search_tracks(ix, "", search.Filters(mood="Mood 03"), 20)
        assert len(ix.mood_cache) <= 5
    # Never dropped and made again: the very same weights all along.
    assert ix.mood_cache["Mood 03"] is kept and "Mood 10" not in ix.mood_cache
    assert list(ix.mood_cache)[-1] == "Mood 03"
    # Made again after it went, it finds the same.
    ix.mood_cache.clear()
    assert search.search_tracks(ix, "", search.Filters(mood="Mood 03"), 20) == first


def test_the_cache_holds_up_to_its_limit_by_default() -> None:
    ix = search.prepare(_catalog())
    for number in range(60):
        search.search_tracks(ix, "", search.Filters(mood=f"Mood {number:02d}"), 5)
    assert len(ix.mood_cache) == search.MOOD_CACHE < 60
