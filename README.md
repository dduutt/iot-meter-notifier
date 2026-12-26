# 电表数据定时钉钉推送服务 (`iot-meter-notifier`)

基于 `FastAPI` + `APScheduler` + `SQLite` 的轻量级电表日报推送服务。按标准 5 段 Unix Crontab 定时（默认每天 `09:00`，`Asia/Shanghai`）从 MySQL 只读查询电表累计读数，精确匹配昨日白班/夜班与今日白班切分时间点计算耗电量，并将一屏汇总日报通过钉钉推送至 Web 后台配置的接收人。

## 功能特性

- **定时调度（标准 5 段 Unix Crontab）**：
  - 在 Web 后台直接配置 `分 时 日 月 星期`（如 `0 9 * * *` 每天 `09:00`、`0 9 * * 1-5` 工作日 `09:00`），显式绑定 `Asia/Shanghai`。
  - 内置 **「测试」** 按钮（复用 APScheduler 原生触发器，实时预览最近 5 次预计运行时间）。
  - 保存配置即时热更新，无需重启服务；修正了 APScheduler 3.x `from_crontab` 对数字星期的映射差异（统一为标准 Unix Crontab：`0/7=周日`，`1=周一` … `6=周六`）。
- **电耗核算与日报排版**：
  - 严格精确匹配三个边界时间点（`昨白班开始` / `昨夜班开始` / `今白班开始`），不做邻近窗口回退。
  - **异常班次未纳入合计**：单班缺失或负差值不计入总耗电，`总耗电 == 白班 + 夜班`。
  - 推送消息为一屏摘要：`总耗电`、`统计周期`、`白/夜班汇总与正常异常数`、按原因分组的 **`异常说明`**（同类超过 10 块自动折叠为 `等 X 块`），以及可配置的外部明细跳转链接与文字（支持 `{date}` 替换为报告日期，留空不显示链接）。
- **接收人管理**：
  - 支持钉钉**专属账号**（`getbymobile` 自动携带 `support_exclusive_account_search: true`）。
  - 添加接收人时只需填写手机号，后端自动查询 `userid` 与成员姓名（需应用开通 `qyapi_get_member` 权限），任一步骤失败直接报错且不入库。
  - 全局统一切换「机器人单聊」（每批最多 20 人）或「工作通知」（每批最多 100 人）。
- **钉钉应用配置（Web 热更新）**：
  - 钉钉凭证（`app_key`、`app_secret`、`robot_code`、`agent_id`）全部在 Web 后台 **「钉钉配置」** 中维护并存入 SQLite `data/app.db`（`config.toml` 不再需要钉钉配置）。
  - API 仅返回脱敏密钥（`****xxxx`）；`app_secret` 留空保存沿用原密钥；保存后自动清空旧 `accessToken` 缓存，并提供「验证 Token」按钮。
- **可选密码鉴权与日志**：
  - `config.toml` 中 `[web].password` 留空免登录；配置后通过 `HttpOnly` Cookie 会话保护页面与全部管理接口。
  - SQLite（`data/app.db`）持久化配置、接收人与简要推送日志，自动清理 90 天前记录。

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
  config.py      # 读取 config.toml 配置
  db.py          # SQLite 持久化（settings / recipients / push_logs / dingtalk_config）
  meter.py       # MySQL 只读查询、电耗核算与摘要 Markdown 渲染
  dingtalk.py    # accessToken 缓存、专属账号查询、单聊/工作通知发送
  scheduler.py   # APScheduler 5 段 Unix Crontab 调度与未来执行时间预览
  service.py     # 推送流程编排与日志记录
  main.py        # FastAPI 接口、Cookie 鉴权与内嵌单页配置后台
tests/           # pytest 单元测试
config.example.toml
Dockerfile
docker-compose.yml
```

## MySQL 表结构要求（只读）

服务仅执行只读查询，默认读取表 `iot_meter_reading`（可通过 `config.toml` 的 `[mysql].table` 配置），需包含以下字段：

| 字段 | 类型示例 | 说明 |
| :--- | :--- | :--- |
| `meter_no` | `varchar(32)` | 电表编号（建议与 `read_time` 建联合唯一索引） |
| `meter_name` | `varchar(64)` | 电表名称（原样展示在异常说明中） |
| `read_time` | `datetime` | 采集时间（精确匹配 `HH:MM:00`） |
| `read_value` | `bigint` | 累计整数读数（单位 kWh） |

## 配置文件准备

复制示例模板并填写真实凭证（`config.toml` 已加入 `.gitignore`，切勿提交至版本库）：

```bash
cp config.example.toml config.toml
```

> 钉钉应用权限提醒：
> - 根据手机号获取成员基本信息（`getbymobile`）
> - `qyapi_get_member`（`topapi/v2/user/get` 获取成员姓名，未开通时添加接收人会报错提示）
> - 机器人单聊 / 工作通知对应发送权限

## 本地开发与测试

```bash
uv sync
uv run pytest -v
uv run uvicorn app.main:get_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

启动后访问 `http://127.0.0.1:8000`；健康检查地址为 `http://127.0.0.1:8000/healthz`。

## Linux + Docker 部署

将项目目录（含已填好的 `config.toml`）上传至服务器后执行：

```bash
docker compose up -d --build
```

部署约束说明：
- `config.toml` 通过只读卷 `./config.toml:/app/config.toml:ro` 挂载，不打进镜像。
- SQLite 数据持久化在 `./data:/app/data`。
- 必须保持 **`--workers 1`** 单进程运行，避免多 worker 重复推送。
- 容器与调度器均显式使用 `Asia/Shanghai` 时区。
