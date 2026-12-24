"""Discover extra fields through relevant domains scoped to one summary row."""

from .access_tableau_state import CHECK_STATE
from .access_tableau_fields import FIELD_PROBES

ENRICHMENT = r"""async ({command,args,cap})=>{
 const s=window.__magicTableau,w=s.viz.workbook;
 const error=e=>({limit:/parameter_state_drift|tableau_updates_paused|tableau_resume_unconfirmed|field_probe_.*drift|isolation_required/.test(String(e.errorCode||'')),code:String(e.errorCode||'enrichment_error').replace(/[^a-z0-9_-]/gi,'_').slice(0,100),permission:/permission|401|403/i.test(String(e.message||''))});
 const column=c=>({id:String(c.fieldId||c.id||''),name:c.fieldName||c.name,type:c.dataType||'unknown'});
 const list=()=>w.activeSheet.sheetType==='worksheet'?[w.activeSheet]:(w.activeSheet.worksheets||[]);
 __CHECK_STATE__
 let reader;
 async function page(ws,size){await checkState();reader=await ws.getSummaryDataReaderAsync(size,{ignoreSelection:true});s.reader=reader;
  try{const p=await reader.getPageAsync(0);await checkState();return {p,total:reader.totalRowCount,limited:p.isTotalRowCountLimited};}
  finally{await reader.releaseAsync();reader=null;s.reader=null;}}
 async function restore(){const saved=s.accessIdentity;if(!saved)return;
  if(saved.original.all)await saved.ws.applyFilterAsync(saved.field,[],s.api.FilterUpdateType.All);
  else await saved.ws.applyFilterAsync(saved.field,saved.original.values,s.api.FilterUpdateType.Replace);
  s.accessIdentity=null;}
 __FIELD_PROBES__
 try{
  if(w.activeSheet.name!==args.sheet)await w.activateSheetAsync(args.sheet);
  const ws=list().find(x=>x.name===args.worksheet);if(!ws)throw {errorCode:'worksheet_not_found'};
  let result;
  if(command==='access_isolate'){
   const {p}=await page(ws,args.maxIdentitySamples),filters=await ws.getFiltersAsync();
   const candidates=p.columns.map((c,i)=>({column:c,index:i,filter:filters.find(f=>f.fieldName===c.fieldName),
    values:[...new Set(p.data.map(row=>row[i]?.nativeValue).filter(v=>typeof v==='string'&&v.length>0&&v.length<=4000))]}))
    .filter(c=>c.filter?.filterType==='categorical'&&!c.filter.isExcludeMode&&c.values.length)
    .sort((a,b)=>b.values.length-a.values.length);
   let attempts=0;result={isolated:false,reason:'no_single_summary_row',attempts:0};
   for(const c of candidates){
    const original={all:!!c.filter.isAllSelected,values:(c.filter.appliedValues||[]).map(v=>v.nativeValue)};
    for(const value of c.values){
     if(attempts>=args.maxIdentitySamples)break;
     attempts++;s.accessIdentity={ws,sheetName:w.activeSheet.name,field:c.column.fieldName,value,original};
     await ws.applyFilterAsync(c.column.fieldName,[value],s.api.FilterUpdateType.Replace);
     const check=await page(ws,1);
     if(check.total===1&&check.p.data.length===1&&check.limited===false){
      result={isolated:true,identityField:c.column.fieldName,summary_rows:1,row_count_limited:false,
       parameter_state_confirmed:true,
       attempts,summaryFields:check.p.columns.map(column)};break;
     }
    }
    if(result.isolated)break;
    // Failed candidates must not leave additional filters narrowing later candidates.
    await restore();
   }
   result.attempts=attempts;
  }else if(command==='access_scoped_domain'){
   const identity=s.accessIdentity;
   if(!identity||identity.ws.name!==ws.name)throw {errorCode:'isolation_required'};
   if(identity.field===args.field)throw {errorCode:'identity_domain_excludes_own_filter'};
   await checkState();
   const f=(await ws.getFiltersAsync()).find(f=>f.fieldName===args.field);
   if(!f?.getDomainAsync)throw {errorCode:'domain_unavailable'};
   const d=await f.getDomainAsync(s.api.FilterDomainType.Relevant);
   // Recheck after the domain call, since Tableau actions can change worksheet state.
   const check=await page(ws,1),current=(await ws.getFiltersAsync()).find(f=>f.fieldName===identity.field);
   result={identityField:identity.field,domain_size:(d.values||[]).length,
    parameter_state_confirmed:true,
    isolated:check.total===1&&check.p.data.length===1&&check.limited===false&&!!current&&!current.isAllSelected&&!current.isExcludeMode&&
     current.appliedValues?.length===1&&JSON.stringify(current.appliedValues[0].nativeValue)===JSON.stringify(identity.value),
    singleton:(d.values||[]).length===1,scope:'relevant_domain_for_one_summary_row'};
  }else if(command==='access_dynamic_domain'||command==='access_selected_marks'){
   result=await fieldProbe(ws);
  }else if(command==='access_restore_identity'){
   await restore();
   result={restored:true};
  }else throw {errorCode:'unknown_enrichment_command'};
  if(new TextEncoder().encode(JSON.stringify(result)).byteLength>cap)throw {errorCode:'metadata_byte_limit'};
  return {result};
 }catch(e){
  try{await restore()}catch{return {error:{code:'identity_restore_failed',limit:true}}}
  return {error:error(e)}
 }
}""".replace("__CHECK_STATE__", CHECK_STATE).replace("__FIELD_PROBES__", FIELD_PROBES)
