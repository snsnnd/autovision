import { useEffect, useRef, useState } from "react";
import { ApiResponse, ipcGet } from "./api";

declare global {
  interface Window { edgeMinimized?: boolean }
}

// Independent loops keep a slow host probe from delaying waveform or job updates.
export function useLive<T = any>(path: string, period: number, scope = "", cursor?: {current: number}) {
  const [result, setResult] = useState<ApiResponse<T>>();
  const refresh = useRef<() => void>(() => {});
  useEffect(() => {
    setResult(undefined);
    let timer: number;
    let request: AbortController | undefined;
    let previous = "";
    let idleReads = 0;
    async function run() {
      window.clearTimeout(timer);
      request?.abort();
      request = undefined;
      if (window.edgeMinimized || document.hidden || !path) return;
      const current = new AbortController();
      request = current;
      const start = performance.now();
      const timeout = window.setTimeout(() => current.abort(), 8000);
      const res = await ipcGet<T>(cursor ? `${path}&after=${cursor.current}` : path, current.signal);
      window.clearTimeout(timeout);
      if (request !== current) return;
      const next = current.signal.aborted ? { ok: false, error: "读取超时" } : res;
      // Non-empty cursor batches have new IDs. Avoid serializing the full
      // waveform again just to detect changes, and back off on idle sources.
      const batch = cursor && next.ok ? (res.data as { rows?: { id: number }[] } | undefined)?.rows : undefined;
      idleReads = batch?.length ? 0 : Math.min(4, idleReads + 1);
      const signature = batch?.length ? `rows:${batch[batch.length - 1].id}` : JSON.stringify(next);
      if (signature !== previous) {
        previous = signature;
        setResult(next);
      }
      const interval = cursor ? Math.min(1000, period * 2 ** idleReads) : period;
      timer = window.setTimeout(run, Math.max(cursor ? 50 : 250, interval - (performance.now() - start)));
    }
    refresh.current = run;
    void run();
    document.addEventListener("visibilitychange", run);
    window.addEventListener("edge-visibility", run);
    return () => {
      document.removeEventListener("visibilitychange", run);
      window.removeEventListener("edge-visibility", run);
      refresh.current = () => {};
      window.clearTimeout(timer);
      request?.abort();
      request = undefined;
    };
  }, [path, period, scope, cursor]);
  return {
    data: result?.ok ? result.data : undefined,
    error: result && (!result.ok || !result.data) ? result.error || "读取失败" : "",
    loading: !result,
    refresh: () => refresh.current(),
  };
}
