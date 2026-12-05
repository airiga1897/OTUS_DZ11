import html
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import lab
from portal import verify_portal


class InventoryTests(unittest.TestCase):
    def test_inventory_includes_boot_disk_and_ignores_data(self):
        state = {"resources": [
            {"mode": "data", "type": "some_data"},
            {"mode": "managed", "type": "yandex_compute_instance", "instances": [
                {"attributes": {
                    "name": "dz11-edge", "id": "test-vm", "boot_disk": [{"disk_id": "test-disk"}],
                }},
            ]},
        ]}
        self.assertEqual(lab.confirmed_inventory(state), {
            "yandex_compute_instance": ["test-vm"], "boot_disk": ["test-disk"],
        })

    def test_foreign_vm_is_rejected(self):
        state = {"resources": [{
            "mode": "managed", "type": "yandex_compute_instance",
            "instances": [{"attributes": {"name": "another-lab", "id": "test-vm"}}],
        }]}
        with self.assertRaises(RuntimeError):
            lab.confirmed_inventory(state)


class LifecycleTests(unittest.TestCase):
    def test_failed_deploy_prints_resume_hint_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subject = Mock()
            subject.deploy.side_effect = RuntimeError("test failure")
            with (patch.object(lab, "ROOT", root),
                  patch.object(lab, "Lab", return_value=subject),
                  patch.object(lab.sys, "argv", ["lab.py", "deploy", "--yc-profile"])):
                with self.assertRaises(SystemExit) as error:
                    lab.main()
            self.assertIn("test failure", str(error.exception))
            self.assertIn("poetry run python scripts/lab.py deploy --yc-profile",
                          str(error.exception))
            self.assertFalse((root / ".local/lab.lock").exists())

    def test_ssh_retries_transport_failure_with_short_timeout(self):
        subject = object.__new__(lab.Lab)
        subject.local = Path(".local")
        with patch.object(lab, "run", side_effect=[lab.ConnectionLost("test"), "active"]) as execute:
            with patch.object(lab.time, "sleep"):
                self.assertEqual(subject.ssh("dz11-edge", "systemctl is-active dz11-bootstrap"),
                                 "active")
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(execute.call_args.kwargs["timeout"], 25)

    def test_ssh_does_not_retry_host_key_rejection(self):
        subject = object.__new__(lab.Lab)
        subject.local = Path(".local")
        result = Mock(returncode=255, stderr="Host key verification failed.")
        with patch.object(lab.subprocess, "run", return_value=result) as execute:
            with self.assertRaisesRegex(RuntimeError, "ключ узла"):
                subject.ssh("dz11-edge", "true")
        execute.assert_called_once()

    def test_job_poll_recovers_without_resubmitting_installation(self):
        subject = object.__new__(lab.Lab)
        subject.ssh = Mock(side_effect=[lab.ConnectionLost("test"), "success\nactive"])
        subject.wait = lambda label, ready, seconds: (self.assertFalse(ready()),
                                                       self.assertTrue(ready()))
        subject.wait_job("dz11-edge", "bootstrap")
        self.assertEqual(subject.ssh.call_count, 2)
        for call in subject.ssh.call_args_list:
            self.assertIn("systemctl show dz11-bootstrap", call.args[1])

    def test_job_submission_checks_unit_on_each_transport_retry(self):
        subject = object.__new__(lab.Lab)
        subject.local = Path(".local")
        with patch.object(lab, "run", side_effect=[
            "inactive", "", lab.ConnectionLost("reply lost"), "",
        ]) as execute, patch.object(lab.time, "sleep"):
            subject.start_job("dz11-edge", "bootstrap", "/bin/bash install.sh")
        first, retry = execute.call_args_list[-2:]
        self.assertEqual(first.args, retry.args)
        self.assertIn("active|activating) exit 0", retry.args[-1])

    def test_yc_uses_clone_profile_instead_of_environment(self):
        subject = object.__new__(lab.Lab)
        subject.yc = Path(".tools/bin/yc.exe")
        subject.profile = Path(".local/yc/config.yaml")
        subject.env = {"YC_TOKEN": "fake-token", "YC_PROFILE": "other",
                       "YC_FOLDER_ID": "other-folder", "PATH": "test"}
        with patch.object(lab, "run", return_value="selected") as execute:
            self.assertEqual(subject.yc_run("config", "get", "folder-id"), "selected")
        self.assertEqual(execute.call_args.args,
                         (subject.yc, "--config", subject.profile, "config", "get", "folder-id"))
        self.assertEqual(execute.call_args.kwargs["env"],
                         {"PATH": "test", "YC_TRACE_LOG_PATH": "NUL"})

    def test_missing_executable_is_named(self):
        with patch.object(lab.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "Не найдена команда: terraform"):
                lab.run("terraform")

    def test_provision_preserves_observations_and_rejects_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            subject = object.__new__(lab.Lab)
            subject.local = Path(temporary)
            subject.scope = "fakecloud-fakefolder"
            subject.inventory = Mock(return_value={"yandex_compute_instance": ["test"]})
            observations = subject.local / f"observed-{subject.scope}.txt"
            observations.write_text("1.1.1.1/32\n", encoding="ascii")
            (subject.local / "admin-cidrs.txt").write_text("9.9.9.9/32\n", encoding="ascii")
            subject.observe_address = Mock(return_value="8.8.8.8/32")
            subject.tf_run = Mock(side_effect=[
                "", "", '{"resource_changes":[{"change":{"actions":["delete","create"]}}]}',
            ])
            with self.assertRaisesRegex(RuntimeError, "замену"):
                subject.provision()
            self.assertEqual(subject.tf_run.call_count, 3)
            self.assertEqual(observations.read_text().splitlines(), ["1.1.1.1/32", "8.8.8.8/32"])
            access = json.loads((subject.local / "access.tfvars.json").read_text())
            self.assertEqual(access["admin_cidrs"], ["1.1.1.1/32", "8.8.8.8/32", "9.9.9.9/32"])

    def test_apply_retries_only_provider_connection_timeout(self):
        subject = object.__new__(lab.Lab)
        plan = Path("saved.tfplan")
        subject.tf_run = Mock(side_effect=[
            "", '{"resource_changes":[]}', lab.YcEndpointTimeout("test timeout"), "",
        ])
        with patch.object(lab.time, "sleep") as sleep:
            subject.apply_plan(plan)
        self.assertEqual(subject.tf_run.call_args_list[-2:], [subject.tf_run.call_args] * 2)
        sleep.assert_called_once_with(5)

    def test_apply_does_not_retry_after_resource_creation_started(self):
        diagnostic = "Error: Failed to configure\nfailed to list endpoints: i/o timeout"
        result = Mock(returncode=1, stderr=diagnostic, stdout="resource: Creating...")
        with patch.object(lab.subprocess, "run", return_value=result):
            with patch.object(lab.sys, "stderr"):
                with self.assertRaises(RuntimeError) as error:
                    lab.run("terraform.exe", "-chdir=terraform", "apply")
        self.assertNotIsInstance(error.exception, lab.YcEndpointTimeout)

    def test_firewall_reconnect_restarts_both_minions(self):
        subject = object.__new__(lab.Lab)
        subject.ping = Mock(side_effect=[TimeoutError("test timeout"), None])
        subject.ssh = Mock()
        subject.ensure_minions()
        self.assertEqual(subject.ping.call_count, 2)
        self.assertEqual([call.args[0] for call in subject.ssh.call_args_list], list(lab.NODES))

    def test_firewall_reconnect_keeps_healthy_minions_running(self):
        subject = object.__new__(lab.Lab)
        subject.ping = Mock()
        subject.ssh = Mock()
        subject.ensure_minions()
        subject.ssh.assert_not_called()

    def test_persistent_salt_timeout_fails_after_one_recovery(self):
        subject = object.__new__(lab.Lab)
        subject.ping = Mock(side_effect=TimeoutError("test timeout"))
        subject.ssh = Mock()
        with self.assertRaises(TimeoutError):
            subject.ensure_minions()
        self.assertEqual(subject.ping.call_count, 2)
        self.assertEqual(subject.ssh.call_count, 2)

    def test_verify_recovers_connectivity_before_states(self):
        subject = object.__new__(lab.Lab)
        subject.inventory = Mock(return_value={"yandex_compute_instance": ["test"]})
        subject.context = {"edge": "192.0.2.1"}
        subject.ping = Mock(side_effect=[TimeoutError("test timeout"), None])
        subject.ssh = Mock(side_effect=[
            "", "", json.dumps({node: {"test": {"result": False, "changes": {}}}
                                for node in lab.NODES}),
        ])
        with self.assertRaisesRegex(RuntimeError, "Salt обнаружил"):
            subject.verify()
        self.assertEqual(subject.ping.call_count, 2)
        self.assertEqual(subject.ssh.call_count, 3)

    def test_in_progress_installation_is_reused(self):
        subject = object.__new__(lab.Lab)
        subject.ssh = Mock(return_value="activating")
        subject.start_job("dz11-web", "wordpress", "/bin/bash install.sh", refresh=True)
        subject.ssh.assert_called_once()

    def test_completed_bootstrap_is_reused(self):
        subject = object.__new__(lab.Lab)
        subject.ssh = Mock(return_value="active")
        subject.start_job("dz11-web", "bootstrap", "/bin/bash install.sh")
        subject.ssh.assert_called_once()

    def test_existing_zone_is_preserved(self):
        subject = object.__new__(lab.Lab)
        subject.context = {"zone": "ru-central1-d"}
        subject.listing = Mock()
        self.assertEqual(subject.zone(), "ru-central1-d")
        subject.listing.assert_not_called()


class DestroyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.addCleanup(patch.stopall)
        patch.object(lab, "ROOT", root).start()
        patch.object(lab, "require_private_file").start()
        patch.object(lab, "run", side_effect=["fakecloud", "fakefolder"]).start()
        self.subject = lab.Lab()
        self.subject.authenticate = Mock()
        self.subject.tf_run = Mock()
        self.subject.inventory = Mock()
        self.subject.listing = Mock()
        self.subject.key.touch()
        self.observed = self.subject.local / "observed-fakecloud-fakefolder.txt"
        self.observed.write_text("8.8.8.8/32", encoding="ascii")

    def test_cleanup_only_after_api_confirms(self):
        self.subject.inventory.side_effect = [{"yandex_function": ["test-function"]}, {}]
        self.subject.listing.return_value = []
        self.subject.destroy()
        self.assertFalse(self.subject.key.exists())
        self.assertFalse(self.subject.inventory_path.exists())
        self.assertTrue(self.observed.is_file())
        self.assertEqual(self.subject.tf_run.call_count, 2)

    def test_failed_api_check_preserves_recovery_data(self):
        self.subject.inventory.side_effect = [{"yandex_function": ["test-function"]}, {}]
        self.subject.listing.return_value = [{"id": "test-function"}]
        with self.assertRaisesRegex(RuntimeError, "всё ещё видит"):
            self.subject.destroy()
        self.assertTrue(self.subject.key.exists())
        self.assertTrue(self.subject.inventory_path.exists())

    def test_resume_api_check_after_empty_state(self):
        saved = {"yandex_function": ["test-function"]}
        self.subject.inventory_path.write_text(json.dumps(saved), encoding="utf-8")
        self.subject.inventory.return_value = {}
        self.subject.listing.return_value = []
        self.subject.destroy()
        self.subject.tf_run.assert_not_called()
        self.assertFalse(self.subject.inventory_path.exists())


class PortalTests(unittest.TestCase):
    def setUp(self):
        self.materials = lab.ROOT / "salt/portal/materials.xml"
        namespace = "{http://wordpress.org/export/1.2/}"
        posts = ElementTree.parse(self.materials).findall("./channel/item")
        self.posts = [(node.findtext(namespace + "post_name"), node.findtext("title")) for node in posts]
        self.home = "http://portal.example.test/"
        self.pages = {
            self.home + f"articles/{slug}/": f"<article><h2>{html.escape(title)}</h2></article>"
            for slug, title in self.posts
        }
        self.pages[self.home] = "".join(
            f'<article class="lesson-card"><a href="{url}">link</a></article>' for url in self.pages
        )

    def test_all_eleven_cards(self):
        verified = list(verify_portal(self.materials, "portal.example.test", self.pages.__getitem__))
        self.assertEqual(verified, [slug for slug, _ in self.posts])

    def test_all_eleven_cards_by_public_ip(self):
        ip = "192.0.2.10"
        ip_home = f"http://{ip}/"
        pages = {url.replace(self.home, ip_home): body.replace(self.home, ip_home)
                 for url, body in self.pages.items()}
        self.assertEqual(list(verify_portal(self.materials, ip, pages.__getitem__)),
                         [slug for slug, _ in self.posts])

    def test_duplicate_link_fails(self):
        first = self.home + f"articles/{self.posts[0][0]}/"
        second = self.home + f"articles/{self.posts[1][0]}/"
        self.pages[self.home] = self.pages[self.home].replace(second, first)
        with self.assertRaisesRegex(RuntimeError, "11 уникальных"):
            list(verify_portal(self.materials, "portal.example.test", self.pages.__getitem__))
