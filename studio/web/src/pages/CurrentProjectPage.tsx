import React from "react";
import { Code2, Cpu, FlaskConical, GitBranch, HardDrive, Layers } from "lucide-react";
import { CurrentProjectData } from "../core/api";
import { Badge, Card, EmptyState, SectionTitle } from "../components/ui";

export function CurrentProjectPage({
  activeProject,
  data,
}: {
  activeProject: string;
  data: CurrentProjectData | null;
}) {
  const info = data?.info || {};
  const routes = data?.routes || [];
  const bindings = data?.machine_bindings || [];
  const scripts = data?.scripts || [];
  const studies = data?.studies || [];
  const algos = data?.algos || [];

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-900">
            当前工程工作台 · {activeProject || "未选择工程"}
          </h1>
          <p className="mt-1 text-xs text-zinc-500">
            聚焦当前工程的组件拓扑、硬件隔离绑定、脚本资产与参数寻优实验
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone="dark">{algos.length} 可用算子</Badge>
          <Badge tone="neutral">{scripts.length} 个脚本</Badge>
          <Badge tone="info">{studies.length} 组寻优实验</Badge>
        </div>
      </div>

      {/* KPI Summary */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <Card>
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-zinc-500">工程算法组件</span>
            <Layers className="h-4 w-4 text-zinc-400" />
          </div>
          <div className="mt-2 text-2xl font-semibold text-zinc-900">
            {info.component_count ?? (info.components?.length || 0)}
          </div>
        </Card>
        <Card>
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-zinc-500">图像数据路由</span>
            <GitBranch className="h-4 w-4 text-zinc-400" />
          </div>
          <div className="mt-2 text-2xl font-semibold text-zinc-900">{routes.length}</div>
        </Card>
        <Card>
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-zinc-500">硬件隔离绑定项</span>
            <HardDrive className="h-4 w-4 text-zinc-400" />
          </div>
          <div className="mt-2 text-2xl font-semibold text-zinc-900">{bindings.length}</div>
        </Card>
      </div>

      {/* Scripts & Studies */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <Card className="xl:col-span-6">
          <SectionTitle
            title="当前工程脚本 (Scripts)"
            subtitle="支持本地语法检查、压测与 Agent 自动修改"
            right={
              <Badge tone="neutral">
                <Code2 className="h-3 w-3" />
                script_list
              </Badge>
            }
          />
          {scripts.length === 0 ? (
            <EmptyState
              title="当前工程未检出脚本"
              description="当前项目内的 Python / Lua 后处理脚本会集中展示在此。"
            />
          ) : (
            <div className="space-y-2">
              {scripts.map((s, idx) => (
                <div
                  key={idx}
                  className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-zinc-50/70 px-3.5 py-2.5"
                >
                  <div className="min-w-0">
                    <div className="truncate font-mono text-xs font-semibold text-zinc-900">
                      {String(s.name || s.path || `script_${idx}`)}
                    </div>
                    {s.component && (
                      <div className="text-[11px] text-zinc-500">
                        绑定组件：{String(s.component)}
                      </div>
                    )}
                  </div>
                  <Badge tone="neutral">{String(s.lang || "Python")}</Badge>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card className="xl:col-span-6">
          <SectionTitle
            title="参数寻优实验 (Studies)"
            subtitle="Agent 自动调参与离线回放的历史寻优记录"
            right={
              <Badge tone="info">
                <FlaskConical className="h-3 w-3" />
                study_list
              </Badge>
            }
          />
          {studies.length === 0 ? (
            <EmptyState
              title="暂无寻优实验"
              description="当 Agent 执行 algo_auto_tune 后，实验指标与最优参数快照会记录于此。"
            />
          ) : (
            <div className="space-y-2">
              {studies.map((st, idx) => (
                <div
                  key={idx}
                  className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-zinc-50/70 px-3.5 py-2.5"
                >
                  <div className="min-w-0">
                    <div className="truncate text-xs font-semibold text-zinc-900">
                      {String(st.name || st.study_id || `study_${idx}`)}
                    </div>
                    <div className="text-[11px] text-zinc-500">
                      试验次数：{String(st.trials_count ?? st.trials?.length ?? 0)} · 指标：
                      {String(st.metric || "score")}
                    </div>
                  </div>
                  <Badge tone="success">
                    <Cpu className="h-3 w-3" />
                    {String(st.best_value ?? "已完成")}
                  </Badge>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>

      {/* Routes & Machine Bindings */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <Card className="xl:col-span-7">
          <SectionTitle
            title="数据路由链路 (Routes)"
            subtitle="当前工程内组件间的数据流向"
          />
          {routes.length === 0 ? (
            <EmptyState
              title="暂无路由链路"
              description="选择已解析的本地工程后，系统将展示全部组件连接关系。"
            />
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-zinc-200 text-zinc-500">
                    <th className="py-2 pr-3 font-medium">源组件</th>
                    <th className="py-2 pr-3 font-medium">目标组件</th>
                    <th className="py-2 font-medium">端口</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-100">
                  {routes.slice(0, 20).map((r, i) => (
                    <tr key={i} className="hover:bg-zinc-50/70">
                      <td className="py-2 pr-3 font-mono text-zinc-800">
                        {String(r.source || r.from || "-")}
                      </td>
                      <td className="py-2 pr-3 font-mono text-zinc-800">
                         {String(r.targets?.join(", ") || r.target || r.to || "-")}
                      </td>
                      <td className="py-2 text-zinc-600">
                        {String(r.port || r.field || r.type || "-")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        <Card className="xl:col-span-5">
          <SectionTitle
            title="工控机硬件绑定 (Machine Bindings)"
            subtitle="下发到不同工控机时自动隔离保护，防止覆盖相机 SN / PLC 地址"
          />
          {bindings.length === 0 ? (
            <EmptyState
              title="未检测到硬件绑定项"
              description="包含相机序列号、PLC IP 或本地目录的配置会自动归入此隔离区。"
            />
          ) : (
            <div className="space-y-2">
              {bindings.map((b) => (
                <div
                  key={b}
                  className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-zinc-50/70 px-3 py-2"
                >
                  <span className="font-mono text-xs text-zinc-800">{b}</span>
                  <Badge tone="warn">发布时保留机台原值</Badge>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}
