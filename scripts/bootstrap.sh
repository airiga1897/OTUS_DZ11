#!/bin/bash
set -euo pipefail

apt_wait() {
    local deadline=$((SECONDS + 300)) output status
    while true; do
        if output=$(LC_ALL=C apt-get "$@" 2>&1); then
            printf '%s\n' "$output"
            return 0
        else
            status=$?
        fi
        if [[ $output != *'Could not get lock '* && $output != *'Unable to acquire the dpkg frontend lock'* ]]; then
            printf '%s\n' "$output" >&2
            return "$status"
        fi
        if (( SECONDS >= deadline )); then
            printf 'Блокировка APT не освободилась за 5 минут.\n%s\n' "$output" >&2
            return "$status"
        fi
        printf 'APT занят другим процессом. Ожидание освобождения блокировки.\n'
        sleep 10
    done
}

if [[ ${BASH_SOURCE[0]} != "$0" ]]; then
    return
fi

role=$1
portal_ip=$2
export DEBIAN_FRONTEND=noninteractive
apt_wait update -qq
apt_wait install -y -qq curl gpg ca-certificates iptables netfilter-persistent iptables-persistent
# Activate connection tracking before Salt opens its sockets. The last
# RETURN in the built-in chain uses the existing policy, like falling through.
if ! iptables -w -C INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null &&
   ! iptables -w -C INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN 2>/dev/null; then
    iptables -w -A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
fi
install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://packages.broadcom.com/artifactory/api/security/keypair/SaltProjectKey/public |
    gpg --dearmor --yes -o /etc/apt/keyrings/salt-archive-keyring.pgp
curl -fsSL https://github.com/saltstack/salt-install-guide/releases/latest/download/salt.sources \
    -o /etc/apt/sources.list.d/salt.sources
apt_wait update -qq
packages=(salt-minion)
if [[ $role == edge ]]; then packages+=(salt-master); fi
apt_wait install -y -qq "${packages[@]}"
install -d /etc/salt/minion.d
printf 'master: 10.77.2.10\nid: dz11-%s\ntcp_keepalive: true\ntcp_keepalive_idle: 30\n' "$role" >/etc/salt/minion.d/dz11.conf
if [[ $role == edge ]]; then
    install -d /etc/salt/master.d /etc/nginx
    printf 'interface: 10.77.2.10\nauto_accept: false\ntcp_keepalive: true\ntcp_keepalive_idle: 30\n' >/etc/salt/master.d/dz11.conf
    if [[ ! -s /etc/nginx/portal.key ]] ||
       ! openssl x509 -in /etc/nginx/portal.crt -noout -checkip "$portal_ip" >/dev/null 2>&1 ||
       ! openssl x509 -in /etc/nginx/portal.crt -noout -checkend 0 >/dev/null 2>&1; then
        umask 077
        openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj "/CN=$portal_ip" \
            -addext "subjectAltName=IP:$portal_ip" \
            -keyout /etc/nginx/portal.key -out /etc/nginx/portal.crt 2>/dev/null
        chmod 644 /etc/nginx/portal.crt
    fi
    systemctl restart salt-master
fi
systemctl restart salt-minion
