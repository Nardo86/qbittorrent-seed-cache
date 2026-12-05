"""Incident 2026-12-05: two live torrents lost their only copy.

What happened (UTC):
  18:17:04  Sonarr ManualImport (mode "copy") of two hot torrents, E03/E08,
            from /data/torrents/... — each a symlink into the SSD cache.
            Sonarr created the library entries (S02E03, S02E08) as symlinks
            to the same absolute SSD path. The post-import custom script then
            ran `ln -srf <library file> <torrent path>`: GNU `ln -r`
            canonicalises the target *through* the library symlink, so the
            torrent link became `../../../docker/storage/seed-cache/<ih>/X.mkv`
            — relative to Sonarr's view (/data/torrents/SerieTV, three levels
            below /). qB mounts the bulk at /data too, so it kept seeding.
  18:17:27  The daemon sees the same link from /mnt/media/storage/torrents/
            SerieTV, where three levels up is /mnt/media: the link resolves to
            /mnt/media/docker/storage/... (nonexistent), not into the SSD.
            resolve(): target outside managed_paths → resolve.skip_file_unmanaged
            → no layouts → torrent skipped (resolved 147 → 145, snapshots 222).
            ssd_links(): not into the SSD either → not "referenced".
  18:17:29  _cleanup_orphans() was fed the *resolved* hashes, so both live
            torrents looked like orphans: retarget_to_bulk() pointed E03 at
            S02E03 (a symlink into the SSD) and E08 at the persisted "bulk"
            S02E02 (another episode, different size), then remove_tree().

These tests rebuild that state and check that (1) the bulk state alone does
not make resolve() skip a torrent, (2) the post-import rewrite does, and
(3) neither a live-but-unresolved torrent nor a really-removed one loses its
SSD copy any more.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from qbittorrent_seed_cache import recovery
from qbittorrent_seed_cache.daemon import DaemonRuntime, _tick
from qbittorrent_seed_cache.qbit_client import TorrentInfo
from qbittorrent_seed_cache.resolver import resolve, ssd_links
from qbittorrent_seed_cache.state import StateStore

from .test_tick_integration import make_config, make_dirs, make_fake_client

QB_SAVE = "/data/torrents/SerieTV"  # what qB (and Sonarr) see
MB = 1024 * 1024


@dataclass
class Ep:
    ih: str
    name: str
    size: int
    mapped_bulk: Path  # the (wrong) bulk persisted in state.db + sidecar
    library: Path  # where Sonarr imports it
    link: Path
    ssd_file: Path


class Scene:
    """The production layout, scaled down. Container /data == host <storage>."""

    def __init__(self, tmp_path: Path) -> None:
        self.bulk_root, self.ssd = make_dirs(tmp_path)
        self.storage = self.bulk_root / "storage"
        self.save = self.storage / "torrents" / "SerieTV"
        self.save.mkdir(parents=True)
        self.season = self.storage / "SerieTV" / "Show (2024)" / "Season 2"
        self.season.mkdir(parents=True)
        # A real, unrelated library episode (E08's wrong mapping points here).
        self.s02e02 = self.season / "Show - S02E02.mkv"
        self.s02e02.write_bytes(b"2" * 250)
        self.e03 = self._hot("IH03", "Show.S01E03.mkv", 300, self.season / "Show - S02E03.mkv",
                             self.season / "Show - S02E03.mkv")  # mapped path did not exist (b)
        self.e08 = self._hot("IH08", "Show.S01E08.mkv", 200, self.s02e02,
                             self.season / "Show - S02E08.mkv")  # mapped to other episode (c)

    def _hot(self, ih: str, name: str, size: int, mapped: Path, library: Path) -> Ep:
        ssd_file = self.ssd / ih / name
        ssd_file.parent.mkdir(parents=True)
        ssd_file.write_bytes(ih[-1].encode() * size)  # the ONLY copy
        link = self.save / name
        os.symlink(ssd_file, link)  # hot: absolute link into the SSD
        recovery.write_meta(self.ssd, infohash=ih, since_ts=1, ssd_bytes=size,
                            bulk_targets={str(link): str(mapped)})
        return Ep(ih, name, size, mapped, library, link, ssd_file)

    @property
    def eps(self) -> tuple[Ep, Ep]:
        return self.e03, self.e08

    def torrent(self, ep: Ep) -> TorrentInfo:
        return TorrentInfo(
            hash=ep.ih, name=ep.name, save_path=QB_SAVE, content_path=f"{QB_SAVE}/{ep.name}",
            size=ep.size, upspeed=0, uploaded_session=400 * MB,
            last_activity=int(time.time()), state="stalledUP",
        )

    def files(self, ep: Ep) -> list[dict[str, Any]]:
        return [{"name": ep.name, "size": ep.size}]

    def sonarr_copy_import(self) -> None:
        """Step 2: library entries become symlinks to the same SSD path, and
        post-import.sh rewrites the torrent link with `ln -sr`, as computed
        inside the Sonarr container (/data/torrents/SerieTV)."""
        for ep in self.eps:
            os.symlink(os.readlink(ep.link), ep.library)
            rewritten = os.path.relpath(ep.ssd_file, QB_SAVE)
            assert rewritten.startswith("../../../")
            os.unlink(ep.link)
            os.symlink(rewritten, ep.link)

    def store_with_hot_rows(self, config: Any) -> StateStore:
        store = StateStore(config.state_db)
        day_ago = int(time.time()) - 86_400
        for ep in self.eps:
            store.set_tier(infohash=ep.ih, tier="hot", since_ts=1, ssd_bytes=ep.size,
                           bulk_targets={str(ep.link): str(ep.mapped_bulk)})
            # Busy torrents: never demoted by score.
            store.record(instance="qb1", infohash=ep.ih, ts=day_ago,
                         uploaded_session=0, upspeed=0)
        return store

    def assert_ssd_intact(self) -> None:
        for ep in self.eps:
            assert ep.ssd_file.read_bytes() == ep.ih[-1].encode() * ep.size


def _resolve(scene: Scene, ep: Ep, *, with_map: bool = True) -> Any:
    return resolve(
        instance="qb1",
        torrent=scene.torrent(ep),
        files=scene.files(ep),
        ssd_cache_dir=scene.ssd,
        path_map={"/data": str(scene.storage)},
        managed_paths=[scene.storage],
        hot_bulk_map={str(ep.link): str(ep.mapped_bulk)} if with_map else None,
    )


# --- point 1: why resolve() skipped them -------------------------------------


@pytest.mark.parametrize("case", ["a_symlink_into_ssd", "b_missing", "c_other_size"])
def test_bulk_state_alone_does_not_make_resolve_skip(tmp_path: Path, case: str) -> None:
    """Link → SSD, mapped bulk in any of the three bad states: resolve() still
    resolves (it only checks the bulk path lexically against managed_paths).
    So the bulk state was NOT what dropped the torrents at 18:17:27."""
    scene = Scene(tmp_path)
    ep = scene.e03
    if case == "a_symlink_into_ssd":
        os.symlink(ep.ssd_file, ep.mapped_bulk)
    elif case == "c_other_size":
        ep = scene.e08
    else:
        assert not ep.mapped_bulk.exists()

    r = _resolve(scene, ep)
    assert r is not None
    assert r.layouts[0].bulk_target == ep.mapped_bulk
    assert r.layouts[0].ssd_target == ep.ssd_file


def test_post_import_rewrite_is_what_made_resolve_skip(tmp_path: Path) -> None:
    """After the import, the torrent link is `../../../<ssd path>` (Sonarr's
    view). From the daemon's view it resolves under <bulk_root>/, outside the
    SSD and outside managed_paths → skip_file_unmanaged → None; and
    ssd_links() no longer sees it either. Only qB's torrent list still shows
    the torrent as alive."""
    scene = Scene(tmp_path)
    scene.sonarr_copy_import()
    for ep in scene.eps:
        real = Path(os.path.realpath(ep.link))
        assert not real.exists()
        assert real.is_relative_to(scene.bulk_root)
        assert not real.is_relative_to(scene.storage)
        assert not real.is_relative_to(scene.ssd)
        assert _resolve(scene, ep) is None
        assert ssd_links(torrent=scene.torrent(ep), files=scene.files(ep),
                         ssd_cache_dir=scene.ssd,
                         path_map={"/data": str(scene.storage)}) == []


@pytest.mark.skipif(shutil.which("ln") is None, reason="needs ln")
def test_gnu_ln_relative_canonicalises_through_a_library_symlink(tmp_path: Path) -> None:
    """The mechanism behind the rewrite: `ln -sr DST SRC` with DST a symlink
    produces a link relative to DST's *final* target, not to DST."""
    version = subprocess.run(["ln", "--version"], capture_output=True, text=True).stdout
    if "GNU coreutils" not in version:
        pytest.skip("GNU ln semantics")
    scene = Scene(tmp_path)
    ep = scene.e03
    os.symlink(os.readlink(ep.link), ep.library)  # what Sonarr's import left
    os.unlink(ep.link)
    subprocess.run(["ln", "-srf", str(ep.library), str(ep.link)], check=True)
    target = os.readlink(ep.link)
    assert target == os.path.relpath(ep.ssd_file, scene.save)  # straight to the SSD
    assert "Season 2" not in target


def test_post_import_script_refuses_a_symlinked_library_file(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "tools" / "post-import.sh"
    scene = Scene(tmp_path)
    ep = scene.e03
    os.symlink(ep.ssd_file, ep.library)
    before = os.readlink(ep.link)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "sonarr_eventtype": "Download",
        "sonarr_episodefile_sourcepath": str(ep.link),
        "sonarr_episodefile_path": str(ep.library),
    }
    res = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    assert res.returncode == 1
    assert "not a real file" in res.stdout
    assert os.readlink(ep.link) == before  # torrent link untouched


# --- regression: the SSD copy survives -----------------------------------------


async def test_live_but_unresolved_torrents_keep_their_ssd_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The incident tick, replayed: both torrents are alive in qB but
    unresolvable. Before the fix: orphan.cleanup → retarget → rm -rf."""
    scene = Scene(tmp_path)
    scene.sonarr_copy_import()
    rewritten = {ep.ih: os.readlink(ep.link) for ep in scene.eps}
    data = {"qb1": {"torrents": [scene.torrent(ep) for ep in scene.eps],
                    "files": {ep.ih: scene.files(ep) for ep in scene.eps}}}
    monkeypatch.setattr("qbittorrent_seed_cache.daemon.QbitClient", make_fake_client(data))
    config = make_config(tmp_path, bulk_root=scene.bulk_root, ssd=scene.ssd,
                         instance_names=["qb1"])
    store = scene.store_with_hot_rows(config)
    try:
        with capture_logs() as logs:
            await _tick(config, store)
        events = [e["event"] for e in logs]
        assert "orphan.cleanup" not in events
        assert "retarget_to_bulk" not in events
        scene.assert_ssd_intact()
        for ep in scene.eps:
            assert os.readlink(ep.link) == rewritten[ep.ih]  # not retargeted
            row = store.get_tier(infohash=ep.ih)
            assert row is not None and row.tier == "hot"
            assert recovery.read_meta(scene.ssd, ep.ih) is not None
    finally:
        store.close()


async def test_removed_torrents_with_unverifiable_bulk_are_refused_and_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same disk state, but the torrents really are gone from qB: a genuine
    orphan. The safety check still refuses — E03's bulk is a symlink into the
    SSD, E08's is another file of a different size — so nothing is
    retargeted or deleted, the marker lists both and the refusal is logged
    at error level."""
    scene = Scene(tmp_path)
    scene.sonarr_copy_import()
    rewritten = {ep.ih: os.readlink(ep.link) for ep in scene.eps}
    monkeypatch.setattr(
        "qbittorrent_seed_cache.daemon.QbitClient",
        make_fake_client({"qb1": {"torrents": [], "files": {}}}),
    )
    config = make_config(tmp_path, bulk_root=scene.bulk_root, ssd=scene.ssd,
                         instance_names=["qb1"])
    store = scene.store_with_hot_rows(config)
    rt = DaemonRuntime.for_config(config)
    try:
        with capture_logs() as logs:
            await _tick(config, store, rt)
        scene.assert_ssd_intact()
        for ep in scene.eps:
            assert os.readlink(ep.link) == rewritten[ep.ih]
            assert store.get_tier(infohash=ep.ih) is not None
        assert "retarget_to_bulk" not in [e["event"] for e in logs]

        refused = {e["infohash"]: e for e in logs if e["event"] == "ssd.reclaim_refused"}
        assert set(refused) == {"IH03", "IH08"}
        assert all(e["log_level"] == "error" and e["context"] == "orphan"
                   for e in refused.values())
        assert refused["IH03"]["problems"][0].startswith("bulk_is_symlink_into_ssd")
        assert refused["IH08"]["problems"][0].startswith("bulk_size_mismatch")

        marker = recovery.read_anomaly(scene.ssd)
        assert marker is not None
        assert "2 SSD dir(s) NOT reclaimed" in marker
        assert "IH03\torphan\tbulk_is_symlink_into_ssd" in marker
        assert "IH08\torphan\tbulk_size_mismatch" in marker

        # Rate-limited: the same refusal on the next tick is not another error.
        with capture_logs() as logs2:
            await _tick(config, store, rt)
        assert not [e for e in logs2
                    if e["event"] == "ssd.reclaim_refused" and e["log_level"] == "error"]
        scene.assert_ssd_intact()

        # Operator fixes E03 (real file in the library instead of the symlink):
        # the next tick reclaims it normally. E08's mapping still points at
        # another episode, so it stays refused and flagged.
        lib = scene.e03.mapped_bulk
        lib.unlink()
        shutil.copyfile(scene.e03.ssd_file, lib)
        await _tick(config, store, rt)
        assert not (scene.ssd / "IH03").exists()
        assert scene.e03.link.read_bytes() == b"3" * 300
        assert scene.e08.ssd_file.read_bytes() == b"8" * 200
        marker = recovery.read_anomaly(scene.ssd)
        assert marker is not None and "IH03" not in marker and "IH08" in marker
    finally:
        store.close()
