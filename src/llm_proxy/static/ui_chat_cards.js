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
    if (!tray) {
      window.dispatchEvent(new CustomEvent("llm-proxy:workspace-review-updated"));
      return;
    }
    var entries = Array.from(pendingSourceApprovals.values());
    if (!entries.length) {
      tray.hidden = true;
      window.dispatchEvent(new CustomEvent("llm-proxy:workspace-review-updated"));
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
      var showPerRowActions = entries.length > 1;
      entries.forEach(function (item) {
        var row = document.createElement("div");
        row.className = "copilot-review-tray-row";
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
          if (item.filePath && typeof UI.openWorkspaceReviewDiff === "function") {
            UI.openWorkspaceReviewDiff(item);
          } else if (typeof UI.openPendingApprovalDiff === "function") {
            UI.openPendingApprovalDiff(item);
          }
        });
        row.appendChild(btn);
        if (showPerRowActions && typeof item.onDecision === "function") {
          var rowActions = document.createElement("span");
          rowActions.className = "copilot-review-row-actions";
          var rowKeep = document.createElement("button");
          rowKeep.type = "button";
          rowKeep.className = "btn btn-primary btn-xs copilot-keep-btn";
          rowKeep.textContent = "✓";
          rowKeep.title = "Keep " + (item.sourceTitle || "file");
          rowKeep.setAttribute("aria-label", "Keep " + (item.sourceTitle || "file"));
          rowKeep.addEventListener("click", function () {
            item.onDecision(true);
          });
          var rowUndo = document.createElement("button");
          rowUndo.type = "button";
          rowUndo.className = "btn btn-secondary btn-xs copilot-undo-btn";
          rowUndo.textContent = "↩";
          rowUndo.title = "Undo " + (item.sourceTitle || "file");
          rowUndo.setAttribute("aria-label", "Undo " + (item.sourceTitle || "file"));
          rowUndo.addEventListener("click", function () {
            item.onDecision(false);
          });
          rowActions.appendChild(rowKeep);
          rowActions.appendChild(rowUndo);
          row.appendChild(rowActions);
        }
        filesList.appendChild(row);
      });
    }
    window.dispatchEvent(new CustomEvent("llm-proxy:workspace-review-updated"));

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
    var rawCmdText = "";
    if (isRunCommand) {
      if (payload.command) {
        rawCmdText = String(payload.command).trim();
      } else if (payload.arguments && payload.arguments.command) {
        rawCmdText = String(payload.arguments.command).trim();
      } else if (payload.preview) {
        rawCmdText = String(payload.preview).replace(/^\[Bosgame Gate:[^\n]*\]\n?/, "").trim();
      }
    }
    var SUBCOMMAND_CLIS = {
      uv: true,
      git: true,
      docker: true,
      npm: true,
      npx: true,
      pnpm: true,
      yarn: true,
      pip: true,
      pip3: true,
      poetry: true,
      cargo: true,
      go: true,
      ruff: true,
      kubectl: true,
      helm: true,
      systemctl: true,
      apt: true,
      "apt-get": true,
      brew: true,
      conda: true,
      mamba: true,
      python: true,
      python3: true
    };
    function splitAndChainSegments(cmdText) {
      var parts = [];
      var buf = "";
      var inSingle = false;
      var inDouble = false;
      var escaped = false;
      for (var i = 0; i < cmdText.length; i += 1) {
        var ch = cmdText[i];
        if (escaped) {
          buf += ch;
          escaped = false;
          continue;
        }
        if (ch === "\\" && !inSingle) {
          buf += ch;
          escaped = true;
          continue;
        }
        if (ch === "'" && !inDouble) {
          inSingle = !inSingle;
          buf += ch;
          continue;
        }
        if (ch === '"' && !inSingle) {
          inDouble = !inDouble;
          buf += ch;
          continue;
        }
        if (!inSingle && !inDouble) {
          if (cmdText.slice(i, i + 2) === "&&") {
            var seg = buf.trim();
            if (!seg) return [];
            parts.push(seg);
            buf = "";
            i += 1;
            continue;
          }
          if (ch === ";" || ch === "|" || ch === ">" || ch === "<" || ch === "`" || cmdText.slice(i, i + 2) === "$(") {
            return [];
          }
        }
        buf += ch;
      }
      if (inSingle || inDouble) return [];
      var tail = buf.trim();
      if (!tail) return [];
      parts.push(tail);
      return parts;
    }
    function tokenizeCommandHead(segment) {
      var tokens = [];
      var cur = "";
      var inSingle = false;
      var inDouble = false;
      var escaped = false;
      for (var i = 0; i < segment.length; i += 1) {
        var ch = segment[i];
        if (escaped) {
          cur += ch;
          escaped = false;
          continue;
        }
        if (ch === "\\" && !inSingle) {
          cur += ch;
          escaped = true;
          continue;
        }
        if (ch === "'" && !inDouble) {
          inSingle = !inSingle;
          cur += ch;
          continue;
        }
        if (ch === '"' && !inSingle) {
          inDouble = !inDouble;
          cur += ch;
          continue;
        }
        if (!inSingle && !inDouble && /\s/.test(ch)) {
          if (cur) {
            tokens.push(cur);
            cur = "";
            if (tokens.length >= 3) break;
          }
          continue;
        }
        cur += ch;
      }
      if (cur && tokens.length < 3) tokens.push(cur);
      return tokens;
    }
    function extractBaseWhitelistPatterns(cmdText) {
      if (!cmdText) return [];
      var segments = splitAndChainSegments(cmdText);
      if (!segments.length) return [];
      var patterns = [];
      var seen = {};
      for (var i = 0; i < segments.length; i += 1) {
        var tokens = tokenizeCommandHead(segments[i]);
        if (!tokens.length || !/^[A-Za-z0-9_./-]+$/.test(tokens[0])) {
          return [];
        }
        var pat = "";
        var exeName = tokens[0].split("/").pop().toLowerCase();
        if (
          SUBCOMMAND_CLIS[exeName] &&
          tokens.length >= 2 &&
          /^[a-z][a-z0-9_-]*$/.test(tokens[1])
        ) {
          pat = tokens.length >= 3
            ? (tokens[0] + " " + tokens[1] + " *")
            : (tokens[0] + " " + tokens[1]);
        } else if (tokens.length >= 2) {
          pat = tokens[0] + " *";
        } else {
          pat = tokens[0];
        }
        if (!seen[pat]) {
          seen[pat] = true;
          patterns.push(pat);
        }
      }
      return patterns;
    }
    var basePatterns = extractBaseWhitelistPatterns(rawCmdText);
    var hasBaseWildcardBtn = basePatterns.length > 0 && !(basePatterns.length === 1 && basePatterns[0] === rawCmdText);
    var approveBtn = document.createElement("button");
    approveBtn.type = "button";
    approveBtn.className = "btn btn-primary btn-sm";
    approveBtn.textContent = isSourceInlineDiff ? "Keep" : "Approve";
    var whitelistBtn = null;
    var alwaysAllowCmdBtn = null;
    if (isRunCommand) {
      whitelistBtn = document.createElement("button");
      whitelistBtn.type = "button";
      whitelistBtn.className = "btn btn-secondary btn-sm";
      whitelistBtn.textContent = hasBaseWildcardBtn ? "Always Allow Exact" : "Always Allow";
      whitelistBtn.title = rawCmdText ? ("Always allow exact command: " + rawCmdText) : "Always allow exact command";
      if (hasBaseWildcardBtn) {
        alwaysAllowCmdBtn = document.createElement("button");
        alwaysAllowCmdBtn.type = "button";
        alwaysAllowCmdBtn.className = "btn btn-secondary btn-sm";
        if (basePatterns.length === 1) {
          alwaysAllowCmdBtn.textContent = 'Always Allow "' + basePatterns[0] + '"';
          alwaysAllowCmdBtn.title = 'Always allow commands matching "' + basePatterns[0] + '"';
        } else if (basePatterns.length <= 3) {
          alwaysAllowCmdBtn.textContent = "Always Allow: " + basePatterns.join(", ");
          alwaysAllowCmdBtn.title = "Always allow base commands: " + basePatterns.join(", ");
        } else {
          alwaysAllowCmdBtn.textContent = "Always Allow " + basePatterns.length + " Base Commands";
          alwaysAllowCmdBtn.title = "Always allow base commands: " + basePatterns.join(", ");
        }
      }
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
    if (alwaysAllowCmdBtn) btnRow.appendChild(alwaysAllowCmdBtn);
    btnRow.appendChild(denyBtn);
    btnRow.appendChild(fbBtn);
    card.appendChild(btnRow);
    wrap.appendChild(card);

    var decided = false;
    function sendDecision(decision, feedbackText, opts) {
      if (decided) return;
      decided = true;
      var useWhitelist = Boolean(opts && opts.whitelist);
      var whitelistPattern = opts && opts.whitelistPattern ? String(opts.whitelistPattern) : "";
      var whitelistPatterns = opts && Array.isArray(opts.whitelistPatterns) ? opts.whitelistPatterns : null;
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
      if (alwaysAllowCmdBtn) alwaysAllowCmdBtn.disabled = true;
      fbBtn.disabled = true;
      denyBtn.disabled = true;
      fbInput.disabled = true;
      var body = new FormData();
      body.append("decision", decision);
      if (feedbackText) body.append("feedback", feedbackText);
      if (useWhitelist) {
        body.append("whitelist", "1");
        body.append("always_allow", "1");
      }
      if (whitelistPattern) body.append("whitelist_pattern", whitelistPattern);
      if (whitelistPatterns && whitelistPatterns.length) {
        body.append("whitelist_patterns", JSON.stringify(whitelistPatterns));
      }
      fetch(mountPath + "/chat/tool-approval/" + encodeURIComponent(aid), {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
        body: body,
      }).then(function (resp) {
        return resp.ok ? resp.json().catch(function () { return {}; }) : {};
      }).then(function (resJson) {
        if (resJson && resJson.whitelisted_pattern) {
          window.dispatchEvent(new CustomEvent("llm-proxy:workspace-whitelist-changed", {
            detail: { pattern: resJson.whitelisted_pattern }
          }));
        }
        var badge = document.createElement("span");
        badge.className =
          "badge " +
          (decision === "approve"
            ? "badge-healthy"
            : (decision === "feedback" ? "badge-waking" : "badge-sleeping"));
        badge.textContent =
          decision === "approve"
            ? (resJson && resJson.whitelisted_pattern
                ? "Always Allowed (" + resJson.whitelisted_pattern + ")"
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
    if (alwaysAllowCmdBtn) {
      alwaysAllowCmdBtn.addEventListener("click", function () {
        if (basePatterns.length === 1) {
          sendDecision("approve", "", { whitelist: true, whitelistPattern: basePatterns[0] });
        } else if (basePatterns.length > 1) {
          sendDecision("approve", "", { whitelist: true, whitelistPatterns: basePatterns });
        }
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

  function renderCopilotReviewCard(assistantTurn, payload, ctx) {
    if (!assistantTurn || !payload) return;
    var wrap = assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement);
    if (!wrap) return;
    var reviewId = String(payload.review_id || "");
    var workspaceId = Number(payload.workspace_id || 0);
    var files = Array.isArray(payload.files) ? payload.files : [];
    if (!files.length) return;
    if (reviewId) {
      var existing = wrap.querySelector('[data-review-id="' + reviewId.replace(/"/g, "") + '"]');
      if (existing && !(ctx && ctx.replaceEl === existing)) return;
    }

    var mount = (ctx && ctx.mountPath ? String(ctx.mountPath) : "/ui").replace(/\/$/, "");
    var card = document.createElement("details");
    card.className = "copilot-review-summary-card";
    if (reviewId) card.dataset.reviewId = reviewId;

    var summaryEl = document.createElement("summary");
    summaryEl.className = "copilot-review-summary-header";
    var titleSpan = document.createElement("span");
    titleSpan.textContent = "Edited " + files.length + (files.length === 1 ? " file" : " files");
    var summaryMeta = document.createElement("span");
    summaryMeta.className = "copilot-review-summary-meta";
    var totalAdd = 0;
    var totalDel = 0;
    files.forEach(function (f) {
      totalAdd += Number(f.additions || 0);
      totalDel += Number(f.deletions || 0);
    });
    var totAddSpan = document.createElement("span");
    totAddSpan.className = "copilot-diff-add";
    totAddSpan.textContent = "+" + totalAdd;
    var totDelSpan = document.createElement("span");
    totDelSpan.className = "copilot-diff-del";
    totDelSpan.textContent = "-" + totalDel;
    var overallBadge = document.createElement("span");
    overallBadge.className = "badge badge-waking";
    summaryMeta.appendChild(totAddSpan);
    summaryMeta.appendChild(totDelSpan);
    summaryMeta.appendChild(overallBadge);
    summaryEl.appendChild(titleSpan);
    summaryEl.appendChild(summaryMeta);
    card.appendChild(summaryEl);

    var filesContainer = document.createElement("div");
    filesContainer.className = "copilot-review-card-files";
    card.appendChild(filesContainer);

    var rowMap = new Map();

    function refreshSummaryBadge() {
      var pending = 0;
      var kept = 0;
      var undone = 0;
      files.forEach(function (f) {
        if (f.status === "kept") kept += 1;
        else if (f.status === "undone") undone += 1;
        else pending += 1;
      });
      if (pending > 0) {
        overallBadge.className = "badge badge-waking";
        overallBadge.textContent = "Pending";
      } else if (undone === files.length) {
        overallBadge.className = "badge badge-sleeping";
        overallBadge.textContent = "Undone";
      } else if (kept === files.length) {
        overallBadge.className = "badge badge-healthy";
        overallBadge.textContent = "Kept";
      } else {
        overallBadge.className = "badge badge-healthy";
        overallBadge.textContent = kept + " Kept";
      }
    }

    function updateRowStatus(fileEntry) {
      var rowInfo = rowMap.get(fileEntry.path);
      if (!rowInfo) return;
      rowInfo.statusWrap.textContent = "";
      if (fileEntry.status === "kept") {
        var keptBadge = document.createElement("span");
        keptBadge.className = "badge badge-healthy";
        keptBadge.textContent = "Kept";
        rowInfo.statusWrap.appendChild(keptBadge);
      } else if (fileEntry.status === "undone") {
        var undoneBadge = document.createElement("span");
        undoneBadge.className = "badge badge-sleeping";
        undoneBadge.textContent = "Undone";
        rowInfo.statusWrap.appendChild(undoneBadge);
      } else {
        var pendBadge = document.createElement("span");
        pendBadge.className = "badge badge-waking";
        pendBadge.textContent = "Pending";
        rowInfo.statusWrap.appendChild(pendBadge);
      }
      if (fileEntry.status === "kept" || fileEntry.status === "undone") {
        var trayKey = "review:" + reviewId + ":" + fileEntry.path;
        pendingSourceApprovals.delete(trayKey);
      }
    }

    async function applyDecision(filePath, action) {
      if (!workspaceId || !reviewId) return;
      var targetFiles = filePath
        ? files.filter(function (f) { return f.path === filePath; })
        : files.filter(function (f) { return !f.status || f.status === "pending"; });
      if (!targetFiles.length) return;

      try {
        var resp = await fetch(
          mount + "/api/workspaces/" + encodeURIComponent(String(workspaceId)) +
          "/review/" + encodeURIComponent(reviewId) + "/" + encodeURIComponent(action),
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-Requested-With": "fetch"
            },
            body: JSON.stringify(filePath ? { path: filePath } : {})
          }
        );
        if (!resp.ok) return;
        var nextStatus = action === "keep" ? "kept" : "undone";
        targetFiles.forEach(function (f) {
          f.status = nextStatus;
          updateRowStatus(f);
        });
        refreshSummaryBadge();
        renderCopilotReviewTray();
        if (typeof UI.closeWorkspaceReviewDiff === "function") {
          UI.closeWorkspaceReviewDiff(reviewId, filePath);
        }
        var nextPending = null;
        pendingSourceApprovals.forEach(function (entry) {
          if (!nextPending && entry.filePath) nextPending = entry;
        });
        if (nextPending && typeof UI.openWorkspaceReviewDiff === "function") {
          UI.openWorkspaceReviewDiff(nextPending);
        }
        window.dispatchEvent(new CustomEvent("llm-proxy:workspace-files-changed", {
          detail: { workspaceId: workspaceId, path: filePath || "", action: action }
        }));
      } catch (_err) {
        // Leave pending if network failed.
      }
    }

    files.forEach(function (fileEntry) {
      var row = document.createElement("div");
      row.className = "copilot-review-card-file-row";

      var fileBtn = document.createElement("button");
      fileBtn.type = "button";
      fileBtn.className = "copilot-review-file-btn";
      var pathSpan = document.createElement("span");
      pathSpan.className = "copilot-review-file-name";
      pathSpan.textContent = fileEntry.path || "file";
      var statsSpan = document.createElement("span");
      statsSpan.className = "copilot-review-file-stats";
      var addSpan = document.createElement("span");
      addSpan.className = "copilot-diff-add";
      addSpan.textContent = "+" + Number(fileEntry.additions || 0);
      var delSpan = document.createElement("span");
      delSpan.className = "copilot-diff-del";
      delSpan.textContent = "-" + Number(fileEntry.deletions || 0);
      statsSpan.appendChild(addSpan);
      statsSpan.appendChild(document.createTextNode(" "));
      statsSpan.appendChild(delSpan);
      fileBtn.appendChild(pathSpan);
      fileBtn.appendChild(statsSpan);

      var trayEntry = {
        approvalId: "review:" + reviewId + ":" + (fileEntry.path || ""),
        reviewId: reviewId,
        workspaceId: workspaceId,
        filePath: fileEntry.path || "",
        sourceTitle: fileEntry.path || "file",
        additions: Number(fileEntry.additions || 0),
        deletions: Number(fileEntry.deletions || 0),
        originalContent: String(fileEntry.original_content || ""),
        proposedContent: String(fileEntry.proposed_content || ""),
        existed: Boolean(fileEntry.existed),
        onDecision: function (isKeep) {
          return applyDecision(fileEntry.path, isKeep ? "keep" : "undo");
        }
      };

      fileBtn.addEventListener("click", function () {
        if (typeof UI.openWorkspaceReviewDiff === "function") {
          UI.openWorkspaceReviewDiff(trayEntry);
        }
      });

      var statusWrap = document.createElement("span");
      statusWrap.className = "copilot-review-row-status";
      row.appendChild(fileBtn);
      row.appendChild(statusWrap);
      filesContainer.appendChild(row);
      rowMap.set(fileEntry.path, { row: row, statusWrap: statusWrap });

      updateRowStatus(fileEntry);
      if (fileEntry.status !== "kept" && fileEntry.status !== "undone") {
        pendingSourceApprovals.set(trayEntry.approvalId, trayEntry);
      }
    });

    refreshSummaryBadge();
    renderCopilotReviewTray();
    var firstPending = null;
    files.forEach(function (f) {
      if (!firstPending && (!f.status || f.status === "pending")) {
        firstPending = pendingSourceApprovals.get("review:" + reviewId + ":" + (f.path || "")) || null;
      }
    });
    if (firstPending && typeof UI.openWorkspaceReviewDiff === "function") {
      UI.openWorkspaceReviewDiff(firstPending);
    }
    if (ctx && ctx.replaceEl && ctx.replaceEl.parentElement === wrap) {
      wrap.replaceChild(card, ctx.replaceEl);
    } else {
      wrap.appendChild(card);
    }
    if (ctx && typeof ctx.onAfterDomUpdate === "function") {
      ctx.onAfterDomUpdate();
    }
  }

  function hydrateWorkspaceReviewCards(mountPath) {
    var cards = document.querySelectorAll("[data-review-payload]");
    if (!cards.length) return;
    cards.forEach(function (card) {
      var raw = card.dataset.reviewPayload || "";
      if (!raw || !card.parentElement) return;
      try {
        var payload = JSON.parse(raw);
        card.removeAttribute("data-review-payload");
        renderCopilotReviewCard(
          { wrap: card.parentElement },
          payload,
          { mountPath: mountPath || "/ui", replaceEl: card }
        );
      } catch (_err) {
        // Ignore malformed serialized review payloads.
      }
    });
  }

  function getPendingWorkspaceDiff(filePath) {
    if (!filePath) return null;
    var match = null;
    pendingSourceApprovals.forEach(function (entry) {
      if (entry && entry.filePath === filePath) {
        match = entry;
      }
    });
    return match;
  }

  function clearWorkspaceReviewTray() {
    pendingSourceApprovals.clear();
    renderCopilotReviewTray();
  }

  function renderCheckpointCard(assistantTurn, payload, ctx) {
    var wrap = assistantTurn && (assistantTurn.wrap || (assistantTurn.prose && assistantTurn.prose.parentElement));
    if (!wrap || !payload) return;
    var cpRef = String(payload.ref || "");
    var wsId = payload.workspace_id;
    if (cpRef) {
      var existing = wrap.querySelector('.chat-checkpoint-row[data-checkpoint-ref="' + cpRef.replace(/"/g, "") + '"]');
      if (existing) existing.remove();
    }
    var row = document.createElement("div");
    row.className = "chat-checkpoint-row";
    if (cpRef) row.setAttribute("data-checkpoint-ref", cpRef);
    if (wsId !== undefined && wsId !== null) row.setAttribute("data-workspace-id", String(wsId));

    var label = document.createElement("span");
    label.className = "chat-checkpoint-label";
    label.textContent = "Checkpoint saved";
    row.appendChild(label);

    if (cpRef && wsId !== undefined && wsId !== null && wsId !== "") {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-ghost btn-xs copilot-checkpoint-restore-btn";
      btn.setAttribute("data-checkpoint-ref", cpRef);
      btn.setAttribute("data-workspace-id", String(wsId));
      btn.textContent = "Restore Checkpoint";
      row.appendChild(btn);
    }

    wrap.appendChild(row);
    if (ctx && typeof ctx.onAfterDomUpdate === "function") {
      ctx.onAfterDomUpdate();
    }
  }

  document.addEventListener("click", async function (evt) {
    var target = evt.target;
    if (!(target instanceof Element)) return;
    var btn = target.closest(".copilot-checkpoint-restore-btn");
    if (!btn || btn.disabled) return;
    var ref = btn.getAttribute("data-checkpoint-ref") || "";
    var wid = btn.getAttribute("data-workspace-id") || "";
    if (!ref || !wid) return;

    var baseMount = ((document.body && document.body.dataset.mountPath) || "/ui").replace(/\/$/, "");
    btn.disabled = true;
    var prevText = btn.textContent;
    btn.textContent = "Restoring…";
    try {
      var resp = await fetch(
        baseMount + "/api/workspaces/" + encodeURIComponent(wid) + "/checkpoints/restore",
        {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
          body: JSON.stringify({ ref: ref }),
        }
      );
      if (!resp.ok) {
        btn.disabled = false;
        btn.textContent = prevText || "Restore Checkpoint";
        return;
      }
      var row = btn.closest(".chat-checkpoint-row");
      var badge = document.createElement("span");
      badge.className = "badge badge-healthy";
      badge.textContent = "Restored";
      btn.replaceWith(badge);
      if (row) row.classList.add("is-restored");
      window.dispatchEvent(new CustomEvent("llm-proxy:workspace-files-changed"));
    } catch (_err) {
      btn.disabled = false;
      btn.textContent = prevText || "Restore Checkpoint";
    }
  });

  UI.createThinkingBlock = createThinkingBlock;
  UI.createProseBlock = createProseBlock;
  UI.appendReasoning = appendReasoning;
  UI.appendContent = appendContent;
  UI.renderApprovalCard = renderApprovalCard;
  UI.renderCopilotReviewCard = renderCopilotReviewCard;
  UI.renderCheckpointCard = renderCheckpointCard;
  UI.hydrateWorkspaceReviewCards = hydrateWorkspaceReviewCards;
  UI.getPendingWorkspaceDiff = getPendingWorkspaceDiff;
  UI.clearWorkspaceReviewTray = clearWorkspaceReviewTray;
  UI.appendMetrics = appendMetrics;
  UI.markSegmentBreak = markSegmentBreak;
})();
