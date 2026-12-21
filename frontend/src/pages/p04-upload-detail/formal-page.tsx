import { useParams, useSearchParams } from "react-router-dom";
import UploadDetailView from "../../features/ingest/detail/UploadDetailView";

export default function FormalUploadDetailPage() {
  const { uploadId = "" } = useParams();
  const [search] = useSearchParams();
  return (
    <UploadDetailView
      uploadId={uploadId}
      returnTo={search.get("returnTo")}
    />
  );
}
