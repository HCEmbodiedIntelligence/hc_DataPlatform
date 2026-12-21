import { useShellStore } from "../../../../shared/scope/shell-store";
import {
  installAnnotationSession,
  bundleLogicalFixture,
  logicalMediaFixture,
} from "../../testing/annotation-logical-fixture";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { episodeDataReferenceWireSchema } from "../../../../features/datasets/api/episode-package-wire";
import { createDomainError } from "../../../../shared/api/domain-error";
import { request } from "../../../../shared/api/http-client";
import {
  configureRuntime,
  resetRuntimeConfigForTests,
} from "../../../../shared/config/runtime";
import { createPlaybackClock } from "../../../../features/viewer";
import {
  runtimeAnnotationScopeFromShell,
} from "../../../../features/annotation/runtime/contracts";
import {
  buildRuntimeWorkbenchAdapter,
  resolveReviewSubmission,
} from "../../../../features/annotation/runtime/workbench-adapter";
import {
  applyRuntimeAutoAnnotationJob,
  claimRuntimeAnnotationTask,
  createRuntimeAutoAnnotationJob,
  listRuntimeAnnotationRevisionThreads,
  loadRuntimeAutoAnnotationCapability,
  loadRuntimeAnnotationBundle,
  refreshRuntimeAnnotationBundle,
  restoreRuntimeAnnotationRevision,
  reopenRuntimeAnnotationTask,
  saveRuntimeAnnotationDraft,
} from "../../../../features/annotation/runtime/runtime-annotation-adapter";
import {
  createVisualAnnotationBundle,
  visualAnnotationScope,
} from "../../testing/annotation-fixture";

vi.mock("../../../../shared/api/http-client", () => ({ request: vi.fn() }));

const requestMock = vi.mocked(request);

beforeEach(() => installAnnotationSession(visualAnnotationScope));

afterEach(() => {
  useShellStore.getState().clearSensitiveState();
  vi.clearAllMocks();
  resetRuntimeConfigForTests();
});

function installRuntime(apiBaseUrl = "/api/v1"): void {
  configureRuntime({
    apiBaseUrl,
    sseBaseUrl: "/api/v1/events",
    buildVersion: "test",
    releaseEnv: "test",
  });
}

function installBundleResponses(
  mediaUrl = "https://media.invalid/canonical.mp4",
) {
  const baseFixture = createVisualAnnotationBundle({
    mode: "annotation",
    cameraCount: 4,
  });
  const data = episodeDataReferenceWireSchema.parse({
    identity: {
      organization_id: visualAnnotationScope.organizationId,
      project_id: visualAnnotationScope.projectId,
      region_code: visualAnnotationScope.regionCode,
      dataset_id: baseFixture.task.dataset_id,
      episode_id: "episode-visual-0142",
      rollout_id: baseFixture.task.rollout_id,
    },
    data_version_id: "dv_" + "a".repeat(64),
    version: 2,
    storage_format: "lerobot_v3",
    content_hash: "b".repeat(64),
    schema_snapshot_id: "visual-annotation-schema-v1",
    package_prefix: "episodes/visual-0142/v2",
    frame_count: baseFixture.task.base_step_count,
  });
  const binding = { base_lance_version: null, data_ref: data };
  const bindTask = <T extends typeof baseFixture.task>(row: T): T => ({
    ...row,
    ...binding,
    creation_source: "SYSTEM_EPISODE" as const,
  });
  const task = bindTask(baseFixture.task);
  const fixture = {
    ...baseFixture,
    task,
    tasks: baseFixture.tasks.map((row) =>
      row.task_id === task.task_id ? bindTask(row) : row,
    ),
    draft: baseFixture.draft ? { ...baseFixture.draft, ...binding } : null,
    history: {
      ...baseFixture.history,
      task,
      revisions: baseFixture.history.revisions.map((r) => ({ ...r, ...binding })),
      submissions: baseFixture.history.submissions.map((s) => ({ ...s, ...binding })),
      reviews: baseFixture.history.reviews.map((r) => ({ ...r, data_ref: data })),
    },
  };
  const packageMetadata = {
    data,
    info: {
      fps: 30,
      total_frames: data.frame_count,
      features: Object.fromEntries(
        (fixture.manifest?.cameras ?? []).map((cam) => [cam.camera_id, { dtype: "video" }]),
      ),
      "hc.feature_mapping": Object.fromEntries(
        (fixture.manifest?.cameras ?? []).map((cam) => [cam.topic, cam.camera_id]),
      ),
    },
    modalities: { depth: {} },
  };
  requestMock.mockImplementation(async (options) => {
    if (options.path === `/annotation-tasks/${fixture.task.task_id}`)
      return fixture.task as never;
    if (
      options.path ===
      `/projects/${visualAnnotationScope.projectId}/annotation-tasks`
    )
      return fixture.tasks as never;
    if (options.path.endsWith("/draft")) return fixture.draft as never;
    if (options.path.endsWith("/history")) return fixture.history as never;
    if (options.path.includes("/tag-schemas/")) return fixture.schema as never;
    if (options.path.endsWith(`/data-versions/${data.data_version_id}`))
      return packageMetadata as never;
    if (options.path.endsWith("/logical"))
      return bundleLogicalFixture(fixture, visualAnnotationScope) as never;
    if (options.path.endsWith("/media/authorize"))
      return logicalMediaFixture(
        bundleLogicalFixture(fixture, visualAnnotationScope),
        decodeURIComponent(options.path.split("/streams/")[1]!.split("/")[0]!),
        mediaUrl,
      ) as never;
    throw new Error(`Unexpected request ${options.method} ${options.path}`);
  });
  return fixture;
}

describe("P08 formal runtime annotation adapter", () => {
  it("starts logical data and dependent metadata without waiting for a slow draft", async () => {
    installRuntime();
    const fixture = installBundleResponses();
    const respond = requestMock.getMockImplementation()!;
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    requestMock.mockImplementation(async options => {
      if (options.path.endsWith("/draft")) await gate;
      return respond(options);
    });
    const pending = loadRuntimeAnnotationBundle(visualAnnotationScope, fixture.task.task_id, "annotation");
    await vi.waitFor(() => {
      const paths = requestMock.mock.calls.map(([options]) => options.path);
      expect(paths.some(path => path.endsWith("/logical"))).toBe(true);
      expect(paths.some(path => path.includes("/tag-schemas/"))).toBe(true);
      expect(paths.some(path => path.includes("/data-versions/"))).toBe(true);
    });
    release();await pending;
  });
  it("limits the default cockpit to four cameras and separates Tag levels into colored lanes", () => {
    const fixture = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 8,
    });
    const root = fixture.draft!.tags[0]!;
    const overlappingRoot = {
      ...root,
      annotation_id: "annotation-overlapping-root",
      tag_id: "manual-overlapping-root",
      label: "重叠一级 Tag",
      parent_annotation_id: null,
      path: ["manual-overlapping-root"],
      start_step: root.start_step + 10,
      end_step: root.end_step - 10,
    };
    const child = {
      ...root,
      annotation_id: "annotation-child",
      tag_id: "manual-child",
      label: "二级 Tag",
      parent_annotation_id: root.annotation_id,
      path: [...root.path, "manual-child"],
      start_step: root.start_step + 20,
      end_step: root.end_step - 20,
    };
    const clock = createPlaybackClock({ startNs: "0", endNs: "1000000000" });
    const adapter = buildRuntimeWorkbenchAdapter({
      bundle: fixture,
      scope: visualAnnotationScope,
      mode: "annotation",
      clock,
      tags: [root, overlappingRoot, child],
      cameraLimit: 4,
      cameraSlotCount: 4,
      readOnly: false,
    });

    expect(adapter.cameraStreams).toHaveLength(4);
    const tagTracks = adapter.timelineTracks.filter((track) =>
      track.id.startsWith("tag-intervals"),
    );
    expect(tagTracks.map((track) => track.label)).toEqual([
      "Tag L1",
      "Tag L1 · 2",
      "Tag L2",
    ]);
    expect(tagTracks.map((track) => track.segments[0]?.tone)).toEqual([
      "tag-level-1",
      "tag-level-1",
      "tag-level-2",
    ]);
    expect(
      tagTracks
        .flatMap((track) => track.segments)
        .every((segment) => Boolean(segment.activatePlayback)),
    ).toBe(true);
    expect(adapter.timelineTracks.map((track) => track.label)).not.toContain(
      "30 Hz 对齐",
    );
    expect(adapter.timelineTracks.map((track) => track.label)).not.toContain(
      "数据修订",
    );
    clock.dispose();
  });

  it("pads one real camera into the first slot of a four-camera annotation grid", () => {
    const fixture = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 1,
    });
    const clock = createPlaybackClock({ startNs: "0", endNs: "1000000000" });
    const adapter = buildRuntimeWorkbenchAdapter({
      bundle: fixture,
      scope: visualAnnotationScope,
      mode: "annotation",
      clock,
      tags: fixture.draft?.tags ?? [],
      cameraLimit: 4,
      cameraSlotCount: 4,
      readOnly: false,
    });

    expect(adapter.cameraStreams).toHaveLength(4);
    expect(adapter.cameraStreams[0]).toMatchObject({
      id: fixture.manifest?.cameras[0]?.camera_id,
      availability: "ready",
    });
    expect(adapter.cameraStreams.slice(1)).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          semanticRole: "camera-slot-placeholder",
          availability: "missing",
        }),
      ]),
    );
    clock.dispose();
  });

  it("accepts the real SessionBootstrap scope when organization is absent", () => {
    expect(
      runtimeAnnotationScopeFromShell({
        organizationId: "",
        projectId: "project-real",
        regionCode: "cn-real",
      }),
    ).toEqual({
      organizationId: "",
      projectId: "project-real",
      regionCode: "cn-real",
    });
  });

  it("loads one strict, scope-bound revision page through the generated operation", async () => {
    requestMock.mockResolvedValue({
      items: [
        {
          task_id: "task-revision-1",
          project_id: visualAnnotationScope.projectId,
          region_code: visualAnnotationScope.regionCode,
          dataset_id: "dataset-revision-1",
          dataset_version: 4,
          rollout_id: "rollout-revision-1",
          status: "SUBMITTED",
          latest_revision: {
            revision: 3,
            origin: "ANNOTATION",
            author_id: "annotator-1",
            content_hash: "a".repeat(64),
            created_at: "2026-08-20T08:00:00Z",
          },
          submitted_revision: 3,
          current_submission_id: "submission-revision-1",
          approved_revision: null,
          approved_review_id: null,
          updated_at: "2026-08-20T08:01:00Z",
        },
      ],
      page_info: {
        has_next_page: true,
        has_previous_page: false,
        start_cursor: null,
        end_cursor: "signed-next-cursor",
      },
      snapshot_at: "2026-08-20T08:02:00Z",
    } as never);

    const result = await listRuntimeAnnotationRevisionThreads(
      visualAnnotationScope,
      {
        status: "SUBMITTED",
        origin: "ANNOTATION",
        limit: 20,
      },
    );

    expect(result.items[0]?.task_id).toBe("task-revision-1");
    expect(requestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "GET",
        path: "/annotations/revisions",
        scope: visualAnnotationScope,
        query: {
          status: "SUBMITTED",
          origin: "ANNOTATION",
          after: undefined,
          limit: 20,
        },
      }),
    );
  });

  it("fails closed when a revision page crosses the selected scope", async () => {
    requestMock.mockResolvedValue({
      items: [
        {
          task_id: "task-revision-other",
          project_id: "other-project",
          region_code: visualAnnotationScope.regionCode,
          dataset_id: "dataset-revision-1",
          dataset_version: 4,
          rollout_id: "rollout-revision-1",
          status: "DRAFT",
          latest_revision: {
            revision: 0,
            origin: "ANNOTATION",
            author_id: "annotator-1",
            content_hash: "a".repeat(64),
            created_at: "2026-08-20T08:00:00Z",
          },
          updated_at: "2026-08-20T08:01:00Z",
        },
      ],
      page_info: {
        has_next_page: false,
        has_previous_page: false,
      },
      snapshot_at: "2026-08-20T08:02:00Z",
    } as never);

    await expect(
      listRuntimeAnnotationRevisionThreads(visualAnnotationScope),
    ).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
  });

  it("loads task, draft, history, fixed Schema and package Manifest without legacy Lance or manifest fallback", async () => {
    const fixture = installBundleResponses();
    const bundle = await loadRuntimeAnnotationBundle(
      visualAnnotationScope,
      fixture.task.task_id,
      "annotation",
    );
    expect(bundle.task.task_id).toBe(fixture.task.task_id);
    expect(bundle.schema.version).toBe(fixture.task.tag_schema_version);
    expect(bundle.manifest?.cameras).toHaveLength(4);
    expect(bundle.manifestIssue).toBeNull();
    const paths = requestMock.mock.calls.map(([options]) => options.path);
    expect(paths.some((p) => p.includes("/data-versions/"))).toBe(true);
    expect(paths.some((p) => /lance-versions|manifest-discovery/.test(p))).toBe(false);
  });

  it("retains collection and upload metadata on the current task after loading and refreshing its details", async () => {
    const fixture = installBundleResponses();
    const metadata = {
      collection_task_id: "capture-31", collection_task_code: "00000031",
      display_label: "任务 31 · Episode 12", uploaded_at: "2026-09-02T08:00:00Z",
    };
    const listed = { ...fixture.task, ...metadata, assignee_id: null, state_version: 0 };
    const bundle = await loadRuntimeAnnotationBundle(
      visualAnnotationScope, fixture.task.task_id, "annotation", undefined, [listed],
    );
    const refreshed = await refreshRuntimeAnnotationBundle(visualAnnotationScope, bundle);
    for (const result of [bundle, refreshed]) {
      expect(result.task).toMatchObject({
        ...metadata, assignee_id: fixture.task.assignee_id, state_version: fixture.task.state_version,
      });
      expect(result.tasks.find(row => row.task_id === fixture.task.task_id)).toEqual(result.task);
    }
  });

  it("creates an annotation draft through the real task-claim operation", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    const unassignedTask = { ...fixture.task, assignee_id: null };
    requestMock.mockResolvedValue({
      ...unassignedTask,
      assignee_id: "current-annotator",
    } as never);

    await claimRuntimeAnnotationTask(visualAnnotationScope, unassignedTask);

    expect(requestMock).toHaveBeenCalledOnce();
    expect(requestMock).toHaveBeenCalledWith({
      method: "POST",
      path: `/annotation-tasks/${fixture.task.task_id}/claim`,
      scope: visualAnnotationScope,
    });
  });

  it("only resolves the exact active submitted snapshot, never Schema publication alone", () => {
    const bundle = createVisualAnnotationBundle({ mode: "tag-review" });
    expect(resolveReviewSubmission(bundle)?.submission_id).toBe(
      bundle.task.current_submission_id,
    );
    expect(
      resolveReviewSubmission({
        ...bundle,
        task: { ...bundle.task, status: "DRAFT" },
      }),
    ).toBeNull();
    expect(
      resolveReviewSubmission({
        ...bundle,
        task: {
          ...bundle.task,
          current_submission_id: "stale-submission",
        },
      }),
    ).toBeNull();
  });

  it("fails closed with ANNOTATION_DATA_BINDING_MISSING when data_ref is missing", async () => {
    const legacyFixture = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 4,
    });
    requestMock.mockImplementation(async (options) => {
      if (options.path === `/annotation-tasks/${legacyFixture.task.task_id}`)
        return legacyFixture.task as never;
      if (
        options.path ===
        `/projects/${visualAnnotationScope.projectId}/annotation-tasks`
      )
        return legacyFixture.tasks as never;
      if (options.path.endsWith("/draft")) return legacyFixture.draft as never;
      if (options.path.endsWith("/history")) return legacyFixture.history as never;
      if (options.path.includes("/tag-schemas/"))
        return legacyFixture.schema as never;
      if (options.path.endsWith("/logical"))
        return bundleLogicalFixture(legacyFixture, visualAnnotationScope) as never;
      throw new Error(`Unexpected request ${options.path}`);
    });
    await expect(
      loadRuntimeAnnotationBundle(
        visualAnnotationScope,
        legacyFixture.task.task_id,
        "annotation",
      ),
    ).rejects.toMatchObject({
      operationErrors: expect.arrayContaining([
        expect.objectContaining({ code: "ANNOTATION_DATA_BINDING_MISSING" }),
      ]),
    });
  });

  it("sends the generated SaveDraftRequest fields with If-Match", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    requestMock.mockResolvedValue(fixture.history.revisions.at(-1) as never);
    await saveRuntimeAnnotationDraft(
      visualAnnotationScope,
      fixture.task,
      fixture.draft!,
      fixture.draft!.tags,
    );
    expect(requestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "POST",
        path: `/annotation-tasks/${fixture.task.task_id}/revisions`,
        ifMatch: fixture.task.etag,
        body: expect.objectContaining({
          expected_revision: fixture.task.current_revision,
          operations: fixture.draft!.operations,
          tags: fixture.draft!.tags,
        }),
      }),
    );
  });

  it("refreshes saved annotation facts without replacing playback data or fetching it again", async () => {
    installRuntime();
    const fixture = installBundleResponses();
    const bundle = await loadRuntimeAnnotationBundle(visualAnnotationScope, fixture.task.task_id, "annotation");
    const task = { ...bundle.task, current_revision: bundle.task.current_revision + 1, etag: '"saved-etag"' };
    const draft = { ...bundle.draft!, revision: task.current_revision, etag: task.etag };
    const history = { ...bundle.history, task };
    requestMock.mockClear();
    requestMock.mockImplementation(async ({ path }) => {
      if (path.endsWith("/history")) return history as never;
      if (path.endsWith("/draft")) return draft as never;
      throw new Error(`Unexpected playback reload: ${path}`);
    });

    const saved = await refreshRuntimeAnnotationBundle(visualAnnotationScope, bundle);

    expect(requestMock).toHaveBeenCalledTimes(2);
    expect(saved.task).toBe(task);
    expect(saved.draft).toBe(draft);
    expect(saved.history).toBe(history);
    expect(saved.tasks.find((candidate) => candidate.task_id === task.task_id)).toBe(task);
    expect(saved.logical).toBe(bundle.logical);
    expect(saved.manifest).toBe(bundle.manifest);
    expect(saved.datasetVersion).toBe(bundle.datasetVersion);
    expect(saved.schema).toBe(bundle.schema);
  });

  it.each(["revision", "etag", "task_id", "tag_schema_id"] as const)(
    "rejects inconsistent saved draft %s without replacing the current data", async (field) => {
      const bundle = createVisualAnnotationBundle({ mode: "annotation" });
      const draft = { ...bundle.draft!, [field]: field === "revision" ? 99 : "different" };
      requestMock.mockImplementation(async ({ path }) =>
        (path.endsWith("/history") ? bundle.history : draft) as never);
      await expect(refreshRuntimeAnnotationBundle(visualAnnotationScope, bundle))
        .rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
    },
  );

  it("refreshes reviewed state without requesting an annotator draft or reloading playback", async () => {
    const bundle = createVisualAnnotationBundle({ mode: "tag-review" });
    const task = { ...bundle.task, status: "APPROVED" as const, state_version: bundle.task.state_version + 1, etag: '"reviewed"' };
    const history = { ...bundle.history, task };
    requestMock.mockImplementation(async ({ path }) => {
      if (path.endsWith("/history")) return history as never;
      throw new Error(`Unexpected reviewer request: ${path}`);
    });
    const refreshed = await refreshRuntimeAnnotationBundle(visualAnnotationScope, bundle, "tag-review");
    expect(requestMock).toHaveBeenCalledOnce();
    expect(refreshed.task).toBe(task);
    expect(refreshed.history).toBe(history);
    expect(refreshed.draft).toBeNull();
    expect(refreshed.manifest).toBe(bundle.manifest);
    expect(refreshed.logical).toBe(bundle.logical);
    expect(refreshed.tasks.find(candidate => candidate.task_id === task.task_id)).toBe(task);
  });

  it("reopens the exact approved snapshot without replaying its data operations", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    const task = { ...fixture.task, status: "APPROVED" as const,
      approved_revision: fixture.task.current_revision };
    const source = { ...fixture.history.revisions.at(-1)!, episode_outcome: "fail" as const, operations: [
      { operation_id: "already-applied", kind: "EXCLUDE" as const, start_step: 10, end_step: 20 },
    ] };
    const next = { ...source, revision: source.revision + 1, parent_revision: source.revision, operations: [] };
    requestMock.mockResolvedValueOnce(source as never).mockResolvedValueOnce(next as never);

    expect(await reopenRuntimeAnnotationTask(visualAnnotationScope, task)).toEqual(next);
    expect(requestMock).toHaveBeenNthCalledWith(1, expect.objectContaining({
      method: "GET", path: `/annotation-tasks/${task.task_id}/revisions/${task.current_revision}`,
    }));
    expect(requestMock).toHaveBeenNthCalledWith(2, expect.objectContaining({
      method: "POST", path: `/annotation-tasks/${task.task_id}/revisions`, ifMatch: task.etag,
      body: { expected_revision: task.current_revision, operations: [], tags: source.tags, episode_outcome: "fail",
        client_mutation_id: expect.stringMatching(/^reopen-/) },
    }));
  });

  it.each(["DRAFT", "SUBMITTED", "NEEDS_REVISION", "REJECTED"] as const)(
    "does not reopen a %s task", async status => {
      const fixture = createVisualAnnotationBundle({ mode: "annotation" });
      await expect(reopenRuntimeAnnotationTask(visualAnnotationScope, { ...fixture.task, status }))
        .rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
      expect(requestMock).not.toHaveBeenCalled();
    },
  );

  it("does not reopen a snapshot from another task", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    const task = { ...fixture.task, status: "APPROVED" as const, approved_revision: fixture.task.current_revision };
    requestMock.mockResolvedValueOnce({ ...fixture.history.revisions.at(-1), task_id: "another-task" } as never);
    await expect(reopenRuntimeAnnotationTask(visualAnnotationScope, task)).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
    expect(requestMock).toHaveBeenCalledTimes(1);
  });

  it("surfaces a concurrent update when reopening without retrying a stale write", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    const task = { ...fixture.task, status: "APPROVED" as const, approved_revision: fixture.task.current_revision };
    requestMock.mockResolvedValueOnce(fixture.history.revisions.at(-1) as never)
      .mockRejectedValueOnce(createDomainError({ code: "VERSION_CONFLICT", message: "任务已更新",
        fieldErrors: [], operationErrors: [], blockedReasons: [], requestId: null, retryable: false, httpStatus: 409 }));
    await expect(reopenRuntimeAnnotationTask(visualAnnotationScope, task)).rejects.toMatchObject({ code: "VERSION_CONFLICT" });
    expect(requestMock).toHaveBeenCalledTimes(2);
  });

  it("blocks annotation mutations before transport when the task is read-only", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    const submittedTask = { ...fixture.task, status: "SUBMITTED" as const };

    await expect(
      claimRuntimeAnnotationTask(visualAnnotationScope, fixture.task),
    ).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
    await expect(
      saveRuntimeAnnotationDraft(
        visualAnnotationScope,
        submittedTask,
        fixture.draft!,
        fixture.draft!.tags,
      ),
    ).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
    await expect(
      restoreRuntimeAnnotationRevision(visualAnnotationScope, submittedTask, 1),
    ).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
    await expect(
      createRuntimeAutoAnnotationJob(visualAnnotationScope, submittedTask, {
        provider: "vlm",
        model: "vision-v1",
        startStep: 0,
        endStep: 10,
      }),
    ).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });
    expect(requestMock).not.toHaveBeenCalled();
  });

  it("restores a historical revision through the formal append-only endpoint", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    requestMock.mockResolvedValue({
      ...(fixture.history.revisions.at(-1) as object),
      origin: "ANNOTATION_RESTORE",
      parent_revision: fixture.task.current_revision,
      revision: fixture.task.current_revision + 1,
    } as never);

    await restoreRuntimeAnnotationRevision(
      visualAnnotationScope,
      fixture.task,
      0,
    );

    expect(requestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "POST",
        path: `/annotation-tasks/${fixture.task.task_id}/revisions:restore`,
        ifMatch: fixture.task.etag,
        body: expect.objectContaining({
          expected_revision: fixture.task.current_revision,
          target_revision: 0,
        }),
      }),
    );
  });

  it("loads a strict provider capability and creates a source-revision-bound durable job", async () => {
    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    requestMock
      .mockResolvedValueOnce({
        enabled: true,
        code: null,
        providers: [{ provider: "vlm", models: ["vision-v1"] }],
        max_concurrent_jobs_per_project: 4,
        max_jobs_per_hour: 60,
        daily_cost_limit_micros: 5_000_000,
      } as never)
      .mockResolvedValueOnce({
        job_id: "71b98020-d722-4b3b-960c-65bb1fd89ed1",
        project_id: visualAnnotationScope.projectId,
        region_code: visualAnnotationScope.regionCode,
        task_id: fixture.task.task_id,
        source_revision: fixture.task.current_revision,
        provider: "vlm",
        model: "vision-v1",
        input_selection: {
          start_step: 10,
          end_step: 20,
          modalities: [],
        },
        status: "QUEUED",
        progress_percent: 0,
        estimated_cost_micros: 1_000,
        created_by: "annotator",
        created_at: "2026-08-24T03:00:00Z",
        updated_at: "2026-08-24T03:00:00Z",
      } as never);

    const capability = await loadRuntimeAutoAnnotationCapability(
      visualAnnotationScope,
    );
    const job = await createRuntimeAutoAnnotationJob(
      visualAnnotationScope,
      fixture.task,
      {
        provider: capability.providers[0]!.provider,
        model: capability.providers[0]!.models[0]!,
        startStep: 10,
        endStep: 20,
      },
    );

    expect(job.status).toBe("QUEUED");
    expect(requestMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        method: "POST",
        path: `/annotation-tasks/${fixture.task.task_id}/auto-annotation`,
        idempotencyKey: expect.stringMatching(/^auto-annotation-/u),
        body: {
          revision: fixture.task.current_revision,
          provider: "vlm",
          model: "vision-v1",
          input_selection: {
            start_step: 10,
            end_step: 20,
            modalities: [],
          },
        },
      }),
    );
  });

  it("fails closed on contradictory provider capability and applies results with task CAS", async () => {
    requestMock.mockResolvedValueOnce({
      enabled: true,
      code: null,
      providers: [],
      max_concurrent_jobs_per_project: 4,
      max_jobs_per_hour: 60,
      daily_cost_limit_micros: 5_000_000,
    } as never);
    await expect(
      loadRuntimeAutoAnnotationCapability(visualAnnotationScope),
    ).rejects.toMatchObject({ code: "CONTRACT_MISMATCH" });

    const fixture = createVisualAnnotationBundle({ mode: "annotation" });
    const job = {
      job_id: "71b98020-d722-4b3b-960c-65bb1fd89ed1",
      project_id: visualAnnotationScope.projectId,
      region_code: visualAnnotationScope.regionCode,
      task_id: fixture.task.task_id,
      source_revision: fixture.task.current_revision,
      provider: "vlm",
      model: "vision-v1",
      input_selection: { start_step: 0, end_step: 100, modalities: [] },
      status: "SUCCEEDED" as const,
      progress_percent: 100,
      tags: fixture.draft!.tags,
      operations: fixture.draft!.operations,
      usage: { input_units: 100, output_units: 1, cost_micros: 1_000 },
      estimated_cost_micros: 1_000,
      created_by: "annotator",
      created_at: "2026-08-24T03:00:00Z",
      updated_at: "2026-08-24T03:00:01Z",
    };
    requestMock.mockResolvedValueOnce({
      ...fixture.history.revisions.at(-1),
      revision: fixture.task.current_revision + 1,
      parent_revision: fixture.task.current_revision,
    } as never);

    await applyRuntimeAutoAnnotationJob(
      visualAnnotationScope,
      fixture.task,
      job,
    );

    expect(requestMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        method: "POST",
        path: `/annotation-tasks/${fixture.task.task_id}/auto-annotation-jobs/${job.job_id}:apply`,
        ifMatch: fixture.task.etag,
        body: { expected_revision: fixture.task.current_revision },
      }),
    );
  });

  it("authorizes canonical media when model services are unavailable", async () => {
    installRuntime();
    const fixture = installBundleResponses();
    const respond = requestMock.getMockImplementation()!;
    requestMock.mockImplementation(async options => {
      if (options.query?.include_model || options.path.includes("/robot-scene"))
        throw new Error("model service unavailable");
      return respond(options);
    });
    const bundle = await loadRuntimeAnnotationBundle(
      visualAnnotationScope,
      fixture.task.task_id,
      "annotation",
    );
    const clock = createPlaybackClock({ startNs: "0", endNs: "1000000000" });
    const adapter = buildRuntimeWorkbenchAdapter({
      bundle,
      scope: visualAnnotationScope,
      mode: "annotation",
      clock,
      tags: bundle.draft?.tags ?? [],
      readOnly: false,
    });
    const controller = new AbortController();
    const media = await adapter.cameraStreams[0]?.mediaSource?.authorize(
      controller.signal,
    );
    expect(media?.url).toBe("https://media.invalid/canonical.mp4");
    expect(requestMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        method: "POST",
        path: expect.stringContaining(
          `/logical/streams/${encodeURIComponent(fixture.manifest!.cameras[0]!.camera_id)}/media/authorize`,
        ),
        query: {
          snapshot_id: bundle.logical!.view.snapshot_id,
          snapshot_token: "fixed-task-token",
        },
        scope: visualAnnotationScope,
        scopeMode: "explicit",
      }),
    );
    clock.dispose();
  });

  it("constructs and authorizes all four logical cameras for a continuous Episode", async () => {
    installRuntime();
    const fixture = installBundleResponses();
    const bundle = await loadRuntimeAnnotationBundle(
      visualAnnotationScope,
      fixture.task.task_id,
      "annotation",
    );
    const clock = createPlaybackClock({ startNs: "0", endNs: "60000000000" });
    const adapter = buildRuntimeWorkbenchAdapter({
      bundle,
      scope: visualAnnotationScope,
      mode: "annotation",
      clock,
      tags: bundle.draft?.tags ?? [],
      cameraLimit: 4,
      cameraSlotCount: 4,
      readOnly: false,
    });

    const cameraStreams = adapter.cameraStreams.filter(
      (stream) => stream.semanticRole !== "camera-slot-placeholder",
    );
    const media = await Promise.all(
      cameraStreams.map((stream) =>
        stream.mediaSource!.authorize(new AbortController().signal),
      ),
    );
    expect(cameraStreams).toHaveLength(4);
    expect(media.every((item) => item.url.endsWith("canonical.mp4"))).toBe(
      true,
    );
    expect(
      requestMock.mock.calls
        .map(([options]) => options)
        .filter((options) => options.path.endsWith("/media/authorize"))
        .map((options) =>
          decodeURIComponent(
            options.path.split("/streams/")[1]!.split("/")[0]!,
          ),
        ),
    ).toEqual(fixture.manifest?.cameras.map((camera) => camera.camera_id));
    clock.dispose();
  });

  it("resolves a relative signed media capability on the configured API origin", async () => {
    installRuntime("https://api.example.test/api/v1");
    const fixture = installBundleResponses(
      "/objects/canonical.mp4?expires=1&sig=a",
    );
    const bundle = await loadRuntimeAnnotationBundle(
      visualAnnotationScope,
      fixture.task.task_id,
      "annotation",
    );
    const clock = createPlaybackClock({ startNs: "0", endNs: "1000000000" });
    const adapter = buildRuntimeWorkbenchAdapter({
      bundle,
      scope: visualAnnotationScope,
      mode: "annotation",
      clock,
      tags: bundle.draft?.tags ?? [],
      readOnly: false,
    });
    const media = await adapter.cameraStreams[0]?.mediaSource?.authorize(
      new AbortController().signal,
    );

    expect(media?.url).toBe(
      "https://api.example.test/objects/canonical.mp4?expires=1&sig=a",
    );
    clock.dispose();
  });
});
