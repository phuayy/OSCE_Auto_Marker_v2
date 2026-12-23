#!/usr/bin/env bash
# Remove everything deploy/gcp/setup.sh created, so nothing keeps billing.
#
#   bash deploy/gcp/teardown.sh                 # asks before deleting
#   bash deploy/gcp/teardown.sh --keep-disk     # delete the VM but keep its disk (all data) and backups
#   bash deploy/gcp/teardown.sh --delete-project
#                                               # shut down the whole project instead
#
# WARNING: without --keep-disk this deletes every video, transcript, score and
# account stored on the marker, and its daily backups. The only way back is
# Google's recycle bin, which keeps a deleted backup for 3 more days (see
# "Daily backups" in README.md, also for emptying it).
# Backups are deleted only of a disk that went with the VM, in this run or in one
# that stopped half way. Every disk that still exists at the end is listed.
#
# Options:
#   --project ID       the project (default: the gcloud default project)
#   --keep-disk        keep the VM's disk (about US$0.10 per GB per month) and its daily backups
#   --delete-project   shut down the whole Google Cloud project (30 days to undo)
#   --yes              do not ask (still requires --project)

set -Euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=setup/common.sh source-path=SCRIPTDIR
source "$HERE/setup/common.sh"

ARG_PROJECT="" KEEP_DISK=0 DELETE_PROJECT=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) ARG_PROJECT="$2"; shift 2 ;;
    --keep-disk) KEEP_DISK=1; shift ;;
    --delete-project) DELETE_PROJECT=1; shift ;;
    --yes|-y) export OSCE_ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,21p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "Unknown option $1 (see --help)" ;;
  esac
done

require_gcloud
PROJECT="${ARG_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
if [[ -z "$ARG_PROJECT" ]]; then
  ask PROJECT "Project to remove the marker from" "$PROJECT"
fi
[[ -n "$PROJECT" ]] || die "No project given."
if [[ "${OSCE_ASSUME_YES:-0}" == 1 && -z "$ARG_PROJECT" ]]; then
  die "--yes needs --project, so nothing is deleted by accident."
fi
gcloud projects describe "$PROJECT" >/dev/null 2>&1 || die "Project $PROJECT not found (or you cannot see it)."

config_load || warn "No saved settings found; looking for resources by their default names."
INSTANCE="${INSTANCE:-$OSCE_INSTANCE_DEFAULT}"

FAILED=0
# is_gone disks|instances NAME ZONE: 0 when Google says there is none, 1 when
# there is one, 2 when it does not say. A list proves nothing here: it can leave
# out a zone that does not answer.
is_gone() {
  local out
  if out="$(gc compute "$1" describe "$2" --zone "$3" --format='value(name)' 2>&1)"; then return 1; fi
  if grep -qiE "$NOT_FOUND" <<<"$out"; then return 0; fi
  warn "Could not check ${1%s} $2 in $3: $(head -n3 <<<"$out")"
  return 2
}
NOT_FOUND='not found|does not exist|NOT_FOUND'

# Where the VM is now, which the saved settings may not know. Empty: there is none,
# unless VM_LOOKUP_FAILED.
VM_LOOKUP_FAILED=0
if VM_ZONE="$(gc compute instances list --filter="name=$INSTANCE" --format='value(zone.basename())')"; then
  if [[ -n "${ZONE:-}" ]] && { grep -qx "$ZONE" <<<"$VM_ZONE" || ! is_gone instances "$INSTANCE" "$ZONE"; }; then
    VM_ZONE="$ZONE"
  fi
  VM_ZONE="${VM_ZONE%%$'\n'*}"
else
  warn "Could not look for the VM (message above)."; FAILED=1; VM_LOOKUP_FAILED=1
  VM_ZONE="${ZONE:-}"
fi
if [[ -z "${REGION:-}" && -n "$VM_ZONE" ]]; then REGION="${VM_ZONE%-*}"; fi
# A run after the one that deleted the VM and the saved settings.
if [[ -z "${REGION:-}" ]]; then
  if found="$(gc compute addresses list --filter="name=$OSCE_ADDRESS" --format='value(region.basename())' &&
      gc run services list --filter="metadata.name=$OSCE_GATE_SERVICE" --format='value(region)')"; then
    REGION="${found%%$'\n'*}"
  else
    warn "Could not look for the static IP and the start page (message above)."; FAILED=1
  fi
fi

if [[ "$DELETE_PROJECT" == 1 ]]; then
  printf '\n%sThis shuts down the whole project %s%s and everything in it,\n' "$_R$_B" "$PROJECT" "$_N"
  printf 'not only the marker. Google keeps it recoverable for 30 days.\n'
else
  printf '\n%sThis deletes the OSCE marker from project %s:%s\n' "$_R$_B" "$PROJECT" "$_N"
  printf '  the VM %s%s, the start page, the static IP, the firewall rule,\n' "$INSTANCE" "${VM_ZONE:+ ($VM_ZONE)}"
  printf '  the service accounts, the secrets and the two storage buckets.\n'
  if [[ "$KEEP_DISK" == 1 ]]; then
    printf '  The VM disk (all marker data) and its daily backups are %sKEPT%s.\n' "$_G" "$_N"
  elif [[ -z "$VM_ZONE" && "$VM_LOOKUP_FAILED" == 1 ]]; then
    printf '  The VM could not be looked up, so neither it nor its disk is deleted.\n'
  elif [[ -z "$VM_ZONE" ]]; then
    printf '  There is no such VM any more, so no disk is deleted: those left are listed at the end.\n'
  else
    printf '  %sThe VM disk, every video, score and account on it, and its daily backups are deleted.%s\n' "$_R" "$_N"
    printf '  Google keeps the deleted backups in a recycle bin for 3 more days.\n'
  fi
fi

if [[ "${OSCE_ASSUME_YES:-0}" != 1 ]]; then
  read -r -p "    Type the project ID ($PROJECT) to confirm: " reply || true
  [[ "$reply" == "$PROJECT" ]] || die "Not confirmed; nothing was deleted."
fi

if [[ "$DELETE_PROJECT" == 1 ]]; then
  gcloud projects delete "$PROJECT" --quiet || die "Project $PROJECT was not shut down (message above). Nothing was deleted."
  ok "Project $PROJECT is shut down (restore within 30 days: gcloud projects undelete $PROJECT)"
  exit 0
fi

# Each step tolerates "already gone", so a half-finished teardown can be run again.
try() {
  local what="$1"; shift
  local out
  if out="$("$@" 2>&1)"; then
    ok "$what"
  elif grep -qiE "$NOT_FOUND" <<<"$out"; then
    ok "$what (already gone)"
  else
    warn "$what failed: $(head -n3 <<<"$out")"
    FAILED=1
    return 1
  fi
}

step "Removing the start page"
if [[ -n "${REGION:-}" ]]; then
  try "Deleted Cloud Run service $OSCE_GATE_SERVICE" gc run services delete "$OSCE_GATE_SERVICE" --region "$REGION"
fi

step "Removing the VM"
vm_disks=""   # "name id" lines
VM_GONE=0
if [[ -n "$VM_ZONE" ]]; then
  # Asked of the VM: after a restore its disk has another name than the VM.
  if disks="$(gc compute instances list --filter="name=$INSTANCE" --zones "$VM_ZONE" --flatten=disks \
      --format='value(disks.source.basename())')" && [[ -n "$disks" ]]; then
    for disk in $disks; do
      if ! id="$(gc compute disks describe "$disk" --zone "$VM_ZONE" --format='value(id)')"; then
        warn "Could not identify disk $disk (message above); its backups will be left."; FAILED=1
        id=""
      fi
      vm_disks+="$disk $id"$'\n'
    done
  else
    warn "Could not read the VM's disks (message above); their backups will be left."; FAILED=1
  fi
  if [[ "$KEEP_DISK" == 1 ]]; then
    try "Deleted VM $INSTANCE" gc compute instances delete "$INSTANCE" --zone "$VM_ZONE" --keep-disks all && VM_GONE=1
  else
    try "Deleted VM $INSTANCE" gc compute instances delete "$INSTANCE" --zone "$VM_ZONE" --delete-disks all && VM_GONE=1
  fi
elif [[ "$VM_LOOKUP_FAILED" == 1 ]]; then
  warn "The VM $INSTANCE could not be looked up, so it was not deleted. If it exists, it keeps costing money."
else
  info "No VM named $INSTANCE found."
fi

# What is left is read now, not concluded from the steps above: the VM or its
# disk may have gone, or been kept, some other way.
LEFT_DISKS="" OTHER_DISKS=""   # "name zone [VMs using it]" lines
keep_schedule="$KEEP_DISK"
if disks="$(gc compute disks list --format='value(name,zone.basename(),resourcePolicies,users.basename())' | tr '\t' '|')"; then
  while IFS='|' read -r -u 3 disk where policies users; do
    [[ -n "$disk" ]] || continue
    where="${where:-regional}"
    if [[ "$policies;" == *"/$OSCE_SNAPSHOT_SCHEDULE;"* ]]; then
      keep_schedule=1
      LEFT_DISKS+="$disk $where $users"$'\n'
    elif grep -q "^$disk " <<<"$vm_disks" && [[ "$where" == "$VM_ZONE" || "$where" == regional ]]; then
      LEFT_DISKS+="$disk $where $users"$'\n'
    else
      OTHER_DISKS+="$disk $where $users"$'\n'
    fi
  done 3<<<"$disks"
else
  warn "Could not list the disks that are left (message above). The marker's data may still be on one:"
  warn "  gcloud compute disks list --project $PROJECT"
  FAILED=1; keep_schedule=1
fi
# Each of the VM's disks by name: its backups go only when Google says it is gone.
while read -r -u 3 disk id; do
  if [[ -z "$disk" ]] || grep -qE "^$disk ($VM_ZONE|regional) " <<<"$LEFT_DISKS"; then continue; fi
  is_gone disks "$disk" "$VM_ZONE"; gone=$?
  if [[ "$gone" == 0 && "$KEEP_DISK" == 1 ]]; then
    warn "Disk $disk is gone, although this run kept it. Its backups are kept."
  elif [[ "$gone" == 0 && "$VM_GONE" == 1 && -n "$id" ]]; then
    ok "Disk $disk is deleted"
    # Saved now, so a second run still knows whose backups it may delete.
    TEARDOWN_DISKS="${TEARDOWN_DISKS:-} $id"
    config_save
  else
    keep_schedule=1
    if [[ "$gone" == 1 ]]; then
      LEFT_DISKS+="$disk $VM_ZONE"$'\n'
    else
      warn "Not certain that disk $disk is deleted, so its backups are left."; FAILED=1
    fi
  fi
done 3<<<"$vm_disks"

step "Removing the daily backups"
LEFT_SNAPSHOTS="" LEFT_SCHEDULES=""
# Only what the schedule made: a snapshot someone took by hand has no such label.
if snapshots="$(gc compute snapshots list --filter="labels.$OSCE_SNAPSHOT_LABEL" --format='value(name,sourceDiskId)')"; then
  while read -r -u 3 snapshot id; do
    if [[ "$KEEP_DISK" == 0 && -n "$id" && " ${TEARDOWN_DISKS:-} " == *" $id "* ]]; then
      try "Deleted backup $snapshot" gc compute snapshots delete "$snapshot" || keep_schedule=1
    elif [[ -n "$snapshot" ]]; then
      LEFT_SNAPSHOTS+="$snapshot"$'\n'
    fi
  done 3<<<"$snapshots"
else
  warn "Could not list the backups (message above)."; FAILED=1; keep_schedule=1
fi
# Without its schedule a snapshot never expires, so the schedule stays with them.
if [[ -n "$LEFT_SNAPSHOTS" ]]; then keep_schedule=1; fi
if schedules="$(gc compute resource-policies list --filter="name=$OSCE_SNAPSHOT_SCHEDULE" --format='value(region.basename())')"; then
  for r in $schedules; do
    if [[ "$keep_schedule" == 1 ]]; then
      LEFT_SCHEDULES+="$r"$'\n'
    else
      try "Deleted the backup schedule" gc compute resource-policies delete "$OSCE_SNAPSHOT_SCHEDULE" --region "$r"
    fi
  done
else
  warn "Could not look for the backup schedule (message above)."; FAILED=1
fi
if [[ -n "$LEFT_SCHEDULES$LEFT_SNAPSHOTS" ]]; then info "Left some in place: see the list at the end."; fi

step "Removing the network pieces"
if [[ -n "${REGION:-}" ]]; then
  try "Released static IP" gc compute addresses delete "$OSCE_ADDRESS" --region "$REGION"
fi
try "Deleted firewall rule" gc compute firewall-rules delete "$OSCE_FIREWALL_WEB"

step "Removing secrets"
for s in "$OSCE_SECRET_ADMIN" "$OSCE_SECRET_GATE" "$OSCE_SECRET_HF"; do
  try "Deleted secret $s" gc secrets delete "$s"
done

step "Removing service accounts and roles"
try "Removed the gate's project permission" gcloud projects remove-iam-policy-binding "$PROJECT" \
  --member "serviceAccount:$(sa_email "$OSCE_GATE_SA")" --role "projects/$PROJECT/roles/$OSCE_GATE_OPS_ROLE" --condition=None --quiet
try "Deleted service account $OSCE_GATE_SA" gc iam service-accounts delete "$(sa_email "$OSCE_GATE_SA")"
try "Deleted service account $OSCE_VM_SA" gc iam service-accounts delete "$(sa_email "$OSCE_VM_SA")"
try "Deleted role $OSCE_GATE_ROLE" gc iam roles delete "$OSCE_GATE_ROLE"
try "Deleted role $OSCE_GATE_OPS_ROLE" gc iam roles delete "$OSCE_GATE_OPS_ROLE"

step "Removing storage buckets"
try "Deleted gs://$(history_bucket)" gcloud storage rm --recursive --quiet "gs://$(history_bucket)"
try "Deleted gs://$(deploy_bucket)" gcloud storage rm --recursive --quiet "gs://$(deploy_bucket)"
local_cfg="$(config_local_path)"
if [[ -f "$local_cfg" && "$FAILED" == 0 ]]; then   # a second run needs them
  : >"$local_cfg"
  ok "Cleared saved settings on this computer"
fi

cat <<EOF

Left in place (the first three cost nothing, or almost nothing):
  - The Google sign-in client (APIs & Services -> Credentials); delete it there if you like.
  - Built start-page images in Artifact Registry repository 'cloud-run-source-deploy'
    (a few hundred MB, cents a month): https://console.cloud.google.com/artifacts?project=$PROJECT
  - The enabled APIs and billing link.
EOF
printf '  - Any snapshot taken by hand. It holds student data too, and it costs money:\n'
printf '      gcloud compute snapshots list --project %s\n' "$PROJECT"

place() { if [[ "$1" == regional ]]; then printf 'region %s' "${REGION:-REGION}"; else printf 'zone %s' "$1"; fi; }
list_disks() {   # stdin: "name zone [VMs using it]" lines
  local name where users
  while read -r name where users; do
    [[ -z "$name" ]] || printf '  - disk %s in %s%s\n' "$name" "$where" "${users:+, in use by VM $users}"
  done
}
if [[ -n "$LEFT_DISKS$LEFT_SNAPSHOTS$LEFT_SCHEDULES" ]]; then
  printf '\nAlso left, with the marker'\''s data. These keep costing money:\n'
  list_disks <<<"$LEFT_DISKS"
  while read -r name; do [[ -z "$name" ]] || printf '  - daily backup %s\n' "$name"; done <<<"$LEFT_SNAPSHOTS"
  while read -r name; do [[ -z "$name" ]] || printf '  - the backup schedule in %s (free; without it the backups never expire)\n' "$name"; done <<<"$LEFT_SCHEDULES"
  printf 'To remove them, in this order:\n'
  while read -r name where _; do [[ -z "$name" ]] || printf '  gcloud compute disks delete %s --%s --project %s\n' "$name" "$(place "$where")" "$PROJECT"; done <<<"$LEFT_DISKS"
  while read -r name; do [[ -z "$name" ]] || printf '  gcloud compute resource-policies delete %s --region %s --project %s\n' "$OSCE_SNAPSHOT_SCHEDULE" "$name" "$PROJECT"; done <<<"$LEFT_SCHEDULES"
  if [[ -n "$LEFT_SNAPSHOTS$LEFT_SCHEDULES" ]]; then
    printf '  gcloud compute snapshots list --filter=labels.%s --project %s\n' "$OSCE_SNAPSHOT_LABEL" "$PROJECT"
    printf '  gcloud compute snapshots delete NAME ... --project %s     # the names that listed\n' "$PROJECT"
    printf 'Google keeps a deleted backup in its recycle bin for 3 more days. "Daily backups" in\n'
    printf 'deploy/gcp/README.md says how to empty it.\n'
  fi
fi
if [[ -n "$OTHER_DISKS" ]]; then
  printf '\nOther disks in this project. One of them may be the marker'\''s (kept earlier, or restored under\n'
  printf 'another name): this script cannot tell. They keep costing money, so look before you delete one:\n'
  list_disks <<<"$OTHER_DISKS"
  printf '  gcloud compute disks describe NAME --zone ZONE --project %s\n' "$PROJECT"
fi
if [[ -n "$LEFT_DISKS$LEFT_SNAPSHOTS$LEFT_SCHEDULES$OTHER_DISKS" ]]; then DONE="Done, apart from the list above."; fi

if [[ "$FAILED" == 1 ]]; then
  die "Some steps failed (see the ! lines above). Run the same command again to retry them."
fi
ok "${DONE:-Done.}"
