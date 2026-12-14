"""시험용 압축 파일 생성기(실제 메일·첨부를 복사하지 않는다)."""

from __future__ import annotations

import gzip
import io
import struct
import tarfile
import zipfile
from typing import Any

import py7zr


def make_zip(
    entries: list[tuple[str | bytes, bytes, dict[str, Any]]],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """entries: (path_str_or_raw_bytes, data, opts).

    opts:
      - encrypted: bool (bit 0 표시)
      - cp949: bool (UTF-8 비트 11을 끄고 cp949 바이트로 저장)
      - is_dir: bool (폴더 항목)
    """
    buf = io.BytesIO()
    raw_names: list[tuple[bytes, bytes, bool]] = []  # (placeholder_ascii, real_bytes, encrypted)
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for idx, (path, data, opts) in enumerate(entries):
            is_dir = bool(opts.get("is_dir", False))
            encrypted = bool(opts.get("encrypted", False))
            use_cp949 = bool(opts.get("cp949", False))
            if isinstance(path, bytes):
                real_bytes = path
                placeholder = f"__RAW_{idx:04d}_" + "x" * max(1, len(real_bytes) - 11)
                placeholder = placeholder[: len(real_bytes)]
                if len(placeholder) < len(real_bytes):
                    placeholder += "x" * (len(real_bytes) - len(placeholder))
                zf.writestr(placeholder, b"" if is_dir else data)
                raw_names.append((placeholder.encode("ascii"), real_bytes, encrypted))
            elif use_cp949:
                real_bytes = path.encode("cp949")
                placeholder = f"__CP949_{idx:03d}_"
                if len(placeholder) < len(real_bytes):
                    placeholder += "a" * (len(real_bytes) - len(placeholder))
                else:
                    # 경로가 placeholder보다 짧으면 같은 길이 ASCII로 맞춘다
                    placeholder = ("p" * len(real_bytes))[: len(real_bytes)]
                zf.writestr(placeholder, b"" if is_dir else data)
                raw_names.append((placeholder.encode("ascii"), real_bytes, encrypted))
            else:
                info = zipfile.ZipInfo(path)
                info.compress_type = zipfile.ZIP_STORED if is_dir else compression
                zf.writestr(info, b"" if is_dir else data)
                if encrypted:
                    real_bytes = path.encode("utf-8")
                    raw_names.append((real_bytes, real_bytes, True))
    raw = bytearray(buf.getvalue())
    # placeholder 바이트를 실제 cp949/비정상 바이트로 치환하고 encrypted 비트 0을 설정한다.
    for ph, real, encrypted in raw_names:
        assert len(ph) == len(real), (ph, real)
        pos = 0
        while True:
            found = raw.find(ph, pos)
            if found < 0:
                break
            raw[found : found + len(ph)] = real
            if encrypted:
                # 로컬 헤더(PK\x03\x04) 또는 중앙 디렉터리(PK\x01\x02)의 flag_bits에 bit 0 설정
                if found >= 30 and raw[found - 30 : found - 26] == b"PK\x03\x04":
                    flags = struct.unpack_from("<H", raw, found - 24)[0]
                    struct.pack_into("<H", raw, found - 24, flags | 0x1)
                elif found >= 46 and raw[found - 46 : found - 42] == b"PK\x01\x02":
                    flags = struct.unpack_from("<H", raw, found - 38)[0]
                    struct.pack_into("<H", raw, found - 38, flags | 0x1)
            pos = found + len(real)
    return bytes(raw)


def make_tar_gz(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, data in entries:
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def make_7z(
    entries: list[tuple[str, bytes]],
    *,
    password: str | None = None,
    encrypt_header: bool = False,
) -> bytes:
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w", password=password) as zf:
        if password is not None:
            zf.set_encrypted_header(encrypt_header)
        for path, data in entries:
            zf.writestr(data, path)
    return buf.getvalue()


def make_single_gz(inner_name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename=inner_name, mode="wb", fileobj=buf) as gf:
        gf.write(data)
    return buf.getvalue()
