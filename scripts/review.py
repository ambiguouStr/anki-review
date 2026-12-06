#!/usr/bin/env python3
"""Single-keypress Anki reviewer for the terminal, on the real Anki v3 scheduler.

Data lives in $ANKI_CLI_DIR (default ~/.local/share/anki-cli).

Usage:
  ank                   # review 10 cards, then offer another batch
  ank 5                 # batch of 5 (0 = no limit)
  ank --deck "Name"     # pin the session to one deck
  ank --no-sync         # skip the automatic AnkiWeb sync
  ank --no-audio        # stay silent on the card back
  ank --stats [--json]  # due counts per deck
  ank --recent-fails [--json]  # cards you recently pressed Again on

Keys:
  space/enter  flip, then grade Good
  1/2/3/4      Again / Hard / Good / Easy
  5            suspend the card (front or back; u brings it back)
  r/s          replay the word / play the sentence, when the back has audio
  u            undo the previous grade or suspension (any time)
  j/k          scroll, when the card is taller than the window
  q            quit
"""
import argparse
import functools
import json as jsonlib
import os
import re
import select
import shutil
import subprocess
import sys
import termios
import time
import tty
import unicodedata
from typing import NamedTuple

from anki.collection import Collection  # must come first: anki.cards alone hits a circular import
from anki.decks import DeckId
from anki.errors import DBError
from anki.consts import QUEUE_TYPE_SUSPENDED
from anki.scheduler.v3 import CardAnswer

from render import Media, clean, reading, render_back

DATA_DIR = os.environ.get("ANKI_CLI_DIR") or os.path.expanduser("~/.local/share/anki-cli")
COL_PATH = os.path.join(DATA_DIR, "collection.anki2")
AUTH_PATH = os.path.join(DATA_DIR, ".ankiauth.json")
MEDIA_DIR = os.path.join(DATA_DIR, "collection.media")
SYNC_SCRIPT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "ankisync.py")

RATINGS = {
    "1": CardAnswer.AGAIN,
    "2": CardAnswer.HARD,
    "3": CardAnswer.GOOD,
    "4": CardAnswer.EASY,
}
FLIP_KEYS = (" ", "\n", "\r")
SUSPEND_KEY = "5"
BIDI_MARKS = dict.fromkeys(range(0x2066, 0x206A))  # Anki's i18n wraps numbers in these

ENTER_ALT_SCREEN = "\x1b[?1049h\x1b[?25l"
LEAVE_ALT_SCREEN = "\x1b[?25h\x1b[?1049l"
CLEAR = "\x1b[2J\x1b[H"
DIM = "\x1b[2m"
RESET = "\x1b[0m"
UNDERLINE = "\x1b[4m"
QUEUE_COLORS = ("\x1b[34m", "\x1b[31m", "\x1b[32m")  # new, learning, review: as in Anki

# kitty, iTerm2, WezTerm and Ghostty speak an inline image protocol
IMAGE_TERMINALS = ("kitty", "iterm.app", "wezterm", "ghostty")
# paplay, pw-play and aplay are absent here on purpose: decks ship mp3
AUDIO_PLAYERS = ("mpv", "ffplay", "afplay")
# every one of these must play and exit on its own, with no window and no chatter
PLAYER_FLAGS = {
    "mpv": ("--no-video", "--really-quiet"),
    "ffplay": ("-nodisp", "-autoexit", "-loglevel", "quiet"),
    "afplay": (),
}
# a field whose name says it holds a reading is the only safe thing to synthesise:
# feeding kanji to a speech engine guesses the very reading the card is testing
READING_FIELDS = ("reading", "kana", "furigana", "読み", "よみ")

JSON_MODE = False


def die(msg: str, code: int = 1):
    if JSON_MODE:
        print(jsonlib.dumps({"error": msg}, ensure_ascii=False))
    else:
        print(msg, file=sys.stderr)
    sys.exit(code)


def terminal_shows_images(env) -> bool:
    """tmux swallows image escapes by default, and it leaves the outer terminal's
    variables in place, so it has to be ruled out before looking at them."""
    if env.get("TMUX"):
        return False
    names = (env.get("TERM_PROGRAM", ""), env.get("TERM", ""))
    return bool(env.get("KITTY_WINDOW_ID") or env.get("WEZTERM_PANE")
                or any(t in name.lower() for t in IMAGE_TERMINALS for name in names))


def is_remote(env) -> bool:
    """Over SSH a local player would make its sound on the remote machine."""
    return bool(env.get("SSH_CONNECTION") or env.get("SSH_TTY"))


def can_play_audio(env) -> bool:
    if is_remote(env):
        return False
    return any(shutil.which(player, path=env.get("PATH")) for player in AUDIO_PLAYERS)


@functools.lru_cache(maxsize=None)
def media_support() -> Media:
    """Media is mentioned only if the file is local and this terminal can use it."""
    tty_out = sys.stdout.isatty()
    images = tty_out and terminal_shows_images(os.environ)
    audio = tty_out and can_play_audio(os.environ)

    def local(name):
        return os.path.exists(os.path.join(MEDIA_DIR, name))

    return Media(image=lambda name: images and local(name),
                 audio=lambda name: audio and local(name))


def japanese_voice(env) -> tuple:
    """macOS `say` with a Japanese voice, for decks whose audio isn't downloaded.
    Asking `say` is the only way to know a voice is actually installed."""
    if not shutil.which("say", path=env.get("PATH")):
        return ()
    try:
        listing = subprocess.run(["say", "-v", "?"], capture_output=True, text=True,
                                 timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ()
    voices = [line.split()[0] for line in listing.splitlines() if "ja_JP" in line]
    if not voices:
        return ()
    # Kyoko is the long-standing default; anything ja_JP beats nothing
    voice = "Kyoko" if "Kyoko" in voices else voices[0]
    return ("say", "-v", voice)


class Sound(NamedTuple):
    """A recording to play, or text to synthesise when there is no recording."""
    path: str = ""
    text: str = ""


class Player:
    """Plays one sound at a time in a child process, so a long recording never
    blocks the keyboard. Starting a sound stops whatever was already playing."""

    def __init__(self, env=None, enabled: bool = True):
        env = os.environ if env is None else env
        self.command = ()
        self.speech = ()
        self.proc = None
        if not (enabled and sys.stdout.isatty() and not is_remote(env)):
            return
        for name in AUDIO_PLAYERS:
            if shutil.which(name, path=env.get("PATH")):
                self.command = (name, *PLAYER_FLAGS[name])
                break
        self.speech = japanese_voice(env)

    @property
    def enabled(self) -> bool:
        return bool(self.command or self.speech)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def play(self, sound: Sound) -> None:
        argv = ()
        if sound.path and self.command:
            argv = (*self.command, sound.path)
        elif sound.text and self.speech:
            argv = (*self.speech, sound.text)
        if not argv:
            return
        self.stop()
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.proc = None  # a player that won't start shouldn't end the session


class Keys:
    """Single-keypress input; reads stdin character by character when piped."""

    def __enter__(self):
        self.fd = sys.stdin.fileno()
        self.is_tty = os.isatty(self.fd)
        if self.is_tty:
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *exc):
        if self.is_tty:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def pressed(self, wait: float) -> bool:
        return bool(select.select([self.fd], [], [], wait)[0])

    def read(self) -> str:
        """One lowercase key; EOF and Ctrl-C read as q."""
        try:
            if not self.is_tty:
                return sys.stdin.read(1).lower() or "q"
            data = os.read(self.fd, 32)
        except KeyboardInterrupt:
            return "q"
        if not data:
            return "q"
        # arrows and F-keys arrive as one escape sequence; F5 is ESC [ 1 5 ~,
        # which must not grade the card as 1
        if data.startswith(b"\x1b"):
            return ""
        return data.decode(errors="ignore")[:1].lower()


def wrap(line: str, width: int) -> list:
    """Hard-wrap by display width; CJK characters take two columns and
    colour escapes take none."""
    rows, row, used = [], "", 0
    in_escape = False
    for ch in line:
        if ch == "\x1b":
            in_escape = True
        if in_escape:
            row += ch
            in_escape = not ch.isalpha()  # an SGR sequence ends at its final letter
            continue
        w = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + w > width:
            rows.append(row)
            row, used = "", 0
        row += ch
        used += w
    rows.append(row)
    return rows


def show(keys: Keys, text: str, footer: str, allowed: tuple, handlers: dict = None) -> str:
    """Draw a screen until a key in `allowed` is pressed. j/k scroll, so a card
    taller than a small tmux pane can still be read in full. Keys in `handlers`
    act without ending the screen, the way replaying audio should."""
    handlers = handlers or {}
    if not sys.stdout.isatty():
        print(f"{text}\n{footer}", flush=True)
        while True:
            key = keys.read()
            if key in handlers:
                handlers[key]()
            elif key in allowed:
                return key
    offset = 0
    while True:
        size = shutil.get_terminal_size()
        body = [row for line in text.split("\n") for row in wrap(line, size.columns)]
        # the hint is always budgeted for, so scrolling can't reflow the footer
        foot = wrap(footer + "  j/k scroll (99 more)", size.columns)
        room = max(1, size.lines - len(foot))
        last = max(0, len(body) - room)
        offset = min(offset, last)
        hint = f"  j/k scroll ({last - offset} more)" if last else ""
        sys.stdout.write(CLEAR + "\n".join(body[offset:offset + room]) + "\n"
                         + f"{DIM}{footer}{hint}{RESET}")
        sys.stdout.flush()
        key = keys.read()
        if key == "j" and offset < last:
            offset += 1
        elif key == "k" and offset:
            offset -= 1
        elif key in handlers:
            handlers[key]()
        elif key in allowed:
            return key


def run_sync(keys: Keys) -> str:
    """Run ankisync.py in a child process (the collection is locked while it
    syncs) so any key can skip a slow network. Returns a problem or ""."""
    print("syncing… (any key to skip)", flush=True)
    proc = subprocess.Popen([sys.executable, SYNC_SCRIPT], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        while proc.poll() is None:
            if keys.pressed(0.05):
                keys.read()
                proc.terminate()
                proc.wait()
                return "sync skipped"
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()
        return "sync skipped"
    if proc.returncode == 0:
        return ""
    if proc.returncode == 2:
        return ("sync conflict, nothing transferred: run ankisync.py with --download "
                "(AnkiWeb wins) or --upload (local wins)")
    lines = proc.stdout.read().strip().splitlines()
    return f"sync failed: {lines[-1] if lines else proc.returncode}"


def due_tree(col):
    """Flat list of (deck_id, full_name, level, new, learning, review) for every deck.
    Tree nodes carry short name components, so the full name is built while walking."""
    out = []

    def walk(node, prefix):
        for c in node.children:
            full = f"{prefix}::{c.name}" if prefix else c.name
            out.append((c.deck_id, full, c.level, c.new_count, c.learn_count, c.review_count))
            walk(c, full)

    walk(col.sched.deck_due_tree(), "")
    return out


class Counts(NamedTuple):
    """Due counts as Anki's reviewer shows them; relearning is part of learning."""
    new: int
    learning: int
    review: int

    def render(self, current: int, color: bool) -> str:
        """`new + learning + review`, coloured blue/red/green with the
        current card's queue underlined, as in Anki's reviewer."""
        if not color:
            return " + ".join(map(str, self))
        return " + ".join(
            f"{QUEUE_COLORS[i]}{UNDERLINE if i == current else ''}{n}{RESET}"
            for i, n in enumerate(self))


def next_queued(col, pinned_deck: bool):
    """Head of the current deck's queue and its Counts; if empty and no deck is
    pinned, switch to the next deck that still has due cards and retry once."""
    out = col.sched.get_queued_cards(fetch_limit=1)
    if not out.cards and not pinned_deck:
        for deck_id, _, _, new, learn, review in due_tree(col):
            if new or learn or review:
                col.decks.select(DeckId(deck_id))
                out = col.sched.get_queued_cards(fetch_limit=1)
                break
    if not out.cards:
        return None, Counts(0, 0, 0)
    return out.cards[0], Counts(out.new_count, out.learning_count, out.review_count)


def card_front(card, emphasis: bool = False) -> str:
    return clean(card.question(), media=media_support(), emphasis=emphasis)


def card_back(col, card, emphasis: bool = False) -> str:
    note = col.get_note(card.nid)
    return render_back(card.answer(), dict(zip(note.keys(), note.fields)), media_support(),
                       emphasis=emphasis)


def sentence_files(note) -> list:
    """File names of the recordings that hold a whole sentence, going by the
    name of the field they sit in (Sentence Audio, SentAudio)."""
    return [file for name, value in zip(note.keys(), note.fields) if "sent" in name.lower()
            for file in re.findall(r"\[sound:([^\]]+)\]", value)]


def card_sounds(col, card) -> list:
    """What to play once the card is flipped, the word first and its sentence
    second: the deck's own recordings when they have been downloaded, otherwise
    synthesised speech of the reading field.
    The rendered answer only carries [anki:play:…] placeholders, so the file
    names have to come from Anki's AV tags."""
    note = col.get_note(card.nid)
    downloaded = []
    for tag in card.answer_av_tags():
        name = getattr(tag, "filename", "")  # a TTSTag carries no file
        if name and os.path.exists(os.path.join(MEDIA_DIR, name)):
            downloaded.append(Sound(path=os.path.join(MEDIA_DIR, name)))
    if downloaded:
        # Templates list their clips in either order: word then sentence on one
        # deck, sentence then word on another. A clip from a field named for the
        # sentence goes second, so the flip, r and s mean the same everywhere.
        whole = sentence_files(note)
        sentences = [s for s in downloaded if os.path.basename(s.path) in whole]
        others = [s for s in downloaded if os.path.basename(s.path) not in whole]
        return others[:1] + sentences + others[1:]
    for name, value in zip(note.keys(), note.fields):
        if any(hint in name.lower() for hint in READING_FIELDS):
            text = reading(value)
            if text:
                return [Sound(text=text)]
    return []


def undo_last(col, done: list) -> bool:
    """Undo until the most recent action is gone: a grade is gone when the
    card's reps drop, a suspension when the card leaves the suspended queue.
    Anki may have stacked an undoable deck switch on top of either."""
    if not done:
        return False
    card_id, suspended = done.pop()
    reps = col.get_card(card_id).reps
    while col.undo_status().undo:
        col.undo()
        card = col.get_card(card_id)
        if (card.queue != QUEUE_TYPE_SUSPENDED) if suspended else (card.reps < reps):
            return True
    return False


def review(col, keys: Keys, player: Player, batch, pinned_deck: bool, notice: str):
    """Review until the user stops. Returns (actions kept as (card id, was a
    suspension), message for after exit)."""
    graded = []
    target = batch
    while True:
        if target is not None and len(graded) >= target:
            key = show(keys, f"{len(graded)} done.", "enter another batch  u undo  q quit",
                       (*FLIP_KEYS, "u", "q"))
            if key in FLIP_KEYS:
                target += batch
            elif key == "u":
                undo_last(col, graded)
            else:
                return graded, ""
            continue

        queued, remaining = next_queued(col, pinned_deck)
        if not queued:
            return graded, "No more cards due."
        card = col.get_card(queued.card.id)
        card.start_timer()
        color = sys.stdout.isatty()
        counts = remaining.render(queued.queue, color=color)
        header = f"{counts} · {col.decks.name(card.did)}"
        if notice:
            header = f"{notice}\n{header}"
            notice = ""

        key = show(keys, f"{header}\n\n{card_front(card, emphasis=color)}",
                   "space flip  5 suspend  u undo  q quit", (*FLIP_KEYS, SUSPEND_KEY, "u", "q"))
        if key == "q":
            return graded, ""
        if key == "u":
            if not undo_last(col, graded):
                notice = "nothing to undo"
            continue
        if key == SUSPEND_KEY:
            col.sched.suspend_cards([card.id])
            graded.append((card.id, True))
            continue

        labels = col.sched.describe_next_states(queued.states)
        labels = [label.translate(BIDI_MARKS) for label in labels]
        footer = (f"1 again {labels[0]}  2 hard {labels[1]}  3 good {labels[2]}  "
                  f"4 easy {labels[3]}  5 suspend  u undo  q quit")
        back = card_back(col, card, emphasis=color)
        cues = card_sounds(col, card) if player.enabled else []
        handlers = {}
        if cues:
            # hearing the word is the point of flipping, so it plays unprompted
            player.play(cues[0])
            handlers["r"] = lambda: player.play(cues[0])
            footer += "  r word" if len(cues) > 1 else "  r replay"
            if len(cues) > 1:
                handlers["s"] = lambda: player.play(cues[1])
                footer += "  s sentence"
        key = show(keys, f"{header}\n\n{back}", footer,
                   (*RATINGS, *FLIP_KEYS, SUSPEND_KEY, "u", "q"), handlers)
        if key == "q":
            return graded, ""
        if key == "u":
            if not undo_last(col, graded):
                notice = "nothing to undo"
            continue
        if key == SUSPEND_KEY:
            col.sched.suspend_cards([card.id])
            graded.append((card.id, True))
            continue
        rating = RATINGS.get(key, CardAnswer.GOOD)  # space/enter means Good, as in Anki
        col.sched.answer_card(col.sched.build_answer(card=card, states=queued.states, rating=rating))
        graded.append((card.id, False))


def session(args):
    batch = args.count or None
    with Keys() as keys:
        can_sync = (keys.is_tty and sys.stdout.isatty()
                    and not args.no_sync and os.path.exists(AUTH_PATH))
        notice = run_sync(keys) if can_sync else ""
        col = open_collection(args.deck)
        player = Player(enabled=not args.no_audio)
        alt = sys.stdout.isatty()
        if alt:
            sys.stdout.write(ENTER_ALT_SCREEN)
        try:
            graded, message = review(col, keys, player, batch, bool(args.deck), notice)
        finally:
            player.stop()  # nothing should still be talking after the session ends
            if alt:
                sys.stdout.write(LEAVE_ALT_SCREEN)
                sys.stdout.flush()
            remaining = sum(next_queued(col, bool(args.deck))[1])
            col.close()
        suspended = sum(s for _, s in graded)
        summary = f"{len(graded) - suspended} graded, "
        if suspended:
            summary += f"{suspended} suspended, "
        print(message or f"{summary}{remaining} left.")
        problem = run_sync(keys) if can_sync and graded else ""
        if problem:
            print(f"{problem}; grades are saved locally.")


def open_collection(deck):
    try:
        col = Collection(COL_PATH)
    except DBError:
        die("the collection is in use by another ank or ankisync.py; try again in a moment")
    if deck:
        did = col.decks.id_for_name(deck)
        if did is None:
            names = ", ".join(d.name for d in col.decks.all_names_and_ids())
            col.close()
            die(f"no deck named {deck!r}; decks: {names}")
        col.decks.select(DeckId(did))
    return col


def stats(col, as_json: bool):
    decks = due_tree(col)
    # top-level deck counts already include their subdecks
    total = sum(nw + l + r for _, _, level, nw, l, r in decks if level == 1)
    if as_json:
        print(jsonlib.dumps({"decks": [
            {"deck": n, "new": nw, "learning": l, "review": r}
            for _, n, _, nw, l, r in decks
        ], "total_due": total}, ensure_ascii=False))
        return
    for _, name, level, nw, l, r in decks:
        mark = f"new {nw}, learning {l}, review {r}" if nw + l + r else "—"
        print(f"{'  ' * (level - 1)}{name.split('::')[-1]}: {mark}")
    print(f"total due: {total}")


def recent_fails(col, as_json: bool, days: int = 2, limit: int = 20):
    """Cards last pressed Again in the past `days` days, newest first."""
    since = int((time.time() - days * 86400) * 1000)
    rows = col.db.all("select cid, max(id) from revlog where ease = 1 and id > ? "
                      "group by cid order by 2 desc limit ?", since, limit)
    cards = []
    for card_id, _ in rows:
        card = col.get_card(card_id)
        cards.append({"card_id": card_id, "deck": col.decks.name(card.did),
                      "front": card_front(card), "back": card_back(col, card)})
    if as_json:
        print(jsonlib.dumps({"cards": cards}, ensure_ascii=False))
        return
    for c in cards:
        print(f"{c['front']}\n---\n{c['back']}\n")
    print(f"{len(cards)} recently failed.")


def main():
    global JSON_MODE
    ap = argparse.ArgumentParser(description="Single-keypress Anki reviewer.")
    ap.add_argument("count", nargs="?", type=int, default=10, help="cards per batch; 0 = no limit")
    ap.add_argument("--deck", default=None, help="pin the session to this deck")
    ap.add_argument("--no-sync", action="store_true", help="skip the automatic AnkiWeb sync")
    ap.add_argument("--no-audio", action="store_true", help="stay silent on the card back")
    ap.add_argument("--stats", action="store_true", help="due counts per deck")
    ap.add_argument("--recent-fails", action="store_true", help="cards recently graded Again")
    ap.add_argument("--json", action="store_true", help="machine-readable --stats/--recent-fails")
    args = ap.parse_args()
    JSON_MODE = args.json

    if not os.path.exists(COL_PATH):
        die(f"no collection at {COL_PATH} — run ankisync.py first (or check ANKI_CLI_DIR)")

    if args.stats or args.recent_fails:
        col = open_collection(args.deck)
        try:
            (stats if args.stats else recent_fails)(col, args.json)
        finally:
            col.close()
    else:
        session(args)


if __name__ == "__main__":
    main()
