#!/usr/bin/env python3

# dash: a quiet terminal dashboard
#   the time and date, with the battery's charge on the right
#   cpu and memory, each a sparkline graph sampled once a second, with the
#   processes using the most of it listed below when there is room. the
#   samples are saved on quit and loaded on open, with a blank stretch for
#   the seconds the dash was closed
#   claude plan limits, from scripts/claude_usage.sh (the status line hook)
#   claude agents, from `claude agents --json`, each with its context used
#   and lines changed from the session's last status, saved by the same hook
#
# the clock in the top line is the only wall-clock time, in the machine's own
# zone. every other time on screen is a span ("in 2h 14m", "3m ago") worked
# out from unix epoch differences, so TZ and DST never move them
#
# labels are dim, values use the theme's foreground, and colour marks state
# only: yellow for an agent waiting on you, red for a limit or an agent's
# context nearly spent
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
HISTORY_FILE = os.path.expanduser("~/.cache/dots/dash-history.json")
KEEP = 1000  # most samples kept, one a second
SAVE_EVERY = 30  # seconds between saves of the samples, besides on quit
SESSIONS = os.path.expanduser("~/.cache/dots/sessions")  # <session id>.json
CTX_HIGH = 90  # percent of context used at which an agent's turns red
AGENT_POLL = 5  # seconds between `claude agents` runs
PROC_POLL = 2  # seconds between `ps` runs
BATT_POLL = 30  # seconds between `pmset` runs
BATT_LOW = 20  # percent at which a discharging battery turns red
TOP = 5  # most processes listed per section
LOW = 10  # percent left at which a limit turns red
TWINKLE = "|/-\\"  # frames of the running agents' spinner
SPIN = 0.2  # seconds per spinner frame
IDLE = "·"  # mark of an idle agent
FIRST_WAIT = 2  # most seconds the first frame waits on the first polls

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
RED = "\033[31m"
YELLOW = "\033[33m"

SPARK = "▁▂▃▄▅▆▇█"
GUTTER = 6  # label column width
NAME_MIN = 16  # narrowest an agent's name gets before its other columns go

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


def load_history():
    # the saved cpu and memory samples, then one blank per second the dash was
    # closed, so the graphs pick up where they left off. nothing if the gap
    # is past what is kept, or the clock went back
    try:
        with open(HISTORY_FILE) as f:
            saved = json.load(f)
        gap = round(time.time() - float(saved["saved_at"]))
        cpu, mem = list(saved["cpu"]), list(saved["mem"])
    except (OSError, ValueError, TypeError, KeyError):
        return [], []
    if gap < 0 or gap >= KEEP:
        return [], []
    valid = lambda x: x is None or (not isinstance(x, bool) and isinstance(x, (int, float)))
    if not all(map(valid, cpu)) or not all(map(valid, mem)):
        return [], []
    # the first sample on open fills the newest second of the gap
    blank = [None] * max(0, gap - 1)
    return (cpu + blank)[-KEEP:], (mem + blank)[-KEEP:]


def save_history(cpu, mem):
    tidy = lambda xs: [None if x is None else round(x, 1) for x in xs[-KEEP:]]
    try:
        os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
        tmp = f"{HISTORY_FILE}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({"saved_at": time.time(), "cpu": tidy(cpu), "mem": tidy(mem)}, f)
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        pass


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


def number(value):
    return None if isinstance(value, bool) or not isinstance(value, (int, float)) else value


def session_info(session_id):
    # the agent's own columns from its last status, blank until it has replied
    # once with the hook in place: (context text, nearly full), lines changed
    try:
        with open(os.path.join(SESSIONS, f"{os.path.basename(session_id)}.json")) as f:
            status = json.load(f)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(status, dict):
        return {}
    info = {}
    window = status.get("context_window")
    used = number(window.get("used_percentage")) if isinstance(window, dict) else None
    if used is not None:
        info["ctx"] = (f"ctx {round(used)}%", used >= CTX_HIGH)
    cost = status.get("cost")
    if isinstance(cost, dict):
        added = number(cost.get("total_lines_added")) or 0
        removed = number(cost.get("total_lines_removed")) or 0
        if added or removed:
            info["diff"] = f"+{int(added)} -{int(removed)}"
    return info


def agent_rows(agents):
    # (rank, name, project, started, info) with whoever needs input first,
    # then running, then idle, newest first within each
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
        info = session_info(str(agent.get("sessionId") or ""))
        rows.append((rank, -(started or 0), name, project, started, info))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [(r[0], r[2], r[3], r[4], r[5]) for r in rows]


def bytes_label(n):
    # 4 columns at most: 812K, 340M, 1.2G, 12G
    for unit in "BKMGT":
        if n < 1000:
            break
        n /= 1024
    return f"{n:.1f}{unit}" if n < 10 and unit in "GT" else f"{n:.0f}{unit}"


class Procs:
    # (name, cpu percent of one core, resident bytes) for every process,
    # polled off the draw loop
    def __init__(self):
        self.rows = []
        self.ready = threading.Event()
        threading.Thread(target=self.poll, daemon=True).start()

    def poll(self):
        while True:
            try:
                ps = subprocess.Popen(
                    ["ps", "-Axo", "pid=,pcpu=,rss=,comm="],
                    stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                )
                out, _ = ps.communicate(timeout=10)
                rows = []
                for line in out.splitlines():
                    parts = line.split(None, 3)
                    if len(parts) < 4 or int(parts[0]) == ps.pid:
                        continue
                    name = os.path.basename(parts[3].rstrip("/")) or parts[3]
                    rows.append((name, float(parts[1]), int(parts[2]) * 1024))
                self.rows = rows
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            self.ready.set()
            time.sleep(PROC_POLL)

    def top(self, key, n):
        return sorted(self.rows, key=key, reverse=True)[:n]


class Battery:
    # (percent, state, minutes left or None) from `pmset -g batt`, or None on
    # a machine with no battery. polled off the draw loop
    def __init__(self):
        self.value = None
        self.ready = threading.Event()
        threading.Thread(target=self.poll, daemon=True).start()

    def poll(self):
        while True:
            try:
                out = subprocess.run(
                    ["pmset", "-g", "batt"], capture_output=True, text=True,
                    timeout=10, stdin=subprocess.DEVNULL,
                ).stdout
                self.value = parse_battery(out)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            self.ready.set()
            time.sleep(BATT_POLL)


def parse_battery(out):
    # " -InternalBattery-0 (id=...)\t29%; discharging; 1:37 remaining present: true"
    for line in out.splitlines():
        if "%" not in line or "InternalBattery" not in line:
            continue
        fields = [f.strip() for f in line.split("\t", 1)[-1].split(";")]
        percent = int(fields[0].rstrip("%"))
        state = fields[1] if len(fields) > 1 else ""
        left = None
        if len(fields) > 2 and ":" in fields[2].split()[0]:
            hours, minutes = fields[2].split()[0].split(":")
            left = int(hours) * 60 + int(minutes)
        return percent, state, left
    return None


class Agents:
    # polled off the draw loop, the cli takes a moment to start
    def __init__(self):
        self.rows = []
        self.claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        self.ready = threading.Event()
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
            self.ready.set()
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


def top_line(battery, width):
    # the time and date on the left, the battery on the right
    clock = time.strftime("%H:%M")
    date = time.strftime("%a %b %-d")
    left = f"{BOLD}{clock}{RESET}  {DIM}{date}{RESET}"
    plain = len(clock) + 2 + len(date)
    if battery is None:
        return left
    percent, state, minutes = battery
    pct = f"{percent}%"
    if state == "discharging":
        note = "" if not minutes else f"{span(minutes * 60)} left"
        if percent <= BATT_LOW:
            pct = f"{RED}{pct}{RESET}"
    else:
        note = state  # charging, charged, AC attached, finishing charge
    right = f"{DIM}batt{RESET} {pct}" + (f"  {DIM}{note}{RESET}" if note else "")
    right_plain = 5 + len(f"{percent}%") + (2 + len(note) if note else 0)
    gap = max(2, width - plain - right_plain)
    return left + " " * gap + right


def agent_text(info, key):
    value = info.get(key, "")
    return value[0] if isinstance(value, tuple) else value


def heading(text, note=""):
    return f"{BOLD}{text}{RESET}" + (f"  {DIM}{note}{RESET}" if note else "")


def system_section(title, samples, value, procs, width, height):
    # heading with the span the graph covers, the graph with the latest value
    # in the label column, then the top processes as (value, name)
    graph_width = max(4, width - GUTTER)
    lines = [heading(title, f"last {span(graph_width)}")]
    drawn = graph(samples, graph_width, height)
    lines.append(f"{value:<{GUTTER}}{drawn[0]}")
    lines += [" " * GUTTER + line for line in drawn[1:]]
    for amount, name in procs:
        lines.append(f"{amount:<{GUTTER}}{DIM}{fit(name, graph_width)}{RESET}")
    return lines


def render(cpu, mem, procs, battery, limits, limits_age, agents, cols, rows, now):
    # the process lists only take rows nothing else needs: try the most that
    # fit while every agent still shows, else draw without them
    for n in range(TOP, -1, -1):
        lines, fits = layout(cpu, mem, procs, battery, n, limits, limits_age, agents, cols, rows, now)
        if fits:
            break
    lines = lines[: rows - 1]
    lines += [""] * (rows - 1 - len(lines))
    lines.append(f"{DIM}q quit{RESET}")
    return lines


def layout(cpu, mem, procs, battery, n, limits, limits_age, agents, cols, rows, now):
    width = max(30, cols - 2)
    lines = ["", top_line(battery, width), ""]

    # cpu and memory, taller graphs when the window has room for them
    height = 3 if rows >= 24 else 2 if rows >= 14 else 1
    top_cpu = [(f"{round(p[1])}%", p[0]) for p in procs.top(lambda p: p[1], n)] if n else []
    top_mem = [(bytes_label(p[2]), p[0]) for p in procs.top(lambda p: p[2], n)] if n else []
    for title, samples, top in (("cpu", cpu, top_cpu), ("mem", mem, top_mem)):
        last = samples[-1] if samples else None
        value = "--" if last is None else f"{round(last)}%"
        lines += system_section(title, samples, value, top, width, height)
        lines.append("")

    # limits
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
    # running agents spin, idle ones get a dot; only "needs input" stays words
    state_width = 13 if any(a[0] == 0 for a in shown) else 2
    age_width = 7
    project_width = min(16, max((len(a[2]) for a in shown), default=0))
    # the session's columns, each as wide as its widest value. while the name
    # would get narrower than NAME_MIN they go, lines changed first
    columns = []
    for key in ("ctx", "diff"):
        texts = [agent_text(a[4], key) for a in shown]
        if any(texts):
            columns.append((key, max(len(t) for t in texts)))
    while True:
        extra = sum(w + 2 for _, w in columns)
        name_width = width - state_width - project_width - age_width - 4 - extra
        if name_width >= NAME_MIN or not columns:
            break
        columns.pop()
    name_width = max(8, name_width)
    for rank, name, project, started, info in shown:
        if rank == 0:
            state = "needs input"
        elif rank == 1:
            state = TWINKLE[int(time.monotonic() / SPIN) % len(TWINKLE)]
        else:
            state = IDLE
        age = "" if started is None else span(now - started)
        cells = ""
        for key, column_width in columns:
            text = f"{agent_text(info, key):>{column_width}}"
            hot = key == "ctx" and info.get("ctx", ("", False))[1]
            cells += f"  {RESET}{RED}{text}{RESET}{DIM}" if hot else f"  {text}"
        rest = f"{fit(name, name_width):<{name_width}}  {DIM}{fit(project, project_width):<{project_width}}{cells}  {age:>{age_width}}{RESET}"
        if rank == 0:
            lines.append(f"{YELLOW}{state:<{state_width}}{RESET}{BOLD}{rest}")
        elif rank == 1:
            lines.append(f"{state:<{state_width}}{rest}")
        else:
            lines.append(f"{DIM}{state:<{state_width}}{rest}")
    if len(shown) < len(agents):
        lines.append(f"{DIM}+{len(agents) - len(shown)} more{RESET}")

    fits = len(shown) == len(agents) and len(lines) <= rows - 1
    return lines, fits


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
    procs = Procs()
    battery = Battery()
    cpu, mem = load_history()
    last_save = time.monotonic()
    busy, idle = cpu_ticks()

    out.write("\033[?1049h\033[?25l")
    out.flush()
    tty.setcbreak(fd)
    try:
        # the first frame waits for the first processes, battery and agents,
        # so the sections open where they stay instead of filling in and
        # pushing each other down. a poll that hangs only delays it so long
        deadline = time.monotonic() + FIRST_WAIT
        for poller in (procs, battery, agents):
            poller.ready.wait(max(0, deadline - time.monotonic()))
            if state["quit"]:
                return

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
                del cpu[:-KEEP], mem[:-KEEP]
                if now - last_save >= SAVE_EVERY:
                    save_history(cpu, mem)
                    last_save = now

            cols, rows = shutil.get_terminal_size()
            limits, age = read_limits()
            lines = render(cpu, mem, procs, battery.value, limits, age, agents.rows, cols, rows, time.time())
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

            # redraw between samples only to step a running agent's spinner
            wake = tick
            if any(a[0] == 1 for a in agents.rows):
                wake = min(wake, (int(time.monotonic() / SPIN) + 1) * SPIN)
            ready, _, _ = select.select([fd, wake_r], [], [], max(0, wake - time.monotonic()))
            if wake_r in ready:
                os.read(wake_r, 64)
            if fd in ready and os.read(fd, 1) in (b"q", b"Q", b"\x1b"):
                break
    finally:
        save_history(cpu, mem)
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\033[0m\033[?25h\033[?1049l")
        out.flush()


if __name__ == "__main__":
    main()
