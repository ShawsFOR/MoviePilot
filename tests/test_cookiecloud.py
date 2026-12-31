"""离线回归：专用站点从 CookieCloud 同步最新 Cookie 并在失效时重试。"""
import os
import sys
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import stubs
stubs.install()

from ruamel.yaml import CommentedMap
from app.plugins.sitesignin import SiteSignIn
from app.plugins.sitesignin.sites.hddolby import HDDolby
from app.plugins.sitesignin.sites.sunnypt import SunnyPT
from app.db.oper.site import SiteOper

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def plugin(sync=True):
    p = object.__new__(SiteSignIn)
    p._site_schema = [HDDolby, SunnyPT]
    p._cookiecloud_sync = sync
    return p


def site(url, name="测试站", cookie="old=1", **kw):
    base = {"id": 1, "name": name, "url": url, "cookie": cookie, "ua": "UA",
            "proxy": False, "timeout": 5, "apikey": ""}
    base.update(kw)
    return CommentedMap(base)


def fake_cookiecloud(responses):
    """构造假 CookieCloudHelper；记录 download 调用次数。"""
    calls = []

    class FakeHelper:
        def __init__(self, *a, **k):
            pass

        def download(self):
            calls.append(1)
            idx = min(len(calls) - 1, len(responses) - 1)
            return responses[idx]

    return FakeHelper, calls


def reset_oper():
    SiteOper.updated = {}


def test_flags():
    print("\n[处理器标记]")
    check("Sunny 声明 cookiecloud_sync", SunnyPT.cookiecloud_sync is True)
    check("高清杜比声明 cookiecloud_sync", HDDolby.cookiecloud_sync is True)


def test_sunny_sync_before_signin():
    print("\n[签到前同步 CookieCloud]")
    reset_oper()
    p = plugin()
    seen = []
    Fake, calls = fake_cookiecloud([({"sunnypt.top": "fresh=2"}, "")])

    def fake_signin(self, info):
        seen.append(info.get("cookie"))
        return True, "签到成功，今日已签到，连续 2 天"

    s = site("https://sunnypt.top/", name="Sunny", cookie="old=1", apikey="rsskey")
    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(SunnyPT, "signin", fake_signin):
        result = p.signin_site(s)
    check("先后拉到最新 Cookie", seen == ["fresh=2"], str(seen))
    check("新 Cookie 写回站点管理", SiteOper.updated.get("sunnypt.top") == "fresh=2", str(SiteOper.updated))
    check("签到使用新 Cookie 并成功", result.success, result.message)
    check("CookieCloud 只下载一次", len(calls) == 1, str(len(calls)))


def test_hddolby_domain_matching():
    print("\n[高清杜比域名匹配]")
    reset_oper()
    p = plugin()

    # 新域精确命中
    seen = []
    Fake, _ = fake_cookiecloud([({"uhddolby.com": "du=new"}, "")])

    def fake_signin(self, info):
        seen.append(info.get("cookie"))
        return True, "签到成功"

    s = site("https://www.uhddolby.com/", name="高清杜比", cookie="old=1")
    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(HDDolby, "signin", fake_signin):
        p.signin_site(s)
    check("uhddolby.com 键命中", seen == ["du=new"], str(seen))
    check("写回规范域名 uhddolby.com", SiteOper.updated.get("uhddolby.com") == "du=new", str(SiteOper.updated))

    # 只有旧域键时按处理器 match 兜底
    reset_oper()
    p2 = plugin()
    seen2 = []
    Fake2, _ = fake_cookiecloud([({"hddolby.com": "legacy=3"}, "")])

    def fake_signin2(self, info):
        seen2.append(info.get("cookie"))
        return True, "签到成功"

    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake2), \
            patch.object(HDDolby, "signin", fake_signin2):
        p2.signin_site(site("https://www.uhddolby.com/", name="高清杜比", cookie="old=1"))
    check("旧域 hddolby.com 兜底命中", seen2 == ["legacy=3"], str(seen2))


def test_same_cookie_no_write():
    print("\n[Cookie 未变化不写库]")
    reset_oper()
    p = plugin()
    seen = []
    Fake, _ = fake_cookiecloud([({"sunnypt.top": "b=2;a=1"}, "")])

    def fake_signin(self, info):
        seen.append(info.get("cookie"))
        return True, "今日已签到"

    s = site("https://sunnypt.top/", name="Sunny", cookie="a=1; b=2")
    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(SunnyPT, "signin", fake_signin):
        p.signin_site(s)
    check("顺序不同但内容相同不写库", SiteOper.updated == {}, str(SiteOper.updated))
    check("沿用原 Cookie", seen == ["a=1; b=2"], str(seen))


def test_retry_after_cookie_failure():
    print("\n[Cookie 失效后换新重试]")
    reset_oper()
    p = plugin()
    Fake, calls = fake_cookiecloud([
        ({"sunnypt.top": "old=1"}, ""),      # 首次：与本地一致，不更新
        ({"sunnypt.top": "fresh=2"}, ""),    # 失效后强制重新拉取：已有新 Cookie
    ])
    seen = []

    def fake_signin(self, info):
        cookie = info.get("cookie")
        seen.append(cookie)
        if cookie == "fresh=2":
            return True, "签到成功"
        return False, "签到失败，Cookie 已失效，请重新登录站点更新Cookie"

    s = site("https://sunnypt.top/", name="Sunny", cookie="old=1")
    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(SunnyPT, "signin", fake_signin):
        result = p.signin_site(s)
    check("首次失败后用新 Cookie 重试", seen == ["old=1", "fresh=2"], str(seen))
    check("重试成功", result.success and "签到成功" in result.message, result.message)
    check("新 Cookie 已写回", SiteOper.updated.get("sunnypt.top") == "fresh=2", str(SiteOper.updated))
    check("强制重拉一次（共 2 次下载）", len(calls) == 2, str(len(calls)))


def test_cache_shared_between_sites():
    print("\n[同一轮多站点共享下载缓存]")
    reset_oper()
    p = plugin()
    Fake, calls = fake_cookiecloud([({"sunnypt.top": "s=1", "uhddolby.com": "d=1"}, "")])

    def fake_signin(self, info):
        return True, "签到成功"

    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(SunnyPT, "signin", fake_signin), \
            patch.object(HDDolby, "signin", fake_signin):
        p.signin_site(site("https://sunnypt.top/", name="Sunny", cookie="old=1"))
        p.signin_site(site("https://www.uhddolby.com/", name="高清杜比", cookie="old=2"))
    check("两个站点只下载一次 CookieCloud", len(calls) == 1, str(len(calls)))
    check("两个站点 Cookie 均已更新",
          SiteOper.updated.get("sunnypt.top") == "s=1" and SiteOper.updated.get("uhddolby.com") == "d=1",
          str(SiteOper.updated))


def test_disabled_and_unavailable():
    print("\n[开关与故障兜底]")
    reset_oper()
    p = plugin(sync=False)
    seen = []
    Fake, calls = fake_cookiecloud([({"sunnypt.top": "fresh=2"}, "")])

    def fake_signin(self, info):
        seen.append(info.get("cookie"))
        return True, "签到成功"

    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(SunnyPT, "signin", fake_signin):
        p.signin_site(site("https://sunnypt.top/", name="Sunny", cookie="old=1"))
    check("关闭开关时不访问 CookieCloud", len(calls) == 0, str(len(calls)))
    check("关闭开关时沿用原 Cookie", seen == ["old=1"], str(seen))

    # CookieCloudHelper 不可用（离线测试 / 旧版本）时不报错，按原 Cookie 执行
    p2 = plugin()
    seen2 = []

    def fake_signin2(self, info):
        seen2.append(info.get("cookie"))
        return True, "签到成功"

    with patch("app.plugins.sitesignin.CookieCloudHelper", None), \
            patch.object(SunnyPT, "signin", fake_signin2):
        result = p2.signin_site(site("https://sunnypt.top/", name="Sunny", cookie="old=1"))
    check("CookieCloud 不可用时正常签到", result.success and seen2 == ["old=1"], result.message)


def test_login_path_retry():
    print("\n[登录路径同样支持]")
    reset_oper()
    p = plugin()
    Fake, calls = fake_cookiecloud([
        ({"uhddolby.com": "old=1"}, ""),
        ({"uhddolby.com": "fresh=2"}, ""),
    ])
    seen = []

    def fake_login(self, info):
        cookie = info.get("cookie")
        seen.append(cookie)
        if cookie == "fresh=2":
            return True, "模拟登录成功"
        return False, "模拟登录失败，Cookie 已失效，请重新登录后更新 Cookie"

    s = site("https://www.uhddolby.com/", name="高清杜比", cookie="old=1")
    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(HDDolby, "login", fake_login):
        result = p.login_site(s)
    check("登录失败后换新 Cookie 重试", seen == ["old=1", "fresh=2"], str(seen))
    check("登录重试成功", result.success, result.message)
    check("登录重试写回 Cookie", SiteOper.updated.get("uhddolby.com") == "fresh=2", str(SiteOper.updated))


def test_form_default():
    print("\n[配置表单]")
    p = object.__new__(SiteSignIn)
    form, values = p.get_form()
    check("表单含 cookiecloud_sync", "cookiecloud_sync" in values)
    check("默认开启 CookieCloud 同步", values["cookiecloud_sync"] is True, str(values.get("cookiecloud_sync")))
    text = str(form)
    check("表单提示包含 Sunny / 高清杜比", "Sunny" in text and "高清杜比" in text)


def test_retry_after_two_step():
    print("\n[站点要求两步验证时强制换新 Cookie 重试]")
    reset_oper()
    p = plugin()
    Fake, calls = fake_cookiecloud([
        ({"uhddolby.com": "old=1"}, ""),      # 首次：与本地一致，不更新
        ({"uhddolby.com": "fresh=2"}, ""),    # 两步验证后强制重新拉取：已有新 Cookie
    ])
    seen = []

    def fake_signin(self, info):
        cookie = info.get("cookie")
        seen.append(cookie)
        if cookie == "fresh=2":
            return True, "签到成功"
        return False, "签到失败，站点要求两步验证，请先在网页完成两步验证后更新 Cookie"

    s = site("https://www.uhddolby.com/", name="高清杜比", cookie="old=1")
    with patch("app.plugins.sitesignin.CookieCloudHelper", Fake), \
            patch.object(HDDolby, "signin", fake_signin):
        result = p.signin_site(s)
    check("两步验证后换新 Cookie 重试", seen == ["old=1", "fresh=2"], str(seen))
    check("重试成功", result.success and "签到成功" in result.message, result.message)
    check("新 Cookie 已写回", SiteOper.updated.get("uhddolby.com") == "fresh=2", str(SiteOper.updated))


if __name__ == "__main__":
    test_flags()
    test_sunny_sync_before_signin()
    test_hddolby_domain_matching()
    test_same_cookie_no_write()
    test_retry_after_cookie_failure()
    test_retry_after_two_step()
    test_cache_shared_between_sites()
    test_disabled_and_unavailable()
    test_login_path_retry()
    test_form_default()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)
