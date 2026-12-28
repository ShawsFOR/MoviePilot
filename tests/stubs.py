"""最小 MoviePilot app.* 替身，供离线导入插件与处理器。"""
import os
import sys
import types
from types import SimpleNamespace


def _module(name):
    m = types.ModuleType(name)
    sys.modules[name] = m
    return m


def install():
    if getattr(sys.modules, "_sitesignin_stubbed", False):
        return

    # app 根
    app = _module("app")
    app.__path__ = []

    # app.schemas
    schemas = _module("app.schemas")
    class Response:
        def __init__(self, success=False, message="", data=None):
            self.success, self.message, self.data = success, message, data
    schemas.Response = Response

    # app.plugins -> plugins.v3 目录，使 sitesignin 作为普通包加载其 __init__.py
    plugins = _module("app.plugins")
    PLUGINS_V3 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugins.v3")
    plugins.__path__ = [PLUGINS_V3]

    # app.sdk.*
    sdk = _module("app.sdk"); sdk.__path__ = []
    config = _module("app.sdk.config")
    from pathlib import Path
    config.settings = SimpleNamespace(
        PROXY=None, PROXY_SERVER=None, TZ="Asia/Shanghai",
        API_TOKEN="test-token", USER_AGENT="MP-UA", SITE_USER_AGENT="",
        TEMP_PATH=Path("/tmp"),
    )
    logging = _module("app.sdk.logging")
    class _Logger:
        def __getattr__(self, _):
            return lambda *a, **k: None
    logging.logger = _Logger()

    network = _module("app.sdk.network"); network.__path__ = []
    class RequestUtils:
        def __init__(self, *a, **k):
            self.kwargs = k
        def get_res(self, url=None, **k):
            return None
        def post_res(self, url=None, **k):
            return None
    network.RequestUtils = RequestUtils
    network.SitesHelper = type("SitesHelper", (), {"get_indexers": lambda self: [], "get_indexer": lambda self, d: None})
    network.SiteUtils = type("SiteUtils", (), {"is_logged_in": staticmethod(lambda s: False)})

    utilities = _module("app.sdk.utilities"); utilities.__path__ = []
    class StringUtils:
        @staticmethod
        def url_equal(a, b):
            return str(a).strip("/").lower() == str(b).strip("/").lower()
        @staticmethod
        def get_url_domain(url):
            from urllib.parse import urlsplit
            return (urlsplit(url if "//" in str(url) else f"//{url}").hostname or "").lower()
    utilities.StringUtils = StringUtils

    plugin = _module("app.sdk.plugin"); plugin.__path__ = []
    class _DataRow:
        def __init__(self, key, value):
            self.key = key
            self.value = value

    class _PluginBase:
        def __init__(self):
            self._data_store = {}  # {(plugin_id, key): value}
            self._plugin_configs = {}  # {plugin_id: config dict}（get_config 测试用）
            self._last_config = None
            self.systemconfig = SimpleNamespace(get=lambda *a, **k: None)
            self.chain = None
        def get_data(self, key=None, plugin_id=None):
            pid = plugin_id or self.__class__.__name__
            if key is not None:
                return self._data_store.get((pid, key))
            return [_DataRow(k, v) for (p, k), v in self._data_store.items() if p == pid]
        def save_data(self, key, value, plugin_id=None):
            pid = plugin_id or self.__class__.__name__
            self._data_store[(pid, key)] = value
        def del_data(self, key, plugin_id=None):
            pid = plugin_id or self.__class__.__name__
            self._data_store.pop((pid, key), None)
        def update_config(self, config, plugin_id=None):
            self._last_config = dict(config)
        def get_config(self, plugin_id=None):
            pid = plugin_id or self.__class__.__name__
            return self._plugin_configs.get(pid)
        def post_message(self, **k):
            pass
        def get_configured_sites(self):
            return []
    plugin._PluginBase = _PluginBase

    events = _module("app.sdk.events")
    class _EM:
        def send_event(self, *a, **k):
            pass
        def register(self, *a, **k):
            def decorator(func):
                return func
            return decorator
    events.eventmanager = _EM(); events.Event = object

    # app.adapters.network.browser
    adapters = _module("app.adapters"); adapters.__path__ = []
    anet = _module("app.adapters.network"); anet.__path__ = []
    browser = _module("app.adapters.network.browser")
    class PlaywrightHelper:
        def get_page_source(self, **k):
            return ""
    browser.PlaywrightHelper = PlaywrightHelper

    # app.adapters.network.cloudflare (result.py 用)
    cloudflare = _module("app.adapters.network.cloudflare")
    cloudflare.under_challenge = lambda source: False

    # app.db.oper.site
    db = _module("app.db"); db.__path__ = []
    oper = _module("app.db.oper"); oper.__path__ = []
    site = _module("app.db.oper.site")
    class SiteOper:
        updated = {}
        active = []
        def list_order_by_pri(self):
            return []
        def list_active(self):
            return list(SiteOper.active)
        def success(self, *a, **k):
            pass
        def fail(self, *a, **k):
            pass
        def update_cookie(self, domain, cookies):
            SiteOper.updated[domain] = cookies
            return True, "更新站点Cookie成功"
    site.SiteOper = SiteOper

    # app.db.oper.downloadhistory / subscribe
    dh_mod = _module("app.db.oper.downloadhistory")
    class DownloadHistoryOper:
        def __init__(self):
            pass
        def get_by_hash(self, download_hash):
            return None
    dh_mod.DownloadHistoryOper = DownloadHistoryOper
    sub_mod = _module("app.db.oper.subscribe")
    class SubscribeOper:
        def __init__(self):
            pass
        def get(self, sid):
            return None
        def update(self, sid, payload):
            return None
        def list_by_media_identity(self, media_source=None, media_id=None, **kwargs):
            return []
    sub_mod.SubscribeOper = SubscribeOper

    # app.sdk.media（build_media_key / resolve_media_identity）
    media_mod = _module("app.sdk.media")
    def _media_identity_value(obj, name):
        if isinstance(obj, dict):
            return obj.get(name)
        return getattr(obj, name, None)
    def resolve_media_identity(media=None, media_source=None, media_id=None):
        if media_source is None and media_id is None and media is not None:
            media_source = _media_identity_value(media, "media_source")
            media_id = _media_identity_value(media, "media_id")
        if not media_source or media_id in (None, "", "0"):
            return None, None
        return media_source, str(media_id)
    def build_media_key(media_source, media_id):
        if not media_source or media_id in (None, "", "0"):
            return ""
        return f"{media_source}:{media_id}"
    media_mod.resolve_media_identity = resolve_media_identity
    media_mod.build_media_key = build_media_key

    # app.foundation.reflection
    foundation = _module("app.foundation"); foundation.__path__ = []
    reflection = _module("app.foundation.reflection")
    class ModuleHelper:
        @staticmethod
        def load(path, filter_func=None):
            return []
    reflection.ModuleHelper = ModuleHelper

    # app.schemas.types
    types_mod = _module("app.schemas.types")
    class EventType:
        PluginAction = "plugin_action"
        SubscribeAdded = "subscribe.added"
        DownloadAdded = "download.added"
    class MessageType:
        SiteMessage = "site_message"
    class SystemConfigKey:
        RssSites = "RssSites"
    from enum import Enum
    class MediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"
        MUSIC = "音乐"
        COLLECTION = "系列"
        UNKNOWN = "未知"
    types_mod.EventType = EventType; types_mod.MessageType = MessageType
    types_mod.SystemConfigKey = SystemConfigKey; types_mod.MediaType = MediaType

    # app.sdk.notification
    notification = _module("app.sdk.notification")
    class NotificationField:
        def __init__(self, label="", value="", full_width=False, **k):
            self.label, self.value, self.full_width = label, value, full_width
            self.__dict__.update(k)
    class NotificationBlock:
        def __init__(self, title="", text="", collapsed=False, **k):
            self.title, self.text, self.collapsed = title, text, collapsed
            self.__dict__.update(k)
    class NotificationContent:
        def __init__(self, title="", fields=None, blocks=None, footer="", **k):
            self.title, self.fields, self.blocks, self.footer = title, fields or [], blocks or [], footer
            self.__dict__.update(k)
    class PluginNotificationSample:
        def __init__(self, **k):
            self.__dict__.update(k)
    class PluginNotificationType:
        def __init__(self, **k):
            self.__dict__.update(k)
    for n, o in [("NotificationField", NotificationField), ("NotificationBlock", NotificationBlock),
                 ("NotificationContent", NotificationContent), ("PluginNotificationSample", PluginNotificationSample),
                 ("PluginNotificationType", PluginNotificationType)]:
        setattr(notification, n, o)

    # app.application.scheduling：记录插件一次性重试任务
    application = _module("app.application"); application.__path__ = []
    scheduling = _module("app.application.scheduling")
    class _SchedulingStub:
        once_jobs = []
        removed = []
        @classmethod
        def reset(cls):
            cls.once_jobs = []
            cls.removed = []
    def add_plugin_once_job(plugin_id, job_id, func, name, delay_seconds=0, func_kwargs=None):
        _SchedulingStub.once_jobs.append(SimpleNamespace(
            plugin_id=plugin_id, job_id=job_id, func=func, name=name,
            delay_seconds=delay_seconds, func_kwargs=func_kwargs,
        ))
        return True
    def remove_plugin_once_job(plugin_id, job_id):
        _SchedulingStub.removed.append((plugin_id, job_id))
    scheduling.add_plugin_once_job = add_plugin_once_job
    scheduling.remove_plugin_once_job = remove_plugin_once_job
    scheduling._SchedulingStub = _SchedulingStub

    sys.modules["_sitesignin_stubbed"] = True
