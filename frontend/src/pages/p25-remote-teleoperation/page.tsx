import { CapturePanel } from "./components/CapturePanel";
import { useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Empty, Flex, Spin, Tag, Typography } from "antd";
import { RefreshCw } from "lucide-react";
import {
  useScopedQuery,
  useScopeQueryRevision,
} from "../../shared/api/use-scoped-query";
import { useOrganizationCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { PageHeader } from "../../shared/ui/layout";
import { connectRobot, onlineRobots, type OnlineRobot } from "./runtime/connection";
import type { DeviceStatus } from "./pico/vr-view";
import styles from "./styles.module.css";

import { WorkstationCard } from "./components/WorkstationCard";
import { workstationGrant, type LocalState } from "./runtime/workstation";
import type { VideoDiagnostics } from "./pico/pico-video";
import type { OperatorControls } from "./runtime/desktop-session";

const idle: DeviceStatus = { video: false, control: false, inputs: [] };

function Workspace({
  org,
  allowed,
}: {
  org: string;
  allowed: (id: string) => boolean;
}) {
  const actor = useShellStore((s) => s.principal?.actorId ?? "");
  const [videoInfo, setVideoInfo] = useState<VideoDiagnostics | null>(null);
  const project = useShellStore((s) => s.scope?.projectId ?? "");
  const lastRobotKey =
    "hc.teleop.robot/" + JSON.stringify([org, actor, project]);
  const [captureRobot, setCaptureRobot] = useState(
    () => sessionStorage.getItem(lastRobotKey) || "",
  );
  const [session, setSession] = useState("");
  const latest = useRef<LocalState | null>(null);
  const [sampleUpdates] = useState(() => new EventTarget());
  const player = useRef<HTMLVideoElement>(null);
  const controls = useRef<OperatorControls | null>(null);
  const [operator, setOperator] = useState({
    ready: false,
    enabled: false,
    text: "",
  });
  const [robot, setRobot] = useState<OnlineRobot | null>(null);
  const [phase, setPhase] = useState("未连接");
  const [device, setDevice] = useState(idle);
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);
  const mounted = useRef(true);

  const robots = useScopedQuery(
    org ? { organizationId: org } : null,
    "teleoperation",
    "robots",
    null,
    {
      queryFn: ({ signal }) => onlineRobots(org, signal),
      refetchInterval: robot ? false : 5_000,
      retry: false,
    },
  );
  useEffect(() => {
    mounted.current = true;
    const leave = () => active.current?.abort();
    window.addEventListener("pagehide", leave);
    return () => {
      mounted.current = false;
      window.removeEventListener("pagehide", leave);
      leave();
    };
  }, []);

  async function connect(target: OnlineRobot) {
    if (active.current || !allowed(target.robot_id)) return;
    const life = new AbortController();
    active.current = life;
    setRobot(target);
    setError("");
    setVideoInfo(null);
    setDevice(idle);
    setPhase("正在连接机器人");
    try {
      if (!player.current) throw new Error("播放器未就绪");
      if (!latest.current?.pico_video)
        throw new Error(
          "请在 HC 遥操作中打开平台模式并配对本机，然后连接机器人。",
        );
      const onOperator = (
        actions: OperatorControls | null,
        ready: boolean,
        enabled: boolean,
        text: string,
      ) => {
        controls.current = actions;
        if (mounted.current) setOperator({ ready, enabled, text });
      };
      const workstation = {
        video: player.current,
        pico: {
          path: "workstation" as const,
          grant: workstationGrant(JSON.stringify([actor, org])),
          report: setVideoInfo,
        },
        latest: () => latest.current,
        sampleUpdates,
        operator: onOperator,
      };
      await connectRobot(
        org,
        target.robot_id,
        life.signal,
        setPhase,
        setDevice,
        workstation,
        (id) => {
          setSession(id);
          setCaptureRobot(target.robot_id);
          sessionStorage.setItem(lastRobotKey, target.robot_id);
        },
      );
    } catch (cause) {
      if (mounted.current && !life.signal.aborted)
        setError(cause instanceof Error ? cause.message : "连接失败");
    } finally {
      active.current = null;
      if (mounted.current) {
        controls.current = null;
        setOperator({ ready: false, enabled: false, text: "" });
        setSession("");
        setRobot(null);
        setDevice(idle);
        setPhase("未连接");
        void robots.refetch();
      }
    }
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title="远程遥操作"
        breadcrumbs={[
          { key: "ingest", label: "采集与接收" },
          { key: "teleop", label: "远程遥操作" },
        ]}
        description="在 PICO 头显端遥操作应用中选中当前工位完成配对，再连接机器人。"
      />
      {actor && org && (
        <WorkstationCard
          scope={JSON.stringify([actor, org])}
          latest={latest}
          sampleUpdates={sampleUpdates}
        />
      )}
      <Card
        title="机器人实时画面"
        style={{ display: robot ? undefined : "none" }}
      >
        <video
          ref={player}
          className={styles.player}
          muted
          autoPlay
          playsInline
        />
        <Flex gap={10} wrap align="center">
          <Button
            type="primary"
            disabled={!operator.ready || operator.enabled}
            onClick={() => controls.current?.enable()}
          >
            使能遥操作
          </Button>
          <Button
            danger
            disabled={!controls.current}
            onClick={() => controls.current?.disable()}
          >
            停用
          </Button>
          <Typography.Text>{operator.text}</Typography.Text>
        </Flex>
      </Card>
      {project && captureRobot && (
        <CapturePanel
          key={JSON.stringify([org, project, captureRobot])}
          org={org}
          project={project}
          robot={captureRobot}
          session={robot?.robot_id === captureRobot ? session : ""}
        />
      )}
      {error && <Alert type="error" showIcon message={error} />}
      <div className={styles.layout}>
        <Card
          title="支持遥操作的机器人"
          extra={
            <Button
              icon={<RefreshCw size={15} />}
              aria-label="刷新在线机器人"
              onClick={() => void robots.refetch()}
              disabled={!org}
            />
          }
        >
          {!org ? (
            <Empty description="请先选择组织" />
          ) : robots.isError ? (
            <Alert
              type="error"
              showIcon
              message="无法获取在线机器人"
              description={robots.error.message}
            />
          ) : robots.isPending ? (
            <Spin aria-label="正在获取机器人" />
          ) : robots.data.length === 0 ? (
            <Empty description="当前没有机器人上报遥操作心跳" />
          ) : (
            <ul className={styles.robots}>
              {robots.data.map((item) => (
                <li key={item.robot_id}>
                  <div>
                    <strong>{item.name}</strong>
                    <Typography.Text type="secondary">
                      {item.robot_id}
                    </Typography.Text>
                  </div>
                  <Tag color={item.busy ? "gold" : "green"}>
                    {item.busy ? "占用中" : "可连接"}
                  </Tag>
                  <Button
                    disabled={!!robot || item.busy || !allowed(item.robot_id)}
                    onClick={() => void connect(item)}
                  >
                    连接
                  </Button>
                </li>
              ))}
            </ul>
          )}
          {!!robots.data?.length &&
            robots.data.every((item) => !allowed(item.robot_id)) && (
              <Typography.Text type="secondary">
                当前账号没有遥操作连接权限。
              </Typography.Text>
            )}
        </Card>
        <Card title="会话状态">
          <dl className={styles.details}>
            <dt>观看方式</dt>
            <dd>PICO 工位转接</dd>
            <dt>输入设备</dt>
            <dd>本地遥操作客户端</dd>
            <dt>目标机器人</dt>
            <dd>
              <span className={styles.statusValue}>
                <span className={styles.statusDot} data-tone={robot ? "active" : "idle"} aria-hidden="true" />
                {robot?.name || "尚未选择"}
              </span>
            </dd>
            <dt>网络连接</dt>
            <dd>
              <span className={styles.statusValue}>
                <span className={styles.statusDot} data-tone={phase === "未连接" ? "idle" : device.control ? "active" : "pending"} aria-hidden="true" />
                {phase}
              </span>
            </dd>
            <dt>机器人视频</dt>
            <dd>
              <span className={styles.statusValue}>
                <span className={styles.statusDot} data-tone={device.video ? "active" : robot ? "pending" : "idle"} aria-hidden="true" />
                {device.video ? "正在接收画面" : robot ? "等待视频帧" : "未连接"}
              </span>
            </dd>
            {robot && videoInfo && (
              <>
                <dt>平台候选对</dt>
                <dd>{videoInfo.route}</dd>
                <dt>工位到头显</dt>
                <dd>{videoInfo.cameras}</dd>
              </>
            )}
            <dt>控制通道</dt>
            <dd>
              <span className={styles.statusValue}>
                <span className={styles.statusDot} data-tone={device.control ? "active" : robot ? "pending" : "idle"} aria-hidden="true" />
                {device.control ? "已打开" : robot ? "等待通道打开" : "未连接"}
              </span>
            </dd>
          </dl>
          {robot && (
            <Flex justify="end">
              <Button onClick={() => active.current?.abort()}>断开连接</Button>
            </Flex>
          )}
        </Card>
      </div>
    </div>
  );
}

export function Component() {
  const org = useShellStore((s) => s.scope?.organizationId ?? "");
  const revision = useScopeQueryRevision();
  const { has } = useOrganizationCapabilities(org);
  const allowed = (id: string) =>
    has("teleoperation.connect") || has(`teleoperation.connect/${id}`);
  return <Workspace key={`${org}/${revision}`} org={org} allowed={allowed} />;
}
