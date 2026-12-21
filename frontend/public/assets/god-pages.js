/* Compact reading for long lists already loaded by GOD. React owns the
   records, filters, network pages and all write actions. No data is cached. */
(() => {
  'use strict';
  const root = document.getElementById('root');
  if (!root || window.godListControls) return;
  window.godListControls = true;
  const mobile = matchMedia('(max-width:760px)');
  const active = new Map();
  // Desktop size, phone size. A zero leaves the existing desktop scroll pane.
  const rules = [
    ['.balance-pair + .panel table', 12, 6, 'Операции', 'Найти операцию или дату'],
    ['.table-scroll[aria-label="Подробная активность"] table', 7, 5, 'Дни активности'],
    ['.staff-audit table', 8, 4, 'События'],
    ['.staff-points-log__results table', 6, 3, 'Записи на этой странице'],
    ['.gathering-list[aria-label="История сборов"] .gathering-archive', 9, 5, 'Архив сборов', 'Сбор, место или дата'],
    ['.recruitment-table', 12, 4, 'Рекрутеры'],
    ['.task-table', 9, 4, 'Задачи'],
    ['.majestic-members__list', 0, 7, 'Состав'],
    ['.majestic-recent-events__list', 0, 5, 'Входы и выходы'],
    ['.majestic-management__matches', 10, 5, 'Бои на этой странице'],
    ['.majestic-management__permissions', 24, 10, 'Права ранга'],
  ];
  const make = (tag, cls, label) => {
    const n = document.createElement(tag);
    n.className = cls;
    if (tag === 'button') n.type = 'button';
    if (label) n.textContent = label;
    return n;
  };
  const clean = s => s.toLocaleLowerCase('ru').replace(/ё/g, 'е').replace(/\s+/g,' ').trim();
  const write = (node, value) => {
    if (node.textContent !== value) node.textContent = value;
  };
  const sizeOf = rule => rule[mobile.matches ? 2 : 1];
  function anchor(list) {
    return list.closest('.table-scroll,.majestic-members__scroll') || list;
  }
  function rowsOf(list) {
    return Array.from(list.tBodies ? list.tBodies[0]?.rows || [] : list.children);
  }
  function createPager(list, rule) {
    const bar = make('div','gl-pages');
    bar.setAttribute('role','group');
    bar.setAttribute('aria-label',rule[3]);
    const range = make('span','gl-range');
    range.setAttribute('role','status');
    const toggle = make('button','gl-all');
    const previous = make('button','gl-prev');
    const next = make('button','gl-next');
    previous.setAttribute('aria-label','Предыдущая группа записей');
    next.setAttribute('aria-label','Следующая группа записей');
    const jump = make('select','gl-jump');
    jump.setAttribute('aria-label','Группа записей');
    const tools = make('div','gl-paging');
    tools.append(toggle,previous,jump,next);
    const input = make('input','gl-query');
    if (rule[4]) {
      input.type = 'search';
      input.placeholder = rule[4];
      input.maxLength = 100;
      input.setAttribute('aria-label',rule[4]+' в загруженных записях');
      bar.append(input);
    }
    bar.append(range,tools);
    anchor(list).before(bar);
    let shown = 0, all = false, first = null, lastSize = sizeOf(rule), lastMode = '';
    function redraw() {
      const limit = sizeOf(rule);
      const rows = rowsOf(list);
      const filter = list.closest('[data-gp-filter]')?.dataset.gpFilter;
      const selection = list.closest('.panel')?.querySelector('[role=tab][aria-selected=true]');
      const mode = (filter || '') + (selection?.textContent || '');
      const term = clean(input.value);
      const allowed = rows.filter(row => {
        if (row.hidden || row.hasAttribute('data-gg-omit') || row.hasAttribute('data-gq-hidden')) return false;
        if (filter === 'plus' && row.querySelector('.amount-negative')) return false;
        if (filter === 'minus' && row.querySelector('.amount-positive')) return false;
        return true;
      });
      const visible = term ? allowed.filter(row => clean(Array.from(row.children, item => item.textContent).join(' ')).includes(term)) : allowed;
      if (first !== visible[0] || mode !== lastMode) shown = 0;
      else if (limit && lastSize !== limit) shown = Math.floor(shown * lastSize / limit);
      first = visible[0];
      lastMode = mode;
      lastSize = limit;
      const count = visible.length;
      const pages = limit ? Math.ceil(count / limit) : 1;
      shown = Math.max(0, Math.min(shown, pages - 1));
      const target = location.hash ? list.querySelector(':target') : null;
      if (target && !all && limit && !bar.contains(document.activeElement)) {
        const index = visible.findIndex(row => row.contains(target));
        if (index >= 0) shown = Math.floor(index / limit);
      }
      const start = all || !limit ? 0 : shown * limit;
      const end = all || !limit ? count : Math.min(start + limit, count);
      const page = new Set(visible.slice(start,end));
      for (const row of rows) row.toggleAttribute('data-gl-rest', !page.has(row));
      bar.hidden = !limit || (allowed.length <= limit && !term && document.activeElement !== input);
      if (bar.hidden) return;
      tools.hidden = pages <= 1;
      write(range, count ? (start + 1) + '–' + end + ' из ' + count : 'Нет совпадений');
      write(toggle, all ? 'По частям' : 'Списком');
      toggle.title = all ? 'Показывать по ' + limit : 'Показать все загруженные записи';
      toggle.setAttribute('aria-pressed',String(all));
      if (jump.options.length !== pages) {
        jump.replaceChildren(...Array.from({ length: pages }, (_,i) => new Option((i+1)+' / '+pages, String(i))));
      }
      jump.value = String(shown);
      jump.hidden = previous.hidden = next.hidden = all;
      previous.disabled = !shown;
      next.disabled = shown + 1 >= pages;
    }
    function move(index) {
      shown = index;
      redraw();
      const bounds = bar.getBoundingClientRect();
      if (bounds.top < 54 || bounds.bottom > innerHeight - 80) bar.scrollIntoView({block:'start'});
    }
    previous.addEventListener('click', () => move(shown - 1));
    next.addEventListener('click', () => move(shown + 1));
    jump.addEventListener('change', () => move(Number(jump.value)));
    toggle.addEventListener('click', () => { all = !all; move(shown); });
    input.addEventListener('input', () => {shown=0; redraw();});
    input.addEventListener('blur', schedule);
    return {bar,redraw,remove() {
      bar.remove();
      for (const row of rowsOf(list)) row.removeAttribute('data-gl-rest');
    }};
  }
  // Explain explicit role requirements separately from failed service calls.
  // Never infer an entitlement, fetch a second copy, or replace a retry button.
  function clarify(main) {
    for (const box of main.querySelectorAll('.state--error')) {
      const title = box.querySelector(':scope > strong');
      const detail = box.querySelector(':scope > p');
      if (!title || !detail) continue;
      const message = detail.textContent.trim();
      let heading = '';
      if (box.closest('.operations-main') && /^Для участия требуется роль семьи GOD\.|^Управление мероприятиями доступно руководству GOD\./.test(message)) {
        heading = 'Доступ к мероприятиям';
      } else if (box.closest('.tradehelper-pairing-queue,.tradehelper-history') && message.includes('временно недоступн')) {
        heading = 'Сервис временно недоступен';
      }
      if (heading) {
        write(title,heading);
        box.classList.add('gl-message');
      }
    }
  }
  let frame = 0;
  function refresh() {
    frame = 0;
    const main = root.querySelector('#app-content, .staff-points-log__main, .operations-main');
    for (const [list,control] of active) {
      if (!main?.contains(list) || !control.bar.isConnected) {
        control.remove();
        active.delete(list);
      }
    }
    if (!main) return;
    clarify(main);
    for (const rule of rules) {
      for (const list of main.querySelectorAll(rule[0])) {
        const size = sizeOf(rule);
        let control = active.get(list);
        if (!size) {
          if (control) {
            control.remove();
            active.delete(list);
          }
          continue;
        }
        if (!control) {
          if (rowsOf(list).length <= size) continue;
          control = createPager(list,rule);
          active.set(list,control);
        }
        control.redraw();
      }
    }
  }
  function schedule() {
    if (!frame) frame = requestAnimationFrame(refresh);
  }
  new MutationObserver(changes => {
    if (changes.some(record => !record.target.closest?.('.gl-pages'))) schedule();
  }).observe(root, {subtree:true, childList:true, characterData:true, attributes:true,
    attributeFilter:['data-gg-omit','data-gq-hidden','data-gp-filter','aria-selected']});
  mobile.addEventListener('change', schedule);
  window.addEventListener('hashchange',schedule);
  refresh();
})();
