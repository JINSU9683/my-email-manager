---
type: Reference
title: 적재 단계 구조화 근거 자료
description: 스레드 문맥, 문맥을 붙인 색인, 요약 계층과 그래프 색인, 장기 기억, 메일 과제 추출, 문맥 관리에 관한 논문·사례와 이 프로젝트에서 쓴 곳
last_verified: 2026-11-16
---

# 적재 단계 구조화 근거 자료

[적재 단계 구조화 설계](../design-docs/ingest-structuring-design.md)와 [ADR-0014](../design-docs/adr/0014-thread-card-as-extraction-unit.md)가 기대는 외부 자료다. 수치는 2026-11-16에 확인한 값이다. "확인" 칸의 `원문`은 논문·글 본문에서 직접 읽은 값, `2차`는 초록이나 다른 요약으로만 확인한 값이다.

이 수치들은 다른 데이터와 다른 모델에서 나온 것이다. 이 프로젝트에서의 효과는 설계 문서의 검증 기준으로 따로 잰다.

## 메일과 스레드 문맥

| 자료 | 핵심 내용 | 쓴 곳 | 확인 |
|---|---|---|---|
| Kim·Cho, [Thread-Preserving Chunking for LLM-Based Action Item Extraction from Enterprise Email under Constrained Context Budgets](https://aclanthology.org/2026.icnlsp-1.4/) (ICNLSP 2026) | 한국어 사내 메일 80건(메일 385통, 정답 과제 93개), 모델 Qwen2.5-7B·LLaMA-3.1-8B·GPT-OSS-120B. 입력 1,000자 이하에서 스레드를 보존한 조각이 고정 길이 조각보다 F1이 7~8B 모델에서 11.6~16.2점, 120B 모델에서 4.2~6.9점 높다. 잘못 뽑은 과제는 40~51% 줄고, 근거 메일을 맞힌 과제는 32.3개 대 17.7개다. 그래도 절대 F1은 0.43~0.50이다 | 카드 입력을 스레드 순서대로 조립한다. 작은 모델의 액션 아이템 추출은 통과 기준을 둔 확장 필드로 둔다 | 원문 |
| Zhang 외, [EmailSum: Abstractive Email Thread Summarization](https://aclanthology.org/2021.acl-long.537) (ACL 2021) | 스레드 2,549개 요약 데이터. 모델이 주로 틀리는 곳은 보낸 사람의 의도와 역할이다. ROUGE는 사람 평가와 약하게만 맞는다 | 요약 품질을 ROUGE로 재지 않는다. 항목 단위 정답 카드와 눈으로 하는 짝 비교를 쓴다 | 2차 |
| Cohen·Carvalho·Mitchell, [Learning to Classify Email into Speech Acts](https://aclanthology.org/W04-3240) (EMNLP 2004), Wang 외, [Context-Aware Intent Identification in Email Conversations](https://www.microsoft.com/en-us/research/publication/context-aware-intent-identification-in-email-conversations/) (SIGIR 2019) | 메일의 의도(요청, 약속, 전달 등)는 스레드의 앞 메일을 함께 볼 때 더 잘 가려진다 | 메일 성격 분류를 따로 호출하지 않고 스레드 카드의 메일별 역할로 얻는다 | 2차 |
| Mukherjee 외, [Smart To-Do: Automatic Generation of To-Do Items from Emails](https://aclanthology.org/2020.acl-main.767) (ACL 2020) | 약속 문장과 그 문맥 문장을 먼저 고르고 할 일 문장을 만든다 | 액션 아이템 후보에 근거 문장을 붙인다 | 2차 |
| [EnronQA](https://arxiv.org/abs/2505.00263) (2025) | 메일 103,638통, 질문·답 528,304쌍, 사서함 150개. 근사 중복은 MinHash Jaccard 0.9로 걸렀다 | 개인 메일함 검색 평가의 규모 참고, 문서 계보의 내용 유사도 기준 참고 | 2차 |
| Shortwave, [메일 AI 구조 글](https://shortwave.com/blog/deep-dive-into-worlds-smartest-email-ai) | 도구 선택 → 질의 다시 쓰기 → 특징 추출 → 하이브리드 검색 → 규칙 재정렬 → 교차 인코더 | 제품 사례. 이 프로젝트의 검색 흐름과 같은 계열임을 확인했다 | 원문 |

## 문맥을 붙인 색인

| 자료 | 핵심 내용 | 쓴 곳 | 확인 |
|---|---|---|---|
| Anthropic, [Contextual Retrieval](https://www.anthropic.com/news/contextual-retrieval) (2024) | 조각마다 문서 문맥을 한두 문장 붙여 임베딩하면 상위 20개 검색 실패율이 5.7% → 3.7%(35% 감소), 키워드 색인에도 붙이면 49% 감소, 리랭커까지 쓰면 67% 감소 | 지금의 머리말 방식과 회신 문맥 줄의 근거. 이 프로젝트는 문맥을 모델 호출 없이 규칙으로 만든다 | 원문(일부 2차) |
| [Dense X Retrieval](https://arxiv.org/abs/2312.06648) (EMNLP 2024) | 문단·문장보다 짧은 사실 문장(명제) 단위 색인이 검색에 유리하다 | 카드의 결정·변경 문장을 스레드 계층 색인에 넣는다 | 2차 |
| [Late Chunking](https://arxiv.org/abs/2409.04701) (2024) | 긴 문맥으로 먼저 인코딩하고 조각별로 평균을 낸다 | 채택하지 않는다. 긴 문맥 임베딩 모델로 바꿔야 한다([ADR-0008](../design-docs/adr/0008-embedding-model-fixed-at-setup.md)) | 2차 |
| [표 직렬화 연구](https://arxiv.org/abs/2402.12869) (2024) | 표는 머리 행을 유지한 채 행 단위로 나눌 때 검색·읽기가 낫다 | 보류한 "표 행 단위 색인"의 참고 | 2차 |

## 요약 계층과 그래프 색인

| 자료 | 핵심 내용 | 쓴 곳 | 확인 |
|---|---|---|---|
| [RAPTOR](https://arxiv.org/abs/2401.18059) (ICLR 2024) | 조각을 묶어 요약한 트리를 색인한다. QuALITY에서 GPT-4와 함께 절대 20% 향상. 트리를 따라 내려가는 것보다 모든 층을 한꺼번에 찾는 쪽이 낫다 | 스레드 카드를 메일 조각과 함께 찾을 수 있는 상위 계층으로 색인한다 | 2차 |
| [HippoRAG](https://arxiv.org/abs/2405.14831) (NeurIPS 2024), [HippoRAG 2](https://proceedings.mlr.press/v267/gutierrez25a.html) (ICML 2025) | 지식 그래프와 Personalized PageRank. 다중 홉 질문에서 3~20점 향상, 반복 검색(IRCoT)보다 10배 이상 싸고 6~13배 빠르다. 2판은 연상 과제에서 7% 향상 | 그래프 중심 재설계(접근 C) 검토 근거 | 2차 |
| Microsoft Research, [LazyGraphRAG](https://www.microsoft.com/en-us/research/blog/lazygraphrag-setting-a-new-standard-for-quality-and-cost/) (2024) | 그래프를 미리 요약하지 않는다. 색인 비용은 벡터 RAG와 같고 GraphRAG의 0.1%다. 비슷한 전역 답변 품질을 질의 비용 700분의 1로 낸다 | 엔티티 그래프를 미리 만들지 않는 근거 | 2차 |
| [When to use Graphs in RAG (GraphRAG-Bench)](https://arxiv.org/abs/2506.05690) (2025) | 단순 사실 질문은 일반 RAG가 GraphRAG와 같거나 낫다. 그래프는 다중 홉·종합 질문에서 유리하고 토큰을 10~100배 쓴다 | 접근 C를 고르지 않은 근거 | 2차 |
| Karpathy, [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) | 원본, 위키, 스키마의 세 층. 넣기·묻기·점검, `index.md`와 `log.md` | 위키층([ADR-0002](../design-docs/adr/0002-four-layer-data.md))의 바탕. 스레드 카드는 위키가 읽는 AI층 산출물이다 | 원문 |

## 장기 기억과 시간

| 자료 | 핵심 내용 | 쓴 곳 | 확인 |
|---|---|---|---|
| [LongMemEval](https://arxiv.org/abs/2410.10813) (ICLR 2025) | 뽑은 사실을 색인 키에 더하면 recall@k 9.4%, 답 정확도 5.4% 향상. 시간을 아는 질의 확장으로 시간 질문 recall 6.8~11.3% 향상. 작은 단위(대화 한 차례)가 유리하다. Llama 3.1 8B는 시간 단서를 자주 놓치거나 지어낸다 | 카드 항목을 색인 키로 쓴다. 상대 날짜 계산을 적재 모델에 맡기지 않는다 | 2차 |
| [Zep (Graphiti)](https://arxiv.org/abs/2501.13956) (2025) | 사실마다 유효 시작·끝 시각을 두고 바뀐 사실을 지우지 않는다. DMR 94.8% 대 93.4%, LongMemEval에서 최대 18.5% 향상과 지연 90% 감소 | 이후 단계의 개체 카드: 바뀐 사실에 끝 시각을 적는다([장기 메모리 명세](../product-specs/memory-spec.md)) | 2차 |
| [Mem0](https://arxiv.org/abs/2504.19413) (2025) | 대화에서 사실을 뽑아 더하기·고치기·지우기로 관리한다 | 참고만 한다 | 2차 |

## 문맥 관리와 프롬프트

| 자료 | 핵심 내용 | 쓴 곳 | 확인 |
|---|---|---|---|
| Chroma, [Context Rot](https://research.trychroma.com/context-rot) (2025) | 같은 과제도 입력이 길어지면 정확도가 떨어진다 | 질문할 때 메일 여러 통을 읽히지 않도록 적재 때 줄여 둔다 | 2차 |
| Anthropic, [Effective context engineering for AI agents](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) (2025) | 필요한 것만 문맥에 넣고, 구조화된 메모와 하위 에이전트로 문맥을 나눈다 | 스레드 카드는 미리 만들어 둔 구조화 메모다 | 2차 |
| [GEPA](https://arxiv.org/abs/2507.19457) (2025) | 실행 기록을 되돌아보며 프롬프트를 고친다. MIPROv2보다 10%p 이상 높다 | 평가 세트가 자리 잡은 뒤의 선택 과제 | 2차 |
