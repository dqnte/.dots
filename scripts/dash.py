#!/usr/bin/env python3

# quiet system dashboard: cpu and memory graphs, claude limits, claude agents
#   limits come from scripts/claude_usage.sh, the claude status line hook
#   agents come from `claude agents --json`
# everything is drawn in the default foreground so it follows the theme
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
AGENT_POLL = 5
LOW = 10  # percent left at which a limit is highlighted

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
REVERSE = "\033[7m"
BLINK = "\033[5m"

# braille dots filled from the bottom up, per half cell
LEFT = (0x40, 0x04, 0x02, 0x01)
RIGHT = (0x80, 0x20, 0x10, 0x08)

libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
libc.mach_host_self.restype = ctypes.c_uint
HOST = libc.mach_host_self()


def cpu_ticks():
    # HOST_CPU_LOAD_INFO: user, system, idle, nice
    buf = (ctypes.c_uint * 4)()
    count = ctypes.c_uint(4)
    libc.host_statistics(HOST, 3, ctypes.byref(buf), ctypes.byref(count))
    return buf[0] + buf[1] + buf[3], buf[2]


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


def memory_total():
    out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
    return int(out.stdout.strip())


def graph(samples, width, height):
    # two samples per cell, four dot rows per line, fixed 0-100 scale
    samples = samples[-width * 2:]
    samples = [None] * (width * 2 - len(samples)) + samples
    dots = height * 4
    levels = [
        0 if s is None else max(1, round(s * dots / 100))
        for s in samples
    ]
    lines = []
    for row in range(height - 1, -1, -1):
        line = ""
        for i in range(0, len(levels), 2):
            bits = 0
            for n in range(max(0, min(4, levels[i] - row * 4))):
                bits |= LEFT[n]
            for n in range(max(0, min(4, levels[i + 1] - row * 4))):
                bits |= RIGHT[n]
            line += chr(0x2800 + bits) if bits else " "
        lines.append(line)
    return lines


def countdown(seconds):
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days}D {hours:02d}H"
    return f"{hours:02d}:{rest // 60:02d}"


def limit_label(key):
    known = {"five_hour": "5H", "seven_day": "7D"}
    if key in known:
        return known[key]
    for part in key.split("_"):
        if part not in ("five", "hour", "seven", "day", "week", "weekly"):
            return part[:3].upper()
    return key[:3].upper()


def read_limits():
    try:
        with open(USAGE_FILE) as f:
            limits = json.load(f).get("rate_limits") or {}
    except (OSError, ValueError):
        return []
    now = time.time()
    rows = []
    for key, window in limits.items():
        if key == "spend_limit" or not isinstance(window, dict):
            continue
        used = window.get("used_percentage")
        resets = window.get("resets_at")
        if used is None:
            continue
        if resets and resets <= now:
            # the window rolled over since claude last reported it
            rows.append((limit_label(key), 100, "--:--"))
        else:
            left = max(0, min(100, round(100 - used)))
            rows.append((limit_label(key), left, countdown(resets - now) if resets else ""))
    return rows


def bar(left, width):
    filled = round(left * width / 100)
    return "⣿" * filled + DIM + "⣀" * (width - filled) + RESET


class Agents:
    def __init__(self):
        self.rows = []
        self.claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        threading.Thread(target=self.poll, daemon=True).start()

    def poll(self):
        # the cli takes a moment to start, so it never runs on the draw loop
        while True:
            try:
                out = subprocess.run(
                    [self.claude, "agents", "--json"],
                    capture_output=True, text=True, timeout=30,
                    stdin=subprocess.DEVNULL,
                ).stdout
                rows = []
                for agent in json.loads(out):
                    if agent.get("state") == "blocked":
                        rank = 0
                    elif agent.get("status") == "busy":
                        rank = 1
                    else:
                        rank = 2
                    name = agent.get("name") or agent.get("id") or "?"
                    rows.append((rank, name.upper().replace(" ", "-")))
                self.rows = sorted(rows)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            time.sleep(AGENT_POLL)


def agent_line(rank, name, width):
    state = ("INPUT", "RUN", "IDLE")[rank]
    room = min(44, width - len(state) - 5)
    if len(name) > room:
        name = name[: max(0, room - 1)] + "…"
    text = f"{name:<{room}}   {state}"
    if rank == 0:
        return f"{REVERSE}{BLINK}⣿{RESET} {BOLD}{text}{RESET}"
    if rank == 1:
        return f"⠶ {text}"
    return f"{DIM}⣀ {text}{RESET}"


def render(cpu, mem, limits, agents, cols, rows):
    width = max(10, cols - 2)
    limit_rows = max(1, len(limits))
    # two labels, the limits, and a blank line between each of the four parts
    fixed = 2 + limit_rows + 3 + (1 if agents else 0)
    spare = rows - 2 - fixed
    shown = agents[: max(0, min(len(agents), spare - 2))]
    height = max(1, min(8, (spare - len(shown)) // 2))

    lines = [""]
    for label, samples in (("CPU", cpu), ("MEM", mem)):
        now = f"{round(samples[-1]):3d}%" if samples else "  --"
        lines.append(f"{BOLD}{label}{RESET} {now}")
        lines += graph(samples, width, height)
        lines.append("")

    if limits:
        bar_width = max(4, min(40, width - 18))
        for label, left, reset in limits:
            pct = f"{left:3d}%"
            if left < LOW:
                pct = f"{REVERSE}{pct}{RESET}"
            lines.append(f"{BOLD}{label:<4}{RESET}{bar(left, bar_width)}  {pct}  {reset}")
    else:
        lines.append(f"{DIM}5H  --{RESET}")

    if shown:
        lines.append("")
        lines += [agent_line(rank, name, width) for rank, name in shown]
    return lines[:rows]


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
    busy, idle = cpu_ticks()
    keep = 2000

    out.write("\033[?1049h\033[?25l")
    tty.setcbreak(fd)
    try:
        tick = time.monotonic()
        while not state["quit"]:
            now = time.monotonic()
            if now >= tick:
                tick = max(tick + 1, now)
                b, i = cpu_ticks()
                span = (b - busy) + (i - idle)
                if span > 0:
                    cpu.append((b - busy) * 100 / span)
                busy, idle = b, i
                mem.append(memory_percent(total))
                del cpu[:-keep], mem[:-keep]

            cols, rows = shutil.get_terminal_size()
            # one synchronized frame (mode 2026), overwritten in place
            frame = "\033[?2026h"
            if state["dirty"]:
                frame += "\033[2J"
                state["dirty"] = False
            lines = render(cpu, mem, read_limits(), agents.rows, cols, rows)
            for n, line in enumerate(lines, 1):
                frame += f"\033[{n};2H{line}\033[K"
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
