#!/usr/bin/env bash
# es-dedup-rewrite.sh: the rewrite half of an Event Service duplicate cleanup
# for one decision (scripts/es-dedup.py): fetch the files it rewrites, skim
# them in the campaign image, put the clean copies back with a dry run first,
# then remove the local copies. The whole duplicates are detached beforehand
# with `es-dedup.py detach`.
#
#   es-dedup-rewrite.sh DECISION.json WORKDIR LOGDIR IMAGE
#
# WORKDIR holds the copies (tens of GB for a large task; keep it off the
# database's file system). LOGDIR keeps each step's log and the local
# decision. The execute step runs only when the dry run would copy, register
# and detach exactly the decision's rewrites.
set -euo pipefail
decision=${1:?decision}; work=${2:?workdir}; logs=${3:?logdir}; image=${4:?campaign image}
here=$(cd "$(dirname "$0")" && pwd); repo=$(dirname "$here")
py=/opt/swf-monitor/current/.venv/bin/python
tag=$(basename "$decision" .json)
quiet() { grep -v -i "insecurerequestwarning\|warnings.warn" || true; }

mkdir -p "$work" "$logs"
want=$("$py" -c 'import json,sys; print(sum(f["action"] == "rewrite" for f in json.load(open(sys.argv[1]))["files"]))' "$decision")
echo "$tag: $want files to rewrite"
[[ $want -gt 0 ]] || exit 0

"$py" "$here/es-dedup.py" fetch --decision "$decision" --workdir "$work" 2>&1 | quiet > "$logs/$tag-fetch.log"
cp "$work/decision-local.json" "$logs/$tag-local.json"
( unset SSL_CERT_FILE CURL_CA_BUNDLE REQUESTS_CA_BUNDLE
  cd "$work" && apptainer exec --bind "$work" --bind "$repo" "$image" \
      python3 "$here/es-dedup.py" skim --decision "$work/decision-local.json" --workdir "$work" ) \
    > "$logs/$tag-skim.log" 2>&1

"$py" "$here/es-dedup.py" home --decision "$work/decision-local.json" --workdir "$work" 2>&1 | quiet > "$logs/$tag-home-dry.log"
for step in copy register detach; do
    n=$(grep -c "^would $step " "$logs/$tag-home-dry.log" || true)
    if [[ $n -ne $want ]]; then
        echo "$tag: the dry run would $step $n files, the decision rewrites $want; nothing executed" >&2
        exit 3
    fi
done
"$py" "$here/es-dedup.py" home --decision "$work/decision-local.json" --workdir "$work" --execute 2>&1 | quiet > "$logs/$tag-home.log"
for step in copy register detach; do
    echo "$tag: $step $(grep -c "^$step " "$logs/$tag-home.log" || true)"
done

# The copies are registered and verified at the storage: the local ones go.
rm -f "${work:?}"/source/*.root "${work:?}"/*.root
rmdir "${work:?}/source" 2>/dev/null || true
echo "$tag: done"
