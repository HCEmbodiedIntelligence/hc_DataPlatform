import { z } from "zod";
import type { RobotModelVersion } from "../../../entities/robot-model";
import { request } from "../../../shared/api/http-client";
import { createDomainError } from "../../../shared/api/domain-error";
import { createSessionScopeLease } from "../../../shared/api/session-scope-lease";
import type { components } from "../../../shared/api/generated/platform";
import { parseOrganizationWire, parseWire } from "../../../shared/api/validate";
import { getRuntimeConfig } from "../../../shared/config/runtime";
import { getRobotBootstrap } from "../../robots/api/client";
import type { Scope } from "../../../shared/scope/model";
import {
  authorizedModelSceneAssets,
  type ModelLoadProgress,
} from "../../viewer/model/scene/authorized-model-cache";
import {
  adaptRobotModel,
  adaptRobotModelVersion,
  assetDownloadWireSchema,
  assetPageWireSchema,
  bindingPageWireSchema,
  bindingWireSchema,
  id,
  jointMappingPageWireSchema,
  pageInfoSchema,
  preflightWireSchema,
  robotModelAssetUploadEnvelopeWireSchema,
  robotModelsPageWireSchema,
  robotModelVersionEnvelopeWireSchema,
  robotModelViewerAssetGrantWire,
  scopeSchema,
  type CreateRobotModelAssetUploadRequest,
  type PublishRobotModelVersionRequest,
  type ReplaceRobotModelJointMappingsRequest,
  type RobotModelAsset,
  type RobotModelAssetDownloadAuthorization,
  type RobotModelBinding,
  type RobotModelJointMapping,
  type RobotModelPublishPreflight,
} from "./schemas";

export async function getRobotModelVersion(
  organizationId: string,
  versionId: string,
  signal?: AbortSignal,
): Promise<RobotModelVersion> {
  const raw = await request<unknown>({
    method: "GET",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
  });
  return adaptRobotModelVersion(
    parseOrganizationWire(
      robotModelVersionEnvelopeWireSchema,
      raw,
      {
        endpoint: "getRobotModelVersion",
      },
      organizationId,
    ).data,
  );
}

export async function deleteRobotModel(
  organizationId: string,
  modelId: string,
): Promise<void> {
  await request<void>({
    method: "DELETE",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-models/${encodeURIComponent(modelId)}`,
    scopeMode: "explicit",
    scope: { organizationId },
    cache: "no-store",
  });
}

export async function discardRobotModelImport(
  organizationId: string,
  versionId: string,
  fallbackVersionId?: string,
  signal?: AbortSignal,
): Promise<void> {
  await request<void>({
    method: "DELETE",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}:discard-import`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
    query: fallbackVersionId
      ? { fallback_version_id: fallbackVersionId }
      : undefined,
    cache: "no-store",
  });
}

export interface CreateRobotModelIntent {
  readonly manufacturer: string;
  readonly modelCode: string;
  readonly displayName: string;
  readonly versionLabel: string;
  readonly idempotencyKey: string;
}

export async function createRobotModel(
  organizationId: string,
  intent: CreateRobotModelIntent,
  signal?: AbortSignal,
): Promise<RobotModelVersion> {
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-models`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
    body: {
      manufacturer: intent.manufacturer,
      model_code: intent.modelCode,
      display_name: intent.displayName,
      version_label: intent.versionLabel,
    },
    idempotencyKey: intent.idempotencyKey,
    cache: "no-store",
  });
  return adaptRobotModelVersion(
    parseOrganizationWire(
      robotModelVersionEnvelopeWireSchema,
      raw,
      {
        endpoint: "createRobotModel",
      },
      organizationId,
    ).data,
  );
}

export interface CreateRobotModelDraftIntent {
  readonly sourceVersionId: string;
  readonly versionLabel: string;
  readonly updateScope: "ASSETS" | "MAPPINGS";
  readonly idempotencyKey: string;
}

export async function createRobotModelDraft(
  organizationId: string,
  intent: CreateRobotModelDraftIntent,
  signal?: AbortSignal,
): Promise<RobotModelVersion> {
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(intent.sourceVersionId)}:create-draft`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
    body: {
      version_label: intent.versionLabel,
      update_scope: intent.updateScope,
    },
    idempotencyKey: intent.idempotencyKey,
    cache: "no-store",
  });
  return adaptRobotModelVersion(
    parseOrganizationWire(
      robotModelVersionEnvelopeWireSchema,
      raw,
      {
        endpoint: "createRobotModelDraft",
      },
      organizationId,
    ).data,
  );
}

export async function listRobotModelAssets(
  organizationId: string,
  versionId: string,
  signal?: AbortSignal,
): Promise<readonly RobotModelAsset[]> {
  const raw = await request<unknown>({
    method: "GET",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}/assets`,
    scopeMode: "explicit",
    scope: { organizationId },
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
  return parseOrganizationWire(
    assetPageWireSchema,
    raw,
    {
      endpoint: "listRobotModelAssets",
    },
    organizationId,
  ).items;
}

export async function authorizeRobotModelAssetDownload(
  organizationId: string,
  versionId: string,
  assetId: string,
  signal?: AbortSignal,
): Promise<RobotModelAssetDownloadAuthorization> {
  const raw = await request<unknown>({
    method: "GET",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}/assets/${encodeURIComponent(assetId)}/download`,
    scopeMode: "explicit",
    scope: { organizationId },
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
  return parseWire(assetDownloadWireSchema, raw, {
    endpoint: "authorizeRobotModelAssetDownload",
  });
}

/** Validate content identity before any viewer is allowed to reuse cached bytes. */
export function validateRobotModelViewerAssets(raw: unknown, assets: readonly RobotModelAsset[], endpoint: string) {
  const expected = assets.filter(asset => ["URDF", "MESH", "TEXTURE"].includes(asset.role));
  const grants = parseWire(z.array(robotModelViewerAssetGrantWire).refine(values =>
    values.length === expected.length && new Set(values.map(value => value.asset.asset_id)).size === expected.length &&
    values.every(value => expected.some(asset => asset.asset_id === value.asset.asset_id)),
  ), raw, { endpoint });
  const api = new URL(getRuntimeConfig().apiBaseUrl, globalThis.location?.origin ?? "http://localhost");
  return expected.map(asset => {
    const value = grants.find(item => item.asset.asset_id === asset.asset_id)!;
    const original = value.authorization;
    if (value.asset.sha256 !== asset.sha256 || value.asset.relative_path !== asset.relative_path ||
        value.asset.role !== asset.role || value.asset.size_bytes !== asset.size_bytes ||
        value.asset.media_type !== asset.media_type || original.asset_id !== asset.asset_id ||
        original.sha256 !== asset.sha256 || original.media_type !== asset.media_type ||
        Date.parse(original.expires_at) <= Date.now())
      throw new Error("模型资产与授权内容不一致或授权已失效");
    const preview = value.preview;
    if (preview && (asset.role !== "MESH" || preview.source_sha256 !== asset.sha256 ||
        preview.asset_id !== asset.asset_id || preview.size_bytes >= asset.size_bytes ||
        preview.media_type !== (preview.policy === "mesh-indexed-glb-v2" ? "model/gltf-binary" : "model/stl") ||
        Date.parse(preview.expires_at) <= Date.now()))
      throw new Error("轻量模型与原始资产不匹配");
    const selected = preview ?? original;
    const originalUrl = new URL(original.download_url, api.origin);
    const url = new URL(selected.download_url, originalUrl.origin);
    if ([originalUrl, url].some(candidate => !["http:", "https:"].includes(candidate.protocol) || candidate.username || candidate.password))
      throw new Error("模型资产下载地址无效");
    return { asset, grant: { ...selected, download_url: url.toString() }, sizeBytes: preview?.size_bytes ?? asset.size_bytes };
  });
}

/** Authorize the complete viewer in one round trip, then use the common loader. */
export async function authorizeRobotModelViewerAssets(
  organizationId: string,
  versionId: string,
  assets: readonly RobotModelAsset[],
  signal?: AbortSignal,
  options: { scope?: Scope; onLoadProgress?: ModelLoadProgress } = {},
) {
  const scope = options.scope ?? { organizationId };
  const lease = createSessionScopeLease(scope, signal);
  const endpoint = `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}/viewer-assets:authorize`;
  try {
    lease.signal.throwIfAborted();
    const raw = await request<unknown>({ method: "POST", path: endpoint, scopeMode: "explicit",
      scope: { organizationId }, cache: "no-store", signal: lease.signal });
    lease.signal.throwIfAborted();
    const page = parseOrganizationWire(z.object({
      version_id: z.literal(versionId), items: z.array(robotModelViewerAssetGrantWire), scope: scopeSchema, request_id: id,
    }), raw, { endpoint }, organizationId);
    const grants = validateRobotModelViewerAssets(page.items, assets, endpoint);
    return authorizedModelSceneAssets(grants, scope, options.onLoadProgress);
  } finally { lease.release(); }
}

export async function listRobotModelJointMappings(
  organizationId: string,
  versionId: string,
  signal?: AbortSignal,
): Promise<readonly RobotModelJointMapping[]> {
  const raw = await request<unknown>({
    method: "GET",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}/joint-mappings`,
    scopeMode: "explicit",
    scope: { organizationId },
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
  return parseOrganizationWire(
    jointMappingPageWireSchema,
    raw,
    {
      endpoint: "listRobotModelJointMappings",
    },
    organizationId,
  ).items;
}

export async function listRobotModelBindings(
  organizationId: string,
  versionId: string,
  signal?: AbortSignal,
): Promise<readonly RobotModelBinding[]> {
  const raw = await request<unknown>({
    method: "GET",
    path: `/organizations/${encodeURIComponent(organizationId)}/robots/model-bindings`,
    scopeMode: "explicit",
    scope: { organizationId },
    query: { version_id: versionId },
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
  return parseOrganizationWire(
    bindingPageWireSchema,
    raw,
    {
      endpoint: "listRobotModelBindings",
    },
    organizationId,
  ).items;
}

export interface RobotBindingTarget {
  readonly robotId: string;
}

export async function loadRobotBindingTarget(
  organizationId: string,
  target: RobotBindingTarget,
): Promise<Readonly<{ robotId: string; displayName: string; etag: string }>> {
  const robot = await getRobotBootstrap(organizationId, target.robotId);
  return {
    robotId: robot.id,
    displayName: robot.displayName,
    etag: robot.etag,
  };
}

export interface BindRobotModelVersionIntent {
  readonly versionId: string;
  readonly robotId: string;
  readonly robotEtag: string;
  readonly idempotencyKey: string;
}

export async function bindRobotModelVersion(
  organizationId: string,
  intent: BindRobotModelVersionIntent,
): Promise<RobotModelBinding> {
  const body = { version_id: intent.versionId, robot_etag: intent.robotEtag };
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robots/${encodeURIComponent(intent.robotId)}/model-bindings`,
    scopeMode: "explicit",
    scope: { organizationId },
    body,
    idempotencyKey: intent.idempotencyKey,
    cache: "no-store",
  });
  return parseWire(bindingWireSchema, raw, {
    endpoint: "bindOrganizationRobotModel",
  });
}

export interface ReplaceRobotModelJointMappingsIntent {
  readonly versionId: string;
  readonly etag: string;
  readonly mappings: readonly RobotModelJointMapping[];
  readonly idempotencyKey: string;
}

export interface RobotModelPublishPreflightIntent {
  readonly versionId: string;
  readonly etag: string;
  readonly idempotencyKey: string;
}

export async function preflightRobotModelPublish(
  organizationId: string,
  intent: RobotModelPublishPreflightIntent,
  signal?: AbortSignal,
): Promise<RobotModelPublishPreflight> {
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(intent.versionId)}:preflight-publish`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
    ifMatch: intent.etag,
    idempotencyKey: intent.idempotencyKey,
    cache: "no-store",
  });
  return parseOrganizationWire(
    preflightWireSchema,
    raw,
    {
      endpoint: "preflightRobotModelPublish",
    },
    organizationId,
  ).data;
}

export interface RobotModelDangerousIntent {
  readonly versionId: string;
  readonly etag: string;
  readonly idempotencyKey: string;
  readonly preflightToken: string;
}

export interface UploadSessionIntent {
  readonly versionId: string;
  readonly files: CreateRobotModelAssetUploadRequest["files"];
  readonly idempotencyKey: string;
}

export async function listRobotModels(
  organizationId: string,
  filters: Readonly<Record<string, unknown>> = {},
  signal?: AbortSignal,
) {
  const raw = await request<unknown>({
    method: "GET",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-models`,
    scopeMode: "explicit",
    scope: { organizationId },
    query: filters,
    ...(signal ? { signal } : {}),
  });
  const page = parseOrganizationWire(
    robotModelsPageWireSchema,
    raw,
    { endpoint: "listRobotModels" },
    organizationId,
  );
  return {
    items: page.items.map(adaptRobotModel),
    pageInfo: page.page_info,
    snapshotAt: page.snapshot_at,
    requestId: page.request_id,
  };
}

export async function replaceRobotModelJointMappings(
  organizationId: string,
  intent: ReplaceRobotModelJointMappingsIntent,
  signal?: AbortSignal,
): Promise<RobotModelVersion> {
  const body = {
    mappings: [...intent.mappings],
  } satisfies ReplaceRobotModelJointMappingsRequest;
  const raw = await request<unknown>({
    method: "PUT",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(intent.versionId)}/joint-mappings`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
    body,
    ifMatch: intent.etag,
    idempotencyKey: intent.idempotencyKey,
    cache: "no-store",
  });
  return adaptRobotModelVersion(
    parseOrganizationWire(
      robotModelVersionEnvelopeWireSchema,
      raw,
      { endpoint: "replaceRobotModelJointMappings" },
      organizationId,
    ).data,
  );
}

export async function publishRobotModelVersion(
  organizationId: string,
  intent: RobotModelDangerousIntent,
  signal?: AbortSignal,
): Promise<RobotModelVersion> {
  const body = {
    preflight_token: intent.preflightToken,
  } satisfies PublishRobotModelVersionRequest;
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(intent.versionId)}:publish`,
    scopeMode: "explicit",
    scope: { organizationId },
    ...(signal ? { signal } : {}),
    body,
    idempotencyKey: intent.idempotencyKey,
    ifMatch: intent.etag,
    cache: "no-store",
  });
  return adaptRobotModelVersion(
    parseOrganizationWire(
      robotModelVersionEnvelopeWireSchema,
      raw,
      { endpoint: "publishRobotModelVersion" },
      organizationId,
    ).data,
  );
}

/** Ephemeral grants are returned directly to the caller and never enter Query Cache. */
export async function createRobotAssetUploadSession(
  organizationId: string,
  intent: UploadSessionIntent,
) {
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(intent.versionId)}/upload-sessions`,
    scopeMode: "explicit",
    scope: { organizationId },
    body: { files: intent.files } satisfies CreateRobotModelAssetUploadRequest,
    idempotencyKey: intent.idempotencyKey,
    cache: "no-store",
  });
  return parseOrganizationWire(
    robotModelAssetUploadEnvelopeWireSchema,
    raw,
    { endpoint: "createRobotModelAssetUploadSession" },
    organizationId,
  );
}
