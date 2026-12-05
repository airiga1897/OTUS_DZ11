portal-packages:
  pkg.installed:
    - pkgs:
      - mariadb-server
      - php8.3-fpm
      - php8.3-mysql
      - php8.3-cli
      - php8.3-mbstring
      - php8.3-zip

portal-services:
  service.running:
    - names:
      - mariadb
      - php8.3-fpm
    - enable: true
    - require:
      - pkg: portal-packages

/var/www/otus:
  file.directory:
    - user: www-data
    - group: www-data

/var/www/otus/wp-content/themes:
  file.directory:
    - user: www-data
    - group: www-data
    - require:
      - file: /var/www/otus/wp-content

/var/www/otus/wp-content:
  file.directory:
    - user: www-data
    - group: www-data
    - require:
      - file: /var/www/otus

/var/www/otus/wp-content/themes/otus-portal:
  file.recurse:
    - source: salt://portal
    - include_pat: 'E@^(index\.php|style\.css)$'
    - makedirs: true
    - require:
      - file: /var/www/otus/wp-content/themes

/opt/otus-dz11/materials:
  file.recurse:
    - source: salt://portal
    - include_pat: 'E@^(import-content\.py|materials\.xml)$'
    - makedirs: true
