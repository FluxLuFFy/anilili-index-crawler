#!/usr/bin/env bash
# Build the anime half of the dataset into out/anime/.
#
# Adapted from the app repo's scripts/ (konoha_build.py and friends).
# Unlike upstream sanilili/media-index, this also runs the filler, dub and
# skip builders every day -- upstream never scheduled them, so those files
# went stale there.
#
# Requires TMDB_READ_TOKEN in the environment (GitHub secret in CI).
# Stream URLs (lili.json) are deliberately NOT produced or uploaded:
# the dataset is public and that decision is still open. XFDM resolves
# live on device using the bangumi block in index.json.
set -euo pipefail
cd "$(dirname "$0")/.."

OUT=out/anime
mkdir -p "$OUT"

python3 scripts/konoha_build.py catalog
python3 scripts/konoha_build.py episodes
python3 scripts/konoha_build.py anizip
python3 scripts/konoha_build.py schedule --out "$OUT"
python3 scripts/konoha_build.py emit --out "$OUT"
python3 scripts/recs_build.py fetch
python3 scripts/recs_build.py emit --out "$OUT"

# Filler + dub-episodes (writes under app/build/filler-index/)
python3 scripts/filler_index_build.py crawl
python3 scripts/filler_index_build.py dub
cp app/build/filler-index/filler-index.json "$OUT/filler-index.json"
cp app/build/filler-index/dub-episodes.json "$OUT/dub-episodes.json"

# Dub index backfill (writes under app/build/dub-index/)
python3 scripts/dub_index_backfill.py
cp app/build/dub-index/dub-index.json "$OUT/dub-index.json"

# AniSkip mirror (writes under app/build/skip-index/)
python3 scripts/skip_index_build.py crawl
mkdir -p "$OUT/skip"
cp -r app/build/skip-index/titles/. "$OUT/skip/" 2>/dev/null || \
  echo "skip titles dir layout differs; check app/build/skip-index"

# Belt and braces: never publish stream URL files to the public dataset.
find "$OUT" -name 'lili.json' -delete

echo "anime tree built at $OUT"
