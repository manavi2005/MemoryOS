// Renders every element with data-vega-spec="<id of a json_script>" using Vega-Lite.
// Specs come from Django views; their data usually points at an internal JSON API URL.
(function () {
  "use strict";

  var STRATEGY_ORDER = ["static", "reactive_balloon", "free_page_reporting", "pressure_feedback", "memoryos"];

  function token(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function strategyColors() {
    return [token("--series-2"), token("--series-3"), token("--series-4"), token("--series-5"), token("--series-1")];
  }

  function theme() {
    return {
      background: null,
      font: "Inter, system-ui, sans-serif",
      padding: { left: 4, right: 8, top: 8, bottom: 4 },
      axis: {
        labelColor: token("--muted"),
        titleColor: token("--muted"),
        gridColor: token("--border"),
        domainColor: token("--border-strong"),
        tickColor: token("--border-strong"),
        labelFontSize: 11,
        titleFontSize: 11,
        titleFontWeight: 500,
        labelFont: "Inter, system-ui, sans-serif",
      },
      legend: {
        labelColor: token("--text"),
        titleColor: token("--muted"),
        labelFontSize: 11,
        titleFontSize: 11,
        orient: "bottom",
        symbolType: "circle",
      },
      title: { color: token("--text"), fontSize: 13, fontWeight: 600, anchor: "start", offset: 10 },
      view: { stroke: null },
      range: {
        category: [token("--series-1"), token("--series-3"), token("--series-4"), token("--series-5"), token("--series-2")],
      },
      line: { strokeWidth: 2 },
      area: { opacity: 0.18 },
    };
  }

  // Specs may name a scale "strategy" to get the fixed strategy palette.
  function applyStrategyPalette(node) {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) { node.forEach(applyStrategyPalette); return; }
    if (node.scale && node.scale.scheme === "memoryos-strategies") {
      node.scale = { domain: STRATEGY_ORDER, range: strategyColors() };
    }
    Object.keys(node).forEach(function (key) { applyStrategyPalette(node[key]); });
  }

  function showError(el, message) {
    el.classList.add("chart-error");
    el.textContent = message;
  }

  // Every {"url": ..., "format": {"property": ...}} data block in the spec, at any depth.
  function dataBlocks(node, found) {
    if (!node || typeof node !== "object") return found;
    if (Array.isArray(node)) { node.forEach(function (item) { dataBlocks(item, found); }); return found; }
    if (node.data && typeof node.data === "object" && typeof node.data.url === "string") found.push(node.data);
    Object.keys(node).forEach(function (key) { if (key !== "data") dataBlocks(node[key], found); });
    return found;
  }

  function pick(payload, path) {
    if (!path) return payload;
    return path.split(".").reduce(function (value, key) { return value == null ? value : value[key]; }, payload);
  }

  // Vega only logs a warning when a data URL answers with an HTTP error and then
  // draws empty axes. Fetch the data first, so an error reaches the reader.
  function loadData(url) {
    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } }).then(function (response) {
      return response.json().catch(function () { return null; }).then(function (body) {
        if (!response.ok) {
          var detail = body && (body.detail || body.error);
          if (response.status === 401) detail = "Your session has ended. Sign in again to see this chart.";
          throw new Error(detail || ("The data request failed with status " + response.status + "."));
        }
        return body;
      });
    });
  }

  function inlineData(spec) {
    var blocks = dataBlocks(spec, []);
    var urls = {};
    blocks.forEach(function (block) { urls[block.url] = true; });
    var loads = {};
    Object.keys(urls).forEach(function (url) { loads[url] = loadData(url); });
    return Promise.all(blocks.map(function (block) {
      return loads[block.url].then(function (payload) {
        var rows = pick(payload, block.format && block.format.property);
        delete block.url;
        delete block.format;
        block.values = Array.isArray(rows) ? rows : [];
      });
    }));
  }

  function render(el) {
    var source = document.getElementById(el.getAttribute("data-vega-spec"));
    if (!source || typeof vegaEmbed === "undefined") return;
    var spec = JSON.parse(source.textContent);
    spec.config = Object.assign({}, theme(), spec.config || {});
    if (!spec.width) spec.width = "container";
    if (!spec.autosize) spec.autosize = { type: "fit-x", contains: "padding" };
    applyStrategyPalette(spec);
    inlineData(spec)
      .then(function () {
        return vegaEmbed(el, spec, { actions: { export: true, source: false, compiled: false, editor: false }, renderer: "svg" });
      })
      .catch(function (err) {
        showError(el, "Chart could not load: " + (err && err.message ? err.message : "unknown error"));
      });
  }

  function renderAll() {
    document.querySelectorAll("[data-vega-spec]").forEach(render);
  }

  document.addEventListener("DOMContentLoaded", renderAll);
  window.MemoryOSCharts = { renderAll: renderAll, theme: theme };
})();
