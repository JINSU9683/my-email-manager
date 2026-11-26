from __future__ import annotations

from types import SimpleNamespace

from mailmgr.features.ingestion.adapters.pst import read_message

PR_MESSAGE_CLASS_W = 0x001A


def _record_set(entries: dict[int, bytes]) -> SimpleNamespace:
    return SimpleNamespace(
        entries=[SimpleNamespace(entry_type=k, value_type=0x001F, data=v) for k, v in entries.items()]
    )


class GenericItem:
    """pypff가 회수 요청(IPM.Outlook.Recall)처럼 메시지가 아닌 항목에 돌려주는 `pypff.item`의 모양.

    받는 사람·첨부 접근자가 없고 속성 묶음만 있다.
    """

    identifier = 2097572
    number_of_record_sets = 1
    number_of_sub_items = 0

    def get_record_set(self, index: int) -> SimpleNamespace:
        return _record_set({PR_MESSAGE_CLASS_W: "IPM.Outlook.Recall".encode("utf-16-le")})


def test_generic_pst_item_is_read_with_properties_only() -> None:
    message = read_message(GenericItem())

    assert message.nid == 2097572
    assert message.bag.props[PR_MESSAGE_CLASS_W].data.decode("utf-16-le") == "IPM.Outlook.Recall"
    assert message.bag.recipients == []
    assert message.bag.attachments == []
    assert message.attachment_data == {}
