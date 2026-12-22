#!/usr/bin/env bash
# Mirror the anime index from sanilili/media-index to our HF dataset.
#
# Downloads only the data/ tree (sparse shallow clone), drops any
# lili.json stream-URL files, and uploads to anime/ on
# my4nk/anilili-index. Requires HF_TOKEN in the environment.
# Run by .github/workflows/anime-mirror.yml every day at 18:00 IST.
set -euo pipefail
cd "$(dirname "$0")/.."

rm -rf upstream-anime out/anime
git clone --depth 1 --filter=blob:none --sparse \
  https://github.com/sanilili/media-index.git upstream-anime
git -C upstream-anime sparse-checkout set data
mkdir -p out/anime
cp -r upstream-anime/data/. out/anime/
find out/anime -name 'lili.json' -delete
echo "anime files: $(find out/anime -type f | wc -l)"
head -c 300 out/anime/stats.json; echo

python3 scripts/upload_hf.py \
  --folder out/anime \
  --path-in-repo "anime" \
  --commit-message "anime mirror from sanilili/media-index $(date -u +%F)"
