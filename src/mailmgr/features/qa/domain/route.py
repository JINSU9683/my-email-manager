"""질문 분류 종류(2026-12-02 사용자 결정). 종류를 늘릴 때는 prompts/qa_route.md도 함께 고친다."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RouteKind:
    name: str
    # 메일 근거 없는 답을 받는다(규칙 4·11·12·5와 근거 확인을 하지 않는다).
    unsourced_ok: bool
    # 근거 없는 답으로 받았을 때 턴 notices에 넣는 안내 코드.
    notice: str | None = None


MAIL = RouteKind("mail", unsourced_ok=False)
CONTINUE = RouteKind("continue", unsourced_ok=True)
INTERACTIVE = RouteKind("interactive", unsourced_ok=True)
KINDS: dict[str, RouteKind] = {
    kind.name: kind
    for kind in (
        MAIL,
        RouteKind("assistant", unsourced_ok=True),
        RouteKind("general", unsourced_ok=True, notice="general_answer"),
    )
}


def kind_of(value: object, *, allow_continue: bool = False) -> RouteKind:
    """목록에 없거나 글자가 아닌 값은 메일 질문으로 본다(지금 동작과 같다)."""
    if not isinstance(value, str):
        return MAIL
    if allow_continue and value == CONTINUE.name:
        return CONTINUE
    return KINDS.get(value, MAIL)
