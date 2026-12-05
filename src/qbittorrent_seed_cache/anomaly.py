"""Detection and reporting of symlinks into the SSD with a lost mapping.

The unrecoverable state this module watches for: a live qB symlink resolves
into ``<ssd_cache_dir>/`` (its target may even be gone — a dangling link),
but its ``link -> bulk`` mapping is in neither the DB tier row nor the
on-disk sidecar. The daemon can neither demote such a link (it does not know
where the bulk file is) nor safely touch the torrent's SSD dir.

What a restart can and cannot fix
---------------------------------
This is a *data* problem, not a *liveness* problem: restarting the daemon
does not bring the mapping back. It used to turn the container unhealthy,
and with an ``autoheal``-style sidecar that meant a kill/restart every few
minutes — each restart killing an in-flight promotion copy, which the next
start then reclaimed and copied again from scratch, forever. So:

* the anomaly is reported through the marker file (shown by the
  healthcheck), and an ``error`` log line **only when the set of affected
  links changes or once per** ``anomaly_log_interval_sec`` — not once per
  file per tick;
* the affected torrents are **quarantined** by the daemon (never promoted,
  demoted or displaced) until repaired, and their untracked SSD bytes count
  against the quota;
* the healthcheck stays healthy unless explicitly told otherwise
  (``QBSC_HEALTHCHECK_FAIL_ON_ANOMALY=1``);
* ``qbittorrent-seed-cache repair-dangling`` diagnoses (and, with
  ``--apply``, repairs) the links.

Refused reclaims
----------------
The marker also lists SSD dirs the daemon *refused to reclaim* because a
bulk copy could not be verified (see :mod:`qbittorrent_seed_cache.safety`):
the SSD may hold the only copy of those files. Each refusal is logged as
``ssd.reclaim_refused`` at error level — when it first appears or changes,
then at most once per ``anomaly_log_interval_sec`` — and the data is left
in place until an operator fixes the bulk file (or removes the dir by hand).
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Set
from dataclasses import dataclass
from pathlib import Path

import structlog

from . import recovery
from .resolver import is_under
from .safety import Problem
from .state import StateStore

log = structlog.get_logger(__name__)

REPAIR_HINT = (
    "diagnose with `qbittorrent-seed-cache repair-dangling` (read-only), "
    "then repair verified links with `--apply`"
)

_FIRST_SEEN_PREFIX = "first_seen: "

REFUSAL_HINT = (
    "the SSD may hold the ONLY copy of these files: make the bulk path a real "
    "file of the same size (copy the SSD file there), then the next tick "
    "reclaims normally; never import torrents/ into the library as "
    "symlinks/hardlinks while the torrent is hot"
)


@dataclass(frozen=True, slots=True)
class Refusal:
    """A reclaim of ``<ssd>/<infohash>/`` refused by the safety check."""

    context: str  # orphan | fs_orphan | demote | displace
    problems: tuple[Problem, ...]


class RefusalLog:
    """Rate-limited ``ssd.reclaim_refused`` error lines, one per infohash.

    Logs at error level when a refusal first appears or its reasons change,
    then at most once per ``log_interval_sec`` (debug in between) — the
    condition usually persists for many ticks.
    """

    def __init__(self, *, log_interval_sec: int) -> None:
        self._log_interval_sec = log_interval_sec
        self._last: dict[str, tuple[Refusal, float]] = {}

    def report(self, refused: Mapping[str, Refusal], *, now_ts: float) -> None:
        for infohash, refusal in sorted(refused.items()):
            prev = self._last.get(infohash)
            fields = {
                "infohash": infohash,
                "context": refusal.context,
                "problems": [p.describe() for p in refusal.problems],
                "action": "nothing retargeted or deleted; data kept on the SSD",
                "hint": REFUSAL_HINT,
            }
            if prev is None or prev[0] != refusal or now_ts - prev[1] >= self._log_interval_sec:
                log.error("ssd.reclaim_refused", **fields)
                self._last[infohash] = (refusal, now_ts)
            else:
                log.debug("ssd.reclaim_refused", **fields)
        for infohash in list(self._last):
            if infohash not in refused:
                del self._last[infohash]


def find_unmapped_links(
    ssd_cache_dir: Path,
    store: StateStore,
    ssd_links: Mapping[str, Set[str]],
) -> dict[str, list[str]]:
    """Return ``{infohash: [link, ...]}`` for SSD links with no known mapping.

    ``ssd_links`` is the tick's live view (links that resolved into the SSD
    when qB was polled). A link counts as *mapped* when it appears in the
    torrent's hot DB row or in its sidecar. Each candidate link is re-checked
    against the filesystem so a link retargeted earlier in the same tick is
    not reported.
    """
    hot_maps = store.hot_bulk_maps()
    out: dict[str, list[str]] = {}
    for infohash in sorted(ssd_links):
        links = ssd_links[infohash]
        known: set[str] = set(hot_maps.get(infohash, {}))
        if not links <= known:
            meta = recovery.read_meta(ssd_cache_dir, infohash)
            if meta is not None:
                known |= set(meta.bulk_targets)
        missing = sorted(
            link
            for link in links
            if link not in known
            and os.path.islink(link)
            and is_under(Path(os.path.realpath(link)), ssd_cache_dir)
        )
        if missing:
            out[infohash] = missing
    return out


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _read_first_seen(ssd_cache_dir: Path) -> str | None:
    text = recovery.read_anomaly(ssd_cache_dir)
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith(_FIRST_SEEN_PREFIX):
            return line[len(_FIRST_SEEN_PREFIX):].strip() or None
    return None


def format_marker(
    unmapped: Mapping[str, list[str]],
    *,
    first_seen: str,
    updated: str,
    refused: Mapping[str, Refusal] | None = None,
) -> str:
    """Human-readable marker body. The first line is the one-line summary."""
    refused = refused or {}
    n_links = sum(len(v) for v in unmapped.values())
    summary: list[str] = []
    if unmapped:
        summary.append(
            f"{len(unmapped)} torrent(s), {n_links} symlink(s) point into the SSD "
            "with no recoverable link->bulk mapping"
        )
    if refused:
        summary.append(
            f"{len(refused)} SSD dir(s) NOT reclaimed: bulk copy could not be verified"
        )
    lines = [
        "; ".join(summary),
        f"{_FIRST_SEEN_PREFIX}{first_seen}",
        f"updated: {updated}",
        "Restarting the daemon does not fix this.",
    ]
    if unmapped:
        lines += [
            "The torrents with a lost mapping are quarantined (never promoted/demoted) "
            "until repaired.",
            f"Next step: {REPAIR_HINT}.",
            "",
        ]
        for infohash in sorted(unmapped):
            lines.extend(f"{infohash}\t{link}" for link in unmapped[infohash])
    if refused:
        lines += ["", f"Refused reclaims — {REFUSAL_HINT}.", ""]
        for infohash in sorted(refused):
            r = refused[infohash]
            lines.extend(f"{infohash}\t{r.context}\t{p.describe()}" for p in r.problems)
    return "\n".join(lines) + "\n"


class AnomalyReporter:
    """Owns the anomaly marker and rate-limits the anomaly log line.

    One instance lives for the daemon's lifetime. The marker is rewritten
    only when the affected set changes (or the marker went missing); the
    ``error`` line is emitted on change and then at most once per
    ``log_interval_sec`` while the anomaly persists.
    """

    def __init__(self, *, log_interval_sec: int) -> None:
        self._log_interval_sec = log_interval_sec
        self._last_key: frozenset[tuple[str, str]] | None = None
        self._last_log_ts: float = 0.0
        self._first_seen: str | None = None

    def report(
        self,
        ssd_cache_dir: Path,
        unmapped: Mapping[str, list[str]],
        *,
        now_ts: float,
        dry_run: bool,
        refused: Mapping[str, Refusal] | None = None,
    ) -> None:
        refused = refused or {}
        key = frozenset(
            [(ih, link) for ih, links in unmapped.items() for link in links]
            + [
                (ih, f"refused:{r.context}:{p.describe()}")
                for ih, r in refused.items()
                for p in r.problems
            ]
        )

        if not key:
            if self._last_key or recovery.has_anomaly(ssd_cache_dir):
                log.info("tick.anomaly_cleared")
                if not dry_run:
                    recovery.clear_anomaly(ssd_cache_dir)
            self._last_key = key
            self._first_seen = None
            return

        changed = key != self._last_key
        if self._first_seen is None:
            # Survive restarts: keep the original first_seen from the marker.
            self._first_seen = _read_first_seen(ssd_cache_dir) or _iso(now_ts)
        if not dry_run and (changed or not recovery.has_anomaly(ssd_cache_dir)):
            recovery.set_anomaly(
                ssd_cache_dir,
                format_marker(
                    unmapped,
                    first_seen=self._first_seen,
                    updated=_iso(now_ts),
                    refused=refused,
                ),
            )

        if changed or now_ts - self._last_log_ts >= self._log_interval_sec:
            log.error(
                "tick.anomaly_present",
                torrents=len(unmapped),
                links=sum(len(v) for v in unmapped.values()),
                refused_reclaims=len(refused),
                infohashes=sorted(set(unmapped) | set(refused))[:20],
                changed=changed,
                first_seen=self._first_seen,
                marker=str(ssd_cache_dir / recovery.ANOMALY_MARKER),
                hint=REPAIR_HINT if unmapped else REFUSAL_HINT,
            )
            self._last_log_ts = now_ts
        else:
            log.debug(
                "tick.anomaly_present", torrents=len(unmapped), refused_reclaims=len(refused)
            )
        self._last_key = key
