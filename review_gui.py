"""Window for choosing between alternatives. Only records choices; the next run does the adding."""
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import ttk

from common import how
from config import MAX_ALTERNATIVES
from matcher import REVIEW_SCORE, Candidate, Song, rank
from store import KINDS, NEEDS_REVIEW, Item, Store


def clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else "?"


def size(s: Song) -> str:
    """Length of a song, or year and track count of an album."""
    if s.year or s.tracks:
        return ", ".join(filter(None, [str(s.year or ""), f"{s.tracks} tracks" if s.tracks else ""]))
    return clock(s.duration) if s.duration else ""


def new_root() -> tk.Tk:
    """The first window of the program, with the look all windows share."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled displays
    root = tk.Tk()
    scale = scale_of(root)
    style = ttk.Style(root)
    style.configure("Treeview", rowheight=round(26 * scale), font=("Segoe UI", 10))
    style.configure("Treeview.Heading", font=("Segoe UI", 9))
    style.configure("TButton", padding=(round(12 * scale), round(5 * scale)))
    return root


def scale_of(window: tk.Misc) -> float:
    return window.winfo_fpixels("1i") / 96


class ReviewApp:
    COLUMNS = (
        ("score", "Match", 60),
        ("title", "Title", 270),
        ("artist", "Artist", 180),
        ("album", "Album", 180),
        ("size", "Length or year", 120),
        ("notes", "Differences", 260),
    )

    def __init__(self, store: Store, ytm, parent: tk.Tk | None = None):
        self.store = store
        self.ytm = ytm
        waiting = [item for kind in KINDS for item in store.items(kind, *NEEDS_REVIEW)]
        self.items: dict[str, Item] = {f"{item.kind}:{item.id}": item for item in waiting}
        self.in_playlists = store.playlist_names()
        self.current: Item | None = None
        self.history: list[tuple[Item, int]] = []
        self.results: queue.Queue = queue.Queue()

        self.root = tk.Toplevel(parent) if parent else new_root()
        self.root.title("Review matches")
        self.scale = scale_of(self.root)
        self.root.geometry(f"{self.px(1380)}x{self.px(760)}")
        self.root.minsize(self.px(900), self.px(500))
        self._build()

        for item in self.items.values():
            self._add_to_list(item, "end")
        self._select(0)
        self._poll()

    def px(self, n: int) -> int:
        return round(n * self.scale)

    def run(self) -> None:
        self.root.mainloop()

    # --- layout ---

    def _build(self) -> None:
        panes = ttk.PanedWindow(self.root, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=self.px(12), pady=self.px(12))

        left = ttk.Frame(panes)
        panes.add(left, weight=1)
        self.left_label = ttk.Label(left)
        self.left_label.pack(anchor="w")
        self.progress = ttk.Progressbar(left, maximum=len(self.items))
        self.progress.pack(fill="x", pady=self.px(6))
        self.list = self._tree(left, (("name", "From Spotify", 180), ("kind", "Type", 65), ("state", "Status", 75)))
        self.list.bind("<<TreeviewSelect>>", lambda e: self._show_item())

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
        ttk.Button(buttons, text="Skip (Delete)", command=self.skip).pack(side="right", padx=self.px(6))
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
        for tree in (self.choices, self.list):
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

    # --- list on the left ---

    @staticmethod
    def _key(item: Item) -> str:
        return f"{item.kind}:{item.id}"

    def _add_to_list(self, item: Item, position) -> None:
        state = "Check" if item.status == "review" else "No match"
        self.list.insert("", position, iid=self._key(item), values=(item.label, item.kind.capitalize(), state))

    def _select(self, position: int) -> None:
        keys = self.list.get_children()
        decided = len(self.items) - len(keys)
        self.left_label["text"] = f"{decided} of {len(self.items)} decided, {len(keys)} left"
        self.progress["value"] = decided
        if not keys:
            self.current = None
            self.title["text"] = "All done"
            self.details["text"] = f"Close this window, then use: {how('run')}"
            self.choices.delete(*self.choices.get_children())
            self.query.delete(0, "end")
            self.status["text"] = ""
            return
        chosen = keys[min(position, len(keys) - 1)]
        self.list.selection_set(chosen)
        self.list.see(chosen)

    def _show_item(self) -> None:
        selected = self.list.selection()
        if not selected:
            return
        item = self.current = self.items[selected[0]]
        s = item.song
        playlists = self.in_playlists.get(item.id, []) if item.kind == "song" else []
        self.title["text"] = s.title or "(no title)"
        self.details["text"] = "   ·   ".join(
            filter(
                None,
                [
                    item.kind.capitalize(),
                    ", ".join(s.artists),
                    s.album,
                    size(s),
                    f"in {', '.join(playlists)}" if playlists else "",
                ],
            )
        )
        self.query.delete(0, "end")
        self.query.insert(0, " ".join([s.title, *s.artists[:1]]))
        self._show_choices(item)

    def _show_choices(self, item: Item) -> None:
        self.choices.delete(*self.choices.get_children())
        for c in item.candidates:
            gap = c.duration - item.song.duration if c.duration and item.song.duration else 0
            length = size(c) + (f"  ({gap:+d}s)" if gap else "")
            values = (f"{c.score:.0f}", c.title, ", ".join(c.artists), c.album, length, "; ".join(c.problems))
            self.choices.insert("", "end", iid=c.id, values=values)
        count = len(item.candidates)
        self.status["text"] = f"{count} alternatives" if count else "Nothing found. Try another search."
        if item.candidates:
            best = item.candidates[0]
            if best.score >= REVIEW_SCORE:  # otherwise choosing must be deliberate, not a stray Enter
                self.choices.selection_set(best.id)
            self.choices.focus(best.id)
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
        return next(c for c in self.current.candidates if c.id == selected[0])

    def _double_click(self, event) -> None:
        if self.choices.identify_row(event.y):  # not the header or the empty area
            self.play_choice()

    def play_source(self) -> None:
        if self.current and self.current.url:  # files from your own computer have no page
            webbrowser.open(self.current.url)

    def play_choice(self) -> None:
        if c := self._choice():
            webbrowser.open(c.url)

    def use(self) -> None:
        if c := self._choice():
            self._decide("matched", c.id, "chosen by you")

    def skip(self) -> None:
        if self.current:
            self._decide("skipped", None, "skipped by you")

    def _decide(self, status: str, target_id: str | None, note: str) -> None:
        item = self.current
        self.store.update(item, status, target_id, note, item.candidates)
        position = self.list.index(self._key(item))
        self.history.append((item, position))
        self.list.delete(self._key(item))
        self._select(position)

    def undo(self) -> None:
        if not self.history:
            return
        item, position = self.history.pop()
        self.store.update(item, item.status, item.target_id, item.note, item.candidates)
        self._add_to_list(item, position)
        self._select(position)

    # --- search, off the window's thread ---

    def search(self) -> None:
        query = self.query.get().strip()
        if not query or not self.current:
            return
        self.search_button["state"] = "disabled"
        self.status["text"] = "Searching..."
        threading.Thread(target=self._search, args=(self.current, query), daemon=True).start()

    def _search(self, item: Item, query: str) -> None:
        try:
            found = self.ytm.search(query, item.kind)
            if item.kind == "song":
                found += self.ytm.search(query, "video")
            self.results.put((item, found, None))
        except Exception as e:
            self.results.put((item, [], e))

    def _poll(self) -> None:
        if not self.root.winfo_exists():
            return
        while not self.results.empty():
            item, found, error = self.results.get()
            self.search_button["state"] = "normal"
            if found:
                item.candidates = rank(item.song, found, MAX_ALTERNATIVES)
            if item is self.current:
                if found:
                    self._show_choices(item)
                else:
                    self.status["text"] = f"Search failed: {error}" if error else "Nothing found."
        self.root.after(100, self._poll)
