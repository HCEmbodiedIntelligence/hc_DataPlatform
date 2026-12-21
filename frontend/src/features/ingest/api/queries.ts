import { keepPreviousData, useQuery } from '@tanstack/react-query';
import type { IngestScope } from '../../../entities/data-source';
import { makeQueryKey } from '../../../shared/api/query-keys';
import { adaptDataSource, adaptDataSourcePage } from './adapters';
import { getDataSource, getDataSourcesPage } from './client';

export interface DataSourceFilters {
  readonly q?: string;
  readonly sourceType?: readonly string[];
  readonly administrativeState?: readonly string[];
  readonly connectivity?: readonly string[];
  readonly credentialState?: readonly string[];
  readonly sort: 'updatedAt:desc' | 'name:asc' | 'lastTestAt:desc';
  readonly after?: string;
  readonly before?: string;
  readonly limit: 10 | 20 | 50;
}

export function useDataSourcesPage(scope: IngestScope | null, filters: DataSourceFilters, enabled = true) {
  return useQuery({
    queryKey: makeQueryKey('ingest', 'data-source-page', filters),
    enabled: enabled && scope !== null,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
    queryFn: async ({ signal }) => {
      if (!scope) throw new Error('INGEST_SCOPE_UNAVAILABLE');
      const sort = filters.sort === 'name:asc'
        ? 'name:asc,id:asc'
        : filters.sort === 'lastTestAt:desc'
          ? 'last_test_at:desc,id:desc'
          : 'updated_at:desc,id:desc';
      return adaptDataSourcePage(await getDataSourcesPage(scope, {
        q: filters.q,
        sourceType: filters.sourceType,
        administrativeState: filters.administrativeState,
        connectivityState: filters.connectivity,
        credentialState: filters.credentialState,
        sort,
        after: filters.after,
        before: filters.before,
        limit: filters.limit,
      }, signal), scope);
    },
  });
}

export function useDataSource(scope: IngestScope | null, sourceId: string | null, enabled = true) {
  return useQuery({
    queryKey: makeQueryKey('ingest', 'data-source', sourceId),
    enabled: enabled && scope !== null && Boolean(sourceId),
    staleTime: 15_000,
    queryFn: async ({ signal }) => {
      if (!scope || !sourceId) throw new Error('DATA_SOURCE_ID_UNAVAILABLE');
      return adaptDataSource((await getDataSource(scope, sourceId, signal)).data, scope);
    },
  });
}
