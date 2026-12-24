"""Metadata-only Tableau calls. Reader cells never leave the browser bridge."""

from .access_tableau_state import CHECK_STATE

ACCESS = r"""async ({command,args,cap}) => {
 const s=window.__magicTableau,w=s.viz.workbook;
 const error=e=>({limit:/parameter_state_drift|tableau_updates_paused|tableau_resume_unconfirmed/.test(String(e.errorCode||'')),code:String(e.errorCode||'metadata_error').replace(/[^a-z0-9_-]/gi,'_').slice(0,100),
   permission:/permission|401|403|authentication/i.test(String(e.message||e.errorCode||''))});
 const col=c=>({id:String(c.fieldId||c.id||c.fieldName||c.name||''),
   name:String(c.fieldName||c.name||c.id||''),type:String(c.dataType||'unknown')});
 const field=c=>({...col(c),
   generated:typeof c.isGenerated==='boolean'?c.isGenerated:null,
   hidden:typeof c.isHidden==='boolean'?c.isHidden:null,
   calculated:typeof c.isCalculatedField==='boolean'?c.isCalculatedField:null,
   role:typeof c.role==='string'?c.role:null,
   column_type:typeof c.columnType==='string'?c.columnType:null});
 const bounded=(xs,n)=>({items:xs.slice(0,n),count:xs.length,truncated:xs.length>n});
 const sheets=()=>w.activeSheet.sheetType==='worksheet'?[w.activeSheet]:(w.activeSheet.worksheets||[]);
 async function ws(){
   if(w.activeSheet.name!==args.sheet)await w.activateSheetAsync(args.sheet);
   if(w.activeSheet.name!==args.sheet)throw {errorCode:'sheet_activation_mismatch'};
   const x=sheets().find(x=>x.name===args.worksheet);
   if(!x)throw {errorCode:'worksheet_not_found'};return x;
 }
 async function source(x){const ds=(await x.getDataSourcesAsync()).find(d=>d.id===args.source);
   if(!ds)throw {errorCode:'datasource_not_found'};return ds;}
 __CHECK_STATE__
 async function reader(x){
   await checkState();
   let r;
   try {
     const options={ignoreSelection:true,includeAllColumns:true};
     if(args.mode==='summary')r=await x.getSummaryDataReaderAsync(1,options);
     else if(args.mode==='underlying')r=await x.getUnderlyingTableDataReaderAsync(args.table,1,options);
     else r=await (await source(x)).getLogicalTableDataReaderAsync(args.table,1,options);
     s.reader=r;
     const page=await r.getPageAsync(0);await checkState();
     return {fields:bounded(page.columns.map(col),args.maxFields),
       parameter_state_confirmed:true,
       rowCount:r.totalRowCount??null,rowCountLimited:page.isTotalRowCountLimited??null,
       sampleRows:(page.data||[]).length,scope:args.mode};
   } finally {if(r){await r.releaseAsync();s.reader=null;}}
 }
 try {
   let result;
   if(command==='access_workbook')result={name:w.name,
     sheets:bounded(w.publishedSheetsInfo.map(p=>({name:p.name,type:p.sheetType})),args.maxSheets)};
   else if(command==='access_state') {
     await checkState();result={confirmed:true};
   } else if(command==='access_prepare') {
     const paused=s.viz.automaticUpdatesArePaused===true;
     if(paused){
       if(typeof s.viz.resumeAutomaticUpdatesAsync!=='function')throw {errorCode:'tableau_updates_paused'};
       await s.viz.resumeAutomaticUpdatesAsync();
       if(s.viz.automaticUpdatesArePaused!==false)throw {errorCode:'tableau_resume_unconfirmed'};
     }
     result={resumed:paused,updatesPaused:s.viz.automaticUpdatesArePaused??null};
   } else if(command==='access_sheet') {
     if(w.activeSheet.name!==args.sheet)await w.activateSheetAsync(args.sheet);
     if(w.activeSheet.name!==args.sheet)throw {errorCode:'sheet_activation_mismatch'};
     result=bounded(sheets().map(x=>({name:x.name,type:x.sheetType})),args.maxWorksheets);
   } else if(command==='access_parameters') {
     const expectedState={};
     if(s.viz.automaticUpdatesArePaused===true)throw {errorCode:'tableau_updates_paused'};
     for(const [name,value] of Object.entries(args.parameters||{})){
       const p=(await w.getParametersAsync()).find(p=>p.name===name);
       if(!p)throw {errorCode:'parameter_not_found'};
       const choices=p.allowableValues?.allowableValues||[];
       const choice=choices.find(v=>v.nativeValue===value||v.aliasValue===value||v.formattedValue===String(value));
       const expected=choice?choice.nativeValue:value;
       const matches=current=>[current.nativeValue,current.aliasValue,current.formattedValue].some(v=>v===expected||String(v)===String(expected));
       if(matches(p.currentValue)){expectedState[name]=p.currentValue.nativeValue;continue;}
       const next=choice?(choice.hasAlias&&choice.aliasValue!=null?choice.aliasValue:choice.nativeValue):value;
       await p.changeValueAsync(next);
       const current=(await w.getParametersAsync()).find(p=>p.name===name).currentValue;
       if(!matches(current))throw {errorCode:'parameter_not_applied'};
       expectedState[name]=current.nativeValue;
     }
     s.expectedParameters=expectedState;await checkState();
     result={applied:true,names:Object.keys(args.parameters||{})};
   } else if(command==='access_columns')result={fields:bounded((await (await ws()).getSummaryColumnsInfoAsync()).map(col),args.maxFields)};
   else if(command==='access_sources') {
     const ds=await (await ws()).getDataSourcesAsync();
     result=bounded(ds.slice(0,args.maxSources).map(d=>({id:d.id,name:d.name,
       fields:bounded((d.fields||[]).map(field),args.maxFields),schemaAvailable:Array.isArray(d.fields)})),args.maxSources);
     result.count=ds.length;result.truncated=ds.length>args.maxSources;
   } else if(command==='access_controls') {
     const filters=await (await ws()).getFiltersAsync(),params=await w.getParametersAsync();
     result={filters:bounded(filters.map(f=>({name:f.fieldName,type:f.filterType,
       domainAvailable:typeof f.getDomainAsync==='function'})),args.maxFields),
       parameters:bounded(params.map(p=>({name:p.name,type:p.dataType,
       allowableType:p.allowableValues?.type||'unknown',
       choiceCount:(p.allowableValues?.allowableValues||[]).length})),args.maxFields)};
   } else if(command==='access_domain') {
     await checkState();
     const f=(await (await ws()).getFiltersAsync()).find(f=>f.fieldName===args.field);
     if(!f||typeof f.getDomainAsync!=='function')throw {errorCode:'domain_unavailable'};
     const d=await f.getDomainAsync(s.api.FilterDomainType.Relevant);
     await checkState();
     result={count:(d.values||[]).length,scope:'relevant_filter_domain',parameter_state_confirmed:true};
   } else if(command==='access_tables') {
     const x=await ws(),tables=args.source?await (await source(x)).getLogicalTablesAsync():await x.getUnderlyingTablesAsync();
     result=bounded(tables.map(t=>({id:t.id,name:t.caption})),args.maxTables);
   } else if(command==='access_reader')result=await reader(await ws());
   else if(command==='access_vds') {
     if(typeof s.viz.getVizQLDataServiceSessionInfo!=='function')throw {errorCode:'vds_sdk_unavailable'};
     const info=await s.viz.getVizQLDataServiceSessionInfo();
     if(!info.vizqlServerSessionId)throw {errorCode:'vds_handle_unavailable'};
     const headers={'Content-Type':'application/json','X-Session-Id':info.vizqlServerSessionId};
     if(info.globalSessionHeader)headers['Global-Session-Header']=info.globalSessionHeader;
     const r=await fetch('/api/v1/vizql-data-service/read-metadata',{method:'POST',credentials:'same-origin',headers,
       body:JSON.stringify({datasource:{workbookDatasourceId:args.source},includeHiddenFields:true})});
     // This endpoint is metadata only. Never return the credentials or opaque response.
     const text=await r.text();if(new TextEncoder().encode(text).byteLength>cap)throw {errorCode:'metadata_byte_limit'};
     let data;try{data=JSON.parse(text)}catch{throw {errorCode:'vds_non_json_response'}};
     result={status:r.status,accessible:r.ok&&!data.error&&!data.errors&&!data.errorCode&&Array.isArray(data.data),
       fields:bounded((Array.isArray(data.data)?data.data:[]).map(c=>({id:String(c.fieldName||''),
         name:String(c.fieldCaption||c.fieldName||''),type:String(c.dataType||'unknown'),
         hidden:!!c.hidden,table:String(c.logicalTableId||'')})),args.maxFields),
       responseKeys:typeof data==='object'&&data?Object.keys(data).slice(0,50):[],
       permission:r.status===401||r.status===403};
   } else throw {errorCode:'unknown_access_command'};
   if(new TextEncoder().encode(JSON.stringify(result)).byteLength>cap)throw {errorCode:'metadata_byte_limit'};
   return {result};
 }catch(e){return {error:error(e)}}
}""".replace("__CHECK_STATE__", CHECK_STATE)
