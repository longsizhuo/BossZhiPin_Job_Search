"""nodriver-backed BOSS automation.

整个模块对外**全部是 async 函数**。调用方（``write_response.py`` 主循环）
也必须 async，并由 ``main.py`` 用 ``uc.loop().run_until_complete(...)`` **整段
跑在一个事件循环里**。

为什么这么设计：之前对外是 sync facade（每个公开函数内部 ``_run`` 调一次
``uc.loop().run_until_complete``），结果每次 enter/exit 事件循环都让 nodriver
的 CDP websocket 进入半死状态，下一次 evaluate 直接 hang 到 timeout。
``scripts/probe_click_card.py`` 单 coroutine 跑同样的 evaluate 是秒返回，
证实就是 sync facade 模式跟 nodriver 的活跃性需求不兼容。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys

import nodriver as uc
from nodriver import Config

log = logging.getLogger(__name__)

# 持久化 Chrome profile：第一次手动扫码后 cookie 会留下，之后跑就跳过登录。
# 可用 BOSS_CHROME_PROFILE 环境变量覆盖路径。
CHROME_PROFILE_DIR = os.path.abspath(
    os.environ.get("BOSS_CHROME_PROFILE", "./chrome_profile")
)

_browser: uc.Browser | None = None
_tab: uc.Tab | None = None


def _env_flag_true(name: str) -> bool:
    """环境变量布尔开关解析：1/true/yes/on 视为真。"""
    value = os.environ.get(name, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _should_disable_sandbox() -> bool:
    """是否关闭 Chrome sandbox。

    优先级：
    1) 显式环境变量 ``BOSS_NO_SANDBOX=1`` 强制关闭；
    2) Linux/macOS 下检测到 root 用户时自动关闭；
    3) 其他情况保持开启。

    第 2 条 nodriver 的 ``Config.__init__`` 自己也会做（posix + root 时置
    ``sandbox=False``），这里重复一遍只为能在日志里提前告知用户。
    """
    if _env_flag_true("BOSS_NO_SANDBOX"):
        return True

    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid):
        try:
            return geteuid() == 0
        except Exception:  # noqa: BLE001
            return False
    return False


def _apply_sandbox_setting(config) -> bool:
    """按需在 ``config`` 上关掉 Chrome sandbox，返回最终是否启用 sandbox。

    **必须改 ``config.sandbox``，不能走 ``uc.start(sandbox=...)``**：nodriver 的
    ``util.start`` 只在 ``if not config:`` 分支里把 ``sandbox`` 传进 ``Config``，
    我们这里一定自己建 Config 再传进去，那个 kwarg 会被静默丢弃（不报错、不生效）。
    ``--no-sandbox`` 最终由 ``Config.__call__`` 依据 ``self.sandbox`` 生成。

    只在需要关闭时赋值：nodriver 在 posix + root 下已自行置 False，无条件赋 True
    会把上游这份自动处理覆盖掉。
    """
    if _should_disable_sandbox():
        config.sandbox = False
        return False
    return bool(getattr(config, "sandbox", True))


def get_tab() -> uc.Tab | None:
    """同步读当前控制的 Tab 引用。仅用作内省。"""
    return _tab


def get_driver():
    raise RuntimeError(
        "get_driver() 已移除：项目已迁到 nodriver，没有 Selenium driver。"
        "请改用 finding_jobs 里的 async helper（get_text_by_css/click_by_xpath/"
        "wait_for_css/send_chat_message/navigate_back）。"
    )


def _on_login_page(url: str) -> bool:
    return any(s in url for s in ("/web/user/", "passport-zp", "/login"))


def _is_logged_in_from_page_state(url: str, info: dict) -> bool:
    """从 URL + DOM 探测结果判断登录态。

    BOSS 未登录时不一定停在登录页：可能落在职位列表页，但顶部仍有
    "登录/注册"，详情正文也会显示"登录查看完整内容"。这些都必须判为未登录，
    否则主流程会误以为已登录，跳过扫码等待后直接开始抓 JD。
    """
    if _on_login_page(url):
        return False
    if info.get("loginWallVisible"):
        return False
    if info.get("headerLoginVisible"):
        return False
    if info.get("loginRequiredVisible"):
        return False
    return True


async def _is_logged_in() -> bool:
    """判定登录态：URL + DOM 双 check。

    早期 BOSS 对未登录用户一定 redirect 到 ``/web/user/`` 类路径，只看 URL 够用。
    现在它经常**不 redirect**，而是直接在 ``/web/geek/...`` 原地盖一个登录浮层。
    只看 URL 会把这种情况误判成已登录，后续 ``get_job_description`` 抓到的是
    浮层背后的 ``<style>`` 噪音（关键词命中 0/2 → feed_exhausted 假阴性）。

    所以加一层 DOM 探测：页面里有可见的登录浮层就强制判未登录。选不到浮层时
    退回原 URL 判定，避免 BOSS 改 class 名后把真实已登录态误杀。
    """
    if _tab is None:
        return False
    # URL 命中已知登录页路径 → 直接未登录，连 DOM 都不用问
    if _on_login_page(_tab.url):
        return False

    # BOSS 的登录浮层 class 名换过几版：boss-login-dialog / login-dialog-wrap /
    # loginDialog 等，统一用 attribute selector 兜
    js = """
    JSON.stringify((() => {
      const visible = (el) => {
        if (!el) return false;
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      const wall = document.querySelector(
        '[class*="login-dialog"], [class*="boss-login"], '
        + '[class*="loginDialog"], [class*="login-wrap"]'
      );
      const headerLogin = document.querySelector(
        '.header-login-btn, a[ka="header-login"], [ka="guide_login_btn_click"], '
        + '.guide-login-btn, .zp-job-list-login-card'
      );
      const bodyText = document.body ? document.body.innerText || '' : '';
      return {
        loginWallVisible: visible(wall),
        headerLoginVisible: visible(headerLogin),
        loginRequiredVisible: bodyText.includes('登录查看完整内容')
          || bodyText.includes('登录账号，查看更多好职位')
      };
    })());
    """
    info = await _safe_evaluate(js, timeout=5)
    logged_in = _is_logged_in_from_page_state(_tab.url, info)
    if not logged_in:
        log.info("页面上有未登录信号 %s → 判未登录，走扫码", info)
        return False
    return True


async def _wait_url_stable(stable_for: float = 2.0, timeout: float = 30) -> str:
    """等到 tab.url 连续 stable_for 秒不变，避开 BOSS 登录页的重定向抖动。"""
    end = asyncio.get_event_loop().time() + timeout
    last_url = _tab.url
    last_change = asyncio.get_event_loop().time()
    while asyncio.get_event_loop().time() < end:
        cur = _tab.url
        now = asyncio.get_event_loop().time()
        if cur != last_url:
            last_url = cur
            last_change = now
        elif now - last_change >= stable_for:
            return cur
        await asyncio.sleep(0.2)
    return last_url


# ---------- 浏览器生命周期 ----------


async def shutdown() -> None:
    """关 Chrome 并清空模块级 ``_browser`` / ``_tab``。

    给 GUI 用——用户点"重置"想从头来一遍时调一次，否则下次
    ``open_browser_with_options`` 会留旧 Chrome 进程。CLI 不需要：``main.py``
    退出时 OS 会清理子进程。

    ``Browser.stop()`` 是同步函数，但本函数声明 ``async`` 是为了让 GUI
    runner 能 ``await shutdown()``（runner 一律 await，sync/async 不混用）。

    重启注意：这只关 Chrome 进程；nodriver 跟 uvloop 的重启不兼容问题需要
    GUI 入口传 ``loop="asyncio"`` 才能彻底解决（见 project memory）。
    """
    global _browser, _tab
    if _browser is not None:
        try:
            _browser.stop()
        except Exception as e:
            log.warning("browser.stop() 失败（不致命）: %s", e)
    _browser = None
    _tab = None


def _clear_singleton_locks(profile_dir: str) -> None:
    """删掉 profile 里残留的 Singleton 锁文件。

    上次 Chrome 没退干净会留下 ``SingletonLock/Cookie/Socket``，新 Chrome 看到会
    误判 profile 被占。纯文件操作，便于单测。
    """
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            os.remove(os.path.join(profile_dir, name))
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001 — best-effort 清理，失败不致命
            log.debug("清 Singleton 锁 %s 跳过：%s", name, e)


def _ensure_localhost_bypasses_proxy() -> None:
    """确保 127.0.0.1/localhost 不走代理。

    用户开了 Clash 等代理后 http_proxy 环境变量会拦截所有 HTTP 请求，
    包括 nodriver 连 Chrome CDP 的 http://127.0.0.1:<port>/json/version，
    代理返回 502 → nodriver 报 "Failed to connect to browser"。

    设 env 就够：``ProxyHandler.proxy_open`` 每次请求都现调 ``proxy_bypass``
    重读环境变量，不受 urllib 缓存 opener 的影响。
    """
    # 必须用 or 串联：POSIX 上这俩是独立变量，no_proxy 被设成空串时 get 的
    # default 分支不执行，读不到 NO_PROXY 就会把用户原有的 bypass 列表覆盖掉。
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    existing = [s.strip() for s in no_proxy.split(",") if s.strip()]
    lowered = {s.lower() for s in existing}  # urllib 比对前也 .lower()
    missing = [h for h in ("127.0.0.1", "localhost") if h not in lowered]
    if not missing:
        return
    new_val = ",".join(existing + missing)  # 追加，保留原有条目和顺序
    os.environ["no_proxy"] = new_val
    os.environ["NO_PROXY"] = new_val
    log.debug("no_proxy 补上 %s → %s", missing, new_val)


def _kill_profile_chrome(profile_dir: str) -> None:
    """杀掉占着本 profile 的残留 Chrome（上次 run 崩了没收掉的孤儿）。

    profile 目录本工具独占，``--user-data-dir=<profile>`` 命中的一定是我们自己的
    残留，杀掉安全。这是用户实测的"连接失败"根因：上次启动起了 Chrome 但 CDP 没
    连上，孤儿一直占着 profile，下次再起就被锁。
    """
    if sys.platform == "win32":
        # Windows 按命令行过滤进程不便（无 pkill），跳过——靠清锁 + Chrome 自身的
        # stale-lock 接管兜底；macOS/Linux 才主动收孤儿。
        return
    try:
        subprocess.run(
            ["pkill", "-f", os.path.abspath(profile_dir)],
            capture_output=True,
            timeout=5,
        )
    except Exception as e:  # noqa: BLE001 — 没装 pkill / 无匹配都不致命
        log.debug("pkill 残留 Chrome 跳过：%s", e)


def _reap_profile_chrome(profile_dir: str) -> None:
    """起浏览器前的自清理：先收掉占 profile 的孤儿 Chrome，再清 Singleton 锁。"""
    _kill_profile_chrome(profile_dir)
    _clear_singleton_locks(profile_dir)


async def _start_browser_with_retry(config: Config, attempts: int = 3) -> uc.Browser:
    """启动并连上 Chrome，失败重试。

    新版 Chrome（如 149）+ 新 macOS 冷启动时，CDP 端口起得慢，nodriver 第一次连
    经常 timeout 报 "Failed to connect to browser"，但 Chrome 其实已经起来了 →
    变孤儿占住 profile。所以每次失败都先 reap（杀掉这次起的、没连上的 Chrome +
    清锁），再退避重试。
    """
    last_err: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            return await uc.start(config=config)
        except Exception as e:  # noqa: BLE001
            last_err = e
            log.warning("浏览器启动/连接失败（第 %d/%d 次）：%s", i, attempts, e)
            _reap_profile_chrome(config.user_data_dir)
            if i < attempts:
                await asyncio.sleep(2.0 * i)
    assert last_err is not None
    raise last_err


async def open_browser_with_options(url: str, browser: str) -> None:
    """启动 Chrome 并打开 url。``browser`` 仅接受 ``"chrome"``。"""
    global _browser, _tab
    if browser != "chrome":
        raise NotImplementedError(
            f"browser={browser!r} 不再支持；nodriver 只走 Chrome。"
        )
    os.makedirs(CHROME_PROFILE_DIR, exist_ok=True)
    # nodriver 用 urllib 连 Chrome CDP（http://127.0.0.1:<port>/json/version）。
    # 如果用户开了代理（如 Clash），http_proxy 会拦截 localhost 请求导致 502。
    _ensure_localhost_bypasses_proxy()
    # 起之前先收掉上次没退干净、占着本 profile 的孤儿 Chrome + 清残留锁，
    # 否则会复现用户实测的 "Failed to connect to browser"（profile 被旧实例锁住）。
    _reap_profile_chrome(CHROME_PROFILE_DIR)
    config = Config()
    config.user_data_dir = CHROME_PROFILE_DIR
    config.headless = False
    # 注意：这里只影响 Chrome 进程能不能起来，跟 nodriver 连不上 CDP 时抛的
    # "Failed to connect to browser" 是两条不同的链路，别拿它当那个报错的解药。
    if _apply_sandbox_setting(config):
        log.info("Chrome sandbox: enabled")
    else:
        log.warning("Chrome sandbox: disabled（root 或 BOSS_NO_SANDBOX=1，按需使用）")
    _browser = await _start_browser_with_retry(config)

    # 持久化 profile 启动时 Chrome 会把上次的 tab 都恢复出来；脚本控制的 tab
    # 直接放到一个独立的新窗口里，跟历史窗口井水不犯河水，新窗口默认抢焦。
    _tab = await _browser.get(url, new_window=True)
    try:
        await _tab.activate()
        await _tab.bring_to_front()
    except Exception as e:
        log.warning("激活控制 tab 失败（%s），不影响后续操作", e)

    log.info("页面加载中... 当前URL: %s", _tab.url)
    stable_url = await _wait_url_stable(stable_for=2.0, timeout=30)
    log.info("页面已稳定，当前URL: %s", stable_url)


async def log_in() -> None:
    """识别登录状态；未登录则点开微信扫码，等用户扫码登录。"""
    if await _is_logged_in():
        log.info("检测到已登录（profile: %s），跳过扫码", CHROME_PROFILE_DIR)
        return

    cur_url = _tab.url
    log.info("log_in 入口 URL: %s", cur_url)

    if not _on_login_page(cur_url):
        try:
            login_btn = await _tab.find("登录", best_match=True, timeout=15)
            if login_btn:
                await login_btn.click()
                log.info("已点击 header 登录入口")
                await _wait_url_stable(stable_for=2.0, timeout=15)
        except Exception as e:
            log.warning("找不到 header 登录入口（%s），尝试直接在当前页找微信入口", e)

    try:
        wechat_btn = await _tab.find("微信", best_match=True, timeout=10)
        if wechat_btn:
            await wechat_btn.click()
            log.info("已点击微信登录入口，请扫码...")
        else:
            log.warning("未自动点上微信入口，请在浏览器里手动选择登录方式")
    except Exception as e:
        log.warning("查找微信入口出错（%s），请手动选择登录方式", e)

    log.info("等待扫码登录... (最多 300 秒)")
    deadline = asyncio.get_event_loop().time() + 300
    while asyncio.get_event_loop().time() < deadline:
        if await _is_logged_in():
            log.info("登录成功！cookie 已写入 profile，下次跑应该不用再扫")
            return
        await asyncio.sleep(2)
    log.warning("登录超时，请确认是否已扫码登录")


# ---------- JS 评估辅助 ----------


async def _safe_evaluate(js: str, timeout: float = 10) -> dict:
    """跑 ``tab.evaluate(js)``，期望 JS 自己 ``JSON.stringify`` 返回字符串。

    自带 ``asyncio.wait_for`` 兜底 + JSON 解析容错 —— 永远不抛、永远返回 dict
    （失败时空 dict）。
    """
    js_head = js.strip()[:80].replace("\n", " ")
    try:
        raw = await asyncio.wait_for(_tab.evaluate(js), timeout=timeout)
    except asyncio.TimeoutError:
        log.warning("evaluate 超过 %ss 没返回（JS: %s...）", timeout, js_head)
        return {}
    except Exception as e:
        log.warning("evaluate 抛 %s: %s（JS: %s...）", type(e).__name__, e, js_head)
        return {}
    if isinstance(raw, tuple):
        raw = raw[0]
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            log.warning("JS 返回不是合法 JSON：%s（前 200 字符：%r）", e, raw[:200])
            return {}
    if isinstance(raw, dict):
        return raw
    log.warning(
        "evaluate 返回类型 %s（不是 str/dict）：%r", type(raw).__name__, repr(raw)[:200]
    )
    return {}


async def _js_click_at_index(css_selector: str, index_1: int) -> dict:
    """在 JS 里点 ``css_selector`` 命中的第 N 个元素（1-indexed）。"""
    js = f"""
    JSON.stringify((() => {{
      try {{
        const els = document.querySelectorAll({json.dumps(css_selector)});
        if (els.length < {index_1}) return {{ok: false, total: els.length}};
        els[{index_1 - 1}].click();
        return {{ok: true, total: els.length}};
      }} catch (e) {{
        return {{ok: false, error: String(e), stack: e.stack || ''}};
      }}
    }})())
    """
    return await _safe_evaluate(js)


async def _js_wait_text(
    css_selector: str, min_len: int, timeout_s: float
) -> str | None:
    """轮询直到 ``css_selector`` 命中且 ``text.length >= min_len``，返回 text；超时返回 None。"""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        js = f"""
        JSON.stringify((() => {{
          try {{
            const el = document.querySelector({json.dumps(css_selector)});
            if (!el) return {{ok: false, reason: 'not_found'}};
            // 用 innerText 而非 textContent：BOSS 反爬往 JD 里塞了 <style> 块（其 CSS
            // 源码会被 textContent 读出来）+ display:none / width:0.1px 的隐藏诱饵 span
            // （逐字插 "来自BOSS直聘"/"kanzhun" 把真词劈开，导致关键词匹配全废、命中骤降）。
            // innerText 只返回「渲染可见」文本，自动排除 <style> 源码和隐藏元素，拿到干净
            // JD 正文。诊断见 scripts/probe_jd_extract.py（s1=textContent 脏 / s2=innerText 净）。
            const text = (el.innerText || '').trim();
            if (text.length < {min_len}) return {{ok: false, reason: 'too_short', len: text.length}};
            return {{ok: true, text: text}};
          }} catch (e) {{
            return {{ok: false, error: String(e)}};
          }}
        }})())
        """
        result = await _safe_evaluate(js, timeout=5)
        if result.get("ok"):
            return result["text"]
        await asyncio.sleep(0.5)
    return None


async def _xpath_safe(xp: str, timeout: float = 3.0) -> list | None:
    """查询失败返回 None，区别于成功查询但没有匹配元素的空列表。"""
    try:
        result = await asyncio.wait_for(
            _tab.xpath(xp, timeout=timeout),
            timeout=timeout + 2,
        )
        return result or []
    except asyncio.TimeoutError:
        log.warning("xpath 超时: %s", xp[:80])
        return None
    except Exception as e:
        log.warning("xpath 出错: %s: %s", type(e).__name__, e)
        return None


# ---------- 业务 helper ----------


_CITY_SUFFIX = re.compile(r"(?:（[^（）()]+）|\([^（）()]+\))$")


def _match_job_label(
    options: list[str], label: str, *, allow_short: bool = True
) -> int | None:
    """返回当前快照内的下标。完整匹配优先，简称必须唯一。"""
    target = "".join(label.split())
    if not target:
        return None
    short_matches = {}
    for index, option in enumerate(options):
        text = "".join(option.split())
        if text == target:
            return index
        if allow_short and _CITY_SUFFIX.sub("", text) == target:
            # 同一完整标签可能同时出现在推荐区和下拉菜单。
            short_matches.setdefault(text, index)
    return next(iter(short_matches.values())) if len(short_matches) == 1 else None


# 不跨 await 保存 Element。读取和点击都用相同的筛选逻辑，点击前在同一个
# JS 调用内复核两组候选和列表归属，避免点击已移除或已产生歧义的选项。
_JOB_LABEL_DOM = r"""
(expected, action) => {
  const usable = el => el.isConnected &&
    !el.closest('[hidden], [inert], [aria-hidden="true"], [aria-disabled="true"], [disabled]') &&
    el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) &&
    getComputedStyle(el).pointerEvents !== 'none';
  const listSelector = 'ul.dropdown-expect-list';
  const lists = [...document.querySelectorAll(listSelector)];
  const chips = [...document.querySelectorAll('.recommend-job-btn')]
    .filter(el => !el.closest(listSelector) && usable(el));

  // 旧布局的同一位置也可能是一排岗位标签，不能当作下拉触发器。
  const triggers = [...document.querySelectorAll(
    '#wrap > div:nth-of-type(2) > div:first-of-type > div > div:first-of-type > div'
  )].filter(el => usable(el) && !el.matches('.recommend-job-btn') &&
    (el.matches('.dropdown-expect, .dropdown-expect-trigger') ||
     lists.some(list => list.id && list.id === el.getAttribute('aria-controls'))));
  if (triggers.length > 1) return {};
  const trigger = triggers[0];
  const controls = trigger?.getAttribute('aria-controls');
  // 有明确关联时只认对应 ID。旧版无关联属性时，不能在多个列表中猜哪一个属于它。
  if (controls != null && !controls.trim()) return {};
  const menus = controls == null ? lists : lists.filter(el => el.id === controls);
  if (trigger ? menus.length > 1 : menus.some(usable)) return {};
  const menu = trigger && menus[0];
  const options = menu && usable(menu)
    ? [...menu.querySelectorAll('li')].filter(el => el.closest('ul') === menu && usable(el))
    : [];
  const state = {
    trigger: trigger ? (controls ?? '') : null,
    expanded: trigger?.getAttribute('aria-expanded') === 'true',
    listId: menu?.id ?? null,
    options: options.map(el => el.innerText),
    chips: chips.map(el => el.innerText)
  };
  if (!expected) return state;
  if (JSON.stringify(state) !== JSON.stringify(expected)) return {};
  const target = action === 'open' ? trigger : [...options, ...chips][action];
  if (!target || !usable(target)) return {};
  target.click();
  return {clicked: true};
}
"""


async def _job_label_dom(expected: dict | None = None, action: str | int | None = None) -> dict:
    args = f"{json.dumps(expected)}, {json.dumps(action)}"
    return await _safe_evaluate(f"JSON.stringify(({_JOB_LABEL_DOM})({args}))", timeout=3)


async def _select_job_label(label: str) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3
    previous = None
    opened = None
    while True:
        # 轮询预算只决定何时做最后一次复核。每次读取有独立超时，失败不能用旧数据。
        final = loop.time() >= deadline
        state = await _job_label_dom()
        if not state or (opened is not None and state["trigger"] != opened):
            return False
        options, chips = state["options"], state["chips"]
        if opened is None and state["trigger"] is not None:
            # 未展开时推荐区完整匹配优先，避免无谓地切换菜单。
            index = _match_job_label(chips, label, allow_short=False)
            if index is not None:
                result = await _job_label_dom(state, len(options) + index)
                return bool(result.get("clicked"))
            if not state["expanded"]:
                result = await _job_label_dom(state, "open")
                if not result.get("clicked"):
                    return False
            opened = state["trigger"]
            deadline = loop.time() + 3
            previous = None
            continue

        texts = options + chips
        stable = (
            final and state == previous
            and (opened is None or bool(options))
            and all(text.strip() and not text.strip().startswith("加载中") for text in texts)
        )
        index = _match_job_label(texts, label, allow_short=stable)
        if index is not None:
            result = await _job_label_dom(state, index)
            return bool(result.get("clicked"))
        if final:
            return False
        previous = state
        await asyncio.sleep(max(0, min(0.3, deadline - loop.time())))


async def select_dropdown_option(label: str) -> None:
    """空 label 表示用 BOSS 默认推荐 feed，不主动选 tag。"""
    if not label or not label.strip():
        log.info("[select_dropdown_option] label 为空，沿用当前推荐 feed")
        return
    if await _select_job_label(label):
        log.info("已点击求职标签 %r", label)
    else:
        log.warning("未能选择求职标签 %r，沿用当前推荐 feed", label)


# BOSS 详情面板顶部的 UI 文字（按钮 / 区块标题），不是 JD 正文。innerText 会把它们
# 带在最前面（"举报\n微信扫码分享\n职位描述\n…"），剥掉让喂给匹配/LLM 的更纯。
_JD_NOISE_LINES = frozenset(
    {"举报", "微信扫码分享", "微信分享", "分享", "职位描述", "立即沟通", "收藏"}
)


def _strip_jd_noise(text: str) -> str:
    """剥掉 JD 文本**开头连续**的页面 UI 噪声行。

    只剥开头那几行（举报 / 微信扫码分享 / 职位描述 …）；正文里万一再出现同样的词
    不动。纯函数，便于单测（见 tests/test_finding_jobs_text.py）。
    """
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines) and lines[i].strip() in _JD_NOISE_LINES:
        i += 1
    return "\n".join(lines[i:]).strip()


async def get_job_description_by_index(index: int) -> str | None:
    """点开第 N 个岗位卡（1-indexed），返回右侧 JD 详情面板的文本；失败返回 None。"""
    log.info("[get_job_description_by_index] index=%d", index)
    # 全程走 tab.evaluate(JS)，CSS selector + 浏览器内 click 都在 JS 里做完。
    click_result = await _js_click_at_index(".job-card-box", index)
    log.info("  点击 .job-card-box[%d]: %s", index, click_result)
    if not click_result.get("ok"):
        return None

    jd = await _js_wait_text(".job-detail-body", min_len=50, timeout_s=10)
    if jd is None:
        log.info("  10s 内 .job-detail-body 没出现或文本太短")
        return None
    jd = _strip_jd_noise(jd)
    log.info("  JD 长度 %d 字符", len(jd))
    return jd


async def get_loaded_job_count() -> int:
    """返回当前 DOM 中已加载的岗位卡数量。"""
    result = await _safe_evaluate(
        """
        JSON.stringify((() => {
          return {count: document.querySelectorAll('.job-card-box').length};
        })())
        """,
        timeout=5,
    )
    return int(result.get("count") or 0)


async def scroll_to_load_more_jobs(timeout: float = 8.0) -> bool:
    """滚动岗位 feed 并等待更多岗位卡出现。

    BOSS 职位页有两种形态：有些滚动左侧岗位列表容器，有些滚动整个页面到底
    触发 feed 懒加载。页面可能复用固定数量的卡片 DOM，所以左侧列表首卡变化
    也算进展；window 滚动只有岗位卡数量增加才算成功。
    """
    before = await get_loaded_job_count()
    scroll_result = await _safe_evaluate(
        """
        JSON.stringify((() => {
          const firstCardText = () => {
            const card = document.querySelector('.job-card-box');
            return card ? (card.innerText || '').trim().slice(0, 120) : '';
          };
          const cards = Array.from(document.querySelectorAll('.job-card-box'));
          const selectorCandidates = [
            document.querySelector('.job-list-box'),
            document.querySelector('.job-list'),
            document.querySelector('.job-list-container'),
            document.querySelector('[class*="job-list"]'),
          ].filter(Boolean);
          const ancestors = [];
          let node = cards[0] || null;
          while (
            node
            && node !== document.body
            && node !== document.documentElement
          ) {
            ancestors.push(node);
            node = node.parentElement;
          }
          const seen = new Set();
          const candidates = [...selectorCandidates, ...ancestors].filter((el) => {
            if (!cards[0] || !el.contains(cards[0]) || seen.has(el)) return false;
            seen.add(el);
            return true;
          });
          const scrollable = candidates.find((el) => (
            el.scrollHeight > el.clientHeight + 20
            && getComputedStyle(el).overflowY !== 'hidden'
          ));
          if (!scrollable) {
            const target = document.scrollingElement
              || document.documentElement
              || document.body;
            const beforeTop = window.scrollY || target.scrollTop || 0;
            const beforeFirst = firstCardText();
            const bottom = Math.max(
              document.documentElement.scrollHeight,
              document.body.scrollHeight,
              target.scrollHeight
            );
            window.scrollTo(0, bottom);
            if (target.scrollTop === beforeTop) {
              target.scrollTop = bottom;
            }
            return {
              ok: true,
              target: 'window',
              beforeTop,
              afterTop: window.scrollY || target.scrollTop || 0,
              beforeFirst,
              afterFirst: firstCardText(),
            };
          }
          const target = scrollable;
          const beforeTop = target.scrollTop;
          const beforeFirst = firstCardText();
          const step = Math.max(
            600,
            Math.floor((target.clientHeight || window.innerHeight || 600) * 0.85)
          );
          target.dispatchEvent(
            new WheelEvent(
              'wheel',
              {deltaY: step, bubbles: true, cancelable: true}
            )
          );
          if (target.scrollTop === beforeTop && target.scrollBy) {
            target.scrollBy(0, step);
          }
          if (target.scrollTop === beforeTop) {
            target.scrollTop = beforeTop + step;
          }
          const afterTop = target.scrollTop;
          const afterFirst = firstCardText();
          return {
            ok: true,
            target: 'left-list',
            targetClass: String(target.className || ''),
            beforeTop,
            afterTop,
            beforeFirst,
            afterFirst,
          };
        })())
        """,
        timeout=5,
    )
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.5)
        after = await get_loaded_job_count()
        if after > before:
            log.info(
                "滚动加载更多岗位：%d -> %d（target=%s）",
                before,
                after,
                scroll_result.get("target", ""),
            )
            return True
        if scroll_result.get("target") != "left-list":
            continue
        if scroll_result.get("afterTop") != scroll_result.get(
            "beforeTop"
        ) or scroll_result.get("afterFirst") != scroll_result.get("beforeFirst"):
            log.info(
                "岗位列表已滚动（target=%s，count=%d，DOM 数量未变，按虚拟列表继续）",
                scroll_result.get("target", ""),
                before,
            )
            return True
    log.info("滚动后岗位数量和可见内容均未变化：%d", before)
    return False


async def get_text_by_css(selector: str, timeout: float = 5) -> str | None:
    """通用：返回 CSS 选择器命中元素的 text，找不到返回 None。"""
    try:
        el = await _tab.select(selector, timeout=timeout)
    except Exception:
        return None
    return el.text if el else None


async def click_by_xpath(xpath: str, timeout: float = 10) -> bool:
    """通过 xpath 找到元素并点击。成功返回 True。"""
    els = await _xpath_safe(xpath, timeout=timeout)
    if not els:
        return False
    await els[0].click()
    return True


async def dismiss_greeting_dialog(timeout: float = 5) -> bool:
    """关掉"立即沟通"后弹出的默认招呼语确认框。

    **触发条件是账号设置，不是 BOSS 改版**：BOSS 账号里的"自动打招呼"默认开着，
    开着时点"立即沟通"BOSS 会先替用户发一条它自带的招呼语，然后弹框提示
    "已向BOSS发送消息"，需要点"继续沟通"才进聊天页。用户手动关掉那个设置后
    整个弹框都不会出现——所以这里超时静默返回 False 是正常路径，不是异常。

    （最初按"BOSS 2026-08 改版"提的 PR #39，后经 maintainer 核实其实是提交者
    账号开着自动打招呼；行为本身属实，归因改正。）
    """
    try:
        btn = await _tab.find("继续沟通", best_match=True, timeout=timeout)
    except Exception:
        btn = None
    if btn:
        await btn.click()
        log.info("已关闭默认招呼语弹框（点击'继续沟通'）")
        await asyncio.sleep(1)
        return True
    log.debug("未检测到招呼语弹框，跳过")
    return False


async def wait_for_css(selector: str, timeout: float = 50) -> bool:
    """等 CSS 选择器命中。成功返回 True，超时返回 False。"""
    try:
        el = await _tab.select(selector, timeout=timeout)
    except Exception:
        return False
    return el is not None


async def send_chat_message(text: str) -> None:
    """把 text 打进 ``#chat-input`` 然后点发送按钮。"""
    chat = await _tab.select("#chat-input", timeout=10)
    if not chat:
        raise RuntimeError("chat input (#chat-input) 未找到")
    await chat.send_keys(text)
    await asyncio.sleep(3)
    # BOSS 改版后回车不再触发发送，需要点击发送按钮
    try:
        send_btn = await _tab.find("发送", best_match=True, timeout=5)
    except Exception:
        send_btn = None
    if send_btn:
        await send_btn.click()
        log.info("已点击'发送'按钮")
    else:
        log.warning("未找到'发送'按钮，尝试回车发送")
        await chat.send_keys("\n")
    await asyncio.sleep(1)


async def click_send_resume(timeout: float = 5) -> bool:
    """在聊天页点击"发简历"按钮。

    发完招呼语后聊天页可能出现"发简历"按钮，点击即可附带简历。
    按钮不存在时静默返回 False（不影响主流程）。
    """
    try:
        btn = await _tab.find("发简历", best_match=True, timeout=timeout)
    except Exception:
        btn = None
    if btn:
        await btn.click()
        log.info("已点击'发简历'")
        await asyncio.sleep(2)
        return True
    log.debug("未找到'发简历'按钮，跳过")


async def reload_page() -> None:
    """刷新当前页面，然后给它一点时间开始重新加载。

    走 ``_safe_evaluate`` 而不是裸 ``_tab.evaluate``：reload 会换掉 renderer
    进程，pending 的 ``Runtime.evaluate`` 响应可能永远回不来，而 nodriver 的
    ``Connection.send`` 是没有 timeout 的裸 Future —— 裸调会把整个流程挂死。

    这里只等固定 2 秒（reload 前后 URL 不变，等 URL 稳定没有意义）；真正
    「加载好了没」由调用方的 ``wait_for_real_job_cards`` 负责。
    """
    await _safe_evaluate("JSON.stringify((() => {location.reload(); return {};})())")
    await asyncio.sleep(2)


# 骨架屏占位卡的 innerText 基本是空的（只有几个装饰用的空 span）；真实岗位卡
# 至少带职位名 + 公司名，远超这个长度。
_MIN_REAL_CARD_TEXT_LEN = 10


def _count_real_job_cards(card_texts: list[str] | None) -> int:
    """统计有实际内容的岗位卡数量，排除骨架屏空卡。

    纯函数，便于单测（见 tests/test_finding_jobs_text.py）。
    """
    return sum(
        1
        for text in (card_texts or [])
        if len((text or "").strip()) >= _MIN_REAL_CARD_TEXT_LEN
    )


async def wait_for_real_job_cards(timeout: float = 30) -> bool:
    """轮询直到出现**有文字内容**的岗位卡；超时返回 False。

    为什么不用 ``wait_for_css('.job-card-box')``：SPA 没 boot 起来时页面停在
    「加载中，请稍候」，DOM 里可能已经有骨架屏占位卡，选择器命中但正文全空，
    主循环随后每一轮都抓不到 JD，最后误报「已到推荐 feed 列表底部」。
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        result = await _safe_evaluate(
            """
            JSON.stringify((() => {
              const cards = document.querySelectorAll('.job-card-box');
              return {
                texts: Array.from(cards).map(c => (c.innerText || '').trim()),
              };
            })())
            """,
            timeout=5,
        )
        real = _count_real_job_cards(result.get("texts"))
        if real:
            log.info("岗位卡已渲染（有内容的 %d 张）", real)
            return True
        await asyncio.sleep(1)
    return False


async def navigate_back() -> None:
    """``history.back()`` —— 浏览器返回上一页。"""
    await _tab.evaluate("history.back()")
    await asyncio.sleep(3)


async def return_to_job_list(timeout: float = 12.0, max_attempts: int = 2) -> bool:
    """尽量回到岗位列表页，并确认列表卡片已恢复。"""
    for attempt in range(1, max_attempts + 1):
        await navigate_back()
        if await wait_for_css(".job-card-box", timeout=timeout):
            return True
        log.warning("返回岗位列表第 %d 次失败，继续重试", attempt)
    return False


# Variables（保持向后兼容）
url = "https://www.zhipin.com/web/geek/job-recommend?ka=header-job-recommend"
browser_type = "chrome"
