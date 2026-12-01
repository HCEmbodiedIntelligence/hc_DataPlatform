import { useMutation, useQuery } from "@tanstack/react-query";
import { Alert, Button, Popconfirm, Spin } from "antd";
import { Monitor } from "lucide-react";
import {
  getOwnSessions,
  revokeOtherOwnSession,
} from "../../../features/account/api";
import { isDomainError } from "../../../shared/api/domain-error";
import styles from "../styles.module.css";

const beijingTime = new Intl.DateTimeFormat("zh-CN", {
  dateStyle: "medium",
  timeStyle: "medium",
  timeZone: "Asia/Shanghai",
  hour12: false,
});

export function OwnSessionsPanel({
  principalId,
}: {
  readonly principalId: string;
}) {
  const query = useQuery({
    queryKey: ["account-settings", principalId, "sessions"],
    queryFn: ({ signal }) => getOwnSessions(signal),
    staleTime: 0,
    refetchOnMount: "always",
  });
  const revoke = useMutation({
    mutationFn: revokeOtherOwnSession,
    onSuccess: () => query.refetch(),
  });
  const error = revoke.error ?? query.error;
  return (
    <section
      className={styles.formSection}
      aria-labelledby="own-sessions-title"
    >
      <header className={styles.sectionHeader}>
        <span className={styles.sectionIcon}>
          <Monitor aria-hidden="true" size={18} />
        </span>
        <div>
          <h2 id="own-sessions-title">登录会话</h2>
          <p>按北京时间显示登录和最后访问时间。</p>
        </div>
      </header>
      {error && (
        <Alert
          type="error"
          showIcon
          role="alert"
          title={isDomainError(error) ? error.message : "会话操作失败"}
        />
      )}
      {query.isPending && <Spin aria-label="正在读取登录会话" />}
      <div className={styles.relationshipList}>
        {query.data?.items.map((item) => {
          const issued = beijingTime.format(new Date(item.issued_at));
          return (
            <article key={item.session_id}>
              <Monitor aria-hidden="true" size={18} />
              <div>
                <strong>登录于 {issued}</strong>
                <span>
                  最后访问 {beijingTime.format(new Date(item.last_seen_at))}
                </span>
              </div>
              {item.current ? (
                <strong>当前会话</strong>
              ) : (
                <Popconfirm
                  title="关闭这条登录会话？"
                  description={`登录于 ${issued} 的会话将退出。`}
                  okText="确认关闭"
                  cancelText="取消"
                  disabled={revoke.isPending}
                  onConfirm={() => revoke.mutate(item.session_id)}
                >
                  <Button
                    danger
                    disabled={revoke.isPending || query.isFetching}
                    aria-label={`关闭登录于 ${issued} 的会话`}
                  >
                    关闭会话
                  </Button>
                </Popconfirm>
              )}
            </article>
          );
        })}
      </div>
      <div className={styles.formActions}>
        <Button loading={query.isFetching} onClick={() => void query.refetch()}>
          刷新会话
        </Button>
      </div>
    </section>
  );
}
