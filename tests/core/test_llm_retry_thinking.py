"""형식 재시도에서만 생각 모드를 켜고 실제 전송 설정을 기록한다."""

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_ollama import ChatOllama

from mailmgr.app.assembly import open_store
from mailmgr.core.llm import (
    Endpoint,
    EndpointKind,
    StageConfig,
    load_stage,
    save_endpoint,
    save_stage,
)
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
        assert gw.invoke(store.writer, "mail_interpretation", []).status == "done"
        params = [json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id")]
        assert [(p["thinking"], p["max_tokens"]) for p in params] == [(False, 256), (True, 2048)]
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (True, 2048)]


def test_stored_retry_thinking_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 저장된 행은 저장 때의 기본값을 굳힌다. 패키지 기본값 변경이 기존 설정에도 닿게 패키지 값을 쓴다.
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), AIMessage("ok")])
    gw.config.set("llm.stages.mail_interpretation.retry_thinking", False)
    assert load_stage(gw.config, "mail_interpretation").retry_thinking is True
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", []).status == "done"
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (True, 2048)]
    save_stage(gw.config, load_stage(gw.config, "mail_interpretation"))
    assert "retry_thinking" not in gw.config.get("llm.stages", {})["mail_interpretation"]


def test_transient_retry_keeps_thinking_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [ConnectionError(), AIMessage("ok")])
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", []).status == "done"
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (False, 256)]


@pytest.mark.parametrize("failure", [ConnectionError(), TooMany("1")])
def test_transport_resend_after_format_retry_uses_original_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), failure, AIMessage("ok")])
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", [], wait_limit=30).status == "done"
        params = [json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id")]
        assert params[-1]["thinking"] is False and params[-1]["max_tokens"] == 256
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (True, 2048), (False, 256)]


def test_unsupported_thinking_keeps_original_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage(""), AIMessage("ok")])
    monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda *_: False)
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "mail_interpretation", []).status == "done"
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (False, 256)]


def test_retry_thinking_default_only_for_interpretation_stages() -> None:
    assert {name for name, st in default_stages().items() if st.retry_thinking} == {
        "mail_interpretation",
        "thread_card",
        "person_card",
        "image_text",
    }


class OpenAIFactory:
    """사내·외부 OpenAI 호환 연결의 가짜 모델. 보낸 단계 설정을 남긴다."""

    def __init__(self, replies: list[AIMessage | Exception]) -> None:
        self.replies = replies
        self.sent: list[StageConfig] = []

    def __call__(self, ep: Any, st: StageConfig, key: Any) -> Any:
        factory = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                factory.sent.append(st)
                value = factory.replies.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value

        return Model(messages=iter([]))


class LengthFinishReasonError(Exception):
    """OpenAI SDK가 출력 한도에서 잘린 응답을 알리는 예외와 같은 이름."""


def external(tmp_path: Path, replies: list[AIMessage | Exception], **stage: Any):
    factory = OpenAIFactory(replies)
    gw = gateway(tmp_path, Clock(), None, factory)
    save_endpoint(
        gw.config,
        Endpoint("nvidia", EndpointKind.OPENAI, "https://integrate.api.nvidia.com/v1"),
    )
    base = load_stage(gw.config, "thread_card")
    save_stage(gw.config, replace(base, endpoint="nvidia", model="nemotron", **stage))
    return gw, factory


@pytest.mark.parametrize(
    ("stage", "first", "retry"),
    [
        ({"thinking": None, "max_tokens": 3072}, (False, 3072), (True, 3072 + 12288)),
        ({"thinking": False, "max_tokens": 3072, "thinking_budget": 3072}, (False, 3072), (True, 6144)),
    ],
)
def test_external_endpoint_thinks_only_on_retry(
    tmp_path: Path, stage: dict[str, Any], first: tuple[bool, int], retry: tuple[bool, int]
) -> None:
    gw, factory = external(tmp_path, [AIMessage("not json"), AIMessage("{}")], **stage)
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "thread_card", [], validate=json.loads)
        assert result.status == "done"
        params = [json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id")]
        assert [p["thinking"] for p in params] == [False, True]
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [first, retry]


def test_external_length_cut_retries_with_thinking(tmp_path: Path) -> None:
    gw, factory = external(tmp_path, [LengthFinishReasonError(), AIMessage("{}")], thinking=False)
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "thread_card", []).status == "done"
    assert [s.thinking for s in factory.sent] == [False, True]


def test_official_openai_and_unflagged_stage_keep_settings(tmp_path: Path) -> None:
    gw, factory = external(tmp_path, [AIMessage("x"), AIMessage("{}")], thinking=None)
    save_endpoint(gw.config, Endpoint("nvidia", EndpointKind.OPENAI, "https://api.openai.com/v1"))
    with closing(open_store(tmp_path)) as store:
        assert gw.invoke(store.writer, "thread_card", [], validate=json.loads).status == "done"
    assert [s.thinking for s in factory.sent] == [None, None]


def test_think_first_enables_thinking_on_first_call_without_shrinking_input_limit(
    tmp_path: Path,
) -> None:
    gw, factory = external(
        tmp_path,
        [AIMessage('{"summary":"요약","relations":[]}')],
        thinking=False,
        max_tokens=2048,
        num_ctx=16384,
    )
    save_stage(
        gw.config,
        replace(
            load_stage(gw.config, "mail_interpretation"),
            endpoint="nvidia",
            model="nemotron",
            thinking=False,
            max_tokens=2048,
            num_ctx=16384,
        ),
    )
    limits: list[int] = []

    def fit(limit: int) -> list[Any]:
        limits.append(limit)
        return []

    with closing(open_store(tmp_path)) as store:
        call = gw.prepare("mail_interpretation", [], fit=fit, think_first=True)
        res = call.run_detached().save(store.writer)
        assert res.status == "done"
        params = [json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id")]
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(True, 2048 + 12288)]
    assert [(p["thinking"], p["max_tokens"]) for p in params] == [(True, 2048 + 12288)]
    from mailmgr.core.llm.gateway import input_limit

    assert limits == [input_limit(load_stage(gw.config, "mail_interpretation"))]


def test_think_first_respects_retry_thinking_off_and_already_thinking_true(tmp_path: Path) -> None:
    gw, factory = external(
        tmp_path,
        [AIMessage("ok"), AIMessage("ok")],
        thinking=False,
        max_tokens=2048,
        num_ctx=16384,
    )
    save_stage(
        gw.config,
        replace(
            load_stage(gw.config, "triage"),
            endpoint="nvidia",
            model="nemotron",
            thinking=False,
            max_tokens=256,
        ),
    )
    save_stage(
        gw.config,
        replace(
            load_stage(gw.config, "mail_interpretation"),
            endpoint="nvidia",
            model="nemotron",
            thinking=True,
            max_tokens=2048,
        ),
    )
    with closing(open_store(tmp_path)) as store:
        # triage는 retry_thinking=False라 think_first=True여도 생각 끔.
        gw.prepare("triage", [], think_first=True).run_detached().save(store.writer)
        # 이미 thinking=True인 단계는 max_tokens를 이중 가산하지 않는다.
        gw.prepare("mail_interpretation", [], think_first=True).run_detached().save(store.writer)
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(False, 256), (True, 2048)]


def test_think_first_on_ollama_checks_model_support(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, factory = prepare(tmp_path, monkeypatch, [AIMessage("ok"), AIMessage("ok")])
    with closing(open_store(tmp_path)) as store:
        gw.prepare("mail_interpretation", [], think_first=True).run_detached().save(store.writer)
        monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda *_: False)
        gw.prepare("mail_interpretation", [], think_first=True).run_detached().save(store.writer)
    assert [(s.thinking, s.max_tokens) for s in factory.sent] == [(True, 2048), (False, 256)]
