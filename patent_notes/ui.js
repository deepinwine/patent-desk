"use strict";
const base = new URL(".", location.href).pathname;
const $ = id => document.getElementById(id);
const navItems = Object.entries({
  all:"全部留痕", today:"今日留痕", yesterday:"昨日留痕", week:"本周留痕", month:"本月留痕",
  recent:"最近查看", updated:"最近修改", star:"重点收藏", inbox:"临时留痕箱",
  pdf:"专利文献", text:"文字资料", images:"图片资料", files:"全部附件",
  annotations:"全部批注", trash:"回收站"
});
const activityNames = {"edit-record":"编辑资料","trash-record":"移入回收站","restore-record":"恢复留痕","add-remark":"新增评注","edit-remark":"修改评注","reorder-block":"调整顺序","edit-block":"编辑内容","trash-block":"删除内容","restore-block":"恢复内容","restore-version":"恢复版本","move-block":"移动内容","trash-remark":"删除评注","restore-remark":"恢复评注"};
let prefs = {};
try { prefs = JSON.parse(localStorage.getItem("patent-notes.ui:" + base)) || {}; } catch {}
const state = {view:"all", mode:prefs.mode || "list", offset:0, category:"", selected:null, generation:0, detailGeneration:0, token:"", scope:""};
function element(tag, content, attrs={}) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== null && value !== undefined) node.setAttribute(key, value);
  }
  if (Array.isArray(content)) node.append(...content);
  else if (content instanceof Node) node.append(content);
  else if (content !== undefined) node.textContent = content;
  return node;
}
function btn(label, run, style="quiet") {
  const b=element("button", label, {type:"button", class:style});
  b.addEventListener("click", run);
  return b;
}
function time(value) {
  if (!value) return "";
  const date=new Date(value);
  return new Intl.DateTimeFormat("sv-SE",{year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit"}).format(date);
}
let timer;
function toast(message) {
  clearTimeout(timer); $("toast").textContent=message; $("toast").hidden=false;
  timer=setTimeout(()=>$("toast").hidden=true,4200);
}
function savePrefs() {
  try { localStorage.setItem("patent-notes.ui:" + base,JSON.stringify(prefs)); } catch {}
}
async function request(path, payload, raw=false) {
  const options={};
  if (payload !== undefined) {
    options.method="POST";
    options.headers={"X-Notes-Key":state.token};
    if (payload instanceof FormData) options.body=payload;
    else { options.headers["Content-Type"]="application/json"; options.body=JSON.stringify(payload); }
  }
  const result=await fetch(base+path,options);
  if (!result.ok) {
    const failure=await result.json().catch(()=>({error:"请重新打开页面或登录后再试。"}));
    throw Error(failure.error);
  }
  return raw ? result.blob() : result.json();
}
const markup = new Set(["B","STRONG","I","EM","U","S","DEL","P","BR","DIV","H1","H2","H3","UL","OL","LI","BLOCKQUOTE","PRE","CODE","TABLE","THEAD","TBODY","TR","TH","TD","SUB","SUP"]);
function secureMarkup(html) {
  const parsed=element("template");
  parsed.innerHTML=html;
  function copy(node, parent) {
    if (node.nodeType===Node.TEXT_NODE) { parent.append(document.createTextNode(node.data)); return; }
    if (node.nodeType!==Node.ELEMENT_NODE || ["SCRIPT","STYLE","IFRAME","OBJECT","TEMPLATE","NOSCRIPT"].includes(node.tagName)) return;
    const link=node.tagName==="A" && /^(https?:\/\/|mailto:)/i.test(node.getAttribute("href")||"");
    let output=parent;
    if (markup.has(node.tagName) || link) {
      output=element(node.tagName.toLowerCase());
      if (link) {
        output.href=node.getAttribute("href"); output.target="_blank"; output.rel="noopener noreferrer";
      }
      parent.append(output);
    }
    for (const child of node.childNodes) copy(child,output);
  }
  const result=element("div");
  for (const child of parsed.content.childNodes) copy(child,result);
  return result;
}
function openDrafts() {
  return new Promise((resolve,reject)=>{
    const request=indexedDB.open("PatentNotesDrafts",1);
    request.onupgradeneeded=()=>request.result.createObjectStore("drafts");
    request.onsuccess=()=>resolve(request.result);
    request.onerror=()=>reject(request.error);
  });
}
const drafts=openDrafts().catch(()=>null);
function pastedFiles(data) {
  if (data.files.length) return [...data.files];
  return [...data.items].filter(item=>item.kind==="file").map(item=>item.getAsFile()).filter(Boolean);
}
async function draftOp(mode,command) {
  const db=await drafts;
  if (!db) return undefined;
  return new Promise((ok,fail)=>{
    const tx=db.transaction("drafts",mode), result=command(tx.objectStore("drafts"));
    tx.oncomplete=()=>ok(result.result);
    tx.onerror=()=>fail(tx.error);
    tx.onabort=()=>fail(tx.error);
  });
}
let quickComposer, activeComposer;
function composer(record=null) {
  const key=state.scope+":"+(record ?? "quick");
  const editor=element("div",undefined,{class:"editor",contenteditable:"true",role:"textbox","aria-multiline":"true","aria-label":record?"追加内容":"留痕内容","data-placeholder":"点击这里，按 Ctrl + V 粘贴文字、截图或文件，也可以直接拖入文件"});
  const pending=element("div",undefined,{class:"chips"});
  const error=element("p",undefined,{class:"error",hidden:""});
  const title=element("input",undefined,{placeholder:"自动命名",maxlength:300});
  const source=element("input",undefined,{placeholder:"网址、专利号或来源说明",maxlength:1000});
  const type=element("select",["自动识别","专利","技术资料","灵感"].map(value=>element("option",value)));
  const category=element("input",undefined,{placeholder:"如 CIS / 工艺",maxlength:300});
  const tags=element("input",undefined,{placeholder:"多个标签用逗号隔开",maxlength:1000});
  const starred=element("input",undefined,{type:"checkbox"});
  const separate=element("input",undefined,{type:"checkbox"});
  const comment=element("div",undefined,{class:"editor comment-editor",contenteditable:"true",role:"textbox","aria-label":"Comment","data-placeholder":"粘贴文字及表格，或用附件按钮添加图片"});
  comment.addEventListener("paste",event=>{
    event.preventDefault();
    const data=event.clipboardData;
    const incoming=pastedFiles(data);
    if(incoming.length) addFiles(incoming);
    const html=data.getData("text/html");
    document.execCommand(html?"insertHTML":"insertText",false,html?secureMarkup(html).innerHTML:data.getData("text/plain"));
    changed();
  });
  const files=element("input",undefined,{type:"file",multiple:"",hidden:""});
  const folder=element("input",undefined,{type:"file",webkitdirectory:"",multiple:"",hidden:""});
  const after=element("select",[element("option","追加到末尾",{value:""})],{"aria-label":"插入位置"});
  const saveButton=element("button",record?"保存追加":"保存留痕");
  const meta=element("details",record ? [element("summary","Comment 与插入位置"),after,comment] :
    [element("summary","分类、标签、来源与 Comment"),element("label",["分类",category]),element("label",["标签",tags]),element("label",["来源",source]),element("label",[starred,"收藏"]),element("strong","Comment"),comment],{class:"meta"});
  const controls=element("div",[btn("添加附件",()=>files.click()),btn("导入文件夹",()=>folder.click())],{class:"actions"});
  if (!record) controls.append(element("label",[separate,"每个文件单独建档"]));
  controls.append(element("span",undefined,{class:"push"}),saveButton);
  const prefix=record?[]:[element("div",[element("label",["自定义名称（选填）",title]),element("label",["内容类型",type])],{class:"actions"})];
  const form=element("form",[...prefix,editor,files,folder,pending,meta,error,controls],{class:"compose"});
  let attachments=[], draftTimer, busy=false, revision=0, removed=false;
  function renderFiles(){
    pending.replaceChildren(...attachments.map((item,i)=>element("span",[item.name,btn("×",()=>{
      attachments.splice(i,1); renderFiles(); changed();
    })],{class:"chip"})));
  }
  function snapshot() {
    return {html:editor.innerHTML,title:title.value,category:category.value,tags:tags.value,
      starred:starred.checked,separate:separate.checked,comment:comment.innerHTML,source:source.value,type:type.value,attachments};
  }
  function flush() {
    clearTimeout(draftTimer);
    if (!removed && !busy) draftOp("readwrite",store=>store.put(snapshot(),key)).catch(()=>{
      error.textContent="草稿无法写入浏览器存储，当前输入仍保留。"; error.hidden=false;
    });
  }
  function changed() {
    revision++; clearTimeout(draftTimer);
    draftTimer=setTimeout(flush,250);
  }
  const restoring=draftOp("readonly",store=>store.get(key)).then(saved=>{
    if (!saved || revision || removed) return;
    editor.replaceChildren(...secureMarkup(saved.html||"").childNodes);
    for (const field of ["title","category","tags","source"]) ({title,category,tags,source})[field].value=saved[field]||"";
    type.value=saved.type||"自动识别";
    comment.replaceChildren(...secureMarkup(saved.comment||"").childNodes);
    starred.checked=!!saved.starred; separate.checked=!!saved.separate;
    attachments=saved.attachments||[]; renderFiles();
  }).catch(()=>{});
  function addFiles(list) { attachments.push(...list); renderFiles(); changed(); }
  function addInput(event) { addFiles(event.target.files); event.target.value=""; }
  files.addEventListener("change",addInput); folder.addEventListener("change",addInput);
  editor.addEventListener("dragover",e=>{if(e.dataTransfer.types.includes("Files")){e.preventDefault();editor.classList.add("dragover");}});
  editor.addEventListener("dragleave",()=>editor.classList.remove("dragover"));
  editor.addEventListener("drop",e=>{editor.classList.remove("dragover");if(e.dataTransfer.files.length){e.preventDefault();addFiles(e.dataTransfer.files);}});
  editor.addEventListener("paste",e=>{
    e.preventDefault();
    const data=e.clipboardData;
    const incoming=pastedFiles(data);
    if(incoming.length) addFiles(incoming);
    const html=data.getData("text/html"), plain=data.getData("text/plain");
    if (!html && !plain) return;
    if (html) document.execCommand("insertHTML",false,secureMarkup(html).innerHTML);
    else document.execCommand("insertText",false,plain);
    changed();
  });
  form.addEventListener("input",changed);
  form.addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&["Enter","s"].includes(e.key)){e.preventDefault();form.requestSubmit();}});
  form.addEventListener("submit",async e=>{
    e.preventDefault();
    if (busy) return;
    await restoring;
    if (busy || removed) return;
    const plain=editor.innerText.trim(), rich=!!editor.querySelector("strong,b,em,i,u,s,del,table,blockquote,ul,ol,pre,h1,h2,h3,a,sub,sup");
    const blocks=[];
    if (plain) blocks.push({kind:rich?"rich":"text",body:rich?secureMarkup(editor.innerHTML).innerHTML:editor.innerText,label:plain.slice(0,24)});
    attachments.forEach((file,index)=>blocks.push({kind:"file",index}));
    if (comment.innerText.trim()) blocks.push({kind:"rich_comment",body:secureMarkup(comment.innerHTML).innerHTML,label:comment.innerText.slice(0,24)});
    if (!blocks.length) {error.textContent="请输入内容或添加附件。";error.hidden=false;return;}
    const body=new FormData();
    body.set("payload",JSON.stringify({record,title:title.value,category:category.value,tags:tags.value,source:source.value,content_type:type.value,
      starred:starred.checked,separate:separate.checked,after:after.value,blocks}));
    attachments.forEach((file,index)=>body.set("file"+index,file,file.name));
    busy=true; saveButton.disabled=true; editor.contentEditable="false"; error.hidden=true;
    for(const field of form.querySelectorAll("input,textarea,select,button")) field.disabled=true;
    try {
      const result=await request("api/save",body);
      if (result.failures?.length) {
        attachments=attachments.filter((file,index)=>result.failures.includes(index));
        if (!result.failures.includes(-1)) {editor.replaceChildren();comment.replaceChildren();}
        error.textContent="已保存 "+result.ids.length+" 项，其余内容已保留，可重试。";error.hidden=false;
      } else {
        form.reset(); editor.replaceChildren();comment.replaceChildren(); attachments=[];
        clearTimeout(draftTimer); await draftOp("readwrite",store=>store.delete(key)).catch(()=>{});
        toast(record?"已追加内容":"已保存留痕");
      }
      renderFiles();
      if (record) await loadDetail(record,true);
      await loadList();
    } catch(failure) {error.textContent=failure.message;error.hidden=false;}
    finally {
      busy=false; editor.contentEditable="true";
      for(const field of form.querySelectorAll("input,textarea,select,button")) field.disabled=false;
      if(error.hidden && !removed) editor.focus();
      if(!error.hidden) flush();
    }
  });
  return {form,editor,after,flush,dispose(){if(!busy)flush();removed=true;}};
}
function filters() {
  const f=new URLSearchParams({view:state.view,offset:state.offset,q:$("query").value,category:state.category});
  let start=$("from").value, end=$("to").value;
  const today=new Date(), day=new Date(today.getFullYear(),today.getMonth(),today.getDate());
  if (["today","yesterday","week","month"].includes(state.view)) {
    const first=new Date(day), last=new Date(day);
    if(state.view==="yesterday")first.setDate(first.getDate()-1);
    if(state.view==="week")first.setDate(first.getDate()-(first.getDay()+6)%7);
    if(state.view==="month")first.setDate(1);
    if(state.view!=="yesterday")last.setDate(last.getDate()+1);
    f.set("from",first.toISOString());f.set("to",last.toISOString());
  }
  if(start) f.set("from",new Date(start+"T00:00").toISOString());
  if(end){const date=new Date(end+"T00:00");date.setDate(date.getDate()+1);f.set("to",date.toISOString());}
  return f;
}
function navigate(view,category="") { state.view=view;state.category=category;state.offset=0;loadList(); }
function paintNav(categories) {
  $("nav").replaceChildren(...navItems.map(([key,label])=>btn(label,()=>navigate(key),"nav"+(key===state.view&&!state.category?" active":""))));
  $("categories").replaceChildren(...(categories.length?[element("span","分类",{class:"section-label"}),...categories.map(name=>btn(name,()=>navigate("all",name),"nav"+(name===state.category?" active":"")))]:[]));
}
async function loadList() {
  const generation=++state.generation;
  try {
    const data=await request("api/list?"+filters());
    if (generation!==state.generation) return;
    if (state.offset && !data.rows.length) {state.offset=0;return loadList();}
    paintNav(data.categories);
    $("view-title").textContent=state.category||navItems.find(([key])=>key===state.view)?.[1]||"全部留痕";
    $("count").textContent=data.count+" 条";
    const list=$("records");
    list.className=state.mode==="card"?"cards":state.mode==="image"?"pictures":"";
    list.replaceChildren();
    let lastDate="";
    for(const row of data.rows) {
      const date=time(row.created), dateOnly=date.slice(0,10);
      if(state.mode==="timeline"&&dateOnly!==lastDate)list.append(element("div",dateOnly,{class:"day"}));
      lastDate=dateOnly;
      const content=[element("strong",(row.starred?"★ ":"")+row.title),
        element("small",[date,row.category,row.tags,row.block_count+" 个内容块",row.file_count?row.file_count+" 个附件":""].filter(Boolean).join(" · "))];
      if(state.mode==="image"&&row.image_id&&!row.deleted) content.unshift(element("img",undefined,{src:base+"file?id="+row.image_id,alt:"留痕图片",loading:"lazy"}));
      const item=btn("",()=>loadDetail(row.id),"record"+(row.id===state.selected?" active":""));
      item.append(...content); item.dataset.id=row.id;list.append(item);
    }
    if(!data.rows.length)list.append(element("p",state.view==="trash"?"回收站为空":"暂无符合条件的留痕",{class:"empty"}));
    $("pager").className="pager";
    $("pager").replaceChildren();
    if(data.count>40) {
      const previous=btn("上一页",()=>{state.offset-=40;loadList();}),next=btn("下一页",()=>{state.offset+=40;loadList();});
      previous.disabled=!state.offset;next.disabled=state.offset+40>=data.count;
      $("pager").append(previous,element("span",Math.floor(state.offset/40)+1+" / "+Math.ceil(data.count/40)),next);
    }
  } catch(failure){toast(failure.message);}
}
async function update(record, action, fields={}) {
  try {await request("api/action",{record,action,...fields});await loadDetail(record,true);await loadList();}
  catch(failure){toast(failure.message);}
}
function reader(block,record,page=block.page||1) {
  const dialog=$("reader");
  const src=base+"file?id="+block.id;
  const input=element("input",undefined,{type:"number",min:1,max:100000,value:page,"aria-label":"页码"});
  const close=btn("关闭",()=>dialog.close());
  close.autofocus=true;
  const header=element("div",[element("strong",block.name||block.original_name),close],{class:"panel-head"});
  const download=element("a","下载原件",{href:src+"&download=1"});
  header.insertBefore(download,close);
  dialog.replaceChildren(header);
  if(block.kind==="image")dialog.append(element("img",undefined,{src,alt:block.name||block.original_name}));
  else {
    const frame=element("iframe",undefined,{src:src+"#page="+page,title:"PDF 阅读"});
    header.insertBefore(element("label",["页码",input]),download);
    header.insertBefore(btn("跳转并记住",async()=>{
      if(!input.reportValidity())return;
      frame.src=src+"#page="+input.value;
      try{await request("api/action",{record,action:"set-page",target:block.id,page:input.value});block.page=Number(input.value);}
      catch(failure){toast(failure.message);}
    }),download);
    header.insertBefore(btn("当前页批注",()=>{
      if(!input.reportValidity())return;
      const body=prompt("填写 PDF 第 "+input.value+" 页的批注");
      if(body?.trim())update(record,"add-remark",{target:block.id,kind:"annotation",page:input.value,body});
    }),download);
    dialog.append(frame);
  }
  if(!dialog.open)dialog.showModal();
}
function markedText(block,remarks) {
  const result=element("div",undefined,{class:"block-text"});
  const chars=Array.from(block.body);
  const matches=remarks.filter(item=>item.kind==="annotation"&&item.start!==null&&chars.slice(item.start,item.end).join("")===item.quote).sort((a,b)=>a.start-b.start);
  let start=0;
  for(const item of matches) {
    if(item.start<start)continue;
    result.append(chars.slice(start,item.start).join(""),element("mark",item.quote,{class:"mark-"+item.color,title:item.body}));
    start=item.end;
  }
  result.append(chars.slice(start).join(""));
  return result;
}
function remarksPanel(record,block,remarks) {
  const box=element("div");
  for(const comment of remarks) {
    const target=element("div",[element("small",(comment.kind==="comment"?"Comment":"批注")+" · "+time(comment.created),{class:"muted"})],{class:"remark"});
    if(comment.quote)target.append(element("blockquote",comment.quote));
    target.append(element("div",comment.body,{class:"original"}));
    const actions=element("div",undefined,{class:"actions"});
    if(comment.page&&block&&!comment.deleted) actions.append(btn("原文第 "+comment.page+" 页",()=>reader(block,record,comment.page)));
    if(!comment.deleted) actions.append(btn("编辑",()=>{
      const body=prompt("修改内容",comment.body);
      if(body?.trim()) update(record,"edit-remark",{target:comment.id,body});
    }));
    actions.append(btn(comment.deleted?"恢复":"删除",()=>update(record,comment.deleted?"restore-remark":"trash-remark",{target:comment.id}),comment.deleted?"quiet":"danger"));
    target.append(actions);box.append(target);
  }
  return box;
}
function addComment(record,target=null) {
  const body=prompt("添加 Comment");
  if(body?.trim()) update(record,"add-remark",{target,kind:"comment",body});
}
function blockPanel(record,block,remarks,open) {
  const panel=element("details",[element("summary",block.name||({text:"文字",rich:"富文本",comment:"Comment",rich_comment:"Comment",table:"表格",code:"代码",link:"链接"})[block.kind]||block.kind)],{class:"block","data-block-id":block.id,draggable:block.deleted?"false":"true"});
  panel.open=open;
  if(block.deleted) {
    panel.append(element("p","内容块已删除",{class:"muted"}),btn("恢复内容块",()=>update(record,"restore-block",{target:block.id})));
    return panel;
  }
  let textNode;
  const file=base+"file?id="+block.id;
  if(block.hash) {
    if(block.kind==="image"){
      const image=element("img",undefined,{src:file,alt:block.name||block.original_name,loading:"lazy"});
      const imageButton=btn("",()=>reader(block,record)); imageButton.append(image);panel.append(imageButton);
    }
    panel.append(element("p",block.original_name,{class:"muted"}));
    if(block.kind==="pdf"){
      panel.append(btn("阅读 PDF",()=>reader(block,record)));
      if(block.patent_status)panel.append(element("p",block.patent_status,{class:"muted"}));
      const fields=JSON.parse(block.patent_metadata||"{}");
      if(Object.keys(fields).length)panel.append(element("p",Object.entries(fields).map(([k,v])=>k+" "+v).join(" · "),{class:"muted"}));
    }
    panel.append(element("a","下载原件",{href:file+"&download=1"}));
  }else if(block.kind==="rich"||block.kind==="rich_comment"){
    const rich=secureMarkup(block.body);rich.className="rich";panel.append(rich);
  }else{
    textNode=markedText(block,remarks.filter(x=>!x.deleted));panel.append(textNode);
  }
  const actions=element("div",[btn("重命名",()=>{
    const name=prompt("自定义名称",block.name);
    if(name!==null)update(record,"edit-block",{target:block.id,name});
  }),btn("Comment",()=>addComment(record,block.id))],{class:"actions"});
  if(block.hash) {
    if(block.source||block.tags)panel.append(element("p",[block.source,block.tags].filter(Boolean).join(" · "),{class:"muted"}));
    actions.append(btn("来源与标签",()=>{
      const source=prompt("来源、专利号、页码或图号",block.source);
      if(source===null)return;
      const tags=prompt("附件标签",block.tags);
      if(tags!==null) update(record,"edit-block",{target:block.id,source,tags});
    }));
  }
  if(textNode) actions.append(btn("批注所选文字",()=>{
    const select=getSelection();
    if(!select.rangeCount||select.isCollapsed){toast("请先选中正文中的文字。");return;}
    const range=select.getRangeAt(0);
    if(!textNode.contains(range.startContainer)||!textNode.contains(range.endContainer)){toast("请在同一个内容块中选择文字。");return;}
    const head=range.cloneRange();head.selectNodeContents(textNode);head.setEnd(range.startContainer,range.startOffset);
    const start=Array.from(head.toString()).length,end=start+Array.from(range.toString()).length;
    const body=prompt("填写文字批注");
    if(body?.trim())update(record,"add-remark",{target:block.id,kind:"annotation",start,end,body,quote:range.toString()});
  }));
  if(!block.hash) actions.append(btn("编辑正文",()=>{
    const editor=element("textarea",block.body,{rows:5,"aria-label":"正文"});
    actions.after(element("div",[editor,btn("保存正文",()=>update(record,"edit-block",{target:block.id,name:block.name,body:editor.value}),"primary")]));
    editor.focus();
  }));
  if(!block.hash) actions.append(btn("查看版本",async()=>{
    try{
      const versions=await request("api/versions?id="+block.id);
      const log=element("div",versions.length?versions.map(version=>element("div",[
        element("p",time(version.created)+" · "+JSON.parse(version.snapshot).body.slice(0,140)),
        btn("恢复这个版本",()=>update(record,"restore-version",{target:block.id,version:version.id}))
      ])):"暂无历史版本");
      actions.after(log);
    }catch(failure){toast(failure.message);}
  }));
  actions.append(btn("删除",()=>update(record,"trash-block",{target:block.id}),"danger"));
  panel.append(actions,remarksPanel(record,block,remarks));
  panel.addEventListener("dragstart",e=>{e.dataTransfer.setData("application/x-notes-block",String(block.id));e.dataTransfer.effectAllowed="move";});
  panel.addEventListener("dragover",e=>{if(e.dataTransfer.types.includes("application/x-notes-block")){e.preventDefault();panel.classList.add("drop-target");}});
  panel.addEventListener("dragleave",()=>panel.classList.remove("drop-target"));
  panel.addEventListener("drop",e=>{
    panel.classList.remove("drop-target");
    const target=e.dataTransfer.getData("application/x-notes-block");
    if(target){e.preventDefault();update(record,"reorder-block",{target,before:block.id});}
  });
  return panel;
}
function closeDetail(){
  state.detailGeneration++;
  activeComposer?.dispose();activeComposer=null;
  state.selected=null;$("preview").hidden=true;
  document.querySelectorAll(".record.active").forEach(node=>node.classList.remove("active"));
}
async function loadDetail(id,refresh=false) {
  const generation=++state.detailGeneration;
  try{
    const data=await request("api/detail?id="+id);
    if(generation!==state.detailGeneration)return;
    const selected=state.selected===id, position=selected?$("preview").scrollTop:0;
    const expanded=selected?new Map([...$("preview").querySelectorAll("[data-block-id]")].map(x=>[Number(x.dataset.blockId),x.open])):new Map();
    const {record,blocks,remarks,activity}=data;
    if(!selected){activeComposer?.dispose();activeComposer=null;}
    state.selected=id;
    document.querySelectorAll(".record").forEach(x=>x.classList.toggle("active",Number(x.dataset.id)===id));
    const body=element("div",[element("div","创建 "+time(record.created)+" · 更新 "+time(record.updated),{class:"muted"})],{class:"body"});
    if(record.deleted){
      activeComposer?.dispose();activeComposer=null;
      body.append(element("p","此留痕已移入回收站。",{class:"restore"}),btn("恢复留痕",()=>update(id,"restore-record"),"primary"));
    }else{
      const settings=element("details",[element("summary","名称、分类、标签及收藏")]);
      const t=element("input",undefined,{value:record.title,"aria-label":"名称",maxlength:300});
      const c=element("input",undefined,{value:record.category,"aria-label":"分类",placeholder:"分类"});
      const g=element("input",undefined,{value:record.tags,"aria-label":"标签",placeholder:"用逗号分隔标签"});
      const source=element("input",undefined,{value:record.source,"aria-label":"来源",placeholder:"资料来源"});
      const extras=element("textarea",record.custom_fields,{rows:3,"aria-label":"自定义信息",placeholder:"自定义信息，每行一项"});
      const star=element("input",undefined,{type:"checkbox",checked:record.starred?"":null});
      settings.append(element("div",[t,c,g,source,extras,element("label",[star,"收藏"]),btn("保存属性",()=>update(id,"edit-record",{title:t.value,category:c.value,tags:g.value,source:source.value,custom_fields:extras.value,starred:star.checked}),"primary")],{class:"actions"}));
      body.append(settings,element("div",[btn("整条留痕 Comment",()=>addComment(id)),btn("移入回收站",()=>{if(confirm("将此留痕移入回收站？"))update(id,"trash-record");},"danger")],{class:"actions"}));
      body.append(remarksPanel(id,null,remarks.filter(x=>!x.block_id)));
      for(const block of blocks)body.append(blockPanel(id,block,remarks.filter(x=>x.block_id===block.id),expanded.get(block.id)??!block.deleted));
      if(!activeComposer)activeComposer=composer(id);
      const previous=activeComposer.after.value;
      activeComposer.after.replaceChildren(element("option","追加到末尾",{value:""}),...blocks.filter(x=>!x.deleted).map(x=>element("option","插在内容块 "+x.id+" · "+(x.name||x.body.slice(0,14))+" 后",{value:x.id})));
      activeComposer.after.value=previous;
      if(activeComposer.after.selectedIndex<0)activeComposer.after.value="";
      body.append(activeComposer.form);
      if(activity.length)body.append(element("details",[element("summary","操作记录"),...activity.map(item=>element("p",time(item.created)+" · "+(activityNames[item.event]||item.event),{class:"muted"}))]));
    }
    $("preview").replaceChildren(element("div",[element("h2",record.title),btn("关闭",closeDetail)],{class:"panel-head"}),body);
    $("preview").hidden=false;
    $("preview").scrollTop=position;
    if(!refresh && !selected) $("preview").querySelector("h2").setAttribute("tabindex","-1");
  }catch(failure){toast(failure.message);}
}
function drawModes(){
  $("modes").replaceChildren(...Object.entries({list:"列表",card:"卡片",image:"图片",timeline:"时间轴"}).map(([key,label])=>btn(label,()=>{
    state.mode=key;prefs.mode=key;savePrefs();drawModes();loadList();
  },key===state.mode?"primary":"quiet")));
}
async function init(){
  try{
    const session=await request("api/session");state.token=session.token;state.scope=session.scope||base;
    quickComposer=composer();$("quick").append(quickComposer.form);
    if(new URLSearchParams(location.search).has("quick"))quickComposer.editor.focus();
    drawModes();loadList();
  }catch(failure){toast(failure.message);}
}
$("search").addEventListener("submit",e=>{e.preventDefault();state.offset=0;loadList();});
for(const id of ["from","to"])$(id).addEventListener("change",()=>{state.offset=0;loadList();});
$("clear-filters").addEventListener("click",()=>{$("from").value=$("to").value=$("query").value="";navigate("all");});
$("toggle-nav").addEventListener("click",()=>{prefs.collapsed=document.querySelector(".layout").classList.toggle("collapsed");savePrefs();});
document.querySelector(".layout").classList.toggle("collapsed",!!prefs.collapsed);
$("capture-section").open=true;
$("capture-section").addEventListener("toggle",()=>{prefs.captureOpen=$("capture-section").open;savePrefs();});
$("backup").addEventListener("click",async()=>{
  $("backup").disabled=true;
  try {
    const blob=await request("api/backup",{},true), url=URL.createObjectURL(blob);
    element("a",undefined,{href:url,download:"Patent-Notes-"+new Date().toISOString().slice(0,10)+".zip"}).click();
    setTimeout(()=>URL.revokeObjectURL(url),60000);
  }catch(failure){toast(failure.message);}
  finally{$("backup").disabled=false;}
});
window.addEventListener("pagehide",()=>{quickComposer?.flush();activeComposer?.flush();});
init();
