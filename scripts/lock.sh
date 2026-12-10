# shellcheck shell=bash
# One writer at a time on the SQLite database: two writers corrupt it. The morning update
# (daily.sh) and the media backfill (media-backfill.sh) both take this lock around their
# steps. mkdir is atomic, and works on macOS, which has no flock.
#
# A lock is stale when its PID is gone or is no longer one of these runs (PIDs are
# reused). The PID is read from /proc on Linux, whose containers often have no `ps`; from
# `ps` elsewhere.

LOCK=data/.daily.lock

lock_holder_alive() {  # lock_holder_alive PID: true while PID is a daily or backfill run
    local command
    if [[ -r /proc/$1/cmdline ]]; then
        command=$(tr '\0' ' ' <"/proc/$1/cmdline")
    else
        command=$(ps -p "$1" -o command= 2>/dev/null || true)
    fi
    [[ "$command" =~ daily\.sh|media-backfill\.sh ]]
}

take_lock() {  # take_lock MAX_WAIT_SECONDS: 0 once held; 1 when still held by another after the wait
    local waited=0 holder
    until mkdir "$LOCK" 2>/dev/null; do
        holder=$(cat "$LOCK/pid" 2>/dev/null || true)
        # Just made by another run, which has not written its PID yet: ask again shortly.
        [[ -z "$holder" ]] && { sleep 2; holder=$(cat "$LOCK/pid" 2>/dev/null || true); }
        if [[ -z "$holder" ]] || ! lock_holder_alive "$holder"; then
            rm -rf "$LOCK"
            continue
        fi
        ((waited >= $1)) && return 1
        sleep 30
        waited=$((waited + 30))
    done
    echo $$ >"$LOCK/pid"
}

release_lock() {
    [[ "$(cat "$LOCK/pid" 2>/dev/null)" == "$$" ]] && rm -rf "$LOCK"
    return 0
}
