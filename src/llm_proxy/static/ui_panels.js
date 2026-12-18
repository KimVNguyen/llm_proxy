/**
 * General composer settings, notebook right-drawer controls, and nodes/instances modals.
 */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});
  var defaultBroadcastIp =
    (document.body && document.body.dataset.defaultBroadcastIp) || "192.168.1.255";
  var CTRL_ENTER_SEND_KEY = "llm_proxy_ctrl_enter_to_send";
  var FAST_WRITE_KEY = "llm_proxy_fast_write_finish";
  var EDITOR_AUTOSAVE_KEY = "llm_proxy_editor_autosave";
  var EDITOR_AUTOCOMPLETE_KEY = "llm_proxy_editor_autocomplete";

  function getCtrlEnterToSendEnabled() {
    try {
      return window.localStorage.getItem(CTRL_ENTER_SEND_KEY) !== "0";
    } catch (err) {
      return true;
    }
  }

  function getFastWriteFinishEnabled() {
    try {
      return window.localStorage.getItem(FAST_WRITE_KEY) !== "0";
    } catch (err) {
      return true;
    }
  }

  function getEditorAutosaveEnabled() {
    try {
      return window.localStorage.getItem(EDITOR_AUTOSAVE_KEY) !== "0";
    } catch (err) {
      return true;
    }
  }

  function getEditorAutocompleteEnabled() {
    try {
      return window.localStorage.getItem(EDITOR_AUTOCOMPLETE_KEY) !== "0";
    } catch (err) {
      return true;
    }
  }

  function syncGeneralSettingsUI() {
    var ctrlEnterEnabled = getCtrlEnterToSendEnabled();
    var ctrlCb = document.getElementById("setting-ctrl-enter-to-send");
    if (ctrlCb instanceof HTMLInputElement) ctrlCb.checked = ctrlEnterEnabled;
    var hintText = ctrlEnterEnabled
      ? "Enter or Ctrl+Enter to send \u00b7 Shift+Enter for new line"
      : "Enter to send \u00b7 Shift+Enter for new line";
    document.querySelectorAll(".chat-composer-hint").forEach(function (hint) {
      hint.textContent = hintText;
    });
    var fastCb = document.getElementById("setting-fast-write-finish");
    if (fastCb instanceof HTMLInputElement) fastCb.checked = getFastWriteFinishEnabled();
    var autoCb = document.getElementById("setting-editor-autosave");
    if (autoCb instanceof HTMLInputElement) autoCb.checked = getEditorAutosaveEnabled();
    var acCb = document.getElementById("setting-editor-autocomplete");
    if (acCb instanceof HTMLInputElement) acCb.checked = getEditorAutocompleteEnabled();
  }

  /* ---- Notebook Collapsible Right Sidebar (Sources & Notes) ---- */
  function syncNotebookRightSidebar() {
    var panel = document.getElementById("notebooks-panel");
    var drawer = document.getElementById("notebook-right-sidebar");
    var backdrop = document.getElementById("notebook-right-backdrop");
    var toggleBtn = document.getElementById("notebook-right-toggle");
    if (!panel || !drawer) {
      document.body.classList.remove("right-sidebar-open");
      return;
    }
    var isOpen =
      drawer.dataset.rightOpen === "true" ||
      drawer.classList.contains("open") ||
      (drawer.dataset.rightOpen !== "false" && panel.dataset.rightOpen === "true");
    panel.dataset.rightOpen = isOpen ? "true" : "false";
    drawer.dataset.rightOpen = isOpen ? "true" : "false";
    if (drawer.dataset.rightTab) {
      panel.dataset.rightTab = drawer.dataset.rightTab;
    }
    drawer.classList.toggle("open", isOpen);
    drawer.inert = !isOpen;
    drawer.setAttribute("aria-hidden", isOpen ? "false" : "true");
    if (backdrop) backdrop.classList.toggle("open", isOpen);
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", isOpen ? "true" : "false");
      toggleBtn.classList.toggle("active", isOpen);
    }
    document.body.classList.toggle("right-sidebar-open", isOpen && window.innerWidth < 900);
    syncNotebookSplitters();
  }

  var NB_EXPLORER_W_KEY = "llm_proxy_nb_explorer_w";
  var NB_CHAT_W_KEY = "llm_proxy_nb_chat_w";
  var autoCollapsedNotebook = false;

  function syncNotebookSidebarAutoCollapse(editorOpen) {
    // In VS Code workbench mode, Sources & Notes live directly in the left Explorer tree,
    // so keep the Explorer sidebar open when opening editor tabs.
    if (document.body && document.body.classList.contains("vscode-workbench")) {
      return;
    }
    var panel = document.getElementById("notebooks-panel");
    if (panel && editorOpen && window.innerWidth >= 900) {
      if (!autoCollapsedNotebook) {
        autoCollapsedNotebook = true;
        document.body.classList.add("sidebar-collapsed");
        var appSb = document.getElementById("app-sidebar");
        if (appSb) appSb.inert = true;
        var collapseBtn = document.getElementById("sidebar-collapse-btn");
        var expandBtn = document.getElementById("sidebar-expand-btn");
        if (collapseBtn) collapseBtn.setAttribute("aria-expanded", "false");
        if (expandBtn) expandBtn.setAttribute("aria-expanded", "false");
      }
    } else if (!panel) {
      autoCollapsedNotebook = false;
    }
  }

  function applySavedNotebookWidths() {
    var panel = document.getElementById("notebooks-panel");
    if (!panel) return;
    try {
      var ew = Number(window.localStorage.getItem(NB_EXPLORER_W_KEY) || "0");
      if (ew >= 200 && ew <= 520) {
        panel.style.setProperty("--nb-explorer-w", ew + "px");
        var expSplit = document.getElementById("notebook-splitter-explorer");
        if (expSplit) expSplit.setAttribute("aria-valuenow", String(Math.round(ew)));
      }
      var cw = Number(window.localStorage.getItem(NB_CHAT_W_KEY) || "0");
      if (cw >= 280 && cw <= 760) {
        panel.style.setProperty("--nb-chat-w", cw + "px");
        var chatSplit = document.getElementById("notebook-splitter-chat");
        if (chatSplit) chatSplit.setAttribute("aria-valuenow", String(Math.round(cw)));
      }
    } catch (err) {
      // Ignore storage errors
    }
  }

  function syncNotebookSplitters() {
    var panel = document.getElementById("notebooks-panel");
    var drawer = document.getElementById("notebook-right-sidebar");
    var editorPane = document.getElementById("notebook-editor-pane");
    var expSplit = document.getElementById("notebook-splitter-explorer");
    var chatSplit = document.getElementById("notebook-splitter-chat");
    if (!panel) return;
    var explorerOpen = Boolean(drawer && drawer.classList.contains("open"));
    var editorOpen = Boolean(editorPane && !editorPane.hidden);
    panel.classList.toggle("has-open-editor", editorOpen);
    syncNotebookSidebarAutoCollapse(editorOpen);
    if (expSplit) expSplit.hidden = !(explorerOpen && (editorOpen || window.innerWidth >= 900));
    if (chatSplit) chatSplit.hidden = !editorOpen;
    applySavedNotebookWidths();
    if (UI.layoutMonaco) UI.layoutMonaco();
  }

  function initNotebookSplitters() {
    var panel = document.getElementById("notebooks-panel");
    if (!panel || panel.dataset.splittersBound === "1") return;
    panel.dataset.splittersBound = "1";
    syncNotebookSplitters();

    function setExplorerWidth(px) {
      var clamped = Math.max(200, Math.min(520, Math.round(px)));
      panel.style.setProperty("--nb-explorer-w", clamped + "px");
      var expSplit = document.getElementById("notebook-splitter-explorer");
      if (expSplit) expSplit.setAttribute("aria-valuenow", String(clamped));
      try {
        window.localStorage.setItem(NB_EXPLORER_W_KEY, String(clamped));
      } catch (err) {}
      if (UI.layoutMonaco) UI.layoutMonaco();
    }

    function setChatWidth(px) {
      var clamped = Math.max(280, Math.min(760, Math.round(px)));
      panel.style.setProperty("--nb-chat-w", clamped + "px");
      var chatSplit = document.getElementById("notebook-splitter-chat");
      if (chatSplit) chatSplit.setAttribute("aria-valuenow", String(clamped));
      try {
        window.localStorage.setItem(NB_CHAT_W_KEY, String(clamped));
      } catch (err) {}
      if (UI.layoutMonaco) UI.layoutMonaco();
    }

    var expSplit = document.getElementById("notebook-splitter-explorer");
    if (expSplit) {
      expSplit.addEventListener("pointerdown", function (e) {
        if (window.innerWidth < 900) return;
        e.preventDefault();
        if (expSplit.setPointerCapture) {
          try { expSplit.setPointerCapture(e.pointerId); } catch (err) {}
        }
        expSplit.classList.add("dragging");
        document.body.classList.add("resizing-col");
        var startX = e.clientX;
        var drawer = document.getElementById("notebook-right-sidebar");
        var startW = drawer ? drawer.getBoundingClientRect().width : 280;
        function onMove(ev) {
          setExplorerWidth(startW + (ev.clientX - startX));
        }
        function onUp() {
          expSplit.classList.remove("dragging");
          document.body.classList.remove("resizing-col");
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
        }
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      });
      expSplit.addEventListener("dblclick", function () {
        setExplorerWidth(280);
      });
      expSplit.addEventListener("keydown", function (e) {
        var drawer = document.getElementById("notebook-right-sidebar");
        var curW = drawer ? drawer.getBoundingClientRect().width : 280;
        if (e.key === "ArrowRight") {
          e.preventDefault();
          setExplorerWidth(curW + 24);
        } else if (e.key === "ArrowLeft") {
          e.preventDefault();
          setExplorerWidth(curW - 24);
        }
      });
    }

    var chatSplit = document.getElementById("notebook-splitter-chat");
    if (chatSplit) {
      chatSplit.addEventListener("pointerdown", function (e) {
        if (window.innerWidth < 900) return;
        e.preventDefault();
        if (chatSplit.setPointerCapture) {
          try { chatSplit.setPointerCapture(e.pointerId); } catch (err) {}
        }
        chatSplit.classList.add("dragging");
        document.body.classList.add("resizing-col");
        var startX = e.clientX;
        var chatPane = document.getElementById("notebook-chat-pane");
        var startW = chatPane ? chatPane.getBoundingClientRect().width : 420;
        function onMove(ev) {
          setChatWidth(startW - (ev.clientX - startX));
        }
        function onUp() {
          chatSplit.classList.remove("dragging");
          document.body.classList.remove("resizing-col");
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
        }
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      });
      chatSplit.addEventListener("dblclick", function () {
        setChatWidth(420);
      });
      chatSplit.addEventListener("keydown", function (e) {
        var chatPane = document.getElementById("notebook-chat-pane");
        var curW = chatPane ? chatPane.getBoundingClientRect().width : 420;
        if (e.key === "ArrowLeft") {
          e.preventDefault();
          setChatWidth(curW + 24);
        } else if (e.key === "ArrowRight") {
          e.preventDefault();
          setChatWidth(curW - 24);
        }
      });
    }
  }

  function setNotebookRightOpen(open, restoreFocus) {
    var panel = document.getElementById("notebooks-panel");
    var drawer = document.getElementById("notebook-right-sidebar");
    var toggleBtn = document.getElementById("notebook-right-toggle");
    if (!panel || !drawer) return;
    if (open && window.innerWidth < 900) {
      var leftSidebar = document.getElementById("app-sidebar");
      var leftBackdrop = document.getElementById("sidebar-backdrop");
      var leftToggle = document.getElementById("sidebar-toggle");
      if (leftSidebar) leftSidebar.classList.remove("open");
      if (leftBackdrop) leftBackdrop.classList.remove("open");
      document.body.classList.remove("sidebar-open");
      if (leftToggle) leftToggle.setAttribute("aria-expanded", "false");
    }
    panel.dataset.rightOpen = open ? "true" : "false";
    drawer.dataset.rightOpen = open ? "true" : "false";
    drawer.classList.toggle("open", Boolean(open));
    syncNotebookRightSidebar();
    if (!open && restoreFocus && toggleBtn) {
      toggleBtn.focus();
    }
  }

  function setNotebookRightTab(tab) {
    var panel = document.getElementById("notebooks-panel");
    var drawer = document.getElementById("notebook-right-sidebar");
    var resolved = tab === "notes" ? "notes" : "sources";
    if (panel) panel.dataset.rightTab = resolved;
    if (drawer) drawer.dataset.rightTab = resolved;
    var srcTab = document.getElementById("notebook-right-tab-sources");
    var notesTab = document.getElementById("notebook-right-tab-notes");
    var srcPane = document.getElementById("notebook-right-pane-sources");
    var notesPane = document.getElementById("notebook-right-pane-notes");
    if (srcTab) {
      srcTab.classList.toggle("active", resolved === "sources");
      srcTab.setAttribute("aria-selected", resolved === "sources" ? "true" : "false");
    }
    if (notesTab) {
      notesTab.classList.toggle("active", resolved === "notes");
      notesTab.setAttribute("aria-selected", resolved === "notes" ? "true" : "false");
    }
    if (srcPane) srcPane.hidden = resolved !== "sources";
    if (notesPane) notesPane.hidden = resolved !== "notes";
  }

  window.addEventListener("resize", syncNotebookRightSidebar);

  document.addEventListener("click", function (e) {
    var target = e.target;
    if (!(target instanceof Element)) return;

    var rightToggleBtn = target.closest("#notebook-right-toggle");
    if (rightToggleBtn) {
      var rightDrawer = document.getElementById("notebook-right-sidebar");
      var isRightOpen = rightDrawer && rightDrawer.classList.contains("open");
      setNotebookRightOpen(!isRightOpen, isRightOpen);
      return;
    }

    if (target.closest("#notebook-right-close") || target.closest("#notebook-right-backdrop")) {
      setNotebookRightOpen(false, true);
      return;
    }

    var rightTabBtn = target.closest("[data-right-tab-btn]");
    if (rightTabBtn) {
      setNotebookRightTab(rightTabBtn.getAttribute("data-right-tab-btn"));
      setNotebookRightOpen(true, false);
    }
  });

  document.addEventListener("change", function (e) {
    var target = e.target;
    if (target instanceof HTMLInputElement && target.id === "setting-ctrl-enter-to-send") {
      try {
        window.localStorage.setItem(CTRL_ENTER_SEND_KEY, target.checked ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
      syncGeneralSettingsUI();
      return;
    }
    if (target instanceof HTMLInputElement && target.id === "setting-fast-write-finish") {
      try {
        window.localStorage.setItem(FAST_WRITE_KEY, target.checked ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
      syncGeneralSettingsUI();
      return;
    }
    if (target instanceof HTMLInputElement && target.id === "setting-editor-autosave") {
      try {
        window.localStorage.setItem(EDITOR_AUTOSAVE_KEY, target.checked ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
      syncGeneralSettingsUI();
      return;
    }
    if (target instanceof HTMLInputElement && target.id === "setting-editor-autocomplete") {
      try {
        window.localStorage.setItem(EDITOR_AUTOCOMPLETE_KEY, target.checked ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
      syncGeneralSettingsUI();
      if (UI.syncMonacoEditorOptions) UI.syncMonacoEditorOptions();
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

  UI.getCtrlEnterToSendEnabled = getCtrlEnterToSendEnabled;
  UI.getFastWriteFinishEnabled = getFastWriteFinishEnabled;
  UI.getEditorAutosaveEnabled = getEditorAutosaveEnabled;
  UI.getEditorAutocompleteEnabled = getEditorAutocompleteEnabled;
  UI.syncGeneralSettingsUI = syncGeneralSettingsUI;
  UI.syncNotebookRightSidebar = syncNotebookRightSidebar;
  UI.syncNotebookSplitters = syncNotebookSplitters;
  UI.initNotebookSplitters = initNotebookSplitters;
  UI.setNotebookRightOpen = setNotebookRightOpen;
  UI.setNotebookRightTab = setNotebookRightTab;
  UI.initNodesPanel = initNodesPanel;
})();
