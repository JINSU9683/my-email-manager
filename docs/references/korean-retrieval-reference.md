---
type: Reference
title: 한국어 검색 스택
description: KURE 임베딩·리랭커, Kiwi 형태소 분석, SQLite FTS5, sqlite-vec
last_verified: 2026-11-08
---

# 한국어 검색 스택

검색 모듈이 쓰는 모델과 라이브러리다. 저장소 선택은 [ADR-0006](../design-docs/adr/0006-sqlite-single-store.md), 임베딩 고정은 [ADR-0008](../design-docs/adr/0008-embedding-model-fixed-at-setup.md)에 있다. 점수는 모델 카드 작성자의 자체 측정이며 메일 도메인이 아니므로 평가 세트로 확인한다.

## 임베딩·리랭커

| 이름 | 역할 | 크기 | MTEB-ko v2 nDCG@10 | 라이선스 | 링크 |
|---|---|---|---|---|---|
| KURE-v3 | 기본 임베딩 | 1.1B, 2048차원(1024로 축소 저장) | 0.8027 | Apache-2.0 표기, 직접 상위 모델은 OpenMDW-1.1 | [HF](https://huggingface.co/nlpai-lab/KURE-v3), [상위: Nemotron-3-Embed-1B](https://huggingface.co/nvidia/Nemotron-3-Embed-1B-BF16), [기반: Ministral-3-3B](https://huggingface.co/mistralai/Ministral-3-3B-Base-2512) |
| KURE-v1 | 임베딩 후보 | 568M, 1024차원 | 0.7616 | MIT | [HF](https://huggingface.co/nlpai-lab/KURE-v1) |
| KURE-v2 | 재채점 보류 카드(토큰 단위 비교) | 154M | 0.8160 | Apache-2.0 | [HF](https://huggingface.co/nlpai-lab/KURE-v2) |
| KURE-Reranker-nano | 리랭커 후보(CPU 친화) | 149M | 0.8757(리랭커 벤치) | Apache-2.0 | [HF](https://huggingface.co/nlpai-lab/KURE-Reranker-nano) |
| Qwen3-Reranker-4B | 리랭커 후보(GPU) | 4B | 0.8916(리랭커 벤치) | Apache-2.0 | [HF](https://huggingface.co/Qwen/Qwen3-Reranker-4B) |

- KURE-v3 사용법: sentence-transformers에서 질문은 `encode_query`, 문서는 `encode_document`로 변환한다(접두어 자동 부여). `truncate_dim=1024`로 축소한다. Windows에서는 attention 구현으로 `sdpa`를 쓴다. Ministral3 구조라 최신 transformers가 필요하다.
- 리더보드: [nlpai-lab/KURE](https://github.com/nlpai-lab/KURE)

## 키워드 색인과 벡터 저장

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| Kiwi (kiwipiepy) | 한국어 형태소 분석(키워드 색인·질의 토큰화) | Apache-2.0 | [kiwipiepy](https://github.com/bab2min/kiwipiepy), [Kiwi](https://github.com/bab2min/Kiwi) |
| SQLite FTS5 | 키워드 색인과 `bm25()` 점수 | Public Domain | [문서](https://sqlite.org/fts5.html) |
| sqlite-vec | 벡터 저장과 전수 비교 KNN, 메타데이터 컬럼 필터 | Apache-2.0 / MIT | [GitHub](https://github.com/asg017/sqlite-vec), [메타데이터 기능](https://alexgarcia.xyz/blog/2024/sqlite-vec-metadata-release/index.html) |
| sentence-transformers | 임베딩·리랭커 실행 | Apache-2.0 | [PyPI](https://pypi.org/project/sentence-transformers/) |

- FTS5에는 한국어 형태소 토크나이저가 없으므로 Kiwi로 미리 자른 텍스트를 `unicode61`로 색인한다.
- sqlite-vec은 1.0 이전(0.1.x) 버전이다. int8·이진 벡터를 지원해 규모가 커지면 크기와 시간을 줄일 수 있다.
- 키워드·의미 검색 결과의 결합(RRF)은 직접 구현한다.

## 평가 데이터 생성 참고

- [Ragas 테스트셋 생성](https://docs.ragas.io/en/stable/getstarted/rag_testset_generation/), [DeepEval Synthesizer](https://deepeval.com/docs/synthesizer-introduction): 질문 후보 생성 방식만 참고하고, 정답 메일 ID를 붙인 평가 세트는 직접 만든다.
