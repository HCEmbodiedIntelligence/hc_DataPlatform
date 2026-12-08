import { Link } from "react-router-dom";
import { useManagementAccess } from "../../shared/auth/use-management-access";

export function ManagementLink() {
  const access = useManagementAccess();
  return access.projects ? (
    <Link
      to={
        access.organizations
          ? "/settings/access?tab=organizations"
          : "/settings/access?tab=projects"
      }
    >
      组织与项目管理
    </Link>
  ) : null;
}
