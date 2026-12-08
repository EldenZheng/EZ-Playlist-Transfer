"""Score YouTube Music results against something saved on Spotify.

A result is accepted automatically only if it clears every gate in its judge function.
Anything doubtful goes to a person, because a wrong like is worse than a question.
"""
import re
import unicodedata
from dataclasses import asdict, dataclass, field

from rapidfuzz import fuzz

WEIGHTS = {"title": 0.40, "artist": 0.30, "duration": 0.20, "album": 0.10}

AUTO_SCORE = 88
AUTO_TITLE = 90
AUTO_ARTIST = 85
AUTO_DURATION_GAP = 7  # seconds
AUTO_DURATION_GAP_LOOSE = 3  # when titles agree only without their brackets
REVIEW_SCORE = 60  # below this the best result is probably a different song


@dataclass
class Song:
    """A song, or an album, artist, podcast or episode. `title` is the name; unused fields stay empty.

    For an episode, `artists` holds the name of its podcast.
    """

    title: str
    artists: list[str] = field(default_factory=list)
    album: str = ""
    duration: int = 0  # seconds, 0 = unknown
    explicit: bool | None = None
    year: int = 0  # albums
    tracks: int = 0  # albums


@dataclass
class Candidate(Song):
    id: str = ""  # video id, artist channel id, or browse id of an album or podcast
    kind: str = "song"
    is_song: bool = True  # False for music videos and user uploads
    artist_ids: list[str | None] = field(default_factory=list)
    playlist_id: str = ""  # albums and podcasts: second id, which search results do not always have
    score: float = 0.0
    problems: list[str] = field(default_factory=list)

    @property
    def auto(self) -> bool:
        return not self.problems

    @property
    def url(self) -> str:
        return youtube_url(self.kind, self.id)

    def to_dict(self) -> dict:
        return asdict(self)


def youtube_url(kind: str, target_id: str) -> str:
    path = {"album": "browse/", "podcast": "browse/", "artist": "channel/"}.get(kind, "watch?v=")
    return f"https://music.youtube.com/{path}{target_id}"


# --- text normalisation -----------------------------------------------------

_BRACKETS = re.compile(r"[(\[{【（「『]([^()\[\]{}【】（）「」『』]*)[)\]}】）」』]")
_DASH_SUFFIX = re.compile(r"\s+[-–—]\s+(.+)$")
_FEAT = re.compile(r"\s(?:feat|ft|featuring)\b\.?\s.*?(?=\s[-–—]\s|[(\[{]|$)", re.I)

# Decoration that does not change which recording it is.
_NOISE = re.compile(
    r"""^(?:
        (?:album|single|original|radio|standard)\s(?:version|edit|mix)
      | (?:mono|stereo)(?:\s(?:version|mix))?
      | (?:music|lyrics?)\s?videos?
      | (?:with\s)?lyrics?
      | audio | mv | m/v | hd | hq | 4k | explicit | clean
      | bonus\strack
    )$""",
    re.I | re.X,
)
# Also decoration, unless it mentions a version: "Remastered" is, "Live / Remastered" is not.
_OPEN_NOISE = re.compile(
    r"^(?:(?:feat|ft|featuring|with|prod|from)\b|.*\bremaster(?:ed)?\b|(?:the\s)?official\b)", re.I
)
_ALBUM_NOISE = re.compile(
    r"\b(?:deluxe|expanded|remaster(?:ed)?|anniversary|special|bonus|edition|version|single|ep)\b", re.I
)

_EDITION = re.compile(r"\b(?:deluxe|expanded|anniversary|special|bonus|collector'?s|super|complete)\b", re.I)

# Words that do change which recording it is. Compared as sets between titles.
_MARKERS = {
    "live": r"\blive\b|\bconcert\b|現場|现场|演唱會|演唱会|ライブ|라이브",
    "remix": r"\bremix(?:ed)?\b|\bmix\b|\brework\b|\bbootleg\b|\bmashup\b|リミックス",
    "acoustic": r"\bacoustic\b|\bunplugged\b|\bstripped\b",
    "instrumental": r"\binstrumental\b|\bkaraoke\b|\bbacking track\b|伴奏|カラオケ|インスト",
    "cover": r"\bcover(?:ed)?\b|\btribute\b|翻唱|カバー|歌ってみた",
    "speed": r"\bsped\b|\bspeed up\b|\bslowed\b|\bnightcore\b|\breverb\b|\b8d\b",
    "demo": r"\bdemo\b|\bouttake\b",
    "extended": r"\bextended\b",
    "a cappella": r"\ba ?cap+ella\b",
    "orchestral": r"\borchestral\b|\bsymphonic\b",
    "piano": r"\bpiano\b",
    "tutorial": r"\btutorial\b|\breaction\b|\blesson\b",
    "version": r"\bversion\b|\bver\b",
}
_MARKERS = {name: re.compile(pattern) for name, pattern in _MARKERS.items()}


def fold(text: str) -> str:
    """Lowercase, unify width and quotes, drop Latin accents, keep CJK intact."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not "̀" <= c <= "ͯ")
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[’‘`´]", "'", text)
    return re.sub(r"\s+", " ", text).strip()


def words(text: str) -> str:
    """Folded text with punctuation removed. Keeps symbols if nothing else is left ("+", "÷")."""
    folded = fold(text).replace("&", " and ").replace("'", "")
    cleaned = re.sub(r"[\W_]+", " ", folded).strip()
    return cleaned or folded


def _is_noise(text: str) -> bool:
    text = fold(text)
    if _NOISE.match(text):
        return True
    return bool(_OPEN_NOISE.match(text)) and not _marker_names(text) - {"version"}


def _marker_names(folded: str) -> set[str]:
    return {name for name, pattern in _MARKERS.items() if pattern.search(folded)}


def strip_noise(title: str) -> str:
    """Remove featuring credits, remaster tags, "Official Video" and similar."""
    text = _BRACKETS.sub(lambda m: " " if _is_noise(m[1]) else m[0], title)
    while (m := _DASH_SUFFIX.search(text)) and _is_noise(m[1]):
        text = text[: m.start()]
    return re.sub(r"\s+", " ", _FEAT.sub("", text)).strip() or title


def core_title(title: str) -> str:
    """Title with every bracket and dash suffix removed."""
    text = _BRACKETS.sub(" ", strip_noise(title))
    return words(_DASH_SUFFIX.sub("", text)) or words(title)


def markers(title: str) -> set[str]:
    return _marker_names(fold(strip_noise(title)))


def numbers(title: str) -> set[str]:
    return set(re.findall(r"\d+", fold(strip_noise(title))))


# --- component scores (0-100) ------------------------------------------------


def _ratio(a: str, b: str) -> float:
    return max(fuzz.ratio(a, b), fuzz.token_sort_ratio(a, b)) if a and b else 0.0


def full_title_score(source: str, other: str) -> float:
    return _ratio(words(strip_noise(source)), words(strip_noise(other)))


def title_score(source: str, other: str) -> float:
    full = full_title_score(source, other)
    # Equal only after dropping brackets, e.g. a translated subtitle: good, not perfect.
    core = _ratio(core_title(source), core_title(other)) * 0.92
    return max(full, core)


_SPLIT_NAMES = re.compile(r"\s*(?:,|&|/|、|\s[xX]\s|\sand\s)\s*")


def _name(artist: str) -> str:
    artist = re.sub(r"\s+-\s+topic$|\s*vevo$", "", artist, flags=re.I)
    return re.sub(r"^the (?=\w)", "", words(artist))


def _names(artists: list[str]) -> set[str]:
    """Every credited name, both as written and split ("A & B" gives a and b, a, b)."""
    names = {_name(a) for a in artists}
    names.update(_name(part) for a in artists for part in _SPLIT_NAMES.split(a))
    return names - {""}


def artist_score(source: list[str], other: list[str]) -> float:
    if not source or not other:
        return 0.0
    theirs = _names(other) | {_name(" ".join(other))}
    best = [max(_ratio(_name(name), t) for t in theirs) for name in source]
    # The main artist decides. Featured artists are often credited differently.
    return 0.8 * best[0] + 0.2 * sum(best) / len(best)


_FEATURED = re.compile(r"(?:[(\[]\s*(?:feat|ft|featuring|with)|\s(?:feat|ft|featuring))\b\.?\s+([^()\[\]]+)", re.I)


def featured(title: str) -> set[str]:
    """Names credited inside a title: "Levitating (feat. DaBaby)" gives dababy."""
    found = {_name(part) for m in _FEATURED.finditer(title) for part in _SPLIT_NAMES.split(m[1])}
    return found - {"", "lyrics"}


def featured_differ(a: Song, b: Song) -> bool:
    """True if one title credits a guest the other song does not mention at all.

    That is usually another recording: "Levitating" has versions with and without DaBaby.
    """

    def missing(guests: set[str], song: Song) -> bool:
        credits = _names(song.artists) | featured(song.title)
        return bool(guests) and not any(_ratio(g, c) >= 80 for g in guests for c in credits)

    return missing(featured(a.title), b) or missing(featured(b.title), a)


def _is_latin(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and all("LATIN" in unicodedata.name(c, "") for c in letters)


def same_artist_other_script(a: Song, b: Song) -> bool:
    """"Jay Chou" and "周杰倫" cannot be compared as text, so title, album and length must all agree."""
    return (
        bool(a.artists and b.artists)
        and _is_latin(a.artists[0]) != _is_latin(b.artists[0])
        and full_title_score(a.title, b.title) >= 95
        and bool(a.album and b.album)
        and album_score(a.album, b.album) >= 95
        and core_title(a.album) != core_title(a.title)  # a single's album name proves nothing
        and bool(a.duration and b.duration)
        and abs(a.duration - b.duration) <= 2
    )


def album_score(source: str, other: str) -> float:
    if not source or not other:
        return 50.0  # unknown, neither for nor against
    a, b = (words(_ALBUM_NOISE.sub(" ", fold(x))) or words(x) for x in (source, other))
    return _ratio(a, b)


def duration_score(source: int, other: int) -> float:
    if not source or not other:
        return 50.0
    gap = abs(source - other)
    return 100.0 if gap <= 2 else max(0.0, 100.0 - (gap - 2) * 5.5)


# --- judging -------------------------------------------------------------------


def judge(source: Song, candidate: Candidate) -> Candidate:
    """Fill in score and the list of reasons, if any, it needs a person to check."""
    score, problems = _JUDGES[candidate.kind](source, candidate)
    candidate.score = round(max(0.0, score), 1)
    if not problems and candidate.score < AUTO_SCORE:
        problems.append("low overall score")
    candidate.problems = problems
    return candidate


def _judge_song(source: Song, candidate: Candidate) -> tuple[float, list[str]]:
    title = title_score(source.title, candidate.title)
    artist = artist_score(source.artists, candidate.artists)
    if artist < AUTO_ARTIST and same_artist_other_script(source, candidate):
        artist = 90.0
    score = (
        WEIGHTS["title"] * title
        + WEIGHTS["artist"] * artist
        + WEIGHTS["album"] * album_score(source.album, candidate.album)
        + WEIGHTS["duration"] * duration_score(source.duration, candidate.duration)
    )
    problems = []
    if title < AUTO_TITLE:
        problems.append("title differs")
    if artist < AUTO_ARTIST:
        problems.append("artist differs")
        if artist < 60:
            score -= 10  # most likely a cover, so list it below the real artist's other versions
    if featured_differ(source, candidate):
        problems.append("featured artist differs")
        score -= 10

    gap = abs(source.duration - candidate.duration)
    exact = full_title_score(source.title, candidate.title) >= AUTO_TITLE
    if not source.duration or not candidate.duration:
        problems.append("length unknown")
    elif gap > (AUTO_DURATION_GAP if exact else AUTO_DURATION_GAP_LOOSE):
        problems.append(f"length differs by {gap}s")

    if odd := markers(source.title) ^ markers(candidate.title):
        problems.append("other version: " + ", ".join(sorted(odd)))
        score -= 15
    if numbers(source.title) != numbers(candidate.title):
        problems.append("numbers in title differ")
        score -= 8
    if not candidate.is_song:
        problems.append("video, not a song")
        score -= 5
    if None not in (source.explicit, candidate.explicit) and source.explicit != candidate.explicit:
        score -= 3  # only breaks ties between explicit and clean
    return score, problems


def _judge_album(source: Song, candidate: Candidate) -> tuple[float, list[str]]:
    """The track count is checked later, because it takes another request."""
    title = title_score(source.title, candidate.title)
    artist = artist_score(source.artists, candidate.artists)
    same_year = bool(source.year) and source.year == candidate.year
    if (
        artist < AUTO_ARTIST
        and same_year
        and source.artists
        and candidate.artists
        and _is_latin(source.artists[0]) != _is_latin(candidate.artists[0])
        and full_title_score(source.title, candidate.title) >= 95
    ):
        artist = 90.0  # same name in another script
    score = 0.5 * title + 0.4 * artist + (10 if same_year else 5)  # reissues often carry another year

    problems = []
    if title < AUTO_TITLE:
        problems.append("title differs")
    if artist < AUTO_ARTIST:
        problems.append("artist differs")
        if artist < 60:
            score -= 10
    if odd := markers(source.title) ^ markers(candidate.title):
        problems.append("other version: " + ", ".join(sorted(odd)))
        score -= 15
    if bool(_EDITION.search(source.title)) != bool(_EDITION.search(candidate.title)):
        problems.append("other edition")
        score -= 5
    if numbers(source.title) != numbers(candidate.title):
        problems.append("numbers in title differ")
        score -= 8
    if None not in (source.explicit, candidate.explicit) and source.explicit != candidate.explicit:
        score -= 3
    return score, problems


def _judge_name(source: Song, candidate: Candidate) -> tuple[float, list[str]]:
    """Artists and podcasts: search results show nothing but the name."""
    score = _ratio(_name(source.title), _name(candidate.title))
    return score, [] if score >= 95 else ["name differs"]


def _judge_episode(source: Song, candidate: Candidate) -> tuple[float, list[str]]:
    a, b = words(source.title), words(candidate.title)
    title = max(_ratio(a, b), 0.8 * fuzz.partial_ratio(a, b))  # often longer on YouTube: worth a look, not certain
    podcast = artist_score(source.artists, candidate.artists)
    score = 0.6 * title + 0.4 * podcast
    problems = []
    if title < AUTO_TITLE:
        problems.append("title differs")
    if podcast < AUTO_ARTIST:
        problems.append("podcast differs")
    if set(re.findall(r"\d+", source.title)) != set(re.findall(r"\d+", candidate.title)):
        problems.append("numbers in title differ")
        score -= 8
    return score, problems


_JUDGES = {
    "song": _judge_song,
    "album": _judge_album,
    "artist": _judge_name,
    "podcast": _judge_name,
    "episode": _judge_episode,
}


def rank(source: Song, candidates: list[Candidate], limit: int) -> list[Candidate]:
    """Judge, drop repeats, and sort best first. Automatic matches always lead."""
    unique = {c.id: judge(source, c) for c in reversed(candidates) if c.id}
    ordered = list(unique.values())[::-1]  # keep YouTube's order among equal scores
    return best_first(ordered)[:limit]


def best_first(candidates: list[Candidate]) -> list[Candidate]:
    return sorted(candidates, key=lambda c: (not c.auto, -c.score))


def same_recording(a: Song, b: Song) -> bool:
    """Strict check used to skip duplicates. Album is ignored: single and album cuts are one song."""
    return (
        full_title_score(a.title, b.title) >= 95
        and markers(a.title) == markers(b.title)
        and numbers(a.title) == numbers(b.title)
        and artist_score(a.artists, b.artists) >= 90
        and not featured_differ(a, b)
        and bool(a.duration and b.duration)
        and abs(a.duration - b.duration) <= 3
    )


class SongIndex:
    """Finds an existing recording without comparing against the whole library."""

    def __init__(self):
        self._by_title: dict[str, list[tuple[Song, str]]] = {}

    def add(self, song: Song, video_id: str) -> None:
        self._by_title.setdefault(core_title(song.title), []).append((song, video_id))

    def find(self, song: Song) -> str | None:
        for other, video_id in self._by_title.get(core_title(song.title), []):
            if same_recording(song, other):
                return video_id
        return None
