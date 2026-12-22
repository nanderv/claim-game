/**
 * Multiple selects as tags with a searchable dropdown (game.forms.TagSelectMultiple).
 *
 * The select stays in the form, hidden, and holds the value: picking an option or removing a tag only flips
 * its options. Every widget includes this script, so it enhances each select once and does nothing on later runs.
 * A script that adds selects later (route-point-lists.js) calls window.enhanceTagSelects().
 */
(() => {
    function enhanceAll() {
        for (const wrapper of document.querySelectorAll("[data-tag-select]:not([data-enhanced])")) {
            wrapper.dataset.enhanced = "";
            enhance(wrapper, wrapper.querySelector("select"));
        }
    }
    window.enhanceTagSelects = enhanceAll;
    enhanceAll();

    function enhance(wrapper, select) {
        const dropdown = element("div", "dropdown w-full");
        const box = element("label", "input w-full h-auto min-h-10 flex-wrap gap-1 py-1 cursor-text");
        const tags = element("span", "contents");
        const search = element("input", "flex-1 w-24 min-w-24 h-7");
        search.type = "text";
        search.placeholder = "Search…";
        search.autocomplete = "off";
        search.setAttribute("aria-label", select.labels[0]?.textContent.trim() || "Search");
        // The label points at the select; let it point at the search instead, which is what shows.
        if (select.id) {
            search.id = `${select.id}_search`;
            for (const label of select.labels) label.htmlFor = search.id;
        }
        if (select.getAttribute("aria-invalid")) box.setAttribute("aria-invalid", select.getAttribute("aria-invalid"));
        const menu = element("ul", "dropdown-content menu menu-sm bg-base-100 rounded-box shadow z-10 mt-1 w-full max-h-60 overflow-y-auto flex-nowrap");

        box.append(tags, search);
        dropdown.append(box, menu);
        select.hidden = true;
        wrapper.append(dropdown);

        const options = () => Array.from(select.options);

        function render() {
            tags.replaceChildren(...options().filter(o => o.selected).map(tag));
            const query = search.value.trim().toLowerCase();
            const left = options().filter(o => !o.selected && o.text.toLowerCase().includes(query));
            menu.replaceChildren(...(left.length ? left.map(item) : [empty()]));
        }

        function tag(option) {
            const badge = element("span", "badge badge-neutral gap-1");
            badge.append(option.text);
            const remove = element("button", "cursor-pointer opacity-70 hover:opacity-100");
            remove.type = "button";
            remove.textContent = "✕";
            remove.setAttribute("aria-label", `Remove ${option.text}`);
            remove.addEventListener("click", () => toggle(option, false));
            badge.append(remove);
            return badge;
        }

        function item(option) {
            const li = element("li");
            const button = element("button");
            button.type = "button";
            button.textContent = option.text;
            // Keep the focus in the search while picking, so the dropdown stays open.
            button.addEventListener("mousedown", event => event.preventDefault());
            button.addEventListener("click", () => toggle(option, true));
            li.append(button);
            return li;
        }

        function empty() {
            const li = element("li", "menu-disabled");
            li.append(element("span", "", options().length ? "Nothing more to pick" : "Nothing to pick"));
            return li;
        }

        function toggle(option, selected) {
            option.selected = selected;
            select.dispatchEvent(new Event("change", {bubbles: true}));
            search.value = "";
            render();
            search.focus();
        }

        search.addEventListener("input", render);
        // Other scripts may flip options too, e.g. the map-based editor (route-point-map.js).
        select.addEventListener("change", render);
        search.addEventListener("keydown", event => {
            if (event.key === "Enter") {
                // Enter picks the first match rather than submitting the form.
                event.preventDefault();
                const first = options().find(o => !o.selected && o.text.toLowerCase().includes(search.value.trim().toLowerCase()));
                if (first) toggle(first, true);
            } else if (event.key === "Backspace" && !search.value) {
                const last = options().filter(o => o.selected).at(-1);
                if (last) toggle(last, false);
            } else if (event.key === "Escape") {
                search.blur();
            }
        });
        render();
    }

    function element(name, className = "", text = "") {
        const node = document.createElement(name);
        if (className) node.className = className;
        if (text) node.textContent = text;
        return node;
    }
})();
