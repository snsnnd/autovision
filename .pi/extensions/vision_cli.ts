import { spawn } from "node:child_process";
import { join } from "node:path";
import { Type } from "typebox";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const SkillParams = Type.Object({
  action: Type.Union([Type.Literal("list"), Type.Literal("show"), Type.Literal("context")]),
  topic: Type.Optional(Type.String()),
  project: Type.Optional(Type.String()),
});

const ReadParams = Type.Object({
  args: Type.Array(Type.String(), { minItems: 1, maxItems: 32 }),
});

const ALLOWED_READ_ROOTS = new Set(["algo", "comp", "project", "route", "diagnose", "doctor", "host", "skill", "runtime"]);

function runVcli(root: string, argv: string[]): Promise<{ ok: boolean; stdout: string; stderr: string; code: number }> {
  const py = process.env.VISIONCLI_PYTHON || "python";
  return new Promise((resolve) => {
    const child = spawn(py, ["-m", "vision_cli", ...argv, "--json"], {
      cwd: root,
      env: { ...process.env, PYTHONUNBUFFERED: "1" },
      shell: false,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    let stdout = "";
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (d: string) => { stdout += d; });
    child.stderr.on("data", (d: string) => { stderr += d; });
    child.on("close", (code) => {
      resolve({ ok: code === 0, stdout, stderr, code: code ?? 1 });
    });
  });
}

export default function visionHarnessExtension(pi: ExtensionAPI) {
  pi.registerTool({
    name: "vcli_skill",
    label: "VisionCLI Skill",
    description: "Progressive-disclosure VisionCLI knowledge: action='list' | 'show' (topic) | 'context' (optional project).",
    parameters: SkillParams,
    executionMode: "sequential",
    async execute(_id, params: { action: string; topic?: string; project?: string }, _sig, _upd, ctx: ExtensionContext) {
      const root = process.env.VISIONCLI_ROOT || ctx.cwd || join(".");
      const argv = ["skill", params.action];
      if (params.action === "show" && params.topic) argv.push(params.topic);
      if (params.action === "context" && params.project) argv.push("--project", params.project);
      const res = await runVcli(root, argv);
      return { content: [{ type: "text", text: res.stdout || res.stderr }], details: res };
    },
  });

  pi.registerTool({
    name: "vcli_read",
    label: "VisionCLI Read",
    description: "Run read-only VisionCLI inspection commands (algo/comp/project/route/diagnose/host status).",
    parameters: ReadParams,
    executionMode: "sequential",
    async execute(_id, params: { args: string[] }, _sig, _upd, ctx: ExtensionContext) {
      const root = process.env.VISIONCLI_ROOT || ctx.cwd || join(".");
      const head = (params.args[0] || "").toLowerCase();
      if (!ALLOWED_READ_ROOTS.has(head)) {
        return {
          content: [{ type: "text", text: JSON.stringify({ ok: false, error: `Command domain '${head}' is not allowed in read-only tool` }) }],
        };
      }
      const res = await runVcli(root, params.args);
      return { content: [{ type: "text", text: res.stdout || res.stderr }], details: res };
    },
  });
}
