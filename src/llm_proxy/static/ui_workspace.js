/* Unified Web IDE workspace helpers: 4-way Approval Card renderer & Trust Preset controls (Epic 5).
 * Strict CSP compliant (no inline scripts or on* handlers; uses DOM APIs only).
 */
(function () {
  "use strict";
  const UI = (window.LLMProxyUI = window.LLMProxyUI || {});

  /**
   * Build an accessible 4-way tool approval card DOM node (Allow Once / Session / Pattern / Deny).
   * Shared across Chat, Notebooks, and Workspace coding agent streams.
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
})();
