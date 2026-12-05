import asyncio
from datetime import datetime, timezone
import os
import discord
from discord import app_commands
from discord.ext import commands
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import requests
import uvicorn

BUILD_ID = "v2.1-live-portal"

intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # Required to read messages in the discharge channel
bot = commands.Bot(command_prefix="!", intents=intents)

DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
ROBLOX_API_KEY = os.getenv("ROBLOX_API_KEY")
ROBLOX_COOKIE = os.getenv("ROBLOX_COOKIE")  # Needed for kicking via Groups v1 API

# Target Server and Discharge Channel Constants
TARGET_GUILD_ID = 1526053959813566595
DISCHARGE_CHANNEL_ID = 1546762883617001532

# Updated Group Structure: Military Police Corps (33808299) and 14th Brigade (33846212)
COMMAND_IDS = {
    "Military Police Corps": {
        "main_id": "33808299",
        "divisions": {
            "14th Brigade": "33846212",
        },
    }
}

SERVER_CONFIGS = {}


def check_accepter_permission(interaction: discord.Interaction) -> bool:
  config = SERVER_CONFIGS.get(interaction.guild_id, {})
  accepter_role_id = config.get("accepter_role")

  has_permission = interaction.user.guild_permissions.administrator
  if accepter_role_id and not has_permission:
    role = interaction.guild.get_role(accepter_role_id)
    if role and role in interaction.user.roles:
      has_permission = True
  return has_permission


def _extract_resource_id(resource_value: str | None) -> str:
  if not resource_value:
    return ""
  return resource_value.rstrip("/").split("/")[-1]


async def resolve_roblox_user(username: str) -> tuple[int | None, str]:
  """Resolves a Roblox username to a user ID, preferring an exact username match."""
  clean_name = username.strip()
  url = f"https://users.roblox.com/v1/users/search?keyword={clean_name}&limit=10"

  try:
    resp = await asyncio.to_thread(requests.get, url, timeout=10)
    if resp.status_code != 200:
      return None, clean_name
    results = resp.json().get("data", [])
    if not results:
      return None, clean_name

    for item in results:
      if item.get("name", "").lower() == clean_name.lower():
        return int(item["id"]), item.get("name", clean_name)

    first = results[0]
    return int(first["id"]), first.get("name", clean_name)
  except Exception:
    return None, clean_name


async def scan_discharge_records(
    guild: discord.Guild | None,
    username: str,
    discord_member: discord.Member | discord.User | None,
) -> dict:
  """Scans the discharge channel for structured logs matching the user's name or Discord ID."""
  discharge_data = {"count": 0, "recent_log": "No recorded discharges found."}
  if not guild:
    return discharge_data

  channel = guild.get_channel(DISCHARGE_CHANNEL_ID)
  if not channel:
    try:
      channel = await guild.fetch_channel(DISCHARGE_CHANNEL_ID)
    except Exception:
      return discharge_data

  try:
    match_count = 0
    latest_match_text = None

    target_username = username.lower().strip()
    target_discord_id = str(discord_member.id) if discord_member else ""

    async for message in channel.history(limit=250):
      content = message.content
      content_lower = content.lower()

      is_match = False

      if target_discord_id and target_discord_id in content_lower:
        is_match = True
      else:
        for line in content.split("\n"):
          clean_line = (
              line.replace("*", "")
              .replace("`", "")
              .replace("•", "")
              .lower()
              .strip()
          )

          if target_username in clean_line:
            if (
                "name" in clean_line
                or "user" in clean_line
                or target_username == clean_line.replace("name:", "").strip()
            ):
              is_match = True
              break
            elif len(target_username) >= 3 and target_username in clean_line:
              is_match = True
              break

      if is_match:
        match_count += 1
        if not latest_match_text:
          timestamp_str = f"<t:{int(message.created_at.timestamp())}:R>"
          preview_lines = [
              line.strip() for line in content.split("\n") if line.strip()
          ]
          snippet = (
              " | ".join(preview_lines[:2])
              if preview_lines
              else "Discharge log found."
          )
          if len(snippet) > 80:
            snippet = snippet[:77] + "..."
          latest_match_text = (
              f'Most recent ({timestamp_str}): *"{snippet}"*'
              f" ([Jump to Log]({message.jump_url}))"
          )

    discharge_data["count"] = match_count
    if match_count > 0:
      discharge_data["recent_log"] = (
          f"⚠️ **{match_count} Discharge Record(s) Found!**\n{latest_match_text}"
      )
  except Exception as e:
    print(f"Error scanning discharge records: {e}")
    discharge_data["recent_log"] = "Error scanning discharge channel history."

  return discharge_data


async def fetch_security_background_check(
    guild: discord.Guild | None,
    discord_member: discord.Member | discord.User | None,
    username: str,
    roblox_user_id: int,
    group_id: str,
) -> dict:
  """Performs an in-depth security evaluation including discharge history."""
  data = {
      "roblox_display": username,
      "roblox_name": username,
      "account_age_days": 0,
      "badges_earned": 0,
      "aliases": ["No recorded name changes"],
      "current_rank": "Guest / Unranked",
      "total_xp": 0,
  }

  try:
    user_info_url = f"https://users.roblox.com/v1/users/{roblox_user_id}"
    user_resp = await asyncio.to_thread(
        requests.get, user_info_url, timeout=5
    )
    if user_resp.status_code == 200:
      u_json = user_resp.json()
      created_str = u_json.get("created", "")
      data["roblox_display"] = u_json.get("displayName", username)
      data["roblox_name"] = u_json.get("name", username)
      if created_str:
        dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
        data["account_age_days"] = (datetime.now(timezone.utc) - dt).days
  except Exception:
    pass

  try:
    badges_url = (
        f"https://badges.roblox.com/v1/users/{roblox_user_id}/badges?limit=10"
    )
    b_resp = await asyncio.to_thread(requests.get, badges_url, timeout=5)
    if b_resp.status_code == 200:
      data["badges_earned"] = len(b_resp.json().get("data", []))
  except Exception:
    pass

  try:
    aliases_url = (
        f"https://users.roblox.com/v1/users/{roblox_user_id}/username-history"
    )
    a_resp = await asyncio.to_thread(requests.get, aliases_url, timeout=5)
    if a_resp.status_code == 200:
      history = a_resp.json().get("data", [])
      if history:
        data["aliases"] = [h.get("name") for h in history if h.get("name")]
  except Exception:
    pass

  try:
    group_roles_url = (
        f"https://groups.roblox.com/v1/users/{roblox_user_id}/groups/roles"
    )
    g_resp = await asyncio.to_thread(requests.get, group_roles_url, timeout=5)
    if g_resp.status_code == 200:
      for g in g_resp.json().get("data", []):
        if str(g.get("group", {}).get("id")) == str(group_id):
          data["current_rank"] = g.get("role", {}).get("name", "Member")
          break
    else:
      data["current_rank"] = "Unknown"
  except Exception:
    data["current_rank"] = "Unknown"

  discharge_info = await scan_discharge_records(guild, username, discord_member)
  data["discharge_count"] = discharge_info["count"]
  data["discharge_log_summary"] = discharge_info["recent_log"]

  data["discord_user"] = str(discord_member) if discord_member else "Not Linked"
  data["discord_created"] = (
      getattr(discord_member, "created_at", None) or datetime.now(timezone.utc)
  )
  joined_at = getattr(discord_member, "joined_at", None) if discord_member else None
  data["discord_joined"] = joined_at if joined_at else datetime.now(timezone.utc)
  member_roles = getattr(discord_member, "roles", []) if discord_member else []
  data["clearance_roles"] = [
      r.name for r in member_roles if r.name != "@everyone"
  ]

  risk = "GOOD (Low Risk)"
  if data["account_age_days"] < 30:
    risk = "CAUTION (New Account)"
  if data["discharge_count"] > 0:
    risk = f"HIGH RISK ({data['discharge_count']} Previous Discharges)"
  data["risk_status"] = risk

  return data


async def get_target_role_id(group_id: str, rank_name: str) -> str | None:
  headers = {"x-api-key": ROBLOX_API_KEY} if ROBLOX_API_KEY else {}
  roles_url = f"https://apis.roblox.com/cloud/v2/groups/{group_id}/roles"
  roles_resp = await asyncio.to_thread(
      requests.get, roles_url, headers=headers, timeout=10
  )

  if roles_resp.status_code == 200:
    for r in roles_resp.json().get("groupRoles", []):
      if r.get("displayName", "").lower() == rank_name.lower():
        path_parts = r.get("path", "").split("/")
        if path_parts:
          return path_parts[-1]

  v1_roles_url = f"https://groups.roblox.com/v1/groups/{group_id}/roles"
  v1_resp = await asyncio.to_thread(requests.get, v1_roles_url, timeout=10)
  if v1_resp.status_code == 200:
    for r in v1_resp.json().get("roles", []):
      if r.get("name", "").lower() == rank_name.lower():
        return str(r.get("id"))

  return None


def _find_membership_path_sync(
    group_id: str, roblox_user_id: int
) -> tuple[str | None, str | None]:
  headers = {"x-api-key": ROBLOX_API_KEY} if ROBLOX_API_KEY else {}
  member_list_url = (
      f"https://apis.roblox.com/cloud/v2/groups/{group_id}/memberships"
  )
  page_token = None
  target_uid_str = str(roblox_user_id)

  while True:
    params = {"maxPageSize": 100}
    if page_token:
      params["pageToken"] = page_token

    member_resp = requests.get(
        member_list_url, headers=headers, params=params, timeout=10
    )
    if member_resp.status_code != 200:
      return (
          None,
          f"Failed to fetch memberships ({member_resp.status_code}):"
          f" {member_resp.text}",
      )

    payload = member_resp.json()
    for member in payload.get("groupMemberships", []):
      if _extract_resource_id(member.get("user")) == target_uid_str:
        mem_path = member.get("path")
        if mem_path:
          return mem_path.lstrip("/"), None
        mem_id = _extract_resource_id(member.get("name"))
        if mem_id:
          return f"groups/{group_id}/memberships/{mem_id}", None

    page_token = payload.get("nextPageToken")
    if not page_token:
      break

  return None, None


async def apply_group_rank(
    group_id: str, roblox_user_id: int, target_role_id: str
) -> tuple[bool, str]:
  headers = {"x-api-key": ROBLOX_API_KEY} if ROBLOX_API_KEY else {}
  patch_headers = (
      {
          "x-api-key": ROBLOX_API_KEY,
          "Content-Type": "application/json",
      }
      if ROBLOX_API_KEY
      else {"Content-Type": "application/json"}
  )

  target_membership_path, err = await asyncio.to_thread(
      _find_membership_path_sync, group_id, roblox_user_id
  )
  if err:
    return False, err

  if not target_membership_path:
    requests_url = (
        f"https://apis.roblox.com/cloud/v2/groups/{group_id}/join-requests"
    )
    get_reqs = await asyncio.to_thread(
        requests.get, requests_url, headers=headers, timeout=10
    )

    target_request_path = None
    if get_reqs.status_code == 200:
      for req in get_reqs.json().get("groupJoinRequests", []):
        if _extract_resource_id(req.get("user")) == str(roblox_user_id):
          target_request_path = (req.get("path") or "").lstrip("/")
          break

    if not target_request_path:
      return (
          False,
          "User is not in the group and has not sent a manual join request.",
      )

    accept_url = f"https://apis.roblox.com/cloud/v2/{target_request_path}:accept"
    accept_resp = await asyncio.to_thread(
        requests.post, accept_url, headers=patch_headers, json={}, timeout=10
    )
    if accept_resp.status_code != 200:
      return (
          False,
          f"Failed to auto-accept join request: {accept_resp.text}",
      )

    target_membership_path, err = await asyncio.to_thread(
        _find_membership_path_sync, group_id, roblox_user_id
    )
    if err:
      return False, err

  if not target_membership_path:
    return False, "Failed to locate membership resource path."

  update_url = f"https://apis.roblox.com/cloud/v2/{target_membership_path}"
  update_resp = await asyncio.to_thread(
      requests.patch,
      update_url,
      headers=patch_headers,
      json={"role": f"groups/{group_id}/roles/{target_role_id}"},
      timeout=10,
  )

  if update_resp.status_code != 200:
    return False, f"Failed to update rank: {update_resp.text}"

  return True, "Success"


def _kick_from_group_v1_sync(
    group_id: str, roblox_user_id: int
) -> tuple[bool, str]:
  """Kicks a member using Groups v1 API + .ROBLOSECURITY cookie + X-CSRF-TOKEN."""
  if not ROBLOX_COOKIE:
    return (
        False,
        "Missing `ROBLOX_COOKIE` environment variable (Open Cloud v2 does not"
        " support kicking group members).",
    )

  session = requests.Session()
  session.cookies[".ROBLOSECURITY"] = ROBLOX_COOKIE.strip()

  kick_url = (
      f"https://groups.roblox.com/v1/groups/{group_id}/users/{roblox_user_id}"
  )

  resp = session.delete(kick_url, timeout=10)
  if resp.status_code == 403 and "x-csrf-token" in resp.headers:
    session.headers["x-csrf-token"] = resp.headers["x-csrf-token"]
    resp = session.delete(kick_url, timeout=10)

  if resp.status_code == 200:
    return True, "Kicked"

  try:
    err_data = resp.json().get("errors", [{}])[0]
    err_msg = err_data.get("message") or resp.text
  except Exception:
    err_msg = resp.text

  return False, f"Groups API ({resp.status_code}): {err_msg}"


async def kick_from_group(
    group_id: str, roblox_user_id: int
) -> tuple[bool, str]:
  return await asyncio.to_thread(
      _kick_from_group_v1_sync, group_id, roblox_user_id
  )


class HighCommandReviewView(discord.ui.View):

  def __init__(
      self,
      username: str,
      command_name: str,
      division: str,
      main_rank: str,
      division_rank: str,
      company: str,
      notes: str,
      proof_url: str,
      instructor: discord.User,
  ):
    super().__init__(timeout=None)
    self.username = username
    self.command_name = command_name
    self.division = division
    self.main_rank = main_rank
    self.division_rank = division_rank
    self.company = company
    self.notes = notes
    self.proof_url = proof_url
    self.instructor = instructor

  @discord.ui.button(
      label="Approve & Send Request",
      style=discord.ButtonStyle.green,
      custom_id="hc_accept",
  )
  async def approve_request(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    if not check_accepter_permission(interaction):
      await interaction.response.send_message(
          "You do not have the required Group Accepter role or Administrator"
          " permissions to approve requests.",
          ephemeral=True,
      )
      return

    await interaction.response.defer()

    roblox_user_id, _ = await resolve_roblox_user(self.username)
    if not roblox_user_id:
      await interaction.followup.send(
          f"Failed to find Roblox user `{self.username}` via search API.",
          ephemeral=True,
      )
      return

    command_info = COMMAND_IDS.get(self.command_name)
    if not command_info:
      await interaction.followup.send(
          f"Invalid command mapping for `{self.command_name}`.", ephemeral=True
      )
      return

    main_group_id = command_info["main_id"]
    division_id = (
        command_info["divisions"].get(self.division) if self.division else None
    )

    main_role_id = await get_target_role_id(main_group_id, self.main_rank)
    if not main_role_id:
      await interaction.followup.send(
          "⚠️ Could not find exact Roblox role ID for Main Group rank"
          f" `{self.main_rank}`.",
          ephemeral=True,
      )
      return

    success, msg = await apply_group_rank(
        main_group_id, roblox_user_id, main_role_id
    )
    if not success:
      await interaction.followup.send(
          f"Failed to update Main Group rank: `{msg}`", ephemeral=True
      )
      return

    if division_id and self.division_rank and self.division_rank != "None":
      div_role_id = await get_target_role_id(division_id, self.division_rank)
      if div_role_id:
        div_success, div_msg = await apply_group_rank(
            division_id, roblox_user_id, div_role_id
        )
        if not div_success:
          await interaction.followup.send(
              "⚠️ Main group rank updated, but failed to update Division rank:"
              f" `{div_msg}`",
              ephemeral=True,
          )
          return

    for child in self.children:
      child.disabled = True

    try:
      await interaction.edit_original_response(view=self)
    except Exception:
      pass

    div_display = (
        f" | Division: {self.division} - {self.division_rank}"
        if self.division and self.division_rank
        else ""
    )
    success_text = (
        f"Successfully approved and admitted **{self.username}** into"
        f" **{self.command_name}** (Main Rank: {self.main_rank}{div_display})"
        f" by {interaction.user.mention}!"
    )
    await interaction.followup.send(success_text, ephemeral=False)

    config = SERVER_CONFIGS.get(interaction.guild_id, {})
    acceptor_log_id = config.get("acceptor_log_channel")
    if acceptor_log_id:
      log_channel = interaction.guild.get_channel(acceptor_log_id)
      if log_channel:
        log_embed = discord.Embed(
            title="📋 Group Acceptance Audit Log (Approved)",
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc),
        )
        log_embed.add_field(
            name="Accepter", value=interaction.user.mention, inline=True
        )
        log_embed.add_field(name="Target User", value=self.username, inline=True)
        log_embed.add_field(
            name="Command", value=self.command_name, inline=True
        )
        log_embed.add_field(name="Main Rank", value=self.main_rank, inline=True)
        log_embed.add_field(
            name="Division & Rank",
            value=(
                f"{self.division} ({self.division_rank})"
                if self.division
                else "None"
            ),
            inline=True,
        )
        await log_channel.send(embed=log_embed)

  @discord.ui.button(
      label="Deny Request", style=discord.ButtonStyle.red, custom_id="hc_deny"
  )
  async def deny_request(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    if not check_accepter_permission(interaction):
      await interaction.response.send_message(
          "You do not have permission to manage requests.", ephemeral=True
      )
      return

    await interaction.response.defer()

    for child in self.children:
      child.disabled = True

    try:
      await interaction.edit_original_response(view=self)
    except Exception:
      pass

    await interaction.followup.send(
        f"Tryout log request for **{self.username}** was denied by"
        f" {interaction.user.mention}.",
        ephemeral=False,
    )


async def main_rank_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
  command_val = getattr(interaction.namespace, "command", None)
  if not command_val or command_val not in COMMAND_IDS:
    return []

  group_id = COMMAND_IDS[command_val]["main_id"]
  headers = {"x-api-key": ROBLOX_API_KEY} if ROBLOX_API_KEY else {}

  try:
    url = f"https://apis.roblox.com/cloud/v2/groups/{group_id}/roles"
    resp = await asyncio.to_thread(
        requests.get, url, headers=headers, timeout=5
    )
    if resp.status_code == 200:
      roles = resp.json().get("groupRoles", [])
      choices = []
      for role in roles:
        name = role.get("displayName") or role.get("name")
        if name and current.lower() in name.lower():
          choices.append(app_commands.Choice(name=name, value=name))
      if choices:
        return choices[:25]
  except Exception:
    pass
  return []


async def division_rank_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
  command_val = getattr(interaction.namespace, "command", None)
  division_val = getattr(interaction.namespace, "division", None)

  if not command_val or not division_val or command_val not in COMMAND_IDS:
    return []

  divisions = COMMAND_IDS[command_val]["divisions"]
  if division_val not in divisions:
    return []

  group_id = divisions[division_val]
  headers = {"x-api-key": ROBLOX_API_KEY} if ROBLOX_API_KEY else {}

  try:
    url = f"https://apis.roblox.com/cloud/v2/groups/{group_id}/roles"
    resp = await asyncio.to_thread(
        requests.get, url, headers=headers, timeout=5
    )
    if resp.status_code == 200:
      roles = resp.json().get("groupRoles", [])
      choices = []
      for role in roles:
        name = role.get("displayName") or role.get("name")
        if name and current.lower() in name.lower():
          choices.append(app_commands.Choice(name=name, value=name))
      if choices:
        return choices[:25]
  except Exception:
    pass
  return []


@bot.tree.command(
    name="setup-requester-role", description="Set role allowed to request"
)
@app_commands.default_permissions(administrator=True)
async def setup_requester_role(
    interaction: discord.Interaction, role: discord.Role
):
  if interaction.guild_id not in SERVER_CONFIGS:
    SERVER_CONFIGS[interaction.guild_id] = {}
  SERVER_CONFIGS[interaction.guild_id]["requester_role"] = role.id
  await interaction.response.send_message(
      f"Requester role set to {role.mention}", ephemeral=True
  )


@bot.tree.command(
    name="setup-accepter-role", description="Set role allowed to accept/deny"
)
@app_commands.default_permissions(administrator=True)
async def setup_accepter_role(
    interaction: discord.Interaction, role: discord.Role
):
  if interaction.guild_id not in SERVER_CONFIGS:
    SERVER_CONFIGS[interaction.guild_id] = {}
  SERVER_CONFIGS[interaction.guild_id]["accepter_role"] = role.id
  await interaction.response.send_message(
      f"Accepter role set to {role.mention}", ephemeral=True
  )


@bot.tree.command(
    name="setup-request-channel", description="Set review embed channel"
)
@app_commands.default_permissions(administrator=True)
async def setup_request_channel(
    interaction: discord.Interaction, channel: discord.TextChannel
):
  if interaction.guild_id not in SERVER_CONFIGS:
    SERVER_CONFIGS[interaction.guild_id] = {}
  SERVER_CONFIGS[interaction.guild_id]["request_channel"] = channel.id
  await interaction.response.send_message(
      f"Review channel set to {channel.mention}", ephemeral=True
  )


@bot.tree.command(
    name="setup-grouprequest-channel",
    description="Set main request submission channel",
)
@app_commands.default_permissions(administrator=True)
async def setup_grouprequest_channel(
    interaction: discord.Interaction, channel: discord.TextChannel
):
  if interaction.guild_id not in SERVER_CONFIGS:
    SERVER_CONFIGS[interaction.guild_id] = {}
  SERVER_CONFIGS[interaction.guild_id]["grouprequest_channel"] = channel.id
  await interaction.response.send_message(
      f"Group request channel set to {channel.mention}", ephemeral=True
  )


@bot.tree.command(
    name="setup-grouprequestlogs-channel",
    description="Set instructor request logs channel",
)
@app_commands.default_permissions(administrator=True)
async def setup_grouprequestlogs_channel(
    interaction: discord.Interaction, channel: discord.TextChannel
):
  if interaction.guild_id not in SERVER_CONFIGS:
    SERVER_CONFIGS[interaction.guild_id] = {}
  SERVER_CONFIGS[interaction.guild_id]["grouprequestlogs_channel"] = channel.id
  await interaction.response.send_message(
      f"Request logs channel set to {channel.mention}", ephemeral=True
  )


@bot.tree.command(
    name="setup-acceptor-log-channel",
    description="Set acceptance logs channel",
)
@app_commands.default_permissions(administrator=True)
async def setup_acceptor_log_channel(
    interaction: discord.Interaction, channel: discord.TextChannel
):
  if interaction.guild_id not in SERVER_CONFIGS:
    SERVER_CONFIGS[interaction.guild_id] = {}
  SERVER_CONFIGS[interaction.guild_id]["acceptor_log_channel"] = channel.id
  await interaction.response.send_message(
      f"Acceptance log channel set to {channel.mention}", ephemeral=True
  )


@bot.tree.command(
    name="grouprequest",
    description="Submit a tryout completion log for review.",
)
@app_commands.choices(
    command=[
        app_commands.Choice(
            name="Military Police Corps", value="Military Police Corps"
        ),
    ],
    division=[
        app_commands.Choice(name="14th Brigade", value="14th Brigade"),
    ],
)
@app_commands.autocomplete(
    main_rank=main_rank_autocomplete,
    division_rank=division_rank_autocomplete,
)
async def grouprequest(
    interaction: discord.Interaction,
    username: str,
    discord_id: str,
    command: app_commands.Choice[str],
    main_rank: str,
    company: str,
    notes: str,
    proof: discord.Attachment,
    division: app_commands.Choice[str] = None,
    division_rank: str = "None",
):
  config = SERVER_CONFIGS.get(interaction.guild_id, {})
  grouprequest_channel_id = config.get("grouprequest_channel")

  if (
      grouprequest_channel_id
      and interaction.channel_id != grouprequest_channel_id
  ):
    target_channel = interaction.guild.get_channel(grouprequest_channel_id)
    channel_mention = (
        target_channel.mention if target_channel else "the designated channel"
    )
    await interaction.response.send_message(
        f"❌ You can only use the `/grouprequest` command inside {channel_mention}!",
        ephemeral=True,
    )
    return

  requester_role_id = config.get("requester_role")
  can_submit = interaction.user.guild_permissions.administrator
  if requester_role_id and not can_submit:
    role = interaction.guild.get_role(requester_role_id)
    if role and role in interaction.user.roles:
      can_submit = True

  if not can_submit:
    await interaction.response.send_message(
        "You do not have the required Group Requester role to submit tryout"
        " logs.",
        ephemeral=True,
    )
    return

  await interaction.response.defer(ephemeral=True)

  try:
    discord_id_int = int(discord_id.strip())
    discord_member = interaction.guild.get_member(discord_id_int)
    if not discord_member:
      discord_member = await bot.fetch_user(discord_id_int)
  except ValueError:
    discord_member = None

  if not discord_member:
    await interaction.followup.send(
        f"❌ Could not find a Discord user with ID `{discord_id}`. Please check"
        " the ID and try again.",
        ephemeral=True,
    )
    return

  roblox_user_id, resolved_name = await resolve_roblox_user(username)
  if not roblox_user_id:
    await interaction.followup.send(
        f"Failed to find Roblox user `{username}` via search API for security"
        " check.",
        ephemeral=True,
    )
    return

  group_id = COMMAND_IDS[command.name]["main_id"]

  bg = await fetch_security_background_check(
      interaction.guild, discord_member, resolved_name, roblox_user_id, group_id
  )

  created_years = round(bg["account_age_days"] / 365.25, 1)
  roles_str = (
      ", ".join([f"@{r}" for r in bg["clearance_roles"][:8]])
      if bg["clearance_roles"]
      else "@None"
  )
  aliases_formatted = (
      ", ".join(bg["aliases"]) if bg["aliases"] else "No recorded name changes"
  )
  server_join_unix = (
      int(bg["discord_joined"].timestamp())
      if bg["discord_joined"]
      else int(datetime.now(timezone.utc).timestamp())
  )
  discord_created_unix = (
      int(bg["discord_created"].timestamp())
      if bg["discord_created"]
      else int(datetime.now(timezone.utc).timestamp())
  )

  division_name_display = division.name if division else "None"
  security_text = (
      f"**Tryout Proof / Group Acceptance Review**\n"
      f"A new tryout result has been submitted for High Command review.\n\n"
      f"• **Attendee Username:** {resolved_name}\n"
      f"• **Command:** {command.name}\n"
      f"• **Division:** {division_name_display}\n"
      f"• **Main Group Rank:** {main_rank}\n"
      f"• **Division Group Rank:** {division_rank}\n"
      f"• **Company:** {company}\n"
      f"• **Notes / Result:** {notes}\n"
      f"• **Requested By:** {interaction.user.mention}\n\n"
      f"---------------------------------------------------\n\n"
      f"**BACKGROUND CHECK: {resolved_name} Security Evaluation**\n"
      f"**Status: {bg['risk_status']}**\n\n"
      f"**Discharge Records**\n"
      f"• Total Discharges Found: {bg['discharge_count']}\n"
      f"• {bg['discharge_log_summary']}\n\n"
      f"**Roblox Identity**\n"
      f"• Profile: [{resolved_name}](https://www.roblox.com/users/{roblox_user_id}/profile)\n"
      f"• ID: `{roblox_user_id}`\n"
      f"• Account Age: ~{created_years} years ({bg['account_age_days']} days)\n"
      f"• Badges Earned: {bg['badges_earned']}\n\n"
      f"**Group Status**\n"
      f"• Current Rank: {bg['current_rank']}\n"
      f"• Total Recorded XP: {bg['total_xp']} XP\n\n"
      f"**Discord Identity**\n"
      f"• User: {discord_member.mention}\n"
      f"• Account Created: <t:{discord_created_unix}:R>\n"
      f"• Server Join: <t:{server_join_unix}:R>\n\n"
      f"**Clearance & Roles**\n"
      f"{roles_str}\n\n"
      f"**Alias History**\n"
      f"{aliases_formatted}"
  )

  review_embed = discord.Embed(
      title="Tryout Proof / Group Acceptance Review",
      description=security_text,
      color=(
          discord.Color.dark_red()
          if bg["discharge_count"] == 0
          else discord.Color.red()
      ),
      timestamp=datetime.now(timezone.utc),
  )
  review_embed.set_image(url=proof.url)
  review_embed.set_footer(text="Waiting for High Command Approval...")

  view = HighCommandReviewView(
      username=resolved_name,
      command_name=command.name,
      division=division.name if division else None,
      main_rank=main_rank,
      division_rank=division_rank,
      company=company,
      notes=notes,
      proof_url=proof.url,
      instructor=interaction.user,
  )

  request_channel_id = config.get("request_channel")
  dest_channel = (
      interaction.guild.get_channel(request_channel_id)
      if request_channel_id
      else interaction.channel
  )
  await dest_channel.send(embed=review_embed, view=view)

  grouprequestlogs_id = config.get("grouprequestlogs_channel")
  if grouprequestlogs_id:
    logs_channel = interaction.guild.get_channel(grouprequestlogs_id)
    if logs_channel:
      logs_embed = discord.Embed(
          title="📋 Group Request History Log",
          color=discord.Color.gold(),
          timestamp=datetime.now(timezone.utc),
      )
      logs_embed.add_field(
          name="Instructor / Staff", value=interaction.user.mention, inline=True
      )
      logs_embed.add_field(
          name="Attendee Discord", value=discord_member.mention, inline=True
      )
      logs_embed.add_field(
          name="Attendee Roblox", value=resolved_name, inline=True
      )
      logs_embed.add_field(
          name="Command", value=command.name, inline=True
      )
      logs_embed.add_field(
          name="Division",
          value=division.name if division else "None",
          inline=True,
      )
      logs_embed.add_field(name="Main Rank", value=main_rank, inline=True)
      logs_embed.add_field(
          name="Division Rank", value=division_rank, inline=True
      )
      logs_embed.add_field(name="Company", value=company, inline=True)
      logs_embed.add_field(
          name="Submitted At",
          value=f"<t:{int(datetime.now(timezone.utc).timestamp())}:F>",
          inline=False,
      )
      await logs_channel.send(embed=logs_embed)

  await interaction.followup.send(
      f"Your tryout request log with full security evaluation (including"
      f" discharge scan) for {discord_member.mention} has been successfully"
      f" published to {dest_channel.mention} for review!",
      ephemeral=True,
  )


@bot.tree.command(
    name="groupcheck",
    description="Run a background, group rank, and discharge check on a user.",
)
@app_commands.describe(
    username="Roblox Username",
    discordid="Discord User ID",
    command="Command",
    division="Division",
)
@app_commands.choices(
    command=[
        app_commands.Choice(
            name="Military Police Corps", value="Military Police Corps"
        ),
    ],
    division=[
        app_commands.Choice(name="14th Brigade", value="14th Brigade"),
    ],
)
async def groupcheck(
    interaction: discord.Interaction,
    username: str,
    discordid: str,
    command: app_commands.Choice[str],
    division: app_commands.Choice[str] = None,
):
  config = SERVER_CONFIGS.get(interaction.guild_id, {})
  requester_role_id = config.get("requester_role")
  can_check = check_accepter_permission(interaction)
  if requester_role_id and not can_check:
    role = interaction.guild.get_role(requester_role_id)
    if role and role in interaction.user.roles:
      can_check = True

  if not can_check:
    await interaction.response.send_message(
        "❌ You do not have permission to run `/groupcheck`.",
        ephemeral=True,
    )
    return

  await interaction.response.defer(ephemeral=False)

  try:
    discord_id_int = int(discordid.strip())
    discord_member = interaction.guild.get_member(discord_id_int)
    if not discord_member:
      discord_member = await bot.fetch_user(discord_id_int)
  except ValueError:
    discord_member = None

  if not discord_member:
    await interaction.followup.send(
        f"❌ Could not find a Discord user with ID `{discordid}`. Please check"
        " the ID and try again.",
        ephemeral=True,
    )
    return

  roblox_user_id, resolved_name = await resolve_roblox_user(username)
  if not roblox_user_id:
    await interaction.followup.send(
        f"❌ Failed to find Roblox user `{username}` via search API.",
        ephemeral=True,
    )
    return

  command_info = COMMAND_IDS[command.name]
  main_group_id = command_info["main_id"]

  bg = await fetch_security_background_check(
      interaction.guild,
      discord_member,
      resolved_name,
      roblox_user_id,
      main_group_id,
  )

  division_rank_display = "Not Checked"
  if division:
    div_group_id = command_info["divisions"].get(division.name)
    division_rank_display = "Guest / Not in Division"
    if div_group_id:
      try:
        group_roles_url = (
            f"https://groups.roblox.com/v1/users/{roblox_user_id}/groups/roles"
        )
        g_resp = await asyncio.to_thread(
            requests.get, group_roles_url, timeout=5
        )
        if g_resp.status_code == 200:
          for g in g_resp.json().get("data", []):
            if str(g.get("group", {}).get("id")) == str(div_group_id):
              division_rank_display = g.get("role", {}).get("name", "Member")
              break
      except Exception:
        division_rank_display = "Unknown"

  created_years = round(bg["account_age_days"] / 365.25, 1)
  roles_str = (
      ", ".join([f"@{r}" for r in bg["clearance_roles"][:8]])
      if bg.get("clearance_roles")
      else "@None"
  )
  aliases_formatted = (
      ", ".join(bg["aliases"]) if bg["aliases"] else "No recorded name changes"
  )
  discord_created_unix = int(bg["discord_created"].timestamp())
  server_join_unix = int(bg["discord_joined"].timestamp())

  embed_color = (
      discord.Color.red()
      if bg["discharge_count"] > 0
      else (
          discord.Color.orange()
          if bg["account_age_days"] < 30
          else discord.Color.green()
      )
  )

  embed = discord.Embed(
      title=f"🔎 Group & Security Check: {resolved_name}",
      description=f"**Status:** `{bg['risk_status']}`",
      color=embed_color,
      timestamp=datetime.now(timezone.utc),
  )
  embed.set_thumbnail(
      url=f"https://www.roblox.com/headshot-thumbnail/image?userId={roblox_user_id}&width=420&height=420&format=png"
  )
  embed.add_field(
      name="Roblox Identity",
      value=(
          f"• **Profile:** [{resolved_name}](https://www.roblox.com/users/{roblox_user_id}/profile)\n"
          f"• **User ID:** `{roblox_user_id}`\n"
          f"• **Account Age:** ~{created_years} yrs ({bg['account_age_days']} days)\n"
          f"• **Badges (Sample):** {bg['badges_earned']}"
      ),
      inline=False,
  )
  embed.add_field(
      name="Group & Division Status",
      value=(
          f"• **Command ({command.name}):** `{bg['current_rank']}`\n"
          + (
              f"• **Division ({division.name}):** `{division_rank_display}`\n"
              if division
              else ""
          )
      ),
      inline=False,
  )
  embed.add_field(
      name="Discharge Records",
      value=(
          f"• **Total Found:** {bg['discharge_count']}\n"
          f"• {bg['discharge_log_summary']}"
      ),
      inline=False,
  )
  embed.add_field(
      name="Discord Identity",
      value=(
          f"• **User:** {discord_member.mention} (`{discord_member.id}`)\n"
          f"• **Account Created:** <t:{discord_created_unix}:R>\n"
          f"• **Server Joined:** <t:{server_join_unix}:R>\n"
          f"• **Roles:** {roles_str}"
      ),
      inline=False,
  )
  embed.add_field(
      name="Alias History",
      value=aliases_formatted[:1024],
      inline=False,
  )
  embed.set_footer(text=f"Requested by {interaction.user}")

  await interaction.followup.send(embed=embed)


@bot.tree.command(
    name="changerank",
    description="Directly change a member's rank in a group/division.",
)
@app_commands.choices(
    command=[
        app_commands.Choice(
            name="Military Police Corps", value="Military Police Corps"
        ),
    ],
    division=[
        app_commands.Choice(name="14th Brigade", value="14th Brigade"),
    ],
)
@app_commands.autocomplete(
    main_rank=main_rank_autocomplete,
    division_rank=division_rank_autocomplete,
)
async def changerank(
    interaction: discord.Interaction,
    username: str,
    command: app_commands.Choice[str],
    main_rank: str,
    division: app_commands.Choice[str] = None,
    division_rank: str = "None",
):
  if not check_accepter_permission(interaction):
    await interaction.response.send_message(
        "❌ You do not have permission to change group ranks.", ephemeral=True
    )
    return

  await interaction.response.defer(ephemeral=True)

  roblox_user_id, resolved_name = await resolve_roblox_user(username)
  if not roblox_user_id:
    await interaction.followup.send(
        f"Failed to find Roblox user `{username}` via search API.",
        ephemeral=True,
    )
    return

  command_info = COMMAND_IDS.get(command.name)
  if not command_info:
    await interaction.followup.send(
        f"Invalid command mapping for `{command.name}`.", ephemeral=True
    )
    return

  main_group_id = command_info["main_id"]
  division_id = (
      command_info["divisions"].get(division.name) if division else None
  )

  main_role_id = await get_target_role_id(main_group_id, main_rank)
  if not main_role_id:
    await interaction.followup.send(
        "⚠️ Could not find exact Roblox role ID for Main Group rank"
        f" `{main_rank}`.",
        ephemeral=True,
    )
    return

  success, msg = await apply_group_rank(
      main_group_id, roblox_user_id, main_role_id
  )
  if not success:
    await interaction.followup.send(
        f"Failed to update Main Group rank: `{msg}`", ephemeral=True
    )
    return

  if division_id and division_rank and division_rank != "None":
    div_role_id = await get_target_role_id(division_id, division_rank)
    if div_role_id:
      div_success, div_msg = await apply_group_rank(
          division_id, roblox_user_id, div_role_id
      )
      if not div_success:
        await interaction.followup.send(
            "⚠️ Main group rank updated, but failed to update Division rank:"
            f" `{div_msg}`",
            ephemeral=True,
        )
        return

  div_display = (
      f" | Division: {division.name} ({division_rank})" if division else ""
  )
  await interaction.followup.send(
      f"Successfully updated **{resolved_name}'s** rank to Main:"
      f" **{main_rank}**{div_display}!",
      ephemeral=True,
  )


@bot.tree.command(
    name="kickgroup",
    description="Kick a Roblox user from a group and/or division.",
)
@app_commands.choices(
    command=[
        app_commands.Choice(
            name="Military Police Corps", value="Military Police Corps"
        ),
    ],
    division=[
        app_commands.Choice(name="14th Brigade", value="14th Brigade"),
    ],
)
async def kickgroup(
    interaction: discord.Interaction,
    username: str,
    command: app_commands.Choice[str],
    reason: str = "No reason provided",
    division: app_commands.Choice[str] = None,
    kick_main_group: bool = True,
):
  if not check_accepter_permission(interaction):
    await interaction.response.send_message(
        "❌ You do not have permission to kick users from Roblox groups.",
        ephemeral=True,
    )
    return

  await interaction.response.defer(ephemeral=True)

  roblox_user_id, resolved_name = await resolve_roblox_user(username)
  if not roblox_user_id:
    await interaction.followup.send(
        f"❌ Failed to find Roblox user `{username}`.", ephemeral=True
    )
    return

  command_info = COMMAND_IDS.get(command.name)
  if not command_info:
    await interaction.followup.send(
        f"❌ Invalid command mapping for `{command.name}`.", ephemeral=True
    )
    return

  results = []

  if kick_main_group:
    main_group_id = command_info["main_id"]
    ok, msg = await kick_from_group(main_group_id, roblox_user_id)
    results.append(
        f"Main Group (`{main_group_id}`): {'✅ Kicked' if ok else f'❌ {msg}'}"
    )

  if division:
    div_group_id = command_info["divisions"].get(division.name)
    if div_group_id:
      ok, msg = await kick_from_group(div_group_id, roblox_user_id)
      results.append(
          f"{division.name} (`{div_group_id}`):"
          f" {'✅ Kicked' if ok else f'❌ {msg}'}"
      )

  if not results:
    await interaction.followup.send(
        "⚠️ Nothing to kick — enable `kick_main_group` or pick a `division`.",
        ephemeral=True,
    )
    return

  summary = "\n".join(results)
  report_text = (
      f"**Kick Report for `{resolved_name}` (`{roblox_user_id}`)**\n"
      f"**Reason:** {reason}\n"
      f"**By:** {interaction.user.mention}\n\n{summary}"
  )
  await interaction.followup.send(report_text, ephemeral=False)

  config = SERVER_CONFIGS.get(interaction.guild_id, {})
  acceptor_log_id = config.get("acceptor_log_channel")
  if acceptor_log_id:
    log_channel = interaction.guild.get_channel(acceptor_log_id)
    if log_channel:
      log_embed = discord.Embed(
          title="🚫 Roblox Group Kick Audit Log",
          color=discord.Color.red(),
          timestamp=datetime.now(timezone.utc),
      )
      log_embed.add_field(
          name="Staff", value=interaction.user.mention, inline=True
      )
      log_embed.add_field(
          name="Target",
          value=f"{resolved_name} (`{roblox_user_id}`)",
          inline=True,
      )
      log_embed.add_field(name="Command", value=command.name, inline=True)
      log_embed.add_field(name="Reason", value=reason, inline=False)
      log_embed.add_field(name="Results", value=summary, inline=False)
      await log_channel.send(embed=log_embed)


@bot.event
async def on_ready():
  print(f"Logged in as {bot.user} (ID: {bot.user.id})")
  try:
    synced = await bot.tree.sync()
    print(f"Synced {len(synced)} command(s).")
  except Exception as e:
    print(f"Failed to sync commands: {e}")


# --- FastAPI Web Server & Dashboard ---
app = FastAPI(title="MPC Command & Group Portal")


class WebCheckPayload(BaseModel):
  username: str
  discord_id: str | None = None
  command: str = "Military Police Corps"


class WebRankPayload(BaseModel):
  username: str
  command: str = "Military Police Corps"
  main_rank: str
  division: str | None = None
  division_rank: str | None = None


class WebKickPayload(BaseModel):
  username: str
  command: str = "Military Police Corps"
  division: str | None = None
  kick_main_group: bool = True
  reason: str = "Removed via Web Portal"


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>MPC Command &amp; Group Portal</title>
  <style>
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b0f19;
      color: #f8fafc;
      margin: 0;
      padding: 18px;
    }
    .wrap { max-width: 860px; margin: 0 auto; }
    .topbar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      background: linear-gradient(135deg, #172033, #111827);
      border: 1px solid #293548;
      border-radius: 12px;
      padding: 16px 18px;
      margin-bottom: 16px;
    }
    .pill {
      display: inline-block;
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      background: #1e293b;
      color: #93c5fd;
      border: 1px solid #334155;
    }
    .pill.ok { background: #064e3b; color: #6ee7b7; border-color: #059669; }
    .pill.warn { background: #78350f; color: #fcd34d; border-color: #d97706; }
    .pill.bad { background: #7f1d1d; color: #fca5a5; border-color: #dc2626; }
    .grid { display: grid; grid-template-columns: 1fr; gap: 16px; }
    @media (min-width: 720px) { .grid.two { grid-template-columns: 1fr 1fr; } }
    .card {
      background: #131a29;
      border: 1px solid #243044;
      border-radius: 12px;
      padding: 18px;
    }
    h1 { margin: 0 0 4px; font-size: 22px; }
    h2 { margin: 0 0 12px; font-size: 17px; color: #e2e8f0; }
    .sub { color: #94a3b8; font-size: 13px; margin: 0; }
    label { display: block; margin-top: 10px; font-size: 13px; color: #cbd5e1; font-weight: 600; }
    input, select {
      width: 100%;
      padding: 10px 12px;
      margin-top: 5px;
      border-radius: 8px;
      border: 1px solid #334155;
      background: #0b0f19;
      color: #fff;
      font-size: 14px;
    }
    button {
      margin-top: 14px;
      width: 100%;
      padding: 11px 16px;
      border: none;
      border-radius: 8px;
      background: #2563eb;
      color: #fff;
      font-weight: 700;
      font-size: 14px;
      cursor: pointer;
    }
    button:hover { background: #1d4ed8; }
    button.danger { background: #dc2626; }
    button.danger:hover { background: #b91c1c; }
    .result-box {
      margin-top: 10px;
      background: #0b0f19;
      border: 1px solid #243044;
      border-radius: 10px;
      padding: 14px;
    }
    .profile-row { display: flex; gap: 14px; align-items: center; margin-bottom: 12px; }
    .avatar {
      width: 68px;
      height: 68px;
      border-radius: 10px;
      border: 1px solid #334155;
      object-fit: cover;
      background: #1e293b;
    }
    .kv { font-size: 13px; line-height: 1.6; color: #e2e8f0; }
    pre {
      margin: 10px 0 0;
      background: #090c14;
      padding: 10px;
      border-radius: 8px;
      font-size: 12px;
      color: #94a3b8;
      overflow-x: auto;
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div>
        <h1>Military Police Corps — Command Portal</h1>
        <p class="sub">Live Roblox &amp; Discord Operations • Build: <strong>v2.1-live-portal</strong></p>
      </div>
      <div>
        <span id="bot-badge" class="pill">Checking Bot...</span>
      </div>
    </div>

    <div class="card" style="margin-bottom:16px;">
      <h2>1. Live Background &amp; Discharge Check</h2>
      <form id="check-form">
        <div class="grid two">
          <div>
            <label>Roblox Username <input name="username" placeholder="Enter Roblox username" required /></label>
          </div>
          <div>
            <label>Discord User ID (optional) <input name="discord_id" placeholder="e.g. 123456789012345678" /></label>
          </div>
        </div>
        <button type="submit">Run Background Check</button>
      </form>
      <div id="check-report" class="result-box" style="display:none;"></div>
    </div>

    <div class="grid two">
      <div class="card">
        <h2>2. Change Group Rank</h2>
        <form id="rank-form">
          <label>Roblox Username <input name="username" required /></label>
          <label>Main Group Rank <input name="main_rank" placeholder="Exact Roblox rank name" required /></label>
          <label>Division
            <select name="division">
              <option value="">None</option>
              <option value="14th Brigade">14th Brigade</option>
            </select>
          </label>
          <label>Division Rank (optional) <input name="division_rank" placeholder="Exact division rank name" /></label>
          <button type="submit">Apply Rank Update</button>
        </form>
        <div id="rank-report" class="result-box" style="display:none;"></div>
      </div>

      <div class="card">
        <h2>3. Kick From Group</h2>
        <form id="kick-form">
          <label>Roblox Username <input name="username" required /></label>
          <label>Division
            <select name="division">
              <option value="">None</option>
              <option value="14th Brigade">14th Brigade</option>
            </select>
          </label>
          <label>Reason <input name="reason" value="Removed via Web Portal" /></label>
          <button type="submit" class="danger">Execute Group Kick</button>
        </form>
        <div id="kick-report" class="result-box" style="display:none;"></div>
      </div>
    </div>

    <div class="card" style="margin-top:16px;">
      <h2>Raw API Log</h2>
      <pre id="raw-log">Waiting for action...</pre>
    </div>
  </div>

  <script>
    const rawLog = document.getElementById("raw-log");
    function logRaw(obj) {
      rawLog.textContent = JSON.stringify(obj, null, 2);
    }

    async function refreshHealth() {
      const badge = document.getElementById("bot-badge");
      try {
        const res = await fetch("/api/health");
        const data = await res.json();
        if (data.bot_online) {
          badge.textContent = "Discord Bot: Online";
          badge.className = "pill ok";
        } else {
          badge.textContent = "Discord Bot: Connecting";
          badge.className = "pill warn";
        }
      } catch (err) {
        badge.textContent = "API Unreachable";
        badge.className = "pill bad";
      }
    }
    refreshHealth();
    setInterval(refreshHealth, 10000);

    document.getElementById("check-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const report = document.getElementById("check-report");
      report.style.display = "block";
      report.innerHTML = "Running live check...";
      const body = Object.fromEntries(new FormData(e.target).entries());
      const res = await fetch("/api/check", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body)
      });
      const data = await res.json();
      logRaw(data);
      if (!res.ok) {
        report.innerHTML = `<span class="pill bad">Error</span> ${data.detail || "Check failed"}`;
        return;
      }
      const badgeClass = data.discharge_count > 0 ? "bad" : (data.account_age_days < 30 ? "warn" : "ok");
      report.innerHTML = `
        <div class="profile-row">
          <img class="avatar" src="${data.avatar_url}" alt="Avatar" />
          <div>
            <div><strong>${data.username}</strong> (${data.display_name}) • ID: <code>${data.roblox_user_id}</code></div>
            <div style="margin-top:6px;"><span class="pill ${badgeClass}">${data.risk_status}</span></div>
          </div>
        </div>
        <div class="kv">
          <strong>Current Rank:</strong> ${data.current_rank}<br/>
          <strong>Account Age:</strong> ${data.account_age_days} days<br/>
          <strong>Discharges Found:</strong> ${data.discharge_count}<br/>
          <strong>Discharge Summary:</strong> ${data.discharge_log_summary}<br/>
          <strong>Aliases:</strong> ${(data.aliases || []).join(", ")}
        </div>
      `;
    });

    document.getElementById("rank-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const report = document.getElementById("rank-report");
      report.style.display = "block";
      report.innerHTML = "Updating rank...";
      const raw = Object.fromEntries(new FormData(e.target).entries());
      if (!raw.division) raw.division = null;
      if (!raw.division_rank) raw.division_rank = null;
      const res = await fetch("/api/rank", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(raw)
      });
      const data = await res.json();
      logRaw(data);
      report.innerHTML = res.ok
        ? `<span class="pill ok">Updated</span> <strong>${data.username}</strong> → ${data.main_rank}${data.division ? " (" + data.division + ")" : ""}`
        : `<span class="pill bad">Failed</span> ${data.detail || "Rank update error"}`;
    });

    document.getElementById("kick-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const report = document.getElementById("kick-report");
      report.style.display = "block";
      report.innerHTML = "Processing kick...";
      const raw = Object.fromEntries(new FormData(e.target).entries());
      if (!raw.division) raw.division = null;
      const res = await fetch("/api/kick", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(raw)
      });
      const data = await res.json();
      logRaw(data);
      report.innerHTML = res.ok
        ? `<span class="pill ok">Processed</span> Kick executed for <strong>${data.username}</strong>`
        : `<span class="pill bad">Failed</span> ${data.detail || "Kick error"}`;
    });
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def home_page():
  return DASHBOARD_HTML


@app.get("/api/health")
async def api_health():
  return {"ok": True, "bot_online": bot.is_ready(), "build": BUILD_ID}


@app.get("/api/version")
async def api_version():
  return {"build": BUILD_ID, "bot_online": bot.is_ready()}


@app.post("/api/check")
async def api_check(payload: WebCheckPayload):
  roblox_user_id, resolved_name = await resolve_roblox_user(payload.username)
  if not roblox_user_id:
    raise HTTPException(status_code=404, detail="Roblox user not found.")

  cmd_info = COMMAND_IDS.get(payload.command)
  if not cmd_info:
    raise HTTPException(status_code=400, detail="Invalid command selection.")

  guild = bot.get_guild(TARGET_GUILD_ID)
  member = None
  if guild and payload.discord_id:
    try:
      uid = int(payload.discord_id.strip())
      member = guild.get_member(uid) or await bot.fetch_user(uid)
    except Exception:
      member = None

  bg = await fetch_security_background_check(
      guild, member, resolved_name, roblox_user_id, cmd_info["main_id"]
  )
  return {
      "roblox_user_id": roblox_user_id,
      "username": resolved_name,
      "display_name": bg["roblox_display"],
      "avatar_url": f"https://www.roblox.com/headshot-thumbnail/image?userId={roblox_user_id}&width=420&height=420&format=png",
      "account_age_days": bg["account_age_days"],
      "current_rank": bg["current_rank"],
      "discharge_count": bg["discharge_count"],
      "discharge_log_summary": bg["discharge_log_summary"],
      "risk_status": bg["risk_status"],
      "aliases": bg["aliases"],
  }


@app.post("/api/rank")
async def api_rank(payload: WebRankPayload):
  roblox_user_id, resolved_name = await resolve_roblox_user(payload.username)
  if not roblox_user_id:
    raise HTTPException(status_code=404, detail="Roblox user not found.")

  cmd_info = COMMAND_IDS.get(payload.command)
  if not cmd_info:
    raise HTTPException(status_code=400, detail="Invalid command selection.")

  main_group_id = cmd_info["main_id"]
  main_role_id = await get_target_role_id(main_group_id, payload.main_rank)
  if not main_role_id:
    raise HTTPException(status_code=404, detail="Main rank role not found.")

  ok, msg = await apply_group_rank(main_group_id, roblox_user_id, main_role_id)
  if not ok:
    raise HTTPException(status_code=400, detail=msg)

  div_result = None
  if payload.division and payload.division_rank and payload.division_rank != "None":
    div_id = cmd_info["divisions"].get(payload.division)
    if div_id:
      div_role_id = await get_target_role_id(div_id, payload.division_rank)
      if not div_role_id:
        raise HTTPException(status_code=404, detail="Division rank role not found.")
      div_ok, div_msg = await apply_group_rank(div_id, roblox_user_id, div_role_id)
      if not div_ok:
        raise HTTPException(status_code=400, detail=div_msg)
      div_result = f"{payload.division} -> {payload.division_rank}"

  return {
      "status": "updated",
      "username": resolved_name,
      "main_rank": payload.main_rank,
      "division": div_result,
  }


@app.post("/api/kick")
async def api_kick(payload: WebKickPayload):
  roblox_user_id, resolved_name = await resolve_roblox_user(payload.username)
  if not roblox_user_id:
    raise HTTPException(status_code=404, detail="Roblox user not found.")

  cmd_info = COMMAND_IDS.get(payload.command)
  if not cmd_info:
    raise HTTPException(status_code=400, detail="Invalid command selection.")

  results = []
  if payload.kick_main_group:
    ok, msg = await kick_from_group(cmd_info["main_id"], roblox_user_id)
    results.append({"group": payload.command, "ok": ok, "detail": msg})

  if payload.division:
    div_id = cmd_info["divisions"].get(payload.division)
    if div_id:
      ok, msg = await kick_from_group(div_id, roblox_user_id)
      results.append({"group": payload.division, "ok": ok, "detail": msg})

  return {
      "username": resolved_name,
      "reason": payload.reason,
      "results": results,
  }


async def main():
  if not DISCORD_BOT_TOKEN:
    raise RuntimeError("Missing DISCORD_BOT_TOKEN environment variable.")

  port = int(os.getenv("PORT", "8000"))
  server_config = uvicorn.Config(
      app, host="0.0.0.0", port=port, log_level="info"
  )
  server = uvicorn.Server(server_config)

  await asyncio.gather(
      bot.start(DISCORD_BOT_TOKEN),
      server.serve(),
  )


if __name__ == "__main__":
  asyncio.run(main())
