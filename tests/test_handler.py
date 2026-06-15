"""monitor.handler 编排逻辑：何时续期、何时仅告警、续期失败处理。

EC2 的 describe/purchase 由 monkeypatch 模拟（moto 不支持 capacity-block API）。
DynamoDB（标识位表 / 审计表）走真实 moto。
"""
import boto3
import pytest

from conftest import CONFIG_TABLE, STATE_TABLE, REGION, make_block, set_flag


def _wire_ec2(monitor, monkeypatch, blocks, offering="cbo-1", purchased_id="cr-new"):
    """统一桩入 monitor 模块的 EC2 helper。"""
    monkeypatch.setattr(monitor, "get_active_blocks", lambda: blocks)
    monkeypatch.setattr(monitor, "find_offering",
                        lambda: ({"CapacityBlockOfferingId": offering} if offering else None))
    monkeypatch.setattr(monitor, "purchase",
                        lambda off: make_block(purchased_id, days=30))


def _audit_items():
    return boto3.resource("dynamodb", region_name=REGION).Table(STATE_TABLE).scan()["Items"]


# ---------- 无 Block ----------

def test_no_blocks_alerts(monitor, monkeypatch, notifications):
    sink = notifications(monitor)
    monkeypatch.setattr(monitor, "get_active_blocks", lambda: [])
    res = monitor.handler({}, None)
    assert res["status"] == "no_blocks"
    assert len(sink) == 1                       # 发了"无 Block"告警


# ---------- 未到期 ----------

def test_not_expiring_no_action(monitor, monkeypatch, notifications):
    sink = notifications(monitor)
    _wire_ec2(monitor, monkeypatch, [make_block("cr-1", days=30)])
    res = monitor.handler({}, None)
    assert res["status"] == "ok"
    assert res["expiring"] == 0
    assert sink == []                           # 充足，不告警


# ---------- 即将到期 + 标识位开 → 续期 ----------

def test_expiring_with_flag_on_renews(monitor, monkeypatch, notifications):
    sink = notifications(monitor)
    set_flag(CONFIG_TABLE, "cr-1", True)
    _wire_ec2(monitor, monkeypatch, [make_block("cr-1", days=3)], purchased_id="cr-renewed")
    res = monitor.handler({}, None)

    assert res["status"] == "processed"
    r = res["results"][0]
    assert r["action"] == "renewed"
    assert r["new_id"] == "cr-renewed"
    # 审计表写入了新预留
    audit = _audit_items()
    assert any(i["reservation_id"] == "cr-renewed" and i["renewed_from"] == "cr-1"
               for i in audit)
    # 发了成功通知
    assert any("成功" in s[0] for s in sink)


# ---------- 即将到期 + 标识位关 → 仅告警 ----------

def test_expiring_with_flag_off_alerts_only(monitor, monkeypatch, notifications):
    sink = notifications(monitor)
    set_flag(CONFIG_TABLE, "cr-1", False)
    purchase_called = []
    monkeypatch.setattr(monitor, "get_active_blocks", lambda: [make_block("cr-1", days=2)])
    monkeypatch.setattr(monitor, "find_offering", lambda: {"CapacityBlockOfferingId": "x"})
    monkeypatch.setattr(monitor, "purchase",
                        lambda off: purchase_called.append(off) or make_block("cr-x"))

    res = monitor.handler({}, None)
    r = res["results"][0]
    assert r["action"] == "alert_only"
    assert r["renew_flag"] is False
    assert purchase_called == []                # 绝不购买
    assert _audit_items() == []                 # 不写审计
    assert any("即将到期" in s[0] for s in sink)


# ---------- 即将到期 + 未配置标识位(默认关) → 仅告警 ----------

def test_expiring_unconfigured_default_off(monitor, monkeypatch, notifications):
    sink = notifications(monitor)
    _wire_ec2(monitor, monkeypatch, [make_block("cr-unconf", days=1)])
    res = monitor.handler({}, None)
    assert res["results"][0]["action"] == "alert_only"


# ---------- 全局开关关 → 即便标识位开也仅告警 ----------

def test_global_autorenew_off_overrides_flag(base_env, monkeypatch, notifications):
    import importlib
    from moto import mock_aws
    from conftest import _create_table
    base_env.setenv("AUTO_RENEW", "false")
    with mock_aws():
        _create_table(CONFIG_TABLE)
        _create_table(STATE_TABLE)
        import lambda_function as monitor
        importlib.reload(monitor)
        sink = notifications(monitor)
        set_flag(CONFIG_TABLE, "cr-1", True)    # 标识位开
        _wire_ec2(monitor, monkeypatch, [make_block("cr-1", days=2)])
        res = monitor.handler({}, None)
        assert res["results"][0]["action"] == "alert_only"
        assert any("全局 AUTO_RENEW 关闭" in s[1] for s in sink)


# ---------- 续期失败：无 offering ----------

def test_renew_no_offering_fails_gracefully(monitor, monkeypatch, notifications):
    sink = notifications(monitor)
    set_flag(CONFIG_TABLE, "cr-1", True)
    _wire_ec2(monitor, monkeypatch, [make_block("cr-1", days=2)], offering=None)
    res = monitor.handler({}, None)
    r = res["results"][0]
    assert r["action"] == "renew_failed"
    assert r["reason"] == "no_offering"
    assert _audit_items() == []
    assert any("失败" in s[0] for s in sink)


# ---------- 边界：剩余天数恰好等于阈值 ----------

def test_threshold_boundary_inclusive(monitor, monkeypatch, notifications):
    """RENEW_BEFORE_DAYS=7，剩余恰好 7 天应被纳入处理（<=）。"""
    notifications(monitor)
    set_flag(CONFIG_TABLE, "cr-bound", True)
    # days=8 → days_remaining 约为 7（因为 now 之后 8 天，整数差为 7）
    _wire_ec2(monitor, monkeypatch, [make_block("cr-bound", days=8)])
    res = monitor.handler({}, None)
    assert res["status"] == "processed"
    assert res["results"][0]["id"] == "cr-bound"


# ---------- 多 Block 混合 ----------

def test_mixed_blocks(monitor, monkeypatch, notifications):
    notifications(monitor)
    set_flag(CONFIG_TABLE, "cr-renew", True)
    set_flag(CONFIG_TABLE, "cr-hold", False)
    _wire_ec2(monitor, monkeypatch, [
        make_block("cr-renew", days=2),     # 续期
        make_block("cr-hold", days=2),      # 仅告警
        make_block("cr-future", days=60),   # 不处理
    ], purchased_id="cr-renew-new")
    res = monitor.handler({}, None)
    actions = {r["id"]: r["action"] for r in res["results"]}
    assert actions == {"cr-renew": "renewed", "cr-hold": "alert_only"}
    assert "cr-future" not in actions       # 未到期不进入 results
