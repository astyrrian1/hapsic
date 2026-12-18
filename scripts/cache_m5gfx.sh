#!/bin/bash
# Source this file before ESPHome. Keep the URL rewrite local to this build.
hapsic_cache_m5gfx() {
    local url=$1 pin=$2 slot=${GIT_CONFIG_COUNT:-0} uri
    uri=$(python3 "$(dirname "${BASH_SOURCE[0]}")/cache_m5gfx.py" "$url" "$pin") || return 1
    export "GIT_CONFIG_KEY_${slot}=url.$uri.insteadOf"
    export "GIT_CONFIG_VALUE_${slot}=$url"
    export GIT_CONFIG_COUNT=$((slot + 1))
}

hapsic_cache_m5gfx "$1" "$2"
