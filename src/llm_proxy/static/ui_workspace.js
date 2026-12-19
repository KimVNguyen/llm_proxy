/* Unified Web IDE workspace helpers: Explorer, Monaco Editor, Diagnostics, WS PTY, and Agent Sync.
 * Strict CSP compliant (no inline scripts or on* handlers; uses DOM APIs only).
 */
(function () {
  "use strict";
  const UI = (window.LLMProxyUI = window.LLMProxyUI || {});

  function initWorkspacePanel() {
    const panel = document.getElementById("workspace-ide-panel");
    if (!panel || panel.dataset.wsBound === "1") return;
    panel.dataset.wsBound = "1";

    const mount = (panel.dataset.mountPath || "/ui").replace(/\/$/, "");
    const selector = document.getElementById("workspace-selector");
    const trustSel = document.getElementById("workspace-trust-preset");
    const statusBadge = document.getElementById("workspace-status-badge");
    const alertEl = document.getElementById("workspace-alert");
    const newWsBtn = document.getElementById("workspace-new-btn");
    const createForm = document.getElementById("workspace-create-form");
    const createCancelBtn = document.getElementById("workspace-create-cancel-btn");
    const treeEl = document.getElementById("workspace-file-tree");
    const fileCountEl = document.getElementById("workspace-file-count");
    const filterEl = document.getElementById("workspace-file-filter");
    const refreshBtn = document.getElementById("workspace-refresh-files-btn");
    const newFileBtn = document.getElementById("workspace-new-file-btn");
    const activeFileEl = document.getElementById("workspace-active-file");
    const dirtyEl = document.getElementById("workspace-dirty-indicator");
    const monacoHost = document.getElementById("workspace-monaco-host");
    const monacoDiffHost = document.getElementById("workspace-monaco-diff-host");
    const diffActionsEl = document.getElementById("workspace-diff-actions");
    const diffKeepBtn = document.getElementById("workspace-diff-keep-btn");
    const diffUndoBtn = document.getElementById("workspace-diff-undo-btn");
    const diffCloseBtn = document.getElementById("workspace-diff-close-btn");
    const gutterEl = document.getElementById("workspace-editor-gutter");
    const editorEl = document.getElementById("workspace-file-editor");
    const saveBtn = document.getElementById("workspace-save-file-btn");
    const explorerEl = document.getElementById("workspace-explorer");
    const explorerResizer = document.getElementById("workspace-resizer-explorer");
    const drawerEl = document.getElementById("workspace-drawer");
    const drawerResizer = document.getElementById("workspace-resizer-drawer");
    const drawerToggleBtn = document.getElementById("workspace-drawer-toggle-btn");
    const drawerHideBtn = document.getElementById("workspace-drawer-hide-btn");
    const drawerOut = document.getElementById("workspace-drawer-output");
    const drawerClearBtn = document.getElementById("workspace-drawer-clear-btn");
    const drawerTabs = Array.from(panel.querySelectorAll("[data-drawer-tab]"));
    const termBtn = document.getElementById("workspace-terminal-connect-btn");
    const agentPane = document.getElementById("workspace-agent-pane");
    const agentResizer = document.getElementById("workspace-resizer-agent");
    const agentToggleBtn = document.getElementById("workspace-agent-toggle-btn");
    const agentNewChatBtn = document.getElementById("workspace-agent-new-chat-btn");
    const chatStatusEl = document.getElementById("chat-status");
    const chatMessagesEl = document.getElementById("chat-messages");
    const chatConvIdEl = document.getElementById("chat_conv_id");
    const chatWsIdEl = document.getElementById("workspace_chat_id");
    const chatSysPromptEl = document.getElementById("chat_system_prompt");

    let allFiles = [];
    let activePath = "";
    let savedContent = "";
    let monacoApi = null;
    let monacoEditor = null;
    let monacoModel = null;
    let monacoDiffEditor = null;
    let monacoDiffOrigModel = null;
    let monacoDiffModModel = null;
    let activeDiffEntry = null;
    let syncingMonaco = false;
    let wsSocket = null;
    let activeDrawerTab = "terminal";
    const expandedDirs = new Set();
    const drawerBuffers = {
      terminal: "Click Terminal to open a sandboxed shell session.\n",
      problems: "Click Diagnostics to run workspace lint & syntax checks.\n",
    };
    const csrfHeaders = { "Content-Type": "application/json", "X-Requested-With": "fetch" };

    function currentWsId() {
      return selector && selector.value ? selector.value : "";
    }

    function setStatus(label, cls) {
      if (!statusBadge) return;
      statusBadge.textContent = label;
      statusBadge.className = "badge " + (cls || "badge-checking");
    }

    function showError(msg) {
      if (!alertEl) return;
      alertEl.textContent = msg;
      alertEl.hidden = !msg;
      if (msg) setStatus("Error", "badge-danger");
    }

    function clearError() {
      if (!alertEl) return;
      alertEl.textContent = "";
      alertEl.hidden = true;
    }

    function setDirty(dirty) {
      if (dirtyEl) dirtyEl.hidden = !dirty;
      if (saveBtn) saveBtn.disabled = !activePath;
    }

    function detectLanguage(filePath) {
      const lower = String(filePath || "").toLowerCase();
      const base = lower.split("/").pop() || "";
      if (base === "dockerfile" || base.startsWith("dockerfile.")) return "dockerfile";
      const ext = base.includes(".") ? base.split(".").pop() : "";
      const map = {
        py: "python",
        js: "javascript",
        mjs: "javascript",
        cjs: "javascript",
        jsx: "javascript",
        ts: "typescript",
        tsx: "typescript",
        json: "json",
        html: "html",
        htm: "html",
        css: "css",
        scss: "scss",
        md: "markdown",
        markdown: "markdown",
        yml: "yaml",
        yaml: "yaml",
        sh: "shell",
        bash: "shell",
        zsh: "shell",
        sql: "sql",
        toml: "ini",
        ini: "ini",
        cfg: "ini",
        xml: "xml",
        svg: "xml",
        rs: "rust",
        go: "go",
        java: "java",
        c: "c",
        h: "c",
        cpp: "cpp",
        hpp: "cpp",
        rb: "ruby",
        php: "php",
      };
      return map[ext] || "plaintext";
    }

    function getEditorValue() {
      if (monacoEditor) return monacoEditor.getValue();
      return editorEl ? editorEl.value : "";
    }

    function setEditorContent(filePath, content) {
      if (editorEl) editorEl.value = content;
      updateLineNumbers();
      if (monacoApi && monacoEditor) {
        syncingMonaco = true;
        try {
          if (monacoModel) {
            monacoModel.dispose();
            monacoModel = null;
          }
          const lang = detectLanguage(filePath);
          monacoModel = monacoApi.editor.createModel(content, lang);
          monacoEditor.setModel(monacoModel);
        } finally {
          syncingMonaco = false;
        }
      }
    }

    function mountMonacoIfAvailable() {
      if (!monacoHost || typeof UI.ensureMonacoLoaded !== "function") return;
      UI.ensureMonacoLoaded()
        .then((monaco) => {
          if (!document.body.contains(panel) || monacoEditor) return;
          monacoApi = monaco;
          monacoHost.hidden = false;
          if (gutterEl) gutterEl.hidden = true;
          if (editorEl) editorEl.hidden = true;
          monacoEditor = monaco.editor.create(monacoHost, {
            value: editorEl ? editorEl.value : "",
            language: detectLanguage(activePath),
            theme: "llm-proxy-vs-dark",
            automaticLayout: true,
            minimap: { enabled: false },
            fontSize: 13.5,
            lineHeight: 21,
            lineNumbers: "on",
            scrollBeyondLastLine: false,
            renderLineHighlight: "line",
            tabSize: 2,
            insertSpaces: true,
          });
          monacoModel = monacoEditor.getModel();
          monacoEditor.onDidChangeModelContent(() => {
            if (syncingMonaco) return;
            const val = monacoEditor.getValue();
            if (editorEl) editorEl.value = val;
            if (activePath) setDirty(val !== savedContent);
          });
          if (monaco.KeyMod && monaco.KeyCode) {
            monacoEditor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => {
              saveActiveFile();
            });
          }
          if (activePath) {
            setEditorContent(activePath, editorEl ? editorEl.value : savedContent);
          }
        })
        .catch(() => {
          if (monacoHost) monacoHost.hidden = true;
          if (gutterEl) gutterEl.hidden = false;
          if (editorEl) editorEl.hidden = false;
        });
    }

    function updateLineNumbers() {
      if (!gutterEl || !editorEl) return;
      const lineCount = Math.max(1, editorEl.value.split("\n").length);
      const lines = new Array(lineCount);
      for (let i = 0; i < lineCount; i++) {
        lines[i] = String(i + 1);
      }
      gutterEl.textContent = lines.join("\n");
      gutterEl.scrollTop = editorEl.scrollTop;
    }

    function setDrawerVisible(visible) {
      if (!drawerEl) return;
      drawerEl.hidden = !visible;
      if (drawerResizer) drawerResizer.hidden = !visible;
      if (drawerToggleBtn) {
        drawerToggleBtn.setAttribute("aria-expanded", visible ? "true" : "false");
        drawerToggleBtn.classList.toggle("active", visible);
        drawerToggleBtn.textContent = visible ? "Hide Terminal" : "Show Terminal";
      }
    }

    function bindResizer(handle, targetEl, opts) {
      if (!handle || !targetEl) return;
      const axis = opts.axis; // "x" or "y"
      const sign = opts.sign || 1;
      const minSize = opts.minSize;
      const maxSize = opts.maxSize;
      const storageKey = opts.storageKey;
      const applySize = (px) => {
        const clamped = Math.max(minSize, Math.min(maxSize, Math.round(px)));
        if (axis === "x") {
          targetEl.style.width = `${clamped}px`;
        } else {
          targetEl.style.height = `${clamped}px`;
        }
        try {
          window.localStorage.setItem(storageKey, String(clamped));
        } catch (_err) {
          // Ignore storage errors in private browsing.
        }
        if (monacoEditor) monacoEditor.layout();
        if (monacoDiffEditor) monacoDiffEditor.layout();
      };

      try {
        const saved = Number(window.localStorage.getItem(storageKey) || 0);
        if (Number.isFinite(saved) && saved >= minSize && saved <= maxSize) {
          if (axis === "x") targetEl.style.width = `${saved}px`;
          else targetEl.style.height = `${saved}px`;
        }
      } catch (_err) {
        // Ignore storage errors.
      }

      handle.addEventListener("pointerdown", (evt) => {
        if (evt.button !== 0) return;
        evt.preventDefault();
        const startPos = axis === "x" ? evt.clientX : evt.clientY;
        const rect = targetEl.getBoundingClientRect();
        const startSize = axis === "x" ? rect.width : rect.height;
        handle.classList.add("dragging");
        document.body.classList.add("workspace-resizing");
        if (typeof handle.setPointerCapture === "function") {
          handle.setPointerCapture(evt.pointerId);
        }

        const onMove = (moveEvt) => {
          const curPos = axis === "x" ? moveEvt.clientX : moveEvt.clientY;
          applySize(startSize + (curPos - startPos) * sign);
        };
        const onUp = () => {
          handle.classList.remove("dragging");
          document.body.classList.remove("workspace-resizing");
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
        };
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      });

      handle.addEventListener("keydown", (evt) => {
        const step = evt.shiftKey ? 40 : 16;
        const rect = targetEl.getBoundingClientRect();
        const cur = axis === "x" ? rect.width : rect.height;
        if (axis === "x" && (evt.key === "ArrowLeft" || evt.key === "ArrowRight")) {
          evt.preventDefault();
          const delta = (evt.key === "ArrowRight" ? step : -step) * sign;
          applySize(cur + delta);
        } else if (axis === "y" && (evt.key === "ArrowUp" || evt.key === "ArrowDown")) {
          evt.preventDefault();
          const delta = (evt.key === "ArrowDown" ? step : -step) * sign;
          applySize(cur + delta);
        }
      });
    }

    bindResizer(explorerResizer, explorerEl, {
      axis: "x",
      sign: 1,
      minSize: 160,
      maxSize: 520,
      storageKey: "llm_proxy_ws_explorer_w",
    });
    bindResizer(drawerResizer, drawerEl, {
      axis: "y",
      sign: -1,
      minSize: 110,
      maxSize: 520,
      storageKey: "llm_proxy_ws_drawer_h",
    });
    bindResizer(agentResizer, agentPane, {
      axis: "x",
      sign: -1,
      minSize: 260,
      maxSize: 680,
      storageKey: "llm_proxy_ws_agent_w",
    });

    if (drawerToggleBtn && drawerEl) {
      drawerToggleBtn.addEventListener("click", () => {
        setDrawerVisible(drawerEl.hidden);
      });
    }
    if (drawerHideBtn && drawerEl) {
      drawerHideBtn.addEventListener("click", () => {
        setDrawerVisible(false);
      });
    }

    function setDrawerTab(tabName) {
      activeDrawerTab = tabName;
      for (const tabBtn of drawerTabs) {
        const isTarget = tabBtn.dataset.drawerTab === tabName;
        tabBtn.classList.toggle("active", isTarget);
        tabBtn.setAttribute("aria-selected", isTarget ? "true" : "false");
      }
      if (drawerOut) {
        drawerOut.hidden = false;
        renderDrawerOut(tabName);
        drawerOut.setAttribute(
          "aria-label",
          tabName === "terminal" ? "Interactive terminal" : "Workspace problems"
        );
      }
      if (drawerClearBtn) drawerClearBtn.hidden = false;
    }

    function renderDrawerOut(tabName) {
      if (!drawerOut) return;
      const text = drawerBuffers[tabName] || "";
      if (tabName === "terminal") {
        drawerOut.textContent = "";
        drawerOut.appendChild(document.createTextNode(text));
        const cursor = document.createElement("span");
        cursor.className = "workspace-terminal-cursor";
        cursor.setAttribute("aria-hidden", "true");
        drawerOut.appendChild(cursor);
      } else {
        drawerOut.textContent = text;
      }
      drawerOut.scrollTop = drawerOut.scrollHeight;
    }

    function applyTerminalChunk(current, chunk) {
      let out = String(current || "");
      let raw = String(chunk || "");
      // Clear screen sequences (e.g., Ctrl+L / clear)
      const clearIdx = raw.lastIndexOf("\x1b[2J");
      if (clearIdx !== -1) {
        out = "";
        raw = raw.slice(clearIdx + 4);
      }
      // Strip OSC sequences and CSI sequences other than carriage/backspace
      raw = raw
        .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "")
        .replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "")
        .replace(/\r\n/g, "\n");
      for (let i = 0; i < raw.length; i += 1) {
        const ch = raw[i];
        if (ch === "\x08" || ch === "\x7f") {
          if (out.length > 0 && out[out.length - 1] !== "\n") {
            out = out.slice(0, -1);
          }
        } else if (ch === "\r") {
          const nl = out.lastIndexOf("\n");
          out = nl === -1 ? "" : out.slice(0, nl + 1);
        } else {
          out += ch;
        }
      }
      return out;
    }

    function setDrawerText(tabName, text, append) {
      if (tabName === "terminal") {
        drawerBuffers[tabName] = append
          ? applyTerminalChunk(drawerBuffers[tabName] || "", text)
          : applyTerminalChunk("", text);
      } else {
        const str = String(text || "");
        drawerBuffers[tabName] = append ? (drawerBuffers[tabName] || "") + str : str;
      }
      if (activeDrawerTab === tabName && drawerOut) {
        renderDrawerOut(tabName);
      }
    }

    function syncTrustFromSelected() {
      if (!selector) return;
      const opt = selector.options[selector.selectedIndex];
      if (opt && trustSel && opt.dataset.trust) {
        trustSel.value = opt.dataset.trust;
      }
      if (chatWsIdEl) {
        chatWsIdEl.value = opt ? opt.value : "";
      }
      if (chatSysPromptEl) {
        if (opt && opt.value) {
          const root = opt.dataset.root || "/workspace";
          chatSysPromptEl.value =
            `You are a coding agent working in project "${opt.textContent}" at "${root}". ` +
            "Use your file and patch tools to inspect, write, and edit code inside this project directory.";
        } else {
          chatSysPromptEl.value = "";
        }
      }
    }

    function buildFileTreeModel(paths) {
      const root = { name: "", path: "", isDir: true, children: new Map() };
      for (const rel of paths) {
        const parts = String(rel).split("/").filter(Boolean);
        let cur = root;
        let acc = "";
        for (let i = 0; i < parts.length; i += 1) {
          const part = parts[i];
          acc = acc ? `${acc}/${part}` : part;
          const isLast = i === parts.length - 1;
          if (!cur.children.has(part)) {
            cur.children.set(part, {
              name: part,
              path: acc,
              isDir: !isLast,
              children: new Map(),
            });
          } else if (!isLast) {
            cur.children.get(part).isDir = true;
          }
          cur = cur.children.get(part);
        }
      }
      return root;
    }

    function sortedTreeChildren(node) {
      return Array.from(node.children.values()).sort((a, b) => {
        if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
        return a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
      });
    }

    function renderTreeNodes(parentNode, containerEl, depth, forceExpandAll) {
      for (const node of sortedTreeChildren(parentNode)) {
        const li = document.createElement("li");
        li.setAttribute("role", "treeitem");
        if (node.isDir) {
          const isOpen =
            forceExpandAll ||
            expandedDirs.has(node.path) ||
            (activePath && activePath.startsWith(node.path + "/"));
          li.setAttribute("aria-expanded", isOpen ? "true" : "false");

          const dirBtn = document.createElement("button");
          dirBtn.type = "button";
          dirBtn.className = "workspace-file-item workspace-dir-item";
          dirBtn.style.paddingLeft = `${8 + depth * 14}px`;
          dirBtn.title = node.path;

          const chev = document.createElement("span");
          chev.className = "workspace-tree-chevron";
          chev.setAttribute("aria-hidden", "true");
          chev.textContent = isOpen ? "▾" : "▸";

          const icon = document.createElement("span");
          icon.className = "workspace-tree-icon";
          icon.setAttribute("aria-hidden", "true");
          icon.textContent = isOpen ? "📂" : "📁";

          const label = document.createElement("span");
          label.className = "workspace-tree-label";
          label.textContent = node.name;

          dirBtn.appendChild(chev);
          dirBtn.appendChild(icon);
          dirBtn.appendChild(label);
          dirBtn.addEventListener("click", () => {
            if (expandedDirs.has(node.path)) {
              expandedDirs.delete(node.path);
            } else {
              expandedDirs.add(node.path);
            }
            renderFileTree();
          });
          li.appendChild(dirBtn);

          if (isOpen) {
            const subUl = document.createElement("ul");
            subUl.className = "workspace-file-subtree";
            subUl.setAttribute("role", "group");
            renderTreeNodes(node, subUl, depth + 1, forceExpandAll);
            li.appendChild(subUl);
          }
        } else {
          const pendingDiff =
            typeof UI.getPendingWorkspaceDiff === "function"
              ? UI.getPendingWorkspaceDiff(node.path)
              : null;
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className =
            "workspace-file-item" +
            (node.path === activePath ? " active" : "") +
            (pendingDiff ? " workspace-file-modified" : "");
          btn.style.paddingLeft = `${22 + depth * 14}px`;
          btn.title = pendingDiff
            ? `${node.path} (+${pendingDiff.additions || 0} -${pendingDiff.deletions || 0})`
            : node.path;

          const icon = document.createElement("span");
          icon.className = "workspace-tree-icon";
          icon.setAttribute("aria-hidden", "true");
          icon.textContent = "📄";

          const label = document.createElement("span");
          label.className = "workspace-tree-label";
          label.textContent = node.name;

          btn.appendChild(icon);
          btn.appendChild(label);
          if (pendingDiff) {
            const badge = document.createElement("span");
            badge.className =
              "workspace-tree-badge " +
              (pendingDiff.existed ? "workspace-tree-badge-mod" : "workspace-tree-badge-add");
            badge.textContent = pendingDiff.existed ? "M" : "A";
            badge.title = "Pending change — click to view diff";
            btn.appendChild(badge);
          }
          btn.addEventListener("click", () => openFile(node.path));
          li.appendChild(btn);
        }
        containerEl.appendChild(li);
      }
    }

    function renderFileTree() {
      if (!treeEl) return;
      const query = filterEl ? filterEl.value.trim().toLowerCase() : "";
      const visible = query
        ? allFiles.filter((f) => f.toLowerCase().includes(query))
        : allFiles;
      if (fileCountEl) fileCountEl.textContent = String(visible.length);
      treeEl.textContent = "";
      if (!currentWsId()) {
        const empty = document.createElement("li");
        empty.className = "workspace-file-empty";
        empty.textContent = "Create or select a workspace to browse files.";
        treeEl.appendChild(empty);
        return;
      }
      if (!visible.length) {
        const empty = document.createElement("li");
        empty.className = "workspace-file-empty";
        empty.textContent = query ? "No files match filter." : "Workspace is empty.";
        treeEl.appendChild(empty);
        return;
      }
      const treeRoot = buildFileTreeModel(visible);
      renderTreeNodes(treeRoot, treeEl, 0, Boolean(query));
    }

    async function readJsonError(resp, fallback) {
      try {
        const body = await resp.json();
        return body.detail || fallback;
      } catch {
        return fallback;
      }
    }

    async function loadFiles() {
      const wid = currentWsId();
      syncTrustFromSelected();
      if (!wid) {
        allFiles = [];
        renderFileTree();
        return;
      }
      clearError();
      setStatus("Loading…", "badge-checking");
      const resp = await fetch(`${mount}/api/workspaces/${wid}/files`);
      if (!resp.ok) {
        showError(await readJsonError(resp, "Failed to load workspace files."));
        allFiles = [];
        renderFileTree();
        return;
      }
      const data = await resp.json();
      allFiles = data.files || [];
      renderFileTree();
      setStatus("Ready", "badge-healthy");
    }

    async function openFile(rel) {
      const wid = currentWsId();
      if (!wid) return;
      clearError();
      const resp = await fetch(`${mount}/api/workspaces/${wid}/files/read?path=${encodeURIComponent(rel)}`);
      if (!resp.ok) {
        showError(await readJsonError(resp, `Failed to open ${rel}.`));
        return;
      }
      const data = await resp.json();
      activePath = data.path;
      savedContent = data.content || "";
      setEditorContent(activePath, savedContent);
      setDirty(false);
      const pendingDiff =
        typeof UI.getPendingWorkspaceDiff === "function"
          ? UI.getPendingWorkspaceDiff(rel)
          : null;
      if (pendingDiff) {
        openWorkspaceReviewDiff(pendingDiff);
      } else {
        if (activeDiffEntry) closeWorkspaceReviewDiff();
        if (activeFileEl) activeFileEl.textContent = activePath;
      }
      renderFileTree();
    }

    async function saveActiveFile() {
      const wid = currentWsId();
      if (!wid || !activePath) return;
      const contentToSave = getEditorValue();
      clearError();
      setStatus("Saving…", "badge-checking");
      const resp = await fetch(`${mount}/api/workspaces/${wid}/files/write`, {
        method: "POST",
        headers: csrfHeaders,
        body: JSON.stringify({ path: activePath, content: contentToSave }),
      });
      if (!resp.ok) {
        showError(await readJsonError(resp, `Failed to save ${activePath}.`));
        return;
      }
      savedContent = contentToSave;
      setDirty(false);
      setStatus("Saved", "badge-healthy");
      if (!allFiles.includes(activePath)) {
        await loadFiles();
      }
    }

    if (editorEl) {
      editorEl.addEventListener("input", () => {
        if (agentToggleBtn && agentPane) {
      agentToggleBtn.addEventListener("click", () => {
        const nextHidden = !agentPane.hidden;
        agentPane.hidden = nextHidden;
        if (agentResizer) agentResizer.hidden = nextHidden;
        agentToggleBtn.setAttribute("aria-expanded", nextHidden ? "false" : "true");
        agentToggleBtn.classList.toggle("active", !nextHidden);
        if (monacoEditor) monacoEditor.layout();
        if (monacoDiffEditor) monacoDiffEditor.layout();
      });
    }

    if (agentNewChatBtn) {
      agentNewChatBtn.addEventListener("click", () => {
        if (agentNewChatBtn.hasAttribute("hx-post")) return;
        if (chatConvIdEl) chatConvIdEl.value = "";
        if (chatMessagesEl) {
          chatMessagesEl.textContent = "";
          const hint = document.createElement("p");
          hint.className = "vscode-empty-hint workspace-agent-empty";
          hint.textContent =
            "Ask the coding agent to inspect files, write code, or run checks in the active project.";
          chatMessagesEl.appendChild(hint);
        }
      });
    }

    if (chatStatusEl) {
      let wasStreaming = false;
      const statusObserver = new MutationObserver(() => {
        const txt = (chatStatusEl.textContent || "").trim().toLowerCase();
        if (txt.includes("streaming") || txt.includes("thinking") || txt.includes("running")) {
          wasStreaming = true;
        } else if (wasStreaming && (txt === "ready" || txt === "idle")) {
          wasStreaming = false;
          loadFiles();
        }
      });
      statusObserver.observe(chatStatusEl, { childList: true, characterData: true, subtree: true });
    }

    updateLineNumbers();
        if (!activePath) return;
        setDirty(editorEl.value !== savedContent);
      });
      editorEl.addEventListener("scroll", () => {
        if (gutterEl) gutterEl.scrollTop = editorEl.scrollTop;
      });
      editorEl.addEventListener("keydown", (evt) => {
        if ((evt.ctrlKey || evt.metaKey) && evt.key.toLowerCase() === "s") {
          evt.preventDefault();
          saveActiveFile();
        }
      });
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", saveActiveFile);
    }

    if (filterEl) {
      filterEl.addEventListener("input", renderFileTree);
    }

    if (refreshBtn) {
      refreshBtn.addEventListener("click", loadFiles);
    }

    if (newFileBtn) {
      newFileBtn.addEventListener("click", () => {
        if (!currentWsId()) {
          showError("Create or select a workspace first.");
          return;
        }
        const rel = window.prompt("New file path (relative to workspace root):", "untitled.py");
        if (!rel || !rel.trim()) return;
        activePath = rel.trim();
        savedContent = "";
        if (activeFileEl) activeFileEl.textContent = activePath;
        setEditorContent(activePath, "");
        if (monacoEditor) monacoEditor.focus();
        else if (editorEl) editorEl.focus();
        setDirty(true);
      });
    }

    if (newWsBtn && createForm) {
      newWsBtn.addEventListener("click", () => {
        const nextHidden = !createForm.hidden;
        createForm.hidden = nextHidden;
        newWsBtn.setAttribute("aria-expanded", nextHidden ? "false" : "true");
      });
    }

    if (createCancelBtn && createForm) {
      createCancelBtn.addEventListener("click", () => {
        createForm.hidden = true;
        if (newWsBtn) newWsBtn.setAttribute("aria-expanded", "false");
      });
    }

    if (createForm) {
      createForm.addEventListener("submit", async (evt) => {
        evt.preventDefault();
        clearError();
        const formData = new FormData(createForm);
        const payload = {
          name: String(formData.get("name") || "").trim(),
          root_path: String(formData.get("root_path") || "").trim(),
          trust_preset: String(formData.get("trust_preset") || "balanced"),
        };
        setStatus("Creating…", "badge-checking");
        const resp = await fetch(`${mount}/api/workspaces`, {
          method: "POST",
          headers: csrfHeaders,
          body: JSON.stringify(payload),
        });
        if (!resp.ok) {
          showError(await readJsonError(resp, "Failed to create workspace."));
          return;
        }
        const ws = await resp.json();
        if (selector) {
          if (selector.options.length === 1 && !selector.options[0].value) {
            selector.textContent = "";
          }
          const opt = document.createElement("option");
          opt.value = String(ws.id);
          opt.textContent = ws.name;
          opt.dataset.trust = ws.trust_preset || "balanced";
          selector.appendChild(opt);
          selector.value = String(ws.id);
        }
        if (chatWsIdEl) chatWsIdEl.value = String(ws.id);
        if (chatConvIdEl) chatConvIdEl.value = "";
        createForm.hidden = true;
        if (newWsBtn) newWsBtn.setAttribute("aria-expanded", "false");
        if (window.htmx && typeof window.htmx.ajax === "function") {
          window.htmx.ajax("GET", `${mount}/partials/chat/sidebar?active_workspace_id=${encodeURIComponent(ws.id)}`, {
            target: "#sidebar-chats",
            swap: "outerHTML",
          });
        }
        await loadFiles();
      });
    }

    if (trustSel) {
      trustSel.addEventListener("change", async () => {
        const wid = currentWsId();
        if (!wid) return;
        clearError();
        const resp = await fetch(`${mount}/api/workspaces/${wid}`, {
          method: "PATCH",
          headers: csrfHeaders,
          body: JSON.stringify({ trust_preset: trustSel.value }),
        });
        if (!resp.ok) {
          showError(await readJsonError(resp, "Failed to update trust preset."));
          return;
        }
        if (selector && selector.selectedIndex >= 0) {
          selector.options[selector.selectedIndex].dataset.trust = trustSel.value;
        }
        setStatus("Trust Updated", "badge-healthy");
      });
    }

    async function loadProblemsDiagnostics() {
      const wid = currentWsId();
      if (!wid) return;
      clearError();
      setDrawerText("problems", "Running diagnostics…\n", false);
      const resp = await fetch(`${mount}/api/workspaces/${wid}/diagnostics`);
      if (!resp.ok) {
        showError(await readJsonError(resp, "Failed to run diagnostics."));
        return;
      }
      const data = await resp.json();
      const lines = (data.diagnostics || []).map(
        (d) => `${d.path}:${d.line}:${d.col} [${d.code}] ${d.message}`
      );
      setDrawerText(
        "problems",
        lines.length ? lines.join("\n") + "\n" : "No diagnostics found.\n",
        false
      );
    }

    for (const tabBtn of drawerTabs) {
      tabBtn.addEventListener("click", () => {
        const nextTab = tabBtn.dataset.drawerTab || "terminal";
        setDrawerTab(nextTab);
        if (nextTab === "problems") {
          loadProblemsDiagnostics();
        }
      });
    }

    if (drawerClearBtn) {
      drawerClearBtn.addEventListener("click", () => {
        setDrawerText(activeDrawerTab, "", false);
      });
    }

    let termConnectPromise = null;

    function connectTerminal(options) {
      const opts = options || {};
      const wid = currentWsId();
      if (!wid) return Promise.resolve(false);
      if (wsSocket && wsSocket.readyState === WebSocket.OPEN) {
        return Promise.resolve(true);
      }
      if (termConnectPromise) return termConnectPromise;

      setDrawerVisible(true);
      setDrawerTab("terminal");
      termConnectPromise = (async () => {
        try {
          const tResp = await fetch(`${mount}/api/workspaces/${wid}/ws-ticket`, {
            method: "POST",
            headers: csrfHeaders,
          });
          if (!tResp.ok) {
            const msg = await readJsonError(tResp, "Failed to open terminal session.");
            showError(msg);
            setDrawerText("terminal", `[Terminal error: ${msg}]\n`, true);
            return false;
          }
          const { ticket } = await tResp.json();
          const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
          if (wsSocket) {
            try {
              wsSocket.close();
            } catch {
              // Ignore close errors.
            }
          }
          return await new Promise((resolve) => {
            let settled = false;
            const sock = new WebSocket(
              `${proto}//${window.location.host}${mount}/api/workspaces/${wid}/terminal?ticket=${encodeURIComponent(ticket)}`
            );
            wsSocket = sock;
            sock.onopen = () => {
              if (termBtn) termBtn.textContent = "Disconnect";
              setStatus("Terminal Connected", "badge-online");
              setDrawerText("terminal", "Connected to sandboxed PTY.\n", false);
              if (opts.focus && drawerOut) drawerOut.focus();
              if (!settled) {
                settled = true;
                resolve(true);
              }
            };
            sock.onmessage = (evt) => {
              setDrawerText("terminal", evt.data, true);
            };
            sock.onerror = () => {
              showError("Terminal WebSocket error.");
              if (!settled) {
                settled = true;
                resolve(false);
              }
            };
            sock.onclose = () => {
              if (wsSocket === sock) wsSocket = null;
              if (termBtn) termBtn.textContent = "Terminal";
              setStatus("Ready", "badge-healthy");
              setDrawerText("terminal", "\n[Terminal disconnected]\n", true);
              if (!settled) {
                settled = true;
                resolve(false);
              }
            };
          });
        } finally {
          termConnectPromise = null;
        }
      })();
      return termConnectPromise;
    }

    if (termBtn) {
      termBtn.addEventListener("click", async () => {
        const wid = currentWsId();
        if (!wid) return;
        clearError();
        if (wsSocket && wsSocket.readyState === WebSocket.OPEN) {
          wsSocket.close();
          return;
        }
        await connectTerminal({ focus: true });
      });
    }

    if (drawerOut) {
      drawerOut.addEventListener("click", () => {
        if (activeDrawerTab !== "terminal") return;
        drawerOut.focus();
        if (!wsSocket || wsSocket.readyState !== WebSocket.OPEN) {
          connectTerminal({ focus: true });
        }
      });

      drawerOut.addEventListener("keydown", async (evt) => {
        if (activeDrawerTab !== "terminal") return;
        if (evt.metaKey) return;
        const sel = window.getSelection ? String(window.getSelection() || "") : "";
        if (evt.ctrlKey && evt.key.toLowerCase() === "c" && sel) {
          return;
        }
        let seq = "";
        if (evt.ctrlKey && evt.key.toLowerCase() === "c") {
          seq = "\x03";
        } else if (evt.ctrlKey && evt.key.toLowerCase() === "d") {
          seq = "\x04";
        } else if (evt.ctrlKey && evt.key.toLowerCase() === "l") {
          seq = "\x0c";
        } else if (evt.key === "Enter") {
          seq = "\n";
        } else if (evt.key === "Backspace") {
          seq = "\x7f";
        } else if (evt.key === "Tab") {
          seq = "\t";
        } else if (evt.key === "Escape") {
          seq = "\x1b";
        } else if (evt.key === "ArrowUp") {
          seq = "\x1b[A";
        } else if (evt.key === "ArrowDown") {
          seq = "\x1b[B";
        } else if (evt.key === "ArrowRight") {
          seq = "\x1b[C";
        } else if (evt.key === "ArrowLeft") {
          seq = "\x1b[D";
        } else if (evt.key.length === 1 && !evt.ctrlKey && !evt.altKey) {
          seq = evt.key;
        }
        if (!seq) return;
        evt.preventDefault();
        if (!wsSocket || wsSocket.readyState !== WebSocket.OPEN) {
          const ok = await connectTerminal({ focus: true });
          if (!ok || !wsSocket || wsSocket.readyState !== WebSocket.OPEN) return;
        }
        wsSocket.send(seq);
      });

      drawerOut.addEventListener("paste", async (evt) => {
        if (activeDrawerTab !== "terminal") return;
        const text = evt.clipboardData ? evt.clipboardData.getData("text") : "";
        if (!text) return;
        evt.preventDefault();
        if (!wsSocket || wsSocket.readyState !== WebSocket.OPEN) {
          const ok = await connectTerminal({ focus: true });
          if (!ok || !wsSocket || wsSocket.readyState !== WebSocket.OPEN) return;
        }
        wsSocket.send(text);
      });
    }

    if (agentToggleBtn && agentPane) {
      agentToggleBtn.addEventListener("click", () => {
        const nextHidden = !agentPane.hidden;
        agentPane.hidden = nextHidden;
        if (agentResizer) agentResizer.hidden = nextHidden;
        agentToggleBtn.setAttribute("aria-expanded", nextHidden ? "false" : "true");
        agentToggleBtn.classList.toggle("active", !nextHidden);
        if (monacoEditor) monacoEditor.layout();
        if (monacoDiffEditor) monacoDiffEditor.layout();
      });
    }

    if (agentNewChatBtn) {
      agentNewChatBtn.addEventListener("click", () => {
        if (agentNewChatBtn.hasAttribute("hx-post")) return;
        if (chatConvIdEl) chatConvIdEl.value = "";
        if (chatMessagesEl) {
          chatMessagesEl.textContent = "";
          const hint = document.createElement("p");
          hint.className = "vscode-empty-hint workspace-agent-empty";
          hint.textContent =
            "Ask the coding agent to inspect files, write code, or run checks in the active project.";
          chatMessagesEl.appendChild(hint);
        }
      });
    }

    if (chatStatusEl) {
      let wasStreaming = false;
      const statusObserver = new MutationObserver(() => {
        const txt = (chatStatusEl.textContent || "").trim().toLowerCase();
        if (txt.includes("streaming") || txt.includes("thinking") || txt.includes("running")) {
          wasStreaming = true;
        } else if (wasStreaming && (txt === "ready" || txt === "idle")) {
          wasStreaming = false;
          loadFiles();
        }
      });
      statusObserver.observe(chatStatusEl, { childList: true, characterData: true, subtree: true });
    }

    updateLineNumbers();
    mountMonacoIfAvailable();
    if (typeof UI.hydrateWorkspaceReviewCards === "function") {
      UI.hydrateWorkspaceReviewCards(mount);
    }
    setDrawerTab("terminal");
    if (currentWsId() && drawerEl && !drawerEl.hidden) {
      connectTerminal({ focus: false });
    }
    if (selector) {
      selector.addEventListener("change", () => {
        if (wsSocket) {
          wsSocket.close();
          wsSocket = null;
        }
        const wid = currentWsId();
        if (chatWsIdEl) chatWsIdEl.value = wid || "";
        if (wid && window.htmx && typeof window.htmx.ajax === "function") {
          const url = `${mount}/partials/workspace?workspace_id=${encodeURIComponent(wid)}`;
          window.htmx.ajax("GET", url, { target: "#tab-content", swap: "innerHTML" });
          if (window.history && typeof window.history.pushState === "function") {
            window.history.pushState({}, "", `${mount}/?tab=workspace&workspace_id=${encodeURIComponent(wid)}`);
          }
          return;
        }
        loadFiles();
      });
      loadFiles();
    }

    function closeWorkspaceReviewDiff(reviewId, filePath) {
      if (reviewId && activeDiffEntry && activeDiffEntry.reviewId !== reviewId) return;
      if (filePath && activeDiffEntry && activeDiffEntry.filePath !== filePath) return;
      activeDiffEntry = null;
      if (diffActionsEl) diffActionsEl.hidden = true;
      if (monacoDiffHost) monacoDiffHost.hidden = true;
      if (monacoEditor && monacoHost) {
        monacoHost.hidden = false;
      } else {
        if (gutterEl) gutterEl.hidden = false;
        if (editorEl) editorEl.hidden = false;
      }
      if (activeFileEl) activeFileEl.textContent = activePath || "No file selected";
    }

    function openWorkspaceReviewDiff(entry) {
      if (!entry || !monacoDiffHost || typeof UI.ensureMonacoLoaded !== "function") return;
      UI.ensureMonacoLoaded()
        .then((monaco) => {
          if (!document.body.contains(panel)) return;
          monacoApi = monaco;
          activeDiffEntry = entry;
          if (monacoHost) monacoHost.hidden = true;
          if (gutterEl) gutterEl.hidden = true;
          if (editorEl) editorEl.hidden = true;
          monacoDiffHost.hidden = false;
          if (diffActionsEl) diffActionsEl.hidden = false;
          if (activeFileEl) {
            activeFileEl.textContent = (entry.filePath || "Diff") + " (Agent Diff)";
          }
          if (monacoDiffOrigModel) {
            monacoDiffOrigModel.dispose();
            monacoDiffOrigModel = null;
          }
          if (monacoDiffModModel) {
            monacoDiffModModel.dispose();
            monacoDiffModModel = null;
          }
          const lang = detectLanguage(entry.filePath);
          monacoDiffOrigModel = monaco.editor.createModel(String(entry.originalContent || ""), lang);
          monacoDiffModModel = monaco.editor.createModel(String(entry.proposedContent || ""), lang);
          if (!monacoDiffEditor) {
            monacoDiffEditor = monaco.editor.createDiffEditor(monacoDiffHost, {
              theme: "llm-proxy-vs-dark",
              automaticLayout: true,
              readOnly: true,
              renderSideBySide: false,
              useInlineViewWhenSpaceIsLimited: false,
              minimap: { enabled: false },
              fontSize: 13.5,
              lineHeight: 21,
              scrollBeyondLastLine: false,
            });
          }
          monacoDiffEditor.setModel({
            original: monacoDiffOrigModel,
            modified: monacoDiffModModel,
          });
        })
        .catch(() => {});
    }

    UI.openWorkspaceReviewDiff = openWorkspaceReviewDiff;
    UI.closeWorkspaceReviewDiff = closeWorkspaceReviewDiff;

    if (diffKeepBtn) {
      diffKeepBtn.addEventListener("click", () => {
        if (activeDiffEntry && typeof activeDiffEntry.onDecision === "function") {
          activeDiffEntry.onDecision(true);
        }
      });
    }
    if (diffUndoBtn) {
      diffUndoBtn.addEventListener("click", () => {
        if (activeDiffEntry && typeof activeDiffEntry.onDecision === "function") {
          activeDiffEntry.onDecision(false);
        }
      });
    }
    if (diffCloseBtn) {
      diffCloseBtn.addEventListener("click", () => {
        closeWorkspaceReviewDiff();
      });
    }

    let syncInFlight = false;

    async function syncWorkspaceSilently() {
      if (syncInFlight || !document.body.contains(panel)) return;
      if (document.visibilityState === "hidden") return;
      const wid = currentWsId();
      if (!wid) return;
      syncInFlight = true;
      try {
        const resp = await fetch(`${mount}/api/workspaces/${wid}/files`);
        if (resp.ok) {
          const data = await resp.json();
          const nextFiles = data.files || [];
          if (
            nextFiles.length !== allFiles.length ||
            nextFiles.some((f, i) => f !== allFiles[i])
          ) {
            allFiles = nextFiles;
            renderFileTree();
          }
        }
        if (activePath && getEditorValue() === savedContent) {
          const rd = await fetch(
            `${mount}/api/workspaces/${wid}/files/read?path=${encodeURIComponent(activePath)}`
          );
          if (rd.ok) {
            const fileData = await rd.json();
            const nextContent = fileData.content || "";
            if (nextContent !== savedContent) {
              savedContent = nextContent;
              setEditorContent(activePath, savedContent);
              setDirty(false);
            }
          } else if (rd.status === 404) {
            activePath = "";
            savedContent = "";
            setEditorContent("", "");
            setDirty(false);
            if (activeFileEl) activeFileEl.textContent = "No file selected";
            renderFileTree();
          }
        }
      } catch {
        // Ignore transient background sync failures.
      } finally {
        syncInFlight = false;
      }
    }

    const syncIntervalId = window.setInterval(syncWorkspaceSilently, 2500);
    const onWindowFocusOrVisible = () => {
      if (document.visibilityState !== "hidden") {
        syncWorkspaceSilently();
      }
    };
    window.addEventListener("focus", onWindowFocusOrVisible);
    document.addEventListener("visibilitychange", onWindowFocusOrVisible);

    window.addEventListener("llm-proxy:workspace-review-updated", () => {
      if (!document.body.contains(panel)) return;
      loadFiles();
    });

    window.addEventListener("llm-proxy:workspace-files-changed", () => {
      if (!document.body.contains(panel)) return;
      syncWorkspaceSilently();
    });

    document.addEventListener("htmx:beforeSwap", (evt) => {
      const target = evt && evt.detail ? evt.detail.target : null;
      if (target && target.id === "tab-content" && document.body.contains(panel)) {
        window.clearInterval(syncIntervalId);
        window.removeEventListener("focus", onWindowFocusOrVisible);
        document.removeEventListener("visibilitychange", onWindowFocusOrVisible);
        if (typeof UI.clearWorkspaceReviewTray === "function") {
          UI.clearWorkspaceReviewTray();
        }
        if (monacoDiffOrigModel) {
          monacoDiffOrigModel.dispose();
          monacoDiffOrigModel = null;
        }
        if (monacoDiffModModel) {
          monacoDiffModModel.dispose();
          monacoDiffModModel = null;
        }
        if (monacoDiffEditor) {
          monacoDiffEditor.dispose();
          monacoDiffEditor = null;
        }
        if (monacoModel) {
          monacoModel.dispose();
          monacoModel = null;
        }
        if (monacoEditor) {
          monacoEditor.dispose();
          monacoEditor = null;
        }
        if (wsSocket) {
          wsSocket.close();
          wsSocket = null;
        }
      }
    });
  }

  document.addEventListener("DOMContentLoaded", initWorkspacePanel);
  document.addEventListener("htmx:afterSwap", initWorkspacePanel);
})();
