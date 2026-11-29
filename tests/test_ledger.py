from hwc.core.ledger import Ledger


def test_chain_and_tamper(tmp_path):
    led = Ledger(tmp_path, "r1")
    led.append("run_start", {"a": 1})
    led.append("run_end", {"b": 2})
    ok, _ = Ledger.verify(led.path)
    assert ok
    led.path.write_text(led.path.read_text().replace('"a":1', '"a":9'))
    ok, msg = Ledger.verify(led.path)
    assert not ok and "mismatch" in msg


def test_resume_continues_chain(tmp_path):
    Ledger(tmp_path, "r1").append("run_start", {})
    Ledger(tmp_path, "r1").append("run_end", {})
    assert Ledger.verify(tmp_path / "ledger.jsonl")[0]