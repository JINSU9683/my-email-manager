---
type: Reference
title: 메일 본문·첨부 처리와 렌더링
description: 인용 분리, 근사 중복, 문서 변환, 한국어 OCR, 로컬 비전 모델, HTML 정제
last_verified: 2026-11-08
---

# 메일 본문·첨부 처리와 렌더링

정규화·첨부 처리·메일 뷰어가 쓰는 외부 라이브러리와 모델이다. 버전·날짜는 2026-11-08 조사 기준이다.

## Office 개체 모델과 PPTX

Office 보안 문서는 변환 저장 없이 개체 모델에서 읽는다. Word의 링크 자동 갱신은 [Options.UpdateLinksAtOpen](https://learn.microsoft.com/en-us/office/vba/api/word.options.updatelinksatopen)로 끄고, 매크로는 [Application.AutomationSecurity](https://learn.microsoft.com/en-us/office/vba/api/word.application.automationsecurity)의 ForceDisable로 차단한다. PowerPoint는 [Presentations.Open](https://learn.microsoft.com/en-us/office/vba/api/powerpoint.presentations.open)의 ReadOnly·WithWindow를 사용한다. 평문 PPTX는 [python-pptx 문서](https://python-pptx.readthedocs.io/en/latest/)의 도형·표·노트 API로 읽는다.

## 인용 분리와 중복

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| mail-parser-reply | 텍스트 인용 분리(한국어 규칙 포함, 작성자 미검증 표시) | MIT | [GitHub](https://github.com/alfonsrv/mail-parser-reply) |
| talon, quotequail | Outlook HTML 인용 구조 판별 로직 참고 | Apache-2.0, MIT | [talon](https://github.com/mailgun/talon), [quotequail](https://github.com/closeio/quotequail) |
| datasketch | MinHash 기반 근사 중복 탐지(현재 미사용: 후보가 같은 대화로 좁혀져 정확한 유사도로 충분) | MIT | [GitHub](https://github.com/ekzhu/datasketch) |
| BeautifulSoup4 + lxml | 메일 HTML 구조 읽기(인용 분리, 정리) | MIT, BSD-3-Clause | [BeautifulSoup](https://www.crummy.com/software/BeautifulSoup/), [lxml](https://lxml.de/) |
| markdownify | HTML 조각을 Markdown으로 변환 | MIT | [GitHub](https://github.com/matthewwithanm/python-markdownify) |

- Outlook HTML 구조(구분선, 헤더 블록)로 먼저 자르고, 텍스트는 규칙으로 처리한다.
- 한국어 Outlook 인용 머리글("-----원본 메시지-----", "보낸 사람:", "받는 사람:", "참조:", "제목:", "보낸 날짜:")은 규칙을 직접 추가하고 검증해야 한다.

## 첨부 문서와 이미지

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| python-docx | `.docx` 문단·표 읽기(채택) | MIT | [GitHub](https://github.com/python-openxml/python-docx) |
| openpyxl | `.xlsx` 값 읽기(채택) | MIT | [문서](https://openpyxl.readthedocs.io/) |
| pypdfium2 | PDF 텍스트 층·쪽 렌더링(채택) | Apache-2.0 / BSD-3-Clause | [GitHub](https://github.com/pypdfium2-team/pypdfium2) |
| Pillow | 이미지 크기·PNG 변환(채택) | MIT-CMU | [GitHub](https://github.com/python-pillow/Pillow) |
| docling | PDF·Office → Markdown(표 포함). torch 의존으로 보류 | MIT | [GitHub](https://github.com/docling-project/docling), [지원 포맷](https://docling-project.github.io/docling/usage/supported_formats/) |
| markitdown | 가벼운 대체 변환기 | MIT | [GitHub](https://github.com/microsoft/markitdown) |
| PaddleOCR (PP-OCRv5 한국어) | 한국어 OCR(대체 경로) | Apache-2.0 | [GitHub](https://github.com/PaddlePaddle/PaddleOCR), [한국어 모델](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec) |
| Ollama `qwen3-vl:8b-instruct` | 내용 이미지 텍스트화·설명(기본 로컬 비전 모델) | Apache-2.0 | [qwen3-vl](https://ollama.com/library/qwen3-vl) |
| Ollama `gemma4:e4b` | 빠른 대안(프롬프트에 민감) | Apache-2.0 | [gemma4](https://ollama.com/library/gemma4) |

- 8GB VRAM에서는 비전 모델과 임베딩 모델(KURE-v3)을 함께 올릴 수 없다. GPU 작업은 한 번에 한 모델씩 순서대로 하고, 다른 단계로 넘어가기 전에 Ollama 모델을 내린다(`keep_alive: 0` 또는 `ollama stop`).
- `qwen3-vl:8b` 기본 태그는 생각(thinking) 모델이다. Ollama 0.31.1과 0.40.15 모두 `think: false`가 적용되지 않아 생각만 출력하다 길이 제한에 걸렸다. 생각 단계가 없는 `-instruct` 태그를 쓴다.
- `gemma4:e4b`는 Ollama 0.31.1에서 적재되지 않는다(llama-server 비정상 종료). 0.40.15부터 동작한다.
- PaddleOCR 3.x(paddlepaddle 3.3 CPU)는 oneDNN 경로에서 `NotImplementedError`가 나므로 `enable_mkldnn=False`로 만든다.

## PoC-6 결과 (2026-11-08, RTX 3070 Ti)

스크립트는 `poc/poc6_image_text.py`다. 샘플 PST에는 한국어 스크린샷이 없어서, 정답을 아는 한국어 이미지 3장(문단, 표, 13px 작은 글씨 결재 화면)을 맑은 고딕으로 만들어 글자 정확도를 쟀다. 샘플 PST의 실제 이미지 5장(사진, 그래프, 간트 차트)은 출력을 눈으로 비교했다. 누락·오인식률은 정답 글자 중 옮기지 못했거나 틀린 비율이며, 모델이 덧붙인 설명은 벌점에 넣지 않았다. 처음에는 Ollama 0.31.1로 쟀고, gemma4 때문에 0.40.15로 올린 뒤 같은 이미지로 다시 쟀다.

| 방식 | Ollama | 문단 | 표 | 작은 글씨 | 이미지당 시간(중앙값) | 비고 |
|---|---|---|---|---|---|---|
| `qwen3-vl:8b-instruct` | 0.31.1 | 0.0 | 0.0 | 0.0 | 2.2초 | 6.4GB 전부 GPU. 표를 Markdown 표로 재구성, 사진·그래프 설명 생성 |
| `qwen3-vl:8b-instruct` | 0.40.15 | 0.0 | 0.0 | 0.0 | 5.1초 | 6.9GB 중 20%가 CPU로 넘어가 느려짐. `num_ctx` 4096이면 14% CPU, 2.8~4.4초 |
| `gemma4:e4b` | 0.40.15 | 0.824 / 0.0 | 0.0 | 0.009 | 1.1초 | 긴 지시문에서 "이미지가 없다"며 문단 이미지를 거부(0.824). 짧은 지시문("이미지 안의 글자를 그대로 옮겨 적어라")에서는 문단 0.0. "결재"를 "결제"로 읽음 |
| PaddleOCR 한국어(CPU) | - | 0.0 | 0.017 | 0.009 | 5.7~5.9초 | 줄 단위 텍스트만, 구조·설명 없음. 그래프 눈금에서 잡음 |
| `qwen3-vl:8b`(생각 모델) | 둘 다 | 실패 | 실패 | 실패 | 42~74초 | `think: false`가 무시되어 생각만 출력하다 길이 제한 |

- 실제 이미지: qwen3-vl은 간트 차트의 작업명·진척률·발음 기호까지 맞게 옮겼지만, 날짜 칸 숫자를 실제보다 많이 만들어 냈다. 글자가 빽빽한 도표에서는 지어낸 글자가 섞일 수 있다. gemma4는 사진 속 숫자 "932"를 "152"로 읽는 등 짧은 글자 판독이 더 부정확했다.
- 결론: 기본 경로는 `qwen3-vl:8b-instruct`로 한다. 정확하고 지시문에 덜 민감하다. `gemma4:e4b`는 3~5배 빠르지만 지시문에 따라 거부하거나 오독해, 쓰려면 짧은 지시문과 거부 응답 감지가 필요하다. 원문 글자 정확도가 중요한 이미지에 PaddleOCR 결과를 함께 저장해 검색 색인에 쓰는 방안은 첨부 처리 설계에서 정한다.
- Ollama 버전에 따라 같은 모델의 메모리 사용과 속도가 달라졌다. 설치 시 Ollama 버전을 기록하고, 회사 PC의 버전으로 다시 잰다.
- 장식 이미지: 샘플 PST의 이미지 735개 중 고유 이미지는 30개였다. 그중 28개가 여러 메일에 반복됐고, 반복 이미지 대부분이 800px급 사진·도표였다(회신이 인용 이미지를 다시 담음). 서명 로고는 240x64, 1KB대였다. 그래서 장식 판별은 크기 기준으로 하고, 반복 이미지는 해시로 한 번만 처리한다.
- 회사 PC(A4000 16GB)와 실제 회사 스크린샷으로 다시 비교해야 한다.

## 렌더링

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| DOMPurify | 메일 HTML 정제(브라우저 쪽 후보, 채택 안 함: CSP 머리글을 주려고 서버 정제를 택함) | Apache-2.0 / MPL-2.0 | [GitHub](https://github.com/cure53/DOMPurify) |
| nh3 | 메일 HTML 정제(서버, Rust ammonia 바인딩, 채택) | MIT | [PyPI](https://pypi.org/project/nh3/) |

- 서버에서 `cid:` 이미지 주소를 앱 내부 주소로 바꾸고, 원격 이미지는 기본 차단한다.
- 정제한 HTML은 스크립트를 허용하지 않는 sandbox iframe에 넣는다.
- bleach는 2026-06에 유지보수가 중단되어 쓰지 않는다.
