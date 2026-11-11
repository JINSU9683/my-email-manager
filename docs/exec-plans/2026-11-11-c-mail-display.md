---
type: Execution Plan
title: 묶음 C 메일 표시 개선
description: 복원 메일 제목 감지, 외부 이미지 기본 표시 설정, 인용 속 이미지 렌더링
status: completed
---

# 묶음 C 메일 표시 개선

2026-11-11 피드백 중 메일 표시 묶음이다. 요구사항은 [메일 뷰어](../product-specs/mail-viewer-spec.md)와 [수집](../product-specs/ingestion-spec.md) 명세, 보안 기준은 [SECURITY](../SECURITY.md)가 원본이다.

## 배경(조사 결과)

- 복원 메일 제목: 인용 머리글의 제목 줄을 그대로 쓰고 대체값이 없어 "(제목 없음)"이 된다. gmail_quote·blockquote와 "…님이 작성" 인용은 머리글을 읽지 않는다. 회사 PC에서는 제목이 "(", "<", "[" 한 글자만 남는 경우도 있다(집 PC 데이터로는 재현 불가). 모두 여는 괄호류 한 글자만 남으므로, 추정 원인은 ① `<공지>`·`(공지)`·`[공지]`처럼 괄호로 시작하는 제목에서 `<…>`를 HTML 태그로, `[…]`를 Markdown 링크 문법으로 보고 지우거나 괄호 뒤 태그·줄바꿈 경계에서 잘림(텍스트화·이스케이프 순서 문제), ② 다음 줄로 이어지는 제목 미결합이다.
- 외부 이미지: `features/viewer/render.py`와 CSP가 차단하고 메일마다 "표시"를 눌러야 한다(저장 안 됨). 수집 단계는 원격 이미지를 보관하지 않는다.
- 인용 속 이미지: cid 이미지는 인용 텍스트에 `![이미지](img:<hash>)`로 남지만 `body_image`는 원래(부모) 메일에만 있다. 복원 메일을 열면 Markdown 렌더러가 `img:`를 처리하지 못해 글자로 보이고, 이미지 API는 복원 메일 id로 찾지 못해 404다.

## 결정

- 외부 이미지는 기본 표시. 설정에 "외부 이미지 차단" 옵션을 두고, 켜면 지금처럼 메일마다 클릭해야 표시한다. http(비암호) 이미지는 계속 차단한다.
- 복원 메일 제목은 머리글 제목을 다음 줄까지 결합해 읽고, 의미 있는 글자가 2자 미만이면 부모 메일 제목에서 RE:/FW:/회신:/전달: 접두어를 뗀 값을 쓴다.
- 복원 메일의 이미지는 부모 메일의 본문 이미지·첨부에서 찾는다.

## 체크리스트

### 구현 결정

- 기존 자료는 `mailmgr repair restored-subjects [--data-dir 폴더]`로 보정한다. 부모 원본의 인용 머리글을 다시 읽되 본문 정규화는 실행하지 않고, 메일 ID·복원 키·인용 연결·본문을 유지한다. 제목 변경 사건을 발행해 문서와 색인 갱신 경로에 연결한다. 실행권 잠금으로 서버·적재와 동시 쓰기를 막는다.
- 진단은 읽기 전용 연결에서 원본의 인용 조각과 저장된/새로 읽은 머리글을 표준 출력에만 표시한다. `--data-dir`로 회사 PC 자료를 지정할 수 있다.
- 외부 이미지 설정은 `GET/POST /api/settings/viewer`의 `block_external_images`(기본 false)다. 메일·첨부 메일 본문은 같은 설정을 적용하고 `external=1`은 해당 열람에서만 차단을 해제한다. 렌더러와 CSP가 함께 https 허용 여부를 적용한다.

- [x] 명세·보안 반영 확인: 뷰어(외부 이미지 기본 표시·설정, 복원 메일 이미지), 수집(복원 메일 제목 대체), SECURITY(원격 이미지 위협·완화 갱신)
- [x] 제목 파서: 괄호로 시작하는 제목(`(공지)`, `<공지>`, `[공지]`, `&lt;공지&gt;` 엔티티 포함), 줄바꿈·태그로 나뉜 제목, `**제목:**` 굵게, 영문 Subject의 이어지는 줄 시험 추가 후 수정
- [x] 제목 대체: 2자 미만이면 부모 제목(접두어 제거). 기존 복원 메일은 재정규화 없이 마이그레이션 또는 일괄 갱신 명령으로 고친다.
- [x] 진단 명령 `mailmgr debug restored <메일id>`: 복원 메일의 원 인용 HTML 조각과 읽은 머리글을 출력(회사 PC에서 "(" 사례 확인용). 출력은 화면으로만, 파일·로그로 남기지 않는다.
- [x] 외부 이미지 설정: 설정 저장 API·화면 옵션, 뷰어 기본 `external` 적용, CSP·렌더러 분기. 차단 설정 시 기존 동작·네트워크 요청 0건 브라우저 시험 유지.
- [x] 인용 이미지: 복원 메일의 `img:` 참조를 렌더러가 이미지 URL로 바꾸고, 이미지 API가 복원 메일이면 부모(`restored_key`/원 메일)의 `body_image`·첨부에서 찾는다. 부모 메일 원본 HTML 보기의 인용 이미지도 회귀 시험.
- [x] ARCHITECTURE·개요서·CHANGELOG 동기화, 전체 검증

## 수용 기준

- 머리글 제목이 "(공지) 주간 보고"·"<공지> 주간 보고"처럼 괄호로 시작하거나 두 줄로 나뉜 복원 메일의 제목이 온전하게 보인다. 제목을 못 읽은 복원 메일은 "(제목 없음)" 대신 부모 제목을 보인다.
- 기본 설정에서 외부 https 이미지가 클릭 없이 보이고, 차단 옵션을 켜면 클릭 전 네트워크 요청이 0건이다.
- 인용 속 cid 이미지가 들어 있는 복원 메일을 열면 이미지가 보이고 `img:` 글자가 남지 않는다.

## 회사 PC 확인

- "("·"<"·"[" 제목 메일에 진단 명령을 돌려 원인 패턴을 확인하고 시험에 추가한다.

## 결과

완료(2026-11-12 검증). 커밋·의존성 변경은 없고 적재 프로세스는 분리하지 않았다. 127.0.0.1:8765의 사용자 서버를 종료하거나 재시작하지 않았으며, 시험은 TestClient와 임의의 다른 포트를 사용했다. 검증 산출물은 `.pytest_cache/mail-display-validation/`에 있다.

제목 경계 시험 52개를 먼저 추가해 기존 구현에서 42개 실패·10개 통과를 확인했다. HTML 머리글이 모든 인라인 태그 경계를 줄로 바꾸고 파서는 첫 줄만 읽어 `(<span>공지</span>)` 등이 여는 괄호에서 잘렸다. 인라인 경계는 유지하고 실제 줄바꿈을 이어 읽으며 Markdown 굵게·이스케이프·HTML 엔티티를 처리한다. 실제 회사 PC 사례의 원인이 이 패턴인지는 회사 자료로 추가 확인해야 한다.

| 검증 | 결과 |
|---|---|
| `uv run pytest` | 종료 0, 739 passed·36 skipped (232.27초), `pytest.txt` |
| `uv run ruff check .` | 종료 0, All checks passed |
| `uv run ruff format --check .` | 종료 0, 232 files already formatted |
| `uv run lint-imports` | 종료 0, 3 kept·0 broken |
| `uv run mypy` | 종료 0, 135 source files에서 오류 없음 |
| `cd web && npm run lint` | 종료 0 |
| `cd web && npm run typecheck` | 종료 0 |
| `cd web && npm run build` | 종료 0, 25 modules transformed |
| 수용 기준 집중 시험 | 종료 0, 70 passed (1.07초), `acceptance.txt`·`acceptance.xml` |
| `MAILMGR_TEST_BROWSER=1` 뷰어·메일함 | 종료 0, 7 passed (21.25초), `browser.txt`·`browser.xml` |
| `graphify update .` | 종료 0, 3765 nodes·11070 edges·209 communities; 정적 추출만 수행 |
| 문서·개요서·diff | OKF type·기존 인덱스·상대 링크 56개·개요서 리소스·변경 파일 27개의 시크릿 패턴 검사 및 `git diff --check` 통과. 로컬 파일 열기·클릭·Enter·390px 반응형, 외부 요청 0·페이지 오류 0. `overview.png`·`overview-mobile.png` |

### 수용 기준별 증거

| 기준 | 시험과 결과 |
|---|---|
| 1. 괄호·이어지는 줄 제목 보존, 못 읽으면 부모 제목 | `tests/features/ingestion/test_restored_display.py::test_text_quoted_subject_boundaries` 40개, `test_html_quoted_subject_boundaries` 12개 통과. `(공지)`·`<공지>`·`[공지]`·엔티티·Markdown 이스케이프·괄호 뒤 줄바꿈/인라인 태그·굵은 제목·영문 Subject를 검증. `test_restored_subject_falls_back_to_parent` 14개 통과: 의미 글자 0~1자와 RE:/FW:/회신:/전달: 반복 접두어 제거 |
| 2. 기본 https 바로 표시, 차단 시 클릭 전 요청 0건 | `tests/features/viewer/test_browser.py::test_default_https_images_load_without_click_and_http_stays_blocked`, `test_external_images_require_click_and_script_never_runs` 통과: 기본 https 요청 1건·실제 이미지 폭 확인, http 요청 0건; 차단하면 클릭 전 0건·클릭 뒤 1건·새로 열면 다시 차단, 스크립트 미실행. `test_external_image_setting_checkbox_persists`와 `tests/features/viewer/test_display_settings.py::test_external_image_setting_default_block_override_and_persistence` 통과: 화면 저장·새로고침 유지·엄격한 bool 검증·CSP/렌더러 일치. 메일함 브라우저 2개 및 샘플 20통 회귀도 통과 |
| 3. 복원 메일 인용 이미지 표시, img: 글자 없음 | `tests/features/viewer/test_display_settings.py::test_restored_quote_images_and_parent_original`, `tests/features/viewer/test_browser.py::test_restored_cid_images_render_in_browser_and_parent` 통과. 복원 메일과 부모 원본 HTML의 URL·이미지 바이트·브라우저 실제 이미지 폭 확인. 부모 body_image만 있는 경우·첨부만 있는 경우 모두 성공하고 관계없는 해시는 404 |

`test_debug_and_bulk_repair_preserve_existing_normalization`은 진단에 원 인용 HTML·새 머리글이 나오고 파일·이벤트가 추가되지 않으며, 보정 후 ID·복원 키·본문·인용 연결 유지, 변경 사건 발행, 재실행 0건, 나중에 같은 메일을 정규화해도 복원 메일이 중복 생성되지 않음을 검증했다. `test_bulk_repair_refuses_running_server`는 실행권을 가진 서버·적재와 동시 보정을 거부함을 검증했다. 두 시험 모두 통과했다.

### 변경 파일

- 조립·CLI·설정: `src/mailmgr/app/assembly.py`, `cli.py`, `restored_cli.py`, `server.py`, `viewer_api.py`, `viewer_settings.py`.
- 수집·조회: `src/mailmgr/features/ingestion/domain/quotes.py`, `html.py`, `normalize.py`, `read.py`, `restored.py`.
- 뷰어: `src/mailmgr/features/viewer/render.py`, `service.py`.
- 화면: `web/src/mailbox.tsx`, `web/src/viewer.tsx`.
- 시험: `tests/features/ingestion/test_restored_display.py`, `tests/features/viewer/test_display_settings.py`, `test_browser.py`, `test_mailbox_browser.py`, `test_viewer.py`.
- 문서·개요서: 이 계획, `docs/ARCHITECTURE.md`, `docs/CHANGELOG.md`, `docs/SECURITY.md`, `docs/design-docs/mail-viewer-design.md`, `docs/exec-plans/2026-11-11-company-pc-check.md`, `overview/index.html`.
- 요구된 검증은 편집 범위 밖의 무시된 생성물 `.pytest_cache/mail-display-validation/`, `web/dist/`, `graphify-out/`도 갱신했다. 소스·문서 편집은 지정 범위를 지켰다.

### 검토와 미검증 항목

- 별도 작업자 없이 명세와 프로젝트 규칙을 기준으로 작성자가 자체 검토했다. 기능 간 직접 import를 추가하지 않았고, 표시 설정은 조립 계층에서 주입하며 이미지 소유권은 수집의 읽기 어댑터가 판단한다. 같은 정책을 렌더러·CSP·일반/첨부 메일에 적용한다.
- 기존 자료에는 SQL 마이그레이션 대신 `uv run mailmgr repair restored-subjects --data-dir <폴더>` 일괄 명령을 제공한다. 서버·적재가 멈춘 때 실행하며 원본 인용을 읽을 수 없으면 저장된 머리글·부모 제목으로 대체하고 `source_unavailable` 건수를 알린다. 제목만 바꾸고 스레드 제목·변경 사건을 갱신하므로 문서·검색은 다음 정기 실행에서 반영된다. 실행 중인 실제 사용자 저장소에는 보정 명령을 실행하지 않았다.
- 실제 회사 PC의 "("·"<"·"[" 사례는 접근할 수 없어 미확인이다. [회사 PC 필수 확인](2026-11-11-company-pc-check.md)의 6-A에 진단·보정 절차를 추가했다. 원문은 회사 PC 밖으로 가져오지 않는다.
- 실행한 옵트인은 `MAILMGR_TEST_BROWSER=1`뿐이다. 실제 Outlook·Office·LLM·임베딩·작업 스케줄러·GPU·검색 평가·5만 통 성능 옵트인은 실행하지 않았다. 모델은 필요한 기존 시험의 가짜 어댑터만 사용했으며 외부 API와 `codex exec`는 호출하지 않았다. 브라우저의 원격 이미지 요청도 가로채 합성 PNG로 응답했다.
- graphify의 심볼 없는 파일·커뮤니티 이름 변경 경고는 있었으나 종료 코드는 0이다. LLM 이름 갱신·문서 의미 추출은 실행하지 않았다.
