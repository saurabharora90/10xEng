"""Repeatable, user-scoped Mac worker installation and launchd lifecycle."""

import argparse
import hashlib
import io
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

import httpx

from mobile_dev import (
    device_credentials,
    device_enrollment,
    git_access,
    private_files,
    readiness,
    render_admission,
    repository_config,
    repository_setup,
    setup_protocol,
    skills,
    storage,
    worker_credentials,
    worker_instances,
)
from mobile_dev.coordinator_client import CoordinatorClient

SOURCE = Path(__file__).parents[1]
APPLICATIONS_XCODE = Path("/Applications/Xcode.app")
BUNDLED_SKILLS = (
    ".agents/skills/build-and-audit/SKILL.md",
    ".agents/skills/xcodebuildmcp-cli/SKILL.md",
)
PACKAGE_PATHS = (
    *BUNDLED_SKILLS,
    "mobile_dev",
    "native/package.json",
    "native/package-lock.json",
    "native/stream.cjs",
    "native/audio.cjs",
    "native/audio_capture.swift",
    "native/build-audio.sh",
    "native/readiness.cjs",
    "native/permission-check.swift",
    "native/permission-info.plist",
    "native/readiness-app.swift",
    "native/readiness-app-info.plist",
    "bootstrap-tools/package.json",
    "bootstrap-tools/package-lock.json",
    "pyproject.toml",
    "uv.lock",
    "bootstrap-manifest.json",
    "bootstrap-defaults.example.json",
    "bootstrap-mac.sh",
    "repository-config.json",
    "worker-profile.example.json",
)
PROFILE_KEYS = {
    "worker",
    "server",
    "developer_dir",
    "xcode_version",
    "runtime",
    "simulator_version",
    "device_type",
    "source_ref",
    "max_active_sessions",
    "repository_setup",
    "repository_environment",
    "build_and_audit_skill",
    "skills_directory",
    "required_skills",
    "worker_token_file",
    "render_admission",
    "readiness",
    *storage.DEFAULTS,
}


def load_profile(path, root):
    return validate_profile(json.loads(path.read_text()), root)


def validate_profile(profile, root):
    if not isinstance(profile, dict) or set(profile) - PROFILE_KEYS:
        raise RuntimeError("Unknown bootstrap profile settings")
    for key in (
        "worker",
        "server",
    ):
        if not isinstance(profile.get(key), str) or not profile[key]:
            raise RuntimeError(f"Profile requires {key}")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", profile["worker"]):
        raise RuntimeError("Invalid worker identity")
    admission = profile.get("render_admission")
    if not isinstance(admission, dict):
        raise RuntimeError("Profile requires shared-Mac rendering admission")
    try:
        render_admission.Policy(**admission)
    except (TypeError, ValueError):
        raise RuntimeError("Invalid shared-Mac rendering admission") from None
    profile["server"] = git_access.validate_server(profile["server"])
    credential = profile.setdefault("worker_token_file", "~/.config/mobile-dev/{worker}.token")
    if not isinstance(credential, str):
        raise RuntimeError("Configure a worker credential file")
    profile["worker_token_file"] = str(
        Path(
            credential.replace("{root}", str(root)).replace("{worker}", profile["worker"])
        ).expanduser()
    )
    if not Path(profile["worker_token_file"]).is_absolute():
        raise RuntimeError("Worker credential path must be absolute")
    for key in ("developer_dir", "xcode_version", "runtime", "simulator_version", "device_type"):
        profile.setdefault(key, "auto")
        if not isinstance(profile[key], str) or not profile[key]:
            raise RuntimeError(f"Invalid {key}")
    for key in ("xcode_version", "simulator_version"):
        if profile[key] != "auto" and not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", profile[key]):
            raise RuntimeError(f"Invalid {key}")
    if profile["runtime"] != "auto" and not re.fullmatch(
        r"com\.apple\.CoreSimulator\.SimRuntime\.iOS-[0-9-]+", profile["runtime"]
    ):
        raise RuntimeError("Invalid simulator runtime identifier")
    if profile["device_type"] != "auto" and not re.fullmatch(
        r"com\.apple\.CoreSimulator\.SimDeviceType\.[A-Za-z0-9-]+", profile["device_type"]
    ):
        raise RuntimeError("Invalid simulator device type")
    repository = repository_config.load()
    profile.setdefault("source_ref", repository.tracking_ref)
    directory = profile.get("skills_directory")
    if directory is not None:
        if not isinstance(directory, str):
            raise RuntimeError("Invalid skills directory")
        directory = directory.replace("{root}", str(root))
    profile["skills_directory"] = str(skills.directory_path(directory))
    profile["required_skills"] = skills.required_names(profile.get("required_skills"))
    skill = profile.setdefault(
        "build_and_audit_skill",
        str(Path(profile["skills_directory"]) / "build-and-audit/SKILL.md"),
    )
    if not isinstance(skill, str) or not skill or any(c in skill for c in "\n\r\x00"):
        raise RuntimeError("Invalid build-and-audit skill path")
    profile["build_and_audit_skill"] = str(skills.skill_path(skill.replace("{root}", str(root))))
    if profile["source_ref"] != repository.tracking_ref:
        raise RuntimeError(
            "Managed bootstrap source_ref must match the configured repository base branch"
        )
    profile.setdefault("max_active_sessions", 1)
    if (
        type(profile["max_active_sessions"]) is not int
        or not 1 <= profile["max_active_sessions"] <= 8
    ):
        raise RuntimeError("Active session capacity must be an integer from 1 to 8")
    for key, default in storage.DEFAULTS.items():
        profile.setdefault(key, default)
    storage.Policy(**{key: profile[key] for key in storage.DEFAULTS})
    if profile["developer_dir"] != "auto":
        profile["developer_dir"] = str(
            Path(profile["developer_dir"].replace("{root}", str(root))).expanduser().resolve()
        )
    profile["repository_setup"] = repository_setup.files(profile.get("repository_setup"))
    profile["repository_environment"] = repository_setup.environment(
        profile.get("repository_environment"), root
    )
    if "readiness" in profile:
        profile["readiness"] = readiness.configuration(profile["readiness"])
    return profile


def package_files(source):
    paths = (
        (*PACKAGE_PATHS, "bootstrap-defaults.json")
        if (source / "bootstrap-defaults.json").is_file()
        else PACKAGE_PATHS
    )
    for name in paths:
        path = source / name
        if not path.exists() or path.is_symlink():
            raise RuntimeError(f"Incomplete worker package: {name}")
        files = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in files:
            if "__pycache__" in item.parts or item.suffix == ".pyc":
                continue
            if item.is_symlink():
                raise RuntimeError("Worker package cannot contain source symlinks")
            if item.is_file():
                if name == "mobile_dev" and item.suffix not in (
                    ".py",
                    ".sql",
                    ".md",
                    ".html",
                    ".css",
                    ".js",
                ):
                    raise RuntimeError("Worker module contains an unsupported package file")
                yield item


def make_package(source, output, *, defaults=None, repository=None):
    files = list(package_files(source))
    settings = load_defaults(defaults) if defaults is not None else None
    config = repository_config.load(repository) if repository is not None else None
    with tarfile.open(output, "w:gz") as bundle:
        for path in files:
            if settings is not None and path.name == "bootstrap-defaults.json":
                continue
            if config is not None and path == source / "repository-config.json":
                continue
            bundle.add(path, arcname=str(path.relative_to(source)), recursive=False)
        if config is not None:
            payload = json.dumps(vars(config), indent=2).encode()
            entry = tarfile.TarInfo("repository-config.json")
            entry.size, entry.mode = len(payload), 0o600
            bundle.addfile(entry, io.BytesIO(payload))
        if settings is not None:
            payload = json.dumps(settings, indent=2).encode()
            entry = tarfile.TarInfo("bootstrap-defaults.json")
            entry.size, entry.mode = len(payload), 0o600
            bundle.addfile(entry, io.BytesIO(payload))
    return hashlib.sha256(output.read_bytes()).hexdigest()


def load_defaults(path):
    settings = json.loads(path.read_text())
    if not isinstance(settings, dict) or set(settings) - {"server", "profile"}:
        raise RuntimeError("Bootstrap defaults require server and optional profile")
    settings["server"] = git_access.validate_server(settings.get("server", ""))
    profile = settings.get("profile", {})
    if (
        not isinstance(profile, dict)
        or set(profile) - PROFILE_KEYS
        or "worker_token_file" in profile
    ):
        raise RuntimeError("Bootstrap defaults contain unsupported settings or credential paths")
    settings["profile"] = profile
    if "readiness" in profile:
        readiness.configuration(profile["readiness"])
    return settings


def release_id(source, profile):
    digest = hashlib.sha256(json.dumps(profile, sort_keys=True).encode())
    for path in package_files(source):
        name = str(path.relative_to(source)).encode()
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()[:24]


def tool_directory(root, manifest, name):
    pin = manifest[name]
    arch = manifest["architecture"]
    checksum = pin["targets"][arch]["sha256"][:12]
    return root / f"tools/{name}-{pin['version']}-{arch}-{checksum}"


def runtime_environment(root, release, profile, uv, manifest, *, shell_path=None):
    paths = [
        release,
        tool_directory(root, manifest, "node") / "bin",
        release / "bootstrap-tools/node_modules/.bin",
        release / "tools/axe",
        tool_directory(root, manifest, "gcloud") / "bin",
        Path(uv).parent,
    ]
    environment = {
        "HOME": str(Path.home()),
        "PATH": os.pathsep.join(map(str, paths))
        + os.pathsep
        + (shell_path or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": "en_US.UTF-8",
        "DEVELOPER_DIR": profile["developer_dir"],
        "UV_CACHE_DIR": str(root / "caches/uv"),
        "UV_PYTHON_INSTALL_DIR": str(root / "tools/python"),
        "UV_PROJECT_ENVIRONMENT": str(release / ".venv"),
        "CLOUDSDK_CONFIG": str(root / "state/gcloud"),
        "CLOUDSDK_PYTHON": str(release / ".venv/bin/python"),
        "CLOUDSDK_CORE_DISABLE_USAGE_REPORTING": "true",
        "DISABLE_AUTOUPDATER": "1",
        "XCODEBUILDMCP_AXE_PATH": str(release / "tools/axe/axe"),
        "npm_config_cache": str(root / "caches/npm"),
        "npm_config_userconfig": str(root / "empty-npmrc"),
        "npm_config_globalconfig": str(root / "empty-global-npmrc"),
    }
    environment.update(
        {
            "MOBILE_DEV_WORKER_TOKEN_FILE": profile["worker_token_file"],
            "MOBILE_DEV_WORKER_NAME": profile["worker"],
            "MOBILE_DEV_COORDINATOR_URL": profile["server"],
        }
    )
    environment.update(render_admission.Policy(**profile["render_admission"]).environment())
    repository_environment = repository_setup.environment(
        profile.get("repository_environment"), root, reserved=environment
    )
    environment.update(repository_environment)
    environment["MOBILE_DEV_REPOSITORY_ENVIRONMENT"] = json.dumps(repository_environment)
    environment["MOBILE_DEV_REPOSITORY_SETUP"] = json.dumps(profile.get("repository_setup", []))
    return environment


def registered_identity(payload, worker):
    return (
        isinstance(payload, dict)
        and set(payload) == {"worker", "registered", "dispatch_configured"}
        and payload["worker"] == worker
        and payload["registered"] is True
        and type(payload["dispatch_configured"]) is bool
    )


class Bootstrap:
    def __init__(self, root, uv, *, source=SOURCE):
        if root.is_symlink() or root.resolve() in (Path.home().resolve(), Path("/")):
            raise RuntimeError("Choose a dedicated, nonsymlink installation root")
        self.root, self.uv, self.source = root.resolve(), uv.resolve(), source.resolve()
        private_files.private_directory(self.root)
        marker = self.root / ".mobile-dev-bootstrap"
        if not marker.exists() or private_files.read_private(marker) != "mobile-dev-bootstrap-v1":
            raise RuntimeError("Use bootstrap-mac.sh to initialize a dedicated installation root")
        self.manifest = json.loads((source / "bootstrap-manifest.json").read_text())
        self.arch = platform.machine()
        if (
            subprocess.run(
                ["/usr/sbin/sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True
            ).stdout.strip()
            == "1"
        ):
            self.arch = "arm64"
        if self.arch not in ("arm64", "x86_64"):
            raise RuntimeError("Unsupported Mac architecture")
        self.manifest["architecture"] = self.arch
        for name in (
            "state",
            "state/gcloud",
            "logs",
            "releases",
            "tools",
            "caches/downloads",
        ):
            private_files.private_directory(self.root / name)
        for name in ("empty-npmrc", "empty-global-npmrc"):
            empty = self.root / name
            if not empty.exists():
                private_files.save_private(empty, "")

    def run(self, argv, *, env=None, cwd=None, timeout=600):
        result = subprocess.run(
            list(map(str, argv)),
            cwd=cwd,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode:
            raise RuntimeError(
                f"{Path(argv[0]).name} failed: {(result.stdout + result.stderr)[-4000:]}"
            )
        return result.stdout.strip()

    def interactive(self, argv, *, env=None, timeout=7200):
        """Keep password and Apple authentication prompts attached to the user's terminal."""
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Run installation in an interactive Terminal to approve system setup"
            )
        result = subprocess.run(list(map(str, argv)), env=env or self.env, timeout=timeout)
        if result.returncode:
            raise RuntimeError(f"{Path(argv[0]).name} failed; see the Terminal output above")

    def system_tools(self):
        """Install host dependencies through Homebrew without importing personal credentials."""
        environment = {
            "HOME": str(Path.home()),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        }
        brew = shutil.which("brew", path=environment["PATH"])
        if brew is None:
            pin = self.manifest["homebrew_installer"]
            script = self.download(pin["url"], pin["sha256"])
            print("Installing Homebrew; approve administrator access when prompted.", flush=True)
            self.interactive(["/bin/bash", script], env=environment)
            brew = shutil.which("brew", path=environment["PATH"])
            if brew is None:
                raise RuntimeError(
                    "Homebrew installation finished without a usable brew executable"
                )
        for tool, formula in (("gh", "gh"), ("ffmpeg", "ffmpeg")):
            if shutil.which(tool, path=environment["PATH"]) is None:
                print(f"Installing {tool}", flush=True)
                self.interactive([brew, "install", formula], env=environment)
            self.run([tool, "--version" if tool == "gh" else "-version"], env=environment)

    def pairing_profile(self):
        """Resume pairing and persist its device credential before the first network request."""
        path = self.root / "profile.json"
        if path.is_file():
            profile = json.loads(private_files.read_private(path))
            try:
                profile = validate_profile(profile, self.root)
                with httpx.Client(
                    base_url=profile["server"], timeout=30, trust_env=False
                ) as client:
                    setup_protocol.check(client)
                return profile
            except (ValueError, RuntimeError):
                self.setup_stage = "Checking profile"
                self.report_setup_failure(profile)
                raise
        defaults_path = self.source / "bootstrap-defaults.json"
        if not defaults_path.is_file():
            raise RuntimeError(
                "This bundle has no coordinator configuration; rebuild with package --defaults FILE"
            )
        defaults = load_defaults(defaults_path)
        server = defaults["server"]
        with httpx.Client(base_url=server, timeout=30, trust_env=False) as client:
            setup_protocol.check(client)
        token_path = self.root / "state/worker.token"
        if not token_path.exists():
            private_files.save_private(token_path, device_credentials.new_token())
        token = private_files.read_private(token_path)
        with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
            response = client.post(
                server + "/bootstrap/pair",
                json={"token": token, "hostname": platform.node(), "platform": platform.platform()},
            )
            if response.status_code == 429:
                delay = response.headers.get("Retry-After", "")
                wait = f"{delay} seconds" if delay.isdigit() else "the coordinator's cooldown"
                raise RuntimeError(
                    f"New pairing requests are rate limited; wait {wait} and rerun the same install command"
                )
            if response.status_code != 200:
                raise RuntimeError("Pairing failed; rerun the same install command")
            pending = response.json()
            code, expires = pending["code"], pending["expires"]
            print(
                f"Pairing code: {code}\nOpen {server}/admin and approve this Mac in Workers.",
                flush=True,
            )
            while True:
                response = client.post(server + "/bootstrap/pair/status", json={"token": token})
                if response.status_code != 200:
                    raise RuntimeError("Pairing status unavailable; rerun the same install command")
                result = response.json()
                if result["status"] == "approved":
                    profile = defaults["profile"] | result.get("profile", {})
                    profile.update(
                        worker=result["worker"], server=server, worker_token_file=str(token_path)
                    )
                    try:
                        normalized = validate_profile(profile, self.root)
                    except (ValueError, RuntimeError):
                        self.setup_stage = "Checking profile"
                        self.report_setup_failure(profile)
                        raise
                    private_files.save_private(path, json.dumps(normalized))
                    return normalized
                if result["status"] == "expired" or time.time() >= expires:
                    break
                time.sleep(3)
        raise RuntimeError("Pairing expired; rerun install to request a new pairing code")

    def progress(self, stage, status="running", detail=""):
        self.setup_stage = stage
        print(f"{stage}: {detail or status}", flush=True)
        if not getattr(self, "complete_setup", False):
            return
        body = {
            "worker": self.profile["worker"],
            "stage": stage,
            "status": status,
            "detail": detail,
        }
        if status == "ready":
            identity = json.loads(private_files.read_private(self.root / "state/identity.json"))
            body.update({key: identity[key] for key in ("installation", "run")})
        self.client.request("/worker/setup", body=body)

    def download(self, url, expected):
        if not url.startswith("https://") or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise RuntimeError("Tool download needs HTTPS and a pinned SHA-256")
        destination = self.root / "caches/downloads" / expected
        if (
            destination.exists()
            and hashlib.sha256(destination.read_bytes()).hexdigest() == expected
        ):
            return destination
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            staging = Path(temporary.name)
            try:
                digest = hashlib.sha256()
                with httpx.stream(
                    "GET", url, follow_redirects=True, timeout=120, trust_env=False
                ) as response:
                    response.raise_for_status()
                    if response.url.scheme != "https":
                        raise RuntimeError("Tool download redirected outside HTTPS")
                    for block in response.iter_bytes():
                        temporary.write(block)
                        digest.update(block)
                temporary.flush()
                if digest.hexdigest() != expected:
                    raise RuntimeError("Tool download checksum mismatch")
                staging.replace(destination)
            finally:
                staging.unlink(missing_ok=True)
        return destination

    def archive(self, archive, destination, *, flatten):
        if destination.is_symlink():
            raise RuntimeError("Managed tool destinations cannot be symlinks")
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            stage = Path(directory)
            with tarfile.open(archive, "r:gz") as bundle:
                bundle.extractall(stage, filter="data")
            contents = list(stage.iterdir())
            payload = (
                contents[0] if flatten and len(contents) == 1 and contents[0].is_dir() else stage
            )
            previous = destination.with_name(destination.name + ".previous-" + uuid.uuid4().hex)
            if destination.exists():
                destination.rename(previous)
            try:
                payload.rename(destination)
            except BaseException:
                if previous.exists():
                    previous.rename(destination)
                raise
            finally:
                if previous.exists():
                    shutil.rmtree(previous)

    def install_tools(self, *, repair=False):
        for name in ("node", "gcloud"):
            pin = self.manifest[name]
            target = tool_directory(self.root, self.manifest, name)
            asset = pin["targets"][self.arch]
            url = (
                f"https://nodejs.org/dist/v{pin['version']}/{asset['asset']}"
                if name == "node"
                else f"https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/{asset['asset']}"
            )
            if repair or not (target / f"bin/{name}").is_file():
                self.archive(self.download(url, asset["sha256"]), target, flatten=True)
        node = tool_directory(self.root, self.manifest, "node") / "bin/node"
        if self.run([node, "--version"]) != "v" + self.manifest["node"]["version"]:
            raise RuntimeError("Node version differs from the bootstrap pin; rerun --repair-tools")
        self.run(
            [
                self.uv,
                "sync",
                "--frozen",
                "--no-dev",
                "--project",
                self.release,
                "--python",
                self.manifest["python"],
            ],
            timeout=900,
        )
        for directory, scripts in (("bootstrap-tools", True), ("native", False)):
            command = ["npm", "ci", "--prefix", self.release / directory, "--no-audit", "--no-fund"]
            if not scripts:
                command.append("--ignore-scripts")
            self.run(command, timeout=900)
        self.run(["bash", self.release / "native/build-audio.sh"], timeout=300)
        axe = self.manifest["axe"]
        self.archive(
            self.download(axe["url"], axe["sha256"]), self.release / "tools/axe", flatten=False
        )
        self.verify_tools()

    def verify_tools(self):
        self.run(["gh", "--version"], env=self.env)
        self.run(["ffmpeg", "-version"], env=self.env)
        node = tool_directory(self.root, self.manifest, "node") / "bin/node"
        if self.run([node, "--version"]) != "v" + self.manifest["node"]["version"]:
            raise RuntimeError("Node version differs from the bootstrap pin")
        python = self.release / ".venv/bin/python"
        if self.run([python, "--version"]) != "Python " + self.manifest["python"]:
            raise RuntimeError("Python version differs from the bootstrap pin")
        native = self.release / "native/node_modules/serve-sim/dist/native/serve-sim-native.node"
        if not native.is_file():
            raise RuntimeError("Native simulator dependencies are missing; rerun --repair-tools")
        audio = self.release / "native/.build/audio-capture"
        if not audio.is_file() or self.run([audio, "--version"]) != "mobile-dev-audio 1":
            raise RuntimeError("Native audio capture is missing; rerun --repair-tools")
        if (
            getattr(self, "complete_setup", False)
            and not (self.release / "native/.build/permission-check.dylib").is_file()
        ):
            raise RuntimeError("Native permission helper is missing; rerun --repair-tools")
        self.run(
            [
                node,
                "-e",
                "const m = require(process.argv[1]); "
                "if (typeof m.SimCapture !== 'function' || typeof m.SimHID !== 'function') "
                "throw new Error('Native capture/HID exports are missing');",
                native,
            ]
        )
        axe = self.manifest["axe"]
        for command, expected in (
            ("claude", self.manifest["claude"]),
            ("xcodebuildmcp", self.manifest["xcodebuildmcp"]),
            ("axe", axe["version"]),
        ):
            if expected not in self.run([command, "--version"]):
                raise RuntimeError(f"{command} version differs from the bootstrap pin")
        cloud = json.loads(self.run(["gcloud", "version", "--format=json"]))
        if cloud.get("Google Cloud SDK") != self.manifest["gcloud"]["version"]:
            raise RuntimeError("Cloud SDK version differs from the bootstrap pin")

    def prepare_repository(self):
        inputs = repository_setup.files(self.profile.get("repository_setup"))
        if not inputs:
            return
        repo = self.root / "repository"
        revision = self.run(
            ["git", "-C", repo, "rev-parse", "--verify", self.profile["source_ref"] + "^{commit}"]
        )
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            source = Path(directory)
            repository_setup.materialize(repo, revision, inputs, source, self.env)
            helper = source / inputs[0]
            if not os.access(helper, os.X_OK):
                raise RuntimeError("The first repository setup input must be executable")
            with repository_setup.artifact_environment(self.env) as environment:
                repository_setup.execute(helper, source, environment)

    def resolve_xcode(self, profile, *, discover=False):
        profile = dict(profile)
        self.env = {
            "HOME": str(Path.home()),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        }
        candidates = [profile["developer_dir"]]
        if discover or profile["developer_dir"] == "auto":
            try:
                candidates.append(self.run(["/usr/bin/xcode-select", "-p"]))
            except RuntimeError:
                pass  # A saved or standard installation does not require a global selection.
            candidates.append(str(APPLICATIONS_XCODE / "Contents/Developer"))
        for candidate in candidates:
            if candidate == "auto":
                continue
            developer = Path(candidate).resolve()
            app = developer.parent.parent
            info_path = app / "Contents/Info.plist"
            if not developer.is_dir() or not info_path.is_file():
                continue
            info = plistlib.loads(info_path.read_bytes())
            if info.get("CFBundleIdentifier") == "com.apple.dt.Xcode":
                break
        else:
            raise RuntimeError(
                "Install Xcode in /Applications/Xcode.app and open it to complete setup, "
                "or configure its developer_dir; then rerun install"
            )
        profile["developer_dir"] = str(developer)
        if profile["xcode_version"] == "auto":
            profile["xcode_version"] = info["CFBundleShortVersionString"]
        self.profile = profile
        self.env["DEVELOPER_DIR"] = str(developer)
        self.verify_xcode(app)
        if profile["simulator_version"] == "auto":
            matches = json.loads(
                self.run(["xcrun", "simctl", "runtime", "match", "list", "--json"])
            )
            ios = [
                item
                for item in matches.values()
                if item.get("platform") == "com.apple.platform.iphoneos"
            ]
            if len(ios) != 1:
                raise RuntimeError("Selected Xcode must provide one iOS SDK runtime recommendation")
            profile["simulator_version"] = ios[0]["sdkVersion"]
            if discover and int(profile["simulator_version"].split(".")[0]) < 26:
                raise RuntimeError(
                    "Select an Xcode with iOS 26 or newer support for worker readiness"
                )
        if profile["runtime"] == "auto":
            profile["runtime"] = "com.apple.CoreSimulator.SimRuntime.iOS-" + profile[
                "simulator_version"
            ].replace(".", "-")
        if profile["device_type"] == "auto":
            devices = json.loads(self.run(["xcrun", "simctl", "list", "devicetypes", "--json"]))[
                "devicetypes"
            ]
            version = tuple(map(int, (profile["simulator_version"] + ".0.0").split(".")[:3]))
            encoded = (version[0] << 16) | (version[1] << 8) | version[2]
            compatible = [
                item
                for item in devices
                if item.get("productFamily") == "iPhone"
                and item.get("minRuntimeVersion", 0) <= encoded <= item.get("maxRuntimeVersion", 0)
            ]
            if not compatible:
                raise RuntimeError(
                    "Selected Xcode has no iPhone device type compatible with its iOS runtime"
                )
            compatible.sort(
                key=lambda item: (-item.get("minRuntimeVersion", 0), item["identifier"])
            )
            profile["device_type"] = compatible[0]["identifier"]
        return validate_profile(profile, self.root)

    def xcode(self):
        developer = Path(self.profile["developer_dir"])
        app = developer.parent.parent
        if not developer.exists():
            raise RuntimeError("Install and select Xcode before running the installer")
        self.verify_xcode(app)
        self.xcode_components()

    def verify_xcode(self, app):
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        if info.get("CFBundleIdentifier") != "com.apple.dt.Xcode":
            raise RuntimeError("Developer directory does not identify Xcode")
        minimum = info.get("LSMinimumSystemVersion", "0")
        system = platform.mac_ver()[0]

        def parts(value):
            return tuple((list(map(int, value.split("."))) + [0, 0])[:3])

        if parts(system) < parts(minimum):
            raise RuntimeError(f"This Xcode requires macOS {minimum}; current macOS is {system}")
        self.run(["/usr/sbin/spctl", "--assess", "--type", "execute", app], timeout=600)
        signature = subprocess.run(
            ["/usr/bin/codesign", "-dv", "--verbose=4", str(app)],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
        )
        if signature.returncode or "TeamIdentifier=59GAB85EFG" not in signature.stderr:
            raise RuntimeError("Xcode signing identity does not match Apple's Xcode team")
        version = self.run(["xcodebuild", "-version"])
        if version.splitlines()[0] != "Xcode " + self.profile["xcode_version"]:
            raise RuntimeError("Installed Xcode does not match the explicit bootstrap profile")
        try:
            self.run(["xcodebuild", "-checkFirstLaunchStatus"])
        except RuntimeError:
            raise RuntimeError(
                "Open the selected Xcode and complete its license and first-launch setup, then rerun install"
            ) from None

    def xcode_components(self):
        runtimes = json.loads(self.run(["xcrun", "simctl", "list", "runtimes", "--json"]))
        if not any(
            r["identifier"] == self.profile["runtime"] and r.get("isAvailable")
            for r in runtimes["runtimes"]
        ):
            self.run(
                [
                    "xcodebuild",
                    "-downloadPlatform",
                    "iOS",
                    "-buildVersion",
                    self.profile["simulator_version"],
                    "-architectureVariant",
                    "arm64" if self.arch == "arm64" else "universal",
                ],
                timeout=3600,
            )
            runtimes = json.loads(self.run(["xcrun", "simctl", "list", "runtimes", "--json"]))
            if not any(
                r["identifier"] == self.profile["runtime"] and r.get("isAvailable")
                for r in runtimes["runtimes"]
            ):
                raise RuntimeError("Requested simulator runtime is unavailable after download")
        try:
            self.run(["xcrun", "metal", "--version"])
        except RuntimeError:
            self.run(["xcodebuild", "-downloadComponent", "MetalToolchain"], timeout=1800)
            self.run(["xcrun", "metal", "--version"])

    def label(self):
        # Retain this installation's existing label across project renames. Its
        # paired log-retention agent uses the same label, preventing duplicates.
        arguments = [
            str(self.root / "current/.venv/bin/python"),
            "-m",
            "mobile_dev.installed_worker",
            "--root",
            str(self.root),
        ]
        labels = []
        for path in (Path.home() / "Library/LaunchAgents").glob("*.plist"):
            try:
                if path.is_symlink() or path.stat().st_uid != os.getuid():
                    continue
                record = plistlib.loads(path.read_bytes())
                if (
                    isinstance(record, dict)
                    and record.get("ProgramArguments") == arguments
                    and record.get("Label") == path.stem
                    and re.fullmatch(r"[A-Za-z0-9_.-]+", path.stem)
                ):
                    labels.append(path.stem)
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
        if len(labels) > 1:
            raise RuntimeError(
                "Multiple LaunchAgents belong to this installation; stop and repair them"
            )
        return labels[0] if labels else "dev.tenxeng.10xEng." + self.profile["worker"]

    def service(self):
        return f"gui/{os.getuid()}/{self.label()}"

    def service_loaded(self):
        result = subprocess.run(
            ["launchctl", "print", self.service()], capture_output=True, text=True
        )
        if result.returncode:
            return False
        expected = str(self.root / "current/.venv/bin/python")
        match = re.search(r"^\s*program = (.+)$", result.stdout, re.MULTILINE)
        if not match or match[1] != expected:
            raise RuntimeError("LaunchAgent label is owned by a different installation")
        return True

    def worker_status(self):
        result = self.client.request(
            "/worker/status?worker=" + self.profile["worker"],
        )
        if type(result.get("reserved_sessions")) is not int or result["reserved_sessions"] < 0:
            raise RuntimeError("Update the coordinator before using the capacity-aware installer")
        if "instance" not in result:
            raise RuntimeError("Update the coordinator before using process-aware startup")
        return result

    def matches_instance(self, status):
        """Another process's heartbeat must never make this installation healthy."""
        try:
            identity = json.loads(private_files.read_private(self.root / "state/identity.json"))
        except (OSError, ValueError, RuntimeError):
            return False
        lease = status.get("instance")
        return (
            isinstance(identity, dict)
            and isinstance(lease, dict)
            and lease.get("active") is True
            and status.get("worker") == self.profile["worker"]
            and all(
                isinstance(identity.get(key), str)
                and re.fullmatch(r"[a-f0-9]{32}", identity[key])
                and lease.get(key) == identity[key]
                for key in ("installation", "run")
            )
        )

    def maintenance(self):
        status = self.worker_status()
        if not status["draining"] or status["active_jobs"]:
            raise RuntimeError(
                "Drain this worker in the dashboard and let current jobs finish before maintenance"
            )
        if self.service_loaded():
            self.stop()
        else:
            deadline = time.monotonic() + worker_instances.TTL + 5
            while (
                status["online"] or (status.get("instance") or {}).get("active")
            ) and time.monotonic() < deadline:
                time.sleep(1)
                status = self.worker_status()
            if status["online"] or (status.get("instance") or {}).get("active"):
                raise RuntimeError(
                    "Stop the existing unmanaged worker before installing this identity"
                )

    def stop(self):
        if self.service_loaded():
            self.run(["launchctl", "bootout", self.service()])
            deadline = time.monotonic() + 30
            while self.service_loaded():
                if time.monotonic() >= deadline:
                    raise RuntimeError("LaunchAgent is still stopping")
                time.sleep(0.5)

    def start(self):
        self.current()
        self.verify_tools()
        self.configure_log_cleanup()
        skills.discover(
            self.profile.get("skills_directory"),
            self.profile["build_and_audit_skill"],
            required_skills=self.profile.get("required_skills"),
        )
        if self.service_loaded():
            status = self.worker_status()
            if status["online"] and self.matches_instance(status):
                return status
            if status["online"]:
                raise RuntimeError("Coordinator heartbeat belongs to another worker process")
            raise RuntimeError(
                "LaunchAgent is loaded but its worker is offline; inspect logs/worker.log"
            )
        status = self.worker_status()
        deadline = time.monotonic() + worker_instances.TTL + 5
        while (
            (status["online"] or (status.get("instance") or {}).get("active"))
            and not status["active_jobs"]
            and time.monotonic() < deadline
        ):
            time.sleep(1)
            status = self.worker_status()
        if (
            status["active_jobs"]
            or status["online"]
            or (status.get("instance") or {}).get("active")
        ):
            raise RuntimeError(
                "Another worker instance may still be running; stop it before starting"
            )
        plist = Path.home() / "Library/LaunchAgents" / (self.label() + ".plist")
        plist.parent.mkdir(parents=True, exist_ok=True)
        arguments = [
            str(self.root / "current/.venv/bin/python"),
            "-m",
            "mobile_dev.installed_worker",
            "--root",
            str(self.root),
        ]
        if plist.is_symlink() or plist.parent.stat().st_uid != os.getuid():
            raise RuntimeError("LaunchAgent must be an owned regular file")
        if plist.exists():
            old = plistlib.loads(plist.read_bytes())
            if old.get("ProgramArguments") != arguments:
                raise RuntimeError("Refusing to overwrite another installation's LaunchAgent")
        data = {
            "Label": self.label(),
            "ProgramArguments": arguments,
            "WorkingDirectory": str(self.root / "current"),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "ProcessType": "Interactive",
            "LimitLoadToSessionType": "Aqua",
            "ExitTimeOut": 30,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        }
        with tempfile.NamedTemporaryFile(dir=plist.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                output.write(plistlib.dumps(data))
                output.flush()
                temporary.replace(plist)
            finally:
                temporary.unlink(missing_ok=True)
        try:
            self.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", plist])
            deadline = time.monotonic() + 180
            baseline = status["seen"]
            while time.monotonic() < deadline:
                status = self.worker_status()
                if (
                    self.service_loaded()
                    and status["seen"] > baseline
                    and self.matches_instance(status)
                ):
                    return status
                time.sleep(1)
            raise RuntimeError("Worker failed its startup heartbeat check; inspect logs/worker.log")
        except BaseException:
            self.stop()
            raise

    def configure(self, profile):
        self.profile = profile
        self.content_id = hashlib.sha256(
            (release_id(self.source, profile) + self.arch).encode()
        ).hexdigest()[:24]
        self.release = self.root / "releases" / self.content_id
        self.env = runtime_environment(self.root, self.release, profile, self.uv, self.manifest)
        self.client = CoordinatorClient(
            profile["server"],
            auth=worker_credentials.DeviceToken(profile["worker_token_file"]),
        )

    def configure_log_cleanup(self):
        """Install the daily policy with bounded runtime output."""
        label = self.label() + ".log-retention"
        service = f"gui/{os.getuid()}/{label}"
        python = str(self.root / "current/.venv/bin/python")
        arguments = [
            python,
            "-m",
            "mobile_dev.job_logs",
            "--state",
            str(self.root / "state"),
            "--log-directory",
            str(self.root / "logs"),
        ]
        plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
        plist.parent.mkdir(parents=True, exist_ok=True)
        if plist.is_symlink() or plist.parent.stat().st_uid != os.getuid():
            raise RuntimeError("Log cleanup LaunchAgent must be an owned regular file")
        if plist.exists():
            old = plistlib.loads(private_files.read_private(plist).encode())
            if old.get("ProgramArguments") != arguments:
                raise RuntimeError("Refusing to overwrite another installation's log cleanup")
        loaded = subprocess.run(["launchctl", "print", service], capture_output=True, text=True)
        if loaded.returncode == 0:
            match = re.search(r"^\s*program = (.+)$", loaded.stdout, re.MULTILINE)
            if not match or match[1] != python:
                raise RuntimeError("Log cleanup label belongs to a different installation")
            self.run(["launchctl", "bootout", service])
        data = {
            "Label": label,
            "ProgramArguments": arguments,
            "WorkingDirectory": str(self.root / "current"),
            "RunAtLoad": True,
            "StartInterval": 86400,
            "ProcessType": "Background",
            "LimitLoadToSessionType": "Aqua",
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        }
        with tempfile.NamedTemporaryFile(dir=plist.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                output.write(plistlib.dumps(data))
                output.flush()
                temporary.replace(plist)
            finally:
                temporary.unlink(missing_ok=True)
        self.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", plist])

    def current(self):
        link = self.root / "current"
        release = link.resolve(strict=True)
        if not link.is_symlink() or release.parent != self.root / "releases":
            raise RuntimeError("Current release is outside this installation")
        record = json.loads(private_files.read_private(release / "installation.json"))
        self.manifest = record["manifest"]
        self.uv = Path(record["uv"])
        self.configure(record["profile"])
        self.release = release
        self.env = runtime_environment(self.root, release, self.profile, self.uv, self.manifest)
        return record

    def activate(self, release):
        if (
            release.parent != self.root / "releases"
            or not (release / "installation.json").is_file()
        ):
            raise RuntimeError("Release is not complete")
        current = self.root / "current"
        if current.exists() and not current.is_symlink():
            raise RuntimeError("Refusing to replace an unrelated current file")
        temporary = self.root / "current.new"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(release)
        temporary.replace(self.root / "current")

    def install(
        self,
        profile,
        *,
        no_start=False,
        repair=False,
        enrollment_file=None,
        complete_setup=False,
    ):
        self.setup_stage = "Checking setup"
        try:
            return self._install(
                profile,
                no_start=no_start,
                repair=repair,
                enrollment_file=enrollment_file,
                complete_setup=complete_setup,
            )
        except BaseException:
            if complete_setup:
                self.report_setup_failure(profile)
            raise

    def report_setup_failure(self, profile):
        """Report against the requested authenticated identity, even before local activation."""
        if not isinstance(profile, dict):
            return
        try:
            client = CoordinatorClient(
                profile["server"],
                auth=worker_credentials.DeviceToken(profile["worker_token_file"]),
            )
            identity = client.request("/worker/identity?worker=" + profile["worker"])
            if not registered_identity(identity, profile["worker"]):
                return
            client.request(
                "/worker/setup",
                body={
                    "worker": profile["worker"],
                    "stage": self.setup_stage,
                    "status": "failed",
                    "detail": "Installation or verification failed; inspect Terminal output",
                },
            )
        except (KeyError, OSError, ValueError, RuntimeError, httpx.HTTPError):
            pass  # Keep the original error when credentials or coordinator access failed.

    def _install(
        self,
        profile,
        *,
        no_start=False,
        repair=False,
        enrollment_file=None,
        complete_setup=False,
    ):
        self.complete_setup = complete_setup
        if complete_setup and int(platform.mac_ver()[0].split(".")[0]) < 26:
            raise RuntimeError("10XEng native audio tools require macOS 26 or newer")
        resolved_xcode = complete_setup or any(
            profile[key] == "auto"
            for key in (
                "developer_dir",
                "xcode_version",
                "runtime",
                "simulator_version",
                "device_type",
            )
        )
        if resolved_xcode:
            self.setup_stage = "Checking installed Xcode"
            profile = self.resolve_xcode(profile, discover=complete_setup)
            self.setup_stage = "Checking setup"
        self.configure(profile)
        bundled_skills = [self.source / path for path in BUNDLED_SKILLS]
        for path in bundled_skills:
            if skills.skill_name(path) != path.parent.name:
                raise ValueError(f"Bundled skill must be named {path.parent.name}")
        skill_installations = skills.installation_plan(
            bundled_skills,
            profile.get("skills_directory"),
            profile["build_and_audit_skill"],
            required_skills=profile.get("required_skills"),
        )
        identity = self.root / "bootstrap-identity.json"
        expected = {"worker": profile["worker"], "server": profile["server"]}
        if identity.exists() and json.loads(private_files.read_private(identity)) != expected:
            raise RuntimeError("Installation belongs to a different worker or coordinator")
        if enrollment_file is not None:
            try:
                current = self.client.request("/worker/identity?worker=" + profile["worker"])
            except (RuntimeError, httpx.HTTPError):
                current = None
            if not registered_identity(current, profile["worker"]):
                device_enrollment.enroll(
                    profile["server"],
                    profile["worker"],
                    enrollment_file,
                    profile["worker_token_file"],
                )
        result = self.client.request("/worker/identity?worker=" + profile["worker"])
        if not registered_identity(result, profile["worker"]):
            raise RuntimeError("Register the worker name before installing")
        if not identity.exists():
            private_files.save_private(identity, json.dumps(expected))
        self.maintenance()
        if complete_setup:
            self.progress("Checking coordinator health")
            dispatch_identity = self.client.request("/worker/identity?worker=" + profile["worker"])
            if not dispatch_identity.get("dispatch_configured"):
                raise RuntimeError("Configure coordinator job dispatch before installing workers")
            health = self.client.request("/health")
            if health != {"ok": True}:
                raise RuntimeError("Coordinator health check failed; repair it before installing")
        previous = (
            (self.root / "current").resolve() if (self.root / "current").is_symlink() else None
        )
        existing = None
        if previous and (previous / "installation.json").is_file() and not repair:
            record = json.loads(private_files.read_private(previous / "installation.json"))
            if record.get("content_id") == self.content_id:
                existing = record
                self.release = previous
        if existing is None:
            candidate = hashlib.sha256((self.content_id + uuid.uuid4().hex).encode()).hexdigest()[
                :24
            ]
            self.release = self.root / "releases" / candidate
        self.env = runtime_environment(self.root, self.release, profile, self.uv, self.manifest)
        admission_attempted = False
        try:
            self.progress("Installing")
            if existing is None:
                self.release.mkdir(parents=True, exist_ok=False, mode=0o700)
                for source in package_files(self.source):
                    target = self.release / source.relative_to(self.source)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                (self.release / "tools").mkdir(exist_ok=True)
            if complete_setup:
                self.progress("Installing host tools")
                self.system_tools()
            self.progress("Checking Xcode, simulator runtime, and Metal tools")
            if resolved_xcode:
                self.xcode_components()
            else:
                self.xcode()
            if existing is None:
                print("Installing pinned worker tools", flush=True)
                self.install_tools(repair=repair)
            else:
                print("Verifying the existing immutable release", flush=True)
                self.verify_tools()
            self.progress("Preparing repository")
            self.run(
                [
                    self.release / ".venv/bin/python",
                    "-m",
                    "mobile_dev.git_access",
                    "--repo",
                    self.root / "repository",
                    "--server",
                    profile["server"],
                ],
                env=self.env,
                cwd=self.release,
                timeout=960,
            )
            self.prepare_repository()
            for skill_data, destination in skill_installations:
                skills.install_bytes(skill_data, destination)
            skills.discover(
                profile.get("skills_directory"),
                profile["build_and_audit_skill"],
                required_skills=profile.get("required_skills"),
            )
            record = {
                "profile": profile,
                "uv": str(self.uv),
                "manifest": self.manifest,
                "release": self.release.name,
                "content_id": self.content_id,
            }
            private_files.save_private(
                self.release / "installation.json", json.dumps(record), replace=True
            )
            self.activate(self.release)
            if no_start:
                self.configure_log_cleanup()
            if not no_start:
                print("Starting managed worker and checking its heartbeat", flush=True)
                self.start()
                if complete_setup:
                    self.progress("Verifying readiness")
                    readiness.verify(self)
            if previous and previous != self.release:
                private_files.save_private(
                    self.root / "previous.json",
                    json.dumps({"release": previous.name}),
                    replace=True,
                )
            if complete_setup:
                private_files.save_private(
                    self.root / "profile.json", json.dumps(profile), replace=True
                )
            if complete_setup and not no_start:
                # Admission is the final effect. An uncertain response must never trigger a
                # release rollback beneath work that may already have been assigned.
                admission_attempted = True
                self.progress(
                    "Ready", "ready", "Worker tools, simulator input, video and audio verified"
                )
            return record
        except BaseException as failure:
            if not admission_attempted and previous and (previous / "installation.json").is_file():
                self.stop()
                self.activate(previous)
                self.current()
                if no_start:
                    self.configure_log_cleanup()
                if not no_start:
                    try:
                        self.start()
                    except Exception as recovery:
                        raise RuntimeError(
                            f"Installation failed ({failure}); previous release could not restart: {recovery}"
                        ) from failure
            raise

    def rollback(self):
        self.current()
        previous = json.loads(private_files.read_private(self.root / "previous.json"))["release"]
        if not re.fullmatch(r"[a-f0-9]{24}", previous):
            raise RuntimeError("Invalid previous release")
        target = self.root / "releases" / previous
        if not (target / "installation.json").is_file():
            raise RuntimeError("Previous release is incomplete")
        original = self.release
        self.maintenance()
        try:
            self.activate(target)
            self.current()
            status = self.start()
            private_files.save_private(
                self.root / "previous.json", json.dumps({"release": original.name}), replace=True
            )
            return status
        except BaseException:
            self.stop()
            self.activate(original)
            self.current()
            self.start()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--uv", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    package = commands.add_parser("package")
    package.add_argument("--output", type=Path, required=True)
    package.add_argument(
        "--repository-config", type=Path, help="Repository identity to embed in the worker bundle"
    )
    package.add_argument(
        "--defaults", type=Path, help="Deployment coordinator and standard profile defaults"
    )
    install = commands.add_parser("install")
    install.add_argument(
        "--config", type=Path, help="Existing private profile; omit for browser pairing"
    )
    install.add_argument(
        "--enrollment-file",
        type=Path,
        help="Private enrollment ticket file for initial setup or a new credential path",
    )
    install.add_argument("--no-start", action="store_true")
    install.add_argument("--repair-tools", action="store_true")
    for command in ("status", "start", "stop", "rollback"):
        commands.add_parser(command)
    args = parser.parse_args()
    if args.command == "package":
        digest = make_package(
            SOURCE, args.output, defaults=args.defaults, repository=args.repository_config
        )
        print(f"Worker package: {args.output}; SHA-256: {digest}")
        return
    if args.root is None or args.uv is None:
        parser.error("Mac lifecycle commands require --root and --uv; use bootstrap-mac.sh")
    if sys.platform != "darwin":
        parser.exit(1, "This installer requires macOS.\n")
    try:
        with private_files.private_lock(args.root):
            bootstrap = Bootstrap(args.root, args.uv)
            if args.command == "install":
                profile = (
                    load_profile(args.config, bootstrap.root)
                    if args.config
                    else bootstrap.pairing_profile()
                )
                result = bootstrap.install(
                    profile,
                    no_start=args.no_start,
                    repair=args.repair_tools,
                    enrollment_file=args.enrollment_file,
                    complete_setup=args.config is None,
                )
                enabled = args.config is None and not args.no_start
                print(
                    f"Worker installed (release {result['release']}). "
                    + (
                        "Ready and accepting tasks."
                        if enabled
                        else "Still paused, not accepting tasks."
                    )
                )
                print(f"Repository: {bootstrap.root / 'repository'}")
                if args.config is not None:
                    print(
                        "Complete any setup needed for your development environment, such as repository tools, commit hooks or dependencies."
                    )
                if args.no_start:
                    start_command = shlex.join(
                        [
                            str(bootstrap.root / "current/bootstrap-mac.sh"),
                            "--root",
                            str(bootstrap.root),
                            "install" if args.config is None else "start",
                        ]
                    )
                    if args.config is None:
                        print(
                            f"Worker is stopped. Complete readiness and enable tasks by running: {start_command}"
                        )
                    else:
                        print(f"Worker is stopped. Start it before enabling tasks: {start_command}")
                print(f"Admin dashboard: {bootstrap.profile['server']}/admin")
                if args.config is not None:
                    print(
                        "Once setup and verification are complete, choose Enable worker next to "
                        f"{bootstrap.profile['worker']}."
                    )
            else:
                bootstrap.current()
                if args.command == "status":
                    print(json.dumps(bootstrap.worker_status(), indent=2))
                elif args.command == "rollback":
                    print(json.dumps(bootstrap.rollback(), indent=2))
                elif args.command == "start":
                    print(json.dumps(bootstrap.start(), indent=2))
                else:
                    bootstrap.stop()
                    print("Managed worker stopped; source, sessions and credentials preserved.")
    except (
        OSError,
        ValueError,
        RuntimeError,
        httpx.HTTPError,
        subprocess.SubprocessError,
    ) as error:
        parser.exit(1, f"Bootstrap failed: {error}\n")


if __name__ == "__main__":
    main()
