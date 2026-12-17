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

  function renderApprovalCard(assistantTurn, payload, ctx) {
    var wrap = assistantTurn && (assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement));
    if (!wrap || !payload) return;
    var mountPath = (ctx && ctx.mountPath) || "/ui";
    var aid = String(payload.approval_id || "");
    if (aid) {
      var existing = wrap.querySelector('.chat-approval-card[data-approval-id="' + aid + '"]');
      if (existing) existing.remove();
    }
    var card = document.createElement("div");
    card.className = "chat-approval-card";
    if (aid) card.setAttribute("data-approval-id", aid);
    var title = document.createElement("div");
    title.className = "chat-approval-title";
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
          ? "Approved"
          : (statusVal === "feedback" ? "Feedback sent" : "Denied");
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
    fbInput.placeholder = "Ask a question or request changes before approving…";
    fbInput.setAttribute("aria-label", "Revision feedback for tool approval");
    fbWrap.appendChild(fbInput);
    card.appendChild(fbWrap);

    var approveBtn = document.createElement("button");
    approveBtn.type = "button";
    approveBtn.className = "btn btn-primary btn-sm";
    approveBtn.textContent = "Approve";
    var fbBtn = document.createElement("button");
    fbBtn.type = "button";
    fbBtn.className = "btn btn-secondary btn-sm";
    fbBtn.textContent = "Send Feedback";
    var denyBtn = document.createElement("button");
    denyBtn.type = "button";
    denyBtn.className = "btn btn-danger btn-sm";
    denyBtn.textContent = "Deny";
    btnRow.appendChild(approveBtn);
    btnRow.appendChild(fbBtn);
    btnRow.appendChild(denyBtn);
    card.appendChild(btnRow);
    wrap.appendChild(card);

    function sendDecision(decision, feedbackText) {
      if (ctx && typeof ctx.onDecisionSent === "function") {
        ctx.onDecisionSent(aid);
      }
      approveBtn.disabled = true;
      fbBtn.disabled = true;
      denyBtn.disabled = true;
      fbInput.disabled = true;
      var body = new FormData();
      body.append("decision", decision);
      if (feedbackText) body.append("feedback", feedbackText);
      fetch(mountPath + "/chat/tool-approval/" + encodeURIComponent(aid), {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
        body: body,
      }).then(function () {
        var badge = document.createElement("span");
        badge.className =
          "badge " +
          (decision === "approve"
            ? "badge-healthy"
            : (decision === "feedback" ? "badge-waking" : "badge-sleeping"));
        badge.textContent =
          decision === "approve"
            ? "Approved"
            : (decision === "feedback" ? "Feedback sent" : "Denied");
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

    if (aid && ctx && typeof ctx.onPendingApproval === "function") {
      ctx.onPendingApproval(aid, function (txt) {
        sendDecision("feedback", txt);
      });
    }

    approveBtn.addEventListener("click", function () {
      sendDecision("approve", "");
    });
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
