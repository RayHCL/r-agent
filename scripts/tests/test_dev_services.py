"""Development launcher ownership, repeatability and startup failure contracts."""

import importlib.util
import io
import json
import os
import shlex
import shutil
import signal
import sys
import tomllib
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values


@pytest.fixture(scope="module")
def launcher():
    path = Path(__file__).resolve().parents[1] / "dev_services.py"
    spec = importlib.util.spec_from_file_location("r_agent_dev_services_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def init_root(tmp_path):
    source = Path(__file__).resolve().parents[2] / "backend"
    root = tmp_path / "项目 with spaces"
    (root / "backend/sandbox").mkdir(parents=True)
    shutil.copyfile(source / ".env.example", root / "backend/.env.example")
    shutil.copyfile(
        source / "sandbox/opensandbox.example.toml",
        root / "backend/sandbox/opensandbox.example.toml",
    )
    return root


def init_values(root):
    env = dotenv_values(root / "backend/.env")
    server = tomllib.loads((root / "backend/data/opensandbox.toml").read_text())
    return env, server


def test_init_creates_private_matching_configuration_without_printing_secrets(
    launcher, init_root, monkeypatch, capsys
):
    monkeypatch.setattr(launcher, "ROOT", init_root)
    assert launcher.main(["init"]) == 0
    env, server = init_values(init_root)
    key = env["R_AGENT_OPENSANDBOX_API_KEY"]
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)
    assert server["server"]["api_key"] == key
    workspace = init_root / "backend/workspace"
    assert env["R_AGENT_WORKSPACE_ROOT"] == str(workspace)
    assert server["storage"]["allowed_host_paths"] == [str(workspace)]
    assert workspace.is_dir()
    for path in (init_root / "backend/.env", init_root / "backend/data/opensandbox.toml"):
        assert path.stat().st_mode & 0o777 == 0o600
    assert key not in capsys.readouterr().out
    assert not (init_root / "backend/data/dev-services/state.json").exists()


def test_init_is_idempotent_and_preserves_custom_settings(launcher, init_root, monkeypatch):
    launcher.initialize_config(init_root)
    env_path = init_root / "backend/.env"
    env_path.write_text(env_path.read_text() + '\nCUSTOM_MODEL_SETTING="keep me"\n')
    paths = [env_path, init_root / "backend/data/opensandbox.toml"]
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
    monkeypatch.setattr(launcher.secrets, "token_hex", lambda *a: pytest.fail("Secret rotation"))
    assert launcher.initialize_config(init_root) == []
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths] == before


def test_init_reuses_env_key_and_custom_relative_workspace(launcher, init_root):
    env_path = init_root / "backend/.env"
    content = (
        'R_AGENT_OPENSANDBOX_API_KEY="existing-test-secret"\n'
        'R_AGENT_WORKSPACE_ROOT="会话 files"\n'
        'OPENAI_API_KEY="preserve-test-credential"\n'
    )
    env_path.write_text(content)
    launcher.initialize_config(init_root)
    assert env_path.read_text() == content
    env, server = init_values(init_root)
    assert server["server"]["api_key"] == env["R_AGENT_OPENSANDBOX_API_KEY"]
    assert server["storage"]["allowed_host_paths"] == [str(init_root / "backend/会话 files")]


def test_init_fills_empty_env_key_without_changing_other_values(launcher, init_root):
    env_path = init_root / "backend/.env"
    env_path.write_text('# retain comment\nR_AGENT_OPENSANDBOX_API_KEY=\nOTHER="untouched"\n')
    launcher.initialize_config(init_root)
    assert env_path.read_text().startswith("# retain comment\n")
    assert dotenv_values(env_path)["OTHER"] == "untouched"
    env, server = init_values(init_root)
    assert env["R_AGENT_OPENSANDBOX_API_KEY"] == server["server"]["api_key"]


def test_init_reuses_existing_server_when_env_is_missing(launcher, init_root):
    launcher.initialize_config(init_root)
    env, server = init_values(init_root)
    path = init_root / "backend/data/opensandbox.toml"
    before = path.read_bytes()
    (init_root / "backend/.env").unlink()
    launcher.initialize_config(init_root)
    new_env, _ = init_values(init_root)
    assert new_env["R_AGENT_OPENSANDBOX_API_KEY"] == env["R_AGENT_OPENSANDBOX_API_KEY"]
    assert new_env["R_AGENT_WORKSPACE_ROOT"] == server["storage"]["allowed_host_paths"][0]
    assert path.read_bytes() == before


@pytest.mark.parametrize("change", ["key", "workspace", "url", "interpolation"])
def test_init_refuses_conflicts_without_overwriting_configuration(launcher, init_root, change):
    launcher.initialize_config(init_root)
    env_path = init_root / "backend/.env"
    env, _ = init_values(init_root)
    replacements = {
        "key": (env["R_AGENT_OPENSANDBOX_API_KEY"], "different-test-key"),
        "workspace": (env["R_AGENT_WORKSPACE_ROOT"], str(init_root / "outside")),
        "url": ("http://127.0.0.1:8080", "https://remote.invalid"),
        "interpolation": (env["R_AGENT_OPENSANDBOX_API_KEY"], "${OTHER_SECRET}"),
    }
    env_path.write_text(env_path.read_text().replace(*replacements[change]))
    server_path = init_root / "backend/data/opensandbox.toml"
    before = (env_path.read_bytes(), server_path.read_bytes())
    with pytest.raises(launcher.LaunchError):
        launcher.initialize_config(init_root)
    assert before == (env_path.read_bytes(), server_path.read_bytes())


def test_init_rejects_config_symlink(launcher, init_root, tmp_path):
    target = tmp_path / "private.env"
    target.write_text("private configuration")
    (init_root / "backend/.env").symlink_to(target)
    with pytest.raises(launcher.LaunchError, match="普通文件"):
        launcher.initialize_config(init_root)
    assert target.read_text() == "private configuration"
    assert not (init_root / "backend/data/opensandbox.toml").exists()


def test_config_publish_does_not_overwrite_concurrent_creation_or_edit(launcher, tmp_path):
    path = tmp_path / "config"
    path.write_text("external change")
    with pytest.raises(FileExistsError):
        launcher.publish_config(path, "generated", None)
    with pytest.raises(launcher.LaunchError, match="配置发生变化"):
        launcher.publish_config(path, "generated", "older value")
    assert path.read_text() == "external change"
    assert list(tmp_path.iterdir()) == [path]


def test_init_recovers_after_partial_publication(launcher, init_root, monkeypatch):
    original = launcher.publish_config

    def interrupted(path, text, previous):
        if path.name == ".env":
            raise OSError("simulated write failure")
        return original(path, text, previous)

    monkeypatch.setattr(launcher, "publish_config", interrupted)
    with pytest.raises(OSError):
        launcher.initialize_config(init_root)
    server_path = init_root / "backend/data/opensandbox.toml"
    key = tomllib.loads(server_path.read_text())["server"]["api_key"]
    monkeypatch.setattr(launcher, "publish_config", original)
    launcher.initialize_config(init_root)
    env, server = init_values(init_root)
    assert env["R_AGENT_OPENSANDBOX_API_KEY"] == server["server"]["api_key"] == key


def record(name="backend", pid=42001, token="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"):
    return {
        "pid": pid,
        "pgid": pid,
        "started": "Tue Oct 27 12:34:56 2026",
        "token": token,
        "name": name,
    }


def identity(launcher, value):
    return {
        "pgid": value["pgid"],
        "started": value["started"],
        "command": shlex.join(
            [
                sys.executable,
                str(Path(launcher.__file__).resolve()),
                "_serve",
                value["name"],
                value["token"],
            ]
        ),
    }


@pytest.fixture
def services(launcher, tmp_path):
    return [
        launcher.Service(name, 54001 + index, tmp_path / name, ["unused-test-command"], "/health")
        for index, name in enumerate(("opensandbox", "backend", "frontend"))
    ]


@pytest.fixture
def controller(launcher, tmp_path, services, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///test/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    result = launcher.Controller(tmp_path, services=services)
    monkeypatch.setattr(result, "preflight", lambda: None)
    return result


@pytest.mark.parametrize("context", [None, "desktop-linux"])
def test_sdk_receives_current_context_socket(launcher, monkeypatch, context):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    if context:
        monkeypatch.setenv("DOCKER_CONTEXT", context)
        monkeypatch.setenv("DOCKER_HOST", "unix:///wrong.sock")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/stale/certs")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    calls = []

    def inspect(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(
            stdout=json.dumps(
                [
                    {
                        "Endpoints": {"docker": {"Host": "unix:///custom/docker.sock"}},
                    }
                ]
            )
        )

    monkeypatch.setattr(launcher.subprocess, "run", inspect)
    env = launcher.service_environment("opensandbox")
    assert env["DOCKER_HOST"] == "unix:///custom/docker.sock"
    assert "DOCKER_CERT_PATH" not in env and "DOCKER_TLS_VERIFY" not in env
    assert calls == [["docker", "context", "inspect"] + ([context] if context else [])]


def test_explicit_docker_host_and_tls_are_preserved(launcher, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote.test:2376")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/explicit/certs")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected CLI"))
    env = launcher.service_environment("opensandbox")
    assert env["DOCKER_HOST"] == "tcp://remote.test:2376"
    assert env["DOCKER_CERT_PATH"] == "/explicit/certs"
    assert env["DOCKER_TLS_VERIFY"] == "1"


def test_backend_receives_docker_socket_for_per_creation_readiness(launcher, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "unix:///custom/docker%20desktop.sock")
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected CLI"))
    assert launcher.service_environment("backend")["R_AGENT_OPENSANDBOX_DOCKER_SOCKET"] == (
        "/custom/docker desktop.sock"
    )
    assert "R_AGENT_OPENSANDBOX_DOCKER_SOCKET" not in launcher.service_environment("frontend")


def test_remote_docker_does_not_add_a_local_readiness_socket(launcher, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("R_AGENT_OPENSANDBOX_DOCKER_SOCKET", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote.test:2376")
    assert "R_AGENT_OPENSANDBOX_DOCKER_SOCKET" not in launcher.service_environment("backend")


@pytest.mark.parametrize("skip_verify", [False, True])
def test_context_tls_material_is_forwarded(launcher, monkeypatch, skip_verify):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    info = {
        "Endpoints": {"docker": {"Host": "tcp://remote.test:2376", "SkipTLSVerify": skip_verify}},
        "TLSMaterial": {"docker": ["ca.pem", "cert.pem", "key.pem"]},
        "Storage": {"TLSPath": "/contexts/tls/abc"},
    }
    monkeypatch.setattr(
        launcher.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=json.dumps([info]))
    )
    env = launcher.service_environment("opensandbox")
    assert env["DOCKER_CERT_PATH"] == "/contexts/tls/abc/docker"
    assert (env.get("DOCKER_TLS_VERIFY") == "1") is not skip_verify


@pytest.mark.parametrize(
    "output", ["[]", "invalid", '[{"Endpoints":{"docker":{"Host":"ssh://remote"}}}]']
)
def test_invalid_or_unsupported_context_fails_actionably(launcher, monkeypatch, output):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=output))
    with pytest.raises(launcher.LaunchError, match="Docker context"):
        launcher.service_environment("opensandbox")


@pytest.mark.parametrize("reply,expected", [(b"OK", True), (b"cached", False), (None, False)])
def test_docker_readiness_requires_actual_engine_ping(launcher, monkeypatch, reply, expected):
    monkeypatch.setenv("DOCKER_HOST", "unix:///custom/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    calls = []

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path):
            calls.append((method, path))

        def getresponse(self):
            if reply is None:
                raise TimeoutError("The VM is stopped despite cached docker info")
            return SimpleNamespace(status=200, read=lambda limit: reply)

        def close(self):
            calls.append("closed")

    class Socket:
        def settimeout(self, value):
            pass

        def connect(self, path):
            calls.append(path)

    monkeypatch.setattr(launcher.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(launcher.socket, "socket", lambda *args: Socket())
    monkeypatch.setattr(
        launcher.subprocess, "run", lambda *a, **kw: pytest.fail("Cached info is not readiness")
    )
    assert launcher.Controller._docker_ready() is expected
    assert calls == ["/custom/docker.sock", ("GET", "/_ping"), "closed"]


@pytest.fixture
def fake_processes(launcher, controller, monkeypatch):
    """No test command starts Docker, a server or a real process."""
    events = []
    alive = {}
    ready = set()

    def spawn(service):
        events.append(("start", service.name))
        value = record(service.name, 42001 + len(alive), f"{42001 + len(alive):032x}")
        alive[value["pid"]] = value
        ready.add(service.name)
        return value

    def stop(value, timeout=90):
        events.append(("stop", value["name"]))
        alive.pop(value["pid"], None)
        ready.discard(value["name"])
        return True

    monkeypatch.setattr(controller, "spawn", spawn)
    monkeypatch.setattr(controller, "stop_record", stop)
    monkeypatch.setattr(
        controller,
        "probe",
        lambda service: "ready" if service.name in ready else "down",
    )
    monkeypatch.setattr(
        launcher,
        "process_identity",
        lambda pid: identity(launcher, alive[pid]) if pid in alive else None,
    )
    return events, alive, ready


def test_record_matches_only_exact_owned_process_identity(launcher):
    value = record()
    assert launcher.record_matches(value, identity(launcher, value))
    assert not launcher.record_matches(value, None)


@pytest.mark.parametrize(
    "changed",
    [
        {"pgid": 99},
        {"started": "Tue Oct 27 12:34:57 2026"},
        {"command": "python unrelated_server.py"},
        {
            "command": "python scripts/dev_services.py _serve backend "
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaasuffix"
        },
        {
            "command": "python scripts/dev_services.py _serve frontend "
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        },
        {"command": "python unrelated.py _serve backend aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    ],
)
def test_reused_or_unrelated_pid_does_not_match(launcher, changed):
    value = record()
    current = identity(launcher, value)
    current.update(changed)
    assert not launcher.record_matches(value, current)


@pytest.mark.parametrize("pid", [0, -1, 1, "42001", None])
def test_invalid_pids_cannot_be_signal_targets(launcher, pid):
    value = record(pid=pid)
    assert not launcher.record_matches(value, identity(launcher, value))


def test_state_survives_controller_restart_without_command_or_environment(
    launcher, controller, services
):
    expected = {"backend": record()}
    controller.save_state(expected)
    restarted = launcher.Controller(controller.root, services=services)
    assert restarted.load_state() == expected
    assert json.loads(controller.state_path.read_text()) == expected
    assert controller.state_path.stat().st_mode & 0o077 == 0
    assert "command" not in controller.state_path.read_text()


def test_corrupt_state_is_reported_without_starting_processes(launcher, controller, monkeypatch):
    controller.state_path.parent.mkdir(parents=True, exist_ok=True)
    controller.state_path.write_text("{not valid JSON")
    started = []
    monkeypatch.setattr(controller, "spawn", lambda service: started.append(service.name))
    with pytest.raises(launcher.LaunchError):
        controller.start()
    assert started == []


def test_second_start_reuses_owned_services_without_duplicate_processes(controller, fake_processes):
    events, _, _ = fake_processes
    controller.start()
    first = controller.load_state()
    controller.start()
    assert events == [("start", name) for name in ("opensandbox", "backend", "frontend")]
    assert controller.load_state() == first


def test_external_healthy_service_is_reused_but_never_claimed_or_stopped(
    controller, fake_processes
):
    events, _, ready = fake_processes
    ready.add("opensandbox")
    controller.start()
    assert "opensandbox" not in controller.load_state()
    controller.stop()
    assert events == [
        ("start", "backend"),
        ("start", "frontend"),
        ("stop", "frontend"),
        ("stop", "backend"),
    ]
    assert "opensandbox" in ready
    assert controller.load_state() == {}


def test_start_failure_rolls_back_only_newly_started_services(
    launcher, controller, fake_processes, monkeypatch
):
    events, alive, ready = fake_processes
    ready.add("opensandbox")
    original_spawn = controller.spawn

    def spawn(service):
        if service.name == "frontend":
            raise launcher.LaunchError("Test startup failed")
        return original_spawn(service)

    monkeypatch.setattr(controller, "spawn", spawn)
    with pytest.raises(launcher.LaunchError):
        controller.start()
    assert events == [("start", "backend"), ("stop", "backend")]
    assert not alive
    assert ready == {"opensandbox"}
    assert controller.load_state() == {}


def test_failed_start_preserves_preexisting_owned_service(
    launcher, controller, fake_processes, monkeypatch
):
    events, alive, ready = fake_processes
    existing = record("opensandbox", 41000, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    alive[existing["pid"]] = existing
    ready.add("opensandbox")
    controller.save_state({"opensandbox": existing})
    original_spawn = controller.spawn

    def spawn(service):
        if service.name == "frontend":
            raise launcher.LaunchError("Test startup failed")
        return original_spawn(service)

    monkeypatch.setattr(controller, "spawn", spawn)
    with pytest.raises(launcher.LaunchError):
        controller.start()
    assert events == [("start", "backend"), ("stop", "backend")]
    assert controller.load_state() == {"opensandbox": existing}
    assert alive == {existing["pid"]: existing}


def test_occupied_port_is_not_killed_or_adopted(launcher, controller, fake_processes, monkeypatch):
    events, _, _ = fake_processes
    monkeypatch.setattr(controller, "probe", lambda service: "occupied")
    with pytest.raises(launcher.LaunchError):
        controller.start()
    assert events == []
    assert controller.load_state() == {}


def test_stop_is_reverse_dependency_order_and_repeatable(controller, fake_processes):
    events, _, _ = fake_processes
    controller.start()
    events.clear()
    controller.stop()
    controller.stop()
    assert events == [("stop", name) for name in ("frontend", "backend", "opensandbox")]
    assert controller.load_state() == {}


def test_stop_record_does_not_signal_a_reused_pid(launcher, controller, monkeypatch):
    value = record()
    current = identity(launcher, value)
    current["started"] = "a different process"
    monkeypatch.setattr(launcher, "process_identity", lambda pid: current)
    signals = []
    monkeypatch.setattr(os, "killpg", lambda *args: signals.append(args))
    controller.stop_record(value, timeout=0)
    assert signals == []


def test_stop_record_sends_only_owned_group_a_graceful_signal(launcher, controller, monkeypatch):
    value = record()
    signals = []
    monkeypatch.setattr(
        launcher,
        "process_identity",
        lambda pid: None if signals else identity(launcher, value),
    )
    monkeypatch.setattr(os, "killpg", lambda *args: signals.append(args))
    assert controller.stop_record(value, timeout=1)
    assert signals == [(value["pgid"], signal.SIGTERM)]


def test_stop_timeout_preserves_backend_and_sandbox_dependency(
    launcher, controller, fake_processes, monkeypatch
):
    events, _, _ = fake_processes
    controller.start()
    events.clear()
    original_stop = controller.stop_record

    def stop(value, timeout=90):
        if value["name"] == "backend":
            events.append(("stop", "backend"))
            return False
        return original_stop(value, timeout)

    monkeypatch.setattr(controller, "stop_record", stop)
    with pytest.raises(launcher.LaunchError):
        controller.stop()
    assert events == [("stop", "frontend"), ("stop", "backend")]
    assert set(controller.load_state()) == {"backend", "opensandbox"}


def test_failed_start_rollback_keeps_dependencies_when_backend_will_not_exit(
    launcher, controller, fake_processes, monkeypatch
):
    events, _, _ = fake_processes
    original_spawn = controller.spawn

    def spawn(service):
        if service.name == "frontend":
            raise launcher.LaunchError("Test startup failed")
        return original_spawn(service)

    def stop(value, timeout=90):
        events.append(("stop", value["name"]))
        return False

    monkeypatch.setattr(controller, "spawn", spawn)
    monkeypatch.setattr(controller, "stop_record", stop)
    with pytest.raises(launcher.LaunchError):
        controller.start()
    assert events == [
        ("start", "opensandbox"),
        ("start", "backend"),
        ("stop", "backend"),
    ]
    assert set(controller.load_state()) == {"opensandbox", "backend"}


def test_stale_state_is_removed_without_signalling_unrelated_process(
    launcher, controller, monkeypatch
):
    value = record()
    current = identity(launcher, value)
    current["command"] = "python an_unrelated_server.py"
    controller.save_state({"backend": value})
    monkeypatch.setattr(launcher, "process_identity", lambda pid: current)
    monkeypatch.setattr(controller, "probe", lambda service: "down")
    signals = []
    monkeypatch.setattr(os, "killpg", lambda *args: signals.append(args))
    controller.stop()
    assert controller.load_state() == {}
    assert signals == []


def test_frontend_environment_omits_credentials_and_keeps_local_proxy_bypass(launcher, monkeypatch):
    monkeypatch.setenv("R_AGENT_OPENSANDBOX_API_KEY", "server-private-key")
    monkeypatch.setenv("OPENAI_API_KEY", "model-private-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "another-model-private-key")
    monkeypatch.setenv("EXTRA_PRIVATE_TOKEN", "custom-private-key")
    monkeypatch.setenv("VITE_API_BASE_URL", "https://unexpected.example/api")
    monkeypatch.setenv("API_PROXY_TARGET", "https://unexpected.example")
    monkeypatch.setenv("NO_PROXY", "existing.test,localhost")
    monkeypatch.setenv("no_proxy", "other.test")
    frontend = launcher.service_environment("frontend")
    assert not any("private-key" in value for value in frontend.values())
    assert frontend["VITE_API_BASE_URL"] == "/api"
    assert frontend["API_PROXY_TARGET"] == "http://127.0.0.1:8000"
    assert set(frontend["NO_PROXY"].split(",")) >= {
        "existing.test",
        "other.test",
        "localhost",
        "127.0.0.1",
        "::1",
    }
    assert frontend["NO_PROXY"] == frontend["no_proxy"]
    assert launcher.service_environment("backend")["OPENAI_API_KEY"] == "model-private-key"


def test_lock_blocks_concurrent_control_but_stale_lock_file_does_not(launcher, controller):
    path = controller.runtime_dir / "control.lock"
    path.write_text("stale PID is not proof of a live lock")
    with (
        launcher.control_lock(controller),
        pytest.raises(launcher.LaunchError),
        launcher.control_lock(controller),
    ):
        pytest.fail("Concurrent controller acquired the lock")
    with launcher.control_lock(controller):
        pass


def test_spawn_detaches_group_and_does_not_put_credentials_in_command_or_record(
    launcher, controller, services, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "private-test-key")
    launches = []

    class Process:
        pid = 42001

        def poll(self):
            return None

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        return Process()

    def current(pid):
        return {
            "pgid": pid,
            "started": "Tue Oct 27 12:34:56 2026",
            "command": " ".join(launches[-1][0]),
        }

    monkeypatch.setattr(launcher.subprocess, "Popen", launch)
    monkeypatch.setattr(launcher, "process_identity", current)
    value = controller.spawn(services[-1])
    command, options = launches[0]
    assert options["start_new_session"] is True
    assert options["stdin"] == launcher.subprocess.DEVNULL
    assert "OPENAI_API_KEY" not in options["env"]
    assert "private-test-key" not in " ".join(command)
    assert "private-test-key" not in json.dumps(value)
    assert value["pgid"] == value["pid"] == 42001
    assert launcher.record_matches(value, current(42001))
    assert (controller.log_dir / "frontend.log").stat().st_mode & 0o077 == 0


class HTTPResponse(io.BytesIO):
    def __init__(self, body=b"", status=200):
        super().__init__(body)
        self.status = status


@pytest.mark.parametrize("authenticated", [True, False])
def test_sandbox_probe_requires_the_configured_key_to_be_accepted(
    launcher, controller, services, monkeypatch, authenticated, capsys
):
    key = "test-private-sandbox-key"
    config = controller.root / "backend/data/opensandbox.toml"
    config.write_text(f'[server]\napi_key = "{key}"\n')
    monkeypatch.setattr(launcher.socket, "create_connection", lambda *a, **k: nullcontext())
    requests = []

    def request(value, timeout):
        requests.append(value)
        if isinstance(value, str):
            return HTTPResponse(b'{"paths":{"/v1/sandboxes":{}}}')
        assert dict(value.header_items())["Open-sandbox-api-key"] == key
        if not authenticated:
            raise launcher.urllib.error.HTTPError(value.full_url, 401, "Unauthorized", {}, None)
        return HTTPResponse(b'{"items":[]}')

    monkeypatch.setattr(
        launcher.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=request)
    )
    assert controller.probe(services[0]) == ("ready" if authenticated else "occupied")
    assert len(requests) == 2
    assert requests[1].full_url == f"http://127.0.0.1:{services[0].port}/v1/sandboxes?pageSize=1"
    assert key not in capsys.readouterr().out


@pytest.mark.parametrize("same_project", [True, False])
def test_vite_probe_rejects_another_project_even_if_its_http_page_is_healthy(
    launcher, controller, services, monkeypatch, same_project
):
    service = services[-1]
    monkeypatch.setattr(launcher.socket, "create_connection", lambda *a, **k: nullcontext())
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if "-t" in command:
            return SimpleNamespace(returncode=0, stdout="54321\n")
        cwd = service.cwd if same_project else service.cwd.parent / "another-project"
        return SimpleNamespace(returncode=0, stdout=f"p54321\nn{cwd}\n")

    requests = []

    def request(value, timeout):
        requests.append(value)
        return HTTPResponse(b"// Vite development client")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(
        launcher.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=request)
    )
    assert controller.probe(service) == ("ready" if same_project else "occupied")
    assert len(calls) == 2
    assert len(requests) == int(same_project)


def test_backend_probe_checks_application_schema_at_the_same_service_port(
    launcher, controller, services, monkeypatch
):
    service = services[1]
    monkeypatch.setattr(launcher.socket, "create_connection", lambda *a, **k: nullcontext())
    monkeypatch.setattr(controller, "_listener_belongs_here", lambda _: True)
    requests = []

    def request(value, timeout):
        requests.append(value)
        if value.endswith("/health"):
            return HTTPResponse(b'{"status":"ok"}')
        return HTTPResponse(b'{"info":{"title":"R-Agent Model Gateway"}}')

    monkeypatch.setattr(
        launcher.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=request)
    )
    assert controller.probe(service) == "ready"
    assert requests == [
        f"http://127.0.0.1:{service.port}/health",
        f"http://127.0.0.1:{service.port}/openapi.json",
    ]


@pytest.mark.parametrize(
    "listing,reaped,expected,checked",
    [
        ("42001 42001 S\n", set(), False, []),
        ("42001 42002 S\n", {42002}, False, [42002]),
        ("42001 42003 Z+\n", set(), False, []),
        ("99999 42004 S\n", set(), False, []),
        ("42001 42005 S\n", set(), True, [42005]),
        ("42001 42002 S\n42001 42005 S\n", {42002}, True, [42002, 42005]),
    ],
)
def test_group_membership_ignores_leader_zombies_and_reaped_ps_but_waits_for_live_children(
    launcher, monkeypatch, listing, reaped, expected, checked
):
    monkeypatch.setattr(os, "getpid", lambda: 42001)
    monkeypatch.setattr(
        launcher.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=listing)
    )
    examined = []

    def alive(pid, sig):
        assert sig == 0
        examined.append(pid)
        if pid in reaped:
            raise ProcessLookupError

    monkeypatch.setattr(os, "kill", alive)
    assert launcher.group_has_children(42001) is expected
    assert examined == checked


def test_failed_process_inventory_cannot_confirm_group_shutdown(launcher, monkeypatch):
    monkeypatch.setattr(
        launcher.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="")
    )
    assert launcher.group_has_children(42001) is True
