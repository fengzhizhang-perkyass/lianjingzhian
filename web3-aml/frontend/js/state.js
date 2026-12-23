// Only current-format Ethereum sessions can affect the default workspace route.
export const sessionKey='chain-investigation-ethereum-multicurrency';
export function localRead(key){
  try{return JSON.parse(localStorage.getItem(key));}catch{return null;}
}
export function localSave(key,value){
  try{localStorage.setItem(key,JSON.stringify(value));}catch{/* Storage may be disabled. */}
}
const saved=localRead(sessionKey);
const lastModule=['queue','risk','trace','report'].includes(saved?.last)?saved.last:null;
export const state={page:'landing',module:lastModule||'queue',lastModule,hasWorkspace:!!lastModule,datasetId:'ethereum'};
