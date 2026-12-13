"""합성 서버와 가짜 모델로 에이전트 설정·평가·사용자 프로필을 검증한다."""

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from mailmgr.app.assembly import open_eval_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.features.qa.domain.answer import Answer
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.runner import QaRunner
from mailmgr.features.triage.mailbox import OwnerIdentity

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_weekday_and_weekend_ai_windows_save_independently(screen):
    from playwright.sync_api import expect

    page, _ = screen
    page.get_by_role("tab", name="일정", exact=True).click()
    weekday = page.get_by_role("group", name="평일 (월~금)")
    weekend = page.get_by_role("group", name="주말 (토·일)")
    weekday_start = weekday.get_by_label("시작 시각")
    weekend_start = weekend.get_by_label("시작 시각")
    weekend_end = weekend.get_by_label("끝 시각")
    save = page.get_by_role("button", name="AI 정리 시간대 저장")
    expect(weekday_start).to_have_value("02:00")
    weekday_start.fill("22:00")
    weekend_start.fill("09:00")
    weekend_end.fill("09:00")
    expect(save).to_be_disabled()
    weekend_end.fill("16:00")
    save.click()
    expect(page.get_by_text("AI 정리 시간대를 저장했습니다.", exact=False)).to_be_visible()

    page.reload()
    page.get_by_role("tab", name="일정", exact=True).click()
    expect(weekday_start).to_have_value("22:00")
    expect(weekday.get_by_label("끝 시각")).to_have_value("07:00")
    expect(weekend_start).to_have_value("09:00")
    expect(weekend_end).to_have_value("16:00")


AGENTS = [
    "qa_main",
    "qa_semantic_search",
    "qa_explore",
    "qa_verify",
    "qa_inquiry",
    "qa_compact",
    "qa_coverage",
    "qa_route",
]

# 에이전트 탭에는 질문 여덟 단계와 이슈 카드 단계가 나온다. "여덟 단계에 적용"은 질문 단계만 바꾼다.
AGENT_TAB = [*AGENTS, "thread_card_issues"]


@pytest.fixture
def screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    from playwright.sync_api import sync_playwright

    import mailmgr.app.profile_api as profile_api

    monkeypatch.setenv("MAILMGR_QA_TRACE", "1" if getattr(request, "param", False) else "0")
    monkeypatch.setattr(
        profile_api,
        "owner_identity",
        lambda *_: OwnerIdentity(("detected@x",), ("자동 이름",), ("detected@x",), ("자동 이름",)),
    )

    def fake_run(*_):
        time.sleep(0.6)
        return RunResult(Answer("", (), (), "unknown", 0), Ledger(), {}, 1, 1, 0)

    monkeypatch.setattr(QaRunner, "run_once", fake_run)
    # 이 PC의 Ollama가 켜져 있으면 실제로 모델을 내리므로 부르지 않는다.
    monkeypatch.setattr("mailmgr.app.qa_eval_api.release_qa_models", lambda store: None)
    store = open_eval_store(tmp_path / "data")
    with store.batch() as conn:
        for i in range(3):
            conn.execute(
                "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source)"
                " VALUES (?, '합성 질문', '[]', 'unresolved', 'user')",
                (str(i),),
            )
    store.close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(data_dir=tmp_path / "data", port=port)),
            host="127.0.0.1",
            port=port,
            access_log=False,
            log_level="critical",
            timeout_graceful_shutdown=5,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(5000)
            page.goto(f"http://127.0.0.1:{port}/#settings")
            yield page, f"http://127.0.0.1:{port}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def agent(page):
    page.get_by_role("tab", name="에이전트", exact=True).click()
    page.get_by_label("시스템 프롬프트", exact=True).wait_for()


def stages(page, base):
    items = page.request.get(base + "/api/llm/stages").json()["items"]
    return [next(s for s in items if s["stage"] == stage) for stage in AGENTS]


@pytest.fixture
def long_config_path(screen):
    page, _ = screen
    config_dir = "C:\\Users\\tester\\AppData\\Local\\Temp\\" + "long_config_folder_" * 6
    page.route(
        "**/api/settings/config", lambda route: route.fulfill(json={"config_dir": config_dir, "errors": []})
    )
    page.reload()
    page.get_by_role("tab", name="데이터 관리", exact=True).click()
    page.locator("#config-errors code").get_by_text(config_dir, exact=True).wait_for()
    return screen


def test_agent_tab_lists_its_stages_and_llm_tab_hides_them(screen):
    page, _ = screen
    agent(page)
    assert (
        page.get_by_label("단계 선택").locator("option").evaluate_all("els => els.map(e => e.value)")
        == AGENT_TAB
    )
    for stage in AGENT_TAB:
        page.get_by_label("단계 선택").select_option(stage)
        page.get_by_label("시스템 프롬프트", exact=True).wait_for()
    page.get_by_role("tab", name="LLM 단계", exact=True).click()
    # 이전 탭의 프롬프트도 잠시 보이므로 새 단계 영역이 준비될 때까지 기다린다.
    page.get_by_role("region", name="LLM 단계 설정", exact=True).get_by_label(
        "시스템 프롬프트", exact=True
    ).wait_for()
    # qa_image·qa_eval_judge는 일반 단계다. 에이전트 묶음(AGENT_TAB)만 분리한다.
    assert set(AGENT_TAB).isdisjoint(
        page.get_by_label("단계 선택").locator("option").evaluate_all("els => els.map(e => e.value)")
    )


def test_tool_mode_select_saves(screen):
    from playwright.sync_api import expect

    page, base = screen
    agent(page)
    page.get_by_label("도구 호출 방식").select_option("json")
    page.get_by_role("button", name="단계 저장", exact=True).click()
    page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
    assert stages(page, base)[0]["tool_mode"] == "json"
    page.reload()
    agent(page)
    expect(page.get_by_label("도구 호출 방식")).to_have_value("json")


def test_thinking_toggle_saves(screen):
    from playwright.sync_api import expect

    page, base = screen
    agent(page)
    # 로컬 Ollama 메인 기본값은 생각 끔이다.
    expect(page.get_by_label("생각(추론)")).to_have_value("false")
    page.get_by_label("생각(추론)").select_option("true")
    page.get_by_role("button", name="단계 저장", exact=True).click()
    page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
    assert stages(page, base)[0]["thinking"] is True
    page.reload()
    agent(page)
    expect(page.get_by_label("생각(추론)")).to_have_value("true")


def test_bulk_change_updates_all_eight(screen):
    page, base = screen
    assert page.request.post(
        base + "/api/llm/endpoints",
        data={"name": "company", "kind": "openai", "base_url": "http://127.0.0.1:9/v1"},
    ).ok
    assert page.request.post(base + "/api/llm/models", data={"endpoint": "company", "model": "fake-agent"}).ok
    before = stages(page, base)
    agent(page)
    # 마법사와 같은 선택기: 지금 질문 단계가 쓰는 모델을 보인다(2026-11-26).
    page.get_by_text("지금 질문 단계 모델: ollama · gemma4:e4b", exact=True).wait_for()
    page.get_by_label("한꺼번에 바꿀 연결").select_option("company")
    page.get_by_label("한꺼번에 바꿀 모델").select_option("fake-agent")
    page.get_by_role("button", name="여덟 단계에 적용", exact=True).click()
    page.get_by_text("여덟 단계의 연결과 모델을 바꿨습니다.", exact=True).wait_for()
    page.get_by_text("지금 질문 단계 모델: company · fake-agent", exact=True).wait_for()
    after = stages(page, base)
    assert len(after) == 8 and all((s["endpoint"], s["model"]) == ("company", "fake-agent") for s in after)
    assert [s["system_prompt"] for s in after] == [s["system_prompt"] for s in before]
    assert page.get_by_label("단계 연결").input_value() == "company"


def test_limits_out_of_range_shows_field_and_reason(screen):
    page, base = screen
    agent(page)
    page.get_by_label("메인 에이전트 호출 상한").fill("21")
    page.get_by_role("button", name="실행 한도 저장").click()
    page.get_by_text("메인 에이전트 호출 상한: 2~20", exact=False).wait_for()
    page.get_by_label("메인 에이전트 호출 상한").fill("10")
    page.get_by_label("시간 상한(초)").fill("19")
    page.get_by_role("button", name="실행 한도 저장").click()
    page.get_by_text("시간 상한: 20~600", exact=False).wait_for()
    page.get_by_label("시간 상한(초)").fill("120")
    page.get_by_label("자동 압축 시점(%)").fill("0")
    page.get_by_role("button", name="실행 한도 저장").click()
    page.get_by_text("자동 압축 시점(%): 1~100", exact=False).wait_for()
    page.get_by_label("자동 압축 시점(%)").fill("90")
    page.get_by_label("동시 실행 수").fill("9")
    page.get_by_role("button", name="실행 한도 저장").click()
    page.get_by_text("동시 실행 수: 1~8", exact=False).wait_for()
    page.get_by_label("동시 실행 수").fill("2")
    page.get_by_role("button", name="실행 한도 저장").click()
    page.get_by_text("실행 한도를 저장했습니다.", exact=True).wait_for()
    assert page.request.get(base + "/api/qa/settings").json()["limits"] == {
        "max_calls": 10,
        "time_limit_s": 120,
        "evidence_mode": "grader",
        # 2026-11-29 서브 에이전트 동시 실행 설정(79bbe1f)이 더한 값. 이 화면은 그대로 둔다.
        "parallel_subagents": "off",
        # 2026-12-01 문맥 관리(자동 압축)와 동시 실행 설정.
        "auto_compact": True,
        "auto_compact_pct": 90,
        "max_concurrent": 2,
    }


@pytest.mark.parametrize("screen", [False, True], indirect=True)
def test_trace_status_is_read_only(screen):
    page, base = screen
    agent(page)
    section = page.get_by_role("region", name="상세 기록")
    trace = page.request.get(base + "/api/qa/settings").json()["trace"]
    section.get_by_text("상세 기록 켜짐" if trace["enabled"] else "상세 기록 꺼짐", exact=True).wait_for()
    directory = trace["directory"]
    assert directory in section.inner_text()
    assert section.locator("input, select, button").count() == 0
    # 설명은 제목 옆 (i)를 눌러야 보인다(2026-12-01 사용자 결정).
    assert "MAILMGR_QA_TRACE=1" not in section.inner_text()
    section.get_by_role("button", name="설명").click()
    assert "MAILMGR_QA_TRACE=1" in section.inner_text()


def test_legacy_trace_settings_describe_environment_only_switch(screen):
    from playwright.sync_api import expect

    page, base = screen
    settings = page.request.get(base + "/api/qa/settings").json()
    settings["trace"] = {"enabled": False, "directory": "legacy-dir"}
    page.route("**/api/qa/settings", lambda r: r.fulfill(json=settings))
    agent(page)
    section = page.get_by_role("region", name="상세 기록")
    expect(section).to_contain_text("legacy-dir")
    expect(section.get_by_role("switch")).to_have_count(0)
    expect(section).not_to_contain_text("서버 환경 변수로 관리 중입니다")
    section.get_by_role("button", name="설명").click()
    expect(section).to_contain_text("MAILMGR_QA_TRACE=1로만 켤 수 있습니다")


def test_settings_descriptions_fold_behind_info_toggles(screen):
    from playwright.sync_api import expect

    page, _ = screen
    agent(page)
    limits = page.get_by_role("region", name="실행 한도")
    hint = limits.get_by_text("2~20회, 기본 20회")
    expect(hint).to_have_count(0)
    # label 안의 (i)는 칸 이름에 붙지 않고, 눌러도 칸을 건드리지 않고 설명만 편다.
    expect(page.get_by_label("메인 에이전트 호출 상한", exact=True)).to_be_visible()
    field = limits.get_by_role("spinbutton").first
    toggle = limits.locator("label").first.locator(".info-tip")
    toggle.click()
    expect(hint).to_be_visible()
    expect(field).not_to_be_focused()
    toggle.click()
    expect(hint).to_have_count(0)
    # 제목 옆 (i)는 키보드로도 편다.
    stage = page.get_by_role("region", name="에이전트 단계 설정")
    toggle = stage.get_by_role("button", name="설명").first
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.focus()
    page.keyboard.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(stage.get_by_text("저장하면 다음 LLM 호출부터", exact=False)).to_be_visible()


def test_eval_run_shows_progress_and_result(long_config_path):
    from playwright.sync_api import expect

    page, _ = long_config_path
    agent(page)
    section = page.get_by_role("region", name="답변 평가")

    def busy(route):
        if route.request.method == "POST":
            route.fulfill(status=409, json={"detail": "질문 또는 답변 평가가 실행 중입니다"})
        else:
            route.continue_()

    page.route("**/api/qa/eval", busy)
    section.get_by_role("button", name="평가 실행", exact=True).click()
    expect(section.get_by_role("alert")).to_contain_text("질문 또는 답변 평가가 실행 중입니다")
    with page.expect_response(lambda r: r.url.endswith("/api/qa/eval") and r.request.method == "GET"):
        pass
    expect(section.get_by_role("alert")).to_contain_text("질문 또는 답변 평가가 실행 중입니다")
    page.unroute("**/api/qa/eval", busy)
    section.get_by_role("button", name="평가 실행", exact=True).click()
    expect(section.get_by_role("status")).to_contain_text("평가 중")
    expect(section.get_by_role("button", name="평가 실행", exact=True)).to_be_disabled()
    page.get_by_role("tab", name="일반", exact=True).click()
    agent(page)
    section.get_by_text("평가 완료", exact=False).wait_for(timeout=10000)
    for label in ("출처 정확도", "모름 비율", "평균 시간", "유형별 결과", "모름 정확"):
        expect(section.get_by_text(label, exact=False).first).to_be_visible()
    assert "100.0%" in section.inner_text()
    page.screenshot(path=".pytest_cache/agent-settings-wide.png", full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=".pytest_cache/agent-settings-narrow.png", full_page=True)
    page.reload()
    agent(page)
    section.get_by_text("평가 완료", exact=False).wait_for()
    section.get_by_role("button", name="평가 실행", exact=True).click()
    section.get_by_role("button", name="평가 중지", exact=True).click()
    section.get_by_text("평가 중지됨", exact=False).wait_for()


def test_agent_stage_prompt_edit_reset_history(screen):
    page, base = screen
    agent(page)
    prompt = page.get_by_label("시스템 프롬프트", exact=True)
    prompt.wait_for()
    original = prompt.input_value()
    prompt.fill("합성 에이전트 지시")
    page.get_by_role("button", name="단계 저장", exact=True).click()
    page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
    page.get_by_role("button", name="변경 이력", exact=True).click()
    page.locator(".llm-history summary").first.click()
    page.locator(".llm-history pre").get_by_text("합성 에이전트 지시", exact=False).wait_for()
    page.get_by_role("button", name="프롬프트 기본값 되돌리기", exact=True).click()
    page.get_by_text("기본 프롬프트로 되돌렸습니다.", exact=True).wait_for()
    assert prompt.input_value() == original
    assert stages(page, base)[0]["is_default"]


def test_profile_card_add_remove_and_detected_read_only(long_config_path):
    from playwright.sync_api import expect

    page, base = long_config_path
    page.get_by_role("tab", name="프로필", exact=True).click()
    profile = page.get_by_role("region", name="사용자 프로필")
    name = page.get_by_label("추가할 사용자 이름")
    name.fill("임시 이름")
    page.get_by_role("tab", name="일반", exact=True).click()
    page.get_by_role("tab", name="프로필", exact=True).click()
    expect(name).to_have_value("임시 이름")
    profile.get_by_role("button", name="변경 취소").click()
    expect(name).to_have_value("")
    expect(profile.get_by_role("button", name="프로필 저장")).to_be_disabled()
    name.fill("홍길동")
    page.get_by_role("button", name="이름 추가", exact=True).click()
    page.get_by_label("추가할 이메일 주소").fill("ME@X")
    page.get_by_role("button", name="주소 추가", exact=True).click()
    profile.get_by_label("주요 업무", exact=True).fill("  인버터 시험 일정 관리  ")
    profile.get_by_role("button", name="프로필 저장", exact=True).click()
    profile.get_by_text("프로필을 저장했습니다.", exact=True).wait_for()
    saved = page.request.get(base + "/api/settings/profile").json()
    assert saved["names"] == ["홍길동"] and saved["addresses"] == ["me@x"]
    # 주요 업무는 저장할 때 앞뒤 공백을 줄여 돌려받는다.
    assert saved["work"] == "인버터 시험 일정 관리"
    expect(profile.get_by_label("주요 업무", exact=True)).to_have_value("인버터 시험 일정 관리")
    detected = profile.get_by_role("group", name="자동 감지한 값")
    expect(detected.get_by_text("자동 이름", exact=True)).to_be_visible()
    expect(detected.get_by_text("detected@x", exact=True)).to_be_visible()
    assert detected.locator("input, button").count() == 0
    profile.get_by_role("button", name="홍길동 이름 삭제", exact=True).click()
    profile.get_by_role("button", name="me@x 주소 삭제", exact=True).click()
    profile.get_by_role("button", name="프로필 저장", exact=True).click()
    profile.get_by_text("프로필을 저장했습니다.", exact=True).wait_for()
    assert page.request.get(base + "/api/settings/profile").json()["names"] == []
    assert page.request.get(base + "/api/settings/profile").json()["addresses"] == []
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=".pytest_cache/profile-settings-narrow.png", full_page=True)


@pytest.mark.parametrize(
    ("field", "values", "expected"),
    [
        ("주소", ["bad-address"], "이메일 주소 1: 이메일 주소 형식"),
        ("주소", ["a" * 255 + "@x"], "이메일 주소 1: 3~254자"),
        ("주소", [f"alias{i}@x" for i in range(21)], "이메일 주소: 최대 20개"),
        ("이름", ["가" * 101], "사용자 이름 1: 1~100자"),
        ("이름", [f"별명{i}" for i in range(11)], "사용자 이름: 최대 10개"),
    ],
)
def test_profile_bad_address_shows_field_and_reason(screen, field, values, expected):
    page, _ = screen
    page.get_by_role("tab", name="프로필", exact=True).click()
    for value in values:
        page.get_by_label("추가할 이메일 주소" if field == "주소" else "추가할 사용자 이름").fill(value)
        page.get_by_role("button", name=f"{field} 추가", exact=True).click()
    page.get_by_role("button", name="프로필 저장", exact=True).click()
    page.get_by_text(expected, exact=False).wait_for()


def test_trace_toggle_immediate_save_and_env_override(screen):
    from playwright.sync_api import expect

    page, base = screen
    data = page.request.get(base + "/api/qa/settings").json()
    trace = dict(enabled=False, source="setting", directory="test-dir", retention_days=7, max_total_mb=500)
    updates = []

    def save(route):
        assert route.request.method == "PUT"
        updates.append(route.request.post_data_json)
        if len(updates) == 1:
            trace.update(enabled=True)
        else:
            trace.update(source="env")
        route.fulfill(json=trace)

    page.route("**/api/qa/settings", lambda r: r.fulfill(json={**data, "trace": trace}))
    page.route("**/api/qa/settings/trace", save)
    agent(page)
    section = page.get_by_role("region", name="상세 기록")
    toggle = section.get_by_role("switch", name="질문 상세 기록")
    expect(toggle).not_to_be_checked()
    toggle.click()
    expect(toggle).to_be_checked()
    expect(section).to_contain_text("500MB")
    toggle.click()
    expect(section).to_contain_text("서버 환경 변수로 관리")
    expect(toggle).to_have_count(0)
    expect(section).to_contain_text("상세 기록 켜짐")
    assert updates == [{"enabled": True}, {"enabled": False}]
