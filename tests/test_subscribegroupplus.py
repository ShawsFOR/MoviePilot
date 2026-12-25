"""离线回归：订阅规则自动填充优化版（特效/制作组/规则匹配/二级分类/配置导入）。"""
import json
import os
import re
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import stubs
stubs.install()

from app.db.oper.site import SiteOper
from app.plugins.subscribegroupplus import SubscribeGroupPlus
from app.plugins.subscribegroupplus import rules

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


# ------------------------------------------------------------------ fakes

class FakeSubscribeOper:
    def __init__(self, subscribes=None):
        self.subscribes = {s.id: s for s in (subscribes or [])}
        self.updates = []
        self.get_calls = []

    def get(self, sid):
        self.get_calls.append(sid)
        return self.subscribes.get(sid)

    def update(self, sid, payload):
        payload = dict(payload)
        self.updates.append((sid, payload))
        sub = self.subscribes.get(sid)
        if sub is not None:
            for key, value in payload.items():
                setattr(sub, key, value)
        return sub

    def list_by_media_identity(self, media_source=None, media_id=None, **kwargs):
        return [
            s for s in self.subscribes.values()
            if str(getattr(s, "media_source", "")) == str(media_source)
            and str(getattr(s, "media_id", "")) == str(media_id)
        ]


class FakeDownloadHistoryOper:
    def __init__(self, items=None):
        self.items = dict(items or {})

    def get_by_hash(self, download_hash):
        return self.items.get(download_hash)


class FakeSystemConfig:
    def __init__(self, rss_sites=None):
        self.rss_sites = rss_sites or []
        self.calls = []

    def get(self, key):
        self.calls.append(key)
        return self.rss_sites


class FakeChain:
    def __init__(self, category="欧美剧"):
        self.category = category
        self.calls = []

    def recognize_media(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(category=self.category)


def make_plugin(config=None, subscribes=None, histories=None, rss_sites=None):
    p = SubscribeGroupPlus()
    p.init_plugin(config or {})
    p._subscribeoper = FakeSubscribeOper(subscribes or [])
    p._downloadhistoryoper = FakeDownloadHistoryOper(histories or {})
    p.systemconfig = FakeSystemConfig(rss_sites if rss_sites is not None else [18])
    p.chain = FakeChain("欧美剧")
    return p


def make_subscribe(sid=1, name="哈利·波特", year="2026", media_id="224377", **kw):
    base = {
        "id": sid, "name": name, "year": year, "type": "电视剧", "season": 1,
        "media_source": "themoviedb", "media_id": media_id,
        "resolution": None, "quality": None, "effect": None,
        "include": None, "exclude": None, "sites": [], "save_path": None,
        "filter_groups": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def make_download_event(
    title="Harry Potter and the Philosophers Stone S01 2160p HBOMax WEB-DL DDP.5.1 Atmos DoVi HDR H.265-CHDWEB",
    hash_value="h1",
    labels=None,
    site=18,
    resource_pix="2160p",
    resource_type="WEB-DL",
    video_encode="H.265",
    resource_effect="HDR DoVi",
    resource_team="CHDWEB",
    web_source="HBOMax",
    description="",
):
    torrent = SimpleNamespace(title=title, description=description,
                              labels=labels if labels is not None else ["HDR", "DoVi"], site=site)
    meta = SimpleNamespace(resource_pix=resource_pix, resource_type=resource_type,
                           video_encode=video_encode, resource_effect=resource_effect,
                           resource_team=resource_team, web_source=web_source)
    context = SimpleNamespace(torrent_info=torrent, meta_info=meta,
                              media_info=SimpleNamespace(category="欧美剧"))
    return SimpleNamespace(event_data={"hash": hash_value, "context": context})


def make_download_history(title, seasons="S01", media_id="224377", hash_value="h1"):
    return SimpleNamespace(
        hash=hash_value, title=title, type="电视剧", seasons=seasons,
        media_source="themoviedb", media_id=media_id,
    )


# ------------------------------------------------------------------ 规则纯函数

def test_effect_builder():
    print("\n[特效正则]")
    pattern = rules.build_effect_pattern("HDR DoVi")
    check("复合标签不再原样输出", pattern != "HDR DoVi", pattern)
    check("已下载同版标题可匹配", re.search(pattern, "S01 2160p WEB-DL DoVi HDR H.265-CHDWEB", re.I))
    check("HDR DoVi 顺序可匹配", re.search(pattern, "S01E03 2160p HDR DoVi CHDWEB", re.I))
    check("DV HDR10+ 可匹配", re.search(pattern, "S01E04 2160p DV HDR10+ CHDWEB", re.I))
    check("Dolby Vision 可匹配", re.search(pattern, "S01E05 Dolby Vision HDR CHDWEB", re.I))
    check("纯 HDR 可匹配", re.search(pattern, "S01E06 2160p HDR CHDWEB", re.I))
    check("SDR 版被拒绝", not re.search(pattern, "S01E07 2160p WEB-DL H.264-SDR", re.I))
    check("HDRip 不误命中", not re.search(pattern, "Movie 2024 HDRip XviD", re.I))
    check("DVD 不误命中", not re.search(pattern, "Movie 2024 DVD", re.I))

    vision_only = rules.build_effect_pattern("杜比视界")
    check("杜比视界匹配 DoVi", re.search(vision_only, "Movie DoVi", re.I))
    check("杜比视界匹配 DV", re.search(vision_only, "Movie 2160p DV", re.I))
    check("杜比视界匹配 Dolby Vision", re.search(vision_only, "Movie Dolby Vision", re.I))
    check("杜比视界不匹配纯 HDR", not re.search(vision_only, "Movie HDR", re.I))
    check("DV 不误命中 DVD", not re.search(vision_only, "Movie DVD", re.I))

    hdr10 = rules.build_effect_pattern("HDR10+")
    check("HDR10+ 可匹配 HDR10+", re.search(hdr10, "Movie HDR10+", re.I))
    check("HDR10+ 可匹配 HDR", re.search(hdr10, "Movie HDR", re.I))
    check("HDR10+ 不匹配 SDR", not re.search(hdr10, "Movie SDR", re.I))

    check("特效构建幂等", rules.build_effect_pattern(pattern) == pattern)
    custom = r"(?=.*(?:DoVi))(?=.*(?:HDR))"
    check("显式正则原样保留", rules.build_effect_pattern(custom) == custom)
    check("空值返回 None", rules.build_effect_pattern("") is None)

    detected = rules.detect_effect_pattern("Harry Potter S01 2160p DoVi HDR H.265-CHDWEB")
    check("标题兜底识别 HDR+DoVi", detected and re.search(detected, "S01E03 DV HDR10+", re.I))


def test_resolution_quality_builders():
    print("\n[分辨率与质量]")
    check("2160p -> 4K", rules.build_resolution_pattern("2160p") == "4K|2160p|x2160")
    check("4K -> 4K", rules.build_resolution_pattern("4K") == "4K|2160p|x2160")
    check("1080p -> 1080", rules.build_resolution_pattern("1080p") == "1080[pi]|x1080")
    check("720p -> 720", rules.build_resolution_pattern("720p") == "720[pi]|x720")

    check("WEB-DL + H.265", rules.build_quality_pattern("WEB-DL", "H.265") == r"[Hx].?265|HEVC")
    check("WEB-DL + H.264", rules.build_quality_pattern("WEB-DL", "H.264") == r"[Hx].?264|AVC")
    check("BluRay 原盘组合", rules.build_quality_pattern("BluRay", "VC-1") == rules._BLURAY_ORIGINAL_PATTERN)
    check("Remux 优先", rules.build_quality_pattern("Remux", "HEVC") == "Remux")
    check("BluRay 无编码", rules.build_quality_pattern("BluRay", None) == r"Blu-?Ray")
    check("HDTV", rules.build_quality_pattern("HDTV", None) == "HDTV")
    check("分类配置 WEB-DL 标签", rules.normalize_quality_value("WEB-DL") == r"WEB-?DL|WEB-?RIP")
    check("分类配置 蓝光原盘", rules.normalize_quality_value("蓝光原盘") == rules._BLURAY_ORIGINAL_PATTERN)
    check("分类配置 自定义正则保留", rules.normalize_quality_value(r"WEB-?DL|HEVC") == r"WEB-?DL|HEVC")


def test_group_and_combine():
    print("\n[制作组与组合]")
    title = "Harry Potter and the Philosophers Stone S01 2160p HBOMax WEB-DL DDP.5.1 Atmos DoVi HDR H.265-CHDWEB"
    check("从标题提取制作组", rules.extract_release_group(title) == "CHDWEB")
    check("WEB-DL 不误判为制作组", rules.extract_release_group("Movie.2024.1080p.WEB-DL") is None)
    check("Blu-Ray 不误判为制作组", rules.extract_release_group("Movie.2024.1080p.Blu-Ray") is None)
    check("带扩展名提取制作组", rules.extract_release_group("Movie.2024.1080p-GROUP.mkv") == "GROUP")

    gp = rules.build_group_pattern("CHDWEB")
    check("制作组边界匹配", bool(re.search(gp, "H.265-CHDWEB", re.I)))
    check("制作组不误命中前缀", not re.search(gp, "XCHDWEB", re.I))
    check("制作组不误命中后缀", not re.search(gp, "CHDWEBX", re.I))
    check("include 不含 HDR 组合", "HDR" not in gp)

    combined = rules.combine_and([gp, r".*NF.*"])
    check("环视 AND 正序匹配", bool(re.search(combined, "CHDWEB Netflix NF", re.I)))
    check("环视 AND 逆序匹配", bool(re.search(combined, "NF ... CHDWEB", re.I)))
    check("环视 AND 缺一不可(缺规则)", not re.search(combined, "CHDWEB only", re.I))
    check("环视 AND 缺一不可(缺制作组)", not re.search(combined, "Netflix NF only", re.I))
    check("单一规则不加环视", rules.combine_and([gp, None, ""]) == gp)


def test_parsers_and_matcher():
    print("\n[配置解析与规则匹配]")
    parsed, errors = rules.parse_regex_lines("中配\n坏规则[ \n# 注释\n国粤双语")
    check("合法规则收集", parsed == ["中配", "国粤双语"], parsed)
    check("非法规则报错", len(errors) == 1, errors)

    web_rules, errors = rules.parse_web_source_rules("Netflix:.*NF.*\nKKTV:KKTV\n无冒号\nHBO:")
    check("Web 源规则解析", web_rules == {"Netflix": ".*NF.*", "KKTV": "KKTV"}, web_rules)
    check("Web 源错误提示", len(errors) == 2, errors)

    active_sites = [SimpleNamespace(id=18, name="彩虹岛"), SimpleNamespace(id=2, name="观众")]
    confs, errors = rules.parse_category_confs(
        "category:日番,国漫#include:.*(CR.*简繁|简繁英).RLWeb|ADWeb.#sites:彩虹岛#filter_groups:动画,卡通\n"
        "category:欧美剧#resolution:2160p#effect:HDR DoVi#sites:不存在,观众#savepath:/media/{name}",
        active_sites,
    )
    check("多分类展开", set(confs.keys()) == {"日番", "国漫", "欧美剧"}, list(confs.keys()))
    check("分类 include 原样", confs["日番"]["include"] == ".*(CR.*简繁|简繁英).RLWeb|ADWeb.")
    check("站点名称转 ID", confs["日番"]["sites"] == [18], confs["日番"]["sites"])
    check("filter_groups 拆分", confs["日番"]["filter_groups"] == ["动画", "卡通"])
    check("未知站点提示", any("不存在" in e for e in errors), errors)
    check("多分类共用配置互不影响", confs["日番"]["sites"] == confs["国漫"]["sites"]
          and confs["日番"]["sites"] is not confs["国漫"]["sites"])
    check("欧美剧字段解析", confs["欧美剧"]["resolution"] == "2160p"
          and confs["欧美剧"]["effect"] == "HDR DoVi"
          and confs["欧美剧"]["sites"] == [2]
          and confs["欧美剧"]["savepath"] == "/media/{name}")

    rule, source = rules.match_include_rule(
        labels=["中配"], title="国粤双语", description="", web_source="Netflix",
        label_rules=["中配"], title_rules=["国粤双语"], web_rules={"Netflix": ".*NF.*"},
    )
    check("标签优先", (rule, source) == ("中配", "标签匹配"), (rule, source))

    rule, source = rules.match_include_rule(
        labels=[], title="其他", description="国粤双语", web_source="Netflix",
        label_rules=["中配"], title_rules=["国粤双语"], web_rules={"Netflix": ".*NF.*"},
    )
    check("标题匹配 description", (rule, source) == ("国粤双语", "标题匹配"), (rule, source))

    rule, source = rules.match_include_rule(
        labels=[], title="其他", description="", web_source="Netflix",
        label_rules=["中配"], title_rules=["国粤双语"], web_rules={"Netflix": ".*NF.*"},
    )
    check("Web 源兜底", (rule, source) == (".*NF.*", "Web源规则"), (rule, source))

    rule, source = rules.match_include_rule(
        labels=[], title="其他", description="", web_source="其他站",
        label_rules=["中配"], title_rules=["国粤双语"], web_rules={"Netflix": ".*NF.*"},
    )
    check("无命中返回空", (rule, source) == (None, None), (rule, source))


# ------------------------------------------------------------------ 插件集成

def test_download_fill_fixes():
    print("\n[下载填充：特效与制作组]")
    sub = make_subscribe()
    p = make_plugin(
        config={
            "enabled": True,
            "category": False,
            "update_details": ["资源质量", "分辨率", "特效", "制作组", "站点"],
        },
        subscribes=[sub],
        histories={"h1": make_download_history(
            "Harry Potter and the Philosophers Stone S01 2160p HBOMax WEB-DL DDP.5.1 Atmos DoVi HDR H.265-CHDWEB"
        )},
    )
    event = make_download_event()
    p.download_notice(event)
    check("填充执行一次", len(p._subscribeoper.updates) == 1, p._subscribeoper.updates)
    payload = p._subscribeoper.updates[0][1]
    actual_title = "Harry Potter and the Philosophers Stone S01 2160p HBOMax WEB-DL DDP.5.1 Atmos DoVi HDR H.265-CHDWEB"
    check("分辨率填充", payload.get("resolution") == "4K|2160p|x2160", payload.get("resolution"))
    check("质量填充", payload.get("quality") == r"[Hx].?265|HEVC", payload.get("quality"))
    effect = payload.get("effect", "")
    check("特效不是旧版原样 HDR DoVi", effect != "HDR DoVi", effect)
    check("旧版 HDR DoVi 确实无法匹配同版", not re.search("HDR DoVi", actual_title, re.I))
    check("新特效正则匹配已下载同版", bool(re.search(effect, actual_title, re.I)), effect)
    check("新特效正则匹配后续 DV HDR10+", bool(re.search(
        effect, "Harry Potter S01E03 2160p WEB-DL DV HDR10+ H.265-CHDWEB", re.I)))
    check("新特效正则拒绝 SDR 版", not re.search(
        effect, "Harry Potter S01E04 2160p WEB-DL H.264-SDR", re.I))
    include = payload.get("include", "")
    check("include 只约束制作组", include == r"(?<![A-Za-z0-9])CHDWEB(?![A-Za-z0-9])", include)
    check("include 不再包含特效 HDR", "HDR" not in include)
    check("include 匹配已下载同版", bool(re.search(include, actual_title, re.I)))
    check("站点填充", payload.get("sites") == [18], payload.get("sites"))

    history = p.get_data(key="history")
    check("历史记录写入", isinstance(history, list) and len(history) == 1, history)
    check("历史类型正确", history[0]["type"] == "种子下载自定义配置")
    check("历史内容可读", "CHDWEB" in history[0]["content"], history[0]["content"])

    # 重复事件：同一 hash 只处理一次
    p.download_notice(event)
    check("重复事件不重复填充", len(p._subscribeoper.updates) == 1)
    handles = p.get_data(key="history_handle") or []
    check("已处理记录按季写入", handles == ["电视剧:themoviedb:224377:S1"], handles)

    page = p.get_page()
    check("详情页包含订阅名", "哈利·波特" in json.dumps(page, ensure_ascii=False))
    check("详情页包含更新类型", "种子下载自定义配置" in json.dumps(page, ensure_ascii=False))


def test_download_fill_rule_match_and_overwrite():
    print("\n[下载填充：规则匹配/覆盖开关]")
    sub = make_subscribe(
        resolution="1080[pi]|x1080", quality="Remux", effect="OLD", include="OLD", sites=[5],
    )
    p = make_plugin(
        config={
            "enabled": True,
            "update_details": ["资源质量", "分辨率", "特效", "制作组", "站点"],
        },
        subscribes=[sub],
        histories={"h1": make_download_history("Harry Potter S01 2160p WEB-DL DoVi HDR H.265-CHDWEB")},
    )
    p.download_notice(make_download_event())
    check("默认不覆盖已有字段", len(p._subscribeoper.updates) == 0, p._subscribeoper.updates)

    p2 = make_plugin(
        config={
            "enabled": True,
            "overwrite": True,
            "update_details": ["资源质量", "分辨率", "特效", "制作组", "站点"],
        },
        subscribes=[sub],
        histories={"h1": make_download_history("Harry Potter S01 2160p WEB-DL DoVi HDR H.265-CHDWEB")},
    )
    p2.download_notice(make_download_event())
    check("覆盖开关生效", len(p2._subscribeoper.updates) == 1, p2._subscribeoper.updates)
    payload = p2._subscribeoper.updates[0][1]
    check("覆盖后特效已更新", payload.get("effect") not in (None, "OLD"))
    check("覆盖后 include 已更新", payload.get("include") == r"(?<![A-Za-z0-9])CHDWEB(?![A-Za-z0-9])")

    # 制作组 + Web 源规则同时启用：环视 AND，顺序无关
    sub3 = make_subscribe(media_id="300")
    p3 = make_plugin(
        config={
            "enabled": True,
            "update_details": ["制作组", "规则匹配"],
            "web_source_confs": "Netflix:.*NF.*",
        },
        subscribes=[sub3],
        histories={"h3": make_download_history(
            "Show S01 2160p Netflix NF DoVi HDR H.265-CHDWEB", media_id="300", hash_value="h3")},
    )
    p3.download_notice(make_download_event(
        hash_value="h3", title="Show S01 2160p Netflix NF DoVi HDR H.265-CHDWEB",
        web_source="Netflix", resource_team="CHDWEB",
    ))
    include3 = p3._subscribeoper.updates[0][1].get("include", "")
    check("制作组+规则匹配使用环视 AND", "(?=[\\s\\S]*(?:" in include3 and "CHDWEB" in include3 and "NF" in include3, include3)
    check("组合 include 顺序无关-正序", bool(re.search(include3, "CHDWEB Netflix NF", re.I)))
    check("组合 include 顺序无关-逆序", bool(re.search(include3, "NF ... CHDWEB", re.I)))
    check("组合 include 缺一不可", not re.search(include3, "CHDWEB only", re.I))

    # 标签 > 标题 > Web 源优先级
    sub4 = make_subscribe(media_id="400")
    p4 = make_plugin(
        config={
            "enabled": True,
            "update_details": ["规则匹配"],
            "label_confs": "中配",
            "title_confs": "国粤双语",
            "web_source_confs": "HBOMax:HBOMax",
        },
        subscribes=[sub4],
        histories={"h4": make_download_history("Show S01 2160p 中配 DoVi HDR CHDWEB", media_id="400", hash_value="h4")},
    )
    p4.download_notice(make_download_event(
        hash_value="h4", title="Show S01 2160p 中配 国粤双语 DoVi HDR CHDWEB",
        labels=["中配"], web_source="HBOMax",
    ))
    check("标签匹配优先于标题与 Web 源", p4._subscribeoper.updates[0][1].get("include") == "中配",
          p4._subscribeoper.updates[0][1])


def test_category_fill():
    print("\n[二级分类自定义填充]")
    SiteOper.active = [SimpleNamespace(id=18, name="彩虹岛"), SimpleNamespace(id=2, name="观众")]
    sub = make_subscribe(sid=2, name="哈利·波特", year="2026", media_id="224377")
    sub2 = make_subscribe(sid=3, name="某国漫", year="2024", media_id="99")
    p = make_plugin(
        config={
            "enabled": False,
            "category": True,
            "update_confs": (
                "category:欧美剧#resolution:2160p#quality:WEB-DL#effect:HDR DoVi#include:CHDWEB"
                "#exclude:CAM#sites:彩虹岛\n"
                "category:日番,国漫#resolution:1080p#effect:杜比视界#savepath:/media/动画/{name}"
            ),
        },
        subscribes=[sub, sub2],
    )
    p.chain = FakeChain("国漫")
    p.save_data(key="history_handle", value=[
        "电视剧:themoviedb:224377", "电视剧:themoviedb:224377:S1", "电视剧:themoviedb:888:S1",
    ])
    event = SimpleNamespace(event_data={
        "subscribe_id": 2,
        "mediainfo": {"category": "欧美剧", "type": "电视剧",
                      "media_source": "themoviedb", "media_id": "224377"},
    })
    p.subscribe_notice(event)
    payload = p._subscribeoper.updates[0][1] if p._subscribeoper.updates else {}
    check("分类填充 include", payload.get("include") == "CHDWEB", payload)
    check("分类填充 exclude", payload.get("exclude") == "CAM", payload)
    check("分类填充分辨率规范化", payload.get("resolution") == "4K|2160p|x2160", payload)
    check("分类填充质量规范化", payload.get("quality") == r"WEB-?DL|WEB-?RIP", payload)
    effect = payload.get("effect", "")
    check("分类填充特效不是旧版原样", effect != "HDR DoVi", effect)
    check("分类填充特效匹配 DV HDR10+", bool(re.search(effect, "E03 DV HDR10+", re.I)), effect)
    check("分类填充站点 ID", payload.get("sites") == [18], payload)
    remaining = p.get_data(key="history_handle") or []
    check("新增订阅只清除本媒体已处理记录",
          remaining == ["电视剧:themoviedb:888:S1"], remaining)
    history = p.get_data(key="history")
    check("分类填充历史类型", history and history[0]["type"] == "二级分类自定义配置 欧美剧", history)

    # 分类缺失时调用 recognize_media 兜底，并套用第二个分类配置
    event2 = SimpleNamespace(event_data={
        "subscribe_id": 3,
        "mediainfo": {"type": "电视剧", "media_source": "themoviedb", "media_id": "99"},
    })
    p.subscribe_notice(event2)
    check("分类缺失调用 recognize_media", len(p.chain.calls) == 1, p.chain.calls)
    check("第二个订阅已更新", len(p._subscribeoper.updates) == 2, p._subscribeoper.updates)
    payload2 = p._subscribeoper.updates[1][1]
    check("国漫分类分辨率", payload2.get("resolution") == "1080[pi]|x1080", payload2)
    effect2 = payload2.get("effect", "")
    check("国漫分类特效仅杜比视界", bool(re.search(effect2, "E01 DoVi", re.I))
          and not re.search(effect2, "E01 HDR only", re.I), effect2)
    check("保存路径占位符", payload2.get("save_path") == "/media/动画/某国漫 (2024)", payload2.get("save_path"))


def test_import_legacy():
    print("\n[原插件配置与历史导入]")
    p = SubscribeGroupPlus()
    p._plugin_configs = {
        "SubscribeGroup": {
            "enabled": True,
            "category": True,
            "debug": True,
            "update_details": ["资源质量", "分辨率", "特效", "制作组", "站点"],
            "update_confs": "category:欧美剧#effect:HDR DoVi",
            "web_source_confs": "Netflix:.*NF.*",
            "subtitle_confs": "国粤双语",
            "label_confs": "中配",
        }
    }
    p._data_store[("SubscribeGroup", "history")] = [{
        "name": "旧订阅", "type": "二级分类自定义配置 欧美剧",
        "content": '{"effect": "HDR DoVi"}', "time": "2026-12-20 10:00:00",
    }]
    p.init_plugin({"enabled": True, "category": True, "import_old": True})
    check("导入 update_details", p._update_details == ["资源质量", "分辨率", "特效", "制作组", "站点"])
    check("导入 update_confs", p._update_confs == "category:欧美剧#effect:HDR DoVi")
    check("导入 web_source_confs", p._web_source_confs == "Netflix:.*NF.*")
    check("兼容旧 subtitle_confs -> title_confs", p._title_confs == "国粤双语")
    check("导入 label_confs", p._label_confs == "中配")
    check("导入后解析分类配置", "欧美剧" in p._subscribe_confs, p._subscribe_confs)
    check("导入后清理 import_old 标志", p._last_config and p._last_config.get("import_old") is False)
    history = p.get_data(key="history") or []
    check("导入历史记录", len(history) == 1 and history[0]["name"] == "旧订阅", history)

    # 未开启导入时不受旧插件配置影响
    p2 = SubscribeGroupPlus()
    p2._plugin_configs = {"SubscribeGroup": {"update_details": ["站点"], "label_confs": "旧标签"}}
    p2.init_plugin({"enabled": False, "category": False, "update_details": ["特效"]})
    check("未开启导入不读取旧配置", p2._update_details == ["特效"] and p2._label_confs == "")


def test_form_and_page():
    print("\n[表单与详情页]")
    p = SubscribeGroupPlus()

    def collect_models(node, out):
        if isinstance(node, dict):
            props = node.get("props")
            if isinstance(props, dict) and props.get("model"):
                out.add(props["model"])
            for value in node.values():
                collect_models(value, out)
        elif isinstance(node, list):
            for item in node:
                collect_models(item, out)

    form, defaults = p.get_form()
    models = set()
    collect_models(form, models)
    for key in ("enabled", "category", "overwrite", "import_old", "debug", "clear",
                "clear_handle", "update_details", "update_confs", "web_source_confs",
                "title_confs", "label_confs"):
        check(f"表单包含 {key}", key in models)
    check("表单默认特效/制作组选项", "制作组" in defaults["update_details"] and "特效" in defaults["update_details"])
    check("get_api 返回空列表", p.get_api() == [])
    check("get_command 返回空列表", p.get_command() == [])
    check("初始状态关闭", p.get_state() is False)

    p2 = SubscribeGroupPlus()
    p2.init_plugin({"enabled": True})
    check("开启后状态为真", p2.get_state() is True)
    empty_page = p2.get_page()
    check("无历史显示暂无数据", "暂无数据" in json.dumps(empty_page, ensure_ascii=False))

    p2.save_data(key="history", value=[
        {"name": "旧记录", "type": "旧类型", "time": "2026-12-20 10:00:00",
         "content": json.dumps({"effect": "杜比视界"})},
        {"name": "新记录", "type": "新类型", "time": "2026-12-21 10:00:00",
         "content": {"include": "CHDWEB"}},
    ])
    page_json = json.dumps(p2.get_page(), ensure_ascii=False)
    check("详情页按时间倒序", page_json.index("新记录") < page_json.index("旧记录"))
    check("详情页解析旧 Unicode 历史", "杜比视界" in page_json, page_json)
    check("详情页展示字典内容", "CHDWEB" in page_json)

    # 事件数据缺失不抛异常
    try:
        p2.download_notice(None)
        p2.subscribe_notice(SimpleNamespace(event_data={}))
        check("异常事件安全返回", True)
    except Exception as exc:
        check("异常事件安全返回", False, str(exc))


def main():
    test_effect_builder()
    test_resolution_quality_builders()
    test_group_and_combine()
    test_parsers_and_matcher()
    test_download_fill_fixes()
    test_download_fill_rule_match_and_overwrite()
    test_category_fill()
    test_import_legacy()
    test_form_and_page()
    print(f"\n合计: PASS={PASS} FAIL={FAIL}")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
