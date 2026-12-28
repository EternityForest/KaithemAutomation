// SPDX-License-Identifier: GPL-3.0-or-later
// Mixer UI bootstrap (Lit). Board name from URL path, config from
// /settings/mixer/<board>/config (api uuids for widget pushes).

import './mixer-app.ts';
import type { MixerApp } from './mixer-app.ts';

const boardname = globalThis.location.pathname.split('/').at(-1);

if (!boardname) {
  document.body.innerHTML = '<h1>Error: No boardname specified</h1>';
} else {
  void (async () => {
    try {
      const resp = await fetch(`/settings/mixer/${boardname}/config`);
      if (!resp.ok) throw new Error(`Failed to fetch config: ${resp.statusText}`);
      const config = (await resp.json()) as {
        boardApiUuid: string;
        globalApiUuid: string;
        boardResource: string;
        boardModule: string;
      };
      const app = document.createElement('mixer-app') as MixerApp;
      app.boardname = boardname;
      app.boardApiUuid = config.boardApiUuid;
      app.globalApiUuid = config.globalApiUuid;
      document.body.appendChild(app);
    } catch (e) {
      document.body.innerHTML = `<h1>Error initializing mixer:</h1><pre>${String(e)}</pre>`;
    }
  })();
}
