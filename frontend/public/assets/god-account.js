/* GOD account navigation shared by the public site and personal cabinet. */
(() => {
  "use strict";

  const enabled = service => (document.documentElement.dataset.services || "").split(" ").includes(service);
  let meData = null;
  let meFetched = false;
  let menuOpen = false;
  let widgetEl = null;

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "className") node.className = v;
        else if (k === "text") node.textContent = String(v);
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
        else if (v === true) node.setAttribute(k, "");
        else node.setAttribute(k, String(v));
      }
    }
    for (const c of children) {
      if (c === null || c === undefined || c === false) continue;
      if (Array.isArray(c)) c.forEach((x) => x && node.appendChild(typeof x === "string" ? document.createTextNode(x) : x));
      else node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }

  function isCaller(perms) {
    return perms.capture_replays === true && !perms.staff && !perms.superadmin && perms.roles_verified !== false;
  }

  function roleBadge(perms) {
    if (!perms) return "Игрок";
    if (perms.superadmin) return "Основатель";
    if (perms.leadership) return "Руководство";
    if (perms.staff) return "Команда";
    if (isCaller(perms)) return "KOLLER";
    if (perms.member) return "GOD Dynasty";
    return "Кандидат";
  }

  async function fetchMe() {
    if (meFetched) return meData;
    meFetched = true;
    try {
      const res = await fetch("/api/me", { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!res.ok) return null;
      const data = await res.json();
      if (data && data.ok && data.user) {
        meData = data;
        return meData;
      }
    } catch {
      /* guest */
    }
    return null;
  }

  async function doLogout(event) {
    const button = event.currentTarget;
    if (button.disabled) return;
    button.disabled = true;
    const menu = button.closest(".ghud-drop-menu");
    menu.querySelector("[role=alert]")?.remove();
    try {
      if (!meData?.csrf_token) throw new Error("Session unavailable");
      const response = await fetch("/api/auth/logout", {
        method: "POST", credentials: "same-origin", redirect: "error",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": meData.csrf_token }, body: "{}"
      });
      if (response.status !== 204 && response.status !== 401) throw new Error("Logout failed");
      meData = null;
      window.location.replace("/");
    } catch {
      menu.append(el("p", { role: "alert", text: "Выход не подтверждён. Обнови страницу и попробуй снова." }));
      button.disabled = false;
    }
  }

  function closeMenu() {
    menuOpen = false;
    if (widgetEl) {
      widgetEl.classList.remove("is-open");
      const btn = widgetEl.querySelector(".ghud-profile-trigger");
      if (btn) btn.setAttribute("aria-expanded", "false");
    }
  }

  function buildAvatarWidget(data) {
    const user = data.user || {};
    const perms = data.permissions || {};
    const name = user.display_name || "Игрок";
    const avatar = user.avatar_url || "/community.svg";
    const badge = roleBadge(perms);
    const score = data.balances?.score;

    const trigger = el(
      "button",
      {
        type: "button",
        className: "ghud-profile-trigger", "aria-label": "Меню профиля · " + name,
        "aria-expanded": "false", "aria-controls": "gd-account-pages",
        onClick: () => {
          menuOpen = !menuOpen;
          wrap.classList.toggle("is-open", menuOpen);
          trigger.setAttribute("aria-expanded", menuOpen ? "true" : "false");
        },
      },
      el(
        "span",
        { className: "ghud-avatar-ring" },
        el("img", { className: "ghud-avatar-img", src: avatar, alt: "" }),
        el("span", { className: "ghud-online-dot" })
      ),
      el(
        "span",
        { className: "ghud-profile-meta" },
        el("strong", { className: "ghud-profile-name", text: name }),
        el("small", { className: "ghud-profile-role", text: badge })
      ),
      el("span", { className: "ghud-caret", text: "▾" })
    );

    const dropItems = [
      el(
        "div",
        { className: "ghud-drop-head" },
        el("img", { className: "ghud-drop-av", src: avatar, alt: "" }),
        el(
          "div",
          null,
          el("div", { className: "ghud-drop-name", text: name }),
          el("div", { className: "ghud-drop-sub", text: score != null ? `${badge} · ${Math.round(Number(score))} б.` : badge })
        )
      ),
      el("a", { className: "ghud-drop-item", href: perms.member ? "/dashboard" : "/join", text: perms.member ? "Личный кабинет" : "Моя заявка" }),
      isCaller(perms) ? el("a", { className: "ghud-drop-item", href: "/staff/capture-replays", text: "Откаты с каптов" }) : null,
      perms.support_static_only ? el("a", { className: "ghud-drop-item", href: "/dashboard/support?category=static_id", text: "Исправить Static ID" }) : null,
      enabled("market") && el("a", { className: "ghud-drop-item", href: "/marketplace", text: "Маркетплейс Majestic" }),
      perms.member ? el("a", { className: "ghud-drop-item", href: "/dashboard/notifications", text: "Уведомления" }) : null,
      perms.staff ? el("a", { className: "ghud-drop-item", href: "/staff", text: "Панель управления" }) : null,
      el("div", { className: "ghud-drop-sep" }),
      el("button", { type: "button", className: "ghud-drop-item is-danger", text: "Выйти из аккаунта", onClick: doLogout }),
    ];

    const menu = el("div", { id: "gd-account-pages", className: "ghud-drop-menu", role: "group", "aria-label": "Мой аккаунт" }, dropItems);
    const wrap = el("div", { className: "ghud-profile", "data-ghud": "profile" }, trigger, menu);
    widgetEl = wrap;
    return wrap;
  }

  // Shared by the six entry documents. The host remains outside React's root.
  const marks = {
    home: "M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1z",
    shop: "M4 9h16l1 12H3z M8 11V7a4 4 0 0 1 8 0v4",
    animations: "M2 5v14M6 4v16M11 5l11 7-11 7z",
    atlas: "m2 5 7-3 6 3 7-3v17l-7 3-6-3-7 3z M9 2v17M15 5v17",
    guides: "M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5q-6-2-10 1v14",
    news: "M4 4h16v16H4z M8 8h8M8 12h4m-4 4h4m4-4v4",
    rating: "M7 4h10v6a5 5 0 0 1-10 0zM7 6H3q0 7 5 7m9-7h4q0 7-5 7M12 15v5m-4 0h8",
    join: "M14 21v-2a5 5 0 0 0-5-5H7a5 5 0 0 0-5 5v2 M12 7a4 4 0 1 0-8 0 4 4 0 1 0 8 0 M19 8v8m-4-4h8",
    panel: "M3 4h7v6H3zM3 14h7v6H3zM14 4h7v6h-7zM14 14h7v6h-7z",
    servers: "M3 4h18v6H3zM3 14h18v6H3zM7 7h1m-1 10h1",
    user: "M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0 M4 21v-1a6 6 0 0 1 6-6h4a6 6 0 0 1 6 6v1",
    more:"M4 6h16M4 12h16M4 18h11", close:"M6 6l12 12M6 18 18 6",
    search: "M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0 M16 16l5 5",
    chart:"M3 4v16h18M7 15l5-6 4 4 5-7", arrow:"M4 12h16m-6-6 6 6-6 6",
  };
  function glyph(key) {
    const s = document.createElementNS("http://www.w3.org/2000/svg","svg");
    for (const [name,value] of Object.entries({viewBox:"0 0 24 24",width:19,height:19,fill:"none",stroke:"currentColor","stroke-width":1.8,"stroke-linejoin":"round","stroke-linecap":"round","aria-hidden":"true"})) s.setAttribute(name,value);
    const path=document.createElementNS(s.namespaceURI,"path");
    path.setAttribute("d",marks[key]);s.append(path);return s;
  }
  let mast, nav, controls, extras, profile, navMode, navDialog, toggle;
  const loginHref = () => "/oauth/start?return_to=" + encodeURIComponent(location.pathname === "/" ? "/dashboard" : location.pathname + location.search);
  function showNav() {
    if (!document.querySelector("dialog[open]")) {
      closeMenu(); navDialog.showModal();
      toggle.setAttribute("aria-expanded", "true");
      extras.scrollTop = 0;
      navDialog.querySelector("button")?.focus({preventScroll:true});
    }
  }
  function setupMast() {
    if(mast) return;
    const brand = el("a",{href:"/",className:"gn-brand","aria-label":"GOD Dynasty · Главная"},
      el("img",{src:"/community.svg",width:39,height:39,alt:""}),
      el("img",{src:"/wordmark.svg",width:91,height:31,alt:""}));
    nav = el("nav",{className:"gn-nav","aria-label":"Основные разделы"});
    controls = el("div",{className:"gn-controls"});
    profile = el("div",{className:"gn-user"});
    toggle = el("button",{type:"button",className:"gn-toggle","aria-haspopup":"dialog","aria-expanded":"false",
      "aria-label":"Все разделы","aria-controls":"gd-all-pages",onClick:showNav},glyph("more"),el("span",{text:"Ещё"}));
    controls.append(el("div",{className:"gn-server"}),profile,toggle);
    mast = el("header",{className:"gn-mast"},el("div",{className:"gn-in"},brand,nav,controls));
    extras = el("nav",{className:"gn-pages","aria-label":"Разделы GOD Dynasty"});
    navDialog = el("dialog",{id:"gd-all-pages",className:"gn-dialog","aria-label":"Все разделы"},
      el("div",{className:"gn-dialog-head"}, el("strong",{text:"Все разделы"}),
      el("button",{type:"button","aria-label":"Закрыть меню",onClick:()=>navDialog.close()},glyph("close"))),extras);
    navDialog.addEventListener("close",()=>toggle.setAttribute("aria-expanded",String(navDialog.open)));
    navDialog.addEventListener("click",e=>{
      if(e.target.closest("a")) navDialog.close();
      else if(e.target===navDialog){
        const r=navDialog.getBoundingClientRect();
        if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)navDialog.close();
      }
    });
    document.body.prepend(mast);document.body.append(navDialog);
    document.documentElement.classList.add("gd-ready");
  }
  const routePath = path => path.replace(/\/+$/, "").replace(/(?:\/index)?\.html$/, "") || "/";
  function enhanceHeader(){
    setupMast();
    const per=meData?.permissions || {}, isMarket=location.pathname.startsWith("/marketplace");
    const member=per.member && per.roles_verified!==false && !per.return_pending;
    const path=routePath(location.pathname);
    const search=document.querySelector(".public-header .gd-launch");
    const servers=enabled("servers") && path==="/" && location.hash==="#game-servers";
    const link=(icon,href,label)=>{
      const n=el("a",{href,className:"gn-item gn-"+icon},glyph(icon),el("span",{text:label}));
      if (href.startsWith("https:")){n.target="_blank"; n.rel="noopener noreferrer";}
      else if(servers ? href==="/#game-servers" : path===routePath(href) || path.startsWith(routePath(href)+"/")) {
        n.setAttribute("aria-current","page");
      }
      return n;
    };
    const scope = [location.pathname,document.documentElement.dataset.services,servers,!!search,!!meData,!!per.staff,isCaller(per),member,!!per.return_pending].join("|");
    if(scope!==navMode) {
      navMode=scope;
      document.documentElement.classList.toggle("gd-market",isMarket);
      const admission=per.return_pending?"Возврат":member?"Пригласить":meData?"Моя заявка":"Вступить";
      const primary=[["home","/","Главная"],["shop","/marketplace","Маркет"],["animations","/animations","Анимации"],["atlas","/capture-map","Карта"],["rating","/leaderboard","Рейтинг"],["news","/news","Новости"],["join","/join",admission]];
      primary.splice(4,0,["guides","/guides","Гайды"]);
      nav.replaceChildren(...primary.map(p=>link(...p)));
      const all=[...primary,["chart","/tradehelper","TradeHelper"]];
      if (enabled("servers")) all.push(["servers","/#game-servers","Серверы"]);
      if (member || per.member) all.unshift(["user","/dashboard","Личный кабинет"]);
      if (isCaller(per)) all.unshift(["panel","/staff/capture-replays","Откаты с каптов"]);
      if (per.staff || per.superadmin) all.unshift(["panel","/staff","Управление"]);
      extras.replaceChildren(...all.map(p=>link(...p)));
      const current=extras.querySelector("[aria-current]");
      if(current && !nav.querySelector("[aria-current]")){
        toggle.dataset.current=current.textContent;
        toggle.setAttribute("aria-description","Текущий раздел · "+current.textContent);
      }else{
        delete toggle.dataset.current;
        toggle.removeAttribute("aria-description");
      }
      if(search){
        extras.append(el("button",{type:"button",className:"gn-item",onClick:()=>{navDialog.close();document.querySelector(".public-header .gd-launch")?.click();}},glyph("search"),"Поиск по сайту"));
      }
      if(meData) {
        if (!widgetEl || !profile.contains(widgetEl)){
          const widget=buildAvatarWidget(meData);
          widget.querySelectorAll("img").forEach(img=>{
            const fallback=()=>{ if(!img.src.endsWith("/community.svg"))img.src="/community.svg"; };
            img.addEventListener("error",fallback,{once:true});
            if(img.complete&&!img.naturalWidth)fallback();
          });
          profile.replaceChildren(widget);
        }
      } else if (enabled("discord")) profile.replaceChildren(el("a",{className:"gn-enter",href:loginHref()},glyph("user"),"Войти"));
      else profile.replaceChildren();
    }else if(enabled("discord") && !meData && profile.firstElementChild?.getAttribute("href")!==loginHref()){
      profile.firstElementChild?.setAttribute("href",loginHref());
    }
    const picker=document.querySelector(".gm-header .gm-srv-picker");
    if(picker) controls.querySelector(".gn-server").replaceChildren(picker);
  }
  addEventListener("popstate",()=>requestAnimationFrame(enhanceHeader));
  addEventListener("hashchange",enhanceHeader);


  /* ==========================================================================
   * Custom Obsidian Select Enhancer (replaces ugly native Windows <select>
   * popups with animated GOD Obsidian dropdowns while keeping React onChange)
   * ========================================================================== */
  const nativeSelectSetter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
  let openCustomSelect = null;

  function closeCustomSelect() {
    if (!openCustomSelect) return;
    openCustomSelect.classList.remove("is-open");
    openCustomSelect.querySelector(".gsel-trigger")?.setAttribute("aria-expanded", "false");
    openCustomSelect = null;
  }

  function syncCustomSelect(sel, wrap) {
    const labelEl = wrap.querySelector(".gsel-label");
    const listEl = wrap.querySelector(".gsel-menu");
    if (!labelEl || !listEl) return;
    const opts = Array.from(sel.options || []);
    const curOpt = opts.find((o) => o.value === sel.value) || opts[sel.selectedIndex] || opts[0];
    labelEl.textContent = curOpt ? curOpt.textContent : "Выбрать";

    listEl.textContent = "";
    opts.forEach((opt) => {
      const isSelected = opt.value === sel.value;
      const item = el(
        "button",
        {
          type: "button",
          className: "gsel-opt" + (isSelected ? " is-selected" : ""),
          disabled: opt.disabled,
          onClick: (e) => {
            e.stopPropagation();
            if (opt.disabled) return;
            if (sel.value !== opt.value) {
              if (nativeSelectSetter) nativeSelectSetter.call(sel, opt.value);
              else sel.value = opt.value;
              sel.dispatchEvent(new Event("input", { bubbles: true }));
              sel.dispatchEvent(new Event("change", { bubbles: true }));
            }
            syncCustomSelect(sel, wrap);
            closeCustomSelect();
          },
        },
        el("span", { className: "gsel-opt-txt", text: opt.textContent }),
        isSelected ? el("span", { className: "gsel-opt-check", text: "✓" }) : null
      );
      listEl.appendChild(item);
    });
  }

  function enhanceSelects() {
    document.querySelectorAll("select:not([multiple]):not([data-gsel-done])").forEach((sel) => {
      // Preserve native touch, grouped options and keyboard behavior in forms.
      if (sel.closest(".gm-shell, .market-shell, .operations, form, .app-shell") || sel.querySelector("optgroup")
          || window.matchMedia("(pointer: coarse)").matches) return;
      sel.dataset.gselDone = "1";
      sel.classList.add("gsel-native-hidden");

      const labelEl = el("span", { className: "gsel-label", text: "" });
      const trigger = el(
        "button",
        {
          type: "button",
          className: "gsel-trigger",
          "aria-expanded": "false",
          disabled: sel.disabled,
          onClick: (e) => {
            e.stopPropagation();
            if (sel.disabled) return;
            const willOpen = openCustomSelect !== wrap;
            closeCustomSelect();
            if (willOpen) {
              syncCustomSelect(sel, wrap);
              wrap.classList.add("is-open");
              trigger.setAttribute("aria-expanded", "true");
              openCustomSelect = wrap;
              const rect = wrap.getBoundingClientRect();
              const menu = wrap.querySelector(".gsel-menu");
              if (menu) {
                const spaceBelow = window.innerHeight - rect.bottom;
                wrap.classList.toggle("is-up", spaceBelow < 230 && rect.top > 240);
              }
            }
          },
        },
        labelEl,
        el("span", { className: "gsel-caret", text: "▾" })
      );
      const menu = el("div", { className: "gsel-menu", role: "listbox" });
      const wrap = el("div", { className: "gsel-wrap" }, trigger, menu);

      sel.insertAdjacentElement("afterend", wrap);
      syncCustomSelect(sel, wrap);

      sel.addEventListener("change", () => syncCustomSelect(sel, wrap));
      const optObserver = new MutationObserver(() => {
        trigger.disabled = sel.disabled;
        syncCustomSelect(sel, wrap);
      });
      optObserver.observe(sel, { childList: true, subtree: true, attributes: true });
    });
  }

  /* ==========================================================================
   * Keep GOD Obsidian override stylesheets at the very end of <head> so
   * dynamically injected god-*.css & Vite route CSS chunks NEVER override
   * our unified buttons, filters, tabs, and full-width layouts!
   * ========================================================================== */
  let reorderingHead = false;
  function keepOverridesLast() {
    if (reorderingHead || !document.head) return;
    reorderingHead = true;
    try {
      const links = Array.from(document.head.querySelectorAll('link[rel="stylesheet"]'));
      const targets = links.filter((l) => /\/assets\/god-(?:cabinet-polish|home-v5|family[\w-]*|unified[\w-]*)\.css/.test(l.getAttribute("href") || ""));
      if (!targets.length) return;
      const lastLink = links[links.length - 1];
      const lastTarget = targets[targets.length - 1];
      if (lastLink && lastLink !== lastTarget) {
        targets.forEach((t) => document.head.appendChild(t));
      }
    } finally {
      reorderingHead = false;
    }
  }
  if (document.head) {
    keepOverridesLast();
    const headMo = new MutationObserver(() => keepOverridesLast());
    headMo.observe(document.head, { childList: true });
  }

  let rafPending = false;
  function syncAll() {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(() => {
      rafPending = false;
      keepOverridesLast();
      enhanceHeader();
      enhanceSelects();
    });
  }

  document.addEventListener("click", (e) => {
    if (menuOpen && widgetEl && !widgetEl.contains(e.target)) closeMenu();
    if (openCustomSelect && !openCustomSelect.contains(e.target)) closeCustomSelect();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (menuOpen) {
        closeMenu();
        widgetEl?.querySelector(".ghud-profile-trigger")?.focus();
      }
      if (openCustomSelect) closeCustomSelect();
    }
  });

  document.addEventListener("focusin", event => {
    if (menuOpen && widgetEl && !widgetEl.contains(event.target)) closeMenu();
  });
  const root = document.getElementById("root");
  if (root) {
    const mo = new MutationObserver(syncAll);
    mo.observe(root, { childList: true, subtree: true });
  }

  function applyServices() {
    enhanceHeader();
    if (enabled("discord")) fetchMe().then(syncAll);
  }
  document.addEventListener("god:services", applyServices);
  applyServices();
})();
