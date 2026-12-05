#!/usr/bin/env bash
# Sonarr/Radarr "On Import" custom script.
# After the *arr app has moved the file from torrents/ into the media
# library, recreate a relative symlink at the original torrent path so
# qBittorrent can keep seeding by reading the (real) file in the media
# library.

set -euo pipefail

log() { echo "[post-import] $*"; }

if [[ -n "${sonarr_eventtype:-}" ]]; then
    app="sonarr"
    event="$sonarr_eventtype"
    src="${sonarr_episodefile_sourcepath:-}"
    dst="${sonarr_episodefile_path:-}"
elif [[ -n "${radarr_eventtype:-}" ]]; then
    app="radarr"
    event="$radarr_eventtype"
    src="${radarr_moviefile_sourcepath:-}"
    dst="${radarr_moviefile_path:-}"
else
    log "no sonarr/radarr env vars detected; skipping"
    exit 0
fi

case "$event" in
    Download) ;;
    Test)
        log "[$app] test event ok"
        exit 0
        ;;
    *)
        log "[$app] event=$event not handled; skipping"
        exit 0
        ;;
esac

if [[ -z "$src" || -z "$dst" ]]; then
    log "[$app] missing src or dst (src='$src' dst='$dst')"
    exit 1
fi

if [[ ! -f "$dst" ]]; then
    log "[$app] destination file not found: $dst"
    exit 1
fi

# The library file must be a REAL file. If the *arr app imported a torrent
# file that was itself a symlink (e.g. a torrent kept hot on the SSD by
# qbittorrent-seed-cache), the library entry is now a symlink into the SSD
# cache: the SSD holds the only copy. Worse, `ln -sr` below would canonicalise
# through it and rewrite the torrent link as a path relative to the *arr
# container's view, which other containers cannot resolve. Leave everything
# as it is and fail loudly.
if [[ -L "$dst" ]]; then
    log "[$app] ERROR: library file is a symlink, not a real file: $dst -> $(readlink -- "$dst")"
    log "[$app] torrent path left untouched: $src (copy the real file into the library, e.g. cp -L, then rescan)"
    exit 1
fi

if [[ -e "$src" || -L "$src" ]]; then
    rm -f -- "$src"
fi

mkdir -p -- "$(dirname -- "$src")"
ln -srf -- "$dst" "$src"

log "[$app] linked: $src -> $(readlink -- "$src")"
