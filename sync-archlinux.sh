#!/bin/bash
set -euo pipefail
export LC_ALL=C

: "${AWS_ACCESS_KEY_ID:?AWS_ACCESS_KEY_ID is required}"
: "${AWS_SECRET_ACCESS_KEY:?AWS_SECRET_ACCESS_KEY is required}"
: "${AWS_BUCKET_NAME:?AWS_BUCKET_NAME is required}"
: "${AWS_ENDPOINT_URL:?AWS_ENDPOINT_URL is required}"
if [[ "$AWS_ENDPOINT_URL" != https://?* ]]; then
    echo '[ERROR] AWS_ENDPOINT_URL must use HTTPS' >&2
    exit 1
fi
if [[ -z "${AWS_REGION:-}" ]]; then
    if [[ "$AWS_ENDPOINT_URL" =~ ^https://s3\.([a-z0-9-]+)\.[a-z0-9.-]+(:[0-9]+)?(/|$) ]]; then
        AWS_REGION="${BASH_REMATCH[1]}"
    else
        echo '[ERROR] Cannot infer region from AWS_ENDPOINT_URL; set AWS_REGION' >&2
        exit 1
    fi
fi
export AWS_REGION
if [[ ! "$AWS_BUCKET_NAME" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo '[ERROR] Invalid bucket name' >&2
    exit 1
fi

MIRROR_BASE='https://mirrors.ocf.berkeley.edu/archlinux'
PARALLEL_JOBS=5
PACKAGE_PATTERN='^[a-zA-Z0-9][a-zA-Z0-9_@+:.%-]*[.]pkg[.]tar[.](zst|xz)$'
TEMP_DIR=$(mktemp -d -t arch-mirror.XXXXXXXXXX)
trap 'rm -rf -- "$TEMP_DIR"' EXIT
trap 'echo "[ERROR] Mirror sync failed at line $LINENO" >&2' ERR

export AWS_CONFIG_FILE="$TEMP_DIR/aws.conf"
export AWS_PAGER=''
cat > "$AWS_CONFIG_FILE" <<'CONFIG'
[default]
retry_mode = standard
max_attempts = 3
request_checksum_calculation = when_required
response_checksum_validation = when_required
s3 =
    addressing_style = path
    max_concurrent_requests = 1
CONFIG

aws_s3() {
    aws --endpoint-url "$AWS_ENDPOINT_URL" --region "$AWS_REGION" "$@"
}

list_remote() {
    # AWS CLI automatically follows all ListObjectsV2 pages.
    aws_s3 s3api list-objects-v2 --bucket "$AWS_BUCKET_NAME" --prefix "$prefix" \
        --delimiter / --output json > "$TEMP_DIR/remote.json"
    python3 - "$prefix" "$TEMP_DIR/remote.json" > "$TEMP_DIR/remote.sizes" <<'PYTHON'
import json
import sys

prefix = sys.argv[1]
with open(sys.argv[2]) as stream:
    for item in (json.load(stream).get('Contents') or []):
        key = item['Key']
        name = key[len(prefix):]
        if key.startswith(prefix) and name and '/' not in name and not any(c.isspace() for c in name):
            print(item['Size'], name)
PYTHON
    awk '{ print $2 }' "$TEMP_DIR/remote.sizes" > "$TEMP_DIR/remote.names"
}

transfer() {
    local file="$1" staging downloaded=0 mirror size
    staging=$(mktemp -d "$TEMP_DIR/package.XXXXXXXXXX")
    trap "rm -rf -- '$staging'" EXIT
    printf '[INFO] %s: downloading %s\n' "$repo" "$file"
    for mirror in "$MIRROR_BASE" https://frankfurt.mirror.pkgbuild.com https://ftp.halifax.rwth-aachen.de/archlinux; do
        if curl --fail --silent --show-error --location --retry 2 \
            --output "$staging/$file" "$mirror/$repo/os/x86_64/$file"; then
            downloaded=1
            break
        fi
    done
    [[ "$downloaded" == 1 && -s "$staging/$file" ]]
    size=$(awk -v name="$file" '$1 == name { print $2 }' "$TEMP_DIR/expected.sizes")
    [[ "$size" == '?' || "$(stat -c %s "$staging/$file")" == "$size" ]]
    awk -v name="$file" '$2 == name' "$TEMP_DIR/expected.sha256" > "$staging/checksums"
    if [[ -s "$staging/checksums" ]]; then
        (cd "$staging" && sha256sum --check --quiet checksums)
    fi
    aws_s3 s3 cp "$staging/$file" "$target_dir/$file" --only-show-errors
    report_transfer "$file" "$(stat -c %s "$staging/$file")"
}

report_transfer() (
    local file="$1" bytes="$2" done total_bytes
    flock -x 9
    read -r done total_bytes < "$TEMP_DIR/transfer.progress"
    done=$((done + 1))
    total_bytes=$((total_bytes + bytes))
    printf '%s %s\n' "$done" "$total_bytes" > "$TEMP_DIR/transfer.progress"
    awk -v repo="$repo" -v file="$file" -v done="$done" -v total="$TRANSFER_TOTAL" \
        -v bytes="$total_bytes" -v start="$TRANSFER_STARTED" -v now="$EPOCHREALTIME" 'BEGIN {
        elapsed = now - start
        if (elapsed < 0.001) elapsed = 0.001
        eta = int(elapsed * (total - done) / done + 0.5)
        printf "[OK] %s: uploaded %s (%d/%d, %.2f MiB/s avg, ETA %02d:%02d:%02d)\n",
            repo, file, done, total, bytes / 1048576 / elapsed, int(eta / 3600), int(eta / 60) % 60, eta % 60
    }'
) 9>"$TEMP_DIR/transfer.lock"
export -f aws_s3 transfer report_transfer
export TEMP_DIR MIRROR_BASE AWS_BUCKET_NAME

curl --fail --silent --show-error --location --retry 2 \
    --output "$TEMP_DIR/lastsync" "$MIRROR_BASE/lastsync"
if [[ ! "$(cat "$TEMP_DIR/lastsync")" =~ ^[0-9]+$ ]]; then
    echo '[ERROR] Invalid upstream lastsync' >&2
    exit 1
fi

marker_key='archlinux-mirror/lastupdate'
mirror_target="s3://$AWS_BUCKET_NAME/archlinux-mirror"

fetch_lastupdate() {
    curl --fail --silent --show-error --location --retry 2 --proto '=https' \
        --output "$1" "$MIRROR_BASE/lastupdate"
    if [[ ! "$(cat "$1")" =~ ^[0-9]+$ ]]; then
        echo '[ERROR] Invalid upstream lastupdate' >&2
        return 1
    fi
}

publish_timestamp() {
    aws_s3 s3 cp "$TEMP_DIR/$1" "$mirror_target/$1" \
        --content-type text/plain --cache-control no-cache --only-show-errors
}

fetch_lastupdate "$TEMP_DIR/lastupdate"
# List the exact key before downloading it: a missing marker is normal, but
# an authorization or network error must not silently trigger a full sync.
marker_exists=$(aws_s3 s3api list-objects-v2 --bucket "$AWS_BUCKET_NAME" --prefix "$marker_key" \
    --output json --query "contains(Contents[].Key || \`[]\`, '$marker_key')")
case "$marker_exists" in
    true)
        aws_s3 s3 cp "$mirror_target/lastupdate" "$TEMP_DIR/published.lastupdate" --only-show-errors
        if [[ "$(cat "$TEMP_DIR/lastupdate")" == "$(cat "$TEMP_DIR/published.lastupdate")" ]]; then
            publish_timestamp lastsync
            echo '[OK] Arch mirror unchanged; refreshed lastsync'
            exit 0
        fi
        ;;
    false) ;;
    *) echo '[ERROR] Unexpected S3 lastupdate listing' >&2; exit 1 ;;
esac

for repo in core multilib extra; do
    echo "[INFO] Syncing $repo"
    metadata="$TEMP_DIR/$repo"
    mkdir "$metadata"
    source_url="$MIRROR_BASE/$repo/os/x86_64"
    prefix="archlinux-mirror/$repo/os/x86_64/"
    target_dir="s3://$AWS_BUCKET_NAME/${prefix%/}"
    export repo target_dir

    # Pin the databases before copying the packages they reference.
    for suffix in db files db.sig files.sig; do
        file="$repo.$suffix"
        if status=$(curl --fail --silent --show-error --location --retry 2 \
            --proto '=https' --write-out '%{http_code}' \
            --output "$metadata/$file" "$source_url/$file"); then
            [[ -s "$metadata/$file" ]]
        elif [[ "$suffix" == *.sig && ( "$status" == 404 || "$status" == 410 ) ]]; then
            rm -f -- "$metadata/$file"
        else
            echo "[ERROR] Could not download $file (HTTP $status)" >&2
            exit 1
        fi
    done
    for database in db files; do
        tar -xOf "$metadata/$repo.$database" --wildcards '*/desc' |
            awk '$0 == "%FILENAME%" { getline; print }' |
            sort -u > "$TEMP_DIR/$database.names"
        if [[ ! -s "$TEMP_DIR/$database.names" ]] ||
            grep -qEv "$PACKAGE_PATTERN" "$TEMP_DIR/$database.names"; then
            echo "[ERROR] Invalid or empty $repo.$database package list" >&2
            exit 1
        fi
    done
    if ! cmp -s "$TEMP_DIR/db.names" "$TEMP_DIR/files.names"; then
        echo "[ERROR] $repo.db and $repo.files describe different packages; retry later" >&2
        exit 1
    fi
    awk '{ print; print $0 ".sig" }' "$TEMP_DIR/db.names" |
        sort -u > "$TEMP_DIR/required.names"

    # HTTP directory listings contain rounded sizes; the database has exact byte counts.
    python3 - "$metadata/$repo.db" "$TEMP_DIR/expected.sha256" > "$TEMP_DIR/expected.sizes" <<'PY'
import base64
import hashlib
import sys
import tarfile

with tarfile.open(sys.argv[1]) as archive, open(sys.argv[2], 'w') as checksums:
    for entry in archive.getmembers():
        if not entry.isfile() or not entry.name.endswith('/desc'):
            continue
        with archive.extractfile(entry) as stream:
            fields = {}
            for block in stream.read().decode().strip().split('\n\n'):
                key, _, value = block.partition('\n')
                fields[key] = value
        name = fields['%FILENAME%']
        size = int(fields['%CSIZE%'])
        if size <= 0:
            raise ValueError(f'Invalid package size: {name}')
        signature = fields.get('%PGPSIG%')
        signature_size = len(base64.b64decode(signature, validate=True)) if signature else '?'
        checksum = fields['%SHA256SUM%']
        if len(checksum) != 64 or any(c not in '0123456789abcdef' for c in checksum):
            raise ValueError(f'Invalid package checksum: {name}')
        checksums.write(f'{checksum}  {name}\n')
        if signature:
            digest = hashlib.sha256(base64.b64decode(signature, validate=True)).hexdigest()
            checksums.write(f'{digest}  {name}.sig\n')
        print(f'{name}\t{size}')
        print(f'{name}.sig\t{signature_size}')
PY
    echo "[INFO] Listing $repo in Beget S3"
    list_remote
    awk 'FILENAME == ARGV[1] { if ($1 ~ /^[0-9]+$/) sizes[$2] = $1; next }
         $2 == "?" || !($1 in sizes) || sizes[$1] != $2 { print $1 }' \
        "$TEMP_DIR/remote.sizes" "$TEMP_DIR/expected.sizes" > "$TEMP_DIR/transfer.names"
    TRANSFER_TOTAL=$(wc -l < "$TEMP_DIR/transfer.names")
    echo "[INFO] $repo: $TRANSFER_TOTAL of $(wc -l < "$TEMP_DIR/required.names") files need transfer"
    printf '0 0\n' > "$TEMP_DIR/transfer.progress"
    TRANSFER_STARTED=$EPOCHREALTIME
    export TRANSFER_TOTAL TRANSFER_STARTED

    # Each worker stages one verified file; S3 publishes only complete uploads.
    xargs -r -d '\n' -P "$PARALLEL_JOBS" -I '{}' \
        bash -euo pipefail -c 'transfer "$1"' _ '{}' < "$TEMP_DIR/transfer.names"
    list_remote
    sort -u "$TEMP_DIR/remote.names" > "$TEMP_DIR/remote.sorted"
    comm -23 "$TEMP_DIR/required.names" "$TEMP_DIR/remote.sorted" > "$TEMP_DIR/missing.names"
    if [[ -s "$TEMP_DIR/missing.names" ]]; then
        echo "[ERROR] $repo is missing packages or signatures; keeping published databases" >&2
        cat "$TEMP_DIR/missing.names" >&2
        exit 1
    fi
    awk 'FILENAME == ARGV[1] { if ($1 ~ /^[0-9]+$/) sizes[$2] = $1; next }
         !($1 in sizes) || sizes[$1] <= 0 || ($2 != "?" && sizes[$1] != $2) { print $1 }' \
        "$TEMP_DIR/remote.sizes" "$TEMP_DIR/expected.sizes" > "$TEMP_DIR/incorrect.sizes"
    if [[ -s "$TEMP_DIR/incorrect.sizes" ]]; then
        echo "[ERROR] $repo has incomplete packages or signatures; keeping published databases" >&2
        cat "$TEMP_DIR/incorrect.sizes" >&2
        exit 1
    fi

    awk -v pattern="${PACKAGE_PATTERN%$}([.]sig)?$" '$0 ~ pattern' \
        "$TEMP_DIR/remote.sorted" > "$TEMP_DIR/remote.packages"
    comm -13 "$TEMP_DIR/required.names" "$TEMP_DIR/remote.packages" > "$TEMP_DIR/obsolete.names"
    aws_s3 s3 cp "$metadata/" "$target_dir/" --recursive --only-show-errors
    for database in db files; do
        signature="$repo.$database.sig"
        if [[ ! -f "$metadata/$signature" ]] &&
            grep -Fxq "$signature" "$TEMP_DIR/remote.sorted"; then
            aws_s3 s3 rm "$target_dir/$signature" --only-show-errors
        fi
    done
    while IFS= read -r file; do
        aws_s3 s3 rm "$target_dir/$file" --only-show-errors
    done < "$TEMP_DIR/obsolete.names"
    echo "[OK] $repo synchronized"
done

fetch_lastupdate "$TEMP_DIR/final.lastupdate"
if [[ "$(cat "$TEMP_DIR/lastupdate")" != "$(cat "$TEMP_DIR/final.lastupdate")" ]]; then
    echo '[ERROR] Upstream lastupdate changed during sync; retry to finish the new snapshot' >&2
    exit 1
fi
publish_timestamp lastupdate
publish_timestamp lastsync
echo '[OK] Arch mirror synchronization completed'
