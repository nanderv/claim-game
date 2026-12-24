/*
 * DaisyUI modals in place of the browser's alert, confirm and prompt.
 *
 * Each function opens a <dialog class="modal"> and returns a promise that
 * resolves when it closes. Escape, the backdrop and Cancel close it without an
 * answer. Text is always set as text, never as HTML.
 */
"use strict";

let dialogCount = 0;

/**
 * Open a modal and resolve with the `value()` of the action that closed it,
 * or null when it was dismissed.
 *
 * `actions` are {label, value, primary, kind, ref}. `kind` is a button class for one that is not primary. `value` may return undefined to
 * keep the modal open (e.g. when the input is invalid). The primary action also
 * runs on Enter in an input. `ref`, if given, gets the action's button, e.g. to
 * change its label later. `wide` makes it nearly as wide as the screen, e.g. for cards to pick from.
 */
function openDialog({title, body = [], actions, wide = false}) {
    return new Promise((resolve) => {
        const dialog = document.createElement("dialog");
        dialog.className = "modal";
        let result = null;

        const box = document.createElement("form");
        box.className = wide ? "modal-box w-11/12 max-w-5xl" : "modal-box";
        if (title) {
            const heading = textElement("h3", title);
            heading.className = "font-bold text-lg";
            // Screen readers announce the dialog by its title.
            heading.id = `dialog-title-${++dialogCount}`;
            dialog.setAttribute("aria-labelledby", heading.id);
            box.append(heading);
        }
        const content = document.createElement("div");
        content.className = "py-3 flex flex-col gap-3";
        content.append(...body);
        box.append(content);

        const finish = (action) => {
            const value = action.value ? action.value() : true;
            if (value === undefined) return;
            result = value;
            dialog.close();
        };
        const buttons = document.createElement("div");
        buttons.className = "modal-action flex-wrap";
        for (const action of actions) {
            const element = textElement("button", action.label);
            element.type = action.primary ? "submit" : "button";
            element.className = action.primary ? "btn btn-primary" : `btn ${action.kind ?? ""}`.trim();
            if (!action.primary) element.addEventListener("click", () => finish(action));
            action.ref?.(element);
            buttons.append(element);
        }
        box.append(buttons);
        box.addEventListener("submit", (event) => {
            event.preventDefault();
            const primary = actions.find((a) => a.primary);
            if (primary) finish(primary);
        });

        const backdrop = document.createElement("form");
        backdrop.method = "dialog";
        backdrop.className = "modal-backdrop";
        backdrop.append(textElement("button", "close"));

        dialog.append(box, backdrop);
        dialog.addEventListener("close", () => {
            dialog.remove();
            resolve(result);
        });
        document.body.append(dialog);
        dialog.showModal();
        // Focus the first input (else the main button). The modal stays
        // invisible for a moment while DaisyUI fades it in, and invisible
        // elements cannot take focus, so try again until it shows.
        const first = box.querySelector("input") ?? box.querySelector("button[type=submit]");
        const focusFirst = (triesLeft) => {
            first?.focus();
            if (first && document.activeElement !== first && triesLeft > 0 && dialog.open) {
                setTimeout(() => focusFirst(triesLeft - 1), 25);
            }
        };
        focusFirst(10);
    });
}

/** Tell the user something (in place of alert). */
function showMessage(message, title = null) {
    return openDialog({title, body: [textElement("p", message)], actions: [{label: "OK", primary: true}]});
}

/** Ask a yes/no question (in place of confirm). Resolves true or false. */
async function askConfirm(message, {title = null, confirmLabel = "OK"} = {}) {
    const answer = await openDialog({
        title, body: [textElement("p", message)],
        actions: [{label: "Cancel", value: () => null}, {label: confirmLabel, primary: true}],
    });
    return answer === true;
}

/** A labelled input for openDialog's body. */
function dialogField(label, input) {
    const wrapper = document.createElement("label");
    wrapper.className = "flex flex-col gap-1";
    const text = textElement("span", label);
    text.className = "text-sm";
    input.classList.add("input", "w-full");
    wrapper.append(text, input);
    return wrapper;
}

/** A short note that goes away by itself, e.g. "cheaper than expected". */
function showToast(message, {kind = "alert-success", seconds = 5} = {}) {
    let stack = document.getElementById("toast-stack");
    if (!stack) {
        stack = document.createElement("div");
        stack.id = "toast-stack";
        stack.className = "toast toast-top toast-center z-[2000]";
        document.body.append(stack);
    }
    const alert = document.createElement("div");
    alert.className = `alert ${kind}`;
    alert.setAttribute("role", "status");
    alert.append(textElement("span", message));
    stack.append(alert);
    setTimeout(() => alert.remove(), seconds * 1000);
}
