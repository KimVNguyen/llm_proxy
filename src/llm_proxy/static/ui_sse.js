/* Shared SSE stream reader and pub/sub event bus for Chat, Notebooks, and Workspace. */
(function () {
  "use strict";

  var UI = (window.LLMProxyUI = window.LLMProxyUI || {});
  var listeners = Object.create(null);

  function on(eventName, handler) {
    if (typeof handler !== "function") return function () {};
    if (!listeners[eventName]) listeners[eventName] = [];
    listeners[eventName].push(handler);
    return function off() {
      var list = listeners[eventName];
      if (!list) return;
      listeners[eventName] = list.filter(function (fn) {
        return fn !== handler;
      });
    };
  }

  function emit(eventName, payload) {
    var list = listeners[eventName];
    if (!list || !list.length) return;
    for (var i = 0; i < list.length; i++) {
      try {
        list[i](payload, eventName);
      } catch (err) {
        // Keep one subscriber failure from breaking stream consumption.
      }
    }
  }

  function parseSseBlock(block) {
    var evtName = "message";
    var dataParts = [];
    var lines = String(block || "").split("\n");
    for (var j = 0; j < lines.length; j++) {
      var line = lines[j];
      if (line.startsWith("event:")) {
        evtName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataParts.push(line.slice(5).trim());
      }
    }
    if (!dataParts.length) return null;
    return {
      event: evtName,
      rawData: dataParts.join("\n"),
    };
  }

  async function readSseResponse(resp, options) {
    if (!resp || !resp.ok || !resp.body) {
      throw new Error("HTTP " + (resp ? resp.status : "0"));
    }
    var opts = options || {};
    var onEvent = typeof opts.onEvent === "function" ? opts.onEvent : null;
    var shouldStop = typeof opts.shouldStop === "function" ? opts.shouldStop : null;
    var reader = resp.body.getReader();
    var decoder = new TextDecoder();
    var buf = "";

    while (true) {
      if (shouldStop && shouldStop()) break;
      var res = await reader.read();
      if (res.done || (shouldStop && shouldStop())) break;
      buf += decoder.decode(res.value, { stream: true });
      var parts = buf.split("\n\n");
      buf = parts.pop() || "";
      for (var i = 0; i < parts.length; i++) {
        var parsed = parseSseBlock(parts[i]);
        if (!parsed) continue;
        var payload = JSON.parse(parsed.rawData);
        emit(parsed.event, payload);
        if (onEvent) {
          onEvent(parsed.event, payload);
        }
      }
    }
  }

  UI.sseBus = { on: on, emit: emit };
  UI.parseSseBlock = parseSseBlock;
  UI.readSseResponse = readSseResponse;
})();
