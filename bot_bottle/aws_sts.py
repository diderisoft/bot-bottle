"""AWS STS AssumeRole, stdlib only: the `aws_role` credential, made by the
minter (`mint: aws_role`) or, deprecated, on the agent host."""

from __future__ import annotations


def assume_role(
    access_key_id: str,
    secret_access_key: str,
    session_token: str | None,
    *,
    role_arn: str,
    session_name: str,
    duration_seconds: int = 3600,
    external_id: str | None = None,
    region: str = "us-east-1",
) -> dict[str, object]:
    """Call AWS STS AssumeRole using stdlib only (no boto3 required).

    Returns a dict with keys: access_key_id, secret_access_key, session_token,
    expires_at (datetime). Raises ValueError on API errors.
    """
    import hashlib  # pylint: disable=import-outside-toplevel
    import hmac  # pylint: disable=import-outside-toplevel
    import urllib.error  # pylint: disable=import-outside-toplevel
    import urllib.parse  # pylint: disable=import-outside-toplevel
    import urllib.request  # pylint: disable=import-outside-toplevel
    import xml.etree.ElementTree as ET  # pylint: disable=import-outside-toplevel
    from datetime import datetime, timezone  # pylint: disable=import-outside-toplevel

    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    host = "sts.amazonaws.com" if region == "us-east-1" else f"sts.{region}.amazonaws.com"

    params: dict[str, str] = {
        "Action": "AssumeRole",
        "DurationSeconds": str(duration_seconds),
        "RoleArn": role_arn,
        "RoleSessionName": session_name,
        "Version": "2011-06-15",
    }
    if external_id:
        params["ExternalId"] = external_id
    body = urllib.parse.urlencode(sorted(params.items()))
    payload_hash = hashlib.sha256(body.encode()).hexdigest()

    # Build canonical headers sorted by name; host must be included for signing
    # but NOT passed to urllib.request (it adds Host itself).
    sign_hdrs: list[tuple[str, str]] = [
        ("content-type", "application/x-www-form-urlencoded"),
        ("host", host),
        ("x-amz-date", amz_date),
    ]
    if session_token:
        sign_hdrs.append(("x-amz-security-token", session_token))
    sign_hdrs.sort()

    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sign_hdrs)
    signed_headers = ";".join(k for k, _ in sign_hdrs)

    canonical_request = "\n".join([
        "POST", "/", "",
        canonical_headers,
        signed_headers,
        payload_hash,
    ])

    credential_scope = f"{date_stamp}/{region}/sts/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    sk = _sign(_sign(_sign(_sign(
        f"AWS4{secret_access_key}".encode(),
        date_stamp), region), "sts"), "aws4_request")
    signature = hmac.new(sk, string_to_sign.encode(), hashlib.sha256).hexdigest()

    auth = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    http_headers = {k.title(): v for k, v in sign_hdrs if k != "host"}
    http_headers["Authorization"] = auth

    req = urllib.request.Request(
        f"https://{host}/",
        data=body.encode(),
        headers=http_headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            xml_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            root = ET.fromstring(raw)
            ns = "https://sts.amazonaws.com/doc/2011-06-15/"
            code = root.findtext(f".//{{{ns}}}Code") or "Unknown"
            msg = root.findtext(f".//{{{ns}}}Message") or str(exc)
        except ET.ParseError:
            code, msg = "Unknown", str(exc)
        raise ValueError(f"STS AssumeRole: {code}: {msg}") from exc

    root = ET.fromstring(xml_bytes)
    ns = "https://sts.amazonaws.com/doc/2011-06-15/"
    creds_el = root.find(f".//{{{ns}}}Credentials")
    if creds_el is None:
        raise ValueError("STS AssumeRole: no Credentials in response")

    def _t(tag: str) -> str:
        el = creds_el.find(f"{{{ns}}}{tag}")
        return el.text or "" if el is not None else ""

    expires_str = _t("Expiration")
    expires_at: datetime | None = None
    if expires_str:
        expires_at = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))

    return {
        "access_key_id": _t("AccessKeyId"),
        "secret_access_key": _t("SecretAccessKey"),
        "session_token": _t("SessionToken"),
        "expires_at": expires_at,
    }


__all__ = ["assume_role"]
