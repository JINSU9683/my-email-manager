---
type: Reference
title: 한국어 검색 스택
description: KURE 임베딩·리랭커, Kiwi 형태소 분석, SQLite FTS5, sqlite-vec
last_verified: 2026-11-09
---

# 한국어 검색 스택

검색 모듈이 쓰는 모델과 라이브러리다. 저장소 선택은 [ADR-0006](../design-docs/adr/0006-sqlite-single-store.md), 임베딩 고정은 [ADR-0008](../design-docs/adr/0008-embedding-model-fixed-at-setup.md)에 있다. 점수는 모델 카드 작성자의 자체 측정이며 메일 도메인이 아니므로 평가 세트로 확인한다.

## 임베딩·리랭커

| 이름 | 역할 | 크기 | MTEB-ko v2 nDCG@10 | 라이선스 | 링크 |
|---|---|---|---|---|---|
| KURE-v3 | 기본 임베딩 | 1.1B, 2048차원(1024로 축소 저장) | 0.8027 | Apache-2.0 표기, 직접 상위 모델은 OpenMDW-1.1 | [HF](https://huggingface.co/nlpai-lab/KURE-v3), [상위: Nemotron-3-Embed-1B](https://huggingface.co/nvidia/Nemotron-3-Embed-1B-BF16), [기반: Ministral-3-3B](https://huggingface.co/mistralai/Ministral-3-3B-Base-2512) |
| KURE-v1 | 임베딩 후보 | 568M, 1024차원 | 0.7616 | MIT | [HF](https://huggingface.co/nlpai-lab/KURE-v1) |
| snowflake-arctic-embed-l-v2.0-ko (arctic-ko) | 임베딩 후보 | 568M, 1024차원 | 모델 카드에 같은 기준 점수 없음 | Apache-2.0 | [HF](https://huggingface.co/dragonkue/snowflake-arctic-embed-l-v2.0-ko) |
| Qwen3-Embedding-4B | 임베딩 후보(16GB GPU) | 4B, 2560차원(1024로 축소 가능) | 모델 카드에 같은 기준 점수 없음 | Apache-2.0 | [HF](https://huggingface.co/Qwen/Qwen3-Embedding-4B) |
| KURE-v2 | 재채점 보류 카드(토큰 단위 비교) | 154M | 0.8160 | Apache-2.0 | [HF](https://huggingface.co/nlpai-lab/KURE-v2) |
| KURE-Reranker-nano | 리랭커 후보(CPU 친화) | 149M | 0.8757(리랭커 벤치) | Apache-2.0 | [HF](https://huggingface.co/nlpai-lab/KURE-Reranker-nano) |
| Qwen3-Reranker-4B | 리랭커 후보(GPU) | 4B | 0.8916(리랭커 벤치) | Apache-2.0 | [HF](https://huggingface.co/Qwen/Qwen3-Reranker-4B) |

- KURE-v3 사용법: sentence-transformers에서 질문은 `encode_query`, 문서는 `encode_document`로 변환한다(접두어 자동 부여). `truncate_dim=1024`로 축소한다. Windows에서는 attention 구현으로 `sdpa`를 쓴다. Ministral3 구조라 최신 transformers가 필요하다.
- 리더보드: [nlpai-lab/KURE](https://github.com/nlpai-lab/KURE)
- PyTorch GPU판은 PyPI에 없고 PyTorch 색인(`https://download.pytorch.org/whl/cu130`)에서 받는다. 다른 패키지를 `-U`로 올리면 PyPI의 CPU판으로 바뀌므로, uv 설정에서 torch의 색인을 고정한다.
- 처음 로드할 때 Hugging Face에서 모델(약 2.2GB)을 받는다. 받은 뒤에는 `HF_HUB_OFFLINE=1`로 네트워크 없이 로드된다. 회사 PC에는 모델 파일을 미리 옮겨 설치할 수 있다.

## PoC-4 결과 (2026-11-08, RTX 3070 Ti 8GB)

스크립트는 `poc/poc4_kure.py`다. 환경은 Python 3.12, torch 2.14.1+cu130, transformers 5.22.2, sentence-transformers 6.2.0, bfloat16, `attn_implementation="sdpa"`.

| 항목 | 결과 |
|---|---|
| 로드 | sdpa로 로드됨. 캐시에서 3.1초(최초 다운로드 포함 67초). 로드 직후 VRAM 2.13GiB |
| 모델 카드 재현 | 카드 예시 점수와 최대 차이 0.0004(카드는 flash_attention_2). 1024차원으로 줄여도 순위 같음 |
| `truncate_dim=1024` | 출력 1024차원 확인 |
| 샘플 메일 길이(인용 포함 전체 본문) | 중앙값 1,040토큰, 90% 2,245, 최대 3,939 |
| 문서 임베딩(256통, 배치 16) | 최대 512토큰: 35.5통/초, 최대 VRAM 2.58GiB · 1,024: 18.8통/초, 3.02GiB · 2,048: 12.1통/초, 3.95GiB · 4,096: 8.5통/초, 5.5GiB |
| 질문 임베딩 | 1건당 11.3ms |

- 실제 색인은 인용을 뺀 새 본문만 임베딩하므로 위 길이보다 짧다. 최대 4,096토큰으로 잡아도 5천 통은 약 10분, 5만 통은 약 1.6시간(단순 비례 추정)이다.
- 로드할 때 transformers가 `rope_parameters`의 `apply_yarn_scaling` 키를 모른다는 경고를 내지만 점수는 카드와 일치했다.

## PoC-5 결과 (2026-11-08)

스크립트는 `poc/poc5_sqlite.py`다. Python 3.12.0의 내장 SQLite 3.42.0, sqlite-vec 0.1.9, kiwipiepy 0.24.1을 썼다. 벡터는 무작위 1024차원 값으로 대신했다.

| 항목 | 결과 |
|---|---|
| 확장 로드 | `enable_load_extension` + `sqlite_vec.load`로 로드됨. 내장 SQLite에 FTS5 포함 |
| 한 트랜잭션 쓰기 | 메일·FTS·벡터·진행 위치 4개 테이블을 한 트랜잭션으로 쓰고, 중간 실패 시 4개 모두 0건으로 되돌려짐. 256통 쓰기 0.16초 |
| Kiwi 토큰화 | 256통 3.1초(초당 약 17만 자) |
| 키워드 재현율 | 본문 명사 40개에 받침에 맞는 조사(을/를)를 붙여 검색: Kiwi 토큰 색인 0.971, 원문 그대로 `unicode61` 색인 0.637. `bm25()` 동작 |
| 벡터 KNN | 결과가 numpy 전수 비교와 같음. 메타데이터 열(`folder`) 조건을 KNN과 함께 걸 수 있음 |
| 5만 건 | 1024차원 float32 5만 건 넣기 18.5초, 파일 197MiB, k=20 KNN 중앙값 145ms |

- Kiwi는 복합명사를 한 토큰으로 두기도 한다(예: "냉각수"). "냉각"으로 찾으면 놓치므로 질의 확장이나 접두 검색 여부를 검색 설계에서 정한다.
- 색인에 남길 품사는 명사류(NN*, NR, NP), 동사·형용사 어간(VV, VA), 어근(XR), 외국어·숫자·한자(SL, SN, SH)로 시험했다. 잘못된 조사가 붙은 질의는 Kiwi가 조사를 동사로 분석할 수 있다.

## 검색 품질 조정 (P1)

2026-11-09, RTX 3070 Ti 8GB, 샘플 배포본 QA 96문항과 PST 임시 사본. 모든 메일을 등재로 두고 이미지·첨부·메일 AI 해석은 생략했다(이미지만 있는 유형은 한계). Recall@10은 스레드 접기 전 정답 메일 중 하나라도 상위 10에 든 비율. 시간은 KURE 질의 모델을 CPU에 미리 올린 상태의 평균이다. 합성 배포본이라 숫자는 설정 비교에만 쓴다([검색 흐름](../design-docs/search-design.md)).

**기준선(조정 전, 변환 없음)**: 키워드만 0.938·MRR 0.756, 벡터만 0.979·0.792, RRF(k=60, 같은 가중치) 0.948·0.798. 질의 변환 포함 0.969, 평균 7.1초.

**RRF 조정**: 유형별 층화·고정 시드로 학습 48·확인 48문항으로 나눠, bm25 칸 가중치 3조합 × 키워드 가중치 4개 × k 4개(48조합)를 학습 묶음에서 고르고 확인 묶음으로 검증했다. 선택: bm25(3, 1, 0.7, 0.5), 키워드 0.25·벡터 1.0, k=30, 변형 질의 0.35.

| 묶음 | Recall@10 전 → 후 | MRR 전 → 후 |
|---|---|---|
| 학습 | 0.938 → 0.979 | 0.792 → 0.783 |
| 확인 | 0.958 → 0.979 | 0.805 → 0.828 |
| 전체 | 0.948 → 0.979 | 0.798 → 0.805 |

원인: 같은 가중치·k=60에서는 키워드·벡터 두 목록에 함께 나온 관련 낮은 메일이 올라갔다. 영어 질문(한국어 본문 키워드 불일치)과 PDF 답(키워드 목록 밖)은 벡터 1~5위였지만 RRF에서 11~30위로 밀렸다. 영어 Recall 0.5 → 1.0, PDF 0.67 → 1.0, 링크 0.8 → 1.0. 차량 맥락 유형은 1.0 → 0.8로 한 문항 떨어졌다.

**리랭커 비교**(변환 없음, 조정 RRF 상위 30 재채점):

| 방식 | Recall@10 | MRR | 평균 응답 | 리랭커 단계 | GPU 최대 할당 |
|---|---|---|---|---|---|
| 리랭커 없음 | 0.979 | 0.805 | 0.97초 | - | - |
| KURE-Reranker-nano | 0.969 | 0.771 | 1.19초 | 0.40초 | 0.4GB |
| Qwen3-Reranker-4B | 0.969 | 0.760 | 49.4초 | 48.7초 | 7.9GB |

- 리랭커는 영어(MRR 0.42 → 0.71·0.88)·PDF(0.61 → 0.83) 문항 순위를 올렸지만 이미지·다중 근거·잡음 문항에서 내려 전체로는 낮았다. 그래서 기본은 끈다(사용자 결정).
- Qwen 4B와 KURE를 함께 GPU에 올리면 최대 9.9GB로 8GB를 넘는다. 위 비교는 KURE를 CPU에 둔 결과이고, 그래도 공유 메모리로 넘쳐 느렸다. 후보 10개로 줄여도 한 번에 15~21초였다.
- nano 후보 수: 10·20·30개 중 10개가 확인 묶음 Recall 0.979로 가장 높았다(20·30개는 0.958). 켜면 10개를 쓴다.

**질의 변환**: 짧은 핵심어 지시문, 출력 256토큰, 생각 끔, JSON 형식 강제로 변환 시간이 평균 5.2초 → 0.93초, 변환 포함 전체 7.1초 → 2.28초가 됐다. 변환 포함 Recall@10은 0.938·MRR 0.787로, 변환 없는 RRF(0.979)보다 Recall이 낮다(다중 근거·본문 사실·PDF 유형). 변형 질의 가중치 0.35·0.7·1.0 비교에서 0.35가 확인 묶음 MRR이 가장 높았다. 기간 필터는 "지난주"를 틀리는 일이 있어 달력 주 보정을 더했고, 합성 3문항(한국어 상대 기간·월, 영어 날짜)에서 날짜·사람·반대 언어 변형이 모두 맞았다.

**결과 조립**: 쪽에 들어가는 메일만 미리보기를 만들고 요청 안에서 같은 원천의 글 조립을 나눠 써서 0.52초 → 0.32초.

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
