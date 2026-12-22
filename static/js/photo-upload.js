/*
 * Taking a photo and getting it to the server, for anything on the game page
 * that asks a team for one (bounties now, more later).
 *
 * askPhoto opens a dialog to take or pick a photo, with an optional note, and
 * shrinks the photo in the browser before it goes anywhere: phones take photos
 * of several megabytes, and players upload them over a weak connection outside.
 * The server checks and shrinks every photo again (uploads/images.py), so this
 * is only to save time and data; if the browser cannot shrink a photo, the
 * original goes.
 *
 * photoUrl gives the address of a stored photo, which the server only serves
 * to viewers who may see it (uploads/views.py).
 */
"use strict";

// The same as uploads/images.py: enough to read a sign on the photo.
const PHOTO_MAX_SIDE = 1600;
const PHOTO_QUALITY = 0.8;
// Uploading takes longer than other requests on a weak connection.
const PHOTO_UPLOAD_TIMEOUT_MS = 2 * 60 * 1000;

/**
 * The photo as a JPEG of at most PHOTO_MAX_SIDE pixels on its longest side,
 * turned the way the phone held it. The original file when the browser cannot
 * decode it (the server then tries).
 */
async function shrinkPhoto(file) {
    try {
        const bitmap = await createImageBitmap(file, {imageOrientation: "from-image"});
        const scale = Math.min(1, PHOTO_MAX_SIDE / Math.max(bitmap.width, bitmap.height));
        const canvas = document.createElement("canvas");
        canvas.width = Math.round(bitmap.width * scale);
        canvas.height = Math.round(bitmap.height * scale);
        const context = canvas.getContext("2d");
        // JPEG has no transparency: a transparent background turns white, as on the server.
        context.fillStyle = "#fff";
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
        bitmap.close?.();
        const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", PHOTO_QUALITY));
        return blob && blob.size < file.size ? blob : file;
    } catch (error) {
        console.warn("Could not shrink the photo; sending it as it is", error);
        return file;
    }
}

/**
 * Ask for a photo (and a note). Resolves {photo: Blob, note} with the photo
 * already shrunk, or null when cancelled.
 */
async function askPhoto({title, text, confirmLabel = "Send photo", noteLabel = "Note for the helpdesk (optional)"}) {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/*";
    input.className = "file-input w-full";
    const preview = document.createElement("img");
    preview.className = "rounded-box max-h-64 object-contain hidden";
    preview.alt = "The photo you picked";
    const note = document.createElement("input");
    note.type = "text";
    note.maxLength = 500;
    const error = textElement("p", "");
    error.className = "text-error text-sm hidden";
    input.addEventListener("change", () => {
        const file = input.files?.[0];
        if (preview.src) URL.revokeObjectURL(preview.src);
        preview.classList.toggle("hidden", !file);
        if (file) preview.src = URL.createObjectURL(file);
        error.classList.add("hidden");
    });
    const answer = await openDialog({
        title,
        body: [...(text ? [textElement("p", text)] : []), input, preview, dialogField(noteLabel, note), error],
        actions: [
            {label: "Cancel", value: () => null},
            {label: confirmLabel, primary: true, value: () => {
                const file = input.files?.[0];
                if (!file) {
                    error.textContent = "Take or pick a photo first.";
                    error.classList.remove("hidden");
                    return undefined;
                }
                return {file, note: note.value.trim()};
            }},
        ],
    });
    if (preview.src) URL.revokeObjectURL(preview.src);
    if (!answer) return null;
    return {photo: await shrinkPhoto(answer.file), note: answer.note};
}

/** The form to upload a photo from askPhoto, with `fields` besides. */
function photoForm({photo, note}, fields = {}) {
    const form = new FormData();
    form.append("photo", photo, "photo.jpg");
    if (note) form.append("note", note);
    for (const [name, value] of Object.entries(fields)) form.append(name, value);
    return form;
}

/** The address of a stored photo, or of its thumbnail. */
function photoUrl(config, photoId, thumbnail = false) {
    return `${config.photoBaseUrl}${photoId}${thumbnail ? "/thumb" : ""}`;
}

/** Show a stored photo large, in a dialog. */
function showPhoto(config, photoId, title) {
    const image = document.createElement("img");
    image.src = photoUrl(config, photoId);
    image.alt = title;
    image.className = "rounded-box w-full object-contain max-h-[70vh]";
    const link = textElement("a", "Open full size");
    link.href = image.src;
    link.target = "_blank";
    link.rel = "noopener";
    link.className = "link text-sm";
    return openDialog({title, body: [image, link], actions: [{label: "Close", primary: true}]});
}
