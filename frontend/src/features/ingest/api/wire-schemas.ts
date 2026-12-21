import { z } from 'zod';

export const decimalStringWireSchema = z.string().regex(/^(0|[1-9]\d*)$/);
export const sha256WireSchema = z.string().regex(/^[a-f0-9]{64}$/);
export const isoDateTimeWireSchema = z.string().datetime({ offset: true });
export const idWireSchema = z.string().min(1).max(256);
export const etagWireSchema = z.string().min(1);

export const scopeWireSchema = z
  .object({
    organization_id: idWireSchema,
    project_id: idWireSchema,
    region_code: z.string().min(1),
  });

export const blockedReasonWireSchema = z.object({ code: z.string().min(1), message: z.string().min(1) });
export const safeErrorWireSchema = z
  .object({
    code: z.string().min(1),
    message: z.string().min(1),
    retryable: z.boolean(),
    request_id: idWireSchema,
  });

export const pageInfoWireSchema = z
  .object({
    has_next_page: z.boolean(),
    has_previous_page: z.boolean(),
    start_cursor: z.string().nullable(),
    end_cursor: z.string().nullable(),
  });

const actorWireSchema = z.object({ id: idWireSchema, display_name: z.string().min(1) });

export const robotConnectorConfigurationWireSchema = z
  .object({
    kind: z.literal('ROBOT'),
    transport: z.enum(['HTTPS', 'MQTTS']),
    endpoint_ref: idWireSchema,
    safe_endpoint_hint: z.string().max(300).nullable(),
    tls_profile_id: z.string().nullable(),
  });

export const edgeConnectorConfigurationWireSchema = z
  .object({
    kind: z.literal('EDGE_AGENT'),
    agent_id: idWireSchema,
    transport: z.enum(['OUTBOUND_HTTPS', 'MQTTS']),
    heartbeat_policy_id: idWireSchema,
  });

export const ossConnectorConfigurationWireSchema = z
  .object({
    kind: z.literal('OSS_IMPORT'),
    oss_account_alias: z.string().min(1).max(100),
    bucket_alias: z.string().min(1).max(100),
    prefix_hint: z.string().min(1).max(300),
    role_ref: idWireSchema,
    source_region_code: z.string().min(1),
  });

export const unknownConnectorConfigurationWireSchema = z
  .object({
    kind: z.literal('UNKNOWN'),
    raw_source_type: z.string().min(1),
    safe_projection: z
      .object({
        display_name: z.string().max(200).nullable(),
        connector_family: z.string().max(100).nullable(),
        migration_hint: z.string().max(500).nullable(),
      }),
  });

export const connectorConfigurationWireSchema = z.discriminatedUnion('kind', [
  robotConnectorConfigurationWireSchema,
  edgeConnectorConfigurationWireSchema,
  ossConnectorConfigurationWireSchema,
  unknownConnectorConfigurationWireSchema,
]);

const robotBindingWireSchema = z
  .object({ kind: z.literal('ROBOT'), robot_id: idWireSchema, display_name: z.string().min(1).max(200).nullable() });
const edgeBindingWireSchema = z
  .object({ kind: z.literal('EDGE_AGENT'), agent_id: idWireSchema, display_name: z.string().min(1).max(200).nullable() });
const ossBindingWireSchema = z
  .object({ kind: z.literal('OSS_IMPORT'), source_alias: z.string().min(1).max(200), display_name: z.string().min(1).max(200).nullable() });
const unknownBindingWireSchema = z
  .object({
    kind: z.literal('UNKNOWN'),
    raw: z.string().min(1).max(100),
    display_name: z.string().min(1).max(200).nullable(),
  });
export const dataSourceBindingWireSchema = z.discriminatedUnion('kind', [
  robotBindingWireSchema,
  edgeBindingWireSchema,
  ossBindingWireSchema,
  unknownBindingWireSchema,
]);

export const credentialSummaryWireSchema = z
  .object({
    kind: z.string().min(1),
    state: z.string().min(1),
    credential_ref: z.string().nullable(),
    masked_hint: z.string().nullable(),
    version: decimalStringWireSchema,
    updated_at: isoDateTimeWireSchema.nullable(),
    expires_at: isoDateTimeWireSchema.nullable(),
    rotation_due_at: isoDateTimeWireSchema.nullable(),
  });

export const connectivitySummaryWireSchema = z
  .object({
    state: z.string().min(1),
    last_check_state: z.string().min(1),
    observed_config_version: decimalStringWireSchema.nullable(),
    observed_credential_version: decimalStringWireSchema.nullable(),
    checked_at: isoDateTimeWireSchema.nullable(),
    safe_error: z.object({ code: z.string().min(1), message: z.string().min(1) }).nullable(),
  });

const dataSourceShape = {
  id: idWireSchema,
  scope: scopeWireSchema,
  name: z.string().min(1).max(128),
  source_type: z.string().min(1),
  source_format: z.string().min(1),
  source_format_version: z.string().nullable(),
  adapter_version: z.string().nullable(),
  binding: dataSourceBindingWireSchema,
  administrative_state: z.string().min(1),
  credential: credentialSummaryWireSchema,
  connectivity: connectivitySummaryWireSchema,
  heartbeat: z.object({ state: z.string().min(1), last_seen_at: isoDateTimeWireSchema.nullable() }).nullable(),
  upload_policy: z
    .object({ code: z.string().min(1), label: z.string().min(1), max_object_size_bytes: decimalStringWireSchema }),
  last_upload: z
    .object({
      upload_id: idWireSchema,
      completed_at: isoDateTimeWireSchema,
      verified_bytes: decimalStringWireSchema,
      lifecycle_status: z.string().min(1),
    })
    .nullable(),
  config_version: decimalStringWireSchema,
  credential_version: decimalStringWireSchema,
  etag: etagWireSchema,
  allowed_actions: z.array(z.string().min(1)),
  blocked_reasons: z.array(blockedReasonWireSchema),
  created_at: isoDateTimeWireSchema,
  updated_at: isoDateTimeWireSchema,
} as const;

export const dataSourceSummaryWireSchema = z.object(dataSourceShape);
export const dataSourceWireSchema = z.object({ ...dataSourceShape, configuration: connectorConfigurationWireSchema });

export const dataSourceEnvelopeWireSchema = z
  .object({
    data: dataSourceWireSchema,
    scope: scopeWireSchema,
    request_id: idWireSchema,
    contract_version: z.string().min(1),
  });

const dataSourceMetricsWireSchema = z
  .object({
    total_count: decimalStringWireSchema,
    online_count: decimalStringWireSchema,
    verified_bytes_today: decimalStringWireSchema.nullable(),
    abnormal_count: decimalStringWireSchema,
    as_of: isoDateTimeWireSchema,
    timezone: z.string().min(1),
    definition_version: z.string().min(1),
  });

const facetWireSchema = z.object({ value: z.string().min(1), label: z.string().min(1), count: decimalStringWireSchema });
export const dataSourcePageWireSchema = z
  .object({
    summary: dataSourceMetricsWireSchema,
    facets: z
      .object({
        source_types: z.array(facetWireSchema),
        source_formats: z.array(facetWireSchema),
        robots: z.array(z.object({ id: idWireSchema, name: z.string().min(1), count: decimalStringWireSchema })),
        upload_policies: z.array(facetWireSchema),
        administrative_states: z.array(facetWireSchema),
        connectivity_states: z.array(facetWireSchema),
        credential_states: z.array(facetWireSchema),
        heartbeat_states: z.array(facetWireSchema),
      }),
    items: z.array(dataSourceSummaryWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    allowed_actions: z.array(z.string()),
    component_errors: z.array(z.object({ component: z.string(), code: z.string(), message: z.string(), request_id: idWireSchema })),
    scope: scopeWireSchema,
    request_id: idWireSchema,
    contract_version: z.string().min(1),
  });

export const uploadJobWireSchema = z
  .object({
    id: idWireSchema,
    type: z.string().min(1),
    status: z.string().min(1),
    stage: z.string().min(1),
    progress: z.object({ completed: decimalStringWireSchema, total: decimalStringWireSchema.nullable(), unit: z.string() }),
    resource_ref: z.object({ resource_type: z.string(), resource_id: idWireSchema }),
    observed_versions: z.object({ config_version: decimalStringWireSchema, credential_version: decimalStringWireSchema }).optional(),
    result_ref: z.record(z.string(), z.string()).nullable(),
    safe_error: safeErrorWireSchema.nullable(),
    etag: etagWireSchema,
    allowed_actions: z.array(z.string()),
    created_at: isoDateTimeWireSchema,
    updated_at: isoDateTimeWireSchema,
  });

export const canonicalAsyncJobWireSchema = z
  .object({
    job_id: idWireSchema,
    job_type: z.string().min(1),
    status: z.string().min(1),
    resource_type: z.string().min(1),
    resource_id: idWireSchema,
    progress: z.unknown().nullable(),
    result_ref: z.unknown().nullable(),
    error: z.unknown().nullable(),
    created_at: isoDateTimeWireSchema,
    updated_at: isoDateTimeWireSchema,
    resource_version: decimalStringWireSchema,
  });

export const connectionTestJobEnvelopeWireSchema = z
  .object({
    data: uploadJobWireSchema,
    job: canonicalAsyncJobWireSchema,
    scope: scopeWireSchema,
    request_id: idWireSchema,
    contract_version: z.string().min(1),
  });


export type DataSourceWire = z.infer<typeof dataSourceWireSchema>;
export type DataSourceSummaryWire = z.infer<typeof dataSourceSummaryWireSchema>;
export type DataSourcePageWire = z.infer<typeof dataSourcePageWireSchema>;
export type DataSourceEnvelopeWire = z.infer<typeof dataSourceEnvelopeWireSchema>;
export type ConnectionTestJobEnvelopeWire = z.infer<typeof connectionTestJobEnvelopeWireSchema>;
