"""The README's examples must run exactly as written (what a new user copies first)."""

import contextlib
import io
import re
import shlex
from pathlib import Path

from assertion_ledger.cli import main
from assertion_ledger.policy import parse_policy

README = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")


def _blocks(lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", README, re.DOTALL)


def test_python_quickstart_runs_and_prints_what_it_promises(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # the quickstart writes ledger.db in the working directory
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(_blocks("python")[0], {})  # noqa: S102 - our own README
    text = out.getvalue()
    assert text.startswith("RESOLVED 89000 signed_contracts\n")
    assert "hubspot_crm says 99000 but signed_contracts (winner) says 89000" in text


def test_policy_example_is_a_valid_policy():
    yaml_block = next(b for b in _blocks("yaml") if "policy_version" in b)
    policy = parse_policy(yaml_block)
    assert policy.sources["agents"].propose_only


def test_shell_quickstart_commands_work(tmp_path):
    shell = next(b for b in _blocks("bash") if "policy activate" in b)
    db = f"sqlite:///{tmp_path}/cli.db"
    outputs = []
    for line in shell.replace("\\\n", " ").splitlines():
        args = shlex.split(line, comments=True)  # "#" inside quotes is kept
        if not args:
            continue
        assert args[0] == "assertion-ledger"
        out = io.StringIO()
        assert main(["--db", db, *args[1:]], out=out) == 0, line
        outputs.append(out.getvalue())
    assert any(o.startswith("RESOLVED 89000 (from signed_contracts)") for o in outputs)
