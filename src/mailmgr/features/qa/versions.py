"""판 안내와 그 안내를 검증할 조회 근거. 검색·읽기가 같은 표현을 쓴다."""

from dataclasses import dataclass

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.ports import FileVersion, Passage, QaReadPort


def version_text(version: FileVersion | None) -> str:
    if version is None:
        return ""
    return f" 판 {version.ordinal}/{version.total}" + (" 최신판" if version.is_latest else "")


def _name(name: str, limit: int = 35) -> str:
    return " ".join(name.split())[:limit]


@dataclass(frozen=True)
class VersionNote:
    version: FileVersion
    latest: FileVersion | None
    number: int
    latest_first: int | None

    def short(self) -> str:
        return _short_version(self.version, self.latest)

    def note(self) -> str:
        v = self.version
        if v.is_latest:
            return f"이 파일은 판 {v.ordinal}/{v.total}, 최신판이다."
        latest = self.latest
        detail = (
            f"최신판은 {latest.name} (판 {latest.ordinal}/{latest.total}, 메일 {latest.first.mail_id})이다. "
            f"처음 [{self.latest_first}]"
            if latest is not None
            else "최신판은 현재 조회 대상에서 확인할 수 없다."
        )
        return f"이 파일은 판 {v.ordinal}/{v.total}이다. {detail}"


def _short_version(version: FileVersion, latest: FileVersion | None) -> str:
    text = version_text(version)
    if not version.is_latest:
        text += f"; 최신판은 {_name(latest.name)}" if latest else "; 최신판 조회 불가"
    return text


def _version_pair(read: QaReadPort, digest: str) -> tuple[FileVersion | None, FileVersion | None]:
    versions = read.file_versions(digest)
    return (
        next((v for v in versions if v.blob_hash == digest), None),
        next((v for v in versions if v.is_latest), None),
    )


def register_version(read: QaReadPort, ledger: Ledger, digest: str, *, tool: str) -> VersionNote | None:
    version, latest = _version_pair(read, digest)
    if version is None:
        return None
    shown = [version] + ([latest] if latest is not None and latest != version else [])
    # 이 조회가 센 메일은 각 판의 처음 실린 메일이다. 전체 재첨부 수를 추정하지 않는다.
    first_ids = list(dict.fromkeys(v.first.mail_id for v in shown))
    conditions = dict(
        blob_hash=digest,
        scope="first_mails",
        files=[
            dict(
                blob_hash=v.blob_hash,
                name=v.name,
                ordinal=v.ordinal,
                total=v.total,
                is_latest=v.is_latest,
                first_mail_id=v.first.mail_id,
                mail_count=1,
            )
            for v in shown
        ],
    )
    for n in sorted(ledger.numbers):
        existing = ledger.get(n)
        if existing.kind == "query" and existing.tool == tool and existing.conditions == conditions:
            first = next(
                (
                    m
                    for m in sorted(ledger.numbers)
                    if latest is not None
                    and ledger.get(m).kind == "meta"
                    and ledger.get(m).mail_id == latest.first.mail_id
                ),
                None,
            )
            return VersionNote(version, latest, n, first)
    number = ledger.add_query(
        tool, conditions, len(first_ids), mail_ids=first_ids, label="파일 판(처음 실린 메일)"
    )
    latest_first = (
        ledger.add_meta(
            latest.first.mail_id,
            dict(mail_id=latest.first.mail_id, subject=latest.first.subject[:300], date=latest.first.date),
        )
        if latest is not None and not version.is_latest
        else None
    )
    return VersionNote(version, latest, number, latest_first)


def file_header(name: str | None, note: VersionNote | None) -> dict[str, object]:
    result: dict[str, object] = dict(file=_name(name or "이름 없는 첨부"))
    if note is not None:
        result["file"] = str(result["file"]) + note.short()
        result["version_evidence"] = note.number
    return result


def _attachment_name(candidate: Passage, read: QaReadPort) -> str | None:
    if candidate.file_name:
        return candidate.file_name
    mail = read.mail_text(candidate.row.mail_id)
    return next((f.name for f in mail.files if f.blob_hash == candidate.blob_hash), None) if mail else None


def attachment_preview(candidate: Passage, read: QaReadPort) -> str:
    name = str(file_header(_attachment_name(candidate, read), None)["file"])
    if candidate.blob_hash is None:
        return name
    version, latest = _version_pair(read, candidate.blob_hash)
    return name + _short_version(version, latest) if version is not None else name


def attachment_header(
    candidate: Passage,
    header: dict[str, object],
    read: QaReadPort,
    ledger: Ledger,
    numbers: list[int],
    *,
    tool: str,
) -> dict[str, object]:
    if candidate.owner_kind != "attachment" or candidate.blob_hash is None:
        return header
    mail = read.mail_text(candidate.row.mail_id)
    ref = next((f for f in mail.files if f.blob_hash == candidate.blob_hash), None) if mail else None
    if ref is None:
        return header
    note = register_version(read, ledger, candidate.blob_hash, tool=tool)
    result = dict(header, **file_header(ref.name, note))
    if note is not None and note.number not in numbers:
        numbers.append(note.number)
    return result
