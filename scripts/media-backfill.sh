#!/usr/bin/env bash
# Hears media videos over the whole collection window, the debates first, and puts what
# they gave on the site batch after batch, without waiting for the end.
#
#   scripts/media-backfill.sh LIMIT [EVERY_MINUTES]
#
# `observatoire media-hear --limit LIMIT` runs in the background (paid: Apify, Mistral);
# every EVERY_MINUTES (default 30), and once it is over, the media sources are collected
# from the videos heard (no cost), then segmented, annotated, framed, scored, and the
# site rebuilt, under the lock of the morning update (scripts/lock.sh).
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mkdir -p data/logs
# shellcheck source=scripts/env.sh
source scripts/env.sh
# shellcheck source=scripts/lock.sh
source scripts/lock.sh

LIMIT=${1:?usage: scripts/media-backfill.sh LIMIT [EVERY_MINUTES]}
EVERY=$((${2:-30} * 60))
LOG="data/logs/media-backfill-$(date +%Y-%m-%dT%H%M).log"
exec >>"$LOG" 2>&1
read -r -a RUN_PREFIX <<<"${RUN-uv run --extra dev}"
obs() {
    if ((${#RUN_PREFIX[@]})); then "${RUN_PREFIX[@]}" observatoire "$@"; else observatoire "$@"; fi
}

mapfile -t MEDIA < <(obs media-sources)
SOURCES=()
for id in "${MEDIA[@]}"; do SOURCES+=(--source-id "$id"); done

publish() {
    echo "=== $(date '+%F %T') mise en ligne"
    take_lock 7200 || { echo "verrou pris : mise en ligne reportée"; return; }
    obs collect --full-window --media-hearings 0 "${SOURCES[@]}"
    obs segment
    obs annotate --llm mistral
    obs frame
    obs score
    obs register --out data/site
    release_lock
    echo "=== $(date '+%F %T') en ligne"
}

echo "##### $(date '+%F %T') rattrapage des médias : $LIMIT vidéos au plus"
obs media-hear --limit "$LIMIT" &
HEAR=$!
trap 'kill $HEAR 2>/dev/null; release_lock' EXIT
while kill -0 "$HEAR" 2>/dev/null; do
    sleep "$EVERY" &
    wait $!
    kill -0 "$HEAR" 2>/dev/null && publish
done
wait "$HEAR"
publish
echo "##### $(date '+%F %T') FINI"
