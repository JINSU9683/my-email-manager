입력에 진행 중인 작업(active_task)과 앞 답의 일부(previous_answer)가 있다.
이 작업을 이어 가는 답·확인·수정 요청은 continue다. 메일 내용을 가리키는 "3번은 김 책임이 말한 일정대로"나 글을 다듬는 "더 공손하게"도 포함한다.
이 작업과 상관없는 새 메일 질문만 mail로 판정한다. 나머지는 기존 assistant와 general 기준을 따른다.
JSON 하나만 출력한다. 진행 중인 작업을 잇는 경우 {"kind":"continue"}로 응답한다.
