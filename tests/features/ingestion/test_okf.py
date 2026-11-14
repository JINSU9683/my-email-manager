def test_mail_document_drops_link_address_note() -> None:
    from mailmgr.features.ingestion.okf import _clean_md

    assert _clean_md("자료는 보고서 바로가기 (https://files.example/report/w1)에 있습니다.") == (
        "자료는 보고서 바로가기에 있습니다."
    )
