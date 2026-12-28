// SPDX-License-Identifier: GPL-3.0-or-later
// Routing popover: pick source address(es) for an effect input, a
// channel input, channel outputs, or a send destination.
// Multi-select = summed mix (effect inputs). Single-select = replace.

import { LitElement, html, nothing } from 'lit';
import { property } from 'lit/decorators.js';

export interface RoutingSourceGroup {
  label: string;
  items: { address: string; label: string }[];
}

export class MixerRoutingPopover extends LitElement {
  @property({ attribute: false }) sources: RoutingSourceGroup[] = [];
  @property({ attribute: false }) selected: string[] = [];
  @property({ type: Boolean }) multiple = true;
  @property({ type: String }) title = 'Routing';
  @property({ type: Boolean, reflect: true }) open = false;

  private draft: Set<string> = new Set();

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override willUpdate(changed: Map<string, unknown>): void {
    if (changed.has('open') && this.open) {
      this.draft = new Set(this.selected);
    }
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
  }

  override render() {
    if (!this.open) return nothing;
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
        <button type="button" @click=${this.apply}>Apply</button>
        <button type="button" @click=${this.close}>Cancel</button>
      </div>
    </div>`;
  }
}

customElements.define('mixer-routing-popover', MixerRoutingPopover);
