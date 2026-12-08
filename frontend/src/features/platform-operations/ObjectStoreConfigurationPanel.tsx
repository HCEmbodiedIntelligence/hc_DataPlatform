import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Input } from "antd";
import { useEffect, useState, type FormEvent } from "react";
import {
  getPlatformObjectStoreConfig,
  updatePlatformObjectStoreConfig,
  type PlatformObjectStoreConfig,
} from "./api";
import { errorState } from "./error-state";
import { PageState, StatusTag } from "../../shared/ui";
import styles from "./ObjectStoreConfigurationPanel.module.css";

type ObjectStoreConfigDraft = Readonly<{
  endpoint: string;
  publicEndpoint: string;
  bucket: string;
  region: string;
  accessKey: string;
  secretKey: string;
}>;

const emptyObjectStoreConfigDraft: ObjectStoreConfigDraft = {
  endpoint: "https://oss-cn-hangzhou.aliyuncs.com",
  publicEndpoint: "https://oss-cn-hangzhou.aliyuncs.com",
  bucket: "",
  region: "cn-hangzhou",
  accessKey: "",
  secretKey: "",
};

function objectStoreStatusTone(config: PlatformObjectStoreConfig) {
  if (!config.configured) return "warning";
  if (config.activation_required) return "info";
  return "success";
}

export function ObjectStoreConfigurationPanel({organizationId, embedded = false}:{organizationId?:string; embedded?:boolean} = {}) {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [editingSaved, setEditingSaved] = useState(false);
  const configQueryKey = ["platform-operations", organizationId ?? "global", "object-store-config", ...(editingSaved ? ["saved"] : [])];
  const [draft, setDraft] = useState<ObjectStoreConfigDraft>(
    emptyObjectStoreConfigDraft,
  );
  const [formError, setFormError] = useState<string | null>(null);
  const config = useQuery({
    queryKey: configQueryKey,
    queryFn: ({ signal }) => getPlatformObjectStoreConfig(signal, editingSaved, organizationId),
    enabled: expanded,
    staleTime: 5_000,
    gcTime: 0,
    retry: 1,
  });

  useEffect(() => {
    if (!config.data) return;
    setDraft({
      endpoint: config.data.endpoint || emptyObjectStoreConfigDraft.endpoint,
      publicEndpoint:
        config.data.public_endpoint ||
        emptyObjectStoreConfigDraft.publicEndpoint,
      bucket: config.data.bucket,
      region: config.data.region || emptyObjectStoreConfigDraft.region,
      accessKey: "",
      secretKey: "",
    });
  }, [config.data]);

  const save = useMutation({
    mutationFn: () => {
      const current = config.data;
      if (!current)
        throw new Error("object-store configuration was not loaded");
      const accessKey = draft.accessKey.trim();
      const secretKey = draft.secretKey.trim();
      return updatePlatformObjectStoreConfig({
        expected_revision: current.revision,
        provider: "oss",
        endpoint: draft.endpoint.trim(),
        public_endpoint: draft.publicEndpoint.trim(),
        bucket: draft.bucket.trim(),
        region: draft.region.trim(),
        ...(accessKey ? { access_key: accessKey } : {}),
        ...(secretKey ? { secret_key: secretKey } : {}),
      }, organizationId);
    },
    onSuccess: async (saved) => {
      setFormError(null);
      setDraft((current) => ({
        ...current,
        accessKey: "",
        secretKey: "",
      }));
      queryClient.setQueryData(
        configQueryKey,
        saved,
      );
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["platform-operations", "global", "overview"],
        }),
        queryClient.invalidateQueries({
          queryKey: ["platform-operations", "object-store-location"],
        }),
      ]);
    },
    onError: () => {
      setFormError("配置未保存，请刷新配置修订后重试。");
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const credentialsSupplied = Boolean(
      draft.accessKey.trim() && draft.secretKey.trim(),
    );
    if (
      !draft.endpoint.trim() ||
      !draft.publicEndpoint.trim() ||
      !draft.bucket.trim() ||
      !draft.region.trim()
    ) {
      setFormError("Endpoint、Bucket 和地域不能为空。");
      return;
    }
    if (Boolean(draft.accessKey.trim()) !== Boolean(draft.secretKey.trim())) {
      setFormError("Access Key ID 与 Secret 必须同时填写。");
      return;
    }
    if (!config.data?.access_key_configured && !credentialsSupplied) {
      setFormError("首次配置必须填写 Access Key ID 与 Secret。");
      return;
    }
    setFormError(null);
    save.mutate();
  }

  return (
    <section
      className={styles.dataPanel}
      id="object-store-configuration"
      aria-labelledby="object-store-title"
    >
      <div className={styles.sectionHeading}>
        <div>
          {!embedded && <span className={styles.eyebrow}>RUNTIME DEPENDENCY</span>}
          <h2 id="object-store-title">数据存储</h2>
        </div>
        <Button aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>
          {expanded ? "收起存储配置" : "查看存储配置"}
        </Button>
      </div>
      {!expanded ? null : config.isPending ? (
        <PageState state="loading" label="数据存储" />
      ) : config.isError || !config.data ? (
        <PageState
          state={errorState(config.error)}
          label="数据存储"
          onRetry={() => void config.refetch()}
        />
      ) : config.data.provider === "s3" && config.data.configured ? (
        <div className={styles.objectStoreForm}>
          <StatusTag known label="已生效" status="environment" tone="success" />
          <p>
            存储方式：
            {config.data.local_path ? "本机 MinIO" : "已部署的 S3 兼容存储"}
          </p>
          {config.data.browser_path ? (
            <>
              <p>
                直接浏览文件：<code>{config.data.browser_path}</code>
              </p>
              <p>
                在本机文件管理器中打开此目录，可查看和复制文件，无需进入 MinIO
                网站，也不会多存一份数据。
              </p>
              <p>
                查看文件数量和总大小：
                <code>bash deploy/local/data.sh usage</code>
              </p>
              <p>
                列出平台对象和可用操作：
                <code>bash deploy/local/data.sh objects</code>
              </p>
              <p>
                浏览目录为只读；回收操作通过本机命令执行，仍由平台检查引用及保留状态。
              </p>
            </>
          ) : null}
          {config.data.local_path ? (
            <p>
              MinIO 内部存储目录：<code>{config.data.local_path}</code>
              （不要直接修改）
            </p>
          ) : null}
          <p>当前上传继续使用现有存储。可另外保存 OSS 连接，用于单条数据测试。</p>
          <Button onClick={() => setEditingSaved(true)}>配置 OSS 测试连接</Button>
          {config.data.local_path ? (
            <>
              <p>更换磁盘目录时，在服务器执行迁移命令，已有文件会一并复制：</p>
              <code>bash deploy/local/storage.sh set /新的绝对目录</code>
              <p>取出普通文件用于拷贝：</p>
              <code>bash deploy/local/storage.sh export-files /导出目录</code>
            </>
          ) : null}
        </div>
      ) : (
        <form className={styles.objectStoreForm} onSubmit={submit}>
          {editingSaved ? (
            <>
              <Alert type="info" showIcon title="OSS 测试连接" description="凭证加密保存在平台。保存后用于独立测试，当前存储不会自动切换；保存成功不代表连接已验证。" />
              <Button onClick={() => setEditingSaved(false)}>返回当前存储</Button>
            </>
          ) : null}
          <div className={styles.objectStoreStatus}>
            <StatusTag
              known
              label={
                !config.data.configured
                  ? "尚未配置"
                  : editingSaved
                    ? "已保存，等待测试"
                  : config.data.activation_required
                    ? "等待重启生效"
                    : "已生效"
              }
              status={config.data.source}
              tone={objectStoreStatusTone(config.data)}
            />
            <span>
              配置修订 r{config.data.revision}
              {config.data.access_key_hint
                ? ` · Access Key ${config.data.access_key_hint}`
                : ""}
            </span>
          </div>
          <div className={styles.objectStoreFields}>
            <label>
              <span>服务端 Endpoint</span>
              <Input
                aria-label="OSS 服务端 Endpoint"
                value={draft.endpoint}
                onChange={(event) =>
                  setDraft({ ...draft, endpoint: event.target.value })
                }
              />
            </label>
            <label>
              <span>浏览器 Endpoint</span>
              <Input
                aria-label="OSS 浏览器 Endpoint"
                value={draft.publicEndpoint}
                onChange={(event) =>
                  setDraft({ ...draft, publicEndpoint: event.target.value })
                }
              />
            </label>
            <label>
              <span>Bucket</span>
              <Input
                aria-label="OSS Bucket"
                value={draft.bucket}
                onChange={(event) =>
                  setDraft({ ...draft, bucket: event.target.value })
                }
              />
            </label>
            <label>
              <span>地域</span>
              <Input
                aria-label="OSS 地域"
                value={draft.region}
                onChange={(event) =>
                  setDraft({ ...draft, region: event.target.value })
                }
              />
            </label>
            <label>
              <span>Access Key ID</span>
              <Input.Password
                aria-label="OSS Access Key ID"
                autoComplete="new-password"
                placeholder={
                  config.data.access_key_configured ? "留空则保持不变" : "必填"
                }
                value={draft.accessKey}
                onChange={(event) =>
                  setDraft({ ...draft, accessKey: event.target.value })
                }
              />
            </label>
            <label>
              <span>Access Key Secret</span>
              <Input.Password
                aria-label="OSS Access Key Secret"
                autoComplete="new-password"
                placeholder={
                  config.data.access_key_configured ? "留空则保持不变" : "必填"
                }
                value={draft.secretKey}
                onChange={(event) =>
                  setDraft({ ...draft, secretKey: event.target.value })
                }
              />
            </label>
          </div>
          {formError ? (
            <p className={styles.filterError} role="alert">
              {formError}
            </p>
          ) : null}
          <Button htmlType="submit" loading={save.isPending} type="primary">
            加密保存配置
          </Button>
        </form>
      )}
    </section>
  );
}
