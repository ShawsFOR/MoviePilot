"""恢复上游站点处理器后的关键场景回归。

覆盖原本被精简掉、导致「未确认/失败」的三个站点：
高清视界（API Key 签到）、学校（addbonus）、听听歌（signed.php），
以及高清杜比登录页不再被误判为两步验证。
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import stubs  # noqa: E402

stubs.install()
from ruamel.yaml import CommentedMap  # noqa: E402

import app.plugins.sitesignin.sites.hdarea as hdarea_mod  # noqa: E402
import app.plugins.sitesignin.sites.ttg as ttg_mod  # noqa: E402
import app.plugins.sitesignin.sites.btschool as btschool_mod  # noqa: E402
import app.plugins.sitesignin.sites.hddolby as hddolby_mod  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.content = text.encode("utf-8")
    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload
    def close(self):
        pass


def test_hdarea():
    print("[高清视界]")
    info = CommentedMap(url="https://hdarea.club/", name="高清视界", apikey="k" * 32,
                        cookie="", ua="UA", proxy=False, timeout=15)
    resp = FakeResp(payload={"success": True, "code": 0, "data": {"already_signed": False},
                             "message": ""})
    with patch.object(hdarea_mod, "RequestUtils") as R:
        R.return_value.post_res.return_value = resp
        ok, msg = hdarea_mod.HDArea().signin(info)
    check("API Key 签到成功", ok is True and msg == "签到成功")

    resp2 = FakeResp(payload={"success": True, "code": 0, "data": {"already_signed": True},
                              "message": "请不要重复签到哦"})
    with patch.object(hdarea_mod, "RequestUtils") as R:
        R.return_value.post_res.return_value = resp2
        ok, msg = hdarea_mod.HDArea().signin(info)
    check("API Key 今日已签到", ok is True and "已签到" in msg)


def test_ttg():
    print("[听听歌]")
    info = CommentedMap(url="https://totheglory.im/", name="听听歌", cookie="c=1",
                        ua="UA", proxy=False, render=False, timeout=15)
    index_html = 'signed_timestamp: "1700000000" signed_token: "tok123"'
    sign_resp = FakeResp(text="亲，您已连续签到 5 天，获得 0 积分")
    with patch.object(ttg_mod.TTG, "get_page_source", return_value=index_html), \
            patch.object(ttg_mod, "RequestUtils") as R:
        R.return_value.post_res.return_value = sign_resp
        ok, msg = ttg_mod.TTG().signin(info)
    check("signed.php 签到成功", ok is True and msg == "签到成功")

    with patch.object(ttg_mod.TTG, "get_page_source",
                      return_value='<html><body><b style="color:green;">已签到</b></body></html>'):
        ok, msg = ttg_mod.TTG().signin(info)
    check("页面已签到标记", ok is True and "已签到" in msg)


def test_btschool():
    print("[学校]")
    info = CommentedMap(url="https://pt.btschool.club/", name="学校", cookie="c=1",
                        ua="UA", proxy=False, render=True, timeout=30)
    pages = iter(["HOME_LOGGED_IN", "BONUS_OK_LOGGED_IN"])
    old_is_logged = btschool_mod.SiteUtils.is_logged_in
    old_evidence = btschool_mod.has_signin_evidence
    try:
        btschool_mod.SiteUtils.is_logged_in = staticmethod(lambda text: True)
        btschool_mod.has_signin_evidence = lambda text: "BONUS_OK" in text
        with patch.object(btschool_mod.BTSchool, "get_page_source",
                          side_effect=lambda **k: next(pages)):
            ok, msg = btschool_mod.BTSchool().signin(info)
    finally:
        btschool_mod.SiteUtils.is_logged_in = old_is_logged
        btschool_mod.has_signin_evidence = old_evidence
    check("addbonus 签到成功", ok is True and msg == "签到成功")

    old_is_logged = btschool_mod.SiteUtils.is_logged_in
    old_evidence = btschool_mod.has_signin_evidence
    try:
        btschool_mod.SiteUtils.is_logged_in = staticmethod(lambda text: True)
        btschool_mod.has_signin_evidence = lambda text: True
        with patch.object(btschool_mod.BTSchool, "get_page_source",
                          return_value="LOGGED_IN_ALREADY"):
            ok, msg = btschool_mod.BTSchool().signin(info)
    finally:
        btschool_mod.SiteUtils.is_logged_in = old_is_logged
        btschool_mod.has_signin_evidence = old_evidence
    check("首页已签到文案", ok is True and "已签到" in msg)


def test_hddolby_two_step():
    print("[高清杜比]")
    login_page = ('<html><body><p>请登录，如忘记密码可通过两步验证重置</p>'
                  '<form><input type="text" name="username">'
                  '<input type="password" name="password">'
                  '<button type="submit">登录</button></form></body></html>')
    with patch.object(hddolby_mod.HDDolby, "_fetch", return_value=(login_page, 200, None)):
        ok, msg = hddolby_mod.HDDolby().signin(CommentedMap(
            url="https://www.uhddolby.com/", name="高清杜比", cookie="c=1", ua="UA",
            proxy=False, render=False, timeout=15))
    check("登录页判 Cookie 失效而非两步验证", ok is False and "Cookie 已失效" in msg and "两步验证" not in msg)
    check("登录页不误判两步验证", hddolby_mod.HDDolby()._has_two_step(login_page) is False)

    otp_page = ('<html><body><p>两步验证</p><form>'
                '<input type="text" name="otp_code">'
                '<button type="submit">验证</button></form></body></html>')
    check("真实验证码页识别为两步验证", hddolby_mod.HDDolby()._has_two_step(otp_page) is True)

    summary = hddolby_mod.HDDolby._page_summary(
        "<html><head><title>签到</title></head><body><p>今日尚未签到</p></body></html>")
    check("未确认诊断摘要含标题与正文", "标题=签到" in summary and "今日尚未签到" in summary)

    css_page = ("<html><head><title>签到</title><style>span.tags{color:#fff}</style></head>"
                "<body><div class='notice'>您今天还没有签到</div></body></html>")
    css_summary = hddolby_mod.HDDolby._page_summary(css_page)
    check("诊断正文不含样式脚本",
          "span.tags" not in css_summary and "您今天还没有签到" in css_summary, css_summary)

    form_page = ('<html><body><form action="attendance.php?action=attend" method="post">'
                 '<input type="hidden" name="action" value="attend">'
                 '<input type="submit" name="submit" value="签到"></form>'
                 '<script>document.forms[0].action="attendance.php";document.forms[0].submit();</script>'
                 '</body></html>')
    structure = hddolby_mod.HDDolby._page_structure(form_page)
    check("结构诊断含签到表单", "form(post attendance.php?action=attend)" in structure
          and "submit:submit:签到" in structure, structure)
    check("结构诊断含相关脚本", "相关脚本[" in structure, structure)

    jump_page = ('<html><body>欢迎回来, shawson ( UID: 41720 ) [ 退出 ]'
                 '<script>location.href = "take2fa.php?returnto=%2Fattendance.php";</script>'
                 '</body></html>')
    check("JS 跳转 take2fa 识别为两步验证", hddolby_mod.HDDolby()._has_two_step(jump_page) is True)
    with patch.object(hddolby_mod.HDDolby, "_fetch", return_value=(jump_page, 200, None)):
        ok, msg = hddolby_mod.HDDolby().signin(CommentedMap(
            url="https://www.uhddolby.com/", name="高清杜比", cookie="c=1",
            ua="MoviePilot/3.4.2 (Linux 6.5.11-8-pve; x86_64)", proxy=False, render=False, timeout=15))
    check("JS 跳转 take2fa 报两步验证", ok is False and "两步验证" in msg and "未确认" not in msg, msg)

    check("MP 默认 UA 换成浏览器 UA",
          hddolby_mod.HDDolby._request_ua(CommentedMap(ua="MoviePilot/3.4.2 (Linux 6.5.11-8-pve; x86_64)"))
          .startswith("Mozilla/5.0"), hddolby_mod.HDDolby._request_ua(CommentedMap(ua="MoviePilot/3.4.2")))
    check("空 UA 用浏览器 UA",
          hddolby_mod.HDDolby._request_ua(CommentedMap(ua="")) == hddolby_mod.HDDolby._browser_ua)
    check("站点自定义浏览器 UA 保留",
          hddolby_mod.HDDolby._request_ua(CommentedMap(ua="Mozilla/5.0 Custom")) == "Mozilla/5.0 Custom")


if __name__ == "__main__":
    test_hdarea()
    test_ttg()
    test_btschool()
    test_hddolby_two_step()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    sys.exit(0 if FAIL == 0 else 1)
