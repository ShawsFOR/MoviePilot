"""离线回归：登录/签到口径区分、通知统计、失败当日自动重试。"""
import os
import re
import sys
from datetime import datetime
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import stubs
stubs.install()

from ruamel.yaml import CommentedMap
import app.plugins.sitesignin as plugin_module
from app.plugins.sitesignin import SiteSignIn
from app.plugins.sitesignin.result import SiteResult
from app.plugins.sitesignin.notification import (
    build_notification_content,
    build_notification_types,
    build_template_vars,
)
from app.application.scheduling import _SchedulingStub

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
    current = datetime(2026, 12, 27, 8, 0, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.current

    @classmethod
    def today(cls):
        return cls.current


SITES = [
    {"id": 1, "name": "高清杜比", "url": "https://www.uhddolby.com/", "public": False},
    {"id": 2, "name": "麒麟", "url": "https://www.hdkyl.in/", "public": False},
]


class FakeSitesHelper:
    def get_indexers(self):
        return [dict(site) for site in SITES]

    def get_indexer(self, domain):
        return None


def make_plugin(now, *, retry_count=3, retry_interval=120, retry_keyword=None, notify=True):
    FakeDateTime.current = now
    p = SiteSignIn()
    p._site_schema = []
    p._enabled = True
    p._cron = ""
    p._notify = notify
    p._rich_notify = True
    p._queue_cnt = 1
    p._sign_sites = [1, 2]
    p._login_sites = [1, 2]
    p._retry_keyword = retry_keyword
    p._clean = False
    p._cookiecloud_sync = True
    p._retry_count = retry_count
    p._retry_interval = retry_interval
    p.posted = []
    p.post_message = lambda **kw: p.posted.append(kw)
    return p


def login_only_result():
    return SiteResult.login_only("高清杜比", "站点要求两步验证，请先在网页完成两步验证后更新 Cookie")


def success_result():
    return SiteResult("麒麟", "签到成功", True, True)


# ---------------------------------------------------------------- 通知口径

def test_notification_distinction():
    print("\n[通知统计：登录成功 / 确认签到 / 仅登录·签到未确认]")
    results = [
        SiteResult("站A", "签到成功", True, True),
        SiteResult("站B", "登录成功，签到未确认（站点要求两步验证）", False, True),
        SiteResult("站C", "Cookie已失效", False, False),
    ]
    tv = build_template_vars("2026-12-27", "签到", results, 3, [3])
    check("模板变量新增 login_succeeded", tv.get("login_succeeded") == 2, str(tv))
    content = build_notification_content("2026-12-27", "签到", results, 3, [3], [1, 2, 3])
    fields = {field.label: field.value for field in content.fields}
    check("签到通知「登录成功」=2", fields.get("登录成功") == "2 个", str(fields))
    check("签到通知「确认签到」=1", fields.get("确认签到") == "1 个", str(fields))
    check("签到通知「仅登录·签到未确认」=1", fields.get("仅登录·签到未确认") == "1 个", str(fields))
    check("签到通知「失败」=1", fields.get("失败") == "1 个", str(fields))

    login_content = build_notification_content("2026-12-27", "登录", results, 3, [], [1, 2, 3])
    login_fields = {field.label: field.value for field in login_content.fields}
    check("登录通知不显示「登录成功」汇总", "登录成功" not in login_fields, str(login_fields))
    check("登录通知保留「仅登录」标签", "仅登录" in login_fields, str(login_fields))

    types = build_notification_types()
    signin_sample = types[0].sample
    check("通知样例含登录成功行", "登录成功: 2 \n" in signin_sample.text, signin_sample.text)
    check("通知样例含仅登录·签到未确认行", "仅登录·签到未确认: 1 \n" in signin_sample.text, signin_sample.text)
    check("样例模板变量含 login_succeeded", signin_sample.variables.get("login_succeeded") == 2,
          str(signin_sample.variables))


# ---------------------------------------------------------------- 登录/签到口径

def test_login_only_result_and_keyword():
    print("\n[仅登录诊断与重试关键词隔离]")
    result = SiteResult.login_only("高清杜比", "签到页未识别到登录状态")
    check("仅登录不计签到成功", result.success is False and result.logged_in is True)
    check("仅登录保留诊断说明", result.message == "登录成功，签到未确认（签到页未识别到登录状态）", result.message)
    check("重试匹配沿用原文本", result.retry_message == "登录成功，签到未确认", result.retry_message)
    check("诊断词语不触发重试关键词", not re.search("签到页", result.retry_message or result.message))
    check("原文本仍可被精确关键词匹配", bool(re.search("^登录成功，签到未确认$", result.retry_message or result.message)))
    plain = SiteResult.login_only("站点", "")
    check("无诊断时保持原文", plain.message == "登录成功，签到未确认", plain.message)


def test_generic_signin_fallback_diagnostic():
    print("\n[通用签到回退登录：保留安全诊断]")
    p = object.__new__(SiteSignIn)
    p._site_schema = []
    p._cookiecloud_sync = True

    class Resp:
        status_code = 200
        text = "<html><body><p>请稍后再试</p></body></html>"

    class RU:
        def __init__(self, *a, **k):
            pass

        def get_res(self, *a, **k):
            return Resp()

    site = CommentedMap({"id": 1, "name": "普通站", "url": "https://example.org/",
                         "cookie": "uid=1", "ua": "UA", "proxy": False, "timeout": 5})
    with patch.object(plugin_module, "RequestUtils", RU):
        p._login_result = lambda site_info, site_module: SiteResult("普通站", "模拟登录成功", True, True)
        result = p.signin_site(site)
    check("签到页未识别登录但首页确认登录", result.success is False and result.logged_in is True, result.message)
    check("回退成功附加诊断原因", result.message == "登录成功，签到未确认（签到页未识别到登录状态）", result.message)
    check("回退结果保留重试原文", result.retry_message == "登录成功，签到未确认", result.retry_message)

    class RUEmpty:
        def __init__(self, *a, **k):
            pass

        def get_res(self, *a, **k):
            return None

    with patch.object(plugin_module, "RequestUtils", RUEmpty):
        p._login_result = lambda site_info, site_module: SiteResult("普通站", "模拟登录失败，无法打开网站！", False)
        failed = p.signin_site(site)
    check("双重失败保留合并原因", failed.message == "签到失败，无法打开网站！", failed.message)
    check("失败时清空回退诊断", failed.fallback_reason == "", failed.fallback_reason)
    check("双重失败未确认登录", failed.success is False and failed.logged_in is False)

    # 专用处理器失败后回退登录成功：保留受控诊断（如高清杜比两步验证提示）
    special = SiteSignIn._site_result(
        "高清杜比", False, "签到失败，站点要求两步验证，请先在网页完成两步验证后更新 Cookie", "签到")
    check("专用处理器失败原因作为回退诊断", special.fallback_reason ==
          "站点要求两步验证，请先在网页完成两步验证后更新 Cookie", special.fallback_reason)
    via_login = SiteResult.login_only(special.site_name, special.fallback_reason)
    check("专用处理器回退提示保留原因", via_login.message ==
          "登录成功，签到未确认（站点要求两步验证，请先在网页完成两步验证后更新 Cookie）", via_login.message)
    check("专用处理器回退原文用于重试匹配", via_login.retry_message == "登录成功，签到未确认", via_login.retry_message)


# ---------------------------------------------------------------- 当日自动重试

def test_same_day_retry_flow():
    print("\n[失败当日自动重试]")
    _SchedulingStub.reset()
    ran = []

    def run_plugin(p, outcomes):
        p.signin_site = lambda site: (ran.append(site["id"]), outcomes[site["id"]])[1]

    with patch.object(plugin_module, "SitesHelper", FakeSitesHelper), \
            patch.object(plugin_module, "datetime", FakeDateTime):
        p = make_plugin(datetime(2026, 12, 27, 8, 0, 0))
        outcomes = {1: login_only_result(), 2: success_result()}
        run_plugin(p, outcomes)

        p.sign_in()
        history = p.get_data(key="签到-2026-12-27") or {}
        check("首轮记录两个站点结果", len(history.get("results") or {}) == 2, str(history))
        check("仅登录·签到未确认写入历史",
              history["results"]["1"]["success"] is False and history["results"]["1"]["logged_in"] is True,
              str(history.get("results")))
        text = p.posted[0]["text"] if p.posted else ""
        check("纯文本通知含登录成功计数", "登录成功: 2 \n" in text, text)
        check("纯文本通知含确认签到计数", "确认签到成功: 1 \n" in text, text)
        check("纯文本通知含仅登录·签到未确认", "仅登录·签到未确认: 1 \n" in text, text)
        tv = p.posted[0].get("template_vars", {}) if p.posted else {}
        check("通知模板变量 login_succeeded=2", tv.get("login_succeeded") == 2, str(tv))
        check("首轮执行全部站点", ran == [1, 2], str(ran))

        calls = _SchedulingStub.once_jobs
        check("首轮失败后安排当日重试任务", len(calls) == 1, str(len(calls)))
        if calls:
            job = calls[-1]
            check("重试任务 ID 与插件 ID", job.plugin_id == "SiteSignIn" and job.job_id == "same_day_retry",
                  f"{job.plugin_id}/{job.job_id}")
            check("重试任务传 auto_retry", job.func_kwargs == {"auto_retry": True}, str(job.func_kwargs))
            check("重试延迟为 120 分钟", abs(job.delay_seconds - 7200) < 1, str(job.delay_seconds))

        # 第 1 次重试（10:00）：仅重跑未成功的站点 1
        FakeDateTime.current = datetime(2026, 12, 27, 10, 0, 0)
        ran.clear()
        p.sign_in(auto_retry=True)
        attempts = p.get_data(key="重试-2026-12-27") or {}
        check("第 1 次重试只执行未成功站点", ran == [1], str(ran))
        check("重试次数记录为 1", attempts.get("签到") == 1, str(attempts))
        check("仍失败时安排下一次重试", len(_SchedulingStub.once_jobs) == 2, str(len(_SchedulingStub.once_jobs)))
        if len(_SchedulingStub.once_jobs) == 2:
            check("下一次重试延迟 120 分钟",
                  abs(_SchedulingStub.once_jobs[-1].delay_seconds - 7200) < 1,
                  str(_SchedulingStub.once_jobs[-1].delay_seconds))

        # 第 2 次重试（12:00）：仍失败
        FakeDateTime.current = datetime(2026, 12, 27, 12, 0, 0)
        ran.clear()
        p.sign_in(auto_retry=True)
        attempts = p.get_data(key="重试-2026-12-27") or {}
        check("第 2 次重试执行并累计次数", ran == [1] and attempts.get("签到") == 2, str(attempts))
        check("第 2 次后仍安排重试", len(_SchedulingStub.once_jobs) == 3, str(len(_SchedulingStub.once_jobs)))

        # 第 3 次重试（14:00）：达到上限后不再安排
        FakeDateTime.current = datetime(2026, 12, 27, 14, 0, 0)
        ran.clear()
        p.sign_in(auto_retry=True)
        attempts = p.get_data(key="重试-2026-12-27") or {}
        check("第 3 次重试累计到上限", ran == [1] and attempts.get("签到") == 3, str(attempts))
        check("达到上限后不再安排重试", len(_SchedulingStub.once_jobs) == 3, str(len(_SchedulingStub.once_jobs)))


def test_same_day_retry_success_and_cutoff():
    print("\n[重试成功停止 / 跨日不安排 / 关键词隔离]")
    _SchedulingStub.reset()
    ran = []

    with patch.object(plugin_module, "SitesHelper", FakeSitesHelper), \
            patch.object(plugin_module, "datetime", FakeDateTime):
        p = make_plugin(datetime(2026, 12, 27, 8, 0, 0))
        outcomes = {1: login_only_result(), 2: success_result()}
        p.signin_site = lambda site: (ran.append(site["id"]), outcomes[site["id"]])[1]
        p.sign_in()
        FakeDateTime.current = datetime(2026, 12, 27, 10, 0, 0)
        outcomes[1] = SiteResult("高清杜比", "签到成功", True, True)
        ran.clear()
        p.sign_in(auto_retry=True)
        history = p.get_data(key="签到-2026-12-27") or {}
        check("重试成功后历史更新", history["results"]["1"]["success"] is True, str(history.get("results")))
        check("重试成功后不再安排下一次", len(_SchedulingStub.once_jobs) == 1,
              str(len(_SchedulingStub.once_jobs)))

        # 临近当日截止时间：下一次重试将跨日，不安排
        _SchedulingStub.reset()
        p2 = make_plugin(datetime(2026, 12, 27, 22, 0, 0))
        outcomes2 = {1: login_only_result(), 2: success_result()}
        p2.signin_site = lambda site: outcomes2[site["id"]]
        p2.sign_in()
        check("超过 23:30 截止不安排当日重试", len(_SchedulingStub.once_jobs) == 0,
              str(len(_SchedulingStub.once_jobs)))

        # 自定义重试关键词不匹配诊断文字，但当日自动重试仍会覆盖未确认站点
        _SchedulingStub.reset()
        p3 = make_plugin(datetime(2026, 12, 27, 8, 0, 0), retry_keyword="签到页")
        outcomes3 = {1: SiteResult.login_only("高清杜比", "站点要求两步验证"), 2: success_result()}
        p3.signin_site = lambda site: outcomes3[site["id"]]
        p3.sign_in()
        history3 = p3.get_data(key="签到-2026-12-27") or {}
        check("诊断文字不触发自定义重试关键词", history3.get("retry") == [], str(history3.get("retry")))
        check("未确认站点仍进入当日自动重试", len(_SchedulingStub.once_jobs) == 1,
              str(len(_SchedulingStub.once_jobs)))


if __name__ == "__main__":
    test_notification_distinction()
    test_login_only_result_and_keyword()
    test_generic_signin_fallback_diagnostic()
    test_same_day_retry_flow()
    test_same_day_retry_success_and_cutoff()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)
