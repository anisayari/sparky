"""Portable backups must round-trip without partial resources or leftover drafts."""

import base64
import copy
import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import chat_import
import config
import harness
import server


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "DATA", str(tmp_path))
    raw = io.BytesIO()
    Image.new("RGB", (4, 3), "navy").save(raw, "PNG")
    return {
        "format": "sparky-chat", "version": 1,
        "meta": {"title": "Résumé 東京", "folder": "Essais", "pinned": True},
        "images": {"1": {"kind": "user", "png": base64.b64encode(raw.getvalue()).decode()}},
        "history": [{"role": "user", "text": "Résumé", "images": [1]}],
        "events": [{"type": "user", "text": "Résumé", "images": [1]},
                   {"type": "project", "id": "test", "path": "img.png", "asset": 1, "version": 1}],
        "projects": {"test": {"title": "Démo", "files": {"a.txt": "été"}, "assets": {"img.png": 1}, "version": 1}},
        "turns": [[0, 0]],
    }


@pytest.mark.parametrize("where", ["history", "user", "project", "asset", "generated", "ref", "parent", "mask", "capture"])
def test_missing_image_references_stop_restore_before_writing(native, where, tmp_path):
    if where == "history":
        native["history"][0]["images"] = [2]
    elif where == "user":
        native["events"][0]["images"] = [2]
    elif where == "project":
        native["projects"]["test"]["assets"]["img.png"] = 2
    elif where == "asset":
        native["events"][1]["asset"] = 2
    elif where == "generated":
        native["events"].append({"type": "image", "id": 2})
    elif where == "ref":
        native["events"].append({"type": "image", "id": 1, "refs": [2]})
    elif where == "parent":
        native["images"]["1"]["parent"] = 2
    elif where == "mask":
        native["events"][0]["maskFor"] = 2
    elif where == "capture":
        native["events"].append({"type": "cresult", "image": 2})
    original = copy.deepcopy(native)
    with pytest.raises(ValueError):
        chat_import.restore(native)
    assert native == original and not list(tmp_path.iterdir())


@pytest.mark.parametrize("fmt", ["json", "backup"])
def test_missing_index_or_truncated_end_prevents_a_false_success(native, fmt):
    session = chat_import.restore(native)
    metadata = session.images.pop(1)
    assert server.Handler._export_bytes(session, fmt)[0] == 409
    assert server.Handler._export_bytes(session, "md")[0] == 200
    session.images[1] = metadata
    image = Path(metadata["path"])
    raw = image.read_bytes()
    for partial in (raw[:-1], raw[:-4], raw[:-1] + b"\x00"):
        image.write_bytes(partial)
        assert server.Handler._export_bytes(session, fmt)[0] == 409
        with pytest.raises(ValueError):
            chat_import.verify_png(partial)
    image.write_bytes(raw)
    code, payload, *_ = server.Handler._export_bytes(session, fmt)
    assert code == 200
    restored = chat_import.restore(json.loads(payload))
    loaded = harness.Session.load(restored.id)
    assert loaded.meta == session.meta
    assert loaded.history == session.history and loaded.events == session.events
    assert loaded.projects == session.projects and loaded.turns == session.turns
    assert Path(loaded.images[1]["path"]).read_bytes() == raw


def test_interrupted_import_removes_only_the_new_directory(native, tmp_path, monkeypatch):
    previous = chat_import.restore(native)

    def interrupted(session):
        assert (Path(session.dir) / "import_1.png").is_file()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(harness.Session, "save", interrupted)
        with pytest.raises(KeyboardInterrupt):
            chat_import.restore(native)
    assert list(tmp_path.iterdir()) == [Path(previous.dir)]
    assert harness.Session.load(previous.id).events == previous.events


@pytest.mark.parametrize("problem", [OSError, KeyboardInterrupt])
def test_checkpoint_recovery_retries_without_copying_private_text(native, monkeypatch, problem):
    session = chat_import.restore(native)
    folder = Path(session.dir)
    path = folder / "session.json"
    initial = json.loads(path.read_bytes())
    initial["checkpoint"] = True
    config.write_json(str(path), initial)
    before = path.read_bytes()
    files = set(folder.iterdir())

    def unavailable(*args):
        raise problem

    with monkeypatch.context() as patch:
        patch.setattr(config.os, "replace", unavailable)
        with pytest.raises(problem):
            harness.Session.load(session.id)
    assert path.read_bytes() == before and set(folder.iterdir()) == files
    recovered = harness.Session.load(session.id)
    assert recovered.events[-1]["status"] == "interrupted"
    assert harness.Session.load(session.id).events == recovered.events
    assert not json.loads(path.read_bytes())["checkpoint"]


def test_import_storage_error_does_not_disclose_a_local_name(native, monkeypatch, tmp_path):
    def fail(*args):
        raise OSError("private-local-folder")

    monkeypatch.setattr(harness.Session, "save", fail)
    replies = []
    handler = SimpleNamespace(body=lambda: {"data": native}, send=lambda *args: replies.append(args))
    server.Handler.import_chat(handler, "")
    assert len(replies) == 1 and replies[0][0] >= 500
    assert "private-local-folder" not in repr(replies)
    assert not list(tmp_path.iterdir())


def test_serialization_failure_keeps_the_previous_json_without_a_partial_copy(tmp_path):
    target = tmp_path / "session.json"
    previous = {"events": [{"type": "reply", "text": "écrit"}]}
    config.write_json(target, previous)
    with pytest.raises(TypeError):
        config.write_json(target, {"events": previous["events"], "invalid": object()})
    assert json.loads(target.read_bytes()) == previous
    assert list(tmp_path.iterdir()) == [target]


def test_unknown_format_never_creates_a_silent_empty_downgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "DATA", str(tmp_path))
    archive = {"format": "sparky-chat", "messages_v2": [{"body": "important"}]}
    for version in (2, 0, None, "1", True):
        with pytest.raises(ValueError):
            chat_import.restore({**archive, "version": version})
    assert not list(tmp_path.iterdir())


def test_legacy_archive_keeps_working_without_a_version(native):
    del native["version"]
    session = chat_import.restore(native)
    assert session.events == native["events"]
    assert session.projects == native["projects"]


def test_import_ui_keeps_newer_navigation_and_unsent_drafts_private():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    html = (Path(__file__).parents[1] / "app" / "index.html").read_text(encoding="utf-8")
    navigation = html[html.index("let navigation=0;"):html.index("blank=function(eph)", html.index("let navigation=0;"))]
    handler = html[html.index("$('impBtn').onclick"):html.index("// ---------- workspace: assistants")]
    script = """
const assert = require("node:assert/strict");
const input = {}, button = {}, $ = id => id === "impFile" ? input : button;
const ta = {value: "", focus(){}}, pend = [], pfiles = [], opened = [], alerts = [], requests = [];
let SID = null, busy = false, mask = null, refreshed = 0, loading = false, onState = () => {};
const document = {body:{classList:{contains:()=>loading, add(){loading=true}, remove(){loading=false}}}};
const configWrites = new Map(), HELLO = "", log = {}, localStorage = {setItem(_,sid){opened.push(sid)}};
const noop = ()=>{}, upd=noop, setEph=noop, resetArts=noop, renderTools=noop, down=noop, CFG0=()=>({});
let open_, CFG, T, UIDX, VERS, TBASE;
const fetch = async () => ({ok:true, json:async()=>{ onState(); return {events:[]}; }});
const tr = text => text, alert = text => alerts.push(text);
const loadList = () => ++refreshed;
const post = (url, body) => new Promise(resolve => requests.push(resolve));
const ack = id => ({ok:true, status:200, json:async()=>({id})});
async function start(){
  input.files = [{text: async () => "{}"}];
  const done = input.onchange();
  await Promise.resolve();
  return {done, answer:requests.shift()};
}
""" + navigation + handler + """
(async()=>{
  const first = await start(), latest = await start();
  latest.answer(ack("20261212-120000-bbbb")); await latest.done;
  first.answer(ack("20261212-120000-aaaa")); await first.done;
  assert.deepEqual(opened,["20261212-120000-bbbb"]);
  const changed = await start();
  ++navigation;
  changed.answer(ack("20261212-120000-cccc")); await changed.done;
  for(const change of [()=>ta.value="draft", ()=>pend.push("image"), ()=>pfiles.push("document"),
                       ()=>mask={}, ()=>busy=true, ()=>loading=true]){
    const pending = await start();
    change();
    pending.answer(ack("20261212-120000-dddd")); await pending.done;
    ta.value=""; pend.length=pfiles.length=0; mask=null; busy=loading=false;
  }
  assert.deepEqual(opened,["20261212-120000-bbbb"]);
  assert.ok(refreshed>=8);
  const started = await start();
  onState=()=>ta.value="typed while loading";
  started.answer(ack("20261212-120000-eeee")); await started.done;
  assert.equal(ta.value,"typed while loading");
  assert.equal(SID,"20261212-120000-bbbb");
  assert(!loading);
  alerts.length=0;
  input.files = [{text: async () => "private-content"}];
  await input.onchange();
  for(const response of [{ok:false,status:400}, {ok:false,status:413}, {ok:false,status:500}, ack(undefined), ack("private-content")]){
    const item = await start();
    item.answer({...response, json:response.json||(()=>({error:"private-content"}))});
    await item.done;
  }
  assert.equal(alerts.length,6);
  assert.match(alerts[2], /volumineuse/);
  assert(!alerts.join().includes("private-content"));
  assert.deepEqual(opened,["20261212-120000-bbbb"]);
  assert.equal(input.value,"");
})().catch(err=>{console.error(err);process.exit(1)});
"""
    subprocess.run([node, "-"], input=script, text=True, encoding="utf-8", check=True, timeout=12)
