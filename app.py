"""Records an IP camera around the clock and serves the site to watch it."""
import datetime
import hmac
import json
import logging
import os
import pathlib
import secrets
import subprocess
import tempfile
import threading
import time

from flask import Flask, Response, abort, jsonify, redirect, request, send_file

from archive import DAY, DAY_MS, Archive, day_and_ms
from camera import DIRECTIONS
from motion import Motion, make_still
from recorder import Live, Recorder

BASE = pathlib.Path(__file__).parent
CONFIG = BASE / "config.json"
COOKIE = "camera"
LONGEST_SAVE = 30 * 60_000

logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)


def load_config():
    """Read the settings. Everyone gets a personal secret link instead of a password."""
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    people = config.setdefault("people", {})
    if not people:
        people["owner"] = secrets.token_urlsafe(18)
        new = CONFIG.with_suffix(".new")
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
        os.replace(new, CONFIG)
    return config


config = load_config()
archive = Archive(pathlib.Path(config["archive"]), config.get("keep_days", 31), config.get("keep_free_gb", 80))
live = Live()
motion = Motion(archive)
recorder = Recorder(config, archive, live, motion)
decoding = threading.Semaphore(2)  # stills on demand must not slow the recording down
app = Flask(__name__, static_folder=None)


# --- who may come in ---------------------------------------------------------

def known(token):
    return any(hmac.compare_digest(token.encode(), t.encode()) for t in config["people"].values())


@app.before_request
def check():
    if request.endpoint in ("enter", "closed"):
        return None
    if known(request.cookies.get(COOKIE, "")):
        return None
    if request.path == "/":
        return send_file(BASE / "static" / "closed.html"), 401
    return abort(401)


@app.get("/k/<token>")
def enter(token):
    if not known(token):
        time.sleep(1)
        return send_file(BASE / "static" / "closed.html"), 401
    answer = redirect("/")
    answer.set_cookie(COOKIE, token, max_age=400 * 86400, httponly=True, samesite="Lax", secure=request.is_secure)
    answer.headers["Referrer-Policy"] = "no-referrer"
    return answer


@app.after_request
def headers(answer):
    answer.headers.setdefault("Cache-Control", "no-store")
    answer.headers["X-Content-Type-Options"] = "nosniff"
    answer.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return answer


# --- pages and data ----------------------------------------------------------

@app.get("/")
def index():
    return send_file(BASE / "static" / "index.html")


@app.get("/api/status")
def status():
    day, ms = day_and_ms(time.time() * 1000)
    return jsonify(
        name=config.get("name", "Камера"), day=day, ms=ms, days=archive.days(), codec=recorder.codec,
        online=recorder.online, problem=recorder.problem, since=recorder.since, moving=motion.active,
        viewers=live.viewers,
    )


def checked(day):
    if not DAY.fullmatch(day):
        abort(404)
    return day


@app.get("/api/day/<day>")
def day_data(day):
    return jsonify(ranges=archive.ranges(checked(day)), events=archive.events(day))


@app.post("/api/move")
def move():
    direction = (request.get_json(silent=True) or {}).get("direction")
    camera = recorder.camera
    if direction not in DIRECTIONS:
        abort(400)
    if not camera:
        abort(503)
    motion.ignore(time.time() * 1000 + (3_000 if direction == "stop" else 10_000))
    camera.move(direction)
    if direction != "stop":  # if the browser disappears mid-turn, stop anyway
        threading.Timer(8, lambda: recorder.camera is camera and camera.move("stop")).start()
    return jsonify(ok=True)


# --- video -------------------------------------------------------------------

@app.get("/live")
def live_video():
    return Response(live.watch(), mimetype="video/mp4", headers={"X-Accel-Buffering": "no"})


@app.get("/media/<day>/<int:start>-<int:end>")
def media(day, start, end):
    """Recorded video from start to end. X-Start and X-End tell what was really there."""
    pieces = archive.select(checked(day), start, min(end, start + 180_000))
    if not pieces:
        return "", 204
    last = pieces[-1]
    only_header = "header" in request.args
    body = archive.read(day, pieces[:1] if only_header else pieces, header="bare" not in request.args)
    return Response(next(body) if only_header else b"".join(body), mimetype="video/mp4", headers={
        "X-Start": str(pieces[0].start), "X-End": str(last.start + last.length),
    })


@app.get("/still/<day>/<int:moment>.jpg")
def still(day, moment):
    with decoding:
        picture = make_still(archive, checked(day), min(moment, DAY_MS - 1), width=320)
    if not picture:
        abort(404)
    return Response(picture, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/thumb/<day>/<int:start>.jpg")
def thumb(day, start):
    path = archive.root / checked(day) / "thumbs" / f"{start}.jpg"
    if not path.exists():
        abort(404)
    return send_file(path, max_age=86400)


@app.get("/save/<day>/<int:start>-<int:end>.mp4")
def save(day, start, end):
    """The chosen stretch as an ordinary MP4 file to keep."""
    pieces = archive.select(checked(day), start, min(end, start + LONGEST_SAVE))
    if not pieces:
        abort(404)
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as target:
        pass
    path = pathlib.Path(target.name)
    try:
        with subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-i", "pipe:0", "-c", "copy", "-movflags", "+faststart",
                               str(path)], stdin=subprocess.PIPE) as convert:
            for part in archive.read(day, pieces):
                convert.stdin.write(part)
        file = open(path, "rb")
    finally:
        path.unlink(missing_ok=True)  # the open file stays readable until it is sent
    s = pieces[0].start // 1000
    name = f"{config.get('name', 'camera')} {day} {s // 3600:02d}-{s // 60 % 60:02d}-{s % 60:02d}.mp4"
    return send_file(file, mimetype="video/mp4", as_attachment=True, download_name=name)


# --- the same video for iPhones, which play playlists only -------------------

@app.get("/hls/<day>/<int:start>.m3u8")
def playlist(day, start):
    following = "live" in request.args
    pieces = archive.select(checked(day), start, DAY_MS)
    pieces = pieces[-4:] if following else pieces[:1800]
    if not pieces:
        abort(404)
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:12",
             f"#EXT-X-MEDIA-SEQUENCE:{pieces[0].start // 1000 if following else 0}"]
    if not following:
        lines.append("#EXT-X-PLAYLIST-TYPE:VOD")
    lines.append(f'#EXT-X-MAP:URI="/media/{day}/{pieces[0].start}-{pieces[0].start + 1}?header"')
    end = None
    for piece in pieces:
        if end is None or piece.start - end > 1_500:
            moment = datetime.datetime.fromisoformat(day) + datetime.timedelta(milliseconds=piece.start)
            lines += ["#EXT-X-DISCONTINUITY"] if end else []
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{moment.astimezone().isoformat(timespec='milliseconds')}")
        end = piece.start + piece.length
        lines += [f"#EXTINF:{piece.length / 1000:.3f},", f"/media/{day}/{piece.start}-{piece.start + 1}?bare"]
    if not following:
        lines.append("#EXT-X-ENDLIST")
    return Response("\n".join(lines) + "\n", mimetype="application/vnd.apple.mpegurl")


def keep_clean():
    while True:
        try:
            archive.clean()
        except OSError:
            logging.exception("could not clean the archive")
        time.sleep(600)


if __name__ == "__main__":
    recorder.start()
    threading.Thread(target=keep_clean, name="clean", daemon=True).start()
    app.run(host=config.get("host", "0.0.0.0"), port=config.get("port", 5001), threaded=True)
