"""이슈 카드 묶음 처리(prepare/run/apply/build_thread)의 재개·경합·다시 쌓기·잘림·실패·기록을 검증한다."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore, load_stage, save_stage
from mailmgr.features.interpretation import issue_cards as ic
from mailmgr.features.interpretation import issue_store as istore
from mailmgr.features.interpretation import thread_cards as tc


class IssueEnv:
    def __init__(self, root: Path) -> None:
        self.store = open_store(root / "data", root / "config")
        self.c = self.store.writer
        self.states: dict[int, str] = {}
        self.prompts: list[str] = []
        self.broken = False
        self.invalid_change = False
        self.on_model_call: Any = None
        # 테스트용으로 넉넉한 문맥 길이를 잡아 묶음 경계 시험이 간격·통수 기준으로 작동하게 한다.
        st = load_stage(self.store.config, "thread_card_issues")
        from dataclasses import replace

        save_stage(self.store.config, replace(st, num_ctx=65536, max_tokens=4096))
        self.gateway = LlmGateway(MemoryCredentialStore(), self.models, config=self.store.config)

    def state(self, conn: Any, mid: int) -> str:
        return self.states.get(mid, "indexed")

    def add(
        self,
        mid: int,
        *,
        tid: int = 1,
        body: str | None = None,
        at: datetime | None = None,
        parent: int | None = None,
    ) -> None:
        text = body if body is not None else f"교육장 대관 진행 메일 {mid}번의 합성 본문입니다."
        stamp = (at or (datetime(2026, 9, 1, 9, 0, tzinfo=UTC) + timedelta(hours=2 * mid))).isoformat()
        with self.store.batch() as conn:
            conn.execute("INSERT OR IGNORE INTO thread(id,title) VALUES (?, '합성 이슈 스레드')", (tid,))
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (?,'합성 이슈 스레드',?,'이하늘','sky@example.test',0,?)",
                (mid, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (?,'plain',?,1)",
                (mid, text),
            )
            conn.execute("INSERT INTO thread_member VALUES (?,?,?,'root',0)", (mid, tid, parent))
            conn.execute(
                "INSERT INTO recipient(mail_id,seq,kind,name,address)"
                " VALUES (?,0,'to','박가람','river@example.test')",
                (mid,),
            )

    def models(self, ep: Any, st: Any, key: Any) -> Any:
        owner = self

        class Model(GenericFakeChatModel):
            def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
                return self

            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                assert not owner.c.in_transaction
                if owner.on_model_call is not None:
                    owner.on_model_call()
                prompt_text = str(input[-1].content)
                owner.prompts.append(prompt_text)
                if owner.broken:
                    return AIMessage("broken-json")
                if "검증을 통과하지 못했습니다" in prompt_text:
                    retry_payload = {
                        "summary": "재시도 요약입니다.",
                        "changes": [
                            {
                                "op": "add_issue",
                                "title": "여전히 잘못된 이슈",
                                "status": "open",
                                "judgment": "거짓",
                                "mail": 1,
                                "quote": "원문에 절대 존재하지 않는 문장입니다.",
                            }
                        ],
                    }
                    return AIMessage(json.dumps(retry_payload, ensure_ascii=False))
                # '## 새 메일 묶음' 뒤의 [n] 번호만 뽑는다.
                new_part = prompt_text.split("## 새 메일 묶음")[-1]
                nums = [int(n) for n in re.findall(r"(?m)^\[(\d+)\]", new_part)]
                first_n = nums[0] if nums else 1
                # 첫 줄에서 본문 첫 문장을 인용으로 꺼낸다.
                m = re.search(rf"(?m)^\[{first_n}\][^\n]*\n([^\n]+)", new_part)
                quote = (
                    m.group(1).strip() if m else f"교육장 대관 진행 메일 {first_n}번의 합성 본문입니다."
                )[:100]
                changes: list[dict[str, Any]] = []
                if "## 현재 카드" not in prompt_text:
                    changes.append(
                        {
                            "op": "add_issue",
                            "ref": "new_1",
                            "title": "교육장 대관",
                            "status": "open",
                            "judgment": "견적 비교 중이다.",
                            "mail": first_n,
                            "quote": quote,
                        }
                    )
                else:
                    changes.append(
                        {
                            "op": "set_judgment",
                            "issue": "I1",
                            "judgment": f"메일 {first_n} 기준 계속 진행 중이다.",
                            "mail": first_n,
                            "quote": quote,
                        }
                    )
                if owner.invalid_change:
                    changes.append(
                        {
                            "op": "add_issue",
                            "title": "잘못된 이슈",
                            "status": "open",
                            "judgment": "거짓",
                            "mail": first_n,
                            "quote": "원문에 절대 존재하지 않는 문장입니다.",
                        }
                    )
                payload = {
                    "summary": f"메일 {nums[-1] if nums else first_n}까지 반영한 요약입니다.",
                    "mails": [{"n": n, "line": f"메일 {n} 진행 공유", "role": "report"} for n in nums],
                    "changes": changes,
                }
                return AIMessage(json.dumps(payload, ensure_ascii=False))

        return Model(messages=iter([]))


@pytest.fixture
def env(tmp_path: Path) -> Iterator[IssueEnv]:
    value = IssueEnv(tmp_path)
    try:
        yield value
    finally:
        value.store.close()


def _seed_23_mails(env: IssueEnv) -> None:
    base = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
    cur = base
    for i in range(1, 24):
        if i in (10, 18):  # 9통 뒤, 그다음 8통 뒤에 15시간 간격
            cur += timedelta(hours=15)
        elif i > 1:
            cur += timedelta(hours=2)
        env.add(i, at=cur, parent=None if i == 1 else i - 1)


def test_build_long_thread_in_batches_saves_each(env: IssueEnv) -> None:
    _seed_23_mails(env)
    seen_progress: list[tuple[int, int]] = []
    results = ic.build_thread(
        env.store,
        env.gateway,
        1,
        env.state,
        (),
        on_step=lambda r: seen_progress.append((r.reflected, r.total)),
    )
    assert len(results) == 3
    assert [r.status for r in results] == ["saved", "saved", "saved"]
    assert seen_progress == [(9, 23), (17, 23), (23, 23)]
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    row = env.c.execute("SELECT input_hash,format,mail_count FROM thread_card WHERE thread_id=1").fetchone()
    assert row["format"] == 2
    assert row["mail_count"] == 23
    assert row["input_hash"] == istore.issue_fingerprint(value.parts)


def test_build_resumes_after_interruption(env: IssueEnv) -> None:
    _seed_23_mails(env)
    part1 = ic.build_thread(env.store, env.gateway, 1, env.state, (), max_batches=1)
    assert len(part1) == 1 and part1[0].reflected == 9
    env.prompts.clear()

    part2 = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert len(part2) == 2
    assert part2[-1].reflected == 23
    # 재개 후 새 메일 묶음에는 이미 반영된 [1]~[9]가 다시 들어가지 않는다.
    new_section = env.prompts[0].split("## 새 메일 묶음")[-1]
    sent_ns = [int(n) for n in re.findall(r"(?m)^\[(\d+)\]", new_section)]
    assert sent_ns and min(sent_ns) == 10 and all(n >= 10 for n in sent_ns)


def test_stale_result_discarded_when_member_changes(env: IssueEnv) -> None:
    env.add(1)
    env.add(2, parent=1)

    def mutate_during_call() -> None:
        env.states[2] = "excluded"

    env.on_model_call = mutate_during_call
    results = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert len(results) == 1
    assert results[0].status == "stale"
    assert env.c.execute("SELECT COUNT(*) FROM thread_card_issue").fetchone()[0] == 0
    assert env.c.execute("SELECT COUNT(*) FROM thread_card").fetchone()[0] == 0


def test_build_rebuilds_after_exclusion(env: IssueEnv) -> None:
    env.add(1)
    env.add(2, parent=1)
    first = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert first[0].status == "saved" and first[0].reflected == 2

    env.states[2] = "excluded"
    env.prompts.clear()
    rebuilt = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert rebuilt[0].status == "saved" and rebuilt[0].reflected == 1
    assert "## 현재 카드" not in env.prompts[0]


def test_build_marks_truncated_for_cut_mail(env: IssueEnv) -> None:
    # 로컬 기본 문맥(16384·3072)에서 단일 긴 메일이 새 메일 몫을 넘기게 만든다.
    from dataclasses import replace

    st = load_stage(env.store.config, "thread_card_issues")
    save_stage(env.store.config, replace(st, num_ctx=16384, max_tokens=3072))
    env.add(1, body="교육장 대관 긴 본문 내용입니다. " * 400)
    results = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert len(results) == 1 and results[0].status == "saved"
    assert env.c.execute("SELECT truncated FROM thread_card WHERE thread_id=1").fetchone()[0] == 1


def test_first_card_failure_keeps_delete_trigger_rows(env: IssueEnv) -> None:
    env.add(1)
    env.broken = True
    results = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert len(results) == 1 and results[0].status == "failed"
    row = env.c.execute("SELECT status,failed_hash,format FROM thread_card WHERE thread_id=1").fetchone()
    assert row["status"] == "failed" and row["failed_hash"] and row["format"] == 2
    assert env.c.execute("SELECT COUNT(*) FROM thread_card_mail WHERE thread_id=1").fetchone()[0] == 1
    assert istore.reflected(env.c, 1) == {}


def test_run_counts_recorded_without_body(env: IssueEnv) -> None:
    marker = "합성비밀본문표시"
    env.add(1, body=f"{marker} 교육장 대관 진행 사항을 안내합니다.")
    env.invalid_change = True
    results = ic.build_thread(env.store, env.gateway, 1, env.state, ())
    assert results[0].status == "saved" and results[0].dropped == 1
    params = json.loads(env.c.execute("SELECT params FROM ai_run ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert params["thread_id"] == 1
    assert params["lookups"] == 0
    assert params["dropped"] == 1
    assert marker not in json.dumps(params, ensure_ascii=False)
    # 다른 연결에서도 읽기 확인
    with sqlite3.connect(env.store.data_dir / "mail.db") as check:
        assert check.execute("SELECT COUNT(*) FROM thread_card_issue WHERE thread_id=1").fetchone()[0] == 1
