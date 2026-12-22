// Bounty drop forms (admin and setup pages): while "Repeat of" names a drop, show that drop's rules
// (from the option's data-rules) in the rule fields, read-only. A repeat runs
// with the rules of the drop it repeats, so its own rule fields do not count.
"use strict";
(function () {
    const RULE_FIELDS = ["max_bounties", "max_open_per_big_zone", "max_new_per_big_zone", "reward", "double_open", "add_claimed",
        "categories"];

    function setUp() {
        const select = document.getElementById("id_repeat_of");
        if (!select) return;
        // The reward's dropdowns (reward-builder.js) must be there before they can be locked.
        window.enhanceRewardBuilders?.();
        // The reward is JSON in a hidden input, shown by its builder.
        const builderOf = (input) => input.closest("[data-reward-builder]")?.builder;
        const setReward = (input, json, disabled) => {
            input.value = json;
            const builder = builderOf(input);
            if (!builder) return;
            builder.setValue(JSON.parse(json || "[]"));
            builder.setDisabled(disabled);
        };
        const inputs = RULE_FIELDS.map(name => document.getElementById("id_" + name)).filter(Boolean);
        // What the user typed for a new drop, restored when they switch back.
        const own = new Map(inputs.map(input => [input, input.type === "checkbox" ? input.checked : input.value]));

        function sync() {
            const option = select.selectedOptions[0];
            const rules = option && option.value && option.dataset.rules ? JSON.parse(option.dataset.rules) : null;
            for (const input of inputs) {
                const name = input.id.slice("id_".length);
                if (rules) {
                    if (!input.disabled) own.set(input, input.type === "checkbox" ? input.checked : input.value);
                    if (input.type === "checkbox") input.checked = Boolean(rules[name]);
                    else if (name === "reward") setReward(input, JSON.stringify(rules[name] ?? []), true);
                    else if (Array.isArray(rules[name])) input.value = rules[name].join(", ");
                    else input.value = rules[name] === null ? "" : rules[name];
                    input.disabled = true;
                    input.title = "From the drop this one repeats";
                    if (input.type !== "checkbox") input.style.opacity = "0.5";
                    input.style.cursor = "not-allowed";
                } else if (input.disabled) {
                    if (input.type === "checkbox") input.checked = own.get(input);
                    else if (input.id === "id_reward") setReward(input, own.get(input), false);
                    else input.value = own.get(input);
                    input.disabled = false;
                    input.title = "";
                    input.style.opacity = "";
                    input.style.cursor = "";
                }
            }
        }

        select.addEventListener("change", sync);
        sync();
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setUp);
    else setUp();
})();
