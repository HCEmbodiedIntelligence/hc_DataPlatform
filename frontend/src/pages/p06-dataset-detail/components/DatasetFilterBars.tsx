import { useEffect, useState } from "react";
import { useResourceLabel } from "../../../shared/lib/resource-labels";
import { FilterToolbar } from "../../../shared/ui";
import type { DatasetDetailSearch } from "../model/query-codec";
import styles from "../styles.module.css";

export function VersionFilters({
  search,
  onApply,
}: Readonly<{
  search: DatasetDetailSearch;
  onApply: (changes: Partial<DatasetDetailSearch>) => void;
}>) {
  const [draft, setDraft] = useState(() => ({
    q: search.q ?? "",
    kind: search.versionKind ?? "",
    status: search.versionStatus ?? "",
    sort: search.sort ?? "created-desc",
    limit: search.limit,
  }));
  useEffect(() => {
    setDraft({
      q: search.q ?? "",
      kind: search.versionKind ?? "",
      status: search.versionStatus ?? "",
      sort: search.sort ?? "created-desc",
      limit: search.limit,
    });
  }, [
    search.limit,
    search.q,
    search.sort,
    search.versionKind,
    search.versionStatus,
  ]);
  return (
    <FilterToolbar
      label="版本筛选"
      onApply={() =>
        onApply({
          q: draft.q.trim() || undefined,
          versionKind: (draft.kind ||
            undefined) as DatasetDetailSearch["versionKind"],
          versionStatus: (draft.status ||
            undefined) as DatasetDetailSearch["versionStatus"],
          sort: draft.sort,
          limit: draft.limit,
        })
      }
      onReset={() =>
        onApply({
          q: undefined,
          versionKind: undefined,
          versionStatus: undefined,
          sort: "created-desc",
          limit: 20,
        })
      }
    >
      <label className={styles.filterField}>
        搜索
        <input
          placeholder="搜索 Episode 或文件名"
          value={draft.q}
          onChange={(event) =>
            setDraft((value) => ({ ...value, q: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        类型
        <select
          value={draft.kind}
          onChange={(event) =>
            setDraft((value) => ({ ...value, kind: event.target.value }))
          }
        >
          <option value="">全部</option>
          <option value="raw">原始数据</option>
          <option value="cleaned">已清洗</option>
        </select>
      </label>
      <label className={styles.filterField}>
        状态
        <select
          value={draft.status}
          onChange={(event) =>
            setDraft((value) => ({ ...value, status: event.target.value }))
          }
        >
          <option value="">全部</option>
          <option value="reviewing">待复核</option>
          <option value="returned">已退回</option>
          <option value="ready">可导出/已就绪</option>
        </select>
      </label>
      <label className={styles.filterField}>
        排序
        <select
          value={draft.sort}
          onChange={(event) =>
            setDraft((value) => ({ ...value, sort: event.target.value }))
          }
        >
          <option value="created-desc">最近创建</option>
          <option value="created-asc">最早创建</option>
          <option value="version-desc">版本降序</option>
          <option value="version-asc">版本升序</option>
        </select>
      </label>
      <label className={styles.filterField}>
        每页
        <select
          value={draft.limit}
          onChange={(event) =>
            setDraft((value) => ({
              ...value,
              limit: Number(event.target.value) as 10 | 20 | 50,
            }))
          }
        >
          <option value="10">10</option>
          <option value="20">20</option>
          <option value="50">50</option>
        </select>
      </label>
    </FilterToolbar>
  );
}


export function EpisodeFilters({
  search,
  onApply,
}: Readonly<{
  search: DatasetDetailSearch;
  onApply: (changes: Partial<DatasetDetailSearch>) => void;
}>) {
  const taskLabel = useResourceLabel({
    kind: "collection_task",
    id: search.collectionTaskId ?? "",
  });
  const [draft, setDraft] = useState(() => ({
    q: search.q ?? "",
    task: search.collectionTaskId ?? search.task ?? "",
    success: search.successState ?? "",
    sort: search.sort ?? "ordinal-asc",
    limit: search.limit,
  }));
  useEffect(
    () =>
      setDraft({
        q: search.q ?? "",
        task: search.collectionTaskId ?? search.task ?? "",
        success: search.successState ?? "",
        sort: search.sort ?? "ordinal-asc",
        limit: search.limit,
      }),
    [
      search.collectionTaskId,
      search.limit,
      search.q,
      search.sort,
      search.successState,
      search.task,
    ],
  );
  return (
    <FilterToolbar
      label="Episode 筛选"
      onApply={() =>
        onApply({
          q: draft.q.trim() || undefined,
          task: search.collectionTaskId
            ? undefined
            : draft.task.trim() || undefined,
          successState: (draft.success ||
            undefined) as DatasetDetailSearch["successState"],
          sort: draft.sort,
          limit: draft.limit,
        })
      }
      onReset={() =>
        onApply({
          q: undefined,
          task: undefined,
          successState: undefined,
          sort: "ordinal-asc",
          limit: 20,
        })
      }
    >
      <label className={styles.filterField}>
        搜索
        <input
          placeholder="搜索来源文件名"
          value={draft.q}
          onChange={(event) =>
            setDraft((value) => ({ ...value, q: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        任务
        <input
          placeholder="输入任务编号或 ID"
          readOnly={Boolean(search.collectionTaskId)}
          title={
            search.collectionTaskId ? "此任务范围由入口 URL 锁定" : undefined
          }
          value={
            search.collectionTaskId
              ? (taskLabel.data?.label ?? "—")
              : draft.task
          }
          onChange={(event) =>
            search.collectionTaskId
              ? undefined
              : setDraft((value) => ({ ...value, task: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        成功状态
        <select
          value={draft.success}
          onChange={(event) =>
            setDraft((value) => ({ ...value, success: event.target.value }))
          }
        >
          <option value="">全部</option>
          <option value="succeeded">成功</option>
          <option value="failed">失败</option>
          <option value="unknown">未知</option>
        </select>
      </label>
      <label className={styles.filterField}>
        排序
        <select
          value={draft.sort}
          onChange={(event) =>
            setDraft((value) => ({ ...value, sort: event.target.value }))
          }
        >
          <option value="ordinal-asc">采集序号</option>
          <option value="started-desc">最近开始</option>
          <option value="started-asc">最早开始</option>
        </select>
      </label>
      <label className={styles.filterField}>
        每页
        <select
          value={draft.limit}
          onChange={(event) =>
            setDraft((value) => ({
              ...value,
              limit: Number(event.target.value) as 10 | 20 | 50,
            }))
          }
        >
          <option value="10">10</option>
          <option value="20">20</option>
          <option value="50">50</option>
        </select>
      </label>
    </FilterToolbar>
  );
}


export function SourceFilters({
  search,
  onApply,
}: Readonly<{
  search: DatasetDetailSearch;
  onApply: (changes: Partial<DatasetDetailSearch>) => void;
}>) {
  const [draft, setDraft] = useState(() => ({
    q: search.q ?? "",
    sort: search.sort ?? "registered-desc",
    limit: search.limit,
  }));
  useEffect(
    () =>
      setDraft({
        q: search.q ?? "",
        sort: search.sort ?? "registered-desc",
        limit: search.limit,
      }),
    [search.limit, search.q, search.sort],
  );
  return (
    <FilterToolbar
      label="来源筛选"
      onApply={() =>
        onApply({
          q: draft.q.trim() || undefined,
          sort: draft.sort,
          limit: draft.limit,
        })
      }
      onReset={() =>
        onApply({ q: undefined, sort: "registered-desc", limit: 20 })
      }
    >
      <label className={styles.filterField}>
        搜索
        <input
          value={draft.q}
          onChange={(event) =>
            setDraft((value) => ({ ...value, q: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        排序
        <select
          value={draft.sort}
          onChange={(event) =>
            setDraft((value) => ({ ...value, sort: event.target.value }))
          }
        >
          <option value="registered-desc">最近注册</option>
          <option value="registered-asc">最早注册</option>
          <option value="source-name-asc">来源名称</option>
        </select>
      </label>
      <label className={styles.filterField}>
        每页
        <select
          value={draft.limit}
          onChange={(event) =>
            setDraft((value) => ({
              ...value,
              limit: Number(event.target.value) as 10 | 20 | 50,
            }))
          }
        >
          <option value="10">10</option>
          <option value="20">20</option>
          <option value="50">50</option>
        </select>
      </label>
    </FilterToolbar>
  );
}
