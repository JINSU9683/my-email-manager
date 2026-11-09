---
type: Design
title: 초기 구축과 메일 원천 관리
description: 초기 구축 화면 흐름, 서버 안 작업 스레드와 적재 순서(빌드), 진행률·일시정지·실패 재시도 API, PST 추가·등록 해제, 임베딩 모델 선택·내려받기, 검색 색인 다시 만들기
status: accepted
last_updated: 2026-11-10
---

# 초기 구축과 메일 원천 관리

[초기 구축 명세](../product-specs/initial-build-spec.md)를 구현하는 방법이다(P0 8단계). 작업 실행기는 [모듈 구조](module-structure-design.md)의 "작업 실행"·"실행 모델", 색인은 [검색 색인 생성](search-index-design.md)을 따른다.

## 범위

- 초기 구축 1~5단계 화면과 API, 구축 뒤 "메일 원천" 화면, 설정 → 고급의 "검색 색인 처음부터 다시 만들기".
- 6단계(작업 스케줄러 등록)는 스케줄러가 부를 `mailmgr run hourly|nightly`와 함께 9단계에서 만든다. 8단계 화면에는 "다음 단계에서 연결" 안내만 둔다.
- 단계별 LLM 모델 배정 화면은 P2 설정 탭이다.

## 위치

여러 기능 모듈(수집, 등재 판정, 첨부, 해석, 검색)과 공용 핵심(LLM, 임베딩, 작업 실행기)을 엮는 일이라 조립 계층 `app/build/`에 둔다. 기능 모듈끼리 import하지 않는 규칙은 그대로다.

| 파일 | 하는 일 |
|---|---|
| `app/build/worker.py` | 서버 안 작업 스레드, 빌드 실행·일시정지·재개 |
| `app/build/env.py` | 환경 점검(GPU, Outlook, Ollama, 디스크) |
| `app/build/models.py` | 임베딩 후보 표, 내려받기와 진행률, 로컬 폴더 검사 |
| `app/build/dialogs.py` | Windows 파일 열기 창(별도 프로세스) |
| `app/build/api.py` | 화면용 API |
| `app/schema.py` | app 소유 표: `setting`, `build`, `build_step` |

## 작업 스레드와 빌드

- 서버는 시작할 때 실행 잠금(`run.lock`)을 잡는다. 서버 프로세스 안에 **작업 스레드 하나**를 두고, 이 스레드가 자기 저장소 연결로 작업을 차례로 돌린다. 웹 요청은 지금처럼 이벤트 루프 스레드의 연결을 쓴다.
- **빌드**는 순서가 정해진 작업 묶음이다. 종류는 `initial`(초기 적재), `pst_add`(PST 추가), `rebuild_index`(검색 색인 다시 만들기)다.
- 초기 적재와 PST 추가의 순서: PST 적재(PST마다 한 단계) → 정규화 → 등재 판정 → 첨부 텍스트 추출 → 해석(해석 시간대 안에서만, 최근 메일부터, [해석 시간대와 처리 순서](attachments-design.md#해석-시간대와-처리-순서)) → 메일 Markdown → 검색 색인. 낮에 초기 구축을 하면 해석 없이 끝나고 첫 야간 작업부터 며칠에 걸쳐 해석된다. Outlook 폴더를 골랐으면 PST 적재 다음에 COM 전체 읽기를 넣는다. 정규화부터는 이벤트·표를 보고 처리할 것만 고르므로, PST 추가 때도 새 메일만 처리된다.
- `build`(종류, 상태 queued·running·paused·done·failed, 만든 시각)와 `build_step`(빌드, 순번, 작업 종류, 매개변수, `job_id`)에 기록한다. 단계의 실제 진행은 작업 실행기의 `job`·`job_checkpoint`·`job_failure`가 갖는다.
- 작업 스레드는 큐에 있는 빌드를 하나씩 꺼내 단계를 차례로 돌린다. 한 번에 빌드 하나만 돈다. 화면에서 PST를 더 추가하면 새 빌드가 큐에 들어간다.
- 작업 핸들러는 빌드마다 새로 만든다. 초기 구축에서 고른 임베딩 모델 설정을 읽어야 하기 때문이다.
- **일시정지**는 지금 단계의 작업에 멈춤 요청을 넣고, 다음 묶음 경계에서 멈춘다. **재개**는 같은 작업을 이어서 돌린다.
- 서버를 다시 켜면 running 상태였던 빌드를 이어서 돌린다(강제 종료 이어하기). paused는 사용자가 재개할 때까지 둔다.
- 단계가 실패로 끝나면(묶음 전체 실패, 예: Ollama 연결 실패) 빌드는 failed가 되고, 화면의 "다시 시도"가 그 단계부터 이어 한다.
- GPU 임대는 한 작업 스레드 안에서 쓰므로 빌드 동안 하나의 임대 객체를 함께 쓴다.

## 실패 항목 다시 시도

- 화면은 빌드의 단계별 실패 항목(`job_failure`, 해결 안 됨)을 보여 준다. 항목 이름은 단계마다 사람이 읽을 수 있게 바꾼다(예: PST 이름·폴더·제목, 메일 제목, 파일 이름).
- "다시 시도"는 그 단계의 작업을 매개변수 `retry_failed=true`로 새로 큐에 넣는 빌드(`retry`)다. 이 매개변수를 받은 핸들러는 자기 실패 항목만 다시 고른다.
  - PST 적재: `job_failure.item_ref`에 기록된 메시지 위치만 다시 읽는다.
  - 이미지·첨부 해석, 메일 해석: 자기 표에서 `failed`(·`refused`)인 항목을 다시 고른다.
  - 그 밖의 단계: 처리 대상을 표에서 다시 고르므로 그냥 다시 돈다.
- 다시 성공한 항목의 `job_failure`는 `resolved = 1`이 된다.

## 화면 흐름

상단 탭은 구축 전 "초기 구축", 구축이 끝나면(설정 `setup.completed_at`) "메일 원천"이 된다.

| 단계 | 화면 | 다음으로 넘어가는 조건 |
|---|---|---|
| 1. 환경 점검 | GPU 이름·VRAM, Outlook 설치·실행 여부, Ollama 실행과 필요한 모델(`gemma4:e4b`, `qwen3-vl:8b-instruct`) 유무, 데이터 폴더 디스크 여유. 항목마다 정상·주의·문제와 해결 안내(예: `ollama pull …`) | 문제 항목이 있어도 넘어갈 수 있되 경고 |
| 2. 임베딩 모델 | 후보 표(크기, 필요 VRAM, 한국어 점수, 라이선스), 기본 KURE-v3, "이후 변경 불가" 경고, 내려받기 진행률 또는 로컬 폴더 지정 | 모델이 준비됨(캐시 또는 폴더) |
| 3. LLM 연결 | 로컬 Ollama 상태, 사내·외부 endpoint 추가(이름, 주소, 방식, 허용 데이터 등급, API 키)와 연결 시험 | 로컬 Ollama 연결 성공 |
| 4. 메일 원천 | PST 추가(찾아보기·경로 붙여넣기, 여러 개), 목록과 상태(추가됨·이미 등록됨·Outlook이 사용 중이라 대기), "Outlook 폴더 불러오기"와 폴더 선택(받은편지함·보낸편지함 기본 체크) | PST 하나 이상 또는 Outlook 폴더 하나 이상 |
| 5. 초기 적재 | 시작 버튼, 단계별 진행률(처리 수/전체, 실패 수), 일시정지·재개, 단계별 실패 목록과 다시 시도. 적재를 시작한 뒤에는 접힌 "정기 실행 먼저 등록"으로 6단계의 등록 화면을 미리 쓸 수 있다 | 빌드 완료 |
| 6. 일정 등록 | 9단계에서 연결한다는 안내 | — (완료 버튼으로 구축 끝) |

- 화면은 진행 중일 때 1초마다 빌드 상태를 다시 읽는다.
- **정기 실행 먼저 등록**: 메일이 많으면 초기 적재가 하루를 넘길 수 있어 회사 PC 점검(1시간 작업, 02:00 작업, 아침 알림)을 기다리게 된다. 등록만 먼저 하고 구축 완료(`setup.completed_at`)는 적재가 끝난 뒤 6단계에서 한다. 서버가 떠 있으면 정기 실행은 요청만 하고, 같은 종류의 대기 빌드가 있으면 새로 만들지 않으므로(9단계) 초기 적재 뒤에 한 번씩만 줄을 선다.
- **잠긴 PST**: 초기 적재·PST 추가 빌드의 PST 단계가 잠김(`pending_locked`)으로 실패하면 빌드를 실패로 끝내지 않는다. 그 단계를 "Outlook이 사용 중이라 건너뜀"으로 기록하고 다음 단계로 간다. 야간 작업과 "지금 다시 시도"가 나중에 읽는다.
- 1~4단계는 적재를 시작하기 전까지 되돌아가 고칠 수 있다. 임베딩 모델은 첫 색인이 기록되면(설정 `embedding.model` 고정) 바꿀 수 없다.
- 메일 원천 화면: 원천별(PST·Outlook) 이름, 경로, 상태, 메일 수, 마지막 읽은 시각, PST 추가, 등록 해제, 현재·최근 빌드 진행률과 실패 목록.

## PST 추가와 등록 해제

- 추가는 기존 `register_pst`를 쓴다. 결과를 화면에 그대로 보인다: 새로 추가됨, 이미 등록된 PST(경로가 바뀌었어도 스토어 키가 같으면 알림, 메일 수 늘지 않음), Outlook이 사용 중이라 대기(`pending_locked`).
- 구축 뒤 추가하면 `pst_add` 빌드를 바로 큐에 넣는다. 대기 상태 PST는 야간 작업(9단계)이 Outlook이 꺼졌을 때 읽고, 화면의 "지금 다시 시도"로도 읽을 수 있다.
- 등록 해제는 원천 상태를 `unregistered`로 바꾸기만 한다. 메일·사본 위치는 지우지 않으므로 그 PST에만 있던 메일도 계속 검색된다.

## 임베딩 모델 선택과 내려받기

| 후보 | 모델 | 크기 | 필요 VRAM(추정) | MTEB-ko v2 | 라이선스 |
|---|---|---|---|---|---|
| KURE-v3(기본) | `nlpai-lab/KURE-v3` | 1.1B | 3GB | 0.8027 | Apache-2.0(상위 모델 OpenMDW-1.1) |
| KURE-v1 | `nlpai-lab/KURE-v1` | 568M | 2GB | 0.7616 | MIT |
| arctic-ko | `dragonkue/snowflake-arctic-embed-l-v2.0-ko` | 568M | 2GB | 모델 카드에 같은 기준 없음 | Apache-2.0 |
| Qwen3-Embedding-4B | `Qwen/Qwen3-Embedding-4B` | 4B | 10GB | 모델 카드에 같은 기준 없음 | Apache-2.0 |

- 값은 [한국어 검색 참고 자료](../references/korean-retrieval-reference.md)와 PoC-4에서 온다. 필요 VRAM이 이 PC GPU보다 크면 고를 수 없게 막는다.
- 모두 1024차원으로 저장한다(`truncate_dim=1024`). 실제 동작은 KURE-v3로만 확인한다.
- 내려받기는 Hugging Face 캐시로 받고, 진행률은 받은 바이트/전체 바이트로 보인다. 모델 파일만 받으며 메일 데이터는 나가지 않는다.
- 회사 PC처럼 인터넷이 막혀 있으면 "로컬 모델 폴더 지정"으로 복사해 온 모델 폴더 경로를 넣는다. 폴더에 sentence-transformers 설정 파일이 있는지 검사한다.
- 고른 모델은 설정 `embedding.model`에 이름 또는 폴더 경로로 기록한다. 첫 색인 전까지는 바꿀 수 있다.

## LLM 연결

- 기본 로컬 endpoint(Ollama)는 이미 설정 표에 있다. 화면은 연결 상태와 필요한 모델 유무를 보인다.
- endpoint 추가는 기존 `save_endpoint`, 키 저장은 Windows 자격 증명 관리자(`mailmgr:<이름>`)다. API는 키를 받기만 하고 돌려주지 않는다. 연결 시험은 `mailmgr llm test`와 같은 경로다.
- 외부 API는 허용 데이터 등급이 `public`이면 회사 메일 단계에 쓰이지 않는다(게이트웨이가 막는다). 화면에도 그 뜻을 적는다.

## Outlook 폴더

- "Outlook 폴더 불러오기"를 누를 때만 COM으로 계정(스토어)과 폴더 트리를 읽는다. 폴더 이름·경로·메일 수만 읽고 메일 내용은 읽지 않는다. Outlook이 꺼져 있으면 기존 자동 실행 규칙([ADR-0004](adr/0004-outlook-access-and-ingestion.md))을 따른다.
- 고른 폴더는 기존 `register_outlook`으로 원천·감시 폴더에 기록한다.
- Outlook에 연결된 PST(스토어 파일이 `.pst`)는 스토어 줄에 "PST 파일(Outlook에 연결됨)"을 표시하고, 메일이 많으면 Outlook을 통해 한 통씩 읽어 오래 걸린다고 안내한다. 빠르게 하려면 Outlook을 끈 상태에서 그 PST를 복사해 PST 원천으로 추가한다(Outlook이 연 PST는 잠겨 있어 직접 읽을 수 없다). 고른 폴더의 메일 수 합계도 보인다.

## 파일 열기 창

- "찾아보기"는 서버가 같은 PC에서 Windows 파일 열기 창을 띄운다(여러 개 선택, `*.pst` 필터, 맨 위 창). tkinter를 별도 프로세스로 띄워 서버 스레드와 섞이지 않게 하고, 고른 경로만 받는다.
- 경로를 직접 붙여 넣는 칸도 둔다. 서버는 경로가 실제 `.pst` 파일인지 검사한다. 원본 PST는 읽기만 하고 쓰거나 잠그지 않는다([보안](../SECURITY.md)).

## 검색 색인 처음부터 다시 만들기

- 설정 탭 → 고급에 둔다. 경고(시간, 의미 검색 중지, 다른 데이터는 유지)를 보이고, 확인 칸을 체크해야 실행 버튼이 켜진다. API도 확인 값이 없으면 거부한다.
- 이때만 임베딩 모델을 다시 고를 수 있다(2단계와 같은 후보·내려받기).
- 실행하면 `rebuild_index` 빌드가 `index_source`·`index_chunk`·`chunk_vec`·`mail_fts`와 설정 `embedding.model`·`embedding.dim`을 비우고 새 모델을 기록한 뒤 검색 색인 작업을 돈다. 비우는 일은 search 모듈이 자기 표에 대해 제공하는 함수로 한다.

## API

모두 `127.0.0.1` 전용이고 기존 Host·Origin 검사를 거친다.

| 메서드·경로 | 하는 일 |
|---|---|
| `GET /api/setup` | 구축 완료 여부, 현재 단계, 고른 임베딩 모델, 모델 고정 여부 |
| `GET /api/setup/env` | 환경 점검 결과 |
| `GET /api/embedding/candidates` · `POST /api/embedding/select` · `GET /api/embedding/download` | 후보 표, 선택(이름 또는 폴더)과 내려받기 시작, 내려받기 진행률 |
| `GET /api/llm/endpoints` · `POST /api/llm/endpoints` · `POST /api/llm/endpoints/{name}/test` | endpoint 목록(키 값 없음), 추가·수정(키 포함 가능), 연결 시험 |
| `GET /api/sources` · `POST /api/sources/pst` · `POST /api/sources/pst/browse` · `POST /api/sources/{id}/unregister` | 원천 목록, PST 추가(경로 목록), 파일 열기 창, 등록 해제 |
| `POST /api/outlook/folders` · `POST /api/sources/outlook` | Outlook 폴더 트리 읽기, 감시 폴더 등록 |
| `POST /api/builds` · `GET /api/builds/current` · `POST /api/builds/{id}/pause` · `POST /api/builds/{id}/resume` | 빌드 시작(initial·pst_add), 진행률(단계별 처리 수·전체·실패 수), 일시정지·재개 |
| `GET /api/builds/{id}/failures` · `POST /api/builds/{id}/retry` | 단계별 실패 항목, 실패 항목 다시 시도 |
| `POST /api/setup/complete` | 구축 완료 기록 |
| `POST /api/index/rebuild` | 검색 색인 다시 만들기(확인 값과 모델 필요) |

## 시험

- 빌드: 단계 순서, 일시정지·재개, 서버 재시작 뒤 running 빌드 이어하기, 단계 실패 뒤 다시 시도, 실패 항목 다시 시도(PST 적재·해석), 큐에 쌓인 빌드 차례 실행. 가짜 핸들러와 가짜 임베딩을 쓴다.
- API: 각 경로의 정상·거부(확인 값 없음, 고정된 모델 변경, 잘못된 경로), 키 값이 응답에 나오지 않음.
- PST: 샘플 사본으로 추가 → 같은 PST 재추가 시 "이미 등록됨"·메일 수 그대로 → 등록 해제 뒤에도 메일과 색인 유지(명세 수용 기준).
- 화면: 타입 검사·lint·빌드, 그리고 리뷰어가 브라우저로 1~6단계를 따라가 본다(샘플 사본 데이터 폴더).
