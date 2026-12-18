import { AuthLayout } from "../components/AuthLayout";
import { LoginPanel } from "../components/LoginPanel";
import { SessionExpiredStatus } from "../components/SessionExpiredStatus";
import { useLoginFlow } from "../model/use-login-flow";

export function SessionExpiredRoute() {
  const login = useLoginFlow();
  return (
    <AuthLayout rail={<SessionExpiredStatus />}>
      <LoginPanel
        submitting={login.submitting}
        error={login.error}
        onSubmit={login.submit}
      />
    </AuthLayout>
  );
}
