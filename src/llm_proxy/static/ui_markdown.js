/**
 * Markdown rendering, clipboard helpers, SVG icons, and lightweight code editor highlighting.
 */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatInlineMd(escapedLine) {
    var segs = escapedLine.split(/(`[^`\n]+`)/g);
    var res = "";
    for (var k = 0; k < segs.length; k++) {
      if (k % 2 === 1) {
        res += "<code>" + segs[k].slice(1, -1) + "</code>";
      } else {
        res += segs[k]
          .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
          .replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
      }
    }
    return res;
  }

  function renderMarkdownLite(raw) {
    var parts = String(raw || "").split(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g);
    var out = "";
    for (var i = 0; i < parts.length; i += 3) {
      var escaped = escapeHtml(parts[i] || "");
      if (escaped) {
        var lines = escaped.split("\n");
        var htmlParts = [];
        var inUl = false;
        var inOl = false;
        var closeLists = function () {
          if (inUl) { htmlParts.push("</ul>"); inUl = false; }
          if (inOl) { htmlParts.push("</ol>"); inOl = false; }
        };
        for (var li = 0; li < lines.length; li++) {
          var line = lines[li];
          var hMatch = line.match(/^(#{1,3})\s+(.*)$/);
          var bqMatch = line.match(/^&gt;\s?(.*)$/);
          var ulMatch = line.match(/^[-*]\s+(.*)$/);
          var olMatch = line.match(/^\d+\.\s+(.*)$/);
          if (hMatch) {
            closeLists();
            var lvl = hMatch[1].length + 2;
            htmlParts.push("<h" + lvl + ">" + formatInlineMd(hMatch[2]) + "</h" + lvl + ">");
          } else if (bqMatch) {
            closeLists();
            htmlParts.push("<blockquote>" + formatInlineMd(bqMatch[1]) + "</blockquote>");
          } else if (ulMatch) {
            if (inOl) { htmlParts.push("</ol>"); inOl = false; }
            if (!inUl) { htmlParts.push("<ul>"); inUl = true; }
            htmlParts.push("<li>" + formatInlineMd(ulMatch[1]) + "</li>");
          } else if (olMatch) {
            if (inUl) { htmlParts.push("</ul>"); inUl = false; }
            if (!inOl) { htmlParts.push("<ol>"); inOl = true; }
            htmlParts.push("<li>" + formatInlineMd(olMatch[1]) + "</li>");
          } else {
            closeLists();
            if (line.trim() === "") {
              if (li < lines.length - 1) htmlParts.push("<br>");
            } else {
              htmlParts.push(formatInlineMd(line) + (li < lines.length - 1 ? "<br>" : ""));
            }
          }
        }
        closeLists();
        out += htmlParts.join("");
      }
      if (i + 2 < parts.length) {
        var lang = escapeHtml((parts[i + 1] || "").trim());
        var code = escapeHtml(parts[i + 2] || "");
        out +=
          '<div class="chat-code-wrap">' +
          '<div class="chat-code-header">' +
          "<span>" + (lang || "code") + "</span>" +
          '<button type="button" class="chat-code-copy" data-copy-code>Copy</button>' +
          "</div>" +
          '<pre class="chat-code"><code>' + code + "</code></pre>" +
          "</div>";
      }
    }
    return out;
  }

  function fallbackCopy(txt, onDone) {
    var ta = document.createElement("textarea");
    ta.value = txt;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      if (document.execCommand("copy")) onDone();
    } catch (err) {
      // Ignore clipboard errors.
    } finally {
      document.body.removeChild(ta);
    }
  }

  function copyText(txt, btn) {
    if (!txt) return;
    function markCopied() {
      if (!btn) return;
      btn.textContent = "Copied";
      setTimeout(function () { btn.textContent = "Copy"; }, 1200);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(markCopied).catch(function () {
        fallbackCopy(txt, markCopied);
      });
    } else {
      fallbackCopy(txt, markCopied);
    }
  }

  function createSvgIcon(pathMarkup) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", "13");
    svg.setAttribute("height", "13");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    svg.innerHTML = pathMarkup;
    return svg;
  }

  function highlightCodeLine(line, inFence) {
    var escaped = escapeHtml(line);
    if (!inFence) {
      if (/^\s*#{1,6}\s+/.test(line)) {
        return '<span class="tok-heading">' + escaped + "</span>";
      }
      if (/^\s*&gt;\s?/.test(escaped)) {
        return '<span class="tok-comment">' + escaped + "</span>";
      }
      if (/^\s*([*\-+]|\d+\.)\s+/.test(line)) {
        escaped = escaped.replace(
          /^(\s*(?:[*\-+]|\d+\.)\s+)/,
          '<span class="tok-keyword">$1</span>'
        );
      }
      escaped = escaped.replace(/(`[^`]+`)/g, '<span class="tok-string">$1</span>');
      escaped = escaped.replace(/(\*\*[^*]+\*\*)/g, '<span class="tok-bold">$1</span>');
      return escaped;
    }
    if (/^\s*(#|\/\/)/.test(line)) {
      return '<span class="tok-comment">' + escaped + "</span>";
    }
    var tokenRe =
      /(&quot;(?:\\.|[^&])*?&quot;|&#39;(?:\\.|[^&#])*?&#39;|'(?:\\.|[^'])*'|`[^`]*`|\b(?:async|await|class|const|def|elif|else|except|export|finally|for|from|function|if|import|in|let|not|or|and|pass|raise|return|try|var|while|with|yield|SELECT|FROM|WHERE|INSERT|UPDATE|DELETE|CREATE|TABLE)\b|\b(?:true|false|null|None|True|False|\d+(?:\.\d+)?)\b)/g;
    return escaped.replace(tokenRe, function (m) {
      if (m.charAt(0) === "'" || m.charAt(0) === "`" || m.indexOf("&quot;") === 0) {
        return '<span class="tok-string">' + m + "</span>";
      }
      if (/^(true|false|null|None|True|False|\d)/.test(m)) {
        return '<span class="tok-number">' + m + "</span>";
      }
      return '<span class="tok-keyword">' + m + "</span>";
    });
  }

  function highlightCode(text) {
    var lines = String(text || "").split("\n");
    var inFence = false;
    var out = [];
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      if (/^\s*(```|~~~)/.test(line)) {
        inFence = !inFence;
        out.push('<span class="tok-fence">' + escapeHtml(line) + "</span>");
      } else {
        out.push(highlightCodeLine(line, inFence));
      }
    }
    var html = out.join("\n");
    if (text && text.slice(-1) === "\n") html += " ";
    return html;
  }

  function initCodeEditors() {
    document.querySelectorAll("textarea[data-code-editor]").forEach(function (ta) {
      if (!(ta instanceof HTMLTextAreaElement) || ta.dataset.editorInit === "1") return;
      ta.dataset.editorInit = "1";
      var wrap = ta.closest(".code-editor-wrap");
      var gutter = wrap ? wrap.querySelector(".code-editor-gutter") : null;
      var highlightCodeEl = wrap ? wrap.querySelector(".code-editor-highlight code") : null;
      var highlightPre = wrap ? wrap.querySelector(".code-editor-highlight") : null;
      var stats = wrap ? wrap.querySelector("[data-editor-stats]") : null;

      function syncEditor() {
        var val = ta.value || "";
        var lineCount = val ? val.split("\n").length : 1;
        if (gutter) {
          var nums = [];
          for (var i = 1; i <= lineCount; i++) nums.push(String(i));
          gutter.textContent = nums.join("\n");
          gutter.scrollTop = ta.scrollTop;
        }
        if (highlightCodeEl) {
          highlightCodeEl.innerHTML = highlightCode(val);
        }
        if (highlightPre) {
          highlightPre.scrollTop = ta.scrollTop;
          highlightPre.scrollLeft = ta.scrollLeft;
        }
        if (stats) {
          var approxTokens = Math.max(1, Math.ceil(val.length / 4));
          stats.textContent =
            lineCount + " lines \u00b7 " + val.length + " chars \u00b7 ~" + approxTokens + " tok";
        }
      }

      ta.addEventListener("input", syncEditor);
      ta.addEventListener("scroll", function () {
        if (gutter) gutter.scrollTop = ta.scrollTop;
        if (highlightPre) {
          highlightPre.scrollTop = ta.scrollTop;
          highlightPre.scrollLeft = ta.scrollLeft;
        }
      });
      ta.addEventListener("keydown", function (e) {
        if (e.key === "Tab" && !e.ctrlKey && !e.metaKey && !e.altKey) {
          e.preventDefault();
          var start = ta.selectionStart;
          var end = ta.selectionEnd;
          var val = ta.value;
          if (e.shiftKey) {
            var lineStart = val.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
            if (val.slice(lineStart, lineStart + 2) === "  ") {
              ta.value = val.slice(0, lineStart) + val.slice(lineStart + 2);
              ta.selectionStart = Math.max(lineStart, start - 2);
              ta.selectionEnd = Math.max(lineStart, end - 2);
            }
          } else {
            ta.value = val.slice(0, start) + "  " + val.slice(end);
            ta.selectionStart = ta.selectionEnd = start + 2;
          }
          syncEditor();
        } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
          e.preventDefault();
          if (ta.form) ta.form.requestSubmit();
        }
      });

      syncEditor();
    });
  }

  UI.escapeHtml = escapeHtml;
  UI.formatInlineMd = formatInlineMd;
  UI.renderMarkdownLite = renderMarkdownLite;
  UI.fallbackCopy = fallbackCopy;
  UI.copyText = copyText;
  UI.createSvgIcon = createSvgIcon;
  UI.highlightCodeLine = highlightCodeLine;
  UI.highlightCode = highlightCode;
  UI.initCodeEditors = initCodeEditors;
})();
