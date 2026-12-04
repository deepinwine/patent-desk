"use strict";
const readingApp = document.querySelector(".reading-panel");
const readingAccount = document.body.dataset.account || "local";
const readingKey = "patent-desk." + readingAccount + ".reading";
function rememberReading(key, value) {
    try { localStorage.setItem(readingKey + key, value); } catch {}
}
function recallReading(key) {
    try { return localStorage.getItem(readingKey + key); } catch { return null; }
}
for (const link of document.querySelectorAll("[data-reading-mode]")) {
    link.addEventListener("click", async event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const session = document.querySelector('input[name="_session"]')?.value;
        if (!session) return;
        event.preventDefault();
        try {
            const csrf = document.querySelector('input[name="_csrf"]')?.value || '';
            await fetch("/reading/preference", {method:"POST",body:new URLSearchParams({_session:session,_csrf:csrf,display:link.dataset.readingMode})});
        } finally {
            location.assign(link.href);
        }
    });
}
if (readingApp) {
    const selection = document.getElementById("reading-selection");
    if (selection) {
        const all = document.getElementById("reading-select-all");
        const choices = [...readingApp.querySelectorAll('input[name="case_ids"]')].filter(choice => !choice.disabled);
        const count = document.getElementById("reading-selected-count");
        const actions = selection.querySelectorAll("[data-reading-selected]");
        const update = () => {
            const checked = choices.filter(choice => choice.checked).length;
            all.checked = checked === choices.length;
            all.indeterminate = checked > 0 && checked < choices.length;
            count.textContent = "已选 " + checked + " 件";
            for (const action of actions) action.disabled = !checked;
        };
        all.addEventListener("change", () => {
            for (const choice of choices) choice.checked = all.checked;
            update();
        });
        for (const choice of choices) choice.addEventListener("change", update);
        update();
    }
    const density = document.getElementById("reading-density");
    const width = document.getElementById("reading-width");
    const lines = document.getElementById("reading-lines");
    const images = document.getElementById("reading-images");
    if (density && width && images) {
        const apply = () => {
            readingApp.dataset.density = density.value;
            readingApp.style.setProperty("--reading-width", width.value + "%");
            const count = Math.min(20,Math.max(2,Number(lines.value)||5));
            readingApp.style.setProperty("--reading-lines", count);
            readingApp.classList.toggle("reading-no-images", !images.checked);
            rememberReading(".density",density.value);
            rememberReading(".width",width.value);
            rememberReading(".lines",count);
            rememberReading(".images",images.checked?"1":"0");
        };
        density.value=recallReading(".density")||"standard";
        width.value=recallReading(".width")||"27";
        lines.value=recallReading(".lines")||"5";
        images.checked=recallReading(".images")!=="0";
        for(const control of [density,width,images,lines]) control.addEventListener("input",apply);
        apply();
    }
    for (const control of readingApp.querySelectorAll("[data-reading-field-toggle]")) {
        const field=control.dataset.readingFieldToggle;
        const setting=".field."+field;
        const apply=()=>{
            for (const node of readingApp.querySelectorAll('[data-reading-field="'+field+'"]')) node.hidden=!control.checked;
            rememberReading(setting,control.checked?"1":"0");
        };
        control.checked=recallReading(setting)!=="0";
        control.addEventListener("change",apply);
        apply();
    }
    const expand = (button, open) => {
        const claim=button.parentElement.querySelector(".reading-claim");
        claim.classList.toggle("expanded",open);
        claim.classList.toggle("closed",!open);
        button.textContent=open?"收起":"展开";
    };
    const buttons=[...readingApp.querySelectorAll("[data-reading-expand]")];
    for(const button of buttons) button.addEventListener("click",()=>expand(button,!button.parentElement.querySelector(".reading-claim").classList.contains("expanded")));
    for(const action of readingApp.querySelectorAll("[data-reading-all]")) action.addEventListener("click",()=>buttons.forEach(button=>expand(button,action.dataset.readingAll==="open")));
    for(const copy of readingApp.querySelectorAll("[data-reading-copy]")) copy.addEventListener("click",async()=>{
        await navigator.clipboard.writeText(copy.parentElement.querySelector(".reading-claim").textContent);
        copy.textContent="已复制";
    });
    const editor=document.getElementById("reading-edit");
    if(editor){
        let dirty=false;
        editor.addEventListener("input",()=>{dirty=true;});
        editor.addEventListener("submit",()=>{dirty=false;});
        addEventListener("beforeunload",event=>{if(dirty){event.preventDefault();event.returnValue="";}});
        const toolbar=readingApp.querySelector(".reading-toolbar");
        const cancel=toolbar.querySelector('a:not([data-reading-mode])');
        cancel?.addEventListener("click",()=>{dirty=false;});
    }
}
