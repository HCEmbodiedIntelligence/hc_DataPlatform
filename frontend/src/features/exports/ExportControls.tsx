import { PackageCheck } from "lucide-react";
import { createContext, useContext, useId, useState, type ReactNode } from "react";
import { Alert, Button, Radio, Space, Typography } from "antd";
import type { ExportDestination } from "./oss-export";

const Destination = createContext<
  readonly [ExportDestination, (value: ExportDestination) => void] | null
>(null);

export function ExportDestinationProvider({
  children,
}: {
  children: ReactNode;
}) {
  const selection = useState<ExportDestination>("zip");
  return (
    <Destination.Provider value={selection}>{children}</Destination.Provider>
  );
}

export function useExportDestination() {
  const local = useState<ExportDestination>("zip");
  return useContext(Destination) ?? local;
}

export function ExportControls({
  selection,
  disabled,
  busy,
  canPublish,
  onExport,
  stacked = false,
}: {
  selection: ReturnType<typeof useExportDestination>;
  disabled: boolean;
  busy: boolean;
  canPublish: boolean;
  onExport: (destination: ExportDestination) => void;
  stacked?: boolean;
}) {
  const [destination, setDestination] = selection;
  const destinationGroupName = useId();
  if (stacked) {
    return (
      <div style={{ display: "grid", gap: 10, width: "100%" }}>
        <div style={{ display: "grid", gap: 6 }}>
          <span style={{ fontSize: 12, fontWeight: 600, color: "#475569" }}>导出方式</span>
          <Radio.Group
            name={destinationGroupName}
            aria-label="导出方式"
            value={destination}
            disabled={busy}
            optionType="button"
            buttonStyle="solid"
            style={{ display: "grid", gridTemplateColumns: "1fr 1fr", width: "100%" }}
            onChange={(event) => setDestination(event.target.value)}
          >
            <Radio.Button value="zip" style={{ textAlign: "center" }}>
              下载 ZIP 压缩包
            </Radio.Button>
            <Radio.Button value="oss" disabled={!canPublish} style={{ textAlign: "center" }}>
              保存到云端 OSS
            </Radio.Button>
          </Radio.Group>
        </div>
        <Button
          type="primary"
          block
          size="large"
          icon={<PackageCheck size={16} aria-hidden="true" />}
          aria-label="导出"
          loading={busy}
          disabled={disabled || busy || (destination === "oss" && !canPublish)}
          onClick={() => onExport(destination)}
        >
          开始导出
        </Button>
      </div>
    );
  }
  return (
    <Space wrap>
      <span>导出方式</span>
      <Radio.Group
        name={destinationGroupName}
        aria-label="导出方式"
        value={destination}
        disabled={busy}
        onChange={(event) => setDestination(event.target.value)}
      >
        <Radio.Button value="zip">下载 ZIP 压缩包</Radio.Button>
        <Radio.Button value="oss" disabled={!canPublish}>
          保存到云端 OSS
        </Radio.Button>
      </Radio.Group>
      <Button
        type="primary"
        icon={<PackageCheck size={16} aria-hidden="true" />}
        aria-label="导出"
        loading={busy}
        disabled={disabled || busy || (destination === "oss" && !canPublish)}
        onClick={() => onExport(destination)}
      >
        开始导出
      </Button>
    </Space>
  );
}

export function OssExportResult({ uri, onClose }: { uri: string; onClose: () => void }) {
  return (
    <Alert
      type="success"
      showIcon
      title="已导出到 OSS"
      closable={{ onClose, "aria-label": "关闭导出提示" }}
      description={
        <Typography.Text
          code
          copyable={{ text: uri, tooltips: ["复制 OSS 地址", "已复制"] }}
          style={{ wordBreak: "break-all" }}
        >
          {uri}
        </Typography.Text>
      }
    />
  );
}
