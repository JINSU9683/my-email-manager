"""PoC-1: pypff로 PST에서 수집에 필요한 속성을 꺼낼 수 있는지 확인한다.

실행: .venv\\Scripts\\python.exe poc\\poc1_pypff.py <PST 경로> <결과 JSON 경로>

화면에는 집계만 출력한다. 메일 제목 등 표본은 결과 JSON에만 쓰며,
결과 JSON은 메일 내용을 담으므로 저장소 밖(임시 폴더)에 둔다.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import sys

import compressed_rtf
import pypff
from RTFDE.deencapsulate import DeEncapsulator
from striprtf.striprtf import rtf_to_text

# MAPI 속성 태그 (속성 ID)
PR_MESSAGE_CLASS = 0x001A
PR_SUBJECT = 0x0037
PR_CONVERSATION_INDEX = 0x0071
PR_TRANSPORT_HEADERS = 0x007D
PR_BODY = 0x1000
PR_RTF_COMPRESSED = 0x1009
PR_HTML = 0x1013
PR_INTERNET_MESSAGE_ID = 0x1035
PR_INTERNET_REFERENCES = 0x1039
PR_IN_REPLY_TO = 0x1042
PR_SEARCH_KEY = 0x300B
PR_LAST_MODIFICATION_TIME = 0x3008
PR_RECORD_KEY = 0x0FF9
PR_INTERNET_CPID = 0x3FDE
PR_MESSAGE_CODEPAGE = 0x3FFD
PR_ATTACH_METHOD = 0x3705
PR_ATTACH_LONG_FILENAME = 0x3707
PR_ATTACH_MIME_TAG = 0x370E
PR_ATTACH_CONTENT_ID = 0x3712
PR_ATTACHMENT_HIDDEN = 0x7FFE
ATTACH_EMBEDDED_MSG = 5

QUOTE_PATTERNS = {
    "ko_outlook_header": re.compile(r"보낸\s*사람\s*:"),
    "en_outlook_header": re.compile(r"\bFrom\s*:", re.I),
    "original_message": re.compile(r"-{3,}\s*Original Message\s*-{3,}|-{3,}\s*원본 메시지\s*-{3,}", re.I),
    "html_divrplyfwdmsg": re.compile(r'id="?divRplyFwdMsg', re.I),
    "html_border_top_quote": re.compile(r"border-top:\s*solid\s*#?E1E1E1", re.I),
}


def entries(item) -> dict[int, object]:
    """첫 번째 레코드셋의 속성을 {속성 ID: record_entry}로 돌려준다."""
    result: dict[int, object] = {}
    if item.number_of_record_sets == 0:
        return result
    for entry in item.get_record_set(0).entries:
        result.setdefault(entry.entry_type, entry)
    return result


def as_bytes(props, tag) -> bytes | None:
    e = props.get(tag)
    return None if e is None else e.data


def as_str(props, tag) -> str | None:
    e = props.get(tag)
    if e is None:
        return None
    try:
        return e.data_as_string
    except Exception:  # noqa: BLE001 - PoC: 형식 불일치는 기록만 한다
        return None


def as_int(props, tag) -> int | None:
    e = props.get(tag)
    if e is None:
        return None
    try:
        return e.data_as_integer
    except Exception:  # noqa: BLE001
        return None


def rtf_result(raw: bytes | None) -> tuple[dict, str]:
    """압축 RTF를 풀어 캡슐화 HTML·텍스트는 RTFDE로, 순수 RTF는 striprtf(cp949)로 꺼낸다."""
    if not raw:
        return {"present": False}, ""
    out: dict = {"present": True}
    try:
        rtf = compressed_rtf.decompress(raw)
    except Exception as exc:  # noqa: BLE001
        return {**out, "decompress_error": type(exc).__name__}, ""
    head = rtf[:400]
    if b"\\fromhtml" in head:
        out["kind"] = "fromhtml"
    elif b"\\fromtext" in head:
        out["kind"] = "fromtext"
    else:
        out["kind"] = "pure"
    out["has_pict"] = b"\\pict" in rtf
    text = ""
    try:
        if out["kind"] == "pure":
            # 순수 RTF의 \'hh 이스케이프는 \ansicpg 코드 페이지(한국어 949) 바이트다.
            text = rtf_to_text(rtf.decode("ascii", errors="replace"), encoding="cp949")
            out["converted"] = "striprtf"
        else:
            de = DeEncapsulator(rtf)
            de.deencapsulate()
            content = de.html if out["kind"] == "fromhtml" else de.text
            text = content.decode("utf-8") if isinstance(content, bytes) else content
            out["converted"] = "rtfde"
    except Exception as exc:  # noqa: BLE001
        out["convert_error"] = type(exc).__name__
    out["hangul"] = any("가" <= ch <= "힣" for ch in text)
    out["replacement_chars"] = text.count("�")
    return out, text


def header_value(headers: str | None, name: str) -> str | None:
    if not headers:
        return None
    m = re.search(rf"^{name}:\s*(.+(?:\r?\n[ \t].+)*)", headers, re.I | re.M)
    return m.group(1).strip() if m else None


def inspect_message(msg, folder: str, depth: int = 0) -> dict:
    props = entries(msg)
    html = as_bytes(props, PR_HTML)
    plain = as_str(props, PR_BODY)
    headers = as_str(props, PR_TRANSPORT_HEADERS)
    search_key = as_bytes(props, PR_SEARCH_KEY)
    conv_index = as_bytes(props, PR_CONVERSATION_INDEX)

    html_text = None
    if html:
        cpid = as_int(props, PR_INTERNET_CPID)
        html_text = html.decode("cp949" if cpid in (949, 51949) else "utf-8", errors="replace")
    rtf_info, rtf_text = rtf_result(as_bytes(props, PR_RTF_COMPRESSED))
    body_for_quotes = html_text or rtf_text or plain or ""

    attachments = []
    for att in msg.attachments:
        ap = entries(att)
        method = as_int(ap, PR_ATTACH_METHOD)
        info = {
            "method": method,
            "name": as_str(ap, PR_ATTACH_LONG_FILENAME),
            "mime": as_str(ap, PR_ATTACH_MIME_TAG),
            "content_id": as_str(ap, PR_ATTACH_CONTENT_ID),
            "hidden": bool(as_int(ap, PR_ATTACHMENT_HIDDEN)),
            "size": att.size,
        }
        if method == ATTACH_EMBEDDED_MSG:
            # 임베디드 msg는 첨부의 하위 항목으로 노출되는지 확인한다.
            info["sub_items"] = att.number_of_sub_items
            if att.number_of_sub_items:
                sub = att.get_sub_item(0)
                info["embedded"] = inspect_message(sub, folder, depth + 1)
        else:
            try:
                data = att.read_buffer(att.size) if att.size else b""
                info["sha256"] = hashlib.sha256(data).hexdigest()[:16]
                info["read_ok"] = len(data) == att.size
            except Exception as exc:  # noqa: BLE001
                info["read_error"] = type(exc).__name__
        attachments.append(info)

    cids_in_html = set(re.findall(r'cid:([^"\'>\s]+)', body_for_quotes, re.I))

    return {
        "folder": folder,
        "nid": msg.identifier,
        "depth": depth,
        "message_class": as_str(props, PR_MESSAGE_CLASS),
        "subject": msg.subject,
        "has_search_key": bool(search_key),
        "search_key": search_key.hex() if search_key else None,
        "record_key": (as_bytes(props, PR_RECORD_KEY) or b"").hex() or None,
        "internet_message_id": as_str(props, PR_INTERNET_MESSAGE_ID),
        "header_message_id": header_value(headers, "Message-ID"),
        "in_reply_to": as_str(props, PR_IN_REPLY_TO) or header_value(headers, "In-Reply-To"),
        "references": as_str(props, PR_INTERNET_REFERENCES) or header_value(headers, "References"),
        "has_transport_headers": bool(headers),
        "header_charset": (re.findall(r'charset="?([\w.-]+)', headers or "", re.I) or [None])[0],
        "conversation_index_len": len(conv_index) if conv_index else 0,
        "conversation_index": conv_index.hex() if conv_index else None,
        "conversation_topic": msg.conversation_topic,
        "last_modification_time": str(props[PR_LAST_MODIFICATION_TIME].data_as_datetime)
        if PR_LAST_MODIFICATION_TIME in props
        else None,
        "internet_cpid": as_int(props, PR_INTERNET_CPID),
        "message_codepage": as_int(props, PR_MESSAGE_CODEPAGE),
        "has_html": bool(html),
        "has_plain": bool(plain),
        "rtf": rtf_info,
        "html_replacement_chars": (html_text or "").count("\ufffd"),
        "quote_markers": [k for k, p in QUOTE_PATTERNS.items() if p.search(body_for_quotes)],
        "cid_refs": len(cids_in_html),
        "attachments": attachments,
    }


def walk(folder, path: str, out: list[dict]) -> None:
    for i in range(folder.number_of_sub_messages):
        msg = folder.get_sub_message(i)
        try:
            out.append(inspect_message(msg, path))
        except Exception as exc:  # noqa: BLE001 - 실패 메일 격리 동작을 미리 본다
            out.append({"folder": path, "nid": msg.identifier, "error": repr(exc)})
    for sub in folder.sub_folders:
        walk(sub, f"{path}/{sub.name}", out)


def body_kind(m: dict) -> str:
    """인용 머리글 판정에 쓴 본문의 출처."""
    return "html" if m["has_html"] else m["rtf"].get("kind", "none")


def thread_linkage(top: list[dict]) -> dict:
    """In-Reply-To로 찾은 부모와 Conversation Index·제목이 일치하는지 센다."""
    by_id = {m["internet_message_id"]: m for m in top if m["internet_message_id"]}
    result = collections.Counter()
    for m in top:
        parent = by_id.get((m["in_reply_to"] or "").strip())
        if not m["in_reply_to"]:
            result["no_in_reply_to"] += 1
        elif parent is None:
            result["parent_not_found"] += 1
        else:
            result["parent_found"] += 1
            result["index_prefix_of_parent"] += (m["conversation_index"] or "").startswith(
                parent["conversation_index"] or "-"
            )
            result["topic_differs"] += m["conversation_topic"] != parent["conversation_topic"]
    return dict(result)


def summarize(msgs: list[dict]) -> dict:
    top = [m for m in msgs if "error" not in m]
    all_items = list(top)
    for m in top:
        for a in m["attachments"]:
            if "embedded" in a:
                all_items.append(a["embedded"])

    c = collections.Counter
    sk = c(m["search_key"] for m in top if m["search_key"])
    mid = c(m["internet_message_id"] for m in top if m["internet_message_id"])
    atts = [a for m in top for a in m["attachments"]]
    by_folder = collections.defaultdict(lambda: c())
    for m in top:
        f = by_folder[m["folder"]]
        f["total"] += 1
        f["internet_message_id"] += bool(m["internet_message_id"])
        f["transport_headers"] += bool(m["has_transport_headers"])
        f["in_reply_to"] += bool(m["in_reply_to"])

    return {
        "messages": len(msgs),
        "errors": len(msgs) - len(top),
        "message_class": dict(c(m["message_class"] for m in top)),
        "by_folder": {k: dict(v) for k, v in by_folder.items()},
        "search_key": {
            "present": sum(m["has_search_key"] for m in top),
            "len": dict(c(len(m["search_key"]) // 2 for m in top if m["search_key"])),
            "duplicated_keys": sum(1 for v in sk.values() if v > 1),
        },
        "record_key_present": sum(bool(m["record_key"]) for m in top),
        "internet_message_id": {
            "present": sum(bool(m["internet_message_id"]) for m in top),
            "matches_header": sum(
                m["internet_message_id"] == m["header_message_id"]
                for m in top
                if m["header_message_id"]
            ),
            "duplicated_ids": sum(1 for v in mid.values() if v > 1),
        },
        "in_reply_to_present": sum(bool(m["in_reply_to"]) for m in top),
        "references_present": sum(bool(m["references"]) for m in top),
        "conversation_index": {
            "present": sum(m["conversation_index_len"] > 0 for m in top),
            "len": dict(c(m["conversation_index_len"] for m in top)),
            "header_22_groups": len({(m["conversation_index"] or "")[:44] for m in top if m["conversation_index"]}),
        },
        "thread_linkage": thread_linkage(top),
        "last_modification_time_present": sum(bool(m["last_modification_time"]) for m in top),
        "internet_cpid": dict(c(m["internet_cpid"] for m in top)),
        "header_charset": dict(c(m["header_charset"] for m in top)),
        "body": {
            "html": sum(m["has_html"] for m in top),
            "plain": sum(m["has_plain"] for m in top),
            "rtf": sum(m["rtf"]["present"] for m in top),
            "rtf_only": sum(m["rtf"]["present"] and not m["has_html"] for m in top),
            "rtf_kind": dict(c(m["rtf"].get("kind") for m in top if m["rtf"]["present"])),
            "rtf_converted": dict(c(m["rtf"].get("converted") for m in top if m["rtf"]["present"])),
            "rtf_errors": sum(bool(m["rtf"].get("decompress_error") or m["rtf"].get("convert_error")) for m in top),
            "rtf_hangul": sum(bool(m["rtf"].get("hangul")) for m in top),
            "rtf_with_replacement_chars": sum(bool(m["rtf"].get("replacement_chars")) for m in top),
            "pure_rtf_with_pict": sum(m["rtf"].get("kind") == "pure" and m["rtf"]["has_pict"] for m in top),
            "pure_rtf_pict_without_attachments": sum(
                m["rtf"].get("kind") == "pure" and m["rtf"]["has_pict"] and not m["attachments"] for m in top
            ),
            "html_with_replacement_chars": sum(m["html_replacement_chars"] > 0 for m in top),
        },
        "quote_markers_by_body": {
            kind: dict(c(q for m in top if body_kind(m) == kind for q in m["quote_markers"]))
            for kind in ("html", "fromhtml", "pure")
        },
        "body_with_cid_refs": sum(m["cid_refs"] > 0 for m in top),
        "attachments": {
            "total": len(atts),
            "method": dict(c(a["method"] for a in atts)),
            "with_content_id": sum(bool(a["content_id"]) for a in atts),
            "hidden": sum(a["hidden"] for a in atts),
            "mime": dict(c(a["mime"] for a in atts).most_common(12)),
            "read_errors": sum("read_error" in a for a in atts),
            "repeated_hash": sum(1 for v in c(a.get("sha256") for a in atts if a.get("sha256")).values() if v > 1),
            "embedded_msg": sum(a["method"] == ATTACH_EMBEDDED_MSG for a in atts),
            "embedded_parsed": sum("embedded" in a for a in atts),
        },
        "embedded_items_total": len(all_items) - len(top),
    }


def main() -> None:
    pst_path, out_path = sys.argv[1], sys.argv[2]
    f = pypff.file()
    # libpff는 \\?\ 접두 경로를 쓰므로 '/'가 섞이면 열지 못한다. 절대 경로로 정규화한다.
    f.open(os.path.abspath(pst_path))
    try:
        print("ascii_codepage:", f.ascii_codepage, "encryption:", f.encryption_type)
        msgs: list[dict] = []
        walk(f.root_folder, "", msgs)
    finally:
        f.close()
    summary = summarize(msgs)
    with open(out_path, "w", encoding="utf-8") as fp:
        json.dump({"summary": summary, "messages": msgs}, fp, ensure_ascii=False, indent=1, default=str)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
