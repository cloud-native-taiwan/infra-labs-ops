#!/usr/bin/env bash
# Managed by Ansible (setup-mariadb-backup.yml) - do not edit by hand.
#
# Usage: mariadb-backup-prune <backup dir> <full backups to keep>
#
# Deletes every backup chain (a full and its incrementals) older than the Nth
# newest completed full. mariadb-backup-full.service runs it after each
# successful full backup, so nothing is deleted while backups are failing.
set -euo pipefail

dir=$1
keep=$2
[[ $keep =~ ^[1-9][0-9]*$ ]] || { echo "keep count must be 1 or more: '$keep'" >&2; exit 2; }
cd "$dir"

# Only exact Kolla names count, never copies or symlinks. A chain's directories
# all end in the date and epoch of its full backup.
chain='[0-9]{2}-[0-9]{2}-[0-9]{4}-[1-9][0-9]{0,11}'
full_re="^full-$chain\$"
any_re="^(full|incr(-[0-9]{2}){5}-[0-9]{4}-since)-$chain\$"

# Kolla updates last_full_file only when a full succeeded. A failed run leaves
# a directory too; without the marker it never counts as a full to keep.
last_full=$(cat last_full_file)
current=$(basename "$(dirname "$last_full")")
[[ $current =~ $full_re && ! -L $current && ! -L $current/.complete && -s $current/$(basename "$last_full") ]] || { echo "no current full backup: '$current'" >&2; exit 1; }
touch "$current/.complete"

completed=$(for path in full-*; do
    [[ $path =~ $full_re && ! -L $path && -f $path/.complete ]] || continue
    echo "${path##*-}"
done | sort -rnu)
[[ ${completed%%$'\n'*} == "${current##*-}" ]] || { echo "$current is not the newest completed full" >&2; exit 1; }
cutoff=$(sed -n "${keep}p" <<<"$completed")
[[ -n $cutoff ]] || { echo "fewer than $keep completed full backups, nothing to delete"; exit 0; }

for path in *; do
    [[ $path =~ $any_re && -d $path && ! -L $path ]] || continue
    if ((${path##*-} < cutoff)); then
        echo "deleting $path"
        rm -rf -- "$path"
    fi
done
