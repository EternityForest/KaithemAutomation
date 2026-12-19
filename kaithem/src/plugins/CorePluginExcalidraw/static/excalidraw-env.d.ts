// SPDX-License-Identifier: GPL-3.0-or-later

// The excalidraw package exposes its stylesheet only under
// development/production export conditions, which TypeScript's NodeNext
// resolution cannot see; Vite resolves it at build time.
declare module "@excalidraw/excalidraw/index.css";
