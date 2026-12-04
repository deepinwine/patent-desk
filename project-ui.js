"use strict";
const account = document.body.dataset.account || "local";
for (const form of document.querySelectorAll(".project-activity-form")) {
    const editor = form.elements.body;
    const upload = form.elements.file;
    if (!form.elements.entry.value) {
        const key = "patent-desk." + account + ".project-draft." + form.dataset.project + "." + form.dataset.kind;
        try {
            editor.value = localStorage.getItem(key) || "";
            editor.addEventListener("input", () => localStorage.setItem(key, editor.value));
            form.addEventListener("submit", async event => {
                event.preventDefault();
                const button = form.querySelector("button");
                button.disabled = true;
                try {
                    const response = await fetch(form.action, {method:"POST", body:new FormData(form)});
                    if (!response.ok || !response.redirected) throw Error("保存失败，草稿仍保留。");
                    localStorage.removeItem(key);
                    location.assign(response.url);
                } catch (error) {
                    const status = form.querySelector(".project-save-error") || document.createElement("p");
                    status.className = "project-save-error overdue";
                    status.textContent = error.message;
                    form.append(status);
                } finally {
                    button.disabled = false;
                }
            });
        } catch {
            // Browser storage may be disabled.
        }
    }
    function attach(files) {
        if (!files.length) return;
        const selected = new DataTransfer();
        for (const file of [...upload.files, ...files]) selected.items.add(file);
        upload.files = selected.files;
    }
    editor.addEventListener("paste", event => {
        if (event.clipboardData.files.length) attach(event.clipboardData.files);
    });
    form.addEventListener("dragover", event => {
        if (event.dataTransfer.types.includes("Files")) event.preventDefault();
    });
    form.addEventListener("drop", event => {
        if (event.dataTransfer.files.length) {
            event.preventDefault();
            attach(event.dataTransfer.files);
        }
    });
    editor.addEventListener("keydown", event => {
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
            event.preventDefault();
            form.requestSubmit();
        }
    });
}
for (const handle of document.querySelectorAll("[data-project-drag]")) {
    handle.addEventListener("dragstart", event => {
        event.dataTransfer.setData("application/x-project-id", handle.dataset.projectDrag);
        event.dataTransfer.effectAllowed = "move";
    });
}
for (const card of document.querySelectorAll("[data-project-card]")) {
    card.addEventListener("dragover", event => {
        if (event.dataTransfer.types.includes("application/x-project-id")) {
            event.preventDefault();
            card.classList.add("project-drop-target");
        }
    });
    card.addEventListener("dragleave", () => card.classList.remove("project-drop-target"));
    card.addEventListener("drop", async event => {
        card.classList.remove("project-drop-target");
        const id = event.dataTransfer.getData("application/x-project-id");
        if (!id || id === card.dataset.projectCard) return;
        event.preventDefault();
        const token = document.querySelector('input[name="_session"]')?.value;
        const csrf = document.querySelector('input[name="_csrf"]')?.value || '';
        const body = new URLSearchParams({_session:token,_csrf:csrf,operation:"order",project_id:id,where:"before",value:card.dataset.projectCard});
        const response = await fetch("/personal-projects/action",{method:"POST",body});
        if (response.ok && response.redirected) location.reload();
    });
}
const batch = document.getElementById("project-batch");
if (batch) {
    const options = [...batch.elements.value.options].slice(1);
    const priority = options.slice(Number(batch.dataset.statusCount));
    const status = options.slice(0, Number(batch.dataset.statusCount));
    const refresh = () => {
        batch.elements.value.replaceChildren(new Option("请选择值",""), ...(batch.elements.field.value === "priority" ? priority : status));
    };
    batch.elements.field.addEventListener("change",refresh);
    refresh();
}
