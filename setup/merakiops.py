#!/usr/bin/env python3
"""
Telegram monitor bot for a GCP build server. Works in a group/topic or in DM.

Commands (only from ADMIN_ID(s)):
- /status      : uptime, load, RAM, disk, whether a build is running
- /disk        : disk space only
- /ip          : current external IP
- /hours       : server uptime
- /ccache      : ccache size and hit rate (ccache -s)
- /ccacheclear : wipe the whole ccache (needs /confirm)
- /build_vos [sync] [cleanall] [cleandevice] : run ci_bot.sh -o in tmux (needs /confirm)
- /build_stop  : close the build's tmux session (needs /confirm)
- /shutdown    : power off the VM (needs /confirm)
- /reboot      : reboot the VM (needs /confirm)
- /confirm     : confirms the pending action (valid for 30 seconds)

Needs only: python3 + requests + tmux   (pip install requests)
"""

import html
import json
import os
import re
import shlex
import shutil
import subprocess
import time

import requests

# ---------------- CONFIG (set via environment) ----------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "PUT_BOT_TOKEN_HERE")
# Your numeric Telegram user ID. Several admins: ADMIN_ID=111,222
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_ID", "123456789").split(",") if x.strip()}
# Same values as TG_CHAT / TG_TOPIC in your build script.
# CHAT_ID is the group's ID (negative, like -1001234567890). Empty = DM the first admin.
CHAT_ID = int(os.environ["CHAT_ID"]) if os.environ.get("CHAT_ID") else None
# TOPIC_ID: topic to post boot messages in and to listen on. Empty = whole group / General.
TOPIC_ID = int(os.environ["TOPIC_ID"]) if os.environ.get("TOPIC_ID") else None
DISK_PATH = os.environ.get("DISK_PATH", "/")        # e.g. /mnt/disks/build
CCACHE_DIR = os.environ.get("CCACHE_DIR", "")       # the dir your build user's ccache uses
CONFIRM_WINDOW = 30                                 # seconds to confirm dangerous actions
BUILD_PROCS = ["soong_ui", "ninja", "soong_build", "repo", "make"]

# /build_vos: runs ci_bot.sh inside a tmux session owned by BUILD_USER
VOS_DIR = "/home/fox/voltageos"
VOS_SCRIPT = "ci_bot.sh"
BUILD_USER = "fox"
TMUX_SESSION = "vos"
VOS_FLAGS = {"sync": "-s", "cleanall": "-c", "cleandevice": "--c-d"}
# ---------------------------------------------------------------

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
BOOT_TS = time.time() - float(open("/proc/uptime").read().split()[0])
HOME_CHAT = CHAT_ID if CHAT_ID is not None else sorted(ADMIN_IDS)[0]
HOME_THREAD = TOPIC_ID if CHAT_ID is not None else None
BOT_USERNAME = ""
# pending dangerous action, tied to who asked and where
pending = {"action": None, "ts": 0.0, "user": None, "chat": None, "flags": None}


# ---------- helpers ----------
def send(text, chat=None, thread=None):
    """Send to (chat, thread); defaults to the home group/topic."""
    if chat is None:
        chat, thread = HOME_CHAT, HOME_THREAD
    data = {"chat_id": chat, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": "true"}
    if thread:
        data["message_thread_id"] = thread
    try:
        requests.post(f"{API}/sendMessage", data=data, timeout=15)
    except requests.RequestException as e:
        print("send failed:", e)


def fmt_dur(sec):
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m, _ = divmod(r, 60)
    return f"{h}h {m}m"


def external_ip():
    """GCP metadata server first, public lookup as fallback."""
    try:
        r = requests.get(
            "http://metadata.google.internal/computeMetadata/v1/instance/"
            "network-interfaces/0/access-configs/0/external-ip",
            headers={"Metadata-Flavor": "Google"}, timeout=5)
        if r.ok and r.text.strip():
            return r.text.strip()
    except requests.RequestException:
        pass
    try:
        return requests.get("https://api.ipify.org", timeout=5).text.strip()
    except requests.RequestException:
        return "unknown"


def disk_info():
    t, u, f = shutil.disk_usage(DISK_PATH)
    g = 1024 ** 3
    return f"{DISK_PATH}: {f/g:.1f} GB free of {t/g:.1f} GB ({u/t*100:.0f}% used)"


def ram_info():
    mem = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":")
        mem[k] = int(v.split()[0]) * 1024
    total, avail = mem["MemTotal"], mem["MemAvailable"]
    g = 1024 ** 3
    return f"{(total-avail)/g:.1f} / {total/g:.1f} GB used"


def vos_running():
    """True while `bash ... ci_bot.sh` is running (also catches builds you start by hand)."""
    pat = r"bash .*" + re.escape(VOS_SCRIPT)
    return subprocess.run(["pgrep", "-f", pat], capture_output=True).returncode == 0


def build_running():
    for p in BUILD_PROCS:
        if subprocess.run(["pgrep", "-x", p], capture_output=True).returncode == 0:
            return p
    return "ci_bot" if vos_running() else None


def tmux(*args):
    """Run tmux as BUILD_USER, so you can `tmux attach -t vos` from your normal login."""
    cmd = "export TERM=xterm; tmux " + " ".join(shlex.quote(a) for a in args)
    return subprocess.run(["runuser", "-l", BUILD_USER, "-c", cmd],
                          capture_output=True, text=True, timeout=30)


# ---------- ccache ----------
def ccache_run(*args):
    env = os.environ.copy()
    if CCACHE_DIR:
        env["CCACHE_DIR"] = CCACHE_DIR
    try:
        r = subprocess.run(["ccache", *args], capture_output=True, text=True,
                           timeout=60, env=env)
        return (r.stdout + r.stderr).strip() or "(no output)"
    except FileNotFoundError:
        return "ccache is not installed (sudo apt install ccache)"
    except subprocess.TimeoutExpired:
        return "ccache timed out"


def ccache_report():
    out = ccache_run("-s")
    return "<b>ccache</b>\n<pre>" + html.escape(out[:3500]) + "</pre>"


def uptime_report():
    return f"<b>Server uptime</b>\n{fmt_dur(time.time() - BOOT_TS)}"


# ---------- commands ----------
def status_report():
    load1, load5, load15 = os.getloadavg()
    b = build_running()
    return (
        f"<b>Server is ACTIVE</b>\n"
        f"IP: <code>{external_ip()}</code>\n"
        f"Uptime: {fmt_dur(time.time() - BOOT_TS)}\n"
        f"CPU load: {load1:.2f} / {load5:.2f} / {load15:.2f} ({os.cpu_count()} vCPU)\n"
        f"RAM: {ram_info()}\n"
        f"Disk: {disk_info()}\n"
        f"Build: {'running (' + b + ')' if b else 'no build process found'}"
    )


def ask_confirm(action, label, user, chat, thread, flags=None):
    pending.update(action=action, ts=time.time(), user=user, chat=chat, flags=flags)
    b = build_running()
    warn = f"\nA build looks active ({b})!" if b else ""
    send(f"{label}\nSend /confirm within {CONFIRM_WINDOW}s to proceed.{warn}", chat, thread)


def vos_request(args, user, chat, thread):
    """/build_vos [sync] [cleanall] [cleandevice]  ->  bash ci_bot.sh <flags> -o"""
    bad = [a for a in args if a not in VOS_FLAGS]
    if bad:
        send("Unknown option: <code>" + html.escape(" ".join(bad)) + "</code>\n"
             "Usage: /build_vos [sync] [cleanall] [cleandevice]", chat, thread)
        return
    if not os.path.isfile(os.path.join(VOS_DIR, VOS_SCRIPT)):
        send(f"<code>{VOS_SCRIPT}</code> is not present in <code>{VOS_DIR}</code>", chat, thread)
        return
    if vos_running():
        send("A build is already running.", chat, thread)
        return
    names = list(dict.fromkeys(args))              # drop duplicates, keep order
    if "cleanall" in names and "cleandevice" in names:
        names.remove("cleandevice")                # cleanall already covers it
    flags = [VOS_FLAGS[n] for n in names] + ["-o"]  # -o (official) is always added
    ask_confirm("build", f"Start build?\n<code>bash {VOS_SCRIPT} {' '.join(flags)}</code>",
                user, chat, thread, flags)


def run_pending(chat, thread):
    action = pending["action"]
    flags = pending["flags"]
    pending["action"] = None
    if action == "shutdown":
        send("Shutting down now. Start it again from the GCP console.", chat, thread)
        time.sleep(2)
        subprocess.run(["shutdown", "-h", "now"])
    elif action == "reboot":
        send("Rebooting. You will get a message with the new IP when it is back.", chat, thread)
        time.sleep(2)
        subprocess.run(["shutdown", "-r", "now"])
    elif action == "ccacheclear":
        send("Clearing ccache...", chat, thread)
        ccache_run("-C")
        send(ccache_report(), chat, thread)
    elif action == "build":
        if vos_running():                          # re-check, it may have started meanwhile
            send("A build is already running. Not starting another.", chat, thread)
            return
        script = f"bash {VOS_SCRIPT} {' '.join(flags)}; exec bash"
        tmux("kill-session", "-t", TMUX_SESSION)   # remove an idle leftover session
        res = tmux("new-session", "-d", "-s", TMUX_SESSION, "-c", VOS_DIR, script)
        if res.returncode == 0:
            send(f"Build started in tmux session <code>{TMUX_SESSION}</code>:\n"
                 f"<code>bash {VOS_SCRIPT} {' '.join(flags)}</code>", chat, thread)
        else:
            err = (res.stderr or res.stdout).strip()[:500]
            send("Could not start the build:\n<pre>" + html.escape(err) + "</pre>", chat, thread)
    elif action == "buildstop":
        if tmux("has-session", "-t", TMUX_SESSION).returncode != 0:
            send(f"No tmux session <code>{TMUX_SESSION}</code> found.", chat, thread)
            return
        tmux("kill-session", "-t", TMUX_SESSION)
        time.sleep(3)
        b = build_running()
        send(f"Session closed, but <code>{b}</code> is still running." if b
             else "Build stopped.", chat, thread)


def handle(cmd, args, user, chat, thread):
    cmd = cmd.lower()
    r = (chat, thread)

    if cmd in ("/start", "/help"):
        send("/status /disk /ip /hours /ccache /ccacheclear /build_vos /build_stop "
             "/shutdown /reboot", *r)
    elif cmd == "/status":
        send(status_report(), *r)
    elif cmd == "/disk":
        send(disk_info(), *r)
    elif cmd == "/ip":
        send(f"<code>{external_ip()}</code>", *r)
    elif cmd == "/hours":
        send(uptime_report(), *r)
    elif cmd == "/ccache":
        send(ccache_report(), *r)
    elif cmd == "/ccacheclear":
        ask_confirm("ccacheclear", "This wipes the ENTIRE ccache. Next build will be slow.", user, chat, thread)
    elif cmd == "/build_vos":
        vos_request(args, user, chat, thread)
    elif cmd == "/build_stop":
        if tmux("has-session", "-t", TMUX_SESSION).returncode != 0:
            send(f"No tmux session <code>{TMUX_SESSION}</code> found.", *r)
        else:
            ask_confirm("buildstop", f"Stop the build and close tmux session <code>{TMUX_SESSION}</code>?",
                        user, chat, thread)
    elif cmd == "/shutdown":
        ask_confirm("shutdown", "Power off the server?", user, chat, thread)
    elif cmd == "/reboot":
        ask_confirm("reboot", "Reboot the server?", user, chat, thread)
    elif cmd == "/confirm":
        ok = (pending["action"] and pending["user"] == user and pending["chat"] == chat
              and time.time() - pending["ts"] <= CONFIRM_WINDOW)
        if ok:
            run_pending(chat, thread)
        else:
            pending["action"] = None
            send("Nothing pending (or it expired). Send the command again.", *r)


def allowed_here(msg, chat, thread):
    """Admin DM, or the configured group (and topic, if TOPIC_ID is set)."""
    user = msg.get("from", {}).get("id")
    if user not in ADMIN_IDS:
        return False
    if msg.get("chat", {}).get("type") == "private":
        return True
    if CHAT_ID is None or chat != CHAT_ID:
        return False
    return TOPIC_ID is None or thread == TOPIC_ID


def main():
    global BOT_USERNAME
    try:
        BOT_USERNAME = requests.get(f"{API}/getMe", timeout=15).json()["result"]["username"].lower()
    except (requests.RequestException, KeyError, ValueError):
        pass

    send(f"<b>Server booted</b>\nIP: <code>{external_ip()}</code>\n{disk_info()}")

    offset = None
    while True:
        try:
            r = requests.get(f"{API}/getUpdates",
                             params={"timeout": 30, "offset": offset,
                                     "allowed_updates": json.dumps(["message"])},
                             timeout=40).json()
        except (requests.RequestException, ValueError):
            time.sleep(5)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            chat = msg.get("chat", {}).get("id")
            # thread id only counts when the group really uses topics
            thread = msg.get("message_thread_id") if msg.get("is_topic_message") else None
            if not allowed_here(msg, chat, thread):
                continue  # ignore everyone else, silently
            text = msg.get("text", "")
            if not text.startswith("/"):
                continue
            parts = text.split()
            cmd, _, target = parts[0].partition("@")
            if target and BOT_USERNAME and target.lower() != BOT_USERNAME:
                continue  # command meant for another bot in the group
            handle(cmd, [a.lower() for a in parts[1:]], msg["from"]["id"], chat, thread)


if __name__ == "__main__":
    main()
