"""aamio guide verify, against testdata/guide_vectors.json and against servers of the test's own.

The file is made by tests/make_guide_vectors.py with signatures by OpenSSL, and aamio-js is held to it too, so a guide one
client verifies or refuses is verified or refused alike by the other. The rest is what a file of cases cannot show: how a
file is fetched, how a name is looked up, what is written beside the home, and what the command prints.

Nothing here asks aamio.at, another domain or Verifyum. The servers listen on this machine alone, and AAMIO_HOME, HOME and
USERPROFILE point into the test's own folder.
"""

import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SOURCE = os.path.join(ROOT, "src")
sys.path.insert(0, SOURCE)

from aamio import cli, dnstxt, ed448, guide  # noqa: E402

with open(os.path.join(ROOT, "testdata", "guide_vectors.json"), "rb") as handle:
    VECTORS = json.loads(handle.read().decode("utf-8"))
CASES = {case["name"]: case for case in VECTORS["cases"]}
THREE = (guide.GUIDE, guide.SIGNED, guide.LINK)


class World:
    """What a check reaches for, from one case: the files, the TXT records and the clock. asked is every address in turn."""

    def __init__(self, case):
        self.case, self.asked = case, []
        self.files = {**VECTORS["files"], **case.get("files", {})}
        self.records = {**VECTORS["dns"], **case.get("dns", {})}

    def fetch(self, url, most):
        self.asked.append(url)
        words = self.files[url]
        if words is None:
            raise ValueError("HTTP 404")
        data = words.encode("utf-8")
        assert len(data) <= most
        return data

    def txt(self, name):
        found = self.records[name]
        if found is None:
            raise dnstxt.Unanswered("%s: no answer in time" % name)
        return [value.encode("utf-8") for value in found]


@pytest.fixture
def world(monkeypatch):
    def put(case):
        made = World(case)
        monkeypatch.setattr(guide, "KEYS", VECTORS["keys"])
        monkeypatch.setattr(guide, "NEWEST", tuple(case.get("newest", VECTORS["newest"])))
        monkeypatch.setattr(guide, "AGAIN_SECONDS", 0)
        monkeypatch.setattr(guide, "clock", lambda: case.get("clock", VECTORS["clock"]))
        monkeypatch.setattr(guide, "fetch", made.fetch)
        monkeypatch.setattr(dnstxt, "txt", made.txt)
        return made
    return put


def remembered(home, names):
    folder = guide.folder_of(str(home))
    os.makedirs(folder)
    for name in names:
        with open(os.path.join(folder, name), "wb"):
            pass


def statuses(answer):
    return {path: one["status"] for path, one in answer.get("files", {}).items()}


@pytest.mark.parametrize("case", VECTORS["cases"], ids=list(CASES))
def test_every_case_ends_as_it_has_to(world, tmp_path, case):
    made = world(case)
    if "known" in case:
        remembered(tmp_path / "home", case["known"])
    answer = guide.verify(str(tmp_path / "home"), everything=case.get("all", False))
    assert (answer["status"], answer.get("error_code")) == (case["status"], case.get("error_code")), answer
    if answer["status"] != "verified":
        assert answer["error"] and not answer["error"].endswith(".") and answer["fix"].endswith("."), answer
    if "matching" in case:
        assert answer["dns"]["matching"] == case["matching"]
    if "expect_files" in case:
        assert statuses(answer) == case["expect_files"]
    assert ("files" in answer) == (case["status"] == "verified" or case.get("error_code") in ("file_changed", "file_unavailable", "files_unclear"))
    # Only what was wrong is looked at twice: what could not be had is not, and neither is a guide that has run out.
    assert made.asked.count(guide.ORIGIN + guide.GUIDE) == (2 if case["status"] == "invalid" else 1)
    assert not (tmp_path / "home").exists(), "no home is made"
    folder = guide.folder_of(str(tmp_path / "home"))
    kept = set(os.listdir(folder)) if os.path.exists(folder) else set()
    whole = "files" in answer or answer.get("error_code") == "guide_conflict"
    assert kept - set(case.get("known", [])) <= ({"%d-%s" % (answer["revision"], answer["package_id"])} if whole else set()), "nothing but a verified guide is remembered"
    assert not whole or "%d-%s" % (answer["revision"], answer["package_id"]) in kept


def test_this_client_carries_what_was_released():
    assert {"keys": guide.KEYS, "newest": list(guide.NEWEST)} == VECTORS["released"]


@pytest.mark.parametrize("row", VECTORS["signatures"], ids=[row["name"] for row in VECTORS["signatures"]])
def test_ed448_says_what_it_has_to_of_every_signature(row):
    assert ed448.verify(*(bytes.fromhex(row[name]) for name in ("key", "message", "signature"))) is row["valid"]


# The whole answer, and what a person sees of it.

FIRST = """Guide verified

  Revision      7
  Signatures    Ed448 (2/3)
  DNS           5/5 domains
  Verifyum      Finalized (+137s)
  Valid until   2028-02-19"""


def test_the_answer_and_the_words_for_it(world, tmp_path):
    world(CASES["with the three files it names"])
    home = str(tmp_path / "home")
    answer = guide.verify(home, everything=True)
    digests = {path: answer["files"][path]["sha256"] for path in answer["files"]}
    assert list(answer) == ["status", "revision", "issued_at", "valid_until", "signatures", "dns", "verifyum", "package_id", "history", "files"]
    assert list(digests) == [*THREE, *guide.FILES] and all(len(value) == 64 for value in digests.values())
    assert answer["signatures"] == {"algorithm": "Ed448", "valid": 2, "keys": 3, "by": ["k1", "k2"]}
    assert answer["dns"] == {"matching": 5, "needed": 3, "domains": dict.fromkeys(guide.DOMAINS, "match")}
    assert answer["verifyum"] == {"status": "finalized", "proof": "https://70123456789abcdefghjkmnpqr.verifyum.com/", "block_time": "2027-01-15T08:02:17Z", "seconds": 137}
    assert answer["issued_at"] == "2027-01-15T08:00:00Z" and answer["valid_until"] == "2028-02-19T08:00:00Z"
    assert answer["history"] == {"first": True, "saved": True, "folder": home + "-guide"}
    assert guide.told(answer) == FIRST + "\n  Files         6/6 verified"
    assert guide.told(answer, terminal=True) == "\u2713 " + FIRST + "\n  Files         6/6 verified"
    again = guide.verify(home)
    assert again["history"]["first"] is False and guide.told(again) == FIRST


def test_both_kinds_of_trouble_with_the_files_are_told(world, tmp_path):
    world(CASES["one changed and one not there"])
    answer = guide.verify(str(tmp_path / "home"), everything=True)
    assert answer["error"] == "not the file the guide names: https://aamio.at/llms-full.txt, and could not be fetched: https://aamio.at/api.md (HTTP 404)"


@pytest.mark.parametrize("name, head", [("the text a byte longer", "Guide not verified"), ("long after", "Guide expired"), ("not there: /llms.txt", "Guide could not be checked")])
def test_a_guide_that_fails_is_told_in_three_lines(world, tmp_path, name, head):
    world(CASES[name])
    answer = guide.verify(str(tmp_path / "home"))
    first, empty, said, fix = guide.told(answer, terminal=True).split("\n")
    assert (first, empty, fix) == ("\u2717 " + head, "", "  " + answer["fix"]) and said.lower() == "  %s." % answer["error"].lower()


def test_a_file_that_fails_is_told_under_what_was_verified(world, tmp_path):
    world(CASES["a file it names, changed"])
    told = guide.told(guide.verify(str(tmp_path / "home"), everything=True))
    assert told == FIRST.replace("Guide verified", "Not every file verified") + """
  Files         5/6 verified

  Not the file the guide names: https://aamio.at/api.md.
  The guide itself is verified. Do not follow a file that is not."""


def test_a_second_look_does_not_take_the_first_ones_note_for_an_older_check(world, tmp_path):
    made = world(CASES["a file it names, changed"])
    answer = guide.verify(str(tmp_path / "home"), True)
    assert made.asked.count(guide.ORIGIN + guide.GUIDE) == 2 and answer["error_code"] == "file_changed"
    assert answer["history"]["first"] is True and answer["history"]["saved"] is True
    assert guide.verify(str(tmp_path / "home"), True)["history"]["first"] is False


def test_which_domains_were_quiet_is_said(world, tmp_path):
    world(CASES["two domains, two with none and one with other keys"])
    answer = guide.verify(str(tmp_path / "home"))
    assert answer["dns"]["domains"] == {"aamio.at": "match", "aamio.no": "none", "aamio.pl": "differs", "aamio.org": "match", "aamio.la": "none"}
    assert answer["error"].endswith("No record came from aamio.no, aamio.la") and "Do not follow" not in answer["fix"]
    world(CASES["two domains, and three that do not answer"])
    assert guide.verify(str(tmp_path / "home"))["dns"]["domains"]["aamio.la"] == "unanswered"


# Two editions, one after the other.

def test_a_guide_put_out_between_two_of_its_files_is_fetched_again(world, tmp_path):
    made = world(CASES["the text a byte longer"])
    first = made.fetch

    def fetch(url, most):
        data = first(url, most)
        if url.endswith(guide.LINK):
            made.files = VECTORS["files"]
        return data
    guide.fetch = fetch
    assert guide.verify(str(tmp_path / "home"))["status"] == "verified"
    assert made.asked.count(guide.ORIGIN + guide.GUIDE) == 2


def test_a_newer_guide_refuses_the_older_one_from_then_on(world, tmp_path):
    home = str(tmp_path / "home")
    world(CASES["the guide, its signatures and its proof"])
    assert guide.verify(home)["status"] == "verified"
    remembered_there = os.listdir(guide.folder_of(home))
    with open(os.path.join(guide.folder_of(home), "8-" + "c" * 64), "wb"):
        pass
    answer = guide.verify(home)
    assert answer["error_code"] == "guide_older" and "revision 7" in answer["error"] and "revision 8" in answer["error"]
    assert guide.verify(str(tmp_path / "other"))["status"] == "verified", "another home has a memory of its own"
    assert len(remembered_there) == 1


def test_a_conflict_is_remembered_after_one_of_the_two_is_gone(world, tmp_path):
    home = tmp_path / "home"
    remembered(home, ["7-" + "a" * 64])
    world(CASES["the guide, its signatures and its proof"])
    for _ in range(2):
        assert guide.verify(str(home))["error_code"] == "guide_conflict"
    assert len(os.listdir(guide.folder_of(str(home)))) == 2


def test_many_checks_at_once_leave_one_note(world, tmp_path):
    world(CASES["the guide, its signatures and its proof"])
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(guide.verify(str(tmp_path / "home")))) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [answer["status"] for answer in answers] == ["verified"] * 12 and all(answer["history"]["saved"] for answer in answers)
    folder = guide.folder_of(str(tmp_path / "home"))
    names = os.listdir(folder)
    assert len(names) == 1
    with open(os.path.join(folder, names[0]), encoding="ascii") as handle:
        note = json.load(handle)
    assert note == {"revision": 7, "package_id": answers[0]["package_id"], "shake256": note["shake256"], "verified_at": "2027-01-15T09:00:00Z"}


# A memory that cannot be read, or not be written.

def test_a_memory_that_cannot_be_read_verifies_nothing(world, tmp_path):
    made = world(CASES["the guide, its signatures and its proof"])
    (tmp_path / "home-guide").write_bytes(b"a file where the folder goes")
    answer = guide.verify(str(tmp_path / "home"))
    assert (answer["status"], answer["error_code"]) == ("unavailable", "history_unreadable") and str(tmp_path / "home-guide") in answer["error"]
    assert made.asked == [], "and nothing is asked of the network for it"


@pytest.mark.parametrize("step, error", [("folder", PermissionError), ("note", PermissionError), ("folder", FileExistsError)],
                         ids=["the folder", "the note", "a link to nowhere where the folder goes"])
def test_a_memory_that_cannot_be_written_is_said(world, tmp_path, monkeypatch, step, error):
    world(CASES["the guide, its signatures and its proof"])

    def full(*_, **__):
        raise error(1, "no")
    if step == "folder":
        monkeypatch.setattr(guide.storage, "make_private_dir", full)
    else:
        monkeypatch.setattr(guide, "open", full, raising=False)
    answer = guide.verify(str(tmp_path / "home"))
    folder = str(tmp_path / "home-guide")
    assert answer["status"] == "verified" and answer["history"] == {"first": True, "saved": False, "folder": folder, "error": error.__name__}
    assert guide.told(answer) == FIRST + "\n\n  %s could not be written (%s), so the next check cannot tell an older guide from this one." % (folder, error.__name__)


# How a file is fetched.

class Answers:
    """A server on this machine that gives every connection the same bytes, and keeps what it was asked."""

    def __init__(self, *parts, pause=0):
        self.asked, self.parts, self.pause = [], parts, pause
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = "http://127.0.0.1:%d/llms.txt" % self.socket.getsockname()[1]
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            with connection:
                try:
                    self.asked.append(connection.recv(65536).decode("latin-1"))
                    for part in self.parts:
                        connection.sendall(part)
                        time.sleep(self.pause)
                    connection.shutdown(socket.SHUT_WR)
                    connection.settimeout(5)
                    connection.recv(1)
                except OSError:
                    pass


@pytest.fixture
def answers(monkeypatch):
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    made = []

    def start(*parts, **more):
        made.append(Answers(*parts, **more))
        return made[-1]
    yield start
    for server in made:
        server.socket.close()


def test_a_file_comes_whole_and_is_asked_for_plainly(answers):
    server = answers(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nSet-Cookie: a=b\r\n\r\nhe\r\nj")
    assert guide.fetch(server.url, 5) == b"he\r\nj" and guide.fetch(server.url, 5) == b"he\r\nj"
    for asked in server.asked:
        head = asked.lower()
        assert head.startswith("get /llms.txt http/1.1\r\n") and "accept-encoding: identity\r\n" in head
        assert "cookie:" not in head and "authorization:" not in head


def test_a_file_in_chunks_is_a_whole_file(answers):
    server = answers(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhe\r\n", b"3\r\nj\r\n\r\n", b"0\r\n\r\n")
    assert guide.fetch(server.url, 10) == b"hej\r\n"


@pytest.mark.parametrize("name, parts, said", [
    ("moved", [b"HTTP/1.1 302 Found\r\nLocation: https://aamio.la/llms.txt\r\nContent-Length: 0\r\n\r\n"], "HTTP 302"),
    ("not there", [b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\n\r\nno"], "HTTP 404"),
    ("a range", [b"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-1/5\r\nContent-Length: 2\r\n\r\nhe"], "HTTP 206"),
    ("a range called whole", [b"HTTP/1.1 200 OK\r\nContent-Range: bytes 0-1/5\r\nContent-Length: 2\r\n\r\nhe"], "HTTP 200"),
    ("another success", [b"HTTP/1.1 203 Non-Authoritative\r\nContent-Length: 2\r\n\r\nhe"], "HTTP 203"),
    ("cut short", [b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhe"], "a part of the file"),
    ("cut short in chunks", [b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhe"], "IncompleteRead"),
    ("no length at all", [b"HTTP/1.1 200 OK\r\n\r\nhej"], "an answer that cannot be read as the file it is"),
    ("packed", [b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 3\r\n\r\nhej"], "an answer that cannot be read as the file it is"),
    ("nothing in it", [b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"], "a part of the file"),
    ("too long", [b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n" + b"x" * 11], "more than 10 bytes"),
    ("no HTTP", [b"SSH-2.0-x\r\n"], "BadStatusLine"),
    ("nothing", [], "RemoteDisconnected"),
])
def test_what_is_not_a_whole_file_is_none(answers, name, parts, said):
    with pytest.raises(ValueError) as refused:
        guide.fetch(answers(*parts).url, 10)
    assert str(refused.value) == said


@pytest.mark.parametrize("name, start, drop", [
    ("in the file", b"HTTP/1.1 200 OK\r\nContent-Length: 900\r\n\r\n", b"x"),
    ("in its head", b"HTTP/1.1 200 OK\r\nX-Slow: ", b"x"),
    ("between two pieces", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;x=", b"x"),
    ("after the last piece", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n0\r\nX: ", b"x"),
    ("in answers before the answer", b"", b"HTTP/1.1 100 Continue\r\n\r\n"),
])
def test_a_server_that_never_ends_is_left(answers, monkeypatch, name, start, drop):
    monkeypatch.setattr(guide, "WHOLE_SECONDS", 1, raising=False)
    slow = answers(start, *[drop] * 400, pause=0.05)
    began = time.monotonic()
    with pytest.raises(ValueError) as refused:
        guide.fetch(slow.url, 1000)
    assert str(refused.value) == "no whole file in 1 seconds" and time.monotonic() - began < 5


def test_a_silent_server_is_left(answers, monkeypatch):
    monkeypatch.setattr(guide, "REQUEST_SECONDS", 1)
    began = time.monotonic()
    with pytest.raises(ValueError) as refused:
        guide.fetch(answers(b"", pause=30).url, 1000)
    assert str(refused.value) == "TimeoutError" and time.monotonic() - began < 5


def test_a_first_address_with_nobody_there_leaves_time_for_the_next(answers, monkeypatch):
    monkeypatch.setattr(guide, "REQUEST_SECONDS", 1)
    server, connect = answers(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nhej"), socket.create_connection

    def second(address, timeout, *more):
        time.sleep(timeout + 0.1)       # what the library waits at an address before it takes the next one
        return connect(address, timeout, *more)
    monkeypatch.setattr(socket, "create_connection", second)
    assert guide.fetch(server.url, 10) == b"hej"


def test_a_server_that_has_not_ended_does_not_hold_the_command(answers):
    slow = answers(b"HTTP/1.1 200 OK\r\nX-Slow: ", *[b"x"] * 600, pause=0.1)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from aamio import guide; guide.WHOLE_SECONDS = 1\n"
            "try:\n    guide.fetch(sys.argv[2], 10)\nexcept ValueError as error:\n    print(error)")
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-B", "-c", code, SOURCE, slow.url], capture_output=True, text=True, timeout=50)
    assert (done.returncode, done.stdout.strip(), done.stderr) == (0, "no whole file in 1 seconds", "") and time.monotonic() - began < 20


def test_nobody_there_is_said_in_a_word():
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
    with pytest.raises(ValueError) as refused:
        guide.fetch("http://127.0.0.1:%d/llms.txt" % port, 10)
    assert str(refused.value) in ("ConnectionRefusedError", "TimeoutError")


# How a name is looked up, where this client asks the name server itself.

NAME = "k1._aamio-sign.aamio.at"


def written(name):
    return b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split(".")) + b"\0"


def record(value, name=b"\xc0\x0c", kind=16, group=1):
    data = value if kind != 16 else b"".join(bytes([len(part)]) + part for part in value)
    return name + struct.pack(">HHIH", kind, group, 300, len(data)) + data


def answered(query, *records, flags=0x8180, count=None):
    return query[:2] + struct.pack(">HHHHH", flags, 1, len(records) if count is None else count, 0, 0) + query[12:] + b"".join(records)


class NameServer:
    """A name server on this machine, over UDP and TCP at one port. reply makes the answers for one question."""

    def __init__(self, reply, over_tcp=None):
        self.asked = []
        for _ in range(50):
            self.tcp = socket.create_server(("127.0.0.1", 0))
            self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                self.udp.bind(self.tcp.getsockname())
                break
            except OSError:
                self.udp.close()
                self.tcp.close()
        self.address = self.tcp.getsockname()

        def udp():
            while True:
                try:
                    query, sender = self.udp.recvfrom(4096)
                    self.asked.append(("udp", query))
                    for answer in reply(query):
                        self.udp.sendto(answer, sender)
                except OSError:
                    return

        def tcp():
            while True:
                try:
                    connection, _ = self.tcp.accept()
                    with connection:
                        query = connection.recv(4096)[2:]
                        self.asked.append(("tcp", query))
                        for part in over_tcp(query):
                            connection.sendall(part)
                except OSError:
                    return
        for run in (udp, tcp):
            threading.Thread(target=run, daemon=True).start()


@pytest.fixture
def name_server():
    made = []

    def start(*given, **more):
        made.append(NameServer(*given, **more))
        return made[-1]
    yield start
    for server in made:
        server.udp.close()
        server.tcp.close()


def test_a_name_is_asked_for_once_and_its_strings_are_joined(name_server):
    server = name_server(lambda query: [answered(query, record([b"v=aamio1; ", b"pk=abc"]))])
    assert dnstxt.ask(NAME, [server.address]) == [b"v=aamio1; pk=abc"]
    assert [how for how, _ in server.asked] == ["udp"] and server.asked[0][1][12:] == written(NAME) + b"\0\x10\0\x01"
    numbers = set()
    for _ in range(8):
        dnstxt.ask(NAME, [server.address])
        numbers.add(server.asked[-1][1][:2])
    assert len(numbers) > 4, "every question has a number of its own"


@pytest.mark.parametrize("name, records, found", [
    ("two records", [record([b"one"]), record([b"two"])], [b"one", b"two"]),
    ("no record", [], []),
    ("a record with nothing in it", [record([b""])], [b""]),
    ("the name written out", [record([b"one"], name=written(NAME))], [b"one"]),
    ("the name in capitals", [record([b"one"], name=written(NAME.upper()))], [b"one"]),
    ("a record of another kind beside it", [record([b"one"]), record(b"\x7f\0\0\x01", kind=1)], [b"one"]),
    ("somebody else's record beside it", [record([b"one"]), record([b"two"], name=written("k1.aamio.example"))], [b"one"]),
    ("an alias, and what it leads to", [record(written("k1.aamio.example"), kind=5), record([b"one"], name=written("k1.aamio.example"))], []),
    ("an alias beside the record", [record(written("k1.aamio.example"), kind=5), record([b"one"])], []),
])
def test_only_what_stands_at_the_name_itself_counts(name_server, name, records, found):
    assert dnstxt.ask(NAME, [name_server(lambda query: [answered(query, *records)]).address]) == found


def test_no_such_name_has_no_record(name_server):
    assert dnstxt.ask(NAME, [name_server(lambda query: [answered(query, flags=0x8183)]).address]) == []


def test_an_answer_too_long_for_udp_is_asked_for_over_tcp(name_server):
    def over_tcp(query):
        whole = answered(query, record([b"x" * 200] * 4))
        return struct.pack(">H", len(whole)) + whole[:7], whole[7:]
    server = name_server(lambda query: [answered(query, flags=0x8380)], over_tcp)
    assert dnstxt.ask(NAME, [server.address]) == [b"x" * 800]
    assert [how for how, _ in server.asked] == ["udp", "tcp"]


def test_answers_to_other_questions_are_passed_over(name_server):
    def reply(query):
        other = bytes([query[0] ^ 1]) + query[1:]
        return [b"", b"x", answered(other, record([b"forged"])), answered(query, record([b"real"]))]
    assert dnstxt.ask(NAME, [name_server(reply).address]) == [b"real"]


@pytest.mark.parametrize("name, reply", [
    ("a server that is not well", lambda query: [answered(query, flags=0x8182)]),
    ("a server that will not", lambda query: [answered(query, flags=0x8185)]),
    ("the question sent back", lambda query: [query]),
    ("an answer to another name", lambda query: [query[:2] + struct.pack(">HHHHH", 0x8180, 1, 0, 0, 0) + written("k2._aamio-sign.aamio.at") + query[-4:]]),
    ("fewer records than it says", lambda query: [answered(query, record([b"one"]), count=2)]),
    ("a record that ends in the middle", lambda query: [answered(query, record([b"one"])[:-2])]),
    ("a string longer than its record", lambda query: [answered(query, b"\xc0\x0c" + struct.pack(">HHIH", 16, 1, 300, 3) + b"\x09ab")]),
    ("a name that goes in a ring", lambda query: [answered(query, record([b"one"], name=struct.pack(">H", 0xC000 | len(query))))]),
    ("a name with a label of no known kind", lambda query: [answered(query, record([b"one"], name=b"\x80\0"))]),
    ("a name with more labels than a name can have", lambda query: [answered(query, record([b"one"], name=b"\x01a" * 128 + b"\0"))]),
    ("nothing after the head", lambda query: [query[:2] + struct.pack(">HHHHH", 0x8180, 1, 1, 0, 0)]),
])
def test_an_answer_that_is_none_is_not_no_record(name_server, name, reply):
    good = name_server(lambda query: [answered(query, record([b"one"]))])
    with pytest.raises(dnstxt.Unanswered):
        dnstxt.ask(NAME, [name_server(reply).address])
    assert dnstxt.ask(NAME, [name_server(reply).address, good.address]) == [b"one"], "the next server is asked"


def test_silence_ends(name_server, monkeypatch):
    monkeypatch.setattr(dnstxt, "TRY_SECONDS", 0.2)
    monkeypatch.setattr(dnstxt, "TOTAL_SECONDS", 0.5)
    silent = name_server(lambda query: [])
    began = time.monotonic()
    with pytest.raises(dnstxt.Unanswered):
        dnstxt.ask(NAME, [silent.address])
    assert time.monotonic() - began < 3
    good = name_server(lambda query: [answered(query, record([b"one"]))])
    assert dnstxt.ask(NAME, [silent.address, good.address]) == [b"one"]


def test_the_name_servers_are_those_of_the_machine(tmp_path):
    conf = tmp_path / "resolv.conf"
    conf.write_text("# nameserver 192.0.2.9\n; nameserver 192.0.2.8\noptions timeout:1\nnameserver 192.0.2.1\n nameserver\t2001:db8::1 # one\n"
                    "nameserver\nnameservers 192.0.2.7\nnameserver 192.0.2.2\nnameserver 192.0.2.3\n")
    assert dnstxt._servers(str(conf)) == [("192.0.2.1", 53), ("2001:db8::1", 53), ("192.0.2.2", 53)]
    assert dnstxt._servers(str(tmp_path / "none")) == [("127.0.0.1", 53)]


@pytest.mark.skipif(os.name != "nt", reason="Windows' own list of records")
def test_windows_list_of_records_is_read_as_it_lies():
    import ctypes

    record_type = dnstxt._record_type()

    def listed(*rows):
        made = []
        for name, kind, section, strings in rows:
            size = ctypes.sizeof(record_type) + ctypes.sizeof(ctypes.c_wchar_p) * max(0, len(strings) - 1)
            space = ctypes.create_string_buffer(size)
            one = ctypes.cast(space, ctypes.POINTER(record_type)).contents
            one.name, one.kind, one.flags, one.count = name, kind, section, len(strings)
            values = ctypes.cast(ctypes.byref(one, record_type.strings.offset), ctypes.POINTER(ctypes.c_wchar_p))
            for i, value in enumerate(strings):
                values[i] = value
            if made:
                made[-1][1].next = ctypes.pointer(one)
            # values holds the strings: let go of, and the records point at nothing.
            made.append((space, one, values))
        return dnstxt._listed(ctypes.pointer(made[0][1]) if made else ctypes.POINTER(record_type)(), NAME)
    assert listed((NAME, 16, 1, ["v=aamio1; ", "pk=abc"]), (NAME.upper() + ".", 16, 1, ["two"])) == [b"v=aamio1; pk=abc", b"two"]
    assert listed((NAME, 16, 2, ["of another part"]), ("k2.aamio.at", 16, 1, ["another's"]), (NAME, 1, 1, [])) == []
    assert listed((NAME, 5, 1, []), (NAME, 16, 1, ["one"])) == [] and listed() == []


# The command.

RUN = """
import json, sys
from aamio import cli, dnstxt, guide
vectors, name = json.load(open(sys.argv.pop(1), encoding="utf-8")), sys.argv.pop(1)
case = next(case for case in vectors["cases"] if case["name"] == name)
files, records = {**vectors["files"], **case.get("files", {})}, {**vectors["dns"], **case.get("dns", {})}
def fetch(url, most):
    if files[url] is None:
        raise ValueError("HTTP 404")
    return files[url].encode("utf-8")
guide.KEYS, guide.NEWEST, guide.AGAIN_SECONDS = vectors["keys"], case.get("newest", vectors["newest"]), 0
def txt(name):
    if records[name] is None:
        raise dnstxt.Unanswered(name)
    return [value.encode("utf-8") for value in records[name]]
guide.clock, guide.fetch, dnstxt.txt = lambda: case.get("clock", vectors["clock"]), fetch, txt
sys.exit(cli.main())
"""


def command(place, *words, case="the guide, its signatures and its proof", **given):
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("AAMIO_") and name.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")
           and not name.lower().endswith("_proxy")}
    env.update(PYTHONPATH=SOURCE, PYTHONDONTWRITEBYTECODE="1", AAMIO_HOME=str(place / "default-home"), HOME=str(place / "user"), USERPROFILE=str(place / "user"),
               HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", **given)
    done = subprocess.run([sys.executable, "-c", RUN, os.path.join(ROOT, "testdata", "guide_vectors.json"), case, *words], capture_output=True, env=env, cwd=str(place), timeout=120)
    return done.returncode, done.stdout.decode("utf-8").replace("\r\n", "\n"), done.stderr.decode("utf-8")


@pytest.mark.parametrize("case, code", [("the guide, its signatures and its proof", 0), ("signatures: a bit changed in the second", 1), ("long after", 3), ("not there: /llms.txt", 4)])
def test_the_exit_code_is_the_status(tmp_path, case, code):
    for words in (["guide", "verify", "--json"], ["guide", "verify"]):
        exit_code, said, error = command(tmp_path, *words, case=case)
        assert (exit_code, error) == (code, "")
        if "--json" in words:
            assert guide.EXITS[json.loads(said)["status"]] == code
        else:
            assert said.startswith({0: "Guide verified", 1: "Guide not verified", 3: "Guide expired", 4: "Guide could not be checked"}[code] + "\n\n  "), "no mark goes into a pipe"
    assert not (tmp_path / "default-home").exists() and os.path.exists(tmp_path / "default-home-guide") == (code == 0)


def test_all_and_the_home_given(tmp_path):
    code, said, _ = command(tmp_path, "--home", str(tmp_path / "mine"), "guide", "verify", "--all")
    assert code == 0 and said == FIRST + "\n  Files         6/6 verified\n"
    assert sorted(os.listdir(tmp_path)) == ["mine-guide"]


def test_the_service_in_use_is_not_asked_for_the_guide(tmp_path):
    assert command(tmp_path, "guide", "verify", AAMIO_HOST="http://127.0.0.1:9", AAMIO_BOARD="http://127.0.0.1:9")[0] == 0
    code, said, error = command(tmp_path, "--host", "https://aamio.la", "guide", "verify")
    assert (code, said) == (2, "") and "takes no --host" in error


@pytest.mark.parametrize("words", [["guide"], ["guide", "read"], ["guide", "verify", "https://aamio.la/llms.txt"], ["guide", "verify", "--host"]])
def test_other_words_are_wrong_use(tmp_path, words):
    code, said, error = command(tmp_path, *words)
    assert code == 2 and said == "" and error
    assert os.listdir(tmp_path) == []


def test_the_help_says_what_it_is_and_is_not(capsys):
    for words in (["guide", "--help"], ["guide", "verify", "--help"]):
        with pytest.raises(SystemExit) as done:
            cli.main(words)
        assert done.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "nobody permission to act" in said and "0 for verified, 1 for invalid, 3 for expired and 4 when it could not be checked" in said
