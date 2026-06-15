"""
Capacity Block 监控与自动续期 - Lambda Handler

环境变量:
  AWS_REGION                自动注入 (us-west-2)
  RENEW_BEFORE_DAYS         续期提前天数, 默认 7
  INSTANCE_TYPE             实例类型, 如 p5.48xlarge
  INSTANCE_COUNT            实例数量
  DURATION_HOURS           Block 时长(小时)
  NOTIFY_TOPIC_ARN         SNS Topic ARN (告警/通知)
  AUTO_RENEW               "true" 开启自动购买, 否则仅告警
  STATE_TABLE              DynamoDB 表名(幂等/审计), 可选
  RENEW_CONFIG_TABLE       DynamoDB 表名(每个 CB 的续期标识位), 可选
  DEFAULT_RENEW            未配置标识位时的默认值, "true"/"false", 默认 false
"""

import json
import os
from datetime import datetime, timezone

import boto3

REGION = os.environ.get("AWS_REGION", "us-west-2")
RENEW_BEFORE_DAYS = int(os.environ.get("RENEW_BEFORE_DAYS", "7"))
INSTANCE_TYPE = os.environ.get("INSTANCE_TYPE", "p5.48xlarge")
INSTANCE_COUNT = int(os.environ.get("INSTANCE_COUNT", "1"))
DURATION_HOURS = int(os.environ.get("DURATION_HOURS", "720"))
NOTIFY_TOPIC_ARN = os.environ.get("NOTIFY_TOPIC_ARN", "")
AUTO_RENEW = os.environ.get("AUTO_RENEW", "false").lower() == "true"
STATE_TABLE = os.environ.get("STATE_TABLE", "")
RENEW_CONFIG_TABLE = os.environ.get("RENEW_CONFIG_TABLE", "")
DEFAULT_RENEW = os.environ.get("DEFAULT_RENEW", "false").lower() == "true"

ec2 = boto3.client("ec2", region_name=REGION)
sns = boto3.client("sns", region_name=REGION)
ddb = boto3.resource("dynamodb", region_name=REGION) if (STATE_TABLE or RENEW_CONFIG_TABLE) else None


def get_renew_flag(reservation_id):
    """读取某个 CB 的续期标识位。返回 (should_renew, source)。

    Dashboard 写入的 RENEW_CONFIG_TABLE 优先；未配置则回退到 DEFAULT_RENEW。
    """
    if not (ddb and RENEW_CONFIG_TABLE):
        return DEFAULT_RENEW, "default"
    table = ddb.Table(RENEW_CONFIG_TABLE)
    item = table.get_item(Key={"reservation_id": reservation_id}).get("Item")
    if item is None or "auto_renew" not in item:
        return DEFAULT_RENEW, "default"
    return bool(item["auto_renew"]), "dashboard"


def get_active_blocks():
    resp = ec2.describe_capacity_reservations(
        Filters=[
            {"Name": "state", "Values": ["active", "pending"]},
            {"Name": "reservation-type", "Values": ["capacity-block"]},
        ]
    )
    return resp.get("CapacityReservations", [])


def days_remaining(block):
    now = datetime.now(timezone.utc)
    end = block["EndDate"]
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return (end - now).days


def find_offering():
    resp = ec2.describe_capacity_block_offerings(
        InstanceType=INSTANCE_TYPE,
        InstanceCount=INSTANCE_COUNT,
        CapacityDurationHours=DURATION_HOURS,
    )
    offerings = resp.get("CapacityBlockOfferings", [])
    return offerings[0] if offerings else None


def purchase(offering):
    resp = ec2.purchase_capacity_block(
        CapacityBlockOfferingId=offering["CapacityBlockOfferingId"],
        InstancePlatform="Linux/UNIX",
    )
    return resp.get("CapacityReservation")


def notify(subject, message):
    if not NOTIFY_TOPIC_ARN:
        print(f"[NO-SNS] {subject}: {message}")
        return
    sns.publish(TopicArn=NOTIFY_TOPIC_ARN, Subject=subject[:100], Message=message)


def record_state(item):
    if not (ddb and STATE_TABLE):
        return
    table = ddb.Table(STATE_TABLE)
    table.put_item(Item=item)


def handler(event, context):
    """EventBridge 定时触发入口"""
    print(f"Capacity Block 检查启动 - region={REGION} auto_renew={AUTO_RENEW}")

    blocks = get_active_blocks()
    if not blocks:
        notify("⚠️ Capacity Block 告警", "未发现任何活跃的 Capacity Block!")
        return {"status": "no_blocks", "checked": 0}

    expiring = []
    for b in blocks:
        d = days_remaining(b)
        info = {
            "id": b["CapacityReservationId"],
            "instance_type": b["InstanceType"],
            "count": b["TotalInstanceCount"],
            "az": b["AvailabilityZone"],
            "end_date": b["EndDate"].isoformat(),
            "days_remaining": d,
        }
        print(f"Block {info['id']}: 剩余 {d} 天")
        if d <= RENEW_BEFORE_DAYS:
            expiring.append(info)

    if not expiring:
        return {"status": "ok", "checked": len(blocks), "expiring": 0}

    results = []
    for info in expiring:
        should_renew, source = get_renew_flag(info["id"])

        # 全局开关关闭时只告警；标识位为关也只告警（人工处理）
        if not AUTO_RENEW or not should_renew:
            reason = "全局 AUTO_RENEW 关闭" if not AUTO_RENEW else f"续期标识位=关 (来源:{source})"
            notify(
                "⚠️ Capacity Block 即将到期",
                f"{info['id']} 剩余 {info['days_remaining']} 天\n"
                f"类型: {info['instance_type']} x{info['count']}\n"
                f"未自动续期：{reason}。请在 Dashboard 确认。",
            )
            results.append({**info, "action": "alert_only", "renew_flag": should_renew})
            continue

        offering = find_offering()
        if not offering:
            notify(
                "❌ Capacity Block 续期失败",
                f"{info['id']} 无可用 Offering ({INSTANCE_TYPE})",
            )
            results.append({**info, "action": "renew_failed", "reason": "no_offering"})
            continue

        new_block = purchase(offering)
        new_id = new_block["CapacityReservationId"]
        notify(
            "✅ Capacity Block 续期成功",
            f"原: {info['id']}\n新: {new_id}\n到期: {new_block.get('EndDate')}",
        )
        record_state(
            {
                "reservation_id": new_id,
                "renewed_from": info["id"],
                "renewed_at": datetime.now(timezone.utc).isoformat(),
                "end_date": str(new_block.get("EndDate")),
            }
        )
        results.append({**info, "action": "renewed", "new_id": new_id, "renew_flag": True})

    return {"status": "processed", "results": results}
