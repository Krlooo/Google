import threading
import urllib.error
import urllib.request

import pytest

from antigravity_login.loopback import LoopbackCallbackServer
from antigravity_login.oauth import AntigravityOAuthError


def test_loopback_captures_code_and_validates_state():
    with LoopbackCallbackServer(expected_state="state-ok") as server:
        assert server.redirect_uri.startswith("http://127.0.0.1:")
        assert server.redirect_uri.endswith("/auth/callback")

        def hit_callback():
            with urllib.request.urlopen(
                f"{server.redirect_uri}?code=4%2F0Acode&state=state-ok",
                timeout=5,
            ) as resp:
                assert resp.status == 200
                body = resp.read().decode("utf-8")
                assert "Authentication complete" in body

        t = threading.Thread(target=hit_callback)
        t.start()
        code = server.wait_for_code(timeout=5.0)
        t.join(timeout=5.0)
        assert code == "4/0Acode"


def test_loopback_returns_404_for_other_paths_and_still_captures_valid_callback():
    with LoopbackCallbackServer(expected_state="state-ok") as server:
        base = server.redirect_uri.rsplit("/auth/callback", 1)[0]

        def hit_wrong_then_right():
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(f"{base}/favicon.ico", timeout=5)
            assert err.value.code == 404
            with urllib.request.urlopen(
                f"{server.redirect_uri}?code=good-code&state=state-ok",
                timeout=5,
            ) as resp:
                assert resp.status == 200

        t = threading.Thread(target=hit_wrong_then_right)
        t.start()
        assert server.wait_for_code(timeout=5.0) == "good-code"
        t.join(timeout=5.0)


def test_loopback_rejects_state_mismatch():
    with LoopbackCallbackServer(expected_state="expected-state") as server:
        def hit_bad_state():
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(
                    f"{server.redirect_uri}?code=c1&state=wrong-state",
                    timeout=5,
                )
            assert err.value.code == 400

        t = threading.Thread(target=hit_bad_state)
        t.start()
        with pytest.raises(ValueError, match="state mismatch"):
            server.wait_for_code(timeout=5.0)
        t.join(timeout=5.0)


def test_loopback_surfaces_oauth_error():
    with LoopbackCallbackServer(expected_state="s1") as server:
        def hit_error():
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(
                    f"{server.redirect_uri}?error=access_denied&error_description=Denied",
                    timeout=5,
                )
            assert err.value.code == 400

        t = threading.Thread(target=hit_error)
        t.start()
        with pytest.raises(AntigravityOAuthError) as exc:
            server.wait_for_code(timeout=5.0)
        assert exc.value.code == "access_denied"
        t.join(timeout=5.0)


def test_loopback_timeout():
    with LoopbackCallbackServer(expected_state="s1") as server:
        with pytest.raises(TimeoutError):
            server.wait_for_code(timeout=0.05)
