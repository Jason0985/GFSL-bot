"""Erinnerung per DM: kostenlosen Tarif bei bot-hosting.net alle 3 Tage erneuern.

Standard: ab 15.12.2026 um 12:00 alle 3 Tage um 12:00, an den Besitzer der Bot-Anwendung (Developer Portal).
Mit „✅ Erledigt“ in der DM bestätigen – sonst kommt nach 4 Stunden noch eine Erinnerung.
Ändern mit /hosting erinnerung, prüfen mit /hosting status und /hosting test.
"""
import logging
from datetime import datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from gfsl import storage
from gfsl.cogs.events import timeutil as tu
from gfsl.permissions import require_admin

log = logging.getLogger("gfsl.hosting")

DEFAULTS = {
    "enabled": True,
    "user_id": None,          # None = Besitzer der Bot-Anwendung
    "url": "https://bot-hosting.net/dash/deployments/1cf5e79e-5342-4eb5-b78a-9ffd89a4f9dc",
    "interval_days": 3,
    "next_at": "2026-12-15 12:00",   # nächste Erinnerung (deutsche Zeit)
    "sent_at": None,          # letzte Erinnerung (Zeitstempel), für die Nach-Erinnerung
    "done": True,             # mit „Erledigt“ bestätigt
    "nudged": False,          # Nach-Erinnerung schon geschickt
    "retry_at": None,         # DM fehlgeschlagen: nächster Versuch
}
NUDGE_HOURS = 4


def cfg() -> dict:
    return storage.global_section("hosting_reminder", DEFAULTS)


def next_slot(after: datetime, start: str, days: int) -> str:
    """Nächster Termin im Raster „alle X Tage zur selben Uhrzeit“ nach `after` (Sommer-/Winterzeit-fest)."""
    slot = tu.from_str(start)
    while slot <= after:
        slot = tu.from_str(f"{(slot.date() + timedelta(days=days)).isoformat()} {slot.strftime('%H:%M')}")
    return slot.strftime(tu.FMT)


class DoneButton(discord.ui.DynamicItem[discord.ui.Button], template=r"host:done"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Erledigt – Tarif erneuert", style=discord.ButtonStyle.success,
                                           emoji="✅", custom_id="host:done"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        c = cfg()
        c["done"] = True
        storage.save()
        await interaction.response.send_message(
            f"👍 Danke! Nächste Erinnerung <t:{tu.ts(tu.from_str(c['next_at']))}:f>.", ephemeral=True)


def reminder_view(url: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Zum Deployment", style=discord.ButtonStyle.link, url=url, emoji="🔗"))
    view.add_item(DoneButton())
    return view


class HostingCog(commands.Cog):
    hosting = app_commands.Group(name="hosting", description="Erinnerung: kostenlosen Hosting-Tarif erneuern",
                                 default_permissions=discord.Permissions(manage_guild=True), guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.loop.start()

    async def cog_unload(self):
        self.loop.cancel()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return require_admin(interaction)

    async def recipient(self) -> discord.User | None:
        c = cfg()
        try:
            if c["user_id"]:
                return self.bot.get_user(int(c["user_id"])) or await self.bot.fetch_user(int(c["user_id"]))
            app = await self.bot.application_info()
            return app.team.owner if app.team and app.team.owner else app.owner
        except discord.HTTPException:
            return None

    async def send(self, nudge: bool = False) -> str | None:
        """DM verschicken. Gibt None zurück, wenn sie angekommen ist, sonst den Grund."""
        c = cfg()
        user = await self.recipient()
        if user is None:
            return "Empfänger nicht gefunden."
        text = ("⏰ **Noch nicht erledigt?** Der kostenlose Tarif bei bot-hosting.net muss erneuert werden, sonst geht der Bot offline."
                if nudge else
                "🔁 **Hosting erneuern:** Bitte jetzt den kostenlosen Tarif bei bot-hosting.net erneuern („Tarif erneuern“), "
                "sonst geht der Bot offline.")
        text += f"\n{c['url']}\nDanach auf **✅ Erledigt** tippen – sonst erinnere ich dich in {NUDGE_HOURS} Stunden noch einmal."
        try:
            await user.send(text, view=reminder_view(c["url"]))
            return None
        except discord.HTTPException as e:
            log.warning("Hosting-Erinnerung nicht zugestellt: %s", e)
            return e.text or str(e)

    @tasks.loop(minutes=1)
    async def loop(self):
        c = cfg()
        if not c["enabled"]:
            return
        now = tu.now()
        if c["retry_at"] and now.timestamp() < c["retry_at"]:
            return
        if now >= tu.from_str(c["next_at"]):
            err = await self.send()
            if err:
                c["retry_at"] = now.timestamp() + 15 * 60
            else:
                c.update(sent_at=now.timestamp(), done=False, nudged=False, retry_at=None,
                         next_at=next_slot(now, c["next_at"], c["interval_days"]))
            storage.save()
        elif not c["done"] and not c["nudged"] and c["sent_at"] and now.timestamp() - c["sent_at"] >= NUDGE_HOURS * 3600:
            if await self.send(nudge=True) is None:
                c["nudged"] = True
                storage.save()

    @loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()

    @hosting.command(name="status", description="Zeigt, wann und an wen die nächste Erinnerung kommt")
    async def status(self, interaction: discord.Interaction):
        c = cfg()
        user = await self.recipient()
        await interaction.response.send_message(
            f"**Hosting-Erinnerung:** {'✅ an' if c['enabled'] else '⏸️ aus'}\n"
            f"Empfänger: {user.mention if user else '— (nicht gefunden)'}\n"
            f"Nächste: <t:{tu.ts(tu.from_str(c['next_at']))}:f> (<t:{tu.ts(tu.from_str(c['next_at']))}:R>), "
            f"dann alle {c['interval_days']} Tage\nLink: {c['url']}", ephemeral=True)

    @hosting.command(name="test", description="Schickt die Erinnerung jetzt als Test")
    async def test(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        err = await self.send()
        await interaction.followup.send("✅ Test-DM verschickt." if err is None else f"❌ DM nicht zugestellt: {err}", ephemeral=True)

    @hosting.command(name="erinnerung", description="Erinnerung einstellen: an/aus, Empfänger, Link, nächster Termin, Abstand")
    @app_commands.describe(an="Erinnerung an oder aus", empfaenger="Wer die DM bekommt (leer = unverändert)",
                           link="Link zum Deployment", naechste="Nächste Erinnerung, z. B. 15.12.2026 12:00",
                           tage="Alle wie viele Tage")
    async def erinnerung(self, interaction: discord.Interaction, an: bool | None = None, empfaenger: discord.User | None = None,
                         link: str | None = None, naechste: str | None = None, tage: app_commands.Range[int, 1, 30] | None = None):
        c = cfg()
        if naechste:
            try:
                parts = naechste.split()
                c["next_at"] = tu.parse_datetime(naechste, parts[1] if len(parts) > 1 else "12:00")
            except (ValueError, IndexError) as e:
                return await interaction.response.send_message(f"❌ {e}", ephemeral=True)
        if an is not None:
            c["enabled"] = an
        if empfaenger:
            c["user_id"] = str(empfaenger.id)
        if link:
            c["url"] = link.strip()
        if tage:
            c["interval_days"] = tage
        c["retry_at"] = None
        storage.save()
        await self.status.callback(self, interaction)


async def setup(bot: commands.Bot):
    bot.add_dynamic_items(DoneButton)
    await bot.add_cog(HostingCog(bot))
