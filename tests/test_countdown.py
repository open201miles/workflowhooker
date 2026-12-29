import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from workflowhooker import countdown
from workflowhooker.cli import main

ROOT = Path(__file__).resolve().parent.parent
CASES = json.loads((ROOT / "tests" / "fixtures" / "countdown-cases.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNTDOWN_DIR", str(tmp_path))
    monkeypatch.setenv("COUNTDOWN_ID", "run-1")
    return tmp_path


def write(folder, minutes=5.0, ident="run-1", **changes):
    end = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    data = {"schema": "countdown.v1", "id": ident, "name": "review", "owner": "scheduler", "fixed": True,
            "ends_at": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "remaining_ms": None, **changes}
    (folder / f"{ident}.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("case", CASES["valid"], ids=lambda case: case["title"])
def test_shared_valid_cases(case):
    now = datetime.fromisoformat(case["now"].replace("Z", "+00:00"))
    found = countdown.read(json.dumps(case["file"]).encode(), now)
    assert (found.state, found.left_ms, countdown.clock(found.left_ms)) == (
        case["state"], case["left_ms"], case["clock"])


@pytest.mark.parametrize("case", CASES["invalid"], ids=lambda case: case["title"])
def test_shared_invalid_cases(case):
    assert countdown.read(json.dumps(case["file"]).encode(), NOW) is None


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff", b" " * 5000, b"[" * 4000, b'{"schema":NaN}',
                                 b"\xef\xbb\xbf" + json.dumps(CASES["valid"][0]["file"]).encode()])
def test_damaged_files_are_ignored(raw):
    assert countdown.read(raw, NOW) is None


@pytest.mark.parametrize("provider, key", [
    ("claude", "additionalContext"), ("codex", "additionalContext"), ("kimi", "appendToolOutput")])
def test_every_host_gets_the_line_in_its_own_field(folder, capsys, provider, key):
    write(folder)
    assert main(["hook-run", "PostToolUse", "--provider", provider]) == 0
    printed = capsys.readouterr().out
    assert printed.isascii()  # Independent of the console encoding on Windows.
    line = json.loads(printed)["hookSpecificOutput"][key]
    assert line.startswith("\u23f3 Deine Zeitgrenze (review): noch 4:5")


def test_failed_calls_name_their_own_event(folder, capsys):
    write(folder)
    assert main(["hook-run", "PostToolUseFailure"]) == 0
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert output["hookEventName"] == "PostToolUseFailure" and "Zeitgrenze" in output["additionalContext"]


@pytest.mark.parametrize("payload", ["[" * 100_000, '{"n": ' + "9" * 5000 + "}"], ids=["nested", "number"])
def test_unreadable_payload_does_not_matter(folder, capsys, monkeypatch, payload):
    write(folder)
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert main(["hook-run", "PostToolUse"]) == 0
    out, err = capsys.readouterr()
    assert "Zeitgrenze" in out and err == ""


def test_paused_and_expired(folder):
    write(folder, ends_at=None, remaining_ms=61_000)
    assert countdown.limit_line() == "\u23f8\ufe0f Deine Zeitgrenze (review): angehalten, noch 1:01"
    write(folder, minutes=-1)
    assert countdown.limit_line() == "\u23f0 Deine Zeitgrenze (review): abgelaufen"


def test_only_the_own_countdown_is_shown(folder, monkeypatch):
    write(folder, ident="other")
    assert countdown.limit_line() is None
    write(folder)
    (folder / "copy.json").write_bytes((folder / "run-1.json").read_bytes())
    monkeypatch.setenv("COUNTDOWN_ID", "copy")
    assert countdown.limit_line() is None


@pytest.mark.parametrize("ident", ["", "../run-1", "RUN", "missing", "x" * 65])
def test_silent_without_a_usable_countdown(folder, monkeypatch, capsys, ident):
    write(folder)
    monkeypatch.setenv("COUNTDOWN_ID", ident)
    assert main(["hook-run", "PostToolUse"]) == 0
    assert capsys.readouterr() == ("", "")


def test_relative_folder_is_ignored(folder, monkeypatch):
    write(folder)
    monkeypatch.chdir(folder.parent)
    monkeypatch.setenv("COUNTDOWN_DIR", folder.name)
    assert countdown.limit_line() is None


def test_no_message_budget_state_file_or_configuration_is_involved(folder, tmp_path, capsys):
    write(folder)
    broken = tmp_path / "workflowhooker.toml"
    broken.write_text("[mode", encoding="utf-8")
    state = tmp_path / "state"
    for _ in range(5):
        assert main(["--config", str(broken), "--state-dir", str(state), "hook-run", "PostToolUse"]) == 0
        out, err = capsys.readouterr()
        assert "noch" in json.loads(out)["hookSpecificOutput"]["additionalContext"] and err == ""
    assert not state.exists()


@pytest.mark.parametrize("provider, expected", [
    ("claude", ["PostToolUse", "PostToolUseFailure"]), ("codex", ["PostToolUse"]), ("kimi", ["PostToolUse"])])
def test_snippet_registers_only_these_events(capsys, provider, expected):
    assert main(["install-snippet", "--provider", provider, "--variant", "countdown"]) == 0
    hooks = json.loads(capsys.readouterr().out)["hooks"]
    events = [hook["event"] for hook in hooks] if provider == "kimi" else list(hooks)
    assert events == expected
    for event in expected:
        assert f"hook-run {event} --provider {provider}" in json.dumps(hooks)
    assert "matcher" not in json.dumps(hooks)
    # The default snippet stays as it was.
    assert main(["install-snippet", "--provider", provider]) == 0
    assert "PostToolUse" not in capsys.readouterr().out


def test_snippet_for_a_host_without_the_event(capsys):
    assert main(["install-snippet", "--provider", "agy", "--variant", "countdown"]) == 2
    assert "claude, codex" in capsys.readouterr().err


def test_real_process(folder):
    write(folder)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "vendor")])}
    result = subprocess.run([sys.executable, "-S", "-m", "workflowhooker", "hook-run", "PostToolUse"],
                            input=json.dumps({"tool_name": "Bash", "tool_response": "\u533b" * 100_000}).encode(),
                            capture_output=True, env=env, timeout=60, check=False)
    assert result.returncode == 0 and result.stderr == b""
    assert "Zeitgrenze" in json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
