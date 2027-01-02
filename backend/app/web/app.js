const app = document.querySelector("#app");
const pageSize = 100;
const scalarNames = {title:"Product name",sku:"SKU",category:"Category",description:"Description",price_amount:"Price",currency:"Currency"};
const state = {session:null, products:[], selected:new Set(), filter:"all", query:"", offset:0, more:false, editor:null, room:null, section:"catalog", busy:false, message:"", error:false};
let invite = new URLSearchParams(location.hash.slice(1)).get("invite");
let ownerToken = new URLSearchParams(location.hash.slice(1)).get("owner");
const publicToken = new URLSearchParams(location.hash.slice(1)).get("showroom");
if (location.hash && !publicToken) history.replaceState(null,"",location.pathname + location.search);
const el = (tag, cls, ...children) => {
  const node = document.createElement(tag);
  if(cls) node.className=cls;
  for(const child of children.flat(Infinity)) if(child!==null && child!==undefined) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  return node;
};
const btn = (label,fn,style="",disabled=false) => {
  const b=el("button","button "+style,label); b.type="button"; b.disabled=disabled; b.addEventListener("click",fn); return b;
};
const txt = (v) => v==null?"":String(v);
const optional = (v) => txt(v).trim()||null;
const clone = (v) => structuredClone(v);
const entries = (v) => Object.entries(v||{});
const stringValue = (v) => typeof v==="object"&&v!==null?JSON.stringify(v):txt(v);
const money = (p) => { if(p.price_amount==null||!p.currency)return ""; const display=txt(p.price_amount).replace(/(\.\d*?[1-9])0+$|\.0+$/,"$1"); return display+" "+p.currency; };
const statusOf = (p) => p.state==="ready"&&p.can_approve?"approved":p.can_approve?"ready":"review";
const statusLabel = {review:"Needs review",ready:"Ready",approved:"Approved"};
const status = (p) => el("span","status "+statusOf(p),statusLabel[statusOf(p)]);
const sourceUrl = (id) => "/api/photos/"+encodeURIComponent(id);
function imageFrame(url,alt="",caption="") {
  const frame=el("div","photo-frame");
  const empty=()=>el("div","empty-photo",el("span","empty-icon"),"No photo");
  if(url){
    const image=el("img"); image.src=url; image.alt=alt; image.loading="lazy";
    image.addEventListener("error",()=>frame.replaceChildren(el("div","empty-photo",el("span","empty-icon"),"Photo unavailable")));
    frame.append(image); if(caption) frame.append(el("span","photo-caption",caption));
  }else frame.append(empty());
  return frame;
}
function photo(id,alt="",caption=""){return imageFrame(id?sourceUrl(id):null,alt,caption);}
function field(label,value,onChange,{wide=false, multiline=false, type="text", max=250, placeholder="", disabled=false}={}){
  const wrap=el("div","field"+(wide?" full":""));
  const input=el(multiline?"textarea":"input","input"); input.value=txt(value);
  if(!multiline)input.type=type; input.maxLength=max; input.placeholder=placeholder; input.disabled=disabled;
  if(type==="text"&&label==="Price")input.inputMode="decimal";
  const l=el("label","",label,input); l.className="field";
  input.addEventListener("input",()=>onChange(input.value)); wrap.append(l); return wrap;
}
function check(label,checked,change,disabled=false){
  const input=el("input","check");input.type="checkbox";input.checked=checked;input.disabled=disabled;input.setAttribute("aria-label",label);
  input.addEventListener("change",()=>change(input.checked));return input;
}
function panel(title,body,action=null){return el("section","panel",el("div","section-head",el("h2","",title),action),body);}
function info(message="",error=false){state.message=message;state.error=error;const n=document.querySelector("#notice");if(n){n.textContent=message;n.className="notice"+(error?" error":"");}}
function notice(){const n=el("div","notice"+(state.error?" error":""),state.message);n.id="notice";n.setAttribute("role","status");n.setAttribute("aria-live","polite");return n;}
async function api(path,method="GET",data){
  const options={method,credentials:"same-origin",cache:"no-store"};
  if(data instanceof FormData)options.body=data;
  else if(data!==undefined){options.headers={"Content-Type":"application/json"};options.body=JSON.stringify(data);}
  const r=await fetch("/api"+path,options);let body;
  try{body=await r.json();}catch{throw new Error("The service could not complete the request.");}
  if(!r.ok){const error=new Error(typeof body.detail==="string"?body.detail:"The request could not be completed.");error.status=r.status;throw error;}
  return body;
}
async function action(fn){
  if(state.busy)return;
  state.busy=true;
  const controls=[...app.querySelectorAll("button,input,textarea,select")].filter(x=>!x.disabled);
  controls.forEach(x=>x.disabled=true);
  try{await fn();}catch(e){info(e.message,true);}
  finally{state.busy=false;controls.forEach(x=>{if(x.isConnected)x.disabled=false;});}
}
function header(){
  const logo=btn("Lavoisier",()=>goCatalog(),"wordmark");logo.className="wordmark";
  const nav=el("div","topnav");
  if(state.session){
    nav.append(btn("Catalog",goCatalog,state.section==="catalog"?"":"quiet"));
    if(state.session.showrooms_enabled)nav.append(btn("Showrooms",()=>{if(confirmLeave())action(()=>loadShowrooms());},state.section==="showrooms"?"":"quiet"));
    nav.append(btn("Sign out",()=>action(async()=>{
      if(!confirmLeave())return;
      await api("/access/logout","POST");state.session=null;state.editor=null;state.room=null;state.products=[];state.selected.clear();info();renderAccess();
    }),"quiet"));
  }
  return el("header","topbar",logo,nav);
}
function show(root){app.replaceChildren(header(),root);app.setAttribute("aria-busy","false");}
function renderAccess(){
  const container=el("div","access-wrap"), card=el("section","access-card");
  const token=invite||ownerToken;const type=invite?"invite":"owner";
  card.append(el("h1","",token?"Your invitation":"Welcome to Lavoisier"),notice());
  if(token){
    card.append(btn("Open workspace",()=>action(async()=>{
      await api("/access/"+type,"POST",{token});invite=null;ownerToken=null;await start();
    }),"primary"));
  }else{
    const form=el("form"), input=el("input","input");input.type="password";input.autocomplete="off";input.required=true;input.maxLength=108;input.placeholder="Access code";input.setAttribute("aria-label","Access code");
    const select=el("select","input"); for(const [v,l] of [["invite","Invitation"],["owner","Owner access"]]){const o=el("option","",l);o.value=v;select.append(o);}
    select.setAttribute("aria-label","Access type");
    const submit=el("button","button primary","Open workspace");submit.type="submit";
    form.append(select,input,submit);form.addEventListener("submit",e=>{e.preventDefault();action(async()=>{await api("/access/"+select.value,"POST",{token:input.value.trim()});input.value="";await start();});});card.append(form);
  }
  container.append(card);show(container);
}
async function start(){
  try{state.session=await api("/access/session");info();await loadCatalog();}
  catch(e){state.session=null;if(e.status!==401)info(e.message,true);else info();renderAccess();}
}
async function loadCatalog(offset=0){
  const products=await api("/products?limit="+pageSize+"&offset="+offset);
  state.section="catalog";state.room=null;state.editor=null;state.products=products;state.offset=offset;state.more=products.length===pageSize;state.selected.clear();renderCatalog();
}
function visibleProducts(){
  const q=state.query.trim().toLocaleLowerCase();
  return state.products.filter(p=>(state.filter==="all"||statusOf(p)===state.filter)&&(!q||[p.title,p.sku,p.category].some(x=>txt(x).toLocaleLowerCase().includes(q))));
}
function eligible(p){return statusOf(p)==="ready";}
function renderCatalog(){
  const shell=el("section","shell"),heading=el("div","heading",el("div","",el("h1","","Products"),el("p","muted",state.products.length+" products"+(state.offset?" on this page":""))));
  const actions=el("div","actions");
  if(state.session.ingestion_enabled)actions.append(btn("Import files",()=>renderImport(),"primary"));
  heading.append(actions);shell.append(heading,notice());
  const tabs=el("div","tabs"), filterButtons={};
  const toolbar=el("div","toolbar",tabs);
  const search=el("input","input search");search.type="search";search.placeholder="Search products";search.setAttribute("aria-label","Search products");search.value=state.query;toolbar.append(search);
  const selectable=el("div","select-line"),grid=el("div","catalog-grid");
  function refresh(){
    const shown=visibleProducts(), ready=shown.filter(eligible);
    const visibleSelected=ready.filter(p=>state.selected.has(p.id));
    const checked=ready.length>0&&visibleSelected.length===ready.length;
    const all=check("Select ready products",checked,on=>{
      for(const p of ready)on?state.selected.add(p.id):state.selected.delete(p.id);refresh();
    },!ready.length);all.indeterminate=visibleSelected.length!==0&&!checked;
    selectable.replaceChildren(el("label","check-label",all,"Select ready products"),
      btn(state.selected.size?"Approve selected ("+state.selected.size+")":"Approve ready ("+ready.length+")",()=>action(async()=>{
        const products=state.selected.size?state.products.filter(p=>state.selected.has(p.id)&&eligible(p)):ready;
        await approve(products);
      }),"primary",!(state.selected.size||ready.length)));
    for(const [key,b] of entries(filterButtons)){b.classList.toggle("active",key===state.filter);b.setAttribute("aria-pressed",String(key===state.filter));}
    grid.replaceChildren();
    if(!shown.length){grid.className="";grid.append(el("div","empty-state",el("h2","",state.products.length?"No matching products":"No products yet"),el("p","",state.products.length?"Try another search or filter.":state.session.ingestion_enabled?"Import a catalog or product photos to get started.":"Products will appear here after a catalog is processed.")));return;}
    grid.className="catalog-grid";
    for(const p of shown){
      const suggestion=Object.values(p.pending||{}).find(x=>x.kind==="photo"&&x.source_id);
      const cover=p.cover_source_id||suggestion?.source_id;
      const card=el("article","product-card");
      const open=el("button","card-open",photo(cover,p.title,!p.cover_source_id&&suggestion?"Suggested photo":""),el("div","card-info",el("h2","",p.title),p.sku?el("small","",p.sku):null,el("div","card-meta",el("span","price",money(p)),status(p))));
      open.type="button";open.addEventListener("click",()=>action(()=>openProduct(p.id)));
      card.append(open);if(eligible(p))card.append(check("Select "+p.title,state.selected.has(p.id),on=>{on?state.selected.add(p.id):state.selected.delete(p.id);refresh();}));
      grid.append(card);
    }
  }
  for(const [key,label] of [["all","All"],["review","Needs review"],["ready","Ready"],["approved","Approved"]]){
    const count=key==="all"?state.products.length:state.products.filter(p=>statusOf(p)===key).length;
    const b=el("button","tab",label+" "+count);b.type="button";b.addEventListener("click",()=>{state.filter=key;state.selected.clear();refresh();});filterButtons[key]=b;tabs.append(b);
  }
  search.addEventListener("input",()=>{state.query=search.value;state.selected.clear();refresh();});
  shell.append(toolbar,selectable,grid);
  if(state.more||state.offset)shell.append(el("div","pager",btn("Previous",()=>action(()=>loadCatalog(Math.max(0,state.offset-pageSize))),"",!state.offset),btn("Next",()=>action(()=>loadCatalog(state.offset+pageSize)),"",!state.more)));
  show(shell);refresh();
}
async function approve(products){
  if(!products.length)return;
  const result=await api("/products/approve","POST",{selections:Object.fromEntries(products.map(p=>[p.id,p.revision]))});
  const approved=Object.values(result).filter(v=>v==="approved"||v==="already_approved").length;
  const count=products.length-approved;
  info(approved+" product"+(approved===1?"":"s")+" approved."+(count?" "+count+" could not be approved. Review the updated products.":""),!!count);
  await loadCatalog(state.offset);
}
function renderImport(){
  const shell=el("section","shell",el("div","breadcrumb",btn("← Products",()=>renderCatalog(),"quiet")),el("div","heading",el("h1","","Import files")),notice());
  const input=el("input","input");input.type="file";input.multiple=true;input.accept=".pdf,.jpg,.jpeg,.png,.webp,.txt,.csv,.tsv,.xlsx";input.setAttribute("aria-label","Catalog files");
  const form=el("form","panel-stack",input,el("small","","Up to 10 files, 10 MiB each and 50 MiB total."));
  const submit=el("button","button primary","Process files");submit.type="submit";form.append(submit);
  form.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
    if(!input.files.length||input.files.length>10||[...input.files].some(f=>!f.size||f.size>10*1024*1024)||[...input.files].reduce((n,f)=>n+f.size,0)>50*1024*1024)throw new Error("Choose up to 10 files, 10 MiB each and 50 MiB total.");
    const data=new FormData();for(const f of input.files)data.append("files",f);
    const result=await api("/ingestion","POST",data);renderImportStatus(result.run_id,result.enqueue_confirmed);
  });});shell.append(panel("Catalogs and product photos",form));show(shell);
}
function renderImportStatus(run,confirmed){
  const shell=el("section","shell",el("div","heading",el("h1","","Processing catalog")),notice());
  const body=el("div","panel-stack",el("p","",confirmed?"Your files have been submitted.":"Files received. Processing has not yet been confirmed."));
  const update=btn("Check status",()=>action(async()=>{
    const r=await api("/ingestion/"+encodeURIComponent(run));body.replaceChildren(el("p","",txt(r.status).replaceAll("_"," ")),el("p","muted",r.created_product_count==null?"":r.created_product_count+" products created"));
  }));
  shell.append(panel("Import status",body),el("div","pager",update,btn("View products",()=>action(()=>loadCatalog()),"primary")));show(shell);
}
function makeEditor(product){
  return {product,fields:Object.fromEntries(Object.keys(scalarNames).map(k=>[k,txt(product[k])])),attrs:entries(product.attributes).map(([name,value])=>({name,value})),photos:(product.media||[]).map(m=>m.source_id).filter(Boolean),variants:clone(product.variants||[]).map(v=>({...v,attrs:entries(v.attributes).map(([name,value])=>({name,value}))})),decisions:{},dismissPhotos:new Set(),variantDecisions:{},dirty:new Set(),gallery:null,photoOffset:0,activePhoto:null,evidenceOpen:false};
}
async function openProduct(id){const p=await api("/products/"+encodeURIComponent(id));state.editor=makeEditor(p);info();renderEditor();}
function confirmLeave(){return !(state.editor?.dirty.size||state.room?.dirty)||window.confirm("Discard unsaved changes?");}
function goCatalog(){if(state.busy||!state.session||!confirmLeave())return;action(async()=>{info();await loadCatalog();});}
function leaveEditor(){if(state.busy||!state.session)return;if(!confirmLeave())return;action(async()=>{info();await loadCatalog(state.offset);});}
window.addEventListener("beforeunload",e=>{if(state.editor?.dirty.size||state.room?.dirty){e.preventDefault();e.returnValue="";}});
function mark(section){const e=state.editor;e.dirty.add(section);const b=document.querySelector("#save");if(b)b.disabled=false;const a=document.querySelector("#approve-one");if(a)a.disabled=true;const s=document.querySelector("#save-state");if(s)s.textContent="Unsaved changes";}
function attrObject(rows){
  const result=Object.create(null), seen=new Set();
  for(const a of rows){const n=optional(a.name),v=optional(a.value);if(!n&&!v)continue;if(!n||!v)throw new Error("Enter both an attribute name and value, or remove the row.");if(seen.has(n.toLocaleLowerCase()))throw new Error("Attribute names must be unique.");seen.add(n.toLocaleLowerCase());result[n]=v;}
  return result;
}
function normalizedFields(fields){
  const out=Object.fromEntries(entries(fields).map(([k,v])=>[k,optional(v)]));
  if("currency" in out && out.currency)out.currency=out.currency.toUpperCase();
  if(!out.title)throw new Error("A product name is required.");
  if(Boolean(out.price_amount)!==Boolean(out.currency))throw new Error("Enter both price and currency, or leave both empty.");
  if(out.price_amount&&!/^\d{1,15}(?:\.\d{1,4})?$/.test(out.price_amount))throw new Error("Enter a non-negative price with up to four decimal places.");
  if(out.currency&&!/^[A-Z]{3}$/.test(out.currency))throw new Error("Enter a three-letter currency code.");
  return out;
}
function attrEditor(rows,section){
  const list=el("div","attr-list");
  function draw(){
    list.replaceChildren();
    rows.forEach((a,i)=>{
      const n=el("input","input");n.value=a.name;n.placeholder="Name";n.maxLength=100;n.setAttribute("aria-label","Attribute "+(i+1)+" name");
      const v=el("input","input");v.value=a.value;v.placeholder="Value";v.maxLength=400;v.setAttribute("aria-label","Attribute "+(i+1)+" value");
      n.addEventListener("input",()=>{a.name=n.value;mark(section);});v.addEventListener("input",()=>{a.value=v.value;mark(section);});
      list.append(el("div","attr-row",n,v,btn("Remove",()=>{rows.splice(i,1);mark(section);draw();},"quiet danger")));
    });
    list.append(btn("+ Add attribute",()=>{rows.push({name:"",value:""});mark(section);draw();},"",rows.length>=20));
  }draw();return list;
}
function fieldTaskName(task){return task.name||scalarNames[task.path]||task.path?.split(".").at(-1)||"Information";}
function stageField(key,task,value,actionName){
  const e=state.editor;
  if(task.path==="price_amount"||task.path==="currency"){
    e.fields[task.path]=actionName==="dismiss"?"":value;
    if(actionName==="dismiss"){
      e.fields.price_amount="";e.fields.currency="";
      for(const [k,t] of entries(e.product.pending))if(t.kind==="field"&&["price_amount","currency"].includes(t.path))e.decisions[k]="dismiss";
    }
  }else if(task.path.startsWith("attributes.")){
    // Preserve an existing value with exactly the same attribute name unless explicitly replaced.
    e.attrs=e.attrs.filter(a=>a.name!==task.name);
    if(actionName==="confirm")e.attrs.push({name:task.name,value});
  }else e.fields[task.path]=actionName==="dismiss"?"":value;
  e.decisions[key]=actionName;mark("fields");renderEditor();
}
function reviewTasks(e){
  const tasks=entries(e.product.pending).filter(([,t])=>t.kind!=="photo"&&!t.path?.startsWith("variants."));
  if(!tasks.length)return null;
  const body=el("div");
  for(const [key,t] of tasks){
    const decision=e.decisions[key];
    if(decision){body.append(el("div","task resolved",el("h3","",t.kind==="field"?fieldTaskName(t):"Source reviewed"),el("p","muted",decision==="dismiss"?"Will be omitted":"Will be confirmed")));continue;}
    if(t.kind==="field"){
      const input=el("input","input");input.value=stringValue(t.value);input.setAttribute("aria-label","Suggested "+fieldTaskName(t));input.maxLength=t.path==="description"?2000:400;
      body.append(el("div","task",el("h3","",fieldTaskName(t)),t.path==="description"?el("div","task-value",stringValue(t.value)):input,
        el("div","row",btn("Use value",()=>stageField(key,t,t.path==="description"?stringValue(t.value):input.value,"confirm"),"primary"),t.path!=="title"?btn("Omit",()=>stageField(key,t,"","dismiss"),"quiet"):null)));
    }else body.append(el("div","task",el("h3","",t.kind==="legacy"?"Review imported information":"Review source sections"),btn("Confirm reviewed",()=>{e.decisions[key]="confirm";mark("fields");renderEditor();})));
  }
  return panel("Needs review",body);
}
function evidencePanel(e){
  const body=el("div","evidence-list");
  if(!e.evidenceOpen)return panel("Sources",el("p","muted",(e.product.evidence||[]).length+" linked references"),btn("View sources",()=>{e.evidenceOpen=true;renderEditor();},"quiet"));
  for(const ref of e.product.evidence||[])body.append(el("div","evidence",el("h3","",ref.locator?.attribute_name||scalarNames[ref.field_path]||ref.field_path.replaceAll("."," · ")),el("small","",ref.original_name+(ref.page?" · Page "+ref.page:"")),el("blockquote","",ref.excerpt||"")));
  if(!body.children.length)body.append(el("p","muted","No linked references."));
  return panel("Sources",body,btn("Hide",()=>{e.evidenceOpen=false;renderEditor();},"quiet"));
}
function addPhoto(e,id){
  if(e.photos.includes(id))return;if(e.photos.length>=10){info("Choose up to 10 photos.",true);return;}
  e.photos.push(id);for(const [k,t] of entries(e.product.pending))if(t.kind==="photo"&&t.source_id===id)e.dismissPhotos.delete(k);e.activePhoto=id;mark("photos");renderEditor();
}
function mediaPanel(e){
  const suggestions=entries(e.product.pending).filter(([,t])=>t.kind==="photo");
  const suggested=suggestions.find(([k,t])=>!e.dismissPhotos.has(k)&&t.source_id);
  const active=e.activePhoto&&e.photos.includes(e.activePhoto)?e.activePhoto:e.photos[0]||suggested?.[1].source_id;
  const hero=photo(active,e.product.title,!e.photos.includes(active)&&active?"Suggested photo":"");hero.classList.add("hero-photo");
  const body=el("div","panel-stack",hero);
  if(e.photos.length){
    const thumbs=el("div","thumbs");
    for(const id of e.photos){
      const b=el("button","thumb"+(id===active?" active":""),photo(id,e.product.title));b.type="button";b.setAttribute("aria-label",id===e.photos[0]?"Cover photo":"Select photo");b.addEventListener("click",()=>{e.activePhoto=id;renderEditor();});thumbs.append(b);
    }
    body.append(thumbs,el("div","row",active!==e.photos[0]?btn("Make cover",()=>{e.photos=[active,...e.photos.filter(x=>x!==active)];mark("photos");renderEditor();}):el("small","","Cover photo"),btn("Remove photo",()=>{e.photos=e.photos.filter(x=>x!==active);e.activePhoto=null;mark("photos");renderEditor();},"quiet danger")));
  }
  for(const [key,t] of suggestions){
    if(e.photos.includes(t.source_id)||e.dismissPhotos.has(key))continue;
    body.append(el("div","task",el("h3","","Suggested photo"),t.source_id&&t.source_id!==active?photo(t.source_id,e.product.title):null,t.observation?el("p","muted",t.observation):null,
      el("div","row",t.source_id?btn("Use photo",()=>addPhoto(e,t.source_id),"primary"):null,btn("Dismiss",()=>{e.dismissPhotos.add(key);mark("photos");renderEditor();},"quiet"))));
  }
  if(e.gallery!==null){
    const gallery=el("div","gallery");
    for(const item of e.gallery){
      const id=item.source_id, selected=e.photos.includes(id);const b=el("button","gallery-item"+(selected?" selected":""),photo(id,item.original_name),el("span","gallery-caption",(selected?"✓ ":"")+item.original_name));b.type="button";b.setAttribute("aria-pressed",String(selected));b.addEventListener("click",()=>selected?(e.photos=e.photos.filter(x=>x!==id),mark("photos"),renderEditor()):addPhoto(e,id));gallery.append(b);
    }
    body.append(gallery,el("div","row",btn("Previous",()=>action(()=>loadPhotos(e,Math.max(0,e.photoOffset-pageSize))),"",e.photoOffset===0),btn("Next",()=>action(()=>loadPhotos(e,e.photoOffset+pageSize)),"",e.gallery.length<pageSize),btn("Close gallery",()=>{e.gallery=null;renderEditor();},"quiet")));
    if(!e.gallery.length)body.append(el("p","muted","No photos on this page."));
  }
  return panel("Photos",body,e.gallery===null?btn("Choose photos",()=>action(()=>loadPhotos(e,0)),"quiet"):null);
}
async function loadPhotos(e,offset){e.gallery=await api("/photos?limit="+pageSize+"&offset="+offset);e.photoOffset=offset;renderEditor();}
function groupsOf(e){
  const groups=new Map();
  for(const [,task] of entries(e.product.pending)){const m=task.path?.match(/^variants\.(\d+)\.(.+)$/);if(m){const i=Number(m[1]);if(!groups.has(i))groups.set(i,[]);groups.get(i).push({...task,subpath:m[2]});}}
  return groups;
}
function variantPanel(e){
  const body=el("div"),groups=groupsOf(e);
  for(const [i,v] of e.variants.entries()){
    const f=el("div","field-grid");
    for(const [key,label,max] of [["title","Variant name",160],["sku","SKU",100],["price_amount","Price",20],["currency","Currency",3]])f.append(field(label,v[key],value=>{v[key]=value;mark("variants");},{max,placeholder:key==="currency"?"USD":""}));
    const group=groups.get(v.proposal_index);
    const block=el("div","variant",el("div","section-head",el("h3","",v.title||"New variant"),btn("Remove",()=>{e.variants.splice(i,1);if(group)e.variantDecisions[v.proposal_index]="dismiss";mark("variants");renderEditor();},"quiet danger")),f,el("h3","","Attributes"),attrEditor(v.attrs,"variants"));
    if(group){
      block.append(el("div","task",el("h3","","Suggested details"),group.map(t=>el("p","muted",(t.name||t.subpath)+": "+stringValue(t.value))),btn(e.variantDecisions[v.proposal_index]==="confirm"?"Will confirm":"Confirm variant",()=>{e.variantDecisions[v.proposal_index]="confirm";mark("variants");renderEditor();},"",e.variantDecisions[v.proposal_index]==="confirm")));
    }
    body.append(block);
  }
  for(const [index,group] of groups){
    if(e.variants.some(v=>v.proposal_index===index)||e.variantDecisions[index]==="dismiss")continue;
    body.append(el("div","task",el("h3","","Suggested variant"),group.map(t=>el("p","muted",(t.name||t.subpath)+": "+stringValue(t.value))),el("div","row",
      btn("Add variant",()=>{const v={id:null,title:"",sku:"",price_amount:"",currency:"",attrs:[],proposal_index:index};for(const t of group){if(t.subpath in v&&t.subpath!=="id")v[t.subpath]=stringValue(t.value);else if(t.name)v.attrs.push({name:t.name,value:stringValue(t.value)});}e.variants.push(v);e.variantDecisions[index]="confirm";mark("variants");renderEditor();},"primary",e.variants.length>=12),
      btn("Omit variant",()=>{e.variantDecisions[index]="dismiss";mark("variants");renderEditor();},"quiet"))));
  }
  if(!e.variants.length&&!groups.size)body.append(el("p","muted","No variants"));
  body.append(el("div","row",btn("+ Add variant",()=>{e.variants.push({id:null,title:"",sku:"",price_amount:"",currency:"",attrs:[],proposal_index:null});mark("variants");renderEditor();},"",e.variants.length>=12)));
  return panel("Variants",body);
}
async function saveEditor(){
  const e=state.editor,path="/products/"+encodeURIComponent(e.product.id);
  // Validate every dirty section before the first mutation. Each successful response
  // supplies the next revision, and partial failures keep the remaining edits.
  let scalarBody,photoBody,variantBody;
  if(e.dirty.has("fields"))scalarBody={fields:normalizedFields(e.fields),attributes:attrObject(e.attrs),decisions:e.decisions};
  if(e.dirty.has("photos"))photoBody={source_ids:e.photos,dismiss:[...e.dismissPhotos]};
  if(e.dirty.has("variants"))variantBody={variants:e.variants.map(v=>({id:v.id||null,...normalizedFields({title:v.title,sku:v.sku,price_amount:v.price_amount,currency:v.currency}),attributes:attrObject(v.attrs),proposal_index:v.proposal_index??null})),review_proposals:e.variantDecisions};
  try{
    for(const [section,body,method,suffix] of [["fields",scalarBody,"PATCH",""],["photos",photoBody,"PUT","/photos"],["variants",variantBody,"PUT","/variants"]]){
      if(!body)continue;
      const result=await api(path+suffix,method,{...body,revision:e.product.revision});
      e.product={...e.product,...result};e.dirty.delete(section);
      // Never show old evidence as current after any successful edit. Fetch fresh
      // links after all operations, or on the next product reload.
      e.product.evidence=[];
      if(section==="fields")e.decisions={};
      if(section==="photos")e.dismissPhotos.clear();
      if(section==="variants"){e.variantDecisions={};e.variants=makeEditor(e.product).variants;}
    }
    const fresh=await api(path);
    const next=makeEditor(fresh);next.evidenceOpen=e.evidenceOpen;state.editor=next;
    info("Changes saved.");renderEditor();
  }catch(error){info(error.message,true);renderEditor();throw error;}
}
function renderEditor(){
  const e=state.editor,p=e.product;const shell=el("section","shell");
  const heading=el("div","heading editor-header",el("div","",el("h1","",p.title),el("div","row",p.sku?el("small","",p.sku):null,status(p))));
  const one=btn("Approve product",()=>action(async()=>{await approve([e.product]);}),"primary",!!e.dirty.size||!eligible(p));one.id="approve-one";heading.append(one);
  shell.append(el("div","breadcrumb",btn("← Products",leaveEditor,"quiet")),heading,notice());
  const general=el("div","field-grid");
  for(const [key,label,max,wide,multiline] of [["title","Product name",250,true],["sku","SKU",100],["category","Category",120],["price_amount","Price",20],["currency","Currency",3],["description","Description",2000,true,true]])general.append(field(label,e.fields[key],v=>{e.fields[key]=v;mark("fields");},{max,wide,multiline,placeholder:key==="currency"?"USD":""}));
  shell.append(el("div","editor-grid",el("div","editor-media",mediaPanel(e),evidencePanel(e)),el("div","panel-stack",reviewTasks(e),panel("Product details",general),panel("Attributes",attrEditor(e.attrs,"fields")),variantPanel(e))));
  const save=btn("Save changes",()=>action(saveEditor),"primary",!e.dirty.size);save.id="save";
  const saved=el("span","muted",e.dirty.size?"Unsaved changes":"All changes saved");saved.id="save-state";
  const bar=el("div","savebar",saved,el("div","actions",btn("Back to products",leaveEditor),save));show(el("div","",shell,bar));
}
// The builder uses the same catalog UI and private browser session.
// No public link or AI request is enabled here.
async function loadShowrooms(){
  const rooms=await api("/showrooms");state.section="showrooms";state.room=null;state.editor=null;info();
  const shell=el("section","shell"),name=el("input","input");name.placeholder="Showroom name";name.maxLength=200;name.setAttribute("aria-label","Showroom name");
  const create=btn("Create showroom",()=>action(async()=>{if(!name.value.trim())throw new Error("Enter a showroom name.");const room=await api("/showrooms","POST",{title:name.value.trim()});await openShowroom(room.id);}),"primary",false);
  shell.append(el("div","heading",el("h1","","Showrooms")),notice(),el("div","toolbar",name,create));
  const grid=el("div","catalog-grid");
  for(const room of rooms){
    const card=el("article","product-card",el("div","card-info",el("h2","",room.title),el("p","muted",room.product_count+" products"),el("div","card-meta",el("span","status "+(room.release_id?"approved":""),room.release_id?"Release saved":"Draft"),btn("Edit",()=>action(()=>openShowroom(room.id)),"primary"))));
    grid.append(card);
  }
  shell.append(rooms.length?grid:el("div","empty-state",el("h2","","Create your first showroom")));show(shell);
}
async function openShowroom(id){
  const room=await api("/showrooms/"+encodeURIComponent(id));const products=await api("/products?limit=100&offset=0");
  state.section="showrooms";state.editor=null;
  state.room={...room,selected:[...room.products],available:products,offset:0,more:products.length===100,query:"",dirty:false};
  info();renderShowroom();
}
function showroomDirty(){state.room.dirty=true;const save=document.querySelector("#room-save");if(save)save.disabled=false;const preview=document.querySelector("#room-preview");if(preview)preview.disabled=true;const status=document.querySelector("#room-save-state");if(status)status.textContent="Unsaved changes";}
function renderShowroom(){
  const room=state.room,shell=el("section","shell");
  const back=()=>{if(confirmLeave())action(loadShowrooms);};
  const preview=btn("Preview showroom",()=>action(async()=>{const view=await api("/showrooms/"+room.id+"/preview");renderVisitor(view,false);}),"primary",room.dirty||!room.selected.length||room.selected.some(p=>!p.approved));preview.id="room-preview";
  const heading=el("div","heading",el("div","",el("h1","",room.title),el("p","muted",room.selected.length+" selected products")),el("div","actions",room.release_id?btn("View saved release",()=>action(async()=>{if(!confirmLeave())return;renderVisitor(await api("/showrooms/"+room.id+"/release"),true);})):null,preview));
  shell.append(el("div","breadcrumb",btn("← Showrooms",back,"quiet")),heading,notice());
  const details=el("div","field-grid",field("Showroom name",room.title,v=>{room.title=v;showroomDirty();},{max:200,wide:true}),field("Introduction",room.description,v=>{room.description=v;showroomDirty();},{max:2000,wide:true,multiline:true}));
  const chosen=el("div","panel-stack"),available=el("div","panel-stack");
  function drawChosen(){
    chosen.replaceChildren();
    if(!room.selected.length)chosen.append(el("p","muted","Choose approved products from your catalog."));
    room.selected.forEach((p,index)=>{
      const move=(to)=>{[room.selected[index],room.selected[to]]=[room.selected[to],room.selected[index]];showroomDirty();drawChosen();};
      chosen.append(el("div","task",el("div","row",el("h3","",p.title),!p.approved?el("span","status review","Needs approval"):null),p.sku?el("small","",p.sku):null,
        el("div","row",btn("Move up",()=>move(index-1),"",index===0),btn("Move down",()=>move(index+1),"",index===room.selected.length-1),btn("Remove",()=>{room.selected.splice(index,1);showroomDirty();drawChosen();drawAvailable();},"quiet danger"))));
    });
  }
  function drawAvailable(){
    available.replaceChildren();
    const selection=new Set(room.selected.map(p=>p.id));const query=room.query.toLocaleLowerCase();
    const choices=room.available.filter(p=>statusOf(p)==="approved"&&!selection.has(p.id)&&[p.title,p.sku,p.category].some(v=>txt(v).toLocaleLowerCase().includes(query)));
    if(!choices.length)available.append(el("p","muted","No more approved products on this page."));
    for(const p of choices)available.append(el("div","task",el("div","row",el("h3","",p.title),btn("Add",()=>{if(room.selected.length>=100){info("Choose up to 100 products.",true);return;}room.selected.push({id:p.id,title:p.title,sku:p.sku,approved:true});showroomDirty();drawChosen();drawAvailable();},"",room.selected.length>=100)),p.sku?el("small","",p.sku):null));
  }
  const search=el("input","input");search.type="search";search.value=room.query;search.placeholder="Search approved products";search.setAttribute("aria-label","Search approved products on this page");search.addEventListener("input",()=>{room.query=search.value;drawAvailable();});
  const page=async offset=>{const list=await api("/products?limit=100&offset="+offset);room.available=list;room.offset=offset;room.more=list.length===100;renderShowroom();};
  const chooser=el("div","panel-stack",search,available,el("div","row",btn("Previous",()=>action(()=>page(Math.max(0,room.offset-100))),"",room.offset===0),btn("Next",()=>action(()=>page(room.offset+100)),"",!room.more)));
  drawChosen();drawAvailable();
  const save=btn("Save showroom",()=>action(async()=>{
    if(!room.title.trim())throw new Error("Enter a showroom name.");
    const updated=await api("/showrooms/"+room.id,"PUT",{revision:room.revision,title:room.title.trim(),description:optional(room.description),product_ids:room.selected.map(p=>p.id)});
    Object.assign(room,updated,{selected:[...updated.products],dirty:false});info("Showroom saved.");renderShowroom();
  }),"primary",!room.dirty);save.id="room-save";
  const saved=el("span","muted",room.dirty?"Unsaved changes":"All changes saved");saved.id="room-save-state";
  shell.append(panel("Showroom details",details),el("div","editor-grid",panel("Selected products",chosen),panel("Approved catalog",chooser)));
  show(el("div","",shell,el("div","savebar",saved,el("div","actions",save))));
}
function visitorProducts(products, query="", category="", sort="collection"){
  const q=query.trim().toLocaleLowerCase();
  const selected=products.filter(p=>(!category||p.category===category)&&
    [p.title,p.sku,p.category,p.description,...Object.values(p.attributes||{}),
      ...(p.variants||[]).flatMap(v=>[v.title,v.sku,...Object.values(v.attributes||{})])]
      .some(v=>txt(v).toLocaleLowerCase().includes(q)));
  if(sort==="title")selected.sort((a,b)=>txt(a.title).localeCompare(txt(b.title)));
  // Do not imply equivalent prices for different currencies.
  if(sort==="price" && new Set(selected.filter(p=>money(p)).map(p=>p.currency)).size<=1)
    selected.sort((a,b)=>(money(a)?Number(a.price_amount):Infinity)-(money(b)?Number(b.price_amount):Infinity));
  return selected;
}
function comparisonRows(products){
  return [
    ["Price",...products.map(p=>money(p)||"—")],
    ["Category",...products.map(p=>p.category||"—")],
    ["SKU",...products.map(p=>p.sku||"—")],
    ...[...new Set(products.flatMap(p=>Object.keys(p.attributes||{})))].map(name=>
      [name,...products.map(p=>stringValue(p.attributes?.[name])||"—")])
  ];
}
function publicShell(root){
  app.replaceChildren(el("header","topbar",el("span","wordmark","Lavoisier")),root);
  app.setAttribute("aria-busy","false");
}
async function openPublicShowroom(){
  try{
    if(!/^[0-9a-f]{48}$/.test(publicToken))throw new Error("Showroom not available.");
    const view=await api("/public/showrooms/"+publicToken);
    renderVisitor(view,true,publicToken);
  }catch(e){publicShell(el("section","shell",el("div","empty-state",el("h1","","Showroom not available"),e.status===503?"Please try again later.":null)));}
}
function choiceSelect(label,choices,onChange){
  const select=el("select","input");select.setAttribute("aria-label",label);
  for(const [value,name] of choices){const o=el("option","",name);o.value=value;select.append(o);}
  select.addEventListener("change",()=>onChange(select.value));return select;
}
async function sharingPanel(room,view,target){
  const path="/showrooms/"+room.id+"/sharing";
  const load=async()=>{
    const shared=await api(path);
    const days=choiceSelect("Link duration",[["7","7 days"],["1","1 day"],["30","30 days"]],()=>{});
    const controls=el("div","panel-stack",el("p","muted","Anyone with the link can view the shared release until it expires."));
    if(shared.active){
      const link=el("input","input");link.readOnly=true;link.value=location.origin+"/#showroom="+shared.slug;link.setAttribute("aria-label","Showroom link");
      controls.append(el("p","muted","Expires "+new Date(shared.expires_at).toLocaleDateString()),link,
        el("div","actions",btn("Copy link",()=>action(async()=>{await navigator.clipboard.writeText(link.value);info("Link copied.");})),
        btn("Revoke link",()=>action(async()=>{await api(path,"DELETE");info("Link revoked.");await load();}),"danger")),
        shared.release_id!==view.release_id?el("p","muted","The existing link opens an earlier saved release."):null);
    }
    controls.append(el("div","row",days,btn(shared.active?"Replace link":"Create link",()=>action(async()=>{
      if(shared.active&&!window.confirm("Replace the existing link? It will stop working."))return;
      await api(path,"POST",{release_id:view.release_id,days:Number(days.value)});info("Link created.");await load();
    }),"primary")));
    target.replaceChildren(panel("Share showroom",controls));
  };
  await load();
}
async function inquiriesPanel(room,target){
  const list=await api("/showrooms/"+room.id+"/inquiries");
  target.replaceChildren(panel("Customer requests",el("div","panel-stack",list.length?list.map(q=>
    el("article","task",el("div","row",el("h3","",q.name),el("span","muted",new Date(q.created_at).toLocaleDateString())),
      el("p","",q.email),q.company?el("p","muted",q.company):null,q.message?el("p","",q.message):null,
      ...q.items.map(i=>el("div","row",el("span","",i.title),el("strong","","× "+i.quantity))))):el("p","muted","No requests yet."))));
}
function assistantAction(result,releaseId,products,existingRequest){
  if(!result||result.release_id!==releaseId||!Array.isArray(result.product_ids)||
    result.product_ids.length>10||new Set(result.product_ids).size!==result.product_ids.length)
    throw new Error("The showroom changed. Reload before asking again.");
  const known=new Map(products.map(p=>[p.id,p]));
  if(result.product_ids.some(id=>!known.has(id)))throw new Error("An assistant product is unavailable.");
  const ids=result.product_ids,action=result.action;
  if(!["none","show_products","show_product","compare_products","prepare_request"].includes(action)||
      (action==="show_product"&&ids.length!==1)||(action==="compare_products"&&(ids.length<2||ids.length>4))||
      (["show_products","prepare_request"].includes(action)&&!ids.length))
    throw new Error("The assistant returned an unavailable action.");
  const request=new Map(existingRequest);
  if(action==="prepare_request"){
    if(!Array.isArray(result.request_items)||result.request_items.length!==ids.length||
      new Set(result.request_items.map(i=>i.item_id)).size!==ids.length||
      result.request_items.some(i=>!ids.includes(i.item_id)||!Number.isInteger(i.quantity)||i.quantity<1||i.quantity>1000))
      throw new Error("The assistant returned an invalid request.");
    for(const item of result.request_items)request.set(item.item_id,item.quantity);
    if(request.size>10)throw new Error("Choose up to ten products per request.");
  }
  return {action,ids,request,known};
}
function renderVisitor(view,released,token=null){
  const room=state.room,shell=el("section","shell"),isPublic=token!==null;
  const products=view.products.map((p,i)=>({...p,id:p.id||"preview-"+i}));
  const compared=new Set(),requested=new Map();
  const assistantEnabled=Boolean(!isPublic&&released&&state.session?.assistant_enabled);
  const requestPreview=assistantEnabled;
  const requestsAllowed=(isPublic&&view.inquiries_enabled)||requestPreview;
  let query="",category="",sort="collection",assistantFilter=null,focusIds=[];
  const actionBar=el("div","heading",el("div","",el("h1","",view.title),view.description?el("p","muted",view.description):null));
  if(!isPublic){
    actionBar.append(el("span","status",released?"Saved private release":"Preview"));
    if(!released)actionBar.append(btn("Save private release",()=>action(async()=>{
      await api("/showrooms/"+room.id+"/release","POST",{revision:view.revision,product_revisions:view.product_revisions});
      const saved=await api("/showrooms/"+room.id+"/release");room.release_id=saved.release_id;info("Release saved.");renderVisitor(saved,true);
    }),"primary"));
    shell.append(el("div","breadcrumb",btn("← Edit showroom",()=>{if(confirmLeave())action(()=>openShowroom(room.id));},"quiet")));
  }
  shell.append(actionBar,notice());
  const sharing=el("div","panel-stack"),requests=el("div","panel-stack");
  if(!isPublic&&released){
    const management=el("div","actions");
    if(state.session?.sharing_enabled)management.append(btn("Share",()=>action(()=>sharingPanel(room,view,sharing))));
    if(state.session?.sharing_enabled)management.append(btn("Customer requests",()=>action(()=>inquiriesPanel(room,requests))));
    shell.append(management,sharing,requests);
  }
  const search=el("input","input");search.type="search";search.placeholder="Search collection";search.setAttribute("aria-label","Search showroom products");
  const categories=[...new Set(products.map(p=>p.category).filter(Boolean))].sort();
  const sorts=[["collection","Collection order"],["title","Name A–Z"]];
  if(new Set(products.filter(p=>money(p)).map(p=>p.currency)).size===1)sorts.push(["price","Price low to high"]);
  const cat=choiceSelect("Category",[["","All categories"],...categories.map(v=>[v,v])],v=>{category=v;assistantFilter=null;draw();});
  const ordering=choiceSelect("Sort products",sorts,v=>{sort=v;assistantFilter=null;draw();});
  const grid=el("div","catalog-grid"),detail=el("div","panel-stack"),comparison=el("div","panel-stack"),inquiry=el("div","panel-stack"),selectionBar=el("div","actions");
  const assistantPanel=el("div","panel-stack");
  if(assistantEnabled)shell.append(assistantPanel);
  shell.append(el("div","toolbar",search,cat,ordering),selectionBar,grid,detail,comparison,inquiry);
  const contact={name:"",email:"",company:"",message:"",consent:false};
  let requestId=null;
  function toggleCompare(p){
    if(compared.has(p.id))compared.delete(p.id);
    else if(compared.size<4)compared.add(p.id);
    else return info("Compare up to four products.",true);
    focusIds=[...compared];draw();
  }
  function toggleRequest(p){
    if(requested.has(p.id))requested.delete(p.id);
    else if(requested.size<10)requested.set(p.id,1);
    else return info("Choose up to ten products per request.",true);
    focusIds=[...requested.keys()];draw();drawInquiry();
  }
  function drawComparison(){
    comparison.replaceChildren();
    if(compared.size<2)return;
    const selected=products.filter(p=>compared.has(p.id)),table=el("table","comparison-table");
    table.append(el("thead","",el("tr","",el("th","","Product"),...selected.map(p=>el("th","",imageFrame(p.photos?.[0],p.title),p.title,btn("Remove",()=>toggleCompare(p),"quiet"))))));
    const body=el("tbody","");
    for(const row of comparisonRows(selected))body.append(el("tr","",el("th","",row[0]),...row.slice(1).map(v=>el("td","",v))));
    table.append(body);
    comparison.append(panel("Compare products",el("div","comparison-scroll",table),btn("Clear",()=>{compared.clear();draw();},"quiet")));
  }
  function drawInquiry(){
    inquiry.replaceChildren();
    if(!requestsAllowed||!requested.size)return;
    const form=el("form","panel-stack");
    for(const p of products.filter(p=>requested.has(p.id))){
      const quantity=el("input","input");quantity.type="number";quantity.min=1;quantity.max=1000;quantity.required=true;quantity.value=requested.get(p.id);quantity.setAttribute("aria-label","Quantity for "+p.title);
      quantity.addEventListener("input",()=>requested.set(p.id,Number(quantity.value)));
      form.append(el("div","row",el("strong","",p.title),quantity,btn("Remove",()=>toggleRequest(p),"quiet")));
    }
    if(requestPreview){
      inquiry.append(panel("Request preview",form));
      form.addEventListener("submit",e=>e.preventDefault());
      return;
    }
    form.append(el("div","field-grid",field("Name",contact.name,v=>contact.name=v,{max:160}),
      field("Email",contact.email,v=>contact.email=v,{type:"email",max:254}),
      field("Company",contact.company,v=>contact.company=v,{max:160,wide:true}),
      field("Message",contact.message,v=>contact.message=v,{max:2000,multiline:true,wide:true})));
    const consent=check("Share contact details with the showroom owner",contact.consent,v=>contact.consent=v);
    const submit=el("button","button primary","Submit request");submit.type="submit";
    form.append(el("label","row",consent,"Share my contact details with the showroom owner for this request."),submit);
    form.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
      if(!contact.name.trim()||!contact.email.trim()||!contact.consent)throw new Error("Enter your name, email and consent.");
      if([...requested.values()].some(q=>!Number.isInteger(q)||q<1||q>1000))throw new Error("Enter valid quantities.");
      requestId=requestId||crypto.randomUUID();
      await api("/public/showrooms/"+token+"/inquiries","POST",{request_id:requestId,release_id:view.release_id,
        name:contact.name.trim(),email:contact.email.trim(),company:optional(contact.company),message:optional(contact.message),
        consent:contact.consent,items:[...requested].map(([item_id,quantity])=>({item_id,quantity}))});
      requestId=null;requested.clear();Object.assign(contact,{name:"",email:"",company:"",message:"",consent:false});
      draw();inquiry.replaceChildren(el("div","panel",el("h2","","Request received.")));info("Request received.");
    });});
    inquiry.append(panel("Your request",form));
  }
  function openProduct(product){
        focusIds=[product.id];
        const gallery=el("div","gallery",...(product.photos||[]).map(url=>imageFrame(url,product.title)));
        const specs=el("div","panel-stack",product.description?el("p","",product.description):null,product.sku?el("p","muted",product.sku):null,el("p","price",money(product)),entries(product.attributes).map(([k,v])=>el("div","row",el("strong","",k),txt(v))));
        const variants=(product.variants||[]).map(v=>el("div","task",el("h3","",v.title),v.sku?el("small","",v.sku):null,money(v),entries(v.attributes).map(([k,val])=>el("p","muted",k+": "+val))));
        detail.replaceChildren(panel(product.title,el("div","panel-stack",gallery,specs,...variants),btn("Close",()=>detail.replaceChildren(),"quiet")));detail.scrollIntoView({behavior:"smooth",block:"start"});
  }
  function draw(){
    grid.replaceChildren();detail.replaceChildren();selectionBar.replaceChildren();
    if(compared.size)selectionBar.append(btn("Compare ("+compared.size+")",()=>comparison.scrollIntoView({behavior:"smooth",block:"start"}),"",compared.size<2),btn("Clear selection",()=>{compared.clear();draw();},"quiet"));
    if(requested.size)selectionBar.append(btn("Your request ("+requested.size+")",()=>inquiry.scrollIntoView({behavior:"smooth",block:"start"}),"primary"));
    if(assistantFilter!==null)selectionBar.append(btn("Show all products",()=>{assistantFilter=null;query="";category="";sort="collection";search.value="";cat.value="";ordering.value="collection";draw();},"quiet"));
    const filtered=assistantFilter===null?visitorProducts(products,query,category,sort):
      assistantFilter.map(id=>products.find(p=>p.id===id)).filter(Boolean);
    if(!filtered.length)grid.append(el("div","empty-state","No matching products."));
    for(const product of filtered){
      const open=el("button","card-open",imageFrame(product.photos?.[0],product.title),el("div","card-info",el("h2","",product.title),product.category?el("small","",product.category):null,el("span","price",money(product))));open.type="button";
      open.addEventListener("click",()=>openProduct(product));
      const compare=btn(compared.has(product.id)?"Selected for comparison":"Compare",()=>toggleCompare(product),"quiet",!compared.has(product.id)&&compared.size>=4);
      compare.setAttribute("aria-pressed",String(compared.has(product.id)));
      const actions=el("div","card-info",compare);
      if(requestsAllowed){const add=btn(requested.has(product.id)?"Remove from request":"Add to request",()=>toggleRequest(product),"",!requested.has(product.id)&&requested.size>=10);add.setAttribute("aria-pressed",String(requested.has(product.id)));actions.append(add);}
      grid.append(el("article","product-card",open,actions));
    }
    drawComparison();
  }
  if(assistantEnabled){
    const question=el("input","input");question.type="text";question.maxLength=1000;question.required=true;
    question.placeholder="What are you looking for?";question.setAttribute("aria-label","Ask about this collection");
    const send=el("button","button primary","Ask");send.type="submit";
    const feedback=el("div","assistant-feedback");feedback.setAttribute("aria-live","polite");
    const form=el("form","assistant-form",question,send);
    const examples=state.session?.assistant_preview?el("div","actions",
      ...["Show the collection","Compare two products","Show product details","Prepare a request"].map(value=>
        btn(value,()=>{question.value=value;question.focus();},"quiet"))):null;
    assistantPanel.append(panel(state.session?.assistant_preview?"Assistant interaction preview":"Find the right product",
      el("div","panel-stack",form,examples,feedback)));
    form.addEventListener("submit",e=>{e.preventDefault();const value=question.value.trim();if(!value)return;
      action(async()=>{
        feedback.replaceChildren(el("p","muted","Finding products…"));
        try{
          const result=await api("/showrooms/"+room.id+"/assistant","POST",{
            request_key:crypto.randomUUID(),release_id:view.release_id,question:value,
            focus_ids:[...new Set(focusIds)].slice(0,10)
          });
          const next=assistantAction(result,view.release_id,products,requested);
          feedback.replaceChildren(el("p","",txt(result.message)));
          if(Array.isArray(result.facts)&&result.facts.length)feedback.append(el("div","panel-stack",
            ...result.facts.filter(f=>next.known.has(f.item_id)&&next.ids.includes(f.item_id)).map(f=>
              el("div","row",el("strong","",next.known.get(f.item_id).title+(f.variant?" · "+f.variant:"")),
                el("span","",f.label+": "+txt(f.value))))));
          if(next.ids.length)focusIds=[...next.ids];
          if(["show_products","show_product","compare_products"].includes(next.action)){
            query="";category="";sort="collection";search.value="";cat.value="";ordering.value="collection";
          }
          if(next.action==="show_products"||next.action==="show_product"){
            assistantFilter=[...next.ids];draw();
            if(next.action==="show_product")openProduct(next.known.get(next.ids[0]));
          }else if(next.action==="compare_products"){
            assistantFilter=[...next.ids];compared.clear();next.ids.forEach(id=>compared.add(id));draw();
            comparison.scrollIntoView({behavior:"smooth",block:"start"});
          }else if(next.action==="prepare_request"){
            requested.clear();for(const [id,quantity] of next.request)requested.set(id,quantity);
            draw();drawInquiry();inquiry.scrollIntoView({behavior:"smooth",block:"start"});
          }else if(["no_matches","no_confirmed_matches"].includes(result.message_code)){
            assistantFilter=[];draw();
          }
          question.value="";
        }catch(error){feedback.replaceChildren(el("p","",error.message));}
      });
    });
  }
  search.addEventListener("input",()=>{query=search.value;assistantFilter=null;draw();});draw();drawInquiry();
  if(isPublic)publicShell(shell);else show(shell);
}
if(publicToken)openPublicShowroom();else if(invite||ownerToken)renderAccess();else start();
