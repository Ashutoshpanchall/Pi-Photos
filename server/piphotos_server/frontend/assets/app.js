"use strict";

(function () {
  const state = {
    csrfToken: null,
    session: null, // { authenticated, user_id, role, user_name }
    view: "photos",
    albumId: null,
    albumTitle: "",
    items: [],
    nextCursor: null,
    hasMore: false,
    loadingMore: false,
    facets: { counts: { all: 0, photos: 0, videos: 0, favorites: 0, bin: 0 }, folders: [], devices: [] },
    filters: { q: "", device_id: "", folder: "" },
    selectedIds: new Set(),
    lightboxIdx: -1,
    runtime: null,
    pairingTimer: null,
    theme: localStorage.getItem("piphotos_theme") || "system",
  };

  function applyTheme(t) {
    state.theme = t;
    localStorage.setItem("piphotos_theme", t);
    document.documentElement.setAttribute("data-theme", t);
  }
  applyTheme(state.theme);

  // Strict DOM helper (never assigns raw untrusted markup via innerHTML)
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "className") node.className = String(v);
        else if (k === "textContent") node.textContent = String(v);
        else if (k === "value") node.value = String(v);
        else if (k === "checked") node.checked = Boolean(v);
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
        else node.setAttribute(k, v === true ? "" : String(v));
      }
    }
    if (Array.isArray(children)) {
      for (const ch of children) {
        if (ch === null || ch === undefined || ch === false) continue;
        node.appendChild(typeof ch === "string" ? document.createTextNode(ch) : ch);
      }
    } else if (typeof children === "string") {
      node.textContent = children;
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function toast(msg, isError) {
    const root = document.getElementById("toast-root");
    const item = el("div", { className: "toast" + (isError ? " error" : ""), textContent: msg });
    root.appendChild(item);
    setTimeout(() => item.remove(), 4200);
  }

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b < 1024) return b + " B";
    const units = ["KB", "MB", "GB", "TB"];
    let val = b / 1024;
    let i = 0;
    while (val >= 1024 && i < units.length - 1) { val /= 1024; i += 1; }
    return val.toFixed(val >= 100 ? 0 : 1) + " " + units[i];
  }

  function fmtDateGroup(sortTs) {
    if (!sortTs) return "Undated";
    const d = new Date(Number(sortTs));
    if (Number.isNaN(d.getTime())) return "Undated";
    return d.toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" });
  }

  async function api(path, opts) {
    const options = Object.assign({ credentials: "same-origin" }, opts || {});
    const headers = Object.assign({}, options.headers || {});
    const method = (options.method || "GET").toUpperCase();
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.json);
      delete options.json;
    }
    if (method !== "GET" && method !== "HEAD" && path !== "/desktop/api/auth/session") {
      if (state.csrfToken) headers["x-piphotos-csrf"] = state.csrfToken;
    }
    options.headers = headers;
    const res = await fetch(path, options);
    if (res.status === 401 && path !== "/desktop/api/auth/session") {
      state.session = null;
      state.csrfToken = null;
      if (!options.suppressAuthModal) showAuthModal();
      throw new Error("Session expired");
    }
    const ctype = res.headers.get("content-type") || "";
    const payload = ctype.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      const msg = (payload && payload.detail && payload.detail.message) || (payload && payload.message) || ("HTTP " + res.status);
      const err = new Error(msg);
      err.payload = payload;
      err.status = res.status;
      throw err;
    }
    return payload;
  }

  // ---- Authentication / Bootstrap ----
  async function tryBootstrapSession() {
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.consume_bootstrap === "function") {
      try {
        const boot = await window.pywebview.api.consume_bootstrap();
        if (boot && boot.bootstrap_token) {
          const sess = await api("/desktop/api/auth/session", { method: "POST", json: { bootstrap_token: boot.bootstrap_token } });
          state.session = sess;
          state.csrfToken = sess.csrf_token;
          return true;
        }
      } catch (_e) { /* fall through */ }
    }
    try {
      const me = await api("/desktop/api/auth/me", { suppressAuthModal: true });
      state.session = me;
      state.csrfToken = me.csrf_token;
      return true;
    } catch (_e) {
      return false;
    }
  }

  function showAuthModal(errMsg) {
    const root = document.getElementById("modal-root");
    clearNode(root);
    const tokenInput = el("input", { className: "input", type: "password", placeholder: "Paste local-admin.token value or use Desktop Unlock", style: "width:100%;margin:10px 0" });
    const msgEl = errMsg ? el("p", { style: "color:var(--danger);font-size:13px", textContent: errMsg }) : null;
    const card = el("div", { className: "modal-card" }, [
      el("h2", { style: "margin-top:0", textContent: "Sign In to PiPhotos Desktop" }),
      el("p", { className: "muted", textContent: "Loopback session requires local desktop verification. Photos & keys remain strictly on this PC." }),
      msgEl,
      el("div", { style: "display:flex;flex-direction:column;gap:8px;margin-top:14px" }, [
        (window.pywebview && window.pywebview.api)
          ? el("button", {
              className: "btn btn-primary",
              textContent: "Unlock Desktop Session (Owner)",
              onClick: async () => {
                try {
                  const res = await window.pywebview.api.unlock_local_owner();
                  const sess = await api("/desktop/api/auth/session", { method: "POST", json: { bootstrap_token: res.bootstrap_token } });
                  state.session = sess;
                  state.csrfToken = sess.csrf_token;
                  root.classList.add("hidden");
                  await afterLogin();
                } catch (err) {
                  showAuthModal(err.message);
                }
              },
            })
          : null,
        tokenInput,
        el("button", {
          className: "btn btn-subtle",
          textContent: "Sign In with Local Admin Token",
          onClick: async () => {
            try {
              const sess = await api("/desktop/api/auth/session", { method: "POST", json: { local_admin_token: tokenInput.value.trim() } });
              state.session = sess;
              state.csrfToken = sess.csrf_token;
              root.classList.add("hidden");
              await afterLogin();
            } catch (err) {
              showAuthModal(err.message);
            }
          },
        }),
      ]),
    ]);
    root.appendChild(card);
    root.classList.remove("hidden");
  }

  function updateSidebarSessionUI() {
    const s = state.session;
    document.getElementById("session-user-label").textContent = s ? s.user_name : "Signed out";
    document.getElementById("session-role-label").textContent = s ? s.role : "—";
    const ownerGroup = document.getElementById("owner-nav-group");
    if (s && s.role === "owner") ownerGroup.classList.remove("hidden");
    else ownerGroup.classList.add("hidden");
  }

  async function refreshRuntimeHeader() {
    if (!state.session || state.session.role !== "owner") return;
    try {
      const rt = await api("/desktop/api/runtime/status");
      state.runtime = rt;
      document.getElementById("brand-server-name").textContent = rt.server_name || "PiPhotos";
      const pill = document.getElementById("brand-status-pill");
      pill.className = "status-pill status-" + (rt.state || "stopped");
      pill.textContent = (rt.state || "stopped").toUpperCase();
      const banner = document.getElementById("mount-warning-banner");
      if (rt.state === "degraded" && rt.degraded_reason) {
        banner.textContent = "Server Attention Needed: " + rt.degraded_reason;
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
      }
      if (!rt.is_configured) openSetupWizardModal();
    } catch (_e) { /* ignore */ }
  }

  async function afterLogin() {
    document.getElementById("modal-root").classList.add("hidden");
    updateSidebarSessionUI();
    await refreshRuntimeHeader();
    if (state.session && state.session.role !== "owner" && ["overview", "pair", "storage", "users", "devices", "activity", "settings"].includes(state.view)) {
      state.view = "photos";
    }
    renderView();
  }

  // ---- Navigation ----
  function switchView(viewName, extra) {
    if (state.pairingTimer) { clearInterval(state.pairingTimer); state.pairingTimer = null; }
    state.view = viewName;
    if (extra && extra.albumId) { state.albumId = extra.albumId; state.albumTitle = extra.albumTitle || "Album"; }
    else { state.albumId = null; state.albumTitle = ""; }
    state.selectedIds.clear();
    for (const b of document.querySelectorAll(".nav-btn")) {
      b.classList.toggle("active", b.getAttribute("data-view") === viewName);
    }
    renderView();
  }

  function renderView() {
    const titleEl = document.getElementById("view-title");
    const subEl = document.getElementById("view-subtitle");
    const actionsEl = document.getElementById("topbar-actions");
    const container = document.getElementById("view-container");
    clearNode(actionsEl);
    clearNode(container);

    const titles = {
      photos: ["Photos", "Server-backed personal photo & video timeline"],
      videos: ["Videos", "Stream original backed-up videos smoothly"],
      favorites: ["Favourites", "Server-starred photos and videos"],
      albums: [state.albumId ? ("Album: " + state.albumTitle) : "Albums", "Organise photos on your server without touching phone albums"],
      bin: ["Server Bin", "Removes copies on this PC server only — your phone library stays untouched"],
      overview: ["Server Overview", "Real-time PiPhotos storage node status & metrics"],
      pair: ["Pair Phone", "Explicit pairing window & scannable LAN QR code"],
      storage: ["Storage & Volumes", "Drive space, quotas, partial cleanup & safe relocation"],
      users: ["Users & Roles", "Manage family accounts, quotas, invites & owner privileges"],
      devices: ["Paired Devices", "Rename phones or revoke access cleanly while preserving photos"],
      activity: ["Activity & Diagnostics", "Server audit feed and redacted support export"],
      settings: ["Settings & Backup", "Windows autostart, sleep prevention, library export & account session"],
    };
    const t = titles[state.view] || ["PiPhotos", ""];
    titleEl.textContent = t[0];
    subEl.textContent = t[1];

    if (["photos", "videos", "favorites", "bin"].includes(state.view) || (state.view === "albums" && state.albumId)) {
      return renderGalleryView(container, actionsEl);
    }
    if (state.view === "albums") return renderAlbumsView(container, actionsEl);
    if (state.view === "overview") return renderOverviewView(container, actionsEl);
    if (state.view === "pair") return renderPairView(container, actionsEl);
    if (state.view === "storage") return renderStorageView(container, actionsEl);
    if (state.view === "users") return renderUsersView(container, actionsEl);
    if (state.view === "devices") return renderDevicesView(container, actionsEl);
    if (state.view === "activity") return renderActivityView(container, actionsEl);
    if (state.view === "settings") return renderSettingsView(container, actionsEl);
  }

  // ---- Gallery View + Incremental Infinite Scroll ----
  async function renderGalleryView(container, actionsEl) {
    if (state.view === "albums" && state.albumId) {
      actionsEl.appendChild(el("button", { className: "btn btn-subtle btn-sm", textContent: "All Albums", onClick: () => switchView("albums") }));
    }
    actionsEl.appendChild(el("button", { className: "btn btn-subtle btn-sm", textContent: "Refresh", onClick: () => renderView() }));
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.pick_files === "function") {
      actionsEl.appendChild(el("button", { className: "btn btn-primary btn-sm", textContent: "+ Import Files / Folder", onClick: () => triggerDesktopImportMenu() }));
    }

    const searchInput = el("input", { className: "input", type: "search", placeholder: "Search filenames, folder, device…", value: state.filters.q, style: "min-width:220px;flex:1" });
    const deviceSel = el("select", { className: "select" }, [el("option", { value: "", textContent: "All devices" })]);
    const folderSel = el("select", { className: "select" }, [el("option", { value: "", textContent: "All folders" })]);

    let debounceT = null;
    searchInput.addEventListener("input", () => {
      clearTimeout(debounceT);
      debounceT = setTimeout(() => { state.filters.q = searchInput.value; loadTimeline(true, gridWrap, deviceSel, folderSel); }, 260);
    });
    deviceSel.addEventListener("change", () => { state.filters.device_id = deviceSel.value; loadTimeline(true, gridWrap, deviceSel, folderSel); });
    folderSel.addEventListener("change", () => { state.filters.folder = folderSel.value; loadTimeline(true, gridWrap, deviceSel, folderSel); });

    const selBar = el("div", { className: "selection-bar hidden", id: "gallery-sel-bar" });
    const gridWrap = el("div", { id: "gallery-sections" });
    const sentinel = el("div", { style: "height:24px" });

    container.appendChild(el("div", { className: "filter-bar" }, [searchInput, deviceSel, folderSel]));
    container.appendChild(selBar);
    container.appendChild(gridWrap);
    container.appendChild(sentinel);

    const observer = new IntersectionObserver((entries) => {
      if (entries[0].isIntersecting && state.hasMore && !state.loadingMore) {
        loadTimeline(false, gridWrap, deviceSel, folderSel);
      }
    }, { root: container.parentElement, threshold: 0.1 });
    observer.observe(sentinel);

    await loadTimeline(true, gridWrap, deviceSel, folderSel);
  }

  function updateSelectionBar() {
    const bar = document.getElementById("gallery-sel-bar");
    if (!bar) return;
    if (state.selectedIds.size === 0) { bar.classList.add("hidden"); return; }
    bar.classList.remove("hidden");
    clearNode(bar);
    const ids = Array.from(state.selectedIds);
    const btns = [
      el("span", { style: "font-weight:700;font-size:13px", textContent: ids.length + " selected" }),
      el("div", { style: "display:flex;gap:6px;flex-wrap:wrap" }, state.view === "bin" ? [
        el("button", { className: "btn btn-primary btn-sm", textContent: "Restore", onClick: async () => { await api("/desktop/api/gallery/bin/restore", { method: "POST", json: { file_ids: ids } }); toast("Restored from server bin"); renderView(); } }),
        el("button", { className: "btn btn-danger btn-sm", textContent: "Delete Permanently from Server", onClick: async () => { if (!confirm("Delete " + ids.length + " items permanently from this PC server? Phone copies stay untouched.")) return; await api("/desktop/api/gallery/bin/purge", { method: "POST", json: { file_ids: ids } }); toast("Deleted permanently from server"); renderView(); } }),
      ] : [
        el("button", { className: "btn btn-subtle btn-sm", textContent: "Add to Album", onClick: () => promptAddToAlbum(ids) }),
        el("button", { className: "btn btn-danger btn-sm", textContent: "Move to Server Bin", onClick: async () => { await api("/desktop/api/gallery/bin/move", { method: "POST", json: { file_ids: ids } }); toast("Moved to Server Bin"); renderView(); } }),
        el("button", { className: "btn btn-subtle btn-sm", textContent: "Clear Selection", onClick: () => { state.selectedIds.clear(); for (const t of document.querySelectorAll(".tile.selected")) t.classList.remove("selected"); updateSelectionBar(); } }),
      ]),
    ];
    for (const b of btns) bar.appendChild(b);
  }

  async function loadTimeline(reset, gridWrap, deviceSel, folderSel) {
    state.loadingMore = true;
    try {
      const qs = new URLSearchParams({ limit: "80" });
      if (!reset && state.nextCursor) qs.set("cursor", state.nextCursor);
      if (state.view === "videos") qs.set("media_type", "video");
      if (state.view === "favorites") qs.set("filter", "favorites");
      if (state.view === "bin") qs.set("filter", "bin");
      if (state.albumId) qs.set("album_id", state.albumId);
      if (state.filters.device_id) qs.set("device_id", state.filters.device_id);
      if (state.filters.folder) qs.set("folder", state.filters.folder);
      if (state.filters.q) qs.set("q", state.filters.q);

      const data = await api("/desktop/api/gallery/timeline?" + qs.toString());
      if (reset) { state.items = []; clearNode(gridWrap); }
      const startIndex = state.items.length;
      state.items.push(...data.items);
      state.nextCursor = data.next_cursor;
      state.hasMore = data.has_more;

      if (data.facets) {
        const c = data.facets.counts;
        document.getElementById("badge-all").textContent = String(c.all || 0);
        document.getElementById("badge-videos").textContent = String(c.videos || 0);
        document.getElementById("badge-favorites").textContent = String(c.favorites || 0);
        document.getElementById("badge-bin").textContent = String(c.bin || 0);
        if (deviceSel.options.length <= 1 && Array.isArray(data.facets.devices)) {
          for (const d of data.facets.devices) deviceSel.appendChild(el("option", { value: d.id, textContent: d.name }));
          deviceSel.value = state.filters.device_id;
        }
        if (folderSel.options.length <= 1 && Array.isArray(data.facets.folders)) {
          for (const f of data.facets.folders) folderSel.appendChild(el("option", { value: f, textContent: f }));
          folderSel.value = state.filters.folder;
        }
      }

      if (state.items.length === 0) {
        gridWrap.appendChild(el("div", { className: "card" }, [
          el("h3", { style: "margin-top:0", textContent: state.view === "bin" ? "Server Bin is empty" : "No backed-up items match this view" }),
          el("p", { className: "muted", textContent: state.view === "photos" ? "Pair your phone or import photos from this PC to populate your vault." : "Adjust filters or return to Photos." }),
        ]));
        return;
      }

      // Group newly appended items under existing/new date headings
      let currentHeader = gridWrap.lastElementChild ? gridWrap.lastElementChild.getAttribute("data-date-group") : null;
      let currentGrid = gridWrap.lastElementChild ? gridWrap.lastElementChild.querySelector(".photo-grid") : null;

      data.items.forEach((item, relIdx) => {
        const idx = startIndex + relIdx;
        const grp = fmtDateGroup(item.sort_ts);
        if (grp !== currentHeader || !currentGrid) {
          currentHeader = grp;
          currentGrid = el("div", { className: "photo-grid" });
          const sec = el("section", { className: "date-section", "data-date-group": grp }, [
            el("h3", { className: "date-header", textContent: grp }),
            currentGrid,
          ]);
          gridWrap.appendChild(sec);
        }
        const checkBtn = el("button", {
          className: "tile-select",
          textContent: state.selectedIds.has(item.id) ? "✓" : "○",
          title: "Select item",
          onClick: (ev) => {
            ev.stopPropagation();
            if (state.selectedIds.has(item.id)) state.selectedIds.delete(item.id);
            else state.selectedIds.add(item.id);
            tile.classList.toggle("selected", state.selectedIds.has(item.id));
            checkBtn.textContent = state.selectedIds.has(item.id) ? "✓" : "○";
            updateSelectionBar();
          },
        });
        const tile = el("div", {
          className: "tile" + (state.selectedIds.has(item.id) ? " selected" : ""),
          onClick: () => openLightbox(idx),
        }, [
          el("img", { src: "/desktop/api/gallery/media/" + item.id + "/thumb?size=256", loading: "lazy", alt: item.filename }),
          checkBtn,
          item.media_type === "video" ? el("span", { className: "tile-badge-video", textContent: "▶ VIDEO" }) : null,
          item.is_favorite ? el("span", { className: "tile-badge-fav", textContent: "★" }) : null,
        ]);
        currentGrid.appendChild(tile);
      });
    } finally {
      state.loadingMore = false;
    }
  }

  // ---- Lightbox Viewer ----
  function openLightbox(idx) {
    if (idx < 0 || idx >= state.items.length) return;
    state.lightboxIdx = idx;
    document.getElementById("lightbox").classList.remove("hidden");
    renderLightboxItem();
  }

  function closeLightbox() {
    state.lightboxIdx = -1;
    const stage = document.getElementById("lb-stage");
    clearNode(stage); // stop any active HTML5 video playback immediately
    document.getElementById("lightbox").classList.add("hidden");
  }

  async function renderLightboxItem() {
    const item = state.items[state.lightboxIdx];
    if (!item) return;
    document.getElementById("lb-title").textContent = item.filename + " (" + fmtBytes(item.size) + ")";
    document.getElementById("lb-fav-btn").textContent = item.is_favorite ? "★ Favourited" : "☆ Favourite";
    const stage = document.getElementById("lb-stage");
    clearNode(stage);
    if (item.media_type === "video") {
      stage.appendChild(el("video", { controls: true, autoplay: true, src: "/desktop/api/gallery/media/" + item.id + "/content" }));
    } else {
      stage.appendChild(el("img", { src: "/desktop/api/gallery/media/" + item.id + "/thumb?size=1024", alt: item.filename }));
    }
    const infoPane = document.getElementById("lb-info");
    clearNode(infoPane);
    try {
      const d = await api("/desktop/api/gallery/media/" + item.id);
      infoPane.appendChild(el("h4", { style: "margin-top:0", textContent: "Media Details" }));
      const rows = [
        ["File", d.filename],
        ["Device", d.device_name],
        ["Folder", d.folder],
        ["Type", d.mime_type || d.media_type],
        ["Dimensions", (d.width && d.height) ? (d.width + " × " + d.height) : "—"],
        ["Size", fmtBytes(d.size)],
        ["Uploaded", d.uploaded_at ? new Date(d.uploaded_at).toLocaleString() : "—"],
        ["SHA-256", (d.sha256 || "").slice(0, 16) + "…"],
      ];
      for (const [k, v] of rows) {
        infoPane.appendChild(el("div", { style: "margin-bottom:8px" }, [
          el("div", { style: "opacity:0.65;font-size:11px", textContent: k }),
          el("div", { style: "word-break:break-word", textContent: String(v) }),
        ]));
      }
    } catch (_e) { /* ignore */ }
  }

  // ---- Albums View ----
  async function renderAlbumsView(container, actionsEl) {
    actionsEl.appendChild(el("button", {
      className: "btn btn-primary btn-sm",
      textContent: "+ New Album",
      onClick: async () => {
        const title = prompt("New server album name:");
        if (!title || !title.trim()) return;
        try {
          await api("/desktop/api/gallery/albums", { method: "POST", json: { title: title.trim() } });
          renderView();
        } catch (err) { toast(err.message, true); }
      },
    }));
    const data = await api("/desktop/api/gallery/albums");
    document.getElementById("badge-albums").textContent = String((data.albums || []).length);
    if (!data.albums || data.albums.length === 0) {
      container.appendChild(el("div", { className: "card" }, [
        el("h3", { style: "margin-top:0", textContent: "No Server Albums Yet" }),
        el("p", { className: "muted", textContent: "Create an album to curate photos stored in your vault without modifying phone galleries." }),
      ]));
      return;
    }
    const grid = el("div", { className: "album-grid" });
    for (const alb of data.albums) {
      const cover = alb.cover_file_id
        ? el("img", { src: "/desktop/api/gallery/media/" + alb.cover_file_id + "/thumb?size=256", alt: alb.title })
        : el("span", { className: "muted", textContent: "Empty Album" });
      grid.appendChild(el("div", { className: "card album-card", onClick: () => switchView("albums", { albumId: alb.id, albumTitle: alb.title }) }, [
        el("div", { className: "album-cover" }, [cover]),
        el("div", { className: "album-meta" }, [
          el("div", {}, [
            el("strong", { textContent: alb.title }),
            el("div", { className: "muted", textContent: alb.item_count + " items" }),
          ]),
          el("button", {
            className: "btn btn-subtle btn-sm",
            textContent: "Delete",
            onClick: async (ev) => {
              ev.stopPropagation();
              if (!confirm("Delete album '" + alb.title + "'? (Photos remain safely in your library.)")) return;
              await api("/desktop/api/gallery/albums/" + alb.id, { method: "DELETE" });
              renderView();
            },
          }),
        ]),
      ]));
    }
    container.appendChild(grid);
  }

  async function promptAddToAlbum(fileIds) {
    const data = await api("/desktop/api/gallery/albums");
    const root = document.getElementById("modal-root");
    clearNode(root);
    const titleInp = el("input", { className: "input", placeholder: "Or create new album…", style: "width:100%;margin-top:8px" });
    const listBox = el("div", { style: "display:flex;flex-direction:column;gap:6px;margin-top:10px" });
    for (const a of (data.albums || [])) {
      listBox.appendChild(el("button", {
        className: "btn btn-subtle",
        textContent: a.title + " (" + a.item_count + ")",
        onClick: async () => {
          await api("/desktop/api/gallery/albums/" + a.id + "/items", { method: "POST", json: { file_ids: fileIds } });
          root.classList.add("hidden");
          toast("Added " + fileIds.length + " item(s) to " + a.title);
        },
      }));
    }
    root.appendChild(el("div", { className: "modal-card" }, [
      el("h3", { style: "margin-top:0", textContent: "Add " + fileIds.length + " item(s) to Album" }),
      listBox,
      titleInp,
      el("div", { style: "display:flex;gap:8px;justify-content:flex-end;margin-top:14px" }, [
        el("button", { className: "btn btn-subtle", textContent: "Cancel", onClick: () => root.classList.add("hidden") }),
        el("button", {
          className: "btn btn-primary",
          textContent: "Create & Add",
          onClick: async () => {
            if (!titleInp.value.trim()) return;
            const created = await api("/desktop/api/gallery/albums", { method: "POST", json: { title: titleInp.value.trim() } });
            await api("/desktop/api/gallery/albums/" + created.album.id + "/items", { method: "POST", json: { file_ids: fileIds } });
            root.classList.add("hidden");
            toast("Added to " + created.album.title);
          },
        }),
      ]),
    ]));
    root.classList.remove("hidden");
  }

  // ---- Overview ----
  async function renderOverviewView(container, actionsEl) {
    const rt = await api("/desktop/api/runtime/status");
    state.runtime = rt;
    const isRunning = rt.state === "online" || rt.state === "degraded";
    actionsEl.appendChild(el("button", {
      className: isRunning ? "btn btn-subtle btn-sm" : "btn btn-primary btn-sm",
      textContent: isRunning ? "Stop Server" : "Start Server",
      onClick: async () => {
        await api("/desktop/api/runtime/" + (isRunning ? "stop" : "start"), { method: "POST" });
        await refreshRuntimeHeader();
        renderView();
      },
    }));
    actionsEl.appendChild(el("button", {
      className: "btn btn-subtle btn-sm",
      textContent: "Restart",
      onClick: async () => { await api("/desktop/api/runtime/restart", { method: "POST" }); await refreshRuntimeHeader(); renderView(); },
    }));

    container.appendChild(el("div", { className: "cards-grid" }, [
      el("div", { className: "card" }, [el("div", { className: "card-title", textContent: "Server State" }), el("div", { className: "stat-value", textContent: (rt.state || "stopped").toUpperCase() }), el("div", { className: "muted", textContent: "Active uploads: " + (rt.active_uploads || 0) })]),
      el("div", { className: "card" }, [el("div", { className: "card-title", textContent: "Backed-Up Library" }), el("div", { className: "stat-value", textContent: fmtBytes(rt.stats.used_bytes) }), el("div", { className: "muted", textContent: rt.stats.file_count + " files across " + rt.stats.user_count + " user(s)" })]),
      el("div", { className: "card" }, [el("div", { className: "card-title", textContent: "Paired Devices" }), el("div", { className: "stat-value", textContent: String(rt.stats.device_count) }), el("div", { className: "muted", textContent: "Port " + rt.port })]),
      el("div", { className: "card" }, [el("div", { className: "card-title", textContent: "LAN Address" }), el("div", { className: "stat-value", style: "font-size:17px", textContent: rt.preferred_lan_ip || "127.0.0.1" }), el("div", { className: "muted mono", textContent: "TLS: " + (rt.tls_fingerprint || "").slice(0, 16) + "…" })]),
    ]));

    if (rt.error_message) {
      container.appendChild(el("div", { className: "card", style: "border-color:var(--danger);margin-bottom:14px" }, [
        el("strong", { style: "color:var(--danger)", textContent: rt.error_message }),
        rt.hint ? el("p", { className: "muted", style: "margin-top:6px", textContent: rt.hint }) : null,
      ]));
    }
  }

  // ---- Pair Phone ----
  async function renderPairView(container, actionsEl) {
    const snap = await api("/desktop/api/pairing/status");
    const ifaceSel = el("select", { className: "select" });
    for (const iface of (snap.interfaces || [])) {
      ifaceSel.appendChild(el("option", { value: iface.ip, textContent: iface.label }));
    }
    ifaceSel.value = snap.selected_ip || "";
    ifaceSel.addEventListener("change", async () => {
      await api("/desktop/api/pairing/interface", { method: "POST", json: { ip: ifaceSel.value } });
      renderView();
    });

    actionsEl.appendChild(el("button", {
      className: "btn btn-primary btn-sm",
      textContent: snap.active ? "Generate New Code" : "Open Pairing Window (10 min)",
      disabled: !snap.server_running,
      onClick: async () => {
        try {
          await api("/desktop/api/pairing/open", { method: "POST", json: { rotate: true } });
          renderView();
        } catch (err) { toast(err.message, true); }
      },
    }));
    if (snap.active) {
      actionsEl.appendChild(el("button", {
        className: "btn btn-subtle btn-sm",
        textContent: "Cancel Pairing",
        onClick: async () => { await api("/desktop/api/pairing/cancel", { method: "POST" }); renderView(); },
      }));
    }

    const card = el("div", { className: "card" });
    if (!snap.server_running) {
      card.appendChild(el("p", { className: "muted", textContent: "Start the server from Overview before opening phone pairing." }));
      container.appendChild(card);
      return;
    }

    card.appendChild(el("div", { style: "display:flex;gap:10px;align-items:center;margin-bottom:12px;flex-wrap:wrap" }, [
      el("label", { className: "muted", textContent: "Network Adapter / LAN IP:" }),
      ifaceSel,
    ]));

    if (!snap.active || !snap.code) {
      card.appendChild(el("h3", { style: "margin-top:6px", textContent: "Pairing Window Closed" }));
      card.appendChild(el("p", { className: "muted", textContent: "Phones cannot pair until you click Open Pairing Window above." }));
    } else {
      card.appendChild(el("div", { className: "pair-code-box", textContent: snap.code }));
      card.appendChild(el("p", { className: "muted", style: "margin-top:8px", textContent: "Expires in ~" + Math.ceil(snap.remaining_seconds / 60) + " min (auto-closes after 1 successful pair or 5 failures)." }));
      card.appendChild(el("div", { className: "qr-card" }, [
        el("img", { src: "/desktop/api/pairing/qr.svg?ip=" + encodeURIComponent(snap.selected_ip) + "&t=" + Date.now(), alt: "PiPhotos Pairing QR Code", style: "width:220px;height:220px;display:block" }),
      ]));
      card.appendChild(el("p", { className: "muted mono", style: "word-break:break-all", textContent: "Server URL: https://" + snap.selected_ip + ":" + snap.port + " · TLS FP: " + snap.tls_fingerprint }));
      state.pairingTimer = setInterval(async () => {
        try {
          const next = await api("/desktop/api/pairing/status");
          if (!next.active) renderView();
        } catch (_e) { /* ignore */ }
      }, 4000);
    }
    container.appendChild(card);
  }

  // ---- Storage View ----
  async function renderStorageView(container) {
    const s = await api("/desktop/api/storage/summary");
    const mh = s.mount_health || {};
    const pct = s.configured_allocation_bytes > 0 ? Math.min(100, Math.round((s.committed_used_bytes / s.configured_allocation_bytes) * 100)) : 0;

    container.appendChild(el("div", { className: "card", style: "margin-bottom:16px" }, [
      el("h3", { style: "margin-top:0", textContent: "Vault Path: " + s.storage_path }),
      el("div", { className: "bar-track" }, [el("div", { className: "bar-fill", style: "width:" + pct + "%" })]),
      el("p", { className: "muted", textContent: fmtBytes(s.committed_used_bytes) + " committed of " + fmtBytes(s.configured_allocation_bytes) + " vault limit (" + fmtBytes(s.disk_free_bytes) + " free on drive)" }),
      el("p", { className: "muted", style: "margin-top:4px", textContent: "Mount: " + (mh.mounted ? "Healthy & Writable" : "UNAVAILABLE") + " · In-flight: " + fmtBytes(s.reserved_in_flight_bytes) + " · Temp .part files: " + fmtBytes(s.partial_uploads_bytes) }),
      (s.warnings && s.warnings.length) ? el("p", { style: "color:var(--warn);font-weight:600;margin-top:8px", textContent: s.warnings.join(" | ") }) : null,
      el("div", { style: "display:flex;gap:8px;margin-top:12px;flex-wrap:wrap" }, [
        el("button", {
          className: "btn btn-subtle btn-sm",
          textContent: "Adjust Vault Capacity Limit",
          onClick: async () => {
            const gb = prompt("Enter vault limit in GB:", String(Math.max(1, Math.round(s.configured_allocation_bytes / (1024 ** 3)))));
            if (!gb) return;
            const bytes = Math.round(Number(gb) * (1024 ** 3));
            try { await api("/desktop/api/storage/allocation", { method: "POST", json: { allocation_bytes: bytes } }); toast("Updated vault limit"); renderView(); }
            catch (err) { toast(err.message, true); }
          },
        }),
        el("button", {
          className: "btn btn-subtle btn-sm",
          textContent: "Clean Stale Partial Uploads",
          onClick: async () => {
            const res = await api("/desktop/api/storage/cleanup-partials", { method: "POST", json: { max_age_seconds: 86400 } });
            toast("Removed " + res.removed_count + " stale partials (" + fmtBytes(res.reclaimed_bytes) + ")");
            renderView();
          },
        }),
        el("button", {
          className: "btn btn-primary btn-sm",
          textContent: "Move Vault to Another Drive / Folder…",
          onClick: () => openMigrationModal(s),
        }),
      ]),
    ]));
  }

  function openMigrationModal(summary) {
    const root = document.getElementById("modal-root");
    clearNode(root);
    const destInput = el("input", { className: "input", placeholder: "Select destination folder…", style: "flex:1" });
    const statusBox = el("p", { className: "muted", textContent: "All existing files are copied & SHA-256 verified before switching; originals remain untouched until you verify." });
    root.appendChild(el("div", { className: "modal-card" }, [
      el("h3", { style: "margin-top:0", textContent: "Relocate Storage Vault" }),
      el("p", { className: "muted", textContent: "Current folder: " + summary.storage_path }),
      el("div", { style: "display:flex;gap:8px;margin:12px 0" }, [
        destInput,
        (window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder)
          ? el("button", { className: "btn btn-subtle btn-sm", textContent: "Browse…", onClick: async () => { const p = await window.pywebview.api.pick_folder("Select Destination Vault Folder"); if (p) destInput.value = p; } })
          : null,
      ]),
      statusBox,
      el("div", { style: "display:flex;gap:8px;justify-content:flex-end;margin-top:14px" }, [
        el("button", { className: "btn btn-subtle", textContent: "Cancel", onClick: () => root.classList.add("hidden") }),
        el("button", {
          className: "btn btn-primary",
          textContent: "Verify & Migrate",
          onClick: async () => {
            try {
              const pf = await api("/desktop/api/storage/migrate/preflight", { method: "POST", json: { target_dir: destInput.value.trim() } });
              statusBox.textContent = "Preflight OK (" + pf.file_count + " files, " + fmtBytes(pf.total_bytes) + "). Migrating…";
              const res = await api("/desktop/api/storage/migrate/start", { method: "POST", json: { target_dir: destInput.value.trim(), run_sync: true } });
              toast("Migrated " + res.result.verified_files + " files cleanly!");
              root.classList.add("hidden");
              await refreshRuntimeHeader();
              renderView();
            } catch (err) {
              statusBox.textContent = "Error: " + err.message;
              toast(err.message, true);
            }
          },
        }),
      ]),
    ]));
    root.classList.remove("hidden");
  }

  // ---- Users & Roles ----
  async function renderUsersView(container, actionsEl) {
    actionsEl.appendChild(el("button", {
      className: "btn btn-primary btn-sm",
      textContent: "+ Add / Invite User",
      onClick: async () => {
        const name = prompt("Display name for new user:");
        if (!name || !name.trim()) return;
        const gbStr = prompt("Quota in GB (leave 0 for unlimited inside vault):", "50");
        const gb = Number(gbStr || 50);
        try {
          const res = await api("/desktop/api/admin/users", { method: "POST", json: { display_name: name.trim(), role: "member", quota_bytes: gb > 0 ? gb * (1024 ** 3) : 0, unlimited: gb <= 0 } });
          showInviteModal(name.trim(), res);
          renderView();
        } catch (err) { toast(err.message, true); }
      },
    }));

    const data = await api("/desktop/api/admin/users");
    const tbl = el("table", { className: "table" }, [
      el("thead", {}, [el("tr", {}, [el("th", { textContent: "User" }), el("th", { textContent: "Role" }), el("th", { textContent: "Status" }), el("th", { textContent: "Usage / Quota" }), el("th", { textContent: "Devices" }), el("th", { textContent: "Actions" })])]),
    ]);
    const tbody = el("tbody");
    for (const u of (data.users || [])) {
      const qLabel = u.quota_bytes > 0 ? fmtBytes(u.quota_bytes) : "Unlimited";
      tbody.appendChild(el("tr", {}, [
        el("td", { textContent: u.display_name }),
        el("td", { textContent: u.role }),
        el("td", { textContent: u.status }),
        el("td", { textContent: fmtBytes(u.used_bytes) + " / " + qLabel }),
        el("td", { textContent: String(u.device_count) }),
        el("td", {}, [el("div", { style: "display:flex;gap:6px;flex-wrap:wrap" }, [
          el("button", { className: "btn btn-subtle btn-sm", textContent: "Invite QR", onClick: async () => { try { const r = await api("/desktop/api/admin/users/" + u.id + "/invite", { method: "POST" }); showInviteModal(u.display_name, r); } catch (e) { toast(e.message, true); } } }),
          el("button", { className: "btn btn-subtle btn-sm", textContent: "Switch View", onClick: async () => {
            try {
              const sw = await api("/desktop/api/auth/switch-user", { method: "POST", json: { user_id: u.id } });
              state.session = sw; state.csrfToken = sw.csrf_token;
              toast("Switched local gallery view to " + sw.user_name);
              await afterLogin();
            } catch (e) { toast(e.message, true); }
          } }),
          u.status === "pending_deletion"
            ? el("button", { className: "btn btn-primary btn-sm", textContent: "Restore", onClick: async () => { await api("/desktop/api/admin/users/" + u.id + "/restore", { method: "POST" }); renderView(); } })
            : el("button", { className: "btn btn-danger btn-sm", textContent: "Remove", onClick: async () => { try { await api("/desktop/api/admin/users/" + u.id, { method: "DELETE" }); toast("Scheduled user removal (7d grace)"); renderView(); } catch (e) { toast(e.message, true); } } }),
        ])]),
      ]));
    }
    tbl.appendChild(tbody);
    container.appendChild(el("div", { className: "card" }, [tbl]));
  }

  function showInviteModal(displayName, inviteRes) {
    const root = document.getElementById("modal-root");
    clearNode(root);
    root.appendChild(el("div", { className: "modal-card" }, [
      el("h3", { style: "margin-top:0", textContent: "Invite for " + displayName }),
      el("div", { className: "pair-code-box", textContent: inviteRes.invite_code }),
      el("div", { className: "qr-card" }, [
        el("img", { src: "data:image/svg+xml;charset=utf-8," + encodeURIComponent(inviteRes.qr_svg), alt: "Invite QR", style: "width:220px;height:220px;display:block" }),
      ]),
      el("p", { className: "muted", textContent: "Single-use invite valid 24 hours. Family members only see their own private library." }),
      el("button", { className: "btn btn-primary", textContent: "Done", onClick: () => root.classList.add("hidden") }),
    ]));
    root.classList.remove("hidden");
  }

  // ---- Devices ----
  async function renderDevicesView(container) {
    const data = await api("/desktop/api/admin/devices");
    if (!data.devices || data.devices.length === 0) {
      container.appendChild(el("div", { className: "card" }, [el("p", { className: "muted", textContent: "No phones are currently paired. Use Pair Phone to connect a device." })]));
      return;
    }
    const tbl = el("table", { className: "table" }, [
      el("thead", {}, [el("tr", {}, [el("th", { textContent: "Device" }), el("th", { textContent: "Owner" }), el("th", { textContent: "Role" }), el("th", { textContent: "Backed-up Files" }), el("th", { textContent: "Actions" })])]),
    ]);
    const tbody = el("tbody");
    for (const d of data.devices) {
      tbody.appendChild(el("tr", {}, [
        el("td", { textContent: d.name + " (" + d.model + ")" }),
        el("td", { textContent: d.user_name }),
        el("td", { textContent: d.role }),
        el("td", { textContent: d.file_count + " files · " + fmtBytes(d.bytes_used) }),
        el("td", {}, [el("div", { style: "display:flex;gap:6px" }, [
          el("button", { className: "btn btn-subtle btn-sm", textContent: "Rename", onClick: async () => {
            const nn = prompt("Device display name:", d.name);
            if (!nn || !nn.trim()) return;
            await api("/desktop/api/admin/devices/" + d.id, { method: "PATCH", json: { name: nn.trim() } });
            renderView();
          } }),
          el("button", { className: "btn btn-danger btn-sm", textContent: "Revoke", onClick: async () => {
            if (!confirm("Revoke access for '" + d.name + "'? All backed-up photos stay safely in your vault.")) return;
            await api("/desktop/api/admin/devices/" + d.id, { method: "DELETE" });
            toast("Device revoked (photos preserved)");
            renderView();
          } }),
        ])]),
      ]));
    }
    tbl.appendChild(tbody);
    container.appendChild(el("div", { className: "card" }, [tbl]));
  }

  // ---- Activity & Diagnostics ----
  async function renderActivityView(container, actionsEl) {
    actionsEl.appendChild(el("button", {
      className: "btn btn-primary btn-sm",
      textContent: "Export Redacted Diagnostics",
      onClick: async () => {
        const res = await api("/desktop/api/diagnostics/export", { method: "POST", json: {} });
        toast("Diagnostics saved cleanly: " + res.path);
      },
    }));
    const data = await api("/desktop/api/activity?limit=80");
    const list = el("div", { className: "card" });
    if (!data.events || data.events.length === 0) {
      list.appendChild(el("p", { className: "muted", textContent: "No recent server events logged yet." }));
    } else {
      for (const ev of data.events) {
        list.appendChild(el("div", { style: "padding:8px 0;border-bottom:1px solid var(--border);font-size:13px" }, [
          el("span", { className: "muted mono", style: "margin-right:10px", textContent: (ev.timestamp || "").slice(0, 19).replace("T", " ") }),
          el("strong", { style: "margin-right:8px", textContent: "[" + ev.kind + "]" }),
          el("span", { textContent: ev.message }),
        ]));
      }
    }
    container.appendChild(list);
  }

  // ---- Settings & Export Hooks ----
  async function renderSettingsView(container) {
    const rt = await api("/desktop/api/runtime/status");
    const modeSel = el("select", { className: "select" }, [
      el("option", { value: "smart", textContent: "Smart (Keep PC awake during active phone uploads)" }),
      el("option", { value: "always", textContent: "Always keep system awake while server is running" }),
      el("option", { value: "follow_windows", textContent: "Follow normal Windows sleep schedule" }),
    ]);
    modeSel.value = rt.power_mode ? rt.power_mode.mode : "smart";
    modeSel.addEventListener("change", async () => {
      await api("/desktop/api/settings/power-mode", { method: "POST", json: { mode: modeSel.value } });
      toast("Power sleep mode updated");
    });

    const autoCheck = el("input", { type: "checkbox", checked: Boolean(rt.autostart && rt.autostart.enabled) });
    autoCheck.addEventListener("change", async () => {
      await api("/desktop/api/settings/autostart", { method: "POST", json: { enabled: autoCheck.checked } });
      toast(autoCheck.checked ? "Windows startup launch enabled" : "Windows startup launch disabled");
    });

    container.appendChild(el("div", { className: "two-col" }, [
      el("div", { className: "card" }, [
        el("h3", { style: "margin-top:0", textContent: "Windows Behavior" }),
        el("label", { style: "display:block;font-size:13px;font-weight:600;margin-bottom:6px", textContent: "Sleep & Power Assertion Policy" }),
        modeSel,
        el("label", { style: "display:flex;align-items:center;gap:8px;margin-top:14px;cursor:pointer" }, [autoCheck, el("span", { textContent: "Launch PiPhotos minimized to tray when signing in to Windows" })]),
        (window.pywebview && window.pywebview.api && window.pywebview.api.open_data_folder)
          ? el("button", { className: "btn btn-subtle btn-sm", style: "margin-top:14px", textContent: "Open Data Folder in Explorer", onClick: () => window.pywebview.api.open_data_folder() })
          : null,
      ]),
      el("div", { className: "card" }, [
        el("h3", { style: "margin-top:0", textContent: "Setup & Maintenance" }),
        el("p", { className: "muted", textContent: "Re-open setup assistant or manage full vault backup." }),
        el("div", { style: "display:flex;gap:8px;margin-top:12px;flex-wrap:wrap" }, [
          el("button", { className: "btn btn-subtle btn-sm", textContent: "Re-run Setup Assistant", onClick: () => openSetupWizardModal() }),
        ]),
        el("div", { id: "backup-export-slot", style: "margin-top:14px" }),
      ]),
    ]));
    if (typeof window.__piphotosRenderBackupSlot === "function") {
      window.__piphotosRenderBackupSlot(document.getElementById("backup-export-slot"), api, el, toast);
    }
  }

  // ---- Setup Wizard Modal ----
  async function openSetupWizardModal() {
    const info = await api("/desktop/api/setup/status");
    const root = document.getElementById("modal-root");
    clearNode(root);
    const existing = info.existing_installations || [];
    const draft = info.draft || {};
    const nameInp = el("input", { className: "input", value: draft.server_name || "Home Vault", style: "width:100%" });
    const ownerInp = el("input", { className: "input", value: draft.owner_name || "Owner", style: "width:100%" });
    const portInp = el("input", { className: "input", type: "number", value: String(draft.port || 8443), style: "width:120px" });
    const storageInp = el("input", { className: "input", value: draft.storage_dir || "", style: "flex:1" });
    const allocInp = el("input", { className: "input", type: "number", value: String(Math.max(1, Math.round((draft.allocation_bytes || 50 * 1024 ** 3) / (1024 ** 3)))), style: "width:120px" });
    const drivesBox = el("div", { style: "margin:10px 0" });

    for (const d of (info.drives || [])) {
      drivesBox.appendChild(el("div", {
        className: "drive-option",
        onClick: () => {
          storageInp.value = d.suggested_storage_dir;
          allocInp.value = String(Math.max(1, Math.round(d.recommended_allocation_bytes / (1024 ** 3))));
        },
      }, [
        el("div", {}, [el("strong", { textContent: d.root + " (" + d.label + " · " + d.filesystem + ")" }), el("div", { className: "muted", textContent: fmtBytes(d.free_bytes) + " free of " + fmtBytes(d.total_bytes) })]),
        el("span", { className: "btn btn-subtle btn-sm", textContent: "Use Drive" }),
      ]));
    }

    const existingCard = existing.length > 0
      ? el("div", { className: "card", style: "margin-bottom:12px;border-color:var(--accent)" }, [
          el("strong", { textContent: "Existing PiPhotos Vault Detected (" + existing[0].server_name + ")" }),
          el("p", { className: "muted", textContent: existing[0].file_count + " backed-up items, " + existing[0].device_count + " paired device(s) at " + existing[0].data_dir }),
          el("button", {
            className: "btn btn-primary btn-sm",
            style: "margin-top:8px",
            textContent: "Use Existing Vault (Keep Photos, Devices & Certificates)",
            onClick: async () => {
              await api("/desktop/api/setup/apply", { method: "POST", json: { mode: "use_existing", confirm_use_existing: true, data_dir: existing[0].data_dir, storage_dir: existing[0].storage_dir, server_name: existing[0].server_name, port: existing[0].port } });
              root.classList.add("hidden");
              toast("Existing vault attached cleanly");
              await refreshRuntimeHeader();
              renderView();
            },
          }),
        ])
      : null;

    root.appendChild(el("div", { className: "modal-card" }, [
      el("h2", { style: "margin-top:0", textContent: "PiPhotos Vault Setup" }),
      existingCard,
      el("label", { className: "muted", textContent: "Select Recommended Storage Drive:" }),
      drivesBox,
      el("div", { style: "display:grid;gap:8px;margin-top:8px" }, [
        el("div", {}, [el("label", { className: "muted", textContent: "Server Name" }), nameInp]),
        el("div", {}, [el("label", { className: "muted", textContent: "Owner Display Name" }), ownerInp]),
        el("div", {}, [el("label", { className: "muted", textContent: "Photo Storage Folder" }), el("div", { style: "display:flex;gap:8px" }, [
          storageInp,
          (window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder)
            ? el("button", { className: "btn btn-subtle btn-sm", textContent: "Browse…", onClick: async () => { const p = await window.pywebview.api.pick_folder("Choose Photo Storage Folder"); if (p) storageInp.value = p; } })
            : null,
        ])]),
        el("div", { style: "display:flex;gap:14px" }, [
          el("div", {}, [el("label", { className: "muted", textContent: "Vault Limit (GB)" }), allocInp]),
          el("div", {}, [el("label", { className: "muted", textContent: "Port" }), portInp]),
        ]),
      ]),
      el("div", { style: "display:flex;gap:8px;justify-content:flex-end;margin-top:16px" }, [
        info.is_configured ? el("button", { className: "btn btn-subtle", textContent: "Close", onClick: () => root.classList.add("hidden") }) : null,
        el("button", {
          className: "btn btn-primary",
          textContent: "Finish Setup & Start Server",
          onClick: async () => {
            try {
              await api("/desktop/api/setup/apply", {
                method: "POST",
                json: {
                  mode: info.is_configured ? "use_existing" : "fresh",
                  confirm_use_existing: Boolean(info.is_configured),
                  server_name: nameInp.value.trim(),
                  owner_name: ownerInp.value.trim(),
                  storage_dir: storageInp.value.trim(),
                  port: Number(portInp.value || 8443),
                  allocation_bytes: Math.max(1, Number(allocInp.value || 10)) * (1024 ** 3),
                },
              });
              root.classList.add("hidden");
              toast("Vault setup complete & server started");
              await refreshRuntimeHeader();
              renderView();
            } catch (err) { toast(err.message, true); }
          },
        }),
      ]),
    ]));
    root.classList.remove("hidden");
  }

  async function triggerDesktopImportMenu() {
    if (!window.pywebview || !window.pywebview.api || typeof window.__piphotosStartImport !== "function") {
      toast("PC import dialog helper becomes active when running inside the PiPhotos desktop shell.");
      return;
    }
    await window.__piphotosStartImport(api, toast, () => renderView());
  }

  // ---- Wire Global Listeners & Start ----
  document.addEventListener("DOMContentLoaded", async () => {
    for (const btn of document.querySelectorAll(".nav-btn")) {
      btn.addEventListener("click", () => switchView(btn.getAttribute("data-view")));
    }
    document.getElementById("btn-theme-toggle").addEventListener("click", () => {
      const order = ["system", "light", "dark"];
      const next = order[(order.indexOf(state.theme) + 1) % order.length];
      applyTheme(next);
      toast("Theme: " + next);
    });
    document.getElementById("btn-signout").addEventListener("click", async () => {
      try { await api("/desktop/api/auth/logout", { method: "POST" }); } catch (_e) { /* ignore */ }
      state.session = null; state.csrfToken = null;
      updateSidebarSessionUI();
      showAuthModal("Signed out cleanly.");
    });

    // Lightbox actions
    document.getElementById("lightbox-backdrop").addEventListener("click", closeLightbox);
    document.getElementById("lb-close-btn").addEventListener("click", closeLightbox);
    document.getElementById("lb-prev-btn").addEventListener("click", () => { if (state.lightboxIdx > 0) { state.lightboxIdx -= 1; renderLightboxItem(); } });
    document.getElementById("lb-next-btn").addEventListener("click", () => { if (state.lightboxIdx + 1 < state.items.length) { state.lightboxIdx += 1; renderLightboxItem(); } });
    document.getElementById("lb-download-btn").addEventListener("click", () => {
      const item = state.items[state.lightboxIdx];
      if (item) window.location.assign("/desktop/api/gallery/media/" + item.id + "/content?download=1");
    });
    document.getElementById("lb-fav-btn").addEventListener("click", async () => {
      const item = state.items[state.lightboxIdx];
      if (!item) return;
      const next = !item.is_favorite;
      await api("/desktop/api/gallery/favorites/" + item.id, { method: next ? "POST" : "DELETE" });
      item.is_favorite = next;
      document.getElementById("lb-fav-btn").textContent = next ? "★ Favourited" : "☆ Favourite";
      toast(next ? "Added to Favourites" : "Removed from Favourites");
    });
    document.getElementById("lb-album-btn").addEventListener("click", () => {
      const item = state.items[state.lightboxIdx];
      if (item) promptAddToAlbum([item.id]);
    });
    document.getElementById("lb-bin-btn").addEventListener("click", async () => {
      const item = state.items[state.lightboxIdx];
      if (!item) return;
      await api("/desktop/api/gallery/bin/move", { method: "POST", json: { file_ids: [item.id] } });
      closeLightbox();
      toast("Moved to Server Bin (phone copy untouched)");
      renderView();
    });
    document.addEventListener("keydown", (ev) => {
      if (state.lightboxIdx < 0) return;
      if (ev.key === "Escape") closeLightbox();
      else if (ev.key === "ArrowLeft" && state.lightboxIdx > 0) { state.lightboxIdx -= 1; renderLightboxItem(); }
      else if (ev.key === "ArrowRight" && state.lightboxIdx + 1 < state.items.length) { state.lightboxIdx += 1; renderLightboxItem(); }
    });

    // Wait briefly if pywebviewready fires cleanly, otherwise try immediately
    if (window.pywebview) {
      if (await tryBootstrapSession()) await afterLogin();
      else showAuthModal();
    } else {
      let handledByReady = false;
      window.addEventListener("pywebviewready", async () => {
        handledByReady = true;
        if (!state.session && await tryBootstrapSession()) await afterLogin();
        else if (!state.session) showAuthModal();
      }, { once: true });
      if (await tryBootstrapSession()) await afterLogin();
      else {
        setTimeout(() => { if (!handledByReady && !state.session) showAuthModal(); }, 350);
      }
    }
  });
})();
