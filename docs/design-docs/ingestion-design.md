---
type: Design
title: 수집과 정규화
description: 수집 포트와 COM·PST 어댑터, 증분·이어하기·사본 통합 절차, 본문 추출, 스레드 복원과 인용 분리 규칙
status: accepted
last_updated: 2026-11-08
---

# 수집과 정규화

[수집 명세](../product-specs/ingestion-spec.md)와 [초기 구축 명세](../product-specs/initial-build-spec.md)를 구현하는 방법이다. 수집 경로와 Outlook 접근 규칙은 [ADR-0004](adr/0004-outlook-access-and-ingestion.md)를 따른다. 근거가 된 실측은 [PST·Outlook 참고 자료](../references/pst-outlook-reference.md)의 PoC-1~3 결과다. 저장 구조는 [데이터 모델](data-model-design.md)에 있다.

## 흐름

```mermaid
flowchart LR
  subgraph SRC[원천 어댑터]
    PST[PST 어댑터<br/>pypff]
    COM[COM 어댑터<br/>GetTable + .msg]
  end
  PST --> LIST[목록 조회<br/>식별자·수정 시각]
  COM --> LIST
  LIST --> DIFF[변화 판단<br/>새 메일·변경·이동·사라짐]
  DIFF --> CAP[원본 확보<br/>원본 파일 + 사본 기록]
  CAP -->|mail.captured| NORM[정규화<br/>본문·스레드·인용·Markdown]
  NORM -->|mail.normalized| TRI[선별]
```

수집은 두 작업으로 나뉜다. **원본 확보**는 원천에서 메일을 읽어 원본층에 넣는다. **정규화**는 `mail.captured` 이벤트를 받아 정규화층을 만든다. 둘을 나눈 이유는 정규화 규칙이 바뀌었을 때 원천(Outlook·PST)을 다시 읽지 않고 원본층에서 다시 만들기 위해서다.

## 원천 포트

수집 모듈 안의 포트다. 어댑터는 이 형식만 맞추면 된다.

```python
class MailSource(Protocol):
    def folders(self) -> list[FolderRef]: ...
    def list_items(self, folder: FolderRef, since_utc: datetime | None) -> Iterator[ItemRef]:
        """싼 목록: entry_id 또는 nid, search_key, message_id, last_modified_utc"""
    def fetch(self, item: ItemRef) -> RawCapture:
        """원본 파일 바이트(형식 msg·pst_props)와 그것을 읽은 속성 묶음"""
```

`RawCapture`는 두 형식 모두 같은 **속성 묶음**(MAPI 속성 태그 → 값, 첨부 목록, 첨부 안 메일)으로 읽힌다. 정규화는 속성 묶음만 본다.

### PST 어댑터

- pypff로 연다. 경로는 절대 경로로 넘긴다(`\\?\` 접두 경로 문제, PoC-1).
- 쓰기·잠금을 하지 않는다. 열기가 공유 위반(`0x80070021`)으로 실패하면 Outlook이 연결한 PST로 보고 원천을 `pending_locked`로 둔다. Outlook이 꺼진 뒤 야간 작업에서 다시 시도한다.
- 폴더를 깊이 우선으로 돌고, 메시지는 순번으로 하나씩 읽는다. 파일 전체를 메모리에 올리지 않는다.
- 진행 위치는 (폴더 경로, 메시지 순번)이다.
- 같은 PST 판별: 메시지 스토어의 RecordKey(PoC-1에서 16바이트 확인)와 경로. 경로가 바뀌어도 RecordKey가 같으면 같은 PST다.
- 다시 읽을 때는 파일 크기·수정 시각이 바뀐 PST만 훑는다. 훑을 때 사본별 마지막 수정 시각을 비교해 바뀐 메일만 `fetch`한다.

### COM 어댑터

Outlook 수명(자동 실행, 재시도, 종료)은 공용 핵심의 Outlook 수명 관리가 맡는다([모듈 구조](module-structure-design.md)). 어댑터는 실행 중인 Outlook에 붙어 읽기만 한다.

- **목록**: `Folder.GetTable`에 열 4개(EntryID, SearchKey `0x300B0102`, Message-ID `0x1035001F`, 마지막 수정 시각 `0x30080040`)만 지정한다. 본문은 읽지 않는다. 256행 0.42초(PoC-3).
- **증분 필터**: DASL에 UTC 시각을 넣는다. `@SQL="…/0x30080040" > 'YYYY-MM-DD HH:MM:SS'`. 현지 시각을 넣으면 9시간 어긋난다(PoC-3). 마지막 동기화 시각보다 2분 앞에서부터 다시 본다(시계 오차·저장 지연 대비). 겹친 항목은 변화 판단에서 걸러진다.
- **가져오기**: `GetItemFromID` → `SaveAs(임시 경로, olMSGUnicode=9)` → 파일을 읽어 해시 → 원본 파일 보관소에 저장하고 임시 파일을 지운다. 속성 묶음은 olefile로 `.msg`의 `__substg1.0_XXXXYYYY` 스트림을 읽어 만든다(PoC-3).
- **부하 제한**: 1시간 작업 한 번에 최대 200통, 항목 사이 50ms 쉼. 남은 항목은 다음 실행으로 넘긴다. Outlook UI가 느려지지 않게 하려는 것이다([ADR-0004](adr/0004-outlook-access-and-ingestion.md) 비간섭 원칙).
- **감시 폴더**: 초기 구축에서 고른 폴더만 본다. 기본은 받은 편지함과 보낸 편지함.

## 변화 판단

원천에서 받은 목록을 저장된 사본과 비교한다.

| 상황 | 판단 | 처리 |
|---|---|---|
| 사본 키(EntryID 또는 NID)가 처음 보임, SearchKey도 처음 | 새 메일 | `fetch` → 메일·사본 추가 |
| 사본 키는 처음, SearchKey는 같은 원천의 다른 사본과 같음 | 이동 | 기존 사본의 폴더·사본 키만 고침(`copy.changed`) |
| 사본 키는 처음, SearchKey는 다른 원천에 있음 | 같은 메일의 새 사본 | `fetch` 없이 사본만 추가 |
| 사본 키가 같고 마지막 수정 시각이 바뀜 | 변경(플래그·범주 등) | `fetch` 후 사본의 가벼운 속성만 고침. 본문이 바뀌었으면 새 원본 개체로 기록 |
| 저장된 사본이 목록에 없음 | 이동했거나 메일함에서 지움 | 같은 실행에서 이동으로 설명되지 않으면 `removed_from_mailbox` |
| SearchKey가 `purge_tombstone`에 있음 | 완전 삭제한 메일 | 건너뜀 |

**이동과 삭제는 수정 시각으로 잡히지 않는다.** 이동해도, 읽음 표시를 바꿔도 마지막 수정 시각은 그대로다(PoC-2). 그래서:

- 1시간 작업은 수정 시각 필터로 새 메일과 저장한 변경만 잡는다.
- 02:00 작업은 감시 폴더마다 전체 목록(EntryID·SearchKey)을 받아 지난 목록과 비교해 이동·삭제를 잡는다. 5만 통이면 약 1~2분으로 추정한다.
- 따라서 메일함 안에서 옮긴 메일은 최대 하루 늦게 반영된다. 검색 대상 여부에는 영향이 없고 사본 위치 표시만 늦다.

## 원본 확보 작업

- 묶음(기본 50통)마다: 원본 파일을 먼저 보관소에 쓰고, 한 트랜잭션에 `raw_object`, `mail`, `mail_copy`, `recipient`, `attachment`, 진행 위치, `mail.captured` 이벤트를 저장한다.
- 메일 식별(SearchKey → Message-ID + 보낸 사람·시각 → 대체 키)은 [데이터 모델](data-model-design.md#원본층-소유-ingestion)을 따른다.
- 한 통에서 예외가 나면 그 통만 `job_failure`에 넣고 묶음의 나머지를 저장한다.
- 첨부 안의 메일(첨부 방식 5)은 `attachment.sub_items`로 꺼내 같은 절차로 `mail` 행을 만든다. 샘플에 없어 PoC-1에서 확인하지 못했으므로 구현 때 합성 표본으로 확인한다.

## 정규화 작업

`mail.captured`를 받아 메일마다 아래를 차례로 한다. 결과는 한 트랜잭션에 저장하고 `mail.normalized`를 발행한다.

### 1. 본문 추출

순서대로 시도해 처음 성공한 것을 쓴다(PoC-1).

1. HTML 본문(PR_HTML). 코드 페이지(PR_INTERNET_CPID)가 949·51949면 cp949, 아니면 그 코드 페이지로 디코딩한다.
2. 압축 RTF(PR_RTF_COMPRESSED)를 풀고, `\fromhtml`이면 RTFDE로 HTML을, `\fromtext`면 RTFDE로 텍스트를 꺼낸다.
3. 순수 RTF면 striprtf로 텍스트를 꺼낸다. `\'hh` 이스케이프는 `\ansicpg` 코드 페이지(한국어는 949)로 디코딩한다.
4. 텍스트 본문(PR_BODY). 샘플 PST에는 이 속성이 한 통도 없었으므로 마지막 대체 수단일 뿐이다.

- 문자셋 이름 `ks_c_5601-1987`은 cp949로 바꿔 디코딩한다. Python 기본 매핑(euc_kr)은 일부 한글을 깨뜨린다.
- 본문 이미지 위치를 기록한다. HTML은 `cid:` 참조 순서, 순수 RTF는 `\pict` 순서다. 순수 RTF 이미지는 첨부 목록에 없을 수 있으므로 RTF에서 그림 데이터를 꺼내 원본 파일로 저장한다(PoC-1: 순수 RTF 49통 중 34통은 첨부가 없었다).

### 2. HTML 정리와 Markdown 변환

- BeautifulSoup(lxml 파서)로 읽고, 스크립트·스타일·주석을 지운다.
- 인용 분리(아래)를 HTML 구조에서 먼저 한 뒤, 각 조각을 markdownify로 Markdown으로 바꾼다.
- 이미지는 그 자리에 `![이미지](img:<해시>)` 자리표시자로 남긴다. 첨부 처리 모듈이 만든 이미지 텍스트는 메일 Markdown을 만들 때 이 자리에 넣는다.

### 3. 스레드 복원

스레드 키와 부모를 정한다. 한 메일의 부모는 아래 순서로 처음 찾은 것이다.

1. **Conversation Index 부모**: 자기 인덱스에서 마지막 5바이트를 뺀 값이 다른 메일의 인덱스와 정확히 같으면 그 메일. 샘플의 회신 192통이 모두 이 관계를 만족했다(PoC-1).
2. **In-Reply-To**: 이 Message-ID를 가진 메일.
3. **References**: 뒤에서부터 처음 찾은 Message-ID의 메일.
4. 부모는 못 찾았지만 Conversation Index 앞 22바이트가 같은 스레드가 있으면 그 스레드의 뿌리 아래에 둔다(`link_basis = root`).
5. 아무것도 없으면 새 스레드를 만든다.

- **제목은 보조 신호다.** 제목만 같은 스레드는 합치지 않고 `subject_hint` 후보로만 기록한다. 샘플에서 회신 2통은 대화 중 제목이 바뀌었는데 1~2번 규칙으로 같은 스레드에 남았다.
- **늦게 온 부모**: 부모보다 자식이 먼저 수집되면 4·5번으로 들어간다. 나중에 부모가 들어오면 같은 Conversation Index 키를 가진 스레드의 부모 관계를 다시 계산한다(멱등).
- **파생 스레드**: 전달 메일(제목 머리 "FW:", "Fwd:", "전달:" 또는 마지막 동작이 전달)이 부모 스레드 참여자에 없던 사람에게 가면, 새 스레드를 만들고 `derived_from_thread_id`·`derived_from_mail_id`로 원래 스레드를 가리킨다. 그 전달 메일에 단 회신은 부모를 따라 파생 스레드에 들어간다.
- **가지**: 따로 저장하지 않는다. 부모 관계 트리에서 자식이 둘 이상인 곳이 갈림길이다.

### 4. 인용 분리

새 본문과 인용 블록을 나눈다. 두 단계로 한다.

**HTML 구조 규칙**(먼저):
- Outlook 회신 머리 블록: `id="divRplyFwdMsg"`, 위쪽 테두리 `border-top:solid #E1E1E1`(PoC-1: 캡슐화 HTML 147통), `class="OutlookMessageHeader"`.
- `-----Original Message-----`, `-----원본 메시지-----` 구분선.
- Gmail `div.gmail_quote`, `blockquote[type=cite]`.
- 구분 지점부터 끝까지가 인용 블록 하나다. 그 안에서 같은 규칙으로 다시 나눠 인용의 인용을 분리한다.

**텍스트 규칙**(HTML 구조가 없을 때, 순수 RTF 등):
- 한국어 머리 블록: "보낸 사람:", "받는 사람:", "참조:", "제목:", "보낸 날짜:"가 연속한 줄(PoC-1: 순수 RTF 49통 중 40통에 있음). 영어("From:", "Sent:", "To:", "Subject:")도 같은 규칙.
- `>`로 시작하는 줄.
- 나머지는 mail-parser-reply의 규칙을 참고해 보완한다.

**인용 블록과 원본 맞추기**:
- 머리 블록에서 보낸 사람·날짜·제목을 읽어 저장된 메일 중 보낸 사람이 같고 보낸 시각이 2분 안이며 제목(머리 "RE:" 등 제거)이 같은 메일을 찾는다. 이것이 없으면 본문 MinHash 유사도(datasketch)로 찾는다.
- 찾으면 `quoted_mail_id`를 채운다. 메일 Markdown과 색인에서는 인용 내용 대신 원본 링크만 쓴다.
- 못 찾으면 인용 블록으로 **복원된 메일**을 만들어 스레드의 조상 자리에 넣고 색인 대상에 포함한다. 같은 인용이 여러 회신에 반복되면 복원된 메일은 하나만 만든다(머리 블록과 본문 해시로 판별).

**끼워 넣은 답변**:
- 원본을 찾은 인용 블록을 원본의 새 본문과 줄 단위로 비교해, 원본에 없는 줄 묶음이 인용 사이에 있으면 끼워 넣은 답변으로 보고 새 본문(`kind = new`)으로 옮긴다.
- 원본이 없는 인용 블록에서는 끼워 넣은 답변을 판별하지 않는다(판단 근거가 없다).

### 5. 메일 Markdown

정규화가 끝나면 메일별 OKF Markdown을 만든다. 형식은 [메일 Markdown 설계](mail-markdown-design.md)에 있다. 등재 상태·이미지 텍스트가 바뀌는 이벤트에도 다시 만든다.

## Outlook 자동 실행과 대체 경로

공용 핵심의 Outlook 수명 관리가 [ADR-0004](adr/0004-outlook-access-and-ingestion.md)의 규칙을 그대로 구현한다. 수집 작업에서의 순서는 다음과 같다.

**1시간 작업**: Outlook이 실행 중일 때만 COM 증분 읽기를 한다. 꺼져 있으면 띄우지 않고 건너뛴다.

**02:00 작업과 "지금 동기화"**:
1. Outlook이 꺼져 있으면 `pending_locked` PST부터 PST 어댑터로 읽는다.
2. Outlook을 창 없이 띄운다(5분 제한). 실패하면 15분 간격으로 최대 4회 다시 시도한다.
3. COM 증분 읽기와 감시 폴더 전체 목록 비교(이동·삭제)를 한다.
4. 앱이 띄웠고 열린 창이 없으면 Outlook을 닫는다. PST 잠금은 약 7초 뒤 풀린다(PoC-2·3).
5. 띄우기가 모두 실패하면 Outlook 메일함과 같은 내용을 담은 PST(사용자 Outlook 규칙이 복사해 두는 PST)를 대체 경로로 읽는다. 그것도 실패하면 아침 알림에 실패를 알린다.

## 대안과 선택 이유

- **COM 수정 시각만으로 증분**: 가장 가볍지만 이동·삭제를 영영 놓친다(PoC-2). 하루 한 번 전체 목록 비교를 더했다.
- **매시간 전체 목록 비교**: 이동이 1시간 안에 반영되지만, 5만 통 기준 매시간 1~2분씩 Outlook에 목록 조회를 건다. 이동 반영 지연은 검색에 영향이 없으므로 하루 한 번으로 충분하다.
- **COM `Items` 순회**: `GetTable`보다 느리고 항목마다 Outlook 개체를 만든다([Microsoft 문서](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/search-and-filter/enumerating-searching-and-filtering-items-in-a-folder)).
- **Outlook 대화 ID(ConversationID)로 스레드**: Outlook이 제목 기반으로 묶는 경우가 있어 "제목이 같아도 회신 관계가 없으면 다른 스레드" 기준을 어긴다. Conversation Index와 헤더 관계를 쓴다.
- **인용 분리를 LLM으로**: 메일마다 LLM 호출이 들고 결과가 바뀔 수 있어, 정규화층의 "규칙만으로 다시 만들 수 있음" 조건을 어긴다. 규칙으로 처리하고 실패 사례를 테스트 표본으로 모은다.
- **talon·quotequail에 직접 의존**: 한국어 Outlook 머리 블록 규칙이 없어 어차피 규칙을 직접 추가·검증해야 한다. 판별 로직만 참고한다([메일 본문 참고 자료](../references/mail-content-reference.md)).

## 검증 기준

명세의 수용 기준을 아래 시험으로 확인한다.

- 샘플 PST 적재 뒤: 256통, 오류 0, 스레드 64개, 회신 192통이 모두 부모를 가진다.
- 같은 PST를 두 번 적재하면 메일·사본·원본 파일 수가 같다.
- 적재 중 강제 종료 후 재실행하면 빠지거나 중복된 메일이 없다.
- 손상된 메일을 섞은 합성 PST에서 나머지 메일은 모두 적재되고 실패 목록에 손상 메일이 나온다.
- 제목이 같고 회신 관계가 없는 합성 메일 두 통은 다른 스레드다. 대화 중 제목이 바뀐 회신은 같은 스레드다.
- 인용이 반복되는 스레드에서 키워드 색인에 들어간 텍스트에 같은 인용 문장이 두 번 나오지 않는다.
- PST 복사본을 Outlook에 연결한 상태에서 COM 증분을 돌린 뒤 메일을 옮기면, 다음 02:00 작업에서 사본 위치가 바뀌고 메일 수는 그대로다.
- 수집 중 Outlook에 보안 경고가 뜨지 않는다(개발 PC 확인됨, 회사 PC에서 다시 확인).
