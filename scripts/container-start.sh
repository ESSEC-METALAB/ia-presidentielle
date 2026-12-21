#!/usr/bin/env bash
# Entry point of the server's container (Dockerfile): the register on the web.
#
#   1. first start, empty volume: build the register from the previous version's data
#      and the verified edition, without any model call (same steps as `make site`);
#      later starts: rebuild the site from the stored data, for a new template;
#   2. every day at DAILY_TIME (Europe/Paris by default, TZ), the morning update;
#   3. in the foreground, the site and its "Actualiser" button (`observatoire web`).
#
# data/ is the container's volume: the database, the site, the logs and the last refresh
# survive a redeploy.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mkdir -p data/raw data/reports data/logs
# A fresh container runs no update: a lock left by a run the redeploy cut short is stale,
# and so are the claims of the media videos it was hearing.
rm -rf data/.daily.lock
rm -f data/media-hearings/*.claim
# shellcheck source=scripts/env.sh
source scripts/env.sh

LEGACY_DB_URL=https://raw.githubusercontent.com/ESSEC-METALAB/ia-presidentielle/daily/data/observatoire.db
RESPONSES=$(env_value ANNOTATION_RESPONSES annotations/2026-11-03-brouillon.jsonl)

bootstrap() {
    echo "$(date '+%F %T') premier démarrage : registre construit depuis la version précédente"
    curl -fsSL -o data/raw/legacy-daily.db "$(env_value LEGACY_DB_URL "$LEGACY_DB_URL")" &&
        observatoire import-legacy --database data/raw/legacy-daily.db &&
        observatoire segment &&
        observatoire annotate --llm recorded --responses "$RESPONSES" &&
        observatoire register --out data/site
}

seconds_until() {  # seconds_until HH:MM: from now to the next HH:MM, local time (TZ)
    local now target
    now=$(date +%s)
    target=$(date -d "today $1" +%s)
    ((target <= now)) && target=$(date -d "tomorrow $1" +%s)
    echo $((target - now))
}

# daily.sh keeps its own log in data/logs; its output also goes to the container's, so
# the host's log viewer shows a failing morning without opening the volume.
daily_loop() {
    local at
    at=$(env_value DAILY_TIME 08:00)
    # A container (re)started after the hour would otherwise wait until tomorrow: catch up
    # when the last update is more than a day old, or never happened.
    if [[ -z "$(find data/last-update.json -mmin -1440 2>/dev/null)" ]]; then
        scripts/daily.sh
    fi
    while true; do
        sleep "$(seconds_until "$at")"
        scripts/daily.sh
    done
}

if [[ ! -f data/observatoire.db ]]; then
    bootstrap >>data/logs/bootstrap.log 2>&1 || echo "échec du premier démarrage : data/logs/bootstrap.log"
else
    # A redeploy may bring a new site template or configuration: the site is rebuilt from
    # the stored data at once (seconds, no model call), not at the next update.
    observatoire register --out data/site >>data/logs/bootstrap.log 2>&1 ||
        echo "échec de la reconstruction du site : data/logs/bootstrap.log"
fi
daily_loop &
exec observatoire web --port "$(env_value SITE_PORT 8000)"
