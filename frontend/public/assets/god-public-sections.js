/* Progressive enhancements for the GOD news, ranking and application instructions.
   All input is already rendered by the site. No API calls or persistent state. */
(() => {
  'use strict';
  const compact = text => text.replace(/\s+/g, ' ').trim().toLowerCase().replace(/ё/g, 'е');
  const current = '.public-shell > #main-content';
  let main, page, frame, feed, board;
  let stories = [], lastStory = '', compactView = false;
  // Keep the search when the reader opens a story and returns to this feed.
  let term = '', selected = '';
  const pages = new MutationObserver(bind);
  const changes = new MutationObserver(records => {
    if (frame || records.every(r => (r.target.parentElement?.closest('[data-gds-widget]') ||
      r.target.hasAttribute?.('data-gds-widget')))) return;
    frame = requestAnimationFrame(refresh);
  });

  function setupFeed(header) {
    const tools = document.createElement('div');
    tools.className = 'gds-search';
    tools.dataset.gdsWidget = '';
    tools.innerHTML = '<label><input type="search" aria-label="Поиск по новостям" placeholder="Поиск новостей" maxlength="96" autocomplete="off"></label>' +
      '<select aria-label="Источник новостей"></select>' +
      '<button class="gds-view" type="button" aria-label="Компактный список" title="Компактный список">' +
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">' +
      '<path d="M4 5h1 M4 12h1 M4 19h1 M10 5h10 M10 12h10 M10 19h10"/></svg></button>' +
      '<output aria-live="polite"></output>';
    const empty = document.createElement('div');
    empty.className = 'gds-empty';
    empty.hidden = true;
    empty.innerHTML = 'Таких новостей нет. <button type="button">Сбросить фильтры</button>';
    header.append(tools, empty);
    const input = tools.querySelector('input'), source = tools.querySelector('select');
    const counter = tools.querySelector('output');
    const view = tools.querySelector('.gds-view');
    function layout() {
      page.toggleAttribute('data-gds-list',compactView);
      view.setAttribute('aria-pressed',String(compactView));
      view.title=compactView ? 'Показать карточки' : 'Компактный список';
    }
    view.addEventListener('click',()=>{compactView=!compactView;layout();});
    layout();
    input.value = term;
    const index = page.querySelector('.news-index');
    index.addEventListener('click', e=>{
      if (e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || window.getSelection()?.toString()) return;
      const link=e.target.closest('a');
      if (link) {
        if(link.origin===location.origin && link.pathname.startsWith('/news/')) lastStory=link.pathname;
        return;
      }
      if (!e.target.closest('button,input,select')) e.target.closest('.news-card')?.querySelector('h2 a')?.click();
    });
    let cards = [];
    function apply() {
      term = input.value;
      selected = source.value;
      const words = compact(term).split(' ').filter(Boolean);
      let count = 0;
      stories = [];
      for (const card of cards) {
        const match = (!source.value || source.value === card.source) && words.every(w => card.text.includes(w));
        card.node.hidden = !match;
        card.node.toggleAttribute('data-gds-lead', match && !count);
        if (match) {
          count++;
          const link = card.node.querySelector('h2 a');
          if (link?.origin === location.origin && link.pathname.startsWith('/news/')) {
            stories.push({title: link.textContent, path:link.pathname});
          }
        }
      }
      const result = 'Найдено ' + count;
      if (counter.textContent !== result) counter.textContent = result;
      empty.hidden = count !== 0;
      if (lastStory && count) {
        const previous = cards.find(c=>c.node.querySelector('h2 a')?.pathname===lastStory);
        if (previous && !previous.node.hidden) {
          const card = previous.node;
          requestAnimationFrame(()=>{
            if(!card.isConnected) return;
            const rect=card.getBoundingClientRect();
            if (rect.top<0 || rect.bottom>innerHeight) card.scrollIntoView({block:'center',behavior:'instant'});
            card.querySelector('h2 a')?.focus({preventScroll:true});
          });
        }
        lastStory='';
      }
    }
    input.addEventListener('input', apply);
    source.addEventListener('change', apply);
    empty.querySelector('button').addEventListener('click', () => {
      source.value = input.value = '';
      apply();
      input.focus();
    });
    function update(nodes) {
      cards = nodes.map(node => {
        const from = node.querySelector('.news-meta :is(a,span)')?.textContent.trim() || '';
        const text = [...node.querySelectorAll('h2,.news-card__body > p,.news-meta')].map(e => e.textContent).join(' ');
        return {node, source: from, text: compact(text)};
      });
      const names = [...new Set(cards.map(row => row.source).filter(Boolean))].sort((a,b) => a.localeCompare(b,'ru'));
      source.replaceChildren(new Option('Все источники', ''), ...names.map(name => new Option(name, name)));
      if (names.length > 1 && names.includes(selected)) source.value = selected;
      source.hidden = names.length < 2;
      apply();
    }
    return {tools, empty, update};
  }

  function setupStory() {
    const article = page.querySelector('article');
    const body = article?.querySelector('.news-body');
    if (!body) return;
    const intro = article.querySelector('header > p');
    if (intro) {
      const excerpt = compact(intro.textContent).replace(/(?:…|\.{3})$/, '').trim();
      const text = [...body.querySelectorAll('p')].map(p => compact(p.textContent)).join(' ');
      intro.toggleAttribute('data-gds-duplicate', Boolean(excerpt) && text.startsWith(excerpt));
    }
    const meta=article.querySelector('.news-meta');
    if (!meta || article.querySelector('.gds-copy')) return;
    const copy=document.createElement('button');
    copy.dataset.gdsWidget='';
    copy.className='gds-copy';
    copy.type='button';
    copy.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">' +
       '<path d="M10 13.8a5 5 0 0 0 7.3 0l3-3a5 5 0 0 0-7.1-7.1L11 6M14 10a5 5 0 0 0-7.3 0l-3 3a5 5 0 0 0 7.1 7.1l2.2-2.2"/></svg><span aria-live="polite">Скопировать ссылку</span>';
    let timer;
    copy.addEventListener('click',async()=>{
      const address=location.origin+location.pathname;
      const label=copy.querySelector('span');
      try {
        await navigator.clipboard.writeText(address);
        label.textContent='Ссылка скопирована';
        clearTimeout(timer);
        timer=setTimeout(()=>{label.textContent='Скопировать ссылку';},2300);
      } catch {
        let field=meta.querySelector('input.gds-address');
        if(!field) {
          field=document.createElement('input');
          field.setAttribute('aria-label','Ссылка на публикацию');
          field.className='gds-address';
          field.readOnly=true;
          meta.append(field);
        }
        field.value=address;
        field.select();
        label.textContent='Скопируй выделенный адрес';
      }
    });
    meta.append(copy);
    const i=stories.findIndex(s=>s.path===location.pathname);
    if(i===-1 || stories.length<2) return;
    const more=document.createElement('nav');
    more.className='gds-more';
    more.setAttribute('aria-label','Соседние новости в ленте');
    for (const [index,direction] of [[i-1,'← Новее'],[i+1,'Ранее →']]) {
      const story=stories[index];
      if (!story) continue;
      const a=document.createElement('a');
      a.href=story.path;
      const title=document.createElement('strong');
      title.textContent=story.title;
      a.append(direction,title);
      more.append(a);
    }
    article.append(more);
  }

  // This calculator only sees the numeric scores displayed in the current table.
  // Scores are never attributed to a user or sent anywhere.
  function setupBoard(section) {
    const box=document.createElement('aside');
    box.className='gds-goal';
    box.dataset.gdsWidget='';
    box.setAttribute('aria-label','Расчёт цели по баллам');
    box.innerHTML='<div class="gds-goal-top"><h2>Сколько до топа?</h2>' +
      '<img src="/community.svg" alt=""></div>'+
      '<div class="gds-target" role="group" aria-label="Цель рейтинга">' +
      [1,3,10].map(n=>'<button type="button" data-place="'+n+'">Топ '+n+'</button>').join('') +
      '</div><div class="gds-pace"><span></span><b></b></div>'+
      '<label>Мои баллы<input type="number" step="1" min="0" max="999999999" inputmode="numeric" placeholder="0"></label>'+
      '<output role="status"></output><progress max="100" value="0" aria-label="Прогресс до цели"></progress>';
    const controls=document.createElement('div');
    controls.className='gds-filter';
    controls.dataset.gdsWidget='';
    controls.innerHTML='<label><input type="search" maxlength="70" autocomplete="off"></label>' +
      '<output aria-live="polite"></output>';
    const search=controls.querySelector('input');
    const count=controls.querySelector('output');
    const field=box.querySelector('input');
    const output=box.querySelector('output');
    const meter=box.querySelector('progress');
    const goals=[...box.querySelectorAll('button')];
    const opener=document.createElement('button');
    opener.className='gds-open';
    opener.type='button';
    opener.setAttribute('aria-expanded','false');
    opener.textContent='Сколько до топа?';
    opener.addEventListener('click',()=>{
      opener.setAttribute('aria-expanded',String(box.toggleAttribute('data-open')));
    });
    box.prepend(opener);
    const label=box.querySelector('.gds-pace span'), value=box.querySelector('.gds-pace b');
    const format = new Intl.NumberFormat('ru-RU',{useGrouping:'always'});
    const ending = new Intl.PluralRules('ru-RU');
    const points=n=>format.format(n)+' '+({one:'балл',few:'балла',many:'баллов'})[ending.select(n)];
    let items=[], target=10, activePeriod;
    function project() {
      const goal=items.find(r=>r.rank===target && Number.isFinite(r.score));
      if(!goal) return;
      for(const b of goals) b.setAttribute('aria-pressed',String(Number(b.dataset.place)===target));
      label.textContent=target+'-е место';
      value.textContent=format.format(goal.score);
      // A tie may resolve in either direction. Aim for a strictly higher score.
      const threshold=Math.floor(goal.score)+1;
      const own=field.valueAsNumber;
      const valid=field.validity.valid;
      const entered=Number.isFinite(own);
      const difference=threshold-own;
      output.textContent=!valid ? 'Укажи целое число от 0 до 999 999 999' :
        !entered ? 'Цель для обгона — '+points(threshold) :
          difference>0 ? 'До обгона ещё '+points(difference) : 'Твой результат выше';
      meter.value=valid && entered ? Math.min(100,100*own/threshold) : 0;
      meter.hidden=!entered || !valid;
    }
    function filter() {
      const key=compact(search.value);
      let matched=0;
      for(const r of items) {
        const match=!key || (key.startsWith('#') ? String(r.rank)===key.slice(1).trim() :
          String(r.rank)===key || String(r.score)===key.replace(',','.') || r.name.includes(key));
        r.node.hidden=!match;
        if(match) matched++;
      }
      count.textContent=!matched?'Нет совпадений':matched+' из '+items.length;
    }
    goals.forEach(b=>b.addEventListener('click',()=>{target=Number(b.dataset.place);project();}));
    field.addEventListener('input',project);
    search.addEventListener('input',filter);
    function update(table,rows) {
      items=rows;
      const period=page.querySelector('.activity-ranking__periods [aria-pressed="true"]')?.textContent;
      if (period!==activePeriod) {
        if (activePeriod) field.value='';
        activePeriod=period;
      }
      if (!table || !items.length) {box.remove();controls.remove();return;}
      if(!box.isConnected) page.append(box);
      if(controls.nextElementSibling!==table) table.before(controls);
      search.placeholder=items.some(i=>i.name) ? 'Ник, место или баллы' : 'Место или баллы';
      search.setAttribute('aria-label',search.placeholder);
      search.title='Для точного места введи # и номер';
      for(const b of goals) b.disabled=!items.some(r=>r.rank===Number(b.dataset.place) && Number.isFinite(r.score));
      if(!items.some(r=>r.rank===target && Number.isFinite(r.score))) target=Number(goals.find(b=>!b.disabled)?.dataset.place);
      box.hidden=!target;
      project();
      filter();
    }
    return {section,update};
  }
  function updateRanking() {
    const section=page.querySelector('.activity-ranking__results');
    if(!section) return;
    if(!board || board.section!==section) board=setupBoard(section);
    const table=section.querySelector('table');
    const rows=[...section.querySelectorAll('tbody tr')].map(node=>{
      const points=node.querySelector('.activity-ranking__points');
      const raw=points?.textContent.replace(/\s/g,'').replace(',','.');
      const score=/^\d+(\.\d+)?$/.test(raw)?Number(raw):NaN;
      const rank=Number(node.querySelector('.activity-ranking__rank')?.textContent.trim());
      const name=compact(node.querySelector('.activity-ranking__profile bdi')?.textContent || '');
      return {node,score,rank,name,points};
    });
    const max = rows.reduce((peak,r)=>Number.isFinite(r.score)?Math.max(peak,r.score):peak,0);
    for(const {node,score,rank,points} of rows) {
      if(max && points && Number.isFinite(score)) {
        points.style.setProperty('--gds-score',(100*score/max).toFixed(2)+'%');
        points.setAttribute('data-gds-bar','');
      } else if (points) {
        points.removeAttribute('data-gds-bar');
        points.style.removeProperty('--gds-score');
      }
      if(rank>=1 && rank<=3) node.dataset.gdsPlace=rank;
      else node.removeAttribute('data-gds-place');
    }
    board.update(table,rows);
  }
  function refresh() {
    frame = 0;
    if (!page?.isConnected) return;
    if (page.matches('.news-page')) {
      const header = page.querySelector(':scope > .public-page__header');
      const nodes = [...page.querySelectorAll('.news-index > .news-card')];
      if (!nodes.length || !header) {
        feed?.tools.remove();
        feed?.empty.remove();
        feed = null;
        return;
      }
      if (!feed || !header.contains(feed.tools)) feed = setupFeed(header);
      feed.update(nodes);
    } else if(page.matches('.news-detail')) setupStory();
    else if(page.matches('.activity-ranking')) updateRanking();
  }
  // React swaps public pages without a document reload. Detach when the route changes.
  function bind() {
    const next = document.querySelector(current);
    if (main !== next) {
      pages.disconnect();
      main = next;
      if (main) pages.observe(main, {childList:true});
    }
    const active = main?.querySelector(':scope > :is(.news-page,.news-detail,.activity-ranking)');
    if (active === page) return;
    changes.disconnect();
    cancelAnimationFrame(frame);
    feed = board = null;
    page = active;
    if (!page?.matches('.news-page,.news-detail')) {term = selected = lastStory = '';stories=[];}
    if (page) changes.observe(page, {childList:true, characterData:true, subtree:true});
    refresh();
  }
  const root = document.getElementById('root');
  if (root) {
    new MutationObserver(bind).observe(root, {childList:true});
    bind();
  }
})();
