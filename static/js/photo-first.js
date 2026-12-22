/*
 * PhotoFirst: take a photo first, then say what it is for. On a bike it is easier to snap
 * what is in front of you and sort it out after than to find the right page or bounty first.
 *
 * A camera button on the map and in the Missions view's Now part asks for a photo
 * (askPhoto), then lists what it can go to:
 * - photo book pages the helpdesk turned down, to take again;
 * - bounties your team can claim with a photo, nearest first;
 * - photo book pages with no photo yet.
 * It sends the photo the same way as the bounty's own button (GameLayer.sendBountyPhoto) or the
 * page's own form (photobook.hand_in, which answers the map with the message to show).
 *
 * Only for a team, and only when the game takes photos of bounties or has a photo book.
 */
"use strict";

const CAMERA_ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 8h3l2-3h6l2 3h3a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z"/><circle cx="12" cy="13.5" r="3.5"/></svg>';

class PhotoFirst {
    constructor(layer, missions) {
        this.layer = layer;
        this.missions = missions;

        const bar = document.createElement("div");
        bar.className = "leaflet-bar";
        this.mapButton = mapButton(CAMERA_ICON, "Take a photo", () => this.start());
        bar.append(this.mapButton);
        layer.map.addPanel(bar, "topleft");

        this.nowButton = document.createElement("button");
        this.nowButton.type = "button";
        this.nowButton.className = "btn btn-sm btn-block mb-2";
        this.nowButton.innerHTML = CAMERA_ICON; // a constant icon, never user data
        this.nowButton.append(" Take a photo");
        this.nowButton.addEventListener("click", () => this.start());
        document.getElementById("missions-rewards")?.before(this.nowButton);

        document.addEventListener("game:state", () => this.update());
        this.update();
    }

    /** Whether this page's game takes photos from your team at all. */
    available() {
        const layer = this.layer;
        if (layer.isHelpdesk || layer.myTeam == null) return false;
        return layer.bountyPhotoClaims !== "off" || Boolean(layer.config.photoBookSummaryUrl);
    }

    update() {
        const shown = this.available();
        showMapButton(this.mapButton, shown);
        this.nowButton.classList.toggle("hidden", !shown);
    }

    /** What a photo can go to now: [{kind: "page"|"bounty", id, label, detail}], in the order to list them. */
    targets() {
        const book = this.missions.book;
        const pages = book && !book.closed_reason ? book.pages : [];
        const page = (p, detail) => ({kind: "page", id: p.task, url: p.url, label: `${p.number}. ${p.title}`, detail});
        const position = this.layer.positions.get(this.layer.myTeam);
        const bounties = [...this.layer.map.bounties]
            .filter(([id]) => this.layer.canSendBountyPhoto(id))
            .map(([id, {data}]) => ({
                kind: "bounty", id, label: `★ ${data.name}`,
                distance: position ? distanceMeters(position, data) : null,
                detail: placeNote("bounty", data),
            }))
            .sort((a, b) => (a.distance ?? 0) - (b.distance ?? 0) || a.label.localeCompare(b.label));
        for (const bounty of bounties) {
            if (bounty.distance != null) bounty.detail = `${distanceText(bounty.distance)} · ${bounty.detail}`;
        }
        return [
            ...pages.filter((p) => p.state === "turned_down").map((p) => page(p, "Photo book · take again")),
            ...bounties,
            ...pages.filter((p) => p.state === "").map((p) => page(p, "Photo book")),
        ];
    }

    async start() {
        if (this.targets().length === 0) {
            showMessage("There is nothing to send a photo for right now.", "Take a photo");
            return;
        }
        const answer = await askPhoto({
            title: "Take a photo",
            text: "Then pick what it is for.",
            confirmLabel: "Next",
        });
        if (!answer) return;
        // The list again: something may have changed while the camera was open.
        const target = await this.pick(answer, this.targets());
        if (!target) return;
        if (target.kind === "bounty") {
            await this.layer.sendBountyPhoto(target.id, answer);
            return;
        }
        const result = await this.layer.post(`${target.url}hand-in`, photoForm(answer, {stay: "1"}), null,
            {timeoutMs: PHOTO_UPLOAD_TIMEOUT_MS});
        if (result) {
            showToast(result.message);
            this.missions.reloadBook();
        }
    }

    /** Ask what the photo is for: the target picked, or null. */
    async pick(answer, targets) {
        if (targets.length === 0) {
            showMessage("There is nothing left to send this photo for.", "Take a photo");
            return null;
        }
        const preview = document.createElement("img");
        preview.className = "rounded-box max-h-40 object-contain mx-auto";
        preview.alt = "Your photo";
        preview.src = URL.createObjectURL(answer.photo);
        const list = document.createElement("div");
        list.className = "flex flex-col gap-1 max-h-[50dvh] overflow-y-auto";
        targets.forEach((target, index) => {
            const row = document.createElement("label");
            row.className = "flex items-start gap-3 p-2 rounded-box hover:bg-base-200 cursor-pointer";
            const radio = document.createElement("input");
            radio.type = "radio";
            radio.name = "photo-target";
            radio.value = index;
            radio.className = "radio radio-sm mt-0.5";
            radio.checked = index === 0;
            const text = document.createElement("span");
            text.className = "flex flex-col";
            const detail = textElement("span", target.detail);
            detail.className = "text-sm opacity-60";
            text.append(textElement("span", target.label), detail);
            row.append(radio, text);
            list.append(row);
        });
        const picked = await openDialog({
            title: "What's this photo for?",
            body: [preview, list],
            actions: [
                {label: "Cancel", value: () => null},
                {label: "Send photo", primary: true, value: () => {
                    const checked = list.querySelector("input:checked");
                    return checked ? targets[Number(checked.value)] : undefined;
                }},
            ],
        });
        URL.revokeObjectURL(preview.src);
        return picked;
    }
}
