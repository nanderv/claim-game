/**
 * The photo book's reward tiers (photobook.forms.RewardTiersWidget) as rows: the photo each tier starts at,
 * the photos it covers, and its reward as dropdowns (reward-builder.js). "+ Add a tier" adds one after the
 * last; ✕ removes one. The hidden input keeps the tiers as JSON: [{"from": 1, "reward": [...]}, ...].
 */
"use strict";

(() => {
    function setUp() {
        for (const box of document.querySelectorAll("[data-reward-tiers]:not([data-enhanced])")) {
            box.dataset.enhanced = "";
            enhance(box);
        }
    }

    function enhance(box) {
        const input = box.querySelector("input[type=hidden]");
        const config = JSON.parse(box.dataset.config);
        let tiers;
        try {
            tiers = JSON.parse(input.value || "[]");
        } catch {
            tiers = [];
        }
        if (!Array.isArray(tiers) || tiers.length === 0) tiers = [{from: 1, reward: []}];
        const rows = document.createElement("div");
        rows.className = "flex flex-col gap-3";
        box.append(rows);
        let builders = [];

        function save() {
            input.value = JSON.stringify(tiers.map((tier, i) => ({from: tier.from, reward: builders[i]?.value() ?? tier.reward})));
        }

        function span(index) {
            const first = tiers[index].from;
            const next = tiers[index + 1]?.from;
            if (next === undefined) return `Photo ${first} and on`;
            if (next - 1 <= first) return `Photo ${first}`;
            return `Photos ${first}–${next - 1}, each`;
        }

        function render() {
            // Keep what was built so far before drawing the rows again.
            tiers.forEach((tier, i) => { if (builders[i]) tier.reward = builders[i].value(); });
            builders = [];
            rows.replaceChildren();
            const labels = [];
            tiers.forEach((tier, index) => {
                const row = document.createElement("div");
                row.className = "rounded-box border border-base-300 p-2 flex flex-col gap-2";
                const head = document.createElement("div");
                head.className = "flex items-center gap-2 text-sm";
                const from = document.createElement("input");
                from.type = "number";
                from.min = "1";
                from.className = "input input-sm w-20";
                from.value = tier.from;
                from.disabled = index === 0; // the first tier starts at the first photo
                from.setAttribute("aria-label", "From photo");
                const label = document.createElement("span");
                label.className = "font-semibold flex-1";
                labels.push(label);
                from.addEventListener("input", () => {
                    tier.from = Number(from.value) || tier.from;
                    labels.forEach((l, i) => { l.textContent = span(i); });
                    save();
                });
                head.append("From photo", from, label);
                if (index > 0) {
                    const remove = document.createElement("button");
                    remove.type = "button";
                    remove.className = "btn btn-xs btn-ghost";
                    remove.textContent = "✕";
                    remove.setAttribute("aria-label", "Remove this tier");
                    remove.addEventListener("click", () => {
                        tiers.forEach((t, i) => { if (builders[i]) t.reward = builders[i].value(); });
                        tiers.splice(index, 1);
                        builders = [];
                        render();
                        save();
                    });
                    head.append(remove);
                }
                const holder = document.createElement("div");
                row.append(head, holder);
                rows.append(row);
                builders.push(new window.RewardBuilder(holder, config, tier.reward, save));
            });
            labels.forEach((l, i) => { l.textContent = span(i); });
            const add = document.createElement("button");
            add.type = "button";
            add.className = "btn btn-xs btn-outline self-start";
            add.textContent = "+ Add a tier";
            add.addEventListener("click", () => {
                tiers.forEach((t, i) => { if (builders[i]) t.reward = builders[i].value(); });
                const last = tiers.at(-1);
                tiers.push({from: last.from + 1, reward: []});
                builders = [];
                render();
                save();
            });
            rows.append(add);
        }

        render();
        save();
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setUp);
    else setUp();
})();
