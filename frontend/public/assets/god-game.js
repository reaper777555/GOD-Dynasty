/* Game pages in GOD. Narrow the displayed records locally. All submissions,
   permissions and original filtering stay with the application. */
(() => {
  'use strict';
  const root=document.getElementById('root');
  if(!root)return;
  const entries=new WeakMap();
  const narrow=matchMedia('(max-width:920px)');
  const element=(tag,cls,label)=>{
    const node=document.createElement(tag);
    node.className=cls;
    if(label)node.textContent=label;
    if(tag==='button')node.type='button';
    return node;
  };
  function text(el,value){
    if(el.textContent!==value)el.textContent=value;
  }
  function once(scope,create){
    if(!entries.has(scope))entries.set(scope,create());
    return entries.get(scope);
  }
  const clean=value=>value.trim().toLowerCase().replace(/ё/g,'е');
  function filters(scope){
    const button=once(scope,()=>{
      const toggle=element('button','gg-reveal','Фильтры');
      const set=open=>{
        scope.dataset.ggOpen=String(open);
        toggle.setAttribute('aria-expanded',String(open));
      };
      const count=()=>[...scope.querySelectorAll('input:not([type=hidden]),select')].filter(el=>el.value && el.value!=='all').length;
      function update(){
        const total=count();
        text(toggle,total?'Фильтры · '+total:'Фильтры');
        if(scope.querySelector('[aria-invalid=true],[role=alert]') || scope.contains(document.activeElement) && document.activeElement!==toggle)set(true);
      }
      set(count()>0);
      toggle.addEventListener('click',()=>set(scope.dataset.ggOpen!=='true'));
      scope.addEventListener('input',update);
      scope.addEventListener('click',()=>requestAnimationFrame(update));
      scope.prepend(toggle);
      return update;
    });
    button();
  }

  function roster(scope){
    const filters=scope.querySelector('.majestic-members__filter-buttons');
    if(filters){
      const values=[...filters.querySelectorAll('strong')].map(e=>Number(e.textContent.replace(/\s/g,'')));
      if(values.length===3 && values[0]>0 && values.every(Number.isFinite)){
        filters.style.setProperty('--gg-online',Math.min(100,100*values[1]/values[0])+'%');
      }else filters.style.removeProperty('--gg-online');
    }
    for(const person of scope.querySelectorAll('.majestic-members__list .majestic-members__person')){
      const name=person.querySelector('.majestic-members__name')?.textContent.trim();
      if(!name)continue;
      const letters=name.split(/[ _]+/).slice(0,2).map(part=>Array.from(part)[0]||'').join('').toLocaleUpperCase();
      person.dataset.ggInitials=letters;
      person.dataset.ggShade=String(name.codePointAt(0)%4);
    }
  }

  function garage(vehicles){
    const section=vehicles.closest('section');
    const header=section?.querySelector('.majestic-family__section-header');
    if(!header)return;
    const draw=once(header,()=>{
      const input=element('input','gg-car-query');
      input.type='search';input.placeholder='Найти машину';input.maxLength=70;
      input.setAttribute('aria-label','Найти машину в гараже');
      const count=element('output','gg-car-count');
      const panel=element('div','gg-car-search');
      panel.append(input,count);header.append(panel);
      let openedForSearch=false;
      const apply=()=>{
        const term=clean(input.value);
        const more=section.querySelector('button[aria-controls="majestic-family-vehicles"]');
        const open=more?.getAttribute('aria-expanded')==='true';
        if(more && term && !open){
          // This control expands the existing snapshot, without issuing a request.
          openedForSearch=true;
          more.click();
        }else if(!term && openedForSearch){
          openedForSearch=false;
          if(open)more.click();
        }
        more?.closest('.majestic-family__more')?.toggleAttribute('data-gg-omit',Boolean(term));
        let matches=0;
        for(const row of section.querySelectorAll('.majestic-family__vehicles>li')){
          const found=clean(row.textContent).includes(term);
          row.toggleAttribute('data-gg-omit',!found);
          if(found)matches++;
        }
        count.hidden=!term;
        text(count,matches?'Найдено '+matches:'Ничего не найдено');
      };
      input.addEventListener('input',apply);
      return apply;
    });
    draw();
  }

  // Never sum the rating and wallet ledgers. This is only the family vault,
  // and only the rows actually present on the open page.
  const dollars=new Intl.NumberFormat('ru-RU',{useGrouping:'always',maximumFractionDigits:2});
  function money(list){
    const header=list.closest('.majestic-family__section')?.querySelector('.majestic-family__section-header');
    if(!header)return;
    const rows=[...list.querySelectorAll('.majestic-family__row-summary .majestic-family__sum')];
    let income=0,expense=0,valid=rows.length>0;
    for(const row of rows){
      const value=row.textContent.replace(/\s/g,'').match(/\$(\d+)(?:[,.](\d{1,2}))?$/);
      if(!value || !['-1','1','0'].includes(row.dataset.change)){valid=false;break;}
      const amount=Number(value[1])*100+Number((value[2]||'').padEnd(2,'0'));
      if(row.dataset.change==='-1')expense+=amount;
      else income+=amount;
    }
    let block=header.querySelector('.gg-flow');
    if(!valid){block?.remove();return;}
    if(!block){
      block=element('div','gg-flow');
      block.innerHTML='<span>По видимым операциям</span><b></b><b></b><i aria-hidden="true"></i>';
      header.append(block);
    }
    const [plus,minus]=block.querySelectorAll('b');
    text(plus,'+$'+dollars.format(income/100));
    text(minus,(expense?'−':'')+'$'+dollars.format(expense/100));
    block.style.setProperty('--gg-flow',100*income/Math.max(1,income+expense)+'%');
  }

  function segment(host,label,names){
    const panel=element('div','gg-switch');
    panel.setAttribute('role','group');panel.setAttribute('aria-label',label);
    const buttons=names.map((name,index)=>{
      const control=element('button','',name);
      control.append(element('b',''));
      control.setAttribute('aria-pressed',String(!index));
      panel.append(control);
      return control;
    });
    host.append(panel);
    return {panel,buttons};
  }
  function ranks(matrix){
    const head=matrix.querySelector('.majestic-management__panel-header');
    if(!head)return;
    const draw=once(head,()=>{
      const {buttons}=segment(head,'Фильтр прав',['Все','Включены','Выключены']);
      const empty=element('span','gg-empty','Нет совпадений');
      head.append(empty);
      let choice=0;
      const apply=()=>{
        const rows=matrix.querySelectorAll('.majestic-management__permissions>li');
        const counts=[rows.length,0,0];
        for(const row of rows){
          const type=row.querySelector('[data-enabled=true]')?1:2;
          counts[type]++;
          row.toggleAttribute('data-gg-omit',choice>0 && type!==choice);
        }
        buttons.forEach((b,index)=>{
          b.setAttribute('aria-pressed',String(index===choice));
          text(b.firstElementChild,String(counts[index]));
        });
        empty.hidden=!rows.length || counts[choice]>0;
      };
      buttons.forEach((b,i)=>b.addEventListener('click',()=>{choice=i;apply();}));
      return apply;
    });
    draw();
  }
  function matches(list){
    const head=list.parentElement.querySelector('.majestic-management__captures-meta');
    if(!head)return;
    const draw=once(head,()=>{
      const bar=element('div','gg-matches');
      const {buttons}=segment(bar,'Результат на текущей странице',['Все','Победы','Поражения']);
      const input=element('input','gg-match-query');
      input.type='search';input.maxLength=80;input.placeholder='Семья или район';
      input.setAttribute('aria-label','Найти капт на странице');
      const clear=element('button','gg-empty','Ничего не найдено · Сбросить');
      const strip=element('div','gg-streak');
      strip.setAttribute('aria-hidden','true');
      bar.append(input,strip,clear);head.append(bar);
      let choice=0;
      const apply=()=>{
        const rows=head.parentNode.querySelectorAll('.majestic-management__match');
        const term=clean(input.value);
        const counts=[rows.length,0,0],outcomes=[];
        let found=0;
        for(const row of rows){
          const toggle=row.querySelector('.majestic-management__match-toggle');
          const result=toggle?.querySelector('.majestic-management__chip')?.textContent.trim();
          const type=result==='Победа'?1:result==='Поражение'?2:0;
          row.dataset.ggResult=String(type);
          if(type)counts[type]++;
          outcomes.push(type);
          const show=(!choice || type===choice) && clean(toggle?.textContent||'').includes(term);
          row.toggleAttribute('data-gg-omit',!show);
          if(show)found++;
        }
        buttons.forEach((b,i)=>{
          text(b.firstElementChild,String(counts[i]));
          b.setAttribute('aria-pressed',String(i===choice));
        });
        if(strip.dataset.state!==outcomes.join('')){
          strip.dataset.state=outcomes.join('');
          strip.replaceChildren(...outcomes.map(type=>element('i','gg-result-'+type)));
        }
        clear.hidden=found>0 || !rows.length;
        bar.hidden=!rows.length;
      };
      buttons.forEach((b,i)=>b.addEventListener('click',()=>{choice=i;apply();}));
      clear.addEventListener('click',()=>{choice=0;input.value='';apply();input.focus();});
      input.addEventListener('input',apply);
      return apply;
    });
    draw();
  }
  function replays(scope){
    const inbox=scope.querySelector('.capture-replays__inbox');
    const detail=scope.querySelector('.capture-replays__detail');
    if(!inbox || !detail)return;
    once(inbox,()=>{
      inbox.addEventListener('click',e=>{
        if(!narrow.matches || !e.target.closest('.capture-replays__item'))return;
        requestAnimationFrame(()=>{
          const panel=scope.querySelector('.capture-replays__detail');
          if(panel){
            panel.tabIndex=-1;panel.focus({preventScroll:true});panel.scrollIntoView({block:'start'});
          }
        });
      });
      return true;
    });
    const head=detail.querySelector('.capture-replays__detail-head');
    if(head && !head.querySelector('.gg-back')){
      const back=element('button','gg-back','К списку ↑');
      back.addEventListener('click',()=>{
        inbox.scrollIntoView({block:'start'});
        (inbox.querySelector('[aria-current=true]')||inbox.querySelector('input'))?.focus({preventScroll:true});
      });
      head.append(back);
    }
  }
  let frame=0,main,watch;
  function refresh(){
    frame=0;
    const parent=root.querySelector('#app-content,.staff-points-log__main');
    if(main!==parent){
      watch?.disconnect();
      main=parent;
      if(main){
        watch=new MutationObserver(queue);
        watch.observe(main,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['data-enabled','data-change']});
      }
    }
    if(!main || !main.querySelector('.majestic-family,.majestic-management,.capture-replays,.staff-points-log__filters'))return;
    for(const [selector,container,records] of [
      ['.gg-flow','.majestic-family__section','.majestic-family__rows'],
      ['.gg-car-search','section','.majestic-family__vehicles'],
      ['.gg-matches','.majestic-management','.majestic-management__matches'],
      ['.gg-back','.capture-replays','.capture-replays__inbox']
    ]){
      for(const node of main.querySelectorAll(selector)){
        if(node.closest(container)?.querySelector(records))continue;
        entries.delete(node.parentElement);
        node.remove();
      }
    }
    const widgets=[
      ['.majestic-family__search,.staff-points-log__filters',filters],
      ['.majestic-members',roster],['.majestic-family__vehicles',garage],
      ['.majestic-family__rows',money],['.majestic-management__matrix',ranks],
      ['.majestic-management__matches',matches],['.capture-replays',replays]
    ];
    for(const [selector,fn] of widgets)main.querySelectorAll(selector).forEach(fn);
  }
  function queue(){if(!frame)frame=requestAnimationFrame(refresh);}
  new MutationObserver(records=>{
    if(!main?.isConnected && (main || records.some(r=>[...r.addedNodes].some(n=>n.nodeType===1 &&
       (n.matches('#app-content,.staff-points-log__main')||n.querySelector('#app-content,.staff-points-log__main'))))))queue();
  }).observe(root,{subtree:true,childList:true});
  refresh();
})();
