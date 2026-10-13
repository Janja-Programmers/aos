// Shared Media inspection; other domain actions remain backend-authoritative.
frappe.ui.form.on("AOS Media Processing Job", {
  refresh(frm) {
    frappe.require("/assets/aos/js/media_desk_viewer.js", () => {
      if (globalThis.AOSMediaDeskViewer) globalThis.AOSMediaDeskViewer.refresh(frm);
    });
  },
});
