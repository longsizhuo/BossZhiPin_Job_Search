"""finding_jobs 的纯文本处理（不碰浏览器的部分）。

``_strip_jd_noise`` 剥掉 JD 开头的页面 UI 噪声行（举报 / 微信扫码分享 / 职位描述…），
这些是 ``.job-detail-body`` 的 innerText 带进来的页面 chrome，不是 JD 正文。
"""

import asyncio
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
    broad = SimpleNamespace(text_all="算法岗（广州）")
    exact = SimpleNamespace(text_all="算法岗")
    assert finding_jobs._match_job_label([broad, exact], "算法岗") is exact


def test_job_label_matches_split_text_and_only_unambiguous_short_names():
    first = SimpleNamespace(text_all="后端 开发 （成都）")
    second = SimpleNamespace(text_all="后端开发（上海）")
    match = finding_jobs._match_job_label
    assert match([first, second], "后端开发（成都）") is first
    assert match([first], "后端开发") is first
    assert match([first, second], "后端开发") is None
    assert match([first], "   ") is None


def test_dropdown_uses_only_expectation_entries_and_keeps_label_out_of_xpath(monkeypatch):
    trigger = SimpleNamespace(click=AsyncMock())
    target = SimpleNamespace(text_all="Dev's Team", click=AsyncMock())
    other = SimpleNamespace(text_all="Dev's Team", click=AsyncMock())

    async def lookup(xpath, timeout):
        assert "Dev's Team" not in xpath
        if "wrap" in xpath:
            return [trigger]
        if "recommend-job-btn" in xpath:
            return []
        if "dropdown-expect-list" in xpath and "//li" in xpath:
            return [target]
        return [other]

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("Dev's Team"))
    trigger.click.assert_awaited_once()
    target.click.assert_awaited_once()
    other.click.assert_not_awaited()


@pytest.mark.parametrize("text", ["JavaScript（成都）", "高级Java（成都）", "Java开发", "Java（）"])
def test_job_label_rejects_substrings_and_empty_city(text):
    assert finding_jobs._match_job_label([SimpleNamespace(text_all=text)], "Java") is None


def test_job_label_accepts_ascii_city_suffix():
    option = SimpleNamespace(text_all="Backend Engineer (Shanghai)")
    assert finding_jobs._match_job_label([option], "Backend Engineer") is option


@pytest.fixture
def dropdown_clock(monkeypatch):
    """推进事件循环的时钟，让真实的 asyncio.timeout 到期，无需等待几秒。"""
    sleep = asyncio.sleep

    async def advance(delay):
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, "time", lambda: now + delay)
        await sleep(0)

    monkeypatch.setattr(finding_jobs.asyncio, "sleep", advance)


@pytest.mark.parametrize(
    "label, chip_text, option_text, expected",
    [
        ("Java", "JavaScript（成都）", "Java", "option"),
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
    chip = SimpleNamespace(text_all=chip_text, click=AsyncMock())
    trigger = SimpleNamespace(click=AsyncMock())
    option = SimpleNamespace(text_all=option_text, click=AsyncMock())

    async def lookup(xpath, timeout):
        if "wrap" in xpath:
            return [trigger] if option_text else []
        if "recommend-job-btn" in xpath:
            return [chip]
        return [option] if option_text else []

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)

    asyncio.run(finding_jobs.select_dropdown_option(label))

    assert trigger.click.await_count == int(option_text is not None)
    assert chip.click.await_count == int(expected == "chip")
    assert option.click.await_count == int(expected == "option")
    assert ("沿用当前推荐 feed" in caplog.text) == (expected is None)


def test_blank_job_label_skips_both_controls(monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("  "))
    lookup.assert_not_awaited()


def test_dropdown_waits_for_exact_label_after_placeholder(monkeypatch, dropdown_clock):
    trigger = SimpleNamespace(click=AsyncMock())
    loading = SimpleNamespace(text_all="加载中", click=AsyncMock())
    target = SimpleNamespace(text_all="后端开发（上海）", click=AsyncMock())
    lookup = AsyncMock(side_effect=[[], [trigger], [loading], [target]])
    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)

    asyncio.run(finding_jobs.select_dropdown_option("后端开发（上海）"))

    trigger.click.assert_awaited_once()
    loading.click.assert_not_awaited()
    target.click.assert_awaited_once()


def test_dropdown_late_city_makes_chip_short_name_ambiguous(monkeypatch, dropdown_clock, caplog):
    chip = SimpleNamespace(text_all="后端开发（成都）", click=AsyncMock())
    trigger = SimpleNamespace(click=AsyncMock())
    first = SimpleNamespace(text_all="前端开发（成都）", click=AsyncMock())
    late = SimpleNamespace(text_all="后端开发（上海）", click=AsyncMock())
    snapshots = iter([[first]])

    async def lookup(xpath, timeout):
        if "wrap" in xpath:
            return [trigger]
        if "recommend-job-btn" in xpath:
            return [chip]
        return next(snapshots, [first, late])

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("后端开发"))

    trigger.click.assert_awaited_once()
    chip.click.assert_not_awaited()
    first.click.assert_not_awaited()
    late.click.assert_not_awaited()
    assert "沿用当前推荐 feed" in caplog.text


def test_dropdown_unstable_options_cannot_confirm_short_name(monkeypatch, dropdown_clock):
    chip = SimpleNamespace(text_all="后端开发（成都）")
    snapshots = iter([[SimpleNamespace(text_all="前端开发")]] * 3)
    calls = 0

    async def lookup(xpath, timeout):
        nonlocal calls
        if "recommend-job-btn" in xpath:
            return [chip]
        calls += 1
        return next(snapshots, [SimpleNamespace(text_all=f"其他岗位{calls}")])

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    assert asyncio.run(finding_jobs._wait_for_dropdown_match("后端开发", opened=True)) is None
    assert calls > 3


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
def test_job_label_trigger_xpath_distinguishes_chips_and_dropdown(
    monkeypatch, dropdown_clock, extra, expected
):
    html = pytest.importorskip("lxml.html")
    page = html.fromstring(f"""
        <div id="wrap"><div></div><div><div><div><div>
          {extra}
          <div id="frontend" class="recommend-job-btn has-tooltip">前端开发（上海）</div>
          <div id="backend" class="recommend-job-btn has-tooltip">后端开发（成都）</div>
        </div></div></div></div></div>
    """)
    if "aria-controls" in extra:
        page.append(html.fromstring("""
            <ul id="jobs" class="dropdown-expect-list"><li id="exact">后端开发</li></ul>
        """))
    clicked = []

    async def click(node):
        clicked.append(node.get("id"))

    async def lookup(xpath, timeout):
        return [
            SimpleNamespace(text_all=node.text_content(), click=lambda n=node: click(n))
            for node in page.xpath(xpath)
        ]

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("后端开发"))
    assert clicked == expected


@pytest.mark.parametrize("with_dropdown", [True, False])
def test_short_label_rechecks_chips_for_late_city(monkeypatch, dropdown_clock, with_dropdown):
    first = SimpleNamespace(text_all="后端开发（成都）", click=AsyncMock())
    late = SimpleNamespace(text_all="后端开发（上海）", click=AsyncMock())
    trigger = SimpleNamespace(click=AsyncMock())
    other = SimpleNamespace(text_all="前端开发", click=AsyncMock())
    chips = [first]
    polls = 0

    async def lookup(xpath, timeout):
        nonlocal polls
        if "wrap" in xpath:
            if not with_dropdown:
                chips.append(late)
                return []
            return [trigger]
        if "dropdown-expect-list" in xpath:
            polls += 1
            if polls == 2:
                chips.append(late)
            return [other]
        return chips.copy()

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("后端开发"))
    first.click.assert_not_awaited()
    late.click.assert_not_awaited()


def test_short_label_rejects_stable_rows_when_next_lookup_times_out(monkeypatch, dropdown_clock):
    chip = SimpleNamespace(text_all="后端开发（成都）", click=AsyncMock())
    trigger = SimpleNamespace(click=AsyncMock())
    other = SimpleNamespace(text_all="前端开发", click=AsyncMock())
    polls = 0

    async def lookup(xpath, timeout):
        nonlocal polls
        if "wrap" in xpath:
            return [trigger]
        if "dropdown-expect-list" in xpath:
            polls += 1
            if polls == 3:
                await asyncio.sleep(4)
                await asyncio.sleep(0)
            return [other]
        return [chip]

    monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
    asyncio.run(finding_jobs.select_dropdown_option("后端开发"))
    assert polls == 3
    chip.click.assert_not_awaited()


@pytest.mark.parametrize("failure", ["chips", "options", "disappeared"])
def test_short_label_requires_complete_final_lookup(monkeypatch, dropdown_clock, failure):
    chip = SimpleNamespace(text_all="后端开发（成都）", click=AsyncMock())
    option = SimpleNamespace(text_all="后端开发（成都）", click=AsyncMock())
    trigger = SimpleNamespace(click=AsyncMock())

    async def scenario():
        loop = asyncio.get_running_loop()
        start = loop.time()

        async def lookup(xpath, timeout):
            final = loop.time() - start >= 3
            if "wrap" in xpath:
                return [trigger]
            if "recommend-job-btn" in xpath:
                return None if final and failure == "chips" else [chip]
            if final and failure == "options":
                return None
            if final and failure == "disappeared":
                return []
            return [option]

        monkeypatch.setattr(finding_jobs, "_xpath_safe", lookup)
        await finding_jobs.select_dropdown_option("后端开发")

    asyncio.run(scenario())
    chip.click.assert_not_awaited()
    option.click.assert_not_awaited()
