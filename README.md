# Capacity Block 监控与自动续期 · Serverless

EventBridge 定时触发 Lambda，检查 Capacity Block 到期并**按每条 CB 的续期标识位**决定是否自动续期，结果经 SNS 通知。
附带一个 Cognito 鉴权的 Dashboard，用于在线编辑每条 CB 的续期开关。

Region: **us-west-2**

---

## 架构

```
                          ┌─────────────── 自动续期流程（定时）───────────────┐
  EventBridge ──触发──▶ Lambda(monitor) ──▶ EC2 Capacity Block ──结果──▶ SNS ──▶ 邮件/飞书
                              │  读取标识位                              
                              ▼                                          
                        RenewConfig 表 ◀──── 写入 ──── Dashboard API(Lambda)
                              ▲                              ▲
                              │                       已认证调用│
  运维 ──登录──▶ Dashboard ──带JWT──▶ API Gateway(HTTP API)
                    │                      └─ Cognito JWT Authorizer
                    └──登录获取JWT──▶ Cognito User Pool
```

可视化见 [`architecture.html`](./architecture.html)（AWS 官方图标风格）。

### 续期决策逻辑

对每个剩余天数 ≤ `RENEW_BEFORE_DAYS` 的 CB：

| 全局 `AUTO_RENEW` | 该 CB 标识位 `auto_renew` | 行为 |
|---|---|---|
| `false` | 任意 | 仅告警 |
| `true` | `true`（Dashboard 设置） | **自动购买续期** |
| `true` | `false` 或未设置（取 `DEFAULT_RENEW`） | 仅告警 |

任一开关为关都不续期 —— 安全默认。

> **续期规格说明**：续期时 `find_offering()` 按**部署参数** `InstanceType` / `InstanceCount` / `DurationHours`
> 搜索新的 Capacity Block Offering，而非沿用到期 Block 自身的规格。本方案因此假设同一套 Stack
> 管理**同构**的 Capacity Block（同实例类型/数量/时长）。若需为不同规格的 Block 分别续期，
> 应按规格部署多套 Stack，或扩展为从 Block 属性动态构造搜索条件。

---

## 文件

| 文件 | 说明 |
|---|---|
| `template.yaml` | SAM 模板，定义全部资源 |
| `samconfig.toml` | 部署参数（`sam deploy` 自动读取） |
| `lambda_function.py` | monitor 函数（定时检查 + 续期） |
| `api_function.py` | Dashboard 后端 API 函数 |
| `dashboard.html` | 前端管理页（Cognito 登录 + 标识位编辑） |
| `architecture.html` | 架构示意图 |
| `requirements.txt` | 运行/本地依赖（boto3） |
| `requirements-dev.txt` | 测试依赖（pytest / moto） |
| `pytest.ini` | pytest 配置（pythonpath / testpaths） |
| `tests/` | 单元测试 49 例（moto mock AWS） |

### 资源清单

- **Lambda** ×2：`capacity-block-monitor`、`capacity-block-dashboard-api`
- **EventBridge** Schedule：默认 `rate(6 hours)`
- **DynamoDB** ×2：`capacity-block-renew-config`（标识位）、`capacity-block-state`（续期审计）
- **SNS** Topic：通知（默认订阅邮件）
- **Cognito** User Pool + Client：Dashboard 鉴权
- **API Gateway** HTTP API + Cognito JWT Authorizer

---

## 部署

前置：已安装 [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)，凭证可访问 us-west-2。

**推荐：用 `samconfig.toml`（参数已固化，部署不必带一长串 flag）**

```bash
# 1) 编辑 samconfig.toml，把 NotifyEmail / AdminEmail / AllowedWebOrigin 等改成实际值
sam build
sam deploy                       # 读取 samconfig.toml 的 [default]
# 或部署到独立的生产栈:
sam deploy --config-env prod     # 读取 [prod]
```

**或：首次用 `--guided` 交互式生成 samconfig.toml**

```bash
sam build
sam deploy --guided --region us-west-2 \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    NotifyEmail=ops@example.com \
    AdminEmail=admin@example.com \
    AutoRenew=true \
    DefaultRenew=false \
    InstanceType=p5.48xlarge \
    InstanceCount=1 \
    DurationHours=720 \
    AllowedWebOrigin='https://your-dashboard-domain'
```

### 参数说明

| 参数 | 默认 | 说明 |
|---|---|---|
| `RenewBeforeDays` | `7` | 距到期多少天触发续期 |
| `InstanceType` | `p5.48xlarge` | 续期实例类型 |
| `InstanceCount` | `1` | 实例数量 |
| `DurationHours` | `720` | Block 时长（小时） |
| `AutoRenew` | `false` | 全局总开关 |
| `DefaultRenew` | `false` | 未设标识位时的默认续期行为 |
| `ScheduleExpression` | `rate(6 hours)` | 检查频率 |
| `NotifyEmail` | — | 通知接收邮箱（SNS 会发确认邮件，需点确认） |
| `AdminEmail` | — | Dashboard 初始管理员（收临时密码） |
| `AllowedWebOrigin` | `*` | API 的 CORS 来源，生产填具体域名 |

部署完成后记录三个 Output：`DashboardApiUrl`、`CognitoUserPoolId`、`CognitoClientId`。

> 部署后会收到两封邮件：① SNS 订阅确认（点 Confirm）；② Cognito 临时密码。

---

## 使用 Dashboard

1. 用浏览器打开 `dashboard.html`（本地直接打开，或托管到任意静态站点）。
2. 点登录框下方「⚙ 配置」，填入部署输出：
   - **API Base** = `DashboardApiUrl`
   - **User Pool ID** = `CognitoUserPoolId`
   - **Client ID** = `CognitoClientId`
   - **Region** = `us-west-2`
   （配置存浏览器 localStorage，下次自动带出）
3. 用 `AdminEmail` + 邮件里的临时密码登录，首次登录会要求设置新密码（≥12位，含大小写数字符号）。
4. 表格列出所有活跃 CB；切换每行的「自动续期」开关即写入 `RenewConfig` 表，即时生效。

之后 monitor 在定时检查时读取该表决定是否对每条 CB 续期。

### 新增 Dashboard 用户

```bash
aws cognito-idp admin-create-user --region us-west-2 \
  --user-pool-id <CognitoUserPoolId> \
  --username someone@example.com \
  --user-attributes Name=email,Value=someone@example.com Name=email_verified,Value=true
```

---

## API（均需 Cognito JWT，`Authorization: <IdToken>`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/blocks` | 列出活跃 CB，合并续期标识位 |
| GET | `/api/flags` | 列出所有已配置标识位 |
| PUT | `/api/flags/{id}` | 设置某条 CB：`{"auto_renew": true\|false}` |
| DELETE | `/api/flags/{id}` | 删除标识位（回退默认） |

---

## 运维

```bash
# 手动触发一次检查
aws lambda invoke --region us-west-2 \
  --function-name capacity-block-monitor /dev/stdout

# 查看日志
sam logs --region us-west-2 -n capacity-block-monitor --tail

# 查看某条 CB 的标识位
aws dynamodb get-item --region us-west-2 \
  --table-name capacity-block-renew-config \
  --key '{"reservation_id":{"S":"cr-xxxxxxxx"}}'

# 删除整套资源
sam delete --region us-west-2
```

---

## 本地开发与测试

测试用 [moto](https://docs.getmoto.org/) mock DynamoDB / EC2，无需真实 AWS 凭证。

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

覆盖（49 个用例）：
- `tests/test_renew_flag.py` — monitor 读取标识位：dashboard 值 / 默认回退 / 无表 / 缺字段 / 参数化
- `tests/test_handler.py` — 续期编排：无 Block、未到期、标识位开→续期、标识位关/默认→仅告警、全局开关覆盖、无 offering 失败、阈值边界、多 Block 混合
- `tests/test_helpers.py` — `days_remaining`（含负数 / naive 时区）、`notify`（SNS 发布 + subject 截断）、`find_offering`、`get_all_flags`、`record_state` 空表安全
- `tests/test_api.py` — Dashboard API：PUT/GET/DELETE、覆写、truthy 归一、空 body / 畸形 JSON、缺 id、404、OPTIONS、v1/Function URL 事件形态、`list_blocks` 合并标识位
- `tests/conftest.py` — 共享夹具（moto mock + 模块 reload）、`make_block` / `set_flag` 工具、`notify` 捕获

---

## 安全说明

- monitor 函数对 `RenewConfig` 表仅有**只读**权限；写入只能经 Dashboard API（职责分离）。
- 续期相关 IAM 仅 `ec2:DescribeCapacityReservations` / `DescribeCapacityBlockOfferings` / `PurchaseCapacityBlock`。
- Cognito 关闭自助注册，仅管理员建号；JWT 由 API Gateway 在入口校验，Lambda 不裸露。
- 生产环境务必把 `AllowedWebOrigin` 收紧为 Dashboard 实际域名，不要留 `*`。
