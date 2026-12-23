"""钉钉推送：与原脚本相同的 text 消息格式与成功判定（HTTP 200 且 errcode == 0），
新增：可选加签 secret；自动确保消息包含所需关键词（原脚本关键词 + secrets 中配置的关键词）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
import urllib.parse

import requests


def _signed_url(webhook: str, secret: str) -> str:
    if not secret:
        return webhook
    ts = str(int(time.time() * 1000))
    sign = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest())
    return f"{webhook}&timestamp={ts}&sign={urllib.parse.quote_plus(sign)}"


def ensure_keywords(message: str, keywords: list[str]) -> str:
    for kw in keywords:
        if kw and kw.lower() not in message.lower():
            message += f"\n{kw}"
    return message


def send_dingtalk(message: str, conf: dict, keywords: list[str], log) -> bool:
    webhook = (conf.get("webhook") or "").strip()
    if not webhook or "YOUR_" in webhook or "【" in webhook:
        log("钉钉 Webhook 未配置：请在 secrets.local.yaml 的 dingtalk.webhook 中填写")
        return False
    kws = list(keywords) + [k.strip() for k in re.split(r"[,，]", conf.get("keyword") or "") if k.strip()]
    payload = {"msgtype": "text", "text": {"content": ensure_keywords(message, kws)}}
    try:
        resp = requests.post(_signed_url(webhook, conf.get("secret", "")), json=payload,
                             headers={"Content-Type": "application/json;charset=utf-8"}, timeout=(5, 10))
        try:
            result = resp.json()
        except ValueError:
            log(f"钉钉返回非 JSON 数据：HTTP={resp.status_code}，内容={resp.text[:200]}")
            return False
        if not isinstance(result, dict) or not resp.ok or result.get("errcode") != 0:
            log(f"钉钉发送失败：HTTP={resp.status_code}，返回={result}")
            return False
        return True
    except requests.RequestException as exc:
        log(f"钉钉网络请求失败：{type(exc).__name__}")
        return False
