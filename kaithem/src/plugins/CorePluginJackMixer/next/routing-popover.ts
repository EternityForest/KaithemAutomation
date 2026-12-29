// SPDX-License-Identifier: GPL-3.0-or-later
// Routing popover: pick source address(es) for an effect input, a
// channel input, channel outputs, or a send destination.
// Multi-select = summed mix (effect inputs). Single-select = replace.

import { LitElement, html, nothing } from 'lit';

export interface RoutingSourceGroup {
  label: string;
  items: { address: string; label: string }[];
}

export interface RoutingTable {
  columns: string[];
  rows: { address: string; label: string }[];
  values: Record<string, string[]>;
  outputs?: string[];
  selectedOutput?: number;
}

export class MixerRoutingPopover extends LitElement {
  // Static properties + declare (see text-editor.ts): with
  // useDefineForClassFields, plain initializers shadow Lit accessors
  // and assignments never schedule a re-render.
  static properties = {
    sources: { attribute: false },
    table: { attribute: false },
    selected: { attribute: false },
    multiple: { type: Boolean },
    title: { type: String },
    open: { type: Boolean, reflect: true },
  };
  declare sources: RoutingSourceGroup[];
  declare table: RoutingTable | null;
  declare selected: string[];
  declare multiple: boolean;
  declare title: string;
  declare open: boolean;

  constructor() {
    super();
    this.sources = [];
    this.table = null;
    this.selected = [];
    this.multiple = true;
    this.title = 'Routing';
    this.open = false;
  }

  private draft: Set<string> = new Set();
  private tableDraft: Map<string, Set<string>> = new Map();
  private outputDraft = 0;

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override willUpdate(changed: Map<string, unknown>): void {
    if (changed.has('open') && this.open) {
      this.draft = new Set(this.selected);
      this.tableDraft = new Map();
      if (this.table) {
        for (const [col, addrs] of Object.entries(this.table.values)) {
          this.tableDraft.set(col, new Set(addrs));
        }
        this.outputDraft = this.table.selectedOutput ?? 0;
      }
    }
  }

  private toggleCell(col: string, addr: string): void {
    let set = this.tableDraft.get(col);
    if (!set) {
      set = new Set();
      this.tableDraft.set(col, set);
    }
    if (set.has(addr)) {
      set.delete(addr);
    } else {
      set.add(addr);
    }
    this.requestUpdate();
  }

  private applyTable(): void {
    const routes: Record<string, string[]> = {};
    for (const [col, set] of this.tableDraft) {
      if (set.size) routes[col] = [...set];
    }
    this.dispatchEvent(
      new CustomEvent('routing-table-select', {
        detail: { routes, output: this.outputDraft },
        bubbles: true,
        composed: true,
      }),
    );
    this.open = false;
  }

  private toggle(addr: string): void {
    if (this.multiple) {
      if (this.draft.has(addr)) {
        this.draft.delete(addr);
      } else {
        this.draft.add(addr);
      }
    } else {
      this.draft = new Set([addr]);
    }
    this.requestUpdate();
  }

  private apply(): void {
    this.dispatchEvent(
      new CustomEvent<string[]>('routing-select', {
        detail: [...this.draft],
        bubbles: true,
        composed: true,
      }),
    );
    this.open = false;
  }

  private close(): void {
    this.open = false;
    this.dispatchEvent(
      new CustomEvent('routing-close', { bubbles: true, composed: true }),
    );
  }

  override render() {
    if (!this.open) return nothing;
    if (this.table) {
      const t = this.table;
      return html`<div class="mixer-routing-popover mixer-routing-table" role="dialog" aria-label=${this.title}>
        <div class="mixer-routing-head">
          <strong>${this.title}</strong>
          <span>(rows = sources, columns = effect inputs; multiple per column are summed)</span>
        </div>
        <div class="mixer-routing-list">
          <table class="mixer-route-table">
            <thead>
              <tr>
                <th>Source</th>
                ${t.columns.map((c) => html`<th>${c}</th>`)}
              </tr>
            </thead>
            <tbody>
              ${t.rows.map(
                (r) => html`<tr>
                  <td>${r.label}<br /><code>${r.address}</code></td>
                  ${t.columns.map(
                    (_c, ci) => html`<td>
                      <input
                        type="checkbox"
                        .checked=${this.tableDraft.get(String(ci))?.has(r.address) ?? false}
                        @change=${() => this.toggleCell(String(ci), r.address)}
                      />
                    </td>`,
                  )}
                </tr>`,
              )}
            </tbody>
          </table>
          ${t.outputs && t.outputs.length > 1
            ? html`<label>
                Chain output:
                <select
                  @change=${(e: Event) => {
                    this.outputDraft = Number((e.target as HTMLSelectElement).value);
                  }}
                >
                  ${t.outputs.map(
                    (o, i) => html`<option value=${i} ?selected=${i === this.outputDraft}>${o}</option>`,
                  )}
                </select>
              </label>`
            : nothing}
        </div>
        <div class="mixer-routing-actions">
          <button type="button" @click=${() => this.applyTable()}>Apply</button>
          <button type="button" @click=${() => this.close()}>Cancel</button>
        </div>
      </div>`;
    }
    return html`<div class="mixer-routing-popover" role="dialog" aria-label=${this.title}>
      <div class="mixer-routing-head">
        <strong>${this.title}</strong>
        <span>${this.multiple ? '(multiple = summed)' : ''}</span>
      </div>
      <div class="mixer-routing-list">
        ${this.sources.map(
          (g) => html`
            <div class="mixer-routing-group">
              <div class="mixer-routing-group-label">${g.label}</div>
              ${g.items.map(
                (it) => html`
                  <label class="mixer-routing-item">
                    <input
                      type=${this.multiple ? 'checkbox' : 'radio'}
                      name="mixer-routing"
                      .checked=${this.draft.has(it.address)}
                      @change=${() => this.toggle(it.address)}
                    />
                    <span>${it.label}</span>
                    <code>${it.address}</code>
                  </label>
                `,
              )}
            </div>
          `,
        )}
      </div>
      <div class="mixer-routing-actions">
        <button type="button" @click=${() => this.apply()}>Apply</button>
        <button type="button" @click=${() => this.close()}>Cancel</button>
      </div>
    </div>`;
  }
}

customElements.define('mixer-routing-popover', MixerRoutingPopover);
