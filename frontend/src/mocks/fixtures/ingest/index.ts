export const ingestFixtureScope = {
  organization_id: "org_fx_01",
  project_id: "prj_fx_01",
  region_code: "cn-shanghai",
} as const;
export const fixturePageInfo = {
  has_next_page: false,
  has_previous_page: false,
  start_cursor: null,
  end_cursor: null,
} as const;

export const dataSourceFixture = {
  id: "source_fx_01",
  scope: ingestFixtureScope,
  name: "上海采集站 A",
  source_type: "ROBOT",
  source_format: "LEROBOT_V2",
  source_format_version: "2.1",
  adapter_version: "adapter-2026-08",
  binding: {
    kind: "ROBOT",
    robot_id: "robot_fx_01",
    display_name: "装配机器人 01",
  },
  configuration: {
    kind: "ROBOT",
    transport: "HTTPS",
    endpoint_ref: "endpoint-ref-fx-01",
    safe_endpoint_hint: "https://edge.example.test:443",
    tls_profile_id: "tls_fx_01",
  },
  administrative_state: "ENABLED",
  credential: {
    kind: "DEVICE_CERTIFICATE",
    state: "CONFIGURED",
    credential_ref: "cred_ref_fx_01",
    masked_hint: "cert …A91F",
    version: "3",
    updated_at: "2026-08-05T07:00:00Z",
    expires_at: "2027-08-05T07:00:00Z",
    rotation_due_at: "2027-07-05T07:00:00Z",
  },
  connectivity: {
    state: "ONLINE",
    last_check_state: "SUCCEEDED",
    observed_config_version: "7",
    observed_credential_version: "3",
    checked_at: "2026-08-05T08:00:00Z",
    safe_error: null,
  },
  heartbeat: { state: "ONLINE", last_seen_at: "2026-08-05T08:09:30Z" },
  upload_policy: {
    code: "STANDARD",
    label: "标准浏览器上传",
    max_object_size_bytes: "1099511627776",
  },
  last_upload: {
    upload_id: "upload_fx_available",
    completed_at: "2026-08-05T06:00:00Z",
    verified_bytes: "4294967296",
    lifecycle_status: "AVAILABLE",
  },
  config_version: "7",
  credential_version: "3",
  etag: "source-rv-9",
  allowed_actions: [
    "VIEW",
    "EDIT_CONFIGURATION",
    "ROTATE_CREDENTIAL",
    "TEST_CONNECTION",
    "DISABLE",
    "OPEN_UPLOADS",
  ],
  blocked_reasons: [],
  created_at: "2026-08-01T08:00:00Z",
  updated_at: "2026-08-05T08:00:00Z",
} as const;

const { configuration: _configuration, ...dataSourceSummaryFixture } =
  dataSourceFixture;
void _configuration;
export { dataSourceSummaryFixture };

export const dataSourcePageFixture = {
  summary: {
    total_count: "1",
    online_count: "1",
    verified_bytes_today: "4294967296",
    abnormal_count: "0",
    as_of: "2026-08-05T08:10:00Z",
    timezone: "Asia/Shanghai",
    definition_version: "source-summary-v1",
  },
  facets: {
    source_types: [{ value: "ROBOT", label: "机器人", count: "1" }],
    source_formats: [{ value: "LEROBOT_V2", label: "LeRobot v2", count: "1" }],
    robots: [{ id: "robot_fx_01", name: "装配机器人 01", count: "1" }],
    upload_policies: [{ value: "STANDARD", label: "标准", count: "1" }],
    administrative_states: [{ value: "ENABLED", label: "已启用", count: "1" }],
    connectivity_states: [{ value: "ONLINE", label: "在线", count: "1" }],
    credential_states: [{ value: "CONFIGURED", label: "已配置", count: "1" }],
    heartbeat_states: [{ value: "ONLINE", label: "在线", count: "1" }],
  },
  items: [dataSourceSummaryFixture],
  page_info: fixturePageInfo,
  snapshot_at: "2026-08-05T08:10:00Z",
  allowed_actions: ["CREATE"],
  component_errors: [],
  scope: ingestFixtureScope,
  request_id: "req_fx_p02_page",
  contract_version: "ingest.v1alpha1",
} as const;

export const formalQualityFixture = {
  schema_version: "qc-report/v1",
  rollout_id: "rollout-fx-01",
  status: "PASS",
  profile_id: "qc-profile-fx-01",
  profile_version: 1,
  profile_sha256: "b".repeat(64),
  engine_version: "be06-qc/1",
  source_sha256: "a".repeat(64),
  content_sha256: "c".repeat(64),
  start_ns: 0,
  end_ns: 600_000_000_000,
  duration_ns: 600_000_000_000,
  findings: [],
  topic_metrics: [
    {
      topic: "/joint_states",
      message_count: 18_000,
      expected_frequency_hz: 30,
      actual_frequency_hz: 30,
      coverage_ratio: 1,
      duplicate_timestamp_count: 0,
      backward_timestamp_count: 0,
      maximum_gap_ns: 34_000_000,
      p95_gap_ns: 33_500_000,
      start_ns: 0,
      end_ns: 600_000_000_000,
    },
  ],
} as const;

export const asyncJobFixture = {
  job_id: "job_verify_retry",
  job_type: "UPLOAD_VERIFICATION",
  status: "QUEUED",
  resource_type: "VERIFICATION_RUN",
  resource_id: "verification_run_fx_retry",
  progress: { completed: "0", total: "6", unit: "STAGE" },
  result_ref: null,
  error: null,
  created_at: "2026-08-05T08:45:00Z",
  updated_at: "2026-08-05T08:45:00Z",
  resource_version: "8",
} as const;

export const internalUploadJobFixture = {
  id: "job_verify_retry",
  type: "UPLOAD_VERIFICATION",
  status: "QUEUED",
  stage: "MANIFEST_SCHEMA",
  progress: { completed: "0", total: "6", unit: "STAGE" },
  resource_ref: {
    resource_type: "VERIFICATION_RUN",
    resource_id: "verification_run_fx_retry",
  },
  result_ref: null,
  safe_error: null,
  etag: "job-rv-8",
  allowed_actions: ["VIEW"],
  created_at: "2026-08-05T08:45:00Z",
  updated_at: "2026-08-05T08:45:00Z",
} as const;
