#!/bin/bash
# Runs aws.sh and run.sh against a mock of AWS on this computer (moto's server on loopback, dummy credentials): no account, no cost, nothing sent out.
#   python3 -m venv v && v/bin/pip install 'moto[ec2,rds,ssm,server]' awscli && PATH=$PWD/v/bin:$PATH ./dryrun.sh
# It works on a copy of this directory in a temporary directory. ssh and rsync are stand-ins that only write down how they were called.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d); PORT=${MOTO_PORT:-28755}; bad=0
mkdir -p "$T/bin" "$T/cloud"; cp -p "$HERE"/*.* "$T/cloud/"
for c in ssh rsync; do printf '#!/bin/bash\necho "%s $*" >> "%s/calls"\ncase "$*" in *"stage_b.py begin"*) echo pg1 ;; *run/soak*) echo 1 ;; esac\n' $c "$T" > "$T/bin/$c"; chmod +x "$T/bin/$c"; done
command -v ssh-keygen >/dev/null || { printf '#!/bin/bash\nwhile [ $# -gt 1 ]; do [ "$1" = -f ] && f=$2; shift; done\npython3 - "$f" <<"E"\nimport sys\nfrom cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as K\nfrom cryptography.hazmat.primitives import serialization as s\nk = K.generate()\nopen(sys.argv[1], "wb").write(k.private_bytes(s.Encoding.PEM, s.PrivateFormat.OpenSSH, s.NoEncryption()))\nopen(sys.argv[1] + ".pub", "wb").write(k.public_key().public_bytes(s.Encoding.OpenSSH, s.PublicFormat.OpenSSH) + b"\\n")\nE\n' > "$T/bin/ssh-keygen"; chmod +x "$T/bin/ssh-keygen"; }
export AWS_DEFAULT_REGION=us-east-1 PATH=$T/bin:$PATH AWS_ENDPOINT_URL=http://127.0.0.1:$PORT AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing NO_PROXY=127.0.0.1 no_proxy=127.0.0.1
# Nothing may reach the real AWS. The CLI gets the mock's address with every call (one version of it ignored AWS_ENDPOINT_URL for `rds`
# and asked AWS itself), and any other connection goes to a proxy that is not there.
real=$(PATH=${PATH#"$T/bin:"} command -v aws) || { echo "no aws command: see the top of this file" >&2; exit 1; }
printf '#!/bin/bash\nexec "%s" --endpoint-url "%s" "$@"\n' "$real" "$AWS_ENDPOINT_URL" > "$T/bin/aws"; chmod +x "$T/bin/aws"
export HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 AWS_MAX_ATTEMPTS=2
export AWS_CONFIG_FILE=$T/none AWS_SHARED_CREDENTIALS_FILE=$T/none AWS_EC2_METADATA_DISABLED=true
export AMI_x86_64=ami-785db401 AMI_arm64=ami-785db401 MY_IP=203.0.113.7 LAB_WAIT=0
moto_server -H 127.0.0.1 -p "$PORT" > "$T/moto.log" 2>&1 & MOTO=$!
trap 'kill $MOTO 2>/dev/null; rm -rf -- "${T:?}"' EXIT
for _ in $(seq 50); do curl -s "$AWS_ENDPOINT_URL/moto-api/" >/dev/null && break; sleep 0.2; done
A=$T/cloud/aws.sh
is() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1"; bad=1; fi; }
run() { echo "\$ aws.sh $*"; "$A" "$@" 2>&1 | sed 's/^/    /'; RC=${PIPESTATUS[0]}; }
q() { aws ec2 "$@" --output text; }

run plan b
BUDGET_USD=90 run up a
is "up over the budget is refused with exit 3" '[ $RC = 3 ]'
is "and made nothing" '[ "$(q describe-instances --query "length(Reservations)")" = 0 ] && [ ! -f "$T/cloud/.state/run" ]'
run up a
is "up a" '[ $RC = 0 ]'
R=$(cat "$T/cloud/.state/run")
is "three machines run, in one zone" '[ "$(q describe-instances --filters Name=tag:Run,Values=$R Name=instance-state-name,Values=running --query "Reservations[].Instances[].Placement.AvailabilityZone" | tr "\t" "\n" | sort | uniq -c | tr -s " ")" = " 3 us-east-1a" ]'
is "each ends itself when it powers off" '! for i in $(awk "{print \$2}" "$T/cloud/.state/hosts.a"); do aws ec2 describe-instance-attribute --instance-id $i --attribute instanceInitiatedShutdownBehavior --query InstanceInitiatedShutdownBehavior.Value --output text; done | grep -v terminate'
is "each has the deadline in its user data" '! for i in $(awk "{print \$2}" "$T/cloud/.state/hosts.a"); do aws ec2 describe-instance-attribute --instance-id $i --attribute userData --query UserData.Value --output text | base64 -d | grep -c lab-deadline.timer; done | grep -x 0'
is "IMDSv2 only" '[ "$(q describe-instances --filters Name=tag:Run,Values=$R --query "Reservations[].Instances[].MetadataOptions.HttpTokens" | tr "\t" "\n" | sort -u)" = required ]'
is "ssh only from this address; all else only from the group" '[ "$(q describe-security-groups --group-ids "$(cat "$T/cloud/.state/sg.main")" --query "SecurityGroups[0].IpPermissions[].IpRanges[].CidrIp")" = 203.0.113.7/32 ]'
run up a; is "a second up of a stage that is up is refused" '[ $RC = 1 ] && [ "$(wc -l < "$T/cloud/.state/ledger")" = 1 ]'
run up b
is "up b beside it" '[ $RC = 0 ]'
is "three databases in three zones" '[ "$(grep ^pg "$T/cloud/.state/hosts.b" | cut -d" " -f6 | sort -u | wc -l)" = 3 ]'
BUDGET_USD=380 run up c
is "the third stage would pass the budget: refused" '[ $RC = 3 ]'
run status
run push b
is "push gives the load generator the key and the others its public half" 'grep -q "node_key" "$T/calls" && grep -q "authorized_keys" "$T/calls"'
before=$(cut -d' ' -f1,2,5 "$T/cloud/.state/hosts.b"); run stop b pg2; is "forced stop" '[ $RC = 0 ] && [ "$(q describe-instances --instance-ids "$(awk "/^pg2/{print \$2}" "$T/cloud/.state/hosts.b")" --query "Reservations[0].Instances[0].State.Name")" = stopped ]'
run start b pg2; is "start: same machine, same private address" '[ $RC = 0 ] && [ "$before" = "$(cut -d" " -f1,2,5 "$T/cloud/.state/hosts.b")" ]'
sg() { q describe-instances --instance-ids "$(awk '/^pg3/{print $2}' "$T/cloud/.state/hosts.b")" --query "Reservations[0].Instances[0].SecurityGroups[].GroupId"; }
run cut b pg3; is "cut: only the cut group" '[ $RC = 0 ] && [ "$(sg)" = "$(cat "$T/cloud/.state/sg.cut")" ]'
is "the cut group lets nothing out" '[ "$(q describe-security-groups --group-ids "$(cat "$T/cloud/.state/sg.cut")" --query "length(SecurityGroups[0].IpPermissionsEgress)")" = 0 ]'
run heal b pg3; is "heal: the main group again" '[ $RC = 0 ] && [ "$(sg)" = "$(cat "$T/cloud/.state/sg.main")" ]'
echo "\$ run.sh setup b; run.sh go b; run.sh event lose; run.sh event cut"
{ "$T/cloud/run.sh" setup b && "$T/cloud/run.sh" go b && "$T/cloud/run.sh" event lose && CUT_S=0 "$T/cloud/run.sh" event cut; } 2>&1 | sed 's/^/    /'; RC=${PIPESTATUS[0]}
is "run.sh: setup, start and both events of stage b" '[ $RC = 0 ] && grep -q "node.sh setup cluster" "$T/calls" && grep -q "node.sh setup spare" "$T/calls" && grep -q "unit=lab-stage-b" "$T/calls" && grep -q "finish lose pg1" "$T/calls" && grep -q "finish cut pg1" "$T/calls"'
CUT_S=0 "$T/cloud/run.sh" events > "$T/events" 2>&1; RC=$?; sed 's/^/    /' "$T/events"
is "run.sh events: two rounds, the second after the quiet hours" '[ $RC = 0 ] && [ "$(grep -c "stopping pg1 by force" "$T/events")" = 2 ] && [ "$(grep -c "cutting pg1 off" "$T/events")" = 2 ] && [ "$(grep -c "second round starts" "$T/events")" = 1 ]'
is "after them all five machines of b run" '[ "$(q describe-instances --filters "Name=tag:Name,Values=b-*" Name=instance-state-name,Values=running --query "Reservations[].Instances[].InstanceId" | wc -w)" = 5 ]'
is "and the one that was cut off is in the main group" '[ "$(q describe-instances --filters "Name=tag:Name,Values=b-pg1" --query "Reservations[].Instances[].SecurityGroups[].GroupId")" = "$(cat "$T/cloud/.state/sg.main")" ]'
run up d; is "stage d without a price for RDS is refused" '[ $RC != 0 ]'
PRICE_RDS_HOUR=0.35 BUDGET_USD=600 run up d; is "stage d with one" '[ $RC = 0 ] && [ -s "$T/cloud/.state/rds-host" ]'
is "the database is not public, and tagged" '[ "$(aws rds describe-db-instances --query "DBInstances[].PubliclyAccessible" --output text)" = False ] && aws rds describe-db-instances --query "DBInstances[].TagList[]" --output text | grep -q "$R"'
run push d; is "push gives stage d's load generator the database's address and password" 'grep -q "rds-password .*:/lab/" "$T/calls"'
v=$(aws ec2 create-volume --availability-zone us-east-1a --size 1 --tag-specifications "ResourceType=volume,Tags=[{Key=Project,Value=calipers-lab},{Key=Run,Value=$R}]" --query VolumeId --output text)
run down; is "down with a volume left over: listed, exit 1" '[ $RC = 1 ]'
is "every machine is terminated" '[ -z "$(q describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,stopped --query "Reservations[].Instances[].InstanceId")" ]'
aws ec2 delete-volume --volume-id "$v"
run down; is "down again: nothing left, exit 0" '[ $RC = 0 ]'
run list
run alarm nobody@example.com; is "budget alarm" '[ $RC = 0 ]'
run quota   # (the mock has no quota for EC2: its error is expected)
# ---- the plan for 20 USD
rm -rf -- "${T:?}/cloud/.state"; export LAB_EXTRA=$T/cloud/cheap.env
for s in smoke b a; do run up $s; is "cheap: up $s" '[ $RC = 0 ]'; done
R=$(cat "$T/cloud/.state/run"); sum=$(for s in smoke b a; do "$A" plan $s | sed -n 's/.*= \([0-9.]*\) USD$/\1/p'; done | awk '{t += $1} END {print t}'); echo "    worst case of all three: $sum USD"
is "cheap: the worst case of all three is under 20 USD" 'awk "BEGIN{exit !($sum > 5 && $sum < 20)}"'
is "cheap: seven machines, only of the small types" '[ "$(q describe-instances --filters Name=tag:Run,Values=$R Name=instance-state-name,Values=running --query "Reservations[].Instances[].InstanceType" | tr "\t" "\n" | sort | uniq -c | tr -s " " | tr "\n" ",")" = " 2 c8i.large, 4 i8g.large, 1 i8g.xlarge," ]'
is "cheap: three databases in three zones" '[ "$(grep ^pg "$T/cloud/.state/hosts.b" | cut -d" " -f6 | sort -u | wc -l)" = 3 ]'
is "cheap: each machine type is in the policy" '! for t in $(sed -n "s/^MACHINES_[a-z0-9]*=//p" "$T/cloud/cheap.env" | tr " \"" "\n\n" | cut -d: -f2 -s | sort -u); do grep -q "\"$t\"" "$T/cloud/iam-policy.json" || echo "$t"; done | grep .'
run up c; is "cheap: stage c is not offered" '[ $RC != 0 ]'
run push b; is "cheap: the machines get the small settings" 'grep -q "extra.env .*:/lab/" "$T/calls" && grep -q LAB_SIZE=cheap "$T/cloud/.state/extra.env"'
run down; is "cheap: down" '[ $RC = 0 ]'
BUDGET=$(sed -n 's/^BUDGET_USD=\([0-9]*\).*/\1/p' "$T/cloud/cheap.env"); sed 's/^HOURS_b=7/HOURS_b=40/; s/HOURS_b=7;/HOURS_b=40;/' "$T/cloud/cheap.env" > "$T/cloud/long.env"
LAB_EXTRA=$T/cloud/long.env run up b; is "cheap: a stage b of 40 hours would pass $BUDGET USD: refused, and nothing is made" '[ $RC = 3 ] && [ -z "$(q describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,stopped --query "Reservations[].Instances[].InstanceId")" ]'
unset LAB_EXTRA

"$T/cloud/run.sh" report > "$T/report" 2>&1; RC=$?; is "run.sh report without results: exit 2" '[ $RC = 2 ]'
[ -z "${KEEP_CALLS:-}" ] || cp "$T/calls" "$KEEP_CALLS"
echo; [ $bad = 0 ] && echo "all checks passed" || echo "SOME CHECKS FAILED"; exit $bad
