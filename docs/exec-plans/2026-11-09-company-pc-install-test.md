---
type: Execution Plan
title: 회사 PC 설치 시험
description: 회사 PC(기존 Outlook, Exchange Online, RTX A4000)에 앱을 설치하고 실제 메일로 P0를 확인하는 절차와 체크리스트
status: in-progress
last_updated: 2026-11-11
---

# 회사 PC 설치 시험

남은 확인은 [회사 PC 필수 확인](2026-11-11-company-pc-check.md)에서 관리한다. P0의 마지막 확인이다([P0 실행 계획](phase-0-ingestion.md) 10단계). P1의 회사 PC 확인(실제 메일 평가 세트, 뷰어)도 함께 한다([P1 실행 계획](phase-1-search.md)). 개발 PC에서는 실제 회사 메일을 다루지 않으므로, 실제 Outlook·실제 PST·하룻밤 정기 실행은 여기서 처음 확인한다. 회사 메일 환경에서 이미 확인한 사실은 [PST·Outlook 참고](../references/pst-outlook-reference.md#회사-메일-환경-2026-11-09-사용자-확인)에 있다.

## 지킬 것

Office 보안 문서 확인: 설정에서 Word·Excel·PowerPoint 설치 여부(각 예/아니오), Office 처리 켬(예/아니오)을 기록하고 사내 DRM 첨부를 포함한 메일을 적재한다. 판별 유형별 건수, needs_office·done·protected·failed 건수, 텍스트 검색 성공 건수, 처리 전후 사용자 Office 문서 유지(예/아니오), 임시 파일 잔여 수, 새 Office 프로세스 잔여 수를 회수한다. 설정을 끈 뒤 대기 수가 유지되는지(예/아니오), 다시 켠 뒤 완료되는지(예/아니오), 회사 내용이 PC 밖으로 나가지 않았는지(예/아니오)만 추가하며 파일명·원문·화면은 반출하지 않는다.

- 회사 메일과 그 파생물(데이터 폴더, 보고서, 화면 캡처)은 회사 PC 밖으로 가져오지 않는다. 결과는 숫자와 예·아니오로만 옮겨 적는다.
- 메일 내용은 로컬 모델(Ollama)과 허용된 사내 endpoint에만 보낸다([SECURITY](../SECURITY.md)).
- OST는 건드리지 않는다. PST는 앱이 읽기만 한다. 시험 중 PST 규칙이 쓰고 있는 PST를 앱이 읽으면 잠김 대기(`pending_locked`)로 넘어가는 것이 정상이다.

## 1. 옮기기와 설치

회사 PC에서는 GitHub에 접근할 수 없다(사내 정책). 앱이 받는 패키지·모델은 GitHub를 거치지 않으므로(PyPI, download.pytorch.org, npm, Hugging Face, Ollama 모델 저장소) 회사 PC에서 직접 받고, GitHub를 거치는 설치 경로만 피한다. Ollama는 회사 PC에 이미 설치돼 있다.

- [x] 개발 PC에서 저장소를 묶는다: `git bundle create mailmgr.bundle --all`(약 0.6MB. 추적 파일만 들어가므로 `pst_sample/`·`.env`·`.venv`·데이터 폴더는 빠진다). 화면을 미리 빌드해 가려면 `web/dist`(약 265KB)도 함께 옮긴다. 회사 PC에서 `git clone mailmgr.bundle mailmgr`, 옮긴 `web-dist`는 `mailmgr\web\dist`로 복사한다. 개발 PC에서 만든 묶음은 `%USERPROFILE%\mailmgr-transfer`에 둔다.
- [x] Python 3.12는 python.org 설치본을 먼저 설치한다. Python이 없으면 uv가 GitHub에서 Python을 받으려 하기 때문이다.
- [x] uv는 `py -3.12 -m pip install --user uv`(PyPI)로 설치한다. 공식 설치 스크립트는 GitHub 릴리스에서 받으므로 쓰지 않는다. `uv`가 PATH에 없다고 나오면 `py -3.12 -m uv …`로 부른다.
- [x] `nvidia-smi`의 CUDA Version이 13.0 이상인지 본다(torch CUDA 13.0 휠).
- [x] `uv sync`(torch CUDA 휠 등 수 GB를 받는다). 화면을 회사 PC에서 빌드할 때만 Node.js(LTS)를 설치하고 `cd web && npm ci && npm run build`. 옮겨 온 `web/dist`를 쓰면 Node.js는 필요 없다.
- [x] `ollama pull gemma4:e4b`, `ollama pull qwen3-vl:8b-instruct`.
- [x] `uv run pytest`가 통과한다(기본 시험은 실제 Outlook·모델을 쓰지 않는다). 가능하면 `MAILMGR_TEST_EMBED=1`, `MAILMGR_TEST_LLM=1`도 돌려 GPU 경로를 본다.

## 2. 초기 구축

`uv run mailmgr serve` 뒤 http://127.0.0.1:8765 에서 마법사를 따른다.

- [x] 환경 점검: GPU(A4000 16GB), Outlook 설치, Ollama "실행 중 · 필요한 모델 준비됨"이 보인다.
- [x] 임베딩 모델(KURE-v3) 내려받기와 확인이 끝난다.
- [x] LLM 연결 시험: 로컬 Ollama가 통과한다. 사내 endpoint를 쓸 경우 `mailmgr llm set-key`로 키를 넣고 연결 시험만 한다.
- [x] 원천 지정: 3개월보다 오래된 메일을 담은 PST(사용자 규칙이 복사해 두는 PST)를 추가하고 "Outlook 대체 원천"으로 표시한다. Outlook 감시 폴더를 고른다("Outlook 폴더 불러오기").
- [ ] 초기 적재가 끝난다. 기록할 것: 메일 수, 걸린 시간, 실패 항목 수, GPU 메모리 최대값(`nvidia-smi`), 데이터 폴더 크기. 낮에 하면 해석은 "해석 대기 N통"으로 미뤄지는 것이 정상이다.
- [x] 해석 속도 실측: 설정 → 고급의 해석 시간대를 지금부터 1시간으로 잠시 바꾸고 "지금 동기화"를 눌러 1시간 동안 해석한 메일 수를 기록한다(통당 시간, 메일 원천 화면의 예상 일수). 끝나면 시간대를 02:00~07:00으로 되돌린다.
- [ ] 일시정지·재개와 서버 강제 종료 뒤 이어하기가 동작한다.
- [ ] PST와 COM에 같이 있는 최근 메일이 한 통으로 합쳐진다(메일 수가 PST+COM 합보다 적다).

## 2-1. 검색과 메일 뷰어(P1)

초기 적재와 색인이 끝난 뒤 한다. 질문·메일·결과 화면은 회사 PC 밖으로 가져오지 않고 숫자만 적는다.

- [ ] 검색 탭에서 몇 가지 질문을 해 본다. 기록할 것: 단계별 시간 줄의 전체 시간(질의 변환 포함 3초·제외 1초 목표), 기간·사람 칩이 맞게 나오는지(예·아니오), "첨부 안에서도 찾기"를 끄면 결과가 바뀌는지.
- [ ] 설정 → 검색 품질 → "질문 후보 만들기"(평가 질문 단계의 LLM(로컬 또는 사내 API)이 검색 색인까지 끝난 최근 등재 메일 20통으로 후보를 만든다). 정답 메일을 뷰어로 열어 확인하고 채택·수정해 20문항을 만든다. 모자라면 직접 추가한다.
- [ ] "지금 평가"(회사 PC 사용자 세트, 질의 변환 사용). 기록할 것: Recall@10, MRR, 평균 응답 시간, 유형별 Recall.
- [ ] (선택) 리랭커 비교: 같은 화면의 리랭커를 KURE-Reranker-nano로 바꿔(처음 한 번 약 0.6GB 내려받기) 다시 평가하고 숫자를 적는다. A4000 16GB면 Qwen3-Reranker-4B(약 8GB)도 비교할 수 있다. 끝나면 "끔"으로 되돌린다.
- [ ] 메일 뷰어로 실제 메일 몇 통을 Outlook과 나란히 본다(표·이미지·서식 손실 예·아니오). 옛 한국어 인코딩(`ks_c_5601-1987`) 메일이 있으면 한글이 깨지지 않는지 본다.

## 3. 정기 실행

- [ ] 마법사 6단계에서 세 작업(`mailmgr-hourly`, `mailmgr-nightly`, `mailmgr-morning`)을 등록하고, 작업 스케줄러에서 사용자 권한·로그온 시에만 실행으로 보이는지 확인한다.
- [ ] Outlook을 켠 채 1시간 작업이 돌고, 새 메일이 다음 작업에서 들어온다. 콘솔 창이 뜨지 않는다.
- [ ] 하룻밤 뒤: 02:00 작업 결과가 "메일 원천" 화면에 성공으로 보이고, 최근 메일부터 해석되어 메일 원천 화면의 해석 대기 수가 줄었다. 08:30 아침 알림이 뜬다.
- [ ] 메일을 다른 폴더로 옮긴 다음 날, 메일 수가 늘지 않고 폴더만 바뀐다(EntryID 바뀜·SearchKey 유지는 확인됨).
- [ ] 3개월 캐시 밖으로 밀려난 메일이 "메일함에서 사라짐"이 아니라 "오프라인 기간 밖"(`outside_offline_window`)으로 기록되고 계속 검색되는지 본다. 실제로 지운 메일은 "메일함에서 사라짐"이어야 한다.
- [ ] Outlook을 끈 채 "지금 동기화": 앱이 Outlook을 창 없이 띄워 동기화하고 닫는다. Outlook을 띄울 수 없게 하면(예: 프로필 선택 창이 뜨는 경우) 대체 PST를 읽고, 둘 다 실패하면 아침 알림에 "메일 동기화 실패"가 뜬다.

## 4. 결과 정리

- [ ] 위 기록(숫자·예/아니오)을 개발 PC로 옮겨 [P0 실행 계획](phase-0-ingestion.md) 10단계, [P1 실행 계획](phase-1-search.md), `ARCHITECTURE.md` 구현 상태에 반영한다. 리랭커 기본(끔)은 회사 PC 평가 숫자로 다시 정한다.
- [ ] 실패·이상은 메일 내용 없이 증상과 단계만 적어 다음 작업으로 남긴다.
