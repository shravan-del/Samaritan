"""
AuditLog: an append-only, SHA-256 hash-chained record of every Guardian
decision, model call and skill execution.

Each entry stores the previous entry's hash, and its own hash covers that
link, so editing, deleting or reordering any entry breaks verify_chain().
"""

import hashlib
import json
import threading

import pytest

from samaritan.security.audit import AuditLog

GENESIS = "0" * 64


def fill(log, n=5):
    for i in range(n):
        log.log(role="attorney", action=f"action_{i}", outcome="success", details={"i": i})


def entry_hash(entry):
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- #
#  Entries are written and chained                                             #
# --------------------------------------------------------------------------- #

def test_entry_contains_the_logged_fields():
    entry = AuditLog().log("paralegal", "skill_execute", "success", {"skill": "calendar"})
    assert entry["seq"] == 0
    assert (entry["role"], entry["action"], entry["outcome"]) == ("paralegal", "skill_execute", "success")
    assert entry["details"] == {"skill": "calendar"}
    assert isinstance(entry["timestamp"], float)


def test_entries_form_a_hash_chain_from_genesis():
    log = AuditLog()
    fill(log, 4)
    entries = log.get_entries()[::-1]  # get_entries is newest-first
    assert [e["seq"] for e in entries] == [0, 1, 2, 3]
    assert entries[0]["prev_hash"] == GENESIS
    for prev, cur in zip(entries, entries[1:]):
        assert cur["prev_hash"] == prev["hash"]
    for e in entries:
        assert e["hash"] == entry_hash(e)


def test_untouched_chain_verifies():
    log = AuditLog()
    fill(log, 50)
    assert log.verify_chain() == (True, None)
    assert log.get_summary()["chain_valid"] is True


def test_empty_log_verifies():
    assert AuditLog().verify_chain() == (True, None)


def test_filters_and_summary():
    log = AuditLog()
    log.log("attorney", "guardian_check", "block")
    log.log("paralegal", "skill_denied", "denied")
    log.log("attorney", "skill_execute", "success")
    assert [e["action"] for e in log.get_entries(role_filter="attorney")] == ["skill_execute", "guardian_check"]
    assert log.get_summary()["by_outcome"] == {"block": 1, "denied": 1, "success": 1}


# --------------------------------------------------------------------------- #
#  Tampering is detected                                                       #
# --------------------------------------------------------------------------- #

def test_editing_an_entry_is_detected():
    log = AuditLog()
    fill(log)
    log._entries[2]["outcome"] = "denied"  # e.g. hide that a skill ran
    assert log.verify_chain() == (False, "Chain broken at entry 2 (seq=2)")


def test_deleting_an_entry_is_detected():
    log = AuditLog()
    fill(log)
    del log._entries[2]
    valid, error = log.verify_chain()
    assert not valid and "entry 2" in error


def test_reordering_entries_is_detected():
    log = AuditLog()
    fill(log)
    log._entries[1], log._entries[2] = log._entries[2], log._entries[1]
    assert log.verify_chain()[0] is False


# --------------------------------------------------------------------------- #
#  Persistence                                                                 #
# --------------------------------------------------------------------------- #

def test_entries_are_appended_to_disk_as_json_lines(tmp_path):
    path = tmp_path / "audit_log.jsonl"
    log = AuditLog(persist_path=str(path))
    fill(log, 3)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert lines == log.get_entries()[::-1]


def test_chain_continues_across_a_restart(tmp_path):
    path = str(tmp_path / "audit_log.jsonl")
    fill(AuditLog(persist_path=path), 3)

    reopened = AuditLog(persist_path=path)
    entry = reopened.log("attorney", "after_restart", "success")

    assert entry["seq"] == 3
    assert reopened.verify_chain() == (True, None)


def test_editing_the_file_on_disk_is_detected(tmp_path):
    path = tmp_path / "audit_log.jsonl"
    fill(AuditLog(persist_path=str(path)), 3)
    lines = path.read_text().splitlines()
    edited = json.loads(lines[1])
    edited["role"] = "admin"
    lines[1] = json.dumps(edited)
    path.write_text("\n".join(lines) + "\n")

    assert AuditLog(persist_path=str(path)).verify_chain() == (False, "Chain broken at entry 1 (seq=1)")


# --------------------------------------------------------------------------- #
#  Known bugs and limits                                                       #
# --------------------------------------------------------------------------- #

def test_chain_still_verifies_after_the_memory_cap_rolls_over():
    # Regression: verify_chain used to expect the first retained entry to link
    # to genesis, so the chain read as "broken" forever once the cap was hit.
    log = AuditLog(max_memory_entries=3)
    fill(log, 5)
    assert [e["seq"] for e in log._entries] == [2, 3, 4]
    assert log.verify_chain() == (True, None)


def test_tampering_is_still_detected_after_the_memory_cap_rolls_over():
    log = AuditLog(max_memory_entries=3)
    fill(log, 5)
    log._entries[1]["outcome"] = "denied"
    assert log.verify_chain() == (False, "Chain broken at entry 1 (seq=3)")


def test_concurrent_writes_reach_disk_in_chain_order(tmp_path):
    # Regression: log() used to write to disk after releasing its lock, so a
    # second writer could overtake the first and the file failed verification.
    path = str(tmp_path / "audit_log.jsonl")
    log = AuditLog(persist_path=path)
    write = log._persist_entry
    first_hashed, second_written = threading.Event(), threading.Event()

    def slow_first_write(entry):
        # Pause the writer of entry 0 after it is hashed and give entry 1 up to
        # a second to overtake it. With the lock held during the write, it can't.
        if entry["seq"] == 0:
            first_hashed.set()
            second_written.wait(timeout=1)
        write(entry)
        if entry["seq"] == 1:
            second_written.set()

    log._persist_entry = slow_first_write
    writer = threading.Thread(target=log.log, args=("attorney", "first", "success"))
    writer.start()
    first_hashed.wait(timeout=1)
    log.log("attorney", "second", "success")
    writer.join()

    assert AuditLog(persist_path=path).verify_chain() == (True, None)


@pytest.mark.xfail(reason="LIMITATION: the chain has no secret key, so anyone who can write the file can recompute every hash")
def test_rewriting_history_with_recomputed_hashes_is_detected():
    log = AuditLog()
    fill(log, 3)
    prev = GENESIS
    for e in log._entries:  # change an outcome, then re-chain everything
        e["outcome"] = "denied"
        e["prev_hash"] = prev
        e["hash"] = prev = entry_hash(e)
    assert log.verify_chain()[0] is False
