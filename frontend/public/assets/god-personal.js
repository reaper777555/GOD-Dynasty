/* Present the visible rows only. No requests, storage, account lookups or
   modification of any operation. The tables work unchanged without this file. */
(() => {
  const root = document.getElementById("root");
  if (!root || window.godPersonalTables) return;
  window.godPersonalTables = true;

  const filterLabels = { all: "Все", plus: "Начисления", minus: "Списания" };
  function ledger(panel, table) {
    const toolbar = panel.querySelector(".panel__toolbar");
    if (!toolbar) return;
    let group = toolbar.querySelector(".gp-ledger-filter");
    const hasBoth = table && table.querySelector("td.amount-positive") &&
      table.querySelector("td.amount-negative");
    if (!hasBoth) {
      group?.remove();
      delete panel.dataset.gpFilter;
      return;
    }
    if (group) return;

    group = document.createElement("div");
    group.className = "gp-ledger-filter";
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "Показывать операции");
    for (const [key, label] of Object.entries(filterLabels)) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.setAttribute("aria-pressed", String(key === "all"));
      button.addEventListener("click", () => {
        panel.dataset.gpFilter = key;
        for (const child of group.children) {
          child.setAttribute("aria-pressed", String(child === button));
        }
      });
      group.append(button);
    }
    toolbar.append(group);
  }

  function showRelativeTotals(table) {
    const values = Array.from(table.querySelectorAll("tbody td:last-child strong"));
    const scores = values.map(node => {
      const number = node.textContent.replace(/\s/g, "");
      return /^\d+$/.test(number) ? Number(number) : 0;
    });
    const peak = scores.reduce((acc, n) => Math.max(n, acc), 0);
    values.forEach((node, i) => {
      const width = peak ? 100 * scores[i] / peak : 0;
      node.style.setProperty("--gp-portion", width.toFixed(2) + "%");
    });
  }

  // Keep the original version, installer and archive links. In particular,
  // do not collapse failed requests or their retry action.
  function tradeHelper(panel) {
    const installer = panel.querySelector(":scope > a[download]");
    let toggle = panel.querySelector(".gp-install-info");
    if (!installer) {
      toggle?.remove();
      delete panel.dataset.gpOpen;
      return;
    }
    if (!toggle) {
      toggle = document.createElement("button");
      toggle.className = "gp-install-info";
      toggle.type = "button";
      toggle.textContent = "Подробнее";
      toggle.setAttribute("aria-label", "Подробнее о TradeHelper");
      const set = expanded => {
        panel.dataset.gpOpen = String(expanded);
        toggle.setAttribute("aria-expanded", String(expanded));
      };
      set(false);
      toggle.addEventListener("click", () => set(panel.dataset.gpOpen !== "true"));
      panel.prepend(toggle);
    }
    installer.setAttribute("aria-label", installer.textContent.trim());
    const details = [];
    for (const p of panel.querySelectorAll(":scope > div > p")) {
      const version = /^Версия\s|^\d[\s\d.,]*МБ/.test(p.textContent.trim());
      p.toggleAttribute("data-gp-version", version);
      if (version) continue;
      if (!p.id) p.id = "gp-install-detail-" + details.length;
      details.push(p.id);
    }
    toggle.setAttribute("aria-controls", details.join(" "));
  }

  let pending = false;
  function refresh() {
    pending = false;
    const main = root.querySelector(".app-shell .app-content");
    if (!main) return;
    const download = main.querySelector(".dashboard-overview .tradehelper-download");
    if (download) tradeHelper(download);
    const wallet = main.querySelector(":scope > .balance-pair + .panel");
    if (wallet) ledger(wallet, wallet.querySelector("table"));
    const activity = main.querySelector(':scope > .panel .table-scroll[aria-label="Подробная активность"] table');
    if (activity) showRelativeTotals(activity);
  }
  function schedule() {
    if (pending || !/^\/(dashboard|activity|wallet)\/?$/.test(location.pathname)) return;
    pending = true;
    requestAnimationFrame(refresh);
  }
  new MutationObserver(schedule).observe(root, { subtree: true, childList: true, characterData: true });
  schedule();
})();
