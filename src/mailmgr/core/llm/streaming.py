"""JSON 문자열을 조각 경계와 무관하게 읽는 초안 전용 관찰기."""

import json


class AnswerDelta:
    """root.answer 또는 root.args.answer만 읽는다. 원본 JSON 해석/검증은 게이트웨이가 한다."""

    def __init__(self, *, wrapped: bool = False) -> None:
        self.wrapped = wrapped
        self.stack: list[dict[str, object]] = []
        self.string = False
        self.key_string = False
        self.raw = ""
        self.escape = ""
        self.capture = False
        self.high = ""
        self.tool = ""
        self.pending = ""
        self.token = ""

    def feed(self, fragment: str) -> str:
        for char in fragment:
            if not self.string:
                if char == "{":
                    self.stack.append({"key": "", "expect_key": True})
                elif char == "[":
                    self.stack.append({"array": True})
                elif char in "}]":
                    if self.stack:
                        self.stack.pop()
                elif char == "," and self.stack:
                    self.stack[-1]["expect_key"] = "array" not in self.stack[-1]
                elif char == ":" and self.stack:
                    self.stack[-1]["expect_key"] = False
                elif char == '"':
                    self.string = True
                    self.key_string = bool(self.stack and self.stack[-1].get("expect_key"))
                    self.raw = self.token = ""
                    self.capture = bool(
                        not self.key_string
                        and self.stack
                        and self.stack[-1].get("key") == "answer"
                        and (
                            len(self.stack) == 1
                            or (len(self.stack) == 2 and self.stack[0].get("key") == "args")
                        )
                    )
                continue
            if self.escape:
                self.escape += char
                if self.escape == "\\u" or (self.escape.startswith("\\u") and len(self.escape) < 6):
                    continue
                try:
                    decoded = json.loads('"' + self.escape + '"')
                except ValueError:
                    decoded = ""
                self.escape = ""
            elif char == "\\":
                self.escape = char
                continue
            elif char == '"':
                self.string = False
                if self.key_string and self.stack:
                    self.stack[-1]["key"] = self.token
                elif self.stack and len(self.stack) == 1 and self.stack[-1].get("key") == "tool":
                    self.tool = self.token
                self.capture = False
                continue
            else:
                decoded = char
            for value in decoded:
                if 0xD800 <= ord(value) <= 0xDBFF:
                    self.high = value
                    continue
                if self.high:
                    if 0xDC00 <= ord(value) <= 0xDFFF:
                        value = chr(0x10000 + ((ord(self.high) - 0xD800) << 10) + ord(value) - 0xDC00)
                    self.high = ""
                self.token += value
                if self.capture:
                    self.pending += value
        if self.wrapped and self.tool != "submit_answer":
            return ""
        result, self.pending = self.pending, ""
        return result
