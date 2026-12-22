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


class SiteSignIn(_PluginBase):
    """精简版站点签到：只签到勾选站点，Sunny 与高清杜比走专用处理器。"""

    plugin_name = "站点签到优化"
    plugin_desc = "Sunny / 高清杜比签到优化，解决签到失败与未确认。"
    plugin_icon = "signin.png"
    plugin_version = "1.0.0"
    plugin_author = "Shawson"
    author_url = "https://github.com/ShawsFOR/MoviePilot"
    plugin_config_prefix = "sitesignin_"
    plugin_order = 0
    auth_level = 2

    _ALL_SITES = "all"
    _HISTORY_DAYS = 14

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

    # ------------------------------------------------------------------ 生命周期

    def init_plugin(self, config: dict = None):
        """加载配置并注册需要立即执行的任务。"""
        self.stop_service()
        self._rich_notify = (config or {}).get("rich_notify", True)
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

            # 过滤掉已删除的站点
            all_sites = [site.id for site in SiteOper().list_order_by_pri()] + \
                        [site.get("id") for site in self.__custom_sites()]
            self._sign_sites = ([self._ALL_SITES] if self._ALL_SITES in self._sign_sites else
                                [site_id for site_id in all_sites if site_id in self._sign_sites])
            self._login_sites = ([self._ALL_SITES] if self._ALL_SITES in self._login_sites else
                                 [site_id for site_id in all_sites if site_id in self._login_sites])
            self.__update_config()

        if self._enabled or self._onlyonce:
            self._site_schema = ModuleHelper.load(
                "app.plugins.sitesignin.sites",
                filter_func=lambda _, obj: hasattr(obj, "match"),
            )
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
        })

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
                                            '签到未确认但已确认登录的站点记为「仅登录」，不计入签到成功。'}}]}],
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

    def sign_in(self, event: Event = None):
        """自动签到 + 模拟登录入口。"""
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
            signin_results = self.__do(today=today, type_str="签到", do_sites=self._sign_sites, event=event) or {}
        # 登录站点：勾选则按勾选；未勾选则使用站点管理里的全部站点。
        login_sites = self._login_sites or [self._ALL_SITES]
        self.__do(today=today, type_str="登录", do_sites=login_sites, event=event,
                  signin_results=signin_results)

    def _clean_history(self, today: datetime):
        """清除 14 天窗口外的签到/登录历史。"""
        first_day = today.date() - timedelta(days=self._HISTORY_DAYS - 1)
        for data in self.get_data() or []:
            key = data.key
            if re.fullmatch(r"(?:签到|登录)-\d{4}-\d{2}-\d{2}", key):
                try:
                    day = datetime.strptime(key.split("-", 1)[1], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day < first_day:
                    self.del_data(key=key)

    def __do(self, today: datetime, type_str: str, do_sites: list, event: Event = None,
             signin_results: dict = None) -> dict:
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

        if not today_history or self._clean:
            logger.info(f"今日 {today_str} 未{type_str}，开始{type_str}已选站点")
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
                logger.info(f"今日 {today_str} 已{type_str}，无重新{type_str}站点，本次任务结束")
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
                status.append(SiteResult(site.get("name"),
                                         "登录成功（签到任务已确认）" if logged_in else result["message"],
                                         logged_in, logged_in))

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
            if site_id not in reused_ids and not s.logged_in and 'Cookie已失效' in s.message \
                    and site_id in builtin_site_ids:
                logger.info(f"触发站点 {site_name} 自动登录更新Cookie和Ua")
                self.eventmanager.send_event(EventType.PluginAction,
                                             {"site_id": site_id, "action": "site_refresh"})
            if not s.completed:
                retry_sites.append(site_id)
            if self._retry_keyword and site_id:
                match = re.search(self._retry_keyword, s[1])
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
                counts = (f"确认签到成功: {sum(s.success for s in notify_status)} \n"
                          f"仅确认登录: {sum(s.logged_in and not s.success for s in notify_status)} \n")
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
        self.__update_config()
        return {str(site_id): results[str(site_id)] for site_id in selected_site_ids if str(site_id) in results}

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

    def signin_site(self, site_info: CommentedMap) -> SiteResult:
        """优先专用/Cookie 签到；未提供会话时才仅验证 API 登录。"""
        site_info = self._with_site_ua(site_info)
        site_module = self.__build_class(site_info.get("url"))
        start_time = datetime.now()
        api_result = None
        api_only = self._api_login_preferred(site_info, site_module, "signin")
        if site_module and hasattr(site_module, "signin") and not api_only:
            try:
                state, message = site_module().signin(site_info)
            except Exception as e:
                traceback.print_exc()
                state, message = False, f"签到失败：{str(e)}"
            result = self._site_result(site_info.get("name"), state, message, "签到")
        elif not api_only and str(site_info.get("cookie") or "").strip():
            result = self.__signin_base(site_info)
        else:
            api_result = self._api_login_result(site_info)
            if api_result is None:
                result = self.__signin_base(site_info)
            else:
                result = SiteResult(
                    api_result.site_name,
                    "登录成功，签到未确认" if api_result.logged_in else
                    api_result.message.replace("模拟登录失败", "签到失败", 1),
                    False, api_result.logged_in,
                )
        if not result.completed and api_result is None and (
                not getattr(site_module, "signin_is_login", False)
                or self._api_login_preferred(site_info, site_module, "login")):
            login_result = self._login_result(site_info, site_module)
            if login_result.success:
                logger.info(f"{result.site_name} 已确认登录，原签到结果：{result.message}")
                result = SiteResult(result.site_name, "登录成功，签到未确认", False, True)
            else:
                reason = merge_failure_messages(result.message, login_result.message)
                result = result._replace(message=f"签到失败，{reason}")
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
        return SiteResult(site_name, message, success, success)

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
                    return SiteResult(site, "签到失败，无法打开网站！", False)
                if is_challenge_page(res.text):
                    return SiteResult(site, "签到失败，站点被Cloudflare防护，请打开站点浏览器仿真", False)
                if res.status_code != 200:
                    return SiteResult(site, f"签到失败，状态码：{res.status_code}！", False)
                page_source = res.text
            if not page_source:
                return SiteResult(site, "签到失败，站点返回空页面", False)
            if is_challenge_page(page_source):
                return SiteResult(site, "签到失败，无法通过Cloudflare！", False)
            if not has_login_evidence(page_source):
                return SiteResult(site, "签到失败，未识别到登录状态", False)
            if has_signin_evidence(page_source):
                return SiteResult(site, "签到成功", True, True)
            return SiteResult(site, "登录成功，签到未确认", False, True)
        except Exception as e:
            logger.warn("%s 签到失败：%s" % (site, str(e)))
            traceback.print_exc()
            return SiteResult(site, f"签到失败：{str(e)}！", False)

    def login_site(self, site_info: CommentedMap) -> SiteResult:
        site_info = self._with_site_ua(site_info)
        site_module = self.__build_class(site_info.get("url"))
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
            try:
                state, message = site_module().login(site_info)
            except Exception as e:
                traceback.print_exc()
                state, message = False, f"模拟登录失败：{str(e)}"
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

    # ------------------------------------------------------------------ 详情页

    def get_page(self) -> List[dict]:
        """简洁的历史状态表：按站点列出最近 7 天的签到与登录结果。"""
        try:
            days = 7
            today = datetime.today().date()
            labels = [(today - timedelta(days=offset)) for offset in range(days - 1, -1, -1)]
            # 历史明细的 key 与 __do 写入保持一致（M月D日，无前导零）。
            day_keys = [f"{d.month}月{d.day}日" for d in labels]

            # 按日期 key 逐日取明细（与 __do 写入方式一致）
            site_names = {}
            sign_map = {}
            login_map = {}
            for d in labels:
                key = f"{d.month}月{d.day}日"
                day_data = self.get_data(key)
                if not isinstance(day_data, list):
                    continue
                for row in day_data:
                    if not isinstance(row, dict):
                        continue
                    sid = str(row.get("site_id"))
                    name = row.get("site") or sid
                    if not sid:
                        continue
                    site_names[sid] = name
                    target = sign_map if row.get("type") == "签到" else login_map if row.get("type") == "登录" else None
                    if target is None:
                        continue
                    target.setdefault(sid, {})[key] = row

            def status_dot(row):
                if not row:
                    return {"component": "VChip", "props": {"size": "x-small", "variant": "text", "color": "grey"},
                            "content": "—"}
                if row.get("success"):
                    return {"component": "VChip", "props": {"size": "x-small", "color": "success"}, "content": "✓"}
                if row.get("logged_in"):
                    return {"component": "VChip", "props": {"size": "x-small", "color": "warning"}, "content": "登录"}
                return {"component": "VChip", "props": {"size": "x-small", "color": "error"}, "content": "✗"}

            headers = [{"text": "站点", "value": "site", "align": "start", "sortable": False}]
            for d, label in zip(labels, day_keys):
                headers.append({"text": label, "value": f"d_{d.strftime('%Y-%m-%d')}",
                                "align": "center", "sortable": False})

            rows = []
            for sid, name in sorted(site_names.items(), key=lambda kv: str(kv[1])):
                item = {"site": name}
                for d in labels:
                    key = d.strftime('%Y-%m-%d')
                    label_key = f"{d.month}月{d.day}日"
                    sign_row = sign_map.get(sid, {}).get(label_key)
                    login_row = login_map.get(sid, {}).get(label_key)
                    # 优先显示签到状态，未签到则显示登录状态。
                    item[f"d_{key}"] = status_dot(sign_row or login_row)
                rows.append(item)

            return [{
                "component": "VCard",
                "props": {"class": "mb-3"},
                "content": [
                    {"component": "VCardTitle", "content": "签到 / 登录状态（最近 7 天）"},
                    {"component": "VCardSubtitle",
                     "content": "✓ 成功 · 登录=仅登录未签到 · ✗ 失败 · — 未执行"},
                    {"component": "VDataTable", "props": {
                        "headers": headers, "items": rows, "items-per-page": -1,
                        "hide-default-footer": True, "density": "compact",
                    }},
                ],
            }]
        except Exception as e:
            logger.error(f"生成签到详情页失败：{str(e)}")
            return [{"component": "VAlert", "props": {"type": "error"},
                     "content": f"详情页生成失败：{str(e)}"}]

