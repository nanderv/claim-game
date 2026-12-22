/*
 * The setup page for a game's challenges (game/setup_views.py, "Edit challenges"
 * on the game's setup page): a list of every challenge, and a map with a pin
 * for those that have a location. The location is optional.
 *
 * - "Add a challenge" (the list) adds one without a location; clicking the map
 *   offers to add one there, or to pin a challenge from the list that has no
 *   location yet to that spot.
 * - "Place on map" (the list) pins a challenge without a location: click the map
 *   where it goes. Drag a pin to move it; "Remove pin" takes it off the map but
 *   keeps it on the list.
 * - Edit or delete from the list or the pin's popup.
 *
 * Every change is saved right away. Challenges that have dropped in the game can
 * still be edited, moved and unpinned but not deleted; won ones are drawn grey.
 * When the game has a Google Sheet (challenges/sheets.py), changes are saved
 * to it too, and "Sync now" brings in the sheet's changes. When the sheet leads
 * (`config.canEdit` false), nothing can be changed here: challenges only load from it.
 */
"use strict";

const CHALLENGE_STATUS_TEXT = {
    waiting: "Not dropped yet",
    open: "Dropped: open in the game now",
    won: "Won by a team",
    closed: "Closed by the helpdesk",
};

function challengeStatusText({status, timed_out: timedOut}) {
    return status === "closed" && timedOut ? "Closed: its time ran out" : CHALLENGE_STATUS_TEXT[status] ?? "";
}

class ChallengeEditor {
    constructor(mapView, config) {
        this.map = mapView;
        this.config = config;
        this.challenges = new Map(); // id -> {data, marker (null without a location)}
        this.placing = null; // id of the challenge the next map click pins, or null
        for (const challenge of config.challenges) {
            this.challenges.set(challenge.id, {data: challenge, marker: null});
            this.syncMarker(challenge.id);
        }
        this.panel = this.makePanel();
        this.map.addPanel(this.panel, "topright");
        this.renderPanel();
        // Zones and route points open their own popups and keep the click from
        // the map: here every click on the base map adds or pins a challenge.
        this.map.leaflet.eachLayer((layer) => {
            if (this.map.challengeLayer.hasLayer(layer)) return;
            layer.unbindPopup?.();
            layer.off?.("click");
        });
        if (config.canEdit) this.map.leaflet.on("click", (event) => {
            // A panel button that re-rendered the panel is detached by now, and Leaflet
            // then no longer sees it was in the panel: not a click on the map.
            if (event.originalEvent?.target?.isConnected === false) return;
            this.mapClicked(event.latlng);
        });
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && this.placing !== null) this.stopPlacing();
        });
        const pinned = this.pinned();
        if (this.map.routePoints.size === 0 && pinned.length > 0) {
            this.map.leaflet.fitBounds(pinned.map((data) => [data.latitude, data.longitude]),
                {padding: [40, 40], maxZoom: PLACE_ZOOM});
        }
    }

    pinned() {
        return [...this.challenges.values()].map(({data}) => data).filter(hasLocation);
    }

    unpinned() {
        return [...this.challenges.values()].map(({data}) => data).filter((data) => !hasLocation(data));
    }

    makePanel() {
        const panel = document.createElement("div");
        panel.className = "card bg-base-100 shadow p-3 text-sm w-80 max-w-[calc(100vw-5rem)] max-h-[75vh]"
            + " overflow-y-auto flex flex-col gap-1";
        return panel;
    }

    renderPanel() {
        const back = textElement("a", `← ${this.config.gameName}`);
        back.href = this.config.backUrl;
        back.className = "link";
        const title = textElement("strong", "Challenges");
        const all = [...this.challenges.values()].map(({data}) => data);
        const dropped = all.filter((data) => data.status !== "waiting").length;
        const pinned = all.filter(hasLocation).length;
        const summary = textElement("p", all.length === 0 ? "None yet."
            : `${all.length} challenge${all.length === 1 ? "" : "s"}, ${pinned} on the map`
              + `${dropped ? `, ${dropped} dropped` : ""}.`);
        const help = textElement("p", this.config.canEdit
            ? "The location is optional. Click the map to add a challenge there or pin one from the list;"
              + " drag a pin to move it."
            : "The Google Sheet leads: change the challenges there, then “Sync now”.");
        help.className = "opacity-70";
        this.panel.replaceChildren(back, title, summary, help);
        this.panel.append(this.sheetBox());
        if (this.config.canEdit) {
            const add = editorButton("Add a challenge", () => this.edit(null), "btn-primary btn-sm");
            add.title = "Add a challenge without a location; you can pin it to the map later";
            this.panel.append(add);
        }

        if (this.placing !== null) {
            const data = this.challenges.get(this.placing)?.data;
            const banner = document.createElement("div");
            banner.className = "alert alert-info py-2 mt-1 flex items-center gap-2";
            const text = textElement("span", `Click the map where “${data?.name ?? ""}” goes.`);
            text.className = "flex-1";
            banner.append(text, editorButton("Cancel", () => this.stopPlacing()));
            this.panel.append(banner);
        }

        const list = document.createElement("ul");
        list.className = "divide-y divide-base-300 mt-1";
        const sorted = all.sort(byChallengeId);
        for (const data of sorted) list.append(this.row(data));
        this.panel.append(list);
    }

    /**
     * The Google Sheet the challenges sync with (challenges/sheets.py). Without one: how to
     * share a sheet with the server's service account, and a field for its link. With one: a link
     * to it, "Sync now" (brings in the sheet's edits) and "Unlink". Each button posts a form and
     * comes back to this page.
     */
    sheetBox() {
        const {email, url, syncedAt, linkUrl, syncUrl, unlinkUrl} = this.config.sheet;
        const box = document.createElement("div");
        box.className = "alert py-2 my-1 flex flex-col items-stretch gap-1";
        if (!url && !this.config.sheet.configured) {
            const off = textElement("p", "Syncing with a Google Sheet is off on this server: set GOOGLE_SERVICE_ACCOUNT_B64 in its .env and redeploy.");
            off.className = "opacity-70";
            box.append(off);
            return box;
        }
        if (!url) {
            const text = document.createElement("p");
            const address = textElement("code", email);
            address.className = "select-all break-all";
            text.append("Share your Google Sheet with ", address,
                " (as Editor), and link it by copying the sheet's URL here after that.");
            const form = this.sheetForm(linkUrl);
            form.className = "flex gap-1";
            const input = editorInput("url", "");
            input.name = "url";
            input.required = true;
            input.placeholder = "https://docs.google.com/spreadsheets/d/…";
            input.className = "input input-xs flex-1 min-w-0";
            input.setAttribute("aria-label", "Google Sheet URL");
            const modes = document.createElement("div");
            modes.className = "flex flex-col gap-1";
            for (const [index, {value, label}] of this.config.sheet.modes.entries()) {
                const option = document.createElement("label");
                option.className = "flex items-start gap-2 cursor-pointer";
                const radio = document.createElement("input");
                radio.type = "radio";
                radio.name = "mode";
                radio.value = value;
                radio.checked = index === 0;
                radio.className = "radio radio-xs mt-0.5";
                radio.setAttribute("form", "challenge-sheet-link");
                option.append(radio, textElement("span", label));
                modes.append(option);
            }
            form.id = "challenge-sheet-link";
            form.append(input, this.sheetButton("Link sheet", "btn-primary"));
            box.append(text, modes, form);
            return box;
        }
        const text = document.createElement("p");
        const link = textElement("a", "Open the Google Sheet");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener";
        link.className = "link font-semibold";
        const when = syncedAt
            ? ` Synced ${new Date(syncedAt).toLocaleString([], {dateStyle: "short", timeStyle: "short"})}.` : "";
        const how = this.config.canEdit ? "Edits here go to the sheet too." : "The sheet leads: edit there.";
        text.append(link, `${when} ${how}`);
        const buttons = document.createElement("div");
        buttons.className = "flex flex-wrap gap-1";
        const sync = this.sheetForm(syncUrl);
        const syncButton = this.sheetButton("Sync now", "btn-primary");
        syncButton.title = "Bring in the sheet's edits; challenges whose row is gone are deleted (unless they dropped)";
        sync.append(syncButton);
        const unlink = this.sheetForm(unlinkUrl);
        unlink.append(this.sheetButton("Unlink"));
        unlink.addEventListener("submit", async (event) => {
            event.preventDefault();
            const yes = await askConfirm("The challenges and the sheet both stay as they are; they just no longer sync.",
                {title: "Unlink the sheet?", confirmLabel: "Unlink"});
            if (yes) unlink.submit();
        });
        buttons.append(sync, unlink);
        box.append(text, buttons);
        return box;
    }

    /** A form that posts to `action` and comes back to this page. */
    sheetForm(action) {
        const form = document.createElement("form");
        form.method = "post";
        form.action = action;
        for (const [name, value] of [["csrfmiddlewaretoken", this.config.csrfToken], ["back", "editor"]]) {
            const input = document.createElement("input");
            input.type = "hidden";
            input.name = name;
            input.value = value;
            form.append(input);
        }
        return form;
    }

    sheetButton(label, kind = "") {
        const button = textElement("button", label);
        button.type = "submit";
        button.className = `btn btn-xs ${kind}`;
        return button;
    }

    row(data) {
        const item = document.createElement("li");
        item.className = "py-2 flex flex-col gap-1";
        if (data.id === this.placing) item.classList.add("bg-base-200", "-mx-1", "px-1", "rounded");

        const top = document.createElement("div");
        top.className = "flex items-start justify-between gap-2";
        const name = textElement("span", challengeLabel(data));
        name.className = `font-semibold min-w-0 break-words${["won", "closed"].includes(data.status) ? " opacity-60" : ""}`;
        const where = textElement("span", hasLocation(data) ? "📍 On the map" : "No location");
        where.className = `badge badge-sm shrink-0 ${hasLocation(data) ? "badge-primary badge-outline" : "badge-ghost"}`;
        top.append(name, where);

        // The setup map shows the formula in full (quests by name).
        // A variable challenge's reward is set by the helpdesk when awarding it (challenges/play.py).
        const reward = data.type === "variable"
            ? `set by the helpdesk${data.reward_text ? ` (${data.reward_text})` : ""}` : data.reward_formula;
        const kind = data.type === "variable" ? "Variable" : "";
        const details = textElement("p", `${kind ? `${kind} · ` : ""}${reward ? `Reward: ${reward}` : "No reward"}`
            + `${data.time_limit ? ` · ⏱ ${timeLimitText(data.time_limit)}` : ""} · ${challengeStatusText(data)}`);
        details.className = "opacity-70";

        const buttons = document.createElement("div");
        buttons.className = "flex flex-wrap gap-1";
        if (hasLocation(data)) buttons.append(editorButton("Show", () => this.show(data.id)));
        if (this.config.canEdit) {
            if (hasLocation(data)) {
                buttons.append(editorButton("Remove pin", () => this.unpin(data.id)));
            } else {
                buttons.append(editorButton(data.id === this.placing ? "Placing…" : "Place on map",
                    () => this.startPlacing(data.id), "btn-primary btn-outline"));
            }
            buttons.append(editorButton("Edit", () => this.edit(data.id)));
            if (data.status === "waiting") buttons.append(editorButton("Delete", () => this.remove(data.id), "btn-error btn-outline"));
        }
        item.append(top, details, buttons);
        return item;
    }

    /** Add, move or remove the challenge's pin to match its data. */
    syncMarker(id) {
        const entry = this.challenges.get(id);
        const {data} = entry;
        if (!hasLocation(data)) {
            if (entry.marker) this.map.challengeLayer.removeLayer(entry.marker);
            entry.marker = null;
            return;
        }
        if (!entry.marker) {
            entry.marker = L.marker([data.latitude, data.longitude], {draggable: this.config.canEdit})
                .addTo(this.map.challengeLayer);
            entry.marker.on("dragend", () => {
                const {lat, lng} = entry.marker.getLatLng();
                const current = this.challenges.get(id).data;
                this.save({...current, latitude: lat, longitude: lng}, id);
            });
        }
        const {marker} = entry;
        marker.setLatLng([data.latitude, data.longitude]);
        marker.setIcon(challengeIcon({faded: ["won", "closed"].includes(data.status), marker: data.marker}));
        marker.options.title = data.name;
        const actions = document.createElement("div");
        actions.className = "mt-2 flex flex-col gap-1";
        const status = textElement("p", challengeStatusText(data));
        status.className = "opacity-70";
        actions.append(status);
        if (this.config.canEdit) {
            const buttons = document.createElement("div");
            buttons.className = "flex flex-wrap gap-1";
            buttons.append(editorButton("Edit", () => this.edit(id), "btn-primary"));
            buttons.append(editorButton("Remove pin", () => this.unpin(id)));
            if (data.status === "waiting") buttons.append(editorButton("Delete", () => this.remove(id), "btn-error btn-outline"));
            actions.append(buttons);
        }
        setPopup(marker, challengePopup(data, actions));
    }

    typeLabel(value) {
        return this.config.types.find((type) => type.value === value)?.label ?? value;
    }

    show(id) {
        const {data, marker} = this.challenges.get(id);
        if (!marker) return;
        const zoom = Math.max(this.map.leaflet.getZoom(), PLACE_ZOOM);
        this.map.leaflet.setView([data.latitude, data.longitude], zoom);
        marker.openPopup();
    }

    startPlacing(id) {
        this.map.leaflet.closePopup();
        this.placing = id;
        this.map.leaflet.getContainer().style.cursor = "crosshair";
        this.renderPanel();
    }

    stopPlacing() {
        this.placing = null;
        this.map.leaflet.getContainer().style.cursor = "";
        this.renderPanel();
    }

    mapClicked(latlng) {
        if (this.placing !== null) {
            const id = this.placing;
            this.stopPlacing();
            this.pin(id, latlng);
            return;
        }
        this.offerAdd(latlng);
    }

    /** A popup where the map was clicked: add a new challenge there, or pin one from the list there. */
    offerAdd(latlng) {
        const content = document.createElement("div");
        content.className = "flex flex-col gap-1";
        content.append(editorButton("Add a new challenge here", () => {
            this.map.leaflet.closePopup();
            this.edit(null, {latitude: latlng.lat, longitude: latlng.lng});
        }, "btn-primary"));
        const unpinned = this.unpinned().sort(byChallengeId);
        if (unpinned.length > 0) {
            const label = textElement("p", "Or put one without a location here:");
            label.className = "mt-1 opacity-70";
            const choices = document.createElement("div");
            choices.className = "flex flex-col gap-1 max-h-48 overflow-y-auto";
            for (const data of unpinned) {
                const choice = editorButton(`⚑ ${challengeLabel(data)}`, () => {
                    this.map.leaflet.closePopup();
                    this.pin(data.id, latlng);
                }, "btn-outline justify-start");
                choices.append(choice);
            }
            content.append(label, choices);
        }
        L.popup().setLatLng(latlng).setContent(content).openOn(this.map.leaflet);
    }

    async pin(id, latlng) {
        const data = this.challenges.get(id).data;
        const saved = await this.save({...data, latitude: latlng.lat, longitude: latlng.lng}, id);
        if (saved) this.challenges.get(id).marker?.openPopup();
    }

    /** Take a challenge off the map; it stays on the list. */
    async unpin(id) {
        this.map.leaflet.closePopup();
        const data = this.challenges.get(id).data;
        await this.save({...data, latitude: null, longitude: null}, id);
    }

    /** Open the challenge form: for challenge `id`, or a new one at `place` (null: no location). */
    async edit(id, place = null, values = null) {
        this.map.leaflet.closePopup();
        const current = values ?? (id === null
            ? {name: "", type: "standard", description: "", reward: [], reward_text: "", auto_approve: false, time_limit: null}
            : this.challenges.get(id).data);
        const type = editorSelect(this.config.types, current.type);
        const name = editorInput("text", current.name);
        name.maxLength = 200;
        name.required = true;
        const description = document.createElement("textarea");
        description.className = "textarea w-full";
        description.rows = 3;
        description.value = current.description;
        // The reward as dropdowns (reward-builder.js); its value is the formula (game/rewards.py).
        const rewardBox = document.createElement("div");
        const reward = new RewardBuilder(rewardBox, this.config.rewards, current.reward ?? []);
        const text = editorInput("text", current.reward_text);
        text.maxLength = 200;
        text.placeholder = "e.g. 1 coin per photo (optional)";
        // Approve a report at once when the team was near (challenges/reports.py).
        const autoApprove = document.createElement("input");
        autoApprove.type = "checkbox";
        autoApprove.className = "checkbox checkbox-sm";
        autoApprove.checked = current.auto_approve ?? false;
        const autoApproveField = document.createElement("label");
        autoApproveField.className = "flex items-start gap-2";
        const autoApproveText = document.createElement("span");
        autoApproveText.className = "text-sm";
        const autoApproveHint = textElement("span", "A team's report is approved at once when its GPS was near the "
            + `challenge (within ${this.config.autoApproveDistance} m, a game setting). For challenges that are easy `
            + "once a team is at the spot. Only with a location and a reward formula.");
        autoApproveHint.className = "block text-xs opacity-70";
        autoApproveText.append("Auto-approve nearby", autoApproveHint);
        autoApproveField.append(autoApprove, autoApproveText);
        // It closes by itself this long after it dropped (challenges/time_limits.py).
        const timeLimit = editorInput("number", current.time_limit ?? "");
        timeLimit.min = "1";
        timeLimit.max = String(this.config.maxTimeLimit);
        timeLimit.step = "1";
        timeLimit.placeholder = "No limit";
        const timeLimitField = dialogField("Time limit (minutes)", timeLimit);
        const timeLimitHint = textElement("p", "It closes by itself this long after it dropped. Empty: no limit.");
        timeLimitHint.className = "text-xs opacity-70";
        timeLimitField.append(timeLimitHint);
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const descriptionField = document.createElement("label");
        descriptionField.className = "flex flex-col gap-1";
        const descriptionLabel = textElement("span", "Description");
        descriptionLabel.className = "text-sm";
        descriptionField.append(descriptionLabel, description);
        const typeField = dialogField("Type", type);
        type.classList.remove("input");
        // Standard: a reward formula. Variable: the helpdesk sets the reward when awarding it, and a
        // note says what it depends on (challenges/models.py).
        const formulaField = rewardField(rewardBox);
        const noteField = dialogField("What the reward depends on", text);
        const noteHint = textElement("p", "The helpdesk sets the reward when it awards the challenge.");
        noteHint.className = "text-xs opacity-70";
        noteField.append(noteHint);
        const showType = () => {
            const variable = type.value === "variable";
            formulaField.classList.toggle("hidden", variable);
            noteField.classList.toggle("hidden", !variable);
            autoApproveField.classList.toggle("hidden", variable);
        };
        type.addEventListener("change", showType);
        showType();
        const body = [dialogField("Name", name), typeField, descriptionField, formulaField, noteField, timeLimitField,
            autoApproveField];
        if (id === null && place === null) {
            const note = textElement("p", "No location: it goes on the list. Pin it to the map later with “Place on map”.");
            note.className = "text-sm opacity-70";
            body.push(note);
        }
        body.push(error);

        const answer = await openDialog({
            title: id === null ? "New challenge" : `Edit “${current.name}”`,
            body,
            actions: [
                {label: "Cancel", value: () => null},
                {
                    label: "Save", primary: true, value: () => {
                        if (!name.value.trim()) return fail(error, "Give the challenge a name.");
                        if (!timeLimit.checkValidity()) {
                            return fail(error, "Give the time limit in whole minutes, up to a week, or leave it empty.");
                        }
                        return {
                            time_limit: timeLimit.value === "" ? null : Number(timeLimit.value),
                            name: name.value.trim(), type: type.value,
                            description: description.value.trim(),
                            reward: type.value === "variable" ? [] : reward.value(),
                            reward_text: type.value === "variable" ? text.value.trim() : "",
                            auto_approve: type.value !== "variable" && autoApprove.checked,
                        };
                    },
                },
            ],
        });
        if (!answer) return;
        const where = id === null ? (place ?? {latitude: null, longitude: null}) : this.challenges.get(id).data;
        const saved = await this.save({...answer, latitude: where.latitude, longitude: where.longitude}, id);
        if (saved === null) {
            this.edit(id, place, answer); // show the form again, as typed
        } else if (id === null) {
            this.challenges.get(saved.id).marker?.openPopup();
        }
    }

    /** Save a challenge (new when `id` is null). Resolves the saved challenge, or null when it failed. */
    async save(values, id) {
        const url = id === null ? `${this.config.baseUrl}new` : `${this.config.baseUrl}${id}/`;
        const body = new URLSearchParams({
            name: values.name, type: values.type, description: values.description,
            latitude: values.latitude ?? "", longitude: values.longitude ?? "",
            reward: JSON.stringify(values.reward ?? []), reward_text: values.reward_text,
            time_limit: values.time_limit ?? "",
            ...(values.auto_approve ? {auto_approve: "on"} : {}),
        });
        const result = await this.post(url, body);
        if (!result) {
            if (id !== null) this.syncMarker(id); // e.g. put a dragged pin back
            return null;
        }
        const challenge = result.challenge;
        const entry = this.challenges.get(challenge.id);
        if (entry) {
            entry.data = challenge;
        } else {
            this.challenges.set(challenge.id, {data: challenge, marker: null});
        }
        this.syncMarker(challenge.id);
        this.renderPanel();
        return challenge;
    }

    async remove(id) {
        const {data, marker} = this.challenges.get(id);
        const yes = await askConfirm(`“${data.name}” is deleted from this game.`, {
            title: "Delete this challenge?", confirmLabel: "Delete",
        });
        if (!yes) return;
        const result = await this.post(`${this.config.baseUrl}${id}/delete`, new URLSearchParams());
        if (!result) return;
        if (marker) this.map.challengeLayer.removeLayer(marker);
        this.challenges.delete(id);
        if (this.placing === id) this.placing = null;
        this.renderPanel();
    }

    /** POST a form; resolves the JSON answer, or null after telling the user what went wrong. */
    async post(url, body) {
        try {
            const response = await fetch(url, {
                method: "POST", body, credentials: "same-origin",
                headers: {"X-CSRFToken": this.config.csrfToken},
            });
            const result = await response.json().catch(() => ({}));
            if (response.ok) return result;
            const errors = result.errors ? Object.values(result.errors).flat().join(" ") : null;
            await showMessage(result.error || errors || `Saving failed (${response.status}).`, "Not saved");
        } catch (error) {
            await showMessage("Could not reach the server. Try again.", "Not saved");
        }
        return null;
    }
}

/** The reward builder under a label, as dialogField puts a field. */
function rewardField(box) {
    const field = document.createElement("div");
    field.className = "flex flex-col gap-1";
    const label = textElement("span", "Reward");
    label.className = "text-sm";
    const hint = textElement("p", "The team gets one option (it picks when there are several), and all of that option.");
    hint.className = "text-xs opacity-70";
    field.append(label, box, hint);
    return field;
}

function hasLocation(data) {
    return data.latitude != null && data.longitude != null;
}

function editorInput(type, value) {
    const input = document.createElement("input");
    input.type = type;
    input.value = value ?? "";
    return input;
}

function editorSelect(options, value) {
    const select = document.createElement("select");
    select.className = "select w-full";
    for (const option of options) {
        const element = textElement("option", option.label);
        element.value = option.value;
        select.append(element);
    }
    select.value = value ?? "";
    return select;
}

function editorButton(label, onClick, kind = "") {
    const element = textElement("button", label);
    element.type = "button";
    element.className = `btn btn-xs ${kind}`;
    element.addEventListener("click", onClick);
    return element;
}

/** Show `message` under a dialog's fields and keep it open. */
function fail(element, message) {
    element.textContent = message;
    element.classList.remove("hidden");
    return undefined;
}
