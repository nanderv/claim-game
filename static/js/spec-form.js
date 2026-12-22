/**
 * The setup form of a goal or quest (game/spec_forms.py): when another spec is picked (data-spec-select),
 * show its description (data-spec) and only the fields it takes (data-specs, the keys of the specs that do).
 * The page shows the right ones already; this keeps them right as the choice changes.
 */
(() => {
    for (const select of document.querySelectorAll("select[data-spec-select]:not([data-enhanced])")) {
        select.dataset.enhanced = "";
        const show = () => {
            for (const element of select.form.querySelectorAll("[data-spec]")) {
                element.hidden = element.dataset.spec !== select.value;
            }
            for (const element of select.form.querySelectorAll("[data-specs]")) {
                element.hidden = !element.dataset.specs.split(" ").includes(select.value);
            }
        };
        select.addEventListener("change", show);
        show();
    }
})();
