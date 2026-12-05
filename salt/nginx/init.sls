nginx-package:
  pkg.installed:
    - name: nginx

/etc/nginx/nginx.conf:
  file.managed:
    - source: salt://nginx/nginx.conf.jinja
    - template: jinja
    - check_cmd: /usr/sbin/nginx -t -c
    - require:
      - pkg: nginx-package
{% if grains.id == 'dz11-web' %}
      - pkg: portal-packages
{% endif %}

nginx:
  service.running:
    - enable: true
    - require:
      - file: /etc/nginx/nginx.conf

nginx-load-config:
  cmd.run:
    - name: /usr/bin/systemctl restart nginx
    - require:
      - service: nginx
    - onchanges:
      - file: /etc/nginx/nginx.conf
