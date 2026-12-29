/* 4% 定投策略跟踪系统 - 前端交互（原生 JS，零外部依赖） */
(function () {
  "use strict";

  // 从当前页面路径推导 base（支持 / 和 /dingtou/ 两种入口）
  var pathNow = window.location.pathname || "/";
  var BASE = pathNow.indexOf("/dingtou") === 0 ? "/dingtou" : "";
  var CSRF = null;
  var snap = null;
  var fullConfig = null;
  var tradesData = null;
  var currentTab = "dash";
  var poolEdits = {};   // index_code -> {enabled, priority, tranche_amount, max_tranches}
  var groupOrders = {}; // group -> [index_codes]

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    if (s === null || s === undefined) return "";
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function fmtMoney(v) {
    if (v === null || v === undefined || isNaN(v)) return "-";
    return Number(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function fmtNum(v, d) {
    if (v === null || v === undefined || v === "" || isNaN(v)) return "-";
    return Number(v).toFixed(d === undefined ? 2 : d);
  }
  function uid() {
    return "xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = Math.random() * 16 | 0;
      return (c === "x" ? r : (r & 0x3 | 0x8)).toString(16);
    });
  }

  // 兼容 HTTPS 与内网 HTTP 的复制到剪贴板
  function copyText(text, label) {
    function done(ok) {
      if (ok) toast("已复制" + (label ? label + " " : "") + "：" + text, "ok");
      else toast("复制失败，请长按手动复制：" + text, "err");
    }
    function fallbackCopy() {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.top = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try {
        var ok = document.execCommand("copy");
        document.body.removeChild(ta);
        done(ok);
      } catch (e) {
        document.body.removeChild(ta);
        done(false);
      }
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () { fallbackCopy(); });
    } else {
      fallbackCopy();
    }
  }

  function codeTag(code, label) {
    if (!code || code === "-") return '<span class="muted">-</span>';
    return '<span class="code-copy" data-copy="' + esc(code) + '" title="点击复制基金代码" role="button">' + esc(code) + ' <span class="copy-ico">📋</span></span>';
  }

  var toastTimer = null;
  function toast(msg, type) {
    var t = $("toast");
    t.textContent = msg;
    t.className = "toast " + (type === "ok" ? "ok" : type === "err" ? "err" : "");
    t.style.display = "block";
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.style.display = "none"; }, 4200);
  }

  function api(url, method, body) {
    var headers = { "Accept": "application/json" };
    if (method && method !== "GET") {
      headers["Content-Type"] = "application/json";
      headers["X-Requested-With"] = "XMLHttpRequest";
      if (CSRF) headers["X-CSRF-Token"] = CSRF;
    }
    return fetch(BASE + url, {
      method: method || "GET",
      headers: headers,
      credentials: "same-origin",
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, msg: "响应解析失败 (" + r.status + ")" }; }).then(function (j) {
        if (r.status === 401 && url !== "/api/login" && url !== "/api/session") {
          showLogin();
        }
        return j;
      });
    });
  }

  function showLogin() {
    $("loginOverlay").style.display = "flex";
    setTimeout(function () { $("loginPassword").focus(); }, 50);
  }
  function hideLogin() {
    $("loginOverlay").style.display = "none";
    $("loginPassword").value = "";
    $("loginError").textContent = "";
  }

  function doLogin() {
    var pw = $("loginPassword").value;
    if (!pw) { $("loginError").textContent = "请输入密码"; return; }
    $("loginBtn").disabled = true;
    api("/api/login", "POST", { password: pw }).then(function (r) {
      $("loginBtn").disabled = false;
      if (r.ok) {
        CSRF = r.csrf_token;
        hideLogin();
        initApp();
      } else {
        $("loginError").textContent = r.msg || "登录失败";
      }
    }).catch(function (e) {
      $("loginBtn").disabled = false;
      $("loginError").textContent = "网络错误：" + e;
    });
  }

  function switchTab(tab) {
    currentTab = tab;
    var btns = document.querySelectorAll(".tab-btn");
    btns.forEach(function (b) { b.classList.toggle("active", b.getAttribute("data-tab") === tab); });
    ["dash", "pool", "trades", "settings"].forEach(function (k) {
      $("tab-" + k).classList.toggle("active", k === tab);
    });
    if (tab === "pool") loadPoolConfig();
    if (tab === "trades") loadTrades();
    if (tab === "settings") loadSettings();
  }

  // ---------------- 数据加载 ----------------

  function loadOverview(refresh) {
    var url = "/api/overview" + (refresh ? "?refresh=1" : "");
    return api(url, "GET").then(function (r) {
      if (!r.ok) { toast(r.msg || "加载失败", "err"); return; }
      snap = r.snapshot;
      renderDash();
    });
  }

  function loadAllStatic() {
    return Promise.all([
      api("/api/config", "GET"),
      api("/api/trades", "GET")
    ]).then(function (arr) {
      if (arr[0].ok) fullConfig = arr[0].config;
      if (arr[1].ok) tradesData = arr[1];
      fillFundSelects();
    });
  }

  function initApp() {
    Promise.all([loadAllStatic(), loadOverview(false)]).then(function () {});
  }

  // ---------------- 仪表盘渲染 ----------------

  function renderDash() {
    if (!snap) return;
    var s = snap.summary || {};
    var cfg = snap.config_view || {};
    var buyMax = cfg.buy_max_percentile || 50;
    var tpPct = cfg.tp_percentile || 80;

    $("snapshotMeta").innerHTML =
      "快照生成时间：<b>" + esc(snap.generated_at) + "</b> ｜ 定时检查：每个交易日（周一至周五，节假日休市除外） <b>" +
      esc(cfg.check_time || "14:30") + "</b>，满足条件才推微信（无信号不推送） ｜ 规则：分位≤" + esc(buyMax) + "% 且较上次买入跌≥" +
      esc(Math.round((cfg.drop_pct || 0.04) * 100)) + "% 加仓；分位>" + esc(tpPct) + "% 分批止盈 ｜ 待净值回填笔数：<b>" +
      esc(snap.pending_nav_count || 0) + "</b>（每晚 21:30 自动回填）";

    var pnlClass = (s.total_pnl_est || 0) >= 0 ? "up" : "down";
    $("statGrid").innerHTML = [
      statCard("持仓标的 / 占用赛道组", (s.holding_funds_count || 0) + " 只", "已占用互斥组 " + (s.occupied_groups_count || 0) + " / " + (s.enabled_groups_count || 0) + " 组（同组不重复建仓）"),
      statCard("持仓总市值（估算）", fmtMoney(s.total_market_value_est) + " 元", "持仓成本合计 " + fmtMoney(s.total_cost) + " 元"),
      statCard("浮动盈亏（估算）", '<span class="' + pnlClass + '">' + ((s.total_pnl_est || 0) >= 0 ? "+" : "") + fmtMoney(s.total_pnl_est) + " 元</span>",
        (s.total_pnl_pct_est !== null && s.total_pnl_pct_est !== undefined ? (s.total_pnl_pct_est >= 0 ? "+" : "") + s.total_pnl_pct_est + "%" : "-")),
      statCard("累计已实现盈亏", fmtMoney(s.total_realized_pnl) + " 元", "历次止盈/卖出落袋收益累计"),
      statCard("标的池规模（全覆盖）", (s.total_funds_count || 59) + " 个指数", "已配核验基金可推送 " + (s.ready_funds_count || 0) + " 个；开启提醒 " + (s.enabled_funds_count || 0) + " 个"),
      statCard("待处理信号", (s.pending_signals_count || 0) + " 个", "确认已买卖或点忽略后清除")
    ].join("");

    renderPendingSignals();
    renderFundTable();
  }

  function statCard(label, valueHtml, foot) {
    return '<div class="stat-card"><div class="stat-label">' + esc(label) + '</div><div class="stat-value">' + valueHtml + '</div><div class="stat-foot">' + esc(foot) + '</div></div>';
  }

  function renderPendingSignals() {
    if (!snap) return;
    var items = (snap.funds || []).filter(function (x) { return !!x.pending_signal; });
    // 待买入按估值分位从小到大排序（越便宜越靠前）；止盈卖出排在买入后面按批次顺序
    items.sort(function (a, b) {
      var pa = a.pending_signal, pb = b.pending_signal;
      var ab = pa.type === "BUY", bb = pb.type === "BUY";
      if (ab && !bb) return -1;
      if (!ab && bb) return 1;
      if (ab && bb) {
        var va = (a.val_pct === null || a.val_pct === undefined) ? 9999 : Number(a.val_pct);
        var vb = (b.val_pct === null || b.val_pct === undefined) ? 9999 : Number(b.val_pct);
        if (va !== vb) return va - vb;
        return (a.group < b.group ? -1 : a.group > b.group ? 1 : 0);
      }
      return (pa.batch_no || 0) - (pb.batch_no || 0);
    });
    var today = snap.today || "";
    var body = $("pendingBody");
    if (!items.length) {
      body.innerHTML = '<div class="muted" style="padding:10px 0;">✅ 当前没有待处理的买卖信号。系统会在每个交易日 ' + esc((snap.config_view || {}).check_time || "14:30") + ' 自动检查，满足条件时推送微信并在本区置顶展示。</div>';
      return;
    }
    var buyCount = items.filter(function (x) { return x.pending_signal.type === "BUY"; }).length;
    var sortTip = buyCount > 1 ? '<div class="small muted mb8">💡 待买入信号已按<strong>估值分位从小到大</strong>排列（越便宜越靠前，共 ' + buyCount + ' 笔）；点击基金代码可直接复制。</div>' : '<div class="small muted mb8">💡 点击基金代码可直接复制到天天基金搜索。</div>';
    var html = sortTip + '<div class="signal-grid">';
    items.forEach(function (x) {
      var ps = x.pending_signal;
      var isBuy = ps.type === "BUY";
      var isToday = ps.signal_date === today;
      var badge = isBuy
        ? '<span class="badge ' + (ps.is_first_buy ? "badge-green" : "badge-blue") + '">' + (ps.is_first_buy ? "首仓买入" : "4%加仓买入") + '</span>'
        : '<span class="badge badge-red">止盈卖出 第' + esc(ps.batch_no) + '/' + esc(ps.tp_batches) + '批</span>';
      if (isToday) badge += ' <span class="badge badge-orange">今日触发</span>';
      else badge += ' <span class="badge badge-gray">待确认·' + esc(ps.signal_date) + '</span>';

      html += '<div class="signal-card ' + (isBuy ? "" : "sell") + '">';
      html += '<div class="signal-top"><div><div class="signal-name">' + esc(x.name) + '</div><div class="signal-meta">' + esc(x.group_name) + '</div></div><div>' + badge + '</div></div>';

      var actFundCode = ps.suggest_fund_code || x.fund_code;
      var actFundName = ps.suggest_fund_name || x.fund_name;
      html += '<div class="signal-meta mt8">交易基金：' + codeTag(actFundCode) + ' <b>' + esc(actFundName) + '</b></div>';
      html += '<div class="signal-meta">估值：' + esc(x.valuation_type) + ' 分位 <b>' + esc(x.val_pct) + '%</b>（' + esc(x.val_zone) + '）' +
        (x.drop_since_anchor_pct !== null ? ' ｜ 距锚点 ' + x.drop_since_anchor_pct + '%' : '') + '</div>';

      if (isBuy) {
        var amt = ps.amount || x.tranche_amount || 1000;
        html += '<div class="signal-action">建议买入 ' + esc(amt) + ' 元（1 份）</div>';
        html += '<div class="signal-controls"><label class="small">金额：</label><input class="input inline-input" type="number" id="amt-' + esc(x.index_code) + '" value="' + esc(amt) + '"><span class="small muted">元</span></div>';
      } else {
        var sh = ps.suggested_shares || 0;
        html += '<div class="signal-action">建议卖出约 ' + esc(sh) + ' 份' + (ps.amount_est ? '（≈' + esc(Math.round(ps.amount_est)) + ' 元）' : '') + '</div>';
        html += '<div class="signal-controls"><label class="small">卖出份额：</label><input class="input inline-input" type="number" step="0.01" id="sh-' + esc(x.index_code) + '" value="' + esc(sh) + '"><span class="small muted">份</span></div>';
      }
      html += '<div class="signal-reason mt8">' + esc(ps.reason || "") + '</div>';
      if (x.sg_status && x.sg_status !== "开放申购") {
        html += '<div class="small mb8" style="color:var(--orange);font-weight:600;">⚠️ 申购状态：' + esc(x.sg_status) + '（下单前请确认限额）</div>';
      }
      html += '<div class="signal-controls">';
      html += '<button class="btn btn-green btn-sm" data-action="confirm" data-key="' + esc(x.index_code) + '" data-kind="' + (isBuy ? "BUY" : "SELL") + '">✔ 我已' + (isBuy ? "买入" : "卖出") + '（点此记账）</button>';
      html += '<button class="btn btn-sm" data-action="edit-trade" data-key="' + esc(x.index_code) + '">填净值/份额</button>';
      if (isBuy) {
        html += '<button class="btn btn-sm" data-action="dismiss" data-key="' + esc(x.index_code) + '">忽略本次</button>';
      }
      html += '</div>';
      html += '</div>';
    });
    html += '</div>';
    body.innerHTML = html;
  }

  function renderFundTable() {
    if (!snap) return;
    var cfg = snap.config_view || {};
    var buyMax = cfg.buy_max_percentile || 50;
    var tpPct = cfg.tp_percentile || 80;

    // 初始化赛道组下拉
    var gf = $("groupFilter");
    var curG = gf.value;
    var groups = [];
    (snap.funds || []).forEach(function (x) {
      if (groups.indexOf(x.group) < 0) groups.push(x.group);
    });
    var groupNames = {};
    (snap.funds || []).forEach(function (x) { groupNames[x.group] = x.group_name; });
    gf.innerHTML = '<option value="">全部赛道组</option>' + groups.map(function (g) {
      return '<option value="' + esc(g) + '">' + esc(g) + ' ' + esc(groupNames[g]) + '</option>';
    }).join("");
    gf.value = curG || "";

    var kw = ($("searchInput").value || "").trim().toLowerCase();
    var fg = gf.value || "";
    var fs = $("statusFilter").value || "all";
    var sort = $("sortSelect").value || "group";

    var list = (snap.funds || []).filter(function (x) {
      if (fg && x.group !== fg) return false;
      if (kw) {
        var hay = (x.name + " " + x.index_code + " " + x.fund_code + " " + x.fund_name).toLowerCase();
        if (hay.indexOf(kw) < 0) return false;
      }
      if (fs === "enabled" && !x.enabled) return false;
      if (fs === "holding" && !(x.shares > 0)) return false;
      if (fs === "buyable" && !(x.val_pct !== null && x.val_pct <= buyMax)) return false;
      if (fs === "low20" && !(x.val_pct !== null && x.val_pct < 20)) return false;
      if (fs === "high" && !(x.val_pct !== null && x.val_pct > tpPct)) return false;
      return true;
    });

    list.sort(function (a, b) {
      if (sort === "pct_asc") return (a.val_pct === null ? 999 : a.val_pct) - (b.val_pct === null ? 999 : b.val_pct);
      if (sort === "pct_desc") return (b.val_pct === null ? -1 : b.val_pct) - (a.val_pct === null ? -1 : a.val_pct);
      if (sort === "pnl_desc") return (b.pnl_est || 0) - (a.pnl_est || 0);
      return (a.group < b.group ? -1 : a.group > b.group ? 1 : (a.priority - b.priority));
    });

    var html = "";
    list.forEach(function (x) {
      var pctPos = x.val_pct === null ? 0 : Math.max(0, Math.min(100, x.val_pct));
      var histTag = x.history_relaxed ? '<span class="badge badge-orange" title="样本不足7年放宽项">样本' + esc(x.history_years) + '年</span>' : '';
      var relTag = x.signal_ready ? '' : ' <span class="badge badge-gray">仅展示</span>';
      var pnlHtml = x.shares > 0
        ? '<div>' + fmtNum(x.shares, 2) + ' 份</div><div class="' + ((x.pnl_est || 0) >= 0 ? "up" : "down") + '">' + (x.pnl_pct_est !== null ? (x.pnl_pct_est >= 0 ? "+" : "") + x.pnl_pct_est + "%" : "-") + '</div>'
        : '<span class="muted">空仓</span>';
      var nextLine = "";
      if (x.shares > 0 && x.next_buy_trigger_nav) {
        nextLine = '<div class="small muted">下一档参考净值 ≤ ' + x.next_buy_trigger_nav.toFixed(4) + '</div>';
      }
      var enableBtn = x.enabled
        ? '<button class="btn btn-sm" data-action="toggle" data-key="' + esc(x.index_code) + '" data-val="0">停用提醒</button>'
        : '<button class="btn btn-sm btn-primary" data-action="toggle" data-key="' + esc(x.index_code) + '" data-val="1">开启提醒</button>';
      html += '<tr>';
      html += '<td><div class="small"><b>' + esc(x.group) + '</b> ' + esc(x.group_name) + '</div>' + (x.signal_ready && !x.enabled ? '<span class="badge badge-gray">未开启</span>' : '') + '</td>';
      html += '<td><div style="font-weight:600;">' + esc(x.name) + ' <span class="small muted">(' + esc(x.valuation_type) + ')</span></div><div class="small muted" style="margin-top:2px;">' + (x.fund_code ? codeTag(x.fund_code) + ' ' : '') + esc(x.fund_name || "未配基金") + '</div>' + (x.track_target ? '<div class="small muted">跟踪:' + esc(x.track_target) + '</div>' : '') + '</td>';
      html += '<td><div><b>' + (x.val_pct !== null ? x.val_pct + "%" : "-") + '</b> <span class="small muted">' + esc(x.val_val || "") + '</span></div>' +
        '<div class="pct-bar"><div class="pct-dot" style="left:' + pctPos + '%"></div></div><div class="small muted">' + esc(x.val_date || "") + ' ' + histTag + '</div></td>';
      html += '<td><span class="badge badge-' + esc(x.zone_color) + '">' + esc(x.val_zone) + '</span></td>';
      html += '<td><b>' + esc(x.tranches_used) + '</b> / ' + esc(x.max_tranches) + '<div class="small muted">' + fmtMoney(x.tranche_amount) + '元/份</div></td>';
      html += '<td>' + pnlHtml + '</td>';
      html += '<td><div style="white-space:normal;min-width:180px;">' + esc(x.status_text) + '</div>' + nextLine + '</td>';
      html += '<td><div class="toolbar" style="gap:4px;">' + enableBtn +
        '<button class="btn btn-sm" data-action="edit-trade" data-key="' + esc(x.index_code) + '">记一笔</button>' +
        '<button class="btn btn-sm" data-action="chart" data-key="' + esc(x.index_code) + '">走势</button></div></td>';
      html += '</tr>';
    });
    if (!html) html = '<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">没有符合筛选条件的标的</td></tr>';
    $("fundTableBody").innerHTML = html;
  }

  // ---------------- 标的池管理 ----------------

  function loadPoolConfig() {
    return api("/api/config", "GET").then(function (r) {
      if (!r.ok) { toast(r.msg || "加载配置失败", "err"); return; }
      fullConfig = r.config;
      poolEdits = {};
      groupOrders = {};
      renderPool();
    });
  }

  function renderPool() {
    if (!fullConfig) return;
    var groups = [];
    var byGroup = {};
    fullConfig.funds.forEach(function (f) {
      if (!byGroup[f.group]) {
        byGroup[f.group] = [];
        groups.push({ key: f.group, name: f.group_name, obs: !!f.observation_group });
      }
      byGroup[f.group].push(f);
    });
    groups.sort(function (a, b) { return a.key < b.key ? -1 : a.key > b.key ? 1 : 0; });

    var html = "";
    groups.forEach(function (g) {
      var arr = byGroup[g.key].slice().sort(function (a, b) { return (a.priority || 99) - (b.priority || 99); });
      groupOrders[g.key] = arr.map(function (x) { return x.index_code; });
      var onCount = arr.filter(function (x) { return poolEdits[x.index_code] ? poolEdits[x.index_code].enabled : x.enabled; }).length;
      html += '<div class="group-card">';
      html += '<div class="group-head"><div class="group-title">' + esc(g.key) + ' · ' + esc(g.name) +
        (g.obs ? ' <span class="badge badge-orange">观察池</span>' : '') +
        ' <span class="small muted">（共 ' + arr.length + ' 个指数，同组互斥最多持 1 只）</span></div>' +
        '<div class="small muted">本组开启提醒 ' + onCount + ' / ' + arr.length + ' 个</div></div>';
      arr.forEach(function (f, idx) {
        var ed = poolEdits[f.index_code] || {};
        var en = ed.enabled !== undefined ? ed.enabled : f.enabled;
        var pri = ed.priority !== undefined ? ed.priority : (idx + 1);
        var amt = ed.tranche_amount !== undefined ? ed.tranche_amount : (f.tranche_amount || 1000);
        var mx = ed.max_tranches !== undefined ? ed.max_tranches : (f.max_tranches || 10);
        html += '<div class="pool-row" data-idx="' + esc(f.index_code) + '">';
        html += '<div class="pool-main">';
        html += '<div class="pool-name">' + esc(f.name) + ' <span class="small muted">(' + esc(f.index_code) + ' · ' + esc(f.valuation_type) + ')</span> ' +
          (f.history_relaxed ? '<span class="badge badge-orange">历史<7年放宽</span>' : '') + '</div>';
        html += '<div class="pool-sub">对应基金：' + codeTag(f.fund_code) + ' <b>' + esc(f.fund_name || "") + '</b>' +
          (f.track_target ? ' ｜ 跟踪标的：' + esc(f.track_target) : '') +
          (f.signal_ready ? ' ｜ <span style="color:var(--green)">✔已核验</span>' : ' ｜ <span style="color:var(--orange)">未核验场外基金·仅展示</span>') + '</div>';
        html += '<div class="pool-sub">可换同指数基金代码：<input class="input inline-input" style="width:120px;" type="text" maxlength="6" data-pfield="fund_code" data-key="' + esc(f.index_code) + '" placeholder="' + esc(f.fund_code || "基金代码") + '" value=""></div>';
        html += '</div>';
        html += '<div class="pool-controls">';
        html += '<label class="small"><input type="checkbox" data-pfield="enabled" data-key="' + esc(f.index_code) + '"' + (en ? " checked" : "") + '> 开启提醒</label>';
        html += '<span class="small muted">优先级</span><input class="input inline-input" style="width:62px;" type="number" data-pfield="priority" data-key="' + esc(f.index_code) + '" value="' + esc(pri) + '">';
        html += '<span class="small muted">每份</span><input class="input inline-input" type="number" data-pfield="tranche_amount" data-key="' + esc(f.index_code) + '" value="' + esc(amt) + '"><span class="small muted">元</span>';
        html += '<span class="small muted">上限</span><input class="input inline-input" style="width:62px;" type="number" data-pfield="max_tranches" data-key="' + esc(f.index_code) + '" value="' + esc(mx) + '"><span class="small muted">份</span>';
        html += '</div></div>';
      });
      html += '</div>';
    });
    $("poolGroupsContainer").innerHTML = html;
  }

  function collectPoolPayload() {
    var updates = [];
    Object.keys(poolEdits).forEach(function (k) {
      var u = { index_code: k };
      Object.assign(u, poolEdits[k]);
      updates.push(u);
    });
    // 清理掉空 fund_code（未修改的）
    updates.forEach(function (u) {
      if (u.fund_code === "" || u.fund_code === undefined) delete u.fund_code;
    });
    var prOrder = {};
    Object.keys(groupOrders).forEach(function (g) {
      var pairs = [];
      (fullConfig.funds || []).forEach(function (f) {
        if (f.group !== g) return;
        var pri = poolEdits[f.index_code] && poolEdits[f.index_code].priority !== undefined
          ? Number(poolEdits[f.index_code].priority) : Number(f.priority || 99);
        pairs.push({ code: f.index_code, pri: pri });
      });
      pairs.sort(function (a, b) { return a.pri - b.pri; });
      prOrder[g] = pairs.map(function (p) { return p.code; });
    });
    return { funds: updates, priority_order: prOrder };
  }

  // ---------------- 成交流水 ----------------

  function fillFundSelects() {
    if (!fullConfig || !fullConfig.funds) return;
    var opts = fullConfig.funds.map(function (f) {
      return '<option value="' + esc(f.index_code) + '">' + esc(f.name) + ' (' + esc(f.fund_code) + ')</option>';
    }).join("");
    $("mtFund").innerHTML = opts;
    $("calFund").innerHTML = opts;
    var today = new Date();
    var pad = function (n) { return n < 10 ? "0" + n : "" + n; };
    $("mtDate").value = today.getFullYear() + "-" + pad(today.getMonth() + 1) + "-" + pad(today.getDate());
  }

  function loadTrades() {
    return Promise.all([api("/api/trades", "GET"), api("/api/config", "GET")]).then(function (arr) {
      if (arr[1].ok) fullConfig = arr[1].config;
      fillFundSelects();
      if (!arr[0].ok) return;
      tradesData = arr[0];
      var nameMap = {};
      (fullConfig.funds || []).forEach(function (f) { nameMap[f.index_code] = f.name; });
      var kindMap = { BUY: '<span class="badge badge-blue">买入</span>', SELL: '<span class="badge badge-red">卖出</span>', CALIBRATE: '<span class="badge badge-orange">校准</span>' };
      var html = "";
      (tradesData.trades || []).forEach(function (t) {
        var stHtml = t.status === "PENDING_NAV"
          ? '<span class="badge badge-orange">待净值回填</span>'
          : '<span class="badge badge-green">已确认</span>';
        var extra = t.kind === "CALIBRATE" ? '<div class="small muted">校准份额 ' + esc(t.target_shares) + '</div>' : "";
        html += '<tr>';
        html += '<td>' + esc(t.seq) + '</td><td>' + esc(t.created_at) + '</td><td>' + (kindMap[t.kind] || esc(t.kind)) + '</td>';
        html += '<td><b>' + esc(nameMap[t.fund_key] || t.fund_key) + '</b><div class="small muted">' + esc(t.fund_name) + ' ' + codeTag(t.fund_code) + '</div>' + extra + '</td>';
        html += '<td>' + fmtMoney(t.amount) + '</td><td>' + fmtNum(t.shares, 2) + '</td><td>' + (t.nav ? Number(t.nav).toFixed(4) : "-") + '</td>';
        html += '<td>' + stHtml + '</td><td>' + esc(t.confirm_nav_date || "") + '</td><td style="white-space:normal;max-width:200px;" class="small">' + esc(t.note || "") + '</td>';
        html += '<td><button class="btn btn-danger btn-sm" data-action="del-trade" data-key="' + esc(t.trade_id) + '">撤销</button></td></tr>';
      });
      if (!html) html = '<tr><td colspan="11" class="muted" style="text-align:center;padding:24px;">暂无成交记录。收到信号后可直接在仪表盘点【我已买入】一键记账，或在这里手动补记。</td></tr>';
      $("tradeTableBody").innerHTML = html;
    });
  }

  // ---------------- 设置 ----------------

  function loadSettings() {
    api("/api/config", "GET").then(function (r) {
      if (!r.ok) return;
      fullConfig = r.config;
      $("cfgTime").value = fullConfig.check_time || "14:30";
      $("cfgAmount").value = fullConfig.default_tranche_amount || 1000;
      $("cfgMaxTranches").value = fullConfig.default_max_tranches || 10;
      $("cfgDropPct").value = (Number(fullConfig.drop_pct || 0.04) * 100).toFixed(2).replace(/\.00$/, "");
      $("cfgBuyMax").value = fullConfig.buy_max_percentile || 50;
      $("cfgTpPct").value = fullConfig.tp_percentile || 80;
      $("cfgRepeat").checked = !!fullConfig.repeat_unconfirmed_daily;
      $("cfgPushEnabled").checked = fullConfig.pushplus_enabled !== false;
    });
  }

  // ---------------- 弹窗：记一笔 / 走势 ----------------

  function openModal(title, html) {
    $("modalTitle").textContent = title;
    $("modalBody").innerHTML = html;
    $("modalMask").style.display = "flex";
  }
  function closeModal() { $("modalMask").style.display = "none"; }

  function openEditTradeModal(fundKey, defaultKind) {
    var item = null;
    (snap.funds || []).forEach(function (x) { if (x.index_code === fundKey) item = x; });
    if (!item) return;
    var ps = item.pending_signal || {};
    var kind = defaultKind || (ps.type === "SELL_TP" ? "SELL" : "BUY");
    var amtVal = kind === "BUY" ? (ps.amount || item.tranche_amount || 1000) : "";
    var shVal = kind === "SELL" ? (ps.suggested_shares || "") : "";
    var today = snap.today || "";
    openModal("登记成交 · " + item.name + "（" + item.fund_code + "）",
      '<div class="form-grid">' +
      '<div class="form-item"><label>方向</label><select id="mKind" class="input"><option value="BUY"' + (kind === "BUY" ? " selected" : "") + '>买入</option><option value="SELL"' + (kind === "SELL" ? " selected" : "") + '>卖出</option></select></div>' +
      '<div class="form-item"><label>金额（元）</label><input id="mAmount" class="input" type="number" value="' + esc(amtVal) + '" placeholder="买填金额，卖可留空按份额"></div>' +
      '<div class="form-item"><label>份额（按份额卖/买填这里）</label><input id="mShares" class="input" type="number" step="0.01" value="' + esc(shVal) + '" placeholder="可留空"></div>' +
      '<div class="form-item"><label>成交净值（已知填；留空则今晚自动回填）</label><input id="mNav" class="input" type="number" step="0.0001" placeholder="如 1.2345"></div>' +
      '<div class="form-item"><label>申购/赎回提交日期</label><input id="mDate" class="input" type="date" value="' + esc(today) + '"></div>' +
      '<div class="form-item"><label>提交时间（15:00前按当日净值）</label><input id="mTime" class="input" type="time" value="14:40"></div>' +
      '<div class="form-item"><label>确认净值日（特殊假日可指定，默认自动推算）</label><input id="mConfirmDate" class="input" type="date" value=""></div>' +
      '<div class="form-item"><label>备注（可选）</label><input id="mNote" class="input" type="text" placeholder="如 天天基金手动买入"></div>' +
      '</div>' +
      '<label class="small mt8" style="display:block;"><input type="checkbox" id="mAdvTp"' + (kind === "SELL" ? " checked" : "") + '> 本次卖出属于分批止盈（推进止盈批数）</label>' +
      '<div class="mt8" style="display:flex;gap:8px;justify-content:flex-end;"><button class="btn" id="mCancelBtn">取消</button><button class="btn btn-primary" id="mSubmitBtn">确认提交记账</button></div>'
    );
    $("mCancelBtn").onclick = closeModal;
    $("mSubmitBtn").onclick = function () {
      var payload = {
        fund_key: fundKey,
        trade_kind: $("mKind").value,
        amount: $("mAmount").value ? Number($("mAmount").value) : null,
        shares: $("mShares").value ? Number($("mShares").value) : null,
        nav: $("mNav").value ? Number($("mNav").value) : null,
        order_date: $("mDate").value || today,
        order_time: $("mTime").value || "14:40",
        confirm_nav_date: $("mConfirmDate").value || null,
        note: $("mNote").value || "",
        advance_tp: $("mAdvTp").checked,
        idempotency_key: uid()
      };
      $("mSubmitBtn").disabled = true;
      api("/api/signals/confirm", "POST", payload).then(function (r) {
        $("mSubmitBtn").disabled = false;
        toast(r.msg || (r.ok ? "已记录" : "失败"), r.ok ? "ok" : "err");
        if (r.ok) {
          closeModal();
          loadOverview(false);
          if (currentTab === "trades") loadTrades();
        }
      });
    };
  }

  function openChartModal(fundKey) {
    var item = null;
    (snap.funds || []).forEach(function (x) { if (x.index_code === fundKey) item = x; });
    openModal((item ? item.name : fundKey) + " · 估值走势与历史买点", '<div class="muted">加载图表数据...</div>');
    api("/api/history_chart?fund_key=" + encodeURIComponent(fundKey), "GET").then(function (r) {
      if (!r.ok) { $("modalBody").innerHTML = '<div class="muted">获取失败</div>'; return; }
      var series = r.series || [];
      if (series.length < 2) { $("modalBody").innerHTML = '<div class="muted">暂无估值历史缓存，请先点击顶部【刷新行情快照】后重试。</div>'; return; }

      var W = 840, H = 360, PL = 54, PR = 24, PT = 26, PB = 48;
      function dateMs(ds) { return new Date(ds + "T00:00:00+08:00").getTime(); }
      var ptsData = series.map(function (s) { return { d: s[0], t: dateMs(s[0]), v: Number(s[1]) }; });
      var tMin = ptsData[0].t, tMax = ptsData[ptsData.length - 1].t;
      var vals = ptsData.map(function (p) { return p.v; });
      var vmin = Math.min.apply(null, vals), vmax = Math.max.apply(null, vals);
      if (vmax <= vmin) vmax = vmin + 1;

      function xOfT(t) { return PL + (W - PL - PR) * ((t - tMin) / (tMax - tMin || 1)); }
      function yOf(v) { return PT + (H - PT - PB) * (1 - (v - vmin) / (vmax - vmin)); }
      function lineY(val, color, label) {
        if (val === null || val === undefined) return "";
        var y = yOf(Number(val)).toFixed(1);
        return '<line x1="' + PL + '" y1="' + y + '" x2="' + (W - PR) + '" y2="' + y + '" stroke="' + color + '" stroke-dasharray="4,4" stroke-width="1.4"/>' +
          '<text x="' + (PL + 4) + '" y="' + (Number(y) - 4) + '" font-size="11" fill="' + color + '">' + esc(label) + ' (' + Number(val).toFixed(2) + ')</text>';
      }

      // 年份刻度与纵向网格线（按真实日期比例）
      var yearTicks = "";
      var startY = Number(series[0][0].slice(0, 4));
      var endY = Number(series[series.length - 1][0].slice(0, 4));
      for (var y = startY; y <= endY; y++) {
        var yt = new Date(y + "-01-01T00:00:00+08:00").getTime();
        if (yt < tMin || yt > tMax) continue;
        var xx = xOfT(yt).toFixed(1);
        yearTicks += '<line x1="' + xx + '" y1="' + PT + '" x2="' + xx + '" y2="' + (H - PB) + '" stroke="#e2e8f0" stroke-width="1"/>' +
          '<text x="' + xx + '" y="' + (H - PB + 18) + '" font-size="11" fill="#475569" text-anchor="middle">' + y + '</text>';
      }

      var poly = ptsData.map(function (p) { return xOfT(p.t).toFixed(1) + "," + yOf(p.v).toFixed(1); }).join(" ");
      var trades = r.trades || [];
      var tradeSvg = "";
      trades.forEach(function (t) {
        var d = t.confirm_nav_date || t.order_date || "";
        if (!d) return;
        var tt = dateMs(d);
        var best = ptsData[0];
        for (var i = 0; i < ptsData.length; i++) {
          if (ptsData[i].t <= tt) best = ptsData[i]; else break;
        }
        var cx = xOfT(tt), cy = yOf(best.v);
        var col = t.kind === "BUY" ? "#16a34a" : "#dc2626";
        tradeSvg += '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="5" fill="' + col + '" stroke="#fff" stroke-width="2"/>';
      });

      var svg = '<div style="position:relative;"><svg id="valChartSvg" viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;background:#f8fafc;border-radius:8px;touch-action:none;">' +
        yearTicks +
        lineY(r.q20, "#16a34a", "绿线20%") + lineY(r.q50, "#6b7280", "灰线50%") + lineY(r.q80, "#dc2626", "红线80%") +
        '<polyline points="' + poly + '" fill="none" stroke="#2563eb" stroke-width="1.8"/>' +
        tradeSvg +
        '<g id="chartHoverG" style="display:none;">' +
        '<line id="chartHoverLine" x1="0" y1="' + PT + '" x2="0" y2="' + (H - PB) + '" stroke="#0f172a" stroke-width="1"/>' +
        '<circle id="chartHoverDot" cx="0" cy="0" r="4.5" fill="#2563eb" stroke="#fff" stroke-width="2"/>' +
        '</g>' +
        '<rect id="chartHoverRect" x="' + PL + '" y="' + PT + '" width="' + (W - PL - PR) + '" height="' + (H - PT - PB) + '" fill="transparent"/>' +
        '</svg>' +
        '<div id="chartTip" style="display:none;position:absolute;background:rgba(15,23,42,.92);color:#fff;font-size:12px;padding:5px 9px;border-radius:6px;pointer-events:none;z-index:5;white-space:nowrap;"></div></div>';

      var legendText = trades.length
        ? "绿点 = 已确认买入（靠近所在年份刻度查看） ｜ 红点 = 已确认卖出"
        : "当前该标的暂无已确认成交，因此图上没有绿/红买卖点；买入确认后绿点会自动标在对应日期上";
      var noteHtml =
        '<div class="small muted mb8">' + esc(r.kind) + ' 估值（最新值 <b>' + vals[vals.length - 1].toFixed(4) + '</b>，20/50/80 分位线已标出）｜ <strong>鼠标悬停或手指滑动可查看任意日期数值</strong></div>' +
        svg +
        '<div class="small muted mt8">估值数据日期区间：' + esc(series[0][0]) + ' ～ ' + esc(series[series.length - 1][0]) +
        '（估值序列按周更新，最新一点为 ' + esc(series[series.length - 1][0]) + ' 收盘估值；今天 ' + esc(snap ? snap.today : "") + ' 的盘中/收盘估值尚未计入该序列，属正常更新节奏，非时间错误）</div>' +
        '<div class="small muted mt8">' + esc(legendText) + '</div>';

      $("modalBody").innerHTML = noteHtml;

      // 绑定悬停交互
      var svgEl = $("valChartSvg");
      var hoverG = $("chartHoverG"), hLine = $("chartHoverLine"), hDot = $("chartHoverDot"), tip = $("chartTip"), rect = $("chartHoverRect");
      function onMove(clientX) {
        var box = svgEl.getBoundingClientRect();
        if (!box.width) return;
        var svgX = (clientX - box.left) * (W / box.width);
        var ratio = (svgX - PL) / (W - PL - PR);
        ratio = Math.max(0, Math.min(1, ratio));
        var targetT = tMin + ratio * (tMax - tMin);
        // 二分找最近点
        var lo = 0, hi = ptsData.length - 1;
        while (lo < hi) {
          var mid = (lo + hi) >> 1;
          if (ptsData[mid].t < targetT) lo = mid + 1; else hi = mid;
        }
        var best = ptsData[lo];
        if (lo > 0 && Math.abs(ptsData[lo - 1].t - targetT) < Math.abs(best.t - targetT)) best = ptsData[lo - 1];
        var cx = xOfT(best.t), cy = yOf(best.v);
        hoverG.style.display = "block";
        hLine.setAttribute("x1", cx); hLine.setAttribute("x2", cx);
        hDot.setAttribute("cx", cx); hDot.setAttribute("cy", cy);
        tip.style.display = "block";
        tip.textContent = best.d + "  ·  " + r.kind + " = " + best.v.toFixed(2);
        var leftPx = (cx / W) * box.width;
        if (leftPx > box.width * 0.7) tip.style.left = (leftPx - 150) + "px"; else tip.style.left = (leftPx + 12) + "px";
        tip.style.top = "10px";
      }
      svgEl.addEventListener("mousemove", function (e) { onMove(e.clientX); });
      svgEl.addEventListener("touchmove", function (e) { if (e.touches && e.touches[0]) onMove(e.touches[0].clientX); }, { passive: true });
      svgEl.addEventListener("mouseleave", function () { hoverG.style.display = "none"; tip.style.display = "none"; });
    });
  }

  // ---------------- 全局事件绑定 ----------------

  function bindEvents() {
    $("loginBtn").onclick = doLogin;
    $("loginPassword").onkeydown = function (e) { if (e.key === "Enter") doLogin(); };
    $("btnLogout").onclick = function () {
      api("/api/logout", "POST", {}).then(function () { CSRF = null; showLogin(); });
    };

    document.querySelectorAll(".tab-btn").forEach(function (b) {
      b.onclick = function () { switchTab(b.getAttribute("data-tab")); };
    });

    $("btnRefreshSnap").onclick = function () {
      var btn = $("btnRefreshSnap");
      btn.disabled = true; btn.textContent = "刷新中...";
      api("/api/refresh", "POST", { refresh_valuation: true }).then(function (r) {
        btn.disabled = false; btn.textContent = "🔄 刷新行情快照";
        if (r.ok) { snap = r.snapshot; renderDash(); toast("行情与估值快照已刷新", "ok"); }
        else toast(r.msg || "刷新失败", "err");
      }).catch(function () { btn.disabled = false; btn.textContent = "🔄 刷新行情快照"; toast("刷新请求超时或失败", "err"); });
    };

    $("btnRunCheck").onclick = function () {
      if (!confirm("立即执行一次正式信号检查？\n（会在网页更新待处理信号，默认不再向微信重复推送；新信号会在页面置顶显示。）")) return;
      var btn = $("btnRunCheck");
      btn.disabled = true; btn.textContent = "检查中...";
      api("/api/check_now", "POST", { push: false }).then(function (r) {
        btn.disabled = false; btn.textContent = "⚡ 立即正式检查";
        if (r.ok) { snap = r.snapshot; renderDash(); toast(r.msg || "检查完成", "ok"); }
        else toast(r.msg || "检查失败", "err");
      });
    };

    // 默认表格排序设为估值分位从低到高（越便宜越靠前）
    $("sortSelect").value = "pct_asc";

    // 搜索筛选
    ["searchInput", "groupFilter", "statusFilter", "sortSelect"].forEach(function (id) {
      $(id).addEventListener(id === "searchInput" ? "input" : "change", renderFundTable);
    });

    // 点击基金代码一键复制（全局事件委托）
    document.addEventListener("click", function (e) {
      var el = e.target.closest(".code-copy");
      if (!el) return;
      e.preventDefault();
      e.stopPropagation();
      var code = el.getAttribute("data-copy");
      if (code) copyText(code, "基金代码");
    });

    $("btnExportPos").onclick = function () { window.location.href = BASE + "/api/export.csv?type=positions"; };
    $("btnExportTrades").onclick = function () { window.location.href = BASE + "/api/export.csv?type=trades"; };

    function doPushPending() {
      api("/api/push/send-current", "POST", {}).then(function (r) {
        toast(r.msg || "", r.ok ? "ok" : "err");
      });
    }
    $("btnPushPending").onclick = doPushPending;
    $("btnPushPending2").onclick = doPushPending;

    $("btnSettle").onclick = function () {
      var b = $("btnSettle"); b.disabled = true; b.textContent = "回填中...";
      api("/api/settle", "POST", {}).then(function (r) {
        b.disabled = false; b.textContent = "回填已公布净值";
        toast(r.msg || "", r.ok ? "ok" : "err");
        if (r.ok && r.snapshot) { snap = r.snapshot; renderDash(); }
      });
    };

    // 表格与卡片事件委托
    document.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-action]");
      if (!btn) return;
      var act = btn.getAttribute("data-action");
      var key = btn.getAttribute("data-key");

      if (act === "confirm") {
        var kind = btn.getAttribute("data-kind");
        var payload = { fund_key: key, trade_kind: kind, idempotency_key: uid(), advance_tp: kind === "SELL" };
        var amtEl = $("amt-" + key);
        var shEl = $("sh-" + key);
        if (kind === "BUY" && amtEl) payload.amount = Number(amtEl.value || 0);
        if (kind === "SELL" && shEl) payload.shares = Number(shEl.value || 0);
        // 立即视觉反馈 + 乐观移除卡片（失败自动回滚）
        var cardEl = btn.closest(".signal-card");
        if (cardEl) { cardEl.style.opacity = "0.35"; cardEl.style.pointerEvents = "none"; }
        var backup = null;
        (snap.funds || []).forEach(function (x) { if (x.index_code === key) backup = x.pending_signal; });
        var origFunds = JSON.parse(JSON.stringify(snap.funds || []));
        (snap.funds || []).forEach(function (x) { if (x.index_code === key) x.pending_signal = null; });
        renderPendingSignals();
        toast("正在记账，请稍候...", "");

        api("/api/signals/confirm", "POST", payload).then(function (r) {
          if (r.ok) {
            toast(r.msg || "已记账成功", "ok");
            loadOverview(false);
          } else {
            snap.funds = origFunds;
            renderPendingSignals();
            toast(r.msg || "记账失败，已恢复显示", "err");
          }
        }).catch(function (e) {
          snap.funds = origFunds;
          renderPendingSignals();
          toast("网络异常，记账请求未完成，请重试：" + e, "err");
        });
      } else if (act === "dismiss") {
        if (!confirm("确定忽略本次买入建议？\n（首仓忽略将冷却7天或等估值再降5%；加仓忽略则从新参考价再跌4%再提醒）")) return;
        // 立即禁用并乐观从待处理列表移除（失败自动恢复）
        var cardEl2 = btn.closest(".signal-card");
        if (cardEl2) { cardEl2.style.opacity = "0.3"; cardEl2.style.pointerEvents = "none"; }
        btn.disabled = true;
        btn.textContent = "处理中...";
        var origFunds2 = JSON.parse(JSON.stringify(snap.funds || []));
        (snap.funds || []).forEach(function (x) { if (x.index_code === key) x.pending_signal = null; });
        renderPendingSignals();
        renderFundTable();
        toast("已提交忽略请求...", "");

        api("/api/signals/dismiss", "POST", { fund_key: key }).then(function (r) {
          if (r.ok !== false) {
            toast(r.msg || "已忽略本次建议", "ok");
            loadOverview(false).then(function () { renderFundTable(); });
          } else {
            snap.funds = origFunds2;
            renderPendingSignals();
            renderFundTable();
            toast(r.msg || "忽略失败，已恢复原卡片", "err");
          }
        }).catch(function (e) {
          snap.funds = origFunds2;
          renderPendingSignals();
          renderFundTable();
          toast("网络异常，忽略未生效，已恢复原卡片：" + e, "err");
        });
      } else if (act === "edit-trade") {
        openEditTradeModal(key);
      } else if (act === "chart") {
        openChartModal(key);
      } else if (act === "toggle") {
        var val = btn.getAttribute("data-val") === "1";
        btn.disabled = true;
        btn.textContent = "切换中...";
        api("/api/config", "POST", { funds: [{ index_code: key, enabled: val }] }).then(function (r) {
          btn.disabled = false;
          toast(r.msg || "", r.ok ? "ok" : "err");
          loadOverview(false);
        }).catch(function (e) { btn.disabled = false; btn.textContent = "重试"; toast("操作失败：" + e, "err"); });
      } else if (act === "del-trade") {
        if (!confirm("确定撤销这笔记录？\n撤销后系统会自动重算剩余流水对应的持仓份额、成本价、已用份数和买入锚点。")) return;
        api("/api/trades/delete", "POST", { trade_id: key }).then(function (r) {
          toast(r.msg || "", r.ok ? "ok" : "err");
          loadTrades();
          loadOverview(false);
        });
      }
    });

    $("modalClose").onclick = closeModal;
    $("modalMask").onclick = function (e) { if (e.target === $("modalMask")) closeModal(); };

    // 标的池输入事件（实时写入 poolEdits）
    $("poolGroupsContainer").addEventListener("change", function (e) {
      var el = e.target;
      var field = el.getAttribute("data-pfield");
      var key = el.getAttribute("data-key");
      if (!field || !key) return;
      if (!poolEdits[key]) poolEdits[key] = {};
      if (field === "enabled") poolEdits[key][field] = !!el.checked;
      else if (field === "fund_code") poolEdits[key][field] = el.value.trim();
      else poolEdits[key][field] = Number(el.value);
    });
    $("poolGroupsContainer").addEventListener("input", function (e) {
      var el = e.target;
      var field = el.getAttribute("data-pfield");
      var key = el.getAttribute("data-key");
      if (!field || !key || field === "enabled") return;
      if (!poolEdits[key]) poolEdits[key] = {};
      poolEdits[key][field] = field === "fund_code" ? el.value.trim() : Number(el.value);
    });

    $("btnPoolAllOn").onclick = function () {
      if (!fullConfig) return;
      fullConfig.funds.forEach(function (f) {
        if (!poolEdits[f.index_code]) poolEdits[f.index_code] = {};
        poolEdits[f.index_code].enabled = !f.observation_group && !!f.signal_ready ? true : (f.observation_group ? false : poolEdits[f.index_code].enabled);
      });
      // 简化：仅常规组全开启
      fullConfig.funds.forEach(function (f) {
        if (!f.observation_group) {
          if (!poolEdits[f.index_code]) poolEdits[f.index_code] = {};
          poolEdits[f.index_code].enabled = true;
        }
      });
      renderPool();
      toast("已将所有常规组标的设为开启（尚未保存，请点下方保存按钮）", "ok");
    };

    $("btnSavePool").onclick = function () {
      var payload = collectPoolPayload();
      api("/api/config", "POST", payload).then(function (r) {
        toast(r.msg || "", r.ok ? "ok" : "err");
        if (r.ok) { poolEdits = {}; loadPoolConfig(); loadOverview(false); }
      });
    };

    // 手动补记与校准
    $("btnManualTrade").onclick = function () {
      var payload = {
        fund_key: $("mtFund").value,
        kind: $("mtKind").value,
        trade_kind: $("mtKind").value,
        amount: $("mtAmount").value ? Number($("mtAmount").value) : null,
        shares: $("mtShares").value ? Number($("mtShares").value) : null,
        nav: $("mtNav").value ? Number($("mtNav").value) : null,
        order_date: $("mtDate").value || undefined,
        order_time: $("mtTime").value || "14:40",
        confirm_nav_date: $("mtConfirmDate").value || undefined,
        advance_tp: $("mtAdvanceTp").checked,
        idempotency_key: uid()
      };
      api("/api/trades", "POST", payload).then(function (r) {
        toast(r.msg || "", r.ok ? "ok" : "err");
        if (r.ok) { loadTrades(); loadOverview(false); $("mtAmount").value = ""; $("mtShares").value = ""; $("mtNav").value = ""; }
      });
    };

    $("btnCalibrate").onclick = function () {
      var ts = $("calShares").value, tc = $("calCost").value;
      if (ts === "" || tc === "") { toast("请填写持有份额和持有成本价（清仓对账可填份额0、成本0）", "err"); return; }
      var payload = {
        fund_key: $("calFund").value,
        target_shares: Number(ts),
        target_avg_cost: Number(tc),
        tranches_override: $("calTranches").value !== "" ? Number($("calTranches").value) : null
      };
      api("/api/calibrate", "POST", payload).then(function (r) {
        toast(r.msg || "", r.ok ? "ok" : "err");
        if (r.ok) { loadTrades(); loadOverview(false); }
      });
    };

    $("btnRefreshTrades").onclick = loadTrades;

    // 全局设置保存
    $("btnSaveGlobalCfg").onclick = function () {
      var g = {
        check_time: $("cfgTime").value,
        default_tranche_amount: Number($("cfgAmount").value),
        default_max_tranches: Number($("cfgMaxTranches").value),
        drop_pct: Number($("cfgDropPct").value) / 100.0,
        buy_max_percentile: Number($("cfgBuyMax").value),
        tp_percentile: Number($("cfgTpPct").value),
        repeat_unconfirmed_daily: $("cfgRepeat").checked,
        pushplus_enabled: $("cfgPushEnabled").checked
      };
      api("/api/config", "POST", { global: g }).then(function (r) {
        toast(r.msg || "", r.ok ? "ok" : "err");
        if (r.ok) { loadOverview(false); loadSettings(); }
      });
    };

    $("btnTestPush").onclick = function () {
      var b = $("btnTestPush"); b.disabled = true; b.textContent = "发送中...";
      api("/api/push/test", "POST", {}).then(function (r) {
        b.disabled = false; b.textContent = "发送测试消息到微信";
        toast(r.msg || "", r.ok ? "ok" : "err");
      });
    };

    $("btnChangePw").onclick = function () {
      api("/api/password", "POST", { old_password: $("oldPw").value, new_password: $("newPw").value }).then(function (r) {
        toast(r.msg || "", r.ok ? "ok" : "err");
        if (r.ok) { $("oldPw").value = ""; $("newPw").value = ""; }
      });
    };
  }

  // 启动
  bindEvents();
  api("/api/session", "GET").then(function (r) {
    if (r.ok && r.logged_in) {
      CSRF = r.csrf_token;
      hideLogin();
      initApp();
    } else {
      showLogin();
    }
  }).catch(function () { showLogin(); });
})();
