#!/usr/bin/env python3
"""Bring Kokoro up before a build needs it, launching Docker Desktop if it is closed."""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib import request as urlrequest

CONTAINER = "kokoro-ui"
IMAGE = "sensejworld/kokorotts:latest"
DEFAULT_PORT = 7860

# The container we found on this machine, as (name, port). Someone who already
# ran Kokoro before installing SlideCast has their own container on their own
# port, and that is the one to talk to rather than making a second.
_found = None
DESKTOP = (Path("/Applications/Docker.app") if sys.platform == "darwin"
           else Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"))
RUN_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "Docker" / "run"

# Only one attempt at a time. Two overlapping launches of Docker Desktop
# race each other and can leave a socket behind in RUN_DIR that Docker then
# refuses to start on top of.
_gate = threading.Lock()

# What a start that is under way is doing right now, so the page can show it:
# {"step", "message"} plus "done"/"total" parts while the image downloads.
# None when nothing is being started.
starting = None

DOCKER_DOWNLOAD = "https://www.docker.com/products/docker-desktop/"


def current_port():
    return _found[1] if _found else DEFAULT_PORT


def convert_url(port=None):
    return f"http://localhost:{port or current_port()}/tts/convert"


def ping_for(url):
    """The health endpoint that goes with a /tts/convert URL."""
    return url.rsplit("/tts/", 1)[0] + "/tts/ping" if "/tts/" in url else url


def api_alive(url=None, timeout=3):
    target = ping_for(url) if url else f"http://localhost:{current_port()}/tts/ping"
    try:
        with urlrequest.urlopen(target, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def published_port(name):
    fmt = "{{range .HostConfig.PortBindings}}{{range .}}{{.HostPort}} {{end}}{{end}}"
    result = _docker("inspect", "-f", fmt, name, timeout=20)
    if not result or result.returncode != 0:
        return None
    for token in result.stdout.split():
        if token.isdigit():
            return int(token)
    return None


def discover():
    """A Kokoro container already on this machine, as (name, port), or None.

    Matched on the image rather than the name, so one somebody set up
    themselves is found whatever they called it and whatever port they
    published it on. A running one wins over a stopped one.
    """
    result = _docker("ps", "-a", "--format", "{{.Names}}	{{.Image}}	{{.State}}", timeout=20)
    if not result or result.returncode != 0:
        return None
    stopped = None
    for line in result.stdout.splitlines():
        parts = [piece.strip() for piece in line.split("	")]
        if len(parts) < 3:
            continue
        name, image, state = parts[0], parts[1], parts[2]
        if "kokoro" not in f"{name} {image}".lower():
            continue
        port = published_port(name)
        if not port:
            continue
        if state == "running":
            return name, port
        stopped = stopped or (name, port)
    return stopped


def _docker(*args, timeout=25):
    try:
        return subprocess.run(("docker",) + args, capture_output=True,
                              text=True, timeout=timeout)
    except Exception:
        return None


def docker_installed():
    return bool(shutil.which("docker")) or DESKTOP.exists()


def image_present():
    result = _docker("image", "inspect", "--format", "{{.Id}}", IMAGE, timeout=20)
    return bool(result and result.returncode == 0)


def docker_alive():
    result = _docker("info", "--format", "{{.ServerVersion}}", timeout=20)
    return bool(result and result.returncode == 0)


def container_state():
    name = _found[0] if _found else CONTAINER
    result = _docker("inspect", "-f", "{{.State.Status}}", name, timeout=20)
    if not result or result.returncode != 0:
        return "missing"
    return result.stdout.strip() or "missing"


def status(url=None):
    """Cheap enough to call on every page load: one ping unless it fails.

    Docker is only asked once the ping has failed, which is also the only time
    the answer can have changed.
    """
    global _found
    if api_alive(url):
        # Something answered, so the URL is known whether or not Docker was
        # ever asked about a container.
        return {"api": True, "docker": True, "container": "running",
                "port": current_port(), "url": url or convert_url()}
    now = starting
    if now:
        # A start is under way and already asking Docker, so do not ask too.
        return {"api": False, "docker": None, "container": "unknown", "starting": now,
                "port": current_port(), "url": url or (convert_url() if _found else None)}
    docker = docker_alive()
    if docker:
        found = discover()
        if found:
            _found = found
            if url is None and api_alive():
                return {"api": True, "docker": True, "container": "running",
                        "port": current_port(), "url": convert_url()}
    answer = {"api": False, "docker": docker,
              "container": container_state() if docker else "unknown",
              "port": current_port(),
              "url": url or (convert_url() if _found else None)}
    if docker and answer["container"] == "missing":
        answer["image"] = image_present()
    if not docker:
        answer["installed"] = docker_installed()
        answer["download"] = DOCKER_DOWNLOAD
        # Opened by hand and still coming up, rather than closed.
        answer["desktop_starting"] = answer["installed"] and desktop_running()
    return answer


def clear_stale_sockets():
    """Move aside socket folders a previous Docker left behind.

    Docker Desktop 4.80 fails to start with "remove <socket>: The file cannot
    be accessed by the system" and quits. The sockets are AF_UNIX reparse
    points that cannot be deleted by anything - plain unlink, and CreateFileW
    with FILE_FLAG_OPEN_REPARSE_POINT, both fail with WinError 1920 even with
    no Docker process running. Renaming the containing folder does work, and
    Docker recreates it clean on the next start.
    """
    if os.name != "nt":
        return []
    if docker_processes_running():
        return []                     # never touch these while Docker is alive
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    moved = []
    for folder in (local / "Docker" / "run", local / "docker-secrets-engine"):
        if not folder.is_dir() or not _has_stuck_socket(folder):
            continue
        try:
            folder.rename(folder.with_name(f"{folder.name}.stale-{stamp}"))
            moved.append(folder.name)
        except OSError:
            pass
    return moved


def _has_stuck_socket(folder):
    """A socket here that cannot even be opened is what stops Docker starting."""
    try:
        entries = list(folder.iterdir())
    except OSError:
        return False
    for entry in entries:
        try:
            entry.stat()
        except OSError:
            return True               # WinError 1920 - the stuck kind
    return False


def docker_processes_running():
    result = subprocess.run(["tasklist", "/NH"], capture_output=True, text=True)
    if result.returncode != 0:
        return True                   # cannot tell, so assume yes and do nothing
    lowered = result.stdout.lower()
    return ("docker desktop.exe" in lowered
            or "com.docker.backend.exe" in lowered)


def desktop_running():
    """Is the Docker Desktop app itself up, whatever the engine is doing?"""
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Docker Desktop.exe", "/NH"],
            capture_output=True, text=True)
        return bool(result.returncode == 0 and "Docker Desktop.exe" in result.stdout)
    if sys.platform == "darwin":
        result = subprocess.run(["pgrep", "-x", "Docker"],
                                capture_output=True, text=True)
        return result.returncode == 0
    return False


def desktop_stalled(seconds):
    """Explain a start that never produced a working engine."""
    if desktop_running():
        sockets = (f" A common one after an unclean shutdown is a leftover socket "
                   f"in {RUN_DIR}, which Docker cannot delete on the next start - "
                   f"quitting Docker Desktop fully and reopening it clears that."
                   if os.name == "nt" else "")
        return (f"Docker Desktop is running but its engine did not come up within "
                f"{seconds}s. Check its window: it often shows an error there."
                + sockets)
    return (f"Docker Desktop did not finish starting within {seconds}s, and its "
            "process is no longer running, so it likely failed or was closed.")


def ensure(log=print, wait_docker=180, wait_api=120, may_start_desktop=True,
           wait_for_other_start=False):
    """Return {ok, action} or {ok: False, error}. Safe to call when already up.

    may_start_desktop=False will start a stopped container but never launch
    Docker Desktop itself, which is what the server does on startup: a restart
    should not drag a closed Docker back up behind the user.

    wait_for_other_start=True waits out a start already under way, such as the
    first download, instead of failing because one is running.
    """
    if api_alive():
        return {"ok": True, "action": "already running"}
    if not _gate.acquire(blocking=False):
        if not wait_for_other_start:
            return {"ok": False, "error": "Kokoro is already being started."}
        log("Kokoro is already being started, waiting for that to finish")
        _gate.acquire()
        if api_alive():
            _gate.release()
            return {"ok": True, "action": "already running"}
    global starting
    try:
        return _ensure(log, wait_docker, wait_api, may_start_desktop)
    finally:
        starting = None
        _gate.release()


def _report(log, step, message, **parts):
    """Log a step and keep it where status() can hand it to the page."""
    global starting
    starting = {"step": step, "message": message, **parts}
    log(message)


def pull_image(log, timeout=4 * 3600):
    """Download the Kokoro image, counting its parts as Docker finishes them.

    Returns None on success or the error text. A plain `docker run` would
    download it too, but silently, for many minutes.
    """
    global starting
    _report(log, "download", "Downloading Kokoro. This happens once and takes a while")
    try:
        process = subprocess.Popen(["docker", "pull", IMAGE], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True,
                                   encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"docker pull could not start: {exc}"
    too_slow = threading.Event()

    def stop_slow_pull():
        too_slow.set()
        process.kill()

    timer = threading.Timer(timeout, stop_slow_pull)
    timer.start()
    parts, finished, tail = set(), set(), []
    try:
        for line in process.stdout:
            tail = (tail + [line.strip()])[-5:]
            part, _, state = line.strip().partition(": ")
            if state in LAYER_STATES:
                if state in ("Pulling fs layer", "Waiting", "Already exists"):
                    parts.add(part)
                if state in ("Pull complete", "Already exists") and part in parts:
                    if part not in finished:
                        finished.add(part)
                        _report(log, "download", f"Downloading Kokoro: {len(finished)} of "
                                f"{len(parts)} parts done", done=len(finished), total=len(parts))
                elif starting.get("total") != len(parts):
                    starting = {**starting, "done": len(finished), "total": len(parts)}
        process.wait()
    finally:
        timer.cancel()
    if too_slow.is_set():
        return (f"The Kokoro download took longer than {timeout / 3600:g} hours and was "
                "stopped. Docker keeps the parts it finished, so starting again carries on.")
    if process.returncode != 0:
        return "docker pull failed: " + (" ".join(tail) or f"exit code {process.returncode}")
    return None


# How `docker pull` reports each part of the image when it is not in a terminal.
# Only a part first seen as waiting or already there is a layer to count; the
# image's small config file shows up as "Download complete" alone.
LAYER_STATES = {"Pulling fs layer", "Waiting", "Downloading", "Verifying Checksum",
                "Download complete", "Extracting", "Pull complete", "Already exists"}


def _ensure(log, wait_docker, wait_api, may_start_desktop):
    done = []
    if not docker_alive():
        if not may_start_desktop:
            return {"ok": False, "error": "Docker is not running."}
        if not DESKTOP.exists():
            if not docker_installed():
                return {"ok": False,
                        "error": "Docker is not installed. Kokoro, the voice, runs inside "
                                 f"Docker: install Docker Desktop from {DOCKER_DOWNLOAD}, "
                                 "open it once, then try again."}
            return {"ok": False,
                    "error": "Docker is not running, and Docker Desktop was not found at "
                             f"{DESKTOP}. Start Docker yourself, then try again."}
        cleared = clear_stale_sockets()
        if cleared:
            log("moved aside stale socket folders Docker could not delete: "
                + ", ".join(cleared))
        _report(log, "docker", "Docker is not running. Starting Docker Desktop, "
                "this takes a moment")
        try:
            # Fully detached. As a child of this server it can be dragged down
            # when the server is killed, and a half-started Docker leaves
            # sockets behind in Local/Docker/run that make the next start fail.
            if os.name == "nt":
                flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                         | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                subprocess.Popen([str(DESKTOP)], close_fds=True, creationflags=flags,
                                 cwd=str(DESKTOP.parent))
            else:
                # DESKTOP is an .app bundle on a mac, which only `open` launches.
                subprocess.Popen(["open", "-a", str(DESKTOP)], close_fds=True)
        except Exception as exc:
            return {"ok": False, "error": f"Could not launch Docker Desktop: {exc}"}
        deadline = time.time() + wait_docker
        while time.time() < deadline:
            if docker_alive():
                break
            time.sleep(3)
        else:
            return {"ok": False, "error": desktop_stalled(wait_docker)}
        done.append("started Docker Desktop")
        log("Docker is up")

    global _found
    _found = discover() or _found
    name = _found[0] if _found else CONTAINER

    state = container_state()
    if state == "missing":
        if not image_present():
            failed = pull_image(log)
            if failed:
                return {"ok": False, "error": failed}
        _report(log, "container", f"No Kokoro container yet, creating {CONTAINER}")
        # 127.0.0.1: only this computer can reach Kokoro, not others on the network.
        result = _docker("run", "-d", "--name", CONTAINER,
                         "-p", f"127.0.0.1:{DEFAULT_PORT}:{DEFAULT_PORT}", IMAGE, timeout=120)
        if not result or result.returncode != 0:
            return {"ok": False, "error": "docker run failed: " +
                    (result.stderr.strip() if result else "no response from docker")}
        _found = (CONTAINER, DEFAULT_PORT)
        done.append("created the container")
    elif state != "running":
        _report(log, "container", f"Starting the {name} container")
        result = _docker("start", name, timeout=90)
        if not result or result.returncode != 0:
            return {"ok": False, "error": "docker start failed: " +
                    (result.stderr.strip() if result else "no response from docker")}
        done.append("started the container")

    _report(log, "api", "Waiting for Kokoro to answer")
    deadline = time.time() + wait_api
    while time.time() < deadline:
        if api_alive():
            log("Kokoro is ready")
            return {"ok": True, "action": ", ".join(done) or "already running"}
        time.sleep(2)
    return {"ok": False,
            "error": f"The container is up but Kokoro did not answer within {wait_api}s."}


if __name__ == "__main__":
    print(ensure())
