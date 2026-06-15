"""monitor.get_renew_flag 续期标识位读取逻辑。"""
import importlib

import pytest
from moto import mock_aws

from conftest import CONFIG_TABLE, _create_table, set_flag


def test_flag_true_from_dashboard(monitor):
    set_flag(CONFIG_TABLE, "cr-aaa", True)
    assert monitor.get_renew_flag("cr-aaa") == (True, "dashboard")


def test_flag_false_from_dashboard(monitor):
    set_flag(CONFIG_TABLE, "cr-bbb", False)
    assert monitor.get_renew_flag("cr-bbb") == (False, "dashboard")


def test_unset_flag_falls_back_to_default(monitor):
    # DEFAULT_RENEW=false
    assert monitor.get_renew_flag("cr-not-configured") == (False, "default")


def test_default_true_when_env_true(base_env):
    """DEFAULT_RENEW=true 时未配置应返回 True/default。"""
    base_env.setenv("DEFAULT_RENEW", "true")
    with mock_aws():
        _create_table(CONFIG_TABLE)
        import lambda_function
        importlib.reload(lambda_function)
        assert lambda_function.get_renew_flag("cr-missing") == (True, "default")


def test_no_config_table_uses_default(base_env):
    """未配置 RENEW_CONFIG_TABLE 时直接走默认。"""
    base_env.setenv("RENEW_CONFIG_TABLE", "")
    base_env.setenv("STATE_TABLE", "")
    base_env.setenv("DEFAULT_RENEW", "false")
    with mock_aws():
        import lambda_function
        importlib.reload(lambda_function)
        assert lambda_function.ddb is None
        assert lambda_function.get_renew_flag("cr-any") == (False, "default")


def test_item_without_auto_renew_attr_falls_back(monitor):
    """表里有条目但缺 auto_renew 字段，应回退默认。"""
    import boto3
    from conftest import REGION
    boto3.resource("dynamodb", region_name=REGION).Table(CONFIG_TABLE).put_item(
        Item={"reservation_id": "cr-partial", "note": "no flag field"}
    )
    assert monitor.get_renew_flag("cr-partial") == (False, "default")


@pytest.mark.parametrize("stored,expected", [(True, True), (False, False)])
def test_flag_roundtrip(monitor, stored, expected):
    set_flag(CONFIG_TABLE, "cr-param", stored)
    should, source = monitor.get_renew_flag("cr-param")
    assert should is expected
    assert source == "dashboard"
