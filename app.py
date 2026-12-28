"""Records an IP camera around the clock and serves the site to watch it."""
import datetime
import html
import json
import logging
import pathlib
import subprocess
import tempfile
import threading
import time

from flask import Flask, Response, abort, jsonify, redirect, request, send_file

import mp4
from archive import DAY, DAY_MS, clean, day_and_ms
from camera import DIRECTIONS
from door import Door
from motion import make_still
from recorder import Lens, Recorder
from voice import Busy, Voice

BASE = pathlib.Path(__file__).parent
PAGES = BASE / "static"
COOKIE = "camera"
LONGEST_SAVE = 30 * 60_000
HOLD = 4  # seconds the camera keeps turning without hearing that the button is still held

logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)

config = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
root = pathlib.Path(config["archive"])
lenses = [Lens(name, root / str(number)) for number, name in enumerate(config.get("lenses", ["Камера"]), 1)]
recorder = Recorder(config, lenses)
door = Door(BASE / "auth.json", config.get("people", {}))
decoding = threading.Semaphore(2)  # stills on demand must not slow the recording down
voice = Voice()
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 64 << 10


# --- who may come in ---------------------------------------------------------

def behind_proxy():
    """The public address is served by a web server that reaches us through a tunnel."""
    return request.remote_addr == "127.0.0.1" and "X-Real-IP" in request.headers


def remember(answer, token):
    secure = request.is_secure or (behind_proxy() and request.headers.get("X-Forwarded-Proto") == "https")
    answer.set_cookie(COOKIE, token, max_age=400 * 86400, httponly=True, samesite="Lax", secure=secure)
    return answer


@app.before_request
def check():
    if request.endpoint in ("enter", "login", "try_password") or door.knows(request.cookies.get(COOKIE, "")):
        return None
    return redirect("/login") if request.path == "/" else abort(401)


@app.get("/k/<token>")
def enter(token):
    if not door.is_owner(token):
        time.sleep(1)
        return redirect("/login")
    answer = remember(redirect("/"), token)
    answer.headers["Referrer-Policy"] = "no-referrer"
    return answer


def login_page(message="", status=200):
    page = (PAGES / "login.html").read_text(encoding="utf-8")
    return page.replace("{{name}}", html.escape(config.get("name", "Камера"))).replace("{{message}}", html.escape(message)), status


@app.get("/login")
def login():
    return login_page()


@app.post("/login")
def try_password():
    address = request.headers["X-Real-IP"] if behind_proxy() else request.remote_addr
    if door.must_wait(address):
        return login_page("Слишком много ошибок. Подожди 10 минут и попробуй снова.", 429)
    token = door.enter(request.form.get("password", ""), address, request.headers.get("User-Agent", ""))
    if not token:
        return login_page("Пароль не подошёл.", 401)
    return remember(redirect("/", 303), token)


@app.post("/api/password")
def new_password():
    if not door.is_owner(request.cookies.get(COOKIE, "")):
        abort(403)
    problem = door.set_password(str((request.get_json(silent=True) or {}).get("password", "")))
    return jsonify(ok=not problem, problem=problem)


@app.after_request
def headers(answer):
    answer.headers.setdefault("Cache-Control", "no-store")
    answer.headers["X-Content-Type-Options"] = "nosniff"
    answer.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return answer


# --- pages and data ----------------------------------------------------------

@app.get("/")
def index():
    return send_file(PAGES / "index.html")


@app.get("/api/status")
def status():
    day, ms = day_and_ms(time.time() * 1000)
    return jsonify(
        name=config.get("name", "Камера"), day=day, ms=ms, online=recorder.online, since=recorder.since,
        days=sorted({d for lens in lenses for d in lens.archive.days()}),
        lenses=[{"name": lens.name, "online": lens.online, "codecs": lens.codecs, "moving": lens.motion.active}
                for lens in lenses],
        owner=door.is_owner(request.cookies.get(COOKIE, "")), password=door.has_password,
    )


def archive_of(number, day):
    if not 0 < number <= len(lenses) or not DAY.fullmatch(day):
        abort(404)
    return lenses[number - 1].archive


@app.get("/api/day/<day>")
def day_data(day):
    return jsonify([{"ranges": a.ranges(day), "events": a.events(day)}
                    for a in (archive_of(n, day) for n in range(1, len(lenses) + 1))])


# --- turning -----------------------------------------------------------------

class Turning:
    """Turns while the button is held. The page repeats itself, so a lost page cannot leave it spinning."""

    def __init__(self):
        self._lock = threading.Lock()
        self._way, self._timer = "stop", None

    def __call__(self, camera, way):
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._timer = None
            if way != self._way or way == "stop":
                camera.move(way)
                self._way = way
            if way != "stop":
                self._timer = threading.Timer(HOLD, self._forgotten, [camera])
                self._timer.daemon = True
                self._timer.start()
        still = 3 if way == "stop" else HOLD + 3
        lenses[0].motion.ignore((time.time() + still) * 1000)

    def _forgotten(self, camera):
        if recorder.camera is camera:
            self(camera, "stop")


turning = Turning()


@app.post("/api/move")
def move():
    way = (request.get_json(silent=True) or {}).get("direction")
    if way not in DIRECTIONS:
        abort(400)
    if not recorder.camera:
        abort(503)
    turning(recorder.camera, way)
    return jsonify(ok=True)


# --- speaking ----------------------------------------------------------------

@app.post("/api/talk")
def talk():
    """A piece of voice, A-law at 8 kHz, or ?end when the button is released."""
    if not recorder.camera:
        abort(503)
    who = request.cookies[COOKIE]
    if "end" in request.args:
        voice.end(who)
        return jsonify(ok=True)
    try:
        return jsonify(ok=voice.add(recorder.camera, who, request.get_data(cache=False)))
    except Busy:
        abort(409)


# --- video -------------------------------------------------------------------

@app.get("/<int:number>/live")
def live_video(number):
    if not 0 < number <= len(lenses):
        abort(404)
    return Response(lenses[number - 1].live.watch(), mimetype="video/mp4", headers={"X-Accel-Buffering": "no"})


@app.get("/<int:number>/media/<day>/<int:start>-<int:end>")
def media(number, day, start, end):
    """Recorded video from start to end. X-Start and X-End tell what was really there."""
    archive = archive_of(number, day)
    pieces = archive.select(day, start, min(end, start + 180_000))
    if not pieces:
        return "", 204
    header, *body = archive.read(day, pieces)
    parts = [header] if "header" in request.args else body if "bare" in request.args else [header, *body]
    return Response(b"".join(parts), mimetype="video/mp4", headers={
        "X-Start": str(pieces[0].start), "X-End": str(pieces[-1].start + pieces[-1].length),
        "X-Codecs": mp4.codecs(header),
    })


@app.get("/<int:number>/still/<day>/<int:moment>.jpg")
def still(number, day, moment):
    archive = archive_of(number, day)
    with decoding:
        picture = make_still(archive, day, min(moment, DAY_MS - 1), width=480)
    if not picture:
        abort(404)
    return Response(picture, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/<int:number>/thumb/<day>/<int:start>.jpg")
def thumb(number, day, start):
    path = archive_of(number, day).root / day / "thumbs" / f"{start}.jpg"
    if not path.exists():
        abort(404)
    return send_file(path, max_age=86400)


@app.get("/<int:number>/save/<day>/<int:start>-<int:end>.mp4")
def save(number, day, start, end):
    """The chosen stretch as an ordinary MP4 file to keep."""
    archive = archive_of(number, day)
    pieces = archive.select(day, start, min(end, start + LONGEST_SAVE))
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
    name = f"{lenses[number - 1].name} {day} {s // 3600:02d}-{s // 60 % 60:02d}-{s % 60:02d}.mp4"
    return send_file(file, mimetype="video/mp4", as_attachment=True, download_name=name)


# --- the same video for iPhones, which play playlists only -------------------

@app.get("/<int:number>/hls/<day>/<int:start>.m3u8")
def playlist(number, day, start):
    following = "live" in request.args
    pieces = archive_of(number, day).select(day, start, DAY_MS)
    pieces = pieces[-4:] if following else pieces[:1800]
    if not pieces:
        abort(404)
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:12",
             f"#EXT-X-MEDIA-SEQUENCE:{pieces[0].start // 1000 if following else 0}"]
    if not following:
        lines.append("#EXT-X-PLAYLIST-TYPE:VOD")
    lines.append(f'#EXT-X-MAP:URI="/{number}/media/{day}/{pieces[0].start}-{pieces[0].start + 1}?header"')
    end = None
    for piece in pieces:
        if end is None or piece.start - end > 1_500:
            moment = datetime.datetime.fromisoformat(day) + datetime.timedelta(milliseconds=piece.start)
            lines += ["#EXT-X-DISCONTINUITY"] if end else []
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{moment.astimezone().isoformat(timespec='milliseconds')}")
        end = piece.start + piece.length
        lines += [f"#EXTINF:{piece.length / 1000:.3f},", f"/{number}/media/{day}/{piece.start}-{piece.start + 1}?bare"]
    if not following:
        lines.append("#EXT-X-ENDLIST")
    return Response("\n".join(lines) + "\n", mimetype="application/vnd.apple.mpegurl")


def keep_clean():
    while True:
        try:
            clean([lens.archive for lens in lenses], config.get("keep_days", 31), config.get("keep_free_gb", 80))
        except OSError:
            logging.exception("could not clean the archive")
        time.sleep(600)


if __name__ == "__main__":
    recorder.start()
    threading.Thread(target=keep_clean, name="clean", daemon=True).start()
    app.run(host=config.get("host", "0.0.0.0"), port=config.get("port", 5001), threaded=True)
