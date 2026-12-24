import pytest
import yaml

from app import config, service

TOKENS = {"claude-code": "tok-claude-code", "codex": "tok-codex", "chatgpt": "tok-chatgpt"}


def write_agents(path):
    path.write_text(yaml.safe_dump({
        "protected": ["MEMORY", "global/*"],
        "agents": {
            "claude-code": {"token_sha256": config.hash_token(TOKENS["claude-code"]), "read": ["*"],
                            "write": ["domains/*", "projects/*", "events/*"]},
            "codex": {"token_sha256": config.hash_token(TOKENS["codex"]), "read": ["*"],
                      "write": ["projects/*", "events/*"]},
            # read-only web client that must never see the private profile
            "chatgpt": {"token_sha256": config.hash_token(TOKENS["chatgpt"]), "read": ["*"],
                        "deny_read": ["global/profile"], "write": [], "propose": False},
            # OAuth-only web client profile (no static token)
            "web": {"read": ["*"], "deny_read": ["global/profile", "projects/secret*"],
                    "write": ["projects/*", "events/*"], "oauth": True},
        },
    }))


@pytest.fixture
def env(tmp_path):
    cfg = tmp_path / "agents.yaml"
    write_agents(cfg)
    config.set_paths(tmp_path / "data", cfg)
    service.init_storage()
    s = config.load_settings()
    return s.agents
