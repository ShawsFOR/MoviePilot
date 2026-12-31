# -*- coding: utf-8 -*-
"""
站点签到优化（Sunny / 高清杜比）

基于 jxxghp/MoviePilot-Plugins 的 autosignin 精简而来，只做两件事：
1. 签到：仅处理「签到站点」里勾选的站点；内置 Sunny 与高清杜比专用处理器，
   其余站点走通用 attendance.php 网页签到。
2. 登录保号：处理「登录站点」里勾选的站点；默认使用站点管理里的全部站点。

与上游的关键差异：
- 高清杜比不再被当作「仅 API 登录」站点，而是用 Cookie 真正签到 attendance.php，
  解决「登录成功，签到未确认」的问题；API Key（RSSKEY）不冒充签到。
- 去掉其余 23 个专用站点处理器、Cloudflare 自动优选、随机调度等无关功能。
"""

import re
import threading
import time
import traceback
from datetime import datetime, timedelta
from multiprocessing.dummy import Pool as ThreadPool
from typing import Any, List, Dict, Optional, Tuple
from urllib.parse import urljoin

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from ruamel.yaml import CommentedMap

from app import schemas
from app.adapters.network.browser import PlaywrightHelper
from app.db.oper.site import SiteOper
from app.foundation.reflection import ModuleHelper
from app.plugins.sitesignin.notification import (
    build_notification_content,
    build_notification_types,
    build_template_vars,
)
from app.plugins.sitesignin.result import (SiteResult, has_login_evidence, has_login_form,
                                           has_signin_evidence, is_challenge_page,
                                           merge_failure_messages)
from app.sdk.config import settings
from app.sdk.events import eventmanager, Event
from app.sdk.logging import logger
from app.sdk.network import RequestUtils, SitesHelper
from app.sdk.plugin import _PluginBase
from app.sdk.utilities import StringUtils
from app.schemas.types import EventType, MessageType

# MoviePilot 自带的 CookieCloud 下载/解密入口（v3.3.6+）。离线测试或旧版本可能缺失。
try:
    from app.adapters.external.cookiecloud import CookieCloudHelper
except Exception:  # pragma: no cover - 兼容旧路径
    try:
        from app.sdk._legacy.cookiecloud import CookieCloudHelper
    except Exception:
        CookieCloudHelper = None

_LEGACY_REUSED_LOGIN = "登录成功（签到任务已确认）"
_REUSED_LOGIN = "登录成功（复用登录结果）"
_SAME_DAY_RETRY_JOB_ID = "same_day_retry"
_SAME_DAY_RETRY_CUTOFF = (23, 30)


class SiteSignIn(_PluginBase):
    """精简版站点签到：只签到勾选站点，Sunny 与高清杜比走专用处理器。"""

    plugin_name = "站点签到优化"
    plugin_desc = "Sunny / 高清杜比签到优化，解决签到失败与未确认。"
    plugin_icon = "signin.png"
    plugin_version = "1.2.5"
    plugin_author = "Shawson"
    author_url = "https://github.com/ShawsFOR/MoviePilot"
    plugin_config_prefix = "sitesignin_"
    plugin_order = 0
    auth_level = 2

    _ALL_SITES = "all"
    _HISTORY_DAYS = 14
    _DEFAULT_SOURCE_PLUGIN = "AutoSignIn"  # 上游 autosignin 的类名（数据所属 plugin_id）

    _scheduler: Optional[BackgroundScheduler] = None
    _site_schema: list = []

    _enabled: bool = False
    _cron: str = ""
    _onlyonce: bool = False
    _notify: bool = True
    _rich_notify: bool = True
    _queue_cnt: int = 5
    _sign_sites: list = []
    _login_sites: list = []
    _retry_keyword: Optional[str] = None
    _clean: bool = False
    _cookiecloud_sync: bool = True
    _retry_count: int = 3
    _retry_interval: int = 120

    # ------------------------------------------------------------------ 生命周期

    def init_plugin(self, config: dict = None):
        """加载配置并注册需要立即执行的任务。"""
        self.stop_service()
        self._rich_notify = (config or {}).get("rich_notify", True)
        self._cookiecloud_sync = (config or {}).get("cookiecloud_sync", True)
        if config:
            self._enabled = config.get("enabled")
            self._cron = config.get("cron")
            self._onlyonce = config.get("onlyonce")
            self._notify = config.get("notify")
            self._queue_cnt = config.get("queue_cnt") or 5
            self._sign_sites = config.get("sign_sites") or []
            self._login_sites = config.get("login_sites") or []
            self._retry_keyword = config.get("retry_keyword")
            self._clean = config.get("clean")
            self._retry_count = self._to_int(config.get("retry_count"), 3, minimum=0)
            self._retry_interval = self._to_int(config.get("retry_interval"), 120, minimum=0)

            # 过滤掉已删除的站点
            all_sites = [site.id for site in SiteOper().list_order_by_pri()] + \
                        [site.get("id") for site in self.__custom_sites()]
            self._sign_sites = ([self._ALL_SITES] if self._ALL_SITES in self._sign_sites else
                                [site_id for site_id in all_sites if site_id in self._sign_sites])
            self._login_sites = ([self._ALL_SITES] if self._ALL_SITES in self._login_sites else
                                 [site_id for site_id in all_sites if site_id in self._login_sites])

            # 一次性历史数据迁移：从原签到插件复制历史到本插件，完成后清空标记。
            migrate_from = str(config.get("migrate_from") or "").strip()
            if migrate_from:
                try:
                    moved = self.__migrate_history(migrate_from)
                    logger.info(f"从原插件 {migrate_from} 迁移历史数据完成：{moved} 条")
                    self.post_message(title="站点签到优化：历史数据迁移完成",
                                      text=f"从 {migrate_from} 迁移签到/登录历史 {moved} 条。")
                except Exception as e:
                    logger.error(f"从原插件 {migrate_from} 迁移历史数据失败：{str(e)}")
                    traceback.print_exc()
            self.__update_config()

        if self._enabled or self._onlyonce:
            self._site_schema = ModuleHelper.load(
                "app.plugins.sitesignin.sites",
                filter_func=lambda _, obj: hasattr(obj, "match"),
            )
            if self._enabled and not self._onlyonce:
                self.__restore_same_day_retry()
            if self._onlyonce:
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                logger.info("站点签到优化服务启动，立即运行一次")
                self._scheduler.add_job(
                    func=self.sign_in, trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                    name="站点签到优化",
                )
                self._onlyonce = False
                self.__update_config()
                if self._scheduler.get_jobs():
                    self._scheduler.print_jobs()
                    self._scheduler.start()

    def get_state(self) -> bool:
        return self._enabled

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "notify": self._notify,
            "rich_notify": self._rich_notify,
            "cron": self._cron,
            "onlyonce": self._onlyonce,
            "queue_cnt": self._queue_cnt,
            "sign_sites": self._sign_sites,
            "login_sites": self._login_sites,
            "retry_keyword": self._retry_keyword,
            "clean": self._clean,
            "cookiecloud_sync": self._cookiecloud_sync,
            "retry_count": self._retry_count,
            "retry_interval": self._retry_interval,
            "migrate_from": "",
        })

    def __migrate_history(self, source_plugin: str) -> int:
        """从原签到插件复制历史数据到本插件；只补缺失项，不覆盖已有数据。"""
        source_plugin = str(source_plugin or "").strip()
        if not source_plugin or source_plugin == self.__class__.__name__:
            return 0
        source_data = self.get_data(plugin_id=source_plugin) or []
        day_pattern = re.compile(r"^\d{1,2}月\d{1,2}日$")
        summary_pattern = re.compile(r"^(?:签到|登录)-\d{4}-\d{2}-\d{2}$")
        migrated = 0
        for row in source_data:
            key = getattr(row, "key", None)
            if not key:
                continue
            key = str(key)
            if not (day_pattern.match(key) or summary_pattern.match(key)):
                continue
            # 已有数据不覆盖（含空列表以外的任何值）
            if self.get_data(key=key) is not None:
                continue
            value = getattr(row, "value", None)
            if value is None:
                continue
            self.save_data(key=key, value=value)
            migrated += 1
        return migrated

    def stop_service(self):
        if self._scheduler:
            try:
                self._scheduler.shutdown()
            except Exception:
                pass
            finally:
                self._scheduler = None

    # ------------------------------------------------------------------ 命令 / 服务 / 通知

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": "/site_signin",
            "event": EventType.PluginAction,
            "desc": "站点签到（优化版）",
            "category": "站点",
            "data": {"action": "site_signin"},
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        return [{
            "path": "/signin_by_domain",
            "endpoint": self.signin_by_domain,
            "methods": ["GET"],
            "summary": "站点签到",
            "description": "使用站点域名签到站点",
        }, {
            "path": "/retry_site",
            "endpoint": self.retry_site,
            "methods": ["GET"],
            "summary": "重试单个站点",
            "description": "详情页点击今日异常图标后，立即重试该站点的签到或登录",
        }]

    def get_notification_types(self) -> List[Any]:
        return build_notification_types()

    def get_service(self) -> List[Dict[str, Any]]:
        if self._enabled and self._cron:
            try:
                if str(self._cron).strip().count(" ") == 4:
                    return [{
                        "id": "SiteSignIn",
                        "name": "站点签到优化服务",
                        "trigger": CronTrigger.from_crontab(self._cron),
                        "func": self.sign_in,
                        "kwargs": {},
                    }]
                value = float(str(self._cron).strip())
                return [{
                    "id": "SiteSignIn",
                    "name": "站点签到优化服务",
                    "trigger": "interval",
                    "func": self.sign_in,
                    "kwargs": {"hours": value},
                }]
            except Exception as err:
                logger.error(f"定时任务配置错误：{str(err)}")
        elif self._enabled:
            return [{
                "id": "SiteSignIn",
                "name": "站点签到优化服务",
                "trigger": "cron",
                "func": self.sign_in,
                "kwargs": {"hour": 8, "minute": 0},
            }]
        return []

    @staticmethod
    def _to_int(value: Any, default: int, minimum: int = 0) -> int:
        """把配置里的数字文本安全转为整数，非法值回退默认值。"""
        try:
            number = int(str(value).strip()) if value is not None and str(value).strip() != "" else default
        except (TypeError, ValueError):
            number = default
        return max(minimum, number)

    # ------------------------------------------------------------------ 配置表单

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        site_options = ([{"title": "全部", "value": self._ALL_SITES}]
                        + [{"title": site.name, "value": site.id}
                           for site in SiteOper().list_order_by_pri()]
                        + [{"title": site.get("name"), "value": site.get("id")}
                           for site in self.__custom_sites()])
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 3}, 'content': [{
                                'component': 'VSwitch', 'props': {'model': 'enabled', 'label': '启用插件'}}]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 3}, 'content': [{
                                'component': 'VSwitch', 'props': {'model': 'notify', 'label': '发送通知'}}]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 3}, 'content': [{
                                'component': 'VSwitch', 'props': {
                                    'model': 'rich_notify', 'label': '优化消息通知样式',
                                    'hint': '支持的渠道使用富文本，关闭后恢复纯文本。',
                                    'persistent-hint': True}}]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 3}, 'content': [{
                                'component': 'VSwitch', 'props': {'model': 'onlyonce', 'label': '立即运行一次'}}]},
                        ],
                    },
                    {
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VSwitch', 'props': {
                                    'model': 'cookiecloud_sync', 'label': '自动从 CookieCloud 同步 Cookie（Sunny / 高清杜比）',
                                    'hint': '签到 / 登录前直接读取 CookieCloud 最新 Cookie，发现更新就写回站点管理；Cookie 失效时自动换新 Cookie 重试一次。CookieCloud 中的 Cookie 本身已过期时仍需重新登录站点。',
                                    'persistent-hint': True}}]}],
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 4}, 'content': [{
                                'component': 'VCronField', 'props': {
                                    'model': 'cron', 'label': '执行周期',
                                    'placeholder': '5位cron或间隔小时数，留空默认每天8点'}}]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 4}, 'content': [{
                                'component': 'VTextField', 'props': {
                                    'model': 'queue_cnt', 'label': '并发数量'}}]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 4}, 'content': [{
                                'component': 'VTextField', 'props': {
                                    'model': 'retry_keyword', 'label': '重试关键词',
                                    'placeholder': '支持正则，命中才重签；留空则重签全部'}}]},
                        ],
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 4}, 'content': [{
                                'component': 'VTextField', 'props': {
                                    'model': 'retry_count', 'label': '失败当日重试次数',
                                    'placeholder': '默认 3 次；0 关闭当日自动重试',
                                    'hint': '签到/登录失败的站点当天自动重试；包含「仅登录·签到未确认」。',
                                    'persistent-hint': True}}]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 4}, 'content': [{
                                'component': 'VTextField', 'props': {
                                    'model': 'retry_interval', 'label': '重试间隔（分钟）',
                                    'placeholder': '默认 120 分钟',
                                    'hint': '只安排到当天 23:30 之前，跨日交给下一天正常任务。'}}]},
                        ],
                    },
                    {
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'content': [{
                                'component': 'VTextField', 'props': {
                                    'model': 'migrate_from',
                                    'label': '从原插件迁移历史数据',
                                    'placeholder': self._DEFAULT_SOURCE_PLUGIN,
                                    'hint': '填入原签到插件ID（一般为 AutoSignIn），保存配置后把它的签到/登录历史复制过来；只补本插件缺失的记录，不覆盖新数据。迁移一次后自动清空。',
                                    'persistent-hint': True}}]}],
                    },
                    {
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'content': [{
                                'component': 'VSelect', 'props': {
                                    'chips': True, 'multiple': True, 'model': 'sign_sites',
                                    'label': '签到站点', 'items': site_options,
                                    'hint': '仅签到这里勾选的站点；选「全部」则自动包含后续新增站点。',
                                    'persistent-hint': True}}]}],
                    },
                    {
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'content': [{
                                'component': 'VSelect', 'props': {
                                    'chips': True, 'multiple': True, 'model': 'login_sites',
                                    'label': '登录站点', 'items': site_options,
                                    'hint': '选「全部」即使用站点管理里的全部站点；也可自行勾选。留空时按全部站点处理。',
                                    'persistent-hint': True}}]}],
                    },
                    {
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'content': [{
                                'component': 'VAlert', 'props': {
                                    'type': 'info', 'variant': 'tonal',
                                    'text': 'Sunny 与高清杜比使用专用签到处理器：Sunny 经会话令牌签到；'
                                            '高清杜比必须用 Cookie 访问 attendance.php，'
                                            '仅填 RSSKEY/API Key 无法签到，会明确提示。'
                                            '已确认登录但未确认签到记为「登录成功」与「仅登录·签到未确认」，不计入确认签到。'}}]}],
                    },
                    {
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'content': [{
                                'component': 'VAlert', 'props': {
                                    'type': 'warning', 'variant': 'tonal',
                                    'text': '程序签到/登录不一定被站点定义为活跃，仍存在掉号风险，请结合站点公告自行把握。'}}]}],
                    },
                ],
            }
        ], {
            "enabled": False,
            "notify": True,
            "rich_notify": True,
            "cron": "",
            "onlyonce": False,
            "clean": False,
            "queue_cnt": 5,
            "sign_sites": [],
            "login_sites": [self._ALL_SITES],
            "retry_keyword": "",
            "cookiecloud_sync": True,
            "retry_count": 3,
            "retry_interval": 120,
            "migrate_from": "",
        }

    # ------------------------------------------------------------------ 站点解析

    def __custom_sites(self) -> List[Any]:
        try:
            return self.get_configured_sites() or []
        except Exception:
            return []

    @staticmethod
    def _site_host(url: str) -> str:
        from urllib.parse import urlsplit
        if not url:
            return ""
        return (urlsplit(str(url) if "//" in str(url) else f"//{url}").hostname or "").rstrip(".").lower()

    def sign_in(self, event: Event = None, auto_retry: bool = False):
        """自动签到 + 模拟登录入口；auto_retry 为当日失败自动重试。"""
        if event:
            event_data = event.event_data
            if not event_data or event_data.get("action") != "site_signin":
                return
            logger.info("收到命令，开始站点签到优化 ...")
            self.post_message(channel=event.event_data.get("channel"),
                              title="开始站点签到 ...",
                              userid=event.event_data.get("user"))

        today = datetime.today()
        signin_results = {}
        if self._sign_sites:
            signin_results = self.__do(today=today, type_str="签到", do_sites=self._sign_sites,
                                       event=event, auto_retry=auto_retry) or {}
        # 登录站点：勾选则按勾选；未勾选则使用站点管理里的全部站点。
        login_sites = self._login_sites or [self._ALL_SITES]
        self.__do(today=today, type_str="登录", do_sites=login_sites, event=event,
                  signin_results=signin_results, auto_retry=auto_retry)

    def _clean_history(self, today: datetime):
        """清除 14 天窗口外的签到/登录历史。"""
        first_day = today.date() - timedelta(days=self._HISTORY_DAYS - 1)
        for data in self.get_data() or []:
            key = data.key
            if re.fullmatch(r"(?:签到|登录|重试)-\d{4}-\d{2}-\d{2}", key):
                try:
                    day = datetime.strptime(key.split("-", 1)[1], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day < first_day:
                    self.del_data(key=key)

    def __do(self, today: datetime, type_str: str, do_sites: list, event: Event = None,
             signin_results: dict = None, auto_retry: bool = False) -> dict:
        """执行并保存实际结果；登录复用本轮签到验证，通知只列独立执行的站点。"""
        self._clean_history(today)
        today_str = today.strftime('%Y-%m-%d')
        today_history = self.get_data(key=type_str + "-" + today_str)
        results = (today_history or {}).get("results") or {}

        builtin_sites = [site for site in SitesHelper().get_indexers() if not site.get("public")]
        builtin_site_ids = {site.get("id") for site in builtin_sites}
        all_sites = builtin_sites + self.__custom_sites()
        if do_sites and self._ALL_SITES not in do_sites:
            do_sites = [site for site in all_sites if site.get("id") in do_sites]
        else:
            do_sites = all_sites
        selected_site_ids = [site.get("id") for site in do_sites]

        if auto_retry:
            if not today_history:
                logger.info(f"今日 {today_str} 尚无{type_str}记录，跳过自动重试")
                return {}
            if not self._retry_count:
                logger.info(f"已关闭当日自动重试，跳过{type_str}")
                return {}
            pending_ids = [site_id for site_id in selected_site_ids
                           if str(site_id) in results and not (results.get(str(site_id)) or {}).get("success")]
            do_sites = [site for site in do_sites if site.get("id") in pending_ids]
            if not do_sites:
                logger.info(f"今日 {today_str} 没有需要自动重试的{type_str}站点")
                return {str(site_id): results[str(site_id)] for site_id in selected_site_ids
                        if str(site_id) in results}
            attempts_key = f"重试-{today_str}"
            attempts = self.get_data(key=attempts_key)
            if not isinstance(attempts, dict):
                attempts = {}
            attempts[type_str] = int(attempts.get(type_str) or 0) + 1
            self.save_data(key=attempts_key, value=attempts)
            logger.info(f"开始自动重试今日未成功的{type_str}站点（第 {attempts[type_str]}/{self._retry_count} 次）："
                        f"{'、'.join(str(site.get('name')) for site in do_sites)}")
        elif not today_history or self._clean:
            logger.info(f"{today_str} 开始对已选站点执行{type_str}")
            if self._clean:
                self._clean = False
        else:
            retry_sites = today_history.get("retry") or []
            already_sites = today_history.get("do") or []
            no_sites = [site for site in do_sites if
                        site.get("id") not in already_sites or site.get("id") in retry_sites
                        or not (results.get(str(site.get("id")), {}).get("success")
                                or results.get(str(site.get("id")), {}).get("logged_in"))]
            if not no_sites:
                logger.info(f"{today_str} 没有需要再次{type_str}的站点，本次跳过")
                self.__schedule_same_day_retry(today, type_str, selected_site_ids, results)
                return {str(site_id): results[str(site_id)] for site_id in selected_site_ids
                        if str(site_id) in results}
            do_sites = no_sites
            logger.info(f"今日 {today_str} 已执行{type_str}，重试未确认登录或命中关键词的站点")

        if not do_sites:
            logger.info(f"没有需要{type_str}的站点")
            return {}

        logger.info(f"开始执行{type_str}任务 ...")
        reused_ids = set()
        if type_str == "签到":
            with ThreadPool(min(len(do_sites), max(1, int(self._queue_cnt)))) as p:
                status = p.map(self.signin_site, do_sites)
        else:
            reused = signin_results or {}
            reused_ids = {site.get("id") for site in do_sites if str(site.get("id")) in reused}
            login_sites = [site for site in do_sites if site.get("id") not in reused_ids]
            login_results = {}
            if login_sites:
                with ThreadPool(min(len(login_sites), max(1, int(self._queue_cnt)))) as p:
                    login_results = dict(zip([site.get("id") for site in login_sites],
                                             p.map(self.login_site, login_sites)))
            status = []
            for site in do_sites:
                if site.get("id") not in reused_ids:
                    status.append(login_results[site.get("id")])
                    continue
                result = reused[str(site.get("id"))]
                logged_in = bool(result.get("success") or result.get("logged_in"))
                status.append(SiteResult(
                    site.get("name"),
                    _REUSED_LOGIN if logged_in else result["message"],
                    logged_in, logged_in,
                    retry_message=_LEGACY_REUSED_LOGIN if logged_in else "",
                ))

        if not status:
            logger.error(f"站点{type_str}任务失败！")
            self.__update_config()
            return {}

        logger.info(f"站点{type_str}任务完成！")
        label = f"{datetime.now().month}月{datetime.now().day}日"
        today_data = self.get_data(label)
        if today_data and not isinstance(today_data, list):
            today_data = [today_data]
        today_data = today_data or []
        for site, s in zip(do_sites, status):
            today_data.append({
                "site": s[0], "status": s[1], "site_id": site.get("id"), "type": type_str,
                "success": s.success, "logged_in": s.logged_in,
            })
        self.save_data(label, today_data)

        retry_sites = []
        retry_msg = []
        login_success_msg = []
        sign_success_msg = []
        already_sign_msg = []
        failed_msg = []
        for site, s in zip(do_sites, status):
            site_name = s[0]
            site_id = site.get("id")
            results[str(site_id)] = {"success": s.success, "message": s.message, "logged_in": s.logged_in}
            if site_id not in reused_ids and not s.logged_in \
                    and ("Cookie已失效" in s.message or "Cookie 已失效" in s.message) \
                    and site_id in builtin_site_ids:
                logger.info(f"触发站点 {site_name} 自动登录更新Cookie和Ua")
                self.eventmanager.send_event(EventType.PluginAction,
                                             {"site_id": site_id, "action": "site_refresh"})
            if not s.completed:
                retry_sites.append(site_id)
            if self._retry_keyword and site_id:
                match = re.search(self._retry_keyword, s.retry_message or s.message)
                if match:
                    if site_id not in retry_sites:
                        retry_sites.append(site_id)
                    if site_id not in reused_ids:
                        retry_msg.append(s)
                    continue
            if site_id in reused_ids:
                continue
            if not s.completed:
                failed_msg.append(s)
            elif not s.success or "登录成功" in s.message:
                login_success_msg.append(s)
            elif "签到成功" in str(s):
                sign_success_msg.append(s)
            elif '已签到' in str(s):
                already_sign_msg.append(s)
            else:
                failed_msg.append(s)

        if not self._retry_keyword:
            retry_sites = selected_site_ids
        self.save_data(key=type_str + "-" + today_str,
                       value={"do": selected_site_ids, "retry": retry_sites, "results": results})

        notify_rows = [(site, result) for site, result in zip(do_sites, status)
                       if site.get("id") not in reused_ids]
        notify_status = [result for _, result in notify_rows]
        notify_retry = [site_id for site_id in retry_sites if site_id not in reused_ids]
        if self._notify and notify_rows:
            messages = login_success_msg + sign_success_msg + already_sign_msg + failed_msg + retry_msg
            detail = "\n".join([f'【{s[0]}】{s[1]}' for s in messages if s])
            if type_str == "签到":
                counts = (f"登录成功: {sum(s.logged_in for s in notify_status)} \n"
                          f"确认签到成功: {sum(s.success for s in notify_status)} \n"
                          f"仅登录·签到未确认: {sum(s.logged_in and not s.success for s in notify_status)} \n")
            else:
                counts = f"确认登录成功: {sum(s.success for s in notify_status)} \n"
            counts += f"登录或访问失败: {sum(not s.completed for s in notify_status)} \n"
            total_count = len(selected_site_ids) - len(reused_ids)
            notice_type = "signin" if type_str == "签到" else "login"
            template_vars = build_template_vars(today_str, type_str, notify_status, total_count, notify_retry)
            rich_kwargs = {}
            if self._rich_notify:
                rich_kwargs["rich_content"] = build_notification_content(
                    today_str, type_str, notify_status, total_count, notify_retry,
                    [site.get("id") for site, _ in notify_rows],
                )
            self.post_message(title=f"【站点自动{type_str}】",
                              mtype=MessageType.SiteMessage,
                              text=f"全部{type_str}数量: {total_count} \n"
                                   f"本次{type_str}数量: {len(notify_rows)} \n"
                                   f"下次{type_str}数量: {len(notify_retry)} \n"
                                   f"{counts}{detail}",
                              notice_type=notice_type,
                              template_vars=template_vars,
                              **rich_kwargs)
        if event and notify_rows:
            self.post_message(channel=event.event_data.get("channel"),
                              title=f"站点{type_str}完成！", userid=event.event_data.get("user"))
        self.__schedule_same_day_retry(today, type_str, selected_site_ids, results)
        self.__update_config()
        return {str(site_id): results[str(site_id)] for site_id in selected_site_ids if str(site_id) in results}

    # ------------------------------------------------------------------ 当日自动重试

    def _schedule_once_job(self, delay_seconds: float) -> bool:
        """通过宿主调度器安排一次性重试任务，失败时记录日志而不影响主流程。"""
        try:
            from app.application.scheduling import add_plugin_once_job
            return bool(add_plugin_once_job(
                self.__class__.__name__, _SAME_DAY_RETRY_JOB_ID, self.sign_in,
                "站点签到失败当日重试", delay_seconds=delay_seconds,
                func_kwargs={"auto_retry": True},
            ))
        except Exception as err:
            logger.warning(f"注册当日重试任务失败：{err}")
            return False

    def __schedule_same_day_retry(self, today: datetime, type_str: str,
                                  selected_site_ids: list, results: dict) -> None:
        """失败的站点在当日按间隔自动重试，次数用完后停止，跨日交给下一次正常任务。"""
        pending = [site_id for site_id in selected_site_ids
                   if str(site_id) in results and not (results.get(str(site_id)) or {}).get("success")]
        if not pending:
            return
        if self._retry_count <= 0 or self._retry_interval <= 0:
            return
        today_str = today.strftime('%Y-%m-%d')
        attempts = self.get_data(key=f"重试-{today_str}")
        used = int((attempts or {}).get(type_str) or 0) if isinstance(attempts, dict) else 0
        if used >= self._retry_count:
            logger.info(f"今日{type_str}失败站点已达当日重试上限（{self._retry_count} 次），"
                        f"剩余 {len(pending)} 个站点交由下次正常任务")
            return
        now = datetime.now()
        cutoff = now.replace(hour=_SAME_DAY_RETRY_CUTOFF[0], minute=_SAME_DAY_RETRY_CUTOFF[1],
                             second=0, microsecond=0)
        next_run = now + timedelta(minutes=self._retry_interval)
        if next_run > cutoff:
            logger.info(f"下一次{type_str}重试时间 {next_run.strftime('%H:%M')} 超过当日 "
                        f"{cutoff.strftime('%H:%M')}，不再安排当日重试")
            return
        if self._schedule_once_job(max(1.0, (next_run - now).total_seconds())):
            logger.info(f"已安排当日{type_str}重试：{len(pending)} 个未成功站点，"
                        f"{next_run.strftime('%H:%M')} 执行（第 {used + 1}/{self._retry_count} 次）")

    def __restore_same_day_retry(self) -> None:
        """插件重载或重启后，按今日仍失败的站点恢复尚未到期的当日重试。"""
        if self._retry_count <= 0 or self._retry_interval <= 0:
            return
        today = datetime.now()
        today_str = today.strftime('%Y-%m-%d')
        for type_str in ("签到", "登录"):
            history = self.get_data(key=type_str + "-" + today_str)
            if not isinstance(history, dict):
                continue
            selected_site_ids = history.get("do") or []
            results = history.get("results") or {}
            pending = [site_id for site_id in selected_site_ids
                       if str(site_id) in results and not (results.get(str(site_id)) or {}).get("success")]
            if not pending:
                continue
            self.__schedule_same_day_retry(today, type_str, selected_site_ids, results)

    # ------------------------------------------------------------------ 签到 / 登录执行

    def __build_class(self, url) -> Any:
        """按站点地址匹配专用签到处理器。"""
        for site_schema in self._site_schema:
            try:
                if site_schema.match(url):
                    return site_schema
            except Exception as e:
                logger.error("站点模块加载失败：%s" % str(e))
        return None

    def signin_by_domain(self, url: str, apikey: str) -> schemas.Response:
        """按域名签到单个站点（API）。"""
        if apikey != settings.API_TOKEN:
            return schemas.Response(success=False, message="API密钥错误")
        domain = StringUtils.get_url_domain(url)
        site_info = SitesHelper().get_indexer(domain)
        if not site_info:
            return schemas.Response(success=False, message=f"站点【{url}】不存在")
        result = self.signin_site(site_info)
        return schemas.Response(
            success=result.success,
            message=f"站点【{result.site_name}】{result.message}",
            data={"signin_success": result.success, "login_success": result.logged_in},
        )

    def _find_site_for_retry(self, site_id: Any) -> Optional[CommentedMap]:
        """按站点 ID 查找内置站点或已启用自定义站点，供详情页单个重试使用。"""
        target = str(site_id)
        if not target:
            return None
        candidates = [site for site in SitesHelper().get_indexers() if not site.get("public")]
        candidates += self.__custom_sites()
        for site in candidates:
            if str(site.get("id")) == target:
                return site
        return None

    def _save_single_result(self, site: dict, action: str, result: SiteResult) -> None:
        """把详情页手动重试的结果写回当日明细与签到/登录历史，刷新页面即可看到新状态。"""
        now = datetime.now()
        today_str = now.strftime('%Y-%m-%d')
        label = f"{now.month}月{now.day}日"
        site_id = site.get("id")

        detail = self.get_data(label)
        if detail and not isinstance(detail, list):
            detail = [detail]
        detail = list(detail or [])
        detail.append({
            "site": result.site_name or site.get("name"),
            "status": result.message,
            "site_id": site_id,
            "type": action,
            "success": result.success,
            "logged_in": result.logged_in,
        })
        self.save_data(label, detail)

        history_key = action + "-" + today_str
        history = self.get_data(key=history_key)
        if not isinstance(history, dict):
            history = {}
        done = list(history.get("do") or [])
        if site_id not in done:
            done.append(site_id)
        results = dict(history.get("results") or {})
        results[str(site_id)] = {
            "success": result.success,
            "message": result.message,
            "logged_in": result.logged_in,
        }
        retry = [item for item in (history.get("retry") or []) if item != site_id]
        if not self._retry_keyword:
            retry = list(done)
        else:
            needs_retry = not result.completed
            if not needs_retry:
                needs_retry = bool(re.search(
                    self._retry_keyword, result.retry_message or result.message or ""))
            if needs_retry and site_id not in retry:
                retry.append(site_id)
        self.save_data(key=history_key, value={"do": done, "retry": retry, "results": results})

    def retry_site(self, site_id: str = "", action: str = "签到", apikey: str = "") -> schemas.Response:
        """详情页点击今日异常图标后，立即重试该站点的签到或登录。"""
        if apikey != settings.API_TOKEN:
            return schemas.Response(success=False, message="API密钥错误")
        site = self._find_site_for_retry(site_id)
        if not site:
            return schemas.Response(success=False, message=f"站点【{site_id}】不存在")
        action = "登录" if str(action or "").strip() == "登录" else "签到"
        site_name = site.get("name") or str(site_id)
        logger.info(f"收到手动重试请求：站点【{site_name}】{action}")
        try:
            result = self.login_site(site) if action == "登录" else self.signin_site(site)
        except Exception as err:
            traceback.print_exc()
            logger.error(f"手动重试站点【{site_name}】{action}异常：{err}")
            result = self._site_result(site_name, False, f"{action}失败：{str(err)}", action)
        try:
            self._save_single_result(site=site, action=action, result=result)
        except Exception as err:
            logger.error(f"保存手动重试结果失败：站点【{site_name}】{action}：{err}")
        logger.info(f"手动重试完成：站点【{site_name}】{action} -> {result.message}")
        return schemas.Response(
            success=bool(result.success),
            message=f"站点【{site_name}】{result.message}",
            data={"site_id": site.get("id"), "action": action,
                  "success": bool(result.success), "logged_in": bool(result.logged_in)},
        )

    @staticmethod
    def _site_request_ua(site_info: CommentedMap) -> str:
        site_ua = str(site_info.get("ua") or "").strip()
        configured = str(getattr(settings, "SITE_USER_AGENT", "") or "").strip()
        default = str(getattr(settings, "USER_AGENT", "") or "").strip()
        if site_ua and site_ua != default:
            return site_ua
        return configured or site_ua or default

    @classmethod
    def _with_site_ua(cls, site_info: CommentedMap) -> CommentedMap:
        if not site_info:
            return site_info
        resolved = cls._site_request_ua(site_info)
        if not resolved or str(site_info.get("ua") or "").strip() == resolved:
            return site_info
        copied = site_info.copy()
        copied["ua"] = resolved
        return copied

    # ------------------------------------------------------------------ CookieCloud 同步

    _COOKIECLOUD_TTL = 60
    _COOKIECLOUD_LOCK = threading.Lock()
    _COOKIE_FAILURE_HINTS = (
        "Cookie 已失效", "Cookie已失效", "Cookie失效",
        "会话令牌已失效", "无法用Cookie获取会话令牌",
        # 站点以两步验证拦截本次 Cookie（如新设备未信任），强制重拉 CookieCloud 看是否已有新 Cookie
        "两步验证", "两步认证", "二次验证",
    )

    @staticmethod
    def _normalize_cookie_text(cookie: Any) -> tuple:
        """把 Cookie 文本规范化成有序键值对，忽略顺序与空白差异。"""
        pairs = []
        for item in str(cookie or "").split(";"):
            segment = item.strip()
            if not segment:
                continue
            if "=" in segment:
                name, value = segment.split("=", 1)
                pairs.append((name.strip(), value.strip()))
            else:
                pairs.append((segment, ""))
        return tuple(sorted(pairs))

    @staticmethod
    def _cookiecloud_helper():
        """构造与 MoviePilot 同步一致的 CookieCloudHelper（按站点规则归组域名）。"""
        if CookieCloudHelper is None:
            raise RuntimeError("当前 MoviePilot 版本未提供 CookieCloudHelper")
        try:
            from app.application.site.protocol import site_domain
            return CookieCloudHelper(domain_resolver=site_domain)
        except Exception:
            return CookieCloudHelper()

    def _cookiecloud_download(self, force: bool = False) -> dict:
        """读取 CookieCloud 最新 Cookie；同一轮内复用缓存，force 强制重新下载。"""
        now = time.monotonic()
        cache = getattr(self, "_cc_cookies", None)
        fetched_at = getattr(self, "_cc_fetched_at", 0.0)
        if not force and isinstance(cache, dict) and now - fetched_at < self._COOKIECLOUD_TTL:
            return cache
        with self._COOKIECLOUD_LOCK:
            now = time.monotonic()
            cache = getattr(self, "_cc_cookies", None)
            fetched_at = getattr(self, "_cc_fetched_at", 0.0)
            if not force and isinstance(cache, dict) and now - fetched_at < self._COOKIECLOUD_TTL:
                return cache
            try:
                cookies, message = self._cookiecloud_helper().download()
            except Exception as err:
                logger.warning(f"读取 CookieCloud 失败：{err}")
                self._cc_cookies = {}
                self._cc_fetched_at = now
                return {}
            if cookies is None or not isinstance(cookies, dict):
                logger.warning(f"读取 CookieCloud 失败：{message or '返回格式异常'}")
                self._cc_cookies = {}
                self._cc_fetched_at = now
                return {}
            self._cc_cookies = cookies
            self._cc_fetched_at = now
            if message:
                logger.info(f"CookieCloud 同步提示：{message}")
            return cookies

    @classmethod
    def _cookiecloud_cookie_for(cls, site_info: CommentedMap, site_module: Any, cookies: dict) -> str:
        """从 CookieCloud 结果里找出该站点的 Cookie，优先精确域名，再按处理器域名规则兜底。"""
        if not cookies:
            return ""
        url = str(site_info.get("url") or "")
        host = cls._site_host(url)
        domain = str(site_info.get("domain") or "").strip().lower()
        if not domain or "://" in domain:
            domain = host[4:] if host.startswith("www.") else host
        candidates = []
        for item in (domain, host):
            if item and item not in candidates:
                candidates.append(item)
        if domain:
            alt = "www." + domain if not domain.startswith("www.") else domain[4:]
            if alt and alt not in candidates:
                candidates.append(alt)
        for key in candidates:
            value = str(cookies.get(key) or "").strip()
            if value:
                return value
        for key in sorted(cookies.keys(), key=lambda k: (len(str(k)), str(k))):
            value = str(cookies.get(key) or "").strip()
            if not value:
                continue
            try:
                if site_module is not None and site_module.match(f"https://{str(key).lstrip('.')}"):
                    return value
            except Exception:
                continue
        return ""

    @classmethod
    def _save_site_cookie(cls, site_info: CommentedMap, cookie: str) -> bool:
        """把新 Cookie 写回站点管理，供后续任务与其他功能复用。"""
        domain = str(site_info.get("domain") or "").strip().lower()
        if not domain or "://" in domain:
            host = cls._site_host(site_info.get("url"))
            domain = host[4:] if host.startswith("www.") else host
        if not domain:
            return False
        try:
            state, message = SiteOper().update_cookie(domain, cookie)
        except Exception as err:
            logger.warning(f"保存站点【{site_info.get('name')}】的 CookieCloud Cookie 失败：{err}")
            return False
        if state:
            logger.info(f"站点【{site_info.get('name')}】已从 CookieCloud 同步最新 Cookie 到站点管理")
            return True
        logger.warning(f"保存站点【{site_info.get('name')}】Cookie 失败：{message}")
        return False

    def _sync_cookiecloud_site(self, site_info: CommentedMap, site_module: Any,
                               force: bool = False) -> Tuple[CommentedMap, bool]:
        """为声明了 cookiecloud_sync 的专用站点拉取 CookieCloud 最新 Cookie。"""
        if not self._cookiecloud_sync or not getattr(site_module, "cookiecloud_sync", False):
            return site_info, False
        cookies = self._cookiecloud_download(force=force)
        fresh = self._cookiecloud_cookie_for(site_info, site_module, cookies)
        if not fresh:
            return site_info, False
        current = str(site_info.get("cookie") or "").strip()
        if self._normalize_cookie_text(fresh) == self._normalize_cookie_text(current):
            return site_info, False
        saved = self._save_site_cookie(site_info, fresh)
        updated = site_info.copy()
        updated["cookie"] = fresh
        logger.info(f"站点【{site_info.get('name')}】使用 CookieCloud 最新 Cookie"
                    f"{'并已写回站点管理' if saved else '（写回站点管理失败，仅本次使用）'}")
        return updated, True

    @classmethod
    def _is_cookie_failure(cls, message: Any) -> bool:
        text = str(message or "")
        return any(hint in text for hint in cls._COOKIE_FAILURE_HINTS)

    def _run_special(self, site_info: CommentedMap, site_module: Any,
                     action: str) -> Tuple[CommentedMap, Tuple[bool, str]]:
        """调用专用处理器；Cookie 失效时从 CookieCloud 换新 Cookie 重试一次。"""
        method = "signin" if action == "签到" else "login"
        prefix = "签到" if action == "签到" else "模拟登录"
        try:
            state, message = getattr(site_module(), method)(site_info)
        except Exception as err:
            logger.warning(f"站点【{site_info.get('name')}】专用{action}处理器执行异常：{err}")
            state, message = False, f"{prefix}失败：{str(err)}"
        if not state and self._is_cookie_failure(message):
            refreshed, changed = self._sync_cookiecloud_site(site_info, site_module, force=True)
            if changed:
                logger.info(f"站点【{site_info.get('name')}】{action}时 Cookie 失效，"
                            f"已从 CookieCloud 更新 Cookie，重试{action}")
                site_info = refreshed
                try:
                    state, message = getattr(site_module(), method)(site_info)
                except Exception as err:
                    logger.warning(f"站点【{site_info.get('name')}】重试{action}处理器执行异常：{err}")
                    state, message = False, f"{prefix}失败：{str(err)}"
        return site_info, (state, message)

    def signin_site(self, site_info: CommentedMap) -> SiteResult:
        """优先专用/Cookie 签到；未提供会话时才仅验证 API 登录。"""
        site_info = self._with_site_ua(site_info)
        site_module = self.__build_class(site_info.get("url"))
        site_info, _ = self._sync_cookiecloud_site(site_info, site_module)
        start_time = datetime.now()
        api_result = None
        api_only = self._api_login_preferred(site_info, site_module, "signin")
        if site_module and hasattr(site_module, "signin") and not api_only:
            site_info, (state, message) = self._run_special(site_info, site_module, "签到")
            result = self._site_result(site_info.get("name"), state, message, "签到")
        elif not api_only and str(site_info.get("cookie") or "").strip():
            result = self.__signin_base(site_info)
        else:
            api_result = self._api_login_result(site_info)
            if api_result is None:
                result = self.__signin_base(site_info)
            elif api_result.logged_in:
                result = SiteResult.login_only(api_result.site_name, "仅验证 API 登录，未执行签到")
            else:
                result = SiteResult(api_result.site_name,
                                    api_result.message.replace("模拟登录失败", "签到失败", 1),
                                    False, False)
        if not result.completed and api_result is None and (
                not getattr(site_module, "signin_is_login", False)
                or self._api_login_preferred(site_info, site_module, "login")):
            # 签到入口可能不存在或未包含用户导航，另行确认登录，只保留可识别的诊断原因。
            login_result = self._login_result(site_info, site_module)
            if login_result.success:
                result = SiteResult.login_only(result.site_name, result.fallback_reason)
                logger.info(f"{result.site_name} 回退验证：{result.message}")
            else:
                reason = merge_failure_messages(result.message, login_result.message)
                result = result._replace(message=f"签到失败，{reason}", fallback_reason="")
        seconds = (datetime.now() - start_time).seconds
        domain = StringUtils.get_url_domain(site_info.get('url'))
        if result.completed:
            SiteOper().success(domain=domain, seconds=seconds)
        else:
            SiteOper().fail(domain)
        return result

    @staticmethod
    def _site_result(site_name: str, state: bool, message: str, action: str) -> SiteResult:
        message = str(message or "").strip()
        success = state is True and bool(message)
        if not message:
            message = f"{action}失败，未返回可确认的结果"
        elif not success and "失败" not in message:
            message = f"{action}失败：{message}"
        if success and action == "签到" and "登录成功" in message:
            return SiteResult(site_name, f"{message}（未执行签到）", False, True)
        fallback_reason = ""
        if not success and action == "签到":
            # 专用处理器的失败原因已是受控文案，回退确认登录后保留为可读诊断。
            fallback_reason = re.sub(r"\s+", " ", re.sub(
                r"^签到失败\s*[，,:：]?\s*", "", message)).strip()[:120]
        return SiteResult(site_name, message, success, success, fallback_reason=fallback_reason)

    @staticmethod
    def __signin_base(site_info: CommentedMap) -> SiteResult:
        """通用签到：访问 attendance.php，必须确认可见的完成状态。"""
        if not site_info:
            return SiteResult("", "签到失败，缺少站点信息", False)
        site = site_info.get("name")
        site_url = site_info.get("url")
        site_cookie = site_info.get("cookie")
        ua = site_info.get("ua")
        render = site_info.get("render")
        proxies = settings.PROXY if site_info.get("proxy") else None
        proxy_server = settings.PROXY_SERVER if site_info.get("proxy") else None
        timeout = site_info.get("timeout") or 60
        if not site_url or not site_cookie:
            return SiteResult(site, "签到失败，未配置站点地址或Cookie", False)
        try:
            checkin_url = site_url if "attendance.php" in site_url else urljoin(site_url, "attendance.php")
            logger.info(f"开始站点签到：{site}，地址：{checkin_url}...")
            if render:
                page_source = PlaywrightHelper().get_page_source(
                    url=checkin_url, cookies=site_cookie, ua=ua, proxies=proxy_server, timeout=timeout)
            else:
                res = RequestUtils(cookies=site_cookie, ua=ua, proxies=proxies, timeout=timeout).get_res(url=checkin_url)
                if res is None:
                    return SiteResult(site, "签到失败，无法打开网站！", False, fallback_reason="签到入口无响应")
                if is_challenge_page(res.text):
                    return SiteResult(site, "签到失败，站点被Cloudflare防护，请打开站点浏览器仿真", False,
                                      fallback_reason="签到页出现验证或拦截提示")
                if res.status_code != 200:
                    return SiteResult(site, f"签到失败，状态码：{res.status_code}！", False,
                                      fallback_reason=f"签到入口返回 HTTP {res.status_code}")
                page_source = res.text
            if not page_source:
                return SiteResult(site, "签到失败，站点返回空页面", False, fallback_reason="签到页为空")
            if is_challenge_page(page_source):
                return SiteResult(site, "签到失败，无法通过Cloudflare！", False,
                                  fallback_reason="签到页出现验证或拦截提示")
            if not has_login_evidence(page_source):
                return SiteResult(site, "签到失败，未识别到登录状态", False,
                                  fallback_reason="签到页未识别到登录状态")
            if has_signin_evidence(page_source):
                return SiteResult(site, "签到成功", True, True)
            return SiteResult(site, "登录成功，签到未确认", False, True)
        except Exception as e:
            logger.warning(f"{site} 签到请求或解析异常：{e}")
            return SiteResult(site, f"签到失败：{str(e)}！", False, fallback_reason="签到请求或解析异常")

    def login_site(self, site_info: CommentedMap) -> SiteResult:
        site_info = self._with_site_ua(site_info)
        site_module = self.__build_class(site_info.get("url"))
        site_info, _ = self._sync_cookiecloud_site(site_info, site_module)
        start_time = datetime.now()
        result = self._login_result(site_info, site_module)
        seconds = (datetime.now() - start_time).seconds
        domain = StringUtils.get_url_domain(site_info.get('url'))
        if result.success:
            SiteOper().success(domain=domain, seconds=seconds)
        else:
            SiteOper().fail(domain)
        return result

    def _login_result(self, site_info: CommentedMap, site_module: Any) -> SiteResult:
        if site_module and hasattr(site_module, "login") \
                and not self._api_login_preferred(site_info, site_module, "login"):
            site_info, (state, message) = self._run_special(site_info, site_module, "登录")
        else:
            api_result = self._api_login_result(site_info)
            if api_result is not None:
                return api_result
            state, message = self.__login_base(site_info)
        return self._site_result(site_info.get("name"), state, message, "模拟登录")

    @staticmethod
    def _api_login_preferred(site_info: CommentedMap, site_module: Any, action: str) -> bool:
        session_field = getattr(site_module, "signin_session_field", None)
        return bool(session_field and str(site_info.get("apikey") or "").strip()
                    and (action == "login" or not str(site_info.get(session_field) or "").strip()))

    def _api_login_result(self, site_info: CommentedMap) -> Optional[SiteResult]:
        try:
            connection = self.chain.run_module(
                "test_site", site={**site_info, "domain": site_info.get("url") or site_info.get("domain")},
                raise_exception=True,
            )
            if connection is None:
                return SiteResult(site_info.get("name"), "模拟登录失败，站点模块未返回连接检测结果", False)
            if not connection.supported:
                return None
            return self._site_result(
                site_info.get("name"), connection.success,
                "模拟登录成功" if connection.success is True else connection.message, "模拟登录",
            )
        except Exception as error:
            message = str(error)
            for key in ("apikey", "token", "cookie"):
                credential = str(site_info.get(key) or "").strip()
                if credential:
                    message = message.replace(credential, "[已隐藏]")
            return SiteResult(site_info.get("name"), f"模拟登录失败，{message or '站点 API 检测异常'}", False)

    @staticmethod
    def __login_base(site_info: CommentedMap) -> Tuple[bool, str]:
        if not site_info:
            return False, "模拟登录失败，缺少站点信息"
        site = site_info.get("name")
        site_url = site_info.get("url")
        site_cookie = site_info.get("cookie")
        ua = site_info.get("ua")
        render = site_info.get("render")
        proxies = settings.PROXY if site_info.get("proxy") else None
        proxy_server = settings.PROXY_SERVER if site_info.get("proxy") else None
        timeout = site_info.get("timeout") or 60
        if not site_url or not site_cookie:
            return False, "模拟登录失败，未配置站点地址或Cookie"
        try:
            if "attendance.php" in site_url:
                site_url = urljoin(site_url, "./")
            if render:
                page_source = PlaywrightHelper().get_page_source(
                    url=site_url, cookies=site_cookie, ua=ua, proxies=proxy_server, timeout=timeout)
            else:
                res = RequestUtils(cookies=site_cookie, ua=ua, proxies=proxies, timeout=timeout).get_res(url=site_url)
                if res is None:
                    return False, "模拟登录失败，无法打开网站！"
                if is_challenge_page(res.text):
                    return False, "模拟登录失败，站点被Cloudflare防护，请打开站点浏览器仿真"
                if res.status_code != 200:
                    return False, f"模拟登录失败，状态码：{res.status_code}！"
                page_source = res.text
            if not page_source:
                return False, "模拟登录失败，站点返回空页面"
            if is_challenge_page(page_source):
                return False, "模拟登录失败，无法通过Cloudflare！"
            if not has_login_evidence(page_source):
                if has_login_form(page_source):
                    return False, "模拟登录失败，Cookie已失效"
                return False, "模拟登录失败，未识别到登录状态"
            return True, "模拟登录成功"
        except Exception as e:
            logger.warn("%s 模拟登录失败：%s" % (site, str(e)))
            traceback.print_exc()
            return False, f"模拟登录失败：{str(e)}！"

    # ------------------------------------------------------------------ 详情页（移植自上游 autosignin）

    def _resolve_site_ids(self, selected: list) -> list:
        """为详情页展开全选标记，包含内置站点和已启用的自定义站点。"""
        if self._ALL_SITES in selected:
            return [site.id for site in SiteOper().list_order_by_pri()] + [
                site.get("id") for site in self.__custom_sites()
            ]
        return selected

    def __custom_sites(self) -> List[Any]:
        """读取自定义站点（本插件沿用 get_configured_sites）。"""
        try:
            return self.get_configured_sites() or []
        except Exception:
            return []

    def get_page(self) -> List[dict]:
        """
        拼装插件详情页面，需要返回页面配置，同时附带数据
        """
        # 历史读取与执行时的过期清理使用同一窗口。
        today = datetime.now().date()
        date_list = [today - timedelta(days=i) for i in range(self._HISTORY_DAYS)]

        # 获取所有数据，包括签到和登录历史
        all_data = {
            "signin": [],  # 签到数据
            "login": []  # 登录数据
        }
        sites_info = self._build_sites_info()

        # 获取常规日期格式数据
        for day in date_list:
            day_str = f"{day.month}月{day.day}日"
            day_formatted = day.strftime('%Y-%m-%d')

            # 获取"月日"格式数据
            day_data = self.get_data(day_str)
            if day_data:
                # 添加日期信息到每条记录
                if isinstance(day_data, list):
                    for record in day_data:
                        if isinstance(record, dict):
                            record["date"] = day_str
                            record["day_obj"] = day
                            if record.get("status") == _LEGACY_REUSED_LOGIN:
                                record["status"] = _REUSED_LOGIN
                            if record.get("site_id") is not None:
                                record["site"] = self._get_site_display_name(record["site_id"], sites_info) or record.get("site")
                            if not record.get("type") and "登录" not in record.get("status", ""):
                                if self._status_meta(record.get("status"))["level"] == "success":
                                    record["status"] += "（历史结果未确认）"
                            # 区分签到和登录数据
                            if record.get("type") == "登录" or (
                                    not record.get("type") and "登录" in record.get("status", "")):
                                all_data["login"].append(record)
                            else:
                                all_data["signin"].append(record)
                                if record.get("logged_in"):
                                    all_data["login"].append({**record, "status": "登录成功", "type": "登录", "success": True})

            # 获取"签到-yyyy-mm-dd"和"登录-yyyy-mm-dd"格式数据
            signin_history = self.get_data(key="签到-" + day_formatted)
            if signin_history and isinstance(signin_history, dict):
                # do 记录的是执行过的站点；results 才保存实际结果。
                done_sites = signin_history.get("do", [])
                retry_sites = signin_history.get("retry", [])

                # 优先显示真实结果，不把执行记录视为签到凭据。
                for site_id in done_sites:
                    site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
                    if not site_name:
                        continue

                    result = (signin_history.get("results") or {}).get(str(site_id))
                    if result:
                        status_text = result.get("message") or "签到结果未确认"
                        if not result.get("success") and not result.get("logged_in") and self._status_meta(status_text)["level"] == "success":
                            status_text = f"签到失败：{status_text}"
                        if result.get("success") and "登录成功" in status_text:
                            status_text += "（未执行签到）"
                        if result.get("logged_in"):
                            all_data["login"].append({
                                "site": site_name,
                                "status": "登录成功",
                                "date": day_str,
                                "day_obj": day,
                                "site_id": site_id,
                            })
                    elif any(record.get("site") == site_name and record.get("date") == day_str
                             for record in all_data["signin"]):
                        # 旧 do 只代表执行过，不能覆盖原始明细中的失败结果。
                        continue
                    elif site_id in retry_sites:
                        status_text = "需要重试"
                    else:
                        status_text = "签到结果未确认"
                    all_data["signin"].append({
                        "site": site_name,
                        "status": status_text,
                        "date": day_str,
                        "day_obj": day,
                        "site_id": site_id
                    })

            # 获取登录历史数据
            login_history = self.get_data(key="登录-" + day_formatted)
            if login_history and isinstance(login_history, dict):
                # 获取完成登录的站点ID列表
                done_sites = login_history.get("do", [])
                retry_sites = login_history.get("retry", [])

                # 为所有已完成登录的站点创建记录
                for site_id in done_sites:
                    site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
                    if not site_name:
                        continue

                    result = (login_history.get("results") or {}).get(str(site_id))
                    if result:
                        status_text = result.get("message") or "登录结果未确认"
                        if status_text == _LEGACY_REUSED_LOGIN:
                            status_text = _REUSED_LOGIN
                    elif any(record.get("site") == site_name and record.get("date") == day_str
                             for record in all_data["login"]):
                        continue
                    elif site_id in retry_sites:
                        status_text = "登录需要重试"
                    else:
                        status_text = "登录结果未确认"
                    all_data["login"].append({
                        "site": site_name,
                        "status": status_text,
                        "date": day_str,
                        "day_obj": day,
                        "site_id": site_id
                    })

        # 如果没有数据且没有配置站点，显示提示信息
        if not all_data["signin"] and not all_data["login"] and not self._sign_sites and not self._login_sites:
            return [{
                'component': 'VAlert',
                'props': {
                    'type': 'info',
                    'text': '暂无签到数据',
                    'variant': 'tonal',
                    'class': 'mt-4',
                    'prepend-icon': 'mdi-information'
                }
            }]

        # 按站点分组并去重数据
        signin_site_data = {}
        login_site_data = {}

        # 处理签到数据 - 每个站点每天只保留一条最新记录
        site_day_records = {}  # 用于去重: {site}_{date} -> record
        for data in all_data["signin"]:
            site_name = data.get("site", "未知站点")
            date_str = data.get("date", "")
            site_day_key = f"{site_name}_{date_str}"

            # 存储或更新记录（如有多条取最新）
            site_day_records[site_day_key] = data

        # 整理去重后的数据
        for key, record in site_day_records.items():
            site_name = record.get("site", "未知站点")
            if site_name not in signin_site_data:
                signin_site_data[site_name] = []
            signin_site_data[site_name].append(record)

        # 处理登录数据 - 同样去重
        site_day_records = {}  # 重置去重字典
        for data in all_data["login"]:
            site_name = data.get("site", "未知站点")
            date_str = data.get("date", "")
            site_day_key = f"{site_name}_{date_str}"

            # 存储或更新记录
            site_day_records[site_day_key] = data

        # 整理去重后的数据
        for key, record in site_day_records.items():
            site_name = record.get("site", "未知站点")
            if site_name not in login_site_data:
                login_site_data[site_name] = []
            login_site_data[site_name].append(record)

        # 补齐已配置但暂无历史记录的站点，详情页能直接看出未记录项。
        for site_id in self._resolve_site_ids(self._sign_sites):
            site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
            if not site_name:
                continue
            signin_site_data.setdefault(site_name, [])
        for site_id in self._resolve_site_ids(self._login_sites):
            site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
            if not site_name:
                continue
            login_site_data.setdefault(site_name, [])

        display_dates = date_list[:7]
        today_label = self._date_label(day=date_list[0])
        signin_stats = self._calculate_day_stats(site_data=signin_site_data, date_label=today_label)
        login_stats = self._calculate_day_stats(site_data=login_site_data, date_label=today_label)

        # 添加紧凑状态矩阵样式
        return [
            {
                'component': 'style',
                'text': """
                .autosignin-page {
                    display: flex;
                    flex-direction: column;
                    gap: 12px;
                }
                .autosignin-summary {
                    display: grid;
                    grid-template-columns: repeat(4, minmax(0, 1fr));
                    gap: 8px;
                }
                .autosignin-stat {
                    min-width: 0;
                    padding: 10px 12px;
                }
                .autosignin-stat__head {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                    min-width: 0;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                    font-size: .75rem;
                    font-weight: 600;
                    line-height: 1.25;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                .autosignin-stat__head .v-icon {
                    color: rgb(var(--app-card-accent-rgb));
                }
                .autosignin-stat__value {
                    margin-top: 8px;
                    font-size: 1.25rem;
                    font-weight: 700;
                    line-height: 1;
                    letter-spacing: 0;
                }
                .autosignin-stat__meta {
                    margin-top: 4px;
                    color: rgba(var(--v-theme-on-surface), .56);
                    font-size: .72rem;
                    line-height: 1.25;
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .autosignin-section {
                    min-width: 0;
                }
                .autosignin-section-head {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    min-height: 30px;
                    margin-bottom: 6px;
                }
                .autosignin-section-title {
                    font-size: .95rem;
                    font-weight: 700;
                    letter-spacing: 0;
                }
                .autosignin-table-wrap {
                    overflow-x: auto;
                    border: 1px solid rgba(var(--v-theme-on-surface), .08);
                    border-radius: 8px;
                }
                .autosignin-table {
                    min-width: 620px;
                }
                .autosignin-table table {
                    table-layout: fixed;
                }
                .autosignin-table th:first-child {
                    width: 160px;
                }
                html[data-theme="transparent"] .autosignin-table-wrap,
                .v-theme--transparent .autosignin-table-wrap {
                    backdrop-filter: blur(var(--transparent-blur, 10px));
                    background-color: rgba(var(--v-theme-surface), 0) !important;
                }
                html[data-theme="transparent"] .autosignin-table,
                html[data-theme="transparent"] .autosignin-table .v-table__wrapper,
                html[data-theme="transparent"] .autosignin-table table,
                html[data-theme="transparent"] .autosignin-table tbody tr,
                .v-theme--transparent .autosignin-table,
                .v-theme--transparent .autosignin-table .v-table__wrapper,
                .v-theme--transparent .autosignin-table table,
                .v-theme--transparent .autosignin-table tbody tr {
                    background-color: transparent !important;
                }
                .autosignin-table th {
                    height: 34px !important;
                    padding: 0 8px !important;
                    color: rgba(var(--v-theme-on-surface), .62);
                    font-size: .75rem;
                    font-weight: 600 !important;
                    white-space: nowrap;
                }
                .autosignin-table td {
                    height: 38px !important;
                    padding: 0 8px !important;
                    vertical-align: middle;
                }
                .autosignin-table tbody tr:last-child td {
                    border-bottom: 0 !important;
                }
                .autosignin-site-name {
                    max-width: 160px;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                    font-weight: 600;
                    line-height: 1.2;
                }
                .autosignin-site-meta {
                    margin-top: 2px;
                    color: rgba(var(--v-theme-on-surface), .52);
                    font-size: .68rem;
                    line-height: 1.1;
                }
                .autosignin-status-cell {
                    width: 180px;
                    min-width: 92px;
                    text-align: start;
                }
                .autosignin-dot-cell {
                    width: 40px;
                    text-align: center;
                }
                .autosignin-dot {
                    width: 22px;
                    height: 22px;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    border-radius: 999px;
                    border: 1px solid transparent;
                    font-weight: 700;
                }
                .autosignin-dot .v-icon {
                    opacity: 1;
                }
                .autosignin-dot--success {
                    color: rgb(var(--v-theme-success));
                    background: rgba(var(--v-theme-success), .24);
                    border-color: rgba(var(--v-theme-success), .38);
                }
                .autosignin-dot--warning {
                    color: rgb(var(--v-theme-warning));
                    background: rgba(var(--v-theme-warning), .30);
                    border-color: rgba(var(--v-theme-warning), .48);
                }
                .autosignin-dot--error {
                    color: rgb(var(--v-theme-error));
                    background: rgba(var(--v-theme-error), .26);
                    border-color: rgba(var(--v-theme-error), .42);
                }
                .autosignin-dot--none {
                    color: rgba(var(--v-theme-on-surface), .68);
                    background: rgba(var(--v-theme-on-surface), .14);
                    border-color: rgba(var(--v-theme-on-surface), .22);
                }
                .autosignin-dot--actionable {
                    cursor: pointer;
                    user-select: none;
                    transition: transform .15s ease, filter .15s ease, box-shadow .15s ease;
                }
                .autosignin-dot--actionable:hover {
                    transform: scale(1.14);
                    filter: brightness(1.08);
                    box-shadow: 0 0 0 2px rgba(var(--v-theme-on-surface), .12);
                }
                .autosignin-dot--actionable:active {
                    transform: scale(.94);
                }
                .autosignin-dot--actionable:focus-visible {
                    outline: 2px solid rgb(var(--v-theme-primary));
                    outline-offset: 2px;
                }
                @media (max-width: 720px) {
                    .autosignin-page {
                        gap: 10px;
                    }
                    .autosignin-summary {
                        grid-template-columns: repeat(2, minmax(0, 1fr));
                    }
                    .autosignin-stat {
                        padding: 8px 10px;
                    }
                    .autosignin-stat__value {
                        font-size: 1.08rem;
                    }
                    .autosignin-table {
                        min-width: 560px;
                    }
                    .autosignin-table th,
                    .autosignin-table td {
                        padding-left: 6px !important;
                        padding-right: 6px !important;
                    }
                    .autosignin-site-name {
                        max-width: 126px;
                    }
                    .autosignin-table th:first-child {
                        width: 126px;
                    }
                    .autosignin-status-cell {
                        width: 160px;
                    }
                    .autosignin-dot-cell {
                        width: 34px;
                    }
                }
                """
            },
            {
                'component': 'div',
                'props': {
                    'class': 'autosignin-page'
                },
                'content': [
                    self._build_summary(signin_stats=signin_stats, login_stats=login_stats, days=len(date_list)),
                    self._build_status_section(
                        title="签到状态",
                        icon="mdi-calendar-check",
                        site_data=signin_site_data,
                        display_dates=display_dates,
                        empty_text="暂无签到数据",
                        action="签到"
                    ),
                    self._build_status_section(
                        title="登录状态",
                        icon="mdi-login-variant",
                        site_data=login_site_data,
                        display_dates=display_dates,
                        empty_text="暂无登录数据",
                        action="登录"
                    )
                ]
            }
        ]

    @staticmethod
    def _add_site_info(sites_info: dict, site_id: Any, site_name: Any) -> None:
        """
        记录站点ID到名称的映射，兼容历史记录中ID类型不一致的情况。
        """
        if site_id is None or not site_name:
            return
        sites_info[site_id] = site_name
        sites_info[str(site_id)] = site_name

    def _build_sites_info(self) -> dict:
        """
        汇总系统站点、索引器站点和自定义站点名称，供详情页历史记录反查。
        """
        sites_info = {}
        for site in SitesHelper().get_indexers():
            if not site.get("public"):
                self._add_site_info(
                    sites_info=sites_info,
                    site_id=site.get("id"),
                    site_name=site.get("name")
                )
        for site in SiteOper().list_order_by_pri():
            self._add_site_info(
                sites_info=sites_info,
                site_id=getattr(site, "id", None),
                site_name=getattr(site, "name", None)
            )
        for site in self.__custom_sites():
            self._add_site_info(
                sites_info=sites_info,
                site_id=site.get("id"),
                site_name=site.get("name")
            )
        return sites_info

    @staticmethod
    def _get_site_display_name(site_id, sites_info: dict) -> Optional[str]:
        """
        根据站点ID获取详情页中展示的站点名称，查不到时返回空值便于跳过。
        """
        site_id_str = str(site_id)
        name = sites_info.get(site_id_str) or sites_info.get(site_id)
        same_name_ids = {str(key) for key, value in sites_info.items() if value == name}
        return f"{name}（{site_id_str}）" if name and len(same_name_ids) > 1 else name

    @staticmethod
    def _status_meta(status_text: str) -> dict:
        """
        将签到或登录状态文本转换为页面展示需要的颜色、图标和排序权重。
        """
        status_text = str(status_text or "").strip()
        if "Cookie已失效" in status_text or "失效" in status_text:
            return {
                "level": "error",
                "color": "error",
                "icon": "mdi-cookie-off",
                "label": status_text or "Cookie失效",
                "sort": 0
            }
        if any(word in status_text for word in ("失败", "错误", "未成功", "未签到", "未簽到")):
            return {
                "level": "error",
                "color": "error",
                "icon": "mdi-alert-circle",
                "label": status_text or "失败",
                "sort": 0
            }
        if any(word in status_text for word in ("重试", "未确认", "未执行签到", "仿真签到成功")):
            return {
                "level": "warning",
                "color": "warning",
                "icon": "mdi-refresh",
                "label": status_text or "需要重试",
                "sort": 1
            }
        if "成功" in status_text or "已签到" in status_text:
            return {
                "level": "success",
                "color": "success",
                "icon": "mdi-check-circle",
                "label": status_text or "成功",
                "sort": 3
            }
        if status_text:
            return {
                "level": "none",
                "color": "grey",
                "icon": "mdi-help-circle-outline",
                "label": status_text,
                "sort": 2
            }
        return {
            "level": "none",
            "color": "grey",
            "icon": "mdi-minus-circle-outline",
            "label": "未记录",
            "sort": 2
        }

    @staticmethod
    def _latest_record(records: list, date_label: str = None) -> dict:
        """
        获取指定日期或整个记录列表中的最新一条记录。
        """
        filtered_records = records
        if date_label:
            filtered_records = [record for record in records if record.get("date") == date_label]
        if not filtered_records:
            return {}
        try:
            return sorted(
                filtered_records,
                key=lambda item: item.get("day_obj", datetime.min.date()),
                reverse=True
            )[0]
        except Exception as e:
            logger.debug(f"获取最新记录失败: {str(e)}")
            return filtered_records[0]

    @staticmethod
    def _date_label(day) -> str:
        """
        将日期对象格式化为历史记录使用的月日标签。
        """
        return f"{day.month}月{day.day}日"

    @classmethod
    def _calculate_day_stats(cls, site_data: dict, date_label: str) -> dict:
        """
        统计指定日期下各站点的成功、异常和未记录数量。
        """
        stats = {
            "total": len(site_data),
            "recorded": 0,
            "success": 0,
            "warning": 0,
            "error": 0,
            "none": 0
        }
        for records in site_data.values():
            record = cls._latest_record(records=records, date_label=date_label)
            if not record:
                stats["none"] += 1
                continue
            stats["recorded"] += 1
            level = cls._status_meta(record.get("status", "")).get("level")
            if level in stats:
                stats[level] += 1
        return stats

    @staticmethod
    def _build_stat_item(label: str, value: str, meta: str, color: str, icon: str) -> dict:
        """
        构建顶部紧凑统计块。
        """
        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-stat app-card-shell app-card-colorful',
                'style': f'--app-card-accent-rgb: var(--v-theme-{color});'
            },
            'content': [
                {
                    'component': 'div',
                    'props': {
                        'class': 'autosignin-stat__head'
                    },
                    'content': [
                        {
                            'component': 'VIcon',
                            'props': {
                                'size': 'x-small',
                                'color': color
                            },
                            'text': icon
                        },
                        {
                            'component': 'span',
                            'text': label
                        }
                    ]
                },
                {
                    'component': 'div',
                    'props': {
                        'class': f'autosignin-stat__value text-{color}'
                    },
                    'text': value
                },
                {
                    'component': 'div',
                    'props': {
                        'class': 'autosignin-stat__meta'
                    },
                    'text': meta
                }
            ]
        }

    @classmethod
    def _build_summary(cls, signin_stats: dict, login_stats: dict, days: int) -> dict:
        """
        构建详情页顶部的签到和登录概要。
        """
        signin_total = signin_stats.get("total") or 0
        login_total = login_stats.get("total") or 0
        signin_problem_count = (signin_stats.get("error") or 0) + (signin_stats.get("warning") or 0)
        signin_missing_count = signin_stats.get("none") or 0
        signin_color = "info"
        if signin_total:
            signin_color = "success" if not signin_problem_count and not signin_missing_count else "warning"
        if signin_total and signin_stats.get("error"):
            signin_color = "error"

        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-summary'
            },
            'content': [
                cls._build_stat_item(
                    label="今日签到",
                    value=f"{signin_stats.get('success') or 0}/{signin_total}",
                    meta=f"失败 {signin_stats.get('error') or 0} · 未确认 {signin_stats.get('warning') or 0} · 未记录 {signin_missing_count}",
                    color=signin_color,
                    icon="mdi-calendar-check"
                ),
                cls._build_stat_item(
                    label="签到未完成",
                    value=str(signin_problem_count),
                    meta=f"失败 {signin_stats.get('error') or 0} · 未确认 {signin_stats.get('warning') or 0}",
                    color="error" if signin_stats.get("error") else "warning",
                    icon="mdi-alert-circle-outline"
                ),
                cls._build_stat_item(
                    label="今日登录",
                    value=f"{login_stats.get('success') or 0}/{login_total}",
                    meta=f"异常 {(login_stats.get('error') or 0) + (login_stats.get('warning') or 0)} · 未记录 {login_stats.get('none') or 0}",
                    color="success" if login_total and not login_stats.get("error") and not login_stats.get("warning") else "info",
                    icon="mdi-login-variant"
                ),
                cls._build_stat_item(
                    label="历史范围",
                    value=f"{days}天",
                    meta="矩阵显示最近7天",
                    color="info",
                    icon="mdi-history"
                )
            ]
        }

    @classmethod
    def _build_status_section(cls, title: str, icon: str, site_data: dict, display_dates: list,
                              empty_text: str, action: str = "签到") -> dict:
        """
        构建签到或登录状态区块，使用按站点排列的紧凑矩阵展示最近状态。
        """
        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-section'
            },
            'content': [
                {
                    'component': 'div',
                    'props': {
                        'class': 'autosignin-section-head'
                    },
                    'content': [
                        {
                            'component': 'VIcon',
                            'props': {
                                'size': 'small',
                                'color': 'primary'
                            },
                            'text': icon
                        },
                        {
                            'component': 'span',
                            'props': {
                                'class': 'autosignin-section-title'
                            },
                            'text': title
                        },
                        {
                            'component': 'VSpacer'
                        },
                        {
                            'component': 'VChip',
                            'props': {
                                'size': 'x-small',
                                'variant': 'tonal',
                                'color': 'primary'
                            },
                            'text': f"{len(site_data)} 个站点"
                        }
                    ]
                },
                cls._build_status_table(
                    site_data=site_data,
                    display_dates=display_dates,
                    empty_text=empty_text,
                    action=action
                )
            ]
        }

    @classmethod
    def _build_status_table(cls, site_data: dict, display_dates: list, empty_text: str,
                            action: str = "签到") -> dict:
        """
        构建按站点和日期交叉展示的状态表格。
        """
        if not site_data:
            return {
                'component': 'VAlert',
                'props': {
                    'type': 'info',
                    'text': empty_text,
                    'variant': 'tonal',
                    'density': 'compact',
                    'prepend-icon': 'mdi-information'
                }
            }

        table_headers = [
            {
                'component': 'th',
                'props': {
                    'class': 'text-start'
                },
                'text': '站点'
            },
            {
                'component': 'th',
                'props': {
                    'class': 'text-start autosignin-status-cell'
                },
                'text': '今日'
            }
        ]
        for day in display_dates:
            table_headers.append({
                'component': 'th',
                'props': {
                    'class': 'text-center'
                },
                'text': f"{day.month}/{day.day}"
            })

        sorted_sites = sorted(
            site_data.items(),
            key=lambda item: cls._site_sort_key(site_name=item[0], records=item[1], display_dates=display_dates)
        )
        today_label = cls._date_label(day=display_dates[0]) if display_dates else ""
        table_rows = []
        for site_name, records in sorted_sites:
            table_rows.append(cls._build_status_row(
                site_name=site_name, records=records, display_dates=display_dates,
                action=action, today_label=today_label))

        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-table-wrap'
            },
            'content': [
                {
                    'component': 'VTable',
                    'props': {
                        'hover': True,
                        'density': 'compact',
                        'class': 'autosignin-table'
                    },
                    'content': [
                        {
                            'component': 'thead',
                            'content': [
                                {
                                    'component': 'tr',
                                    'content': table_headers
                                }
                            ]
                        },
                        {
                            'component': 'tbody',
                            'content': table_rows
                        }
                    ]
                }
            ]
        }

    @classmethod
    def _site_sort_key(cls, site_name: str, records: list, display_dates: list) -> tuple:
        """
        生成站点行排序键，让今日异常和未记录站点优先展示。
        """
        today_label = cls._date_label(day=display_dates[0]) if display_dates else ""
        today_record = cls._latest_record(records=records, date_label=today_label)
        latest_record = cls._latest_record(records=records)
        status_meta = cls._status_meta(today_record.get("status", "") if today_record else "")
        latest_day = latest_record.get("day_obj", datetime.min.date()) if latest_record else datetime.min.date()
        return status_meta.get("sort", 2), -latest_day.toordinal(), site_name

    @classmethod
    def _build_status_row(cls, site_name: str, records: list, display_dates: list,
                          action: str = "签到", today_label: str = None) -> dict:
        """
        构建单个站点在状态矩阵中的一行。
        """
        if today_label is None:
            today_label = cls._date_label(day=display_dates[0]) if display_dates else ""
        today_record = cls._latest_record(records=records, date_label=today_label)
        today_status = today_record.get("status", "") if today_record else ""
        today_meta = cls._status_meta(today_status)
        row_cells = [
            {
                'component': 'td',
                'content': [
                    {
                        'component': 'div',
                        'props': {
                            'class': 'autosignin-site-name',
                            'title': site_name
                        },
                        'text': site_name
                    },
                    {
                        'component': 'div',
                        'props': {
                            'class': 'autosignin-site-meta'
                        },
                        'text': f"{len(records)} 条记录" if records else "暂无记录"
                    }
                ]
            },
            {
                'component': 'td',
                'props': {
                    'class': 'autosignin-status-cell'
                },
                'content': [
                    {
                        'component': 'VChip',
                        'props': {
                            'size': 'x-small',
                            'variant': 'tonal',
                            'color': today_meta.get("color"),
                            'prepend-icon': today_meta.get("icon")
                        },
                        'text': today_meta.get("label")
                    }
                ]
            }
        ]
        for day in display_dates:
            date_label = cls._date_label(day=day)
            record = cls._latest_record(records=records, date_label=date_label)
            row_cells.append({
                'component': 'td',
                'props': {
                    'class': 'autosignin-dot-cell'
                },
                'content': [
                    cls._build_status_dot(
                        record=record,
                        date_label=date_label,
                        action=action,
                        is_today=date_label == today_label,
                        site_name=site_name
                    )
                ]
            })
        return {
            'component': 'tr',
            'content': row_cells
        }

    @classmethod
    def _build_status_dot(cls, record: dict, date_label: str, action: str = "签到",
                          is_today: bool = False, site_name: str = "") -> dict:
        """
        构建矩阵中单日状态的图标点；今日未成功的图标可点击立即重试该站点。
        """
        status_text = record.get("status", "") if record else ""
        status_meta = cls._status_meta(status_text)
        level = status_meta.get("level")
        actionable = bool(
            is_today and record and record.get("site_id") is not None
            and level in ("warning", "error")
        )
        prefix = f"{site_name} " if site_name else ""
        title = f"{prefix}{date_label} {status_meta.get('label')}"
        props = {
            'class': f"autosignin-dot autosignin-dot--{level}"
                     + (" autosignin-dot--actionable" if actionable else ""),
            'title': f"{title}（点击重试{action}）" if actionable else title
        }
        if actionable:
            props['role'] = 'button'
            props['tabindex'] = 0
            props['aria-label'] = f"重试{action}：{title}"
        dot = {
            'component': 'span',
            'props': props,
            'content': [
                {
                    'component': 'VIcon',
                    'props': {
                        'size': 'x-small'
                    },
                    'text': status_meta.get("icon")
                }
            ]
        }
        if actionable:
            dot['events'] = {
                'click': {
                    'api': 'plugin/SiteSignIn/retry_site',
                    'method': 'get',
                    'params': {
                        'site_id': record.get("site_id"),
                        'action': action,
                        'apikey': settings.API_TOKEN,
                    }
                }
            }
        return dot
