/* Lightweight local previews for the management area. The existing app owns
   data, permissions, validation, confirmation and every write. */
(() => {
  'use strict';
  const root = document.getElementById('root');
  if (!root) return;

  const path = /^\/staff\/(orders|shop|raffle|activity|adjustments|audit|settings|notifications|news|knowledge|tradehelper)\/?$/;
  const number = new Intl.NumberFormat('ru-RU');
  const create = (tag, cls, label = '') => {
    const node = document.createElement(tag);
    node.className = cls;
    node.textContent = label;
    return node;
  };
  const write = (node, value) => {
    if (node.textContent !== value) node.textContent = value;
  };

  function shop(main) {
    const list = main.querySelector('.catalog-admin-list');
    if (!list) {
      main.querySelector('.gc-search')?.remove();
      main.querySelector('.gc-to-catalog')?.remove();
      return;
    }
    let bar = list.parentElement.querySelector('.gc-search');
    if (!bar) {
      bar = create('div', 'gc-search');
      const search = create('input', '');
      search.type = 'search';
      search.placeholder = 'Название или ID бонуса';
      search.setAttribute('aria-label', 'Поиск по каталогу бонусов');
      const count = create('span', '');
      count.setAttribute('role', 'status');
      bar.append(search, count);
      list.before(bar);
    }
    const actions = main.querySelector('.page-title__actions');
    if (actions && !actions.querySelector('.gc-to-catalog')) {
      const shortcut = create('button', 'button button--secondary gc-to-catalog', 'К каталогу');
      shortcut.type = 'button';
      shortcut.addEventListener('click', () => {
        main.querySelector('.catalog-admin-list')?.parentElement.scrollIntoView({block: 'start'});
        main.querySelector('.gc-search input')?.focus({preventScroll: true});
      });
      actions.append(shortcut);
    }
    const query = bar.querySelector('input').value.trim().toLocaleLowerCase('ru');
    const id = main.querySelector('.stack-form input[readonly]');
    let found = 0;
    for (const row of list.querySelectorAll('button')) {
      const key = row.querySelector('small')?.textContent.split(' · ')[0] || '';
      const name = row.querySelector('strong')?.textContent || '';
      row.hidden = !(key + ' ' + name).toLocaleLowerCase('ru').includes(query);
      if (!row.hidden) found++;
      row.classList.toggle('gc-selected', Boolean(id?.value && id.value === key));
    }
    write(bar.lastElementChild, found ? 'Найдено ' + found : 'Нет совпадений');
  }

  function calculation(main, kind) {
    const form = main.querySelector('.stack-form');
    const actions = form?.querySelector('.form-button-row');
    if (!actions) return;
    const field = name => form.elements.namedItem(name);
    let value = '';
    let label = '';
    let debit = false;
    if (kind === 'adjustments') {
      const amount = field('amount');
      const type = field('adjustment_type')?.value;
      const ledger = field('ledger')?.selectedOptions[0]?.textContent.split(' — ')[0];
      if (ledger && ['grant', 'fine', 'deduct'].includes(type) && amount?.validity.valid && amount.value) {
        debit = type !== 'grant';
        value = (debit ? '−' : '+') + number.format(amount.valueAsNumber);
        label = 'Изменение · ' + ledger;
      }
    } else {
      const winners = field('winner_limit');
      const points = field('prize_points');
      if (winners?.validity.valid && points?.validity.valid && winners.value && points.value) {
        label = 'Призовой фонд';
        value = number.format(winners.valueAsNumber * points.valueAsNumber) + ' балл.';
      }
    }
    let strip = form.querySelector('.gc-calculation');
    if (!strip && !value) return;
    if (!strip) {
      strip = create('div', 'gc-calculation');
      strip.setAttribute('role', 'status');
      strip.append(create('span',''), create('strong',''));
      actions.before(strip);
    }
    strip.hidden = !value;
    strip.classList.toggle('gc-debit', debit);
    write(strip.firstElementChild, label);
    write(strip.lastElementChild, value);
  }

  function preview(main) {
    const editor = main.querySelector('.news-editor');
    const title = editor?.querySelector('.news-editor__identity input');
    const [summary, body] = editor?.querySelectorAll('textarea') || [];
    const actions = editor?.querySelector('.form-button-row');
    if (!title || !summary || !body || !actions) return;
    let box = editor.querySelector('.gc-preview');
    if (!box) {
      box = create('details', 'gc-preview');
      box.append(create('summary', ''), create('h3', ''), create('p', ''), create('div', ''));
      actions.before(box);
    }
    const words = body.value.match(/\S+/gu)?.length || 0;
    write(box.children[0], 'Предпросмотр текста' + (words ? ' · ' + Math.ceil(words / 200) + ' мин чтения' : ''));
    // Keep unsaved copy inside its original inputs until explicitly requested.
    write(box.children[1], box.open ? title.value || 'Без заголовка' : '');
    write(box.children[2], box.open ? summary.value : '');
    write(box.children[3], box.open ? body.value : '');
  }

  // Keep the original editor mounted so switching sections preserves its draft.
  function settings(main) {
    const host = main.querySelector('.staff-settings');
    const board = host?.querySelector('.staff-settings-board');
    if (!board) return;
    const sections = [
      ['options', 'Параметры', board.querySelector('section:not(.staff-settings-section--access)')],
      ['access', 'Доступ', board.querySelector('.staff-settings-section--access')],
      ['design', 'Оформление', host.querySelector('.site-design-settings')],
    ].filter(([, , section]) => section);
    let bar = host.querySelector('.gc-settings-switch');
    const key = sections.map(([id]) => id).join(' ');
    if (bar && bar.dataset.sections === key) return;
    bar?.remove();
    if (sections.length < 2) {
      delete host.dataset.gcPane;
      return;
    }
    bar = create('div', 'gc-settings-switch');
    bar.dataset.sections = key;
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', 'Раздел настроек');
    const select = id => {
      host.dataset.gcPane = id;
      for (const b of bar.children) b.setAttribute('aria-pressed', String(b.dataset.pane === id));
    };
    for (const [id, label, section] of sections) {
      const b = create('button', '', label);
      b.type = 'button';
      section.id ||= 'gc-settings-' + id;
      b.setAttribute('aria-controls', section.id);
      b.dataset.pane = id;
      b.addEventListener('click', () => select(id));
      bar.append(b);
    }
    select(sections.find(([id]) => id === host.dataset.gcPane)?.[0] || sections[0][0]);
    board.before(bar);
  }

  function update(main, kind) {
    if (kind === 'settings') settings(main);
    if (kind === 'shop') shop(main);
    if (kind === 'raffle' || kind === 'adjustments') calculation(main, kind);
    if (kind === 'activity') {
      for (const input of main.querySelectorAll('.activity-rule-group input')) {
        input.classList.toggle('gc-edited', input.defaultValue !== input.value);
      }
    }
    if (kind === 'news') preview(main);
    if (kind === 'news' || kind === 'knowledge') {
      for (const field of main.querySelectorAll('textarea[maxlength]')) {
        const label = field.closest('label')?.querySelector('span');
        if (label) label.dataset.gcCount = number.format(field.value.length) + ' / ' + number.format(field.maxLength);
      }
    }
    if (kind === 'orders' || kind === 'audit' || kind === 'notifications') {
      const heading = main.querySelector('.page-title > div:first-child');
      if (!heading) return;
      let text = '';
      if (kind === 'orders') {
        const rows = main.querySelectorAll('.order-admin-list > article');
        const costs = [...rows].map(row => {
          const raw = row.querySelector('.staff-order__status strong')?.textContent.replace(/\s/g, '');
          return raw && /^\d+балл\.$/.test(raw) ? parseInt(raw, 10) : NaN;
        });
        if (rows.length) {
          text = 'На странице ' + number.format(rows.length);
          if (costs.every(Number.isSafeInteger)) text += ' · ' + number.format(costs.reduce((a,b) => a+b, 0)) + ' балл.';
        }
      } else if (kind === 'audit') {
        const count = main.querySelectorAll('tbody tr .audit-detail').length;
        if (count) text = 'Событий ' + number.format(count);
      } else {
        const labels = main.querySelectorAll('.browser-notifications__choice input');
        if (labels.length) text = 'Выбрано ' + [...labels].filter(input => input.checked).length + ' из ' + labels.length;
      }
      let badge = heading.querySelector('.gc-total');
      if (!text) {
        badge?.remove();
      } else {
        if (!badge) {
          badge = create('span', 'gc-total');
          heading.append(badge);
        }
        write(badge, text);
      }
    }
  }

  // A phone has only one column. Follow a successful selection to its editor.
  root.addEventListener('click', e => {
    const row = e.target.closest?.('[data-gc=shop] .catalog-admin-list button');
    if (!row) return;
    requestAnimationFrame(() => {
      const panel = row.closest('.admin-split')?.querySelector('section');
      const id = panel?.querySelector('input[readonly]')?.value;
      if (!id || id !== row.querySelector('small')?.textContent.split(' · ')[0]) return;
      const shortcut = root.querySelector('.gc-to-catalog');
      if (shortcut?.getClientRects().length) {
        panel.scrollIntoView({block: 'start'});
        const heading = panel.querySelector('h2');
        if (heading) {
          heading.tabIndex = -1;
          heading.focus({preventScroll: true});
        }
      }
    });
  });
  let pending = false;
  function refresh() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      const main = root.querySelector('#app-content');
      if (!main) return;
      const kind = main.closest('.app-shell--staff') && location.pathname.match(path)?.[1];
      if (!kind) {
        delete main.dataset.gc;
        return;
      }
      if (main.dataset.gc !== kind) main.dataset.gc = kind;
      update(main, kind);
    });
  }

  // Match client-side navigation, delayed lists and controlled field changes.
  new MutationObserver(() => {
    if (path.test(location.pathname) || root.querySelector('#app-content[data-gc]')) refresh();
  }).observe(root, { subtree: true, childList: true, characterData: true });
  for (const event of ['change', 'input', 'toggle', 'click']) {
    root.addEventListener(event, e => {
      if (e.target.closest?.('#app-content[data-gc]')) refresh();
    }, true);
  }
  refresh();
})();
