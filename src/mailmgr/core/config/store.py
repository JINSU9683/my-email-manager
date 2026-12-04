"""짧은 프로세스 잠금·원자적 교체·마지막 정상값을 제공하는 파일 저장소."""

from __future__ import annotations

import copy
import os
import re
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from io import StringIO
from pathlib import Path
from time import sleep
from typing import Any, cast

from pydantic import BaseModel, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from mailmgr.core.config.models import SettingsDocument


def default_config_dir() -> Path:
    if value := os.environ.get("MAILMGR_CONFIG_DIR"):
        return Path(value)
    base = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    return base / "MailManager/config"


@lru_cache(maxsize=64)
def _store(directory: Path) -> ConfigStore:
    return ConfigStore(directory)


def default_config_store() -> ConfigStore:
    return _store(default_config_dir().resolve())


def config_store(directory: Path) -> ConfigStore:
    return _store(directory.resolve())


@dataclass(frozen=True)
class ConfigError:
    file: str
    line: int
    message: str


class ConfigBrokenError(ValueError):
    """편집 중인 잘못된 파일을 화면 저장으로 덮어쓰지 않는다."""


class ConfigStore:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self._cache: dict[str, tuple[tuple[int, int] | None, Any]] = {}
        self._errors: dict[str, ConfigError] = {}
        self._models: dict[str, type[BaseModel]] = {"settings.yaml": SettingsDocument}
        self._mutex = threading.RLock()

    def path(self, name: str) -> Path:
        path = (self.config_dir / name).resolve()
        if not path.is_relative_to(self.config_dir.resolve()):
            raise ValueError("설정 폴더 밖의 경로입니다")
        return path

    @contextmanager
    def locked(self) -> Iterator[None]:
        with self._mutex:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            with self.path("config.lock").open("a+b") as fp:
                fp.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fp.seek(0)
                    if sys.platform == "win32":
                        msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)

    def _stamp(self, name: str) -> tuple[int, int] | None:
        try:
            stat = self.path(name).stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    def read_yaml(self, name: str, model: type[BaseModel] | None = None) -> dict[str, Any]:
        with self._mutex:
            return copy.deepcopy(self._document(name, model))

    def _document(self, name: str, model: type[BaseModel] | None = None) -> dict[str, Any]:
        """캐시한 문서 그대로(복사 없음). 고치지 말고 필요한 부분만 복사한다. _mutex 안에서 부른다."""
        if model is not None:
            self._models[name] = model
        stamp = self._stamp(name)
        if name in self._cache and self._cache[name][0] == stamp:
            return cast(dict[str, Any], self._cache[name][1])
        doc: Any = {"version": 1}
        try:
            if stamp is not None:
                doc = YAML(typ="rt").load(self.path(name).read_text(encoding="utf-8"))
            schema = self._models.get(name)
            if schema:
                schema.model_validate(doc)
            elif not isinstance(doc, dict):
                raise ValueError("YAML 루트는 매핑이어야 합니다")
        except (YAMLError, ValidationError, ValueError, OSError) as exc:
            mark = getattr(exc, "problem_mark", None)
            line = mark.line + 1 if mark else 1
            message = "설정 파일을 읽을 수 없습니다"
            if isinstance(exc, ValidationError):
                error = exc.errors(include_input=False, include_url=False)[0]
                reasons = {
                    "bool_type": "참/거짓 값을 입력하세요",
                    "missing": "필수 항목이 없습니다",
                    "extra_forbidden": "알 수 없는 항목입니다",
                    "string_type": "문자열을 입력하세요",
                    "int_type": "정수를 입력하세요",
                    "float_type": "숫자를 입력하세요",
                    "dict_type": "이름과 값으로 된 매핑을 입력하세요",
                    "list_type": "목록을 입력하세요",
                    "literal_error": "허용된 값이 아닙니다",
                    "string_pattern_mismatch": "이름 또는 시간 형식이 올바르지 않습니다",
                }
                reason = reasons.get(error["type"], "설정 값의 형식과 범위를 확인하세요")
                if error["type"] == "value_error":
                    reason = error["msg"].removeprefix("Value error, ")
                message = ".".join(map(str, error["loc"])) + ": " + reason
                node = doc
                for part in error["loc"]:
                    try:
                        locator = node.lc
                        location = locator.key(part) if isinstance(node, dict) else locator.item(part)
                        line = location[0] + 1
                        node = node[part]
                    except (AttributeError, KeyError, IndexError, TypeError):
                        break
            elif isinstance(exc, YAMLError):
                message = "YAML 형식 오류"
            self._errors[name] = ConfigError(str(self.path(name)), line, message)
            return cast(dict[str, Any], self._cache[name][1]) if name in self._cache else {"version": 1}
        self._errors.pop(name, None)
        self._cache[name] = stamp, doc
        return cast(dict[str, Any], doc)

    def _atomic_write(self, name: str, text: str) -> None:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".config-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            for attempt in range(20):
                try:
                    os.replace(temporary, path)  # noqa: PTH105 - 명시적인 원자적 교체 경계
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    # Windows 편집기·다른 프로세스의 짧은 읽기 핸들이 닫히기를 기다린다.
                    sleep(0.01)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def update_yaml(
        self, name: str, update: Callable[[dict[str, Any]], Any], model: type[BaseModel] | None = None
    ) -> Any:
        with self.locked():
            doc = self.read_yaml(name, model)
            if name in self._errors:
                raise ConfigBrokenError(self._errors[name].message)
            result = update(doc)
            if schema := self._models.get(name):
                schema.model_validate(doc)
            stream = StringIO()
            yaml = YAML(typ="rt")
            yaml.allow_unicode = True
            yaml.dump(doc, stream)
            self._atomic_write(name, stream.getvalue())
            self._cache[name] = self._stamp(name), copy.deepcopy(doc)
            return result

    def get(self, key: str, default: Any = None) -> Any:
        # 키 하나를 읽을 때 문서 전체를 복사하지 않는다. 적재 스레드도 자주 불러 잠금을 오래 쥐었다.
        with self._mutex:
            value: Any = self._document("settings.yaml")
            for part in key.split("."):
                if not isinstance(value, dict) or part not in value:
                    return default
                value = value[part]
            return copy.deepcopy(value)

    def set(self, key: str, value: Any) -> None:
        def update(doc: dict[str, Any]) -> None:
            node = doc
            parts = key.split(".")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value

        self.update_yaml("settings.yaml", update)

    def read_text(self, name: str, default: str = "") -> str:
        with self._mutex:
            stamp = self._stamp(name)
            if stamp is None:
                self._cache.pop(name, None)
                self._errors.pop(name, None)
                return default
            if name in self._cache and self._cache[name][0] == stamp:
                return str(self._cache[name][1])
            try:
                text = re.sub(r"(?:\r?\n[ \t]*)+$", "", self.path(name).read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                self._errors[name] = ConfigError(str(self.path(name)), 1, "UTF-8 파일을 읽을 수 없습니다")
                return str(self._cache[name][1]) if name in self._cache else default
            self._errors.pop(name, None)
            self._cache[name] = stamp, text
            return text

    def write_text(self, name: str, text: str | None) -> None:
        with self.locked():
            self.read_text(name)
            if name in self._errors:
                raise ConfigBrokenError(self._errors[name].message)
            if text is None:
                self.path(name).unlink(missing_ok=True)
            else:
                self._atomic_write(name, re.sub(r"(?:\r?\n[ \t]*)+$", "", text))
            self._cache.pop(name, None)

    def errors(self) -> list[ConfigError]:
        for name, model in list(self._models.items()):
            self.read_yaml(name, model)
        for name in list(self._errors):
            if name.endswith(".md"):
                self.read_text(name)
        return list(self._errors.values())
