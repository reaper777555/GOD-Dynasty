/* Family navigation is projected from the links React has already granted.
   No route is fabricated, and storage contains only pinned section paths. */
(() => {
  'use strict';
  const root=document.getElementById('root');
  if(!root)return;
  // index.html also serves news, rankings and the public landing page. Only
  // load the full toolkit when a private route or a client-side entry needs it.
  const bundles=(document.currentScript?.dataset.gcAssets||'').split(' ');
  let loaded=false;
  function loadTools(){
    if(loaded)return;
    loaded=true;
    for(const file of bundles){
      if(!/^god-(?:game|personal|control|queues|pages)(?:-[0-9a-f]{12})?\.(?:css|js)$/.test(file))continue;
      const style=file.endsWith('.css');
      const el=document.createElement(style?'link':'script');
      const path='/assets/'+file;
      if(style){el.rel='stylesheet';el.href=path;}
      else {el.async=false;el.src=path;}
      document.head.append(el);
    }
  }
  if(/^\/(?:staff|dashboard|auctions|roster|birthdays|activity|wallet|shop|raffle|application|rewards)(?:\/|$)/.test(location.pathname))loadTools();

  function wordmark(title) {
    if(title.querySelector('.gc-lockup'))return;
    const mark=document.createElementNS('http://www.w3.org/2000/svg','svg');
    mark.setAttribute('viewBox','0 0 345 112');
    mark.setAttribute('class','gc-lockup');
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
    for(const [text,x,y,scale,colour] of [['GOD',22,0,1.31,'currentColor'],['DYNASTY',11,61,.96,'var(--member-accent,#ec5050)']]){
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
    title.append(mark);
  }
  const shape={
    search:'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0Zm-2.5 5.5L22 22',
    star:'m12 2 3 6.4 7 1-5 5 .9 7L12 18l-6 3.4 1-7-5-5 7-1Z',
    close:'M6 6l12 12M6 18 18 6', next:'m9 6 6 6-6 6',swap:'M3 8h17l-5-5M21 16H4l5 5',
    dashboard:'M3 3h7v10H3zM14 3h7v6h-7zM3 17h7v4H3zM14 13h7v8h-7z',
    staff:'m12 2 9 4v5q0 7-9 11Q3 18 3 11V6Z M8 11l4 4 4-4M8 7l4 4 4-4',
    roster:'M15 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM3 21v-2a6 6 0 0 1 6-5h4a6 6 0 0 1 6 5v2M19 4q6 4 0 7',
    birthdays:'M3 21h18M4 20v-9h16v9M4 15q2 3 4 0 2 3 4 0 2 3 4 0 2 3 4 0M7 11V7M12 11V5M17 11V7M12 2v.1',
    'majestic-family':'M3 19V8l9-5 9 5v11M7 19V10h10v9M7 14h10M7 18h10',
    'operations.html':'M3 6h18v15H3zM7 3v6M17 3v6M3 11h18M9 16l2 2 4-4',
    auctions:'M2 21h11M7 8l6-6 7 7-6 6zM10 12l-6 6M8 6l8 8M13 3l6 6',
    activity:'M2 12h5l4-9 3 18 3-9h5',wallet:'M21 8H4a2 2 0 0 1 0-4h13v4M2 6v13a2 2 0 0 0 2 2h17V8M21 12h-5a2 2 0 0 0 0 4h5',
    shop:'M4 10h16v11H4zM2 6h20v5H2zM12 6v15M12 6C1-6 1 9 12 6c11-12 11 3 0 0Z',
    raffle:'M2 5h20v4a3 3 0 0 0 0 6v4H2v-4a3 3 0 0 0 0-6ZM15 5v2m0 4v2m0 4v2',
    support:'M3 14v-2a9 9 0 0 1 18 0v4a5 5 0 0 1-5 5h-4M3 12h4v6H3zM17 12h4v6h-4z',
    notifications:'M5 10a7 7 0 0 1 14 0v4l2 3H3l2-3ZM10 21h4',
    applications:'M8 4h8v4H8zM8 6H4v15h16V6h-4M8 14l3 3 5-6',
    'departure-reviews':'M11 3H3v18h8m-1-9h12l-5-5m5 5-5 5',
    recruitment:'M3 21h18M7 17v-6m5 6V7m5 10V3',
    tasks:'M2 5l2 2 4-4M2 13l2 2 4-4M11 5h10M11 13h10M11 20h10',
    gatherings:'M12 21S5 14 5 9a7 7 0 0 1 14 0c0 5-7 12-7 12ZM14 9a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z',
    ranks:'m3 9 9-6 9 6M3 15l9-6 9 6M3 21l9-6 9 6',
    captures:'M20 12a8 8 0 1 1-16 0 8 8 0 1 1 16 0ZM12 1v6M12 17v6M1 12h6M17 12h6M13.5 12a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0Z',
    'capture-replays':'M3 9h18v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM3 9l-.7-3.1a1 1 0 0 1 .8-1.2L19 1.5a1 1 0 0 1 1.2.8l.6 3.1L3 9ZM7 4l3.6 3.4M13.5 2.7l3.6 3.4M10 12l5 3-5 3Z',
    reports:'M4 3h16v18H4zM8 16v-3m4 3V7m4 9v-6',
    news:'M5 4h16v16H4a2 2 0 0 1-2-2V8h3v10M9 9h8M9 13h8M9 17h4',
    knowledge:'M2 4q6-1 10 2 4-3 10-2v15q-6-1-10 2-4-3-10-2ZM12 6v15',
    orders:'m12 2 9 5v10l-9 5-9-5V7ZM3 7l9 5 9-5M12 12v10M7 5l9 5',
    adjustments:'M4 8h16M8 4v8M4 17h16',
    'points-log':'M4 4h16v16l-4-2-4 2-4-2-4 2ZM8 9h8m-8 4h5',
    audit:'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6M10 6v4l3 1',
    tradehelper:'M3 5h18v14H3zM3 10h18M7 15h4',
    settings:'M3 7h3m5 0h10M3 17h10m5 0h3M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0ZM18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0Z'
  };
  function icon(id){
    const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('viewBox','0 0 24 24');
    svg.setAttribute('aria-hidden','true');
    svg.classList.add('gc-symbol');
    const path=document.createElementNS(svg.namespaceURI,'path');
    path.setAttribute('d',shape[id]||shape.next);
    svg.append(path);
    return svg;
  }

  const keyOf=a=>a.pathname.split('/').pop();
  const normalized=s=>s.toLowerCase().replace(/ё/g,'е').trim();
  const button=(css,label,symbol)=>{
    const el=document.createElement('button');
    el.type='button'; el.className=css; el.title=label;
    el.setAttribute('aria-label',label);
    if(symbol)el.append(icon(symbol));
    return el;
  };
  function addNav(shell,nav){
    const staff=shell.classList.contains('app-shell--staff');
    const storage='god.pins.v1.'+(staff?'staff':'member');
    const sidebar=nav.closest('.sidebar');
    const label=a=>a.textContent.trim();
    const links=()=>Array.from(nav.querySelectorAll('a[href]')).filter(a=>a.origin===location.origin);
    const buttons=new Map();
    const drawer=document.createElement('div');
    drawer.className='gc-tools';
    const trigger=button('gc-find','Найти раздел','search');
    trigger.append('Найти раздел');
    const hint=document.createElement('kbd');hint.textContent='/';trigger.append(hint);
    const pins=document.createElement('div');
    pins.className='gc-pins';
    drawer.append(trigger,pins);
    nav.before(drawer);
    const mobile=button('gc-mobile','Найти раздел','search');
    shell.querySelector('.mobile-app-header')?.append(mobile);
    const dialog=document.createElement('dialog');
    dialog.className='gc-menu';
    dialog.setAttribute('aria-label','Разделы GOD Dynasty');
    dialog.innerHTML='<header><input type="search" autocomplete="off" maxlength="64" placeholder="Найти раздел" aria-label="Поиск по разделам" autofocus></header><div class="gc-results"></div><footer role="status"></footer>';
    const top=dialog.querySelector('header');
    const cancel=button('gc-exit','Закрыть','close');
    top.prepend(icon('search'));top.append(cancel);
    const field=top.querySelector('input'), list=dialog.querySelector('.gc-results'), note=dialog.querySelector('footer');
    shell.append(dialog);
    let pinned=[];
    try{
      const data=JSON.parse(localStorage.getItem(storage));
      if(Array.isArray(data))pinned=[...new Set(data.filter(i=>typeof i==='string'))].slice(0,4);
    }catch{}
    const selected=(entries=links())=>pinned.map(value=>entries.find(a=>a.pathname===value)).filter(Boolean);
    const go=a=>{
      if(dialog.open)dialog.close();
      if(a.isConnected && links().includes(a))a.click();
    };
    function updatePins(){
      pins.replaceChildren();
      for(const a of selected()){
        const el=button('gc-jump',label(a),keyOf(a));
        if(a.matches('[aria-current=page]'))el.setAttribute('aria-current','page');
        const short={'majestic-family':'Банк и гараж',support:'Поддержка',roster:'Состав',
          'capture-replays':'Откаты',recruitment:'Рекрутеры','points-log':'Начисления',
          'departure-reviews':'Выходы','operations.html':'События',ranks:'Ранги',tasks:'Задачи',
          reports:'Сводка',knowledge:'База знаний',adjustments:'Баллы',shop:'Бонусы'};
        const caption=document.createElement('span');
        caption.textContent=short[keyOf(a)]||label(a);
        el.append(caption);
        el.addEventListener('click',()=>go(a));
        pins.append(el);
      }
    }
    function render(){
      const term=normalized(field.value).split(/\s+/);
      const entries=links(),favorites=selected(entries);
      const names={roster:'игроки участники',applications:'анкеты прием',wallet:'баланс',orders:'заказы',
        'majestic-family':'деньги казна машины транспорт',tradehelper:'tradehelper',support:'помощь тикет',
        knowledge:'техническая помощь техпомощь решения ошибки запуск микрофон',
        activity:'опыт баллы',captures:'бои',raffle:'призы',notifications:'оповещения'};
      const rows=entries.filter(a=>term.every(word=>normalized([label(a),names[keyOf(a)],a.pathname,
        a.closest('[role=group]')?.getAttribute('aria-label')].join(' ')).includes(word)));
      rows.sort((a,b)=>Number(favorites.includes(b))-Number(favorites.includes(a)));
      list.replaceChildren();
      for(const a of rows){
        const row=document.createElement('div');
        const open=button('gc-go',label(a),keyOf(a));
        if(a.matches('[aria-current=page]'))open.setAttribute('aria-current','page');
        open.append(label(a));
        open.addEventListener('click',()=>go(a));
        const active=favorites.includes(a);
        const pin=button('gc-pin',(active?'Открепить ':'Закрепить ')+label(a),'star');
        pin.setAttribute('aria-pressed',String(active));
        pin.addEventListener('click',()=>{
          const saved=selected().map(link=>link.pathname);
          if(!active && saved.length>=4){
            note.textContent='Уже закреплено 4 раздела. Сними одну звезду.';return;
          }
          pinned=active?saved.filter(i=>i!==a.pathname):[...saved,a.pathname];
          try{localStorage.setItem(storage,JSON.stringify(pinned));}catch{}
          updatePins();render();
          list.querySelectorAll('.gc-pin')[[...list.querySelectorAll('.gc-go')].findIndex(x=>x.textContent===label(a))]?.focus();
        });
        row.append(open,pin);list.append(row);
      }
      note.textContent=rows.length?'Звезда закрепляет раздел в меню · '+favorites.length+' из 4':'Раздел не найден';
    }
    function open(){
      if(dialog.open || document.querySelector('dialog[open]'))return;
      field.value='';render();dialog.showModal();list.scrollTop=0;field.focus();
    }
    trigger.addEventListener('click',open);
    mobile.addEventListener('click',open);
    cancel.addEventListener('click',()=>dialog.close());
    dialog.addEventListener('click',e=>{
      const r=dialog.getBoundingClientRect();
      if(e.target===dialog && (e.clientX<r.left || e.clientX>r.right || e.clientY<r.top || e.clientY>r.bottom))dialog.close();
    });
    field.addEventListener('input',()=>{render();list.scrollTop=0;});
    dialog.addEventListener('keydown',e=>{
      if(e.isComposing)return;
      if(e.key==='Escape'){
        e.stopPropagation();e.preventDefault();
        if(field.value){field.value='';render();field.focus();}else dialog.close();
      }
      if(e.key==='Enter' && e.target===field){e.preventDefault();list.querySelector('.gc-go')?.click();}
      if(e.key==='ArrowDown' || e.key==='ArrowUp'){
        e.preventDefault();
        const all=[field,...list.querySelectorAll('.gc-go')];
        all[(all.indexOf(e.target)+(e.key==='ArrowDown'?1:-1)+all.length)%all.length].focus();
      }
    });
    const shortcut=e=>{
      if(e.defaultPrevented || e.isComposing || e.altKey || e.ctrlKey || e.metaKey || e.key!=='/' ||
        e.target.closest?.('input,textarea,select,[contenteditable=true],[role=dialog]')||
        document.querySelector('.app-content [aria-modal=true]'))return;
      e.preventDefault();open();
    };
    document.addEventListener('keydown',shortcut);
    const set=(group,expanded)=>{
      group.dataset.gcFold=expanded?'open':'shut';
      buttons.get(group).setAttribute('aria-expanded',String(expanded));
    };
    // Keep contextual titles (a person, task or error) and actions. Only the
    // name of the section already selected in the sidebar is redundant.
    const aliases={
      'staff':['Управление GOD'], 'captures':['Капты семьи'],
      'majestic-family':['Семья в Majestic'], 'orders':['Выдача заказов'],
      'shop':['Бонусы за активность'], 'wallet':['Счета и история'],
      'raffle':['Розыгрыши','Розыгрыши GOD'], 'tradehelper':['Лицензии TradeHelper'],
      'support':['Очередь поддержки','Техническая поддержка'], 'audit':['Журнал событий'],
    };
    const main=shell.querySelector('#app-content');
    const bar=shell.querySelector('.mobile-app-header');
    function syncHeading(){
      const active=nav.querySelector('a[aria-current=page],a.is-active');
      const name=active ? label(active) : '';
      if(bar && bar.dataset.gcSection!==name)bar.dataset.gcSection=name;
      if(!main)return;
      const names=name ? [name,...(aliases[keyOf(active)]||[])] : [];
      for(const h of main.querySelectorAll('.page-title h1,.fl-heading h1,.staff-overview__hero h1')){
        const duplicate=names.includes(h.textContent.trim());
        h.toggleAttribute('data-gc-duplicate',duplicate);
        h.closest('.page-title')?.toggleAttribute('data-gc-compact',duplicate);
      }
    }
    const titles=new MutationObserver(records=>{
      if(records.some(r=>r.target.nodeName==='H1' || r.target.parentElement?.closest('h1') ||
        [...r.addedNodes].some(n=>n.nodeType===1 && (n.matches('h1')||n.querySelector('h1')))))syncHeading();
    });
    if(main)titles.observe(main,{subtree:true,childList:true,characterData:true});
    function reveal(item){
      requestAnimationFrame(()=>{
        if(!item.isConnected)return;
        const el=item.getBoundingClientRect(),area=nav.getBoundingClientRect();
        if(el.bottom>area.bottom)nav.scrollTop+=el.bottom-area.bottom+3;
        else if(el.top<area.top)nav.scrollTop-=area.top-el.top+3;
      });
    }
    function showActive(active){
      if(!active)return;
      const group=active.closest('.staff-nav-group');
      if(group && buttons.has(group)) {
        for(const [other] of buttons)if(staff || other===group)set(other,other===group);
      }
      reveal(active);
    }
    let last;
    function refresh(){
      syncHeading();
      const groups=Array.from(nav.querySelectorAll('.staff-nav-group'));
      for(const [group,btn] of buttons)if(!nav.contains(group)){btn.remove();buttons.delete(group);}
      const active=nav.querySelector('a[aria-current=page],a.is-active');
      const current=active?.closest('.staff-nav-group');
      for(const group of groups){
        const heading=group.querySelector('.staff-nav-group__title');
        if(!heading)continue;
        if(!buttons.has(group)){
          const fold=button('gc-group',heading.textContent.trim());
          fold.append(heading.textContent.trim(),icon('next'));
          heading.after(fold);
          buttons.set(group,fold);
          fold.addEventListener('click',()=>{
            const expand=group.dataset.gcFold==='shut';
            if(staff && expand)for(const [other] of buttons)if(other!==group)set(other,false);
            set(group,expand);
            if(expand && staff)reveal(fold);
          });
          set(group,!staff || (current||groups[0])===group);
        }
        group.toggleAttribute('data-gc-current',group===current);
      }
      if(last!==active){
        last=active;
        showActive(active);
      }
      for(const a of links()){
        const id=keyOf(a);
        if(!shape[id] || a.querySelector('.gc-symbol'))continue;
        a.prepend(icon(id));
      }
      const mode=sidebar.querySelector('.sidebar__switch');
      if(mode && !mode.querySelector('.gc-symbol'))mode.append(icon('swap'));
      updatePins();
      if(dialog.open)render();
    }
    refresh();
    const changes=new MutationObserver(refresh);
    changes.observe(nav,{childList:true,subtree:true,attributes:true,attributeFilter:['aria-current','href']});
    const drawerState=new MutationObserver(()=>{
      if(sidebar.classList.contains('is-open'))showActive(last);
    });
    drawerState.observe(sidebar,{attributes:true,attributeFilter:['class']});
    return ()=>{
      drawerState.disconnect();
      titles.disconnect();
      changes.disconnect();
      document.removeEventListener('keydown',shortcut);
      dialog.remove();mobile.remove();drawer.remove();
      for(const [group,btn] of buttons){btn.remove();delete group.dataset.gcFold;}
    };
  }
  let current,dispose;
  function bind(){
    const nav=root.querySelector('.app-shell .sidebar .app-nav');
    if(nav || root.querySelector('.tradehelper-activation'))loadTools();
    if(current!==nav){
      dispose?.();current=nav;
      dispose=nav?addNav(nav.closest('.app-shell'),nav):null;
    }
    for(const brand of root.querySelectorAll(':is(.app-shell .sidebar,.mobile-app-header,.operations,.auth-gate,.staff-points-log__masthead) .brand > span')){
      if(!brand.querySelector('.gc-lockup'))wordmark(brand);
    }
  }
  const route=new MutationObserver(records=>{
    if(records.some(r=>[...r.addedNodes,...r.removedNodes].some(n=>n.nodeType===1 &&
       (n.matches('.app-shell,.sidebar,.app-nav,.brand,.tradehelper-activation,.auth-gate,.operations,.staff-points-log,.mobile-app-header')||
        n.querySelector('.app-shell,.sidebar,.app-nav,.brand,.tradehelper-activation')))))bind();
  });
  route.observe(root,{childList:true,subtree:true});
  bind();
})();
