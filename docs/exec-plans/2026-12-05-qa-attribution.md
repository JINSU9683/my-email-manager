---
type: Execution Plan
title: 출처 사후 짝짓기
description: 근거 번호 없는 문장을 되돌리지 않고, 대화에서 본 근거·메일 안에서 글자 비교로 후보 근거를 붙여 근거 확인에 넘긴다(규칙 4 되돌림 대체)
status: completed
last_updated: 2026-12-05
---

# 출처 사후 짝짓기 구현 계획

> **에이전트 작업자에게:** 이 계획은 작업 단위로 실행한다(superpowers:executing-plans 또는 subagent-driven-development). 단계는 `- [x]` 상자로 표시한다. 계획과 설계 절을 함께 읽는다.

**Goal:** 규칙 4 되돌림(메인 호출 한 번)을 없애고, 번호 없는 문장에 코드가 후보 근거를 붙여 기존 근거 확인으로 판정한다.

**Architecture:** 순수 모듈 `domain/attribution.py`가 토큰 비교로 후보를 고른다. `domain/answer.py`는 번호 없는 문장의 위치를 기억해 원래 Markdown에 근거 표시를 끼워 넣고(`annotate`), 그 글을 다시 `parse_draft`해 보통 단위로 만든다. `graph.py`는 규칙 4 자리에서 이것을 부르고, 못 짝지은 문장은 기존 "근거 확인 뒤 한 번 되돌림" 조건에 합친다.

**Tech Stack:** Python 3.12, LangGraph `StateGraph`, pytest(가짜 `FakeLlm`, `FakeRead`)

**Spec:** [질문 탭 설계 — 출처 사후 짝짓기](../design-docs/agent-qa-design.md#출처-사후-짝짓기-2026-12-05-사용자-결정). 계획과 설계가 다르면 설계를 따르고 조정자에게 알린다.

## 측정한 출발점

2026-12-05 master `f3d81c8` 개발 세트 3회(`mailmgr-eval/qa-review-dev/reports/review-base.r*.jsonl`): 225턴, 턴 시간 중앙값 39.2초, 메인 호출 평균 4.08, 규칙 4 되돌림 약 149번, 최종 답에서 빠진 번호 없는 문장 131개, `partial` 123턴.

## 전역 제약

- 짝짓기는 모델을 부르지 않는다. 모델 호출은 지금의 근거 확인·답 점검뿐이다.
- 상한: 후보 근거 `MAX_CANDIDATES = 3`, 한 번의 짝짓기에서 새로 등록하는 근거 `MAX_NEW_EVIDENCE = 10`, 2층에서 보는 메일 `MAX_SEEN_MAILS = 50`(최근 본 것부터), 메일 하나(본문+첨부 글 합)에서 보는 글 `MAX_MAIL_CHARS = 200_000`, 장부에 저장하는 본 메일 `MAX_SAVED_OBSERVED = 200`(최근 것).
- 2층 후보는 장부가 본 메일(`Ledger.seen_mails`)에서만 고른다. 검색 포트를 부르지 않는다.
- 규칙 3·5·11·12, 근거 확인·답 점검의 판정 방식, `src/mailmgr/prompts/*.md`는 바꾸지 않는다.
- `features/qa/domain/attribution.py`는 표준 라이브러리와 `features/qa/domain/*`만 import한다. `features/qa`는 다른 기능 모듈이나 `app/`을 import하지 않는다(`uv run lint-imports`).
- 자동 시험은 가짜 LLM이나 로컬 모델만 쓴다. 외부 API·`codex exec`를 시험에 붙이지 않는다. Python은 `uv run`(프로젝트 `.venv`)으로만 실행한다.
- 사용자·모델에게 보이는 글은 한국어. 규칙 4 메시지의 문구(`correction`의 첫 세 부분)는 그대로 쓴다.
- 작업마다 커밋한다. 브랜치는 `qa-attribution`. 커밋 메시지 끝에 저장소 규칙의 공동 저자 줄을 붙인다.

## 시험에서 다루지 않아 놓치기 쉬운 것

1. 근거가 많은 장부에서 흔한 숫자 하나("2")만 필수 토큰인 문장이 아무 근거에나 붙는 것 → 보조 토큰 겹침 순으로 3개만. 작업 2 `test_ranks_by_support_overlap_and_caps_three`.
2. 이어 묻기에서 `restrict`로 숨긴 근거·본 메일이 후보가 되는 것 → 후보가 아니어야 한다. 작업 2 `test_hidden_evidence_is_not_candidate`, 작업 3 `test_restrict_hides_observed_mails`.
3. 2층 줄이 300자를 넘거나 8자 미만이라 등록이 안 되는 것 → 오류 없이 후보 없음. 작업 2 `test_unregistrable_mail_line_is_skipped`.
4. 값이 다른 숫자가 정규화로 같아지는 것("3,100"과 "3,100만") → 다른 토큰. 작업 2 `test_number_normalization`.
5. 목록 항목 하나를 지울 때 빈 `- `가 남는 것 → 줄째 지운다. 작업 1 `test_annotate_drop_removes_whole_list_line`.

---

### 작업 1: 답 파싱 — 구조 줄, 문장 위치, 근거 표시 끼워 넣기

**Files:**
- Modify: `src/mailmgr/features/qa/domain/answer.py` (`Draft`, `parse_draft`, 새 `annotate`, 새 `neighbor_units`)
- Test: `tests/features/qa/test_answer.py`

**Interfaces:**
- Produces:
  - `Draft.spans: tuple[tuple[int, int], ...] = ()` — `unsourced`와 같은 순서. 원래 Markdown에서 그 문장 글의 `[start, end)` 글자 위치. `end`는 근거 표시를 끼울 자리(문장 끝 문장부호 뒤, 뒤 공백 앞. 표 행은 마지막 칸 글 끝).
  - `Draft.dropped_lines: int = 0` — 구조로 지운 줄과 굵은 제목 줄 수.
  - `annotate(markdown: str, draft: Draft, cite: Mapping[int, Sequence[int]], drop: Collection[int]) -> str` — `cite`의 키·`drop`의 원소는 `draft.unsourced` 첨자. `cite[i]`이면 `spans[i][1]`에 `" [n][m]"`을 끼우고, `drop`이면 그 글을 지운다(지운 뒤 줄에 목록 기호·표 기호·공백만 남으면 줄째 지운다).
  - `neighbor_units(draft: Draft, index: int) -> tuple[int, ...]` — `unsourced[index]` 바로 앞뒤(`_order` 기준)에서 같은 문단이나 목록에 속한 단위 첨자. 빈 줄, 제목, 굵은 제목과 구분선을 넘지 않는다.

- [x] **단계 1: 실패하는 시험 쓰기**

```python
MD = (
    "납품은 5월입니다. [1]\n\n값은 3,100만 원입니다.\n\n- 항목 A [1]\n- 항목 B\n\n"
    "| 팀 | 값 |\n|---|---|\n| 충전 | 3,100만 |"
)

def test_unsourced_spans_and_annotate_round_trip():
    d = parse_draft(MD, known=[1, 2, 3])
    assert d.unsourced == ("값은 3,100만 원입니다.", "항목 B", "충전 | 3,100만")
    assert [MD[s:e] for s, e in d.spans] == list(d.unsourced)
    d2 = parse_draft(annotate(MD, d, {0: (2,), 1: (1,), 2: (3,)}, drop=()), known=[1, 2, 3])
    assert d2.unsourced == ()
    assert [u.evidence for u in d2.units] == [(1,), (2,), (1,), (1,), (3,)]

def test_annotate_drop_removes_whole_list_line():
    d = parse_draft(MD, known=[1, 2, 3])
    out = annotate(MD, d, {}, drop={1})
    assert "- 항목 B" not in out and "- \n" not in out and not out.rstrip().endswith("-")
    assert parse_draft(out, known=[1, 2, 3]).unsourced == ("값은 3,100만 원입니다.", "충전 | 3,100만")

def test_structure_lines_are_not_unsourced():
    md = '**부탁 내용**\n- 자료 보내기 [1]\n\n---\n\nnot_found: ["명단"]\n\n**'
    d = parse_draft(md, known=[1])
    assert d.unsourced == () and d.dropped_lines == 4
    assert kept_markdown(d, [0]).startswith("**부탁 내용**")
    assert kept_markdown(d, []) == ""

def test_neighbor_units_stop_at_blank_line():
    d = parse_draft("가는 다. [1]\n나는 라.\n\n마는 바.", known=[1])
    assert neighbor_units(d, 0) == (0,)
    assert neighbor_units(d, 1) == ()
```

- [x] **단계 2: 실패 확인** — `uv run pytest -n 0 tests/features/qa/test_answer.py -k "spans or annotate or structure_lines or neighbor"` → `annotate`·`neighbor_units` import 실패 또는 단언 실패.
- [x] **단계 3: 구현** — `parse_draft`에서:
  - 구조 줄: `*`·`_`·`-`·`=`·`#`·`|`·`>`·백틱·공백을 뺀 뒤 글자·숫자가 없는 줄, 앞뒤 공백을 뺀 글이 `not_found`(대소문자 무시)로 시작하는 줄은 건너뛴다(조각·단위·`unsourced` 없음).
  - 굵은 제목 줄: 줄 전체가 `**…**`(뒤 `:` 허용)이고 안 글이 40자 이하면 제목 줄처럼 `structure`로 두고, 종속 범위는 다음 제목 줄·굵은 제목 줄 또는 문서 끝까지다.
  - 두 경우 모두 `dropped_lines`에 센다.
  - `add`가 출처 없는 글을 받을 때 원래 Markdown의 위치를 `spans`에 남긴다(목록 항목·표 행·문단 꼬리 각각).
- [x] **단계 4: 통과 확인** — 같은 명령 PASS, 그리고 `uv run pytest -n 0 tests/features/qa/test_answer.py` 전체 PASS. 굵은 제목·`---` 줄을 출처 없는 단위로 셌던 기존 시험이 깨지면 새 규칙에 맞게 단언을 고치고 커밋 메시지에 적는다.
- [x] **단계 5: 커밋** `feat(qa): 답 파싱이 구조 줄을 거르고 번호 없는 문장 위치를 기억함`

### 작업 2: 짝짓기 모듈(순수)

**Files:**
- Create: `src/mailmgr/features/qa/domain/attribution.py`
- Test: `tests/features/qa/test_attribution.py`

**Interfaces:**
- Consumes: 작업 1의 `Draft.spans`, `neighbor_units`. 장부의 `Ledger.numbers`, `Ledger.get`, `Ledger.add_passage`(기존).
- Produces:
  - 상수 `MAX_CANDIDATES = 3`, `MAX_NEW_EVIDENCE = 10`, `MAX_SEEN_MAILS = 50`, `MAX_MAIL_CHARS = 200_000`(뒤 둘은 작업 4가 2층 글을 모을 때 쓴다).
  - `@dataclass(frozen=True) class Tokens: required: frozenset[str]; support: frozenset[str]`
  - `tokens(text: str) -> Tokens`
  - `is_absence(text: str) -> bool`
  - `evidence_text(evidence: Evidence) -> str` — 머리글 값들, `table_header`, `text`, `label`, 계산이면 `conditions`의 `expression`·`result`를 공백으로 이은 글.
  - `@dataclass(frozen=True) class MailSource: mail_id: int; text: str; header: Mapping[str, object]; owner_kind: str = "mail"; part: str = "mail_body"; attachment_id: int | None = None; blob_hash: str | None = None`
  - `@dataclass(frozen=True) class Attribution: cite: Mapping[int, tuple[int, ...]]; drop: frozenset[int]; absence: int; ledger: int; mail: int; unmatched: int`
  - `attribute(draft: Draft, ledger: Ledger, mail_sources: Callable[[], Sequence[MailSource]], *, max_new: int = MAX_NEW_EVIDENCE) -> Attribution` — `mail_sources`는 2층이 필요할 때 한 번만 부른다.

**토큰 규칙**(설계 그대로):
- 필수: 숫자(쉼표 제거, `만`=×10⁴·`억`=×10⁸을 곱한 정수 글자, 소수는 끝 0 제거: `3,100만`→`31000000`, `31,000,000원`→`31000000`, `99.0`→`99`), 날짜(`5/29`·`5월 29일`·`2026-05-29`·`2026.05.29` → `d:5-29`, 연도가 있으면 `y:2026`도. 날짜에 쓴 숫자는 숫자 토큰으로 따로 내지 않음), 시각(`9:00` → `t:9:00`), 영문·숫자 코드(`B-02`, `NR4`, `AB-123X` → 소문자 그대로, 안의 숫자를 따로 내지 않음), 영문 3자 이상 낱말(소문자).
- 보조: 한글 2자 이상 어절에서 끝 조사(`에서`·`으로`·`은`·`는`·`이`·`가`·`을`·`를`·`의`·`에`·`로`·`와`·`과`·`도`, 긴 것 먼저) 하나를 뗀 것(뗀 뒤 2자 이상일 때만).
- 모든 비교 전 NFC·소문자.

**없음 문장**은 `메일|원문|근거|자료|첨부`를 포함하고 마지막 서술어가 `찾지 못했|확인할 수 없|확인되지 않|명시되(어 있)?지 않|언급되지 않|나와 있지 않`에 해당한다. 어미와 끝 문장부호를 허용한다. 뒤에 다른 서술어가 이어지면 일반 짝짓기로 넘긴다.

**고르기**(문장 `i`마다, 순서대로). 1층은 짝짓기를 시작할 때의 `ledger.numbers`다(이번 짝짓기에서 2층으로 새로 등록한 번호는 1층 후보가 아니고, 같은 (메일, 줄)이면 그 번호를 다시 쓴다). 없음 문장 → `drop`. 필수 토큰이 있으면 `tokens(evidence_text(e)).required ⊇ 문장 필수`인 1층 근거를 보조 토큰 겹침 수 내림차순·번호 오름차순으로 3개. 없으면 2층 각 `MailSource.text`의 줄(`\n`으로 나눔) 중 필수를 모두 담은 줄을 같은 순서로 골라 `add_passage(mail_id, text, 줄, header=…, owner_kind=…, part=…, attachment_id=…, blob_hash=…)`로 등록(`None`이면 건너뜀, 같은 (메일, 줄)은 한 번만 등록, 전체 `max_new`까지). 필수 토큰이 없으면 `neighbor_units`의 근거 번호(중복 제거, 3개). 아무것도 없으면 `unmatched`.

- [x] **단계 1: 실패하는 시험 쓰기**

```python
def test_number_normalization():
    assert tokens("값은 3,100만 원").required == {"31000000"}
    assert tokens("31,000,000원").required == {"31000000"}
    assert tokens("3,100건").required == {"3100"}
    assert tokens("5/29, 5월 29일, 2026-05-29").required == {"d:5-29", "y:2026"}
    assert tokens("B-02는 NR4와 EMC").required == {"b-02", "nr4", "emc"}
    assert "충전시스템설계팀" in tokens("충전시스템설계팀의 값").support

def test_absence_sentence():
    assert is_absence("첨부 내용은 메일에서 찾지 못했습니다.")
    assert is_absence("반송 사유는 원문에 명시되지 않았습니다.")
    assert not is_absence("보정값은 승인되지 않았습니다.")

def test_matches_ledger_passage_with_all_required_tokens():
    ledger = Ledger()
    a = ledger.add_visible_passage(1, "충전시스템설계팀 3,100만 원", header={}, owner_kind="mail",
                                   part="mail_body", attachment_id=None, blob_hash=None)
    ledger.add_visible_passage(2, "구동팀 3,100만 원, 5월 2일", header={}, owner_kind="mail",
                               part="mail_body", attachment_id=None, blob_hash=None)
    d = parse_draft("충전시스템설계팀의 값은 3,100만 원입니다.", known=ledger.numbers)
    r = attribute(d, ledger, lambda: [])
    assert r.cite == {0: (a, a + 1)}  # 둘 다 필수 포함, 보조 겹침이 많은 a 먼저
    assert (r.ledger, r.mail, r.unmatched) == (1, 0, 0)

def test_required_tokens_split_across_evidence_is_not_candidate(): ...
    # "B-02는 T-02 기준" 문장, 근거 하나에 B-02만, 다른 하나에 T-02만 → cite == {}, unmatched == 1

def test_ranks_by_support_overlap_and_caps_three(): ...
    # "2" 하나만 필수인 문장, "2"가 든 근거 5개 중 보조 토큰 겹침 상위 3개만 cite에

def test_hidden_evidence_is_not_candidate(): ...
    # Ledger.load(이전 장부)로 이어받은 근거를 restrict로 숨기면 그 번호는 cite에 없음

def test_second_layer_registers_mail_line_once():
    ledger = Ledger()
    src = MailSource(9, "머리\nB-02 일정은 T-02 기준으로 확정\n끝", header={"subject": "일정"})
    d = parse_draft("B-02는 T-02 기준입니다.\n\nT-02 기준 B-02 확정.", known=ledger.numbers)
    r = attribute(d, ledger, lambda: [src])
    n = r.cite[0][0]
    assert r.cite[1] == (n,) and ledger.get(n).mail_id == 9 and r.mail == 2
    assert ledger.get(n).text == "B-02 일정은 T-02 기준으로 확정"

def test_unregistrable_mail_line_is_skipped(): ...
    # 필수를 담은 줄이 공백 뺀 301자 → cite == {}, unmatched == 1, 오류 없음

def test_neighbor_fallback_without_required_tokens(): ...
    # "일정이 연기되었습니다. [2]\n후속 조치를 논의했습니다." → cite == {0: (2,)}

def test_absence_is_dropped_not_matched(): ...
    # drop == {0}, absence == 1, mail_sources는 부르지 않음(부르면 실패하는 콜백)
```

`...`인 시험은 주석의 입력과 단언을 그대로 코드로 쓴다.

- [x] **단계 2: 실패 확인** — `uv run pytest -n 0 tests/features/qa/test_attribution.py` → 모듈 없음.
- [x] **단계 3: 구현** — 위 인터페이스와 규칙대로 `attribution.py`.
- [x] **단계 4: 통과 확인** — 같은 명령 PASS, `uv run lint-imports` PASS.
- [x] **단계 5: 커밋** `feat(qa): 본 자료 안에서 글자 비교로 출처 후보를 고르는 모듈`

### 작업 3: 장부 — 본 메일을 턴 너머로 잇기

**Files:**
- Modify: `src/mailmgr/features/qa/domain/ledger.py` (`dump`, `load`, `restrict`, 새 `seen_mails`)
- Modify: `src/mailmgr/features/qa/transcript.py`, `src/mailmgr/features/qa/schema.py` (본 메일 목록의 저장·복원과 메일 교체·삭제 반영)
- Modify: `docs/design-docs/data-model-design.md`, `docs/design-docs/agent-qa-design.md` (질문 대화 저장)
- Test: `tests/features/qa/test_ledger.py`, `tests/features/qa/test_transcript.py`

**Interfaces:**
- Produces:
  - `dump()` 결과에 `"observed": list[int]` — 이어받은 것과 이번 턴 것을 합쳐 오래된 것부터, 중복 제거, 최근 `MAX_SAVED_OBSERVED = 200`개.
  - `load`는 `observed`를 이어받은 본 메일로 둔다(없으면 빈 목록). 이어받은 본 메일은 `current_mail_ids`·`mails_since`에 들어가지 않는다(이번 턴 메일이 아니다).
  - `restrict(visible)`은 이어받은 본 메일 중 `visible` 밖의 것도 숨긴다.
  - 상수 `MAX_SAVED_OBSERVED = 200`.
  - `seen_mails(limit: int) -> tuple[int, ...]` — 최근 본 것부터: 이번 턴 관찰(늦은 것 먼저) → 이번 턴에 등록한 근거의 메일(번호 큰 것 먼저) → 이어받은 본 메일(늦은 것 먼저) → 이어받은 근거의 메일(번호 큰 것 먼저). 숨긴 것 제외, 중복 제거, `limit`개.

- [x] **단계 1: 실패하는 시험 쓰기**

```python
def test_observed_mails_survive_dump_and_load():
    first = Ledger()
    first.observe_mails([5, 7])
    data = first.dump()
    assert data["observed"] == [5, 7]
    second = Ledger.load(data)
    assert second.seen_mails(50) == (7, 5)
    assert 5 not in second.current_mail_ids

def test_load_without_observed_key():
    assert Ledger.load({"evidence": [], "images": []}).seen_mails(50) == ()

def test_restrict_hides_observed_mails():
    first = Ledger()
    first.observe_mails([5, 7])
    second = Ledger.load(first.dump())
    second.restrict([5])
    assert second.seen_mails(50) == (5,)

def test_seen_mails_order_and_limit():
    ...  # 이어받은 관찰 [1], 이번 턴 근거 메일 3, 이번 턴 관찰 [4, 2] → seen_mails(3) == (2, 4, 3)
```

- [x] **단계 2: 실패 확인** — `uv run pytest -n 0 tests/features/qa/test_ledger.py -k "observed or seen_mails"` → FAIL.
- [x] **단계 3: 구현** — 위 인터페이스대로.
- [x] **단계 4: 통과 확인** — `uv run pytest -n 0 tests/features/qa/test_ledger.py tests/features/qa/test_transcript.py tests/features/qa/test_chat_db.py` PASS.
- [x] **단계 5: 커밋** `feat(qa): 장부가 본 메일 목록을 다음 턴으로 넘김`

### 작업 4: 그래프 — 규칙 4 되돌림을 짝짓기로 바꾸기

**Files:**
- Modify: `src/mailmgr/features/qa/graph.py` (`response`의 규칙 4 블록 ~1105–1114, `correction`, `_evidence_correction`, `check_evidence`, `_State`의 `rejected` 제거와 `attribute_step` 추가)
- Test: 새 `tests/features/qa/test_attribution_graph.py`, 고칠 기존 시험: `test_graph.py`(`test_unsourced_units_rejected_once_then_dropped`, `test_correction_names_unsourced_sentence_and_available_numbers`, 119·156·238줄 단언), `test_forced_search.py::test_rule_4_rejects_unsourced_answer_before_forcing_search`, `test_route.py::test_mail_question_unsourced_answer_still_goes_through_rules`, `test_events.py::test_final_and_unsourced_events`

**Interfaces:**
- Consumes: 작업 1 `annotate`·`Draft.dropped_lines`, 작업 2 `attribute`·`MailSource`, 작업 3 `Ledger.seen_mails`.
- Produces:
  - `unsourced_paragraph(unsourced: Sequence[str], numbers: Sequence[int]) -> str` — 지금 `correction`의 첫 세 부분(“아래 문장 끝에 근거 번호가 없어 답변에 넣을 수 없습니다.”, 문장 최대 5개·120자, “지금까지 받은 근거 번호: …”)과 “그 문장을 뒷받침하는 근거 번호를 문장 끝에 붙이세요(예: 납품일은 11월 20일입니다 [1]).”. `correction`은 지운다.
  - `_evidence_correction(removed, missing, answer, not_found, unsourced=(), numbers=())` — `unsourced`가 있으면 `unsourced_paragraph`를 맨 앞에 두고, `removed`가 있을 때만 “근거 확인에서 아래 단위를 뺐습니다.” 단락을 넣는다. 나머지는 지금 그대로.
  - 실행 과정 단계 `{"tool":"attribute","sentences":…,"structure":…,"absence":…,"ledger":…,"mail":…,"unmatched":…,"seconds":…}`, 근거 확인 뒤 같은 dict에 `"verified":짝지은 단위 중 남은 수`.

- [x] **단계 1: 실패하는 시험 쓰기**(`test_attribution_graph.py`, `fakes.setup`·`tool`·`covered` 사용. 근거 글은 `FakeRead`/`FakeSearch`가 돌려주는 메일 본문에 필요한 글자를 넣어 만든다)
  - `test_unsourced_sentence_matched_and_kept_without_send_back`: 근거 [1]의 글에 "3,100만"이 있고 제출이 `"값은 3,100만 원입니다."`(번호 없음) → 근거 확인 요청 글에 그 문장과 `[1]`이 들어 있고, 통과 응답이면 `result.answer.removed_count == 0`, 메인 호출(`qa_main`) 2회, 사람 메시지에 "아래 문장 끝에 근거 번호가 없어"가 없다.
  - `test_unmatched_sentence_dropped_without_send_back_when_units_remain`: `"한 통입니다. [1]\n\n근거 없는 ZX-99 사실."` + 근거 확인 통과 + `covered()` → `removed_count == 1`, `outcome == "partial"`, 메인 호출 2회.
  - `test_all_unmatched_sends_back_once_with_unsourced_paragraph`: 첫 제출 `"ZX-99 납품입니다."` → 두 번째 메인 요청의 마지막 사람 메시지에 "아래 문장 끝에 근거 번호가 없어", "- ZX-99 납품입니다.", "[1]"이 있고 "근거 확인에서 아래 단위를 뺐습니다"는 없다. 둘째 제출 `"납품입니다. [1]"` 통과 → `removed_count == 0`.
  - `test_absence_and_structure_lines_not_counted`: `"**요약**\n- 한 통입니다. [1]\n\n---\n\n첨부 내용은 메일에서 찾지 못했습니다."` → `removed_count == 0`, `outcome == "answered"`, 단계 `attribute`의 `structure == 2`, `absence == 1`.
  - `test_previous_turn_observed_mail_line_becomes_evidence`: `ledger_state`에 `observed: [메일 id]`를 주고 그 메일 본문에 "B-02 일정은 T-02 기준으로 확정"이 있을 때 제출 `"B-02는 T-02 기준입니다."` → 답의 출처에 그 메일, 단계 `attribute`의 `mail == 1`, `verified == 1`.
  - `test_finalize_submission_is_attributed`: 메인 호출 한도로 마무리에서 낸 번호 없는 문장도 1층에 짝지어 남는다.
  - `test_unsourced_route_answer_skips_attribution`: 근거 없는 답(질문 분류 `general`)에는 `attribute` 단계가 없다.
- [x] **단계 2: 실패 확인** — `uv run pytest -n 0 tests/features/qa/test_attribution_graph.py` → FAIL.
- [x] **단계 3: 구현**
  - `response`: 근거 없는 답이 아니고 `draft.unsourced` 또는 `draft.dropped_lines`가 있으면(마무리·다시 낸 제출 포함) `attribute(draft, ledger, mail_sources)` → `draft = parse_draft(annotate(답 글, draft, r.cite, r.drop), known=ledger.numbers)` → 단계 기록. 규칙 4의 `draft_event(..., "unsourced", ...)`와 되돌림, `state["rejected"]`를 지운다. 짝지은 단위 첨자(새 `draft.units` 중 글이 `cite`에 쓴 문장과 같은 것)를 상태 `attributed`에, 단계 dict 위치를 `attribute_step`에 둔다.
  - `mail_sources`: `ledger.seen_mails(MAX_SEEN_MAILS)`의 메일마다 `deps.read.mail_text` 본문(`part="mail_body"`, 머리글 `row_header(row)`)과 `has_text`인 첨부의 `deps.read.file_text`(`owner_kind="attachment"`, `part="attachment_text"`, 머리글에 `file_header(name, None)` 더함). 메일당 `MAX_MAIL_CHARS`까지 자른다. 읽지 못하면 건너뛴다.
  - `check_evidence`: 되돌림 조건의 `unsupported`를 `unsupported or draft.unsourced`로 넓힌다(뺀 뒤 답이 비었거나 답 점검에서 빠진 항목, 턴에 한 번, 건너뜀 규칙 그대로). 메시지는 `_evidence_correction(unsupported, missing, answer, not_found, unsourced=draft.unsourced, numbers=sorted(ledger.numbers))`. `draft` 사건 `outcome:"verify"`에 `unsourced_count`를 더한다. 근거 확인 뒤 `attribute_step` 단계에 `verified`를 넣는다.
  - 기존 시험: 규칙 4 되돌림을 단언하던 시험은 새 동작(짝짓기 또는 근거 확인 되돌림의 번호 없는 문장 단락)을 단언하도록 고친다. 메인 호출 수·가짜 응답 순서만 바뀌는 시험은 묻지 않고 고치고 보고한다. 단언을 지우거나 약하게 하려면 조정자에게 먼저 묻는다.
- [x] **단계 4: 통과 확인** — `uv run pytest -n 0 tests/features/qa/test_attribution_graph.py` PASS, `uv run pytest` 전체 PASS.
- [x] **단계 5: 커밋** `feat(qa): 번호 없는 문장을 되돌리지 않고 출처를 짝지어 근거 확인에 넘김` (고친 기존 시험과 이유를 본문에)

### 작업 5: 문서 동기화와 전체 검증

**Files:**
- Modify: `docs/design-docs/agent-qa-design.md`(규칙 4 문단, 실행 흐름 그림, 사실 단위의 "단위가 아닌 것"에 구조 줄·굵은 제목 줄, 근거 장부 절에 `observed`, 근거 확인 되돌림 조건), `docs/ARCHITECTURE.md`, `overview/`(해당 설명), 이 계획의 상태
- [x] **단계 1:** 규칙 4 문단을 "번호 없는 문장은 되돌리지 않고 [출처 사후 짝짓기]로 근거를 붙여 근거 확인에 넘긴다. 못 붙인 문장은 빼고 받으며, 그 때문에 답이 비거나 빠진 항목이 생기면 근거 확인 되돌림에 함께 알린다"로 바꾸고 근거(측정 기록) 문장은 남긴다. 새 절 첫 문단의 "구현되면" 문장을 "이 절이 규칙 4의 되돌림을 대신한다"로 바꾼다.
- [x] **단계 2:** 실행 흐름 그림, 사실 단위, 근거 장부, 근거 확인 되돌림 조건을 코드에 맞춘다. 그다음 `docs/ARCHITECTURE.md` → `overview/` 순서로 같은 사실을 맞춘다.
- [x] **단계 3:** 확인 명령이 모두 0으로 끝난다: `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, `cd web && npm run lint && npm run typecheck && npm run build`.
- [x] **단계 4:** 이 계획 `status: completed`(측정 전이면 `in_progress`)와 단계 표시, `docs/exec-plans/index.md` 줄을 고친다.
- [x] **단계 5: 커밋** `docs: 출처 사후 짝짓기 문서·개요서 동기화`

### 작업 6: 측정(조정자)

- v1.2.0 사본(`mailmgr-eval/qa-review-dev`와 같은 설정, 새 데이터 사본)에서 개발 세트 3회, 외부 nvidia. 기준은 `review-base.r*.jsonl`(master `f3d81c8`).
- `qa track --base … --new …`와 턴 집계(시간 중앙값·p90, 메인 호출, `attribute` 단계 합계: 1층·2층·못 짝지음·통과율, 메인이 직접 단 번호 비율, `partial` 턴 수).
- 채택: 판정 정확 합 −1 이내, 번호 일치(3회 평균) −2%p 이내, 메인 호출 턴당 0.4 이상 감소, 턴 시간 중앙값 감소. 못 미치면 병합하지 않고 사용자에게 보고한다.

### 작업 7: 1차 측정 뒤 보완

1차 결과와 수용 규칙은 [질문 탭 설계의 1차 측정과 보완](../design-docs/agent-qa-design.md#1차-측정과-보완-2026-12-05)에 기록한다.

- [x] 1차 측정과 연도·조회 결과·여러 근거·구조 줄의 보완 규칙을 설계에 반영한다.
- [x] 각 보완 규칙의 실패 시험을 먼저 실행하고 구현한다. 같은 층에서 근거를 합치며 필수 토큰 전체가 포함될 때만 후보를 붙인다.
- [x] 아키텍처와 개요서를 갱신하고 작업 5의 시험·검사·빌드 명령을 다시 돌린다.
- [x] 조정자가 개발 세트 3회 측정을 다시 실행한다. 결과는 [보완 뒤 측정과 채택](../design-docs/agent-qa-design.md#보완-뒤-측정과-채택-2026-12-05-사용자-결정-병합): 기대 정답 60.33 → 61.00, 번호 일치 88.5% → 90.3%, 메인 호출 4.08 → 3.26, 턴 시간 중앙값 39.2 → 26.1초. 사용자 결정으로 병합.
