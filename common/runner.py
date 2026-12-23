"""cron / GitHub Actions 单次运行框架：

加锁 → 读去重状态 → 并发拉取（严格超时 + 全局限速 + 单轮时间预算）→ 按原顺序逐个判断 → 推送 → 落盘 → 退出。

状态文件（state/ 目录）：
  <market>_alerts.json   去重记录 alert_memory：{"<symbol>_<interval>": [已推送的 K 线开盘时间戳, ...]}
                         只有真正推送了新报警才会变化（GitHub Actions 据此决定是否提交）
  <market>_runtime.json  运行时信息（上次运行、限频退避、Bitget 合约列表缓存等），不提交到仓库
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .config import load_config
from .datasource import TIMEOUT, KlineSource, RateLimited, SymbolUnsupported
from .dingtalk import send_dingtalk
from .market_hours import us_market_status
from .state import JsonState, RunLock, get_logger

MEMORY_KEEP = 20          # 每个 (标的, 周期) 保留最近多少个已推送 K 线时间戳


def _prefetch(tasks, fetch, workers: int, deadline: float) -> dict:
    """并发拉取全部 (interval, symbol)。单个失败/超时不影响其它；到达时间预算后未完成的记为 timeout。"""
    out = {}
    ex = ThreadPoolExecutor(max_workers=max(1, workers))
    futs = {ex.submit(fetch, sym, iv, 500): (iv, sym) for iv, sym in tasks}
    try:
        for f in as_completed(futs, timeout=max(0.1, deadline - time.monotonic())):
            t = futs[f]
            try:
                out[t] = ("ok", f.result())
            except Exception as e:  # noqa: BLE001
                out[t] = ("err", e)
    except FuturesTimeout:
        pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    for t in tasks:
        out.setdefault(t, ("timeout", None))
    return out


def run_market(market: str, title: str, symbols: list[str], boll_intervals: list[str], ema_intervals: list[str],
               detect: Callable, default_keywords: list[str], dry_run: bool = False, fetch_override=None,
               now_utc=None) -> dict:
    cfg = load_config()
    common, mc = cfg["common"], cfg[market]
    logger = get_logger(market, common["log_dir"])
    log = logger.info
    intervals = list(dict.fromkeys(boll_intervals + ema_intervals))
    summary = {"skipped": None, "alerts": [], "failed": 0, "ok": 0, "unsupported": 0, "timeout": 0,
               "elapsed": 0.0, "state_changed": False}
    t_start = time.monotonic()

    state_dir = Path(common["state_dir"])
    lock = RunLock(state_dir / f"{market}.lock")
    if not lock.acquire():
        log("上一轮扫描仍在运行，本次跳过（flock）")
        summary["skipped"] = "locked"
        return summary
    try:
        alerts_state = JsonState(state_dir / f"{market}_alerts.json")
        runtime = JsonState(state_dir / f"{market}_runtime.json")
        mem = alerts_state.setdefault("alert_memory", {})
        now_ms = int(time.time() * 1000)

        mh = mc.get("market_hours") or {}
        if mh.get("enabled"):
            open_, why = us_market_status(now_utc, mh.get("session", "regular"), mh.get("holidays"),
                                          mh.get("skip_holidays", True))
            if not open_:
                log(f"休市跳过：{why}")
                summary["skipped"] = "market_closed"
                return summary
        if runtime.get("rate_limited_until", 0) > now_ms:
            log("仍在限频退避期内，本次跳过")
            summary["skipped"] = "rate_limited"
            return summary

        mode = mc.get("source", "bitget")
        unlisted = {s for s, ok in (mc.get("bitget_symbols") or {}).items() if ok is False}
        source = KlineSource(mode, runtime, log, mc.get("auto_fallback_cooldown_min", 30),
                             (common.get("connect_timeout", TIMEOUT[0]), common.get("read_timeout", TIMEOUT[1])),
                             mc.get("bitget_symbol_map") or {}, common.get("max_requests_per_sec", 10),
                             common.get("bitget_listing_ttl_hours", 12), unlisted)
        fetch = fetch_override or source.fetch
        keywords = mc.get("keywords") or default_keywords
        budget = float(mc.get("round_budget_sec", common.get("round_budget_sec", 50)))
        log(f"开始扫描 {title}：{len(symbols)} 个标的，BOLL {', '.join(boll_intervals)} | "
            f"EMA/Vegas {', '.join(ema_intervals)} | 数据源 {mode} | 时间预算 {budget:.0f}s")

        tasks = [(iv, sym) for iv in intervals for sym in symbols]
        results = _prefetch(tasks, fetch, int(common.get("workers", 8)), t_start + budget)

        for interval in intervals:
            check_boll, check_ema = interval in boll_intervals, interval in ema_intervals
            cnt = {"成功": 0, "K线不足": 0, "失败": 0, "超时跳过": 0, "不支持": 0, "新报警发送成功": 0,
                   "刚收盘补报": 0, "BOLL暂缓": 0}
            for symbol in symbols:
                kind, payload = results[(interval, symbol)]
                if kind == "timeout":
                    cnt["超时跳过"] += 1
                    log(f"[{interval}] {symbol}：超出本轮时间预算，跳过（下轮重试）")
                    continue
                if kind == "err":
                    e = payload
                    if isinstance(e, SymbolUnsupported):
                        cnt["不支持"] += 1
                    else:
                        cnt["失败"] += 1
                        if isinstance(e, RateLimited):
                            runtime["rate_limited_until"] = int(time.time() * 1000) + 120_000
                        log(f"[扫描失败] [{interval}] {symbol}：{type(e).__name__}: {e}")
                    continue
                data = payload
                try:
                    if not isinstance(data, list):
                        cnt["失败"] += 1
                        log(f"[{interval}] {symbol} 行情返回异常：{str(data)[:200]}")
                        continue
                    res = detect(data, check_boll, check_ema)
                    if res["status"] == "insufficient":
                        cnt["K线不足"] += 1
                        log(f"[{interval}] {symbol} {res['note']}")
                        continue
                    cnt["成功"] += 1
                    if res.get("boll_deferred"):
                        cnt["BOLL暂缓"] += 1
                    mem_key = f"{symbol}_{interval}"
                    seen = mem.get(mem_key, [])
                    if not isinstance(seen, list):
                        seen = [seen]
                    # 先处理刚收盘的 K 线（pos=-2），再处理当前未收盘 K 线（pos=-1）
                    for sig in sorted(res["signals"], key=lambda s: s["pos"]):
                        msg = sig["msg"]
                        if not msg:
                            continue
                        ts = int(sig["timestamp"])
                        if ts in seen:
                            continue
                        backfill = sig["pos"] == -2
                        c_close = res["close"]
                        tag = "（刚收盘补报）" if backfill else ""
                        log(f"[触发报警] [{interval}] {symbol}：{msg}{tag}，最新价：{c_close:g}")
                        bar_time = datetime.fromtimestamp(ts / 1000, timezone.utc).astimezone(
                            ZoneInfo(common.get("timezone", "Asia/Shanghai"))).strftime("%m-%d %H:%M")
                        lines = [f"🚨 {title}报警触发" + ("【刚收盘补报】" if backfill else ""),
                                 f"标的：{symbol}", f"周期：{interval}", f"动作：{msg}", f"当前最新价：{c_close:g}"]
                        if backfill:
                            lines.append(f"K线：{bar_time} 开盘的那根已收盘，定时检测时补报")
                        if mode == "auto" and "bitget" in source.used:
                            lines.append("数据源：Bitget（币安不可用时的备用源）")
                        summary["alerts"].append((symbol, interval, msg, ts, sig["pos"]))
                        if dry_run:
                            log("  （--dry-run：不推送、不记录去重）")
                            continue
                        if send_dingtalk("\n".join(lines), mc["dingtalk"], keywords, log):
                            seen = (seen + [ts])[-MEMORY_KEEP:]
                            mem[mem_key] = seen
                            alerts_state.save()          # 推送成功立即落盘
                            summary["state_changed"] = True
                            cnt["新报警发送成功"] += 1
                            cnt["刚收盘补报"] += int(backfill)
                        else:
                            log(f"[{interval}] {symbol} 推送失败，未记录去重，下次运行若仍触发将再次尝试。")
                except Exception as e:  # noqa: BLE001
                    cnt["失败"] += 1
                    log(f"[扫描失败] [{interval}] {symbol}：{type(e).__name__}: {e}")
            summary["failed"] += cnt["失败"]
            summary["ok"] += cnt["成功"]
            summary["unsupported"] += cnt["不支持"]
            summary["timeout"] += cnt["超时跳过"]
            log(f"[{interval}] 扫描完成：" + "，".join(f"{k}={v}" for k, v in cnt.items() if v or k in ("成功", "失败")))

        _fail_alert(runtime, summary, mc, common, title, log, dry_run)
        summary["elapsed"] = round(time.monotonic() - t_start, 1)
        runtime["last_run"] = {"ts": int(time.time() * 1000), "ok": summary["ok"], "failed": summary["failed"],
                               "timeout": summary["timeout"], "alerts": len(summary["alerts"]),
                               "elapsed_sec": summary["elapsed"], "sources": sorted(source.used)}
        runtime.save()
        log(f"本轮结束：成功 {summary['ok']}，失败 {summary['failed']}，超时跳过 {summary['timeout']}，"
            f"不支持 {summary['unsupported']}，触发 {len(summary['alerts'])}，耗时 {summary['elapsed']}s")
        return summary
    finally:
        lock.release()


def _fail_alert(runtime, summary, mc, common, title, log, dry_run):
    """整轮全部失败（0 成功）连续 N 次时推送一次告警（节流）。GitHub Actions 上 runtime 不持久，
    依赖工作流失败邮件提醒；本机/云电脑 cron 上该机制生效。"""
    fa = common.get("fail_alert") or {}
    if not fa.get("enabled", True):
        return
    if summary["ok"] == 0 and (summary["failed"] or summary["timeout"]):
        runtime["consecutive_failed_runs"] = runtime.get("consecutive_failed_runs", 0) + 1
    else:
        runtime["consecutive_failed_runs"] = 0
        return
    n = runtime["consecutive_failed_runs"]
    last = runtime.get("fail_alert_sent_at", 0)
    now = int(time.time() * 1000)
    if n >= int(fa.get("after_runs", 3)) and now - last >= float(fa.get("throttle_hours", 6)) * 3600_000:
        msg = (f"⚠️ {title}监控异常：连续 {n} 次运行行情全部拉取失败\n"
               f"可能原因：运行环境 IP 被交易所拦截 / 断网 / 限频。请查看日志或运行 check_env.py")
        if not dry_run and send_dingtalk(msg, mc["dingtalk"], mc.get("keywords") or [], log):
            runtime["fail_alert_sent_at"] = now
