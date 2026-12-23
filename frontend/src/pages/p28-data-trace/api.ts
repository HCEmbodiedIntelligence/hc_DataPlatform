import { z } from "zod";
import { episodeDataReferenceWireSchema } from "../../features/datasets/api/episode-package-wire";
import { request } from "../../shared/api/http-client";
import type { Scope } from "../../shared/scope/model";

const sample = z.object({
  data: episodeDataReferenceWireSchema.nullable(),
  viewer_version_id: z.string().nullable(),
});
const origin = sample.extend({
  identifier: z.string(),
  batches: z.array(
    z.object({
      batch_number: z.number().int().positive(),
      channel: z.enum(["oss", "web", "historical"]),
      created_at: z.string(),
    }),
  ),
  collection_task_id: z.string().nullable().optional(),
  task_code: z.string().nullable().optional(),
  task_name: z.string().nullable().optional(),
  parent_task_spec_id: z.string().nullable().optional(),
});
const member = sample.extend({
  upload_id: z.string(),
  raw_source_ids: z.array(z.string()),
  collection_description: z.string(),
  upload_note: z.string(),
  collection_task_id: z.string().nullable().optional(),
  task_code: z.string().nullable().optional(),
  task_name: z.string().nullable().optional(),
  parent_task_spec_id: z.string().nullable().optional(),
});

const taskLineageNode = z.object({
  collection_task_id: z.string(),
  task_code: z.string(),
  name: z.string(),
  status: z.string(),
  dataset_id: z.string(),
  parent_task_spec_id: z.string().nullable(),
  scene_fingerprint: z.string().nullable(),
  model_instruction_zh: z.string(),
  model_instruction_en: z.string(),
  depth: z.number().int(),
  episode_count: z.number().int(),
});
const taskLineageGraph = z.object({
  focus_task_id: z.string(),
  root_task_id: z.string(),
  ancestors: z.array(taskLineageNode),
  children: z.array(taskLineageNode),
  nodes: z.array(taskLineageNode),
});
const taskLineageSummary = z.object({
  root_task_id: z.string(),
  root_task_code: z.string(),
  root_task_name: z.string(),
  total_tasks: z.number().int(),
  max_depth: z.number().int(),
  total_episodes: z.number().int(),
  scene_fingerprint_mismatch: z.boolean(),
});
export type TaskLineageNode = z.infer<typeof taskLineageNode>;
export type TaskLineageGraph = z.infer<typeof taskLineageGraph>;
export type TaskLineageSummary = z.infer<typeof taskLineageSummary>;
const page = z.object({
  items: z.array(member),
  total: z.number(),
  upload_count: z.number(),
});
export type Sample = z.infer<typeof sample>;
export type Member = z.infer<typeof member>;
export const pageSize = 20;
function base(scope: Scope) {
  return `/projects/${encodeURIComponent(scope.projectId!)}/regions/${encodeURIComponent(scope.regionCode!)}/data-trace`;
}
export async function suggestNames(scope: Scope, query: string, signal: AbortSignal) {
  return z.array(z.string()).parse(await request({
    method: "GET", path: base(scope) + "/suggestions", query: { query },
    scope, signal, cache: "no-store",
  }));
}

export async function findOrigins(
  scope: Scope,
  identifier: string,
  signal: AbortSignal,
) {
  return origin.array().parse(
    await request({
      method: "GET",
      path: base(scope) + "/origins",
      query: { identifier },
      scope,
      signal,
      cache: "no-store",
    }),
  );
}
export async function loadMembers(
  scope: Scope,
  batch: number,
  pageNumber: number,
  signal: AbortSignal,
) {
  return page.parse(
    await request({
      method: "GET",
      path: base(scope) + "/batches/" + batch,
      query: { offset: (pageNumber - 1) * pageSize, limit: pageSize },
      scope,
      signal,
      cache: "no-store",
    }),
  );
}


export async function loadTaskLineage(
  scope: Scope,
  collectionTaskId: string,
  signal?: AbortSignal,
): Promise<TaskLineageGraph> {
  return taskLineageGraph.parse(
    await request({
      method: "GET",
      path: base(scope) + "/task-lineage",
      query: { collection_task_id: collectionTaskId },
      scope,
      signal,
      cache: "no-store",
    }),
  );
}

export async function loadTaskLineages(
  scope: Scope,
  signal?: AbortSignal,
): Promise<TaskLineageSummary[]> {
  return z.array(taskLineageSummary).parse(
    await request({
      method: "GET",
      path: base(scope) + "/task-lineages",
      query: { limit: 50 },
      scope,
      signal,
      cache: "no-store",
    }),
  );
}
