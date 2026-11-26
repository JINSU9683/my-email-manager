"""LLM 단계 기본 실행값·기본 연결과 패키지 프롬프트. 누락된 단계는 기본값을 쓴다."""

from importlib.resources import files

from mailmgr.core.llm.config import Endpoint, EndpointKind, StageConfig


def package_prompt(stage: str) -> str:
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
        ("qa_explore", 1024, 45),
        ("qa_verify", 1024, 45),
        ("qa_inquiry", 512, 30),
        ("qa_compact", 1024, 45),
        ("qa_coverage", 512, 30),
    ):
        stages.append(
            StageConfig(
                name,
                "ollama",
                "gemma4:e4b",
                system_prompt=package_prompt(name),
                max_tokens=tokens,
                num_ctx=32768,
                timeout=timeout,
                retries=1,
                thinking=False,
                response_format="json"
                if name in {"qa_semantic_search", "qa_verify", "qa_inquiry", "qa_coverage"}
                else None,
                # 서브 에이전트·판정은 같은 입력에 같은 판단을 내도록 0(P3 개선 2차). 메인은 모델 기본값.
                temperature=None if name == "qa_main" else 0.0,
            )
        )
    return {stage.stage: stage for stage in stages}
