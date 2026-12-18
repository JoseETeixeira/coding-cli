"""Secret redaction (design item b, A5): the copied ReMe patterns, the 3 new patterns, and the writer path."""
from __future__ import annotations

import json
import lzma
import sqlite3

import pytest

from eventlog.redact import MASK, scrub_obj, scrub_text, strip_injected

SECRETS = [
    ("openai", "key sk-proj-abcdefghijklmnop1234 end", "key [REDACTED] end"),
    ("anthropic", "sk-ant-api03-AAAABBBBCCCCDDDD", "[REDACTED]"),
    ("xai", "xai-ABCDEFGHIJKLMNOPQRSTuv", "[REDACTED]"),
    ("github", "ghp_ABCDEFGHIJKLMNOPQRSTUVWX and github_pat_11ABCDEFGHIJKLMNOPQRST_x",
     "[REDACTED] and [REDACTED]"),
    ("gitlab", "glpat-abcdefghijklmnopqrstu", "[REDACTED]"),
    ("aws", "AKIAIOSFODNN7EXAMPLE", "[REDACTED]"),
    ("google", "AIza" + "A" * 35, "[REDACTED]"),
    ("slack", "xoxb-1234567890-abcdef", "[REDACTED]"),
    ("hf", "hf_" + "a" * 34, "[REDACTED]"),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
     "[REDACTED]"),
    ("bearer", "curl -H 'X: Bearer abcdefghijklmnopqrstuvwx'", "curl -H 'X: Bearer [REDACTED]'"),
    ("env", "OPENAI_API_KEY=abcdef123456", "OPENAI_API_KEY=[REDACTED]"),
    ("quoted", '{"password": "hunter2hunter2"}', '{"password": "[REDACTED]"}'),
    ("bare", "url?token=abc123def456&x=1", "url?token=[REDACTED]&x=1"),
]


@pytest.mark.parametrize("name,text,expected", SECRETS, ids=[s[0] for s in SECRETS])
def test_copied_patterns(name, text, expected):
    out, count = scrub_text(text)
    assert out == expected and count >= 1


def test_private_key_block():
    text = "a\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\nAAAA\n-----END OPENSSH PRIVATE KEY-----\nz"
    assert scrub_text(text) == (f"a\n{MASK}\nz", 1)
    assert scrub_text("-----BEGIN RSA PRIVATE KEY-----\nMIIE cut off") == (MASK, 1)


@pytest.mark.parametrize("text,expected", [
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: [REDACTED]"),
    ("authorization: Token abc123def", "authorization: [REDACTED]"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "Authorization: [REDACTED]"),
    ('{"Authorization": "Digest username=x"}', '{"Authorization": "[REDACTED]"}'),
    ("Proxy-Authorization: Basic Zm9vOmJhcg==", "Proxy-Authorization: [REDACTED]"),
])
def test_new_authorization_header(text, expected):
    assert scrub_text(text) == (expected, 1)


@pytest.mark.parametrize("text,expected", [
    ("git clone https://user:s3cretpass@github.com/x.git", "git clone https://user:[REDACTED]@github.com/x.git"),
    ("postgres://app:pa55word@db:5432/main", "postgres://app:[REDACTED]@db:5432/main"),
    ("redis://default:abc@localhost", "redis://default:[REDACTED]@localhost"),
])
def test_new_url_credentials(text, expected):
    assert scrub_text(text) == (expected, 1)


@pytest.mark.parametrize("text,expected", [
    ("Cookie: session=abc123; theme=dark", "Cookie: [REDACTED]"),
    ("set-cookie: sid=xyz; Path=/; HttpOnly", "set-cookie: [REDACTED]"),
    ('"Cookie": "sid=zzz"', '"Cookie": "[REDACTED]"'),
])
def test_new_cookie(text, expected):
    assert scrub_text(text) == (expected, 1)


@pytest.mark.parametrize("text", [
    "Authorization: Bearer ${TOKEN}",
    "Authorization: $AUTH_HEADER",
    "OPENAI_API_KEY=${OPENAI_API_KEY}",
    "https://example.com/path?q=1",
    "ssh://git@github.com/x/y.git",
    "The cookie: it fails when the page loads.",
    "Set the authorization header in the client.",
    "function token_count(text) returns tokens",
    "skill sk-short",
])
def test_no_false_positive(text):
    assert scrub_text(text) == (text, 0)


def test_mask_is_not_counted_twice():
    out, count = scrub_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123")
    assert out == "Authorization: [REDACTED]" and count == 1
    again, count2 = scrub_text(out)
    assert again == out and count2 == 0


def test_scrub_obj_meta():
    meta = {"origin": "/x:1", "headers": {"Authorization": "Basic dXNlcjpwYXNz"},
            "list": ["sk-abcdefghijklmnopqrst", 3]}
    out, count = scrub_obj(meta)
    assert count == 2 and out["origin"] == "/x:1" and out["list"] == [MASK, 3]
    assert out["headers"]["Authorization"] == MASK


def test_strip_injected():
    assert strip_injected('<reme-context a="1">\nx\n</reme-context>\nhello') == "hello"
    assert strip_injected("no tag") == "no tag"


def test_writer_stores_masks_a5(writer, db, make_event):
    planted = ("key sk-ant-api03-PLANTEDPLANTEDPLANTED\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz\n"
               "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY-----")
    meta = {"cmd": "export GH_TOKEN=ghp_ABCDEFGHIJKLMNOPQRSTUVWX"}
    writer.append([make_event(planted, kind="tool_result", meta=meta)])
    conn = sqlite3.connect(db)
    content, meta, redacted = conn.execute("SELECT content, meta, redacted FROM events").fetchone()
    assert "PLANTED" not in content and "abcdefghijklmnop" not in content and "MIIEvQ" not in content
    assert content.count(MASK) == 3 and redacted == 4
    assert "ghp_" not in json.loads(meta)["cmd"]
    # The FTS indexes hold only the masked text.
    assert conn.execute("SELECT count(*) FROM events_tri WHERE content LIKE '%PLANTED%'").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM events_fts WHERE events_fts MATCH 'MIIEvQIBADANBg'").fetchone() == (0,)
    conn.close()


def test_owner_rewrite_masks_a_missed_secret(writer, db, make_event, tmp_path):
    from eventlog.rewrite import rewrite
    missed = "the vault phrase is purple-otter-42"
    writer.append([make_event(missed, session="leak", meta={"note": missed, "doc_key": "k"}),
                   make_event("second message keeps purple-otter-42 too", session="leak"),
                   make_event("unrelated", session="other")])
    writer.close()
    out = str(tmp_path / "new.sqlite")
    result = rewrite(db, out, [1])
    assert result["masked"] == [1]
    result2 = rewrite(out, str(tmp_path / "new2.sqlite"), [2], ["purple-otter-42"])
    final = tmp_path / "new2.sqlite"
    conn = sqlite3.connect(final)
    rows = conn.execute("SELECT id, content, meta FROM events ORDER BY id").fetchall()
    assert rows[0][1].startswith(MASK) and json.loads(rows[0][2]) == {"note": MASK, "doc_key": "k"}
    assert rows[1][1] == f"second message keeps {MASK} too"
    assert rows[2][1] == "unrelated"
    assert conn.execute("SELECT preview FROM sessions WHERE session_id = 'leak'").fetchone()[0].startswith(MASK)
    assert conn.execute("SELECT count(*) FROM events_tri WHERE content LIKE '%otter%'").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'note'").fetchone() == (2,)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE events SET content = 'x' WHERE id = 3")
    conn.close()
    assert b"otter" not in final.read_bytes()  # VACUUM and secure_delete leave no old text
    assert result2["note_id"] == 5


def test_owner_rewrite_masks_the_blob(writer, db, make_event, tmp_path):
    from eventlog.rewrite import rewrite
    path = "/home/u/.claude/projects/p/s/tool-results/toolu_1.txt"
    full = "x" * 70000 + " the vault phrase is purple-otter-42 " + "y" * 70000
    writer.append([make_event("preview", kind="tool_result", session="b", meta={"full_path": path}, full_text=full),
                   make_event("preview", kind="tool_result", session="b", meta={"full_path": path + "2.txt"},
                              full_text=full + " second")])
    writer.close()
    rewrite(db, str(tmp_path / "one.sqlite"), [1], ["purple-otter-42"])
    rewrite(str(tmp_path / "one.sqlite"), str(tmp_path / "two.sqlite"), [2])
    conn = sqlite3.connect(tmp_path / "two.sqlite")
    blobs = {sha: lzma.decompress(data).decode() for sha, data in conn.execute("SELECT sha256, data FROM blobs")}
    metas = [json.loads(m) for (m,) in conn.execute("SELECT meta FROM events WHERE kind = 'tool_result' ORDER BY id")]
    assert blobs[metas[0]["blob_sha256"]] == full.replace("purple-otter-42", MASK)
    assert blobs[metas[1]["blob_sha256"]].startswith(MASK) and len(blobs[metas[1]["blob_sha256"]]) < 100
    assert metas[1]["blob_sha256"] and metas[1]["full_path"] == path + "2.txt"  # ids stay after a whole mask
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE blobs SET bytes = 0")
    conn.close()
