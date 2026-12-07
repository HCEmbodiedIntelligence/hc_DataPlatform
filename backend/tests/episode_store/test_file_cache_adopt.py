import hashlib

from hc_data_platform.episode_store.files import VerifiedFileCache
from hc_data_platform.episode_store.models import FileEntry


def test_adopted_commit_file_is_read_without_download(tmp_path):
    source = tmp_path / "package" / "videos" / "head.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video bytes")
    entry = FileEntry(path="videos/head.mp4", size=11, sha256=hashlib.sha256(b"video bytes").hexdigest(),
                      media_type="video/mp4")
    cache = VerifiedFileCache(tmp_path / "cache", capacity_bytes=64)

    class NoDownload:
        def read_chunks(self, key):
            raise AssertionError("adopted file must not be downloaded")

    cache.adopt(source, entry)
    source.unlink()
    with cache.file(NoDownload(), "prefix/videos/head.mp4", entry) as path:
        assert path.read_bytes() == b"video bytes"
    cache.close()


def test_no_retention_releases_verified_reads_even_on_error(tmp_path):
    from types import SimpleNamespace
    import pytest
    from hc_data_platform.episode_store.errors import PackageConflict
    body = b"verified"
    entry = FileEntry(path="data.parquet", media_type="application/parquet", size=len(body), sha256=hashlib.sha256(body).hexdigest())
    storage = SimpleNamespace(read_chunks=lambda key: [body])
    cache = VerifiedFileCache(tmp_path, capacity_bytes=0)
    with cache.file(storage, "key", entry) as outer:
        assert outer.read_bytes() == body
        with cache.file(storage, "key", entry) as inner:
            assert inner != outer and inner.read_bytes() == body
        assert outer.exists() and not inner.exists()
    assert not outer.exists() and not cache.entries
    source = tmp_path / "new"
    source.write_bytes(body)
    cache.adopt(source, entry)
    assert not cache.entries
    storage.read_chunks = lambda key: [b"corrupt!"]
    with pytest.raises(PackageConflict):
        with cache.file(storage, "key", entry):
            pass
    assert not list(cache.root.glob("*/" + entry.sha256))
    cache.close()
