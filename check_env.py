"""运行环境自检（本机 / GitHub Actions Runner）：

    python check_env.py                   # ① Bitget（必检）② 币安（参考）④ 两个市场完整演练一轮（不推送）
    python check_env.py --test-dingtalk   # 额外 ③ 向两个钉钉群各发一条测试消息

在 GitHub Actions 中运行时，结果同时写入 Job Summary 页面。退出码只看必检项（Bitget + 钉钉 + 演练）。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone

from common.config import load_config
from common.datasource import (INTERVAL_MS, KlineSource, SourceBlocked, bitget_listed_symbols, fetch_binance,
                               fetch_bitget, thread_session)
from common.dingtalk import send_dingtalk
from crypto_monitor import run_once as crypto
from us_stock_monitor import run_once as us

OK, BAD, WARN, INFO = "✅", "❌", "⚠️", "ℹ️"
rows: list[tuple[str, str, str, str]] = []      # (结果, 项目, 耗时, 说明)
required_ok: list[bool] = []


def check(name: str, fn, required: bool = True):
    t = time.time()
    try:
        info = fn()
        mark = OK
        ok = True
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"
        hint = "（疑似 IP 地域拦截/网络不通）" if isinstance(e, SourceBlocked) or "SSL" in msg or "451" in msg else ""
        info, mark, ok = msg[:200] + hint, (BAD if required else WARN), False
    dt = f"{time.time() - t:.2f}s"
    rows.append((mark, name + ("" if required else "（参考）"), dt, str(info)))
    print(f"{mark} {name:<34} {dt:>7}  {info}")
    if required:
        required_ok.append(ok)
    return ok


def forming(rows_, interval):
    last = int(rows_[-1][0])
    now = int(time.time() * 1000)
    live = last <= now < last + INTERVAL_MS[interval]
    return f"{len(rows_)} 根，最后一根{'是当前未收盘 K 线' if live else '不是未收盘 K 线 ' + WARN}，最新价 {rows_[-1][4]}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-dingtalk", action="store_true")
    ap.add_argument("--no-dryrun", action="store_true", help="跳过完整演练")
    args = ap.parse_args()
    cfg = load_config()
    s = thread_session()
    where = "GitHub Actions Runner" if os.getenv("GITHUB_ACTIONS") else "本机"
    print(f"运行环境：{where} ｜ 数据源 crypto={cfg['crypto']['source']} us_stock={cfg['us_stock']['source']}\n")

    print("========== ① Bitget U 本位合约公开接口（必检） ==========")
    listed: set[str] = set()

    def _listing():
        listed.update(bitget_listed_symbols(s))
        return f"共 {len(listed)} 个合约"
    check("Bitget 合约列表", _listing)
    check("Bitget 加密货币 BTCUSDT 15m", lambda: forming(fetch_bitget(s, "BTCUSDT", "15m"), "15m"))
    src = KlineSource("bitget", {}, lambda *_: None, rate_per_sec=10)
    check("Bitget 加密货币 ETHUSDT 1d（历史翻页）", lambda: forming(src.fetch("ETHUSDT", "1d", 500), "1d")
          + ("" if len(src.fetch("ETHUSDT", "1d", 500)) >= 400 else f" {WARN} 不足 400 根，日线 BOLL 无法计算"))
    us_sample = next((x for x in ("NVDAUSDT", "TSLAUSDT", "AAPLUSDT") if not listed or x in listed), "NVDAUSDT")
    check(f"Bitget 美股合约 {us_sample} 15m", lambda: forming(fetch_bitget(s, us_sample, "15m"), "15m"))
    coverage = {}
    if listed:
        for name, syms in (("加密货币", crypto.SYMBOLS), ("美股合约", us.SYMBOLS)):
            miss = [x for x in syms if x not in listed]
            coverage[name] = (len(syms) - len(miss), len(syms), miss)
            print(f"   {name}：Bitget 存在 {len(syms) - len(miss)}/{len(syms)}" + (f"，不存在（将自动跳过）：{', '.join(miss)}" if miss else ""))

    print("\n========== ② 币安合约公开接口（参考，默认不使用） ==========")
    check("币安 加密货币 BTCUSDT 15m", lambda: forming(fetch_binance(s, "BTCUSDT", "15m"), "15m"), required=False)
    check("币安 美股合约 NVDAUSDT 15m", lambda: forming(fetch_binance(s, "NVDAUSDT", "15m"), "15m"), required=False)

    print("\n========== ③ 钉钉推送 ==========")
    for market in ("crypto", "us_stock"):
        d = cfg[market]["dingtalk"]
        w = d["webhook"]
        print(f"   {market}: webhook {'已配置 …' + w[-6:] if w else '未配置'} ｜ 关键词 {', '.join(cfg[market].get('keywords') or [])}")
    if args.test_dingtalk:
        for market, title in (("crypto", "crypto"), ("us_stock", "美股")):
            d, kws = cfg[market]["dingtalk"], cfg[market].get("keywords") or []
            msg = (f"✅ {title} 雷达部署自检（{where}）\n时间：{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC\n"
                   "收到这条消息说明钉钉配置正确（测试消息，非真实报警）")
            check(f"钉钉测试推送 {market}", lambda: "发送成功" if send_dingtalk(msg, d, kws, print)
                  else (_ for _ in ()).throw(RuntimeError("发送失败，见上方日志")))
    else:
        print("   （加 --test-dingtalk 发送测试消息）")

    if not args.no_dryrun:
        print("\n========== ④ 完整演练一轮（真实拉取全部标的，不推送、不记录去重） ==========")
        for name, mod, market in (("加密货币", crypto, "crypto"), ("美股合约", us, "us_stock")):
            def _dry(mod=mod, market=market):
                t = time.time()
                r = mod.run_market(market, "演练", mod.SYMBOLS, mod.BOLL_INTERVALS, mod.EMA_INTERVALS, mod.detect,
                                   mod.DEFAULT_KEYWORDS, dry_run=True)
                if r["skipped"]:
                    return f"跳过：{r['skipped']}"
                info = (f"成功 {r['ok']} / 失败 {r['failed']} / 超时 {r['timeout']} / 不支持 {r['unsupported']}，"
                        f"当前满足触碰 {len(r['alerts'])} 条，耗时 {time.time() - t:.1f}s")
                if r["ok"] == 0:
                    raise RuntimeError(info)
                return info
            check(f"演练 {name}", _dry)

    n_ok = sum(required_ok)
    verdict = f"{n_ok}/{len(required_ok)} 项必检通过"
    print(f"\n结论：{verdict}")
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"## radar-live 环境自检（{where}）\n\n**{verdict}**\n\n| 结果 | 项目 | 耗时 | 说明 |\n|---|---|---|---|\n")
            for r in rows:
                f.write("| " + " | ".join(x.replace("|", "/") for x in r) + " |\n")
            for name, (a, b, miss) in coverage.items():
                f.write(f"\n- {name}：Bitget 存在 **{a}/{b}**" + (f"，自动跳过：{', '.join(miss)}" if miss else "") + "\n")
    return 0 if all(required_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
