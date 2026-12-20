"""gates/gate-wp/pertask.sh against a stub writepath.sh (Task 10 U9): a run the rest of the machine disturbed is set aside and
run again; its quiet rerun takes the record's name, so the judge reads only quiet runs."""

import json
import os
import subprocess

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "gates", "gate-wp", "pertask.sh")

STUB = """#!/bin/sh
# writepath.sh <command> <name> <side> ...: a record and the machine report the counter file's next line names
cmd=$1 name=$2
n=$(($(cat {counter}) + 1)); echo $n > {counter}
cores=$(sed -n "${{n}}p" {cores}); [ -n "$cores" ] || cores=0.2
echo '{{"labels": {{"pt": "c"}}}}' > {logs}/writepath-$cmd-$name.json
echo "{{\\"other_cores\\": $cores}}" > {logs}/writepath-$cmd-$name.machine.json
"""


def run(tmp_path, cores: list[float], tries: int = 3):
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "counter").write_text("0\n")
    (tmp_path / "cores").write_text("\n".join(str(c) for c in cores) + "\n")
    stub = tmp_path / "writepath.sh"
    stub.write_text(STUB.format(counter=tmp_path / "counter", cores=tmp_path / "cores", logs=logs))
    env = {**os.environ, "PERTASK_WRITEPATH": str(stub), "PERTASK_LOGS": str(logs), "QUIET_CORES": "0.6", "QUIET_TRIES": str(tries)}
    r = subprocess.run(["sh", SCRIPT, "c", "vacuum_noop", "--stage", "aa"], capture_output=True, text=True, env=env)
    return r, logs, int((tmp_path / "counter").read_text())


def test_a_disturbed_run_is_set_aside_and_run_again(tmp_path):
    r, logs, calls = run(tmp_path, [1.2, 0.3])
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == 11  # ten A/A runs, the first twice
    kept = logs / "writepath-release_paths-pt-c-vacuum_noop-aa-1-head.machine.json"
    assert json.loads(kept.read_text())["other_cores"] == 0.3
    aside = sorted(p.name for p in (logs / "disturbed").iterdir())
    assert aside == ["try1-writepath-release_paths-pt-c-vacuum_noop-aa-1-head.json", "try1-writepath-release_paths-pt-c-vacuum_noop-aa-1-head.machine.json"]
    assert "disturbed" in r.stdout


def test_a_run_disturbed_every_try_is_kept_and_said(tmp_path):
    r, logs, calls = run(tmp_path, [1.2, 1.1, 0.9], tries=3)
    assert r.returncode == 0 and calls == 12
    assert json.loads((logs / "writepath-release_paths-pt-c-vacuum_noop-aa-1-head.machine.json").read_text())["other_cores"] == 0.9
    assert "kept" in r.stdout and len(list((logs / "disturbed").iterdir())) == 4
