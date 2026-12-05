"""Pre-flight check run before any ``<ssd_cache_dir>/<infohash>/`` is removed.

The design assumes the SSD is a disposable cache: every file in it is a
*copy* of a real file in the bulk filesystem. That assumption is what makes
``rm -rf <ssd_dir>`` safe — and on 2026-12-05 it did not hold. A Sonarr
"copy" import of two hot torrents had turned the media-library entries into
symlinks *into the SSD* (and the persisted bulk path of one of them pointed
at a different episode), so the SSD held the only copy of two files. A
reclaim retargeted the torrents' links at those "bulk" paths and deleted the
SSD dir: both files were lost.

So before *any* reclaim (orphan cleanup, filesystem-orphan reclaim, demote,
displacement) we verify, for every link that is about to be retargeted and
every payload file that is about to be deleted:

* the bulk path is a **regular file** — not a symlink (let alone one that
  resolves into the SSD cache), not a directory, not missing;
* it does not resolve into the SSD cache through a symlinked parent and is
  not the SSD copy itself (same inode);
* it has **the same size** as the SSD copy it stands for;
* every payload file in the SSD dir is covered by at least one mapping.

One failed check refuses the whole reclaim: no retarget, no deletion. The
caller reports it (``ssd.reclaim_refused`` at error level + anomaly marker)
and the data stays on the SSD for an operator to look at.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath

from . import recovery
from .symlinks import PARTIAL_SUFFIX

# Reasons (stable strings: they end up in logs and in the anomaly marker).
BULK_MISSING = "bulk_missing"
BULK_UNREADABLE = "bulk_unreadable"
BULK_IS_SYMLINK = "bulk_is_symlink"
BULK_IS_SYMLINK_INTO_SSD = "bulk_is_symlink_into_ssd"
BULK_NOT_REGULAR = "bulk_not_regular_file"
BULK_INSIDE_SSD = "bulk_resolves_inside_ssd"
BULK_IS_SSD_COPY = "bulk_is_the_ssd_copy"
BULK_SIZE_MISMATCH = "bulk_size_mismatch"
NO_MAPPING = "ssd_file_without_mapping"
RETARGET_UNSAFE = "retarget_unsafe"


@dataclass(frozen=True, slots=True)
class Problem:
    """One failed check. ``describe()`` is what logs and the marker show."""

    reason: str
    ssd_file: str | None = None
    link: str | None = None
    bulk: str | None = None
    detail: str = ""

    def describe(self) -> str:
        parts = [self.reason]
        if self.bulk is not None:
            parts.append(f"bulk={self.bulk}")
        if self.ssd_file is not None:
            parts.append(f"ssd={self.ssd_file}")
        if self.link is not None:
            parts.append(f"link={self.link}")
        if self.detail:
            parts.append(self.detail)
        return " ".join(parts)


class ReclaimRefused(Exception):
    """A reclaim was refused before touching anything (see :func:`check_reclaim`)."""

    def __init__(self, infohash: str, problems: list[Problem]) -> None:
        self.infohash = infohash
        self.problems = problems
        super().__init__(
            f"refusing to reclaim SSD copy of {infohash}: "
            + "; ".join(p.describe() for p in problems)
        )


def _is_under(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
    except ValueError:
        return False
    return True


def _inside_ssd(p: Path, ssd_cache_dir: Path) -> bool:
    real = Path(os.path.realpath(p))
    return _is_under(real, Path(os.path.realpath(ssd_cache_dir))) or _is_under(
        real, ssd_cache_dir
    )


def payload_files(ssd_dir: Path) -> list[Path]:
    """Regular, non-empty data files in an SSD dir.

    Bookkeeping (sidecar, promotion intent) and partial copies of an
    interrupted promotion are excluded: a partial file is by construction
    incomplete, so it is never anybody's only usable copy.
    """
    out: list[Path] = []
    if not ssd_dir.is_dir():
        return out
    for root, _dirs, files in os.walk(ssd_dir):
        for name in files:
            if name in recovery.INTERNAL_NAMES:
                continue
            if name.endswith(PARTIAL_SUFFIX) or name.endswith(PARTIAL_SUFFIX + ".json"):
                continue
            full = Path(root) / name
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                out.append(full)
    return sorted(out)


def check_bulk(
    bulk: Path,
    ssd_cache_dir: Path,
    *,
    ssd_copy: os.stat_result | None = None,
) -> tuple[str, str] | None:
    """``(reason, detail)`` if ``bulk`` cannot stand in for ``ssd_copy``, else ``None``."""
    try:
        st = os.lstat(bulk)
    except FileNotFoundError:
        return BULK_MISSING, ""
    except OSError as exc:
        return BULK_UNREADABLE, str(exc)
    if stat.S_ISLNK(st.st_mode):
        target = os.readlink(bulk)
        if _inside_ssd(bulk, ssd_cache_dir):
            return BULK_IS_SYMLINK_INTO_SSD, f"-> {target}"
        return BULK_IS_SYMLINK, f"-> {target}"
    if not stat.S_ISREG(st.st_mode):
        return BULK_NOT_REGULAR, ""
    if _inside_ssd(bulk, ssd_cache_dir):
        return BULK_INSIDE_SSD, f"realpath={os.path.realpath(bulk)}"
    if ssd_copy is not None:
        if (st.st_dev, st.st_ino) == (ssd_copy.st_dev, ssd_copy.st_ino):
            return BULK_IS_SSD_COPY, ""
        if st.st_size != ssd_copy.st_size:
            return BULK_SIZE_MISMATCH, f"bulk_bytes={st.st_size} ssd_bytes={ssd_copy.st_size}"
    return None


def _covers(link: str, rel: PurePath) -> bool:
    """True if ``link`` is ``<save_path>/<rel>`` — i.e. the SSD file ``rel`` is its copy.

    Promotion lays out the SSD copy as ``<ssd>/<infohash>/<rel>`` where
    ``rel`` is the file's path inside the torrent, and the link is
    ``<save_path>/<rel>``; matching on the trailing path components ties
    the two together even when the link no longer resolves into the SSD.
    """
    parts = PurePath(link).parts
    return len(parts) >= len(rel.parts) and parts[-len(rel.parts):] == rel.parts


def check_reclaim(
    ssd_dir: Path, bulk_targets: Mapping[str, str], ssd_cache_dir: Path
) -> list[Problem]:
    """Every reason not to retarget ``bulk_targets`` and ``rm -rf ssd_dir``.

    An empty list means: each link's bulk is a regular file outside the SSD
    with the size of its SSD copy, and every payload file in ``ssd_dir`` has
    such a bulk — deleting the dir loses nothing.
    """
    problems: list[Problem] = []
    files = {f.relative_to(ssd_dir): f for f in payload_files(ssd_dir)}
    matched: set[PurePath] = set()
    for link, bulk in sorted(bulk_targets.items()):
        rels = [rel for rel in files if _covers(link, rel)]
        rel = max(rels, key=lambda r: len(r.parts)) if rels else None
        ssd_file = files[rel] if rel is not None else None
        ssd_copy: os.stat_result | None = None
        if rel is not None and ssd_file is not None:
            matched.add(rel)
            try:
                ssd_copy = os.stat(ssd_file)
            except OSError:
                ssd_copy = None
        failure = check_bulk(Path(bulk), ssd_cache_dir, ssd_copy=ssd_copy)
        if failure is not None:
            reason, detail = failure
            problems.append(
                Problem(
                    reason=reason,
                    ssd_file=str(ssd_file) if ssd_file is not None else None,
                    link=link,
                    bulk=bulk,
                    detail=detail,
                )
            )
    for rel, ssd_file in sorted(files.items()):
        if rel not in matched:
            problems.append(Problem(reason=NO_MAPPING, ssd_file=str(ssd_file)))
    return problems
