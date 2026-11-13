"""상태 확인은 연결을 재사용하고 설정 변경 때만 오류를 다시 검사한다."""

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.store import Store


def test_health_reuses_connection_and_rechecks_only_changed_files(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    with (
        patch.object(SearchRuntime, "start_warmup"),
        patch.object(BuildWorker, "start"),
        TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client,
        patch.object(server, "load_rules", wraps=server.load_rules) as rules,
        patch.object(server, "list_stages", wraps=server.list_stages) as stages,
        patch.object(ConfigStore, "errors", autospec=True, side_effect=ConfigStore.errors) as errors,
        patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as reads,
        patch.object(Store, "reader", side_effect=AssertionError("요청 중 새 읽기 연결")),
        patch.object(Store, "__init__", side_effect=AssertionError("요청 중 새 저장소")),
    ):
        assert client.get("/api/health").json()["config_errors"] == []
        counts = (rules.call_count, stages.call_count, errors.call_count)
        read_count = reads.call_count
        assert counts == (1, 1, 1)
        for _ in range(3):
            assert client.get("/api/health").json()["config_errors"] == []
        assert (rules.call_count, stages.call_count, errors.call_count) == counts
        assert reads.call_count == read_count
        (settings.config_dir / "rules.yaml").write_text("rules: [broken", encoding="utf-8")
        response = client.get("/api/health")
        assert response.status_code == 200
        assert any(error["file"].endswith("rules.yaml") for error in response.json()["config_errors"])
        assert (rules.call_count, stages.call_count, errors.call_count) == (2, 2, 2)
        assert reads.call_count > read_count
        read_count = reads.call_count
        client.get("/api/health")
        assert (rules.call_count, stages.call_count, errors.call_count) == (2, 2, 2)
        assert reads.call_count == read_count
        (settings.config_dir / "rules.yaml").write_text("version: 1\nrules: []\n", encoding="utf-8")
        assert client.get("/api/health").json()["config_errors"] == []
        prompt = settings.config_dir / "prompts/query_rewrite.md"
        prompt.parent.mkdir(exist_ok=True)
        prompt.write_bytes(b"\xff")
        assert any(
            error["file"].endswith("query_rewrite.md")
            for error in client.get("/api/health").json()["config_errors"]
        )
        prompt.unlink()
        assert client.get("/api/health").json()["config_errors"] == []
