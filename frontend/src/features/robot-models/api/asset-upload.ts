import { z } from "zod";
import { createDomainError } from "../../../shared/api/domain-error";
import { createSessionScopeLease } from "../../../shared/api/session-scope-lease";
import { request } from "../../../shared/api/http-client";
import {
  parseOrganizationWire,
  parseWire,
} from "../../../shared/api/validate";
import { createRobotAssetUploadSession } from "./client";
import {
  assetPartAuthorizationPageWireSchema,
  assetPartAuthorizationWireSchema,
  robotModelAssetUploadEnvelopeWireSchema,
  type AuthorizeRobotModelAssetPartsRequest,
  type CompleteRobotModelAssetFileRequest,
  type CreateRobotModelAssetUploadRequest,
  type RobotModelAssetUploadInput,
} from "./schemas";

async function authorizeRobotModelAssetParts(
  organizationId: string,
  uploadId: string,
  relativePath: string,
  partNumbers: readonly number[],
  signal: AbortSignal,
): Promise<readonly z.infer<typeof assetPartAuthorizationWireSchema>[]> {
  const body = {
    relative_path: relativePath,
    part_numbers: [...partNumbers],
  } satisfies AuthorizeRobotModelAssetPartsRequest;
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-asset-uploads/${encodeURIComponent(uploadId)}:authorize-parts`,
    scopeMode: "explicit",
    scope: { organizationId },
    body,
    cache: "no-store",
    signal,
  });
  return parseWire(assetPartAuthorizationPageWireSchema, raw, {
    endpoint: "authorizeRobotModelAssetParts",
  }).items;
}

async function completeRobotModelAssetFile(
  organizationId: string,
  uploadId: string,
  relativePath: string,
  parts: readonly { readonly part_number: number; readonly etag: string }[],
  signal: AbortSignal,
) {
  const body = {
    relative_path: relativePath,
    parts: [...parts],
  } satisfies CompleteRobotModelAssetFileRequest;
  const raw = await request<unknown>({
    method: "POST",
    path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-asset-uploads/${encodeURIComponent(uploadId)}:complete-file`,
    scopeMode: "explicit",
    scope: { organizationId },
    body,
    cache: "no-store",
    signal,
  });
  return parseOrganizationWire(
    robotModelAssetUploadEnvelopeWireSchema,
    raw,
    {
      endpoint: "completeRobotModelAssetUploadFile",
    },
    organizationId,
  );
}

async function putAuthorizedAssetPart(
  url: string,
  body: Blob,
  signal: AbortSignal,
): Promise<string> {
  assertAssetTransferActive(signal);
  let response: Response;
  try {
    response = await fetch(url, {
      method: "PUT",
      body,
      cache: "no-store",
      credentials: "same-origin",
      signal,
    });
  } catch (error) {
    assertAssetTransferActive(signal);
    throw error;
  }
  assertAssetTransferActive(signal);
  if (!response.ok) {
    throw createAssetTransferError("ROBOT_MODEL_ASSET_PART_UPLOAD_FAILED");
  }
  const etag = response.headers.get("ETag");
  if (!etag) {
    throw createAssetTransferError("ROBOT_MODEL_ASSET_PART_ETAG_UNAVAILABLE");
  }
  return etag.replace(/^"|"$/gu, "");
}

function assertAssetTransferActive(signal: AbortSignal): void {
  if (signal.aborted)
    throw createDomainError({
      code: "NETWORK_ERROR",
      message: "请求已取消",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: null,
      retryable: false,
      httpStatus: null,
    });
}

function createAssetTransferError(problemCode: string): Error {
  const error = new Error("资产分片传输未完成，请使用同一上传会话重试。");
  error.name = problemCode;
  return error;
}

/**
 * Ephemeral upload grants live only in this call stack.  The mutation returns
 * the completed ledger envelope, never a presigned URL or multipart id.
 */
export async function uploadRobotModelAssets(
  organizationId: string,
  versionId: string,
  files: readonly RobotModelAssetUploadInput[],
  idempotencyKey: string,
  signal?: AbortSignal,
) {
  const lease = createSessionScopeLease({ organizationId }, signal);
  try {
    const body = {
      files: files.map((item) => ({
        relative_path: item.relativePath,
        role: item.role,
        media_type: item.mediaType,
        size_bytes: item.file.size,
        sha256: item.sha256,
      })),
    } satisfies CreateRobotModelAssetUploadRequest;
    const raw = await request<unknown>({
      method: "POST",
      path: `/organizations/${encodeURIComponent(organizationId)}/robot-model-versions/${encodeURIComponent(versionId)}/upload-sessions`,
      scopeMode: "explicit",
      scope: { organizationId },
      body,
      idempotencyKey,
      cache: "no-store",
      signal: lease.signal,
    });
    const session = parseOrganizationWire(
      robotModelAssetUploadEnvelopeWireSchema,
      raw,
      {
        endpoint: "createRobotModelAssetUploadSession",
      },
      organizationId,
    );
    for (const input of files) {
      const uploadedFile = session.data.files.find(
        (item) => item.relative_path === input.relativePath,
      );
      if (!uploadedFile) {
        throw createAssetTransferError(
          "ROBOT_MODEL_ASSET_UPLOAD_CONTRACT_MISMATCH",
        );
      }
      const authorizations = new Map(
        uploadedFile.part_authorizations.map((item) => [
          item.part_number,
          item,
        ]),
      );
      const completedParts: { part_number: number; etag: string }[] = [];
      for (
        let partNumber = 1;
        partNumber <= uploadedFile.total_parts;
        partNumber += 1
      ) {
        let authorization = authorizations.get(partNumber);
        if (!authorization) {
          const numbers = Array.from(
            {
              length: Math.min(256, uploadedFile.total_parts - partNumber + 1),
            },
            (_, index) => partNumber + index,
          );
          const refreshed = await authorizeRobotModelAssetParts(
            organizationId,
            session.data.upload_id,
            input.relativePath,
            numbers,
            lease.signal,
          );
          for (const item of refreshed)
            authorizations.set(item.part_number, item);
          authorization = authorizations.get(partNumber);
        }
        if (!authorization) {
          throw createAssetTransferError(
            "ROBOT_MODEL_ASSET_PART_AUTHORIZATION_MISSING",
          );
        }
        const start = (partNumber - 1) * uploadedFile.part_size_bytes;
        const etag = await putAuthorizedAssetPart(
          authorization.url,
          input.file.slice(
            start,
            Math.min(start + uploadedFile.part_size_bytes, input.file.size),
          ),
          lease.signal,
        );
        completedParts.push({ part_number: partNumber, etag });
      }
      await completeRobotModelAssetFile(
        organizationId,
        session.data.upload_id,
        input.relativePath,
        completedParts,
        lease.signal,
      );
    }
    return session.data.upload_id;
  } finally {
    lease.release();
  }
}
