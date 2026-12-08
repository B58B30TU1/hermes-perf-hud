(function () {
  "use strict";
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;
  const h = SDK.React.createElement;
  function PerfHudDashboardPage() {
    return h("iframe", {
      src: "/dashboard-plugins/perf-hud/plan-dashboard.html",
      title: "Perf HUD — Gateway / Plan Dashboard",
      style: {
        width: "100%", height: "calc(100vh - 118px)", minHeight: "620px",
        border: 0, display: "block", background: "transparent"
      }
    });
  }
  window.__HERMES_PLUGINS__.register("perf-hud", PerfHudDashboardPage);
})();
