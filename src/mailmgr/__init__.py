"""Outlook 메일을 로컬에서 정리해 검색·질의응답을 돕는 1인용 이메일 매니저."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("mailmgr")
except PackageNotFoundError:  # 설치하지 않고 소스에서 바로 실행할 때
    __version__ = "0.0.0"
