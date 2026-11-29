"""Gitea deploy-key provisioner: `ssh-keygen` keypairs registered and deleted
through Gitea's deploy-key API (stdlib only).

The token needs Repository: Read & Write (POST and DELETE
/api/v1/repos/{owner}/{repo}/keys)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from ...deploy_key_provisioner import (
    DeployKeyCollisionError, DeployKeyProvisioner, ForgeTokenRefusedError,
    generate_keypair, read_error_body, split_owner_repo,
)

# Bounds Gitea calls so a hung Gitea can't stall a launch.
_API_TIMEOUT_SECS = 30


class GiteaDeployKeyProvisioner(DeployKeyProvisioner):
    """Deploy keys on a Gitea instance."""

    def __init__(self, *, token: str, api_url: str) -> None:
        self._token = token
        self._api_url = api_url.rstrip("/")

    def create(self, owner_repo: str, title: str, *,
               read_only: bool = False) -> tuple[str, bytes]:
        """Generate an ed25519 keypair, register the public half as a deploy
        key (writable unless `read_only`; git-gate pushes with it), and return
        `(key_id, private_key_bytes)`."""
        private_key, public_key = generate_keypair()
        owner, repo = split_owner_repo(owner_repo)
        url = f"{self._api_url}/api/v1/repos/{owner}/{repo}/keys"
        payload = json.dumps({
            "key": public_key,
            "read_only": read_only,
            "title": title,
        }).encode()
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Authorization": f"token {self._token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=_API_TIMEOUT_SECS) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            _body = read_error_body(exc)
            if exc.code in (401, 403):
                raise ForgeTokenRefusedError(self._refused(exc.code)) from exc
            if exc.code == 422:
                raise DeployKeyCollisionError(
                    f"deploy key collision for {owner_repo!r} "
                    f"(title={title!r}): key title or content already registered — {_body}"
                ) from exc
            raise RuntimeError(
                f"failed to create deploy key for {owner_repo}: "
                f"HTTP {exc.code} — {_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"failed to create deploy key for {owner_repo}: {exc.reason}"
            ) from exc

        return str(body["id"]), private_key

    def _refused(self, code: int) -> str:
        return (f"{self._api_url} refused this host's Gitea token (HTTP {code}): it was "
                f"revoked, expired or lost its scopes. Connect the forge again with "
                f"`bot-bottle forge connect {self._api_url}`, or from the host's Forges "
                f"page in the console")

    def delete_titled(self, owner_repo: str, title: str) -> int:
        """Delete every deploy key titled exactly `title`; how many. bot-bottle
        titles its keys `bot-bottle:<bottle>:<label>`, so this is one bottle's
        own key for one credential, from before its host controller restarted."""
        owner, repo = split_owner_repo(owner_repo)
        found: list[str] = []
        page = 1
        while True:
            url = f"{self._api_url}/api/v1/repos/{owner}/{repo}/keys?limit=50&page={page}"
            req = urllib.request.Request(url, headers={"Authorization": f"token {self._token}"})
            try:
                with urllib.request.urlopen(req, timeout=_API_TIMEOUT_SECS) as resp:
                    keys = json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise ForgeTokenRefusedError(self._refused(exc.code)) from exc
                raise RuntimeError(f"failed to list deploy keys for {owner_repo}: "
                                   f"HTTP {exc.code} — {read_error_body(exc)}") from exc
            except urllib.error.URLError as exc:
                raise RuntimeError(
                    f"failed to list deploy keys for {owner_repo}: {exc.reason}") from exc
            if not isinstance(keys, list) or not keys:
                break
            found += [str(k["id"]) for k in keys
                      if isinstance(k, dict) and k.get("title") == title and "id" in k]
            page += 1
        for key_id in found:
            self.delete(owner_repo, key_id)
        return len(found)

    def delete(self, owner_repo: str, key_id: str) -> None:
        """Delete the deploy key; 404 is success. Other errors raise
        RuntimeError."""
        owner, repo = split_owner_repo(owner_repo)
        url = f"{self._api_url}/api/v1/repos/{owner}/{repo}/keys/{key_id}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"token {self._token}"},
            method="DELETE",
        )
        try:
            with urllib.request.urlopen(req, timeout=_API_TIMEOUT_SECS):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return
            if exc.code in (401, 403):
                raise ForgeTokenRefusedError(self._refused(exc.code)) from exc
            _body = read_error_body(exc)
            raise RuntimeError(
                f"failed to delete deploy key {key_id} for {owner_repo}: "
                f"HTTP {exc.code} — {_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"failed to delete deploy key {key_id} for {owner_repo}: "
                f"{exc.reason}"
            ) from exc


