---
type: Reference
title: 오픈소스 이메일 매니저 유사 프로젝트
description: Outlook·PST 수집, 로컬 메일 검색, 근거가 달린 질의응답과 이메일 자동화 관점에서 비교한 오픈소스 10개
last_verified: 2026-11-28
---

# 오픈소스 이메일 매니저 유사 프로젝트

**EmailOps는 로컬 AI 메일 앱, MailFathom은 근거가 달린 메일 질의응답, MailCraft는 PST 가져오기에서 MailManager와 가깝다.** Onyx는 Microsoft 365 메일까지 다른 업무 문서와 함께 검색하는 RAG 비교 대상이다.

## 비교 기준

MailManager는 Windows의 Outlook COM에서 증분 수집하거나 PST를 직접 읽고, 메일 사본을 합치고 스레드와 인용 관계를 복원한다. 한국어 형태소 기반 키워드 검색과 벡터 검색을 결합하고, 첨부·이미지 해석과 문서 계보, 근거 문장까지 열 수 있는 질의응답, 미리 생성한 스레드 카드를 구현했다. 토픽 다이제스트와 위키 페이지, 승인 후 Outlook에 저장하는 회신 초안은 계획 단계다. [현재 아키텍처](../ARCHITECTURE.md)

메일 입력과 보관 방식, 검색과 답변 기능, 메일에서 할 수 있는 작업 중 하나 이상이 겹치고 공개 라이선스를 확인할 수 있는 프로젝트를 골랐다. 장단점은 **개인용 Outlook·PST 업무 지식 검색**에 적용할 때의 평가다. 공식 저장소와 문서 기준으로 조사했으며 동일한 한국어 메일 세트로 설치·성능·답변 품질을 비교하지는 않았다.

## 유사 프로젝트 10개

| 프로젝트와 소개 | MailManager와 공통점 | 주요 차이 | 상대적 장점과 제약 |
|---|---|---|---|
| **1. EmailOps** · Apache-2.0. Gmail, Microsoft 365, IMAP 계정을 묶는 로컬 AI 데스크톱 메일 앱. | 로컬 SQLite와 모델, 메일 분류, 의미 검색, 메일 질의응답을 제공한다. | Outlook은 Microsoft Graph로 연결한다. 스레드와 페르소나를 활용한 회신 초안과 예약 발송을 제공한다. | **장점** 기본 내장 모델로 별도 Ollama 데몬 없이 시작할 수 있고 여러 계정에서 실제 메일 작업을 할 수 있다. **제약** 공개된 수집 경로에서 PST 직접 가져오기나 Outlook COM을 확인할 수 없다. OpenRouter도 선택할 수 있으므로 AI 처리 위치는 모델 설정에 따라 달라진다. [공식 저장소](https://github.com/emailops/emailops#features) |
| **2. MailFathom** · AGPL-3.0-only. IMAP을 PostgreSQL로 동기화하고 MCP로 AI 도구를 제공하는 자체 호스팅 서비스. | 메일을 자체 저장소에 색인하고, 키워드와 임베딩 기반 검색 및 메일 출처가 달린 답변을 제공한다. | 메일 읽기와 질문은 MCP 클라이언트로 접근한다. 읽기, 플래그 변경, 초안 저장과 발송 권한을 별도로 부여한다. | **장점** 여러 에이전트 클라이언트에 같은 메일 검색을 제공하며 쓰기 권한을 제어할 수 있다. **제약** PostgreSQL과 서비스 운영이 필요하고 IMAP 중심이라 PST 아카이브에는 별도 변환·적재 경로가 필요하다. 초기 버전 사이에 호환성이 바뀔 수 있다. [공식 저장소](https://github.com/fathomise/MailFathom#what-an-agent-gets) |
| **3. Semantic Mail** · MIT. Gmail을 의미로 검색하고 질문할 수 있는 Python CLI. | 메일을 벡터로 색인하고 검색 결과를 바탕으로 답변한다. Ollama 모델을 로컬에서 쓸 수 있다. | Gmail API와 OAuth, ChromaDB, `sync`·`search`·`ask` 명령을 쓴다. | **장점** Gmail의 동기화·임베딩·질의 흐름을 작은 구성으로 시험하기 쉽다. **제약** Gmail 계정 연결이 전제라 Outlook·PST에 바로 적용하기 어렵고, 터미널이 주 인터페이스다. [공식 저장소](https://github.com/yahorbarkouski/semantic-mail) |
| **4. MailCraft** · MIT 또는 Apache-2.0. Rust로 만든 공개 베타 메일·일정·연락처 앱. | Windows에서 Outlook 계정과 PST 메일을 다루고 로컬 메일함 검색과 대화 보기를 제공한다. | 계정 연결은 Microsoft Graph 등을 쓰고, 파일은 독립 PST 파서로 가져온다. PST 내 연락처·일정·작업·메모 등도 가져온다. | **장점** Outlook 없이 PST를 읽고 메일 이외의 데이터도 옮길 수 있다. **제약** 공개 베타이며, 본 프로젝트와 같은 한국어 하이브리드 검색과 근거 검증형 질의응답은 공식 기능에서 확인되지 않는다. [공식 저장소](https://github.com/UCSLabs/mailcraft), [공식 릴리스](https://github.com/UCSLabs/mailcraft/releases/tag/v0.12.0) |
| **5. Thunderbird** · MPL. 여러 메일 계정을 한 곳에서 관리하는 오픈소스 데스크톱 클라이언트. | PC에서 메일을 읽고, 본문·보낸 사람 등을 검색하며, 계정·사람·기간으로 결과를 좁힐 수 있다. | 메일 송수신과 계정 관리가 중심이다. Outlook 가져오기는 설치된 Outlook을 사용한다. | **장점** 여러 계정을 대상으로 전문 검색과 상세 필터를 기본 제공한다. **제약** PST 파일만 있을 때 기본 가져오기 도구로는 부족하고, 기본 검색은 단어 중심이라 근거가 달린 AI 답변은 별도 구성 영역이다. [라이선스](https://updates.thunderbird.net/en-US/thunderbird/about/rights/), [전문 검색](https://support.mozilla.org/en-US/kb/global-search), [Outlook 가져오기](https://support.mozilla.org/en-US/kb/thunderbird-import) |
| **6. DocFetcher** · EPL. Outlook PST와 일반 문서를 함께 색인하는 데스크톱 전문 검색 도구. | 로컬 PST의 메일 본문과 PDF 같은 첨부 텍스트를 검색할 수 있다. | PST와 PC의 문서·압축 파일을 모두 검색 대상으로 삼는다. 메일 결과는 텍스트 미리보기로 보여 준다. | **장점** PST와 별도 폴더에 둔 업무 문서를 한 검색창에서 찾는 데 적합하다. **제약** 오픈소스판은 일반 텍스트 본문만 읽으므로 HTML·RTF만 있는 메일은 본문 검색에서 빠진다. ZIP 안의 PST를 먼저 풀어야 하며, 메일에 첨부된 ZIP의 내부 파일도 색인하지 않는다. [오픈소스 배포 페이지](https://sourceforge.net/projects/docfetcher/), [개발사의 Outlook 지원 비교](https://docfetcherpro.com/outlook-support/) |
| **7. Recoll** · GPL. 메일과 첨부를 포함해 여러 로컬 파일을 색인하는 데스크톱 전문 검색 도구. | 로컬 파일, 메일과 첨부 내부 텍스트를 검색한다. 두 프로젝트 모두 PST 처리에 libpff 계열을 사용한다. | Recoll은 `pffexport`로 PST·OST를 처리하고, 압축 파일 속 메일과 첨부처럼 중첩된 문서까지 폭넓게 색인한다. | **장점** 메일함과 분리된 업무 파일이나 중첩 첨부를 함께 탐색할 수 있다. **제약** Windows 배포본에는 해당 PST 도우미가 포함되나 다른 플랫폼에서는 별도 빌드가 필요하다. 공식 기능은 전문 검색 중심이다. [프로젝트 소개](https://www.recoll.org/), [지원 형식과 의존성](https://recoll.org/pages/features.html) |
| **8. Piler 오픈소스판** · GPL-3.0. 조직의 메일을 SMTP 등으로 수집해 검색·복원하는 자체 호스팅 아카이브. | 메일과 첨부의 중복을 제거하고, 메일을 검색·열람한다. | EML·MBOX·IMAP·POP3 가져오기를 지원하고, 보존 정책과 감사 기록을 제공한다. | **장점** 암호화와 보존 규칙을 갖춰 조직 단위 메일 보관에 적합하다. **제약** 별도 서버 운영이 필요하고, PST에서 개별 메일을 먼저 추출해야 한다. 의미 검색은 Enterprise 기능이다. [라이선스](https://github.com/jsuto/piler/blob/master/LICENSE), [메일 가져오기](https://www.mailpiler.org/documentation/importing-emails/), [에디션 비교](https://www.mailpiler.org/compare/) |
| **9. Paperweight** · MIT. 메일에서 가입 서비스와 개인정보 노출 흔적을 찾아 주는 로컬 데스크톱 앱. | 계정을 연결해 메일을 PC에서 분석하고, 분석 결과를 근거 메일과 연결한다. | Outlook·IMAP 등의 메일로 회사별 가입 흔적과 개인정보를 찾고, 수신 거부·데이터 삭제 요청에 집중한다. | **장점** 정리 대상과 관련 증거를 계정·회사별 화면에서 살펴볼 수 있다. **제약** 결과가 개인정보 관리 목적에 맞춰져 있으며, 공식 배포판의 다계정·정리 작업·MCP는 유료다. [공식 저장소](https://github.com/wslyvh/paperweight), [계정 발견](https://www.paperweight.email/account-discovery), [공식 요금제](https://www.paperweight.email/pricing) |
| **10. Onyx Community Edition** · MIT. 여러 업무 도구의 문서를 하이브리드 검색과 질의응답으로 연결하는 자체 호스팅 RAG 플랫폼. | 키워드와 벡터 검색을 결합하고, 메일 스레드와 첨부 텍스트를 원천 기반 답변에 쓸 수 있다. | Outlook 커넥터는 Microsoft Graph로 Exchange Online 메일을 색인하며 파일 첨부 텍스트와 일정은 선택 항목이다. Gmail도 스레드 단위로 수집한다. | **장점** Outlook·Gmail 메일을 다른 업무 문서와 함께 검색하고 로컬 모델을 연결할 수 있다. **제약** 색인 워커와 Microsoft 365 앱 등록이 필요하다. Graph 수집은 Exchange Online 대상이며, Outlook 권한을 그대로 동기화하는 자체 호스팅 기능은 Enterprise에 포함된다. [MIT 배포 저장소](https://github.com/onyx-dot-app/onyx-foss), [Outlook 커넥터 문서](https://docs.onyx.app/admins/connectors/official/microsoft-365/outlook), [Outlook 커넥터 소스](https://raw.githubusercontent.com/onyx-dot-app/onyx-foss/main/backend/onyx/connectors/outlook/connector.py), [Gmail 커넥터 문서](https://docs.onyx.app/admins/connectors/official/gmail/overview) |

Inbox Zero의 현재 라이선스에는 상업적 수익화와 일정 규모 이상의 기업 사용에 별도 조건이 있다. 위 10개는 추가 사용 제한이 없는 오픈소스 라이선스가 적용되는 코드 범위를 기준으로 골랐다. [Inbox Zero 라이선스 원문](https://github.com/elie222/inbox-zero/blob/main/LICENSE)

## AI 검색 비교

**EmailOps는 로컬 메일 앱에서 검색과 채팅을 연결하는 방식, MailFathom은 메일 본문·첨부 조각과 출처 처리, Onyx CE는 여러 업무 시스템을 아우르는 하이브리드 검색이 가깝다.** Semantic Mail은 벡터 검색과 답변만으로 구성한 소규모 비교 사례다. 검색 결과에 원문 링크를 제공하는 기능과 답변의 주장마다 근거 문장을 확인하는 기능은 따로 비교했다.

| 프로젝트 | 검색과 질의 처리 | 색인 범위와 근거 | MailManager와 비교할 때의 장점과 제약 |
|---|---|---|---|
| **MailManager** | Kiwi 한국어 형태소 기반 FTS5와 KURE-v3 벡터 순위를 메일 단위 가중 RRF로 결합한다. LLM은 한·영 변형과 기간·인물 필터를 만들고 사용자가 필터를 편집할 수 있다. 상위 후보는 같은 스레드와 발신자 문맥으로 넓히며 리랭커는 선택 사항이다. | Outlook COM·PST, 본문·인용·첨부 텍스트·이미지 해석을 색인한다. 질문 탭은 등록한 인용이 원천 글에 존재하는지 검사하고, 사실 단위에 근거를 붙여 원문 위치를 열 수 있게 한다. | 한국어로 검색하는 Outlook 자료에서 수집·맥락 복원·근거 확인을 한 흐름으로 제공한다. 여러 스레드를 종합하거나 빠짐없이 나열하는 품질은 질문 유형별로 따로 확인해야 한다. [검색 설계](../design-docs/search-design.md), [질문 탭 설계](../design-docs/agent-qa-design.md) |
| **EmailOps** | FTS5와 sqlite-vec의 순위를 RRF로 결합한다. 채팅에서는 모델·설정에 따라 질의 재작성과 리랭킹을 적용할 수 있고, 에이전트 검색 `Smart` 모드도 제공한다. | 인용한 메일을 목록에서 열 수 있다. 사용자가 선택한 PDF·DOCX는 내용을 질문할 수 있다. 전체 첨부 내용이 같은 검색 색인에 들어가는지는 확인되지 않았다. | 메일 앱 안에서 검색·채팅과 검색 단계를 보여 주고, Research 모드는 일치 후보를 일괄 검토한다. 임베딩과 분류는 기본 설정에서 1,000통을 초과하는 계정의 최근 365일을 처리하며, Outlook은 Graph로 연결한다. [검색 코드](https://github.com/emailops/emailops/blob/main/src-tauri/src/services/retrieval/MODULE.md), [채팅 검색 코드](https://github.com/emailops/emailops/blob/main/src-tauri/src/services/chat/retrieval.rs), [AI 기능](https://getemailops.com/en/docs/ai-features/) |
| **MailFathom** | PostgreSQL 전문 검색과 pgvector의 조각 유사도를 메일 단위 RRF로 합친다. 별도 자연어 해석 경로는 편집 가능한 검색 조건을 제안한다. `ask_mail`은 필요할 때 여러 차례 검색하고 옵션으로 LLM 관련도 기준에 못 미치는 조각을 걸러낼 수 있다. | 옵션을 켜면 첨부 문서 텍스트도 키워드·벡터로 찾고 파일명·페이지와 함께 발췌한다. 모델이 이미지 내용을 묘사한 텍스트는 벡터 검색에 사용한다. `ask_mail`의 반환 출처 목록은 메일 단위다. | 순위 검색은 재작성·리랭킹 없이 실행되며 응답에 키워드·하이브리드 모드와 첨부가 맞은 위치를 보여 준다. IMAP과 PostgreSQL 운영이 필요하며, 첨부 텍스트 추출은 기본 꺼짐이다. [v0.8.0 검색 설계](https://github.com/fathomise/MailFathom/blob/v0.8.0/docs/features/email-search.md), [v0.8.0 질문 답변](https://github.com/fathomise/MailFathom/blob/v0.8.0/docs/features/mail-answering.md) |
| **Semantic Mail** | Gmail 메일을 ChromaDB에 저장하고 질문 임베딩과의 코사인 유사도로 찾는다. Gmail 검색 조건은 `sync` 때 가져올 범위를 정하는 데 쓴다. | 첨부를 색인하지 않는다. `ask`가 상위 메일을 모델에 건네며, 사용자가 요청하면 검색에 사용한 메일 목록을 별도로 표시한다. | 벡터 단독 검색을 가볍게 시험하기 좋다. 제목·식별자가 정확히 일치하는 후보를 올리는 별도 키워드 순위가 없고, 답변 문장마다 근거를 확인하는 흐름은 공식 코드에서 확인되지 않는다. [검색 명령](https://github.com/yahorbarkouski/semantic-mail#search-emails), [CLI 소스](https://github.com/yahorbarkouski/semantic-mail/blob/main/src/cli.py) |
| **Onyx CE** | OpenSearch에서 키워드와 벡터 점수를 결합한다. 검색 모드는 질의를 확장하고 날짜·원천을 거를 수 있다. 선택 설정으로 임베딩 전에 문서 요약과 조각별 맥락을 덧붙인다. | Gmail과 Microsoft 365 Outlook을 스레드 단위 문서로 색인한다. Outlook 첨부 파일 텍스트는 옵션이다. 채팅은 인용한 문서를 출처 패널에 표시한다. | 메일과 업무 문서를 함께 찾고 문서 문맥을 색인에 넣는 구성을 제공한다. 표준 서버 배포와 계정 연결이 필요하며, Outlook Graph 커넥터와 로컬 PST 직접 수집은 입력 범위가 다르다. [검색·RAG](https://docs.onyx.app/overview/core_features/internal_search), [색인 설정](https://docs.onyx.app/admins/advanced_configs/search_configs), [Outlook 커넥터](https://docs.onyx.app/admins/connectors/official/microsoft-365/outlook), [Gmail 커넥터](https://docs.onyx.app/admins/connectors/official/gmail/overview) |

### 나머지 6개에서 비교할 검색 기능

| 프로젝트 | 검색 관점의 장점과 제약 |
|---|---|
| **MailCraft** | PST 가져오기 뒤 발신자·기간·첨부 유무 등 조건으로 검색하고, 외부 AI 에이전트도 MCP에서 같은 메일 목록을 조회할 수 있다. 내장 임베딩 순위와 출처 검증은 공개 기능에서 확인되지 않는다. [MCP 명령](https://github.com/UCSLabs/mailcraft/blob/main/docs/mcp.md) |
| **Thunderbird** | 전역 색인 Gloda의 단어·구문 검색과 보낸 사람·계정 등 필터는 기본 클라이언트 검색의 비교 사례다. 전역 검색의 공식 문서는 임베딩과 검색 기반 답변을 다루지 않는다. [전역 검색](https://support.mozilla.org/en-US/kb/global-search) |
| **DocFetcher** | PST와 일반 업무 자료를 같은 색인에서 찾아 첨부 텍스트가 실제로 검색되는지 비교할 수 있다. 오픈소스판은 HTML·RTF 전용 본문과 압축 첨부 속 파일을 색인하지 못한다. [Outlook 지원 범위](https://docfetcherpro.com/outlook-support/) |
| **Recoll** | PST·OST와 중첩 첨부를 전문 검색하고 구문·근접 조건을 적용한다. 추출 형식의 폭과 키워드 검색이 강점이며, 임베딩을 이용한 의미 검색은 공식 기능에서 확인되지 않는다. [지원 형식과 검색 기능](https://recoll.org/pages/features.html) |
| **Piler 오픈소스판** | 조직 메일을 대상으로 전문 검색과 필터를 지원한다. 의미 검색은 공식 에디션 표에서 Enterprise에 해당한다. [에디션 비교](https://www.mailpiler.org/compare/) |
| **Paperweight** | 가입 서비스·개인정보 등 미리 정의한 범주의 근거 메일을 찾는다. 공식 배포판의 유료 MCP는 메일함·회사·개인정보·활동·요청 사례를 다루는 도구를 제공한다. 범용 메일 임베딩 검색은 공식 기능에서 확인되지 않는다. [계정 발견](https://www.paperweight.email/account-discovery), [공식 요금제](https://www.paperweight.email/pricing), [MCP 구현](https://github.com/wslyvh/paperweight/blob/main/src/mcp/server.ts) |

### Outlook AI 검색의 추가 사례

- **outlook-rag**는 MIT 프로젝트로, Windows Outlook Classic에 연결된 PST까지 읽고 일본어 BM25와 벡터 검색을 결합한다. 스레드 모드는 메일 검색과 스레드 발췌 순위를 RRF로 합쳐 주변 원문을 반환한다. 식별자 완전 일치와 날짜·인물 필터도 제공한다. 문서 첨부 텍스트는 선택 기능이며, PST를 읽으려면 Outlook에 연결돼 있어야 한다. MCP 도구는 원문 발췌와 색인 범위를 전달하고 답변 생성은 연결한 AI가 담당한다. 검색 결과가 0건일 때도 검색한 범위를 확인할 수 있다. [공식 저장소](https://github.com/camucamulemon7/outlook-rag), [MIT 라이선스](https://github.com/camucamulemon7/outlook-rag/blob/main/LICENSE)

같은 자료로 비교한다면 한국어 고유명사·정확한 문서번호·표현이 바뀐 질의·첨부에만 있는 답을 섞고, **상위 결과에 정답 메일 또는 조각이 들어오는 비율**과 **생성 답변이 인용한 근거가 해당 주장을 뒷받침하는 비율**을 별도로 본다. 기간·사람 조건이 맞는지와 여러 근거를 모두 찾았는지도 구분한다. 이 문서의 평가는 공식 문서·코드에서 확인한 설계와 기능을 기준으로 하며, 동일 코퍼스 실측 순위는 없다.

MailManager 내부의 합성 샘플 96문항에서는 Recall@10이 키워드 93.8%, 벡터 97.9%, 가중 RRF 97.9%였다. 가중 RRF의 MRR은 0.805로 벡터 단독의 0.792보다 높았다. 같은 샘플에서 질의 변환을 켜면 기간·인물과 한·영 변형을 쓸 수 있었지만 Recall@10은 93.8%였다. 이 수치는 샘플에서 설정을 비교한 결과다. [한국어 검색 평가](korean-retrieval-reference.md#검색-품질-조정-p1)

### 벡터 없이 메일을 찾는 방법과 `grep`

MailManager 질문 에이전트의 `sh` 안에서 `grep`은 읽기 가능한 가상 문서의 정규화된 본문·인용, 추출된 첨부 글과 이미지 해석을 직접 읽어 줄 단위로 검사한다. 임베딩과 전문 색인에 의존하지 않고 고정 문자열, 정규식, 앞뒤 문맥, 경로·줄 번호를 다룬다. 메인 에이전트는 도구가 반환한 원문 조각을 바로 답변 근거로 등록한다. 넓은 검색은 시간 한도에 걸려 일부만 훑을 수 있으므로 결과의 탐색 범위를 함께 확인한다. [질문 탭 설계](../design-docs/agent-qa-design.md), [가상 셸 구현](../../src/mailmgr/features/qa/domain/vshell.py), [가상 문서 구현](../../src/mailmgr/features/qa/shell_tree.py)

| 프로젝트 | 확인된 검색 경로 |
|---|---|
| **EmailOps** | 채팅의 `search_emails`가 제목·본문의 키워드 검색과 조건 필터를 제공하며, `with_bodies`로 결과의 본문을 같이 읽을 수 있다. 키워드 경로는 FTS5를 사용한다. [채팅 도구](https://github.com/emailops/emailops/blob/main/src-tauri/src/services/chat/tools/search_emails.rs), [DB 검색 구현](https://github.com/emailops/emailops/blob/main/src-tauri/src/db/emails/search.rs) |
| **MailFathom** | MCP `search_emails`의 전문 검색은 PostgreSQL의 단어·구문 색인을 사용한다. 본문과 첨부에서 맞은 발췌를 반환하며, `get_email_content`에서 본문을 추가로 읽을 수 있다. [v0.8.0 검색 설계](https://raw.githubusercontent.com/fathomise/MailFathom/v0.8.0/docs/features/email-search.md), [MCP 도구](https://raw.githubusercontent.com/fathomise/MailFathom/v0.8.0/docs/features/mcp-tools.md) |
| **outlook-rag** | 벡터 없이 BM25, 구조화 조건, 완전 일치 식별자로 검색할 수 있다. `identifier`는 `HT-5639` 같은 식별자 하나를 받는다. 현재 색인은 식별자 표를 조회하고, 구형 색인에서는 저장 조각에서 식별자를 다시 추출해 비교한다. [검색 모드](https://github.com/camucamulemon7/outlook-rag), [구현](https://github.com/camucamulemon7/outlook-rag/blob/main/src/outlook_rag/search.py) |
| **Onyx CE** | MCP의 `skip_query_expansion`은 질의 확장을 건너뛰며, `retrieval_only`는 LLM 단계를 생략하고 저장된 문서 조각을 반환한다. 이 조회 경로도 키워드와 벡터를 결합한 색인을 사용한다. [MCP 검색](https://github.com/onyx-dot-app/onyx-foss/blob/main/backend/onyx/mcp_server/tools/search.py), [검색 API](https://github.com/onyx-dot-app/onyx-foss/blob/main/backend/onyx/server/features/search/api.py) |
| **MailCraft** | MCP로 제목·본문의 단어 또는 구문과 첨부 파일 이름을 검색할 수 있다. 단어 색인에서 확인할 수 없는 조건은 저장 메일의 텍스트에서 단어 시작과 구문을 대조한다. [검색 구현](https://github.com/UCSLabs/mailcraft/blob/main/crates/model/src/search.rs), [MCP 명령](https://github.com/UCSLabs/mailcraft/blob/main/docs/mcp.md) |
| **Recoll** | 용어 탐색기의 정규식은 색인 용어 목록에 적용된다. 매치되는 단어를 찾는 데 쓰며 메일 본문·첨부의 행 전체를 직접 훑는 방식과 검색 범위가 다르다. [Recoll 사용자 설명서](https://recoll.org/usermanual/usermanual.html) |
| **Thunderbird + FiltaQuilla** | FiltaQuilla 확장은 고급 검색과 필터에 본문·제목·헤더 정규식 조건을 추가한다. 본문 MIME 텍스트를 검사해 맞는 메일을 찾으며, 사용자가 검색 조건을 지정한다. [확장의 검색 조건](https://quickfilters.quickfolders.org/filtaquilla.html#details-searchterms) |
| **Semantic Mail · DocFetcher · Piler 오픈소스판 · Paperweight** | Semantic Mail의 질의 검색은 벡터로 동작한다. DocFetcher와 Piler 오픈소스판은 전문 색인을 쓰며, Paperweight는 개인정보 분석 결과에 연결된 근거 메일을 제공한다. 이 기능들의 공개 검색 경로에서 범용 본문 정규식 도구는 확인되지 않았다. [Semantic Mail 검색](https://github.com/yahorbarkouski/semantic-mail/blob/main/src/search/searcher.py), [DocFetcher](https://sourceforge.net/projects/docfetcher/), [Piler](https://www.mailpiler.org/compare/), [Paperweight](https://www.paperweight.email/account-discovery) |

별도 CLI인 **fem**은 Maildir에 저장된 메일의 원본 메시지, 헤더 또는 디코딩된 본문에 정규식을 직접 적용하고 날짜·폴더로 범위를 좁힌다. **grepmail**은 mbox 계열 메일함에서 정규식에 맞는 메일을 반환한다. 두 도구는 정규식 검색 자체를 비교할 사례다. MailManager에서 추가로 결합한 부분은 AI가 검색 범위를 고르고, 앞뒤 문맥을 이어 읽은 뒤, 반환된 원문을 답변 근거로 등록하는 흐름이다. [fem](https://github.com/ajdiaz/fem), [grepmail](https://sourceforge.net/projects/grepmail/)

## MailManager의 상대적 강점과 제약

- **과거와 새 Outlook 메일을 함께 검색**할 때 PST 직접 읽기와 COM 증분 수집을 한 앱에서 제공한다. 인용 복원, 첨부 문서 계보, 한국어 검색과 원문 근거 표시까지 연결되는 점이 비교 대상에서 드문 조합이다. [현재 아키텍처](../ARCHITECTURE.md)
- **계정 연결과 일상 메일 처리**에서는 EmailOps와 MailCraft의 입력 채널과 작업 범위가 넓다. MailManager는 Windows와 Outlook 중심이며, 회신 초안을 만든 뒤 Outlook에 저장하는 흐름은 계획 단계에 있다. [현재 아키텍처](../ARCHITECTURE.md), [EmailOps 기능](https://github.com/emailops/emailops#features), [MailCraft 기능](https://github.com/UCSLabs/mailcraft)
- **다른 분석 범위**에서는 Piler의 조직용 보존·감사, Onyx의 여러 업무 시스템 동시 검색, Paperweight의 개인정보 관리처럼 특화된 기능이 있다. 본 프로젝트의 스레드 카드와 근거 표시의 사용 목적은 특정 업무 대화의 경과와 결정 내용을 다시 확인하는 데 있다. [현재 아키텍처](../ARCHITECTURE.md), [Piler 에디션 비교](https://www.mailpiler.org/compare/), [Onyx 오픈소스판](https://github.com/onyx-dot-app/onyx-foss), [Paperweight 계정 발견](https://www.paperweight.email/account-discovery)
