"""사람 찾기: 서명 줄 정리(core)와 후보 합치기."""

from mailmgr.core.contacts import signature_lines
from mailmgr.features.qa.domain.people import merge_candidates


def _line(raw: str, names: tuple[str, ...]) -> str:
    return " / ".join(signature_lines(raw, names))


def test_signature_lines_keep_title_and_department_only():
    raw = (
        "--\n\n**이수연** 팀장\n\n볼트모빌리티㈜ | 파워트레인개발실 PE팀\n\n"
        "031-000-2401 | suyeon.lee@voltmobility.example\n\n![이미지](img:269e2ad4)"
    )
    assert _line(raw, ("이수연",)) == "팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀"
    assert (
        _line("방성호 드림\n\n볼트모빌리티㈜ 파워트레인시험팀", ("방성호",))
        == "볼트모빌리티㈜ 파워트레인시험팀"
    )
    assert _line("--\n![이미지](img:1)", ("누구",)) == ""
    # 서명 블록에 섞인 맺음 문장·인사·주소는 뺀다.
    mixed = (
        "박지훈 책임님도 참조로 함께 보냅니다. 혼선을 드려 죄송합니다.\n감사합니다.\n**소은영** 책임매니저\n"
        "볼트모빌리티㈜ | 차량개발PM팀\nwww.volt.example\nThis message is confidential."
    )
    assert _line(mixed, ("소은영",)) == "책임매니저 / 볼트모빌리티㈜ | 차량개발PM팀"


def test_exact_matches_lead_then_rrf_of_keyword_and_vector():
    ranked = merge_candidates(
        keyword=["b@x", "c@x", "a@x"],
        vector=[("c@x", 0.1), ("d@x", 0.2)],
        exact=["a@x"],
    )
    assert ranked == ["a@x", "c@x", "b@x", "d@x"]


def test_far_vector_candidates_are_dropped():
    assert merge_candidates([], [("far@x", 0.9), ("near@x", 0.3)], [], max_distance=0.5) == ["near@x"]
    assert merge_candidates([], [("far@x", 0.9)], []) == []


def test_default_distance_cap_keeps_related_and_drops_unrelated():
    # 평가 DB 실측(KURE): 부서·직함이 맞는 사람 0.54~0.72, 관계없는 사람 0.78 이상.
    assert merge_candidates([], [("near@x", 0.72), ("far@x", 0.78)], []) == ["near@x"]


def test_rrf_ties_follow_keyword_rank():
    # 평가 DB "PE팀 팀장": 키워드는 이수연이 1위, 벡터는 PE팀 전체가 1위라 합이 같다.
    ranked = merge_candidates(["suyeon@x", "pe-team@x"], [("pe-team@x", 0.6), ("suyeon@x", 0.7)], [])
    assert ranked == ["suyeon@x", "pe-team@x"]
