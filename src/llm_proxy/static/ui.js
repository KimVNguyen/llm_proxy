(function () {
  "use strict";

  var mountPath = (document.body && document.body.dataset.mountPath) || "/ui";
  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});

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
    var activityExplorerBtn = document.getElementById("activity-explorer-btn");
    var activityChatsBtn = document.getElementById("activity-chats-btn");
    var activityWorkspaceBtn = document.getElementById("activity-workspace-btn");
    var activitySearchBtn = document.getElementById("activity-search-btn");
    var sidebarTitleEl = document.getElementById("vscode-sidebar-title");
    var commandTriggerBtn = document.getElementById("vscode-command-trigger");
    var toggleLeftBtn = document.getElementById("vscode-toggle-left-btn");
    var toggleRightBtn = document.getElementById("vscode-toggle-right-btn");
    var sidebarSplitter = document.getElementById("vscode-sidebar-splitter");
    var SIDEBAR_W_KEY = "llm_proxy_vscode_sidebar_w";
    var SIDEBAR_VIEW_KEY = "llm_proxy_sidebar_view";
    var RIGHT_COLLAPSED_KEY = "llm_proxy_vscode_right_collapsed";
    var inflight = 0;
    var lastUrlTab = new URLSearchParams(window.location.search).get("tab") || "chat";

    function currentSidebarView() {
      var v = sidebar ? sidebar.getAttribute("data-sidebar-view") : "";
      if (v === "notebooks") return "notebooks";
      if (v === "workspace") return "workspace";
      return "chats";
    }

    function setSidebarView(view, persist) {
      var normalized =
        view === "notebooks" ? "notebooks" : view === "workspace" ? "workspace" : "chats";
      if (sidebar) sidebar.setAttribute("data-sidebar-view", normalized);
      if (sidebarTitleEl) {
        sidebarTitleEl.textContent =
          normalized === "notebooks"
            ? "NOTEBOOKS"
            : normalized === "workspace"
              ? "PROJECTS"
              : "CHATS";
      }
      var activeSectionId =
        normalized === "notebooks"
          ? "sidebar-notebooks-section"
          : normalized === "workspace"
            ? "sidebar-projects-section"
            : "sidebar-chats-section";
      var activeSection = document.getElementById(activeSectionId);
      if (activeSection instanceof HTMLDetailsElement) {
        activeSection.open = true;
      }
      var newSummary = document.querySelector("#sidebar-new-menu > summary");
      if (newSummary) {
        var modeLabel =
          normalized === "notebooks"
            ? "New Notebook"
            : normalized === "workspace"
              ? "New Project"
              : "New Chat";
        newSummary.setAttribute("title", modeLabel + " (or switch type)");
        newSummary.setAttribute("aria-label", modeLabel);
      }
      var newChatItem = document.querySelector("#sidebar-new-menu .sidebar-new-chat-item");
      var newNbItem = document.querySelector("#sidebar-new-menu .new-notebook-btn");
      var newProjItem = document.querySelector("#sidebar-new-menu .sidebar-new-project-item");
      if (newChatItem) newChatItem.classList.toggle("is-primary-mode-action", normalized === "chats");
      if (newNbItem) newNbItem.classList.toggle("is-primary-mode-action", normalized === "notebooks");
      if (newProjItem) newProjItem.classList.toggle("is-primary-mode-action", normalized === "workspace");
      syncWorkbenchButtons();
      if (persist !== false) {
        try {
          window.localStorage.setItem(SIDEBAR_VIEW_KEY, normalized);
        } catch (err) {}
      }
    }

    function syncWorkbenchButtons() {
      var leftCollapsed = document.body.classList.contains("sidebar-collapsed");
      var rightCollapsed = document.body.classList.contains("chat-pane-collapsed");
      var activeView = currentSidebarView();
      if (collapseBtn) collapseBtn.setAttribute("aria-expanded", leftCollapsed ? "false" : "true");
      if (expandBtn) expandBtn.setAttribute("aria-expanded", leftCollapsed ? "false" : "true");
      if (toggleLeftBtn) {
        toggleLeftBtn.setAttribute("aria-expanded", leftCollapsed ? "false" : "true");
        toggleLeftBtn.classList.toggle("active", !leftCollapsed);
      }
      if (activityExplorerBtn) {
        var nbActive = !leftCollapsed && activeView === "notebooks";
        activityExplorerBtn.setAttribute("aria-expanded", nbActive ? "true" : "false");
        activityExplorerBtn.classList.toggle("active", nbActive);
      }
      if (activityChatsBtn) {
        var chatsActive = !leftCollapsed && activeView === "chats";
        activityChatsBtn.setAttribute("aria-expanded", chatsActive ? "true" : "false");
        activityChatsBtn.classList.toggle("active", chatsActive);
      }
      if (activityWorkspaceBtn) {
        var wsActive = !leftCollapsed && activeView === "workspace";
        activityWorkspaceBtn.setAttribute("aria-expanded", wsActive ? "true" : "false");
        activityWorkspaceBtn.classList.toggle("active", wsActive);
      }
      if (toggleRightBtn) {
        toggleRightBtn.setAttribute("aria-expanded", rightCollapsed ? "false" : "true");
        toggleRightBtn.classList.toggle("active", !rightCollapsed);
      }
    }

    function syncSidebarInert() {
      if (!sidebar) return;
      var isDesktop = window.innerWidth >= 900;
      var isHidden = isDesktop
        ? document.body.classList.contains("sidebar-collapsed")
        : !sidebar.classList.contains("open");
      sidebar.inert = isHidden;
      sidebar.setAttribute("aria-hidden", isHidden ? "true" : "false");
      syncWorkbenchButtons();
    }

    function openSidebar() {
      if (window.innerWidth < 900 && UI.setNotebookRightOpen) {
        UI.setNotebookRightOpen(false, false);
      }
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
      syncSidebarInert();
      if (UI.layoutMonaco) UI.layoutMonaco();
      try {
        window.localStorage.setItem(STORAGE_KEY, collapsed ? "1" : "0");
      } catch (err) {
        // Ignore storage errors in private browsing modes.
      }
    }

    function setRightChatCollapsed(collapsed) {
      document.body.classList.toggle("chat-pane-collapsed", collapsed);
      syncWorkbenchButtons();
      if (UI.layoutMonaco) UI.layoutMonaco();
      try {
        window.localStorage.setItem(RIGHT_COLLAPSED_KEY, collapsed ? "1" : "0");
      } catch (err) {}
    }

    function focusSidebarSearch() {
      if (window.innerWidth >= 900) {
        if (document.body.classList.contains("sidebar-collapsed")) {
          setDesktopCollapsed(false);
        }
      } else {
        openSidebar();
      }
      var view = currentSidebarView();
      var searchId = view === "notebooks"
        ? "sidebar-notebooks-search"
        : (view === "workspace" ? "sidebar-projects-search" : "sidebar-chats-search");
      var searchInp = document.getElementById(searchId) || document.querySelector("[data-section-search]");
      if (searchInp instanceof HTMLElement) {
        searchInp.focus();
      }
    }

    function setSidebarWidth(px) {
      var clamped = Math.max(200, Math.min(480, Math.round(px)));
      document.documentElement.style.setProperty("--sidebar-width", clamped + "px");
      if (sidebarSplitter) sidebarSplitter.setAttribute("aria-valuenow", String(clamped));
      try {
        window.localStorage.setItem(SIDEBAR_W_KEY, String(clamped));
      } catch (err) {}
      if (UI.layoutMonaco) UI.layoutMonaco();
    }

    try {
      if (window.localStorage.getItem(STORAGE_KEY) === "1") {
        document.body.classList.add("sidebar-collapsed");
      }
      if (window.localStorage.getItem(RIGHT_COLLAPSED_KEY) === "1") {
        document.body.classList.add("chat-pane-collapsed");
      }
      var savedSw = Number(window.localStorage.getItem(SIDEBAR_W_KEY) || "0");
      if (savedSw >= 200 && savedSw <= 480) {
        document.documentElement.style.setProperty("--sidebar-width", savedSw + "px");
        if (sidebarSplitter) sidebarSplitter.setAttribute("aria-valuenow", String(Math.round(savedSw)));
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
      var t = params.get("tab") || "chat";
      if (t === "nodes" || t === "requests" || t === "batch" || t === "mcp") {
        t = "settings";
      }
      setActiveTab(t);
      if (t !== lastUrlTab) {
        lastUrlTab = t;
        if (t === "notebooks") setSidebarView("notebooks", true);
        else if (t === "workspace") setSidebarView("workspace", true);
        else if (t === "chat") setSidebarView("chats", true);
      }
    }

    function handleActivityViewClick(targetView) {
      if (window.innerWidth >= 900) {
        var isCollapsed = document.body.classList.contains("sidebar-collapsed");
        if (isCollapsed) {
          setSidebarView(targetView, true);
          setDesktopCollapsed(false);
        } else if (currentSidebarView() === targetView) {
          setDesktopCollapsed(true);
        } else {
          setSidebarView(targetView, true);
        }
      } else {
        if (sidebar && sidebar.classList.contains("open") && currentSidebarView() === targetView) {
          closeSidebar(true);
        } else {
          setSidebarView(targetView, true);
          openSidebar();
        }
      }
    }

    if (toggleBtn) toggleBtn.addEventListener("click", toggleSidebar);
    if (closeBtn) closeBtn.addEventListener("click", function () { closeSidebar(true); });
    if (backdrop) backdrop.addEventListener("click", function () { closeSidebar(true); });
    if (collapseBtn) collapseBtn.addEventListener("click", function () { setDesktopCollapsed(true); });
    if (expandBtn) expandBtn.addEventListener("click", function () { setDesktopCollapsed(false); });
    if (toggleLeftBtn) {
      toggleLeftBtn.addEventListener("click", function () {
        setDesktopCollapsed(!document.body.classList.contains("sidebar-collapsed"));
      });
    }
    if (activityExplorerBtn) {
      activityExplorerBtn.addEventListener("click", function () {
        handleActivityViewClick("notebooks");
      });
    }
    if (activityWorkspaceBtn) {
      activityWorkspaceBtn.addEventListener("click", function () {
        setSidebarView("workspace", true);
        if (window.innerWidth >= 900 && document.body.classList.contains("sidebar-collapsed")) {
          setDesktopCollapsed(false);
        }
      });
    }
    if (activityChatsBtn) {
      activityChatsBtn.addEventListener("click", function () {
        handleActivityViewClick("chats");
      });
    }
    document.addEventListener("click", function (e) {
      var target = e.target;
      if (!(target instanceof Element)) return;
      var toggleBtnEl = target.closest("[data-toggle-notebook-accordion]");
      if (!toggleBtnEl) return;
      e.preventDefault();
      e.stopPropagation();
      var acc = toggleBtnEl.closest(".sidebar-notebook-accordion");
      if (!acc) return;
      var willOpen = !acc.classList.contains("is-open");
      acc.classList.toggle("is-open", willOpen);
      toggleBtnEl.setAttribute("aria-expanded", willOpen ? "true" : "false");
    });
    if (activitySearchBtn) activitySearchBtn.addEventListener("click", openQuickOpen);
    if (commandTriggerBtn) commandTriggerBtn.addEventListener("click", openQuickOpen);

    /* ---- Quick Open Palette (Ctrl+K / Cmd+K) ---- */
    var quickOpenDlg = document.getElementById("vscode-quick-open");
    var quickOpenInput = document.getElementById("vscode-quick-open-input");
    var quickOpenList = document.getElementById("vscode-quick-open-list");
    var quickOpenItems = [];
    var quickOpenSelectedIdx = 0;

    function collectQuickOpenItems() {
      var items = [];
      document.querySelectorAll(".sidebar-notebook-link").forEach(function (el) {
        var label = el.textContent ? el.textContent.trim() : "";
        if (label) items.push({ kind: "Notebook", label: label, el: el });
      });
      document.querySelectorAll("[data-open-source]").forEach(function (el) {
        var labelEl = el.querySelector(".vscode-tree-label");
        var label = labelEl ? labelEl.textContent.trim() : "";
        if (label) items.push({ kind: "Source", label: label, el: el });
      });
      document.querySelectorAll("[data-open-note]").forEach(function (el) {
        var labelEl = el.querySelector(".vscode-tree-label");
        var label = labelEl ? labelEl.textContent.trim() : "";
        if (label) items.push({ kind: "Note", label: label, el: el });
      });
      document.querySelectorAll("#sidebar-chats-section .sidebar-chat-link").forEach(function (el) {
        var label = el.textContent ? el.textContent.trim() : "";
        if (label) items.push({ kind: "Chat", label: label, el: el });
      });
      var newChatBtn = document.querySelector(".vscode-inline-new-chat");
      if (newChatBtn) items.push({ kind: "Action", label: "New Chat", el: newChatBtn });
      var newNbBtn = document.querySelector(".vscode-inline-new-nb");
      if (newNbBtn) items.push({ kind: "Action", label: "New Notebook", el: newNbBtn });
      var newSrcBtn = document.querySelector("[data-quick-new-source]");
      if (newSrcBtn) items.push({ kind: "Action", label: "New Markdown Source", el: newSrcBtn });
      var newNoteBtn = document.querySelector("[data-quick-new-note]");
      if (newNoteBtn) items.push({ kind: "Action", label: "New Note", el: newNoteBtn });
      var settingsEl = document.getElementById("sidebar-settings-link");
      if (settingsEl) items.push({ kind: "Action", label: "Open Settings", el: settingsEl });
      return items;
    }

    function renderQuickOpenList(query) {
      if (!quickOpenList) return;
      var q = (query || "").trim().toLowerCase();
      var all = collectQuickOpenItems();
      quickOpenItems = q
        ? all.filter(function (it) {
            return (it.label + " " + it.kind).toLowerCase().indexOf(q) !== -1;
          })
        : all;
      quickOpenItems = quickOpenItems.slice(0, 30);
      if (quickOpenSelectedIdx >= quickOpenItems.length) quickOpenSelectedIdx = 0;
      quickOpenList.textContent = "";
      if (!quickOpenItems.length) {
        var empty = document.createElement("div");
        empty.className = "vscode-empty-hint";
        empty.textContent = "No matching items.";
        quickOpenList.appendChild(empty);
        return;
      }
      quickOpenItems.forEach(function (it, idx) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "vscode-quick-open-item" + (idx === quickOpenSelectedIdx ? " active" : "");
        btn.setAttribute("role", "option");
        var lbl = document.createElement("span");
        lbl.textContent = it.label;
        var kind = document.createElement("span");
        kind.className = "vscode-quick-open-kind";
        kind.textContent = it.kind;
        btn.appendChild(lbl);
        btn.appendChild(kind);
        btn.addEventListener("click", function () {
          activateQuickOpenItem(idx);
        });
        quickOpenList.appendChild(btn);
      });
    }

    function activateQuickOpenItem(idx) {
      var item = quickOpenItems[idx];
      if (!item || !item.el) return;
      if (quickOpenDlg && quickOpenDlg.open) quickOpenDlg.close();
      item.el.click();
    }

    function openQuickOpen() {
      if (!quickOpenDlg || !quickOpenInput) {
        focusSidebarSearch();
        return;
      }
      quickOpenSelectedIdx = 0;
      quickOpenInput.value = "";
      renderQuickOpenList("");
      if (!quickOpenDlg.open) quickOpenDlg.showModal();
      quickOpenInput.focus();
    }

    if (quickOpenDlg && quickOpenInput) {
      quickOpenInput.addEventListener("input", function () {
        quickOpenSelectedIdx = 0;
        renderQuickOpenList(quickOpenInput.value);
      });
      quickOpenInput.addEventListener("keydown", function (e) {
        if (e.key === "ArrowDown") {
          e.preventDefault();
          if (quickOpenItems.length) {
            quickOpenSelectedIdx = (quickOpenSelectedIdx + 1) % quickOpenItems.length;
            renderQuickOpenList(quickOpenInput.value);
          }
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          if (quickOpenItems.length) {
            quickOpenSelectedIdx =
              (quickOpenSelectedIdx - 1 + quickOpenItems.length) % quickOpenItems.length;
            renderQuickOpenList(quickOpenInput.value);
          }
        } else if (e.key === "Enter") {
          e.preventDefault();
          activateQuickOpenItem(quickOpenSelectedIdx);
        }
      });
      quickOpenDlg.addEventListener("click", function (e) {
        if (e.target === quickOpenDlg) quickOpenDlg.close();
      });
    }

    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openQuickOpen();
      }
    });
    if (toggleRightBtn) {
      toggleRightBtn.addEventListener("click", function () {
        setRightChatCollapsed(!document.body.classList.contains("chat-pane-collapsed"));
      });
    }
    if (sidebarSplitter) {
      sidebarSplitter.addEventListener("pointerdown", function (e) {
        if (window.innerWidth < 900) return;
        e.preventDefault();
        if (sidebarSplitter.setPointerCapture) {
          try { sidebarSplitter.setPointerCapture(e.pointerId); } catch (err) {}
        }
        sidebarSplitter.classList.add("dragging");
        document.body.classList.add("resizing-col");
        var startX = e.clientX;
        var startW = sidebar ? sidebar.getBoundingClientRect().width : 272;
        function onMove(ev) {
          setSidebarWidth(startW + (ev.clientX - startX));
        }
        function onUp() {
          sidebarSplitter.classList.remove("dragging");
          document.body.classList.remove("resizing-col");
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
        }
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      });
      sidebarSplitter.addEventListener("dblclick", function () {
        setSidebarWidth(272);
      });
      sidebarSplitter.addEventListener("keydown", function (e) {
        var curW = sidebar ? sidebar.getBoundingClientRect().width : 272;
        if (e.key === "ArrowRight") {
          e.preventDefault();
          setSidebarWidth(curW + 24);
        } else if (e.key === "ArrowLeft") {
          e.preventDefault();
          setSidebarWidth(curW - 24);
        }
      });
    }

    /* ---- Resizable Vertical Split Between Left Sidebar Accordions (Notebooks / Chats) ---- */
    var SIDEBAR_SPLIT_KEY = "llm_proxy_sidebar_split_ratio";

    function setSidebarSplitRatio(pct) {
      var clamped = Math.max(15, Math.min(85, Math.round(pct * 10) / 10));
      var panes = document.getElementById("sidebar-chats");
      if (panes) {
        panes.style.setProperty("--sidebar-top-ratio", clamped + "%");
      }
      var sep = document.getElementById("vscode-sidebar-panes-splitter");
      if (sep) sep.setAttribute("aria-valuenow", String(Math.round(clamped)));
      try {
        window.localStorage.setItem(SIDEBAR_SPLIT_KEY, String(clamped));
      } catch (err) {}
    }

    function syncSidebarPaneSplitter() {
      var panes = document.getElementById("sidebar-chats");
      var topSec = document.getElementById("sidebar-notebooks-section");
      var botSec = document.getElementById("sidebar-chats-section");
      var sep = document.getElementById("vscode-sidebar-panes-splitter");
      if (!panes || !topSec || !botSec || !sep) return;
      var bothOpen = topSec.open && botSec.open;
      sep.hidden = !bothOpen;
      panes.classList.toggle("single-pane-open", !bothOpen);
      try {
        var savedRatio = Number(window.localStorage.getItem(SIDEBAR_SPLIT_KEY) || "0");
        if (savedRatio >= 15 && savedRatio <= 85) {
          panes.style.setProperty("--sidebar-top-ratio", savedRatio + "%");
          sep.setAttribute("aria-valuenow", String(Math.round(savedRatio)));
        }
      } catch (err) {}
    }

    syncSidebarPaneSplitter();
    document.addEventListener("htmx:afterSettle", syncSidebarPaneSplitter);
    document.addEventListener(
      "toggle",
      function (e) {
        var el = e.target;
        if (
          el instanceof Element &&
          (el.id === "sidebar-notebooks-section" || el.id === "sidebar-chats-section")
        ) {
          syncSidebarPaneSplitter();
        }
      },
      true
    );

    document.addEventListener("pointerdown", function (e) {
      var target = e.target;
      if (!(target instanceof Element)) return;
      var sep = target.closest("#vscode-sidebar-panes-splitter");
      if (!sep) return;
      var panes = document.getElementById("sidebar-chats");
      var topSec = document.getElementById("sidebar-notebooks-section");
      var botSec = document.getElementById("sidebar-chats-section");
      if (!panes || !topSec || !botSec || !topSec.open || !botSec.open) return;
      e.preventDefault();
      if (sep.setPointerCapture) {
        try { sep.setPointerCapture(e.pointerId); } catch (err) {}
      }
      sep.classList.add("dragging");
      document.body.classList.add("resizing-row");
      var toolbar = panes.querySelector(".vscode-sidebar-toolbar");
      var toolbarH = toolbar ? toolbar.getBoundingClientRect().height : 0;
      var panesRect = panes.getBoundingClientRect();
      var availH = Math.max(160, panesRect.height - toolbarH);
      function onMove(ev) {
        var relY = ev.clientY - (panesRect.top + toolbarH);
        setSidebarSplitRatio((relY / availH) * 100);
      }
      function onUp() {
        sep.classList.remove("dragging");
        document.body.classList.remove("resizing-row");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    });

    document.addEventListener("dblclick", function (e) {
      var target = e.target;
      if (target instanceof Element && target.closest("#vscode-sidebar-panes-splitter")) {
        setSidebarSplitRatio(55);
      }
    });

    document.addEventListener("keydown", function (e) {
      var target = e.target;
      if (!(target instanceof Element) || target.id !== "vscode-sidebar-panes-splitter") return;
      var cur = Number(target.getAttribute("aria-valuenow") || "55");
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSidebarSplitRatio(cur - 5);
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        setSidebarSplitRatio(cur + 5);
      }
    });
    UI.setRightChatCollapsed = setRightChatCollapsed;
    document.addEventListener("click", function (e) {
      var target = e.target;
      if (!(target instanceof Element)) return;
      if (target.closest("#mobile-new-chat-btn")) {
        setActiveTab("chat");
        closeSidebar();
      }
    });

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
          target.closest(".sidebar-notebook-child") ||
          target.closest(".sidebar-notebook-chat-link") ||
          target.closest(".new-notebook-btn")
        ) {
          var newNbMenu = document.getElementById("sidebar-new-menu");
          if (newNbMenu) newNbMenu.open = false;
          setActiveTab("notebooks");
          closeSidebar();
          return;
        }
        if (
          target.closest(".sidebar-new-project-item") ||
          target.closest("#sidebar-projects-section .sidebar-chat-link") ||
          target.closest("#sidebar-projects-section .vscode-icon-btn")
        ) {
          var newProjMenu = document.getElementById("sidebar-new-menu");
          if (newProjMenu) newProjMenu.open = false;
          setActiveTab("workspace");
          setSidebarView("workspace", true);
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
        var openActionMenu = document.querySelector("details.chat-export-menu[open]");
        if (openActionMenu) {
          openActionMenu.open = false;
          var menuSummary = openActionMenu.querySelector("summary");
          if (menuSummary instanceof HTMLElement) menuSummary.focus();
          return;
        }
        var nbRightDrawer = document.getElementById("notebook-right-sidebar");
        if (nbRightDrawer && nbRightDrawer.classList.contains("open") && UI.setNotebookRightOpen) {
          UI.setNotebookRightOpen(false, true);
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

    document.querySelectorAll("details.chat-export-menu[open]").forEach(function (menu) {
      if (target.closest(".chat-export-item") || !menu.contains(target)) {
        menu.open = false;
      }
    });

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
          Promise.resolve(
            window.htmx.ajax("POST", url, {
              target: "#sidebar-chats",
              swap: "outerHTML",
              values: { title: next },
            })
          ).then(function () {
            if (opts.onRenamed) opts.onRenamed(targetId, next);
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
        onRenamed: function (id, title) {
          var heading = document.getElementById("notebook-title-heading");
          if (heading && heading.getAttribute("data-notebook-id") === String(id)) {
            heading.textContent = title.slice(0, 120);
          }
        },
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
    if (!(target instanceof HTMLInputElement)) return;
    var scope = target.getAttribute("data-section-search");
    if (!scope) return;
    var q = (target.value || "").trim().toLowerCase();
    if (scope === "chats") {
      var chatsSec = document.getElementById("sidebar-chats-section");
      if (!chatsSec) return;
      chatsSec.querySelectorAll(".sidebar-chat-item").forEach(function (item) {
        var link = item.querySelector(".sidebar-chat-link");
        var txt = (link ? link.textContent : "").toLowerCase();
        item.style.display = !q || txt.indexOf(q) !== -1 ? "" : "none";
      });
    } else if (scope === "notebooks") {
      var nbSec = document.getElementById("sidebar-notebooks-section");
      if (!nbSec) return;
      nbSec.querySelectorAll(".sidebar-notebook-accordion").forEach(function (acc) {
        var txt = (acc.textContent || "").toLowerCase();
        acc.style.display = !q || txt.indexOf(q) !== -1 ? "" : "none";
      });
    } else if (scope === "projects") {
      var projSec = document.getElementById("sidebar-projects-section");
      if (!projSec) return;
      projSec.querySelectorAll("[data-project-accordion]").forEach(function (acc) {
        var txt = (acc.textContent || "").toLowerCase();
        acc.style.display = !q || txt.indexOf(q) !== -1 ? "" : "none";
      });
    }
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
    var attachBtn = document.getElementById("chat-attach-btn");
    var fileInput = document.getElementById("chat-file-input");
    var attachPreview = document.getElementById("chat-attachments-preview");
    var composerPill = form ? form.querySelector(".chat-composer-pill") : null;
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
    if (memoryPill && harnessToggle) {
      memoryPill.addEventListener("click", function () {
        harnessToggle.click();
      });
    }

    var abortCtrl = null;
    var activeAssistantId = null;
    var activePendingApprovalId = null;
    var activePendingApprovalHandler = null;
    var navigatedAway = false;
    var userPinnedBottom = true;
    var pendingAttachments = [];
    var attachSeq = 0;
    var MAX_CLIENT_ATTACHMENTS = 5;
    var MAX_CLIENT_TOTAL_BYTES = 10 * 1024 * 1024;

    function revokePreviewUrls(list) {
      (list || []).forEach(function (att) {
        if (att && att.previewUrl) {
          try {
            URL.revokeObjectURL(att.previewUrl);
          } catch (_err) {}
        }
      });
    }

    function renderAttachmentsPreview() {
      if (!attachPreview) return;
      attachPreview.textContent = "";
      attachPreview.hidden = pendingAttachments.length === 0;
      pendingAttachments.forEach(function (att) {
        var chip = document.createElement("div");
        chip.className = "chat-attachment-chip";
        if (att.previewUrl) {
          var img = document.createElement("img");
          img.className = "chat-attachment-thumb";
          img.src = att.previewUrl;
          img.alt = att.name;
          chip.appendChild(img);
        }
        var nameSpan = document.createElement("span");
        nameSpan.className = "chat-attachment-name";
        nameSpan.textContent = att.name;
        chip.appendChild(nameSpan);

        var rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "chat-attachment-remove";
        rmBtn.setAttribute("aria-label", "Remove " + att.name);
        rmBtn.textContent = "×";
        rmBtn.addEventListener("click", function () {
          if (att.previewUrl) {
            try {
              URL.revokeObjectURL(att.previewUrl);
            } catch (_err) {}
          }
          pendingAttachments = pendingAttachments.filter(function (item) {
            return item.id !== att.id;
          });
          renderAttachmentsPreview();
        });
        chip.appendChild(rmBtn);
        attachPreview.appendChild(chip);
      });
    }

    function addFilesToPending(fileList) {
      if (!fileList || !fileList.length) return;
      var totalBytes = pendingAttachments.reduce(function (sum, item) {
        return sum + (item.file ? item.file.size : 0);
      }, 0);
      for (var i = 0; i < fileList.length; i += 1) {
        var file = fileList[i];
        if (!file) continue;
        if (pendingAttachments.length >= MAX_CLIENT_ATTACHMENTS) {
          errorEl.textContent = "Maximum " + MAX_CLIENT_ATTACHMENTS + " attachments per message.";
          errorEl.style.display = "block";
          break;
        }
        if (totalBytes + file.size > MAX_CLIENT_TOTAL_BYTES) {
          errorEl.textContent = "Total attachment size cannot exceed 10 MB.";
          errorEl.style.display = "block";
          break;
        }
        totalBytes += file.size;
        var isImage = Boolean(file.type && file.type.indexOf("image/") === 0);
        var fname = file.name && file.name.trim() ? file.name.trim() : ("pasted-image-" + (++attachSeq) + ".png");
        pendingAttachments.push({
          id: ++attachSeq,
          file: file,
          name: fname,
          isImage: isImage,
          previewUrl: isImage ? URL.createObjectURL(file) : "",
        });
      }
      renderAttachmentsPreview();
    }

    if (attachBtn && fileInput) {
      attachBtn.addEventListener("click", function () {
        fileInput.click();
      });
      fileInput.addEventListener("change", function () {
        if (fileInput.files && fileInput.files.length) {
          addFilesToPending(fileInput.files);
          fileInput.value = "";
        }
      });
    }

    input.addEventListener("paste", function (e) {
      var cd = e.clipboardData;
      if (!cd || !cd.items) return;
      var pastedFiles = [];
      for (var i = 0; i < cd.items.length; i += 1) {
        var item = cd.items[i];
        if (item && item.kind === "file") {
          var f = item.getAsFile();
          if (f) pastedFiles.push(f);
        }
      }
      if (pastedFiles.length > 0) {
        var hasText = Boolean(cd.getData && cd.getData("text/plain"));
        if (!hasText) e.preventDefault();
        addFilesToPending(pastedFiles);
      }
    });

    if (composerPill) {
      composerPill.addEventListener("dragover", function (e) {
        e.preventDefault();
        composerPill.classList.add("is-dragover");
      });
      composerPill.addEventListener("dragleave", function () {
        composerPill.classList.remove("is-dragover");
      });
      composerPill.addEventListener("drop", function (e) {
        e.preventDefault();
        composerPill.classList.remove("is-dragover");
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
          addFilesToPending(e.dataTransfer.files);
        }
      });
    }
    var isAutoScrolling = false;
    var autoScrollTarget = 0;
    var lockedScrollTop = 0;
    var lastObservedScrollTop = 0;
    var MAX_QUEUED_MESSAGES = 20;
    var isStreaming = false;
    var stopRequested = false;
    var messageQueue = [];
    var queueSeq = 0;
    var queueTray = document.getElementById("chat-queue-tray");
    var queueList = document.getElementById("chat-queue-list");
    var queueCount = document.getElementById("chat-queue-count");
    var queueClearBtn = document.getElementById("chat-queue-clear");
    var queueSendNextBtn = document.getElementById("chat-queue-send-next");

    var cardCtx = {
      mountPath: mountPath,
      onAfterDomUpdate: function () {
        if (!userPinnedBottom) {
          messagesEl.scrollTop = lockedScrollTop;
        }
      },
      onPendingApproval: function (aid, handler) {
        activePendingApprovalId = aid;
        activePendingApprovalHandler = handler;
      },
      onDecisionSent: function (aid) {
        if (activePendingApprovalId === aid) {
          activePendingApprovalId = null;
          activePendingApprovalHandler = null;
        }
      },
    };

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

    messagesEl.querySelectorAll("[data-raw-markdown]").forEach(function (el) {
      var raw = el.textContent || "";
      el.dataset.rawText = raw;
      el.innerHTML = UI.renderMarkdownLite(raw);
    });

    function autoResize() {
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
    }

    messagesEl.addEventListener("wheel", function (e) {
      if (e.deltaY < 0) {
        userPinnedBottom = false;
        lockedScrollTop = messagesEl.scrollTop;
      }
    }, { passive: true });

    messagesEl.addEventListener("scroll", function () {
      var curTop = messagesEl.scrollTop;
      if (isAutoScrolling && Math.abs(curTop - autoScrollTarget) <= 2) {
        lastObservedScrollTop = curTop;
        return;
      }
      isAutoScrolling = false;
      var gap = messagesEl.scrollHeight - curTop - messagesEl.clientHeight;
      if (curTop < lastObservedScrollTop || gap > 16) {
        userPinnedBottom = false;
        lockedScrollTop = curTop;
      } else if (gap <= 12) {
        userPinnedBottom = true;
      }
      lastObservedScrollTop = curTop;
    });

    function scrollBottom(force) {
      if (force) {
        userPinnedBottom = true;
      }
      if (force || userPinnedBottom) {
        isAutoScrolling = true;
        messagesEl.scrollTop = messagesEl.scrollHeight;
        autoScrollTarget = messagesEl.scrollTop;
        lastObservedScrollTop = autoScrollTarget;
        setTimeout(function () {
          isAutoScrolling = false;
        }, 30);
      } else {
        messagesEl.scrollTop = lockedScrollTop;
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

    function buildChatSettingsFormData() {
      var fd = new FormData();
      var modelEl = document.getElementById("chat_model");
      var sysEl = document.getElementById("chat_system_prompt");
      var tempEl = document.getElementById("chat_temperature");
      var awakeEl = document.getElementById("chat_keep_awake");
      var nbInput = form.querySelector('input[name="notebook_id"]');
      var wsInput = form.querySelector('input[name="workspace_id"]');
      fd.append("model", modelEl ? modelEl.value : "");
      fd.append("system_prompt", sysEl ? sysEl.value : "");
      fd.append("temperature", tempEl ? tempEl.value : "0.7");
      if (awakeEl && awakeEl.checked) fd.append("keep_awake", "on");
      if (UI.getFastWriteFinishEnabled && UI.getFastWriteFinishEnabled()) fd.append("fast_write_finish", "on");
      if (nbInput && nbInput.value) fd.append("notebook_id", nbInput.value);
      if (wsInput && wsInput.value) fd.append("workspace_id", wsInput.value);
      form.querySelectorAll('input[name="mcp_servers"]:checked').forEach(function (cb) {
        fd.append("mcp_servers", cb.value);
      });
      form.querySelectorAll('input[type="hidden"][name="builtin_tools"]').forEach(function (inp) {
        if (inp.value) fd.append("builtin_tools", inp.value);
      });
      form.querySelectorAll('input[name="builtin_tools"]:checked').forEach(function (cb) {
        fd.append("builtin_tools", cb.value);
      });
      return fd;
    }

    function updateExportLinks(convId) {
      var exportMenu = document.getElementById("chat-export-menu");
      var notebookMenu = document.getElementById("chat-notebook-menu");
      var mdLink = document.getElementById("chat-export-md");
      var jsonLink = document.getElementById("chat-export-json");
      if (!convId) return;
      if (exportMenu) exportMenu.style.display = "";
      if (notebookMenu) {
        notebookMenu.style.display = "";
        notebookMenu.querySelectorAll("[data-nb-action]").forEach(function (btn) {
          var nbId = btn.getAttribute("data-notebook-id");
          var action = btn.getAttribute("data-nb-action");
          if (!nbId) return;
          var suffix =
            action === "attach"
              ? "/chats/" + encodeURIComponent(convId) + "/attach"
              : "/sources/from-chat/" + encodeURIComponent(convId);
          btn.setAttribute(
            "hx-post",
            mountPath + "/partials/notebooks/" + encodeURIComponent(nbId) + suffix
          );
        });
        if (window.htmx) window.htmx.process(notebookMenu);
      }
      if (mdLink) {
        mdLink.href = mountPath + "/partials/chat/" + encodeURIComponent(convId) + "/export?fmt=md";
      }
      if (jsonLink) {
        jsonLink.href = mountPath + "/partials/chat/" + encodeURIComponent(convId) + "/export?fmt=json";
      }
    }

    function renderQueueTray() {
      if (!queueTray || !queueList) return;
      queueList.innerHTML = "";
      if (messageQueue.length === 0) {
        queueTray.hidden = true;
        if (queueCount) queueCount.textContent = "Queued (0)";
        if (queueSendNextBtn) queueSendNextBtn.hidden = true;
        return;
      }
      queueTray.hidden = false;
      if (queueCount) queueCount.textContent = "Queued (" + messageQueue.length + ")";
      if (queueSendNextBtn) queueSendNextBtn.hidden = isStreaming;

      messageQueue.forEach(function (item, idx) {
        var li = document.createElement("li");
        li.className = "chat-queue-item";
        li.dataset.queueId = String(item.id);

        var num = document.createElement("span");
        num.className = "chat-queue-index";
        num.textContent = String(idx + 1);

        var txt = document.createElement("span");
        txt.className = "chat-queue-text";
        txt.textContent = item.text;
        txt.title = item.text;

        var actions = document.createElement("div");
        actions.className = "chat-queue-item-actions";

        var editQBtn = document.createElement("button");
        editQBtn.type = "button";
        editQBtn.className = "chat-queue-action-btn chat-queue-edit-btn";
        editQBtn.setAttribute("data-queue-edit", String(item.id));
        editQBtn.setAttribute("aria-label", "Edit queued message " + (idx + 1));
        editQBtn.title = "Edit queued message";
        editQBtn.appendChild(
          UI.createSvgIcon(
            '<path d="M12 20h9"></path><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4Z"></path>'
          )
        );

        var remQBtn = document.createElement("button");
        remQBtn.type = "button";
        remQBtn.className = "chat-queue-action-btn chat-queue-remove-btn";
        remQBtn.setAttribute("data-queue-remove", String(item.id));
        remQBtn.setAttribute("aria-label", "Remove queued message " + (idx + 1));
        remQBtn.title = "Remove from queue";
        remQBtn.appendChild(
          UI.createSvgIcon('<line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line>')
        );

        actions.appendChild(editQBtn);
        actions.appendChild(remQBtn);
        li.appendChild(num);
        li.appendChild(txt);
        li.appendChild(actions);
        queueList.appendChild(li);
      });
    }

    function setStreamingUi(streaming) {
      isStreaming = Boolean(streaming);
      sendBtn.disabled = false;
      sendBtn.style.display = "inline-flex";
      sendBtn.classList.toggle("is-queuing", isStreaming);
      var label = isStreaming ? "Queue message" : "Send message";
      sendBtn.title = label;
      sendBtn.setAttribute("aria-label", label);
      stopBtn.style.display = isStreaming ? "inline-flex" : "none";
      renderQueueTray();
    }

    function sendChatMessage(text, attachments) {
      var fd = buildChatSettingsFormData();
      fd.append("conversation_id", convIdInput ? convIdInput.value : "");
      fd.append("message", text);
      var atts = Array.isArray(attachments) ? attachments : [];
      atts.forEach(function (att) {
        if (att && att.file) {
          fd.append("files", att.file, att.name || att.file.name || "attachment");
        }
      });

      var modelEl = document.getElementById("chat_model");
      appendUserTurn(text, atts);
      var assistantTurn = appendAssistantTurn(modelEl && modelEl.value);
      return runStreamingPost(mountPath + "/chat/send", fd, assistantTurn).finally(function () {
        revokePreviewUrls(atts);
      });
    }

    function maybeDrainQueue(shouldDrain) {
      if (
        !shouldDrain ||
        navigatedAway ||
        !document.body.contains(form) ||
        isStreaming ||
        messageQueue.length === 0
      ) {
        return;
      }
      var nextItem = messageQueue.shift();
      renderQueueTray();
      if (!nextItem) return;
      setTimeout(function () {
        if (!navigatedAway && document.body.contains(form) && !isStreaming) {
          sendChatMessage(nextItem.text, nextItem.attachments);
        }
      }, 0);
    }

    async function runStreamingPost(url, fd, assistantTurn) {
      errorEl.style.display = "none";
      errorEl.textContent = "";
      stopRequested = false;
      setStreamingUi(true);
      setStatus("Sending…", "badge-online");
      abortCtrl = new AbortController();
      var streamOutcome = { hadError: false, wasStopped: false };
      try {
        var resp = await fetch(url, {
          method: "POST",
          headers: { "X-Requested-With": "fetch" },
          body: fd,
          signal: abortCtrl.signal,
        });
        streamOutcome = await consumeSseStream(resp, assistantTurn);
      } catch (err) {
        if (err && err.name === "AbortError") {
          streamOutcome.wasStopped = true;
          if (!navigatedAway) setStatus("Stopped", "badge-sleeping");
        } else if (!navigatedAway) {
          streamOutcome.hadError = true;
          errorEl.textContent = (err && err.message) || "Streaming failed";
          errorEl.style.display = "block";
          setStatus("Error", "badge-sleeping");
        }
      } finally {
        abortCtrl = null;
        activeAssistantId = null;
        if (!navigatedAway && document.body.contains(form)) {
          setStreamingUi(false);
          maybeDrainQueue(
            !stopRequested && !streamOutcome.wasStopped && !streamOutcome.hadError
          );
        } else {
          isStreaming = false;
        }
      }
    }

    messagesEl.addEventListener("click", function (e) {
      var target = e.target;
      if (!(target instanceof Element)) return;
      var codeCopyBtn = target.closest("[data-copy-code]");
      if (codeCopyBtn) {
        var codeWrap = codeCopyBtn.closest(".chat-code-wrap");
        var codeEl = codeWrap ? codeWrap.querySelector("code") : null;
        UI.copyText(codeEl ? (codeEl.textContent || "") : "", codeCopyBtn);
        return;
      }
      var copyBtn = target.closest("[data-copy-text]");
      if (copyBtn) {
        var wrap = copyBtn.closest(".chat-assistant-wrap");
        var proseNodes = wrap ? wrap.querySelectorAll(".chat-prose") : [];
        var parts = [];
        proseNodes.forEach(function (node) {
          var t = node.dataset.rawText || node.textContent || "";
          if (t) parts.push(t);
        });
        UI.copyText(parts.join("\n\n"), copyBtn);
        return;
      }

      var regenBtn = target.closest("[data-regenerate-turn]");
      if (regenBtn && !isStreaming) {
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
      if (editBtn && !isStreaming) {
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

    function appendUserTurn(text, attachments) {
      var emptyHint = document.getElementById("chat-empty-hint");
      if (emptyHint) emptyHint.remove();
      var article = document.createElement("article");
      article.className = "chat-turn chat-turn-user";
      var userWrap = document.createElement("div");
      userWrap.className = "chat-user-wrap";
      var bubble = document.createElement("div");
      bubble.className = "chat-user-bubble";
      var atts = Array.isArray(attachments) ? attachments : [];
      if (atts.length > 0) {
        var attWrap = document.createElement("div");
        attWrap.className = "chat-user-attachments";
        atts.forEach(function (att) {
          if (att.isImage && att.previewUrl) {
            var img = document.createElement("img");
            img.className = "chat-user-image";
            img.src = att.previewUrl;
            img.alt = att.name || "Attached image";
            attWrap.appendChild(img);
          } else {
            var chip = document.createElement("span");
            chip.className = "chat-user-file-chip";
            chip.textContent = att.name || "file";
            attWrap.appendChild(chip);
          }
        });
        bubble.appendChild(attWrap);
      }
      if (text) {
        var textDiv = document.createElement("div");
        textDiv.textContent = text;
        bubble.appendChild(textDiv);
      }
      userWrap.appendChild(bubble);
      article.appendChild(userWrap);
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
      return {
        wrap: wrap,
        prose: prose,
        thinkingDetails: thinkingDetails,
        thinkingPre: thinkingPre,
        nodeBadge: nodeBadge,
        thinkingCount: 0,
        needNewThinking: false,
        needNewProse: false,
      };
    }

    var PROMPT_HISTORY_KEY = "llm_proxy_prompt_history";
    var promptHistory = (function () {
      var list = [];
      try {
        var raw = window.sessionStorage.getItem(PROMPT_HISTORY_KEY);
        if (raw) {
          var parsed = JSON.parse(raw);
          if (Array.isArray(parsed)) {
            list = parsed.filter(function (v) { return typeof v === "string" && v.trim(); });
          }
        }
      } catch (err) {}
      if (!list.length && messagesEl) {
        messagesEl.querySelectorAll(".chat-user-bubble").forEach(function (el) {
          var txt = (el.textContent || "").trim();
          if (txt && list[list.length - 1] !== txt) list.push(txt);
        });
      }
      return list.slice(-50);
    })();
    var historyIdx = promptHistory.length;
    var historyDraft = "";

    function recordPromptHistory(text) {
      var cleaned = String(text || "").trim();
      if (!cleaned) return;
      if (promptHistory[promptHistory.length - 1] !== cleaned) {
        promptHistory.push(cleaned);
        if (promptHistory.length > 50) promptHistory = promptHistory.slice(-50);
        try {
          window.sessionStorage.setItem(PROMPT_HISTORY_KEY, JSON.stringify(promptHistory));
        } catch (err) {}
      }
      historyIdx = promptHistory.length;
      historyDraft = "";
    }

    input.addEventListener("input", autoResize);
    input.addEventListener("keydown", function (e) {
      if (e.isComposing) return;
      if (e.key === "ArrowUp" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
        var selStart = typeof input.selectionStart === "number" ? input.selectionStart : 0;
        var selEnd = typeof input.selectionEnd === "number" ? input.selectionEnd : 0;
        var onFirstLine = input.value.slice(0, selStart).indexOf("\n") === -1;
        if (selStart === selEnd && onFirstLine && promptHistory.length > 0 && historyIdx > 0) {
          e.preventDefault();
          if (historyIdx === promptHistory.length) historyDraft = input.value;
          historyIdx -= 1;
          input.value = promptHistory[historyIdx];
          autoResize();
          input.setSelectionRange(input.value.length, input.value.length);
        }
        return;
      }
      if (e.key === "ArrowDown" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
        var dStart = typeof input.selectionStart === "number" ? input.selectionStart : 0;
        var dEnd = typeof input.selectionEnd === "number" ? input.selectionEnd : 0;
        var onLastLine = input.value.slice(dEnd).indexOf("\n") === -1;
        if (dStart === dEnd && onLastLine && historyIdx < promptHistory.length) {
          e.preventDefault();
          historyIdx += 1;
          input.value = historyIdx === promptHistory.length ? historyDraft : promptHistory[historyIdx];
          autoResize();
          input.setSelectionRange(input.value.length, input.value.length);
        }
        return;
      }
      if (e.key !== "Enter") return;
      var isCtrlOrMeta = Boolean(e.ctrlKey || e.metaKey);
      if (isCtrlOrMeta && UI.getCtrlEnterToSendEnabled()) {
        e.preventDefault();
        form.requestSubmit();
        return;
      }
      if (!isCtrlOrMeta && !e.shiftKey) {
        e.preventDefault();
        form.requestSubmit();
      }
    });

    stopBtn.addEventListener("click", function () {
      stopRequested = true;
      if (activeAssistantId) {
        fetch(mountPath + "/chat/stop/" + encodeURIComponent(activeAssistantId), {
          method: "POST",
          headers: { "X-Requested-With": "fetch" },
        });
      } else if (convIdInput && convIdInput.value) {
        fetch(mountPath + "/chat/conversations/" + encodeURIComponent(convIdInput.value) + "/stop", {
          method: "POST",
          headers: { "X-Requested-With": "fetch" },
        });
      }
      if (abortCtrl) abortCtrl.abort();
    });

    messagesEl.addEventListener("click", function (e) {
      var stopTurnBtn = e.target && e.target.closest ? e.target.closest("[data-stop-message]") : null;
      if (!stopTurnBtn) return;
      var targetMsgId = stopTurnBtn.getAttribute("data-stop-message");
      if (!targetMsgId) return;
      stopRequested = true;
      stopTurnBtn.disabled = true;
      fetch(mountPath + "/chat/stop/" + encodeURIComponent(targetMsgId), {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
      }).finally(function () {
        var art = stopTurnBtn.closest(".chat-turn");
        if (art) {
          art.removeAttribute("data-streaming-message-id");
          var badge = art.querySelector(".chat-node-badge");
          if (badge) {
            badge.textContent = "Stopped";
            badge.className = "badge badge-sleeping chat-node-badge";
          }
        }
        stopTurnBtn.remove();
        if (activeAssistantId && String(activeAssistantId) === String(targetMsgId)) {
          if (abortCtrl) abortCtrl.abort();
          setStreamingUi(false);
        }
      });
    });

    function setTurnNodeBadge(assistantTurn, text, cls) {
      if (!assistantTurn || !assistantTurn.nodeBadge) return;
      assistantTurn.nodeBadge.textContent = text;
      assistantTurn.nodeBadge.className = "badge " + cls + " chat-node-badge";
    }

    function setTurnToolBadge(assistantTurn, text, cls) {
      if (!assistantTurn) return;
      var badge = assistantTurn.toolBadge;
      if (!badge && assistantTurn.prose && assistantTurn.prose.parentElement) {
        var hdr = assistantTurn.prose.parentElement.querySelector(".chat-turn-header");
        if (hdr) {
          badge = hdr.querySelector(".chat-tool-badge");
          if (!badge) {
            badge = document.createElement("span");
            badge.setAttribute("role", "status");
            badge.setAttribute("aria-live", "polite");
            var actions = hdr.querySelector(".chat-turn-actions-inline");
            if (actions) hdr.insertBefore(badge, actions);
            else hdr.appendChild(badge);
          }
          assistantTurn.toolBadge = badge;
        }
      }
      if (!badge) return;
      badge.textContent = text;
      badge.className = "badge " + cls + " chat-node-badge chat-tool-badge";
    }

    async function consumeSseStream(resp, assistantTurn) {
      var hadError = false;
      var wasStopped = false;
      var lastConvId = convIdInput ? convIdInput.value : "";
      var lastConvTitle = "";

      await UI.readSseResponse(resp, {
        shouldStop: function () {
          return navigatedAway;
        },
        onEvent: function (evtName, payload) {
          if (evtName === "conversation") {
            if (payload.id) lastConvId = String(payload.id);
            if (typeof payload.title === "string") lastConvTitle = payload.title;
            if (convIdInput && payload.id) convIdInput.value = String(payload.id);
            if (payload.id) {
              updateExportLinks(payload.id);
              try {
                var nbHiddenConv = form.querySelector('input[name="notebook_id"]');
                var wsHiddenConv = form.querySelector('input[name="workspace_id"]');
                var curTabParam = new URLSearchParams(window.location.search).get("tab");
                var nextUrl;
                if (nbHiddenConv && nbHiddenConv.value) {
                  nextUrl =
                    mountPath +
                    "/?tab=notebooks&notebook_id=" +
                    encodeURIComponent(nbHiddenConv.value) +
                    "&view=chat&conversation_id=" +
                    encodeURIComponent(payload.id);
                } else if (wsHiddenConv && wsHiddenConv.value) {
                  nextUrl =
                    mountPath +
                    "/?tab=workspace&workspace_id=" +
                    encodeURIComponent(wsHiddenConv.value) +
                    "&conversation_id=" +
                    encodeURIComponent(payload.id);
                } else if (curTabParam === "workspace") {
                  nextUrl =
                    mountPath +
                    "/?tab=workspace&conversation_id=" +
                    encodeURIComponent(payload.id);
                } else {
                  nextUrl =
                    mountPath +
                    "/?tab=chat&conversation_id=" +
                    encodeURIComponent(payload.id);
                }
                if (window.history && window.history.replaceState) {
                  window.history.replaceState(null, "", nextUrl);
                }
              } catch (err) {
                // Ignore history errors.
              }
            }
            if (payload.assistant_id) activeAssistantId = payload.assistant_id;
          } else if (evtName === "sync") {
            if (payload.status_text) {
              var syncCls = payload.status_text === "Ready"
                ? "badge-healthy"
                : (payload.status_text.indexOf("Waking") === 0 ? "badge-waking" : "badge-online");
              setStatus(payload.status_text, syncCls);
              setTurnNodeBadge(assistantTurn, payload.status_text, syncCls);
            }
            if (Array.isArray(payload.segments) && payload.segments.length > 0) {
              var syncWrap = assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement);
              if (syncWrap) {
                syncWrap.querySelectorAll(".chat-thinking, .chat-prose").forEach(function (el) {
                  el.remove();
                });
                assistantTurn.thinkingDetails = null;
                assistantTurn.thinkingPre = null;
                assistantTurn.prose = null;
                assistantTurn.thinkingCount = 0;
                assistantTurn.needNewThinking = false;
                assistantTurn.needNewProse = false;
                payload.segments.forEach(function (seg) {
                  if (seg && seg.type === "thinking" && seg.text) {
                    UI.appendReasoning(assistantTurn, seg.text, cardCtx);
                  } else if (seg && seg.type === "content" && seg.text) {
                    UI.appendContent(assistantTurn, seg.text, cardCtx);
                  } else if (seg && seg.type === "approval") {
                    UI.renderApprovalCard(assistantTurn, seg, cardCtx);
                  } else if (seg && seg.type === "copilot_review" && typeof UI.renderCopilotReviewCard === "function") {
                    UI.renderCopilotReviewCard(assistantTurn, seg, cardCtx);
                  } else if (seg && seg.type === "checkpoint" && typeof UI.renderCheckpointCard === "function") {
                    UI.renderCheckpointCard(assistantTurn, seg, cardCtx);
                  } else if (seg && seg.type === "metrics" && seg.text) {
                    UI.appendMetrics(assistantTurn, seg.text);
                  }
                });
                if (!assistantTurn.prose) {
                  assistantTurn.prose = UI.createProseBlock();
                  syncWrap.appendChild(assistantTurn.prose);
                }
              }
            } else {
              if (payload.reasoning) {
                if (assistantTurn.thinkingDetails) assistantTurn.thinkingDetails.style.display = "block";
                if (assistantTurn.thinkingPre) assistantTurn.thinkingPre.textContent = payload.reasoning;
                assistantTurn.thinkingCount = Math.max(1, assistantTurn.thinkingCount || 0);
              }
              if (typeof payload.content === "string" && payload.content) {
                assistantTurn.prose.dataset.rawText = payload.content;
                assistantTurn.prose.innerHTML = UI.renderMarkdownLite(payload.content);
                assistantTurn.needNewThinking = true;
              }
            }
            scrollBottom(false);
          } else if (evtName === "status") {
            var stState = payload.state || "";
            var stCls = stState === "waking" || stState === "tool"
              ? "badge-waking"
              : (stState === "online" || stState === "ready" || payload.text === "Ready"
                ? "badge-healthy"
                : "badge-online");
            setStatus(payload.text || "Working…", stCls);
            if (stState === "tool") {
              setTurnToolBadge(assistantTurn, payload.text || "Running tool…", "badge-waking");
            } else if (stState === "waking") {
              setTurnNodeBadge(assistantTurn, payload.text || "Waking…", "badge-waking");
            } else if (stState === "online" || stState === "streaming" || stState === "ready") {
              var badgeTxt = payload.node_name ? (payload.node_name + " \u00b7 Online") : (payload.text || "Online");
              setTurnNodeBadge(assistantTurn, badgeTxt, "badge-healthy");
            } else if (payload.text) {
              setTurnNodeBadge(assistantTurn, payload.text, stCls);
            }
          } else if (evtName === "tool_call") {
            var tcList = Array.isArray(payload.calls) ? payload.calls : [];
            if (tcList.length > 0 && assistantTurn && assistantTurn.prose && assistantTurn.prose.parentElement) {
              UI.markSegmentBreak(assistantTurn);
              var tcNames = tcList.map(function (c) { return c.name || "tool"; });
              var tcBadgeTxt = tcNames.length === 1
                ? ("Running tool: " + tcNames[0] + "…")
                : ("Running tools (" + tcNames.length + ")…");
              setTurnToolBadge(assistantTurn, tcBadgeTxt, "badge-waking");
              var toolPill = assistantTurn.prose.parentElement.querySelector(".chat-tool-pill");
              if (!toolPill) {
                toolPill = document.createElement("details");
                toolPill.className = "chat-tool-pill chat-summary-pill";
                var toolSummary = document.createElement("summary");
                var toolUl = document.createElement("ul");
                toolPill.appendChild(toolSummary);
                toolPill.appendChild(toolUl);
                assistantTurn.prose.parentElement.appendChild(toolPill);
              }
              toolPill.querySelector("summary").textContent =
                tcNames.length === 1
                  ? ("Running tool: " + tcNames[0] + "…")
                  : ("Running tools (" + tcNames.length + "): " + tcNames.join(", ") + "…");
              var tcUl = toolPill.querySelector("ul");
              tcList.forEach(function (c) {
                var li = document.createElement("li");
                li.dataset.toolCallId = String(c.id || "");
                li.textContent = (c.name || "tool") + " — running…";
                tcUl.appendChild(li);
              });
              scrollBottom(false);
            }
          } else if (evtName === "tool_result") {
            activePendingApprovalId = null;
            activePendingApprovalHandler = null;
            var resList = Array.isArray(payload.results) ? payload.results : [];
            if (resList.length > 0 && assistantTurn && assistantTurn.prose && assistantTurn.prose.parentElement) {
              UI.markSegmentBreak(assistantTurn);
              var resPill = assistantTurn.prose.parentElement.querySelector(".chat-tool-pill");
              var hasIssue = resList.some(function (tr) {
                return tr.status === "error" || tr.status === "denied";
              });
              if (resPill) {
                var resUl = resPill.querySelector("ul");
                resList.forEach(function (tr) {
                  var matched = resUl.querySelector('[data-tool-call-id="' + String(tr.id || "").replace(/"/g, "") + '"]');
                  var label = (tr.name || "tool") + " (" + (tr.status || "ok") + ")";
                  if ((tr.status === "error" || tr.status === "denied") && tr.output) {
                    var errSnippet = String(tr.output).replace(/\s+/g, " ").trim().slice(0, 200);
                    if (errSnippet) label += ": " + errSnippet;
                  }
                  if (matched) {
                    matched.textContent = label;
                  } else {
                    var li = document.createElement("li");
                    li.textContent = label;
                    resUl.appendChild(li);
                  }
                });
                var totalTools = resUl.querySelectorAll("li").length;
                resPill.querySelector("summary").textContent = "Tools used (" + totalTools + ")";
                setTurnToolBadge(
                  assistantTurn,
                  "Tools (" + totalTools + ")",
                  hasIssue ? "badge-sleeping" : "badge-healthy"
                );
              } else {
                setTurnToolBadge(
                  assistantTurn,
                  "Tools (" + resList.length + ")",
                  hasIssue ? "badge-sleeping" : "badge-healthy"
                );
              }
              scrollBottom(false);
            }
            var mutatedWorkspace = resList.some(function (tr) {
              return (
                tr &&
                tr.status === "ok" &&
                (tr.name === "write_file" ||
                  tr.name === "patch_file" ||
                  tr.name === "delete_file" ||
                  tr.name === "move_file" ||
                  tr.name === "run_command")
              );
            });
            if (mutatedWorkspace) {
              window.dispatchEvent(new CustomEvent("llm-proxy:workspace-files-changed"));
            }
          } else if (evtName === "notebook_source_updated") {
            if (UI.handleExternalSourceUpdates) {
              UI.handleExternalSourceUpdates(payload.notebook_id, payload.source_ids || []);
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
          } else if (evtName === "tool_approval") {
            if (assistantTurn && assistantTurn.prose && assistantTurn.prose.parentElement) {
              UI.markSegmentBreak(assistantTurn);
              UI.renderApprovalCard(assistantTurn, payload, cardCtx);
              scrollBottom(false);
            }
          } else if (evtName === "copilot_review") {
            if (assistantTurn && assistantTurn.prose && assistantTurn.prose.parentElement && typeof UI.renderCopilotReviewCard === "function") {
              UI.markSegmentBreak(assistantTurn);
              UI.renderCopilotReviewCard(assistantTurn, payload, cardCtx);
              scrollBottom(false);
            }
          } else if (evtName === "checkpoint") {
            if (assistantTurn && assistantTurn.prose && assistantTurn.prose.parentElement && typeof UI.renderCheckpointCard === "function") {
              UI.markSegmentBreak(assistantTurn);
              UI.renderCheckpointCard(assistantTurn, payload, cardCtx);
              scrollBottom(false);
            }
          } else if (evtName === "delta") {
            if (payload.reasoning) {
              UI.appendReasoning(assistantTurn, payload.reasoning, cardCtx);
            }
            if (payload.content) {
              UI.appendContent(assistantTurn, payload.content, cardCtx);
            }
            scrollBottom(false);
          } else if (evtName === "error") {
            hadError = true;
            errorEl.textContent = payload.message || "Chat request failed";
            errorEl.style.display = "block";
            setStatus("Error", "badge-sleeping");
            setTurnNodeBadge(assistantTurn, "Error", "badge-sleeping");
          } else if (evtName === "done") {
            activePendingApprovalId = null;
            activePendingApprovalHandler = null;
            wasStopped = Boolean(payload.stopped);
            setStatus(
              payload.stopped ? "Stopped" : "Ready",
              payload.stopped ? "badge-sleeping" : "badge-healthy"
            );
            if (payload.stopped) {
              setTurnNodeBadge(assistantTurn, "Stopped", "badge-sleeping");
            } else if (payload.node_name) {
              setTurnNodeBadge(assistantTurn, payload.node_name + " \u00b7 Online", "badge-healthy");
            }
            if (payload.metrics_text) {
              UI.appendMetrics(assistantTurn, payload.metrics_text);
            }
            if (assistantTurn && assistantTurn.wrap) {
              var inlineStop = assistantTurn.wrap.querySelector("[data-stop-message]");
              if (inlineStop) inlineStop.remove();
            }
            if (window.htmx && convIdInput && convIdInput.value) {
              var nbHidden = form.querySelector('input[name="notebook_id"]');
              var wsHidden = form.querySelector('input[name="workspace_id"]');
              var curConvId = String(lastConvId || convIdInput.value);
              var listSel = nbHidden && nbHidden.value
                ? ".sidebar-notebook-chat-list .sidebar-chat-rename"
                : (wsHidden && wsHidden.value
                  ? ".sidebar-project-chat-sublist .sidebar-chat-rename"
                  : ".sidebar-chat-list .sidebar-chat-rename");
              var firstRenameBtn = document.querySelector("#sidebar-chats " + listSel);
              var sidebarMatches = Boolean(
                firstRenameBtn &&
                firstRenameBtn.getAttribute("data-conv-id") === curConvId &&
                (!lastConvTitle || firstRenameBtn.getAttribute("data-conv-title") === lastConvTitle)
              );
              if (!sidebarMatches) {
                var sbUrl = mountPath + "/partials/chat/sidebar?active_id=" + encodeURIComponent(convIdInput.value);
                if (nbHidden && nbHidden.value) {
                  sbUrl += "&active_notebook_id=" + encodeURIComponent(nbHidden.value);
                } else if (wsHidden && wsHidden.value) {
                  sbUrl += "&active_workspace_id=" + encodeURIComponent(wsHidden.value);
                }
                window.htmx.ajax(
                  "GET",
                  sbUrl,
                  { target: "#sidebar-chats", swap: "outerHTML" }
                );
              }
            }
          }
        },
      });
      return { hadError: hadError, wasStopped: wasStopped };
    }

    if (queueClearBtn) {
      queueClearBtn.addEventListener("click", function () {
        messageQueue = [];
        renderQueueTray();
        input.focus();
      });
    }

    if (queueSendNextBtn) {
      queueSendNextBtn.addEventListener("click", function () {
        if (!isStreaming && messageQueue.length > 0) {
          maybeDrainQueue(true);
        }
      });
    }

    if (queueList) {
      queueList.addEventListener("click", function (e) {
        var target = e.target;
        if (!(target instanceof Element)) return;
        var remBtn = target.closest("[data-queue-remove]");
        if (remBtn) {
          var remId = remBtn.getAttribute("data-queue-remove");
          messageQueue = messageQueue.filter(function (item) {
            return String(item.id) !== remId;
          });
          renderQueueTray();
          input.focus();
          return;
        }
        var editQBtn = target.closest("[data-queue-edit]");
        if (editQBtn) {
          var editId = editQBtn.getAttribute("data-queue-edit");
          var picked = null;
          messageQueue = messageQueue.filter(function (item) {
            if (String(item.id) === editId) {
              picked = item;
              return false;
            }
            return true;
          });
          if (picked) {
            input.value = picked.text;
            autoResize();
            renderQueueTray();
            input.focus();
          }
        }
      });
    }

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      var text = input.value.trim();
      var atts = pendingAttachments.slice();
      if (!text && atts.length === 0) return;
      if (text) recordPromptHistory(text);

      if (isStreaming) {
        if (activePendingApprovalId && activePendingApprovalHandler) {
          errorEl.style.display = "none";
          errorEl.textContent = "";
          activePendingApprovalHandler(text);
          input.value = "";
          autoResize();
          input.focus();
          return;
        }
        if (messageQueue.length >= MAX_QUEUED_MESSAGES) {
          errorEl.textContent =
            "Message queue limit (" + MAX_QUEUED_MESSAGES + ") reached. Wait for a turn to finish or clear queued items.";
          errorEl.style.display = "block";
          return;
        }
        errorEl.style.display = "none";
        errorEl.textContent = "";
        messageQueue.push({ id: ++queueSeq, text: text, attachments: atts });
        pendingAttachments = [];
        renderAttachmentsPreview();
        input.value = "";
        autoResize();
        renderQueueTray();
        input.focus();
        return;
      }

      pendingAttachments = [];
      renderAttachmentsPreview();
      input.value = "";
      autoResize();
      await sendChatMessage(text, atts);
    });

    var pendingArticle = messagesEl.querySelector("[data-streaming-message-id]");
    if (pendingArticle) {
      var resumeId = pendingArticle.getAttribute("data-streaming-message-id");
      var resumeWrap = pendingArticle.querySelector(".chat-assistant-wrap");
      var resumeProseNodes = pendingArticle.querySelectorAll(".chat-prose");
      var resumeProse = resumeProseNodes.length ? resumeProseNodes[resumeProseNodes.length - 1] : null;
      var resumeThinkNodes = pendingArticle.querySelectorAll(".chat-thinking");
      var resumeThinkDetails = resumeThinkNodes.length ? resumeThinkNodes[resumeThinkNodes.length - 1] : null;
      var resumeThinkPre = resumeThinkDetails ? resumeThinkDetails.querySelector(".chat-thinking-body") : null;
      var resumeVisibleThinks = 0;
      resumeThinkNodes.forEach(function (el) {
        if (el.style.display !== "none") resumeVisibleThinks += 1;
      });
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
      if (resumeId) {
        if (!resumeProse && resumeWrap) {
          resumeProse = UI.createProseBlock();
          resumeWrap.appendChild(resumeProse);
        }
        activeAssistantId = resumeId;
        stopRequested = false;
        setStreamingUi(true);
        setStatus("Resuming…", "badge-online");
        abortCtrl = new AbortController();
        var resumeOutcome = { hadError: false, wasStopped: false };
        fetch(mountPath + "/chat/stream/" + encodeURIComponent(resumeId), {
          signal: abortCtrl.signal,
        })
          .then(function (r) {
            return consumeSseStream(r, {
              wrap: resumeWrap,
              prose: resumeProse,
              thinkingDetails: resumeThinkDetails,
              thinkingPre: resumeThinkPre,
              nodeBadge: resumeNodeBadge,
              thinkingCount: resumeVisibleThinks,
              needNewThinking: Boolean(resumeProse && (resumeProse.dataset.rawText || "").length > 0),
              needNewProse: false,
            });
          })
          .then(function (outcome) {
            if (outcome) resumeOutcome = outcome;
          })
          .catch(function (err) {
            if (err && err.name === "AbortError") {
              resumeOutcome.wasStopped = true;
            } else if (!navigatedAway) {
              resumeOutcome.hadError = true;
              setStatus("Error", "badge-sleeping");
            }
          })
          .finally(function () {
            abortCtrl = null;
            activeAssistantId = null;
            if (!navigatedAway && document.body.contains(form)) {
              setStreamingUi(false);
              maybeDrainQueue(
                !stopRequested && !resumeOutcome.wasStopped && !resumeOutcome.hadError
              );
            } else {
              isStreaming = false;
            }
          });
      }
    }
  }

  function initSettingsWhitelistPanel() {
    var panel = document.getElementById("settings-whitelist-panel");
    if (!panel || panel.dataset.whitelistBound === "1") return;
    panel.dataset.whitelistBound = "1";

    var wsSelect = document.getElementById("settings-whitelist-workspace");
    var form = document.getElementById("settings-whitelist-form");
    var input = document.getElementById("settings-whitelist-input");
    var errorEl = document.getElementById("settings-whitelist-error");
    var listEl = document.getElementById("settings-whitelist-list");
    if (!wsSelect || !listEl) return;

    var baseMount = mountPath.replace(/\/$/, "");
    var csrfHeaders = { "Content-Type": "application/json", "X-Requested-With": "fetch" };

    function setError(msg) {
      if (!errorEl) return;
      errorEl.textContent = msg || "";
      errorEl.hidden = !msg;
    }

    function currentWsId() {
      return wsSelect.value || "";
    }

    function renderWhitelist(items) {
      listEl.textContent = "";
      if (!items || !items.length) {
        var empty = document.createElement("li");
        empty.className = "vscode-empty-hint";
        empty.textContent =
          "No whitelisted commands yet. Add one above or click Always Allow on a command card.";
        listEl.appendChild(empty);
        return;
      }
      items.forEach(function (pat) {
        var li = document.createElement("li");
        li.className = "workspace-whitelist-chip";

        function renderReadMode() {
          li.className = "workspace-whitelist-chip";
          li.textContent = "";
          var code = document.createElement("code");
          code.textContent = pat;
          var editBtn = document.createElement("button");
          editBtn.type = "button";
          editBtn.className = "workspace-whitelist-edit";
          editBtn.setAttribute("aria-label", "Edit whitelisted command " + pat);
          editBtn.title = "Edit";
          editBtn.textContent = "Edit";
          editBtn.addEventListener("click", renderEditMode);

          var rmBtn = document.createElement("button");
          rmBtn.type = "button";
          rmBtn.className = "workspace-whitelist-remove";
          rmBtn.setAttribute("aria-label", "Remove whitelisted command " + pat);
          rmBtn.title = "Remove";
          rmBtn.textContent = "×";
          rmBtn.addEventListener("click", async function () {
            var wid = currentWsId();
            if (!wid) return;
            setError("");
            var resp = await fetch(
              baseMount + "/api/workspaces/" + encodeURIComponent(wid) + "/whitelist",
              {
                method: "DELETE",
                headers: csrfHeaders,
                body: JSON.stringify({ pattern: pat }),
              }
            );
            if (!resp.ok) {
              var errMsg = "Failed to remove whitelist entry.";
              try {
                var errBody = await resp.json();
                if (errBody && errBody.detail) errMsg = String(errBody.detail);
              } catch (_ignore) {}
              setError(errMsg);
              return;
            }
            var data = await resp.json();
            renderWhitelist(data.command_whitelist || []);
          });
          li.appendChild(code);
          li.appendChild(editBtn);
          li.appendChild(rmBtn);
        }

        function renderEditMode() {
          li.className = "workspace-whitelist-chip workspace-whitelist-chip-editing";
          li.textContent = "";
          var editInput = document.createElement("input");
          editInput.type = "text";
          editInput.maxLength = 200;
          editInput.className = "workspace-whitelist-edit-input";
          editInput.value = pat;
          editInput.setAttribute("aria-label", "Modify whitelisted command " + pat);

          var saveBtn = document.createElement("button");
          saveBtn.type = "button";
          saveBtn.className = "btn btn-primary btn-sm";
          saveBtn.textContent = "Save";

          var cancelBtn = document.createElement("button");
          cancelBtn.type = "button";
          cancelBtn.className = "btn btn-secondary btn-sm";
          cancelBtn.textContent = "Cancel";
          cancelBtn.addEventListener("click", renderReadMode);

          async function commitEdit() {
            var wid = currentWsId();
            if (!wid) return;
            var nextPat = editInput.value.trim();
            if (!nextPat) return;
            if (nextPat === pat) {
              renderReadMode();
              return;
            }
            setError("");
            var resp = await fetch(
              baseMount + "/api/workspaces/" + encodeURIComponent(wid) + "/whitelist",
              {
                method: "PATCH",
                headers: csrfHeaders,
                body: JSON.stringify({ old_pattern: pat, new_pattern: nextPat }),
              }
            );
            if (!resp.ok) {
              var errMsg = "Failed to update whitelist entry.";
              try {
                var errBody = await resp.json();
                if (errBody && errBody.detail) errMsg = String(errBody.detail);
              } catch (_ignore) {}
              setError(errMsg);
              return;
            }
            var data = await resp.json();
            renderWhitelist(data.command_whitelist || []);
          }

          saveBtn.addEventListener("click", commitEdit);
          editInput.addEventListener("keydown", function (evt) {
            if (evt.key === "Enter") {
              evt.preventDefault();
              commitEdit();
            } else if (evt.key === "Escape") {
              evt.preventDefault();
              renderReadMode();
            }
          });

          li.appendChild(editInput);
          li.appendChild(saveBtn);
          li.appendChild(cancelBtn);
          editInput.focus();
        }

        renderReadMode();
        listEl.appendChild(li);
      });
    }

    async function loadWhitelist() {
      var wid = currentWsId();
      if (!wid) {
        renderWhitelist([]);
        return;
      }
      setError("");
      var resp = await fetch(
        baseMount + "/api/workspaces/" + encodeURIComponent(wid) + "/whitelist"
      );
      if (!resp.ok) {
        setError("Failed to load command whitelist.");
        return;
      }
      var data = await resp.json();
      renderWhitelist(data.command_whitelist || []);
    }

    wsSelect.addEventListener("change", loadWhitelist);

    if (form && input) {
      form.addEventListener("submit", async function (evt) {
        evt.preventDefault();
        var wid = currentWsId();
        if (!wid) return;
        var pattern = input.value.trim();
        if (!pattern) return;
        setError("");
        var resp = await fetch(
          baseMount + "/api/workspaces/" + encodeURIComponent(wid) + "/whitelist",
          {
            method: "POST",
            headers: csrfHeaders,
            body: JSON.stringify({ pattern: pattern }),
          }
        );
        if (!resp.ok) {
          var errMsg = "Failed to add whitelist entry.";
          try {
            var errBody = await resp.json();
            if (errBody && errBody.detail) errMsg = String(errBody.detail);
          } catch (_ignore) {}
          setError(errMsg);
          return;
        }
        var data = await resp.json();
        input.value = "";
        renderWhitelist(data.command_whitelist || []);
      });
    }

    loadWhitelist();
  }

  function initDynamicPanels() {
    if (UI.initNodesPanel) UI.initNodesPanel();
    initChatPanel();
    initSettingsWhitelistPanel();
    if (UI.initCodeEditors) UI.initCodeEditors();
    if (UI.syncNotebookRightSidebar) UI.syncNotebookRightSidebar();
    if (UI.initNotebookSplitters) UI.initNotebookSplitters();
    if (UI.initNotebookMonacoWorkbench) UI.initNotebookMonacoWorkbench();
    if (UI.syncGeneralSettingsUI) UI.syncGeneralSettingsUI();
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
