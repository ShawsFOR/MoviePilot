# -*- coding: utf-8 -*-
"""
订阅规则自动填充（优化版）的纯规则工具。

本模块不依赖 MoviePilot 运行时，便于离线回归测试：
- 特效：把 "HDR DoVi" 这类复合标签拆成互不依赖顺序、带词边界的正则；
- 分辨率 / 质量：按 MoviePilot 订阅过滤语义生成正则；
- 制作组：从种子标题兜底提取制作组，并生成带词边界的 include 正则；
- 规则匹配：标签 > 标题 > Web 源优先级匹配；
- 二级分类配置解析。
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple


# ---------------------------------------------------------------------------
# 特效
# ---------------------------------------------------------------------------

# 每个标准特效对应的运行时正则（配合 re.IGNORECASE 使用）。
# 使用非字母数字边界，避免 HDRip / DVD 之类误命中；同时兼容行首、行尾、
# 空格、点、连字符、括号等分隔方式。
_EFFECT_GROUPS: Dict[str, str] = {
    "vision": r"Dolby[\s._-]*Vision|DoVi|(?<![A-Za-z0-9])DV(?![A-Za-z0-9])",
    "hdr": (
        r"HDR10\+|HDR10Plus|HDR10P|HDR10|HDRVIVID|"
        r"(?<![A-Za-z0-9])HDR(?![A-Za-z0-9])"
    ),
    "atmos": r"Dolby[\s._-]*\+?Atmos|(?<![A-Za-z0-9])Atmos(?![A-Za-z0-9])",
    "sdr": r"(?<![A-Za-z0-9])SDR(?![A-Za-z0-9])",
    "hlg": r"(?<![A-Za-z0-9])HLG(?![A-Za-z0-9])",
    "3d": r"(?<![A-Za-z0-9])3D(?![A-Za-z0-9])",
}

# 识别资源标签里出现的特效别名（支持常见中英文写法）。
_EFFECT_ALIASES: List[Tuple[str, re.Pattern]] = [
    ("vision", re.compile(
        r"Dolby[\s._-]*Vision|DoVi|杜比视界|杜比視界|(?<![A-Za-z0-9])DV(?![A-Za-z0-9])",
        re.IGNORECASE,
    )),
    ("hdr", re.compile(
        r"HDR10\+|HDR10Plus|HDR10P|HDR10|HDRVIVID|(?<![A-Za-z0-9])HDR(?![A-Za-z0-9])",
        re.IGNORECASE,
    )),
    ("atmos", re.compile(
        r"Dolby[\s._-]*\+?Atmos|杜比全景声|杜比全景聲|(?<![A-Za-z0-9])Atmos(?![A-Za-z0-9])",
        re.IGNORECASE,
    )),
    ("sdr", re.compile(r"(?<![A-Za-z0-9])SDR(?![A-Za-z0-9])", re.IGNORECASE)),
    ("hlg", re.compile(r"(?<![A-Za-z0-9])HLG(?![A-Za-z0-9])", re.IGNORECASE)),
    ("3d", re.compile(r"(?<![A-Za-z0-9])3D(?![A-Za-z0-9])", re.IGNORECASE)),
]

# 判断一个值是否已经是显式正则（用户手写正则/上游回填的复合环视），
# 这类值保持原样，不做拆词重写。
_REGEX_META_CHARS = set("()[]\\|?*^$")


def _join_or(parts: Iterable[str]) -> Optional[str]:
    items: List[str] = []
    for part in parts:
        if part and part not in items:
            items.append(part)
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    return "|".join(f"(?:{item})" for item in items)


def build_effect_pattern(value: Optional[str]) -> Optional[str]:
    """
    把资源特效或配置的特效值转换为订阅 effect 正则。

    与旧版的关键差异：
    - "HDR DoVi" 不再原样写入，也不再要求 "HDR" 出现在 "DoVi" 之前；
    - 拆出每个可识别特效，输出互不依赖顺序的或关系正则；
    - 支持杜比视界、HDR10+、Atmos 等常见别名；
    - 已是显式正则的值原样保留，重复调用幂等。

    :param value: 资源特效字符串（如 "HDR DoVi"）或配置值（如 "杜比视界"）
    :return: 可直接写入订阅 effect 的正则字符串；空值返回 None
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    pure = text.casefold()
    if pure in {"dolby", "杜比"}:
        return _EFFECT_GROUPS["vision"]

    # 显式正则（包含正则结构符号）保持原样
    if any(ch in _REGEX_META_CHARS for ch in text):
        return text

    found = set()
    for key, pattern in _EFFECT_ALIASES:
        if pattern.search(text):
            found.add(key)

    if found:
        ordered = [key for key in _EFFECT_GROUPS if key in found]
        return _join_or(_EFFECT_GROUPS[key] for key in ordered)

    # 未知特效：按空白/标点拆词，生成带词边界的或关系正则
    tokens = [t for t in re.split(r"[\s,，/;；、]+", text) if t]
    parts = []
    for token in tokens:
        escaped = re.escape(token)
        if re.fullmatch(r"[A-Za-z0-9._-]+", token):
            parts.append(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])")
        else:
            parts.append(escaped)
    return _join_or(parts)


def detect_effect_pattern(text: Optional[str]) -> Optional[str]:
    """
    仅扫描文本中的特效别名并生成正则（用于 meta_info 缺失时从标题兜底）。

    与 build_effect_pattern 不同，不会把整段标题当作显式正则返回。
    """
    if not text:
        return None
    value = str(text)
    found = set()
    for key, pattern in _EFFECT_ALIASES:
        if pattern.search(value):
            found.add(key)
    if not found:
        return None
    ordered = [key for key in _EFFECT_GROUPS if key in found]
    return _join_or(_EFFECT_GROUPS[key] for key in ordered)


# ---------------------------------------------------------------------------
# 分辨率与质量
# ---------------------------------------------------------------------------

_RESOLUTION_RULES: List[Tuple[re.Pattern, str]] = [
    (re.compile(
        r"2160[pi]?|(?<![A-Za-z0-9])4K(?![A-Za-z0-9])|x2160|3840\s*[x×]\s*2160",
        re.IGNORECASE,
    ), "4K|2160p|x2160"),
    (re.compile(
        r"1080[pi]?|x1080|1920\s*[x×]\s*1080",
        re.IGNORECASE,
    ), "1080[pi]|x1080"),
    (re.compile(
        r"720[pi]?|x720|1280\s*[x×]\s*720",
        re.IGNORECASE,
    ), "720[pi]|x720"),
]

_BLURAY_ORIGINAL_PATTERN = r"Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC|MiniBD"


def build_resolution_pattern(value: Optional[str]) -> Optional[str]:
    """
    把分辨率字符串转换为订阅 resolution 正则。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for pattern, result in _RESOLUTION_RULES:
        if pattern.search(text):
            return result
    return text


_QUALITY_ALIASES: Dict[str, str] = {
    "蓝光原盘": _BLURAY_ORIGINAL_PATTERN,
    "藍光原盤": _BLURAY_ORIGINAL_PATTERN,
    "blu-ray original": _BLURAY_ORIGINAL_PATTERN,
    "bluray original": _BLURAY_ORIGINAL_PATTERN,
    "remux": "Remux",
    "bluray": r"Blu-?Ray",
    "blu-ray": r"Blu-?Ray",
    "uhd": "UHD|UltraHD",
    "web-dl": r"WEB-?DL|WEB-?RIP",
    "webdl": r"WEB-?DL|WEB-?RIP",
    "hdtv": "HDTV",
    "h265": r"[Hx].?265|HEVC",
    "h.265": r"[Hx].?265|HEVC",
    "hevc": r"[Hx].?265|HEVC",
    "h264": r"[Hx].?264|AVC",
    "h.264": r"[Hx].?264|AVC",
    "avc": r"[Hx].?264|AVC",
}


def normalize_quality_value(value: Optional[str]) -> Optional[str]:
    """
    规范化二级分类配置里手写的质量值（短标签、别名或正则）。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    alias = _QUALITY_ALIASES.get(text.casefold())
    if alias:
        return alias
    if any(ch in _REGEX_META_CHARS for ch in text):
        return text
    built = build_quality_pattern(resource_type=text)
    return built or text


def build_quality_pattern(
    resource_type: Optional[str] = None,
    video_encode: Optional[str] = None,
) -> Optional[str]:
    """
    根据资源类型与视频编码生成订阅 quality 正则。

    保持原插件既有优先级（蓝光原盘组合 > Remux > BluRay > UHD > 编码 >
    WEB-DL > HDTV），同时修复原实现中蓝光原盘组合条件只看
    resource_type 而忽略 video_encode 的问题。
    """
    rt = str(resource_type or "").strip()
    ve = str(video_encode or "").strip()
    combined = f"{rt} {ve}".strip()
    if not combined:
        return None

    if re.search(r"MiniBD|Blu-?Ray.+VC-?1|Blu-?Ray.+AVC|UHD.+blu-?ray.+HEVC", combined, re.IGNORECASE):
        return _BLURAY_ORIGINAL_PATTERN
    if re.search(r"Remux", rt or combined, re.IGNORECASE):
        return "Remux"
    if re.search(r"Blu-?Ray", rt, re.IGNORECASE):
        return r"Blu-?Ray"
    if re.search(r"UHD|UltraHD", rt, re.IGNORECASE):
        return "UHD|UltraHD"
    if re.search(r"[Hx].?265|HEVC", ve, re.IGNORECASE):
        return r"[Hx].?265|HEVC"
    if re.search(r"[Hx].?264|AVC", ve, re.IGNORECASE):
        return r"[Hx].?264|AVC"
    if re.search(r"WEB-?DL|WEB-?RIP", rt, re.IGNORECASE):
        return r"WEB-?DL|WEB-?RIP"
    if re.search(r"HDTV", rt, re.IGNORECASE):
        return "HDTV"
    if re.search(r"[Hx].?265|HEVC", rt, re.IGNORECASE):
        return r"[Hx].?265|HEVC"
    if re.search(r"[Hx].?264|AVC", rt, re.IGNORECASE):
        return r"[Hx].?264|AVC"
    return None


# ---------------------------------------------------------------------------
# 制作组
# ---------------------------------------------------------------------------

_GROUP_DENY = {
    "dl", "ray", "rip", "web", "webdl", "remux", "hdtv", "x264", "x265",
    "h264", "h265", "hevc", "avc", "2160p", "1080p", "720p", "4k",
}


def extract_release_group(title: Optional[str]) -> Optional[str]:
    """
    从种子标题末尾兜底提取制作组（如 ...H.265-CHDWEB -> CHDWEB）。

    自动排除 WEB-DL / Blu-Ray 等被误拆出来的 "DL" / "Ray"。
    """
    if not title:
        return None
    text = str(title).strip()
    text = re.sub(r"\.(mkv|mp4|avi|ts|m2ts|iso|rmvb)$", "", text, flags=re.IGNORECASE)
    match = re.search(r"[-@]([A-Za-z0-9][A-Za-z0-9._-]{1,30})$", text)
    if not match:
        return None
    group = match.group(1).strip("._-")
    if not group or group.casefold() in _GROUP_DENY:
        return None
    if re.fullmatch(r"[Hx]\.?26[45]|HEVC|AVC", group, re.IGNORECASE):
        return None
    prefix = text[:match.start()].rstrip(" ._-").casefold()
    if group.casefold() in {"dl", "ray"} and prefix.endswith(("web", "blu", "hd")):
        return None
    if not re.search(r"[A-Za-z]", group):
        return None
    return group


def build_group_pattern(group: Optional[str]) -> Optional[str]:
    """
    为制作组生成带非字母数字边界的 include 正则。
    """
    if not group:
        return None
    text = str(group).strip()
    if not text:
        return None
    return rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])"


def combine_and(patterns: Iterable[Optional[str]]) -> Optional[str]:
    """
    将多个必须同时满足的正则组合为环视 AND 表达式。

    例如制作组 CHDWEB 与 Web 源规则 NF 同时命中时生成：
    (?=[\\s\\S]*(?:CHDWEB))(?=[\\s\\S]*(?:NF))
    结果不依赖两个特征在标题中的先后顺序。
    """
    items: List[str] = []
    for pattern in patterns:
        if pattern and str(pattern).strip():
            text = str(pattern).strip()
            if text not in items:
                items.append(text)
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    return "".join(rf"(?=[\s\S]*(?:{item}))" for item in items)


# ---------------------------------------------------------------------------
# 规则文件解析
# ---------------------------------------------------------------------------

def parse_regex_lines(text: Optional[str]) -> Tuple[List[str], List[str]]:
    """
    解析多行正则规则（标签匹配 / 标题匹配）。
    """
    rules: List[str] = []
    errors: List[str] = []
    if not text:
        return rules, errors
    for raw in str(text).splitlines():
        rule = raw.strip()
        if not rule or rule.startswith("#"):
            continue
        try:
            re.compile(rule)
        except re.error as exc:
            errors.append(f"{rule}: {exc}")
            continue
        if rule not in rules:
            rules.append(rule)
    return rules, errors


def parse_web_source_rules(text: Optional[str]) -> Tuple[Dict[str, str], List[str]]:
    """
    解析 Web 源规则（每行 web_source:include正则）。
    """
    rules: Dict[str, str] = {}
    errors: List[str] = []
    if not text:
        return rules, errors
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            errors.append(f"缺少冒号: {line}")
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if not key or not value:
            errors.append(f"配置不完整: {line}")
            continue
        try:
            re.compile(value)
        except re.error as exc:
            errors.append(f"{key}: {exc}")
            continue
        rules[key] = value
    return rules, errors


def parse_category_confs(
    text: Optional[str],
    active_sites: Optional[List[Any]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """
    解析二级分类自定义填充配置。

    每行一个规则，字段以 # 分隔，冒号后为值：
    category:日番#include:...RLWeb|ADWeb.#sites:观众,红叶PT#savepath:...
    """
    confs: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    if not text:
        return confs, errors

    site_lookup: Dict[str, int] = {}
    for site in active_sites or []:
        site_id = getattr(site, "id", None)
        site_name = getattr(site, "name", None)
        if site_id is None or not site_name:
            continue
        site_lookup[str(site_name).strip().casefold()] = site_id
        site_lookup[str(site_id)] = site_id

    for raw in str(text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields: Dict[str, str] = {}
        for segment in line.split("#"):
            if ":" not in segment:
                continue
            key, value = segment.split(":", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                fields[key] = value
        category_value = fields.get("category")
        if not category_value:
            errors.append(f"缺少 category: {line}")
            continue

        sites: List[int] = []
        for site_name in fields.get("sites", "").split(","):
            name = site_name.strip()
            if not name:
                continue
            site_id = site_lookup.get(name.casefold())
            if site_id is None:
                errors.append(f"未找到站点: {name}")
                continue
            if site_id not in sites:
                sites.append(site_id)

        filter_groups = [
            item.strip() for item in fields.get("filter_groups", "").split(",")
            if item.strip()
        ]

        base_conf: Dict[str, Any] = {
            "resolution": fields.get("resolution"),
            "quality": fields.get("quality"),
            "effect": fields.get("effect"),
            "include": fields.get("include"),
            "exclude": fields.get("exclude"),
            "savepath": fields.get("savepath"),
            "sites": sites,
            "filter_groups": filter_groups,
        }
        for category in category_value.split(","):
            name = category.strip()
            if name:
                confs[name] = dict(base_conf, sites=list(sites), filter_groups=list(filter_groups))
    return confs, errors


# ---------------------------------------------------------------------------
# 标签 / 标题 / Web 源匹配
# ---------------------------------------------------------------------------

def _safe_search(pattern: str, text: Optional[str]) -> bool:
    if not text:
        return False
    try:
        return bool(re.search(pattern, str(text), re.IGNORECASE))
    except re.error:
        return False


def labels_to_string(labels: Any) -> str:
    """
    把种子标签统一转成空格拼接的字符串。
    """
    if not labels:
        return ""
    if isinstance(labels, (list, tuple, set)):
        return " ".join(str(item) for item in labels if item)
    return str(labels)


def match_include_rule(
    labels: Any,
    title: Optional[str],
    description: Optional[str],
    web_source: Optional[str],
    label_rules: Optional[List[str]] = None,
    title_rules: Optional[List[str]] = None,
    web_rules: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    按「标签匹配 > 标题匹配 > Web 源规则」的优先级返回命中的 include 规则。

    :return: (include 正则或 None, 命中来源说明或 None)
    """
    labels_str = labels_to_string(labels)

    if label_rules and labels_str:
        for rule in label_rules:
            if _safe_search(rule, labels_str):
                return rule, "标签匹配"

    if title_rules:
        for rule in title_rules:
            if _safe_search(rule, title) or _safe_search(rule, description):
                return rule, "标题匹配"

    if web_rules and web_source:
        rule = web_rules.get(str(web_source))
        if rule is None:
            for key, value in web_rules.items():
                if str(key).casefold() == str(web_source).casefold():
                    rule = value
                    break
        if rule:
            return rule, "Web源规则"

    return None, None
