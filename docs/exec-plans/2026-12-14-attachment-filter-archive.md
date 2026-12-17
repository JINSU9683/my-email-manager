---
type: Execution Plan
title: 첨부 확장자 거르기와 압축 파일 열기 구현
description: 확장자 거르기 설정·처리·색인 소급과 zip·tar 계열·7z 압축 열기(안 파일 5개 선택, 보수적 상한)를 서버·화면·문서까지 구현하는 작업 순서
status: completed
last_updated: 2026-12-17
---

# 첨부 확장자 거르기와 압축 파일 열기 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 고른 확장자의 첨부를 처리·검색에서 빼고, zip·tar 계열·7z 첨부의 안 파일(최대 5개)을 첨부처럼 처리해 검색·질문·메일 화면에 압축의 일부로 보인다.

**Architecture:** 거르기 규칙은 공용 핵심 `core/file_skip.py` 하나에 두고 app 계층이 설정에서 읽어 각 작업에 넘긴다. 압축 열기는 attachments 모듈의 순수 어댑터(`adapters/archive.py`)가 메모리에서 상한을 지키며 목록·바이트를 내고, 추출 작업이 `archive`·`archive_member` 표와 원본 보관소에 저장한다. 다른 모듈은 attachments가 만드는 뷰 `content_archive_member`를 SQL로 읽는다(기능 모듈끼리 import 금지).

**Tech Stack:** Python 3.12, SQLite, 표준 `zipfile`·`tarfile`·`gzip`·`bz2`·`lzma`, 새 의존성 `py7zr`, React(web/), pytest·Playwright.

**Spec:** [첨부 확장자 거르기와 압축 파일 열기](../design-docs/attachment-filter-archive-design.md) — 수치·문구·결정은 모두 여기 있다. 계획과 설계가 어긋나면 설계를 따르고 조정자에게 알린다.

## Global Constraints

- 작업 폴더: `C:\Users\jinsu\orca\workspaces\24. my_email_manager\attach-filter-zip`(브랜치 `attach-filter-zip`). 공유 폴더(`projects\24. my_email_manager`)에서 커밋하지 않는다. push·master 병합은 하지 않는다.
- 사용자·조정자에게 쓰는 글은 한국어.
- 자동 시험은 가짜 모델만 쓴다. 외부 LLM·nvidia를 부르지 않는다. 압축 시험 파일은 시험 코드가 만든다(실제 메일·첨부를 시험 자료로 복사하지 않는다).
- 평가 문항(`qa_v4_*`, `ingest_gold_*`)을 보고 규칙·문구를 맞추지 않는다. holdout 파일은 열지 않는다.
- 샘플 PST가 필요하면 사본만 쓰고, 연결(junction)은 `cmd /c rmdir`로만 지운다.
- **해석 입력 지문**(`interpretation/service.py`의 메일 지문, `thread_cards.py`의 카드 지문) 계산 코드는 바꾸지 않는다. 지문은 압축 밖 파일 목록과 그 결과로만 계산하고, 거르기 설정·압축 안 파일 결과는 지문에 넣지 않는다(설계 2절).
- 전체 첨부 다시 뽑기(`EXTRACTOR_VERSION` 올림)를 하지 않는다. 기존 압축만 `ARCHIVE_OPENER_VERSION`으로 다시 연다.
- 안전 상한(설계 표 그대로): 압축 파일 자체 30MB, 안의 압축 열지 않음, 안 파일 200개, 안 파일 하나 풀린 20MB, 압축 하나 푼 합 100MB, 압축률 50배 초과이면서 풀린 1MB 이상, 여는 시간 30초. 압축 하나에서 내용 처리하는 안 파일 5개.
- 화면 문구(정확히): `색인에서 뺀 형식`, `암호 걸림`, `너무 큼`, `열지 못함`, `압축 안 처리 수 넘음`.
- 코드를 고친 뒤 `graphify update .`을 돌린다.
- 매 작업 끝: `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports`와 그 작업의 시험. 병합 전 전체 단계는 Task 10.

## Review Focus

1. **OOXML을 압축으로 오인**: docx·xlsx·pptx(모두 `PK`)는 절대 압축으로 열지 않는다. 손상된 docx(`[Content_Types].xml` 없음)도 확장자가 Office면 지금처럼 `drm_suspect`로 간다 → Task 5 시험 `test_ooxml_and_broken_office_are_not_archives`.
2. **같은 해시, 이름이 둘**: 한 메일엔 `a.xlsx`, 다른 메일엔 `a.bin`으로 붙은 같은 파일은 `xlsx`를 빼도 처리된다 → Task 1 시험 `test_hash_skipped_only_when_every_name_skipped`.
3. **작업 도중 설정 변경**: 실행 중 설정을 바꿔도 그 실행은 시작 때 값으로 끝나고, 다음 실행이 새 값을 쓴다 → Task 2 시험 `test_skip_setting_read_once_per_run`.
4. **메일이 제외되면 안 파일도 사라짐**: 압축을 가진 메일이 제외·삭제되면 안 파일 조각·이름 색인 행이 다음 색인에서 빠진다 → Task 7 시험 `test_members_follow_owner_mail_state`.
5. **같은 경로가 두 번 든 압축·이름 디코딩 실패**: 경로가 같은 항목 둘은 `ordinal`로 구분해 둘 다 보이고, cp949·cp437 모두 실패한 이름도 깨진 글자 그대로 보이며 작업이 멈추지 않는다 → Task 5 시험 `test_duplicate_paths_and_undecodable_names`.

---

### Task 1: 거르기 규칙과 설정

**Files:**
- Create: `src/mailmgr/core/file_skip.py`
- Modify: `src/mailmgr/core/config/models.py:47-50`(`Attachments`), `src/mailmgr/app/config_export.py:23-24`
- Modify: `src/mailmgr/app/build/api.py`(`/settings/office` 옆에 새 경로)
- Test: `tests/core/test_file_skip.py`, `tests/test_attachment_settings_api.py`

**Interfaces:**
- Produces:
  - `Attachments.skip_extensions: list[str] = []` — 검증 `^[a-z0-9]{1,10}$`, 저장 전 소문자·점 제거·중복 제거·정렬.
  - `core/file_skip.py`:
    - `SKIP_SETTING = "attachments.skip_extensions"`
    - `@dataclass(frozen=True) class SkipRule: extensions: frozenset[str]`
    - `SkipRule.name_skipped(self, filename: str | None) -> bool` — 이름 없으면 `False`. 확장자는 마지막 `.` 뒤(소문자). `a.tar.gz`는 `gz`와 `tar.gz` 둘 다 검사한다.
    - `SkipRule.hash_skipped(self, conn: sqlite3.Connection, blob_hash: str) -> bool` — 대상 메일 첨부 이름(`content_attachment`)과 안 파일 경로 이름(`content_archive_member`, 없으면 무시) **모두**가 `name_skipped`일 때만 `True`. 이름이 하나도 없으면 `False`.
    - `SkipRule.skipped_hashes(self, conn) -> frozenset[str]` — 실행 시작 때 한 번 계산하는 집합(작업들은 이것만 쓴다).
    - `skip_rule(config: ConfigStore) -> SkipRule` — app 계층에서 부른다.
  - API: `GET /api/settings/attachments` → `{"skip_extensions": [...], "counts": {"pdf": 12, ...}}`(대상 메일 첨부 + 안 파일 경로, 확장자 없는 것은 `""`), `PUT /api/settings/attachments` `{"skip_extensions": [...]}` → 저장 뒤 같은 모양 + `{"newly_skipped": n, "reopened": n}`.

- [x] **Step 1: 실패하는 시험** — `test_name_skipped_cases`(`"A.XLSX"`→`xlsx` 뺌, `"자료.tar.gz"`는 `{"gz"}`·`{"tar.gz"}` 어느 쪽이든 뺌, `None`·`"README"`는 안 뺌), `test_hash_skipped_only_when_every_name_skipped`(같은 해시 `a.xlsx`·`a.bin`, `{"xlsx"}` → `False`; `{"xlsx","bin"}` → `True`), `test_invalid_extension_rejected`(`".x"`는 정규화로 `x`, `"a b"`·11자는 422), API 왕복과 `counts`.
- [x] **Step 2: 실패 확인** — `uv run pytest tests/core/test_file_skip.py tests/test_attachment_settings_api.py -v` → FAIL(모듈 없음).
- [x] **Step 3: 구현** — 위 Interfaces 그대로. `content_archive_member` 뷰가 아직 없으면(Task 6 전) `sqlite_master` 확인 후 건너뛴다. 설정 내보내기에 키를 더한다.
- [x] **Step 4: 통과 확인** — 같은 명령 PASS.
- [x] **Step 5: 커밋** — `feat: 첨부 확장자 거르기 설정과 규칙을 더한다`

### Task 2: 추출·Office 단계에서 거르기와 다시 열기

**Files:**
- Modify: `src/mailmgr/features/attachments/service.py`(`Extractor`, `extraction_pending`, `ExtractJob`), `src/mailmgr/features/attachments/office.py`(대상·대기 수)
- Modify: `src/mailmgr/app/assembly.py:267-290`(`office.last_enabled` 옆에 `attachments.skip_last`)
- Modify: `src/mailmgr/app/build/api.py`(Office 대기 수가 뺀 파일을 세지 않게)
- Test: `tests/features/attachments/test_skip_extract.py`

**Interfaces:**
- Consumes: `SkipRule`, `skip_rule(config)`(Task 1).
- Produces: `Extractor(..., skip: SkipRule = SkipRule(frozenset()))`, `extraction_pending(skip: SkipRule | None = None)`, `ExtractJob(..., skip=...)`, `OfficeJob(..., skip=...)`. 뺀 해시는 `attachment_text`·`image` 행을 만들지 않고 대기 수에서 빠진다.
- Produces: `handlers()`가 직전 값과 비교해 **줄어든**(다시 허용된) 확장자가 있으면 `DELETE FROM job_mail_done WHERE stage IN ('attachments.extract','attachments.office')`.

- [x] **Step 1: 실패하는 시험** — `test_skipped_extension_not_extracted`(xlsx·pdf 첨부 메일, `{"xlsx"}` → pdf만 `attachment_text`, `extraction_pending` 0), `test_reenabled_extension_extracted_next_run`, `test_office_pending_excludes_skipped`(`doc` 뺌 → Office 대기 0), `test_skip_setting_read_once_per_run`(배치 사이 설정 변경이 그 실행에 안 먹음), `test_existing_text_kept_when_skipped`(이미 뽑은 행은 지우지 않음).
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/attachments/test_skip_extract.py -v` → FAIL.
- [x] **Step 3: 구현** — `prepare_mail`·`process_mail`이 `ref.blob_hash in skipped`면 넘긴다. `extraction_pending` SQL은 뺀 해시 집합을 임시 표(`temp.skip_hash`)로 넣어 `NOT IN`한다(SQL 길이 제한 회피).
- [x] **Step 4: 통과 확인** — 같은 명령과 `uv run pytest tests/features/attachments -q` PASS.
- [x] **Step 5: 커밋** — `feat: 뺀 확장자의 첨부는 글자 뽑기·Office 읽기를 건너뛴다`

### Task 3: 해석 단계에서 거르기(지문 불변)

**Files:**
- Modify: `src/mailmgr/features/interpretation/service.py`(`pending`, `mail_files` 사용처, 메일 대기 판정), `src/mailmgr/features/interpretation/thread_cards.py`(카드 입력의 파일 설명), `src/mailmgr/features/interpretation/recent.py`(남은 양 계산)
- Modify: `src/mailmgr/app/assembly.py`(해석 작업에 `skip` 전달)
- Test: `tests/features/interpretation/test_skip_interpretation.py`

**Interfaces:**
- Consumes: `SkipRule.skipped_hashes`.
- Produces: 해석 작업 생성자에 `skip: SkipRule` 인자. 뺀 해시는 `pending()`에 나오지 않고, 메일·카드는 그 파일을 "해석할 것 없음"으로 보고 기다리지 않는다.

- [x] **Step 1: 실패하는 시험** — `test_skipped_file_not_interpreted`(가짜 모델 호출 목록에 그 해시 없음), `test_mail_not_waiting_on_skipped_file`(이미지 첨부 하나뿐인 메일, `png` 뺌 → 메일 해석이 같은 실행에서 끝남), `test_skipped_file_left_out_of_input_text`(가짜 모델이 받은 메일 해석 입력에 뺀 파일 설명이 없음), `test_fingerprint_unchanged_by_skip`(해석 끝난 메일·카드의 지문 기록 → 확장자 뺌 → 다시 계산한 지문이 같고 다시 해석 대상이 아님), `test_reenable_reinterprets_only_affected_mails`(뺀 상태로 해석한 메일 A(그 형식 있음)·B(없음) → 다시 켬 → 파일 해석 뒤 A만 다시 해석).
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/interpretation/test_skip_interpretation.py -v` → FAIL.
- [x] **Step 3: 구현** — 지문 계산 함수에는 손대지 않는다. **지문은 거르기 전 (압축 밖) 파일 목록과 결과로, 입력 글은 거른 뒤 목록으로** 만든다. 빼도 결과 행을 지우지 않으므로 빼기만으로는 지문이 그대로다.
- [x] **Step 4: 통과 확인** — 같은 명령과 `uv run pytest tests/features/interpretation -q` PASS.
- [x] **Step 5: 커밋** — `feat: 뺀 확장자의 첨부는 해석하지 않고 메일 해석이 기다리지 않게 한다`

### Task 4: 검색 색인 소급과 질문·화면 표시

**Files:**
- Modify: `src/mailmgr/features/search/service.py`(`_files`, `_file_raw_input`, 첨부 조각 대상·정리, 메일 조각 `attachments` 칸)
- Modify: `src/mailmgr/app/qa_read.py`, `src/mailmgr/features/attachments/qa_read.py`(`extracted_text`), `src/mailmgr/features/qa/shell_tree.py`
- Modify: `src/mailmgr/app/viewer_api.py:393-`(`/attachments/{aid}/text`), `src/mailmgr/features/ingestion/okf.py`(첨부 텍스트 문서)
- Test: `tests/features/search/test_skip_index.py`, `tests/features/qa/test_skip_read.py`, `tests/test_viewer_skip.py`

**Interfaces:**
- Consumes: `SkipRule`.
- Produces: 색인 작업 `skip` 인자. `extracted_text(conn, digest, skip: SkipRule) -> str`이 뺀 해시면 `"색인에서 뺀 형식"`. 화면 글자 API는 이미 뽑은 글자가 있으면 그대로, 없으면 `{"skipped": true}`와 문구.

- [x] **Step 1: 실패하는 시험** — `test_skipped_chunks_removed_next_index`(xlsx 조각 색인 → 뺌 → 다음 색인 뒤 `index_chunk`에 없음, `filename_index`엔 이름 있음, 메일 조각 `attachments` 칸에 그 글자 없음), `test_reenabled_reindexed`, `test_qa_read_shows_skip_marker`(가상 셸·첨부 읽기 도구 결과가 정확히 `색인에서 뺀 형식` 포함, 본문 글자 없음), `test_viewer_text_for_skipped`.
- [x] **Step 2: 실패 확인** — 세 시험 파일 FAIL.
- [x] **Step 3: 구현** — 첨부 조각 대상 계산에서 뺀 해시를 빼면 기존 "대상과 맞추기"가 지운다. 이름 색인(`_filename_targets`)은 건드리지 않는다. OKF 첨부 텍스트 문서는 내용 대신 문구 한 줄.
- [x] **Step 4: 통과 확인** — 세 파일과 `uv run pytest tests/features/search tests/features/qa -q` PASS.
- [x] **Step 5: 커밋** — `feat: 뺀 확장자의 첨부 내용을 검색·질문에서 빼고 이름 검색은 남긴다`

### Task 5: 압축 열기 어댑터(순수, 메모리)

**Files:**
- Create: `src/mailmgr/features/attachments/adapters/archive.py`, `src/mailmgr/features/attachments/domain/archive_rules.py`
- Modify: `src/mailmgr/features/attachments/adapters/sniff.py`(압축 종류 판별), `pyproject.toml`·`uv.lock`(`py7zr`)
- Test: `tests/features/attachments/test_archive_open.py`, `tests/features/attachments/archive_fixtures.py`(시험 압축 생성기)

**Interfaces:**
- Produces (`domain/archive_rules.py`, 외부 입출력 없음):
  - `@dataclass(frozen=True) class ArchiveLimits: archive_bytes=30*2**20; members=200; member_bytes=20*2**20; total_bytes=100*2**20; ratio=50; ratio_min_bytes=2**20; seconds=30.0; selected=5`
  - `PRIORITY: tuple[frozenset[str], ...]` = (`{eml,msg}`, `{pptx,ppt,pptm,docx,doc,docm,xlsx,xls,xlsm,pdf,txt,md,csv}`, `{html,htm}`, `{png,jpg,jpeg,gif,bmp,tif,tiff,webp}`)
  - `IGNORED_NAMES`: `__MACOSX/` 접두, `.DS_Store`, `Thumbs.db`
  - `select_members(members: Sequence[MemberInfo], skip: Callable[[str], bool], limit: int = 5) -> set[int]` — 상태 `ok`이고 우선순위 목록에 든 것만, 순위 → 압축 안 순서로 `ordinal` 5개. 우선순위 밖·뺀 확장자·열지 못한 것은 세지 않는다.
  - `clean_path(raw: str) -> str` — `\`→`/`, 앞 `/`·드라이브·`..` 조각 제거.
- Produces (`adapters/archive.py`):
  - `ARCHIVE_KINDS = frozenset({"zip","tar","gz","bz2","xz","7z"})`, `ARCHIVE_OPENER_VERSION = 1`
  - `@dataclass class MemberInfo: ordinal: int; path: str; size: int | None; status: Literal["ok","encrypted","too_large","failed","nested"]; data: bytes | None`
  - `@dataclass class Listing: kind: str; status: Literal["ok","encrypted","partial","too_large","failed"]; members: list[MemberInfo]`
  - `open_archive(data: bytes, kind: str, filename: str | None, limits: ArchiveLimits, *, stop: Callable[[], bool]) -> Listing` — 디스크에 쓰지 않는다. 크기는 읽으면서 센다(`read(limit+1)` 방식). 안의 압축(`sniff`가 압축 종류)은 `nested` 상태, `data=None`.
  - `sniff()`가 zip(OOXML 아님)·7z·gzip·bz2·xz·tar를 `ARCHIVE_KINDS` 이름으로 돌려준다. tar 안의 gz는 `tar`.

- [x] **Step 1: 실패하는 시험**(시험 압축은 `archive_fixtures.py`가 만든다)
  - `test_zip_listing_names_and_status`: 문서 3·안의 zip·cp949 한글 이름(비트 11 없음)·암호 파일 1·`__MACOSX/x`·폴더 → 경로·상태 정확, 안의 zip은 `nested`.
  - `test_tar_gz_7z_single_gz_same_listing`: 같은 내용의 tar.gz·7z·단일 gz.
  - `test_7z_encrypted_names_visible_and_hidden`: 이름 보이는 암호 7z → 각 `encrypted`; 이름까지 암호 → `Listing.status=="encrypted"`, 안 파일 0.
  - `test_limits`: 31MB 압축 → `too_large`; 21MB 안 파일 → 그 파일 `too_large`; 합 101MB → `partial`; 압축률 60배·2MB → `too_large`; 300개 → 200개 + `partial`; `stop`이 30초 흉내(가짜 시계) → `partial`.
  - `test_ooxml_and_broken_office_are_not_archives`, `test_duplicate_paths_and_undecodable_names`.
  - `test_select_members_priority`: 이미지 3·html 2·docx·pptx·xlsx·pdf·msg 순서 → 고른 것 = msg + 문서 4.
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/attachments/test_archive_open.py -v` → FAIL.
- [x] **Step 3: 구현** — `uv add py7zr`. 7z는 메모리로 읽되 상한을 세는 방식(`py7zr`의 쓰기 팩토리 등)을 쓴다. 의존성·라이선스를 `docs/design-docs/tech-stack-design.md`에 적는다. lint-imports의 도메인 순수성 계약에 `archive_rules.py`가 걸리지 않게 한다.
- [x] **Step 4: 통과 확인** — 같은 명령 PASS, `uv run lint-imports` PASS.
- [x] **Step 5: 커밋** — `feat: zip·tar 계열·7z를 메모리에서 상한을 지키며 여는 어댑터를 더한다`

### Task 6: 압축 표·저장·안 파일 선택과 기존 데이터

**Files:**
- Modify: `src/mailmgr/features/attachments/schema.py`(마이그레이션 v5), `src/mailmgr/features/attachments/service.py`(`Extractor._document`에서 압축 처리)
- Modify: `src/mailmgr/app/reset.py:63-65`(새 표 비우기)
- Test: `tests/features/attachments/test_archive_store.py`

**Interfaces:**
- Consumes: `open_archive`, `select_members`, `SkipRule`.
- Produces:
  - 표 `archive(blob_hash PK, kind, status, member_count, opener_version, created_at)`, `archive_member(archive_hash, ordinal, path, member_hash NULL, size, status CHECK IN ('ok','encrypted','too_large','failed','nested','not_selected'), PRIMARY KEY(archive_hash, ordinal))`, 색인 `archive_member(member_hash)`.
  - 뷰 `content_archive_member(mail_id, attachment_id, archive_hash, ordinal, path, display_path, member_hash, size, status)` — `content_attachment`의 압축 첨부와 이은 것. `display_path = 첨부이름 || '/' || path`.
  - 압축 첨부의 `attachment_text`: `status='done'`, `extractor=kind`, `text_md` = 안 파일 목록(경로·크기·상태 문구) 표.
  - `ok`(선택된 5개)와 `not_selected`(선택 밖) 안 파일은 `member_hash`가 있고 바이트를 `BlobStore`에 저장한다(`not_selected`는 내려받기용). 처리 단계(글자·이미지·Office·해석·조각)는 `status='ok'`만 받는다.
  - `ARCHIVE_OPENER_VERSION`이 오르면 `archive.opener_version`이 낮은 것과, `attachment_text.status='unsupported'`이고 `sniff`가 압축 종류인 해시를 다시 연다.
  - 설정이 바뀌어 `attachments.skip_last`가 달라지면 각 `archive`의 선택을 다시 계산한다(바이트 다시 읽지 않음).

- [x] **Step 1: 실패하는 시험** — `test_archive_rows_and_member_blobs`, `test_member_listing_text`, `test_existing_unsupported_zip_reopened_once`(마이그레이션 뒤 한 번만, 다른 첨부는 다시 안 뽑음: `extractor_version` 변화 없음), `test_selection_recomputed_on_skip_change`, `test_reset_clears_archive_tables`, `test_zip_extension_skipped_not_opened`.
- [x] **Step 2: 실패 확인** — FAIL.
- [x] **Step 3: 구현** — 압축 열기는 쓰기 트랜잭션 밖(`prepare_mail`)에서 하고 결과만 `process_mail`에서 저장한다(기존 문서 추출과 같은 방식, 멈춤 요청 확인 포함). `status='ok'` 안 파일은 그 뒤 같은 실행에서 일반 해시 처리(문서 글자·이미지 크기·Office 대기)를 받는다. 시험 `test_not_selected_member_stored_but_not_processed`를 Step 1에 더한다.
- [x] **Step 4: 통과 확인** — 같은 파일과 `uv run pytest tests/features/attachments tests/test_build.py -q` PASS.
- [x] **Step 5: 커밋** — `feat: 압축 첨부를 열어 안 파일 5개를 고르고 저장한다`

### Task 7: 안 파일의 해석·검색·이름 색인

**Files:**
- Modify: `src/mailmgr/features/interpretation/service.py`(`mail_files`, `eligible_hashes`, `pending`), `src/mailmgr/features/interpretation/thread_cards.py`
- Modify: `src/mailmgr/features/search/service.py`(`_files`, `_file_names`, `_filename_targets`, 조각 머리)
- Test: `tests/features/interpretation/test_archive_members.py`, `tests/features/search/test_archive_index.py`

**Interfaces:**
- Consumes: 뷰 `content_archive_member`.
- Produces: 메일의 파일 목록에 `status='ok'`이고 `member_hash`가 있는 안 파일이 `display_path` 이름으로 들어간다. 조각 머리 `첨부: 자료.zip / 견적서.xlsx`. 이름 색인에는 모든 안 파일의 경로 마지막 부분(상태 무관, `nested` 포함).

- [x] **Step 1: 실패하는 시험** — `test_member_interpreted_before_mail`(스레드 차례 파일 → 카드 → 메일), `test_mail_not_waiting_on_unopened_members`(`encrypted`·`too_large`·`not_selected`), `test_member_fingerprint_untouched`(압축 열기 전 해석 끝난 메일 지문 불변), `test_member_text_found_by_search`, `test_member_name_in_filename_index`, `test_members_follow_owner_mail_state`.
- [x] **Step 2: 실패 확인** — FAIL.
- [x] **Step 3: 구현** — 안 파일은 `FileRef` 종류 `attachment`(이미지면 `image`)로, 이름만 `display_path`. 이름 → 메일 찾기는 `content_archive_member`로 넓힌다.
- [x] **Step 4: 통과 확인** — 두 파일과 `uv run pytest tests/features/interpretation tests/features/search -q` PASS.
- [x] **Step 5: 커밋** — `feat: 압축 안 파일을 해석·검색·이름 색인에 넣는다`

### Task 8: 메일 화면 API·질문 읽기·메일 Markdown

**Files:**
- Modify: `src/mailmgr/app/viewer_api.py`(새 경로 3개), `src/mailmgr/app/qa_read.py`(`attachments_named`·`attachment_hashes` 사용처), `src/mailmgr/features/qa/shell_tree.py`, `src/mailmgr/features/ingestion/okf.py`
- Modify: `docs/design-docs/agent-qa-tools.md`(도구 설명이 바뀌면 다시 뽑기)
- Test: `tests/test_viewer_archive.py`, `tests/features/qa/test_archive_read.py`

**Interfaces:**
- Produces:
  - `GET /api/mails/{mid}/attachments/{aid}/members` → `[{"ordinal", "path", "size", "status", "has_text"}]`
  - `GET /api/mails/{mid}/attachments/{aid}/members/{ordinal}` → 내려받기(이름 = 경로 마지막 부분). `encrypted`·`too_large`·`failed`·`nested`는 404.
  - `GET /api/mails/{mid}/attachments/{aid}/members/{ordinal}/text` → 글자 또는 상태 문구.
  - 질문 도구·가상 셸: 안 파일을 `자료.zip/견적서.xlsx`로 나열·읽기. 상태 문구는 Global Constraints의 정확한 글.

- [x] **Step 1: 실패하는 시험** — 세 경로 왕복(정상·암호 404·선택 밖은 내려받기 되고 글자 대신 `압축 안 처리 수 넘음`), 가상 셸 `ls`·`cat`에 `자료.zip/…`, 첨부 이름 찾기가 안 파일 이름으로 메일을 찾음, 암호 안 파일 읽기 결과 `암호 걸림`.
- [x] **Step 2: 실패 확인** — FAIL.
- [x] **Step 3: 구현** — 메일 Markdown의 압축 첨부 문서는 안 파일 목록, 선택된 안 파일은 첨부 텍스트 문서처럼 따로 쓴다(경로 규칙은 [메일 Markdown](../design-docs/mail-markdown-design.md)에 한 줄 더한다).
- [x] **Step 4: 통과 확인** — 두 파일과 `uv run pytest tests/features/qa tests/test_viewer*.py -q` PASS.
- [x] **Step 5: 커밋** — `feat: 메일 화면 API와 질문 도구가 압축 안 파일을 보인다`

### Task 9: 화면(거르기 설정·압축 목록)

**Files:**
- Modify: `web/src/build.tsx`(`OfficeSettings` 옆 새 `AttachmentFilterSettings`, 마법사 1단계와 설정 → 일반 두 곳), `web/src/viewer.tsx`(첨부 목록 아래 압축 안 파일 목록)
- Test: `tests/test_attachment_filter_browser.py`

**Interfaces:**
- Consumes: Task 1 API, Task 8 API.
- Produces: 체크 묶음(설계 4절 목록 그대로) + 직접 입력 + 확장자별 수 + 저장 뒤 `다음 가져오기·색인 때 적용` 문구와 `newly_skipped`·`reopened` 수. 압축 첨부는 접힌 목록, 안 파일마다 상태 문구·[글자]·[받기].

- [x] **Step 1: 실패하는 브라우저 시험** — 설정 저장·다시 읽기, 마법사 1단계에 보임, 압축 펼치기와 상태 문구·받기 링크.
- [x] **Step 2: 실패 확인** — `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 PLAYWRIGHT_BROWSERS_PATH=0 uv run pytest -n 0 -m "slow or not slow" tests/test_attachment_filter_browser.py` → FAIL.
- [x] **Step 3: 구현** — 기존 `useRemote`·`request` 패턴과 `OfficeSettings` 모양을 따른다.
- [x] **Step 4: 통과 확인** — 같은 명령 PASS, `cd web && npm run lint && npm run typecheck` PASS.
- [x] **Step 5: 커밋** — `feat: 첨부 거르기 설정과 압축 안 파일 목록 화면을 더한다`

### Task 10: 문서 동기화와 병합 전 검증·측정

**Files:**
- Modify: `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, `docs/exec-plans/index.md`, 이 계획(`status`·결과), 설계 문서 `status: accepted`

- [x] **Step 1: 문서** — 코드 확인 → ARCHITECTURE(첨부 처리 흐름에 거르기·압축) → overview 순서로 맞춘다. CHANGELOG 한 항목.
- [x] **Step 2: 전체 시험 단계** — `uv run pytest`; `uv run pytest -m "slow and not timing"`(샘플 PST 사본 연결); `uv run pytest -m timing -n 0`; 브라우저 전체 `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 PLAYWRIGHT_BROWSERS_PATH=0 uv run pytest -n 0 -m "slow or not slow" -k browser`. 모두 PASS(알려진 흔들림은 `-n 0` 단독 재실행으로 확인하고 보고).
- [x] **Step 3: 시간 측정** — 샘플 PST 사본으로 만든 데이터에서 거르기 없음 / `png,jpg,xlsx` 뺌 두 번 가져오기(가짜·로컬 모델 또는 해석 단계 생략) → 추출 단계 시간·처리 파일 수를 숫자로 보고. 메일 내용·이름은 보고에 넣지 않는다.
- [x] **Step 4: 회사 PC 이전 확인** — master 데이터 폴더 사본에 마이그레이션 → 전체 첨부 다시 뽑기 0건, 기존 압축만 다시 열림을 숫자로.
- [x] **Step 5: 커밋과 보고** — `docs: 첨부 거르기·압축 열기 구현 상태를 문서에 맞춘다`. 조정자에게 커밋 목록·시험 결과·측정 숫자·검증 못 한 항목을 보고한다(병합은 조정자·사용자 몫).

## 검증·측정 결과 (2026-12-14)

- **시험**:
  - 빠른 시험(`uv run pytest`): 4,611 통과 · 211 건너뜀 · 0 실패
  - 느린 시험(`uv run pytest -m "slow and not timing" -rs`): 51 통과 · 4 건너뜀 · 0 실패
  - 시간 시험(`uv run pytest -m timing -n 0 -rs`): 74 통과 · 9 건너뜀 · 0 실패
  - 브라우저 전체(`MAILMGR_TEST_BROWSER=1 PLAYWRIGHT_BROWSERS_PATH=0 uv run pytest -n 0 -m "slow or not slow" -k browser -rs`): 161 통과 · 1 건너뜀 · 0 실패
- **시간 측정(v1.4.0 사본 PST, 메일 1,521통, 고유 첨부 235개·본문 이미지 271개, LLM 연결 없는 빈 설정)**:
  - 거르기 없음: `attachments.extract` 4.739초, 문서 처리 235건(`done` 225·`needs_office` 3·`no_text_layer` 6·`unsupported` 1), 이미지 278건, Office 대기 3건, 압축 13건(`ok` 8·`encrypted` 3·`partial` 1·`failed` 1), 안 파일 22건(`ok` 16·`encrypted` 3·`failed` 2·`nested` 1)
  - `png,jpg,xlsx` 뺌: `attachments.extract` 4.089초(−13.7%), 뺀 해시 61건, 문서 처리 181건(`done` 173·`needs_office` 1·`no_text_layer` 6·`unsupported` 1), 이미지 271건(본문 이미지 유지), Office 대기 1건, 압축 13건, 안 파일 22건(`ok` 12·`not_selected` 4·`encrypted` 3·`failed` 2·`nested` 1)
- **회사 PC 이전 확인(`v1.4.0-bl1213/data` 사본 마이그레이션, 빈 설정)**:
  - 마이그레이션 0.005초, 첫 `ExtractJob` 0.681초, 두 번째 `ExtractJob` 0.027초
  - 전체 비압축 첨부 다시 뽑기 **0건**, 기존 `unsupported` 14건 중 압축 **13건**만 1회 다시 열림(안 파일 22건: `ok` 16·`encrypted` 3·`failed` 2·`nested` 1, 새 안 파일 문서 15건·이미지 1건, 두 번째 실행 변경 0건)
