import { delay, http, HttpResponse } from 'msw';
import { getIngestScenario } from '../scenarios/ingest';
import {
  asyncJobFixture,
  dataSourceFixture,
  dataSourcePageFixture,
  formalQualityFixture,
  ingestFixtureScope,
  internalUploadJobFixture,
} from '../fixtures/ingest';

const api = '*/api/v1/projects/:projectId/regions/:regionCode';
let rateLimitAttempts = 0;
const ingestJobIds = new Set(['job_connection_fx_01']);

function error(status: number, code: string, message: string, blockedReasons: readonly { code: string; message: string }[] = []) {
  return HttpResponse.json({ error: { code, message, field_errors: [], operation_errors: [], blocked_reasons: blockedReasons, request_id: `req_fx_${code.toLowerCase()}`, retryable: status >= 500 } }, { status });
}

function validateScope(params: Record<string, string | readonly string[] | undefined>) {
  return params.projectId === ingestFixtureScope.project_id && params.regionCode === ingestFixtureScope.region_code;
}

function validateRead(request: Request, params: Record<string, string | readonly string[] | undefined>): Response | null {
  if (!validateScope(params)) return error(404, 'NOT_FOUND', '资源不属于当前 Scope');
  if (!request.headers.get('X-Client-Version')) return error(400, 'MISSING_HEADER', '缺少 X-Client-Version');
  const url = new URL(request.url);
  if (url.searchParams.has('after') && url.searchParams.has('before')) return error(400, 'INVALID_CURSOR', 'after 与 before 互斥');
  return null;
}

function validateWrite(request: Request, params: Record<string, string | readonly string[] | undefined>, etag: boolean): Response | null {
  const read = validateRead(request, params);
  if (read) return read;
  if (!request.headers.get('Idempotency-Key')) return error(400, 'IDEMPOTENCY_KEY_REQUIRED', '写操作必须提供 Idempotency-Key');
  if (etag && !request.headers.get('If-Match')) return error(428, 'PRECONDITION_REQUIRED', '写操作必须提供 If-Match');
  return null;
}

function rejectClientManagedRobotEndpoint(body: unknown): Response | null {
  if (!body || typeof body !== 'object') return null;
  const configuration = (body as Record<string, unknown>).configuration;
  if (!configuration || typeof configuration !== 'object') return null;
  const fields = configuration as Record<string, unknown>;
  if ('endpoint_ref' in fields || 'tls_profile_id' in fields) {
    return error(
      422,
      'SERVER_MANAGED_ENDPOINT',
      '机器人 Endpoint 和 TLS 配置由服务端根据绑定关系解析',
    );
  }
  return null;
}

async function scenarioDelay() {
  if (getIngestScenario() === 'first-loading') await delay(2_000);
  else if (getIngestScenario() === 'submitting') await delay(1_000);
}

function scenarioFailure(kind: 'list' | 'detail'): Response | null {
  const scenario = getIngestScenario();
  if (scenario === 'forbidden' || scenario === 'permission-revoked') return error(403, 'CAPABILITY_MISSING', '无权限');
  if (scenario === 'fatal-error' && kind === 'list') return error(500, 'INTERNAL_ERROR', 'Fixture 服务错误');
  if (scenario === 'not-found' && kind === 'detail') return error(404, 'NOT_FOUND', 'Fixture 资源不存在');
  if (scenario === 'gone' && kind === 'detail') return error(410, 'GONE', 'Fixture 资源已过期');
  if (scenario === 'rate-limited' && rateLimitAttempts++ === 0) return HttpResponse.json({ error: { code: 'RATE_LIMITED', message: '稍后重试', field_errors: [], operation_errors: [], blocked_reasons: [], request_id: 'req_fx_rate', retryable: true } }, { status: 429, headers: { 'Retry-After': '2' } });
  return null;
}

export const ingestHandlers = [
  http.get(`${api}/data-sources/page`, async ({ request, params }) => {
    const invalid = validateRead(request, params); if (invalid) return invalid;
    await scenarioDelay(); const failed = scenarioFailure('list'); if (failed) return failed;
    const scenario = getIngestScenario();
    if (scenario === 'contract-mismatch') return HttpResponse.json({ ...dataSourcePageFixture, access_key_secret: 'fixture-only-leak' });
    if (scenario === 'partial-error') return HttpResponse.json({ ...dataSourcePageFixture, component_errors: [{ component: 'summary', code: 'INTERNAL_ERROR', message: '摘要不可用', request_id: 'req_fx_partial' }] });
    if (scenario === 'empty' || scenario === 'filtered-empty') return HttpResponse.json({ ...dataSourcePageFixture, items: [], summary: scenario === 'empty' ? { ...dataSourcePageFixture.summary, total_count: '0', online_count: '0' } : dataSourcePageFixture.summary });
    if (scenario === 'unknown-enum') return HttpResponse.json({ ...dataSourcePageFixture, items: [{ ...dataSourcePageFixture.items[0], source_type: 'FUTURE_CONNECTOR', binding: { kind: 'UNKNOWN', raw: 'FUTURE_CONNECTOR', display_name: '未来连接器' } }] });
    return HttpResponse.json(dataSourcePageFixture);
  }),
  http.get(`${api}/data-sources/:sourceId`, ({ request, params }) => {
    const invalid = validateRead(request, params); if (invalid) return invalid;
    const failed = scenarioFailure('detail'); if (failed) return failed;
    if (getIngestScenario() === 'unknown-enum') return HttpResponse.json({ data: { ...dataSourceFixture, source_type: 'FUTURE_CONNECTOR', binding: { kind: 'UNKNOWN', raw: 'FUTURE_CONNECTOR', display_name: '未来连接器' }, configuration: { kind: 'UNKNOWN', raw_source_type: 'FUTURE_CONNECTOR', safe_projection: { display_name: '未来连接器', connector_family: null, migration_hint: null } }, allowed_actions: ['VIEW'] }, scope: ingestFixtureScope, request_id: 'req_fx_source_unknown', contract_version: 'ingest.v1alpha1' });
    return HttpResponse.json({ data: dataSourceFixture, scope: ingestFixtureScope, request_id: 'req_fx_source', contract_version: 'ingest.v1alpha1' });
  }),
  http.post(`${api}/data-sources`, async ({ request, params }) => {
    const invalid = validateWrite(request, params, false); if (invalid) return invalid;
    const body = await request.json() as Record<string, unknown>;
    const invalidEndpoint = rejectClientManagedRobotEndpoint(body); if (invalidEndpoint) return invalidEndpoint;
    await scenarioDelay();
    if (getIngestScenario() === 'validation-error') return error(422, 'VALIDATION_ERROR', '字段校验失败');
    return HttpResponse.json({ data: dataSourceFixture, scope: ingestFixtureScope, request_id: 'req_fx_source_create', contract_version: 'ingest.v1alpha1' }, { status: 201 });
  }),
  http.patch(`${api}/data-sources/:sourceId`, async ({ request, params }) => {
    const invalid = validateWrite(request, params, true); if (invalid) return invalid;
    if (getIngestScenario() === 'etag-conflict' || getIngestScenario() === 'conflict') return error(412, 'VERSION_CONFLICT', 'ETag 已变化');
    const body = await request.json() as Record<string, unknown>;
    const invalidEndpoint = rejectClientManagedRobotEndpoint(body); if (invalidEndpoint) return invalidEndpoint;
    return HttpResponse.json({ data: { ...dataSourceFixture, name: typeof body.name === 'string' ? body.name : dataSourceFixture.name, etag: 'source-rv-10', config_version: '8' }, scope: ingestFixtureScope, request_id: 'req_fx_source_update', contract_version: 'ingest.v1alpha1' });
  }),
  http.post(`${api}/data-sources/:sourceId\\:rotate-credential`, ({ request, params }) => {
    const invalid = validateWrite(request, params, true); if (invalid) return invalid;
    return HttpResponse.json({ data: { ...dataSourceFixture, credential: { ...dataSourceFixture.credential, masked_hint: 'token …B72C', version: '4' }, credential_version: '4', etag: 'source-rv-10' }, scope: ingestFixtureScope, request_id: 'req_fx_source_rotate', contract_version: 'ingest.v1alpha1' });
  }),
  http.post(`${api}/data-sources/:sourceId\\:test-connection`, ({ request, params }) => {
    const invalid = validateWrite(request, params, true); if (invalid) return invalid;
    const connectionJob = { ...internalUploadJobFixture, id: 'job_connection_fx_01', type: 'DATA_SOURCE_CONNECTION_TEST', stage: 'CONNECTIVITY_CHECK', resource_ref: { resource_type: 'DATA_SOURCE', resource_id: 'source_fx_01' }, observed_versions: { config_version: '7', credential_version: '3' } };
    const job = { ...asyncJobFixture, job_id: 'job_connection_fx_01', job_type: 'DATA_SOURCE_CONNECTION_TEST', resource_type: 'DATA_SOURCE', resource_id: 'source_fx_01' };
    return HttpResponse.json({ data: connectionJob, job, scope: ingestFixtureScope, request_id: 'req_fx_connection', contract_version: 'ingest.v1alpha1' }, { status: 202, headers: { 'Cache-Control': 'private, no-store' } });
  }),
  ...(['enable', 'disable'] as const).map((operation) => http.post(`${api}/data-sources/:sourceId\\:${operation}`, ({ request, params }) => {
    const invalid = validateWrite(request, params, true); if (invalid) return invalid;
    if (getIngestScenario() === 'etag-conflict' || getIngestScenario() === 'conflict') return error(412, 'VERSION_CONFLICT', 'ETag 已变化');
    return HttpResponse.json({ data: { ...dataSourceFixture, administrative_state: operation === 'enable' ? 'ENABLED' : 'DISABLED', etag: 'source-rv-10' }, scope: ingestFixtureScope, request_id: 'req_fx_source_state', contract_version: 'ingest.v1alpha1' });
  })),
  http.get(`${api}/rollouts/:rolloutId/quality`, ({ request, params }) => {
    const invalid = validateRead(request, params); if (invalid) return invalid;
    return HttpResponse.json({
      ...formalQualityFixture,
      rollout_id: String(params.rolloutId),
    });
  }),
  http.get('*/api/v1/jobs/:jobId', ({ request, params }) => {
    const jobId = String(params.jobId);
    if (!ingestJobIds.has(jobId)) return undefined;
    if (!request.headers.get('X-Client-Version')) return error(400, 'MISSING_HEADER', '缺少 X-Client-Version');
    return HttpResponse.json({ ...asyncJobFixture, job_id: jobId });
  }),
];

export function resetIngestHandlerState(): void { rateLimitAttempts = 0; }
export default ingestHandlers;
