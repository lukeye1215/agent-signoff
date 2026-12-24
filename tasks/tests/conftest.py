import pytest
import yaml

from taskos import config, service

TOKENS = {n: f"tok-{n}" for n in ["owner", "chatgpt", "duet", "dot", "worker", "codex", "outsider"]}

AGENTS = {
    "owner": {"roles": ["owner"]},
    "chatgpt": {"roles": ["requester"], "oauth": True},
    "duet": {"roles": ["manager", "reviewer"], "projects": ["demo-app", "task-os"]},
    "dot": {"roles": ["manager", "requester"], "categories": ["learning", "career", "life", "fitness"]},
    "worker": {"roles": ["worker", "reviewer"], "projects": ["demo-app", "task-os"]},
    "codex": {"roles": ["worker", "reviewer"], "projects": ["demo-app", "task-os"]},
    "outsider": {"roles": ["worker"], "projects": ["other"]},
}


def write_config(path):
    cfg = {"agents": {n: {**a, "token_sha256": config.hash_token(TOKENS[n])} for n, a in AGENTS.items()}}
    path.write_text(yaml.safe_dump(cfg))


@pytest.fixture
def A(tmp_path):
    cfg = tmp_path / "agents.yaml"
    write_config(cfg)
    config.set_paths(tmp_path / "data", cfg)
    service.init()
    return config.load_settings().agents
