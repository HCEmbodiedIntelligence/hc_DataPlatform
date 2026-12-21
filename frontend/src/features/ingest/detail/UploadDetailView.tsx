import { Alert, Button } from "antd";
import { Link } from "react-router-dom";
import { dataUploadRoutes } from "../../../shared/routing/navigation-routes";
import { PageHeader } from "../../../shared/ui";

export interface UploadDetailViewProps {
  readonly uploadId: string;
  readonly pathname: string;
  readonly returnTo: string | null;
}

function safeReturnPath(returnTo: string | null): string {
  if (returnTo && returnTo.startsWith("/") && !returnTo.startsWith("//")) {
    return returnTo;
  }
  return dataUploadRoutes.records;
}

export default function UploadDetailView({
  uploadId,
  returnTo,
}: UploadDetailViewProps) {
  const target = safeReturnPath(returnTo);
  return (
    <section aria-label="上传详情已下线">
      <PageHeader
        title="上传详情已下线"
        breadcrumbs={[
          { key: "ingest", label: "采集与接收" },
          { key: "upload", label: "数据上传" },
        ]}
      />
      <Alert
        type="info"
        showIcon
        title="旧版上传会话详情入口已下线"
        description={`上传会话（${uploadId || "未指定"}）已随第一代上传接口下线，请前往上传记录页面查看当前数据与质检结果。`}
        action={
          <Link to={target}>
            <Button type="primary" size="small">
              返回记录列表
            </Button>
          </Link>
        }
      />
    </section>
  );
}
