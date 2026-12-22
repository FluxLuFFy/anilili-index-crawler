# Anilili index crawler

Builds the static metadata index the Anilili app reads, and publishes it to
the public Hugging Face dataset
**[my4nk/anilili-index](https://huggingface.co/datasets/my4nk/anilili-index)**
(served to the app over HF's CDN via
`https://huggingface.co/datasets/my4nk/anilili-index/resolve/main/<path>`).

A GitHub Action (`daily`, 05:00 UTC) does the work — HF scheduled jobs are
paid, GitHub Actions on a public repo are free. The dataset has two halves:

- **`comics/`** — manga / manhwa / manhua metadata crawled from the
  [AniList GraphQL API](https://graphql.anilist.co) (`type: MANGA`,
  `format_in: [MANGA]` only; manga vs manhwa vs manhua is
  `countryOfOrigin` JP/KR/CN/TW). Metadata only — no chapters, no pages.
- **`anime/`** — anime metadata mirrored from
  [sanilili/media-index](https://github.com/sanilili/media-index) `data/`
  (refreshed daily upstream; no local anime build). The daily workflow
  runs **anime first, then manga/comics**; an anime failure does not
  block the comics half.
  Note: **`lili.json` stream URLs are excluded for now, pending a
  decision** on whether stream URLs belong in a public dataset at all.

Adult (`isAdult`) titles are included in cards/details with their flag set,
and excluded from every list file.

## Secrets to add

Repo → Settings → Secrets and variables → Actions:

| Secret | Required | What |
|---|---|---|
| `HF_TOKEN` | yes, for publishing | Hugging Face **write** token (huggingface.co → Settings → Access Tokens). Without it the workflow still crawls, but keeps the result as a `dataset-seed` workflow artifact (7-day retention) instead of uploading. |
| `TMDB_READ_TOKEN` | optional | TMDB API read access token. Only needed for the anime half; without it that step is skipped. |

Never paste tokens into chat, code, or commit messages — secrets only.

## Running it manually

Actions → **daily** → **Run workflow** → pick a mode:

- **`full`** — walk the whole comics catalogue in 10,000-id windows
  (~120k titles estimated, ~1–1.5 h at AniList's current degraded
  30 req/min limit; the crawler paces itself at 25 req/min).
  **Use this for the first run.** It is resumable: progress is kept in an
  Actions cache, so if a run is interrupted, re-running `full` skips the
  windows already done.
- **`daily`** — incremental refresh: recently-updated titles (capped at
  5,000) + hot top-5,000 by popularity + shelf lists, merged into the
  cached catalogue. This is what the 05:00 UTC schedule runs. With no
  cache yet it behaves like `seed` and says so in `stats.json`.
- **`seed`** — shelf lists only (top 500 per shelf/country, top 200 per
  genre); their union seeds a partial index. Fast smoke test of the whole
  pipeline, not a complete catalogue (`stats.json` says `complete: false`).

Locally (stdlib only, no install needed for the crawler):

```sh
python3 scripts/comics_crawl.py --dry-run --mode full   # print queries, no network
python3 scripts/comics_crawl.py --mode seed             # writes out/comics/
python3 scripts/upload_hf.py --folder out               # needs HF_TOKEN in env
```

## Dataset layout

```
comics/
  stats.json                  schema version, last_updated, counts, mode, complete
  genres.json                 18 AniList genres + counts in the index
  tags.json                   tag vocabulary + counts
  years.json                  start-year counts
  cards/{shard}.json          card records, shard = id // 1000, keyed by str(id)
  details/{shard}.json        full records (description, staff, relations,
                              recommendations, externalLinks, ...)
  lists/trending.json         top 500 card records in rank order
  lists/popular.json          top-rated / favourites / newest / updated likewise
  lists/country-{jp,kr,cn,tw}.json   top 500 per country
  lists/genre-{slug}.json     top 200 per genre (18 files)
  search/{shard}.json         id + lowercased titles/synonyms for local search
  mappings/mal/{shard}.json   MyAnimeList id -> AniList id (shard = malId // 1000)
anime/                        (separate script; lili.json excluded, see above)
```

Card record = detail record minus `description`, `staff`, `relations`,
`recommendations`, `externalLinks` (synonyms are kept for search/provider
matching). All JSON is compact with sorted keys. `stats.json` carries
`schema: 1`; the app should refuse unknown major versions and fall back to
live AniList.

## Notes

- AniList limits the crawler respects: 30 req/min (degraded; we use 25),
  `perPage` ≤ 50, `page × perPage` ≤ 5,000 (hence id windows), and
  `Retry-After` on 429 (capped at 120 s).
- Data is AniList/TMDB metadata, mirrored for the app's own use; the app
  keeps a live-AniList fallback for anything the index misses.
