"""Messages, progress bars and stopping, shared by every part."""
import time

from tqdm import tqdm


class StopRun(Exception):
    """The run cannot continue now. Progress is saved; the message says what to do."""


def say(text: str = "") -> None:
    """Print without breaking a progress bar that is on screen."""
    tqdm.write(text)


def wait(seconds: float, why: str) -> None:
    say(f"  {why}; waiting {seconds:.0f}s")
    time.sleep(seconds)


def bar(items=None, label: str = "", total: int | None = None) -> tqdm:
    """Progress bar with count, percentage, time spent and estimated time left."""
    return tqdm(
        items,
        desc=label,
        total=total,
        dynamic_ncols=True,
        smoothing=0.05,  # steady estimate, not thrown off by one slow request
        bar_format="{desc}: {percentage:3.0f}%|{bar:25}| {n_fmt}/{total_fmt}  {elapsed} spent, {remaining} left{postfix}",
    )


def human_time(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than a minute"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"
