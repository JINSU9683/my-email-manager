"""미회신 후보가 사용자를 향하는지 판정하는 입출력 없는 규칙."""

from collections.abc import Sequence


def addressed(body: str, to: Sequence[str], addresses: Sequence[str], names: Sequence[str]) -> bool:
    """이름이 새 본문에 있거나 To가 세 명 이하이며 내 주소를 포함한다."""
    text = body.casefold()
    if any(name and name.casefold() in text for name in names):
        return True
    owners = {address.casefold() for address in addresses}
    return len(to) <= 3 and any(address.casefold() in owners for address in to)
