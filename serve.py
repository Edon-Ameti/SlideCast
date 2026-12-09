#!/usr/bin/env python3
"""Local web UI for SlideCast. Run it, open http://localhost:8770, drop files in."""

import base64
import hashlib
import json
import re
import threading
import time
import subprocess
import traceback
import wave
import webbrowser
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import slidecast as d
import kokoro_docker as kokoro
import capcut_export as capcut
import ai
import deck_template

HERE = Path(__file__).parent
WORK = HERE / "workspace"
PORT = 8770

# Both survive a refresh, and a restart of this server: the inputs you picked
# and the last video that finished building.
SESSION = WORK / "session.json"
RESULT = WORK / "result.json"

# The voice is the slow part of a build. Generating it once lets the music
# preview and the build that follows reuse it instead of synthesizing twice.
CACHE = WORK / "voice_cache"
# One recording per slide (or sentence), so an edit re-records only what changed.
PIECES = CACHE / "pieces"
MUSIC = WORK / "music"
# Beds shipped with SlideCast, plus anything you drop in beside them.
LIBRARY = HERE / "music_library"


def chunk_for(payload):
    """Subtitles in another language than the voice need each sentence
    recorded on its own, whatever the Voice panel says."""
    if payload.get("voice_script") and payload.get("subtitles") == "original":
        return "sentence"
    return payload.get("options", {}).get("chunk", "slide")


def voice_key(payload):
    """Anything that changes the speech changes the key.

    Numbers are normalised: a speed of 1 and 1.0 are the same voice, and
    without this the cache misses and re-synthesizes for no reason.
    """
    def token(value):
        try:
            return f"{float(value):.6f}"
        except (TypeError, ValueError):
            return str(value)

    o = {**payload.get("options", {}), "chunk": chunk_for(payload)}
    # A translated voice speaks the translation, not the script on screen.
    spoken = payload.get("voice_script") or payload.get("script", "")
    parts = [spoken] + [token(o.get(k)) for k in
             ("voice", "speed", "lead_in", "tail", "gap_sentence", "gap_slide",
              "chunk")] + [d.every_pronunciation(d.MY_PRONUNCIATIONS)]
    return hashlib.sha1(json.dumps(parts).encode("utf-8")).hexdigest()


def cached_voice(key):
    meta, wav = CACHE / "meta.json", CACHE / "voice.wav"
    if not (meta.exists() and wav.exists()):
        return None
    info = json.loads(meta.read_text(encoding="utf-8"))
    if info.get("key") != key:
        return None
    with wave.open(str(wav), "rb") as w:
        frames = w.readframes(w.getnframes())
    return (frames, [tuple(c) for c in info["cues"]],
            info["slide_ends"], info["total"])


def store_voice(key, audio):
    frames, cues, slide_ends, total = audio
    CACHE.mkdir(parents=True, exist_ok=True)
    d.write_wav(CACHE / "voice.wav", frames)
    (CACHE / "meta.json").write_text(json.dumps(
        {"key": key, "cues": cues, "slide_ends": slide_ends, "total": total}),
        encoding="utf-8")

VOICES = ["af_sky", "af_heart", "af_bella", "af_nicole", "af_sarah", "af_nova",
          "af_aoede", "af_kore", "af_jessica", "af_river", "af_alloy",
          "am_adam", "am_michael", "am_echo", "am_eric", "am_liam", "am_onyx",
          "am_puck", "am_fenrir", "am_santa", "am_every",
          "bf_emma", "bf_isabella", "bf_alice", "bf_lily",
          "bm_george", "bm_lewis", "bm_daniel", "bm_fable",
          "ef_dora", "em_alex", "em_santa",
          "ff_siwis",
          "if_sara", "im_nicola",
          "pf_dora", "pm_alex", "pm_santa",
          "hf_alpha", "hf_beta", "hm_omega", "hm_psi"]

JOB = {"running": False, "kind": None, "log": [], "error": None, "result": None,
       "started": None}


def reset_job(kind="build"):
    JOB.update(running=True, kind=kind, log=[], error=None, result=None,
               started=time.time())


def log(message):
    JOB["log"].append(str(message))


WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)),
                   *(f"LPT{n}" for n in range(1, 10))}


def plain_file_name(name, fallback):
    """Just a file's own name, safe to save inside one folder.

    Folders, drive letters ("D:x" would land on drive D), ".." and characters
    Windows treats specially are taken out, so the file cannot end up anywhere
    but the folder it is saved in.
    """
    name = re.split(r"[\\/]", str(name))[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    if name.split(".")[0].upper() in WINDOWS_DEVICES:
        name = "_" + name
    return name or fallback


BUILD_STEPS = ["Voice engine", "Voice", "Slides", "Subtitles", "Video"]


def build_progress(lines):
    """Which step of BUILD_STEPS the build log has reached, for the page.

    step is an index into BUILD_STEPS, or len(BUILD_STEPS) once done. part is
    [done, total] where the step can be counted, such as slides rendered.
    """
    step, part, detail = 0, None, ""
    for line in lines:
        text = line.strip()
        reached = (1 if text.startswith(("generating speech", "using the voice already")) else
                   2 if text == "rendering slides" else
                   3 if text.startswith(("aligning words", "reusing the word alignment",
                                         "subtitles:")) else
                   4 if text == "encoding" else
                   5 if text.startswith("done:") else None)
        if reached is not None and reached > step:
            step, part, detail = reached, None, ""
            continue
        if step == 0:
            detail = text
            parts = re.match(r"Downloading Kokoro: (\d+) of (\d+) parts", text)
            part = [int(parts[1]), int(parts[2])] if parts else None
        elif step in (1, 2):
            slide = re.match(r"(rendering )?slide (\d+)/(\d+)", text)
            if slide and bool(slide[1]) == (step == 2):
                part = [int(slide[2]), int(slide[3])]
                detail = f"slide {slide[2]} of {slide[3]}"
    return {"names": BUILD_STEPS, "step": step, "part": part, "detail": detail}


def write_inputs(payload):
    WORK.mkdir(exist_ok=True)
    for stale in ("video-presentation.html", "voiceover.txt", "voiceover-voice.txt"):
        (WORK / stale).unlink(missing_ok=True)
    (WORK / "video-presentation.html").write_text(payload["deck"], encoding="utf-8")
    (WORK / "voiceover.txt").write_text(payload["script"], encoding="utf-8")
    if payload.get("voice_script"):
        (WORK / "voiceover-voice.txt").write_text(payload["voice_script"], encoding="utf-8")
    assets_dir = WORK / "assets"
    assets_dir.mkdir(exist_ok=True)
    mapping = {}
    for name, b64 in payload.get("assets", {}).items():
        target = assets_dir / plain_file_name(name, "asset")
        target.write_bytes(base64.b64decode(b64.split(",", 1)[-1]))
        mapping[name] = str(target.resolve())
    return mapping


def job(payload):
    try:
        mapping = write_inputs(payload)
        assets_file = WORK / "assets.json"
        assets_file.write_text(json.dumps(mapping), encoding="utf-8")
        o = payload.get("options", {})
        # With a translation, the voice speaks it. The subtitles follow it too,
        # unless they were asked to stay in the original language.
        translated = bool(payload.get("voice_script"))
        original_subs = translated and payload.get("subtitles") == "original"
        on_screen = "voiceover.txt" if not translated or original_subs else "voiceover-voice.txt"
        opts = Namespace(
            deck=str(WORK / "video-presentation.html"),
            script=str(WORK / on_screen),
            voice_script=str(WORK / "voiceover-voice.txt") if original_subs else None,
            out=str(WORK / "video.mp4"),
            build=str(WORK / "build"),
            assets=str(assets_file),
            voice=o.get("voice", "af_sky"),
            speed=float(o.get("speed", 1.0)),
            kokoro=o.get("kokoro") or kokoro.convert_url(),
            pronunciations=str(d.MY_PRONUNCIATIONS),
            lead_in=float(o.get("lead_in", 0.6)),
            tail=float(o.get("tail", 1.2)),
            gap_sentence=float(o.get("gap_sentence", 0.28)),
            gap_slide=float(o.get("gap_slide", 1.1)),
            fade=float(o.get("fade", 0.45)),
            fps=int(o.get("fps", 30)),
            font=o.get("font", "Arial"),
            font_size=int(o.get("font_size", 54)),
            outline=int(o.get("outline", 4)),
            margin_v=int(o.get("margin_v", 20)),
            max_chars=int(o.get("max_chars", 56)),
            min_sub=float(o.get("min_sub", 0.9)),
            bold=bool(o.get("bold", False)),
            text_colour=o.get("text_colour", "#ffffff"),
            outline_colour=o.get("outline_colour", "#000000"),
            align_words=bool(o.get("align_words", False)) or bool(o.get("highlight", False)),
            highlight=bool(o.get("highlight", False)),
            highlight_colour=o.get("highlight_colour", "#FFD400"),
            whisper=o.get("whisper", "base"),
            chunk=chunk_for(payload),
            design_width=int(o.get("design_width", 1536)),
            format=o.get("format", "video") if o.get("format") in d.FORMATS else "video",
            no_subs=bool(o.get("no_subs", False)),
            no_fades=not bool(o.get("with_fades", True)),
            music=(str(next(iter(sorted(MUSIC.glob("*"))))) 
                   if MUSIC.exists() and any(MUSIC.glob("*")) else None),
            music_db=float(o.get("music_db", -20.0)),
            chrome=None,
            ffmpeg="ffmpeg",          # never a program named by the request
        )
        if original_subs:
            # No word can be highlighted across two languages.
            opts.align_words = opts.highlight = False
        if opts.gap_slide < 2 * opts.fade:
            raise RuntimeError("Slide gap must be at least twice the fade length, "
                               "or the fade would cover speech.")
        # Bring Kokoro up rather than failing halfway through the build.
        state = kokoro.ensure(log, wait_for_other_start=True)
        if not state["ok"]:
            raise RuntimeError(state["error"])
        key = voice_key(payload)
        audio = cached_voice(key)
        if audio:
            log("using the voice already generated, no need to synthesize again")
        else:
            log("generating speech")
            audio = d.build_audio(d.parse_script(opts.voice_script or opts.script),
                                  opts, log, PIECES)
            store_voice(key, audio)
        result = d.run(opts, log, audio=audio)
        JOB["result"] = result
        RESULT.write_text(json.dumps({**result, "built_at": time.time(),
                                      "saved": False}), encoding="utf-8")
    except Exception as exc:
        JOB["error"] = f"{exc}"
        log("ERROR: " + str(exc))
        traceback.print_exc()
    finally:
        JOB["running"] = False


def voice_job(payload):
    """Generate only the speech, so the music can be judged against it."""
    try:
        WORK.mkdir(exist_ok=True)
        (WORK / "voiceover.txt").write_text(payload.get("voice_script") or payload["script"],
                                            encoding="utf-8")
        o = payload.get("options", {})
        opts = Namespace(
            script=str(WORK / "voiceover.txt"),
            voice=o.get("voice", "af_sky"), speed=float(o.get("speed", 1.0)),
            kokoro=o.get("kokoro") or kokoro.convert_url(),
            pronunciations=str(d.MY_PRONUNCIATIONS),
            lead_in=float(o.get("lead_in", 0.6)), tail=float(o.get("tail", 1.2)),
            gap_sentence=float(o.get("gap_sentence", 0.28)),
            gap_slide=float(o.get("gap_slide", 1.1)),
            chunk=chunk_for(payload))
        key = voice_key(payload)
        if cached_voice(key):
            log("that voice is already generated")
            JOB["result"] = {"cached": True}
            return
        state = kokoro.ensure(log, wait_for_other_start=True)
        if not state["ok"]:
            raise RuntimeError(state["error"])
        slides = d.parse_script(opts.script)
        sentences = sum(len(d.split_sentences(s["paragraph"])) for s in slides)
        log(f"{len(slides)} slides, {sentences} sentences" +
            (f", sent to Kokoro {len(slides)} slides at a time"
             if opts.chunk == "slide" else ", sent one sentence at a time"))
        audio = d.build_audio(slides, opts, log, PIECES)
        store_voice(key, audio)
        JOB["result"] = {"cached": False, "total": audio[3]}
        log(f"voice ready: {audio[3]:.1f}s")
    except Exception as exc:
        JOB["error"] = str(exc)
        log("ERROR: " + str(exc))
        traceback.print_exc()
    finally:
        JOB["running"] = False


def media_seconds(path):
    """Length of an audio file, so it can be trimmed to the video."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def current_music():
    if MUSIC.is_dir():
        for track in sorted(MUSIC.glob("*")):
            return track
    return None


def mean_db(path):
    """Average level of a file, so the music can be reported relative to the voice."""
    result = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True)
    for line in result.stderr.splitlines():
        if "mean_volume:" in line:
            try:
                return float(line.split("mean_volume:")[1].split("dB")[0])
            except ValueError:
                return None
    return None


def measured(path, cache_file):
    """mean_db is a full decode, so remember it per file."""
    key = f"{path.name}:{path.stat().st_size}"
    if cache_file.exists():
        info = json.loads(cache_file.read_text(encoding="utf-8"))
        if info.get("key") == key:
            return info.get("mean")
    mean = mean_db(path)
    cache_file.write_text(json.dumps({"key": key, "mean": mean}), encoding="utf-8")
    return mean


def mix_preview(music_db):
    """Voice plus music at the chosen level, as an MP3 to listen to."""
    voice = CACHE / "voice.wav"
    if not voice.exists():
        raise RuntimeError("Generate the voice first.")
    track = next(iter(sorted(MUSIC.glob("*"))), None) if MUSIC.exists() else None
    out = WORK / "preview.mp3"
    command = ["ffmpeg", "-y", "-i", str(voice)]
    if track:
        command += ["-stream_loop", "-1", "-i", str(track),
                    "-filter_complex",
                    f"[1:a]volume={d.gain(music_db):.6f}[bed];"
                    f"[0:a][bed]amix=inputs=2:duration=first:normalize=0[out]",
                    "-map", "[out]"]
    command += ["-c:a", "libmp3lame", "-b:a", "192k", str(out)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + result.stderr[-800:])

    under = None
    if track:
        voice_mean = measured(voice, CACHE / "voice_level.json")
        music_mean = measured(track, MUSIC.parent / "music_level.json")
        if voice_mean is not None and music_mean is not None:
            under = round(voice_mean - (music_mean + music_db), 1)
    return {"ok": True, "music": bool(track), "db": music_db, "under": under}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def request_is_ours(self):
        """Only SlideCast's own page may use this server.

        The Host check stops DNS rebinding (a web page whose address is made to
        point here). The Origin check stops other web pages, and decks while
        Chrome renders them (Origin "null"), from sending requests. Programs on
        this computer send no Origin and are let through.
        """
        port = self.server.server_address[1]
        ours = {f"localhost:{port}", f"127.0.0.1:{port}"}
        origin = self.headers.get("Origin")
        return (self.headers.get("Host", "") in ours
                and (origin is None or origin.removeprefix("http://") in ours))

    def send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        # A player skips ahead by asking for part of the file ("Range:
        # bytes=start-end"); answered with the whole file, it can only play from
        # the beginning. Only that part is read, not the whole video each time.
        try:
            size = Path(path).stat().st_size
            start, end = 0, size - 1
            wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            partial = bool(wanted and any(wanted.groups()))
            if partial:
                first, last = wanted.groups()
                if first:
                    start = int(first)
                    end = min(int(last), size - 1) if last else size - 1
                else:                               # "bytes=-500": the last 500
                    start = max(size - int(last), 0)
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            with open(path, "rb") as file:
                file.seek(start)
                data = file.read(end - start + 1)
        except FileNotFoundError:            # also when a build deletes it mid-request
            return self.send(404, json.dumps({"error": "not built yet"}))
        if partial:
            # From what was read: a build may be rewriting the file right now.
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{start + len(data) - 1}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        try:
            self.wfile.write(data)
        except ConnectionError:
            pass    # the player dropped this part to jump somewhere else

    def do_GET(self):
        if not self.request_is_ours():
            return self.send(403, json.dumps({"error": "only SlideCast's own page may ask"}))
        route = self.path.split("?")[0]
        if route == "/":
            return self.send(200, (HERE / "ui.html").read_text(encoding="utf-8"),
                             "text/html; charset=utf-8")
        if route.endswith(".svg"):
            asset = HERE / Path(route).name
            return self.send_file(asset, "image/svg+xml")
        if route == "/voices":
            return self.send(200, json.dumps({"voices": VOICES, "languages": d.LANGUAGES}))
        if route == "/formats":
            return self.send(200, json.dumps(d.FORMATS))
        if route == "/ai/providers":
            return self.send(200, json.dumps(ai.PROVIDERS))
        if route == "/status":
            return self.send(200, json.dumps({**JOB, "progress": build_progress(JOB["log"])}))
        if route == "/kokoro":
            # The page passes the URL its own field holds, so the status line
            # reports on the Kokoro the build will actually call.
            asked = parse_qs(urlparse(self.path).query).get("url", [""])[0].strip()
            return self.send(200, json.dumps(kokoro.status(asked or None)))
        if route == "/session":
            return self.send(200, SESSION.read_text(encoding="utf-8")
                             if SESSION.exists() else json.dumps({}))
        if route == "/last":
            # Only claim a previous build if its MP4 is actually still there.
            if RESULT.exists() and (WORK / "video.mp4").exists():
                return self.send(200, RESULT.read_text(encoding="utf-8"))
            return self.send(200, json.dumps({}))
        if route == "/video":
            # The player also fetches this, so only an explicit download counts
            # as saved. ?save=1 is what the Download button uses.
            if "save=1" in self.path and RESULT.exists():
                try:
                    info = json.loads(RESULT.read_text(encoding="utf-8"))
                    info["saved"] = True
                    RESULT.write_text(json.dumps(info), encoding="utf-8")
                except (ValueError, OSError):
                    pass
            return self.send_file(WORK / "video.mp4", "video/mp4")
        if route == "/preview.mp3":
            return self.send_file(WORK / "preview.mp3", "audio/mpeg")
        if route == "/capcut/folder":
            return self.send(200, json.dumps(capcut.state()))
        if route == "/voice/file":
            return self.send_file(CACHE / "voice.wav", "audio/wav")
        if route == "/music/file":
            track = current_music()
            if not track:
                return self.send(404, json.dumps({"error": "no track loaded"}))
            return self.send_file(track, "audio/mpeg")
        if route == "/music/library":
            tracks = sorted(f.name for f in LIBRARY.glob("*")
                            if f.suffix.lower() in (".mp3", ".wav", ".m4a", ".ogg", ".flac"))                      if LIBRARY.is_dir() else []
            return self.send(200, json.dumps({"tracks": tracks, "folder": str(LIBRARY)}))
        if route == "/music/state":
            track = next(iter(sorted(MUSIC.glob("*"))), None) if MUSIC.exists() else None
            return self.send(200, json.dumps(
                {"name": track.name if track else None,
                 "voice_ready": (CACHE / "voice.wav").exists()}))
        if route == "/subs":
            return self.send_file(WORK / "build" / "subs.srt", "text/plain; charset=utf-8")
        if route == "/pronunciations":
            # Only the user's own words: the built-in ones apply without being shown.
            return self.send(200, json.dumps(d.load_pronunciations(d.MY_PRONUNCIATIONS),
                                             ensure_ascii=False))
        if route == "/chapters":
            return self.send_file(WORK / "video-chapters.txt", "text/plain; charset=utf-8")
        if route == "/thumbnail":
            return self.send_file(WORK / "video-thumbnail.jpg", "image/jpeg")
        return self.send(404, json.dumps({"error": "no such route"}))

    def do_POST(self):
        if not self.request_is_ours():
            return self.send(403, json.dumps({"error": "only SlideCast's own page may ask"}))
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or b"{}")
        route = self.path.split("?")[0]

        if route == "/inspect":
            WORK.mkdir(exist_ok=True)
            probe = WORK / "_probe.html"
            probe.write_text(payload.get("deck", ""), encoding="utf-8")
            slides = d.count_slides(payload.get("deck", ""))
            missing = d.missing_assets(probe)
            script = payload.get("script") or ""
            parsed = []
            if script.strip():
                tmp = WORK / "_probe.txt"
                tmp.write_text(script, encoding="utf-8")
                parsed = d.parse_script(tmp)
            return self.send(200, json.dumps({
                "slides": slides,
                "missing": missing,
                # No markup means the plain voiceover-script.md was uploaded by
                # mistake: it builds fine but Kokoro mispronounces dbt, AI, query.
                # Words the pronunciation list covers count as marked up.
                "has_markup": bool(d.MARKUP.search(
                    d.apply_pronunciations(script, d.every_pronunciation(d.MY_PRONUNCIATIONS)))),
                "script_slides": len(parsed),
                "sentences": [len(d.split_sentences(s["paragraph"])) for s in parsed],
                "labels": [s["label"] for s in parsed],
                "steps": sum(len(s["steps"]) for s in parsed),
            }))

        # The AI routes get the user's API key in the body of each request. It is
        # used for that call only: never logged, never written to disk.
        if route == "/ai/test":
            settings = payload.get("ai", {})
            # The model list first: it needs only the key, so it still helps
            # when the model typed in is what is wrong.
            try:
                models = ai.list_models(settings)
            except ai.AIError:
                models = []
            # No model picked yet and the list loaded: the key works, and
            # picking one is the next step rather than an error.
            provider = ai.PROVIDERS.get(settings.get("provider"), {})
            if models and not ((settings.get("model") or "").strip() or provider.get("model")):
                return self.send(200, json.dumps({"ok": True, "pick": True, "models": models}))
            try:
                reply = ai.complete(settings, "Reply with the single word OK.",
                                    "Are you there?", timeout=60)
                return self.send(200, json.dumps({"ok": True, "reply": reply.strip()[:80],
                                                  "models": models}))
            except ai.AIError as exc:
                return self.send(200, json.dumps({"ok": False, "error": str(exc),
                                                  "models": models}))

        if route == "/ai/estimate":
            # Arithmetic only: no AI call, so it needs no key and costs nothing.
            count = max(2, min(15, int(payload.get("slides") or 6)))
            return self.send(200, json.dumps(ai.estimate_cost(
                payload.get("ai", {}), payload.get("topic") or "", count,
                bool(payload.get("translate")), bool(payload.get("translate_slides")))))

        if route == "/ai/deck":
            try:
                count = max(2, min(15, int(payload.get("slides", 6))))
                topic = (payload.get("topic") or "").strip()
                if not topic:
                    raise ai.AIError("Write the topic or paste your notes first.")
                deck = ai.write_deck(payload.get("ai", {}), topic, count,
                                     payload.get("format", "video"))
                return self.send(200, json.dumps({"ok": True, "deck": deck}))
            except ai.AIError as exc:
                return self.send(200, json.dumps({"ok": False, "error": str(exc)}))

        if route == "/ai/translate":
            # The script always; the slides too when asked. An AI deck is
            # translated as its data and drawn again, a hand-made deck has its
            # visible text swapped and everything else left alone.
            try:
                target = d.LANGUAGES.get(payload.get("target", ""))
                if not target:
                    raise ai.AIError("Choose the language to translate into.")
                settings = payload.get("ai", {})
                WORK.mkdir(exist_ok=True)
                probe = WORK / "_translate.txt"
                probe.write_text(payload.get("script", ""), encoding="utf-8")
                original = d.parse_script(probe)
                if not original:
                    raise ai.AIError("Load the voiceover script first.")
                request = [{"label": s["label"],
                            "sentences": [d.strip_markup(x)
                                          for x in d.split_sentences(s["paragraph"])]}
                           for s in original]
                done = ai.translate_script(settings, request, target["name"],
                                           lambda text: len(d.split_sentences(text)))
                result = {"ok": True, "script": ai.translated_script(original, done),
                          "deck": None}
                if payload.get("slides"):
                    if payload.get("ai_deck"):
                        result["deck"] = deck_template.render_deck(
                            ai.translate_deck(settings, payload["ai_deck"], target["name"]),
                            target["whisper"])
                    else:
                        result["deck"] = deck_template.translate_html(
                            payload.get("deck", ""),
                            lambda texts: ai.translate_texts(settings, texts, target["name"]))
                return self.send(200, json.dumps(result, ensure_ascii=False))
            except ai.AIError as exc:
                return self.send(200, json.dumps({"ok": False, "error": str(exc)}))

        if route == "/ai/render":
            deck = payload.get("deck") or {}
            if not deck.get("slides"):
                return self.send(400, json.dumps({"error": "No slides to render."}))
            return self.send(200, json.dumps({
                "html": deck_template.render_deck(deck, payload.get("lang", "en")),
                "script": deck_template.render_script(deck),
                "problem": ai.deck_problem(deck, len(deck["slides"]))}))

        if route == "/pronunciations":
            entries = {w.strip(): s.strip() for w, s in payload.get("entries", {}).items()
                       if w.strip() and s.strip()}
            d.MY_PRONUNCIATIONS.write_text(
                json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return self.send(200, json.dumps({"ok": True, "count": len(entries)}))

        if route == "/pronounce":
            # Speaks one word with its sound, so a pronunciation can be checked by ear.
            word, sound = payload.get("word", "").strip(), payload.get("sound", "").strip()
            if not (word and sound):
                return self.send(400, json.dumps({"error": "Fill in the word and its sound."}))
            text = d.apply_pronunciations(word, {word: sound})
            url = payload.get("kokoro") or kokoro.convert_url()
            try:
                wav = d.synthesize(text, payload.get("voice", "af_sky"),
                                   float(payload.get("speed", 1.0)), url)
            except Exception as exc:
                return self.send(502, json.dumps({"error": f"Kokoro did not answer: {exc}"}))
            return self.send(200, wav, "audio/wav")

        if route == "/capcut/folder":
            # Opens the OS folder chooser; blocks until the user picks.
            return self.send(200, json.dumps(capcut.pick_folder()))

        if route == "/capcut":
            if not RESULT.exists():
                return self.send(400, json.dumps({"error": "Build a video first."}))
            r = json.loads(RESULT.read_text(encoding="utf-8"))
            if "pngs" not in r:
                return self.send(400, json.dumps(
                    {"error": "That build predates CapCut export. Build again."}))
            try:
                out = capcut.write(
                    plain_file_name(payload.get("name") or "", "SlideCast"),
                    r["pngs"], r["slide_durations"],
                    [tuple(c) for c in r["voice_clips"]],
                    [tuple(e) for e in r["events"]],
                    r["duration"],
                    with_fades=bool(payload.get("with_fades", True)),
                    overwrite=bool(payload.get("overwrite", False)),
                    music=str(track) if (track := current_music()) else None,
                    music_duration=media_seconds(track) if track else 0.0,
                    music_volume=d.gain(float(payload.get("music_db", -20.0))),
                    size=tuple(r.get("size", (1920, 1080))),
                    margin_v=r.get("margin_v", 20),
                    fade_after=r.get("fade_after"),
                    log=lambda m: None)
                return self.send(200, json.dumps({"ok": True, **out}))
            except Exception as exc:
                traceback.print_exc()
                return self.send(200, json.dumps({"ok": False, "error": str(exc)}))

        if route == "/voice":
            if JOB["running"]:
                return self.send(409, json.dumps({"error": "something is already running"}))
            reset_job("voice")
            threading.Thread(target=voice_job, args=(payload,), daemon=True).start()
            return self.send(200, json.dumps({"started": True}))

        if route == "/music":
            MUSIC.mkdir(parents=True, exist_ok=True)
            for old in MUSIC.glob("*"):
                old.unlink()
            name = plain_file_name(payload.get("name") or "", "music.mp3")
            (MUSIC / name).write_bytes(
                base64.b64decode(payload["data"].split(",", 1)[-1]))
            return self.send(200, json.dumps({"ok": True, "name": name}))

        if route == "/music/pick":
            # Only a name the library actually holds, so nothing outside it is read.
            name = payload.get("name") or ""
            tracks = {f.name for f in LIBRARY.glob("*")} if LIBRARY.is_dir() else set()
            source = LIBRARY / name
            if name not in tracks or not source.is_file():
                return self.send(200, json.dumps({"ok": False, "error": "No such track."}))
            MUSIC.mkdir(parents=True, exist_ok=True)
            for old in MUSIC.glob("*"):
                old.unlink()
            (MUSIC / source.name).write_bytes(source.read_bytes())
            (WORK / "music_level.json").unlink(missing_ok=True)
            return self.send(200, json.dumps({"ok": True, "name": source.name}))

        if route == "/music/clear":
            if MUSIC.exists():
                for old in MUSIC.glob("*"):
                    old.unlink()
            return self.send(200, json.dumps({"ok": True}))

        if route == "/preview":
            try:
                return self.send(200, json.dumps(
                    mix_preview(float(payload.get("music_db", -45)))))
            except Exception as exc:
                return self.send(200, json.dumps({"ok": False, "error": str(exc)}))

        if route == "/kokoro/start":
            # If the startup thread already holds the lock, wait for it rather
            # than telling the user their click failed. The page shows its
            # progress meanwhile.
            result = kokoro.ensure(log=lambda m: None, wait_for_other_start=True)
            return self.send(200, json.dumps(result))

        if route == "/session":
            WORK.mkdir(exist_ok=True)
            SESSION.write_text(json.dumps(payload), encoding="utf-8")
            return self.send(200, json.dumps({"saved": True}))

        if route == "/build":
            if JOB["running"]:
                return self.send(409, json.dumps({"error": "a build is already running"}))
            reset_job()
            threading.Thread(target=job, args=(payload,), daemon=True).start()
            return self.send(200, json.dumps({"started": True}))

        return self.send(404, json.dumps({"error": "no such route"}))


def main():
    # Warm Kokoro in the background so it is ready by the time files are picked.
    # Start a stopped container, but never launch Docker Desktop itself here.
    # Restarting this server should not drag a Docker the user deliberately
    # quit back up, and repeated launches race each other.
    threading.Thread(target=kokoro.ensure,
                     kwargs={"log": print, "may_start_desktop": False},
                     daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"SlideCast UI on {url}   (Ctrl+C to stop)")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    server.serve_forever()


if __name__ == "__main__":
    main()
