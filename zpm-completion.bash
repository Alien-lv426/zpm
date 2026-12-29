# Zabbix Problem Manager CLI: Bash tab completion.
# Source this file in ~/.bashrc after installing zpm on PATH.
# Completion runs a local, read-only helper in the installed command.

_zpm_complete() {
    local current="${COMP_WORDS[COMP_CWORD]-}" candidate
    local -a prior=()
    if (( COMP_CWORD > 1 )); then
        prior=("${COMP_WORDS[@]:1:COMP_CWORD-1}")
    fi
    COMPREPLY=()
    # One line per candidate. Preserve spaces and commas without eval,
    # word splitting, network access or any third-party completion module.
    while IFS= read -r candidate; do
        [[ -n "$candidate" ]] && COMPREPLY+=("$candidate")
    done < <("${COMP_WORDS[0]}" --_complete "word=$current" "${prior[@]}" 2>/dev/null)
    # Readline's filename-style quoting also handles multiword severity
    # names correctly. Do not alter shell-wide COMP_WORDBREAKS.
    for candidate in "${COMPREPLY[@]}"; do
        if [[ "$candidate" == *[[:space:]]* ]]; then
            compopt -o filenames 2>/dev/null || true
            break
        fi
    done
}

# Fall back to the shell's ordinary filename completion for free-form
# values (such as --ca and --token-file) when ZPM has no suggestion.
complete -o default -F _zpm_complete zpm zpm.py
