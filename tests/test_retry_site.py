"""离线回归：详情页今日异常图标点击重试单个站点（签到 / 登录）。"""
import json
import os
import sys
from datetime import datetime
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import stubs
stubs.install()

import app.plugins.sitesignin as plugin_module
from app.plugins.sitesignin import SiteSignIn
from app.plugins.sitesignin.result import SiteResult

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class FakeDateTime(datetime):
    current = datetime(2026, 12, 28, 10, 0, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.current

    @classmethod
    def today(cls):
        return cls.current


SITES = [
    {"id": 1, "name": "高清杜比", "url": "https://www.uhddolby.com/", "public": False,
     "cookie": "uid=1", "ua": "UA"},
    {"id": 2, "name": "麒麟", "url": "https://www.hdkyl.in/", "public": False,
     "cookie": "uid=2", "ua": "UA"},
    {"id": 3, "name": "未执行站", "url": "https://www.example.org/", "public": False,
     "cookie": "uid=3", "ua": "UA"},
]


class FakeSitesHelper:
    def get_indexers(self):
        return [dict(site) for site in SITES if site["id"] in (1, 2, 3)]

    def get_indexer(self, domain):
        for site in SITES:
            if domain in site["url"]:
                return dict(site)
        return None


def make_plugin(now=None, *, retry_keyword=None):
    if now is not None:
        FakeDateTime.current = now
    p = SiteSignIn()
    p._site_schema = []
    p._enabled = True
    p._cron = ""
    p._notify = True
    p._rich_notify = True
    p._queue_cnt = 1
    p._sign_sites = [1, 2, 3]
    p._login_sites = [1, 2, 3]
    p._retry_keyword = retry_keyword
    p._clean = False
    p._cookiecloud_sync = True
    p._retry_count = 3
    p._retry_interval = 120
    p.posted = []
    p.post_message = lambda **kw: p.posted.append(kw)
    return p


def walk(node):
    """深度遍历页面配置节点。"""
    if isinstance(node, dict):
        yield node
        for item in node.get("content") or []:
            yield from walk(item)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def actionable_dots(page):
    """收集页面中带点击重试事件的图标节点。"""
    return [n for n in walk(page) if n.get("events", {}).get("click")]


def seed_signin_history(p, day="2026-12-28"):
    p.save_data(key=f"签到-{day}", value={
        "do": [1, 2, 3],
        "retry": [1, 2, 3],
        "results": {
            "1": {"success": False, "logged_in": True,
                  "message": "登录成功，签到未确认（站点要求两步验证，请先在网页完成两步验证后更新 Cookie）"},
            "2": {"success": True, "logged_in": True, "message": "签到成功"},
            "3": {"success": False, "logged_in": False, "message": "签到失败：Cookie 已失效"},
        },
    })


def test_page_click_events():
    print("\n[详情页：仅今日未成功图标带点击重试事件]")
    with patch.object(plugin_module, "SitesHelper", FakeSitesHelper), \
            patch.object(plugin_module, "datetime", FakeDateTime):
        p = make_plugin(datetime(2026, 12, 28, 10, 0, 0))
        seed_signin_history(p)
        seed_signin_history(p, day="2026-12-27")
        page = p.get_page()
        dots = actionable_dots(page)

        check("今日签到有 2 个可点击图标（站点1未确认 + 站点3失败）", len(dots) == 2,
              f"{len(dots)}: {[d['props']['title'] for d in dots]}")
        warn = next((d for d in dots if "高清杜比" in d["props"]["aria-label"]), None)
        check("未确认图标 aria-label 标明站点", warn is not None,
              str([d["props"].get("aria-label") for d in dots]))
        if warn:
            ev = warn["events"]["click"]
            check("事件调用插件 API plugin/SiteSignIn/retry_site",
                  ev["api"] == "plugin/SiteSignIn/retry_site", str(ev))
            check("事件方法为 get", ev["method"] == "get", str(ev))
            check("事件参数带 site_id/action/apikey",
                  ev["params"] == {"site_id": 1, "action": "签到", "apikey": "test-token"},
                  str(ev["params"]))
            check("图标带可点击样式与按钮语义",
                  "autosignin-dot--actionable" in warn["props"]["class"]
                  and warn["props"]["role"] == "button", str(warn["props"]))
            check("title 提示可点击重试", "点击重试签到" in warn["props"]["title"], warn["props"]["title"])

        # 站点 3 卡在失败：今日图标也应可点击
        failed = next((d for d in dots if d["events"]["click"]["params"]["site_id"] == 3), None)
        check("失败（红色）图标同样可点击重试", failed is not None and "点击重试签到" in failed["props"]["title"])

        # 成功站点（今日）与历史日期的异常图标不可点击
        all_dots = [n for n in walk(page)
                    if isinstance(n.get("props"), dict)
                    and "autosignin-dot " in str(n["props"].get("class", ""))]
        clickable = [d for d in all_dots if d.get("events", {}).get("click")]
        check("全部图标中仅 2 个可点击", len(clickable) == 2 and len(all_dots) > len(clickable),
              f"clickable={len(clickable)} all={len(all_dots)}")
        check("历史 12/27 的失败图标不可点击",
              all(d.get("events", {}).get("click", {}).get("params", {}).get("site_id") != 3
                  or "12/27" not in d["props"].get("title", "") for d in all_dots))
        history_dots = [n for n in all_dots
                        if "12/27" in n["props"].get("title", "") or "12/26" in n["props"].get("title", "")]
        check("历史日期图标均无事件", all("events" not in d for d in history_dots),
              str([d["props"].get("title") for d in history_dots]))
        check("页面配置可 JSON 序列化", bool(json.dumps(page, ensure_ascii=False)))


def test_retry_site_signin_success():
    print("\n[接口：签到重试成功写回当日数据]")
    with patch.object(plugin_module, "SitesHelper", FakeSitesHelper), \
            patch.object(plugin_module, "datetime", FakeDateTime):
        p = make_plugin(datetime(2026, 12, 28, 10, 0, 0))
        seed_signin_history(p)
        p.save_data(key="12月28日", value=[{"site": "高清杜比", "status": "登录成功，签到未确认",
                                           "site_id": 1, "type": "签到", "success": False,
                                           "logged_in": True}])
        called = []

        def fake_signin(site):
            called.append(dict(site))
            return SiteResult("高清杜比", "签到成功，获得 23 魔力值", True, True)

        p.signin_site = fake_signin
        resp = p.retry_site(site_id="1", action="签到", apikey="test-token")
        check("返回成功", resp.success is True, resp.message)
        check("响应包含站点与新结果", "高清杜比" in resp.message and "签到成功" in resp.message, resp.message)
        check("仅执行了该站点一次", len(called) == 1 and called[0]["id"] == 1, str(called))
        history = p.get_data(key="签到-2026-12-28") or {}
        check("签到历史 result 更新为成功",
              history["results"]["1"]["success"] is True
              and "签到成功" in history["results"]["1"]["message"], str(history["results"]["1"]))
        check("其他站点结果未被改动", history["results"]["2"]["success"] is True
              and history["results"]["3"]["success"] is False, str(history["results"]))
        check("do 列表包含站点 1 且不重复", history["do"].count(1) == 1, str(history["do"]))
        detail = p.get_data(key="12月28日") or []
        check("当日明细追加一条签到结果",
              len(detail) == 2 and detail[-1]["type"] == "签到" and detail[-1]["success"] is True
              and "签到成功" in detail[-1]["status"], str(detail[-1]))
        check("未发送额外通知", p.posted == [], str(p.posted))

        # 刷新详情页后该站点今日签到图标不再可点击
        page = p.get_page()
        dots = actionable_dots(page)
        check("刷新后站点 1 不再是异常图标", all(d["events"]["click"]["params"]["site_id"] != 1 for d in dots),
              str([d["events"]["click"]["params"] for d in dots]))


def test_retry_site_login_action():
    print("\n[接口：登录重试只写登录历史]")
    with patch.object(plugin_module, "SitesHelper", FakeSitesHelper), \
            patch.object(plugin_module, "datetime", FakeDateTime):
        p = make_plugin(datetime(2026, 12, 28, 10, 0, 0))
        seed_signin_history(p)
        p.save_data(key="登录-2026-12-28", value={
            "do": [1, 2], "retry": [1, 2],
            "results": {
                "1": {"success": False, "logged_in": False, "message": "模拟登录失败：Cookie 已失效"},
                "2": {"success": True, "logged_in": True, "message": "登录成功"},
            },
        })
        called = []
        p.login_site = lambda site: (called.append(site["id"]),
                                     SiteResult("高清杜比", "登录成功", True, True))[1]
        resp = p.retry_site(site_id="1", action="登录", apikey="test-token")
        check("登录重试返回成功", resp.success is True and called == [1], f"{resp.success} {called}")
        login_hist = p.get_data(key="登录-2026-12-28") or {}
        check("登录历史更新", login_hist["results"]["1"]["success"] is True, str(login_hist))
        sign_hist = p.get_data(key="签到-2026-12-28") or {}
        check("签到历史不受登录重试影响", sign_hist["results"]["1"]["success"] is False, str(sign_hist["results"]["1"]))
        detail = p.get_data(key="12月28日") or []
        check("明细追加登录记录", len(detail) == 1 and detail[-1]["type"] == "登录"
              and detail[-1]["status"] == "登录成功", str(detail))


def test_retry_site_auth_and_errors():
    print("\n[接口：鉴权、不存在站点、异常兜底、默认动作]")
    with patch.object(plugin_module, "SitesHelper", FakeSitesHelper), \
            patch.object(plugin_module, "datetime", FakeDateTime):
        p = make_plugin(datetime(2026, 12, 28, 10, 0, 0))
        bad = p.retry_site(site_id="1", action="签到", apikey="wrong")
        check("错误 apikey 被拒绝", bad.success is False and "API密钥" in bad.message, bad.message)
        missing = p.retry_site(site_id="99", action="签到", apikey="test-token")
        check("不存在站点返回失败", missing.success is False and "不存在" in missing.message, missing.message)
        empty = p.retry_site(site_id="", action="签到", apikey="test-token")
        check("空站点 ID 返回失败", empty.success is False and "不存在" in empty.message, empty.message)

        seen = {}

        def boom(site):
            seen["action"] = "签到"
            raise RuntimeError("网络超时")

        p.signin_site = boom
        crashed = p.retry_site(site_id="2", action="", apikey="test-token")
        check("异常被捕获并返回失败", crashed.success is False and "网络超时" in crashed.message, crashed.message)
        check("默认动作按签到执行", seen.get("action") == "签到", str(seen))
        hist = p.get_data(key="签到-2026-12-28") or {}
        check("异常结果也写入历史", hist["results"]["2"]["success"] is False
              and "网络超时" in hist["results"]["2"]["message"], str(hist.get("results")))

        # 重试关键字：按原始结果文本匹配，诊断文字不误触发
        p2 = make_plugin(datetime(2026, 12, 28, 10, 0, 0), retry_keyword="两步验证")
        p2.signin_site = lambda site: SiteResult.login_only("高清杜比", "站点要求两步验证")
        p2.retry_site(site_id="1", action="签到", apikey="test-token")
        h2 = p2.get_data(key="签到-2026-12-28") or {}
        check("诊断文字不误触发自定义重试关键词", 1 not in (h2.get("retry") or []), str(h2.get("retry")))

        p3 = make_plugin(datetime(2026, 12, 28, 10, 0, 0), retry_keyword="未确认")
        p3.signin_site = lambda site: SiteResult.login_only("高清杜比", "站点要求两步验证")
        p3.retry_site(site_id="1", action="签到", apikey="test-token")
        h3 = p3.get_data(key="签到-2026-12-28") or {}
        check("关键字命中原文时保留在重试列表", 1 in (h3.get("retry") or []), str(h3.get("retry")))

        apis = [item["path"] for item in SiteSignIn.get_api(p)]
        check("get_api 注册 /retry_site", "/retry_site" in apis, str(apis))


if __name__ == "__main__":
    test_page_click_events()
    test_retry_site_signin_success()
    test_retry_site_login_action()
    test_retry_site_auth_and_errors()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)
