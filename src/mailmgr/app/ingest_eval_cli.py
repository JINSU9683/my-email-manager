"""`mailmgr ingest eval`: 배포본의 적재 정답으로 데이터 폴더의 정규화 결과를 항목별 숫자로 잰다.

DB는 읽기만 하고, 화면·보고서에는 번호와 틀린 모양만 남긴다(메일 글 없음).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from mailmgr import __version__
from mailmgr.core.store.db import connect
from mailmgr.features.ingestion.domain.gold_eval import compare, evaluate
from mailmgr.features.ingestion.gold_read import normalizer_versions, read_app_mails

GOLD_FILES = ("ingest_gold_v3.json", "ingest_gold_v2.json")
LABELS = {
    "signature": "서명",
    "new_body": "새 본문",
    "quote_link": "인용 잇기",
    "restore": "복원",
    "subject": "제목",
    "thread": "스레드",
    "duplicate": "같은 메일",
    "attachment": "첨부",
    "image": "본문 이미지",
    "table": "표",
    "thread_merge_cases": "스레드 병합 사례",
    "complex_threads": "복잡한 스레드 사례",
    "parser_cases": "파서 사례",
}
_EXTRA_LABELS = {
    "mean_similarity": "평균 유사도",
    "split_extra": "갈림",
    "merged": "합쳐짐",
    "extra_restored_count": "남는 복원",
    "should_not_restore_count": "복원하면 안 되는데 복원",
    "count_match_rate": "메일 수 일치",
    "pair_precision": "같은 스레드 쌍 정밀도",
    "pair_recall": "재현율",
    "parent_rate": "부모 정확",
    "subject_changed_rate": "제목 바뀐 회신 유지",
    "file_recall": "파일 재현율",
    "recall": "재현율",
    "role_rate": "역할 정확",
    "content_as_decorative": "내용을 장식으로",
    "excluded_mail_images": "제외된 메일의 그림(채점 안 함)",
    "cell_pass_rate": "칸 글자 통과",
}


def find_gold(release: Path) -> Path | None:
    return next((release / name for name in GOLD_FILES if (release / name).is_file()), None)


def _code_version() -> str:
    """보고서에 남길 코드 판: 저장소에서 돌면 커밋, 아니면 패키지 판."""
    for parent in Path(__file__).resolve().parents:
        git = parent / ".git"
        if git.is_file():  # 작업 폴더(worktree)는 .git 파일이 실제 git 폴더를 가리킨다.
            git = Path(git.read_text("utf-8").removeprefix("gitdir:").strip())
        if not (git / "HEAD").is_file():
            continue
        try:
            head = (git / "HEAD").read_text("utf-8").strip()
            if head.startswith("ref: "):
                ref = head[5:]
                common = git / "commondir"
                root = (git / common.read_text("utf-8").strip()).resolve() if common.is_file() else git
                ref_file = root / ref
                if ref_file.is_file():
                    return ref_file.read_text("utf-8").strip()[:7]
                packed = root / "packed-refs"
                lines = packed.read_text("utf-8").splitlines() if packed.is_file() else []
                return next((line.split()[0][:7] for line in lines if line.endswith(f" {ref}")), __version__)
            return head[:7]
        except OSError:
            break
    return __version__


def _rate(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def _print_report(report: dict[str, Any]) -> None:
    unmatched = report["unmatched"]
    print(
        f"배포본 {report['release']} · 정답 {report['gold_file']}"
        f" · 빠진 메일 {len(unmatched['missing_mails'])} · 남는 메일 {len(unmatched['extra_mails'])}"
    )
    for name, item in report["items"].items():
        line = f"{LABELS[name]}: {item['correct']}/{item['total']} ({_rate(item['rate'])})"
        extras = [
            f"{_EXTRA_LABELS[key]} {_rate(item[key]) if isinstance(item[key], float) else item[key]}"
            for key in _EXTRA_LABELS
            if key in item and item[key] is not None
        ]
        kinds = [f"{kind} {count}" for kind, count in item["failure_kinds"].items() if kind]
        print(" · ".join([line, *extras]) + (f" · 틀린 모양: {', '.join(kinds)}" if kinds else ""))
    if report["unscored_sections"]:
        print(f"아직 재지 않는 정답 묶음: {', '.join(report['unscored_sections'])}")


def _print_compare(result: dict[str, Any]) -> None:
    print("비교(새 - 기준):")
    for name, r in result.items():
        if r["base"] == r["new"] and not r["fixed"] and not r["broken"] and not r["only_one_side"]:
            continue
        print(
            f"  {LABELS[name]}: {_rate(r['base'])} → {_rate(r['new'])} · 맞게 바뀜 {len(r['fixed'])}"
            f" · 틀리게 바뀜 {len(r['broken'])} · 한쪽만 판정 {len(r['only_one_side'])}"
        )
        for key, label in (("fixed", "맞게"), ("broken", "틀리게"), ("only_one_side", "한쪽만")):
            if r[key]:
                print(f"    {label}: {', '.join(r[key][:20])}{' …' if len(r[key]) > 20 else ''}")


def ingest_eval_command(
    data_dir: Path, release: Path, report_path: Path | None, base_path: Path | None
) -> int:
    db = data_dir / "mail.db"
    if not db.is_file():
        print("데이터베이스를 찾을 수 없습니다", file=sys.stderr)
        return 1
    gold_path = find_gold(release)
    if gold_path is None:
        print(
            "배포본에 적재 정답(ingest_gold_v2.json·v3)이 없습니다. v1.1 이전 배포본은 아직 재지 않습니다",
            file=sys.stderr,
        )
        return 2
    try:
        gold = json.loads(gold_path.read_text("utf-8"))
        base = json.loads(base_path.read_text("utf-8")) if base_path else None
    except (OSError, ValueError):
        print("정답 또는 기준 보고서를 읽을 수 없습니다", file=sys.stderr)
        return 1
    conn = connect(db, readonly=True)
    try:
        mails = read_app_mails(conn)
        versions = normalizer_versions(conn)
    finally:
        conn.close()
    report = {
        "release": gold.get("release") or release.name,
        "gold_file": gold_path.name,
        "data_dir": str(data_dir),
        "code": _code_version(),
        "normalizer_versions": versions,
        **evaluate(gold, mails),
    }
    _print_report(report)
    if base is not None:
        _print_compare(compare(base, report))
    if report_path is not None:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
        print(f"보고서: {report_path}")
    return 0
