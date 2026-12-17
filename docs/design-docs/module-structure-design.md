---
type: Design
title: 모듈 구조
description: 패키지 구조, 공용 핵심의 포트·이벤트, 작업 실행 방식, import 규칙 계약
status: accepted
last_updated: 2026-12-17
---

# 모듈 구조

[ADR-0005](adr/0005-modular-monolith.md)의 공용 핵심·기능 모듈 경계를 코드 구조로 옮긴다. 목표는 세 가지다. 기능 모듈이 서로를 import하지 않는다. 어떤 단계가 중간에 멈춰도 다시 실행하면 이어진다. 경계를 사람이 아니라 도구가 검사한다.

## 저장소 배치

```
pyproject.toml, uv.lock          # Python 3.12, 해시 고정 lock
src/mailmgr/
  core/                          # 공용 핵심: 기능 모듈이 의존하는 유일한 곳
    store/                       # 메일 저장소: SQLite 연결·마이그레이션·저장소 함수, 원본 파일 보관소
    events/                      # 이벤트 정의와 발행·구독(아웃박스)
    jobs/                        # 작업 실행기, 진행 위치, 실패 격리, 전역 실행 잠금, GPU 순서
    llm/                         # LLM 게이트웨이, endpoint 설정, 자격 증명
    embedding/                   # 로컬 임베딩 모델(고정, ADR-0008)
    outlook/                     # Outlook 프로세스 수명 관리(자동 실행·종료 규칙, COM 재시도)
    markdown/                    # Markdown 공용 순수 함수(평문 변환, 근거 문장 글자 비교 excerpt — 질문 탭과 스레드 카드가 함께 쓴다)
    ports/                       # 기능 사이에 필요한 포트(Protocol) 정의
    config/                      # 설정 폴더와 사용자 프로필
    file_skip.py                 # 첨부 확장자 거르기 규칙(첨부·해석·검색·질문이 함께 쓴다)
  features/
    ingestion/                   # 수집·정규화(메일별 Markdown 포함)
    triage/                      # 등재 판정, 판단 요청, 제외함
    attachments/                 # 첨부 텍스트 추출·압축 파일 열기·이미지 크기와 장식 판별(정규화층)
    interpretation/              # 이미지·첨부 설명, 본문과의 관계, 메일 요약, 메일 해석 문서, 스레드 카드, 서명 칸, 인물 카드(AI층)
    search/                      # P0: 색인(키워드·벡터) 생성, P1: 검색
    viewer/                      # P1: 메일 뷰어, 메일함 목록
    qa/                          # P2: 질문 탭 에이전트, 질문 대화, 답변 평가
  prompts/                       # LLM 단계 기본 프롬프트
  skills/                        # 질문 에이전트의 기본 스킬
  app/                           # 조립 지점: 설정 읽기, 의존성 연결, FastAPI 앱, CLI
    model_host/                  # 모델 자식 프로세스와 통신하는 어댑터
web/                             # React + TypeScript (Vite)
poc/                             # PoC 스크립트(제품 코드가 import하지 않는다)
tests/                           # 모듈별 단위 테스트, 수용 기준 테스트
```

### 기능 모듈 안쪽

필요한 만큼만 나눈다. 작은 모듈은 `service.py` 하나여도 된다.

| 위치 | 담는 것 | 의존 가능 |
|---|---|---|
| `domain/` | 순수 규칙(스레드 복원, 인용 분리, 장식 이미지 판별, 판정 규칙). 입출력이 없다. | 표준 라이브러리, `core.ports`의 자료형 |
| `service.py` | 사용 사례(묶음 처리, 이벤트 구독 처리) | `domain`, `core.*` |
| `adapters/` | 외부 라이브러리 감싸기(pypff, COM, python-docx·openpyxl·pypdfium2, Pillow, Ollama 등) | 외부 라이브러리 |
| `api.py` | 이 모듈의 FastAPI 라우터 | `service` |

도메인 규칙을 순수 함수로 두는 이유는, 스레드·인용·판정 규칙이 가장 자주 바뀌고 실제 메일 없이 합성 데이터로 시험해야 하기 때문이다.

## 공용 핵심

### 메일 저장소 (`core.store`)

SQLite 파일 하나와 원본 파일 폴더를 관리한다. 표 구조는 [데이터 모델](data-model-design.md)에 있다.

- 연결은 WAL 모드이며, 쓰기는 작업 실행기 프로세스만 한다(아래 실행 모델).
- 기능 모듈은 SQL을 직접 쓰되 자기 모듈이 소유한 표에만 쓴다. 다른 모듈 소유 표는 읽기만 한다. 소유 관계는 데이터 모델 문서의 표 목록에 적고, 테스트로 검사한다.
- 트랜잭션은 `store.batch()` 하나로만 연다. 묶음의 데이터, 진행 위치, 발행 이벤트가 같은 트랜잭션에 들어간다.

다른 모듈 표를 읽는 것까지 막지 않은 이유: 1인용 단일 프로세스에서 조회마다 포트를 두면 코드만 늘고 얻는 것이 없다. 쓰기를 소유 모듈로 제한하는 것만으로 데이터가 어디서 바뀌는지 추적할 수 있다.

### 이벤트 (`core.events`)

이벤트는 메모리 안 호출이 아니라 **같은 트랜잭션에 기록하는 아웃박스 표**다. 구독자는 자기 커서(마지막으로 처리한 이벤트 번호)를 갖고, 처리 결과와 커서를 한 트랜잭션에 저장한다.

| 이벤트 | 발행 | 주요 구독 |
|---|---|---|
| `mail.captured` 메일 수집됨(새 메일, 원본 변경) | 수집 | 정규화(같은 모듈) |
| `mail.normalized` 정규화 완료 | 수집 | 선별 |
| `mail.triaged` 등재 상태가 정해지거나 바뀜(등재·기록 전용·제외) | 선별 | 첨부 처리, 색인, 메일 Markdown |
| `attachment.text_ready` 첨부 텍스트·이미지 정보 준비됨 | 첨부 처리 | 메일 Markdown, 메일 해석, 색인 |
| `mail.interpreted` 메일 해석 문서가 만들어지거나 바뀜 | 메일 해석 | 메일 Markdown(링크), 색인 |
| `thread.interpreted` 스레드 카드가 만들어지거나 바뀌거나 지워짐(payload `thread_id`만, `mail_id` 없음 — 메일별 판 기록 트리거가 메일 작업을 다시 깨우지 않게) | 메일 해석 | 메일 Markdown(스레드 문서의 카드 링크) |
| `copy.changed` 사본 위치·상태 변화(이동, 메일함에서 삭제, PST 등록 해제) | 수집 | 메일 Markdown |
| `decision.answered` 판단 응답 | 선별(판단함) | 선별, 이후 P3·P4 기능 |
| `mail.purged` 완전 삭제 | 저장소 | 모든 모듈(자기 표 정리) |

qa(질문 탭)는 `mail.purged`를 구독해 `chat.db`에 반영한다. 삭제나 출처 교체 결과와 구독 커서를 같은 트랜잭션에 저장한다. [질문 탭 문맥 관리의 저장소 설계](qa-context-management-design.md#chatdb)

메모리 이벤트 버스를 쓰지 않는 이유: 수집 묶음이 커밋된 직후 프로세스가 죽으면 메모리 이벤트는 사라지고, 그 메일은 영영 판정·색인되지 않는다. 아웃박스는 같은 트랜잭션에 남으므로 재시작 뒤 이어서 처리된다. 구독 처리는 같은 이벤트를 두 번 받아도 결과가 같게(멱등) 만든다.

### 작업 실행기 (`core.jobs`)

모든 무거운 처리는 작업(job)으로 돈다. 작업은 "다음 묶음 가져오기 → 처리 → 한 트랜잭션으로 저장" 반복이다.

- **묶음과 진행 위치**: 작업마다 진행 위치(커서)를 갖는다. PST 적재는 (폴더 경로, 메시지 순번), 이벤트 구독은 마지막 이벤트 번호다. 묶음 크기 기본 50통.
- **실패 격리**: 한 항목에서 예외가 나면 그 항목만 실패 목록에 넣고 묶음의 나머지를 저장한다. 실패 목록은 UI에서 보고 다시 시도한다.
- **일시정지·재개**: 묶음 사이에서 일시정지 요청을 확인한다. 진행 위치가 저장돼 있으므로 강제 종료도 일시정지와 같게 이어진다.
- **GPU 순서**: GPU를 쓰는 단계(임베딩, 비전 모델)는 GPU 임대를 받아야 한다([검색 색인 생성](search-index-design.md#gpu-순서)). 임대를 넘길 때 Ollama 모델을 내린다(`keep_alive: 0`). 8GB GPU에 두 모델을 함께 올릴 수 없기 때문이다(PoC-6).

### 실행 모델

한 PC에서 웹 서버와 작업 스케줄러 호출이 동시에 일어날 수 있다. SQLite 쓰기 충돌을 피하려고 **작업 실행은 한 프로세스만** 한다.

- 데이터 폴더의 잠금 파일로 실행권을 잡는다. 잠금을 가진 프로세스만 쓰기 작업을 실행한다.
- 웹 서버가 떠 있으면 웹 서버가 실행권을 갖는다. 작업 스케줄러가 부른 CLI(`mailmgr run hourly`)는 서버에 작업을 요청하고 바로 끝난다.
- 웹 서버가 없으면 CLI가 실행권을 잡고 작업을 직접 돈 뒤 끝난다.
- 웹 요청 처리는 읽기 연결만 쓴다. 사용자 조작으로 생기는 쓰기(판단 응답, 설정)는 짧은 트랜잭션으로 같은 프로세스 안에서 처리한다.

### LLM 게이트웨이 (`core.llm`)

- 기능 모듈은 `llm.invoke(conn, stage, messages)`만 부른다. 실행 기록이 호출한 쪽 트랜잭션에 함께 들어가도록 연결을 넘긴다. 단계 설정(endpoint, 모델, effort, 시스템 프롬프트)은 게이트웨이가 찾는다.
- 호출은 메일 종류에 관계없이 사용자가 선택한 endpoint로 보낸다. 게이트웨이의 `data_class` 인자와 `DataClass` 형식, `Endpoint.allowed` 필드는 제거됐다. `settings.yaml`에 남은 옛 `allowed` 키는 `EndpointDocument`가 읽을 때 무시한다. 대외 API 접근 제한은 실행 환경의 네트워크 정책을 따른다([ADR-0012](adr/0012-network-managed-api-access.md)).
- 응답과 함께 실행 기록 번호(`ai_run`: 단계, endpoint, 모델, 프롬프트 버전, 시각, 토큰 수)를 돌려준다. AI층 결과는 이 기록을 함께 저장한다.
- API 키는 Windows 자격 증명 관리자에서 읽는다(대상 이름 `mailmgr:<이름>`). 설정 표에는 자격 증명 이름만 둔다.
- 연결은 LangChain `ChatOpenAI`·`ChatAnthropic`·`ChatGoogleGenerativeAI`(연결 종류 `gemini`)로 한다. effort는 두 클라이언트의 `reasoning_effort`로 넘긴다(Claude는 요청의 `output_config.effort`). Claude 방식에는 temperature를 보내지 않는다(최신 모델은 샘플링 인자를 거부한다). 공급사 차이는 이 모델 생성과 도구 호출 메시지 복사에서만 다룬다([질문 탭 설계](agent-qa-design.md#도구-호출-인터페이스-corellm)).
- OpenAI 호환 연결(로컬 Ollama 제외)에서 단계의 생각이 끔(`thinking=false`)이면 요청 본문에 `chat_template_kwargs: {"enable_thinking": false}`를 넣는다. 단, OpenAI 공식 주소(`api.openai.com`)는 이 인자를 받지 않으므로 넣지 않는다. 근거: NVIDIA API의 Nemotron 3.5 Super VL은 기본으로 생각을 켜고 `reasoning_effort`로 꺼지지 않아, 출력 한도(1,024토큰)를 생각에 다 써 후보 판정이 매번 실패했다(2026-11-15 수동 시험 74회). 이 인자는 NVIDIA·vLLM·SGLang 계열 서버의 대화 템플릿 규약이며, 넣으면 같은 질의의 출력이 138토큰에서 16토큰으로 줄었다.
- `gemini`는 Gemini 3·4의 생각 서명을 보존하려고 Google 공식 클라이언트(`langchain-google-genai`)로 부른다(2026-11-15). 클라이언트 자체 재시도는 끄고(게이트웨이가 맡음), 출력 최대 토큰·시간 제한·키(자격 증명 관리자)·JSON 응답(`response_mime_type`)을 넘긴다. effort low/medium/high는 `thinking_level`로 넘기고 xhigh/max는 high로 보낸다. Gemini 3·4는 추론을 끌 수 없어 생각 끔(`thinking=False`)은 모든 모델이 받는 가장 낮은 단계 `low`로 보낸다(`minimal`은 Pro 모델이 받지 않는다). temperature는 보내지 않는다(클라이언트가 Gemini 3 이상에 기본값을 쓰게 둔다). 저장한 주소(`…/v1beta/openai`)는 대화 호출에 쓰지 않고 모델 목록 조회(OpenAI 호환 `/models`)에만 쓴다. 그래서 설정 화면·API는 주소를 그대로 받고, `mailmgr llm test --kind gemini`는 주소를 생략하면 기본 주소를 쓴다. 이 클라이언트는 캐시 입력 토큰(`cached_content_token_count`)을 `input_token_details.cache_read`로 주므로 다른 연결과 같이 `ai_run`에 남는다. 서버 오류는 상태 코드를 `code` 속성이나 원인 예외에 담으므로 게이트웨이가 함께 읽어 429·5xx를 다른 연결과 같이 다룬다.
- 도구를 쓰는 단계(질문 탭 에이전트)는 `invoke`·`prepare`에 도구 목록을 넘기고 응답의 도구 호출을 돌려받는다. 단계 설정의 도구 호출 방식(표준·JSON)에 따라 게이트웨이가 요청과 응답을 바꾸므로 호출하는 쪽 코드는 같다([질문 탭 설계](agent-qa-design.md#도구-호출-인터페이스-corellm)).
- `codex exec` 경로는 LangChain 채팅 모델 어댑터(`ChatCodexExec`)로 감싸 같은 `invoke`로 부른다. 메시지를 한 프롬프트로 합쳐 표준 입력으로 넘기고, 마지막 응답 파일(`-o`)을 읽는다. effort는 `model_reasoning_effort`로 넘긴다(`max`는 `xhigh`로). endpoint의 주소 칸에는 실행 파일 이름(기본 `codex`)을 둔다. Codex CLI의 코딩 에이전트용 고정 입력을 끈다(2026-11-21, P3 개선 2차 후보 7): 내장 지시문을 짧은 `instructions`("Answer the supplied messages directly. Do not use tools.")로 바꾸고, 자체 도구(`shell_tool`·`view_image`·`multi_agent`·`apps`·`image_generation`·`sleep_tool`, 웹 검색)를 끄고, 개발자 문맥(프로젝트 문서 `project_doc_max_bytes=0`, 스킬·협업 모드·앱 안내)을 넣지 않는다. 읽기 전용 샌드박스·`--ignore-user-config`·`--ignore-rules`·`--ephemeral`·빈 임시 폴더·표준 입력은 그대로다. 근거: 앱의 프롬프트(시스템 메시지 포함)가 모든 지시를 담고 도구 호출도 글 형식이라 CLI 자체 지시문·도구가 필요 없다. 합성 프롬프트 실측(codex-cli 0.169.1, 가장 작은 모델)에서 글 응답 입력이 18,252 → 5,029토큰(−72%), JSON 스키마 −72%, 앱 도구 호출 형식 −65%였고 세 형식 모두 정상으로 읽혔다. 남은 약 5천 토큰은 권한·환경 안내와 끌 수 없는 `apply_patch` 정의다(읽기 전용 샌드박스·승인 불가라 쓸 수 없다).
- `claude -p` 경로(연결 종류 `claude_cli`, 2026-11-18)는 같은 방식의 어댑터(`ChatClaudeCli`)로 감싼다. API 키 대신 Claude Code 로그인으로 부른다. 시스템 메시지는 `--system-prompt`로, 나머지 메시지는 한 프롬프트로 합쳐 표준 입력으로 넘기고, `--output-format json`의 `result`를 답으로, `usage`를 토큰으로 읽는다. 기본 시스템 프롬프트(작업 폴더의 CLAUDE.md, 메모리, 도구 안내)를 쓰지 않도록 `--system-prompt`를 늘 주고 빈 임시 폴더에서 실행한다. 근거: 프로젝트 폴더에서 기본 프롬프트로 부르면 "OK" 한 마디에 입력 37만 토큰·0.37달러가 들었고, 빈 폴더와 짧은 시스템 프롬프트로는 2천여 토큰·0.0005달러·5초였다(2026-11-18 수동 시험). endpoint의 주소 칸에는 실행 파일 이름(기본 `claude`)을 둔다. 시스템 프롬프트를 명령줄 인자로 넘기므로 cmd.exe를 거치는 `.cmd`·`.bat`은 거부하고 실행 파일(`claude.exe`)만 받는다. 설정 원천은 `--setting-sources ""`(빈 목록)로 비우고, Claude Code 안에서 띄웠을 때 중첩 세션이 되지 않게 `CLAUDECODE`·`CLAUDE_CODE_ENTRYPOINT` 환경 변수를 뺀다. 입력 토큰은 일반·캐시 생성·캐시 읽기의 합이다. 모델 목록을 주지 않으므로 모델 이름을 직접 넣는다. 2026-11-18 실제 채점 47회에서 호출당 입력 약 1,200·출력 약 260토큰이었다.

### 임베딩 (`core.embedding`)

초기 구축 때 고른 모델 하나를 같은 프로세스에서 쓴다(기본 KURE-v3, 1024차원). 색인(P0)과 질문 변환(P1), 위키(P3)가 모두 쓰므로 공용 핵심에 둔다. 모델 이름·차원은 설정에 고정 기록하고, 다른 모델로 만든 벡터와 섞이지 않게 검사한다([ADR-0008](adr/0008-embedding-model-fixed-at-setup.md)).

### Outlook 수명 관리 (`core.outlook`)

수집(P0 증분 읽기)과 업무 보조(P3 초안 저장)가 함께 쓰므로 공용 핵심에 둔다. [ADR-0004](adr/0004-outlook-access-and-ingestion.md)의 자동 실행 규칙을 한곳에서 지킨다.

- 실행 여부를 확인하고, 앱이 띄웠는지 기록한다.
- 기동 직후 `RPC_E_SERVERCALL_RETRYLATER`·`RPC_E_CALL_REJECTED`와 동적 디스패치의 `AttributeError`를 재시도한다(PoC-3).
- 5분 응답 제한, 15분 간격 최대 4회 재시도.
- 종료는 앱이 띄웠고 열린 창(Explorer·Inspector)이 0개일 때만 한다.
- 붙기만 하는 연결(`attach`, 1시간 작업)과 필요하면 띄우는 연결(`launch`, 02:00 작업·"지금 동기화")을 나눈다.
- COM 호출은 한 스레드(STA)에서만 한다.

### 수집 모듈 안쪽 (`features.ingestion`)

| 파일 | 담는 것 |
|---|---|
| `domain/props.py` | 속성 묶음(MAPI 속성 ID·자료형·원래 바이트)과 값 해석, PST 속성 묶음 직렬화 |
| `domain/quotes.py`, `domain/threads.py` | 인용 머리 블록·텍스트 인용 분리·끼워 넣은 답변 판별, 스레드 키 규칙 |
| `adapters/pst.py`, `adapters/msg_file.py`, `adapters/outlook_com.py` | pypff, olefile(`.msg`), Outlook COM(GetTable·SaveAs) |
| `capture.py` | 원본 확보: 메일 식별, 사본 통합, 이동·사라짐 판단 |
| `body.py`, `html.py` | 본문 추출(HTML·RTF), HTML 정리·인용 분리·Markdown 변환 |
| `normalize.py` | 정규화 작업: 본문 블록, 인용 원본 매칭·복원된 메일, 스레드 재계산 |
| `okf.py` | 메일별 OKF Markdown과 목록 문서 |
| `pst_job.py`, `com_job.py` | PST 적재 작업, COM 수집 작업과 동기화 흐름(자동 실행·재시도·PST 대체) |
| `domain/headers.py` | 전송 헤더의 자동 발송 표시(`mail_marker`에 기록, 선별이 읽음) |

선별 모듈 안쪽은 [등재 판정과 판단 요청](triage-design.md#모듈-안쪽-featurestriage)에 있다.

### 조립 (`app.assembly`)

기능 모듈은 서로 import하지 않으므로 `app/assembly.py`가 마이그레이션과 단계별 작업 처리기를 모으고, 각 기능이 필요한 등재 상태·첨부 정보·해석 결과 조회를 연결한다. `app/build/worker.py`가 빌드 종류에 맞춰 작업 순서를 정한다. LLM 연결과 단계의 기본값은 `core/llm/defaults.py`에서 관리한다.

### 포트 (`core.ports`)

기능이 다른 기능의 능력을 써야 할 때만 둔다. P0에서는 기능 사이 직접 호출이 필요 없고 모두 이벤트로 이어진다. P1부터 쓸 포트를 미리 이름만 정한다.

| 포트 | 구현 모듈 | 사용 모듈 |
|---|---|---|
| `SearchPort` 검색 | search | qa(조립 계층의 `QaSearchPort` 구현을 거쳐), knowledge, work |
| `MailReadPort` 메일·스레드 읽기 모델 | ingestion | viewer |
| `DraftPort` 초안 저장 | work | qa(초안 제안 시) |

여러 기능의 읽기를 한꺼번에 써야 하는 기능은 필요한 읽기만 모은 자기 포트를 기능 안에 정의하고, 조립 계층이 각 기능의 읽기 함수를 연결해 구현을 넘긴다. 메일함의 `MailboxQueryPort`(viewer)와 질문 탭의 `QaReadPort`·`QaSearchPort`·`QaLlm`(`features/qa/ports.py`)이 이 방식이다. 공용 포트는 `core/ports/` 아래 파일로 둔다.

## import 규칙 계약

import-linter로 로컬 검사에서 강제한다(`uv run lint-imports`, 계약은 `pyproject.toml`).

1. **계층**: `mailmgr.app` → `mailmgr.features` → `mailmgr.core`. 아래가 위를 import하지 않는다.
2. **기능 독립**: `mailmgr.features`의 하위 모듈끼리 import하지 않는다.
3. **도메인 순수성**: `mailmgr.features.*.domain`은 `pypff`, `win32com`, `pythoncom`, `sqlite3`, `fastapi`, `langchain*`, `torch`, `sentence_transformers`, `requests`, `httpx`·`httpx2`, `uvicorn`을 import하지 않는다.

`poc/`는 패키지 밖이라 `mailmgr`에서 import할 경로가 없으므로 따로 계약을 두지 않는다. 기능 모듈을 새로 만들면 2·3번 계약의 모듈 목록에 더한다.

## 대안과 선택 이유

- **메모리 이벤트 버스(blinker 등)**: 단순하지만 커밋과 발행 사이에 죽으면 이벤트가 사라진다. 이어하기 요구사항([초기 구축 명세](../product-specs/initial-build-spec.md))을 지키려면 결국 상태 표로 다시 찾아야 하므로 처음부터 아웃박스로 한다.
- **단계별 상태 열 폴링(이벤트 없이 "판정 안 된 메일" 조회)**: 이어하기는 쉽지만, 각 모듈이 다른 모듈 상태 열을 알아야 해서 기능 간 결합이 생긴다. 아웃박스는 이벤트 이름만 공유한다. 대신 판정 규칙을 바꿔 전체를 다시 돌릴 때는 "전체 다시 처리" 작업으로 메일 목록을 직접 훑는다.
- **작업 큐 라이브러리(Celery, Huey, RQ)**: Redis 같은 브로커가 필요하거나 별도 워커 프로세스를 띄워야 한다. 1인용 로컬 앱에는 SQLite 표와 한 프로세스면 충분하다.
- **웹 서버와 작업 프로세스 분리 상시 운영**: 서로 다른 프로세스가 동시에 쓰면 SQLite 잠금 대기가 생긴다. 실행권을 한 프로세스로 제한하는 편이 단순하다.

## 검증 기준

- import-linter 계약 3개가 통과하고, 일부러 어긴 import를 넣으면 실패한다.
- 수집 묶음 커밋 직후 프로세스를 강제 종료하고 다시 실행하면, 그 묶음의 메일이 판정·색인까지 진행된다.
- 같은 이벤트를 두 번 전달해도 판정·색인 결과가 바뀌지 않는다.
- 웹 서버 실행 중에 작업 스케줄러 CLI를 부르면 작업이 서버 쪽에서 한 번만 실행된다.
- 기능 모듈 하나(예: attachments)를 설정에서 꺼도 수집·판정·색인이 동작한다.
