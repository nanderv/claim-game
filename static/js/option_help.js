// Settings with options (game/forms.py DescribedSelect): show what the picked
// option means under the select. data-option-help maps each value to its line.
"use strict";
document.addEventListener("change", (event) => {
    const select = event.target;
    if (!(select instanceof HTMLSelectElement) || !select.dataset.optionHelp) return;
    const line = document.getElementById(`${select.id}_optionhelp`);
    if (line) line.textContent = JSON.parse(select.dataset.optionHelp)[select.value] ?? "";
    // Settings whose help depends on this one (game/forms.py ClaimModeMixin, data-help-by):
    // show the help for the value just picked.
    for (const input of select.form?.querySelectorAll("[data-help-by]") ?? []) {
        const {field, texts} = JSON.parse(input.dataset.helpBy);
        if (field !== select.name || !(select.value in texts)) continue;
        const help = document.getElementById(`${input.id}_helptext`);
        if (help) help.textContent = texts[select.value];
    }
});
