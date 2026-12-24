"""Check live parameter state around metadata reads; no cell values leave the page."""

CHECK_STATE = r"""
 async function checkState(){
  if(s.viz.automaticUpdatesArePaused===true)throw {errorCode:'tableau_updates_paused'};
  const expected=s.expectedParameters||{};
  if(Object.keys(expected).length){
   const current=await w.getParametersAsync();
   for(const [name,value] of Object.entries(expected)){
    const p=current.find(p=>p.name===name);
    if(!p||JSON.stringify(p.currentValue.nativeValue)!==JSON.stringify(value))
     throw {errorCode:'parameter_state_drift'};
   }
  }
 }
"""
