#!/usr/bin/env python3
"""Crawl AniList comics (manga / manhwa / manhua) metadata and emit packed shards.

Scope: type=MANGA, format_in=[MANGA] only. Manga vs manhwa vs manhua is
countryOfOrigin only (JP / KR / CN / TW). Metadata only -- no chapters/pages.

Modes:
  seed   Fetch the shelf/list queries (top 500 each, genre top 200) and emit
         cards/details/search/mappings for the union of fetched titles.
         Fast bootstrap; NOT the full catalogue (stats.complete=false).
  full   Walk the whole catalogue in id windows (id_greater/id_lesser,
         10,000 ids per window, sort ID) and emit packed shards. Resumable
         via --cache-dir: finished windows are skipped on re-run.
  daily  Incremental refresh: recently-updated walk (capped at 5,000),
         hot top-5,000 by popularity, plus the shelf lists. Merged into
         the existing cache when one is present; with no cache it behaves
         like seed and says so.

Adult entries are kept in cards/details with their isAdult flag and are
excluded from every list file (list queries ask AniList for isAdult:false,
and emit drops adult ids again as a belt-and-braces check).

AniList facts this code is built around:
  * POST https://graphql.anilist.co, no API key for public data.
  * Rate limit currently degraded to 30 req/min -> we pace at --rate
    (default 25/min) and honour Retry-After on 429 (capped at 120s).
  * perPage max 50; page * perPage must stay <= 5,000, hence id windows.

Stdlib only (urllib). Run with --dry-run to print the GraphQL queries
without touching the network.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ANILIST_URL = "https://graphql.anilist.co"
SCHEMA_VERSION = 1
PER_PAGE_MAX = 50
PAGE_DEPTH_CAP = 5000  # page * perPage must not exceed this
ID_WINDOW = 10000

# The 18 AniList genres (same vocabulary the app hardcodes).
GENRES = [
    "Action", "Adventure", "Comedy", "Drama", "Ecchi", "Fantasy",
    "Horror", "Mahou Shoujo", "Mecha", "Music", "Mystery",
    "Psychological", "Romance", "Sci-Fi", "Slice of Life", "Sports",
    "Supernatural", "Thriller",
]

COUNTRIES = ["JP", "KR", "CN", "TW"]

# Shelf lists: name -> AniList sort. Top 500 each.
SHELF_LISTS = [
    ("trending", "TRENDING_DESC"),
    ("popular", "POPULARITY_DESC"),
    ("top-rated", "SCORE_DESC"),
    ("favourites", "FAVOURITES_DESC"),
    ("newest", "START_DATE_DESC"),
    ("updated", "UPDATED_AT_DESC"),
]
LIST_TOP = 500        # shelf + country lists
GENRE_TOP = 200       # per-genre lists
DAILY_UPDATED_CAP = 5000
DAILY_HOT_TOP = 5000

# --------------------------------------------------------------------------
# GraphQL field sets (MEDIA_FIELDS from the app + cheap additive upgrades)
# --------------------------------------------------------------------------

_CARD_LITE_LINES = [
    "id",
    "type",
    "format",
    "status",
    "title { romaji english }",
    "coverImage { large }",
]
CARD_LITE_FIELDS = "\n".join("          " + line for line in _CARD_LITE_LINES)

MEDIA_FIELDS = ("""
    id
    idMal
    title { romaji english native }
    synonyms
    description(asHtml: false)
    coverImage { extraLarge large color }
    bannerImage
    averageScore
    meanScore
    popularity
    favourites
    trending
    chapters
    volumes
    status
    format
    countryOfOrigin
    startDate { year month day }
    endDate { year month day }
    genres
    tags { name rank }
    staff(perPage: 10) { edges { role node { name { full } } } }
    siteUrl
    isAdult
    updatedAt
    source
    isLicensed
    externalLinks { url site }
    relations {
      edges {
        relationType
        node {
""" + CARD_LITE_FIELDS + """
        }
      }
    }
    recommendations(perPage: 12, sort: RATING_DESC) {
      nodes {
        rating
        mediaRecommendation {
""" + CARD_LITE_FIELDS + """
        }
      }
    }
""").strip("\n")

# Fields present in detail records but stripped from card records.
DETAIL_ONLY_FIELDS = (
    "description", "staff", "relations", "recommendations", "externalLinks",
)


def build_page_query(sort, country=None, genre=None, id_greater=None,
                     id_lesser=None, is_adult=None):
    """Build a Page query containing only the filters actually supplied.

    (Passing null for an AniList filter argument is not reliably the same
    as omitting it, so absent filters are left out of the query text.)
    Returns (query, variables_template) where the template still needs
    page/perPage filled in.
    """
    var_defs = ["$page: Int", "$perPage: Int", "$sort: [MediaSort]"]
    args = ["type: MANGA", "format_in: [MANGA]", "sort: $sort"]
    variables = {"sort": [sort]}
    if country is not None:
        var_defs.append("$country: CountryCode")
        args.append("countryOfOrigin: $country")
        variables["country"] = country
    if genre is not None:
        var_defs.append("$genreIn: [String]")
        args.append("genre_in: $genreIn")
        variables["genreIn"] = [genre]
    if id_greater is not None:
        var_defs.append("$idGreater: Int")
        args.append("id_greater: $idGreater")
        variables["idGreater"] = id_greater
    if id_lesser is not None:
        var_defs.append("$idLesser: Int")
        args.append("id_lesser: $idLesser")
        variables["idLesser"] = id_lesser
    if is_adult is not None:
        var_defs.append("$isAdult: Boolean")
        args.append("isAdult: $isAdult")
        variables["isAdult"] = is_adult
    query = (
        "query (" + ", ".join(var_defs) + ") {\n"
        "  Page(page: $page, perPage: $perPage) {\n"
        "    pageInfo { hasNextPage }\n"
        "    media(" + ", ".join(args) + ") {\n"
        + textwrap.indent(textwrap.dedent(MEDIA_FIELDS), "      ")
        + "\n    }\n  }\n}"
    )
    return query, variables


def genre_slug(genre):
    return genre.lower().replace(" ", "-")


def list_specs():
    """All shelf lists: (list_name, query_kwargs, top_n)."""
    specs = [(name, {"sort": sort}, LIST_TOP) for name, sort in SHELF_LISTS]
    for country in COUNTRIES:
        specs.append((
            f"country-{country.lower()}",
            {"sort": "POPULARITY_DESC", "country": country},
            LIST_TOP,
        ))
    for genre in GENRES:
        specs.append((
            f"genre-{genre_slug(genre)}",
            {"sort": "POPULARITY_DESC", "genre": genre},
            GENRE_TOP,
        ))
    return specs


# --------------------------------------------------------------------------
# AniList client: pacing + retries
# --------------------------------------------------------------------------

class AniListError(RuntimeError):
    pass


class AniListClient:
    def __init__(self, rate_per_min=25, timeout=60, max_retries=5):
        if rate_per_min <= 0:
            raise ValueError("--rate must be positive")
        self.min_interval = 60.0 / rate_per_min
        self.timeout = timeout
        self.max_retries = max_retries
        self._last_request_at = 0.0
        self.requests_made = 0

    def _pace(self):
        wait = self.min_interval - (time.monotonic() - self._last_request_at)
        if wait > 0:
            time.sleep(wait)

    def post(self, query, variables):
        """One GraphQL request with pacing, 429 handling and retries."""
        body = json.dumps({"query": query, "variables": variables}).encode()
        attempt = 0
        while True:
            attempt += 1
            self._pace()
            self._last_request_at = time.monotonic()
            self.requests_made += 1
            request = urllib.request.Request(
                ANILIST_URL,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "anilili-index-crawler/1.0 (+metadata index)",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt <= self.max_retries:
                    wait = self._retry_after_seconds(exc)
                    print(f"  429 rate-limited; waiting {wait:.0f}s "
                          f"(attempt {attempt}/{self.max_retries})", flush=True)
                    time.sleep(wait)
                    continue
                if exc.code >= 500 and attempt <= self.max_retries:
                    wait = min(60, 2 ** attempt)
                    print(f"  HTTP {exc.code}; retrying in {wait}s "
                          f"(attempt {attempt}/{self.max_retries})", flush=True)
                    time.sleep(wait)
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                raise AniListError(f"AniList HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt <= self.max_retries:
                    wait = min(60, 2 ** attempt)
                    print(f"  network error ({exc}); retrying in {wait}s "
                          f"(attempt {attempt}/{self.max_retries})", flush=True)
                    time.sleep(wait)
                    continue
                raise AniListError(f"AniList unreachable: {exc}") from exc
            errors = payload.get("errors")
            if errors and not payload.get("data"):
                messages = "; ".join(
                    str(e.get("message", e)) for e in errors)
                raise AniListError(f"AniList GraphQL error: {messages}")
            return payload["data"]

    @staticmethod
    def _retry_after_seconds(exc):
        raw = exc.headers.get("Retry-After") if exc.headers else None
        try:
            wait = float(raw)
        except (TypeError, ValueError):
            wait = 60.0
        return max(1.0, min(wait, 120.0))  # respect it, capped at 120s

    def fetch_page(self, query, variables, page, per_page):
        variables = dict(variables, page=page, perPage=per_page)
        data = self.post(query, variables)
        page_data = data["Page"]
        media = page_data.get("media") or []
        has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
        return media, has_next

    def fetch_top(self, query_kwargs, top_n, per_page=PER_PAGE_MAX,
                  max_pages=None, stop_when=None):
        """Fetch up to top_n records in rank order.

        stop_when(record) -> True ends the walk early (record excluded);
        used by the daily updatedAt walk. Returns list of media dicts.
        """
        query, variables = build_page_query(**query_kwargs)
        results = []
        page = 1
        while len(results) < top_n:
            if page * per_page > PAGE_DEPTH_CAP:
                break
            if max_pages is not None and page > max_pages:
                break
            media, has_next = self.fetch_page(query, variables, page, per_page)
            if not media:
                break
            stopped = False
            for record in media:
                if stop_when is not None and stop_when(record):
                    stopped = True
                    break
                results.append(record)
                if len(results) >= top_n:
                    break
            if stopped or not has_next:
                break
            page += 1
        return results


# --------------------------------------------------------------------------
# Record shaping
# --------------------------------------------------------------------------

def card_record(record):
    """Card = full record minus detail-only fields (synonyms kept)."""
    return {k: v for k, v in record.items() if k not in DETAIL_ONLY_FIELDS}


def search_record(record):
    title = record.get("title") or {}

    def lower(value):
        return value.lower() if isinstance(value, str) and value else None

    synonyms = [s.lower() for s in (record.get("synonyms") or [])
                if isinstance(s, str) and s]
    return {
        "id": record["id"],
        "romaji": lower(title.get("romaji")),
        "english": lower(title.get("english")),
        "native": lower(title.get("native")),
        "synonyms": synonyms,
    }


def shard_of(anilist_id):
    return anilist_id // 1000


# --------------------------------------------------------------------------
# Cache (resumable state): records packed by shard + a small state file
# --------------------------------------------------------------------------

class Cache:
    """JSON cache in --cache-dir.

    records/{shard}.json  detail records keyed by str(id), shard=id//1000
    state.json            completed id windows, list orders, completeness
    Only dirty shards are rewritten, so saving after every window of a
    full crawl stays cheap.
    """

    def __init__(self, cache_dir):
        self.dir = Path(cache_dir)
        self.records = {}          # id -> detail record
        self.lists = {}            # list name -> [ids in rank order]
        self.completed_windows = set()  # window start ids (full mode)
        self.complete = False      # catalogue known-complete?
        self.last_updated = None   # ISO string of last successful crawl
        self._dirty_shards = set()
        self.existed = (self.dir / "state.json").exists()

    def load(self):
        records_dir = self.dir / "records"
        if records_dir.is_dir():
            for path in sorted(records_dir.glob("*.json")):
                with open(path, encoding="utf-8") as fh:
                    for key, record in json.load(fh).items():
                        self.records[int(key)] = record
        state_path = self.dir / "state.json"
        if state_path.exists():
            with open(state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            self.lists = {k: list(v) for k, v in
                          (state.get("lists") or {}).items()}
            self.completed_windows = set(state.get("completed_windows") or [])
            self.complete = bool(state.get("complete"))
            self.last_updated = state.get("last_updated")
        return self

    def upsert(self, records):
        for record in records:
            rid = record.get("id")
            if not isinstance(rid, int):
                continue
            if self.records.get(rid) != record:
                self.records[rid] = record
                self._dirty_shards.add(shard_of(rid))

    def save(self):
        records_dir = self.dir / "records"
        records_dir.mkdir(parents=True, exist_ok=True)
        by_shard = defaultdict(dict)
        for rid, record in self.records.items():
            if shard_of(rid) in self._dirty_shards:
                by_shard[shard_of(rid)][str(rid)] = record
        for shard, shard_records in by_shard.items():
            _write_json(records_dir / f"{shard}.json", shard_records)
        self._dirty_shards.clear()
        _write_json(self.dir / "state.json", {
            "completed_windows": sorted(self.completed_windows),
            "lists": self.lists,
            "complete": self.complete,
            "last_updated": self.last_updated,
            "records": len(self.records),
        })


def _write_json(path, data):
    """Compact JSON, sorted keys, atomic via tmp file + rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"),
                  sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Emit: records + list orders -> the dataset tree
# --------------------------------------------------------------------------

def emit(records, lists, out_dir, mode, complete, note=None):
    """Write the full comics dataset tree under out_dir. Returns stats."""
    out = Path(out_dir)
    for sub in ("cards", "details", "lists", "search",
                os.path.join("mappings", "mal")):
        (out / sub).mkdir(parents=True, exist_ok=True)

    cards_by_shard = defaultdict(dict)
    details_by_shard = defaultdict(dict)
    search_by_shard = defaultdict(dict)
    mal_by_shard = defaultdict(dict)
    genre_counts = Counter()
    tag_counts = Counter()
    year_counts = Counter()
    country_counts = Counter()
    status_counts = Counter()
    adult_count = 0

    for rid in sorted(records):
        record = records[rid]
        shard = shard_of(rid)
        details_by_shard[shard][str(rid)] = record
        cards_by_shard[shard][str(rid)] = card_record(record)
        search_by_shard[shard][str(rid)] = search_record(record)
        mal_id = record.get("idMal")
        if isinstance(mal_id, int):
            mal_by_shard[mal_id // 1000].setdefault(str(mal_id), rid)
        for genre in record.get("genres") or []:
            genre_counts[genre] += 1
        for tag in record.get("tags") or []:
            if isinstance(tag, dict) and tag.get("name"):
                tag_counts[tag["name"]] += 1
        year = (record.get("startDate") or {}).get("year")
        if isinstance(year, int):
            year_counts[year] += 1
        if record.get("countryOfOrigin"):
            country_counts[record["countryOfOrigin"]] += 1
        if record.get("status"):
            status_counts[record["status"]] += 1
        if record.get("isAdult"):
            adult_count += 1

    for shard, shard_records in cards_by_shard.items():
        _write_json(out / "cards" / f"{shard}.json", shard_records)
    for shard, shard_records in details_by_shard.items():
        _write_json(out / "details" / f"{shard}.json", shard_records)
    for shard, shard_records in search_by_shard.items():
        _write_json(out / "search" / f"{shard}.json", shard_records)
    for shard, mapping in mal_by_shard.items():
        _write_json(out / "mappings" / "mal" / f"{shard}.json", mapping)

    # Lists: card records in rank order; adult titles never appear here.
    list_counts = {}
    for name, ids in sorted(lists.items()):
        cards = []
        seen = set()
        for rid in ids:
            record = records.get(rid)
            if record is None or rid in seen or record.get("isAdult"):
                continue
            seen.add(rid)
            cards.append(card_record(record))
        _write_json(out / "lists" / f"{name}.json", cards)
        list_counts[name] = len(cards)

    _write_json(out / "genres.json", [
        {"name": genre, "count": genre_counts.get(genre, 0)}
        for genre in GENRES
    ] + [
        {"name": genre, "count": count}
        for genre, count in sorted(genre_counts.items())
        if genre not in GENRES
    ])
    _write_json(out / "tags.json", [
        {"name": name, "count": count}
        for name, count in sorted(tag_counts.items(),
                                  key=lambda kv: (-kv[1], kv[0]))
    ])
    _write_json(out / "years.json", [
        {"year": year, "count": year_counts[year]}
        for year in sorted(year_counts)
    ])

    stats = {
        "schema": SCHEMA_VERSION,
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "complete": bool(complete),
        "counts": {
            "total": len(records),
            "adult": adult_count,
            "by_country": dict(sorted(country_counts.items())),
            "by_status": dict(sorted(status_counts.items())),
            "cards_shards": len(cards_by_shard),
            "details_shards": len(details_by_shard),
            "search_shards": len(search_by_shard),
            "mal_mappings": sum(len(m) for m in mal_by_shard.values()),
            "lists": list_counts,
        },
    }
    if note:
        stats["note"] = note
    _write_json(out / "stats.json", stats)
    return stats


# --------------------------------------------------------------------------
# Crawl modes
# --------------------------------------------------------------------------

def crawl_lists(client, cache, per_page, max_pages=None):
    """Fetch every shelf list (isAdult:false) into cache + list orders."""
    for name, kwargs, top_n in list_specs():
        records = client.fetch_top(
            dict(kwargs, is_adult=False), top_n,
            per_page=per_page, max_pages=max_pages)
        cache.upsert(records)
        cache.lists[name] = [r["id"] for r in records]
        print(f"  list {name}: {len(records)} titles", flush=True)
        cache.save()


def derive_lists_from_catalogue(cache):
    """Full mode: rank lists locally from the complete catalogue instead
    of spending ~170 extra requests re-asking AniList for sorts we can
    compute. Adult titles are excluded, same as fetched lists."""
    records = [r for r in cache.records.values() if not r.get("isAdult")]

    def num(record, field):
        value = record.get(field)
        return value if isinstance(value, (int, float)) else -1

    def start_key(record):
        date = record.get("startDate") or {}
        return (date.get("year") or 0, date.get("month") or 0,
                date.get("day") or 0)

    def top(pool, key, n):
        ranked = sorted(pool, key=lambda r: (key(r), num(r, "popularity")),
                        reverse=True)
        return [r["id"] for r in ranked[:n]]

    cache.lists["trending"] = top(records, lambda r: num(r, "trending"),
                                  LIST_TOP)
    cache.lists["popular"] = top(records, lambda r: num(r, "popularity"),
                                 LIST_TOP)
    cache.lists["top-rated"] = top(records, lambda r: num(r, "averageScore"),
                                   LIST_TOP)
    cache.lists["favourites"] = top(records, lambda r: num(r, "favourites"),
                                    LIST_TOP)
    cache.lists["newest"] = top(records, start_key, LIST_TOP)
    cache.lists["updated"] = top(records, lambda r: num(r, "updatedAt"),
                                 LIST_TOP)
    for country in COUNTRIES:
        pool = [r for r in records if r.get("countryOfOrigin") == country]
        cache.lists[f"country-{country.lower()}"] = top(
            pool, lambda r: num(r, "popularity"), LIST_TOP)
    for genre in GENRES:
        pool = [r for r in records if genre in (r.get("genres") or [])]
        cache.lists[f"genre-{genre_slug(genre)}"] = top(
            pool, lambda r: num(r, "popularity"), GENRE_TOP)


def crawl_seed(client, cache, per_page, max_pages=None):
    print("seed: fetching shelf lists; their union seeds the index")
    crawl_lists(client, cache, per_page, max_pages)
    cache.complete = False


def crawl_full(client, cache, per_page, max_id=None, force=False,
               max_pages=None):
    if max_id is None:
        probe = client.fetch_top({"sort": "ID_DESC"}, 1, per_page=1)
        if not probe:
            raise AniListError("max-id probe returned no titles")
        max_id = probe[0]["id"]
        print(f"full: highest AniList manga id is {max_id}")
    windows = list(range(0, max_id + 1, ID_WINDOW))
    for start in windows:
        if start in cache.completed_windows and not force:
            print(f"  window {start}-{start + ID_WINDOW}: cached, skipping")
            continue
        count = _crawl_window(client, cache, start, start + ID_WINDOW,
                              per_page, max_pages)
        cache.completed_windows.add(start)
        cache.save()
        print(f"  window {start}-{start + ID_WINDOW}: {count} titles "
              f"({len(cache.records)} total cached)", flush=True)
    cache.complete = all(w in cache.completed_windows for w in windows)
    derive_lists_from_catalogue(cache)
    cache.save()


def _crawl_window(client, cache, lo, hi, per_page, max_pages=None):
    """Fetch every format=MANGA title with lo <= id < hi, via
    id_greater=lo-1 and id_lesser=hi, so windows tile the id space with
    no gaps or overlaps. Splits the window if it somehow holds more
    than the 5,000 page-depth cap of manga entries."""
    query, variables = build_page_query(
        sort="ID", id_greater=lo - 1, id_lesser=hi)
    found = 0
    page = 1
    while True:
        if page * per_page > PAGE_DEPTH_CAP:
            mid = (lo + hi) // 2
            print(f"  window {lo}-{hi} exceeds page-depth cap; "
                  f"splitting at {mid}", flush=True)
            return (_crawl_window(client, cache, lo, mid, per_page, max_pages)
                    + _crawl_window(client, cache, mid, hi, per_page,
                                    max_pages))
        if max_pages is not None and page > max_pages:
            break
        media, has_next = client.fetch_page(query, variables, page, per_page)
        cache.upsert(media)
        found += len(media)
        if not media or not has_next:
            break
        page += 1
    return found


def crawl_daily(client, cache, per_page, max_pages=None):
    """Returns a note string when there was no cache to merge into."""
    note = None
    if not cache.existed or not cache.records:
        note = ("daily run with no existing cache: behaved like seed "
                "(lists only); run --mode full once for the catalogue")
        print(f"daily: {note}")
        crawl_lists(client, cache, per_page, max_pages)
        cache.complete = False
        return note

    # 1. Recently updated, newest first, capped; stop once we reach
    #    titles unchanged since the last successful crawl.
    cutoff = None
    if cache.last_updated:
        try:
            cutoff = int(datetime.fromisoformat(
                cache.last_updated).timestamp())
        except ValueError:
            cutoff = None

    def unchanged(record):
        return (cutoff is not None
                and isinstance(record.get("updatedAt"), int)
                and record["updatedAt"] <= cutoff)

    updated = client.fetch_top(
        {"sort": "UPDATED_AT_DESC"}, DAILY_UPDATED_CAP,
        per_page=per_page, max_pages=max_pages, stop_when=unchanged)
    cache.upsert(updated)
    cache.save()
    print(f"daily: {len(updated)} recently-updated titles refreshed")

    # 2. Hot tier: top by popularity, refreshed regardless of updatedAt
    #    (scores/favourites move without an updatedAt bump).
    hot = client.fetch_top(
        {"sort": "POPULARITY_DESC"}, DAILY_HOT_TOP,
        per_page=per_page, max_pages=max_pages)
    cache.upsert(hot)
    cache.save()
    print(f"daily: {len(hot)} hot (top-popularity) titles refreshed")

    # 3. Shelf lists (rank order + any brand-new titles they surface).
    crawl_lists(client, cache, per_page, max_pages)
    # cache.complete keeps whatever the cache already knew.
    return note


# --------------------------------------------------------------------------
# Dry run + CLI
# --------------------------------------------------------------------------

def dry_run(mode):
    print(f"# dry run: mode={mode} (no network, nothing written)\n")
    samples = []
    if mode in ("seed", "daily"):
        samples.append(("shelf list: trending top 500",
                        dict(sort="TRENDING_DESC", is_adult=False)))
        samples.append(("country list: KR top 500",
                        dict(sort="POPULARITY_DESC", country="KR",
                             is_adult=False)))
        samples.append(("genre list: Slice of Life top 200",
                        dict(sort="POPULARITY_DESC", genre="Slice of Life",
                             is_adult=False)))
    if mode == "daily":
        samples.append(("daily: recently updated (cap 5000)",
                        dict(sort="UPDATED_AT_DESC")))
        samples.append(("daily: hot top 5000 by popularity",
                        dict(sort="POPULARITY_DESC")))
    if mode == "full":
        samples.append(("full: max-id probe", dict(sort="ID_DESC")))
        samples.append(("full: id window 0-10000",
                        dict(sort="ID", id_greater=-1, id_lesser=10000)))
    for label, kwargs in samples:
        query, variables = build_page_query(**kwargs)
        variables = dict(variables, page=1, perPage=PER_PAGE_MAX)
        print(f"## {label}\nPOST {ANILIST_URL}")
        print(query)
        print("variables:", json.dumps(variables, sort_keys=True))
        print()
    print(f"# seed/daily lists: {len(list_specs())} lists "
          f"({len(SHELF_LISTS)} shelves x{LIST_TOP}, "
          f"{len(COUNTRIES)} countries x{LIST_TOP}, "
          f"{len(GENRES)} genres x{GENRE_TOP})")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Crawl AniList comics metadata into packed shards.")
    parser.add_argument("--mode", choices=("seed", "full", "daily"),
                        default="seed")
    parser.add_argument("--out", default="out/comics",
                        help="output dir (default: out/comics)")
    parser.add_argument("--cache-dir", default=".cache/comics",
                        help="resumable JSON cache dir "
                             "(default: .cache/comics)")
    parser.add_argument("--rate", type=float, default=25,
                        help="max requests per minute (default: 25; "
                             "AniList is degraded to 30)")
    parser.add_argument("--per-page", type=int, default=PER_PAGE_MAX,
                        help="page size, max 50 (default: 50)")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument("--max-id", type=int, default=None,
                        help="full mode: skip the max-id probe")
    parser.add_argument("--max-pages", type=int, default=None,
                        help="cap pages per walk (smoke tests)")
    parser.add_argument("--force", action="store_true",
                        help="full mode: re-crawl completed windows")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the GraphQL queries and exit")
    args = parser.parse_args(argv)

    if not 1 <= args.per_page <= PER_PAGE_MAX:
        parser.error("--per-page must be between 1 and 50")
    if args.dry_run:
        dry_run(args.mode)
        return 0

    client = AniListClient(rate_per_min=args.rate, timeout=args.timeout,
                           max_retries=args.max_retries)
    cache = Cache(args.cache_dir).load()
    print(f"mode={args.mode} cache={args.cache_dir} "
          f"({len(cache.records)} records cached, "
          f"complete={cache.complete}) out={args.out}")

    note = None
    try:
        if args.mode == "seed":
            crawl_seed(client, cache, args.per_page, args.max_pages)
        elif args.mode == "full":
            crawl_full(client, cache, args.per_page, max_id=args.max_id,
                       force=args.force, max_pages=args.max_pages)
        else:
            note = crawl_daily(client, cache, args.per_page, args.max_pages)
    except AniListError as exc:
        cache.save()
        print(f"error: {exc}\ncache saved; re-run to resume",
              file=sys.stderr)
        return 1

    cache.last_updated = datetime.now(timezone.utc).isoformat()
    cache.save()
    stats = emit(cache.records, cache.lists, args.out, mode=args.mode,
                 complete=cache.complete, note=note)
    print(f"done: {stats['counts']['total']} titles, "
          f"{client.requests_made} requests, "
          f"complete={stats['complete']} -> {args.out}/stats.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())

