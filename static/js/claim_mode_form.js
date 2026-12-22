// Game forms (admin and setup pages): show only the settings that apply.
// A setting carries data-show-if, a JSON map of other fields to the values
// they need, e.g. {"claim_mode": ["winner_takes_all"], "burn_cost_claimed": ["fixed_fee"]}
// (a checkbox's value is "True" or "False")
// (game/forms.py ClaimModeMixin). Hidden settings are disabled, so the browser
// neither checks them (an empty required field would block the submit without
// a word) nor sends them; the server keeps their stored values, and switching
// back shows what was there.
"use strict";
(function () {
    function setUp() {
        const settings = [...document.querySelectorAll("[data-show-if]")].map((input) => ({
            input,
            // The admin wraps a field in .form-row, the setup pages in a fieldset.
            row: input.closest(".form-row, fieldset") ?? input,
            showIf: Object.entries(JSON.parse(input.dataset.showIf)),
            form: input.form,
        }));
        if (settings.length === 0) return;

        // A field's value; a checkbox counts as "True" or "False", like the
        // yes/no radios of the setup page (RadioNodeList.value is the checked one).
        function valueOf(form, name) {
            const element = form.elements[name];
            if (element?.type === "checkbox") return element.checked ? "True" : "False";
            return element?.value;
        }

        function sync() {
            for (const {input, row, showIf, form} of settings) {
                const shown = showIf.every(([name, values]) => values.includes(valueOf(form, name)));
                row.style.display = shown ? "" : "none";
                input.disabled = !shown;
            }
            // A setup page section whose settings are all hidden goes too, heading and all.
            for (const section of document.querySelectorAll(".settings-section")) {
                const rows = [...section.querySelectorAll("fieldset")];
                section.style.display = rows.length && rows.every((row) => row.style.display === "none") ? "none" : "";
            }
        }

        const forms = new Set(settings.map((s) => s.form));
        for (const form of forms) form.addEventListener("change", sync);
        sync();
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setUp);
    else setUp();
})();
