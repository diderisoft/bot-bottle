"""Route matching and request-policy decisions for the egress gateway."""

from __future__ import annotations

import typing

from ...contract import blocks
from .types import READ_METHODS, Decision, MatchEntry, PathMatch, Route


def _path_matches(pm: PathMatch, request_path: str) -> bool:
    if pm.type == "exact":
        return request_path == pm.value
    if pm.type == "prefix":
        if request_path == pm.value:
            return True
        if not pm.value.endswith("/"):
            return request_path.startswith(pm.value + "/")
        return request_path.startswith(pm.value)
    return (
        pm.type == "regex"
        and pm.compiled is not None
        and pm.compiled.search(request_path) is not None
    )


def _entry_matches(
    entry: MatchEntry, request_path: str, request_method: str,
    request_headers: typing.Mapping[str, str],
) -> bool:
    if entry.paths and not any(_path_matches(pm, request_path) for pm in entry.paths):
        return False
    if entry.methods and request_method.upper() not in entry.methods:
        return False
    for match in entry.headers:
        value = request_headers.get(match.name.lower())
        if value is None:
            return False
        if match.type == "exact" and value != match.value:
            return False
        if match.type == "regex" and (
            match.compiled is None or match.compiled.search(value) is None
        ):
            return False
    return True


def evaluate_matches(
    route: Route, request_path: str, request_method: str = "GET",
    request_headers: typing.Mapping[str, str] | None = None,
) -> bool:
    """Return whether a request satisfies a route's optional match entries."""
    if not route.matches:
        return True
    return any(_entry_matches(entry, request_path, request_method, request_headers or {})
               for entry in route.matches)


def is_git_push_request(path: str, query: str) -> bool:
    return path.endswith("/git-receive-pack") or (
        path.endswith("/info/refs") and any(
            pair.partition("=") == ("service", "=", "git-receive-pack")
            for pair in query.split("&")
        )
    )


def is_git_fetch_request(path: str, query: str) -> bool:
    return path.endswith("/git-upload-pack") or (
        path.endswith("/info/refs") and any(
            pair.partition("=") == ("service", "=", "git-upload-pack")
            for pair in query.split("&")
        )
    )


def _strip_port(host: str) -> str:
    """Remove port and brackets from a host string for route matching."""
    if host.startswith("["):
        close = host.find("]")
        host = host[1:close] if close >= 0 else host[1:]
    elif ":" in host:
        host = host.split(":", 1)[0]
    return host


def match_route(routes: typing.Sequence[Route], request_host: str) -> Route | None:
    target = _strip_port(request_host.lower())
    return next((route for route in routes if route.host.lower() == target), None)


def decide(
    routes: typing.Sequence[Route], request_host: str, request_path: str,
    environ: typing.Mapping[str, str], *, request_method: str = "GET",
    request_headers: typing.Mapping[str, str] | None = None, deny_reason: str = "",
) -> Decision:
    route = match_route(routes, request_host)
    if route is None:
        return Decision("block", deny_reason or (
            f"egress: host {request_host!r} is not in the bottle's egress.routes "
            "allowlist. Declare a route for it or remove the request."),
            code=blocks.CONFIG if deny_reason else blocks.ALLOWLIST)
    if not evaluate_matches(route, request_path, request_method, request_headers):
        return Decision("block", (
            f"egress: request {request_method} {request_path!r} does not match any "
            f"entry in matches for {route.host!r}"), code=blocks.ROUTE)
    # An inspected route with no match entries is read-only (GET/HEAD), with
    # or without injected auth: writes are allowed only by listing methods.
    # Passthrough routes are excluded: the operator opted out of the
    # gateway's interception for those hosts.
    if route.inspect and not route.matches:
        method_upper = request_method.upper()
        if method_upper not in READ_METHODS:
            return Decision("block", (
                f"egress: {method_upper} {request_path!r} on {route.host!r}: a route is "
                "read-only (GET/HEAD) unless it lists methods; add methods: [...] (or "
                "[\"*\"] for any) to allow writes."), code=blocks.ROUTE)
    if route.injects_auth:
        # aws-sigv4: the token_env holds the AKID; re-signing is handled by
        # the addon (request_pipeline populates sigv4_* fields). We only need
        # to verify the token_env is set so the route is valid.
        if route.auth_scheme == "aws-sigv4":
            akid = environ.get(route.token_env, "")
            if not akid:
                return Decision("block", (
                    f"egress: route for {route.host!r} declared aws-sigv4 auth but "
                    f"AKID env var {route.token_env!r} is unset"), code=blocks.CONFIG)
            # Return forward without inject_authorization; addon does the re-sign.
            return Decision("forward")
        token = environ.get(route.token_env, "")
        if not token:
            return Decision("block", (
                f"egress: route for {route.host!r} declared auth but env var "
                f"{route.token_env!r} is unset"), code=blocks.CONFIG)
        return Decision("forward", inject_authorization=route.auth_value(token),
                        inject_header=route.injected_header)
    return Decision("forward")


def decide_git_fetch(routes: typing.Sequence[Route], request_host: str) -> Decision:
    route = match_route(routes, request_host)
    if route is not None and route.git_fetch:
        return Decision("forward")
    return Decision("block", (
        "egress: git fetch/clone over HTTPS is not allowed by default; use git-gate "
        "for declared repos or set the route's git: { fetch: true } for explicit "
        "read-only HTTPS Git access."), code=blocks.ROUTE)
