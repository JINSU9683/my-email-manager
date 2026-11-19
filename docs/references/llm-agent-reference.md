---
type: Reference
title: LLM 실행·연결과 에이전트
description: 로컬 LLM 실행기, 로컬 모델 라이선스, LangChain 연결, LangGraph(질문 탭 사용 방식), 트레이싱
last_verified: 2026-11-16
---

# LLM 실행·연결과 에이전트

LLM 게이트웨이와 에이전트 모듈이 쓰는 외부 자원이다. 데이터 경계는 [ADR-0001](../design-docs/adr/0001-local-first-single-user.md)을 따른다. 버전·날짜는 2026-11-08 조사 기준이며, LangGraph 항목은 P2 도입 뒤 2026-11-16에 고쳤다.

## 로컬 실행기

| 이름 | 역할 | 라이선스 | 링크 |
|---|---|---|---|
| Ollama | 기본 로컬 실행기(OpenAI 호환 API, 모델 관리, 비전 모델) | MIT | [Windows 설치](https://ollama.com/download/windows), [릴리스](https://github.com/ollama/ollama/releases) |
| llama.cpp `llama-server` | 대체 실행기(세밀한 reasoning·JSON schema 제어) | MIT | [서버 문서](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) |

## 로컬 모델 후보와 라이선스

| 모델 | 라이선스 | 비고 | 링크 |
|---|---|---|---|
| Qwen3.5 4B / 9B | Apache-2.0 | 분류·요약 후보, 비전 지원 | [Ollama](https://ollama.com/library/qwen3.5) |
| Gemma 4 E4B | Apache-2.0 | 분류·이미지 설명 후보 | [Ollama](https://ollama.com/library/gemma4) |
| Kanana-1.5-8B | Apache-2.0 | 한국어 요약 후보 | [HF](https://huggingface.co/kakaocorp/kanana-1.5-8b-instruct-2505) |
| A.X 4.0 Light | Apache-2.0(SKT 프로젝트 페이지 기준) | 한국어 추가 학습 7B | 링크 미확인 |
| Kanana-2, HyperCLOVA X SEED | 자체 라이선스 | "Powered by" 표시 의무가 있어 쓰면 UI에 고지 | [Kanana-2 라이선스](https://huggingface.co/kakaocorp/kanana-2-3b-instruct/blob/main/LICENSE) |
| EXAONE 4.x, jina 임베딩 | 비상업(NC) | 사내 업무 사용 불가로 제외 | |

- 단계별 모델은 한국어 메일로 실측해 고른다. 한국어 벤치 수치가 부족하다.

## 연결과 에이전트

Gemini 연결은 [Google 공식 OpenAI 호환 API](https://ai.google.dev/gemini-api/docs/openai)를 참고한다. 기본 주소는 `https://generativelanguage.googleapis.com/v1beta/openai`이고 Google AI Studio 키로 인증한다. Chat Completions(텍스트·이미지 입력, JSON 출력)과 `/models`를 기존 OpenAI 클라이언트로 호출할 수 있다. `reasoning_effort` 지원 범위는 모델별로 다르다. 이 앱은 모델 목록 조회에만 이 API를 쓰고 대화 호출은 `langchain-google-genai`로 한다. [Gemini 생각 서명 문서](https://ai.google.dev/gemini-api/docs/thought-signatures): Gemini 3 이상은 함수 호출 이력에 서명을 돌려보내지 않으면 4xx로 거부하고 추론을 끌 수 없다. [LangChain Google 통합 문서](https://docs.langchain.com/oss/python/integrations/chat/google_generative_ai): 3.1.0 이상이 서명을 처리하며, 서명은 `AIMessage`의 `additional_kwargs["__gemini_function_call_thought_signatures__"]`(도구 호출 ID별)와 내용 블록에 담기므로 메시지를 새로 만들지 말고 받은 객체를 그대로 돌려보내야 한다. 생각 수준(`thinking_level`)은 `minimal`·`low`·`medium`·`high`이며 모델마다 받는 값이 다르다.

| 이름 | 역할 | 링크 |
|---|---|---|
| langchain-openai `ChatOpenAI` | OpenAI 호환 endpoint(로컬 Ollama 포함), `base_url` 지정 | [PyPI](https://pypi.org/project/langchain-openai/) |
| langchain-anthropic `ChatAnthropic` | Claude 방식 endpoint, `base_url` 지정 | [PyPI](https://pypi.org/project/langchain-anthropic/) |
| langchain-google-genai `ChatGoogleGenerativeAI` (>=3.1.0, 2026-11-15 잠금 4.4.3) | Gemini 연결의 대화 호출, 생각 서명 보존 | [PyPI](https://pypi.org/project/langchain-google-genai/) |
| LangGraph 1.x (`>=1.2,<2`, 2026-11-16 잠금 1.2.22) | 질문 탭 메인 에이전트와 읽기·탐색 서브 에이전트의 `StateGraph`. P2에서 도입 | [PyPI](https://pypi.org/project/langgraph/), [v1 릴리스](https://docs.langchain.com/oss/python/releases/langgraph-v1), [Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), [streaming](https://docs.langchain.com/oss/python/langgraph/streaming), [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) |
| langgraph-checkpoint-sqlite | 에이전트 상태 저장. **쓰지 않음**(P3 회신 초안의 사람 승인 단계에서 다시 검토) | [PyPI](https://pypi.org/project/langgraph-checkpoint-sqlite/) |
| Arize Phoenix | 로컬 트레이싱. **쓰지 않음**(질문 실행 상세 기록은 자체 JSONL) | [PyPI](https://pypi.org/project/arize-phoenix/), [자체 호스팅](https://arize.com/docs/phoenix/self-hosting) |

### P2에서 LangGraph를 쓰는 방식

[ADR-0013](../design-docs/adr/0013-agent-structure.md)과 [질문 탭 설계](../design-docs/agent-qa-design.md)가 정한 방식이다.

- `StateGraph`를 직접 구성한다(`features/qa/graph.py`: `prepare` → `agent` ⇄ `tools` → `finalize` → `verify` → `compose`). `create_agent`·`deepagents` 같은 완성형 에이전트는 호출 상한·다시 검색 횟수·제출 검사·근거 확인을 끼울 자리가 좁고 판올림에 동작이 흔들려 쓰지 않는다.
- 러너는 `graph.stream(..., stream_mode="updates")`로 노드가 끝날 때마다 진행 단계를 갱신하고 중지 요청을 확인한다. `recursion_limit`은 메인 호출 한도에서 계산한다.
- 체크포인터를 쓰지 않는다. 그래프 상태에는 도구가 읽은 메일 원문이 들어가고 저장 형식이 라이브러리 내부 것이라 완전 삭제·대화 지우기를 통제할 수 없다. 질문 대화는 qa 소유 표에 질문·답변·출처만 둔다.
- 도구 호출은 LangGraph가 아니라 LLM 게이트웨이가 맡는다. 표준 방식은 LangChain 채팅 모델의 `bind_tools`이고, 도구 호출을 받지 못하는 서버는 시스템 메시지에 도구 설명을 넣고 JSON 한 개로 받는 방식을 쓴다(`core/llm/tools.py`).
- 상세 기록은 `MAILMGR_QA_TRACE=1`일 때만 턴마다 JSONL로 남기고 7일 뒤 지운다.

- endpoint를 등록할 때 시험 호출로 지원 파라미터(effort·reasoning, JSON 출력 등)를 확인한다. 단계 설정의 effort는 provider별 파라미터로 바꿔 전달한다.
- 조사 시점에 LangChain의 Agent Inbox, agent-chat-ui, executive-ai-assistant는 보관(archived) 상태다. 사람 승인 UI는 자체 웹앱에 만든다.
- LiteLLM은 2026년에 PyPI 악성 버전 배포 사고가 두 번 있어 쓰지 않는다. 모든 의존성은 uv lock의 해시로 고정한다.
