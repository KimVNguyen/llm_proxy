/**
 * Chat assistant segment renderers: thinking blocks, prose blocks, approval cards, and metrics.
 */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});

  function createThinkingBlock(index) {
    var details = document.createElement("details");
    details.className = "chat-thinking";
    var sum = document.createElement("summary");
    sum.textContent = index > 1 ? ("Thinking (" + index + ")") : "Thinking";
    var pre = document.createElement("pre");
    pre.className = "chat-thinking-body";
    details.appendChild(sum);
    details.appendChild(pre);
    return { details: details, pre: pre };
  }

  function createProseBlock() {
    var prose = document.createElement("div");
    prose.className = "chat-prose";
    prose.dataset.rawText = "";
    return prose;
  }

  function appendReasoning(assistantTurn, text, ctx) {
    if (!assistantTurn || !text) return;
    var wrap = assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement);
    if (assistantTurn.needNewThinking || !assistantTurn.thinkingDetails) {
      assistantTurn.thinkingCount = (assistantTurn.thinkingCount || 0) + 1;
      var blk = createThinkingBlock(assistantTurn.thinkingCount);
      if (wrap) wrap.appendChild(blk.details);
      assistantTurn.thinkingDetails = blk.details;
      assistantTurn.thinkingPre = blk.pre;
      assistantTurn.needNewThinking = false;
      if (assistantTurn.prose && (assistantTurn.prose.dataset.rawText || "").length > 0) {
        assistantTurn.needNewProse = true;
      } else if (assistantTurn.prose && wrap) {
        wrap.appendChild(assistantTurn.prose);
      }
    } else {
      if (!assistantTurn.thinkingCount) assistantTurn.thinkingCount = 1;
      assistantTurn.thinkingDetails.style.display = "block";
    }
    if (assistantTurn.thinkingPre) {
      assistantTurn.thinkingPre.textContent += text;
    }
    if (ctx && typeof ctx.onAfterDomUpdate === "function") {
      ctx.onAfterDomUpdate();
    }
  }

  function appendContent(assistantTurn, text, ctx) {
    if (!assistantTurn || !text) return;
    var wrap = assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement);
    if (assistantTurn.needNewProse || !assistantTurn.prose) {
      assistantTurn.prose = createProseBlock();
      if (wrap) wrap.appendChild(assistantTurn.prose);
      assistantTurn.needNewProse = false;
    } else if (!(assistantTurn.prose.dataset.rawText || "") && assistantTurn.prose.nextElementSibling && wrap) {
      wrap.appendChild(assistantTurn.prose);
    }
    assistantTurn.prose.dataset.rawText += text;
    var renderMd = UI.renderMarkdownLite || function (v) { return v; };
    assistantTurn.prose.innerHTML = renderMd(assistantTurn.prose.dataset.rawText);
    assistantTurn.needNewThinking = true;
    if (ctx && typeof ctx.onAfterDomUpdate === "function") {
      ctx.onAfterDomUpdate();
    }
  }

  var pendingSourceApprovals = new Map();

  function renderCopilotReviewTray() {
    var tray = document.getElementById("copilot-review-tray");
    if (!tray) return;
    var entries = Array.from(pendingSourceApprovals.values());
    if (!entries.length) {
      tray.hidden = true;
      return;
    }
    tray.hidden = false;
    var totalAdd = 0;
    var totalDel = 0;
    entries.forEach(function (item) {
      totalAdd += Number(item.additions || 0);
      totalDel += Number(item.deletions || 0);
    });

    var summary = document.getElementById("copilot-review-summary");
    if (summary) {
      summary.textContent = "";
      var label = document.createElement("span");
      label.textContent =
        entries.length + (entries.length === 1 ? " file changed " : " files changed ");
      summary.appendChild(label);
      var addSpan = document.createElement("span");
      addSpan.className = "copilot-diff-add";
      addSpan.textContent = "+" + totalAdd;
      summary.appendChild(addSpan);
      summary.appendChild(document.createTextNode(" "));
      var delSpan = document.createElement("span");
      delSpan.className = "copilot-diff-del";
      delSpan.textContent = "-" + totalDel;
      summary.appendChild(delSpan);
    }

    var filesList = document.getElementById("copilot-review-files");
    if (filesList) {
      filesList.textContent = "";
      entries.forEach(function (item) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "copilot-review-file-btn";
        var nameSpan = document.createElement("span");
        nameSpan.className = "copilot-review-file-name";
        nameSpan.textContent = item.sourceTitle || "Source";
        var statsSpan = document.createElement("span");
        statsSpan.className = "copilot-review-file-stats";
        var aSpan = document.createElement("span");
        aSpan.className = "copilot-diff-add";
        aSpan.textContent = "+" + Number(item.additions || 0);
        var dSpan = document.createElement("span");
        dSpan.className = "copilot-diff-del";
        dSpan.textContent = "-" + Number(item.deletions || 0);
        statsSpan.appendChild(aSpan);
        statsSpan.appendChild(document.createTextNode(" "));
        statsSpan.appendChild(dSpan);
        btn.appendChild(nameSpan);
        btn.appendChild(statsSpan);
        btn.addEventListener("click", function () {
          if (typeof UI.openPendingApprovalDiff === "function") {
            UI.openPendingApprovalDiff(item);
          }
        });
        filesList.appendChild(btn);
      });
    }

    var keepAllBtn = document.getElementById("copilot-tray-keep-btn");
    if (keepAllBtn) {
      keepAllBtn.textContent = entries.length > 1 ? "Keep All" : "Keep";
      if (!keepAllBtn.dataset.boundCopilot) {
        keepAllBtn.dataset.boundCopilot = "1";
        keepAllBtn.addEventListener("click", function () {
          Array.from(pendingSourceApprovals.values()).forEach(function (item) {
            if (typeof item.onDecision === "function") item.onDecision(true);
          });
        });
      }
    }
    var undoAllBtn = document.getElementById("copilot-tray-undo-btn");
    if (undoAllBtn) {
      undoAllBtn.textContent = entries.length > 1 ? "Undo All" : "Undo";
      if (!undoAllBtn.dataset.boundCopilot) {
        undoAllBtn.dataset.boundCopilot = "1";
        undoAllBtn.addEventListener("click", function () {
          Array.from(pendingSourceApprovals.values()).forEach(function (item) {
            if (typeof item.onDecision === "function") item.onDecision(false);
          });
        });
      }
    }
  }

  function renderApprovalCard(assistantTurn, payload, ctx) {
    var wrap = assistantTurn && (assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement));
    if (!wrap || !payload) return;
    var mountPath = (ctx && ctx.mountPath) || "/ui";
    var aid = String(payload.approval_id || "");
    if (aid) {
      var existing = wrap.querySelector('.chat-approval-card[data-approval-id="' + aid + '"]');
      if (existing) existing.remove();
    }

    var isSourceInlineDiff = Boolean(
      payload.source_id && payload.proposed_content !== undefined && payload.proposed_content !== null
    );
    var additions = Number(payload.additions || 0);
    var deletions = Number(payload.deletions || 0);
    var sourceTitle = String(payload.source_title || payload.name || "Source");

    var card = document.createElement("div");
    card.className = isSourceInlineDiff
      ? "chat-approval-card chat-approval-card-compact"
      : "chat-approval-card";
    if (aid) card.setAttribute("data-approval-id", aid);

    var title = document.createElement("div");
    title.className = "chat-approval-title";
    if (isSourceInlineDiff) {
      var editLabel = document.createElement("span");
      editLabel.textContent = "Edited " + sourceTitle + " ";
      title.appendChild(editLabel);
      var aEl = document.createElement("span");
      aEl.className = "copilot-diff-add";
      aEl.textContent = "+" + additions;
      title.appendChild(aEl);
      title.appendChild(document.createTextNode(" "));
      var dEl = document.createElement("span");
      dEl.className = "copilot-diff-del";
      dEl.textContent = "-" + deletions;
      title.appendChild(dEl);
      card.appendChild(title);
    } else {
      title.textContent = "Approve tool: " + (payload.name || "tool");
      var pre = document.createElement("pre");
      pre.className = "chat-approval-preview";
      var previewText = String(payload.preview || "");
      if (payload.is_diff && previewText) {
        previewText.split("\n").forEach(function (dline) {
          var row = document.createElement("div");
          row.className = "diff-line";
          if (dline.indexOf("+++") === 0 || dline.indexOf("---") === 0 || dline.indexOf("@@") === 0) {
            row.className += " diff-hunk";
          } else if (dline.indexOf("+") === 0) {
            row.className += " diff-add";
          } else if (dline.indexOf("-") === 0) {
            row.className += " diff-del";
          }
          row.textContent = dline;
          pre.appendChild(row);
        });
      } else {
        pre.textContent = previewText;
      }
      card.appendChild(title);
      if (payload.preview) card.appendChild(pre);
    }

    var statusVal = String(payload.status || "pending");
    var btnRow = document.createElement("div");
    btnRow.className = "chat-approval-actions";
    if (statusVal !== "pending") {
      var staticBadge = document.createElement("span");
      staticBadge.className =
        "badge " +
        (statusVal === "approved"
          ? "badge-healthy"
          : (statusVal === "feedback" ? "badge-waking" : "badge-sleeping"));
      staticBadge.textContent =
        statusVal === "approved"
          ? (isSourceInlineDiff ? "Kept" : "Approved")
          : (statusVal === "feedback" ? "Feedback sent" : (isSourceInlineDiff ? "Undone" : "Denied"));
      btnRow.appendChild(staticBadge);
      if (statusVal === "feedback" && payload.feedback) {
        var noteEl = document.createElement("span");
        noteEl.className = "chat-approval-feedback-note";
        noteEl.textContent = String(payload.feedback);
        btnRow.appendChild(noteEl);
      }
      card.appendChild(btnRow);
      wrap.appendChild(card);
      return;
    }

    var fbWrap = document.createElement("div");
    fbWrap.className = "chat-approval-feedback-row";
    var fbInput = document.createElement("input");
    fbInput.type = "text";
    fbInput.className = "chat-approval-feedback-input";
    fbInput.placeholder = isSourceInlineDiff
      ? "Request changes to this edit…"
      : "Ask a question or request changes before approving…";
    fbInput.setAttribute("aria-label", "Revision feedback for tool approval");
    fbWrap.appendChild(fbInput);
    card.appendChild(fbWrap);

    var isRunCommand = String(payload.name || "") === "run_command";
    var approveBtn = document.createElement("button");
    approveBtn.type = "button";
    approveBtn.className = "btn btn-primary btn-sm";
    approveBtn.textContent = isSourceInlineDiff ? "Keep" : "Approve";
    var whitelistBtn = null;
    if (isRunCommand) {
      whitelistBtn = document.createElement("button");
      whitelistBtn.type = "button";
      whitelistBtn.className = "btn btn-secondary btn-sm";
      whitelistBtn.textContent = "Approve & Whitelist";
    }
    var fbBtn = document.createElement("button");
    fbBtn.type = "button";
    fbBtn.className = "btn btn-secondary btn-sm";
    fbBtn.textContent = "Send Feedback";
    var denyBtn = document.createElement("button");
    denyBtn.type = "button";
    denyBtn.className = isSourceInlineDiff ? "btn btn-secondary btn-sm" : "btn btn-danger btn-sm";
    denyBtn.textContent = isSourceInlineDiff ? "Undo" : "Deny";

    if (isSourceInlineDiff) {
      var viewDiffBtn = document.createElement("button");
      viewDiffBtn.type = "button";
      viewDiffBtn.className = "btn btn-ghost btn-sm";
      viewDiffBtn.textContent = "View Diff";
      viewDiffBtn.addEventListener("click", function () {
        var entry = pendingSourceApprovals.get(aid);
        if (entry && typeof UI.openPendingApprovalDiff === "function") {
          UI.openPendingApprovalDiff(entry);
        }
      });
      btnRow.appendChild(viewDiffBtn);
    }

    btnRow.appendChild(approveBtn);
    if (whitelistBtn) btnRow.appendChild(whitelistBtn);
    btnRow.appendChild(denyBtn);
    btnRow.appendChild(fbBtn);
    card.appendChild(btnRow);
    wrap.appendChild(card);

    var decided = false;
    function sendDecision(decision, feedbackText, opts) {
      if (decided) return;
      decided = true;
      var useWhitelist = Boolean(opts && opts.whitelist);
      if (aid && pendingSourceApprovals.has(aid)) {
        pendingSourceApprovals.delete(aid);
        renderCopilotReviewTray();
      }
      if (isSourceInlineDiff && typeof UI.clearPendingApprovalDiff === "function") {
        UI.clearPendingApprovalDiff(aid);
      }
      if (ctx && typeof ctx.onDecisionSent === "function") {
        ctx.onDecisionSent(aid);
      }
      approveBtn.disabled = true;
      if (whitelistBtn) whitelistBtn.disabled = true;
      fbBtn.disabled = true;
      denyBtn.disabled = true;
      fbInput.disabled = true;
      var body = new FormData();
      body.append("decision", decision);
      if (feedbackText) body.append("feedback", feedbackText);
      if (useWhitelist) body.append("whitelist", "1");
      fetch(mountPath + "/chat/tool-approval/" + encodeURIComponent(aid), {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
        body: body,
      }).then(function (resp) {
        return resp.ok ? resp.json().catch(function () { return {}; }) : {};
      }).then(function (resJson) {
        var badge = document.createElement("span");
        badge.className =
          "badge " +
          (decision === "approve"
            ? "badge-healthy"
            : (decision === "feedback" ? "badge-waking" : "badge-sleeping"));
        badge.textContent =
          decision === "approve"
            ? (resJson && resJson.whitelisted_pattern
                ? "Approved & Whitelisted"
                : (isSourceInlineDiff ? "Kept" : "Approved"))
            : (decision === "feedback" ? "Feedback sent" : (isSourceInlineDiff ? "Undone" : "Denied"));
        btnRow.innerHTML = "";
        btnRow.appendChild(badge);
        if (decision === "feedback" && feedbackText) {
          var note = document.createElement("span");
          note.className = "chat-approval-feedback-note";
          note.textContent = feedbackText;
          btnRow.appendChild(note);
        }
        fbWrap.remove();
      });
    }

    if (isSourceInlineDiff && aid) {
      var approvalEntry = {
        approvalId: aid,
        notebookId: String(payload.notebook_id || ""),
        sourceId: String(payload.source_id || ""),
        sourceTitle: sourceTitle,
        originalContent: String(payload.original_content || ""),
        proposedContent: String(payload.proposed_content || ""),
        additions: additions,
        deletions: deletions,
        onDecision: function (keep) {
          sendDecision(keep ? "approve" : "deny", "");
        },
      };
      pendingSourceApprovals.set(aid, approvalEntry);
      renderCopilotReviewTray();
      if (typeof UI.openPendingApprovalDiff === "function") {
        UI.openPendingApprovalDiff(approvalEntry);
      }
    }

    if (aid && ctx && typeof ctx.onPendingApproval === "function") {
      ctx.onPendingApproval(aid, function (txt) {
        sendDecision("feedback", txt);
      });
    }

    approveBtn.addEventListener("click", function () {
      sendDecision("approve", "");
    });
    if (whitelistBtn) {
      whitelistBtn.addEventListener("click", function () {
        sendDecision("approve", "", { whitelist: true });
      });
    }
    fbBtn.addEventListener("click", function () {
      var txt = (fbInput.value || "").trim();
      if (!txt) {
        fbInput.focus();
        return;
      }
      sendDecision("feedback", txt);
    });
    fbInput.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        fbBtn.click();
      }
    });
    denyBtn.addEventListener("click", function () {
      sendDecision("deny", "");
    });
  }

  function appendMetrics(assistantTurn, text) {
    if (!assistantTurn || !text) return;
    var wrap = assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement);
    if (!wrap) return;
    var el = wrap.querySelector(".chat-turn-metrics");
    if (!el) {
      el = document.createElement("div");
      el.className = "chat-turn-metrics";
    }
    el.textContent = text;
    wrap.appendChild(el);
  }

  function markSegmentBreak(assistantTurn) {
    if (!assistantTurn) return;
    if ((assistantTurn.thinkingCount || 0) > 0) assistantTurn.needNewThinking = true;
    if (assistantTurn.prose && (assistantTurn.prose.dataset.rawText || "").length > 0) {
      assistantTurn.needNewProse = true;
    }
  }

  UI.createThinkingBlock = createThinkingBlock;
  UI.createProseBlock = createProseBlock;
  UI.appendReasoning = appendReasoning;
  UI.appendContent = appendContent;
  UI.renderApprovalCard = renderApprovalCard;
  UI.appendMetrics = appendMetrics;
  UI.markSegmentBreak = markSegmentBreak;
})();
