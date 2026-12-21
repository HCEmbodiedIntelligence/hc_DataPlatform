import { request } from '../../../shared/api/http-client';
import { parseWire } from '../../../shared/api/validate';
import type { z, ZodType } from 'zod';
import type { IngestScope } from '../../../entities/data-source';
import { assertNoCredentialLeak } from '../connectors/credential-boundary';
import {
  connectionTestJobEnvelopeWireSchema,
  dataSourceEnvelopeWireSchema,
  dataSourcePageWireSchema,
} from './wire-schemas';
import type {
  ConnectionTestJobEnvelopeWire,
  DataSourceEnvelopeWire,
} from './wire-schemas';

export interface CursorFilters {
  readonly after?: string;
  readonly before?: string;
  readonly limit: number;
  readonly sort?: string;
  readonly snapshotAt?: string;
  readonly [key: string]: unknown;
}

function resourceRoot(scope: IngestScope): string {
  return `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}`;
}

function ordinary<S extends ZodType>(schema: S, raw: unknown, endpoint: string): z.output<S> {
  assertNoCredentialLeak(raw);
  return parseWire(schema, raw, { endpoint, schemaVersion: 'ingest.v1alpha1' }) as z.output<S>;
}

export async function getDataSourcesPage(scope: IngestScope, query: Record<string, unknown>, signal?: AbortSignal) {
  const path = `${resourceRoot(scope)}/data-sources/page`;
  const raw = await request<unknown>({ method: 'GET', path, scope, query, signal });
  return ordinary(dataSourcePageWireSchema, raw, path);
}

export async function getDataSource(scope: IngestScope, sourceId: string, signal?: AbortSignal) {
  const path = `${resourceRoot(scope)}/data-sources/${encodeURIComponent(sourceId)}`;
  const raw = await request<unknown>({ method: 'GET', path, scope, signal });
  return ordinary(dataSourceEnvelopeWireSchema, raw, path);
}

type DataSourceOperation = 'create' | 'update' | 'rotate-credential' | 'test-connection' | 'enable' | 'disable';

export async function mutateDataSource<T extends DataSourceOperation>(options: {
  readonly scope: IngestScope;
  readonly sourceId?: string;
  readonly operation: T;
  readonly body: unknown;
  readonly idempotencyKey: string;
  readonly ifMatch?: string;
}): Promise<T extends 'test-connection' ? ConnectionTestJobEnvelopeWire : DataSourceEnvelopeWire> {
  const { scope, sourceId, operation } = options;
  const base = `${resourceRoot(scope)}/data-sources`;
  const path = operation === 'create'
    ? base
    : operation === 'update'
      ? `${base}/${encodeURIComponent(sourceId ?? '')}`
      : `${base}/${encodeURIComponent(sourceId ?? '')}:${operation}`;
  const raw = await request<unknown>({
    method: operation === 'update' ? 'PATCH' : 'POST',
    path,
    scope,
    body: options.body,
    idempotencyKey: options.idempotencyKey,
    ifMatch: options.ifMatch,
  });
  return (operation === 'test-connection'
    ? ordinary(connectionTestJobEnvelopeWireSchema, raw, path)
    : ordinary(dataSourceEnvelopeWireSchema, raw, path)) as T extends 'test-connection'
      ? ConnectionTestJobEnvelopeWire
      : DataSourceEnvelopeWire;
}
