#!/bin/bash
set -euo pipefail
portal_url="https://$1"
if [[ ! -x /usr/local/bin/wp ]]; then
    curl -fsSL https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar -o /usr/local/bin/wp
    chmod 0755 /usr/local/bin/wp
fi
mariadb <<'SQL'
CREATE DATABASE IF NOT EXISTS otus CHARACTER SET utf8mb4;
CREATE USER IF NOT EXISTS 'www-data'@'localhost' IDENTIFIED VIA unix_socket;
GRANT ALL ON otus.* TO 'www-data'@'localhost';
SQL
install -d -o www-data -g www-data /var/cache/otus-wp-cli
cd /var/www/otus
wp() { sudo -u www-data env WP_CLI_CACHE_DIR=/var/cache/otus-wp-cli /usr/local/bin/wp "$@"; }
if [[ ! -f wp-load.php ]]; then wp core download --locale=ru_RU; fi
if [[ ! -f wp-config.php ]]; then wp config create --dbname=otus --dbuser=www-data --dbpass='' --dbhost=localhost; fi
if ! wp core is-installed; then
    openssl rand -hex 32 | wp core install --url="$portal_url" \
        --title='Домашние задания OTUS' --admin_user=operator --admin_email=operator@example.test \
        --skip-email --prompt=admin_password >/dev/null
fi
wp config set FORCE_SSL_ADMIN true --raw
wp option update home "http://$1"
wp option update siteurl "$portal_url"
wp theme activate otus-portal
wp rewrite structure '/articles/%postname%/'
sudo -u www-data python3 /opt/otus-dz11/materials/import-content.py
