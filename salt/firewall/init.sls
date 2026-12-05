{% if grains.id == 'dz11-edge' and not pillar['lab']['admin_cidrs'] %}
firewall-admin-cidrs:
  test.fail_without_changes:
    - name: Set the confirmed public IPv4 /32 list before applying the firewall.
{% else %}
firewall-packages:
  pkg.installed:
    - pkgs:
      - iptables
      - netfilter-persistent
      - iptables-persistent

/etc/iptables/rules.v4:
  file.managed:
    - source: salt://firewall/rules.v4.jinja
    - template: jinja
    - mode: '0600'
    - check_cmd: /usr/sbin/iptables-restore --test
    - require:
      - pkg: firewall-packages

firewall-apply:
  cmd.run:
    - name: /usr/local/sbin/otus-dz11-firewall
    - stateful: true
    - require:
      - file: /etc/iptables/rules.v4
      - file: /usr/local/sbin/otus-dz11-firewall

/usr/local/sbin/otus-dz11-firewall:
  file.managed:
    - source: salt://firewall/apply.sh
    - mode: '0755'

netfilter-persistent:
  service.enabled:
    - require:
      - cmd: firewall-apply
{% endif %}
