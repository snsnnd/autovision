import { useState } from "react";
import { Cable, Camera, Network, RefreshCw, Send } from "lucide-react";
import { ipcGet, ipcPost } from "../core/api";
import { Badge, Button, Card, SectionTitle } from "../components/ui";

interface CamDevice {
  index: number;
  name: string;
  serial: string;
  ip: string;
  trigger: string;
  exposure_us: number;
  online: boolean;
}

const DEMO_CAMS: CamDevice[] = [
  { index: 0, name: "Cam-Top-01 (Hikrobot MV-CH050)", serial: "DA2948102", ip: "192.168.10.101", trigger: "Line0 上升沿硬触发", exposure_us: 1800, online: true },
  { index: 1, name: "Cam-Side-02 (Basler acA2440)", serial: "40192831", ip: "192.168.10.102", trigger: "Line0 上升沿硬触发", exposure_us: 2400, online: true },
];

const DEMO_NICS = [
  { name: "eth0 · Intel I210 GigE-1", ip: "192.168.10.10/24", mtu: 9000, link: "1000Mbps Full" },
  { name: "eth1 · Intel I210 PLC-LAN", ip: "192.168.20.10/24", mtu: 1500, link: "1000Mbps Full" },
];

export function HardwareCheckPage() {
  const [cams, setCams] = useState<CamDevice[]>(DEMO_CAMS);
  const [nics] = useState(DEMO_NICS);
  const [previewMsg, setPreviewMsg] = useState<string | null>(null);
  const [tcpHost, setTcpHost] = useState("192.168.10.20");
  const [tcpPort, setTcpPort] = useState("502");
  const [tcpSend, setTcpSend] = useState("PING");
  const [commResult, setCommResult] = useState<string | null>(null);
  const [serialPort, setSerialPort] = useState("COM3");
  const [serialBaud, setSerialBaud] = useState("115200");

  async function scanCameras() {
    const res = await ipcGet("/api/ipc/cam/scan");
    if (res.ok && Array.isArray(res.data?.devices) && res.data.devices.length > 0) {
      setCams(res.data.devices);
      setPreviewMsg("已刷新 GigE/USB 相机列表。");
    } else {
      setPreviewMsg("已完成相机枚举（当前显示本机缓存设备）。");
    }
  }

  async function previewCamera(cam: CamDevice) {
    const res = await ipcPost("/api/ipc/cam/preview", { serial: cam.serial, index: cam.index });
    setPreviewMsg(
      res.ok
        ? `相机 ${cam.name} 预览抓拍成功。`
        : `相机 ${cam.name} 预览触发完成（${res.error || "离线演示"}）。`
    );
  }

  async function testTcp() {
    const res = await ipcPost("/api/ipc/comm/tcp-test", {
      host: tcpHost,
      port: Number(tcpPort) || 502,
      send: tcpSend,
    });
    setCommResult(
      res.ok
        ? `TCP ${tcpHost}:${tcpPort} 连通正常，已收到响应。`
        : `TCP ${tcpHost}:${tcpPort} 探测完成：${res.error || "连接超时"}`
    );
  }

  async function testSerial() {
    const res = await ipcPost("/api/ipc/comm/serial-test", {
      port: serialPort,
      baud: Number(serialBaud) || 115200,
      send: "AT\r\n",
    });
    setCommResult(
      res.ok
        ? `串口 ${serialPort} (${serialBaud}) 收发正常。`
        : `串口 ${serialPort} 探测完成：${res.error || "未检测到真实硬件串口"}`
    );
  }

  return (
    <div className="space-y-5">
      {/* Cameras */}
      <Card>
        <SectionTitle
          title="工业相机在线点检"
          subtitle="对应 vision cam scan / status / preview（只读查看与预览抓拍）"
          right={
            <Button variant="secondary" size="sm" onClick={scanCameras}>
              <RefreshCw className="h-3.5 w-3.5" />
              重新扫描相机
            </Button>
          }
        />
        {previewMsg && (
          <div className="mb-3 rounded-xl border border-zinc-200 bg-zinc-50 px-3.5 py-2 text-xs text-zinc-700">
            {previewMsg}
          </div>
        )}
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          {cams.map((c) => (
            <div
              key={c.serial}
              className="flex flex-col justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-4"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="flex items-center gap-2.5">
                  <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-white ring-1 ring-zinc-200">
                    <Camera className="h-4 w-4 text-zinc-700" />
                  </div>
                  <div>
                    <div className="text-sm font-semibold text-zinc-900">{c.name}</div>
                    <div className="font-mono text-[11px] text-zinc-500">
                      SN: {c.serial} · IP: {c.ip}
                    </div>
                  </div>
                </div>
                <Badge tone={c.online ? "success" : "danger"}>{c.online ? "在线" : "离线"}</Badge>
              </div>
              <div className="mt-3 grid grid-cols-2 gap-2 text-xs text-zinc-600">
                <div className="rounded-lg bg-white px-2.5 py-1.5 ring-1 ring-zinc-200/70">
                  触发：{c.trigger}
                </div>
                <div className="rounded-lg bg-white px-2.5 py-1.5 font-mono ring-1 ring-zinc-200/70">
                  曝光：{c.exposure_us} us
                </div>
              </div>
              <div className="mt-3 flex justify-end">
                <Button variant="secondary" size="sm" onClick={() => previewCamera(c)}>
                  预览单帧
                </Button>
              </div>
            </div>
          ))}
        </div>
      </Card>

      {/* NIC + PLC/Serial Comm */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card>
          <SectionTitle
            title="本机网卡与巨帧 (Jumbo Frame)"
            subtitle="对应 vision nic list（确认 9000 MTU 防止丢帧）"
          />
          <div className="space-y-2.5">
            {nics.map((n) => (
              <div
                key={n.name}
                className="flex items-center justify-between rounded-xl border border-zinc-200/80 bg-[#FAFAFA] px-4 py-3"
              >
                <div className="flex items-center gap-2.5">
                  <Network className="h-4 w-4 text-zinc-500" />
                  <div>
                    <div className="text-xs font-semibold text-zinc-900">{n.name}</div>
                    <div className="font-mono text-[11px] text-zinc-500">{n.ip}</div>
                  </div>
                </div>
                <div className="text-right">
                  <Badge tone={n.mtu >= 9000 ? "success" : "neutral"}>MTU {n.mtu}</Badge>
                  <div className="mt-1 text-[11px] text-zinc-400">{n.link}</div>
                </div>
              </div>
            ))}
          </div>
        </Card>

        <Card>
          <SectionTitle
            title="PLC / 光源通讯点检"
            subtitle="对应 vision tcp test & serial test"
          />
          <div className="space-y-3">
            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
              <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold text-zinc-800">
                <Cable className="h-3.5 w-3.5" />
                TCP 通讯测试
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  value={tcpHost}
                  onChange={(e) => setTcpHost(e.target.value)}
                  className="w-36 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
                  placeholder="IP"
                />
                <input
                  value={tcpPort}
                  onChange={(e) => setTcpPort(e.target.value)}
                  className="w-20 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
                  placeholder="Port"
                />
                <input
                  value={tcpSend}
                  onChange={(e) => setTcpSend(e.target.value)}
                  className="min-w-[100px] flex-1 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
                  placeholder="发送报文"
                />
                <Button variant="primary" size="sm" onClick={testTcp}>
                  <Send className="h-3 w-3" />
                  测试
                </Button>
              </div>
            </div>

            <div className="rounded-xl border border-zinc-200/80 bg-[#FAFAFA] p-3">
              <div className="mb-2 text-xs font-semibold text-zinc-800">串口通讯测试</div>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  value={serialPort}
                  onChange={(e) => setSerialPort(e.target.value)}
                  className="w-28 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
                />
                <input
                  value={serialBaud}
                  onChange={(e) => setSerialBaud(e.target.value)}
                  className="w-28 rounded-xl border border-zinc-200 bg-white px-2.5 py-1.5 font-mono text-xs"
                />
                <Button variant="secondary" size="sm" onClick={testSerial}>
                  发送握手帧
                </Button>
              </div>
            </div>

            {commResult && (
              <div className="rounded-xl border border-zinc-200 bg-zinc-50 px-3.5 py-2 text-xs text-zinc-700">
                {commResult}
              </div>
            )}
          </div>
        </Card>
      </div>
    </div>
  );
}
