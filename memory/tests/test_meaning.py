"""The optional search by meaning, with a tiny stand-in for the model (no download, no extra packages)."""
import os
import subprocess
import sys
import threading

import pytest

from app import config, files, meaning, search, service

WORDS = [{"tomato", "番茄"}, {"bread", "パン"}, {"tax", "税"}]          # one dimension for each idea


class FakeModel:
    name = "fake"
    calls: list[str] = []

    class np:                                                       # the few numpy calls that meaning.py makes
        float32 = "f"
        frombuffer = staticmethod(lambda b, dtype: list(memoryview(b).cast("f")))
        argsort = staticmethod(lambda xs: sorted(range(len(xs)), key=lambda i: xs[i]))

        class stack(list):
            def __matmul__(self, v):
                return FakeModel.Scores(sum(a * b for a, b in zip(row, v)) for row in self)

    class Scores(list):
        def __neg__(self):
            return [-x for x in self]

    def __init__(self, path):
        self.path = path

    def embed(self, text):
        from array import array
        self.calls.append(text)
        v = array("f", [sum(w in text for w in ws) for ws in WORDS] + [0.1])
        return v


@pytest.fixture
def on(env, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(meaning, "Model", FakeModel)
    monkeypatch.setattr(meaning, "_model", None)
    monkeypatch.setattr(meaning, "_failed", None)
    monkeypatch.setattr(FakeModel, "calls", [])
    a = env["claude-code"]
    service.update_memory(a, "domains/plants", "番茄每天浇水", expected_version=0, title="阳台")
    service.update_memory(a, "projects/bake", "パンを焼く", expected_version=0, title="台所")
    service.update_memory(a, "projects/secret-tax", "税の書類", expected_version=0, title="書類")
    return env


def related(result):
    return [x["id"] for x in result if "possibly_related" in x]


def test_off_by_default(env):
    a = env["claude-code"]
    service.update_memory(a, "domains/plants", "番茄每天浇水", expected_version=0)
    assert service.search_memory(a, "tomato") == [] and "possibly_related" not in service.get_context(a, "tomato")
    assert not (config.STATE_DIR / "meaning.sqlite3").exists()


def test_related_notes_come_after_word_matches_with_a_label(on):
    got = service.search_memory(on["claude-code"], "tomato")
    assert got[0]["id"] == "domains/plants" and "often none" in got[0]["possibly_related"] and "番茄" in got[0]["snippet"]
    assert "score" not in got[0]
    got = service.search_memory(on["claude-code"], "番茄")
    assert got[0]["id"] == "domains/plants" and "possibly_related" not in got[0]
    assert "domains/plants" not in related(got) and len(related(got)) == 2


def test_get_context_lists_but_does_not_load_them(on):
    ctx = service.get_context(on["claude-code"], "tomato")
    assert ctx["possibly_related"]["notes"][0]["id"] == "domains/plants"
    assert "domains/plants" not in [x["id"] for x in ctx["loaded"]]


def test_restricted_notes_are_never_compared(on):
    assert related(service.search_memory(on["claude-code"], "tax"))[0] == "projects/secret-tax"
    got = service.search_memory(on["web"], "tax") + service.get_context(on["web"], "tax")["possibly_related"]["notes"]
    assert got and "secret" not in str(got) and "税" not in str(got)


def test_scope_applies(on):
    assert related(service.search_memory(on["claude-code"], "tomato", scope="project")) == ["projects/bake", "projects/secret-tax"]


def test_an_edit_replaces_the_old_meaning(on):
    a = on["claude-code"]
    service.search_memory(a, "tomato")
    service.update_memory(a, "domains/plants", "パンの話", mode="replace", expected_version=1)
    assert related(service.search_memory(a, "tax"))[0] == "projects/secret-tax"
    assert "パン" in [x for x in service.search_memory(a, "bread") if x["id"] == "domains/plants"][0]["snippet"]


def test_writes_do_not_use_the_model_and_known_texts_are_not_repeated(on):
    assert FakeModel.calls == []
    service.search_memory(on["claude-code"], "tomato")
    before = len(FakeModel.calls)
    docs = [files.load_doc(m) for m in files.iter_ids()]
    meaning.rebuild(docs)
    [t.join() for t in threading.enumerate() if t.name == "meaning-index"]
    assert len(FakeModel.calls) == before


def test_protected_notes_are_not_listed(on):
    assert not any(i == "MEMORY" or i.startswith("global/") for i in related(service.search_memory(on["claude-code"], "zzz")))


def test_word_search_survives_a_broken_model(on, monkeypatch):
    a = on["claude-code"]

    def broken(self, text):
        raise RuntimeError("model crashed")
    monkeypatch.setattr(FakeModel, "embed", broken)
    assert [x["id"] for x in service.search_memory(a, "番茄")] == ["domains/plants"]

    def missing(path):
        raise ImportError("onnxruntime")
    monkeypatch.setattr(meaning, "_model", None)
    monkeypatch.setattr(meaning, "Model", missing)
    assert [x["id"] for x in service.search_memory(a, "番茄")] == ["domains/plants"]
    service.update_memory(a, "domains/plants", "more", mode="append")


def test_pieces():
    doc = files.Doc.__new__(files.Doc)
    doc.meta, doc.body = {"title": "T"}, "# T\n\n## Plan\n\nfirst\n\nsecond\n\n" + "x" * 1300
    assert [len(p) for p in meaning.pieces(doc)[2:]] == [602, 602, 102]
    assert meaning.pieces(doc)[:2] == ["T\nPlan\nfirst", "T\nsecond"]
    doc.body = ""
    assert meaning.pieces(doc) == ["T"]


@pytest.mark.skipif(not os.environ.get("MEMORY_TEST_MODEL"), reason="set MEMORY_TEST_MODEL to a model directory")
def test_real_model(env, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(config, "MODEL_DIR", Path(os.environ["MEMORY_TEST_MODEL"]))
    monkeypatch.setattr(meaning, "_model", None)
    a = env["claude-code"]
    service.update_memory(a, "domains/plants", "番茄每天早上浇水一次。", expected_version=0, title="阳台番茄")
    service.update_memory(a, "domains/bread", "食パンの一次発酵は六十分。", expected_version=0, title="食パン")
    search.rebuild()
    assert related(service.search_memory(a, "watering my tomatoes"))[0] == "domains/plants"


@pytest.mark.skipif(not os.environ.get("MEMORY_TEST_MODEL"), reason="needs onnxruntime")
def test_onnxruntime_telemetry_is_off_before_it_loads(tmp_path):
    """It must be set before the import, so this looks from inside the import, in a new process without the variable."""
    (tmp_path / "onnxruntime.py").write_text("import os; print('telemetry off:', os.environ.get('ORT_DISABLE_TELEMETRY')); raise SystemExit")
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"} | {"PYTHONPATH": f"{tmp_path}{os.pathsep}."}
    code = "import os; from pathlib import Path; from app import meaning; meaning.Model(Path(os.environ['MEMORY_TEST_MODEL']))"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert "telemetry off: 1" in out.stdout, out.stderr
