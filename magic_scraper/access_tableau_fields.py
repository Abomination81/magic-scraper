"""Bounded field/mark discovery within an independently proven summary row."""

FIELD_PROBES = r"""
 function filterState(filters,ignore){return JSON.stringify(filters.filter(f=>f.fieldName!==ignore).map(f=>({
  name:f.fieldName,type:f.filterType,all:f.isAllSelected,exclude:f.isExcludeMode,
  values:f.appliedValues?.map(v=>v.nativeValue),min:f.minValue?.nativeValue,max:f.maxValue?.nativeValue
 })).sort((a,b)=>a.name.localeCompare(b.name)));}
 async function proof(ws){
  const i=s.accessIdentity;if(!i||i.ws.name!==ws.name||i.sheetName!==w.activeSheet.name)throw {errorCode:'isolation_required'};
  const read=await page(ws,1),filters=await ws.getFiltersAsync(),f=filters.find(f=>f.fieldName===i.field);
  if(read.total!==1||read.limited!==false||read.p.data.length!==1||!f||f.isAllSelected||f.isExcludeMode||
   f.appliedValues?.length!==1||JSON.stringify(f.appliedValues[0].nativeValue)!==JSON.stringify(i.value))
    throw {errorCode:'field_probe_identity_drift'};
  return {filters,row:JSON.stringify({fields:read.p.columns.map(column),values:read.p.data[0].map(v=>v.nativeValue)})};
 }
 async function guardedProbe(action){
  let reject;const rejected=new Promise((_,r)=>reject=r);
  s.fieldProbe={token:args.probeToken,reject};
  try{return await Promise.race([action(),rejected]);}
  finally{if(s.fieldProbe?.token===args.probeToken)s.fieldProbe=null;}
 }
 async function fieldProbe(ws){
  const before=await proof(ws);let result,ignored;
  try{
   if(command==='access_dynamic_domain'){
    const sources=await ws.getDataSourcesAsync(),source=sources.find(d=>d.id===args.source);
    const f=source?.fields?.find(f=>f.id===args.field_id&&f.name===args.field);
    if(!f)throw {errorCode:'schema_field_binding_missing'};
    if(f.isGenerated===true)throw {errorCode:'generated_field_requires_existing_reader'};
    if(f.role==='measure'||f.columnType==='continuous')throw {errorCode:'categorical_probe_not_applicable'};
    if(sources.flatMap(d=>(d.fields||[]).filter(x=>x.name===f.name)).length!==1)
     throw {errorCode:'ambiguous_field_caption'};
    if(before.filters.some(x=>x.fieldName===f.name))throw {errorCode:'existing_filter_requires_domain_reader'};
    await guardedProbe(()=>ws.applyFilterAsync(f.name,[],s.api.FilterUpdateType.All));
    const filters=await ws.getFiltersAsync(),filter=filters.find(x=>x.fieldName===f.name);
    if(!filter||filter.filterType!=='categorical'||filter.isAllSelected!==true||filter.isExcludeMode)
     throw {errorCode:'all_values_filter_unconfirmed'};
    ignored=f.name;
    if(typeof filter.getFieldAsync!=='function')throw {errorCode:'field_binding_api_unavailable'};
    const bound=await filter.getFieldAsync(),native=id=>String(id).replace(/^(?:none|attr|avg|sum|min|max|count):(.+):[^:]+$/,'$1');
    if(native(bound.id)!==f.id||bound.dataSource?.id!==source.id)throw {errorCode:'schema_field_binding_mismatch'};
    const domain=await filter.getDomainAsync(s.api.FilterDomainType.Relevant);
    result={available:true,schema_binding_confirmed:true,domain_size:domain.values?.length??null,
     singleton:domain.values?.length===1,null_count:domain.values?.filter(v=>v.nativeValue===null).length??null,
     scope:'dynamic_filter_domain_for_one_summary_row'};
   }else{
    const i=s.accessIdentity;
    if(typeof ws.selectMarksByValueAsync!=='function'||typeof ws.getSelectedMarksAsync!=='function')
     throw {errorCode:'mark_reader_unavailable'};
    await guardedProbe(()=>ws.selectMarksByValueAsync([{fieldName:i.field,value:[i.value]}],s.api.SelectionUpdateType.Replace));
    const marks=await guardedProbe(()=>ws.getSelectedMarksAsync()),tables=marks.data||[];
    const rows=tables.reduce((n,t)=>n+(t.data||[]).length,0);
    const fields=tables.flatMap(t=>t.columns.map(column));
    const identityIndex=tables.length===1?tables[0].columns.findIndex(c=>c.fieldName===i.field):-1;
    const cellIndex=identityIndex>=0?(tables[0].columns[identityIndex].index??identityIndex):-1;
    const identityConfirmed=rows===1&&tables.length===1&&cellIndex>=0&&
      JSON.stringify(tables[0].data[0][cellIndex]?.nativeValue)===JSON.stringify(i.value);
    result={available:identityConfirmed,mark_identity_confirmed:identityConfirmed,fields:fields.slice(0,args.maxFields),
     truncated:fields.length>args.maxFields||rows>1,probe_rows:rows,scope:'selected_mark_in_one_summary_row'};
   }
  }catch(e){result={available:false,code:String(e.errorCode||'field_probe_error').replace(/[^a-z0-9_-]/gi,'_').slice(0,100),
    http_status:Number.isInteger(e.httpStatus)?e.httpStatus:null,
    permission:!!e.permission||/permission|forbidden|authentication/.test(String(e.errorCode||''))};}
  const after=await proof(ws);
  if(before.row!==after.row||filterState(before.filters,ignored)!==filterState(after.filters,ignored))
   throw {errorCode:'field_probe_state_drift'};
  return {...result,single_summary_row:true,summary_row_unchanged:true,filter_state_confirmed:true,
   parameter_state_confirmed:true};
 }
"""
