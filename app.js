(() => {
  const STATUS_URL = "http://127.0.0.1:8081/api/status";
  const POLL_MS = 5000;

  const elBadge = document.getElementById("db-status-badge");
  const elBanner = document.getElementById("ambiguous-banner");
  const elTbody = document.getElementById("persisted-intents-body");
  const elMeta = document.getElementById("status-meta");
  const manualActionButtons = document.querySelectorAll("[data-manual-order]");

  function parseDecimalInput(rawValue) {
    if (typeof rawValue !== "string") return NaN;
    return Number(rawValue.trim().replace(",", "."));
  }

  function setManualActionsDisabled(disabled) {
    manualActionButtons.forEach((btn) => {
      btn.disabled = disabled;
      btn.setAttribute("aria-disabled", String(disabled));
    });
  }

  function renderIntents(intents) {
    if (!elTbody) return;
    elTbody.replaceChildren();

    if (!Array.isArray(intents) || intents.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.textContent = "Nenhuma execução persistida no banco.";
      tr.appendChild(td);
      elTbody.appendChild(tr);
      return;
    }

    for (const item of intents) {
      const tr = document.createElement("tr");
      const cols = [
        item.client_order_id ?? "-",
        item.symbol ?? "-",
        item.side ?? "-",
        item.qty ?? "-",
        item.status ?? "-",
        item.exchange_status ?? item.last_error ?? "-",
      ];
      for (const value of cols) {
        const td = document.createElement("td");
        td.textContent = String(value);
        tr.appendChild(td);
      }
      elTbody.appendChild(tr);
    }
  }

  async function pollStatus() {
    try {
      const res = await fetch(STATUS_URL, {
        method: "GET",
        cache: "no-store",
        credentials: "omit",
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);

      const data = await res.json();
      const modeLabel = data.dry_run ? "DRY_RUN" : "TESTNET";
      const sourceLabel = data.source_db || "testnet.db";

      if (elBadge) {
        elBadge.textContent = `${sourceLabel} · ${modeLabel}`;
        elBadge.dataset.ok = String(Boolean(data.ok));
      }

      const blocked = Boolean(data.blocked_by_ambiguous);
      setManualActionsDisabled(blocked || !data.ok);

      if (elBanner) {
        elBanner.hidden = !blocked;
        elBanner.textContent = blocked
          ? "Bloqueio ativo: existe intenção em estado ambiguous no SQLite WAL. Envio manual desativado."
          : "";
      }

      if (elMeta) {
        const counts = data.counts || {};
        const summary = Object.entries(counts)
          .map(([k, v]) => `${k}=${v}`)
          .join(" · ");
        elMeta.textContent = `integridade=${data.integrity || "n/a"} · wal=${data.journal_mode || "n/a"} · ${summary || "sem contagens"}`;
      }

      renderIntents(data.recent_intents);
    } catch (err) {
      setManualActionsDisabled(true);
      if (elBadge) {
        elBadge.textContent = "8081 offline";
        elBadge.dataset.ok = "false";
      }
      if (elMeta) {
        elMeta.textContent = `Falha ao consultar /api/status: ${err.message}`;
      }
    }
  }

  window.botUiParseDecimal = parseDecimalInput;
  pollStatus();
  window.setInterval(pollStatus, POLL_MS);
})();
