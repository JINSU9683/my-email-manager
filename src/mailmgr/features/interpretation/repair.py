"""이미 해석된 내용 이미지의 새 해석을 구해 성공한 것만 교체한다."""

from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass

from mailmgr.core.events import MAIL_INTERPRETED, publish
from mailmgr.core.llm import LlmGateway, load_stage
from mailmgr.core.llm.config import swapped_endpoints
from mailmgr.core.llm.gateway import DetachedResult
from mailmgr.core.llm.runs import insert_run
from mailmgr.core.store import Store
from mailmgr.features.interpretation.adapters.images import to_png
from mailmgr.features.interpretation.service import (
    VISION_STAGE,
    _validate_vision,
    save_image_reading,
    vision_messages,
)


@dataclass(frozen=True)
class ImageUpdates:
    hashes: tuple[str, ...]
    mail_ids: tuple[int, ...]
    failed: int


def _read_images(
    hashes: Sequence[str],
    endpoints: Sequence[str],
    read: Callable[[str, str | None], DetachedResult | None],
) -> Iterator[tuple[str, DetachedResult | None]]:
    if len(endpoints) <= 1:
        endpoint = endpoints[0] if endpoints else None
        for digest in hashes:
            yield digest, read(digest, endpoint)
        return

    remaining = iter(hashes)
    with ThreadPoolExecutor(max_workers=len(endpoints), thread_name_prefix="reinterpret-images") as pool:
        pending = {
            pool.submit(read, digest, endpoint): (digest, endpoint)
            for endpoint, digest in zip(endpoints, remaining, strict=False)
        }
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                digest, endpoint = pending.pop(future)
                if (next_digest := next(remaining, None)) is not None:
                    pending[pool.submit(read, next_digest, endpoint)] = (next_digest, endpoint)
                yield digest, future.result()


def reinterpret_images(store: Store, gateway: LlmGateway, endpoints: Sequence[str] = ()) -> ImageUpdates:
    conn = store.writer
    hashes = [
        str(row[0])
        for row in conn.execute(
            "SELECT t.blob_hash FROM image_text t JOIN image i USING(blob_hash)"
            " WHERE t.status='done' AND i.status='ok' AND i.is_decorative=0"
            " AND (EXISTS (SELECT 1 FROM content_body_image b WHERE b.blob_hash=t.blob_hash)"
            " OR EXISTS (SELECT 1 FROM content_attachment a WHERE a.blob_hash=t.blob_hash AND a.is_inline=0))"
            " ORDER BY t.blob_hash"
        )
    ]
    source = load_stage(gateway.config, VISION_STAGE).endpoint

    def read(digest: str, endpoint: str | None) -> DetachedResult | None:
        try:
            png = to_png(store.blobs.read(digest))
        except (OSError, ValueError):
            return None
        mapping = {source: endpoint} if endpoint is not None else {}
        with swapped_endpoints(mapping, stages=(VISION_STAGE,)):
            return gateway.prepare(
                VISION_STAGE, vision_messages(png), validate=_validate_vision
            ).run_detached()

    updated: list[str] = []
    mail_ids: set[int] = set()
    for digest, attempt in _read_images(hashes, endpoints, read):
        if attempt is None:
            continue
        with store.batch() as conn:
            if attempt.error is not None:
                for row in attempt.rows:
                    insert_run(conn, row)
                continue
            result = attempt.save(conn)
            if result.status != "done":
                continue
            save_image_reading(conn, digest, result)
            conn.execute("DELETE FROM image_summary WHERE blob_hash=?", (digest,))
            affected = conn.execute(
                "SELECT mail_id FROM content_body_image WHERE blob_hash=? UNION"
                " SELECT mail_id FROM content_attachment WHERE blob_hash=? AND is_inline=0",
                (digest, digest),
            )
            for row in affected:
                mid = int(row[0])
                publish(conn, MAIL_INTERPRETED, {"mail_id": mid})
                mail_ids.add(mid)
        updated.append(digest)
    return ImageUpdates(tuple(sorted(updated)), tuple(sorted(mail_ids)), len(hashes) - len(updated))
