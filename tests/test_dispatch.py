"""离线回归：主框架分派（专用处理器优先、登录站点默认全部、配置表单）。"""
import os
import sys
from unittest.mock import patch, Mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import stubs
stubs.install()

from ruamel.yaml import CommentedMap
from app.plugins.sitesignin import SiteSignIn
from app.plugins.sitesignin.sites.hddolby import HDDolby
from app.plugins.sitesignin.sites.sunnypt import SunnyPT
import app.sdk.network as sdk_network

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def plugin():
    p = object.__new__(SiteSignIn)
    p._site_schema = [HDDolby, SunnyPT]
    p.chain = SimpleNamespaceRun()
    p.stats = Mock()
    return p


class SimpleNamespaceRun:
    def run_module(self, *a, **k):
        return None


def site(url, name="测试站", cookie="uid=1; pass=x", apikey="", **kw):
    d = {"id": 1, "name": name, "url": url, "cookie": cookie, "ua": "UA",
         "proxy": False, "timeout": 5, "apikey": apikey}
    d.update(kw)
    return CommentedMap(d)


def test_build_class():
    print("\n[处理器分派]")
    p = plugin()
    check("sunnypt.top -> SunnyPT", p._SiteSignIn__build_class("https://sunnypt.top/") is SunnyPT)
    check("www.uhddolby.com -> HDDolby", p._SiteSignIn__build_class("https://www.uhddolby.com/") is HDDolby)
    check("hddolby旧域 -> HDDolby", p._SiteSignIn__build_class("https://hddolby.com/") is HDDolby)
    check("无关站点 -> None", p._SiteSignIn__build_class("https://example.com/") is None)


def test_signin_dispatch():
    print("\n[签到分派]")
    p = plugin()

    # 高清杜比：有 Cookie 时调用专用处理器，即使配置了 API Key 也不走 API 登录。
    s = site("https://www.uhddolby.com/", name="高清杜比", apikey="rsskey")
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = type("R", (), {
            "status_code": 200, "text": '<a href="logout.php">退出</a><b>今日已签到</b>',
            "content": '<a href="logout.php">退出</a><b>今日已签到</b>'.encode(),
            "encoding": "utf-8", "close": lambda self: None,
        })()
        result = p.signin_site(s)
        check("杜比有Cookie走专用签到成功", result.success and "签到" in result.message, result.message)
        check("杜比有APIKey也不走API登录", RU.return_value.get_res.called, "未访问签到页")

    # 高清杜比：无 Cookie 时，专用处理器返回明确失败，不应误报签到成功。
    s2 = site("https://www.uhddolby.com/", name="高清杜比", cookie="", apikey="rsskey")
    result = p.signin_site(s2)
    check("杜比无Cookie不误报成功", (not result.success) and "Cookie" in result.message, result.message)

    # 无关站点：走通用签到（attendance.php），验证访问的是签到入口。
    s3 = site("https://example.com/", name="其他站")
    with patch("app.plugins.sitesignin.RequestUtils") as RU:
        RU.return_value.get_res.return_value = type("R", (), {
            "status_code": 200, "text": '<a href="logout.php">退出</a><b>今日已签到</b>',
            "content": '<a href="logout.php">退出</a><b>今日已签到</b>'.encode(),
            "encoding": "utf-8", "close": lambda self: None,
        })()
        result = p.signin_site(s3)
        check("其他站走通用签到成功", result.success, result.message)
        url = RU.return_value.get_res.call_args.kwargs.get("url", "")
        check("通用签到请求attendance.php", url.endswith("/attendance.php"), url)


def test_form_and_defaults():
    print("\n[表单与默认值]")
    p = object.__new__(SiteSignIn)
    form, values = p.get_form()
    check("表单含签到站点", "sign_sites" in values)
    check("表单含登录站点", "login_sites" in values)
    check("登录站点默认全部", values["login_sites"] == ["all"], str(values["login_sites"]))
    check("默认未启用", values["enabled"] is False)


if __name__ == "__main__":
    test_build_class()
    test_signin_dispatch()
    test_form_and_defaults()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)
