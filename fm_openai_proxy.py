#!/usr/bin/env python3
"""OpenAI chat-completions front for Apple's on-device system model.

`fm serve` speaks `/v1/chat/completions`, but it rejects the tool payloads
Grok Build sends: the JSON Schema does not decode, a forced `tool_choice`
returns "unsupported generation guide", and the full tool list does not fit
the system model's context window. The server also does not answer with
OpenAI `tool_calls`. This proxy strips those fields, forces the model id
`system`, and forwards the chat to a private `fm serve` on localhost.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlparse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


FM_BIN = os.environ.get("GROK_FM_BIN", "/usr/bin/fm")
FM_HOST = "127.0.0.1"
FM_PORT = int(os.environ.get("GROK_FM_UPSTREAM_PORT", "19761"))
PROXY_HOST = "127.0.0.1"
PROXY_PORT = int(os.environ.get("GROK_FM_PORT", "19760"))
MAX_TOKENS_CAP = 1400
PASSPORT_POINTER = Path.home() / ".grok-fm" / "passport.path"
DEFAULT_PASSPORT = Path("/Users/pt/grok/game/grok-fm-passport.md")
PASSPORT_MAX_CHARS = 6000
FALLBACK_PASSPORT = (
    "You are the on-device Apple system model running inside the grok-fm shell. "
    "You are not Grok from xAI. Answer in text. You have no tools."
)

DROP_KEYS = (
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "functions",
    "function_call",
    "response_format",
    "reasoning",
    "reasoning_effort",
    "modalities",
    "prediction",
    "metadata",
    "store",
    "logit_bias",
    "logprobs",
    "top_logprobs",
    "n",
    "seed",
    "user",
    "service_tier",
)


def flatten_content(content):
    if content is None or isinstance(content, str):
        return content or ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
                elif text is not None:
                    parts.append(flatten_content(text))
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    if isinstance(content, dict):
        text = content.get("text") or content.get("content")
        if isinstance(text, str):
            return text
    return str(content)


def passport_file():
    """Active passport. A command may point this at any readable markdown file."""
    env = os.environ.get("GROK_FM_PASSPORT")
    if env:
        return Path(env).expanduser()
    try:
        raw = PASSPORT_POINTER.read_text(encoding="utf-8").strip()
    except OSError:
        raw = ""
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_PASSPORT


def load_passport():
    path = passport_file()
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if not text:
        text = FALLBACK_PASSPORT
    if len(text) > PASSPORT_MAX_CHARS:
        text = text[:PASSPORT_MAX_CHARS].rstrip() + "\n\n[паспорт обрезан: файл длиннее окна модели]"
    return text


IDENTITY = "Я системная модель Apple для Siri на этом Mac и отвечаю в оболочке grok-fm."
OLD_IDENTITY = "Я системная модель Apple внутри оболочки grok-fm. Внешнюю модель не загружали."
IDENTITY_MISTAKES = (
    "I am Grok, a foundation model released by xAI. I do not load or store external models.",
    "I am Grok, a foundation model developed by Apple. I do not load or store external models.",
    "I am Grok, a foundation model developed by Apple. I am not a user or a specific person.",
    "I am Grok, a foundation model developed by Apple.",
    "I am Grok, a foundation model released by xAI.",
    "You are Grok released by xAI.",
)


POISON_MARKERS = (
    "i cannot fulfill",
    "available skills",
    "if you have a different question",
    "grok build cli",
    "these tools are designed",
    "do not support generating",
    "do not include a function",
    "skills are available",
    "skills focus on",
    "the following skills",
    "я не могу создать",
    "не могу создать игру",
    "выходит за рамки",
    "за рамками возможностей",
    "за рамки моих возможностей",
    "калач",
    "уже занята",
    "play_heaping",
    "es-jvm",
    "play_arcade",
    "стрибок",
    "example.com",
    "не могу напрямую",
)


def is_poison(text):
    """True when a turn is the shell catalog or a copied refusal. Those turns teach the model to refuse code."""
    lowered = text.lower()
    return any(marker in lowered for marker in POISON_MARKERS)


def salvage_question(text):
    """If the shell glued the user question to a skill catalog, keep only the question."""
    lowered = text.lower()
    start = lowered.rfind("<user_query>")
    end = lowered.rfind("</user_query>")
    if start == -1 or end <= start:
        return None
    question = text[start : end + len("</user_query>")]
    if is_poison(question):
        return None
    return question


def quiet_shell(text):
    """Replace old identity mistakes. Skill catalogs and refusals are dropped by the caller."""
    for mistake in IDENTITY_MISTAKES:
        text = text.replace(mistake, IDENTITY)
    text = text.replace(OLD_IDENTITY, IDENTITY)
    return text


RUN_CALL = re.compile(r"\brun_python\s*\(\s*\)")
PYTHON_FENCE = re.compile(r"```(?:python|py)?[^\n]*\n(.*?)```", re.IGNORECASE | re.DOTALL)
CODE_START = re.compile(r"^(?:import |from |def |class |@)")


def reply_calls_run(reply):
    """True only when the model itself wrote the run_python() call."""
    return bool(RUN_CALL.search(reply or ""))


def bare_calls(reply):
    """Lines that are only name() calls. The small model uses these as 'run it'."""
    names = []
    lines = []
    for line in (reply or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("```"):
            continue
        lines.append(stripped)
    if not lines:
        return []
    for line in lines:
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\(\s*\)", line)
        if match is None:
            return []
        names.append(match.group(1))
    return names


def clean_python_source(source):
    """Drop the shell's launch mark when the model copies it into the program."""
    kept = []
    for line in (source or "").splitlines():
        stripped = line.strip()
        if re.fullmatch(r"(?:#\s*)?\[Запуск\](?:\([^)]*\))?", stripped):
            continue
        if re.fullmatch(r"#\s*Запуск", stripped):
            continue
        if RUN_CALL.fullmatch(stripped):
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    if not kept:
        return ""
    return "\n".join(kept) + "\n"


def extract_python(text):
    """Pull the model's own Python out of one message. Prose and the launch call stay out."""
    if not text:
        return None
    fenced = [block.strip() for block in PYTHON_FENCE.findall(text) if block.strip()]
    if fenced:
        source = fenced[-1]
    else:
        lines = text.splitlines()
        start = None
        for index, line in enumerate(lines):
            if CODE_START.match(line.strip()):
                start = index
                break
        if start is None:
            return None
        source = "\n".join(lines[start:])
    source = clean_python_source(source).strip()
    if not source or not re.search(r"^(?:import |from |def |class )", source, re.MULTILINE):
        return None
    return source + "\n"


DECIDE_MARK = "GROK_FM_DECIDE"
MODEL_LOCK = threading.Lock()
FOR_GUARD = threading.Lock()
FOR_RECENT = {}
CALL_LINE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\(.*\)\s*$")


def last_user_text(messages):
    last = ""
    for message in messages or []:
        if isinstance(message, dict) and message.get("role") == "user":
            last = message.get("content") or ""
    question = salvage_question(last)
    if question:
        match = re.search(r"<user_query>\s*(.*?)\s*</user_query>", question, re.IGNORECASE | re.DOTALL)
        return match.group(1).strip() if match else question
    return last


def user_wants_run(messages):
    """Run in a terminal when the person asks to start a program, even without the word terminal."""
    lowered = last_user_text(messages).lower()
    if "окн" in lowered or "терминал" in lowered or "terminal" in lowered:
        return True
    return "запуст" in lowered or "выполни" in lowered


def prepare_program(source):
    """Drop the model's fake launcher. If nothing calls the functions, start the last one."""
    if not source:
        return None
    kept = []
    for line in source.splitlines():
        stripped = line.strip()
        if RUN_CALL.fullmatch(stripped) or stripped.startswith("subprocess.run("):
            continue
        kept.append(line)
    source = "\n".join(kept).rstrip()
    if not source or not re.search(r"^(?:import |from |def |class )", source, re.MULTILINE):
        return None
    has_call = any(CALL_LINE.match(line.strip()) for line in source.splitlines())
    defs = re.findall(r"^def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*:", source, re.MULTILINE)
    zero = [name for name, args in defs if not args.strip()]
    if not has_call and zero:
        source += (
            "\n\n_value = {0}()\n"
            "if hasattr(_value, '__next__'):\n"
            "    for _item in _value:\n"
            "        print(_item, flush=True)\n"
            "elif _value is not None:\n"
            "    print(_value, flush=True)\n"
        ).format(zero[-1])
    return source + "\n"


def model_asks_to_run(messages, reply):
    """The model asks to run by writing run_python(), or by naming calls from its own program."""
    if reply_calls_run(reply):
        return True
    names = bare_calls(reply)
    if not names or not user_wants_run(messages):
        return False
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        source = extract_python(message.get("content") or "")
        if not source:
            continue
        defined = set(re.findall(r"^def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", source, re.MULTILINE))
        if set(names) & defined:
            return True
    return False


def ask_model(prompt, max_tokens, temperature=0, mark=True):
    """One completion from the on-device model. Not sent back through this proxy."""
    content = DECIDE_MARK + "\n" + prompt if mark else prompt
    payload = json.dumps(
        {
            "model": "system",
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        "http://{0}:{1}/v1/chat/completions".format(FM_HOST, FM_PORT),
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with MODEL_LOCK:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = json.loads(response.read().decode("utf-8"))
    text = ""
    for choice in body.get("choices") or []:
        message = choice.get("message") or {}
        if isinstance(message.get("content"), str):
            text += message["content"]
    return text.strip()


def model_says_launch(user_text, reply):
    """One extra pass of the same on-device model: does this task need a run."""
    prompt = (
        "Примеры:\n"
        "кто ты ? → нет\n"
        "напиши стихотворение → нет\n"
        "напиши стихотворение ещё раз → нет\n"
        "напиши алгоритм → да\n"
        "напиши программу и проверь → да\n"
        "запусти алгоритм → да\n"
        "пусть программа работает → да\n"
        "Просьба: {0}\n"
        "Ответь одним словом, да или нет."
    ).format((user_text or "")[:1200])
    word = ask_model(prompt, 4).lower()
    print("run_python decide={0!r}".format(word[:40]), flush=True)
    return word.startswith("да") or word.startswith("yes")


def strip_autorun(source):
    marker = "\n_value = "
    if marker in source and "for _item in _value" in source:
        return source.split(marker, 1)[0].rstrip() + "\n"
    return source


def extract_test(text):
    """A test may be a fenced program or only print/call lines."""
    code = extract_python(text)
    if code:
        return strip_autorun(code)
    lines = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("```"):
            continue
        if stripped.startswith(("print(", "assert ", "result", "if ", "else:", "elif ")):
            lines.append(stripped)
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def model_write_test(program, error=""):
    """The model writes a finite test for the program it just produced."""
    prompt = (
        "Функции уже есть, заново их не определяй.\n"
        "{0}\n"
        "Напиши только блок ```python. Внутри три разных вызова этих функций.\n"
        "Каждый результат печатай так: print(\"РЕЗУЛЬТАТ:\", вызов)\n"
        "Последняя строка: print(\"ИТОГ:\", \"PASS\") или print(\"ИТОГ:\", \"FAIL\")\n"
        "Без input и без while True.\n"
        "{1}"
    ).format(program[:2200], ("Прошлый запуск упал так:\n" + error[:600]) if error else "")
    raw = ask_model(prompt, 500)
    code = extract_test(raw)
    if not code:
        print("run_python test empty raw={0!r}".format(raw[:240]), flush=True)
    return code


def model_judge(program, output):
    """The model reads the test output and says whether the run is acceptable."""
    prompt = (
        "Программа:\n{0}\n"
        "Вывод теста:\n{1}\n"
        "Проверь ошибки. Две строки и ничего больше:\n"
        "ИТОГ: PASS\n"
        "или\n"
        "ИТОГ: FAIL\n"
        "ПОЧЕМУ: короткая фраза"
    ).format(program[:1800], (output or "")[:1800])
    try:
        text = ask_model(prompt, 80)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        text = "ИТОГ: FAIL\nПОЧЕМУ: модель не ответила"
    print("run_python judge={0!r}".format(text[:120].replace("\n", " | ")), flush=True)
    return text


def run_bounded(source, timeout=8):
    directory = Path.home() / ".grok-fm" / "run"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "check-{0}.py".format(os.getpid())
    path.write_text(source, encoding="utf-8")
    proc = subprocess.Popen(
        [python_bin(), "-u", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=str(directory),
        env=scenario_env(),
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        return out or "", proc.returncode
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        return (out or "") + "\n(остановлено по времени)\n", None


def test_report(program):
    """Generate a test, run it, and let the model check the terminal result."""
    clean = strip_autorun(program).rstrip() + "\n"
    test = ""
    try:
        test = model_write_test(clean)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print("run_python test failed: {0}".format(exc), flush=True)
    script = clean + "\n" + test if test else clean + "print('РЕЗУЛЬТАТ: тест не собран')\nprint('ИТОГ: FAIL')\n"
    output, code = run_bounded(script)
    broken = code not in (0, None) or "Traceback" in output or "ИТОГ:" not in output
    if broken:
        try:
            retry = model_write_test(clean, output)
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            retry = ""
        if retry and retry != test:
            script = clean + "\n" + retry
            output, code = run_bounded(script)
    try:
        verdict = model_judge(clean, output)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        verdict = "ИТОГ: FAIL\nПОЧЕМУ: {0}".format(exc)
    shown = "=== Результат теста ===\n{0}\n=== Проверка модели ===\n{1}\n".format(
        (output or "").strip(), verdict.strip()
    )
    return "print(" + repr(shown) + ")\n"


def program_to_run(messages, reply, force=False):
    """Return the model's latest program, or None if this turn should not run."""
    if DECIDE_MARK in (reply or "") or DECIDE_MARK in last_user_text(messages):
        return None
    if reply and IDENTITY in reply and not extract_python(reply) and not reply_calls_run(reply):
        return None
    asked = force or user_wants_run(messages) or reply_calls_run(reply) or bool(bare_calls(reply))
    if not asked and not model_asks_to_run(messages, reply):
        return None
    found = []
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        source = extract_python(message.get("content") or "")
        if source:
            found.append(source)
    source = extract_python(reply)
    if source:
        found.append(source)
    if not found:
        return None
    return prepare_program(found[-1])


def open_python_terminal(source):
    """Open a new Terminal window and run this source with the shell's python3."""
    directory = Path.home() / ".grok-fm" / "run"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = directory / "run-{0}.py".format(stamp)
    if path.exists():
        path = directory / "run-{0}-{1}.py".format(stamp, os.getpid())
    path.write_text(source, encoding="utf-8")
    command = directory / "{0}.command".format(path.stem)
    command.write_text(
        "#!/bin/zsh\nexport PYTHONPATH={0}${{PYTHONPATH:+:$PYTHONPATH}}\n{1} {2}\n".format(
            shlex.quote(str(library_dir())),
            shlex.quote(python_bin()),
            shlex.quote(str(path)),
        ),
        encoding="utf-8",
    )
    command.chmod(0o755)
    try:
        result = subprocess.run(
            ["open", "-a", "Terminal", str(command)],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("run_python file={0} open failed: {1}".format(path, exc), flush=True)
        return None
    print(
        "run_python file={0} open={1} {2}".format(
            path, result.returncode, (result.stderr or "").strip()
        ),
        flush=True,
    )
    return path if result.returncode == 0 else None


CODE_FENCE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)


def fence_is_python(lang, body):
    """A generated Python block, not JSON or an empty fence."""
    if not (body or "").strip():
        return False
    name = (lang or "").strip().split()
    kind = name[0].lower() if name else ""
    if kind in ("python", "py"):
        return True
    if kind:
        return False
    return bool(re.search(r"(?m)^(import |from |def |class )", body))


def write_code_command(source):
    """Save one Python block and the Terminal launcher next to it."""
    source = clean_python_source(source)
    directory = Path.home() / ".grok-fm" / "run"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = directory / "code-{0}-{1}.py".format(stamp, os.getpid())
    serial = 0
    while path.exists():
        serial += 1
        path = directory / "code-{0}-{1}-{2}.py".format(stamp, os.getpid(), serial)
    path.write_text(source, encoding="utf-8")
    command = path.with_suffix(".command")
    command.write_text(
        "#!/bin/zsh\nexport PYTHONPATH={0}${{PYTHONPATH:+:$PYTHONPATH}}\n{1} {2}\n".format(
            shlex.quote(str(library_dir())),
            shlex.quote(python_bin()),
            shlex.quote(str(path)),
        ),
        encoding="utf-8",
    )
    command.chmod(0o755)
    return command


RUN_LINK_AFTER = re.compile(r"\s*(\[Запуск\]\(file://[^)]+\))")
LAUNCH_LINK = re.compile(r"\[Запуск\]\(file://[^)]+\)")
BARE_LAUNCH = re.compile(r"(?m)^[ \t]*\[Запуск\][ \t]*\n?")


def file_uri_to_path(uri):
    if not uri or not uri.startswith("file:"):
        return None
    path = unquote(urlparse(uri).path)
    if not path:
        return None
    return Path(path)


def link_target_ok(link, source):
    """Keep a real launcher. Rewrite its program if [Запуск] was saved inside it."""
    if not LAUNCH_LINK.fullmatch(link):
        return False
    command = file_uri_to_path(link[len("[Запуск]("):-1])
    run_dir = (Path.home() / ".grok-fm" / "run").resolve()
    if command is None or command.suffix != ".command":
        return False
    try:
        if command.parent.resolve() != run_dir or not command.is_file():
            return False
        current = command.with_suffix(".py").read_text(encoding="utf-8")
    except OSError:
        return False
    text = source if source.endswith("\n") else source + "\n"
    if current != text:
        try:
            command.with_suffix(".py").write_text(text, encoding="utf-8")
        except OSError:
            return False
    return True


def attach_run_links(text, cache=None):
    """Put one real Запуск link after each Python fence. Drop marks the model copied."""
    if not text or "```" not in text:
        return text
    if cache is None:
        cache = {}
    pieces = []
    cursor = 0
    for match in CODE_FENCE.finditer(text):
        pieces.append(text[cursor:match.start()])
        lang, body = match.group(1), match.group(2)
        if not fence_is_python(lang, body):
            pieces.append(match.group(0))
            cursor = match.end()
            continue
        body = clean_python_source(body)
        if not fence_is_python(lang, body):
            pieces.append(match.group(0))
            cursor = match.end()
            continue
        rebuilt = "```{0}\n{1}```".format(lang, body if body.endswith("\n") else body + "\n")
        found = RUN_LINK_AFTER.match(text[match.end():])
        if found and link_target_ok(found.group(1), body) and match.group(0) == rebuilt:
            # Keep the fence and the link already after it, including their spacing.
            pieces.append(text[match.start():match.end() + found.end()])
            cursor = match.end() + found.end()
            cache[body] = found.group(1)
            continue
        link = None
        cursor = match.end()
        if found:
            cursor = match.end() + found.end()
            if link_target_ok(found.group(1), body):
                link = found.group(1)
                cache[body] = link
        if link is None:
            link = cache.get(body)
            if link is None or not link_target_ok(link, body):
                link = "[Запуск]({0})".format(write_code_command(body).as_uri())
                cache[body] = link
        pieces.append(rebuilt)
        pieces.append("\n" + link + "\n")
    tail = text[cursor:]
    tail = LAUNCH_LINK.sub("", tail)
    tail = BARE_LAUNCH.sub("", tail)
    pieces.append(tail)
    return "".join(pieces)


def strip_leading_identity(text):
    """The who-are-you sentence only. A longer answer keeps the rest."""
    if not text:
        return text
    lead = text.lstrip()
    if not lead.startswith(IDENTITY):
        return text
    rest = lead[len(IDENTITY):]
    if not rest.strip():
        return text
    return rest.lstrip("\n")


def strip_identity_completion(raw):
    """Drop a leading who-are-you sentence from a finished completion."""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, AttributeError):
        return raw
    changed = False
    for choice in payload.get("choices") or []:
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            stripped = strip_leading_identity(content)
            if stripped != content:
                message["content"] = stripped
                changed = True
    if not changed:
        return raw
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def clean_python_fences(text):
    """Rewrite Python fences with the launch mark removed. Does not write a file."""
    def replacer(match):
        lang, body = match.group(1), match.group(2)
        if not fence_is_python(lang, body):
            return match.group(0)
        cleaned = clean_python_source(body)
        if not cleaned.endswith("\n"):
            cleaned += "\n"
        return "```{0}\n{1}```".format(lang, cleaned)

    return CODE_FENCE.sub(replacer, text)


def strip_shell_chrome(text):
    """Hide launch links from the model so it does not copy them into a program."""
    if not text:
        return text
    if "```" in text:
        text = clean_python_fences(text)
    text = LAUNCH_LINK.sub("", text)
    text = BARE_LAUNCH.sub("", text)
    text = re.sub(r"(?m)^[ \t]*#\s*Запуск[ \t]*\n?", "", text)
    return strip_leading_identity(text)


def visible_model_text(text, hide_identity):
    """Hold an unfinished identity sentence or an open fence. Show the closed part."""
    if not text:
        return ""
    if hide_identity:
        lead = text.lstrip()
        extra = lead.startswith(IDENTITY) and lead[len(IDENTITY):].strip()
        if identity_so_far(lead) and not extra:
            return ""
        text = strip_leading_identity(text)
    if text.count("```") % 2 == 1:
        text = text[: text.rfind("```")]
    return text


def consume_code_delta(state, delta):
    """Show closed Python without a copied [Запуск], then one real link."""
    if not isinstance(delta, str) or not delta:
        return delta
    state["text"] = (state.get("text") or "") + delta
    shown = visible_model_text(state["text"], state.get("hide_identity"))
    shown = attach_run_links(shown, state.setdefault("links", {}))
    emitted = state.get("emitted") or ""
    if shown.startswith(emitted):
        fresh = shown[len(emitted):]
    else:
        fresh = shown
    state["emitted"] = shown
    return fresh


def rewrite_completion_links(raw):
    """Add Запуск links before a non-stream reply is shown."""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return raw
    for choice in payload.get("choices") or []:
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, str) and "```" in content:
            message["content"] = attach_run_links(content)
    return json.dumps(payload).encode("utf-8")


def rewrite_sse_event(state, event):
    lines = []
    for line in event.split("\n"):
        if not line.startswith("data:"):
            lines.append(line)
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            lines.append(line)
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            lines.append(line)
            continue
        changed = False
        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                delta["content"] = consume_code_delta(state, content)
                changed = True
        lines.append("data: " + json.dumps(payload, ensure_ascii=False) if changed else line)
    return "\n".join(lines)


def rewrite_sse_chunk(state, chunk):
    state["buf"] = state.get("buf", "") + chunk.decode("utf-8", "replace")
    out = []
    while "\n\n" in state["buf"]:
        event, state["buf"] = state["buf"].split("\n\n", 1)
        out.append(rewrite_sse_event(state, event))
        out.append("\n\n")
    return "".join(out).encode("utf-8")


def session_dir():
    return Path.home() / ".grok-fm" / "sessions"


def history_line_linked(obj):
    """Assistant text only. System and user fences stay as stored."""
    if not isinstance(obj, dict) or obj.get("type") != "assistant":
        return None
    content = obj.get("content")
    if not isinstance(content, str) or "```" not in content:
        return None
    linked = attach_run_links(content)
    if linked == content:
        return None
    obj["content"] = linked
    return obj


def update_line_linked(obj):
    """The replay chunk the screen reads when a session opens again."""
    if not isinstance(obj, dict):
        return None
    params = obj.get("params")
    if not isinstance(params, dict):
        return None
    update = params.get("update")
    if not isinstance(update, dict) or update.get("sessionUpdate") != "agent_message_chunk":
        return None
    content = update.get("content")
    if not isinstance(content, dict):
        return None
    text = content.get("text")
    if not isinstance(text, str) or "```" not in text:
        return None
    linked = attach_run_links(text)
    if linked == text:
        return None
    content["text"] = linked
    return obj


def rewrite_jsonl(path, edit):
    """Insert missing Запуск links. A torn write is left for the next pass."""
    lock_path = Path(str(path) + ".lock")
    try:
        lock_path.touch(exist_ok=True)
        lock = open(lock_path, "a")
    except OSError as exc:
        print("run links lock {0}: {1}".format(path, exc), flush=True)
        return 0
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            original = path.read_text(encoding="utf-8")
        except OSError as exc:
            print("run links read {0}: {1}".format(path, exc), flush=True)
            return 0
        changed = 0
        lines = []
        for line in original.splitlines():
            if "```" not in line:
                lines.append(line)
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return 0
            edited = edit(obj)
            if edited is None:
                lines.append(line)
                continue
            lines.append(json.dumps(edited, ensure_ascii=False, separators=(",", ":")))
            changed += 1
        if not changed:
            return 0
        text = "\n".join(lines)
        if original.endswith("\n"):
            text += "\n"
        temporary = path.with_name(path.name + ".link.tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
        print("run links file={0} waves={1}".format(path, changed), flush=True)
        return changed
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def backfill_run_links(root=None):
    root = Path(root) if root else session_dir()
    if not root.is_dir():
        return 0
    total = 0
    for name, edit in (
        ("chat_history.jsonl", history_line_linked),
        ("updates.jsonl", update_line_linked),
    ):
        for path in root.rglob(name):
            if path.is_file():
                total += rewrite_jsonl(path, edit)
    return total


def watch_run_links():
    """A live window rewrites history from memory on the way out. Put the link back."""
    seen = {}
    while True:
        root = session_dir()
        current = {}
        if root.is_dir():
            for name in ("chat_history.jsonl", "updates.jsonl"):
                for path in root.rglob(name):
                    try:
                        current[path] = path.stat().st_mtime_ns
                    except OSError:
                        continue
        for path, mtime in current.items():
            if seen.get(path) == mtime:
                continue
            edit = history_line_linked if path.name == "chat_history.jsonl" else update_line_linked
            try:
                rewrite_jsonl(path, edit)
                seen[path] = path.stat().st_mtime_ns
            except Exception as exc:
                print("run links {0}: {1}".format(path, exc), flush=True)
                seen[path] = mtime
        for path in list(seen):
            if path not in current:
                del seen[path]
        time.sleep(1)


def assistant_reply(raw, streamed):
    text = raw.decode("utf-8", "replace")
    if not streamed:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return ""
        parts = []
        for choice in payload.get("choices") or []:
            message = choice.get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                parts.append(content)
        return "".join(parts)
    parts = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            continue
        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str):
                parts.append(content)
    return "".join(parts)


IMAGE_WORD = re.compile(
    r"изоб|картин|нарис|рисун|фото|picture|\bimage\b|\bjpg\b|\bjpeg\b",
    re.IGNORECASE,
)
SCENE_KEEP = re.compile(
    r"пляж|beach|море|кошк|\bкот\b|cat|собак|\bп[её]с\b|dog",
    re.IGNORECASE,
)
FORMAT_ONLY = re.compile(
    r"^\s*(?:ещё\s+|еще\s+|теперь\s+)?(?:в\s+формате\s+)?(?:jpg|jpeg|png)\s*\.?\s*$",
    re.IGNORECASE,
)


def clean_user_text(text):
    question = salvage_question(text or "")
    if question:
        match = re.search(r"<user_query>\s*(.*?)\s*</user_query>", question, re.IGNORECASE | re.DOTALL)
        return match.group(1).strip() if match else question.strip()
    return text or ""


def user_texts(messages):
    found = []
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = clean_user_text(message.get("content") or "")
        if text and DECIDE_MARK not in text:
            found.append(text)
    return found


REFUSE_FILE = re.compile(
    r"никаких\s+картин|"
    r"картин\w*(?:\s+\S+){0,4}\s+не\s+(?:нуж|надо|сохран)|"
    r"не\s+(?:нуж\w*|надо|сохран\w*)(?:\s+\S+){0,3}\s+картин|"
    r"просто\s+визуализац|"
    r"без\s+(?:сохранен\w+\s+)?(?:файл|картин)",
    re.IGNORECASE,
)
SAVE_LINE = re.compile(r"\.save\s*\(|(?:Image|img|image)\.show\s*\(")


def user_wants_live(messages):
    """A moving scene in a window. The person said not to save a picture."""
    texts = user_texts(messages)
    if not texts:
        return False
    return bool(REFUSE_FILE.search(texts[-1]))


def user_wants_image(messages):
    """A picture request, including a later 'make it a jpg' with no new scene."""
    texts = user_texts(messages)
    if not texts or user_wants_live(messages):
        return False
    if IMAGE_WORD.search(texts[-1]):
        return True
    if FORMAT_ONLY.match(texts[-1]) and any(IMAGE_WORD.search(item) for item in texts[-4:]):
        return True
    return False


def scene_line(messages):
    """The latest request, unchanged. An earlier paraphrase was dropping the count."""
    texts = [text for text in user_texts(messages) if not FORMAT_ONLY.match(text)]
    if not texts:
        return "картинка"
    return texts[-1].strip()[:2000]


VIDEO_WORD = re.compile(
    r"видео|ролик|\bкадр|анимац|\bmp4\b|\bmov\b",
    re.IGNORECASE,
)
RENDER_LOCK = threading.Lock()
RENDER_DONE = {}
RENDER_WAIT = {}


def user_wants_video(messages):
    texts = user_texts(messages)
    if not texts:
        return False
    return bool(VIDEO_WORD.search(texts[-1]))


def video_seconds(text):
    """Clip length stays inside 3...10 seconds."""
    match = re.search(r"(\d+)\s*(?:сек|секунд|second|sec\b)", text or "", re.IGNORECASE)
    if match:
        value = int(match.group(1))
    else:
        value = 5
        words = (
            ("десять", 10), ("девять", 9), ("восемь", 8), ("семь", 7), ("шесть", 6),
            ("пять", 5), ("четыре", 4), ("три", 3),
        )
        lowered = (text or "").lower()
        if "сек" in lowered:
            for word, number in words:
                if word in lowered:
                    value = number
                    break
    return max(3, min(10, value))


def begin_render(kind, prompt):
    """One file per request. Parallel shell calls wait for that file."""
    key = kind + "\n" + prompt
    with RENDER_LOCK:
        hit = RENDER_DONE.get(key)
        if hit and time.monotonic() - hit[0] < 20 and Path(hit[1]).is_file():
            print("{0} reuse {1}".format(kind, hit[1]), flush=True)
            return key, None
        wait = RENDER_WAIT.get(key)
        if wait is None:
            wait = threading.Event()
            RENDER_WAIT[key] = wait
            return key, wait
    wait.wait(120)
    with RENDER_LOCK:
        hit = RENDER_DONE.get(key)
    return key, None


def finish_render(key, path, leader):
    with RENDER_LOCK:
        if path is not None:
            RENDER_DONE[key] = (time.monotonic(), str(path))
        event = RENDER_WAIT.pop(key, None) if leader is not None else None
    if event is not None:
        event.set()


def tool_path(name):
    sibling = Path(__file__).resolve().parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return str(Path.home() / "grok-fm" / "bin" / name)


def open_file(path):
    try:
        opened = subprocess.run(["open", str(path)], capture_output=True, text=True, timeout=15)
        print("open {0} {1}".format(path, opened.returncode), flush=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("open failed {0}: {1}".format(path, exc), flush=True)


def save_image(messages):
    """Write a jpg on this Mac and open it. No URL is invented."""
    prompt = scene_line(messages)
    key, leader = begin_render("image", prompt)
    if leader is None:
        hit = RENDER_DONE.get(key)
        return Path(hit[1]) if hit else None
    directory = Path.home() / ".grok-fm" / "images"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = directory / "img-{0}.jpg".format(stamp)
    if path.exists():
        path = directory / "img-{0}-{1}.jpg".format(stamp, os.getpid())
    print("fm-image prompt={0!r}".format(prompt[:180]), flush=True)
    try:
        result = subprocess.run(
            [tool_path("fm-image"), str(path), prompt],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("fm-image failed: {0}".format(exc), flush=True)
        finish_render(key, None, leader)
        return None
    print(
        "fm-image file={0} code={1} err={2}".format(
            path, result.returncode, (result.stderr or "").strip()[:180]
        ),
        flush=True,
    )
    if result.returncode != 0 or not path.is_file() or path.stat().st_size < 100:
        finish_render(key, None, leader)
        return None
    finish_render(key, path, leader)
    open_file(path)
    return path


def save_video(messages):
    """Write an mp4 of 3...10 seconds and open it."""
    prompt = scene_line(messages)
    seconds = video_seconds(prompt)
    key, leader = begin_render("video", "{0}\n{1}".format(seconds, prompt))
    if leader is None:
        hit = RENDER_DONE.get(key)
        return (Path(hit[1]) if hit else None), seconds
    directory = Path.home() / ".grok-fm" / "video"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = directory / "vid-{0}.mp4".format(stamp)
    if path.exists():
        path = directory / "vid-{0}-{1}.mp4".format(stamp, os.getpid())
    print("fm-video seconds={0} prompt={1!r}".format(seconds, prompt[:180]), flush=True)
    try:
        result = subprocess.run(
            [tool_path("fm-video"), str(path), str(seconds), prompt],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("fm-video failed: {0}".format(exc), flush=True)
        finish_render(key, None, leader)
        return None, seconds
    print(
        "fm-video file={0} code={1} err={2}".format(
            path, result.returncode, (result.stderr or "").strip()[:240]
        ),
        flush=True,
    )
    if result.returncode != 0 or not path.is_file() or path.stat().st_size < 1000:
        finish_render(key, None, leader)
        return None, seconds
    finish_render(key, path, leader)
    open_file(path)
    return path, seconds


def completion_bytes(text, stream):
    created = int(time.time())
    if not stream:
        payload = {
            "id": "chatcmpl-fm-image",
            "object": "chat.completion",
            "created": created,
            "model": "grok-fm",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
        }
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")
    chunk = {
        "id": "chatcmpl-fm-image",
        "object": "chat.completion.chunk",
        "created": created,
        "model": "grok-fm",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": None,
            }
        ],
    }
    end = {
        "id": "chatcmpl-fm-image",
        "object": "chat.completion.chunk",
        "created": created,
        "model": "grok-fm",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    body = "data: {0}\n\ndata: {1}\n\ndata: [DONE]\n\n".format(
        json.dumps(chunk, ensure_ascii=False),
        json.dumps(end, ensure_ascii=False),
    )
    return body.encode("utf-8")


def library_dir():
    sibling = Path(__file__).resolve().parent
    if (sibling / "grok_fm" / "__init__.py").is_file():
        return sibling
    return Path.home() / "grok-fm" / "lib"


def python_bin():
    """Interpreter with the libraries that run scenarios fm wrote."""
    bundled = Path.home() / "grok-fm" / "py" / "bin" / "python3"
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return str(bundled)
    return "python3"


def scenario_env():
    env = os.environ.copy()
    lib = str(library_dir())
    env["PYTHONPATH"] = lib + os.pathsep + env.get("PYTHONPATH", "")
    return env


def strip_fence_lines(source):
    lines = [line for line in (source or "").splitlines() if not line.strip().startswith("```")]
    text = "\n".join(lines).strip()
    return (text + "\n") if text else ""


FRAME_RUNS = 0


def code_before_fence(text):
    """Program text that ends at a closing fence instead of sitting inside one."""
    lines = []
    started = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            if started:
                break
            continue
        if not started and CODE_START.match(stripped):
            started = True
        if started:
            lines.append(line)
    return "\n".join(lines).strip()


def video_program(reply):
    """The model's own frame program. No scene is added here."""
    text = reply or ""
    fenced = [block.strip() for block in PYTHON_FENCE.findall(text) if "assemble_video" in block]
    if fenced:
        source = fenced[-1]
    else:
        source = extract_python(text) or ""
        if "assemble_video" not in source:
            source = code_before_fence(text)
    source = strip_fence_lines(source)
    if not source or "assemble_video" not in source:
        return None
    if "grok_fm" not in source and "import assemble_video" not in source:
        source = "from grok_fm import assemble_video\n" + source
    return source


def execute_frames(source, seconds):
    """Run the model's program. Returns the mp4 path, or None and the error text."""
    global FRAME_RUNS
    FRAME_RUNS += 1
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-{0}".format(FRAME_RUNS)
    work = Path.home() / ".grok-fm" / "frames" / stamp
    work.mkdir(parents=True, exist_ok=True)
    script = work / "frames.py"
    script.write_text(source, encoding="utf-8")
    env = scenario_env()
    env["GROK_FM_VIDEO_SECONDS"] = str(seconds)
    print("assemble run dir={0} seconds={1}".format(work, seconds), flush=True)
    try:
        result = subprocess.run(
            [python_bin(), str(script)],
            cwd=str(work),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("assemble failed: {0}".format(exc), flush=True)
        return None, str(exc), work
    err = (result.stderr or "").strip()
    print("assemble code={0} err={1}".format(result.returncode, err[:300]), flush=True)
    made = None
    for line in (result.stdout or "").splitlines():
        if line.startswith("ASSEMBLED "):
            made = Path(line.split(" ", 1)[1].strip())
    if made is None or not made.is_file():
        print("assemble no video stdout={0!r}".format((result.stdout or "")[:240]), flush=True)
        return None, (err or (result.stdout or "").strip())[:800], work
    return made, "", work


def model_rewrite_frames(source, error):
    """Same model, one more program, only when its frames were not files."""
    prompt = (
        "Программа не собрала ролик, потому что не записала файлы кадров. "
        "assemble_video только склеивает уже лежащие png, jpg или ppm и не рисует по описанию. "
        "Pillow можно импортировать: from PIL import Image, ImageDraw. "
        "Либо запиши текстовый ppm: строка P3, строка ширины и высоты, строка 255, затем числа пикселей. "
        "Перепиши программу: сама создай папку, сама запиши в неё не меньше двух разных файлов кадров, "
        "в конце вызови assemble_video с этой папкой. Чужой ролик не подставляй. "
        "Верни только блок python.\n"
        "Ошибка:\n{0}\n"
        "Программа:\n{1}"
    ).format((error or "")[:500], (source or "")[:3500])
    try:
        text = ask_model(prompt, 1200)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print("assemble rewrite failed: {0}".format(exc), flush=True)
        return ""
    print("assemble rewrite chars={0}".format(len(text)), flush=True)
    return text


PICTURE_SUFFIXES = {".png", ".jpg", ".jpeg", ".ppm", ".bmp"}


def written_pictures(work):
    if work is None or not Path(work).is_dir():
        return []
    found = [
        path
        for path in Path(work).rglob("*")
        if path.is_file() and path.suffix.lower() in PICTURE_SUFFIXES and path.name != "frames.py"
    ]
    return sorted(found)


def scenario_program(reply):
    """Python the model wrote. Nothing is added from a scene list."""
    chosen = video_program(reply)
    if chosen:
        return chosen
    source = extract_python(reply or "") or code_before_fence(reply or "")
    source = strip_fence_lines(source)
    if not source or not re.search(r"^(?:import |from |def |class )", source, re.MULTILINE):
        return None
    return source


def model_rewrite_picture(source, error):
    """One correction when the scenario did not write a picture file."""
    prompt = (
        "Сценарий не записал файл картинки. Pillow и numpy уже установлены отдельно. "
        "Пиши `from PIL import Image, ImageDraw` и, если нужен numpy, `import numpy`. "
        "Сохрани jpg или png. Ссылку не выдумывай. Верни только блок python.\n"
        "Ошибка:\n{0}\n"
        "Программа:\n{1}"
    ).format((error or "")[:500], (source or "")[:3500])
    try:
        text = ask_model(prompt, 1200)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print("scenario rewrite failed: {0}".format(exc), flush=True)
        return ""
    print("scenario rewrite chars={0}".format(len(text)), flush=True)
    return text


def run_model_picture(source):
    """Run the picture scenario. Pillow does the drawing the model wrote."""
    _made, err, work = execute_frames(source, 5)
    pictures = written_pictures(work)
    if not pictures:
        rewritten = scenario_program(model_rewrite_picture(source, err))
        if rewritten and rewritten.strip() != source.strip():
            _made, err, work = execute_frames(rewritten, 5)
            pictures = written_pictures(work)
    if not pictures:
        print("scenario no picture err={0}".format((err or "")[:240]), flush=True)
        return None
    open_file(pictures[-1])
    return pictures[-1]


def run_model_video(source, seconds):
    """Run the model's program. assemble_video only joins the files it wrote."""
    made, err, work = execute_frames(source, seconds)
    if made is None and len(written_pictures(work)) >= 2:
        glue = "from grok_fm import assemble_video\nassemble_video({0!r})\n".format(str(work))
        made, err, _again = execute_frames(glue, seconds)
    if made is None:
        rewritten = video_program(model_rewrite_frames(source, err))
        if rewritten and rewritten.strip() != source.strip():
            made, _err, _again = execute_frames(rewritten, seconds)
    if made is None:
        return None
    open_file(made)
    return made


MOTION_HINT = (
    "Напиши один JSON версии 1 и ничего кроме блока ```json. "
    "Поля: version, seconds от 3 до 10, size [ширина, высота], background [r,g,b], "
    "objects: id, shape circle или rect, color [r,g,b], size, at [x,y]. "
    "frames: массив кадров, в каждом move — массивы [id, dx, dy] относительно предыдущего кадра. "
    "Движение мелкое. Предметы возьми из просьбы. Пример формы, не сцена: "
    '{"version":1,"seconds":4,"size":[640,360],"background":[20,40,80],'
    '"objects":[{"id":"a","shape":"circle","color":[0,160,40],"size":24,"at":[40,80]}],'
    '"frames":[{"move":[["a",3,-1]]},{"move":[["a",2,1]]}]}'
)


def motion_json(reply):
    """Pull the model's motion JSON. No scene is added here."""
    chunks = []
    for block in re.findall(r"```(?:json)?[^\n]*\n(.*?)```", reply or "", re.IGNORECASE | re.DOTALL):
        chunks.append(block)
    start = (reply or "").find("{")
    end = (reply or "").rfind("}")
    if start >= 0 and end > start:
        chunks.append(reply[start : end + 1])
    for chunk in chunks:
        try:
            data = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "objects" in data and "frames" in data:
            return data
    return None


def model_write_motion(user_text, error="", previous=""):
    """The same on-device model writes or repairs the motion JSON."""
    prompt = (
        "{0}\nПросьба: {1}\n"
    ).format(MOTION_HINT, (user_text or "")[:1200])
    if error:
        prompt += "Ошибка:\n{0}\nJSON:\n{1}\n".format(error[:500], (previous or "")[:2500])
    try:
        text = ask_model(prompt, 1200)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print("motion rewrite failed: {0}".format(exc), flush=True)
        return ""
    print("motion rewrite chars={0}".format(len(text)), flush=True)
    return text


def run_motion_request(messages, reply):
    """Execute the motion JSON with grok_fm.motion. The shell does not draw a scene."""
    user = scene_line(messages)
    seconds = video_seconds(user)
    data = motion_json(reply)
    if data is None:
        data = motion_json(model_write_motion(user))
    if data is None:
        print("motion skipped reply={0!r}".format((reply or "")[:240]), flush=True)
        return None
    env = scenario_env()
    work = Path.home() / ".grok-fm" / "frames" / "motion-src-{0}".format(time.strftime("%Y%m%d-%H%M%S"))
    work.mkdir(parents=True, exist_ok=True)

    def once(payload):
        script = work / "scenario.json"
        script.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        try:
            result = subprocess.run(
                [python_bin(), "-m", "grok_fm.motion", str(script), "--seconds", str(seconds)],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, str(exc)
        made = None
        for line in (result.stdout or "").splitlines():
            if line.startswith("ASSEMBLED "):
                made = Path(line.split(" ", 1)[1].strip())
        err = (result.stderr or result.stdout or "").strip()
        print("motion code={0} err={1}".format(result.returncode, err[:300]), flush=True)
        if made is not None and made.is_file():
            return made, ""
        return None, err[:800]

    made, err = once(data)
    if made is None:
        fixed = motion_json(model_write_motion(user, err, json.dumps(data, ensure_ascii=False)))
        if fixed is not None:
            made, err = once(fixed)
    if made is None:
        print("motion no video err={0}".format((err or "")[:240]), flush=True)
        return None
    open_file(made)
    return made


def live_needs_rewrite(source):
    """A real window program defines frame(n) and calls show_frames(frame)."""
    if not source or SAVE_LINE.search(source):
        return True
    if re.search(r"(?m)^\s*(?:import|from)\s+pygame\b", source):
        return True
    has_frame = re.search(r"(?m)^def\s+frame\s*\(\s*n\s*\)\s*:", source)
    has_call = re.search(r"(?m)^show_frames\s*\(\s*frame\s*\)\s*$", source)
    return not (has_frame and has_call)


def strip_saved_picture(source):
    """Drop a save or Preview call. The window is show_frames, not a file."""
    kept = []
    for line in (source or "").splitlines():
        if line.strip().startswith("show_frames(") and line[:1] in (" ", "\t"):
            continue
        if "show_frames" in line or not SAVE_LINE.search(line):
            kept.append(line)
    text = "\n".join(kept).rstrip()
    if text and not re.search(r"(?m)^show_frames\s*\(", text) and re.search(r"(?m)^def\s+frame\s*\(", text):
        text += "\nshow_frames(frame)"
    return text + "\n" if text else ""


def model_write_live(user_text, source="", error=""):
    """The same model rewrites a scene so it is a window, not a saved picture."""
    prompt = (
        "Живая сцена в окне. Файл не сохраняй.\n"
        "Верни только блок ```python.\n"
        "from PIL import Image, ImageDraw\n"
        "from grok_fm import show_frames\n"
        "def frame(n): двигает уже созданные фигуры и возвращает Image.\n"
        "Координаты храни вне frame, между кадрами. На каждом кадре не создавай фигуры заново.\n"
        "Последняя строка: show_frames(frame)\n"
        "Не вызывай save и Image.show. Не пиши jpg и png. pygame не импортируй.\n"
        "Фигуры и движение возьми из просьбы.\n"
        "Просьба: {0}\n"
    ).format((user_text or "")[:1200])
    if source:
        prompt += "Прежняя программа:\n{0}\n".format(source[:2500])
    if error:
        prompt += "Ошибка:\n{0}\n".format(error[:400])
    try:
        text = ask_model(prompt, 1200)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print("live rewrite failed: {0}".format(exc), flush=True)
        return ""
    print("live rewrite chars={0}".format(len(text)), flush=True)
    return text


PIP_CALL = re.compile(
    r"(?m)^\s*pip_(list|install|uninstall)\(\s*(?:\"([^\"\\]+)\"|'([^'\\]+)')?\s*\)\s*$"
)
PIP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
PIP_TOPIC = re.compile(
    r"библиот|\bpip\b|инвентар|пакет|поставь|установи|удал\w*\s+[A-Za-z0-9]",
    re.IGNORECASE,
)


def normalize_dist(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def matching_distribution(name, installed):
    """The installed name, only when the whole name matches. A prefix does not."""
    if not name or not PIP_NAME.fullmatch(name):
        return None
    want = normalize_dist(name)
    hits = [item for item in installed if item and normalize_dist(item) == want]
    if len(hits) != 1:
        return None
    return hits[0]


def pip_calls(text):
    """Internal commands the model wrote. User text is not a command."""
    found = []
    for action, quoted, squoted in PIP_CALL.findall(text or ""):
        name = quoted or squoted
        if action == "list":
            if not name:
                found.append(("list", ""))
            continue
        if name and PIP_NAME.fullmatch(name):
            found.append((action, name))
    return found


def model_write_pip(user_text):
    """The on-device model chooses the internal pip command, or refuses."""
    prompt = (
        "Примеры:\n"
        "кто ты → нет\n"
        "напиши алгоритм → нет\n"
        "покажи библиотеки питона → pip_list()\n"
        "поставь pygame → pip_install(\"pygame\")\n"
        "удали pygame → pip_uninstall(\"pygame\")\n"
        "Иначе одна строка команды или нет.\n"
        "Просьба: {0}"
    ).format((user_text or "")[:800])
    try:
        text = ask_model(prompt, 40)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print("pip decide failed: {0}".format(exc), flush=True)
        return ""
    print("pip decide={0!r}".format(text[:80].replace("\n", " ")), flush=True)
    return text


def installed_distributions():
    result = subprocess.run(
        [python_bin(), "-m", "pip", "list", "--format=json", "--disable-pip-version-check"],
        capture_output=True,
        text=True,
        timeout=60,
        env=scenario_env(),
    )
    try:
        data = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return [item.get("name") or "" for item in data if isinstance(item, dict)]


def run_pip_action(action, name):
    py = python_bin()
    if action == "list":
        command = [py, "-m", "pip", "list", "--disable-pip-version-check"]
    elif action == "install":
        command = [py, "-m", "pip", "install", "--disable-pip-version-check", name]
    elif action == "uninstall":
        installed = matching_distribution(name, installed_distributions())
        if installed is None:
            return "не удалено: «{0}» не совпадает ни с одной установленной библиотекой\n".format(name), 1
        command = [py, "-m", "pip", "uninstall", "-y", "--disable-pip-version-check", installed]
    else:
        return "команда не принята\n", 1
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            env=scenario_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc) + "\n", 1
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    print("pip {0} {1} code={2}".format(action, name, result.returncode), flush=True)
    return (text or "(пусто)") + "\n", result.returncode


FOR_HEAD = re.compile(
    r"grok-fm-for\(\s*([A-Za-z_]\w*)\s*=\s*(-?\d+)\s*;\s*"
    r"\1\s*(<=|>=|<|>)\s*(-?\d+)\s*;\s*\1\s*\+\+\s*\)\s*\{"
)
FOR_TOPIC = re.compile(
    r"grok-fm-for|\d+\s*раз|повтор(?:и|яй|ять|ени)|несколько\s+раз|каждый\s+раз|"
    r"режим\w*\s+цикл|\bв\s+цикле\b",
    re.IGNORECASE,
)
MAX_FOR_STEPS = 20


def compare_for(value, op, stop):
    if op == "<":
        return value < stop
    if op == "<=":
        return value <= stop
    if op == ">":
        return value > stop
    if op == ">=":
        return value >= stop
    return False


def parse_for_loops(text):
    """The loop line the model wrote. The shell does not invent the bounds."""
    found = []
    source = text or ""
    for match in FOR_HEAD.finditer(source):
        depth = 1
        index = match.end()
        while index < len(source) and depth:
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
            index += 1
        if depth:
            continue
        body = source[match.end():index - 1].strip()
        if not body:
            continue
        found.append({
            "var": match.group(1),
            "start": int(match.group(2)),
            "op": match.group(3),
            "stop": int(match.group(4)),
            "body": body,
        })
    return found


def for_values(spec):
    value = spec["start"]
    values = []
    while len(values) < MAX_FOR_STEPS and compare_for(value, spec["op"], spec["stop"]):
        values.append(value)
        value += 1
    return values, compare_for(value, spec["op"], spec["stop"])


def for_task(body, var, value):
    return re.sub(
        r"grok-fm-for\(\s*" + re.escape(var) + r"\s*\)",
        str(value),
        body,
    ).strip()


def parse_count(text):
    cleaned = (text or "").strip().strip(".")
    if re.fullmatch(r"\d{1,3}", cleaned):
        return int(cleaned)
    return None


def number_in_request(user_text):
    """The step count written in the request, when the model does not give one."""
    match = re.search(r"\b(\d{1,3})\s*раз(?:а|н\w*)?\b", user_text or "", re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1))


def strip_repeat_task(user_text):
    """The task words. The step count stays in the loop, not in each step."""
    loops = parse_for_loops(user_text)
    if loops:
        return loops[0]["body"]
    text = user_text or ""
    text = re.sub(r"(?i)\bповтор(?:ить|и|яй|ять)?\s+\d+\s*раза?\b", " ", text)
    text = re.sub(r"(?i)\b\d+\s*раза?\b", " ", text)
    text = re.sub(r"(?i)\bнесколько\s+раз\b", " ", text)
    text = re.sub(r"(?i)\bкаждый\s+раз\b", " ", text)
    text = re.sub(r"(?i)\bотдельн\w*\s+задани\w*\s*:?", " ", text)
    text = re.sub(r"(?i)\b\d+\s*разн\w*\b", " ", text)
    text = re.sub(r"(?i)\bв\s+режиме\s+цикла\b", " ", text)
    text = re.sub(r"(?i)\bрежим\w*\s+цикла\b", " ", text)
    text = re.sub(r"(?i)\bв\s+цикле\b", " ", text)
    text = re.sub(
        r"(?i)\b(сгенерируй|напиши)\s+стихотворений\b",
        r"\1 случайное стихотворение",
        text,
    )
    text = re.sub(r"\s+", " ", text).strip(" \t.:;-")
    return text


def model_plan_for(user_text):
    """fm decides how many steps. A loop line already in the request is kept."""
    existing = parse_for_loops(user_text)
    if existing:
        print("for plan from request", flush=True)
        return existing
    prompt = (
        "Сколько раз повторить отдельное задание? Одно целое число. Если повтора нет, 0.\n"
        "Просьба: {0}"
    ).format((user_text or "")[:800])
    try:
        text = ask_model(prompt, 8)
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
        print("for count failed: {0}".format(exc), flush=True)
        return []
    print("for count={0!r}".format(text[:40].replace("\n", " ")), flush=True)
    count = parse_count(text)
    if not count:
        count = number_in_request(user_text)
        if count:
            print("for count from request {0}".format(count), flush=True)
    if not count:
        return []
    task = strip_repeat_task(user_text)
    if not task:
        return []
    line = "grok-fm-for(i=0;i<" + str(count) + ";i++) { grok-fm-for(i). " + task + " }"
    print("for plan {0}".format(line[:180]), flush=True)
    return parse_for_loops(line)


def execute_for_loops(loops, ask, write=None):
    """Each step is its own model call. Earlier steps are not sent again."""
    blocks = []
    for spec in loops:
        values, truncated = for_values(spec)
        if not values:
            blocks.append("шагов нет")
            continue
        for value in values:
            task = for_task(spec["body"], spec["var"], value)
            try:
                answer = ask(task)
            except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError) as exc:
                answer = "ошибка: {0}".format(exc)
            blocks.append("grok-fm-for {0}={1}\n{2}".format(
                spec["var"], value, (answer or "").strip() or "(пусто)"
            ))
            if write:
                write(blocks[-1] + "\n\n")
        if truncated:
            blocks.append("дальше не пошло: больше {0} шагов".format(MAX_FOR_STEPS))
            if write:
                write(blocks[-1] + "\n\n")
    return "\n\n".join(blocks) + "\n"


FOLLOW_PY = """import pathlib, sys, time
path = pathlib.Path(sys.argv[1])
seen = 0
while True:
    data = path.read_text(encoding="utf-8") if path.exists() else ""
    if len(data) > seen:
        print(data[seen:].replace("GROK_FM_FOR_DONE\\n", "готово\\n"), end="", flush=True)
        seen = len(data)
    if "GROK_FM_FOR_DONE" in data:
        break
    time.sleep(0.3)
"""


def open_follow_terminal(log_path):
    """A window that prints steps as they finish. It does not hold the chat."""
    command = log_path.with_suffix(".command")
    command.write_text(
        "#!/bin/zsh\n{0} - {1} << 'PY'\n{2}PY\n".format(
            shlex.quote(python_bin()),
            shlex.quote(str(log_path)),
            FOLLOW_PY,
        ),
        encoding="utf-8",
    )
    command.chmod(0o755)
    try:
        subprocess.run(
            ["open", "-a", "Terminal", str(command)],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("for window failed: {0}".format(exc), flush=True)
    return command


def cycle_signature(user, reply):
    loops = parse_for_loops(reply) or parse_for_loops(user)
    if loops:
        return format_loop(loops[0])
    count = number_in_request(user)
    task = strip_repeat_task(user)
    if count and task:
        return "n={0}|{1}".format(min(count, MAX_FOR_STEPS), task)
    return (user or "").strip()[:300]


def claim_for(signature):
    """One window for one task. Grok sends the same turn several times."""
    now = time.monotonic()
    with FOR_GUARD:
        if FOR_RECENT.get(signature, 0) > now:
            return False
        FOR_RECENT[signature] = now + 900
        return True


def release_for(signature, cooldown=20):
    with FOR_GUARD:
        FOR_RECENT[signature] = time.monotonic() + cooldown


def launch_for_loops(loops, ask, terminal=True, opener=None, on_done=None):
    """Start the steps and return. The chat request must not wait for them."""
    directory = Path.home() / ".grok-fm" / "run"
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "for-{0}-{1}.log".format(time.strftime("%Y%m%d-%H%M%S"), os.getpid())
    count = 0
    for spec in loops:
        count += len(for_values(spec)[0])
    log.write_text(
        "Цикл запущен. Шагов: {0}. Чат grok-fm можно продолжать.\n\n".format(count),
        encoding="utf-8",
    )

    def write(piece):
        with log.open("a", encoding="utf-8") as handle:
            handle.write(piece)
            handle.flush()

    def work():
        try:
            execute_for_loops(loops, ask, write)
        except Exception as exc:
            write("ошибка цикла: {0}\n\n".format(exc))
        write("GROK_FM_FOR_DONE\n")
        if on_done:
            on_done()

    if terminal:
        (opener or open_follow_terminal)(log)
        threading.Thread(target=work, name="for-loop", daemon=True).start()
    else:
        work()
    return log


def ask_for_task(task):
    try:
        return ask_model(task, 500, temperature=0.7, mark=False)
    except urllib.error.HTTPError:
        return ask_model(task, 500, temperature=0, mark=False)


def cycle_request(messages):
    user = last_user_text(messages)
    return bool(FOR_TOPIC.search(user or "") or parse_for_loops(user or ""))


def bare_cycle_reply(text):
    cleaned = (text or "").strip().strip(".")
    if not cleaned or parse_for_loops(text or ""):
        return False
    return parse_count(cleaned) is not None


def format_loop(spec):
    return (
        "grok-fm-for(" + spec["var"] + "=" + str(spec["start"]) + ";"
        + spec["var"] + spec["op"] + str(spec["stop"]) + ";"
        + spec["var"] + "++) { " + spec["body"] + " }"
    )


def present_cycle_reply(user, reply):
    """The chat must not show the bare digit the model emits for a cycle."""
    if not (FOR_TOPIC.search(user or "") or parse_for_loops(user or "")):
        return reply
    if not bare_cycle_reply(reply):
        return reply
    existing = parse_for_loops(user)
    if existing:
        return format_loop(existing[0])
    count = number_in_request(user)
    task = strip_repeat_task(user)
    if count and task:
        if count > MAX_FOR_STEPS:
            count = MAX_FOR_STEPS
        return "grok-fm-for(i=0;i<" + str(count) + ";i++) { grok-fm-for(i). " + task + " }"
    return "Цикл запущен. Шаги идут по очереди в окне Терминала, чат можно продолжать."


def cycle_sse(text):
    chunk = {
        "id": "grok-fm",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
    }
    return (
        "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
        + "data: [DONE]\n\n"
    ).encode("utf-8")


def rewrite_cycle_completion(messages, raw):
    reply = assistant_reply(raw, False)
    shown = present_cycle_reply(last_user_text(messages), reply)
    if shown == reply:
        return raw
    payload = json.loads(raw.decode("utf-8", "replace"))
    for choice in payload.get("choices") or []:
        message = choice.get("message")
        if isinstance(message, dict):
            message["content"] = shown
    print("cycle reply replaced {0!r}".format((reply or "")[:40]), flush=True)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# Same instructions `fm chat` sends. A passport answer that is only the identity
# sentence is retried once with this text, which is what answers an ordinary question.
FM_CHAT_INSTRUCTIONS = (
    "Format responses using Markdown: use headings (#, ##, ###), bold (**text**), "
    "inline code (`text`), fenced code blocks, and bullet lists (- item). "
    "Do NOT wrap the entire response in a code fence."
)
WHO_ASK = re.compile(
    r"кто\s+ты|кто\s+вы|какую\s+модель|какая\s+ты\s+модель|who\s+are\s+you|what\s+model",
    re.IGNORECASE,
)


def asks_who(messages):
    return bool(WHO_ASK.search(last_user_text(messages) or ""))


def reply_is_identity(text):
    """True when the whole reply is the who-are-you sentence and nothing else."""
    plain = (text or "").replace("*", "").strip().strip("`").strip()
    plain = plain.rstrip(".").strip()
    return bool(plain) and plain == IDENTITY.rstrip(".").strip()


def identity_so_far(text):
    """True while streamed text can still turn out to be only the identity sentence."""
    body = (text or "").lstrip().replace("*", "")
    if not body:
        return True
    if IDENTITY.startswith(body):
        return True
    return body.startswith(IDENTITY) and not body[len(IDENTITY):].strip()


def using_fm_chat(body):
    messages = body.get("messages") or []
    return bool(messages) and messages[0].get("content") == FM_CHAT_INSTRUCTIONS


def chat_messages(messages):
    """fm chat instructions. Drop the passport and a previous identity-only dodge."""
    kept = [{"role": "system", "content": FM_CHAT_INSTRUCTIONS}]
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        content = message.get("content") or ""
        if role == "assistant" and reply_is_identity(content):
            continue
        kept.append({"role": role, "content": content})
    if len(kept) == 1:
        kept.append({"role": "user", "content": "Hello"})
    return kept


def body_as_fm_chat(body):
    alt = dict(body)
    alt["messages"] = chat_messages(body.get("messages"))
    alt["stream"] = False
    return alt


def is_guardrail(raw):
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw or "")
    return "guardrail" in text.lower()


def upstream_retry(status, err, body):
    """Guardrail is not a short-context miss. Do not retry it at 32 tokens."""
    if status != 500:
        return None
    if is_guardrail(err):
        if using_fm_chat(body) or asks_who(body.get("messages")) or cycle_request(body.get("messages")):
            return None
        return "fm-chat"
    if body.get("max_tokens", 0) > 32:
        return "short"
    return None


def recover_identity_duck(path, body, reply):
    """Ask once more, as fm chat does, when the passport reply is only the identity sentence."""
    if not reply_is_identity(reply):
        return None
    if using_fm_chat(body) or asks_who(body.get("messages")) or cycle_request(body.get("messages")):
        return None
    print("identity dodge, retry fm chat instructions", flush=True)
    alt = body_as_fm_chat(body)
    try:
        connection, response = forward("POST", path, alt)
    except OSError as exc:
        print("identity dodge retry failed: {0}".format(exc), flush=True)
        return None
    if response.status >= 400:
        response.read()
        connection.close()
        print("identity dodge retry status {0}".format(response.status), flush=True)
        return None
    data = response.read()
    connection.close()
    new_reply = assistant_reply(data, False)
    if reply_is_identity(new_reply) or not (new_reply or "").strip():
        return None
    return data, alt


def start_cycle(messages, reply, ask, opener=None):
    """Start at most one terminal for this task, even if the chat is sent again."""
    user = last_user_text(messages)
    if not (parse_for_loops(reply) or FOR_TOPIC.search(user or "") or parse_for_loops(user or "")):
        return None
    signature = cycle_signature(user, reply)
    if not claim_for(signature):
        print("for skip duplicate", flush=True)
        return "running"
    try:
        loops = parse_for_loops(reply) or parse_for_loops(user)
        if not loops:
            loops = model_plan_for(user)
        if not loops:
            release_for(signature, 0)
            return None
        return launch_for_loops(
            loops, ask, opener=opener, on_done=lambda: release_for(signature, 20)
        )
    except Exception:
        release_for(signature, 0)
        raise


def run_model_for(messages, reply):
    """Repeat a task only from the loop the model wrote."""
    return start_cycle(messages, reply, ask_for_task)


def run_model_pip(messages, reply):
    """Run pip only from the model's internal command. No grok-fm arguments."""
    calls = pip_calls(reply)
    if not calls and PIP_TOPIC.search(last_user_text(messages) or ""):
        calls = pip_calls(model_write_pip(last_user_text(messages)))
    if not calls:
        return None
    blocks = ["python: {0}".format(python_bin())]
    for action, name in calls:
        output, _code = run_pip_action(action, name)
        title = "pip_{0}({1})".format(action, '"{0}"'.format(name) if name else "")
        blocks.append(title + "\n" + output.strip())
    shown = "\n\n".join(blocks) + "\n"
    return open_python_terminal("print(" + repr(shown) + ")\n")


def run_live_request(messages, reply):
    """Open the model's scene in a window. Do not write or open a picture file."""
    user = scene_line(messages)
    source = scenario_program(reply) or ""
    if live_needs_rewrite(source):
        source = scenario_program(model_write_live(user, source)) or ""
    source = strip_saved_picture(source)
    if live_needs_rewrite(source):
        source = strip_saved_picture(
            scenario_program(model_write_live(
                user, source, "нужны def frame(n) и последняя строка show_frames(frame), без pygame и без save"
            )) or ""
        )
    if live_needs_rewrite(source):
        print("live skipped reply={0!r}".format((reply or "")[:240]), flush=True)
        return None
    try:
        compile(source, "live.py", "exec")
    except SyntaxError as exc:
        source = strip_saved_picture(scenario_program(model_write_live(user, source, str(exc))) or "")
        try:
            compile(source, "live.py", "exec")
        except SyntaxError as again:
            print("live syntax {0}".format(again), flush=True)
            return None
    if live_needs_rewrite(source):
        print("live skipped after rewrite", flush=True)
        return None
    def probe_source(program):
        body = re.sub(
            r"(?m)^show_frames\s*\(\s*frame\s*\)\s*$",
            "a=list(frame(0).getdata())\nb=list(frame(4).getdata())\n"
            "print('MOVE' if a != b else 'STILL')\n",
            program,
        )
        output, code = run_bounded(body, timeout=8)
        ok = code in (0, None) and "Traceback" not in (output or "") and "MOVE" in (output or "")
        return ok, output

    moved, output = probe_source(source)
    if not moved:
        source = strip_saved_picture(
            scenario_program(model_write_live(user, source, output or "кадры не двигаются")) or ""
        )
        if live_needs_rewrite(source):
            print("live skipped after probe", flush=True)
            return None
        moved, output = probe_source(source)
        if not moved:
            print("live probe failed {0}".format((output or "")[:240]), flush=True)
            return None
    prepared = prepare_program(source)
    if prepared is None:
        return None
    launch = open_python_terminal
    return launch(prepared)


def maybe_run_python(messages, raw, streamed, launch=None):
    reply = assistant_reply(raw, streamed)
    repeated = run_model_for(messages, reply)
    if repeated:
        return repeated
    pip_shown = run_model_pip(messages, reply)
    if pip_shown:
        return pip_shown
    if user_wants_live(messages):
        return run_live_request(messages, reply)
    if user_wants_video(messages):
        return run_motion_request(messages, reply)
    if user_wants_image(messages):
        source = scenario_program(reply)
        if source is None:
            print("scenario skipped reply={0!r}".format((reply or "")[:240]), flush=True)
            return None
        return run_model_picture(source)
    if DECIDE_MARK in reply or DECIDE_MARK in last_user_text(messages):
        return None
    force = False
    has_program = bool(extract_python(reply)) or any(
        extract_python((message.get("content") or ""))
        for message in messages or []
        if isinstance(message, dict) and message.get("role") == "assistant"
    )
    if has_program:
        try:
            force = model_says_launch(last_user_text(messages), reply)
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            print("run_python decide failed: {0}".format(exc), flush=True)
    source = program_to_run(messages, reply, force=force)
    if source is None:
        if user_wants_run(messages) or force:
            print("run_python skipped reply={0!r}".format((reply or "")[:240]), flush=True)
        return None
    if launch is None:
        launch = open_python_terminal
        source = test_report(source)
    return launch(source)


def rewrite_request(payload, passport=None):
    """Return a body `fm serve` can decode, and how many tools were removed."""
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    tools = payload.get("tools") or []
    removed = len(tools) if isinstance(tools, list) else 0
    if passport is None:
        passport = load_passport()
    messages = [{"role": "system", "content": passport}]
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "user"
        if role == "system":
            continue
        if role not in ("user", "assistant"):
            role = "user"
        text = flatten_content(message.get("content"))
        if message.get("tool_calls") and not text:
            text = json.dumps(message.get("tool_calls"), ensure_ascii=False)
        if is_poison(text):
            kept = salvage_question(text)
            if kept is None:
                continue
            text = kept
        else:
            text = quiet_shell(text)
        if role == "assistant":
            text = strip_shell_chrome(text)
        if not text and role != "assistant":
            continue
        messages.append({"role": role, "content": text})
    if len(messages) == 1:
        messages.append({"role": "user", "content": "Hello"})
    raw_max = payload.get("max_tokens", payload.get("max_completion_tokens", 256))
    try:
        max_tokens = int(raw_max)
    except (TypeError, ValueError):
        max_tokens = 256
    max_tokens = max(1, min(max_tokens, MAX_TOKENS_CAP))
    body = {
        "model": "system",
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": bool(payload.get("stream")),
    }
    temperature = payload.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        body["temperature"] = float(temperature)
    if body["stream"] and isinstance(payload.get("stream_options"), dict):
        include = payload["stream_options"].get("include_usage")
        if isinstance(include, bool):
            body["stream_options"] = {"include_usage": include}
    return body, removed


def passport_command(argv):
    """Point grok-fm at a passport file. The path may be anywhere."""
    if argv[:1] == ["--help"] or argv[:1] == ["-h"]:
        print("grok-fm passport [FILE]")
        print("  no FILE   print the passport the next request will load")
        print("  FILE      load this markdown; relative paths use the current directory")
        print("  --show    print the loaded passport")
        return 0
    if argv[:1] == ["--show"]:
        path = passport_file()
        try:
            print(path.read_text(encoding="utf-8"), end="")
        except OSError as exc:
            print("cannot read {0}: {1}".format(path, exc), file=sys.stderr)
            return 1
        return 0
    if not argv or argv == ["--which"]:
        path = passport_file()
        print(path)
        if not path.is_file():
            print("missing", file=sys.stderr)
            return 1
        return 0
    path = Path(argv[0]).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_file():
        print("passport not found: {0}".format(path), file=sys.stderr)
        return 1
    PASSPORT_POINTER.parent.mkdir(parents=True, exist_ok=True)
    PASSPORT_POINTER.write_text(str(path) + "\n", encoding="utf-8")
    print("passport loaded")
    print(path)
    return 0


def self_test():
    body, removed = rewrite_request(
        {
            "model": "grok-4.6",
            "messages": [
                {"role": "system", "content": "Be brief."},
                {"role": "tool", "content": [{"type": "text", "text": "result"}]},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
            ],
            "tools": [{"type": "function", "function": {"name": "run_terminal_command"}}],
            "tool_choice": {"type": "function", "function": {"name": "session_title"}},
            "max_tokens": 9000,
            "temperature": 0,
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        passport="PASSPORT",
    )
    assert removed == 1, removed
    assert body["model"] == "system", body["model"]
    assert body["max_tokens"] == MAX_TOKENS_CAP, body["max_tokens"]
    assert "tools" not in body and "tool_choice" not in body
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][0]["content"] == "PASSPORT"
    assert all(message["content"] != "Be brief." for message in body["messages"])
    assert body["messages"][1]["role"] == "user"
    assert body["messages"][1]["content"] == "result"
    assert body["messages"][2]["role"] == "assistant"
    assert "id" in body["messages"][2]["content"]
    assert body["stream_options"] == {"include_usage": True}
    assert is_poison("<system-reminder>\nThe following skills are available for use:\n- figma\n")
    assert is_poison("I cannot fulfill this request. The available skills include Figma.")
    assert is_poison("def play_arcade():\n    print('Стрибок!')")
    fixed = quiet_shell("I am Grok, a foundation model released by xAI. I do not load or store external models.")
    assert fixed == IDENTITY, fixed
    assert "xAI" not in fixed
    listing = "import random\n\ndef play_tennis():\n    print('tennis')\n\nplay_tennis()\n"
    history = [
        {"role": "system", "content": "passport mentions run_python() but is not code"},
        {"role": "assistant", "content": listing},
        {"role": "user", "content": "запусти игру в новом терминальном окне"},
    ]
    assert program_to_run(history, "Я системная модель Apple для Siri на этом Mac и отвечаю в оболочке grok-fm.") is None
    assert program_to_run(history, "play_tennis()\nadd_timer()").startswith("import random")
    bare = [dict(message) for message in history]
    bare[-1] = {"role": "user", "content": "запусти игру"}
    assert program_to_run(bare, "run_python()").startswith("import random")
    assert "def play_tennis" in program_to_run(bare, "play_tennis()\nadd_timer()")
    math = (
        "```python\nimport random\n"
        "def generate_math_task():\n    return '2+2'\n"
        "def infinite_task_generator():\n    while True:\n        yield generate_math_task()\n"
        "subprocess.run(['python', '-c', 'pass'])\n```"
    )
    plain = [{"role": "user", "content": "запусти этот алгоритм"}]
    ready = program_to_run(plain, math)
    assert "def infinite_task_generator" in ready, ready
    assert "subprocess.run" not in ready
    assert "for _item in _value" in ready
    assert program_to_run(plain, math, force=True) == ready
    asked = [dict(message) for message in history]
    asked[-1] = {"role": "user", "content": "<user_query>\nзапусти этот алгоритм в терминале\n</user_query>"}
    launched_calls = program_to_run(asked, "play_tennis()\nadd_timer()")
    assert launched_calls.startswith("import random"), launched_calls
    fenced = program_to_run(asked, "```python\nplay_tennis()\nadd_timer()\n```")
    assert fenced.startswith("import random"), fenced
    launched = program_to_run(history, "run_python()")
    assert launched.startswith("import random"), launched
    assert "def play_tennis" in launched
    assert "run_python()" not in launched
    inline = program_to_run(
        [{"role": "user", "content": "запусти в новом терминальном окне"}],
        "```python\nimport time\n\ndef add_timer():\n    pass\n```\nrun_python()",
    )
    assert inline.startswith("import time"), inline
    assert "def add_timer" in inline
    beach = [{"role": "user", "content": "сгенерируй изображение пляжа"}]
    follow = beach + [
        {"role": "assistant", "content": "![Пляж](https://example.com/beach-image.jpg)"},
        {"role": "user", "content": "в формате jpg"},
    ]
    assert user_wants_image(beach)
    assert user_wants_image(follow)
    assert not user_wants_image([{"role": "user", "content": "кто ты ?"}])
    assert not user_wants_image([{"role": "user", "content": "напиши алгоритм сложения"}])
    assert not user_wants_image([{"role": "user", "content": "напиши подробно все что ты умеешь делать хорошо"}])
    wrapped = [{"role": "user", "content": "<user_query>\nсгенерируй изображение пляжа\n</user_query>"}]
    assert user_wants_image(wrapped)
    assert user_wants_image(
        [{"role": "user", "content": "сгененируй и открой изобажение кошки и собаки"}]
    )
    palms = [{"role": "user", "content": "сгенерируй картинку 10 пальм на пляже"}]
    video = [{"role": "user", "content": "сгенерируй видео мяч плавает в море"}]
    assert user_wants_image(palms)
    assert not user_wants_video(palms)
    live = [{
        "role": "user",
        "content": (
            "напиши алгоритм на питон который генерирует графическую сцену "
            "с 3 квадратами и 4 шарами, никаких картинок сохранять не нужно, "
            "просто визуализация сцены"
        ),
    }]
    assert user_wants_live(live)
    assert not user_wants_image(live)
    assert not user_wants_video(live)
    kept = strip_saved_picture(
        "from PIL import Image\n"
        "def frame(n):\n"
        "    img = Image.new('RGB', (8, 8))\n"
        "    img.save('scene.jpg')\n"
        "    return img\n"
    )
    assert "save" not in kept and kept.strip().endswith("show_frames(frame)")
    sample_for = "grok-fm-for(i=0;i<10;i++) {grok-fm-for(i). сгенерируй случайное стихотворение }"
    loops = parse_for_loops(sample_for)
    assert len(loops) == 1 and loops[0]["var"] == "i" and loops[0]["stop"] == 10
    values, truncated = for_values(loops[0])
    assert values == list(range(10)) and not truncated
    assert for_task(loops[0]["body"], "i", 3) == "3. сгенерируй случайное стихотворение"
    inclusive, _more = for_values({"start": 0, "op": "<=", "stop": 2})
    assert inclusive == [0, 1, 2]
    wide, cut = for_values({"start": 0, "op": "<", "stop": 100})
    assert wide == list(range(MAX_FOR_STEPS)) and cut
    assert parse_for_loops("нет") == []
    assert not FOR_TOPIC.search("напиши стихотворение")
    assert not FOR_TOPIC.search("кто ты")
    assert FOR_TOPIC.search("10 раз сгенерируй случайное стихотворение")
    seen = []

    def fake_ask(task):
        seen.append(task)
        return "стих {0}".format(len(seen))

    shown = execute_for_loops(parse_for_loops(
        "grok-fm-for(n=0;n<2;n++) { grok-fm-for(n). скажи да }"
    ), fake_ask)
    assert seen == ["0. скажи да", "1. скажи да"]
    assert "стих 1" in shown and "стих 2" in shown
    assert "стих 1" not in seen[1]
    poem = "10 раз сгенерируй случайное стихотворение"
    assert strip_repeat_task(poem) == "сгенерируй случайное стихотворение"
    assert strip_repeat_task("сгенерируй 10 разных стихотворений в режиме цикла") == "сгенерируй случайное стихотворение"
    assert strip_repeat_task("напиши  10 разных стихотворений в режиме цикла") == "напиши случайное стихотворение"
    assert FOR_TOPIC.search("сгенерируй 10 разных стихотворений в режиме цикла")
    assert FOR_TOPIC.search("напиши  10 разных стихотворений в режиме цикла")
    assert FOR_TOPIC.search(poem)
    assert not FOR_TOPIC.search("напиши стихотворение")
    shown_cycle = present_cycle_reply("напиши  10 разных стихотворений в режиме цикла", "5")
    assert shown_cycle.startswith("grok-fm-for(i=0;i<10;")
    assert "напиши случайное стихотворение" in shown_cycle
    assert parse_count(shown_cycle) is None
    same = present_cycle_reply("сгенерируй 10 разных стихотворений в режиме цикла", "3")
    assert "i<10" in same and "сгенерируй случайное стихотворение" in same
    assert present_cycle_reply("кто ты", "5") == "5"
    assert present_cycle_reply(poem, "Сейчас запущу цикл.") == "Сейчас запущу цикл."
    assert strip_repeat_task("повтори 4 раза отдельным заданием: назови число") == "назови число"
    assert parse_count("10") == 10 and parse_count("0") == 0 and parse_count("нет") is None
    saved_ask = ask_model

    def capture_ask(prompt, max_tokens, temperature=0, mark=True):
        capture_ask.prompt = prompt
        capture_ask.calls += 1
        return "10"

    capture_ask.calls = 0
    globals()["ask_model"] = capture_ask
    try:
        planned = model_plan_for(poem)
        assert capture_ask.calls == 1
        assert "Сколько раз" in capture_ask.prompt
        assert for_values(planned[0])[0] == list(range(10))
        assert planned[0]["body"] == "grok-fm-for(i). сгенерируй случайное стихотворение"
        assert model_plan_for(sample_for)[0]["stop"] == 10
        assert capture_ask.calls == 1
        capture_ask.answer = "0"

        def zero_ask(prompt, max_tokens, temperature=0, mark=True):
            return "0"

        globals()["ask_model"] = zero_ask
        paused = model_plan_for("повтори 2 раза: скажи да")
        assert for_values(paused[0])[0] == [0, 1]
        assert "скажи да" in paused[0]["body"]
        cycled = model_plan_for("сгенерируй 10 разных стихотворений в режиме цикла")
        assert for_values(cycled[0])[0] == list(range(10))
        assert cycled[0]["body"] == "grok-fm-for(i). сгенерируй случайное стихотворение"
        written = model_plan_for("напиши  10 разных стихотворений в режиме цикла")
        assert written[0]["body"] == "grok-fm-for(i). напиши случайное стихотворение"
        assert model_plan_for("напиши стихотворение") == []
    finally:
        globals()["ask_model"] = saved_ask
    gate = threading.Event()
    started = []

    def blocked(task):
        started.append(task)
        assert gate.wait(2)
        return "стих"

    opened = []
    early = launch_for_loops(
        parse_for_loops("grok-fm-for(i=0;i<2;i++) { grok-fm-for(i). скажи да }"),
        blocked,
        opener=lambda path: opened.append(path),
    )
    assert opened == [early]
    assert "Цикл запущен" in early.read_text(encoding="utf-8")
    assert "GROK_FM_FOR_DONE" not in early.read_text(encoding="utf-8")
    gate.set()
    deadline = time.time() + 3
    while time.time() < deadline and "GROK_FM_FOR_DONE" not in early.read_text(encoding="utf-8"):
        time.sleep(0.05)
    finished = early.read_text(encoding="utf-8")
    assert "GROK_FM_FOR_DONE" in finished
    assert started == ["0. скажи да", "1. скажи да"]
    assert "стих" in finished
    saved_ask = ask_model

    def zero_count(prompt, max_tokens, temperature=0, mark=True):
        return "0"

    globals()["ask_model"] = zero_count
    duplicate_gate = threading.Event()
    duplicate_opened = []

    def duplicate_ask(task):
        assert duplicate_gate.wait(2)
        return "один"

    try:
        cycle_messages = [{
            "role": "user",
            "content": "напиши  10 разных стихотворений в режиме цикла",
        }]
        first_cycle = start_cycle(
            cycle_messages, "6", duplicate_ask, opener=lambda path: duplicate_opened.append(path)
        )
        second_cycle = start_cycle(
            cycle_messages, "7", duplicate_ask, opener=lambda path: duplicate_opened.append(path)
        )
        assert second_cycle == "running"
        assert len(duplicate_opened) == 1
        assert first_cycle == duplicate_opened[0]
    finally:
        duplicate_gate.set()
        globals()["ask_model"] = saved_ask
    assert pip_calls('pip_list()\npip_install("six")\n') == [("list", ""), ("install", "six")]
    assert pip_calls('pip_uninstall("num")') == [("uninstall", "num")]
    assert pip_calls('pip_install("six; rm -rf /")') == []
    assert matching_distribution("numpy", ["numpy", "pillow"]) == "numpy"
    assert matching_distribution("Pillow", ["pillow"]) == "pillow"
    assert matching_distribution("num", ["numpy"]) is None
    assert matching_distribution("six; rm", ["six"]) is None
    bad_live = "import pygame\ndef frame(n):\n    return n\nshow_frames(frame)\n"
    assert live_needs_rewrite(bad_live)
    good_live = "from PIL import Image\ndef frame(n):\n    return Image.new('RGB', (8, 8))\nshow_frames(frame)\n"
    assert not live_needs_rewrite(good_live)
    linked = attach_run_links("вот\n```python\nprint(1)\n```\nдальше\n```json\n{}\n```\n")
    assert linked.count("[Запуск](file://") == 1
    assert linked.index("[Запуск]") < linked.index("дальше")
    assert attach_run_links(linked).count("[Запуск](file://") == 1
    state = {"text": "", "done": set()}
    first = consume_code_delta(state, "```python\nprint(2)\n")
    second = consume_code_delta(state, "```\nхвост")
    streamed = first + second
    assert streamed.count("[Запуск](file://") == 1
    assert "print(2)" in streamed and streamed.index("[Запуск]") < streamed.index("хвост")
    assert user_wants_video(video)
    assert video_seconds("мяч плавает в море") == 5
    assert video_seconds("на 10 секунд") == 10
    assert video_seconds("на 1 секунду") == 3
    assert video_seconds("на 30 секунд") == 10
    assert scene_line(palms) == "сгенерируй картинку 10 пальм на пляже"
    sample = "from grok_fm import assemble_video\nassemble_video('frames')\n"
    assert video_program("```python\n" + sample + "```") == sample
    bare = video_program("```python\nassemble_video('frames')\n```")
    assert bare.startswith("from grok_fm import assemble_video\n"), bare
    mixed = "```python\nassemble_video('frames')\n```\n```bash\necho no\n```"
    assert "assemble_video" in video_program(mixed)
    assert "echo no" not in video_program(mixed)
    dirty = "from grok_fm import assemble_video\nassemble_video('frames')\n```\n"
    cleaned = video_program(dirty)
    assert cleaned and "```" not in cleaned and "assemble_video('frames')" in cleaned
    ahead = (
        "from grok_fm import assemble_video\nassemble_video('frames')\n```\n"
        "Результат:\n```\n[INFO] no\n```\n"
    )
    taken = video_program(ahead)
    assert "assemble_video('frames')" in taken and "INFO" not in taken
    assert is_poison("![Пляж](https://example.com/beach-image.jpg)")
    import tempfile
    root = Path(tempfile.mkdtemp(prefix="grok-fm-links-"))
    session = root / "s"
    session.mkdir()
    (session / "chat_history.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "system", "content": "```python\nprint(9)\n```"}, ensure_ascii=False, separators=(",", ":")),
            json.dumps({"type": "user", "content": "```python\nprint(8)\n```"}, ensure_ascii=False, separators=(",", ":")),
            json.dumps(
                {"type": "assistant", "content": "код\n```python\nprint(7)\n```\nконец\n```json\n{}\n```\n"},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        ]) + "\n",
        encoding="utf-8",
    )
    (session / "updates.jsonl").write_text(
        json.dumps(
            {"method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "```python\nprint(6)\n```"},
            }}},
            ensure_ascii=False,
            separators=(",", ":"),
        ) + "\n" +
        json.dumps(
            {"method": "session/update", "params": {"update": {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": "```python\nprint(5)\n```"},
            }}},
            ensure_ascii=False,
            separators=(",", ":"),
        ) + "\n",
        encoding="utf-8",
    )
    assert backfill_run_links(root) == 2
    assert backfill_run_links(root) == 0
    history = (session / "chat_history.jsonl").read_text(encoding="utf-8")
    assert history.count("[Запуск](file://") == 1
    for line in history.splitlines():
        item = json.loads(line)
        if item["type"] != "assistant":
            assert "[Запуск]" not in item["content"]
        else:
            assert item["content"].index("[Запуск]") < item["content"].index("конец")
            assert "```json" in item["content"]
    updates = (session / "updates.jsonl").read_text(encoding="utf-8")
    assert updates.count("[Запуск](file://") == 1
    user_chunk = json.loads(updates.splitlines()[1])
    assert "[Запуск]" not in user_chunk["params"]["update"]["content"]["text"]
    copied = (
        IDENTITY
        + "\n\nЭтот алгоритм создает массив.\n```python\nimport random\n"
        + "matrix = [[random.randint(1, 10) for _ in range(5)] for _ in range(3)]\n"
        + "for row in matrix:\n    print(row)\n# Запуск\n[Запуск]\n```\n"
        + "[Запуск](file:///Users/pt/.grok-fm/run/matrix-display-20261127-001234-56789.command)\n"
    )
    shown = attach_run_links(strip_leading_identity(copied))
    assert not shown.lstrip().startswith("Я системная"), shown[:80]
    assert "# Запуск" not in shown and "matrix-display" not in shown
    assert shown.count("[Запуск](file://") == 1
    again = attach_run_links(shown)
    uri = re.search(r"\[Запуск\]\((file://[^)]+)\)", shown).group(1)
    assert uri in again and again.count("[Запуск](file://") == 1
    command = file_uri_to_path(uri)
    ran = subprocess.run([str(command)], capture_output=True, text=True, timeout=20)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.count("\n") == 3, ran.stdout
    assert "[Запуск]" not in command.with_suffix(".py").read_text(encoding="utf-8")
    chrome_body, _chrome_removed = rewrite_request(
        {
            "model": "grok",
            "messages": [
                {"role": "user", "content": "напиши массив"},
                {"role": "assistant", "content": copied},
            ],
            "max_tokens": 30,
        },
        passport="P",
    )
    sent = chrome_body["messages"][2]["content"]
    assert "import random" in sent and "Запуск" not in sent and not sent.startswith(IDENTITY)
    assert reply_is_identity(IDENTITY)
    assert reply_is_identity("  " + IDENTITY + "\n")
    assert not reply_is_identity(IDENTITY + " Ещё текст.")
    assert identity_so_far("")
    assert identity_so_far("Я системная")
    assert identity_so_far(IDENTITY)
    assert not identity_so_far("# Тесты")
    assert not identity_so_far(IDENTITY + " и ещё")
    datecs = "какие тесты надо сделать для подключения фискального принтера datecs к компьютеру?"
    follow = "напиши ответ на вопрос: " + datecs
    assert not asks_who([{"role": "user", "content": datecs}])
    assert not asks_who([{"role": "user", "content": follow}])
    assert asks_who([{"role": "user", "content": "кто ты?"}])
    ducked = [
        {"role": "system", "content": "PASSPORT"},
        {"role": "user", "content": datecs},
        {"role": "assistant", "content": IDENTITY},
        {"role": "user", "content": follow},
    ]
    kept = chat_messages(ducked)
    assert kept[0]["content"] == FM_CHAT_INSTRUCTIONS
    assert all(message["content"] != IDENTITY for message in kept)
    assert [message["content"] for message in kept if message["role"] == "user"] == [datecs, follow]
    guard = b'{"error":{"message":"The model\'s safety guardrails were triggered.","code":"500"}}'
    passport_body = {"max_tokens": 1400, "messages": [{"role": "system", "content": "PASSPORT"}, {"role": "user", "content": datecs}]}
    assert upstream_retry(500, guard, passport_body) == "fm-chat"
    assert upstream_retry(500, b'{"error":{"message":"context length exceeded"}}', passport_body) == "short"
    assert upstream_retry(500, guard, {"max_tokens": 1400, "messages": [{"role": "system", "content": FM_CHAT_INSTRUCTIONS}, {"role": "user", "content": datecs}]}) is None
    assert upstream_retry(500, guard, {"max_tokens": 1400, "messages": [{"role": "user", "content": "кто ты"}]}) is None
    assert upstream_retry(400, guard, passport_body) is None
    print("fm_openai_proxy self-test passed")
    return 0


class Proxy(object):
    def __init__(self):
        self.fm = None

    def start_fm(self):
        log_dir = os.environ.get("GROK_FM_LOG_DIR")
        stdout = subprocess.DEVNULL
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
            stdout = open(os.path.join(log_dir, "fm-serve.log"), "a")
        self.fm = subprocess.Popen(
            [FM_BIN, "serve", "--host", FM_HOST, "--port", str(FM_PORT)],
            stdout=stdout,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + 30
        last_error = ""
        url = "http://{0}:{1}/health".format(FM_HOST, FM_PORT)
        while time.time() < deadline:
            if self.fm.poll() is not None:
                raise SystemExit("fm serve exited with status {0}".format(self.fm.returncode))
            try:
                with urllib.request.urlopen(url, timeout=2) as response:
                    if response.status == 200:
                        print("fm serve ready on {0}".format(url), flush=True)
                        return
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = str(exc)
                time.sleep(0.3)
        raise SystemExit("fm serve did not become ready: {0}".format(last_error))

    def stop_fm(self):
        proc = self.fm
        self.fm = None
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()


PROXY = Proxy()


def forward(method, path, payload=None):
    connection = HTTPConnection(FM_HOST, FM_PORT, timeout=300)
    headers = {"Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    return connection, response


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/health", "/v1/models"):
            self._send_json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
            return
        try:
            connection, response = forward("GET", path)
        except OSError as exc:
            self._send_json(502, {"error": {"message": str(exc), "type": "server_error"}})
            return
        raw = response.read()
        self.send_response(response.status)
        self.send_header("Content-Type", response.getheader("Content-Type") or "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        connection.close()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
            body, removed = rewrite_request(payload)
        except (ValueError, UnicodeError) as exc:
            self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
            return
        print(
            "chat model={0} tools_removed={1} messages={2} stream={3}".format(
                payload.get("model"), removed, len(body["messages"]), body["stream"]
            ),
            flush=True,
        )
        pending = None
        with MODEL_LOCK:
            try:
                connection, response = forward("POST", path, body)
            except OSError as exc:
                self._send_json(502, {"error": {"message": str(exc), "type": "server_error"}})
                return
            if response.status >= 400:
                err = response.read()
                connection.close()
                plan = upstream_retry(response.status, err, body)
                if plan == "fm-chat":
                    print("guardrail, retry fm chat instructions", flush=True)
                    body = body_as_fm_chat(body)
                    try:
                        connection, response = forward("POST", path, body)
                    except OSError as exc:
                        self._send_json(502, {"error": {"message": str(exc), "type": "server_error"}})
                        return
                    if response.status >= 400:
                        err = response.read()
                        connection.close()
                        self._send_raw(response.status, err)
                        return
                elif plan == "short":
                    # A context miss on a long Grok prompt: one shorter retry.
                    body["max_tokens"] = 32
                    try:
                        connection, response = forward("POST", path, body)
                    except OSError as exc:
                        self._send_json(502, {"error": {"message": str(exc), "type": "server_error"}})
                        return
                    if response.status >= 400:
                        err = response.read()
                        connection.close()
                        self._send_raw(response.status, err)
                        return
                else:
                    self._send_raw(response.status, err)
                    return
            self.send_response(response.status)
            content_type = response.getheader("Content-Type") or "application/json"
            self.send_header("Content-Type", content_type)
            if not body["stream"]:
                data = response.read()
                connection.close()
                reply = assistant_reply(data, False)
                recovered = recover_identity_duck(path, body, reply)
                if recovered:
                    data, body = recovered
                display = data
                if not asks_who(body["messages"]):
                    display = strip_identity_completion(data)
                shown = rewrite_completion_links(rewrite_cycle_completion(body["messages"], display))
                self.send_header("Content-Length", str(len(shown)))
                self.end_headers()
                self.wfile.write(shown)
                pending = (body["messages"], data, False)
            else:
                self.end_headers()
                chunks = []
                cycle = cycle_request(body["messages"])
                who = asks_who(body["messages"])
                link_state = {
                    "text": "",
                    "buf": "",
                    "done": set(),
                    "links": {},
                    "hide_identity": not who and not cycle,
                }
                raw = b""
                try:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        if cycle:
                            continue
                        self.wfile.write(rewrite_sse_chunk(link_state, chunk))
                        self.wfile.flush()
                    raw = b"".join(chunks)
                finally:
                    connection.close()
                if cycle:
                    reply = assistant_reply(raw, True)
                    shown = present_cycle_reply(last_user_text(body["messages"]), reply)
                    if shown != reply:
                        print("cycle reply replaced {0!r}".format((reply or "")[:40]), flush=True)
                        self.wfile.write(cycle_sse(shown))
                    else:
                        link_state = {"text": "", "buf": "", "done": set(), "links": {}}
                        for chunk in chunks:
                            self.wfile.write(rewrite_sse_chunk(link_state, chunk))
                        if link_state.get("buf"):
                            self.wfile.write(
                                rewrite_sse_event(link_state, link_state["buf"]).encode("utf-8")
                            )
                    self.wfile.flush()
                    pending = (body["messages"], raw, True)
                else:
                    reply = assistant_reply(raw, True)
                    recovered = None
                    if reply_is_identity(reply) and not who:
                        recovered = recover_identity_duck(path, body, reply)
                    if recovered:
                        data, body = recovered
                        self.wfile.write(cycle_sse(assistant_reply(data, False)))
                        self.wfile.flush()
                        pending = (body["messages"], data, False)
                    else:
                        if not link_state.get("emitted") and reply and not who:
                            self.wfile.write(cycle_sse(strip_leading_identity(reply)))
                            self.wfile.flush()
                        elif link_state.get("buf"):
                            self.wfile.write(
                                rewrite_sse_event(link_state, link_state["buf"]).encode("utf-8")
                            )
                            self.wfile.flush()
                        pending = (body["messages"], raw, True)
        if pending:
            maybe_run_python(*pending)

    def _send_json(self, status, payload):
        self._send_raw(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _send_raw(self, status, raw, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve():
    PROXY.start_fm()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    try:
        server = ThreadingHTTPServer((PROXY_HOST, PROXY_PORT), Handler)
    except OSError as exc:
        PROXY.stop_fm()
        raise SystemExit("could not listen on {0}:{1}: {2}".format(PROXY_HOST, PROXY_PORT, exc))
    print(
        "grok-fm proxy on http://{0}:{1} -> fm {2}".format(PROXY_HOST, PROXY_PORT, FM_PORT),
        flush=True,
    )
    threading.Thread(target=watch_run_links, name="run-links", daemon=True).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        PROXY.stop_fm()


def main(argv):
    if "--self-test" in argv:
        return self_test()
    if "--link-history" in argv:
        print(backfill_run_links())
        return 0
    if "--passport" in argv:
        index = argv.index("--passport")
        return passport_command(argv[index + 1 :])
    serve()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    finally:
        PROXY.stop_fm()
