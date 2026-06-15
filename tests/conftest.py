"""共享测试夹具与工具。

monitor / api 两个 Lambda 模块在 import 时读取环境变量并初始化 boto3 客户端，
因此每个夹具都在 moto mock 下设置好环境与 DynamoDB 表后再 reload 模块。

注意: moto 不支持 purchase_capacity_block / describe_capacity_block_offerings，
故 handler 编排测试通过 monkeypatch 模块内的 helper 函数来控制 EC2 行为。
"""
import importlib
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

REGION = "us-west-2"
CONFIG_TABLE = "test-renew-config"
STATE_TABLE = "test-state"


def _create_table(name):
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=name,
        AttributeDefinitions=[{"AttributeName": "reservation_id", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "reservation_id", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
    )


def make_block(rid="cr-aaa", days=30, instance_type="p5.48xlarge", count=1,
               az="us-west-2a", state="active"):
    """构造一条 EC2 CapacityReservation 形态的字典。"""
    end = datetime.now(timezone.utc) + timedelta(days=days)
    return {
        "CapacityReservationId": rid,
        "InstanceType": instance_type,
        "TotalInstanceCount": count,
        "AvailabilityZone": az,
        "EndDate": end,
        "State": state,
    }


def set_flag(table_name, rid, value):
    boto3.resource("dynamodb", region_name=REGION).Table(table_name).put_item(
        Item={"reservation_id": rid, "auto_renew": value}
    )


@pytest.fixture
def base_env(monkeypatch):
    """公共环境变量。"""
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("RENEW_CONFIG_TABLE", CONFIG_TABLE)
    monkeypatch.setenv("RENEW_BEFORE_DAYS", "7")
    monkeypatch.setenv("INSTANCE_TYPE", "p5.48xlarge")
    monkeypatch.setenv("INSTANCE_COUNT", "1")
    monkeypatch.setenv("DURATION_HOURS", "720")
    monkeypatch.setenv("STATE_TABLE", STATE_TABLE)
    monkeypatch.setenv("NOTIFY_TOPIC_ARN", "")
    monkeypatch.setenv("DEFAULT_RENEW", "false")
    monkeypatch.setenv("AUTO_RENEW", "true")
    return monkeypatch


@pytest.fixture
def monitor(base_env):
    """在 moto mock 下加载 lambda_function。可被参数化前用 base_env 调整。"""
    with mock_aws():
        _create_table(CONFIG_TABLE)
        _create_table(STATE_TABLE)
        import lambda_function
        importlib.reload(lambda_function)
        yield lambda_function


@pytest.fixture
def api(base_env):
    with mock_aws():
        _create_table(CONFIG_TABLE)
        import api_function
        importlib.reload(api_function)
        yield api_function


@pytest.fixture
def notifications(monkeypatch):
    """捕获 notify() 调用的工厂；返回 (module) -> list。"""
    def _capture(module):
        sink = []
        monkeypatch.setattr(module, "notify",
                            lambda subject, message: sink.append((subject, message)))
        return sink
    return _capture
