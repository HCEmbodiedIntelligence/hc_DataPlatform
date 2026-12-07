"""Use a real loopback MinIO data plane behind the OSS SDK surface exercised by MCAP."""
from types import SimpleNamespace

from hc_data_platform import runtime
from hc_data_platform.core.config import Settings
from hc_data_platform.storage.local_cache import CacheError, local_cache_for
from hc_data_platform.storage.oss_prefix import PrefixedOssBucket


def configured_oss(storage, cache_root, monkeypatch):
    # The upstream OSS Python SDK and MinIO speak different wire protocols. Substitute
    # the SDK bucket only; the running service builds its actual routing and storage adapters.
    class Bucket:
        bucket_name = storage._bucket

        def head_object(self, key):
            meta = storage.head(key)
            if not meta:
                raise CacheError(404, "NoSuchKey")
            return SimpleNamespace(content_length=meta.size, etag=meta.etag,
                                   headers={"Content-Length": str(meta.size)})

        get_object_meta = head_object

        def get_object(self, key, byte_range=None):
            args = {"Range": f"bytes={byte_range[0]}-{byte_range[1]}"} if byte_range else {}
            return storage._client.get_object(Bucket=self.bucket_name, Key=key, **args)["Body"]

        def put_object(self, key, body, headers=None):
            data = body.read() if hasattr(body, "read") else body
            storage.put_bytes(key, data, if_none_match=(headers or {}).get("x-oss-forbid-overwrite") == "true")
            return SimpleNamespace(etag=storage.head(key).etag)

        def init_multipart_upload(self, key, headers=None):
            return SimpleNamespace(upload_id=storage.create_multipart(key))

        def upload_part(self, key, upload_id, number, body, headers):
            part = storage.upload_part_stream(key, upload_id, number, body, int(headers["Content-Length"]))
            return SimpleNamespace(etag=part.etag, headers={})

        def list_parts(self, key, upload_id, **kwargs):
            return SimpleNamespace(parts=storage.list_parts(key, upload_id), is_truncated=False)

        def complete_multipart_upload(self, key, upload_id, parts, **kwargs):
            result = storage.complete_multipart(key, upload_id, parts)
            return SimpleNamespace(etag=result.etag)

        def abort_multipart_upload(self, key, upload_id):
            return storage.abort_multipart(key, upload_id)

        def sign_url(self, method, key, expires, *, params=None, **kwargs):
            if method == "PUT":
                return storage.presign_part(key, params["uploadId"], int(params["partNumber"]), expires)
            return storage._client.generate_presigned_url("get_object", Params={"Bucket": self.bucket_name, "Key": key}, ExpiresIn=expires)

    monkeypatch.setattr(runtime, "build_oss_bucket", lambda **kw: PrefixedOssBucket(Bucket(), kw["key_prefix"]))
    settings = Settings(environment="test", object_store_provider="oss", object_store_oss_only=True,
                        object_store_local_processing_cache=True, object_store_cache_root=str(cache_root),
                        object_store_endpoint="https://isolated.invalid", object_store_public_endpoint="https://isolated.invalid",
                        object_store_bucket=storage._bucket, object_store_prefix="", object_store_compact_paths=False)
    _, _, routed = runtime._physical_object_store_clients(settings)
    assert routed._bucket.remote_only and local_cache_for(routed) is None
    return routed

