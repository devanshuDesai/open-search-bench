# Sourced by aws.sh and vm.sh: the host lists of a run and the ways to its machines.
# $ST/hosts.STAGE has a line for each machine: name id type public-address private-address zone. SSH is the ssh command, RSH the same for rsync.
# shellcheck shell=bash disable=SC2154
var() { eval "echo \"\${$1:-}\""; }
die() { echo "$(basename "$0"): $*" >&2; exit 1; }
group() { echo "${1%4}"; }                          # c4 joins the machines of c
machines() { local m; m=$(var "MACHINES_$1"); [ -n "$m" ] || die "no machines for stage $1 in these settings (stages: $STAGES)"; echo "$m"; }
run_id() { [ -f "$ST/run" ] || die "no run yet ($(basename "$0") up starts one)"; cat "$ST/run"; }
host() { local v; v=$(awk -v n="$2" -v f="$3" '$1==n{print $f}' "$ST/hosts.$(group "$1")" 2>/dev/null || true); [ -n "$v" ] || die "no machine $2 in stage $1"; echo "$v"; }
sshto() { local ip; ip=$(host "$1" "$2" 4); shift 2; "${SSH[@]}" "ubuntu@$ip" "$@"; }
results_dir() { local d=$HERE/results${LAB_SIZE:+/$LAB_SIZE}; [ "$1" != smoke ] || d=$d/smoke; echo "$d"; }   # (small numbers must not mix with real ones)
push() {
  local g f n ip lg; for f in "$ST"/hosts.${1:+$(group "$1")}*; do
    g=${f##*.}; lg=$(host "$g" lg 5)
    awk '{print $1, $5, $3, $6}' "$f" > "$ST/hosts"
    if [ -n "${LAB_EXTRA:-}" ]; then cat "$LAB_EXTRA"; fi > "$ST/extra.env"      # (config.env reads it on each machine)
    while read -r n _ _ ip _ _ <&3; do
      "${SSH[@]}" "ubuntu@$ip" "sudo install -d -o ubuntu -g ubuntu /lab /lab/cloud && command -v rsync >/dev/null || (sudo apt-get update -q && sudo apt-get install -y -q rsync) >/dev/null"
      rsync -az -e "$RSH" --exclude '.*' --exclude results --exclude loadgen --exclude __pycache__ "$HERE/" "ubuntu@$ip:/lab/cloud/"
      rsync -az -e "$RSH" "$ST/hosts" "$ST/extra.env" "ubuntu@$ip:/lab/"; rsync -az -e "$RSH" "$ST/run" "ubuntu@$ip:/lab/run_id"
      # the load generator runs the others: its key opens them, from its address only
      if [ "$n" = lg ]; then rsync -az -e "$RSH" "$ST/node_key" "ubuntu@$ip:.ssh/id_ed25519"; "${SSH[@]}" "ubuntu@$ip" "chmod 600 .ssh/id_ed25519"
        [ "$g" != d ] || rsync -az -e "$RSH" "$ST/rds-host" "$ST/rds-password" "ubuntu@$ip:/lab/"
      else "${SSH[@]}" "ubuntu@$ip" "grep -q nodes .ssh/authorized_keys || echo 'from=\"$lg\" $(cat "$ST/node_key.pub")' >> .ssh/authorized_keys"; fi
      echo "pushed to $g $n"
    done 3< "$f"
  done
}
keep_old() {  # STAGE DIR: the lines of an earlier run of this stage go to DIR/RUN, so that this run's do not overwrite them
  local x old names="$1.jsonl"; [ "$1" != smoke ] || names="a.jsonl b.jsonl c.jsonl d.jsonl"
  for x in $names; do
    [ -f "$2/$x" ] || continue; old=$(sed -n '1s/.*"run": *"\([A-Za-z0-9_-]*\)".*/\1/p' "$2/$x")
    if [ -n "$old" ] && [ "$old" != "$(run_id)" ]; then
      mkdir -p "$2/$old"; mv "$2/$x" "$2/$old/"; [ "$x" != b.jsonl ] || for x in "$2"/raw-*; do [ ! -f "$x" ] || mv "$x" "$2/$old/"; done
      echo "(the earlier results of stage $1 are now in $2/$old)"
    fi
  done
}
pull() {
  local f g ip to
  for f in "$ST"/hosts.${1:+$(group "$1")}*; do
    g=${f##*.}; ip=$(host "$g" lg 4); to=$(results_dir "$g"); mkdir -p "$to"; keep_old "$g" "$to"
    rsync -az -e "$RSH" "ubuntu@$ip:/lab/results/" "$to/" && echo "pulled $g to $to" || echo "stage $g: its load generator does not answer; nothing fetched" >&2
  done
}
