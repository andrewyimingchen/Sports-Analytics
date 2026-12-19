#!/usr/bin/env bash
# Model-check the Cache.get_or_fetch locking model (formal/cache/) with TLC.
#
#   scripts/verify-cache-model.sh            # required configs must pass,
#                                            # known findings must still fail
#   scripts/verify-cache-model.sh CFG...     # run just these configs, raw TLC output
#
# Needs Java 11+. Downloads the pinned tla2tools.jar once into
# ${XDG_CACHE_HOME:-~/.cache}/possession-lab/ and checks its SHA-256.
set -euo pipefail

TLC_VERSION="1.7.4"
TLC_SHA256="936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
TLC_URL="https://github.com/tlaplus/tlaplus/releases/download/v${TLC_VERSION}/tla2tools.jar"

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
model="$repo/formal/cache"
cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/possession-lab"
jar="$cache_dir/tla2tools-${TLC_VERSION}.jar"

if [[ ! -f "$jar" ]]; then
    mkdir -p "$cache_dir"
    curl -fsSL -o "$jar.part" "$TLC_URL"
    mv -f "$jar.part" "$jar"
fi
if ! echo "$TLC_SHA256  $jar" | sha256sum -c --status; then
    echo "tla2tools.jar checksum mismatch: $jar" >&2
    rm -f "$jar"
    exit 2
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# tlc CFG -> TLC's output in $work/CFG.out; returns TLC's exit code.
# Deadlock checking stays on (never pass -deadlock: it turns the check off).
tlc() {
    local cfg="$1"
    (cd "$model" && java -XX:+UseParallelGC -cp "$jar" tlc2.TLC \
        -workers auto -cleanup -metadir "$work/meta-$cfg" \
        -config "$cfg" MC.tla) >"$work/$cfg.out" 2>&1
}

if [[ $# -gt 0 ]]; then
    status=0
    for cfg in "$@"; do
        tlc "$cfg" || status=$?
        cat "$work/$cfg.out"
    done
    exit "$status"
fi

failed=0
summary() { grep -E "states generated|distinct states found" "$work/$1.out" | tail -1; }

# Required: no invariant violated, no deadlock.
for cfg in main.cfg cross-process-cycle.cfg no-false-fallback.cfg; do
    if tlc "$cfg"; then
        echo "PASS  $cfg  ($(summary "$cfg"))"
    else
        echo "FAIL  $cfg  -- read the trace below, then see .claude/skills/verify-cache-single-flight"
        sed -n '/Error:/,$p' "$work/$cfg.out"
        failed=1
    fi
done

# Known findings: each must still fail in exactly its recorded way. If one
# starts passing, the code (or the model) changed: update the skill.
expect_finding() {
    local cfg="$1" pattern="$2"
    if tlc "$cfg"; then
        echo "CHANGED  $cfg  now passes; the finding is gone -- update the skill's Findings"
        failed=1
    elif grep -q "$pattern" "$work/$cfg.out"; then
        echo "FINDING  $cfg  still reproduces ($pattern)"
    else
        echo "CHANGED  $cfg  fails differently than recorded:"
        sed -n '/Error:/,$p' "$work/$cfg.out"
        failed=1
    fi
}
expect_finding finding-offset-collision.cfg "Invariant SingleFlight is violated"
expect_finding finding-same-process-cycle.cfg "Deadlock reached"

exit "$failed"
