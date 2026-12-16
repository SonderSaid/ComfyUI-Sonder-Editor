// While the fullscreen editor covers the page, a drag or drop that none of its
// areas took stops here: ComfyUI's own drop handling listens on the document and
// would open a dropped workflow, or add nodes for a dropped image, under the editor.
// Listening on the body also covers the editor's dialogs, which sit beside it.
// Areas that take files (gallery, timeline) stop the event themselves, before this.
// In a mounted tab it keeps the browser from leaving the editor for the file.

const TEXT_FIELD = "input, textarea, [contenteditable]:not([contenteditable=\"false\"])";

/** Installs the guard on `target` (the page's body). Returns its removal. */
export function installDropGuard(target) {
    const refuse = (event) => {
        event.stopPropagation();
        if (event.defaultPrevented) return; // an area inside took it
        const at = event.target?.closest ? event.target : event.target?.parentElement;
        const files = Array.from(event.dataTransfer?.types || []).includes("Files");
        // Text dropped into a text field stays the browser's.
        if (!files && at?.closest?.(TEXT_FIELD)) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "none";
    };
    target.addEventListener("dragover", refuse);
    target.addEventListener("drop", refuse);
    return () => {
        target.removeEventListener("dragover", refuse);
        target.removeEventListener("drop", refuse);
    };
}
