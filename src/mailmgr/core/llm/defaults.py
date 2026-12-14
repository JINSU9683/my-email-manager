"""LLM 단계 기본 실행값·기본 연결과 패키지 프롬프트. 누락된 단계는 기본값을 쓴다."""

from collections.abc import Collection
from dataclasses import replace
from functools import cache
from importlib.resources import files

from mailmgr.core.llm.config import CLI_KINDS, Endpoint, EndpointKind, StageConfig, is_local_ollama

# 아래 이름의 연결이 등록되어 있으면 답변 채점의 기본 모델로 네모트론을 쓴다.
NEMOTRON_ENDPOINT = "nvidia"
NEMOTRON_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
JUDGE_STAGE_NAMES = frozenset({"qa_eval_judge", "qa_eval_judge_external", "qa_eval_judge_backup"})
# 채점은 같은 답에 같은 판정을 내도록 온도 0(2026-12-14 사용자 결정). 온도를 주지 않으면 모델 기본값으로
# 불려 같은 보고서를 다시 채점만 해도 판정 32~38개(약 ±3점)가 바뀌었다(bl1213). CLI 연결에는 보내지 않는다.
JUDGE_TEMPERATURE = 0.0


def prefer_nemotron(default: StageConfig, endpoints: Collection[str]) -> StageConfig:
    """`nvidia` 연결이 있으면 채점 단계의 기본값을 네모트론으로 바꾼다. 저장한 단계 설정이 이보다 앞선다."""
    if default.stage not in JUDGE_STAGE_NAMES or NEMOTRON_ENDPOINT not in endpoints:
        return default
    return replace(
        default,
        endpoint=NEMOTRON_ENDPOINT,
        model=NEMOTRON_MODEL,
        effort=None,
        max_tokens=1024,
        timeout=60,
        temperature=JUDGE_TEMPERATURE,
    )


# 원격 연결(NVIDIA 등)을 쓰는 메인 에이전트의 기본값(2026-11-30 사용자 결정). 11-30 측정 기준선
# (v1.2.0-bl1130, 네모트론)과 같은 값이다. 네모트론은 생각 글도 출력 한도 안에서 세어 2,048이면 잘리고,
# 문맥 32k는 메인 입력을 약 2만 자에서 자른다(문맥만 64k로 늘린 측정: 한도 도달 회당 20.3 → 10.7).
# 로컬 Ollama 기본값(2,048·32,768·생각 끔)은 8GB GPU와, 같은 모델 단계끼리 문맥 길이를 맞춰
# 다시 올리지 않게 하려는 이유로 그대로 둔다. CLI 연결은 토큰·생각 값을 보내지 않아 바꾸지 않는다.
REMOTE_MAIN_TOKENS, REMOTE_MAIN_CONTEXT = 8192, 65536


def for_endpoint(default: StageConfig, endpoint: Endpoint) -> StageConfig:
    """단계가 쓸 연결에 맞춘 기본값. 저장한 단계 설정이 이보다 앞선다."""
    if endpoint.kind in CLI_KINDS or is_local_ollama(endpoint):
        return default
    if default.stage == "qa_main":
        return replace(default, max_tokens=REMOTE_MAIN_TOKENS, num_ctx=REMOTE_MAIN_CONTEXT, thinking=True)
    if default.stage == "thread_card_issues":
        return replace(default, max_tokens=REMOTE_MAIN_TOKENS, num_ctx=REMOTE_MAIN_CONTEXT, thinking=False)
    return default


@cache
def package_prompt(stage: str) -> str:
    # 패키지 안 기본 프롬프트는 실행 중 바뀌지 않는다. 단계 목록 한 번에 수백 번 읽던 것을 한 번으로.
    return files("mailmgr").joinpath("prompts", stage + ".md").read_text(encoding="utf-8")


def default_endpoints() -> tuple[Endpoint, ...]:
    """로컬 `ollama` 외의 기본 연결. 답변 평가의 채점(기본·대체)이 쓴다. 주소 칸은 실행 파일 이름이다."""
    return (
        Endpoint("codex", EndpointKind.CODEX_EXEC, "codex"),
        Endpoint("claude-code", EndpointKind.CLAUDE_CLI, "claude"),
    )


def _external_judge_stage(stage: str, endpoint: str, model: str, effort: str | None) -> StageConfig:
    """외부 채점(`--judge external`)의 기본·대체. 평소 채점과 같은 패키지 프롬프트와 응답 형식을 쓴다."""
    return StageConfig(
        stage,
        endpoint,
        model,
        effort=effort,
        system_prompt=package_prompt("qa_eval_judge"),
        max_tokens=512,
        num_ctx=32768,
        timeout=120,
        retries=1,
        thinking=False,
        response_format="json",
        temperature=JUDGE_TEMPERATURE,
    )


def default_stages() -> dict[str, StageConfig]:
    stages = [
        StageConfig(
            "triage",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("triage"),
            max_tokens=256,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            "image_text",
            "ollama",
            "qwen3-vl:8b-instruct",
            system_prompt=package_prompt("image_text"),
            max_tokens=2048,
            retry_thinking=True,
        ),
        StageConfig(
            "image_summary",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("image_summary"),
            max_tokens=256,
            num_ctx=16384,
            thinking=False,
        ),
        StageConfig(
            "attachment_description",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("attachment_description"),
            max_tokens=2048,
            num_ctx=16384,
            # 생각을 켠 채 쓴다. 끄면 세부(날짜·물량·적용 범위)가 줄었다(2026-11-26 Nemotron 206 → 149자).
        ),
        StageConfig(
            "mail_interpretation",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("mail_interpretation"),
            retry_prompt=package_prompt("mail_interpretation.retry"),
            max_tokens=2048,
            num_ctx=16384,
            retry_thinking=True,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            "signature_fields",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("signature_fields"),
            max_tokens=256,
            num_ctx=4096,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            "person_card",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("person_card"),
            retry_prompt=package_prompt("person_card.retry"),
            max_tokens=2048,
            num_ctx=16384,
            retry_thinking=True,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            "thread_card",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("thread_card"),
            retry_prompt=package_prompt("thread_card.retry"),
            max_tokens=3072,
            num_ctx=16384,
            retry_thinking=True,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            "thread_card_issues",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("thread_card_issues"),
            retry_prompt=package_prompt("thread_card_issues.retry"),
            max_tokens=3072,
            num_ctx=16384,
            retry_thinking=False,
            thinking=False,
            response_format=None,
        ),
        StageConfig(
            "thread_card_detail",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("thread_card_detail"),
            max_tokens=1024,
            num_ctx=16384,
            thinking=False,
        ),
        StageConfig(
            "query_rewrite",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("query_rewrite"),
            max_tokens=256,
            num_ctx=32768,  # 질문 단계와 같게 해 Ollama 재적재를 막는다
            timeout=8,
            retries=0,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            "eval_question",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("eval_question"),
            max_tokens=4096,
            num_ctx=32768,
        ),
        StageConfig(
            "qa_eval_judge",
            "ollama",
            "gemma4:e4b",
            system_prompt=package_prompt("qa_eval_judge"),
            max_tokens=512,
            num_ctx=32768,  # 질문 단계와 같게 해 Ollama 재적재를 막는다
            timeout=30,
            retries=1,
            thinking=False,
            response_format="json",
            temperature=JUDGE_TEMPERATURE,
        ),
        # 외부 채점은 Codex CLI, 막히면 Claude Code CLI(2026-11-18 사용자 결정, 중요한 측정만).
        _external_judge_stage("qa_eval_judge_external", "codex", "gpt-6-luna", "low"),
        _external_judge_stage("qa_eval_judge_backup", "claude-code", "claude-haiku-5-5", None),
        StageConfig(
            "qa_image",
            "ollama",
            "qwen3-vl:8b-instruct",
            system_prompt=package_prompt("qa_image"),
            max_tokens=1024,
            num_ctx=8192,
            timeout=60,
            retries=1,
            thinking=False,
        ),
    ]
    for name, tokens, timeout in (
        ("qa_main", 2048, 60),
        ("qa_semantic_search", 4096, 45),
        ("qa_explore", 2048, 45),
        ("qa_verify", 1024, 45),
        ("qa_inquiry", 512, 30),
        ("qa_compact", 1024, 45),
        ("qa_coverage", 512, 30),
        ("qa_route", 256, 30),
    ):
        stages.append(
            StageConfig(
                name,
                "ollama",
                "gemma4:e4b",
                system_prompt=package_prompt(name),
                # 원문 탐색은 잘린 응답(한 명령에 경로 수십 개)을 같은 입력으로 다시 보내면
                # 또 잘렸다(2026-11-26 v1.2).
                retry_prompt=package_prompt("qa_explore.retry") if name == "qa_explore" else None,
                max_tokens=tokens,
                num_ctx=32768,
                timeout=timeout,
                retries=1,
                thinking=False,
                response_format="json"
                if name in {"qa_semantic_search", "qa_verify", "qa_inquiry", "qa_coverage", "qa_route"}
                else None,
                # 서브 에이전트·판정은 같은 입력에 같은 판단을 내도록 0(P3 개선 2차). 메인은 모델 기본값.
                temperature=None if name == "qa_main" else 0.0,
            )
        )
    return {stage.stage: stage for stage in stages}
