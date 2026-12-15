import type { CommandEnvelope } from "./types";

declare global {
  interface Window {
    __VCLI_TOKEN__?: string;
    qt?: {
      webChannelTransport?: unknown;
    };
    QWebChannel?: new (
      transport: unknown,
      callback: (channel: { objects: { desktopWindow?: DesktopWindowApi } }) => void
    ) => void;
    __vcliDesktop?: DesktopWindowApi;
  }
}

export interface DesktopWindowApi {
  minimize: () => void;
  toggleMaximize: () => void;
  close: () => void;
  startDrag: () => void;
  isMaximized?: (cb: (val: boolean) => void) => void;
  pickDirectory?: (initialDir: string, cb: (chosen: string) => void) => void;
  openFolder?: (targetPath: string) => void;
}

function getBridgeToken(): string {
  if (window.__VCLI_TOKEN__) return window.__VCLI_TOKEN__;
  const params = new URLSearchParams(window.location.search);
  const tok = params.get("token") || "";
  if (tok) {
    window.__VCLI_TOKEN__ = tok;
  }
  return tok;
}

export function mediaUrl(filePath: string): string {
  const tok = encodeURIComponent(getBridgeToken());
  const p = encodeURIComponent(filePath);
  return `/api/media/file?path=${p}&token=${tok}`;
}

async function request<T>(method: "GET" | "POST", url: string, body?: unknown): Promise<CommandEnvelope<T>> {
  const headers: Record<string, string> = {
    "X-Vcli-Bridge-Token": getBridgeToken(),
    Accept: "application/json",
  };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(url, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const payload = (await resp.json()) as CommandEnvelope<T>;
  return payload;
}

export const bridgeApi = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body: unknown = {}) => request<T>("POST", path, body),
};

export function initDesktopChannel(onReady?: (api: DesktopWindowApi) => void): void {
  if (window.__vcliDesktop) {
    onReady?.(window.__vcliDesktop);
    return;
  }
  if (!window.qt?.webChannelTransport) return;
  if (window.QWebChannel) {
    new window.QWebChannel(window.qt.webChannelTransport, (channel) => {
      if (channel.objects.desktopWindow) {
        window.__vcliDesktop = channel.objects.desktopWindow;
        onReady?.(window.__vcliDesktop);
      }
    });
  }
}

export function pickLocalDirectory(initialDir: string): Promise<string | null> {
  return new Promise((resolve) => {
    const desk = window.__vcliDesktop;
    if (!desk?.pickDirectory) {
      resolve(null);
      return;
    }
    desk.pickDirectory(initialDir, (chosen) => {
      resolve(chosen && chosen.trim() ? chosen.trim() : null);
    });
  });
}

export function openLocalFolder(targetPath: string): void {
  window.__vcliDesktop?.openFolder?.(targetPath);
}
