"""명령줄 진입점.

- `mailmgr serve`: 로컬 웹 서버
- `mailmgr llm set-key|delete-key <이름>`: endpoint API 키를 Windows 자격 증명 관리자에 저장·삭제
- `mailmgr llm test`: endpoint 연결 시험(메일 내용 없는 짧은 요청만 보낸다).
  개발 PC에서는 `--key-env`로 환경 변수의 키를 쓸 수 있다(SECURITY.md 예외)

작업 스케줄러는 `mailmgr run hourly|nightly`와 `mailmgr notify`를 부른다.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import io
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import replace
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn

from mailmgr.app.config import BIND_HOST, Settings
from mailmgr.app.reset import RESTART_EXIT
from mailmgr.app.server import create_app
from mailmgr.core.llm import (
    CredentialStore,
    Endpoint,
    EndpointKind,
    EnvCredentialStore,
    LlmGateway,
    WindowsCredentialStore,
)
from mailmgr.core.llm.config import CLI_KINDS, GEMINI_BASE_URL, list_endpoints, list_stages

if TYPE_CHECKING:
    from fastapi import FastAPI

    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.config import ConfigStore
    from mailmgr.features.qa.adaptive_lanes import AdaptiveLanes
    from mailmgr.features.qa.evaluation import AnswerLanes

SEARCH_WARMUP_WAIT_S = 120
_MAX_ENDPOINT_LANES = 16
_ENDPOINT_LANE_COUNTS = frozenset(str(count) for count in range(1, _MAX_ENDPOINT_LANES + 1))
_BENCH_ALIASES = {"bench-reader": "bench-explore", "bench-evidence": "bench-semantic-search"}
_QA_ENDPOINTS_HELP = (
    f'평가 연결 이름·패턴(쉼표 구분). :N으로 연결별 칸 수 1~{_MAX_ENDPOINT_LANES} 지정(예: "nvidia:9")'
)


def _tolerant_console() -> None:
    """콘솔·파이프 인코딩(예: cp949)에 없는 글자는 바꿔 찍는다. 출력 글자 하나로 명령이 죽지 않게 한다."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and stream.errors == "strict":
            stream.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> None:
    _tolerant_console()
    parser = argparse.ArgumentParser(prog="mailmgr")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="로컬 웹 서버 실행(127.0.0.1 전용)")
    serve.add_argument("--port", type=int, help="포트(기본 8765)")
    serve.add_argument("--dev", action="store_true", help="Vite 개발 서버(5173)의 Origin 허용")
    serve.add_argument("--data-dir", type=Path, help="데이터 폴더")
    run = sub.add_parser("run", help="정기 수집·야간 처리·지금 동기화")
    run.add_argument("kind", choices=["hourly", "nightly", "sync"])
    run.add_argument("--data-dir", type=Path, help="데이터 폴더")
    ingest_parser = sub.add_parser("ingest", help="가져오기(적재) 평가")
    ingest = ingest_parser.add_subparsers(dest="ingest_cmd", required=True)
    ingest_eval = ingest.add_parser("eval", help="배포본의 적재 정답으로 정규화 결과를 항목별로 측정")
    ingest_eval.add_argument("--data-dir", type=Path, required=True, help="그 배포본을 가져온 데이터 폴더")
    ingest_eval.add_argument("--release", type=Path, required=True, help="배포본 폴더(ingest_gold_v2·v3)")
    ingest_eval.add_argument("--report", type=Path, help="보고서 JSON(번호와 틀린 모양만)")
    ingest_eval.add_argument("--base", type=Path, help="비교할 기준 보고서 JSON")
    search = sub.add_parser("search", help="검색 품질 평가").add_subparsers(dest="search_cmd", required=True)
    search_eval = search.add_parser("eval", help="평가 세트로 검색 지표 측정")
    search_eval.add_argument("--data-dir", type=Path, help="데이터 폴더")
    search_eval.add_argument("--import-sample", type=Path, help="검색 평가 세트를 가져올 샘플 배포본")
    search_eval.add_argument(
        "--qa-file", type=Path, action="append", help="QA 문항 JSON 파일(여러 번 지정 가능)"
    )
    search_eval.add_argument("--mode", choices=["hybrid", "keyword", "vector"], default="hybrid")
    search_eval.add_argument("--rewrite", action="store_true", help="질의 변환 사용")
    search_eval.add_argument("--rerank", action="store_true", help="리랭커 사용")
    search_eval.add_argument("--json", type=Path, help="숫자와 문항별 결과를 저장할 JSON 파일")
    search_eval.add_argument("--config-dir", type=Path, help="설정 폴더")
    qa = sub.add_parser("qa", help="질문 답변 평가").add_subparsers(dest="qa_cmd", required=True)
    evaluate = qa.add_parser("eval", help="평가 세트로 답변 품질 측정")
    evaluate.add_argument("--data-dir", type=Path, help="데이터 폴더")
    evaluate.add_argument(
        "--qa-file", type=Path, action="append", default=[], help="QA 문항 JSON 파일(생략하면 검색 평가 세트)"
    )
    evaluate.add_argument("--followups", type=Path, help="이어 묻기 문항 JSON 파일")
    evaluate.add_argument(
        "--today",
        help="기준 시각(ISO 8601). 생략하면 문항 파일 옆 manifest.json의 reference_now, 없으면 PC 시각",
    )
    evaluate.add_argument(
        "--at", choices=["base", "final"], default="final", help="시점 짝 문항에서 읽을 정답 쪽"
    )
    evaluate.add_argument("--sample", type=int, help="유형별 균등 표본 수")
    evaluate.add_argument("--seed", type=int, default=1, help="표본 추출 시드(기본 1)")
    evaluate.add_argument("--repeat", type=int, default=1, help="같은 문항 반복 횟수(기본 1)")
    evaluate.add_argument("--report", type=Path, help="질문·답변을 담는 JSONL 보고서")
    evaluate.add_argument("--resume", action="store_true", help="보고서에 있는 문항 건너뛰기")
    evaluate.add_argument(
        "--judge",
        choices=["local", "external"],
        default="local",
        help="채점 방식: local(평소, qa_eval_judge) 또는 external(중요한 측정, Codex CLI·대체 Claude Code)",
    )
    evaluate.add_argument(
        "--rejudge",
        type=Path,
        action="append",
        default=[],
        help="답을 다시 받지 않고 지금 채점으로 다시 채점할 보고서(여러 번 지정 가능, 결과 *.rejudged.jsonl)",
    )
    evaluate.add_argument(
        "--endpoints",
        help=_QA_ENDPOINTS_HELP,
    )
    track = qa.add_parser("track", help="끝난 답변 평가 보고서를 문항별로 묶어 비교(다시 채점 없음)")
    for option, text in (
        ("--report", "묶을 보고서(여러 번, * 펼침)"),
        ("--base", "비교 기준 묶음의 보고서(여러 번, * 펼침)"),
        ("--new", "비교할 새 묶음의 보고서(여러 번, * 펼침)"),
    ):
        track.add_argument(option, action="append", default=[], help=text)
    track.add_argument("--json", type=Path, help="문항별 결과를 저장할 JSON 파일(번호·유형·숫자만)")
    bench_explore = qa.add_parser("bench-explore", help="읽기·탐색이 보고한 근거의 품질 측정")
    bench_semantic_search = qa.add_parser(
        "bench-semantic-search", help="근거 찾기의 검색·채점·등록 단계 측정"
    )
    for bench in (bench_explore, bench_semantic_search):
        bench.add_argument("--data-dir", type=Path, help="데이터 폴더")
        bench.add_argument("--qa-file", type=Path, action="append", help="QA 문항 JSON 파일(탐색 시 필수)")
        bench.add_argument("--select", type=Path, help="한 줄에 문항 번호 하나를 적은 목록")
        if bench is bench_explore:
            bench.add_argument("--mode", choices=["bare", "hint"], help="시작 메일 제공 방식(탐색 시 필수)")
        else:
            bench.add_argument(
                "--conditions-from",
                type=Path,
                action="append",
                help="첫 검색 조건을 가져올 질문 평가 JSONL 보고서(여러 번 지정 가능)",
            )
            bench.add_argument("--with-explore", action="store_true", help="마지막 읽기·탐색 단계도 실행")
        bench.add_argument("--repeat", type=int, help="같은 문항 반복 횟수(기본 1)")
        bench.add_argument("--report", type=Path, help="문항별 결과를 담는 JSONL 보고서(탐색 시 필수)")
        bench.add_argument("--resume", action="store_true", help="보고서에서 이어서 실행")
        bench.add_argument("--judge", choices=["local", "external"], default="local", help="채점 방식")
        bench.add_argument(
            "--rejudge",
            type=Path,
            action="append",
            help="탐색 없이 다시 채점할 JSONL 보고서(여러 번 지정 가능)",
        )
        if bench is bench_explore:
            bench.add_argument(
                "--reader-steps",
                dest="explore_steps",
                type=int,
                help="읽기·탐색 호출 상한(1~50, 기본은 그 판의 값). 판 사이 상한을 맞출 때",
            )
        bench.add_argument(
            "--endpoints",
            help=_QA_ENDPOINTS_HELP,
        )

    bench_compact = qa.add_parser("bench-compact", help="대화 압축 시나리오 실험(요약 품질·탐침 정답)")
    bench_compact.add_argument("--data-dir", type=Path, help="데이터 폴더")
    bench_compact.add_argument(
        "--scenarios",
        type=Path,
        action="append",
        default=[],
        help="압축 시나리오 JSON 파일(여러 번 지정 가능)",
    )
    bench_compact.add_argument("--report", type=Path, help="시나리오별 결과를 담는 JSONL 보고서")
    bench_compact.add_argument("--resume", action="store_true", help="보고서에서 이어서 실행")
    bench_compact.add_argument("--repeat", type=int, default=1, help="같은 시나리오 반복 횟수(기본 1)")
    bench_compact.add_argument(
        "--prompt",
        type=Path,
        help="바꿔 끼울 메인 모델 요약 지시 파일(qa_main.compact.md 대신, 파일은 쓰지 않음)",
    )
    bench_compact.add_argument(
        "--no-compact", action="store_true", help="자동·수동 압축 없이 같은 대화(창 안에 드는 시나리오만)"
    )
    bench_compact.add_argument(
        "--today", help="기준 시각(ISO 8601). 생략하면 시나리오 파일 옆 manifest.json의 reference_now"
    )
    bench_compact.add_argument("--judge", choices=["local", "external"], default="local", help="채점 방식")
    bench_compact.add_argument(
        "--rejudge",
        type=Path,
        action="append",
        default=[],
        help="답을 다시 받지 않고 탐침만 다시 채점할 보고서(--scenarios 필요, 결과 *.rejudged-*.jsonl)",
    )
    bench_compact.add_argument("--endpoints", help=_QA_ENDPOINTS_HELP)
    llm = sub.add_parser("llm", help="LLM endpoint 키 관리와 연결 시험").add_subparsers(
        dest="llm_cmd", required=True
    )
    set_key = llm.add_parser("set-key", help="API 키 저장(입력은 화면에 보이지 않는다)")
    set_key.add_argument("name", help="자격 증명 이름(예: deepseek)")
    del_key = llm.add_parser("delete-key", help="API 키 삭제")
    del_key.add_argument("name")
    test = llm.add_parser("test", help="연결 시험")
    test.add_argument("--kind", choices=[k.value for k in EndpointKind], required=True)
    test.add_argument(
        "--base-url",
        help="endpoint 주소. codex_exec·claude_cli는 실행 파일 이름(기본 codex·claude), gemini는 생략 가능",
    )
    test.add_argument("--model", required=True)
    key = test.add_mutually_exclusive_group()
    key.add_argument("--credential", help="set-key로 저장한 자격 증명 이름")
    key.add_argument("--key-env", help="키가 든 환경 변수 이름(개발 PC 시험 전용, 예: DEEPSEEK_API_KEY)")
    test.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    notify = sub.add_parser("notify", help="아침 알림: 오늘의 판단 요청을 고르고 Windows 알림을 띄운다")
    notify.add_argument("--data-dir", type=Path, help="데이터 폴더")
    debug = sub.add_parser("debug", help="복원 메일을 화면에서만 진단").add_subparsers(
        dest="debug_cmd", required=True
    )
    restored = debug.add_parser("restored", help="원 인용 조각과 읽은 머리글 출력")
    restored.add_argument("mail_id", type=int)
    restored.add_argument("--data-dir", type=Path, help="데이터 폴더")
    snapshot = debug.add_parser("quote-snapshot", help="저장된 원본을 지금 파서로 읽은 인용 조각 요약 쓰기")
    snapshot.add_argument("--data-dir", type=Path, help="데이터 폴더")
    snapshot.add_argument("--out", type=Path, required=True, help="요약 파일(JSONL)")
    snapshot.add_argument("--with-text", action="store_true", help="글·머리 값도 남기기(합성 자료 검토용)")
    quote_diff = debug.add_parser("quote-diff", help="두 인용 조각 요약 비교")
    quote_diff.add_argument("base", type=Path, help="기준 요약")
    quote_diff.add_argument("new", type=Path, help="새 요약")
    quote_diff.add_argument("--json", type=Path, help="비교 결과 파일")
    quote_diff.add_argument("--show", type=int, default=20, help="모양마다 보일 메일 키 수")
    issue_card = debug.add_parser("issue-card", help="고른 스레드 하나를 이슈 단위 카드로 만들기(조정 기간)")
    issue_card.add_argument("--thread", type=int, required=True, help="대상 스레드 번호")
    issue_card.add_argument("--data-dir", type=Path, help="데이터 폴더")
    issue_card.add_argument("--reset", action="store_true", help="기존 카드를 지우고 처음부터 다시 쌓기")
    issue_card.add_argument("--batches", type=int, help="이번 실행에서 처리할 최대 묶음 수")
    issue_card.add_argument("--endpoints", help=_QA_ENDPOINTS_HELP)
    issue_card.add_argument("--trace", type=Path, help="묶음별 실행 기록 파일(JSONL, 저장소 밖 경로만 허용)")
    repair = sub.add_parser("repair", help="기존 자료 보정").add_subparsers(dest="repair_cmd", required=True)
    subjects = repair.add_parser("restored-subjects", help="재정규화 없이 복원 메일 제목 보정")
    subjects.add_argument("--data-dir", type=Path, help="데이터 폴더")
    redecode = repair.add_parser("redecode", help="저장된 원본에서 깨진 메일 속성 보정")
    redecode.add_argument("--data-dir", type=Path, help="데이터 폴더")
    redecode.add_argument("--dry-run", action="store_true", help="변경 건수와 예시만 보기")
    images = repair.add_parser("reinterpret-images", help="기존 이미지 해석·요약·색인·OKF 문서 다시 만들기")
    images.add_argument("--data-dir", type=Path, help="데이터 폴더")
    images.add_argument(
        "--endpoints", help=f"이미지 해석 연결 이름 또는 패턴, 선택적으로 :칸 수(1~{_MAX_ENDPOINT_LANES})"
    )
    for command_parser in (
        parser,
        serve,
        run,
        set_key,
        del_key,
        test,
        notify,
        restored,
        snapshot,
        issue_card,
        subjects,
        redecode,
        images,
        evaluate,
        bench_explore,
        bench_semantic_search,
        bench_compact,
    ):
        command_parser.add_argument("--config-dir", type=Path, help="설정 폴더")
    # 공통 옵션은 명령 앞뒤와 하위 명령 뒤에서 모두 받는다.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config-dir", type=Path, help="설정 폴더")
    common_args, remaining = common.parse_known_args(sys.argv[1:] if argv is None else argv)
    legacy_bench = None
    if len(remaining) >= 2 and remaining[0] == "qa" and remaining[1] in _BENCH_ALIASES:
        legacy_bench = remaining[1]
        remaining[1] = _BENCH_ALIASES[legacy_bench]
    args = parser.parse_args(remaining)
    if common_args.config_dir:
        os.environ["MAILMGR_CONFIG_DIR"] = str(common_args.config_dir.resolve())

    if args.command == "ingest":
        from mailmgr.app.ingest_eval_cli import ingest_eval_command

        if code := ingest_eval_command(args.data_dir, args.release, args.report, args.base):
            sys.exit(code)
        return

    if args.command == "search":
        code = _search_eval(args)
        if code:
            sys.exit(code)
        return

    if args.command == "qa" and args.qa_cmd == "track":
        if bool(args.report) == bool(args.base or args.new) or (
            not args.report and not (args.base and args.new)
        ):
            track.error("--report만 주거나 --base와 --new를 함께 주세요")
        from mailmgr.app.qa_track_cli import track_command

        if code := track_command(args.report, args.base, args.new, args.json):
            sys.exit(code)
        return

    if args.command == "qa" and args.qa_cmd == "bench-compact":
        if not args.scenarios:
            bench_compact.error("--scenarios 옵션을 지정하세요")
        if not args.rejudge and args.report is None:
            bench_compact.error("실행하려면 --report 옵션을 지정하세요")
        if code := _qa_bench_compact(args):
            sys.exit(code)
        return

    if args.command == "qa":
        benches = {"bench-explore": bench_explore, "bench-semantic-search": bench_semantic_search}
        bench_parser = benches.get(args.qa_cmd)
        if bench_parser is not None and not args.rejudge:
            required = [("--qa-file", args.qa_file)]
            if args.qa_cmd == "bench-explore":
                required.append(("--mode", args.mode))
            required.append(("--report", args.report))
            missing = [option for option, value in required if value is None]
            if missing:
                bench_parser.error(f"탐색하려면 {', '.join(missing)} 옵션을 지정하세요")
        if legacy_bench is not None:
            print(f"mailmgr qa {legacy_bench} 대신 mailmgr qa {args.qa_cmd}를 쓰세요.", file=sys.stderr)
        code = _qa_bench(args) if bench_parser is not None else _qa_eval(args)
        if code:
            sys.exit(code)
        return

    if args.command == "repair" and args.repair_cmd == "reinterpret-images":
        from mailmgr.app.image_repair_cli import reinterpret_images_command

        settings = Settings.from_env()
        if args.data_dir:
            settings = replace(settings, data_dir=args.data_dir.resolve())
        if code := reinterpret_images_command(settings, args.endpoints):
            sys.exit(code)
        return

    if args.command == "repair" and args.repair_cmd == "redecode":
        from mailmgr.app.redecode_cli import redecode_command

        directory = args.data_dir.resolve() if args.data_dir else Settings.from_env().data_dir
        if code := redecode_command(directory, dry_run=args.dry_run):
            sys.exit(code)
        return

    if args.command == "debug" and args.debug_cmd == "issue-card":
        from mailmgr.app.issue_card_cli import issue_card_command

        settings = Settings.from_env()
        if args.data_dir:
            settings = replace(settings, data_dir=args.data_dir.resolve())
        if args.config_dir:
            settings = replace(settings, config_dir=args.config_dir.resolve())
        if code := issue_card_command(
            settings,
            thread_id=args.thread,
            reset=args.reset,
            max_batches=args.batches,
            endpoints=args.endpoints,
            trace_path=args.trace,
        ):
            sys.exit(code)
        return

    if args.command == "debug" and args.debug_cmd in {"quote-snapshot", "quote-diff"}:
        from mailmgr.app.quote_snapshot_cli import diff_command, snapshot_command

        if args.debug_cmd == "quote-diff":
            code = diff_command(args.base, args.new, report=args.json, show=args.show)
        else:
            directory = args.data_dir.resolve() if args.data_dir else Settings.from_env().data_dir
            code = snapshot_command(directory, args.out, with_text=args.with_text)
        if code:
            sys.exit(code)
        return

    if args.command in {"debug", "repair"}:
        from mailmgr.app.restored_cli import restored_command

        directory = args.data_dir.resolve() if args.data_dir else Settings.from_env().data_dir
        code = restored_command(directory, args.mail_id if args.command == "debug" else None)
        if code:
            sys.exit(code)
        return

    if args.command in {"run", "notify"}:
        from mailmgr.app.build.run_cli import run_once

        settings = Settings.from_env()
        if args.data_dir:
            settings = replace(settings, data_dir=args.data_dir.resolve())
        code = run_once(settings, args.kind if args.command == "run" else "notify")
        if code:
            sys.exit(code)
        return

    if args.command == "llm":
        sys.exit(_llm(args))

    if args.command == "serve":
        settings = Settings.from_env()
        if args.data_dir:
            settings = replace(settings, data_dir=args.data_dir.resolve())
        if args.port or args.dev:
            settings = Settings(
                port=args.port or settings.port,
                data_dir=settings.data_dir,
                web_dist=settings.web_dist,
                config_dir=settings.config_dir,
                dev=args.dev or settings.dev,
            )
        _apply_reset(settings)
        app = create_app(settings)
        server = _server(app, settings.port)
        app.state.server = server
        with contextlib.suppress(KeyboardInterrupt):  # Ctrl+C: uvicorn.run처럼 조용히 끝낸다
            server.run()
        if getattr(app.state, "restart_requested", False):
            sys.exit(RESTART_EXIT)


def _server(app: FastAPI, port: int) -> uvicorn.Server:
    """종료할 때 남은 연결은 5초까지만 기다린다(`scripts/stop-server.ps1`의 15초보다 짧게).

    Windows에서 브라우저가 연결을 거칠게 끊으면 asyncio가 정리 도중 WinError 10054를 내고 열린 연결 수를
    줄이지 못한다(Python 3.12). 한도가 없으면 서버는 이미 없는 연결을 끝없이 기다린다.
    """
    return uvicorn.Server(
        uvicorn.Config(app, host=BIND_HOST, port=port, log_level="info", timeout_graceful_shutdown=5)
    )


def _apply_reset(settings: Settings) -> None:
    """초기화 요청이 있으면 실행 잠금을 잡기 전에 새 데이터 폴더로 바꾼다(가져오기 초기화 설계 "흐름 3")."""
    import json
    from datetime import datetime

    from mailmgr.app import reset
    from mailmgr.app.reset_api import ERROR_FILE

    try:
        outcome = reset.apply_pending_reset(
            settings.data_dir, settings.config_dir, stamp=datetime.now().strftime("%Y%m%d-%H%M%S")
        )
    except reset.ResetBlocked:
        message = (
            "가져온 메일을 초기화하지 못했습니다. 데이터 폴더의 파일을 연 프로그램을 닫고 서버를 다시 켜세요."
        )
        (settings.data_dir / ERROR_FILE).write_text(
            json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "message": message}),
            encoding="utf-8",
        )
        print(message, file=sys.stderr)
        return
    if outcome is not None:
        print(f"가져온 메일을 초기화했습니다. 옛 데이터: {outcome.backup}", file=sys.stderr)


def _search_eval(args: argparse.Namespace) -> int:
    import json
    from contextlib import ExitStack

    from mailmgr.app.assembly import open_eval_store, open_store
    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.jobs import AlreadyRunningError, RunLock
    from mailmgr.features.qa.evaluation import load_qa_file
    from mailmgr.features.search.evaluation import import_sample_questions, run_evaluation

    if args.import_sample is not None and args.qa_file:
        print("--import-sample과 --qa-file은 함께 쓸 수 없습니다", file=sys.stderr)
        return 1
    settings = Settings.from_env()
    if args.data_dir:
        settings = replace(settings, data_dir=args.data_dir.resolve())
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            evaluation = open_eval_store(settings.data_dir, settings.config_dir)
            cleanup.callback(evaluation.close)
            questions = None
            if args.import_sample:
                with evaluation.batch() as conn:
                    import_sample_questions(conn, args.import_sample, mail_conn=store.writer)
            elif args.qa_file:
                questions = [
                    (q.id, q.type, q.turns[0].question, q.turns[0].answer_mail_ids)
                    for path in args.qa_file
                    for q in load_qa_file(path, store.writer)
                    if q.type != "followup"
                ]
                if not questions or len({q[0] for q in questions}) != len(questions):
                    raise ValueError("평가 문항이 비었거나 번호가 중복됩니다")
            runtime = SearchRuntime(settings)
            cleanup.callback(runtime.close)
            runtime.start_warmup()
            deadline = time.monotonic() + SEARCH_WARMUP_WAIT_S
            while not runtime.embedding.query_ready and time.monotonic() < deadline:
                time.sleep(0.5)
            if args.mode != "keyword" and not runtime.embedding.query_ready:
                print("의미 검색 모델이 준비되지 않아 평가를 중지했습니다", file=sys.stderr)
                return 1
            result = run_evaluation(
                store.writer,
                runtime.service(store.writer),
                eval_conn=evaluation.writer,
                mode=args.mode,
                rewrite=args.rewrite,
                rerank=args.rerank,
                questions=questions,
            )
            # 설정 요약·시각·임의 문자열을 내보내지 않고 지표와 문항 번호만 고른다.
            numbers = {
                key: result[key]
                for key in (
                    "count",
                    "recall_at_10",
                    "mrr",
                    "all_recall_at_10",
                    "coverage_at_10",
                    "by_type",
                    "multi",
                    "cross_thread",
                    "timings",
                )
            }
            numbers.update(
                {
                    key: value
                    for key, value in result["extra"].items()
                    if key.startswith(("strict_", "thread_"))
                }
            )
            if args.json:
                args.json.parent.mkdir(parents=True, exist_ok=True)
                args.json.write_text(
                    json.dumps(
                        {**numbers, "per_question": result["per_question"]}, ensure_ascii=False, indent=2
                    ),
                    encoding="utf-8",
                )
            print(json.dumps(numbers, ensure_ascii=False))
            return 0
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중입니다. 종료한 뒤 평가하세요", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("검색 평가를 중지했습니다", file=sys.stderr)
        return 130
    except Exception:
        print("검색 평가에 실패했습니다. 문항·결과 파일과 설정을 확인하세요", file=sys.stderr)
        return 1


def _percentage(value: float | None) -> str:
    return "해당 없음" if value is None else f"{value:.1%}"


def _unknown_accuracy(result: dict[str, Any]) -> str:
    """모름 정확. 새 규칙(2026-12-14)이 있으면 그 값, 옛 규칙과 다르면 괄호로 함께 보인다."""
    old = _percentage(result["unknown_accuracy"])
    if "unknown_accuracy_v2" not in result:
        return old
    new = _percentage(result["unknown_accuracy_v2"])
    return new + (f"(옛 규칙 {old})" if new != old else "")


def _unknown_count(new: object, old: object, text: str) -> str:
    return text.format(new) + (f"(옛 규칙 {text.format(old)})" if new != old else "")


def _print_summary(result: dict[str, Any]) -> None:
    print(
        f"평가 {result['questions']}문항 · "
        f"출처 정확도 {_percentage(result['citation_accuracy'])} · "
        f"번호 일치 {_percentage(result.get('strict_citation_accuracy'))} · "
        f"모름 비율 {_percentage(result['unknown_rate'])} · "
        f"평균 시간 {result['avg_seconds']:.2f}초"
    )
    judge_failed = f" (판정 실패 {result['judge_failed']}건)" if result["judge_failed"] else ""
    print(
        f"판정 정확 {_percentage(result['judged_accuracy'])}{judge_failed} · "
        f"채점 {result.get('settings', {}).get('judge', 'local')} · "
        f"대체 채점 {result.get('judge_backup', 0)}문항 · "
        f"답변 정확 {_percentage(result['answer_accuracy'])} · "
        f"모름 정확 {_unknown_accuracy(result)} · "
        f"출처 없는 사실 단위 {result['unsourced_units']}건"
    )
    if result.get("unscored"):
        print(f"채점 안 함 {result['unscored']}문항 (정답 문자열도 요점도 없음)")
    if result.get("summary_questions"):
        print(
            f"요약·정리 합격 {result['summary_passed']}/{result['summary_scored']}문항 · "
            f"요점 포함률 {_percentage(result['summary_coverage'])} · "
            f"필수 요점 포함률 {_percentage(result['summary_required_coverage'])} · "
            f"틀린 요점 {result['summary_wrong_points']}개 · "
            f"요점 출처 일치 {_percentage(result['summary_citation_accuracy'])} · "
            f"선택 요점 포함률 {_percentage(result['summary_optional_coverage'])}"
        )
    for kind, group in result["by_type"].items():
        parts = []
        if group.get("summary_questions"):
            parts.append(f"합격 {group['summary_passed']}/{group['summary_scored']}문항")
        if group["judged_questions"] or not parts:
            parts.append(f"판정 정확 {group['judged_correct']}/{group['judged_questions']}문항")
        label = " · ".join(parts)
        if group["unknown_questions"]:
            old = group["unknown_correct"]
            count = _unknown_count(group.get("unknown_correct_v2", old), old, "{}")
            label += f" · 모름 정확 {count}/{group['unknown_questions']}문항"
        print(f"유형 {kind} · {label}")
    print(
        f"최대 시간 {result['max_seconds']:.2f}초 · "
        f"평균/최대 모델 호출 {result['avg_calls']:.2f}/{result['max_calls']}회 · "
        f"실패 {result['failed']}문항"
    )
    print(
        f"토큰 입력 {result['input_tokens']:,} · "
        f"캐시 입력 {result['cached_input_tokens']:,} · "
        f"출력 {result['output_tokens']:,}"
    )

    print(f"메인 sh 호출 {result.get('sh_calls', 0)}회 · grep 호출 {result.get('grep_calls', 0)}회")


def _print_aggregate(combined: dict[str, Any]) -> None:
    runs = combined["runs"]
    for key, label in (
        ("judged_correct", "판정 정확"),
        ("answer_correct", "답변 정확"),
        ("citation_correct", "출처 정확"),
        ("unknown", "모름"),
        ("failed", "실패"),
    ):
        value = combined[key]
        print(f"{runs}회 평균 {label} {value['mean']:.2f}문항 (최소 {value['min']}, 최대 {value['max']})")
    if "summary_passed" in combined:
        passed = combined["summary_passed"]
        print(
            f"{runs}회 평균 요약·정리 합격 {passed['mean']:.2f}문항 "
            f"(최소 {passed['min']}, 최대 {passed['max']}) · "
            f"틀린 요점 합 {combined['summary_wrong_points']}개"
        )
        for key, label in (
            ("summary_coverage", "요점 포함률"),
            ("summary_required_coverage", "필수 요점 포함률"),
            ("summary_optional_coverage", "선택 요점 포함률"),
            ("summary_citation_accuracy", "요점 출처 일치"),
        ):
            values = combined[key]
            description = (
                f"{values['mean']:.1%} (최소 {values['min']:.1%}, 최대 {values['max']:.1%})"
                if values
                else "해당 없음"
            )
            print(f"{runs}회 평균 {label} {description}")
    for kind, group in combined["by_type"].items():
        if "summary_passed" in group:
            value = group["summary_passed"]
            label = f"합격 평균 {value['mean']:.2f}문항"
        else:
            value = group["judged_correct"]
            label = f"판정 정확 평균 {value['mean']:.2f}/{group['judged_questions']}문항"
        label += f" (최소 {value['min']}, 최대 {value['max']})"
        if group["unknown_questions"]:
            old = group["unknown_correct"]["mean"]
            new = group.get("unknown_correct_v2", group["unknown_correct"])["mean"]
            count = _unknown_count(new, old, "{:.2f}")
            label += f" · 모름 정확 평균 {count}/{group['unknown_questions']}문항"
        print(f"유형 {kind} · {label}")

    print(f"메인 sh 호출 합 {combined['sh_calls']}회 · grep 호출 합 {combined['grep_calls']}회")


def _qa_rejudge(args: argparse.Namespace) -> int:
    """답을 다시 받지 않고 보고서만 지금 채점 단계로 다시 채점한다. 저장하지 않는다."""
    from contextlib import ExitStack, closing

    from mailmgr.app.assembly import open_eval_store, open_store
    from mailmgr.app.qa import build_judge
    from mailmgr.core.jobs import AlreadyRunningError, RunLock
    from mailmgr.features.qa import evaluation

    if args.resume or args.report or args.sample is not None or args.repeat != 1:
        print(
            "--rejudge와 함께 쓸 때는 --resume·--report·--sample을 빼고 --repeat를 1로 두세요",
            file=sys.stderr,
        )
        return 1
    settings = Settings.from_env()
    if args.data_dir:
        settings = replace(settings, data_dir=args.data_dir.resolve())
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            questions: list[evaluation.Question] = []
            if args.qa_file or args.followups:
                with (
                    closing(store.reader()) as conn,
                    closing(open_eval_store(settings.data_dir, settings.config_dir)) as eval_store,
                ):
                    questions = evaluation.load_questions(
                        conn, args.qa_file, args.followups, at=args.at, eval_conn=eval_store.writer
                    )
            endpoints: tuple[str, ...] = ()
            if args.endpoints is not None:
                endpoints = _qa_selected_endpoints(
                    args.endpoints, {ep.name: ep for ep in list_endpoints(store.config)}
                )
            judge = build_judge(settings.data_dir, store.config, mode=args.judge, endpoints=endpoints)
            results = []
            for report in args.rejudge:
                out, result = evaluation.rejudge_report(report, judge, questions)
                results.append(result)
                print(f"다시 채점: {out}")
                _print_summary(result)
            if len(results) > 1:
                _print_aggregate(evaluation.aggregate(results))
            return 0
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중입니다. 종료한 뒤 평가하세요", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("다시 채점을 중지했습니다. 끝난 줄은 *.rejudged.jsonl에 남아 있습니다", file=sys.stderr)
        return 130
    except _QaEndpointSelectionError as exc:
        print(exc, file=sys.stderr)
        return 1
    except Exception:
        print("다시 채점에 실패했습니다. 보고서·문항 파일과 설정을 확인하세요", file=sys.stderr)
        return 1


class _QaEndpointSelectionError(ValueError):
    pass


def _expand_qa_endpoints(value: str, names: Collection[str]) -> tuple[str, ...]:
    items = [item.strip() for item in value.split(",")]
    if not any(items):
        raise _QaEndpointSelectionError("평가 연결을 하나 이상 지정하세요")
    ordered_names = sorted(names)
    counts: dict[str, int] = {}
    for item in items:
        pattern, suffix, count = item.partition(":")
        if suffix and count not in _ENDPOINT_LANE_COUNTS:
            raise _QaEndpointSelectionError(f"연결의 칸 수는 1~{_MAX_ENDPOINT_LANES}여야 합니다")
        matches = [name for name in ordered_names if fnmatchcase(name, pattern)]
        if not matches:
            raise _QaEndpointSelectionError("등록되지 않은 연결 이름 또는 일치하는 연결이 없는 패턴입니다")
        for name in matches:
            # 겹친 항목은 첫 항목에서 정해진 순서와 칸 수를 유지한다.
            counts.setdefault(name, int(count) if suffix else 1)
    return tuple(name for name, count in counts.items() for _ in range(count))


def _qa_selected_endpoints(value: str, known: dict[str, Endpoint]) -> tuple[str, ...]:
    from mailmgr.app.qa import is_local_qa_endpoint

    endpoints = _expand_qa_endpoints(value, known.keys())
    if any(is_local_qa_endpoint(known[name]) for name in endpoints):
        raise _QaEndpointSelectionError("평가 연결에 로컬 연결을 포함할 수 없습니다")
    return endpoints


def _qa_auto_lanes(value: str) -> tuple[str, int, int] | None:
    """`이름:auto` 또는 `이름:auto(a-b)` 한 항목이면 (이름·패턴, 최소, 최대)."""
    from mailmgr.features.qa.adaptive_lanes import parse_auto

    items = [item.strip() for item in value.split(",")]
    found = []
    for item in items:
        pattern, _, count = item.partition(":")
        try:
            bounds = parse_auto(count)
        except ValueError as exc:
            raise _QaEndpointSelectionError(str(exc)) from None
        if bounds is not None:
            found.append((pattern, *bounds))
    if not found:
        return None
    if len(items) > 1:
        raise _QaEndpointSelectionError("자동 칸(auto)은 연결 하나에만 씁니다. 다른 항목과 섞지 마세요")
    return found[0]


def _qa_answer_lanes(
    value: str | None, config: ConfigStore, *, auto_log: Path | None = None, allow_auto: bool = False
) -> AnswerLanes | None:
    """평가 칸. allow_auto면 `이름:auto`로 칸 수를 자동 조정하고 바뀐 칸을 auto_log와 표준 오류에 남긴다."""
    from mailmgr.app.qa import JUDGE_STAGES, is_local_qa_endpoint
    from mailmgr.features.qa.adaptive_lanes import AdaptiveLanes
    from mailmgr.features.qa.evaluation import AnswerLanes

    if value is None:
        return None
    known = {ep.name: ep for ep in list_endpoints(config)}
    adaptive: AdaptiveLanes | None = None
    auto = _qa_auto_lanes(value)
    if auto is not None:
        if not allow_auto:
            raise _QaEndpointSelectionError("자동 칸(auto)은 qa eval에서만 쓸 수 있습니다")
        pattern, low, high = auto
        names = set(_qa_selected_endpoints(pattern, known))
        if len(names) != 1:
            raise _QaEndpointSelectionError("자동 칸(auto)은 연결 하나에만 쓸 수 있습니다")
        name = names.pop()

        def log(line: str) -> None:
            print(f"평가 칸 변경: {line}", file=sys.stderr)
            if auto_log is not None:
                with auto_log.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")

        adaptive = AdaptiveLanes(name, low, high, log=log)
        endpoints: tuple[str, ...] = (name,) * high
    else:
        endpoints = _qa_selected_endpoints(value, known)
    remote_stages = {
        stage.stage: stage.endpoint
        for stage in list_stages(config)
        if stage.stage.startswith("qa_")
        and stage.stage not in JUDGE_STAGES
        and not is_local_qa_endpoint(known[stage.endpoint])
    }
    sources = set(remote_stages.values())
    if not sources:
        raise _QaEndpointSelectionError(
            "질문 단계가 원격 연결을 쓰지 않습니다. "
            "동시 실행은 질문 단계(qa_*)를 원격 연결로 설정한 뒤 쓰세요."
        )
    if len(sources) > 1:
        raise _QaEndpointSelectionError("질문 단계가 서로 다른 원격 연결을 사용합니다. 하나로 설정하세요")
    return AnswerLanes(endpoints, sources.pop(), frozenset(remote_stages), adaptive)


def _judge_lanes(lanes: AnswerLanes | None) -> tuple[str, ...]:
    """외부 채점 칸. 자동 칸이면 최대 칸 수가 아니라 시작 칸 수로 채점한다."""
    if lanes is None:
        return ()
    if lanes.adaptive is not None:
        return lanes.endpoints[: lanes.adaptive.limit]
    return lanes.endpoints


def _warmup_qa_search(runtime: SearchRuntime) -> None:
    # 서버처럼 검색 모델을 미리 불러 문항마다 의미 검색 준비를 기다리지 않는다.
    runtime.start_warmup()
    deadline = time.monotonic() + SEARCH_WARMUP_WAIT_S
    while not runtime.embedding.query_ready and time.monotonic() < deadline:
        time.sleep(0.5)
    if not runtime.embedding.query_ready:
        print("의미 검색 모델이 준비되지 않아 키워드 검색만으로 평가합니다", file=sys.stderr)


def _qa_repeat_report(report: Path, index: int) -> Path:
    return report.with_name(f"{report.stem}.r{index}{report.suffix}")


def _write_qa_repeat_summary(report: Path, result: dict[str, Any]) -> None:
    report.with_suffix(".repeat.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _qa_eval(args: argparse.Namespace) -> int:
    from contextlib import ExitStack

    if args.rejudge:
        return _qa_rejudge(args)

    from mailmgr.app.assembly import open_eval_store, open_store
    from mailmgr.app.qa import build_judge, build_runner, release_qa_models
    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.jobs import AlreadyRunningError, RunLock
    from mailmgr.features.qa import evaluation
    from mailmgr.features.qa import store as persistence

    if args.resume and args.report is None:
        print("재개하려면 --report 파일을 지정하세요", file=sys.stderr)
        return 1
    if args.sample is not None and args.sample < 1:
        print("평가 표본 수는 1 이상이어야 합니다", file=sys.stderr)
        return 1
    if args.repeat < 1:
        print("평가 반복 횟수는 1 이상이어야 합니다", file=sys.stderr)
        return 1
    settings = Settings.from_env()
    if args.data_dir:
        settings = replace(settings, data_dir=args.data_dir.resolve())
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            eval_store = open_eval_store(settings.data_dir, settings.config_dir)
            cleanup.callback(eval_store.close)
            auto_log = args.report.with_name(f"{args.report.stem}.lanes.log") if args.report else None
            lanes = _qa_answer_lanes(args.endpoints, store.config, auto_log=auto_log, allow_auto=True)
            if lanes is not None and (adaptive := lanes.adaptive) is not None:
                begun = datetime.now().astimezone().isoformat(timespec="seconds")
                adaptive.log(f"{begun} {adaptive.endpoint} 시작 {adaptive.limit}칸")

                def lane_summary(lanes_used: AdaptiveLanes = adaptive) -> None:
                    lanes_used.close()
                    print(lanes_used.summary())
                    if auto_log is not None:
                        with auto_log.open("a", encoding="utf-8") as stream:
                            stream.write(lanes_used.summary() + "\n")

                cleanup.callback(lane_summary)
            conn = store.reader()
            try:
                questions = evaluation.load_questions(
                    conn, args.qa_file, args.followups, at=args.at, eval_conn=eval_store.writer
                )
            finally:
                conn.close()
            questions = evaluation.sample_questions(questions, args.sample, args.seed)
            files = [*args.qa_file, *([args.followups] if args.followups else [])]
            today = (
                datetime.fromisoformat(args.today)
                if args.today
                else evaluation.reference_now(files, at=args.at)
            )
            if today is not None:
                today = today.astimezone() if today.tzinfo is None else today
                print(f"평가 기준 시각: {today.isoformat()}")
            runtime = SearchRuntime(settings)
            runtime_closed = False

            def close_runtime() -> None:
                nonlocal runtime_closed
                if not runtime_closed:
                    runtime_closed = True
                    runtime.close()

            def before_judge() -> None:
                close_runtime()
                release_qa_models(store)

            cleanup.callback(close_runtime)
            _warmup_qa_search(runtime)
            runner = build_runner(settings, runtime, config=store.config, today=today)
            cleanup.callback(runner.close)
            results = []
            # 채점 단계는 `--rejudge`처럼 GPU 임대 없이 채점한다. 채점 전에 런타임을 닫고 답변 모델을 내리므로
            # 다툴 사용자가 없고, 임대의 메모리 검사는 다른 프로그램의 사용량 때문에 채점을 막을 수 있다.
            judge = build_judge(
                settings.data_dir, store.config, mode=args.judge, endpoints=_judge_lanes(lanes)
            )
            batches: list[evaluation.AnswerBatch] = []

            def save_result(result: dict[str, Any], index: int) -> None:
                result.setdefault("settings", {}).update(
                    sample=args.sample,
                    seed=args.seed,
                    repeat={"index": index, "of": args.repeat},
                    judge=args.judge,
                    today=today.isoformat() if today else None,
                )
                with eval_store.batch() as write:
                    persistence.save_eval(write, result)
                results.append(result)
                _print_summary(result)

            try:
                with runner.reserve_evaluation(parallel=lanes is not None and len(lanes.endpoints) > 1):
                    if args.repeat == 1:
                        result = evaluation.evaluate(
                            questions,
                            runner.run_once,
                            seed=args.seed,
                            report=args.report,
                            resume=args.resume,
                            judge=judge,
                            before_judge=before_judge,
                            lanes=lanes,
                            cancel_running=runner.stop_evaluation,
                        )
                        save_result(result, 1)
                    else:
                        for index in range(1, args.repeat + 1):
                            report = args.report
                            if report is not None:
                                report = _qa_repeat_report(report, index)
                            batches.append(
                                evaluation.answer_all(
                                    questions,
                                    runner.run_once,
                                    seed=args.seed,
                                    report=report,
                                    resume=args.resume,
                                    lanes=lanes,
                                    cancel_running=runner.stop_evaluation,
                                )
                            )
                        before_judge()
                        for index, batch in enumerate(batches, 1):
                            evaluation.judge_pending_rows(batch, judge)
                            save_result(evaluation.finish(batch), index)
            except KeyboardInterrupt:
                runner.stop_evaluation()
                # 채점이 필요 없는 완료 실행은 이전처럼 중지 후에도 저장한다.
                for index, batch in enumerate(batches, 1):
                    if index > len(results) and not any(
                        row["score"].get("judge_pending") for row in batch.rows.values()
                    ):
                        save_result(evaluation.finish(batch), index)
                print("답변 평가를 중지했습니다. --resume으로 보고서에서 이어갈 수 있습니다", file=sys.stderr)
                return 130
            if args.repeat > 1:
                combined = evaluation.aggregate(results)
                if args.report is not None:
                    _write_qa_repeat_summary(args.report, combined)
                _print_aggregate(combined)
            return 1 if any(result["failed"] for result in results) else 0
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중입니다. 종료한 뒤 평가하세요", file=sys.stderr)
        return 1
    except _QaEndpointSelectionError as exc:
        print(exc, file=sys.stderr)
        return 1
    except evaluation.QaFileError as exc:
        print(f"답변 평가에 실패했습니다: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        from mailmgr.features.qa.runner import failure_summary

        # 메시지는 남기지 않고 종류·위치만 남긴다. 예전에는 문구만 남아 원인을 알 수 없었다(2026-12-13).
        failure = failure_summary(exc)
        logging.getLogger(__name__).error(
            "qa_eval_failed exception=%(exception_type)s causes=%(causes)s at=%(stack_summary)s",
            failure,
            extra={"safe_event": "qa_eval_failed", **failure},
        )
        print(
            "답변 평가에 실패했습니다. 문항·보고서 파일과 설정을 확인하세요"
            f" ({failure['exception_type']} [{failure['causes']}] {failure['stack_summary']})",
            file=sys.stderr,
        )
        return 1


def _format_bench_metric(value: Any, fmt: str) -> str:
    if value is None:
        return "해당 없음"
    if isinstance(value, dict):
        return f"{value['mean']:{fmt}} (최소 {value['min']:{fmt}}, 최대 {value['max']:{fmt}})"
    return f"{value:{fmt}}"


def _print_explore_bench(result: dict[str, Any]) -> None:
    print(
        " · ".join(
            f"{label} {_format_bench_metric(result[key], '.1%')}"
            for key, label in (
                ("sufficient_rate", "근거 충분"),
                ("sufficient_or_partial_rate", "충분 또는 일부"),
                ("overlap_rate", "정답 근거 메일 찾음"),
                ("clean_rate", "정답 근거 없는 문항의 정확한 보고"),
                ("cache_hit_rate", "캐시 적중률"),
            )
        )
    )
    print(
        " · ".join(
            f"{label} {_format_bench_metric(result[key], '.2f')}"
            for key, label in (
                ("avg_calls", "평균 모델 호출"),
                ("avg_input_tokens", "평균 입력 토큰"),
                ("avg_seconds", "평균 시간(초)"),
                ("avg_note_chars", "평균 메모 길이(자)"),
            )
        )
    )
    print(
        " · ".join(
            f"{label} {_format_bench_metric(result[key], '.2f' if 'runs' in result else 'd')}"
            for key, label in (
                ("questions", "문항"),
                ("tool_errors", "도구 오류"),
                ("zero_hits", "결과 없는 도구 호출"),
                ("sh_calls", "sh 호출"),
                ("ask_image_calls", "ask_image 호출"),
                ("image_questions", "이미지 질문"),
                ("find_attachment_calls", "find_attachment 호출"),
                ("interim_reports", "중간 보고 호출"),
                ("interim_registered_quotes", "중간 보고 등록 인용"),
                ("report_registered_quotes", "최종 보고 등록 인용"),
                ("rebuild_count", "대화 정리"),
                ("fold_count", "최후 접기"),
                ("capped", "상한 도달"),
                ("rejected_quotes", "인용 거부"),
                ("report_retries", "다시 보고"),
                ("failed", "실행 실패"),
                ("judge_failed", "판정 실패"),
            )
        )
    )
    for kind, group in result["by_type"].items():
        print(f"유형 {kind} · 근거 충분 {_format_bench_metric(group['sufficient_rate'], '.1%')}")


def _print_semantic_search_bench(result: dict[str, Any]) -> None:
    rates = (
        ("sufficient_rate", "근거 충분"),
        ("sufficient_or_partial_rate", "충분 또는 일부"),
        ("first_round_hit_rate", "첫 검색에 정답 메일"),
        ("any_round_hit_rate", "전체 검색에 정답 메일"),
        ("gold_answer_sent_rate", "보낸 정답 메일 원천에 핵심 문자열 포함"),
        ("gold_kept_rate", "정답 후보 유지"),
        ("overlap_rate", "최종 근거에 정답 메일"),
        ("retry_rate", "다시 검색"),
        ("would_explore_rate", "읽기·탐색 넘기기"),
        ("clean_rate", "정답 근거 없는 문항의 정확한 보고"),
    )
    counts = (
        ("questions", "문항"),
        ("sh_calls", "sh 호출"),
        ("gold_candidates", "정답 후보"),
        ("gold_sent_candidates", "조각을 보낸 정답 후보"),
        ("gold_sent_chunks", "보낸 정답 후보 조각"),
        ("gold_relevant", "유지한 정답 후보"),
        ("gold_registered", "정답 근거 등록"),
        ("rejected_quotes", "인용 거부"),
        ("gold_rejected_quotes", "정답 후보의 인용 거부"),
        ("report_retries", "다시 보고"),
        ("retry_registered_quotes", "다시 보고에서 새로 등록한 인용"),
        ("rewrites", "검색어 다시 씀"),
        ("relaxations", "조건 풀기"),
        ("failed", "실행 실패"),
        ("judge_failed", "판정 실패"),
    )
    averages = (
        ("avg_first_gold_rank", "첫 정답 후보 평균 순위"),
        ("avg_calls", "평균 모델 호출"),
        ("avg_input_tokens", "평균 입력 토큰"),
        ("avg_seconds", "평균 시간(초)"),
    )
    failure_counts = (
        ("grade_invalid", "채점 형식 실패"),
        ("search_miss", "검색이 못 가져옴"),
        ("answer_not_sent", "보낸 정답 후보 원천에 핵심 문자열이 빠짐"),
        ("grader_dropped", "채점이 버림"),
        ("quote_rejected", "인용 거부"),
        ("insufficient", "남겼지만 답에 모자람"),
    )
    count_fmt = ".2f" if "runs" in result else "d"

    def print_metrics(group: dict[str, Any], fields: tuple[tuple[str, str], ...], fmt: str) -> None:
        print(" · ".join(f"{label} {_format_bench_metric(group[key], fmt)}" for key, label in fields))

    print_metrics(result, rates, ".1%")
    print_metrics(result, averages, ".2f")
    print_metrics(result, counts, count_fmt)
    print("실패 분류")
    print_metrics(result, failure_counts, count_fmt)
    print(
        "유형 | 문항 | 근거 충분 | 첫 검색 정답 메일 | 전체 검색 정답 메일 | "
        "정답 후보 유지 | 최종 근거 정답 메일"
    )
    for kind, group in result["by_type"].items():
        values = [_format_bench_metric(group["questions"], count_fmt)]
        values.extend(_format_bench_metric(group[key], ".1%") for key, _ in (rates[0], *rates[2:6]))
        print(" | ".join([kind, *values]))


def _qa_rejudge_bench(
    args: argparse.Namespace,
    data_dir: Path,
    config: ConfigStore,
    rejudge: Callable[..., tuple[Path, dict[str, Any]]],
    print_summary: Callable[[dict[str, Any]], None],
) -> int:
    from mailmgr.app.qa import build_bench_judge
    from mailmgr.features.qa import evaluation, explore_bench

    originals = {report.resolve() for report in args.rejudge}
    outputs = [evaluation.rejudge_path(report, args.judge) for report in args.rejudge]
    destinations = {out.resolve() for out in outputs}
    if len(outputs) > 1:
        destinations.add(outputs[0].with_suffix(".repeat.json").resolve())
    if originals & destinations:
        print("다시 채점할 원본 보고서와 결과 파일의 경로가 겹칩니다", file=sys.stderr)
        return 1

    endpoints: tuple[str, ...] = ()
    if args.endpoints is not None:
        endpoints = _qa_selected_endpoints(args.endpoints, {ep.name: ep for ep in list_endpoints(config)})
    judge = build_bench_judge(data_dir, config, mode=args.judge, endpoints=endpoints)
    results = []
    for report in args.rejudge:
        out, result = rejudge(report, judge)
        results.append(result)
        print(f"다시 채점: {out}")
        print_summary(result)
    if len(results) > 1:
        combined = explore_bench.aggregate(results)
        _write_qa_repeat_summary(outputs[0], combined)
        print(f"{len(results)}회 평균")
        print_summary(combined)
    return 0


def _qa_bench(args: argparse.Namespace) -> int:
    from contextlib import ExitStack
    from functools import partial

    from mailmgr.app.assembly import open_store
    from mailmgr.app.qa import build_bench_judge, build_runner, release_qa_models
    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.jobs import AlreadyRunningError, RunLock
    from mailmgr.features.qa import explore_bench, semantic_search_bench

    is_semantic_search = args.qa_cmd == "bench-semantic-search"
    label = "근거 찾기" if is_semantic_search else "읽기·탐색"
    benchmark = semantic_search_bench if is_semantic_search else explore_bench
    print_summary = _print_semantic_search_bench if is_semantic_search else _print_explore_bench
    forbidden = [("--qa-file", args.qa_file), ("--select", args.select)]
    if is_semantic_search:
        forbidden.extend((("--conditions-from", args.conditions_from), ("--with-explore", args.with_explore)))
    else:
        forbidden.append(("--mode", args.mode))
    forbidden.extend(
        (("--repeat", args.repeat is not None), ("--resume", args.resume), ("--report", args.report))
    )
    if not is_semantic_search:
        forbidden.append(("--reader-steps", args.explore_steps is not None))
    if args.rejudge and any(value for _, value in forbidden):
        flags = "·".join(option for option, _ in forbidden)
        print(f"--rejudge에는 {flags}를 쓸 수 없습니다", file=sys.stderr)
        return 1
    repeat = args.repeat if args.repeat is not None else 1
    if repeat < 1:
        print("평가 반복 횟수는 1 이상이어야 합니다", file=sys.stderr)
        return 1
    explore_steps = None if is_semantic_search else args.explore_steps
    if explore_steps is not None and explore_steps not in explore_bench.EXPLORE_STEPS_RANGE:
        print("읽기·탐색 호출 상한은 1~50이어야 합니다", file=sys.stderr)
        return 1
    settings = Settings.from_env()
    if args.data_dir:
        settings = replace(settings, data_dir=args.data_dir.resolve())
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            if args.rejudge:
                return _qa_rejudge_bench(
                    args, settings.data_dir, store.config, benchmark.rejudge_report, print_summary
                )
            cleanup.enter_context(explore_bench.explore_steps(explore_steps))
            lanes = _qa_answer_lanes(args.endpoints, store.config)
            conn = store.reader()
            try:
                questions = explore_bench.load_questions(conn, args.qa_file, args.select, label=label)
            except ValueError as exc:
                print(exc, file=sys.stderr)
                return 1
            finally:
                conn.close()
            reports = [
                _qa_repeat_report(args.report, index) if repeat > 1 else args.report
                for index in range(1, repeat + 1)
            ]
            replayed = {}
            if is_semantic_search and args.conditions_from:
                sources = {path.resolve() for path in args.conditions_from}
                destinations = {path.resolve() for path in reports}
                if repeat > 1:
                    destinations.add(args.report.with_suffix(".repeat.json").resolve())
                if sources & destinations:
                    print("검색 조건 원본 보고서와 결과 파일의 경로가 겹칩니다", file=sys.stderr)
                    return 1
                try:
                    replayed = semantic_search_bench.load_conditions(args.conditions_from)
                except ValueError as exc:
                    print(exc, file=sys.stderr)
                    return 1
                dropped_variants = sum(replay.dropped_variants for replay in replayed.values())
                dropped_people = sum(replay.dropped_people for replay in replayed.values())
                print(f"옛 조건 variants {dropped_variants}건·people {dropped_people}건은 버렸습니다")
            runtime = SearchRuntime(settings)
            runtime_cleanup = cleanup.enter_context(ExitStack())
            runtime_cleanup.callback(runtime.close)
            if is_semantic_search or args.mode == "hint":
                _warmup_qa_search(runtime)
            runner = build_runner(settings, runtime, config=store.config)
            cleanup.callback(runner.close)
            judge = build_bench_judge(
                settings.data_dir, store.config, mode=args.judge, endpoints=lanes.endpoints if lanes else ()
            )
            results = []
            try:
                with runner.reserve_evaluation(parallel=lanes is not None and len(lanes.endpoints) > 1):
                    answer = (
                        partial(
                            semantic_search_bench.answer_all,
                            replayed=replayed,
                            with_explore=args.with_explore,
                        )
                        if is_semantic_search
                        else partial(explore_bench.answer_all, mode=args.mode)
                    )
                    batches = [
                        answer(
                            questions,
                            runner.run_with_deps,
                            repeat=index,
                            report=report,
                            resume=args.resume,
                            lanes=lanes,
                            cancel_running=runner.stop_evaluation,
                        )
                        for index, report in enumerate(reports, 1)
                    ]
                    runtime_cleanup.close()
                    release_qa_models(store)
                    for index, batch in enumerate(batches, 1):
                        benchmark.judge_pending_rows(batch, judge)
                        result = benchmark.finish(batch)
                        results.append(result)
                        if repeat > 1:
                            print(f"{index}/{repeat}회")
                        print_summary(result)
            except KeyboardInterrupt:
                runner.stop_evaluation()
                raise
            if repeat > 1:
                combined = explore_bench.aggregate(results)
                _write_qa_repeat_summary(args.report, combined)
                print(f"{repeat}회 평균")
                print_summary(combined)
            return 1 if any(result["failed"] for result in results) else 0
    except KeyboardInterrupt:
        if args.rejudge:
            print("다시 채점을 중지했습니다. 끝난 줄은 다시 채점한 보고서에 남아 있습니다", file=sys.stderr)
        else:
            print(
                f"{label} 벤치마크를 중지했습니다. --resume으로 보고서에서 이어갈 수 있습니다",
                file=sys.stderr,
            )
        return 130
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중입니다. 종료한 뒤 평가하세요", file=sys.stderr)
        return 1
    except _QaEndpointSelectionError as exc:
        print(exc, file=sys.stderr)
        return 1
    except Exception:
        if args.rejudge:
            print("다시 채점에 실패했습니다. 보고서 파일과 설정을 확인하세요", file=sys.stderr)
        else:
            print(f"{label} 벤치마크에 실패했습니다. 문항·보고서 파일과 설정을 확인하세요", file=sys.stderr)
        return 1


def _print_compact_bench(result: dict[str, Any]) -> None:
    def show(group: dict[str, Any], fields: tuple[tuple[str, str, str], ...]) -> str:
        return " · ".join(
            f"{label} {_format_bench_metric(group.get(key), fmt)}" for key, label, fmt in fields
        )

    count_fmt = ".2f" if "runs" in result else "d"
    rates = (
        ("probe_correct_rate", "탐침 정답", ".1%"),
        ("probe_points_rate", "탐침 항목 충족", ".1%"),
        ("citation_rate", "탐침 인용 근거", ".1%"),
        ("must_keep_rate", "must_keep", ".1%"),
        ("instructions_followed_rate", "지시문 반영", ".1%"),
        ("fallback_rate", "대비책(글 방식)", ".1%"),
        ("cached_share", "요약 캐시 읽기", ".1%"),
    )
    averages = (
        ("avg_compactions", "평균 압축 횟수", ".2f"),
        ("avg_summary_tokens", "평균 요약 토큰", ".0f"),
        ("avg_compact_seconds", "평균 압축 시간(초)", ".1f"),
    )
    counts = (
        ("rows", "실행", count_fmt),
        ("scored", "지표에 든 실행", count_fmt),
        ("not_compacted", "압축 없던 실행", count_fmt),
        ("failed", "실행 실패", count_fmt),
        ("manual_errors", "수동 압축 실패", count_fmt),
        ("must_not_violations", "must_not 위반", count_fmt),
        ("unknown_refs", "장부 밖 [n]", count_fmt),
        ("skill_duplicates", "스킬 본문 중복", count_fmt),
        ("truncated", "요약 자름", count_fmt),
    )
    print(show(result, rates))
    print(show(result, averages))
    print(show(result, counts))
    for key, label in (("failure_reasons", "실패 원인"), ("fallback_reasons", "대비책 이유")):
        if result.get(key):
            print(f"{label}: " + ", ".join(f"{k} {v}" for k, v in sorted(result[key].items())))
    print("종류 | 지표 실행 | 탐침 정답 | must_keep | must_not 위반 | 평균 압축 | 대비책")
    for kind, group in result.get("by_kind", {}).items():
        values = [
            _format_bench_metric(group.get("scored"), count_fmt),
            _format_bench_metric(group.get("probe_correct_rate"), ".1%"),
            _format_bench_metric(group.get("must_keep_rate"), ".1%"),
            _format_bench_metric(group.get("must_not_violations"), count_fmt),
            _format_bench_metric(group.get("avg_compactions"), ".2f"),
            _format_bench_metric(group.get("fallback_rate"), ".1%"),
        ]
        print(" | ".join([kind, *values]))
    for row in result.get("scenarios", ()):
        correct = {True: "맞음", False: "틀림", None: "판정 없음"}[row["correct"]]
        error = f" · 오류 {row['error']}" if row.get("error") else ""
        print(
            f"{row['id']} (종류 {row['kind']}) · 압축 {row['compactions']} {row['methods'] or ''}"
            f" · 탐침 {correct}"
            f" · must_keep {_format_bench_metric(row['must_keep_rate'], '.0%')}"
            f" · must_not 위반 {row['must_not_violations']}{error}"
        )


def _qa_bench_compact(args: argparse.Namespace) -> int:
    """압축 시나리오 실험. 답변 평가처럼 원격 칸에서 돌리고 탐침을 채점한다."""
    from contextlib import ExitStack, closing

    from mailmgr.app.assembly import open_store
    from mailmgr.app.qa import build_judge, build_runner, release_qa_models
    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.jobs import AlreadyRunningError, RunLock
    from mailmgr.features.qa import compact_bench, evaluation

    if args.rejudge and (args.resume or args.report or args.repeat != 1 or args.prompt or args.no_compact):
        print(
            "--rejudge에는 --report·--resume·--repeat·--prompt·--no-compact를 쓸 수 없습니다", file=sys.stderr
        )
        return 1
    if args.repeat < 1:
        print("평가 반복 횟수는 1 이상이어야 합니다", file=sys.stderr)
        return 1
    prompt_text = None
    prompt_name = "default"
    if args.prompt is not None:
        try:
            prompt_text = args.prompt.read_text(encoding="utf-8").strip()
        except OSError:
            print("요약 지시 파일을 읽지 못했습니다", file=sys.stderr)
            return 1
        if not prompt_text:
            print("요약 지시 파일이 비어 있습니다", file=sys.stderr)
            return 1
        prompt_name = args.prompt.stem
    settings = Settings.from_env()
    if args.data_dir:
        settings = replace(settings, data_dir=args.data_dir.resolve())
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            with closing(store.reader()) as conn:
                scenarios = compact_bench.load_scenarios(conn, args.scenarios)
            if args.rejudge:
                endpoints: tuple[str, ...] = ()
                if args.endpoints is not None:
                    endpoints = _qa_selected_endpoints(
                        args.endpoints, {ep.name: ep for ep in list_endpoints(store.config)}
                    )
                judge = build_judge(settings.data_dir, store.config, mode=args.judge, endpoints=endpoints)
                for report in args.rejudge:
                    out, result = compact_bench.rejudge(report, judge, scenarios)
                    print(f"다시 채점: {out}")
                    _print_compact_bench(result)
                return 0
            lanes = _qa_answer_lanes(args.endpoints, store.config)
            today = (
                datetime.fromisoformat(args.today) if args.today else evaluation.reference_now(args.scenarios)
            )
            if today is not None:
                today = today.astimezone() if today.tzinfo is None else today
                print(f"평가 기준 시각: {today.isoformat()}")
            if args.no_compact:
                skipped = [s.id for s in scenarios if not s.fits_window]
                if skipped:
                    print(f"창에 들지 않는 시나리오는 압축 없이 돌리지 않습니다: {', '.join(skipped)}")
            runtime = SearchRuntime(settings)
            runtime_cleanup = cleanup.enter_context(ExitStack())
            runtime_cleanup.callback(runtime.close)
            _warmup_qa_search(runtime)
            runner = build_runner(settings, runtime, config=store.config, today=today)
            cleanup.callback(runner.close)
            runner.compact_prompt = prompt_text
            judge = build_judge(
                settings.data_dir, store.config, mode=args.judge, endpoints=lanes.endpoints if lanes else ()
            )
            reports = [
                _qa_repeat_report(args.report, index) if args.repeat > 1 else args.report
                for index in range(1, args.repeat + 1)
            ]
            results = []
            try:
                with runner.reserve_evaluation(parallel=lanes is not None and len(lanes.endpoints) > 1):
                    batches = [
                        compact_bench.answer_all(
                            scenarios,
                            runner.run_once,
                            runner.compact_once,
                            repeat=index,
                            prompt=prompt_name,
                            no_compact=args.no_compact,
                            report=report,
                            resume=args.resume,
                            lanes=lanes,
                            cancel_running=runner.stop_evaluation,
                        )
                        for index, report in enumerate(reports, 1)
                    ]
                runtime_cleanup.close()
                release_qa_models(store)
                for index, batch in enumerate(batches, 1):
                    evaluation.judge_pending_rows(batch, judge)
                    result = compact_bench.finish(batch)
                    results.append(result)
                    if args.repeat > 1:
                        print(f"{index}/{args.repeat}회")
                    _print_compact_bench(result)
            except KeyboardInterrupt:
                runner.stop_evaluation()
                raise
            if args.repeat > 1:
                combined = compact_bench.aggregate(results)
                _write_qa_repeat_summary(args.report, combined)
                print(f"{args.repeat}회 평균")
                _print_compact_bench(combined)
            return 0
    except KeyboardInterrupt:
        print("압축 실험을 중지했습니다. --resume으로 보고서에서 이어갈 수 있습니다", file=sys.stderr)
        return 130
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중입니다. 종료한 뒤 평가하세요", file=sys.stderr)
        return 1
    except _QaEndpointSelectionError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (ValueError, evaluation.QaFileError) as exc:
        print(f"압축 실험에 실패했습니다: {exc}", file=sys.stderr)
        return 1


def _llm(args: argparse.Namespace) -> int:
    creds: CredentialStore = WindowsCredentialStore()
    if args.llm_cmd == "set-key":
        secret = getpass.getpass(f"{args.name} API 키: ").strip()
        if not secret:
            print("빈 값이라 저장하지 않았다", file=sys.stderr)
            return 1
        creds.set(args.name, secret)
        print(f"저장함: Windows 자격 증명 관리자 > 일반 자격 증명 > mailmgr:{args.name}")
        return 0
    if args.llm_cmd == "delete-key":
        creds.delete(args.name)
        print(f"삭제함: mailmgr:{args.name}")
        return 0
    if args.base_url is None and args.kind == EndpointKind.GEMINI:
        # 대화 호출은 공식 Google API로 가고 이 주소는 모델 목록 조회에만 쓴다.
        args.base_url = GEMINI_BASE_URL
    if args.base_url is None and args.kind not in CLI_KINDS:
        print("--base-url이 필요하다", file=sys.stderr)
        return 1
    cred_name = args.credential
    if args.key_env:
        creds, cred_name = EnvCredentialStore(), args.key_env
        if creds.get(cred_name) is None:
            print(f"환경 변수가 비어 있다: {cred_name} (uv run --env-file .env ...)", file=sys.stderr)
            return 1
    elif cred_name and creds.get(cred_name) is None:
        print(f"자격 증명이 없다: mailmgr:{cred_name} (먼저 set-key)", file=sys.stderr)
        return 1
    ep = Endpoint(
        name=cred_name or "test",
        kind=EndpointKind(args.kind),
        base_url=args.base_url or ("claude" if args.kind == EndpointKind.CLAUDE_CLI else "codex"),
        credential_name=cred_name,
    )
    gw = LlmGateway(creds)
    ok, seconds, detail = gw.test_endpoint(ep, args.model, effort=args.effort)
    print(f"{'성공' if ok else '실패'} ({seconds}초): {detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    main()
