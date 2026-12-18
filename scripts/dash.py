#!/usr/bin/env python3

# dash: a quiet terminal dashboard
#   cpu and memory as one-line sparklines, one sample a second
#   claude plan limits, from scripts/claude_usage.sh (the status line hook)
#   claude agents, from `claude agents --json`
#
# timezone agnostic: no wall-clock time is ever read or shown. every time on
# screen is a span ("in 2h 14m", "3m ago") worked out from unix epoch
# differences, so TZ, DST and the machine's clock zone never matter
#
# labels are dim, values use the theme's foreground, and colour marks state
# only: yellow for an agent waiting on you, red for a limit nearly spent
# q, esc or ctrl-c quits

import ctypes
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
import tty

USAGE_FILE = os.path.expanduser("~/.cache/dots/claude-usage.json")
AGENT_POLL = 5  # seconds between `claude agents` runs
LOW = 10  # percent left at which a limit turns red

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
RED = "\033[31m"
YELLOW = "\033[33m"

SPARK = "▁▂▃▄▅▆▇█"
GUTTER = 6  # label column width

libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
libc.mach_host_self.restype = ctypes.c_uint
HOST = libc.mach_host_self()


# --- sampling ---------------------------------------------------------------

def cpu_ticks():
    # HOST_CPU_LOAD_INFO: user, system, idle, nice
    buf = (ctypes.c_uint * 4)()
    count = ctypes.c_uint(4)
    libc.host_statistics(HOST, 3, ctypes.byref(buf), ctypes.byref(count))
    return buf[0] + buf[1] + buf[3], buf[2]


def memory_total():
    out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
    return int(out.stdout.strip())


def memory_percent(total):
    # activity monitor's "memory used": app + wired + compressed
    out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    page = 4096
    pages = {}
    for line in out.splitlines():
        if "page size of" in line:
            page = int(line.split("page size of")[1].split()[0])
            continue
        key, _, value = line.partition(":")
        try:
            pages[key.strip()] = int(value.strip().rstrip("."))
        except ValueError:
            pass
    used = (
        pages.get("Anonymous pages", 0)
        - pages.get("Pages purgeable", 0)
        + pages.get("Pages wired down", 0)
        + pages.get("Pages occupied by compressor", 0)
    )
    return max(0.0, min(100.0, used * page * 100 / total))


# --- time spans, never wall-clock times -------------------------------------

def span(seconds):
    # the two largest units: 45s, 12m, 2h 14m, 3d 4h
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def epoch_seconds(value):
    # timestamps arrive as epoch seconds or epoch milliseconds, both UTC
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return value / 1000 if value > 1e11 else float(value)


# --- data -------------------------------------------------------------------

def limit_label(key):
    known = {"five_hour": "5h", "seven_day": "7d"}
    if key in known:
        return known[key]
    for part in key.split("_"):
        if part not in ("five", "hour", "seven", "day", "week", "weekly"):
            return part[:5]
    return key[:5]


def read_limits():
    # rows of (label, percent left, seconds until reset or None), and the
    # file's age in seconds
    try:
        with open(USAGE_FILE) as f:
            limits = json.load(f).get("rate_limits") or {}
        age = time.time() - os.path.getmtime(USAGE_FILE)
    except (OSError, ValueError, AttributeError):
        return [], None
    now = time.time()
    rows = []
    for key, window in limits.items():
        if key == "spend_limit" or not isinstance(window, dict):
            continue
        used = window.get("used_percentage")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        resets = epoch_seconds(window.get("resets_at"))
        if resets is not None and resets <= now:
            # the window rolled over since claude last reported it
            rows.append((limit_label(key), 100, None))
        else:
            left = max(0, min(100, round(100 - used)))
            rows.append((limit_label(key), left, None if resets is None else resets - now))
    return rows, age


def agent_rows(agents):
    # (rank, name, project, started) with whoever needs input first, then
    # running, then idle, newest first within each
    rows = []
    for agent in agents:
        if agent.get("state") == "blocked":
            rank = 0
        elif agent.get("status") == "busy":
            rank = 1
        else:
            rank = 2
        name = str(agent.get("name") or agent.get("sessionId") or "?")
        project = os.path.basename(str(agent.get("cwd") or "").rstrip("/"))
        started = epoch_seconds(agent.get("startedAt"))
        rows.append((rank, -(started or 0), name, project, started))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [(r[0], r[2], r[3], r[4]) for r in rows]


class Agents:
    # polled off the draw loop, the cli takes a moment to start
    def __init__(self):
        self.rows = []
        self.claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        threading.Thread(target=self.poll, daemon=True).start()

    def poll(self):
        while True:
            try:
                out = subprocess.run(
                    [self.claude, "agents", "--json"],
                    capture_output=True, text=True, timeout=30,
                    stdin=subprocess.DEVNULL,
                ).stdout
                self.rows = agent_rows(json.loads(out))
            except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
                pass
            time.sleep(AGENT_POLL)


# --- drawing ----------------------------------------------------------------

def fit(text, width):
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: width - 1] + "…"


def graph(samples, width, height):
    # one sample per column on a fixed 0-100 scale, newest on the right,
    # eight steps per row. a dim floor (0%) runs through the empty cells of the
    # bottom row, and the graph's fixed height marks 100%. columns with no
    # sample yet stay blank
    samples = samples[-width:]
    samples = [None] * (width - len(samples)) + samples
    steps = height * 8
    levels = [None if s is None else round(s * steps / 100) for s in samples]
    lines = []
    for row in range(height - 1, -1, -1):
        line, dim = "", False
        for level in levels:
            fill = 0 if level is None else max(0, min(8, level - row * 8))
            if fill:
                cell, want_dim = SPARK[fill - 1], False
            elif level is None:
                cell, want_dim = " ", dim
            elif row == 0:
                cell, want_dim = "▁", True
            else:
                cell, want_dim = " ", dim
            if want_dim != dim:
                line += DIM if want_dim else RESET
                dim = want_dim
            line += cell
        lines.append(line + (RESET if dim else ""))
    return lines


def meter(left, width):
    filled = round(left * width / 100)
    return "━" * filled + DIM + "─" * (width - filled) + RESET


def heading(text, note=""):
    return f"{BOLD}{text}{RESET}" + (f"  {DIM}{note}{RESET}" if note else "")


def render(cpu, mem, limits, limits_age, agents, cols, rows, now):
    width = max(30, cols - 2)
    lines = [""]

    # system
    # taller graphs when the window has room for them
    height = 3 if rows >= 24 else 2 if rows >= 14 else 1
    graph_width = max(4, width - GUTTER - 6)
    pad = " " * (GUTTER + 6)
    for n, (label, samples) in enumerate((("cpu", cpu), ("mem", mem))):
        if n and height > 1:
            lines.append("")
        last = samples[-1] if samples else None
        value = "  -- " if last is None else f"{round(last):3d}% "
        drawn = graph(samples, graph_width, height)
        lines.append(f"{DIM}{label:<{GUTTER}}{RESET}{value} {drawn[0]}")
        lines += [pad + line for line in drawn[1:]]
    scale = f"last {span(graph_width)}"
    lines.append(f"{pad}{DIM}{scale:>{graph_width}}{RESET}")

    # limits
    lines.append("")
    note = "" if limits_age is None else f"updated {span(limits_age)} ago"
    lines.append(heading("limits", note))
    if limits:
        bar_width = max(4, min(30, width - GUTTER - 34))
        for label, left, resets_in in limits:
            pct = f"{left:3d}% left"
            if left < LOW:
                pct = f"{RED}{pct}{RESET}"
            when = "reset" if resets_in is None else f"resets in {span(resets_in)}"
            lines.append(f"{DIM}{label:<{GUTTER}}{RESET}{meter(left, bar_width)}  {pct}  {DIM}{when}{RESET}")
    else:
        lines.append(f"{DIM}no data yet{RESET}")

    # agents, as many as fit above the footer
    lines.append("")
    lines.append(heading("agents", str(len(agents)) if agents else ""))
    if not agents:
        lines.append(f"{DIM}none running{RESET}")
    room = max(0, rows - len(lines) - 2)
    shown = agents if len(agents) <= room else agents[: max(0, room - 1)]
    state_width, age_width = 13, 7
    project_width = min(16, max((len(a[2]) for a in shown), default=0))
    name_width = max(8, width - state_width - project_width - age_width - 4)
    for rank, name, project, started in shown:
        state = ("needs input", "running", "idle")[rank]
        age = "" if started is None else span(now - started)
        rest = f"{fit(name, name_width):<{name_width}}  {DIM}{fit(project, project_width):<{project_width}}  {age:>{age_width}}{RESET}"
        if rank == 0:
            lines.append(f"{YELLOW}{state:<{state_width}}{RESET}{BOLD}{rest}")
        elif rank == 1:
            lines.append(f"{state:<{state_width}}{rest}")
        else:
            lines.append(f"{DIM}{state:<{state_width}}{rest}")
    if len(shown) < len(agents):
        lines.append(f"{DIM}+{len(agents) - len(shown)} more{RESET}")

    lines = lines[: rows - 1]
    lines += [""] * (rows - 1 - len(lines))
    lines.append(f"{DIM}q quit{RESET}")
    return lines


# --- loop -------------------------------------------------------------------

def main():
    out = sys.stdout
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    # resizes and quits wake the select below through this pipe
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    state = {"dirty": True, "quit": False}
    signal.signal(signal.SIGWINCH, lambda *_: state.update(dirty=True))
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: state.update(quit=True))

    total = memory_total()
    agents = Agents()
    cpu, mem = [], []
    keep = 1000
    busy, idle = cpu_ticks()

    out.write("\033[?1049h\033[?25l")
    tty.setcbreak(fd)
    try:
        # paced on the monotonic clock, which no clock or zone change can move
        tick = time.monotonic()
        while not state["quit"]:
            now = time.monotonic()
            if now >= tick:
                tick = max(tick + 1, now)
                b, i = cpu_ticks()
                ticks = (b - busy) + (i - idle)
                cpu.append((b - busy) * 100 / ticks if ticks > 0 else None)
                busy, idle = b, i
                mem.append(memory_percent(total))
                del cpu[:-keep], mem[:-keep]

            cols, rows = shutil.get_terminal_size()
            limits, age = read_limits()
            lines = render(cpu, mem, limits, age, agents.rows, cols, rows, time.time())
            # one synchronized frame (mode 2026), overwritten in place
            frame = "\033[?2026h"
            if state["dirty"]:
                frame += "\033[2J"
                state["dirty"] = False
            for n, line in enumerate(lines, 1):
                frame += f"\033[{n};2H{line}{RESET}\033[K"
            frame += f"\033[J\033[{rows};1H\033[?2026l"
            out.write(frame)
            out.flush()

            ready, _, _ = select.select([fd, wake_r], [], [], max(0, tick - time.monotonic()))
            if wake_r in ready:
                os.read(wake_r, 64)
            if fd in ready and os.read(fd, 1) in (b"q", b"Q", b"\x1b"):
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\033[0m\033[?25h\033[?1049l")
        out.flush()


if __name__ == "__main__":
    main()
