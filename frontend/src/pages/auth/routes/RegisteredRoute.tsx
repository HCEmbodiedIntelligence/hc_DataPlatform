import { useLocation } from "react-router-dom";
import { AuthLayout } from "../components/AuthLayout";
import { LoginPanel } from "../components/LoginPanel";
import { RegistrationSuccessStatus } from "../components/RegistrationSuccessStatus";
import { useLoginFlow } from "../model/use-login-flow";

interface RegistrationLocationState {
  readonly username?: unknown;
}

export function RegisteredRoute() {
  const location = useLocation();
  const login = useLoginFlow();
  const state = location.state as RegistrationLocationState | null;
  const username =
    typeof state?.username === "string" ? state.username : undefined;

  return (
    <AuthLayout rail={<RegistrationSuccessStatus />}>
      <LoginPanel
        initialUsername={username}
        submitting={login.submitting}
        error={login.error}
        onSubmit={login.submit}
      />
    </AuthLayout>
  );
}
