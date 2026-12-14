"""zip·tar 계열·단일 gz/bz2/xz·7z 압축을 메모리에서만 상한을 지키며 여는 어댑터."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import struct
import tarfile
import time
import zipfile
import zlib
from collections.abc import Callable
from typing import Protocol

import py7zr
from py7zr.exceptions import PasswordRequired
from py7zr.io import Py7zIO, WriterFactory

from mailmgr.features.attachments.adapters.sniff import sniff
from mailmgr.features.attachments.domain.archive_rules import (
    DEFAULT_LIMITS,
    ArchiveLimits,
    Listing,
    ListingStatus,
    MemberInfo,
    clean_path,
    is_ignored_path,
)

ARCHIVE_KINDS: frozenset[str] = frozenset({"zip", "tar", "gz", "bz2", "xz", "7z"})
ARCHIVE_OPENER_VERSION = 1

_CHUNK_BYTES = 65536


def _ratio_exceeded(uncompressed: int, compressed: int, limits: ArchiveLimits) -> bool:
    if uncompressed < limits.ratio_min_bytes:
        return False
    return uncompressed > max(compressed, 1) * limits.ratio


def _summarize_status(members: list[MemberInfo], *, truncated: bool) -> ListingStatus:
    if truncated:
        return "partial"
    if members and all(m.status == "encrypted" for m in members):
        return "encrypted"
    if any(m.status in {"encrypted", "too_large", "failed"} for m in members):
        return "partial"
    return "ok"


class _Readable(Protocol):
    def read(self, size: int = ..., /) -> bytes: ...


def _read_bounded(
    stream: _Readable,
    *,
    compressed_size: int,
    remaining_total: int,
    limits: ArchiveLimits,
    deadline: float,
    clock: Callable[[], float],
    stop: Callable[[], bool],
) -> tuple[str, bytes | None, int]:
    """스트림을 청크 단위로 읽으며 파일·합계·압축률·시간 상한을 넘는 순간 멈춘다."""
    buf = bytearray()
    total_read = 0
    while True:
        if stop() or clock() >= deadline:
            return "timeout", None, total_read
        chunk = stream.read(_CHUNK_BYTES)
        if not chunk:
            return "ok", bytes(buf), total_read
        total_read += len(chunk)
        if total_read > limits.member_bytes:
            return "too_large", None, total_read
        if total_read > remaining_total:
            return "total_exceeded", None, total_read
        if _ratio_exceeded(total_read, compressed_size, limits):
            return "too_large", None, total_read
        buf.extend(chunk)


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    """비트 11(UTF-8)이 없으면 cp949로 다시 읽고, 실패하면 cp437 그대로 둔다."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    try:
        return raw.decode("cp949")
    except UnicodeDecodeError:
        return info.filename


def _decode_tar_name(raw_name: str) -> str:
    """UTF-8(surrogateescape)에서 실패한 바이트는 cp949, 그것도 실패하면 cp437 대체."""
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in raw_name):
        return raw_name
    raw = raw_name.encode("utf-8", errors="surrogateescape")
    try:
        return raw.decode("cp949")
    except UnicodeDecodeError:
        return raw.decode("cp437", errors="replace")


def _gzip_original_name(data: bytes) -> str | None:
    """gzip 헤더의 FNAME 필드를 읽는다(없거나 깨지면 None)."""
    if len(data) < 10 or data[:2] != b"\x1f\x8b":
        return None
    flags = data[3]
    pos = 10
    if flags & 0x04:  # FEXTRA
        if pos + 2 > len(data):
            return None
        xlen = struct.unpack_from("<H", data, pos)[0]
        pos += 2 + xlen
    if flags & 0x08:  # FNAME
        end = data.find(b"\x00", pos)
        if end < 0 or end == pos:
            return None
        raw = data[pos:end]
        for encoding in ("utf-8", "cp949", "latin-1"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
    return None


def _strip_single_ext(filename: str | None, kind: str) -> str:
    if not filename:
        return "content"
    base = clean_path(filename).rsplit("/", 1)[-1]
    suffix = "." + kind
    if base.lower().endswith(suffix) and len(base) > len(suffix):
        return base[: -len(suffix)]
    return base or "content"


def _finalize_member(ordinal: int, path: str, payload: bytes) -> MemberInfo:
    if sniff(payload, path) in ARCHIVE_KINDS:
        return MemberInfo(ordinal, path, len(payload), "nested", None)
    return MemberInfo(ordinal, path, len(payload), "ok", payload)


def _open_zip(
    data: bytes,
    limits: ArchiveLimits,
    *,
    deadline: float,
    clock: Callable[[], float],
    stop: Callable[[], bool],
) -> Listing:
    members: list[MemberInfo] = []
    truncated = False
    total_read = 0
    total_exhausted = False
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            infos = zf.infolist()
            for info in infos:
                if info.is_dir():
                    continue
                raw_name = _decode_zip_name(info)
                if is_ignored_path(raw_name):
                    continue
                path = clean_path(raw_name)
                if not path:
                    continue
                if len(members) >= limits.members:
                    truncated = True
                    break
                if stop() or clock() >= deadline:
                    truncated = True
                    break
                ordinal = len(members)
                if info.flag_bits & 0x1:
                    members.append(MemberInfo(ordinal, path, info.file_size, "encrypted", None))
                    continue
                if total_exhausted:
                    members.append(MemberInfo(ordinal, path, info.file_size, "too_large", None))
                    continue
                try:
                    with zf.open(info, "r") as stream:
                        status, payload, read_bytes = _read_bounded(
                            stream,
                            compressed_size=info.compress_size,
                            remaining_total=limits.total_bytes - total_read,
                            limits=limits,
                            deadline=deadline,
                            clock=clock,
                            stop=stop,
                        )
                except (RuntimeError, zipfile.BadZipFile, zlib.error, OSError, EOFError):
                    members.append(MemberInfo(ordinal, path, info.file_size, "failed", None))
                    continue
                total_read += read_bytes
                if status == "timeout":
                    truncated = True
                    break
                if status == "total_exceeded":
                    truncated = True
                    total_exhausted = True
                    members.append(MemberInfo(ordinal, path, info.file_size, "too_large", None))
                    continue
                if status == "too_large" or payload is None:
                    members.append(MemberInfo(ordinal, path, info.file_size, "too_large", None))
                    continue
                members.append(_finalize_member(ordinal, path, payload))
    except (zipfile.BadZipFile, OSError, ValueError):
        return Listing("zip", "failed", [])
    return Listing("zip", _summarize_status(members, truncated=truncated), members)


def _open_tar(
    data: bytes,
    limits: ArchiveLimits,
    *,
    deadline: float,
    clock: Callable[[], float],
    stop: Callable[[], bool],
) -> Listing:
    members: list[MemberInfo] = []
    truncated = False
    total_read = 0
    total_exhausted = False
    archive_compressed = len(data)
    try:
        with tarfile.open(
            fileobj=io.BytesIO(data), mode="r|*", encoding="utf-8", errors="surrogateescape"
        ) as tf:
            for info in tf:
                # 링크·장치 파일·폴더는 넣지 않는다.
                if not info.isfile():
                    continue
                raw_name = _decode_tar_name(info.name)
                if is_ignored_path(raw_name):
                    continue
                path = clean_path(raw_name)
                if not path:
                    continue
                if len(members) >= limits.members:
                    truncated = True
                    break
                if stop() or clock() >= deadline:
                    truncated = True
                    break
                ordinal = len(members)
                if total_exhausted:
                    members.append(MemberInfo(ordinal, path, info.size, "too_large", None))
                    continue
                stream = tf.extractfile(info)
                if stream is None:
                    members.append(MemberInfo(ordinal, path, info.size, "failed", None))
                    continue
                try:
                    with stream:
                        status, payload, read_bytes = _read_bounded(
                            stream,
                            compressed_size=archive_compressed,
                            remaining_total=limits.total_bytes - total_read,
                            limits=limits,
                            deadline=deadline,
                            clock=clock,
                            stop=stop,
                        )
                except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError):
                    members.append(MemberInfo(ordinal, path, info.size, "failed", None))
                    continue
                total_read += read_bytes
                if status == "timeout":
                    truncated = True
                    break
                if status == "total_exceeded":
                    truncated = True
                    total_exhausted = True
                    members.append(MemberInfo(ordinal, path, info.size, "too_large", None))
                    continue
                if status == "too_large" or payload is None:
                    members.append(MemberInfo(ordinal, path, info.size, "too_large", None))
                    continue
                members.append(_finalize_member(ordinal, path, payload))
    except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError):
        if members:
            return Listing("tar", "partial", members)
        return Listing("tar", "failed", [])
    return Listing("tar", _summarize_status(members, truncated=truncated), members)


def _open_single(
    data: bytes,
    kind: str,
    filename: str | None,
    limits: ArchiveLimits,
    *,
    deadline: float,
    clock: Callable[[], float],
    stop: Callable[[], bool],
) -> Listing:
    name = _gzip_original_name(data) if kind == "gz" else None
    cleaned = clean_path(name) if name else ""
    member_path = cleaned or _strip_single_ext(filename, kind)
    try:
        if kind == "gz":
            with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as stream:
                status, payload, _ = _read_bounded(
                    stream,
                    compressed_size=len(data),
                    remaining_total=limits.total_bytes,
                    limits=limits,
                    deadline=deadline,
                    clock=clock,
                    stop=stop,
                )
        elif kind == "bz2":
            with bz2.BZ2File(io.BytesIO(data), mode="rb") as stream:
                status, payload, _ = _read_bounded(
                    stream,
                    compressed_size=len(data),
                    remaining_total=limits.total_bytes,
                    limits=limits,
                    deadline=deadline,
                    clock=clock,
                    stop=stop,
                )
        elif kind == "xz":
            with lzma.open(io.BytesIO(data), mode="rb") as stream:
                status, payload, _ = _read_bounded(
                    stream,
                    compressed_size=len(data),
                    remaining_total=limits.total_bytes,
                    limits=limits,
                    deadline=deadline,
                    clock=clock,
                    stop=stop,
                )
        else:
            return Listing(kind, "failed", [])
    except (OSError, EOFError, zlib.error, lzma.LZMAError):
        return Listing(kind, "failed", [])
    if status == "timeout":
        return Listing(kind, "partial", [])
    if status in {"too_large", "total_exceeded"} or payload is None:
        return Listing(kind, "partial", [MemberInfo(0, member_path, None, "too_large", None)])
    return Listing(kind, "ok", [_finalize_member(0, member_path, payload)])


class _AbortTotal(Exception):
    pass


class _AbortTimeout(Exception):
    pass


class _Bounded7zIO(Py7zIO):
    def __init__(
        self,
        factory: _Bounded7zFactory,
        *,
        keep: bool,
        compressed_size: int,
    ) -> None:
        self._factory = factory
        self._keep = keep
        self._compressed_size = compressed_size
        self._buf: bytearray | None = bytearray() if keep else None
        self.written = 0
        self.too_large = False
        self.closed = False

    def write(self, s: bytes | bytearray) -> int:
        self._factory.check_time()
        n = len(s)
        self.written += n
        self._factory.add_total(n)
        if not self._keep or self.too_large:
            return n
        limits = self._factory.limits
        if self.written > limits.member_bytes or _ratio_exceeded(self.written, self._compressed_size, limits):
            self.too_large = True
            self._buf = None
            return n
        if self._buf is not None:
            self._buf.extend(s)
        return n

    def read(self, size: int | None = None) -> bytes:
        return b""

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0

    def flush(self) -> None:
        return None

    def size(self) -> int:
        return self.written

    def close(self) -> None:
        self.closed = True

    def data(self) -> bytes | None:
        if not self._keep or self.too_large or self._buf is None:
            return None
        return bytes(self._buf)


class _Bounded7zFactory(WriterFactory):
    def __init__(
        self,
        wanted_flags: list[tuple[str, bool, int]],
        limits: ArchiveLimits,
        *,
        deadline: float,
        clock: Callable[[], float],
        stop: Callable[[], bool],
    ) -> None:
        self.limits = limits
        self._deadline = deadline
        self._clock = clock
        self._stop = stop
        self.total_written = 0
        self._queue: dict[str, list[tuple[bool, int]]] = {}
        for raw_name, keep, compressed in wanted_flags:
            self._queue.setdefault(raw_name, []).append((keep, compressed))
        self.created: dict[str, list[_Bounded7zIO]] = {}

    def check_time(self) -> None:
        if self._stop() or self._clock() >= self._deadline:
            raise _AbortTimeout()

    def add_total(self, n: int) -> None:
        self.total_written += n
        if self.total_written > self.limits.total_bytes:
            raise _AbortTotal()

    def create(self, filename: str) -> Py7zIO:
        self.check_time()
        entries = self._queue.get(filename)
        if entries:
            keep, compressed = entries.pop(0)
        else:
            keep, compressed = False, 1
        writer = _Bounded7zIO(self, keep=keep, compressed_size=compressed)
        self.created.setdefault(filename, []).append(writer)
        return writer


def _open_7z(
    data: bytes,
    limits: ArchiveLimits,
    *,
    deadline: float,
    clock: Callable[[], float],
    stop: Callable[[], bool],
) -> Listing:
    try:
        with py7zr.SevenZipFile(io.BytesIO(data), mode="r") as zf:
            infos = zf.list()
            if zf.needs_password():
                enc_members: list[MemberInfo] = []
                truncated = False
                for info in infos:
                    if info.is_directory or info.is_symlink or not info.is_file:
                        continue
                    if is_ignored_path(info.filename):
                        continue
                    path = clean_path(info.filename)
                    if not path:
                        continue
                    if len(enc_members) >= limits.members:
                        truncated = True
                        break
                    enc_members.append(
                        MemberInfo(len(enc_members), path, info.uncompressed, "encrypted", None)
                    )
                return Listing("7z", "partial" if truncated else "encrypted", enc_members)

            selected_infos: list[tuple[str, str, int | None]] = []
            wanted_flags: list[tuple[str, bool, int]] = []
            truncated = False
            archive_compressed = len(data)
            for info in infos:
                if info.is_directory or info.is_symlink or not info.is_file:
                    continue
                compressed = int(info.compressed) if info.compressed else archive_compressed
                if is_ignored_path(info.filename):
                    wanted_flags.append((info.filename, False, compressed))
                    continue
                path = clean_path(info.filename)
                if not path:
                    wanted_flags.append((info.filename, False, compressed))
                    continue
                if len(selected_infos) >= limits.members:
                    truncated = True
                    wanted_flags.append((info.filename, False, compressed))
                    continue
                selected_infos.append((info.filename, path, info.uncompressed))
                wanted_flags.append((info.filename, True, compressed))

            factory = _Bounded7zFactory(wanted_flags, limits, deadline=deadline, clock=clock, stop=stop)
            aborted_total = False
            aborted_time = False
            try:
                zf.extract(factory=factory)
            except _AbortTotal:
                aborted_total = True
                truncated = True
            except _AbortTimeout:
                aborted_time = True
                truncated = True
            except PasswordRequired:
                return Listing("7z", "encrypted", [])

            members: list[MemberInfo] = []
            consumed: dict[str, int] = {}
            for raw_name, path, expected_size in selected_infos:
                ordinal = len(members)
                idx = consumed.get(raw_name, 0)
                consumed[raw_name] = idx + 1
                writers = factory.created.get(raw_name, [])
                if idx >= len(writers):
                    if aborted_total:
                        members.append(MemberInfo(ordinal, path, expected_size, "too_large", None))
                    elif aborted_time:
                        break
                    else:
                        members.append(MemberInfo(ordinal, path, expected_size, "failed", None))
                    continue
                writer = writers[idx]
                if writer.too_large or (aborted_total and not writer.closed):
                    members.append(MemberInfo(ordinal, path, expected_size, "too_large", None))
                    continue
                if aborted_time and not writer.closed:
                    break
                payload = writer.data()
                if payload is None:
                    members.append(MemberInfo(ordinal, path, expected_size, "failed", None))
                    continue
                members.append(_finalize_member(ordinal, path, payload))
            return Listing("7z", _summarize_status(members, truncated=truncated), members)
    except PasswordRequired:
        return Listing("7z", "encrypted", [])
    except Exception:
        return Listing("7z", "failed", [])


def open_archive(
    data: bytes,
    kind: str,
    filename: str | None = None,
    limits: ArchiveLimits = DEFAULT_LIMITS,
    *,
    stop: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = time.monotonic,
) -> Listing:
    """압축 바이트를 메모리에서만 열고 안전 상한 안에서 안 파일 목록과 바이트를 돌려준다."""
    if kind not in ARCHIVE_KINDS:
        return Listing(kind, "failed", [])
    if len(data) > limits.archive_bytes:
        return Listing(kind, "too_large", [])
    deadline = clock() + limits.seconds
    if kind == "zip":
        return _open_zip(data, limits, deadline=deadline, clock=clock, stop=stop)
    if kind == "tar":
        return _open_tar(data, limits, deadline=deadline, clock=clock, stop=stop)
    if kind in {"gz", "bz2", "xz"}:
        return _open_single(data, kind, filename, limits, deadline=deadline, clock=clock, stop=stop)
    if kind == "7z":
        return _open_7z(data, limits, deadline=deadline, clock=clock, stop=stop)
    return Listing(kind, "failed", [])
