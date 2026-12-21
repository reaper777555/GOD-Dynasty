/* Player choices are local. React remains responsible for projects, refresh and live values. */
(() => {
  'use strict';
  const selector = '.public-shell--landing > #main-content > #game-servers.game-server-list';
  const storage = 'god.favorite-server.v1';
  const normalize = value => value.toLowerCase().replace(/ё/g, 'е').replace(/[\s#№._–—-]+/g, ' ').trim();
  const aliases = new Map([
    ['new york','нью йорк ньюйорк'], ['detroit','детройт'], ['chicago','чикаго'],
    ['san francisco','сан франциско санфранциско'], ['atlanta','атланта'], ['san diego','сан диего сандиего'],
    ['los angeles','лос анджелес лосанджелес'], ['miami','майами'], ['las vegas','лас вегас ласвегас'],
    ['washington','вашингтон'], ['dallas','даллас'], ['boston','бостон'], ['houston','хьюстон хюстон'],
    ['seattle','сиэтл сиетл'], ['phoenix','финикс феникс'], ['denver','денвер'],
    ['portland','портленд портланд'], ['orlando','орландо'], ['memphis','мемфис'],
    ['арбатский', 'arbatskiy arbatsky'], ['тверской', 'tverskoy tverskoi'],
    ['кутузовский', 'kutuzovskiy kutuzovsky'], ['пресненский', 'presnenskiy presnensky']
  ]);
  document.addEventListener('god:server-aliases', event => {
    if (event.detail instanceof Map) aliases.forEach((value,key) => event.detail.set(key,value));
  });
  const number = new Intl.NumberFormat('ru-RU', {useGrouping:'always'});
  // Unknown readings must stay last, including when a project has no queue.
  const reading = node => {
    const digits = node?.textContent.replace(/^Очередь\s*/i, '').replace(/\s/g, '');
    return digits && /^\d+$/.test(digits) ? Number(digits) : null;
  };
  function compare(a, b, mode) {
    if (mode === 'default') return b.priority - a.priority;
    if (mode === 'name') return a.name.localeCompare(b.name, 'ru');
    const key = mode === 'queue' ? 'queue' : 'players';
    if (a[key] == null || b[key] == null) return Number(a[key] == null) - Number(b[key] == null);
    return mode === 'busy' ? b[key] - a[key] : a[key] - b[key];
  }
  const valid = value => /^(?:RU|RO)\d{1,3}$/.test(value || '') ? value : '';
  let favorite = '';
  try { favorite = valid(localStorage.getItem(storage)); } catch { /* Memory only. */ }
  const star = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round">' +
    '<path d="m12 2.8 2.93 5.96 6.57.95-4.75 4.64 1.12 6.54L12 17.8l-5.87 3.09 1.12-6.54L2.5 9.71l6.57-.95z"/></svg>';

  function install(block) {
    const scope = new AbortController();
    const options = {signal: scope.signal};
    const search = document.createElement('div');
    search.className = 'gsv-tools';
    search.innerHTML = '<label class="gsv-search"><svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round">' +
      '<circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5"/></svg>' +
      '<input type="search" aria-label="Поиск сервера по названию или коду" placeholder="Сервер или ID" autocomplete="off" maxlength="64"></label>' +
      '<label class="gsv-sort"><svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M5 4v16m-3-3 3 3 3-3M11 5h10M11 11h7M11 17h4"/></svg>' +
      '<select aria-label="Сортировка серверов"><option value="default">По умолчанию</option><option value="busy">Больше игроков</option>' +
      '<option value="quiet">Меньше игроков</option><option value="queue">Короче очередь</option><option value="name">По названию</option></select></label>';
    const sort = search.querySelector('select');
    const footer = document.createElement('div');
    footer.className = 'gsv-foot';
    footer.innerHTML = '<span class="gsv-live" role="status"></span>' +
      '<div class="gsv-empty" hidden>Сервер не найден. <button type="button">Сбросить поиск</button></div>' +
      '<button class="gsv-toggle" type="button" hidden><span></span><svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg></button>';
    const input = search.querySelector('input'), more = footer.querySelector('.gsv-toggle');
    const empty = footer.querySelector('.gsv-empty'), status = footer.querySelector('.gsv-live');
    let expanded = location.hash === '#game-servers', frame = 0, width = 0, pendingProject = -1;
    function applyProject() {
      if (pendingProject < 0) return;
      const button = block.querySelectorAll('.game-server-list__filter button')[pendingProject];
      if (!button) return;
      pendingProject = -1;
      if (button.getAttribute('aria-pressed') !== 'true') button.click();
    }
    function openAll() {
      pendingProject = 0;
      expanded = true;
      input.value = '';
      update();
    }
    function info(card, project, projectName) {
      const id = card.querySelector('.game-server-card__id')?.textContent.trim().toUpperCase() || '';
      const name = card.querySelector('.game-server-card__identity strong')?.textContent.trim() || '';
      const key = valid(id);
      const selected = !!key && key === favorite;
      let button = card.querySelector('.gsv-star');
      if (key && !button) {
        button = document.createElement('button');
        button.type = 'button';
        button.className = 'gsv-star';
        button.innerHTML = star;
        card.append(button);
      }
      if (button) {
        button.hidden = !key;
        button.dataset.serverId = key;
        button.setAttribute('aria-pressed', String(selected));
        button.setAttribute('aria-label', 'Любимый сервер — ' + name + ' ' + id);
        button.title = selected ? 'Убрать из избранного' : 'Выбрать любимым сервером';
      }
      card.toggleAttribute('data-gsv-favorite', selected);
      card.toggleAttribute('data-gsv-family', id === 'RU15');
      const status = card.querySelector('.game-server-card__state,.game-status-flag');
      card.toggleAttribute('data-gsv-long-state', (status?.textContent.trim().length || 0) > 7);
      const alternate = project === 'game-servers-russiaonline' ? 'russia online' : 'маджестик';
      return {card, id, name, players:reading(card.querySelector('.game-server-card__count b')),
        queue:reading(card.querySelector('.game-server-card__queue')), priority: selected ? 2 : id === 'RU15' ? 1 : 0,
        text: normalize([id, name, projectName, alternate, aliases.get(normalize(name))].join(' '))};
    }

    function draw() {
      frame = 0;
      const filters = block.querySelector('.game-server-list__filter');
      const refresh = block.querySelector('.game-server-list__refresh');
      if (refresh && !refresh.title) refresh.title = 'Обновить онлайн серверов';
      if (!filters) {
        search.remove();
        footer.remove();
        return;
      }
      applyProject();
      if (!search.isConnected) filters.after(search);
      if (!footer.isConnected) block.append(footer);
      const projects = [...block.querySelectorAll('.game-server-list__project')];
      const term = normalize(input.value).replace(/^ру(?= ?\d)/,'ru').replace(/^ро(?= ?\d)/,'ro').replace(/\b(ru|ro) (\d)/g,'$1$2');
      const words = term.split(' ').filter(Boolean);
      const code = valid(term.toUpperCase().replace(/^(RU|RO)0+(?=\d)/, '$1'));
      const digits = /^\d{1,3}$/.test(term);
      let total = 0, matches = 0, shortened = false;
      for (const project of projects) {
        const heading = project.querySelector('h3');
        const projectName = (heading?.textContent || '').replace(/\s*\d+\s*$/, '');
        const cards = [...project.querySelectorAll('.game-server-card')].map(card =>
          info(card, heading?.id, projectName));
        const found = cards.filter(entry => {
          if (code) return entry.id === code;
          if (digits) return Number(entry.id.slice(2)) === Number(term);
          return words.every(word => entry.text.includes(word));
        });
        if (heading) {
          // Sum all matching servers, not just the first row. Skip missing data.
          if (found.length && found.every(item => item.players !== null)) {
            const totalPlayers = found.reduce((sum, item) => sum + item.players, 0);
            heading.dataset.gsvPlayers = 'В игре · ' + number.format(totalPlayers);
          } else delete heading.dataset.gsvPlayers;
          if (term) heading.dataset.gsvMatches = found.length + ' из ' + cards.length;
          else heading.removeAttribute('data-gsv-matches');
        }
        // CSS owns the breakpoints, so this also responds to zoom and narrow containers.
        const cols = parseInt(getComputedStyle(project).getPropertyValue('--gsv-cols'), 10) || 1;
        const limit = cols === 1 ? 2 : projects.length > 1 ? cols : cols * 2;
        // React owns the children, so preserve the nodes during refresh and sorting.
        const order = found.sort((a,b) => compare(a,b,sort.value));
        const positions = new Map(order.map((entry,i) => [entry, i]));
        for (const entry of cards) {
          const index = positions.get(entry);
          entry.card.hidden = index == null || (!term && !expanded && index >= limit);
          if (!entry.card.hidden) entry.card.style.order = index;
        }
        project.hidden = !!term && cards.length > 0 && !found.length;
        total += cards.length;
        matches += found.length;
        if (cards.length > limit) shortened = true;
      }
      empty.hidden = !term || !total || matches > 0;
      more.hidden = !!term || !shortened;
      more.setAttribute('aria-expanded', String(expanded));
      const title = expanded ? 'Свернуть' : 'Показать все ' + total;
      const label = more.querySelector('span');
      if (label.textContent !== title) label.textContent = title;
      const hint = term ? 'Найдено серверов — ' + matches : sort.value !== 'default' ? sort.selectedOptions[0].textContent : '';
      if (status.textContent !== hint) status.textContent = hint;
    }

    function update() {
      if (!frame) frame = requestAnimationFrame(draw);
    }
    input.addEventListener('input', update, options);
    sort.addEventListener('change', update, options);
    document.addEventListener('click', event => {
      if (event.defaultPrevented || event.ctrlKey || event.shiftKey || event.metaKey || event.altKey) return;
      if (event.target.closest('a[href="#game-servers"],a[href="/#game-servers"]')) openAll();
    }, options);
    block.addEventListener('god:server-filter', event => {
      const { project, code } = event.detail || {};
      const index = ['all', 'majestic', 'russiaonline'].indexOf(project);
      if (index < 0) return;
      pendingProject = index;
      input.value = valid(code);
      expanded = true;
      update();
    }, options);
    empty.querySelector('button').addEventListener('click', () => {
      input.value = '';
      update();
      input.focus();
    }, options);
    more.addEventListener('click', () => {
      expanded = !expanded;
      update();
      if (!expanded && block.getBoundingClientRect().top < 0) block.scrollIntoView({block:'start'});
    }, options);
    block.addEventListener('click', e => {
      const target = e.target.closest('.gsv-star');
      if (!target) return;
      const id = valid(target.dataset.serverId);
      if (!id) return;
      favorite = favorite === id ? '' : id;
      try {
        if (favorite) localStorage.setItem(storage, favorite);
        else localStorage.removeItem(storage);
      } catch { /* The same selection still works in this tab. */ }
      update();
    }, options);
    window.addEventListener('storage', e => {
      if (e.key !== storage && e.key !== null) return;
      favorite = valid(e.newValue);
      update();
    }, options);
    window.addEventListener('hashchange', () => {
      if (location.hash === '#game-servers') openAll();
    }, options);

    const data = new MutationObserver(records => {
      if (records.some(r => !footer.contains(r.target) && !search.contains(r.target))) update();
    });
    const resize = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width !== width) {width = entry.contentRect.width; update();}
    });
    draw();
    data.observe(block, {childList:true, characterData:true, subtree:true});
    resize.observe(block);
    return () => {
      cancelAnimationFrame(frame);
      data.disconnect();
      resize.disconnect();
      scope.abort();
      search.remove();
      footer.remove();
    };
  }

  let main, section, stop;
  const route = new MutationObserver(bind);
  function bind() {
    const next = document.querySelector('.public-shell > #main-content');
    if (main !== next) {
      route.disconnect();
      main = next;
      if (main) route.observe(main, {childList:true});
    }
    const current = document.querySelector(selector);
    if (current === section) return;
    stop?.();
    section = current;
    stop = current ? install(current) : null;
  }
  const root = document.getElementById('root');
  if (root) {
    new MutationObserver(bind).observe(root, {childList:true});
    bind();
  }
})();
