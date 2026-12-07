"""Exercise browser, gateway, actual API and a deterministic provider in isolation."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROVIDER = r'''
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

requests_seen = 0

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        body = json.dumps({"requests": requests_seen}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        global requests_seen
        if self.path != "/chat/completions":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        requests_seen += 1
        messages = payload["messages"]
        current = next((item["content"] for item in reversed(messages) if item["role"] == "user"), "")
        first_line = current.splitlines()[0].strip() if current else ""
        if first_line in {"Continue", "继续"} or first_line.startswith("Fixture question:"):
            # A normal read-only follow-up must reach the provider as a
            # question, without access to any mutating tools.
            tools = {item["function"]["name"] for item in payload.get("tools", [])}
            if tools.intersection({"write_file", "edit_file", "create_file", "delete_item", "move_item", "create_folder"}):
                self.send_error(400)
                return
            content = "读取说明已完成。" if first_line == "继续" or "中文" in first_line else "Read-only explanation complete."
            events = [
                {"choices": [{"delta": {"content": content}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
            self.respond(events)
            return
        match = re.search(r"Fixture (?:proposal: (fixture-approval-[a-z0-9]+\.md)|review: (fixture-bilingual-[a-z0-9]+\.md))\b", current)
        if not match:
            self.send_error(400)
            return
        path = match.group(1) or match.group(2)
        if messages[-1]["role"] == "tool":
            name, args = "write_file", {"path": path, "content": "reviewed fixture edit"}
        else:
            name, args = "read_file", {"path": path}
        event = {"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": "fixture-" + name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}
        }]}, "finish_reason": None}]}
        stop = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
        self.respond([event, stop])

    def respond(self, events):
        body = ("".join("data: " + json.dumps(event) + "\n\n" for event in events)
                + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

ThreadingHTTPServer(("0.0.0.0", 8099), Handler).serve_forever()
'''


def docker(*arguments: str, check: bool = True) -> str:
    completed = subprocess.run(
        ["docker", *arguments], check=False, capture_output=True, text=True,
        encoding="utf-8", timeout=90,
    )
    if completed.returncode and check:
        raise RuntimeError(f"docker {arguments[0]} failed: {completed.stderr.strip()}")
    if arguments[0] == "logs":
        return (completed.stdout + completed.stderr).strip()
    return completed.stdout.strip()


def wait_for_api(base: str) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/v1", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("isolated workflow gateway did not become ready")


def run(*, mount_source: bool) -> None:
    prefix = "markinote-workflow-" + secrets.token_hex(5)
    network = prefix + "-net"
    ingress = prefix + "-ingress"
    api_image = os.getenv("MARKINOTE_WORKFLOW_API_IMAGE", "markinote-api:local")
    gateway_image = os.getenv("MARKINOTE_WORKFLOW_GATEWAY_IMAGE", "markinote-gateway:local")
    web_dist = Path(os.getenv("MARKINOTE_WORKFLOW_WEB_DIST", str(ROOT / "apps/web/dist"))).resolve()
    containers: list[str] = []
    network_id = docker("network", "create", "--internal", network)
    ingress_id = ""
    try:
        ingress_id = docker("network", "create", ingress)

        def start(role: str, *arguments: str) -> str:
            network_args = (
                ["--network", ingress, "--network", network]
                if role == "gateway"
                else ["--network", network, "--network-alias", role]
            )
            container = docker(
                "run", "--detach", "--name", prefix + "-" + role,
                *network_args, *arguments,
            )
            containers.append(container)
            return container

        fixture = start(
            "fake-provider", "--entrypoint", "python", api_image, "-c", PROVIDER,
        )
        api_args = [
            "--tmpfs", "/data:rw,uid=10001,gid=10001,mode=0700",
            "--env", "MARKINOTE_LIBRARY_FOLDER=/data/library",
            "--env", "MARKINOTE_CONVERSATIONS_FOLDER=/data/conversations",
            "--env", "MARKINOTE_BACKUPS_FOLDER=/data/backups",
            "--env", "MARKINOTE_TRASH_FOLDER=/data/trash",
            "--env", "MARKINOTE_DATABASE_URL=sqlite:////data/state/markinote.db",
            "--env", "MARKINOTE_ENVIRONMENT=test",
            "--env", "MARKINOTE_AI_API_KEY=isolated-fixture-key",
            "--env", "MARKINOTE_AI_PROVIDER_FIXTURE_URL=http://fake-provider:8099",
            "--env", "MARKINOTE_AI_GENERATE_TITLES=false",
            "--env", "MARKINOTE_TRUSTED_HOSTS=[\"localhost\",\"127.0.0.1\",\"api\"]",
        ]
        gateway_args = ["--publish", "127.0.0.1::8080"]
        if mount_source:
            # Local verification may reuse already-built dependency images.
            # Only read-only application source and freshly built static assets
            # are mounted; production volumes are never attached.
            api_args.extend([
                "--mount", f"type=bind,source={ROOT / 'apps/api/src'},target=/review/apps/api/src,readonly",
                "--env", "PYTHONPATH=/review/apps/api/src",
            ])
            gateway_args.extend([
                "--mount", f"type=bind,source={ROOT / 'infra/nginx/nginx.conf'},target=/etc/nginx/nginx.conf,readonly",
                "--mount", f"type=bind,source={web_dist},target=/usr/share/nginx/html,readonly",
            ])
        start("api", *api_args, api_image)
        gateway = start("gateway", *gateway_args, gateway_image)
        mapping = docker("port", gateway, "8080/tcp")
        base = "http://" + mapping.splitlines()[0]
        wait_for_api(base)
        env = {
            **os.environ,
            "MARKINOTE_E2E_MANAGED_PREVIEW": "1",
            "MARKINOTE_E2E_BASE_URL": base,
            "MARKINOTE_REAL_WORKFLOW": "1",
        }
        web = ROOT / "apps/web"
        subprocess.run(
            ["node", str(web / "node_modules/@playwright/test/cli.js"), "test",
             "real-workflow.spec.ts", "--project=chromium", "--retries=0", "--workers=1"],
            env=env, cwd=web, check=True, timeout=180,
        )
        stats = docker(
            "exec", fixture, "python", "-c",
            "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8099').read().decode())",
        )
        assert json.loads(stats) == {"requests": 10}, "approvals, history edits, and rollback must not contact the provider"
        print(json.dumps({"status": "ok", "realGateway": True, "browser": "chromium",
                          "providerRequests": 10, "externalProviderContacted": False}))
    except (RuntimeError, subprocess.CalledProcessError, AssertionError):
        for container in containers:
            print(docker("inspect", "--format", "{{.State.Status}} {{.State.Error}}", container, check=False), file=sys.stderr)
            print(docker("logs", "--tail", "30", container, check=False), file=sys.stderr)
        raise
    finally:
        for container in reversed(containers):
            docker("rm", "--force", container, check=False)
        if ingress_id:
            docker("network", "rm", ingress_id, check=False)
        docker("network", "rm", network_id, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount-source", action="store_true", help="use local source/dist with dependency images")
    run(mount_source=parser.parse_args().mount_source)
