(function () {
  "use strict";

  var mountPath = (document.body && document.body.dataset.mountPath) || "/ui";
  var defaultBroadcastIp =
    (document.body && document.body.dataset.defaultBroadcastIp) || "192.168.1.255";

  /* ---- Sidebar, Topbar, Progress Bar & History Sync ---- */
  (function initLayout() {
    var STORAGE_KEY = "llm_proxy_sidebar_collapsed";
    var progress = document.getElementById("nav-progress");
    var sidebar = document.getElementById("app-sidebar");
    var backdrop = document.getElementById("sidebar-backdrop");
    var toggleBtn = document.getElementById("sidebar-toggle");
    var closeBtn = document.getElementById("sidebar-close");
    var collapseBtn = document.getElementById("sidebar-collapse-btn");
    var expandBtn = document.getElementById("sidebar-expand-btn");
    var mobileNewChatBtn = document.getElementById("mobile-new-chat-btn");
    var mobileBrandLink = document.querySelector(".brand-title-link");
    var inflight = 0;

    function syncSidebarInert() {
      if (!sidebar) return;
      var isDesktop = window.innerWidth >= 900;
      var isHidden = isDesktop
        ? document.body.classList.contains("sidebar-collapsed")
        : !sidebar.classList.contains("open");
      sidebar.inert = isHidden;
      sidebar.setAttribute("aria-hidden", isHidden ? "true" : "false");
    }

    function openSidebar() {
      if (sidebar) sidebar.classList.add("open");
      if (backdrop) backdrop.classList.add("open");
      document.body.classList.add("sidebar-open");
      if (toggleBtn) toggleBtn.setAttribute("aria-expanded", "true");
      syncSidebarInert();
      if (closeBtn) closeBtn.focus();
    }

    function closeSidebar(restoreFocus) {
      var wasOpen = sidebar && sidebar.classList.contains("open");
      if (sidebar) sidebar.classList.remove("open");
      if (backdrop) backdrop.classList.remove("open");
      document.body.classList.remove("sidebar-open");
      if (toggleBtn) toggleBtn.setAttribute("aria-expanded", "false");
      syncSidebarInert();
      if (restoreFocus && wasOpen && toggleBtn) toggleBtn.focus();
    }

    function toggleSidebar() {
      if (!sidebar) return;
      if (sidebar.classList.contains("open")) {
        closeSidebar(true);
      } else {
        openSidebar();
      }
    }

    function setDesktopCollapsed(collapsed) {
      document.body.classList.toggle("sidebar-collapsed", collapsed);
      if (collapseBtn) collapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
      if (expandBtn) expandBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
      syncSidebarInert();
      if (collapsed && expandBtn) expandBtn.focus();
      else if (!collapsed && collapseBtn) collapseBtn.focus();
      try {
        window.localStorage.setItem(STORAGE_KEY, collapsed ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
    }

    try {
      if (window.localStorage.getItem(STORAGE_KEY) === "1") {
        document.body.classList.add("sidebar-collapsed");
      }
    } catch (err) {
      // Ignore storage errors in private browsing modes.
    }
    syncSidebarInert();
    window.addEventListener("resize", syncSidebarInert);

    function setActiveTab(name) {
      document.querySelectorAll(".sidebar-link").forEach(function (el) {
        var isActive = el.getAttribute("data-tab") === name;
        el.classList.toggle("active", isActive);
        if (isActive) el.setAttribute("aria-current", "page");
        else el.removeAttribute("aria-current");
      });
    }

    function syncFromUrl() {
      var params = new URLSearchParams(window.location.search);
      setActiveTab(params.get("tab") || "chat");
    }

    if (toggleBtn) toggleBtn.addEventListener("click", toggleSidebar);
    if (closeBtn) closeBtn.addEventListener("click", function () { closeSidebar(true); });
    if (backdrop) backdrop.addEventListener("click", function () { closeSidebar(true); });
    if (collapseBtn) collapseBtn.addEventListener("click", function () { setDesktopCollapsed(true); });
    if (expandBtn) expandBtn.addEventListener("click", function () { setDesktopCollapsed(false); });
    if (mobileNewChatBtn) {
      mobileNewChatBtn.addEventListener("click", function () {
        setActiveTab("chat");
        closeSidebar();
      });
    }
    if (mobileBrandLink) {
      mobileBrandLink.addEventListener("click", function () {
        setActiveTab("chat");
        closeSidebar();
      });
    }

    if (sidebar) {
      sidebar.addEventListener("click", function (e) {
        var target = e.target;
        if (!(target instanceof Element)) return;
        var navLink = target.closest(".sidebar-link");
        if (navLink) {
          setActiveTab(navLink.getAttribute("data-tab") || "chat");
          closeSidebar();
          return;
        }
        if (
          target.closest(".sidebar-notebook-link") ||
          target.closest(".new-notebook-btn")
        ) {
          var newNbMenu = document.getElementById("sidebar-new-menu");
          if (newNbMenu) newNbMenu.open = false;
          setActiveTab("notebooks");
          closeSidebar();
          return;
        }
        if (
          target.closest(".sidebar-chat-link") ||
          target.closest(".sidebar-new-chat-item") ||
          target.closest(".sidebar-brand")
        ) {
          var newChatMenu = document.getElementById("sidebar-new-menu");
          if (newChatMenu) newChatMenu.open = false;
          setActiveTab("chat");
          closeSidebar();
        }
      });
    }

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        var newMenu = document.getElementById("sidebar-new-menu");
        if (newMenu && newMenu.open) {
          newMenu.open = false;
          var summary = newMenu.querySelector("summary");
          if (summary instanceof HTMLElement) summary.focus();
          return;
        }
        closeSidebar(true);
      }
    });

    document.addEventListener("htmx:beforeRequest", function () {
      inflight += 1;
      if (progress) progress.classList.add("loading");
    });
    document.addEventListener("htmx:afterRequest", function () {
      inflight = Math.max(0, inflight - 1);
      if (inflight === 0 && progress) progress.classList.remove("loading");
    });
    document.addEventListener("htmx:afterSwap", function (e) {
      if (e.detail && e.detail.target && e.detail.target.id === "tab-content") {
        window.scrollTo(0, 0);
      }
      initDynamicPanels();
    });
    document.addEventListener("htmx:pushedIntoHistory", syncFromUrl);
    window.addEventListener("popstate", syncFromUrl);
  })();

  /* ---- Delegated Simple Actions (Alert Dismiss, Sidebar Search/Rename, Batch Picker) ---- */
  document.addEventListener("click", function (e) {
    var target = e.target;
    if (!(target instanceof Element)) return;

    var sidebarNewMenu = document.getElementById("sidebar-new-menu");
    if (sidebarNewMenu && sidebarNewMenu.open) {
      if (target.closest(".sidebar-new-item") || !sidebarNewMenu.contains(target)) {
        sidebarNewMenu.open = false;
      }
    }

    var dismissBtn = target.closest("[data-dismiss-alert]");
    if (dismissBtn) {
      var alertEl = dismissBtn.closest(".alert");
      if (alertEl) alertEl.remove();
      return;
    }

    function startInlineRename(renameBtn, opts) {
      var item = renameBtn.closest(".sidebar-chat-item");
      var linkEl = item ? item.querySelector(".sidebar-chat-link") : null;
      var targetId = renameBtn.getAttribute(opts.idAttr) || "";
      var current = renameBtn.getAttribute(opts.titleAttr) || "";
      if (!item || !linkEl || !targetId || item.querySelector(".sidebar-rename-input")) return;

      linkEl.style.display = "none";
      var inp = document.createElement("input");
      inp.type = "text";
      inp.className = "sidebar-rename-input";
      inp.value = current;
      inp.setAttribute("aria-label", opts.ariaLabel);
      item.insertBefore(inp, linkEl);
      inp.focus();
      inp.select();

      var committed = false;
      function cleanupRename() {
        inp.remove();
        linkEl.style.display = "";
      }
      function submitRename() {
        if (committed) return;
        committed = true;
        var next = inp.value.trim();
        cleanupRename();
        if (!next || next === current) return;
        var url = opts.urlPrefix + encodeURIComponent(targetId) + "/rename";
        if (window.htmx) {
          window.htmx.ajax("POST", url, {
            target: "#sidebar-chats",
            swap: "outerHTML",
            values: { title: next },
          });
        }
      }
      inp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          submitRename();
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          committed = true;
          cleanupRename();
          renameBtn.focus();
        }
      });
      inp.addEventListener("blur", submitRename);
    }

    var nbRenameBtn = target.closest(".sidebar-notebook-rename");
    if (nbRenameBtn) {
      startInlineRename(nbRenameBtn, {
        idAttr: "data-notebook-id",
        titleAttr: "data-notebook-title",
        ariaLabel: "New notebook title",
        urlPrefix: mountPath + "/partials/notebooks/",
      });
      return;
    }

    var renameBtn = target.closest(".sidebar-chat-rename");
    if (renameBtn) {
      startInlineRename(renameBtn, {
        idAttr: "data-conv-id",
        titleAttr: "data-conv-title",
        ariaLabel: "New conversation title",
        urlPrefix: mountPath + "/partials/chat/",
      });
    }
  });

  document.addEventListener("input", function (e) {
    var target = e.target;
    if (!(target instanceof HTMLInputElement) || target.id !== "sidebar-chat-search") return;
    var q = (target.value || "").trim().toLowerCase();
    var root = document.getElementById("sidebar-chats");
    if (!root) return;
    root.querySelectorAll(".sidebar-chat-item").forEach(function (item) {
      var link = item.querySelector(".sidebar-chat-link");
      var txt = (link ? link.textContent : "").toLowerCase();
      item.style.display = !q || txt.indexOf(q) !== -1 ? "" : "none";
    });
  });

  document.addEventListener("change", function (e) {
    var target = e.target;
    if (!(target instanceof HTMLSelectElement) || target.id !== "batch_model_picker") return;
    var ta = document.getElementById("batch_payload");
    if (!ta || !target.value) return;
    try {
      var obj = JSON.parse(ta.value || "{}");
      if (obj && typeof obj === "object" && !Array.isArray(obj)) {
        obj.model = target.value;
        ta.value = JSON.stringify(obj, null, 2);
      }
    } catch (err) {
      // Leave custom unparseable payload untouched.
    }
  });

  /* ---- Nodes & Instances Modals ---- */
  function initNodesPanel() {
    var dialog = document.getElementById("node-modal");
    var form = document.getElementById("node-form");
    var title = document.getElementById("node-modal-title");
    var instDialog = document.getElementById("instance-modal");
    var instForm = document.getElementById("instance-form");
    var instTitle = document.getElementById("instance-modal-title");
    var section = dialog ? dialog.closest("section") : null;
    if (!dialog || !form || !title || !section || section.dataset.nodesBound === "1") return;
    section.dataset.nodesBound = "1";

    function setField(targetForm, name, value) {
      var el = targetForm.elements.namedItem(name);
      if (el) el.value = value;
    }

    section.addEventListener("click", function (e) {
      var target = e.target;
      if (!(target instanceof Element)) return;

      var openBtn = target.closest("[data-open-node-modal]");
      if (openBtn) {
        title.textContent = "Add Node";
        setField(form, "node_name", "");
        var addNodeInput = form.elements.namedItem("node_name");
        if (addNodeInput) addNodeInput.readOnly = false;
        setField(form, "host", "");
        setField(form, "mac_address", "");
        setField(form, "broadcast_ip", defaultBroadcastIp);
        setField(form, "idle_seconds", "900");
        if (!dialog.open) dialog.showModal();
        return;
      }

      var editBtn = target.closest("[data-edit-node]");
      if (editBtn) {
        title.textContent = "Edit Node";
        setField(form, "node_name", editBtn.dataset.nodeName || "");
        var editNodeInput = form.elements.namedItem("node_name");
        if (editNodeInput) editNodeInput.readOnly = true;
        setField(form, "host", editBtn.dataset.host || "");
        setField(form, "mac_address", editBtn.dataset.macAddress || "");
        setField(form, "broadcast_ip", editBtn.dataset.broadcastIp || defaultBroadcastIp);
        setField(form, "idle_seconds", editBtn.dataset.idleSeconds || "900");
        if (!dialog.open) dialog.showModal();
        return;
      }

      if (target.closest("[data-close-node-modal]") || target === dialog) {
        if (dialog.open) dialog.close();
        return;
      }

      if (!instDialog || !instForm || !instTitle) return;

      var addInstBtn = target.closest("[data-add-instance]");
      if (addInstBtn) {
        instTitle.textContent = "Add Instance";
        setField(instForm, "node_name", addInstBtn.dataset.nodeName || "");
        setField(instForm, "instance_name", "");
        var addInstInput = instForm.elements.namedItem("instance_name");
        if (addInstInput) addInstInput.readOnly = false;
        setField(instForm, "model_name", "");
        setField(instForm, "llm_base_url", "");
        setField(instForm, "health_path", "/health");
        setField(instForm, "max_active", "1");
        setField(instForm, "max_queued", "8");
        setField(instForm, "api_key", "");
        var addApiKeyEl = instForm.elements.namedItem("api_key");
        if (addApiKeyEl) addApiKeyEl.placeholder = "Optional Bearer token";
        var addClearRow = document.getElementById("inst_clear_key_row");
        if (addClearRow) addClearRow.style.display = "none";
        var addClearBox = instForm.elements.namedItem("clear_api_key");
        if (addClearBox) addClearBox.checked = false;
        var enabledEl = instForm.elements.namedItem("enabled");
        if (enabledEl) enabledEl.checked = true;
        if (!instDialog.open) instDialog.showModal();
        return;
      }

      var editInstBtn = target.closest("[data-edit-instance]");
      if (editInstBtn) {
        instTitle.textContent = "Edit Instance";
        setField(instForm, "node_name", editInstBtn.dataset.nodeName || "");
        setField(instForm, "instance_name", editInstBtn.dataset.instanceName || "");
        var editInstInput = instForm.elements.namedItem("instance_name");
        if (editInstInput) editInstInput.readOnly = true;
        setField(instForm, "model_name", editInstBtn.dataset.modelName || "");
        setField(instForm, "llm_base_url", editInstBtn.dataset.llmBaseUrl || "");
        setField(instForm, "health_path", editInstBtn.dataset.healthPath || "/health");
        setField(instForm, "max_active", editInstBtn.dataset.maxActive || "1");
        setField(instForm, "max_queued", editInstBtn.dataset.maxQueued || "8");
        setField(instForm, "api_key", "");
        var hasKey = editInstBtn.dataset.hasApiKey === "true";
        var editApiKeyEl = instForm.elements.namedItem("api_key");
        if (editApiKeyEl) {
          editApiKeyEl.placeholder = hasKey ? "Saved (leave blank to keep)" : "Optional Bearer token";
        }
        var editClearRow = document.getElementById("inst_clear_key_row");
        if (editClearRow) editClearRow.style.display = hasKey ? "flex" : "none";
        var editClearBox = instForm.elements.namedItem("clear_api_key");
        if (editClearBox) editClearBox.checked = false;
        var enabledBox = instForm.elements.namedItem("enabled");
        if (enabledBox) enabledBox.checked = editInstBtn.dataset.enabled !== "false";
        if (!instDialog.open) instDialog.showModal();
        return;
      }

      if (target.closest("[data-close-instance-modal]") || target === instDialog) {
        if (instDialog.open) instDialog.close();
      }
    });

    if (dialog.dataset.reopenModal === "true" && !dialog.open) {
      dialog.showModal();
    }
    if (instDialog && instDialog.dataset.reopenModal === "true" && !instDialog.open) {
      instDialog.showModal();
    }
  }

  /* ---- Chat Panel & Persistent SSE Stream ---- */
  function initChatPanel() {
    var form = document.getElementById("chat-form");
    var input = document.getElementById("chat_input");
    var messagesEl = document.getElementById("chat-messages");
    var statusEl = document.getElementById("chat-status");
    var errorEl = document.getElementById("chat-error");
    var sendBtn = document.getElementById("chat-send-btn");
    var stopBtn = document.getElementById("chat-stop-btn");
    var convIdInput = document.getElementById("chat_conv_id");
    var harnessToggle = document.getElementById("chat-harness-toggle");
    var harnessDrawer = document.getElementById("chat-harness-drawer");
    var memoryPill = document.getElementById("chat-memory-pill");
    if (memoryPill && harnessToggle) {
      memoryPill.addEventListener("click", function () {
        harnessToggle.click();
      });
    }
    if (
      !form ||
      !input ||
      !messagesEl ||
      !statusEl ||
      !errorEl ||
      !sendBtn ||
      !stopBtn ||
      form.dataset.chatBound === "1"
    ) {
      return;
    }
    form.dataset.chatBound = "1";

    var abortCtrl = null;
    var activeAssistantId = null;
    var navigatedAway = false;
    var userPinnedBottom = true;

    document.body.addEventListener("htmx:beforeSwap", function onBeforeSwap(e) {
      if (!document.body.contains(form)) {
        document.body.removeEventListener("htmx:beforeSwap", onBeforeSwap);
        return;
      }
      var tgt = e.detail && e.detail.target;
      if (tgt && tgt.id === "tab-content") {
        navigatedAway = true;
        if (abortCtrl) abortCtrl.abort();
        document.body.removeEventListener("htmx:beforeSwap", onBeforeSwap);
      }
    });

    function escapeHtml(s) {
      return s
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function formatInlineMd(escapedLine) {
      var segs = escapedLine.split(/(`[^`\n]+`)/g);
      var res = "";
      for (var k = 0; k < segs.length; k++) {
        if (k % 2 === 1) {
          res += "<code>" + segs[k].slice(1, -1) + "</code>";
        } else {
          res += segs[k]
            .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
            .replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
        }
      }
      return res;
    }

    function renderMarkdownLite(raw) {
      var parts = String(raw || "").split(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g);
      var out = "";
      for (var i = 0; i < parts.length; i += 3) {
        var escaped = escapeHtml(parts[i] || "");
        if (escaped) {
          var lines = escaped.split("\n");
          var htmlParts = [];
          var inUl = false;
          var inOl = false;
          function closeLists() {
            if (inUl) { htmlParts.push("</ul>"); inUl = false; }
            if (inOl) { htmlParts.push("</ol>"); inOl = false; }
          }
          for (var li = 0; li < lines.length; li++) {
            var line = lines[li];
            var hMatch = line.match(/^(#{1,3})\s+(.*)$/);
            var bqMatch = line.match(/^&gt;\s?(.*)$/);
            var ulMatch = line.match(/^[-*]\s+(.*)$/);
            var olMatch = line.match(/^\d+\.\s+(.*)$/);
            if (hMatch) {
              closeLists();
              var lvl = hMatch[1].length + 2;
              htmlParts.push("<h" + lvl + ">" + formatInlineMd(hMatch[2]) + "</h" + lvl + ">");
            } else if (bqMatch) {
              closeLists();
              htmlParts.push("<blockquote>" + formatInlineMd(bqMatch[1]) + "</blockquote>");
            } else if (ulMatch) {
              if (inOl) { htmlParts.push("</ol>"); inOl = false; }
              if (!inUl) { htmlParts.push("<ul>"); inUl = true; }
              htmlParts.push("<li>" + formatInlineMd(ulMatch[1]) + "</li>");
            } else if (olMatch) {
              if (inUl) { htmlParts.push("</ul>"); inUl = false; }
              if (!inOl) { htmlParts.push("<ol>"); inOl = true; }
              htmlParts.push("<li>" + formatInlineMd(olMatch[1]) + "</li>");
            } else {
              closeLists();
              if (line.trim() === "") {
                if (li < lines.length - 1) htmlParts.push("<br>");
              } else {
                htmlParts.push(formatInlineMd(line) + (li < lines.length - 1 ? "<br>" : ""));
              }
            }
          }
          closeLists();
          out += htmlParts.join("");
        }
        if (i + 2 < parts.length) {
          var lang = escapeHtml((parts[i + 1] || "").trim());
          var code = escapeHtml(parts[i + 2] || "");
          out +=
            '<div class="chat-code-wrap">' +
            '<div class="chat-code-header">' +
            "<span>" + (lang || "code") + "</span>" +
            '<button type="button" class="chat-code-copy" data-copy-code>Copy</button>' +
            "</div>" +
            '<pre class="chat-code"><code>' + code + "</code></pre>" +
            "</div>";
        }
      }
      return out;
    }

    messagesEl.querySelectorAll("[data-raw-markdown]").forEach(function (el) {
      var raw = el.textContent || "";
      el.dataset.rawText = raw;
      el.innerHTML = renderMarkdownLite(raw);
    });

    function autoResize() {
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
    }

    messagesEl.addEventListener("scroll", function () {
      var gap = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
      userPinnedBottom = gap < 60;
    });

    function scrollBottom(force) {
      if (force || userPinnedBottom) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }
    }
    scrollBottom(true);

    function setStatus(text, cls) {
      if (navigatedAway || !document.body.contains(statusEl)) return;
      statusEl.textContent = text;
      statusEl.className = "badge " + (cls || "badge-checking");
    }

    if (harnessToggle && harnessDrawer) {
      harnessToggle.addEventListener("click", function () {
        var open = harnessDrawer.style.display === "none";
        harnessDrawer.style.display = open ? "flex" : "none";
        harnessToggle.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }

    function fallbackCopy(txt, onDone) {
      var ta = document.createElement("textarea");
      ta.value = txt;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        if (document.execCommand("copy")) onDone();
      } catch (err) {
        // Ignore clipboard errors.
      } finally {
        document.body.removeChild(ta);
      }
    }

    function copyText(txt, btn) {
      if (!txt) return;
      function markCopied() {
        if (!btn) return;
        btn.textContent = "Copied";
        setTimeout(function () { btn.textContent = "Copy"; }, 1200);
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(markCopied).catch(function () {
          fallbackCopy(txt, markCopied);
        });
      } else {
        fallbackCopy(txt, markCopied);
      }
    }

    function buildChatSettingsFormData() {
      var fd = new FormData();
      var modelEl = document.getElementById("chat_model");
      var sysEl = document.getElementById("chat_system_prompt");
      var tempEl = document.getElementById("chat_temperature");
      var awakeEl = document.getElementById("chat_keep_awake");
      var nbInput = form.querySelector('input[name="notebook_id"]');
      fd.append("model", modelEl ? modelEl.value : "");
      fd.append("system_prompt", sysEl ? sysEl.value : "");
      fd.append("temperature", tempEl ? tempEl.value : "0.7");
      if (awakeEl && awakeEl.checked) fd.append("keep_awake", "on");
      if (nbInput && nbInput.value) fd.append("notebook_id", nbInput.value);
      form.querySelectorAll('input[name="mcp_servers"]:checked').forEach(function (cb) {
        fd.append("mcp_servers", cb.value);
      });
      return fd;
    }

    function updateExportLinks(convId) {
      var exportMenu = document.getElementById("chat-export-menu");
      var mdLink = document.getElementById("chat-export-md");
      var jsonLink = document.getElementById("chat-export-json");
      if (!convId) return;
      if (exportMenu) exportMenu.style.display = "";
      if (mdLink) {
        mdLink.href = mountPath + "/partials/chat/" + encodeURIComponent(convId) + "/export?fmt=md";
      }
      if (jsonLink) {
        jsonLink.href = mountPath + "/partials/chat/" + encodeURIComponent(convId) + "/export?fmt=json";
      }
    }

    var exportMenuEl = document.getElementById("chat-export-menu");
    if (exportMenuEl) {
      document.addEventListener("click", function (ev) {
        var t = ev.target;
        if (!(t instanceof Element)) return;
        if (t.closest(".chat-export-item") || !exportMenuEl.contains(t)) {
          exportMenuEl.open = false;
        }
      });
      document.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape" && exportMenuEl.open) {
          exportMenuEl.open = false;
          var sum = exportMenuEl.querySelector("summary");
          if (sum) sum.focus();
        }
      });
    }

    async function runStreamingPost(url, fd, assistantTurn) {
      errorEl.style.display = "none";
      errorEl.textContent = "";
      sendBtn.style.display = "none";
      sendBtn.disabled = true;
      stopBtn.style.display = "inline-flex";
      setStatus("Sending…", "badge-online");
      abortCtrl = new AbortController();
      try {
        var resp = await fetch(url, {
          method: "POST",
          headers: { "X-Requested-With": "fetch" },
          body: fd,
          signal: abortCtrl.signal,
        });
        await consumeSseStream(resp, assistantTurn);
      } catch (err) {
        if (err && err.name === "AbortError") {
          if (!navigatedAway) setStatus("Stopped", "badge-sleeping");
        } else if (!navigatedAway) {
          errorEl.textContent = (err && err.message) || "Streaming failed";
          errorEl.style.display = "block";
          setStatus("Error", "badge-sleeping");
        }
      } finally {
        if (!navigatedAway && document.body.contains(form)) {
          sendBtn.disabled = false;
          sendBtn.style.display = "inline-flex";
          stopBtn.style.display = "none";
        }
        abortCtrl = null;
        activeAssistantId = null;
      }
    }

    messagesEl.addEventListener("click", function (e) {
      var target = e.target;
      if (!(target instanceof Element)) return;
      var codeCopyBtn = target.closest("[data-copy-code]");
      if (codeCopyBtn) {
        var codeWrap = codeCopyBtn.closest(".chat-code-wrap");
        var codeEl = codeWrap ? codeWrap.querySelector("code") : null;
        copyText(codeEl ? (codeEl.textContent || "") : "", codeCopyBtn);
        return;
      }
      var copyBtn = target.closest("[data-copy-text]");
      if (copyBtn) {
        var wrap = copyBtn.closest(".chat-assistant-wrap");
        var prose = wrap ? wrap.querySelector(".chat-prose") : null;
        var txt = prose ? (prose.dataset.rawText || prose.textContent || "") : "";
        copyText(txt, copyBtn);
        return;
      }

      var regenBtn = target.closest("[data-regenerate-turn]");
      if (regenBtn && !sendBtn.disabled) {
        var convId = regenBtn.getAttribute("data-regenerate-turn") || (convIdInput && convIdInput.value);
        if (!convId) return;
        var turnArticle = regenBtn.closest("article.chat-turn");
        while (turnArticle && turnArticle.nextElementSibling) {
          turnArticle.nextElementSibling.remove();
        }
        if (turnArticle && turnArticle.classList.contains("chat-turn-assistant")) {
          turnArticle.remove();
        }
        var modelEl = document.getElementById("chat_model");
        var regenTurn = appendAssistantTurn(modelEl && modelEl.value);
        runStreamingPost(
          mountPath + "/chat/" + encodeURIComponent(convId) + "/regenerate",
          buildChatSettingsFormData(),
          regenTurn
        );
        return;
      }

      var editBtn = target.closest("[data-edit-message]");
      if (editBtn && !sendBtn.disabled) {
        var msgId = editBtn.getAttribute("data-edit-message");
        var userArticle = editBtn.closest("article.chat-turn-user");
        var userWrap = userArticle ? userArticle.querySelector(".chat-user-wrap") : null;
        var bubble = userWrap ? userWrap.querySelector(".chat-user-bubble") : null;
        if (!msgId || !userArticle || !userWrap || !bubble || userWrap.querySelector(".chat-edit-form")) return;
        var origText = bubble.textContent || "";
        bubble.style.display = "none";
        var actionsEl = userWrap.querySelector(".chat-turn-actions");
        if (actionsEl) actionsEl.style.display = "none";

        var editForm = document.createElement("form");
        editForm.className = "chat-edit-form";
        var ta = document.createElement("textarea");
        ta.className = "chat-edit-textarea";
        ta.rows = Math.min(8, Math.max(2, origText.split("\n").length));
        ta.value = origText;
        var btnRow = document.createElement("div");
        btnRow.className = "chat-turn-actions";
        var saveBtn = document.createElement("button");
        saveBtn.type = "submit";
        saveBtn.className = "btn btn-primary btn-sm";
        saveBtn.textContent = "Save & Send";
        var cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-secondary btn-sm";
        cancelBtn.textContent = "Cancel";
        btnRow.appendChild(cancelBtn);
        btnRow.appendChild(saveBtn);
        editForm.appendChild(ta);
        editForm.appendChild(btnRow);
        userWrap.appendChild(editForm);
        ta.focus();

        cancelBtn.addEventListener("click", function () {
          editForm.remove();
          bubble.style.display = "";
          if (actionsEl) actionsEl.style.display = "";
        });

        editForm.addEventListener("submit", function (ev) {
          ev.preventDefault();
          var newText = ta.value.trim();
          var convIdVal = convIdInput ? convIdInput.value : "";
          if (!newText || !convIdVal) return;
          bubble.textContent = newText;
          editForm.remove();
          bubble.style.display = "";
          if (actionsEl) actionsEl.style.display = "";
          while (userArticle.nextElementSibling) {
            userArticle.nextElementSibling.remove();
          }
          var fd = buildChatSettingsFormData();
          fd.append("message", newText);
          var modelEl = document.getElementById("chat_model");
          var nextTurn = appendAssistantTurn(modelEl && modelEl.value);
          runStreamingPost(
            mountPath + "/chat/" + encodeURIComponent(convIdVal) + "/messages/" + encodeURIComponent(msgId) + "/edit",
            fd,
            nextTurn
          );
        });
      }
    });

    function appendUserTurn(text) {
      var emptyHint = document.getElementById("chat-empty-hint");
      if (emptyHint) emptyHint.remove();
      var article = document.createElement("article");
      article.className = "chat-turn chat-turn-user";
      var bubble = document.createElement("div");
      bubble.className = "chat-user-bubble";
      bubble.textContent = text;
      article.appendChild(bubble);
      messagesEl.appendChild(article);
      scrollBottom(true);
    }

    function appendAssistantTurn(modelLabel) {
      var article = document.createElement("article");
      article.className = "chat-turn chat-turn-assistant";
      var wrap = document.createElement("div");
      wrap.className = "chat-assistant-wrap";

      var hdr = document.createElement("div");
      hdr.className = "chat-turn-header";
      var author = document.createElement("span");
      author.className = "chat-turn-author";
      var cleanAuthor = String(modelLabel || "").split("::").pop();
      author.textContent = cleanAuthor || "Assistant";
      var nodeBadge = document.createElement("span");
      nodeBadge.className = "badge badge-checking chat-node-badge";
      nodeBadge.textContent = "Connecting…";
      var actionsInline = document.createElement("div");
      actionsInline.className = "chat-turn-actions-inline";
      var copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "chat-copy-btn";
      copyBtn.setAttribute("data-copy-text", "");
      copyBtn.textContent = "Copy";
      actionsInline.appendChild(copyBtn);
      hdr.appendChild(author);
      hdr.appendChild(nodeBadge);
      hdr.appendChild(actionsInline);
      wrap.appendChild(hdr);

      var thinkingDetails = document.createElement("details");
      thinkingDetails.className = "chat-thinking";
      thinkingDetails.style.display = "none";
      var sum = document.createElement("summary");
      sum.textContent = "Thinking";
      var thinkingPre = document.createElement("pre");
      thinkingPre.className = "chat-thinking-body";
      thinkingDetails.appendChild(sum);
      thinkingDetails.appendChild(thinkingPre);
      wrap.appendChild(thinkingDetails);

      var prose = document.createElement("div");
      prose.className = "chat-prose";
      prose.dataset.rawText = "";
      wrap.appendChild(prose);

      article.appendChild(wrap);
      messagesEl.appendChild(article);
      scrollBottom(true);
      return { prose: prose, thinkingDetails: thinkingDetails, thinkingPre: thinkingPre, nodeBadge: nodeBadge };
    }

    input.addEventListener("input", autoResize);
    input.addEventListener("keydown", function (e) {
      var isCoarsePointer = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
      if (!isCoarsePointer && e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        form.requestSubmit();
      }
    });

    stopBtn.addEventListener("click", function () {
      if (activeAssistantId) {
        fetch(mountPath + "/chat/stop/" + encodeURIComponent(activeAssistantId), {
          method: "POST",
          headers: { "X-Requested-With": "fetch" },
        });
      }
      if (abortCtrl) abortCtrl.abort();
    });

    function setTurnNodeBadge(assistantTurn, text, cls) {
      if (!assistantTurn || !assistantTurn.nodeBadge) return;
      assistantTurn.nodeBadge.textContent = text;
      assistantTurn.nodeBadge.className = "badge " + cls + " chat-node-badge";
    }

    async function consumeSseStream(resp, assistantTurn) {
      if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);
      var reader = resp.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";

      while (true) {
        if (navigatedAway) break;
        var res = await reader.read();
        if (res.done || navigatedAway) break;
        buf += decoder.decode(res.value, { stream: true });
        var parts = buf.split("\n\n");
        buf = parts.pop() || "";
        for (var i = 0; i < parts.length; i++) {
          var evtName = "message";
          var dataLine = "";
          var lines = parts[i].split("\n");
          for (var j = 0; j < lines.length; j++) {
            if (lines[j].startsWith("event:")) evtName = lines[j].slice(6).trim();
            else if (lines[j].startsWith("data:")) dataLine = lines[j].slice(5).trim();
          }
          if (!dataLine) continue;
          var payload = JSON.parse(dataLine);
          if (evtName === "conversation") {
            if (convIdInput && payload.id) convIdInput.value = String(payload.id);
            if (payload.id) updateExportLinks(payload.id);
            if (payload.assistant_id) activeAssistantId = payload.assistant_id;
          } else if (evtName === "sync") {
            if (payload.status_text) {
              var syncCls = payload.status_text === "Ready"
                ? "badge-healthy"
                : (payload.status_text.indexOf("Waking") === 0 ? "badge-waking" : "badge-online");
              setStatus(payload.status_text, syncCls);
              setTurnNodeBadge(assistantTurn, payload.status_text, syncCls);
            }
            if (payload.reasoning) {
              assistantTurn.thinkingDetails.style.display = "block";
              assistantTurn.thinkingPre.textContent = payload.reasoning;
            }
            if (typeof payload.content === "string") {
              assistantTurn.prose.dataset.rawText = payload.content;
              assistantTurn.prose.innerHTML = renderMarkdownLite(payload.content);
            }
            scrollBottom(false);
          } else if (evtName === "status") {
            var stState = payload.state || "";
            var stCls = stState === "waking"
              ? "badge-waking"
              : (stState === "online" || stState === "ready" || payload.text === "Ready"
                ? "badge-healthy"
                : "badge-online");
            setStatus(payload.text || "Working…", stCls);
            if (stState === "waking") {
              setTurnNodeBadge(assistantTurn, payload.text || "Waking…", "badge-waking");
            } else if (stState === "online" || stState === "streaming" || stState === "ready") {
              var badgeTxt = payload.node_name ? (payload.node_name + " \u00b7 Online") : (payload.text || "Online");
              setTurnNodeBadge(assistantTurn, badgeTxt, "badge-healthy");
            } else if (payload.text) {
              setTurnNodeBadge(assistantTurn, payload.text, stCls);
            }
          } else if (evtName === "sources") {
            var sourcesList = Array.isArray(payload.sources) ? payload.sources : [];
            if (sourcesList.length > 0 && assistantTurn.prose && assistantTurn.prose.parentElement) {
              var existingSources = assistantTurn.prose.parentElement.querySelector(".chat-sources-pill");
              if (existingSources) existingSources.remove();
              var details = document.createElement("details");
              details.className = "chat-sources-pill chat-summary-pill";
              var summary = document.createElement("summary");
              summary.textContent = "Sources used (" + sourcesList.length + ")";
              details.appendChild(summary);
              var ul = document.createElement("ul");
              sourcesList.forEach(function (src) {
                var li = document.createElement("li");
                li.textContent = "[" + src.index + "] " + src.title + " (" + src.collection + "): " + src.snippet;
                ul.appendChild(li);
              });
              details.appendChild(ul);
              assistantTurn.prose.parentElement.appendChild(details);
            }
          } else if (evtName === "delta") {
            if (payload.reasoning) {
              assistantTurn.thinkingDetails.style.display = "block";
              assistantTurn.thinkingPre.textContent += payload.reasoning;
            }
            if (payload.content) {
              assistantTurn.prose.dataset.rawText += payload.content;
              assistantTurn.prose.innerHTML = renderMarkdownLite(assistantTurn.prose.dataset.rawText);
            }
            scrollBottom(false);
          } else if (evtName === "error") {
            errorEl.textContent = payload.message || "Chat request failed";
            errorEl.style.display = "block";
            setStatus("Error", "badge-sleeping");
            setTurnNodeBadge(assistantTurn, "Error", "badge-sleeping");
          } else if (evtName === "done") {
            setStatus(
              payload.stopped ? "Stopped" : "Ready",
              payload.stopped ? "badge-sleeping" : "badge-healthy"
            );
            if (payload.stopped) {
              setTurnNodeBadge(assistantTurn, "Stopped", "badge-sleeping");
            } else if (payload.node_name) {
              setTurnNodeBadge(assistantTurn, payload.node_name + " \u00b7 Online", "badge-healthy");
            }
            if (window.htmx && convIdInput && convIdInput.value) {
              var nbHidden = form.querySelector('input[name="notebook_id"]');
              var sbUrl = mountPath + "/partials/chat/sidebar?active_id=" + encodeURIComponent(convIdInput.value);
              if (nbHidden && nbHidden.value) {
                sbUrl += "&active_notebook_id=" + encodeURIComponent(nbHidden.value);
              }
              window.htmx.ajax(
                "GET",
                sbUrl,
                { target: "#sidebar-chats", swap: "outerHTML" }
              );
            }
          }
        }
      }
    }

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      var text = input.value.trim();
      if (!text || sendBtn.disabled) return;

      var fd = buildChatSettingsFormData();
      fd.append("conversation_id", convIdInput ? convIdInput.value : "");
      fd.append("message", text);

      var modelEl = document.getElementById("chat_model");
      appendUserTurn(text);
      var assistantTurn = appendAssistantTurn(modelEl && modelEl.value);
      input.value = "";
      autoResize();

      await runStreamingPost(mountPath + "/chat/send", fd, assistantTurn);
    });

    var pendingArticle = messagesEl.querySelector("[data-streaming-message-id]");
    if (pendingArticle) {
      var resumeId = pendingArticle.getAttribute("data-streaming-message-id");
      var resumeProse = pendingArticle.querySelector(".chat-prose");
      var resumeThinkDetails = pendingArticle.querySelector(".chat-thinking");
      var resumeThinkPre = pendingArticle.querySelector(".chat-thinking-body");
      var resumeNodeBadge = pendingArticle.querySelector(".chat-node-badge");
      if (!resumeNodeBadge) {
        var resumeHdr = pendingArticle.querySelector(".chat-turn-header");
        if (resumeHdr) {
          resumeNodeBadge = document.createElement("span");
          resumeNodeBadge.className = "badge badge-online chat-node-badge";
          resumeNodeBadge.textContent = "Resuming…";
          var actionsInHdr = resumeHdr.querySelector(".chat-turn-actions-inline");
          if (actionsInHdr) resumeHdr.insertBefore(resumeNodeBadge, actionsInHdr);
          else resumeHdr.appendChild(resumeNodeBadge);
        }
      }
      if (resumeId && resumeProse) {
        activeAssistantId = resumeId;
        sendBtn.style.display = "none";
        sendBtn.disabled = true;
        stopBtn.style.display = "inline-flex";
        setStatus("Resuming…", "badge-online");
        abortCtrl = new AbortController();
        fetch(mountPath + "/chat/stream/" + encodeURIComponent(resumeId), {
          signal: abortCtrl.signal,
        })
          .then(function (r) {
            return consumeSseStream(r, {
              prose: resumeProse,
              thinkingDetails: resumeThinkDetails,
              thinkingPre: resumeThinkPre,
              nodeBadge: resumeNodeBadge,
            });
          })
          .catch(function (err) {
            if ((!err || err.name !== "AbortError") && !navigatedAway) {
              setStatus("Error", "badge-sleeping");
            }
          })
          .finally(function () {
            if (!navigatedAway && document.body.contains(form)) {
              sendBtn.disabled = false;
              sendBtn.style.display = "inline-flex";
              stopBtn.style.display = "none";
            }
            abortCtrl = null;
            activeAssistantId = null;
          });
      }
    }
  }

  function initDynamicPanels() {
    initNodesPanel();
    initChatPanel();
  }

  document.body.addEventListener("htmx:beforeRequest", function (evt) {
    var elt = evt.detail && evt.detail.elt;
    if (!elt) return;
    if (elt.id === "batch-jobs-list") {
      if (
        document.visibilityState !== "visible" ||
        document.querySelector("#batch-jobs-list details[open]")
      ) {
        evt.preventDefault();
      }
    } else if (elt.id === "nodes-cards") {
      if (
        document.visibilityState !== "visible" ||
        document.querySelector("#nodes-cards .alert")
      ) {
        evt.preventDefault();
      }
    }
  });

  initDynamicPanels();
})();
