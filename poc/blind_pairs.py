"""요약·첨부 설명의 눈가림 짝 비교. 원문은 명시한 산출물 파일에만 쓴다.

dump --data-dir D --kind summary|description|card_line --out A.jsonl
make --a A.jsonl --b B.jsonl --n 30 --seed 1 --out pairs
tally --sheet pairs/sheet.md --key pairs/key.json

판정지는 각 쌍의 '판정: ' 뒤에 '1이 낫다', '같다', '2가 낫다' 중 하나를 쓴다.
열쇠는 판정이 끝날 때까지 열지 않는다. dump는 성공한 비어 있지 않은 결과만 쓴다.
같은 사본에서 만든 두 실행을 비교하며 메일 ID/첨부 blob 해시로 짝짓는다.
오류는 원문·경로·예외 문구 없이 error=1, 종료 코드 1로 알린다.
"""

from __future__ import annotations

import argparse
import html
import json
import random
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

CONTEXT_CHARS = 2000
VOTES = {"1이 낫다", "같다", "2가 낫다"}


def dump(data_dir: Path, kind: str, out: Path) -> int:
    db = data_dir.resolve() / "mail.db"
    if not db.is_file():
        raise ValueError("기존 저장소가 필요합니다")
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        if kind == "summary":
            rows = conn.execute(
                "SELECT CAST(mi.mail_id AS TEXT),COALESCE(m.subject,'') || char(10) || b.new_body_md,"
                "mi.summary FROM mail_interpretation mi JOIN mail m ON m.id=mi.mail_id"
                " JOIN mail_body b ON b.mail_id=mi.mail_id"
                " WHERE mi.status='done' AND trim(mi.summary)<>'' ORDER BY mi.mail_id"
            )
        elif kind == "card_line":
            rows = conn.execute(
                "SELECT CAST(cm.mail_id AS TEXT),COALESCE(m.subject,'') || char(10) || b.new_body_md,"
                "cm.line FROM thread_card_mail cm JOIN thread_card c ON c.thread_id=cm.thread_id"
                " JOIN mail m ON m.id=cm.mail_id JOIN mail_body b ON b.mail_id=cm.mail_id"
                " WHERE c.status='done' AND trim(cm.line)<>'' ORDER BY cm.mail_id"
            )
        elif kind == "description":
            rows = conn.execute(
                "SELECT ai.blob_hash,COALESCE((SELECT a.filename FROM attachment a"
                " WHERE a.blob_hash=ai.blob_hash ORDER BY a.mail_id,a.ordinal LIMIT 1),'') || char(10) ||"
                " CASE WHEN at.status='done' AND trim(at.text_md)<>'' THEN at.text_md ELSE ai.scan_text END,"
                "ai.description FROM attachment_interpretation ai"
                " LEFT JOIN attachment_text at ON at.blob_hash=ai.blob_hash"
                " WHERE ai.status='done' AND trim(ai.description)<>'' ORDER BY ai.blob_hash"
            )
        else:
            raise ValueError("비교 종류를 확인하세요")
        # 읽는 DB를 출력으로 덮어쓰지 않는다.
        if out.resolve() == db or (out.exists() and out.samefile(db)):
            raise ValueError("출력 경로를 확인하세요")
        out.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        with out.open("w", encoding="utf-8", newline="\n") as stream:
            for identity, context, text in rows:
                stream.write(
                    json.dumps(
                        {"id": identity, "context": (context or "")[:CONTEXT_CHARS], "text": text},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                count += 1
        return count


def _read(path: Path) -> dict[str, dict[str, str]]:
    rows = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or any(
            not isinstance(row.get(k), str) for k in ("id", "context", "text")
        ):
            raise ValueError("입력 행 형식을 확인하세요")
        if not row["id"].strip() or not row["text"].strip() or row["id"] in rows:
            raise ValueError("중복 번호 또는 빈 결과가 있습니다")
        rows[row["id"]] = row
    return rows


def _quote(text: str) -> str:
    # 모든 줄을 인용하고 HTML을 이스케이프해 원문 속 판정/제목/HTML을 자료로 보인다.
    return "\n".join("> " + html.escape(line, quote=False) for line in text.splitlines()) or "> (원문 없음)"


def make(a: Path, b: Path, n: int, seed: int, out: Path) -> int:
    left, right = _read(a), _read(b)
    common = sorted(left.keys() & right.keys())
    if n < 1 or n > len(common):
        raise ValueError("요청한 수만큼 공통 번호가 필요합니다")
    rng = random.Random(seed)  # noqa: S311 - 재현 가능한 눈가림 표본 추출
    selected = rng.sample(common, n)
    sheet = [
        "# 눈가림 짝 비교",
        "",
        "원문을 보고 각 쌍의 `판정: ` 뒤에 `1이 낫다`, `같다`, `2가 낫다` 중 하나를 적으세요.",
        "판정이 끝날 때까지 key.json을 열지 마세요. 쌍 번호와 판정 줄은 지우거나 복제하지 마세요.",
        "",
    ]
    pairs = []
    for number, identity in enumerate(selected, 1):
        one = rng.choice(("a", "b"))
        first, second = (left[identity], right[identity]) if one == "a" else (right[identity], left[identity])
        sheet.extend(
            [
                f"## 짝 {number}",
                "",
                "### 원문",
                "",
                _quote(left[identity]["context"]),
                "",
                "### 1",
                "",
                _quote(first["text"]),
                "",
                "### 2",
                "",
                _quote(second["text"]),
                "",
                "판정: ",
                "",
            ]
        )
        pairs.append({"pair": number, "id": identity, "one": one})
    out.mkdir(parents=True, exist_ok=True)
    sheet_path, key_path = out / "sheet.md", out / "key.json"
    # 기존 판정지나 열쇠를 덮어써 수작업 판정을 잃지 않는다.
    if sheet_path.exists() or key_path.exists():
        raise ValueError("새 출력 폴더가 필요합니다")
    sheet_path.write_text("\n".join(sheet), encoding="utf-8", newline="\n")
    key_path.write_text(
        json.dumps({"version": 1, "seed": seed, "pairs": pairs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return n


def tally(sheet: Path, key: Path) -> dict[str, int]:
    payload = json.loads(key.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("열쇠 형식을 확인하세요")
    pairs = payload.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError("열쇠에 쌍이 필요합니다")
    mapping = {}
    identities = set()
    for pair in pairs:
        if (
            not isinstance(pair, dict)
            or type(pair.get("pair")) is not int
            or pair["pair"] < 1
            or pair.get("one") not in {"a", "b"}
            or not isinstance(pair.get("id"), str)
            or not pair["id"].strip()
            or pair["pair"] in mapping
            or pair["id"] in identities
        ):
            raise ValueError("열쇠 쌍 형식을 확인하세요")
        mapping[pair["pair"]] = pair["one"]
        identities.add(pair["id"])
    judgments = {}
    current = None
    for line in sheet.read_text(encoding="utf-8-sig").splitlines():
        if match := re.fullmatch(r"## 짝 ([1-9][0-9]*)\s*", line):
            if current is not None or int(match[1]) in judgments:
                raise ValueError("빠졌거나 중복된 판정이 있습니다")
            current = int(match[1])
        elif line.startswith("판정:"):
            vote = line.removeprefix("판정:").strip()
            if current is None or current not in mapping or vote not in VOTES:
                raise ValueError("판정을 모두 입력하세요")
            judgments[current] = vote
            current = None
    if current is not None or judgments.keys() != mapping.keys():
        raise ValueError("판정과 열쇠의 쌍 번호가 다릅니다")
    result = {"a_better": 0, "same": 0, "b_better": 0}
    for number, vote in judgments.items():
        if vote == "같다":
            result["same"] += 1
        else:
            winner = mapping[number] if vote == "1이 낫다" else {"a": "b", "b": "a"}[mapping[number]]
            result[winner + "_better"] += 1
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    dumping = commands.add_parser("dump")
    dumping.add_argument("--data-dir", required=True, type=Path)
    dumping.add_argument("--kind", choices=("summary", "description", "card_line"), required=True)
    dumping.add_argument("--out", required=True, type=Path)
    making = commands.add_parser("make")
    making.add_argument("--a", required=True, type=Path)
    making.add_argument("--b", required=True, type=Path)
    making.add_argument("--n", default=30, type=int)
    making.add_argument("--seed", default=1, type=int)
    making.add_argument("--out", required=True, type=Path)
    tallying = commands.add_parser("tally")
    tallying.add_argument("--sheet", required=True, type=Path)
    tallying.add_argument("--key", required=True, type=Path)
    args = parser.parse_args()
    try:
        result: dict[str, Any]
        if args.command == "dump":
            result = {"count": dump(args.data_dir, args.kind, args.out)}
        elif args.command == "make":
            result = {"count": make(args.a, args.b, args.n, args.seed, args.out)}
        else:
            result = tally(args.sheet, args.key)
    except Exception:
        print('{"error": 1}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
