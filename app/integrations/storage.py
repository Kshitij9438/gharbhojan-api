import hashlib
import hmac
from datetime import UTC, datetime
from urllib.parse import quote, urlencode, urlsplit

from app.integrations.base import PresignedUpload, ProviderError

EMPTY_PAYLOAD_HASH = "UNSIGNED-PAYLOAD"


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret_access_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(f"AWS4{secret_access_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def validate_object_key(file_key: str) -> str:
    cleaned = file_key.strip().lstrip("/")
    if not cleaned or ".." in cleaned.split("/") or "\\" in cleaned:
        raise ProviderError("STORAGE_INVALID_KEY", "Invalid storage object key", retryable=False)
    return cleaned


class DevStorageProvider:
    """Offline deterministic storage adapter returning local dev signed URLs."""

    def __init__(
        self,
        *,
        base_url: str = "https://dev-storage.gharbhojan.local",
        default_expires_seconds: int = 900,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._default_expires_seconds = default_expires_seconds

    def create_presigned_upload(
        self,
        *,
        file_key: str,
        content_type: str,
        max_bytes: int,
        expires_in: int | None = None,
    ) -> PresignedUpload:
        safe_key = validate_object_key(file_key)
        ttl = expires_in or self._default_expires_seconds
        quoted = quote(safe_key, safe="/")
        query = urlencode({"expires_in": ttl, "max_bytes": max_bytes, "sig": "dev"})
        return PresignedUpload(
            file_key=safe_key,
            upload_url=f"{self._base_url}/upload/{quoted}?{query}",
            method="PUT",
            headers={"Content-Type": content_type},
            expires_in=ttl,
            public_url=self.public_url_for(safe_key),
        )

    def create_presigned_download(
        self,
        *,
        file_key: str,
        expires_in: int | None = None,
    ) -> str:
        safe_key = validate_object_key(file_key)
        ttl = expires_in or self._default_expires_seconds
        quoted = quote(safe_key, safe="/")
        return f"{self._base_url}/download/{quoted}?expires_in={ttl}&sig=dev"

    def public_url_for(self, file_key: str) -> str | None:
        safe_key = validate_object_key(file_key)
        if safe_key.startswith("public/"):
            return f"{self._base_url}/{quote(safe_key, safe='/')}"
        return None


class S3SigV4StorageProvider:
    """
    Pure-Python AWS SigV4 presigned URL generator (zero boto3 dependency).
    Works identically with Cloudflare R2, AWS S3 (ap-south-1), and local MinIO.
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        public_base_url: str | None = None,
        default_expires_seconds: int = 900,
    ) -> None:
        parsed = urlsplit(endpoint_url.rstrip("/"))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("STORAGE_ENDPOINT_URL must be a valid http(s) URL")
        self._bucket = bucket.strip("/")
        self._region = region.strip()
        self._scheme = parsed.scheme
        self._host = parsed.netloc
        self._base_path = parsed.path.rstrip("/")
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._public_base_url = public_base_url.rstrip("/") if public_base_url else None
        self._default_expires_seconds = default_expires_seconds

    def _presign(
        self,
        *,
        method: str,
        file_key: str,
        expires_in: int,
        extra_signed_headers: dict[str, str] | None = None,
        now_utc: datetime | None = None,
    ) -> str:
        safe_key = validate_object_key(file_key)
        now = now_utc or datetime.now(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        credential_scope = f"{date_stamp}/{self._region}/s3/aws4_request"

        canonical_uri = f"{self._base_path}/{quote(self._bucket, safe='')}/{quote(safe_key, safe='/')}"

        headers_to_sign: dict[str, str] = {"host": self._host}
        if extra_signed_headers:
            for k, v in extra_signed_headers.items():
                headers_to_sign[k.lower().strip()] = v.strip()

        sorted_header_keys = sorted(headers_to_sign.keys())
        signed_headers = ";".join(sorted_header_keys)
        canonical_headers = "".join(f"{k}:{headers_to_sign[k]}\n" for k in sorted_header_keys)

        query_params = [
            ("X-Amz-Algorithm", "AWS4-HMAC-SHA256"),
            ("X-Amz-Credential", f"{self._access_key_id}/{credential_scope}"),
            ("X-Amz-Date", amz_date),
            ("X-Amz-Expires", str(expires_in)),
            ("X-Amz-SignedHeaders", signed_headers),
        ]
        canonical_query = "&".join(
            f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(query_params)
        )

        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                EMPTY_PAYLOAD_HASH,
            ]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _signing_key(self._secret_access_key, date_stamp, self._region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        return f"{self._scheme}://{self._host}{canonical_uri}?{canonical_query}&X-Amz-Signature={signature}"

    def create_presigned_upload(
        self,
        *,
        file_key: str,
        content_type: str,
        max_bytes: int,
        expires_in: int | None = None,
    ) -> PresignedUpload:
        safe_key = validate_object_key(file_key)
        ttl = expires_in or self._default_expires_seconds
        url = self._presign(
            method="PUT",
            file_key=safe_key,
            expires_in=ttl,
            extra_signed_headers={"content-type": content_type},
        )
        return PresignedUpload(
            file_key=safe_key,
            upload_url=url,
            method="PUT",
            headers={"Content-Type": content_type},
            expires_in=ttl,
            public_url=self.public_url_for(safe_key),
        )

    def create_presigned_download(
        self,
        *,
        file_key: str,
        expires_in: int | None = None,
    ) -> str:
        ttl = expires_in or self._default_expires_seconds
        return self._presign(method="GET", file_key=file_key, expires_in=ttl)

    def public_url_for(self, file_key: str) -> str | None:
        safe_key = validate_object_key(file_key)
        if self._public_base_url and safe_key.startswith("public/"):
            return f"{self._public_base_url}/{quote(safe_key, safe='/')}"
        return None