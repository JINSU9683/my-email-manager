---
type: Execution Plan
title: 인용 복원 기준과 파싱 실패 탭
description: 인용 머리글에서 보낸 사람·보낸 시각·받는 사람을 모두 읽은 경우만 복원 메일을 만들고, 미달 인용은 파싱 실패 탭에서 진단한다
status: completed
---

# 인용 복원 기준과 파싱 실패 탭

2026-11-12 사용자 요청. 요구사항 원본은 [메일 수집과 정규화](../product-specs/ingestion-spec.md)의 "스레드와 인용", 규칙은 [수집 설계](../design-docs/ingestion-design.md)의 "4. 인용 분리"다.

## 배경(조사 결과)

- `features/ingestion/domain/quotes.py`의 `parse_header`는 보낸 사람·보낸 날짜·제목만 읽는다. 받는 사람·참조는 정규식(`_FIELD`)에는 있지만 `QuoteHeader`에 담지 않는다. 그래서 복원 메일의 `recipient` 행이 하나도 없다(로컬 DB 복원 메일 5통 모두 0행).
- 복원 메일은 `Normalizer._resolve_quotes`에서 원본을 못 찾으면 머리글 상태와 상관없이 `_restored_mail`로 만든다. 머리글이 깨지면 보낸 사람·시각이 비어 목록에 "알 수 없음"·"시각 없음"으로 나오고, `_adopt_restored`(늦게 들어온 원본이 대신함)도 작동하지 않는다.
- 다시 정규화할 때 이전에 만든 복원 메일을 정리하는 경로가 없다. 기준을 바꾸면 기준 미달 복원 메일이 고아로 남는다.

## 결정

1. **머리글 해석** (`domain/quotes.py`)
   - `QuoteHeader`에 `to: tuple[Person, ...]`, `cc: tuple[Person, ...]`를 더한다(`Person`은 `(name, address)`를 담는 작은 frozen dataclass 또는 튜플).
   - 받는 사람·참조 값은 `;`로 나눈다. `;`가 없고 `<주소>` 뒤에 쉼표가 오면 그 쉼표도 구분자로 본다(`"Hong, Jinsu" <a@b>` 같은 이름 속 쉼표는 나누지 않는다). 항목마다 `parse_address`.
   - `missing_fields(header) -> list[str]`: `sender`(이름·주소 모두 없음), `sent`(`sent_local` 없음), `to`(받는 사람 0명) 중 빠진 것을 이 순서로 돌려준다. 머리글 원문이 비면 세 항목 모두 빠진 것이다. 참조만 있고 받는 사람이 없으면 `to` 미달로 본다(조정자 판단).
2. **복원 기준** (`normalize.py`)
   - `_resolve_quotes`에서 원본을 못 찾았고 `missing_fields`가 비어 있지 않으면 복원 메일을 만들지 않고 `Block("quote", seg.text, None, seg.header)`로 둔다. 원본을 찾은 경우(머리글 또는 본문 유사도)는 지금과 같다.
   - 복원 메일을 만들거나 재사용할 때 받는 사람·참조를 `recipient`에 쓴다(재사용 시 행이 없으면 채운다). `restored_key` 계산식은 바꾸지 않는다.
   - `NORMALIZER_VERSION`을 4로 올려 전체 재정규화로 기존 데이터에 적용한다.
   - 고아 정리: `normalize()`가 이전 `body_block`을 지우기 전에 이 메일의 인용이 가리키던 복원 메일 id를 모아 두고, 새 블록을 쓴 뒤 어떤 `body_block.quoted_mail_id`도 가리키지 않는 복원 메일을 지운다. 지우는 순서·이벤트는 `_adopt_restored`와 같게 하되 `recipient`도 지우고 `mail.purged` reason은 `restored_orphaned`. 다른 표(등재 판정·해석·검색 색인·OKF 등)가 `mail.purged`로 정리되는지 확인하고, 외래 키로 막히는 표가 있으면 같은 방식으로 처리한다.
3. **진단 API** (`features/ingestion/restored.py`의 읽기 함수 + `app` 계층 라우터, 접두 `/api/quote-failures`)
   - 대상: `body_block.kind='quote' AND quoted_mail_id IS NULL`이고 부모 메일이 복원 메일이 아닌 블록.
   - `GET /api/quote-failures?missing=sender|sent|to&cursor=` → `{items: [{mail_id, seq, subject, sender_name, sender_address, sent_at, missing: [...], header_raw, parsed: {sender_name, sender_address, sent_local, to, cc, subject}, preview}], counts: {total, sender, sent, to}, next_cursor}`. 최신 메일 순, 50개씩. `preview`는 인용 본문 앞 200자.
   - `GET /api/quote-failures/{mail_id}/{seq}` → 위 항목 + `restored_details`와 같은 방식으로 원본에서 다시 읽은 `parsed_header`(원본 재해석 결과), `raw_quote_text`, `raw_quote_html`, `source_html`, 읽기 실패 시 `source_error`. 원문은 응답에만 쓰고 저장·로그하지 않는다.
   - 기존 `restored_details`의 원본 재해석 로직은 공용 함수로 뽑아 두 경로가 함께 쓴다.
4. **화면** (`web/src/quote-failures.tsx`, `App.tsx` 탭)
   - 탭 이름 "파싱 실패", 해시 `#quote-failures`. 초기 구축을 마친 뒤 보인다.
   - 위쪽: 전체 건수와 빠진 항목별 건수(보낸 사람 없음·보낸 시각 없음·받는 사람 없음), 항목 거르기 버튼.
   - 목록 줄: 원래 메일 제목·보낸 사람·시각, 빠진 항목 배지, 머리글 원문 첫 줄.
   - 줄을 고르면 오른쪽(또는 아래)에 상세: 빠진 항목, 항목별 해석 결과 표(보낸 사람·보낸 시각·받는 사람·참조·제목, 못 읽은 칸은 "못 읽음"), 머리글 원문(`<pre>`), 인용 본문, 인용 HTML·원본 메일 HTML(접힌 `<details>`, 글자 그대로 `<pre>`), 원래 메일 열기 링크(`/mail/{id}`).
   - HTML은 `dangerouslySetInnerHTML` 등으로 렌더링하지 않는다.
   - (2026-11-12 조정자 추가) 실패 상세와 복원 메일 상세 모두 "인용을 담은 메일" 칸에 원래 메일의 제목(링크)·보낸 사람·시각·Outlook 위치(원천/폴더·사본 상태)를 보인다. API는 실패 상세에 `parent_copies`, 복원 상세의 부모마다 `parent_subject`·`parent_sender_name`·`parent_sender_address`·`parent_sent_at`·`parent_copies`를 더한다.
4-1. **복원된 메일 머리글 보기** (2026-11-12 추가 요청: 회사 메일에서 복원 메일 제목이 앞부분 단어만 남는 사례가 있다. 로컬 샘플 7건은 모두 정상이라 재현 사례가 없다)
   - 같은 탭에 보기 전환 "복원 실패 / 복원된 메일"을 둔다. "복원된 메일"은 `is_restored=1` 메일 목록이며, 상세는 기존 `restored_details`와 같은 내용(인용한 메일별 저장된 머리글 해석·원본 재해석·인용 원문·HTML)을 보인다.
   - 상세에서 저장된 제목, 머리글 원문의 제목 줄(원문에서 `제목:`/`Subject:` 줄과 그 뒤 이어진 줄), 원본 HTML을 다시 해석한 제목을 나란히 보여 제목이 어디서 잘리는지 볼 수 있게 한다.
   - API: `GET /api/quote-failures/restored?cursor=`(목록: id, 제목, 보낸 사람, 시각, 인용한 메일 수), `GET /api/quote-failures/restored/{mail_id}`(상세).
   - 회사 메일 사례를 받으면 파서 원인을 고치고 그 형태를 시험 표본으로 더한다(별도 후속 작업).
5. 복원 메일 진단 CLI(`mailmgr debug restored`)와 제목 보정은 그대로 둔다.

## 체크리스트

- [x] 머리글 받는 사람·참조 해석과 `missing_fields` 단위 시험(한국어·영어, `;`·쉼표, 이름 속 쉼표, 빈 머리글, `>` 인용)
- [x] 복원 기준 시험: 받는 사람 없는 인용 → 복원 메일 없음·`quoted_mail_id` NULL, 정상 인용 → 복원 메일과 `recipient` 행
- [x] 재정규화 고아 정리 시험(기준 미달이 된 기존 복원 메일 삭제, 다른 메일이 아직 가리키면 유지)
- [x] 샘플 ground truth 시험 결과 확인(인용 476개·복원 6통 수치가 바뀌면 원인과 함께 기록)
- [x] 진단 API 시험(목록·건수·거르기·커서·상세·원본 읽기 실패)
- [x] 복원된 메일 머리글 보기(목록·상세 API와 화면, 제목 비교)
- [x] 화면 탭과 브라우저 시험(기존 방식)
- [x] ARCHITECTURE·개요서·CHANGELOG·GLOSSARY(필요 시) 동기화, 전체 검증(pytest, ruff check·format, mypy, lint-imports, web lint·typecheck·build)

## 수용 기준

명세 "메일 수집과 정규화"의 수용 기준 중 2026-11-12에 더한 두 항목과 같다.

## 결과

### 수용 기준별 증거

| 수용 기준·결정 | 구현과 검증 근거 |
|---|---|
| 보낸 사람·시각·받는 사람 중 하나라도 없으면 복원하지 않고 실패 진단에 표시 | `test_quote_failures.py`의 `test_each_missing_field_blocks_restoration`, `test_missing_to_stays_unlinked_and_valid_recipients_are_reused`, API 시험에서 NULL 인용·누락 배지·누락 건수 확인 |
| 원본이 이미 있으면 필수 항목이 모자라도 기존 연결 유지 | `test_missing_to_does_not_prevent_linking_an_existing_original` 통과 |
| 정상 복원 메일의 받는 사람·참조 저장, 재사용 시 빈 수신자 보충 | 한국어·영어/세미콜론/주소 뒤 쉼표/이름 속 쉼표 조합 시험과 수신자 DB 행 비교, 재사용 뒤 복원 메일 1통 유지 |
| 재정규화 뒤 인용과 연결되지 않는 복원 메일 제거 | `test_orphan_cleanup_preserves_shared_then_removes_all_owned_data`: 두 부모 중 하나가 남을 때 유지, 마지막 연결 제거 시 메일·수신자·등재 판정·판단 연결·해석 삭제, FK 오류 0, `restored_orphaned` 사건 확인 |
| 삭제 후 검색·OKF 정리 | 위 통합 시험에서 가짜 임베딩 색인과 실제 OKF 작업을 삭제 전후 실행해 색인 원천·활성 키워드 문서·Markdown 파일 제거 확인 |
| 실패 목록·건수·거르기·50개 커서·상세·원본 읽기 실패 | `test_api_counts_filter_paging_detail_and_source_error`: 54개를 50+4개로 조회, 전체/항목별 건수·200자 미리보기·잘못된 필터/커서·404·원본 오류·no-store 응답 확인 |
| 복원된 메일 목록·상세·제목 비교 | API 시험과 `test_restored_list_pages_and_invalid_cursors`: 53개를 50+3개로 조회하고 저장 머리글·재해석 제목·원문을 확인, 브라우저에서 보기 전환·제목 비교 확인 |
| 초기 구축 뒤 탭·안전한 HTML 표시 | `MAILMGR_TEST_BROWSER=1` 실제 Chromium 시험: 해시 직접 진입, 항목 거르기·선택, 원래 메일 링크, 데스크톱/600px 화면, 구축 전 탭 숨김, 스크립트 비실행·이미지/iframe 없음·외부 요청 0 확인 |
| 샘플 정확도 유지 | 기존 샘플 ground truth 시험 통과: 원본 296통, 인용 476개 모두 연결, 복원 6통 유지. 기준 미달로 잘못 걸린 정상 머리글 없음 |
| 기존 진단 CLI·제목 보정 유지 | `test_restored_display.py` 통과. 복원을 의도한 합성 표본에 새 필수 항목인 시각·받는 사람을 보충했으며 제목·ID·복원 키 보존 검증은 유지 |

### 구현 중 판단과 발견

- 결정 1~5와 추가 결정 4-1을 유지했다. `restored_key`와 제목 보정 규칙은 바꾸지 않았다.
- 등재 판정 표는 `mail`을 삭제하기 전에 외래 키로 막혔다. 기능 간 표를 직접 지우지 않도록 등재 판정 모듈의 v4 마이그레이션에 삭제 트리거를 추가했다. 해석 표는 기존 `ON DELETE CASCADE`가 정리한다.
- 재사용한 복원 메일에 빈 수신자를 보충했을 때도 `mail.normalized`를 발행해 판정·문서·색인이 갱신을 알 수 있게 했다. 수신자 보충 시험에서 사건 증가까지 검증했다.
- 기존 OKF 작업은 삭제 사건을 받아도 `mail` 기반 미완료 조회에서 삭제된 ID를 제외하여 Markdown을 남겼다. 통합 시험에서 실패를 재현한 뒤 삭제 사건의 ID를 문서 삭제 경로에 전달하도록 수정했다. 검색 색인은 기존 작업의 원천 비교·삭제 경로로 정리된다.
- 범위를 벗어난 달·일은 날짜 파서에서 예외를 일으켜 진단 자체를 막았다. 한국어·숫자 날짜 오류 시험을 실패→통과시켜 `sent` 누락으로 표시하도록 보완했다.
- `>` 접두 머리글을 지원하면서 일반 제목의 이어진 줄에 있는 닫는 `>`까지 지우지 않도록 회귀 시험을 추가했다. 회사 메일의 제목 잘림 사례는 아직 없으므로 그 원인을 고쳤다고 주장하지 않으며, 화면에서 저장 제목·머리글 제목 줄·원본 재해석 제목을 비교할 수 있게 했다.
- 전체 시험 첫 실행에서 동시 수정 중이던 뷰어 합성 표본과 빌드 API 시험의 실제 로컬 모델 예열 의존성이 실패했다. 현재 뷰어 표본은 새 복원 기준을 충족하며, 가짜 빌드 API 시험은 모델 예열을 격리해 두 시험의 재실행이 통과했다.
- 실제 사용자 데이터 폴더는 읽거나 수정하지 않았다. 공용 외부 API 호출, 커밋·푸시를 수행하지 않았다. 자동 시험은 가짜·로컬 경로만 사용했다. 새 도메인 용어를 만들지 않아 GLOSSARY는 변경하지 않았다.

### 변경 파일(이 작업자가 수정한 범위)

- `src/mailmgr/features/ingestion/domain/quotes.py`, `normalize.py`, `restored.py`, `quote_failures.py`, `okf.py`
- `src/mailmgr/features/triage/schema.py`
- `src/mailmgr/app/quote_failures_api.py`, `src/mailmgr/app/server.py`
- `web/src/quote-failures.tsx`, `web/src/App.tsx`, `web/src/index.css`
- `tests/features/ingestion/test_quote_failures.py`, `test_quote_failures_browser.py`, `test_restored_display.py`, `tests/test_build.py`
- `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, `docs/design-docs/ingestion-design.md`의 과거 정규화 판 숫자 정리, 이 실행 계획. 조정자의 기존 변경과 뷰어 출처 표시 변경은 보존했다.

### 최종 검증 (2026-11-12)

| 명령·확인 | 결과 |
|---|---|
| `uv run pytest` | **847 passed, 42 skipped**, 280.91초, 종료 코드 0. 실제 Outlook·모델·스케줄러 등 옵트인 시험은 기본 실행에서 생략 |
| `MAILMGR_TEST_BROWSER=1 uv run pytest tests/features/ingestion/test_quote_failures_browser.py -q` | Chromium 실제 화면 시험 **1 passed**, 종료 코드 0 |
| `uv run pytest tests/features/ingestion/test_quote_failures.py tests/features/ingestion/test_restored_display.py -q` | 파서·정규화·API·진단 CLI·제목 보정 **89 passed**. 이후 최종 전체 시험에도 포함 |
| `uv run ruff check .` | All checks passed, 종료 코드 0 |
| `uv run ruff format --check .` | 245 files already formatted, 종료 코드 0 |
| `uv run mypy` | 139개 소스 파일 오류 없음, 종료 코드 0 |
| `uv run lint-imports` | 계약 3개 유지, 위반 0, 종료 코드 0 |
| `cd web && npm run lint` | 오류·경고 없음, 종료 코드 0 |
| `cd web && npm run typecheck` | 종료 코드 0 |
| `cd web && npm run build` | 28개 모듈 Vite 빌드 완료, 종료 코드 0 |
| 문서·개요서 | ARCHITECTURE → overview → CHANGELOG 순으로 반영. OKF frontmatter·실행 계획 인덱스·상대 링크 확인. 로컬 파일로 개요서를 열어 CSS·JS 로드와 SVG 클릭·Enter 선택 확인 |
| `git diff --check`·시크릿 확인 | 공백 오류 없음, 변경 파일의 키·개인 키 패턴 없음. 명세·표 소유권·원문 비저장·HTML 비실행을 작성자가 자체 검토 |
| `graphify update .` | 종료 코드 0. 로컬 AST만 사용해 `graphify-out/graph.json`, `graph.html`, `GRAPH_REPORT.md` 갱신(저장소 추적 제외) |

결정에서 벗어난 요구사항 변경은 없다. 회사 메일 제목 잘림의 실제 사례 확보·원인 수정은 추가 결정 4-1에 정한 후속 작업이며, 재현 사례 없이 제목 파서를 추측으로 바꾸지 않았다.
