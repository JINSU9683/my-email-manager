"""사람 찾기: 서명 줄 정리와 순위."""

from mailmgr.features.qa.domain.people import rank_people, signature_lines, signature_variants
from mailmgr.features.qa.ports import PersonRecord


def test_signature_lines_keep_title_and_department_only():
    raw = (
        "--\n\n**이수연** 팀장\n\n볼트모빌리티㈜ | 파워트레인개발실 PE팀\n\n"
        "031-000-2401 | suyeon.lee@voltmobility.example\n\n![이미지](img:269e2ad4)"
    )
    assert signature_lines(raw, ("이수연",)) == "팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀"
    assert signature_lines("방성호 드림\n\n볼트모빌리티㈜ 파워트레인시험팀", ("방성호",)) == (
        "볼트모빌리티㈜ 파워트레인시험팀"
    )
    assert signature_lines("--\n![이미지](img:1)", ("누구",)) == ""
    # 서명 블록에 섞인 맺음 문장·인사·주소는 뺀다.
    mixed = (
        "박지훈 책임님도 참조로 함께 보냅니다. 혼선을 드려 죄송합니다.\n감사합니다.\n**소은영** 책임매니저\n"
        "볼트모빌리티㈜ | 차량개발PM팀\nwww.volt.example\nThis message is confidential."
    )
    assert signature_lines(mixed, ("소은영",)) == "책임매니저 / 볼트모빌리티㈜ | 차량개발PM팀"


def test_signature_variants_dedupe_after_cleaning_newest_first():
    signatures = (
        ("방성호 드림\n볼트모빌리티㈜ 파워트레인시험팀 책임", "2026-09-02T00:00:00Z", 9),
        ("방성호 드림\n\n볼트모빌리티㈜ 파워트레인시험팀 책임", "2026-08-20T00:00:00Z", 7),
        ("방성호 드림\n볼트모빌리티㈜ 파워트레인시험팀 선임", "2026-03-01T00:00:00Z", 2),
    )
    assert signature_variants(signatures, ("방성호",)) == [
        ("볼트모빌리티㈜ 파워트레인시험팀 책임", "2026-09-02T00:00:00Z", 9),
        ("볼트모빌리티㈜ 파워트레인시험팀 선임", "2026-03-01T00:00:00Z", 2),
    ]


def _person(address, name, signature="", sent=1):
    return PersonRecord(address, (name,), sent, 0, None, None, ((signature, None, 1),) if signature else ())


def test_rank_prefers_name_then_signature_then_address_then_volume():
    people = [
        _person("jihoon.park@v.example", "박지훈", "책임연구원 PE팀", sent=90),
        _person("seongho.bang@v.example", "방성호", "파워트레인시험팀 책임", sent=5),
        _person("eunji.bang@v.example", "방은지", "구매팀 선임", sent=8),
        _person("office@bang.example", "총무", "", sent=50),
    ]
    ranked = rank_people(people, "방 책임 bang")
    assert [p.address for p in ranked] == [
        "seongho.bang@v.example",  # 이름 3 + 서명 2 + 주소 1
        "eunji.bang@v.example",  # 이름 3 + 주소 1
        "jihoon.park@v.example",  # 서명 2
        "office@bang.example",  # 주소 1
    ]
    assert rank_people(people, "없는사람") == []
