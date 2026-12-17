import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Input, Select } from "antd";
import { Building2, FolderPlus } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { getSessionBootstrap } from "../../features/account/session/api";
import { installSessionBootstrap } from "../../features/account/session/runtime-scope";
import {
  createPlatformOrganization,
  createPlatformProject,
  listPlatformOrganizations,
  listPlatformProjects,
} from "../../features/platform-operations/api";
import { errorState } from "../../features/platform-operations/error-state";
import { isDomainError } from "../../shared/api/domain-error";
import { PageState } from "../../shared/ui";
import { stableScopeId } from "./formatters";
import styles from "./styles.module.css";

type OrganizationDraft = Readonly<{
  organizationId: string;
  organizationName: string;
}>;

const emptyOrganizationDraft: OrganizationDraft = {
  organizationId: "",
  organizationName: "",
};

function isSyntheticTestEntry(id: string, name: string): boolean {
  return (
    /^(?:annotation-it-org-|b-roundtrip-|bundle-)/iu.test(id) ||
    /\bb\s*synthetic\b/iu.test(name)
  );
}

export function OrganizationInitializationPanel() {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [showTestOrgs, setShowTestOrgs] = useState(false);
  const [draft, setDraft] = useState<OrganizationDraft>(emptyOrganizationDraft);
  const [formError, setFormError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const organizations = useQuery({
    queryKey: ["platform-operations", "global", "organizations"],
    queryFn: ({ signal }) => listPlatformOrganizations(signal),
    staleTime: 5_000,
    gcTime: 0,
    retry: 1,
  });

  useEffect(() => {
    if (organizations.data?.count === 0) setExpanded(true);
  }, [organizations.data?.count]);

  const create = useMutation({
    mutationFn: () =>
      createPlatformOrganization({
        organization_id: draft.organizationId.trim(),
        organization_name: draft.organizationName.trim(),
      }),
    onSuccess: async (created) => {
      setFormError(null);
      setSuccessMessage(`组织“${created.organization_name}”已创建。`);
      setDraft(emptyOrganizationDraft);
      setExpanded(false);
      await queryClient.invalidateQueries({
        queryKey: ["platform-operations", "global", "organizations"],
      });
    },
    onError: (reason) => {
      setSuccessMessage(null);
      setFormError(
        isDomainError(reason) &&
          reason.problemCode === "PLATFORM_ORGANIZATION_ALREADY_EXISTS"
          ? "该组织 ID 已存在，请更换组织 ID。"
          : "组织未创建，请检查输入或稍后重试。",
      );
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const organizationId = draft.organizationId.trim();
    const organizationName = draft.organizationName.trim();
    if (!organizationId || !organizationName) {
      setFormError("组织 ID 和组织名称均为必填项。");
      return;
    }
    if (!stableScopeId.test(organizationId)) {
      setFormError("组织 ID 只能使用字母、数字、点、下划线和连字符。");
      return;
    }
    setFormError(null);
    setSuccessMessage(null);
    create.mutate();
  }

  return (
    <section
      className={styles.dataPanel}
      id="organization-initialization"
      aria-labelledby="organization-init-title"
    >
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>组织目录</span>
          <h2 id="organization-init-title">组织目录</h2>
        </div>
        <Button
          icon={<Building2 aria-hidden="true" size={16} />}
          onClick={() => {
            setFormError(null);
            setSuccessMessage(null);
            setExpanded((value) => !value);
          }}
          type={organizations.data?.count === 0 ? "primary" : "default"}
        >
          {expanded ? "取消创建组织" : "创建组织"}
        </Button>
      </div>

      {organizations.isPending ? (
        <PageState state="loading" label="组织目录" />
      ) : organizations.isError || !organizations.data ? (
        <PageState
          state={errorState(organizations.error)}
          label="组织目录"
          description="组织目录暂时不可用；项目和存储配置不会受影响。"
          onRetry={() => void organizations.refetch()}
        />
      ) : organizations.data.count === 0 ? (
        <Alert
          description="先创建组织，再在项目目录中为该组织创建项目。"
          showIcon
          title="尚未创建组织"
          type="warning"
        />
      ) : (
        (() => {
          const allOrgs = organizations.data.items;
          const hiddenTestCount = allOrgs.filter((org) =>
            isSyntheticTestEntry(org.organization_id, org.organization_name),
          ).length;
          const visibleOrgs = showTestOrgs
            ? allOrgs
            : allOrgs.filter(
                (org) => !isSyntheticTestEntry(org.organization_id, org.organization_name),
              );
          return (
            <div className={styles.projectDirectory} aria-live="polite">
              <div className={styles.directoryToolbar}>
                <span>
                  {visibleOrgs.length} 个组织
                  {hiddenTestCount > 0 && !showTestOrgs
                    ? `（已隐藏 ${hiddenTestCount} 条测试数据）`
                    : ""}
                </span>
                {hiddenTestCount > 0 ? (
                  <label className={styles.testDataToggle}>
                    <input
                      type="checkbox"
                      checked={showTestOrgs}
                      onChange={(event) => setShowTestOrgs(event.target.checked)}
                    />
                    <span>显示测试数据</span>
                  </label>
                ) : null}
              </div>
              <div className={styles.directoryHeader} aria-hidden="true">
                <span>名称</span>
                <span>类型</span>
                <span>标识</span>
              </div>
              <ul>
                {visibleOrgs.map((organization) => (
                  <li key={organization.organization_id}>
                    <strong>{organization.organization_name}</strong>
                    <span>组织</span>
                    <code>{organization.organization_id}</code>
                  </li>
                ))}
              </ul>
            </div>
          );
        })()
      )}

      {expanded ? (
        <form className={styles.projectForm} onSubmit={submit}>
          <div className={styles.projectFields}>
            <label>
              <span>组织 ID</span>
              <Input
                aria-describedby="organization-id-help"
                aria-label="新组织 ID"
                autoComplete="off"
                disabled={create.isPending}
                maxLength={128}
                placeholder="例如 hangcha"
                value={draft.organizationId}
                onChange={(event) =>
                  setDraft({ ...draft, organizationId: event.target.value })
                }
              />
            </label>
            <label>
              <span>组织名称</span>
              <Input
                aria-label="新组织名称"
                autoComplete="organization"
                disabled={create.isPending}
                maxLength={256}
                placeholder="例如 杭叉集团"
                value={draft.organizationName}
                onChange={(event) =>
                  setDraft({ ...draft, organizationName: event.target.value })
                }
              />
            </label>
          </div>
          <p className={styles.configurationNote} id="organization-id-help">
            组织 ID 创建后作为稳定标识使用；日常界面显示组织名称。
          </p>
          {formError ? (
            <p className={styles.filterError} role="alert">
              {formError}
            </p>
          ) : null}
          <Button htmlType="submit" loading={create.isPending} type="primary">
            创建组织
          </Button>
        </form>
      ) : null}

      {successMessage ? (
        <Alert
          className={styles.successAlert}
          showIcon
          title={successMessage}
          type="success"
        />
      ) : null}
    </section>
  );
}

type ProjectDraft = Readonly<{
  organizationId: string;
  projectId: string;
  projectName: string;
}>;

const emptyProjectDraft: ProjectDraft = {
  organizationId: "",
  projectId: "",
  projectName: "",
};

export function ProjectInitializationPanel() {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [showTestProjects, setShowTestProjects] = useState(false);
  const [draft, setDraft] = useState<ProjectDraft>(emptyProjectDraft);
  const [formError, setFormError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const projects = useQuery({
    queryKey: ["platform-operations", "global", "projects"],
    queryFn: ({ signal }) => listPlatformProjects(signal),
    staleTime: 5_000,
    gcTime: 0,
    retry: 1,
  });
  const organizations = useQuery({
    queryKey: ["platform-operations", "global", "organizations"],
    queryFn: ({ signal }) => listPlatformOrganizations(signal),
    staleTime: 5_000,
    gcTime: 0,
    retry: 1,
  });

  useEffect(() => {
    if (projects.data?.count === 0 && (organizations.data?.count ?? 0) > 0)
      setExpanded(true);
  }, [organizations.data?.count, projects.data?.count]);

  useEffect(() => {
    const firstOrganization = organizations.data?.items[0];
    if (!draft.organizationId && firstOrganization) {
      setDraft((current) => ({
        ...current,
        organizationId: firstOrganization.organization_id,
      }));
    }
  }, [draft.organizationId, organizations.data?.items]);

  const create = useMutation({
    mutationFn: () =>
      createPlatformProject({
        organization_id: draft.organizationId.trim(),
        project_id: draft.projectId.trim(),
        project_name: draft.projectName.trim(),
      }),
    onSuccess: async (created) => {
      setFormError(null);
      setSuccessMessage(
        `项目“${created.project_name}”已创建，并已加入管理员作用域。`,
      );
      setDraft((current) => ({
        ...emptyProjectDraft,
        organizationId: current.organizationId.trim(),
      }));
      setExpanded(false);
      await queryClient.invalidateQueries({
        queryKey: ["platform-operations", "global", "projects"],
      });
      try {
        installSessionBootstrap(await getSessionBootstrap());
      } catch {
        setSuccessMessage(
          `项目 ${created.organization_id} / ${created.project_id} 已创建；刷新页面后即可选择该项目。`,
        );
      }
    },
    onError: (reason) => {
      setSuccessMessage(null);
      setFormError(
        isDomainError(reason) &&
          reason.problemCode === "PLATFORM_PROJECT_ALREADY_EXISTS"
          ? "该组织下已存在同名项目，请更换项目 ID。"
          : isDomainError(reason) &&
              reason.problemCode === "PLATFORM_ORGANIZATION_NOT_FOUND"
            ? "所选组织不存在，请刷新组织目录后重试。"
            : "项目未创建，请检查输入或稍后重试。",
      );
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const organizationId = draft.organizationId.trim();
    const projectId = draft.projectId.trim();
    const projectName = draft.projectName.trim();
    if (!organizationId || !projectId || !projectName) {
      setFormError("所属组织、项目 ID 和项目名称均为必填项。");
      return;
    }
    if (!stableScopeId.test(organizationId) || !stableScopeId.test(projectId)) {
      setFormError(
        "组织 ID 和项目 ID 只能使用字母、数字、点、下划线和连字符。",
      );
      return;
    }
    setFormError(null);
    setSuccessMessage(null);
    create.mutate();
  }

  return (
    <section
      className={styles.dataPanel}
      id="project-initialization"
      aria-labelledby="project-init-title"
    >
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>项目初始化</span>
          <h2 id="project-init-title">项目目录</h2>
        </div>
        <Button
          disabled={(organizations.data?.count ?? 0) === 0}
          icon={<FolderPlus aria-hidden="true" size={16} />}
          onClick={() => {
            setFormError(null);
            setSuccessMessage(null);
            setExpanded((value) => !value);
          }}
          type={projects.data?.count === 0 ? "primary" : "default"}
        >
          {expanded ? "取消创建项目" : "创建项目"}
        </Button>
      </div>

      {projects.isPending || organizations.isPending ? (
        <PageState state="loading" label="项目目录" />
      ) : projects.isError ||
        !projects.data ||
        organizations.isError ||
        !organizations.data ? (
        <PageState
          state={errorState(projects.error ?? organizations.error)}
          label="项目目录"
          description="项目目录暂时不可用；OSS 配置仍可独立完成。"
          onRetry={() =>
            void Promise.all([projects.refetch(), organizations.refetch()])
          }
        />
      ) : organizations.data.count === 0 ? (
        <Alert
          description="请先在上方创建组织，然后再创建项目。"
          showIcon
          title="需要先创建组织"
          type="warning"
        />
      ) : projects.data.count === 0 ? (
        <Alert
          description="新数据库还没有项目。填写下方信息创建第一个项目；创建后会自动刷新管理员可选作用域。"
          showIcon
          title="尚未创建项目"
          type="warning"
        />
      ) : (
        (() => {
          const allProjects = projects.data.items;
          const hiddenTestCount = allProjects.filter(
            (proj) =>
              isSyntheticTestEntry(proj.project_id, proj.project_name) ||
              isSyntheticTestEntry(proj.organization_id, proj.organization_name),
          ).length;
          const visibleProjects = showTestProjects
            ? allProjects
            : allProjects.filter(
                (proj) =>
                  !isSyntheticTestEntry(proj.project_id, proj.project_name) &&
                  !isSyntheticTestEntry(proj.organization_id, proj.organization_name),
              );
          return (
            <div className={styles.projectDirectory} aria-live="polite">
              <div className={styles.directoryToolbar}>
                <span>
                  {visibleProjects.length} 个项目
                  {hiddenTestCount > 0 && !showTestProjects
                    ? `（已隐藏 ${hiddenTestCount} 条测试数据）`
                    : ""}
                </span>
                {hiddenTestCount > 0 ? (
                  <label className={styles.testDataToggle}>
                    <input
                      type="checkbox"
                      checked={showTestProjects}
                      onChange={(event) => setShowTestProjects(event.target.checked)}
                    />
                    <span>显示测试数据</span>
                  </label>
                ) : null}
              </div>
              <div className={styles.directoryHeader} aria-hidden="true">
                <span>名称</span>
                <span>所属组织</span>
                <span>标识</span>
              </div>
              <ul>
                {visibleProjects.map((project) => (
                  <li key={`${project.organization_id}/${project.project_id}`}>
                    <strong>{project.project_name}</strong>
                    <span>{project.organization_name}</span>
                    <code>
                      {project.organization_id} / {project.project_id}
                    </code>
                  </li>
                ))}
              </ul>
            </div>
          );
        })()
      )}

      {expanded ? (
        <form className={styles.projectForm} onSubmit={submit}>
          <div className={styles.projectFields}>
            <label>
              <span>所属组织</span>
              <Select
                aria-label="项目所属组织"
                disabled={create.isPending}
                options={(organizations.data?.items ?? []).map(
                  (organization) => ({
                    value: organization.organization_id,
                    label: organization.organization_name,
                  }),
                )}
                placeholder="请选择组织"
                value={draft.organizationId}
                onChange={(organizationId) =>
                  setDraft({ ...draft, organizationId })
                }
              />
            </label>
            <label>
              <span>项目 ID</span>
              <Input
                aria-describedby="project-id-help"
                aria-label="新项目 ID"
                autoComplete="off"
                disabled={create.isPending}
                maxLength={128}
                placeholder="例如 robot-data-01"
                value={draft.projectId}
                onChange={(event) =>
                  setDraft({ ...draft, projectId: event.target.value })
                }
              />
            </label>
            <label>
              <span>项目名称</span>
              <Input
                aria-label="新项目名称"
                autoComplete="off"
                disabled={create.isPending}
                maxLength={256}
                placeholder="例如 双臂采集一期"
                value={draft.projectName}
                onChange={(event) =>
                  setDraft({ ...draft, projectName: event.target.value })
                }
              />
            </label>
          </div>
          <p className={styles.configurationNote} id="project-id-help">
            项目 ID 创建后作为稳定作用域标识使用；日常界面显示项目名称。
          </p>
          {formError ? (
            <p className={styles.filterError} role="alert">
              {formError}
            </p>
          ) : null}
          <Button htmlType="submit" loading={create.isPending} type="primary">
            创建项目
          </Button>
        </form>
      ) : null}

      {successMessage ? (
        <Alert
          className={styles.successAlert}
          showIcon
          title={successMessage}
          type="success"
        />
      ) : null}
    </section>
  );
}
