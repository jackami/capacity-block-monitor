"""Dashboard API handler 路由、标识位读写、错误处理。"""
import json

import pytest

from conftest import CONFIG_TABLE, REGION, make_block, set_flag


def _event(method, path, body=None, path_params=None):
    return {
        "requestContext": {"http": {"method": method, "path": path}},
        "rawPath": path,
        "pathParameters": path_params or {},
        "body": json.dumps(body) if body is not None else None,
    }


# ---------- 标识位写入 / 读取 ----------

def test_put_then_flag_persists(api):
    resp = api.handler(_event("PUT", "/api/flags/cr-xyz", {"auto_renew": True},
                              {"id": "cr-xyz"}), None)
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["auto_renew"] is True

    resp = api.handler(_event("GET", "/api/flags"), None)
    assert json.loads(resp["body"])["flags"]["cr-xyz"] is True


def test_put_false_persists(api):
    api.handler(_event("PUT", "/api/flags/cr-f", {"auto_renew": False}, {"id": "cr-f"}), None)
    flags = json.loads(api.handler(_event("GET", "/api/flags"), None)["body"])["flags"]
    assert flags["cr-f"] is False


def test_put_overwrites_existing(api):
    api.handler(_event("PUT", "/api/flags/cr-o", {"auto_renew": True}, {"id": "cr-o"}), None)
    api.handler(_event("PUT", "/api/flags/cr-o", {"auto_renew": False}, {"id": "cr-o"}), None)
    flags = json.loads(api.handler(_event("GET", "/api/flags"), None)["body"])["flags"]
    assert flags["cr-o"] is False


def test_put_writes_updated_at(api):
    api.handler(_event("PUT", "/api/flags/cr-ts", {"auto_renew": True}, {"id": "cr-ts"}), None)
    import boto3
    item = boto3.resource("dynamodb", region_name=REGION).Table(CONFIG_TABLE).get_item(
        Key={"reservation_id": "cr-ts"}
    )["Item"]
    assert "updated_at" in item


@pytest.mark.parametrize("truthy", [True, 1, "yes", "true"])
def test_put_coerces_truthy_to_bool(api, truthy):
    """非布尔但 truthy 的值应被 bool() 归一为 True。"""
    resp = api.handler(_event("PUT", "/api/flags/cr-c", {"auto_renew": truthy},
                              {"id": "cr-c"}), None)
    assert json.loads(resp["body"])["auto_renew"] is True


# ---------- 删除 ----------

def test_delete_flag(api):
    api.handler(_event("PUT", "/api/flags/cr-del", {"auto_renew": True}, {"id": "cr-del"}), None)
    resp = api.handler(_event("DELETE", "/api/flags/cr-del", path_params={"id": "cr-del"}), None)
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["deleted"] is True

    flags = json.loads(api.handler(_event("GET", "/api/flags"), None)["body"])["flags"]
    assert "cr-del" not in flags


def test_delete_nonexistent_is_ok(api):
    """删除不存在的标识位不报错（DynamoDB delete 幂等）。"""
    resp = api.handler(_event("DELETE", "/api/flags/cr-ghost", path_params={"id": "cr-ghost"}), None)
    assert resp["statusCode"] == 200


# ---------- 校验与错误处理 ----------

def test_put_requires_auto_renew_field(api):
    resp = api.handler(_event("PUT", "/api/flags/cr-x", {}, {"id": "cr-x"}), None)
    assert resp["statusCode"] == 400
    assert "auto_renew" in json.loads(resp["body"])["error"]


def test_put_empty_body(api):
    resp = api.handler(_event("PUT", "/api/flags/cr-x", path_params={"id": "cr-x"}), None)
    assert resp["statusCode"] == 400


def test_put_invalid_json_returns_500(api):
    """畸形 JSON body 被 try/except 兜底为 500。"""
    ev = _event("PUT", "/api/flags/cr-x", path_params={"id": "cr-x"})
    ev["body"] = "{not json"
    resp = api.handler(ev, None)
    assert resp["statusCode"] == 500


def test_missing_reservation_id(api):
    """路径有 /api/flags/ 但 id 为空。"""
    ev = _event("PUT", "/api/flags/", {"auto_renew": True})
    resp = api.handler(ev, None)
    assert resp["statusCode"] == 400


def test_unknown_route_404(api):
    resp = api.handler(_event("GET", "/api/nope"), None)
    assert resp["statusCode"] == 404


def test_options_preflight(api):
    resp = api.handler(_event("OPTIONS", "/api/flags/cr-x", path_params={"id": "cr-x"}), None)
    assert resp["statusCode"] == 200


def test_response_has_json_content_type(api):
    resp = api.handler(_event("GET", "/api/flags"), None)
    assert resp["headers"]["Content-Type"] == "application/json"


# ---------- 路径参数兼容 ----------

def test_falls_back_to_path_parsing_without_pathparams(api):
    """无 pathParameters 时从 rawPath 解析 id（Function URL 形态）。"""
    ev = _event("PUT", "/api/flags/cr-fromp", {"auto_renew": True})
    ev["pathParameters"] = {}
    resp = api.handler(ev, None)
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["reservation_id"] == "cr-fromp"


def test_v1_event_shape(api):
    """API Gateway v1 (httpMethod/path) 形态也能路由。"""
    ev = {"httpMethod": "GET", "path": "/api/flags", "requestContext": {}}
    resp = api.handler(ev, None)
    assert resp["statusCode"] == 200


# ---------- list_blocks 合并标识位 ----------

def test_list_blocks_merges_flags(api, monkeypatch):
    """list_blocks 应把表中的标识位合并进 EC2 返回的 CB 列表。"""
    set_flag(CONFIG_TABLE, "cr-1", True)
    # mock EC2 describe（moto 不支持 capacity-block 过滤的稳定返回）
    monkeypatch.setattr(api.ec2, "describe_capacity_reservations",
                        lambda **kw: {"CapacityReservations": [
                            make_block("cr-1", days=3),    # 已配置 + 即将到期
                            make_block("cr-2", days=30),   # 未配置
                        ]})
    resp = api.handler(_event("GET", "/api/blocks"), None)
    body = json.loads(resp["body"])
    assert body["renew_before_days"] == 7
    by_id = {b["reservation_id"]: b for b in body["blocks"]}

    assert by_id["cr-1"]["auto_renew"] is True
    assert by_id["cr-1"]["flag_source"] == "dashboard"
    assert by_id["cr-1"]["expiring_soon"] is True

    assert by_id["cr-2"]["auto_renew"] is False       # DEFAULT_RENEW=false
    assert by_id["cr-2"]["flag_source"] == "default"
    assert by_id["cr-2"]["expiring_soon"] is False


def test_list_blocks_empty(api, monkeypatch):
    monkeypatch.setattr(api.ec2, "describe_capacity_reservations",
                        lambda **kw: {"CapacityReservations": []})
    resp = api.handler(_event("GET", "/api/blocks"), None)
    assert json.loads(resp["body"])["blocks"] == []
