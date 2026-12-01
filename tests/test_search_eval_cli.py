import json
from types import SimpleNamespace

import pytest

from features.search.conftest import FakeEmbedding, add_mail, indexer, run_index
from mailmgr.app import cli, search_runtime
from mailmgr.app.assembly import open_eval_store, open_store
from mailmgr.core.jobs import RunLock
from mailmgr.features.search.query import SearchService


@pytest.fixture
def search_store(tmp_path, monkeypatch):
    store = open_store(tmp_path / "data", tmp_path / "config")
    evaluation = open_eval_store(store.data_dir, store.config.config_dir)
    with store.batch() as conn:
        add_mail(conn, 1, body="합성비공개예산 검토 결과와 긴 의견을 공유합니다.")
        conn.execute("UPDATE mail SET internet_message_id='<synthetic@example.test>' WHERE id=1")
    evaluation.writer.execute(
        "INSERT INTO search_eval_question VALUES('q','합성비공개예산','[1]','body','user',1)"
    )
    embedding = FakeEmbedding()
    run_index(indexer(store, embedding)[0])

    class Runtime:
        def __init__(self, settings):
            assert settings.config_dir == store.config.config_dir
            self.embedding = SimpleNamespace(query_ready=False)
            self.closed = False

        def start_warmup(self):
            self.embedding.query_ready = True

        def service(self, conn):
            assert self.embedding.query_ready
            return SearchService(embedding)

        def close(self):
            self.closed = True

    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    yield evaluation
    evaluation.close()
    store.close()


def arguments(store):
    return ["search", "eval", "--data-dir", str(store.data_dir), "--config-dir", str(store.config.config_dir)]


def test_search_eval_cli_prints_numbers_only_and_writes_json(search_store, capsys, tmp_path):
    report = tmp_path / "search.json"
    cli.main([*arguments(search_store), "--mode", "keyword", "--json", str(report)])
    output = capsys.readouterr()
    assert "1" in output.out and output.err == ""
    assert "합성비공개예산" not in output.out
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["count"] == 1 and payload["recall_at_10"] == 1.0
    assert payload["all_recall_at_10"] == payload["coverage_at_10"] == 1.0
    assert payload["per_question"]["q"]["hit"] is True
    assert "합성비공개예산" not in report.read_text(encoding="utf-8")
    assert "settings" not in payload and "started_at" not in payload
    settings = json.loads(search_store.writer.execute("SELECT settings FROM search_eval_run").fetchone()[0])
    assert settings["rewrite"] is False and settings["rerank"] is False


def test_search_eval_cli_rejects_import_sample_with_qa_file(search_store, capsys, tmp_path):
    with pytest.raises(SystemExit) as error:
        cli.main([*arguments(search_store), "--import-sample", str(tmp_path), "--qa-file", "private.json"])
    assert error.value.code != 0
    assert search_store.writer.execute("SELECT count(*) FROM search_eval_run").fetchone()[0] == 0
    assert "Traceback" not in capsys.readouterr().err


def test_search_eval_cli_refuses_while_another_run_holds_lock(search_store, capsys):
    with RunLock(search_store.data_dir), pytest.raises(SystemExit) as error:
        cli.main(arguments(search_store))
    assert error.value.code == 1
    assert "실행 중" in capsys.readouterr().err
    assert search_store.writer.execute("SELECT count(*) FROM search_eval_run").fetchone()[0] == 0


def test_search_eval_cli_multiple_qa_files_and_followups_leave_question_table(search_store, tmp_path):
    paths = []
    for n in (1, 2):
        path = tmp_path / f"questions-{n}.json"
        path.write_text(
            json.dumps(
                [
                    {
                        "id": f"Q-{n}",
                        "type": "reply_context",
                        "question": "합성비공개예산",
                        "evidence": [{"message_id": "<synthetic@example.test>"}],
                    },
                    {
                        "id": f"F-{n}",
                        "type": "followup",
                        "turns": [
                            {
                                "question": "합성비공개예산",
                                "evidence": [{"message_id": "<synthetic@example.test>"}],
                            },
                            {
                                "question": "합성비공개예산",
                                "evidence": [{"message_id": "<synthetic@example.test>"}],
                            },
                        ],
                    },
                ]
            ),
            encoding="utf-8",
        )
        paths.extend(["--qa-file", str(path)])
    report = tmp_path / "report.json"
    cli.main([*arguments(search_store), *paths, "--mode", "keyword", "--json", str(report)])
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["count"] == 2 and set(payload["per_question"]) == {"Q-1", "Q-2"}
    assert search_store.writer.execute("SELECT id FROM search_eval_question").fetchall()[0][0] == "q"
    assert search_store.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 1


def test_search_eval_cli_import_sample(search_store, tmp_path):
    (tmp_path / "ground_truth_synthetic.json").write_text(
        json.dumps({"messages": [{"id": "M-1", "internet_message_id": "<synthetic@example.test>"}]}),
        encoding="utf-8",
    )
    (tmp_path / "qa_synthetic.json").write_text(
        json.dumps(
            [{"id": "S-1", "type": "body", "question": "합성비공개예산", "evidence": [{"message_id": "M-1"}]}]
        ),
        encoding="utf-8",
    )
    cli.main([*arguments(search_store), "--import-sample", str(tmp_path), "--mode", "keyword"])
    assert (
        search_store.writer.execute(
            "SELECT count(*) FROM search_eval_question WHERE source='sample'"
        ).fetchone()[0]
        == 1
    )
    assert search_store.writer.execute("SELECT count(*) FROM search_eval_run").fetchone()[0] == 1


def test_search_eval_cli_hides_file_errors(search_store, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main([*arguments(search_store), "--qa-file", "합성비공개예산.json"])
    assert error.value.code == 1
    output = capsys.readouterr()
    assert "합성비공개예산" not in output.err and "Traceback" not in output.err
