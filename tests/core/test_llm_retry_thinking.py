"""형식 재시도에서만 생각 모드를 켜고 실제 전송 설정을 기록한다."""

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from langchain_ollama import ChatOllama

from mailmgr.app.assembly import open_store
from mailmgr.core.llm import DataClass, StageConfig, load_stage, save_stage
from mailmgr.core.llm.defaults import default_stages

from .test_llm_rate_limit import Clock, TooMany, gateway


class ThinkingFactory:
    def __init__(self, replies: list[AIMessage | Exception]) -> None:
        self.replies = replies
        self.sent: list[StageConfig] = []

    def __call__(self, ep: Any, st: StageConfig, key: Any) -> ChatOllama:
        factory = self

        class Model(ChatOllama):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                factory.sent.append(st)
                value = factory.replies.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value

        return Model(model=st.model, reasoning=st.thinking, num_predict=st.max_tokens)


def prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[AIMessage | Exception]):
    monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda *_: True)
    factory = ThinkingFactory(replies)
    gw = gateway(tmp_path, Clock(), None, factory)
    save_stage(
        gw.config,
        replace(load_stage(gw.config, "mail_interpretation"), thinking=False, max_tokens=256),
    )
    return gw, factory


def test_format_failure_retry_turns_thinking_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), AIMessage("ok")])
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", [], DataClass.PUBLIC).status == "done"
        params = [json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id")]
        assert [(p["thinking"], p["max_tokens"]) for p in params] == [(False, 256), (True, 2048)]
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (True, 2048)]


def test_retry_thinking_off_keeps_original_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), AIMessage("ok")])
    save_stage(gw.config, replace(load_stage(gw.config, "mail_interpretation"), retry_thinking=False))
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", [], DataClass.PUBLIC).status == "done"
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (False, 256)]


def test_transient_retry_keeps_thinking_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [ConnectionError(), AIMessage("ok")])
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", [], DataClass.PUBLIC).status == "done"
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (False, 256)]


@pytest.mark.parametrize("failure", [ConnectionError(), TooMany("1")])
def test_transport_resend_after_format_retry_uses_original_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), failure, AIMessage("ok")])
    with closing(open_store(tmp_path)) as store:
        assert (
            gw.invoke(store.writer, "mail_interpretation", [], DataClass.PUBLIC, wait_limit=30).status
            == "done"
        )
        params = [json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id")]
        assert params[-1]["thinking"] is False and params[-1]["max_tokens"] == 256
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (True, 2048), (False, 256)]


def test_unsupported_thinking_keeps_original_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), AIMessage("ok")])
    monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda *_: False)
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", [], DataClass.PUBLIC).status == "done"
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (False, 256)]


def test_retry_thinking_default_only_for_interpretation_stages() -> None:
    assert {name for name, st in default_stages().items() if st.retry_thinking} == {
        "mail_interpretation",
        "attachment_description",
    }
