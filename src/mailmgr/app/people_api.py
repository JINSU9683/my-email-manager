"""사람 목록·인물 카드·주고받은 메일·사람 설정 API(설계: design-docs/person-card-design.md 5·6절).

모든 경로는 요청 스레드(`def`)에서 읽기 전용 연결로 읽으며 이벤트 루프를 막지 않는다.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from mailmgr.app.build.cache import DataVersionProbe, SummaryCache
from mailmgr.app.people_read import PeopleReader, SortKey
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import People
from mailmgr.core.config.profile import load_profile
from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.store import Store
from mailmgr.features.search.people import PeopleMatcher


def load_people_settings(config: ConfigStore) -> People:
    return People.model_validate(config.get("people", {}))


def save_people_settings(config: ConfigStore, value: People) -> People:
    config.set("people", value.model_dump())
    return load_people_settings(config)


def make_router(
    get_store: Callable[[], Store],
    runtime: SearchRuntime | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api")
    list_cache = SummaryCache(ttl=None)
    probe_lock = threading.Lock()
    probe_state: list[tuple[Store, int, DataVersionProbe] | None] = [None]
    probe_gen = [0]

    def db_version(store: Store) -> tuple[int, int]:
        with probe_lock:
            current = probe_state[0]
            if current is None or current[0] is not store:
                if current is not None:
                    current[2].close()
                probe_gen[0] += 1
                probe = DataVersionProbe(store.db_path)
                store.on_close(probe.close)
                current = (store, probe_gen[0], probe)
                probe_state[0] = current
            gen, probe = current[1], current[2]
        return gen, probe.version()

    def _scope(store: Store) -> tuple[frozenset[str], People, str | None]:
        profile = load_profile(store.config)
        people_cfg = load_people_settings(store.config)
        cutoff = load_cutoff(store.config)
        return frozenset(profile.addresses), people_cfg, cutoff

    @router.get("/people")
    def list_people(
        q: str = "",
        sort: SortKey = "direct",
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        store = get_store()
        my_addresses, cfg, cutoff = _scope(store)
        stamp = (db_version(store), my_addresses, cfg.detail_min_direct, cutoff)

        with closing(store.reader()) as conn:
            matcher = PeopleMatcher(
                conn,
                runtime.embedding if runtime is not None else None,
                tokenizer=runtime.tokenizer if runtime is not None else None,
                ready_wait=0.0,
            )
            reader = PeopleReader(conn, my_addresses, cfg.detail_min_direct, cutoff=cutoff, people=matcher)
            entries = list_cache.get_or_compute(stamp, "people", reader.snapshot_entries)
            items, nxt = reader.filter_and_page(entries, q, sort, cursor, limit)
        return {"items": [asdict(item) for item in items], "next": nxt}

    @router.get("/people/{address}/mails")
    def person_mails(
        address: str,
        cursor: str | None = None,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        store = get_store()
        my_addresses, cfg, cutoff = _scope(store)
        with closing(store.reader()) as conn:
            reader = PeopleReader(conn, my_addresses, cfg.detail_min_direct, cutoff=cutoff)
            items, nxt = reader.mails(address, cursor, limit)
        return {"items": [asdict(item) for item in items], "next": nxt}

    @router.get("/people/{address}")
    def person_card(address: str) -> dict[str, Any]:
        store = get_store()
        my_addresses, cfg, cutoff = _scope(store)
        with closing(store.reader()) as conn:
            reader = PeopleReader(conn, my_addresses, cfg.detail_min_direct, cutoff=cutoff)
            card = reader.card(address)
        if card is None:
            raise HTTPException(status_code=404, detail="사람을 찾을 수 없습니다")
        return asdict(card)

    @router.get("/settings/people")
    def read_people_settings() -> dict[str, int]:
        cfg = load_people_settings(get_store().config)
        return {"detail_min_direct": cfg.detail_min_direct, "input_chars": cfg.input_chars}

    @router.put("/settings/people")
    def write_people_settings(value: People) -> dict[str, int]:
        saved = save_people_settings(get_store().config, value)
        return {"detail_min_direct": saved.detail_min_direct, "input_chars": saved.input_chars}

    return router
