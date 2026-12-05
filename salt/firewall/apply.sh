#!/bin/sh
set -eu

rules=/etc/iptables/rules.v4
current=$(iptables-save -t filter)
normalize() {
    sed -E '/^#/d; /^[[:space:]]*$/d; s/\[[0-9]+:[0-9]+\]/[0:0]/; s/RELATED,ESTABLISHED/ESTABLISHED,RELATED/'
}

if [ "$(printf '%s\n' "$current" | normalize)" = "$(normalize < "$rules")" ]; then
    printf '%s\n' '{"changed": false}'
else
    iptables-restore --wait < "$rules"
    printf '%s\n' '{"changed": true, "comment": "IPv4 filter rules applied"}'
fi
