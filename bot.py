"""
Virtual Manager - LXC VPS deployer for Discord.

Roles: owner > admin > user. Anyone without a role is denied.
All commands are slash commands. Embeds have no colour stripe and no emoji
except the optional custom brand emoji set with /vm-brand.
"""

import os
import re
import json
import shutil
import secrets
import asyncio
from datetime import datetime, timezone

import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
GUILD_ID = int(os.environ["GUILD_ID"]) if os.getenv("GUILD_ID") else None
DB_PATH = os.getenv("DB_PATH", "vm_data.json")
DEFAULT_IMAGE = os.getenv("DEFAULT_IMAGE", "ubuntu:24.04")

BRAND_NAME = "virtualmanager"
LEVELS = {"user": 1, "admin": 2, "owner": 3}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,29}$")
SNAP_RE = re.compile(r"^[a-z0-9-]{1,30}$")
SSHX_RE = re.compile(r"https://sshx\.io/s/[^\s\x1b]+")
IMAGES = ["ubuntu:24.04", "ubuntu:22.04", "debian:12", "alpine/3.20", "archlinux"]


# ---------------------------------------------------------------- storage

class Store:
    def __init__(self, path):
        self.path = path
        self.data = {"roles": {}, "vps": {}, "brand_emoji": None}
        if os.path.exists(path):
            with open(path) as f:
                self.data.update(json.load(f))

    def save(self):
        with open(self.path, "w") as f:
            json.dump(self.data, f, indent=2)


store = Store(DB_PATH)


# ---------------------------------------------------------------- shell / lxc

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


async def instance(name):
    rc, out, _ = await lxc("list", name, "--format", "json")
    if rc or not out:
        return None
    for item in json.loads(out):
        if item["name"] == name:
            return item
    return None


async def instances():
    rc, out, _ = await lxc("list", "--format", "json")
    return json.loads(out) if rc == 0 and out else []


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
    return item["status"] if item else "missing"


async def start_sshx(name):
    await lxc("exec", name, "--", "sh", "-c",
              "command -v sshx >/dev/null 2>&1 || curl -sSf https://sshx.io/get | sh",
              timeout=300)
    await lxc("exec", name, "--", "sh", "-c",
              "pkill -x sshx; rm -f /tmp/sshx.log; nohup sshx > /tmp/sshx.log 2>&1 &",
              timeout=30)
    for _ in range(30):
        _, out, _ = await lxc("exec", name, "--", "sh", "-c", "cat /tmp/sshx.log 2>/dev/null", timeout=20)
        match = SSHX_RE.search(out)
        if match:
            return match.group(0)
        await asyncio.sleep(1)
    return None


# ---------------------------------------------------------------- embeds / replies

def brand():
    eid = store.data.get("brand_emoji")
    return f"<:{BRAND_NAME}:{eid}> " if eid else ""


def embed(title, desc="", fields=()):
    e = discord.Embed(
        title=f"{brand()}{title}",
        description=desc or None,
        color=discord.Color.default(),  # default colour = no stripe
    )
    for name, value, inline in fields:
        e.add_field(name=name, value=str(value)[:1024] or "none", inline=inline)
    e.set_footer(text="Virtual Manager")
    e.timestamp = datetime.now(timezone.utc)
    return e


async def send(interaction, e, ephemeral=True, view=None, file=None):
    kw = {"embed": e, "ephemeral": ephemeral}
    if view is not None:
        kw["view"] = view
    if file is not None:
        kw["file"] = file
    if interaction.response.is_done():
        return await interaction.followup.send(**kw)
    return await interaction.response.send_message(**kw)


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


async def confirmed(interaction, title, desc):
    view = Confirm(interaction.user.id)
    await send(interaction, embed(title, desc), view=view)
    await view.wait()
    return view.value is True


# ---------------------------------------------------------------- permissions

def role_of(uid):
    if uid == OWNER_ID:
        return "owner"
    return store.data["roles"].get(str(uid))


def has_level(uid, need):
    role = role_of(uid)
    return role is not None and LEVELS[role] >= LEVELS[need]


def can_manage(uid, name):
    if has_level(uid, "admin"):
        return True
    return store.data["vps"].get(name, {}).get("owner") == str(uid)


def gate(level):
    async def predicate(interaction: discord.Interaction):
        if has_level(interaction.user.id, level):
            return True
        raise app_commands.CheckFailure(level)
    return app_commands.check(predicate)


def guard(interaction, name):
    if name not in store.data["vps"]:
        return embed("Not found", f"`{name}` is not a Virtual Manager VPS.")
    if not can_manage(interaction.user.id, name):
        return embed("Access denied", "You can only manage VPS assigned to you.")
    return None


# ---------------------------------------------------------------- client

intents = discord.Intents.default()


class VirtualManager(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()


client = VirtualManager()
tree = client.tree


@tree.error
async def on_app_error(interaction, error):
    if isinstance(error, app_commands.CheckFailure):
        e = embed("Access denied", "You need a Virtual Manager role to use this. Ask an admin to add you.")
    else:
        e = embed("Error", str(error)[:1000])
    try:
        await send(interaction, e)
    except discord.HTTPException:
        pass


@client.event
async def on_ready():
    print(f"Virtual Manager online as {client.user} ({len(client.tree.get_commands())} commands)")


# ================================================================ USER COMMANDS

@tree.command(name="vm-help", description="Show every Virtual Manager command")
@gate("user")
async def vm_help(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    await send(interaction, embed(
        "Command Index",
        "Commands are grouped by the role needed to run them.",
        [
            ("User", "`vm-help` `vm-whoami` `vm-list` `vm-info` `vm-usage` `vm-ip` `vm-start` `vm-stop` `vm-restart` `vm-exec` `vm-sshx` `vm-sshx-stop` `vm-password` `vm-snapshot` `vm-snapshots` `vm-restore` `vm-host`", False),
            ("Admin", "`vm-deploy` `vm-delete` `vm-limits` `vm-transfer` `vm-all` `vm-images` `vm-users` `vm-user-add` `vm-user-remove`", False),
            ("Owner", "`vm-admin-add` `vm-admin-remove` `vm-brand` `vm-export`", False),
        ],
    ))


@tree.command(name="vm-whoami", description="Show your role and assigned VPS count")
@gate("user")
async def vm_whoami(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    uid = str(interaction.user.id)
    mine = [n for n, v in store.data["vps"].items() if v["owner"] == uid]
    await send(interaction, embed("Identity", "", [
        ("Role", role_of(interaction.user.id).capitalize(), True),
        ("Assigned VPS", len(mine), True),
    ]))


@tree.command(name="vm-list", description="List the VPS you can manage")
@gate("user")
async def vm_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    live = {i["name"]: i for i in await instances()}
    rows = []
    for name in store.data["vps"]:
        if can_manage(interaction.user.id, name):
            item = live.get(name)
            rows.append(f"`{name}` - {status_of(item).lower()} - {ipv4(item)}")
    await send(interaction, embed("VPS List", "\n".join(rows) or "No VPS assigned to you."))


@tree.command(name="vm-info", description="Show details for a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_info(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    meta = store.data["vps"][vps]
    item = await instance(vps)
    await send(interaction, embed(f"VPS {vps}", "", [
        ("Owner", f"<@{meta['owner']}>", True),
        ("Status", status_of(item), True),
        ("IPv4", ipv4(item), True),
        ("Image", meta.get("image"), True),
        ("vCPU", meta.get("cpu"), True),
        ("RAM", f"{meta.get('ram_gb')} GB", True),
        ("Disk", f"{meta.get('disk_gb')} GB", True),
        ("Created", meta.get("created", "unknown")[:19].replace("T", " ") + " UTC", False),
    ]))


@tree.command(name="vm-usage", description="Show live CPU, memory and disk usage for a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_usage(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    item = await instance(vps)
    if not item:
        return await send(interaction, embed("Offline", f"`{vps}` could not be read from LXC."))
    state = item.get("state") or {}
    cpu_ns = (state.get("cpu") or {}).get("usage", 0)
    mem = (state.get("memory") or {}).get("usage", 0) / 1024 / 1024
    disk = ((state.get("disk") or {}).get("root") or {}).get("usage", 0) / 1024 / 1024 / 1024
    await send(interaction, embed(f"Usage {vps}", "", [
        ("Status", status_of(item), True),
        ("CPU time", f"{cpu_ns / 1e9:.1f} s", True),
        ("Memory", f"{mem:.0f} MB", True),
        ("Disk", f"{disk:.2f} GB", True),
    ]))


@tree.command(name="vm-ip", description="Show the IPv4 address of a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_ip(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    await send(interaction, embed("IPv4", f"`{vps}` is at `{ipv4(await instance(vps))}`."))


def lifecycle(cmd, verb, past):
    @tree.command(name=f"vm-{cmd}", description=f"{verb.capitalize()} a VPS you manage")
    @app_commands.describe(vps="VPS name")
    @gate("user")
    async def handler(interaction: discord.Interaction, vps: str):
        await interaction.response.defer(ephemeral=True)
        if err := guard(interaction, vps):
            return await send(interaction, err)
        rc, _, e = await lxc(verb, vps, timeout=300)
        if rc:
            return await send(interaction, embed("Failed", e or "unknown error"))
        item = await instance(vps)
        await send(interaction, embed(f"VPS {past}", f"`{vps}` is now {past}.",
                                      [("Status", status_of(item), True)]))
    return handler


lifecycle("start", "start", "started")
lifecycle("stop", "stop", "stopped")
lifecycle("restart", "restart", "restarted")


@tree.command(name="vm-exec", description="Run a shell command inside a VPS")
@app_commands.describe(vps="VPS name", command="Shell command to run")
@gate("user")
async def vm_exec(interaction: discord.Interaction, vps: str, command: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    rc, out, err = await lxc("exec", vps, "--", "sh", "-c", command, timeout=60)
    output = "\n".join(part for part in (out, err) if part).strip() or "(no output)"
    await send(interaction, embed(f"Exec {vps}", f"```\n{output[-3000:]}\n```", [("Exit code", rc, True)]))


@tree.command(name="vm-sshx", description="Start a shared SSHX web terminal inside a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_sshx(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    link = await start_sshx(vps)
    if not link:
        return await send(interaction, embed("SSHX failed", "The session did not come online in time. Try again."))
    await send(interaction, embed("SSHX session live", "", [
        ("Link", link, False),
        ("Warning", "Anyone with this link gets a root shell. Stop it with vm-sshx-stop when finished.", False),
    ]))


@tree.command(name="vm-sshx-stop", description="Stop the SSHX session inside a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_sshx_stop(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    await lxc("exec", vps, "--", "sh", "-c", "pkill -x sshx || true")
    await send(interaction, embed("SSHX stopped", f"The shared terminal on `{vps}` was closed."))


@tree.command(name="vm-password", description="Generate a new root password for a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_password(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    pw = secrets.token_urlsafe(16)
    rc, _, e = await lxc("exec", vps, "--", "sh", "-c", f"echo 'root:{pw}' | chpasswd")
    if rc:
        return await send(interaction, embed("Failed", e or "unknown error"))
    await send(interaction, embed("Root password reset", "", [
        ("VPS", vps, True),
        ("Password", f"||{pw}||", False),
    ]))


@tree.command(name="vm-snapshot", description="Create a snapshot of a VPS")
@app_commands.describe(vps="VPS name", snapshot="Snapshot name (lowercase, digits, dashes)")
@gate("user")
async def vm_snapshot(interaction: discord.Interaction, vps: str, snapshot: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    if not SNAP_RE.match(snapshot):
        return await send(interaction, embed("Invalid name", "Use lowercase letters, digits and dashes."))
    rc, _, e = await lxc("snapshot", vps, snapshot, timeout=600)
    if rc:
        return await send(interaction, embed("Failed", e or "unknown error"))
    await send(interaction, embed("Snapshot created", f"`{vps}` saved as `{snapshot}`."))


@tree.command(name="vm-snapshots", description="List snapshots of a VPS")
@app_commands.describe(vps="VPS name")
@gate("user")
async def vm_snapshots(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    rc, out, e = await lxc("query", f"/1.0/instances/{vps}/snapshots?recursion=1")
    if rc:
        return await send(interaction, embed("Failed", e or "unknown error"))
    names = [s["name"] for s in json.loads(out or "[]")]
    await send(interaction, embed(f"Snapshots {vps}", "\n".join(f"`{n}`" for n in names) or "No snapshots yet."))


@tree.command(name="vm-restore", description="Restore a VPS from a snapshot")
@app_commands.describe(vps="VPS name", snapshot="Snapshot name")
@gate("user")
async def vm_restore(interaction: discord.Interaction, vps: str, snapshot: str):
    await interaction.response.defer(ephemeral=True)
    if err := guard(interaction, vps):
        return await send(interaction, err)
    if not await confirmed(interaction, "Confirm restore",
                           f"Restore `{vps}` to `{snapshot}`? Current state will be lost."):
        return await send(interaction, embed("Cancelled", "No changes were made."))
    rc, _, e = await lxc("restore", vps, snapshot, timeout=600)
    if rc:
        return await send(interaction, embed("Failed", e or "unknown error"))
    await send(interaction, embed("Restored", f"`{vps}` restored to `{snapshot}`."))


@tree.command(name="vm-host", description="Show host load, memory, disk and instance count")
@gate("user")
async def vm_host(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    du = shutil.disk_usage("/")
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            mem[key] = int(val.split()[0]) // 1024
    load1, load5, load15 = os.getloadavg()
    count = len(await instances())
    await send(interaction, embed("Host Status", "", [
        ("Load (1/5/15)", f"{load1:.2f} / {load5:.2f} / {load15:.2f}", True),
        ("Memory", f"{(mem['MemTotal'] - mem['MemAvailable']) // 1024} / {mem['MemTotal'] // 1024} GB", True),
        ("Disk", f"{du.used // 2**30} / {du.total // 2**30} GB", True),
        ("Instances", count, True),
    ]))


# ================================================================ ADMIN COMMANDS

@tree.command(name="vm-deploy", description="Deploy a new LXC VPS")
@app_commands.describe(
    name="VPS name",
    image="Base image",
    cpu="vCPU count",
    ram_gb="RAM in GB",
    disk_gb="Disk in GB",
    owner="User who receives the VPS (defaults to you)",
)
@app_commands.choices(image=[app_commands.Choice(name=i, value=i) for i in IMAGES])
@gate("admin")
async def vm_deploy(
    interaction: discord.Interaction,
    name: str,
    cpu: app_commands.Range[int, 1, 16] = 2,
    ram_gb: app_commands.Range[int, 1, 64] = 2,
    disk_gb: app_commands.Range[int, 5, 500] = 20,
    image: str = DEFAULT_IMAGE,
    owner: discord.User | None = None,
):
    await interaction.response.defer(ephemeral=True)
    name = name.lower()
    if not NAME_RE.match(name):
        return await send(interaction, embed("Invalid name", "Use 3-30 lowercase letters, digits or dashes, starting with a letter."))
    if await instance(name):
        return await send(interaction, embed("Name taken", f"`{name}` already exists on the host."))
    target = owner.id if owner else interaction.user.id
    rc, _, e = await lxc("launch", image, name,
                         "-c", f"limits.cpu={cpu}",
                         "-c", f"limits.memory={ram_gb}GiB",
                         "-d", f"root,size={disk_gb}GiB", timeout=900)
    if rc:
        return await send(interaction, embed("Deploy failed", e or "unknown error"))
    await asyncio.sleep(5)
    store.data["vps"][name] = {
        "owner": str(target), "image": image, "cpu": cpu,
        "ram_gb": ram_gb, "disk_gb": disk_gb,
        "created": datetime.now(timezone.utc).isoformat(),
        "deployed_by": str(interaction.user.id),
    }
    store.save()
    item = await instance(name)
    await send(interaction, embed("VPS deployed", f"`{name}` is online.", [
        ("Owner", f"<@{target}>", True),
        ("Image", image, True),
        ("vCPU", cpu, True),
        ("RAM", f"{ram_gb} GB", True),
        ("Disk", f"{disk_gb} GB", True),
        ("IPv4", ipv4(item), True),
        ("Status", status_of(item), True),
    ]))


@tree.command(name="vm-delete", description="Permanently delete a VPS")
@app_commands.describe(vps="VPS name")
@gate("admin")
async def vm_delete(interaction: discord.Interaction, vps: str):
    await interaction.response.defer(ephemeral=True)
    if vps not in store.data["vps"] and not await instance(vps):
        return await send(interaction, embed("Not found", f"`{vps}` does not exist."))
    if not await confirmed(interaction, "Confirm delete", f"Permanently delete `{vps}` and all its data?"):
        return await send(interaction, embed("Cancelled", "No changes were made."))
    rc, _, e = await lxc("delete", vps, "--force", timeout=300)
    if rc:
        return await send(interaction, embed("Failed", e or "unknown error"))
    store.data["vps"].pop(vps, None)
    store.save()
    await send(interaction, embed("VPS deleted", f"`{vps}` was removed."))


@tree.command(name="vm-limits", description="Change CPU and RAM limits of a VPS")
@app_commands.describe(vps="VPS name", cpu="vCPU count", ram_gb="RAM in GB")
@gate("admin")
async def vm_limits(interaction: discord.Interaction, vps: str,
                    cpu: app_commands.Range[int, 1, 16], ram_gb: app_commands.Range[int, 1, 64]):
    await interaction.response.defer(ephemeral=True)
    rc1, _, e1 = await lxc("config", "set", vps, "limits.cpu", str(cpu))
    rc2, _, e2 = await lxc("config", "set", vps, "limits.memory", f"{ram_gb}GiB")
    if rc1 or rc2:
        return await send(interaction, embed("Failed", e1 or e2 or "unknown error"))
    if vps in store.data["vps"]:
        store.data["vps"][vps].update(cpu=cpu, ram_gb=ram_gb)
        store.save()
    await send(interaction, embed("Limits updated", f"`{vps}` now has {cpu} vCPU and {ram_gb} GB RAM."))


@tree.command(name="vm-transfer", description="Reassign a VPS to another user")
@app_commands.describe(vps="VPS name", member="New owner")
@gate("admin")
async def vm_transfer(interaction: discord.Interaction, vps: str, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    if vps not in store.data["vps"]:
        return await send(interaction, embed("Not found", f"`{vps}` is not tracked by Virtual Manager."))
    store.data["vps"][vps]["owner"] = str(member.id)
    store.save()
    await send(interaction, embed("Transferred", f"`{vps}` now belongs to <@{member.id}>."))


@tree.command(name="vm-all", description="List every instance on the host")
@gate("admin")
async def vm_all(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    rows = [f"`{i['name']}` - {i['status'].lower()} - {ipv4(i)}" for i in await instances()]
    await send(interaction, embed("All Instances", "\n".join(rows) or "The host has no instances."))


@tree.command(name="vm-images", description="Show the base images you can deploy")
@gate("admin")
async def vm_images(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    await send(interaction, embed("Images", "\n".join(f"`{i}`" for i in IMAGES)))


@tree.command(name="vm-users", description="List users, roles and VPS counts")
@gate("admin")
async def vm_users(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    lines = [f"<@{OWNER_ID}> - owner"]
    for uid, role in store.data["roles"].items():
        count = sum(1 for v in store.data["vps"].values() if v["owner"] == uid)
        lines.append(f"<@{uid}> - {role} - {count} VPS")
    await send(interaction, embed("Users", "\n".join(lines)))


@tree.command(name="vm-user-add", description="Grant a user access to Virtual Manager")
@app_commands.describe(member="User to grant access")
@gate("admin")
async def vm_user_add(interaction: discord.Interaction, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    current = role_of(member.id)
    if current:
        return await send(interaction, embed("Already has a role", f"<@{member.id}> is {current}."))
    store.data["roles"][str(member.id)] = "user"
    store.save()
    await send(interaction, embed("User added", f"<@{member.id}> can now use Virtual Manager."))


@tree.command(name="vm-user-remove", description="Revoke a user's access")
@app_commands.describe(member="User to remove")
@gate("admin")
async def vm_user_remove(interaction: discord.Interaction, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    role = store.data["roles"].get(str(member.id))
    if role is None:
        return await send(interaction, embed("Not registered", f"<@{member.id}> has no Virtual Manager role."))
    if role == "admin" and not has_level(interaction.user.id, "owner"):
        return await send(interaction, embed("Access denied", "Only the owner can remove an admin."))
    store.data["roles"].pop(str(member.id))
    store.save()
    await send(interaction, embed("User removed", f"<@{member.id}> lost access."))


# ================================================================ OWNER COMMANDS

@tree.command(name="vm-admin-add", description="Promote a user to admin")
@app_commands.describe(member="User to promote")
@gate("owner")
async def vm_admin_add(interaction: discord.Interaction, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    if member.id == OWNER_ID:
        return await send(interaction, embed("No change", "The owner already has full access."))
    store.data["roles"][str(member.id)] = "admin"
    store.save()
    await send(interaction, embed("Admin added", f"<@{member.id}> is now an admin."))


@tree.command(name="vm-admin-remove", description="Demote an admin to user")
@app_commands.describe(member="Admin to demote")
@gate("owner")
async def vm_admin_remove(interaction: discord.Interaction, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    if store.data["roles"].get(str(member.id)) != "admin":
        return await send(interaction, embed("Not an admin", f"<@{member.id}> is not an admin."))
    store.data["roles"][str(member.id)] = "user"
    store.save()
    await send(interaction, embed("Admin removed", f"<@{member.id}> is now a user."))


@tree.command(name="vm-brand", description="Create the Virtual Manager custom emoji from an image")
@app_commands.describe(image="PNG or GIF, under 256 KB")
@gate("owner")
async def vm_brand(interaction: discord.Interaction, image: discord.Attachment):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    if guild is None:
        return await send(interaction, embed("Server only", "Run this inside a server."))
    if image.size > 256 * 1024:
        return await send(interaction, embed("Too large", "The emoji image must be under 256 KB."))
    old = store.data.get("brand_emoji")
    if old:
        try:
            await guild.delete_emoji(discord.Object(id=old))
        except discord.HTTPException:
            pass
    try:
        emoji = await guild.create_custom_emoji(
            name=BRAND_NAME, image=await image.read(), reason="Virtual Manager brand")
    except discord.HTTPException as exc:
        return await send(interaction, embed("Failed", str(exc)[:500]))
    store.data["brand_emoji"] = emoji.id
    store.save()
    await send(interaction, embed("Brand set", f"Custom emoji created: {emoji}"))


@tree.command(name="vm-export", description="Download the Virtual Manager database file")
@gate("owner")
async def vm_export(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    store.save()
    await send(interaction, embed("Database export", "Keep this file private. It contains roles and VPS records."),
               file=discord.File(DB_PATH))


if __name__ == "__main__":
    client.run(TOKEN)
