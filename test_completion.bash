#!/usr/bin/env bash
# Offline Bash integration test: bash ./test_completion.bash
# Set PYTHON to the desired Python executable if not python3.
set -euo pipefail
python_cmd="${PYTHON:-python3}"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
zpm() { "$python_cmd" "$script_dir/zpm.py" "$@"; }
source "$script_dir/zpm-completion.bash"

assert_completion() {
    local expected="$1"
    shift
    COMP_WORDS=(zpm "$@")
    COMP_CWORD=$(("${#COMP_WORDS[@]}" - 1))
    _zpm_complete
    local actual
    actual="$(printf '%s\n' "${COMPREPLY[@]}")"
    if [[ "$actual" != "$expected" ]]; then
        printf 'Completion mismatch for %s\nExpected:\n%s\nActual:\n%s\n' "$*" "$expected" "$actual" >&2
        return 1
    fi
}

disabled=$'disabled-trigger\ndisabled-host\ndisabled-item'
close=$'--close\n--close-disabled-hosts\n--close-disabled-items\n--close-disabled-triggers'
assert_completion "$close" --cl
assert_completion "$disabled" --status dis
assert_completion $'active,disabled-trigger\nactive,disabled-host\nactive,disabled-item' --status active,dis
assert_completion "$disabled" --status active dis
assert_completion "$disabled" --status = dis
assert_completion $'--status=disabled-trigger\n--status=disabled-host\n--status=disabled-item' --status=dis
assert_completion High --severity hig
assert_completion 'Not classified' --severity 'Not c'
assert_completion '4,Disaster' --severity 4,dis
assert_completion permanent --duration per
assert_completion 0 --duration 0
assert_completion --demo --dem
assert_completion --no-demo --no-dem
assert_completion --no-full-text --no-f
assert_completion --change-suppression-duration --ch
assert_completion $'--help\n--help-all\n--help-examples' --help
assert_completion $'--colour\n--colour-map\n--colour-theme' --col
assert_completion active= --colour-map act
assert_completion $'disabled*=green\ndisabled*=grey' --colour-map 'disabled*=gre'
assert_completion regex: --colour-map reg
assert_completion $'time=\ntime-left=\ntime-left-days=\ntime-left-hours=\ntime-left-minutes=\ntime-left-permanent=\ntime-left-unknown=\ntime-left-expired=' --colour-map time
assert_completion time-left-minutes= --colour-map time-left-min
assert_completion header= --colour-map hea
assert_completion warning-message= --colour-map warning-m
assert_completion light --colour-theme l
assert_completion "$close" --problem disk --cl
assert_completion --background --back
assert_completion $'green\ngrey' --background gre
assert_completion --foreground=default --foreground=def
assert_completion warning=black/yellow --colour-map warning=black/ye
assert_completion disaster=white/red:blink --colour-map disaster=white/red:bl
assert_completion high=-/yellow --colour-map high=-/ye
assert_completion high=white/-:default --colour-map high=white/-:def
assert_completion --list-disabled-triggers --list-d
assert_completion --disable-trigger --disable
assert_completion $'--enable-disabled-trigger\n--enable-trigger' --enable
assert_completion --trigger-id --trigger
assert_completion any --status an
assert_completion --status=any --status=an
assert_completion --csv --cs
assert_completion --no-csv --no-cs
assert_completion --sort-by --sort
assert_completion severity --sort-by se
assert_completion time-left --sort-by t
assert_completion --sort-by=host --sort-by=ho
assert_completion --reverse --rev
assert_completion --no-reverse --no-rev
assert_completion --newer-than --new
assert_completion 2h --newer-than 2
assert_completion --newer-than=30m --newer-than=30m
printf 'Bash completion integration tests passed.\n'
