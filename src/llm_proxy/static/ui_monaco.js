/* Self-hosted Monaco Editor multi-tab workbench, diff, preview, and tool sync (0.58.0). */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});
  var MONACO_VERSION = "0.58.0";
  var loadPromise = null;
  var themeDefined = false;

  var state = {
    notebookId: null,
    tabs: new Map(),
    tabOrder: [],
    activeId: null,
    editor: null,
    diffEditor: null,
    diffOriginalModel: null,
    resizeObserver: null,
    mode: "edit", // "edit" | "diff" | "preview"
    chunksOpen: false,
    autosaveTimer: null,
    pendingApproval: null,
    pendingProposedModel: null,
    pendingHunkIdx: 0,
  };

  function clearAutosaveTimer() {
    if (state.autosaveTimer) {
      window.clearTimeout(state.autosaveTimer);
      state.autosaveTimer = null;
    }
  }

  function syncStatusBar() {
    var el = document.getElementById("statusbar-editor");
    if (!el) return;
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!tab) {
      el.textContent = "";
      return;
    }
    var pos = state.editor ? state.editor.getPosition() : null;
    var loc = pos ? "Ln " + pos.lineNumber + ", Col " + pos.column : "";
    var saveLabel = tab.dirty ? "Unsaved" : "Saved";
    var parts = [tab.language || "plaintext"];
    if (loc) parts.push(loc);
    if (!tab.isNote) parts.push(tab.chunks.length + " chunks");
    parts.push(saveLabel);
    el.textContent = parts.join(" \u00b7 ");
  }

  function scheduleAutoSave(tab) {
    clearAutosaveTimer();
    if (!tab || !tab.dirty) return;
    if (UI.getEditorAutosaveEnabled && !UI.getEditorAutosaveEnabled()) return;
    if (state.mode === "diff") return;
    if (tab.conflictContent !== null && tab.conflictContent !== undefined) return;
    state.autosaveTimer = window.setTimeout(function () {
      state.autosaveTimer = null;
      if (state.activeId === tab.id && tab.dirty && state.mode !== "diff") {
        saveActiveSourceTab();
      }
    }, 1500);
  }

  function getMountPath() {
    if (document.body && document.body.dataset && document.body.dataset.mountPath) {
      return document.body.dataset.mountPath;
    }
    return "/ui";
  }

  function storageKey(nbId) {
    return "llm_proxy_nb_tabs_" + String(nbId);
  }

  function saveTabLayout() {
    if (!state.notebookId) return;
    try {
      window.localStorage.setItem(
        storageKey(state.notebookId),
        JSON.stringify({ order: state.tabOrder, activeId: state.activeId })
      );
    } catch (err) {}
  }

  function loadTabLayout(nbId) {
    try {
      var raw = window.localStorage.getItem(storageKey(nbId));
      if (!raw) return null;
      var parsed = JSON.parse(raw);
      if (parsed && Array.isArray(parsed.order)) return parsed;
    } catch (err) {}
    return null;
  }

  function ensureMonacoLoaded() {
    if (window.monaco && window.monaco.editor) {
      return Promise.resolve(window.monaco);
    }
    if (loadPromise) {
      return loadPromise;
    }
    var vsBase = getMountPath() + "/static/vendor/monaco/" + MONACO_VERSION + "/vs";
    loadPromise = new Promise(function (resolve, reject) {
      function bootEditor() {
        var req = window.require;
        if (!req || typeof req.config !== "function") {
          loadPromise = null;
          reject(new Error("Monaco AMD loader unavailable"));
          return;
        }
        req.config({ paths: { vs: vsBase } });
        req(
          ["vs/editor/editor.main"],
          function (monacoMod) {
            var monaco = window.monaco || monacoMod;
            if (monaco && monaco.editor && !themeDefined) {
              themeDefined = true;
              monaco.editor.defineTheme("llm-proxy-vs-dark", {
                base: "vs-dark",
                inherit: true,
                rules: [],
                colors: {
                  "editor.background": "#1f1f1f",
                  "editorGutter.background": "#1f1f1f",
                  "editorLineNumber.foreground": "#6e7681",
                  "editor.lineHighlightBackground": "#282828",
                },
              });
            }
            resolve(monaco);
          },
          function (err) {
            loadPromise = null;
            reject(err || new Error("Failed to load Monaco editor"));
          }
        );
      }

      if (window.require && typeof window.require.config === "function") {
        bootEditor();
        return;
      }

      var script = document.createElement("script");
      script.src = vsBase + "/loader.js";
      script.async = true;
      script.onload = bootEditor;
      script.onerror = function () {
        loadPromise = null;
        reject(new Error("Failed to load Monaco loader script"));
      };
      document.head.appendChild(script);
    });
    return loadPromise;
  }

  function layoutMonaco() {
    if (state.editor && state.mode === "edit") {
      state.editor.layout();
    }
    if (state.diffEditor && state.mode === "diff") {
      state.diffEditor.layout();
    }
  }

  function syncActiveInputs() {
    var activeInput = document.getElementById("chat_active_source_id");
    var activeTab = state.activeId ? state.tabs.get(state.activeId) : null;
    var isSource = Boolean(activeTab && !activeTab.isNote);
    var excluded = Boolean(isSource && state.excludedActiveFileId === String(state.activeId));
    if (activeInput) {
      activeInput.value = isSource && !excluded ? String(state.activeId) : "";
    }
    var chip = document.getElementById("composer-active-file-chip");
    var chipName = document.getElementById("composer-active-file-name");
    if (chip && chipName) {
      if (isSource && !excluded) {
        chipName.textContent = activeTab.title || "Source";
        chip.hidden = false;
      } else {
        chip.hidden = true;
      }
    }
    document.querySelectorAll(".notebook-explorer-row").forEach(function (row) {
      var sid = row.getAttribute("data-source-row-id");
      row.classList.toggle("active", Boolean(state.activeId && sid === String(state.activeId)));
    });
  }

  function syncPaneVisibility() {
    var pane = document.getElementById("notebook-editor-pane");
    if (!pane) return;
    var hasTabs = state.tabOrder.length > 0;
    pane.hidden = !hasTabs;
    if (UI.syncNotebookSplitters) UI.syncNotebookSplitters();
    syncActiveInputs();
  }

  function renderTabs() {
    var strip = document.getElementById("notebook-editor-tabs");
    if (!strip) return;
    strip.textContent = "";
    state.tabOrder.forEach(function (sid) {
      var tab = state.tabs.get(sid);
      if (!tab) return;
      var btn = document.createElement("div");
      btn.className = "notebook-editor-tab";
      if (sid === state.activeId) btn.classList.add("active");
      if (tab.dirty) btn.classList.add("dirty");
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", sid === state.activeId ? "true" : "false");
      btn.setAttribute("data-tab-source-id", sid);
      btn.setAttribute("tabindex", "0");

      var titleSpan = document.createElement("span");
      titleSpan.className = "notebook-editor-tab-title";
      titleSpan.textContent = tab.title;
      btn.appendChild(titleSpan);

      var dot = document.createElement("span");
      dot.className = "notebook-editor-tab-dirty";
      dot.setAttribute("aria-label", "Unsaved changes");
      btn.appendChild(dot);

      var closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "notebook-editor-tab-close";
      closeBtn.setAttribute("aria-label", "Close " + tab.title);
      closeBtn.textContent = "\u00d7";
      closeBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeSourceTab(sid);
      });
      btn.appendChild(closeBtn);

      btn.addEventListener("click", function () {
        activateSourceTab(sid);
      });
      btn.addEventListener("auxclick", function (ev) {
        if (ev.button === 1) {
          ev.preventDefault();
          closeSourceTab(sid);
        }
      });
      btn.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          activateSourceTab(sid);
        }
      });

      strip.appendChild(btn);
    });
    syncPaneVisibility();
  }

  function renderToolbar() {
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    var titleInput = document.getElementById("notebook-editor-title-input");
    var langBadge = document.getElementById("notebook-editor-lang-badge");
    var statusText = document.getElementById("notebook-editor-status-text");
    var diffBtn = document.getElementById("notebook-editor-diff-btn");
    var prevBtn = document.getElementById("notebook-editor-preview-btn");
    var chunksBtn = document.getElementById("notebook-editor-chunks-btn");
    var conflictBanner = document.getElementById("notebook-editor-conflict-banner");
    var conflictMsg = document.getElementById("notebook-editor-conflict-msg");

    if (!tab) return;
    if (titleInput && titleInput.value !== tab.title) titleInput.value = tab.title;
    if (langBadge) langBadge.textContent = tab.language || "plaintext";
    if (statusText) {
      statusText.textContent = tab.dirty
        ? "Unsaved"
        : tab.isNote
          ? "Saved"
          : "Saved (" + tab.chunks.length + " chunks)";
    }
    syncStatusBar();
    if (diffBtn) diffBtn.setAttribute("aria-pressed", state.mode === "diff" ? "true" : "false");
    if (prevBtn) prevBtn.setAttribute("aria-pressed", state.mode === "preview" ? "true" : "false");
    if (chunksBtn) chunksBtn.setAttribute("aria-pressed", state.chunksOpen ? "true" : "false");
    if (conflictBanner) {
      var hasConflict = Boolean(tab.conflictContent !== null && tab.conflictContent !== undefined);
      conflictBanner.hidden = !hasConflict;
      if (hasConflict && conflictMsg) {
        conflictMsg.textContent =
          "'" + tab.title + "' was updated externally. Compare Diff or Reload.";
      }
    }
  }

  function renderChunksDrawer() {
    var drawer = document.getElementById("notebook-chunks-drawer");
    if (!drawer) return;
    drawer.hidden = !state.chunksOpen;
    if (!state.chunksOpen) return;
    drawer.textContent = "";
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!tab) return;

    var heading = document.createElement("strong");
    heading.textContent = "Indexed Chunks (" + tab.chunks.length + ")";
    drawer.appendChild(heading);

    if (!tab.chunks.length) {
      var empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "No chunks indexed yet.";
      drawer.appendChild(empty);
      return;
    }

    tab.chunks.forEach(function (ch) {
      var card = document.createElement("article");
      card.className = "card stack";
      var title = document.createElement("strong");
      title.textContent = "#" + (Number(ch.chunk_index) + 1) + " " + (ch.title || "");
      card.appendChild(title);
      if (ch.heading_path) {
        var pathEl = document.createElement("div");
        pathEl.className = "muted";
        pathEl.textContent = ch.heading_path;
        card.appendChild(pathEl);
      }
      var metaEl = document.createElement("div");
      metaEl.className = "muted";
      metaEl.textContent =
        "~" + (ch.token_count || 0) + " tok · chars " + (ch.start_char || 0) + "–" + (ch.end_char || 0);
      card.appendChild(metaEl);
      drawer.appendChild(card);
    });
  }

  function applyLineChangeToBase(baseText, modifiedText, change) {
    var origLines = String(baseText || "").split("\n");
    var modLines = String(modifiedText || "").split("\n");
    var oStart = change.originalEndLineNumber === 0
      ? change.originalStartLineNumber
      : change.originalStartLineNumber - 1;
    var oCount = change.originalEndLineNumber === 0
      ? 0
      : change.originalEndLineNumber - change.originalStartLineNumber + 1;
    var replacement = change.modifiedEndLineNumber === 0
      ? []
      : modLines.slice(change.modifiedStartLineNumber - 1, change.modifiedEndLineNumber);
    var out = origLines.slice();
    out.splice(oStart, oCount, ...replacement);
    return out.join("\n");
  }

  function revertLineChangeInModified(baseText, modifiedText, change) {
    var origLines = String(baseText || "").split("\n");
    var modLines = String(modifiedText || "").split("\n");
    var mStart = change.modifiedEndLineNumber === 0
      ? change.modifiedStartLineNumber
      : change.modifiedStartLineNumber - 1;
    var mCount = change.modifiedEndLineNumber === 0
      ? 0
      : change.modifiedEndLineNumber - change.modifiedStartLineNumber + 1;
    var origSlice = change.originalEndLineNumber === 0
      ? []
      : origLines.slice(change.originalStartLineNumber - 1, change.originalEndLineNumber);
    var out = modLines.slice();
    out.splice(mStart, mCount, ...origSlice);
    return out.join("\n");
  }

  function renderHunksBar() {
    var bar = document.getElementById("notebook-editor-hunks-bar");
    if (!bar) return;
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!tab || tab.isNote || state.mode !== "diff" || !state.diffEditor) {
      bar.hidden = true;
      bar.textContent = "";
      return;
    }
    var changes = state.diffEditor.getLineChanges() || [];
    bar.textContent = "";
    if (!changes.length) {
      bar.hidden = false;
      var cleanMsg = document.createElement("span");
      cleanMsg.className = "muted";
      cleanMsg.textContent = "No uncommitted inline diff hunks.";
      bar.appendChild(cleanMsg);
      return;
    }
    bar.hidden = false;
    var label = document.createElement("span");
    label.className = "muted";
    label.textContent = "Piecemeal (" + changes.length + " hunks):";
    bar.appendChild(label);

    changes.forEach(function (ch, idx) {
      var pill = document.createElement("span");
      pill.className = "notebook-hunk-pill";
      var startL = ch.modifiedStartLineNumber || ch.originalStartLineNumber || 1;
      var endL = ch.modifiedEndLineNumber || ch.originalEndLineNumber || startL;
      var txt = document.createElement("span");
      txt.textContent = "Hunk " + (idx + 1) + " (L" + startL + (endL > startL ? "-" + endL : "") + ")";
      pill.appendChild(txt);

      var commitBtn = document.createElement("button");
      commitBtn.type = "button";
      commitBtn.className = "btn btn-primary btn-sm";
      commitBtn.setAttribute("data-commit-hunk", String(idx));
      commitBtn.textContent = "Commit";
      commitBtn.addEventListener("click", function () {
        commitSingleHunk(idx);
      });
      pill.appendChild(commitBtn);

      var revertBtn = document.createElement("button");
      revertBtn.type = "button";
      revertBtn.className = "btn btn-secondary btn-sm";
      revertBtn.setAttribute("data-revert-hunk", String(idx));
      revertBtn.textContent = "Revert";
      revertBtn.addEventListener("click", function () {
        revertSingleHunk(idx);
      });
      pill.appendChild(revertBtn);

      bar.appendChild(pill);
    });
  }

  function renderStageMode() {
    var editorHost = document.getElementById("monaco-editor-host");
    var diffHost = document.getElementById("monaco-diff-host");
    var prevHost = document.getElementById("notebook-md-preview");
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!editorHost || !diffHost || !prevHost) return;

    editorHost.hidden = state.mode !== "edit";
    diffHost.hidden = state.mode !== "diff";
    prevHost.hidden = state.mode !== "preview";

    if (state.editor && tab) {
      state.editor.updateOptions({ readOnly: false });
    }

    var isPendingReview = Boolean(
      state.pendingApproval &&
        tab &&
        String(state.pendingApproval.sourceId) === String(tab.id) &&
        state.mode === "diff"
    );

    if (state.mode === "preview" && tab) {
      var md = tab.model ? tab.model.getValue() : "";
      if (UI.renderMarkdownLite) {
        prevHost.innerHTML = UI.renderMarkdownLite(md);
      } else {
        prevHost.textContent = md;
      }
    } else if (state.mode === "diff" && tab && window.monaco && window.monaco.editor) {
      if (!state.diffEditor) {
        state.diffEditor = window.monaco.editor.createDiffEditor(diffHost, {
          theme: "llm-proxy-vs-dark",
          automaticLayout: false,
          readOnly: isPendingReview,
          originalEditable: false,
          renderSideBySide: false,
        });
        state.diffEditor.onDidUpdateDiff(function () {
          renderHunksBar();
          renderCopilotReviewBar();
        });
        var modEd = state.diffEditor.getModifiedEditor();
        if (modEd && window.monaco.KeyMod && window.monaco.KeyCode) {
          modEd.addCommand(window.monaco.KeyMod.CtrlCmd | window.monaco.KeyCode.KeyS, function () {
            saveActiveSourceTab();
          });
        }
      } else {
        state.diffEditor.updateOptions({ readOnly: isPendingReview });
      }
      if (state.diffOriginalModel) {
        state.diffOriginalModel.dispose();
        state.diffOriginalModel = null;
      }
      if (state.pendingProposedModel) {
        state.pendingProposedModel.dispose();
        state.pendingProposedModel = null;
      }
      if (isPendingReview) {
        state.diffOriginalModel = window.monaco.editor.createModel(
          state.pendingApproval.originalContent || "",
          tab.language
        );
        state.pendingProposedModel = window.monaco.editor.createModel(
          state.pendingApproval.proposedContent || "",
          tab.language
        );
        state.diffEditor.setModel({
          original: state.diffOriginalModel,
          modified: state.pendingProposedModel,
        });
      } else {
        var baseText =
          tab.conflictContent !== null && tab.conflictContent !== undefined
            ? tab.conflictContent
            : tab.savedContent;
        state.diffOriginalModel = window.monaco.editor.createModel(baseText, tab.language);
        state.diffEditor.setModel({
          original: state.diffOriginalModel,
          modified: tab.model,
        });
      }
    }
    renderToolbar();
    renderHunksBar();
    renderCopilotReviewBar();
    renderChunksDrawer();
    window.requestAnimationFrame(layoutMonaco);
  }

  function revealPendingHunk(idx) {
    if (!state.diffEditor) return;
    var changes = state.diffEditor.getLineChanges() || [];
    if (!changes.length) return;
    var clamped = ((idx % changes.length) + changes.length) % changes.length;
    state.pendingHunkIdx = clamped;
    var ch = changes[clamped];
    var targetLine = ch.modifiedStartLineNumber || ch.originalStartLineNumber || 1;
    var modEd = state.diffEditor.getModifiedEditor();
    if (modEd) {
      modEd.revealLineInCenter(targetLine);
    }
    var counter = document.getElementById("copilot-editor-hunk-counter");
    if (counter) {
      counter.textContent = (clamped + 1) + " of " + changes.length;
    }
  }

  function renderCopilotReviewBar() {
    var bar = document.getElementById("copilot-editor-review-bar");
    if (!bar) return;
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    var active = Boolean(
      state.pendingApproval &&
        tab &&
        String(state.pendingApproval.sourceId) === String(tab.id) &&
        state.mode === "diff"
    );
    bar.hidden = !active;
    if (!active) return;
    var changes = state.diffEditor ? state.diffEditor.getLineChanges() || [] : [];
    var counter = document.getElementById("copilot-editor-hunk-counter");
    if (counter) {
      var total = Math.max(1, changes.length);
      var cur = Math.min(state.pendingHunkIdx, total - 1);
      counter.textContent = (cur + 1) + " of " + total;
    }
    if (changes.length && state.pendingHunkIdx === 0) {
      revealPendingHunk(0);
    }
  }

  function openPendingApprovalDiff(approval) {
    if (!approval || !approval.sourceId) return Promise.resolve();
    state.pendingApproval = approval;
    state.pendingHunkIdx = 0;
    return openSourceTab(approval.sourceId).then(function () {
      state.mode = "diff";
      renderStageMode();
    });
  }

  function clearPendingApprovalDiff(approvalId) {
    if (
      approvalId &&
      state.pendingApproval &&
      String(state.pendingApproval.approvalId) !== String(approvalId)
    ) {
      return;
    }
    state.pendingApproval = null;
    state.pendingHunkIdx = 0;
    if (state.pendingProposedModel) {
      state.pendingProposedModel.dispose();
      state.pendingProposedModel = null;
    }
    var bar = document.getElementById("copilot-editor-review-bar");
    if (bar) bar.hidden = true;
    if (state.mode === "diff") {
      state.mode = "edit";
      renderStageMode();
    }
  }

  function getAutocompleteOptions() {
    var enabled = UI.getEditorAutocompleteEnabled ? UI.getEditorAutocompleteEnabled() : true;
    return {
      quickSuggestions: enabled,
      suggestOnTriggerCharacters: enabled,
      wordBasedSuggestions: enabled ? "currentDocument" : "off",
      acceptSuggestionOnEnter: enabled ? "on" : "off",
      tabCompletion: enabled ? "on" : "off",
    };
  }

  function syncMonacoEditorOptions() {
    if (state.editor) {
      state.editor.updateOptions(getAutocompleteOptions());
    }
  }

  function ensureEditorMounted(monaco) {
    var host = document.getElementById("monaco-editor-host");
    if (!host) return null;
    if (!state.editor) {
      var acOpts = getAutocompleteOptions();
      state.editor = monaco.editor.create(host, {
        theme: "llm-proxy-vs-dark",
        automaticLayout: false,
        minimap: { enabled: true },
        wordWrap: "on",
        fontSize: 13,
        tabSize: 2,
        scrollBeyondLastLine: false,
        renderWhitespace: "selection",
        quickSuggestions: acOpts.quickSuggestions,
        suggestOnTriggerCharacters: acOpts.suggestOnTriggerCharacters,
        wordBasedSuggestions: acOpts.wordBasedSuggestions,
        acceptSuggestionOnEnter: acOpts.acceptSuggestionOnEnter,
        tabCompletion: acOpts.tabCompletion,
      });
      state.editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, function () {
        saveActiveSourceTab();
      });
      state.editor.onDidChangeCursorPosition(function () {
        syncStatusBar();
      });
      if (!state.resizeObserver && typeof window.ResizeObserver === "function") {
        state.resizeObserver = new window.ResizeObserver(function () {
          layoutMonaco();
        });
        state.resizeObserver.observe(host);
      }
    }
    return state.editor;
  }

  function activateSourceTab(sid) {
    var key = String(sid);
    var tab = state.tabs.get(key);
    if (!tab || !state.editor) return;
    if (state.activeId && state.activeId !== key) {
      var prev = state.tabs.get(state.activeId);
      if (prev) prev.viewState = state.editor.saveViewState();
    }
    state.activeId = key;
    state.editor.setModel(tab.model);
    if (tab.viewState) {
      state.editor.restoreViewState(tab.viewState);
    }
    renderTabs();
    renderStageMode();
    saveTabLayout();
    if (state.mode === "edit") state.editor.focus();
  }

  function resolveSidebarNotebookId(hintEl) {
    if (hintEl instanceof Element) {
      var acc = hintEl.closest("[data-notebook-accordion]");
      if (acc) return acc.getAttribute("data-notebook-accordion") || "";
    }
    var panel = document.getElementById("notebooks-panel");
    if (panel && panel.dataset.notebookId) return panel.dataset.notebookId;
    var activeAcc = document.querySelector(".sidebar-notebook-accordion.is-open[data-notebook-accordion]");
    return activeAcc ? activeAcc.getAttribute("data-notebook-accordion") || "" : "";
  }

  function ensureNotebookWorkspace(nbId) {
    var resolvedNbId = nbId || resolveSidebarNotebookId(null);
    var panel = document.getElementById("notebooks-panel");
    if (panel && (!resolvedNbId || String(panel.dataset.notebookId) === String(resolvedNbId))) {
      return Promise.resolve(panel);
    }
    if (!resolvedNbId || !window.htmx) return Promise.resolve(null);
    var partialUrl = getMountPath() + "/partials/notebooks?notebook_id=" + encodeURIComponent(resolvedNbId);
    return new Promise(function (resolve) {
      var settled = false;
      function done() {
        if (settled) return;
        settled = true;
        document.removeEventListener("htmx:afterSettle", onSettle);
        resolve(document.getElementById("notebooks-panel"));
      }
      function onSettle(ev) {
        var tgt = ev && ev.detail ? ev.detail.target : null;
        if (tgt && tgt.id === "tab-content") {
          done();
        }
      }
      document.addEventListener("htmx:afterSettle", onSettle);
      window.setTimeout(done, 2500);
      window.htmx.ajax("GET", partialUrl, { target: "#tab-content", swap: "innerHTML" });
    });
  }

  function openSourceTab(sourceId, nbIdHint) {
    var panel = document.getElementById("notebooks-panel");
    if (!panel) {
      return ensureNotebookWorkspace(nbIdHint).then(function (mounted) {
        if (!mounted) return;
        return openSourceTab(sourceId, mounted.dataset.notebookId);
      });
    }
    var nbId = panel.dataset.notebookId;
    var key = String(sourceId);
    if (state.tabs.has(key)) {
      activateSourceTab(key);
      return Promise.resolve();
    }
    var url = getMountPath() + "/notebooks/" + encodeURIComponent(nbId) + "/sources/" + encodeURIComponent(key) + "/json";
    return Promise.all([
      ensureMonacoLoaded(),
      window.fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
        if (!r.ok) throw new Error("Failed to load source (" + r.status + ")");
        return r.json();
      }),
    ]).then(function (res) {
      var monaco = res[0];
      var data = res[1];
      if (!document.getElementById("notebooks-panel")) return;
      ensureEditorMounted(monaco);
      if (state.tabs.has(key)) {
        activateSourceTab(key);
        return;
      }
      var lang = data.language || "plaintext";
      var model = monaco.editor.createModel(data.content || "", lang);
      var tabObj = {
        id: key,
        title: data.title || "Untitled",
        language: lang,
        model: model,
        viewState: null,
        savedContent: data.content || "",
        savedSha256: data.content_sha256 || "",
        dirty: false,
        chunks: Array.isArray(data.chunks) ? data.chunks : [],
        conflictContent: null,
        conflictSha256: null,
      };
      model.onDidChangeContent(function () {
        var nowDirty = model.getValue() !== tabObj.savedContent;
        if (nowDirty !== tabObj.dirty) {
          tabObj.dirty = nowDirty;
          renderTabs();
          renderToolbar();
        }
        if (nowDirty) scheduleAutoSave(tabObj);
      });
      state.tabs.set(key, tabObj);
      if (state.tabOrder.indexOf(key) === -1) state.tabOrder.push(key);
      activateSourceTab(key);
    });
  }

  function closeSourceTab(sid, force) {
    var key = String(sid);
    var tab = state.tabs.get(key);
    if (!tab) return;
    if (!force && tab.dirty) {
      if (!window.confirm("Discard unsaved changes to '" + tab.title + "'?")) {
        return;
      }
    }
    var idx = state.tabOrder.indexOf(key);
    if (idx !== -1) state.tabOrder.splice(idx, 1);
    state.tabs.delete(key);
    if (tab.model) tab.model.dispose();
    if (state.activeId === key) {
      state.activeId = state.tabOrder.length
        ? state.tabOrder[Math.max(0, idx - 1)]
        : null;
      if (state.activeId && state.editor) {
        var nextTab = state.tabs.get(state.activeId);
        if (nextTab) {
          state.editor.setModel(nextTab.model);
          if (nextTab.viewState) state.editor.restoreViewState(nextTab.viewState);
        }
      } else {
        state.mode = "edit";
      }
    }
    renderTabs();
    if (state.activeId) renderStageMode();
    saveTabLayout();
  }

  function refreshNotebookSidebar(nbId) {
    if (!window.htmx || !nbId) return;
    window.htmx.ajax(
      "GET",
      getMountPath() + "/partials/chat/sidebar?active_notebook_id=" + encodeURIComponent(nbId),
      { target: "#sidebar-chats", swap: "outerHTML" }
    );
  }

  function postSaveSource(nbId, tab, nextTitle, nextContent, keepRemainingModelEdits) {
    var statusText = document.getElementById("notebook-editor-status-text");
    if (statusText) statusText.textContent = "Saving\u2026";
    var saveUrl =
      getMountPath() +
      "/notebooks/" +
      encodeURIComponent(nbId) +
      "/sources/" +
      encodeURIComponent(tab.id) +
      "/save";
    return window
      .fetch(saveUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "HX-Request": "true",
        },
        body: JSON.stringify({
          title: nextTitle,
          content: nextContent,
          expected_sha256: tab.savedSha256,
        }),
      })
      .then(function (resp) {
        return resp.json().then(function (data) {
          return { status: resp.status, data: data };
        });
      })
      .then(function (res) {
        if (res.status === 409 && res.data && res.data.current_source) {
          tab.conflictContent = res.data.current_source.content || "";
          tab.conflictSha256 = res.data.current_source.content_sha256 || "";
          renderToolbar();
          return;
        }
        if (res.status >= 400) {
          if (statusText) {
            statusText.textContent = (res.data && res.data.detail) || "Save failed";
          }
          return;
        }
        var d = res.data;
        tab.title = d.title || nextTitle;
        tab.savedContent = nextContent;
        tab.savedSha256 = d.content_sha256 || tab.savedSha256;
        tab.dirty = keepRemainingModelEdits && tab.model ? tab.model.getValue() !== tab.savedContent : false;
        tab.conflictContent = null;
        tab.conflictSha256 = null;
        if (state.mode === "diff" && state.diffOriginalModel) {
          state.diffOriginalModel.setValue(tab.savedContent);
        }
        renderTabs();
        renderToolbar();
        renderHunksBar();
        refreshNotebookSidebar(nbId);
      })
      .catch(function () {
        if (statusText) statusText.textContent = "Save failed";
      });
  }

  function postSaveNote(nbId, tab, nextTitle, nextContent) {
    var statusText = document.getElementById("notebook-editor-status-text");
    if (statusText) statusText.textContent = "Saving\u2026";
    var saveUrl =
      getMountPath() +
      "/notebooks/" +
      encodeURIComponent(nbId) +
      "/notes/" +
      encodeURIComponent(tab.noteId) +
      "/save";
    return window
      .fetch(saveUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "HX-Request": "true",
        },
        body: JSON.stringify({
          title: nextTitle,
          content: nextContent,
        }),
      })
      .then(function (resp) {
        return resp.json().then(function (data) {
          return { status: resp.status, data: data };
        });
      })
      .then(function (res) {
        if (res.status >= 400) {
          if (statusText) {
            statusText.textContent = (res.data && res.data.detail) || "Save failed";
          }
          return;
        }
        tab.title = (res.data && res.data.title) || nextTitle;
        tab.savedContent = nextContent;
        tab.dirty = false;
        renderTabs();
        renderToolbar();
        refreshNotebookSidebar(nbId);
      })
      .catch(function () {
        if (statusText) statusText.textContent = "Save failed";
      });
  }

  function saveActiveSourceTab() {
    clearAutosaveTimer();
    var panel = document.getElementById("notebooks-panel");
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!panel || !tab || !tab.model) return Promise.resolve();
    var nbId = panel.dataset.notebookId;
    var titleInput = document.getElementById("notebook-editor-title-input");
    var nextTitle = titleInput ? titleInput.value.trim() : tab.title;
    if (!nextTitle) nextTitle = tab.title;
    if (tab.isNote) {
      return postSaveNote(nbId, tab, nextTitle, tab.model.getValue());
    }
    return postSaveSource(nbId, tab, nextTitle, tab.model.getValue(), false);
  }

  function commitSingleHunk(hunkIdx) {
    var panel = document.getElementById("notebooks-panel");
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!panel || !tab || !tab.model || tab.isNote || !state.diffEditor) return Promise.resolve();
    var changes = state.diffEditor.getLineChanges() || [];
    var ch = changes[hunkIdx];
    if (!ch) return Promise.resolve();
    var baseText =
      tab.conflictContent !== null && tab.conflictContent !== undefined
        ? tab.conflictContent
        : tab.savedContent;
    var nextSaved = applyLineChangeToBase(baseText, tab.model.getValue(), ch);
    return postSaveSource(panel.dataset.notebookId, tab, tab.title, nextSaved, true);
  }

  function revertSingleHunk(hunkIdx) {
    var tab = state.activeId ? state.tabs.get(state.activeId) : null;
    if (!tab || !tab.model || tab.isNote || !state.diffEditor) return;
    var changes = state.diffEditor.getLineChanges() || [];
    var ch = changes[hunkIdx];
    if (!ch) return;
    var baseText =
      tab.conflictContent !== null && tab.conflictContent !== undefined
        ? tab.conflictContent
        : tab.savedContent;
    var nextMod = revertLineChangeInModified(baseText, tab.model.getValue(), ch);
    tab.model.setValue(nextMod);
  }

  function openNoteTab(noteId, title, content, nbIdHint) {
    var panel = document.getElementById("notebooks-panel");
    if (!panel) {
      return ensureNotebookWorkspace(nbIdHint).then(function (mounted) {
        if (!mounted) return;
        return openNoteTab(noteId, title, content, mounted.dataset.notebookId);
      });
    }
    var key = "note:" + String(noteId);
    if (state.tabs.has(key)) {
      activateSourceTab(key);
      return Promise.resolve();
    }
    return ensureMonacoLoaded().then(function (monaco) {
      if (!document.getElementById("notebooks-panel")) return;
      ensureEditorMounted(monaco);
      if (state.tabs.has(key)) {
        activateSourceTab(key);
        return;
      }
      var model = monaco.editor.createModel(content || "", "markdown");
      var noteTab = {
        id: key,
        noteId: String(noteId),
        isNote: true,
        title: title || "Note",
        language: "markdown",
        model: model,
        viewState: null,
        savedContent: content || "",
        savedSha256: "",
        dirty: false,
        chunks: [],
        conflictContent: null,
        conflictSha256: null,
      };
      model.onDidChangeContent(function () {
        var nowDirty = model.getValue() !== noteTab.savedContent;
        if (nowDirty !== noteTab.dirty) {
          noteTab.dirty = nowDirty;
          renderTabs();
          renderToolbar();
        }
        if (nowDirty) scheduleAutoSave(noteTab);
      });
      state.tabs.set(key, noteTab);
      if (state.tabOrder.indexOf(key) === -1) state.tabOrder.push(key);
      activateSourceTab(key);
    });
  }

  function handleExternalSourceUpdates(notebookId, sourceIds) {
    if (!state.notebookId || String(notebookId) !== String(state.notebookId)) return;
    if (!Array.isArray(sourceIds)) return;
    sourceIds.forEach(function (rawId) {
      var key = String(rawId);
      var tab = state.tabs.get(key);
      if (!tab) return;
      var url =
        getMountPath() +
        "/notebooks/" +
        encodeURIComponent(state.notebookId) +
        "/sources/" +
        encodeURIComponent(key) +
        "/json";
      window
        .fetch(url, { headers: { Accept: "application/json" } })
        .then(function (r) {
          return r.ok ? r.json() : null;
        })
        .then(function (data) {
          if (!data || !tab.model) return;
          if (!tab.dirty) {
            tab.savedContent = data.content || "";
            tab.savedSha256 = data.content_sha256 || "";
            tab.title = data.title || tab.title;
            tab.chunks = Array.isArray(data.chunks) ? data.chunks : tab.chunks;
            tab.model.setValue(tab.savedContent);
            tab.dirty = false;
            renderTabs();
            renderStageMode();
          } else {
            tab.conflictContent = data.content || "";
            tab.conflictSha256 = data.content_sha256 || "";
            renderToolbar();
          }
        });
    });
  }

  function disposeNotebookMonaco() {
    if (state.resizeObserver) {
      state.resizeObserver.disconnect();
      state.resizeObserver = null;
    }
    if (state.diffOriginalModel) {
      state.diffOriginalModel.dispose();
      state.diffOriginalModel = null;
    }
    if (state.diffEditor) {
      state.diffEditor.dispose();
      state.diffEditor = null;
    }
    if (state.editor) {
      state.editor.dispose();
      state.editor = null;
    }
    state.tabs.forEach(function (tab) {
      if (tab.model) tab.model.dispose();
    });
    state.tabs.clear();
    state.tabOrder = [];
    state.activeId = null;
    state.notebookId = null;
    state.mode = "edit";
    state.chunksOpen = false;
    clearAutosaveTimer();
    syncStatusBar();
  }

  function initNotebookMonacoWorkbench() {
    var panel = document.getElementById("notebooks-panel");
    if (!panel) return;
    var nbId = panel.dataset.notebookId || "";
    if (state.notebookId && state.notebookId !== nbId) {
      disposeNotebookMonaco();
    }
    state.notebookId = nbId;

    var editorPane = document.getElementById("notebook-editor-pane");
    if (!editorPane || editorPane.dataset.monacoBound === "1") {
      syncActiveInputs();
      return;
    }
    editorPane.dataset.monacoBound = "1";

    var saveBtn = document.getElementById("notebook-editor-save-btn");
    if (saveBtn) saveBtn.addEventListener("click", saveActiveSourceTab);

    var closePaneBtn = document.getElementById("notebook-editor-close-pane-btn");
    if (closePaneBtn) {
      closePaneBtn.addEventListener("click", function () {
        state.tabOrder.slice().forEach(function (sid) {
          closeSourceTab(sid, false);
        });
      });
    }

    var titleInput = document.getElementById("notebook-editor-title-input");
    if (titleInput) {
      titleInput.addEventListener("input", function () {
        var tab = state.activeId ? state.tabs.get(state.activeId) : null;
        if (!tab) return;
        tab.title = titleInput.value;
        tab.dirty = true;
        renderTabs();
        renderToolbar();
      });
    }

    var diffBtn = document.getElementById("notebook-editor-diff-btn");
    if (diffBtn) {
      diffBtn.addEventListener("click", function () {
        state.mode = state.mode === "diff" ? "edit" : "diff";
        renderStageMode();
      });
    }

    var prevBtn = document.getElementById("notebook-editor-preview-btn");
    if (prevBtn) {
      prevBtn.addEventListener("click", function () {
        state.mode = state.mode === "preview" ? "edit" : "preview";
        renderStageMode();
      });
    }

    var chunksBtn = document.getElementById("notebook-editor-chunks-btn");
    if (chunksBtn) {
      chunksBtn.addEventListener("click", function () {
        state.chunksOpen = !state.chunksOpen;
        renderToolbar();
        renderChunksDrawer();
        window.requestAnimationFrame(layoutMonaco);
      });
    }

    var compareBtn = document.getElementById("notebook-editor-compare-btn");
    if (compareBtn) {
      compareBtn.addEventListener("click", function () {
        state.mode = "diff";
        renderStageMode();
      });
    }

    var reloadBtn = document.getElementById("notebook-editor-reload-btn");
    if (reloadBtn) {
      reloadBtn.addEventListener("click", function () {
        var tab = state.activeId ? state.tabs.get(state.activeId) : null;
        if (!tab || tab.conflictContent === null) return;
        tab.savedContent = tab.conflictContent;
        tab.savedSha256 = tab.conflictSha256 || tab.savedSha256;
        tab.conflictContent = null;
        tab.conflictSha256 = null;
        if (tab.model) tab.model.setValue(tab.savedContent);
        tab.dirty = false;
        state.mode = "edit";
        renderTabs();
        renderStageMode();
      });
    }

    var dismissBtn = document.getElementById("notebook-editor-dismiss-conflict-btn");
    if (dismissBtn) {
      dismissBtn.addEventListener("click", function () {
        var tab = state.activeId ? state.tabs.get(state.activeId) : null;
        if (!tab) return;
        tab.conflictContent = null;
        tab.conflictSha256 = null;
        renderToolbar();
      });
    }

    var keepReviewBtn = document.getElementById("copilot-editor-keep-btn");
    if (keepReviewBtn) {
      keepReviewBtn.addEventListener("click", function () {
        if (state.pendingApproval && typeof state.pendingApproval.onDecision === "function") {
          state.pendingApproval.onDecision(true);
        }
      });
    }
    var undoReviewBtn = document.getElementById("copilot-editor-undo-btn");
    if (undoReviewBtn) {
      undoReviewBtn.addEventListener("click", function () {
        if (state.pendingApproval && typeof state.pendingApproval.onDecision === "function") {
          state.pendingApproval.onDecision(false);
        }
      });
    }
    var prevHunkBtn = document.getElementById("copilot-editor-prev-hunk-btn");
    if (prevHunkBtn) {
      prevHunkBtn.addEventListener("click", function () {
        revealPendingHunk(state.pendingHunkIdx - 1);
      });
    }
    var nextHunkBtn = document.getElementById("copilot-editor-next-hunk-btn");
    if (nextHunkBtn) {
      nextHunkBtn.addEventListener("click", function () {
        revealPendingHunk(state.pendingHunkIdx + 1);
      });
    }

    var clearChipBtn = document.getElementById("composer-active-file-clear");
    if (clearChipBtn && !clearChipBtn.dataset.boundChip) {
      clearChipBtn.dataset.boundChip = "1";
      clearChipBtn.addEventListener("click", function () {
        if (state.activeId) {
          state.excludedActiveFileId = String(state.activeId);
          syncActiveInputs();
        }
      });
    }

    // Restore previously open tabs for this notebook if their sources still exist
    var saved = loadTabLayout(nbId);
    if (saved && saved.order && saved.order.length) {
      var toOpen = saved.order.filter(function (sid) {
        return Boolean(document.querySelector('[data-open-source="' + String(sid) + '"]'));
      });
      toOpen
        .reduce(function (p, sid) {
          return p.then(function () {
            return openSourceTab(sid);
          });
        }, Promise.resolve())
        .then(function () {
          if (saved.activeId && state.tabs.has(String(saved.activeId))) {
            activateSourceTab(String(saved.activeId));
          }
        });
    }
  }

  function openInlineTreeInput(menuId, placeholder, defaultValue, onCommit) {
    var menu = document.getElementById(menuId);
    if (!menu) return;
    if (menu instanceof HTMLDetailsElement) menu.open = true;
    var sublist = menu.querySelector(".sidebar-tree-sublist");
    if (!sublist) return;
    var existing = sublist.querySelector(".sidebar-inline-create-row");
    if (existing) existing.remove();

    var row = document.createElement("div");
    row.className = "sidebar-inline-create-row";
    var input = document.createElement("input");
    input.type = "text";
    input.className = "sidebar-inline-create-input";
    input.placeholder = placeholder;
    input.value = defaultValue || "";
    input.setAttribute("aria-label", placeholder);
    row.appendChild(input);
    sublist.insertBefore(row, sublist.firstChild);

    var finished = false;
    function cleanup() {
      if (finished) return;
      finished = true;
      row.remove();
    }
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        var val = input.value.trim();
        cleanup();
        if (val) onCommit(val);
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        cleanup();
      }
    });
    input.addEventListener("blur", function () {
      window.setTimeout(cleanup, 120);
    });
    input.focus();
    input.select();
  }

  document.addEventListener("click", function (e) {
    var target = e.target;
    if (!(target instanceof Element)) return;
    var quickBtn = target.closest("[data-quick-new-source]");
    if (quickBtn) {
      e.preventDefault();
      e.stopPropagation();
      var qNbId = quickBtn.getAttribute("data-quick-new-source");
      if (!qNbId) return;
      openInlineTreeInput(
        "sidebar-notebook-sources-menu",
        "New source filename (e.g. notes.md)",
        "notes.md",
        function (cleaned) {
          window
            .fetch(getMountPath() + "/notebooks/" + encodeURIComponent(qNbId) + "/sources/quick", {
              method: "POST",
              headers: { "Content-Type": "application/json", "HX-Request": "true" },
              body: JSON.stringify({ title: cleaned }),
            })
            .then(function (r) {
              if (!r.ok) throw new Error("Failed to create source");
              return r.json();
            })
            .then(function (created) {
              refreshNotebookSidebar(qNbId);
              if (created && created.id) {
                openSourceTab(created.id);
              }
            })
            .catch(function () {});
        }
      );
      return;
    }
    var quickNoteBtn = target.closest("[data-quick-new-note]");
    if (quickNoteBtn) {
      e.preventDefault();
      e.stopPropagation();
      var qnNbId = quickNoteBtn.getAttribute("data-quick-new-note");
      if (!qnNbId) return;
      openInlineTreeInput(
        "sidebar-notebook-notes-menu",
        "New note title",
        "Untitled Note",
        function (cleanedNoteTitle) {
          window
            .fetch(getMountPath() + "/notebooks/" + encodeURIComponent(qnNbId) + "/notes/quick", {
              method: "POST",
              headers: { "Content-Type": "application/json", "HX-Request": "true" },
              body: JSON.stringify({ title: cleanedNoteTitle }),
            })
            .then(function (r) {
              if (!r.ok) throw new Error("Failed to create note");
              return r.json();
            })
            .then(function (created) {
              refreshNotebookSidebar(qnNbId);
              if (created && created.id) {
                openNoteTab(created.id, created.title || cleanedNoteTitle, created.content || "");
              }
            })
            .catch(function () {});
        }
      );
      return;
    }
    var openBtn = target.closest("[data-open-source]");
    if (openBtn) {
      var sid = openBtn.getAttribute("data-open-source");
      if (sid) openSourceTab(sid, resolveSidebarNotebookId(openBtn));
      return;
    }
    var openNoteBtn = target.closest("[data-open-note]");
    if (openNoteBtn) {
      var nid = openNoteBtn.getAttribute("data-open-note");
      if (nid) {
        openNoteTab(
          nid,
          openNoteBtn.getAttribute("data-note-title") || "Note",
          openNoteBtn.getAttribute("data-note-content") || "",
          resolveSidebarNotebookId(openNoteBtn)
        );
      }
    }
  });

  /* ---- Drag-and-drop file upload onto Explorer Sources tree ---- */
  document.addEventListener("dragover", function (e) {
    var target = e.target;
    if (!(target instanceof Element)) return;
    var sourcesMenu = target.closest("#sidebar-notebook-sources-menu");
    if (!sourcesMenu) return;
    if (e.dataTransfer && Array.from(e.dataTransfer.types || []).indexOf("Files") !== -1) {
      e.preventDefault();
      sourcesMenu.classList.add("drag-over");
    }
  });

  document.addEventListener("dragleave", function (e) {
    var target = e.target;
    if (!(target instanceof Element)) return;
    var sourcesMenu = target.closest("#sidebar-notebook-sources-menu");
    if (!sourcesMenu) return;
    if (!sourcesMenu.contains(e.relatedTarget)) {
      sourcesMenu.classList.remove("drag-over");
    }
  });

  document.addEventListener("drop", function (e) {
    var target = e.target;
    if (!(target instanceof Element)) return;
    var sourcesMenu = target.closest("#sidebar-notebook-sources-menu");
    if (!sourcesMenu) return;
    sourcesMenu.classList.remove("drag-over");
    var files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
    if (!files.length) return;
    e.preventDefault();
    var panel = document.getElementById("notebooks-panel");
    var nbId = panel ? panel.dataset.notebookId : "";
    if (!nbId) return;
    var uploadUrl = getMountPath() + "/partials/notebooks/" + encodeURIComponent(nbId) + "/sources";
    Promise.all(
      files.map(function (file) {
        var fd = new FormData();
        fd.append("file", file, file.name);
        return window.fetch(uploadUrl, {
          method: "POST",
          headers: { "HX-Request": "true" },
          body: fd,
        });
      })
    )
      .then(function () {
        refreshNotebookSidebar(nbId);
      })
      .catch(function () {});
  });

  document.addEventListener("htmx:beforeSwap", function (e) {
    var target = e && e.detail ? e.detail.target : null;
    if (target && (target.id === "tab-content" || target.id === "notebooks-panel")) {
      disposeNotebookMonaco();
    }
  });

  UI.MONACO_VERSION = MONACO_VERSION;
  UI.ensureMonacoLoaded = ensureMonacoLoaded;
  UI.layoutMonaco = layoutMonaco;
  UI.openSourceTab = openSourceTab;
  UI.closeSourceTab = closeSourceTab;
  UI.saveActiveSourceTab = saveActiveSourceTab;
  UI.handleExternalSourceUpdates = handleExternalSourceUpdates;
  UI.openPendingApprovalDiff = openPendingApprovalDiff;
  UI.clearPendingApprovalDiff = clearPendingApprovalDiff;
  UI.disposeNotebookMonaco = disposeNotebookMonaco;
  UI.initNotebookMonacoWorkbench = initNotebookMonacoWorkbench;
  UI.syncMonacoEditorOptions = syncMonacoEditorOptions;
})();
