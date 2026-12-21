"""bench.machine: the rest of the machine's CPU during a run, from ps snapshots before and after it (Task 10 U9)."""

import io
import json
import sys

from bench import machine

BEFORE = """  100     1   1:00.00 /usr/libexec/corespotlightd
  200     1   0:10.00 /Applications/Vivaldi.app/Contents/MacOS/Vivaldi
  300     1   0:05.00 /pg/bin/postgres
  301   300   0:01.00 postgres: checkpointer
  400     1   0:02.00 /usr/bin/gone-before-the-end
"""
AFTER = """  100     1   1:20.50 /usr/libexec/corespotlightd
  200     1   0:11.00 /Applications/Vivaldi.app/Contents/MacOS/Vivaldi
  300     1   0:09.00 /pg/bin/postgres
  301   300   0:03.00 postgres: checkpointer
  302   300   0:30.00 postgres: client backend
  500     1   0:40.00 python -m bench.writepath
"""


def test_others_count_processes_in_both_snapshots_but_the_runs_server():
    total, top = machine.others(BEFORE, AFTER, exclude_tree=300)
    assert total == 21.5 and top == [("corespotlightd", 20.5), ("Vivaldi", 1.0)]
    assert machine.others(BEFORE, AFTER)[0] == 27.5  # without the exclusion the server's postmaster and checkpointer count


def test_a_run_is_quiet_while_the_others_stay_under_the_limit():
    rec = machine.report(BEFORE, AFTER, 25.0, exclude_tree=300)
    assert rec["other_cores"] == 0.86 and not machine.quiet(rec, 0.6) and machine.quiet(rec, 0.9)
    assert not machine.quiet({"other_cores": None}, 0.6)


def test_a_run_paging_in_fast_is_not_quiet():
    rec = {"other_cores": 0.3, "wall_s": 20.0, "vm_pages": {"pageins": 30_000}}  # 1,500 a second
    assert machine.quiet(rec, 0.6) and not machine.quiet(rec, 0.6, 800) and machine.quiet(rec, 0.6, 2000)
    assert not machine.quiet({"other_cores": 0.3, "wall_s": 20.0}, 0.6, 800)  # a report without the counters proves nothing


def test_a_run_compressing_fast_is_not_quiet():
    rec = {"other_cores": 0.3, "wall_s": 20.0, "vm_pages": {"pageins": 2_000, "compressions": 30_000}}  # 1,500 a second
    assert machine.quiet(rec, 0.6, 800) and not machine.quiet(rec, 0.6, 800, 1000) and machine.quiet(rec, 0.6, 800, 2000)
    assert not machine.quiet({"other_cores": 0.3, "wall_s": 20.0, "vm_pages": {"pageins": 0}}, 0.6, 800, 1000)


def test_vm_counters_change_and_the_state_at_each_end():
    vm0 = 'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:   1280.\nPageins:   100.\nCompressions:    50.\n"Translation faults":  7.\n'
    vm1 = 'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:   640.\nPageins:   160.\nCompressions:    80.\n"Translation faults":  9.\n'
    vm1 += "vm.loadavg: { 1.67 2.51 2.98 }\nvm.swapusage: total = 5120.00M  used = 4423.81M  free = 696.19M  (encrypted)\n"
    rec = machine.report(BEFORE, AFTER, 10.0, vm0, vm1)
    assert rec["vm_pages"] == {"pageins": 60, "compressions": 30} and rec["before"] == {"free_mb": 20}
    assert rec["after"] == {"free_mb": 10, "load": [1.67, 2.51, 2.98], "swap_used_mb": 4424, "swap_total_mb": 5120}


def test_cli_quiet_exit_status(monkeypatch):
    for cores, pageins, want in ((0.3, 1_000, 0), (0.9, 1_000, 1), (0.3, 20_000, 1)):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"other_cores": cores, "wall_s": 10.0, "vm_pages": {"pageins": pageins}})))
        assert machine.main(["--quiet", "0.6", "--pageins", "800"]) == want
