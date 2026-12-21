import type {
  AdministrativeState,
  ConnectivityState,
  CredentialState,
  DataSourceAllowedAction,
  DataSourceDetail,
  DataSourceSummary,
  DecimalString,
  IngestScope,
  UnknownEnum,
} from "../../../entities/data-source";
import type { ConnectorConfiguration } from "../connectors/registry";
import type {
  DataSourcePageWire,
  DataSourceSummaryWire,
  DataSourceWire,
} from "./wire-schemas";

const DATA_SOURCE_ACTIONS = new Set([
  "VIEW",
  "EDIT_CONFIGURATION",
  "ROTATE_CREDENTIAL",
  "TEST_CONNECTION",
  "ENABLE",
  "DISABLE",
  "DELETE",
  "OPEN_UPLOADS",
]);
const ADMIN_STATES = new Set(["ENABLED", "DISABLED"]);
const CREDENTIAL_STATES = new Set([
  "NOT_REQUIRED",
  "MISSING",
  "CONFIGURED",
  "ROTATION_DUE",
  "EXPIRED",
  "REVOKED",
  "INVALID",
]);
const CONNECTIVITY_STATES = new Set([
  "UNKNOWN",
  "ONLINE",
  "DEGRADED",
  "OFFLINE",
  "AUTH_FAILED",
  "CONFIG_ERROR",
]);

function unknown(raw: string): UnknownEnum {
  return { kind: "UNKNOWN", raw };
}

function knownOrUnknown<T extends string>(
  value: string,
  known: ReadonlySet<string>,
): T | UnknownEnum {
  return known.has(value) ? (value as T) : unknown(value);
}

export function adaptScope(wire: {
  organization_id: string;
  project_id: string;
  region_code: string;
}): IngestScope {
  return {
    organizationId: wire.organization_id,
    projectId: wire.project_id,
    regionCode: wire.region_code,
  };
}

export function assertResponseScope(
  actual: IngestScope,
  expected: IngestScope,
): void {
  if (
    actual.organizationId !== expected.organizationId ||
    actual.projectId !== expected.projectId ||
    actual.regionCode !== expected.regionCode
  ) {
    throw new Error("SCOPE_MISMATCH");
  }
}

function adaptDataSourceBase(wire: DataSourceSummaryWire): DataSourceSummary {
  const sourceType = ["ROBOT", "EDGE_AGENT", "OSS_IMPORT"].includes(
    wire.source_type,
  )
    ? wire.source_type
    : unknown(wire.source_type);
  return {
    id: wire.id as DataSourceSummary["id"],
    scope: adaptScope(wire.scope),
    name: wire.name,
    sourceType,
    sourceFormat: wire.source_format,
    sourceFormatVersion: wire.source_format_version,
    adapterVersion: wire.adapter_version,
    binding:
      wire.binding.kind === "ROBOT"
        ? {
            kind: "ROBOT",
            robotId: wire.binding.robot_id,
            displayName: wire.binding.display_name,
          }
        : wire.binding.kind === "EDGE_AGENT"
          ? {
              kind: "EDGE_AGENT",
              agentId: wire.binding.agent_id,
              displayName: wire.binding.display_name,
            }
          : wire.binding.kind === "OSS_IMPORT"
            ? {
                kind: "OSS_IMPORT",
                sourceAlias: wire.binding.source_alias,
                displayName: wire.binding.display_name,
              }
            : {
                kind: "UNKNOWN",
                rawSourceType: wire.binding.raw,
                safeDisplayName: wire.binding.display_name,
              },
    administrativeState: knownOrUnknown<
      Exclude<AdministrativeState, UnknownEnum>
    >(wire.administrative_state, ADMIN_STATES),
    credential: {
      kind: wire.credential.kind,
      state: knownOrUnknown<Exclude<CredentialState, UnknownEnum>>(
        wire.credential.state,
        CREDENTIAL_STATES,
      ),
      configured:
        wire.credential.credential_ref !== null &&
        wire.credential.state !== "MISSING",
      maskedHint: wire.credential.masked_hint,
      version: wire.credential.version as DecimalString,
      updatedAt: wire.credential.updated_at,
      expiresAt: wire.credential.expires_at,
      rotationDueAt: wire.credential.rotation_due_at,
    },
    connectivity: {
      state: knownOrUnknown<Exclude<ConnectivityState, UnknownEnum>>(
        wire.connectivity.state,
        CONNECTIVITY_STATES,
      ),
      lastCheckState: wire.connectivity.last_check_state,
      observedConfigVersion: wire.connectivity
        .observed_config_version as DecimalString | null,
      observedCredentialVersion: wire.connectivity
        .observed_credential_version as DecimalString | null,
      checkedAt: wire.connectivity.checked_at,
      safeError: wire.connectivity.safe_error,
    },
    heartbeat: wire.heartbeat
      ? { state: wire.heartbeat.state, lastSeenAt: wire.heartbeat.last_seen_at }
      : null,
    uploadPolicy: {
      code: wire.upload_policy.code,
      label: wire.upload_policy.label,
      maxObjectSizeBytes: wire.upload_policy
        .max_object_size_bytes as DecimalString,
    },
    lastUpload: wire.last_upload
      ? {
          uploadId: wire.last_upload.upload_id,
          completedAt: wire.last_upload.completed_at,
          verifiedBytes: wire.last_upload.verified_bytes as DecimalString,
          lifecycleStatus: wire.last_upload.lifecycle_status,
        }
      : null,
    configVersion: wire.config_version as DecimalString,
    credentialVersion: wire.credential_version as DecimalString,
    etag: wire.etag as DataSourceSummary["etag"],
    allowedActions: wire.allowed_actions.filter(
      (action): action is DataSourceAllowedAction =>
        DATA_SOURCE_ACTIONS.has(action),
    ),
    blockedReasons: wire.blocked_reasons,
    createdAt: wire.created_at,
    updatedAt: wire.updated_at,
  };
}

function adaptConnectorConfiguration(
  wire: DataSourceWire["configuration"],
): ConnectorConfiguration {
  switch (wire.kind) {
    case "ROBOT":
      return {
        kind: "ROBOT",
        transport: wire.transport,
        endpointRef: wire.endpoint_ref,
        safeEndpointHint: wire.safe_endpoint_hint,
        tlsProfileId: wire.tls_profile_id,
      };
    case "EDGE_AGENT":
      return {
        kind: "EDGE_AGENT",
        agentId: wire.agent_id,
        transport: wire.transport,
        heartbeatPolicyId: wire.heartbeat_policy_id,
      };
    case "OSS_IMPORT":
      return {
        kind: "OSS_IMPORT",
        ossAccountAlias: wire.oss_account_alias,
        bucketAlias: wire.bucket_alias,
        prefixHint: wire.prefix_hint,
        roleRef: wire.role_ref,
        sourceRegionCode: wire.source_region_code,
      };
    case "UNKNOWN":
      return {
        kind: "UNKNOWN",
        rawType: wire.raw_source_type,
        safeProjection: {
          displayName: wire.safe_projection.display_name,
          connectorFamily: wire.safe_projection.connector_family,
          migrationHint: wire.safe_projection.migration_hint,
        },
      };
  }
}

export function adaptDataSource(
  wire: DataSourceWire,
  expectedScope?: IngestScope,
): DataSourceDetail<ConnectorConfiguration> {
  const source = {
    ...adaptDataSourceBase(wire),
    configuration: adaptConnectorConfiguration(wire.configuration),
  };
  if (expectedScope) assertResponseScope(source.scope, expectedScope);
  if (
    typeof source.sourceType === "string" &&
    source.sourceType !== source.configuration.kind
  ) {
    throw new Error(
      "CONTRACT_MISMATCH: connector discriminator does not match source_type",
    );
  }
  return source;
}

export interface DataSourcePage {
  readonly summary: {
    readonly totalCount: DecimalString;
    readonly onlineCount: DecimalString;
    readonly verifiedBytesToday: DecimalString | null;
    readonly abnormalCount: DecimalString;
    readonly asOf: string;
  };
  readonly items: readonly DataSourceSummary[];
  readonly pageInfo: {
    readonly hasNextPage: boolean;
    readonly hasPreviousPage: boolean;
    readonly startCursor: string | null;
    readonly endCursor: string | null;
  };
  readonly snapshotAt: string;
  readonly allowedActions: readonly string[];
  readonly requestId: string;
  readonly componentErrors: readonly {
    readonly component: string;
    readonly code: string;
    readonly message: string;
    readonly requestId: string;
  }[];
}

export function adaptDataSourcePage(
  wire: DataSourcePageWire,
  expectedScope?: IngestScope,
): DataSourcePage {
  const scope = adaptScope(wire.scope);
  if (expectedScope) assertResponseScope(scope, expectedScope);
  return {
    summary: {
      totalCount: wire.summary.total_count as DecimalString,
      onlineCount: wire.summary.online_count as DecimalString,
      verifiedBytesToday: wire.summary.verified_bytes_today as DecimalString | null,
      abnormalCount: wire.summary.abnormal_count as DecimalString,
      asOf: wire.summary.as_of,
    },
    items: wire.items.map(adaptDataSourceBase),
    pageInfo: {
      hasNextPage: wire.page_info.has_next_page,
      hasPreviousPage: wire.page_info.has_previous_page,
      startCursor: wire.page_info.start_cursor,
      endCursor: wire.page_info.end_cursor,
    },
    snapshotAt: wire.snapshot_at,
    allowedActions: wire.allowed_actions,
    requestId: wire.request_id,
    componentErrors: wire.component_errors.map((error) => ({
      component: error.component,
      code: error.code,
      message: error.message,
      requestId: error.request_id,
    })),
  };
}
