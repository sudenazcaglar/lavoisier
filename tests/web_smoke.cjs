// Local deterministic client contract smoke test (no network or cloud resources).
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
class Node {
  constructor(tag=""){this.tag=tag;this.children=[];this.classList={toggle(){},add(){}};this.disabled=false;}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  setAttribute(k,v){this[k]=v;}
  addEventListener(){}
  querySelectorAll(){return [];}
}
const root=new Node("main");
let calls=[], failPhoto=false, current;
const ctx={Node,document:{querySelector:s=>s==="#app"?root:null,createElement:t=>new Node(t),createTextNode:t=>String(t)},location:{hash:"#invite=code",pathname:"/",search:""},history:{replaceState(){calls.push(["strip"]);}},window:{addEventListener(){},confirm(){return true;}},URLSearchParams,FormData,structuredClone,Intl,Set,Map,console,fetch:async(path,options)=>{
 const body=options.body?JSON.parse(options.body):null;calls.push([path,options.method,body]);
 if(options.method==="PATCH"){current={...current,...body.fields,attributes:body.attributes,revision:"0000000000000002",pending:{"photo:0":current.pending["photo:0"]},can_approve:false};return {ok:true,json:async()=>current};}
 if(options.method==="PUT"){if(failPhoto)return {ok:false,status:409,json:async()=>({detail:"Photo could not be saved."})};current={...current,revision:"0000000000000003",pending:{},can_approve:true,media:[{source_id:"photo"}]};return {ok:true,json:async()=>current};}
 return {ok:true,json:async()=>current};
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("backend/app/web/app.js","utf8")+"\nObject.assign(globalThis,{state,makeEditor,renderEditor,saveEditor,visibleProducts,eligible,normalizedFields,attrObject,visitorProducts,comparisonRows,assistantAction});",ctx);
(async()=>{
 assert.deepEqual(calls,[["strip"]]); // invitation not redeemed on load
 current={id:"product",revision:"0000000000000001",state:"needs_review",title:"Earbuds",sku:"NV-001",price_amount:"899",currency:"TRY",attributes:{},pending:{"field:category":{kind:"field",path:"category",value:"Electronics"},"photo:0":{kind:"photo",source_id:"photo"}},can_approve:false,variants:[],media:[],evidence:[]};
 ctx.state.session={kind:"owner"};ctx.state.products=[current,{id:"ready",title:"Charger",state:"needs_review",can_approve:true},{id:"approved",title:"Cable",state:"ready",can_approve:true}];
 assert.equal(ctx.state.products.filter(ctx.eligible).length,1);
 ctx.state.editor=ctx.makeEditor(current);ctx.renderEditor();
 let e=ctx.state.editor;e.fields.category="Electronics";e.decisions["field:category"]="confirm";e.photos=["photo"];e.dirty.add("fields");e.dirty.add("photos");
 failPhoto=true;await assert.rejects(ctx.saveEditor(),/Photo could not/);
 assert.equal(e.product.revision,"0000000000000002");assert.equal(e.dirty.has("fields"),false);assert.equal(e.dirty.has("photos"),true);
 failPhoto=false;await ctx.saveEditor();assert.equal(calls.filter(c=>c[1]==="PATCH").length,1);assert.equal(calls.filter(c=>c[1]==="PUT")[1][2].revision,"0000000000000002");assert.equal(ctx.state.editor.product.can_approve,true);
 assert.equal(ctx.state.editor.dirty.size,0);
 assert.throws(()=>ctx.normalizedFields({title:"Test",price_amount:"10",currency:""}),/both/);
 const sample=[{title:"Earbuds",category:"Audio",price_amount:"899",currency:"TRY",attributes:{Color:"Black"}},
 {title:"Cable",category:"Accessories",price_amount:"249",currency:"TRY",attributes:{Length:"1.5 m"}},
 {title:"Adapter",category:"Accessories",price_amount:"10",currency:"USD",attributes:{Power:"20 W"}}];
 assert.equal(ctx.visitorProducts(sample,"black","")[0].title,"Earbuds");
 assert.equal(ctx.visitorProducts(sample,"","Accessories").length,2);
 assert.equal(ctx.visitorProducts(sample.slice(0,2),"","","price")[0].title,"Cable");
 assert.equal(ctx.visitorProducts(sample,"","","price")[0].title,"Earbuds"); // no mixed-currency ranking
 const rows=ctx.comparisonRows(sample.slice(0,2));
 assert.equal(rows.find(r=>r[0]==="Color")[2],"—");
 const known=[{id:"one"},{id:"two"},{id:"three"}],existing=new Map([["three",1]]);
 const comparison=ctx.assistantAction({release_id:"release",action:"compare_products",product_ids:["two","one"]},"release",known,existing);
 assert.equal(comparison.ids.join(","),"two,one");
 const request=ctx.assistantAction({release_id:"release",action:"prepare_request",product_ids:["one"],request_items:[{item_id:"one",quantity:10}]},"release",known,existing);
 assert.equal(request.request.get("one"),10);assert.equal(request.request.get("three"),1);assert.equal(existing.size,1);
 assert.throws(()=>ctx.assistantAction({release_id:"old",action:"show_products",product_ids:["one"]},"release",known,existing),/changed/);
 assert.throws(()=>ctx.assistantAction({release_id:"release",action:"show_products",product_ids:["foreign"]},"release",known,existing),/unavailable/);
 assert.throws(()=>ctx.assistantAction({release_id:"release",action:"prepare_request",product_ids:["one"],request_items:[{item_id:"one",quantity:1001}]},"release",known,existing),/invalid request/);
 console.log("PASS: assistant action routing, release scope and inert request preparation.");
 console.log("PASS: visitor search, category filtering, currency-safe sorting and comparison.");
 console.log("PASS: invitation, catalog eligibility, revision chaining, partial-save recovery and paired pricing.");
})().catch(e=>{console.error(e);process.exitCode=1;});
