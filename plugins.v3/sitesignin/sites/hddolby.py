# -*- coding: utf-8 -*-
"""
高清杜比（UHDDolby / www.uhddolby.com）签到处理器。

与上游 autosignin 的差异（本插件存在的核心原因）：
- 上游把该站当作「API 站点」，只用 RSSKEY 做连接检测，结果永远是
  「登录成功，签到未确认」。而该站真正的签到必须靠 Cookie 访问 attendance.php；
  API Key（RSSKEY）仅用于搜索/下载/用户信息，不能签到。
- 站点已换域 www.uhddolby.com，旧域 hddolby.com 仍可能留在站点配置里，
  签到入口一律按站点配置的地址推导，兼容新旧域名。
- 站点对新网络首次使用的 Cookie 可能要求两步验证，此时签到会失败，必须给出明确提示，
  不能误报为签到成功或简单的 Cookie 失效。
- 不把「HTTP 200 / 页面含登录导航 / 历史日历里的已签到」当作当天签到完成，
  只在可见页面命中明确的完成文案时确认成功。
"""

import re
import time
from typing import Optional, Tuple

import chardet
import requests
from lxml import etree
from ruamel.yaml import CommentedMap

from app.adapters.network.browser import PlaywrightHelper
from app.plugins.sitesignin.result import (has_login_evidence, has_login_form,
                                           has_signin_evidence, is_challenge_page,
                                           visible_html)
from app.plugins.sitesignin.sites import _ISiteSigninHandler, match_site_domain
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.network import RequestUtils


class HDDolby(_ISiteSigninHandler):
    """高清杜比：Cookie 签到 attendance.php，API Key 不参与签到判定。"""

    # 签到 / 登录前从 CookieCloud 同步最新 Cookie，Cookie 失效时换新后重试。
    cookiecloud_sync = True

    site_url = "www.uhddolby.com"
    # 签到走 attendance.php，失败后回退首页确认登录，二者是不同入口，允许回退。
    signin_is_login = False
    # 签到页的明确完成文案优先于发言区里「签到失败」字样的公告原文。
    positive_evidence_wins = True

    _signin_path = "attendance.php"
    _min_timeout = 60
    _read_attempts = 2
    _retry_pause = 2

    # 明确的当天完成文案（NexusPHP 衍生站点常见写法）
    # 实测成功页（2026-12-29）：标题「签到成功」+ 正文
    # 「这是您的第 875 次签到，已连续签到 2 天，本次签到获得 300 个鲸币。」
    _success_texts = (
        "签到成功", "此次签到您获得", "本次签到您获得", "签到已得",
        r"这是您的第\s*\d+\s*次签到", r"本次签到获得\s*\d+\s*个?鲸币",
        "今日已签到", "今天已签到", "您今天已经签到", "你今天已经签到",
        "您今日已经签到", "你今日已经签到", "已经签到", "已签到", "已经打卡",
    )
    # 「今日已签到」的重复提交回执，等同完成
    _repeat_texts = (
        "请不要重复签到", "请勿重复签到", "今天已经签到过", "今日已经签到过",
        "已经签到过了", "今天已签到过", "今日已签到过",
    )
    # 两步验证提示（firlab 记录：新网络首次使用 Cookie 会要求两步验证）
    _twostep_hints = ("两步验证", "两步认证", "二次验证", "双重验证", "two-step", "two factor", "2fa")

    _last_error = None

    @classmethod
    def match(cls, url: str) -> bool:
        """匹配新旧域名：hddolby.com 与 uhddolby.com（含 www 与子域）。"""
        return match_site_domain(url, "hddolby.com", "uhddolby.com")

    def signin(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """用站点 Cookie 访问 attendance.php，只在明确完成文案出现时确认签到。"""
        self._last_error = None
        cookie = str(site_info.get("cookie") or "").strip()
        if not cookie:
            # 关键：API Key / RSSKEY 不能签到，不能让连接检测冒充签到成功。
            return False, ("签到失败，高清杜比签到需要站点 Cookie"
                           "（API Key / RSSKEY 仅用于搜索下载，不能签到），请在站点管理中填写 Cookie")

        base = str(site_info.get("url") or "").strip().rstrip("/")
        if not base:
            return False, "签到失败，未配置站点地址"
        url = f"{base}/{self._signin_path}"

        page, status, fatal = self._fetch(url, site_info)
        if fatal:
            return False, fatal
        if status is not None and status != 200:
            return False, self._http_failure(status)

        if not page:
            return False, "签到失败，签到页返回空页面"
        if is_challenge_page(page):
            return False, "签到失败，站点被 Cloudflare 等防护拦截，请开启浏览器仿真"
        # 先判登录表单：未登录时会跳转到登录页，登录页里的字样不应被误判为两步验证。
        if has_login_form(page):
            return False, "签到失败，Cookie 已失效，请重新登录后更新 Cookie"
        if self._has_two_step(page):
            return False, "签到失败，站点要求两步验证，请先在网页完成两步验证后更新 Cookie"

        verified, message = self._verify(page, site_info)
        if verified:
            return True, message

        # 提交后未确认：attendance.php 为幂等 GET，回读一次再判定，避免异步跳转漏判。
        retry_page, retry_status, retry_fatal = self._fetch(url, site_info)
        if not retry_fatal and retry_status == 200 and retry_page:
            verified, message = self._verify(retry_page, site_info)
            if verified:
                return True, message
            if has_login_evidence(retry_page):
                self._log_unconfirmed(retry_page, site_info, url)
                return False, "签到失败，已确认登录但签到页未返回明确的签到结果"

        # 未确认登录时，框架会回退首页/API 确认登录，记为「登录成功，签到未确认」。
        self._log_unconfirmed(retry_page or page, site_info, url)
        return False, f"签到失败，签到页未返回明确的签到结果{self._reason_suffix()}"

    def login(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """签到任务已用同一 Cookie 访问站点；单独的登录任务回退首页确认。"""
        cookie = str(site_info.get("cookie") or "").strip()
        if not cookie:
            # 没有 Cookie 时交给框架的 API 连接检测（RSSKEY）确认登录。
            return False, "模拟登录失败，未配置站点 Cookie"
        return self._login_base(site_info)

    # ------------------------------------------------------------------ 请求

    # 站点按「设备指纹」判定两步验证，MP 默认的 MoviePilot/xxx 脚本 UA 会被当成陌生设备，
    # 访问 attendance.php 时通过 JS 跳转到 take2fa.php；使用常见浏览器 UA 才与网页登录态一致。
    _browser_ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36")

    @classmethod
    def _request_ua(cls, site_info: CommentedMap) -> str:
        """默认脚本 UA（MoviePilot/xxx）统一换成浏览器 UA；站点管理里显式配置的浏览器 UA 保留。"""
        ua = str(site_info.get("ua") or "").strip()
        lowered = ua.lower()
        if not ua or lowered.startswith("moviepilot") or "/moviepilot" in lowered:
            return cls._browser_ua
        return ua

    def _fetch(self, url: str, site_info: CommentedMap) -> Tuple[str, Optional[int], Optional[str]]:
        """读取签到页：返回 (页面, HTTP 状态, 致命错误)。网络异常时重试一次。"""
        ua = self._request_ua(site_info)
        render = bool(site_info.get("render"))
        proxies = settings.PROXY if site_info.get("proxy") else None
        proxy_server = settings.PROXY_SERVER if site_info.get("proxy") else None
        timeout = self._timeout(site_info)
        base = str(site_info.get("url") or "").strip().rstrip("/")
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if base:
            headers["Referer"] = f"{base}/"

        for attempt in range(1, self._read_attempts + 1):
            response = None
            try:
                if render:
                    page = PlaywrightHelper().get_page_source(
                        url=url, cookies=site_info.get("cookie"), ua=ua,
                        proxies=proxy_server, timeout=timeout,
                    ) or ""
                    return page, 200 if page else None, None
                response = RequestUtils(cookies=site_info.get("cookie"), ua=ua, headers=headers,
                                        proxies=proxies, timeout=timeout).get_res(url=url)
                if response is None:
                    raise RuntimeError("无法访问签到页")
                return self._decode(response), response.status_code, None
            except Exception as err:
                self._last_error = err
                logger.error(f"高清杜比签到请求异常（第 {attempt}/{self._read_attempts} 次）：{url} {str(err)}")
                if attempt < self._read_attempts:
                    time.sleep(self._retry_pause)
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
        return "", None, f"签到失败，{self._reason('无法访问签到页')}"

    @staticmethod
    def _decode(response) -> str:
        """按响应字节检测编码，避免中文站点乱码导致文案匹配失败。"""
        raw = getattr(response, "content", None)
        if not raw:
            return getattr(response, "text", "") or ""
        try:
            encoding = (chardet.detect(raw) or {}).get("encoding") or "utf-8"
            return raw.decode(encoding, errors="replace")
        except Exception:
            return getattr(response, "text", "") or ""

    @classmethod
    def _timeout(cls, site_info: CommentedMap) -> int:
        try:
            configured = int(site_info.get("timeout") or 0)
        except (TypeError, ValueError):
            configured = 0
        return max(configured, cls._min_timeout)

    @staticmethod
    def _page_summary(page: str, limit: int = 200) -> str:
        """未确认时记录签到页标题与可见正文，便于核对站点实际返回了什么页面。"""
        try:
            document = etree.HTML(page or "")
            title = re.sub(r"\s+", " ", " ".join(document.xpath("//title//text()"))).strip() \
                if document is not None else ""
        except Exception:
            title = ""
        try:
            # 先移除 head/style/script 等不可见节点，避免正文被 CSS 占满。
            visible = etree.HTML(visible_html(page or ""))
            text = re.sub(r"\s+", " ", " ".join(visible.itertext())).strip() \
                if visible is not None else ""
        except Exception:
            text = ""
        return f"标题={title or '-'}；正文={(text[:limit] or '-')}"

    @staticmethod
    def _page_structure(page: str, limit: int = 240) -> str:
        """提取表单、签到链接与相关脚本，判断签到页是否需要提交表单或依赖 JS 自动签到。"""
        try:
            document = etree.HTML(page or "")
        except Exception:
            document = None
        if document is None:
            return "-"
        parts = []
        for form in document.xpath("//form")[:3]:
            action = re.sub(r"\s+", "", form.get("action") or form.get("data-url") or "")[:80]
            method = (form.get("method") or "get").lower()
            fields = []
            for field in form.xpath(".//input | .//button | .//select")[:8]:
                name = field.get("name") or ""
                kind = (field.get("type") or field.tag or "").lower()
                label = re.sub(r"\s+", "", field.get("value") or "".join(field.itertext()))[:12]
                fields.append(f"{kind}:{name}:{label}")
            parts.append(f"form({method} {action})[{','.join(fields)}]")
        links = []
        for node in document.xpath("//a[@href] | //button"):
            href = re.sub(r"\s+", "", node.get("href") or node.get("onclick") or "")
            label = re.sub(r"\s+", "", "".join(node.itertext()))[:12]
            if label and re.search(r"attend|checkin|check-in|签到|簽到", f"{href} {label}", re.I):
                links.append(f"{label}->{href[:60]}")
        if links:
            parts.append("签到链接[" + ",".join(links[:5]) + "]")
        scripts = []
        for script in document.xpath("//script"):
            code = re.sub(r"\s+", " ", "".join(script.itertext()))
            if re.search(r"attend|checkin|check-in", code, re.I):
                snippet = re.search(r".{0,40}(?:attend|checkin|check-in).{0,60}", code, re.I)
                scripts.append(snippet.group(0) if snippet else code[:80])
        if scripts:
            parts.append("相关脚本[" + " | ".join(scripts[:3]) + "]")
        return ("；".join(parts))[:limit] if parts else "未发现签到表单/链接/脚本"

    @classmethod
    def _log_unconfirmed(cls, page: str, site_info: CommentedMap, url: str) -> None:
        """未确认时输出可读诊断，包含实际请求地址、UA 与页面结构。"""
        logger.info(f"高清杜比 签到页未命中完成文案：{cls._page_summary(page)}；"
                    f"地址={url}；UA={cls._request_ua(site_info)}；render={bool(site_info.get('render'))}")
        logger.info(f"高清杜比 签到页结构：{cls._page_structure(page)}")

    # ------------------------------------------------------------------ 判定

    def _verify(self, page: str, site_info: CommentedMap) -> Tuple[bool, str]:
        """只接受可见页面里的明确完成文案；重复提交回执等同今日已签到。"""
        if has_signin_evidence(page):
            return True, "签到成功"
        if self.sign_in_result(page, self._success_texts):
            return True, "签到成功"
        if self.sign_in_result(page, self._repeat_texts):
            return True, "今日已签到"
        return False, ""

    def _has_two_step(self, page: str) -> bool:
        """识别两步验证/二次验证拦截页：验证字样 + 真正的验证码输入入口。

        只看任意 <button> 太宽松，登录页或普通页面含「两步验证」说明时会被误判，
        这里要求出现 otp/code/verify 类输入框，或数字输入框配合验证码字样。
        """
        lowered = page.lower()
        if not any(hint in lowered for hint in self._twostep_hints):
            return False
        # 站点在正常页面里用 JS 跳转 take2fa.php（无验证码输入框的跳转页）也是两步验证拦截
        if "take2fa.php" in lowered or re.search(
            r"location\.href\s*=\s*[\"'][^\"']*(?:take2fa|2fa|twofa|two_step|two-step)", lowered
        ):
            return True
        if re.search(
            r"<input[^>]*(?:name|id)\s*=\s*[\"'][^\"']*(?:code|otp|totp|2fa|verify|token)[^\"']*[\"']",
            lowered,
        ):
            return True
        return bool(re.search(r"<input[^>]*type\s*=\s*[\"']?(?:number|tel)", lowered)) and bool(
            re.search(r"验证码|驗證碼|verification code|auth code", lowered)
        )

    @staticmethod
    def _http_failure(status: int) -> str:
        if status == 401:
            return "签到失败，站点访问被拒绝（HTTP 401），请检查 Cookie"
        if status == 403:
            return "签到失败，站点访问被拒绝（HTTP 403），可能是防护或两步验证拦截"
        if status == 429:
            return "签到失败，站点访问频率受限（HTTP 429）"
        if status >= 500:
            return f"签到失败，站点服务异常（HTTP {status}）"
        return f"签到失败，签到页状态码：{status}"

    def _reason(self, default: str) -> str:
        error = self._last_error
        if isinstance(error, requests.exceptions.Timeout):
            return "请求超时"
        if isinstance(error, requests.exceptions.RequestException):
            return "网络连接失败"
        return default

    def _reason_suffix(self) -> str:
        error = self._last_error
        if isinstance(error, requests.exceptions.Timeout):
            return "（请求超时）"
        if isinstance(error, requests.exceptions.RequestException):
            return "（网络连接失败）"
        return ""

    def _login_base(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """用 Cookie 访问首页确认登录状态（签到页以外的最小验证）。"""
        base = str(site_info.get("url") or "").strip().rstrip("/")
        if not base:
            return False, "模拟登录失败，未配置站点地址"
        page, status, fatal = self._fetch(base, site_info)
        if fatal:
            return False, fatal.replace("签到失败", "模拟登录失败", 1)
        if status is not None and status != 200:
            return False, self._http_failure(status).replace("签到失败", "模拟登录失败", 1)
        if not page:
            return False, "模拟登录失败，站点返回空页面"
        if is_challenge_page(page):
            return False, "模拟登录失败，站点被 Cloudflare 等防护拦截，请开启浏览器仿真"
        if has_login_form(page):
            return False, "模拟登录失败，Cookie 已失效，请重新登录后更新 Cookie"
        if has_login_evidence(page):
            return True, "模拟登录成功"
        return False, "模拟登录失败，未识别到登录状态"
