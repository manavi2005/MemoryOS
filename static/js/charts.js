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

  function render(el) {
    var source = document.getElementById(el.getAttribute("data-vega-spec"));
    if (!source || typeof vegaEmbed === "undefined") return;
    var spec = JSON.parse(source.textContent);
    spec.config = Object.assign({}, theme(), spec.config || {});
    if (!spec.width) spec.width = "container";
    if (!spec.autosize) spec.autosize = { type: "fit-x", contains: "padding" };
    applyStrategyPalette(spec);
    vegaEmbed(el, spec, { actions: { export: true, source: false, compiled: false, editor: false }, renderer: "svg" })
      .catch(function (err) {
        el.classList.add("chart-error");
        el.textContent = "Chart failed to load: " + err.message;
      });
  }

  function renderAll() {
    document.querySelectorAll("[data-vega-spec]").forEach(render);
  }

  document.addEventListener("DOMContentLoaded", renderAll);
  window.MemoryOSCharts = { renderAll: renderAll, theme: theme };
})();
