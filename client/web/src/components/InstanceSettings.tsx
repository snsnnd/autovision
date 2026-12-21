import { useState } from "react";
import { IpcContext, ipcGet, ipcPost, switchInstance } from "../core/api";
import { Button } from "./ui";

const field = "min-w-0 flex-1 rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm";

export function InstanceSettings({ context, refresh }: { context: IpcContext; refresh: () => void }) {
  const [path, setPath] = useState("");
  const [paths, setPaths] = useState<string[]>([]);
  const [name, setName] = useState("");
  const [project, setProject] = useState(context.project);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const current = context.instances?.find(i => i.id === context.instance_id);
  async function run(action: "discover" | "add" | "save" | "remove") {
    setBusy(true);
    setMessage("");
    const res = action === "discover" ? await ipcGet("/api/ipc/instances/discover")
      : action === "remove" ? await ipcPost("/api/ipc/instances/remove", { id: current?.id })
      : action === "add" ? await ipcPost("/api/ipc/instances/add", { bin_dir: path, name })
      : await ipcPost("/api/ipc/settings/save", { locked_project: project });
    setBusy(false);
    if (!res.ok) return setMessage(res.error || "操作失败");
    if (action === "add") return switchInstance(res.data.id);
    if (action === "remove") return switchInstance("main");
    if (action === "discover") {
      setPaths(res.data);
      setPath(res.data[0] || "");
      if (!res.data.length) setMessage("未发现其他 MVP，请填写安装目录。");
    } else {
      refresh();
      setMessage("已保存工程绑定");
    }
  }
  return <section className="mb-5 space-y-3 rounded-2xl border border-zinc-200 bg-white p-5">
    <h2 className="text-sm font-semibold">MVP 实例</h2>
    <div className="flex flex-wrap gap-2">
      {context.instances?.map(i => <Button key={i.id} variant={i === current ? "primary" : "secondary"}
        disabled={i === current} onClick={() => switchInstance(i.id)}>
        {i.id === "main" ? "主实例 · " : ""}{i.name} / {i.project || "未绑定"}
      </Button>)}
    </div>
    {current && current.id !== "main" && <>
      <p className="break-all text-xs text-zinc-600">{current.bin_dir} · 设备接入及 Runner 由主实例管理</p>
      <div className="flex gap-2">
        <select aria-label="绑定工程" className={field} value={project} onChange={e => setProject(e.target.value)}>
          <option value="">未绑定</option>
          {context.paths?.detected_projects.map(p => <option key={p}>{p}</option>)}
        </select>
        <Button disabled={busy || project === context.project} onClick={() => run("save")}>保存绑定</Button>
        <Button variant="secondary" disabled={busy} onClick={() => run("remove")}>移除实例（保留文件）</Button>
      </div>
    </>}
    <div className="flex flex-wrap gap-2 border-t border-zinc-100 pt-3">
      <input className={field} aria-label="新实例名称" placeholder="实例名称（可选）" value={name} onChange={e => setName(e.target.value)} />
      <input className={`${field} basis-64`} aria-label="新实例目录" list="bins" placeholder="包含 MVPlatform.exe 的目录" value={path} onChange={e => setPath(e.target.value)} />
      <datalist id="bins">{paths.map(p => <option key={p} value={p} />)}</datalist>
      <Button variant="secondary" disabled={busy} onClick={() => run("discover")}>查找其他 MVP</Button>
      <Button disabled={busy || !path.trim()} onClick={() => run("add")}>添加实例</Button>
    </div>
    {message && <p role="status" className="text-sm text-zinc-700">{message}</p>}
  </section>;
}
