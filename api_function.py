"""
Dashboard API - Lambda Handler

部署形态: API Gateway HTTP API + Cognito JWT Authorizer (见 template.yaml)。
handler 同时兼容 API Gateway v2/v1 与 Function URL 事件结构，便于本地测试与回退。

提供已有 Capacity Block 列表查询，以及每条 CB 的续期标识位读写。
续期标识位存储在 RENEW_CONFIG_TABLE，被 monitor 函数在自动续期时读取。

路由 (METHOD path):
  GET  /api/blocks            列出所有活跃 CB，合并续期标识位
  GET  /api/flags             列出所有已配置的续期标识位
  PUT  /api/flags/{id}        设置某条 CB 的续期标识位  body: {"auto_renew": true|false}
  DELETE /api/flags/{id}      删除标识位(回退默认)

环境变量:
  AWS_REGION                自动注入 (us-west-2)
  RENEW_CONFIG_TABLE        续期标识位表
  RENEW_BEFORE_DAYS         前端展示用阈值
  DEFAULT_RENEW             未配置时默认值
"""

import json
import os
from datetime import datetime, timezone

import boto3

REGION = os.environ.get("AWS_REGION", "us-west-2")
RENEW_CONFIG_TABLE = os.environ["RENEW_CONFIG_TABLE"]
RENEW_BEFORE_DAYS = int(os.environ.get("RENEW_BEFORE_DAYS", "7"))
DEFAULT_RENEW = os.environ.get("DEFAULT_RENEW", "false").lower() == "true"

ec2 = boto3.client("ec2", region_name=REGION)
table = boto3.resource("dynamodb", region_name=REGION).Table(RENEW_CONFIG_TABLE)

# CORS 由 API Gateway HTTP API 统一处理，Lambda 只返回内容头
HEADERS = {"Content-Type": "application/json"}


def _resp(code, body):
    return {"statusCode": code, "headers": HEADERS, "body": json.dumps(body, default=str)}


def days_remaining(end):
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return (end - datetime.now(timezone.utc)).days


def get_all_flags():
    items = table.scan().get("Items", [])
    return {i["reservation_id"]: bool(i.get("auto_renew", False)) for i in items}


def list_blocks():
    resp = ec2.describe_capacity_reservations(
        Filters=[
            {"Name": "state", "Values": ["active", "pending"]},
            {"Name": "reservation-type", "Values": ["capacity-block"]},
        ]
    )
    flags = get_all_flags()
    blocks = []
    for b in resp.get("CapacityReservations", []):
        rid = b["CapacityReservationId"]
        d = days_remaining(b["EndDate"])
        blocks.append(
            {
                "reservation_id": rid,
                "instance_type": b["InstanceType"],
                "count": b["TotalInstanceCount"],
                "az": b["AvailabilityZone"],
                "end_date": b["EndDate"].isoformat(),
                "days_remaining": d,
                "state": b["State"],
                # 标识位：配置过用配置值，否则默认值
                "auto_renew": flags.get(rid, DEFAULT_RENEW),
                "flag_source": "dashboard" if rid in flags else "default",
                "expiring_soon": d <= RENEW_BEFORE_DAYS,
            }
        )
    return blocks


def set_flag(rid, auto_renew):
    table.put_item(
        Item={
            "reservation_id": rid,
            "auto_renew": bool(auto_renew),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def delete_flag(rid):
    table.delete_item(Key={"reservation_id": rid})


def handler(event, context):
    # HTTP API (payload v2)；保留对 Function URL / v1 的兼容
    ctx = event.get("requestContext", {})
    http = ctx.get("http", {})
    method = http.get("method") or event.get("httpMethod", "GET")
    path = http.get("path") or event.get("rawPath") or event.get("path", "/")
    # 鉴权由 API Gateway 的 Cognito JWT Authorizer 完成，到这里即已认证

    if method == "OPTIONS":
        return _resp(200, {"ok": True})

    try:
        if method == "GET" and path.rstrip("/").endswith("/api/blocks"):
            return _resp(200, {"blocks": list_blocks(), "renew_before_days": RENEW_BEFORE_DAYS})

        if method == "GET" and path.rstrip("/").endswith("/api/flags"):
            return _resp(200, {"flags": get_all_flags()})

        if method in ("PUT", "DELETE") and "/api/flags/" in path:
            # 优先用 API Gateway 路由解析出的路径参数 {id}
            rid = (event.get("pathParameters") or {}).get("id")
            if not rid:
                rid = path.split("/api/flags/", 1)[1].strip("/")
            if not rid:
                return _resp(400, {"error": "missing reservation_id"})
            if method == "DELETE":
                delete_flag(rid)
                return _resp(200, {"reservation_id": rid, "deleted": True})
            body = json.loads(event.get("body") or "{}")
            if "auto_renew" not in body:
                return _resp(400, {"error": "body must include auto_renew"})
            set_flag(rid, body["auto_renew"])
            return _resp(200, {"reservation_id": rid, "auto_renew": bool(body["auto_renew"])})

        return _resp(404, {"error": "not found", "path": path, "method": method})
    except Exception as e:
        return _resp(500, {"error": str(e)})
