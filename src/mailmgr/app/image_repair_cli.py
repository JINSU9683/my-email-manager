"""기존 이미지 해석을 바꾸고 연결된 파생 자료를 다시 만드는 관리 명령."""

import sys
from contextlib import ExitStack

from mailmgr.app.assembly import gateway, open_store, pin_embedding
from mailmgr.app.cli import _expand_qa_endpoints
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.jobs import AlreadyRunningError, JobRunner, JobState, RunLock
from mailmgr.core.llm import load_stage
from mailmgr.core.llm.config import list_endpoints
from mailmgr.features.interpretation.okf import InterpretationWriter
from mailmgr.features.interpretation.repair import reinterpret_images
from mailmgr.features.interpretation.service import ELIGIBLE, FILES, VISION_STAGE, FilesJob
from mailmgr.features.search.service import INDEX, IndexJob
from mailmgr.features.triage.service import current_state


def selected_endpoints(value: str | None, config: ConfigStore) -> tuple[str, ...]:
    if value is None:
        return ()
    return _expand_qa_endpoints(value, {ep.name for ep in list_endpoints(config)})


def reinterpret_images_command(settings: Settings, selection: str | None) -> int:
    if not (settings.data_dir / "mail.db").is_file():
        print("데이터베이스를 찾을 수 없습니다", file=sys.stderr)
        return 1
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            try:
                endpoints = selected_endpoints(selection, store.config)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            runtime = SearchRuntime(settings)
            cleanup.callback(runtime.close)
            llm = gateway(settings)
            vision = load_stage(store.config, VISION_STAGE)
            if "ollama" in (endpoints or (vision.endpoint,)):
                runtime.lease.acquire("ollama", vision.model)
            try:
                updates = reinterpret_images(store, llm, endpoints)
            finally:
                runtime.lease.release("ollama")
            print(f"이미지 해석 갱신 {len(updates.hashes)}장 · 이전 해석 유지 {updates.failed}장")
            if not updates.hashes:
                return int(bool(updates.failed))

            def acquire(stage: str) -> None:
                configured = load_stage(store.config, stage)
                if configured.endpoint == "ollama":
                    runtime.lease.acquire("ollama", configured.model)

            files = FilesJob(store.blobs, current_state, llm, acquire_model=acquire)
            index = IndexJob(runtime.index_embedding, current_state, pin_embedding, runtime.lease)
            runner = JobRunner(store, {FILES: files, INDEX: index})
            try:
                summary_job = runner.submit(FILES, {"image_summary_hashes": updates.hashes})
                summary_state = runner.run(summary_job)
            finally:
                runtime.lease.release("ollama")
            summary_failures = sum(
                store.writer.execute(
                    "SELECT 1 FROM image_summary WHERE blob_hash=? AND status='done'", (digest,)
                ).fetchone()
                is None
                for digest in updates.hashes
            )
            mail_ids = [mid for mid in updates.mail_ids if current_state(store.writer, mid) in ELIGIBLE]
            writer = InterpretationWriter(store.writer, settings.data_dir / "okf", current_state)
            for mid in mail_ids:
                writer.render(mid)

            index_state = JobState.DONE
            if mail_ids:
                runtime.bind_tokenizer()
                runtime.configure(store.writer)
                index_job = runner.submit(INDEX, {"mail_ids": mail_ids})
                index_state = runner.run(index_job)
            print(
                f"이미지 요약 실패 {summary_failures}장 · 검색 색인 {index_state.value}"
                f" · 대상 메일 {len(mail_ids)}통"
            )
            incomplete = summary_state != JobState.DONE or index_state != JobState.DONE
            return int(bool(updates.failed or summary_failures or incomplete))
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중이어서 이미지 해석을 바꾸지 않았습니다", file=sys.stderr)
    except (OSError, ValueError, RuntimeError):
        print("이미지 재해석 작업을 끝내지 못했습니다. 설정과 작업 기록을 확인하세요", file=sys.stderr)
    return 1
