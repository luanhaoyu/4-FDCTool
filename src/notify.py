# -*- coding: utf-8 -*-
"""
PushPlus 微信推送模块（纯标准库 urllib）。推送失败不抛致命异常，不影响账本落盘。
"""
from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Dict, List, Optional


def send_pushplus(
    token: str,
    title: str,
    content_md: str,
    template: str = "markdown",
    timeout: int = 15,
    retries: int = 2,
) -> Dict[str, Any]:
    if not token:
        return {"ok": False, "msg": "未配置 PushPlus token"}
    url = "https://www.pushplus.plus/send"
    payload = json.dumps({
        "token": token,
        "title": title,
        "content": content_md,
        "template": template,
    }, ensure_ascii=False).encode("utf-8")

    last_msg = ""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=payload, headers={
                "Content-Type": "application/json;charset=utf-8",
                "User-Agent": "fund-4pct-dingtou/1.0",
            }, method="POST")
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            code = data.get("code")
            if code == 200:
                return {"ok": True, "msg": "推送成功", "data": data}
            last_msg = f"PushPlus 返回错误 code={code}, msg={data.get('msg')}"
            # 参数错误等无需重试的情况
            if code in (403, 404, 1001, 1002):
                break
        except Exception as e:  # noqa: BLE001
            last_msg = f"PushPlus 请求异常: {e}"
        if attempt < retries:
            time.sleep(1.2 * (attempt + 1))
    return {"ok": False, "msg": last_msg}


def build_signals_markdown(
    to_notify: List[Dict[str, Any]],
    expired: List[Dict[str, Any]],
    evaluated: List[Dict[str, Any]],
    now_str: str,
    base_url: str = "",
) -> str:
    lines: List[str] = []
    lines.append(f"**检查时间**：{now_str}")
    lines.append("")
    lines.append("> 策略纪律：估值分位 ≤50% 才买、较上次买入跌满 4% 加 1 份；50%～80% 只持有；>80% 分批止盈。")
    lines.append("")

    buys = [x for x in to_notify if x["type"] == "BUY"]
    sells = [x for x in to_notify if x["type"] == "SELL_TP"]

    if buys:
        lines.append(f"### 📈 买入信号（{len(buys)} 笔）")
        lines.append("")
        for i, b in enumerate(buys, 1):
            lines.append(f"**{i}. {b['index_name']}（{b['suggest_fund_code']}）**")
            lines.append(f"- 操作：**买入 {b.get('amount'):.0f} 元**（1 份{'首仓' if b.get('is_first_buy') else '加仓'}）")
            lines.append(f"- 当前估值：{b.get('valuation_type')} 分位 **{b.get('val_pct')}%**（{b.get('val_zone')}）")
            if b.get("drop_since_anchor_pct") is not None:
                lines.append(f"- 距锚点涨跌：{b.get('drop_since_anchor_pct'):.2f}%")
            if b.get("est_nav"):
                lines.append(f"- 参考净值估算：约 {b.get('est_nav'):.4f}（实际以当晚确认净值为准）")
            lines.append(f"- 基金：{b.get('suggest_fund_name')}")
            if b.get("sg_status") and b.get("sg_status") != "开放申购":
                lines.append(f"- ⚠️ **申购状态提示：{b.get('sg_status')}，下单前请确认单日限额**")
            lines.append(f"- 触发原因：{b.get('reason')}")
            lines.append("")

    if sells:
        lines.append(f"### 💰 止盈卖出信号（{len(sells)} 笔）")
        lines.append("")
        for i, s in enumerate(sells, 1):
            lines.append(f"**{i}. {s['index_name']}（{s['suggest_fund_code']}）**")
            lines.append(f"- 操作：**卖出约 {s.get('suggested_shares')} 份**（第 {s.get('batch_no')}/{s.get('tp_batches')} 批止盈）")
            if s.get("amount_est"):
                lines.append(f"- 预估卖出金额：约 {s.get('amount_est'):.0f} 元（按当前估算净值）")
            lines.append(f"- 当前估值：{s.get('valuation_type')} 分位 **{s.get('val_pct')}%**（{s.get('val_zone')}）")
            lines.append(f"- 触发原因：{s.get('reason')}")
            lines.append("")

    if expired:
        lines.append("### ℹ️ 信号变动提示")
        for e in expired:
            lines.append(f"- **{e['name']}**：{e['reason']}")
        lines.append("")

    # 附简要持仓健康摘要
    holding = [x for x in evaluated if x.get("shares", 0) > 0]
    if holding:
        lines.append("### 📊 当前持仓速览")
        for h in holding:
            pnl_str = f"{h['pnl_pct_est']:+.2f}%" if h.get("pnl_pct_est") is not None else "-"
            lines.append(f"- {h['name']}（{h['fund_code']}）：已用 {h['tranches_used']}/{h['max_tranches']} 份，浮盈亏约 {pnl_str}，{h['status_text']}")
        lines.append("")

    lines.append("---")
    if base_url:
        lines.append(f"### 👉 [点我打开定投跟踪页面（一键确认已买/忽略）]({base_url})")
    lines.append("")
    lines.append("**操作提示**：场外基金在交易日 **15:00 前**申购/赎回按当日净值确认。完成后请点开上方链接点【确认已买/已卖】，份额和确认净值会在当晚自动回填。")
    return "\n".join(lines)
