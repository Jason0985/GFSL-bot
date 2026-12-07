"""Was mit einem Event passiert: posten, aktualisieren, Frist, Erinnerung, schließen – und die Anmelde-Buttons."""
import asyncio
import logging
import time

import discord

from gfsl import storage
from gfsl.permissions import is_admin

from . import assign, render
from . import data as D
from . import timeutil as tu

log = logging.getLogger("gfsl.events")

_locks: dict[str, asyncio.Lock] = {}


def lock(guild_id: int, ev_id: str) -> asyncio.Lock:
    """Eine Änderung pro Event gleichzeitig, damit sich Nachrichten-Updates nicht überholen."""
    return _locks.setdefault(f"{guild_id}:{ev_id}", asyncio.Lock())


def reply_to(ev: dict) -> discord.MessageReference | None:
    """Antwort auf die Event-Nachricht – schlägt nicht fehl, falls sie gelöscht wurde."""
    if not ev.get("message_id"):
        return None
    return discord.MessageReference(message_id=ev["message_id"], channel_id=ev["channel_id"], fail_if_not_exists=False)


def has_reserves(d: dict, ev: dict) -> bool:
    reserve_ids = {c["id"] for c in assign.classes(d) if c["kind"] == "reserve"}
    return any(s["status"] == "yes" and s["class_id"] in reserve_ids for s in ev["signups"].values())


# ---------- Buttons ----------

# Ohne Icons: Farbe + Text reichen, ein rotes ❌ auf rotem Button sieht man schlecht
BUTTONS = {
    "yes": ("Anmelden", discord.ButtonStyle.success),
    "maybe": ("Vielleicht", discord.ButtonStyle.secondary),
    "no": ("Abmelden", discord.ButtonStyle.danger),
}


class SignupButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ev:(?P<status>yes|maybe|no):(?P<ev>\d+)"):
    def __init__(self, status: str, ev_id: str):
        label, style = BUTTONS[status]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"ev:{status}:{ev_id}"))
        self.status = status
        self.ev_id = ev_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["status"], match["ev"])

    async def callback(self, interaction: discord.Interaction):
        await signup(interaction, self.ev_id, self.status)


class AdminEditButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ev:edit:(?P<ev>\d+)"):
    """⚙️ am Event: Admins können Titel, Beschreibung, Start und Bild direkt hier ändern."""

    def __init__(self, ev_id: str):
        super().__init__(discord.ui.Button(emoji="⚙️", style=discord.ButtonStyle.secondary, custom_id=f"ev:edit:{ev_id}"))
        self.ev_id = ev_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["ev"])

    async def callback(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message("⚙️ Das ist nur für Admins (Event bearbeiten).", ephemeral=True)
        ev = D.get(interaction.guild_id)["events"].get(self.ev_id)
        if ev is None or ev["status"] != "posted":
            return await interaction.response.send_message("Dieses Event kann nicht mehr bearbeitet werden.", ephemeral=True)
        from .review import EventEditModal  # review importiert actions, daher erst hier
        await interaction.response.send_modal(EventEditModal(interaction.guild, self.ev_id))


def signup_view(ev_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for status in BUTTONS:
        view.add_item(SignupButton(status, ev_id))
    view.add_item(AdminEditButton(ev_id))
    return view


def reset_review(ev: dict):
    """Freigabe-DMs für dieses Event wieder offen: Der Zuständige bekommt sie (zum neuen Termin) neu."""
    ev["review_sent"] = ev["overdue_sent"] = False
    for kind in ("review", "overdue"):
        for key in ("sent_to", "tried_at", "tried_for", "fallback_to"):
            ev.pop(f"{kind}_{key}", None)
    ev.pop("dm_error", None)


async def back_to_review(guild: discord.Guild, d: dict, ev: dict):
    """Ausgefallenes/abgeschlossenes oder schon gepostetes Rennen wieder auf „geplant“ setzen: Der Zuständige bekommt
    die Freigabe-DM, danach wird die Anmeldung neu gepostet. Die alte Nachricht wird gelöscht, Anmeldungen bleiben
    (Q-Sperren passend zur neuen Frist). Zählt erst wieder in der Anwesenheit, wenn es stattgefunden hat."""
    async with lock(guild.id, ev["id"]):
        channel = guild.get_channel(ev.get("channel_id") or 0)
        for key in ("message_id", "assignment_message_id"):
            if channel and ev.get(key):
                try:
                    await channel.get_partial_message(ev[key]).delete()
                except discord.HTTPException:
                    pass
            ev[key] = None
        deadline = render.times(d, ev)["deadline"].timestamp()
        for s in ev["signups"].values():
            if s["status"] == "yes" and not assign.is_streamer(d, s["class_id"]):
                s["late"] = s["at"] >= deadline
        ev.update(status="planned", confirmed=not D.template_of(d, ev)["review"], deadline_done=False, remind_done=False,
                  assignments={})
        reset_review(ev)
        storage.save()


async def refresh_template_events(guild: discord.Guild, d: dict, template_id: str):
    """Zeiten einer Vorlage geändert: alle offenen Rennen dieser Vorlage nachziehen (Frist, Q-Sperren, Nachricht)."""
    for ev in D.sorted_events(d):
        if ev["status"] == "posted" and str(ev["template_id"]) == str(template_id):
            try:
                await rescheduled(guild, d, ev)
            except discord.HTTPException as e:
                log.warning("Event #%s nicht aktualisiert: %s", ev["id"], e)


async def rescheduled(guild: discord.Guild, d: dict, ev: dict):
    """Start eines offenen Events geändert: Q-Sperren und Einteilung passend zur neuen Frist neu berechnen."""
    async with lock(guild.id, ev["id"]):
        deadline = render.times(d, ev)["deadline"]
        for s in ev["signups"].values():
            if s["status"] == "yes":
                s["late"] = s["at"] >= deadline.timestamp()
        remind = render.times(d, ev)["remind"]
        if remind and tu.now() < remind:
            ev["remind_done"] = False  # Erinnerung liegt wieder in der Zukunft
        if tu.now() < deadline and ev["deadline_done"]:
            # Frist liegt wieder in der Zukunft: Einteilung erst zur neuen Frist
            ev["deadline_done"] = False
            ev["assignments"] = {}
            channel = guild.get_channel(ev.get("channel_id") or 0)
            if channel and ev.get("assignment_message_id"):
                try:
                    await channel.get_partial_message(ev["assignment_message_id"]).edit(content=None, embed=discord.Embed(
                        color=0x64748B, description=f"⏳ Termin verschoben – die Ersatzfahrer werden zur neuen Frist "
                                                    f"<t:{tu.ts(deadline)}:f> neu eingeteilt."))
                except discord.HTTPException:
                    pass
        storage.save()
    await refresh(guild, d, ev)


# ---------- Anmelden ----------

STATUS_TEXT = {"yes": "✅ Angemeldet", "maybe": "❔ Als „vielleicht“ eingetragen", "no": "❌ Abgemeldet"}


def set_signup(d: dict, ev: dict, uid: str, status: str, class_id: int, name: str) -> tuple[bool, bool]:
    """Trägt die Anmeldung ein. Gibt (geändert, nach der Frist angemeldet) zurück."""
    prev = ev["signups"].get(uid)
    if prev and prev["status"] == status and prev["class_id"] == class_id:
        return False, False
    after_deadline = tu.now() >= render.times(d, ev)["deadline"]
    # Streamer fahren nicht: keine Q-Sperre. Wer vom Streamer zum Fahrer wechselt, meldet sich als Fahrer neu an.
    was_yes = bool(prev and prev["status"] == "yes" and not assign.is_streamer(d, prev["class_id"]))
    late = status == "yes" and not assign.is_streamer(d, class_id) and (prev.get("late", False) if was_yes else after_deadline)
    if was_yes and status == "yes":
        order = prev["order"]  # nur die Klasse hat sich geändert
    else:
        order = ev["next_order"]
        ev["next_order"] += 1
    ev["signups"][uid] = {"status": status, "class_id": class_id, "name": name, "at": int(time.time()),
                          "order": order, "late": late}
    return True, late and not (was_yes and prev.get("late"))


def open_event(d: dict, ev_id: str) -> dict | None:
    ev = d["events"].get(ev_id)
    if not ev or ev["status"] != "posted" or tu.now() >= render.times(d, ev)["start"]:
        return None
    return ev


class DriveOrStreamView(discord.ui.View):
    """Nur für Mitglieder mit Fahrer- und Streamer-Rolle: kurze Rückfrage nach „Anmelden“."""

    def __init__(self, ev_id: str, driver: dict, streamer: dict):
        super().__init__(timeout=300)
        for cls, label in ((driver, "Fahren"), (streamer, "Streamen")):
            button = discord.ui.Button(label=f"{label} ({cls['name']})"[:80], emoji=cls["emoji"], style=discord.ButtonStyle.success)
            button.callback = lambda i, c=cls: self.chosen(i, ev_id, c)
            self.add_item(button)

    async def chosen(self, interaction: discord.Interaction, ev_id: str, cls: dict):
        d = D.get(interaction.guild_id)
        ev = open_event(d, ev_id)
        if ev is None:
            return await interaction.response.edit_message(content="🔒 Die Anmeldung für dieses Event ist geschlossen.", view=None)
        await do_signup(interaction, d, ev, "yes", cls, edit=True)


async def signup(interaction: discord.Interaction, ev_id: str, status: str):
    d = D.get(interaction.guild_id)
    ev = open_event(d, ev_id)
    if ev is None:
        return await interaction.response.send_message("🔒 Die Anmeldung für dieses Event ist geschlossen.", ephemeral=True)
    cls = assign.class_for(interaction.user, d)
    streamer = assign.streamer_for(interaction.user, d)
    if cls is None and streamer is None:
        roles = ", ".join(f"<@&{c['role_id']}>" for c in assign.classes(d)) or "—"
        return await interaction.response.send_message(
            f"Du hast keine Rolle, mit der man sich anmelden kann ({roles}).", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    if status == "yes" and cls and streamer:
        return await interaction.response.send_message("Willst du bei diesem Rennen **fahren** oder **streamen**?", ephemeral=True,
                                                       view=DriveOrStreamView(ev_id, cls, streamer))
    await do_signup(interaction, d, ev, status, cls or streamer)


async def do_signup(interaction: discord.Interaction, d: dict, ev: dict, status: str, cls: dict, edit: bool = False):
    async def answer(text: str):
        if edit:  # Antwort auf die Rückfrage Fahren/Streamen: diese Nachricht ersetzen
            await interaction.response.edit_message(content=text, view=None)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    uid = str(interaction.user.id)
    changed, late = set_signup(d, ev, uid, status, cls["id"], interaction.user.display_name)
    if not changed:
        return await answer(f"{STATUS_TEXT[status]} – das warst du schon.")
    storage.save()

    deadline = render.times(d, ev)["deadline"]
    msg = STATUS_TEXT[status] + (f" als {cls['emoji']} **{cls['name']}**." if status == "yes" else ".")
    lost_seat = ("\nAls Stammfahrer hast du damit auch deinen **festen Platz verloren**: Du fährst nur, wenn noch ein "
                 "Platz frei ist, sonst stehst du hinten unter „Keine Einteilung“.") if cls["kind"] == "team" else ""
    if late:
        msg += (f"\n⚠️ Die Anmeldefrist ist abgelaufen (<t:{tu.ts(deadline)}:f>). "
                "Du bist angemeldet, hast aber eine **Q-Sperre**." + lost_seat)
    await answer(msg)
    if late:
        try:
            await interaction.user.send(embed=discord.Embed(color=0xEF4444, description=(
                f"⏰ Du hast dich für **{D.field(d, ev, 'title')}** nach der Anmeldefrist angemeldet.\n"
                "Damit hast du für dieses Rennen eine **Q-Sperre**." + lost_seat)))
        except discord.HTTPException:
            pass
    await refresh(interaction.guild, d, ev)


async def refresh(guild: discord.Guild, d: dict, ev: dict):
    """Nachricht neu zeichnen; nach der Frist auch die Ersatzfahrer-Einteilung nachziehen."""
    async with lock(guild.id, ev["id"]):
        changes = assign.update(d, ev) if ev["deadline_done"] else []
        storage.save()
        await update_message(guild, d, ev)
        if changes:
            await post_assignment(guild, d, ev, changes)


async def update_message(guild: discord.Guild, d: dict, ev: dict, new_image: bool = False):
    channel = guild.get_channel(ev.get("channel_id") or 0)
    if channel is None or not ev.get("message_id"):
        return
    kwargs = {"embed": render.event_embed(guild, d, ev), "view": signup_view(ev["id"]) if ev["status"] == "posted" else None}
    if new_image:  # Bild geändert: alten Anhang ersetzen
        file = D.image_file(D.field(d, ev, "image"))
        kwargs["attachments"] = [file] if file else []
    try:
        await channel.get_partial_message(ev["message_id"]).edit(**kwargs)
    except discord.NotFound:
        log.warning("Event-Nachricht #%s wurde gelöscht", ev["id"])
    except discord.HTTPException as e:
        log.warning("Event #%s nicht aktualisiert: %s", ev["id"], e)


async def post_assignment(guild: discord.Guild, d: dict, ev: dict, changes: list):
    """Einteilungs-Nachricht unter dem Event anlegen bzw. aktualisieren; bei späteren Änderungen kurz Bescheid geben."""
    channel = guild.get_channel(ev.get("channel_id") or 0)
    if channel is None:
        return
    embed = render.assignment_embed(guild, d, ev)
    teams = {c["id"]: c for c in assign.classes(d)}
    pings = discord.AllowedMentions(users=True, roles=False, everyone=False)
    msg_id = ev.get("assignment_message_id")
    assigned = " ".join(f"<@{u}>" for u in ev["assignments"])
    if msg_id:
        try:  # Erwähnungen oben aktuell halten (Bearbeiten pingt niemanden neu)
            await channel.get_partial_message(msg_id).edit(content=assigned or None, embed=embed, allowed_mentions=pings)
        except discord.NotFound:
            msg_id = None
    if not msg_id:
        msg = await channel.send(content=assigned or None, embed=embed, allowed_mentions=pings, reference=reply_to(ev))
        ev["assignment_message_id"] = msg.id
        storage.save()
        return
    lines = []
    taken = {new for _, _, new in changes if new is not None}  # Plätze, die gerade jemand anderes bekommen hat
    status_text = {"no": ("❌", "hat sich abgemeldet"), "maybe": ("❔", "hat auf „Vielleicht“ gewechselt")}
    for uid, old, new in changes:
        if new is not None:
            lines.append(f"🔁 <@{uid}> fährt jetzt für {teams[new]['emoji']} **{teams[new]['name']}**")
            continue
        status = ev["signups"].get(uid, {}).get("status")
        if status != "yes":  # selbst abgemeldet – nicht „alle Plätze belegt“
            free = (f" – Platz bei {teams[old]['emoji']} **{teams[old]['name']}** ist wieder frei"
                    if old in teams and old not in taken else "")
            icon, verb = status_text.get(status, ("❌", "ist nicht mehr angemeldet"))
            lines.append(f"{icon} <@{uid}> {verb}{free}")
        else:
            lines.append(f"🚫 <@{uid}> hat keine Einteilung mehr – gerade kein freier Platz, "
                         "rückt automatisch nach, sobald einer frei wird")
    if lines:
        await channel.send("**Einteilung geändert:**\n" + "\n".join(lines), allowed_mentions=pings)


# ---------- Ablauf ----------

async def message_exists(guild: discord.Guild, ev: dict) -> bool:
    channel = guild.get_channel(ev.get("channel_id") or 0)
    if channel is None or not ev.get("message_id"):
        return False
    try:
        await channel.fetch_message(ev["message_id"])
        return True
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True  # im Zweifel nicht doppelt posten


async def post(guild: discord.Guild, d: dict, ev: dict, announce: bool = True) -> str:
    t = D.template_of(d, ev)
    channel = guild.get_channel(t["channel_id"] or 0)
    if channel is None:
        return "❌ Der Kanal der Vorlage fehlt oder ist nicht erreichbar."
    ev["status"] = "posted"
    ev["confirmed"] = True
    ev["channel_id"] = channel.id
    # Die Anmeldung selbst pingt niemanden – das macht die Info-Nachricht
    kwargs = {"embed": render.event_embed(guild, d, ev), "view": signup_view(ev["id"])}
    if file := D.image_file(D.field(d, ev, "image")):
        kwargs["file"] = file
    try:
        msg = await channel.send(**kwargs)
    except discord.HTTPException as e:
        ev["status"] = "planned"
        return f"❌ Posten fehlgeschlagen: {e.text or e}"
    ev["message_id"] = msg.id
    storage.save()
    result = f"✅ Gepostet in {channel.mention}: {msg.jump_url}"
    if t["announce"] and announce:
        if err := await send_info(guild, d, ev, "open"):
            result += f"\n⚠️ {err}"
    return result


async def send_info(guild: discord.Guild, d: dict, ev: dict, kind: str) -> str | None:
    """Info „Anmeldung ist offen“ (kind="open") oder Anmelde-Erinnerung (kind="remind") mit @-Erwähnungen."""
    t = D.template_of(d, ev)
    channel = guild.get_channel(t["info_channel_id"] or ev.get("channel_id") or 0)
    if channel is None:
        return "Info-Kanal nicht gefunden."
    pings = " ".join(f"<@&{r}>" for r in t["ping_role_ids"]) or None
    try:
        await channel.send(content=pings, embed=render.info_embed(guild, d, ev, kind),
                           allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
    except discord.HTTPException as e:
        log.warning("Info (%s) für Event #%s nicht gesendet: %s", kind, ev["id"], e)
        return f"Info-Nachricht nicht gesendet: {e.text or e}"
    return None


async def deadline_reached(guild: discord.Guild, d: dict, ev: dict):
    async with lock(guild.id, ev["id"]):
        ev["deadline_done"] = True
        assign.update(d, ev)
        storage.save()
        await update_message(guild, d, ev)
        if has_reserves(d, ev):
            await post_assignment(guild, d, ev, [])


async def close(guild: discord.Guild, d: dict, ev: dict):
    async with lock(guild.id, ev["id"]):
        ev["status"] = "closed"
        storage.save()
        await update_message(guild, d, ev)
