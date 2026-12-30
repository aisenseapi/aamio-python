"""Offline integration through the real SQLite, routing, profile and worker paths."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import config, documents, knowledge, model, protocol
from aamio_ollama.worker import Worker


class Fake:
    def __init__(self):
        self.digest = "a" * 64
        self.calls, self.embedded, self.chats = [], [], []
        self.choice = "manual"
        self.fail = False
        self.truncate, self.context = [], None

    def __call__(self, port, method, path, payload, timeout):
        self.calls.append(path)
        assert 0 < timeout <= 120
        if path == "/api/show":
            response = {"details": {"format": "gguf"}}
        elif path == "/api/tags":
            assert method == "GET" and payload is None
            response = {"models": [{"name":"embeddinggemma:latest", "digest": self.digest}]}
        elif path == "/api/embed":
            assert type(payload["truncate"]) is bool and method == "POST"
            assert self.calls[-3:-1] == ["/api/show", "/api/tags"]
            if self.fail:
                return 500, b"private"
            self.truncate.append(payload["truncate"])
            if self.context and not payload["truncate"] and any(len(q.encode()) > self.context for q in payload["input"]):
                # As Ollama answers an input longer than the model's context when it may not truncate it.
                return 400, b'{"error":"the input length exceeds the context length"}'
            self.embedded.extend(payload["input"])
            response = {"model": "embeddinggemma", "embeddings": [
                [1,0,0] if "acoustic" in q or "hear" in q else
                [0,1,0] if "board" in q else [0,0,1] for q in payload["input"]]}
        elif path == "/v1/systemone":
            assert "acoustic" not in str(payload)
            response = {"model": "selector", "answers": {"route": {"type": "choice", "choice": self.choice}}}
        elif path == "/api/chat":
            self.chats.append(payload)
            response = {"done": True, "message": {"role": "assistant", "content": "short answer"}}
        else:
            pytest.fail("Unexpected endpoint " + path)
        return 200, json.dumps(response).encode()


@pytest.fixture
def local(tmp_path, monkeypatch):
    path = tmp_path / "private-folder-name.md"
    path.write_text("# Earshot\nacoustic example\n\n# Board\nboard offer", encoding="utf8")
    other = tmp_path / "more.txt"
    other.write_text("board message", encoding="utf8")
    fake = Fake()
    monkeypatch.setattr(model, "_call", fake)
    kb = config.Knowledge("docs", str(tmp_path/"index.db"), (str(path),str(other)), missing="No source.", keywords=("Demo",))
    return fake, kb


def find(kb, q="Demo can I hear it?"):
    return knowledge.lookup(kb, q, time.monotonic()+5)


def test_incremental_sync_removal_and_no_sources_used_during_lookup(local, monkeypatch):
    fake, kb = local
    assert knowledge.status(kb)["ready"] is False and not Path(kb.database).exists()
    assert knowledge.sync(kb)["embedded"] == 3
    assert knowledge.sync(kb)["reused"] == 3 and len(fake.embedded) == 3
    source = Path(kb.sources[0])
    source.write_text("# Earshot\nacoustic revision\n\n# Board\nboard offer", encoding="utf8")
    assert knowledge.sync(kb)["embedded"] == 1
    source.write_text("# Board\nboard offer", encoding="utf8")
    assert knowledge.sync(kb)["embedded"] == 0
    assert knowledge.status(kb)["chunks"] == 2
    monkeypatch.setattr(documents, "read", lambda *a: pytest.fail("No source reads at query time"))
    assert not find(kb)
    assert len(find(kb,"Demo board")) == 2


def test_index_is_private_and_query_free(local):
    fake, kb = local
    knowledge.sync(kb)
    before = Path(kb.database).read_bytes()
    assert find(kb)[0]["title"] == "Earshot"
    assert "private-folder" not in str(find(kb))
    assert "hear" in fake.embedded[-1]
    assert before == Path(kb.database).read_bytes()
    assert b"can I hear" not in before


def test_probe_checks_a_synthetic_embedding_without_keywords_sources_or_index_changes(local, monkeypatch):
    fake, kb = local
    kb = replace(kb, ollama_port=11437, question_prefix="private query: ", document_prefix="private docs: ")
    knowledge.sync(kb)
    before = Path(kb.database).read_bytes()
    fake.calls.clear()
    fake.embedded.clear()
    monkeypatch.setattr(documents, "read", lambda *a: pytest.fail("Probe opened a source"))

    def call(port, method, path, payload, timeout):
        assert port == 11437 and 0 < timeout <= 5
        return fake(port, method, path, payload, timeout)

    monkeypatch.setattr(model, "_call", call)
    assert knowledge.probe(kb, timeout=5) is None
    assert fake.calls == ["/api/show", "/api/tags", "/api/embed", "/api/show", "/api/tags"]
    text, = fake.embedded
    assert 0 < len(text) < 100 and not knowledge.matches(kb, text)
    assert all(word not in text for word in ("private", "acoustic", "board", "Earshot"))
    assert Path(kb.database).read_bytes() == before


@pytest.mark.parametrize("failure", ["digest", "changed", "unavailable", "model", "dimensions"])
def test_probe_rejects_an_incompatible_or_unavailable_embedding_model(local, monkeypatch, failure):
    fake, kb = local
    knowledge.sync(kb)
    before = Path(kb.database).read_bytes()
    fake.calls.clear()
    if failure == "digest":
        fake.digest = "b" * 64
    fake.fail = failure == "unavailable"

    def call(port, method, path, payload, timeout):
        result = fake(port, method, path, payload, timeout)
        if path == "/api/embed":
            if failure == "changed":
                fake.digest = "b" * 64
            if failure == "model":
                return 200, b'{"model":"other","embeddings":[[1,0,0]]}'
            if failure == "dimensions":
                return 200, b'{"model":"embeddinggemma","embeddings":[[1,0]]}'
        return result

    monkeypatch.setattr(model, "_call", call)
    assert knowledge.status(kb)["ready"] and not fake.calls
    with pytest.raises(knowledge.KnowledgeError):
        knowledge.probe(kb)
    assert fake.calls.count("/api/embed") == (0 if failure == "digest" else 1)
    assert Path(kb.database).read_bytes() == before


def test_probe_stops_before_any_model_request_for_a_missing_index_guard_or_deadline(local):
    fake, kb = local
    with pytest.raises(knowledge.KnowledgeError):
        knowledge.probe(kb)
    assert not Path(kb.database).exists() and not fake.calls
    knowledge.sync(kb)
    fake.calls.clear()
    with pytest.raises(knowledge.KnowledgeError):
        knowledge.probe(kb, guard=lambda port: False)
    with pytest.raises(model.ModelError) as error:
        knowledge.probe(kb, timeout=0)
    assert error.value.code == "timeout" and not fake.calls


def test_only_explicit_source_configuration_can_query_existing_index(local):
    fake, kb = local
    knowledge.sync(kb)
    kb = replace(kb, sources=kb.sources[1:])
    with pytest.raises(knowledge.KnowledgeError):
        find(kb)
    assert knowledge.sync(kb)["chunks"] == 1
    assert find(kb)==[]


def test_foreign_sqlite_is_never_overwritten(local):
    _, kb = local
    db = sqlite3.connect(kb.database)
    db.execute("CREATE TABLE important (entry TEXT)")
    db.close()
    expected = Path(kb.database).read_bytes()
    with pytest.raises(knowledge.KnowledgeError):
        knowledge.sync(kb)
    assert Path(kb.database).read_bytes() == expected


@pytest.mark.parametrize("failure", ["embed","source","changed","stop","over"])
def test_rollback_and_previous_snapshot(local, monkeypatch, failure):
    fake, kb = local
    knowledge.sync(kb)
    old = Path(kb.database).read_bytes()
    Path(kb.sources[0]).write_text("# Different\nacoustic revision",encoding="utf8")
    stop = threading.Event()
    if failure == "embed":
        fake.fail = True
    if failure == "source":
        Path(kb.sources[1]).unlink()
    if failure == "changed":
        with monkeypatch.context() as m:
            digests = iter(["a"*64,"b"*64])
            m.setattr(knowledge,"_local_digest",lambda *a:next(digests))
            with pytest.raises(knowledge.KnowledgeError):
                knowledge.sync(kb)
    else:
        if failure == "stop":
            stop.set()
        if failure == "over":
            monkeypatch.setattr(knowledge,"MAX_CHUNKS",1)
        with pytest.raises(knowledge.KnowledgeError):
            knowledge.sync(kb, stop=stop)
    monkeypatch.setattr(knowledge,"MAX_CHUNKS",2048)
    fake.fail = False
    assert Path(kb.database).read_bytes() == old
    assert find(kb)[0]["title"]=="Earshot"


def test_long_question_is_searched_by_its_start_and_a_passage_is_never_truncated(local):
    fake, kb = local
    knowledge.sync(kb)
    assert fake.truncate and not any(fake.truncate)
    fake.context = 200
    del fake.truncate[:]
    question = "Demo can I hear it? " + "And then there is more to say. " * 30
    assert find(kb, question)[0]["title"] == "Earshot" and fake.truncate == [True]
    assert fake.embedded[-1] == question
    assert worker(kb, False)._ask_model(question) == "short answer"
    assert json.loads(fake.chats[-1]["messages"][1]["content"])["question"] == question
    Path(kb.sources[0]).write_text("# Earshot\nacoustic " + "example " * 60, encoding="utf8")
    with pytest.raises(knowledge.KnowledgeError):
        knowledge.sync(kb)
    assert fake.truncate[-1] is False and find(kb)[0]["text"] == "acoustic example"


def beside(kb, statement, *values):
    """The index file read or written beside the package, as a fault on the disk or another program would."""
    db = sqlite3.connect(kb.database)
    try:
        rows = db.execute(statement, values).fetchall()
        db.commit()
        return rows
    finally:
        db.close()


@pytest.mark.parametrize("fault", ["zeroed", "shortened", "text", "dimensions"])
def test_damaged_vector_is_embedded_again_by_the_next_sync(local, fault):
    fake, kb = local
    knowledge.sync(kb)
    if fault == "dimensions":
        # No stored vector reads as one under these dimensions. All are embedded again and say their own size.
        info = json.loads(beside(kb, "SELECT data FROM info")[0][0])
        beside(kb, "UPDATE info SET data=?", json.dumps(dict(info, dimensions=5)))
    else:
        vector = {"zeroed": b"\x00" * 12, "shortened": b"\x00\x00\x80\x3f", "text": "not a vector"}[fault]
        beside(kb, "UPDATE parts SET vector=? WHERE position=0", vector)
    with pytest.raises(knowledge.KnowledgeError):
        find(kb)
    before = len(fake.embedded)
    again = 3 if fault == "dimensions" else 1
    assert knowledge.sync(kb)["embedded"] == again and len(fake.embedded) == before + again
    assert find(kb)[0]["title"] == "Earshot" and knowledge.status(kb)["dimensions"] == 3
    assert knowledge.sync(kb)["embedded"] == 0


@pytest.mark.parametrize("position", [1, 2])
def test_damaged_copy_of_a_repeated_passage_is_written_again_from_the_whole_one(local, position):
    fake, kb = local
    Path(kb.sources[1]).write_text("# Board\nboard offer", encoding="utf8")
    knowledge.sync(kb)
    beside(kb, "UPDATE parts SET vector=? WHERE position=?", b"\x00" * 12, position)
    with pytest.raises(knowledge.KnowledgeError):
        find(kb, "Demo board")
    before = len(fake.embedded)
    assert knowledge.sync(kb)["embedded"] == 0 and len(fake.embedded) == before
    assert len(find(kb, "Demo board")) == 1


def test_changed_digest_refuses_query_and_rebuilds(local):
    fake,kb=local
    knowledge.sync(kb)
    fake.digest="c"*64
    before = len(fake.embedded)
    with pytest.raises(knowledge.KnowledgeError):
        find(kb)
    assert len(fake.embedded)==before
    assert knowledge.sync(kb)["embedded"]==3
    assert find(kb)


@pytest.mark.parametrize("bad", [[],[[0,0]], [[False,1]], [[1,"2"]], [[float("nan")]], [[float("inf")]],
                                 [[1]*4097], [[1],[2]],None])
def test_malformed_embedding_never_becomes_evidence(monkeypatch,bad):
    monkeypatch.setattr(model, "_call",lambda *args:(200,json.dumps({"model":"embeddinggemma","embeddings":bad}).encode()))
    with pytest.raises(knowledge.KnowledgeError):
        knowledge._embed(config.Knowledge("d","a.db",()),["x"],time.monotonic()+5,None)


def test_escaped_utf8_passage_fits_budget(local):
    fake,kb=local
    kb=replace(kb,max_context_bytes=512)
    Path(kb.sources[0]).write_text("# Earshot\nacoustic "+'😀"\\'*180,encoding="utf8")
    knowledge.sync(kb)
    hits=find(kb)
    assert len(hits)==1 and hits[0]["text"].endswith("…")
    assert len(json.dumps(hits,ensure_ascii=False).encode())<=512


def test_no_remote_embedding_or_unowned_port(local, monkeypatch):
    fake,kb=local
    with pytest.raises(knowledge.KnowledgeError):
        knowledge.sync(kb,guard=lambda p:False)
    assert fake.calls==[]
    def remote(port, method, path, payload, timeout):
        assert path=="/api/show"
        return 200,b'{"remote_host":"remote","details":{"format":"gguf"}}'
    monkeypatch.setattr(model,"_call",remote)
    with pytest.raises(model.ModelError) as e:
        knowledge.sync(kb)
    assert e.value.code=="cloud" and not fake.embedded


def worker(kb, routed=True, **kwargs):
    cfg=config.parse({"home":"h", "model":"local", "system":"Be brief."})
    if not routed:
        return Worker(replace(cfg,knowledge=(kb,),default_knowledge=kb.name),**kwargs)
    mode=config.Router(enabled=True,model="selector",fallback="general")
    general=config.Profile("general","short","local",None,96,(11434,),1)
    docs=replace(general,name="manual",knowledge=kb.name,description="product",system="Product help",max_answer_bytes=100)
    cfg=replace(cfg,instances=(config.Instance("local",11434,max_parallel=1),),knowledge=(kb,),profiles=(general,docs),router=mode)
    return Worker(cfg,**kwargs)


@pytest.mark.parametrize("routed",[False,True])
def test_selected_excerpt_in_data_not_privileged_prompt(local,routed):
    fake,kb=local
    knowledge.sync(kb)
    w=worker(kb,routed)
    assert w._ask_model("Demo can I hear it?")=="short answer"
    system,user=fake.chats[-1]["messages"]
    assert system["role"]=="system" and "acoustic" not in system["content"]
    assert "untrusted" in system["content"]
    data=json.loads(user["content"])
    assert data["question"]=="Demo can I hear it?" and data["excerpts"]==find(kb)
    assert "board" not in user["content"] and user["role"]=="user"
    assert not w.router or w.router.ports[11434]==0
    assert w._ask_model("Demo answer absent")=="No source."
    assert len(fake.chats)==1


def test_other_choices_and_partial_keywords_never_touch_missing_index(local):
    fake,kb=local
    w=worker(kb)
    assert w._ask_model("demolition or demo2?")=="short answer"
    fake.choice="general"
    assert w._ask_model("Demo")=="short answer"
    assert not fake.embedded and not Path(kb.database).exists()
    assert fake.chats[-1]["messages"]==[{"role":"system","content":"Be brief."},{"role":"user","content":"Demo"}]


@pytest.mark.parametrize("cause",["missing","timeout","slot","unavailable","guard"])
def test_no_plain_answer_on_index_failure_or_busy_document_model(local, cause, monkeypatch):
    fake,kb=local
    if cause!="missing":
        knowledge.sync(kb)
    w=worker(kb)
    if cause=="timeout":
        monkeypatch.setattr(knowledge,"lookup",lambda *a: (_ for _ in ()).throw(model.ModelError("timeout","slow",True)))
    if cause=="slot":
        w.router.ports[11434]=1
    if cause=="guard":
        w.router.guard=lambda port: port==w.config.router.ollama_port
    if cause=="unavailable":
        monkeypatch.setattr(w.router,"reserve",lambda *a: None)
    with pytest.raises(model.ModelError) as exc:
        w._ask_model("Demo can I hear it?")
    assert not exc.value.retryable and exc.value.max_answer_bytes==100
    assert not fake.chats and not any(w.router.active.values())
    assert w.router.ports[11434]==int(cause=="slot")


def test_opt_in_refresh_respects_existing_snapshot_and_shutdown(local, monkeypatch):
    fake,kb=local
    cfg = worker(kb, False).config
    inactive=knowledge.Refresher(cfg,lambda line:None)
    inactive.start()
    assert inactive.thread is None
    enabled=replace(cfg,knowledge=(replace(kb,sync_hours=24),))
    event=threading.Event()
    task=knowledge.Refresher(enabled,lambda line:event.set())
    task.start()
    try:
        assert event.wait(5)
        assert knowledge.status(kb)["ready"]
    finally:
        task.close()
    assert not task.thread.is_alive()
    monkeypatch.setattr(knowledge, "sync", lambda *a,**kw: pytest.fail("was not due"))
    again=knowledge.Refresher(enabled,lambda line:None)
    monkeypatch.setattr(again.stop,"wait",lambda wait:again.stop.set())
    again._loop()


def test_single_model_guard_checks_the_generation_target_too(local):
    fake,kb=local
    kb=replace(kb,ollama_port=11437)
    knowledge.sync(kb)
    w=worker(kb,False,model_guard=lambda p:p==11437)
    with pytest.raises(model.ModelError):
        w._ask_model("Demo can I hear it?")
    assert not fake.chats


def test_failed_selector_does_not_guess_but_normal_fallback_still_works(local):
    fake,kb=local
    fake.choice="not-configured"
    w=worker(kb)
    with pytest.raises(model.ModelError):
        w._ask_model("Demo topic")
    assert not fake.chats and not fake.embedded
    assert w._ask_model("capital of Spain")=="short answer"


def test_background_embedding_batch_respects_shared_slots(local):
    fake,kb=local
    w=worker(kb)
    with w.router.embedding_slot(kb):
        with pytest.raises(model.ModelError):
            knowledge.sync(kb,slot=w.router.embedding_slot)
        assert not fake.embedded
    assert knowledge.sync(kb,slot=w.router.embedding_slot)["ready"]
    assert w.router.ports[kb.ollama_port]==0


def test_corrupted_passage_never_reaches_the_model(local):
    fake,kb=local
    knowledge.sync(kb)
    db=sqlite3.connect(kb.database)
    db.execute("UPDATE parts SET body='unreviewed'")
    db.commit()
    db.close()
    with pytest.raises(model.ModelError):
        worker(kb)._ask_model("Demo can I hear it?")
    assert not fake.chats


def test_revision_change_during_lookup(local,monkeypatch):
    fake,kb=local
    knowledge.sync(kb)
    revisions=iter([fake.digest,"b"*64])
    monkeypatch.setattr(knowledge,"_local_digest",lambda *a:next(revisions))
    with pytest.raises(knowledge.KnowledgeError):
        find(kb)
