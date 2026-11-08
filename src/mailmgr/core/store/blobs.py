"""원본 파일 보관소: 내용의 SHA-256을 이름으로 쓰는 쓰기 한 번짜리 파일 저장소.

- 같은 내용은 한 번만 저장된다(반복 첨부, 같은 메일의 여러 사본).
- 임시 파일에 쓴 뒤 이름 바꾸기로 끝내므로, 중간에 죽어도 반쯤 쓴 파일이 정식 이름으로 남지 않는다.
- DB 트랜잭션보다 먼저 쓴다. 트랜잭션이 실패해 아무도 가리키지 않는 파일은 정리 작업이 지운다.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

_HASH = re.compile(r"^[0-9a-f]{64}$")


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def path_for(self, digest: str) -> Path:
        if not _HASH.match(digest):
            raise ValueError(f"잘못된 해시: {digest!r}")
        return self.root / digest[:2] / digest

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        target = self.path_for(digest)
        if target.exists():
            return digest
        target.parent.mkdir(exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return digest

    def read(self, digest: str, *, verify: bool = False) -> bytes:
        data = self.path_for(digest).read_bytes()
        if verify and hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"해시가 맞지 않는 원본 파일: {digest}")
        return data

    def exists(self, digest: str) -> bool:
        return self.path_for(digest).exists()

    def delete(self, digest: str) -> None:
        self.path_for(digest).unlink(missing_ok=True)
