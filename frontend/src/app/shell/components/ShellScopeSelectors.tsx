import { Select } from "antd";
import { FolderKanban, HardDrive, MapPin } from "lucide-react";
import type { PlatformObjectStoreLocation } from "../../../features/platform-operations/api";
import type { Scope } from "../../../shared/scope/model";
import type { ScopeOption } from "../context/use-shell-viewport";
import styles from "../PlatformShell.module.css";

interface ScopeSelectorsProps {
  unscoped?: boolean;
  disabled: boolean;
  scope: Scope | null;
  scopeOptions: readonly ScopeOption[];
  storageLocation: PlatformObjectStoreLocation | null;
  storageLoading: boolean;
  onJoinProject: () => void;
  onSelect: (scope: Scope) => void;
  onStorageOpen: () => void;
}

export const joinProjectOption = "__join_project__";

function toScope(option: ScopeOption): Scope {
  const regionCode =
    option.regionCode ?? (option.projectWide ? "global" : undefined);
  return {
    organizationId: option.organizationId,
    ...(option.projectId === undefined ? {} : { projectId: option.projectId }),
    ...(regionCode === undefined ? {} : { regionCode }),
  };
}

function projectOptionKey(
  scope: Pick<Scope, "organizationId" | "projectId">,
): string {
  return JSON.stringify([scope.organizationId, scope.projectId]);
}

function storageLocationKey(location: PlatformObjectStoreLocation): string {
  return JSON.stringify([
    location.provider,
    location.region,
    location.public_endpoint,
  ]);
}

function storageLocationLabel(location: PlatformObjectStoreLocation): string {
  if (location.local_path) return `本机存储 · ${location.local_path}`;
  let endpoint = location.public_endpoint;
  try {
    endpoint = new URL(location.public_endpoint).host;
  } catch {
    // The API schema already validates the value; retaining it is safer for
    // non-URL-compatible private endpoints.
  }
  return `${location.provider.toUpperCase()} · ${location.region} · ${endpoint}`;
}

export function ScopeSelectors({
  unscoped = false,
  disabled,
  scope,
  scopeOptions,
  storageLocation,
  storageLoading,
  onJoinProject,
  onSelect,
  onStorageOpen,
}: ScopeSelectorsProps) {
  if (unscoped) {
    return (
      <div
        aria-label="当前作用域"
        className={`${styles.scopePanel} ${styles.unscopedScopePanel}`}
        role="group"
      >
        <label
          className={`${styles.scopeField} ${styles.projectField}`}
          data-scope-slot="project"
        >
          <FolderKanban
            aria-hidden="true"
            className={styles.scopeIcon}
            size={17}
            strokeWidth={1.8}
          />
          <span className={styles.srOnly}>当前项目</span>
          <Select
            aria-label="当前项目"
            options={[{ value: joinProjectOption, label: "加入项目" }]}
            placeholder="尚未加入项目"
            value={undefined}
            onChange={onJoinProject}
          />
        </label>
        <label
          className={`${styles.scopeField} ${styles.regionField}`}
          data-scope-slot="storage"
        >
          <HardDrive
            aria-hidden="true"
            className={styles.scopeIcon}
            size={17}
            strokeWidth={1.8}
          />
          <span className={styles.srOnly}>当前存储地址</span>
          <Select
            aria-label="当前存储地址"
            disabled
            options={[]}
            placeholder="请先加入并选择项目"
          />
        </label>
      </div>
    );
  }

  const projectCandidates = [
    ...new Map(
      scopeOptions.flatMap((option) =>
        option.projectId === undefined
          ? []
          : [[projectOptionKey(option), option] as const],
      ),
    ).values(),
  ];
  const projectOptions = [
    ...projectCandidates.map((option) => ({
      value: projectOptionKey(option),
      label: `${option.projectName ?? option.projectId}${option.organizationName ? ` · ${option.organizationName}` : ""}`,
    })),
    { value: joinProjectOption, label: "加入项目" },
  ];
  const selectedProject = projectCandidates.find(
    (option) =>
      option.organizationId === scope?.organizationId &&
      option.projectId === scope?.projectId,
  );
  const businessRegions = [
    ...new Set(
      scopeOptions.flatMap((option) =>
        option.organizationId === scope?.organizationId &&
        option.projectId === scope?.projectId &&
        option.regionCode
          ? [option.regionCode]
          : [],
      ),
    ),
  ];
  const storageOptions =
    storageLocation?.configured === true
      ? [
          {
            value: storageLocationKey(storageLocation),
            label: storageLocationLabel(storageLocation),
          },
        ]
      : [];

  return (
    <div aria-label="当前作用域" className={styles.scopePanel} role="group">
      <label
        className={`${styles.scopeField} ${styles.projectField}`}
        data-scope-slot="project"
      >
        <FolderKanban
          aria-hidden="true"
          className={styles.scopeIcon}
          size={17}
          strokeWidth={1.8}
        />
        <span className={styles.srOnly}>当前项目</span>
        <Select
          aria-label="当前项目"
          disabled={disabled}
          loading={disabled && scope !== null}
          optionFilterProp="label"
          options={projectOptions}
          placeholder="请选择项目"
          showSearch
          virtual={false}
          value={
            selectedProject ? projectOptionKey(selectedProject) : undefined
          }
          onChange={(selectedProjectKey: string) => {
            if (selectedProjectKey === joinProjectOption) {
              onJoinProject();
              return;
            }
            const candidate =
              scopeOptions.find(
                (option) =>
                  projectOptionKey(option) === selectedProjectKey &&
                  option.regionCode === scope?.regionCode,
              ) ??
              scopeOptions.find(
                (option) => projectOptionKey(option) === selectedProjectKey,
              );
            if (candidate !== undefined) {
              onSelect(toScope(candidate));
            }
          }}
        />
      </label>
      {businessRegions.length > 1 && scope ? (
        <label
          className={`${styles.scopeField} ${styles.businessRegionField}`}
          data-scope-slot="business-region"
        >
          <MapPin
            aria-hidden="true"
            className={styles.scopeIcon}
            size={17}
            strokeWidth={1.8}
          />
          <span className={styles.srOnly}>当前数据区域</span>
          <Select
            aria-label="当前数据区域"
            disabled={disabled}
            virtual={false}
            value={scope.regionCode}
            options={businessRegions.map((region) => ({
              value: region,
              label: region,
            }))}
            onChange={(regionCode: string) =>
              onSelect({ ...scope, regionCode })
            }
          />
        </label>
      ) : null}
      <label
        className={`${styles.scopeField} ${styles.regionField}`}
        data-scope-slot="storage"
        title="当前项目绑定的对象存储位置"
      >
        <HardDrive
          aria-hidden="true"
          className={styles.scopeIcon}
          size={17}
          strokeWidth={1.8}
        />
        <span className={styles.srOnly}>当前存储地址</span>
        <Select
          aria-label="当前存储地址"
          disabled={disabled || scope?.projectId === undefined}
          loading={storageLoading}
          optionFilterProp="label"
          options={storageOptions}
          placeholder={
            scope?.projectId === undefined
              ? "请先选择项目"
              : storageLocation?.configured === false
                ? "未配置存储位置"
                : "存储位置"
          }
          showSearch
          value={
            storageLocation?.configured === true
              ? storageLocationKey(storageLocation)
              : undefined
          }
          onOpenChange={(open) => {
            if (open) onStorageOpen();
          }}
        />
      </label>
    </div>
  );
}
