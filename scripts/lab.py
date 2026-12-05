"""Deploy, verify and destroy the two-node Salt lab."""

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from portal import verify_portal
from yc_profile import require_private_file

ROOT = Path(__file__).resolve().parents[1]
HOST = "portal.dz11.test"
NODES = ("dz11-edge", "dz11-web")
API_TYPES = {
    "yandex_compute_instance": ("compute", "instance"),
    "boot_disk": ("compute", "disk"),
    "yandex_function": ("serverless", "function"),
    "yandex_vpc_gateway": ("vpc", "gateway"),
    "yandex_vpc_network": ("vpc", "network"),
    "yandex_vpc_route_table": ("vpc", "route-table"),
    "yandex_vpc_security_group": ("vpc", "security-group"),
    "yandex_vpc_subnet": ("vpc", "subnet"),
}
OWNED = {
    "yandex_compute_instance": set(NODES),
    "yandex_function": {"otus-dz11-ip-probe"},
    "yandex_vpc_gateway": {"otus-dz11-nat"},
    "yandex_vpc_network": {"otus-dz11"},
    "yandex_vpc_route_table": {"otus-dz11-egress"},
    "yandex_vpc_security_group": {"otus-dz11-edge", "otus-dz11-web"},
    "yandex_vpc_subnet": {"otus-dz11-edge", "otus-dz11-web"},
}


class ConnectionLost(RuntimeError):
    """SSH transport failed before a remote result could be confirmed."""


class YcEndpointTimeout(RuntimeError):
    """Terraform could not configure the provider before using the API."""


def run(*args, env=None, capture=True, timeout=600):
    executable = Path(args[0]).stem.lower()
    remote = executable in ("ssh", "scp")
    try:
        result = subprocess.run(
            [str(arg) for arg in args], cwd=ROOT, env=env, capture_output=capture,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"Не найдена команда: {Path(args[0]).name}") from error
    except subprocess.TimeoutExpired as error:
        if remote:
            raise ConnectionLost(f"{executable}: нет ответа за {timeout} с") from None
        raise
    if result.returncode:
        if executable == "terraform" and capture:
            diagnostic = (result.stderr or "").lower()
            if (diagnostic.count("error: failed to configure") == 1
                    and "failed to list endpoints" in diagnostic
                    and "i/o timeout" in diagnostic
                    and not re.search(r": (Creating|Modifying|Destroying)\.\.\.", result.stdout)):
                raise YcEndpointTimeout("Провайдер Terraform не смог подключиться к API YC")
            if result.stderr:
                print(result.stderr, file=sys.stderr, end="")
        if remote:
            diagnostic = (result.stderr or "").lower()
            if any(marker in diagnostic for marker in (
                "host key verification failed", "host identification has changed",
                "permission denied", "no matching host key",
            )):
                raise RuntimeError(f"{executable}: проверьте ключ узла и права доступа")
            if result.returncode == 255 or any(marker in diagnostic for marker in (
                "connection closed", "connection reset", "broken pipe",
                "connection timed out", "connection refused",
            )):
                raise ConnectionLost(f"{executable}: соединение прервано")
        raise RuntimeError(f"{Path(args[0]).name} завершился с кодом {result.returncode}")
    if executable == "terraform" and capture and result.stderr and args[2] in ("plan", "apply"):
        print(result.stderr, file=sys.stderr, end="")
    return result.stdout.strip() if capture else ""


def log(message):
    print(message, flush=True)


def tool(name, bundled):
    standalone = ROOT / ".tools" / f"{name}.exe"
    if standalone.is_file():
        return str(standalone)
    exe = ROOT / ".local/tools" / bundled / f"{name}.exe"
    return str(exe) if exe.is_file() else (shutil.which(name) or name)


def load_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def public_cidr(value):
    network = ipaddress.IPv4Network(value)
    if (str(network) != value or network.prefixlen != 32
            or not network.network_address.is_global or network.network_address.is_multicast):
        raise ValueError("Для доступа укажите отдельный публичный IPv4 /32")
    return value


def confirmed_inventory(state):
    inventory = {kind: set() for kind in API_TYPES}
    for resource in state.get("resources", []):
        if resource["mode"] != "managed":
            continue
        kind = resource["type"]
        if kind not in OWNED or resource.get("module"):
            raise RuntimeError(f"Неизвестный ресурс в state: {kind}")
        for instance in resource["instances"]:
            value = instance["attributes"]
            if not value.get("id") or value.get("name") not in OWNED[kind]:
                raise RuntimeError(f"Не подтверждена принадлежность ресурса: {kind}")
            inventory[kind].add(value["id"])
            if kind == "yandex_compute_instance":
                inventory["boot_disk"].add(value["boot_disk"][0]["disk_id"])
    return {kind: sorted(ids) for kind, ids in inventory.items() if ids}


class Lab:
    def __init__(self):
        self.local = ROOT / ".local"
        self.local.mkdir(exist_ok=True)
        self.tf = tool("terraform", "tf")
        self.profile = self.local / "yc/config.yaml"
        require_private_file(self.profile)
        self.yc = ROOT / ".tools/bin/yc.exe"
        self.env = os.environ.copy()
        self.env["PATH"] = os.pathsep.join(
            [str(Path(self.yc).resolve().parent), str(Path(self.tf).resolve().parent),
             self.env.get("PATH", "")]
        )
        self.cloud = self.yc_run("config", "get", "cloud-id")
        self.folder = self.yc_run("config", "get", "folder-id")
        if not all(re.fullmatch(r"[a-z0-9]+", value) for value in (self.cloud, self.folder)):
            raise RuntimeError("Выберите облако и каталог в профиле YC")
        self.scope = f"{self.cloud}-{self.folder}"
        self.scope_path = self.local / "scope"
        if self.scope_path.is_file() and self.scope_path.read_text().strip() != self.scope:
            raise RuntimeError("Стенд привязан к другому облаку или каталогу")
        self.state_path = ROOT / "terraform/terraform.tfstate"
        self.context_path = self.local / "lab.json"
        self.inventory_path = self.local / "delete-inventory.json"
        self.context = load_json(self.context_path, {})
        self.key = self.local / "run-key"
        self.env.update(TF_VAR_cloud_id=self.cloud, TF_VAR_folder_id=self.folder)

    def yc_run(self, *args):
        env = self.env.copy()
        for key in ("YC_TOKEN", "YC_PROFILE", "YC_CLOUD_ID", "YC_FOLDER_ID"):
            env.pop(key, None)
        env.update(YC_TRACE_LOG_PATH="NUL")
        return run(self.yc, "--config", self.profile, *args, env=env)

    def cloud_json(self, *args):
        return json.loads(self.yc_run(*args, "--format", "json"))

    def listing(self, *args):
        return self.cloud_json(*args, "list", "--folder-id", self.folder)

    def state(self):
        return load_json(self.state_path, {})

    def inventory(self):
        return confirmed_inventory(self.state())

    def tf_run(self, *args, capture=True):
        return run(self.tf, "-chdir=terraform", *args, env=self.env, capture=capture)

    def apply_plan(self, path, *variables):
        for command, arguments in (
            ("plan", (f"-out={path}", *variables)),
            ("apply", (path,)),
        ):
            if command == "apply":
                changes = json.loads(self.tf_run("show", "-json", path)).get("resource_changes", [])
                if any("delete" in change["change"]["actions"] for change in changes):
                    raise RuntimeError("План предусматривает удаление или замену ресурсов")
            for attempt in range(3):
                try:
                    output = self.tf_run(command, "-no-color", "-input=false", *arguments)
                    for line in output.splitlines():
                        if line.startswith(("Plan:", "Apply complete!", "No changes.")):
                            log(line)
                    break
                except YcEndpointTimeout:
                    if attempt == 2:
                        raise
                    log(f"API YC не ответил. Повтор Terraform {command} ({attempt + 1}/2).")
                    time.sleep(5 * (attempt + 1))

    def authenticate(self):
        folder = self.cloud_json("resource-manager", "folder", "get", self.folder)
        if folder["cloud_id"] != self.cloud:
            raise RuntimeError("Выбранный каталог принадлежит другому облаку")
        self.env["YC_TOKEN"] = self.yc_run("iam", "create-token")

    def observe_address(self):
        probe = self.tf_run("output", "-raw", "probe_id")
        if not re.fullmatch(r"[a-z0-9]+", probe):
            raise RuntimeError("Некорректный ID функции определения адреса")
        nonce = uuid4().hex
        request = Request(f"https://functions.yandexcloud.net/{probe}?nonce={nonce}",
                          headers={"Authorization": f"Bearer {self.env['YC_TOKEN']}"})
        with urlopen(request, timeout=20) as response:
            reply = json.load(response)
        if not isinstance(reply, dict) or reply.get("nonce") != nonce:
            raise RuntimeError("Ответ функции определения адреса не соответствует запросу")
        return public_cidr(f"{reply.get('ip')}/32")

    def provision(self):
        observations = self.local / f"observed-{self.scope}.txt"
        policy = self.local / "admin-cidrs.txt"

        def addresses(path):
            return {public_cidr(line) for line in path.read_text(
                encoding="utf-8-sig").splitlines() if line.strip()} if path.is_file() else set()

        seen = addresses(observations)
        allowed = addresses(policy)
        self.tf_run("init", "-input=false", capture=False)
        inventory = self.inventory()
        if not (inventory.keys() - {"yandex_function"}):
            probe_plan = self.local / "probe.tfplan"
            try:
                log("Подготовка приватной функции определения IPv4")
                self.apply_plan(probe_plan, "-var=probe_only=true")
            finally:
                probe_plan.unlink(missing_ok=True)
        seen.add(self.observe_address())
        observations.write_text("".join(f"{cidr}\n" for cidr in sorted(seen)), encoding="ascii")
        cidrs = sorted(seen | allowed)
        access = self.local / "access.tfvars.json"
        access.write_text(json.dumps({"admin_cidrs": cidrs}), encoding="utf-8")
        plan = self.local / "deploy.tfplan"
        try:
            log("Развёртывание ресурсов стенда")
            self.apply_plan(plan, f"-var-file={access}")
        finally:
            plan.unlink(missing_ok=True)

    def zone(self):
        if self.context.get("zone"):
            return self.context["zone"]
        if self.inventory():
            raise RuntimeError("Для существующего state требуется сохранённое размещение")
        subnets = [ipaddress.ip_network(cidr) for subnet in self.listing("vpc", "subnet")
                   for cidr in subnet.get("v4_cidr_blocks", [])]
        for cidr in ("10.77.1.0/24", "10.77.2.0/24"):
            if any(network.overlaps(ipaddress.ip_network(cidr)) for network in subnets):
                raise RuntimeError(f"Пересечение с подсетью {cidr}")
        for kind, names in OWNED.items():
            if any(item.get("name") in names for item in self.listing(*API_TYPES[kind])):
                raise RuntimeError(f"В каталоге уже есть ресурс с именем ДЗ11: {kind}")
        image = self.cloud_json(
            "compute", "image", "get-latest-from-family", "ubuntu-2404-lts",
            "--folder-id", "standard-images",
        )
        if image["status"] != "READY" or int(image["min_disk_size"]) > 20 * 1024**3:
            raise RuntimeError("Образ Ubuntu не подходит для стенда")
        available = {zone["id"] for zone in self.cloud_json("compute", "zone", "list")
                     if zone["status"] == "UP"}

        def quota(service):
            entries = self.cloud_json(
                "quota-manager", "quota-limit", "list", "--service", service,
                "--resource-type", "resource-manager.cloud", "--resource-id", self.cloud,
            )["quota_limits"]
            return {q["quota_id"]: q["limit"] - q.get("usage", 0) for q in entries}

        for service, limits in (
            ("vpc", {"networks": 1, "subnets": 2, "securityGroups": 2, "routeTables": 1,
                     "sharedEgressGateways": 1, "externalAddresses": 1}),
            ("serverless-functions", {"serverless.functions.count": 1}),
        ):
            pool = quota(service)
            for name, count in limits.items():
                key = f"vpc.{name}.count" if service == "vpc" else name
                if pool.get(key, 0) < count:
                    raise RuntimeError(f"Недостаточна квота {key}")
        compute = quota("compute")
        if compute.get("compute.instances.count", 0) < 2 or compute.get("compute.disks.count", 0) < 2:
            raise RuntimeError("Недостаточна квота ВМ или дисков")
        for zone in ("ru-central1-a", "ru-central1-d"):
            requirements = {"hddDisks.size": 40 * 1024**3, "instanceCores.count": 4,
                            "instanceMemory.size": 8 * 1024**3}
            missing = [key for key, count in requirements.items()
                       if compute.get(f"compute.{key}.{zone}", 0) < count]
            if zone in available and not missing:
                return zone
            log(f"{zone}: недостаточная квота {', '.join(missing)}"
                if missing else f"{zone}: зона недоступна")
        raise RuntimeError("Подходящая зона не найдена")

    def save_context(self):
        self.scope_path.write_text(self.scope + "\n", encoding="ascii")
        self.context_path.write_text(json.dumps(self.context), encoding="utf-8")

    def wait(self, label, action, seconds=120):
        start = time.monotonic()
        next_update = start
        while time.monotonic() - start < seconds:
            if action():
                return
            if time.monotonic() >= next_update:
                log(f"Ожидание: {label}")
                next_update = time.monotonic() + 30
            time.sleep(4)
        raise TimeoutError(f"Истекло время ожидания: {label}")

    def remote(self, executable, *args, timeout, retry=True):
        attempts = 3 if retry else 1
        for attempt in range(attempts):
            try:
                return run(executable, "-F", self.local / "ssh_config", *args, timeout=timeout)
            except ConnectionLost:
                if attempt + 1 == attempts:
                    raise
                log(f"{executable}: переподключение ({attempt + 1}/{attempts - 1})")
                time.sleep(4)

    def ssh(self, node, command, *, timeout=25, retry=True):
        return self.remote("ssh", node, command, timeout=timeout, retry=retry)

    def copy(self, source, destination):
        if isinstance(source, Path):
            source = source.relative_to(ROOT).as_posix()
        if isinstance(destination, Path):
            destination = destination.relative_to(ROOT).as_posix()
        self.remote("scp", source, destination, timeout=45)

    def configure_ssh(self):
        edge = self.tf_run("output", "-raw", "edge_public_ip")
        ipaddress.IPv4Address(edge)
        owned = self.inventory()["yandex_compute_instance"]
        nodes = {item["name"]: item["id"] for item in self.listing("compute", "instance")
                 if item["id"] in owned}
        if set(nodes) != set(NODES):
            raise RuntimeError("ВМ state не совпали с инвентарём каталога")
        known = {}

        def get_keys():
            for node, resource_id in nodes.items():
                if node in known:
                    continue
                serial = self.yc_run("compute", "instance", "get-serial-port-output",
                                     "--id", resource_id, "--port", "1")
                match = re.search(r"^ssh-ed25519 [A-Za-z0-9+/=]+", serial, re.M)
                if match:
                    known[node] = match[0]
            return len(known) == len(nodes)

        self.wait("открытые ключи SSH из консоли YC", get_keys)
        local = self.local.as_posix()
        (self.local / "known_hosts").write_text(
            "".join(f"{node} {key}\n" for node, key in known.items()), encoding="ascii"
        )
        (self.local / "ssh_config").write_text(
            f"Host dz11-edge\n  HostName {edge}\n  HostKeyAlias dz11-edge\n"
            "Host dz11-web\n  HostName 10.77.1.11\n  HostKeyAlias dz11-web\n"
            "  ProxyJump dz11-edge\nHost dz11-edge dz11-web\n  User ubuntu\n"
            f'  UserKnownHostsFile "{local}/known_hosts"\n  IdentityFile "{local}/run-key"\n'
            "  GlobalKnownHostsFile none\n  HostKeyAlgorithms ssh-ed25519\n"
            "  StrictHostKeyChecking yes\n  BatchMode yes\n  ConnectTimeout 8\n"
            "  ServerAliveInterval 5\n  ServerAliveCountMax 2\n",
            encoding="utf-8",
        )
        self.context["edge"] = edge
        self.save_context()
        for node in NODES:
            def connected():
                try:
                    self.ssh(node, "true", retry=False)
                except ConnectionLost:
                    return False
                return True
            self.wait(f"SSH {node}", connected)
        cidrs = load_json(self.local / "access.tfvars.json")["admin_cidrs"]
        source = self.ssh("dz11-edge", "printenv SSH_CONNECTION").split()[0]
        if f"{source}/32" not in cidrs:
            raise RuntimeError("Фактический адрес SSH отсутствует в списке доступа")

    def start_job(self, node, name, command, refresh=False):
        unit = f"dz11-{name}"
        state = self.ssh(node, f"systemctl is-active {unit} || true")
        if state in ("activating", "active") and not refresh:
            return
        if state == "activating":
            return
        self.ssh(node, f"sudo systemctl stop {unit} 2>/dev/null || true; "
                       f"sudo systemctl reset-failed {unit} 2>/dev/null || true")
        # A retry checks the unique unit name before submitting. If the first
        # submission succeeded but its reply was lost, reuse that unit.
        self.ssh(node, f"case $(systemctl is-active {unit}) in active|activating) exit 0;; esac; "
                       f"sudo systemd-run --no-block --unit={unit} -p Type=oneshot "
                       f"-p RemainAfterExit=yes {command}")

    def wait_job(self, node, name):
        def ready():
            try:
                state = self.ssh(node, f"systemctl show dz11-{name} "
                                       "-p ActiveState -p Result --value", retry=False).splitlines()
            except ConnectionLost:
                return False
            if "failed" in state or "exit-code" in state:
                raise RuntimeError(f"{node}: задание dz11-{name} завершилось с ошибкой")
            return "active" in state and "success" in state
        self.wait(f"{node}: {name}", ready, seconds=900)

    def accept_keys(self):
        edge = NODES[0]
        for node in NODES:
            local = self.ssh(node, "sudo openssl pkey -pubin -outform DER "
                                   "-in /etc/salt/pki/minion/minion.pub | sha256sum").split()[0]
            if local == hashlib.sha256(b"").hexdigest():
                raise RuntimeError(f"Пустой ключ minion {node}")
            def accept():
                for directory in ("minions", "minions_pre"):
                    remote = self.ssh(edge, "sudo openssl pkey -pubin -outform DER "
                                            f"-in /etc/salt/pki/master/{directory}/{node} "
                                            "2>/dev/null | sha256sum").split()[0]
                    if remote == local:
                        if directory == "minions_pre":
                            self.ssh(edge, f"sudo salt-key -a {node} -y")
                            self.ssh(node, "sudo systemctl restart --no-block salt-minion")
                        return True
                    if remote != hashlib.sha256(b"").hexdigest():
                        raise RuntimeError(f"Ключ minion не совпал: {node}")
                return False
            self.wait(f"регистрация Salt {node}", accept)

    def ping(self, seconds=90):
        def responded():
            try:
                data = json.loads(self.ssh(NODES[0], "sudo salt -t 8 --static '*' test.ping --out=json",
                                           retry=False))
            except (RuntimeError, ValueError):
                return False
            return isinstance(data, dict) and all(data.get(node) is True for node in NODES)
        self.wait("ответ обоих minion", responded, seconds=seconds)

    def ensure_minions(self):
        try:
            self.ping(seconds=15)
        except TimeoutError:
            log("Нет ответа от обоих minion. Восстанавливаем соединения Salt.")
            for node in NODES:
                self.ssh(node, "sudo systemctl restart --no-block salt-minion")
            self.ping()

    def deploy(self):
        self.authenticate()
        if self.inventory_path.exists():
            raise RuntimeError("Сначала завершите начатое удаление")
        self.context["zone"] = self.zone()
        if not self.key.exists():
            if self.inventory():
                raise RuntimeError("У существующего стенда отсутствует локальный SSH-ключ")
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.key)
        self.env.update(
            TF_VAR_ssh_public_key=self.key.with_suffix(".pub").read_text().strip(),
            TF_VAR_zone=self.context["zone"],
        )
        self.save_context()
        log(f"Развёртывание YC в {self.context['zone']}")
        self.provision()
        self.configure_ssh()
        portal_ip = str(ipaddress.IPv4Address(self.context["edge"]))
        refresh_bootstrap = self.context.get("portal_host") != portal_ip
        cidrs = load_json(self.local / "access.tfvars.json")["admin_cidrs"]
        pillar = {"lab": {"edge_ip": "10.77.2.10", "web_ip": "10.77.1.11",
                          "hostname": portal_ip, "admin_cidrs": cidrs}}
        (ROOT / "pillar/lab.sls").write_text(json.dumps(pillar, indent=2) + "\n", encoding="utf-8")
        archive = self.local / "configuration.tar"
        with tarfile.open(archive, "w") as tar:
            tar.add(ROOT / "salt", arcname="salt")
            tar.add(ROOT / "pillar/top.sls", arcname="pillar/top.sls")
            tar.add(ROOT / "pillar/lab.sls", arcname="pillar/lab.sls")
        self.copy(archive, "dz11-edge:configuration.tar")
        self.ssh(NODES[0], "sudo tar -xf /home/ubuntu/configuration.tar -C /srv")
        for node in NODES:
            self.copy(ROOT / "scripts/bootstrap.sh", f"{node}:bootstrap.sh")
            self.start_job(node, "bootstrap",
                           f"/bin/bash /home/ubuntu/bootstrap.sh {node[5:]} {portal_ip}",
                           refresh=refresh_bootstrap)
        for node in NODES:
            self.wait_job(node, "bootstrap")
        self.accept_keys()
        self.ping()
        self.start_job(NODES[0], "salt-apply", "/usr/bin/salt -t 240 --static '*' state.apply",
                       refresh=True)
        self.wait_job(NODES[0], "salt-apply")
        self.ensure_minions()
        self.copy(ROOT / "scripts/wordpress.sh", "dz11-web:wordpress.sh")
        self.start_job(NODES[1], "wordpress",
                       f"/bin/bash /home/ubuntu/wordpress.sh {portal_ip}", refresh=True)
        self.wait_job(NODES[1], "wordpress")
        self.copy("dz11-edge:/etc/nginx/portal.crt", self.local / "portal.crt")
        self.ensure_minions()
        self.context["portal_host"] = portal_ip
        self.save_context()
        log(f"Портал готов: http://{portal_ip}/")

    def verify(self):
        if not self.inventory() or not self.context.get("edge"):
            raise RuntimeError("Сначала выполните deploy")
        self.ensure_minions()
        result = json.loads(self.ssh(
            NODES[0], "sudo salt -t 60 --static '*' state.apply --out=json",
            timeout=100, retry=False,
        ))
        for node in NODES:
            states = result.get(node)
            if not isinstance(states, dict) or not states or any(
                data["result"] is not True or data["changes"] for data in states.values()
            ):
                raise RuntimeError(f"Salt обнаружил изменения либо ошибки: {node}")
            self.ssh(node, "sudo nginx -t && systemctl is-active --quiet netfilter-persistent")
            disk = self.ssh(node, "sudo cat /etc/iptables/rules.v4")
            live = self.ssh(node, "sudo iptables-save -t filter")
            def normalize(rules):
                return [re.sub(r"\[\d+:\d+\]", "[0:0]", row)
                        .replace("RELATED,ESTABLISHED", "ESTABLISHED,RELATED")
                        for row in rules.splitlines() if row.strip() and not row.startswith("#")]
            if normalize(disk) != normalize(live):
                raise RuntimeError(f"Текущие и сохранённые правила различаются: {node}")
            log(f"{node}: Salt, nginx и iptables проверены")
        self.ssh(NODES[1], "sudo -u www-data python3 /opt/otus-dz11/materials/import-content.py --check",
                 timeout=100)

        host = self.context.get("portal_host", HOST)
        def request(url, *options):
            parts = urlsplit(url)
            if parts.netloc != host or parts.scheme not in ("http", "https"):
                raise RuntimeError("Портал вернул ссылку на другой узел")
            tls = ["--cacert", self.local / "portal.crt"] if parts.scheme == "https" else []
            port = 443 if tls else 80
            resolve = ["--resolve", f"{host}:{port}:{self.context['edge']}"] if host == HOST else []
            return run("curl.exe" if os.name == "nt" else "curl", "--silent",
                       "--show-error", "--noproxy", host, "--max-time", "20", "--compressed",
                       *resolve, *tls, *options, url)

        for slug in verify_portal(ROOT / "salt/portal/materials.xml", host,
                                  lambda url: request(url, "--fail")):
            log(f"Плитка проверена: {slug}")
        stylesheet = request(f"http://{host}/wp-content/themes/otus-portal/style.css", "--fail")
        if "Theme Name:" not in stylesheet:
            raise RuntimeError("Таблица стилей портала недоступна по HTTP")
        discard = "NUL" if os.name == "nt" else "/dev/null"
        for path in ("/wp-login.php", "/wp-admin/"):
            redirect = request(f"http://{host}{path}", "--output", discard,
                               "--write-out", "%{http_code} %{redirect_url}")
            if redirect != f"301 https://{host}{path}":
                raise RuntimeError(f"HTTP не перенаправил {path} на HTTPS")
        rejected = request(f"http://{host}/wp-login.php", "--request", "POST", "--output", discard,
                           "--write-out", "%{http_code}")
        if rejected != "405":
            raise RuntimeError("HTTP-запрос на вход методом POST не отклонён")
        if 'id="loginform"' not in request(f"https://{host}/wp-login.php", "--fail"):
            raise RuntimeError("Форма входа WordPress недоступна по HTTPS")
        admin = request(f"https://{host}/wp-admin/", "--output", discard,
                        "--write-out", "%{http_code} %{redirect_url}").split(maxsplit=1)
        if (len(admin) != 2 or admin[0] not in ("301", "302", "303")
                or urlsplit(admin[1])._replace(query="", fragment="").geturl()
                != f"https://{host}/wp-login.php"):
            raise RuntimeError("Админка не перенаправила гостя на HTTPS-форму входа")
        log("Вход и админка перенаправляются на HTTPS, HTTP POST блокируется")

    def destroy(self):
        self.authenticate()
        current = self.inventory()
        saved = load_json(self.inventory_path, {})
        if saved and any(set(ids) - set(saved.get(kind, [])) for kind, ids in current.items()):
            raise RuntimeError("В state появились ресурсы вне сохранённой области удаления")
        inventory = saved or current
        if not inventory:
            log("Управляемых ресурсов в state нет")
            return
        self.inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
        self.env.update(TF_VAR_zone=self.context.get("zone", "ru-central1-a"),
                        TF_VAR_ssh_public_key="")
        access = self.local / "access.tfvars.json"
        variables = [f"-var-file={access}"] if access.is_file() else []
        if current:
            plan = self.local / "destroy.tfplan"
            self.tf_run("plan", "-destroy", "-input=false", f"-out={plan}", *variables)
            self.tf_run("apply", "-input=false", plan, capture=False)
        if self.inventory():
            raise RuntimeError("Управляемый state не пуст")
        for kind, ids in inventory.items():
            if any(item["id"] in ids for item in self.listing(*API_TYPES[kind])):
                raise RuntimeError(f"YC всё ещё видит ресурсы: {kind}")
        log("Удаление подтверждено по state и API Yandex Cloud")
        for path in (self.state_path, self.state_path.with_suffix(".tfstate.backup"),
                     ROOT / "terraform/.terraform/ip-probe.zip", ROOT / "pillar/lab.sls",
                     self.context_path, self.scope_path, self.key, self.key.with_suffix(".pub"),
                     access, *(self.local / name for name in (
                         "known_hosts", "ssh_config", "configuration.tar", "portal.crt",
                         "destroy.tfplan", "deploy.tfplan",
                     ))):
            path.unlink(missing_ok=True)
        self.inventory_path.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("deploy", "verify", "destroy"))
    parser.add_argument("--yc-profile", action="store_true", required=True,
                        help="использовать профиль YC CLI из .local/yc/config.yaml")
    args = parser.parse_args()
    deploy_started = False
    try:
        local = ROOT / ".local"
        local.mkdir(exist_ok=True)
        lock = local / "lab.lock"
        try:
            lock.mkdir()
        except FileExistsError as error:
            raise RuntimeError("Другая команда уже работает со стендом") from error
        try:
            lab = Lab()
            deploy_started = args.command == "deploy"
            getattr(lab, args.command)()
        finally:
            lock.rmdir()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as error:
        message = str(error)
        if deploy_started:
            message += (
                "\nУстраните причину ошибки и повторите из этого же клона с тем же профилем YC:"
                "\n  poetry run python scripts/lab.py deploy --yc-profile"
                "\nСохраните .local и Terraform state, если он уже создан."
            )
        sys.exit(message)


if __name__ == "__main__":
    main()
