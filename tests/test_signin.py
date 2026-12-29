"""离线回归：Sunny 与高清杜比专用处理器的签到/登录判定。"""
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
import requests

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


class Resp:
    def __init__(self, status=200, text="", payload=None, content=None):
        self.status_code = status
        self._text = text
        self._payload = payload
        self.content = content if content is not None else text.encode("utf-8")
        self.encoding = "utf-8"
        self.reason = "OK"
        self.closed = False

    @property
    def text(self):
        return self._text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def close(self):
        self.closed = True


def site(**kw):
    base = {
        "id": 1, "name": "测试站", "url": "https://www.uhddolby.com/",
        "cookie": "uid=1; pass=abc", "ua": "TestUA", "proxy": False, "timeout": 5,
        "apikey": "rsskey",
    }
    base.update(kw)
    return CommentedMap(base)


# ---------------------------------------------------------------- 高清杜比

def test_hddolby():
    print("\n[高清杜比]")
    h = HDDolby()

    # 域名匹配（新旧域名）
    check("匹配 www.uhddolby.com", h.match("https://www.uhddolby.com/"))
    check("匹配旧域 hddolby.com", h.match("https://hddolby.com/"))
    check("匹配 api 子域", h.match("https://api.uhddolby.com/"))
    check("不匹配无关域名", not h.match("https://hdarea.club/"))

    # 无 Cookie：API Key 不能冒充签到
    ok, msg = h.signin(site(cookie=""))
    check("无Cookie明确失败", (not ok) and "Cookie" in msg and "RSSKEY" in msg, msg)

    # 成功：可见完成文案
    page = '<html><body><a href="logout.php">退出</a><b>今日已签到</b></body></html>'
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page)
        ok, msg = h.signin(site())
        check("Cookie签到成功", ok and "签到成功" in msg, msg)
        call = RU.return_value.get_res.call_args
        check("请求attendance.php", call and call.kwargs.get("url", "").endswith("/attendance.php"), str(call))

    # 重复签到回执
    page2 = '<html><body><a href="logout.php">退出</a><div>请不要重复签到</div></body></html>'
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page2)
        ok, msg = h.signin(site())
        check("重复签到视为已签到", ok and "已签到" in msg, msg)

    # 登录表单：Cookie 失效
    page3 = '<html><body><form><input type="password" name="pw"></form></body></html>'
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page3)
        ok, msg = h.signin(site())
        check("登录表单判定Cookie失效", (not ok) and "Cookie 已失效" in msg, msg)

    # HTTP 403
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(status=403, text="forbidden")
        ok, msg = h.signin(site())
        check("HTTP403分类", (not ok) and "403" in msg, msg)

    # 两步验证拦截
    page4 = '<html><body><h1>两步验证</h1><input type="text" name="code"><button>提交</button></body></html>'
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page4)
        ok, msg = h.signin(site())
        check("两步验证明确提示", (not ok) and "两步验证" in msg, msg)

    # 未确认：有登录导航但无签到文案，回读后仍未确认
    page5 = '<html><body><a href="logout.php">退出</a><p>欢迎回来</p></body></html>'
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page5)
        ok, msg = h.signin(site())
        check("未确认不误报成功", (not ok) and "未返回明确的签到结果" in msg, msg)
        check("未确认时回读一次", RU.return_value.get_res.call_count == 2,
              str(RU.return_value.get_res.call_count))

    # 实测成功页（2026-12-29）：标题「签到成功」+ 「这是您的第 N 次签到，已连续签到 N 天，本次签到获得 N 个鲸币」
    page_real = ('<html><head><title>签到</title></head><body><a href="logout.php">退出</a>'
                 '<table><tr><td><b>签到成功</b></td></tr>'
                 '<tr><td>这是您的第 875 次签到，已连续签到 2 天，本次签到获得 300 个鲸币。</td></tr>'
                 '</table></body></html>')
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page_real)
        ok, msg = h.signin(site())
        check("实测成功页判签到成功", ok and "签到成功" in msg, msg)

    # 只有正文奖励句、没有「签到成功」标题也能确认
    page_real2 = ('<html><body><a href="logout.php">退出</a>'
                  '<div>这是您的第 875 次签到，已连续签到 2 天，本次签到获得 300 个鲸币。</div></body></html>')
    with patch("app.plugins.sitesignin.sites.hddolby.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(text=page_real2)
        ok, msg = h.signin(site())
        check("第N次签到奖励句判成功", ok and "签到成功" in msg, msg)


# ---------------------------------------------------------------- Sunny

def test_sunny():
    print("\n[Sunny]")
    s = SunnyPT()

    check("匹配 sunnypt.top", s.match("https://sunnypt.top/"))
    check("不匹配相似域名", not s.match("https://sunnypt.top.evil.com/"))

    ok, msg = s.signin(site(cookie="", url="https://sunnypt.top/"))
    check("无Cookie明确失败", (not ok) and "Cookie" in msg, msg)

    def session(token="a.b.c"):
        return Resp(status=200, payload={"data": {"accessToken": token}})

    # 今日已签到
    with patch("app.plugins.sitesignin.sites.sunnypt.RequestUtils") as RU:
        RU.return_value.get_res.side_effect = [
            session(),
            Resp(payload={"code": 0, "data": {"checked_in": True, "days": 3}}),
        ]
        ok, msg = s.signin(site(url="https://sunnypt.top/"))
        check("Sunny今日已签到", ok and "今日已签到" in msg, msg)

    # 提交签到成功
    with patch("app.plugins.sitesignin.sites.sunnypt.RequestUtils") as RU:
        RU.return_value.get_res.side_effect = [
            session(),
            Resp(payload={"code": 0, "data": {"checked_in": False}}),
        ]
        RU.return_value.post_res.return_value = Resp(
            payload={"code": 0, "data": {"points": 5, "days": 4}})
        ok, msg = s.signin(site(url="https://sunnypt.top/"))
        check("Sunny提交签到成功", ok and "魔力" in msg, msg)

    # 重复签到业务码
    with patch("app.plugins.sitesignin.sites.sunnypt.RequestUtils") as RU:
        RU.return_value.get_res.side_effect = [
            session(),
            Resp(payload={"code": 0, "data": {"checked_in": False}}),
        ]
        RU.return_value.post_res.return_value = Resp(payload={"code": 400001, "msg": "already"})
        ok, msg = s.signin(site(url="https://sunnypt.top/"))
        check("Sunny重复签到业务码", ok and "今日已签到" in msg, msg)

    # Cookie失效（会话401）
    with patch("app.plugins.sitesignin.sites.sunnypt.RequestUtils") as RU:
        RU.return_value.get_res.return_value = Resp(status=401, payload={})
        ok, msg = s.signin(site(url="https://sunnypt.top/"))
        check("Sunny会话401判Cookie失效", (not ok) and "失效" in msg, msg)

    # 令牌失效业务码
    with patch("app.plugins.sitesignin.sites.sunnypt.RequestUtils") as RU:
        RU.return_value.get_res.side_effect = [
            session(),
            Resp(payload={"code": 0, "data": {"checked_in": False}}),
        ]
        RU.return_value.post_res.return_value = Resp(payload={"code": 401000, "msg": "unauthorized"})
        ok, msg = s.signin(site(url="https://sunnypt.top/"))
        check("Sunny令牌失效", (not ok) and "失效" in msg, msg)


if __name__ == "__main__":
    test_hddolby()
    test_sunny()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)
