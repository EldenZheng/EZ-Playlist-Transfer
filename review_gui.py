"""Window for choosing between alternatives. Only records choices; `migrate.py run` does the liking."""
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import ttk

from config import MAX_ALTERNATIVES
from matcher import REVIEW_SCORE, Candidate, rank
from store import NEEDS_REVIEW, Store, Track


def clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else "?"


class ReviewApp:
    COLUMNS = (
        ("score", "Match", 60),
        ("title", "Title", 270),
        ("artist", "Artist", 180),
        ("album", "Album", 180),
        ("length", "Length", 100),
        ("notes", "Differences", 260),
    )

    def __init__(self, store: Store, ytm):
        self.store = store
        self.ytm = ytm
        self.tracks: dict[str, Track] = {t.id: t for t in store.tracks(*NEEDS_REVIEW)}
        self.current: Track | None = None
        self.history: list[tuple[Track, int]] = []
        self.results: queue.Queue = queue.Queue()

        if sys.platform == "win32":
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled displays
        self.root = tk.Tk()
        self.root.title("Review songs")
        self.scale = self.root.winfo_fpixels("1i") / 96
        self.root.geometry(f"{self.px(1380)}x{self.px(760)}")
        self.root.minsize(self.px(900), self.px(500))
        self._build()

        for t in self.tracks.values():
            self._add_to_list(t, "end")
        self._select_song(0)
        self._poll()

    def px(self, n: int) -> int:
        return round(n * self.scale)

    def run(self) -> None:
        self.root.mainloop()

    # --- layout ---

    def _build(self) -> None:
        style = ttk.Style()
        style.configure("Treeview", rowheight=self.px(26), font=("Segoe UI", 10))
        style.configure("Treeview.Heading", font=("Segoe UI", 9))
        style.configure("TButton", padding=(self.px(12), self.px(5)))

        panes = ttk.PanedWindow(self.root, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=self.px(12), pady=self.px(12))

        left = ttk.Frame(panes)
        panes.add(left, weight=1)
        self.left_label = ttk.Label(left)
        self.left_label.pack(anchor="w", pady=(0, self.px(6)))
        self.songs = self._tree(left, (("song", "Spotify song", 230), ("state", "Status", 80)))
        self.songs.bind("<<TreeviewSelect>>", lambda e: self._show_song())

        right = ttk.Frame(panes, padding=(self.px(12), 0, 0, 0))
        panes.add(right, weight=4)
        self.title = ttk.Label(right, font=("Segoe UI Semibold", 16))
        self.title.pack(anchor="w")
        self.details = ttk.Label(right, font=("Segoe UI", 10))
        self.details.pack(anchor="w", pady=(0, self.px(10)))

        # Packed before the table so they stay visible in a small window.
        buttons = ttk.Frame(right)
        buttons.pack(side="bottom", fill="x", pady=(self.px(10), 0))
        ttk.Button(buttons, text="Play on Spotify", command=self.play_source).pack(side="left")
        ttk.Button(buttons, text="Play selected (Space)", command=self.play_choice).pack(side="left", padx=self.px(6))
        self.use_button = ttk.Button(buttons, text="Use selected (Enter)", command=self.use)
        self.use_button.pack(side="right")
        ttk.Button(buttons, text="Skip song (Delete)", command=self.skip).pack(side="right", padx=self.px(6))
        ttk.Button(buttons, text="Undo (Ctrl+Z)", command=self.undo).pack(side="right")

        search = ttk.Frame(right)
        search.pack(side="bottom", fill="x", pady=(self.px(10), 0))
        ttk.Label(search, text="Search YouTube Music:").pack(side="left")
        self.query = ttk.Entry(search, font=("Segoe UI", 10))
        self.query.pack(side="left", fill="x", expand=True, padx=self.px(6))
        self.query.bind("<Return>", lambda e: self.search())
        self.search_button = ttk.Button(search, text="Search", command=self.search)
        self.search_button.pack(side="left")

        self.status = ttk.Label(right)
        self.status.pack(side="bottom", anchor="w", pady=(self.px(6), 0))

        self.choices = self._tree(right, self.COLUMNS)
        self.choices.bind("<Return>", lambda e: self.use())
        self.choices.bind("<Double-1>", self._double_click)
        self.choices.bind("<space>", lambda e: self.play_choice())
        self.choices.bind("<Down>", self._first_down)
        for tree in (self.choices, self.songs):
            tree.bind("<Delete>", lambda e: self.skip())
            tree.bind("<Control-z>", lambda e: self.undo())

    def _tree(self, parent, columns) -> ttk.Treeview:
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", selectmode="browse")
        for key, text, width in columns:
            tree.heading(key, text=text, anchor="w")
            tree.column(key, width=self.px(width), minwidth=self.px(50), stretch=width > 100)
        bar = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        return tree

    # --- song list ---

    def _add_to_list(self, t: Track, position) -> None:
        state = "Check" if t.status == "review" else "No match"
        self.songs.insert("", position, iid=t.id, values=(t.label, state))

    def _select_song(self, position: int) -> None:
        ids = self.songs.get_children()
        self.left_label["text"] = f"{len(ids)} left to decide"
        if not ids:
            self.current = None
            self.title["text"] = "All done"
            self.details["text"] = "Close this window, then run: python migrate.py run"
            self.choices.delete(*self.choices.get_children())
            self.query.delete(0, "end")
            self.status["text"] = ""
            return
        chosen = ids[min(position, len(ids) - 1)]
        self.songs.selection_set(chosen)
        self.songs.see(chosen)

    def _show_song(self) -> None:
        selected = self.songs.selection()
        if not selected:
            return
        t = self.current = self.tracks[selected[0]]
        s = t.song
        self.title["text"] = s.title or "(no title)"
        self.details["text"] = "   ·   ".join(filter(None, [", ".join(s.artists), s.album, clock(s.duration)]))
        self.query.delete(0, "end")
        self.query.insert(0, " ".join([s.title, *s.artists[:1]]))
        self._show_choices(t)

    def _show_choices(self, t: Track) -> None:
        self.choices.delete(*self.choices.get_children())
        for c in t.candidates:
            gap = c.duration - t.song.duration if c.duration and t.song.duration else 0
            length = clock(c.duration) + (f"  ({gap:+d}s)" if gap else "")
            values = (f"{c.score:.0f}", c.title, ", ".join(c.artists), c.album, length, "; ".join(c.problems))
            self.choices.insert("", "end", iid=c.video_id, values=values)
        self.status["text"] = f"{len(t.candidates)} alternatives" if t.candidates else "Nothing found. Try another search."
        if t.candidates:
            best = t.candidates[0]
            if best.score >= REVIEW_SCORE:  # otherwise choosing must be deliberate, not a stray Enter
                self.choices.selection_set(best.video_id)
            self.choices.focus(best.video_id)
            self.choices.focus_set()

    def _first_down(self, event) -> str | None:
        """With nothing selected, Down goes to the first row instead of the second."""
        if self.choices.selection() or not self.choices.focus():
            return None
        self.choices.selection_set(self.choices.focus())
        return "break"

    # --- actions ---

    def _choice(self) -> Candidate | None:
        selected = self.choices.selection()
        if not self.current or not selected:
            return None
        return next(c for c in self.current.candidates if c.video_id == selected[0])

    def _double_click(self, event) -> None:
        if self.choices.identify_row(event.y):  # not the header or the empty area
            self.play_choice()

    def play_source(self) -> None:
        if self.current:
            webbrowser.open(self.current.url)

    def play_choice(self) -> None:
        if c := self._choice():
            webbrowser.open(c.url)

    def use(self) -> None:
        if c := self._choice():
            self._decide("matched", c.video_id, "chosen by you")

    def skip(self) -> None:
        if self.current:
            self._decide("skipped", None, "skipped by you")

    def _decide(self, status: str, video_id: str | None, note: str) -> None:
        t = self.current
        self.store.update(t.id, status, video_id, note, t.candidates)
        position = self.songs.index(t.id)
        self.history.append((t, position))
        self.songs.delete(t.id)
        self._select_song(position)

    def undo(self) -> None:
        if not self.history:
            return
        t, position = self.history.pop()
        self.store.update(t.id, t.status, t.video_id, t.note, t.candidates)
        self._add_to_list(t, position)
        self._select_song(position)

    # --- search, off the window's thread ---

    def search(self) -> None:
        query = self.query.get().strip()
        if not query or not self.current:
            return
        self.search_button["state"] = "disabled"
        self.status["text"] = "Searching..."
        threading.Thread(target=self._search, args=(self.current, query), daemon=True).start()

    def _search(self, t: Track, query: str) -> None:
        try:
            self.results.put((t, self.ytm.search(query, "songs") + self.ytm.search(query, "videos"), None))
        except Exception as e:
            self.results.put((t, [], e))

    def _poll(self) -> None:
        while not self.results.empty():
            t, found, error = self.results.get()
            self.search_button["state"] = "normal"
            if found:
                t.candidates = rank(t.song, found, MAX_ALTERNATIVES)
            if t is self.current:
                if found:
                    self._show_choices(t)
                else:
                    self.status["text"] = f"Search failed: {error}" if error else "Nothing found."
        self.root.after(100, self._poll)
