import io
import tarfile

import pytest

from execution_kit import archive


def _files(tmp_path):
    (tmp_path / "a.txt").write_text("alpha")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("beta")
    return {"a.txt": tmp_path / "a.txt", "sub/b.txt": tmp_path / "sub" / "b.txt"}


def test_packing_the_same_files_gives_the_same_bytes(tmp_path):
    files = _files(tmp_path)
    assert archive.pack(files) == archive.pack(dict(reversed(files.items())))


def test_unpack_returns_the_digest_of_every_file_written(tmp_path):
    data = archive.pack(_files(tmp_path))
    written = archive.unpack(data, tmp_path / "out")
    assert written == {"a.txt": archive.digest(b"alpha"), "sub/b.txt": archive.digest(b"beta")}
    assert (tmp_path / "out" / "sub" / "b.txt").read_text() == "beta"


def test_unpack_reads_from_a_file_as_well_as_from_bytes(tmp_path):
    spool = tmp_path / "spool"
    spool.write_bytes(archive.pack(_files(tmp_path)))
    assert set(archive.unpack(spool, tmp_path / "out")) == {"a.txt", "sub/b.txt"}


def _tar(member: tarfile.TarInfo, data: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize("name", ["../escape.txt", "/etc/passwd", "a/../../b"])
def test_a_member_that_would_leave_the_target_is_refused(tmp_path, name):
    with pytest.raises(archive.ArchiveError):
        archive.unpack(_tar(tarfile.TarInfo(name), b"x"), tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


def test_a_link_is_refused_not_skipped(tmp_path):
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    with pytest.raises(archive.ArchiveError, match="not a regular file"):
        archive.unpack(_tar(link), tmp_path / "out")


def test_a_symlinked_directory_does_not_redirect_a_write(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "sub").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(archive.ArchiveError, match="outside"):
        archive.unpack(_tar(tarfile.TarInfo("sub/x.txt"), b"x"), out)


def test_something_that_is_not_an_archive_is_an_archive_error(tmp_path):
    with pytest.raises(archive.ArchiveError, match="not a usable tar.gz"):
        archive.unpack(b"plain text", tmp_path)
