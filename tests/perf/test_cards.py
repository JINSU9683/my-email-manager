"""MAILMGR_TEST_SCALE=1에서 합성 5만 통과 카드 2만 5천 개의 API 응답 시간을 잰다."""

import json
import os
from time import perf_counter

import pytest

from features.viewer.test_cards import add_card, add_item, card_page, cards  # noqa: F401
from features.viewer.test_mailbox import add_mail

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_SCALE") != "1", reason="대용량 측정 옵트인")


@pytest.mark.timing
def test_cards_50000(cards: tuple) -> None:  # noqa: F811 - pytest 공유 fixture
    store, client = cards
    with store.batch():
        for tid in range(1, 25001):
            first_id = tid * 2 - 1
            date = f"2026-11-{1 + tid % 25:02d}T{tid % 24:02d}:{tid % 60:02d}:00Z"
            add_mail(store, first_id, thread=tid, date=date)
            add_mail(store, first_id + 1, thread=tid, date=date, state="record_only")
            add_card(
                store,
                tid,
                state="open" if tid % 2 else "resolved",
                summary="합성 일정" if tid % 3 else "합성 결과",
                members=(first_id, first_id + 1),
            )
            add_item(store, tid, 1, first_id)

    started = perf_counter()
    first = card_page(client)
    first_seconds = perf_counter() - started
    started = perf_counter()
    filtered = card_page(client, {"state": "open", "q": "결과"})
    filter_seconds = perf_counter() - started
    started = perf_counter()
    second = card_page(client, {"cursor": first["next_cursor"]})
    next_seconds = perf_counter() - started
    print(json.dumps({"first": first_seconds, "filter": filter_seconds, "next": next_seconds}), flush=True)
    assert len(first["items"]) == len(filtered["items"]) == len(second["items"]) == 50
    assert all(row["state"] == "open" and row["summary"] == "합성 결과" for row in filtered["items"])
    assert {row["thread_id"] for row in first["items"]}.isdisjoint(
        row["thread_id"] for row in second["items"]
    )
    assert first_seconds < 1 and filter_seconds < 1 and next_seconds < 0.5
