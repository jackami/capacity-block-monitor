"""monitor / api 工具函数：days_remaining、notify、find_offering、get_all_flags。"""
from datetime import datetime, timedelta, timezone

import boto3
import pytest

from conftest import CONFIG_TABLE, REGION, set_flag


# ---------- days_remaining ----------

def test_days_remaining_future(monitor):
    end = datetime.now(timezone.utc) + timedelta(days=10)
    assert monitor.days_remaining({"EndDate": end}) == 9  # 整数截断


def test_days_remaining_past_negative(monitor):
    end = datetime.now(timezone.utc) - timedelta(days=3)
    assert monitor.days_remaining({"EndDate": end}) < 0


def test_days_remaining_naive_datetime(monitor):
    """无时区的 EndDate 也应被当作 UTC 处理，不抛异常。"""
    end = datetime.utcnow() + timedelta(days=5)   # naive
    assert monitor.days_remaining({"EndDate": end}) >= 0


def test_api_days_remaining(api):
    end = datetime.now(timezone.utc) + timedelta(days=2)
    assert api.days_remaining(end) == 1


# ---------- notify ----------

def test_notify_no_topic_prints(monitor, capsys):
    """未配置 SNS Topic 时打印而不抛错。"""
    monitor.notify("标题", "内容")
    out = capsys.readouterr().out
    assert "标题" in out and "[NO-SNS]" in out


def test_notify_publishes_to_sns(base_env, monkeypatch):
    """配置了 Topic 时调用 sns.publish，subject 截断到 100 字符。"""
    import importlib
    from moto import mock_aws
    from conftest import _create_table

    with mock_aws():
        _create_table(CONFIG_TABLE)
        sns = boto3.client("sns", region_name=REGION)
        topic_arn = sns.create_topic(Name="t")["TopicArn"]
        base_env.setenv("NOTIFY_TOPIC_ARN", topic_arn)
        base_env.setenv("STATE_TABLE", "")
        import lambda_function as monitor
        importlib.reload(monitor)

        published = []
        monkeypatch.setattr(monitor.sns, "publish",
                            lambda **kw: published.append(kw) or {"MessageId": "1"})
        monitor.notify("X" * 200, "body")
        assert len(published) == 1
        assert len(published[0]["Subject"]) == 100      # 截断
        assert published[0]["Message"] == "body"


# ---------- find_offering ----------

def test_find_offering_returns_first(monitor, monkeypatch):
    monkeypatch.setattr(monitor.ec2, "describe_capacity_block_offerings",
                        lambda **kw: {"CapacityBlockOfferings": [{"CapacityBlockOfferingId": "a"},
                                                                 {"CapacityBlockOfferingId": "b"}]})
    assert monitor.find_offering()["CapacityBlockOfferingId"] == "a"


def test_find_offering_none_when_empty(monitor, monkeypatch):
    monkeypatch.setattr(monitor.ec2, "describe_capacity_block_offerings",
                        lambda **kw: {"CapacityBlockOfferings": []})
    assert monitor.find_offering() is None


# ---------- get_all_flags (api) ----------

def test_get_all_flags_empty(api):
    assert api.get_all_flags() == {}


def test_get_all_flags_multiple(api):
    set_flag(CONFIG_TABLE, "cr-a", True)
    set_flag(CONFIG_TABLE, "cr-b", False)
    flags = api.get_all_flags()
    assert flags == {"cr-a": True, "cr-b": False}


def test_record_state_noop_without_table(base_env):
    """STATE_TABLE 为空时 record_state 不应抛错。"""
    import importlib
    from moto import mock_aws
    from conftest import _create_table
    base_env.setenv("STATE_TABLE", "")
    base_env.setenv("RENEW_CONFIG_TABLE", CONFIG_TABLE)
    with mock_aws():
        _create_table(CONFIG_TABLE)
        import lambda_function as monitor
        importlib.reload(monitor)
        # ddb 因 RENEW_CONFIG_TABLE 存在而非 None，但 STATE_TABLE 空时仍应安全
        monitor.record_state({"reservation_id": "cr-x"})  # 不抛错即通过
