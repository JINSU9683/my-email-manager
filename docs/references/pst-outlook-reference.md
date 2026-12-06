---
type: Reference
title: PST 파싱과 Outlook COM
description: libpff-python, 압축 RTF 처리, MAPI 식별자, Outlook COM 연동의 핵심 사실과 샘플 배포본의 파일·쓰임
last_verified: 2026-12-02
---

# PST 파싱과 Outlook COM

수집 모듈이 쓰는 외부 라이브러리와 데이터 포맷이다. 선택 이유는 [ADR-0004](../design-docs/adr/0004-outlook-access-and-ingestion.md)와 [기술 스택](../design-docs/tech-stack-design.md)에 있다. 버전·날짜는 2026-11-08 조사 기준이다.

## 라이브러리

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| libpff-python (pypff) | PST/OST 파싱(1차 파서) | LGPL | [PyPI](https://pypi.org/project/libpff-python/), [GitHub](https://github.com/libyal/libpff) |
| compressed_rtf | PR_RTF_COMPRESSED 압축 해제 | MIT | [PyPI](https://pypi.org/project/compressed-rtf/), [GitHub](https://github.com/delimitry/compressed_rtf) |
| RTFDE | RTF 안에 캡슐화된 HTML·텍스트 추출 | LGPL | [GitHub](https://github.com/seamustuohy/RTFDE) |
| striprtf | 캡슐화되지 않은 순수 RTF를 텍스트로 변환 | BSD-3-Clause | [PyPI](https://pypi.org/project/striprtf/) |
| pywin32 | Outlook COM 자동화 | PSF | [GitHub](https://github.com/mhammond/pywin32) |
| olefile | COM으로 저장한 `.msg`(복합 문서)의 속성 스트림 읽기 | BSD-2-Clause | [PyPI](https://pypi.org/project/olefile/) |
| extract-msg | 본문 처리 로직 참고용(GPL이라 직접 의존하지 않음) | GPL | [PyPI](https://pypi.org/project/extract-msg/) |

## 핵심 사실

- **pypff**: Windows 휠이 제공되어 빌드 없이 설치된다(Python 3.12, 버전 20260926 확인). 레코드셋으로 모든 MAPI 속성에 접근할 수 있다. 첨부 안의 메일(임베디드 msg)을 꺼내는 헬퍼는 없어 직접 탐색해야 한다.
  - 경로는 절대 경로로 넘긴다. 내부에서 `\\?\` 접두 경로를 쓰므로 `/`가 섞인 상대 경로는 열지 못한다.
  - `message.rtf_body`는 이미 압축을 푼 RTF를 돌려준다. 레코드셋의 PR_RTF_COMPRESSED(0x1009) 원값은 compressed_rtf로 풀어야 한다.
  - 메일 항목의 식별자(`identifier`)가 NID다. 스토어 RecordKey는 `file.message_store`의 레코드셋(0x0FF9)에 있고, 메일 항목 자체에는 없다.
- **식별자**([MS-PST ENTRYID](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-pst/9378e8b9-7b6a-45bf-a51a-f21daf24d9ce)): PST의 EntryID는 플래그 4바이트 + 스토어 RecordKey 16바이트 + NID 4바이트다. 파서가 얻은 NID로 EntryID를 다시 만들어 COM `GetItemFromID`로 원본을 찾을 수 있다.
- **사본 판별**: [PidTagSearchKey](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/pidtagsearchkey-canonical-property)는 복사해도 바뀌지 않으므로 폴더·PST 간 사본을 묶는 키로 쓴다. Internet-Message-ID는 있을 때 보조 키로 쓴다.
- **변경 감지**: [PidTagLastModificationTime](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/pidtaglastmodificationtime-canonical-property)은 항목을 저장할 때 갱신된다. 다만 PoC-2에서 폴더 이동과 읽음 표시 변경은 이 시각을 바꾸지 않았다. 따라서 수정 시각만으로 증분을 잡으면 이동·삭제·읽음 변경을 놓친다. 폴더별 EntryID 목록을 이전 목록과 비교해 이동·삭제를 감지하고, 메일 식별은 NID가 아니라 SearchKey로 한다.
- **스레드**: [Conversation Index](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/tracking-conversations)를 1차 키, 메일 헤더(In-Reply-To, References)를 2차 키로 쓴다.
- **본문 처리 순서**: HTML 본문 → 압축 RTF를 풀어 RTFDE로 캡슐화된 HTML·텍스트 추출 → 순수 RTF면 striprtf(`encoding="cp949"`)로 텍스트 변환 → 텍스트 본문. PST에는 텍스트 본문(PR_BODY)이 아예 없을 수 있으므로, 텍스트 본문을 마지막 대체 경로로 믿지 말고 순수 RTF 변환을 반드시 구현한다.
- **순수 RTF의 본문 이미지**: 캡슐화되지 않은 RTF는 본문 이미지를 첨부가 아니라 RTF 안의 `\pict`로 담을 수 있다. 이미지 추출은 첨부 목록만 보면 놓친다.
- **문자셋**: `ks_c_5601-1987`은 cp949로 디코딩한다. Python 기본 매핑인 euc_kr로는 일부 한글이 깨진다.
- **PST 잠금**: Outlook이 연결한 PST는 바이트 범위 잠금 때문에 복사·읽기가 `0x80070021`로 실패한다. 직접 읽기는 Outlook이 연결하지 않았거나 꺼져 있을 때만 한다.
- **COM**:
  - `CreateObject`로 기동하면 창 없는 모드(`-Embedding`)로 Outlook이 뜬다. 기동 직후 `RPC_E_SERVERCALL_RETRYLATER`가 날 수 있어 재시도가 필요하다. pywin32 동적 디스패치에서는 기동 직후 `GetNamespace`가 `AttributeError`로 실패하기도 하므로 이것도 재시도 대상에 넣는다(PoC-3).
  - `GetTable` 필터의 날짜: DASL(`@SQL=`) 비교는 **UTC** 기준이다. 현지 시각을 넣으면 한국에서는 9시간 어긋나 결과가 비었다. JET(`[LastModificationTime] > '...'`)은 현지 시각이지만 분 단위다. 증분 조회는 DASL에 UTC 초 단위 시각을 쓴다.
  - 외부 프로세스 호출은 Outlook 메인 스레드에서 처리되므로 대량 순회는 UI를 느리게 한다. 목록 조회는 `Folder.GetTable`이 `Items`보다 빠르다([문서](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/search-and-filter/enumerating-searching-and-filtering-items-in-a-folder)).
  - [Object Model Guard](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/security/security-behavior-of-the-outlook-object-model)는 Body, HTMLBody, Recipients 등의 읽기를 보호한다. 백신 상태가 정상이고 정책이 기본값이면 경고가 없지만, 그룹 정책이 "항상 경고"면 팝업이 뜬다([보호 대상 목록](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/security/protected-properties-and-methods)).
  - 초안 저장: 원본에 `ReplyAll()` → 본문 삽입 → `Save()`. `Reply`와 `Save`는 보호 대상이 아니다.
- **New Outlook**: COM을 지원하지 않는다. 이 앱은 기존(Classic) Outlook을 전제로 한다.

## 회사 메일 환경 (2026-11-09 사용자 확인)

회사 메일 서버는 `outlook.office365.com`, 곧 **Exchange Online(Microsoft 365)** 이다. 문서에 "사내 Exchange 서버(추정)"로 적었던 가정을 이것으로 바꾼다.

- **수집 경로는 그대로다.** Graph API는 앱 등록이 불가능해 쓸 수 없고, EWS는 Microsoft가 Exchange Online에서 2026년 10월부터 차단한다고 발표했다([공지](https://techcommunity.microsoft.com/blog/exchange/retirement-of-exchange-web-services-in-exchange-online/3924440)). 기존 Outlook의 COM 증분 읽기(주 경로)와 사용자 규칙이 복사해 두는 PST 직접 읽기(보조 경로)를 유지한다([ADR-0004](../design-docs/adr/0004-outlook-access-and-ingestion.md)).
- **메일함은 OST에 캐시된다.** Exchange Online을 쓰는 기존 Outlook은 보통 캐시 모드로 메일함을 로컬 OST에 둔다. OST는 Outlook이 잠그고, 이 앱은 OST를 읽거나 복사하지 않는다(VSS 금지, [ADR-0003](../design-docs/adr/0003-outlook-non-interference.md)). 과거 메일은 PST에서, 이후 메일은 COM으로 받는다.
- **회사 PC에서 확인할 것**
  - 확인됨: **기존(Classic) Outlook**을 쓴다. COM 주 경로가 유효하다. 새 Outlook은 COM을 지원하지 않으므로, 회사가 새 Outlook으로 옮기면 PST 경로만 남는다. 그때 수집 설계를 다시 본다.
  - 확인됨: 캐시 모드의 **오프라인 유지 기간은 3개월**이다. COM은 캐시된 최근 3개월만 본다(그보다 오래된 메일은 Outlook 폴더 아래 "서버에 항목이 더 있음"으로만 보인다). 3개월보다 오래된 메일은 초기 구축 때 사용자 규칙이 복사해 둔 PST로 채운다. 3개월이 지나 캐시에서 빠진 메일은 이미 저장소에 있으므로 COM에서 사라져도 지우지 않는다(아래 확인 필요).
  - 확인됨: **폴더를 옮기면 EntryID가 바뀐다.** 앱은 같은 원천 안에서 처음 보는 EntryID라도 SearchKey가 같으면 이동으로 보고 기존 사본의 폴더·사본 키만 고친다([변화 판단](../design-docs/ingestion-design.md#변화-판단)). 이동은 수정 시각을 바꾸지 않으므로 02:00 전체 목록 비교에서 반영된다(최대 하루 늦음). 같은 스토어 안에서 옮겨도 **SearchKey는 그대로**인 것을 확인했다(회사 PC 수동 확인).
  - 캐시 기간(3개월) 밖으로 밀려난 메일을 02:00 전체 목록 비교가 "메일함에서 사라짐"으로 표시하는지. 사라짐 표시는 기록일 뿐 메일을 지우지 않는다. 앱은 받은 시각이 폴더의 가장 오래된 메일보다 오래된 사본을 `outside_offline_window`로 구분한다([데이터 모델](../design-docs/data-model-design.md#원본층-소유-ingestion)). 회사 PC에서는 이 구분이 맞게 되는지만 본다.
  - 확인됨: 회사 PC에서 **COM 읽기를 쓸 수 있다**(보안 경고로 막히지 않음).
  - 확인됨: **COM으로 임시 보관함에 메일을 만들 수 있다.** 사용자가 승인한 회신 초안을 임시 보관함에 넣는 경로(P3, [ADR-0003](../design-docs/adr/0003-outlook-non-interference.md))가 유효하다.
- 회사 메일이 Microsoft 클라우드에 있다는 사실이 데이터 등급 정책을 바꾸지는 않는다. 앱은 회사 메일을 로컬 모델과 허용된 사내 endpoint에만 보낸다([SECURITY](../SECURITY.md)).

## PoC로 확인할 사항

- 회사 Exchange 메일함에서 폴더 이동 시 수정 시각이 그대로인지(EntryID가 바뀌는 것은 확인됨)
- 사내 메일에 Internet-Message-ID가 항상 있는지(샘플 PST에서는 보낸 편지함까지 모두 있었다. 회사 Exchange 메일로 다시 확인한다)
- pypff로 임베디드 msg를 꺼낼 수 있는지(API에 `attachment.sub_items`가 있으나 샘플 PST에 첨부 메일이 없어 미검증)
- 회사 메일의 문자셋(`ks_c_5601-1987`)이 PST에 어떻게 남는지(샘플은 모두 코드 페이지 65001). 옛 형식(ANSI) PST와 코드 페이지가 어긋난 메일의 모양은 [ANSI PST 실험](#ansi-pst와-코드-페이지-실험-2026-12-02)에서 확인했다. 회사 PST에 코드 페이지 1200 메일이 있는지는 아직 모른다

## PoC-1 결과 (2026-11-08, 샘플 PST)

스크립트는 `poc/poc1_pypff.py`다. 대상은 당시 샘플 `pst_sample/test_mailbox.pst`(지금은 `pst_sample/legacy/test_mailbox_legacy.pst`)로, 받은 편지함 163통과 보낸 편지함 93통이 있고 모두 `IPM.Note`다.

| 확인 항목 | 결과 |
|---|---|
| 읽기 오류 | 256통 모두 오류 없이 읽음 |
| SearchKey | 256통 모두 있음(16바이트). 사본이 없어 중복 키는 0 |
| Internet-Message-ID | 256통 모두 있음. 받은 편지함은 전송 헤더의 Message-ID와 모두 일치. 보낸 편지함은 전송 헤더가 없지만 속성으로 있음 |
| In-Reply-To·References | 192통에 있음. 나머지 64통은 스레드 첫 메일 |
| Conversation Index | 256통 모두 있음. 첫 22바이트 기준 스레드 64개. 길이는 22 + 5의 배수 |
| 스레드 일관성 | In-Reply-To로 부모를 찾은 192통이 모두 부모의 Conversation Index를 앞부분으로 가짐. 그중 2통은 제목(Conversation Topic)이 달라 제목만으로 묶으면 놓친다 |
| 마지막 수정 시각 | 256통 모두 있음 |
| 본문 | HTML 속성 14통, RTF만 있는 메일 242통(HTML 캡슐화 193, 순수 RTF 49), 텍스트 본문(PR_BODY) 0통 |
| RTF 변환 | 캡슐화 193통은 RTFDE로 모두 UTF-8 HTML 추출. 순수 RTF 49통(`\ansicpg949`)은 striprtf + cp949로 모두 한글 텍스트 추출, 깨진 글자 없음 |
| 인용 머리글 | HTML 속성 본문 14통 중 4통에 "보낸 사람:". 캡슐화 HTML 136통에 "보낸 사람:", 147통에 Outlook 인용 구분선(`border-top:solid #E1E1E1`). 순수 RTF 49통 중 40통에 "보낸 사람:" |
| 첨부 | 813개, 모두 일반 첨부(방식 1), 읽기 오류 0. 725개가 Content-ID를 가진 본문 이미지(PNG 561, JPEG 174). 같은 해시가 반복되는 첨부 49종. PoC-6에서 보니 반복 이미지 대부분은 회신이 다시 담은 내용 이미지였고, 장식 이미지는 작은 서명 로고뿐이었다 |
| 순수 RTF의 이미지 | 49통 모두 `\pict` 포함, 그중 34통은 첨부가 없어 이미지가 RTF 안에만 있음 |
| 임베디드 msg | 샘플에 없음(미검증) |
| 스토어 RecordKey | 메시지 스토어에서 16바이트로 읽힘. EntryID 재구성은 PoC-2에서 확인 |

## PoC-2 결과 (2026-11-08, 샘플 PST 복사본)

스크립트는 `poc/poc2_identity.py`다. 샘플 PST를 임시 폴더에 복사하고, 복사본을 이 PC의 Outlook(Classic, 16.0)에 COM으로 잠시 연결해 조작했다. 그 뒤 연결을 해제하고 pypff로 다시 읽어 조작 전과 비교했다. 메일은 SearchKey로 맞춰 비교했다.

| 조작 | NID | 마지막 수정 시각 | 그 밖의 변화 |
|---|---|---|---|
| 같은 PST 안 다른 폴더로 이동(`Move`) | **바뀜**(새 항목이 됨) | 그대로 | 생성·수신·제출 시각, 플래그, SearchKey 모두 그대로 |
| 읽음 표시 변경(저장 안 함) | 그대로 | **그대로** | 메시지 플래그(PR_MESSAGE_FLAGS)의 읽음 비트만 바뀜 |
| 읽음 표시 변경 후 `Save` | 그대로 | **그대로** | 읽음 비트만 바뀜 |
| 후속 조치 플래그 설정 후 `Save` | 그대로 | 바뀜 | |
| 조작하지 않은 메일 252통 | 그대로 | 그대로 | |

- **EntryID 재구성**: 플래그 0 + 스토어 RecordKey + NID(리틀 엔디언)로 만든 EntryID가 COM의 EntryID와 5통 모두 같았고, `GetItemFromID`로 같은 메일(제목 일치)을 찾았다. 이동한 메일의 새 EntryID도 새 NID로 만든 값과 같았다.
- **운영 동작**(PoC-3에서 더 자세히 측정): `CreateObject`로 기동한 Outlook은 창 없이 떴고, 보안 경고 없이 `AddStore`·`Move`·`Save`·`RemoveStore`가 동작했다. 열린 창이 없을 때 `Quit`로 종료했다. 연결 해제 뒤 PST 잠금이 풀리기까지 약 7초가 걸렸다.

## PoC-3 결과 (2026-11-08, 샘플 PST 복사본)

스크립트는 `poc/poc3_com.py`다. 이 PC는 Windows Defender가 켜져 있고 최신이며, Outlook 보안 그룹 정책은 없다. 샘플 PST 복사본만 Outlook에 연결해 측정했고 개인 메일함은 조회하지 않았다.

| 확인 항목 | 결과 |
|---|---|
| 창 없는 기동 | Outlook이 꺼진 상태에서 약 1.9초 만에 MAPI 사용 가능. 열린 창(Explorer) 0개 |
| 기동 직후 오류 | 첫 시도에서 `GetNamespace`가 `AttributeError`로 실패한 적이 있어 재시도를 넣었다 |
| 종료 | 시작할 때 꺼져 있었고 창이 없으면 `Quit`. 종료 뒤 프로세스가 남지 않았고, PST 잠금은 약 7초 뒤 풀렸다 |
| `GetTable` 전체 목록 | 256행(EntryID, SearchKey, Message-ID, 수정 시각)에 0.42초, 행당 약 1.7ms. SearchKey·Message-ID 모두 읽힘. 5만 통이면 단순 비례로 약 1~2분으로 추정(미측정) |
| 증분 조회 | 기준 시각 뒤 저장한 1통만 정확히 나옴(DASL+UTC, JET+현지 시각). DASL+현지 시각은 0건 |
| 보호 대상 읽기 | `Body`, `HTMLBody`, `SenderEmailAddress`, `Recipients`, `PropertyAccessor`(전송 헤더) 모두 경고 없이 읽힘 |
| `.msg` 저장(`SaveAs`, Unicode MSG) | 경고 없이 저장. 저장한 파일을 olefile로 열어 SearchKey·Message-ID가 목록 조회 값과 같고, 압축 RTF·Conversation Index·첨부 3개가 들어 있음을 확인 |

- `.msg` 읽기는 GPL인 extract-msg 없이 olefile(BSD)로 속성 스트림(`__substg1.0_XXXXYYYY`)을 직접 읽으면 된다. 압축 RTF 이후 처리는 PST와 같다.
- 보안 경고 여부는 이 PC 기준이다. 회사 PC의 그룹 정책·백신 상태에서는 다시 확인한다.

## 4단계 구현 중 확인한 사실 (2026-11-08)

- pypff에는 NID로 항목을 꺼내는 기능이 없다. (폴더 NID, 순번)으로 찾아간다.
- 샘플 PST의 PR_SUBJECT 일부가 `\x01` + 접두 길이 문자로 시작한다. 그대로 쓰면 제목 비교가 어긋난다.
- 받는 사람은 `message.recipients`의 레코드셋 하나가 한 명이다(PR_RECIPIENT_TYPE, PR_DISPLAY_NAME, PR_SMTP_ADDRESS).
- 첨부 레코드셋에 첨부 바이트(PR_ATTACH_DATA_BIN)가 들어 있다. 속성 묶음에서는 빼고 원본 파일 보관소에 따로 둔다.
- 실제 Outlook 시험(`tests/features/ingestion/test_outlook_live.py`, `MAILMGR_TEST_OUTLOOK=1`): 옛 샘플 PST 사본을 붙인 받은 편지함 163통을 GetTable 전체 목록과 `SaveAs(.msg)`로 오류 없이 받았다. 같은 메일을 PST로 다시 읽으면 메일은 256통 그대로이고 163통이 사본 2개로 합쳐졌다.
- COM `.msg`는 PST와 RTF가 조금 다르다. 1통에서 RTFDE가 cp949 디코딩 오류를 냈고(관대한 디코딩으로 해결), 번호 목록이 `1. 1.`처럼 두 번 나왔다(HTML 정리에서 해결). 고친 뒤 COM 163통 + PST 93통 데이터를 다시 정규화해 오류 0건, 회신 192통 모두 부모를 찾음을 확인했다.
- 첫 시험 때는 같은 PC의 다른 작업이 같은 Outlook 프로필을 쓰고 있었고, 그 시간대에 Outlook 비정상 종료(combase.dll) 기록이 두 번 있었다. Outlook을 혼자 쓰는 상태에서 새 샘플로 다시 시험했다: 받은 편지함 201통을 약 5초에 받았고, `.msg` 본문으로 정규화한 결과도 ground truth와 맞았다. 시험이 띄운 Outlook은 끝난 뒤 종료됐고 비정상 종료 기록은 없었다.

## 샘플 배포본 2026-11-08_v1.0.0

`pst_sample/2026-11-08_v1.0.0/`(Git 추적 제외)에 PST, 메일별 ground truth, QA 96개, 원본 EML·RTF·첨부가 있다. 첨부·OKF 등 고정 샘플 시험은 이 v1.0.0 배포본을 쓴다(`tests/features/ingestion/conftest.py`). 가져오기 정답 대조 시험은 2026-12-06부터 v1.3 이상 배포본의 `ingest_gold_v3.json`을 쓰며, 기본 배포본은 v1.3.3이다(`tests/features/ingestion/sample_gold.py`). 판이 바뀌면 새 날짜·버전 폴더가 생긴다. 다음 판(v1.1.0)에 더할 메일과 정답은 [샘플 배포본 v1.1.0 추가 명세](../exec-plans/2026-11-18-sample-v1-1.md)에 있다.

| 항목 | 내용 |
|---|---|
| 메일 | 296통(받은 편지함 201, 보낸 편지함 95), 정답 스레드 93개 |
| 저장된 본문 | 캡슐화 HTML RTF 216, 순수 RTF 50, HTML 20, 텍스트만 10 |
| 첨부 | docx·xlsx·pdf·html·이미지와, 파일로 붙은 `.msg` 2·`.eml` 2(첨부 방식 1) |
| Conversation Index | 다른 대화로 보이는 첫 메일들이 머리 GUID를 같이 쓴다(C05 3통, S12 2통, 시각만 다름). 정답은 한 스레드다. 옛 샘플에도 같은 경우가 2쌍 있어 대화 키를 GUID로 바꿨다 |
| 순수 RTF | 링크가 `HYPERLINK` 필드다. striprtf는 필드 명령의 URL을 본문에 남기므로 필드 명령을 빼고 읽는다. 목록 표시는 `•<탭>`, `1.<탭>`이다 |
| 원본 없는 전달 | 6통이 메일함에 없는 메일을 전달한다. 복원된 메일이 생긴다 |

## 샘플 배포본 2026-11-18_v1.1.0

`pst_sample/2026-11-18_v1.1.0/`(Git 추적 제외, 배포 후보, 2026-11-19 받음)은 v1.0.0 296통을 바이트 단위로 그대로 담고 [추가 명세](../exec-plans/2026-11-18-sample-v1-1.md)의 묶음 A~H를 더한 확장판이다. P3 동안 기준선 비교는 v1.0.0으로 하고 이 판은 확인 세트로 쓴다(명세의 "측정에서 쓰는 방법").

| 항목 | 내용 |
|---|---|
| 메일 | 585통(받은 편지함 395, 보낸 편지함 190), 정답 스레드 206개. 저장된 본문은 RTF 548, HTML 25, 텍스트만 12 |
| 문항 | 250개 = 기존 116(원본 파일 그대로, 실행용 세트에서 86개 표현 보정) + 새 134(요약·정리 20, 근거 부족 `unresolved` 10). 나눔은 `qa_split_v1.json`, 실행용은 `qa_{dev,test,holdout}_v1.json`(개발 44·검증 155·숨김 31)과 `qa_summary_{dev,test,holdout}_v1.json`(4·13·3) |
| 카드 정답 | `thread_cards_gold_v2.json`: 카드 80개, 진행 상태 206개(미결 45). 항목 근거 위치가 이미지인 결정 2개 |
| 적재(2026-11-19) | 작업 실패 0, 복원된 메일 16, 저장소 스레드 218. 부모·인용 유무·첨부가 정답과 모두 맞는다. 인용 안 답(B2) 5통은 인용 사이 새 문장을 새 본문으로 잡는다. 머리글이 일부 빠진 원본 없는 전달 2통은 복원 메일을 만들지 못해 인용 블록이 메일과 이어지지 않는다 |

## 샘플 배포본 2026-11-25_v1.2.0

`pst_sample/2026-11-25_v1.2.0/`(Git 추적 제외, 배포 후보, 2026-11-26 받음)은 v1.1.0 585통에 [v1.2 추가 명세](../exec-plans/2026-11-24-sample-v1-2.md)의 묶음 I~Z(새 메일 550통)를 더한 확장판이다. 기존 585통은 두 PST를 합쳐 v1.1과 같고, 받는 사람→참조로 옮긴 116통만 받는 사람·참조 칸이 다르다(뒤 메일의 인용 머리는 옛 받는 사람 그대로). 생성 쪽 검수 27항목 통과, 독립 판독 51묶음 실패 0, 클래식 Outlook 표본 176/176통(`verification_report_2026-11-25_v1.2.0.md`).

| 항목 | 내용 |
|---|---|
| 기준 시각 | `reference_now` 2026-09-04(금) 09:00 KST. 질문의 "오늘·이번 주·최근"은 이 시각 기준이다. 메일 기간은 2025-03 ~ 2026-09-03 |
| 메일 | 1,135통, 정답 스레드 580개, 문서(첨부 파일) 176개, 인물 103명. 폴더: 받은 편지함 746, 그 아래 `뉴스 스크랩` 14·`사내 공지` 49·`시스템 알림` 34·`협력사` 29, 보낸 편지함 254, 정크 메일 3, 지운 편지함 6 |
| PST 두 개 | 경계 2026-08-21 09:00. 도착 시각(받은 메일 `PR_MESSAGE_DELIVERY_TIME`, 보낸 메일 `PR_CLIENT_SUBMIT_TIME`, `PR_LAST_MODIFICATION_TIME`도 같음)이 경계 이하인 사본은 `…_base.pst`(약 74MB, 884통), 뒤는 `…_recent.pst`(약 6MB, 251통) |
| 메일 종류 | 적재 정답 기준 `IPM.Note` 1,093, 부재중 `IPM.Note.Rules.OofTemplate.Microsoft` 15, 회의 `IPM.Schedule.Meeting.*` 20(요청 14·취소 2·응답 4), 반송 `REPORT.IPM.Note.NDR` 4, 회수 `IPM.Outlook.Recall` 3. 메일함에 없고 인용에만 있는 원래 메일 80 |
| 첨부 | 오피스·HTML·PDF·이미지 외에 압축(zip·7z, 암호 3, 중첩 1, 분할 1. egg·alz는 같은 내용 7z로 대체하고 정답 `archive.substituted_from`에 원래 형식), DRM 3, 대용량 링크 3(첨부 아님). 50MB 이하 압축은 바깥 한 겹만 풀어 읽고 압축 안의 압축은 풀지 않는다(정답 `text`도 그렇다) |
| 문항 | 378개 = 개발 64·검증 271·숨김 43(`qa_split_v2.json`, 씨앗 1124). v1.1 숨김에서 노출된 6문항은 검증으로 옮겼다(`exposed_holdout_to_test`). 새 문항·다시 설계한 문항 149개는 `qa_add_v2.json`, 다시 설계한 문항은 `-R2` 번호와 `redesigned_from`을 가진다 |
| 답 모양 | `answer_kind`: 사실 `fact` 293, 요점 `points` 58, 메일 목록 `mail_list` 16, 사람 목록 `people_list` 6, 표 `table` 1. 함정 문항 99개는 `forbidden`을 가진다. 질문 표현은 `needs`(다른 말 `paraphrase`, 영어 낱말 `en_term`, 최신 값 `latest_value`, 기간 `period` 등)로 표시 |

### 파일과 쓰임

| 파일 | 담는 것 | 쓰는 곳 |
|---|---|---|
| `…_base.pst`, `…_recent.pst` | 메일 원본 | 기본 PST를 먼저 초기 적재하고, 최근 2주 PST를 같은 데이터 폴더에 **새 원천으로 추가 적재**한다. 질문 평가는 두 PST를 모두 적재한 뒤 한다. Outlook에서 열 때는 사본을 쓴다 |
| `ground_truth_2026-11-25_v1.2.0.json` | 메일별 정답(`messages`: 새 본문·서명·인용·표·이미지·첨부·`received_as`·`unread`·`noise` 등), `threads`(진행 상태 `status`와 기본 PST 시점 `status_base`), `documents`(첨부 글), `people`, `qa`, `mailbox`, `release`, `stats` | 배포본의 메일별 정보 확인, 문항 근거 메일 번호를 Message-ID로 옮길 때 |
| `messages.jsonl` | `ground_truth`의 `messages`를 한 줄에 한 통씩 | 메일 하나씩 훑는 스크립트 |
| `emails/*.eml`, `rtf/*.rtf`, `attachments/` | 메일별 EML·저장된 RTF 본문·첨부 원본 | 원문 확인. 적재 입력은 PST다 |
| `ingest_gold_v2.json` | 두 PST를 모두 적재한 뒤의 적재 정답: `originals` 1,215개(사본 `copies[]`의 폴더·`received_as`·`pst`(`base`/`recent`)·`read`, `message_class`, 새 본문·인용 블록·첨부·이미지·표), `threads` 580(`derived_from`·`subject_changed`), 같은 메일 `duplicates` 3, 다시 보낸 메일 `resends` 5 | 초기 적재 벤치마크(`mailmgr ingest eval`, 미구현). 형식은 명세의 [적재 정답](../exec-plans/2026-11-24-sample-v1-2.md#적재-정답-ingest_gold_v2json-초기-적재-벤치마크) |
| `ingest_scenario_v1.json` | 두 적재 단계: `steps[0]`(기본 PST만 적재한 상태: 원래 메일 884·복원 60·스레드 448), `steps[1]`(추가 적재의 `arrivals` 251과 `changes`: 복원 생성 4·대체 3·인용 잇기 165·스레드 변화 38·사본 추가 2·뒤집힘 14·다시 만들 카드), 하네스 동작 제안 `harness_actions`(폴더 이동·지우기·중단 뒤 이어하기) | 추가 적재가 바르게 반영되는지(복원 메일 대체, 스레드 갱신, 카드 다시 만들기 범위) |
| `INGEST_CHECKLIST.md` | 적재 확인 항목 A(초기 적재 14항목)~H와 사례 수 I | 적재 벤치마크의 항목 목록. B~F는 추가 적재, G는 나눠 적재 = 한꺼번에 적재, H는 PST로 잴 수 없어 평가 하네스가 직접 바꾸는 항목 |
| `qa_v2_{dev,test,holdout}.json` | 사실·요점·표 문항(61·251·40) | `qa eval`의 v1.2 실행 파일 |
| `qa_v2_list_{dev,test,holdout}.json` | 메일·사람 목록 문항(3·16·3): `expected_mails`·`forbidden_mails`·`filters`(기간·방향 등)·`traps` | 목록 채점(미구현) |
| `qa_followups_v2.json` | 이어 묻기 4대화(2~3턴, 검증 세트) | 이어 묻기 평가 |
| `qa_timepoint_v2.json` | 시점 짝 문항 12개. `at.base`(기준 시각 2026-08-21 09:00, 기본 PST만 적재)와 `at.final`(2026-09-04, 두 PST 적재)의 정답이 다르다 | 체크리스트 F5. 추가 적재 뒤 옛 값을 지금 값으로 답하면 틀림. 나눔 파일에는 없다 |
| `qa_split_v2.json` | 문항 번호 → 세트 | 실행 파일과 같은지 확인 |
| `qa_add_v2.json` | 새 문항·다시 설계한 문항 원본(`points`·`forbidden`·`needs` 포함) | 문항 일람, 세트 파일의 원본 |
| `thread_cards_gold_v3.json` | 카드 정답 86개와 진행 상태 | 카드 평가. v1·v2 파일도 함께 있다 |
| `people.json` | 인물 103명(이름·주소·소속·직급 `titles`·관계·동명이인 묶음), 기관 14, 직급 개편(2026-08-01) 대응표, 배포 목록 3 | 인물 관계 문서 정답률, 사람 필터 문항 |
| `terms.json` | 차종 4개(이름·코드)와 부품 기종 11개(차종·별칭·개정판) | 차종↔부품 기종 잇기 |
| v1.0·v1.1 문항 파일(`qa_2026-11-08_v1.0.0.json`, `qa_{dev,test,holdout}_v1.json`, `qa_summary_*_v1.json`, `qa_add_v1.json`, `qa_split_v1.json`, `ext_qa_v1.json`, `thread_cards_gold_v{1,2}.json`) | v1.1 배포본과 해시가 같은 그대로의 사본 | v1.1 숫자와 계속 비교 |
| `manifest.json`, `release_integrity.json`, `verification_report_…md` | 파일 2,404개 SHA-256, 무결성 수치(두 PST·검수 항목·체크리스트 사례 수·세트 수), 생성 쪽 검증 보고서(묶음별 메일 수, 유형별 문항 수, 점검 42문항 판정, 받는 사람→참조 이동 목록, 인용 머리 22가지 표) | 받은 뒤 해시 대조, 문항 판정 이유 확인 |

## 샘플 파일럿 세트 2026-11-26_v1.2.0-pilot

`pst_sample/2026-11-26_v1.2.0-pilot/`은 v1.2.0 배포본(manifest SHA-256 `a8794927010f058b…`)에서 스레드 단위로 추린 가벼운 e2e 확인용 세트다. 메일은 배포 PST에서 바이트 그대로 옮겼고 정답 값도 배포본과 같다. 파일 이름·형식은 전체본과 같다.

| 항목 | 내용 |
|---|---|
| 규모 | 106통, 60스레드, 첨부 문서 24개, PST 두 개(기본 약 6MB·73통, 최근 2주 약 2MB·33통). 기준 시각과 경계는 전체본과 같다. `manifest.json`(파일 248개 SHA-256, `status: pilot`, `source`에 출처 배포본)이 있다 |
| 담은 것 | 적재 요소(체크리스트 항목별 140가지: 정형 블록·끼워 넣은 답·복원·제목 바뀜·같은 메일 걸러내기·최근 2주 추가 등)마다 1건 이상, 중요한 문항 종류 19가지(공지 목록·압축·본문·캡처·번복·깊은 인용·docx·외국어·HTML 첨부·회의·병합 표·여러 메일·근처 정보 답 없음·PDF·회수·장표·표·스레드 상태·두 시점)마다 1문항 |
| 문항 | 19개 = 개발 3(`qa_v2_dev.json` 2, `qa_v2_list_dev.json` 1), 검증 15(`qa_v2_test.json`), 시점 짝 1(`qa_timepoint_v2.json`). 숨김 세트 문항은 넣지 않는다(자주 돌리는 세트라서). 이어 묻기는 비어 있다. 정답 `qa`와 `qa_split_v2.json`은 실행 문항 18개와 같고, 시점 짝 문항은 전체본처럼 둘 다에 없다 |
| `coverage.json` | 요소 → 그 요소를 담은 스레드(`elements`), 문항 종류 → 문항 번호(`question_types`), 그림 종류(`optional_elements`, 담긴 것만), 원천에 없는 항목(`absent_in_source`: 전달 파생 스레드 `A6:derived`, 고아 복원 정리 `C4`, 뿌리 바뀜 `D2`). 요소별 시험의 대상 목록이다 |
| 적재 정답 | `ingest_gold_v2.json`은 배포본 정답을 남긴 스레드로 거른 것(원래 메일 156, 그중 인용에만 있는 50, 같은 메일 2, 다시 보낸 메일 1. 복원 번호 `QO-`도 배포본 그대로). `ingest_scenario_v1.json`은 이 세트로 다시 만든 것이라(기본 PST 적재 뒤 원래 메일 73·복원 38·스레드 50, 추가 적재로 복원 대체 1·인용 잇기 22·스레드 변화 12·사본 추가 1·뒤집힘 7·다시 만들 카드 3) 수량이 이 세트 기준이고 체크리스트 I의 최소 사례 수는 적용하지 않는다 |
| 그대로 둔 파일 | `INGEST_CHECKLIST.md`(배포본 그대로), `thread_cards_gold_v3.json`·`qa_split_v2.json`(남은 문항만), `people.json`·`terms.json` |

쓰임: 새 적재·채점 기능을 전체본으로 돌리기 전에 이 세트로 끝까지 한 번 돌려 본다. 전체본 숫자와 직접 비교하지 않는다.

## ANSI PST와 코드 페이지 실험 (2026-12-02)

회사 PC에서 제목에 UTF-16LE 조각과 CP949 한글이 한 값에 섞이고, PT_STRING8 값에 UTF-16LE가 보이며, 인용 머리글 이름이 깨지는 메일이 나와 원인을 확인했다. 한국어 Windows(ANSI 코드 페이지 949)의 Outlook 2016 클래식에서 새 PST를 잠시 붙여 메일을 만들고, pypff와 `.msg` 읽기로 저장된 바이트를 봤다. 측정 저장소 원본 1,140통(개인 Unicode PST)은 문자열이 모두 PT_UNICODE라 이 현상이 없다.

| 확인한 사실 | 근거 |
|---|---|
| Unicode 저장소의 메일을 옛 형식(ANSI, 97-2002) PST로 옮기면 PR_SUBJECT가 PT_STRING8로 바뀐다. 값의 길이는 원래 UTF-16 문자열의 바이트 수(42자 → 84바이트)이고 앞에 `01 01` 접두와 CP949 제목, NUL이 있으며 그 뒤에 원래 UTF-16LE 조각(`52 00 45 00 3a 00 20 00` = "RE: ")과 찌꺼기가 남는다 | 옮긴 메일 3통 모두. 같은 메일의 대화 주제·받는 사람 표시·받는 사람 이름은 길이가 맞았다 |
| libpff의 문자열 읽기(`get_data_as_string`)는 첫 NUL에서 끊는다. 원래 바이트(`entry.data`)에는 찌꺼기가 그대로 있다. 영문 조각은 `R\0E\0`처럼 알아보기 쉽고 한글 UTF-16 조각은 무작위 바이트처럼 보여 "영어는 UTF-16, 한글은 CP949"로 보인다 | pypff 대조 |
| 찌꺼기까지 디코딩하면 제목 뒤에 NUL과 기호가 붙고, 엄격한 디코딩이 모두 실패하면 대체 디코딩으로 한글까지 깨진다(코드 페이지 65001 표시 메일: `RE: Project ȸ�� ����`) | 판 8 규칙으로 재현 |
| libpff는 메시지 코드 페이지가 1200이면 PT_STRING8 값을 0 바이트가 있을 때 UTF-16LE, 없을 때 UTF-8로 읽는다. Outlook 개체 모델에서는 1200을 지정해도 65001로 바뀌고 PT_STRING8 제목·보낸 사람을 직접 쓸 수 없어 재현하지 못했다. Outlook이 아닌 MAPI 작성기(보관·이관 도구 등)가 만든 메일에서 나올 수 있다 | [libpff_mapi_value.c](https://github.com/libyal/libpff/blob/main/libpff/libpff_mapi_value.c) |
| ANSI PST와 ANSI `.msg`(olMSG)의 PT_STRING8은 메시지 코드 페이지와 상관없이 PC의 ANSI 코드 페이지(949)로 저장된다. 코드 페이지 1252를 지정해도 한글이 들어가면 949로, 1200은 65001로 바뀐다 | 코드 페이지 없음·949·1252·65001·1200 각 1통 |
| 본문이 CP949로 저장된 뒤 메일 코드 페이지를 65001로 바꾸면 Outlook이 저장하면서 한글을 U+FFFD(Unicode `.msg`) 또는 `?`(ANSI `.msg`)로 바꾼다. 인용 머리글의 "보낸 사람"·"보낸 날짜" 이름과 오전/오후는 되돌릴 수 없고, 주소(`<minsu@example.com>`), 숫자, 콜론, `-----Original Message-----` 구분선은 남는다 | 실험 메일 본문 |
| pypff는 ANSI PST의 8비트 문자열을 기본 cp1252로 읽어 폴더 이름이 깨진다(`최상위 Outlook 데이터 파일` → `ÃÖ»óÀ§ Outlook µ¥ÀÌÅÍ ÆÄÀÏ`). 열기 전에 `set_ascii_codepage("windows-949")`를 부르면 바르게 읽는다 | 실험 PST |
| 저장소 폴더에서 `Items.Add`로 만든 보내지 않은 메일은 그 폴더가 아니라 기본 저장소의 임시 보관함에 저장된다. 실험은 사용자 메일함에 쓰지 않도록 이 경로를 쓰지 않는다 | 실험 중 확인 |

설계에 반영한 규칙은 [수집과 정규화](../design-docs/ingestion-design.md#1-본문-추출)와 [인용 분리](../design-docs/ingestion-design.md#4-인용-분리)에 있다.
