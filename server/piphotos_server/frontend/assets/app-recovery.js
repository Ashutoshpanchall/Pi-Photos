"use strict";

(function () {
  window.__piphotosStartImport = async function (api, toast, refreshFn) {
    try {
      const choice = confirm("Click OK to import an entire Folder from this PC, or Cancel to choose individual Photo/Video files.");
      if (choice) {
        const folder = await window.pywebview.api.pick_folder("Select Folder of Photos / Videos");
        if (!folder) return;
        toast("Scanning and importing folder…");
        const res = await api("/desktop/api/import/start", { method: "POST", json: { folder_paths: [folder] } });
        toast("Imported " + res.imported + " new files (" + res.duplicates_skipped + " duplicates skipped)");
      } else {
        const files = await window.pywebview.api.pick_files("Select Photos or Videos to Import", true);
        if (!files || files.length === 0) return;
        const res = await api("/desktop/api/import/start", { method: "POST", json: { file_paths: files } });
        toast("Imported " + res.imported + " file(s) (" + res.duplicates_skipped + " duplicates skipped)");
      }
      refreshFn();
    } catch (err) {
      toast(err.message || "Import failed", true);
    }
  };

  window.__piphotosRenderBackupSlot = function (slot, api, el, toast) {
    if (!slot) return;
    while (slot.firstChild) slot.removeChild(slot.firstChild);
    const hasPicker = Boolean(window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder);

    slot.appendChild(el("div", { style: "display:flex;gap:8px;flex-wrap:wrap;margin-top:8px" }, [
      el("button", {
        className: "btn btn-subtle btn-sm",
        textContent: "Export My Library ZIP…",
        onClick: async () => {
          try {
            let dest = null;
            if (window.pywebview && window.pywebview.api && window.pywebview.api.pick_save_file) {
              dest = await window.pywebview.api.pick_save_file("piphotos-library-export.zip");
              if (!dest) return;
            }
            toast("Building verified ZIP archive…");
            const r = await api("/desktop/api/export/library-zip", { method: "POST", json: { dest_zip: dest } });
            if (r && r.path) toast("Exported " + r.total_files + " file(s) to " + r.path);
          } catch (err) { toast(err.message || "Export failed", true); }
        },
      }),
      el("button", {
        className: "btn btn-subtle btn-sm",
        textContent: "Snapshot SQLite DB",
        onClick: async () => {
          try {
            const r = await api("/desktop/api/recovery/db-backup", { method: "POST" });
            toast("Verified SQLite backup saved: " + r.backup_path);
          } catch (err) { toast(err.message, true); }
        },
      }),
      hasPicker ? el("button", {
        className: "btn btn-primary btn-sm",
        textContent: "Export Full Verified Vault Backup…",
        onClick: async () => {
          const dest = await window.pywebview.api.pick_folder("Select Empty Folder for Full Vault Backup");
          if (!dest) return;
          try {
            const r = await api("/desktop/api/recovery/vault-export", { method: "POST", json: { dest_dir: dest } });
            toast("Verified backup exported (" + r.total_files + " files)");
          } catch (err) { toast(err.message, true); }
        },
      }) : null,
      hasPicker ? el("button", {
        className: "btn btn-subtle btn-sm",
        textContent: "Restore From Vault Backup…",
        onClick: async () => {
          const src = await window.pywebview.api.pick_folder("Select Existing PiPhotos Vault Backup Folder");
          if (!src) return;
          try {
            const v = await api("/desktop/api/recovery/vault-verify", { method: "POST", json: { backup_dir: src } });
            if (!confirm("Backup verified cleanly (" + v.total_files + " files). Restore onto this vault now?")) return;
            const r = await api("/desktop/api/recovery/vault-restore", { method: "POST", json: { backup_dir: src } });
            toast("Restored " + r.restored_files + " files cleanly; reloading…");
            setTimeout(() => window.location.reload(), 500);
          } catch (err) { toast(err.message, true); }
        },
      }) : null,
    ]));
  };
})();
