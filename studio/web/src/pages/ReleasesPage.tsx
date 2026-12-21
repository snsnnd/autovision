import React, { useState } from "react";
import {
  ArrowRight,
  GitCommitHorizontal,
  Lock,
  Rocket,
  RotateCcw,
  Server,
} from "lucide-react";
import { ReleasesData, StudioContext } from "../core/api";
import { Badge, Button, Card, EmptyState, SectionTitle } from "../components/ui";

export function ReleasesPage({
  releases,
  context,
}: {
  releases: ReleasesData | null;
  context: StudioContext | null;
}) {
  const versions = releases?.versions || [];
  const envs = releases?.environments || [];
  const hubError = releases?.hub_error || "";
  const [selectedVer, setSelectedVer] = useState<string>("");

  const activeVersion =
    versions.find((v) => v.version === selectedVer) || versions[0] || null;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-900">
            产线发布与历史版本 · {releases?.project || context?.active_project || "当前工程"}
          </h1>
          <p className="mt-1 text-xs text-zinc-500">
            追踪当前工程的所有历史发布版本、逐项核对每版参数/脚本改动明细，并向目标工控机下发或一键回滚
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone="dark">{versions.length} 个历史版本</Badge>
          <Badge tone="neutral">{envs.length} 台产线工控机</Badge>
        </div>
      </div>

      {hubError && (
        <div className="rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-800">
          Hub 连接提示：{hubError}
        </div>
      )}

      {/* Main Split: Left Version History Timeline | Right Selected Version Diff / Changes */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <Card className="xl:col-span-5">
          <SectionTitle
            title="历史版本时间线"
            subtitle="点选任意版本查看详细改动内容"
            right={
              <Badge tone="neutral">
                <GitCommitHorizontal className="h-3 w-3" />
                Releases
              </Badge>
            }
          />
          {versions.length === 0 ? (
            <EmptyState
              title="暂无历史发布版本"
              description="在「项目管理」页推送版本到 Hub 后，所有历史版本将按时间倒序记录在此。"
            />
          ) : (
            <div className="space-y-2.5 max-h-[380px] overflow-y-auto pr-1">
              {versions.map((ver, idx) => {
                const selected = activeVersion?.version === ver.version;
                return (
                  <button
                    key={ver.version}
                    type="button"
                    onClick={() => setSelectedVer(ver.version)}
                    className={`w-full rounded-2xl border p-3.5 text-left transition-colors ${
                      selected
                        ? "border-zinc-900 bg-zinc-900 text-white shadow-sm"
                        : "border-zinc-200/80 bg-zinc-50/70 text-zinc-900 hover:bg-zinc-100/80"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs font-bold">{ver.version}</span>
                        {idx === 0 && (
                          <span
                            className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                              selected
                                ? "bg-emerald-500/20 text-emerald-200"
                                : "bg-emerald-50 text-emerald-700"
                            }`}
                          >
                            最新
                          </span>
                        )}
                      </div>
                      <span
                        className={`text-[11px] ${
                          selected ? "text-zinc-300" : "text-zinc-400"
                        }`}
                      >
                        {ver.published_at}
                      </span>
                    </div>
                    <p
                      className={`mt-1.5 text-xs leading-relaxed ${
                        selected ? "text-zinc-200" : "text-zinc-600"
                      }`}
                    >
                      {ver.summary}
                    </p>
                    <div className="mt-2 flex flex-wrap items-center gap-1.5">
                      <span
                        className={`text-[10px] ${
                          selected ? "text-zinc-400" : "text-zinc-500"
                        }`}
                      >
                        发布人：{ver.author}
                      </span>
                      {ver.deployed_to.map((ipc) => (
                        <span
                          key={ipc}
                          className={`rounded-md px-1.5 py-0.5 text-[10px] font-medium ${
                            selected
                              ? "bg-white/15 text-white"
                              : "bg-white text-zinc-700 border border-zinc-200"
                          }`}
                        >
                          {ipc}
                        </span>
                      ))}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </Card>

        <Card className="xl:col-span-7">
          <SectionTitle
            title={
              activeVersion
                ? `版本改动明细 · ${activeVersion.version}`
                : "版本改动明细"
            }
            subtitle={
              activeVersion
                ? `${activeVersion.author} 发布于 ${activeVersion.published_at}`
                : "请在左侧选择一个历史版本"
            }
            right={
              activeVersion && (
                <div className="flex items-center gap-2">
                  <Button size="sm" variant="secondary">
                    <RotateCcw className="h-3.5 w-3.5" />
                    回滚到此版
                  </Button>
                  <Button size="sm" variant="primary">
                    <Rocket className="h-3.5 w-3.5" />
                    下发至产线
                  </Button>
                </div>
              )
            }
          />

          {!activeVersion ? (
            <EmptyState
              title="未选择版本"
              description="选择左侧历史版本后，可查看该版本的算法参数、脚本与路由改动详情。"
            />
          ) : activeVersion.changes.length === 0 ? (
            <div className="rounded-2xl border border-zinc-200/80 bg-zinc-50/70 p-4 text-xs text-zinc-600">
              {activeVersion.summary || "该版本未附带结构化字段改动明细。"}
            </div>
          ) : (
            <div className="space-y-2.5">
              {activeVersion.changes.map((chg, idx) => (
                <div
                  key={idx}
                  className="rounded-xl border border-zinc-200/80 bg-[#FAF9F6] p-3.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <Badge
                        tone={
                          chg.kind === "script"
                            ? "info"
                            : chg.kind === "param"
                            ? "warn"
                            : "neutral"
                        }
                      >
                        {chg.kind}
                      </Badge>
                      <span className="font-mono text-xs font-semibold text-zinc-900">
                        {chg.scope} · {chg.target}
                      </span>
                    </div>
                  </div>
                  <div className="mt-2.5 flex flex-wrap items-center gap-2 font-mono text-xs">
                    <span className="rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1 text-rose-700 line-through">
                      {chg.before}
                    </span>
                    <ArrowRight className="h-3.5 w-3.5 text-zinc-400" />
                    <span className="rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1 font-semibold text-emerald-800">
                      {chg.after}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>

      {/* Fleet Alignment Table */}
      <Card>
        <SectionTitle
          title="产线工控机版本对齐状态"
          subtitle="实时核对每台工控机当前运行的版本、通信通道与生产冻结保护状态"
          right={
            <Badge tone="neutral">
              <Server className="h-3 w-3" />
              协议解耦通道
            </Badge>
          }
        />
        {envs.length === 0 ? (
          <EmptyState
            title="暂无已注册的产线工控机"
            description="连接 Hub 服务端后，各工控机运行的版本与冻结状态将同步展示。"
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-zinc-200 text-zinc-500">
                  <th className="py-2.5 pr-4 font-medium">工控机节点</th>
                  <th className="py-2.5 pr-4 font-medium">当前运行版本</th>
                  <th className="py-2.5 pr-4 font-medium">控制通道</th>
                  <th className="py-2.5 pr-4 font-medium">生产冻结</th>
                  <th className="py-2.5 font-medium">在线状态</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {envs.map((env, i) => {
                  const frozen = Boolean(env.frozen || env.production_freeze);
                  const online = env.online !== false && env.status !== "offline";
                  return (
                    <tr key={String(env.id || env.name || i)} className="hover:bg-zinc-50/70">
                      <td className="py-3 pr-4 font-semibold text-zinc-900">
                        {String(env.name || env.env_id || `ipc-${i + 1}`)}
                      </td>
                      <td className="py-3 pr-4 font-mono text-zinc-800">
                        {String(env.version || env.release_version || "-")}
                      </td>
                      <td className="py-3 pr-4 text-zinc-600">
                        {String(env.transport || "hub_runner_lease")}
                      </td>
                      <td className="py-3 pr-4">
                        {frozen ? (
                          <Badge tone="warn">
                            <Lock className="h-3 w-3" />
                            已冻结只读
                          </Badge>
                        ) : (
                          <Badge tone="neutral">允许发布</Badge>
                        )}
                      </td>
                      <td className="py-3">
                        <Badge tone={online ? "success" : "danger"}>
                          {online ? "在线" : "离线"}
                        </Badge>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}
