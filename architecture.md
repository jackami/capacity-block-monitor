# Capacity Block 监控与自动续期 · Serverless 架构

> EventBridge 定时触发 Lambda，查询 / 续期 Capacity Block，结果经 SNS 通知。
> 附带 Cognito 鉴权的 Dashboard，用于按条目编辑续期标识位。
>
> Region: **us-west-2** · 调度: **rate(6 hours)** · `RENEW_BEFORE_DAYS=7`

## 整体架构

```mermaid
flowchart TB
  subgraph cloud["AWS Cloud · Region us-west-2"]
    direction TB

    subgraph auto["自动续期流程（定时）"]
      direction LR
      EB["⏰ Amazon EventBridge<br/>Scheduler · rate(6h)"]
      MON["λ AWS Lambda<br/>capacity-block-monitor"]
      EC2["🖥️ EC2 Capacity Block<br/>describe / purchase"]
      SNS["📣 Amazon SNS<br/>Email / 飞书 通知"]

      EB -->|触发| MON
      MON -->|EC2 API| EC2
      EC2 -->|结果| MON
      MON -->|发布| SNS
    end

    subgraph mgmt["管理平面 · 续期标识位编辑（Cognito 鉴权）"]
      direction LR
      OP["👤 运维 / Operator"]
      DASH["🌐 Dashboard 静态页<br/>dashboard.html"]
      APIGW["🚪 API Gateway<br/>HTTP API · JWT 校验"]
      COG["🛡️ Cognito User Pool<br/>登录 / 发 JWT"]
      API["λ Dashboard API<br/>读写标识位"]

      OP -->|HTTPS| DASH
      DASH -->|登录获取 JWT| COG
      DASH -->|携带 JWT| APIGW
      COG -.->|JWT Authorizer| APIGW
      APIGW -->|已认证调用| API
    end

    CFG[("🗄️ RenewConfig 表<br/>每条 CB: auto_renew")]
    STATE[("🗄️ DynamoDB<br/>续期审计 / 幂等")]
    CW["📈 Amazon CloudWatch<br/>日志 / 监控告警"]

    API -->|PutItem| CFG
    MON -.->|读取标识位<br/>决定是否续期| CFG
    MON -->|写审计| STATE
    MON -.->|日志| CW
    API -.->|日志| CW
  end

  SNS --> MAIL["✉️ 邮件 / 飞书"]
```

## 续期决策逻辑

```mermaid
flowchart TD
  START["对每条活跃 CB"] --> DAYS{"剩余天数 ≤ RENEW_BEFORE_DAYS?"}
  DAYS -->|否| SKIP["无动作"]
  DAYS -->|是| GLOBAL{"全局 AUTO_RENEW = true?"}
  GLOBAL -->|否| ALERT["仅告警"]
  GLOBAL -->|是| FLAG{"该 CB auto_renew = true?<br/>（Dashboard 设置，否则取 DEFAULT_RENEW）"}
  FLAG -->|否| ALERT
  FLAG -->|是| OFFER{"找到可用 Offering?"}
  OFFER -->|否| FAIL["续期失败告警"]
  OFFER -->|是| BUY["PurchaseCapacityBlock<br/>→ 写审计表 → 成功通知"]
```

> 任一开关为「关」都不续期 —— 安全默认。

## 数据流说明

### 自动续期数据流（定时）

1. **Amazon EventBridge Scheduler** 按 `rate(6 hours)` 定时触发 Lambda。
2. **AWS Lambda**（`capacity-block-monitor`，arm64 / Python 3.12）调用 `DescribeCapacityReservations` 计算剩余天数。
3. 对每个剩余 ≤ 7 天的 CB，**读取 RenewConfig 表中的续期标识位**：
   - `auto_renew=true` → `DescribeCapacityBlockOfferings` + `PurchaseCapacityBlock` 续期；
   - `auto_renew=false` 或未配置（取默认）→ 跳过续期，仅告警。
4. 成功 / 失败 / 告警结果发布到 **Amazon SNS**，扇出到邮件、飞书。
5. 新预留写入 **DynamoDB** 审计表；日志落到 **CloudWatch**。

### 管理平面数据流（按需，Cognito 鉴权）

1. **A→B** 运维打开 **Dashboard**（静态页），输入邮箱 / 密码向 **Cognito User Pool** 登录，获取 JWT（首次登录强制改密）。
2. **B→C** 前端请求 **API Gateway**（HTTP API）并在 `Authorization` 头携带 JWT；网关的 **Cognito JWT Authorizer** 校验通过才放行。
3. **C→D** 网关将已认证请求转发到 **Dashboard API Lambda**：`GET /api/blocks` 拉取 CB 列表，`PUT /api/flags/{id}` 改标识位。
4. **D→E** Lambda 将 `auto_renew` 写入 **RenewConfig 表**。
5. 该表正是上方自动续期第 3 步 monitor 读取的依据 —— 实现「按条目控制是否续期」。

## 图例（服务分类）

| 分类 | 服务 |
|---|---|
| 应用集成 · App Integration | EventBridge、SNS |
| 计算 · Compute | Lambda、EC2 Capacity Block |
| 数据库 · Database | DynamoDB（RenewConfig / 审计） |
| 管理与监控 · Management | CloudWatch、API Gateway |
| 安全与身份 · Security | Cognito User Pool |
