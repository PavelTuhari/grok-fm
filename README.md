# grok-fm

A separate Grok Build command for the on-device Apple Foundation Model.

`fm available` reports `System model available`. That model already lives on this Mac. This package does not download it and does not copy its weights. It starts `fm serve` on localhost and points a second Grok home at that server.

The existing `grok` command and `~/.grok` are not modified.

## What is different from grok-os

`grok-os` imports a local safetensors directory into Ollama and aliases that tag. There is no safetensors directory for the system model. `fm serve` is the runtime, and the model id it publishes is `system`.

`fm serve` does not accept Grok's tool schemas, and it does not return OpenAI `tool_calls`. The full tool list also exceeds the model context window (about 8192 tokens). `fm_openai_proxy.py` strips tools, drops the shell's "You are Grok" system prompt, and sends the passport instead. `grok-fm` can answer. It cannot drive Grok's file, shell, or search tools.

## Passport

Version `0.1.9`. A `[Запуск]` link runs the Python block and is not part of that block. A copied or invented launch link is dropped. Version `0.1.8`. An ordinary question is answered. If the model replies with only the who-are-you sentence, the shell asks once more the way `fm chat` does. «кто ты» still gets that sentence. A safety-guardrail error is not retried as a 32-token reply. The same cycle opens one Terminal window; a repeat of that request does not open another. A bare number from the model on a cycle request is replaced with the `grok-fm-for` line before the chat shows it. A repeated task is one model line, `grok-fm-for(name=start;name<stop;name++) { task }`. The same model writes that line. If the line is missing, one more call returns only the step count. Each step is then a new `fm` chat with no earlier step in it. The chat does not wait for those steps. A Terminal window prints each one when it is ready. `10 разных … в режиме цикла` is the same loop. `grok-fm-for(name)` becomes the current number. At most 20 steps. A `[Запуск](file://…)` link after a Python block opens that block in a new Terminal window. The same link is written into Python blocks already stored in a session; an open window shows it after the session is opened again. The concept, in Russian, is a virtual robot built into this Mac. Picture pixels come from a Python scenario run by Pillow. A live scene that must not be saved is `frame(n)` plus `show_frames`: a window, no jpg. Video is a JSON motion script: each frame is a list of `[id, dx, dy]` vectors relative to the previous frame. `grok_fm.motion` steps those vectors and assembles an mp4. The format is `docs/motion.md`. Python libraries are not a `grok-fm` argument. The model writes `pip_list()`, `pip_install("name")`, or `pip_uninstall("name")`, and the shell passes that line to pip3 in `~/grok-fm/py`. Uninstall runs only when the name matches an installed distribution exactly. Development is tracked in `CHANGELOG.md`.

The model reads one markdown file. The editable copy is `/Users/pt/grok/game/grok-fm-passport.md`. The active path is `~/.grok-fm/passport.path`. The proxy reads that file on every request.

From any directory:

```bash
grok-fm passport
grok-fm passport /path/to/passport.md
grok-fm passport --show
```

A relative path is resolved from the current directory. The next reply uses the new file. The proxy does not need a restart.

## Install

```bash
./install_grok_fm_system.sh
```

The script checks `fm available` and that the Foundation Models license is already agreed. It installs:

| Path | Role |
| --- | --- |
| `~/grok-fm/bin/grok-fm` | Wrapper. Forces `GROK_HOME=~/.grok-fm` and its own leader socket. |
| `~/grok-fm/bin/grok-fm-bin` | Symlink to the installed Grok Build binary. |
| `~/grok-fm/bin/fm_openai_proxy.py` | Localhost adapter in front of `fm serve`. |
| `~/.grok-fm/config.toml` | Model `grok-fm` → `http://127.0.0.1:19760/v1`. |
| `~/Library/LaunchAgents/com.grok-fm.serve.plist` | Starts the proxy at login. |

`fm serve` itself listens on `127.0.0.1:19761`. Only the proxy is on `19760`.

```bash
export PATH="$HOME/grok-fm/bin:$PATH"
grok-fm
```

`~/grok-fm/load-grok-fm.sh` starts the proxy and opens the command. `~/grok-fm/unload-grok-fm.sh` stops both. Neither script stops the signed-in `grok` command.

## Installed on this Mac

Date: 2026-11-26. Apple M5, 16 GB, arm64. `fm available` printed `System model available`. License FM1 1.0 was already agreed.

| Check | Result |
| --- | --- |
| Direct model prompt | `pong` |
| `grok-fm --version` | `grok 1.0.92 (b06756fd6256)` |
| Headless Grok turn | A text reply. The system model did not follow the "single word pong" instruction once Grok's own prompt was included. |
| `~/.grok/config.toml` | Unchanged. No `grok-fm` entry. |
