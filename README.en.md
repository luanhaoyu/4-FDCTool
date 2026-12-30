# 4-FDCTool · 4% DCA Strategy Tracker & WeChat Alert System

[简体中文](README.md) | [English](README.en.md)

An open-source, self-hosted toolset based on the **"4% Dollar-Cost Averaging" method (Enhanced "1+1+4" edition)** popularized by the Chinese finance blogger **"研究员雷牛牛" (Researcher Lei Niuniu)**. It combines **valuation percentile filtering, buy/sell alerts via WeChat (PushPlus), and a self-hosted Web ledger for tracking manual trades**.

> **Important positioning**: This tool **only provides buy/sell signal alerts and bookkeeping. It NEVER places trades automatically and never touches your trading or payment passwords.** When a rule-based signal triggers, you receive a WeChat notification. You execute the trade manually on Tiantian Fund (天天基金), then click one button on the Web page to confirm; the system tracks your shares, cost basis, purchase anchor, used tranches, and batch take-profits automatically.

---

## Table of Contents

- [1. The 4% DCA Method — Rules Explained](#1-the-4-dca-method--rules-explained)
  - [1.1 One-sentence core idea](#11-one-sentence-core-idea)
  - [1.2 The "1 + 1 + 4" framework](#12-the-1--1--4-framework)
  - [1.3 Position sizing, tranches, and capital limits](#13-position-sizing-tranches-and-capital-limits)
  - [1.4 Take-profit rules: Enhanced vs. Early edition (important)](#14-take-profit-rules-enhanced-vs-early-edition-important)
  - [1.5 Common misconceptions](#15-common-misconceptions)
  - [1.6 Strengths, limitations, and best-fit market regimes](#16-strengths-limitations-and-best-fit-market-regimes)
  - [1.7 Original rules vs. this project's engineering extensions](#17-original-rules-vs-this-projects-engineering-extensions)
- [2. System Features](#2-system-features)
- [3. Quick Start (Cross-platform Local Service / Docker / Server)](#3-quick-start-cross-platform-local-service--docker--server)
- [4. Configuration & Environment Variables](#4-configuration--environment-variables)
- [5. Data Sources & Methodology Notes](#5-data-sources--methodology-notes)
- [6. Tests & Project Structure](#6-tests--project-structure)
- [7. Disclaimer](#7-disclaimer)

---

## 1. The 4% DCA Method — Rules Explained

The 4% DCA method was proposed by **"研究员雷牛牛" (Researcher Lei Niuniu)** (Bilibili creator / WeChat official account author). Two versions circulate online: the **early video edition** and the later **Enhanced "1+1+4" edition**. This project implements the **Enhanced edition** by default and explains both below so you can verify alignment with your own understanding.

### 1.1 One-sentence core idea

> **Within the reasonable valuation range of your target, buy one DCA tranche every time the price drops 4% relative to your last buy point, until your allocated budget for that target is exhausted.**

It is not a fixed-calendar blind DCA. It is a discipline combining **valuation gatekeeping + drawdown-triggered contrarian batch buying + overvalued batch selling**:

- **Buy dips, never chase rallies**: Small fluctuations (-1%, -2%, -3.5%) trigger nothing. You only act when the drop from your previous buy point reaches 4%.
- **Valuation comes first**: No matter how good an index is, you do not buy when it is overvalued. "Buy low more, buy high never."
- **Scale out at high valuation**: Take profits in batches instead of riding a full round-trip back down.

### 1.2 The "1 + 1 + 4" framework

Lei Niuniu summarizes the process as **"1 + 1 + 4"**:

#### First "1": Pick ONE target asset

Prefer **index funds** (individual stocks carry higher research difficulty and idiosyncratic risk, making "averaging down" unsuitable for beginners). An index should meet two criteria:

1. **Published for more than 7 years — the longer, the better**
   - Rationale: China's A-share market historically goes through a full bull-bear cycle roughly every 7–8 years. A track record >7 years lets you see where valuations sat during both extremes.
   - Also check whether the **index level has grown meaningfully compared with its inception** over those 7–8 years. Quoting Buffett's rule of thumb ("at least 5 years to judge performance"): if an index has gone nowhere or declined after 7–8 years, its long-term indexing thesis may be weak.
2. **Stable fundamentals without severe cyclical earnings swings**
   - Look at aggregate **net profit / earnings stability**: A broad large-cap index like CSI 300 (沪深300) grows earnings steadily (faster some years, slower others). Its **price level and PE valuation are positively correlated** — low valuation tends to coincide with low prices, making "buy low valuation, sell high valuation" effective.
   - Counterexample: strong-cyclical sectors like semiconductors. Profits swing wildly, distorting PE (PE looks deceptively low at cycle peaks when earnings are highest, and sky-high or negative at troughs). Valuation and price decouple. Beginners are advised to favor **broad market indices or stable sectors like consumer staples**.

#### Second "1": ONE valuation prerequisite — buy only within reasonable valuation

No matter how great an asset is, stay out when overvalued. Use the **10-year historical percentile of PE (P/E ratio)** (default) and draw three lines to form **four zones**:

| Valuation zone | 10-year percentile | Rule (project defaults) |
|---|---|---|
| **Undervalued** (below green line) | < 20% (green) | **Preferred buy zone**, ample margin of safety; start or add positions |
| **Reasonably low** (green to gray) | 20%–50% | Also allowed to buy ("at worst, make sure you buy below the gray line") |
| **Reasonably high** (gray to red) | 50%–80% | **Hold only, do NOT buy more** — even if your position drops 4%, no add when percentile > 50% |
| **Overvalued** (above red line) | > 80% (red) | **Scale out in batches** (do not dump everything at once) |

**PE vs. PB for cyclicals**: For clearly cyclical industries such as banks and brokerages (and some resource/cyclical manufacturing), switch the metric from **PE to PB (P/B ratio)** before computing percentiles. In this project's built-in pool, brokers, banks, real estate, and coal default to `PB`; others default to `PE`.

#### The "4": How to buy (4% trigger math)

The anchor is always the **last confirmed buy price (net asset value, NAV)** — not your initial cost, and not an all-time high.

- **Single-day or cumulative drop of 4%**: It does not have to happen in one day; a slow grind down accumulating 4% triggers equally.
- **Exact compounding ladder**: Starting from NAV **1.0000**, each subsequent trigger multiplies the previous buy NAV by `0.96` (`×(1 - 4%)`):

| Tranche | Theoretical trigger NAV (`prev × 0.96`) | Cumulative drop from initial buy | Notes |
|---|---|---|---|
| 1st (initial) | 1.0000 (bought once valuation gate passes) | 0% | Initial position starts when percentile ≤ 50% |
| 2nd | `1.0000 × 0.96` = **0.9600** | -4.00% | Buy when 4% below last buy |
| 3rd | `0.9600 × 0.96` = **0.9216** | -7.84% | Note: `0.96 × 0.96`, **NOT** `1 - 2×0.04 = 0.92`! |
| 4th | `0.9216 × 0.96` ≈ **0.8847** | -11.53% | Compound ladder |
| 5th | `× 0.96` ≈ **0.8493** | -15.07% | … |
| 10th | `0.96^9` ≈ **0.6925** (vs initial) | ≈ -30.75% | If an extra step precedes the initial fill: `0.96^10 ≈ 0.6648` (-33.5%) |

- **"Wait below 0.96; if it gaps below 0.96, still buy only once"**: Fills rarely land exactly on 0.96. Lei Niuniu's rule: if price has not reached 0.96, keep waiting; if it plunges through 0.96 (e.g., straight to 0.95), you **still buy only ONE tranche** (not two or three tranches at once). Realized drops at fill are therefore usually slightly larger than 4%.
- **Anchor updates after each fill**: Once confirmed, the next buy trigger is anchored at `latest confirmed buy NAV × 0.96`.

### 1.3 Position sizing, tranches, and capital limits

From Lei Niuniu's Enhanced-edition Q&A:

- **Single-target cap = 40% of total portfolio capital**: Never go all-in on a single fund, even a broad index (e.g., with 1,000,000 RMB total capital, cap any single target at 400,000 RMB). Over-concentration ruins holding discipline.
- **Split into 10 equal tranches for beginners**: Divide the budget allocated to one target into **10 equal parts**. Each 4% trigger buys **1 equal part** (no Martingale doubling) until all 10 are used.
- **Why 10 parts is usually enough**: With `×0.96` compounding per step, deploying all 10 tranches requires an additional drawdown of roughly **one-third (~30.7%–33.5%)** from the initial buy region. Because you start in a low/reasonably-low valuation zone, that already provides a margin of safety for most bear markets.
- **Diversification across markets**: If you prefer broad indices without sector research, diversify across e.g. **China A-shares, Hong Kong stocks, and US stocks** broad indices.

> **Why avoid geometric martingale (e.g., 1.8x or 2x doubling)?** Some modified versions increase each tranche by 1.8x. Starting with 1,000 RMB, the **10th buy alone would cost ~198,000 RMB, and 10 tranches total ~445,000 RMB (~445x the first buy)** — capital most retail investors simply do not have when it matters most. This project defaults to the original **equal-sized tranches** (though amounts are configurable per fund, never forced to escalate).

### 1.4 Take-profit rules: Enhanced vs. Early edition (important)

Confusion online stems from Lei Niuniu teaching two different exit logics at different times. **This project defaults to the Enhanced valuation-based take-profit.**

| Aspect | **Enhanced valuation take-profit (default here)** | **Early video edition (15% + 4% trailing stop)** |
|---|---|---|
| Buy anchor wording | Explicitly **last actual buy point** | Early video used "last low point"; later refined to last buy point |
| Buy valuation filter | **Strict percentile ≤ 50%** (20/50/80 lines) | Later summaries add valuation; early video focused mainly on low valuation |
| Exit trigger | **Valuation percentile crosses above 80% (red line)** | When NAV/price rises **15% above average holding cost**, enter a "profit-taking watch zone" (below 15%: hold, don't buy, don't sell) |
| Execution style | **Scale out in batches, never dump all at once** (implemented here as 3 batches: 1st sells 1/3 of current holdings → 2nd sells 1/2 of remaining → 3rd sells all remaining; advances only when you confirm an actual sell) | Sell when price **pulls back 4% from its post-trigger peak** (locks gains quickly, but can sell you out early in a bull run); after selling, a further 4% drop starts a new DCA cycle |
| Trade-off | Captures big valuation-repair bull runs; may hold long if 80% is never reached | Fast capital turnover and quick profit locking; prone to selling too early ("selling and missing the moon") |

### 1.5 Common misconceptions

1. **Wrong 4% reference**: The 4% drop is measured from your **last buy price**, not your average cost, and not from the day's open.
2. **Linear subtraction instead of `0.96` compounding**: `0.96 → 0.9216` is compounding, not `0.92`. Subtracting 4% of the initial price linearly produces wrong lower rungs.
3. **Buying early on a 2–3% dip**: The discipline is "never buy before 4%". Even if price gaps down multiple rungs between checks, buy at most one tranche per signal.
4. **Averaging down above the 50% gray line**: Even if price fell 10% from your last buy, if valuation percentile rose above 50% (e.g., earnings collapsed pushing PE up), hold only — do not add.
5. **Cash dividends causing "fake 4% drops"**: Ex-dividend NAV drops are not capital losses. This project automatically applies dividend adjustment factors to your NAV anchor so dividends do not trigger false buy signals.
6. **Percentile provider differences**: Different vendors (Wind, Danjuan, Tiantian Fund) treat loss-making constituents and weighting differently for index PE. Combined with weekly vs. daily sampling, percentiles differ slightly. Around **45%–55% (near the 50% gray line)**, cross-check with Lei Niuniu's daily valuation chart if you want strict alignment.

### 1.6 Strengths, limitations, and best-fit market regimes

**Strengths**:
- **Disciplined contrarian behavior**: Buy fear with rules, avoid emotional chasing.
- **Lowers cost basis effectively**: Avoids continuously lifting cost basis during rallies like calendar DCA does.
- **Low maintenance & low fees**: Triggers only on meaningful moves, filtering daily noise.

**Limitations**:
- **Underperforms / lags in a straight-line bull market**: If the index rallies from 30% to 80% percentile without pullbacks, you only ride a small base position and sit on idle cash. It shines in range-bound and bottom-recovery markets.
- **Low capital utilization & long idle periods**: Weeks or months may pass without a trigger.
- **Still loses money after 10 tranches are exhausted**: 10 tranches only cushion ~30%–33% drops. Severe bear markets can go deeper. **Never exceed the 40% single-asset cap, never keep adding outside the plan once exhausted, and only use money you won't need for 3–5+ years.**
- **Valuation traps in structural decliners / cyclicals**: Low PE may reflect peak-cycle earnings or a permanently lower valuation multiple regime (the "10-year percentile" anchor itself becomes less meaningful).

### 1.7 Original rules vs. this project's engineering extensions

To stay transparent with users:

| Topic | Lei Niuniu's original rule | Implementation / extension in this project |
|---|---|---|
| Buy anchor | Last actual buy price, drop 4% per buy | Identical: anchored to **confirmed purchase NAV**; automatically backfilled with the official NAV published that night |
| Valuation gate | 10-year PE percentile zones 20/50/80 (PB for cyclicals) | Identical: local percentile computed from 10-year PE/PB series; stale data (>10 days old) blocks buy alerts automatically |
| Take-profit | Enhanced: batch selling above red line | Implemented as **3 confirmation-driven batches** (1/3 → 1/2 of remaining → all remaining); buying disabled while active; resets after full liquidation |
| Position limit | ≤40% per target; 10 tranches suggested | Default 10 tranches × 1,000 RMB per target (configurable globally and per fund) |
| Check frequency | Flexible (buy when 4% down in low-val zone) | Default **once per trading day at 14:30** (configurable); weekends and A-share holidays skipped automatically |
| Multi-asset anti-duplication | Suggests diversification (e.g., CN/HK/US broad indices), ≤40% per fund | **Extension**: **59 A-share & HK indices grouped into 19 mutually-exclusive sector groups**; at most ONE holding per group, and only one representative recommended per group when multiple are cheap |

---

## 2. System Features

- **Cross-platform local service out of the box**: Pure Python standard library (zero third-party pip dependencies for runtime and Web UI), built-in cross-platform scheduler thread (works on Windows / macOS / Linux / Docker without crontab), auto-generates login password on first launch.
- **53 officially verified OTC A-class funds**: 53 of the 59 indices are pre-mapped to OTC A-class funds strictly verified via Tiantian Fund's official `INDEXCODE` field (excluding USD shares, C-class, enhanced funds, and exchange-traded ETF tickers). The remaining 6 display valuation percentiles only; enter any candidate fund code on the Web UI to auto-verify tracking and enable alerts. Automatic fallback fund suggestion when the primary fund is suspended.
- **Millisecond interactions & mistake recovery**:
  - Pending buys sorted by valuation percentile ascending; one-click copy of fund codes;
  - One-click Confirm Buy/Sell or Dismiss with instant optimistic UI feedback (pure local recalculation in milliseconds) and automatic rollback on error;
  - **Event-sourced ledger**: Undo any wrong entry and the ledger automatically replays remaining transactions to recompute shares, cost, tranche count, and anchors. Calibrate directly against your real broker holdings or export CSV.
- **Interactive valuation charts**: True time-scale axis over 10 years with 20/50/80 percentile lines, year ticks, hover/touch tooltips, and buy/sell point markers.
- **Security**: `scrypt` salted password hashing (`secrets.json` with 0600 permissions), HMAC-signed HttpOnly cookies, dual CSRF verification, login rate limiting; automatic sub-path prefix adaptation behind Nginx reverse proxy (e.g., `/dingtou/`).

---

## 3. Quick Start (Cross-platform Local Service / Docker / Server)

### Option 1: Windows local service

Double-click **`start_local.bat`** in the project root. Your browser opens `http://127.0.0.1:18080` automatically. Close the console window to stop; double-click again to resume with your saved ledger.

Or from the command line (Windows / macOS / Linux):

```bash
python run_local.py                             # default http://127.0.0.1:18080
python run_local.py --host 0.0.0.0 --port 8080   # accessible from other LAN devices
```

### Option 2: macOS / Linux terminal

```bash
chmod +x start_local.sh
./start_local.sh
# or
python3 run_local.py --host 127.0.0.1 --port 18080
```

### Option 3: Docker / NAS / Docker Desktop

`Dockerfile`, `.dockerignore`, and `docker-compose.yml` are included:

```bash
# Optional: create a local .env file (gitignored) with:
#   PUSHPLUS_TOKEN=your_pushplus_token
#   FUND_ADMIN_PASSWORD=your_desired_password
docker compose up -d --build
```

Open `http://localhost:18080`. Ledger and cache persist in host `./data`. If `FUND_ADMIN_PASSWORD` is not set, run `docker logs fund-dingtou` to read the auto-generated initial password.

### Option 4: Linux server (built-in scheduler or cron)

The built-in scheduler runs automatically with `run_local.py`. If you prefer system crontab, either works safely together thanks to a non-blocking file lock and per-date idempotency:

```cron
30 14 * * 1-5 cd /path/to/4-FDCTool && /usr/bin/python3 -m src.run_check --mode auto >> logs/check.log 2>&1
30 21 * * 1-5 cd /path/to/4-FDCTool && /usr/bin/python3 -m src.run_check --settle-only >> logs/settle.log 2>&1
```

Behind an Nginx reverse proxy on a sub-path (e.g., `https://example.com/dingtou/` → `http://127.0.0.1:18080`), `/dingtou` prefixes are handled automatically. Set `"public_url"` in `config.json` to include a clickable link in WeChat alerts.

### Optional remote deploy helper (for managing a Linux server)

`deploy_remote.py` uploads code from a Windows machine to a Linux server (requires `paramiko`, install via `pip install -r requirements-local.txt`). Credentials come from env vars `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_PASS` or local `.local/server.env` (gitignored):

```bash
python deploy_remote.py deploy
python deploy_remote.py init-secrets
python deploy_remote.py install-cron
python deploy_remote.py start-web
python deploy_remote.py status
```

---

## 4. Configuration & Environment Variables

### Environment Variables

| Variable | Description |
|---|---|
| `PUSHPLUS_TOKEN` | PushPlus token (note: PushPlus requires real-name verification on your account, otherwise API returns error `905`) |
| `FUND_ADMIN_PASSWORD` | Initial password used when `secrets.json` is first created (auto-generated random password if unset) |
| `FUND_HOST` / `FUND_PORT` | Bind host & port (defaults `127.0.0.1` / `18080` via `run_local.py`; `0.0.0.0` in Docker) |

### `config.json` Key Parameters

| Field | Default | Description |
|---|---|---|
| `check_time` | `"14:30"` | Daily trading-day check time (weekends and A-share holidays skipped) |
| `settle_time` | `"21:30"` | Nightly silent NAV settlement time |
| `drop_pct` | `0.04` | Buy-the-dip threshold (4%) |
| `buy_max_percentile` | `50` | Max valuation percentile allowed to buy |
| `tp_percentile` | `80` | Red-line valuation percentile that starts batch take-profit |
| `tp_batches` | `3` | Number of take-profit batches |
| `default_tranche_amount` | `1000` | Default amount per tranche (RMB) |
| `default_max_tranches` | `10` | Default max tranches per target |
| `repeat_unconfirmed_daily` | `false` | `false`: don't re-push unconfirmed signals daily (they stay visible on Web); `true`: push whenever triggered each day |
| `builtin_scheduler` | `true` | Enable built-in scheduler thread (keep `true` for local/Docker) |
| `public_url` | `""` | Public access URL appended as clickable link in WeChat messages |

Per-fund overrides (`tranche_amount`, `max_tranches`, `priority`, `enabled`) are supported both in `config.json` and directly on the Web UI.

---

## 5. Data Sources & Methodology Notes

| Data | Source | Notes |
|---|---|---|
| 10-year PE/PB series | **Danjuan Fund** (Xueqiu subsidiary, `danjuanfunds.com`) | Local percentile calculation (~516 weekly points) and 20/50/80 quantile lines |
| Fund NAV & subscription status | **Tiantian Fund / Eastmoney** (`api.fund.eastmoney.com`) | Official fund company NAVs republished by the licensed sales platform; used for nightly share settlement |
| Fund tracking index code, size, fee | **Tiantian Fund official profile API** (`fundmobapi.eastmoney.com`) | Strict `INDEXCODE` verification to prevent mismatching fund and index |
| Real-time intraday quotes | **Tencent Finance** (`qt.gtimg.cn`, primary), **Eastmoney `push2`** (fallback) | Used only to estimate intraday NAV at 14:30; official NAV backfill governs accounting |

Notes:
- These are public read-only endpoints used by the platforms' own frontends; they carry no external SLA and may rate-limit or change. Built-in safeguards include staleness blocks on valuation, local cache fallback, and automatic retries.
- Different vendors compute index PE differently and sampling frequencies differ; near boundary lines (especially the 50% gray line), cross-check with another source if precision matters.

---

## 6. Tests & Project Structure

Run tests (pure standard library `unittest`, zero dependencies):

```bash
python -m unittest discover -s tests -v
```

Structure:

```text
run_local.py            # Cross-platform local entry point (scheduler + auto secret init)
start_local.bat         # Windows one-click launcher
start_local.sh          # macOS / Linux launcher
Dockerfile              # Zero-dependency container build
docker-compose.yml      # Compose setup with persistent volumes
config.json             # Default 59-index pool & strategy parameters (no secrets)
deploy_remote.py        # Optional remote Linux deployment helper (paramiko)
src/
  core.py               # Pure-function strategy engine
  datasources.py        # Valuation, quote, NAV and fund profile fetchers
  ledger.py             # Event-sourced ledger, replay, NAV settlement, locks, backups
  notify.py             # PushPlus Markdown alerts
  run_check.py          # Scheduled check engine
  webapp.py             # Standard-library HTTP server, auth, API & built-in scheduler
  web_guard.sh          # Linux single-instance process guard
  static/               # Vanilla HTML/CSS/JS SPA
tests/                  # Unit tests
```

---

## 7. Disclaimer

- This project is an independent personal investing discipline aid and is **not affiliated with or endorsed by** "研究员雷牛牛", Tiantian Fund, Danjuan, Tencent, or PushPlus.
- The 4% DCA rules summarize historical discipline, not guaranteed returns. Historical valuation percentiles do not predict future performance; undervalued assets can remain cheap or re-rate permanently lower.
- Investing involves risk. Use only long-term idle capital, respect position limits, and make your own decisions.
