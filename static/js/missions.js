/*
 * Missions: the parts of the Missions view (game/templates/game_view.html) that no other
 * script fills, and the count on its tab.
 *
 * The view gathers what a team has to do, one part open at a time, only the parts the game
 * has on: Now, Challenges (MapTools fills it, map-tools.js), Quests (QuestPanel, quests.js)
 * and the Photo book. GameLayer puts the rewards to pick at the top of Now (game.js).
 *
 * - Now lists what waits for the team: rewards to pick, a challenge it is trying, quests it
 *   can play, and photo book pages the helpdesk turned down. Their number is on the tab.
 *   Reports and photos waiting for the helpdesk show too, but need nothing of the team.
 * - Photo book: the book in short (photobook/views.py summary): how far the team is, what
 *   the next approved photo pays, pages to take again, and a button that opens the book.
 *
 * Other scripts say their part changed with a "missions:changed" event on the document.
 */
"use strict";

const BOOK_RELOAD_MS = 500;

class Missions {
    constructor(layer, config, quests) {
        this.layer = layer;
        this.config = config;
        this.quests = quests;
        this.book = null; // the photo book summary, once loaded
        this.now = document.getElementById("missions-now");
        this.bookBody = document.getElementById("photobook-body");
        this.timer = null;

        document.addEventListener("missions:changed", () => this.render());
        document.addEventListener("game:event", (e) => {
            const type = e.detail.event_type;
            if (type.startsWith("photobook.") || type === "game.reset") this.reloadBook();
            if (type.startsWith("challenge.") || type.startsWith("reward.")) this.render();
        });
        document.addEventListener("game:state", () => {
            this.reloadBook();
            this.render();
        });
        this.loadBook();
        this.render();
    }

    reloadBook() {
        if (!this.bookBody) return;
        clearTimeout(this.timer);
        this.timer = setTimeout(() => this.loadBook(), BOOK_RELOAD_MS);
    }

    async loadBook() {
        if (!this.bookBody || !this.config.photoBookSummaryUrl) return;
        try {
            const response = await fetch(this.config.photoBookSummaryUrl, {credentials: "same-origin"});
            if (!response.ok || !isJson(response)) return;
            this.book = await response.json();
        } catch (error) {
            console.warn(error);
            return;
        }
        this.render();
    }

    render() {
        this.renderBook();
        if (!this.now) return;
        const items = [];
        let count = this.layer.rewardChoices.size + this.layer.otherPicks.size;

        for (const challenge of this.layer.challengeList.values()) {
            if (challenge.status !== "open" || this.layer.challengeAttempt(challenge.id)?.team !== this.layer.myTeam) continue;
            count += 1;
            const actions = document.createElement("div");
            actions.append(...[challengeClock(challenge), this.layer.challengeReportActions(challenge.id)].filter(Boolean));
            items.push(this.item(`Trying: ${challengeLabel(challenge)}`, actions));
        }
        for (const report of this.layer.challengeReports.values()) {
            if (report.team !== this.layer.myTeam) continue;
            items.push(this.item(`Waiting for the helpdesk: ${report.name}`, null, true));
        }

        const ready = this.quests?.ready ?? 0;
        if (ready > 0) {
            count += ready;
            items.push(this.item(ready === 1 ? "A quest is ready to play" : `${ready} quests are ready to play`,
                smallButton("Show quests", () => openSection("missions", "quests"), "btn-primary")));
        }

        for (const page of this.book?.pages ?? []) {
            if (page.state !== "turned_down") continue;
            count += 1;
            items.push(this.item(`Take again: ${page.title}`, linkButton("Open the page", page.url)));
        }
        if (this.book?.waiting) {
            items.push(this.item(this.book.waiting === 1 ? "A photo is waiting for the helpdesk"
                : `${this.book.waiting} photos are waiting for the helpdesk`, null, true));
        }

        if (items.length === 0 && this.layer.rewardChoices.size + this.layer.otherPicks.size === 0) {
            items.push(this.item("Nothing waits for you right now.", null, true));
        }
        this.now.replaceChildren(...items);
        setBadges("missions", count);
    }

    /** A line in Now: what it is, then what to do about it (a button), or dimmed when nothing is to do. */
    item(text, action, quiet = false) {
        const item = document.createElement("li");
        item.className = "py-2 flex flex-col gap-1";
        const line = textElement("span", text);
        if (quiet) line.className = "opacity-70";
        item.append(line);
        if (action) {
            action.classList.add("self-start");
            item.append(action);
        }
        return item;
    }

    /** The photo book part: the book in short, and the way into it. */
    renderBook() {
        if (!this.bookBody) return;
        const book = this.book;
        if (!book) {
            this.bookBody.replaceChildren(note("Loading the photo book…"));
            return;
        }
        const parts = [textElement("p", `${book.approved} of ${book.total} photos in the book`
            + (book.waiting ? ` · ${book.waiting} waiting for the helpdesk` : ""))];
        if (book.closed_reason) {
            parts.push(note(book.closed_reason));
        } else if (book.approved < book.total) {
            parts.push(note(`Your next approved photo pays ${book.next_reward}.`));
        }
        const again = book.pages.filter((page) => page.state === "turned_down");
        if (again.length > 0) {
            const list = document.createElement("ul");
            list.className = "divide-y divide-base-300 my-1";
            for (const page of again) {
                const row = document.createElement("li");
                row.className = "py-1 flex items-center justify-between gap-2";
                row.append(textElement("span", `${page.number}. ${page.title}: try again`), linkButton("Retake", page.url, "btn-xs"));
                list.append(row);
            }
            parts.push(list);
        }
        parts.push(linkButton("Open the photo book", book.book_url, "btn-primary btn-block mt-2"));
        this.bookBody.replaceChildren(...parts);
    }
}

/** Open a view with one of its parts (static/js/views.js). */
function openSection(view, section) {
    document.dispatchEvent(new CustomEvent("game:show-view", {detail: {view, section}}));
}

/** A link that looks like a small button. */
function linkButton(label, href, classes = "btn-sm") {
    const element = textElement("a", label);
    element.href = href;
    element.className = `btn ${classes}`;
    return element;
}
