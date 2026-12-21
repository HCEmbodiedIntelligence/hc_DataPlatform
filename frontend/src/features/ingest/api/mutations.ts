import { useQueryClient } from '@tanstack/react-query';
import type { IngestScope } from '../../../entities/data-source';
import { makeQueryKey } from '../../../shared/api/query-keys';
import { createMutationIntentKey } from '../mutation-machine';
import { adaptDataSource, adaptScope, assertResponseScope } from './adapters';
import { mutateDataSource } from './client';
import { useStandardMutation } from '../use-standard-mutation';
import { useEphemeralMutation } from '../use-ephemeral-mutation';

function resourcePrefix(resource: string): readonly unknown[] {
  return makeQueryKey('ingest', resource, {}).slice(0, 3);
}

export interface DataSourceMutationInput {
  readonly scope: IngestScope;
  readonly sourceId?: string;
  readonly body: unknown;
  readonly etag?: string;
  readonly idempotencyKey?: string;
}

export function useDataSourceMutation(operation: 'create' | 'update' | 'rotate-credential' | 'enable' | 'disable') {
  const queryClient = useQueryClient();
  return useEphemeralMutation({
    intentKeyOf: (input) => input.idempotencyKey ?? null,
    requiresConfirmation: operation === 'rotate-credential' || operation === 'enable' || operation === 'disable',
    mutationFn: async (input: DataSourceMutationInput) => {
      const wire = await mutateDataSource({
        scope: input.scope,
        sourceId: input.sourceId,
        operation,
        body: input.body,
        ifMatch: input.etag,
        idempotencyKey: input.idempotencyKey ?? createMutationIntentKey(),
      });
      if (!('data' in wire) || !('configuration' in wire.data)) throw new Error('CONTRACT_MISMATCH');
      assertResponseScope(adaptScope(wire.scope), input.scope);
      return adaptDataSource(wire.data, input.scope);
    },
    onSuccess: (source) => {
      queryClient.setQueryData(makeQueryKey('ingest', 'data-source', source.id), source);
      void queryClient.invalidateQueries({ queryKey: resourcePrefix('data-source-page') });
    },
  });
}

export function useTestDataSourceConnection() {
  return useStandardMutation({
    intentKeyOf: (input) => input.idempotencyKey ?? null,
    isAccepted: () => true,
    mutationFn: async (input: DataSourceMutationInput & { readonly sourceId: string; readonly etag: string }) => {
      const wire = await mutateDataSource({
        scope: input.scope,
        sourceId: input.sourceId,
        operation: 'test-connection',
        body: input.body,
        ifMatch: input.etag,
        idempotencyKey: input.idempotencyKey ?? createMutationIntentKey(),
      });
      assertResponseScope(adaptScope(wire.scope), input.scope);
      return wire;
    },
  });
}
