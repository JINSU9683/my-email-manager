---
type: Execution Plan
title: 이슈 단위 스레드 카드 — 조정 기간 구현
description: 새 표·도메인 규칙·자료 예산 묶음·LangGraph 갱신 에이전트·조정용 명령·카드 탭 이슈 화면과 근거 맥락 팝업. 기존 카드는 그대로 두고 고른 스레드만 사본에서 새 방식으로 만든다
status: completed
last_updated: 2026-12-07
---

# 이슈 단위 스레드 카드 — 조정 기간 구현

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 고른 스레드 하나를 사본 데이터 폴더에서 이슈 단위 카드로 만들고(긴 스레드는 묶음마다 LangGraph 갱신 에이전트), 카드 탭에서 이슈·판단·근거 맥락 팝업으로 보게 한다.

**Architecture:** 순수 규칙(이슈 카드 모델, 변경 시험 적용, 묶음 나누기, 다시 쌓기 판단, 프롬프트 입력 조립)은 `features/interpretation/domain/`에, 저장은 `issue_store.py`, 모델 호출(도구 없는 한 번 / LangGraph 에이전트)은 `issue_agent.py`, 묶음 한 번의 읽기 → 호출 → 반영은 `issue_cards.py`에 둔다. 묶음 한 번은 `prepare_step`(읽기) → `run_step`(DB 없이 모델) → `apply_step`(쓰기 트랜잭션 안) 세 함수로 나눠, 나중에 정기 작업의 `OutsideWork`에 그대로 끼울 수 있게 한다. 이번 범위에서는 조정용 명령 `mailmgr debug issue-card`만 이 함수들을 부른다.

**Tech Stack:** Python 3.12, SQLite, LangGraph `StateGraph`, langchain-core 메시지, 공용 `LlmGateway`(도구 호출), FastAPI, React(TypeScript), pytest(가짜 모델 `GenericFakeChatModel`).

**Spec:** [docs/design-docs/thread-card-issues-design.md](../design-docs/thread-card-issues-design.md) (확정 2026-12-06, 커밋 13d92c3). 구현자는 계획과 설계 문서를 함께 읽는다. 계획에 없는 값은 설계 문서의 '정해 둔 값'을 따른다.

## Global Constraints

- 범위는 설계 문서 '옮겨 가는 순서'의 **1. 조정 기간**만이다. 형식 판 전환(`FORMAT` 2), `thread_card_item` 삭제, `thread_card_detail` 은퇴, 질문 탭·검색·OKF 연결, 정기 작업(`ThreadCardsJob`·`RecentJob`) 연결은 하지 않는다(전체 다시 만들기 때 따로 계획).
- 기존 카드 동작은 바뀌지 않는다. 옛 카드 작업은 `thread_card.format>=2` 행을 건너뛴다(덮어쓰지 않음).
- 새 단계 이름 `thread_card_issues`, 화면 이름 '스레드 카드(이슈)'. 저장 설정이 없으면 `thread_card`의 연결·모델을 따른다. 원격 기본값 문맥 65,536·출력 8,192·생각 끔·생각 재시도 안 씀, 로컬 Ollama 16,384·3,072.
- 정해 둔 값: 짧은 스레드는 전체 메일이 자료 예산의 50% 안이고 10통 이하. 자료 예산 나누기는 새 메일 40%, 현재 카드와 한 줄 35%, 조회와 되돌림 25%. 대화가 자료 예산의 75%에 이르면 조회를 멈춘다. 묶음은 12시간 간격 중 가장 늦은 곳에서 끊고 최대 10통. 조회 상한 8회. 도구 결과 상한은 메일 읽기 3,000자, 스레드 안 찾기 2,000자, 닫힌 이슈 조회 2,500자. 되돌림 1회. 맥락 팝업 앞뒤 2문장(600자 이내). 항목 글·요약 200자, 메일 한 줄 100자, 인용 8~200자(새 본문 전체가 공백 빼고 8자 미만이면 그 전체).
- 열거 값은 영어로 고정한다. 이슈 상태 `open`/`resolved`/`deferred`/`cancelled`, 항목 종류 `decision`/`action`/`open_point`/`fact`, 할 일 상태 `open`/`done`/`cancelled`/`unknown`, 미결 상태 `open`/`resolved`/`cancelled`, 대체된 항목 `superseded`, 방향 `mine`/`waiting`/`others`.
- 모델이 보는 번호는 메일 `n`(카드 입력 번호), 이슈 `I1`, 항목 `I1-2`, 임시 `new_1`이다. DB에는 메일 번호(`mail_id`)와 정수 이슈·항목 번호로 저장한다.
- 기능 독립: `features.interpretation`은 `features.qa`를 import하지 않는다(`uv run lint-imports`). `langgraph`와 `core.llm.tools`는 써도 된다.
- 자동 시험은 가짜 모델만 쓴다. 실제 모델 호출은 Task 11의 수동 확인 한 번뿐이다.
- 실제 회사 메일 글은 시험·커밋·문서·로그에 넣지 않는다. 실행 기록에는 본문 없이 구조화 값만 남긴다.
- 프롬프트 예시는 샘플 메일과 무관한 업무 장면만 쓴다. 측정 사례(v1.3.3 thread:126 등)를 보고 그 결과가 맞게 나오도록 규칙·예시를 넣지 않는다(사용자가 치팅으로 판단, 2026-12-06).
- 조정 스레드와 확인 스레드를 미리 고정한다. 조정은 v1.3.3 thread:123이고, 확인은 thread:227과 thread:505다. 확인 스레드는 조정 중에 새 방식으로 만들거나 열어 보지 않는다.
- 코드 탐색은 먼저 `graphify query "<질문>"`으로 하고, 코드를 고친 뒤에는 `graphify update .`을 실행한다.
- 커밋만 한다. 푸시·병합은 하지 않는다. 커밋 끝에는 이 저장소의 공동 작성자 줄을 붙인다.
- 사용자에게 보이는 글·로그 메시지는 한국어다.

## Review Focus

1. **긴 메일 한 통이 새 메일 몫을 넘음** — 그 메일을 빼지 않고 본문만 몫 안으로 잘라 보내며 `thread_card.truncated=1`이 된다. 시험: Task 5 `test_split_batch_single_long_mail_is_kept_and_cut`, Task 9 `test_build_marks_truncated_for_cut_mail`.
2. **모델이 지금 묶음 밖(미래)이나 스레드 밖 메일 번호를 근거로 씀** — 그 변경은 틀린 변경이 되고, 도구도 미래 메일을 돌려주지 않는다. 시험: Task 4 `test_change_citing_future_mail_is_rejected`, Task 8 `test_tools_do_not_see_future_mails`.
3. **조정 중 사본에서 서버의 정기 정리가 돎** — 옛 카드 작업이 형식 판 2 행을 덮어쓰거나 이슈 표를 지우지 않는다. 시험: Task 3 `test_old_card_job_skips_issue_cards`.
4. **반영된 메일이 그사이 제외함으로 옮겨짐** — 다음 실행은 이어 쌓지 않고 처음부터 다시 쌓아 제외 메일 내용이 남지 않는다. 시험: Task 5 `test_plan_rebuilds_when_reflected_mail_not_indexed`, Task 9 `test_build_rebuilds_after_exclusion`.
5. **인용에 표 기호·강조·줄바꿈이 섞임** — 근거 대조와 맥락 팝업 위치 찾기가 같은 정규화를 써서, 대조를 통과한 인용은 팝업에서도 찾아진다. 시험: Task 2 `test_locate_matches_find_excerpt_normalization`.

---

## 파일 구조

| 파일 | 책임 |
|---|---|
| `src/mailmgr/core/markdown/excerpt.py` (수정) | 짧은 회신 예외를 포함한 인용 대조, 인용 위치 찾기, 문장 나누기, 앞뒤 맥락 |
| `src/mailmgr/features/interpretation/schema.py` (수정) | 마이그레이션 8: 이슈 표 4개, `thread_card_mail.file_hash` |
| `src/mailmgr/features/interpretation/domain/issue_card.py` (새) | 이슈 카드 모델, 변경 목록 해석, 시험 적용·검증, 스레드 상태 계산 |
| `src/mailmgr/features/interpretation/domain/issue_input.py` (새) | 자료 예산, 묶음 나누기, 다시 쌓기 판단, 모델 입력 조립(카드 줄이기 포함) |
| `src/mailmgr/features/interpretation/domain/thread_card.py` (수정) | `Member`에 `at`·`file_hash` 추가, 메일 머리말 조립을 `mail_block`으로 분리 |
| `src/mailmgr/features/interpretation/thread_cards.py` (수정) | `ThreadInput.parts`, 옛 작업의 형식 판 2 건너뛰기 |
| `src/mailmgr/features/interpretation/issue_store.py` (새) | 이슈 카드 읽기·저장, 반영 메일 정보, 부분 지문, 진행 수 |
| `src/mailmgr/features/interpretation/issue_agent.py` (새) | 도구 없는 한 번 호출, LangGraph 갱신 에이전트, 도구 실행 |
| `src/mailmgr/features/interpretation/issue_cards.py` (새) | `prepare_step`·`run_step`·`apply_step`·`build_thread` |
| `src/mailmgr/prompts/thread_card_issues.md`, `thread_card_issues.retry.md` (새) | 새 단계 지시문 |
| `src/mailmgr/core/llm/defaults.py`, `config.py` (수정) | 새 단계 기본값·원격 기본값·따르기 |
| `src/mailmgr/app/llm_api.py`, `app/build/api.py`, `web/src/llm-settings.tsx`, `web/src/qa-stage-models.tsx` (수정) | 새 단계 표시(도구 단계 묶음, 이름) |
| `src/mailmgr/app/issue_card_cli.py` (새), `app/cli.py` (수정) | `mailmgr debug issue-card` |
| `src/mailmgr/features/viewer/cards.py`, `features/interpretation/card_read.py`, `app/cards.py`, `app/viewer_api.py` (수정) | 카드 읽기 모델에 이슈·진행 수, 근거 맥락 API |
| `web/src/card-issues.tsx`, `web/src/card-issues.css` (새), `web/src/cards.tsx` (수정) | 이슈 목록 화면과 맥락 팝업 |
| `src/mailmgr/app/reset.py` (수정) | 새 표 분류 |

---

### Task 1: 문서 먼저 맞추기

**Files:**
- Create: `docs/design-docs/adr/0016-incremental-issue-cards.md`
- Modify: `docs/design-docs/adr/index.md`, `docs/design-docs/data-model-design.md`, `docs/design-docs/ingest-structuring-design.md`, `docs/design-docs/mail-viewer-design.md`, `docs/product-specs/mail-viewer-spec.md`, `docs/product-specs/llm-settings-spec.md`, `docs/SECURITY.md`, `docs/GLOSSARY.md`

**Interfaces:**
- Consumes: 설계 문서 전체.
- Produces: 이후 작업이 가리킬 문서 위치(새 표 이름, 단계 이름, API 경로).

- [x] **Step 1: ADR-0016 작성.** 제목 "스레드 카드를 이슈 목록으로 두고 첫 카드 뒤에는 고친다". 상태 accepted, 2026-12-06. ADR-0014의 "새 회신이 오면 카드를 다시 만든다"를 대체한다(근거 원칙은 유지). 맥락(126 실패, 구간 종합의 시간 가중 문제), 결정(이슈 목록, 변경 목록 방식 C, 자료 예산 묶음, LangGraph), 결과(조정 기간의 혼합 화면, 전체 다시 만들기는 사용자 결정)를 적는다. ADR 색인과 ADR-0014 머리에 "일부 대체: 0016"을 단다.
- [x] **Step 2: 다른 문서에 반영.** 각 문서에는 같은 사실을 다시 쓰지 말고 설계 문서로 연결하는 짧은 절만 넣는다.
  - 데이터 모델: AI층에 `thread_card_issue`·`thread_card_issue_history`·`thread_card_issue_item`·`thread_card_issue_link`와 `thread_card_mail.file_hash`(Task 3의 칸)를 넣는다.
  - 적재 단계 구조화: 단계 2 머리에 "조정 기간 뒤 이슈 카드로 대체(설계 문서)" 한 줄. 보류=미결은 전체 다시 만들기 때 적용한다고 적는다.
  - 메일 뷰어 설계·명세: 카드 탭은 이슈가 있는 카드를 새 화면(Task 10)으로 보인다. 근거 맥락 팝업(`GET /api/cards/{thread_id}/evidence/{ref}`)과 수용 기준(마우스·키보드·모바일, 보이지 않는 메일 404, 앞뒤 2문장)을 넣는다.
  - LLM 설정 명세: 새 단계와 기본값, 도구 호출 방식 칸.
  - 보안 정책: 근거 맥락 API가 메일 글자를 주소·서버 기록에 남기지 않는 규칙.
  - 용어집: 이슈, 이슈 상태, 대체, 자료 예산, 묶음.
- [x] **Step 3: 링크 확인.** 실행: `uv run python -I -X utf8 -c "import pathlib,re,sys; bad=[(p,l) for p in pathlib.Path('docs').rglob('*.md') for l in re.findall(r'\]\(([^)#:]+\.md)', p.read_text(encoding='utf-8')) if not (p.parent/l).resolve().exists()]; print(bad); sys.exit(bool(bad))"`. 기대: `[]`.
- [x] **Step 4: 커밋.** `git commit -m "docs: 이슈 카드 ADR-0016과 데이터 모델·뷰어·설정·보안·용어 반영"`

### Task 2: 인용 대조·위치·문장 나누기 공용 함수

**Files:**
- Modify: `src/mailmgr/core/markdown/excerpt.py`
- Test: `tests/core/test_excerpt_context.py`

**Interfaces:**
- Produces:
  - `quote_matches(source: str, quote: str) -> bool`. `find_excerpt`를 통과하거나, 양쪽을 NFC·공백 제거·`|*\``(`_MARKS`) 제거로 정규화해 8~300자 `…`/`...` 조각을 순서대로 찾거나, `compact_excerpt(source)`가 1~7자이고 `compact_excerpt(quote) == compact_excerpt(source)`일 때 참이다(짧은 회신 예외). 기존 `find_excerpt`는 그대로 둔다.
  - `locate_excerpt(source: str, quote: str) -> tuple[int, int] | None`: 원문 안의 시작·끝 글자 위치. `quote_matches`와 같은 정규화(NFC, 공백 무시, `|*\``(`_MARKS`) 무시)로 원문 위치 대응표를 만들어 찾고, 짧은 회신 예외는 본문 전체 범위를 돌려준다. `…`로 나뉜 인용은 첫 조각 시작부터 마지막 조각 끝까지다.
  - `split_sentences(text: str) -> list[tuple[int, int]]`: 문장 위치. 경계는 `.!?。！？` 뒤 공백, 줄바꿈, 목록·표 행 시작이다.
  - `excerpt_context(source: str, quote: str, *, sentences: int = 2, limit: int = 600) -> tuple[str, str, str] | None`: (앞, 인용 부분, 뒤). 세 부분 합계는 `limit` 이내이고, 넘으면 앞뒤를 바깥쪽부터 줄인다.

- [x] **Step 1: 실패하는 시험 작성**

```python
def test_short_reply_whole_body_counts():
    assert quote_matches("승인합니다.", "승인합니다.")
    assert not quote_matches("승인합니다. 다만 일정은 다시 봅시다.", "승인합니다.")  # 긴 본문은 8자 규칙 그대로

def test_locate_matches_find_excerpt_normalization():
    source = "| 항목 | 값 |\n|---|---|\n| **납품 수량** | 120대 |\n다음 줄"
    quote = "납품 수량 | 120대"
    assert not find_excerpt(source, quote)
    assert quote_matches(source, quote)
    start, end = locate_excerpt(source, quote)
    assert "납품" in source[start:end] and "120대" in source[start:end]

def test_split_sentences_uses_newlines_and_list_items():
    text = "첫 문장입니다. 둘째\n- 목록 하나\n- 목록 둘"
    assert [text[a:b].strip() for a, b in split_sentences(text)] == ["첫 문장입니다.", "둘째", "- 목록 하나", "- 목록 둘"]

def test_excerpt_context_two_sentences_each_side_within_limit():
    text = " ".join(f"문장{i}입니다." for i in range(1, 9))
    before, hit, after = excerpt_context(text, "문장5입니다.")
    assert before.split() == ["문장3입니다.", "문장4입니다."] and after.split() == ["문장6입니다.", "문장7입니다."]
    assert len(before + hit + after) <= 600
```

- [x] **Step 2: 실행해 실패 확인.** `uv run pytest tests/core/test_excerpt_context.py -q` → ImportError.
- [x] **Step 3: 네 함수를 `excerpt.py`에 구현한다.** 위치 찾기는 정규화 문자열과 원문 위치의 대응표로 한다.
- [x] **Step 4: 통과 확인.** 같은 명령으로 PASS를 보고, `uv run pytest tests/core -q -k excerpt`도 PASS인지 본다.
- [x] **Step 5: 커밋.** `git commit -m "feat(core): 짧은 회신 인용 예외와 인용 위치·문장 나누기·앞뒤 맥락"`

### Task 3: 이슈 표 마이그레이션과 옛 작업 보호

**Files:**
- Modify: `src/mailmgr/features/interpretation/schema.py`, `src/mailmgr/features/interpretation/thread_cards.py`, `src/mailmgr/app/reset.py`
- Test: `tests/features/interpretation/test_issue_schema.py`

**Interfaces:**
- Produces: 아래 표(다른 작업은 이 이름·칸을 쓴다).

```sql
-- 마이그레이션 interpretation 8 (지금 마지막 7)
CREATE TABLE thread_card_issue (
 thread_id INTEGER NOT NULL REFERENCES thread_card(thread_id) ON DELETE CASCADE,
 no INTEGER NOT NULL, title TEXT NOT NULL CHECK(length(title)<=80),
 status TEXT NOT NULL CHECK(status IN ('open','resolved','deferred','cancelled')),
 judgment TEXT NOT NULL CHECK(length(judgment)<=300), mail_id INTEGER NOT NULL, quote TEXT NOT NULL,
 opened_mail_id INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(thread_id,no));
CREATE TABLE thread_card_issue_history (
 thread_id INTEGER NOT NULL, issue_no INTEGER NOT NULL, seq INTEGER NOT NULL,
 status TEXT NOT NULL, reason TEXT NOT NULL CHECK(length(reason)<=300),
 mail_id INTEGER NOT NULL, quote TEXT NOT NULL, at TEXT NOT NULL,
 PRIMARY KEY(thread_id,issue_no,seq),
 FOREIGN KEY(thread_id,issue_no) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE);
CREATE TABLE thread_card_issue_item (
 thread_id INTEGER NOT NULL, issue_no INTEGER NOT NULL, item_no INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('decision','action','open_point','fact')),
 text TEXT NOT NULL CHECK(length(text)<=200), mail_id INTEGER NOT NULL, quote TEXT NOT NULL,
 owner TEXT NOT NULL DEFAULT '', due TEXT NOT NULL DEFAULT '',
 direction TEXT NOT NULL DEFAULT '' CHECK(direction IN ('','mine','waiting','others')),
 item_state TEXT NOT NULL DEFAULT '', state_mail_id INTEGER, state_quote TEXT NOT NULL DEFAULT '',
 replaces_issue_no INTEGER, replaces_item_no INTEGER,
 PRIMARY KEY(thread_id,issue_no,item_no),
 FOREIGN KEY(thread_id,issue_no) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE);
CREATE TABLE thread_card_issue_link (
 thread_id INTEGER NOT NULL, a INTEGER NOT NULL, b INTEGER NOT NULL, CHECK(a<b),
 PRIMARY KEY(thread_id,a,b),
 FOREIGN KEY(thread_id,a) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE,
 FOREIGN KEY(thread_id,b) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE);
ALTER TABLE thread_card_mail ADD COLUMN file_hash TEXT NOT NULL DEFAULT '';
```

대체한 항목 칸에는 외래 키를 두지 않는다. 항목은 카드째로만 지워져 가리키는 쪽과 함께 사라지기 때문이다(설계 문서의 `SET NULL`은 이 이유로 필요 없음).

- [x] **Step 1: 실패하는 시험 작성**

```python
def test_issue_tables_cascade_on_purge(store_with_issue_card):
    conn = store_with_issue_card.writer
    conn.execute("INSERT INTO event(type,payload,created_at) VALUES ('mail.purged',json_object('mail_id',11),'t')")
    for table in ("thread_card", "thread_card_issue", "thread_card_issue_history", "thread_card_issue_item", "thread_card_issue_link"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

def test_old_card_job_skips_issue_cards(env):  # 형식 판 2 행이 있는 스레드
    assert tc.pending_threads(env.c, env.state, ()) == []
    env.make()
    assert env.c.execute("SELECT format FROM thread_card").fetchone()[0] == 2
    assert env.c.execute("SELECT COUNT(*) FROM thread_card_issue").fetchone()[0] == 1
```

`store_with_issue_card`와 `env`의 형식 판 2 카드는 SQL로 직접 넣는다(이슈 1·이력 1·항목 1·관계 1, `thread_card_mail` 1행).

- [x] **Step 2: 실행해 실패 확인.** `uv run pytest tests/features/interpretation/test_issue_schema.py -q`
- [x] **Step 3: 구현.**
  - 마이그레이션 8을 추가한다.
  - `pending_threads`·`is_pending`은 `thread_card.format>=2`인 스레드를 대상에서 뺀다. `ThreadCardsJob`의 `retry_failed` 후보 질의와 `RecentJob`이 `thread_card`를 지우는 경로(`recent.py`의 `DELETE FROM thread_card`)도 같은 조건으로 막는다.
  - `reset.py`의 표 분류에 새 표 4개를 `thread_card`와 같은 묶음으로 넣는다.
- [x] **Step 4: 통과 확인.** 같은 시험과 `uv run pytest tests/test_reset.py tests/features/interpretation -q`.
- [x] **Step 5: 커밋.** `git commit -m "feat(interpretation): 이슈 카드 표(마이그레이션 8)와 옛 카드 작업의 형식 판 2 건너뛰기"`

### Task 4: 이슈 카드 모델과 변경 시험 적용

**Files:**
- Create: `src/mailmgr/features/interpretation/domain/issue_card.py`
- Test: `tests/features/interpretation/test_issue_card_domain.py`

**Interfaces:**
- Consumes: `quote_matches` (Task 2), `Member` (기존, Task 6에서 `at` 추가).
- Produces:

```python
ISSUE_FORMAT = 2
@dataclass(frozen=True) class Evidence: n: int; quote: str
@dataclass(frozen=True) class History: status: str; reason: str; evidence: Evidence; at: str
@dataclass(frozen=True) class IssueItem: no: int; kind: str; text: str; evidence: Evidence; owner: str = ""; due: str = ""; direction: str = ""; state: str = ""; state_evidence: Evidence | None = None; replaces: tuple[int, int] | None = None
@dataclass(frozen=True) class Issue: no: int; title: str; status: str; judgment: str; evidence: Evidence; opened_n: int; history: tuple[History, ...]; items: tuple[IssueItem, ...]
@dataclass(frozen=True) class IssueCard: summary: str; issues: tuple[Issue, ...]; links: frozenset[tuple[int, int]]
@dataclass(frozen=True) class Payload: summary: str; mails: tuple[Line, ...]; changes: tuple[Mapping[str, Any], ...]
@dataclass(frozen=True) class ChangeError: index: int; reason: str
@dataclass(frozen=True) class Simulation: card: IssueCard; errors: tuple[ChangeError, ...]; applied: int

def parse_payload(data: Any, new_ns: Collection[int]) -> Payload        # 형식 오류·새 메일 줄 누락은 ValueError
def simulate(card: IssueCard, changes: Sequence[Mapping[str, Any]], members: Mapping[int, Member], allowed: Collection[int]) -> Simulation
def thread_state(card: IssueCard) -> str                                  # 'open'|'resolved'|'unknown'
```

- 해석 규칙은 설계 문서 '변경 목록(출력)'의 JSON 꼴과 동작 표를 따른다.
- `allowed`는 근거로 쓸 수 있는 메일 번호(지금 묶음까지의 구성원)다.
- 근거마다 `quote_matches(members[n].source, quote)`를 확인한다.
- 상태 이력의 `at`은 근거 메일의 `Member.at`이다.
- 새 이슈 번호는 기존 최대 번호 + 1부터, 새 항목 번호는 그 이슈의 최대 번호 + 1부터 붙인다.
- 글은 기존 `sanitize`로 다듬고 길이를 자른다(제목 80자, 판단·이유 300자, 항목 200자, 요약 200자).

- [x] **Step 1: 실패하는 시험 작성** — 아래 이름과 단언을 넣는다(카드·메일은 시험 안의 작은 도우미로 만든다).
  - `test_add_issue_with_nested_items_and_temp_refs`: `add_issue(ref new_1, items=[ref new_2])` 뒤 `link_issues(a="I1", b="new_1")` → 이슈 2개(`I2`), 항목 `I2-1`, links `{(1,2)}`, errors `()`.
  - `test_change_citing_future_mail_is_rejected`: `allowed={1,2}`인데 `mail: 3` → errors `[ChangeError(0, …)]`, 카드 그대로.
  - `test_dependent_change_fails_with_parent`: 0번 `add_issue`의 인용이 틀림 → 1번 `add_item(issue="new_1")`도 error, reason에 "앞 변경 실패".
  - `test_closed_issue_needs_reopen_before_add_item`: 닫힌 I1에 `add_item` → error. `set_issue_status(open)` 뒤 `add_item` → 적용, 이력 한 줄 더함.
  - `test_replaces_marks_superseded_any_kind_even_in_closed_issue`: 닫힌 I1의 `action` I1-1을 열린 I2의 새 `action`이 대체 → I1-1.state == "superseded", I1.status 그대로. 종류가 다르면 error.
  - `test_finished_item_cannot_reopen`: done 항목에 `set_item_status(open)` → error.
  - `test_short_reply_quote_closes_issue`: 새 본문 "승인합니다."인 메일을 근거로 `set_issue_status(resolved)` → 적용.
  - `test_thread_state_deferred_counts_open`: deferred만 있음 → "open". resolved·cancelled만 → "resolved". 이슈 없음 → "unknown".
  - `test_parse_payload_requires_every_new_mail_line`: 새 번호 {3,4} 중 4 누락 → ValueError.
  - `test_history_time_is_evidence_mail_time`: 이력 `at` == 근거 메일 `Member.at`.
- [x] **Step 2: 실행해 실패 확인.** `uv run pytest tests/features/interpretation/test_issue_card_domain.py -q`
- [x] **Step 3: 구현한다.** 메모리 사본에 순서대로 적용하며 검증하고, 실패한 `ref`와 그것에 기대는 뒤 변경을 함께 errors로 모은다.
- [x] **Step 4: 통과 확인.**
- [x] **Step 5: 커밋.** `git commit -m "feat(interpretation): 이슈 카드 모델과 변경 목록 시험 적용"`

### Task 5: 자료 예산·묶음·다시 쌓기 판단·입력 조립

**Files:**
- Create: `src/mailmgr/features/interpretation/domain/issue_input.py`
- Modify: `src/mailmgr/features/interpretation/domain/thread_card.py` (`mail_block` 분리, `Member.at`·`Member.file_hash` 추가: 둘 다 기본값 `""`, 맨 끝 칸)
- Test: `tests/features/interpretation/test_issue_input.py`

**Interfaces:**
- Consumes: `IssueCard` (Task 4), `Member`, `Line`.
- Produces:

```python
@dataclass(frozen=True) class Reflected: mail_id: int; body_hash: str; file_hash: str
@dataclass(frozen=True) class UpdatePlan: rebuild: bool; new: tuple[Member, ...]          # new가 비고 rebuild가 거짓이면 할 일 없음
def mail_block(member: Member, body: str) -> str                                          # 지금 assemble의 메일 하나 부분 그대로
def plan_update(members: Sequence[Member], reflected: Mapping[int, Reflected], *, method: str | None, input_hash: str | None) -> UpdatePlan
def split_batch(new: Sequence[Member], share: int, *, max_mails: int = 10, gap_hours: int = 12) -> tuple[int, bool]   # (첫 묶음 통수, 잘라야 하는 메일 있음)
def is_short(members: Sequence[Member], data_budget: int) -> bool                          # 50%·10통
def render_card(card: IssueCard, lines: Sequence[tuple[int, str, str]], keep_ns: Collection[int], share: int) -> str
def render_new(members: Sequence[Member], share: int) -> str                              # 몫 넘는 한 통은 본문을 잘라 넣고 '(잘림)' 표시
```

- `plan_update`가 `rebuild=True`인 경우는 설계 문서 '처음부터 다시 쌓는 경우'를 따른다.
  - `reflected`에 있는 `mail_id`가 `members`(등재 구성원)에 없다.
  - 반영된 메일의 `body_hash`나 `file_hash`가 다르다.
  - 반영되지 않은 구성원 중 번호가 반영된 최대 번호보다 작은 메일이 있다.
  - `method == "rule"`이다.
  - `input_hash == ""`이다.
  - `reflected`가 비었으면 처음 만들기다(`rebuild=True`).
- `render_card`의 줄이는 순서는 설계 문서 '갱신 에이전트의 입력'의 1→2→3이다. `keep_ns`(열린·보류 이슈 근거 메일) 줄은 남긴다.

- [x] **Step 1: 실패하는 시험 작성**
  - `test_split_batch_cuts_at_latest_12h_gap_only_when_limit_hit`: 11통이 2시간 간격이고 4번째 뒤에 15시간, 8번째 뒤에 13시간 간격 → `(8, False)`. 같은 메일 5통(한도 아래) → `(5, False)`.
  - `test_split_batch_daily_mails_not_split_one_by_one`: 하루 한 통 10통, 몫 충분 → `(10, False)`.
  - `test_split_batch_single_long_mail_is_kept_and_cut`: 첫 메일 본문이 몫의 2배 → `(1, True)`. `render_new` 결과 길이 ≤ 몫, '(잘림)' 포함.
  - `test_plan_rebuilds_when_reflected_mail_not_indexed`, `test_plan_rebuilds_on_earlier_mail`, `test_plan_rebuilds_on_file_hash_change`, `test_plan_rebuilds_for_rule_card_and_cleared_hash`, `test_plan_continues_with_new_tail`: 각각 `UpdatePlan` 값을 단언한다.
  - `test_render_card_shrinks_in_order`: 한 줄 많음 → 오래된 한 줄부터 빠지고 `keep_ns` 줄은 남음. 그래도 넘으면 닫힌 이슈 결정이 빠지고, 그다음 열린 이슈의 완료 항목이 번호·종류만 남는다. 결과 길이 ≤ 몫.
  - `test_mail_block_matches_old_assemble`: 기존 `assemble` 출력 안에 `mail_block` 결과가 그대로 들어 있다(옛 카드 입력 불변).
- [x] **Step 2: 실패 확인.** `uv run pytest tests/features/interpretation/test_issue_input.py -q`
- [x] **Step 3: 구현.** `assemble`은 `mail_block`을 부르도록만 바꾼다(출력 동일).
- [x] **Step 4: 통과 확인.** 이 시험과 `uv run pytest tests/features/interpretation/test_thread_cards.py tests/features/interpretation/test_input_budget.py -q`.
- [x] **Step 5: 커밋.** `git commit -m "feat(interpretation): 자료 예산 묶음·다시 쌓기 판단·이슈 카드 입력 조립"`

### Task 6: 이슈 카드 저장과 부분 지문

**Files:**
- Create: `src/mailmgr/features/interpretation/issue_store.py`
- Modify: `src/mailmgr/features/interpretation/thread_cards.py` (`thread_input`이 `Member.at`(ISO)·`Member.file_hash`(파일 해석 목록 JSON의 sha256)를 채우고, `ThreadInput.parts: tuple[tuple[int, str, tuple[Mapping[str, Any], ...]], ...]`를 더함)
- Test: `tests/features/interpretation/test_issue_store.py`

**Interfaces:**
- Consumes: Task 3 표, Task 4 모델, Task 5 `Reflected`.
- Produces:

```python
@dataclass(frozen=True) class StoredCard: card: IssueCard; method: str | None; input_hash: str | None; format: int; truncated: bool
def load_card(conn, thread_id: int, members: Sequence[Member]) -> StoredCard | None   # mail_id → n 변환. 근거 메일이 지금 구성원에 없으면 None(plan_update가 그 전에 다시 쌓기로 판단한다)
def reflected(conn, thread_id: int) -> dict[int, Reflected]                          # line<>'' 인 thread_card_mail만
def issue_fingerprint(parts: Sequence[tuple[int, str, Sequence[Mapping[str, Any]]]]) -> str   # 기존 fingerprint와 같은 직렬화, 앞머리만 ISSUE_FORMAT
def partial_hash(value: ThreadInput, upto_n: int) -> str                             # issue_fingerprint(parts 중 n<=upto_n)
def save_card(conn, value: ThreadInput, card: IssueCard, lines: Sequence[Line], upto_n: int, *, model: str | None, run_id: int | None, truncated: bool, dropped: int) -> None
def clear_card(conn, thread_id: int) -> None
def save_failure(conn, value: ThreadInput, *, model: str | None, run_id: int | None) -> None   # failed_hash=value.input_hash(전체), 첫 카드면 빈 thread_card_mail 행(삭제 트리거용)
def progress(conn, thread_id: int, value: ThreadInput) -> tuple[int, int]            # (반영 수, 등재 구성원 수)
```

- `save_card`가 저장하는 `thread_card`: `format=2`, `method='llm'`, `state=thread_state(card)`, `input_hash=partial_hash(...)`, `mail_count`=반영 수, `dropped`, `truncated`(이전 값과 OR).
- 한 줄은 지금 `_save`처럼 고정한다. 본문 지문이 같은 반영 메일의 한 줄은 새 값으로 바꾸지 않는다.
- 이슈 표는 지우고 다시 넣는다(그 스레드 행만). 손대지 않은 이슈의 글이 바뀌지 않는 것은 시험 적용이 보장한다.

- [x] **Step 1: 실패하는 시험 작성**
  - `test_save_and_load_roundtrip`: 이슈 2·이력·항목(대체 포함)·관계를 저장 → `load_card`가 같은 `IssueCard`를 돌려준다.
  - `test_partial_hash_equals_full_when_all_reflected`: `partial_hash(value, last_n) == issue_fingerprint(value.parts)`, 중간 번호면 다름.
  - `test_failure_keeps_card_and_sets_full_failed_hash`: 기존 카드가 있을 때 실패 → 이슈 표 그대로, `failed_hash == value.input_hash`.
  - `test_reflected_ignores_blank_failure_rows`: 첫 카드 실패의 빈 행은 `reflected()`에 없음.
  - `test_frozen_lines_kept_on_save`.
- [x] **Step 2: 실패 확인.**
- [x] **Step 3: 구현.**
- [x] **Step 4: 통과 확인.** 이 시험과 `uv run pytest tests/features/interpretation -q`.
- [x] **Step 5: 커밋.** `git commit -m "feat(interpretation): 이슈 카드 저장·부분 지문·진행 수"`

### Task 7: 새 단계 `thread_card_issues`와 프롬프트

**Files:**
- Create: `src/mailmgr/prompts/thread_card_issues.md`, `src/mailmgr/prompts/thread_card_issues.retry.md`
- Modify: `src/mailmgr/core/llm/defaults.py`, `src/mailmgr/core/llm/config.py` (`_FOLLOWS`), `src/mailmgr/app/llm_api.py` (도구 단계 묶음), `src/mailmgr/app/build/api.py`, `web/src/llm-settings.tsx`, `web/src/qa-stage-models.tsx`
- Test: `tests/core/test_llm_issue_stage.py`

**Interfaces:**
- Produces: 단계 `thread_card_issues`. 기본값은 `ollama`, `gemma4:e4b`, `max_tokens=3072`, `num_ctx=16384`, `thinking=False`, `retry_thinking=False`, `response_format=None`(도구 없는 경로는 Task 8이 `response_format="json"`으로 따로 부른다). `for_endpoint`는 원격(CLI·로컬 Ollama 아님)이면 `max_tokens=8192`, `num_ctx=65536`, `thinking=False`로 바꾼다.

- [x] **Step 1: 실패하는 시험 작성**

```python
def test_issue_stage_follows_thread_card_endpoint(config_with_nvidia_thread_card):
    st = load_stage(config_with_nvidia_thread_card, "thread_card_issues")
    assert (st.endpoint, st.model) == ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b")
    assert (st.num_ctx, st.max_tokens, st.thinking, st.retry_thinking) == (65536, 8192, False, False)

def test_issue_stage_local_defaults(default_config):
    st = load_stage(default_config, "thread_card_issues")
    assert (st.endpoint, st.num_ctx, st.max_tokens) == ("ollama", 16384, 3072)

def test_issue_stage_is_tool_stage_in_settings_api(client):
    row = next(s for s in client.get("/api/llm/stages").json() if s["stage"] == "thread_card_issues")
    assert row["group"] == "agent"
```

(설정 API 경로·응답 꼴은 `llm_api.py`의 기존 시험을 따른다.)

- [x] **Step 2: 실패 확인.** `uv run pytest tests/core/test_llm_issue_stage.py -q`
- [x] **Step 3: 구현과 프롬프트.**
  - 지시문(한국어)에 넣을 것: 역할, 입력 꼴(현재 카드·한 줄·새 메일), 항목 종류와 판정 기준(설계 문서 '항목 종류'), 항목 글은 주어·대상·동작이 다 들어간 한 문장, 같은 요청 재수신은 새 할 일 금지, 애매하면 새 이슈와 관련 이슈, 인용은 원문 그대로 8~200자, 열거 값, 출력 JSON 꼴(설계 문서의 예), 도구가 있으면 `submit_changes`로 끝냄.
  - 예시는 샘플과 무관한 업무 장면(사무용품 구매, 교육장 대관 등) 하나만 쓴다.
  - 재시도 지시문에는 형식 오류 때 JSON만 다시 내라는 안내를 쓴다.
  - 화면 이름은 '스레드 카드(이슈)'이고, 단계별 모델 목록의 'AI 정리' 묶음에 넣는다.
- [x] **Step 4: 통과 확인.** 이 시험과 `uv run pytest tests/core -q -k "llm and (stage or default)"`, `cd web && npm run typecheck`.
- [x] **Step 5: 커밋.** `git commit -m "feat(llm): 이슈 카드 단계 thread_card_issues와 지시문"`

### Task 8: 모델 호출 — 도구 없는 한 번과 LangGraph 갱신 에이전트

**Files:**
- Create: `src/mailmgr/features/interpretation/issue_agent.py`
- Test: `tests/features/interpretation/test_issue_agent.py`

**Interfaces:**
- Consumes: `LlmGateway.prepare(...).run_detached()`, `ToolSpec`, `json_instruction`(`core.llm.tools`), Task 4 `parse_payload`·`simulate`, Task 5 `render_card`·`render_new`.
- Produces:

```python
ISSUE_STAGE = "thread_card_issues"
LOOKUP_LIMIT, CONTEXT_STOP = 8, 0.75
TOOL_LIMITS = {"read_mail": 3000, "search_thread": 2000, "closed_issue": 2500}
@dataclass(frozen=True) class StepInput: thread_id: int; title: str; people: tuple[str, ...]; card: IssueCard; lines: tuple[tuple[int, str, str], ...]; visible: tuple[Member, ...]; new: tuple[Member, ...]; use_tools: bool; data_budget: int
@dataclass(frozen=True) class StepOutput: payload: Payload | None; simulation: Simulation | None; runs: tuple[DetachedResult, ...]; lookups: int; returned: bool
def data_budget(gateway: LlmGateway, *, tools: bool) -> int                 # input_chars - 지시문 - 재시도 - (도구 정의: max(json_instruction(cli=False/True))) - 감싸는 글
def run_once(gateway: LlmGateway, step: StepInput) -> StepOutput           # 도구 없음, response_format json, validate=parse_payload
def run_agent(gateway: LlmGateway, step: StepInput) -> StepOutput          # LangGraph
```

- **그래프**: `StateGraph`. 상태는 messages, lookups, submitted, simulation, returned, runs다. 노드는 `agent → tools → agent …`, 제출이 오면 `check`, 틀린 변경이 있고 `returned`가 거짓이면 `retry → agent(제출만)`, 끝.
- **에이전트 노드**는 매번 `gateway.prepare(ISSUE_STAGE, messages, validate=None, tools=...)`를 `run_detached()`로 부른다. `lookups >= LOOKUP_LIMIT`이거나, 메시지 글자 수가 `data_budget`의 `CONTEXT_STOP` 이상이거나, `retry` 뒤이면 tools를 `(submit_changes,)`만 남긴다.
- 모델이 도구 호출 없이 글을 내면, 그 글을 `parse_payload`로 읽어 성공하면 제출로 본다. 실패하면 "submit_changes로 끝내라"는 안내를 붙이고 조회 1회로 센다.
- **도구**
  - `read_mail(n)`: 새 본문·날짜·보낸 사람·받는 사람·회신 대상·'내가 보냄'·파일 해석.
  - `search_thread(words)`: 제목·새 본문·파일 해석에서 공백·대소문자를 무시한 부분 일치로 찾아, 번호와 그 문장(`split_sentences`)을 돌려준다.
  - `closed_issue(issue)`: 닫힌 이슈 세부.
  - `submit_changes(summary, mails, changes)`
  - 조회 도구는 `visible`(지금 묶음까지)만 본다. 결과는 `TOOL_LIMITS`로 자르고 "(잘림)"을 붙인다.
- **되돌림**: `HumanMessage`로 틀린 변경의 위치·이유를 보내고 `summary`와 고친 `changes`만 받는다. 1차의 맞는 변경 뒤에 붙여 다시 `simulate`한다. 되돌림 응답이 깨지면 1차의 맞는 변경과 1차 요약만 쓴다.
- 이 모듈은 DB를 만지지 않는다. 실행 기록은 `runs`로 돌려주고 Task 9가 저장한다.

- [x] **Step 1: 실패하는 시험 작성** — 가짜 모델은 기존 `test_thread_cards.py`의 `Env.models`처럼 `LlmGateway(MemoryCredentialStore(), factory)`에 넣고, 차례마다 정해 둔 `AIMessage`(도구 호출은 `tool_calls=[{"name":…, "args":…, "id":…}]`)를 돌려준다.
  - `test_run_once_returns_simulated_card`: 짧은 스레드 3통, 이슈 하나 추가 응답 → `simulation.errors == ()`, 호출 1회.
  - `test_agent_lookup_limit_forces_submit_only`: 모델이 계속 `read_mail` → 9번째 호출의 tools 이름이 `["submit_changes"]`.
  - `test_agent_context_stop_forces_submit_only`: `data_budget`을 작게 → 75% 넘은 뒤 tools가 제출만.
  - `test_tools_do_not_see_future_mails`: `visible`이 1~5일 때 `read_mail(6)`의 결과에 "없는 메일"이 있고 본문 글자는 없다.
  - `test_tool_result_is_capped`: 4,000자 본문 `read_mail` 결과 ≤ 3,000자 + "(잘림)".
  - `test_plain_text_json_is_accepted_as_submission`.
  - `test_return_once_then_drop`: 1차 제출에 틀린 변경 1 → 되돌림 1회 → 또 틀림 → 그 변경만 빠지고 `returned=True`, 모델 호출은 제출 2회.
  - `test_broken_return_keeps_first_valid_changes`.
  - `test_agent_runs_outside_transaction`: 가짜 모델 안에서 `assert not conn.in_transaction`(Task 9와 같이 쓰는 저장소의 쓰기 연결).
- [x] **Step 2: 실패 확인.** `uv run pytest tests/features/interpretation/test_issue_agent.py -q`
- [x] **Step 3: 구현.**
- [x] **Step 4: 통과 확인.** 이 시험과 `uv run lint-imports`.
- [x] **Step 5: 커밋.** `git commit -m "feat(interpretation): 이슈 카드 갱신 에이전트(LangGraph)와 도구 없는 한 번 호출"`

### Task 9: 묶음 한 번 처리와 조정용 명령

**Files:**
- Create: `src/mailmgr/features/interpretation/issue_cards.py`, `src/mailmgr/app/issue_card_cli.py`
- Modify: `src/mailmgr/app/cli.py` (`debug issue-card`)
- Test: `tests/features/interpretation/test_issue_cards.py`, `tests/test_issue_card_cli.py`

**Interfaces:**
- Consumes: Task 5 `plan_update`·`split_batch`·`is_short`, Task 6 저장 함수, Task 8 `run_once`·`run_agent`·`data_budget`.
- Produces:

```python
@dataclass(frozen=True) class Step: value: ThreadInput; stored: StoredCard | None; rebuild: bool; batch: tuple[Member, ...]; cut: bool; input: StepInput; card_hash: str | None
@dataclass(frozen=True) class StepResult: status: str; reflected: int; total: int; lookups: int; changes: int; dropped: int   # status: 'saved'|'failed'|'stale'|'done'
def prepare_step(conn, thread_id: int, state: MailState, owners: Collection[str], gateway: LlmGateway, *, reset: bool = False) -> Step | None   # None = 할 일 없음
def run_step(gateway: LlmGateway, step: Step) -> StepOutput
def apply_step(conn, step: Step, output: StepOutput, state: MailState) -> StepResult
def build_thread(store: Store, gateway: LlmGateway, thread_id: int, state: MailState, owners: Collection[str], *, reset: bool = False, max_batches: int | None = None, on_step: Callable[[StepResult], None] | None = None) -> list[StepResult]
```

- **`prepare_step`**
  - `rebuild`면 빈 카드에서 시작한다(저장은 `apply_step`에서 지우고 다시 넣는다).
  - 처음 만들기에서 짧은 스레드면 전체를 한 묶음, `use_tools=False`로 둔다.
  - 아니면 `split_batch`로 첫 묶음을 정한다. 첫 묶음(카드 없음)은 `use_tools=False`, 그다음은 설계 문서 '고치기' 조건으로 정한다. 도구 없는 고치기 조건은 새 메일 10통 이하, 카드·한 줄·새 메일이 50% 안, 닫힌 이슈 없음이다.
  - `visible`은 지금 묶음 끝 번호까지다.
- **`apply_step`**(쓰기 트랜잭션 안)
  - 먼저 `runs`를 저장한다(`DetachedResult.save`).
  - **반영 직전 확인**: `thread_input`을 다시 읽어 지금 묶음까지의 등재 구성원 `mail_id`·본문 지문이 같은지, 반영된 최대 번호보다 앞선 새 등재 메일이 없는지, `thread_card.input_hash`가 `step.card_hash`와 같은지 본다. 어긋나면 `stale`을 돌려주고 아무것도 쓰지 않는다.
  - 결과가 없으면 `save_failure` 뒤 `failed`를 돌려준다.
  - 결과가 있으면 `save_card`를 부르고, 마지막 실행 기록에 `record_run_counts(conn, run_id, thread_id=…, batch_first=…, batch_last=…, new_mails=…, lookups=…, changes=…, dropped=…)`를 남긴다.
- **`build_thread`**: `store.reader()`로 `prepare_step`, 모델 호출, `with store.batch() as conn: apply_step`을 반복한다. 할 일이 없거나 `failed`·`stale`이거나 `max_batches`에 이르면 멈춘다. 한 스레드의 묶음은 차례로 돈다.
- **명령**: `mailmgr debug issue-card --thread 123 [--data-dir 폴더] [--config-dir 폴더] [--reset] [--batches N] [--endpoints "nvidia:9"]`.
  - `RunLock`을 잡는다. 진행을 "묶음 3: 58통 중 30통 반영 · 조회 4 · 변경 7 · 버림 1"처럼 출력한다. 본문 글자는 출력하지 않는다.
  - 로컬 Ollama 단계면 기존 명령처럼 GPU 자리를 잡는다.
  - 끝나면 그 스레드의 OKF 문서는 만들지 않는다(조정 기간).

- [x] **Step 1: 실패하는 시험 작성** — 가짜 모델이 묶음마다 들어온 새 메일 번호에 맞는 응답을 만든다.
  - `test_build_long_thread_in_batches_saves_each`: 23통(2시간 간격, 9통·8통 뒤에 15시간 간격), 짧은 본문 → 묶음 3번, 매 묶음 뒤 `progress`가 늘고, 마지막 `input_hash == issue_fingerprint(value.parts)`.
  - `test_build_resumes_after_interruption`: `max_batches=1` 뒤 다시 `build_thread` → 이어서 남은 묶음만 호출(이미 반영된 메일 번호는 새 메일로 다시 보내지 않음).
  - `test_stale_result_discarded_when_member_changes`: 가짜 모델 안에서 다른 연결로 구성원 하나를 `excluded`로 → `stale`, 이슈 표 그대로.
  - `test_build_rebuilds_after_exclusion`: 반영 뒤 반영 메일을 제외 → 다음 `build_thread`가 처음부터(첫 호출 입력에 현재 카드 없음).
  - `test_build_marks_truncated_for_cut_mail`.
  - `test_first_card_failure_keeps_delete_trigger_rows`: 응답이 계속 깨짐 → `thread_card.status='failed'`, `failed_hash`, 빈 `thread_card_mail` 행.
  - `test_run_counts_recorded_without_body`: 마지막 `ai_run`의 계수에 `lookups`·`dropped`가 있고 본문 글자가 없다.
  - `test_cli_prints_progress` (`tests/test_issue_card_cli.py`): 합성 데이터 폴더, 가짜 게이트웨이 주입 → 종료 코드 0, 출력에 "통 반영".
- [x] **Step 2: 실패 확인.**
- [x] **Step 3: 구현.**
- [x] **Step 4: 통과 확인.** 이 시험들과 `uv run pytest tests/features/interpretation -q`.
- [x] **Step 5: 커밋.** `git commit -m "feat(interpretation): 이슈 카드 묶음 처리와 mailmgr debug issue-card"`

### Task 10: 카드 탭 이슈 화면과 근거 맥락 팝업

**Files:**
- Modify: `src/mailmgr/features/viewer/cards.py`, `src/mailmgr/features/interpretation/card_read.py`, `src/mailmgr/app/cards.py`, `src/mailmgr/app/viewer_api.py`, `web/src/cards.tsx`
- Create: `web/src/card-issues.tsx`, `web/src/card-issues.css`
- Test: `tests/features/viewer/test_cards.py`(추가), `tests/features/viewer/test_cards_browser.py`(추가, `MAILMGR_TEST_BROWSER=1`)

**Interfaces:**
- Consumes: Task 3 표, Task 2 `excerpt_context`, Task 6 `progress`.
- Produces:
  - 읽기 모델: `CardIssueItem(no: str, kind: str, text: str, mail_id: int, owner: str, due: str, direction: str, state: str, replaces: str | None, superseded_by: str | None)`, `CardHistory(seq: int, status: str, reason: str, mail_id: int, at: str)`, `CardIssue(no: str, title: str, status: str, judgment: str, mail_id: int, history: tuple[CardHistory, ...], items: tuple[CardIssueItem, ...], links: tuple[str, ...])`. `CardDetail`에 `format: int`, `issues: tuple[CardIssue, ...]`, `reflected: int`, `total: int`을 더한다(형식 판 1 카드는 `issues=()`).
  - 화면으로 원문 인용은 보내지 않는다. 판단·이력·항목에는 근거 메일 번호만 싣는다(누르면 열 메일).
  - 근거 맥락 API: `GET /api/cards/{thread_id}/evidence/{ref}`. `ref`는 `I{n}`(판단), `I{n}-{m}`(항목), `I{n}-{m}s`(항목 상태 근거), `I{n}h{k}`(이력 k번째) 중 하나이고 정규식으로 검사한다. 응답은 `{"mail_id": int, "before": str, "quote": str, "after": str}`다. 근거 메일이 `mailbox_target()`에 없거나 `excerpt_context`가 `None`이면 404를 돌려준다.
  - 메일 열기: `/mail/{id}#find=`에 인용을 붙이는 일은 화면이 근거 맥락 API 응답의 `quote`로 한다(주소의 조각은 서버에 가지 않는다).
  - 보이지 않는 메일을 근거로 한 판단·이력·항목은 읽기 모델에서 뺀다(지금 `visible` 방식).
  - 형식 판 2 카드의 상태 배지는 `thread_card.state`(계산값)다.

- [x] **Step 1: 실패하는 시험 작성**
  - `test_detail_returns_issues_without_quotes`: 형식 판 2 카드 → `issues[0]["items"][0]`에 `quote` 키 없음, `reflected`·`total` 값.
  - `test_evidence_returns_context`: 앞뒤 2문장과 `quote`.
  - `test_evidence_404_for_hidden_mail_and_bad_ref`: 제외 메일 근거 → 404, `ref="x"` → 404(또는 400). 서버 기록에 인용 글자가 없음(`caplog`).
  - `test_old_format_card_detail_unchanged`: 형식 판 1 카드 응답이 지금과 같다(`issues == []`).
  - 브라우저 시험 `test_issue_card_popup_and_open_mail`:
    - 마우스를 올리면 팝업에 강조된 인용이 보인다.
    - ⓘ에 키보드 포커스를 두고 Enter를 누르면 팝업이 열린다.
    - 항목을 누르면 메일 보기가 열리고 주소에 `#find=`가 붙는다.
    - 해결 이슈는 접혀 있다.
- [x] **Step 2: 실패 확인.** `uv run pytest tests/features/viewer/test_cards.py -q`
- [x] **Step 3: 구현.**
  - `card-issues.tsx`는 설계 문서 '화면 (카드 탭)'의 배치를 따른다.
    - 열린·보류 이슈는 위에 펼치고, 해결·취소 이슈는 아래에 접는다.
    - 이슈 머리는 제목, `[미결·보류·해결·취소 · AI 판단]`이다. 판단 줄과 항목 줄 끝에 ⓘ를 둔다.
    - 항목 앞에는 결정·할 일·미결/향후·사실 이름표를 붙인다. 할 일 뒤에는 (방향, 기한)을 붙인다.
    - 대체된 항목은 흐리게 '대체됨'으로 보인다. 상태 이력은 접어 둔다.
  - 팝업은 마우스를 올리면 열리고, ⓘ 단추의 포커스·클릭·탭으로도 열고 닫는다. 응답은 이슈별로 기억해 같은 근거를 다시 묻지 않는다.
  - `cards.tsx`의 `CardReading`은 `card.format >= 2`이면 '진행 상태'와 옛 항목 절 대신 `IssueList`를 보인다.
  - 머리에는 `reflected < total`이면 "N통 중 M통 반영"을, `truncated`면 "본문 일부만 본 메일이 있음"을 보인다.
  - 메일 한 줄 목록은 그대로 둔다.
- [x] **Step 4: 통과 확인.**
  - `uv run pytest tests/features/viewer -q`
  - `cd web && npm run lint && npm run typecheck && npm run build`
  - `MAILMGR_TEST_BROWSER=1 uv run pytest tests/features/viewer/test_cards_browser.py -n 0 -q -k issue`
- [x] **Step 5: 커밋.** `git commit -m "feat(viewer): 카드 탭 이슈 목록과 근거 맥락 팝업"`

### Task 11: 전체 검증, 수동 확인 한 번, 문서 동기화

**Files:**
- Modify: `docs/ARCHITECTURE.md`, `overview/index.html`(OVERVIEW_GUIDE 규칙), 이 계획(진행 기록)

- [x] **Step 1: 검증 명령.** 모두 통과해야 한다. 실패하면 고친 뒤 다시 돌린다.
  - `uv run pytest` (Windows `-n auto` 20워커에서 `kiwipiepy` C++ 초기화 충돌 2건 → `uv run pytest -n 8`으로 3991 passed, 178 skipped; `pst_sample` 미설치로 샘플 PST 시험 생략)
  - `uv run pytest -m "slow and not timing"` (`-n 4`: 18 passed, 36 skipped)
  - `uv run pytest -m timing -n 0` (57 passed, 10 skipped)
  - `MAILMGR_TEST_BROWSER=1 uv run pytest -m "slow or not slow" tests/features/viewer/test_cards_browser.py -n 0` (2 passed)
  - `uv run ruff check .` (통과)
  - `uv run ruff format --check .` (602 파일 통과)
  - `uv run lint-imports` (계약 3/3 유지, 0 위반)
  - `uv run mypy` (288 소스 파일 오류 0)
  - `cd web && npm run lint && npm run typecheck && npm run build` (oxlint 0경고·0오류, tsc·vite 빌드 통과)
- [x] **Step 2: 수동 확인 한 번(실제 모델).**
  - 측정 폴더 `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206`의 `data`를 새 사본 폴더 `data-issue`로 복사한다. 원본 `data`·`data-imported`·`data-view`는 건드리지 않는다.
  - `uv run mailmgr debug issue-card --thread 123 --data-dir <사본> --config-dir C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\config`를 실행했다(일반 버그 수정 `8fd1b0e` 전 1회 + 수정 뒤 `--reset` 1회, 총 2회).
  - 표로 보고할 것: 묶음 수, 묶음별 반영 수·조회 수·변경 수·버린 변경 수, 호출 수, 시간, 마지막 `thread_card.state`, 이슈 수.
  - 내용 품질은 판정하지 않는다. 조정은 사용자가 한다. thread:227·505는 돌리지 않는다.
- [x] **Step 3: 화면 확인.** 8765는 다른 확인용 서버가 쓸 수 있으므로 `cd web && npm run build` 뒤 `uv run mailmgr serve --port 8775 --data-dir <사본> --config-dir …`로 띄워 `#cards/123`의 이슈 목록·접힘/펼침·근거 맥락 팝업·Escape 닫기·이력 토글을 Playwright로 확인하고 서버를 껐다.
- [x] **Step 4: 문서 동기화.** `docs/ARCHITECTURE.md`에 이슈 카드(조정 기간, 명령, 표, 단계, 화면)를 현재 구조로 쓰고, `overview/`를 맞춘다. 이 계획의 단계에 체크와 측정 표를 남긴다. `graphify update .`을 실행한다.
- [x] **Step 5: 마무리.** `git diff --stat`으로 시크릿·회사 메일 글이 없는지 확인하고 커밋한다(`docs: 이슈 카드 조정 기간 구조와 수동 확인 기록`). worker_done에는 아래를 넣는다.
  - 검증 명령 결과
  - 수동 확인 표
  - 확인하지 못한 항목

## Task 11 수동 확인 기록 (2026-12-07)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `thread:123` (등재 16통, 모델 `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, 원격 65,536/8,192, 생각 끔). `thread:227`·`thread:505` 미실행.

| 실행 | 비고 | 묶음 수 | 호출 수 | 조회 수 | 묶음별 반영·변경·버림 | 버림 이유(`ChangeError`) | 이슈 수·상태 분포 | `thread_card.state` | 시간 | 저장 여부 |
|---|---|---:|---:|---:|---|---|---|---:|---:|---|
| 1차 | `8fd1b0e` 전 | 2 | 4 (`ai_run` 20191~20194) | 0 | 묶음 1: 9/16 · 변경 0 · 버림 2<br>묶음 2: 16/16 · 변경 0 · 버림 4 | (수정 전 미출력; 선택 칸 JSON `null` 거부 포함) | 0 | `unknown` | 36.98s | 저장(`format=2`) |
| 2차 | `8fd1b0e` 뒤 `--reset` | 2 | 4 (`ai_run` 20195~20198) | 0 | 묶음 1: 9/16 · 변경 0 · 버림 6<br>묶음 2: 16/16 · 변경 7 · 버림 4 | 묶음 1: 근거 인용 불일치 1, 앞 변경 실패(참조 항목 미생성) 5<br>묶음 2: 없는 항목 번호 1, 잘못된 항목 번호 2, 닫힌 이슈 항목 추가 금지 1 | 1 (`resolved`: 1; 항목 `action` open 2·`decision` 1·`fact` 2, 이력 2) | `resolved` | 51.51s | 저장(`format=2`) |

### 화면 확인 (`--port 8775`, `#cards/123`)
- API: `GET /api/cards/123` (`200`, `format=2`, `issues=1`), `GET /api/cards/123/evidence/{I1|I1-1|I1h1}` (`200`, 앞뒤 맥락·`quote`·`mail_id` 정상).
- 브라우저(Playwright): 닫힌 이슈(`resolved`) 초기 접힘 → 클릭 펼침, 항목 5·이력 2·근거 단추 8개 렌더, 판단·항목·이력 근거 팝업 `<mark>` 강조 및 `/mail/{id}#find=` 링크 확인, `Escape`로 팝업만 닫히고 카드 상세 패널 유지(`deab87c`로 수정), 콘솔·페이지 오류 0건. 확인 뒤 8775 서버 종료 확인.

## 조정 1차 (2026-12-07): 실행 추적·인용 자동 보정·되돌림 안내 구체화

프롬프트 본문 규칙·예시는 바꾸지 않고, 일반 규칙 세 가지만 반영했다.
- **실행 추적 `--trace`**: `mailmgr debug issue-card --trace <파일>`(JSONL)이 묶음마다 스레드·범위·도구 사용 여부·호출별 원문 출력(도구 호출 포함)·시험 적용 결과·보정 내역을 기록한다. 저장소 안 경로는 거절한다.
- **인용 자동 보정(`domain/issue_card.py`)**: `quote_matches` 실패 시 (1) 같은 메일 새 본문에서 `matched_excerpt`(`source_line`) 원문 줄 보정(200자 이하, `line`), (2) 그래도 실패하면 `allowed` 가운데 정확히 한 통에서만 `quote_matches`가 참일 때 메일 번호 보정(`mail`). 보정 수는 `Simulation`·`StepResult`·CLI·`ai_run`·`--trace`에 남긴다.
- **되돌림 안내 구체화(`issue_agent.py`)**: 실패 변경마다 `op`·`mail`·`quote`·이유 표시, `앞 변경 실패`를 원인 변경 아래 묶기(`changes[k]를 고치면 함께 다시 보내야 하는 변경`), 닫힌 이슈 현재 상태·재오픈/새 이슈 안내, 없는/잘못된 번호에 실제 항목/이슈 번호 목록 안내, 1차 통과 임시 번호의 정식 번호 대응(`new_1=I2` 등) 표시, 2차 응답의 중복 임시 번호 정의·뒤 참조 자동 개명(미정의 참조는 1차 정의 유지).

### thread:123 성능 평가 (조정 1차, 3회)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `thread:123` (등재 16통, `--reset --trace <data-issue\reports\trace-N.jsonl>`). `thread:227`·`thread:505` 미실행. 상태 정확도는 측정만 하고 합격 기준으로 쓰지 않는다.

| 회차 | 묶음 | 호출 | 조회 | 적용/버림 | 버림 이유 분포(최종) | 보정(줄·메일) | 이슈 수·상태 분포 | 열린 항목 수 | 스레드 `state` | 시간 |
|---|---:|---:|---:|---|---|---|---:|---:|---|---:|
| 기준(이전 2차) | 2 | 4 | 0 | 7 / 10 | 근거 인용 불일치 1, 앞 변경 실패 5, 없는 항목 번호 1, 잘못된 항목 번호 2, 닫힌 이슈 항목 추가 금지 1 | 0 (줄 0·메일 0) | 1 (`resolved`: 1) | 2 | `resolved` | 51.51s |
| 1회 | 2 | 3 | 0 | 17 / 3 | 닫힌 이슈 항목 추가 금지 1, 닫힌 이슈 항목 상태 변경 금지 2 | 0 (줄 0·메일 0) | 1 (`resolved`: 1) | 0 | `resolved` | 21.39s |
| 2회 | 2 | 2 | 0 | 9 / 0 | 없음 | 0 (줄 0·메일 0) | 1 (`open`: 1) | 4 | `open` | 102.42s |
| 3회 | 2 | 3 | 0 | 8 / 3 | 열린 상태 아닌 항목 변경 금지 2, 상태 변경 불가 항목 종류 1 | 1 (줄 1·메일 0) | 1 (`resolved`: 1) | 4 | `resolved` | 25.65s |

### trace 기준 남은 버림 유형 요약 (3회 합계 최종 6건)
- **근거 인용 불일치 / 연쇄 실패**: 0건(기준 6건 → 0건; 3회 묶음 1의 `add_issue` 1건이 줄 보정으로 통과).
- **1차에서 닫힌 이슈에 2차 되돌림이 다시 열지 않고 추가·상태 변경 (3건, 1회 묶음 2)**: 1차 호출 끝의 `set_issue_status(resolved)`가 이미 통과해 이슈가 닫힌 뒤, 2차 되돌림이 `open` 재오픈 없이 `add_item` 1건·`set_item_status` 2건을 제출해 거절됨.
- **이미 비-`open` 상태로 만든 항목에 `set_item_status` 재호출 (2건, 3회 묶음 1)**: `add_issue.items`에 이미 완료 상태로 넣은 항목에 같은 목록·되돌림에서 `set_item_status`를 다시 호출해 거절됨.
- **상태가 없는 항목 종류(`decision`·`fact`)에 `set_item_status` 호출 (최종 1건, 3회 묶음 1; 1차 단계 1회 묶음 2에서 5건)**: `action`·`open_point` 외 종류에 상태 변경을 시도해 거절됨.
- 참고: 2회 실행 시간이 긴 이유(102.42s)는 묶음 1·2 모두 게이트웨이 JSON 형식 재시도가 3시도까지 일어났기 때문이며, 파싱 통과 뒤 변경 적용은 버림 0건이었다.

## 조정 2차 (2026-12-07): 요청 대조 검사·같은 상태 무시·해결 일관성 검사

조정 1차 3회 평가에서 확인된 일반 유형을 기준으로 세 가지 규칙과 프롬프트 일반 문장 두 줄을 추가했다(예시 미변경).
- **A. 요청 대조 검사**: `missing_request_mails`로 이번 묶음 `mails` 중 `role="request"`이면서 `action`·`open_point` 근거로 쓰이지 않은 메일을 검출한다. 누락이 있으면 기존 오류와 함께(최대 1회) 되돌림을 일으키고, 되돌림 뒤에도 남으면 변경을 버리지 않고 `StepResult`·CLI(`요청 누락 N개`)·`ai_run`·`--trace`에 기록한다.
- **B. 같은 상태 요청 무시**: `set_item_status`·`set_issue_status`가 이미 같은 상태를 요청하면 오류가 아니라 무시(이력 미기록)하고 `ignored`로 따로 센다.
- **C. 해결 일관성 검사**: `set_issue_status`/`add_issue`가 `resolved`·`cancelled`를 지정할 때 그 이슈에 열린 `action`(상태 `open`) 또는 `open_point`(상태 `open`)가 남아 있으면 남은 항목 번호와 함께 거르고 되돌림 안내를 붙인다(`action`의 `unknown`은 열린 것으로 보지 않으며 `deferred` 전환은 허용).

### thread:123 성능 평가 (조정 2차, 3회)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `thread:123` (등재 16통, `--reset --trace <data-issue\reports\trace2-N.jsonl>`). `thread:227`·`thread:505` 미실행, `gold/` 미열람.

| 회차 | 묶음 | 호출 | 적용 / 버림 / 무시 | 버림 이유 분포(최종) | 요청 누락(전→후) | 이슈 수·상태 | 열린 항목 | `state` | 시간 |
|---|---:|---:|---|---|---|---:|---:|---|---:|
| 1회 | 2 | 4 | 12 / 0 / 2 | 없음 | 0 → 0 (`[]`→`[]`) | 1 (`open`: 1) | 0 | `open` | 69.86s |
| 2회 | 2 | 3 | 15 / 5 / 7 | 상태 변경 불가 항목 종류 3, 잘못된 항목 번호 2 | 2 → 0 (`[12, 14]`→`[]`) | 1 (`open`: 1) | 2 | `open` | 27.57s |
| 3회 | 2 | 3 | 0 / 6 / 0 | 허용되지 않은 항목 종류 1, 앞 변경 실패(항목 4·이슈 1) 5 | 2 → 2 (`[12, 14]`→`[12, 14]`) | 0 | 0 | `unknown` | 27.25s |

- 추적 파일: `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace2-{1,2,3}.jsonl` (저장소 밖).
- 규칙 작동 확인: A(2회 묶음 2에서 `[12, 14]` 누락을 검출해 되돌림에서 모두 해소), B(1회 2건·2회 7건 중복 상태 요청을 오류 없이 무시), C(1회·2회 묶음 2의 1차 닫기 시도를 차단해 `resolved`+열린 항목 조합 0건).

## 조정 3차 (2026-12-07): 해결 안내 전환·되돌림 중복 무시·빈 첫 카드 되돌림·중첩 항목 개별 처리

조정 2차 정답 채점 결과에 따라 일반 규칙 네 가지를 고치고 프롬프트의 닫기 규칙 문장 한 줄만 다듬었다(예시 미변경).
- **1. 해결 일관성(거름 → 안내만)**: 열린 `action`·`open_point`가 남은 이슈의 `resolved`·`cancelled` 전환을 적용하되 "닫힌 이슈의 열린 항목"을 되돌림 사유로만 쓴다(1회 한도 공유, 남으면 기록만). 이번 변경 목록에서 닫힌 이슈의 열린 항목을 `done`·`resolved`·`cancelled`로 끝내는 `set_item_status`만 닫힌 이슈 예외로 허용한다.
- **2. 되돌림 중복 무시**: 결합 목록의 되돌림 구간(`dedup_from`)에서 이미 적용된 항목과 같은 이슈·`kind`·`mail`·정규화 `quote`인 `add_item`/`add_issue.items`와, 1차 통과 이슈와 제목·`mail`·정규화 `quote`가 같은 `add_issue`를 무시(`duplicate_ignored` 별도 집계)하고 임시 번호를 기존 항목·이슈로 잇는다.
- **3. 빈 첫 카드 되돌림**: 기존 카드에 이슈가 없고 새 메일이 있는데 적용된 변경이 0이고 이슈가 비어 있으면 되돌림 사유로 쓴다(기존 이슈가 있을 때의 빈 `changes`는 해당 없음).
- **4. 중첩 항목 개별 처리**: `add_issue` 안 틀린 항목만 버리고 이슈는 유지하며 `ChangeError`에 `changes[i].items[j]` 위치와 연쇄 원인을 기록한다. 1차 통과분 필터(`filter_valid_changes`)도 실패한 중첩 항목만 빼고 부모 `add_issue`를 유지한다.

### thread:123 성능 평가 (조정 3차, 5회)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `thread:123` (등재 16통, `--reset --trace <data-issue\reports\trace3-N.jsonl>`). `thread:227`·`thread:505` 미실행, `gold/` 미열람.

| 회차 | 묶음 | 호출 | 조회 | 적용 / 버림 / 무시(중복) | 버림 이유 분포 | 요청 누락(전→후) | 닫힌 이슈 열린 항목(전→후) | 빈 첫 카드 | 이슈 수·상태 | 열린 항목 | `state` | 시간 |
|---|---:|---:|---:|---|---|---|---:|---|---:|---:|---|---:|
| 1회 | 2 | 3 | 0 | 7 / 0 / 4 (0) | 없음 | 2 → 0 (`[12, 14]`→`[]`) | 0 → 2 | 아니오 | 1 (`resolved`: 1) | 2 | `resolved` | 72.38s |
| 2회 | 2 | 3 | 0 | 8 / 0 / 4 (0) | 없음 | 0 → 0 | 2 → 2 | 아니오 | 1 (`resolved`: 1) | 2 | `resolved` | 27.24s |
| 3회 | 2 | 4 | 0 | 7 / 0 / 1 (0) | 없음 | 2 → 2 (`[1, 12]`→`[1, 12]`) | 2 → 1 | 아니오 | 1 (`resolved`: 1) | 1 | `resolved` | 17.18s |
| 4회 | 2 | 4 | 8 | 19 / 0 / 3 (0) | 없음 | 0 → 0 | 0 → 0 | 아니오 | 6 (`resolved`: 6) | 0 | `resolved` | 28.83s |
| 5회 | 2 | 3 | 0 | 8 / 0 / 0 (0) | 없음 | 2 → 2 (`[12, 14]`→`[12, 14]`) | 0 → 0 | 아니오 | 1 (`resolved`: 1) | 0 | `resolved` | 25.36s |

- 추적 파일: `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace3-{1,2,3,4,5}.jsonl` (저장소 밖).
- 5회 모두 최종 버림 0건(합계 49 적용 / 0 버림 / 12 무시), 빈 첫 카드 0회. 3회차에서 닫힌 이슈의 열린 항목 2→1건으로 되돌림 종료 예외가 실제 작동함.

## 조정 4차 (2026-12-07): 한 호출 안에서 메일별 사건(`events`) 정리 후 반영·코드 대조

묶음 나누기·방향 판정·생각 설정 등 다른 조건은 그대로 두고, 메일별 사건 정리(`events`) → `changes` 반영(`src`/`existing`) → 코드 대조만 추가해 효과를 분리 측정했다.
- **출력 형식과 프롬프트**: `mails[]`마다 `events` 배열(`id`, `type`: `request|decision|fact|done`, `text`, `quote`, 선택 `owner`·`due`·`existing`)을 먼저 적고, `changes`의 각 변경·항목에 `src`(반영한 사건 `id` 배열)를 붙인다. 지어낸 사무용품 예시의 장면은 유지하고 새 칸 형식에만 맞췄다. `parse_payload`는 `events`·`src`·`existing`이 없는 기존 응답과 호환된다.
- **사건 인용 대조와 종류별 반영 검사**: 사건 `quote`는 `quote_matches`·줄 보정으로 검사해 틀린 사건만 대조 대상에서 제외하고 `bad_event_quotes`로 기록한다(버림 수에는 미포함). 시험 적용 뒤 유효 사건이 `existing`(실제 카드 이슈·항목) 또는 적용된 변경의 `src`(종류 맞춤: `request`→`action`·`open_point` 생성 및 미매칭 `done` 존재 시 상태 변경, `decision`→`decision` 생성·이슈 상태 변경, `fact`→항목 생성, `done`→`set_item_status`·`set_issue_status`)로 반영되지 않으면 되돌림 사유(1회 한도 공유)로 올리고 빠진 사건의 `id`·`type`·`text`·`quote`만 안내한다. 기존 `role="request"` 단독 대조는 이 대조로 대체했다.

### thread:123 성능 평가 (조정 4차, 5회, 기본 config·생각 끔)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `thread:123` (등재 16통, `--reset --config-dir ...\config --trace <data-issue\reports\trace4-N.jsonl>`). `thread:227`·`thread:505` 미실행, `gold/` 미열람.

| 회차 | 묶음 | 호출 | 적용 / 버림 / 무시(중복) | 사건 수(request/decision/fact/done, 인용 제외) | 미반영(전→후) | 이슈 수·상태 | 열린 항목 | `state` | 출력 토큰(글자) | 시간 |
|---|---:|---:|---|---|---|---|---:|---|---:|---:|
| 1회 | 2 | 4 | 22 / 8 / 6 (4) | 34 (7/8/17/2, 제외 3) | 24 → 9 | 1 (`open`: 1) | 4 | `open` | 10,777 (21,829) | 62.40s |
| 2회 | 2 | 4 | 39 / 3 / 0 (0) | 39 (5/7/25/2, 제외 2) | 32 → 4 | 1 (`resolved`: 1) | 2 | `resolved` | 10,728 (21,237) | 106.24s |
| 3회 | 2 | 4 | 25 / 6 / 1 (1) | 34 (7/4/20/3, 제외 6) | 15 → 11 | 1 (`resolved`: 1) | 1 | `resolved` | 9,166 (17,491) | 57.85s |
| 4회 | 2 | 4 | 19 / 5 / 10 (8) | 34 (3/6/23/2, 제외 2) | 10 → 2 | 1 (`resolved`: 1) | 0 | `resolved` | 12,459 (18,051) | 92.32s |
| 5회 | 2 | 3 | 24 / 3 / 2 (0) | 27 (4/4/16/3, 제외 0) | 12 → 4 | 1 (`resolved`: 1) | 2 | `resolved` | 8,498 (13,337) | 57.83s |

- 추적 파일: `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace4-{1,2,3,4,5}.jsonl` (저장소 밖).
- 5회 모두 이슈 1개 생성, 1차 묶음은 2~5회차 모두 사건 미반영 0건 달성, 되돌림에서 미반영 사건이 크게 줄었다(합계 93 → 30).

## 조정 5차 (2026-12-07): 완료 자동 연결·방향 코드 판정·메일별 사실 상한

세 가지 일반 규칙을 설계 문서·지시문·도메인·에이전트·배치·CLI에 반영했다.
- **1. 완료 사건 대상 연결과 코드 자동 완료**: `done` 사건에 `target`(같은 묶음 `request` 사건 id 또는 기존 항목 번호 `I1-3`)·`result`(`done` 기본, `cancelled`)를 추가하고, 시험 적용 뒤 `target`이 열린 `action`·`open_point`를 가리키고 모델이 상태를 바꾸지 않았으면 코드(`auto_complete_done_events`)가 `done` 사건의 `mail`·`quote`로 `set_item_status`를 자동 적용한다(조정 3차의 닫힌 이슈 예외 유지, `target`이 없거나 찾지 못하면 기존 미반영 대조·되돌림으로 폴백). 지시문의 `done` 정의를 자료 회신·결과 보고까지 넓히고 지어낸 사무용품 예시의 `2-1`에만 `target`을 더했다(예시 장면 유지).
- **2. `direction` 코드 판정**: `owner_identity`(주소·이름)와 스레드 메일의 `(내가 보냄)` 보낸 사람 및 사용자 주소에 붙은 표시 이름에서 사용자 식별 정보를 모으고, 공백·직급(책임·과장·부장·팀장·님 등)·부서 괄호 표기를 떼고 비교해 `action.direction`을 코드가 덮어쓴다(`owner`가 사용자면 `mine`, 아니고 `member.mine`이면 `waiting`, 아니고 `owner`가 있으면 `others`, `owner`가 비거나 사용자 식별 정보가 없으면 모델 값 유지). 덮어쓴 수(`direction_overrides`)를 `Simulation`·`StepResult`·CLI·`--trace`에 남기고 지시문 설명은 '코드가 다시 정한다'로 줄였다.
- **3. 메일 분량 비례 `fact` 상한(사용자 결정 2026-12-07)**: 메일별 상한 `min(FACT_CAP_MAX, max(1, ceil(chars / FACT_CAP_CHARS)))`(`FACT_CAP_CHARS = 300`, `FACT_CAP_MAX = 5`, `chars`는 서명·이미지 마크다운 링크·공백 제외 새 본문 글자 수)를 도입했다. `render_new` 메일 머리말에 `(사실 최대 N)`을 함께 보이고, 코드는 메일별 상한 초과 `fact` 사건을 미반영 대조에서 제외(`fact_capped_events`)하고 초과 `fact` 항목 생성을 오류 대신 무시(`fact_cap_ignored`)로 세어 `StepResult`·CLI·`--trace`에 따로 남긴다.

### thread:123 성능 평가 (조정 5차, 5회, 기본 config·생각 끔)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `thread:123` (등재 16통, `--reset --config-dir ...\config --trace <data-issue\reports\trace5-N.jsonl>`). `thread:227`·`thread:505` 미실행, `gold/` 미열람.

| 회차 | 묶음 | 호출 | 적용 / 버림 / 무시(중복·사실상한) | 사건 수(request/decision/fact/done, 상한제외·인용제외) | 미반영(전→후) | 자동 완료 | 방향 보정 | 이슈 수·상태 | 항목 수(decision/action/open_point/fact) | 열린 항목 | `state` | 출력 토큰 | 시간 |
|---|---:|---:|---|---|---|---:|---:|---|---|---:|---|---:|---:|
| 1회 | 2 | 4 | 36 / 9 / 6 (0·1) | 31 (4/6/19/2, 상한 5·인용 1) | 18 → 0 | 2 | 5 | 1 (`resolved`: 1) | 31 (5/6/1/19) | 0 | `resolved` | 17,370 | 79.00s |
| 2회 | 2 | 4 | 25 / 3 / 7 (0·5) | 28 (3/5/18/2, 상한 8·인용 1) | 19 → 1 | 2 | 2 | 1 (`resolved`: 1) | 25 (4/3/0/18) | 0 | `resolved` | 12,447 | 85.47s |
| 3회 | 2 | 4 | 20 / 8 / 4 (1·3) | 30 (7/6/15/2, 상한 4·인용 0) | 10 → 8 | 2 | 1 | 2 (`resolved`: 2) | 21 (5/2/4/10) | 0 | `resolved` | 8,185 | 50.94s |
| 4회 | 2 | 5 | 17 / 7 / 5 (0·4) | 32 (5/5/20/2, 상한 2·인용 1) | 23 → 7 | 0 | 2 | 4 (`resolved`: 2, `open`: 2) | 25 (3/4/2/16) | 1 | `open` | 9,602 | 58.83s |
| 5회 | 2 | 4 | 5 / 14 / 1 (0·0) | 30 (4/6/18/2, 상한 14·인용 3) | 28 → 14 | 0 | 0 | 1 (`resolved`: 1) | 15 (3/1/0/11) | 0 | `resolved` | 10,411 | 66.44s |

- 추적 파일: `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace5-{1,2,3,4,5}.jsonl` (저장소 밖).
- 규칙 작동 요약: 5회 합계 자동 완료 6건(1~3회 각 2건), 방향 보정 10건, 사실 상한 항목 무시 13건·사건 상한 제외 33건. 열린 항목 합계가 조정 4차 9개 → 1개(1·2·3·5회 모두 0개)로 줄었고, 닫힌 이슈 열린 항목은 최종 전 회차 0건이었다.

## 조정 6차 (2026-12-07): 이슈 닫기 순서 보정과 확인용 스레드(227·505) 평가

조정 5차의 낮은 회차 원인이었던 "한 변경 목록 안에서 이슈를 먼저 닫은 뒤 같은 이슈에 `add_item`·`set_item_status`를 두어 줄줄이 버려지는 문제"를 일반 규칙으로 고쳤다. 프롬프트와 사실 상한(300자당 1, 최대 5)은 바꾸지 않았다.
- **이슈 닫기 순서 보정(`reorder_issue_closes`, `simulate`)**: 한 변경 목록(첫 응답·되돌림 결합 목록, 도구 경로 포함)을 시험 적용하기 전에, 이슈 상태를 닫힌 상태(`resolved`·`cancelled`·`deferred`)로 바꾸는 `set_issue_status`는 같은 목록에서 그 이슈(정식 번호 또는 임시 번호)를 대상으로 하는 다른 변경(`add_item`·`set_item_status`·`set_judgment`·`link_issues` 등)이 모두 적용된 뒤로 안정 이동한다. 그 뒤에 같은 이슈를 다시 `open`으로 바꾸는 변경이 있으면 모델 의도를 해치지 않도록 옮기지 않는다. 오류·보정 위치(`changes[i]`)는 모델이 낸 원래 번호를 유지하며, 옮긴 수(`close_reordered`)를 `Simulation`·`StepResult`·CLI(`닫기 순서 보정 n`)·`ai_run`·`--trace`에 남긴다.

### thread:123 (3회) 및 확인용 thread:227 (3회)·thread:505 (3회) 평가 (조정 6차, 기본 config·생각 끔)

대상: `v1.3.3-bl1206` 사본 `data-issue`, `--reset --config-dir ...\config`. `thread:123` 3회 확인 뒤 코드·프롬프트를 전혀 고치지 않고 확인용 `thread:227`(3회)·`thread:505`(3회)를 순서대로 실행했다. `gold/` 미열람.

| 스레드·회차 | 묶음 | 호출 | 적용 / 버림 / 무시(중복·사실상한) | 닫기 순서 보정 | 사건 수(request/decision/fact/done, 상한제외·인용제외) | 미반영(전→후) | 자동 완료 | 방향 보정 | 이슈 수·상태 | 항목 수(decision/action/open_point/fact) | 열린 항목 | `state` | 출력 토큰 | 시간 |
|---|---:|---:|---|---:|---|---|---:|---:|---|---|---:|---|---:|---:|
| `123` 1회 | 2 | 4 | 22 / 3 / 8 (5·2) | 1 | 24 (4/4/14/2, 상한 2·인용 0) | 6 → 0 | 2 | 2 | 1 (`resolved`: 1) | 22 (3/6/1/12) | 0 | `resolved` | 8,172 | 49.42s |
| `123` 2회 | 2 | 4 | 24 / 3 / 4 (2·0) | 1 | 24 (3/5/14/2, 상한 4·인용 3) | 11 → 2 | 2 | 1 | 1 (`resolved`: 1) | 20 (5/2/1/12) | 0 | `resolved` | 8,491 | 58.20s |
| `123` 3회 | 2 | 5 | 14 / 0 / 4 (0·4) | 1 | 28 (6/6/13/3, 상한 5·인용 0) | 4 → 0 | 0 | 2 | 3 (`resolved`: 2, `open`: 1) | 25 (4/6/2/13) | 3 | `open` | 8,156 | 49.70s |
| `227` 1회 | 2 | 6 | 9 / 11 / 19 (11·5) | 1 | 24 (3/5/15/1, 상한 4·인용 7) | 6 → 4 | 1 | 1 | 7 (`resolved`: 5, `open`: 2) | 20 (4/1/4/11) | 4 | `open` | 12,336 | 79.14s |
| `227` 2회 | 2 | 5 | 6 / 9 / 19 (9·6) | 5 | 25 (4/7/13/1, 상한 3·인용 1) | 12 → 8 | 1 | 1 | 2 (`resolved`: 2) | 16 (6/1/1/8) | 1 | `resolved` | 7,768 | 52.23s |
| `227` 3회 | 2 | 4 | 32 / 2 / 5 (0·2) | 1 | 31 (3/5/21/2, 상한 25·인용 1) | 16 → 1 | 1 | 2 | 1 (`resolved`: 1) | 28 (4/2/2/20) | 1 | `resolved` | 10,221 | 73.09s |
| `505` 1회 | 2 | 4 | 10 / 0 / 6 (0·6) | 0 | 15 (3/2/10/0, 상한 9·인용 0) | 11 → 0 | 0 | 3 | 1 (`open`: 1) | 17 (3/3/4/7) | 6 | `open` | 6,443 | 38.39s |
| `505` 2회 | 2 | 4 | 6 / 1 / 5 (0·4) | 0 | 15 (2/2/11/0, 상한 4·인용 0) | 4 → 4 | 0 | 2 | 1 (`open`: 1) | 13 (2/3/0/8) | 3 | `open` | 4,729 | 28.44s |
| `505` 3회 | 2 | 3 | 10 / 0 / 0 (0·0) | 0 | 17 (5/2/9/1, 상한 0·인용 0) | 2 → 0 | 0 | 1 | 1 (`open`: 1) | 16 (3/5/0/8) | 3 | `open` | 4,130 | 26.45s |

- 추적 파일(저장소 밖):
  - `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace6-{1,2,3}.jsonl`
  - `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace6-227-{1,2,3}.jsonl`
  - `C:\Users\jinsu\mailmgr-eval\v1.3.3-bl1206\data-issue\reports\trace6-505-{1,2,3}.jsonl`
- 관찰(코드 미수정 기록):
  - `thread:123` 3회 모두 닫기 순서 보정이 1건씩 작동해 조정 5차의 `닫힌 이슈에는 항목을 추가할 수 없다` 버림(22건)이 0건으로 해소되었다(미반영 `0·2·0`).
  - 확인용 `thread:227` 1·2회 묶음 1에서는 모델이 `add_issue(status="resolved")`로 닫힌 이슈를 바로 만든 뒤 같은 목록·되돌림에서 `add_item`을 시도해 닫힌 이슈 추가 거절(2건·6건)과 임시 번호 정식 번호 중복(1회 5건)이 발생했다(설계 범위상 `set_issue_status`만 이동 대상이므로 수정하지 않고 기록만 남김).
  - 확인용 `thread:505`는 3회 모두 `state=open`, 버림 `0·1·0`건으로 안정 통과했다.
