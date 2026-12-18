import { createElement } from "react";
import { createRoot } from "react-dom/client";
import App from "./App.jsx";

/** Custom-Element-Wrapper: verbindet Home Assistant (hass) mit React. */
export class HausmeisterCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._config = {};
    this._root = null;
    this._lastSignature = null;
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  get hass() {
    return this._hass;
  }

  setConfig(config) {
    this._config = { title: "Hausmeister", ...config };
    this._lastSignature = null;
    this._render();
  }

  connectedCallback() {
    this._render();
  }

  getCardSize() {
    return 4;
  }

  getGridOptions() {
    return { min_rows: 2, min_columns: 6 };
  }

  /**
   * Signatur aller relevanten Zustände: Home Assistant setzt `hass` bei jeder
   * State-Änderung im System neu — ohne Vergleich würde die Karte (und React)
   * unnötig bei jedem fremden Sensor-Update neu rendern.
   */
  _fingerprint() {
    const hass = this._hass;
    if (!hass?.states) return "";
    const ids = new Set();
    if (Array.isArray(this._config.entities)) {
      for (const id of this._config.entities) ids.add(id);
    }
    for (const [id, state] of Object.entries(hass.states)) {
      if (state.attributes?.nachricht !== undefined) {
        ids.add(id);
        for (const suffix of ["_status", "_insight"]) {
          if (id.endsWith(suffix)) ids.add(id.slice(0, -suffix.length) + "_trend");
        }
      }
    }
    return Array.from(ids)
      .sort()
      .map((id) => {
        const state = hass.states[id];
        if (!state) return `${id}:`;
        return `${id}:${state.state}:${state.last_updated ?? ""}:${JSON.stringify(
          state.attributes ?? {}
        )}`;
      })
      .join("|");
  }

  _render() {
    if (!this.shadowRoot) return;
    if (!this._root) {
      this._root = createRoot(this.shadowRoot);
    }
    const signature = this._fingerprint();
    if (signature === this._lastSignature) return;
    this._lastSignature = signature;
    this._root.render(
      createElement(App, {
        hass: this._hass,
        config: this._config,
        onMoreInfo: (entityId) => {
          this.dispatchEvent(
            new CustomEvent("hass-more-info", {
              bubbles: true,
              composed: true,
              detail: { entityId },
            })
          );
        },
      })
    );
  }
}
