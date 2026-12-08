import { app } from "/scripts/app.js";
import { api } from "/scripts/api.js";

const L_GUI = "Launch GUI launcher";
const L_WEB = "Launch / open web launcher";

async function call(route) {
  const res = await api.fetchApi(route, { cache: "no-store" });
  let data = null;
  try { data = await res.json(); } catch (_) { /* ignore */ }
  if (!data) throw new Error("HTTP " + res.status + " - invalid server response");
  return data;
}

app.registerExtension({
  name: "RelayVSR.LaunchButtonNode",
  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== "RelayVSRLaunchButton") return;

    const onCreated = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const r = onCreated ? onCreated.apply(this, arguments) : undefined;
      if (this.__relayButtons) { this.setSize([400, 130]); return r; }
      this.__relayButtons = true;
      const node = this;

      const bGui = this.addWidget("button", L_GUI, null, async () => {
        bGui.label = "Starting GUI...";
        node.setDirtyCanvas(true, true);
        try {
          const j = await call("/relayvsr/launch_gui");
          if (j.ok) {
            bGui.label = j.already ? "GUI is already running" : "GUI running (pid " + j.pid + ")";
          } else {
            bGui.label = L_GUI;
            alert("RelayVSR: cannot start the GUI\n\n" + (j.error || "unknown error"));
          }
        } catch (e) {
          bGui.label = L_GUI;
          alert("RelayVSR: " + e.message);
        }
        node.setDirtyCanvas(true, true);
      });

      const bWeb = this.addWidget("button", L_WEB, null, async () => {
        const win = window.open("about:blank", "_blank");
        bWeb.label = "Starting web launcher...";
        node.setDirtyCanvas(true, true);
        try {
          const j = await call("/relayvsr/launch");
          if (!j.ok) {
            if (win) win.close();
            bWeb.label = L_WEB;
            alert("RelayVSR: " + (j.error || "unknown error"));
          } else {
            if (win) win.location = j.url; else window.open(j.url, "_blank");
            bWeb.label = j.already ? "Web launcher running - click to open" : "Web launcher started";
          }
        } catch (e) {
          if (win) win.close();
          bWeb.label = L_WEB;
          alert("RelayVSR: " + e.message);
        }
        node.setDirtyCanvas(true, true);
      });

      this.__relayTimer = setInterval(async () => {
        try {
          const s = await call("/relayvsr/status");
          bGui.label = s.gui ? "GUI is running" : L_GUI;
          bWeb.label = s.web ? "Web launcher running - click to open" : L_WEB;
          node.setDirtyCanvas(true, true);
        } catch (_) { /* server busy */ }
      }, 8000);

      this.setSize([400, 130]);
      return r;
    };

    const onRemoved = nodeType.prototype.onRemoved;
    nodeType.prototype.onRemoved = function () {
      if (this.__relayTimer) { clearInterval(this.__relayTimer); this.__relayTimer = null; }
      return onRemoved ? onRemoved.apply(this, arguments) : undefined;
    };
  }
});