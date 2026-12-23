# radar-live · 加密货币 + 美股合约 盘中首次触碰雷达（GitHub Actions 版）

每 5 分钟扫描一轮 BOLL(400, 2.0) / EMA 144 / EMA 169 的**首次触碰**，结果推送到钉钉。

- **加密货币**：12 个币种，BOLL 看 15m / 1h / 4h / 1d，Vegas 看 1h / 4h / 1d。
- **美股合约**：26 个标的，周期同上；美股合约还有一条 K 线数量门槛规则：不足 400 根时只检测 Vegas。
- **数据源**：Bitget U 本位合约公开行情，无需任何 API Key。在 Bitget 上不存在的标的会自动跳过。

## 工作方式

| 环节 | 说明 |
|---|---|
| 定时 | `.github/workflows/radar_cron.yml`：`*/5 * * * *`，也可以手动触发。GitHub 的定时任务高峰期可能延迟几分钟 |
| 首次触碰 | 对当前未收盘 K 线，用"当前根 vs 上一根"判断，条件和优先级与原脚本 v1.2.0 一致 |
| 刚收盘补报 | 用同样的条件再复查"刚收盘那根 vs 它的上一根"。定时延迟或跨整点时盘中漏掉的触碰，会在收盘后补报一次，消息里标明「刚收盘补报」 |
| 去重 | `state/<market>_alerts.json`，键为"标的_周期"，值为已推送过的 K 线开盘时间戳。同一根 K 线的报警只推送一次 |
| 保存状态 | 只有真正发出新报警时，状态文件才会变化，此时由 `github-actions[bot]` 提交回仓库；没有新报警不提交 |
| 稳定性 | 每个 HTTP 请求设 `timeout=(5, 10)`；8 线程并发拉取 + 全局限速每秒 10 次；单个标的超时或报错只跳过它自己；单轮有时间预算：crypto 25 秒、美股 30 秒 |
| 异常提醒 | 某个市场整轮全部失败时，本次工作流标记为失败，GitHub 会发邮件通知 |

## 配置

- **钉钉 Webhook**：存放在仓库 Secrets 的 `CRYPTO_DINGTALK_WEBHOOK` 和 `US_STOCK_DINGTALK_WEBHOOK` 中，可以用 `gh secret set` 命令行写入，不出现在代码里。
- **关键词、数据源、超时、预算**：在 `radar_config.yaml` 中修改。
- **本地运行**：把 Webhook 写在 `secrets.local.yaml` 中（已加入 gitignore），格式见下方。

```yaml
dingtalk:
  crypto:   {webhook: "https://oapi.dingtalk.com/robot/send?access_token=...", keyword: "报警,crypto"}
  us_stock: {webhook: "https://oapi.dingtalk.com/robot/send?access_token=...", keyword: "报警,警报"}
```

## 常用操作

```bash
gh workflow run check_env.yml        # 自检：Runner 连 Bitget / 币安（参考）/ 钉钉测试 / 完整演练
gh workflow run radar_cron.yml       # 立即扫描一轮
gh run list --limit 5                # 查看最近运行
python tests/test_radar.py           # 本地离线测试
python crypto_monitor/run_once.py --dry-run   # 本地真实拉取一轮，不推送
```

日志：GitHub 上的 Actions → 对应运行 → `加密货币扫描` / `美股合约扫描` 步骤；本地运行时在 `logs/crypto.log`、`logs/us_stock.log`。

## 注意

- 公开仓库可以免费使用 GitHub Actions。如果仓库连续 60 天没有任何提交，GitHub 会自动停用定时任务；有新报警时会产生状态提交，一般不会触发停用。
- 同一套雷达同时只在一个地方运行（GitHub Actions 或云电脑二选一），否则会重复推送。
