import { useState } from "react";
import type { HubEnvironmentItem, HubRepoItem, HubRunnerItem, RunnerStatusData } from "../types";
import { HubWorkspaceView } from "./HubWorkspaceView";
import { SegmentedPill } from "./Primitives";
import { RunnersJobsView } from "./RunnersJobsView";

export function CollabStudio({
  repos,
  envs,
  runners,
  localRunner,
  onRefreshHub,
  onRefreshRunner,
  onRequestPreview,
  onNotify,
}: {
  repos: HubRepoItem[];
  envs: HubEnvironmentItem[];
  runners: HubRunnerItem[];
  localRunner: RunnerStatusData | null;
  onRefreshHub: () => void;
  onRefreshRunner: () => void;
  onRequestPreview: (title: string, subtitle: string, endpoint: string, body: Record<string, unknown>, onDone?: () => void) => void;
  onNotify: (msg: string, tone?: "ok" | "error") => void;
}) {
  const [section, setSection] = useState<"hub" | "runners">("hub");

  return (
    <div className="h-full flex flex-col gap-3 overflow-hidden">
      <div className="flex items-center justify-between shrink-0">
        <SegmentedPill
          layoutId="collab-top-switch"
          value={section}
          onChange={setSection}
          options={[
            { value: "hub", label: "仓库、知识与部署" },
            { value: "runners", label: "执行节点与远程任务" },
          ]}
        />
        <span className="text-[12px] text-[#6B7280]">
          {repos.length} 个仓库 · {envs.length} 个环境 · {runners.length} 个节点
        </span>
      </div>

      <div className="flex-1 min-h-0 overflow-hidden">
        {section === "hub" ? (
          <HubWorkspaceView
            repos={repos}
            envs={envs}
            onRefreshHub={onRefreshHub}
            onRequestPreview={onRequestPreview}
            onNotify={onNotify}
          />
        ) : (
          <RunnersJobsView
            repos={repos}
            runners={runners}
            localRunner={localRunner}
            onRefreshRunner={onRefreshRunner}
            onRefreshHub={onRefreshHub}
            onRequestPreview={onRequestPreview}
            onNotify={onNotify}
          />
        )}
      </div>
    </div>
  );
}
