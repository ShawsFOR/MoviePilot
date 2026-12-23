"""历史数据迁移测试：从原插件复制签到/登录历史，不覆盖已有数据。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import stubs  # noqa: E402
stubs.install()

from app.plugins.sitesignin import SiteSignIn  # noqa: E402

SRC = "AutoSignIn"


def make_plugin():
    p = SiteSignIn()
    p._data_store = {}
    return p


def seed_source(p, rows):
    """往原插件名下写入数据。"""
    for key, value in rows:
        p.save_data(key=key, value=value, plugin_id=SRC)


def test_migrate_basic():
    p = make_plugin()
    today = "12月22日"
    seed_source(p, [
        (today, [{"site": "Sunny", "type": "签到", "status": "签到成功", "success": True}]),
        ("签到-2026-12-22", {"do": [1], "results": {"1": {"success": True}}}),
        ("登录-2026-12-22", {"do": [2], "results": {}}),
        ("_random_schedule", {"plan": [1, 2]}),  # 非历史 key，应跳过
    ])
    moved = p._SiteSignIn__migrate_history(SRC)
    assert moved == 3, f"应迁移3条历史，实际{moved}"
    assert p.get_data(key=today) is not None, "明细未迁移"
    assert p.get_data(key="签到-2026-12-22") is not None, "签到汇总未迁移"
    assert p.get_data(key="登录-2026-12-22") is not None, "登录汇总未迁移"
    assert p.get_data(key="_random_schedule") is None, "非历史 key 不应迁移"
    print("  PASS 基本迁移 + 非历史key跳过")


def test_migrate_no_overwrite():
    p = make_plugin()
    today = "12月22日"
    existing = [{"site": "本插件已有", "type": "签到", "status": "签到成功", "success": True}]
    p.save_data(key=today, value=existing)  # 本插件已有
    seed_source(p, [(today, [{"site": "原插件", "status": "签到成功"}])])
    moved = p._SiteSignIn__migrate_history(SRC)
    assert moved == 0, f"已有数据不应覆盖，实际迁移{moved}"
    assert p.get_data(key=today) == existing, "本插件数据被覆盖"
    print("  PASS 不覆盖已有数据")


def test_migrate_self_and_empty():
    p = make_plugin()
    assert p._SiteSignIn__migrate_history("") == 0, "空源应返回0"
    assert p._SiteSignIn__migrate_history("SiteSignIn") == 0, "源=自身应返回0"
    print("  PASS 空源/自身跳过")


def test_migrate_key_patterns():
    p = make_plugin()
    seed_source(p, [
        ("1月5日", []),          # 单位数月日，合法
        ("12月31日", []),        # 双位数月日，合法
        ("签到-2026-01-05", {}),  # 合法
        ("登录-2026-01-05", {}),  # 合法
        ("2026-01-05", []),      # 裸日期，不合法
        ("签到-xxxx", {}),       # 非法汇总
        ("随便什么", {}),        # 非法
    ])
    moved = p._SiteSignIn__migrate_history(SRC)
    assert moved == 4, f"应迁移4条合法key，实际{moved}"
    print("  PASS key格式过滤")


if __name__ == "__main__":
    print("=== 历史数据迁移测试 ===")
    test_migrate_basic()
    test_migrate_no_overwrite()
    test_migrate_self_and_empty()
    test_migrate_key_patterns()
    print("\n结果：4 PASS / 0 FAIL")
