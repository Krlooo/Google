"""CLI mirroring ``hermes auth add anthropic --type oauth`` for Google Antigravity.

Usage:
    antigravity-login add      # local loopback browser OAuth PKCE (or --manual paste)
    antigravity-login status   # show credential state (expiry, email, project_id, plan)
    antigravity-login refresh  # force a refresh-token exchange and persist
    antigravity-login verify   # verify the active token against Google userinfo + loadCodeAssist
    antigravity-login token    # print a valid access token to stdout (auto-refreshing if needed)
"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path
from typing import Optional

from . import discovery, oauth, proxy, storage
from .loopback import LoopbackCallbackServer


def _token_path(args: argparse.Namespace) -> Path:
    return (
        Path(args.path).expanduser()
        if getattr(args, "path", None)
        else storage.DEFAULT_TOKEN_PATH
    )


def _print_json(data: dict) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def _open_browser_quietly(url: str) -> bool:
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def cmd_add(args: argparse.Namespace) -> int:
    state = oauth.generate_state()
    verifier, challenge = oauth.generate_pkce()
    force_select = bool(getattr(args, "select_account", False))
    manual = bool(getattr(args, "manual", False) or getattr(args, "paste_url", None))

    if manual:
        redirect_uri = oauth.MANUAL_REDIRECT_URI
        url = oauth.build_authorize_url(
            state=state,
            code_challenge=challenge,
            redirect_uri=redirect_uri,
            force_account_select=force_select,
        )
        print("Open this URL in your browser to sign in to Antigravity:\n")
        print(url)
        print()
        if not args.no_browser:
            _open_browser_quietly(url)

        if args.paste_url:
            pasted = args.paste_url
        else:
            try:
                pasted = input("After authorizing, paste the redirect URL or code shown: ")
            except (KeyboardInterrupt, EOFError):
                print("\nCancelled.", file=sys.stderr)
                return 130
        try:
            code, _ = oauth.parse_pasted_redirect(pasted, state)
        except Exception as exc:
            print(f"Authorization failed: {exc}", file=sys.stderr)
            return 1
    else:
        port = int(getattr(args, "port", 0) or 0)
        timeout = float(getattr(args, "timeout", 180.0) or 180.0)
        try:
            with LoopbackCallbackServer(expected_state=state, port=port) as server:
                redirect_uri = server.redirect_uri
                url = oauth.build_authorize_url(
                    state=state,
                    code_challenge=challenge,
                    redirect_uri=redirect_uri,
                    force_account_select=force_select,
                )
                print("Open this URL in your browser to sign in to Antigravity:\n")
                print(url)
                print()
                if not args.no_browser and _open_browser_quietly(url):
                    print(f"(Browser opened - waiting for callback on {redirect_uri})")
                else:
                    print(f"(Waiting for callback on {redirect_uri})")
                code = server.wait_for_code(timeout=timeout)
        except KeyboardInterrupt:
            print("\nCancelled.", file=sys.stderr)
            return 130
        except Exception as exc:
            print(f"Authorization failed: {exc}", file=sys.stderr)
            return 1

    try:
        tokens = oauth.exchange_code(code, verifier, redirect_uri=redirect_uri)
    except Exception as exc:
        print(f"Token exchange failed: {exc}", file=sys.stderr)
        return 1

    if "access_token" not in tokens:
        print(f"Token exchange failed: {tokens}", file=sys.stderr)
        return 1

    token = {
        "access_token": tokens["access_token"],
        "token_type": tokens.get("token_type", "Bearer"),
        "refresh_token": tokens.get("refresh_token", ""),
        "expiry": storage.compute_expiry_iso(tokens),
    }

    metadata: dict[str, str] = {}
    if not getattr(args, "skip_discovery", False):
        try:
            account = discovery.discover_account(
                token["access_token"],
                id_token=tokens.get("id_token"),
            )
            metadata = account.to_metadata()
        except Exception as exc:
            print(f"Warning: Cloud Code Assist discovery failed: {exc}", file=sys.stderr)

    path = _token_path(args)
    storage.save_tokens(token, path, metadata=metadata or None)
    summary = {
        "saved": str(path),
        "has_refresh_token": bool(token["refresh_token"]),
        "expiry": token["expiry"],
        **metadata,
    }
    _print_json(summary)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    path = _token_path(args)
    token = storage.load_tokens(path)
    if token is None:
        _print_json({"logged_in": False, "path": str(path)})
        return 1
    meta = storage.load_metadata(path)
    _print_json(
        {
            "logged_in": True,
            "path": str(path),
            "expired": storage.is_expired(token),
            "expiry": token.get("expiry"),
            "has_refresh_token": bool(token.get("refresh_token")),
            **meta,
        }
    )
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    path = _token_path(args)
    token = storage.load_tokens(path)
    if token is None or not token.get("refresh_token"):
        print("No stored refresh token; run 'antigravity-login add' first.", file=sys.stderr)
        return 1
    try:
        tokens = oauth.refresh_token(token["refresh_token"])
    except oauth.AntigravityOAuthError as exc:
        hint = " (re-run 'antigravity-login add')" if exc.relogin_required else ""
        print(f"Refresh failed: {exc}{hint}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Refresh failed: {exc}", file=sys.stderr)
        return 1

    if "access_token" not in tokens:
        print(f"Refresh failed: {tokens}", file=sys.stderr)
        return 1

    token["access_token"] = tokens["access_token"]
    token["token_type"] = tokens.get("token_type", token.get("token_type", "Bearer"))
    if tokens.get("refresh_token"):
        token["refresh_token"] = tokens["refresh_token"]
    expiry = storage.compute_expiry_iso(tokens)
    if expiry:
        token["expiry"] = expiry
    storage.save_tokens(token, path)
    _print_json({"refreshed": str(path), "expiry": token.get("expiry")})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    path = _token_path(args)
    try:
        access_token = storage.resolve_token(path=path)
    except Exception as exc:
        print(f"Token resolution failed: {exc}", file=sys.stderr)
        return 1
    if not access_token:
        _print_json({"valid": False, "reason": "not_logged_in"})
        return 1

    account = discovery.discover_account(access_token)
    meta = account.to_metadata()
    valid = bool(account.email or account.project_id)
    if valid and meta:
        token = storage.load_tokens(path)
        if token is not None:
            storage.save_tokens(token, path, metadata=meta)
    _print_json({"valid": valid, **meta})
    return 0 if valid else 1


def cmd_proxy(args: argparse.Namespace) -> int:
    path = _token_path(args)
    if storage.load_tokens(path) is None:
        print("No stored credential; run 'antigravity-login add' first.", file=sys.stderr)
        return 1
    server = proxy.run_proxy(
        host=args.host,
        port=args.port,
        path=path,
        model=args.model,
    )
    host, port = server.server_address[:2]
    print(f"antigravity proxy listening on http://{host}:{port}/v1 (ctrl-c to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    path = _token_path(args)
    try:
        access_token = storage.resolve_token(path=path)
    except Exception as exc:
        print(f"Token resolution failed: {exc}", file=sys.stderr)
        return 1
    if not access_token:
        print("No valid credential stored; run 'antigravity-login add'.", file=sys.stderr)
        return 1
    print(access_token)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="antigravity-login", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="Log in via the Antigravity OAuth2 PKCE flow")
    add.add_argument("--path", help="credential file path (default: agy's antigravity-oauth-token)")
    add.add_argument("--no-browser", action="store_true", help="do not auto-open the browser")
    add.add_argument(
        "--manual",
        action="store_true",
        help="use the headless antigravity.google/oauth-callback paste flow instead of local loopback",
    )
    add.add_argument(
        "--select-account",
        action="store_true",
        help="force Google's account chooser (useful for multi-account credential pools)",
    )
    add.add_argument("--port", type=int, default=0, help="local loopback port (default: ephemeral)")
    add.add_argument("--timeout", type=float, default=180.0, help="loopback wait timeout in seconds")
    add.add_argument("--paste-url", help="non-interactive: redirect URL or authorization code")
    add.add_argument(
        "--skip-discovery",
        action="store_true",
        help="skip post-login userinfo and Cloud Code Assist project discovery",
    )
    add.set_defaults(func=cmd_add)

    status = sub.add_parser("status", help="show stored credential state and metadata")
    status.add_argument("--path", help="credential file path")
    status.set_defaults(func=cmd_status)

    refresh = sub.add_parser("refresh", help="force a refresh-token exchange")
    refresh.add_argument("--path", help="credential file path")
    refresh.set_defaults(func=cmd_refresh)

    verify = sub.add_parser("verify", help="verify live token against Google userinfo and loadCodeAssist")
    verify.add_argument("--path", help="credential file path")
    verify.set_defaults(func=cmd_verify)

    token = sub.add_parser("token", help="print a valid access token (auto-refreshing if expired)")
    token.add_argument("--path", help="credential file path")
    token.set_defaults(func=cmd_token)

    proxy_cmd = sub.add_parser(
        "proxy",
        help="run an OpenAI-compatible localhost proxy backed by the Antigravity login",
    )
    proxy_cmd.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    proxy_cmd.add_argument("--port", type=int, default=8787, help="bind port (default: 8787)")
    proxy_cmd.add_argument("--path", help="credential file path")
    proxy_cmd.add_argument("--model", help="default model when a request omits one")
    proxy_cmd.set_defaults(func=cmd_proxy)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
