/* Unified Web IDE workspace helpers: Explorer, Editor, Checkpoints, Diagnostics, WS PTY, and 4-way Approval Cards.
 * Strict CSP compliant (no inline scripts or on* handlers; uses DOM APIs only).
 */
(function () {
  "use strict";
  const UI = (window.LLMProxyUI = window.LLMProxyUI || {});

  /**
   * Build an accessible 4-way tool approval card DOM node (Allow Once / Session / Pattern / Deny).
   */
  UI.renderApprovalCard = function renderApprovalCard(opts) {
    const card = document.createElement("div");
    card.className = "tool-approval-card";
    card.setAttribute("role", "region");
    card.setAttribute("aria-label", "Tool approval request: " + String(opts.name || "tool"));
    card.dataset.approvalId = String(opts.approval_id || "");

    const header = document.createElement("div");
    header.className = "tool-approval-header";
    const title = document.createElement("strong");
    title.textContent = "Approval required: " + String(opts.name || "tool");
    header.appendChild(title);
    if (opts.risk_level) {
      const badge = document.createElement("span");
      badge.className = "risk-badge risk-" + String(opts.risk_level);
      badge.textContent = String(opts.risk_level).toUpperCase();
      header.appendChild(badge);
    }
    card.appendChild(header);

    if (opts.preview) {
      const pre = document.createElement("pre");
      pre.className = opts.is_diff ? "tool-approval-diff" : "tool-approval-preview";
      pre.textContent = String(opts.preview);
      card.appendChild(pre);
    }

    const actions = document.createElement("div");
    actions.className = "tool-approval-actions";
    const scopes = [
      { key: "once", label: "Allow Once", approved: true, cls: "btn-primary" },
      { key: "session", label: "Allow for Session", approved: true, cls: "btn-secondary" },
      { key: "always_pattern", label: "Always Allow Pattern", approved: true, cls: "btn-secondary" },
      { key: "deny", label: "Deny", approved: false, cls: "btn-danger" },
    ];
    for (const item of scopes) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn " + item.cls;
      btn.textContent = item.label;
      btn.addEventListener("click", () => {
        if (typeof opts.onDecision === "function") {
          opts.onDecision({
            approval_id: opts.approval_id,
            approved: item.approved,
            scope: item.key,
          });
        }
      });
      actions.appendChild(btn);
    }
    card.appendChild(actions);
    return card;
  };

  function initWorkspacePanel() {
    const panel = document.getElementById("workspace-ide-panel");
    if (!panel || panel.dataset.wsBound === "1") return;
    panel.dataset.wsBound = "1";

    const mount = (panel.dataset.mountPath || "/ui").replace(/\/$/, "");
    const selector = document.getElementById("workspace-selector");
    const trustSel = document.getElementById("workspace-trust-preset");
    const treeEl = document.getElementById("workspace-file-tree");
    const activeFileEl = document.getElementById("workspace-active-file");
    const editorEl = document.getElementById("workspace-file-editor");
    const saveBtn = document.getElementById("workspace-save-file-btn");
    const drawerOut = document.getElementById("workspace-drawer-output");
    const cpBtn = document.getElementById("workspace-checkpoint-btn");
    const diagBtn = document.getElementById("workspace-diagnostics-btn");
    const termBtn = document.getElementById("workspace-terminal-connect-btn");
    const termForm = document.getElementById("workspace-terminal-form");
    const termInput = document.getElementById("workspace-terminal-input");

    let activePath = "";
    let wsSocket = null;
    const csrfHeaders = { "Content-Type": "application/json", "X-Requested-With": "fetch" };

    function currentWsId() {
      return selector && selector.value ? selector.value : "";
    }

    async function loadFiles() {
      const wid = currentWsId();
      if (!wid || !treeEl) return;
      const resp = await fetch(`${mount}/api/workspaces/${wid}/files`);
      if (!resp.ok) return;
      const data = await resp.json();
      treeEl.textContent = "";
      for (const rel of data.files || []) {
        const li = document.createElement("li");
        li.setAttribute("role", "treeitem");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "workspace-file-item";
        btn.textContent = rel;
        btn.addEventListener("click", () => openFile(rel));
        li.appendChild(btn);
        treeEl.appendChild(li);
      }
    }

    async function openFile(rel) {
      const wid = currentWsId();
      if (!wid) return;
      const resp = await fetch(`${mount}/api/workspaces/${wid}/files/read?path=${encodeURIComponent(rel)}`);
      if (!resp.ok) return;
      const data = await resp.json();
      activePath = data.path;
      if (activeFileEl) activeFileEl.textContent = activePath;
      if (editorEl) editorEl.value = data.content || "";
      if (saveBtn) saveBtn.disabled = false;
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", async () => {
        const wid = currentWsId();
        if (!wid || !activePath || !editorEl) return;
        await fetch(`${mount}/api/workspaces/${wid}/files/write`, {
          method: "POST",
          headers: csrfHeaders,
          body: JSON.stringify({ path: activePath, content: editorEl.value }),
        });
      });
    }

    if (trustSel) {
      trustSel.addEventListener("change", async () => {
        const wid = currentWsId();
        if (!wid) return;
        await fetch(`${mount}/api/workspaces/${wid}`, {
          method: "PATCH",
          headers: csrfHeaders,
          body: JSON.stringify({ trust_preset: trustSel.value }),
        });
      });
    }

    if (cpBtn) {
      cpBtn.addEventListener("click", async () => {
        const wid = currentWsId();
        if (!wid || !drawerOut) return;
        const resp = await fetch(`${mount}/api/workspaces/${wid}/checkpoints`, {
          method: "POST",
          headers: csrfHeaders,
        });
        if (resp.ok) {
          const data = await resp.json();
          drawerOut.textContent = "Saved checkpoint: " + data.ref;
        }
      });
    }

    if (diagBtn) {
      diagBtn.addEventListener("click", async () => {
        const wid = currentWsId();
        if (!wid || !drawerOut) return;
        const resp = await fetch(`${mount}/api/workspaces/${wid}/diagnostics`);
        if (resp.ok) {
          const data = await resp.json();
          const lines = (data.diagnostics || []).map(
            (d) => `${d.path}:${d.line}:${d.col} [${d.code}] ${d.message}`
          );
          drawerOut.textContent = lines.length ? lines.join("\n") : "No diagnostics found.";
        }
      });
    }

    if (termBtn) {
      termBtn.addEventListener("click", async () => {
        const wid = currentWsId();
        if (!wid || !drawerOut) return;
        const tResp = await fetch(`${mount}/api/workspaces/${wid}/ws-ticket`, {
          method: "POST",
          headers: csrfHeaders,
        });
        if (!tResp.ok) return;
        const { ticket } = await tResp.json();
        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        if (wsSocket) wsSocket.close();
        wsSocket = new WebSocket(
          `${proto}//${window.location.host}${mount}/api/workspaces/${wid}/terminal?ticket=${encodeURIComponent(ticket)}`
        );
        wsSocket.onmessage = (evt) => {
          drawerOut.textContent += evt.data;
        };
      });
    }

    if (termForm && termInput) {
      termForm.addEventListener("submit", (evt) => {
        evt.preventDefault();
        if (wsSocket && wsSocket.readyState === WebSocket.OPEN && termInput.value) {
          wsSocket.send(termInput.value + "\n");
          termInput.value = "";
        }
      });
    }

    if (selector) {
      selector.addEventListener("change", loadFiles);
      loadFiles();
    }
  }

  document.addEventListener("DOMContentLoaded", initWorkspacePanel);
  document.addEventListener("htmx:afterSwap", initWorkspacePanel);
})();
