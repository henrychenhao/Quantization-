# 量化系统事故处置 Runbook

适用：本机半自动系统（生成信号、人工执行，不自动下单）。最后更新：2026-12-02。

## 1. 事故分级

| 级别 | 触发条件 | 响应时限 | 动作 |
|---|---|---|---|
| P0 | 账本与券商不一致 >1%、重复下单、熔断失效、错误推送导致实际成交 | 立即 | HALT、停止执行信号、人工核对账本 |
| P1 | 数据源连续失败、K 线过期、信号引擎异常退出、Web 无法启动 | 当日 | PAUSE、查日志、修复后恢复 |
| P2 | 单只标的信号异常、个别回测失败、推送偶发延迟 | 下一交易日 | 记录、观察，不急于改参数 |

## 2. 分权表

| 动作 | 系统自动 | 用户确认 |
|---|---|---|
| 升级到 PAUSE / HALT | 可以（日损触发） | 可以（页面/API） |
| 从 HALT 恢复 NORMAL | **禁止** | **必须**，`confirm=true` |
| 修改账本（成交/现金校准） | 禁止 | 必须，且有券商流水依据 |
| 修改策略参数 | 禁止 | 必须，且先回测留台账 |
| 删除历史信号 | 禁止 | 必须，且先备份数据库 |
| 自动下单 | 永远禁止 | 不适用（红线） |

## 3. 紧急拉闸

```bash
# 方式一：在数据库同目录创建 HALT 文件（进程卡死时仍有效）
touch data/HALT

# 方式二：API（服务可用时）
curl -X POST http://127.0.0.1:8000/api/kill_switch \
  -H 'Content-Type: application/json' \
  -d '{"level":"HALT","reason":"人工拉闸","confirm":false}'

# 查看状态与非法迁移审计
curl -s http://127.0.0.1:8000/api/kill_switch
curl -s http://127.0.0.1:8000/api/signal_state
```

恢复：`rm data/HALT`，然后
`curl -X POST .../api/kill_switch -d '{"level":"NORMAL","reason":"已核对","confirm":true}'`。

## 4. 恢复检查单

1. 备份当前数据库：`cp data/quant.db ~/quant_incident_$(date +%Y%m%d_%H%M).db`。
2. 核对账本：`/api/account/audit` 与券商 App 逐笔对照；差异 >1% 先解决对账。
3. 核对数据：`/api/data_health`，确认无过期/缺失/异常跳变；必要时手动刷新 K 线。
4. 核对风控：`/api/kill_switch`、`/api/exits`、`/api/concentration` 全部读完再动手。
5. 核对版本：`/api/version` 记录 commit 与配置哈希；若改动过代码，确认跑的是哪份。
6. 小流量验证：先 `python main.py dryrun` 观察 1 次扫描，确认无矛盾信号，再恢复推送。
7. 恢复后 24 小时加密观察：每笔推送都人工对照券商成交价，记录滑点。

## 5. 演练日历

| 频率 | 演练内容 | 验收 |
|---|---|---|
| 每周五收盘后 | `touch data/HALT` → 扫描一次 → 恢复 | 确认扫描返回空、恢复需确认 |
| 每月首个交易日 | 用副本库做一次账本校准演练 | 推导现金 = 存储现金 |
| 每季度 | 回放一次历史信号快照 | 信号一致则查执行层，不一致查数据 |
| 每半年 | 全量备份恢复演练（在副本目录启动 Web） | 页面能打开、信号数一致 |

## 6. 关键路径

- 数据库：`data/quant.db`（备份 `data/backup/`）
- 熔断状态：`data/risk_state.json`、`data/HALT`
- 券商快照：`data/broker_snapshot.json`（同花顺 App 导出后填写）
- 日志：`logs/serve.log`、`logs/selfcheck.log`、`logs/startup.log`、`logs/datasource_fallback.log`
- 对账告警：企微推送标题「账本对账告警」

免责声明：本 Runbook 为工程处置流程，不构成投资建议。任何交易决策与盈亏由使用者自行承担。
