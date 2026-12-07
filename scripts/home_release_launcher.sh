#!/bin/bash -p
# Trusted-side primitive only. Never install/run this from an application tar.
# Caller supplies approved runtime/candidate/SHA/public config after a separate
# promotion decision. This template does not validate/activate that decision.
set -euf -o pipefail
IFS=$' \t\n'
umask 077

fail() { builtin printf '%s\n' "release_launcher:$1" >&2; exit 64; }
[[ $- == *p* ]] || fail privileged_bash_required
[[ $# == 5 ]] || fail trusted_arguments_required
runtime_dir=$1
candidate_dir=$2
release_sha=$3
public_mode=$4
public_origins=$5

for directory in "$runtime_dir" "$candidate_dir"; do
    [[ $directory == /* && $directory != / && $directory != */
       && $directory != *[!A-Za-z0-9_./-]* && $directory != *//*
       && $directory != */../* && $directory != */./*
       && $directory != */.. && $directory != */. ]] || fail directory_invalid
    [[ -d $directory && ! -L $directory ]] || fail directory_invalid
    physical_directory=$(builtin cd -P -- "$directory" && builtin pwd -P) || fail directory_invalid
    [[ $physical_directory == "$directory" ]] || fail directory_invalid
done
[[ $runtime_dir != "$candidate_dir" ]] || fail separate_runtime_required
[[ $release_sha =~ ^[0-9a-f]{40}$ ]] || fail release_sha_invalid
[[ $public_mode == 1 && -n $public_origins
   && $public_origins != *[!A-Za-z0-9.,:/_-]* ]] || fail public_config_required
[[ -x $runtime_dir/.venv/bin/python && -x $runtime_dir/.tools/node/bin/node ]] || fail runtime_missing
[[ -f $candidate_dir/backend/main.py && ! -L $candidate_dir/backend/main.py ]] || fail entrypoint_missing

# The parent must itself be trusted (including its dynamic-loader environment).
# -p ignores BASH_ENV/exported shell functions. Only the following explicit,
# non-secret values enter the interpreter; no PYTHON*/UVICORN*/NODE_OPTIONS/LD_*
# or arbitrary application environment is inherited. Runtime .env is read only
# by the intentionally started application, never by this control primitive.
builtin cd -P -- "$candidate_dir"
exec /usr/bin/env -i \
    PATH="$runtime_dir/.tools/node/bin:/usr/bin:/bin" LANG=C.UTF-8 \
    APP_DATA_DIR="$runtime_dir/.app-data" APP_MODEL_DIR="$runtime_dir/models" \
    DSH_NODE="$runtime_dir/.tools/node/bin/node" \
    APP_RELEASE_SHA="$release_sha" APP_PUBLIC_MODE="$public_mode" APP_ORIGINS="$public_origins" \
    "$runtime_dir/.venv/bin/python" -I -m uvicorn backend.main:app --app-dir "$candidate_dir" \
    --host 127.0.0.1 --port 8000 --workers 1 --ws-max-size 393216 --ws-max-queue 2 \
    --timeout-graceful-shutdown 5 --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-access-log
