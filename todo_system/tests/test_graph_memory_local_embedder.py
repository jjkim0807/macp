"""Local ONNX embedder (``embedder = "local"``): truncation, e5 input prefixes,
model-dir config key, missing-deps warning, and wiring through the two real
entry points (the maintenance tick's ``embed_tick`` and ``query_related``).

No model download and no real onnxruntime: fake ``tokenizers`` / ``onnxruntime``
/ ``numpy`` modules are injected into ``sys.modules``. The fake session fails
the way the real one did on a long document (a shape/broadcast error once the
sequence passes 512 tokens), so a missing truncation shows up as that error.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from todo_system import graph_memory as gm
from todo_system import maintenance_embed as me

_REAL_EMBED_TICK = me.embed_tick   # bound at import, before conftest stubs it per test
HIDDEN = 4


class FakeModel:
    """Records what reached the tokenizer and the session."""

    def __init__(self, *, with_truncation_api: bool):
        self.with_truncation_api = with_truncation_api
        self.encoded: list[str] = []        # texts handed to tokenizer.encode
        self.session_lengths: list[int] = []
        self.session_last_ids: list[int] = []
        self.truncation_calls: list[dict] = []


def _install(monkeypatch, model_dir: Path, *, with_truncation_api: bool = False,
             tokens_per_word: int = 1) -> FakeModel:
    """Fake libs + a model dir holding the two files the backend checks for."""
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "model.onnx").write_bytes(b"\x00")
    (model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    rec = FakeModel(with_truncation_api=with_truncation_api)

    class _Enc:
        def __init__(self, ids):
            self.ids = ids
            self.attention_mask = [1] * len(ids)

    class _Tok:
        def __init__(self):
            self.max_length = None

        @classmethod
        def from_file(cls, _path):
            return cls()

        def encode(self, text):
            rec.encoded.append(text)
            n = len(text.split()) * tokens_per_word
            # <s>=0, body tokens 5.., </s>=2 — the XLM-R shape
            ids = [0] + [5 + (i % 50) for i in range(n)] + [2]
            if self.max_length is not None and len(ids) > self.max_length:
                ids = ids[: self.max_length - 1] + [2]
            return _Enc(ids)

    if with_truncation_api:
        def enable_truncation(self, max_length, **_kw):
            rec.truncation_calls.append({"max_length": max_length})
            self.max_length = max_length
        _Tok.enable_truncation = enable_truncation

    tok_mod = types.ModuleType("tokenizers")
    tok_mod.Tokenizer = _Tok

    class _Spec:
        def __init__(self, name):
            self.name = name

    class _Session:
        def __init__(self, _path):
            pass

        def get_inputs(self):
            return [_Spec("input_ids"), _Spec("attention_mask"), _Spec("token_type_ids")]

        def run(self, _outputs, feed):
            ids = feed["input_ids"][0]
            seq = len(ids)
            if seq > gm.LOCAL_MAX_TOKENS:
                # what onnxruntime raised on a 1,721-token doc (2026-11-30)
                raise RuntimeError(
                    f"Non-zero status code returned while running Add node: "
                    f"{seq} by {gm.LOCAL_MAX_TOKENS} cannot be broadcast")
            rec.session_lengths.append(seq)
            rec.session_last_ids.append(ids[-1])
            rows = [[float(1 + (tid % 3)), float(1 + (tid % 5)), 1.0, float(seq % 7)]
                    for tid in ids]
            return [[rows]]

    ort_mod = types.ModuleType("onnxruntime")
    ort_mod.InferenceSession = _Session

    np_mod = types.ModuleType("numpy")
    np_mod.array = lambda x, dtype=None: x
    np_mod.int64 = int

    monkeypatch.setitem(sys.modules, "tokenizers", tok_mod)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort_mod)
    monkeypatch.setitem(sys.modules, "numpy", np_mod)
    return rec


@pytest.fixture
def no_embedder_env(monkeypatch):
    monkeypatch.delenv("MACP_EMBEDDER", raising=False)
    monkeypatch.delenv(gm.LOCAL_MODEL_ENV, raising=False)


def _write_config(root: Path, body: str) -> None:
    (root / ".macp").mkdir(parents=True, exist_ok=True)
    (root / ".macp" / "config.toml").write_text(body, encoding="utf-8")


# -- truncation ---------------------------------------------------------------

def test_long_input_is_cut_to_512_tokens_instead_of_crashing(tmp_path, monkeypatch,
                                                              no_embedder_env):
    """A tokenizer without a truncation API (backstop path): a 1,721-token input
    reaches the session as exactly 512 tokens, closing token kept, and comes back
    as a unit vector — not the broadcast error."""
    rec = _install(monkeypatch, tmp_path / "model")
    monkeypatch.setenv(gm.LOCAL_MODEL_ENV, str(tmp_path / "model"))
    fn, dim = gm._local_backend()

    vec = fn(" ".join(["토큰"] * 1719))   # 1719 body + <s> + </s> = 1,721

    assert len(vec) == dim == HIDDEN
    assert abs(sum(x * x for x in vec) ** 0.5 - 1.0) < 1e-9
    assert rec.session_lengths[-1] == gm.LOCAL_MAX_TOKENS
    assert rec.session_last_ids[-1] == 2, "the closing </s> token must survive the cut"


def test_tokenizer_truncation_is_switched_on_when_available(tmp_path, monkeypatch,
                                                             no_embedder_env):
    rec = _install(monkeypatch, tmp_path / "model", with_truncation_api=True)
    monkeypatch.setenv(gm.LOCAL_MODEL_ENV, str(tmp_path / "model"))
    fn, _dim = gm._local_backend()

    fn(" ".join(["word"] * 3000))

    assert rec.truncation_calls == [{"max_length": gm.LOCAL_MAX_TOKENS}]
    assert rec.session_lengths[-1] == gm.LOCAL_MAX_TOKENS


def test_short_input_is_untouched():
    ids, mask = gm._truncate_encoding([0, 7, 2], [1, 1, 1], gm.LOCAL_MAX_TOKENS)
    assert ids == [0, 7, 2] and mask == [1, 1, 1]
    ids, mask = gm._truncate_encoding(list(range(10)), [1] * 10, 4)
    assert ids == [0, 1, 2, 9] and len(mask) == 4


# -- e5 input prefixes ---------------------------------------------------------

def test_local_fn_prefixes_query_and_passage(tmp_path, monkeypatch, no_embedder_env):
    rec = _install(monkeypatch, tmp_path / "model")
    monkeypatch.setenv(gm.LOCAL_MODEL_ENV, str(tmp_path / "model"))
    fn, _dim = gm._local_backend()

    gm._embed_as(fn, "알람 권한", gm.EMBED_KIND_QUERY)
    gm._embed_as(fn, "알람 권한", gm.EMBED_KIND_PASSAGE)

    assert rec.encoded[-2:] == ["query: 알람 권한", "passage: 알람 권한"]


@pytest.mark.parametrize("name", ["hash", "hash-ko"])
def test_backends_without_prefixes_get_the_text_unchanged(name):
    fn, _dim, _n = gm.resolve_embedder(name=name)
    assert not hasattr(fn, "input_prefixes")
    text = "exact alarm permission 정확한 알람"
    assert list(gm._embed_as(fn, text, gm.EMBED_KIND_QUERY)) == list(fn(text))
    assert list(gm._embed_as(fn, text, gm.EMBED_KIND_PASSAGE)) == list(fn(text))


def test_plain_fake_embedder_sees_raw_text():
    seen: list[str] = []

    def fake(text):
        seen.append(text)
        return [1.0, 0.0]

    gm._embed_as(fake, "raw", gm.EMBED_KIND_QUERY)
    assert seen == ["raw"]


# -- model dir: env or config key ----------------------------------------------

def test_model_dir_from_config_key(tmp_path, monkeypatch, no_embedder_env):
    vault = tmp_path / "vault"
    _write_config(vault, 'embedder = "local"\nembedder_local_model = "/opt/models/e5"\n')
    monkeypatch.chdir(vault)
    assert gm.local_model_dir() == Path("/opt/models/e5")


def test_env_beats_config_key(tmp_path, monkeypatch, no_embedder_env):
    vault = tmp_path / "vault"
    _write_config(vault, 'embedder_local_model = "/opt/models/e5"\n')
    monkeypatch.chdir(vault)
    monkeypatch.setenv(gm.LOCAL_MODEL_ENV, str(tmp_path / "from-env"))
    assert gm.local_model_dir() == tmp_path / "from-env"


def test_relative_config_value_is_vault_relative(tmp_path, monkeypatch, no_embedder_env):
    vault = tmp_path / "vault"
    _write_config(vault, 'embedder_local_model = "models/e5"\n')
    sub = vault / "Notes"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert gm.local_model_dir() == vault.resolve() / "models" / "e5"


def test_no_env_no_key_is_unconfigured(tmp_path, monkeypatch, no_embedder_env):
    vault = tmp_path / "vault"
    _write_config(vault, 'embedder = "hash"\n')
    monkeypatch.chdir(vault)
    assert gm.local_model_dir() is None


def test_resolve_embedder_reads_the_start_vaults_config(tmp_path, monkeypatch,
                                                        no_embedder_env):
    """``recall`` runs from a repo checkout but asks about the vault: with
    ``start=<vault>`` both the ``embedder`` key and the model-dir key come from
    that vault's config, not the cwd."""
    _install(monkeypatch, tmp_path / "model")
    vault = tmp_path / "vault"
    _write_config(vault, f'embedder = "local"\nembedder_local_model = "{tmp_path / "model"}"\n')
    elsewhere = tmp_path / "repo-checkout"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    fn, dim, name = gm.resolve_embedder(start=vault)

    assert (name, dim) == ("local", HIDDEN)
    assert fn.input_prefixes == gm.LOCAL_INPUT_PREFIXES


# -- wiring through the real entry points --------------------------------------

@pytest.fixture
def local_vault(isolated_vault, monkeypatch, tmp_path, no_embedder_env):
    """The tmp vault configured the way a host turns local on: two config lines,
    cwd at the vault root (the maintenance unit's WorkingDirectory)."""
    monkeypatch.setattr(me, "embed_tick", _REAL_EMBED_TICK)
    monkeypatch.setattr(me, "VAULT_ROOT", isolated_vault.root)
    monkeypatch.setattr(me, "DB_PATH", isolated_vault.db_path)
    monkeypatch.setattr(me, "STATE_DIR", tmp_path / "embed-state")
    model_dir = tmp_path / "models" / "e5"
    _write_config(isolated_vault.root,
                  f'embedder = "local"\nembedder_local_model = "{model_dir}"\n')
    monkeypatch.chdir(isolated_vault.root)
    isolated_vault.write("Notes/exact-alarm-note.md",
                         "# Exact alarm\n\nsetAlarmClock needs the exact alarm permission.\n")
    isolated_vault.write("Notes/long-design-note.md",
                         "# Long\n\n" + " ".join(["설계"] * 1800) + "\n")
    return isolated_vault, model_dir


def test_maintenance_tick_embeds_with_the_configured_local_model(local_vault, monkeypatch):
    """embed_tick → embed_vault with NO embedder argument: the config picks local,
    every doc reaches the model as ``passage: …``, the 1,800-word doc does not
    crash the tick, and the index is at the model's dim."""
    vault, model_dir = local_vault
    rec = _install(monkeypatch, model_dir)

    line = me.embed_tick()

    assert line is not None and line.startswith("embed-tick: embedded 2"), line
    assert f"dim={HIDDEN}" in line
    docs = [t for t in rec.encoded if t != "probe"]
    assert docs and all(t.startswith("passage: ") for t in docs), docs
    assert max(rec.session_lengths) == gm.LOCAL_MAX_TOKENS


def test_query_related_uses_the_configured_local_model_with_query_prefix(local_vault,
                                                                         monkeypatch):
    """query_related with NO embedder argument (the brief / related-context call
    shape) builds the local backend from config, sends the task as ``query: …``
    and returns semantic hits from the index the tick built."""
    vault, model_dir = local_vault
    rec = _install(monkeypatch, model_dir)
    assert me.embed_tick() is not None

    con = vault.connect()
    try:
        rec.encoded.clear()
        items = gm.query_related(con, {"slug": "some-task", "title": "exact alarm permission"},
                                 k=5)
    finally:
        con.close()

    queries = [t for t in rec.encoded if t != "probe"]
    assert queries == ["query: " + gm._task_query_text(
        {"slug": "some-task", "title": "exact alarm permission"})]
    assert {i.slug for i in items} >= {"exact-alarm-note", "long-design-note"}
    assert all(i.score.vector > 0 for i in items)


def test_tick_warns_when_local_is_configured_but_deps_are_missing(local_vault, monkeypatch):
    """embedder = local on a python without onnxruntime: one line naming the
    missing library and the install command — not a silent BFS-only."""
    _vault, model_dir = local_vault
    model_dir.mkdir(parents=True)
    (model_dir / "model.onnx").write_bytes(b"\x00")
    (model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "onnxruntime", None)   # None → ImportError

    line = me.embed_tick()

    assert line is not None and line.count("\n") == 0
    assert line.startswith("embed-tick: 임베딩 건너뜀")
    assert "onnxruntime" in line and "uv sync" in line
