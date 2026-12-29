// SPDX-License-Identifier: GPL-3.0-or-later
// Virtual piano popover: ephemeral debugging tool. Sends MIDI
// note on/off to a selected graph MIDI input target (channel
// head or a specific effect MIDI input). Nothing here is saved:
// no preset mutation, no storage. Closing the popover (or
// changing target) sends all-notes-off to the previous target.

import { LitElement, html, nothing } from 'lit';

export interface PianoTarget {
  address: string;
  label: string;
}

const WHITE_NOTES = [0, 2, 4, 5, 7, 9, 11]; // C D E F G A B offsets

export class MixerMidiPiano extends LitElement {
  static properties = {
    open: { type: Boolean, reflect: true },
    targets: { attribute: false },
    velocity: { type: Number },
  };
  declare open: boolean;
  declare targets: PianoTarget[];
  declare velocity: number;

  private target = '';
  private octave = 4; // C4 = MIDI 60 base when octave=4
  private pressed = new Set<number>();

  constructor() {
    super();
    this.open = false;
    this.targets = [];
    this.velocity = 100;
  }

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override updated(changed: Map<string, unknown>): void {
    if (changed.has('open') && !this.open) {
      this.allNotesOff();
    }
    if (changed.has('targets') && this.open) {
      const addrs = this.targets.map((t) => t.address);
      if (!addrs.includes(this.target)) {
        this.pickTarget(addrs[0] ?? '');
      }
    }
  }

  override disconnectedCallback(): void {
    this.allNotesOff();
    super.disconnectedCallback();
  }

  private pickTarget(addr: string): void {
    if (addr === this.target) return;
    this.allNotesOff();
    this.target = addr;
    this.requestUpdate();
  }

  private send(events: { note: number; velocity?: number; off?: boolean; all_off?: boolean }[]): void {
    if (!this.target) return;
    this.dispatchEvent(
      new CustomEvent('midi-inject', {
        detail: { target: this.target, events },
        bubbles: true,
        composed: true,
      }),
    );
  }

  private noteOn(midi: number): void {
    if (this.pressed.has(midi)) return;
    this.pressed.add(midi);
    this.send([{ note: midi, velocity: this.velocity }]);
    this.requestUpdate();
  }

  private noteOff(midi: number): void {
    if (!this.pressed.delete(midi)) return;
    this.send([{ note: midi, off: true }]);
    this.requestUpdate();
  }

  private allNotesOff(): void {
    if (this.pressed.size === 0) return;
    const notes = [...this.pressed];
    this.pressed = new Set();
    this.send(notes.map((n) => ({ note: n, off: true })));
  }

  private close(): void {
    this.allNotesOff();
    this.open = false;
    this.dispatchEvent(
      new CustomEvent('piano-close', { bubbles: true, composed: true }),
    );
  }

  override render() {
    if (!this.open) return nothing;
    const base = 12 * (this.octave + 1); // C of current octave
    const whites: number[] = [];
    for (let oct = 0; oct < 2; oct++) {
      for (const off of WHITE_NOTES) {
        whites.push(base + oct * 12 + off);
      }
    }
    // Include the top C for a tidy 15-white layout.
    whites.push(base + 24);
    const isBlack = (midi: number): boolean => [1, 3, 6, 8, 10].includes(midi % 12);
    return html`<div class="mixer-piano" role="dialog" aria-label="Virtual piano">
      <div class="mixer-piano-head">
        <label>
          Target
          <select
            data-testid="piano-target"
            @change=${(e: Event) => {
              this.pickTarget((e.target as HTMLSelectElement).value);
            }}
          >
            ${this.targets.map(
              (t) =>
                html`<option value=${t.address} ?selected=${t.address === this.target}>
                  ${t.label}
                </option>`,
            )}
          </select>
        </label>
        <label>
          Octave
          <button
            data-testid="piano-octave-down"
            @click=${() => {
              this.allNotesOff();
              this.octave = Math.max(0, this.octave - 1);
              this.requestUpdate();
            }}
          >
            −
          </button>
          <span data-testid="piano-octave">${this.octave}</span>
          <button
            data-testid="piano-octave-up"
            @click=${() => {
              this.allNotesOff();
              this.octave = Math.min(8, this.octave + 1);
              this.requestUpdate();
            }}
          >
            +
          </button>
        </label>
        <label>
          Velocity
          <input
            type="range"
            min="1"
            max="127"
            .value=${String(this.velocity)}
            @input=${(e: Event) => {
              this.velocity = Number((e.target as HTMLInputElement).value);
            }}
          />
          <span>${this.velocity}</span>
        </label>
        <button type="button" data-testid="piano-close" @click=${() => this.close()}>
          Close
        </button>
      </div>
      <div class="mixer-piano-keys">
        ${whites.map((midi) => {
          const blackAfter = isBlack(midi + 1) && midi + 1 < whites[whites.length - 1];
          return html`<span class="mixer-piano-white-wrap">
            <button
              data-testid="piano-key-${midi}"
              class="mixer-piano-white ${this.pressed.has(midi) ? 'pressed' : ''}"
              aria-label=${`MIDI note ${midi}`}
              @pointerdown=${(e: Event) => {
                e.preventDefault();
                this.noteOn(midi);
              }}
              @pointerup=${() => this.noteOff(midi)}
              @pointerleave=${() => this.noteOff(midi)}
              @pointercancel=${() => this.noteOff(midi)}
            >
              ${midi % 12 === 0 ? `C${midi / 12 - 1}` : ''}
            </button>
            ${blackAfter
              ? html`<button
                  data-testid="piano-key-${midi + 1}"
                  class="mixer-piano-black ${this.pressed.has(midi + 1) ? 'pressed' : ''}"
                  aria-label=${`MIDI note ${midi + 1}`}
                  @pointerdown=${(e: Event) => {
                    e.preventDefault();
                    this.noteOn(midi + 1);
                  }}
                  @pointerup=${() => this.noteOff(midi + 1)}
                  @pointerleave=${() => this.noteOff(midi + 1)}
                  @pointercancel=${() => this.noteOff(midi + 1)}
                ></button>`
              : nothing}
          </span>`;
        })}
      </div>
      <p class="mixer-piano-note">
        Ephemeral test tool — notes are not saved. Pick a target, then press keys.
      </p>
    </div>`;
  }
}

customElements.define('mixer-midi-piano', MixerMidiPiano);
