"""Metadata inventory for column pickers and export dialogs; no cell extraction."""

import re
from urllib.parse import urlsplit

OPEN_DIALOG = re.compile(
    r"\b(view data|show fields|choose columns|select columns|column chooser|column visibility|export|download)\b",
    re.I,
)
FINAL_ACTION = re.compile(
    r"^(?:download|export|save|submit|generate)(?:\s+(?:csv|excel|xlsx|file|data|all|selected|report))?$",
    re.I,
)
FILE_PATH = re.compile(r"\.(?:csv|xlsx?|pdf|zip|parquet|jsonl|ndjson)(?:$|[/?])|/(?:vudcsv|tempfile)/", re.I)
FILE_ROUTE = re.compile(r"/(?:download|export|exports)(?:/|$)", re.I)
METADATA_ROUTE = re.compile(r"(?:options|settings|schema|columns|fields|metadata|dialog|preview)", re.I)


def download_route(url):
    path = urlsplit(url).path
    # Tableau uses tempfile for ordinary rendering after changing a filter/parameter.
    # Its numbered layout response is not a CSV/export-file endpoint.
    if re.fullmatch(r"/vizql/.+/tempfile/sessions/[^/]+/layouts/-?[0-9]+/?", path):
        return False
    return bool(FILE_PATH.search(path) or FILE_ROUTE.search(path) and not METADATA_ROUTE.search(path))


DIALOG_INVENTORY = r"""({maxFields}) => {
 const visible=e=>!!(e.getClientRects().length)&&getComputedStyle(e).visibility!=='hidden';
 const text=e=>(e?.getAttribute('aria-label')||e?.textContent||'').trim().replace(/\s+/g,' ').slice(0,300);
 const containers=[...document.querySelectorAll('[role=dialog],dialog,[aria-modal=true],.dt-button-collection')].filter(visible);
 const pickers=[...document.querySelectorAll('[role=listbox]')].filter(e=>visible(e)&&/field|column/i.test(e.getAttribute('aria-label')||e.closest('[data-tb-test-id]')?.getAttribute('data-tb-test-id')||''));
 for(const p of pickers)if(!containers.some(c=>c.contains(p)))containers.push(p);
 // Tableau's separate View Data window is itself a viewer, not an ARIA dialog.
 if(document.querySelector('[data-tb-test-id="show-fields-btn"]'))containers.push(document.body);
 return containers.slice(0,12).map(root=>{
  const fields=[],seen=new Set(),add=(id,name,kind,selected)=>{
   if(!name||/^\(?all\)?$/i.test(name)||seen.has(id))return;seen.add(id);
   fields.push({id:id||name,name,type:'unknown',kind,selected});};
  for(const e of root.querySelectorAll('[role=columnheader],th'))if(visible(e))add(e.getAttribute('data-field')||text(e),text(e),'visible_column',true);
  for(const e of root.querySelectorAll('[role=option],[role=menuitemcheckbox],input[type=checkbox],[role=checkbox],.buttons-columnVisibility')){
   if(!visible(e))continue;
   const label=e.labels?.[0]||e.closest('label');
   const name=e.getAttribute('data-field')||e.getAttribute('title')||text(label)||text(e);
   const id=e.getAttribute('data-itemvalue')||e.getAttribute('data-field')||e.getAttribute('data-column')||name;
   // Checkbox labels in an export/field chooser advertise selectable fields.
   if(e.matches('[role=option]')&&!e.closest('[role=listbox]'))continue;
   add(id,name,'selectable_field',e.checked??(e.classList.contains('active')||e.getAttribute('aria-selected')==='true'||e.getAttribute('aria-checked')==='true'));
  }
  const formats=[...root.querySelectorAll('input[type=radio],select option')].filter(e=>visible(e)||e.tagName==='OPTION').map(e=>({value:e.value,name:text(e.labels?.[0])||text(e)||e.value,selected:e.checked??e.selected}));
  const actions=[...root.querySelectorAll('button,[role=button],a')].filter(visible).map(e=>({name:text(e),href:e.tagName==='A'?e.href:'',download:e.hasAttribute('download')}));
  return {title:root.getAttribute('aria-label')||text(root.querySelector('h1,h2,h3,[role=heading]')),
    fields:fields.slice(0,maxFields),field_count:fields.length,truncated:fields.length>maxFields,
    formats:formats.slice(0,30),actions:actions.slice(0,30)};
 });
}"""

CONTROL_CONTEXT = r"""e=>({inDialog:!!e.closest('[role=dialog],dialog,[aria-modal=true],.dt-button-collection'),
 final:!!e.matches('[download],[data-tb-test-id="download-data-Button"],[data-tb-test-id="export-crosstab-export-Button"]'),
 opens:!!e.getAttribute('aria-haspopup')||!!e.getAttribute('aria-controls')})"""
