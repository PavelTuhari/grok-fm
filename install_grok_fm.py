#!/usr/bin/env python3
"""Install a separate `grok-fm` command bound to Apple's on-device system model.

The model is the one `fm available` reports as "System model available".
Nothing is downloaded and Apple's weights are not copied. `grok-fm` is the
installed Grok Build binary with its own home at ~/.grok-fm. It talks to a
localhost proxy in front of `fm serve`. The existing `grok` command and
~/.grok are left alone.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path.home() / "grok-fm"
GROK_HOME = Path.home() / ".grok-fm"
BIN_DIR = ROOT / "bin"
LOG_DIR = ROOT / "logs"
MANIFEST_PATH = ROOT / "install-manifest.json"
LAUNCH_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.grok-fm.serve.plist"
ZSHRC = Path.home() / ".zshrc"
PATH_LINK_DIR = Path.home() / ".grok" / "bin"
PACKAGE_DIR = Path(__file__).resolve().parent

PROXY_PORT = 19760
FM_PORT = 19761
PROXY_URL = "http://127.0.0.1:{0}".format(PROXY_PORT)
MODEL_ID = "grok-fm"
CONTEXT_WINDOW = 8192
MAX_COMPLETION_TOKENS = 1400

ZSH_BEGIN = "# >>> grok-fm >>>"
ZSH_END = "# <<< grok-fm <<<"

USER_GROK_CONFIG = Path.home() / ".grok" / "config.toml"
USER_GROK_AUTH = Path.home() / ".grok" / "auth.json"


class InstallError(RuntimeError):
    """The install cannot continue."""


def log(message):
    print(message, flush=True)


def require(condition, message):
    if not condition:
        raise InstallError(message)


def run(cmd, **kwargs):
    log("+ " + " ".join(str(part) for part in cmd))
    return subprocess.run(cmd, **kwargs)


def detect_hardware():
    mem = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
    chip = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
    return {
        "chip": chip,
        "arch": platform.machine(),
        "system": platform.system(),
        "mem_bytes": mem,
    }


def fm_text(*args):
    result = subprocess.run(
        ["/usr/bin/fm", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
    )
    return result.returncode, (result.stdout or "").strip()


def zsh_block():
    return (
        "{begin}\n"
        'export PATH="$HOME/grok-fm/bin:$PATH"\n'
        "{end}\n"
    ).format(begin=ZSH_BEGIN, end=ZSH_END)


def upsert_zsh_block(text):
    block = zsh_block()
    begin = text.find(ZSH_BEGIN)
    end = text.find(ZSH_END)
    if begin != -1 and end != -1 and end > begin:
        end_line = end + len(ZSH_END)
        if end_line < len(text) and text[end_line] == "\n":
            end_line += 1
        text = text[:begin] + text[end_line:]
    if text and not text.endswith("\n"):
        text += "\n"
    if text and not text.endswith("\n\n"):
        text += "\n"
    return text + block


def config_toml():
    return """\
# Written by install_grok_fm.py. Isolated in ~/.grok-fm. ~/.grok is not used.
[cli]
installer = "grok-fm"

[models]
default = "grok-fm"
temperature = 0.2
max_completion_tokens = {max_tokens}
inference_idle_timeout_secs = 180

[model.grok-fm]
model = "system"
base_url = "{base}/v1"
name = "grok-fm"
description = "On-device Apple Foundation Model (system), via fm serve."
api_key = "fm"
api_backend = "chat_completions"
context_window = {context}
temperature = 0.2
max_completion_tokens = {max_tokens}
stream_tool_calls = false
system_prompt_label = "Apple system model inside grok-fm"
""".format(base=PROXY_URL, context=CONTEXT_WINDOW, max_tokens=MAX_COMPLETION_TOKENS)


def wrapper_script():
    return """\
#!/bin/bash
# grok-fm — Grok Build bound to the on-device Apple system model.
# GROK_HOME is forced so this command cannot read or write ~/.grok.
set -euo pipefail
ROOT="$HOME/grok-fm"
export GROK_HOME="$HOME/.grok-fm"
export PATH="$ROOT/bin:$PATH"

if [ "${1:-}" = "passport" ]; then
  shift
  exec python3 "$ROOT/bin/fm_openai_proxy.py" --passport "$@"
fi

if ! curl -fsS --max-time 2 "http://127.0.0.1:19760/health" >/dev/null 2>&1; then
  AGENT="$HOME/Library/LaunchAgents/com.grok-fm.serve.plist"
  DOMAIN="gui/$(id -u)"
  if [ -f "$AGENT" ]; then
    launchctl bootstrap "$DOMAIN" "$AGENT" >/dev/null 2>&1 || true
    launchctl kickstart -k "$DOMAIN/com.grok-fm.serve" >/dev/null 2>&1 || true
  fi
  ready=0
  i=0
  while [ "$i" -lt 30 ]; do
    if curl -fsS --max-time 2 "http://127.0.0.1:19760/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    i=$((i + 1))
    sleep 1
  done
  if [ "$ready" != 1 ]; then
    echo "grok-fm: the system model is not answering on 127.0.0.1:19760." >&2
    echo "Start it with: $ROOT/load-grok-fm.sh" >&2
    exit 1
  fi
fi

if ! [[ " $* " == *" --no-auto-update "* ]]; then
  set -- --no-auto-update "$@"
fi
if ! [[ " $* " == *" --leader-socket "* ]]; then
  set -- --leader-socket "$HOME/.grok-fm/leader.sock" "$@"
fi
exec python3 "$ROOT/bin/fm_tty_filter.py" "$ROOT/bin/grok-fm-bin" "$@"
"""


def write_executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def stamp(path):
    if not path.exists():
        return None
    stat_result = path.stat()
    return (stat_result.st_mtime_ns, stat_result.st_size)


def resolve_grok_binary():
    found = shutil.which("grok")
    candidates = []
    if found:
        candidates.append(Path(found))
    candidates.append(Path.home() / ".grok" / "bin" / "grok")
    for candidate in candidates:
        if candidate.exists():
            return Path(os.path.realpath(candidate))
    raise InstallError("grok is not installed. Install Grok Build first, then rerun this installer.")


def install_binary():
    source = resolve_grok_binary()
    require(source.is_file(), "resolved grok binary is missing: {0}".format(source))
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    link = BIN_DIR / "grok-fm-bin"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(source)
    log("linked {0} -> {1}".format(link, source))
    probe = subprocess.run(
        [str(link), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        env=dict(os.environ, GROK_HOME=str(GROK_HOME)),
    )
    require(probe.returncode == 0, "grok --version failed: {0}".format(probe.stdout.strip()))
    log(probe.stdout.strip())
    return source, probe.stdout.strip()


def install_library():
    """Copy grok_fm and make a local interpreter that can import Pillow."""
    source = PACKAGE_DIR / "grok_fm"
    require((source / "__init__.py").is_file(), "missing grok_fm")
    dest = ROOT / "lib" / "grok_fm"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(source, dest)
    log("library: {0}".format(dest))
    py = ROOT / "py" / "bin" / "python3"
    if not py.is_file():
        made = run([sys.executable, "-m", "venv", str(ROOT / "py")])
        if made.returncode != 0:
            log("venv was not created; frame programs will use python3")
            return
    installed = run(
        [str(py), "-m", "pip", "install", "--disable-pip-version-check", "pillow", "numpy"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    log((installed.stdout or "").strip().splitlines()[-1] if installed.stdout else "pillow install finished")
    if installed.returncode != 0:
        log("pillow install failed; ppm frames still assemble")


def install_window():
    """Build the live viewer. It shows frames and does not write a picture file."""
    source = PACKAGE_DIR / "fm_window.swift"
    if not source.is_file():
        return
    dest = BIN_DIR / "fm-window"
    made = run(
        ["swiftc", "-parse-as-library", "-O", "-framework", "AppKit", "-o", str(dest), str(source)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if made.returncode != 0:
        log("window was not built: {0}".format((made.stdout or "").strip()[:240]))
        return
    log("window: {0}".format(dest))


def install_proxy():
    source = PACKAGE_DIR / "fm_openai_proxy.py"
    require(source.is_file(), "missing {0}".format(source))
    dest = BIN_DIR / "fm_openai_proxy.py"
    shutil.copy2(source, dest)
    dest.chmod(dest.stat().st_mode | stat.S_IEXEC)
    for name in ("load-grok-fm.sh", "unload-grok-fm.sh", "fm_tty_filter.py"):
        script = PACKAGE_DIR / name
        require(script.is_file(), "missing {0}".format(script))
        target = ROOT / name if name.endswith(".sh") else BIN_DIR / name
        shutil.copy2(script, target)
        target.chmod(target.stat().st_mode | stat.S_IEXEC)
    filt = run(
        [sys.executable, str(BIN_DIR / "fm_tty_filter.py"), "--self-test"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    log(filt.stdout.strip())
    require(filt.returncode == 0, "tty filter self-test failed")
    check = run(
        [sys.executable, str(dest), "--self-test"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    log(check.stdout.strip())
    require(check.returncode == 0, "proxy self-test failed")


def write_launch_agent():
    LAUNCH_AGENT.parent.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": "com.grok-fm.serve",
        "ProgramArguments": [sys.executable, str(BIN_DIR / "fm_openai_proxy.py")],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "GROK_FM_PORT": str(PROXY_PORT),
            "GROK_FM_UPSTREAM_PORT": str(FM_PORT),
            "GROK_FM_BIN": "/usr/bin/fm",
            "GROK_FM_LOG_DIR": str(LOG_DIR),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "StandardOutPath": str(LOG_DIR / "proxy.log"),
        "StandardErrorPath": str(LOG_DIR / "proxy.log"),
    }
    with LAUNCH_AGENT.open("wb") as handle:
        plistlib.dump(payload, handle)
    uid = os.getuid()
    domain = "gui/{0}".format(uid)
    service = "{0}/com.grok-fm.serve".format(domain)
    subprocess.run(
        ["launchctl", "bootout", domain, str(LAUNCH_AGENT)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    started = subprocess.run(["launchctl", "bootstrap", domain, str(LAUNCH_AGENT)], check=False)
    if started.returncode != 0:
        raise InstallError("launchctl bootstrap failed with status {0}".format(started.returncode))
    subprocess.run(["launchctl", "enable", service], check=False)
    subprocess.run(["launchctl", "kickstart", "-k", service], check=False)


def wait_for_proxy(timeout):
    deadline = time.time() + timeout
    last_error = ""
    url = PROXY_URL + "/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError, TimeoutError, OSError) as exc:
            last_error = str(exc)
            time.sleep(1)
    tail = ""
    log_path = LOG_DIR / "proxy.log"
    if log_path.exists():
        tail = log_path.read_text(errors="replace")[-2000:]
    raise InstallError("system model proxy did not start ({0}). Log tail:\n{1}".format(last_error, tail))


def install_command():
    write_executable(BIN_DIR / "grok-fm", wrapper_script())
    PATH_LINK_DIR.mkdir(parents=True, exist_ok=True)
    link = PATH_LINK_DIR / "grok-fm"
    target = BIN_DIR / "grok-fm"
    if link.is_symlink() or link.exists():
        if not (link.is_symlink() and link.resolve() == target.resolve()):
            link.unlink()
            link.symlink_to(target)
            log("linked {0} -> {1}".format(link, target))
    else:
        link.symlink_to(target)
        log("linked {0} -> {1}".format(link, target))
    original = ZSHRC.read_text() if ZSHRC.exists() else ""
    updated = upsert_zsh_block(original)
    if updated != original:
        ZSHRC.write_text(updated)
        log("updated {0}".format(ZSHRC))


def post_json(url, payload, timeout):
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise InstallError("POST {0} failed ({1}): {2}".format(url, exc.code, body[:1500]))


def smoke_model():
    log("smoke test: system model generate")
    result = post_json(
        PROXY_URL + "/v1/chat/completions",
        {
            "model": "system",
            "messages": [{"role": "user", "content": "Reply with exactly the single word pong."}],
            "max_tokens": 16,
            "temperature": 0,
            "stream": False,
        },
        timeout=120,
    )
    content = (((result.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    log("model reply: {0}".format(content))
    require(content, "model returned an empty reply")
    require("pong" in content.lower(), "model reply did not contain pong: {0}".format(content))
    return content


def smoke_grok():
    log("smoke test: grok-fm --version")
    env = os.environ.copy()
    env["GROK_HOME"] = str(GROK_HOME)
    env["PATH"] = str(BIN_DIR) + os.pathsep + env.get("PATH", "")
    version = subprocess.run(
        [str(BIN_DIR / "grok-fm"), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )
    log(version.stdout.strip())
    require(version.returncode == 0, "grok-fm --version failed")
    log("smoke test: grok-fm headless prompt")
    prompt = subprocess.run(
        [
            str(BIN_DIR / "grok-fm"),
            "-p",
            "Reply with exactly the single word pong. Do not use tools.",
            "-m",
            MODEL_ID,
            "--max-turns",
            "1",
            "--output-format",
            "plain",
            "--permission-mode",
            "bypassPermissions",
            "--no-memory",
            "--disable-web-search",
            "--no-subagents",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=300,
        cwd=str(ROOT),
    )
    log(prompt.stdout.strip())
    if prompt.stderr.strip():
        log(prompt.stderr.strip()[-2000:])
    require(
        prompt.returncode == 0,
        "grok-fm headless prompt failed with status {0}".format(prompt.returncode),
    )
    require(prompt.stdout.strip(), "grok-fm returned an empty reply")
    return version.stdout.strip(), prompt.stdout.strip()


def write_manifest(hw, binary, version_text, model_reply, grok_reply):
    payload = {
        "hardware": hw,
        "system_model": "system",
        "alias": MODEL_ID,
        "context_window": CONTEXT_WINDOW,
        "max_completion_tokens": MAX_COMPLETION_TOKENS,
        "proxy": PROXY_URL,
        "fm_serve": "http://127.0.0.1:{0}".format(FM_PORT),
        "grok_binary": str(binary),
        "grok_version": version_text,
        "grok_home": str(GROK_HOME),
        "command": str(BIN_DIR / "grok-fm"),
        "tools": "stripped; fm serve does not return OpenAI tool_calls and the tool list does not fit",
        "model_smoke": model_reply,
        "grok_smoke": grok_reply,
    }
    MANIFEST_PATH.write_text(json.dumps(payload, indent=2) + "\n")
    log("wrote {0}".format(MANIFEST_PATH))


def run_self_test():
    text = config_toml()
    require('default = "grok-fm"' in text, "config missing default")
    require("http://127.0.0.1:19760/v1" in text, "config missing proxy url")
    require('model = "system"' in text, "config missing system model id")
    require("context_window = 8192" in text, "config missing context")
    require('api_key = "fm"' in text, "config missing local key")
    wrapped = wrapper_script()
    require('GROK_HOME="$HOME/.grok-fm"' in wrapped, "wrapper does not force GROK_HOME")
    require("grok-fm-bin" in wrapped, "wrapper missing binary")
    require('"${1:-}" = "passport"' in wrapped, "wrapper missing passport command")
    require("fm_tty_filter.py" in wrapped, "wrapper missing command-name filter")
    original = "# >>> grok installer >>>\nexport PATH=\"$HOME/.grok/bin:$PATH\"\n# <<< grok installer <<<\n"
    updated = upsert_zsh_block(original)
    require("# >>> grok installer >>>" in updated, "zshrc lost the grok installer block")
    require(ZSH_BEGIN in updated, "zshrc missing grok-fm block")
    updated_again = upsert_zsh_block(updated)
    require(updated_again.count(ZSH_BEGIN) == 1, "zshrc block duplicated")
    proxy = PACKAGE_DIR / "fm_openai_proxy.py"
    check = subprocess.run(
        [sys.executable, str(proxy), "--self-test"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    require(check.returncode == 0, check.stdout.strip())
    log(check.stdout.strip())
    hw = detect_hardware()
    log(
        "self-test passed. live hardware: {0}, {1:.1f} GiB, {2}".format(
            hw["chip"], hw["mem_bytes"] / float(1024 ** 3), hw["arch"]
        )
    )


def install(skip_smoke):
    require(platform.system() == "Darwin", "this installer targets macOS")
    require(platform.machine() in ("arm64", "aarch64"), "this installer targets Apple Silicon")
    code, available = fm_text("available")
    require(code == 0 and "System model available" in available, "fm available: {0}".format(available))
    log(available)
    code, license_status = fm_text("license", "--status")
    require(code == 0 and "Agreed" in license_status, "fm license is not agreed. Run: fm license")
    log(license_status)

    before = (stamp(USER_GROK_CONFIG), stamp(USER_GROK_AUTH))
    for path in (ROOT, BIN_DIR, LOG_DIR, GROK_HOME):
        path.mkdir(parents=True, exist_ok=True)

    hw = detect_hardware()
    log("hardware: {0}, {1:.1f} GiB".format(hw["chip"], hw["mem_bytes"] / float(1024 ** 3)))
    binary, version_text = install_binary()
    install_proxy()
    install_library()
    install_window()
    config_path = GROK_HOME / "config.toml"
    config_path.write_text(config_toml())
    log("wrote {0}".format(config_path))
    passport_pointer = GROK_HOME / "passport.path"
    default_passport = Path("/Users/pt/grok/game/grok-fm-passport.md")
    if not passport_pointer.exists() and default_passport.is_file():
        passport_pointer.write_text(str(default_passport.resolve()) + "\n")
        log("passport: {0}".format(default_passport))
    install_command()
    write_launch_agent()
    health = wait_for_proxy(40)
    log("proxy is up: {0}".format(health))

    model_reply = ""
    grok_reply = ""
    if not skip_smoke:
        model_reply = smoke_model()
        _, grok_reply = smoke_grok()
    write_manifest(hw, binary, version_text, model_reply, grok_reply)

    after = (stamp(USER_GROK_CONFIG), stamp(USER_GROK_AUTH))
    require(before == after, "installer changed ~/.grok config or auth")

    log("")
    log("grok-fm is installed.")
    log("  command:  grok-fm")
    log("  config:   {0}".format(config_path))
    log("  model:    Apple system model through {0}".format(PROXY_URL))
    log("  binary:   {0}".format(version_text))
    log("  context:  {0}".format(CONTEXT_WINDOW))
    if model_reply:
        log("  model smoke: {0}".format(model_reply))
    if grok_reply:
        last = grok_reply.splitlines()[-1] if grok_reply else ""
        log("  grok smoke:  {0}".format(last))
    log("Open a new terminal, or run: export PATH=\"$HOME/grok-fm/bin:$PATH\"")
    log("Then run: grok-fm")
    log("This build answers chat. It cannot call Grok tools: fm serve does not return tool_calls.")


def main(argv):
    parser = argparse.ArgumentParser(description="Install grok-fm on this Mac")
    parser.add_argument("--self-test", action="store_true", help="run installer logic checks and exit")
    parser.add_argument("--skip-smoke", action="store_true", help="install without the live model prompt")
    args = parser.parse_args(argv)
    try:
        run_self_test()
        if args.self_test:
            return 0
        install(skip_smoke=args.skip_smoke)
    except InstallError as exc:
        log("error: {0}".format(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
