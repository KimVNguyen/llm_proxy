/* Lazy loader and lifecycle scaffold for self-hosted Monaco Editor (0.58.0). */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});
  var MONACO_VERSION = "0.58.0";
  var loadPromise = null;

  function getMountPath() {
    if (document.body && document.body.dataset && document.body.dataset.mountPath) {
      return document.body.dataset.mountPath;
    }
    return "/ui";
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
            resolve(window.monaco || monacoMod);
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

  function disposeNotebookMonaco() {
    /* Populated in Phase 4 when tab models and split editors are mounted. */
  }

  document.addEventListener("htmx:beforeSwap", function (e) {
    var target = e && e.detail ? e.detail.target : null;
    if (target && (target.id === "tab-content" || target.id === "notebooks-panel")) {
      disposeNotebookMonaco();
    }
  });

  UI.MONACO_VERSION = MONACO_VERSION;
  UI.ensureMonacoLoaded = ensureMonacoLoaded;
  UI.disposeNotebookMonaco = disposeNotebookMonaco;
})();
