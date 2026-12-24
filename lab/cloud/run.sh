#!/bin/bash
# Runs a stage from your own computer, on AWS or in virtual machines on the computer itself.
#
#   LAB_PROVIDER=vm          virtual machines here (vm.sh, sizes in vm.env). Without it: AWS (aws.sh)
#   LAB_EXTRA=cheap.env      other sizes for AWS: the plan for 20 USD
#
#   run.sh start STAGE       aws.sh up and push, setup of every machine, then the stage in the background on its load generator
#   run.sh setup STAGE       the setup alone (again after a failure: it skips what is there)
#   run.sh go STAGE          the stage alone (again after a failure: it skips what has a result line)
#   run.sh watch STAGE       its log, and its result line by line; Ctrl-C leaves the stage running
#   run.sh event lose|cut    stage b: the primary's machine is stopped by force, or cut off for 90 seconds; then brought back and judged
#   run.sh events            stage b: both events now, and both again after the quiet hours. Leave it running
#   run.sh report [STAGE...] fetches the results and judges them
#   run.sh done STAGE        exit 0 if the stage has ended well, 1 if it failed, 2 if it runs
# STAGE: smoke, a, b, c, c4 (the four shards of c, on the load generator of c), d. The machines end with `aws.sh down` or `vm.sh down`.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
case ${LAB_PROVIDER:-aws} in
  aws) aws=$HERE/aws.sh ;;
  vm) aws=$HERE/vm.sh; export LAB_EXTRA=${LAB_EXTRA:-$HERE/vm.env}; [ -f "$LAB_EXTRA" ] || { echo "run ./vm.sh fit first: it writes vm.env" >&2; exit 1; } ;;
  *) echo "LAB_PROVIDER is aws or vm" >&2; exit 2 ;;
esac
if [ -n "${LAB_EXTRA:-}" ]; then LAB_EXTRA=$(cd "$(dirname "$LAB_EXTRA")" && pwd)/$(basename "$LAB_EXTRA"); export LAB_EXTRA; fi
. "$HERE/config.env"; . "$HERE/reach.sh"
STAGES=""; PY="/lab/venv/bin/python -I -u"
names() { local x; for x in $(var "MACHINES_$1"); do echo "${x%%:*}"; done; }
role() { case $1:$2 in smoke:*) echo all ;; *:lg) echo lg ;; b:pg*) echo cluster ;; b:spare) echo spare ;; c4:*|d:sub) echo sub ;; *) echo db ;; esac; }

setup() {
  local s=$1 g n pids=() bad=""; g=$(group "$s"); mkdir -p "$HERE/.state/log"
  for n in $(names "$s"); do "$aws" ssh "$g" "$n" "sudo /lab/cloud/node.sh setup $(role "$s" "$n")" > "$HERE/.state/log/setup-$s-$n" 2>&1 < /dev/null & pids+=("$!:$n"); done
  echo "setup of: $(names "$s" | tr '\n' ' ')(logs in .state/log/)"
  for n in "${pids[@]}"; do wait "${n%%:*}" || bad="$bad ${n#*:}"; done
  [ -z "$bad" ] || { for n in $bad; do echo "---- $n"; tail -5 "$HERE/.state/log/setup-$s-$n"; done; echo "setup failed on:$bad" >&2; exit 1; }
}
go() {
  local s=$1 cmd as=ubuntu n
  case $s in
    smoke) cmd="/lab/cloud/smoke.sh"; as=root ;;
    a) cmd="$PY stage_a.py prep && { e=0; p="      # (every database machine at once: they share only the load generator)
      for n in $(names a); do [ "$n" = lg ] || cmd="$cmd; $PY stage_a.py run $n > /lab/log/a-$n.log 2>&1 & p=\"\$p \$!\""; done
      cmd="$cmd; for x in \$p; do wait \$x || e=1; done; [ \$e = 0 ]; }" ;;
    b) cmd="$PY stage_b.py setup && $PY stage_b.py soak" ;;
    c) cmd="$PY stage_c.py big" ;; c4) cmd="$PY stage_c.py four" ;; d) cmd="$PY stage_d.py" ;;
    *) echo "unknown stage $s" >&2; exit 2 ;;
  esac
  "$aws" ssh "$(group "$s")" lg "if systemctl is-active -q lab-stage-$s; then echo 'stage $s runs already'; exit 1; fi
    sudo systemctl reset-failed lab-stage-$s 2>/dev/null; rm -f /lab/run_end.$s
    sudo systemd-run -q --unit=lab-stage-$s --collect --expand-environment=no --uid=$as --setenv=HOME=/home/ubuntu --setenv=SUDO_USER=ubuntu --working-directory=/lab/cloud -p LimitNOFILE=65536 \
      -p StandardOutput=append:/lab/log/$s.log -p StandardError=append:/lab/log/$s.log bash -c $(printf %q "$cmd; e=\$?; echo \$e > /lab/run_end.$s; echo \"stage $s ended: exit \$e\"")"
  echo "stage $s runs on its load generator; run.sh watch $s"
}
ended() { local e; e=$("$aws" ssh "$(group "$1")" lg "cat /lab/run_end.$1 2>/dev/null || echo runs"); echo "$e"; case $e in 0) return 0 ;; runs) return 2 ;; *) return 1 ;; esac; }

event() {
  local kind=${1:?lose or cut} force=${2:-} node
  case $kind in lose|cut) ;; *) echo "lose or cut" >&2; exit 2 ;; esac
  echo "waiting for its turn and for ${B_BASE_S} s without an event"
  node=$("$aws" ssh b lg "cd /lab/cloud && $PY stage_b.py begin $kind $force" | tail -1)
  case $node in pg[123]) ;; *) echo "no primary named: $node" >&2; exit 1 ;; esac
  # (from here on the machine must come back, whatever fails)
  if [ "$kind" = lose ]; then
    echo "stopping $node by force"; "$aws" stop b "$node"; echo "starting it again: same name and address, blank drive"; "$aws" start b "$node" || "$aws" start b "$node"
  else
    echo "cutting $node off for ${CUT_S:-90} s"; "$aws" cut b "$node" || true; sleep "${CUT_S:-90}"; "$aws" heal b "$node" || "$aws" heal b "$node"
  fi
  "$aws" ssh b lg "cd /lab/cloud && $PY stage_b.py finish $kind $node"
}

events() {  # two rounds, one before and one after the quiet hours
  local round left
  for round in 1 2; do
    if [ $round = 2 ]; then
      left=$("$aws" ssh b lg "echo \$(( \$(cut -d. -f1 /lab/run/soak) + $(awk "BEGIN{print int($B_QUIET_TO * 3600)}") - \$(date +%s) ))")
      if [ "$left" -gt 0 ]; then echo "$(date +%H:%M) the second round starts in $((left / 60)) minutes"; sleep "$left"; fi
    fi
    event lose; event cut
  done
}

{ # (bash reads all of this block before it starts: a change of this file cannot break a run that takes a day)
c=${1:-}; [ $# -eq 0 ] || shift
case $c in
  start) "$aws" up "${1:?stage}" ${2:+"$2"}; "$aws" push "$1"; setup "$1"; go "$1" ;;
  setup) "$aws" push "${1:?stage}"; setup "$1" ;;
  go) "$aws" push "${1:?stage}"; go "$1" ;;
  watch) "$aws" ssh "$(group "${1:?stage}")" lg "tail -n 40 -F /lab/log/$1.log" ;;
  event) event "$@" ;; events) events ;;
  done) ended "${1:?stage}" ;;
  report) "$aws" pull || true; python3 "$HERE/report.py" "$(results_dir x)" ${1:+--stage "$@"} ;;
  *) sed -n '2,17p' "$0"; exit 2 ;;
esac
exit $?; }
