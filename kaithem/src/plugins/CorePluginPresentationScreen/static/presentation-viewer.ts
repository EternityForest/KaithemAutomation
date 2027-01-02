// Presentation viewer: mirrors the server's playback state for one screen.
// It never writes state back: next/prev move the local view only, and any
// server-side change replaces the local state wholesale.
//
// Two layers crossfade into each other:
//   * the PPTX engine (in its own container, only loaded for pptx states)
//   * a generic media element (video/audio/img/iframe by URL extension)
// `stop` commands fade back to the screen's default state; `volume`
// commands just adjust loudness.  A screen may be a presentation_screen
// resource (?module=&resource=) or a Chandler group's virtual screen
// (?virtual=<group_id>) — the transport is identical.

import 'pptx-vanilla-viewer/styles.css';

import { LitElement, html } from 'lit';
import { createPptxViewer } from 'pptx-vanilla-viewer';
import type {
  PptxViewerInstance,
  Store,
  ViewerState,
} from 'pptx-vanilla-viewer';
// The engine only plays slide transitions in fullscreen presentation mode, so
// this mirrored screen drives the engine's own overlay helper directly.
import {
  playTransitionOverlay,
  resolveTransitionDurationMs,
} from 'pptx-vanilla-viewer/internals';

import {
  anyScreenRefFromUrl,
  errorMessage,
  fileUrl,
  isVirtualRef,
  normalizeState,
  stoppedState,
  virtualWsUrl,
} from './presentation-api.ts';
import type {
  AnyScreenRef,
  PresentationState,
  ScreenRef,
  ViewerMessage,
} from './presentation-api.ts';

const RECONNECT_MIN_MS = 1000;
const RECONNECT_MAX_MS = 10_000;

const NEXT_KEYS = new Set(['ArrowRight', 'ArrowDown', 'PageDown', ' ', 'Enter']);
const PREV_KEYS = new Set(['ArrowLeft', 'ArrowUp', 'PageUp', 'Backspace']);

const IMAGE_EXTENSIONS = [
  '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.avif', '.tiff',
];
const AUDIO_EXTENSIONS = ['.mp3', '.ogg', '.oga', '.wav', '.opus', '.aac', '.m4a', '.flac'];
const VIDEO_EXTENSIONS = ['.mp4', '.webm', '.mov', '.mkv', '.m4v'];

type MediaKind = 'video' | 'audio' | 'image' | 'iframe';

function mediaKindFor(url: string): MediaKind {
  const parsed = new URL(url, globalThis.location.href);
  // Chandler serves local files as /chandler/WebMediaServer?file=<path>, so
  // the extension is in the query there.
  const clean = (
    parsed.pathname === '/chandler/WebMediaServer'
      ? (parsed.searchParams.get('file') ?? '')
      : parsed.pathname
  ).toLowerCase();
  if (IMAGE_EXTENSIONS.some((ext) => clean.endsWith(ext))) return 'image';
  if (AUDIO_EXTENSIONS.some((ext) => clean.endsWith(ext))) return 'audio';
  if (VIDEO_EXTENSIONS.some((ext) => clean.endsWith(ext))) return 'video';
  // No known media extension: treat as a web page (iframe), which also
  // covers extensionless URLs the way the legacy player did.
  return 'iframe';
}

interface CrossfadeRequest {
  seconds: number;
  volume: number;
}

export class PresentationViewer extends LitElement {
  private ref: AnyScreenRef | null = null;
  private viewer: PptxViewerInstance | null = null;
  private pptxContainer: HTMLElement | null = null;
  private mediaContainer: HTMLElement | null = null;

  private socket: WebSocket | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private reconnectDelay = RECONNECT_MIN_MS;
  private shuttingDown = false;
  private denied = false;

  private connected = false;
  private state: PresentationState = stoppedState();
  private volume = 1;
  private slideCount = 0;
  private errorText = '';
  private loading = false;
  private loadToken = 0;
  /** Slide already placed on screen, or null right after a deck loads. */
  private shownIndex: number | null = null;
  /** Tears down a still-playing transition overlay. */
  private transitionCancel: (() => void) | null = null;
  /** Local auto-advance timer for the current slide's own timing. */
  private advanceTimer: ReturnType<typeof setTimeout> | null = null;
  /** Pending layer crossfade timer. */
  private fadeTimer: ReturnType<typeof setTimeout> | null = null;

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override connectedCallback(): void {
    super.connectedCallback();
    globalThis.addEventListener('keydown', this.onKeyDown);
  }

  override disconnectedCallback(): void {
    super.disconnectedCallback();
    globalThis.removeEventListener('keydown', this.onKeyDown);
    this.shuttingDown = true;
    this.clearReconnect();
    this.clearFade();
    if (this.socket) {
      this.socket.close(1000);
      this.socket = null;
    }
    this.destroyViewer();
    this.clearMedia();
  }

  override firstUpdated(): void {
    const pptx = this.querySelector<HTMLElement>('.ps-viewer__pptx');
    const media = this.querySelector<HTMLElement>('.ps-viewer__media');
    if (!pptx || !media) {
      throw new Error('Viewer stage elements are missing');
    }
    this.pptxContainer = pptx;
    this.mediaContainer = media;

    try {
      this.ref = anyScreenRefFromUrl();
    } catch (error) {
      this.errorText = errorMessage(error);
      this.requestUpdate();
      return;
    }

    document.title = isVirtualRef(this.ref)
      ? `${this.ref.groupId} – Screen`
      : `${this.ref.resource} – Presentation`;
    this.connect();
  }

  /**
   * Local-only slide navigation.  The server never learns about these
   * keypresses, so the screen keeps whatever state it already had.
   */
  private onKeyDown = (event: KeyboardEvent): void => {
    if (event.altKey || event.ctrlKey || event.metaKey) {
      return;
    }
    if (NEXT_KEYS.has(event.key)) {
      event.preventDefault();
      this.stepSlide(1);
    } else if (PREV_KEYS.has(event.key)) {
      event.preventDefault();
      this.stepSlide(-1);
    } else if (event.key === 'Home') {
      event.preventDefault();
      this.showSlide(0);
    } else if (event.key === 'End') {
      event.preventDefault();
      this.showSlide(Number.MAX_SAFE_INTEGER);
    }
  };

  // -- WebSocket ---------------------------------------------------------

  private wsUrl(): string {
    if (!this.ref) return '';
    if (isVirtualRef(this.ref)) {
      return virtualWsUrl(this.ref);
    }
    const protocol = globalThis.location.protocol === 'https:' ? 'wss:' : 'ws:';
    return (
      `${protocol}//${globalThis.location.host}/presentation-screen/ws/` +
      `${encodeURIComponent(this.ref.module)}/` +
      `${encodeURIComponent(this.ref.resource)}`
    );
  }

  private connect(): void {
    if (!this.ref || this.shuttingDown) {
      return;
    }
    const socket = new WebSocket(this.wsUrl());
    this.socket = socket;

    socket.addEventListener('open', () => {
      this.connected = true;
      this.reconnectDelay = RECONNECT_MIN_MS;
      this.requestUpdate();
    });

    socket.addEventListener('message', (event) => {
      let message: ViewerMessage;
      try {
        message = JSON.parse(event.data as string) as ViewerMessage;
      } catch {
        return;
      }
      this.connected = true;
      if (message.action === 'state' && message.state) {
        const state = normalizeState(message.state);
        if (typeof message.volume === 'number') {
          this.volume = message.volume;
        }
        void this.applyState(state);
      } else if (message.action === 'stop') {
        const target = normalizeState(message.state ?? stoppedState());
        this.volume = typeof message.volume === 'number' ? message.volume : 0;
        void this.fadeToState(target, {
          seconds: Math.max(0, message.crossfade ?? 0),
          volume: this.volume,
        });
      } else if (message.action === 'volume') {
        this.volume = typeof message.volume === 'number' ? message.volume : this.volume;
        this.applyVolume(this.volume, Math.max(0, message.crossfade ?? 0));
      }
    });

    socket.addEventListener('close', (event) => {
      this.connected = false;
      this.socket = null;
      if (event.code === 1008) {
        this.denied = true;
        this.errorText = 'Access denied: viewing requires an admin login.';
        this.requestUpdate();
        return;
      }
      this.requestUpdate();
      this.scheduleReconnect();
    });

    socket.addEventListener('error', () => {
      // The close event that follows does the reconnect bookkeeping.
      this.connected = false;
      this.requestUpdate();
    });
  }

  private scheduleReconnect(): void {
    if (this.shuttingDown || this.denied || this.reconnectTimer !== null) {
      return;
    }
    this.reconnectTimer = globalThis.setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, this.reconnectDelay);
    this.reconnectDelay = Math.min(
      this.reconnectDelay * 2,
      RECONNECT_MAX_MS
    );
  }

  private clearReconnect(): void {
    if (this.reconnectTimer !== null) {
      globalThis.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private clearFade(): void {
    if (this.fadeTimer !== null) {
      globalThis.clearTimeout(this.fadeTimer);
      this.fadeTimer = null;
    }
  }

  // -- Crossfading layers -------------------------------------------------

  /** Set both layers' opacity + transition, and media volume ramps. */
  private setLayerOpacity(
    pptxOpacity: number,
    mediaOpacity: number,
    seconds: number
  ): void {
    const transition = seconds > 0 ? `opacity ${seconds}s linear` : 'none';
    if (this.pptxContainer) {
      this.pptxContainer.style.transition = transition;
      this.pptxContainer.style.opacity = String(pptxOpacity);
    }
    if (this.mediaContainer) {
      this.mediaContainer.style.transition = transition;
      this.mediaContainer.style.opacity = String(mediaOpacity);
    }
    const media = this.currentMediaElement();
    if (media instanceof HTMLMediaElement) {
      const target = mediaOpacity > 0 ? this.volume : 0;
      if (seconds > 0 && mediaOpacity > 0) {
        this.rampVolume(media, target, seconds);
      } else {
        try {
          media.volume = Math.max(0, Math.min(1, target));
        } catch {
          // Volume not settable yet (metadata not loaded); ignore.
        }
      }
    }
  }

  private rampVolume(
    media: HTMLMediaElement,
    target: number,
    seconds: number
  ): void {
    const from = media.volume;
    const started = performance.now();
    const step = () => {
      const ratio = Math.min(1, (performance.now() - started) / (seconds * 1000));
      try {
        media.volume = Math.max(0, Math.min(1, from + (target - from) * ratio));
      } catch {
        return;
      }
      if (ratio < 1 && !this.shuttingDown) {
        globalThis.requestAnimationFrame(step);
      }
    };
    globalThis.requestAnimationFrame(step);
  }

  private currentMediaElement(): HTMLElement | null {
    return this.mediaContainer?.firstElementChild as HTMLElement | null;
  }

  private applyVolume(volume: number, crossfadeSeconds: number): void {
    this.volume = volume;
    const media = this.currentMediaElement();
    if (!(media instanceof HTMLMediaElement)) return;
    const target = Math.max(0, Math.min(1, volume));
    if (crossfadeSeconds > 0) {
      this.rampVolume(media, target, crossfadeSeconds);
    } else {
      try {
        media.volume = target;
      } catch {
        // Not ready yet; the element's volume is set again on play.
      }
    }
  }

  /**
   * Show ``target``, optionally crossfading from whatever is showing.
   * The incoming layer is made current immediately; the outgoing one
   * is torn down after the fade completes.
   */
  private async fadeToState(
    target: PresentationState,
    fade: CrossfadeRequest | null
  ): Promise<void> {
    const seconds = fade?.seconds ?? 0;
    if (seconds <= 0) {
      this.clearFade();
      await this.showState(target);
      return;
    }

    // Prepare the incoming layer hidden, fade it in, then settle.
    await this.prepareState(target, false);
    this.state = target;
    if (target.type === 'url' && typeof fade?.volume === 'number') {
      this.volume = fade.volume;
    }
    this.setLayerOpacity(
      target.type === 'pptx' ? 1 : 0,
      target.type === 'url' ? 1 : 0,
      seconds
    );
    this.clearFade();
    this.fadeTimer = globalThis.setTimeout(() => {
      this.fadeTimer = null;
      this.settleState(target);
    }, seconds * 1000 + 60);
    this.requestUpdate();
  }

  private settleState(target: PresentationState): void {
    this.setLayerOpacity(
      target.type === 'pptx' ? 1 : 0,
      target.type === 'url' ? 1 : 0,
      0
    );
    if (target.type !== 'pptx') {
      this.destroyViewer();
    }
    if (target.type !== 'url') {
      this.clearMedia();
    }
    if (target.type === 'pptx') {
      this.showSlide(target.slide);
    }
    this.requestUpdate();
  }

  // -- State ------------------------------------------------------------

  /** Adopt the server's state in full, then show it (no crossfade). */
  private async applyState(
    state: PresentationState,
    fade?: CrossfadeRequest
  ): Promise<void> {
    const crossfade =
      fade ??
      (state.type === 'url' && state.crossfade
        ? { seconds: state.crossfade, volume: this.volume }
        : null);
    if (crossfade && crossfade.seconds > 0 && this.state.type !== state.type) {
      await this.fadeToState(state, crossfade);
      return;
    }
    await this.showState(state);
  }

  private async showState(state: PresentationState): Promise<void> {
    this.clearFade();
    if (state.type === 'none') {
      this.state = stoppedState();
      this.stop();
      return;
    }
    if (state.type === 'url') {
      this.state = state;
      if (typeof state.volume === 'number') this.volume = state.volume;
      await this.showMedia(state);
      return;
    }
    // pptx
    if (state.file !== this.playingFile()) {
      this.state = state;
      await this.load(state.file);
      return;
    }
    this.state = state;
    this.showSlide(state.slide);
  }

  private async prepareState(
    state: PresentationState,
    visible: boolean
  ): Promise<void> {
    if (state.type === 'url') {
      const madeVisible = await this.showMedia(state, visible);
      void madeVisible;
      return;
    }
    if (state.type === 'pptx') {
      if (state.file !== this.playingFile()) {
        this.state = state;
        await this.load(state.file);
      } else {
        this.state = state;
        this.prepareSlide(state.slide);
      }
      return;
    }
    this.state = stoppedState();
    this.stop();
  }

  private playingFile(): string {
    return this.state.type === 'pptx' ? this.state.file : '';
  }

  private playingUrl(): string {
    return this.state.type === 'url' ? this.state.url : '';
  }

  // -- Generic media layer ------------------------------------------------

  private clearMedia(): void {
    const container = this.mediaContainer;
    if (!container) return;
    for (const child of Array.from(container.children)) {
      if (child instanceof HTMLMediaElement) {
        try {
          child.pause();
        } catch {
          // Already stopped.
        }
      }
      child.remove();
    }
  }

  private async showMedia(
    state: Extract<PresentationState, { type: 'url' }>,
    visible = true
  ): Promise<boolean> {
    const container = this.mediaContainer;
    if (!container) return false;
    if (typeof state.volume === 'number') {
      this.volume = state.volume;
    }
    if (state.url === this.playingUrl() && this.currentMediaElement()) {
      this.applyVolume(this.volume, 0);
      return true;
    }

    this.clearMedia();
    this.destroyViewer();
    const kind = mediaKindFor(state.url);
    let element: HTMLElement;
    if (kind === 'image') {
      element = document.createElement('img');
      element.alt = '';
    } else if (kind === 'iframe') {
      element = document.createElement('iframe');
      element.setAttribute('allow', 'autoplay; encrypted-media; fullscreen');
      element.title = 'Screen media';
    } else {
      element = document.createElement(kind);
      const media = element as HTMLMediaElement;
      media.playsInline = true;
      media.loop = state.loops === 0;
      // Loops count: replay manually the requested number of times.
      const totalLoops =
        state.loops === 0
          ? Infinity
          : Math.max(1, Math.floor(state.loops ?? 1));
      if (Number.isFinite(totalLoops) && totalLoops > 1) {
        let played = 1;
        media.addEventListener('ended', () => {
          played += 1;
          if (played < totalLoops) {
            media.currentTime = state.start ?? 0;
            void media.play().catch(() => undefined);
          }
        });
      }
      media.addEventListener('error', () => {
        this.errorText = `Could not play ${state.url}`;
        this.requestUpdate();
      });
      try {
        media.volume = Math.max(0, Math.min(1, visible ? this.volume : 0));
      } catch {
        // Volume is set again once metadata loads / on play resolution.
      }
    }
    (element as HTMLImageElement).src = state.url;
    element.className = 'ps-viewer__media-el';
    container.append(element);

    if (element instanceof HTMLMediaElement) {
      const startAt = Math.max(0, state.start ?? 0);
      if (startAt > 0) {
        element.addEventListener(
          'loadedmetadata',
          () => {
            try {
              element.currentTime = startAt;
            } catch {
              // Seeking too early is harmless; playback proceeds from 0.
            }
          },
          { once: true }
        );
      }
      if (state.speed && state.speed !== 1) {
        element.playbackRate = state.speed;
      }
      try {
        await element.play();
      } catch {
        // Autoplay policies can reject; a user gesture may be needed.
        // The element stays in place so a later interaction can play it,
        // and surface a hint rather than failing silently.
        this.errorText = 'Playback needs a click (browser autoplay policy).';
        element.addEventListener(
          'click',
          () => {
            void element.play().catch(() => undefined);
          },
          { once: true }
        );
      }
    }

    this.setLayerOpacity(0, visible ? 1 : 0, 0);
    this.requestUpdate();
    return true;
  }

  // -- PPTX layer (local-only navigation) ----------------------------------

  /** Local-only navigation; the server is not told about it. */
  private stepSlide(delta: number): void {
    if (this.state.type !== 'pptx') {
      return;
    }
    this.showSlide(this.state.slide + delta);
  }

  /** Place a slide without the transition overlay (fade-in preparation). */
  private prepareSlide(index: number): void {
    if (this.state.type !== 'pptx' || !this.viewer) return;
    const last = Math.max(0, this.slideCount - 1);
    const target = Math.min(Math.max(0, Math.floor(index)), last);
    this.state = { ...this.state, slide: target };
    this.viewer.goToSlide(target);
    this.shownIndex = target;
  }

  /** Clamp to the deck length and move both the engine and local state. */
  private showSlide(index: number, forceForward = false): void {
    if (this.state.type !== 'pptx' || !this.viewer) {
      return;
    }
    const last = Math.max(0, this.slideCount - 1);
    const target = Math.min(Math.max(0, Math.floor(index)), last);
    this.state = { ...this.state, slide: target };

    const current = this.viewer.getCurrentSlide();
    // Mirror the engine's own rule: forward replays the incoming slide's
    // transition, backward the outgoing slide's.  Nothing animates on the
    // first placement of a freshly-loaded deck.  A loop wrap drops the index
    // to 0 but is still a forward move, so it uses the incoming transition.
    const animating = this.shownIndex !== null && target !== current;
    const forward = forceForward || target > current;
    const wrap = animating ? this.stageWrap() : null;
    const outgoing = wrap ? this.stageNode(wrap) : null;
    const transition = animating
      ? this.viewer.getSlide(forward ? target : current)?.transition
      : undefined;

    this.cancelTransition();

    if (target === current + 1) {
      this.viewer.goNext();
    }
    else {
      this.viewer.goToSlide(target);
    }

    // Navigation re-renders the stage synchronously: the node captured above
    // is now detached, and the live stage is the freshly-rendered one.
    if (wrap && outgoing && transition?.type && transition.type !== 'none') {
      const incoming = this.stageNode(wrap);
      if (incoming) {
        this.transitionCancel = playTransitionOverlay({
          doc: document,
          stageWrap: wrap,
          outgoing,
          incoming: incoming.cloneNode(true) as HTMLElement,
          transition,
          outgoingSlide: this.viewer.getSlide(current),
          incomingSlide: this.viewer.getSlide(target),
          onDone: () => {
            this.transitionCancel = null;
          },
        });
      }
    }

    this.shownIndex = target;
    this.requestUpdate();
    this.scheduleAutoAdvance();
  }

  private stageWrap(): HTMLElement | null {
    return (
      this.pptxContainer?.querySelector<HTMLElement>('.pptxv-stage-wrap') ?? null
    );
  }

  private stageNode(wrap: HTMLElement): HTMLElement | null {
    return wrap.querySelector<HTMLElement>('.pptxv-stage');
  }

  private cancelTransition(): void {
    if (this.transitionCancel) {
      this.transitionCancel();
      this.transitionCancel = null;
    }
  }

  /**
   * Whether the deck's own slide-show settings ask to loop continuously (the
   * "loop continuously" flag or kiosk mode).  The public viewer API does not
   * surface presentation properties, so read them off the engine's store.
   */
  private loopsContinuously(): boolean {
    const store = (this.viewer as unknown as { store?: Store<ViewerState> })
      .store;
    const props = store?.get().presentationProperties;
    return Boolean(props?.loopContinuously) || props?.showType === 'kiosk';
  }

  /**
   * Auto-advance from the slide's own "advance after" timing.  Like manual
   * navigation this moves the local view only: the server is never told, so
   * no state is broadcast to the other screens.
   */
  private scheduleAutoAdvance(): void {
    this.cancelAutoAdvance();
    if (this.state.type !== 'pptx' || !this.viewer) {
      return;
    }
    // The engine stops at the end of the show, unless the deck loops.
    if (this.state.slide >= this.slideCount - 1 && !this.loopsContinuously()) {
      return;
    }
    const transition = this.viewer.getSlide(this.state.slide)?.transition;
    const advanceAfterMs = transition?.advanceAfterMs;
    if (
      typeof advanceAfterMs !== 'number' ||
      !Number.isFinite(advanceAfterMs) ||
      advanceAfterMs < 0
    ) {
      return;
    }
    // Match the engine: the slide sits for its transition, then the delay.
    const delay = advanceAfterMs + resolveTransitionDurationMs(transition);
    this.advanceTimer = globalThis.setTimeout(() => {
      this.advanceTimer = null;
      if (this.state.type !== 'pptx') {
        return;
      }
      if (this.state.slide >= this.slideCount - 1) {
        // Loop back to the top; still a local-only move.
        this.showSlide(0, true);
      } else {
        this.stepSlide(1);
      }
    }, delay);
  }

  private cancelAutoAdvance(): void {
    if (this.advanceTimer !== null) {
      globalThis.clearTimeout(this.advanceTimer);
      this.advanceTimer = null;
    }
  }

  private ensureViewer(): PptxViewerInstance {
    if (this.viewer) {
      return this.viewer;
    }
    if (!this.pptxContainer) {
      throw new Error('Viewer stage element is missing');
    }
    this.viewer = createPptxViewer(this.pptxContainer, {
      editable: false,
      readOnly: true,
      showToolbar: false,
      showThumbnails: false,
      showFormatToolbar: false,
      showCompatibilityToasts: false,
      // No chrome and no decorative margin: the slide fills the letterboxed
      // black stage as large as it can and is centred.
      fitPadding: { horizontal: 0, vertical: 0 },
      maxFitScale: null,
      customization: {
        hiddenPanels: [
          'titleBar',
          'statusBar',
          'slidesPane',
          'quickAccessToolbar',
          'notes',
          'inspector',
          'selectionPane',
          'findReplace',
          'accessibilityPane',
          'comparePane',
        ],
      },
      onLoad: ({ slideCount }) => {
        this.slideCount = slideCount;
        if (this.state.type === 'pptx') {
          this.showSlide(this.state.slide);
        }
        this.requestUpdate();
      },
      onError: (message) => {
        this.errorText = message;
        this.requestUpdate();
      },
    });
    return this.viewer;
  }

  private pptxFileUrl(filename: string): string {
    if (!this.ref || isVirtualRef(this.ref)) {
      // Virtual screens have no PPTX folder; nothing to load.
      throw new Error('PPTX files are not available on a virtual screen');
    }
    const ref: ScreenRef = this.ref;
    return fileUrl(ref, filename);
  }

  private async load(filename: string): Promise<void> {
    if (!this.ref) {
      return;
    }

    const token = ++this.loadToken;
    this.loading = true;
    this.errorText = '';
    this.slideCount = 0;
    this.cancelTransition();
    this.cancelAutoAdvance();
    this.shownIndex = null;
    this.requestUpdate();

    try {
      const viewer = this.ensureViewer();
      await viewer.loadUrl(this.pptxFileUrl(filename));
      if (token !== this.loadToken) {
        return;
      }
      this.showSlide(this.state.type === 'pptx' ? this.state.slide : 0);
    } catch (error) {
      if (token === this.loadToken) {
        this.errorText = `Could not load ${filename}: ${errorMessage(error)}`;
      }
    } finally {
      if (token === this.loadToken) {
        this.loading = false;
        this.requestUpdate();
      }
    }
  }

  private stop(): void {
    this.loadToken += 1;
    this.loading = false;
    this.slideCount = 0;
    this.errorText = '';
    this.destroyViewer();
    this.clearMedia();
    this.setLayerOpacity(0, 0, 0);
    this.requestUpdate();
  }

  private destroyViewer(): void {
    this.cancelTransition();
    this.cancelAutoAdvance();
    this.shownIndex = null;
    if (this.viewer) {
      try {
        this.viewer.destroy();
      } catch {
        // Destroying is best effort; the container is cleared anyway.
      }
      this.viewer = null;
    }
    if (this.pptxContainer) {
      this.pptxContainer.replaceChildren();
    }
  }

  // -- Rendering ---------------------------------------------------------

  override render() {
    const idle = this.state.type === 'none' && !this.errorText;
    return html`
      <div class="ps-viewer">
        <div class="ps-viewer__pptx"></div>
        <div class="ps-viewer__media"></div>
        ${idle
          ? html`<div class="ps-viewer__empty" data-testid="viewer-idle">
              Waiting for a presentation…
            </div>`
          : ''}
        ${this.errorText
          ? html`<div class="ps-viewer__error" data-testid="viewer-error">
              ${this.errorText}
            </div>`
          : ''}
        ${!this.connected && !this.denied
          ? html`<div class="ps-viewer__badge" data-testid="viewer-offline">
              Reconnecting…
            </div>`
          : ''}
      </div>
    `;
  }
}

customElements.define('presentation-viewer', PresentationViewer);
