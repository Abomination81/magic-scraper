"""Browser-side bridge using the publisher's supported Tableau Embedding API."""

SETUP = r"""async ({url, origin, parameters={}}) => {
  const api = await import(origin + '/javascripts/api/tableau.embedding.3.latest.min.js');
  const viz = new api.TableauViz();
  const state = window.__magicTableau = {api, viz, ready:false, error:null, reader:null};
  viz.addEventListener(api.TableauEventType.FirstInteractive, () => state.ready=true);
  viz.addEventListener(api.TableauEventType.VizLoadError, e => state.error=e.detail?.errorCode || 'load_error');
  for(const [name,value] of Object.entries(parameters)) {
    const parameter=document.createElement('viz-parameter');
    parameter.setAttribute('name',name);parameter.setAttribute('value',String(value));
    viz.appendChild(parameter);
  }
  viz.src=url; viz.width='1400px'; viz.height='1000px';
  document.body.appendChild(viz);
}"""

INVOKE = r"""async ({command, args, cap}) => {
 const s=window.__magicTableau;
 function scalar(v) {
   if(v === undefined) return null;
   if(typeof v === 'number' && !Number.isFinite(v)) return {$tableauNumber:String(v)};
   if(v instanceof Date) return {$tableauDate:v.toISOString()};
   return v;
 }
 const cell=v=>({native:scalar(v.nativeValue), value:scalar(v.value), formatted:scalar(v.formattedValue),
                 alias:scalar(v.aliasValue), hasAlias:!!v.hasAlias});
 const column=c=>({name:c.fieldName,id:c.fieldId,type:c.dataType,index:c.index});
 const err=e=>{
   const message=String(e.message||''), code=String(e.errorCode||'api_error').replace(/[^a-z0-9_-]/gi,'_').slice(0,100);
   return {code:/429|rate.limit/i.test(message)?'rate_limited':code,
     permission:/PermissionDenied|permission|401|403|authentication/i.test(message),
     limit:!!e.limit||/row.limit|cell.limit|too.many|maximum.*rows|429|rate.limit|session.*expired/i.test(message)};
 };
 async function attempt(fn) {try{return {value:await fn()}}catch(e){return {error:err(e)}}}
 function worksheets(){const a=s.viz.workbook.activeSheet;return a.sheetType==='worksheet'?[a]:(a.worksheets||[])}
 async function filters(w, domains=false) {
   const list=await w.getFiltersAsync(), result=[];
   for(const f of list) {
     const item={field:f.fieldName,type:f.filterType,isAllSelected:f.isAllSelected??null,
       exclude:f.isExcludeMode??null,applied:(f.appliedValues||[]).map(cell),
       min:f.min?cell(f.min):null,max:f.max?cell(f.max):null,
       period:f.periodType??null,rangeType:f.rangeType??null,rangeN:f.rangeN??null};
     if(domains && typeof f.getDomainAsync==='function') {
       item.domain=await attempt(async()=> {
         const d=await f.getDomainAsync(); const values=d.values||[];
         return {kind:'sdk_default_domain',count:values.length,truncated:values.length>args.maxValues,
                 values:values.slice(0,args.maxValues).map(cell)};
       });
     } result.push(item);
   } return result;
 }
 async function parameters(detail=false) {
   return (await s.viz.workbook.getParametersAsync()).map(p=>{
     const d=p.allowableValues||{}, values=d.allowableValues||[];
     return {name:p.name,type:p.dataType,current:cell(p.currentValue),...(detail?{
       allowableType:d.type,allowable:values.slice(0,args.maxValues).map(cell),
       allowableCount:values.length,truncated:values.length>args.maxValues,
       min:d.minValue?cell(d.minValue):null,max:d.maxValue?cell(d.maxValue):null,
       step:d.stepSize??null,dateStepPeriod:d.dateStepPeriod??null}:{} )};
   });
 }
 function selectedWorksheet(q) {
   const ws=worksheets().filter(w=>!q.worksheet||w.name===q.worksheet);
   if(ws.length!==1) throw {errorCode:'worksheet_selection_required'};
   return s.worksheet=ws[0];
 }
 async function check(q, reset=[]) {
   const params=await s.viz.workbook.getParametersAsync();
   for(const [name,value] of Object.entries(q.parameters)) {
     const p=params.find(p=>p.name===name);
     if(!p) throw {errorCode:'parameter_not_found'};
     const v=['date','datetime'].includes(p.dataType)?new Date(value):['int','float'].includes(p.dataType)?Number(value):value;
     if(JSON.stringify(scalar(p.currentValue.nativeValue))!==JSON.stringify(scalar(v)))
       throw {errorCode:'parameter_value_not_applied'};
   }
   const list=await selectedWorksheet(q).getFiltersAsync();
   for(const f of q.filters) {
     const applied=list.find(a=>a.fieldName===f.field);
     if(!applied || applied.isExcludeMode || applied.isAllSelected ||
       JSON.stringify((applied.appliedValues||[]).map(v=>String(v.nativeValue)).sort())!==JSON.stringify([...f.values].sort()))
       throw {errorCode:'filter_values_not_applied'};
   }
   for(const name of reset.filter(name=>!q.filters.some(f=>f.field===name))) {
     const f=list.find(f=>f.fieldName===name);
     if(!f || !f.isAllSelected || f.isExcludeMode) throw {errorCode:'filter_reset_not_preserved'};
   }
 }
 async function select(q, reset=[]) {
   if(q.sheet && s.viz.workbook.activeSheet.name!==q.sheet) await s.viz.workbook.activateSheetAsync(q.sheet);
   for(const name of reset) await selectedWorksheet(q).applyFilterAsync(name,[],s.api.FilterUpdateType.All);
   const order=q.selection_order?.length?q.selection_order:[
     ...Object.keys(q.parameters).map(name=>({kind:'parameter',name})),
     ...q.filters.map(f=>({kind:'filter',name:f.field}))];
   for(const step of order) {
    if(step.kind==='parameter') {
     const name=step.name,value=q.parameters[name];
     const p=(await s.viz.workbook.getParametersAsync()).find(p=>p.name===name);
     if(!p) throw {errorCode:'parameter_not_found'};
     const v=['date','datetime'].includes(p.dataType)?new Date(value):
       ['int','float'].includes(p.dataType)?Number(value):value;
     const choice=(p.allowableValues?.allowableValues||[]).find(c=>
       JSON.stringify(scalar(c.nativeValue))===JSON.stringify(scalar(v)));
     const input=choice?.hasAlias && choice.aliasValue!=null?choice.aliasValue:v;
     await p.changeValueAsync(input);
     const applied=(await s.viz.workbook.getParametersAsync()).find(p=>p.name===name);
     if(JSON.stringify(scalar(applied.currentValue.nativeValue))!==JSON.stringify(scalar(v)))
       throw {errorCode:'parameter_value_not_applied'};
    } else {
     const f=q.filters.find(f=>f.field===step.name);
     const ws=selectedWorksheet(q);let input=f.values;
     if(input.includes('%null%')) {
       const filter=(await ws.getFiltersAsync()).find(v=>v.fieldName===f.field);
       if(filter && typeof filter.getDomainAsync==='function') {
         const choices=(await filter.getDomainAsync(s.api.FilterDomainType?.Relevant||'relevant')).values;
         const choice=choices.find(v=>v.nativeValue==='%null%');
         if(choice && typeof choice.formattedValue==='string' && choice.formattedValue.length)
           input=input.map(v=>v==='%null%'?choice.formattedValue:v);
       }
     }
     await ws.applyFilterAsync(f.field,input,s.api.FilterUpdateType.Replace);
    }
   }
   for(const name of reset.filter(name=>!q.filters.some(f=>f.field===name)))
     await selectedWorksheet(q).applyFilterAsync(name,[],s.api.FilterUpdateType.All);
   await check(q,reset);
   selectedWorksheet(q);
   s.query=q;
 }
 async function domain(axis) {
   let values,kind;
   if(axis.kind==='parameter') {
     const p=(await s.viz.workbook.getParametersAsync()).find(p=>p.name===axis.name);
     if(!p || p.allowableValues?.type!=='list') throw {errorCode:'finite_parameter_domain_required'};
     values=p.allowableValues.allowableValues;kind='parameter_list';
   } else {
     const f=(await s.worksheet.getFiltersAsync()).find(f=>f.fieldName===axis.name);
     if(!f || f.filterType!=='categorical' || typeof f.getDomainAsync!=='function')
       throw {errorCode:'categorical_domain_required'};
     values=(await f.getDomainAsync(s.api.FilterDomainType?.Relevant||'relevant')).values;kind='relevant';
   }
   return {kind,count:values.length,truncated:values.length>args.maxValues,
     values:values.slice(0,args.maxValues).map(cell)};
 }
 function normalizedState(value) {
   const copy=JSON.parse(JSON.stringify(value));
   copy.parameters.sort((a,b)=>a.name.localeCompare(b.name));
   copy.filters.sort((a,b)=>a.field.localeCompare(b.field));
   for(const f of copy.filters) f.applied.sort((a,b)=>JSON.stringify(a).localeCompare(JSON.stringify(b)));
   return JSON.stringify(copy);
 }
 async function contextPath() {
   const observations=[];
   for(let depth=0;depth<args.queries.length;depth++) {
     const q=args.queries[depth];await select(q,args.resetFilters);
     const before=await state();
     const d=depth<args.axes.length?await domain(args.axes[depth]):null;
     await check(q,args.resetFilters);
     const after=await state();
     if(normalizedState(before)!==normalizedState(after)) throw {errorCode:'selection_changed_during_domain_read'};
     observations.push({state:after,domain:d});
   }
   return observations;
 }
 async function state() {
   return {workbook:s.viz.workbook.name,sheet:s.viz.workbook.activeSheet.name,worksheet:s.worksheet.name,
     filters:await filters(s.worksheet),parameters:await parameters()};
 }
 async function openReader() {
   if(s.reader) {await s.reader.releaseAsync();s.reader=null;}
   let owner=s.worksheet, tableId=s.query.logical_table_id, datasourceId='';
   const options={ignoreSelection:true,ignoreAliases:false};
   if(s.query.mode==='datasource') {
     const ds=(await s.worksheet.getDataSourcesAsync()).filter(d=>!s.query.datasource_id||d.id===s.query.datasource_id);
     if(ds.length!==1) throw {errorCode:'datasource_selection_required'};
     owner=ds[0];datasourceId=owner.id;
   }
   if(s.query.mode!=='summary') {
     const tables=await (s.query.mode==='underlying'?owner.getUnderlyingTablesAsync():owner.getLogicalTablesAsync());
     const selected=tables.filter(t=>!tableId||t.id===tableId);
     if(selected.length!==1) throw {errorCode:'logical_table_selection_required'};
     tableId=selected[0].id;
     s.reader=await (s.query.mode==='underlying'
       ?owner.getUnderlyingTableDataReaderAsync(tableId,args.pageSize,{...options,includeAllColumns:true})
       :owner.getLogicalTableDataReaderAsync(tableId,args.pageSize,{...options,includeAllColumns:true}));
   } else s.reader=await owner.getSummaryDataReaderAsync(args.pageSize,options);
   return {total:s.reader.totalRowCount,pages:s.reader.pageCount,mode:s.query.mode,
     logical_table_id:tableId,datasource_id:datasourceId,state:await state()};
 }
 async function inspect() {
   const w=s.viz.workbook, initial=w.activeSheet.name;
   const published=w.publishedSheetsInfo.map(p=>({name:p.name,type:p.sheetType,index:p.index}));
   const sheets=[];
   try {
     for(const p of published.slice(0,args.maxSheets)) {
       const activated=await attempt(async()=>{if(w.activeSheet.name!==p.name) await w.activateSheetAsync(p.name);return true});
       const entry={...p,activation:activated,worksheets:[]};sheets.push(entry);
       if(activated.error) continue;
       for(const ws of worksheets().slice(0,args.maxSheets)) {
         const item={name:ws.name,type:ws.sheetType};entry.worksheets.push(item);
         item.columns=await attempt(async()=>(await ws.getSummaryColumnsInfoAsync()).map(column));
         item.filters=await attempt(()=>filters(ws,true));
         item.tables=await attempt(()=>ws.getUnderlyingTablesAsync());
         item.datasources=await attempt(async()=>{
           const result=[];for(const ds of (await ws.getDataSourcesAsync()).slice(0,args.maxSheets)) {
             result.push({id:ds.id,name:ds.name,isPrimary:ds.isPrimary,
               tables:await attempt(()=>ds.getLogicalTablesAsync())});
           }return result;
         });
       }
       entry.worksheetCount=worksheets().length;
     }
   } finally {if(w.activeSheet.name!==initial) await w.activateSheetAsync(initial);}
   return {workbook:w.name,active:initial,published,sheets,parameters:await attempt(()=>parameters(true))};
 }
 async function adaptiveProbe() {
   await select(args.query);
   const before=await state(), metadata=await openReader(), domains=[];
   try {
     const list=await s.worksheet.getFiltersAsync();
     if(list.length>args.maxFilters) throw {errorCode:'adaptive_filter_inventory_limit',limit:true};
     for(const name of args.candidateFilters||[]) if(!list.some(f=>f.fieldName===name))
       throw {errorCode:'adaptive_candidate_filter_not_found'};
     if(metadata.total>args.targetRows) for(const f of list) {
       if(args.candidateFilters?.length && !args.candidateFilters.includes(f.fieldName)) continue;
       let reason='';
       if(args.query.filters.some(q=>q.field===f.fieldName)) reason='fixed_or_already_selected';
       else if(f.filterType!=='categorical'||typeof f.getDomainAsync!=='function') reason='unsupported_filter';
       else if(!f.isAllSelected||f.isExcludeMode) reason='existing_subset_preserved';
       domains.push({field:f.fieldName,...(reason?{reason}:{domain:await attempt(()=>domain({kind:'filter',name:f.fieldName}))})});
     }
     await check(args.query);
     const after=await state();
     if(normalizedState(before)!==normalizedState(after)) throw {errorCode:'selection_changed_during_adaptive_probe'};
     return {metadata:{...metadata,state:after},domains};
   } finally {if(s.reader) {await s.reader.releaseAsync();s.reader=null;}}
 }
 try {
   let result;
   if(command==='select') {await select(args.query);result=await state();}
   else if(command==='open') result=await openReader();
   else if(command==='state') result=await state();
   else if(command==='release') {if(s.reader) await s.reader.releaseAsync();s.reader=null;result=true;}
   else if(command==='inspect') result=await inspect();
   else if(command==='context_path') result=await contextPath();
   else if(command==='adaptive_probe') result=await adaptiveProbe();
   else if(command==='page') {
     const d=await s.reader.getPageAsync(args.page);
     result={columns:d.columns.map(column),rows:d.data.map(row=>row.map(cell)),
       limited:d.isTotalRowCountLimited,total:d.totalRowCount,isSummary:d.isSummaryData};
   } else throw {errorCode:'unknown_bridge_command'};
   const json=JSON.stringify({result});
   if(new TextEncoder().encode(json).length>cap) return {error:{code:'bridge_response_byte_limit',limit:true}};
   return JSON.parse(json);
 } catch(e) {return {error:err(e)}}
}"""
