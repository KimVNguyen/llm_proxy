/**
 * General composer settings, notebook right-drawer controls, and nodes/instances modals.
 */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});
  var defaultBroadcastIp =
    (document.body && document.body.dataset.defaultBroadcastIp) || "192.168.1.255";
  var ENTER_SEND_KEY = "llm_proxy_enter_to_send";
  var CTRL_ENTER_SEND_KEY = "llm_proxy_ctrl_enter_to_send";
  var FAST_WRITE_KEY = "llm_proxy_fast_write_finish";

  function getEnterToSendEnabled() {
    try {
      return window.localStorage.getItem(ENTER_SEND_KEY) !== "0";
    } catch (err) {
      return true;
    }
  }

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

  function syncGeneralSettingsUI() {
    var enterEnabled = getEnterToSendEnabled();
    var ctrlEnterEnabled = getCtrlEnterToSendEnabled();
    var cb = document.getElementById("setting-enter-to-send");
    if (cb instanceof HTMLInputElement) cb.checked = enterEnabled;
    var ctrlCb = document.getElementById("setting-ctrl-enter-to-send");
    if (ctrlCb instanceof HTMLInputElement) ctrlCb.checked = ctrlEnterEnabled;
    var hintText = "Use Send button to send \u00b7 Enter for new line";
    if (enterEnabled && ctrlEnterEnabled) {
      hintText = "Enter or Ctrl+Enter to send \u00b7 Shift+Enter for new line";
    } else if (ctrlEnterEnabled) {
      hintText = "Ctrl+Enter to send \u00b7 Enter for new line";
    } else if (enterEnabled) {
      hintText = "Enter to send \u00b7 Shift+Enter for new line";
    }
    document.querySelectorAll(".chat-composer-hint").forEach(function (hint) {
      hint.textContent = hintText;
    });
    var fastCb = document.getElementById("setting-fast-write-finish");
    if (fastCb instanceof HTMLInputElement) fastCb.checked = getFastWriteFinishEnabled();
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
    if (target instanceof HTMLInputElement && target.id === "setting-enter-to-send") {
      try {
        window.localStorage.setItem(ENTER_SEND_KEY, target.checked ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
      syncGeneralSettingsUI();
      return;
    }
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

  UI.getEnterToSendEnabled = getEnterToSendEnabled;
  UI.getCtrlEnterToSendEnabled = getCtrlEnterToSendEnabled;
  UI.getFastWriteFinishEnabled = getFastWriteFinishEnabled;
  UI.syncGeneralSettingsUI = syncGeneralSettingsUI;
  UI.syncNotebookRightSidebar = syncNotebookRightSidebar;
  UI.setNotebookRightOpen = setNotebookRightOpen;
  UI.setNotebookRightTab = setNotebookRightTab;
  UI.initNodesPanel = initNodesPanel;
})();
