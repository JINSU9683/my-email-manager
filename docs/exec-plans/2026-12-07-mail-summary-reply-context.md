---
type: ExecPlan
title: 회신 대상을 참고한 메일 요약 구현 계획
description: 메일 요약 입력에 회신 대상 메일(또는 첫 인용 조각)을 참고 자료로 넣고, 짧은 회신도 모델로 요약하며, 완전 삭제 시 그 회신 요약을 지우는 구현 계획과 측정 절차
status: completed
last_updated: 2026-12-08
---

# 회신 대상을 참고한 메일 요약 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 회신 메일의 요약이 "무엇에 대한 회신인지"를 드러내도록, 메일 요약 입력에 회신 대상 한 통을 참고 자료로 넣는다.

**Architecture:** 순수 규칙(잘라내기·요약 방법 판정·모델 입력 예산)은 `features/interpretation/domain/rules.py`에, DB에서 회신 대상을 읽는 일은 `features/interpretation/service.py`의 `mail_input`에 둔다. 지문은 회신 대상 블록이 있을 때만 바뀌어 회신 메일만 다시 요약된다. 완전 삭제는 새 열 `context_mail_id`와 `mail.purged` 트리거로 같은 트랜잭션에서 처리한다.

**Tech Stack:** Python 3.12, SQLite(마이그레이션 `interpretation` 9판), LangChain 가짜 모델 시험, pytest.

**Spec:** [첨부와 메일 해석 — 회신 대상을 참고한 요약](../design-docs/attachments-design.md#회신-대상을-참고한-요약-2026-12-07-사용자-결정)

## Global Constraints

- 회신 대상 = `thread_member.parent_mail_id`, 그 메일 행과 `mail_body`가 있으면 쓴다. 분류 상태는 보지 않는다.
- 회신 대상에서 넣는 것: 보낸 사람 표시 이름(`mail.sender_name`, 주소 없음), 서명·이미지 표식을 뗀 새 본문 앞 1,500자(단어 경계, 넘으면 `…`), 첨부 파일 이름(본문 이미지·장식 이미지 제외). 넣지 않는 것: 회신 대상 안의 인용, 회신 대상의 첨부·이미지 해석, 회신 대상의 AI 요약.
- 대체: 회신 대상이 없으면 이 메일의 첫 `body_block.kind='quote'` 조각. 보낸 사람은 `body_block.quoted_mail_id`가 가리키는 메일의 `sender_name`(연결이 없으면 None), 본문은 조각 앞 1,500자. 인용 머리 원문은 넣지 않는다.
- 요약 길이 한도는 그대로 100자. `record_only` 규칙은 바뀌지 않는다.
- 회신 대상 블록이 없으면 지문 입력(payload)에 키를 넣지 않는다(기존 지문 유지).
- 기능 독립 계약: `features/interpretation`은 `features/ingestion`을 import하지 않는다. `domain`은 `sqlite3`를 import하지 않는다.
- 시험은 가짜 모델만, 시험 자료는 지어낸 내용. 실제 메일 글·이름·주소를 시험·커밋·문서·로그에 넣지 않는다.
- 측정 문항·샘플 메일을 겨냥한 프롬프트 규칙·예시 금지.
- 커밋 메시지는 한국어. 푸시·병합 금지.

## Review Focus

1. 회신 대상 본문이 서명만 있거나 빈 메일 → 회신 대상 블록을 만들지 않고 인용 조각으로 대체한다(빈 `body`를 모델에 보내지 않는다). Task 2 시험.
2. 회신 대상이 나중에 들어와 연결이 새로 생긴 회신 → 지문이 바뀌어 대기로 보인다(`mailbox_summary`의 대기 표시 포함). Task 2 시험.
3. 입력 예산이 모자란 회신 → 회신 대상 본문이 먼저 줄고 이 메일 본문은 줄지 않는다. Task 3 시험.
4. 완전 삭제된 메일을 회신 대상으로 쓴 요약 → 같은 트랜잭션에서 지워지고, 다른 메일의 요약은 남는다. Task 4 시험.
5. 회신 대상이 있는 짧은 회신과 없는 짧은 메일이 섞인 묶음에서 모델 없음(`gateway=None`) → 회신은 건너뛰고(모델 필요), 회신 아닌 짧은 메일은 지금처럼 `body`로 저장된다. Task 3 시험.

---

### Task 1: 순수 규칙 — 잘라내기, 요약 방법

**Files:**
- Modify: `src/mailmgr/features/interpretation/domain/rules.py`
- Test: `tests/features/interpretation/test_reply_context.py`(새 파일)

**Interfaces:**
- Produces:
  - `REPLY_BODY_CHARS = 1500`
  - `clip_words(text: str, limit: int) -> str` — `limit` 이하면 그대로, 넘으면 `limit-1`자 안의 마지막 단어 경계에서 자르고 `…`를 붙인다(`record_only` 규칙과 같은 방식. 그 코드도 이 함수를 쓰게 바꾼다).
  - `@dataclass(frozen=True) class ReplyContext: source: str  # "parent" | "quote"; mail_id: int | None; sender: str | None; body: str; attachments: tuple[str, ...]` 와 `payload(self) -> dict[str, Any]`(지문·모델 입력에 쓰는 사전. `mail_id`는 넣지 않는다).
  - `summary_rule(body: str, state: str, has_reply: bool = False) -> tuple[str, str]` — `state != "record_only"`이고 `has_reply`이면 길이와 상관없이 `("llm", "")`.

- [ ] **Step 1: 실패 시험 작성**

```python
def test_short_reply_goes_to_model():
    assert summary_rule("네, 그렇게 진행하겠습니다.", "indexed", has_reply=True) == ("llm", "")
    assert summary_rule("네, 그렇게 진행하겠습니다.", "indexed") == ("body", "네, 그렇게 진행하겠습니다.")
    assert summary_rule("짧은 기록", "record_only", has_reply=True)[0] == "record_only"

def test_clip_words_cuts_at_word_boundary():
    assert clip_words("가나 다라 마바", 100) == "가나 다라 마바"
    out = clip_words("가나다 " * 600, 1500)
    assert len(out) <= 1500 and out.endswith("…") and not out[:-1].endswith(" ")

def test_reply_payload_excludes_mail_id():
    ctx = ReplyContext("parent", 7, "김가상", "검토 요청", ("표.xlsx",))
    assert ctx.payload() == {"source": "parent", "sender": "김가상",
                             "body": "검토 요청", "attachments": ["표.xlsx"]}
```

- [ ] **Step 2: 실패 확인** — `uv run pytest tests/features/interpretation/test_reply_context.py -v` → ImportError/FAIL.
- [ ] **Step 3: 구현** — 위 Interfaces대로 `rules.py`에 더한다. 기존 `test_summary_rules`가 계속 통과해야 한다.
- [ ] **Step 4: 통과 확인** — 같은 명령과 `uv run pytest tests/features/interpretation/test_interpretation.py -k summary_rules` → PASS.
- [ ] **Step 5: 커밋** — `feat: 메일 요약 회신 대상 규칙(잘라내기·짧은 회신 판정)`

### Task 2: 회신 대상 읽기와 지문

**Files:**
- Modify: `src/mailmgr/features/interpretation/service.py:578-641`(`MailInput`, `mail_input`)
- Modify: `src/mailmgr/features/interpretation/service.py:710,764`, `src/mailmgr/features/interpretation/recent.py:502,663` — `summary_rule(value.body, value.state)` 네 곳을 `value.rule()`로
- Test: `tests/features/interpretation/test_reply_context.py`

**Interfaces:**
- Consumes: Task 1의 `ReplyContext`, `clip_words`, `REPLY_BODY_CHARS`, `summary_rule`.
- Produces:
  - `reply_context(conn: sqlite3.Connection, mid: int) -> ReplyContext | None` (service.py)
  - `MailInput.reply: ReplyContext | None = None`(마지막 필드), `MailInput.rule(self) -> tuple[str, str]` = `summary_rule(self.body, self.state, self.reply is not None)`
  - `mail_input` payload에 `reply`가 있을 때만 `"reply": ctx.payload()`를 더한다.

`reply_context` 규칙: 부모 본문은 `mail_input`과 같은 방식(서명 떼기 → 이미지 표식 지우기 → strip)으로 만든다. 그 결과가 비면 부모를 쓰지 않고 인용 조각으로 넘어간다. 인용 조각도 본문이 비면 `None`. 첨부 이름은 `listed_attachments(conn, parent)`에서 장식 이미지(`image.is_decorative`)를 뺀 `filename`.

- [ ] **Step 1: 실패 시험 작성**(지어낸 메일로. `test_interpretation.py`의 `relation_store` 방식으로 표에 직접 넣는다)

```python
def test_parent_context_uses_sender_name_body_and_attachment_names(store): ...
    # 부모(id 1, sender_name '김가상', 본문+서명, 첨부 '견적.xlsx') ← 회신(id 2, parent_mail_id=1)
    ctx = reply_context(conn, 2)
    assert ctx.source == "parent" and ctx.mail_id == 1 and ctx.sender == "김가상"
    assert "서명줄" not in ctx.body and ctx.attachments == ("견적.xlsx",)

def test_parent_body_clipped_to_1500(store): ...  # 부모 본문 3,000자 → len(ctx.body) <= 1500, '…'로 끝남

def test_quote_fallback_when_no_parent(store): ...
    # parent_mail_id NULL, body_block(kind='quote', quoted_mail_id=5) → mail 5(sender_name '박가상', is_restored=1)
    assert ctx.source == "quote" and ctx.mail_id is None and ctx.sender == "박가상"

def test_quote_fallback_without_link_has_no_sender(store): ...  # quoted_mail_id NULL → ctx.sender is None

def test_empty_parent_body_falls_back_to_quote(store): ...  # 부모 본문이 서명뿐 → source == "quote"

def test_no_reply_keeps_old_fingerprint(store): ...
    # 회신 대상·인용 없는 메일의 input_hash가 이 변경 전 payload(5개 키)의 sha256과 같다

def test_new_parent_link_changes_fingerprint_and_mailbox_pending(store): ...
    # 연결 전 저장한 done 요약 → parent_mail_id 설정 후 mail_input 지문이 바뀌고
    # mailbox_summary(...)[1] is True

def test_short_reply_rule_is_llm(store): ...  # 본문 '확인했습니다.' + 부모 → value.rule() == ("llm", "")
```

- [ ] **Step 2: 실패 확인** — `uv run pytest tests/features/interpretation/test_reply_context.py -v` → FAIL.
- [ ] **Step 3: 구현** — 위 Interfaces대로. 네 호출부를 `value.rule()`로 바꾼다.
- [ ] **Step 4: 통과 확인** — `uv run pytest tests/features/interpretation -q` → PASS(기존 시험 포함).
- [ ] **Step 5: 커밋** — `feat: 메일 요약 입력에 회신 대상 블록과 지문 추가`

### Task 3: 모델 입력·예산·프롬프트

**Files:**
- Modify: `src/mailmgr/features/interpretation/service.py:763-830`(`MailsJob._interpret`)
- Modify: `src/mailmgr/features/interpretation/domain/rules.py` — 예산 함수
- Modify: `src/mailmgr/prompts/mail_interpretation.md`, `tests/core/prompt_hashes.json`
- Test: `tests/features/interpretation/test_reply_context.py`, `tests/features/interpretation/test_input_budget.py`

**Interfaces:**
- Consumes: Task 2의 `MailInput.reply`, `MailInput.rule()`.
- Produces: `fit_mail_message(data: dict[str, Any], body: str, reply: dict[str, Any] | None, limit: int) -> dict[str, Any]` (rules.py, 순수). 이 메일 본문은 지금처럼 `min(MAIL_BODY_CHARS, room)`을 먼저 받고(`MAIL_BODY_CHARS`·`MIN_BODY_CHARS`는 rules.py로 옮기거나 인수로 받는다), 남은 길이로 `reply["body"]`를 `clip_words`로 줄인다. 남은 길이가 200자 미만이면 `reply["body"]`를 빈 문자열로 둔다(보낸 사람·첨부 이름은 남김). 반환값은 모델에 보낼 JSON 사전이며 회신 대상은 키 `"reply_to"`.

프롬프트 끝에 더하는 문장(이 문구 그대로):

```text
reply_to가 있으면 이 메일이 회신한 앞 메일(또는 인용 부분)이다. 참고 자료이며 요약 대상이 아니다. summary는 이 메일이 새로 말한 것을 중심으로 쓰고, 무엇에 대한 회신인지를 앞에 짧게 붙인다. reply_to의 내용은 이 메일이 받아들이거나 답한 대상을 밝히는 데 필요한 만큼만 쓰고, reply_to가 알린 사실을 이 메일이 알린 것처럼 쓰지 않는다.
```

- [ ] **Step 1: 실패 시험 작성**

```python
def test_reply_to_sent_to_model_for_short_reply(...):
    # FakeModels로 MailsJob 실행. 회신(본문 '확인했습니다.', 부모 있음)
    assert fake.mail_inputs[-1]["reply_to"]["sender"] == "김가상"
    row = conn.execute("SELECT summary_method FROM mail_interpretation WHERE mail_id=2").fetchone()
    assert row[0] == "llm"

def test_no_reply_to_key_without_context(...):  # 회신 대상 없는 메일 → "reply_to" not in 모델 입력

def test_budget_shrinks_reply_before_body():
    out = fit_mail_message({"title": "t", "files": []}, "본" * 3000, {"body": "앞" * 1500, ...}, limit=3800)
    assert out["body"] == "본" * 3000 and len(out["reply_to"]["body"]) < 1500

def test_budget_drops_reply_body_when_little_room(): ...  # reply_to.body == "", sender 유지

def test_without_gateway_short_reply_waits_and_plain_short_mail_saved(...):
    # gateway=None 묶음: 회신(부모 있음)은 저장되지 않고, 회신 아닌 짧은 메일은 summary_method='body'
```

- [ ] **Step 2: 실패 확인** — `uv run pytest tests/features/interpretation/test_reply_context.py tests/features/interpretation/test_input_budget.py -v` → FAIL.
- [ ] **Step 3: 구현** — `_interpret`의 `mail_input(limit)` 내부 함수가 `fit_mail_message`를 쓰게 하고, 프롬프트에 위 문장을 더한 뒤 `prompt_hashes.json`을 갱신한다.
- [ ] **Step 4: 통과 확인** — `uv run pytest tests/features/interpretation tests/core/test_config_folder.py -q` → PASS.
- [ ] **Step 5: 커밋** — `feat: 메일 요약 모델 입력에 회신 대상과 예산 규칙, 프롬프트 갱신`

### Task 4: 회신 대상 번호 저장과 완전 삭제

**Files:**
- Modify: `src/mailmgr/features/interpretation/schema.py` — `Migration(namespace="interpretation", version=9, ...)`
- Modify: `src/mailmgr/features/interpretation/service.py` — `_interpret`의 INSERT에 `context_mail_id`
- Test: `tests/features/interpretation/test_migration.py`

**Interfaces:**
- Consumes: Task 2의 `MailInput.reply.mail_id`.
- Produces: 열 `mail_interpretation.context_mail_id INTEGER`(외래 키 없음: 삭제 시점에 부모 행이 먼저 지워진다), 색인 `mail_interpretation_context(context_mail_id)`, 트리거 `interpretation_purge_reply_summary AFTER INSERT ON event WHEN NEW.type='mail.purged'` — 먼저 `file_relation`에서, 다음 `mail_interpretation`에서 `context_mail_id = json_extract(NEW.payload,'$.mail_id')`인 메일 행을 지운다.

- [ ] **Step 1: 실패 시험 작성**(`test_purged_member_deletes_card_in_same_transaction` 방식)

```python
def test_purged_parent_deletes_reply_summary_in_same_transaction(tmp_path):
    # mail_interpretation: (2, context_mail_id=99), (3, context_mail_id=NULL); file_relation for 2
    c.execute("BEGIN"); publish(c, MAIL_PURGED, {"mail_id": 99})
    assert ids_left == [3] and relations_for_2 == 0
    c.rollback(); assert ids_left == [2, 3]

def test_saved_summary_records_context_mail_id(...):  # MailsJob 실행 뒤 회신의 context_mail_id == 부모 id, 인용 대체면 NULL
```

- [ ] **Step 2: 실패 확인** — `uv run pytest tests/features/interpretation/test_migration.py tests/features/interpretation/test_reply_context.py -v` → FAIL.
- [ ] **Step 3: 구현**.
- [ ] **Step 4: 통과 확인** — 같은 명령 → PASS. 이어서 `uv run pytest tests/features/interpretation tests/features/ingestion -q`.
- [ ] **Step 5: 커밋** — `feat: 회신 대상 완전 삭제 시 회신 요약을 같은 트랜잭션에서 삭제`

### Task 5: 검증·문서

- [ ] `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy` 모두 통과. 이어서 `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`. 샘플 PST가 작업 폴더에 없어 샘플 시험이 건너뛰면 그렇다고 보고한다(연결을 만들었다면 제거는 `cmd /c rmdir`만).
- [ ] `graphify update .`
- [ ] `docs/ARCHITECTURE.md`의 메일 해석 입력 설명이 있으면 "회신 대상 한 통 참고"를 한 줄로 맞춘다. `docs/design-docs/data-model-design.md`의 `mail_interpretation` 열 목록에 `context_mail_id`를 더한다.
- [ ] 커밋 — `docs: 회신 대상 참고 요약 구조 반영`

### Task 6: 측정(실제 모델, 구현 워커)

- 데이터: `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-sumlist`를 같은 폴더 `data-reply`로 복사해 사본만 쓴다. `data`·`data-*` 원본과 `gold` 폴더는 열거나 바꾸지 않는다.
- 설정: `--config-dir C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\config`, 환경 변수는 같은 폴더 `run.sh` 앞부분과 같게. 기존 요약은 `nvidia/nemotron-3.5-super-vl-120b-a12b`로 만들었으므로 새 요약도 같은 메일 해석 연결로 만든다. 설정 폴더에 `prompts/mail_interpretation.md` 덮어쓰기가 있으면 멈추고 묻는다. 8765·8767 서버는 건드리지 않는다.
- 다시 요약: 사본에 해석 단계만 돌려 지문이 바뀐 메일(약 633통)을 다시 만든다. 해석 시간대 등으로 돌지 않으면 혼자 우회하지 말고 묻는다. 걸린 시간과 모델 호출 수, 실패 수를 남긴다.
- 비교 자료(판정하지 않음): 시드 1로 회신 대상이 있는 메일 30통(바꾸기 전 `body` 15통, `llm` 15통)을 고르고, 메일 번호·바꾸기 전 요약·새 요약을 A/B 순서를 시드로 섞어 `reports\reply-pairs.jsonl`(메일 번호, A, B)과 `reports\reply-pairs-key.jsonl`(어느 쪽이 새 것인지)로 쓴다. 판정은 조정자가 한다.
- 읽기·탐색: `reports\sumlist-select.txt` 그대로, `--data-dir <data-reply> --mode bare --repeat 2 --judge local --endpoints "nvidia:9" --report reports\reply-new.jsonl`(나머지 인수는 지난 `sumlist-new` 측정과 같게). 기준은 기존 `reports\sumlist-new*.jsonl`. 측정 결과를 보고 코드·프롬프트를 다시 고치지 않는다.
- 결과는 `docs/exec-plans/2026-12-07-mail-summary-reply-context.md` 끝 "측정 결과" 절에 숫자만(메일 글·이름·주소 없이) 적고 커밋한다.

---

## 측정 결과

### 1. 다시 요약 (`data-reply`, `thinking: false` + `retry_thinking`)

- 데이터·설정: `v1.3.3-bl1206\data-sumlist` 사본 `data-reply`, `config`(`mail_interpretation`: `nvidia` / `nvidia/nemotron-3.5-super-vl-120b-a12b`, `max_tokens: 2048`, `num_ctx: 16384`, `thinking: false`, `response_format: json`, 동시 처리 16).
- 대상 메일: 657통(등재 633통 = 기존 `llm` 345 + `body` 288, 기록 전용 24통). 남은 대기 0통.
- 걸린 시간: 374초(6분 14초).
- 모델 호출(`mail_interpretation`): 792회(1시도 성공 479·실패 154, 2시도 성공 149·실패 5, 3시도 성공 5·실패 0). 입력 679,269 / 출력 528,885토큰. 별도 기존 누락 `thread_card_detail` 1회(성공 1, 입력 4,606 / 출력 208토큰).
- 최종 실패: 0통(전체 1,300통 모두 `done`).
- 방법별 수 변화(전체 1,300통): `llm` 751 → 1,039(+288), `body` 372 → 84(−288), `record_only` 177 → 177(0). `context_mail_id` 기록 610통(인용 대체 47통은 NULL).
- 30쌍 눈가림 비교 자료(시드 1, 바꾸기 전 `body` 15통 + `llm` 15통, A=새것 14 / B=새것 16, 미판정): `reports\reply-pairs.jsonl`, `reports\reply-pairs-key.jsonl`.

### 2. 읽기·탐색 벤치마크 (`bench-explore`, 2회 평균, 괄호는 최소~최대)

- 조건: `data-reply`, `reports\sumlist-select.txt`(142문항: 정답 근거 있음 136·없음 6), `--mode bare --repeat 2 --judge local --endpoints "nvidia:9"`.
- 총 소요 시간: 기준(`sumlist-new`) 1,755.2초, 새(`reply-new`) 1,637초(27분 17초).

| 지표 | 기준 (`sumlist-new`) | 새 (`reply-new`) | 변화 |
|---|---:|---:|---:|
| `sufficient` 수 / 비율 (정답 근거 136문항) | 108.0 (106~110) / 79.7% (78.5~80.9%) | 114.0 (113~115) / 84.1% (83.1~85.2%) | +6.0 / +4.4%p |
| `partial` 수 | 2.0 (0~4) | 0.5 (0~1) | −1.5 |
| `none` 수 | 25.5 (22~29) | 21.0 (20~22) | −4.5 |
| 답 없는 문항 `clean` / `misleading` (6문항) | 3.5 (2~5) / 1.5 (1~2) | 4.0 (4~4) / 1.5 (1~2) | +0.5 / 0.0 |
| 답 없는 문항 `clean` 비율 | 66.7% (50.0~83.3%) | 73.3% (66.7~80.0%) | +6.7%p |
| 실행 실패 / 판정 실패 | 0.5 (0~1) / 1.0 (0~2) | 0.5 (0~1) / 0.5 (0~1) | 0.0 / −0.5 |
| 정답 근거 메일 찾음 (`overlap`) | 76.0% (74.1~77.9%) | 74.2% (72.1~76.3%) | −1.8%p |
| 문항당 도구 호출 수 | 21.78 (21.15~22.41) | 19.52 (19.23~19.80) | −2.26 (−10.4%) |
| 문항당 모델 호출 수 | 11.06 (10.60~11.52) | 10.39 (10.34~10.44) | −0.67 (−6.1%) |
| 문항당 연 메일 수 (`cat`/`head`/`tail`/`sed`) | 4.21 (4.18~4.25) | 4.13 (4.03~4.23) | −0.08 (−1.9%) |
| 문항당 무관한 메일 연 수 (전체 142 / 근거 136) | 3.30 (3.25~3.35) / 3.18 (3.10~3.27) | 3.24 (3.11~3.37) / 3.05 (2.88~3.21) | −0.06 / −0.13 |
| 문항당 입력 토큰 | 101,830.8 (96,703.4~106,958.3) | 89,071.6 (88,419.7~89,723.5) | −12,759.2 (−12.5%) |
| 문항당 평균 시간(초) | 49.73 (47.75~51.72) | 45.39 (44.21~46.57) | −4.34 (−8.7%) |
| 상한 도달(20회) 문항 수 | 32.0 (27~37) | 31.0 (30~32) | −1.0 |

- 실행 실패 1건: 2회차 `QA-E02-01`. 판정 실패 1건: 2회차 `QA-V11-NF-07`(답 없는 문항).
- 답 없는 문항 6개 판정(1회차 / 2회차): `QA-V11-NF-01`(clean / clean), `QA-V11-NF-07`(clean / judge_failed), `QA-V12-R-01`(misleading / clean), `QA-V12-R-02`(clean / clean), `QA-V12-R-03`(misleading / misleading), `QA-V12-R-04`(clean / clean).
- **얻음 (27문항)**: `EXT-RC-05`(1/2→2/2, 기준 흔들림), `QA-B10-12`(1/2→2/2, 기준 흔들림), `QA-E04-01`(1/2→2/2, 기준 흔들림), `QA-E04-02-R2`(1/2→2/2, 기준 흔들림), `QA-E09-02`(1/2→2/2, 기준 흔들림), `QA-P03-01`(0/2→2/2), `QA-S02-01-R2`(0/2→2/2), `QA-S02-03`(1/2→2/2, 기준 흔들림), `QA-S06-01-R2`(1/2→2/2, 기준 흔들림), `QA-S08-01-R2`(1/2→2/2, 기준 흔들림), `QA-V11-A01-03`(1/2→2/2, 기준 흔들림), `QA-V11-A04-03`(1/2→2/2, 기준 흔들림), `QA-V11-A07-01`(0/2→1/2), `QA-V11-AS-10`(0/2→1/2), `QA-V11-B06`(1/2→2/2, 기준 흔들림), `QA-V11-B10`(1/2→2/2, 기준 흔들림), `QA-V11-B12`(1/2→2/2, 기준 흔들림), `QA-V11-C02`(0/2→2/2), `QA-V11-E-02`(1/2→2/2, 기준 흔들림), `QA-V11-L-08`(0/2→2/2), `QA-V11-NF-01`(1/2→2/2, 기준 흔들림), `QA-V12-M-07`(1/2→2/2, 기준 흔들림), `QA-V12-R-02`(1/2→2/2, 기준 흔들림), `QA-V12-Y-03`(1/2→2/2, 기준 흔들림), `QA-V12-Z12-01`(0/2→1/2), `QA-V12-Z12-03`(0/2→2/2), `QA-V12-Z17-06`(1/2→2/2, 기준 흔들림).
- **잃음 (17문항)**: `EXT-TS-01`(2/2→1/2), `QA-B10-15`(2/2→1/2), `QA-B10-16`(2/2→1/2), `QA-C08-01`(2/2→1/2), `QA-D03-02`(2/2→1/2), `QA-E02-01`(2/2→1/2, 2회차 실행 실패), `QA-E03-01`(2/2→0/2), `QA-E11-03`(2/2→1/2), `QA-S03-01-R2`(2/2→0/2), `QA-V11-A07-02`(2/2→1/2), `QA-V11-B01`(2/2→1/2), `QA-V11-B03`(1/2→0/2, 기준 흔들림), `QA-V11-D02-01`(2/2→1/2), `QA-V12-R-01`(2/2→1/2), `QA-V12-Z15-03`(2/2→1/2), `QA-V12-Z16-02`(1/2→0/2, 기준 흔들림), `QA-V12-Z9-01`(2/2→1/2).
- 완전 얻음(0/2→2/2) 5문항(`QA-P03-01`, `QA-S02-01-R2`, `QA-V11-C02`, `QA-V11-L-08`, `QA-V12-Z12-03`), 완전 잃음(2/2→0/2) 2문항(`QA-E03-01`, `QA-S03-01-R2`).

### 3. 추가 측정: 생각 켬 다시 요약 (`data-reply-think`, `thinking: true`, `max_tokens: 2048`)

- 설정: 기존 `config-think` 폴더가 존재(08:25 `thread_card_issues` 실험용)해 `config`를 `config-reply-think`로 복사하고 `mail_interpretation.thinking: false → true` 한 줄만 변경.
- 대상 메일: 657통(등재 633통, 기록 전용 24통). 걸린 시간: 1,153.3초(19분 13초).
- 모델 호출(`mail_interpretation`): 1,160회(성공 555, 실패 605). 입력 431,859 / 출력 745,930토큰(`LengthFinishReasonError` 실패 호출은 SDK 응답 토큰 0으로 기록됨).
  - 1시도(633통): 성공 269, 실패 364(`LengthFinishReasonError` 360, `ValueError` 4).
  - 2시도(364통): 성공 201, 실패 163(`LengthFinishReasonError` 162, `ValueError` 1).
  - 3시도(163통): 성공 85, 실패 78(`LengthFinishReasonError` 78).
- 최종 실패: 78통(12.3%, 전원 `LengthFinishReasonError`). 완료 1,222통(`llm` 961, `body` 84, `record_only` 177).
- 파일 수별 1시도 실패 / 최종 실패: 0개 266/521(51.1%) / 37(7.1%), 1개 81/94(86.2%) / 31(33.0%), 2개 12/12(100.0%) / 5(41.7%), 3개+ 5/6(83.3%) / 5(83.3%).
- 30쌍 비교 자료(시드 2, 동일 30통, A=새것 16 / B=새것 14, 최종 실패 2통 포함: `mail:55`, `mail:432`, 미판정): `reports\reply-think-pairs.jsonl`, `reports\reply-think-pairs-key.jsonl`.

### 3b. 추가 측정: 생각 켬 출력 한도 상향 (`data-reply-think2`, `thinking: true`, `max_tokens: 14336`, `num_ctx: 28672`)

- 설정: `config-reply-think`를 `config-reply-think2`로 복사하고 `mail_interpretation`의 `max_tokens: 2048 → 14336`(2,048 + 기본 생각 한도 12,288)과 `num_ctx: 16384 → 28672`(입력 한도 `input_limit=8,578`자를 `data-reply`와 동일하게 유지) 두 값만 변경.
- 대상 메일: 657통(등재 633통, 기록 전용 24통). 걸린 시간: 1,439.6초(24분 0초).
- 모델 호출(`mail_interpretation`): 652회(성공 633, 실패 19). 입력 513,072 / 출력 1,917,038토큰. 별도 기존 누락 `thread_card_detail` 1회(성공 1, 입력 4,606 / 출력 255토큰).
  - 1시도(633통): 성공 614(97.0%), 실패 19(3.0%, 전원 `ValueError`, `LengthFinishReasonError` 0건).
  - 2시도(19통): 성공 19, 실패 0.
- 최종 실패: 0통(전체 1,300통 모두 `done`: `llm` 1,039, `body` 84, `record_only` 177).
- 1시도 실패 분포: `reply_to` 있음 19/633(3.0% — `parent` 19/589=3.2%, `quote` 0/44=0.0%; 짧은 회신≤100자 0/288=0.0%, 긴 회신>100자 19/345=5.5%; 파일 수별 0개 12/521=2.3%, 1개 6/94=6.4%, 2개 1/12=8.3%, 3개+ 0/6=0.0%) vs `reply_to` 없음(기준선 유지) 54/463(11.7%).
- 1시도 실패 19통 단건 재현(`thinking: true`, `max_tokens: 14336`): 19/19 통과(재현 실패 0건, 파일 수별 `relations` 오류 0건).
- 30쌍 비교 자료(시드 3, 동일 30통, A=새것 15 / B=새것 15, 실패 0통, 미판정): `reports\reply-think2-pairs.jsonl`, `reports\reply-think2-pairs-key.jsonl`.

### 4. 추가 분석: 첫 시도 실패 원인 분류

- `reply_to` 유무별 1시도 실패율(`thinking: false`):
  - `reply_to` 있음(`data-reply` 새 실행): 154/633(24.3%) — `parent` 153/589(26.0%), `quote` 1/44(2.3%); 짧은 회신(≤100자) 15/288(5.2%) vs 긴 회신(>100자) 139/345(40.3%).
  - `reply_to` 없음(기준선 유지 메일): 54/463(11.7%). 기준선 전체(`reply_to` 도입 전): 103/830(12.4%).
- 파일 수별 1시도 실패율(`data-reply` `reply_to` 있음 / 기준선 `reply_to` 없음):
  - 0개: 94/521(18.0%) / 20/259(7.7%)
  - 1개: 47/94(50.0%) / 10/129(7.8%)
  - 2개: 8/12(66.7%) / 18/51(35.3%)
  - 3개+: 5/6(83.3%) / 6/24(25.0%)
- `data-reply` 1시도 실패 154통 단건 재현(`thinking: false`, 현재 프롬프트): 통과 66, 실패 88(57.1%). 재현 실패 88건 **전부 `summary_over_100`**(`relations`·JSON·빈 응답·출력 한도 오류 0건). 초과 길이 분포(n=88): 최소 101자, 중앙값 132.5자, p90 196자, 최대 277자. 파일 수별 `relations` 오류율 0/94·0/47·0/8·0/5(모두 0.0%).
- 기준선(`reply_to` 없음, V10 프롬프트, `thinking: false`) 1시도 실패 54통 중 시드 1 표본 30통 재현: 통과 22, 실패 8(26.7%) — `summary_over_100` 7건(최소 109자, 중앙값 111.0자, p90 146자, 최대 146자), `relations_no_array` 1건(파일 0개 1/14=7.1%, 파일 1개+ 0%).
- `data-reply-think`(`thinking: true`, `max_tokens: 2048`) 1시도 실패 364통: `LengthFinishReasonError` 360건(98.9%), `ValueError` 4건(1.1%). `thinking: true`를 처음부터 설정하면 `retry_thinking`의 출력 한도 가산(+12,288)이 적용되지 않아 `max_tokens: 2048`에서 생각 토큰이 끊긴다.
- 제안(코드·프롬프트 미변경): (1) `thinking: false` 1시도 실패의 본질은 긴 회신·첨부 동반 메일의 100자 초과이므로 프롬프트 길이 강조 또는 생각 켬 적용 시 `max_tokens` 상향(또는 `thinking_budget` 설정)을 검토할 것, (2) `thinking: true`를 직접 켤 때도 게이트웨이/기본 설정에서 출력 한도가 생각 분량을 수용하도록 분리할 것.

### 5. 요약 검증 상한 100자 → 150자 측정 (`data-reply-150`, `thinking: false`, 원래 `config` 그대로)

- 조건: `data-sumlist` 사본 `data-reply-150`, 원래 `config`(`thinking: false`, `max_tokens: 2048`, `num_ctx: 16384`, 프롬프트 미변경), `MAIL_SUMMARY_MAX_CHARS = 150` + 마이그레이션 10(`53e6bfd`). 비교 쌍 미생성.

| 지표 (대상 657통: 등재 633·기록 전용 24) | `data-reply` (100자 검증) | `data-reply-150` (150자 검증) | 변화 |
|---|---:|---:|---:|
| 걸린 시간(초) | 374.0 | 205.8 | −168.2 (−45.0%) |
| 총 모델 호출(`mail_interpretation`) | 792 | 670 | −122 (−15.4%) |
| 1시도 성공 / 실패 (예외) | 479 / 154 (`ValueError` 154) | 596 / 37 (`ValueError` 37) | +117 / −117 (−76.0%) |
| 재시도 수 (2시도 / 3시도) | 159 (154 / 5) | 37 (37 / 0) | −122 (−76.7%) |
| 최종 실패 수 | 0 | 0 | 0 |
| 입력 토큰 합계 | 679,269 | 535,994 | −143,275 (−21.1%) |
| 출력 토큰 합계 | 528,885 | 177,846 | −351,039 (−66.4%) |
| 짧은 회신(≤100자) 1시도 실패 | 15/288 (5.2%) | 0/288 (0.0%) | −5.2%p |
| 긴 회신(>100자) 1시도 실패 | 139/345 (40.3%) | 37/345 (10.7%) | −29.6%p |
| 요약 길이 (최소 / 중앙값 / p90 / 최대) | 5 / 67.0 / 91 / 100 | 17 / 74.0 / 118 / 149 | +7.0 중앙값 / +49 최대 |
| 100자 초과 요약 수 (633통 중) | 0 (0.0%) | 128 (20.2%) | +128 |

- `data-reply-150` 100자 초과 분포(128건): 101~120자 69건, 121~140자 48건, 141~150자 11건. 별도 기존 누락 `thread_card_detail` 1회(성공 1, 입력 4,606 / 출력 145토큰).

### 6. 회신 대상만 첫 시도 생각 켬 (`data-reply-mixed`, 원래 `config` 그대로, 150자 검증 + `think_first`)

- 조건: `data-sumlist` 사본 `data-reply-mixed`, 원래 `config`(`thinking: false`, `max_tokens: 2048`, `num_ctx: 16384`, `input_limit=8,578`, 설정 파일 무변경), `1b1e787`.
- 대상 메일: 657통(등재 633통 = 기존 `llm` 345 + `body` 288, 기록 전용 24통). 걸린 시간: 1,423.1초(23분 43초).
- 모델 호출(`mail_interpretation`):
  - 생각 켬(`thinking: true`, `max_tokens: 14336`): 1시도 성공 **633/633**(검증 실패 `ValueError` 0건, 2시도 0건), 일시 전송 오류 재전송(`OpenAIAPIError`) 3건. 입력 **489,825** / 출력 **1,839,999토큰**.
  - 생각 끔(`thinking: false`): **0건**(지문 변경 대상 중 등재 633통은 모두 회신 대상 있음, 기록 전용 24통은 모델 호출 없음; 회신 대상 없는 기존 메일 463통은 지문 불변).
  - 별도 기존 누락 `thread_card_detail` 1회(`thinking: false`, `max_tokens: 1024`, 성공 1, 입력 4,606 / 출력 328토큰).
- 최종 실패: **0통**(전체 1,300통 `done`: `llm` 1,039, `body` 84, `record_only` 177).
- 요약 길이 분포(633통): 최소 30, 중앙값 71.0, p90 93, 최대 141, 100자 초과 11/633건(1.7% — 101~120자 10건, 121~140자 0건, 141~150자 1건).
- 30쌍 비교 자료(시드 4, 동일 30통, A=새것 15 / B=새것 15, 실패 0통, 미판정): `reports\reply-mixed-pairs.jsonl`, `reports\reply-mixed-pairs-key.jsonl`.

#### 읽기·탐색 벤치마크 (`reply-mixed` vs `sumlist-new` vs `reply-new`, 142문항 × 2회, 괄호는 최소~최대)

- 총 소요 시간: `sumlist-new` 1,755.2초, `reply-new` 1,637.0초, `reply-mixed` 1,898.8초(31분 39초).

| 지표 | `sumlist-new` (기준) | `reply-new` (생각 끔·100자) | `reply-mixed` (회신 생각 켬·150자) |
|---|---:|---:|---:|
| `sufficient` 수 / 비율 (136문항) | 108.0 (106~110) / 79.7% (78.5~80.9%) | 114.0 (113~115) / 84.1% (83.1~85.2%) | 108.0 (108~108) / 79.4% (79.4~79.4%) |
| `partial` 수 | 2.0 (0~4) | 0.5 (0~1) | 3.0 (2~4) |
| `none` 수 | 25.5 (22~29) | 21.0 (20~22) | 25.0 (24~26) |
| 답 없는 문항 `clean` / `misleading` (6문항) | 3.5 (2~5) / 1.5 (1~2) | 4.0 (4~4) / 1.5 (1~2) | 4.5 (4~5) / 0.0 (0~0) |
| 답 없는 문항 `clean` 비율 | 66.7% (50.0~83.3%) | 73.3% (66.7~80.0%) | 100.0% (100.0~100.0%) |
| 실행 실패 / 판정 실패 | 0.5 (0~1) / 1.0 (0~2) | 0.5 (0~1) / 0.5 (0~1) | 0.0 (0~0) / 1.5 (1~2) |
| 정답 근거 메일 찾음 (`overlap`) | 76.0% (74.1~77.9%) | 74.2% (72.1~76.3%) | 75.0% (73.5~76.5%) |
| 문항당 도구 호출 수 | 21.78 (21.15~22.41) | 19.52 (19.23~19.80) | 20.89 (19.86~21.92) |
| 문항당 모델 호출 수 | 11.06 (10.60~11.52) | 10.39 (10.34~10.44) | 10.81 (10.60~11.02) |
| 문항당 연 메일 수 (`cat`/`head`/`tail`/`sed`) | 4.21 (4.18~4.25) | 4.13 (4.03~4.23) | 4.20 (4.12~4.28) |
| 문항당 무관한 메일 연 수 (전체 142 / 근거 136) | 3.30 / 3.18 | 3.24 / 3.05 | 3.27 / 3.14 |
| 문항당 입력 토큰 | 101,830.8 (96,703.4~106,958.3) | 89,071.6 (88,419.7~89,723.5) | 96,192.6 (93,069.7~99,315.5) |
| 문항당 평균 시간(초) | 49.73 (47.75~51.72) | 45.39 (44.21~46.57) | 51.04 (47.87~54.21) |
| 상한 도달(20회) 문항 수 | 32.0 (27~37) | 31.0 (30~32) | 30.5 (29~32) |

- 실행 실패 0건. 판정 실패: 1회차 `QA-V12-R-02`(1건), 2회차 `QA-V11-NF-07`·`QA-V12-R-03`(2건, 모두 답 없는 문항).
- 답 없는 문항 6개 판정(1회차 / 2회차): `QA-V11-NF-01`(clean / clean), `QA-V11-NF-07`(clean / judge_failed), `QA-V12-R-01`(clean / clean), `QA-V12-R-02`(judge_failed / clean), `QA-V12-R-03`(clean / judge_failed), `QA-V12-R-04`(clean / clean). `misleading` 0건.
- **`reply-mixed` vs `sumlist-new` 얻음 (21문항)**: `EXT-RC-05`(1/2→2/2, 기준 흔들림), `QA-E04-01`(1/2→2/2, 기준 흔들림), `QA-P03-01`(0/2→1/2), `QA-S02-01-R2`(0/2→1/2), `QA-S06-01-R2`(1/2→2/2, 기준 흔들림), `QA-S08-01-R2`(1/2→2/2, 기준 흔들림), `QA-V11-A04-03`(1/2→2/2, 기준 흔들림), `QA-V11-B06`(1/2→2/2, 기준 흔들림), `QA-V11-B10`(1/2→2/2, 기준 흔들림), `QA-V11-B11`(1/2→2/2, 기준 흔들림), `QA-V11-B12`(1/2→2/2, 기준 흔들림), `QA-V11-E-05`(1/2→2/2, 기준 흔들림), `QA-V11-L-08`(0/2→2/2), `QA-V11-NF-01`(1/2→2/2, 기준 흔들림), `QA-V12-R-03`(0/2→1/2), `QA-V12-Y-03`(1/2→2/2, 기준 흔들림), `QA-V12-Z10-01`(1/2→2/2, 기준 흔들림), `QA-V12-Z12-01`(0/2→1/2), `QA-V12-Z16-02`(1/2→2/2, 기준 흔들림), `QA-V12-Z17-01`(1/2→2/2, 기준 흔들림), `QA-V12-Z17-06`(1/2→2/2, 기준 흔들림).
- **`reply-mixed` vs `sumlist-new` 잃음 (14문항)**: `QA-B10-16`(2/2→0/2), `QA-N02-01`(2/2→1/2), `QA-P03-03`(2/2→0/2), `QA-P06-01`(2/2→1/2), `QA-S03-01-R2`(2/2→1/2), `QA-V11-A04-02`(2/2→0/2), `QA-V11-A06-02`(2/2→0/2), `QA-V11-A07-02`(2/2→1/2), `QA-V11-B01`(2/2→0/2), `QA-V11-B03`(1/2→0/2, 기준 흔들림), `QA-V12-M-04`(2/2→1/2), `QA-V12-Z10-02`(2/2→0/2), `QA-V12-Z12-02`(1/2→0/2, 기준 흔들림), `QA-V12-Z15-03`(2/2→1/2). (완전 얻음 1: `QA-V11-L-08`, 완전 잃음 6: `QA-B10-16`, `QA-P03-03`, `QA-V11-A04-02`, `QA-V11-A06-02`, `QA-V11-B01`, `QA-V12-Z10-02`.)
- **`reply-mixed` vs `reply-new` 얻음 (17문항)**: `EXT-TS-01`(1/2→2/2*), `QA-B10-15`(1/2→2/2*), `QA-C08-01`(1/2→2/2*), `QA-D03-02`(1/2→2/2*), `QA-E02-01`(1/2→2/2*), `QA-E03-01`(0/2→2/2), `QA-E11-03`(1/2→2/2*), `QA-S03-01-R2`(0/2→1/2), `QA-V11-B11`(1/2→2/2*), `QA-V11-D02-01`(1/2→2/2*), `QA-V11-E-05`(1/2→2/2*), `QA-V12-R-01`(1/2→2/2*), `QA-V12-R-03`(0/2→1/2), `QA-V12-Z10-01`(1/2→2/2*), `QA-V12-Z16-02`(0/2→2/2), `QA-V12-Z17-01`(1/2→2/2*), `QA-V12-Z9-01`(1/2→2/2*).
- **`reply-mixed` vs `reply-new` 잃음 (24문항)**: `QA-B10-12`(2/2→1/2), `QA-B10-16`(1/2→0/2*), `QA-E04-02-R2`(2/2→1/2), `QA-E09-02`(2/2→1/2), `QA-N02-01`(2/2→1/2), `QA-P03-01`(2/2→1/2), `QA-P03-03`(2/2→0/2), `QA-P06-01`(2/2→1/2), `QA-S02-01-R2`(2/2→1/2), `QA-S02-03`(2/2→1/2), `QA-V11-A01-03`(2/2→1/2), `QA-V11-A04-02`(2/2→0/2), `QA-V11-A06-02`(2/2→0/2), `QA-V11-A07-01`(1/2→0/2*), `QA-V11-AS-10`(1/2→0/2*), `QA-V11-B01`(1/2→0/2*), `QA-V11-C02`(2/2→0/2), `QA-V11-E-02`(2/2→1/2), `QA-V12-M-04`(2/2→1/2), `QA-V12-M-07`(2/2→1/2), `QA-V12-R-02`(2/2→1/2), `QA-V12-Z10-02`(2/2→0/2), `QA-V12-Z12-02`(1/2→0/2*), `QA-V12-Z12-03`(2/2→0/2). (완전 얻음 2: `QA-E03-01`, `QA-V12-Z16-02`; 완전 잃음 6: `QA-P03-03`, `QA-V11-A04-02`, `QA-V11-A06-02`, `QA-V11-C02`, `QA-V12-Z10-02`, `QA-V12-Z12-03`.)

### 7. 조정자 눈가림 판정 (동일 30통, 바꾸기 전 요약 대 새 요약)

| 실행 | 같거나 나음 | 바꾸기 전 `body` 15통 | 바꾸기 전 `llm` 15통 | 새 요약 쪽 귀속 오류 |
|---|---|---|---|---|
| `data-reply` (생각 끔) | 20/30 | 13/15 | 7/15 | 5 |
| `data-reply-think2` (전부 생각 켬) | 28/30 | 15/15 | 13/15 | 1 |
| `data-reply-mixed` (회신만 생각 켬, 채택) | 28/30 (나음 26, 같음 2) | 15/15 | 13/15 | 1 |

- `data-reply-mixed`에서 진 2통: 하나는 보낸 사람의 참석을 다른 사람의 참석으로 적은 귀속 오류, 하나는 표의 한 조합을 빠뜨린 누락. 바꾸기 전 요약이 비어 있던 빈 본문 메일 2통은 새 요약이 무엇을 전달·수락하는지 적었다.
- 읽기·탐색 벤치마크의 근거 충분 비율은 `reply-mixed` 79.4%로 `sumlist-new` 79.7%와 같고 `reply-new` 84.1%보다 낮았다. 실행 간 흔들림이 커서 요약 품질 개선이 벤치마크 점수로 확인되지는 않았다.

### 8. 병합 (2026-12-08)

- `replyctx`를 master에 병합(5f63fc8). 샘플 PST가 있는 메인 폴더에서 시험 3단계를 다시 돌리다가, 작업 폴더에서 건너뛰어졌던 `test_signature_and_input_change`가 실패했다. 짧은 회신이 모두 모델 요약으로 바뀌어 샘플에 `body` 방법 메일이 남지 않았기 때문이다. 회신 대상이 없는 메일을 골라 본문을 줄이도록 시험을 고쳤다.
- 고친 뒤 결과: 빠른 시험 4097 통과(162 건너뜀), slow 50 통과, timing 58 통과, ruff·형식·lint-imports·mypy 통과.
- 남은 일: 설정에서 `thinking: true`를 직접 켜면 출력 한도에 생각 몫이 더해지지 않는다(3절 실패 원인). 로컬 `gemma4:e4b`에서 생각 모드의 비용·효과는 측정하지 않았다.
