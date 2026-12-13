#!/usr/bin/env python3
"""Unit tests for the pieces that do not need podman.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tetrad import quadlets
from tetrad.quadlets import (
    _refs_in,
    _referenced_units,
    generator_errors,
    validate_with_generator,
)
from tetrad.config import KINDS, Config
from tetrad.contexts import build_contexts
from tetrad.manager import Manager
from tetrad.service import Service, ServiceError, _group_ownership, _pod_ownership
from tetrad.server import Handler, origin_allowed, server_class
from tetrad.registry import (
    ImageRef,
    RemoteManifest,
    TagUpdates,
    classify_tags,
    load_auth_file,
    parse_challenge,
    parse_image_ref,
    version_key,
    with_tag,
)
from tetrad.service import _ports_text, _replace_image_line, now_iso
from tetrad.system import ImageInfo, digest_of


class ImageRefTests(unittest.TestCase):
    def test_short_name_gets_docker_hub(self):
        ref = parse_image_ref("nginx")
        self.assertEqual(ref.registry, "docker.io")
        self.assertEqual(ref.repository, "library/nginx")
        self.assertEqual(ref.tag, "latest")
        self.assertEqual(str(ref), "docker.io/library/nginx:latest")

    def test_namespaced_name(self):
        ref = parse_image_ref("grafana/grafana:11.2.0")
        self.assertEqual(ref.registry, "docker.io")
        self.assertEqual(ref.repository, "grafana/grafana")
        self.assertEqual(ref.tag, "11.2.0")

    def test_registry_with_port(self):
        ref = parse_image_ref("localhost:5000/team/app:1.2")
        self.assertEqual(ref.registry, "localhost:5000")
        self.assertEqual(ref.repository, "team/app")
        self.assertEqual(ref.tag, "1.2")

    def test_digest_reference(self):
        digest = "sha256:" + "a" * 64
        ref = parse_image_ref(f"quay.io/org/app@{digest}")
        self.assertEqual(ref.registry, "quay.io")
        self.assertEqual(ref.repository, "org/app")
        self.assertIsNone(ref.tag)
        self.assertTrue(ref.pinned)

    def test_docker_hub_alias_normalised(self):
        ref = parse_image_ref("index.docker.io/library/redis:7")
        self.assertEqual(ref.registry, "docker.io")
        self.assertEqual(ref.api_host, "registry-1.docker.io")

    def test_invalid_digest_rejected(self):
        with self.assertRaises(ValueError):
            parse_image_ref("alpine@sha256:abc")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            parse_image_ref("")


class ChallengeTests(unittest.TestCase):
    def test_bearer_challenge(self):
        header = 'Bearer realm="https://auth.docker.io/token",service="registry.docker.io",scope="repository:library/nginx:pull"'
        parsed = parse_challenge(header)
        self.assertEqual(parsed["realm"], "https://auth.docker.io/token")
        self.assertEqual(parsed["service"], "registry.docker.io")
        self.assertEqual(parsed["scope"], "repository:library/nginx:pull")

    def test_unquoted_values(self):
        parsed = parse_challenge("Basic realm=registry")
        self.assertEqual(parsed["realm"], "registry")


class ManifestTests(unittest.TestCase):
    def test_platform_lookup(self):
        manifest = RemoteManifest(
            digest="sha256:" + "1" * 64,
            body={
                "manifests": [
                    {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
                    {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}},
                    {"digest": "sha256:att", "platform": {"os": "unknown", "architecture": "unknown"}},
                ]
            },
        )
        self.assertTrue(manifest.is_index)
        self.assertEqual(manifest.platform_digest("amd64", "linux"), "sha256:amd")
        self.assertEqual(manifest.platform_digest("arm64", "linux", "v8"), "sha256:arm")
        self.assertIsNone(manifest.platform_digest("riscv64", "linux"))

    def test_single_manifest_is_not_index(self):
        manifest = RemoteManifest(digest="sha256:x", body={"config": {}, "layers": []})
        self.assertFalse(manifest.is_index)


class ParserTests(unittest.TestCase):
    TEXT = """# comment
[Unit]
Description=Test unit

[Container]
Image=nginx:1.27
Environment=FOO=bar \\
    BAZ=qux
PublishPort=8080:80
PublishPort=8443:443
"""

    def test_entries(self):
        entries, problems = quadlets.parse_unit_text(self.TEXT)
        self.assertEqual(problems, [])
        values = [e.value for e in entries if e.key == "Environment"]
        self.assertEqual(values, ["FOO=bar BAZ=qux"])
        self.assertEqual(len([e for e in entries if e.key == "PublishPort"]), 2)

    def test_sections(self):
        entries, _ = quadlets.parse_unit_text(self.TEXT)
        self.assertEqual(entries[0].section, "Unit")
        self.assertEqual(entries[1].section, "Container")

    def test_line_without_equals_reported(self):
        _, problems = quadlets.parse_unit_text("[Container]\nImage=nginx\nbroken line\n")
        self.assertEqual(len(problems), 1)

    def test_load_and_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.container"
            path.write_text(self.TEXT)
            uf = quadlets.load(path)
            self.assertEqual(uf.name, "demo")
            self.assertEqual(uf.unit, "demo.service")
            self.assertEqual(uf.value("Image", "Container"), "nginx:1.27")
            self.assertEqual(len(uf.values("PublishPort")), 2)


class SetKeyTests(unittest.TestCase):
    def test_replace(self):
        text = "[Container]\nImage=nginx\nAutoUpdate=registry\n"
        self.assertIn("AutoUpdate=none", quadlets.set_key(text, "Container", "AutoUpdate", "none"))

    def test_remove(self):
        text = "[Container]\nImage=nginx\nAutoUpdate=registry\n"
        self.assertEqual(quadlets.set_key(text, "Container", "AutoUpdate", None), "[Container]\nImage=nginx\n")

    def test_add_to_existing_section(self):
        text = "[Container]\nImage=nginx\n\n[Service]\nRestart=always\n"
        out = quadlets.set_key(text, "Container", "AutoUpdate", "registry")
        self.assertIn("Image=nginx\nAutoUpdate=registry\n", out)
        self.assertLess(out.index("AutoUpdate"), out.index("[Service]"))

    def test_add_missing_section(self):
        text = "[Container]\nImage=nginx\n"
        out = quadlets.set_key(text, "Service", "Restart", "always")
        self.assertIn("[Service]\nRestart=always", out)


class LintTests(unittest.TestCase):
    def test_missing_image_is_error(self):
        issues = quadlets.lint("[Container]\nAutoUpdate=registry\n", "container")
        self.assertTrue(any(sev == "error" and "Image" in msg for sev, msg in issues))

    def test_unknown_key_warns(self):
        issues = quadlets.lint("[Container]\nImage=nginx\nImgae=typo\n", "container")
        self.assertTrue(any(sev == "warning" and "Imgae" in msg for sev, msg in issues))

    def test_valid_unit_clean(self):
        text = "[Unit]\nDescription=x\n\n[Container]\nImage=nginx\nPublishPort=80:80\n"
        self.assertEqual([i for i in quadlets.lint(text, "container") if i[0] == "error"], [])

    def test_empty_file(self):
        self.assertEqual(quadlets.lint("", "container")[0][0], "error")


class TemplateTests(unittest.TestCase):
    """The New unit form offers eight kinds; each one has to start from a body
    that belongs to that kind."""

    def test_every_kind_lints_clean(self):
        for kind in KINDS:
            with self.subTest(kind):
                text = quadlets.template(kind, "demo")
                errors = [message for severity, message in quadlets.lint(text, kind)
                          if severity == "error"]
                self.assertEqual(errors, [], f"{kind} template:\n{text}")

    def test_a_kind_never_borrows_the_container_body(self):
        for kind in KINDS:
            if kind == "container":
                continue
            with self.subTest(kind):
                text = quadlets.template(kind, "demo")
                section = quadlets.SECTION_KIND[kind]
                self.assertIn(f"[{section}]", text)
                self.assertNotIn("[Container]", text)

    def test_the_name_reaches_the_template(self):
        self.assertIn("PodName=demo-pod", quadlets.template("pod", "demo"))
        self.assertIn("Description=demo volume", quadlets.template("volume", "demo"))


class DiscoveryTests(unittest.TestCase):
    def test_kinds_sharing_a_stem_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "media.pod").write_text("[Pod]\nPodName=media\n")
            (root / "media.network").write_text("[Network]\nNetworkName=media\n")
            (root / "media.volume").write_text("[Volume]\nVolumeName=media\n")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            names = {u.path.name for u in quadlets.discover(config)}
            self.assertEqual(names, {"media.pod", "media.network", "media.volume"})

    def test_same_unit_name_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.container").write_text("[Container]\nImage=nginx\n")
            (root / "app.kube").write_text("[Kube]\nYaml=app.yaml\n")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            units = quadlets.discover(config)
            self.assertTrue(all(u.conflict for u in units))

    def test_lower_priority_directory_shadowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            high, low = root / "etc", root / "usr"
            high.mkdir(); low.mkdir()
            (high / "app.container").write_text("[Container]\nImage=nginx:1\n")
            (low / "app.container").write_text("[Container]\nImage=nginx:2\n")
            config = Config(scope="system", quadlet_dirs=[high, low], state_dir=root / "state")
            units = quadlets.discover(config)
            self.assertEqual(len(units), 1)
            self.assertEqual(units[0].path, high / "app.container")

    def test_nested_directories_are_searched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "authentik").mkdir()
            (root / "authentik" / "authentik.container").write_text("[Container]\nImage=nginx\n")
            (root / "apps" / "web").mkdir(parents=True)
            (root / "apps" / "web" / "web.container").write_text("[Container]\nImage=nginx\n")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            names = {u.path.name for u in quadlets.discover(config)}
            self.assertEqual(names, {"authentik.container", "web.container"})

    def test_system_scope_ignores_users_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "users" / "1000").mkdir(parents=True)
            (root / "users" / "1000" / "alice.container").write_text("[Container]\nImage=nginx\n")
            (root / "shared.container").write_text("[Container]\nImage=nginx\n")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            names = {u.path.name for u in quadlets.discover(config)}
            self.assertEqual(names, {"shared.container"})

    def test_user_scope_reads_only_own_uid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            users = root / "users"
            for uid, name in (("1000", "alice"), ("1001", "bob")):
                (users / uid).mkdir(parents=True)
                (users / uid / f"{name}.container").write_text("[Container]\nImage=nginx\n")
            (users / "shared.container").write_text("[Container]\nImage=nginx\n")
            config = Config(scope="user", uid=1000, quadlet_dirs=[users], state_dir=root / "state")
            names = {u.path.name for u in quadlets.discover(config)}
            self.assertEqual(names, {"alice.container", "shared.container"})

    def test_nested_dropins_are_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app").mkdir()
            (root / "app" / "app.container").write_text("[Container]\nImage=nginx\n")
            dropins = root / "app" / "app.container.d"
            dropins.mkdir()
            (dropins / "10-label.conf").write_text("[Container]\nLabel=test=1\n")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            units = quadlets.discover(config)
            self.assertEqual(len(units), 1)
            self.assertEqual([p.name for p in units[0].dropins], ["10-label.conf"])

    def test_same_name_in_two_subdirectories_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sub in ("one", "two"):
                (root / sub).mkdir()
                (root / sub / "app.container").write_text("[Container]\nImage=nginx\n")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            units = quadlets.discover(config)
            self.assertEqual(len(units), 2)
            self.assertTrue(all(u.conflict for u in units))


class PodOwnershipTests(unittest.TestCase):
    def _units(self, root: Path):
        return quadlets.discover(Config(scope="system", quadlet_dirs=[root], state_dir=root / "state"))

    def _unit(self, root: Path, name: str, body: str):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return quadlets.load(path)

    def test_related_units_follow_the_pod(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "media.pod", "[Pod]\nPodName=media\nNetwork=media-net\n")
            self._unit(root, "media-data.volume", "[Volume]\nVolumeName=media-data\n")
            self._unit(root, "media-net.network", "[Network]\nNetworkName=media-net\n")
            self._unit(
                root, "jellyfin.container",
                "[Container]\nImage=jellyfin\nPod=media\nVolume=media-data:/config\nNetwork=media-net\n",
            )
            owner = _pod_ownership(self._units(root))
            self.assertEqual(owner.get("jellyfin.container"), "media.pod")
            self.assertEqual(owner.get("media-data.volume"), "media.pod")
            self.assertEqual(owner.get("media-net.network"), "media.pod")

    def test_volume_shared_by_two_pods_stays_top_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "a.pod", "[Pod]\nPodName=a\n")
            self._unit(root, "b.pod", "[Pod]\nPodName=b\n")
            self._unit(root, "shared.volume", "[Volume]\nVolumeName=shared\n")
            self._unit(root, "a.container", "[Container]\nImage=nginx\nPod=a.pod\nVolume=shared:/x\n")
            self._unit(root, "b.container", "[Container]\nImage=nginx\nPod=b.pod\nVolume=shared:/x\n")
            owner = _pod_ownership(self._units(root))
            self.assertNotIn("shared.volume", owner)

    def test_volume_shared_with_a_standalone_container_still_follows_the_pod(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "a.pod", "[Pod]\nPodName=a\n")
            self._unit(root, "data.volume", "[Volume]\nVolumeName=data\n")
            self._unit(root, "a.container", "[Container]\nImage=nginx\nPod=a.pod\nVolume=data:/x\n")
            self._unit(root, "standalone.container", "[Container]\nImage=nginx\nVolume=data:/y\n")
            owner = _pod_ownership(self._units(root))
            self.assertEqual(owner.get("data.volume"), "a.pod")

    def test_volume_used_only_outside_the_pod_stays_top_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "a.pod", "[Pod]\nPodName=a\n")
            self._unit(root, "data.volume", "[Volume]\nVolumeName=data\n")
            self._unit(root, "standalone.container", "[Container]\nImage=nginx\nVolume=data:/y\n")
            owner = _pod_ownership(self._units(root))
            self.assertNotIn("data.volume", owner)


class GroupOwnershipTests(unittest.TestCase):
    def _units(self, root: Path):
        return quadlets.discover(Config(scope="system", quadlet_dirs=[root], state_dir=root / "state"))

    def _unit(self, root: Path, name: str, body: str):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return quadlets.load(path)

    def test_standalone_container_owns_its_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "postgres-data.volume", "[Volume]\nVolumeName=postgres-data\n")
            self._unit(root, "postgres.container", "[Container]\nImage=postgres\nVolume=postgres-data:/var/lib/postgresql/data:Z\n")
            owner = _group_ownership(self._units(root))
            self.assertEqual(owner.get("postgres-data.volume"), "postgres.container")

    def test_standalone_container_owns_its_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "web.network", "[Network]\nNetworkName=web-net\n")
            self._unit(root, "web.container", "[Container]\nImage=nginx\nNetwork=web-net\n")
            owner = _group_ownership(self._units(root))
            self.assertEqual(owner.get("web.network"), "web.container")

    def test_volume_used_by_two_standalone_containers_stays_top_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "shared.volume", "[Volume]\nVolumeName=shared\n")
            self._unit(root, "one.container", "[Container]\nImage=nginx\nVolume=shared:/a\n")
            self._unit(root, "two.container", "[Container]\nImage=nginx\nVolume=shared:/b\n")
            owner = _group_ownership(self._units(root))
            self.assertNotIn("shared.volume", owner)

    def test_pod_wins_over_a_standalone_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "a.pod", "[Pod]\nPodName=a\n")
            self._unit(root, "data.volume", "[Volume]\nVolumeName=data\n")
            self._unit(root, "a.container", "[Container]\nImage=nginx\nPod=a.pod\nVolume=data:/x\n")
            self._unit(root, "standalone.container", "[Container]\nImage=nginx\nVolume=data:/y\n")
            owner = _group_ownership(self._units(root))
            self.assertEqual(owner.get("data.volume"), "a.pod")
            self.assertNotIn("standalone.container", owner)

    def test_container_in_a_pod_is_not_its_own_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "a.pod", "[Pod]\nPodName=a\n")
            self._unit(root, "a.container", "[Container]\nImage=nginx\nPod=a.pod\n")
            owner = _group_ownership(self._units(root))
            self.assertEqual(owner.get("a.container"), "a.pod")

    def test_artifact_without_users_is_not_grouped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._unit(root, "orphan.volume", "[Volume]\nVolumeName=orphan\n")
            owner = _group_ownership(self._units(root))
            self.assertEqual(owner, {})


class ConfigTests(unittest.TestCase):
    def test_writable_inside_configured_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "app.container"
            path.write_text("x")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state")
            self.assertTrue(config.writable(path))

    def test_outside_configured_dir_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "app.container"
            path.write_text("x")
            config = Config(scope="system", quadlet_dirs=[root / "units"], state_dir=root / "state")
            self.assertFalse(config.writable(path))

    def test_read_only_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "app.container"
            path.write_text("x")
            config = Config(scope="system", quadlet_dirs=[root], state_dir=root / "state", write_enabled=False)
            self.assertFalse(config.writable(path))


class SummaryTests(unittest.TestCase):
    def test_a_unit_that_gave_up_after_a_bad_exit_is_failed(self):
        # systemd leaves such a unit inactive, not failed, once it has hit its
        # restart limit; counting only ActiveState=failed hides the crash.
        items = [
            {"status": {"active": "active", "result": ""}},
            {"status": {"active": "inactive", "result": "success"}},
            {"status": {"active": "inactive", "result": "exit-code"}},
            {"status": {"active": "failed", "result": "exit-code"}},
        ]
        summary = Service.summarise(items)
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["running"], 1)
        self.assertEqual(summary["failed"], 2)

    def test_a_unit_stopped_on_purpose_is_not_failed(self):
        summary = Service.summarise([{"status": {"active": "inactive", "result": "success"}}])
        self.assertEqual(summary["failed"], 0)


class MultiUserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.system_dir = root / "system"
        self.system_dir.mkdir()
        (self.system_dir / "nginx.container").write_text("[Container]\nImage=nginx\n")
        self.homes = {}
        for name in ("alice", "bob"):
            home = root / name
            units = home / ".config/containers/systemd"
            units.mkdir(parents=True)
            (units / f"{name}.container").write_text(f"[Container]\nImage=redis\nContainerName={name}\n")
            self.homes[name] = home

    def tearDown(self):
        self.tmp.cleanup()

    def _manager(self, users=True):
        base = Config(
            scope="system",
            quadlet_dirs=[self.system_dir],
            state_dir=self.root / "state",
            multi_user=users,
            users=[f"alice={self.homes['alice']}", f"bob={self.homes['bob']}"] if users else [],
        )
        return Manager(base)

    def test_contexts_and_dirs(self):
        manager = self._manager()
        self.assertEqual([c.id for c in manager.contexts], ["system", "alice", "bob"])
        alice = manager.contexts[1]
        self.assertEqual(alice.scope, "user")
        self.assertIn(self.homes["alice"] / ".config/containers/systemd", alice.dirs)
        self.assertEqual(alice.state_dir, self.root / "state" / "users" / "alice")
        config = alice.config(manager.base)
        self.assertEqual(config.scope, "user")
        self.assertEqual(config.run_as, ["runuser", "-u", "alice", "--"])
        self.assertEqual(config.env["HOME"], str(self.homes["alice"]))
        self.assertEqual(config.systemctl_argv()[-1], "--user")
        # The scope has to reach the command that actually runs, not just the
        # helper: a user's units are only visible to that account's manager.
        self.assertEqual(Service(config).systemd.runner.prefix[-1], "--user")
        self.assertEqual(Service(config).journald.prefix[-1], "--user")

    def test_single_context_keeps_plain_ids(self):
        single = Config(
            scope="system", quadlet_dirs=[self.system_dir], state_dir=self.root / "state"
        )
        manager = Manager(single)
        self.assertFalse(manager.multi)
        self.assertEqual(manager.qualify("system", "nginx.container"), "nginx.container")

    def test_multi_context_prefixes_ids(self):
        manager = self._manager()
        self.assertTrue(manager.multi)
        self.assertEqual(manager.qualify("alice", "alice.container"), "alice:alice.container")

    def test_payload_qualifies_a_groups_head(self):
        # In a multi-context payload every id carries its context, so a bare
        # "media.pod" in "group" would never match the head row and the member
        # would fall out of the list.
        (self.system_dir / "media.pod").write_text("[Pod]\nPodName=media\n")
        (self.system_dir / "jellyfin.container").write_text(
            "[Container]\nImage=jellyfin\nPod=media.pod\n")
        manager = self._manager()
        canned = {
            "system": [
                {"id": "media.pod", "kind": "pod", "group": None},
                {"id": "jellyfin.container", "kind": "container", "group": "media.pod"},
            ],
            "alice": [],
            "bob": [],
        }
        for ctx_id, service in manager.services.items():
            service.items = lambda ctx_id=ctx_id: [dict(i) for i in canned[ctx_id]]
        payload = manager.state_payload()
        by_id = {u["id"]: u for u in payload["units"]}
        self.assertEqual(by_id["system:jellyfin.container"]["group"], "system:media.pod")
        self.assertIsNone(by_id["system:media.pod"]["group"])

    def test_pod_detail_qualifies_its_members(self):
        (self.system_dir / "media.pod").write_text("[Pod]\nPodName=media\n")
        manager = self._manager()
        manager.services["system"].unit_detail = lambda name: {
            "id": "media.pod", "kind": "pod", "group": None,
            "group_members": ["jellyfin.container", "media.volume"],
        }
        data = manager.unit_detail("system:media.pod")
        self.assertEqual(data["group_members"],
                         ["system:jellyfin.container", "system:media.volume"])

    def test_resolve_composite_and_bare(self):
        manager = self._manager()
        service, uf = manager.resolve("alice:alice.container")
        self.assertEqual(service.config.context_id, "alice")
        self.assertEqual(uf.path.name, "alice.container")

        service, uf = manager.resolve("nginx.container")
        self.assertEqual(service.config.context_id, "system")

        service, uf = manager.resolve("alice.container")
        self.assertEqual(service.config.context_id, "alice")

    def test_ambiguous_bare_name(self):
        for name, home in self.homes.items():
            (home / ".config/containers/systemd" / "shared.container").write_text(
                "[Container]\nImage=nginx\n"
            )
        manager = self._manager()
        with self.assertRaises(ServiceError) as ctx:
            manager.resolve("shared.container")
        self.assertEqual(ctx.exception.status, 409)

    def test_unknown_context(self):
        manager = self._manager()
        with self.assertRaises(ServiceError) as ctx:
            manager.resolve("carol:carol.container")
        self.assertEqual(ctx.exception.status, 404)

    def test_build_contexts_without_users_is_system_only(self):
        config = Config(scope="system", quadlet_dirs=[self.system_dir], state_dir=self.root / "state")
        self.assertEqual([c.id for c in build_contexts(config)], ["system"])


class HelperTests(unittest.TestCase):
    def test_unit_names(self):
        self.assertEqual(quadlets.unit_name("app", "container"), "app.service")
        self.assertEqual(quadlets.unit_name("app", "network"), "app-network.service")
        self.assertEqual(quadlets.unit_name("app", "socket"), "app-socket.socket")

    def test_digest_of(self):
        self.assertEqual(digest_of("docker.io/library/nginx@sha256:abc"), "sha256:abc")
        self.assertEqual(digest_of("docker.io/library/nginx:1.27"), "")

    def test_ports_text(self):
        ports = [{"host_ip": "0.0.0.0", "host_port": 8080, "container_port": 80, "protocol": "tcp"}]
        self.assertEqual(_ports_text(ports), "8080->80/tcp")

    def test_image_size(self):
        info = ImageInfo(ref="x", size=192_000_000)
        self.assertEqual(info.size_text, "192.0 MB")

    def test_now_iso_parses(self):
        from datetime import datetime
        self.assertIsInstance(datetime.fromisoformat(now_iso()), datetime)

    def test_auth_file_parsing(self):
        import base64
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            encoded = base64.b64encode(b"user:secret").decode()
            path.write_text(json.dumps({"auths": {"https://index.docker.io/v1/": {"auth": encoded}}}))
            auth = load_auth_file(path)
            self.assertEqual(auth["docker.io"], ("user", "secret"))


class VersionTagTests(unittest.TestCase):
    def test_version_key(self):
        self.assertEqual(version_key("2026.8.4"), ((2026, 8, 4), ""))
        self.assertEqual(version_key("v1.2.3"), ((1, 2, 3), ""))
        self.assertEqual(version_key("2026.8.4-rc1"), ((2026, 8, 4), "-rc1"))
        self.assertIsNone(version_key("latest"))
        self.assertIsNone(version_key("edge"))

    def test_patch_bump_in_the_same_series(self):
        tags = ["2026.8.1", "2026.8.4", "2026.8.7", "2026.9.0", "2026.11.2"]
        found = classify_tags("2026.8.4", tags)
        self.assertEqual(found.patch, "2026.8.7")
        self.assertEqual(found.minor, "2026.11.2")
        self.assertEqual(found.major, "")
        # The category is the largest step on offer, so the row reads as a
        # minor update even though a patch release exists as well.
        self.assertEqual(found.level, "minor")
        # One click moves to the newest tag that stays on the major version.
        self.assertEqual(found.recommended, "2026.11.2")
        self.assertEqual(found.safe, "2026.11.2")
        self.assertEqual(found.newest, "2026.11.2")

    def test_patch_only_reads_as_a_patch(self):
        found = classify_tags("2026.8.4", ["2026.8.4", "2026.8.7"])
        self.assertEqual(found.level, "patch")
        self.assertEqual(found.recommended, "2026.8.7")

    def test_patch_and_minor_prefers_the_newest_safe_tag(self):
        # nut_webgui: 0.10.4 has both 0.10.6 and 0.11.0 published.
        found = classify_tags("0.10.4", ["0.10.4", "0.10.5", "0.10.6", "0.11.0"])
        self.assertEqual(found.patch, "0.10.6")
        self.assertEqual(found.minor, "0.11.0")
        self.assertEqual(found.level, "minor")
        self.assertEqual(found.recommended, "0.11.0")
        self.assertEqual(found.recommended_level, "minor")
        self.assertEqual(found.newest, "0.11.0")

    def test_already_newest(self):
        found = classify_tags("2026.8.7", ["2026.8.4", "2026.8.7"])
        self.assertFalse(found.any)
        self.assertEqual(found.newest, "")
        self.assertEqual(found.recommended, "")

    def test_minor_bump_is_reported(self):
        found = classify_tags("v1.88.0", ["v1.88.0", "v1.91.1"])
        self.assertEqual(found.patch, "")
        self.assertEqual(found.minor, "v1.91.1")
        self.assertEqual(found.level, "minor")
        self.assertEqual(found.safe, "v1.91.1")

    def test_minor_bump_keeps_the_variant_suffix(self):
        found = classify_tags("v0.9.0-omnibus", ["v0.9.0-omnibus", "v0.10.0-omnibus"])
        self.assertEqual(found.minor, "v0.10.0-omnibus")
        self.assertEqual(found.patch, "")

    def test_major_bump_is_reported_but_not_safe(self):
        found = classify_tags("17.11-alpine", ["17.11-alpine", "17.12-alpine", "19.0-alpine"])
        self.assertEqual(found.minor, "17.12-alpine")
        self.assertEqual(found.major, "19.0-alpine")
        self.assertEqual(found.level, "major")
        self.assertEqual(found.recommended, "17.12-alpine")
        self.assertEqual(found.recommended_level, "minor")
        self.assertEqual(found.safe, "17.12-alpine")
        self.assertEqual(found.newest, "19.0-alpine")

    def test_build_suffix_is_kept(self):
        # qbittorrent: 5.2.4-1 -> 5.3.1-1, the -1 revision stays.
        found = classify_tags("5.2.4-1", ["5.2.4-1", "5.3.1-1", "5.3.1-2", "5.3.1"])
        self.assertEqual(found.minor, "5.3.1-1")
        self.assertEqual(found.level, "minor")

    def test_prerelease_is_reported_but_not_offered(self):
        found = classify_tags("v3.41.3", ["v3.41.3", "v3.41.4-rc2"])
        self.assertEqual(found.patch, "")
        self.assertEqual(found.minor, "")
        self.assertEqual(found.major, "")
        self.assertEqual(found.prerelease, "v3.41.4-rc2")
        self.assertEqual(found.level, "")
        self.assertFalse(found.any)

    def test_prerelease_from_another_line_is_ignored(self):
        # 12.0-rc1 is not an upgrade path for 10.10.3, so say nothing at all.
        found = classify_tags("10.10.3", ["10.10.3", "12.0-rc1"])
        self.assertEqual(found.prerelease, "")
        self.assertEqual(found.level, "")

    def test_suffix_must_match(self):
        found = classify_tags("1.2.3-alpine", ["1.2.3-alpine", "1.2.4", "1.2.4-alpine"])
        self.assertEqual(found.patch, "1.2.4-alpine")

    def test_non_version_tag_is_ignored(self):
        self.assertEqual(classify_tags("latest", ["latest", "2.0"]), TagUpdates(current="latest"))

    def test_rolling_major_tag_only_reports_a_major(self):
        found = classify_tags("17", ["17", "17.2", "18"])
        self.assertEqual(found.patch, "")
        self.assertEqual(found.minor, "")
        self.assertEqual(found.major, "18")
        self.assertEqual(found.safe, "")
        # There is no safe tag, so one click crosses the major and the label
        # says so; the row chip and the detail picker both read this.
        self.assertEqual(found.recommended, "18")
        self.assertEqual(found.recommended_level, "major")

    def test_major_only_update_is_recommended_as_a_major(self):
        found = classify_tags("v1.9.0", ["v1.9.0", "v2.0.0"])
        self.assertEqual(found.major, "v2.0.0")
        self.assertEqual(found.safe, "")
        self.assertEqual(found.recommended, "v2.0.0")
        self.assertEqual(found.recommended_level, "major")

    def test_major_minor_tag_follows_its_patch(self):
        found = classify_tags("1.27", ["1.27", "1.27.4", "1.28", "1.31"])
        self.assertEqual(found.patch, "1.27.4")
        self.assertEqual(found.minor, "1.31")
        self.assertEqual(found.major, "")

    def test_with_tag_keeps_the_spelling(self):
        self.assertEqual(with_tag("ghcr.io/goauthentik/server:2026.8.4", "2026.8.7"),
                         "ghcr.io/goauthentik/server:2026.8.7")
        self.assertEqual(with_tag("ghcr.io/goauthentik/server", "2026.8.7"),
                         "ghcr.io/goauthentik/server:2026.8.7")
        digest = "sha256:" + "a" * 64
        self.assertEqual(with_tag(f"ghcr.io/x/y:1.0@{digest}", "1.1"), "ghcr.io/x/y:1.1")


class ReplaceImageLineTests(unittest.TestCase):
    def test_replaces_only_the_container_image(self):
        text = (
            "[Unit]\nDescription=App\n\n"
            "[Container]\nImage=ghcr.io/x/y:1.0\nPublishPort=8080:80\n\n"
            "[Service]\nRestart=always\n"
        )
        out = _replace_image_line(text, "ghcr.io/x/y:1.1")
        self.assertIn("Image=ghcr.io/x/y:1.1", out)
        self.assertIn("PublishPort=8080:80", out)
        self.assertIn("Description=App", out)
        self.assertNotIn(":1.0", out)

    def test_missing_image_returns_none(self):
        self.assertIsNone(_replace_image_line("[Container]\nPublishPort=80\n", "x:1"))

    def test_continuation_is_left_alone(self):
        text = "[Container]\nImage=x:1 \\\n  more\n"
        self.assertIsNone(_replace_image_line(text, "x:2"))


class OriginTests(unittest.TestCase):
    """The CSRF check has to survive a proxy rewriting the Host header."""

    def test_missing_origin_is_fine(self):
        self.assertTrue(origin_allowed(None, "127.0.0.1:8765"))

    def test_same_host(self):
        self.assertTrue(origin_allowed("http://127.0.0.1:8765", "127.0.0.1:8765"))

    def test_default_port_is_ignored(self):
        # The browser drops :443, some proxies add it back to Host.
        self.assertTrue(origin_allowed("https://quadlets.example.com", "quadlets.example.com:443"))
        self.assertTrue(origin_allowed("http://quadlets.example.com", "quadlets.example.com:80"))

    def test_forwarded_host_is_used(self):
        self.assertTrue(origin_allowed("https://quadlets.example.com", "127.0.0.1:8765",
                                       forwarded="quadlets.example.com"))

    def test_allow_list_covers_a_rewritten_host(self):
        self.assertTrue(origin_allowed("https://qm.example.com:8443", "127.0.0.1:8765",
                                       extra=["https://qm.example.com"]))
        self.assertFalse(origin_allowed("https://qm.example.com", "127.0.0.1:8765",
                                        extra=["https://other.example.com"]))

    def test_another_site_is_refused(self):
        self.assertFalse(origin_allowed("https://evil.example", "quadlets.example.com"))

    def test_null_origin_is_refused_without_a_token(self):
        self.assertFalse(origin_allowed("null", "quadlets.example.com"))

    def test_null_origin_is_accepted_with_a_token(self):
        # A privacy extension or a sandboxed frame hides the origin. With a
        # token the SameSite=Strict cookie cannot arrive from another site.
        self.assertTrue(origin_allowed("null", "quadlets.example.com", allow_null=True))


class ServerFamilyTests(unittest.TestCase):
    """A listen address from TETRAD_LISTEN has to reach the right socket."""

    def test_ipv6_host_uses_the_ipv6_family(self):
        # HTTPServer is IPv4-only, so [::1] fails to bind without this.
        for host in ("::1", "::", "fe80::1"):
            with self.subTest(host=host):
                self.assertEqual(server_class(host).address_family, socket.AF_INET6)

    def test_ipv4_hosts_stay_ipv4(self):
        for host in ("127.0.0.1", "0.0.0.0", "localhost"):
            with self.subTest(host=host):
                self.assertEqual(server_class(host).address_family, socket.AF_INET)


class ClientResetTests(unittest.TestCase):
    """A dropped client is routine, not an error worth a traceback."""

    class ResetReader:
        def readline(self, *_args):
            raise ConnectionResetError(10054, "reset by peer")

    def test_a_reset_connection_closes_quietly(self):
        handler = Handler.__new__(Handler)
        handler.rfile = self.ResetReader()
        handler.close_connection = False
        handler.handle_one_request()  # must not raise
        self.assertTrue(handler.close_connection)

    def test_a_route_lets_the_disconnect_through(self):
        # A failed write must reach handle_one_request instead of being logged
        # as an internal error by the route's catch-all.
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            app=SimpleNamespace(manager=SimpleNamespace(state_payload=lambda: {}))
        )
        handler.path = "/api/state"
        handler._guard = lambda: True

        def boom(*_args, **_kwargs):
            raise ConnectionResetError(10054, "reset by peer")

        handler._json = boom
        with self.assertRaises(ConnectionError):
            handler.do_GET()


class BackupRetentionTests(unittest.TestCase):
    def make_sets(self, root: Path, count: int) -> Path:
        backups = root / "backups"
        for index in range(count):
            (backups / f"20260101-00000{index}-000").mkdir(parents=True)
        return backups

    def test_keeps_the_configured_number_of_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            backups = self.make_sets(Path(tmp), 5)
            quadlets._prune_backups(Config(scope="system", state_dir=Path(tmp), backup_keep=2))
            self.assertEqual(sorted(p.name for p in backups.iterdir()),
                             ["20260101-000003-000", "20260101-000004-000"])

    def test_zero_still_keeps_the_newest_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            backups = self.make_sets(Path(tmp), 3)
            quadlets._prune_backups(Config(scope="system", state_dir=Path(tmp), backup_keep=0))
            self.assertEqual([p.name for p in backups.iterdir()], ["20260101-000002-000"])


class ReferenceTests(unittest.TestCase):
    """The generator needs the files a unit names, not just the unit."""

    def test_pod_and_volume_are_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.pod").write_text("[Pod]\nPodName=app\n", encoding="utf-8")
            (root / "app.volume").write_text("[Volume]\n", encoding="utf-8")
            config = Config(quadlet_dirs=[root])
            text = "[Container]\nImage=nginx\nPod=app.pod\nVolume=app.volume:/data\n"
            found = {p.name for p in _referenced_units(config, text)}
            self.assertEqual(found, {"app.pod", "app.volume"})

    def test_references_are_followed_transitively(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.pod").write_text("[Pod]\nNetwork=app.network\n", encoding="utf-8")
            (root / "app.network").write_text("[Network]\n", encoding="utf-8")
            config = Config(quadlet_dirs=[root])
            found = {p.name for p in _referenced_units(config, "[Container]\nPod=app.pod\n")}
            self.assertEqual(found, {"app.pod", "app.network"})

    def test_plain_images_and_paths_are_not_files(self):
        text = ("[Container]\nImage=ghcr.io/x/y:1.2\nVolume=/host/path:/data\n"
                "Network=host\nPublishPort=8080:80\n")
        self.assertEqual(_refs_in(text), [])

    def test_missing_reference_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(quadlet_dirs=[Path(tmp)])
            self.assertEqual(_referenced_units(config, "[Container]\nPod=gone.pod\n"), [])

    def test_reference_in_a_subdirectory_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "authentik").mkdir()
            (root / "authentik" / "app.pod").write_text("[Pod]\n", encoding="utf-8")
            config = Config(quadlet_dirs=[root])
            found = [p.name for p in _referenced_units(config, "[Container]\nPod=app.pod\n")]
            self.assertEqual(found, ["app.pod"])


FAKE_GENERATOR = '''
import os, sys
from pathlib import Path

root = Path(os.environ["QUADLET_UNIT_DIRS"])
status = 0
for unit in sorted(root.glob("*.container")):
    print(f'quadlet-generator[{os.getpid()}]: Loading source unit file {unit}', file=sys.stderr)
    for line in unit.read_text(encoding="utf-8").splitlines():
        if not line.startswith("Pod="):
            continue
        pod = line.split("=", 1)[1].strip()
        if pod and not (root / pod).exists():
            print(f'quadlet-generator[{os.getpid()}]: converting "{unit.name}": pod {pod} not found',
                  file=sys.stderr)
            status = 1
broken = os.environ.get("FAKE_GENERATOR_FAIL")
if broken:
    print(f'quadlet-generator[{os.getpid()}]: converting "{broken}": unsupported key', file=sys.stderr)
    status = 1
if status == 0:
    print("# generated")
sys.exit(status)
'''


class GeneratorParseTests(unittest.TestCase):
    """Only a "converting" line is a complaint; loading lines are noise."""

    def test_loading_lines_are_not_complaints(self):
        output = ('quadlet-generator[42]: Loading source unit file /tmp/x/web.container\n'
                  '---web.service---\n[Service]\n')
        self.assertEqual(generator_errors(output), {})

    def test_converting_line_is_the_complaint(self):
        output = ('quadlet-generator[42]: Loading source unit file /tmp/x/web.container\n'
                  'quadlet-generator[42]: converting "web.container": unsupported key \'jImage\'\n'
                  'quadlet-generator[42]: processing encountered some errors\n')
        self.assertEqual(generator_errors(output),
                         {"web.container": "unsupported key 'jImage'"})

    def test_unattributed_error_is_kept(self):
        self.assertEqual(generator_errors("Error: cannot write to /run\n"),
                         {"": "Error: cannot write to /run"})


def fake_quadlet_config(root: Path, fail: str = "") -> Config:
    """A config whose quadlet generator is the stand-in above."""
    (root / "fake_generator.py").write_text(FAKE_GENERATOR, encoding="utf-8")
    if os.name == "nt":
        binary = root / "fake-quadlet.bat"
        binary.write_text(f'@echo off\r\n"{sys.executable}" "%~dp0fake_generator.py" %*\r\n',
                          encoding="utf-8")
    else:
        binary = root / "fake-quadlet"
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root}/fake_generator.py" "$@"\n',
                          encoding="utf-8")
        binary.chmod(0o755)
    return Config(quadlet_dirs=[root], quadlet_bin=str(binary),
                  env={"FAKE_GENERATOR_FAIL": fail} if fail else {})


class AtomicWriteTests(unittest.TestCase):
    """A unit file must hold exactly the bytes the editor produced."""

    def test_line_endings_are_not_translated(self):
        # Text mode would give every line a CR on Windows, and systemd reports
        # a file like that against a line that looks correct.
        from tetrad.service import _atomic_write
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "app.container")
            _atomic_write(path, "[Container]\nImage=nginx\n")
            self.assertEqual(path.read_bytes(), b"[Container]\nImage=nginx\n")


class PodCreateTests(unittest.TestCase):
    """A new pod is written whole, or not at all."""

    def service(self, root: Path, **config_kwargs) -> Service:
        config = fake_quadlet_config(root)
        for key, value in config_kwargs.items():
            setattr(config, key, value)
        service = Service(config)
        # daemon-reload is systemd's job; the point here is the files.
        service.systemd = SimpleNamespace(
            daemon_reload=lambda: SimpleNamespace(ok=True, message=""))
        return service

    def test_writes_the_pod_its_members_and_the_published_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.service(root).create_pod(
                "media", "media", ["8080:80"],
                [{"name": "web", "image": "docker.io/library/nginx:1.27"},
                 {"name": "db", "image": "docker.io/library/postgres:17"}])
            self.assertTrue(result["ok"])
            folder = root / "media"
            self.assertEqual(sorted(child.name for child in folder.iterdir()),
                             ["db.container", "media.pod", "web.container"])
            pod = (folder / "media.pod").read_text(encoding="utf-8")
            self.assertIn("PodName=media-pod", pod)
            self.assertIn("PublishPort=8080:80", pod)
            self.assertIn("Requires=web.container db.container", pod)
            self.assertIn("WantedBy=default.target", pod)
            web = (folder / "web.container").read_text(encoding="utf-8")
            self.assertIn("Pod=media.pod", web)
            self.assertIn("ContainerName=web", web)
            self.assertIn("Image=docker.io/library/nginx:1.27", web)
            self.assertIn("WantedBy=media.pod", web)

    def test_the_folder_defaults_to_the_pod_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.service(root).create_pod("", "media", [], [{"name": "web", "image": "nginx"}])
            self.assertTrue((root / "media" / "media.pod").is_file())

    def test_an_existing_folder_is_refused_before_anything_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "media").mkdir()
            with self.assertRaises(ServiceError) as caught:
                self.service(root).create_pod("media", "media", [],
                                              [{"name": "web", "image": "nginx"}])
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(list((root / "media").iterdir()), [])

    def test_a_member_without_an_image_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ServiceError):
                self.service(root).create_pod("media", "media", [],
                                              [{"name": "web", "image": "  "}])
            self.assertFalse((root / "media").exists())

    def test_a_member_listed_twice_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ServiceError) as caught:
                self.service(root).create_pod("media", "media", [],
                                              [{"name": "web", "image": "nginx"},
                                               {"name": "web", "image": "nginx"}])
            self.assertIn("twice", str(caught.exception))
            self.assertFalse((root / "media").exists())

    def test_a_port_that_is_not_a_mapping_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ServiceError):
                self.service(root).create_pod("media", "media", ["eighty"],
                                              [{"name": "web", "image": "nginx"}])
            self.assertFalse((root / "media").exists())

    def test_a_file_that_fails_validation_takes_the_whole_folder_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = self.service(root)
            service.validate = lambda name, text: {
                "ok": name != "web.container",
                "errors": ["deliberately rejected"] if name == "web.container" else [],
                "warnings": [],
            }
            with self.assertRaises(ServiceError) as caught:
                service.create_pod("media", "media", [],
                                   [{"name": "web", "image": "nginx"}])
            self.assertIn("nothing was written", str(caught.exception))
            self.assertFalse((root / "media").exists())

    def test_volumes_are_written_and_mounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.service(root).create_pod(
                "photos", "photos", [], [{"name": "web", "image": "nginx",
                                          "volumes": ["photos-data.volume:/data:Z",
                                                      "/opt/photos:/config:Z"]}],
                ["photos-data"])
            folder = root / "photos"
            self.assertEqual(sorted(child.name for child in folder.iterdir()),
                             ["photos-data.volume", "photos.pod", "web.container"])
            volume = (folder / "photos-data.volume").read_text(encoding="utf-8")
            self.assertIn("VolumeName=photos-data", volume)
            web = (folder / "web.container").read_text(encoding="utf-8")
            self.assertIn("Volume=photos-data.volume:/data:Z", web)
            self.assertIn("Volume=/opt/photos:/config:Z", web)
            self.assertIn("Requires=photos-data.volume", web)

    def test_a_mount_of_an_undeclared_volume_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ServiceError) as caught:
                self.service(root).create_pod(
                    "photos", "photos", [], [{"name": "web", "image": "nginx",
                                              "volumes": ["ghost.volume:/data"]}], [])
            self.assertIn("ghost.volume", str(caught.exception))
            self.assertFalse((root / "photos").exists())

    def test_preview_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.service(root).preview_pod(
                "photos", "photos", ["8080:80"],
                [{"name": "web", "image": "nginx"}], ["photos-data"])
            self.assertTrue(result["ok"])
            self.assertEqual(sorted(result["files"]),
                             ["photos-data.volume", "photos.pod", "web.container"])
            self.assertFalse((root / "photos").exists())

    def test_preview_points_out_a_volume_nobody_mounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.service(root).preview_pod(
                "photos", "photos", [], [{"name": "web", "image": "nginx"}], ["photos-data"])
            self.assertTrue(any("photos-data.volume" in w for w in result["warnings"]),
                            result["warnings"])

    def test_edited_text_is_what_gets_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = self.service(root)
            draft = service.preview_pod("photos", "photos", [],
                                        [{"name": "web", "image": "nginx"}], [])
            files = dict(draft["files"])
            files["web.container"] = files["web.container"].replace(
                "Image=nginx", "Image=nginx\nEnvironment=APP_ENV=production")
            service.create_pod("photos", "photos", [], [{"name": "web", "image": "nginx"}],
                               [], files)
            written = (root / "photos" / "web.container").read_text(encoding="utf-8")
            self.assertIn("Environment=APP_ENV=production", written)

    def test_a_file_that_does_not_belong_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = self.service(root)
            draft = service.preview_pod("photos", "photos", [],
                                        [{"name": "web", "image": "nginx"}], [])
            files = dict(draft["files"])
            files["../escape.container"] = "[Container]\nImage=nginx\n"
            with self.assertRaises(ServiceError) as caught:
                service.create_pod("photos", "photos", [], [{"name": "web", "image": "nginx"}],
                                   [], files)
            self.assertIn("not part of this pod", str(caught.exception))
            self.assertFalse((root / "photos").exists())

    def test_an_incomplete_set_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = self.service(root)
            draft = service.preview_pod("photos", "photos", [],
                                        [{"name": "web", "image": "nginx"}], [])
            files = {"photos.pod": draft["files"]["photos.pod"]}
            with self.assertRaises(ServiceError) as caught:
                service.create_pod("photos", "photos", [], [{"name": "web", "image": "nginx"}],
                                   [], files)
            self.assertIn("incomplete", str(caught.exception))

    def test_a_runtime_directory_is_refused(self):
        # A folder written under the account's runtime directory is gone after
        # a reboot, so creating one there would be a unit that disappears.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = self.service(root, runtime_dir=root)
            with self.assertRaises(ServiceError) as caught:
                service.create_pod("media", "media", [], [{"name": "web", "image": "nginx"}])
            self.assertEqual(caught.exception.status, 403)
            self.assertIn("reboot", str(caught.exception))
            self.assertFalse((root / "media").exists())


class GeneratorIsolationTests(unittest.TestCase):
    """A pod member validates inside the temp dir that holds its pod file."""

    def _config(self, root: Path) -> Config:
        return fake_quadlet_config(root)

    def test_pod_member_passes_when_the_pod_is_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.pod").write_text("[Pod]\nPodName=app\n", encoding="utf-8")
            config = self._config(root)
            result = validate_with_generator(
                config, "[Container]\nImage=nginx\nPod=app.pod\n", "web.container")
            self.assertIsNotNone(result)
            result = result or {}
            self.assertTrue(result["ok"], result["output"])

    def test_missing_pod_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(Path(tmp))
            result = validate_with_generator(
                config, "[Container]\nImage=nginx\nPod=app.pod\n", "web.container")
            self.assertIsNotNone(result)
            result = result or {}
            self.assertFalse(result["ok"])
            self.assertIn("web.container", result["output"])


class ServiceValidationTests(unittest.TestCase):
    """A failed generator blocks only when it complains about this file."""

    def _validate(self, root: Path, fail: str = ""):
        service = Service(fake_quadlet_config(root, fail=fail))
        return service.validate("web.container", "[Container]\nImage=nginx\nPod=app.pod\n")

    def test_named_complaint_blocks_the_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._validate(Path(tmp))  # the pod file is absent
            self.assertFalse(result["ok"])
            self.assertIn("pod app.pod not found", result["errors"][0])

    def test_complaint_about_another_file_only_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.pod").write_text("[Pod]\nPodName=app\n", encoding="utf-8")
            result = self._validate(root, fail="app.pod")
            self.assertTrue(result["ok"], result)
            self.assertTrue(any("could not validate" in w for w in result["warnings"]), result)


if __name__ == "__main__":
    unittest.main()
