#!/bin/bash
# Rents, reaches and ends the machines of the test. Needs only the AWS CLI, ssh and rsync, and your own AWS credentials.
#
#   aws.sh plan STAGE [HOURS]     what a stage would rent and its worst-case cost; makes nothing
#   aws.sh up STAGE [HOURS]       rents it (smoke, a, b, c, c4, d). Refuses if the worst case would pass BUDGET_USD
#   aws.sh status                 the run's machines, their deadlines, and the money committed so far
#   aws.sh push [STAGE]           this directory and the host list to the stage's machines
#   aws.sh ssh STAGE NAME [CMD]   a shell, or a command
#   aws.sh pull [STAGE]           the results to results/ (the smoke stage's to results/smoke/)
#   aws.sh stop|start|cut|heal STAGE NAME    stage b's events: a forced stop (the NVMe data is lost), a start, a cut network, a healed one
#   aws.sh down [--run ID]        ends everything with the run's tag, then lists what is left (exit 1 if anything is)
#   aws.sh list                   everything in the region with this test's tag, of any run
#   aws.sh alarm EMAIL            an AWS budget that mails you at 50%, 80% and 100% of BUDGET_USD
#   aws.sh quota [VCPUS]          the quota for on-demand vCPUs; with a number, asks AWS for it
#
# State (run id, key, host lists, ledger) is in .state/. Every resource has the tags Project=proven-lab and Run=ID.
# Each machine ends itself at its deadline: a timer on the machine powers it off, and a power-off terminates it.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
. "$HERE/config.env"
ST=$HERE/.state; mkdir -p "$ST"; chmod 700 "$ST"
export AWS_DEFAULT_REGION=$REGION AWS_REGION=$REGION AWS_PAGER=""
TAG=proven-lab
STAGES="smoke a b c c4 d"
SSH=(ssh -i "$ST/key" -o "UserKnownHostsFile=$ST/known_hosts" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=8 -o ServerAliveInterval=15 -o LogLevel=ERROR)

die() { echo "aws.sh: $*" >&2; exit 1; }
var() { eval "echo \"\${$1:-}\""; }                  # (bash 3 on a Mac has no ${!name:-} for unset names under set -u)
price() { local p; p=$(var "PRICE_${1//./_}"); [ -n "$p" ] || die "no price for $1 in config.env"; echo "$p"; }
calc() { awk "BEGIN { printf \"%.2f\", $* }"; }
run_id() { [ -f "$ST/run" ] || die "no run yet (aws.sh up starts one)"; cat "$ST/run"; }
group() { echo "${1%4}"; }                          # c4 joins the machines of c
machines() { local m; m=$(var "MACHINES_$1"); [ -n "$m" ] || die "unknown stage $1 (one of $STAGES)"; echo "$m"; }
q() { aws "$@" --output text; }                     # an answer as text ("None" for nothing)

# ---------------------------------------------------------------- money
worst() {  # STAGE HOURS -> "machines disks addresses traffic rds total", in USD, if every machine runs to its deadline
  local s=$1 h=$2 m=0 gb=0 n=0 t rds=0 type disk
  for x in $(machines "$s"); do type=$(echo "$x" | cut -d: -f2); disk=$(echo "$x" | cut -d: -f4); m="$m + $(price "$type")"; gb=$((gb + disk)); n=$((n + 1)); done
  if [ "$s" = d ]; then
    [ -n "$PRICE_RDS_HOUR" ] || die "stage d: set PRICE_RDS_HOUR in config.env to the price of $RDS_CLASS for PostgreSQL first (README, Stage D)"
    rds=$(calc "$PRICE_RDS_HOUR * $h + $RDS_DISK_GB * $PRICE_RDS_GB_MONTH / 730 * $h")
  fi
  t=$(var "TRAFFIC_$s")
  awk "BEGIN { m = ($m) * $h; d = $gb * $PRICE_GP3_GB_MONTH / 730 * $h; a = $n * $PRICE_IPV4_HOUR * $h; t = ${t:-0} * $PRICE_TRAFFIC_GB; printf \"%.2f %.2f %.2f %.2f %.2f %.2f\n\", m, d, a, t, $rds, m + d + a + t + $rds }"
}
# the ledger: STAGE START_EPOCH HOURS WORST_USD END_EPOCH (0: still up). A stage that ended early counts for the hours it ran.
committed() {
  [ -f "$ST/ledger" ] || { echo 0; return; }
  awk '{ c = $4; if ($5 > 0) { h = ($5 - $2) / 3600; if (h < $3) c = $4 * h / $3 } s += c } END { printf "%.2f", s }' "$ST/ledger"
}
show_plan() {
  local s=$1 h=$2 w; w=$(worst "$s" "$h")
  echo "stage $s, at most $h hours:"
  for x in $(machines "$s"); do IFS=: read -r n t z d <<< "$x"; printf '  %-6s %-13s zone %s, %3s GB disk, %s USD/h\n' "$n" "$t" "$z" "$d" "$(price "$t")"; done
  # shellcheck disable=SC2086
  set -- $w
  echo "  worst case: machines $1 + disks $2 + addresses $3 + traffic $4 (estimate) + RDS $5 = $6 USD"
  WORST=$6
}

# ---------------------------------------------------------------- up
ami() {  # x86_64 | arm64
  local a; a=$(var "AMI_$1"); [ -n "$a" ] && { echo "$a"; return; }
  local n=amd64; [ "$1" = arm64 ] && n=arm64
  q ssm get-parameter --name "/aws/service/canonical/ubuntu/server/24.04/stable/current/$n/hvm/ebs-gp3/ami-id" --query Parameter.Value
}
arch_of() { case $1 in *8g.*|*7g.*|*7gd.*|*8gd.*|*4g.*) echo arm64 ;; *) echo x86_64 ;; esac; }
tags() { echo "Tags=[{Key=Project,Value=$TAG},{Key=Run,Value=$RUN},{Key=Name,Value=$1}]"; }

deadline_script() {  # a timer that powers the machine off, kept over a reboot and a stop (user data at the first start; again over ssh if that did not run)
  cat <<E
#!/bin/bash
[ -f /etc/systemd/system/lab-deadline.timer ] && exit 0
printf '[Service]\nType=oneshot\nExecStart=/usr/bin/systemctl poweroff\n' > /etc/systemd/system/lab-deadline.service
printf '[Timer]\nOnCalendar=%s UTC\nPersistent=true\nAccuracySec=1s\n[Install]\nWantedBy=timers.target\n' "\$(date -u -d "@$1" '+%Y-%m-%d %H:%M:%S')" > /etc/systemd/system/lab-deadline.timer
systemctl daemon-reload
systemctl enable --now lab-deadline.timer
E
}

network() {  # the key pair and two security groups of the run: main (ssh from here, everything among themselves) and cut (ssh from here only)
  [ -f "$ST/key" ] || ssh-keygen -q -t ed25519 -N "" -C "$TAG-$RUN" -f "$ST/key"
  [ -f "$ST/node_key" ] || ssh-keygen -q -t ed25519 -N "" -C "$TAG-$RUN-nodes" -f "$ST/node_key"
  if [ "$(q ec2 describe-key-pairs --filters "Name=key-name,Values=$TAG-$RUN" --query 'length(KeyPairs)')" = 0 ]; then
    aws ec2 import-key-pair --key-name "$TAG-$RUN" --public-key-material "fileb://$ST/key.pub" --tag-specifications "ResourceType=key-pair,$(tags key)" >/dev/null
  fi
  VPC=$VPC_ID; [ -n "$VPC" ] || VPC=$(q ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId')
  [ "$VPC" != None ] || die "no default VPC in $REGION: set VPC_ID in config.env to one with public subnets"
  local me=$MY_IP; [ -n "$me" ] || me=$(curl -fsS -m 10 https://checkip.amazonaws.com)
  [[ $me =~ ^[0-9.]+$ ]] || die "could not learn this computer's address: set MY_IP"
  for g in main cut; do
    local id; id=$(q ec2 describe-security-groups --filters "Name=group-name,Values=$TAG-$RUN-$g" "Name=vpc-id,Values=$VPC" --query 'SecurityGroups[0].GroupId')
    if [ "$id" = None ]; then
      id=$(q ec2 create-security-group --group-name "$TAG-$RUN-$g" --description "proven-lab run $RUN" --vpc-id "$VPC" --tag-specifications "ResourceType=security-group,$(tags "$g")" --query GroupId)
      [ $g = cut ] || aws ec2 authorize-security-group-ingress --group-id "$id" --ip-permissions "IpProtocol=-1,UserIdGroupPairs=[{GroupId=$id}]" >/dev/null
      [ $g = main ] || aws ec2 revoke-security-group-egress --group-id "$id" --ip-permissions 'IpProtocol=-1,IpRanges=[{CidrIp=0.0.0.0/0}]' >/dev/null
    fi
    # ssh from this computer's address as it is now (run `up` or `status --here` again after it changes)
    local have; have=$(q ec2 describe-security-groups --group-ids "$id" --query "SecurityGroups[0].IpPermissions[?FromPort==\`22\`].IpRanges[].CidrIp")
    case " $have " in *"$me/32"*) ;; *) aws ec2 authorize-security-group-ingress --group-id "$id" --protocol tcp --port 22 --cidr "$me/32" >/dev/null ;; esac
    echo "$id" > "$ST/sg.$g"
  done
}

zones_for() {  # the zones of our subnets that offer every type given
  local z t ok; for z in $SUBNET_ZONES; do ok=1; for t in "$@"; do case " $BAD " in *" $z:$t "*) ok= ;; esac; case " $(offers "$t") " in *" $z "*) ;; *) ok= ;; esac; done; [ -z "$ok" ] || echo "$z"; done
}
offers() { local v="OFF_${1//./_}"; [ -n "$(var "$v")" ] || eval "$v=\"$(q ec2 describe-instance-type-offerings --location-type availability-zone --filters "Name=instance-type,Values=$1" --query 'InstanceTypeOfferings[].Location' | tr '\t\n' '  ')\""; var "$v"; }

launch() {  # one machine: STAGE NAME TYPE ZONE DISK DEADLINE; prints its id, or fails with AWS's message in $ST/err
  local sub; sub=$(q ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" "Name=availability-zone,Values=$4" --query 'Subnets[0].SubnetId')
  deadline_script "$6" > "$ST/user-data"
  q ec2 run-instances --image-id "$(ami "$(arch_of "$3")")" --instance-type "$3" --count 1 --key-name "$TAG-$RUN" \
    --instance-initiated-shutdown-behavior terminate --metadata-options HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=1 \
    --network-interfaces "DeviceIndex=0,SubnetId=$sub,AssociatePublicIpAddress=true,DeleteOnTermination=true,Groups=$(cat "$ST/sg.main")" \
    --block-device-mappings "DeviceName=/dev/sda1,Ebs={VolumeSize=$5,VolumeType=gp3,DeleteOnTermination=true,Encrypted=true}" \
    --user-data "file://$ST/user-data" \
    --tag-specifications "ResourceType=instance,$(tags "$1-$2")" "ResourceType=volume,$(tags "$1-$2")" "ResourceType=network-interface,$(tags "$1-$2")" \
    --query 'Instances[0].InstanceId' 2> "$ST/err"
}

up() {
  local s=${1:?stage} h=${2:-}; [ -n "$h" ] || h=$(var "HOURS_$s")
  machines "$s" >/dev/null
  if [ -f "$ST/ledger" ] && awk -v s="$s" -v t="$(date +%s)" '$1==s && $5==0 && $2+$3*3600>t{f=1} END{exit !f}' "$ST/ledger"; then die "stage $s is up already (aws.sh status)"; fi
  if [ "$s" = c4 ] && [ ! -f "$ST/hosts.c" ]; then die "c4 joins the machines of stage c: run 'aws.sh up c' first"; fi
  show_plan "$s" "$h"
  local have; have=$(committed)
  echo "  committed before: $have USD; budget: $BUDGET_USD USD"
  if awk "BEGIN { exit !($have + $WORST > $BUDGET_USD) }"; then
    echo "REFUSED: $have + $WORST = $(calc "$have + $WORST") USD passes the budget of $BUDGET_USD USD. Nothing was made." >&2; exit 3
  fi
  [ -f "$ST/run" ] || echo "r$(date -u +%y%m%d%H%M%S)" > "$ST/run"
  RUN=$(cat "$ST/run")
  # (a machine of a run this ledger does not know costs money too)
  local other; other=$(q ec2 describe-instances --filters "Name=tag:Project,Values=$TAG" Name=instance-state-name,Values=pending,running,stopping,stopped --query "Reservations[].Instances[?Tags[?Key=='Run'&&Value!='$RUN']].InstanceId" | tr -d '\n')
  [ -z "$other" ] || [ "$other" = None ] || die "machines of another run are up ($other). 'aws.sh list' shows them; 'aws.sh down --run ID' ends them"
  network
  SUBNET_ZONES=$(q ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" --query 'Subnets[].AvailabilityZone' | tr '\t' '\n' | sort -u | tr '\n' ' ')
  local g end ids try BAD="" zi zone need n t z d id; g=$(group "$s"); end=$(( $(date +%s) + $(awk "BEGIN{print int($h * 3600)}") ))
  for try in 1 2 3 4 5 6 7 8; do
    ids=""; : > "$ST/new"; local used=" " failed=""
    for zi in 1 2 3; do
      need=$(for x in $(machines "$s"); do IFS=: read -r n t z d <<< "$x"; if [ "$z" = $zi ]; then echo "$t"; fi; done | sort -u)
      [ -n "$need" ] || continue
      zone=""
      if [ "$s" = c4 ]; then zone=$(awk 'NR==1{print $6}' "$ST/hosts.c")   # (beside the load generator)
      else
        # shellcheck disable=SC2086
        for z in $(zones_for $need); do case "$used" in *" $z "*) ;; *) zone=$z; break ;; esac; done
      fi
      [ -n "$zone" ] || die "no zone (left) that offers: $(echo "$need" | tr '\n' ' ')"
      used="$used$zone "
      for x in $(machines "$s"); do
        IFS=: read -r n t z d <<< "$x"; [ "$z" = $zi ] || continue
        if id=$(launch "$g" "$n" "$t" "$zone" "$d" "$end"); then ids="$ids $id"; echo "$n $id $t $zone" >> "$ST/new"; echo "  $n: $id, $t in $zone"
        else failed=$zone:$t; break 2; fi
      done
    done
    [ -n "$failed" ] || break
    # shellcheck disable=SC2086
    [ -z "$ids" ] || aws ec2 terminate-instances --instance-ids $ids >/dev/null
    grep -q -e InsufficientInstanceCapacity -e Unsupported "$ST/err" || { cat "$ST/err" >&2; die "run-instances failed; the machines of this try were ended"; }
    echo "  no capacity for ${failed#*:} in ${failed%%:*}: trying another zone"; BAD="$BAD $failed"
    [ "$s" != c4 ] || die "no capacity beside stage c's machines"
  done
  [ -z "$failed" ] || die "no capacity in any zone"
  echo "$s $(date +%s) $h $WORST 0" >> "$ST/ledger"; echo "$end" > "$ST/deadline.$s"
  # shellcheck disable=SC2086
  aws ec2 wait instance-running --instance-ids $ids
  [ "$s" = c4 ] || : > "$ST/hosts.$g"
  while read -r n id t zone; do echo "$n $id $t" "$(q ec2 describe-instances --instance-ids "$id" --query 'Reservations[0].Instances[0].[PublicIpAddress,PrivateIpAddress]')" "$zone"; done < "$ST/new" | tr '\t' ' ' >> "$ST/hosts.$g"
  [ "$s" != d ] || rds_up
  while read -r n _; do ready "$g" "$n" "$end"; done < "$ST/new"
  echo "up. Next: aws.sh push $g"
}
ready() {  # ssh answers and the deadline timer runs; else the machine is ended (no machine may run without a deadline)
  local i; for i in $(seq 60); do
    if sshto "$1" "$2" "test \"\$(systemctl is-active lab-deadline.timer)\" = active" 2>/dev/null; then echo "  $2: ssh answers, deadline set"; return 0; fi
    if [ "$i" -gt 6 ]; then deadline_script "$3" | sshto "$1" "$2" "sudo bash -s" 2>/dev/null || true; fi
    sleep "${LAB_WAIT:-5}"
  done
  aws ec2 terminate-instances --instance-ids "$(host "$1" "$2" 2)" >/dev/null
  die "$2 did not answer, or its deadline could not be set: it was ended. 'aws.sh down' ends the rest"
}

# ---------------------------------------------------------------- reaching them. hosts.STAGE: name id type public private zone
host() { local v; v=$(awk -v n="$2" -v f="$3" '$1==n{print $f}' "$ST/hosts.$(group "$1")" 2>/dev/null); [ -n "$v" ] || die "no machine $2 in stage $1"; echo "$v"; }
sshto() { local ip; ip=$(host "$1" "$2" 4); shift 2; "${SSH[@]}" "ubuntu@$ip" "$@"; }
push() {
  local g f n ip lg; for f in "$ST"/hosts.${1:+$(group "$1")}*; do
    g=${f##*.}; lg=$(host "$g" lg 5)
    awk '{print $1, $5, $3, $6}' "$f" > "$ST/hosts"
    while read -r n _ _ ip _ _ <&3; do
      "${SSH[@]}" "ubuntu@$ip" "sudo install -d -o ubuntu -g ubuntu /lab /lab/cloud && command -v rsync >/dev/null || (sudo apt-get update -q && sudo apt-get install -y -q rsync) >/dev/null"
      rsync -az -e "${SSH[*]}" --exclude .state --exclude results --exclude loadgen --exclude __pycache__ "$HERE/" "ubuntu@$ip:/lab/cloud/"
      rsync -az -e "${SSH[*]}" "$ST/hosts" "ubuntu@$ip:/lab/hosts"; rsync -az -e "${SSH[*]}" "$ST/run" "ubuntu@$ip:/lab/run_id"
      # the load generator runs the others: its key opens them, from its address only
      if [ "$n" = lg ]; then rsync -az -e "${SSH[*]}" "$ST/node_key" "ubuntu@$ip:.ssh/id_ed25519"; "${SSH[@]}" "ubuntu@$ip" "chmod 600 .ssh/id_ed25519"
        [ "$g" != d ] || rsync -az -e "${SSH[*]}" "$ST/rds-host" "$ST/rds-password" "ubuntu@$ip:/lab/"
      else "${SSH[@]}" "ubuntu@$ip" "grep -q nodes .ssh/authorized_keys || echo 'from=\"$lg\" $(cat "$ST/node_key.pub")' >> .ssh/authorized_keys"; fi
      echo "pushed to $g $n"
    done 3< "$f"
  done
}
pull() {
  local f g ip; mkdir -p "$HERE/results"
  for f in "$ST"/hosts.${1:+$(group "$1")}*; do
    g=${f##*.}; ip=$(host "$g" lg 4); local to=$HERE/results; [ "$g" != smoke ] || to=$to/smoke   # (small numbers must not mix with real ones)
    mkdir -p "$to"; rsync -az -e "${SSH[*]}" "ubuntu@$ip:/lab/results/" "$to/" && echo "pulled $g to $to" || echo "stage $g: its load generator does not answer; nothing fetched" >&2
  done
}
status() {
  run_id >/dev/null; RUN=$(run_id); [ "${1:-}" != --here ] || network
  echo "run $RUN, committed $(committed) of $BUDGET_USD USD"
  [ ! -f "$ST/ledger" ] || while read -r s a h w e; do
    if [ "$e" = 0 ]; then echo "  stage $s: up, deadline in $(calc "($a + $h * 3600 - $(date +%s)) / 3600") h, worst case $w USD"; else echo "  stage $s: ended after $(calc "($e - $a) / 3600") h"; fi; done < "$ST/ledger"
  aws ec2 describe-instances --filters "Name=tag:Run,Values=$RUN" --query 'Reservations[].Instances[].[Tags[?Key==`Name`]|[0].Value,InstanceId,InstanceType,State.Name,PublicIpAddress,PrivateIpAddress,Placement.AvailabilityZone,LaunchTime]' --output table
}

# ---------------------------------------------------------------- stage b's events
stop_hard() {  # without a shutdown of the system, as when a machine fails. A stopped machine keeps its private address and its root disk; the NVMe drive comes back blank
  local id; id=$(host "$1" "$2" 2)
  aws ec2 stop-instances --instance-ids "$id" --force --skip-os-shutdown >/dev/null || aws ec2 stop-instances --instance-ids "$id" --force >/dev/null
  aws ec2 wait instance-stopped --instance-ids "$id"
}
start() {
  local id ip; id=$(host "$1" "$2" 2); aws ec2 start-instances --instance-ids "$id" >/dev/null; aws ec2 wait instance-running --instance-ids "$id"
  ip=$(q ec2 describe-instances --instance-ids "$id" --query 'Reservations[0].Instances[0].PublicIpAddress')  # (a new public address)
  awk -v n="$2" -v ip="$ip" '$1==n{$4=ip} {print}' "$ST/hosts.$1" > "$ST/x"; cat "$ST/x" > "$ST/hosts.$1"
  ready "$1" "$2" "$(cat "$ST/deadline.$1")"
}
cut_off() {  # the security group swapped for one that lets only our ssh in. AWS lets connections that are open live on after a swap, so the machine drops their packets itself
  local id; id=$(host "$1" "$2" 2)
  sshto "$1" "$2" "sudo nft -f - <<'N'
table inet lab_cut {
  set peers { type ipv4_addr; elements = { $(awk -v n="$2" '$1!=n{printf "%s%s", c, $5; c=", "}' "$ST/hosts.$1") } }
  chain i { type filter hook input priority -10; ip saddr @peers drop; }
  chain o { type filter hook output priority -10; ip daddr @peers drop; }
}
N"
  aws ec2 modify-instance-attribute --instance-id "$id" --groups "$(cat "$ST/sg.cut")"
}
heal() { local id; id=$(host "$1" "$2" 2); aws ec2 modify-instance-attribute --instance-id "$id" --groups "$(cat "$ST/sg.main")"; sshto "$1" "$2" "sudo nft delete table inet lab_cut" || true; }

# ---------------------------------------------------------------- stage d's database
rds_up() {
  local db=$TAG-$RUN; [ -f "$ST/rds-password" ] || (umask 077; LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 28 > "$ST/rds-password" || true)
  local t=("Key=Project,Value=$TAG" "Key=Run,Value=$RUN")
  aws rds create-db-parameter-group --db-parameter-group-name "$db" --db-parameter-group-family "postgres${RDS_ENGINE_VERSION%%.*}" --description "$db" --tags "${t[@]}" >/dev/null
  aws rds modify-db-parameter-group --db-parameter-group-name "$db" --parameters "ParameterName=rds.logical_replication,ParameterValue=1,ApplyMethod=pending-reboot" "ParameterName=max_slot_wal_keep_size,ParameterValue=20480,ApplyMethod=immediate" >/dev/null
  aws rds create-db-instance --db-instance-identifier "$db" --db-instance-class "$RDS_CLASS" --engine postgres --engine-version "$RDS_ENGINE_VERSION" --allocated-storage "$RDS_DISK_GB" --storage-type gp3 --storage-encrypted \
    --master-username lab --master-user-password "file://$ST/rds-password" --db-name postgres --db-parameter-group-name "$db" --vpc-security-group-ids "$(cat "$ST/sg.main")" \
    --no-publicly-accessible --backup-retention-period 0 --no-multi-az --no-deletion-protection --tags "${t[@]}" >/dev/null
  echo "  waiting for the RDS instance (about 10 minutes)"; aws rds wait db-instance-available --db-instance-identifier "$db"
  q rds describe-db-instances --db-instance-identifier "$db" --query 'DBInstances[0].Endpoint.Address' > "$ST/rds-host"
}

# ---------------------------------------------------------------- down
left() {  # what still exists with the tag (Run=$1, or any run of this test for `list`)
  local f; if [ -n "${1:-}" ]; then f="Name=tag:Run,Values=$1"; else f="Name=tag:Project,Values=$TAG"; fi
  q ec2 describe-instances --filters "$f" Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped --query 'Reservations[].Instances[].[`instance`,InstanceId,State.Name,Tags[?Key==`Run`]|[0].Value]'
  q ec2 describe-volumes --filters "$f" --query 'Volumes[].[`volume`,VolumeId,State,Tags[?Key==`Run`]|[0].Value]'
  q ec2 describe-network-interfaces --filters "$f" --query 'NetworkInterfaces[].[`network-interface`,NetworkInterfaceId,Status,TagSet[?Key==`Run`]|[0].Value]'
  q ec2 describe-security-groups --filters "$f" --query 'SecurityGroups[].[`security-group`,GroupId,GroupName,Tags[?Key==`Run`]|[0].Value]'
  q ec2 describe-key-pairs --filters "$f" --query 'KeyPairs[].[`key-pair`,KeyPairId,KeyName,Tags[?Key==`Run`]|[0].Value]'
  q rds describe-db-instances --query "DBInstances[?starts_with(DBInstanceIdentifier, '$TAG-${1:-}')].[\`rds\`,DBInstanceIdentifier,DBInstanceStatus]" 2>/dev/null || echo "rds: not checked (no permission)"
  q rds describe-db-parameter-groups --query "DBParameterGroups[?starts_with(DBParameterGroupName, '$TAG-${1:-}')].[\`rds-parameter-group\`,DBParameterGroupName]" 2>/dev/null || true
}
down() {
  local r=""; if [ "${1:-}" = --run ]; then r=${2:?run id}; else r=$(run_id); fi
  local ids db=$TAG-$r; ids=$(q ec2 describe-instances --filters "Name=tag:Run,Values=$r" "Name=tag:Project,Values=$TAG" Name=instance-state-name,Values=pending,running,stopping,stopped --query 'Reservations[].Instances[].InstanceId' | tr '\t\n' '  ')
  if [ -n "${ids// /}" ] && [ "${ids// /}" != None ]; then
    # shellcheck disable=SC2086
    echo "ending: $ids"; aws ec2 terminate-instances --instance-ids $ids >/dev/null
  fi
  if q rds describe-db-instances --db-instance-identifier "$db" >/dev/null 2>&1; then
    echo "deleting the RDS instance $db"; aws rds delete-db-instance --db-instance-identifier "$db" --skip-final-snapshot --delete-automated-backups >/dev/null
  fi
  if [ -f "$ST/run" ] && [ "$r" = "$(cat "$ST/run")" ] && [ -f "$ST/ledger" ]; then awk -v t="$(date +%s)" '$5==0{$5=t} {print}' "$ST/ledger" > "$ST/x"; cat "$ST/x" > "$ST/ledger"; fi
  # shellcheck disable=SC2086
  [ -z "${ids// /}" ] || [ "${ids// /}" = None ] || aws ec2 wait instance-terminated --instance-ids $ids
  aws rds wait db-instance-deleted --db-instance-identifier "$db" 2>/dev/null || true
  aws rds delete-db-parameter-group --db-parameter-group-name "$db" 2>/dev/null || true
  local g i; for g in $(q ec2 describe-security-groups --filters "Name=tag:Run,Values=$r" --query 'SecurityGroups[].GroupId'); do
    [ "$g" != None ] || continue
    for i in 1 2 3 4 5 6; do aws ec2 delete-security-group --group-id "$g" 2>/dev/null >&2 && break; sleep "${LAB_WAIT:-10}"; done   # (its network interfaces go a little after the machines)
  done
  aws ec2 delete-key-pair --key-name "$TAG-$r" >/dev/null 2>&1 || true
  local rest; rest=$(left "$r" | grep -v -e '^None$' -e '^$' || true)
  # (without the right to list RDS this is a failure only if the run had stage d)
  if ! grep -q '^d ' "$ST/ledger" 2>/dev/null; then rest=$(echo "$rest" | grep -v 'not checked' || true); fi
  if [ -n "$rest" ]; then echo "LEFT OVER (look at each in the console; volumes and interfaces can take some minutes to go):"; echo "$rest"; return 1; fi
  echo "nothing with the tag Run=$r is left"
  rm -f "$ST"/hosts.* "$ST"/deadline.* "$ST"/sg.* "$ST/hosts"
}

alarm() {
  local acct; acct=$(q sts get-caller-identity --query Account)
  local n="" p; for p in 50 80 100; do n="$n${n:+,}{\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":$p,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"${1:?email}\"}]}"; done
  aws budgets create-budget --region us-east-1 --account-id "$acct" --budget "{\"BudgetName\":\"$TAG\",\"BudgetLimit\":{\"Amount\":\"$BUDGET_USD\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\"}" --notifications-with-subscribers "[$n]"
  echo "budget $TAG made: mail at 50%, 80% and 100% of $BUDGET_USD USD. AWS updates costs some hours late: it is a second net, not the first."
}
quota() {
  local code=L-1216C47A
  echo "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances: $(q service-quotas get-service-quota --service-code ec2 --quota-code $code --query Quota.Value) vCPUs in $REGION"
  [ -z "${1:-}" ] || aws service-quotas request-service-quota-increase --service-code ec2 --quota-code $code --desired-value "$1"
}

c=${1:-}; [ $# -eq 0 ] || shift
case $c in
  plan) h=${2:-}; [ -n "$h" ] || h=$(var "HOURS_${1:?stage}"); show_plan "$1" "$h" ;;
  up) up "$@" ;; status) status "$@" ;; push) push "$@" ;; pull) pull "$@" ;; ssh) sshto "$@" ;;
  stop) stop_hard "$@" ;; start) start "$@" ;; cut) cut_off "$@" ;; heal) heal "$@" ;;
  down) down "$@" ;; list) left "" ;; alarm) alarm "$@" ;; quota) quota "$@" ;;
  *) sed -n '2,20p' "$0"; exit 2 ;;
esac
