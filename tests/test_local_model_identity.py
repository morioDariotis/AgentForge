from importlib import import_module

import pytest

pytest.importorskip("pydantic")
identity = import_module("agentforge.local_model_identity")


@pytest.mark.parametrize("remote", [False, True])
def test_model_requires_local_gguf_and_fingerprints_inventory(monkeypatch, remote):
    def metadata(host, port, path, model=None):
        assert (host, port) == ("127.0.0.1", 11434)
        if path == "/api/version":
            return {"version": "fixture"}
        if path == "/api/tags":
            return {"models": [{"name": "fixture", "digest": "a" * 64, "size": 20, "details": {"format": "gguf"}}]}
        assert (path, model) == ("/api/show", "fixture")
        return {
            "remote_model": "cloud" if remote else "",
            "details": {"format": "gguf"}, "capabilities": ["completion", "tools"],
            "model_info": {"general.architecture": "fixture", "fixture.context_length": 8192},
        }

    monkeypatch.setattr(identity, "_read_metadata", metadata)
    endpoint = "http://127.0.0.1:11434"
    if remote:
        with pytest.raises(identity.RelayError, match="Remote-backed"):
            identity.observe_identity(endpoint, "fixture")
    else:
        observed = identity.observe_identity(endpoint, "fixture")
        assert observed.digest == "a" * 64 and observed.context_length == 8192
