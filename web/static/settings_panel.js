// settings_panel.js — Tab "Settings" với sidebar dọc.
// Section đầu: cấu hình proxy pool (repeater nhiều proxy URL để xoay vòng).
//
// Nguồn dữ liệu: backend Settings Store qua /api/proxy/pool (GET/POST) +
// /api/proxy/test-all. KHÔNG dùng localStorage cho config (theo project rules).
(function () {
  "use strict";

  // ── Auth helper (reuse pattern app.js/hme.js) ──────────────────────────
  function api(path, opts) {
    opts = opts || {};
    var token =
      (window.GptUi && window.GptUi.getAuthToken && window.GptUi.getAuthToken()) || "";
    var headers = Object.assign(
      { "Content-Type": "application/json" },
      token ? { "X-API-Token": token } : {},
      opts.headers || {}
    );
    return fetch(path, Object.assign({}, opts, { headers: headers })).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) {
          throw new Error("HTTP " + r.status + ": " + t);
        });
      }
      return r.json();
    });
  }

  var $ = function (id) { return document.getElementById(id); };

  function escHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // Mask credential khi hiển thị trạng thái (user:pass@host → ***@host)
  function maskProxy(url) {
    if (!url) return "direct";
    var m = String(url).match(/^([a-z][a-z0-9+.-]*):\/\/([^@/]+)@(.+)$/i);
    return m ? m[1] + "://***@" + m[3] : url;
  }

  // ── State ──────────────────────────────────────────────────────────────
  var state = {
    rows: [],          // [{id, value}] — danh sách proxy đang edit
    mode: "round_robin",
    lastResults: null, // map proxy → {ok, public_ip, detail}
    loaded: false,
    busy: false,
  };
  var _rowSeq = 0;

  var dom = {};

  function cacheDom() {
    dom.section = $("settings-section-proxies");
    dom.rowsHost = $("proxy-pool-rows");
    dom.modeSelect = $("proxy-pool-mode");
    dom.summary = $("proxy-pool-summary");
    dom.btnAdd = $("proxy-pool-add");
    dom.btnPaste = $("proxy-pool-paste");
    dom.btnTestAll = $("proxy-pool-test-all");
    dom.btnSave = $("proxy-pool-save");
    dom.statusLine = $("proxy-pool-status");
    dom.loginViaProxy = $("proxy-login-via-proxy");
    // Paste modal
    dom.pasteModal = $("proxy-paste-modal");
    dom.pasteTextarea = $("proxy-paste-textarea");
    dom.pasteClose = $("proxy-paste-close");
    dom.pasteCancel = $("proxy-paste-cancel");
    dom.pasteApply = $("proxy-paste-apply");
    // Sidebar
    dom.navItems = Array.prototype.slice.call(
      document.querySelectorAll("#tab-settings .settings-nav-item")
    );
    dom.panes = Array.prototype.slice.call(
      document.querySelectorAll("#tab-settings [data-settings-pane]")
    );
    // Telegram section
    dom.tgBotToken = $("telegram-bot-token");
    dom.tgWorkerChatIds = $("telegram-worker-chat-ids");
    dom.tgWorkerCount = $("telegram-worker-count");
    dom.tgAdminChatId = $("tg-admin-chat-id");
    dom.tgSave = $("telegram-save");
    dom.tgTest = $("telegram-test");
    dom.tgStatus = $("telegram-status");
    dom.tgBadge = $("telegram-status-badge");
    dom.tgDiscover = $("telegram-discover");
    dom.tgDiscoverList = $("telegram-discover-list");
  }

  // ── Sidebar section switching ────────────────────────────────────────────
  function activateSection(sectionId) {
    dom.navItems.forEach(function (btn) {
      var on = btn.dataset.settingsSection === sectionId;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    dom.panes.forEach(function (pane) {
      pane.classList.toggle("active", pane.dataset.settingsPane === sectionId);
    });
  }

  // ── Row rendering ──────────────────────────────────────────────────────
  function makeRow(value) {
    return { id: "pp-" + _rowSeq++, value: value || "" };
  }

  function renderRows() {
    if (state.rows.length === 0) {
      dom.rowsHost.innerHTML =
        '<div class="proxy-pool-empty muted">Chưa có proxy nào. Bấm "Thêm proxy" hoặc "Dán hàng loạt".</div>';
      updateSummary();
      return;
    }
    var html = state.rows
      .map(function (row, idx) {
        var res = state.lastResults ? state.lastResults[row.value.trim()] : null;
        var dotCls = "proxy-dot";
        var statusTxt = "";
        if (res) {
          if (res.ok) {
            dotCls = "proxy-dot proxy-dot-ok";
            statusTxt = res.public_ip ? "IP " + escHtml(res.public_ip) : "live";
          } else {
            dotCls = "proxy-dot proxy-dot-fail";
            statusTxt = "dead";
          }
        }
        return (
          '<div class="proxy-pool-row" data-row-id="' + row.id + '">' +
            '<span class="proxy-pool-index">' + (idx + 1) + "</span>" +
            '<span class="' + dotCls + '" title="' + escHtml(statusTxt || "chưa test") + '"></span>' +
            '<input type="text" class="proxy-pool-input" data-row-id="' + row.id + '"' +
              ' value="' + escHtml(row.value) + '"' +
              ' placeholder="http://user:pass@host:port" spellcheck="false" autocomplete="off" />' +
            '<span class="proxy-pool-row-status">' + escHtml(statusTxt) + "</span>" +
            '<button class="icon-btn icon-danger proxy-pool-remove" data-row-id="' + row.id +
              '" type="button" title="Xoá" aria-label="Xoá proxy">' +
              (window.GptUi ? window.GptUi.icon("remove") : "×") +
            "</button>" +
          "</div>"
        );
      })
      .join("");
    dom.rowsHost.innerHTML = html;
    updateSummary();
  }

  function updateSummary() {
    var total = state.rows.filter(function (r) { return r.value.trim(); }).length;
    var live = 0;
    var dead = 0;
    if (state.lastResults) {
      state.rows.forEach(function (r) {
        var res = state.lastResults[r.value.trim()];
        if (res) { res.ok ? live++ : dead++; }
      });
    }
    var txt = total + " proxy";
    if (state.lastResults) txt += " · " + live + " live · " + dead + " dead";
    dom.summary.textContent = txt;
    dom.summary.className = "badge " + (dead > 0 ? "badge-warn" : (live > 0 ? "badge-success" : "badge-muted"));
  }

  // Sync giá trị từ input DOM về state (trước khi save/test)
  function syncRowsFromDom() {
    var inputs = dom.rowsHost.querySelectorAll(".proxy-pool-input");
    Array.prototype.forEach.call(inputs, function (inp) {
      var row = state.rows.find(function (r) { return r.id === inp.dataset.rowId; });
      if (row) row.value = inp.value;
    });
  }

  function collectProxies() {
    syncRowsFromDom();
    var seen = {};
    var out = [];
    state.rows.forEach(function (r) {
      var v = r.value.trim();
      if (v && !seen[v]) { seen[v] = 1; out.push(v); }
    });
    return out;
  }

  function setStatus(text, kind) {
    dom.statusLine.textContent = text || "";
    dom.statusLine.className = "proxy-pool-status muted" + (kind ? " proxy-pool-status-" + kind : "");
  }

  // ── login_via_proxy toggle (captcha kill-switch) ───────────────────────
  function loadLoginViaProxy() {
    if (!dom.loginViaProxy) return;
    // 404 = key chưa set → mặc định bật (true).
    api("/api/settings/proxy.login_via_proxy")
      .then(function (data) {
        dom.loginViaProxy.checked = data.value !== false;
      })
      .catch(function () {
        dom.loginViaProxy.checked = true;
      });
  }

  function saveLoginViaProxy() {
    if (!dom.loginViaProxy) return;
    var val = !!dom.loginViaProxy.checked;
    api("/api/settings/proxy.login_via_proxy", {
      method: "PUT",
      body: JSON.stringify({ value: val }),
    })
      .then(function () {
        setStatus("Đăng nhập UPI qua proxy: " + (val ? "BẬT" : "TẮT (Step1 direct)"), "ok");
      })
      .catch(function (err) {
        setStatus("Lưu toggle thất bại: " + err.message, "fail");
        dom.loginViaProxy.checked = !val;  // revert UI nếu lưu fail
      });
  }

  // ── Load from backend ──────────────────────────────────────────────────
  function load() {
    loadLoginViaProxy();
    return api("/api/proxy/pool")
      .then(function (data) {
        state.mode = data.rotation_mode || "round_robin";
        dom.modeSelect.value = state.mode;
        var proxies = data.proxies || [];
        state.rows = proxies.map(function (p) { return makeRow(p); });
        if (state.rows.length === 0) state.rows.push(makeRow(""));
        state.loaded = true;
        renderRows();
        var rt = data.runtime || {};
        if (rt.total) {
          setStatus("Đã lưu " + rt.total + " proxy · " + (rt.live || 0) + " live.", null);
        }
      })
      .catch(function (err) {
        setStatus("Load thất bại: " + err.message, "fail");
      });
  }

  // ── Save ───────────────────────────────────────────────────────────────
  function save() {
    if (state.busy) return;
    var proxies = collectProxies();
    state.busy = true;
    dom.btnSave.disabled = true;
    setStatus("Đang lưu…", null);
    api("/api/proxy/pool", {
      method: "POST",
      body: JSON.stringify({ proxies: proxies, rotation_mode: dom.modeSelect.value }),
    })
      .then(function (data) {
        state.mode = data.rotation_mode;
        // Normalize lại danh sách theo backend (đã dedupe)
        state.rows = (data.proxies || []).map(function (p) { return makeRow(p); });
        if (state.rows.length === 0) state.rows.push(makeRow(""));
        state.lastResults = null;
        renderRows();
        var extra = data.settings_persist_error ? " (cảnh báo: " + data.settings_persist_error + ")" : "";
        setStatus("Đã lưu " + proxies.length + " proxy." + extra, data.settings_persist_error ? "fail" : "ok");
      })
      .catch(function (err) {
        setStatus("Lưu thất bại: " + err.message, "fail");
      })
      .finally(function () {
        state.busy = false;
        dom.btnSave.disabled = false;
      });
  }

  // ── Test All ─────────────────────────────────────────────────────────────
  function testAll() {
    if (state.busy) return;
    var proxies = collectProxies();
    if (proxies.length === 0) {
      setStatus("Không có proxy để test.", "fail");
      return;
    }
    state.busy = true;
    dom.btnTestAll.disabled = true;
    setStatus("Đang test " + proxies.length + " proxy…", null);
    api("/api/proxy/test-all", {
      method: "POST",
      body: JSON.stringify({ proxies: proxies }),
    })
      .then(function (data) {
        var map = {};
        (data.results || []).forEach(function (item) {
          map[item.proxy] = item;
        });
        state.lastResults = map;
        renderRows();
        setStatus(
          "Test xong: " + (data.live || 0) + " live / " + (data.dead || 0) + " dead / " + (data.total || 0) + " tổng.",
          (data.dead || 0) > 0 ? "fail" : "ok"
        );
      })
      .catch(function (err) {
        setStatus("Test thất bại: " + err.message, "fail");
      })
      .finally(function () {
        state.busy = false;
        dom.btnTestAll.disabled = false;
      });
  }

  // ── Telegram section ─────────────────────────────────────────────────
  var tgState = { loaded: false, busy: false };

  function setTgStatus(text, kind) {
    if (!dom.tgStatus) return;
    dom.tgStatus.textContent = text || "";
    dom.tgStatus.className = "proxy-pool-status muted" + (kind ? " proxy-pool-status-" + kind : "");
  }

  function setTgBadge(configured) {
    if (!dom.tgBadge) return;
    dom.tgBadge.textContent = configured ? "đã cấu hình" : "chưa cấu hình";
    dom.tgBadge.className = "badge " + (configured ? "badge-success" : "badge-muted");
  }

  function parseWorkerChatIds() {
    // Textarea nhiều dòng → list, trim từng dòng, bỏ dòng rỗng.
    return dom.tgWorkerChatIds.value
      .split("\n")
      .map(function (s) { return s.trim(); })
      .filter(Boolean);
  }

  function updateWorkerCount() {
    if (!dom.tgWorkerCount) return;
    dom.tgWorkerCount.textContent = parseWorkerChatIds().length + " nhóm";
  }

  function telegramConfigPayload() {
    // Không gửi chat_id từ client — server tự set telegram.chat_id = worker[0].
    return {
      bot_token: dom.tgBotToken.value.trim(),
      worker_chat_ids: parseWorkerChatIds(),
      admin_chat_id: dom.tgAdminChatId.value.trim(),
    };
  }

  // Snapshot config đã persist (load/save) — formDirty so sánh với form hiện tại.
  function snapshotTelegram() {
    return JSON.stringify(telegramConfigPayload());
  }

  function formDirty() {
    // Chưa từng load/save (saved=null) → coi như dirty (bắt Save để token applied
    // server-side trước khi quét). Khác snapshot → dirty.
    return tgState.saved == null || snapshotTelegram() !== tgState.saved;
  }

  function loadTelegram() {
    if (!dom.tgBotToken) return Promise.resolve();
    return api("/api/telegram/config")
      .then(function (data) {
        dom.tgBotToken.value = data.bot_token || "";
        var workers = data.worker_chat_ids
          || (data.chat_id ? [data.chat_id] : []);
        dom.tgWorkerChatIds.value = workers.join("\n");
        updateWorkerCount();
        dom.tgAdminChatId.value = data.admin_chat_id || "";
        setTgBadge(!!data.configured);
        tgState.loaded = true;
        tgState.saved = snapshotTelegram();
      })
      .catch(function (err) {
        setTgStatus("Load thất bại: " + err.message, "fail");
      });
  }

  function saveTelegram() {
    if (tgState.busy) return;
    tgState.busy = true;
    dom.tgSave.disabled = true;
    setTgStatus("Đang lưu…", null);
    api("/api/telegram/config", {
      method: "POST",
      body: JSON.stringify(telegramConfigPayload()),
    })
      .then(function (data) {
        setTgBadge(!!data.configured);
        tgState.saved = snapshotTelegram();
        var extra = data.persist_error ? " (cảnh báo: " + data.persist_error + ")" : "";
        setTgStatus("Đã lưu." + extra, data.persist_error ? "fail" : "ok");
      })
      .catch(function (err) {
        setTgStatus("Lưu thất bại: " + err.message, "fail");
      })
      .finally(function () {
        tgState.busy = false;
        dom.tgSave.disabled = false;
      });
  }

  function testTelegram() {
    if (tgState.busy) return;
    tgState.busy = true;
    dom.tgTest.disabled = true;
    setTgStatus("Đang gửi test…", null);
    // Lưu trước rồi test để dùng giá trị mới nhất.
    api("/api/telegram/config", {
      method: "POST",
      body: JSON.stringify(telegramConfigPayload()),
    })
      .then(function () { return api("/api/telegram/test", { method: "POST" }); })
      .then(function () { setTgStatus("Đã gửi tin test — kiểm tra Telegram.", "ok"); })
      .catch(function (err) { setTgStatus("Test thất bại: " + err.message, "fail"); })
      .finally(function () {
        tgState.busy = false;
        dom.tgTest.disabled = false;
      });
  }

  // ── Bot group discovery ──────────────────────────────────────────────────
  var DISCOVER_WARNINGS = {
    webhook_active: "Bot đang dùng webhook — tắt webhook để quét bằng getUpdates.",
    no_token: "Chưa có bot token — nhập token rồi Lưu trước khi quét.",
    api_error: "Lỗi gọi Telegram API — thử lại sau.",
    scan_in_progress: "Đang quét, đợi chút rồi thử lại.",
  };

  function checkedIds() {
    if (!dom.tgDiscoverList) return [];
    return Array.prototype.slice
      .call(dom.tgDiscoverList.querySelectorAll('input[type="checkbox"]:checked'))
      .map(function (cb) { return cb.value; });
  }

  function applyDiscoverSelection() {
    // Gom checked + union hiện có, dedup (Set), loại admin id, cap 20 — khớp
    // server max_length=20 + admin-distinct. Client tự làm (không có sẵn JS reuse).
    var admin = dom.tgAdminChatId.value.trim();
    var merged = Array.from(new Set(parseWorkerChatIds().concat(checkedIds())))
      .filter(function (id) { return id && id !== admin; })
      .slice(0, 20);
    dom.tgWorkerChatIds.value = merged.join("\n");
    updateWorkerCount();
    setTgStatus("Đã chọn " + merged.length + " nhóm. Nhớ bấm Lưu.", null);
  }

  function renderDiscoverList(chats, warning) {
    if (!dom.tgDiscoverList) return;
    dom.tgDiscoverList.replaceChildren();
    if (warning) {
      var w = document.createElement("div");
      w.className = "input-hint";
      w.textContent = DISCOVER_WARNINGS[warning] || ("Cảnh báo: " + warning);
      dom.tgDiscoverList.appendChild(w);
      return;
    }
    chats = chats || [];
    if (!chats.length) {
      var empty = document.createElement("div");
      empty.className = "input-hint";
      empty.textContent =
        "Không thấy nhóm nào — thêm bot vào nhóm / gõ /start rồi quét lại.";
      dom.tgDiscoverList.appendChild(empty);
      return;
    }
    var have = new Set(parseWorkerChatIds());
    chats.forEach(function (c) {
      var label = document.createElement("label");
      label.className = "telegram-discover-item";
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = c.id;
      cb.checked = have.has(c.id);
      var span = document.createElement("span");
      // [C7] textContent — title attacker-controlled, KHÔNG innerHTML.
      span.textContent = c.title + " (" + c.id + ")";
      label.append(cb, span);
      dom.tgDiscoverList.appendChild(label);
    });
    var apply = document.createElement("button");
    apply.type = "button";
    apply.className = "btn btn-primary btn-small";
    apply.textContent = "Chọn nhóm";
    apply.addEventListener("click", applyDiscoverSelection);
    dom.tgDiscoverList.appendChild(apply);
  }

  function discoverGroups() {
    // [C10] KHÔNG POST config (tránh persist nửa vời / wipe worker_chat_ids).
    if (formDirty()) {
      setTgStatus("Lưu cấu hình (Lưu) trước khi quét nhóm.", "fail");
      return;
    }
    dom.tgDiscover.disabled = true;  // [C13] chống double-click → 409
    setTgStatus("Đang quét nhóm…", null);
    api("/api/telegram/discover-chats")  // dùng token đã applied (đã Lưu)
      .then(function (res) {
        renderDiscoverList(res.chats, res.warning);
        if (!res.warning) setTgStatus("Quét xong.", "ok");
        else setTgStatus(DISCOVER_WARNINGS[res.warning] || res.warning, "fail");
      })
      .catch(function (err) { setTgStatus("Quét thất bại: " + err.message, "fail"); })
      .finally(function () { dom.tgDiscover.disabled = false; });
  }

  // ── Paste modal ──────────────────────────────────────────────────────────
  function openPaste() {
    dom.pasteTextarea.value = "";
    dom.pasteModal.style.display = "flex";
    dom.pasteTextarea.focus();
  }
  function closePaste() {
    dom.pasteModal.style.display = "none";
  }
  function applyPaste() {
    var lines = dom.pasteTextarea.value.split("\n");
    syncRowsFromDom();
    var existing = {};
    state.rows.forEach(function (r) {
      var v = r.value.trim();
      if (v) existing[v] = 1;
    });
    // Bỏ row rỗng cuối nếu đang trống
    state.rows = state.rows.filter(function (r) { return r.value.trim(); });
    var added = 0;
    lines.forEach(function (line) {
      var v = line.trim();
      if (v && !existing[v]) {
        existing[v] = 1;
        state.rows.push(makeRow(v));
        added++;
      }
    });
    if (state.rows.length === 0) state.rows.push(makeRow(""));
    state.lastResults = null;
    renderRows();
    closePaste();
    setStatus("Đã thêm " + added + " proxy. Nhớ bấm Lưu.", null);
  }

  // ── Event wiring ───────────────────────────────────────────────────────
  function bindEvents() {
    dom.navItems.forEach(function (btn) {
      btn.addEventListener("click", function () {
        activateSection(btn.dataset.settingsSection);
      });
    });

    dom.btnAdd.addEventListener("click", function () {
      syncRowsFromDom();
      state.rows.push(makeRow(""));
      renderRows();
      // Focus input vừa thêm
      var inputs = dom.rowsHost.querySelectorAll(".proxy-pool-input");
      if (inputs.length) inputs[inputs.length - 1].focus();
    });

    dom.btnPaste.addEventListener("click", openPaste);
    dom.btnTestAll.addEventListener("click", testAll);
    dom.btnSave.addEventListener("click", save);
    if (dom.loginViaProxy) dom.loginViaProxy.addEventListener("change", saveLoginViaProxy);

    if (dom.tgSave) dom.tgSave.addEventListener("click", saveTelegram);
    if (dom.tgTest) dom.tgTest.addEventListener("click", testTelegram);
    if (dom.tgDiscover) dom.tgDiscover.addEventListener("click", discoverGroups);
    if (dom.tgWorkerChatIds) {
      dom.tgWorkerChatIds.addEventListener("input", updateWorkerCount);
    }

    dom.modeSelect.addEventListener("change", function () {
      state.mode = dom.modeSelect.value;
    });

    // Delegation: remove row + input edit invalidate test result
    dom.rowsHost.addEventListener("click", function (e) {
      var btn = e.target.closest(".proxy-pool-remove");
      if (!btn) return;
      syncRowsFromDom();
      state.rows = state.rows.filter(function (r) { return r.id !== btn.dataset.rowId; });
      if (state.rows.length === 0) state.rows.push(makeRow(""));
      renderRows();
    });

    dom.rowsHost.addEventListener("input", function (e) {
      var inp = e.target.closest(".proxy-pool-input");
      if (!inp) return;
      var row = state.rows.find(function (r) { return r.id === inp.dataset.rowId; });
      if (row) row.value = inp.value;
    });

    // Paste modal
    dom.pasteClose.addEventListener("click", closePaste);
    dom.pasteCancel.addEventListener("click", closePaste);
    dom.pasteApply.addEventListener("click", applyPaste);
    dom.pasteModal.addEventListener("click", function (e) {
      if (e.target === dom.pasteModal) closePaste();
    });
  }

  // ── Lazy-load khi mở tab Settings lần đầu ────────────────────────────────
  function init() {
    cacheDom();
    if (!dom.section) return; // tab không tồn tại
    bindEvents();
    activateSection("proxies");

    document.addEventListener("gpt:tab", function (e) {
      if (e.detail && e.detail.tab === "settings" && !state.loaded) {
        load();
      }
      if (e.detail && e.detail.tab === "settings" && !tgState.loaded) {
        loadTelegram();
      }
    });

    // Nếu tab settings đã active sẵn lúc reload (ui.active_tab persisted)
    if (document.getElementById("tab-settings").classList.contains("active") && !state.loaded) {
      load();
      loadTelegram();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
