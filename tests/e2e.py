#!/usr/bin/env python3
"""End-to-end tests for the anki-review scripts.

Runs entirely against a THROWAWAY COPY of your collection in a temp dir:
never writes to your real data directory, never uses credentials, never
touches the network (sync runs against a stub ankisync.py). Requires an
existing collection with due cards (run ankisync.py once first).

Usage: python3 tests/e2e.py
"""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
from urllib.parse import unquote

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)
from render import Media, clean, pitch_text, reading, render_back  # noqa: E402
from review import can_play_audio, japanese_voice, next_queued, terminal_shows_images, wrap  # noqa: E402

REAL = os.environ.get("ANKI_CLI_DIR") or os.path.expanduser("~/.local/share/anki-cli")
REAL_COL = os.path.join(REAL, "collection.anki2")

HIGH = '<span style="display:inline-block;"><span style="display:inline;">{}</span><span style="border-top-style:solid;{}"></span></span>'
DROP = "border-right-style:solid;"

passed, failed = [], []
CLEAR_SEQ = "\x1b[2J\x1b[H"


def check(name, cond, detail=""):
    (passed if cond else failed).append((name, detail))
    print(("PASS " if cond else "FAIL ") + name + (("  | " + str(detail)) if detail and not cond else ""))


def env_for(box, extra=None):
    env = dict(os.environ, ANKI_CLI_DIR=box)
    for name in ("ANKI_USER", "ANKI_PASS", "TMUX", "SSH_CONNECTION", "SSH_TTY", "KITTY_WINDOW_ID",
                 "WEZTERM_PANE", "TERM_PROGRAM"):
        env.pop(name, None)
    env["TERM"] = "xterm"
    env.update(extra or {})
    return env


def run(*args, box=None, stdin=None, scripts=SCRIPTS, script="review.py"):
    return subprocess.run([sys.executable, os.path.join(scripts, script), *args],
                          capture_output=True, text=True, env=env_for(box), input=stdin, timeout=60)


def tty_session(steps, *args, box, scripts=SCRIPTS, rows=40, cols=80, env=None):
    """Run review.py on a real pty. Steps are (keys, seconds to wait before them);
    keys may instead be (rows, cols), which resizes the window."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    before = termios.tcgetattr(slave)
    proc = subprocess.Popen([sys.executable, os.path.join(scripts, "review.py"), *args],
                            stdin=slave, stdout=slave, stderr=slave, env=env_for(box, env),
                            start_new_session=True)
    out = b""

    def pump(seconds):
        nonlocal out
        end = time.time() + seconds
        while time.time() < end:
            if select.select([master], [], [], 0.02)[0]:
                try:
                    out += os.read(master, 65536)
                except OSError:
                    return

    pump(1.0)
    for keys, wait in steps:
        pump(wait)
        if isinstance(keys, tuple):
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", *keys, 0, 0))
            # the child has no controlling tty here, so the kernel won't send this
            proc.send_signal(signal.SIGWINCH)
            out += b"<RESIZED>"
        else:
            os.write(master, keys.encode())
    deadline = time.time() + 15
    while proc.poll() is None and time.time() < deadline:
        pump(0.1)
    pump(0.1)
    if proc.poll() is None:
        proc.kill()
    after = termios.tcgetattr(slave)
    # PENDIN is set by the kernel, not by review.py, when the tty goes back to
    # canonical mode with input still queued (macOS does this); it isn't a setting
    after[3] &= ~getattr(termios, "PENDIN", 0)
    before[3] &= ~getattr(termios, "PENDIN", 0)
    restored = after == before
    os.close(master)
    os.close(slave)
    return proc.returncode, out.decode(errors="replace"), restored


def revlog(box):
    db = sqlite3.connect(os.path.join(box, "collection.anki2"))
    try:
        return db.execute("select cid, ease, time from revlog order by id").fetchall()
    finally:
        db.close()


def suspended(box):
    db = sqlite3.connect(os.path.join(box, "collection.anki2"))
    try:
        return {cid for (cid,) in db.execute("select id from cards where queue = -1")}
    finally:
        db.close()


def first_note(box):
    """Fields of the card a session on this copy starts with, so media checks
    can follow whatever deck happens to be first instead of assuming one."""
    from anki.collection import Collection
    col = Collection(os.path.join(box, "collection.anki2"))
    try:
        card, _ = next_queued(col, False)
        return "\x1f".join(col.get_note(card.card.note_id).fields) if card else ""
    finally:
        col.close()


def fresh(box):
    shutil.copy(REAL_COL, box)
    return revlog(box)


def stub_scripts(body):
    """A copy of the scripts whose ankisync.py is a stub, so sync never hits the network."""
    d = tempfile.mkdtemp(prefix="anki-review-stub-")
    shutil.copy(os.path.join(SCRIPTS, "review.py"), d)
    shutil.copy(os.path.join(SCRIPTS, "render.py"), d)
    path = os.path.join(d, "ankisync.py")
    with open(path, "w") as f:
        f.write(f"import os, sys, time\n{body}\n")
    return d


def test_render():
    check("speech gets kana only",
          reading("３日[みっか] 前[まえ]に 喧嘩[けんか]して") == "みっかまえにけんかして"
          and reading("<ruby>面<rt>おも</rt></ruby><ruby>白<rt>しろ</rt></ruby>い") == "おもしろい"
          and reading("食[た;h]べる") == "たべる")
    check("ruby merges into one word",
          clean("<ruby><rb>面</rb><rt>おも</rt></ruby><ruby><rb>白</rb><rt>しろ</rt></ruby>い") == "面白(おもしろ)い")
    check("markup stripped",
          clean("<style>x</style><div>a</div>[sound:a.mp3][anki:play:a:0]<!-- c --><img src='i.webp'>") == "a")
    only_b = Media(image=lambda n: n == "b.webp", audio=lambda n: n == "b.mp3")
    check("media shown only where allowed",
          clean("<img src='a.webp'><img src='b.webp'>[sound:a.mp3][sound:b.mp3]", media=only_b)
          == "[image: b.webp][audio: b.mp3]")
    check("percent-encoded image names", clean("<img src='a%20b.png'>", media=Media(image=lambda n: n == "a b.png"))
          == "[image: a b.png]")
    check("heiban", pitch_text("ワ" + HIGH.format("タシ", "")) == "ワ↗タシ (平板)")
    check("nakadaka", pitch_text("ア" + HIGH.format("ナ", DROP) + "タ") == "ア↗ナ↘タ (起伏)")
    check("atamadaka has no rise", pitch_text(HIGH.format("カ", DROP) + "レ") == "カ↘レ (起伏)")
    check("alternatives labelled separately",
          pitch_text("ヒ" + HIGH.format("ト", "") + "・ヒ" + HIGH.format("ト", DROP)) == "ヒ↗ト (平板)・ヒ↗ト↘ (起伏)")
    back = render_back("<div><ruby><rb>父</rb><rt>ちち</rt></ruby></div><div>father</div>", {
        "Word": "父", "Word Reading": "ちち", "Word Furigana": "父[ちち]", "Word Meaning": "father",
        "Word Audio": "[sound:a.mp3]", "Frequency": "681",
        "Pitch Accent": "チ" + HIGH.format("チ", DROP)})
    check("audio field shown once, image not repeated", render_back(
        "<div>a</div><img src='i.webp'>", {"Picture": "<img src='i.webp'>", "Word Audio": "[sound:a.mp3]"},
        Media(image=lambda n: True, audio=lambda n: True))
        == "a\n[image: i.webp]\nWord Audio: [audio: a.mp3]")
    check("cloze markup isn't repeated under the answer", render_back(
        "留学するにあたって、ビザの手続きをした。",
        {"Text": "留学する{{c1::にあたって}}、ビザの手続きをした。",
         "Back Extra": "N2 · formal"})
        == "留学するにあたって、ビザの手続きをした。\nBack Extra: N2 · formal")
    check("cloze hints are stripped too", render_back(
        "彼は医者として働いている。",
        {"Text": "彼は医者{{c1::として::role}}働いている。"})
        == "彼は医者として働いている。")
    check("target word kept as bold colour on a terminal",
          clean("<b>身内</b>に<strong class='x'>医者</strong>", emphasis=True)
          == "\x1b[1;38;2;129;216;208m身内\x1b[0mに\x1b[1;38;2;129;216;208m医者\x1b[0m")
    check("bold dropped when not on a terminal", clean("<b>身内</b>に") == "身内に")
    check("emphasis doesn't make the back repeat its fields", render_back(
        "<div><b>身内</b>に医者がいる。</div>", {"SentKanji": "<b>身内</b>に医者がいる。"}, emphasis=True)
        == "\x1b[1;38;2;129;216;208m身内\x1b[0mに医者がいる。")
    check("back adds only what the template hid",
          back == "父(ちち)\nfather\nFrequency: 681\nPitch Accent: チ↗チ↘ (起伏)", back)


def test_terminal_checks():
    colored = "\x1b[34m12\x1b[0m + \x1b[31m\x1b[4m3\x1b[0m"
    check("colour escapes take no width", wrap(colored, 6) == [colored], wrap(colored, 6))
    bin_dir = tempfile.mkdtemp(prefix="anki-review-bin-")
    mpv = os.path.join(bin_dir, "mpv")
    with open(mpv, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(mpv, 0o755)
    try:
        check("kitty shows images", terminal_shows_images({"KITTY_WINDOW_ID": "1"}))
        check("xterm-kitty over ssh shows images", terminal_shows_images({"TERM": "xterm-kitty"}))
        check("iTerm2 shows images", terminal_shows_images({"TERM_PROGRAM": "iTerm.app"}))
        check("plain xterm doesn't", not terminal_shows_images({"TERM": "xterm-256color"}))
        check("tmux inside kitty doesn't",
              not terminal_shows_images({"TMUX": "/tmp/s", "KITTY_WINDOW_ID": "1", "TERM": "screen"}))
        check("mpv plays audio", can_play_audio({"PATH": bin_dir}))
        check("no player, no audio", not can_play_audio({"PATH": os.path.dirname(bin_dir) + "/nope"}))
        check("ssh, no audio", not can_play_audio({"PATH": bin_dir, "SSH_CONNECTION": "1 2 3 4"}))
    finally:
        shutil.rmtree(bin_dir)


def fake_players(box):
    """mpv and `say` replaced by scripts that log what they were asked to play,
    so tests can assert on sound without making any."""
    bin_dir = os.path.join(box, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    log = os.path.join(box, "played.log")
    with open(os.path.join(bin_dir, "mpv"), "w") as f:
        f.write(f'#!/bin/sh\necho "mpv $*" >> {log}\n')
    with open(os.path.join(bin_dir, "say"), "w") as f:
        f.write('#!/bin/sh\n'
                'if [ "$1" = "-v" ] && [ "$2" = "?" ]; then\n'
                '  echo "Kyoko               ja_JP    # hello"\n'
                '  exit 0\n'
                'fi\n'
                f'echo "say $*" >> {log}\n')
    for name in ("mpv", "say"):
        os.chmod(os.path.join(bin_dir, name), 0o755)
    return {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}, log


def played(log):
    if not os.path.exists(log):
        return []
    with open(log) as f:
        return [line.strip() for line in f if line.strip()]


def download_media(box):
    media = os.path.join(box, "collection.media")
    os.makedirs(media, exist_ok=True)
    db = sqlite3.connect(os.path.join(box, "collection.anki2"))
    for (fields,) in db.execute("select flds from notes"):
        for name in re.findall(r"\[sound:([^\]]+)\]", fields):
            open(os.path.join(media, name), "w").close()
    db.close()
    return media


def clip_orders(box, media):
    """For one card of every note type that records both a word and a sentence:
    does card_sounds put the word first and the sentence second?"""
    import review
    from anki.collection import Collection
    saved, review.MEDIA_DIR = review.MEDIA_DIR, media
    col = Collection(os.path.join(box, "collection.anki2"))
    try:
        orders, tried = {}, {}
        for mid, card_id in col.db.all("select n.mid, c.id from cards c join notes n on n.id = c.nid "
                                       "where n.flds like '%[sound:%' order by c.id"):
            name = col.models.get(mid)["name"]
            if name in orders or tried.get(mid, 0) >= 20:  # a note type's first cards can be odd ones
                continue
            tried[mid] = tried.get(mid, 0) + 1
            card = col.get_card(card_id)
            sentences = review.sentence_files(col.get_note(card.nid))
            clips = [os.path.basename(s.path) for s in review.card_sounds(col, card) if s.path]
            if sentences and len(clips) > 1:
                orders[name] = clips[0] not in sentences and clips[1] in sentences
        return orders
    finally:
        col.close()
        review.MEDIA_DIR = saved


def first_sentence_files(box):
    """Sentence recordings of the card a session on this copy starts with."""
    from anki.collection import Collection
    from review import sentence_files
    col = Collection(os.path.join(box, "collection.anki2"))
    try:
        card, _ = next_queued(col, False)
        return sentence_files(col.get_note(card.card.note_id)) if card else []
    finally:
        col.close()


def test_audio(box):
    fresh(box)
    check("no say, no speech", japanese_voice({"PATH": "/nonexistent"}) == ())

    env, log = fake_players(box)
    # the fake players are shell scripts appending to a log, so they need a
    # beat longer than a real player would before the session tears them down
    flip = [(" ", 0.6), ("q", 0.6)]

    # nothing downloaded: the reading field is spoken rather than guessed from kanji
    _, out, _ = tty_session(flip, "--no-sync", box=box, env=env)
    spoken = [line for line in played(log) if line.startswith("say ")]
    check("no recordings: the reading is synthesised", spoken, out[-300:])
    check("speech uses a Japanese voice", spoken and spoken[0].startswith("say -v Kyoko "), spoken)
    check("kanji is never fed to the synthesiser",
          spoken and not any("一" <= ch <= "鿿" for ch in spoken[0]), spoken)
    check("r replay hint offered", "r replay" in out, out[-300:])

    # with recordings on disk, the real player takes over and both cues are offered
    if os.path.exists(log):
        os.remove(log)
    media = download_media(box)
    _, out, _ = tty_session(flip, "--no-sync", box=box, env=env)
    lines = played(log)
    check("recordings play through the audio player",
          lines and lines[0].startswith("mpv ") and media in lines[0], lines)
    check("recordings beat speech", not any(line.startswith("say ") for line in lines), lines)
    check("word and sentence both offered", "r word" in out and "s sentence" in out, out[-300:])

    # r and s replay without ending the screen, so neither can grade a card
    if os.path.exists(log):
        os.remove(log)
    base = revlog(box)
    _, out, _ = tty_session([(" ", 0.6), ("r", 0.6), ("s", 0.6), ("q", 0.6)],
                            "--no-sync", box=box, env=env)
    check("r and s replay", len(played(log)) == 3, played(log))
    check("replaying never grades", revlog(box) == base, len(revlog(box)) - len(base))

    # templates list their clips in either order; the keys must not depend on it
    orders = clip_orders(box, media)
    check("word first, sentence second, whatever the template's order", all(orders.values()), orders)
    files = [os.path.basename(line.split(" ", 3)[-1]) for line in played(log)]
    sentences = first_sentence_files(box)
    check("the flip and r play the word, s the sentence",
          not sentences or len(files) != 3
          or (files[0] == files[1] and files[0] not in sentences and files[2] in sentences), files)

    if os.path.exists(log):
        os.remove(log)
    tty_session(flip, "--no-sync", "--no-audio", box=box, env=env)
    check("--no-audio stays silent", played(log) == [], played(log))

    if os.path.exists(log):
        os.remove(log)
    tty_session(flip, "--no-sync", box=box, env={**env, "SSH_CONNECTION": "1 2 3 4"})
    check("ssh stays silent", played(log) == [], played(log))

    shutil.rmtree(media)
    shutil.rmtree(os.path.join(box, "bin"))


def scheduling(box):
    """Everything about a card that reviewing would change."""
    db = sqlite3.connect(os.path.join(box, "collection.anki2"))
    try:
        return db.execute("select id, did, type, queue, due, ivl, factor, reps, lapses, left, data "
                          "from cards order by id").fetchall()
    finally:
        db.close()


def sentence_file(box, card_id):
    """The recording a listening session plays for this card, as review.py picks it."""
    import review
    from anki.collection import Collection
    saved, review.MEDIA_DIR = review.MEDIA_DIR, os.path.join(box, "collection.media")
    col = Collection(os.path.join(box, "collection.anki2"))
    try:
        sound = review.sentence_sound(col, col.get_card(int(card_id)))
        return sound.path if sound else ""
    finally:
        col.close()
        review.MEDIA_DIR = saved


def test_listen(box):
    base = fresh(box)
    env, log = fake_players(box)
    media = download_media(box)
    before = scheduling(box)
    listen_log = os.path.join(box, "listen.json")

    def reset():
        if os.path.exists(log):
            os.remove(log)

    def read_log():
        with open(listen_log) as f:
            return json.load(f)

    # hear first: the recording starts on its own and the card stays out of sight
    code, out, restored = tty_session([("q", 0.8)], "--listen", box=box, env=env)
    lines = played(log)
    check("listening plays the sentence unprompted",
          code == 0 and len(lines) == 1 and lines[0].startswith("mpv ") and media in lines[0], lines)
    check("the card is hidden until asked for", "space show" in out and "got it" not in out, out[-300:])
    check("quitting before the card records nothing", not os.path.exists(listen_log))
    check("listening restores the terminal", restored and out.count("\x1b[?1049l") == 1)

    reset()
    code, out, _ = tty_session([(" ", 0.6), ("1", 0.6), ("q", 0.6)], "--listen", box=box, env=env)
    doc = read_log() if os.path.exists(listen_log) else {"cards": {}, "days": {}}
    first = next(iter(doc["cards"]), "")
    check("a rating is kept beside the collection",
          code == 0 and len(doc["cards"]) == 1 and doc["cards"][first]["score"] == "missed", doc)
    check("each day's tally is kept", [sum(d.values()) for d in doc["days"].values()] == [1], doc["days"])
    check("listening never grades or reschedules", revlog(box) == base and scheduling(box) == before)
    check("listening summary on exit", "1 heard: 0 got, 0 partly, 1 missed." in out, out[-200:])

    reset()
    tty_session([("r", 0.6), (" ", 0.6), ("r", 0.6), ("q", 0.6)], "--listen", box=box, env=env)
    lines = played(log)
    check("r replays the sentence before and after the card",
          len(lines) == 3 and len(set(lines)) == 1, lines)
    check("replaying rates nothing", len(read_log()["cards"]) == 1)

    # a sentence that was missed comes back first, but not until the next day
    reset()
    tty_session([("q", 0.8)], "--listen", box=box, env=env)
    missed = sentence_file(box, first)
    check("a sentence missed today is not repeated today",
          missed and played(log) and not played(log)[0].endswith(missed), played(log))
    doc["cards"][first]["last"] -= 2 * 86400
    with open(listen_log, "w") as f:
        json.dump(doc, f)
    reset()
    tty_session([("q", 0.8)], "--listen", box=box, env=env)
    check("a sentence missed earlier comes back first",
          missed and played(log) and played(log)[0].endswith(missed), played(log))

    # space on the card means it was understood; a batch stops at its count
    code, out, _ = tty_session([(" ", 0.5), (" ", 0.5), (" ", 0.5), ("2", 0.5), ("q", 0.5)],
                               "--listen", "2", box=box, env=env)
    doc = read_log()
    check("space on the card counts as understood, 2 as partly",
          sorted(c["score"] for c in doc["cards"].values()) == ["got", "partly"], doc["cards"])
    check("listening batch stops at count", "2 heard." in out and "2 heard: 1 got, 1 partly, 0 missed." in out,
          out[-300:])
    check("a sentence heard twice is counted twice", doc["cards"][first]["n"] == 2, doc["cards"][first])

    with open(listen_log, "w") as f:
        f.write("{not json")
    code, out, _ = tty_session([(" ", 0.5), ("3", 0.5), ("q", 0.5)], "--listen", box=box, env=env)
    check("a damaged log is set aside, not trusted",
          code == 0 and os.path.exists(listen_log + ".bad") and len(read_log()["cards"]) == 1, out[-200:])

    code, out, _ = tty_session([("q", 0.5)], "--listen", "--deck", "no such deck", box=box, env=env)
    check("listening refuses an unknown deck", code == 1 and "no deck named" in out, out[-200:])
    code, out, _ = tty_session([("q", 0.5)], "--listen", "--no-audio", box=box, env=env)
    check("listening without sound is refused", code == 1 and "--listen needs" in out, out[-200:])
    r = run("--listen", box=box, stdin="q")
    check("listening needs a terminal", r.returncode == 1 and "--listen needs" in r.stderr
          and "Traceback" not in r.stderr, r.stderr[-200:])
    check("listening left scheduling alone throughout", revlog(box) == base and scheduling(box) == before)

    shutil.rmtree(media)
    shutil.rmtree(os.path.join(box, "bin"))
    for leftover in (listen_log, listen_log + ".bad"):
        if os.path.exists(leftover):
            os.remove(leftover)


def test_media_on_screen(box):
    fresh(box)
    steps = [(" ", 0.3), ("q", 0.2)]
    _, out, _ = tty_session(steps, "--no-sync", box=box, env={"TMUX": "/tmp/s", "KITTY_WINDOW_ID": "1"})
    check("tmux hides media", "1 again" in out and "[image:" not in out and "[audio:" not in out, out[-300:])

    bin_dir = os.path.join(box, "bin")
    os.makedirs(bin_dir)
    with open(os.path.join(bin_dir, "mpv"), "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(os.path.join(bin_dir, "mpv"), 0o755)
    capable = {"KITTY_WINDOW_ID": "1", "PATH": bin_dir + os.pathsep + os.environ["PATH"]}

    _, out, _ = tty_session(steps, "--no-sync", box=box, env=capable)
    check("capable terminal, no local files: hidden", "[image:" not in out and "[audio:" not in out, out[-300:])

    media = os.path.join(box, "collection.media")
    os.makedirs(media, exist_ok=True)
    db = sqlite3.connect(os.path.join(box, "collection.anki2"))
    for (fields,) in db.execute("select flds from notes"):
        for name in re.findall(r"""src=["']?([^"'\s>]+)|\[sound:([^\]]+)\]""", fields):
            open(os.path.join(media, unquote(name[0]) or name[1]), "w").close()
    db.close()
    has_image = "<img" in first_note(box)
    _, out, _ = tty_session(steps, "--no-sync", box=box, env=capable)
    check("capable terminal, local files: shown",
          "[audio:" in out and ("[image:" in out) == has_image, out[-400:])
    shutil.rmtree(media)
    shutil.rmtree(bin_dir)


def test_review(box):
    base = fresh(box)

    r = run("--stats", "--json", box=box)
    check("stats json", r.returncode == 0 and "total_due" in json.loads(r.stdout), r.stdout + r.stderr)
    check("recent-fails json", "cards" in json.loads(run("--recent-fails", "--json", box=box).stdout))

    code, out, restored = tty_session([(" ", 0.3), ("1", 0.3), ("q", 0.2)], "--no-sync", box=box)
    log = revlog(box)
    check("space flips, 1 grades Again", code == 0 and len(log) == len(base) + 1 and log[-1][1] == 1, out[-300:])
    check("thinking time recorded", log[-1][2] >= 300, log[-1])
    check("terminal restored", restored)
    check("alt screen left", out.count("\x1b[?1049l") == 1)
    check("exit summary", "1 graded" in out, out[-200:])
    counts = re.findall(r"\x1b\[34m(?:\x1b\[4m)?\d+\x1b\[0m \+ \x1b\[31m(?:\x1b\[4m)?\d+\x1b\[0m"
                        r" \+ \x1b\[32m(?:\x1b\[4m)?\d+\x1b\[0m · ", out)
    check("header shows new + learn + review in Anki colours", counts, out[:300])
    check("current queue underlined", all(c.count("\x1b[4m") == 1 for c in counts), counts)
    r = json.loads(run("--recent-fails", "--json", box=box).stdout)
    check("failed card is listed", r["cards"] and r["cards"][0]["card_id"] == log[-1][0], r)

    base = fresh(box)
    code, out, _ = tty_session([(" ", 0.1), ("\n", 0.2), ("q", 0.2)], "--no-sync", box=box)
    check("space on back grades Good", revlog(box)[-1][1] == 3 and len(revlog(box)) == len(base) + 1)

    base = fresh(box)
    code, out, _ = tty_session([(" ", 0.1), ("3", 0.2), ("u", 0.3), ("q", 0.2)], "--no-sync", box=box)
    check("u on the next front undoes", code == 0 and revlog(box) == base, len(revlog(box)) - len(base))
    check("undo refuses when empty",
          "nothing to undo" in tty_session([("u", 0.1), ("q", 0.3)], "--no-sync", box=box)[1])

    base = fresh(box)
    before = suspended(box)
    code, out, _ = tty_session([("5", 0.2), (" ", 0.2), ("5", 0.2), ("q", 0.2)], "--no-sync", box=box)
    check("5 suspends from the front and the back, without grading",
          code == 0 and len(suspended(box)) == len(before) + 2 and revlog(box) == base, out[-200:])
    check("exit summary counts suspensions", "0 graded, 2 suspended" in out, out[-200:])
    fresh(box)
    code, out, _ = tty_session([("5", 0.2), ("u", 0.3), ("q", 0.2)], "--no-sync", box=box)
    check("u brings a suspended card back", code == 0 and suspended(box) == before, out[-200:])

    base = fresh(box)
    code, out, _ = tty_session([(" ", 0.1), ("3", 0.2), (" ", 0.1), ("3", 0.2), ("q", 0.2)],
                               "2", "--no-sync", box=box)
    check("batch stops at count", "2 done." in out and len(revlog(box)) == len(base) + 2, out[-200:])

    base = fresh(box)
    code, out, _ = tty_session([(" ", 0.1), ("\x1b[15~", 0.2), ("\x1b[A", 0.1), ("q", 0.2)], "--no-sync", box=box)
    check("function keys never grade", code == 0 and revlog(box) == base)

    base = fresh(box)
    code, out, _ = tty_session([(" ", 0.1), ("j", 0.2), ("j", 0.1), ("q", 0.2)], "--no-sync", box=box, rows=4)
    left = [int(n) for n in re.findall(r"scroll \((\d+) more\)", out)]
    check("tiny window scrolls", len(left) >= 2 and left[-1] == left[-2] - 1, left)
    check("scrolling reaches the last line", "scroll (0 more)" in tty_session(
        [(" ", 0.1)] + [("j", 0.03)] * 60 + [("q", 0.2)], "--no-sync", box=box, rows=6, cols=40)[1])

    r = run("--no-sync", box=box, stdin=" 3q")
    check("piped keys work", r.returncode == 0 and "Traceback" not in r.stderr, r.stderr[-200:])
    for name, stdin in [("EOF", ""), ("EOF on back", " ")]:
        r = run("--no-sync", box=box, stdin=stdin)
        check(f"piped {name} clean", r.returncode == 0 and "Traceback" not in r.stderr, r.stderr[-200:])


def test_sync(box):
    fresh(box)
    with open(os.path.join(box, ".ankiauth.json"), "w") as f:
        f.write("{}")
    marker = os.path.join(box, "sync-count")
    count = f"open({marker!r}, 'a').write('x')"

    d = stub_scripts(count)
    code, out, _ = tty_session([(" ", 0.1), ("3", 0.2), ("q", 0.2)], box=box, scripts=d)
    check("syncs on start and after grading", code == 0 and len(open(marker).read()) == 2, out[-200:])
    os.remove(marker)
    tty_session([("q", 0.1)], box=box, scripts=d)
    check("no exit sync without grades", len(open(marker).read()) == 1)
    shutil.rmtree(d)

    d = stub_scripts("print('CONFLICT'); sys.exit(2)")
    code, out, _ = tty_session([("q", 0.3)], box=box, scripts=d)
    check("conflict is surfaced, session continues", code == 0 and "sync conflict" in out, out[-300:])
    shutil.rmtree(d)

    d = stub_scripts("print('offline or AnkiWeb unreachable'); sys.exit(1)")
    code, out, _ = tty_session([("q", 0.3)], box=box, scripts=d)
    check("sync failure doesn't block review", code == 0 and "offline or AnkiWeb" in out, out[-300:])
    shutil.rmtree(d)

    d = stub_scripts("time.sleep(30)")
    start = time.time()
    code, out, _ = tty_session([("x", 0.1), ("q", 0.3)], box=box, scripts=d)
    check("any key skips a hung sync", code == 0 and time.time() - start < 10 and "sync skipped" in out, out[-300:])
    shutil.rmtree(d)

    os.remove(os.path.join(box, ".ankiauth.json"))
    d = stub_scripts(count)
    tty_session([("q", 0.1)], box=box, scripts=d)
    check("no saved auth means no sync", not os.path.exists(marker) or len(open(marker).read()) == 1)
    shutil.rmtree(d)


def test_resize(box):
    fresh(box)
    code, out, restored = tty_session([((40, 30), 0.8), ("q", 0.8)], "--no-sync", "--no-audio", box=box)
    before, _, after = out.partition("<RESIZED>")
    plain = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", after.rpartition(CLEAR_SEQ)[2].partition("\x1b[?1049l")[0])
    widest = max((len(line) + sum(1 for ch in line if ord(ch) > 0x2E7F) for line in plain.split("\r\n")[:-1]), default=0)  # the footer is left to the terminal to wrap
    check("resize redraws without a key", CLEAR_SEQ in after, after[-300:])
    check("redraw fits the new width", 0 < widest <= 30, plain[-300:])
    check("resize then quit exits cleanly", code == 0 and restored, out[-300:])


def test_cli_edges(box, empty):
    fresh(box)
    r = run("--deck", "no such deck", "--stats", "--json", box=box)
    check("unknown deck refused", r.returncode == 1 and "error" in json.loads(r.stdout), r.stdout + r.stderr)

    r = run("--list-decks", box=box)
    rows = [line.split("\t") for line in r.stdout.splitlines()]
    names = [row[0] for row in rows]
    decks = json.loads(run("--stats", "--json", box=box).stdout)["decks"]
    check("--list-decks prints every deck by full name",
          r.returncode == 0 and set(names) >= {d["deck"] for d in decks}, r.stdout + r.stderr)
    want = {d["deck"]: [str(d["new"]), str(d["learning"]), str(d["review"])] for d in decks}
    check("--list-decks shows each deck's due counts",
          all(row[1:] == want.get(row[0], ["0", "0", "0"]) for row in rows), r.stdout)
    check("--list-decks names are accepted by --deck",
          run("--deck", names[-1], "--stats", "--json", box=box).returncode == 0, names[-1:])

    r = run("--stats", "--json", box=empty)
    check("missing collection fails fast", r.returncode == 1 and "error" in json.loads(r.stdout), r.stdout + r.stderr)
    check("no stray collection", not os.path.exists(os.path.join(empty, "collection.anki2")))

    r = run(box=empty, script="ankisync.py")
    check("ankisync no-auth", r.returncode == 1 and "No saved auth" in (r.stdout + r.stderr), r.stdout + r.stderr)
    os.remove(os.path.join(empty, "collection.anki2"))
    check("ankisync conflict flags", "--download" in run("--help", box=box, script="ankisync.py").stdout)

    link = os.path.join(empty, "ank")
    os.symlink(os.path.join(SCRIPTS, "review.py"), link)
    # the shebang finds python3 on PATH; put the one with anki installed first
    path = os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]
    r = subprocess.run([link, "--stats"], capture_output=True, text=True,
                       env=env_for(box, {"PATH": path}), timeout=60)
    check("runs through a symlink", r.returncode == 0, r.stderr[-300:])
    check("script is executable", os.stat(os.path.join(SCRIPTS, "review.py")).st_mode & stat.S_IXUSR)


def main():
    if not os.path.exists(REAL_COL):
        sys.exit(f"no collection at {REAL_COL}; run scripts/ankisync.py first")

    box = tempfile.mkdtemp(prefix="anki-review-e2e-")
    empty = tempfile.mkdtemp(prefix="anki-review-empty-")
    try:
        before = os.stat(REAL_COL)
        test_render()
        test_terminal_checks()
        test_media_on_screen(box)
        test_audio(box)
        test_listen(box)
        test_review(box)
        test_sync(box)
        test_resize(box)
        test_cli_edges(box, empty)
        after = os.stat(REAL_COL)
        check("real collection untouched", (after.st_mtime, after.st_size) == (before.st_mtime, before.st_size))
    finally:
        shutil.rmtree(box, ignore_errors=True)
        shutil.rmtree(empty, ignore_errors=True)

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    for name, detail in failed:
        print(f"  FAILED: {name} — {detail}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
