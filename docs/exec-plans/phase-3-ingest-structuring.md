---
type: Execution Plan
title: "P3 적재 단계 구조화 실행 계획"
description: 측정 기반, 문서 계보, 스레드 카드, 스레드 계층 색인, 카드 우선 질의를 단계별 통과 기준으로 확인하며 만드는 P3 첫 묶음의 작업별 체크리스트, 측정 규칙, 사용자 확인 지점
status: completed
last_updated: 2026-11-19
---

# P3 적재 단계 구조화 실행 계획

> **실행 방식**: 구현 작업마다 Orca 워커 한 명이 자기 worktree에서 구현한다. 워커 종류는 시작할 때 사용자에게 확인한다(기본은 codex `gpt-6.1-sol`, effort high). 조정자(Claude Code)는 문서·검토·검증 재실행·측정·병합을 맡는다. 단계는 체크박스(`- [ ]`)로 진행을 표시한다.

**목표**: 적재할 때 스레드·문서 단위 정보를 미리 만들어, 여러 메일·문서를 이어야 하는 질문의 정확도를 고정 문항의 반복 측정으로 확인하며 올린다.

**구조**: 규칙으로 문서 계보를 만들고(`features/attachments`, 정규화층), 야간 해석이 스레드마다 근거 문장이 확인된 스레드 카드를 만든다(`features/interpretation`, AI층). 카드의 메일별 한 줄이 메일 요약이 되고, 카드는 메일 조각과 따로 둔 스레드 계층 색인에 들어간다(`features/search`). 질문 탭은 `find_attachment`에서 판을, `thread_status`에서 카드를 먼저 본다(`features/qa`).

**기술**: Python 3.12, SQLite(FTS5, sqlite-vec), LLM 게이트웨이(기본 Ollama `gemma4:e4b`), KURE-v3, LangGraph. 새 의존성은 없다.

**명세와 설계**: 워커는 자기 작업을 시작하기 전에 아래 문서를 읽는다. 이름·기본값·통과 기준은 설계 문서가 기준이다.

- [적재 단계 구조화 설계](../design-docs/ingest-structuring-design.md), [ADR-0014](../design-docs/adr/0014-thread-card-as-extraction-unit.md), [근거 자료](../references/ingest-structuring-reference.md)
- [검색 명세](../product-specs/search-spec.md), [질문 탭 명세](../product-specs/agent-qa-spec.md), [첨부와 이미지 텍스트화 명세](../product-specs/attachment-spec.md), [LLM 단계 설정 명세](../product-specs/llm-settings-spec.md)
- [첨부와 메일 해석](../design-docs/attachments-design.md), [검색 색인 생성](../design-docs/search-index-design.md), [질문 탭 설계](../design-docs/agent-qa-design.md), [모듈 구조](../design-docs/module-structure-design.md), [데이터 모델](../design-docs/data-model-design.md), [보안 정책](../SECURITY.md), [용어집](../GLOSSARY.md)

## 시작 조건과 범위

- P2가 `master`에 병합된 뒤 시작한다. 통합 브랜치 `p3-ingest-structuring`을 그 `master`에서 만든다.
- T3(평가 자료)의 초안은 코드와 무관하므로 P2 병합 전에도 쓸 수 있다.
- 순서는 설계의 단계 0 → 1 → 2a → 2b → 3이다. 단계마다 통과 기준을 3회 평균으로 넘어야 다음으로 간다. 넘지 못하면 원인과 수치를 진행 기록에 적고 사용자와 다음을 정한다. 기준을 낮춰 통과시키지 않는다.
- 단계 3 구현(T17)은 연결 지점, 고칠 파일, 정해진 시험, 통과 기준을 지금 고정한다. 출력 형식과 스레드 후보를 쓰는 방법처럼 2a·2b의 수치에 달린 부분은 T16에서 상세 설계를 확정한 뒤 이 계획에 채운다(설계가 그렇게 정했다).
- 구현 시작은 사용자가 따로 지시한다. 워커 종류도 그때 정한다.
- **중간 전달**: 기본은 T19에서 한 번 `master`에 병합해 회사 PC로 보낸다. 사용자가 확인 지점에서 요청하면 그 단계까지를 T19의 절차(문서 동기화, 전체 검증, 브라우저 확인)로 먼저 병합해 보낸다. 단계 1(문서 계보와 `find_attachment`)은 모델 품질과 무관해 먼저 보낼 수 있다.

### 다루지 않는 것

빠뜨린 것이 아니라 이 계획에서 뺀 것이다. 다시 꺼낼 때 찾을 수 있게 적는다.

- **개체 카드, 건 타임라인, 위키 스레드 페이지, 액션 아이템 목록**: 설계의 "이후 단계"다. 확인 지점 2에서 개체 카드와 건 타임라인의 설계를 앞당길지 정한다.
- **읽기와 답의 빠짐으로 틀리는 7문항**(docx_fact, merged_table 등)과 **이미지 전용 6문항**: 설계가 겨냥하지 않는다. 이미지 전용 문항은 P2에서 후속 과제로 미뤘다.
- **PowerPoint 표의 병합 셀이 채워지지 않는 문제**(구조 검토 때 보고): 첨부 텍스트 추출(정규화층)의 결함이라 이 묶음과 따로 작은 작업으로 다룬다.
- **긴 입력이 알림 없이 잘리는 문제**(구조 검토 때 보고): 로컬 Ollama 연결에는 게이트웨이가 입력을 줄이지 않아, 첨부 설명 입력(최대 12,000자)이 문맥 길이를 넘으면 알림 없이 잘린다. 스레드 카드는 코드가 예산을 지킨다(T9, T10). 기존 단계는 T8에서 넘는 건수를 세고 확인 지점 3에서 고칠지 정한다.
- **P2의 남은 일**(T12 기록, T13 문서 동기화와 `master` 병합, 외부 모델 권장 설정): [P2 실행 계획](phase-2-agent-qa.md)에서 닫는다.

## 공통 제약

모든 작업에 적용된다.

- **브랜치**: 워커는 조정자가 만들어 준 worktree의 작업 브랜치(`p3/t{번호}-{이름}`)에만 커밋한다. push, `master`·통합 브랜치 변경, 다른 worktree 수정은 하지 않는다.
- **설치**: `uv sync`, `cd web && npm ci`. 전역 설치를 하지 않는다. 새 의존성이 필요하면 멈추고 조정자에게 묻는다.
- **시험은 로컬 모델만** 쓴다. 기본 시험은 가짜 게이트웨이·가짜 임베딩으로 돈다(기존 해석·검색 시험의 방식). 실제 모델 시험은 `MAILMGR_TEST_LLM=1`(Ollama `gemma4:e4b`), `MAILMGR_TEST_EMBED=1`일 때만 돈다. 외부 API를 호출하지 않고 `.env`를 읽지 않는다.
- **메일 데이터**: 시험은 합성 메일로 한다. 샘플(`pst_sample/2026-11-08_v1.0.0/`)은 git에 없으므로 필요한 작업의 worktree에 조정자가 복사한다. 샘플에서 나온 문항·정답·메일 내용은 커밋하지 않는다. 평가 자료(`subset_*.json`, `ext_qa_v1.json`, `thread_cards_gold_v1.json`, `lineage_gold_v1.json`)와 측정 산출물(`pst_sample/reports/p3/`)도 커밋하지 않는다.
- **샘플 맞춤 금지**: 샘플 문항에만 맞는 규칙(특정 낱말, 특정 파일 이름)을 코드나 프롬프트에 넣지 않는다. 시험·프롬프트·문서의 예시(파일 이름, 사람 이름, 날짜, 문장)도 지어낸 것을 쓰고 샘플에서 옮겨 적지 않는다.
- **기록**: 메일 원문, 카드 글, 질문·답변, 모델 응답, 예외 문구, API 키를 `server.log`·`ai_run`·실패 기록에 남기지 않는다. 숫자와 상태만 남긴다.
- **모듈 경계**: 기능 모듈은 서로 import하지 않고 자기 표만 쓴다. 다른 모듈의 표는 읽을 수 있다. 연결은 `app/`에서 한다. `features/*/domain`은 표준 라이브러리와 `core`의 순수 함수만 쓴다.
- **정규화층**: `attachments`·`ingestion`의 표와 문서에는 모델이 만든 글을 넣지 않는다.
- **마이그레이션**: 기존 마이그레이션은 고치지 않고 새 판을 더한다. 번호는 통합 브랜치의 그 네임스페이스 최신 번호 + 1이다(지금 `attachments` 3, `interpretation` 3, `search` 7).
- **프롬프트**: 설계의 "프롬프트 작성 규칙"(역할 한 줄, 자료 안 지시 무시, JSON 예시 하나, 숫자로 적은 길이 한도, 지어낸 예시 한두 개, `<자료>…</자료>` 뒤에 형식 지시를 한 번 더)을 따른다. 파일은 LF로 쓰고 `tests/core/prompt_hashes.json`을 함께 고친다. 이 계획이 적지 않은 기존 프롬프트는 고치지 않는다.
- **문서**: 워커는 `docs/`를 고치지 않는다. 조정자가 작업 시작 전에 관련 문서를 먼저 고친다("작업 전 문서"). 설계대로 구현할 수 없거나 설계가 틀렸다고 판단하면 멈추고 조정자에게 묻는다. 구현에 맞춰 요구사항이나 통과 기준을 낮추지 않는다.
- **순서**: 시험을 먼저 쓰고 실패를 확인한 뒤 구현한다. 커밋 메시지는 기존 형식(`feat:`·`fix:`·`test:` + 한국어 설명)을 따른다.
- **탐색**: 코드를 읽기 전에 `graphify query "<질문>"`을 먼저 쓴다. 코드를 고친 뒤 `graphify update .`을 돌린다.
- **완료 보고**: 바뀐 파일 목록, 아래 검증 명령의 출력 요약, 검증하지 못한 항목을 적는다.

전체 검증 명령(작업마다 관련 시험과 함께 돌린다. 화면을 고친 작업은 `web` 명령도 돌린다):

```
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run lint-imports
uv run mypy
cd web && npm run lint && npm run typecheck && npm run build
```

## 측정 규칙

측정은 조정자가 개발 PC에서 한다. 단계 사이의 비교와 조정은 로컬 모델(`gemma4:e4b`)로 한다. 최종 시스템의 판정은 평가 기준 모델 `nvidia/nemotron-3.5-super-vl`로 한다(2026-11-16 사용자 결정, [설계](../design-docs/ingest-structuring-design.md#제약)).

- **기준 모델 측정**: 기준선(T4)과 최종 판정(T18) 두 번만 한다. 외부 API(NVIDIA)를 부르므로 사용자가 지시한 때에 수동으로 돌린다. 설정 폴더는 `config-<단계>-ref`로 따로 둔다. 연결의 분당 요청 수 한도(`rpm`)를 API 한도에 맞추고, API 키는 설정 파일이 아니라 기존 방식대로 둔다. 채점 단계(`qa_eval_judge`)는 로컬 `gemma4:e4b` 그대로다. 질문 한도(8회, 90초)는 로컬과 같게 둔다. 시간 초과가 API 대기 때문이면 그 수를 따로 적는다.
- **자동 시험과 워커**: 워커와 자동 시험은 외부 API를 부르지 않는다(공통 제약).

- **한 번에 하나**: PC 메모리가 작다. 측정이 도는 동안 다른 측정과 옵트인 모델 시험을 돌리지 않는다. 메모리 부족으로 죽은 측정은 사용자가 요청할 때만 다시 돌린다.
- **자리**: 산출물은 `pst_sample/reports/p3/`에 둔다. 데이터 폴더는 샘플 사본으로 처음부터 구축한다(P2 T12와 같은 절차). 측정용 설정 폴더는 해석 시간대를 온종일로 두고, 질문 한도는 P2 기준선과 같게(8회, 90초) 둔다.
- **문항**: 전체 90문항은 `subset_no_image.json`, 고정 32문항은 `subset_hard32.json`, 새 유형 20문항은 `ext_qa_v1.json`이다(모두 샘플 배포본 폴더).
- **반복**: 답변 평가는 `--repeat 3`으로 돌리고 3회 평균 문항 수로 비교한다. 110문항을 한 번에 돌린다. "전체 90문항"의 값은 유형별 결과에서 새 유형 둘을 뺀 합이고, 고정 32문항은 문항별 결과에서 센다. 따로 돌리지 않는다.
- **지표**: 답변 평가의 비교 지표는 판정 정확 문항 수다(P2에서 합격선으로 정한 지표). 답변 정확(문자열), 출처 정확도, 필수 검사(출처 없는 사실 단위, 다시 검색 2회 초과), 질문당 입력 토큰을 함께 적는다.
- **기준**: 모든 비교의 기준은 T4의 기준선이다. 설계 문서의 수치(Recall@10 0.979, MRR 0.805 등)는 출발값이며 T4에서 다시 재어 진행 기록에 적는다.
- **프롬프트를 바꾼 뒤**: 그 단계의 고정 세트로 3회 재서 비교한다(`thread_card`는 정답 카드, `qa_main`은 2026-11-19부터 v1.1.0 개발 세트 48문항(`data-v11` 사본, 사실 44 + 요약 4). 그 전에는 고정 32문항이 든 90문항). 재지 않은 프롬프트 변경은 병합하지 않는다.
- **단계 판정**(2026-11-19 사용자 결정): v1.0.0 110문항 3회(설계의 통과 기준)와 v1.1.0 검증 세트 1회를 함께 본다. 숨김 세트는 P3 끝에 한 번만 돌리고 결과로 고치지 않는다.
- **표준 명령**(`<배포본>`은 `pst_sample/2026-11-08_v1.0.0`, `<자리>`는 `pst_sample/reports/p3`):

  ```
  uv run mailmgr search eval --data-dir <자리>/data-base --config-dir <자리>/config-base --import-sample <배포본> --json <자리>/search-base.json
  uv run mailmgr search eval --data-dir <자리>/data-base --config-dir <자리>/config-base --qa-file <배포본>/subset_no_image.json --qa-file <배포본>/ext_qa_v1.json --json <자리>/search-base-110.json
  uv run mailmgr qa eval --data-dir <자리>/data-base --config-dir <자리>/config-base --qa-file <배포본>/subset_no_image.json --qa-file <배포본>/ext_qa_v1.json --repeat 3 --report <자리>/qa-base.jsonl
  ```

  첫 명령은 샘플 96문항의 기존 지표(P1부터 써 온 값)를 낸다. 둘째 명령은 답변 평가와 같은 110문항을 문항 번호와 함께 내어 답변 평가 결과와 맞댈 수 있게 한다. 단계마다 `data-base`와 `base`만 그 단계의 이름으로 바꿔 쓴다.

- **정답 만들기**: 조정자가 정답 자료(`ground_truth_*.json`)와 메일 원문을 읽고 초안을 쓴다. 사용자가 검토한 뒤 고정한다(확인 지점 2). 고정한 뒤 고치면 고친 수와 이유를 진행 기록에 적는다.
- **눈가림 짝 비교**: 도구(`poc/blind_pairs.py`)가 짝을 시드 1로 뽑아 좌우를 섞은 판정지를 만든다. 조정자가 원문을 보며 "1이 낫다·같다·2가 낫다"를 적는다. 사용자는 무작위 10쌍과 "나쁘다"로 판정된 짝 전부를 확인한다. 도구가 열쇠 파일로 풀어 수를 센다. 판정지와 열쇠는 `<자리>`에만 둔다.
- **회사 PC**: 실제 메일에서의 품질은 회사 PC에서 숫자만 기록한다([회사 PC 필수 확인](2026-11-11-company-pc-check.md)에 T19에서 항목을 더한다).

## 검토 초점

설계가 뜻하지만 빠뜨리기 쉬운 다섯 가지다. 줄마다 그 시험을 가진 작업을 적었다. 조정자는 병합 전에 이 시험이 있는지 확인한다.

1. **모델이 규칙을 어긴 카드 응답**(깨진 JSON, 없는 메일 번호, 원문에 없는 근거 문장, 길이 초과, 메일 줄 누락, 본문 속 지시문을 따른 글): 재시도하거나 그 항목만 버리고, 저장된 항목은 모두 근거 문장이 원문에서 찾아져야 한다. → T9, T10
2. **스레드가 바뀜**(새 회신, 구성원의 등재 상태 변경, 완전 삭제와 복원된 메일 대체, 스레드가 합쳐져 번호가 사라짐, 본문 재정규화): 카드가 다시 만들어지거나 지워지고, 바뀌지 않은 메일의 한 줄과 벡터는 그대로여야 한다. → T10, T13, T14
3. **실행 도중의 끊김**(해석 시간대 끝, 멈춤, GPU 양보, 저장 직후 중단, LLM 연결 끊김, 평가 중 중지): 다음 실행이 이어 가고, 같은 입력으로 모델을 두 번 부르지 않으며, 실패한 입력은 다시 고르지 않아야 한다. → T1, T10, T13
4. **크기의 끝**(10통 넘는 스레드, 수만 자 메일, 입력 예산 초과, 본문 없는 메일, 파일 5개 초과, 첨부 3만 개): 문맥 초과 없이 정한 순서로 줄이고 `truncated`로 표시해야 한다. → T5, T9, T10
5. **파일 이름의 변형**(이름이 같고 내용이 다른 파일, 판 표시가 여럿이거나 가운데 있는 이름, 날짜만 다른 주간 보고, 확장자만 다른 파일, 이름 없는 첨부, 다른 스레드에 다시 실린 파일): 다른 문서를 한 계보로 묶지 않아야 한다. → T5, T6

## 진행 방식

- 동시에 도는 워커는 최대 2명이다. 조정자는 작업이 끝날 때마다 설계 일치 여부를 검토하고 검증 명령을 다시 돌린 뒤 통합 브랜치에 병합한다. 문제가 있으면 같은 워커에 돌려보낸다.
- 다음 작업의 worktree는 선행 작업이 병합된 통합 브랜치에서 만든다.

| 물결 | 단계 | 작업 | 선행 | 끝나면 |
|---|---|---|---|---|
| 1 | 0 | T1, T2(워커), T3(조정자·사용자) | P2 병합 | |
| 2 | 0 | T4(조정자) | T1, T2, T3 | 확인 지점 2 |
| 3 | 1 | T5 → T6, T7(워커) → T8(조정자) | T4 | 확인 지점 3 |
| 4 | 2a | T9 → T10 → T11(워커) | T4. T9는 물결 3과 나란히 시작할 수 있다. T10은 T5(계보 표)가 병합된 뒤 시작한다 | |
| 5 | 2a | T12(조정자) | T10, T11 | 확인 지점 4 |
| 6 | 2b | T13, T14(워커) → T15(조정자) | T12 통과 | |
| 7 | 3 | T16(조정자) → T17·T17b·T17c(워커) → T17p(조정자) → ~~T18~~(생략, 2026-11-19) | T15 | 확인 지점 5 |
| 8 | - | T19 | 전부 | 확인 지점 6 |

T13과 T14는 `features/search/service.py`를 함께 고친다(T13은 관계 문장을 읽는 SQL 두 곳). 병합 때 조정자가 합친다.

### 작업 전 문서

조정자가 그 작업의 워커를 시작하기 전에 고친다(설계의 "함께 고칠 문서").

| 작업 | 문서 |
|---|---|
| T1b | `agent-qa-design.md`(답변과 채점을 나눠 돈다) |
| T1, T2 | `agent-qa-spec.md`·`agent-qa-design.md`(평가 반복 실행, 여러 문항 파일), `search-spec.md`·`search-design.md`(새 지표, `search eval`), `data-model-design.md`(`search_eval_run.extra`) |
| T5 | `data-model-design.md`(계보 표), `attachments-design.md`(문서 계보 작업), `initial-build-design.md`·`schedule-design.md`(적재 순서에 문서 계보 단계. 명세의 단계 나열도 그때 확인해 맞춘다) |
| T6 | `agent-qa-spec.md`·`agent-qa-design.md`(`find_attachment` 출력과 판 표시) |
| T9, T10 | `SECURITY.md`(설계의 보안 표), `llm-settings-spec.md`(단계 목록), `data-model-design.md`(카드 표, 완전 삭제 때 카드 삭제), `attachments-design.md`(해석 순서, 고르는 단위, 문맥 길이 맞춤), `module-structure-design.md`(`thread.interpreted`, `core/markdown/excerpt`), `mail-markdown-design.md`(스레드 카드 문서, 스레드 문서의 카드 링크), `initial-build-design.md`(실패 재시도에 스레드 카드), `agent-qa-design.md`(근거 문장 함수의 위치, 문서 읽기가 카드 문서를 거절) |
| T13 | `attachments-design.md`(관계 문장 규칙), `data-model-design.md`(`file_relation.method`) |
| T14 | `search-spec.md`(상위 계층 색인이 스레드 카드 색인임), `search-index-design.md`·`search-design.md`(스레드 계층 색인, 스레드 후보, 지표), `data-model-design.md`(스레드 계층 색인 표, 색인 다시 만들기 대상) |
| T17 | T16의 상세 설계(`agent-qa-design.md`, `agent-qa-spec.md`) |

T8·T12의 사용자 결정으로 생기는 작은 작업도 같은 규칙을 따른다(결정을 문서에 먼저 적고 워커를 시작한다).

### 사용자 확인 지점

1. **문서 승인**(2026-11-16, 끝): 설계 문서, ADR-0014, 이 계획을 커밋했다. 구현은 P2 병합 뒤, 사용자가 지시할 때 시작한다.
2. **기준선과 순서**(T4): 새 유형 문항 20개와 정답 카드를 검토하고, 기준선 결과를 보고 순서를 다시 확인한다. 스레드를 넘는 문항이 가장 큰 덩어리로 남으면 개체 카드와 건 타임라인 설계를 2b와 나란히 시작한다.
3. **단계 1 결과**(T8): 생각 모드 기본값을 바꿀지, 회신 문맥 줄을 채택해 검색 명세의 머리말 문장을 고칠지, 기존 해석 단계의 긴 입력을 단계 예산 안으로 자를지.
4. **카드 품질**(T12): 2b로 갈지, 어느 확장 필드를 남길지.
5. **단계 3 상세 설계**(T16): 진행 상태를 질문 도구에 보일지([질문 탭 명세](../product-specs/agent-qa-spec.md)의 2026-11-15 결정과 닿는다).
6. **최종 확인**(T19): 병합 전 전체 지표와 브라우저 확인. 확인 뒤에만 `master`에 병합하고 회사 전달 묶음을 만든다.

---

## T1. 답변 평가: 반복 실행과 여러 문항 파일

선행: 없음. 설계: [단계 0](../design-docs/ingest-structuring-design.md#단계-0-측정-기반).

**파일**: 고침 `src/mailmgr/features/qa/evaluation.py`, `src/mailmgr/app/cli.py`(`qa eval`), `src/mailmgr/app/qa_eval_api.py`(바뀐 서명에 맞춤), `tests/features/qa/test_evaluation.py`, `tests/test_qa_eval_cli.py`.

**내놓는 것**

- `mailmgr qa eval`: `--qa-file`을 여러 번 줄 수 있다. `--repeat N`(기본 1)은 같은 문항을 N번 돌린다. 표본(`--sample`)은 한 번 뽑아 모든 실행에 쓴다.
- `evaluation.load_questions(conn, qa_files: Sequence[Path] = (), followups: Path | None = None) -> list[Question]`. 파일 사이에 문항 번호가 겹치면 거부한다.
- `evaluation.evaluate(...)`의 결과에 `outcomes`를 더한다: `{문항 번호: {"type": str, "judged": bool | None, "answer": bool | None, "cited": bool | None, "unknown": bool, "failed": bool}}`. 값은 문항 점수의 `judged_correct`·`answer_correct`·`citation_correct`·`unknown`·`failed`다. `save_eval`은 이 키를 저장하지 않는다.
- `evaluation.aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]`:
  - `runs`, `questions`
  - `judged_correct`·`answer_correct`·`citation_correct`·`unknown`·`failed`: 각각 실행별 문항 수의 `{"mean", "min", "max"}`. 값이 `None`인 문항은 세지 않는다.
  - `judge_failed`, `unsourced_units`, `research_over_two`: 모든 실행의 합(필수 검사와 판정 실패는 한 건도 놓치면 안 된다)
  - `avg_seconds`, `input_tokens_per_question`: 실행 평균
  - `by_type`: `{유형: {"count", "judged_correct": {"mean", "min", "max"}}}`
  - `per_question`: `{문항 번호: {"type", "judged": 맞은 횟수, "answer": 맞은 횟수, "cited": 맞은 횟수}}`
- 보고서: `--repeat`이 2 이상이고 `--report R.jsonl`을 주면 실행마다 `R.r1.jsonl`…`R.rN.jsonl`, 집계는 `R.repeat.json`에 쓴다. `--resume`은 실행 파일마다 적용한다(다 끝난 실행은 모델을 부르지 않는다).
- 실행마다 `qa_eval_run`에 한 행을 남긴다(`settings.repeat = {"index": i, "of": N}`). 화면에는 실행마다 지금의 요약 줄을, 끝에 N회 평균(최소, 최대)과 유형별 평균을 낸다.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] `aggregate`와 `outcomes`
- [x] `load_questions`의 여러 파일, 호출하는 곳 두 군데 수정
- [x] CLI `--repeat`, 실행별 보고서와 집계 파일, 재개, 출력
- [x] 검증 명령 통과 후 커밋

**시험**

```python
def test_aggregate_reports_mean_min_max_and_per_question_counts():
    runs = [result(Q1=True, Q2=False), result(Q1=True, Q2=True), result(Q1=False, Q2=False)]
    got = aggregate(runs)
    assert got["runs"] == 3
    assert got["judged_correct"] == {"mean": 1.0, "min": 0, "max": 2}
    assert got["per_question"]["Q1"]["judged"] == 2 and got["per_question"]["Q2"]["judged"] == 1
```

- `test_repeat_writes_one_report_per_run_and_aggregate_file`
- `test_repeat_resume_skips_finished_runs_and_continues_partial_run`: 끝난 실행은 모델 호출 0회
- `test_repeat_saves_one_eval_row_per_run_with_repeat_index`
- `test_repeat_uses_same_sample_for_every_run`
- `test_multiple_qa_files_are_merged_and_duplicate_ids_rejected`
- `test_outcomes_are_not_stored_in_eval_run`
- `test_stop_during_repeat_keeps_finished_run_reports`: 종료 코드 130
- `test_repeat_one_behaves_as_before`

**수용 기준**: `--repeat` 없이 부르는 기존 시험이 그대로 통과한다. 집계 파일에는 문항 번호와 숫자만 있다.

**검증**: `uv run pytest tests/features/qa/test_evaluation.py tests/test_qa_eval_cli.py tests/test_qa_api.py`와 전체 검증 명령.

## T1b. 답변 평가: 답변과 채점 나누기

선행: T1. T4 도중 생긴 작업이다(2026-11-17 사용자 결정). 설계: [질문 탭 설계](../design-docs/agent-qa-design.md)의 "답변 평가"의 "답변과 채점을 나눠 돈다".

**파일**: 고침 `src/mailmgr/features/qa/evaluation.py`, `src/mailmgr/app/cli.py`(`qa eval`), `src/mailmgr/app/qa_eval_api.py`, `src/mailmgr/app/qa.py`(필요할 때만), `tests/features/qa/test_evaluation.py`, `tests/test_qa_eval_cli.py`, `tests/test_qa_api.py`.

**내놓는 것**

- `evaluation`을 세 단계로 나눈다: 답변(`answer_all`: 보고서 줄을 만들고 모델 채점이 필요한 줄은 `score.judge_pending = True`, `judged_correct = None`), 채점(`judge_pending_rows`: 대기 줄만 채점하고 보고서를 임시 파일로 다시 쓴 뒤 바꿔치기), 마무리(`finish`: 지금 `evaluate`의 반환값과 같은 모양, `outcomes` 포함). 이름은 워커가 정해도 되지만 아래 시험이 이 세 단계를 각각 부를 수 있어야 한다.
- `evaluate(...)`는 세 단계를 차례로 부르고, 답변 단계 뒤에 `before_judge: Callable[[], None]`(기본 아무것도 안 함)을 부른다. 반환값·저장 모양은 그대로다.
- CLI `qa eval`: N번의 답변 단계를 모두 마친 뒤 `before_judge`를 한 번 부르고 N번 분량을 채점한다. 그다음 실행마다 `qa_eval_run` 저장, 요약 출력, `--repeat` 2 이상이면 집계. `before_judge`는 검색 런타임을 닫고(임베딩 해제) 로컬 Ollama의 `qa_*` 단계 모델을 내린다(`release_model`). 채점 모델과 이름이 같아도 내린다.
- 설정 화면 API도 `before_judge`로 같은 순서를 쓴다. 다만 서버의 검색 런타임은 닫지 않는다(서버가 계속 쓴다). 로컬 Ollama의 `qa_*` 단계 모델만 내린다.
- 중지(Ctrl+C, 화면의 중지)는 어느 단계에서든 끝난 줄을 남긴다. 재개는 답이 있는 줄을 다시 답하지 않고, 대기 줄만 채점한다.
- 기존 보고서(`judge_pending` 키가 없는 줄)는 지금처럼 읽는다.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 세 단계 분리와 `before_judge`
- [x] CLI(반복 포함)와 설정 화면 API
- [x] 검증 명령 통과 후 커밋

**시험**

- `test_answer_phase_marks_pending_and_calls_no_judge`: 답변 단계에서 채점 함수 호출 0회, 문자열 일치·빈 답·실패 문항은 바로 정해진다
- `test_before_judge_runs_once_between_answer_and_judge_phases`: 호출 순서가 답변 → `before_judge` → 채점
- `test_repeat_answers_all_runs_before_any_judging`: `--repeat 3`에서 모든 실행의 답변이 첫 채점보다 먼저다. `before_judge`는 한 번
- `test_judge_phase_rewrites_report_with_judgements`: 보고서 줄의 `judged_correct`가 채워지고 `judge_pending`이 사라진다
- `test_resume_after_stop_in_judge_phase_does_not_answer_again`: 답변 호출 0회, 남은 대기 줄만 채점
- `test_old_report_without_pending_key_still_resumes`
- `test_api_evaluation_releases_qa_models_but_keeps_search_runtime`
- `test_cli_before_judge_closes_runtime_and_unloads_qa_models`(가짜로 확인)

**수용 기준**: 기존 평가 시험이 그대로 통과한다(반환값·저장 모양 불변). 같은 가짜 입력에서 나뉜 실행과 지금 실행의 지표가 같다.

**검증**: `uv run pytest tests/features/qa/test_evaluation.py tests/test_qa_eval_cli.py tests/test_qa_api.py`와 전체 검증 명령.

## T2. 검색 평가: 근거를 모두 찾는 지표, 평가 명령, 규모 기준선

선행: 없음. 설계: [단계 0](../design-docs/ingest-structuring-design.md#단계-0-측정-기반).

**파일**: 고침 `src/mailmgr/features/search/domain/query.py`, `src/mailmgr/features/search/evaluation.py`, `src/mailmgr/features/search/schema.py`(검색 마이그레이션 8), `src/mailmgr/app/cli.py`(`search eval`), `tests/features/search/test_query_domain.py`, `tests/features/search/test_evaluation.py`. 만듦 `tests/test_search_eval_cli.py`, `tests/perf/test_search_scale.py`.

**내놓는 것**

- `query.all_recall_at_k(ranking, answers, k=10) -> float`(근거가 모두 k위 안이면 1.0), `query.coverage_at_k(ranking, answers, k=10) -> float`(k위 안에 든 근거 수 ÷ 근거 수).
- `query.metrics(rows, *, spans: Sequence[int] | None = None)`: 집계마다 `all_recall_at_10`·`coverage_at_10`을 더한다(전체와 `by_type`). 최상위에 `multi`(근거가 2통 이상인 문항의 집계)를, `spans`가 있으면 `cross_thread`(`spans[i] >= 2`인 문항의 집계)를 더한다.
- `evaluation.run_evaluation(..., questions: Sequence[tuple[str, str, str, Sequence[int]]] | None = None)`: `questions`(문항 번호, 유형, 질문, 정답 메일 번호)를 주면 표 대신 그 문항을 쓴다. 문항마다 근거 메일이 걸친 스레드 수를 세어 `spans`로 넘긴다. 새 지표는 `search_eval_run.extra`(JSON)에 저장하고 반환값과 `recent_results`에 싣는다.
- 반환값에만 `per_question`을 싣는다: `{문항 번호: {"type", "hit": bool, "all": bool, "coverage": float, "threads": int}}`(표의 문항은 표 번호를 문자열로). 답변 평가의 문항별 결과와 번호로 맞대어 "검색에서 놓쳤는가, 찾고도 잇지 못했는가"를 가르는 데 쓴다. 표에는 저장하지 않는다.
- 검색 마이그레이션 8: `search_eval_run`에 `extra TEXT NOT NULL DEFAULT '{}'`.
- `mailmgr search eval [--data-dir D] [--import-sample 배포본 | --qa-file F ...] [--mode hybrid|keyword|vector] [--rewrite] [--rerank] [--json 파일]`: `--import-sample`은 `import_sample_questions`로 표를 채운 뒤 표의 문항을, `--qa-file`은 그 파일의 문항만(이어 묻기 제외) 평가한다. 둘을 함께 주면 거부한다. 검색 모델을 예열한 뒤 한 번 돌리고 화면에는 숫자만 낸다. `--json` 파일에는 숫자와 `per_question`(문항 번호와 숫자·참거짓만)을 쓴다. 기본은 질의 변환과 리랭커를 끈다. 공통 `--config-dir`을 받고 실행 잠금을 잡는다.
- `tests/perf/test_search_scale.py`(옵트인: `MAILMGR_TEST_SCALE=1`, `MAILMGR_TEST_EMBED=1`, `MAILMGR_SCALE_SAMPLE=<샘플 데이터 폴더>`): 샘플 데이터 폴더 사본에 합성 메일 `MAILMGR_SCALE_COUNT`통(기본 50000, `tests/perf/synthetic.py`의 `SyntheticMailbox`)을 모델 해석 없이 더해 색인하고, 검색 평가를 한 번 돌려 지표와 색인 시간을 `MAILMGR_SCALE_RESULT`에 쓴다.
  - 합성 메일은 기존 규모 시험(`tests/perf/test_scale.py`)의 방식으로 넣고 검색 대상(등재)이 되게 한다. 임베딩은 실제 모델로 한다(가짜 임베딩으로는 검색 지표가 뜻이 없다).
  - 문항은 그 데이터 폴더의 `search_eval_question`을 쓴다(먼저 `search eval --import-sample`로 채운 것). 원본 데이터 폴더는 고치지 않는다.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 지표 함수와 `metrics`
- [x] 마이그레이션, `run_evaluation`·`recent_results`
- [x] CLI `search eval`
- [x] 규모 시험(옵트인, 작성만. 실제 실행은 T4)
- [x] 검증 명령 통과 후 커밋

**시험**

```python
def test_all_recall_and_coverage():
    assert all_recall_at_k([5, 9, 7], [9, 7]) == 1.0
    assert all_recall_at_k([5, 9], [9, 7]) == 0.0
    assert coverage_at_k([5, 9], [9, 7]) == 0.5
    assert recall_at_k([5, 9], [9, 7]) == 1.0  # 기존 지표는 그대로다
```

- `test_metrics_reports_multi_and_cross_thread_subsets`
- `test_run_evaluation_stores_extra_and_recent_results_returns_it`
- `test_run_evaluation_with_given_questions_does_not_touch_question_table`
- `test_migration_adds_extra_with_default_for_old_rows`
- `test_search_eval_cli_prints_numbers_only_and_writes_json`
- `test_search_eval_cli_rejects_import_sample_with_qa_file`
- `test_search_eval_cli_refuses_while_another_run_holds_lock`

**수용 기준**: 기존 `recall_at_10`·`mrr` 값이 바뀌지 않는다. 검색 품질 화면과 API는 새 키가 더해질 뿐 그대로 동작한다.

**검증**: `uv run pytest tests/features/search tests/test_search_eval_cli.py`와 전체 검증 명령.

## T3. 평가 자료

선행: 없음. 조정자가 만들고 사용자가 검토한다(확인 지점 2). 모두 샘플 배포본 폴더에 두고 커밋하지 않는다.

- [x] `subset_hard32.json`: 설계 문서에 적힌 32개 번호를 샘플 QA에서 뽑는다(같은 형식).
- [x] `ext_qa_v1.json`: 새 유형 20문항. 샘플 QA와 같은 형식(`id`, `type`, `question`, `answer`, `must_contain`, `evidence[].message_id`)이다. 번호는 `EXT-RC-01`~`10`(`reply_context`), `EXT-TS-01`~`10`(`thread_state`)이다.
  - `reply_context`: 새 본문만으로는 답할 수 없고 회신 대상 메일을 알아야 답이 되는 회신에서 고른다. 근거에 회신과 회신 대상 메일을 모두 적는다.
  - `thread_state`: 미결 스레드 3개를 포함한다. 건이 끝났는지, 남은 요청이 무엇인지를 묻는다.
  - `must_contain`은 원문에 있는 낱말로 적는다.
- [x] `thread_cards_gold_v1.json`: `{"version": 1, "cards": [...], "states": {...}}`.
  - `cards`(30개): `thread`(정답 자료의 스레드 번호), `state`(`open`·`resolved`), `roles`(`{메시지 번호: 역할}`), `decisions`·`changes`(`[{"text", "message_id"}]`), `action_items`(`[{"text", "owner", "due", "message_id", "state"}]`), `hard`(조정자가 판단이 어려웠던 카드 표시).
  - 고르는 법: 미결 3개 전부, 5통 이상 스레드 10개, 고정 문항 중 한 스레드 안에서 잇는 문항의 스레드, 나머지는 무작위(시드 1).
  - `states`: 정답 자료의 93개 스레드 전부의 진행 상태(`{스레드 번호: "open" | "resolved"}`).
  - 결과 항목(`results`)의 정답은 만들지 않는다(설계).
- [x] `lineage_gold_v1.json`: `{"version": 1, "families": [{"name", "versions": [sha256, ...]}]}`. 정답 문서 목록(67개)에서 판이 2개 이상인 묶음만, 오래된 판부터 적는다.
- [x] 사용자 검토: 문항 20개 전부, 정답 카드는 미결 3개와 `hard` 표시 카드를 먼저 보고 나머지는 표본으로 본다. 검토 뒤 고정한다.

**수용 기준**: 문항 파일 둘은 `load_qa_file`로 읽힌다(T4의 실행이 확인한다). 계보 정답은 T5의 샘플 시험이, 정답 카드는 T11의 형식 검사 시험(`test_gold_files_well_formed`)이 읽는다.

## T4. 기준선 측정

선행: T1, T2, T3. 조정자가 맡는다. 사용자 확인 지점 2.

- [x] T1·T2만 더한 통합 브랜치(P2 최종 동작)로 샘플 사본을 처음부터 구축한다(`data-base`, `config-base`). 이미지·첨부·메일 해석까지 끝낸다. 해석 호출 수와 시간 합을 `ai_run`에서 뽑아 적는다(2a·2b의 시간 비교 기준).
- [x] 검색 지표: 측정 규칙의 `search eval` 두 명령. 96문항의 Recall@10·MRR·`all_recall_at_10`·`coverage_at_10`, 근거 2통 이상(32)·여러 스레드(23) 문항의 값, 새 유형의 유형별 값.
- [x] 답변 평가: 측정 규칙의 `qa eval` 명령(110문항, 3회).
- [ ] 기준 모델 기준선: 같은 `data-base`에 설정 폴더 `config-base-ref`(질문 일곱 단계를 `nvidia/nemotron-3.5-super-vl`로, 채점은 로컬)를 주어 `qa eval`을 110문항 3회 돌린다(`--report <자리>/qa-base-ref.jsonl`). 사용자가 지시한 때에 수동으로 돌린다. 이 값은 P2의 기준 모델 기준선도 겸한다.
- [x] 고정 32문항을 `qa-base.repeat.json`의 문항별 결과에서 다시 센다. 설계의 묶음(문서 계보 6, 한 스레드 안 6, 여러 스레드 7, 개체 6, 읽기 7)별 3회 평균을 적는다.
- [x] 여러 스레드에 걸친 23문항을 "근거를 10위 안에서 모두 찾았는가"(`all_recall_at_10`)와 "답을 맞혔는가"로 나눠 센다. 검색에서 놓치는 문항과 찾고도 잇지 못하는 문항의 수가 이후 단계의 순서를 정한다.
- [x] 필수 검사(출처 없는 사실 단위, 다시 검색 2회 초과)가 0건인지 확인한다.
- [ ] 규모 기준선: `tests/perf/test_search_scale.py`를 한 번 돌린다(합성 5만 통, 모델 해석 없음).
- [ ] 결과를 진행 기록에 표로 적고 사용자에게 보고한다. 순서를 다시 확인한다.
- [ ] 스레드를 넘는 문항(여러 스레드 7, 개체 6)이 가장 큰 덩어리로 남았으면, 개체 카드와 건 타임라인의 설계(별도 설계 문서)를 2b와 나란히 시작할지 사용자와 정한다.

**수용 기준**: 이후 모든 통과 기준의 "기준선" 값이 진행 기록에 있다.

## T5. 문서 계보

선행: T4. 설계: [문서 계보](../design-docs/ingest-structuring-design.md#문서-계보).

**파일**: 만듦 `src/mailmgr/features/attachments/domain/lineage.py`, `src/mailmgr/features/attachments/lineage.py`, `tests/features/attachments/test_lineage_rules.py`, `tests/features/attachments/test_lineage_job.py`. 고침 `src/mailmgr/features/attachments/schema.py`(첨부 마이그레이션 4), `src/mailmgr/features/attachments/qa_read.py`, `src/mailmgr/app/assembly.py`, `src/mailmgr/app/build/worker.py`(`PIPELINE`), `web/src/build.tsx`·`web/src/health.tsx`(단계 이름 "문서 계보"), 단계 목록을 고정한 시험(`tests/test_pipeline_waves.py`, `tests/test_build_progress.py`, `tests/features/ingestion/test_waves.py`).

**내놓는 것**

- `lineage.split_name(filename: str) -> NameParts`. `NameParts(stem: str, label: str, ext_group: str)`. 확장자 묶음은 `doc`(doc·docx), `xls`(xls·xlsx·xlsm), `ppt`(ppt·pptx), 그 밖은 소문자 확장자다. `label`은 떼어 낸 판 표시를 공백으로 이은 글이다.
- `lineage.FileFact`(frozen): `blob_hash`, `stem`, `label`, `ext_group`, `threads: frozenset[int]`, `first_mail_id`, `first_sent_at`, `first_sender`, `words: frozenset[str] | None`(뽑은 텍스트의 낱말 집합. 텍스트가 없으면 `None`).
- `lineage.families(files: Sequence[FileFact]) -> list[Family]`. `Family(stem, ext_group, versions: tuple[Version, ...])`, `Version(blob_hash, label, ordinal, first_mail_id, first_sent_at, is_latest)`. `ordinal`은 1부터, 판이 2개 이상인 계보만 낸다. `JACCARD = 0.5`.
- 표: `doc_family(id, stem, ext_group, name)`, `doc_version(blob_hash PRIMARY KEY, family_id → doc_family ON DELETE CASCADE, label, ordinal, first_mail_id, first_sent_at, is_latest)`. `name`은 최신판의 파일 이름이다.
- 작업 `LINEAGE = "attachments.lineage"`, `LineageJob(mail_state)`. `PIPELINE`에서 `attachments.office` 다음이다(물결에도 들어간다). 한 묶음에서 전체를 다시 계산해 바뀐 행만 고치고 끝난다. 메일별 완료 기록을 쓰지 않으므로 물결의 미완료 조건(`app/build/waves.py`)에는 넣지 않는다. 모델을 쓰지 않는다.
- 대상은 등재·기록 전용 메일의 일반 첨부다. 처음 실린 메일·시각·보낸 사람도 대상 메일 안에서 구한다. 스레드는 `thread_member.thread_id`로 가른다(전달로 생긴 파생 스레드는 번호가 달라 다른 스레드다).
- 텍스트(`attachment_text.text_md`)는 뿌리 이름과 확장자 묶음이 같은 해시가 2개 이상인 후보에 대해서만 읽는다. 실행마다 모든 첨부 텍스트를 읽지 않는다.
- 적재 표에 "문서 계보" 한 줄이 는다(화면의 단계 이름표 두 곳에 이름을 더한다).
- `attachments/qa_read.py`의 `doc_versions(conn, digest: str) -> list[sqlite3.Row]`: 그 해시가 속한 계보의 모든 판을 `ordinal` 순으로 준다(`blob_hash`, `label`, `ordinal`, `first_mail_id`, `first_sent_at`, `is_latest`). 계보가 없으면 빈 목록이다.

**단계**

- [x] 규칙 시험 작성 후 실패 확인 → `split_name`, `families`
- [x] 작업 시험 작성 후 실패 확인 → 마이그레이션, `LineageJob`, 읽기 함수
- [x] 작업 등록과 단계 이름
- [x] 검증 명령 통과 후 커밋

**시험**

```python
@pytest.mark.parametrize(
    ("name", "stem", "label", "group"),
    [
        ("TF_신사옥_검토자료_v2.docx", "tf 신사옥 검토자료", "v2", "doc"),
        ("ECN_냉각팬_RevD_v3.docx", "ecn 냉각팬 revd", "v3", "doc"),
        ("도면_RevB.pdf", "도면", "revb", "pdf"),
        ("견적서(2).xlsx", "견적서", "(2)", "xls"),
        ("교육일정표_20250902.docx", "교육일정표 20250902", "", "doc"),
        ("보고서_최종_수정.pptx", "보고서", "최종 수정", "ppt"),
        ("회의록_v1.3.docx", "회의록", "v1 3", "doc"),
        ("사양서_Rev.C.pdf", "사양서", "rev c", "pdf"),
        ("보고서_v2_최종.docx", "보고서", "v2 최종", "doc"),  # 낱말 표시는 되풀이해 떼고
        ("보고서_최종_v2.docx", "보고서", "최종 v2", "doc"),  # 번호 표시는 통틀어 한 번만 뗀다
    ],
)
def test_split_name(name, stem, label, group):
    assert split_name(name) == NameParts(stem, label, group)
```

- `test_same_thread_links_same_stem_different_hash`
- `test_derived_thread_is_not_the_same_thread`: 파생 스레드에 실린 판은 내용 유사도나 판 표시로만 이어진다
- `test_jaccard_links_across_threads_and_low_jaccard_does_not`: 0.5 이상만
- `test_file_without_text_links_by_thread_or_marker_but_not_by_content`: zip, 도면처럼 텍스트가 없는 파일
- `test_marker_and_same_first_sender_links`
- `test_no_marker_same_sender_only_does_not_link`: 흔한 이름(`견적서.xlsx`)
- `test_doc_and_docx_share_group_and_other_extensions_never_link`
- `test_same_hash_in_many_mails_is_one_version`
- `test_date_is_not_a_marker`: 날짜만 다른 주간 보고는 계보가 아니다
- `test_order_by_same_kind_marker_else_first_sent_and_final_is_not_used`
- `test_single_version_family_not_returned`
- `test_nameless_attachment_is_skipped`
- `test_families_handles_30000_files_within_5_seconds`: 낱말 비교는 이름과 묶음이 같은 후보끼리만 한다
- `test_job_uses_indexed_and_record_only_mails_and_skips_images_and_body_images`
- `test_job_is_idempotent_and_writes_only_changed_rows`
- `test_job_reads_text_only_for_candidate_groups`
- `test_first_mail_is_earliest_eligible_mail`: 제외된 메일에 먼저 실렸어도 대상 메일 가운데 가장 이른 메일이 처음 실린 메일이다
- `test_family_removed_when_versions_drop_below_two`
- `test_pipeline_runs_lineage_after_office_and_build_table_shows_it`
- `test_doc_versions_returns_ordered_versions_or_empty`
- 샘플이 있을 때만: `test_lineage_matches_gold`(계보 정답과 묶음·순서가 같다. 어긋난 수를 출력한다)

**수용 기준**: 설계의 사례 표가 시험으로 고정된다. 계보 표에 모델이 만든 글이 없다. 기존 적재·물결 시험이 통과한다.

**검증**: `uv run pytest tests/features/attachments tests/test_pipeline_waves.py tests/test_build_progress.py tests/features/ingestion/test_waves.py`와 전체 검증 명령(`web` 포함).

## T6. `find_attachment`: 같은 파일 묶기와 판 표시

선행: T5. 설계: [문서 계보](../design-docs/ingest-structuring-design.md#문서-계보)의 질문 탭 부분.

**파일**: 고침 `src/mailmgr/features/qa/ports.py`, `src/mailmgr/features/qa/tools.py`, `src/mailmgr/features/qa/reader.py`, `src/mailmgr/app/qa_read.py`, `tests/features/qa/fakes.py`, `tests/features/qa/test_tools.py`, `tests/features/qa/test_read_port.py`, `tests/features/qa/test_reader.py`. 첨부의 해시는 지금 있는 읽기 함수(`features/ingestion/qa_read.py`의 `attachment_names`, `mails_with_blob`)로 얻는다. 모자라면 그 파일에 읽기 함수를 더한다.

**내놓는 것**

- `ports.FileVersion(blob_hash: str, name: str, ordinal: int, total: int, is_latest: bool, first: MailRow)`.
- `ports.AttachmentFile(blob_hash: str, name: str, first: MailRow, mails: tuple[MailRow, ...], version: FileVersion | None = None, others: tuple[FileVersion, ...] = ())`. `mails`는 찾은 메일(한도 안) 가운데 그 파일이 실린 메일이고, `first`는 대상 메일 전체에서 그 파일이 가장 먼저 실린 메일이다.
- `ports.AttachmentMatches`에 `files: tuple[AttachmentFile, ...] = ()`를 더한다. `mails`와 `match`는 그대로 둔다.
- `QaReadPort.file_versions(blob_hash: str) -> tuple[FileVersion, ...]`: 계보의 모든 판(순서대로). 처음 실린 메일이 대상 메일이 아닌 판은 뺀다.
- 도구 결과는 파일별 덩어리다. 파일마다 이름, 판(`판 2/3`, 최신이면 `최신판`), `처음 [n]`(메일 번호·날짜·보낸 사람), `다시 실림 [n], …`을 한 줄에 두고, 그 아래 `다른 판:` 줄을 5개까지 둔다. 이름이 같고 내용이 다른 파일은 다른 덩어리다. 계보가 없는 파일에는 판 글이 없다. `(비슷한 이름)` 표시는 그대로 둔다.
- 메일을 찾는 방법(부분 일치 → 키워드 → 비슷한 이름), `order`, `limit`(메일 수 한도)은 그대로다. 덩어리는 지금의 메일 순서에서 그 파일이 처음 나오는 순서로 놓는다. 최신판이라고 앞에 두지 않는다.
- `처음 [n]`은 한도와 무관하게 대상 메일 전체에서 구한다. 그 메일이 한도 밖이면 근거(메일 정보)로 따로 등록해 번호를 준다.
- 조회 조건 근거의 `conditions`에 `files`(이름, 판, 최신 여부, 처음 실린 메일 번호, 실린 메일 수. 20개까지)를 넣는다.
- 읽기 서브 에이전트의 `read_file` 결과: 최신이 아닌 판이면 `version_note`("이 파일은 판 1/3이다. 최신판은 …")를 넣는다.
- 도구 결과 한도(3,000자)를 넘으면 다른 판 줄 → 다시 실린 메일 번호 → 뒤쪽 파일 순으로 빼고 `외 N개`를 붙인다.
- `find_attachment`의 도구 설명에 "같은 파일끼리 묶고 판을 함께 보인다"를 더한다. `qa_main` 프롬프트는 고치지 않는다.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 포트 자료형과 `QaReader`(파일 묶기, `file_versions`)
- [x] 도구 출력과 조회 조건 근거, 넘칠 때 순서
- [x] `read_file`의 판 안내
- [x] 검증 명령 통과 후 커밋

**시험**

- `test_find_attachment_groups_by_hash_and_separates_same_name_different_content`
- `test_find_attachment_shows_version_latest_and_at_most_five_other_versions`
- `test_find_attachment_without_family_has_no_version_text`
- `test_find_attachment_query_evidence_carries_files_and_versions`
- `test_find_attachment_overflow_drops_other_versions_first`
- `test_find_attachment_order_is_not_changed_by_latest_version`: 순위를 올리지 않는다
- `test_first_mail_outside_limit_is_registered_and_cited_by_number`
- `test_first_mail_ignores_excluded_mails`: 대상이 아닌 메일은 처음 실린 메일이 되지 않는다
- `test_file_versions_hides_version_whose_first_mail_is_excluded`
- `test_similar_name_match_still_marked`
- `test_read_file_notes_non_latest_version_and_latest_has_no_note`

**수용 기준**: 기존 `find_attachment` 시험은 새 출력 형식에 맞춰 고치되 찾는 순서(부분 일치 → 키워드 → 비슷한 이름)와 대상 경계는 그대로다.

**검증**: `uv run pytest tests/features/qa`와 전체 검증 명령.

## T6b. 판 정보가 닿는 곳 넓히기

선행: T6, T8 문서 계보 측정(미달). 설계: [문서 계보](../design-docs/ingest-structuring-design.md#문서-계보)의 "판 정보가 닿는 곳 넓히기". 사용자 결정 2026-11-17(B안).

**파일**: 고침 `src/mailmgr/features/qa/reader.py`, `src/mailmgr/features/qa/tools.py`, 필요하면 `src/mailmgr/features/qa/ports.py`·`src/mailmgr/app/qa_read.py`, `tests/features/qa/`의 해당 시험. `qa_main` 프롬프트는 고치지 않는다.

**내놓는 것**

- `read_mail`의 `files` 항목에 판 글(계보가 있을 때만): 판 `n/m`, 최신 여부, 최신이 아니면 최신판 이름과 처음 실린 메일 번호.
- `read_file`: 최신판에도 판 글("이 파일은 판 3/3, 최신판이다"). 최신이 아닌 판의 기존 안내는 그대로.
- 검색 결과(`find_evidence`·`explore` 등)에서 첨부 조각 후보를 보일 때 파일 이름 옆에 판 글.
- 판 글은 조회 조건 근거로 등록해 번호를 준다(`find_attachment`의 `conditions.files`와 같은 항목). 근거 확인이 "최신판은 …" 주장을 확인할 수 있어야 한다.
- 순위·찾는 방법·도구 결과 한도 규칙은 그대로.

**시험**

- `test_read_mail_files_carry_version_and_latest`
- `test_read_mail_file_without_family_has_no_version`
- `test_read_file_latest_version_has_note`
- `test_search_candidate_attachment_header_shows_version`
- `test_version_text_registered_as_query_evidence_and_citable`

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 구현과 검증 명령 통과 후 커밋
- [x] 조정자: 계보 9문항 3회 다시 재기(`data-lin`), 결과 기록

**수용 기준**: 계보 9문항 3회 평균 7문항 이상(T8 기준과 같다). 미달이면 원인을 적고 보고한다.

## T7. 단계 1 측정 도구

선행: T4. 설계: [회신 문맥 줄](../design-docs/ingest-structuring-design.md#회신-문맥-줄), [생각 모드 측정](../design-docs/ingest-structuring-design.md#생각-모드-측정).

**파일**: 만듦 `poc/reply_context_index.py`, `poc/blind_pairs.py`. 제품 코드는 고치지 않는다.

**내놓는 것**

- `poc/reply_context_index.py --data-dir <사본> [--qa-file F ...] --json 파일`: 실행 중에만 메일 조각의 머리말에 `앞 메일: …` 줄을 끼워(회신 대상이 대상 메일일 때만. 그 메일의 요약, 없으면 새 본문 앞 100자) 색인을 처음부터 다시 만들고 검색 평가를 돌려 지표를 낸다. 키워드 색인과 짧은 회신 규칙은 건드리지 않는다. 기본 데이터 폴더에서는 실행을 거부한다(사본 전용).
- `poc/blind_pairs.py`:
  - `dump --data-dir D --kind summary|description --out 파일.jsonl`: 메일 요약 또는 첨부 설명을 `{"id", "context", "text"}` 줄로 쓴다(`context`는 판정에 필요한 원문 앞부분). 카드의 한 줄은 T11에서 더한다.
  - `make --a A.jsonl --b B.jsonl --n 30 --seed 1 --out 폴더`: 같은 `id`끼리 짝지어 판정지(`sheet.md`)와 열쇠(`key.json`)를 만든다.
  - `tally --sheet sheet.md --key key.json`: `{"a_better", "same", "b_better"}`를 낸다.

**단계**

- [x] 두 스크립트 작성(`ruff` 통과)
- [x] 합성 메일 데이터 폴더에서 한 번씩 돌려 출력 확인, 커밋

**수용 기준**: 스크립트를 돌린 뒤 `git status`에 제품 코드 변경이 없다. 출력에 메일 원문이 화면으로 나오지 않는다(판정지 파일에만 있다).

## T8. 단계 1 측정과 판정

선행: T5, T6, T7. 조정자가 맡는다. 사용자 확인 지점 3.

- [ ] **문서 계보**: 샘플 데이터에서 계보 정답과 비교한다(묶음·순서. 어긋난 수와 이유). 답변 평가 3회로 `attachment_version` 3문항과 `same_attachment` 6문항의 합이 평균 7문항 이상인지 본다. 미달이면 원인을 적고 보고한다.
- [ ] **회신 문맥 줄**: `poc/reply_context_index.py`로 잰다. 채택 기준은 `all_recall_at_10` 또는 `reply_context` 문항의 검색이 2문항 이상 좋아지고, Recall@10이 한 문항 넘게, MRR이 0.01 넘게 떨어지지 않는 것이다.
- [ ] **생각 모드**: 설정 폴더 `config-nothink`(`mail_interpretation`·`attachment_description`에 `thinking=False`, `max_tokens` 1024·768, 메일 해석에 `response_format="json"`)로 샘플 사본(`data-nothink`)을 처음부터 해석한다. 호출당 시간, 형식 오류율, 요약 30쌍·첨부 설명 20쌍의 눈가림 비교, 검색 지표를 낸다. 제안 기준은 형식 오류 1% 이하, 끈 쪽이 나쁘다는 판정 20% 이하, 검색 지표 유지, 호출당 시간 절반 이하다.
- [ ] **긴 입력**: `data-base`에서 첨부 설명과 메일 해석의 입력 글자 수가 단계 예산(`(num_ctx − max_tokens − 256) ÷ 1.5`자에서 프롬프트 길이를 뺀 값)을 넘는 건수를 센다(숫자만. 문맥 길이 8192와 16384 두 경우). 로컬 Ollama는 넘는 입력을 알리지 않고 자른다.
- [ ] 결과를 진행 기록에 적고 사용자에게 보고한다.
- [ ] 사용자 결정에 따라 작은 워커 작업을 낸다.
  - 생각 모드 기본값 변경: `core/llm/defaults.py`의 두 단계 값과 그 시험. 조정자는 `attachments-design.md`의 생각 모드 문장을 단계별 규칙으로 고친다.
  - 회신 문맥 줄 채택: `features/search/service.py`(`_mail_source`, `_mail_raw_hash`)와 `domain/rules.py`(`context_lines`에 앞 메일 줄). 시험은 `test_parent_line_only_when_parent_is_eligible`, `test_parent_line_uses_summary_else_first_100_chars`, `test_short_reply_and_keyword_index_unchanged`, `test_only_reply_chunks_are_reembedded_once`. 조정자는 `search-spec.md`의 머리말 문장을 고친다.
  - 긴 입력 자르기(넘는 건이 있을 때): 첨부 설명과 메일 해석의 입력을 로컬 연결에서도 단계 예산 안으로 자른다(`features/interpretation/service.py`). 시험은 `test_local_input_never_exceeds_stage_budget`. 이미 해석한 파일은 다시 해석하지 않는다.

## T9. 스레드 카드 규칙, 프롬프트, 단계 설정

선행: T4. 설계: [입력 조립](../design-docs/ingest-structuring-design.md#입력-조립), [출력 형식](../design-docs/ingest-structuring-design.md#출력-형식), [코드 검증](../design-docs/ingest-structuring-design.md#코드-검증), [단계 설정](../design-docs/ingest-structuring-design.md#단계-설정). 커밋을 A·B·C로 나눈다.

**A. 근거 문장 함수 옮기기**: `src/mailmgr/features/qa/domain/excerpt.py` → `src/mailmgr/core/markdown/excerpt.py`, `tests/features/qa/test_excerpt.py` → `tests/core/test_excerpt.py`. `features/qa/domain/ledger.py`·`grep.py`의 import를 고친다. 동작은 바꾸지 않는다.

**B. 규칙**: 만듦 `src/mailmgr/features/interpretation/domain/thread_card.py`, `tests/features/interpretation/test_thread_card_rules.py`.

```python
FORMAT = 1  # 카드 형식 판. 입력 지문에 들어간다
SUMMARY_CHARS, LINE_CHARS, TEXT_CHARS = 200, 100, 120
QUOTE_MIN, QUOTE_MAX = 8, 200
MAX_ITEMS = 4  # 종류마다
BODY_CHARS, FILE_CHARS, MAX_FILES, MAX_PEOPLE = 3000, 200, 5, 10
ROLES = ("request", "answer", "report", "decision", "notice", "forward", "ack", "other")
KINDS = ("decision", "change", "result", "action")

@dataclass(frozen=True)
class Member:
    n: int  # 스레드 안 순번(1부터, 보낸 순서)
    mail_id: int
    when: str  # "2025-09-02(화) 09:40"
    sender: str
    recipients: tuple[str, ...]
    mine: bool
    parent_n: int | None
    restored: bool
    body: str  # 서명을 떼고 이미지 표시를 지운 새 본문(자르기 전)
    source: str  # 저장된 새 본문 전체. 근거 문장을 찾는 원천
    files: tuple[tuple[str, str], ...]  # (이름과 판 표시, 설명)

@dataclass(frozen=True)
class Line:
    n: int
    line: str
    role: str

@dataclass(frozen=True)
class Item:
    kind: str
    text: str
    n: int
    quote: str
    owner: str = ""
    due: str = ""
    state: str = ""  # action만: open | done | unknown
    state_n: int | None = None
    state_quote: str = ""

@dataclass(frozen=True)
class Card:
    summary: str
    state: str  # open | resolved | unknown
    state_n: int | None
    state_quote: str
    lines: tuple[Line, ...]
    items: tuple[Item, ...]
    dropped: int

def assemble(title: str, people: Sequence[str], members: Sequence[Member], budget: int) -> tuple[str, bool]: ...
def wrap(material: str) -> str: ...  # "<자료>\n…\n</자료>" 뒤에 형식 지시 한 줄(REMINDER)을 붙인다
def check_reply(reply: str, member_count: int) -> dict[str, Any]: ...  # 재시도 사유면 ValueError
def build_card(data: Mapping[str, Any], members: Sequence[Member], people: Sequence[str]) -> Card: ...
def rule_card(members: Sequence[Member]) -> Card | None: ...
def keep_lines(new: Sequence[Line], frozen: Mapping[int, Line]) -> tuple[Line, ...]: ...
def fingerprint(members: Sequence[tuple[int, str, Sequence[Mapping[str, Any]]]]) -> str: ...
def sanitize(text: str, limit: int) -> str: ...
```

- `assemble`은 (입력 글, `truncated`)를 준다. 형식과 넘칠 때의 순서는 설계의 "입력 조립"을 따른다. `budget`은 `wrap`이 더하는 글자까지 뺀 값으로 받는다. 예산이 아무리 작아도 예외를 내지 않고 가장 많이 줄인 글을 낸다.
- 파일 줄의 이름에는 호출자가 판 표시를 붙여 넘긴다(`검토자료_v1.docx (판 1/2)`). 이 모듈은 계보 표를 모른다.
- `check_reply`는 재시도 사유(JSON 형식 오류, `summary`가 비었거나 200자 초과, `line` 100자 초과, 구성원 절반 이상의 줄 누락)에만 `ValueError`를 낸다. 게이트웨이의 `validate`로 쓴다.
- `build_card`는 예외를 내지 않고 걸러 낸다(설계 "코드 검증"의 2~6). 근거 문장은 `Member.source`에서 `find_excerpt`로 찾는다. 확장 필드가 없는 응답도 읽는다(없는 목록은 빈 목록, 없는 역할은 `other`).
- `fingerprint`는 `FORMAT`과 구성원마다의 (메일 번호, 새 본문, 파일 해석 결과)로 만든다. 모델과 프롬프트는 넣지 않는다.

**C. 단계와 프롬프트**: 만듦 `src/mailmgr/prompts/thread_card.md`, `thread_card.retry.md`, `poc/prompts/thread_card.basic.md`(기본 카드 필드만 넣은 판. T12의 비교용). 고침 `src/mailmgr/core/llm/defaults.py`, `src/mailmgr/app/build/api.py`(`STAGE_LABELS`에 "스레드 카드"), `tests/core/prompt_hashes.json`, 단계 목록을 고정한 시험(`tests/test_llm_settings.py`. 단계 수를 세는 다른 시험이 있으면 함께 고친다), `tests/test_llm_settings_browser.py`(새 단계가 화면에 보이는지).

- `thread_card`: `ollama`, `gemma4:e4b`, `max_tokens=3072`, `num_ctx=16384`, `thinking=False`, `response_format="json"`, 재시도 프롬프트.
- `image_summary`·`mail_interpretation`의 기본 `num_ctx`를 16384로 맞춘다(`attachment_description`은 입력 예산 작업에서 이미 16384). 설정 파일에 저장된 행이 옛 기본값과 모든 항목에서 같으면 새 기본값으로 올린다. `core/llm/config.py`의 첨부 설명 승격(`_upgrade_attachment_description_v8`, `core.llm` 마이그레이션 8)과 같은 방식을 두 단계로 넓힌다(DB 마이그레이션 9, YAML은 `load_stage`). 사용자가 바꾼 행은 그대로이고, 그런 PC는 문맥 길이가 어긋날 수 있어 회사 PC 확인 항목에 넣는다(T19).
- 프롬프트는 설계의 출력 형식(JSON 예시)과 "프롬프트 작성 규칙"을 따른다. 예시 스레드는 지어낸 것으로 쓰고 샘플의 낱말을 넣지 않는다.

**단계**

- [x] A: 옮기고 qa 시험 통과 확인, 커밋
- [x] B: 시험 작성 후 실패 확인 → 조립 → 응답 검사와 카드 만들기 → 규칙 카드·한 줄 고정·지문, 커밋
- [x] C: 단계 시험 작성 후 실패 확인 → 기본값과 프롬프트, 커밋

**시험**

```python
def test_item_without_verbatim_quote_is_dropped_and_counted():
    members = [member(1, source="납기는 9월 12일로 확정합니다. 금형 수정은 다음 주에 진행합니다.")]
    data = reply(decisions=[
        {"text": "납기 9/12 확정", "n": 1, "quote": "납기는 9월 12일로 확정합니다"},
        {"text": "단가 인하 합의", "n": 1, "quote": "단가는 3% 인하하기로 합의했습니다"},
    ])
    card = build_card(data, members, people=["이서준"])
    assert [item.text for item in card.items] == ["납기 9/12 확정"]
    assert card.dropped == 1
```

- `test_check_reply_raises_only_for_retry_reasons`
- `test_open_state_without_verified_basis_becomes_unknown`, `test_resolved_keeps_state_without_basis`
- `test_done_action_needs_verified_state_quote_else_unknown`
- `test_owner_kept_only_when_it_matches_participant`
- `test_lists_capped_at_four_and_quote_length_8_to_200`
- `test_unknown_role_becomes_other_and_missing_extended_fields_are_empty`
- `test_line_with_unknown_or_duplicate_member_number_is_dropped`
- `test_sanitize_strips_control_chars_html_and_markdown_links_and_images`
- `test_quote_is_searched_in_full_stored_body_not_in_truncated_input`
- `test_assemble_header_shows_date_weekday_sender_recipients_mine_parent_restored_files`
- `test_assemble_overflow_shrinks_in_design_order_and_flags_truncated`
- `test_assemble_never_exceeds_budget`: 100통 스레드, 수만 자 메일, 본문 없는 메일, 파일 5개 초과
- `test_assemble_with_tiny_budget_still_returns_text_and_flags_truncated`
- `test_wrap_puts_format_reminder_after_material`
- `test_rule_card_for_single_short_mail_without_files`
- `test_rule_card_is_none_for_long_body_or_files_or_two_members`
- `test_keep_lines_freezes_existing_lines_and_takes_new_ones`
- `test_fingerprint_changes_with_body_files_or_format_only`
- `test_default_thread_card_stage_and_aligned_num_ctx`, `test_saved_stage_num_ctx_is_kept`, `test_stored_default_rows_of_interpretation_stages_upgraded_to_16384`
- `test_llm_tab_lists_thread_card_stage`(브라우저)

**수용 기준**: A 뒤에 qa 시험이 그대로 통과하고 `lint-imports`가 통과한다. B의 함수는 입출력 없이 돈다.

**검증**: `uv run pytest tests/core tests/features/qa tests/features/interpretation tests/test_llm_settings.py tests/test_llm_settings_browser.py`와 전체 검증 명령.

## T10. 스레드 카드 만들기, 저장, 문서

선행: T9, T5(입력의 판 표시가 계보 표를 읽는다). 설계: [대상과 구성원](../design-docs/ingest-structuring-design.md#대상과-구성원), [언제 만드는가](../design-docs/ingest-structuring-design.md#언제-만드는가), [저장](../design-docs/ingest-structuring-design.md#저장), [문서와 이벤트](../design-docs/ingest-structuring-design.md#문서와-이벤트).

**파일**

- 만듦: `src/mailmgr/features/interpretation/thread_cards.py`, `tests/features/interpretation/test_thread_cards.py`, `tests/features/interpretation/test_thread_card_okf.py`.
- 고침(해석): `src/mailmgr/core/events/__init__.py`, `src/mailmgr/features/interpretation/schema.py`(해석 마이그레이션 4), `recent.py`, `okf.py`.
- 고침(연결): `src/mailmgr/features/ingestion/okf.py`(스레드 문서의 카드 링크, `thread.interpreted` 구독), `src/mailmgr/app/assembly.py`(작업 등록, 내 주소, 카드 문서 확인), `src/mailmgr/app/interpretation.py`(남은 양), `src/mailmgr/app/build/api.py`(실패 재시도 단계, 실패 항목 이름), `src/mailmgr/app/qa_read.py`(`okf_read`가 카드 문서를 거절), `web/src/build.tsx`·`web/src/health.tsx`(단계 이름 "스레드 카드").
- 고침(시험): `tests/features/interpretation/test_recent.py`, `test_migration.py`, `tests/features/ingestion/test_okf.py`, `tests/features/qa/test_read_port.py`, `tests/test_build_retry.py`, `tests/test_interpretation_window_api.py`, `tests/perf/test_regressions.py`.

**내놓는 것**

- 이벤트 `THREAD_INTERPRETED = "thread.interpreted"`(payload `{"thread_id": int}`). payload에 `mail_id`를 넣지 않는다. 메일별 판 기록 트리거(`event_mail_revision_insert`)가 `mail_id`를 보고 그 메일의 색인·문서 작업을 다시 깨우기 때문이다.
- 표(해석 마이그레이션 4). 설계의 열에 `failed_hash`를 더한다(다시 만들기가 실패한 입력의 지문. 옛 카드를 남긴 채 그 입력을 다시 고르지 않으려는 것이다).
  - `thread_card(thread_id PRIMARY KEY → thread ON DELETE CASCADE, status, method, summary, state, state_mail_id, state_quote, input_hash, failed_hash, format, mail_count, truncated, dropped, model, ai_run_id, created_at)`
  - `thread_card_mail(thread_id → thread_card ON DELETE CASCADE, mail_id, line, role, body_hash, PRIMARY KEY (thread_id, mail_id))`
  - `thread_card_item(thread_id → thread_card ON DELETE CASCADE, seq, kind, text, owner, due, mail_id, quote, item_state, state_mail_id, state_quote, PRIMARY KEY (thread_id, seq))`
  - 메일 번호 열에는 `mail` 참조를 걸지 않는다. 메일이 지워진 뒤 삭제 이벤트가 올 때 그 행으로 스레드를 찾기 때문이다.
  - 삭제: `mail.purged` 이벤트가 기록될 때 같은 트랜잭션에서 그 메일이 구성원인 스레드의 카드를 지운다(`event` 표의 `AFTER INSERT` 트리거. 질문 대화의 `qa_purge_conversation`과 같은 방식). 복원된 메일이 실제 메일로 대체된 경우(`restored_replaced`)에도 지운다.
- `thread_cards.py`:
  - `THREAD_STAGE = "thread_card"`, `CARDS = "interpretation.thread_cards"`(재시도 작업의 종류이자 실패 기록의 단계 이름. 항목은 `thread:{번호}`).
  - `ThreadInput`(frozen): `thread_id`, `title`, `people: tuple[str, ...]`, `members: tuple[Member, ...]`, `input_hash`.
  - `thread_input(conn, thread_id, state: MailState, owners: Collection[str]) -> ThreadInput | None`: 구성원은 그 스레드의 등재 메일(복원된 메일 포함, 보낸 순서)이다. 등재 구성원이 없거나 구성원의 파일 해석이 아직 없으면 `None`이다.
    - 본문은 `mail_input`과 같은 규칙(서명 떼기, 이미지 표시 지우기)으로 만들고, 근거 문장을 찾을 원천(`Member.source`)은 저장된 새 본문 전체다.
    - 파일은 새 본문에 놓인 이미지와 일반 첨부다. 설명은 이미지면 이미지 요약(없으면 이미지 설명), 첨부면 첨부 설명이다.
    - 파일 이름의 판 표시(`(판 1/2)`)는 `doc_version`에서 읽는다(계보가 없으면 붙이지 않는다). 판 표시는 지문에 넣지 않는다. 다른 스레드에 새 판이 실렸다고 이 스레드의 카드를 다시 만들지 않으려는 것이다.
  - `pending_threads(conn, state, owners) -> list[int]`: 등재 구성원이 있고 카드가 없거나 지문이 달라진 스레드. `failed_hash`와 같은 입력은 고르지 않는다.
  - `CardMaker`(`service._OutsideCalls`를 쓴다): `process_item(ctx, value: ThreadInput) -> None`.
    - 규칙 카드는 모델 없이 만든다. 그 밖은 `thread_card` 단계를 부른다. 모델 호출과 GPU 자리 대기는 메일 해석처럼 `OutsideWork`를 거쳐 쓰기 트랜잭션 밖에서 한다.
    - 입력 예산은 `gateway.input_chars("thread_card")`에서 시스템·재시도 프롬프트와 `wrap`이 더하는 글자 수를 뺀 값이다. 게이트웨이의 `fit`으로도 `assemble`을 넘겨 사내 연결의 더 짧은 한도에 맞춘다. `truncated`는 실제로 보낸 입력 기준이다.
    - 성공: `build_card` → 본문 해시가 같은 구성원의 옛 한 줄·역할 유지(`keep_lines`) → 저장 → `thread.interpreted` 발행 → 실패 기록 해결.
    - 실패(재시도를 다 쓴 형식 오류 등): 옛 카드가 없으면 `status='failed'` 행을 남기고, 있으면 옛 카드를 둔 채 `failed_hash`만 적는다. 실패 기록을 남긴다(`CARDS`, `thread:{번호}`). `LlmUnavailable`은 실패로 적지 않고 그대로 올린다(메일 해석과 같다).
  - `ThreadCardsJob`(종류 `CARDS`): 실패 재시도용 작업이다. `retry_failed`이면 실패한 카드(`status='failed'` 또는 `failed_hash`가 있는 카드)만 표시를 지우고 다시 만든다. 그 밖에는 대기 중인 스레드를 만든다. 해석 시간대를 보지 않는다(기존 `interpretation.files`·`interpretation.mails` 작업과 같다).
  - `stale_mails(conn, thread_id, state) -> int`: 카드 이후에 생긴 구성원 수.
- `RecentJob`:
  - 새 인자 `owners: Callable[[sqlite3.Connection], Collection[str]]`(내 주소. `app/assembly.py`가 `owner_identity`의 주소를 넘긴다).
  - **고르기**: 일이 남은 스레드를 고른다. 대기 메일(지금의 `pending_mails` 조건)이 있는 스레드와 카드가 대기인 스레드다. 스레드의 가장 최근 대상 메일 시각이 늦은 것부터, 같으면 번호가 큰 것부터다. 커서는 새 키 `after_thread`를 쓰고 예전 `after`는 무시한다.
  - **묶음**: 대상 메일 합계가 `batch_size`에 이를 때까지 스레드를 담는다. 첫 스레드는 크기와 무관하게 담고, 스레드를 쪼개지 않는다. 묶음 안의 순서는 구성원의 파일 해석 → 스레드 카드 → 메일 단계다.
  - **한 항목씩 커밋**: `batch_size == 1`(제품 설정)이면 한 번의 호출이 파일 하나, 카드 하나, 메일 하나 가운데 하나만 처리하고 돌아간다. 지금 파일마다 돌아가는 방식을 카드와 메일로 넓힌 것이다. 멈춤과 GPU 양보의 경계가 된다.
  - 시간대 확인은 항목마다 한다(카드의 키는 `("card", 스레드 번호)`). 카드 입력은 `outside.remember`로 고정해, 밖에서 모델을 부른 뒤 다시 도는 시도가 같은 입력을 쓰게 한다.
  - LLM 연결이 없으면 규칙 카드만 만든다. 등재 메일이 없는 스레드는 카드 없이 메일 단계만 한다. 카드가 있는데 등재 구성원이 모두 없어진 스레드는 카드를 지운다(모델 호출 없음).
  - **남은 양**: 일이 남은 스레드의 대상 메일(등재·기록 전용, 복원 제외) 수다. `processed_mails`도 같은 단위(일을 끝낸 스레드의 대상 메일 수)로 세어, 카드만 만드는 밤에도 화면의 남은 양과 예상 일수(`app/interpretation.py`의 `backlog`)가 맞게 한다.
  - 실행이 끝날 때 카드 문서도 메일 해석 문서처럼 정리(`prune`)하고, 문서가 없는 카드는 모델 호출 없이 다시 쓴다. 정리로 문서를 지운 스레드에도 `thread.interpreted`를 발행해 스레드 문서가 링크를 떼게 한다.
- 문서: `okf.py`의 `ThreadCardWriter`(`relative`, `exists`, `render`, `prune`, `indexes`)가 `okf/ai/threads/t-{번호:06d}.md`를 쓴다. 요약, 진행 상태와 근거, 메일별 한 줄 표, 항목과 근거 문장, 근거 메일 링크를 담는다. 형식과 탐색 목록은 `mail-markdown-design.md`(작업 전 문서)를 따른다.
  - 카드가 지워졌거나(완전 삭제, 사라진 스레드 번호) 구성원이 모두 대상에서 빠진 스레드의 문서는 메일 해석 문서와 같은 시점(다음 해석 실행의 `prune`)에 지워진다.
  - `okf/ai/index.md`는 지금 `InterpretationWriter.indexes()`가 쓴다. 카드 문서 목록(`ai/threads/index.md`)의 링크를 그 문서에 더하되, 두 작성기가 같은 파일을 번갈아 덮어쓰지 않게 한 곳에서 쓴다.
- 스레드 문서: 정규화층 스레드 문서(`okf/threads/t-*.md`)에는 카드 문서 링크 한 줄만 단다. `OkfWriter`와 `OkfRenderJob`에 확인 콜백 `thread_card_exists`를 더하고(`interpretation_exists` 선례. `app/assembly.py`가 카드 행과 문서 파일이 있는지 보는 함수를 넘긴다), `OkfRenderJob.TYPES`에 `THREAD_INTERPRETED`를 더해 그 이벤트의 스레드 문서를 다시 쓴다. 이미 없는 스레드 번호의 이벤트는 건너뛴다.
- 질문 에이전트: `okf_read`는 `ai/threads/` 아래 문서를 거절한다(`app/qa_read.py`). 카드는 단계 3 전까지 질문 탭에 닿지 않는다(설계 "문서와 이벤트").
- 실패 재시도(`app/build/api.py`): 해석 단계의 재시도 묶음을 `interpretation.files` → `interpretation.thread_cards` → `interpretation.mails` 순서로 만든다. 단계 집계에 `CARDS`를 더하고, 실패 항목 목록에서 `thread:{번호}`는 스레드 제목으로 보인다. `app/assembly.py`에 `CARDS` 작업을 등록한다.

**미리 확인한 것**: 다시 정규화해도 스레드를 시작한 메일이 같으면 스레드 번호가 유지된다(그 메일이 예전에 속했던 번호를 다시 쓴다). 스레드를 시작하는 메일이 바뀌면(더 오래된 원본이 나중에 들어오거나 복원된 메일이 실제 메일로 대체될 때) 번호가 바뀐다. 사라진 번호의 카드는 `ON DELETE CASCADE`로 지워지고 새 번호로 처음부터 다시 만들어진다.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 이벤트, 마이그레이션(표와 삭제 트리거)
- [x] `thread_input`·`pending_threads`·`CardMaker`
- [x] `RecentJob`의 스레드 단위 고르기, 한 항목씩 커밋, 남은 양
- [x] 재시도 작업(`ThreadCardsJob`)과 적재 화면 연결
- [x] 스레드 카드 문서, 스레드 문서의 링크와 이벤트 구독
- [x] 옵트인 로컬 모델 시험
- [x] 검증 명령 통과(단계마다 커밋)

**시험**

- `test_card_created_for_thread_with_indexed_mail_and_event_published`
- `test_thread_event_has_no_mail_id_and_does_not_reindex_mails`
- `test_members_are_indexed_mails_including_restored_in_sent_order`: 기록 전용·제외 메일은 구성원이 아니다
- `test_input_uses_image_summary_and_attachment_description_and_skips_quoted_only_images`
- `test_version_label_is_in_input_and_not_in_fingerprint`
- `test_remote_limit_shrinks_input_through_fit_and_truncated_reflects_sent_input`
- `test_rule_card_makes_no_llm_call`, `test_no_gateway_makes_only_rule_cards`
- `test_recent_order_is_files_then_card_then_mail_stage`
- `test_recent_selects_threads_by_latest_mail_and_never_splits_a_thread`
- `test_batch_size_one_commits_file_card_and_each_mail_separately`: 멈춤·GPU 양보 경계
- `test_thread_of_record_only_mails_gets_no_card_but_mail_stage_runs`
- `test_card_deleted_when_no_indexed_member_remains`: 모델을 부르지 않고 문서도 정리된다
- `test_same_input_is_not_regenerated_and_model_or_prompt_change_does_not_regenerate`
- `test_new_reply_regenerates_card_and_keeps_old_lines_and_roles`
- `test_member_state_change_or_changed_body_regenerates_and_changed_body_gets_new_line`
- `test_failed_regeneration_keeps_old_card_and_is_not_reselected`
- `test_first_failure_is_stored_failed_and_listed_with_thread_title`
- `test_retry_build_runs_files_then_cards_then_mails_outside_window`: 실패한 카드만 다시 만들고 실패 기록이 해결된다
- `test_window_end_stops_before_next_card_and_resume_makes_no_duplicate_call`
- `test_old_cursor_key_is_ignored_after_upgrade`
- `test_recent_does_not_reassemble_finished_threads_per_batch`: 묶음마다 모든 스레드의 입력을 다시 조립하지 않는다(`tests/perf/test_regressions.py`)
- `test_llm_unavailable_stops_without_marking_failed`
- `test_purged_member_deletes_card_in_same_transaction`: 되돌리면 카드도 돌아온다
- `test_restored_mail_replaced_by_real_mail_deletes_card`
- `test_renormalize_with_same_start_mail_keeps_thread_id_and_card`
- `test_new_start_mail_changes_thread_id_and_card_is_made_again`: 사라진 번호의 카드와 문서가 남지 않는다
- `test_stored_items_all_have_quote_found_in_member_body`
- `test_truncated_and_dropped_are_stored`
- `test_ai_run_failures_and_logs_hold_no_mail_or_card_text`
- `test_card_document_has_summary_state_lines_items_and_mail_links`
- `test_thread_document_links_card_and_normalized_documents_hold_no_card_text`
- `test_thread_document_rerendered_on_thread_interpreted_event_and_link_dropped_when_card_gone`
- `test_card_document_pruned_when_card_deleted_and_rewritten_without_llm_when_missing`
- `test_ai_index_links_card_list_and_is_stable_across_runs`: 같은 입력으로 두 번 돌려도 탐색 목록이 바뀌지 않는다
- `test_okf_read_refuses_thread_card_documents`
- `test_stale_mails_counts_members_newer_than_card`
- `test_remaining_and_backlog_count_mails_of_threads_with_pending_card`
- 옵트인: `test_local_model_makes_valid_card_for_synthetic_thread`, `test_local_model_card_ignores_instruction_in_mail`

**수용 기준**: 메일 요약과 관계 문장의 동작은 이 작업에서 바뀌지 않는다(기존 해석 시험이 그대로 통과한다). 2a가 통과 기준에 미달해 멈추기로 하면 통합 브랜치에서 T9의 B·C와 T10을 되돌린다(사용자 결정).

**검증**: `uv run pytest tests/features/interpretation tests/features/ingestion/test_okf.py tests/core/test_events.py tests/test_build_retry.py tests/test_interpretation_window_api.py tests/perf/test_regressions.py`와 전체 검증 명령(`web` 포함).

## T11. 카드 평가 도구

선행: T10(카드 표). 설계: [2a 통과 기준](../design-docs/ingest-structuring-design.md#2a-통과-기준).

**파일**: 만듦 `tests/features/interpretation/card_scoring.py`(채점 함수), `tests/features/interpretation/test_card_scoring.py`(항상 도는 시험), `tests/features/interpretation/test_card_quality.py`(옵트인 측정). 고침 `poc/blind_pairs.py`(`dump --kind card_line`: 카드의 메일별 한 줄).

**내놓는 것**

- `card_scoring.load_gold(path) -> Gold`(형식 검사 포함), `match_items(gold, got) -> tuple[int, int, int]`(맞은 수, 정답 수, 낸 수. 근거 메일이 같고 문장의 명사 Jaccard가 0.3 이상이면 맞음. 2026-11-18 T12b에서 같은 카드·같은 종류·Jaccard 0.3으로 바꿈), `state_confusion(gold, got) -> dict[str, int]`, `answer_coverage(questions, cards, *, kinds=KINDS) -> dict[str, float]`(`card_answer_coverage`: 인용할 수 있는 글만 본 값과 안내용 글까지 본 값. `kinds`로 항목 종류를 골라, 결과 항목을 넣었을 때와 뺐을 때를 따로 낸다).
- `test_card_quality.py`(옵트인: `MAILMGR_CARD_EVAL=<데이터 폴더>`, 샘플 폴더 필요, 선택 `MAILMGR_CARD_EVAL_ADJUST=<눈 보정 파일>`): 저장된 카드를 정답과 비교해 숫자만 `MAILMGR_CARD_EVAL_RESULT`에 쓴다.
  - `cards`(`llm`, `rule`, `failed`, `truncated`), `format_fail_rate`, `quote_pass_rate`, `decision`·`change`(`precision`, `recall`, `adjusted`), `state`(`open_as_open`, `open_total`, `resolved_as_open`, `resolved_total`, `unknown`), `role_accuracy`, `action`(`precision`, `recall`, `state_agreement`), `card_answer_coverage`(`citable`, `citable_without_results`, `with_guidance`, `questions`), `seconds`(단계별 `ai_run` 시간 합과 호출 수).
  - 문항은 `MAILMGR_CARD_EVAL_QA`로 준 문항 파일(기본은 샘플의 90문항과 새 유형 20문항)을 쓴다. 근거 메일이 모두 카드 구성원인 문항만 센다.
  - 정답 자료의 스레드는 그 스레드를 시작한 메일이 속한 저장소 스레드에 맞춘다.
  - 명사는 검색의 Kiwi 토크나이저로 뽑는다. 근거 문장 확인 통과율은 저장된 항목 수 ÷ (저장된 항목 수 + `dropped`)다.

**단계**

- [x] 채점 함수 시험 작성 후 실패 확인 → 구현
- [x] 옵트인 측정 시험과 형식 검사
- [x] 검증 명령 통과 후 커밋

**시험**: `test_match_items_requires_same_mail_and_noun_overlap`, `test_precision_recall_with_empty_sides`, `test_state_confusion_counts`, `test_answer_coverage_separates_citable_and_guidance_text`, `test_load_gold_rejects_unknown_role_or_state`. 샘플이 있을 때만: `test_gold_files_well_formed`(정답 카드 30개, 진행 상태 93개, 계보의 해시가 정답 문서 목록에 있음, 새 유형 문항이 유형별 10개).

**검증**: `uv run pytest tests/features/interpretation`과 전체 검증 명령.

## T12. 2a 측정과 판정

선행: T10, T11. 조정자가 맡는다. 사용자 확인 지점 4.

- [x] `data-base` 사본에 카드를 만든다(야간 빌드를 한 번 돌린다). 세 가지로 잰다: 전부 넣은 프롬프트(`data-card-full`), 기본 카드만 넣은 프롬프트(`data-card-basic`. 측정용 설정 폴더의 `prompts/thread_card.md`에 `poc/prompts/thread_card.basic.md`를 넣는다), 전부 넣은 프롬프트에 생각 모드를 켠 것(`data-card-think`. 설정 폴더의 단계 값만 바꾼다).
- [ ] 옵트인 측정 시험으로 수치를 낸다. 자동 맞춤에서 어긋난 항목은 눈으로 보정하고 보정 수를 적는다.
- [ ] 메일별 한 줄: 기존 메일 요약과 눈가림 30쌍 비교. 결과 항목: 30개를 눈으로 본다("그 스레드의 핵심 사실이다").
- [ ] 확장 필드의 영향: 전부 넣은 쪽의 기본 필드 수치(결정 정밀도·재현율, 진행 상태, 한 줄)가 기본만 넣은 쪽보다 2점 넘게 떨어지지 않는지 본다. 결과 항목은 넣었을 때 답의 재료 비율(`citable`과 `citable_without_results`의 차)이 10점 이상 오르는지 본다.
- [ ] 생각 모드: 켠 쪽과 끈 쪽의 수치와 시간을 나란히 적고 기본값을 정한다.
- [ ] 시간: 카드 호출 시간 합 + 지금 메일 해석 호출 가운데 2b에서도 남을 메일(새 본문에 놓인 이미지나 일반 첨부가 있는 메일)의 시간 합이, T4에서 잰 메일 해석 시간 합보다 길지 않은지 본다. 2b의 관계 호출은 지금 호출보다 짧으므로 위쪽 한계다. 실제 값은 T15에서 다시 잰다. T8에서 메일 해석의 생각 모드를 끄기로 했다면 그 설정의 시간 합도 함께 적는다.
- [ ] 설계의 "2a 통과 기준" 표와 대조해 진행 기록에 적는다. 확장 필드마다 남길지 뺄지를 적는다.
- [ ] 사용자에게 보고한다. 기본 카드가 미달이면 2b로 가지 않는다. 프롬프트를 고쳐 다시 재거나 단계 모델을 바꿔 재고 결과를 보인다.
- [ ] 결정을 반영한다: 빼기로 한 확장 필드는 프롬프트와 설계 문서에서 뺀다(작은 워커 작업).

## T12b. 채점 규칙 변경(T12 사용자 결정)

선행: T12의 사용자 결정(2026-11-18). 설계: [2a 통과 기준](../design-docs/ingest-structuring-design.md#2a-통과-기준). 워커가 맡는다.

**파일**: 고침 `tests/features/interpretation/card_scoring.py`, `tests/features/interpretation/test_card_scoring.py`, `tests/features/interpretation/test_card_quality.py`(결과 키 추가).

**내놓는 것**

- `matched_pairs`: 근거 메일을 맞춤 조건에서 뺀다. 같은 카드 안의 같은 종류 항목끼리 명사 Jaccard 0.3 이상이면 맞음(최대 일대일 맞춤은 그대로).
- `evaluate_cards`: 근거 메일이 그 카드의 입력(저장소 스레드 `thread_member`의 메일)에 없는 정답 항목은 분모에서 빼고, 결과에 `excluded`(`decision`·`change`·`action`별 뺀 수)를 숫자로 낸다. 역할 정확도도 입력에 없는 메일은 뺀다.
- 눈 보정 파일 형식과 그 밖의 결과 키는 그대로다.

**시험**: `test_match_items_ignores_mail_but_requires_same_card_and_kind`, `test_items_outside_card_input_are_excluded_and_counted`, 기존 `test_match_items_requires_same_mail_and_noun_overlap`은 새 규칙으로 바꾼다.

**검증**: `uv run pytest tests/features/interpretation`과 전체 검증 명령.

## T13. 2b: 관계 문장 규칙

선행: T12(2026-11-18 사용자 결정: 메일 요약은 그대로, 카드는 더하기만). 설계: [2b: 카드 반영](../design-docs/ingest-structuring-design.md#2b-카드-반영)의 관계 문장.

**파일**: 고침 `src/mailmgr/features/interpretation/schema.py`(해석 마이그레이션 5), `service.py`(`MailsJob._interpret`), `domain/rules.py`, `src/mailmgr/features/search/service.py`(관계 문장을 읽는 SQL 두 곳), `tests/features/interpretation/test_interpretation.py`·`test_migration.py`, `tests/features/search/test_index.py`.

**내놓는 것**

- 마이그레이션 5: `file_relation`에 `method TEXT NOT NULL DEFAULT 'llm'`(`llm`·`rule`)을 더한다. 기존 행은 `llm`이다.
- `rules.QUOTED_IMAGE_RELATION = "인용 부분에 다시 실린 이미지"`.
- 메일 단계(`MailsJob._interpret`):
  - 인용 부분에만 있는 이미지는 모델 입력의 파일 목록에서 빼고 규칙 문장을 `method='rule'`로 적는다. 판별은 지금 `mail_files`가 붙이는 위치 글("인용 부분의 이미지")을 상수로 뽑아 한 곳에서 한다.
  - 요약과 나머지 파일의 관계 문장은 지금처럼 모델이 만든다. 프롬프트는 바꾸지 않는다.
  - `FileRef`와 `mail_input`의 지문은 바꾸지 않는다. 지문에 `FileRef` 전체가 들어가므로 필드를 더하면 모든 메일이 다시 해석된다.
- 올린 뒤에도 기존 메일은 다시 해석하지 않는다. 기존 `file_relation` 행은 그 메일이 다시 해석될 때 새 규칙을 따른다. 측정(T15)은 처음부터 구축한 사본으로 한다.
- 검색 색인의 머리말은 `method='llm'`인 관계 문장만 쓴다.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 마이그레이션
- [x] 메일 단계의 규칙 관계 문장
- [x] 검색 머리말에서 규칙 관계 문장 빼기
- [x] 검증 명령 통과 후 커밋

**시험**

- `test_quoted_only_image_gets_rule_relation_without_model_input`
- `test_mail_with_quoted_image_and_attachment_asks_only_about_attachment`
- `test_summary_still_made_by_model_and_unchanged_for_mail_without_new_body_files`
- `test_rule_relation_is_not_in_index_header`
- `test_upgrade_does_not_reinterpret_existing_mails`: 메일 입력 지문이 그대로다
- `test_migration_keeps_existing_rows_and_defaults_method_llm`

**수용 기준**: 메일 요약을 읽는 경로(`mail_interpretation.summary`)와 그 값은 바뀌지 않는다.

**검증**: `uv run pytest tests/features/interpretation tests/features/search tests/features/viewer tests/features/qa`와 전체 검증 명령.

## T14. 2b: 스레드 계층 색인과 스레드 후보

선행: T12(2026-11-18 사용자 결정: 카드는 더하기만, 안내 몫만 색인). 설계: [2b: 카드 반영](../design-docs/ingest-structuring-design.md#2b-카드-반영)의 스레드 계층 색인, [검색 색인 생성](../design-docs/search-index-design.md#스레드-계층-색인-p3-2b).

**파일**: 만듦 `src/mailmgr/features/search/domain/threads.py`, `tests/features/search/test_thread_index.py`. 고침 `src/mailmgr/features/search/schema.py`(검색 마이그레이션 9), `service.py`, `query.py`, `evaluation.py`, `domain/query.py`, `tests/features/search/test_evaluation.py`·`test_query.py`.

**내놓는 것**

- `threads.THREAD_TOKENS = 500`, `threads.thread_vector_text(title: str, summary: str, lines: Sequence[str], count: TokenCounter) -> str`(제목, 카드 요약, 메일별 한 줄을 보낸 순서로 한 줄에 하나씩. 넘으면 오래된 메일의 줄부터 자른다. 항목은 실험 몫이라 넣지 않는다), `threads.thread_input_hash(text: str) -> str`.
- 표(검색 마이그레이션 9): `thread_index(thread_id PRIMARY KEY, input_hash, embed_model, indexed_at)`, `thread_vec`(vec0, `thread_id`, 1024차원 cosine). 글은 저장하지 않는다.
- 색인: `search.index` 실행 끝에서 대상(카드가 `done`이고 `llm`인 스레드)과 맞춘다(첨부 이름 색인의 `_sync_filenames`와 같은 방식. 임베딩은 `prepare_batch`에서 미리 한다). 지문이 같은 스레드는 다시 임베딩하지 않는다. 규칙 카드와 실패 카드는 넣지 않는다. 키워드 색인에는 넣지 않는다. `clear_index`가 두 표도 비운다.
  - 색인 실행은 야간 빌드에서 해석 다음에 돌므로 그날 만든 카드가 같은 빌드에서 색인된다. 실패 재시도로 만든 카드는 다음 색인 실행에서 들어간다.
  - `INDEX_TYPES`에는 `thread.interpreted`를 넣지 않는다. 그 집합은 메일별 완료 기록에 쓰이고, 스레드 계층 색인은 실행마다 대상과 맞추므로 이벤트가 없어도 빠지지 않는다.
  - 표가 아직 없는 저장소(마이그레이션 전)는 스레드 계층 색인 없이 색인한다(이름 색인의 `_has_filename_index` 선례).
- 검색 결과에 `threads: list[{"thread_id": int, "score": float}]`(5개까지)를 더한다. 의미 검색이 준비됐을 때만, 지금 카드가 있는 스레드만, 검색 필터를 통과하는 대상 메일이 한 통 이상 있는 스레드만 낸다. 메일 순위(`mail_ids`, `items`)는 바뀌지 않는다.
- 평가: `extra.thread_hit_at_3`(근거 메일의 스레드가 후보 상위 3개 안), `extra.thread_all_at_5`(여러 스레드 문항에서 모든 근거 스레드가 상위 5개 안).

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 벡터 텍스트 규칙, 마이그레이션
- [x] 색인 맞추기와 `clear_index`
- [x] 검색의 스레드 후보, 평가 지표
- [x] 검증 명령 통과 후 커밋

**시험**

- `test_thread_vector_text_order_and_cut_from_oldest_lines_at_500_tokens`
- `test_sync_embeds_only_changed_cards_and_removes_gone_ones`
- `test_rule_and_failed_cards_are_not_indexed`
- `test_search_returns_thread_candidates_without_changing_mail_ranking`
- `test_deleted_card_is_not_returned_before_next_index_run`
- `test_thread_candidates_respect_filters_and_excluded_mails`
- `test_keyword_only_search_has_no_thread_candidates`
- `test_clear_index_clears_thread_tables`
- `test_embedding_model_mismatch_is_rejected`
- `test_thread_metrics_hit_at_3_and_all_at_5`
- `test_store_before_migration_indexes_without_thread_index`

**수용 기준**: 스레드 계층 색인이 있을 때와 없을 때 같은 질의의 `mail_ids`가 같다.

**검증**: `uv run pytest tests/features/search`와 전체 검증 명령.

## T15. 2b 측정

선행: T13, T14. 조정자가 맡는다.

- [x] 샘플 사본을 처음부터 구축한다(`data-2b`).
- [x] 검색 지표: Recall@10이 기준선보다 한 문항 넘게 떨어지지 않고(출발값 0.968 이상) MRR이 0.01 넘게 떨어지지 않는다(출발값 0.795 이상). `all_recall_at_10`이 기준선보다 나쁘지 않다. `thread_hit_at_3`·`thread_all_at_5`를 적는다.
- [x] 답변 평가(110문항, 3회 → 2026-11-18 사용자 결정으로 1회): 전체 90문항의 3회 평균이 기준선보다 한 문항 넘게 떨어지지 않는다. 필수 검사 0건을 확인한다.
- [x] 시간과 호출 수: 메일 해석과 카드 호출 시간의 합을 T4의 메일 해석(생각 켬)과 비교한다(2026-11-18 결정 뒤 메일 요약은 그대로라 호출 수는 카드만큼 는다).
- [x] 회신 문맥 줄을 채택했다면 다시 잰다. 효과가 없어졌으면 뺀다. (T8에서 채택하지 않아 해당 없음)
- [x] 올리는 경로: `data-base` 사본(P3 이전 동작으로 구축한 저장소)에 2b 코드로 야간 빌드를 한 번 돌린다(`data-2b-upgrade`). 만든 카드 수, 다시 해석한 메일 수(0이어야 한다), 다시 색인한 메일 수, 스레드 계층 색인 수, 카드 단계와 색인 단계의 시간을 적는다. 검색 지표가 `data-2b`와 한 문항 넘게 다르면 원인을 적는다(기존 관계 문장 행을 그대로 두기로 한 결정의 확인이다). 회사 PC의 첫 야간 실행 시간을 어림하는 값이다.
- [x] 진행 기록에 표로 적는다. 미달이면 원인과 함께 보고한다.

## T16a. 답변 평가: 요약·정리 문항 채점

선행: 샘플 v1.1.0. 설계: [요약·정리 문항 채점](../design-docs/agent-qa-design.md#요약정리-문항-채점-p3-2026-11-19). 워커가 맡는다. 단계 3(카드 우선 질의)이 겨냥하는 질문이라 T17 전에 T16의 확인 세트 측정에서 처음 잰다.

**파일**: 고침 `src/mailmgr/features/qa/evaluation.py`(문항 읽기, 답 나누기, 글자 일치, 판정 호출, 지표·집계, 다시 채점), `src/mailmgr/app/cli.py`(요약 줄), 필요하면 `src/mailmgr/app/qa.py`. 만듦 `src/mailmgr/prompts/qa_eval_summary_judge.md`, 고침 `tests/core/prompt_hashes.json`. 시험 `tests/features/qa/test_summary_scoring.py`(새), 기존 답변 평가 시험 조정.

**시험**: 문항 형식 검사(요점 없음·필수 요점 없음·키워드 없음 거부), 사실 단위 나누기(칸 이름 줄 빼기, 한 줄의 링크 묶음 여러 개), 글자 일치만으로 다 다루면 판정 호출 없음, 판정 응답 검사(빠진 번호·범위 밖 줄 → 판정 실패), 합격 경계(0.8, 틀린 요점 1개), 요점 출처 일치, 요약 문항이 판정 정확 분모에 들지 않음, `--repeat` 집계, 다시 채점이 요약 줄을 `--qa-file`로 다시 채점, 외부 채점 대체 규칙 공유. 모두 가짜 게이트웨이.

**검증**: `uv run pytest tests/features/qa tests/test_qa_eval_cli.py tests/test_qa_judge.py`와 전체 검증 명령.

## T16. 단계 3 상세 설계

선행: T15. 조정자가 맡는다. 사용자 확인 지점 5.

- [x] 카드 실험 몫(항목·진행 상태)을 다시 잰다. [샘플 v1.1.0](2026-11-18-sample-v1-1.md) 확인 세트로 함께 쟀다(진행 기록 2026-11-19).
- [x] T12·T15의 수치(카드 품질, `card_answer_coverage`, 스레드 후보 지표)로 [질문 탭 설계](../design-docs/agent-qa-design.md)에 상세 설계를 쓴다.
  - `thread_status`의 출력 형식과 넘칠 때 빼는 순서, 카드 항목의 근거 등록 → [스레드 상태](../design-docs/agent-qa-design.md#스레드-상태-thread_status)
  - 근거 찾기가 스레드 후보를 쓰는 방법(결과 끝 `다른 스레드 후보` 3개), 관련 스레드에 "내용이 비슷한 스레드" 2개를 더함
  - `qa_main` 프롬프트에 더할 문장: [요약·정리 질문](../design-docs/agent-qa-design.md#요약정리-질문-p3-단계-3-2026-11-19-확인-지점-5)의 도구 순서와 칸 형식(측정 규칙대로 3회 잰다)
  - 읽기 서브 에이전트의 문서 읽기(`okf_read`)는 카드 문서를 계속 닫아 둔다(T10 그대로. 카드 내용은 `thread_status`로만 들어간다)
- [x] 진행 상태 표시 안을 수치와 함께 사용자에게 올렸다. **결정(2026-11-19): 보이지 않음**, 요청 항목의 원문 근거만. [질문 탭 명세](../product-specs/agent-qa-spec.md) 반영.
- [x] 이 계획의 T17에서 "T16에서 정한다"로 남긴 곳을 채운다. 확인 세트에서 드러난 인용만 있는 전달의 검색 실패는 T17b로 더했다(사용자 결정 "이번에 고침").
- [x] 측정 규칙 변경(사용자 결정 2026-11-19, 아래 "측정 규칙"에 반영): 프롬프트 조정의 3회 측정은 v1.1.0 개발 세트, 단계 판정(T18)은 v1.0.0 110문항 3회와 v1.1.0 검증 세트 1회를 함께 본다.

## T17. 단계 3: 카드 우선 질의

선행: T16. 설계: [단계 3](../design-docs/ingest-structuring-design.md#단계-3-카드-우선-질의)과 T16의 상세 설계.

워커가 코드(카드 표시·스레드 후보·내용이 비슷한 스레드)를 맡고, 프롬프트(`qa_main.md`의 요약·정리 질문 문장)는 같은 워커가 쓰되 병합 전 조정자가 3회 잰다(T17p).

**파일**: 고침 `src/mailmgr/features/interpretation/qa_read.py`, `src/mailmgr/features/qa/ports.py`, `src/mailmgr/features/qa/tools.py`(`thread_status` 출력·크기·장부), `src/mailmgr/features/qa/evidence.py`(스레드 후보 묶음), 검색 포트(`QaSearchPort`와 `app/` 어댑터: 스레드 후보와 스레드 벡터 이웃), `src/mailmgr/app/qa_read.py`, `src/mailmgr/prompts/qa_main.md`, `tests/core/prompt_hashes.json`, `tests/features/qa/fakes.py`, `tests/features/qa/test_tools.py`, `tests/features/qa/test_evidence.py`, `tests/features/qa/test_read_port.py`.

**내놓는 것**(설계: [스레드 상태](../design-docs/agent-qa-design.md#스레드-상태-thread_status), [근거 찾기](../design-docs/agent-qa-design.md#근거-찾기-evidencepy-고정-흐름) 6번, [요약·정리 질문](../design-docs/agent-qa-design.md#요약정리-질문-p3-단계-3-2026-11-19-확인-지점-5))

- `features/interpretation/qa_read.py`의 `thread_card(conn, thread_id)`와 `ports.ThreadCard`(`summary`, `lines: tuple[tuple[int, str, str], ...]`(메일 번호, 한 줄, 역할), `items: tuple[CardItem, ...]`, `stale: int`), `ports.CardItem`(`kind`, `text`, `mail_id`, `quote`, `owner`, `due`). **진행 상태 칸은 포트에 두지 않는다**(확인 지점 5: 보이지 않음).
- `QaReadPort.thread_card(thread_id: int) -> ThreadCard | None`, `ThreadStatus.card: ThreadCard | None = None`. 실패 카드는 `None`. 지금 대상이 아닌 구성원의 한 줄과 항목은 읽는 쪽(`app/qa_read.py`)에서 뺀다.
- `thread_status`: 카드 요약 줄(안내용, 낡은 카드 표시), 메일 줄의 역할·한 줄(안내용), `항목:` 묶음(항목 글은 안내용, 원문 근거 문장만 다시 대조해 `passage`로 등록·인용), 관련 스레드 (d) 내용이 비슷한 스레드 2개(`내용이 비슷함(다른 건일 수 있음)`), 설계의 넘칠 때 순서 ①~⑤.
- `find_evidence`: 결과 끝 `다른 스레드 후보:` 최대 3개(관련 후보의 스레드 제외, 마지막 메일 `meta` 등록, 카드 요약 안내용). 모델 호출을 더하지 않는다.
- `qa_main.md`: 요약·정리 질문의 도구 순서와 칸 형식 문장.

**단계**

- [x] 시험 작성 후 실패 확인
- [x] 읽기 함수와 포트 자료형, 가짜 포트
- [x] `thread_status` 출력과 근거 등록, 넘칠 때 순서, 내용이 비슷한 스레드
- [x] `find_evidence`의 스레드 후보(측정 뒤 T17c에서 뺐다)
- [x] `qa_main.md` 문장(커밋을 따로 나눈다. T17p 측정 뒤 병합) → 두 번 재어 조건 미달, **병합하지 않음**(사용자 결정 2026-11-19)
- [x] 검증 명령 통과 후 커밋

**정해진 시험**

- `test_thread_status_shows_card_summary_as_guidance_and_lines_with_roles`
- `test_card_items_are_registered_as_passages_after_reverification`: 원문과 맞지 않으면 등록하지 않고 보이지도 않는다
- `test_summary_lines_and_item_text_cannot_be_cited`: 인용할 수 있는 것은 원문 근거 문장뿐
- `test_card_state_and_item_completion_are_never_shown`(확인 지점 5)
- `test_stale_card_shows_new_mail_count`
- `test_similar_threads_are_labelled_and_never_duplicate_related_threads`
- `test_overflow_keeps_items_before_middle_mails`(①~⑤ 순서, 장부에는 남은 줄만)
- `test_thread_without_card_shows_current_output`
- `test_items_of_excluded_or_purged_members_are_never_shown`
- `test_find_evidence_appends_other_thread_candidates_without_model_calls`
- `test_thread_candidates_skip_threads_of_relevant_candidates_and_non_target_mails`

**수용 기준**: 필수 검사(출처 없는 사실 단위 0건, 다시 검색 2회 초과 0건)가 그대로 0건이다. 카드가 없는 저장소와 스레드 계층 색인이 없는 저장소에서 `thread_status`·`find_evidence`의 출력이 지금과 같다.

**검증**: `uv run pytest tests/features/qa tests/features/interpretation tests/features/search`와 전체 검증 명령.

## T17p. 단계 3 프롬프트 측정

선행: T17. 조정자가 맡는다. 측정 규칙의 "프롬프트를 바꾼 뒤"(2026-11-19 변경: v1.1.0 개발 세트).

- [x] 기준: T17 전 통합 브랜치(`4d2ce2d`)로 `data-v11`에서 개발 세트 48문항(사실 44 + 요약 4) 3회(`qa-v11-dev-base`).
- [x] T17 코드와 프롬프트 커밋을 더한 코드로 같은 3회를 잰다(색인은 그대로, T17b 전). 요약 문항은 외부 채점(설계대로 자동), 사실 문항은 로컬 채점. 판정 정확 평균이 두 문항 넘게 떨어지지 않고 요약 합격·요점 포함률이 오르면 병합한다. 개발 세트는 방향만 보므로 통과 판정은 T18에서 한다. → 조건 미달, 보류(`qa-v11-dev-t17p`).
- [x] 토큰 증가를 가르려고 T17 코드만(프롬프트 없이) 같은 3회(`qa-v11-dev-t17c`). 토큰 증가는 코드 몫(다른 스레드 후보를 따라 `explore`가 늘어남).
- [x] T17c(아래) 뒤 다시: 줄인 코드 + 고친 프롬프트로 같은 3회(`qa-v11-dev-t17c2`). 토큰 113%, 요점 포함률 37.7%로 조건 미달 → 병합하지 않음. 기준선과 비교해 판정 정확 평균이 두 문항 넘게 떨어지지 않고, 사실 문항의 질문당 입력 토큰이 기준선의 105% 이내이며, 요약 합격·요점 포함률이 기준선보다 낮지 않으면 프롬프트를 병합한다.

## T17c. 근거 찾기의 스레드 후보 빼기

선행: T17p 측정(2026-11-19). 설계: [근거 찾기](../design-docs/agent-qa-design.md#근거-찾기-evidencepy-고정-흐름) 6번(뺌). 워커가 맡는다.

- `find_evidence` 결과에 `다른 스레드 후보:` 묶음을 붙이지 않는다. 검색 포트의 스레드 후보 전달이 이 용도로만 쓰이면 함께 걷어 낸다. `thread_status`의 내용이 비슷한 스레드(스레드 계층 색인 벡터 이웃)는 그대로 둔다.
- 프롬프트 커밋(`d76eda4`)을 이 코드 위에 다시 얹고 "다른 스레드 후보" 문장을 뺀다. 스레드 요약에서는 `thread_status`를 반드시 부르게 문장을 고친다(T17p에서 스레드 요약 2문항이 6번 중 4번 부르지 않음). 칸 형식 문장은 그대로다. 프롬프트는 마지막 커밋 하나로 둔다.
- 시험: `test_find_evidence_appends_other_thread_candidates_without_model_calls`·`test_thread_candidates_skip_threads_of_relevant_candidates_and_non_target_mails`를 지우고 `test_find_evidence_output_has_no_thread_candidates`를 더한다. 프롬프트 해시를 고친다.

## T17b. 인용 조각 색인

선행: T16(사용자 결정 2026-11-19 "이번에 고침"). 설계: [인용 조각](../design-docs/search-index-design.md#인용-조각-p3-단계-3-2026-11-19), [검색 명세](../product-specs/search-spec.md)의 색인 단위. 워커가 맡는다. T17과 파일이 겹치지 않게 검색·읽기 쪽만 고친다(겹치면 T17 뒤에 시작).

**파일**: 고침 `src/mailmgr/features/search/` 색인 입력(메일 조각 만들기, 대상 고르기, 입력 지문, 색인 버전), 미리보기·결과 줄(`part=quote`), 질문 탭 읽기(`features/ingestion/qa_read.py`·`app/qa_read.py`의 메일 글에 인용 부분), 근거 장부의 원천 글 찾기. 시험 `tests/features/search/`, `tests/features/qa/test_read_port.py`.

**시험**: `test_unlinked_quote_is_indexed_as_part_of_quoting_mail`, `test_restored_mail_content_is_indexed_once_under_earliest_real_mail`, `test_restored_mail_is_not_indexed_and_old_rows_are_removed`, `test_quotes_with_original_in_mailbox_stay_out_of_index`, `test_quote_chunk_passage_resolves_to_quote_text`(근거 장부·글자 찾기·읽기의 같은 글), `test_index_version_reindexes_only_affected_mails`.

**측정**(조정자): `data-v11` 사본에 색인만 다시(`search.index`) 돌려 검색 199문항을 잰다. `quote_only_forward`가 6/7 이상이고, 다른 문항의 Recall@10이 한 문항 넘게 떨어지지 않으며, v1.0.0 `data-2b` 사본의 110문항 검색 지표도 한 문항 넘게 떨어지지 않아야 한다. 다시 색인한 메일 수와 시간을 적는다.

**검증**: `uv run pytest tests/features/search tests/features/qa`와 전체 검증 명령.

## T18. 단계 3 측정 (생략, 사용자 결정 2026-11-19)

선행: T17. 조정자가 맡는다.

**생략**: 사용자가 T18을 건너뛰고 T19로 P3를 마무리한 뒤 **P3 개선 단계**를 새로 두기로 했다(2026-11-19). P3 개선 단계는 그때의 상태를 기준선으로 잡고 개선할 만한 것을 도출한다. 그래서 단계 3 통과 기준표와 최종 판정(기준 모델)은 P3에서 판정하지 않는다. 기준을 낮춰 통과시킨 것이 아니라 판정하지 않았다는 뜻이다. 판정에 앞서 드러난 사실(개발 세트에서 단계 3 코드가 판정 정확을 올리지 못함, 사실 문항 토큰이 기준선의 113~127%, 요약은 모델 크기와 호출 한도에 민감)은 P3 개선 단계의 출발 자료로 넘긴다. v1.1.0 숨김 세트는 P3에서 돌리지 않고 P3 개선 단계 끝에 한 번 쓴다. 아래 항목은 기록으로 남긴다.

- [ ] 저장소: `data-2b`와 `data-v11`의 사본에 T17b 색인 규칙으로 색인만 다시 돌린다(카드·해석은 그대로).
- [ ] v1.1.0 검증 세트 1회(사실 155 + 요약 13, 요약은 외부 채점)를 T16 확인 세트 측정(`qa-v11`, 같은 문항)과 비교한다. 판정 정확이 두 문항 넘게 떨어지지 않고 요약 합격이 오르는지 본다(2026-11-19 측정 규칙 변경).
- [ ] 답변 평가 110문항 3회(`data-2b` 사본. 단계 3은 질문 쪽과 색인만 바꾼다). 설계의 단계 3 통과 기준과 대조한다: 고정 32문항 8문항 이상(그중 문서 계보 6문항 중 4, 한 스레드 안 6문항 중 3), 전체 90문항이 기준선보다 5문항 이상 높음, 새 유형은 각각 3문항 이상 높거나 8/10 이상, 어떤 유형도 평균 한 문항 넘게 떨어지지 않음, 질문당 입력 토큰이 늘지 않음.
- [ ] 필수 검사 0건을 확인한다.
- [ ] 최종 판정(기준 모델, 수동): 샘플 사본을 처음부터 구축하되 `thread_card` 단계와 질문 일곱 단계를 `nvidia/nemotron-3.5-super-vl`로 둔다(`data-final-ref`, `config-final-ref`). 다른 해석 단계는 로컬 기본값 그대로다. 정답 카드로 2a 통과 기준을 한 번 확인하고(T11 도구), 110문항을 3회 재어 T4의 기준 모델 기준선과 설계의 상대 기준(전체 90문항, 새 유형, 유형별, 질문당 입력 토큰)으로 비교한다. 필수 검사 0건을 확인한다. 카드 생성 호출 수와 시간, 형식 실패 수를 함께 적는다.
- [ ] 진행 기록에 로컬과 기준 모델 결과를 나란히 표로 적고 사용자에게 보고한다. 미달 항목은 원인과 함께 올린다.

## T19. 문서 동기화, 전체 검증, 브라우저 확인, 회사 전달

선행: T17·T17b·T17c(T18 생략). 조정자가 맡는다(개요서 HTML은 워커에 맡길 수 있다). 사용자 확인 지점 6. 끝나면 **P3 개선 단계** 계획([P3 개선 단계 실행 계획](phase-3b-improvement.md))을 새로 만든다(현재 상태를 기준선으로 측정하고 개선 후보를 도출, 사용자 결정 2026-11-19).

- [x] 실제 코드를 확인하고 `docs/ARCHITECTURE.md`를 고친다(문서 계보, 스레드 카드, 스레드 계층 색인, 해석 순서, 구현 상태) → `overview/index.html` 동기화([개요서 작성 규칙](../../overview/OVERVIEW_GUIDE.md)). (`83335d4`·`5d8fc5e`, 개요서 `3868d02`)
- [x] `docs/CHANGELOG.md` Unreleased, `AGENTS.md`의 프로젝트 개요(200자 이내) 재검토와 실행 명령(`mailmgr search eval`, `qa eval --repeat`). (`8898a0a`)
- [x] [회사 PC 필수 확인](2026-11-11-company-pc-check.md)에 P3 항목을 더한다. (G절 20~27번)
  - 실제 메일에서 카드 생성 시간, 형식 실패율, 근거 문장 확인 통과율, `truncated` 비율(숫자만)
  - 최근 스레드 20개의 카드를 사용자가 보고 맞은 수(진행 상태, 한 줄)
  - 올린 뒤 첫 야간 실행의 카드 생성과 다시 임베딩에 걸린 시간, 스레드 번호가 바뀌어 다시 만들어진 카드 수
  - 해석 단계들의 문맥 길이가 같은지(저장된 값이 8192면 설정 화면에서 16384로 맞춘다)
  - 계보 수와 표본 10개가 맞는지
  - 사내 모델로 `thread_card` 단계를 돌린 결과
  - 적재 화면의 실패 항목에 스레드 카드가 스레드 제목으로 보이고, 다시 시도로 풀리는지
- [x] 전체 검증 명령, 옵트인 로컬 모델 시험, `graphify update .`. (2026-11-19: 빠른 2,030·느린 44·시간 47, ruff·format·lint-imports·mypy, 화면 lint·typecheck·build 통과. 옵트인 LLM·임베딩 654개 중 2개 실패 → master에서도 같은 이유로 실패하던 낡은 시험(단계 문맥 검사, 첨부 이름 색인 글)이라 시험만 고침 `5e80b6c`, 다시 7개 통과. 실제 Outlook·스케줄러 옵트인은 돌리지 않음)
- [x] `git diff master...p3-ingest-structuring`에서 시크릿과 샘플 내용 유출을 확인한다. (2026-11-19: 198파일·147커밋, `pst_sample/`·보고서·데이터 파일 0, 키 형식 0, 메일 주소는 `example.test`·`.invalid`뿐)
- [x] 사용자 브라우저 확인(개발 PC, 샘플 사본, 2026-11-19 `data-v11-browse`, 사용자 승인): 적재 화면의 "문서 계보" 단계, LLM 단계 탭의 "스레드 카드", 질문 탭에서 판을 묻는 질문과 스레드 상태를 묻는 질문. 스레드 카드 문서는 데이터 폴더의 `okf/ai/threads/`에서 파일로 열어 본다.
- [x] 사용자 승인 뒤 `master` 병합, 회사 전달 묶음 만들기(저장소 밖 전달 스크립트 `make-transfer.ps1`: 번들, 화면 빌드, README). README 템플릿(`mailmgr-transfer/README-template.txt`)에 설치·갱신·실행 명령과 함께 P3 확인 항목, 해석 단계의 문맥 길이를 맞추는 방법, 올린 뒤 첫 야간 실행이 평소보다 오래 걸린다는 안내를 넣는다.
- [x] 이 계획의 `status`를 `completed`로 바꾸고 남은 문제를 진행 기록에 적는다.

## 진행 기록

작업이 끝날 때마다 조정자가 결과(병합 커밋, 검증 요약, 측정 수치, 남은 문제)를 여기에 적는다.

- 2026-11-16: 설계 문서와 ADR-0014 승인(확인 지점 1의 설계 부분). 이 계획 작성. 계획을 쓰며 코드에서 확인한 것: 다시 정규화해도 스레드를 시작한 메일이 같으면 스레드 번호가 유지되고, 시작 메일이 바뀌면 번호가 바뀐다. 로컬 Ollama 연결에는 게이트웨이가 입력을 줄이지 않으므로 카드 입력 예산은 코드가 지킨다. 저장된 단계 값은 기본값 변경을 따라가지 않는다(회사 PC 확인 항목).
- 2026-11-16: 계획을 코드와 맞대어 다시 읽고 빠진 곳을 채웠다. 문서만 커밋했고 구현은 시작하지 않았다(사용자가 지시할 때 시작한다).
  - 바로잡은 것: 스레드 카드 실패의 재시도 경로. 적재 화면의 재시도는 해석 단계의 실패를 재시도 전용 작업(`interpretation.files`·`interpretation.mails`)으로 다시 돌리므로, 카드에도 같은 작업(`interpretation.thread_cards`)을 둔다(T10).
  - 채운 것: 평가 집계의 지표와 문항별 결과(T1, T2), 계보 작업의 대상·읽는 범위(T5), `find_attachment`의 순서와 한도(T6), 긴 입력 건수 측정(T8), 카드의 한 항목씩 저장·남은 양·문서 정리(T10), 올린 저장소의 기존 행 처리와 삭제 뒤 문서 정리(T13), 올리는 경로 측정(T15), 단계 3의 파일과 단계 뼈대(T17), "다루지 않는 것"과 중간 전달.
  - 설계 문서에 되돌려 적은 것: 스레드 계층 색인은 이벤트 구독이 아니라 색인 실행마다 카드 표와 맞춘다(색인 작업의 완료 기록이 메일 단위다). 질문 에이전트의 문서 읽기는 스레드 카드 문서를 거절한다. 삭제 뒤 문서 파일은 다음 해석 실행에서 정리한다. 등재 메일이 모두 없어진 스레드의 카드는 지운다.
- 2026-11-16: 사용자 결정. 최종 시스템의 평가 기준 모델을 `nvidia/nemotron-3.5-super-vl`(회사 PC의 사내 API와 같은 모델)로 바꿨다. 개발 중 측정과 단계 통과 판정은 로컬 `gemma4:e4b`로 계속 한다. 기준 모델은 T4의 기준선과 T18의 최종 판정에서만 수동으로 돌린다. 채점은 로컬로 고정한다. 측정 규칙, T4, T18, 설계 문서의 "제약"·"단계 0"·"단계 3"·"검증 기준"을 고쳤다.
- 2026-11-17: 사용자 지시로 구현 시작(워커: codex `gpt-6.1-sol`, effort high). 물결 1의 작업 전 문서(T1, T2)를 고쳤다: `agent-qa-spec.md`·`agent-qa-design.md`(반복 실행, 여러 문항 파일, 집계), `search-spec.md`·`search-design.md`(근거를 모두 찾는 지표, `search eval`), `data-model-design.md`(`search_eval_run.extra`). T1·T2 워커를 시작했다.
- 2026-11-17: T3 초안을 샘플 배포본 폴더에 만들었다(커밋하지 않음). `subset_hard32.json` 32문항. `lineage_gold_v1.json` 6묶음 13판(판 표시 v1~v3로 이어진 문서만. 주차만 다른 시험 현황 W12~W18은 다른 문서로 봤다). `thread_cards_gold_v1.json` 카드 30개(미결 3, 5통 이상 무작위 10, 고정 문항 중 한 스레드 안에서 잇는 문항의 스레드 C04·C06·P02, 나머지는 2통 이상·소음 아닌 스레드에서 시드 1)와 진행 상태 93개. 판단이 어려운 카드 6개에 `hard`와 메모를 달았다(S02는 액션 아이템이 7개라 모델 출력 한도 4개를 넘는다). `ext_qa_v1.json` 20문항: 회신 문항은 근거 첫 메일이 회신이고 둘째가 그 회신 대상이며, 회신 새 본문만으로는 `must_contain`이 다 나오지 않음을 스크립트로 확인했다. 모든 `must_contain`이 근거 메일 새 본문에 글자 그대로 있다. 사용자 검토 대기(확인 지점 2).
- 2026-11-17: T1 병합(`682e4ab`, 작업 커밋 `2598fcf`, codex). 워커 검증: 관련 시험 82 통과·1 건너뜀, 전체 1606 통과·144 건너뜀, ruff·format·lint-imports·mypy 통과. 조정자가 병합 뒤 관련 시험을 다시 돌려 통과를 확인했다. 검토에서 본 작은 점: `--repeat`와 `--resume`을 함께 쓰면 이미 끝난 실행도 `qa_eval_run`에 행을 한 번 더 남긴다(모델은 다시 부르지 않는다). 측정 집계는 `R.repeat.json`을 쓰므로 그대로 두었다.
- 2026-11-17: T2 병합(`1a63fe3`, 작업 커밋 `eb71955`, codex). 워커가 기존 시험 두 파일(`test_grams.py`, `test_index.py`)의 마이그레이션 기대 목록에 검색 8을 더하는 것을 물어 와 그 최소 수정만 허용했다. T1·T2를 합친 통합 브랜치에서 조정자가 전체 검증을 다시 돌렸다: pytest 1662 통과·104 건너뜀, ruff·format·lint-imports(3계약 유지)·mypy 통과. 작업 트리에 커밋하지 않은 429 재시도 변경(사용자가 보류)이 있는 상태로 돌렸다. 규모 시험은 환경 변수 없이 건너뜀만 확인했고 실제 실행은 T4에서 한다. 물결 1의 워커 작업(T1, T2)이 끝났다.
- 2026-11-17: 사용자 결정. 정답 카드 S02의 액션 아이템 7개(DR 회의록의 번호 매긴 항목 전부)를 그대로 둔다. 카드 모델은 종류마다 4개까지 내므로 이 카드의 액션 아이템 재현율은 최대 4/7이다. T12에서 액션 아이템 재현율을 적을 때 이 상한을 함께 적는다.
- 2026-11-17: T4 진행. `data-base` 구축 완료(메일 302, 첨부 텍스트 59). 해석 단계 첫 시도가 Ollama 응답 중단(`token repeat limit reached`)을 연결 실패(`LlmUnavailable`)로 받아 작업 전체가 멈췄고, 다시 시작해 끝냈다(누적 4,264초). 검색 기준선 96문항 Recall@10 0.990, MRR 0.822, `all_recall_at_10` 0.938(근거 2통 이상 32문항 0.812, 여러 스레드 23문항 0.783). 110문항 Recall@10 0.991, MRR 0.818, `all_recall_at_10` 0.918. 답변 평가 3회는 시작 직후 메모리 부족으로 Claude Code가 백그라운드 작업을 끊었다(기록 0문항). 사용자 결정으로 답변과 채점을 나누는 T1b를 먼저 하고 다시 잰다.
- 2026-11-17: T1b 병합(`f8f2d39`, 작업 커밋 `2e0b5ef`, codex). 워커 검증: 관련 시험 90 통과, 전체 1625 통과·145 건너뜀, ruff·format·lint-imports·mypy 통과. 조정자가 병합 뒤 관련 시험 91 통과를 확인하고, 실제 모델로 짧게 돌렸다(`data-base`, 새 유형 2문항, `--repeat 2`): 두 실행의 답을 모두 받은 뒤 검색 런타임을 닫고 답변 모델을 내린 다음 채점했다. 2회차에서 문자열 일치로 틀린 문항을 채점 모델이 맞다고 판정해 채점 호출이 실제로 돌았음을 확인했다(판정 실패 0, 보고서에 대기 줄 0). 이 확인으로 `data-base`의 `qa_eval_run`에 두 행이 더해졌다(측정은 보고서 파일을 쓴다). Chrome과 끝난 T1·T2 워커 창을 닫아 측정 전 커밋 메모리를 32.5 GB에서 30.1 GB로 줄였다.
- 2026-11-17: **T4 로컬 기준선**(T1·T1b·T2를 더한 통합 브랜치, `data-base`·`config-base`, `gemma4:e4b`, 한도 8회·90초). 산출물은 `pst_sample/reports/p3/`(커밋하지 않음).
  - 측정 조건 변경(사용자 결정): 답변 단계 중 Ollama 실행기(`llama-server`)가 프롬프트 캐시(llama.cpp 기본 `--cache-ram` 8 GiB)로 17 GB까지 커져 측정이 두 번 끊겼다. 사용자 환경 변수 `LLAMA_ARG_CACHE_RAM=2048`을 두고 Ollama를 다시 띄웠다(실행기 11.3 GB에서 멈춤). 같은 10문항 재실행에서 평균 18.8초 → 22.1초, 90초 한도 도달 0. 이후 단계도 모두 이 설정으로 잰다. 문맥 길이는 바꾸지 않았다(8k 8.67 GB, 16k 8.82 GB, 32k 9.25 GB로 차이가 작고, 질문 단계 호출 입력 최대 7,685토큰).
  - 해석 시간 기준(`ai_run`, 2a·2b 비교용): 메일 해석 292회 2,771초, 첨부 설명 65회 580초, 이미지 텍스트화 31회 413초(실패 3), 이미지 요약 27회 198초(실패 1). 합계 415회 3,962초.
  - 검색: 96문항 Recall@10 0.990, MRR 0.822, `all_recall_at_10` 0.938, `coverage_at_10` 0.970. 근거 2통 이상 32문항 0.969·0.827·0.812·0.909. 여러 스레드 23문항 0.957·0.825·0.783·0.884. 110문항 Recall@10 0.991, MRR 0.818, `all_recall_at_10` 0.918. 새 유형: `reply_context` 1.000·0.833·0.800, `thread_state` 1.000·0.708·0.900.
  - 답변(3회): 110문항 판정 정확 58.67(58~59), 답변 정확 41.67(38~46), 출처 정확 76.33(71~79), 모름 13.33, 실패 0.33(1회). 필수 검사(출처 없는 사실 단위, 다시 검색 2회 초과) 0건. 문항당 평균 19.1~20.7초, 최대 45.5초. 질문당 입력 토큰 약 3.6만.
  - **전체 90문항 47.67**, `reply_context` 4.00/10, `thread_state` 7.00/10.
  - 고정 32문항 5.33: 문서 판·같은 첨부 1.33/6, 한 스레드 안 1.00/6, 여러 스레드 0.00/7, 개체 배경 1.00/6, 읽기·답 빠짐 2.00/7.
  - 여러 스레드 23문항: 근거를 모두 찾고도 틀림 13, 근거를 다 찾지 못하고 틀림 3, 다 찾지 못했지만 맞음 2, 모두 찾고 맞음 5(맞음은 3회 중 2회 이상). 틀리는 문항은 대부분 "찾고도 잇지 못함"이다.
  - P2 로컬 실행(11-15 `v3-90` 52, `v4-90` 54, 각 1회)보다 4~6문항 낮다. 크게 낮은 유형은 body_fact(5.0 대 7·7), merged_table(0.33 대 1·4), table_fact(5.33 대 5·7). 그 실행 뒤에 질문 쪽 코드가 바뀌었다(도구 넷 추가 `2431791`, 답 점검 `9ae1cf9`, 이미지에 묻기 등). P2 최종 코드는 로컬로 잰 적이 없고 기준 모델로만 쟀다. 데이터 재구축과 1회 측정의 흔들림도 원인 후보다. 원인은 가리지 않았다.
- 2026-11-17: **확인 지점 2 사용자 결정.** ① 원인을 가리지 않고 이 로컬 기준선으로 진행한다. ② 순서는 계획대로 둔다(개체 카드·건 타임라인 설계를 앞당기지 않는다). ③ 기준 모델 기준선과 검색 규모 기준선은 새벽 3시 이후에 돌린다: Windows 작업 스케줄러 1회 작업 `mailmgr-p3-t4-night`(2026-11-18 03:00, `pst_sample/reports/p3/t4-night.ps1`)가 둘을 차례로 돈다. 기준 모델 기준선은 1회만 돌린다(사용자 결정, 로컬 기준선의 3회 평균과 달리 참고값). 기준 모델 설정은 `config-base-ref`(P2 `config-nemotron-ref`에서 시간 한도만 90초로, RPM 30, 메인만 생각 켬, 채점 로컬). 커밋하지 않은 429 재시도 변경이 있는 작업 트리로 돈다. ④ T3 평가 자료를 사용자가 승인해 초안 그대로 고정한다. T5 작업 전 문서를 고쳤다.
- 2026-11-17: **T7 병합**(`fb59a63`, 작업 `37e9d3e`). `poc/reply_context_index.py`는 색인 함수 둘을 실행 중에만 바꿔 끼우고, 사본의 색인을 실험 벡터로 바꿔 둔다(비교마다 새 사본). 회신 대상이 `indexed`인 메일일 때만 줄을 붙인다. `poc/blind_pairs.py`의 판정지는 쌍마다 `판정: ` 뒤에 `1이 낫다`·`같다`·`2가 낫다`를 적는다. 합성 데이터와 실제 KURE로 한 번씩 돌렸다(워커 확인, 전체 pytest 1625 통과).
- 2026-11-17: **T5 병합**(작업 `9be3b6e`). 샘플 정답 대조(`MAILMGR_LINEAGE_SAMPLE=data-base`): 정답에 없는 계보 0, 빠진 계보 0, 섞인 계보 0, 순서 불일치 0. 첨부 3만 개 규칙 0.054초. 범위 결정 두 가지: 앱 마이그레이션 6(물결 전환)이 넣는 고정 단계 목록은 고치지 않는다(계보는 실행마다 전체를 다시 계산하므로 업그레이드 때 진행 중이던 물결 하나에서 빠져도 다음 물결·정기 실행이 채운다. 다음 물결에 계보가 들어가는 것을 시험으로 고정). 적재 표 행 수를 고정한 `tests/test_b_screens.py`를 8행으로 맞췄다. 통합 브랜치 전체 pytest·ruff·lint-imports·mypy 통과. ARCHITECTURE·개요서의 적재 단계와 P3 구현 상태를 고쳤다.
- 2026-11-17: **T8 일부(T6과 무관한 측정).**
  - 회신 문맥 줄(`data-rc` = `data-base` 사본, 110문항, 질의 변환·리랭커 끔, 색인 다시 만들기 99초): Recall@10 0.991 → 0.991, MRR 0.818 → 0.830, `all_recall_at_10` 0.918 → 0.927, `coverage_at_10` 0.960 → 0.961. 근거를 모두 찾은 문항이 3개 늘고(EXT-RC-06, QA-B10-14, QA-C04-01) 2개 줄어(QA-B10-02, QA-B10-05) 순증 1문항이다. `reply_context`는 `all_recall` 0.8 → 0.9(1문항), MRR 0.833 → 0.825. 여러 스레드 23문항의 `all_recall`은 0.783 → 0.739. 채택 기준(`all_recall_at_10` 또는 `reply_context` 검색이 2문항 이상 개선)에 못 미친다.
  - 긴 입력(`data-base`, 로컬 연결은 입력을 자르지 않는다): 첨부 설명 65건 중 문맥 8,192 예산(3,824자)을 넘는 것이 3건(최대 7,536자), 16,384 예산(9,286자)은 0건. 메일 해석 296건은 8,192 예산(3,605자) 안(최대 3,006자). 해석 단계는 기본 문맥 8,192를 쓰므로 그 3건은 Ollama가 알리지 않고 자른 입력으로 설명됐다.
- 2026-11-17: 커밋하지 않고 두었던 질문 에이전트 429 재시도를 사용자 결정으로 커밋했다(`be34ccd`). 새벽 기준 모델 측정이 이 코드로 돈다.
- 2026-11-17: **T6 병합**(작업 `242bcf9`). 기존 시험은 `test_find_attachment_registers_query_with_matched_files`의 기대에 `conditions.files`만 더했다. 통합 브랜치 전체 pytest·ruff·lint-imports·mypy 통과.
- 2026-11-17: **해석 중단 버그 수정 병합**(작업 `163ecd8`, 사용자 결정 "지금 고치기"). T4 구축 중 Ollama의 `token repeat limit` 500을 연결 오류로 보아 해석 작업 전체가 멈췄다. 설계(`attachments-design.md`, `llm-gateway-design.md`)에 입력 탓 서버 오류는 항목 실패라는 예외를 먼저 적고, 게이트웨이의 `input_aborted`로 그 5xx를 연결 오류에서 뺐다. 단계 재시도 뒤 항목만 `failed`로 남고 다음 실행에서 다시 고르지 않는다.
- 2026-11-17: **T8 부분 결정(사용자).** 회신 문맥 줄은 채택하지 않는다(`poc/` 측정 순증 1문항, 여러 스레드 문항 1문항 감소). 긴 입력은 둘 다 한다: 첨부 설명 단계 기본 문맥을 16,384로 올리고, 로컬 연결에도 입력 예산을 적용해 자른다(`attachments-design.md`·`llm-settings-spec.md`를 먼저 고쳤다). 이미 해석한 파일은 다시 해석하지 않는다.
- 2026-11-17: **생각 모드 측정 방식과 일정(사용자).** 텍스트 양에 따라 생각 모드를 바꾸는 방안을 검토하려고, 켠 쪽(`data-base`)과 끈 쪽(`data-nothink`, `config-nothink`)의 같은 항목 짝을 입력 길이 구간별로 비교한다(눈가림 판정, 형식 오류, 호출당 시간). 결과에 따라 모두 끄기·길이 기준 가변·유지 중에서 고른다. 생각 모드는 요청마다 바꿀 수 있어 모델을 다시 올리지 않는다(문맥 길이는 바꾸면 다시 올리므로 가변으로 하지 않는다). 새벽 작업 `mailmgr-p3-t4-night`에서 기준 모델 측정 바로 뒤, 검색 규모 측정 앞에 돈다. 기준 모델 측정은 기준선 코드를 고정한 worktree `p3-baseline-ref`(`1c3c00d` + `be34ccd`)로 돈다. 첨부 3건은 입력 예산 변경과 겹칠 수 있어 비교에서 따로 본다.
- 2026-11-17: **T8 문서 계보 측정(미달).** `data-lin`(`data-base` 사본에 계보 작업만 돌림: 6계보 13판, 정답과 일치), T5·T6 코드, 9문항(`attachment_version` 3 + `same_attachment` 6) 3회, 로컬 `gemma4:e4b`. 판정 정확 3회 평균 5.00(4~7), 기준선 같은 9문항 5.00. 기준(7문항 이상)에 못 미친다. 유형별 1.33/3, 3.67/6.
  - 원인 1: 판 정보는 `find_attachment`를 불러야만 보인다. 27회 중 판 정보가 나온 실행은 10회뿐이고, 판을 묻는 문항에서 도구를 부르지 않은 실행이 6회다(QA-S04-01 3회 모두, QA-S02-03 2회, QA-E02-02 2회).
  - 원인 2: 판 정보가 나온 10회 중 맞은 것은 4회다. 판 표시를 보고도 다른 판을 근거로 답하거나 찾기를 이어 가지 못했다.
  - 원인 3: 문항별 흔들림이 크다(같은 문항이 0/3 ↔ 2/3). 오른 문항 D04-04(+2), E04-02(+1), S04-01(+1), 내린 문항 S02-03(−2), E01-03(−1), P02-02(−1).
  - 계보 표 자체는 정답과 일치하므로 규칙 쪽 문제가 아니다. 판 정보가 에이전트에게 닿는 경로와 쓰는 방식의 문제다.
- 2026-11-17: **입력 예산·첨부 설명 16,384 작업 검토 완료, 병합은 새벽 측정 뒤**(브랜치 `p3-input-budget`, 작업 `c5cd635`). 로컬 연결도 `input_limit` 예산을 쓴다. 기본값 그대로인 단계 행만 16,384로 올린다(DB `core.llm` 마이그레이션 8, YAML은 `load_stage`에서 해당 숫자만 원자적으로 바꿈). 새벽 생각 모드 측정은 작업 트리 코드로 돌기 때문에, 지금 병합하면 끈 쪽만 우리 쪽 자르기(출력 768토큰 기준 예산)가 적용돼 켠 쪽(`data-base`, Ollama 자르기)과 입력이 달라진다. 비교를 생각 모드 하나로 좁히려고 측정이 끝난 뒤 병합한다.
- 2026-11-17: **T6b 병합과 재측정(여전히 미달).** 작업 `cc109c6`(허용 범위 확장: `features/qa/evidence.py`, 새 모듈 `features/qa/versions.py`, `test_reader.py`의 T6 시험 하나를 최신판 안내 요구에 맞춤). 판 글이 `read_mail` 첨부 목록, `read_file`(최신판 포함), `find_evidence`의 첨부 후보 머리(이전에는 파일 이름도 없었다)에 붙고 조회 조건 근거로 등록된다. `data-lin` 9문항 3회: 판정 정확 4.67(4~5), `attachment_version` 2.00/3(T6 뒤 1.33), `same_attachment` 2.67/6(T6 뒤 3.67). 기준선 5.00, T6 뒤 5.00과 차이가 흔들림 안이다. QA-B10-13은 3회 모두 모름(T6 뒤 1/3 맞음), QA-S08-01은 3/3 → 1/3, QA-E02-02는 2/3 → 3/3. 판 정보가 있어도 4B 로컬 모델이 그것으로 답을 고치지 못하는 것이 남은 원인이다.
- 2026-11-17: **계보 9문항 기준 모델 1회(사용자 지시).** 현재 코드(T5·T6·T6b), `data-lin`, `config-base-ref`(nemotron, 채점 로컬): 판정 정확 8/9, 실패 1(QA-E04-02, 첫 호출이 시간 초과로 90초 한도에 닿음. 429 0회). P2 기준 모델 실행(`t12/nemotron-90`, P2 코드·`data-v3`)의 같은 9문항도 8/9였고, 틀린 문항만 다르다(P2는 QA-B10-13을 틀림, 이번에는 맞힘). 기준 모델에서는 이 9문항이 이미 거의 다 맞아 계보의 효과를 가르기 어렵다. 같은 데이터·기준선 코드 비교는 새벽 기준 모델 기준선에서 같은 9문항을 뽑아 한다.
- 2026-11-17: **확인 지점 3 사용자 결정: 문서 계보는 로컬 모델 기준 미달로 기록하고 단계 2a로 넘어간다.** 계보·판 표시 기능은 그대로 둔다(정답과 일치하고 근거가 붙는다). 다른 유형에 나쁜 영향이 없는지는 T12의 110문항 3회로 함께 본다. 입력 예산 작업(`c5cd635`)은 T9과 같은 기본값 파일을 고치므로 새벽 측정 전에 병합했다. 생각 모드 측정 설정(`config-nothink`)은 문맥 8,192를 따로 적어 두어 바뀌지 않는다(긴 첨부 몇 건만 입력이 달라질 수 있어 따로 본다). T9 작업 전 문서: `llm-settings-spec.md`(단계 예에 스레드 카드), `attachments-design.md`·`ingest-structuring-design.md`(해석 단계 문맥 16,384와 옛 기본값 저장 행 승격), `module-structure-design.md`(`core/markdown/excerpt`), `agent-qa-design.md`(근거 문장 비교 위치). T10 문서는 T10 시작 전에 고친다.
- 2026-11-17: **T9 병합**(A `330f267`, B `dc96e51`, C `db74dd0`). 허용 범위 확장: `web/src/llm-settings.tsx`의 단계 이름표 한 항목(화면 단계 이름은 서버의 `STAGE_LABELS`와 따로 정한다). 옛 기본값 저장 행 승격은 `core.llm` 마이그레이션 9와 `load_stage`(`image_summary`·`mail_interpretation`). `assemble`의 축소 순서: 가운데 메일 200자 → 첫 메일 1,000자 → 오래된 가운데 메일 생략. 워커 환경에 web 도구가 없어 조정자가 web lint·typecheck·build와 전체 pytest·ruff·lint-imports·mypy를 통합 브랜치에서 돌려 통과를 확인했다.
- 2026-11-17: **T10 작업 전 문서**: `SECURITY.md`(카드 삭제, 저장된 프롬프트 주입, 스레드 단위 전송), `data-model-design.md`(카드 표 셋, 완전 삭제 때 카드 삭제), `attachments-design.md`(스레드 단위 고르기, 파일 → 카드 → 메일 순서, 다시 시도 순서), `module-structure-design.md`(`thread.interpreted`), `mail-markdown-design.md`(스레드 카드 문서와 스레드 문서의 링크), `initial-build-design.md`(실패 재시도에 스레드 카드), `agent-qa-design.md`(`okf_read`가 카드 문서를 거절).
- 2026-11-18: **T10 병합**(작업 7개 커밋, 마지막 `17c4bd5`). codex 사용 한도로 한 번 멈췄다가(00:06~00:40) 같은 워커로 이어 했다. 해석 마이그레이션 4(카드 표 셋, `event` 표 `AFTER INSERT` 삭제 트리거 `interpretation_purge_thread_card`). `RecentJob` 커서 `after_thread=[시각, 스레드 번호]`, 끝난 스레드까지만 전진. 기존 해석 시험은 고치지 않았고 `test_interpretation_window_api.py`의 재시도 시험을 계획 이름으로 바꿔 파일·카드·메일 세 단계를 보게 했다. `service.py`(메일 해석·첨부 설명)를 바꾸지 않아 새벽 생각 모드 측정에 영향이 없으므로 새벽 전에 병합했다. 통합 브랜치에서 전체 pytest·ruff·lint-imports·mypy·web 통과, 옵트인 로컬 모델 시험 2개(`MAILMGR_TEST_LLM=1`, `gemma4:e4b`) 통과.
- 2026-11-18: **T11 병합**(작업 `db34c9c`). 명사 Jaccard는 검색 `KiwiTokenizer`의 NNG·NNP 표면형 집합으로 재고, 근거 메일이 같고 0.3 이상인 쌍의 최대 일대일 맞춤으로 센다. 옵트인 환경 변수: `MAILMGR_CARD_EVAL`(데이터 폴더), `MAILMGR_CARD_EVAL_SAMPLE`(배포본 폴더), `MAILMGR_CARD_EVAL_QA`, `MAILMGR_CARD_EVAL_ADJUST`(`{"version":1,"decision":{스레드코드:맞은 수},"change":{…}}`), `MAILMGR_CARD_EVAL_RESULT`. 조정자가 샘플로 `test_gold_files_well_formed`를 돌려 실패를 찾았다: 정답 카드 30개 중 24개에 `note`가 없는데 워커 명세에 필수처럼 적었다. `card_scoring.load_gold`에서 `note`를 선택으로 고쳐 통과(정답 카드 30, 진행 상태 93, 계보 해시가 배포본 첨부 목록에 있음, 새 유형 10·10).
- 2026-11-18: **nemotron 기준선(110문항×1회, 기준선 코드)** 판정 정확 82/110(74.5%), 출처 정확도 84.5%, 문항 시간 중앙값 37초. 6문항이 `llm_unavailable`로 실패: 4문항은 질문 실행 90초 한도에 걸려 줄어든 모델 timeout이 끝난 것, 2문항은 외부 API 시간 초과·서버 오류. 사용자 결정: 실패 6문항을 다시 돌리고(새벽 측정이 끝난 뒤, 같은 기준선 코드), 실제 코드도 일시 실패를 다시 보내게 고친다(설계: [LLM 게이트웨이 설계](../design-docs/llm-gateway-design.md#일시적-연결-실패)).
- 2026-11-18: **nemotron 실패 6문항 재실행**(같은 기준선 코드): 5문항 회복(정답 4, 오답 1), QA-B10-13은 다시 메인 호출이 남은 예산으로 줄어든 timeout에 걸려 실패. 기준선은 판정 정확 **86/110(78.2%)**, 실패 1. 원래 보고서는 `qa-base-ref.orig.jsonl`로 보존.
- 2026-11-18: **T8 생각 모드 눈가림 판정**(codex 워커, 열쇠는 조정자만): 요약 30쌍 켬 11·같음 10·끔 9, 첨부 설명 20쌍 켬 11·같음 3·끔 6. 켬이 이긴 요약은 원문이 짧은 절반에 몰렸고(8 대 3) 이유는 식별자·기한·수치 누락과 진행 상태 강화. 사용자 결정: 메일 해석 기본 생각 끔 + 형식 실패 재시도만 켬, 첨부 설명 켬 유지, 요약 프롬프트에 식별자·날짜·수치 보존 규칙(`e9f9cb3`).
- 2026-11-18: **요약 규칙 재판정**: data-base 사본에서 메일 해석만 생각 끔 + 새 프롬프트로 다시 만듦(첨부 설명은 생각 켬 결과 유지, 1,670초, 형식 실패 26/315호출, 최종 실패 3통). 같은 30통을 새 워커가 새 순서로 판정: 생각 켬(옛 프롬프트) 6·같음 8·**생각 끔+규칙 16**. 판정 이유의 사실 오류(원문에 없는 결론·수치, 상태 강화, 단위 혼동)는 켬 6건, 끔+규칙 2건. 형식 실패 증가는 형식 실패 재시도의 생각 켬(코드 워커)으로 흡수할 예정.
- 2026-11-18: **LLM 재전송·재시도 생각 켬·메일 해석 기본 끔 병합**(작업 `b5e548f`·`b552d4b`·`0eb94d8`). `attempt`는 응답 검증 순번, 연결 재전송은 같은 번호에 `ai_run.params.resend` 0/1/2. 연결 시험(`mailmgr llm test`·화면)은 재전송하지 않는다. 생각 모드 지원은 `ChatOllama` + 로컬 Ollama + `/api/show`의 `thinking` 능력으로 판단하고, 그 밖의 연결은 원래 설정으로 다시 보낸다. 옛 기본 메일 해석 행은 num_ctx 승격과 생각 끔·JSON 승격을 한 번에 받는다. 워커가 승인받아 바꾼 기존 시험: 재전송으로 실패 기록 줄 수가 늘어난 6개, params 전체 일치에 `resend` 추가, 승격 시험의 역사적 스냅샷, `prompt_hashes.json`의 메일 해석 두 해시(조정자가 `e9f9cb3`에서 갱신을 빠뜨림). 통합 브랜치에서 전체 pytest·ruff·format·lint-imports·mypy·web 통과, 옵트인 로컬 모델 시험 통과, 실제 Ollama로 첫 응답을 일부러 거절했을 때 둘째 시도가 생각 켬·2048로 나가 성공함을 확인.
- 2026-11-18: **T12 1차 측정**(data-base 사본 셋, 계보 작업 뒤 카드 102개씩, 모두 모델 카드·규칙 카드 0·최종 실패 0·`truncated` 49). full 사본은 메일 해석도 새 기본값으로 다시 만듦: 첫 시도 형식 실패 19회, 생각 켬 재시도 20회 중 19회 성공, 최종 실패 0통(규칙 1 재판정 때 3통), 1,792초.

  | | 전부(full) | 기본만(basic) | 전부+생각(think) | 기준 |
  |---|---|---|---|---|
  | 결정 정밀도/재현율 | 0/0 | 0.24/0.28 | 0/0 | 0.8/0.6 |
  | 종결을 미결로 | 34/90 | 25/90 | 31/90 | 5 이하 |
  | 미결을 미결로 | 3/3 | 3/3 | 2/3 | 3/3 |
  | 근거 문장 통과율 | 0.54 | 0.85 | 0.39 | 0.85 |
  | 역할 정확도 | 0.50 | - | 0.53 | 0.8 |
  | 변경 정밀도/재현율 | 0/0 | 0/0 | 0/0 | 0.8/0.5 |
  | 액션 정밀도/재현율/상태 | 0.38/0.23/0.20 | - | 0.31/0.20/0.62 | 0.7/0.5/0.8 |
  | 답의 재료(citable/결과 뺌/안내 포함) | 0.137/0.101/0.380 | 0.274/0.274/0.485 | 0.152/0.135/0.395 | - |
  | 카드 호출 시간 합 | 786초(106회) | 743초(107회) | 1,585초(105회) | |

  채점 확인: 정답 스레드 30개가 모두 저장 카드에 맞춰졌고, 결정 0은 채점 오류가 아니라 출력이 없어서다(full 전체 항목 결정 5·변경 2·결과 7·액션 99, basic 결정 117·액션 4). `truncated`는 입력 예산 초과가 아니라 메일별 상한(파일 설명 200자 등) 표시다. 기본 카드 미달로 2b로 가지 않는다(설계의 규칙). 시간 기준(카드 786초 < 메일 해석 2,771초)만 통과.
- 2026-11-18: **T12 원인 진단과 프롬프트 v2**(사용자 결정: 프롬프트 수정 후 재측정). 정답 스레드 30개만 다시 불러 거르기 전 응답을 센 결과, 전부 넣은 프롬프트는 결정을 1개만 냈다(예시 JSON이 결정 빈 목록·액션만 채운 모양). 기본판은 예시가 결정 하나라 반대로 결정에 쏠렸다. 버려진 항목은 메일 번호 없음·근거 문장 없음이 많고, 약 10%는 표·강조 기호만 다른 문장이다. v2(측정 설정 폴더의 덮어쓰기 프롬프트, 아직 패키지에 넣지 않음): 예시를 결정·변경·결과·완료된 액션이 모두 있는 종결 스레드와 짧은 미결 스레드로 바꾸고, 네 목록의 구분(보류·현행 유지·담당 배정도 결정, 답이 온 요청도 액션), 종결 판단(뒤 메일에서 답이 온 요청, 보낸 사람 자신의 약속·진행 보고, 결론을 미루기로 한 것은 남은 요청이 아님), 모든 항목의 메일 번호와 근거 문장, 표·강조 기호를 빼고 옮기기를 적었다. 102개 재측정(1회): 전부 v2 결정 0.29/0.10, 종결을 미결로 17/90, 근거 통과 0.59, 변경 0.25/0.16, 액션 0.39/0.18/0.50, 역할 0.49, 답의 재료 0.234/0.185/0.439, 808초. 기본 v2 결정 0.28/0.33, 종결을 미결로 16/90, 미결 2/3, 근거 통과 0.61, 760초. 종결 오판은 절반으로 줄었지만 두 판 모두 여전히 기준에 크게 미달.
- 2026-11-18: **T12 기준 모델 한계 확인**(사용자 지시, nemotron 외부 API, 카드 단계만). 제품 경로로 돌리자 요약 200자 초과와 재시도 응답이 요약만 담는 문제로 형식 실패가 많아 멈추고(40호출 중 27 실패), 진단 도구(`t12_cap.py`: JSON·메일 줄만 검사, 요약은 저장 때 200자로 자름, 출력 한도 6144·입력 예산 동일)로 진행 상태 93개와 정답 카드 30개를 같은 v2 프롬프트로 nemotron과 로컬 gemma4에서 쟀다.

  | | nemotron | gemma4 | 기준 |
  |---|---|---|---|
  | 종결을 미결로 / 미결을 미결로 | 42/90, 3/3 | 17/90, 3/3 | 5 이하, 3/3 |
  | 결정 정밀도/재현율 | 0.28/0.33 | 0.29/0.13 | 0.8/0.6 |
  | 변경 정밀도/재현율 | 0.35/0.37 | 0.17/0.11 | 0.8/0.5 |
  | 액션 정밀도/재현율 | 0.32/0.30 | 0.29/0.14 | 0.7/0.5 |
  | 근거 문장 통과율 | 0.87 | 0.61 | 0.85 |
  | 역할 정확도 | 0.58 | 0.45 | 0.8 |
  | 호출 시간 합 | 2,001초(147호출, 형식 실패 44) | 259초 | |

  큰 모델도 결정·진행 상태에서 같은 수준으로 미달한다. nemotron이 미결로 본 정답 종결 12개의 근거는 대부분 스레드 안의 실제 요청 문장(회신·확인 요청)이거나 보낸 사람의 약속이다. 정답의 종결 판단이 스레드 밖 맥락(다른 스레드의 회신, 현황 메일)을 쓰는지, 정답 정의와 프롬프트 정의가 어긋나는지 확인이 필요하다.
- 2026-11-18: **T12 정답·정의 검토와 사용자 결정**. 조정자가 정답 종결·모델 미결 25개를 원문과 대조: 정답 맞음 14(자동 알림 문장, 보낸 사람의 약속, 뒤에서 답이 온 요청을 근거로 잡음), 모델 맞음 6(주간 보고·현황 스레드의 마지막 지시·요청에 스레드 안 답이 없음), 애매 5. 정답 스레드 93개 중 8개는 저장소에서 둘 이상의 스레드로 나뉘어 정답 결정 5·변경 1·액션 6개가 카드 입력 밖이다. nemotron 결정을 눈으로 보면 약 15~16/39(정밀도 약 0.33)이고, 어긋남은 근거 메일 차이(결정 메일과 확인 메일)와 결정 범위 차이다. 사용자 결정: (1) 진행 상태는 스레드 안 기준(답이 다른 스레드에 있어도 스레드 안에 답이 없는 요청이 남으면 미결), (2) 카드 입력 밖의 정답 항목은 분모에서 뺌, (3) 항목 맞춤은 근거 메일과 무관하게 같은 카드·같은 종류, 회의록 결정 사항의 마감·일정도 결정. 설계 반영([2a 통과 기준](../design-docs/ingest-structuring-design.md#2a-통과-기준), 출력 형식의 진행 상태 정의). 정답 수정(배포본 폴더, 원본 `.orig` 보존): 진행 상태 10개 종결→미결(E11-W12·W14·W18, D06-W14, S11, E02, S02, E04, C05, N01-04; 그중 정답 카드 6개), S02 결정 1개 추가(차량 반입 마감, 이 카드 결정 재현율 최대 4/5). 미결 13·종결 80.
- 2026-11-18: **T12b 병합**(codex gpt-6.2-sol 워커, 작업 `a3f7c0c`): 같은 카드·같은 종류·명사 Jaccard 0.3 맞춤, 저장소 스레드 구성원(`thread_member`) 밖의 정답 항목·역할을 분모에서 빼고 `excluded`로 냄. 통합 브랜치에서 전체 검증 통과. 기존 사본을 새 규칙·새 정답으로 다시 채점(모델 호출 없음, 제외 결정 5·변경 1·액션 6·역할 18): 미결 맞힘/종결 오판 — 전부 v1 12/13·25/80, 기본 v1 13/13·15/80, 생각 12/13·21/80, **전부 v2 11/13·9/80**, **기본 v2 9/13·9/80**. 결정 정밀도/재현율 — 기본 v1 0.31/0.39, 전부 v2 0.36/0.14, 기본 v2 0.36/0.47. 변경(전부 v2) 0.33/0.22, 액션(전부 v2) 0.42/0.22/0.54. nemotron 진단 상세(정답 카드 30개만): 결정 0.35/0.46, 변경 0.40/0.44, 액션 0.37/0.38, 30개 중 미결 6/8·종결 오판 9/21.
- 2026-11-18: **T12 프롬프트 v3 측정**(측정 설정 폴더 덮어쓰기, 1회): v2에 미결 기준(돌려받을 답·결과물, 주간 보고·공지의 요청 포함)과 당부·자동 알림 제외, 결정에 마감·일정 포함을 더함. 전부 v3: 미결 13/13, 종결 오판 9/80, 결정 0.52/0.31, 변경 0.36/0.28, 액션 0.41/0.29/0.53, 역할 0.58, 근거 통과 0.62, 답의 재료 0.267/0.199/0.438, 824초(104호출, 형식 실패 2, 최종 실패 0). 기본 v3: 미결 11/13, 종결 오판 10/80, 결정 0.33/0.39, 근거 통과 0.62, 757초. 지금까지 가장 낫지만 기본 카드(결정·진행 상태·근거 통과)는 여전히 미달.
- 2026-11-18: **사용자 결정: 카드 역할 나눠 진행**. 요약·메일별 한 줄(안내 몫)은 눈가림 30쌍으로 2b 관문을 판단하고, 항목·진행 상태·역할(실험 몫)은 저장과 카드 문서에만 두고 2b·질문 탭·화면에 쓰지 않으며 단계 3 전에 다시 잰다. 스레드 계층 색인의 벡터 텍스트는 제목·요약·메일별 한 줄로 바꾼다(설계 반영). 패키지 프롬프트는 전부 v3를 3회 잰 뒤 채택한다(계획의 프롬프트 규칙). 눈가림: 카드 한 줄(전부 v3 1회차, data-base 사본) 대 메일 요약(새 기본값으로 다시 만든 data-card-full), 시드 1, 30쌍, codex gpt-6.2-sol 워커가 판정, 열쇠는 조정자만.
- 2026-11-18: **메일별 한 줄 눈가림 결과**: 메일 요약이 낫다 19·같다 4·**카드 한 줄이 낫다 7**(같거나 낫다 11/30 = 37%, 기준 80%). 판정 이유의 사실 오류는 양쪽 4건씩. 한 줄이 진 이유는 여러 주제를 담은 보고·소식지에서 주요 항목이 통째로 빠짐, 확정·예정·보류 조건과 범위 누락, 수치·기준일 누락. 이긴 경우는 품번·변경 전후 날짜·사이클 같은 식별자를 남긴 짝. 안내 몫도 2b 관문(메일 요약을 카드 한 줄로 바꿈)을 통과하지 못했다.
- 2026-11-18: **사용자 결정: 메일 요약 유지, 카드는 더하기만**. 메일 요약을 카드 한 줄로 바꾸지 않는다. 2b는 관계 문장 규칙(T13, 범위 축소)과 스레드 계층 색인(T14, 벡터 텍스트는 제목·카드 요약·메일별 한 줄)이다. 시간은 메일 해석 1,792초 + 카드 824초 = 2,616초(기준선 2,771초 안). 설계·T13·T14 반영. 카드 프롬프트는 전부 v3를 3회 측정 뒤 패키지에 넣는다.
- 2026-11-18: **카드 프롬프트 v3 채택**(패키지 `thread_card.md`, 비교용 `poc/prompts/thread_card.basic.md`도 기본 v3로). 전부 v3 3회(data-base 사본, 102개, 최종 실패 0): 미결 13·11·13/13, 종결 오판 9·10·12/80, 결정 0.52/0.31·0.39/0.19·0.31/0.14, 변경 0.36/0.28·0.25/0.17·0.42/0.28, 액션 0.41/0.29·0.55/0.31·0.47/0.24, 근거 통과 0.62·0.62·0.56, 답의 재료(인용 가능) 0.267·0.274·0.269, 카드 호출 824·809·830초. 옛 프롬프트(v1, 새 규칙 재채점): 종결 오판 25/80, 결정 0/0, 근거 통과 0.54. 실험 몫(항목·상태)은 기준 미달 그대로이며 단계 3 전에 다시 잰다. 검증: 전체 pytest·ruff·format·lint-imports·mypy 통과, 옵트인 로컬 카드 시험 3개 통과(`MAILMGR_TEST_LLM=1`), `prompt_hashes.json` 갱신.
- 2026-11-18: **T13·T14 작업 전 문서**: `attachments-design.md`(인용 이미지의 규칙 관계 문장), `data-model-design.md`(`file_relation.method`, `thread_index`·`thread_vec`, 색인 비우기 대상), `search-index-design.md`(스레드 계층 색인 절, 규칙 관계 문장은 머리말 제외), `search-design.md`(스레드 후보와 지표), `search-spec.md`(상위 계층의 스레드 요약이 카드 색인).
- 2026-11-18: **T13 병합**(워커 gpt-6.2-sol, `p3-t13-relations`). 해석 마이그레이션 5(`file_relation.method`), `QUOTED_IMAGE_CONTEXT`·`_is_quoted_image`로 인용 이미지 판별, 모델 입력에서 빼고 `QUOTED_IMAGE_RELATION`을 `rule`로 저장, 검색 머리말 SQL 두 곳은 `method='llm'`만. 지문 불변은 업그레이드 전후 SHA-256 대조 시험으로 확인.
- 2026-11-18: **T14 병합**(워커 gpt-6.2-sol, `p3-t14-thread-index`, T13과 충돌 없음). 검색 마이그레이션 9(`thread_index`·`thread_vec`), 마지막 묶음 준비 때 카드 벡터를 트랜잭션 밖에서 만들고 쓰기 때 카드가 바뀌었으면 다시 준비, 스레드 후보 최대 5개(필터·대상 메일 반영, 키워드만 검색은 없음), 평가 `extra.thread_hit_at_3`·`thread_all_at_5`. 목록 밖 `test_grams.py`·`test_index.py`는 기대 버전 9 한 줄씩(승인). 합친 뒤 검증: 전체 pytest·ruff·format·lint-imports·mypy·web lint·typecheck·build 통과. 미검증: 실제 임베딩 옵트인 시험, 샘플 측정(T15).
- 2026-11-18: **T15 2b 측정 결과**(`data-2b` = 샘플을 지금 코드로 처음부터 구축, 메일 해석 생각 끔·카드 v3. 첫 실행은 메모리 부족으로 백그라운드 작업이 강제 종료돼 올리는 경로부터 다시 돌렸다. 답변 평가는 사용자 결정으로 1회).

  | 항목 | 기준선(`data-base`) | 2b(`data-2b`) | 판정 |
  |---|---|---|---|
  | 검색 110문항 Recall@10 | 0.991 | 0.991 | 통과 |
  | 검색 MRR | 0.818 | 0.842 | 통과 |
  | `all_recall_at_10` | 0.918 | 0.918 | 통과 |
  | 여러 스레드 문항(23) 모두 찾음 | 18 | 17 | 1문항 감소 |
  | `thread_hit_at_3` / `thread_all_at_5` | – | 0.945 / 0.348(8/23) | 새 지표 |
  | 답변 판정 정확(90문항) | 3회 45·48·50(평균 47.67) | 1회 53 | 통과 |
  | 답변 판정 정확(110문항) | 59·59·58 | 65 | |
  | 답변 정확·출처 정확·모름(110) | 41.67·76.33·13.33 | 42·78·9 | |
  | 필수 검사(출처 없는 사실 단위, 다시 검색 초과, 실패) | – | 0·0·0 | 통과 |
  | 모델 호출 시간: 메일 해석 + 카드 | 2,771초(메일 해석, 생각 켬) | 1,628 + 828 = 2,456초 | 통과 |
  | 입력 토큰(110문항 1회) | 3.79M | 4.21M | +11% |

  - 유형별로 `multi_hop`이 3/17로 기준선(4·7·4)보다 낮고 `docx_fact`가 5/8로 기준선(7·6·6)보다 낮다. `merged_table` 3/4(기준선 0.33), `xlsx_fact` 4/6(2.67)은 높다. 1회라 유형별 차이는 흔들림 안일 수 있다. `multi_hop` 감소와 여러 스레드 검색 1문항 감소는 T16에서 스레드 후보를 쓸 때 함께 본다.
  - 2b에서 바뀐 것이 셋(메일 요약 생각 끔, 인용 이미지 규칙 관계 문장, 카드·스레드 색인)이라 개선 원인을 나누지 않았다. 질문 에이전트는 아직 카드·스레드 후보를 쓰지 않으므로(단계 3), 답변 차이는 메일 요약·관계 문장 쪽에서 온 것으로 본다.
  - **올리는 경로**(`data-2b-upgrade` = `data-base` 사본에 2b 코드로 야간 빌드 1회): 다시 해석한 메일 0, 다시 색인한 메일 조각 0, 카드 102(호출 103, 재시도 1), 스레드 계층 색인 102. 야간 빌드 1,120초(카드 약 1,098초, 색인 5초). 검색 110문항은 기준선과 같다(R@10 0.991, MRR 0.818, 모두 찾음 0.918, 여러 스레드 0.783). `data-2b`와 MRR 0.024 차이는 메일 조각 머리말(옛 관계 문장 유지)과 요약이 그대로인 데서 온다. 한 문항 넘는 차이는 없다.
  - 관계 문장 359개 중 규칙 165개(설계 예상과 같음). 이미지 글자 읽기 실패 2건 외 모델 호출 실패 없음.
- 2026-11-18: **채점 모델 변경**(사용자 결정: "정답 판정은 로컬LLM으로 돌리지 말고 codex exec으로 luna 모델, 백업은 claude -p로 haiku"). `qa_eval_judge`를 Codex CLI `gpt-6-luna`(effort low)로, 대체 `qa_eval_judge_backup`을 Claude Code CLI `claude-haiku-5-5`로 바꾼다. 동시 채점 4개, 기본 채점이 잇달아 2번 실패하면 남은 문항은 대체로. 설계는 [질문 탭 설계](../design-docs/agent-qa-design.md)의 "채점 모델". **지금까지의 판정 정확 숫자(기준선 45·48·50, T15 53 등)는 `gemma4:e4b` 채점이다.** 새 채점이 들어오면 `--rejudge`로 기준선(`qa-base` 3회)과 T15(`qa-2b`) 보고서를 다시 채점해 같은 채점끼리 비교한다. 수동 확인(2026-11-18): `claude -p` 하이쿠는 빈 폴더·짧은 시스템 프롬프트로 5초·0.0005달러. Codex는 이날 사용 한도(11/19 02:18 해제)로 `gpt-6-luna`를 확인하지 못했다.
- 2026-11-18: **채점 결정 수정**(사용자: "일단 평가는 gemma4 유지합니다. 중요할때만 외부 api로 채점"). 평소 `qa_eval_judge`는 로컬 `gemma4:e4b` 그대로. `--judge external`(codex `gpt-6-luna`, 대체 `claude -p` `claude-haiku-5-5`)은 단계 통과 판정처럼 한두 문항이 결론을 바꾸는 측정에서만 쓰고, 그때 기준선도 `--rejudge --judge external`로 맞춘다. 근거 측정: `qa-base.r1` 모델 채점 47문항을 haiku로 다시 채점 → 일치 44/47, 90문항 45 = 45, 110문항 59 → 58, 갈린 3문항 중 2문항은 gemma가 정답 문자열이 빠진 답을 맞다고 봄. 95초(4개 동시), 입력 13.2만·출력 1.4만 토큰, 0.034달러. 위 줄의 "지금까지의 숫자는 gemma 채점이라 다시 채점한다"는 외부 채점으로 비교할 때만 해당한다.
- 2026-11-19: **외부 채점 병합**(`edea91d`, Claude 워커: codex 사용 한도 중). `claude_cli` 연결 종류, `--judge local|external`, 대체 규칙, 4개 동시, `--rejudge`. 병합 뒤 빠른 시험 1,964·99(2회), 느린 44·1, 시간 47·8, ruff·format·mypy·lint-imports 통과. 실제 확인: `qa-base.r1`을 `--rejudge --judge external`로 89초. codex는 사용 한도로 실패 8회(동시 4개라 전환 전 출발분 포함) 뒤 47문항 모두 haiku가 채점, 판정 정확 110문항 58(gemma 59), 실패 0. haiku 호출당 입력 약 1,200·출력 약 260토큰(설정 원천을 비워 앞선 수동 시험의 2,800보다 작다). codex `gpt-6-luna` 실제 채점은 아직 확인하지 못했다.
- 2026-11-19: **codex `gpt-6-luna` 실제 채점 확인.** `qa-base.r1`을 `--rejudge --judge external`로 46초(47문항, 대체 0, 실패 0). 판정 정확 90문항 gemma 45·haiku 45·luna 44, 110문항 59·58·57. 판정 일치(47문항): gemma–luna 45, haiku–luna 46. 갈린 문항은 셋 다 정답 문자열 해석 차이: QA-E05-01·EXT-TS-09(정답 값 하나가 빠진 답, gemma만 맞음), QA-P03-02(영어 "estimate"를 "예상"으로 볼지, haiku만 맞음). luna 한 번 호출(EXT-RC-01): 2.9초, 입력 18,224토큰(캐시 11,648, Codex 자체 시스템 프롬프트가 대부분), 출력 33토큰. `ChatCodexExec`는 토큰을 읽지 않아 `ai_run`에 codex 채점 토큰이 남지 않는다.
- 2026-11-19: **샘플 v1.1.0 받음, T16 확인 세트 측정 시작.** 생성 프로젝트의 배포 후보를 `pst_sample/2026-11-18_v1.1.0/`에 복사(SHA-256 1,222개 일치, 585통·250문항, 자세한 내용은 [PST 참고 자료](../references/pst-outlook-reference.md#샘플-배포본-2026-11-18_v110)). 임시 정답 대조에서 부모·인용 유무·첨부·스레드 모두 일치, 다른 점은 인용 안 답 5통(우리가 맞음)과 머리글이 모자라 복원하지 못한 원본 없는 전달 2통. 측정 `t16-v11.ps1`: `data-v11`을 현재 통합 브랜치 코드로 처음부터 구축(카드 포함, 설정은 `config-2b`의 settings.yaml) → 검색 평가(개발+검증 199문항) → 답변 평가 1회(같은 199문항, 요약 문항 제외, 로컬 채점). 숨김 세트는 돌리지 않는다. 함께 진행: 시험 도구가 새 판을 읽게 하는 워커 `v11-tools`(카드 정답 v2·이미지 근거 항목 따로 세기, 정답 대조의 판 선택), 요약·정리 문항 채점 설계를 [답변 평가 설계](../design-docs/agent-qa-design.md#요약정리-문항-채점-p3-2026-11-19)로 옮기고 T16a로 구현.
- 2026-11-19: **기준선 다시 계산 방법 메모.** v1.1.0 실행용 세트의 기존 문항 86개는 채점어·질문 표현이 보정됐다. 개발·검증 몫의 v1.0.0 기준선은 기준선 3회 보고서를 새 문항 파일로 `--rejudge`해 같은 채점어로 맞춘다(질문 표현이 바뀐 문항은 답을 다시 받지 않으므로 따로 표시한다). 나눔을 쓰기 시작하는 측정 규칙 변경은 사용자 확인 뒤에 한다.
- 2026-11-19: **채점 프롬프트 완화**(사용자: "채점어 하나하나를 너무 스트릭하게 보지말고 동의어, 유사어를 넓게 허용"). `qa_eval_judge.md`에 동의어·유사어·한영 번역·줄임말·풀어 쓴 표현·어순과 어미 차이를 같은 뜻으로 본다는 문장을 더했다. 숫자·단위 값·날짜·시각·코드·식별자·이름은 값 자체가 같아야 한다는 기준은 유지한다(조정자 판단: 값까지 풀면 판정 정확이 정확도를 재지 못한다). 이 커밋 뒤의 판정 정확은 옛 프롬프트 채점과 비교하지 않는다. 기준선·T15 보고서는 `--rejudge`로 새 프롬프트 채점을 맞춘 뒤 비교한다. 진행 중인 `t16-v11` 답변 평가의 채점 단계는 새 프롬프트로 돈다. T16a의 요약 채점 프롬프트도 같은 기준을 따른다(워커에 전달).
- 2026-11-19: **v1.1.0 시험 도구 병합**(`f5c2c5a`, 작업 `ea66f78`, codex). 카드 채점이 정답 v1·v2를 읽고(`MAILMGR_CARD_EVAL_GOLD`, 기본 `thread_cards_gold_v1.json`), 근거 위치가 이미지·첨부인 정답 항목은 재현율 분모와 맞춤에서 빼 `excluded_location`으로 따로 센다(입력 밖과 겹치면 `excluded`에 한 번). 정답 대조는 정답 파일을 인자로 받고 인용 안 새 문장(`new_text_in_quote`)을 기준 글에 넣으며, 메일과 이어지지 않은 인용 블록은 정답 `quotes`에 `null`이 있는 메일에만 허용한다. 옵트인 slow 시험 `MAILMGR_GT_RELEASE=<배포본>`: v1.1.0 585통·206스레드, v1.0.0 296통·93스레드 모두 통과. 워커 검증 빠른 1,958·느린 15·시간 46 통과, ruff·format·lint-imports·mypy 통과. 병합 뒤 관련 시험 208 통과·5 건너뜀.
- 2026-11-19: **T16a 병합**(`7e32039`, 작업 `1f7d579`·`bcdbbda`, codex). 요약·정리 문항 채점(`features/qa/summary_scoring.py`, 프롬프트 `qa_eval_summary_judge.md`는 채점 완화 기준을 따른다), 반복 집계·이어하기·다시 채점. 검토에서 문항 형식 검사가 배포본 관찰값(요점 4~8개 등)을 상한으로 고정한 것을 설계대로(1개 이상, 상한 없음) 고치게 했다. 병합 충돌은 `prompt_hashes.json` 한 곳(채점 완화 커밋과 새 프롬프트 줄)이며 둘 다 남겼다. 병합 뒤 관련 시험 498 통과·28 건너뜀, 빠른 1,994 통과, ruff·format·mypy·lint-imports 통과. 실제 모델 채점과 개발·검증 요약 17문항의 사람 채점 일치율은 `data-v11` 첫 측정에서 확인한다.
- 2026-11-19: **T16 확인 세트 1차 측정**(`data-v11`, 통합 브랜치 `3c09c4d` 시점 코드, 로컬 `gemma4:e4b`, 채점은 완화한 프롬프트·로컬). 산출물 `pst_sample/reports/p3/`(`build-v11.log`, `search-v11.json`, `qa-v11.jsonl`).
  - 구축 7,203초(메일 해석 7,100초, 색인 81초), 메일 601(복원 16 포함), 첨부 텍스트 63, 작업 실패 0.
  - 검색 199문항(개발+검증): R@10 0.910, MRR 0.788, 모두 찾음 0.869. 정답 근거가 빈 9문항(`unresolved`·`unanswerable`)을 빼면 190문항 0.953·0.911. 그중 **`quote_only_forward` 7문항이 0/7**이다: 내용이 인용에만 있어 색인은 복원 메일(인용된 원본)에만 들어가고, 정답인 실제 전달 메일은 새 본문이 비거나 한 줄이라 색인 조각이 0개다. 원본을 복원하지 못한 1통(B07)은 내용이 어디에도 색인되지 않는다. 이 7문항까지 빼면 183문항 R@10 0.989(놓침 2: QA-V11-B14 `open_request`, QA-V11-B11 `inline_reply`), 기존 문항 104개 1.000·0.923, 새 문항 79개 0.975·0.975.
  - 답변 199문항 1회: 판정 정확 62.1%(118/190), 답변 정확 52.1%, 출처 정확도 66.8%, 모름 정확 88.9%, 출처 없는 사실 단위 0, 다시 검색 초과 0, 실패 0, 평균 21.1초, 입력 744.7만·출력 23.4만 토큰. 기존 문항 68/104, 새 문항 50/86. 낮은 유형: `vehicle_context` 0/4, `same_attachment` 1/6, `quote_only_forward` 2/7, `slide_text` 3/9, `open_request` 3/9, `multi_hop` 6/14. v1.0.0 기준선과 직접 비교하지 않는다(채점 프롬프트 완화, 기존 문항 86개 표현 보정, 메일함이 두 배).
  - **카드 실험 몫 재측정**(`data-v11`의 카드 218개 = 모델 212·규칙 6, 형식 실패 0, 최종 실패 0, 카드 호출 1,713초/212회). 정답 v2(새 스레드 포함 80카드·206상태, 이미지 근거 결정 2개는 따로 뺌): 미결 맞힘 39/45, 종결 오판 15/161(9.3%), 판단 못함 6, 결정 0.53/0.32, 변경 0.31/0.41, 액션 0.50/0.36(상태 일치 0.36), 역할 0.48, 근거 통과 0.68, 답의 재료(인용 가능 / 결과 항목 뺌 / 안내 포함) 0.308/0.254/0.450(190문항). 같은 저장소를 정답 v1(기존 30카드·93상태)로 채점: 미결 12/13, 종결 오판 12/80, 결정 0.39/0.19, 변경 0.44/0.39, 액션 0.35/0.19, 역할 0.57 — v3 3회 범위 안이다. 처음 보는 스레드에서도 수준이 같아 v1.0.0에 맞춘 흔적은 없지만, 기준(종결 오판 약 6% 이하, 결정 0.8/0.6, 변경 0.8/0.5, 액션 0.7/0.5, 근거 통과 0.85, 역할 0.8)에는 여전히 크게 못 미친다.
  - **요약·정리 17문항(개발 4 + 검증 13) 첫 측정**: 답변 평균 32.2초, 호출 평균 20.8회, 출처 없는 사실 단위 0, 실패 0. 로컬 `gemma4:e4b` 판정이 17문항 중 13문항에서 형식 실패였다. 원인: 다룬 요점만 적고 나머지 요점·금지 항목을 빼며, 줄 번호가 단위 수를 넘기도 한다(예: 단위 4개에 7번). 읽기 규칙을 고쳤다(빠진 요점은 다루지 않음, 빠진 금지 항목은 단정하지 않음, 범위 밖 줄은 그 요점만 다루지 않음. 보내지 않은 번호·중복·칸 형식 오류만 실패, [설계](../design-docs/agent-qa-design.md#요약정리-문항-채점-p3-2026-11-19)). 같은 보고서를 다시 채점(`--rejudge`, 로컬): 판정 실패 2, **합격 3/15**(스레드 요약 2/9, 차종 정리 1/6), 필수 요점 포함률 56.0%, 틀린 요점 7개, 요점 출처 일치 59.0%, 선택 요점 16.7%. 판정 모델과 사람 채점의 일치율(기준 90%)은 아직 재지 않았으므로 이 숫자는 참고값이다. 답이 한두 줄로 짧은 문항이 있다(QA-V11-H1-08은 사실 단위 1개).
  - **요약 판정 모델 비교**(사용자 결정: 사람 채점 대신 luna와 비교). 같은 보고서를 `--rejudge --judge external`로 33초(17문항, 대체 0, 판정 실패 0): 합격 1/17, 필수 요점 포함률 32.4%, 틀린 요점 0, 요점 출처 일치 80.8%. gemma(판정 성공 15문항)와 판정이 같은 비율: 모델 판정 요점 40/63(63%, 키워드로 정한 14개 제외), 금지 항목 17/24(71%), 합쳐 66% — 기준 90%에 크게 못 미친다. 갈린 23요점 중 20개는 gemma만 다뤘다고 봤고, 금지 7개는 모두 gemma만 단정했다고 봤다. 조정자가 원문 대조로 확인한 QA-V11-H2-04(요점 4·금지 4)와 QA-V11-H1-06(모델 판정 요점 3)은 11개 모두 luna가 맞다. gemma는 한 문항에서 모든 요점을 다뤘다고 하면서 옛 값·다른 차종 금지 항목도 모두 단정했다고 해(서로 모순) 거의 일괄로 참을 낸다. 결론: 요약 문항 채점에 로컬 gemma는 쓸 수 없다.
- 2026-11-19: **사용자 결정: 요약 채점은 외부, 합격 기준 변경.** (1) "요약은 외부 api": 요약·정리 문항은 채점 방식과 상관없이 외부 채점(`gpt-6-luna`, 대체 `claude-haiku-5-5`)으로 판정한다. 사실 문항의 평소 채점은 로컬 그대로. (2) "전체를 75%로 하되 필수쪽은 50% 미만은 과락", 틀린 요점 0개는 유지: 합격 = 전체 요점 포함률 0.75 이상 + 필수 요점 포함률 0.5 이상 + 틀린 요점 0. 집계에 전체 요점 포함률(`summary_coverage`)을 더했다. 설계([요약·정리 문항 채점](../design-docs/agent-qa-design.md#요약정리-문항-채점-p3-2026-11-19))와 샘플 명세 요지 반영, 시험(합격 경계 5가지, 로컬 평가에서 요약만 외부·대체로 가는지) 추가. 검증: 빠른 2,007·느린 44·시간 47 통과, ruff·format·mypy·lint-imports 통과. 같은 17문항 보고서를 새 규칙으로 다시 채점(기본 `--judge local`, 요약 17문항 모두 `external`): **합격 1/17**(스레드 요약 1/10, 차종 정리 0/7), 요점 포함률 27.2%, 필수 29.1%, 틀린 요점 0, 요점 출처 일치 82.6%. 앞선 luna 채점(필수 32.4%)과 3점 차이는 같은 답을 다시 채점한 판정 흔들림이다.
- 2026-11-19: **T16 상세 설계 확정(확인 지점 5, 사용자 결정 넷 모두 권장안).** (1) 카드 진행 상태는 질문 탭에 보이지 않고 요청 항목의 원문 근거 문장만 보인다. (2) 요약·정리 질문의 칸 형식과 도구 순서를 `qa_main.md`에 가르친다. (3) 인용만 있는 전달의 검색 실패를 이번에 고친다(T17b 인용 조각 색인). (4) 프롬프트 조정의 3회 측정은 v1.1.0 개발 세트, 단계 판정은 v1.0.0 110문항 3회 + v1.1.0 검증 세트 1회. 반영: [질문 탭 명세](../product-specs/agent-qa-spec.md)(스레드 상태·요약 답 형식), [검색 명세](../product-specs/search-spec.md)(색인 단위), [질문 탭 설계](../design-docs/agent-qa-design.md)(스레드 상태의 카드·내용이 비슷한 스레드·넘칠 때 순서, 근거 찾기의 스레드 후보, 요약·정리 질문), [검색 색인 설계](../design-docs/search-index-design.md#인용-조각-p3-단계-3-2026-11-19), [적재 단계 구조화 설계](../design-docs/ingest-structuring-design.md#단계-3-카드-우선-질의), 이 계획의 T16·T17·T17p·T17b·T18과 측정 규칙. `okf_read`의 카드 문서는 계속 닫아 둔다.
- 2026-11-19: **T17b 병합**(`08b407c`, 작업 `627c881`, codex). 검색 스키마 v10, 원본 없는 인용을 실제 메일의 인용 조각(`part=quote`)으로 색인, 복원 메일 색인 행 삭제, 입력 지문이 바뀐 메일만 다시 색인. 질문 탭 메일 읽기·글자 찾기·근거 원천이 같은 인용 글을 본다. 샘플 v1.1.0 집계: 인용 조각 대상 18통(블록 18), 복원 메일 16통. 워커 검증 빠른 2,001·느린 15·시간 46, ruff·format·lint-imports·mypy 통과. 병합 뒤 검색·질문 시험 733 통과. 미검증: 뷰어의 `?chunk=` 강조가 `quote`를 파일 근거 분기로 보내는지(브라우저 확인 T19), 실측(T17b 측정). T17은 이 병합 위로 rebase 중(코드 한도 수정 `3bed31b` = 내용이 비슷한 스레드 5개와 별도 2개).
- 2026-11-19: **T17 코드 병합**(`7ef06e6`, 작업 `51cae13`·`fada13f`, codex, T17b 위로 rebase). 스레드 상태의 카드 요약·역할·한 줄(안내용), 항목은 원문 근거 문장만 다시 대조해 등록(rebase 때 카드 근거는 인용 부분이 아닌 새 본문에서 대조하도록 보강), 진행 상태 숨김, 내용이 비슷한 스레드 2개(관련 스레드 5개와 별도), 근거 찾기의 다른 스레드 후보 3개. 병합 뒤 질문·검색·해석 시험 930 통과, 빠른 2,031 통과, ruff·mypy·lint-imports 통과. **프롬프트 커밋 `d76eda4`(브랜치 `t17-card-query`에 남김)는 T17p 측정 뒤 병합을 정한다.**
- 2026-11-19: **T17p 기준 측정**(T17 전 코드 `4d2ce2d`, `data-v11`, 개발 세트 48문항 3회, 사실 로컬 채점·요약 외부 채점. 1회차는 메모리 부족으로 끊긴 22문항부터 이어 잼). 판정 정확 평균 26.0/43(24~28), 답변 정확 23.3, 출처 정확 30.0, 모름 6.7, 실패 0. 요약 합격 0/4(3회 모두), 요점 포함률 40.2%(29.8~48.2), 필수 45.0%, 틀린 요점 합 2개, 요점 출처 일치 91.7%. 질문당 입력 토큰 약 32,000. 필수 검사 0건. 다음: T17 코드+프롬프트(`d76eda4`)로 `data-v11` 사본에서 같은 3회.
- 2026-11-19: **T17p 측정**(T17 코드 + 프롬프트 `d76eda4`, `data-v11` 사본, 개발 세트 3회, 기준과 같은 채점). 판정 정확 평균 26.0/43(24~28, 기준과 같음. 문항별로는 오른 것 8·떨어진 것 7), 출처 정확 33.0(기준 30.0), 모름 7.0, 실패 0, 필수 검사 0건. 요약 합격 0.33/4(기준 0), 요점 포함률 35.9%(기준 40.2%), 필수 42.1%(45.0%), 틀린 요점 0(기준 합 2). 칸 제목은 12번 중 9번 썼으나 `thread_status`는 12번 중 5번만 불렀고 스레드 요약 한 문항(H1-08)은 한 번도 부르지 않았다. **질문당 입력 토큰이 사실 문항 30,924 → 39,073(+26%)**: 호출 13.5 → 15.4회, 호출당 2,293 → 2,540. 측정 규칙의 병합 조건(요약 합격·요점 포함률이 함께 오름)을 채우지 못해 프롬프트는 병합하지 않았다. 다음: T17b 실측(색인만 다시, 검색) 뒤 코드만(프롬프트 없이) 3회로 토큰 증가가 코드 몫인지 프롬프트 몫인지 가른다.
- 2026-11-19: **T17b 측정**(현재 통합 브랜치 코드, 사본에 `search.index`만 다시). `data-v11` 사본: 다시 색인 33초, 조각 807 → 809, 인용 조각 18개 생김, 복원 메일 조각 16 → 0. 검색 199문항 Recall@10 0.910 → 0.940, MRR 0.788 → 0.814, 모두 찾음 0.869 → 0.894. `quote_only_forward` 0/7 → 6/7(남은 1문항은 B14). 떨어진 문항: Recall@10 0개, 모두 찾음 1개(QA-D04-04 `same_attachment`, 2개 중 1개). `data-2b` 사본: 다시 색인 16초, 인용 조각 6개, 복원 메일 조각 6 → 0, 110문항 문항별 변화 없음(R@10 0.991 그대로, MRR 0.842 → 0.837). **수용 기준 통과**(6/7 이상, 한 문항 넘는 하락 없음).
- 2026-11-19: **T17 코드만 측정**(`a2667bb`, 프롬프트 없음, `data-v11` 사본, 개발 세트 3회). 판정 정확 평균 24.7/43(24~25, 기준 26.0, 코드+프롬프트 26.0), 모름 8.7(기준 6.7), 요약 합격 0.33/4, 요점 포함률 36.4%, 필수 41.2%, 틀린 요점 합 3, 필수 검사 0건. 사실 문항 입력 토큰 39,305/문항(기준 30,924, +27%), 호출 15.8회. 도구별로 사실 문항의 `explore`가 1.33 → 1.77회/문항(읽기 서브 에이전트 호출 8.4 → 10.0), `thread_status`는 0.04 → 0.06으로 거의 안 쓰임. 즉 토큰 증가는 프롬프트가 아니라 `find_evidence`의 다른 스레드 후보를 따라가는 `explore` 몫이고, `multi_hop`·`cross_thread_topic` 정답은 늘지 않았다. **결정(조정자): 근거 찾기의 스레드 후보를 뺀다(T17c)**. 설계 6번에 뺀 이유를 남겼다. 프롬프트는 후보 문장을 빼고 스레드 요약의 `thread_status` 호출을 강하게 고쳐 T17c 뒤 다시 잰다.
- 2026-11-19: **T17c 코드 병합**(`823083c`, 작업 `fe2513f`, codex). `find_evidence`의 다른 스레드 후보 전달·출력·근거 등록 제거(검색 평가 지표용 후보 계산은 `features/search/query.py`에 남김), 시험 2개 지우고 `test_find_evidence_output_has_no_thread_candidates` 추가. 워커 검증 빠른 2,018·느린 15·시간 46, 정적 검사 통과. 병합 뒤 질문·검색 시험 750 통과, mypy 통과. 고친 프롬프트 `7ab3ee3`(브랜치 `t17c-trim`, 후보 문장 빼고 "스레드 요약에 답하기 전에 반드시 thread_status를 한 번 호출하라" 더함)은 개발 세트 3회(`qa-v11-dev-t17c2`) 뒤 결정한다.
- 2026-11-19: **T17c + 고친 프롬프트 측정**(`7ab3ee3`, `data-v11` 사본, 개발 세트 3회). 판정 정확 평균 26.3/43(26~27, 기준 26.0), 모름 8.0, 요약 합격 0.33/4, 요점 포함률 37.7%(기준 40.2%), 필수 46.2%(기준 45.0%), 틀린 요점 0, 필수 검사 0건. 사실 문항 입력 토큰 34,918/문항(기준의 113%), 호출 14.2회, `explore` 1.52회/문항. 스레드 요약에서 `thread_status`를 부른 비율 4/6(T17p 2/6). 병합 조건 중 토큰(105% 이내)과 요점 포함률(기준 이상)을 채우지 못해 프롬프트는 병합하지 않았다. 네 측정 비교: 기준 26.0·0/4·40.2%·100%, 코드만 24.7·0.33·36.4%·127%, 코드+프롬프트 26.0·0.33·35.9%·126%, 후보 뺀 코드+고친 프롬프트 26.3·0.33·37.7%·113%(판정 정확·요약 합격·요점 포함률·사실 토큰). 요약 요점 포함률은 칸 형식과 `thread_status` 호출로 오르지 않았다(답이 짧음). 사용자 결정을 받는다.
- 2026-11-19: **요약 4문항 기준 모델 확인**(사용자 결정 "외부 모델로 요약 확인"). 질문 단계를 `nvidia/nemotron-3.5-super-vl`로(`config-v11-ref`, 메인 호출 상한 8·시간 90초 그대로), `data-v11` 사본, 요약 채점은 외부(luna), 3회씩. 프롬프트 없음(`823083c`): 합격 평균 1.67/4(5/12), 요점 포함률 59.2%, 필수 66.7%, 틀린 요점 0, 시간 초과 1/12. 고친 프롬프트(`7ab3ee3`): 합격 1.33/4, 포함률 44.2%, 시간 초과 4/12(H2-07 3회 모두). 끝난 답만 보면 두 쪽 포함률이 비슷하다(H1-08 0.75, H1-12 0.4~0.6, H2-08 0.6~0.8, H2-07 0.43). 로컬(gemma4:e4b) 같은 조건은 합격 0~0.33, 포함률 36~40%. **판단**: 요점 포함률은 주로 모델 크기에 달려 있고(40% → 60%), 프롬프트는 큰 모델에서도 이득이 없고 도구 호출을 늘려 시간 초과를 키운다. 큰 모델도 차종 정리(H2-07)는 0.43에 머문다.
- 2026-11-19: **요약 문항 호출 한도 확인**(사용자 질문 "호출 한도를 늘리면 효과가 있나요?", 지금 코드 `823083c`, 프롬프트 없음, 요약 4문항 3회, 로컬). 기본 한도(메인 8회·90초): 합격 0/12, 요점 포함률 37.6%, 필수 42.5%, 상한 도달 4/12. 한도 16회·180초: 합격 2/12, 포함률 48.8%, 필수 56.7%, 상한 도달 0, 평균 메인 호출(7.25)·시간(32초)·입력 토큰은 같음. 오른 몫은 주로 차종 정리 H2-08(0.2~0.4 → 0.6~0.8). 문항 4개라 흔들림이 크다. 기준 모델 한도 확인은 진행 중.
- 2026-11-19: **사용자 결정: T17 마무리 뒤 T18을 생략하고 T19로 P3를 마무리한 다음, P3 개선 단계를 새로 둔다.** P3 개선 단계는 그때 상태를 기준선으로 측정하고 개선할 만한 것을 도출한다. 요약 프롬프트는 병합하지 않는다(사용자 결정). T17 단계 표시·T17p·T18(생략 사유)·T19 선행을 고쳤고, 설계 문서의 단계 3 통과 기준 아래에 판정하지 않았음을 적었다. 숨김 세트는 P3 개선 단계 끝으로 넘긴다. 프롬프트 브랜치 `t17-card-query`(`d76eda4`)·`t17c-trim`(`7ab3ee3`)은 개선 단계 참고용으로 남긴다. P3 개선 단계로 넘길 후보(측정 근거 있음): 요약 질문의 호출·시간 한도, 요약만 큰 모델로 보내기, 질문당 토큰(단계 3 코드 몫), `thread_state`·`multi_hop`·`same_attachment`·`vehicle_context` 약점, 인용만 있는 전달 B14, 옛 측정의 새 채점 프롬프트 재채점.
- 2026-11-19: **요약 문항 호출 한도, 기준 모델**(같은 코드·조건, `config-v11-ref-lim` 메인 16회·180초): 합격 5/12(기본 한도 5/12), 요점 포함률 63.1%(59.2%), 필수 72.9%(66.7%), 시간 초과 0(1), 틀린 요점 0, 평균 메인 호출 4.1회. 큰 모델에서는 한도가 시간 초과만 막고 합격은 그대로다. 로컬은 한도를 늘리면 합격 0 → 2/12, 포함률 37.6 → 48.8%. 정리: 요약 품질은 모델 크기 몫이 가장 크고(로컬 38~49% / 기준 모델 59~63%), 한도는 로컬에서 도움이 될 수 있다. P3 개선 단계 후보로 넘긴다.
- 2026-11-19: **P3 첫 묶음 완료**(사용자 브라우저 확인·승인). T19: 문서 동기화(ARCHITECTURE·개요서·CHANGELOG·AGENTS·회사 PC 확인 G절), 전체 검증과 옵트인 로컬 모델 시험(낡은 시험 2개 고침), 유출 확인, `master` 병합, 회사 전달 묶음(README 템플릿에 P3 안내: 새 기능, 첫 야간 실행, 문맥 길이 맞추기, 확인 항목). 위쪽에 체크하지 않고 남은 칸(T4·T8·T12·T18 등)은 진행 기록의 결과·결정으로 대신하거나(T4·T8·T12) 생략했다(T18). **남은 문제**(P3 개선 단계로 넘김): 단계 3 판정과 최종 판정(기준 모델) 미실시, 사실 문항 질문당 토큰 증가(개발 세트 기준 113~127%, 지금 코드만의 값은 미측정), 스레드 카드 품질(결정 정밀도·재현율 약 0.5/0.3, 종결 오판 9%), 요약·정리 문항(로컬 포함률 약 38%, 합격 0~2/12, 한도·모델 크기에 민감), 약한 유형(`multi_hop`·`same_attachment`·`vehicle_context`·`open_request`·`thread_state`), 인용만 있는 전달 B14, 옛 측정의 새 채점 프롬프트 재채점, codex 외부 호출 토큰 미기록, 검색 규모 측정 결과(`search-scale.json`) 미보고, 문서 계보 9문항 로컬 기준 미달. 회사 PC 확인(G절)은 전달 뒤.
