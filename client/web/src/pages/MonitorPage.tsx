import { useEffect, useRef, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { IpcContext, ipcGet, ipcPost } from "../core/api";
import { api, channels, Config, Group, Metric, modes, Source, Status, timeLabel } from "../core/monitor";
import { useLive } from "../core/useLive";
import { Badge, Button, Card } from "../components/ui";
import { MonitorPlots } from "../components/MonitorPlots";

const tabs = ["实时波形", "采集配置", "波形分组", "历史记录"];
const uid = () => crypto.randomUUID();
const field =
  "mt-1.5 block w-full min-w-0 rounded-lg border border-zinc-300 bg-white px-2 py-2 text-xs text-zinc-900 disabled:bg-zinc-100";
const newGroup = (name: string, refs: string[]): Group => ({ id: uid(), name, refs, overlay: false });
const newSource = (name: string): Source => ({
  id: uid(),
  name,
  mode: "poll",
  target: "",
  interval: 20,
  metrics: [],
});
// A different signal must not inherit the old channel's samples or buffer cursor.
function versionSignals(saved: Config, draft: Config): Config {
  const remap = new Map<string, string>();
  const sources = draft.sources.map((s) => {
    const old = saved.sources.find((x) => x.id === s.id);
    if (!old) return s;
    const changed = s.target !== old.target || s.mode !== old.mode;
    const metrics = s.metrics.map((m) => {
      const prev = old.metrics.find((x) => x.id === m.id);
      if (!prev || (!changed && prev.key === m.key && prev.unit === m.unit)) return m;
      const id = uid();
      remap.set(m.id, id);
      return { ...m, id };
    });
    return { ...s, id: changed ? uid() : s.id, metrics };
  });
  return {
    sources,
    groups: draft.groups.map((g) => ({ ...g, refs: g.refs.map((id) => remap.get(id) ?? id) })),
  };
}
type Props = { context: IpcContext; navigate: (key: "settings" | "agent") => void };

export function MonitorPage({ context, navigate }: Props) {
  const project = context.project;
  const [saved, setSaved] = useState<Config>();
  const [draft, setDraft] = useState<Config>({ sources: [], groups: [] });
  const [tab, setTab] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const daemon = useLive<Status>(context.daemon_running && project ? api + "status" : "", 2000);
  const status = context.daemon_running ? daemon.data : undefined;
  const active = status?.running;
  const dirty = saved !== draft;
  const editing = tab === 1 || tab === 2;
  useEffect(() => {
    if (!project) return;
    const controller = new AbortController();
    ipcGet<Config>(api + "config", controller.signal).then((res) => {
      if (controller.signal.aborted) return;
      if (!res.ok || !res.data) return setError(res.error || "读取监测配置失败");
      setSaved(res.data);
      setDraft(res.data);
    });
    return () => controller.abort();
  }, [project]);

  async function submit(action: "save" | "start" | "stop") {
    setBusy(true);
    setError("");
    const res = await ipcPost(api + action, {
      project,
      config: action === "save" && saved ? versionSignals(saved, draft) : undefined,
    });
    if (!res.ok) setError(res.error || "操作失败");
    else if (action === "save") {
      setSaved(res.data);
      setDraft(res.data);
      setTab(0);
    } else daemon.refresh();
    setBusy(false);
  }
  if (!project)
    return (
      <Card>
        请先绑定本机工程。 <Button onClick={() => navigate("settings")}>前往本机设置</Button>
      </Card>
    );
  return (
    <div className="space-y-4 text-xs text-zinc-700">
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <strong className="text-sm">{project}</strong>
            <Badge tone={active ? "success" : "neutral"}>
              {active
                ? status.stopping
                  ? "正在停止"
                  : "监测任务运行中"
                : context.daemon_running === false
                  ? "Daemon 未启动"
                  : status
                    ? "未采集"
                    : "状态未知"}
            </Badge>
            {saved && (
              <span>
                {saved.sources.length} 个采集组 · {channels(saved).length} 个指标
              </span>
            )}
          </div>
          {context.daemon_running === false ? (
            <Button onClick={() => navigate("agent")}>前往代理与任务启动 Daemon</Button>
          ) : (
            <Button
              variant={active ? "secondary" : "primary"}
              disabled={busy || !status || (!active && (dirty || !saved?.sources.length))}
              onClick={() => submit(active ? "stop" : "start")}
            >
              {active ? "停止采集" : "开始采集"}
            </Button>
          )}
        </div>
        {active && status.project !== project && (
          <p role="alert">当前采集工程为 {status.project}，请核对工程绑定。</p>
        )}
        {saved?.sources.map((s) => {
          const stat = status?.stats[s.id];
          return (
            stat && (
              <div key={s.id} className="mt-3 flex flex-wrap gap-x-4 gap-y-1 tabular-nums">
                <strong>{s.name}</strong>
                <span>
                  {modes[s.mode]} {stat.target}
                </span>
                <span>本次 {stat.count} 条</span>
                {s.mode === "poll" && (
                  <span title="最近最多 500 个采样间隔的平均值">
                    目标 {s.interval} ms · 平均 {stat.interval_ms != null ? `${stat.interval_ms.toFixed(2)} ms` : "—"}
                    {stat.p95_ms != null && ` · P95 ${stat.p95_ms.toFixed(2)} ms`}
                  </span>
                )}
                <span>
                  计数缺口 {stat.gaps} · 回退 {stat.resets} · 缺值 {stat.missing}
                  {stat.alarms ? ` · 超限 ${stat.alarms}` : ""}
                  {stat.captures ? ` · 抓图 ${stat.captures}` : ""}
                </span>
                <span>{stat.last ? `最近 ${timeLabel(stat.last)}` : "等待数据"}</span>
                {stat.error && <span className="text-rose-700">{stat.error}</span>}
              </div>
            )
          );
        })}
        <div className="mt-4 flex flex-wrap items-center gap-1 border-t border-zinc-100 pt-3">
          {tabs.map((t, i) => (
            <Button key={t} size="sm" variant={tab === i ? "primary" : "ghost"} onClick={() => setTab(i)}>
              {t}
            </Button>
          ))}
          {saved && dirty && <span className="ml-auto text-amber-800">配置尚未保存</span>}
        </div>
        {[error, daemon.error, status?.error].map(
          (e, i) =>
            e && (
              <p key={i} role="alert" className="mt-3 text-rose-700">
                {e}
              </p>
            ),
        )}
      </Card>
      {!saved ? (
        !error && "读取中…"
      ) : editing ? (
        <>
          <fieldset disabled={busy} className="min-w-0 space-y-4">
            {tab === 1 ? (
              <Sources config={draft} update={setDraft} active={!!active} />
            ) : (
              <Groups config={draft} update={setDraft} />
            )}
          </fieldset>
          <div className="flex flex-wrap items-center justify-end gap-3">
            <Button
              disabled={!dirty || busy}
              onClick={() => {
                setDraft(saved);
                setError("");
              }}
            >
              撤销修改
            </Button>
            <Button disabled={!dirty || busy} variant="primary" onClick={() => submit("save")}>
              保存监测配置
            </Button>
          </div>
        </>
      ) : !saved.groups.length ? (
        <Card>
          <h2 className="text-sm font-semibold">尚未配置监测指标</h2>
          <p className="my-3">先选择数据来源和属性，再按分析需求分组。同一指标可以用于多个波形组。</p>
          <Button onClick={() => setTab(1)}>配置采集组</Button>
        </Card>
      ) : (
        <MonitorPlots
          key={`${project}:${tab}`}
          project={project}
          config={saved}
          history={tab === 3}
          fps={context.desktop?.wave_fps ?? 60}
        />
      )}
    </div>
  );
}

type Editor = { config: Config; update: (config: Config) => void };
const modeHelp: Record<keyof typeof modes, string> = {
  poll: "定时读取属性：每次采样只记录数值（可用于超限标记），不抓取或关联图像；适合帧率、状态、耗时等实时变化值。",
  counter: "同步计数器：只在计数器变化时记录数值，不抓取或关联图像；可发现跳号/回退，适合按帧或按产品统计。",
  shm: "共享内存同帧：读取工程已发布的原子共享内存环，图像与指标来自同一帧；每条记录可带图像。",
  buffer: "已有采集缓存：读取环形缓存中已留存和新增的记录，不启动上游采集；每条记录可带图像。",
};
const unique = (items: Array<string | null | undefined>) =>
  Array.from(new Set(items.map((x) => String(x ?? "").trim()).filter(Boolean)));
const splitKey = (key: string): [string, string] => {
  const idx = key.indexOf(".");
  return idx > 0 ? [key.slice(0, idx), key.slice(idx + 1)] : ["", key];
};

function Sources({ config, update, active }: Editor & { active: boolean }) {
  const { sources, groups } = config;
  const [components, setComponents] = useState<string[]>([]);
  const [counter, setCounter] = useState("");
  const [counterCandidates, setCounterCandidates] = useState<string[]>([]);
  const [counterReason, setCounterReason] = useState("");
  const [schema, setSchema] = useState<{ cameras: Record<string, string[]>; rings: string[] }>({
    cameras: {},
    rings: [],
  });
  const [attrs, setAttrs] = useState<Record<string, string[]>>({});
  const cache = useRef<Record<string, string[]>>({});
  const [info, setInfo] = useState("");
  const [busy, setBusy] = useState(false);

  async function fetchAttrs(comp: string) {
    if (!comp || cache.current[comp]) return;
    const res = await ipcGet(api + "schema?host=1&component=" + encodeURIComponent(comp));
    if (!res.ok || !res.data?.attrs) return;
    cache.current = { ...cache.current, [comp]: res.data.attrs };
    setAttrs(cache.current);
  }

  async function loadHost() {
    setBusy(true);
    setInfo("正在读取宿主组件与同步计数器…");
    const res = await ipcGet(api + "schema?host=1");
    setBusy(false);
    if (!res.ok || !res.data) {
      setInfo(res.error || "读取宿主组件失败（请先启动宿主）");
      return;
    }
    setComponents(res.data.components || []);
    setCounter(res.data.counter || "");
    setCounterCandidates(res.data.counter_candidates || []);
    setCounterReason(res.data.counter_reason || "");
    setInfo(
      `发现 ${(res.data.components || []).length} 个组件` +
        (res.data.counter ? ` · 同步计数器 ${res.data.counter}` : " · 未自动发现同步计数器"),
    );
  }

  async function loadBuffers() {
    const res = await ipcGet(api + "schema");
    if (!res.ok || !res.data) return;
    const next = { cameras: res.data.cameras || {}, rings: res.data.rings || [] };
    setSchema(next);
    if (!info) {
      setInfo(`发现 ${next.rings.length} 个共享内存环，${Object.keys(next.cameras).length} 个缓存相机`);
    }
  }

  useEffect(() => {
    void loadHost();
    void loadBuffers();
    // Load available attributes for components already referenced by saved metrics.
    const comps = new Set<string>();
    for (const s of sources) {
      if (s.mode !== "poll" && s.mode !== "counter") continue;
      for (const m of s.metrics) {
        const [comp] = splitKey(m.key);
        if (comp) comps.add(comp);
      }
    }
    comps.forEach((comp) => void fetchAttrs(comp));
  }, []);

  function replace(s: Source, patch: Partial<Source>) {
    update({ ...config, sources: sources.map((x) => (x === s ? { ...s, ...patch } : x)) });
  }
  function replaceMetric(s: Source, metric: Metric, patch: Partial<Metric>) {
    replace(s, { metrics: s.metrics.map((m) => (m === metric ? { ...m, ...patch } : m)) });
  }
  function remove(s: Source, metric?: Metric) {
    const ids = new Set((metric ? [metric] : s.metrics).map((m) => m.id));
    update({
      sources: metric
        ? sources.map((x) => (x === s ? { ...s, metrics: s.metrics.filter((m) => m !== metric) } : x))
        : sources.filter((x) => x !== s),
      groups: groups.map((g) => ({ ...g, refs: g.refs.filter((id) => !ids.has(id)) })),
    });
  }
  function addMetric(s: Source) {
    const runtime = s.mode === "poll" || s.mode === "counter";
    const comp = runtime ? (components[0] || "") : "";
    void fetchAttrs(comp);
    const firstAttr = runtime
      ? (cache.current[comp]?.[0] || "")
      : s.mode === "buffer"
        ? (schema.cameras[s.target]?.[0] || "")
        : "";
    const key = runtime && comp
      ? `${comp}${firstAttr ? "." + firstAttr : "."}`
      : firstAttr;
    const m: Metric = { id: uid(), key, label: firstAttr || "", unit: "" };
    update({
      sources: sources.map((x) => (x === s ? { ...x, metrics: [...x.metrics, m] } : x)),
      groups: groups.length
        ? groups.map((g, i) => (i ? g : { ...g, refs: [...g.refs, m.id] }))
        : [newGroup("默认波形", [m.id])],
    });
  }

  return (
    <fieldset disabled={active} className="min-w-0 space-y-4">
      <Card>
        <div className="flex flex-wrap items-center gap-2">
          <Button disabled={busy} onClick={() => void loadHost()}>刷新宿主组件与计数器</Button>
          <Button disabled={busy} onClick={() => void loadBuffers()}>刷新共享内存与缓存</Button>
          {counter && <Badge tone="success">建议计数器 {counter}</Badge>}
        </div>
        <p className="mt-3 text-xs text-zinc-600">
          {active
            ? "修改采集源前请停止采集。运行中可以调整波形分组。"
            : info || "选项会从正在运行的宿主和工程缓存自动发现；没有可选宿主时仍可手动填写属性键。"}
        </p>
        {counterReason === "ambiguous_multiple_image_sources" && (
          <p className="mt-1 text-xs text-amber-800">发现多个图像源计数器，请在上方计数器下拉框明确选择。</p>
        )}
      </Card>
      {sources.map((s) => {
        const runtime = s.mode === "poll" || s.mode === "counter";
        const counterOptions = unique([counter, ...counterCandidates, s.target]);
        const ringOptions = unique([...schema.rings, s.target]);
        const cameraOptions = unique([...Object.keys(schema.cameras), s.target]);
        const bufferKeys = s.mode === "buffer" ? schema.cameras[s.target] || [] : [];
        return (
          <Card key={s.id}>
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              <label>
                采集组名称
                <input
                  className={field}
                  value={s.name}
                  onChange={(e) => replace(s, { name: e.target.value })}
                />
              </label>
              <label>
                采集方式
                <select
                  className={field}
                  value={s.mode}
                  onChange={(e) => replace(s, { mode: e.target.value as Source["mode"], target: "" })}
                >
                  {Object.entries(modes).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </select>
              </label>
              {s.mode === "counter" && (
                <label>
                  同步计数器
                  {counterOptions.length > 1 || counter ? (
                    <select
                      className={field}
                      value={s.target}
                      onChange={(e) => replace(s, { target: e.target.value })}
                    >
                      <option value="">自动发现{counter ? `（${counter}）` : ""}</option>
                      {counterOptions.map((k) => (
                        <option key={k} value={k}>{k}</option>
                      ))}
                    </select>
                  ) : (
                    <input
                      className={field}
                      value={s.target}
                      placeholder="组件.属性（留空自动发现）"
                      onChange={(e) => replace(s, { target: e.target.value })}
                    />
                  )}
                </label>
              )}
              {(s.mode === "shm" || s.mode === "buffer") && (
                <label>
                  {s.mode === "shm" ? "共享内存名称" : "缓存相机 ID"}
                  {s.mode === "buffer" && cameraOptions.length > 0 ? (
                    <select
                      className={field}
                      value={s.target}
                      onChange={(e) => replace(s, { target: e.target.value })}
                    >
                      <option value="">请选择缓存相机</option>
                      {cameraOptions.map((k) => (
                        <option key={k} value={k}>{k}</option>
                      ))}
                      {s.target && !schema.cameras[s.target] && (
                        <option value={s.target}>{s.target}（当前配置）</option>
                      )}
                    </select>
                  ) : s.mode === "shm" && ringOptions.length > 0 ? (
                    <select
                      className={field}
                      value={s.target}
                      onChange={(e) => replace(s, { target: e.target.value })}
                    >
                      <option value="">请选择共享内存环</option>
                      {ringOptions.map((k) => (
                        <option key={k} value={k}>{k}</option>
                      ))}
                    </select>
                  ) : (
                    <input
                      className={field}
                      value={s.target}
                      placeholder={s.mode === "shm" ? "未发现已发布共享内存环，可手动填写" : "未发现缓存相机，可手动填写"}
                      onChange={(e) => replace(s, { target: e.target.value })}
                    />
                  )}
                  {s.mode === "shm" && schema.rings.length === 0 && (
                    <span className="mt-1 block text-[11px] text-amber-800">当前工程没有已发布的共享内存环。</span>
                  )}
                </label>
              )}
              <label>
                读取间隔 (ms)
                <input
                  className={field}
                  type="number"
                  min={1}
                  max={60000}
                  step={1}
                  value={s.interval}
                  onChange={(e) => replace(s, { interval: Number(e.target.value) })}
                />
                <span className="mt-1 block text-[11px] text-zinc-400">支持 1–60000 ms；高频采样受宿主响应与系统计时精度影响。</span>
              </label>
            </div>
            <p className="my-3 text-zinc-600">{modeHelp[s.mode]}</p>
            {runtime && (
              <p className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-900">
                此采集方式通常只记录数值；需要逐条图像请选择「已有采集缓存」或「共享内存同帧」，或在下方设置「超限抓图属性」在超出目标时异步保存一张图像（受冷却时间限制）。
              </p>
            )}
            {runtime && (
              <div className="mb-3 grid gap-3 border-t border-zinc-100 pt-3 sm:grid-cols-2">
                <label>
                  超限抓图属性（可选）
                  <input
                    className={field}
                    list={`capture-options-${s.id}`}
                    value={s.alarm_capture_key || ""}
                    placeholder="如 图像检测器-4.输出图像；留空不抓图"
                    onChange={(e) => replace(s, { alarm_capture_key: e.target.value })}
                  />
                  <datalist id={`capture-options-${s.id}`}>
                    {unique([
                      ...components
                        .filter((c) => c.includes("检测器") || c.includes("相机"))
                        .map((c) => `${c}.输出图像`),
                      s.alarm_capture_key,
                    ]).map((k) => (
                      <option key={k} value={k} />
                    ))}
                  </datalist>
                  <span className="mt-1 block text-[11px] text-zinc-400">
                    仅 poll / counter 生效：超限时后台异步抓图并关联到触发样本，不阻塞高频采样；留空则不自动抓图。
                  </span>
                </label>
                <label>
                  抓图冷却 (ms)
                  <input
                    className={field}
                    type="number"
                    min={100}
                    max={600000}
                    step={100}
                    value={s.alarm_capture_cooldown_ms ?? 1000}
                    onChange={(e) =>
                      replace(s, { alarm_capture_cooldown_ms: Number(e.target.value) })
                    }
                  />
                  <span className="mt-1 block text-[11px] text-zinc-400">
                    两次超限抓图的最小间隔，默认 1000 ms，避免连续超限时频繁抓图。
                  </span>
                </label>
              </div>
            )}
            {s.metrics.map((m) => {
              const [compName, attrName] = splitKey(m.key);
              const compOptions = unique([...components, compName]);
              const compAttrs = attrs[compName] || [];
              const attrOptions = unique([...compAttrs, attrName]);
              const bufferMetricOptions = unique([...bufferKeys, m.key]);
              return (
                <div
                  key={m.id}
                  className="mb-3 grid grid-cols-2 items-start gap-2 lg:grid-cols-[1.3fr_1.3fr_1.2fr_.7fr_.7fr_.7fr_auto]"
                >
                  {runtime ? (
                    <>
                      <label>
                        组件
                        {compOptions.length > 0 ? (
                          <select
                            className={field}
                            value={compName}
                            onChange={(e) => {
                              const nextComp = e.target.value;
                              void fetchAttrs(nextComp);
                              const nextAttrs = cache.current[nextComp] || [];
                              const nextAttr = nextAttrs[0] || "";
                              replaceMetric(s, m, {
                                key: nextComp ? (nextAttr ? `${nextComp}.${nextAttr}` : `${nextComp}.`) : "",
                                label: m.label || nextAttr,
                              });
                            }}
                          >
                            <option value="">请选择组件</option>
                            {compOptions.map((c) => (
                              <option key={c} value={c}>{c}</option>
                            ))}
                          </select>
                        ) : (
                          <input
                            className={field}
                            value={compName}
                            placeholder="组件名称"
                            onChange={(e) =>
                              replaceMetric(s, m, { key: e.target.value ? `${e.target.value}.${attrName}` : attrName })
                            }
                          />
                        )}
                      </label>
                      <label>
                        属性
                        {attrOptions.length > 0 ? (
                          <select
                            className={field}
                            value={attrName}
                            onChange={(e) => {
                              const nextAttr = e.target.value;
                              replaceMetric(s, m, {
                                key: compName ? `${compName}.${nextAttr}` : nextAttr,
                                label: m.label || nextAttr,
                              });
                            }}
                          >
                            {!attrName && <option value="">请选择属性</option>}
                            {attrOptions.map((a) => (
                              <option key={a} value={a}>{a}</option>
                            ))}
                          </select>
                        ) : (
                          <input
                            className={field}
                            value={attrName}
                            placeholder={compName ? "读取属性中…" : "先选择组件"}
                            disabled={Boolean(compName)}
                            onChange={(e) =>
                              replaceMetric(s, m, {
                                key: compName ? `${compName}.${e.target.value}` : e.target.value,
                                label: m.label || e.target.value,
                              })
                            }
                          />
                        )}
                      </label>
                    </>
                  ) : (
                    <>
                      <label>
                        指标键
                        {s.mode === "buffer" && bufferMetricOptions.length > 0 ? (
                          <select
                            className={field}
                            value={m.key}
                            onChange={(e) => replaceMetric(s, m, { key: e.target.value, label: m.label || e.target.value })}
                          >
                            {!m.key && <option value="">请选择指标</option>}
                            {bufferMetricOptions.map((k) => (
                              <option key={k} value={k}>{k}</option>
                            ))}
                          </select>
                        ) : (
                          <input
                            className={field}
                            value={m.key}
                            placeholder={s.mode === "shm" ? "共享内存 JSON 字段名" : "请选择缓存相机后自动列出指标"}
                            onChange={(e) => replaceMetric(s, m, { key: e.target.value, label: m.label || e.target.value })}
                          />
                        )}
                      </label>
                      <label>
                        数据来源
                        <input className={field} disabled value={s.mode === "shm" ? "共享内存同帧" : `缓存相机 ${s.target || "-"}`} />
                      </label>
                    </>
                  )}
                  <label>
                    显示名称
                    <input
                      className={field}
                      value={m.label}
                      placeholder={attrName || m.key}
                      onChange={(e) => replaceMetric(s, m, { label: e.target.value })}
                    />
                  </label>
                  <label>
                    单位
                    <input
                      className={field}
                      value={m.unit}
                      placeholder="如 ms"
                      onChange={(e) => replaceMetric(s, m, { unit: e.target.value })}
                    />
                  </label>
                  {(["low", "high"] as const).map((k, i) => (
                    <label key={k}>
                      {i === 0 ? "下限" : "上限"}
                      <input
                        className={field}
                        type="number"
                        step="any"
                        value={m[k] ?? ""}
                        onChange={(e) =>
                          replaceMetric(s, m, {
                            [k]: e.target.value === "" ? undefined : Number(e.target.value),
                          })
                        }
                      />
                    </label>
                  ))}
                  <button className="mt-5 p-2 hover:text-rose-700" aria-label="移除指标" onClick={() => remove(s, m)}>
                    <Trash2 size={16} />
                  </button>
                </div>
              );
            })}
            <div className="flex justify-between">
              <Button size="sm" onClick={() => addMetric(s)}>
                添加指标
              </Button>
              <Button size="sm" variant="ghost" onClick={() => remove(s)}>
                移除采集组
              </Button>
            </div>
          </Card>
        );
      })}
      <Button
        onClick={() => update({ ...config, sources: [...sources, newSource(`采集组 ${sources.length + 1}`)] })}
      >
        <Plus size={15} />
        添加采集组
      </Button>
    </fieldset>
  );
}

function Groups({ config, update }: Editor) {
  const metrics = channels(config);
  const groups = config.groups;
  function replace(g: Group, patch: Partial<Group>) {
    update({ ...config, groups: groups.map((x) => (x === g ? { ...x, ...patch } : x)) });
  }
  return (
    <>
      {!metrics.length && <p>请先在采集配置中添加指标。</p>}
      {groups.map((g) => (
        <Card key={g.id}>
          <div className="flex flex-wrap items-end gap-4">
            <label>
              波形组名称
              <input className={field} value={g.name} onChange={(e) => replace(g, { name: e.target.value })} />
            </label>
            <label>
              默认视图
              <select
                className={field}
                value={Number(g.overlay)}
                onChange={(e) => replace(g, { overlay: e.target.value === "1" })}
              >
                <option value="0">上下分图</option>
                <option value="1">同单位叠加</option>
              </select>
            </label>
            <Button
              variant="ghost"
              onClick={() => update({ ...config, groups: groups.filter((x) => x !== g) })}
            >
              移除分组
            </Button>
          </div>
          <div className="mt-4 grid gap-2 sm:grid-cols-2">
            {metrics.map((m) => (
              <label key={m.id} className="flex items-center gap-2 py-1">
                <input
                  type="checkbox"
                  checked={g.refs.includes(m.id)}
                  onChange={(e) =>
                    replace(g, {
                      refs: e.target.checked ? [...g.refs, m.id] : g.refs.filter((r) => r !== m.id),
                    })
                  }
                />
                {m.origin} / {m.label || "未命名指标"} {m.unit}{" "}
                {g.refs.includes(m.id) && `· 第 ${g.refs.indexOf(m.id) + 1} 条`}
              </label>
            ))}
          </div>
        </Card>
      ))}
      <Button
        onClick={() => update({ ...config, groups: [...groups, newGroup(`波形组 ${groups.length + 1}`, [])] })}
      >
        <Plus size={15} />
        添加波形组
      </Button>
    </>
  );
}
