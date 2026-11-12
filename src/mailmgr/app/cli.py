"""명령줄 진입점.

- `mailmgr serve`: 로컬 웹 서버
- `mailmgr llm set-key|delete-key <이름>`: endpoint API 키를 Windows 자격 증명 관리자에 저장·삭제
- `mailmgr llm test`: endpoint 연결 시험(메일 내용 없는 짧은 요청만 보낸다).
  개발 PC에서는 `--key-env`로 환경 변수의 키를 쓸 수 있다(SECURITY.md 예외)

작업 스케줄러는 `mailmgr run hourly|nightly`와 `mailmgr notify`를 부른다.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from dataclasses import replace
from pathlib import Path

import uvicorn

from mailmgr.app.config import BIND_HOST, Settings
from mailmgr.app.server import create_app
from mailmgr.core.llm import (
    CredentialStore,
    DataClass,
    Endpoint,
    EndpointKind,
    EnvCredentialStore,
    LlmGateway,
    WindowsCredentialStore,
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mailmgr")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="로컬 웹 서버 실행(127.0.0.1 전용)")
    serve.add_argument("--port", type=int, help="포트(기본 8765)")
    serve.add_argument("--dev", action="store_true", help="Vite 개발 서버(5173)의 Origin 허용")
    serve.add_argument("--data-dir", type=Path, help="데이터 폴더")
    run = sub.add_parser("run", help="정기 수집·야간 처리·지금 동기화")
    run.add_argument("kind", choices=["hourly", "nightly", "sync"])
    run.add_argument("--data-dir", type=Path, help="데이터 폴더")

    llm = sub.add_parser("llm", help="LLM endpoint 키 관리와 연결 시험").add_subparsers(
        dest="llm_cmd", required=True
    )
    set_key = llm.add_parser("set-key", help="API 키 저장(입력은 화면에 보이지 않는다)")
    set_key.add_argument("name", help="자격 증명 이름(예: deepseek)")
    del_key = llm.add_parser("delete-key", help="API 키 삭제")
    del_key.add_argument("name")
    test = llm.add_parser("test", help="연결 시험")
    test.add_argument("--kind", choices=[k.value for k in EndpointKind], required=True)
    test.add_argument("--base-url", help="endpoint 주소. codex_exec는 실행 파일 이름(기본 codex)")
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
    repair = sub.add_parser("repair", help="기존 자료 보정").add_subparsers(dest="repair_cmd", required=True)
    subjects = repair.add_parser("restored-subjects", help="재정규화 없이 복원 메일 제목 보정")
    subjects.add_argument("--data-dir", type=Path, help="데이터 폴더")
    for command_parser in (parser, serve, run, set_key, del_key, test, notify, restored, subjects):
        command_parser.add_argument("--config-dir", type=Path, help="설정 폴더")
    # 공통 옵션은 명령 앞뒤와 하위 명령 뒤에서 모두 받는다.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config-dir", type=Path, help="설정 폴더")
    common_args, remaining = common.parse_known_args(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(remaining)
    if common_args.config_dir:
        os.environ["MAILMGR_CONFIG_DIR"] = str(common_args.config_dir.resolve())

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
        uvicorn.run(create_app(settings), host=BIND_HOST, port=settings.port, log_level="info")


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
    if args.base_url is None and args.kind != EndpointKind.CODEX_EXEC:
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
        base_url=args.base_url or "codex",
        allowed=frozenset({DataClass.PUBLIC}),
        credential_name=cred_name,
    )
    gw = LlmGateway(creds, Settings.from_env().data_dir / "logs")
    ok, seconds, detail = gw.test_endpoint(ep, args.model, effort=args.effort)
    print(f"{'성공' if ok else '실패'} ({seconds}초): {detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    main()
