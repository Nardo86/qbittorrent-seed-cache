"""Promotion/demotion of a *logical* torrent (one infohash, N instances).

The SSD cache stores one copy per infohash at `ssd_cache_dir/<infohash>/...`,
shared by all qB instances that hold that infohash. Each instance has its
own symlinks in its own `torrents/<release>/` dir; the mover retargets all
of them in lockstep.

Cold → Hot (`promote`):
  0. Mark the `<infohash>/` dir as an in-progress promotion
     (`.qbsc-promoting.json`) so a restart doesn't reclaim it as an orphan.
  1. For each unique SSD destination path among the layouts, copy bulk→SSD
     once. The copy is atomic (partial file + rename), skipped if the
     destination already exists with the right size, and resumes a partial
     file left by a killed process (same source, same boot). A stop request
     interrupts it between chunks, keeping the partial.
  2. Write the recovery sidecar (`.qbsc-meta.json`) recording the
     link→bulk mapping, *before* the symlinks are retargeted, then drop the
     in-progress marker (from here on the sidecar describes the dir).
  3. Retarget every layout's symlink to its (absolute) SSD destination.

The ordering of 2 before 3 is deliberate: the sidecar must be on disk
before any symlink points into the SSD, so that a crash at any point leaves
state from which the filesystem alone can be reconciled (see
:mod:`qbittorrent_seed_cache.recovery`).

Hot → Cold (`demote`):
  0. Verify (``safety.check_reclaim``) that every bulk file is a regular
     file, outside the SSD, with the size of its SSD copy, and that every
     retarget is safe. Any failure → ``ReclaimRefused``, nothing touched.
  1. Retarget every layout's symlink to a relative path into the bulk
     filesystem — plus any *persisted* link (DB row / sidecar) that the
     live layouts do not cover but that still points into this SSD dir
     (e.g. a link of a qB instance whose poll failed this tick).
  2. Remove the SSD `<infohash>/` directory once (this also removes the
     sidecar that lives inside it).

Both helpers expect every layout in the list to share the same infohash.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import structlog

from . import recovery
from .safety import RETARGET_UNSAFE, Problem, ReclaimRefused, check_reclaim
from .symlinks import atomic_retarget, check_retarget, relative_target, remove_tree, safe_copy

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TorrentLayout:
    """Per-file resolved paths within one qB instance."""

    instance: str
    infohash: str
    # Where the symlink lives (the path qB uses to seed from).
    link: Path
    # The real file in the bulk filesystem (NFS/HDD).
    bulk_target: Path
    # The SSD copy path. Same for every instance with this infohash+rel.
    ssd_target: Path


def _check_single_infohash(layouts: Iterable[TorrentLayout]) -> str:
    infohashes = {layout.infohash for layout in layouts}
    if len(infohashes) != 1:
        raise ValueError(f"layouts must share a single infohash, got {infohashes}")
    return next(iter(infohashes))


def _ssd_root(layout: TorrentLayout) -> Path:
    """Return the <ssd_cache_dir>/<infohash>/ directory containing ssd_target.

    Since ssd_target = ssd_cache_dir / infohash / <rel>, the wanted dir is
    the ancestor whose own basename equals the infohash.
    """
    for parent in layout.ssd_target.parents:
        if parent.name == layout.infohash:
            return parent
    raise ValueError(
        f"ssd_target {layout.ssd_target} does not contain infohash dir {layout.infohash!r}"
    )


def _resolves_under(link: Path, root: Path) -> bool:
    try:
        Path(os.path.realpath(link)).relative_to(root)
    except ValueError:
        return False
    return True


def bulk_targets_of(layouts: Iterable[TorrentLayout]) -> dict[str, str]:
    """Build the ``{link path: bulk path}`` map persisted for a hot torrent.

    Shared by the DB tier row and the on-disk recovery sidecar so the two
    never drift.
    """
    return {str(layout.link): str(layout.bulk_target) for layout in layouts}


def _plan_bulk_retargets(
    infohash: str, bulk_targets: dict[str, str], ssd_cache_dir: Path
) -> list[tuple[Path, Path, str]]:
    """``[(link, relative bulk target, bulk)]`` for every link to retarget.

    Validates *all* of them before any is touched: a retarget that would
    resolve (even through other links) inside ``ssd_cache_dir`` or create a
    cycle makes the whole batch fail with :class:`ReclaimRefused`.
    """
    plan: list[tuple[Path, Path, str]] = []
    problems: list[Problem] = []
    for link_str, bulk_str in sorted(bulk_targets.items()):
        link = Path(link_str)
        if not link.is_symlink():
            continue
        rel = relative_target(link.parent, Path(bulk_str))
        reason = check_retarget(link, rel, forbid_under=ssd_cache_dir)
        if reason is not None:
            problems.append(
                Problem(reason=RETARGET_UNSAFE, link=link_str, bulk=bulk_str, detail=reason)
            )
            continue
        plan.append((link, rel, bulk_str))
    if problems:
        raise ReclaimRefused(infohash, problems)
    return plan


def retarget_to_bulk(
    infohash: str,
    bulk_targets: dict[str, str],
    *,
    ssd_cache_dir: Path,
    dry_run: bool = False,
) -> int:
    """Point each link in ``bulk_targets`` back at its relative bulk file.

    A "demote with nothing to copy": used when we must drop an SSD copy but
    only have the persisted ``{link: bulk}`` mapping (a DB tier row or an
    on-disk sidecar), not live qB layouts. Returns the number of links
    retargeted. Links that are no longer symlinks (replaced by a real file,
    or already gone) are skipped — there is nothing safe to do with them.

    All-or-nothing: if any link would end up resolving inside
    ``ssd_cache_dir`` (e.g. its "bulk" is itself a symlink into the SSD) or
    in a symlink cycle, :class:`ReclaimRefused` is raised and no link is
    changed. Callers that go on to delete the SSD dir must also run
    :func:`~qbittorrent_seed_cache.safety.check_reclaim` first.
    """
    plan = _plan_bulk_retargets(infohash, bulk_targets, ssd_cache_dir)
    for link, rel, bulk_str in plan:
        log.info(
            "retarget_to_bulk",
            infohash=infohash,
            link=str(link),
            bulk=bulk_str,
            dry_run=dry_run,
        )
        if not dry_run:
            atomic_retarget(link, rel, forbid_under=ssd_cache_dir)
    return len(plan)


def promote(
    layouts: list[TorrentLayout],
    *,
    now_ts: int,
    dry_run: bool = False,
    stop: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> int:
    """Promote a logical torrent to the SSD. Returns bytes copied (sum of unique destinations).

    Idempotent w.r.t. SSD content: if the SSD copy already exists with the
    right size, only the symlinks are retargeted; a partial copy left by an
    interrupted run is resumed.

    ``now_ts`` is stamped into the recovery sidecar as ``since_ts``.
    ``stop``/``on_progress`` are passed to :func:`safe_copy`; a stop raises
    :class:`~qbittorrent_seed_cache.symlinks.CopyInterrupted` before any
    symlink is touched.
    """
    if not layouts:
        return 0
    infohash = _check_single_infohash(layouts)
    # ssd_cache_dir is the parent of the <infohash> dir.
    ssd_cache_dir = _ssd_root(layouts[0]).parent
    if not dry_run:
        recovery.write_promotion_intent(
            ssd_cache_dir,
            infohash=infohash,
            started_ts=now_ts,
            bulk_targets=bulk_targets_of(layouts),
        )

    # Group by SSD destination to dedup copies across instances sharing the
    # same infohash.
    by_dest: dict[Path, TorrentLayout] = {}
    for layout in layouts:
        by_dest.setdefault(layout.ssd_target, layout)

    total = 0
    for dest, layout in by_dest.items():
        size = layout.bulk_target.stat().st_size
        if dest.exists() and dest.stat().st_size == size:
            log.info(
                "promote.copy_skip",
                infohash=infohash,
                ssd=str(dest),
                bytes=size,
            )
        else:
            log.info(
                "promote.copy",
                infohash=infohash,
                bulk=str(layout.bulk_target),
                ssd=str(dest),
                bytes=size,
                dry_run=dry_run,
            )
            if not dry_run:
                resumed_from = safe_copy(
                    layout.bulk_target, dest, stop=stop, on_progress=on_progress
                )
                if resumed_from:
                    log.info(
                        "promote.copy_resumed",
                        infohash=infohash,
                        ssd=str(dest),
                        resumed_from=resumed_from,
                        bytes=size,
                    )
        total += size

    # Write the recovery sidecar BEFORE retargeting any symlink, so a crash
    # mid-retarget still leaves the filesystem self-describing.
    bulk_targets = bulk_targets_of(layouts)
    log.info(
        "promote.write_meta",
        infohash=infohash,
        files=len(bulk_targets),
        bytes=total,
        dry_run=dry_run,
    )
    if not dry_run:
        recovery.write_meta(
            ssd_cache_dir,
            infohash=infohash,
            since_ts=now_ts,
            ssd_bytes=total,
            bulk_targets=bulk_targets,
        )
        recovery.clear_promotion_intent(ssd_cache_dir, infohash)

    for layout in layouts:
        log.info(
            "promote.retarget",
            instance=layout.instance,
            infohash=infohash,
            link=str(layout.link),
            ssd=str(layout.ssd_target),
            dry_run=dry_run,
        )
        if not dry_run:
            atomic_retarget(layout.link, layout.ssd_target)

    log.info("promote.ok", infohash=infohash, instances=sorted({layout.instance for layout in layouts}), bytes=total)
    return total


def demote(
    layouts: list[TorrentLayout],
    *,
    dry_run: bool = False,
    extra_bulk_targets: dict[str, str] | None = None,
) -> int:
    """Demote a logical torrent: retarget all symlinks to bulk, drop SSD copy.

    ``extra_bulk_targets`` is the persisted ``{link: bulk}`` map of the
    torrent. Links in it that are not among ``layouts`` but still resolve
    into this torrent's SSD dir are retargeted too before the ``rm``:
    otherwise removing the dir would leave them dangling with their mapping
    gone (the tier row is reset to cold right after).

    Before touching anything the SSD dir and every bulk file are checked
    (:func:`~qbittorrent_seed_cache.safety.check_reclaim`) and every
    retarget is validated; on any failure :class:`ReclaimRefused` is raised
    and nothing — no link, no SSD file — is changed.
    """
    if not layouts:
        return 0
    infohash = _check_single_infohash(layouts)
    ssd_root = _ssd_root(layouts[0])
    ssd_cache_dir = ssd_root.parent

    covered = {str(layout.link) for layout in layouts}
    extras: dict[str, str] = {}
    for link_str, bulk_str in (extra_bulk_targets or {}).items():
        link = Path(link_str)
        if link_str in covered or not link.is_symlink():
            continue
        if not _resolves_under(link, ssd_root):
            continue
        extras[link_str] = bulk_str

    # Everything we know about where the bulk copies are: the live layouts
    # plus the whole persisted map. All of it must check out.
    known = dict(extra_bulk_targets or {})
    known.update(bulk_targets_of(layouts))
    problems = check_reclaim(ssd_root, known, ssd_cache_dir)
    if problems:
        raise ReclaimRefused(infohash, problems)
    retargets = {str(layout.link): str(layout.bulk_target) for layout in layouts}
    retargets.update(extras)
    plan = _plan_bulk_retargets(infohash, retargets, ssd_cache_dir)

    freed = 0
    # Sum the unique SSD bytes (one copy per (infohash, rel file)).
    seen: set[Path] = set()
    for layout in layouts:
        if layout.ssd_target in seen:
            continue
        seen.add(layout.ssd_target)
        if layout.ssd_target.exists():
            freed += layout.ssd_target.stat().st_size

    instance_of = {str(layout.link): layout.instance for layout in layouts}
    for link, rel, bulk_str in plan:
        log.info(
            "demote.retarget" if str(link) in instance_of else "demote.retarget_extra",
            instance=instance_of.get(str(link)),
            infohash=infohash,
            link=str(link),
            bulk=bulk_str,
            dry_run=dry_run,
        )
        if not dry_run:
            atomic_retarget(link, rel, forbid_under=ssd_cache_dir)

    log.info("demote.rm_ssd", infohash=infohash, ssd_root=str(ssd_root), bytes=freed, dry_run=dry_run)
    if not dry_run:
        remove_tree(ssd_root)

    log.info("demote.ok", infohash=infohash, instances=sorted({layout.instance for layout in layouts}), bytes=freed)
    return freed
