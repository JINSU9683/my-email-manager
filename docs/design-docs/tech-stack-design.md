---
type: Design
title: 기술 스택
description: 영역별 채택 기술과 선택 이유, 교체 가능성
status: draft
last_updated: 2026-12-14
---

# 기술 스택

교체 비용이 큰 영역만 확정한다. 나머지는 포트·어댑터 뒤에 두어 실측 후 바꿀 수 있게 한다([ADR-0005](adr/0005-modular-monolith.md)).

| 영역 | 채택 | 이유 | 교체 |
|---|---|---|---|
| 언어·환경 | Python 3.12 + uv, 의존성 해시 고정 lock, 세부 버전 `.python-version`(3.12.10), python.org 설치본만 사용(`python-preference = "only-system"`) | 주요 라이브러리가 3.12 이상을 요구한다. PyPI 공급망 사고에 대비해 해시로 고정한다. SQLite는 Python에 함께 들어 있어 Python 세부 버전마다 SQLite 버전과 실행 계획이 달라지므로(3.12.0의 SQLite 3.42.0에서는 빠른 조회가 3.47.1·3.49.1에서 수십 배 느렸다), 개발 PC를 회사 PC의 세부 버전에 맞춘다. 같은 3.12.10이라도 uv가 받는 판(SQLite 3.47.1)과 python.org 설치본(3.49.1)이 달라 설치본만 쓴다. | 어려움 |
| PST 파서 | libpff-python(pypff) | Windows 휠이 있고 활발히 관리되며 모든 MAPI 속성에 접근한다. | 수집 어댑터 안 |
| 본문 변환 | 자체 빠른 경로(압축 RTF·캡슐화 HTML), compressed-rtf·RTFDE(빠른 경로가 모르는 구조와 캡슐화 텍스트), striprtf, olefile(`.msg`), BeautifulSoup4 + lxml, markdownify | 압축 RTF·캡슐화 HTML·순수 RTF·`.msg`를 모두 같은 속성 묶음으로 읽고 Markdown으로 바꾼다([본문 참고 자료](../references/mail-content-reference.md)). | 정규화 안 |
| 첨부 문서·이미지 | python-docx, openpyxl(값 모드), pypdfium2, Pillow, 로컬 비전 모델(`qwen3-vl:8b-instruct`) | 형식별 가벼운 추출기로 샘플 정답 텍스트와 맞는다. docling은 CPU판 torch를 끌어와 임베딩의 GPU판 고정과 충돌한다([첨부와 이미지 텍스트화](attachments-design.md)). | 첨부 처리 어댑터 안 |
| 압축 파일 열기 | 표준 `zipfile`·`tarfile`·`gzip`·`bz2`·`lzma`, `py7zr`(LGPL-2.1-or-later; 함께 들어오는 의존성: `backports-zstd` PSF-2.0, `brotli` MIT, `inflate64` LGPL-2.1-or-later, `multivolumefile` LGPL-2.1+, `psutil` BSD-3-Clause, `pybcj` LGPL-2.1-or-later, `pycryptodomex` BSD/Public Domain, `pyppmd` LGPL-2.1-or-later, `texttable` MIT) | 외부 프로그램 설치 없이 메모리에서 안전 상한을 지키며 zip·tar 계열·단일 gz/bz2/xz·7z를 연다([첨부 확장자 거르기와 압축 파일 열기](attachment-filter-archive-design.md)). | 첨부 처리 어댑터 안 |
| Outlook 연동 | pywin32(COM) | 증분 읽기, 초안 저장, 자동 실행([ADR-0004](adr/0004-outlook-access-and-ingestion.md)) | 수집·초안 어댑터 안 |
| 기준 저장소·검색 색인 | SQLite + FTS5 + Kiwi 형태소 + sqlite-vec, 원본 파일은 해시 이름 폴더 | [ADR-0006](adr/0006-sqlite-single-store.md) | 검색 포트 뒤 |
| 임베딩 | 초기 구축 때 선택(기본 KURE-v3, 후보 KURE-v1·arctic-ko·Qwen3-Embedding-4B), 인프로세스 sentence-transformers(`encode_query`/`encode_document`, attention은 `sdpa`) | KURE-v3는 한국어 검색 점수가 높고(MTEB-ko v2 0.8027, KURE-v1 0.7616, 모델 카드 자체 측정) 8,192토큰을 처리한다. 최신 transformers(Ministral3 구조)가 필요하다. | 불가([ADR-0008](adr/0008-embedding-model-fixed-at-setup.md)) |
| 리랭커 | 기본 끔. 설정에서 KURE-Reranker-nano 또는 Qwen3-Reranker-4B(로컬 GPU, transformers)를 켤 수 있음 | 샘플 평가에서 조정한 RRF보다 점수가 낮았고 4B는 8GB GPU에서 검색 한 번에 15초를 넘었다([검색 흐름](search-design.md)). 회사 PC 평가 세트로 다시 비교한다. | 설정 |
| 로컬 LLM 실행기 | Ollama(기본), llama.cpp server(대체) | 둘 다 OpenAI 호환 API라 설정만 바꾸면 된다. | 설정 |
| 로컬 모델 | Apache-2.0 계열 중 실측(Qwen3.5 4B/9B, Gemma 4 E4B, Kanana-1.5-8B, A.X 4.0 Light) | EXAONE·jina는 비상업 라이선스라 제외한다. | 설정 |
| 에이전트 | LangGraph 1.x의 `StateGraph`를 직접 구성(완성형 에이전트·체크포인터는 쓰지 않음) | 필수 요구 기술이다. 호출 상한·다시 검색 횟수·근거 확인 같은 규칙을 코드로 강제하려고 직접 구성하고, 질문 대화는 qa 소유 표에 둔다([ADR-0013](adr/0013-agent-structure.md)). 사람 승인 단계(`interrupt`)가 필요한 P3 초안에서 체크포인터를 다시 검토한다. | 어려움 |
| LLM 연결 | LangChain `ChatOllama`(로컬 Ollama, 단계별 문맥 길이) / `ChatOpenAI` / `ChatAnthropic`(base_url 지정) / `ChatGoogleGenerativeAI`(Gemini), Codex CLI(`codex exec`), Claude Code CLI(`claude -p`) | OpenAI 호환과 Claude 방식을 모두 지원한다. Gemini는 도구 호출의 생각 서명을 보존하려고 공식 클라이언트를 쓴다. `codex exec`와 `claude -p`는 API 키 대신 각 CLI 로그인으로 모델을 쓰는 경로다(중요한 측정의 답변 평가 외부 채점과 그 대체). LiteLLM은 공급망 사고 이력으로 제외한다. | LLM 게이트웨이 안 |
| 트레이싱 | 자체 기록: 질문 대화와 함께 보관하는 실행 과정, 질문마다 남기는 상세 기록(JSON Lines 파일, 호출별 span·parent, 기본 켜짐, 2026-12-13) | Arize Phoenix는 보류한다(2026-11-14). 의존성과 프로세스가 늘고 회사 PC 확인 항목이 생기는 데 비해 지금 필요한 것은 턴별 단계와 프롬프트·도구 인자 확인뿐이다. Langfuse는 Docker가 필요하고 LangSmith는 데이터가 외부로 나간다. | 쉬움 |
| 스케줄 | Windows 작업 스케줄러(사용자 계정) + 앱 실행 중 APScheduler 3.x | 서비스 등록 없이 앱이 꺼져 있어도 실행된다. APScheduler 4는 알파 상태다. | 쉬움 |
| 웹 | FastAPI + React + TypeScript, 메일 HTML 정제는 서버의 nh3(ammonia)와 iframe sandbox·CSP, 답변 Markdown은 react-markdown + remark-gfm(HTML 렌더링 없음). 화면 디자인 기반은 Tailwind CSS v4 + shadcn/ui(Radix판), 채팅 컴포넌트는 prompt-kit 복사, 아이콘 lucide, 글꼴 Pretendard·JetBrains Mono를 앱에 포함(2026-11-21, 질문 탭부터 적용, [채팅 UI 개편](qa-chat-ui-design.md)) | [ADR-0007](adr/0007-local-web-app.md). 답변 렌더링은 허용 요소만 그리고 링크·이미지 주소를 검사한다([질문 탭 설계](agent-qa-design.md#화면)). | 어려움 |
| 개발 도구 | ruff(lint·서식), mypy(strict), pytest, import-linter(모듈 경계), Vite + oxlint + tsc(화면) | 빠르고 설정이 적다. 모듈 경계는 사람 대신 도구가 검사한다([모듈 구조](module-structure-design.md)). | 쉬움 |
