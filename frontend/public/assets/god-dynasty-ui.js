/* Lightweight enhancements shared by the public React build and the deployed
   release. Account actions, resources and history continue to belong to React. */
(() => {
  'use strict';
  const root=document.getElementById('root');
  if (!root) return;
  const brands={majestic:"Majestic RP", russiaonline:"Россия Онлайн"};
  function projectName(text) {
    if(/^Majestic(?: RP)?(?:$|[ |·])/i.test(text))return 'majestic';
    if(/^(?:Россия Онлайн|Russia Online)(?:$|[ |·])/i.test(text))return 'russiaonline';
    return '';
  }
  function mark(element,id) {
    if (element && brands[id]) element.title=element.textContent.trim() || brands[id];
  }
  function markSources(scope){
    for(const node of scope.querySelectorAll('.news-meta a,.news-meta span'))mark(node,projectName(node.textContent.trim()));
  }
  let serverList;
  function markDirectory() {
    if(!serverList)return;
    for(const node of serverList.querySelectorAll('.game-server-list__filter button,.game-server-list__project h3')){
      mark(node,projectName(node.textContent.trim()));
    }
  }
  const projectsObserver=new MutationObserver(markDirectory);
  const paths = {
    '/news':'M4 5h14v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a1 1 0 0 1 1-1ZM18 9h3v10a2 2 0 0 1-2 2h-4M7 9h7M7 13h7M7 17h4',
    '/join':'M15.5 8a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0ZM3 21v-2a4 4 0 0 1 4-4h5M18 14v7m-3.5-3.5h7',
    '/leaderboard':'M7 3h10v6a5 5 0 0 1-10 0V3ZM7 5H3v2a5 5 0 0 0 5 5m9-7h4v2a5 5 0 0 1-5 5m-4 2v5m-4 2h8',
    '/marketplace':'M5 7h14l2 13H3L5 7ZM9 10V6a3 3 0 0 1 6 0v4',
    '/tradehelper':'m3 17 6-7 4 4 7-9m-6 0h6v6',
    '/':'m3 11 9-8 9 8v9h-6v-6H9v6H3v-9Z',
    profile:'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21v-2a4 4 0 0 1 4-4h8a4 4 0 0 1 4 4v2',
    time:'M12 2v20M3 7l18 10M3 17 21 7M9 4l3 3 3-3M9 20l3-3 3 3M3 11l4-1-1-4m12 0-1 4 4 1M3 13l4 1-1 4m12 0-1-4 4-1',
    arrow:'M4 12h16m-6-6 6 6-6 6',
    discord:'M8 5a14 14 0 0 0-4 1A17 17 0 0 0 2 17a16 16 0 0 0 5 2l1-2m8-12a14 14 0 0 1 4 1 17 17 0 0 1 2 11 16 16 0 0 1-5 2l-1-2M6.5 16a13 13 0 0 0 11 0M7 8a15 15 0 0 1 10 0M9 12v1m6-1v1',
    search:'M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0ZM16 16l6 6',
    server:'M4 3h16a1 1 0 0 1 1 1v5H3V4a1 1 0 0 1 1-1Zm-1 12h18v5a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-5ZM7 6h.5M7 18h.5M12 9v6'
  };
  function icon(name){
    const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('class','gd-icon');
    svg.setAttribute('viewBox','0 0 24 24');
    svg.setAttribute('aria-hidden','true');
    const path=document.createElementNS(svg.namespaceURI,'path');
    path.setAttribute('d',paths[name] || paths.profile);
    svg.append(path);
    return svg;
  }
  function decorate(el,name,after=false){
    if (!el || el.querySelector('.gd-icon')) return;
    if (after) el.append(icon(name)); else el.prepend(icon(name));
  }

  // A cut-letter display mark for this family. Keep the actual heading available
  // to assistive technology and in forced colours.
  function wordmark(title) {
    if(title.querySelector('.gd-lockup'))return;
    const mark=document.createElementNS('http://www.w3.org/2000/svg','svg');
    mark.setAttribute('viewBox','0 0 345 112');
    mark.setAttribute('class','gd-lockup');
    mark.setAttribute('aria-hidden','true');
    const letters={
      G:'M8 0H44V12H15L13 14V38H31V30H23V20H44V50H8L0 42V8Z',
      O:'M8 0H36L44 8V42L36 50H8L0 42V8ZM14 12V38H30V12Z',
      D:'M0 0H34L44 10V40L34 50H0ZM14 12V38H27L30 35V15L27 12Z',
      Y:'M0 0H15L23 18L31 0H46L30 32V50H16V32Z',
      N:'M0 50V0H14L31 26V0H44V50H31L13 24V50Z',
      A:'M0 50L14 0H34L48 50H34L32 42H16L14 50ZM19 31H29L24 11Z',
      S:'M8 0H43V12H14V19H36L44 27V42L36 50H0V38H30V31H8L0 23V8Z',
      T:'M0 0H44V12H29V50H15V12H0Z'
    };
    for(const [text,x,y,scale,colour] of [['GOD',22,0,1.31,'currentColor'],['DYNASTY',11,61,.96,'var(--gd-hot)']]){
      let offset=x;
      for(const char of text){
        const glyph=document.createElementNS(mark.namespaceURI,'path');
        glyph.setAttribute('fill',colour);
        glyph.setAttribute('fill-rule','evenodd');
        glyph.setAttribute('d',letters[char]);
        glyph.setAttribute('transform','translate('+offset+' '+y+') skewX(-11) scale('+scale+' 1)');
        mark.append(glyph);
        offset+=scale*(char==='A'?50:char==='Y'?47:48);
      }
    }
    title.setAttribute('aria-label','GOD Dynasty');
    if(!title.textContent.toLowerCase().includes('dynasty'))title.textContent='GOD Dynasty';
    title.append(mark);
  }

  function filter(project,code='') {
    const list=root.querySelector('#game-servers');
    if (!list) return;
    list.dispatchEvent(new CustomEvent('god:server-filter',{detail:{project,code}}));
    list.tabIndex=-1;
    list.focus({preventScroll:true});
    list.scrollIntoView({block:'start',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'});
  }

  function banner(region) {
    const title=region.querySelector('#landing-title');
    if(!title) return;
    wordmark(title);
    const actions=region.querySelector('.landing-intro__actions');
    decorate(actions?.querySelector('a.button--primary'),'arrow',true);
    decorate(actions?.querySelector('a[href^="/oauth/"]'),'discord');
    decorate(region.querySelector('#countdown-label'),'time');
  }
  function status(region) {
    const cards=region.querySelectorAll('.server-status__items > div,.game-monitor__project,.game-monitor__phoenix,.game-monitor__total');
    for (const card of cards) {
      const strong=card.querySelector('strong');
      if(strong && (card.parentElement.matches('.server-status__items') || card.matches('.game-monitor__project,.game-monitor__total'))) {
        const [project,value]=strong.textContent.split('·').map(x=>x.trim());
        if (value) {
          strong.dataset.gdName=project;
          strong.dataset.gdPlayers=value;
        } else {
          delete strong.dataset.gdName;
          delete strong.dataset.gdPlayers;
        }
      }
      if(strong?.dataset.gdName)strong.title=strong.textContent.trim();
      if(strong && !card.querySelector(".game-project-logo"))mark(strong,projectName(strong.textContent.trim()));
      if(card.querySelector('.gd-project'))continue;
      const title=card.querySelector('strong')?.textContent?.split('·')[0].trim();
      const names={'Все серверы':'all','Россия Онлайн':'russiaonline','Majestic RP':'majestic','Phoenix':'majestic'};
      if(!Object.hasOwn(names,title))continue;
      const button=document.createElement('button');
      button.type='button';
      button.className='gd-project';
      button.setAttribute('aria-label','Показать в списке · '+title);
      button.title=title+' ↓';
      card.dataset.gdProject=names[title];
      button.addEventListener('click',()=>filter(names[title],title==='Phoenix'?'RU15':''));
      card.append(button);
    }
  }

  // The earlier release has titles but no thumbnails. A current React build
  // renders images itself. Never replace the story with an unrelated cover.
  let latest,news;
  function safeCover(path) {
    if (typeof path!=='string') return '';
    try {
      const url=new URL(path,location.origin);
      return url.origin===location.origin && /^\/news\/media\/\d+\/image$/.test(url.pathname)
        ? url.pathname+url.search : '';
    } catch {return '';}
  }
  async function covers() {
    const response=await fetch('/api/public/news',{credentials:'omit',redirect:'error',signal:AbortSignal.timeout(8000)});
    if(!response.ok) throw new Error('feed');
    const {items}=await response.json();
    return new Map(items.map(item=>['/news/'+encodeURIComponent(item.slug),safeCover(item.cover_url)]));
  }
  async function preview() {
    if(!latest) return;
    markSources(latest);
    const cards=[...latest.querySelectorAll('article:not([data-god-cover]):not(:has(> img))')];
    if(!cards.length) return;
    for(const card of cards) card.dataset.godCover='pending';
    let map;
    try {map=await (news ||= covers());} catch {news=null; return;}
    for(const card of cards){
      if(!card.isConnected) continue;
      const title=card.querySelector('.news-preview-list__title a');
      const path=map.get(title?.pathname);
      if(!path) continue;
      const image=document.createElement('img');
      image.className="gd-legacy-cover";image.alt='';image.decoding='async';image.loading='lazy';
      image.addEventListener('error',()=>image.remove(),{once:true});
      image.src=path;card.append(image);
    }
  }

  // Protect the live server filter from a race with route hydration.
  let pendingJump;
  function jumpToServer(){
    pendingJump?.disconnect();
    const id=/^#server-((?:RU|RO)\d{1,3})$/.exec(location.hash)?.[1];
    if(!id || location.pathname!=='/')return;
    const run=()=>{
      if(!root.querySelector('#game-servers .gsv-search'))return false;
      pendingJump?.disconnect();
      filter(id.startsWith('RU')?'majestic':'russiaonline',id);
      return true;
    };
    if(run())return;
    const listener=new MutationObserver(run);
    pendingJump=listener;
    listener.observe(root,{childList:true,subtree:true});
    setTimeout(()=>listener.disconnect(),15000);
  }
  window.addEventListener('hashchange',jumpToServer);
  jumpToServer();

  // Quick search stays on this device. Only the two public lists are loaded.
  const normalize=s=>String(s||'').trim().toLowerCase().replace(/ё/g,'е').replace(/[\s._-]+/g,' ');

  const hasServers = () => (document.documentElement.dataset.services || '').split(' ').includes('servers');
  const destinations=[
    ['/','Главная','GOD Dynasty семья'],
    ['/guides','Гайды','инструкции текст'],
    ['/capture-map','Карта','изображения масштаб'],
    ['/animations','Анимации','видео записи'],
    ['/#game-servers','Онлайн серверов','проекты очередь','server'],
    ['/news','Новости','лента публикации обновления'],
    ['/leaderboard','Рейтинг семьи','топ активность баллы очки'],
    ['/marketplace','Маркет','маркетплейс рынок'],
    ['/join','Вступить в семью','подать заявку анкета discord']
  ];
  let quick;
  function shortcuts(){
    if(!header || header.querySelector('.gd-launch') || typeof HTMLDialogElement==='undefined')return;
    const button=document.createElement('button');
    button.type='button';
    button.setAttribute('aria-haspopup','dialog');
    button.setAttribute('aria-label','Поиск по GOD');
    button.title='Поиск по GOD  /';
    button.className='gd-launch';
    button.append(icon('search'));
    const key=document.createElement('kbd');
    key.textContent='/';
    button.append(key);
    const dialog=document.createElement('dialog');
    dialog.className='gd-search';
    dialog.setAttribute('aria-label','Поиск по GOD');
    dialog.innerHTML='<div class="gd-search-top"><input type="search" aria-label="Что найти" placeholder="Сервер, раздел или новость" autocomplete="off" maxlength="90" autofocus><button type="button" aria-label="Закрыть">×</button></div><div class="gd-match"></div><p role="status"></p>';
    const input=dialog.querySelector('input');
    if (!hasServers()) input.placeholder='Раздел или новость';
    const result=dialog.querySelector('.gd-match');
    const notice=dialog.querySelector('p');
    input.before(icon('search'));
    const trigger=()=>{
      if(dialog.open)return;
      input.value='';
      showResults();
      dialog.showModal();
      input.focus();
    };
    let entries=[],busy=false,partial=false,stamp=0,submitTerm=null;
    const aliases=new Map();
    function indexServers(items) {
      const links=[];
      for(const s of items){
        if(!/^(?:RU|RO)\d{1,3}$/.test(s?.id)||!s.name)continue;
        const project=s.id.startsWith('RU')?'Majestic RP':'Россия Онлайн';
        const words=s.id.startsWith('RU')?' маджестик ':' russia online ';
        links.push(['/#server-'+s.id,s.name+' · '+s.id,project+words+(aliases.get(normalize(s.name))||''),'server',project]);
      }
      return links;
    }
    async function readList(url){
      const r=await fetch(url,{credentials:'omit',redirect:'error',signal:AbortSignal.timeout(6000)});
      if(!r.ok)throw Error('feed');
      return r.json();
    }
    function loadIndex(){
      if(busy || Date.now()-stamp<60000)return;
      if(!aliases.size)document.dispatchEvent(new CustomEvent('god:server-aliases',{detail:aliases}));
      busy=true;
      partial=false;
      // The landing page has already fetched this list. Even while news
      // is loading, a code or city should be actionable immediately.
      const current=[...root.querySelectorAll('#game-servers .game-server-card')].map(card=>({
        id:card.querySelector('.game-server-card__id')?.textContent.trim(),
        name:card.querySelector('.game-server-card__identity strong')?.textContent.trim()
      }));
      if(current.length && !entries.length)entries=indexServers(current);
      const allLoaded=current.length && root.querySelector('#game-servers .game-server-list__filter button:first-child[aria-pressed=true]');
      const serverRequest=!hasServers() || allLoaded?{game_servers:{items:current}}:readList('/api/public/server-status');
      Promise.allSettled([serverRequest,readList('/api/public/news')]).then(([servers,stories])=>{
        const serverList=servers.value?.game_servers?.items;
        const newsList=stories.value?.items;
        partial=!Array.isArray(serverList)||!Array.isArray(newsList);
        const list=indexServers(Array.isArray(serverList)?serverList:current);
        for(const item of Array.isArray(newsList)?newsList:[]){
          if(item?.slug && item.title && !/^\.+$/.test(item.slug))list.push(['/news/'+encodeURIComponent(item.slug),item.title,item.source_name,'/news','Новости']);
        }
        entries=list;stamp=partial?0:Date.now();busy=false;
        if(dialog.open && input.value.trim() && document.activeElement===input){
          showResults(false);
          if(submitTerm===input.value)result.querySelector('a')?.click();
        }
        submitTerm=null;
      });
    }
    function showResults(fetch=true) {
      const term=normalize(input.value).replace(/^ру\s*(?=\d)/,'ru').replace(/^ро\s*(?=\d)/,'ro').replace(/^(ru|ro) (?=\d)/,'$1');
      if(term && fetch)loadIndex();
      const links=destinations.filter(item=>hasServers() || item[0]!=="/#game-servers").concat(term?entries:[]);
      const code=/^(?:ru|ro)\d{1,3}$/.test(term);
      const matches=links.filter(([path,text,keys])=>code?path==='/#server-'+term.toUpperCase():
        term.split(' ').every(word=>normalize(text+' '+(keys||'')).includes(word)));
      const fragment=document.createDocumentFragment();
      for(const [path,label,,sprite,source] of matches){
        const row=document.createElement('a');
        row.href=path;
        row.append(icon(sprite||path));
        const text=document.createElement('span');
        text.textContent=label;
        row.append(text);
        if(source){
          const note=document.createElement('small');
          note.textContent=source;
          mark(note,projectName(source));
          row.append(note);
        }
        row.append(icon('arrow'));
        row.addEventListener('click',e=>{
          dialog.close();
          if(location.pathname==='/' && row.hash.startsWith('#server-') && row.hash===location.hash && !e.ctrlKey && !e.metaKey && !e.shiftKey && !e.altKey){
            e.preventDefault();
            jumpToServer();
          }
        });
        fragment.append(row);
      }
      result.replaceChildren(fragment);
      result.scrollTop=0;
      notice.textContent=!term?'':busy?'Ищем…':partial?'Часть результатов временно недоступна':matches.length?'Найдено · '+matches.length:'Ничего не найдено';
    }
    dialog.querySelector('button').addEventListener('click',()=>dialog.close());
    dialog.addEventListener('click',e=>{
      const r=dialog.getBoundingClientRect();
      if(e.target===dialog && (e.clientX<r.left || e.clientX>r.right || e.clientY<r.top || e.clientY>r.bottom))dialog.close();
    });
    dialog.addEventListener('close',()=>{submitTerm=null;});
    input.addEventListener('input',()=>{submitTerm=null;showResults();});
    dialog.addEventListener('keydown',e=>{
      if(e.isComposing)return;
      if(e.key==='Enter' && e.target===input){
        e.preventDefault();
        const first=result.querySelector('a');
        if(first)first.click();
        else if(busy)submitTerm=input.value;
      }
      if(!['ArrowDown','ArrowUp'].includes(e.key))return;
      e.preventDefault();
      const rows=[input,...result.querySelectorAll('a')];
      const next=(rows.indexOf(e.target)+(e.key==='ArrowDown'?1:-1)+rows.length)%rows.length;
      rows[next].focus();
    });
    button.addEventListener('click',trigger);
    header.append(button,dialog);
    quick=button;
  }
  document.addEventListener('keydown',event=>{
    if(event.key!=='/' || event.altKey || event.ctrlKey || event.metaKey || event.isComposing || event.defaultPrevented)return;
    if(!quick?.isConnected || event.target.closest?.('input,textarea,select,[contenteditable=true]') || document.querySelector('dialog[open]'))return;
    event.preventDefault();
    quick.click();
  });

  let main,intro,header;
  const content=new MutationObserver(bind);
  const publisher=new MutationObserver(records=>{
    for(const change of records)for(const child of change.addedNodes){
      if(child.nodeType!==1 || child.matches('.gd-brand'))continue;
      if(child.matches('.news-meta,.news-meta *'))markSources(child.closest('.news-meta'));
      else if(child.querySelector('.news-meta'))markSources(child);
    }
  });
  const articles=new MutationObserver(preview);
  const watchBanner=new MutationObserver(()=>{
    if (intro) {banner(intro);status(intro);}
  });
  const watchHeader=new MutationObserver(navigation);
  function navigation() {
    if (!header) return;
    shortcuts();
    const logotype=header.querySelector('.public-wordmark > span');
    if(logotype && logotype.textContent.toLowerCase().includes('dynasty'))wordmark(logotype);
    const nav=header.querySelector('.public-nav__links');
    if (nav && hasServers() && !nav.querySelector('.gd-servers-link')){
      const servers=document.createElement('a');
      servers.className='gd-servers-link';
      servers.href='/#game-servers';
      servers.textContent='Серверы';
      nav.prepend(servers);
    }
    for (const a of header.querySelectorAll('.public-nav__links a'))decorate(a,a.classList.contains('gd-servers-link')?'server':a.pathname);
    const action=header.querySelector('.public-nav__action');
    decorate(action,action?.pathname.startsWith('/oauth/')?'discord':'profile');
  }
  function bind() {
    const welcome = root.querySelector("#welcome-title");
    if (welcome) wordmark(welcome);
    const top=root.querySelector('.public-shell > .public-header');
    if(header!==top){
      watchHeader.disconnect();
      header=top;
      if (header){
        navigation();
        watchHeader.observe(header,{childList:true,subtree:true});
      }
    }
    const next=root.querySelector('.public-shell > #main-content');
    if (next!==main){
      content.disconnect();
      publisher.disconnect();
      main=next;
      if(main){
        content.observe(main,{childList:true});
        publisher.observe(main,{childList:true,subtree:true});
        markSources(main);
      }
    }
    const home=main?.querySelector(':scope > .landing-intro');
    if (intro!==home){
      watchBanner.disconnect();
      intro=home;
      if (intro){
        banner(intro);status(intro);
        // Ignore the per-second calendar updates and watch only data/control boundaries.
        for(const target of intro.querySelectorAll('.landing-intro__actions,.server-status,.game-monitor')){
          watchBanner.observe(target,{childList:true,subtree:true,characterData:true});
        }
      }
    }
    const servers=main?.querySelector(':scope > #game-servers');
    if(servers!==serverList){
      projectsObserver.disconnect();serverList=servers;
      if(serverList) {
        markDirectory();
        projectsObserver.observe(serverList,{childList:true,subtree:true});
      }
    }
    const region=main?.querySelector(':scope > .latest-news');
    if(latest===region) return;
    articles.disconnect();
    latest=region;news=null;
    if(latest) {articles.observe(latest,{childList:true,subtree:true});preview();}
  }
  new MutationObserver(bind).observe(root,{childList:true});
  bind();
})();
