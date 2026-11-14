"""질문 러너의 조립. 기능 모듈은 이곳에서만 서로 연결한다."""

from collections.abc import Callable

from mailmgr.app.config import Settings
from mailmgr.app.qa_llm import QaLlm
from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.llm import LlmGateway, WindowsCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.qa.ports import Deps
from mailmgr.features.qa.runner import QaRunner


def build_runner(
    settings: Settings,
    runtime: SearchRuntime,
    *,
    config: ConfigStore | None = None,
    activity: Callable[[], None] = lambda: None,
) -> QaRunner:
    selected_config = config or runtime.config

    def deps(store: Store) -> Deps:
        conn = store.reader()
        store.on_close(conn.close)
        read = QaReader(conn, settings.data_dir, selected_config)
        search = QaSearch(conn, runtime.service(conn), read)
        llm = QaLlm(
            store,
            LlmGateway(WindowsCredentialStore(), settings.data_dir / "logs", config=selected_config),
            runtime.lease,
        )
        return Deps(read, search, llm)

    return QaRunner(settings.data_dir, deps, config=selected_config, activity=activity)
