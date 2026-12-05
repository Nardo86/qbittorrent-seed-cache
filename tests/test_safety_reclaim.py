"""Defence in depth before any SSD dir is reclaimed (incident 2026-12-05).

Unit tests for:
  * ``symlinks.resolve_path`` / ``check_retarget`` / ``atomic_retarget``:
    never create a link that resolves (even via other links) into the SSD
    being freed, never create a cycle;
  * ``safety.check_reclaim``: the bulk copy of every SSD file must be a
    regular file, outside the SSD, existing, with the same size;
  * ``retarget_to_bulk`` / ``demote``: all-or-nothing, nothing touched on refusal;
  * ``daemon._cleanup_orphans`` / ``_cleanup_fs_orphans``: orphan = absent
    from every qB torrent list (not from the resolved subset) and not
    referenced by a live symlink, and still subject to the safety check.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from qbittorrent_seed_cache import recovery
from qbittorrent_seed_cache.daemon import _cleanup_fs_orphans, _cleanup_orphans, _tick
from qbittorrent_seed_cache.mover import TorrentLayout, demote, promote, retarget_to_bulk
from qbittorrent_seed_cache.safety import (
    BULK_INSIDE_SSD,
    BULK_IS_SSD_COPY,
    BULK_IS_SYMLINK,
    BULK_IS_SYMLINK_INTO_SSD,
    BULK_MISSING,
    BULK_NOT_REGULAR,
    BULK_SIZE_MISMATCH,
    NO_MAPPING,
    RETARGET_UNSAFE,
    ReclaimRefused,
    check_reclaim,
)
from qbittorrent_seed_cache.state import StateStore
from qbittorrent_seed_cache.symlinks import (
    SymlinkLoop,
    UnsafeRetarget,
    atomic_retarget,
    check_retarget,
    resolve_path,
)

from .test_tick_integration import make_config, make_dirs, make_fake_client

# --- fixture -----------------------------------------------------------------


class Hot:
    """One hot single-file torrent: bulk file, SSD copy, link → SSD."""

    def __init__(self, tmp_path: Path, ih: str = "IH", size: int = 100) -> None:
        self.bulk_root, self.ssd = make_dirs(tmp_path)
        self.storage = self.bulk_root / "storage"
        self.bulk = self.storage / "Films" / ih / "m.mkv"
        self.bulk.parent.mkdir(parents=True)
        self.bulk.write_bytes(b"b" * size)
        self.ssd_file = self.ssd / ih / "m.mkv"
        self.ssd_file.parent.mkdir(parents=True)
        self.ssd_file.write_bytes(b"b" * size)
        self.save = self.storage / "torrents" / f"rel-{ih}"
        self.save.mkdir(parents=True)
        self.link = self.save / "m.mkv"
        os.symlink(self.ssd_file, self.link)
        self.ih = ih

    @property
    def targets(self) -> dict[str, str]:
        return {str(self.link): str(self.bulk)}

    def layout(self) -> TorrentLayout:
        return TorrentLayout(
            instance="qb1", infohash=self.ih, link=self.link,
            bulk_target=self.bulk, ssd_target=self.ssd_file,
        )

    def make_bulk_symlink_into_ssd(self) -> None:  # case (a)
        self.bulk.unlink()
        os.symlink(self.ssd_file, self.bulk)

    def make_bulk_missing(self) -> None:  # case (b)
        self.bulk.unlink()

    def make_bulk_other_size(self) -> None:  # case (c)
        self.bulk.write_bytes(b"other episode" * 3)


def _reasons(problems: list[Any]) -> list[str]:
    return [p.reason for p in problems]


def _unchanged(h: Hot) -> None:
    """Nothing was touched: link still → SSD, SSD copy intact."""
    assert Path(os.readlink(h.link)) == h.ssd_file
    assert h.ssd_file.read_bytes()[:1] == b"b"


# --- resolve_path / check_retarget / atomic_retarget -------------------------


def test_resolve_path_follows_chain_and_override(tmp_path: Path) -> None:
    (tmp_path / "real").write_text("x")
    os.symlink("real", tmp_path / "a")
    os.symlink(tmp_path / "a", tmp_path / "b")
    assert resolve_path(tmp_path / "b") == Path(os.path.realpath(tmp_path / "real"))
    # Dangling: resolved lexically past the missing component.
    os.symlink("nope/deeper", tmp_path / "d")
    assert resolve_path(tmp_path / "d") == Path(os.path.realpath(tmp_path)) / "nope" / "deeper"
    # Override: "what if b pointed at x?" without touching the fs.
    key = Path(os.path.realpath(tmp_path)) / "b"
    assert resolve_path(key, override={key: Path("x")}) == key.parent / "x"


def test_resolve_path_detects_loop(tmp_path: Path) -> None:
    os.symlink("q", tmp_path / "p")
    os.symlink("p", tmp_path / "q")
    with pytest.raises(SymlinkLoop):
        resolve_path(tmp_path / "p")


def test_retarget_into_ssd_refused_directly_and_through_a_library_link(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    assert check_retarget(h.link, h.ssd_file, forbid_under=h.ssd) == "resolves_into_ssd"
    # The incident shape: "bulk" is a library symlink into the SSD.
    h.make_bulk_symlink_into_ssd()
    rel = Path(os.path.relpath(h.bulk, h.link.parent))
    assert check_retarget(h.link, rel, forbid_under=h.ssd) == "resolves_into_ssd"
    with pytest.raises(UnsafeRetarget):
        atomic_retarget(h.link, rel, forbid_under=h.ssd)
    _unchanged(h)


def test_retarget_that_would_create_a_cycle_is_refused(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    # The "bulk" is a symlink back to the torrent link itself.
    h.bulk.unlink()
    os.symlink(h.link, h.bulk)
    rel = Path(os.path.relpath(h.bulk, h.link.parent))
    assert check_retarget(h.link, rel) == "symlink_cycle"
    with pytest.raises(UnsafeRetarget):
        atomic_retarget(h.link, rel)
    # A link pointing at itself.
    assert check_retarget(h.link, Path(h.link.name)) == "symlink_cycle"
    _unchanged(h)


def test_retarget_to_real_bulk_is_allowed(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    rel = Path(os.path.relpath(h.bulk, h.link.parent))
    assert check_retarget(h.link, rel, forbid_under=h.ssd) is None
    atomic_retarget(h.link, rel, forbid_under=h.ssd)
    assert h.link.resolve() == h.bulk.resolve()


def test_promote_still_retargets_into_the_ssd(tmp_path: Path) -> None:
    """Promotion is the one place that *must* point links into the SSD."""
    h = Hot(tmp_path)
    os.unlink(h.link)
    os.symlink(os.path.relpath(h.bulk, h.save), h.link)
    h.ssd_file.unlink()
    promote([h.layout()], now_ts=1)
    assert Path(os.readlink(h.link)) == h.ssd_file
    # The intent marker is gone; the sidecar carries the mapping.
    assert recovery.read_meta(h.ssd, h.ih) is not None


# --- check_reclaim -----------------------------------------------------------


def test_check_reclaim_passes_for_a_healthy_copy(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    assert check_reclaim(h.ssd / h.ih, h.targets, h.ssd) == []


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        ("make_bulk_symlink_into_ssd", BULK_IS_SYMLINK_INTO_SSD),  # (a)
        ("make_bulk_missing", BULK_MISSING),  # (b)
        ("make_bulk_other_size", BULK_SIZE_MISMATCH),  # (c)
    ],
)
def test_check_reclaim_incident_cases(tmp_path: Path, mutate: str, reason: str) -> None:
    h = Hot(tmp_path)
    getattr(h, mutate)()
    problems = check_reclaim(h.ssd / h.ih, h.targets, h.ssd)
    assert _reasons(problems) == [reason]
    assert problems[0].ssd_file == str(h.ssd_file)
    assert problems[0].bulk == str(h.bulk)


def test_check_reclaim_rejects_any_bulk_that_is_not_a_regular_file(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    other = h.storage / "Films" / "other.mkv"
    other.write_bytes(b"b" * 100)  # same size, but the bulk is a link to it
    h.bulk.unlink()
    os.symlink(other, h.bulk)
    assert _reasons(check_reclaim(h.ssd / h.ih, h.targets, h.ssd)) == [BULK_IS_SYMLINK]

    h.bulk.unlink()
    h.bulk.mkdir()
    assert _reasons(check_reclaim(h.ssd / h.ih, h.targets, h.ssd)) == [BULK_NOT_REGULAR]


def test_check_reclaim_rejects_bulk_reached_through_a_symlinked_parent(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    lib = h.storage / "Lib"
    os.symlink(h.ssd / h.ih, lib)  # a library *directory* that is really the SSD dir
    targets = {str(h.link): str(lib / "m.mkv")}
    assert _reasons(check_reclaim(h.ssd / h.ih, targets, h.ssd)) == [BULK_INSIDE_SSD]


def test_check_reclaim_rejects_a_bulk_that_is_the_ssd_copy(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    h.bulk.unlink()
    os.link(h.ssd_file, h.bulk)  # same inode, e.g. via a bind mount
    assert _reasons(check_reclaim(h.ssd / h.ih, h.targets, h.ssd)) == [BULK_IS_SSD_COPY]


def test_check_reclaim_flags_payload_without_mapping_but_ignores_partials(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    (h.ssd / h.ih / "extra.mkv").write_bytes(b"z" * 10)
    (h.ssd / h.ih / ".big.mkv.qbsc-partial").write_bytes(b"p" * 10)
    (h.ssd / h.ih / ".big.mkv.qbsc-partial.json").write_text("{}")
    recovery.write_meta(h.ssd, infohash=h.ih, since_ts=1, ssd_bytes=100, bulk_targets=h.targets)
    problems = check_reclaim(h.ssd / h.ih, h.targets, h.ssd)
    assert _reasons(problems) == [NO_MAPPING]
    assert problems[0].ssd_file == str(h.ssd / h.ih / "extra.mkv")
    # No mapping at all for a dir with payload: refused.
    assert _reasons(check_reclaim(h.ssd / h.ih, {}, h.ssd)) == [NO_MAPPING, NO_MAPPING]


def test_check_reclaim_matches_ssd_file_by_relative_path_in_multi_file_torrents(
    tmp_path: Path,
) -> None:
    h = Hot(tmp_path)
    sub = h.ssd / h.ih / "Season 1"
    sub.mkdir()
    (sub / "m.mkv").write_bytes(b"s" * 7)  # same basename, different file
    bulk2 = h.storage / "Films" / "s1.mkv"
    bulk2.write_bytes(b"s" * 7)
    targets = {**h.targets, str(h.save / "Season 1" / "m.mkv"): str(bulk2)}
    assert check_reclaim(h.ssd / h.ih, targets, h.ssd) == []


# --- retarget_to_bulk / demote: all or nothing --------------------------------


def test_retarget_to_bulk_is_all_or_nothing(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    good_link = h.save / "good.mkv"
    os.symlink(h.ssd_file, good_link)
    h.make_bulk_symlink_into_ssd()
    targets = {str(good_link): str(h.storage / "Films" / "fine.mkv"), **h.targets}
    with pytest.raises(ReclaimRefused) as exc:
        retarget_to_bulk(h.ih, targets, ssd_cache_dir=h.ssd)
    assert _reasons(exc.value.problems) == [RETARGET_UNSAFE]
    assert Path(os.readlink(good_link)) == h.ssd_file  # untouched too
    _unchanged(h)


@pytest.mark.parametrize(
    "mutate", ["make_bulk_symlink_into_ssd", "make_bulk_missing", "make_bulk_other_size"]
)
def test_demote_refuses_and_touches_nothing(tmp_path: Path, mutate: str) -> None:
    h = Hot(tmp_path)
    getattr(h, mutate)()
    with pytest.raises(ReclaimRefused):
        demote([h.layout()], extra_bulk_targets=h.targets)
    _unchanged(h)


def test_demote_refuses_when_a_persisted_extra_link_has_a_bad_bulk(tmp_path: Path) -> None:
    h = Hot(tmp_path)
    other_link = h.storage / "torrents" / "rel-other" / "m.mkv"
    other_link.parent.mkdir(parents=True)
    os.symlink(h.ssd_file, other_link)
    missing = h.storage / "Films" / "gone.mkv"
    with pytest.raises(ReclaimRefused):
        demote([h.layout()], extra_bulk_targets={str(other_link): str(missing)})
    _unchanged(h)
    assert Path(os.readlink(other_link)) == h.ssd_file


# --- orphan rule -------------------------------------------------------------


def _orphan_setup(tmp_path: Path) -> tuple[Hot, Any, StateStore]:
    h = Hot(tmp_path)
    config = make_config(tmp_path, bulk_root=h.bulk_root, ssd=h.ssd, instance_names=["qb1"])
    store = StateStore(config.state_db)
    store.set_tier(infohash=h.ih, tier="hot", since_ts=1, ssd_bytes=100, bulk_targets=h.targets)
    recovery.write_meta(h.ssd, infohash=h.ih, since_ts=1, ssd_bytes=100, bulk_targets=h.targets)
    return h, config, store


def test_live_but_unresolved_torrent_is_not_an_orphan(tmp_path: Path) -> None:
    h, config, store = _orphan_setup(tmp_path)
    try:
        assert _cleanup_orphans({h.ih}, set(), config, store) == 0
        assert store.get_tier(infohash=h.ih) is not None
        _unchanged(h)
    finally:
        store.close()


def test_ssd_referenced_torrent_is_not_an_orphan(tmp_path: Path) -> None:
    h, config, store = _orphan_setup(tmp_path)
    try:
        assert _cleanup_orphans(set(), {h.ih}, config, store) == 0
        _unchanged(h)
    finally:
        store.close()


def test_true_orphan_with_verified_bulk_is_reclaimed(tmp_path: Path) -> None:
    h, config, store = _orphan_setup(tmp_path)
    try:
        assert _cleanup_orphans(set(), set(), config, store) == 1
        assert not (h.ssd / h.ih).exists()
        assert store.get_tier(infohash=h.ih) is None
        assert h.link.resolve() == h.bulk.resolve()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        ("make_bulk_symlink_into_ssd", BULK_IS_SYMLINK_INTO_SSD),
        ("make_bulk_missing", BULK_MISSING),
        ("make_bulk_other_size", BULK_SIZE_MISMATCH),
    ],
)
def test_true_orphan_with_bad_bulk_is_refused(tmp_path: Path, mutate: str, reason: str) -> None:
    h, config, store = _orphan_setup(tmp_path)
    getattr(h, mutate)()
    refused: dict[str, Any] = {}
    try:
        assert _cleanup_orphans(set(), set(), config, store, refused) == 0
        assert store.get_tier(infohash=h.ih) is not None
        _unchanged(h)
        assert refused[h.ih].context == "orphan"
        assert _reasons(list(refused[h.ih].problems)) == [reason]
    finally:
        store.close()


def test_fs_orphan_with_bad_bulk_is_refused(tmp_path: Path) -> None:
    h, config, store = _orphan_setup(tmp_path)
    store.delete_tier(infohash=h.ih)  # sidecar only
    os.unlink(h.link)  # nothing references the dir any more
    h.make_bulk_symlink_into_ssd()
    refused: dict[str, Any] = {}
    try:
        assert _cleanup_fs_orphans(config, store, set(), set(), int(time.time()), refused) == 0
        assert h.ssd_file.is_file()
        assert refused[h.ih].context == "fs_orphan"
    finally:
        store.close()


def test_abandoned_promotion_is_verified_through_its_intent(tmp_path: Path) -> None:
    """A dir left by a promotion that died after copying but before the
    sidecar: the intent's mapping lets the check verify (and reclaim) it."""
    h, config, store = _orphan_setup(tmp_path)
    store.delete_tier(infohash=h.ih)
    (h.ssd / h.ih / recovery.META_NAME).unlink()
    recovery.write_promotion_intent(h.ssd, infohash=h.ih, started_ts=1, bulk_targets=h.targets)
    os.unlink(h.link)
    try:
        assert _cleanup_fs_orphans(config, store, set(), set(), int(time.time())) == 1
        assert not (h.ssd / h.ih).exists()
    finally:
        store.close()


async def test_no_orphan_cleanup_when_an_instance_poll_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pre-existing poll_ok guard still holds: with qb2 down, a hot
    torrent absent from qb1 is not reclaimed (it may live on qb2)."""
    h = Hot(tmp_path)
    fake = make_fake_client({"qb1": {"torrents": [], "files": {}}})

    class _Down(fake):  # type: ignore[misc,valid-type]
        def __init__(self, *, name: str, **kw: Any) -> None:
            if name == "qb2":
                raise ConnectionError("qb2 down")
            super().__init__(name=name, **kw)

    monkeypatch.setattr("qbittorrent_seed_cache.daemon.QbitClient", _Down)
    config = make_config(tmp_path, bulk_root=h.bulk_root, ssd=h.ssd, instance_names=["qb1", "qb2"])
    store = StateStore(config.state_db)
    try:
        store.set_tier(infohash=h.ih, tier="hot", since_ts=1, ssd_bytes=100, bulk_targets=h.targets)
        await _tick(config, store)
        assert store.get_tier(infohash=h.ih) is not None
        _unchanged(h)
    finally:
        store.close()

