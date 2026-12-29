// SPDX-License-Identifier: GPL-3.0-or-later
// Lit port of smooth-range.vue: throttled range input that defers
// server-driven updates while the user is interacting and rate-limits
// outbound change events. Dispatches `smooth-input` CustomEvents.

import { LitElement, html } from 'lit';

export class SmoothRange extends LitElement {
  static properties = {
    value: { type: Number },
    min: { type: Number },
    max: { type: Number },
    step: { type: Number },
    vtitle: { type: String },
    disabled: { type: Boolean, reflect: true },
  };
  declare value: number;
  declare min: number;
  declare max: number;
  declare step: number;
  declare vtitle: string;
  declare disabled: boolean;

  constructor() {
    super();
    this.value = 0;
    this.min = 0;
    this.max = 1;
    this.step = 0;
    this.vtitle = '';
    this.disabled = false;
  }

  private lastUserChange = 0;
  private bgWorker: ReturnType<typeof globalThis.setTimeout> | null = null;
  private lastSend = 0;
  private bgWorkerSend: ReturnType<typeof globalThis.setTimeout> | null = null;
  private viewValue = 0;

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override willUpdate(changed: Map<string, unknown>): void {
    if (changed.has('value')) {
      this.trySetValue(this.value);
    }
  }

  override firstUpdated(): void {
    // Adopt the initial value immediately (trySetValue's server-push
    // path is throttled for later external changes).
    this.viewValue = this.value;
    this.requestUpdate();
  }

  private trySetValue(newValue: number): void {
    if (this.bgWorker) {
      clearTimeout(this.bgWorker);
      this.bgWorker = null;
    }
    if (newValue === this.viewValue) {
      return;
    }
    if (Date.now() - this.lastUserChange > 600) {
      if (newValue < this.min) this.min = newValue;
      if (newValue > this.max) this.max = newValue;
      globalThis.setTimeout(() => {
        this.viewValue = newValue;
        this.requestUpdate();
      }, 5);
    } else {
      this.bgWorker = globalThis.setTimeout(() => {
        this.bgWorker = null;
        this.trySetValue(this.value);
      }, 200);
    }
  }

  private trySendValue(): void {
    if (this.bgWorkerSend) {
      clearTimeout(this.bgWorkerSend);
      this.bgWorkerSend = null;
    }
    if (Date.now() - this.lastSend > 44) {
      this.lastSend = Date.now();
      this.dispatchEvent(
        new CustomEvent<number>('smooth-input', {
          detail: this.viewValue,
          bubbles: true,
          composed: true,
        }),
      );
    } else {
      this.bgWorkerSend = globalThis.setTimeout(() => {
        this.bgWorkerSend = null;
        this.trySendValue();
      }, 30);
    }
  }

  private onInput(e: Event): void {
    this.lastUserChange = Date.now();
    const target = e.target as HTMLInputElement;
    this.viewValue = Number.parseFloat(target.value);
    this.trySendValue();
  }

  override render() {
    return html`<input
      type="range"
      title=${this.vtitle}
      min=${this.min}
      max=${this.max}
      step=${this.step || 'any'}
      .disabled=${this.disabled}
      .value=${String(this.viewValue)}
      @input=${this.onInput}
      @change=${this.onInput}
    />`;
  }
}

customElements.define('smooth-range', SmoothRange);
