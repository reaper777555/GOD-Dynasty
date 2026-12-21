// Keep the full server directory accessible from links and search.
(() => {
  "use strict";
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  function setupDirectory(){
    const list=document.getElementById("game-servers");
    const heading=document.querySelector(".server-status__heading");
    if(!list||!heading)return;
    const existing=heading.querySelector(".fh-directory");
    if(existing){
      if(existing.dataset.auto==="true" && document.querySelector(".family-home")){
        existing.dataset.auto="false";
        list.setAttribute("data-fh-closed","");
        existing.setAttribute("aria-expanded","false");
        existing.textContent="К списку";
      }
      return;
    }
    const trigger=document.createElement("button");
    trigger.className="fh-directory";trigger.type="button";
    trigger.setAttribute("aria-controls","game-servers");
    function show(expand){
      list.toggleAttribute("data-fh-closed",!expand);
      trigger.setAttribute("aria-expanded",String(expand));
      trigger.textContent=expand?"Скрыть список":"К списку";
    }
    const member=document.querySelector(".family-home,.landing-intro__actions a[href^='/dashboard'],.landing-intro__actions a[href^='/staff']");
    const linked=/^#(?:game-servers|server-)/.test(location.hash);
    trigger.dataset.auto=String(!member&&!linked);
    show(!member||linked);
    trigger.addEventListener("click",()=>{
      trigger.dataset.auto="false";
      const expand=list.hasAttribute("data-fh-closed");
      show(expand);
      if(expand){
        list.tabIndex=-1;
        list.focus({preventScroll:true});
        list.scrollIntoView({block:"nearest",behavior:reduce.matches?"instant":"smooth"});
      }
    });
    list.addEventListener("god:server-filter",()=>{trigger.dataset.auto="false";show(true);});
    heading.append(trigger);
  }
  function expandLinkedServer(){
    const trigger=document.querySelector(".fh-directory[aria-expanded=false]");
    if(trigger&&/^#(?:game-servers|server-)/.test(location.hash))trigger.click();
  }
  window.addEventListener("hashchange",expandLinkedServer);
  document.addEventListener("click",event=>{
    if(event.target.closest('a[href="#game-servers"],a[href="/#game-servers"]'))
      document.querySelector(".fh-directory[aria-expanded=false]")?.click();
  },true);
  const root=document.getElementById("root");
  if (root) {
    new MutationObserver(setupDirectory).observe(root, {childList:true, subtree:true});
    setupDirectory();
  }
})();
