"""The bytes of an input or output buffer: a tar.gz of files, or one file.

A buffer is one stream of bytes with no name and no structure, so several files
travel as one archive. Packing is deterministic — sorted members, no owner, no
timestamps — so the same files give the same digest, and a record's digest of
an input buffer means something.

Unpacking refuses anything that could land outside the target: an absolute
name, a `..`, a link, a device. The archive comes from the other side of a
network service; it is data, and data does not choose where it is written.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import shutil
import tarfile
from pathlib import Path, PurePosixPath


class ArchiveError(ValueError):
    pass


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def safe_name(name: str) -> PurePosixPath:
    pure = PurePosixPath(name)
    if not name or pure.is_absolute() or ".." in pure.parts or not pure.parts:
        raise ArchiveError(f"refused name {name!r}: it would land outside the target")
    return pure


def pack(entries: dict[str, Path]) -> bytes:
    """A tar.gz of each file of *entries* (member name -> file on disk)."""
    buf = io.BytesIO()
    # The gzip header carries a timestamp and a file name: both fixed, or two
    # packs of the same files would differ.
    with gzip.GzipFile(fileobj=buf, mode="wb", filename="", mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, path in sorted(entries.items()):
            safe_name(name)
            if not path.is_file() or path.is_symlink():
                raise ArchiveError(f"{path}: not a regular file")
            info = tarfile.TarInfo(name)
            info.size = path.stat().st_size
            info.mode = 0o644
            with path.open("rb") as f:
                tar.addfile(info, f)
    return buf.getvalue()


def members(data: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return [m.name for m in tar.getmembers() if m.isfile()]


def unpack(source: bytes | Path, target: Path) -> dict[str, str]:
    """Write the regular files of a tar.gz under *target*: member name -> digest.

    *source* is the archive's bytes, or a file holding them: an output is
    streamed to disk first, so its size is bounded by the disk and not by memory.

    Anything that is not a regular file or a directory is refused, not skipped,
    so a hostile archive fails loudly. A directory symlinked inside *target*
    does not get to redirect a write: every destination must resolve inside it.
    """
    root = target.resolve()
    root.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    try:
        tar = (tarfile.open(name=str(source), mode="r:gz") if isinstance(source, Path)
               else tarfile.open(fileobj=io.BytesIO(source), mode="r:gz"))
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise ArchiveError(f"not a usable tar.gz: {exc}") from exc
    with tar:
        for member in tar.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise ArchiveError(f"refused member {member.name!r}: not a regular file")
            name = safe_name(member.name)
            dest = (root / name).resolve()
            if not dest.is_relative_to(root):
                raise ArchiveError(f"refused member {member.name!r}: outside {root}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                continue
            h = hashlib.sha256()
            with dest.open("wb") as out:
                while chunk := source.read(1 << 20):
                    h.update(chunk)
                    out.write(chunk)
            written[name.as_posix()] = "sha256:" + h.hexdigest()
    return written


def write_single(source: bytes | Path, target: Path, name: str) -> dict[str, str]:
    """An output that is one file, not an archive: written as *name*."""
    pure = safe_name(name)
    root = target.resolve()
    dest = (root / pure).resolve()
    if not dest.is_relative_to(root):
        raise ArchiveError(f"refused name {name!r}: outside {root}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(source, Path):
        shutil.copyfile(source, dest)
    else:
        dest.write_bytes(source)
    return {pure.as_posix(): file_digest(dest)}
