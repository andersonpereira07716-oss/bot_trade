(() => {
  "use strict";

  const ALLOWED_SYMBOLS = new Set(["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]);
  const ALLOWED_INTERVALS = new Set(["1m", "5m", "15m", "1h"]);
  const API_BASE = "https://api.binance.com";
  const FAST = 9;
  const SLOW = 21;
  const POLL_MS = 10000;
  const STATUS_MS = 5000;
  const TIMEOUT_MS = 8000;

  const els = {
    symbol: document.getElementById("symbolSelect"),
    interval: document.getElementById("intervalSelect"),
    tradeSize: document.getElementById("tradeSizeInput"),
    sl: document.getElementById("slInput"),
    tp: document.getElementById("tpInput"),
    maxLoss: document.getElementById("maxLossInput"),
    price: document.getElementById("price"),
    status: document.getElementById("status"),
    mas: document.getElementById("mas"),
    balance: document.getElementById("balance"),
    position: document.getElementById("position"),
    pnl: document.getElementById("pnl"),
    toggleBtn: document.getElementById("toggleBtn"),
    resetBtn: document.getElementById("resetBtn"),
    fills: document.getElementById("fills"),
    logs: document.getElementById("logs"),
    canvas: document.getElementById("chart")
  };

  const ctx = els.canvas.getContext("2d");

  const state = {
    running: false,
    timer: null,
    statusTimer: null,
    dbBalance: 1000.0,
    dbPosQty: 0.0,
    dbPnlToday: 0.0
  };

  function safeNumber(el, fallback, min, max) {
    const n = Number(el.value);
    if (!Number.isFinite(n)) return fallback;
    return Math.min(max, Math.max(min, n));
  }

  function appendLog(message, tone = "") {
    const line = document.createElement("div");
    line.className = "log-line";

    const ts = document.createElement("span");
    ts.textContent = `[${new Date().toLocaleTimeString("pt-BR")}] `;

    const body = document.createElement("span");
    if (tone) body.className = tone;
    body.textContent = String(message);

    line.append(ts, body);
    els.logs.prepend(line);

    while (els.logs.childElementCount > 120) {
      els.logs.removeChild(els.logs.lastElementChild);
    }
  }

  function sma(arr, period) {
    const slice = arr.slice(-period);
    return slice.reduce((acc, v) => acc + v, 0) / period;
  }

  function buildSafeUrl(symbol, interval) {
    if (!ALLOWED_SYMBOLS.has(symbol) || !ALLOWED_INTERVALS.has(interval)) {
      throw new Error("Par ou timeframe não permitido.");
    }
    const url = new URL("/api/v3/klines", API_BASE);
    url.searchParams.set("symbol", symbol);
    url.searchParams.set("interval", interval);
    url.searchParams.set("limit", "45");
    if (url.protocol !== "https:" || url.hostname !== "api.binance.com") {
      throw new Error("Origem bloqueada.");
    }
    return url.toString();
  }

  async function fetchCloses(symbol, interval) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), TIMEOUT_MS);
    try {
      const res = await fetch(buildSafeUrl(symbol, interval), {
        method: "GET",
        signal: controller.signal,
        cache: "no-store",
        referrerPolicy: "no-referrer"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (!Array.isArray(data) || data.length < SLOW + 2) {
        throw new Error("Payload inválido.");
      }
      const closes = data.map((c) => Number(Array.isArray(c) ? c[4] : NaN));
      if (closes.some((n) => !Number.isFinite(n) || n <= 0)) {
        throw new Error("Preços inválidos.");
      }
      return closes;
    } finally {
      clearTimeout(timeoutId);
    }
  }

  function renderFills(fills) {
    els.fills.textContent = "";
    if (!Array.isArray(fills) || fills.length === 0) {
      els.fills.textContent = "Nenhuma execução registrada no SQLite ainda.";
      return;
    }
    for (const f of fills) {
      const row = document.createElement("div");
      row.className = "fill-row";
      const side = String(f.side || "");
      const symbol = String(f.symbol || "");
      const qty = Number(f.qty || 0).toFixed(6);
      const price = Number(f.price || 0).toFixed(2);
      const pnl = Number(f.pnl || 0);
      const timeStr = String(f.ts || "").slice(11, 19);

      const span = document.createElement("span");
      span.className = side === "BUY" ? "emerald" : (pnl >= 0 ? "emerald" : "red");
      span.textContent = `[${timeStr}] ${symbol} ${side} ${qty} @ ${price} | PnL ${pnl >= 0 ? "+" : ""}${pnl.toFixed(2)}`;
      row.appendChild(span);
      els.fills.appendChild(row);
    }
  }

  async function syncDbStatus() {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 5000);
    try {
      const res = await fetch("/api/status", {
        method: "GET",
        signal: controller.signal,
        cache: "no-store",
        referrerPolicy: "no-referrer"
      });
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.db && data.state) {
        state.dbBalance = Number(data.state.balance_usdt ?? state.dbBalance);
        state.dbPosQty = Number(data.state.position_qty ?? state.dbPosQty);
        state.dbPnlToday = Number(data.state.realized_pnl_today ?? state.dbPnlToday);
        els.balance.textContent = state.dbBalance.toFixed(2);
        els.position.textContent = state.dbPosQty.toFixed(6);
        els.pnl.textContent = `${state.dbPnlToday >= 0 ? "+" : ""}${state.dbPnlToday.toFixed(2)}`;
        els.pnl.className = `value ${state.dbPnlToday >= 0 ? "emerald" : "red"}`;
      }
      if (data && Array.isArray(data.recent_fills)) {
        renderFills(data.recent_fills);
      }
    } catch {
      // Silencia falha transitória de polling local
    } finally {
      clearTimeout(timeoutId);
    }
  }

  function drawChart(closes) {
    const w = els.canvas.width;
    const h = els.canvas.height;
    ctx.clearRect(0, 0, w, h);

    const min = Math.min(...closes);
    const max = Math.max(...closes);
    const pad = (max - min) * 0.1 || 1;
    const lo = min - pad;
    const hi = max + pad;
    const xStep = w / (closes.length - 1);
    const yMap = (v) => h - ((v - lo) / (hi - lo)) * (h - 16) - 8;

    function plotLine(points, color, width) {
      ctx.beginPath();
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      let started = false;
      points.forEach((v, i) => {
        if (v === null) return;
        const x = i * xStep;
        const y = yMap(v);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      });
      ctx.stroke();
    }

    const maFast = closes.map((_, i) => (i + 1 >= FAST ? sma(closes.slice(0, i + 1), FAST) : null));
    const maSlow = closes.map((_, i) => (i + 1 >= SLOW ? sma(closes.slice(0, i + 1), SLOW) : null));

    plotLine(closes, "#e2e8f0", 1.8);
    plotLine(maFast, "#22d3ee", 1.5);
    plotLine(maSlow, "#f59e0b", 1.5);
  }

  function renderMetrics(price, fastNow, slowNow) {
    const decimals = price >= 100 ? 2 : 4;
    els.price.textContent = `$${price.toFixed(decimals)}`;
    els.mas.textContent = `${fastNow.toFixed(decimals >= 4 ? 3 : 0)} / ${slowNow.toFixed(decimals >= 4 ? 3 : 0)}`;
  }

  async function tick() {
    if (!state.running) return;
    const maxLoss = safeNumber(els.maxLoss, 50, 5, 500);
    if (state.dbPnlToday <= -Math.abs(maxLoss)) {
      appendLog("TRAVA DE PERDA DIÁRIA ATINGIDA (DB). Monitor pausado.", "red");
      setRunning(false);
      return;
    }

    const symbol = els.symbol.value;
    const interval = els.interval.value;

    try {
      const closes = await fetchCloses(symbol, interval);
      const price = closes[closes.length - 1];
      const fastNow = sma(closes, FAST);
      const slowNow = sma(closes, SLOW);
      drawChart(closes);
      renderMetrics(price, fastNow, slowNow);
      await syncDbStatus();
    } catch (err) {
      const msg = err && err.name === "AbortError" ? "Timeout na API." : "Falha ao consultar mercado.";
      appendLog(msg, "red");
    }
  }

  function setRunning(nextState) {
    state.running = nextState;
    if (state.running) {
      els.toggleBtn.textContent = "Parar Monitor";
      els.toggleBtn.classList.add("stop");
      els.status.textContent = "Rodando";
      els.status.className = "value emerald";
      els.symbol.disabled = true;
      els.interval.disabled = true;
      appendLog(`Monitor ativo: ${els.symbol.value} (${els.interval.value}) • Fonte: SQLite WAL.`);
      tick();
      state.timer = setInterval(tick, POLL_MS);
    } else {
      els.toggleBtn.textContent = "Iniciar Robô";
      els.toggleBtn.classList.remove("stop");
      els.status.textContent = "Parado";
      els.status.className = "value yellow";
      els.symbol.disabled = false;
      els.interval.disabled = false;
      if (state.timer) {
        clearInterval(state.timer);
        state.timer = null;
      }
      appendLog("Monitor parado.");
    }
  }

  function resetUiView() {
    if (state.running) setRunning(false);
    appendLog("Visualização atualizada com o banco SQLite.");
    syncDbStatus();
  }

  els.toggleBtn.addEventListener("click", () => setRunning(!state.running));
  els.resetBtn.addEventListener("click", resetUiView);
  syncDbStatus();
  state.statusTimer = setInterval(syncDbStatus, STATUS_MS);
  appendLog("Bot Trade Pro pronto (CSP Strict + SQLite WAL).");
})();
