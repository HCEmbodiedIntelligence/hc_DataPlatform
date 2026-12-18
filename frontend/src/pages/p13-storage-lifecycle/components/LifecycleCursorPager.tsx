import { Button } from "antd";
import type { CursorPageInfo } from "../../../shared/ui";
import styles from "../styles.module.css";

interface LifecycleCursorPagerProps {
  pageInfo: CursorPageInfo;
  busy: boolean;
  label: string;
  windowLabel: string;
  onChange: (cursor: string) => void;
}

export function LifecycleCursorPager({
  pageInfo,
  busy,
  label,
  windowLabel,
  onChange,
}: Readonly<LifecycleCursorPagerProps>) {
  const previousCursor =
    pageInfo.hasPreviousPage && pageInfo.startCursor
      ? pageInfo.startCursor
      : null;
  const nextCursor =
    pageInfo.hasNextPage && pageInfo.endCursor ? pageInfo.endCursor : null;

  return (
    <nav
      className={styles.cursorPager}
      aria-label={label}
      data-pagination-contract="after-before"
    >
      <Button
        size="small"
        disabled={busy || previousCursor === null}
        onClick={() => previousCursor && onChange(previousCursor)}
      >
        上一组
      </Button>
      <span aria-live="polite">{windowLabel}</span>
      <Button
        size="small"
        disabled={busy || nextCursor === null}
        onClick={() => nextCursor && onChange(nextCursor)}
      >
        下一组
      </Button>
    </nav>
  );
}
