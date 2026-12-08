"""The main window: connect the accounts, choose what to move, then find, review and move.

Work runs in a second thread, one task at a time. It talks to the window only through a queue.
"""
import io
import os
import queue
import shutil
import sys
import threading
import tkinter as tk
import traceback
import webbrowser
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk

from tqdm import tqdm

import auth
import common
import config
import history
import runner
import transfer
from common import StopRun, human_time, say
from reports import export, overview
from review_gui import ReviewApp, new_root, scale_of
from spotify_reader import NeedsPremium, check_access
from store import KINDS, NEEDS_REVIEW, Store
from youtube_music import LimitReached

TRIAL = 20  # entries of each kind
NAMES = {
    "songs": "Liked songs",
    "playlists": "Playlists",
    "history": "Most played songs",
    "albums": "Albums",
    "artists": "Artists",
    "podcasts": "Podcasts",
    "episodes": "Saved episodes",
    "audiobooks": "Audiobooks (only listed)",
}
COLUMNS = {"total": "On Spotify", "moved": "Moved", "ready": "Ready", "review": "To review", "pending": "Not searched"}

# Messages tell the user what to do next. In the window that is a button, not a command.
BUTTONS = {
    "setup": 'the "Connect" buttons',
    "setup spotify": 'the "Connect" button next to Spotify',
    "setup youtube": 'the "Connect" button next to YouTube Music',
    "run": 'the "Move" button',
    "run history": 'the "Move" button',
    "review": 'the "Review" button',
    "copy": 'the "Copy" button next to Playlists',
    "verify": 'the "Check" button',
    "verify --requeue": 'the "Check" button, it offers to add them again',
    "export": 'the "Find matches" button',
}

INK, MUTED, GOOD, BAD = "#1b1b1b", "#666666", "#0f7b0f", "#b3261e"
PAGE, CARD = "#f3f3f3", "#ffffff"


# --- between the working thread and the window ------------------------------------------------------


class Stopped(StopRun):
    """The user pressed Stop."""


class _Bar(tqdm):
    """Reports to the window instead of drawing, and notices the Stop button.

    Both places where it can stop come after the last entry was saved.
    """

    def __init__(self, output: "WindowOutput", items, label: str, total: int | None):
        self.output = output
        super().__init__(items, desc=label, total=total, file=io.StringIO(), smoothing=common.SMOOTHING)

    def __iter__(self):
        for item in super().__iter__():
            self.output.check()
            yield item

    def update(self, n=1):
        super().update(n)
        self.output.check()

    def display(self, msg=None, pos=None):
        d = self.format_dict
        self.output.messages.put(("progress", self.desc.strip(": "), d["n"], d["total"] or 0, d["rate"], d["elapsed"]))


class WindowOutput:
    """Takes the place of common.Console."""

    def __init__(self):
        self.messages: queue.Queue = queue.Queue()
        self.stop = threading.Event()

    def say(self, text: str) -> None:
        self.messages.put(("say", text))

    def check(self) -> None:
        if self.stop.is_set():
            raise Stopped("You stopped it. Progress is saved, so you can continue at any time.")

    def sleep(self, seconds: float) -> None:
        self.stop.wait(seconds)
        self.check()

    def how(self, command: str) -> str:
        return BUTTONS[command]

    def bar(self, items, label: str, total: int | None) -> tqdm:
        return _Bar(self, items, label, total)

    def ask(self, title: str, text: str) -> bool:
        """Ask the user from the working thread and wait for the answer."""
        answer: queue.Queue = queue.Queue()
        self.messages.put(("ask", title, text, answer))
        while True:
            try:
                return answer.get(timeout=0.2)
            except queue.Empty:
                self.check()


@dataclass
class Account:
    connected: bool = False
    text: str = "Not connected"
    problem: bool = False
    premium: bool = False


def check_spotify(sp=None) -> Account:
    """sp: a login made just now. Without it, the saved one is used."""
    if not sp and not (config.SPOTIFY_APP.exists() and config.SPOTIFY_TOKEN.exists()):
        return Account()
    try:
        check_access(sp or auth.spotify(ask=False))
        return Account(True, "Connected. Premium is active.", premium=True)
    except NeedsPremium:
        text = "Connected, but Premium is not active. Most played songs and what was read before still work."
        return Account(True, text, problem=True)
    except Stopped:
        raise
    except StopRun as e:
        return Account(text=str(e), problem=True)


def check_youtube() -> Account:
    if not config.YTM_HEADERS.exists():
        return Account()
    try:
        return Account(True, f"Connected as {auth.youtube().account_name()}.")
    except Stopped:
        raise
    except StopRun as e:
        return Account(text=str(e), problem=True)


# --- the window ---------------------------------------------------------------------------------------


class App:
    def __init__(self):
        if sys.stdout is None:  # started without a console; libraries may still print
            sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
        self.output = common.output = WindowOutput()
        self.store = Store(config.DB)
        self.accounts = {"spotify": Account(), "youtube": Account()}
        self.busy = self.closing = False
        self.wanted = dict.fromkeys(runner.PARTS, True)
        self.review_window: ReviewApp | None = None

        self.root = new_root()
        self.root.title("EZ Playlist Transfer")
        self.scale = scale_of(self.root)
        self.root.configure(background=PAGE)
        height = min(self.px(880), self.root.winfo_screenheight() - self.px(90))
        self.root.geometry(f"{self.px(940)}x{height}")
        self.root.minsize(self.px(860), self.px(640))
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.report_callback_exception = lambda kind, error, trace: self._unexpected(error)
        self._styles()
        self._build()
        self.refresh()
        self._poll()
        self._refresh_often()
        self.work("Checking your accounts", self._check_accounts, self._show_accounts)

    def px(self, n: int) -> int:
        return round(n * self.scale)

    def run(self) -> None:
        self.root.mainloop()

    # --- layout ---

    def _styles(self) -> None:
        style = ttk.Style(self.root)
        for name in ("TFrame", "TLabel", "TCheckbutton"):
            style.configure(f"Card.{name}", background=CARD)
        style.configure("Card.TLabel", font=("Segoe UI", 10), foreground=INK)
        style.configure("Card.TCheckbutton", font=("Segoe UI", 10))
        style.configure("Muted.Card.TLabel", foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Head.Card.TLabel", font=("Segoe UI Semibold", 11))
        style.configure("Small.TButton", padding=(self.px(8), self.px(1)))
        style.configure("Page.TFrame", background=PAGE)
        style.configure("Page.TLabel", background=PAGE, foreground=INK, font=("Segoe UI Semibold", 17))

    def _card(self, title: str) -> ttk.Frame:
        border = tk.Frame(self.page, background="#dddddd", padx=1, pady=1)
        border.pack(fill="x", pady=(0, self.px(12)))
        card = ttk.Frame(border, style="Card.TFrame", padding=self.px(14))
        card.pack(fill="both", expand=True)
        ttk.Label(card, text=title, style="Head.Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, self.px(6)))
        return card

    def _build(self) -> None:
        self.page = ttk.Frame(self.root, style="Page.TFrame", padding=self.px(16))
        self.page.pack(fill="both", expand=True)
        ttk.Label(self.page, text="Spotify to YouTube Music", style="Page.TLabel").pack(
            anchor="w", pady=(0, self.px(10))
        )
        self._build_accounts()
        self._build_parts()
        self._build_steps()

        links = ttk.Frame(self.page, style="Page.TFrame")
        links.pack(side="bottom", fill="x", pady=(self.px(10), 0))
        ttk.Button(links, text="Open reports", command=lambda: self.open_folder(config.DATA)).pack(side="left")
        ttk.Button(links, text="Open playlist covers", command=lambda: self.open_folder(config.COVERS)).pack(
            side="left", padx=self.px(6)
        )
        self.check_button = ttk.Button(links, text="Check what was moved", command=self.check_moved)
        self.check_button.pack(side="left")

        frame = tk.Frame(self.page, background="#dddddd", padx=1, pady=1)
        frame.pack(fill="both", expand=True)
        self.log = tk.Text(
            frame, height=5, wrap="word", state="disabled", relief="flat", font=("Segoe UI", 9),
            foreground=INK, background=CARD, padx=self.px(10), pady=self.px(8),
        )  # fmt: skip
        scroll = ttk.Scrollbar(frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def _build_accounts(self) -> None:
        card = self._card("1. Connect your accounts")
        card.columnconfigure(1, weight=1)
        self.account_labels, self.account_buttons = {}, {}
        services = (("spotify", "Spotify", self.connect_spotify), ("youtube", "YouTube Music", self.connect_youtube))
        for row, (key, name, command) in enumerate(services, 1):
            ttk.Label(card, text=name, style="Card.TLabel").grid(row=row, column=0, sticky="w", padx=(0, self.px(16)))
            label = ttk.Label(card, style="Card.TLabel", wraplength=self.px(600), justify="left")
            label.grid(row=row, column=1, sticky="w")
            button = ttk.Button(card, command=command)
            button.grid(row=row, column=2, sticky="e", pady=self.px(2))
            self.account_labels[key], self.account_buttons[key] = label, button

    def _build_parts(self) -> None:
        card = self._card("2. Choose what to move")
        card.columnconfigure(len(COLUMNS) + 1, weight=1)
        for column, text in enumerate(COLUMNS.values(), 1):
            card.columnconfigure(column, minsize=self.px(88))
            ttk.Label(card, text=text, style="Muted.Card.TLabel").grid(row=0, column=column, sticky="e")
        self.checks, self.numbers, self.reasons = {}, {}, {}
        for row, part in enumerate(runner.PARTS, 1):
            chosen = tk.BooleanVar(self.root)
            box = ttk.Checkbutton(
                card, text=NAMES[part], variable=chosen, style="Card.TCheckbutton", command=lambda p=part: self._toggle(p)
            )
            box.grid(row=row, column=0, sticky="w", pady=self.px(2), padx=(0, self.px(12)))
            self.checks[part] = (box, chosen)
            self.numbers[part] = {}
            for column, key in enumerate(COLUMNS, 1):
                label = ttk.Label(card, style="Card.TLabel")
                label.grid(row=row, column=column, sticky="e")
                self.numbers[part][key] = label
            self.reasons[part] = ttk.Label(card, style="Muted.Card.TLabel")
            self.reasons[part].grid(row=row, column=1, columnspan=len(COLUMNS), sticky="w", padx=(self.px(28), 0))

        rows = list(runner.PARTS)
        self.copy_button = ttk.Button(card, style="Small.TButton", command=self.copy_playlists)
        self.copy_button.grid(row=rows.index("playlists") + 1, column=len(COLUMNS) + 1, sticky="e")
        get = ttk.Frame(card, style="Card.TFrame")
        get.grid(row=rows.index("history") + 1, column=len(COLUMNS) + 1, sticky="e")
        ttk.Button(get, text="Get it", style="Small.TButton", command=self.explain_history).pack(side="left")
        ttk.Button(get, text="Add file", style="Small.TButton", command=self.add_history).pack(side="left", padx=(4, 0))

    def _build_steps(self) -> None:
        card = self._card("3. Find, review, move")
        card.columnconfigure(0, weight=1)
        buttons = ttk.Frame(card, style="Card.TFrame")
        buttons.grid(row=1, column=0, sticky="ew")
        self.find_button = ttk.Button(buttons, text="Find matches", command=lambda: self.start(move=False))
        self.find_button.pack(side="left")
        self.review_button = ttk.Button(buttons, text="Review", command=self.review)
        self.review_button.pack(side="left", padx=self.px(6))
        self.move_button = ttk.Button(buttons, text="Move to YouTube Music", command=lambda: self.start(move=True))
        self.move_button.pack(side="left")
        self.trial = tk.BooleanVar(self.root)
        ttk.Checkbutton(
            buttons, text=f"Trial: at most {TRIAL} of each", variable=self.trial, style="Card.TCheckbutton"
        ).pack(side="left", padx=self.px(14))
        self.stop_button = ttk.Button(buttons, text="Stop", command=self.stop)
        self.stop_button.pack(side="right")

        self.status = ttk.Label(card, style="Card.TLabel")
        self.status.grid(row=2, column=0, sticky="w", pady=(self.px(10), self.px(4)))
        self.progress = ttk.Progressbar(card)
        self.progress.grid(row=3, column=0, sticky="ew")

    # --- showing the current state ---

    def lock(self, part: str, read: set[str]) -> str:
        """Why this part cannot be used now, or an empty string. `read` = parts already read from Spotify."""
        if part in read:
            return ""
        if part in runner.WITHOUT_PREMIUM:
            return "" if history.available() else "Needs a file from Spotify. Works without Premium."
        if not self.accounts["spotify"].connected:
            return "Connect Spotify first"
        return "" if self.accounts["spotify"].premium else "Locked: needs Spotify Premium"

    def refresh(self) -> None:
        tallies = overview(self.store)
        for part, (box, chosen) in self.checks.items():
            reason = self.lock(part, set(tallies))
            box["state"] = "disabled" if reason or self.busy else "normal"
            chosen.set(self.wanted[part] and not reason)
            self.reasons[part]["text"] = reason
            for key, label in self.numbers[part].items():
                only_listed = part == "audiobooks" and key != "total"
                known = part in tallies and not only_listed
                label["text"] = f"{getattr(tallies[part], key):,}" if known else "" if reason else "-"
            (self.reasons[part].lift if reason else self.reasons[part].lower)()

        for key, account in self.accounts.items():
            color = BAD if account.problem else GOOD if account.connected else MUTED
            self.account_labels[key].configure(text=account.text, foreground=color)
            self.account_buttons[key].configure(
                text="Reconnect" if account.connected else "Connect", state="disabled" if self.busy else "normal"
            )

        to_review = sum(
            self.store.counts(kind, in_library)[status]
            for kind in KINDS for in_library in (True, False) for status in NEEDS_REVIEW
        )  # fmt: skip
        self.review_button.configure(
            text=f"Review ({to_review:,})" if to_review else "Review", state="normal" if to_review else "disabled"
        )
        usable = self.accounts["youtube"].connected and not self.busy
        for button in (self.find_button, self.move_button):
            button["state"] = "normal" if usable and self.selected() else "disabled"
        self.check_button["state"] = "normal" if usable and any(t.moved for t in tallies.values()) else "disabled"
        self.stop_button["state"] = "normal" if self.busy and not self.output.stop.is_set() else "disabled"
        if to_copy := len(self._blocked()):
            self.copy_button["text"] = f"Copy {to_copy} owned by others"
            self.copy_button.grid()
        else:
            self.copy_button.grid_remove()

    def _refresh_often(self) -> None:
        if self.busy:
            self.refresh()
        self.root.after(2000, self._refresh_often)

    def selected(self) -> set[str]:
        return {part for part, (_, chosen) in self.checks.items() if chosen.get()}

    def _toggle(self, part: str) -> None:
        self.wanted[part] = self.checks[part][1].get()
        self.refresh()

    def _blocked(self) -> list:
        return [p for p in self.store.playlists() if p.blocked and not p.copied]

    def _write_log(self, text: str) -> None:
        at_end = self.log.yview()[1] > 0.99  # do not pull away someone who scrolled up to read
        self.log["state"] = "normal"
        self.log.insert("end", text + "\n")
        self.log["state"] = "disabled"
        if at_end:
            self.log.see("end")

    # --- working in the second thread ---

    def work(self, label: str, task, done=None, failed=None) -> None:
        """Run `task` without freezing the window, then done(result) or failed(message)."""
        if self.busy:
            return
        self.busy = True
        self.output.stop.clear()
        self.status["text"] = f"{label}..."
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(15)
        self.refresh()
        threading.Thread(target=self._work, args=(task, done, failed), daemon=True).start()

    def _work(self, task, done, failed) -> None:
        message = ("finished", done, None)
        try:
            message = ("finished", done, task())
        except (StopRun, LimitReached) as e:
            message = ("failed", failed, str(e), isinstance(e, Stopped))
        except Exception as e:
            message = ("failed", failed, self._record(e), False)
        finally:
            self.output.messages.put(message)

    @staticmethod
    def _record(error: BaseException) -> str:
        path = config.DATA / "error.log"
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(traceback.format_exception(error)), encoding="utf-8")
        return f"Unexpected problem: {type(error).__name__}: {error}\nProgress is saved. Details: {path}"

    def _unexpected(self, error: BaseException) -> None:
        self._write_log(self._record(error))

    def _poll(self) -> None:
        while not self.output.messages.empty():
            kind, *content = self.output.messages.get()
            if kind == "say":
                self._write_log(content[0])
            elif kind == "progress":
                self._show_progress(*content)
            elif kind == "ask":
                title, text, answer = content
                answer.put(messagebox.askyesno(title, text, parent=self.root))
            elif self._finish(kind, *content):
                return
        self.root.after(100, self._poll)

    def _show_progress(self, label: str, n: int, total: int, rate: float | None, elapsed: float) -> None:
        if not self.busy:
            return
        rate = rate or (n / elapsed if elapsed else 0)
        left = f", {human_time((total - n) / rate)} left" if rate and n < total else ""
        self.status["text"] = f"{label}: {n:,} of {total:,}{left}" if total else f"{label}..."
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=max(total, 1), value=n)

    def _finish(self, kind: str, callback, result, stopped: bool = False) -> bool:
        """Returns True if the window is gone."""
        self.busy = False
        self.output.stop.clear()
        self.progress.stop()
        if self.closing:
            self._destroy()
            return True
        self.progress.configure(mode="determinate", maximum=1, value=1 if kind == "finished" else 0)
        self.status["text"] = "Done." if kind == "finished" else "Stopped." if stopped else "Stopped, see below."
        if kind == "failed":
            self._write_log(result)
        self.refresh()
        if callback:
            callback(result)
        return False

    def stop(self) -> None:
        self.output.stop.set()
        self.status["text"] = "Stopping..."
        self.refresh()

    def close(self) -> None:
        if self.busy and not self.closing:
            if not messagebox.askokcancel("Still working", "Stop and close? Progress is saved.", parent=self.root):
                return
            if self.busy:  # it may have finished while the question was open
                self.closing = True
                self.stop()
                return
        self._destroy()

    def _destroy(self) -> None:
        self.store.close()
        self.root.destroy()

    # --- accounts ---

    def _check_accounts(self) -> dict[str, Account]:
        return {"spotify": check_spotify(), "youtube": check_youtube()}

    def _show_accounts(self, accounts: dict[str, Account]) -> None:
        self.accounts.update(accounts)
        self.refresh()
        if not all(account.connected for account in self.accounts.values()):
            self.status["text"] = "Connect your accounts to start."
        elif not self.selected():
            self.status["text"] = "Nothing to move without Premium, except your most played songs: see \"Get it\" above."
        else:
            self.status["text"] = 'Ready. "Find matches" changes nothing on YouTube Music yet.'
        self.progress["value"] = 0

    def _dialog(self, title: str, steps: str) -> tuple[tk.Toplevel, ttk.Frame]:
        window = tk.Toplevel(self.root, background=CARD)
        window.title(title)
        window.transient(self.root)
        window.geometry(f"+{self.root.winfo_rootx() + self.px(60)}+{self.root.winfo_rooty() + self.px(60)}")
        window.resizable(False, False)
        frame = ttk.Frame(window, style="Card.TFrame", padding=self.px(18))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=steps, style="Card.TLabel", justify="left", wraplength=self.px(560)).pack(anchor="w")
        return window, frame

    def _connect(self, window: tk.Toplevel, message: ttk.Label, button: ttk.Button, service: str, task) -> None:
        """Run `task`, which returns an Account, and close the dialog if that worked."""

        def done(account: Account) -> None:
            self._show_accounts({service: account})
            if service == "youtube":
                self._copy(" ")  # do not leave the login on the clipboard
            if window.winfo_exists():
                window.destroy()

        def failed(text: str) -> None:
            if window.winfo_exists():
                message.configure(text=text, foreground=BAD)
                button["state"] = "normal"

        button["state"] = "disabled"
        self.work("Connecting", task, done, failed)

    def connect_spotify(self) -> None:
        window, frame = self._dialog(
            "Connect Spotify",
            "Spotify needs a free app of your own. It works only while your account has Premium.\n\n"
            '1. Open the dashboard, log in and choose "Create app".\n'
            "2. Name and description: anything.\n"
            "3. Redirect URI: paste the address below.\n"
            '4. Tick "Web API", accept the terms and save.\n'
            "5. Copy the Client ID into the field below. The client secret is not needed.",
        )
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x", pady=self.px(12))
        ttk.Button(row, text="Open dashboard", command=lambda: webbrowser.open(auth.DASHBOARD)).pack(side="left")
        ttk.Button(row, text="Copy redirect URI", command=lambda: self._copy(config.REDIRECT_URI)).pack(
            side="left", padx=self.px(6)
        )
        ttk.Label(row, text=config.REDIRECT_URI, style="Muted.Card.TLabel").pack(side="left")
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Client ID", style="Card.TLabel").pack(side="left")
        entry = ttk.Entry(row, font=("Consolas", 10), width=36)
        entry.insert(0, auth.saved_client_id())
        entry.pack(side="left", padx=self.px(8))
        button = ttk.Button(row, text="Connect")
        button.pack(side="right")
        message = ttk.Label(frame, style="Muted.Card.TLabel", wraplength=self.px(560), justify="left")
        message.pack(anchor="w", pady=(self.px(10), 0))

        def connect(event=None) -> None:
            client_id = entry.get().strip()
            if self.busy:
                return
            if not auth.is_client_id(client_id):
                message.configure(text="That is not a Client ID. It is 32 characters, 0-9 and a-f.", foreground=BAD)
                return
            message.configure(text="Approve access in the browser window that opens...", foreground=MUTED)
            self._connect(window, message, button, "spotify", lambda: check_spotify(auth.connect_spotify(client_id)))

        button["command"] = connect
        entry.bind("<Return>", connect)
        entry.focus_set()
        self._stop_with(window)

    def connect_youtube(self) -> None:
        window, frame = self._dialog(
            "Connect YouTube Music",
            "This copies the login from your browser.\n\n"
            "1. Open YouTube Music and make sure the right account is logged in.\n"
            '2. Press F12, open the Network tab and type "browse" in the filter box.\n'
            '3. Click Library on the page. A line starting with "browse?" appears.\n'
            "4. Right-click that line. Chrome or Edge: Copy > Copy as fetch (Node.js).\n"
            "    Firefox: Copy Value > Copy Request Headers.\n"
            '5. Come back and press "I copied it". Do not paste it anywhere.',
        )
        ttk.Label(
            frame, style="Card.TLabel", foreground=BAD, wraplength=self.px(560), justify="left",
            text="What you copy gives access to your Google account. Never share it. It is saved only on this computer.",
        ).pack(anchor="w", pady=(self.px(10), 0))  # fmt: skip
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x", pady=(self.px(12), 0))
        ttk.Button(row, text="Open YouTube Music", command=lambda: webbrowser.open("https://music.youtube.com")).pack(
            side="left"
        )
        button = ttk.Button(row, text="I copied it")
        button.pack(side="right")
        message = ttk.Label(frame, style="Muted.Card.TLabel", wraplength=self.px(560), justify="left")
        message.pack(anchor="w", pady=(self.px(10), 0))

        def connect() -> None:
            if self.busy:
                return
            try:
                copied = self.root.clipboard_get()
            except tk.TclError:  # empty, or a picture
                copied = ""
            message.configure(text="Checking the login...", foreground=MUTED)

            def task() -> Account:
                name = auth.connect_youtube(copied)
                say("YouTube Music is connected. Close that browser tab, but do not log out: that cancels this login.")
                return Account(True, f"Connected as {name}.")

            self._connect(window, message, button, "youtube", task)

        button["command"] = connect
        self._stop_with(window)

    def _stop_with(self, window: tk.Toplevel) -> None:
        """Closing the dialog also ends a login that is still waiting."""

        def close() -> None:
            if self.busy:
                self.stop()
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close)

    def _copy(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    # --- listening history and playlists of others ---

    def explain_history(self) -> None:
        window, frame = self._dialog(
            "Most played songs",
            "YouTube Music cannot import your listening history. Instead, your "
            f"{config.HISTORY_TOP} most played songs become a private playlist. This works without Premium.\n\n"
            '1. Open Spotify\'s privacy page and request "Extended streaming history" (everything) '
            'or "Account data" (the past year).\n'
            "2. Spotify emails you a zip file when it is ready.\n"
            '3. Press "Add file" and choose that zip file.',
        )
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x", pady=(self.px(12), 0))
        ttk.Button(row, text="Open privacy page", command=lambda: webbrowser.open(history.PRIVACY_PAGE)).pack(side="left")
        ttk.Button(row, text="Close", command=window.destroy).pack(side="right")

    def add_history(self) -> None:
        files = filedialog.askopenfilenames(
            parent=self.root, title="Spotify's data download", filetypes=[("Spotify data", "*.zip *.json")]
        )
        if not files:
            return
        config.HISTORY.mkdir(exist_ok=True)
        for file in files:
            try:
                shutil.copy2(file, config.HISTORY)
            except shutil.SameFileError:
                pass
        self.refresh()
        if history.available():
            self._write_log('Listening history added. "Find matches" reads it.')
        else:
            self._write_log("No listening history in there. Choose the zip file from Spotify as it is.")

    def copy_playlists(self) -> None:
        window, frame = self._dialog(
            "Playlists owned by others",
            "Spotify does not let apps read these, with or without Premium. You can copy them yourself. "
            "For each one, in the Spotify desktop app or web player:\n\n"
            "1. Click a song, then press Ctrl+A to select all songs.\n"
            '2. Right-click, choose "Add to playlist", then "New playlist".\n'
            "3. Give the new playlist the same name, so this app knows it is done.\n\n"
            'Then press "Find matches" again.',
        )
        blocked = {p.id: p for p in self._blocked()}
        names = ttk.Treeview(frame, show="tree", selectmode="browse", height=min(12, len(blocked)))
        names.column("#0", width=self.px(540))
        for playlist in blocked.values():
            names.insert("", "end", iid=playlist.id, text=playlist.name)
        names.pack(fill="x", pady=self.px(12))
        names.selection_set(next(iter(blocked)))

        def open_next(event=None) -> None:
            for key in names.selection():
                webbrowser.open(blocked[key].url)
                names.item(key, text=f"{blocked[key].name}  (opened)")
                if following := names.next(key):
                    names.selection_set(following)
                    names.see(following)

        ttk.Button(frame, text="Open in Spotify", command=open_next).pack(side="left")
        ttk.Button(frame, text="Close", command=window.destroy).pack(side="right")

    # --- find, review, move, check ---

    def start(self, move: bool) -> None:
        parts, limit = self.selected(), TRIAL if self.trial.get() else None

        def confirm(account: str, plan: str) -> bool:
            return self.output.ask("Move to YouTube Music", f'On YouTube Music, as "{account}", this will:\n\n{plan}')

        self._write_log(f"--- {'Moving' if move else 'Finding matches'} ---")
        self.work("Starting", lambda: runner.run(parts, confirm if move else None, limit))

    def review(self) -> None:
        if self.review_window and self.review_window.root.winfo_exists():
            self.review_window.root.lift()
            return
        self.review_window = ReviewApp(self.store, auth.youtube(optional=True), self.root)
        window = self.review_window.root

        def close() -> None:
            window.destroy()
            self.refresh()
            self.work("Updating the reports", self._export)  # if a run is busy, it does this at its end

        window.protocol("WM_DELETE_WINDOW", close)
        window.focus_set()

    @staticmethod
    def _export() -> None:
        store = Store(config.DB)
        export(store)
        store.close()

    def check_moved(self) -> None:
        def task() -> None:
            store = Store(config.DB)
            try:
                missing = transfer.check(store, ytm := auth.youtube())
                question = (
                    f"{missing:,} entries are not listed on YouTube Music. New ones can take a few minutes to show.\n\n"
                    "Add them again on the next move?"
                )
                if missing and self.output.ask("Check what was moved", question):
                    transfer.check(store, ytm, requeue=True)
            finally:
                store.close()

        self.work("Checking", task)

    def open_folder(self, path) -> None:
        path.mkdir(exist_ok=True)
        webbrowser.open(path.as_uri()) if sys.platform != "win32" else os.startfile(path)
