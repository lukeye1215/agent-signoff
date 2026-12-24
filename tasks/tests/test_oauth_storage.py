"""OAuth storage rules that do not need a running server."""
import asyncio
import time

import pytest
import yaml
from mcp.server.auth.provider import RegistrationError, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from taskos import auth as auth, config

URL = "https://claude.ai/cb"


def run(x):
    return asyncio.run(x)


def register(p, name):
    run(p.register_client(OAuthClientInformationFull(client_id=name, redirect_uris=[URL])))


def age(seconds):
    with auth._db() as c:
        c.execute("UPDATE clients SET created_at=?", (time.time() - seconds,))


def names():
    with auth._db() as c:
        return {r[0] for r in c.execute("SELECT client_id FROM clients")}


@pytest.fixture
def p(A):
    return auth.MemoryAuth("http://127.0.0.1:1")


def set_agent(name, **kw):
    cfg = yaml.safe_load(config.CONFIG_FILE.read_text())
    cfg["agents"][name].update(kw)
    config.save_raw(cfg)


def test_unused_registrations_make_room(p, monkeypatch):
    monkeypatch.setattr(auth, "MAX_CLIENTS", 3)
    for n in ("connected", "unused-1", "unused-2"):
        register(p, n)
    with auth._db() as c:
        p._issue(c, "connected", "chatgpt", ["x"], None)
    with pytest.raises(RegistrationError):  # all recent: somebody may be connecting right now
        register(p, "new")
    age(3600)
    register(p, "new")
    assert "connected" in names() and "new" in names() and len(names()) == 3


def test_tokens_stop_when_oauth_is_switched_off(p):
    register(p, "client")
    with auth._db() as c:
        tok = p._issue(c, "client", "chatgpt", ["x"], None)
    client = run(p.get_client("client"))
    assert run(p.load_access_token(tok.access_token))
    set_agent("chatgpt", oauth=False)
    assert run(p.load_access_token(tok.access_token)) is None
    refresh = run(p.load_refresh_token(client, tok.refresh_token))
    with pytest.raises(TokenError):
        run(p.exchange_refresh_token(client, refresh, ["x"]))


def test_config_is_replaced_in_one_step(p):
    config.CONFIG_FILE.chmod(0o640)
    inode = config.CONFIG_FILE.stat().st_ino
    set_agent("chatgpt", oauth=True)
    st = config.CONFIG_FILE.stat()
    assert st.st_ino != inode and st.st_mode & 0o777 == 0o640
    assert not list(config.CONFIG_FILE.parent.glob(".agents-*"))
