/**
 * Named lists of route points in a quest form (game.spec_forms.RoutePointListsWidget): "Add a list" copies
 * the empty list from the <template> under a new index, and ✕ removes a list. The server reads whichever
 * indexes are posted, so gaps left by removing do not matter.
 */
(() => {
    for (const box of document.querySelectorAll("[data-route-point-lists]:not([data-enhanced])")) {
        box.dataset.enhanced = "";
        const template = box.querySelector("template");
        box.querySelector("[data-add-list]").addEventListener("click", () => {
            const index = Number(box.dataset.next);
            box.dataset.next = index + 1;
            const html = template.innerHTML.replaceAll("__index__", String(index));
            template.insertAdjacentHTML("beforebegin", html);
            window.enhanceTagSelects?.();
            window.enhanceRoutePointMaps?.();
            template.previousElementSibling.querySelector("input")?.focus();
        });
        box.addEventListener("click", (event) => {
            const remove = event.target.closest("[data-remove-list]");
            if (remove) remove.closest("[data-route-point-list]").remove();
        });
    }
})();
