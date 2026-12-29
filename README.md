# 电表数据定时钉钉推送服务 (`iot-meter-notifier`)

基于 `FastAPI` + `APScheduler` + `SQLite` 的轻量级电表日报推送服务。**零配置文件、全 Web 管理**，只需持久化 `./data/app.db`。按标准 5 段 Unix Crontab 定时（默认每天 `09:00`，`Asia/Shanghai`）从 MySQL 只读查询电表累计读数，精确匹配昨日白班/夜班与今日白班切分时间点计算耗电量，并将一屏汇总日报通过钉钉推送至接收人。

## 功能特性

- **全 Web 配置（无 `config.toml`）**：
  - 所有配置（调度规则、接收人、MySQL 连接、钉钉应用凭证）统一保存在 SQLite（`data/app.db`），适合内网直接部署使用。
- **定时调度（标准 5 段 Unix Crontab）**：
  - 支持 `分 时 日 月 星期`（如 `0 9 * * *` 每天 `09:00`、`0 9 * * 1-5` 工作日 `09:00`），显式绑定 `Asia/Shanghai`。
  - 内置 **「测试」** 按钮（复用 APScheduler 原生触发器，实时预览最近 5 次预计运行时间）。
  - 保存配置即时热更新，无需重启服务；修正了 APScheduler 3.x `from_crontab` 对数字星期的映射差异（统一为标准 Unix Crontab：`0/7=周日`，`1=周一` … `6=周六`）。
- **电耗核算与日报排版**：
  - 严格精确匹配三个边界时间点（`昨白班开始` / `昨夜班开始` / `今白班开始`），不做邻近窗口回退。
  - **异常班次未纳入合计**：单班缺失或负差值不计入总耗电，`总耗电 == 白班 + 夜班`。
  - 推送消息为一屏摘要：`总耗电`、`统计周期`、`白/夜班汇总与正常异常数`、按原因分组的 **`异常说明`**（同类超过 10 块自动折叠为 `等 X 块`），以及可配置的外部明细跳转链接与文字（支持 `{date}` 替换为报告日期，留空不显示链接）。
- **MySQL 与钉钉配置**：
  - **MySQL 配置**：密码脱敏回显（`****xxxx`），留空保存沿用原密码，附带只读 **「测试连接」** 按钮（校验连通性与表行数）。
  - **钉钉配置**：`app_secret` 脱敏回显，留空保存沿用原密钥，保存后自动清空旧 `accessToken` 缓存，附带 **「验证 Token」** 按钮。
- **接收人管理与日志**：
  - 支持钉钉**专属账号**（`getbymobile` 自动携带 `support_exclusive_account_search: true`）。
  - 添加接收人时填写手机号，自动查询 `userid` 与成员姓名（需开通 `qyapi_get_member` 权限），任一失败直接报错且不入库。
  - 全局统一切换「机器人单聊」（每批最多 20 人）、「工作通知」（每批最多 100 人）或 **「群机器人（Webhook）」**（支持单个群，可选加签 `Secret`，无需 `accessToken` 与接收人）。
  - 简要推送日志自动保留近 90 天。

## 推送消息示例

```markdown
### 电耗日报 · 2026-12-26

**总耗电：32453 kWh**

- 统计周期：12-25 08:30 ～ 12-26 08:30
- 白班：21422 kWh（正常 148 / 异常 2）
- 夜班：11031 kWh（正常 148 / 异常 2）

**异常说明**（未纳入合计）

- 白班数据缺失：电表_抛丸01、电表_生计办公室01
- 夜班数据缺失：电表_热处理炉01
- 夜班读数异常：电表_打包机01

[查看各表详情](https://your-system/report?date=2026-12-26)
```

## 目录结构

```text
app/
  config.py      # 时区、数据类与 APP_DATA_DIR helper
  db.py          # SQLite 持久化（settings / recipients / push_logs / mysql_config / dingtalk_config）
  meter.py       # MySQL 只读查询、连通性测试、电耗核算与摘要 Markdown 渲染
  dingtalk.py    # accessToken 缓存、专属账号查询、单聊/工作通知发送
  scheduler.py   # APScheduler 5 段 Unix Crontab 调度与未来执行时间预览
  service.py     # 推送流程编排与日志记录
  main.py        # FastAPI 接口与内嵌单页配置后台
tests/           # pytest 单元测试
Dockerfile
docker-compose.yml
```

## MySQL 表结构要求（只读）

服务仅执行只读查询，默认读取表 `iot_meter_reading`（可在 Web「MySQL 配置」修改），需包含以下字段：

| 字段 | 类型示例 | 说明 |
| :--- | :--- | :--- |
| `meter_no` | `varchar(32)` | 电表编号（建议与 `read_time` 建联合唯一索引） |
| `meter_name` | `varchar(64)` | 电表名称（原样展示在异常说明中） |
| `read_time` | `datetime` | 采集时间（精确匹配 `HH:MM:00`） |
| `read_value` | `bigint` | 累计整数读数（单位 kWh） |

> 钉钉应用权限提醒：
> - 根据手机号获取成员基本信息（`getbymobile`）
> - `qyapi_get_member`（`topapi/v2/user/get` 获取成员姓名，未开通时添加接收人会报错提示）
> - 机器人单聊 / 工作通知对应发送权限

## 本地开发与测试

```bash
uv sync
uv run pytest -v
uv run uvicorn app.main:get_app --factory --host 0.0.0.0 --port 15081 --workers 1
```

启动后访问 `http://127.0.0.1:15081`（或服务器 IP `:15081`），在 **「MySQL 配置」** 和 **「钉钉配置」** 中填写参数并点击测试按钮验证即可；健康检查地址为 `http://127.0.0.1:15081/healthz`。

## Linux + Docker 部署

```bash
docker compose up -d --build
```

部署约束说明：
- 仅需持久化挂载 `./data:/app/data`（SQLite 文件 `data/app.db`），无需任何配置文件。
- 本服务设计为**内网工具，不内置登录密码**；如暴露至外部网络，请通过反向代理（如 Nginx）自行添加访问控制。
- 必须保持 **`--workers 1`** 单进程运行，避免多 worker 重复推送。
- 容器与调度器均显式使用 `Asia/Shanghai` 时区。
