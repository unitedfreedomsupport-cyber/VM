"""
Virtual Manager - LXC VPS deployer for Discord (prefix commands).

Roles: owner > admin > user. Anyone without a role is denied.
Every VPS gets a name and a 6-character ID. Nodes are LXD hosts (local or remote).
Custom emoji come from the emojis/ folder via .emoji-sync.
"""

import os
import re
import json
import shutil
import secrets
import asyncio
from datetime import datetime, timezone

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
PREFIX = os.getenv("PREFIX", ".")
DB_PATH = os.getenv("DB_PATH", "vm_data.json")
EMOJI_DIR = os.getenv("EMOJI_DIR", "emojis")
DEFAULT_IMAGE = os.getenv("DEFAULT_IMAGE", "ubuntu:24.04")

ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
LEVELS = {"user": 1, "admin": 2, "owner": 3}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,23}$")
SNAP_RE = re.compile(r"^[a-z0-9-]{1,30}$")
SSHX_RE = re.compile(r"https://sshx\.io/s/[^\s\x1b]+")
PLANS = {
    "starter": {"cpu": 1, "ram": 1, "disk": 10},
    "pro": {"cpu": 2, "ram": 4, "disk": 40},
    "max": {"cpu": 4, "ram": 8, "disk": 80},
}
IMAGES = ["ubuntu:24.04", "ubuntu:22.04", "debian:12", "alpine/3.20", "archlinux"]
PAST = {"start": "started", "stop": "stopped", "restart": "restarted"}
HEALTH_CMD = "uptime; echo; free -m 2>/dev/null | head -2; echo; df -h / | tail -1"
DDOS_CMD = (
    "echo SYN_RECV=$(ss -tn state syn-recv 2>/dev/null | tail -n +2 | wc -l); "
    "echo ESTAB=$(ss -tn state established 2>/dev/null | tail -n +2 | wc -l); "
    "ss -tn state established 2>/dev/null | tail -n +2 | awk '{print $5}' "
    "| sed 's/:[0-9]*$//' | sort | uniq -c | sort -rn | head -5; "
    "uptime"
)


# ================================================================ storage

class Store:
    def __init__(self, path):
        self.path = path
        self.data = {"roles": {}, "vps": {}, "nodes": {}, "emojis": {}}
        if os.path.exists(path):
            with open(path) as f:
                self.data.update(json.load(f))
        self.data["nodes"].setdefault("local", {"address": None})

    def save(self):
        with open(self.path, "w") as f:
            json.dump(self.data, f, indent=2)


store = Store(DB_PATH)

# Plans are editable with .planedit. The live PLANS dict is loaded from the database.
store.data.setdefault("plans", {k: dict(v) for k, v in PLANS.items()})
PLANS.clear()
PLANS.update({k: dict(v) for k, v in store.data["plans"].items()})


def save_plans():
    store.data["plans"] = {k: dict(v) for k, v in PLANS.items()}
    store.save()


# ================================================================ shell / lxc

async def sh(*args, timeout=120):
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError:
        return 1, "", f"{args[0]} is not installed on this host"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "", "operation timed out"
    return proc.returncode, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()


def lxc(*args, timeout=120):
    return sh("lxc", *args, timeout=timeout)


async def fetch_instances(node):
    args = ["list"]
    if node != "local":
        args.append(f"{node}:")
    rc, out, _ = await lxc(*args, "--format", "json")
    if rc != 0:
        return None  # node unreachable
    return json.loads(out) if out else []


async def live_map():
    result = {}
    for node in store.data["nodes"]:
        items = await fetch_instances(node)
        for item in items or []:
            result[(node, item["name"])] = item
    return result


def lxc_ref(vid):
    meta = store.data["vps"][vid]
    return meta["lxc"] if meta["node"] == "local" else f"{meta['node']}:{meta['lxc']}"


async def vps_item(vid):
    meta = store.data["vps"][vid]
    items = await fetch_instances(meta["node"])
    for item in items or []:
        if item["name"] == meta["lxc"]:
            return item
    return None


def ipv4(item):
    if not item:
        return "none"
    nets = (item.get("state") or {}).get("network") or {}
    for iface, data in nets.items():
        if iface == "lo":
            continue
        for addr in data.get("addresses", []):
            if addr.get("family") == "inet" and addr.get("scope") == "global":
                return addr["address"]
    return "none"


def status_of(item):
    return item["status"] if item else "unknown"


def usage_text(item):
    state = (item or {}).get("state") or {}
    cpu_s = (state.get("cpu") or {}).get("usage", 0) / 1e9
    mem = (state.get("memory") or {}).get("usage", 0) / 1024 / 1024
    disk = ((state.get("disk") or {}).get("root") or {}).get("usage", 0) / 1024 / 1024 / 1024
    return cpu_s, mem, disk


TRY_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


async def start_sshx(ref):
    script = (
        "export PATH=/usr/local/bin:/usr/bin:/bin:$PATH; "
        "command -v curl >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq curl) || apk add -q curl || true; "
        "command -v sshx >/dev/null 2>&1 || curl -sSf https://sshx.io/get | sh >/tmp/sshx-install.log 2>&1 || true; "
        "SSHX_BIN=$(command -v sshx || echo /usr/local/bin/sshx); "
        "pkill -x sshx 2>/dev/null || true; rm -f /tmp/sshx.log; "
        "setsid $SSHX_BIN </dev/null >/tmp/sshx.log 2>&1 & "
    )
    await lxc("exec", ref, "--", "sh", "-c", script, timeout=600)
    log = ""
    for _ in range(30):
        _, log, _ = await lxc("exec", ref, "--", "sh", "-c", "cat /tmp/sshx.log 2>/dev/null", timeout=20)
        match = SSHX_RE.search(log)
        if match:
            return match.group(0), log
        await asyncio.sleep(1.5)
    return None, log


async def start_web_terminal(ref):
    """Fallback: browser terminal (ttyd) exposed through a Cloudflare quick tunnel. No account needed."""
    pw = secrets.token_urlsafe(12)
    script = (
        "export PATH=/usr/local/bin:/usr/bin:/bin:$PATH; "
        "command -v curl >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq curl) || apk add -q curl || true; "
        "command -v ttyd >/dev/null 2>&1 || (apt-get install -y -qq ttyd >/dev/null 2>&1) || apk add -q ttyd >/dev/null 2>&1 || true; "
        "if ! command -v cloudflared >/dev/null 2>&1; then "
        "A=amd64; case $(uname -m) in aarch64|arm64) A=arm64;; esac; "
        "curl -fsSL -o /usr/local/bin/cloudflared "
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$A "
        "&& chmod +x /usr/local/bin/cloudflared; "
        "fi; "
        "pkill -x ttyd 2>/dev/null || true; pkill -x cloudflared 2>/dev/null || true; "
        "rm -f /tmp/ttyd.log /tmp/tunnel.log; "
        "setsid ttyd -p 7681 -c vm:" + pw + " -W sh </dev/null >/tmp/ttyd.log 2>&1 & "
        "setsid cloudflared tunnel --no-autoupdate --url http://localhost:7681 </dev/null >/tmp/tunnel.log 2>&1 & "
    )
    await lxc("exec", ref, "--", "sh", "-c", script, timeout=900)
    log = ""
    for _ in range(40):
        _, log, _ = await lxc("exec", ref, "--", "sh", "-c",
                              "cat /tmp/tunnel.log 2>/dev/null; echo ---; cat /tmp/ttyd.log 2>/dev/null", timeout=20)
        match = TRY_RE.search(log)
        if match:
            return match.group(0), "vm", pw, log
        await asyncio.sleep(2)
    return None, "", "", log


def remote_url(addr):
    if not addr.startswith("https://"):
        addr = "https://" + addr
    if not re.search(r":\d+$", addr.replace("https://", "")):
        addr += ":8443"
    return addr


# ================================================================ emoji / embeds

def E(name):
    eid = store.data["emojis"].get(name)
    return f"<:{name}:{eid}>" if eid else ""


def PE(name):
    eid = store.data["emojis"].get(name)
    return discord.PartialEmoji(name=name, id=int(eid)) if eid else None


def embed(title, desc="", fields=(), icon=None):
    head = f"{E(icon)} " if icon and E(icon) else ""
    e = discord.Embed(
        title=(head + title)[:256],
        description=(desc or None),
        color=discord.Color.default(),  # default colour: no stripe
    )
    for name, value, inline in fields:
        e.add_field(name=str(name)[:256], value=str(value)[:1024] or "none", inline=inline)
    e.set_footer(text="Virtual Manager")
    e.timestamp = datetime.now(timezone.utc)
    return e


async def reply_err(ctx, title, desc):
    return await ctx.reply(embed=embed(title, desc, icon="err"), mention_author=False)


async def dm(ctx, e):
    try:
        await ctx.author.send(embed=e)
        await ctx.reply(embed=embed("Sent", "Check your DMs."), mention_author=False)
    except discord.Forbidden:
        await reply_err(ctx, "DMs closed", "Enable direct messages from server members to receive this.")


# ================================================================ permissions

def role_of(uid):
    if uid == OWNER_ID:
        return "owner"
    return store.data["roles"].get(str(uid))


def has_level(uid, need):
    role = role_of(uid)
    return role is not None and LEVELS[role] >= LEVELS[need]


def can_manage(uid, vid):
    if has_level(uid, "admin"):
        return True
    return store.data["vps"].get(vid, {}).get("owner") == str(uid)


def requires(level):
    async def predicate(ctx):
        if has_level(ctx.author.id, level):
            return True
        raise commands.CheckFailure(level)
    return commands.check(predicate)


def find_vps(ref):
    ref = ref.strip()
    for vid, meta in store.data["vps"].items():
        if vid == ref.upper() or meta["name"].lower() == ref.lower():
            return vid
    return None


def new_id():
    while True:
        vid = "".join(secrets.choice(ID_ALPHABET) for _ in range(6))
        if vid not in store.data["vps"]:
            return vid


# ================================================================ actions

async def perform(vid, action):
    if vid not in store.data["vps"]:
        return embed("Not found", "That VPS no longer exists.", icon="err")
    meta = store.data["vps"][vid]
    ref = lxc_ref(vid)

    if action in PAST:
        rc, _, e = await lxc(action, ref, timeout=300)
        if rc:
            return embed("Failed", e or "unknown error", icon="err")
        item = await vps_item(vid)
        return embed(f"{meta['name']} {PAST[action]}", f"Status: {status_of(item)}", icon=action)

    if action == "sshx":
        link, log = await start_sshx(ref)
        if link:
            return embed("SSHX live", f"{link}\n\nAnyone with this link has root access. Stop it when finished.", icon="sshx")
        url, user, pw, tlog = await start_web_terminal(ref)
        if url:
            return embed("Web terminal live (fallback)",
                         f"{url}\n\nUsername: `{user}`\nPassword: ||{pw}||\n\n"
                         "Open the link in any browser on PC or phone. Stop it with Stop SSHX.", icon="sshx")
        return embed("Terminal failed",
                     f"SSHX log:\n```\n{log[-600:] or 'no output'}\n```\nWeb terminal log:\n```\n{tlog[-600:] or 'no output'}\n```",
                     icon="err")

    if action == "sshx_stop":
        await lxc("exec", ref, "--", "sh", "-c", "pkill -x sshx; pkill -x ttyd; pkill -x cloudflared; true")
        return embed("SSHX stopped", f"The shared terminal on `{meta['name']}` was closed.", icon="sshx_stop")

    if action == "health":
        rc, out, err = await lxc("exec", ref, "--", "sh", "-c", HEALTH_CMD, timeout=60)
        return embed(f"Health: {meta['name']}", f"```\n{(out or err)[-3000:] or 'no output'}\n```", icon="health")

    if action == "usage":
        item = await vps_item(vid)
        if not item:
            return embed("Offline", f"`{meta['name']}` could not be read from its node.", icon="err")
        cpu_s, mem, disk = usage_text(item)
        return embed(f"Usage: {meta['name']}", "", [
            ("Status", status_of(item), True),
            ("CPU time", f"{cpu_s:.1f} s", True),
            ("Memory", f"{mem:.0f} MB", True),
            ("Disk", f"{disk:.2f} GB", True),
        ], icon="usage")

    if action == "password":
        pw = secrets.token_urlsafe(16)
        rc, _, e = await lxc("exec", ref, "--", "sh", "-c", f"echo 'root:{pw}' | chpasswd")
        if rc:
            return embed("Failed", e or "unknown error", icon="err")
        return embed("Root password reset", f"||{pw}||", icon="password")

    if action == "snapshot":
        snap = f"snap-{datetime.now(timezone.utc):%Y%m%d%H%M}"
        rc, _, e = await lxc("snapshot", ref, snap, timeout=600)
        if rc:
            return embed("Failed", e or "unknown error", icon="err")
        return embed("Snapshot created", f"`{meta['name']}` saved as `{snap}`.", icon="snap")

    if action == "delete":
        rc, _, e = await lxc("delete", ref, "--force", timeout=300)
        if rc and "not found" not in e.lower():
            return embed("Failed", e or "unknown error", icon="err")
        store.data["vps"].pop(vid, None)
        store.save()
        return embed("VPS deleted", f"`{meta['name']}` ({vid}) was removed.", icon="delete")

    return embed("Unknown action", action, icon="err")


async def manage_embed(vid):
    meta = store.data["vps"][vid]
    item = await vps_item(vid)
    return embed(f"{meta['name']}", "", [
        ("ID", vid, True),
        ("Status", status_of(item), True),
        ("IPv4", ipv4(item), True),
        ("Owner", f"<@{meta['owner']}>", True),
        ("Node", meta["node"], True),
        ("Image", meta["image"], True),
        ("Plan", f"{meta.get('plan', 'custom')}: {meta['cpu']} vCPU / {meta['ram']} GB RAM / {meta['disk']} GB disk", False),
    ], icon="vps")


async def deploy(node, plan, image, name, owner_id):
    if any(m["name"].lower() == name.lower() for m in store.data["vps"].values()):
        return None, f"A VPS named `{name}` already exists."
    vid = new_id()
    lxc_name = f"vm-{vid.lower()}"
    p = PLANS[plan]
    prefix = "" if node == "local" else f"{node}:"
    rc, _, e = await lxc("launch", image, prefix + lxc_name,
                         "-c", f"limits.cpu={p['cpu']}",
                         "-c", f"limits.memory={p['ram']}GiB",
                         "-d", f"root,size={p['disk']}GiB", timeout=900)
    if rc:
        return None, e or "launch failed"
    store.data["vps"][vid] = {
        "name": name, "owner": str(owner_id), "node": node, "lxc": lxc_name,
        "image": image, "plan": plan, "cpu": p["cpu"], "ram": p["ram"], "disk": p["disk"],
        "created": datetime.now(timezone.utc).isoformat(),
    }
    store.save()
    return vid, None


# ================================================================ UI components

class Confirm(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=45)
        self.user_id = user_id
        self.value = None

    async def interaction_check(self, interaction):
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def yes(self, interaction, _):
        self.value = True
        self.stop()
        await interaction.response.defer()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction, _):
        self.value = False
        self.stop()
        await interaction.response.defer()


async def ask_confirm(ctx, title, desc):
    view = Confirm(ctx.author.id)
    msg = await ctx.reply(embed=embed(title, desc, icon="warn"), view=view, mention_author=False)
    await view.wait()
    return view.value is True, msg


ACTIONS = [
    ("Start", "start", discord.ButtonStyle.success, 0),
    ("Stop", "stop", discord.ButtonStyle.danger, 0),
    ("Restart", "restart", discord.ButtonStyle.primary, 0),
    ("SSHX", "sshx", discord.ButtonStyle.primary, 0),
    ("Stop SSHX", "sshx_stop", discord.ButtonStyle.secondary, 0),
    ("Health", "health", discord.ButtonStyle.primary, 1),
    ("Usage", "usage", discord.ButtonStyle.secondary, 1),
    ("Snapshot", "snapshot", discord.ButtonStyle.secondary, 1),
    ("Password", "password", discord.ButtonStyle.secondary, 1),
    ("Delete", "delete", discord.ButtonStyle.danger, 1),
]


class ManageView(discord.ui.View):
    def __init__(self, vid):
        super().__init__(timeout=900)
        self.vid = vid
        for label, action, style, row in ACTIONS:
            btn = discord.ui.Button(label=label, style=style, row=row, emoji=PE(action))
            btn.callback = self.make_callback(action)
            self.add_item(btn)

    def make_callback(self, action):
        async def callback(interaction):
            await self.run(interaction, action)
        return callback

    async def interaction_check(self, interaction):
        if can_manage(interaction.user.id, self.vid):
            return True
        await interaction.response.send_message(
            embed=embed("Access denied", "You can only manage VPS assigned to you.", icon="lock"), ephemeral=True)
        return False

    async def run(self, interaction, action):
        if action == "delete":
            if not has_level(interaction.user.id, "admin"):
                return await interaction.response.send_message(
                    embed=embed("Access denied", "Only admins can delete VPS.", icon="lock"), ephemeral=True)
            view = Confirm(interaction.user.id)
            await interaction.response.send_message(
                embed=embed("Confirm delete", "This permanently deletes the VPS and its data.", icon="warn"),
                view=view, ephemeral=True)
            await view.wait()
            if not view.value:
                return await interaction.followup.send(embed=embed("Cancelled", "No changes were made."), ephemeral=True)
            return await interaction.followup.send(embed=await perform(self.vid, "delete"), ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await perform(self.vid, action), ephemeral=True)


class PickView(discord.ui.View):
    def __init__(self, vids):
        super().__init__(timeout=120)
        select = discord.ui.Select(
            placeholder="Choose a VPS",
            options=[discord.SelectOption(label=f"{store.data['vps'][v]['name']} ({v})", value=v) for v in vids[:25]],
        )
        select.callback = self.picked
        self.add_item(select)

    async def picked(self, interaction):
        vid = interaction.data["values"][0]
        if not can_manage(interaction.user.id, vid):
            return await interaction.response.send_message(
                embed=embed("Access denied", "That VPS is not assigned to you.", icon="lock"), ephemeral=True)
        await interaction.response.send_message(embed=await manage_embed(vid), view=ManageView(vid), ephemeral=True)


class DeployModal(discord.ui.Modal, title="Deploy VPS"):
    vps_name = discord.ui.TextInput(label="VPS name", placeholder="my-server", min_length=3, max_length=24)
    owner_id = discord.ui.TextInput(label="Owner Discord ID (blank = you)", required=False, max_length=20)

    def __init__(self, parent):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not has_level(interaction.user.id, "admin"):
            return await interaction.followup.send(embed=embed("Access denied", "Admins only.", icon="lock"), ephemeral=True)
        name = self.vps_name.value.strip().lower()
        if not NAME_RE.match(name):
            return await interaction.followup.send(
                embed=embed("Invalid name", "Use 3-24 lowercase letters, digits or dashes, starting with a letter.", icon="err"),
                ephemeral=True)
        raw = self.owner_id.value.strip()
        if raw and not raw.isdigit():
            return await interaction.followup.send(embed=embed("Invalid owner", "Owner must be a Discord user ID.", icon="err"), ephemeral=True)
        owner = int(raw) if raw else interaction.user.id
        v = self.parent
        vid, err = await deploy(v.node, v.plan, v.image, name, owner)
        if err:
            return await interaction.followup.send(embed=embed("Deploy failed", err, icon="err"), ephemeral=True)
        item = await vps_item(vid)
        p = PLANS[v.plan]
        await interaction.followup.send(embed=embed("VPS deployed", f"`{name}` is ready.", [
            ("ID", vid, True), ("Owner", f"<@{owner}>", True), ("Node", v.node, True),
            ("Image", v.image, True), ("Resources", f"{p['cpu']} vCPU / {p['ram']} GB / {p['disk']} GB", False),
            ("IPv4", ipv4(item), True), ("Status", status_of(item), True),
        ], icon="vps"), ephemeral=True)


class DeployView(discord.ui.View):
    def __init__(self, author_id):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.plan = "pro" if "pro" in PLANS else next(iter(PLANS))
        self.image = DEFAULT_IMAGE
        self.node = "local"

        plan_sel = discord.ui.Select(placeholder="Plan", row=0, options=[
            discord.SelectOption(label=k.title(), value=k, default=(k == self.plan),
                                 description=f"{v['cpu']} vCPU / {v['ram']} GB RAM / {v['disk']} GB disk")
            for k, v in PLANS.items()])
        plan_sel.callback = self.on_plan

        image_sel = discord.ui.Select(placeholder="Image", row=1, options=[
            discord.SelectOption(label=i, value=i, default=(i == self.image)) for i in IMAGES])
        image_sel.callback = self.on_image

        node_sel = discord.ui.Select(placeholder="Node", row=2, options=[
            discord.SelectOption(label=n, value=n, default=(n == self.node),
                                 description=(meta.get("address") or "this host"))
            for n, meta in list(store.data["nodes"].items())[:25]])
        node_sel.callback = self.on_node

        cont = discord.ui.Button(label="Continue", style=discord.ButtonStyle.success, row=3, emoji=PE("vps"))
        cont.callback = self.on_continue

        for item in (plan_sel, image_sel, node_sel, cont):
            self.add_item(item)

    def preview(self):
        p = PLANS[self.plan]
        return embed("Deploy a VPS", "Pick the options below, then press Continue to name it.", [
            ("Plan", f"{self.plan.title()}: {p['cpu']} vCPU / {p['ram']} GB / {p['disk']} GB", False),
            ("Image", self.image, True),
            ("Node", self.node, True),
        ], icon="vps")

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(embed=embed("Not yours", "Only the person who opened this can use it.", icon="lock"), ephemeral=True)
            return False
        if not has_level(interaction.user.id, "admin"):
            await interaction.response.send_message(embed=embed("Access denied", "Admins only.", icon="lock"), ephemeral=True)
            return False
        return True

    async def on_plan(self, interaction):
        self.plan = interaction.data["values"][0]
        await interaction.response.edit_message(embed=self.preview(), view=self)

    async def on_image(self, interaction):
        self.image = interaction.data["values"][0]
        await interaction.response.edit_message(embed=self.preview(), view=self)

    async def on_node(self, interaction):
        self.node = interaction.data["values"][0]
        await interaction.response.edit_message(embed=self.preview(), view=self)

    async def on_continue(self, interaction):
        await interaction.response.send_modal(DeployModal(self))


# ================================================================ bot

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None, case_insensitive=True)


@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.Game(name=f"{PREFIX}help"))
    print(f"Virtual Manager online as {bot.user} ({len(bot.commands)} commands)")


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.CheckFailure):
        e = embed("Access denied", "You do not have permission for this command.", icon="lock")
    elif isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        usage = f"`{PREFIX}{ctx.command.qualified_name} {ctx.command.signature}`" if ctx.command else "Check the usage."
        e = embed("Usage", usage, icon="err")
    else:
        e = embed("Error", str(getattr(error, "original", error))[:1000], icon="err")
    await ctx.reply(embed=e, mention_author=False)


# ---------------------------------------------------------------- info

@bot.command(name="help", help="Show all commands")
async def cmd_help(ctx):
    await ctx.reply(embed=embed("Command Index", f"Prefix: `{PREFIX}`", [
        ("General", "`help` `ping` `whoami` `host` `plans` `images`", False),
        ("VPS (user)", "`list` `info` `manage` `start` `stop` `restart` `health` `usage` `ip` `exec` `sshx` `sshx-stop` `password` `snapshot` `snapshots` `restore` `ddos`", False),
        ("Admin", "`vps-deploy` `planedit` `resize` `delete` `transfer` `all` `users` `user-add` `user-remove` `node` `nodecheck`", False),
        ("Owner", "`admin-add` `admin-remove` `emoji-sync` `emoji-list` `export`", False),
    ], icon="vps"), mention_author=False)


@bot.command(name="ping", help="Check bot latency")
async def cmd_ping(ctx):
    await ctx.reply(embed=embed("Pong", f"Latency: {round(bot.latency * 1000)} ms", icon="ok"), mention_author=False)


@bot.command(name="whoami", help="Show your role and assigned VPS")
@requires("user")
async def cmd_whoami(ctx):
    mine = [v for v in store.data["vps"] if can_manage(ctx.author.id, v) and store.data["vps"][v]["owner"] == str(ctx.author.id)]
    await ctx.reply(embed=embed("Identity", "", [
        ("Role", role_of(ctx.author.id).title(), True),
        ("Assigned VPS", len(mine), True),
    ], icon="ok"), mention_author=False)


@bot.command(name="host", help="Show host load, memory, disk and instances")
@requires("user")
async def cmd_host(ctx):
    du = shutil.disk_usage("/")
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            mem[key] = int(val.split()[0]) // 1024
    load1, load5, load15 = os.getloadavg()
    count = len(await fetch_instances("local") or [])
    await ctx.reply(embed=embed("Host Status", "", [
        ("Load (1/5/15)", f"{load1:.2f} / {load5:.2f} / {load15:.2f}", True),
        ("Memory", f"{(mem['MemTotal'] - mem['MemAvailable']) // 1024} / {mem['MemTotal'] // 1024} GB", True),
        ("Disk", f"{du.used // 2**30} / {du.total // 2**30} GB", True),
        ("Local instances", count, True),
    ], icon="host"), mention_author=False)


@bot.command(name="plans", help="Show deploy plans")
@requires("user")
async def cmd_plans(ctx):
    await ctx.reply(embed=embed("Plans", "\n".join(
        f"`{k}`: {v['cpu']} vCPU / {v['ram']} GB RAM / {v['disk']} GB disk" for k, v in PLANS.items()), icon="vps"),
        mention_author=False)


@bot.command(name="images", help="Show base images")
@requires("user")
async def cmd_images(ctx):
    await ctx.reply(embed=embed("Images", "\n".join(f"`{i}`" for i in IMAGES), icon="vps"), mention_author=False)


# ---------------------------------------------------------------- VPS (user)

@bot.command(name="list", help="List VPS you can manage")
@requires("user")
async def cmd_list(ctx):
    live = await live_map()
    rows = []
    for vid, meta in store.data["vps"].items():
        if can_manage(ctx.author.id, vid):
            item = live.get((meta["node"], meta["lxc"]))
            rows.append(f"`{meta['name']}` `{vid}` - {status_of(item).lower()} - {ipv4(item)}")
    await ctx.reply(embed=embed("Your VPS", "\n".join(rows) or "No VPS assigned to you.", icon="vps"), mention_author=False)


@bot.command(name="info", help="Show details for a VPS")
@requires("user")
async def cmd_info(ctx, vps: str):
    vid = find_vps(vps)
    if not vid or not can_manage(ctx.author.id, vid):
        return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
    await ctx.reply(embed=await manage_embed(vid), mention_author=False)


@bot.command(name="manage", help="Open the control panel for a VPS")
@requires("user")
async def cmd_manage(ctx, vps: str = None):
    if vps:
        vid = find_vps(vps)
        if not vid or not can_manage(ctx.author.id, vid):
            return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
        return await ctx.reply(embed=await manage_embed(vid), view=ManageView(vid), mention_author=False)
    owned = [v for v in store.data["vps"] if can_manage(ctx.author.id, v)]
    if not owned:
        return await reply_err(ctx, "No VPS", "Nothing is assigned to you yet.")
    await ctx.reply(embed=embed("Pick a VPS", "Choose one to open its control panel."),
                    view=PickView(owned), mention_author=False)


@bot.command(name="ip", help="Show a VPS IPv4 address")
@requires("user")
async def cmd_ip(ctx, vps: str):
    vid = find_vps(vps)
    if not vid or not can_manage(ctx.author.id, vid):
        return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
    await ctx.reply(embed=embed("IPv4", f"`{store.data['vps'][vid]['name']}` is at `{ipv4(await vps_item(vid))}`.", icon="vps"),
                    mention_author=False)


@bot.command(name="exec", help="Run a shell command inside a VPS")
@requires("user")
async def cmd_exec(ctx, vps: str, *, command: str):
    vid = find_vps(vps)
    if not vid or not can_manage(ctx.author.id, vid):
        return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
    async with ctx.typing():
        rc, out, err = await lxc("exec", lxc_ref(vid), "--", "sh", "-c", command, timeout=60)
    output = "\n".join(p for p in (out, err) if p).strip() or "(no output)"
    await ctx.reply(embed=embed(f"Exec: {store.data['vps'][vid]['name']}", f"```\n{output[-3000:]}\n```", [("Exit code", rc, True)], icon="vps"),
                    mention_author=False)


@bot.command(name="ddos", help="Check a VPS (or the host) for a DDoS signature")
@requires("user")
async def cmd_ddos(ctx, vps: str = None):
    if vps:
        vid = find_vps(vps)
        if not vid or not can_manage(ctx.author.id, vid):
            return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
        target = store.data["vps"][vid]["name"]
        async with ctx.typing():
            _, out, err = await lxc("exec", lxc_ref(vid), "--", "sh", "-c", DDOS_CMD, timeout=60)
    else:
        if not has_level(ctx.author.id, "admin"):
            return await reply_err(ctx, "Access denied", "Only admins can check the host.")
        target = "host"
        async with ctx.typing():
            _, out, err = await sh("sh", "-c", DDOS_CMD, timeout=60)

    text = out or err
    syn = int(re.search(r"SYN_RECV=(\d+)", text).group(1)) if re.search(r"SYN_RECV=(\d+)", text) else 0
    estab = int(re.search(r"ESTAB=(\d+)", text).group(1)) if re.search(r"ESTAB=(\d+)", text) else 0
    tops = [int(c) for c in re.findall(r"^\s*(\d+) \S+$", text, re.M)]
    top = max(tops, default=0)
    if syn >= 200 or top >= 300:
        icon, verdict = "warn", "Possible flood: large SYN backlog or one source is dominating connections."
    elif syn >= 50 or top >= 100:
        icon, verdict = "warn", "Elevated: connection pattern is unusual. Keep watching."
    else:
        icon, verdict = "ok", "Clear: no flood signature detected."
    note = " Install iproute2 for accurate results." if "not found" in text.lower() else ""
    top_lines = "\n".join(l for l in text.splitlines() if re.match(r"^\s*\d+ \S+$", l)) or "none"
    await ctx.reply(embed=embed("DDoS check", f"{verdict}{note}\n\nDetection only: this does not block traffic. "
                                              "Use a firewall or upstream protection to mitigate.", [
        ("Target", target, True),
        ("Half-open (SYN)", syn, True),
        ("Established", estab, True),
        ("Top sources", f"```\n{top_lines[:900]}\n```", False),
    ], icon=icon), mention_author=False)


def vps_command(name, action, desc, secret=False):
    @bot.command(name=name, help=desc)
    @requires("user")
    async def _cmd(ctx, vps: str):
        vid = find_vps(vps)
        if not vid:
            return await reply_err(ctx, "Not found", f"No VPS matches `{vps}`.")
        if not can_manage(ctx.author.id, vid):
            return await reply_err(ctx, "Access denied", "You can only manage VPS assigned to you.")
        async with ctx.typing():
            e = await perform(vid, action)
        if secret:
            return await dm(ctx, e)
        await ctx.reply(embed=e, mention_author=False)
    return _cmd


vps_command("start", "start", "Start a VPS")
vps_command("stop", "stop", "Stop a VPS")
vps_command("restart", "restart", "Restart a VPS")
vps_command("sshx", "sshx", "Start a shared SSHX terminal (sent by DM)", secret=True)
vps_command("sshx-stop", "sshx_stop", "Stop the SSHX terminal")
vps_command("health", "health", "Health check for a VPS")
vps_command("usage", "usage", "Live CPU, memory and disk usage")
vps_command("password", "password", "Reset root password (sent by DM)", secret=True)
vps_command("snapshot", "snapshot", "Create a timestamped snapshot")


@bot.command(name="snapshots", help="List snapshots of a VPS")
@requires("user")
async def cmd_snapshots(ctx, vps: str):
    vid = find_vps(vps)
    if not vid or not can_manage(ctx.author.id, vid):
        return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
    rc, out, e = await lxc("query", f"/1.0/instances/{lxc_ref(vid)}/snapshots?recursion=1")
    if rc:
        return await reply_err(ctx, "Failed", e or "unknown error")
    names = [s["name"] for s in json.loads(out or "[]")]
    await ctx.reply(embed=embed(f"Snapshots: {store.data['vps'][vid]['name']}",
                                "\n".join(f"`{n}`" for n in names) or "No snapshots yet.", icon="snap"),
                    mention_author=False)


@bot.command(name="restore", help="Restore a VPS from a snapshot")
@requires("user")
async def cmd_restore(ctx, vps: str, snapshot: str):
    vid = find_vps(vps)
    if not vid or not can_manage(ctx.author.id, vid):
        return await reply_err(ctx, "Not found", f"No VPS you manage matches `{vps}`.")
    ok, msg = await ask_confirm(ctx, "Confirm restore",
                                f"Restore `{store.data['vps'][vid]['name']}` to `{snapshot}`? Current state will be lost.")
    if not ok:
        return await msg.edit(embed=embed("Cancelled", "No changes were made."), view=None)
    rc, _, e = await lxc("restore", lxc_ref(vid), snapshot, timeout=600)
    result = embed("Restored", f"Restored to `{snapshot}`.", icon="snap") if not rc else embed("Failed", e or "unknown error", icon="err")
    await msg.edit(embed=result, view=None)


# ---------------------------------------------------------------- admin

@bot.command(name="vps-deploy", help="Open the deploy panel (dropdowns)")
@requires("admin")
async def cmd_vps_deploy(ctx):
    view = DeployView(ctx.author.id)
    await ctx.reply(embed=view.preview(), view=view, mention_author=False)


class PlanModal(discord.ui.Modal, title="Edit plan"):
    def __init__(self, existing=None):
        super().__init__()
        self.original = existing
        base = PLANS.get(existing, {"cpu": 2, "ram": 4, "disk": 40}) if existing else {"cpu": 2, "ram": 4, "disk": 40}
        self.plan_name = discord.ui.TextInput(label="Plan name", max_length=20, default=existing or "")
        self.cpu = discord.ui.TextInput(label="vCPU (1-32)", max_length=2, default=str(base["cpu"]))
        self.ram = discord.ui.TextInput(label="RAM in GB (1-128)", max_length=3, default=str(base["ram"]))
        self.disk = discord.ui.TextInput(label="Disk in GB (5-1000)", max_length=4, default=str(base["disk"]))
        for item in (self.plan_name, self.cpu, self.ram, self.disk):
            self.add_item(item)

    async def on_submit(self, interaction):
        if not has_level(interaction.user.id, "admin"):
            return await interaction.response.send_message(embed=embed("Access denied", "Admins only.", icon="lock"), ephemeral=True)
        name = self.plan_name.value.strip().lower()
        try:
            cpu, ram, disk = int(self.cpu.value), int(self.ram.value), int(self.disk.value)
        except ValueError:
            return await interaction.response.send_message(embed=embed("Invalid numbers", "CPU, RAM and disk must be whole numbers.", icon="err"), ephemeral=True)
        if not (re.match(r"^[a-z][a-z0-9-]{1,19}$", name) and 1 <= cpu <= 32 and 1 <= ram <= 128 and 5 <= disk <= 1000):
            return await interaction.response.send_message(embed=embed("Invalid plan", "Name: 2-20 chars, letters/digits/dashes. CPU 1-32, RAM 1-128 GB, disk 5-1000 GB.", icon="err"), ephemeral=True)
        if self.original and self.original != name:
            PLANS.pop(self.original, None)
        PLANS[name] = {"cpu": cpu, "ram": ram, "disk": disk}
        save_plans()
        await interaction.response.send_message(embed=embed("Plan saved", f"`{name}`: {cpu} vCPU / {ram} GB RAM / {disk} GB disk", icon="ok"), ephemeral=True)


class PlanEditView(discord.ui.View):
    def __init__(self, author_id):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.selected = None
        select = discord.ui.Select(placeholder="Pick a plan to edit", row=0, options=[
            discord.SelectOption(label=k, value=k, description=f"{v['cpu']} vCPU / {v['ram']} GB / {v['disk']} GB")
            for k, v in list(PLANS.items())[:25]])
        select.callback = self.on_pick
        self.add_item(select)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id or not has_level(interaction.user.id, "admin"):
            await interaction.response.send_message(embed=embed("Access denied", "Admins only, and only for the person who opened this.", icon="lock"), ephemeral=True)
            return False
        return True

    async def on_pick(self, interaction):
        self.selected = interaction.data["values"][0]
        await interaction.response.send_modal(PlanModal(self.selected))

    @discord.ui.button(label="New plan", style=discord.ButtonStyle.success, row=1)
    async def new_plan(self, interaction, _):
        await interaction.response.send_modal(PlanModal(None))

    @discord.ui.button(label="Delete selected", style=discord.ButtonStyle.danger, row=1)
    async def delete_plan(self, interaction, _):
        if not self.selected or self.selected not in PLANS:
            return await interaction.response.send_message(embed=embed("Pick a plan first", "Select a plan in the dropdown.", icon="err"), ephemeral=True)
        if len(PLANS) <= 1:
            return await interaction.response.send_message(embed=embed("Keep one plan", "At least one plan must exist.", icon="err"), ephemeral=True)
        name = self.selected
        PLANS.pop(name, None)
        save_plans()
        self.selected = None
        await interaction.response.send_message(embed=embed("Plan deleted", f"`{name}` was removed.", icon="delete"), ephemeral=True)


@bot.command(name="planedit", help="Edit deploy plans with a dropdown, modal, and buttons")
@requires("admin")
async def cmd_planedit(ctx):
    current = "\n".join(f"`{k}`: {v['cpu']} vCPU / {v['ram']} GB / {v['disk']} GB disk" for k, v in PLANS.items())
    await ctx.reply(embed=embed("Plan editor", "Pick a plan to edit it, or create or delete plans with the buttons.",
                                [("Current plans", current or "none", False)], icon="vps"),
                    view=PlanEditView(ctx.author.id), mention_author=False)


@bot.command(name="resize", help="Resize a VPS: resize <vps> <cpu> <ram_gb> [disk_gb]")
@requires("admin")
async def cmd_resize(ctx, vps: str, cpu: int, ram_gb: int, disk_gb: int = 0):
    vid = find_vps(vps)
    if not vid:
        return await reply_err(ctx, "Not found", f"No VPS matches `{vps}`.")
    if not (1 <= cpu <= 32 and 1 <= ram_gb <= 128):
        return await reply_err(ctx, "Invalid size", "CPU must be 1-32 and RAM 1-128 GB.")
    ref = lxc_ref(vid)
    rc, _, e = await lxc("config", "set", ref, "limits.cpu", str(cpu))
    if not rc:
        rc, _, e = await lxc("config", "set", ref, "limits.memory", f"{ram_gb}GiB")
    if not rc and disk_gb:
        rc, _, e = await lxc("config", "device", "set", ref, "root", f"size={disk_gb}GiB")
    if rc:
        return await reply_err(ctx, "Resize failed", e or "unknown error")
    meta = store.data["vps"][vid]
    meta.update(cpu=cpu, ram=ram_gb)
    if disk_gb:
        meta["disk"] = disk_gb
    store.save()
    await ctx.reply(embed=embed("Resized", f"`{meta['name']}` is now {cpu} vCPU / {ram_gb} GB RAM"
                                           f"{f' / {disk_gb} GB disk' if disk_gb else ''}.", icon="ok"),
                    mention_author=False)


@bot.command(name="delete", help="Permanently delete a VPS")
@requires("admin")
async def cmd_delete(ctx, vps: str):
    vid = find_vps(vps)
    if not vid:
        return await reply_err(ctx, "Not found", f"No VPS matches `{vps}`.")
    ok, msg = await ask_confirm(ctx, "Confirm delete",
                                f"Permanently delete `{store.data['vps'][vid]['name']}` ({vid}) and all its data?")
    result = await perform(vid, "delete") if ok else embed("Cancelled", "No changes were made.")
    await msg.edit(embed=result, view=None)


@bot.command(name="transfer", help="Reassign a VPS: transfer <vps> <user>")
@requires("admin")
async def cmd_transfer(ctx, vps: str, member: discord.User):
    vid = find_vps(vps)
    if not vid:
        return await reply_err(ctx, "Not found", f"No VPS matches `{vps}`.")
    store.data["vps"][vid]["owner"] = str(member.id)
    store.save()
    await ctx.reply(embed=embed("Transferred", f"`{store.data['vps'][vid]['name']}` now belongs to <@{member.id}>.", icon="ok"),
                    mention_author=False)


@bot.command(name="all", help="List every VPS on every node")
@requires("admin")
async def cmd_all(ctx):
    live = await live_map()
    rows = [f"`{n}` - {status_of(i).lower()} - {ipv4(i)} - node {node}" for (node, n), i in live.items()]
    await ctx.reply(embed=embed("All instances", "\n".join(rows) or "No instances found.", icon="vps"), mention_author=False)


@bot.command(name="users", help="List users and roles")
@requires("admin")
async def cmd_users(ctx):
    lines = [f"<@{OWNER_ID}> - owner"]
    for uid, role in store.data["roles"].items():
        count = sum(1 for v in store.data["vps"].values() if v["owner"] == uid)
        lines.append(f"<@{uid}> - {role} - {count} VPS")
    await ctx.reply(embed=embed("Users", "\n".join(lines), icon="lock"), mention_author=False)


@bot.command(name="user-add", help="Grant a user access")
@requires("admin")
async def cmd_user_add(ctx, member: discord.User):
    if role_of(member.id):
        return await reply_err(ctx, "Already has a role", f"<@{member.id}> is {role_of(member.id)}.")
    store.data["roles"][str(member.id)] = "user"
    store.save()
    await ctx.reply(embed=embed("User added", f"<@{member.id}> can now use Virtual Manager.", icon="ok"), mention_author=False)


@bot.command(name="user-remove", help="Revoke a user's access")
@requires("admin")
async def cmd_user_remove(ctx, member: discord.User):
    role = store.data["roles"].get(str(member.id))
    if role is None:
        return await reply_err(ctx, "Not registered", f"<@{member.id}> has no role.")
    if role == "admin" and not has_level(ctx.author.id, "owner"):
        return await reply_err(ctx, "Access denied", "Only the owner can remove an admin.")
    store.data["roles"].pop(str(member.id))
    store.save()
    await ctx.reply(embed=embed("User removed", f"<@{member.id}> lost access.", icon="ok"), mention_author=False)


@bot.group(name="node", help="Manage nodes", invoke_without_command=True)
@requires("admin")
async def cmd_node(ctx):
    await ctx.reply(embed=embed("Nodes", f"`{PREFIX}node list`\n`{PREFIX}node add <name> <address> <token>`\n"
                                         f"`{PREFIX}node remove <name>`", icon="host"), mention_author=False)


@cmd_node.command(name="list")
@requires("admin")
async def cmd_node_list(ctx):
    async with ctx.typing():
        fields = []
        for name, meta in store.data["nodes"].items():
            items = await fetch_instances(name)
            tracked = sum(1 for v in store.data["vps"].values() if v["node"] == name)
            if items is None:
                status, running, total = "OFFLINE", 0, 0
            else:
                status = "ONLINE"
                running = sum(1 for i in items if i["status"] == "Running")
                total = len(items)
            lines = [
                f"Address: {meta.get('address') or 'this host'}",
                f"Running: {running}/{total}",
                f"Tracked VPS: {tracked}",
            ]
            if name == "local" and status == "ONLINE":
                lines.append(f"Load: {os.getloadavg()[0]:.2f}")
            fields.append((f"{name} - {status}", "\n".join(lines), True))
    await ctx.reply(embed=embed("Nodes", "", fields, icon="host"), mention_author=False)


@cmd_node.command(name="add")
@requires("admin")
async def cmd_node_add(ctx, name: str, address: str, token: str):
    name = name.lower()
    if not NAME_RE.match(name) or name == "local":
        return await reply_err(ctx, "Invalid name", "Pick a different node name.")
    url = remote_url(address)
    rc, _, e = await lxc("remote", "add", name, url, "--token", token, "--accept-certificate", timeout=60)
    if rc:
        return await reply_err(ctx, "Could not add node", e or "unknown error")
    store.data["nodes"][name] = {"address": url}
    store.save()
    await ctx.reply(embed=embed("Node added", f"`{name}` registered at {url}. Delete your token message now.", icon="ok"),
                    mention_author=False)


@cmd_node.command(name="remove")
@requires("admin")
async def cmd_node_remove(ctx, name: str):
    name = name.lower()
    if name == "local" or name not in store.data["nodes"]:
        return await reply_err(ctx, "Not found", "That node cannot be removed.")
    if any(v["node"] == name for v in store.data["vps"].values()):
        return await reply_err(ctx, "Node in use", "Move or delete its VPS first.")
    await lxc("remote", "remove", name)
    store.data["nodes"].pop(name)
    store.save()
    await ctx.reply(embed=embed("Node removed", f"`{name}` was removed.", icon="ok"), mention_author=False)


@bot.command(name="nodecheck", help="Check whether every node is reachable")
@requires("admin")
async def cmd_nodecheck(ctx):
    async with ctx.typing():
        fields = []
        for name, meta in store.data["nodes"].items():
            items = await fetch_instances(name)
            if items is None:
                fields.append((name, "UNREACHABLE", True))
            else:
                running = sum(1 for i in items if i["status"] == "Running")
                fields.append((name, f"Online: {running}/{len(items)} running", True))
    await ctx.reply(embed=embed("Node check", "", fields, icon="host"), mention_author=False)


# ---------------------------------------------------------------- owner

@bot.command(name="admin-add", help="Promote a user to admin")
@requires("owner")
async def cmd_admin_add(ctx, member: discord.User):
    if member.id == OWNER_ID:
        return await reply_err(ctx, "No change", "The owner already has full access.")
    store.data["roles"][str(member.id)] = "admin"
    store.save()
    await ctx.reply(embed=embed("Admin added", f"<@{member.id}> is now an admin.", icon="lock"), mention_author=False)


@bot.command(name="admin-remove", help="Demote an admin to user")
@requires("owner")
async def cmd_admin_remove(ctx, member: discord.User):
    if store.data["roles"].get(str(member.id)) != "admin":
        return await reply_err(ctx, "Not an admin", f"<@{member.id}> is not an admin.")
    store.data["roles"][str(member.id)] = "user"
    store.save()
    await ctx.reply(embed=embed("Admin removed", f"<@{member.id}> is now a user.", icon="lock"), mention_author=False)


@bot.command(name="emoji-sync", help="Upload every image in the emojis folder as a custom emoji")
@requires("owner")
async def cmd_emoji_sync(ctx):
    guild = ctx.guild
    if guild is None:
        return await reply_err(ctx, "Server only", "Run this inside a server.")
    if not os.path.isdir(EMOJI_DIR):
        return await reply_err(ctx, "Missing folder", f"Create `{EMOJI_DIR}/` and add PNG or GIF files.")
    existing = {e.name: e for e in guild.emojis}
    created, linked, failed = [], [], []
    async with ctx.typing():
        for fn in sorted(os.listdir(EMOJI_DIR)):
            stem, ext = os.path.splitext(fn)
            if ext.lower() not in (".png", ".gif", ".jpg", ".jpeg"):
                continue
            name = re.sub(r"[^A-Za-z0-9_]", "_", stem)[:32]
            if len(name) < 2:
                continue
            if name in existing:
                store.data["emojis"][name] = existing[name].id
                linked.append(name)
                continue
            path = os.path.join(EMOJI_DIR, fn)
            if os.path.getsize(path) > 256 * 1024:
                failed.append(f"{name} (over 256 KB)")
                continue
            try:
                with open(path, "rb") as f:
                    em = await guild.create_custom_emoji(name=name, image=f.read(), reason="Virtual Manager emoji sync")
                store.data["emojis"][name] = em.id
                created.append(name)
            except discord.HTTPException as exc:
                failed.append(f"{name}: {str(exc)[:80]}")
    store.save()
    await ctx.reply(embed=embed("Emoji sync", "", [
        ("Created", ", ".join(created) or "none", False),
        ("Already existed", ", ".join(linked) or "none", False),
        ("Failed", "\n".join(failed) or "none", False),
    ], icon="ok"), mention_author=False)


@bot.command(name="emoji-list", help="Show linked custom emoji")
@requires("owner")
async def cmd_emoji_list(ctx):
    names = sorted(store.data["emojis"])
    await ctx.reply(embed=embed("Custom emoji", "\n".join(f"`{n}` {E(n)}" for n in names) or "None linked yet. Run emoji-sync.", icon="ok"),
                    mention_author=False)


@bot.command(name="export", help="Download the database file")
@requires("owner")
async def cmd_export(ctx):
    store.save()
    await ctx.author.send(embed=embed("Database export", "Keep this private. It contains roles and VPS records."),
                          file=discord.File(DB_PATH))
    await ctx.reply(embed=embed("Sent", "Check your DMs."), mention_author=False)


if __name__ == "__main__":
    bot.run(TOKEN)
