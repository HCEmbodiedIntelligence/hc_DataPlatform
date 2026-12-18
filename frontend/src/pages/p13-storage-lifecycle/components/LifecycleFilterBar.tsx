import { Button, Input, Select } from "antd";
import { RefreshCw, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { roleOptions, stateOptions } from "../lifecycle-labels";
import type { StorageLifecycleSearch } from "../query-codec";
import styles from "../styles.module.css";

interface LifecycleFilterBarProps {
  search: StorageLifecycleSearch;
  disabled: boolean;
  refreshing: boolean;
  onChange: (patch: Partial<StorageLifecycleSearch>) => void;
  onRefresh: () => void;
}

export function LifecycleFilterBar({
  search,
  disabled,
  refreshing,
  onChange,
  onRefresh,
}: Readonly<LifecycleFilterBarProps>) {
  const [queryDraft, setQueryDraft] = useState(search.query);
  useEffect(() => {
    setQueryDraft(search.query);
  }, [search.query]);
  useEffect(() => {
    const trimmed = queryDraft.trim();
    if (trimmed === search.query) return;
    const timer = window.setTimeout(() => onChange({ query: trimmed }), 250);
    return () => window.clearTimeout(timer);
  }, [onChange, queryDraft, search.query]);

  return (
    <form
      className={styles.filterBar}
      role="search"
      aria-label="生命周期策略筛选"
      onSubmit={(event) => event.preventDefault()}
    >
      <label className={styles.searchField}>
        <span className={styles.srOnly}>搜索策略名称或 ID</span>
        <Input
          autoComplete="off"
          name="lifecycle-policy-search"
          size="small"
          allowClear
          prefix={<Search aria-hidden="true" size={15} />}
          placeholder="搜索策略名称或 ID…"
          value={queryDraft}
          disabled={disabled}
          onChange={(event) => setQueryDraft(event.target.value)}
        />
      </label>
      <Select
        size="small"
        aria-label="策略状态"
        value={search.state}
        options={stateOptions}
        disabled={disabled}
        onChange={(state) => onChange({ state })}
      />
      <Select
        size="small"
        aria-label="策略对象角色"
        value={search.role}
        options={roleOptions}
        disabled={disabled}
        onChange={(role) => onChange({ role })}
      />
      <Button
        size="small"
        icon={<RefreshCw aria-hidden="true" size={15} />}
        aria-label="刷新策略与审计"
        disabled={disabled}
        loading={refreshing}
        onClick={onRefresh}
      >
        刷新
      </Button>
    </form>
  );
}
