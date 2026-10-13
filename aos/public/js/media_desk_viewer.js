// Copyright (c) 2026, Africa Online Stores and contributors.
// Read-only, authorization-aware Desk previews; never exposes storage credentials.
(() => {
  "use strict";
  if (globalThis.AOSMediaDeskViewer) return;
  const METHOD = "aos.api.v1.media.get_media_url";
  const MODEL = Object.freeze({
    "AOS Verification Request": { tables: [{ field: "verification_documents", label: "Verification documents", media: "media", name: "document_type" }] },
    "AOS Ad": { fields: [{ field: "video_media", label: "Ad video" }], tables: [{ field: "images", label: "Ad images", media: "media" }] },
    "AOS Review": { tables: [{ field: "review_images", label: "Review images", media: "media" }] },
    "AOS Short": { fields: [
      { field: "playback_media", label: "Published video" },
      { field: "poster_media", label: "Poster" },
      { field: "cover_media", label: "Cover" },
      { field: "storyboard_media", label: "Storyboard" },
    ] },
    "AOS Sound": { fields: [{ field: "sound_media", label: "Sound" }] },
    "AOS Category": { fields: [{ field: "image_media", label: "Category image" }] },
    "AOS Live Stream": { fields: [{ field: "live_cover_media", label: "Live cover" }] },
    "AOS Seller": { fields: [{ field: "shop_banner_media", label: "Shop banner" }] },
    "AOS Profile": { fields: [{ field: "profile_image_media", label: "Profile image" }] },
    "AOS Media Processing Job": { fields: [{ field: "result_media", label: "Processing result" }] },
    // Chat, verification evidence outside its parent, private upload sources and
    // raw/unpublished Shorts are deliberately excluded from generic previews.
  });
  function entries(doctype, doc) {
    const config = MODEL[doctype];
    if (!config || !doc) return [];
    const result = [];
    for (const item of config.fields || []) {
      const id = String(doc[item.field] || "").trim();
      if (id) result.push({ id, label: __(item.label) });
    }
    for (const table of config.tables || []) {
      (doc[table.field] || []).forEach((row, index) => {
        const id = String(row[table.media] || "").trim();
        if (id) result.push({ id, label: `${__(table.label)} · ${String(row[table.name] || index + 1)}` });
      });
    }
    return result;
  }
  function unwrap(response) {
    const payload = response && response.message;
    if (!payload || payload.ok !== true || !payload.data || !payload.data.url) {
      throw new Error((payload && payload.message) || __("Media is not available or access was denied."));
    }
    return payload.data;
  }
  function kind(mime) {
    if (mime.startsWith("image/")) return "image";
    if (mime.startsWith("video/")) return "video";
    if (mime.startsWith("audio/")) return "audio";
    if (mime === "application/pdf") return "pdf";
    return "file";
  }
  function node(tag, attrs = {}, text = "") {
    const el = document.createElement(tag);
    Object.entries(attrs).forEach(([key, value]) => el.setAttribute(key, value));
    if (text) el.textContent = text;
    return el;
  }
  async function display(container, entry) {
    container.replaceChildren(node("p", { class: "text-muted" }, __("Loading authorized preview…")));
    try {
      const data = unwrap(await frappe.call({ method: METHOD, type: "GET", args: { media_id: entry.id } }));
      const url = String(data.url);
      if (!/^https?:\/\//i.test(url) && !url.startsWith("/")) throw new Error(__("Invalid Media delivery URL."));
      const mime = String((data.media && data.media.content_type) || "").toLowerCase();
      const format = kind(mime);
      const wrap = node("div", { class: "aos-media-desk-preview" });
      wrap.appendChild(node("h5", {}, entry.label));
      wrap.appendChild(node("p", { class: "text-muted small" }, entry.id));
      let content;
      if (format === "image") {
        content = node("img", { src: url, alt: entry.label, style: "max-width:100%;max-height:65vh;object-fit:contain" });
      } else if (format === "video" || format === "audio") {
        content = node(format, { src: url, controls: "controls", preload: "metadata", style: "max-width:100%;max-height:65vh" });
      } else if (format === "pdf") {
        content = node("iframe", { src: url, title: entry.label, style: "width:100%;height:65vh;border:1px solid var(--border-color)" });
      } else {
        content = node("p", { class: "text-muted" }, __("Inline preview is not supported for this file type."));
      }
      wrap.appendChild(content);
      const actions = node("div", { style: "margin-top:12px" });
      const open = node("a", { href: url, target: "_blank", rel: "noopener noreferrer", class: "btn btn-default btn-sm" }, __("Open file"));
      actions.appendChild(open);
      wrap.appendChild(actions);
      container.replaceChildren(wrap);
    } catch (error) {
      container.replaceChildren(node("p", { class: "text-danger" }, String(error && error.message || __("Preview unavailable."))));
    }
  }
  function openEntries(items) {
    if (!items.length) return;
    const dialog = new frappe.ui.Dialog({ title: __("Media attachments"), size: "extra-large", fields: [{ fieldname: "viewer", fieldtype: "HTML" }] });
    dialog.show();
    const root = dialog.fields_dict.viewer.$wrapper[0];
    const bar = node("div", { style: "display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px" });
    const content = node("div");
    for (const entry of items) {
      const button = node("button", { type: "button", class: "btn btn-default btn-sm" }, entry.label);
      button.addEventListener("click", () => { void display(content, entry); });
      bar.appendChild(button);
    }
    root.replaceChildren(bar, content);
    void display(content, items[0]);
  }
  function refresh(frm) {
    if (!frm || frm.is_new()) return;
    const items = entries(frm.doctype, frm.doc);
    // Backend get_media_url remains the final authority; do not hide the
    // entire viewer based on potentially stale client-side permission data.
    frm.remove_custom_button(__("View Media"), __("Media"));
    if (items.length) {
      frm.add_custom_button(__("View Media"), () => openEntries(entries(frm.doctype, frm.doc)), __("Media"));
    }
    // Evidence must be discoverable on the verification form itself, not
    // concealed solely inside Frappe's custom-button overflow menu.
    if (frm.doctype === "AOS Verification Request") {
      const target = frm.fields_dict && frm.fields_dict.verification_documents;
      const wrapper = target && target.$wrapper && target.$wrapper[0];
      if (!wrapper) return;
      let panel = wrapper.querySelector(".aos-verification-media-panel");
      if (!panel) {
        panel = node("div", { class: "aos-verification-media-panel", style: "margin:12px 0;padding:12px;border:1px solid var(--border-color);border-radius:6px" });
        wrapper.appendChild(panel);
      }
      panel.replaceChildren();
      panel.appendChild(node("h5", {}, __("Verification document previews")));
      if (!items.length) {
        panel.appendChild(node("p", {class:"text-muted"}, __("No uploaded documents are attached to this request.")));
        return;
      }
      const buttons = node("div", {style:"display:flex;flex-wrap:wrap;gap:8px"});
      for (const entry of items) {
        const button = node("button", {type:"button",class:"btn btn-default btn-sm"}, `${__("View")} · ${entry.label}`);
        button.addEventListener("click", () => openEntries([entry]));
        buttons.appendChild(button);
      }
      panel.appendChild(buttons);
    }
  }
  globalThis.AOSMediaDeskViewer = Object.freeze({ refresh, openEntries });
  Object.keys(MODEL).forEach(doctype => {
    frappe.ui.form.on(doctype, { refresh });
  });
})();
