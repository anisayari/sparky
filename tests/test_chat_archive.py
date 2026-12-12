"""A search or download should refer to a single, complete revision of a chat."""
import json
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import chat_import
import harness
import server


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "DATA", str(tmp_path))
    return tmp_path


def save(archive, name, events, updated=1000):
    path = archive / name / "session.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"title": name, "events": events}), encoding="utf-8")
    os.utime(path, (updated, updated))


def search(query):
    reply = []
    handler = SimpleNamespace(query=lambda: {"q": query}, send=lambda *args: reply.append(args))
    server.Handler.search_chats(handler, "")
    assert reply[0][0] == 200
    return reply[0][1]


def test_search_loads_each_saved_file_only_once(archive, monkeypatch):
    for i in range(60):
        save(archive, f"chat-{i:02}", [{"type": "reply", "text": "needle"}], updated=1000 + i // 2)
    reads = Counter()
    read = json.load

    def counted(file, *args, **kwargs):
        reads[file.name] += 1
        return read(file, *args, **kwargs)

    monkeypatch.setattr(json, "load", counted)
    assert search("   ") == [] and not reads
    hits = search("  NEEdle ")
    assert len(hits) == 40
    assert [row["id"] for row in hits[:4]] == ["chat-58", "chat-59", "chat-56", "chat-57"]
    assert sum(reads.values()) == len(reads) == 60


def test_search_survives_damaged_chats_and_skips_internal_events(archive):
    save(archive, "broken", [None, {"type": "user", "text": 1}])
    save(archive, "legacy", None)
    save(archive, "intact", [{"type": "reply", "text": None}, {"type": "user", "text": "Bonjour\n世界"}])
    save(archive, "metadata", [{"type": "sources", "text": "世界"}, {"type": "user", "text": "世界", "hidden": True}])
    hits = search("世界")
    assert [(row["id"], row["snippet"]) for row in hits] == [("intact", "Bonjour 世界")]
    assert search("legac")[0]["snippet"] == "legacy"


def test_hidden_messages_do_not_become_a_generated_title(archive):
    session = harness.Session()
    session.events = [{"type": "user", "hidden": True, "text": "Hidden"}, {"type": "user", "text": "Visible"}]
    session.save()
    assert search("Hidden") == []
    assert search("visible")[0]["title"] == "Visible"


def test_search_matches_unicode_case_variants_and_keeps_context(archive):
    save(archive, "chat", [{"type": "reply", "text": "ß" * 100 + " Straße ✓"}])
    assert search("STRASSE")[0]["snippet"].endswith(" Straße ✓")
    assert "ß" * 55 not in search("STRASSE")[0]["snippet"]


@pytest.fixture
def chat(archive, monkeypatch):
    session = chat_import.restore([{"role": "user", "content": "Bonjour 世界"}])
    monkeypatch.setitem(server.sessions, session.id, session)
    iid = session.add_image(Image.new("RGB", (4, 3), "navy"), "user")
    session.events[0]["images"] = [iid]
    session.history[0]["images"] = [iid]
    session.save()
    return session


def download(chat, fmt):
    reply = []
    handler = SimpleNamespace(query=lambda: {"id": chat.id, "fmt": fmt}, send=lambda *args: reply.append(args))
    server.Handler.export(handler, "")
    assert len(reply) == 1
    return reply[0]


@pytest.mark.parametrize("fmt", ["json", "backup"])
@pytest.mark.parametrize("damage", ["missing", "corrupt", "checksum"])
def test_exports_never_report_success_after_losing_an_image(chat, fmt, damage):
    image = Path(chat.images[1]["path"])
    original = image.read_bytes()
    if damage == "missing":
        image.unlink()
    elif damage == "corrupt":
        image.write_bytes(original[:18])
    else:
        damaged = bytearray(original)
        damaged[original.index(b"IDAT") + 4] ^= 1
        image.write_bytes(damaged)
    result = download(chat, fmt)
    assert result[0] == 409
    error = result[1]
    assert "image" in error["error"].lower()
    assert chat.dir not in str(error)
    assert download(chat, "md")[0] == 200
    image.write_bytes(original)
    result = download(chat, fmt)
    assert result[0] == 200
    restored = chat_import.restore(json.loads(result[1]))
    assert Path(restored.images[1]["path"]).read_bytes() == original
    assert restored.history == chat.history and restored.turns == chat.turns


@pytest.mark.parametrize("fmt", ["json", "backup", "md"])
def test_export_skips_a_turn_in_progress_and_unlocks_before_writing(chat, fmt):
    with chat.lock:
        assert download(chat, fmt)[0] == 409
    unlocked = []
    request = SimpleNamespace(query=lambda: {"id": chat.id, "fmt": fmt},
                              send=lambda *args: unlocked.append((args[0], chat.lock.locked())))
    server.Handler.export(request, "")
    assert unlocked == [(200, False)]


def test_sidebar_ignores_out_of_order_search_and_list_responses():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    html = (Path(__file__).parents[1] / "app" / "index.html").read_text(encoding="utf-8")
    sidebar = html[html.index("let FOLD={}"):html.index("function cvRow(")]
    script = """
const assert=require("node:assert/strict"), pending=[], rendered=[], input={value:"old"};
const box={append:entry=>rendered.push(entry),set innerHTML(html){rendered.length=0}};
const localStorage={getItem(){}}, $=id=>id==="cq"?input:box, tr=s=>s, esc=s=>s, el=()=>null, cvRow=row=>row.id;
const fetch=url=>new Promise(resolve=>pending.push(rows=>resolve({ok:true,json:async()=>rows})));
let loadList;
""" + sidebar + """
(async()=>{
  const first=loadList();
  input.value="latest";
  const second=loadList();
  pending[1]([{id:"fresh"}]);await second;
  pending[0]([{id:"stale"}]);await first;
  assert.deepEqual(rendered.filter(Boolean),["fresh"]);
  input.value="";
  const clearing=loadList();
  input.value="typed during debounce";
  pending[2]([{id:"ignored"}]);await clearing;
  assert.deepEqual(rendered.filter(Boolean),["fresh"]);
})().catch(err=>{console.error(err);process.exit(1)});
"""
    subprocess.run([node, "-e", script], check=True, timeout=10)
