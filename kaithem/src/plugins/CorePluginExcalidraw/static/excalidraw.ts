/* eslint-disable import/no-unresolved, import/no-duplicates --
   @excalidraw/excalidraw/index.css is exported only under
   development/production conditions; Vite resolves it, the eslint
   resolver cannot. */
// SPDX-License-Identifier: GPL-3.0-or-later

import "@excalidraw/excalidraw/index.css";

import {
  Excalidraw,
  exportToBlob,
  loadFromBlob,
  MainMenu,
} from "@excalidraw/excalidraw";
import type { RestoredDataState } from "@excalidraw/excalidraw/data/restore";
import type {
  AppState,
  ExcalidrawImperativeAPI,
} from "@excalidraw/excalidraw/types";
import React from "react";
import { createRoot } from "react-dom/client";

const urlParameters = new URLSearchParams(globalThis.location.search);

const ratioGuide = urlParameters.get("ratio_guide");
const guide = document.querySelector<HTMLElement>("#guide");
if (guide && ratioGuide) {
  guide.style.display = "block";
  guide.style.aspectRatio = ratioGuide.replace("_", "/");
}

let excalidrawAPI: ExcalidrawImperativeAPI | null = null;
let pendingScene: RestoredDataState | null = null;

function appStateDefault(): Partial<AppState> {
  return {
    currentItemStrokeColor: "#739f99",
    currentItemStrokeStyle: "solid",
    currentItemStrokeWidth: 1,
    currentItemBackgroundColor: "transparent",
    currentItemFillStyle: "solid",
    currentItemFontFamily: 1, // Virgil, as in saved scenes
    currentItemFontSize: 20,
    currentItemTextAlign: "left",
    currentItemRoughness: 1, // Sloppiness
    currentItemRoundness: "round", // Edges
    currentItemOpacity: 100,
    currentItemEndArrowhead: "triangle",
    currentChartType: "line",
    viewBackgroundColor: "#2b4b47",
  };
}

function applyScene(scene: RestoredDataState) {
  if (!excalidrawAPI) {
    pendingScene = scene;
    return;
  }
  const files = Object.values(scene.files);
  if (files.length > 0) {
    excalidrawAPI.addFiles(files);
  }
  // updateScene's generic Pick<AppState, K> typing does not accept a
  // Partial<AppState> assembled at runtime; the runtime accepts it fine.
  const updateScene = excalidrawAPI.updateScene as unknown as (
    scene: {
      elements: RestoredDataState["elements"];
      appState: Partial<AppState>;
    },
  ) => void;
  updateScene({
    elements: scene.elements,
    appState: { ...scene.appState, ...appStateDefault() },
  });
}

function onAPI(api: ExcalidrawImperativeAPI) {
  excalidrawAPI = api;
  if (pendingScene) {
    const scene = pendingScene;
    pendingScene = null;
    applyScene(scene);
  }
}

async function postForm(url: string, fields: Record<string, string | Blob>) {
  const data = new FormData();
  for (const [key, value] of Object.entries(fields)) {
    data.append(key, value);
  }
  await fetch(url, { method: "POST", body: data });
}

async function saveToServer() {
  if (!excalidrawAPI) {
    return;
  }
  const elements = excalidrawAPI.getSceneElements();
  if (elements.length === 0) {
    return;
  }

  const blob = await exportToBlob({
    elements,
    files: excalidrawAPI.getFiles(),
    appState: {
      ...excalidrawAPI.getAppState(),
      ...appStateDefault(),
      exportBackground: false,
      viewBackgroundColor: "#fff",
      exportWithDarkMode: false,
      exportEmbedScene: true,
    },
    exportPadding: 0,
    mimeType: "image/png",
  });

  const moduleName = urlParameters.get("module") ?? "";
  const resource = urlParameters.get("resource") ?? "";
  const url =
    "/excalidraw-plugin/quick_save?" +
    "module=" +
    encodeURIComponent(moduleName) +
    "&resource=" +
    encodeURIComponent(resource);

  await postForm(url, { data: blob });

  const callback = urlParameters.get("callback");
  if (callback) {
    await postForm(
      callback +
        "?resource=" +
        encodeURIComponent(resource) +
        "&module=" +
        encodeURIComponent(moduleName),
      {},
    );
  }
}

function mainMenu() {
  const pathExport =
    "M3.333 14.167v1.666c0 .92.747 1.667 1.667 1.667h10c.92 0 1.667-.746 1.667-1.667v-1.666M5.833 9.167 10 13.333l4.167-4.166M10 3.333v10";

  const iconProps = {
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.25,
    strokeLinecap: "round",
    strokeLinejoin: "round",
  };
  const iconExport = React.createElement(
    "svg",
    { viewBox: "0 0 20 20", ...iconProps },
    React.createElement("path", { d: pathExport }),
  );

  return [
    React.createElement(MainMenu.DefaultItems.LoadScene),
    React.createElement(
      MainMenu.Item,
      {
        icon: iconExport,
        onClick: () => {
          void saveToServer();
        },
      },
      "Save to Server",
    ),
    React.createElement(MainMenu.DefaultItems.SaveAsImage),
    React.createElement(MainMenu.DefaultItems.ClearCanvas),
    React.createElement(MainMenu.Separator),
    React.createElement(MainMenu.DefaultItems.ToggleTheme),
    React.createElement(MainMenu.DefaultItems.ChangeCanvasBackground),
  ];
}

function App() {
  return React.createElement(
    "div",
    { style: { height: "100dvh" } },
    React.createElement(
      Excalidraw,
      {
        langCode: "en-US",
        excalidrawAPI: onAPI,
        initialData: { appState: appStateDefault() },
      },
      React.createElement(MainMenu, null, ...mainMenu()),
    ),
  );
}

const container = document.querySelector("#app");
if (!container) {
  throw new Error("#app element not found");
}
createRoot(container).render(React.createElement(App));

async function loadSceneFile(loadFile: string) {
  try {
    const separator = loadFile.includes("?") ? "&" : "?";
    const response = await fetch(
      `${loadFile}${separator}cache_fix=${Date.now()}`,
    );
    if (!response.ok) {
      throw new Error(`Failed to load ${loadFile}: ${response.status}`);
    }
    const scene = await loadFromBlob(await response.blob(), null, []);
    applyScene(scene);
  } catch (error) {
    console.error("Failed to load Excalidraw scene", error);
  }
}

const loadFile = urlParameters.get("load_file");
if (loadFile) {
  await loadSceneFile(loadFile);
}
