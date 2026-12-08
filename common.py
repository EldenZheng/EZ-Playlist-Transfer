"""Messages, progress bars and stopping, shared by every part."""
import time

from tqdm import tqdm


class StopRun(Exception):
    """The run cannot continue now. Progress is saved; the message says what to do."""


class Console:
    """Where messages and progress go. The window puts its own version in `output`, see app.py."""

    def say(self, text: str) -> None:
        tqdm.write(text)  # does not break a progress bar that is on screen

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def check(self) -> None:
        """Raises StopRun if the user asked to stop. In a console, Ctrl+C does that."""

    def how(self, command: str) -> str:
        """How the user can do something."""
        return f"python migrate.py {command}"

    def bar(self, items, label: str, total: int | None) -> tqdm:
        return tqdm(
            items,
            desc=label,
            total=total,
            dynamic_ncols=True,
            smoothing=SMOOTHING,
            bar_format="{desc}: {percentage:3.0f}%|{bar:25}| {n_fmt}/{total_fmt}  {elapsed} spent, {remaining} left{postfix}",
        )


SMOOTHING = 0.05  # steady time estimate, not thrown off by one slow request
output = Console()


def say(text: str = "") -> None:
    output.say(text)


def how(command: str) -> str:
    return output.how(command)


def wait(seconds: float, why: str) -> None:
    say(f"  {why}; waiting {seconds:.0f}s")
    output.sleep(seconds)


def bar(items=None, label: str = "", total: int | None = None) -> tqdm:
    """Progress bar with count, percentage, time spent and estimated time left."""
    return output.bar(items, label, total)


def human_time(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than a minute"
    hours, minutes = divmod(minutes, 60)
    return f"about {hours} h {minutes} min" if hours else f"about {minutes} min"


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"
