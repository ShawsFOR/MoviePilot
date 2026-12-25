# -*- coding: utf-8 -*-
"""
订阅规则自动填充（优化版）

参考 Lyzd1/MoviePilot-Plugins 的 plugins.v2/subscribegroup（订阅规则自动填充 v3.5.1）
重写为 MoviePilot v3 原生插件，并修复以下问题：

1. 特效：
   - 旧版 `__parse_effect` 把 "HDR DoVi" 这类复合标签原样写入订阅 effect，
     导致后续剧集（包括已下载的同一版）无法匹配；
   - 新版拆分复合标签，生成顺序无关、带非字母数字边界正则。
2. 制作组 / 规则匹配：
   - 旧版 `制作组` 写成 `HDR.+CHDWEB`，依赖特效在制作组之前，且把特效又
     重复塞进 include；
   - 新版制作组只约束制作组（边界匹配），特效统一交给 effect；
     同时启用制作组与规则匹配时用环视 AND 组合，不依赖出现顺序。
3. 旧版 `update_details` 里的「制作组」选项已恢复并正确实现；「规则匹配」
   继续支持标签 > 标题 > Web 源优先级。
4. 二级分类自定义填充复用同一套特效/分辨率/质量规范化逻辑。
5. 支持从原插件导入配置与历史记录。
"""

import json
import re
import threading
import time
import traceback
from typing import Any, Dict, Optional, Tuple

from app.db.oper.downloadhistory import DownloadHistoryOper
from app.db.oper.site import SiteOper
from app.db.oper.subscribe import SubscribeOper
from app.plugins.subscribegroupplus.rules import (
    build_effect_pattern,
    build_group_pattern,
    build_quality_pattern,
    build_resolution_pattern,
    combine_and,
    detect_effect_pattern,
    extract_release_group,
    match_include_rule,
    normalize_quality_value,
    parse_category_confs,
    parse_regex_lines,
    parse_web_source_rules,
)
from app.sdk.events import eventmanager, Event
from app.sdk.logging import logger
from app.sdk.media import build_media_key, resolve_media_identity
from app.sdk.plugin import _PluginBase
from app.schemas.types import EventType, MediaType, SystemConfigKey


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """同时兼容对象属性与字典字段取值。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


def _format_history_content(content: Any) -> str:
    """把历史记录内容格式化为可读文本，兼容新旧两种存储格式。"""
    if isinstance(content, (dict, list)):
        return json.dumps(content, ensure_ascii=False)
    text = str(content or "")
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.dumps(json.loads(stripped), ensure_ascii=False)
        except Exception:
            return text
    return text


class SubscribeGroupPlus(_PluginBase):
    # 插件名称
    plugin_name = "订阅规则自动填充优化版"
    # 插件描述
    plugin_desc = "电视剧下载后自动填充订阅规则（优化版）：修复特效复合标签与规则顺序依赖，支持制作组、标签/标题/Web源匹配及二级分类自定义规则。"
    # 插件图标
    plugin_icon = "teamwork.png"
    # 插件版本
    plugin_version = "1.0.0"
    # 插件作者
    plugin_author = "Shawson, Lyzd1, thsrite"
    # 作者主页
    author_url = "https://github.com/ShawsFOR/MoviePilot"
    # 插件配置项ID前缀
    plugin_config_prefix = "subscribegroupplus_"
    # 加载顺序
    plugin_order = 27
    # 可使用的用户级别
    auth_level = 2

    # 原插件插件 ID（类名），用于导入配置与历史记录
    _LEGACY_PLUGIN_ID = "SubscribeGroup"

    # 私有属性
    _enabled: bool = False
    _category: bool = False
    _overwrite: bool = False
    _import_old: bool = False
    _debug: bool = False
    _clear: bool = False
    _clear_handle: bool = False
    _update_details: list = []
    _update_confs: str = ""
    _web_source_confs: str = ""
    _title_confs: str = ""
    _label_confs: str = ""
    _subscribe_confs: Dict[str, Dict[str, Any]] = {}
    _download_web_source_rules: Dict[str, str] = {}
    _download_title_rules: list = []
    _download_label_rules: list = []
    _subscribeoper: Any = None
    _downloadhistoryoper: Any = None
    _siteoper: Any = None

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._subscribe_confs = {}
        self._download_web_source_rules = {}
        self._download_title_rules = []
        self._download_label_rules = []
        self._subscribeoper = None
        self._downloadhistoryoper = None
        self._siteoper = None

    # ------------------------------------------------------------------ 生命周期

    def init_plugin(self, config: dict = None):
        self._download_web_source_rules = {}
        self._download_title_rules = []
        self._download_label_rules = []
        self._subscribe_confs = {}
        self._downloadhistoryoper = DownloadHistoryOper()
        self._subscribeoper = SubscribeOper()
        self._siteoper = SiteOper()

        config = dict(config or {})
        self._enabled = bool(config.get("enabled", False))
        self._category = bool(config.get("category", False))
        self._overwrite = bool(config.get("overwrite", False))
        self._import_old = bool(config.get("import_old", False))
        self._debug = bool(config.get("debug", False))
        self._clear = bool(config.get("clear", False))
        self._clear_handle = bool(config.get("clear_handle", False))
        self._update_details = list(config.get("update_details") or [])
        self._update_confs = config.get("update_confs") or ""
        self._web_source_confs = config.get("web_source_confs") or ""
        # 兼容旧配置：title_confs 不存在时回退读取 subtitle_confs
        self._title_confs = config.get("title_confs") or config.get("subtitle_confs") or ""
        self._label_confs = config.get("label_confs") or ""

        # 从原插件导入配置与历史记录
        if self._import_old:
            try:
                self.__import_legacy()
            except Exception as exc:
                logger.error(f"导入原插件配置失败：{exc}")
                traceback.print_exc()
            self._import_old = False
            self.__update_config()

        # 解析 Web 源规则
        self._download_web_source_rules, errors = parse_web_source_rules(self._web_source_confs)
        for error in errors:
            logger.error(f"Web源规则无效: {error}")
        if self._download_web_source_rules:
            logger.info(f"获取到Web源自定义配置 {len(self._download_web_source_rules)} 个")

        # 解析标题匹配规则
        self._download_title_rules, errors = parse_regex_lines(self._title_confs)
        for error in errors:
            logger.error(f"标题规则无效: {error}")
        if self._download_title_rules:
            logger.info(f"获取到标题匹配规则 {len(self._download_title_rules)} 个")

        # 解析标签匹配规则
        self._download_label_rules, errors = parse_regex_lines(self._label_confs)
        for error in errors:
            logger.error(f"标签规则无效: {error}")
        if self._download_label_rules:
            logger.info(f"获取到标签匹配规则 {len(self._download_label_rules)} 个")

        # 解析二级分类自定义填充
        if self._update_confs:
            try:
                active_sites = self._siteoper.list_active()
            except Exception as exc:
                logger.warning(f"获取站点列表失败：{exc}")
                active_sites = []
            self._subscribe_confs, errors = parse_category_confs(self._update_confs, active_sites)
            for error in errors:
                logger.warning(f"二级分类配置项无效: {error}")
            logger.info(f"获取到二级分类自定义配置 {len(self._subscribe_confs)} 个")
        else:
            self._subscribe_confs = {}

        if self._debug:
            logger.info(
                "【订阅规则自动填充优化版】配置加载完成："
                f"enabled={self._enabled}, category={self._category}, "
                f"overwrite={self._overwrite}, update_details={self._update_details}, "
                f"title_rules={self._download_title_rules}, "
                f"label_rules={self._download_label_rules}, "
                f"web_rules={self._download_web_source_rules}, "
                f"category_confs={list(self._subscribe_confs.keys())}"
            )

        if self._clear_handle:
            self.del_data(key="history_handle")
            self._clear_handle = False
            self.__update_config()
            logger.info("已处理历史记录已清理")

        if self._clear:
            self.del_data(key="history")
            self._clear = False
            self.__update_config()
            logger.info("历史记录已清理")

    def get_state(self) -> bool:
        return self._enabled or self._category

    @staticmethod
    def get_command():
        return []

    def get_api(self):
        return []

    def stop_service(self):
        pass

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "category": self._category,
            "overwrite": self._overwrite,
            "import_old": self._import_old,
            "debug": self._debug,
            "clear": self._clear,
            "clear_handle": self._clear_handle,
            "update_details": self._update_details,
            "update_confs": self._update_confs,
            "web_source_confs": self._web_source_confs,
            "title_confs": self._title_confs,
            "label_confs": self._label_confs,
        })

    def __import_legacy(self):
        """从原插件（SubscribeGroup）读取配置与历史记录；只补本插件字段，不覆盖开关。"""
        legacy_config: Any = None
        try:
            legacy_config = self.get_config(self._LEGACY_PLUGIN_ID)
        except TypeError:
            legacy_config = self.get_config(plugin_id=self._LEGACY_PLUGIN_ID)
        except Exception as exc:
            logger.warning(f"读取原插件配置失败：{exc}")
        if isinstance(legacy_config, str):
            try:
                legacy_config = json.loads(legacy_config)
            except Exception:
                legacy_config = None
        if isinstance(legacy_config, dict) and legacy_config:
            details = legacy_config.get("update_details")
            if isinstance(details, list):
                self._update_details = list(details)
            for key in ("update_confs", "web_source_confs", "label_confs"):
                value = legacy_config.get(key)
                if value:
                    setattr(self, f"_{key}", value)
            legacy_title = legacy_config.get("title_confs") or legacy_config.get("subtitle_confs")
            if legacy_title:
                self._title_confs = legacy_title
            if legacy_config.get("debug"):
                self._debug = True
            logger.info("已从原插件导入配置")
        elif legacy_config is not None:
            logger.warning("原插件配置为空或格式无法识别，跳过配置导入")

        try:
            legacy_history = self.get_data(key="history", plugin_id=self._LEGACY_PLUGIN_ID)
        except TypeError:
            legacy_history = self.get_data("history", self._LEGACY_PLUGIN_ID)
        except Exception as exc:
            logger.warning(f"读取原插件历史记录失败：{exc}")
            legacy_history = None
        if not legacy_history:
            return
        if isinstance(legacy_history, dict):
            legacy_history = [legacy_history]
        if not isinstance(legacy_history, list):
            return
        current = self.get_data(key="history") or []
        if not isinstance(current, list):
            current = []
        seen = {
            (item.get("time"), item.get("name"), item.get("type"))
            for item in current if isinstance(item, dict)
        }
        added = 0
        for item in legacy_history:
            if not isinstance(item, dict):
                continue
            signature = (item.get("time"), item.get("name"), item.get("type"))
            if signature in seen:
                continue
            current.append(item)
            seen.add(signature)
            added += 1
        if added:
            self.save_data(key="history", value=current)
            logger.info(f"已从原插件导入历史记录 {added} 条")

    # ------------------------------------------------------------------ 事件处理

    @eventmanager.register(EventType.SubscribeAdded)
    def subscribe_notice(self, event: Event = None):
        """添加订阅后按二级分类填充订阅规则。"""
        try:
            self._handle_subscribe_added(event)
        except Exception as exc:
            logger.error(f"订阅添加事件处理失败：{exc}")
            traceback.print_exc()

    @eventmanager.register(EventType.DownloadAdded)
    def download_notice(self, event: Event = None):
        """种子下载后按下载资源特征填充订阅规则。"""
        try:
            self._handle_download_added(event)
        except Exception as exc:
            logger.error(f"下载添加事件处理失败：{exc}")
            traceback.print_exc()

    def _handle_subscribe_added(self, event: Any):
        event_data = _attr(event, "event_data") if event is not None else None
        if not event_data:
            logger.error("订阅事件数据为空")
            return

        sid = event_data.get("subscribe_id")
        if sid:
            subscribe = self._subscribeoper.get(sid)
            if subscribe:
                # 新增订阅时清除已处理记录，允许后续下载重新填充
                media_source, media_id = resolve_media_identity(subscribe)
                media_key = build_media_key(media_source, media_id)
                if media_key:
                    base_key = f"{_enum_value(_attr(subscribe, 'type'))}:{media_key}"
                    season_value = _attr(subscribe, "season")
                    target_keys = {base_key}
                    if season_value is not None:
                        target_keys.add(f"{base_key}:S{season_value}")
                    with self._lock:
                        history_handle = list(self.get_data(key="history_handle") or [])
                        filtered = [item for item in history_handle if item not in target_keys]
                        if len(filtered) != len(history_handle):
                            self.save_data(key="history_handle", value=filtered)
                            logger.info(f"新增订阅'{_attr(subscribe, 'name')}'，已清除历史处理记录")

        if not self._category:
            if self._debug:
                logger.info("二级分类自定义填充未开启")
            return

        if not self._subscribe_confs:
            logger.warning("插件未配置二级分类自定义填充规则")
            return

        mediainfo = event_data.get("mediainfo") or {}
        if not isinstance(mediainfo, dict):
            mediainfo = {}
        category = mediainfo.get("category") or mediainfo.get("library_category")

        if not category:
            media_source, media_id = resolve_media_identity(mediainfo)
            if not media_source or not media_id:
                logger.error(f"订阅ID:{sid} 未获取到二级分类或有效媒体身份")
                return
            type_value = _enum_value(mediainfo.get("type"))
            try:
                media_type = MediaType(type_value)
            except ValueError:
                logger.error(f"订阅ID:{sid} 包含无法识别的媒体类型: {type_value}")
                return
            try:
                media_info = self.chain.recognize_media(
                    mtype=media_type, media_source=media_source, media_id=media_id
                )
            except Exception as exc:
                logger.error(f"订阅ID:{sid} 识别媒体信息失败：{exc}")
                return
            if media_info and getattr(media_info, "category", None):
                category = media_info.category
                logger.info(f"订阅ID:{sid} 二级分类:{category} 已通过媒体信息识别")
            else:
                logger.error(f"订阅ID:{sid} 未获取到二级分类")
                return

        if category not in self._subscribe_confs:
            logger.info(f"订阅ID:{sid} 二级分类:{category} 未配置自定义规则")
            return

        subscribe = self._subscribeoper.get(sid)
        if not subscribe:
            logger.warning(f"订阅ID:{sid} 不存在")
            return
        category_conf = self._subscribe_confs.get(category)

        logger.info(f"订阅记录:{_attr(subscribe, 'name')} 二级分类:{category} 自定义配置:{category_conf}")

        update_dict: Dict[str, Any] = {}
        if category_conf.get("include"):
            update_dict["include"] = category_conf["include"]
        if category_conf.get("exclude"):
            update_dict["exclude"] = category_conf["exclude"]
        if category_conf.get("sites"):
            update_dict["sites"] = list(category_conf["sites"])
        if category_conf.get("filter_groups"):
            update_dict["filter_groups"] = list(category_conf["filter_groups"])
        if category_conf.get("resolution"):
            resolution = build_resolution_pattern(category_conf["resolution"])
            if resolution:
                update_dict["resolution"] = resolution
        if category_conf.get("quality"):
            quality = normalize_quality_value(category_conf["quality"])
            if quality:
                update_dict["quality"] = quality
        if category_conf.get("effect"):
            effect = build_effect_pattern(category_conf["effect"])
            if effect:
                update_dict["effect"] = effect
        if category_conf.get("savepath"):
            savepath = str(category_conf["savepath"])
            year = _attr(subscribe, "year")
            display_name = f"{_attr(subscribe, 'name')} ({year})" if year else str(_attr(subscribe, "name"))
            savepath = savepath.replace("{name}", display_name).replace("{year}", str(year or ""))
            update_dict["save_path"] = savepath

        if not update_dict:
            logger.info(f"订阅记录:{_attr(subscribe, 'name')} 二级分类规则未产生更新")
            return

        with self._lock:
            self._subscribeoper.update(sid, update_dict)
            self.__record_history(
                subscribe,
                f"二级分类自定义配置 {category}",
                update_dict,
            )
        logger.info(f"订阅记录:{_attr(subscribe, 'name')} 填充成功\n{update_dict}")

    def _handle_download_added(self, event: Any):
        event_data = _attr(event, "event_data") if event is not None else None
        if not event_data:
            logger.error("下载事件数据为空")
            return

        if not self._enabled:
            if self._debug:
                logger.info("种子下载自定义填充未开启")
            return

        download_hash = event_data.get("hash")
        context = event_data.get("context")
        if not download_hash or not context:
            logger.error(f"下载事件数据不完整 {event_data}")
            return

        if self._debug:
            torrent_info = _attr(context, "torrent_info")
            meta_info = _attr(context, "meta_info")
            logger.info(
                f"收到下载事件 hash={download_hash} "
                f"title={_attr(torrent_info, 'title')} "
                f"meta_type={type(meta_info).__name__} "
                f"resource_effect={_attr(meta_info, 'resource_effect')} "
                f"resource_team={_attr(meta_info, 'resource_team')} "
                f"resource_pix={_attr(meta_info, 'resource_pix')} "
                f"web_source={_attr(meta_info, 'web_source')}"
            )

        download_history = self._downloadhistoryoper.get_by_hash(download_hash)
        if not download_history:
            logger.warning(f"种子hash:{download_hash} 对应下载记录不存在")
            return

        media_source, media_id = resolve_media_identity(download_history)
        media_key = build_media_key(media_source, media_id)
        if not media_key:
            logger.warning(f"下载历史:{_attr(download_history, 'title')} 缺少有效媒体身份")
            return

        download_type = _enum_value(_attr(download_history, "type"))
        if str(download_type) != MediaType.TV.value:
            if self._debug:
                logger.info(f"下载历史:{_attr(download_history, 'title')} 不是电视剧，跳过")
            return

        season = None
        seasons_raw = _attr(download_history, "seasons")
        if isinstance(seasons_raw, str) and re.fullmatch(r"S\d+", seasons_raw.strip(), re.IGNORECASE):
            season = int(seasons_raw.strip()[1:])
        elif isinstance(seasons_raw, int):
            season = seasons_raw
        elif isinstance(seasons_raw, (list, tuple)) and len(seasons_raw) == 1:
            try:
                season = int(str(seasons_raw[0]).strip().lstrip("Ss"))
            except ValueError:
                season = None

        # 已处理记录按「媒体 + 季」区分，避免同一部剧不同季互相拦截
        handle_key = f"{download_type}:{media_key}:S{season}" if season is not None \
            else f"{download_type}:{media_key}"
        with self._lock:
            history_handle = list(self.get_data(key="history_handle") or [])
        if handle_key in history_handle:
            logger.info(f"下载历史:{_attr(download_history, 'title')} 已处理过，不再重复处理")
            return

        subscribes = self._subscribeoper.list_by_media_identity(
            media_source=media_source, media_id=media_id
        ) or []
        if season is not None:
            subscribes = [item for item in subscribes if _attr(item, "season") == season]
        if not subscribes:
            logger.warning(f"下载历史:{_attr(download_history, 'title')} {media_key} 对应订阅记录不存在")
            return

        logger.info(f"获取到媒体 {media_key} 订阅记录:{len(subscribes)} 个")

        torrent = _attr(context, "torrent_info")
        meta = _attr(context, "meta_info")
        title = _attr(torrent, "title") or _attr(meta, "org_string") or ""
        description = _attr(torrent, "description") or ""
        labels = _attr(torrent, "labels")
        web_source = _attr(meta, "web_source")
        site_id = _attr(torrent, "site")

        resource_pix = _attr(meta, "resource_pix") or self.__detect_resolution(title)
        resource_type = _attr(meta, "resource_type") or self.__detect_resource_type(title)
        video_encode = _attr(meta, "video_encode") or self.__detect_video_encode(title)
        resource_effect = _attr(meta, "resource_effect") or detect_effect_pattern(title)
        resource_team = _attr(meta, "resource_team") or extract_release_group(title)

        updated_subscribes = 0
        with self._lock:
            history_handle = list(self.get_data(key="history_handle") or [])
            if handle_key in history_handle:
                logger.info("该媒体已由其他线程处理，跳过")
                return
            history = list(self.get_data(key="history") or [])
            for subscribe in subscribes:
                if str(_enum_value(_attr(subscribe, "type"))) != MediaType.TV.value:
                    continue
                update_dict = self.__build_download_update(
                    subscribe=subscribe,
                    title=title,
                    description=description,
                    labels=labels,
                    web_source=web_source,
                    site_id=site_id,
                    resource_pix=resource_pix,
                    resource_type=resource_type,
                    video_encode=video_encode,
                    resource_effect=resource_effect,
                    resource_team=resource_team,
                )
                if not update_dict:
                    logger.info(f"订阅记录:{_attr(subscribe, 'name')} 无需填充")
                    continue
                self._subscribeoper.update(_attr(subscribe, "id"), update_dict)
                logger.info(f"订阅记录:{_attr(subscribe, 'name')} 填充成功\n{update_dict}")
                history = [h for h in history if not (isinstance(h, dict) and h.get("name") == _attr(subscribe, "name"))]
                history.append({
                    "name": _attr(subscribe, "name"),
                    "type": "种子下载自定义配置",
                    "content": json.dumps(update_dict, ensure_ascii=False),
                    "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
                })
                updated_subscribes += 1

            if updated_subscribes:
                history_handle.append(handle_key)
                self.save_data(key="history_handle", value=history_handle)
                self.save_data(key="history", value=history)
                if self._debug:
                    logger.info(f"已处理记录添加: {handle_key}")

    def __build_download_update(
        self,
        subscribe: Any,
        title: str,
        description: str,
        labels: Any,
        web_source: Optional[str],
        site_id: Any,
        resource_pix: Optional[str],
        resource_type: Optional[str],
        video_encode: Optional[str],
        resource_effect: Optional[str],
        resource_team: Optional[str],
    ) -> Dict[str, Any]:
        update_dict: Dict[str, Any] = {}
        details = self._update_details or []
        overwrite = self._overwrite

        # 分辨率
        if "分辨率" in details and (overwrite or not _attr(subscribe, "resolution")):
            resolution = build_resolution_pattern(resource_pix)
            if resolution:
                update_dict["resolution"] = resolution

        # 资源质量
        if "资源质量" in details and (overwrite or not _attr(subscribe, "quality")):
            quality = build_quality_pattern(resource_type, video_encode)
            if quality:
                update_dict["quality"] = quality

        # 特效
        if "特效" in details and (overwrite or not _attr(subscribe, "effect")):
            effect = build_effect_pattern(resource_effect)
            if effect:
                update_dict["effect"] = effect

        # include：制作组与规则匹配可单独或同时启用，同时启用使用环视 AND
        if overwrite or not str(_attr(subscribe, "include") or "").strip():
            include_parts = []
            include_sources = []
            if "制作组" in details:
                group_pattern = build_group_pattern(resource_team)
                if group_pattern:
                    include_parts.append(group_pattern)
                    include_sources.append(f"制作组({resource_team})")
            if "规则匹配" in details:
                rule, source = match_include_rule(
                    labels=labels,
                    title=title,
                    description=description,
                    web_source=web_source,
                    label_rules=self._download_label_rules,
                    title_rules=self._download_title_rules,
                    web_rules=self._download_web_source_rules,
                )
                if rule:
                    include_parts.append(rule)
                    include_sources.append(f"{source}({rule})")
            include_value = combine_and(include_parts)
            if include_value:
                update_dict["include"] = include_value
                if self._debug:
                    logger.info(f"include 来源: {', '.join(include_sources)} -> {include_value}")

        # 站点
        if "站点" in details and (overwrite or not _attr(subscribe, "sites")):
            rss_sites = []
            try:
                rss_sites = self.systemconfig.get(SystemConfigKey.RssSites) or []
            except Exception as exc:
                if self._debug:
                    logger.warning(f"读取 RssSites 配置失败：{exc}")
            if site_id not in (None, ""):
                try:
                    site_int = int(site_id)
                except (TypeError, ValueError):
                    site_int = None
                if site_int is not None:
                    rss_ids = []
                    for item in rss_sites:
                        try:
                            rss_ids.append(int(item))
                        except (TypeError, ValueError):
                            continue
                    if site_int in rss_ids:
                        update_dict["sites"] = [site_int]

        return update_dict

    def __record_history(self, subscribe: Any, record_type: str, update_dict: Dict[str, Any]):
        history = list(self.get_data(key="history") or [])
        history = [h for h in history if not (isinstance(h, dict) and h.get("name") == _attr(subscribe, "name"))]
        history.append({
            "name": _attr(subscribe, "name"),
            "type": record_type,
            "content": json.dumps(update_dict, ensure_ascii=False),
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
        })
        self.save_data(key="history", value=history)

    # ------------------------------------------------------------------ 标题兜底解析

    @staticmethod
    def __detect_resolution(title: str) -> Optional[str]:
        if not title:
            return None
        for pattern in (
            r"2160[pi]?|(?<![A-Za-z0-9])4K(?![A-Za-z0-9])|x2160",
            r"1080[pi]?|x1080",
            r"720[pi]?|x720",
        ):
            match = re.search(pattern, title, re.IGNORECASE)
            if match:
                return match.group(0)
        return None

    @staticmethod
    def __detect_resource_type(title: str) -> Optional[str]:
        if not title:
            return None
        for pattern, label in (
            (r"Remux", "Remux"),
            (r"Blu-?Ray", "BluRay"),
            (r"UHD|UltraHD", "UHD"),
            (r"WEB-?DL", "WEB-DL"),
            (r"WEB-?RIP", "WEBRip"),
            (r"HDTV", "HDTV"),
        ):
            if re.search(pattern, title, re.IGNORECASE):
                return label
        return None

    @staticmethod
    def __detect_video_encode(title: str) -> Optional[str]:
        if not title:
            return None
        if re.search(r"[Hx][\s.]?265|HEVC", title, re.IGNORECASE):
            return "H.265"
        if re.search(r"[Hx][\s.]?264|AVC", title, re.IGNORECASE):
            return "H.264"
        return None

    # ------------------------------------------------------------------ 配置表单

    def get_form(self) -> Tuple[list, Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "enabled", "label": "种子下载自定义填充"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "category", "label": "二级分类自定义填充"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "overwrite", "label": "覆盖已有规则",
                                        "hint": "开启后下载填充会覆盖订阅已有的分辨率/质量/特效/include/站点",
                                        "persistent-hint": True}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "debug", "label": "调试模式"}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "import_old", "label": "导入原插件配置与历史",
                                        "hint": "从原「订阅规则自动填充 SubscribeGroup」导入规则与历史，仅执行一次",
                                        "persistent-hint": True}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "clear", "label": "清理历史记录"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {
                                        "model": "clear_handle", "label": "清理已处理记录"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "multiple": True,
                                            "chips": True,
                                            "model": "update_details",
                                            "label": "种子下载填充内容",
                                            "items": [
                                                {"title": "资源质量", "value": "资源质量"},
                                                {"title": "分辨率", "value": "分辨率"},
                                                {"title": "特效", "value": "特效"},
                                                {"title": "制作组", "value": "制作组"},
                                                {"title": "规则匹配", "value": "规则匹配"},
                                                {"title": "站点", "value": "站点"},
                                            ],
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "label_confs",
                                            "label": "标签匹配规则（优先级最高）",
                                            "rows": 5,
                                            "placeholder": "纯净版|纯享版\n中配\n\n每行一个正则，匹配种子的 labels 标签；命中后将该行规则填入 include",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "title_confs",
                                            "label": "标题匹配规则（优先级中）",
                                            "rows": 5,
                                            "placeholder": "hfr|60fps\n国粤双语\n\n每行一个正则，匹配种子 title 或 description，任一命中即成功；命中后将该行规则填入 include",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "web_source_confs",
                                            "label": "Web源规则（优先级低）",
                                            "rows": 5,
                                            "placeholder": "Netflix:.*NF.*\nKKTV:KKTV\nDisney:.*D\\+.*\nHBO:.*MAX.*",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "update_confs",
                                            "label": "二级分类自定义填充",
                                            "rows": 4,
                                            "placeholder": "category:日番#resolution:1080p#effect:杜比视界#include:.*(CR.*简繁|简繁英).RLWeb|ADWeb.#sites:观众,红叶PT\ncategory:欧美剧,国漫#resolution:2160p#quality:WEB-DL#effect:HDR DoVi#savepath:/media/剧集/{name}",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "规则说明：\n"
                                                    "1. 标签匹配 > 标题匹配 > Web源规则；命中后将规则填入 include。\n"
                                                    "2. 种子下载填充：默认不覆盖订阅已有属性，可开启「覆盖已有规则」强制刷新。\n"
                                                    "3. 特效：HDR DoVi 等复合标签会拆分为顺序无关正则，不再原样写入。\n"
                                                    "4. 制作组：仅约束制作组（带词边界），特效统一写入 effect；同时启用规则匹配时用环视 AND 组合。\n"
                                                    "5. 二级分类自定义填充：每次保存配置生效，添加订阅时强制覆盖对应字段；savepath 中 {name} 替换为「订阅名称 (年份)」，{year} 仅替换年份。\n"
                                                    "6. 疑似旧版插件残留的合并 include（如 HDR.+CHDWEB）不会自动改写，可开启「覆盖已有规则」后重新下载或手动修正。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "warning",
                                            "variant": "tonal",
                                            "text": "种子下载填充依赖下载后回填，不会覆盖已有属性（除非开启「覆盖已有规则」）；"
                                                    "二级分类填充在添加订阅时执行，会覆盖对应字段。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "category": False,
            "overwrite": False,
            "import_old": False,
            "debug": False,
            "clear": False,
            "clear_handle": False,
            "update_details": ["资源质量", "分辨率", "特效", "制作组", "站点"],
            "update_confs": "",
            "web_source_confs": "",
            "title_confs": "",
            "label_confs": "",
        }

    # ------------------------------------------------------------------ 详情页

    def get_page(self):
        historys = self.get_data(key="history")
        if not historys:
            return [{"component": "div", "text": "暂无数据", "props": {"class": "text-center"}}]
        if not isinstance(historys, list):
            historys = [historys]
        historys = sorted(
            [h for h in historys if isinstance(h, dict)],
            key=lambda x: str(x.get("time") or ""),
            reverse=True,
        )
        contents = [
            {
                "component": "tr",
                "props": {"class": "text-sm"},
                "content": [
                    {
                        "component": "td",
                        "props": {"class": "whitespace-nowrap break-keep text-high-emphasis"},
                        "text": str(item.get("time") or ""),
                    },
                    {"component": "td", "text": str(item.get("name") or "")},
                    {"component": "td", "text": str(item.get("type") or "")},
                    {"component": "td", "text": _format_history_content(item.get("content"))},
                ],
            }
            for item in historys
        ]
        return [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [
                            {
                                "component": "VTable",
                                "props": {"hover": True},
                                "content": [
                                    {
                                        "component": "thead",
                                        "content": [
                                            {"component": "th", "props": {"class": "text-start ps-4"}, "text": "执行时间"},
                                            {"component": "th", "props": {"class": "text-start ps-4"}, "text": "订阅名称"},
                                            {"component": "th", "props": {"class": "text-start ps-4"}, "text": "更新类型"},
                                            {"component": "th", "props": {"class": "text-start ps-4"}, "text": "更新内容"},
                                        ],
                                    },
                                    {"component": "tbody", "content": contents},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
