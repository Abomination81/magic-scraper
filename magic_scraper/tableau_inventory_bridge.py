"""Browser metadata reads split into durable workbook, sheet and worksheet units."""

INVENTORY = r"""async ({command,args,cap}) => {
 const s=window.__magicTableau, w=s.viz.workbook;
 const scalar=v=>v instanceof Date?{$tableauDate:v.toISOString()}:
   typeof v==='number'&&!Number.isFinite(v)?{$tableauNumber:String(v)}:v??null;
 const cell=v=>({native:scalar(v.nativeValue),value:scalar(v.value),formatted:scalar(v.formattedValue),
   alias:scalar(v.aliasValue),hasAlias:!!v.hasAlias});
 const err=e=>({code:String(e.errorCode||'metadata_error').replace(/[^a-z0-9_-]/gi,'_').slice(0,100),
   permission:/PermissionDenied|permission|401|403|authentication/i.test(String(e.message||''))});
 async function attempt(fn){try{return {value:await fn()}}catch(e){return {error:err(e)}}}
 const list=()=>w.activeSheet.sheetType==='worksheet'?[w.activeSheet]:(w.activeSheet.worksheets||[]);
 async function activate(){if(w.activeSheet.name!==args.sheet)await w.activateSheetAsync(args.sheet);
   if(w.activeSheet.name!==args.sheet)throw {errorCode:'sheet_activation_mismatch'};}
 try {
   let result;
   if(command==='inventory_workbook') {
     result={name:w.name,published:w.publishedSheetsInfo.map(p=>({name:p.name,type:p.sheetType,index:p.index}))};
   } else if(command==='inventory_sheet') {
     await activate();result={name:w.activeSheet.name,type:w.activeSheet.sheetType,
       worksheets:list().map(x=>({name:x.name,type:x.sheetType}))};
   } else if(command==='inventory_worksheet') {
     await activate();const ws=list().find(x=>x.name===args.worksheet);
     if(!ws)throw {errorCode:'worksheet_not_found'};
     result={sheet:args.sheet,name:ws.name,type:ws.sheetType};
     result.columns=await attempt(async()=>(await ws.getSummaryColumnsInfoAsync()).map(
       c=>({name:c.fieldName,id:c.fieldId,type:c.dataType,index:c.index})));
     result.parameters=await attempt(async()=>{
       return (await w.getParametersAsync()).map(p=>{const a=p.allowableValues||{},v=a.allowableValues||[];
         return {name:p.name,type:p.dataType,current:cell(p.currentValue),allowableType:a.type??null,
           allowableCount:v.length,truncated:v.length>args.maxValues,
           allowable:v.slice(0,args.maxValues).map(cell),min:a.minValue?cell(a.minValue):null,
           max:a.maxValue?cell(a.maxValue):null,step:a.stepSize??null,dateStepPeriod:a.dateStepPeriod??null};});});
     result.filters=await attempt(async()=>{
       const result=[];for(const f of await ws.getFiltersAsync()){
         const x={field:f.fieldName,type:f.filterType,isAllSelected:f.isAllSelected??null,
           exclude:f.isExcludeMode??null,applied:(f.appliedValues||[]).map(cell),
           min:f.min?cell(f.min):null,max:f.max?cell(f.max):null,period:f.periodType??null,
           rangeType:f.rangeType??null,rangeN:f.rangeN??null};
         if(args.domains && typeof f.getDomainAsync==='function')x.domain=await attempt(async()=>{
           const d=await f.getDomainAsync(),values=d.values||[];
           return {count:values.length,truncated:values.length>args.maxValues,values:values.slice(0,args.maxValues).map(cell)};});
         result.push(x);
       }return result;});
     if(args.modes.includes('underlying'))result.tables=await attempt(async()=>{
       const tables=await ws.getUnderlyingTablesAsync();return {count:tables.length,
         truncated:tables.length>args.maxTables,items:tables.slice(0,args.maxTables).map(t=>({id:t.id,caption:t.caption}))};});
     if(args.modes.includes('datasource'))result.datasources=await attempt(async()=>{
       const sources=await ws.getDataSourcesAsync(),items=[];
       for(const ds of sources.slice(0,args.maxSources))items.push({id:ds.id,name:ds.name,isPrimary:ds.isPrimary,
         tables:await attempt(async()=>{const tables=await ds.getLogicalTablesAsync();return {count:tables.length,
           truncated:tables.length>args.maxTables,items:tables.slice(0,args.maxTables).map(t=>({id:t.id,caption:t.caption}))};})});
       return {count:sources.length,truncated:sources.length>args.maxSources,items};});
   } else throw {errorCode:'unknown_inventory_command'};
   if(new TextEncoder().encode(JSON.stringify(result)).byteLength>cap)
      return {error:{code:'inventory_result_byte_limit',limit:true}};
   return {result};
 } catch(e){return {error:err(e)}}
}"""
