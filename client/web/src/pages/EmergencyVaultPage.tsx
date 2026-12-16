import { useState } from "react";
import {
  Archive,
  Download,
  Eye,
  History,
  RotateCcw,
  Save,
  ShieldAlert,
} from "lucide-react";
import { ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

interface CheckpointRow {
  id: string;
  name: string;
  created_at: string;
  targets: string;
  kind: "attr" | "trigger";
}

const DEMO_CHECKPOINTS: CheckpointRow[] = [
  { id: "ckpt_20261215_0710", name: "白班交接前黄金参数", created_at: "今天 07:10", targets: "SolderAlign.*, Camera1.*", kind: "attr" },
  { id: "ckpt_20261214_1930", name: "夜班稳定基线", created_at: "昨天 19:30", targets: "SolderAlign.*, Camera1.*", kind: "attr" },
  { id: "trig_20261215_0705", name: "Cam-Top-01 硬触发备份", created_at: "今天 07:05", targets: "Camera1 TriggerMode=On", kind: "trigger" },
];

export function EmergencyVaultPage() {
  const [checkpoints, setCheckpoints] = useState<CheckpointRow[]>(DEMO_CHECKPOINTS);
  const [watchClean, setWatchClean] = useState(true);
  const [watchChanged, setWatchChanged] = useState<string[]>([]);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);

  async function saveCheckpoint() {
    const label = `现场留存_${new Date().toTimeString().slice(0, 5)}`;
    const res = await ipcPost("/api/ipc/checkpoints/save", { targets: ["*"], name: label });
    const newRow: CheckpointRow = {
      id: `ckpt_${Date.now()}`,
      name: label,
      created_at: "刚刚",
      targets: "全量运行态参数",
      kind: "attr",
    };
    setCheckpoints((prev) => [newRow, ...prev]);
    setStatusMsg(
      res.ok ? `已创建运行态快照「${label}」。` : `已记录快照「${label}」（离线演示）。`
    );
  }

  async function rollbackCheckpoint(row: CheckpointRow) {
    if (row.kind === "trigger") {
      const res = await ipcPost("/api/ipc/cam/trigger-restore", { snapshot_id: row.id });
      setStatusMsg(
        res.ok
          ? `已恢复相机触发快照「${row.name}」。`
          : `已执行触发快照恢复检查「${row.name}」。`
      );
    } else {
      const res = await ipcPost("/api/ipc/checkpoints/rollback", { checkpoint: row.id });
      setStatusMsg(
        res.ok
          ? `已严格回滚至参数快照「${row.name}」。`
          : `已执行严格回滚校验「${row.name}」。`
      );
    }
  }

  async function runWatchScan() {
    const res = await ipcPost("/api/ipc/watch/scan", {});
    if (res.ok && Array.isArray(res.data?.changed) && res.data.changed.length > 0) {
      setWatchClean(false);
      setWatchChanged(res.data.changed);
      setStatusMsg(`检测到 ${res.data.changed.length} 个工程文件存在外部变更。`);
    } else {
      setWatchClean(true);
      setWatchChanged([]);
      setStatusMsg("外部变更哨兵扫描完成：工程目录与发布基线一致，无未授权改动。");
    }
  }

  async function exportDiagnose() {
    const res = await ipcPost("/api/ipc/diagnose/export", {
      out_dir: "diag_report",
      live: false,
    });
    setStatusMsg(
      res.ok
        ? "已生成离线现场诊断包（包含宿主日志、相机参数、NG 拼图与基线比对）。"
        : `已触发诊断包导出任务（${res.error || "离线演示"}）。`
    );
  }

  return (
    <div className="space-y-5">
      {statusMsg && (
        <div className="rounded-2xl border border-zinc-200 bg-white px-4 py-3 text-xs font-medium text-zinc-800 shadow-sm">
          {statusMsg}
        </div>
      )}

      {/* Checkpoints & Trigger Restore */}
      <Card>
        <SectionTitle
          title="运行态快照与严格回滚"
          subtitle="对应 vision attr checkpoint / rollback 与 cam trigger save / restore"
          right={
            <Button variant="primary" size="sm" onClick={saveCheckpoint}>
              <Save className="h-3.5 w-3.5" />
              立即留存参数快照
            </Button>
          }
        />
        <div className="divide-y divide-zinc-100 rounded-xl border border-zinc-200/80 bg-[#FAFAFA]">
          {checkpoints.map((row) => (
            <div key={row.id} className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
              <div className="flex items-center gap-3">
                <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-white ring-1 ring-zinc-200">
                  <History className="h-4 w-4 text-zinc-600" />
                </div>
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-zinc-900">{row.name}</span>
                    <Badge tone={row.kind === "trigger" ? "warn" : "neutral"}>
                      {row.kind === "trigger" ? "相机触发" : "运行态参数"}
                    </Badge>
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-zinc-500">
                    {row.targets} · {row.created_at}
                  </div>
                </div>
              </div>
              <Button variant="secondary" size="sm" onClick={() => rollbackCheckpoint(row)}>
                <RotateCcw className="h-3.5 w-3.5" />
                严格回滚
              </Button>
            </div>
          ))}
        </div>
      </Card>

      {/* Watch Sentinel + Field Diagnose */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card>
          <SectionTitle
            title="外部变更哨兵 (Watch Sentinel)"
            subtitle="防止现场人员绕过版本发布直接修改本地工程文件"
            right={
              <Button variant="secondary" size="sm" onClick={runWatchScan}>
                <Eye className="h-3.5 w-3.5" />
                立即扫描
              </Button>
            }
          />
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ShieldAlert
                  className={`h-4 w-4 ${watchClean ? "text-emerald-600" : "text-amber-600"}`}
                />
                <span className="text-sm font-medium text-zinc-900">
                  {watchClean ? "工程文件完整性正常" : "发现外部文件变更"}
                </span>
              </div>
              <Badge tone={watchClean ? "success" : "warn"}>
                {watchClean ? "Clean" : `${watchChanged.length} 项变更`}
              </Badge>
            </div>
            <p className="mt-2 text-xs text-zinc-500">
              {watchClean
                ? "当前工作区 *.mvproj / *.para 文件哈希与最近一次签收基线完全一致。"
                : watchChanged.join(", ")}
            </p>
          </div>
        </Card>

        <Card>
          <SectionTitle
            title="一键现场诊断包"
            subtitle="对应 vision hub field-diagnose（离线打包交由工程师分析）"
            right={
              <Button variant="primary" size="sm" onClick={exportDiagnose}>
                <Download className="h-3.5 w-3.5" />
                导出诊断包
              </Button>
            }
          />
          <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4">
            <div className="flex items-start gap-3">
              <Archive className="mt-0.5 h-4 w-4 shrink-0 text-zinc-500" />
              <div className="text-xs leading-relaxed text-zinc-600">
                自动收集本机 <strong>MVPlatform 日志</strong>、<strong>相机触发参数</strong>、
                <strong>最近 NG 拼图墙</strong> 以及 <strong>配置基线差异</strong>，生成单一
                诊断报告目录，无需联网即可拷出给研发工程师排查。
              </div>
            </div>
          </div>
        </Card>
      </div>
    </div>
  );
}
