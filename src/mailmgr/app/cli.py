"""명령줄 진입점: `mailmgr serve`.

작업 스케줄러가 부를 `mailmgr run hourly|nightly`는 작업 실행기(3단계)와 함께 추가한다.
"""

from __future__ import annotations

import argparse

import uvicorn

from mailmgr.app.config import BIND_HOST, Settings
from mailmgr.app.server import create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mailmgr")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="로컬 웹 서버 실행(127.0.0.1 전용)")
    serve.add_argument("--port", type=int, help="포트(기본 8765)")
    serve.add_argument("--dev", action="store_true", help="Vite 개발 서버(5173)의 Origin 허용")
    args = parser.parse_args(argv)

    if args.command == "serve":
        settings = Settings.from_env()
        if args.port or args.dev:
            settings = Settings(
                port=args.port or settings.port,
                data_dir=settings.data_dir,
                web_dist=settings.web_dist,
                dev=args.dev or settings.dev,
            )
        uvicorn.run(create_app(settings), host=BIND_HOST, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
