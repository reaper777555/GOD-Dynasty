/* GOD Dynasty — enrich only the rows and controls already allowed by the app.
   No network, persistence, HTML from users, reordering or form submission. */
(() => {
  const selector = '.app-shell .app-content';
  const all = (node, query) => Array.from(node.querySelectorAll(query));
  const el = (tag, cls, label = '') => {
    const node = document.createElement(tag);
    node.className = cls;
    node.textContent = label;
    return node;
  };
  const button = (label, action) => {
    const item = el('button', 'gq-button', label);
    item.type = 'button';
    item.addEventListener('click', action);
    return item;
  };
  const write = (node, value) => {
    if (node.textContent !== value) node.textContent = value;
  };
  const numeric = node => {
    const digits = node?.textContent?.replace(/\s/gu, '');
    return /^\d+$/.test(digits) ? Number(digits) : null;
  };
  const ratio = (value, max) => max > 0 ? (value / max * 100).toFixed(2) + '%' : '0%';
  const canonical = value => value.toLocaleLowerCase('ru').replace(/ё/g, 'е').trim();
  const views = new WeakMap();
  let directoryId = 0;

  // Local search never changes server-side pagination or removes hidden records.
  function lookup(host, anchor, rowSelector, hint, groupSelector) {
    const rows = all(host, rowSelector);
    let box = host.querySelector('.gq-find');
    if (!rows.length) {
      box?.remove();
      return;
    }
    if (!box) {
      box = el('div', 'gq-find');
      const input = el('input', 'gq-input');
      input.type = 'search';
      input.placeholder = hint;
      input.autocomplete = 'off';
      input.setAttribute('aria-label', hint + ' на этой странице');
      const count = el('span', 'gq-count');
      count.setAttribute('role', 'status');
      box.append(input, count);
      anchor.append(box);
      input.addEventListener('input', () => lookup(host, anchor, rowSelector, hint, groupSelector));
    }
    const query = canonical(box.firstElementChild.value);
    let total = 0;
    for (const row of rows) {
      const text = row.querySelector('.recruitment-table__person') || row;
      const match = !query || canonical(text.textContent).includes(query);
      row.toggleAttribute('data-gq-hidden', !match);
      if (match) total++;
    }
    if (groupSelector) {
      host.toggleAttribute('data-gq-searching', !!query);
      for (const group of all(host, groupSelector)) {
        group.toggleAttribute('data-gq-hidden', !!query && !group.querySelector(rowSelector + ':not([data-gq-hidden])'));
      }
    }
    write(box.lastElementChild, query ? (total ? total + ' из ' + rows.length : 'Нет совпадений') : '');
  }

  // Keep the full queue names in the headings. The compact mobile switcher
  // uses the same server totals, and disappears while searching across queues.
  const queueNames = {
    unassigned_applications: 'Заявки', pending_roles: 'Выдача FQ', departure_reviews: 'Выходы',
    application_cards: 'Карточки заявок', role_removals: 'Роли', blocked_nicknames: 'Ники',
    capture_publications: 'Сборы', capture_result_reviews: 'Капты', automatic_report: 'Сводка',
    recruitment_cases: 'Привязки', majestic_sources: 'Majestic'
  };
  function queueControls(host, grid, heading) {
    const groups = all(grid, ':scope > section').filter(section => section.querySelector('h3[id]'));
    let switcher = host.querySelector('.gq-queues');
    if (groups.length < 2) {
      switcher?.remove();
      delete grid.dataset.gqQueue;
      groups.forEach(section => section.removeAttribute('data-gq-rest'));
    } else {
      const current = groups.find(section => section.querySelector('h3').id === grid.dataset.gqQueue) || groups[0];
      grid.dataset.gqQueue = current.querySelector('h3').id;
      if (!switcher) {
        switcher = el('div', 'gq-queues');
        switcher.setAttribute('role', 'group');
        switcher.setAttribute('aria-label', 'Открытые очереди');
        grid.before(switcher);
      }
      groups.forEach((section, index) => {
        const title = section.querySelector('h3');
        const key = title.id.replace('staff-overview-queue-', '');
        const name = title.firstChild?.textContent.trim() || title.textContent;
        const count = title.querySelector('.staff-overview__queue-count')?.textContent || '';
        let btn = switcher.children[index];
        if (!btn) {
          btn = button('', () => {
            const currentGrid = host.querySelector('.staff-overview__attention-grid');
            if (!currentGrid) return;
            currentGrid.dataset.gqQueue = btn.dataset.queue;
            queueControls(host, currentGrid, heading);
          });
          btn.append(el('span',''), el('strong',''));
          switcher.append(btn);
        }
        write(btn.firstElementChild, queueNames[key] || name);
        write(btn.lastElementChild, count);
        btn.dataset.queue = title.id;
        btn.setAttribute('aria-label', name + ' · ' + count);
        btn.setAttribute('aria-pressed', String(current === section));
        section.toggleAttribute('data-gq-rest', current !== section);
      });
      while (switcher.children.length > groups.length) switcher.lastElementChild.remove();
    }

    // Hide only the extra guidance by default. Names, assignments, retry times,
    // review controls and waiting times remain on screen for every card.
    let details = heading.querySelector('.gq-guidance');
    const additional = grid.querySelector('.staff-overview__queue-link small + small:not(.staff-overview__queue-retry)');
    if (!additional) {
      details?.remove();
      grid.removeAttribute('data-gq-brief');
    } else {
      if (!details) {
        details = button('Пояснения', () => {
          details.setAttribute('aria-expanded', String(details.getAttribute('aria-expanded') !== 'true'));
          overview(host);
        });
        details.classList.add('gq-guidance');
        details.setAttribute('aria-expanded','false');
        heading.append(details);
      }
      grid.toggleAttribute('data-gq-brief', details.getAttribute('aria-expanded') !== 'true');
    }
  }

  function overview(host) {
    // Keep shortcut symbols consistent with the user's own navigation.
    const symbols = new Map(all(document, '.app-shell .app-nav a .gc-symbol').map(
      icon => [icon.closest('a').pathname, icon]));
    for (const link of all(host, '.staff-overview__shortcuts a,.staff-overview__sections a')) {
      const symbol = symbols.get(link.pathname);
      if (symbol && !link.querySelector('.gc-symbol')) link.prepend(symbol.cloneNode(true));
      const note = link.querySelector('small');
      if (note && !link.title) link.title = note.textContent;
    }
    // At phone widths the available sections become compact disclosures.
    all(host, '.staff-overview__sections > section').forEach(section => {
      const title = section.querySelector('h2');
      const list = section.querySelector('ul');
      if (!title || !list || section.querySelector('.gq-directory')) return;
      const toggle = button(title.textContent, () => {
        toggle.setAttribute('aria-expanded', String(toggle.getAttribute('aria-expanded') !== 'true'));
      });
      toggle.classList.add('gq-directory');
      list.id ||= 'gq-links-' + (++directoryId);
      toggle.setAttribute('aria-controls', list.id);
      toggle.setAttribute('aria-expanded','false');
      title.after(toggle);
    });
    const group = host.querySelector('.staff-overview__attention-grid');
    const heading = host.querySelector('#staff-overview-attention');
    if (heading) lookup(host, heading, '.staff-overview__attention-grid li', 'Поиск в очередях', '.staff-overview__attention-grid > section');
    if (!group || !heading) {
      host.querySelector('.gq-queues')?.remove();
      host.querySelector('.gq-guidance')?.remove();
      host.removeAttribute('data-gq-searching');
      if (heading) delete heading.dataset.gqTotal;
      return;
    }
    queueControls(host, group, heading);
    // Counts may exceed the number of previews, so the aggregate uses queue totals.
    const counts = all(group, '.staff-overview__queue-count').map(numeric);
    if (counts.length && !counts.includes(null)) {
      heading.dataset.gqTotal = String(counts.reduce((sum, count) => sum + count, 0));
    } else delete heading.dataset.gqTotal;
  }

  function jumpTo(node) {
    if (!node) return;
    if (node.tagName === 'DETAILS') node.open = true;
    const target = node.querySelector('summary') || node;
    if (!target.matches('summary,textarea,button,input,a')) target.tabIndex = -1;
    target.focus({preventScroll:true});
    node.scrollIntoView({block:'start', behavior:'instant'});
  }

  function application(host) {
    const heading = host.querySelector('.application-heading__meta');
    if (!heading) return;
    const targets = [
      ['Ответы', '.application-fields'], ['Скриншот', '.application-screenshot'],
      ['История', '.application-history'], ['Решение', '.application-review']
    ].filter(([,target]) => host.querySelector(target));
    const key = targets.map(([,target]) => target).join(',');
    if (views.get(heading) === key) return;
    views.set(heading, key);
    heading.querySelector('.gq-jumps')?.remove();
    if (targets.length < 2) return;
    const nav = el('nav', 'gq-jumps');
    nav.setAttribute('aria-label', 'Разделы заявки');
    for (const [label,target] of targets) {
      nav.append(button(label, () => jumpTo(host.querySelector(target))));
    }
    heading.append(nav);
  }

  function tasks(host) {
    const progress = host.querySelector('.task-work-progress');
    const boxes = all(host, '.task-checklist li input[type=checkbox]');
    if (progress && boxes.length) {
      progress.style.setProperty('--gq-level',ratio(boxes.filter(box => box.checked).length, boxes.length));
    } else progress?.style.removeProperty('--gq-level');
    const table = host.querySelector('.task-table');
    if (!table) {
      host.querySelector('.gq-focus')?.remove();
      return;
    }
    const rows = all(table, 'tbody tr');
    const panel = host.querySelector('.task-table-panel');
    if (!panel) return;
    const controls = panel.querySelector('.gq-focus') || el('div', 'gq-focus');
    if (!controls.parentElement) {
      controls.setAttribute('role','group');
      controls.setAttribute('aria-label','Показать задачи на этой странице');
      controls.append(el('span','gq-focus-label','На странице'));
      panel.querySelector('.task-filters')?.after(controls);
    }
    const options = [['Все','*'],['Просрочено','.task-overdue'],['Срочные','.task-priority--urgent'],
      ['На проверке','.task-status--review'],['Готово','.task-status--done']];
    const old = views.get(controls);
    let current = old?.table === table ? old.key : '*';
    if (!rows.some(row => row.querySelector(current))) current = '*';
    views.set(controls, {table, key:current});
    options.forEach(([label, query], i) => {
      const count = query === '*' ? rows.length : rows.filter(row => row.querySelector(query)).length;
      let btn = controls.children[i+1];
      if (!btn) {
        btn = button('', () => {
          views.set(controls,{table:host.querySelector('.task-table'),key:query});
          tasks(host);
        });
        btn.append(el('span', '', label), el('strong',''));
        controls.append(btn);
      }
      btn.disabled = !count;
      btn.setAttribute('aria-pressed',String(query === current));
      write(btn.lastElementChild, String(count));
    });
    rows.forEach(row => row.toggleAttribute('data-gq-hidden', current !== '*' && !row.querySelector(current)));
  }

  function attendance(host) {
    const lists = all(host, '.gathering-archive__counts, .gathering-counts');
    for (const list of lists) {
      // Ignore automatic capture results, online and voice counters.
      const fields = list.matches('.gathering-counts')
        ? all(list, ':scope > div[data-tone="success"] dd, :scope > div[data-tone="danger"] dd, :scope > div[data-tone="danger"] + div dd')
        : all(list, ':scope > span strong');
      const numbers = fields.map(numeric);
      const total = numbers.length === 3 && !numbers.includes(null) ? numbers.reduce((a,b) => a+b,0) : 0;
      list.toggleAttribute('data-gq-bar', !!total);
      if (!total) continue;
      list.style.setProperty('--gq-yes', ratio(numbers[0],total));
      list.style.setProperty('--gq-done', ratio(numbers[0]+numbers[1],total));
    }
  }

  function recruitment(host) {
    const table = host.querySelector('.recruitment-table');
    const recap = host.querySelector('.recruitment-recap');
    if (!table || !recap) return;
    const rows = all(table, 'tbody tr').map(row => all(row,'.recruitment-table__count'));
    all(recap, 'dt').forEach((dt, index) => {
      const cells = rows.map(r => r[index]).filter(Boolean);
      const numbers = cells.map(cell => numeric(cell.querySelector('strong')));
      const max = Math.max(...numbers);
      cells.forEach((cell, i) => {
        cell.style.setProperty('--gq-level', ratio(numbers[i],max));
        if (max) cell.title = 'Максимум в столбце за этот период — ' + max;
        else cell.removeAttribute('title');
        cell.toggleAttribute('data-gq-best', !!max && numbers[i] === max);
      });
    });
    const heading = host.querySelector('#recruitment-details-title');
    if (heading) lookup(host,heading,'.recruitment-table tbody tr','Найти рекрутера');
  }
  function support(host) {
    const pane = host.querySelector('.support-conversation, .support-new');
    const columns = host.querySelector('.support-columns');
    if (!columns) return;
    if (!pane) {
      host.querySelector('.gq-support-switch')?.remove();
      delete columns.dataset.gqPane;
      return;
    }
    const choose = (which, scroll = false) => {
      columns.dataset.gqPane = which;
      const nav = host.querySelector('.gq-support-switch');
      for (const btn of nav.children) btn.setAttribute('aria-pressed',String(btn.dataset.pane === which));
      if (scroll) nav.scrollIntoView({block:'start',behavior:'instant'});
    };
    if (views.get(columns) !== pane || !host.querySelector('.gq-support-switch')) {
      views.set(columns,pane);
      const nav = el('div', 'gq-support-switch');
      nav.setAttribute('role','group');
      nav.setAttribute('aria-label','Разделы поддержки');
      const list = button('Список', () => choose('list', true));
      const detail = button(pane.matches('.support-new') ? 'Форма' : 'Переписка', () => choose('ticket', true));
      list.dataset.pane = 'list';
      detail.dataset.pane = 'ticket';
      nav.append(list,detail);
      host.querySelector('.gq-support-switch')?.remove();
      columns.before(nav);
      choose('ticket', !!columns.closest('.app-content') && window.matchMedia('(max-width: 860px)').matches
        && columns.getBoundingClientRect().top < 0);
    }
    // Selecting the same conversation doesn't remount its component.
    if (!views.has(host)) {
      host.addEventListener('click', event => {
        if (event.target.closest('.support-queue a[aria-current="page"]') && host.querySelector('.gq-support-switch')) {
          choose('ticket',true);
        }
      });
      views.set(host,true);
    }
    const head = pane.querySelector('.support-conversation__head');
    if (head && pane.querySelector('.support-reply textarea') && !head.querySelector('.gq-to-reply')) {
      const go = button('К ответу', () => jumpTo(pane.querySelector('.support-reply textarea')));
      go.classList.add('gq-to-reply');
      head.append(go);
    } else if (head && !pane.querySelector('.support-reply textarea')) head.querySelector('.gq-to-reply')?.remove();
  }

  function recipients(host) {
    const field = host.querySelector('.family-report-form textarea[name=recipients]');
    const heading = field?.closest('label')?.querySelector('span');
    if (!heading) return;
    const form = field.form;
    const title = form?.querySelector('.family-report-form__title');
    const sections = form?.querySelector('.family-report-form__sections');
    if (title && sections && !form.querySelector('.gq-report-toggle')) {
      const toggle = button(title.textContent, () => {
        toggle.setAttribute('aria-expanded', String(toggle.getAttribute('aria-expanded') !== 'true'));
      });
      toggle.classList.add('gq-report-toggle');
      sections.id ||= 'gq-report-fields';
      toggle.setAttribute('aria-controls', sections.id);
      toggle.setAttribute('aria-expanded', String(form.contains(document.activeElement)));
      const expand = () => toggle.setAttribute('aria-expanded','true');
      sections.addEventListener('focusin', expand);
      form.addEventListener('invalid', expand, true);
      title.after(toggle);
    }
    const values = field.value.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
    const total = new Set(values).size;
    const duplicate = values.length - total;
    // The form retains its own validation. Only lengths are reflected in the DOM.
    heading.dataset.gqRecipients = String(total) + (duplicate ? ' · повторов ' + duplicate : '');
    heading.toggleAttribute('data-gq-duplicate', duplicate > 0);
  }

  function countText(field) {
    const label = field.closest('label');
    if (!label || field.maxLength < 1) return;
    if (field.value.length) label.dataset.gqLength = field.value.length + ' / ' + field.maxLength;
    else delete label.dataset.gqLength;
  }

  function refresh() {
    const root = document.querySelector(selector);
    if (!root) return;
    const host = root.querySelector('.staff-overview,.staff-applications,.departure-reviews,.task-board,.gatherings-page,.recruitment-report,.family-report-settings,.support-page');
    if (!host) return;
    if (host.matches('.staff-overview')) overview(host);
    if (host.matches('.staff-applications')) application(host);
    if (host.matches('.task-board')) tasks(host);
    if (host.matches('.gatherings-page')) attendance(host);
    if (host.matches('.recruitment-report')) recruitment(host);
    if (host.matches('.support-page')) support(host);
    if (host.matches('.departure-reviews') && host.querySelector('.departure-reviews__tabs')) {
      lookup(host,host.querySelector('.departure-reviews__tabs'),'.departure-reviews__list li','Имя или Static ID');
    }
    if (host.matches('.family-report-settings')) recipients(host);
    else all(host, 'textarea[maxlength]').forEach(countText);
  }

  const root = document.getElementById('root');
  if (!root) return;
  let frame = 0;
  function schedule() {
    if (!frame) frame = requestAnimationFrame(() => { frame = 0; refresh(); });
  }
  new MutationObserver(records => {
    if (records.some(record => record.target === root ||
        record.target.parentElement?.closest(selector) || record.target.matches?.(selector) ||
        Array.from(record.addedNodes).some(el => el.querySelector?.(selector)))) schedule();
  }).observe(root, {childList:true, characterData:true, subtree:true});
  root.addEventListener('change', event => {
    if (event.target.matches('.task-checklist input[type=checkbox]')) schedule();
  });
  root.addEventListener('input', event => {
    if (event.target.matches('.family-report-form textarea[name=recipients]')) recipients(event.target.closest('.family-report-settings'));
    if (event.target.matches('.support-page textarea,.staff-applications textarea,.task-board textarea')) {
      countText(event.target);
    }
  });
  schedule();
})();
