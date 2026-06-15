# Capacity Block 监控与自动续期 · Serverless 架构

> EventBridge 定时触发 Lambda，查询 / 续期 Capacity Block，结果经 SNS 通知。
> 附带 Cognito 鉴权的 Dashboard，用于按条目编辑续期标识位。
>
> Region: **us-west-2** · 调度: **rate(6 hours)** · `RENEW_BEFORE_DAYS=7`

## 整体架构

```mermaid
flowchart TB
  classDef integ   fill:#E7157B,stroke:#fff,stroke-width:1px,color:#fff;
  classDef compute fill:#ED7100,stroke:#fff,stroke-width:1px,color:#fff;
  classDef db      fill:#3334B9,stroke:#fff,stroke-width:1px,color:#fff;
  classDef mgmt    fill:#759C3E,stroke:#fff,stroke-width:1px,color:#fff;
  classDef sec     fill:#C7131F,stroke:#fff,stroke-width:1px,color:#fff;
  classDef actor   fill:#232F3E,stroke:#fff,stroke-width:1px,color:#fff;
  classDef ext     fill:#eef1f5,stroke:#5A6B86,stroke-width:1px,color:#16191F;

  OP(["👤 运维 / Operator"]):::actor

  subgraph cloud["☁️ AWS Cloud · Region us-west-2"]
    direction TB

    subgraph auto["⏱️ 自动续期流程 （EventBridge 定时）"]
      direction LR
      EB["⏰ Amazon EventBridge<br/><b>Scheduler</b> · rate(6h)"]:::integ
      MON["λ AWS Lambda<br/><b>capacity-block-monitor</b>"]:::compute
      EC2["🖥️ EC2 Capacity Block<br/>describe / purchase"]:::compute
      SNS["📣 Amazon SNS<br/>通知扇出"]:::integ
      EB -->|① 触发| MON
      MON -->|② EC2 API| EC2
      EC2 -.->|预留状态| MON
      MON -->|④ 发布| SNS
    end

    subgraph mgmt["🔐 管理平面 · 标识位编辑 （Cognito 鉴权）"]
      direction LR
      DASH["🌐 Dashboard 静态页<br/>dashboard.html"]:::ext
      COG["🛡️ Cognito User Pool<br/>登录 / 发 JWT"]:::sec
      APIGW["🚪 API Gateway<br/>HTTP API · JWT 校验"]:::integ
      API["λ Dashboard API<br/>读写标识位"]:::compute
      DASH -->|B· 登录取 JWT| COG
      DASH -->|C· 携带 JWT| APIGW
      COG -.->|JWT Authorizer| APIGW
      APIGW -->|D· 已认证| API
    end

    CFG[("🗄️ RenewConfig 表<br/><b>每条 CB:</b> auto_renew")]:::db
    STATE[("🗄️ DynamoDB<br/>续期审计 / 幂等")]:::db
    CW["📈 Amazon CloudWatch<br/>日志 / 监控告警"]:::mgmt

    API ==>|E· PutItem| CFG
    MON ==>|③ 读标识位<br/>决定是否续期| CFG
    MON -->|⑤ 写审计| STATE
    MON -.-> CW
    API -.-> CW
  end

  OP -->|A· HTTPS| DASH
  SNS -->|⑥| MAIL["✉️ 邮件 / 飞书"]:::ext

  linkStyle default stroke:#5A6B86,stroke-width:1.5px;
```

**编号说明**：圈号 ①–⑥ 为自动续期流程（定时）；字母 A–E 为管理平面流程（按需）。
二者通过 **RenewConfig 表** 衔接 —— 管理平面写（E），自动续期读（③）。

## 续期决策逻辑

```mermaid
flowchart TD
  classDef ok    fill:#E8F5E9,stroke:#037F0C,color:#037F0C;
  classDef warn  fill:#FFF4E5,stroke:#8D6A00,color:#8D6A00;
  classDef bad   fill:#FDECEA,stroke:#D91515,color:#D91515;
  classDef go    fill:#E7157B,stroke:#fff,color:#fff;
  classDef q     fill:#F2F8FD,stroke:#0972D3,color:#033160;

  START(["对每条活跃 CB"]) --> DAYS{"剩余天数<br/>≤ RENEW_BEFORE_DAYS ?"}:::q
  DAYS -->|否| SKIP["✅ 无动作"]:::ok
  DAYS -->|是| GLOBAL{"全局<br/>AUTO_RENEW = true ?"}:::q
  GLOBAL -->|否| ALERT["⚠️ 仅告警"]:::warn
  GLOBAL -->|是| FLAG{"该 CB auto_renew = true ?<br/><small>Dashboard 设置，否则取 DEFAULT_RENEW</small>"}:::q
  FLAG -->|否| ALERT
  FLAG -->|是| OFFER{"找到可用<br/>Offering ?"}:::q
  OFFER -->|否| FAIL["❌ 续期失败告警"]:::bad
  OFFER -->|是| BUY["💳 PurchaseCapacityBlock<br/>→ 写审计表 → ✅ 成功通知"]:::go
```

> 任一开关为「关」都不续期 —— **安全默认**。

## 数据流说明

### 自动续期数据流（定时，圈号 ①–⑥）

| # | 步骤 |
|---|---|
| ① | **EventBridge Scheduler** 按 `rate(6 hours)` 触发 Lambda |
| ② | **Lambda**（`capacity-block-monitor`，arm64 / Python 3.12）调用 `DescribeCapacityReservations` 计算剩余天数 |
| ③ | 对剩余 ≤ 7 天的 CB，**读取 RenewConfig 表标识位**：`true` → `DescribeCapacityBlockOfferings` + `PurchaseCapacityBlock`；`false`/未配置 → 仅告警 |
| ④ | 成功 / 失败 / 告警发布到 **SNS**，扇出邮件、飞书 |
| ⑤ | 新预留写入 **DynamoDB** 审计表 |
| ⑥ | 通知送达；全程日志落到 **CloudWatch** |

### 管理平面数据流（按需，字母 A–E，Cognito 鉴权）

| # | 步骤 |
|---|---|
| A | 运维打开 **Dashboard**（静态页），HTTPS 访问 |
| B | 输入邮箱 / 密码向 **Cognito User Pool** 登录取 JWT（首次登录强制改密） |
| C | 前端请求 **API Gateway** 并在 `Authorization` 头携带 JWT；网关 **JWT Authorizer** 校验放行 |
| D | 网关转发已认证请求到 **Dashboard API Lambda**（`GET /api/blocks`、`PUT /api/flags/{id}`） |
| E | Lambda 将 `auto_renew` 写入 **RenewConfig 表** —— 即自动续期 ③ 读取的依据 |

## 图例（AWS 服务分类配色）

| 颜色 | 分类 | 服务 |
|---|---|---|
| 🟣 粉红 | 应用集成 · App Integration | EventBridge、SNS、API Gateway |
| 🟠 橙 | 计算 · Compute | Lambda、EC2 Capacity Block |
| 🔵 蓝 | 数据库 · Database | DynamoDB（RenewConfig / 审计） |
| 🟢 绿 | 管理与监控 · Management | CloudWatch |
| 🔴 红 | 安全与身份 · Security | Cognito User Pool |
