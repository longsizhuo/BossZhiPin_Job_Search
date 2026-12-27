"""finding_jobs 的文本处理和求职标签选择（只用模拟页面）。

``_strip_jd_noise`` 剥掉 JD 开头的页面 UI 噪声行（举报 / 微信扫码分享 / 职位描述…），
这些是 ``.job-detail-body`` 的 innerText 带进来的页面 chrome，不是 JD 正文。
"""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from boss_zhipin.website_oper import finding_jobs
from boss_zhipin.website_oper.finding_jobs import (
    _apply_sandbox_setting,
    _env_flag_true,
    _should_disable_sandbox,
    _clear_singleton_locks,
    _count_real_job_cards,
    _ensure_localhost_bypasses_proxy,
    _is_logged_in_from_page_state,
    get_loaded_job_count,
    return_to_job_list,
    scroll_to_load_more_jobs,
    _strip_jd_noise,
)


def test_strips_leading_ui_noise():
    raw = "举报\n微信扫码分享\n职位描述\n\n1、参与 AI 功能模块设计\n岗位要求：本科"
    out = _strip_jd_noise(raw)
    assert out.startswith("1、参与 AI 功能模块设计")
    assert "举报" not in out
    assert "微信扫码分享" not in out


def test_only_strips_leading_run_not_body():
    # 正文里再出现"职位描述"不该被剥——只剥开头连续的噪声行
    raw = "举报\n职位描述\n这个职位描述很详细\n岗位要求"
    assert _strip_jd_noise(raw) == "这个职位描述很详细\n岗位要求"


def test_no_noise_unchanged():
    raw = "1、岗位职责\n2、岗位要求"
    assert _strip_jd_noise(raw) == raw


def test_empty_and_none():
    assert _strip_jd_noise("") == ""
    assert _strip_jd_noise(None) == ""


def test_env_flag_true_variants(monkeypatch):
    monkeypatch.setenv("BOSS_NO_SANDBOX", "1")
    assert _env_flag_true("BOSS_NO_SANDBOX") is True

    monkeypatch.setenv("BOSS_NO_SANDBOX", "TrUe")
    assert _env_flag_true("BOSS_NO_SANDBOX") is True

    monkeypatch.setenv("BOSS_NO_SANDBOX", "off")
    assert _env_flag_true("BOSS_NO_SANDBOX") is False


def test_should_disable_sandbox_prefers_env_flag(monkeypatch):
    monkeypatch.setenv("BOSS_NO_SANDBOX", "yes")
    monkeypatch.delattr(finding_jobs.os, "geteuid", raising=False)
    assert _should_disable_sandbox() is True


def test_should_disable_sandbox_uses_root_detection(monkeypatch):
    monkeypatch.delenv("BOSS_NO_SANDBOX", raising=False)
    monkeypatch.setattr(finding_jobs.os, "geteuid", lambda: 0, raising=False)
    assert _should_disable_sandbox() is True


def test_should_disable_sandbox_default_false(monkeypatch):
    monkeypatch.delenv("BOSS_NO_SANDBOX", raising=False)
    monkeypatch.setattr(finding_jobs.os, "geteuid", lambda: 1000, raising=False)
    assert _should_disable_sandbox() is False


class _FakeConfig:
    """替身：只关心 nodriver Config 的 sandbox 属性。"""

    def __init__(self, sandbox: bool = True):
        self.sandbox = sandbox


def test_apply_sandbox_setting_writes_config_when_disabled(monkeypatch):
    # 关键回归：必须落到 config.sandbox 上。nodriver 的 uc.start(sandbox=...)
    # 只在不传 config 时才消费该参数，我们一定传 config，走 kwarg 会静默失效。
    monkeypatch.setenv("BOSS_NO_SANDBOX", "1")
    config = _FakeConfig(sandbox=True)
    assert _apply_sandbox_setting(config) is False
    assert config.sandbox is False


def test_apply_sandbox_setting_keeps_enabled_by_default(monkeypatch):
    monkeypatch.delenv("BOSS_NO_SANDBOX", raising=False)
    monkeypatch.setattr(finding_jobs.os, "geteuid", lambda: 1000, raising=False)
    config = _FakeConfig(sandbox=True)
    assert _apply_sandbox_setting(config) is True
    assert config.sandbox is True


def test_apply_sandbox_setting_does_not_override_upstream_disable(monkeypatch):
    # nodriver 在 posix + root 下自己会把 sandbox 置 False；我们不该无条件赋 True
    # 把上游这份自动处理覆盖回去。
    monkeypatch.delenv("BOSS_NO_SANDBOX", raising=False)
    monkeypatch.setattr(finding_jobs.os, "geteuid", lambda: 1000, raising=False)
    config = _FakeConfig(sandbox=False)
    assert _apply_sandbox_setting(config) is False
    assert config.sandbox is False


def test_counts_only_cards_with_real_text():
    texts = [
        "全栈工程师\n25-35K\n某某科技",  # 真实卡
        "后端开发\n20-30K\n另一家公司",  # 真实卡
        "",  # 骨架屏空卡
        "   \n \n ",  # 只有空白，仍算空卡
    ]
    assert _count_real_job_cards(texts) == 2


def test_skeleton_only_page_counts_zero():
    # SPA 没 boot 起来时的典型形态：选择器命中一堆卡，但正文全空
    assert _count_real_job_cards(["", "  ", None]) == 0
    assert _count_real_job_cards([]) == 0
    assert _count_real_job_cards(None) == 0


def _read_no_proxy() -> str:
    return os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""


def _set_no_proxy(monkeypatch, value: str | None) -> None:
    # 必须先清两个变体再设：Windows 的 os.environ 大小写不敏感，先 setenv
    # 再 delenv 另一个变体会把刚设的值一起删掉。
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    if value is not None:
        monkeypatch.setenv("no_proxy", value)


def test_ensure_localhost_bypasses_proxy_adds_both_hosts(monkeypatch):
    _set_no_proxy(monkeypatch, None)
    _ensure_localhost_bypasses_proxy()
    entries = _read_no_proxy().split(",")
    assert "127.0.0.1" in entries
    assert "localhost" in entries


def test_ensure_localhost_bypasses_proxy_keeps_existing_entries(monkeypatch):
    _set_no_proxy(monkeypatch, "corp.example.com,10.0.0.1")
    _ensure_localhost_bypasses_proxy()
    entries = _read_no_proxy().split(",")
    # 用户原有的 bypass 条目一条都不能丢
    assert "corp.example.com" in entries
    assert "10.0.0.1" in entries
    assert "127.0.0.1" in entries


def test_ensure_localhost_bypasses_proxy_falls_back_to_uppercase(monkeypatch):
    # 回归：no_proxy 为空串时要回退读 NO_PROXY。只有 POSIX 分得开这两个变量，
    # 所以这条在 ubuntu CI 上才真正生效。
    _set_no_proxy(monkeypatch, "")
    monkeypatch.setenv("NO_PROXY", "corp.example.com")
    _ensure_localhost_bypasses_proxy()
    assert "corp.example.com" in _read_no_proxy().split(",")


def test_ensure_localhost_bypasses_proxy_is_noop_when_present(monkeypatch):
    _set_no_proxy(monkeypatch, "127.0.0.1,localhost")
    _ensure_localhost_bypasses_proxy()
    assert _read_no_proxy() == "127.0.0.1,localhost"


def test_ensure_localhost_bypasses_proxy_dedupes_case_insensitively(monkeypatch):
    # LOCALHOST 已经命中（urllib 比对前 .lower()），不该每次启动再追加一条
    _set_no_proxy(monkeypatch, "LOCALHOST,127.0.0.1")
    _ensure_localhost_bypasses_proxy()
    assert _read_no_proxy().lower().split(",").count("localhost") == 1


def test_clear_singleton_locks_removes_locks_keeps_cookies(tmp_path):
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "Cookies"):
        (tmp_path / name).write_text("x")
    _clear_singleton_locks(str(tmp_path))
    # 三个 Singleton 锁删掉；登录态文件（Cookies）保留
    assert not (tmp_path / "SingletonLock").exists()
    assert not (tmp_path / "SingletonCookie").exists()
    assert not (tmp_path / "SingletonSocket").exists()
    assert (tmp_path / "Cookies").exists()


def test_clear_singleton_locks_missing_ok(tmp_path):
    _clear_singleton_locks(str(tmp_path))  # 没有锁文件也不报错


def test_login_page_url_is_not_logged_in():
    assert (
        _is_logged_in_from_page_state(
            "https://www.zhipin.com/web/user/?ka=header-login", {}
        )
        is False
    )


def test_jobs_page_with_header_login_is_not_logged_in():
    assert (
        _is_logged_in_from_page_state(
            "https://www.zhipin.com/web/geek/jobs",
            {"headerLoginVisible": True},
        )
        is False
    )


def test_jobs_page_with_login_required_text_is_not_logged_in():
    assert (
        _is_logged_in_from_page_state(
            "https://www.zhipin.com/web/geek/jobs",
            {"loginRequiredVisible": True},
        )
        is False
    )


def test_jobs_page_without_login_signals_is_logged_in():
    assert (
        _is_logged_in_from_page_state(
            "https://www.zhipin.com/web/geek/job-recommend",
            {
                "loginWallVisible": False,
                "headerLoginVisible": False,
                "loginRequiredVisible": False,
            },
        )
        is True
    )


def test_get_loaded_job_count_reads_job_card_count(monkeypatch):
    async def scenario():
        async def fake_evaluate(js: str, timeout: float = 10):
            assert ".job-card-box" in js
            assert timeout == 5
            return {"count": 15}

        monkeypatch.setattr(finding_jobs, "_safe_evaluate", fake_evaluate)
        assert await get_loaded_job_count() == 15

    asyncio.run(scenario())


def test_scroll_to_load_more_jobs_returns_true_when_card_count_grows(monkeypatch):
    async def scenario():
        counts = iter([15, 30])
        evaluate_calls: list[str] = []

        async def fake_count():
            return next(counts)

        async def fake_evaluate(js: str, timeout: float = 10):
            evaluate_calls.append(js)
            return {
                "target": "left-list",
                "beforeTop": 0,
                "afterTop": 700,
                "beforeFirst": "old",
                "afterFirst": "old",
            }

        async def fake_sleep(delay: float):
            return None

        monkeypatch.setattr(finding_jobs, "get_loaded_job_count", fake_count)
        monkeypatch.setattr(finding_jobs, "_safe_evaluate", fake_evaluate)
        monkeypatch.setattr(finding_jobs.asyncio, "sleep", fake_sleep)

        assert await scroll_to_load_more_jobs(timeout=1.0) is True
        assert evaluate_calls
        assert "job-list-box" in evaluate_calls[0]

    asyncio.run(scenario())


def test_scroll_to_load_more_jobs_treats_visible_card_change_as_progress(monkeypatch):
    async def scenario():
        async def fake_count():
            return 15

        async def fake_evaluate(js: str, timeout: float = 10):
            return {
                "target": "left-list",
                "beforeTop": 0,
                "afterTop": 700,
                "beforeFirst": "old card",
                "afterFirst": "new card",
            }

        async def fake_sleep(delay: float):
            return None

        monkeypatch.setattr(finding_jobs, "get_loaded_job_count", fake_count)
        monkeypatch.setattr(finding_jobs, "_safe_evaluate", fake_evaluate)
        monkeypatch.setattr(finding_jobs.asyncio, "sleep", fake_sleep)

        assert await scroll_to_load_more_jobs(timeout=1.0) is True

    asyncio.run(scenario())

def test_scroll_to_load_more_jobs_ignores_window_scroll(monkeypatch):
    async def scenario():
        async def fake_count():
            return 15

        async def fake_evaluate(js: str, timeout: float = 10):
            return {
                "ok": True,
                "target": "window",
                "beforeTop": 0,
                "afterTop": 700,
                "beforeFirst": "old card",
                "afterFirst": "old card",
            }

        async def fake_sleep(delay: float):
            return None

        monkeypatch.setattr(finding_jobs, "get_loaded_job_count", fake_count)
        monkeypatch.setattr(finding_jobs, "_safe_evaluate", fake_evaluate)
        monkeypatch.setattr(finding_jobs.asyncio, "sleep", fake_sleep)

        assert await scroll_to_load_more_jobs(timeout=1.0) is False

    asyncio.run(scenario())


def test_scroll_to_load_more_jobs_accepts_window_scroll_when_count_grows(monkeypatch):
    async def scenario():
        counts = iter([15, 30])
        evaluate_calls: list[str] = []

        async def fake_count():
            return next(counts)

        async def fake_evaluate(js: str, timeout: float = 10):
            evaluate_calls.append(js)
            return {
                "ok": True,
                "target": "window",
                "beforeTop": 0,
                "afterTop": 1500,
                "beforeFirst": "old card",
                "afterFirst": "old card",
            }

        async def fake_sleep(delay: float):
            return None

        monkeypatch.setattr(finding_jobs, "get_loaded_job_count", fake_count)
        monkeypatch.setattr(finding_jobs, "_safe_evaluate", fake_evaluate)
        monkeypatch.setattr(finding_jobs.asyncio, "sleep", fake_sleep)

        assert await scroll_to_load_more_jobs(timeout=1.0) is True
        assert "window.scrollTo" in evaluate_calls[0]

    asyncio.run(scenario())


def test_return_to_job_list_retries_until_cards_are_visible(monkeypatch):
    async def scenario():
        back_calls: list[bool] = []
        visible_results = iter([False, True])

        async def fake_back():
            back_calls.append(True)

        async def fake_wait(selector: str, timeout: float = 50):
            assert selector == ".job-card-box"
            assert timeout == 12.0
            return next(visible_results)

        monkeypatch.setattr(finding_jobs, "navigate_back", fake_back)
        monkeypatch.setattr(finding_jobs, "wait_for_css", fake_wait)

        assert await return_to_job_list() is True
        assert len(back_calls) == 2

    asyncio.run(scenario())


def test_job_label_prefers_exact_chip_over_earlier_substring():
    assert finding_jobs._match_job_label(["算法岗（广州）", "算法岗"], "算法岗") == 1


def test_job_label_matches_split_text_and_only_unambiguous_short_names():
    first, second = "后端 开发 （成都）", "后端开发（上海）"
    match = finding_jobs._match_job_label
    assert match([first, second], "后端开发（成都）") == 0
    assert match([first], "后端开发") == 0
    assert match([first, second], "后端开发") is None
    assert match([first], "   ") is None


@pytest.mark.parametrize("text", ["JavaScript（成都）", "高级Java（成都）", "Java开发", "Java（）"])
def test_job_label_rejects_substrings_and_empty_city(text):
    assert finding_jobs._match_job_label([text], "Java") is None


def test_job_label_accepts_ascii_city_suffix():
    assert finding_jobs._match_job_label(["Backend Engineer (Shanghai)"], "Backend Engineer") == 0


@pytest.fixture
def dropdown_clock(monkeypatch):
    """只推进选标签的轮询时钟，不影响浏览器或单次查询的真实超时。"""
    now = 0.0

    async def advance(delay):
        nonlocal now
        now += delay

    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(
        finding_jobs, "asyncio",
        SimpleNamespace(
            get_running_loop=lambda: clock, sleep=advance, wait_for=asyncio.wait_for,
            TimeoutError=asyncio.TimeoutError,
        ),
    )
    return clock


def _snapshot(options=(), chips=(), trigger="jobs"):
    return dict(
        trigger=trigger, expanded=False, listId=trigger, options=list(options), chips=list(chips)
    )


def _select_from_snapshots(monkeypatch, snapshot, label="后端开发"):
    clicks = []

    async def dom(expected=None, action=None):
        if expected is None:
            return snapshot()
        clicks.append(action)
        return {"clicked": True}

    monkeypatch.setattr(finding_jobs, "_job_label_dom", dom)
    asyncio.run(finding_jobs.select_dropdown_option(label))
    return clicks


@pytest.mark.parametrize(
    "label, chip_text, option_text, expected",
    [
        ("Java", "JavaScript（成都）", "Java", "option"),
        ("Dev's Team", "其他", "Dev's Team", "option"),
        ("后端开发", "后端开发（成都）", "后端开发", "option"),
        ("后端开发", "后端开发（成都）", "后端开发（上海）", None),
        ("后端开发", "后端开发（成都）", "后端 开发（成都）", "option"),
        ("后端开发", "后端开发（成都）", "前端开发", "chip"),
        ("后端开发", "后端开发（成都）", None, "chip"),
        ("后端开发", "后端开发（成都）", "加载中，请稍候", None),
        ("Java", "JavaScript（成都）", "Java开发", None),
    ],
)
def test_job_label_checks_both_controls_before_using_short_name(
    monkeypatch, dropdown_clock, caplog, label, chip_text, option_text, expected
):
    state = _snapshot(
        [option_text] if option_text else [], [chip_text], trigger="jobs" if option_text else None
    )
    clicks = _select_from_snapshots(monkeypatch, lambda: state, label)
    wanted = ["open"] if option_text else []
    if expected == "chip":
        wanted.append(len(state["options"]))
    elif expected == "option":
        wanted.append(0)
    assert clicks == wanted
    assert ("沿用当前推荐 feed" in caplog.text) == (expected is None)


def test_exact_chip_skips_opening_dropdown(monkeypatch, dropdown_clock):
    state = _snapshot(["后端开发（成都）"], ["前端开发", "后端开发"])
    assert _select_from_snapshots(monkeypatch, lambda: state) == [2]


def test_blank_job_label_skips_both_controls(monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(finding_jobs, "_job_label_dom", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("  "))
    lookup.assert_not_awaited()


def test_dropdown_waits_for_exact_label_after_placeholder(monkeypatch, dropdown_clock):
    states = iter([_snapshot(), _snapshot(["加载中"]), _snapshot(["后端开发（上海）"])])
    assert _select_from_snapshots(monkeypatch, states.__next__, "后端开发（上海）") == ["open", 0]


def test_dropdown_late_city_makes_chip_short_name_ambiguous(monkeypatch, dropdown_clock, caplog):
    def snapshot():
        options = ["前端开发（成都）"]
        if dropdown_clock.time() >= 2:
            options.append("后端开发（上海）")
        return _snapshot(options, ["后端开发（成都）"])

    assert _select_from_snapshots(monkeypatch, snapshot) == ["open"]
    assert "沿用当前推荐 feed" in caplog.text


def test_dropdown_unstable_options_cannot_confirm_short_name(monkeypatch, dropdown_clock):
    calls = 0

    def snapshot():
        nonlocal calls
        calls += 1
        option = "前端开发" if calls <= 4 else f"其他岗位{calls}"
        return _snapshot([option], ["后端开发（成都）"])

    assert _select_from_snapshots(monkeypatch, snapshot) == ["open"]
    assert calls > 4


@pytest.mark.parametrize("with_dropdown", [True, False])
def test_short_label_rechecks_chips_for_late_city(monkeypatch, dropdown_clock, with_dropdown):
    def snapshot():
        chips = ["后端开发（成都）"]
        if dropdown_clock.time() > 0:
            chips.append("后端开发（上海）")
        return _snapshot(["前端开发"], chips) if with_dropdown else _snapshot([], chips, None)

    assert _select_from_snapshots(monkeypatch, snapshot) == (["open"] if with_dropdown else [])


def test_short_label_rejects_stable_rows_when_next_lookup_times_out(monkeypatch, dropdown_clock):
    state = _snapshot(["前端开发"], ["后端开发（成都）"])
    state["expanded"] = True
    evaluate = AsyncMock(side_effect=[json.dumps(state)] * 3 + [TimeoutError()])
    monkeypatch.setattr(finding_jobs, "_tab", SimpleNamespace(evaluate=evaluate))
    assert not asyncio.run(finding_jobs._select_job_label("后端开发"))
    assert evaluate.await_count == 4


@pytest.mark.parametrize("failure", ["query", "disappeared", "changed_trigger", "late_city"])
def test_short_label_requires_complete_final_lookup(monkeypatch, dropdown_clock, failure):
    def snapshot():
        state = _snapshot(["后端开发（成都）"], ["后端开发（成都）"])
        if dropdown_clock.time() >= 3:
            if failure == "query":
                return {}
            if failure == "disappeared":
                state["options"] = []
            if failure == "changed_trigger":
                state["trigger"] = "other"
            if failure == "late_city":
                state["options"].append("后端开发（上海）")
        return state

    assert _select_from_snapshots(monkeypatch, snapshot) == ["open"]


@pytest.mark.parametrize("delay", [0.067, 0.12])
def test_short_label_query_crossing_poll_deadline(monkeypatch, dropdown_clock, delay):
    queries = []
    clicks = []

    async def dom(expected=None, action=None):
        if expected is not None:
            clicks.append(action)
            return {"clicked": True}
        queries.append(dropdown_clock.time())
        await finding_jobs.asyncio.sleep(delay)
        return _snapshot(["后端开发（成都）"])

    monkeypatch.setattr(finding_jobs, "_job_label_dom", dom)
    asyncio.run(finding_jobs.select_dropdown_option("后端开发"))
    deadline = queries[1] + 3
    assert queries[-2] < deadline < queries[-2] + delay
    assert queries[-1] >= deadline
    assert clicks == ["open", 0]


@pytest.fixture(scope="module")
def offline_page():
    """只在有本地 Playwright 的环境执行 DOM 测试，复用一个断网的空白页。"""
    playwright = pytest.importorskip("playwright.async_api")
    with asyncio.Runner() as runner:
        api = runner.run(playwright.async_playwright().start())
        try:
            browser = runner.run(api.chromium.launch())
            page = runner.run(browser.new_page(offline=True))
            yield runner.run, page
            runner.run(browser.close())
        finally:
            runner.run(api.stop())


def _label_html(controls, lists=""):
    return f"""
        <div id="wrap"><div></div><div><div><div><div>
            {controls}
        </div></div></div></div></div>
        {lists}
        <script>
          window.clicks = [];
          document.addEventListener('click', e => clicks.push(e.target.id));
        </script>
    """


@pytest.mark.parametrize(
    "extra, expected",
    [
        ("", ["backend"]),
        ('<div id="other">其他操作</div>', ["backend"]),
        ('<div class="dropdown-expect-trigger recommend-job-btn">其他岗位</div>', ["backend"]),
        ('<div class="dropdown-expect-trigger"></div>' * 2, []),
        ('<div id="trigger" aria-controls="jobs">求职期望</div>', ["trigger", "exact"]),
    ],
)
def test_job_label_trigger_distinguishes_chips_and_dropdown(
    monkeypatch, dropdown_clock, offline_page, extra, expected
):
    run, page = offline_page
    controls = extra + """
        <div id="frontend" class="recommend-job-btn has-tooltip">前端开发（上海）</div>
        <div id="backend" class="recommend-job-btn has-tooltip">后端开发（成都）</div>
    """
    lists = '<ul id="jobs" class="dropdown-expect-list"><li id="exact">后端开发</li></ul>'
    run(page.set_content(_label_html(controls, lists if "aria-controls" in extra else "")))
    monkeypatch.setattr(finding_jobs, "_tab", page)
    run(finding_jobs.select_dropdown_option("后端开发"))
    assert run(page.evaluate("clicks")) == expected


def test_dropdown_uses_only_expectation_entries_and_keeps_label_out_of_selectors(
    monkeypatch, dropdown_clock, offline_page
):
    run, page = offline_page
    run(page.set_content(_label_html(
        '<div id="trigger" class="dropdown-expect-trigger">求职期望</div>',
        """<ul><li id="other">Dev's Team</li></ul>
           <ul class="dropdown-expect-list"><li id="target">Dev's Team</li></ul>""",
    )))
    monkeypatch.setattr(finding_jobs, "_tab", page)
    run(finding_jobs.select_dropdown_option("Dev's Team"))
    assert run(page.evaluate("clicks")) == ["trigger", "target"]


@pytest.mark.parametrize(
    "binding, other, expected",
    [
        ('aria-controls="jobs"', "hidden", ["trigger", "cd"]),
        ('aria-controls="jobs"', "", ["trigger", "cd"]),
        ('class="dropdown-expect-trigger"', "", []),
        ('class="dropdown-expect-trigger"', "hidden", []),
        ('aria-controls="jobs"', 'id="jobs"', []),
    ],
)
def test_dropdown_scopes_visible_options_to_trigger(
    monkeypatch, dropdown_clock, offline_page, binding, other, expected
):
    run, page = offline_page
    run(page.set_content(_label_html(
        f'<div id="trigger" {binding}>求职期望</div>',
        f"""<ul class="dropdown-expect-list" {other}><li id="wrong">后端开发</li></ul>
            <ul id="jobs" class="dropdown-expect-list">
              <li style="display:none">后端开发</li>
              <li id="cd"><span>后端开发</span><span>（成都）</span></li>
            </ul>""",
    )))
    monkeypatch.setattr(finding_jobs, "_tab", page)
    run(finding_jobs.select_dropdown_option("后端开发"))
    assert run(page.evaluate("clicks")) == expected


@pytest.mark.parametrize("change", [
    "jobs.insertAdjacentHTML('beforeend', '<li>后端开发（上海）</li>')",
    "jobs.replaceChildren()",
    "jobs.hidden = true",
    "document.querySelector('.recommend-job-btn').innerText = '后端开发（上海）'",
])
def test_dropdown_revalidates_both_controls_at_click(
    monkeypatch, dropdown_clock, offline_page, change
):
    run, page = offline_page
    run(page.set_content(_label_html(
        '<div id="trigger" aria-controls="jobs">求职期望</div>'
        '<div class="recommend-job-btn">前端开发</div>',
        '<ul id="jobs" class="dropdown-expect-list"><li id="cd">后端开发（成都）</li></ul>',
    )))
    monkeypatch.setattr(finding_jobs, "_tab", page)
    dom = finding_jobs._job_label_dom
    attempts = []

    async def mutate_before_click(expected=None, action=None):
        if isinstance(action, int):
            attempts.append(action)
            await page.evaluate(change)
        return await dom(expected, action)

    monkeypatch.setattr(finding_jobs, "_job_label_dom", mutate_before_click)
    run(finding_jobs.select_dropdown_option("后端开发"))
    assert attempts == [0]
    assert run(page.evaluate("clicks")) == ["trigger"]
