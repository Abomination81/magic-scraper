"""Bounded DOM inventory, including open shadow roots and rendered visibility."""

HELPERS = r"""
const secret = /(token|secret|password|passwd|authorization|cookie|api[_-]?key|signature|credential|session)/i;
const cut = (v, n=200) => String(v || '').replace(/\s+/g,' ').trim().slice(0,n);
function cssPath(el) {
  const root=el.getRootNode(); let path='';
  if(el.id && root.querySelectorAll('#'+CSS.escape(el.id)).length===1) path='#'+CSS.escape(el.id);
  else {
    const parts=[]; let cur=el;
    while(cur && cur.nodeType===1) {
      const siblings=cur.parentElement ? [...cur.parentElement.children].filter(x=>x.tagName===cur.tagName) : [cur];
      parts.unshift(cur.localName+':nth-of-type('+(siblings.indexOf(cur)+1)+')');
      cur=cur.parentElement;
    }
    path=parts.join(' > ');
  }
  return root instanceof ShadowRoot ? cssPath(root.host)+' >> '+path : path;
}
function visible(el) {
  if(el.type==='hidden' || el.closest('[hidden],[inert],[aria-hidden="true"]')) return false;
  const style=getComputedStyle(el);
  if(style.display==='none' || style.visibility==='hidden' || style.visibility==='collapse') return false;
  return [...el.getClientRects()].some(r=>r.width>0 && r.height>0);
}
function hashText(s) {
  let h=2166136261; for(let i=0;i<s.length;i++) h=Math.imul(h^s.charCodeAt(i),16777619);
  return (h>>>0).toString(16);
}
function label(el) {
  const labelled=(el.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>el.getRootNode().getElementById?.(id)?.textContent||'').join(' ');
  return cut(el.getAttribute('aria-label') || labelled.trim() || [...(el.labels||[])].map(x=>x.textContent).join(' ') ||
      el.getAttribute('title') || (['input','textarea','select'].includes(el.localName) ? el.getAttribute('placeholder') || el.name : el.textContent));
}
"""

FRAME_SELECTOR = "(el) => {" + HELPERS + "return cssPath(el);}"

INVENTORY = (
    r"""(limits) => {"""
    + HELPERS
    + r"""
  const controls=[], links=[], items=[], roots=[document], all=[];
  let scanned=0, nodeLimit=false, controlLimit=false, itemLimit=false, textLimit=false, optionsOmitted=0;
  for(let ri=0;ri<roots.length;ri++) {
    for(const el of roots[ri].querySelectorAll('*')) {
      if(++scanned>limits.nodes) { nodeLimit=true; break; }
      all.push(el); if(el.shadowRoot) roots.push(el.shadowRoot);
    }
    if(nodeLimit) break;
  }
  const selector='a[href],button,input,textarea,select,summary,[role="tab"],[role="button"],[role="menuitem"],[role="option"],[role="combobox"],[aria-haspopup],[aria-expanded],[onclick],[onmouseover]';
  for(const el of all) {
    const isVisible=visible(el), style=getComputedStyle(el);
    const menuParent=el.matches('nav li,nav .dropdown,[role="navigation"] li') && !!el.querySelector('ul,[role="menu"]');
    const scrollable=isVisible && el.clientHeight>0 && (el.scrollHeight>el.clientHeight+5 || el.scrollWidth>el.clientWidth+5)
      && (el===document.scrollingElement || /auto|scroll|overlay/.test(style.overflowY+' '+style.overflowX));
    if(el.matches('a[href]') && links.length<limits.controls*3) links.push({href:el.href,label:label(el),visible:isVisible});
    if(isVisible && el.matches('[data-record-id],[data-row-key],[data-id],[role="row"],[role="listitem"],tbody>tr')) {
      if(items.length>=limits.items) itemLimit=true;
      else items.push({selector:cssPath(el),record_key:cut(el.getAttribute('data-record-id')||el.getAttribute('data-row-key')||el.getAttribute('data-id')||el.getAttribute('aria-rowindex')||el.id,200),
        text:cut(el.innerText,limits.itemChars),text_truncated:(el.innerText||'').length>limits.itemChars,
        cells:[...el.querySelectorAll('td,[role="cell"],[role="gridcell"]')].slice(0,100).map(c=>cut(c.innerText,500))});
    }
    if(!el.matches(selector) && !menuParent && !scrollable) continue;
    if(controls.length>=limits.controls) { controlLimit=true; continue; }
    const form=el.form || el.closest('form');
    const sensitive=el.type==='password' || el.type==='file' || secret.test((el.name||'')+' '+(el.id||'')+' '+(el.autocomplete||''));
    const allOptions=el.localName==='select' ? el.options : [];
    const omittedOptions=Math.max(0,allOptions.length-limits.options);
    const options=Array.from({length:Math.min(allOptions.length,limits.options)},(_,i)=>allOptions[i]);
    optionsOmitted+=omittedOptions;
    const selected=options.filter(o=>o.selected).map(o=>sensitive?'[REDACTED]':cut(o.value,1000));
    controls.push({selector:cssPath(el),tag:el.localName,role:el.getAttribute('role')||'',name:scrollable&&!el.matches(selector)?cut(el.getAttribute('aria-label')||el.id||'Scroll region'):label(el),field:cut(el.name),
      type:el.type||'',visible:isVisible,disabled:el.matches(':disabled')||el.getAttribute('aria-disabled')==='true',sensitive,
      href:el.localName==='a'?el.href:'',download:el.hasAttribute('download'),target:el.getAttribute('target')||'',
      expanded:el.getAttribute('aria-expanded'),selected:el.getAttribute('aria-selected'),checked:!!el.checked,
      value_fingerprint:sensitive?'':hashText(String(el.value||'')),
      open:el.localName==='summary'?!!el.parentElement?.open:null,
      has_popup:el.getAttribute('aria-haspopup')||'',controls:el.getAttribute('aria-controls')||'',
      hover_menu:menuParent||el.hasAttribute('onmouseover'),multiple:!!el.multiple,selected_values:selected,
      omitted_options:omittedOptions,
      form_value_selectors:limits.formSelectors.filter(s=>{try{return s===cssPath(el)||el.matches(s)}catch{return false}}),
      explicit_click:limits.clickSelectors.some(s=>{try{return s===cssPath(el)||el.matches(s)}catch{return false}}),
      options:options.map(o=>({value:sensitive?'[REDACTED]':cut(o.value,1000),value_truncated:o.value.length>1000,label:cut(o.textContent),disabled:o.disabled||o.parentElement?.disabled||false,selected:o.selected})),
      form:form?{selector:cssPath(form),method:(form.method||'get').toUpperCase(),action:form.action||location.href,
        role:form.getAttribute('role')||'',valid:[...form.elements].every(e=>!e.willValidate||e.validity.valid),
        sensitive:[...form.elements].some(e=>e.type==='password'||e.type==='file')}:null,
      scroll:scrollable?{top:Math.round(el.scrollTop),left:Math.round(el.scrollLeft),height:el.scrollHeight,width:el.scrollWidth,
        view_height:el.clientHeight,view_width:el.clientWidth}:null});
  }
  let text='';
  outer: for(const root of roots) {
    const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT); let node;
    while((node=walker.nextNode())) {
      const parent=node.parentElement;
      if(!parent || parent.closest('script,style,template,noscript') || !visible(parent)) continue;
      text+=cut(node.textContent,limits.textChars)+' ';
      if(text.length>limits.textChars) { text=text.slice(0,limits.textChars);textLimit=true;break outer; }
    }
  }
  const stableText=text.replace(/\b\d{4}-\d{2}-\d{2}T[\d:.+Z-]+/g,'[time]').replace(/\b\d{1,2}:\d{2}:\d{2}\b/g,'[time]');
  return {url:location.href,title:document.title,controls,links,items,visible_text:text,
    content_fingerprint:hashText(stableText),shadow_roots:roots.length-1,
    limits:{node_limit:nodeLimit,control_limit:controlLimit,item_limit:itemLimit,text_limit:textLimit,options_omitted:optionsOmitted}};
}"""
)

MUTATION_CLOCK = r"""(() => {
  window.__magicLastMutation=performance.now();
  new MutationObserver(()=>{window.__magicLastMutation=performance.now()}).observe(document,{subtree:true,childList:true,characterData:true,attributes:true});
})()"""
