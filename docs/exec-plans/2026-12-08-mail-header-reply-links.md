---
type: ExecPlan
title: 가상 셸 메일 머리 줄의 앞 메일·답장 경로 구현 계획
description: 읽기·탐색 가상 셸이 메일을 열 때 머리 줄에 직접 회신 관계(앞 메일·답장) 경로를 보이는 구현 계획과 측정 절차
status: active
last_updated: 2026-12-08
---

# 가상 셸 메일 머리 줄의 앞 메일·답장 경로 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 가상 셸에서 메일을 열면(`cat`·`head`·`sed`·`grep`이 읽는 조립 글) 머리 줄의 `스레드:` 다음에 `앞 메일:`·`답장:` 경로 줄을 보여, 읽기·탐색 에이전트가 직접 회신 관계를 따라가게 한다.

**Architecture:** 읽기 포트에 스레드의 원래 회신 관계(`thread_member.parent_mail_id`)를 돌려주는 `thread_parents`를 더하고, `MailShellTree`가 가상 트리에 보이는 메일만으로 스레드 문서와 같은 "보이는 가장 가까운 조상" 규칙을 적용해 두 줄을 만든다. 디스크의 OKF 메일 문서와 가져오기 단계는 바꾸지 않는다.

**Tech Stack:** Python 3.12, SQLite, pytest(가짜 포트)

**Spec:** [질문 탭 설계](../design-docs/agent-qa-design.md)의 가상 셸 "앞 메일·답장 줄(2026-12-08 사용자 결정)" 항목

## Global Constraints

- 줄 모양: `앞 메일: mails/YYYY-MM/m-NNNNNN.md`, `답장: 경로, 경로…`. 정식 경로만(스레드 폴더 별칭 아님). 보낸 사람·날짜·요약은 붙이지 않는다.
- 답장은 날짜순(오래된 것 먼저, 같으면 메일 번호순) 10통까지, 넘으면 끝에 `외 N통`.
- 앞 메일이 없으면 `앞 메일:` 줄, 답장이 없으면 `답장:` 줄을 뺀다.
- 위치: `스레드:` 줄 바로 다음, `첨부:` 줄 앞.
- 인용할 수 있는 머리 줄은 제목·보낸 사람·받는 사람·날짜 4줄 그대로(`_HEADER_FIELDS = 4`). 새 줄은 원천 번호가 없다.
- 보이는 메일 = 가상 트리에 있는 메일(`MailShellTree._mails`). 숨은 앞 메일은 `features/ingestion/okf.py`의 `visible_parent`와 같은 규칙으로 올라간다(순환 방지 포함).
- 회신 관계는 스레드마다 한 번만 포트에서 읽어 기억한다.
- 디스크의 `okf/mails/…` 문서와 가져오기 단계는 바꾸지 않는다.
- 자동 시험은 가짜 포트만 쓴다. 메일 글·이름·주소를 시험·커밋·문서·로그에 옮기지 않는다.

## Review Focus

- 앞 메일이 숨은 메일이고 그 위도 숨어 있는 사슬: 보이는 조상까지 올라가고, 끝까지 없으면 줄을 뺀다(Task 2 시험).
- 회신 관계에 순환이 있는 손상 데이터(`a→b→a`): 멈추고 줄을 빼거나 보이는 메일만 적으며 무한 반복하지 않는다(Task 2 시험).
- 스레드가 없는 메일(`thread_id`가 None): 두 줄 모두 없고 포트를 부르지 않는다(Task 2 시험).
- 숨은 메일의 답장: 숨은 메일에 달린 보이는 답장은 숨은 메일의 보이는 조상의 답장으로 적힌다(스레드 문서 트리와 같음, Task 2 시험).
- 머리 줄이 늘어도 본문 줄 번호와 `#quote` 원천 구분이 맞는다(Task 2 시험: 인용 줄이 여전히 `quote` 원천).

---

### Task 1: 읽기 포트 `thread_parents`

**Files:**
- Modify: `src/mailmgr/features/qa/ports.py` (`QaReadPort`)
- Modify: `src/mailmgr/app/qa_read.py` (실제 어댑터, 이미 import한 `features/ingestion/qa_read.thread_parents` 사용)
- Modify: `tests/features/qa/fakes.py` (`FakeRead`)
- Test: `tests/features/qa/test_read_port.py`

**Interfaces:**
- Produces: `QaReadPort.thread_parents(self, thread_id: int) -> dict[int, int | None]` — 그 스레드 모든 구성원(숨은 메일 포함)의 `{메일 번호: 회신한 메일 번호}`. 거르지 않는다.
- Produces: `FakeRead.thread_parents(thread_id)` — `FakeRead.parents`(없으면 `{}`) 가운데 키가 그 스레드 메일이거나 `FakeRead.parents`에만 있는 숨은 메일인 항목을 돌려준다. 숨은 메일의 스레드 소속은 시험이 `FakeRead.parent_threads: dict[int, int]`(숨은 메일 → 스레드)로 줄 수 있게 한다.

- [ ] **Step 1: 실패하는 시험** — `test_thread_parents_returns_all_members_unfiltered`: 실제 어댑터에 스레드 하나(메일 1→None, 2→1, 3→2, 3은 기록 전용)를 넣고 `thread_parents(tid) == {1: None, 2: 1, 3: 2}`, 다른 스레드 번호는 `{}`.
- [ ] **Step 2: 실패 확인** — `uv run pytest tests/features/qa/test_read_port.py -k thread_parents` → AttributeError.
- [ ] **Step 3: 구현** — 포트 메서드, 어댑터(위임 한 줄), 가짜.
- [ ] **Step 4: 통과 확인** — 같은 명령 PASS, `uv run mypy` 0.
- [ ] **Step 5: 커밋** — `feat: 읽기 포트에 스레드 회신 관계 조회 추가`

### Task 2: 머리 줄의 앞 메일·답장

**Files:**
- Modify: `src/mailmgr/features/qa/shell_tree.py` (`MailShellTree._header`, 스레드별 기억)
- Create: `tests/features/qa/test_sh_reply_links.py`

**Interfaces:**
- Consumes: `QaReadPort.thread_parents` (Task 1)
- Produces: `MailShellTree._reply_lines(self, row: MailRow) -> list[str]` — 0~2줄(`앞 메일: …`, `답장: …`). `_header`가 `스레드:` 줄 다음에 끼운다. 스레드별 결과는 `self._parents: dict[int, dict[int, int | None]]`에 기억한다. 날짜는 카탈로그의 `OkfName.date`를 메일별로 기억해 쓴다.

- [ ] **Step 1: 실패하는 시험** (`fakes.setup`·`tool("sh", command=…)` 방식, `test_sh_listing_summaries.py` 참고). 스레드 1에 보이는 메일 1·2·4·5, 숨은 메일 3. `parents = {1: None, 2: 1, 3: 2, 4: 3, 5: 2}`.
  - `test_cat_shows_parent_and_replies`: `cat` 메일 2 결과에 `앞 메일: mails/…/m-000001.md`와 `답장: mails/…/m-000004.md, mails/…/m-000005.md`(4는 숨은 3을 건너 2의 답장), 두 줄이 `스레드:` 다음·`첨부:` 앞.
  - `test_hidden_parent_climbs_to_visible_ancestor`: 메일 4의 `앞 메일:`이 `m-000002.md`.
  - `test_lines_omitted_when_absent`: 메일 1에 `앞 메일:` 없음, 답장 없는 메일 4에 `답장:` 없음, 스레드 없는 메일에 두 줄 없고 `thread_parents` 호출 0번.
  - `test_cycle_does_not_loop`: `parents = {6: 7, 7: 6}`이고 둘 다 숨지 않은 경우와 7이 숨은 경우 모두 시간 안에 끝나고 예외 없음. 7이 숨은 경우 오르기가 6 자신으로 돌아오므로 메일 6의 `앞 메일:`·`답장:`에 자기 자신을 적지 않는다(두 줄 없음).
  - `test_more_than_ten_replies`: 답장 12통 → 경로 10개 다음 `외 2통`, 날짜순.
  - `test_grep_finds_reply_path`: `grep -rl m-000001 mails`가 메일 2를 찾는다.
  - `test_header_citation_and_quote_origin_unchanged`: 인용 가능 머리 줄은 4줄 그대로, 본문 인용 줄의 원천이 여전히 `quote`.
  - `test_parents_read_once_per_thread`: 같은 스레드 메일 셋을 열어도 `thread_parents` 호출 1번.
- [ ] **Step 2: 실패 확인** — `uv run pytest tests/features/qa/test_sh_reply_links.py` → FAIL.
- [ ] **Step 3: 구현** — `_reply_lines`와 `_header` 끼우기. 오르기 규칙은 `okf.py`의 `visible_parent`와 같게(보이는 집합 = `self._mails` 키). 경로는 `self._mails[mid].path`.
- [ ] **Step 4: 통과 확인** — 위 파일과 `uv run pytest tests/features/qa` PASS. 머리 줄 줄 수에 기대던 기존 시험이 깨지면 기대값만 고친다(동작 변경 아님).
- [ ] **Step 5: 커밋** — `feat: 가상 셸 메일 머리 줄에 앞 메일·답장 경로 표시`

### Task 3: 프롬프트·문서·검증

**Files:**
- Modify: `src/mailmgr/prompts/qa_explore.md` (7행 "첨부·이미지 글은…" 다음에 한 줄)
- Modify: `tests/core/prompt_hashes.json` (기존 절차대로 해시 갱신)
- Modify: `docs/ARCHITECTURE.md` (가상 셸 머리 줄 설명이 있으면 맞춤)

- [ ] **Step 1:** 프롬프트에 정확히 이 한 줄을 더한다: `회신 관계는 메일 머리 줄의 앞 메일·답장 경로로 따라간다. 인용 절의 원본은 직접 앞 메일이 아닐 수 있다.`
- [ ] **Step 2:** 프롬프트 해시 시험이 실패하면 해시를 갱신한다. `qa_explore.md` 변경에 승격 스냅샷이 필요한지 `core/llm/config.py`의 기존 규칙을 따른다.
- [ ] **Step 3: 검증** — `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy` 모두 통과, `graphify update .`. 작업 폴더에 `pst_sample`이 없으면 건너뛴 시험 수를 보고한다.
- [ ] **Step 4: 커밋** — `feat: 읽기·탐색 프롬프트에 회신 관계 따라가기 안내` / `docs: …` (문서 변경이 있으면 따로)

### Task 4: 측정 (실제 모델, 구현 워커)

- 데이터: `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-reply-mixed`를 `data-replylinks`로 복사해 그 사본만 쓴다. 설정은 원래 `config` 그대로.
- 읽기·탐색: `reports\sumlist-select.txt` 그대로, `--data-dir <data-replylinks> --mode bare --repeat 2 --judge local --endpoints "nvidia:9" --report reports\replylinks.jsonl`(나머지 인수는 `reply-mixed`와 같게).
- 보고: 기준 `reply-mixed`와 나란히 지난번과 같은 지표(근거 충분·부분·없음, 겹침, 답 없는 문항 판정, 실행·판정 실패, 문항당 도구·모델 호출, 연 메일 수와 무관한 메일, 입력 토큰, 시간, 상한 도달)와 얻음·잃음 문항. 더해 `앞 메일:`·`답장:` 경로를 그대로 연 횟수(머리 줄에 보인 경로를 다음 명령에서 연 경우)를 센다.
- 결과는 이 문서 "측정 결과" 절에 숫자만 적어 커밋한다. 결과를 보고 코드·프롬프트를 고치지 않는다.

---

## 측정 결과

(Task 4에서 채운다)
