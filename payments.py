"""Scout payments.

    /add-receipt     (Executives) records a payment that is owed to someone: it stays "pending".
    /invoice         (Executives) proof of a payment that was made. Both sides get the same embed by DM.
                     Naming a pending receipt marks it paid.
    /settle-receipt  (Executives) marks a receipt paid or cancelled without an invoice.
    /receipts        Scouts see their own receipts, Executives see anyone's.

Amounts are stored as whole numbers of the smallest unit (cents, paise), so totals never drift.
Invoices hold real names and emails: they are only shown to the payee, the issuer and the database export (admin only).
"""

import re
import time
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands

import database as db
from claims import executives_only, is_executive

COMMANDS = ("add-receipt", "receipts", "settle-receipt", "invoice")  # Executives may use these without the scout role

CURRENCIES = {"ROBUX": "Robux", "USD": "US Dollar ($)", "INR": "Indian Rupee (₹)"}  # the "payment method"
MODES = {"paypal": "PayPal", "wire": "Wire", "group_payout": "Roblox Group Payouts", "upi": "UPI"}
MODE_CURRENCIES = {"paypal": ("USD", "INR"), "wire": ("USD", "INR"), "group_payout": ("ROBUX",), "upi": ("INR",)}
STATUS_LABELS = {"pending": "⏳ Pending", "paid": "✅ Paid", "cancelled": "✖️ Cancelled"}
MAX_AMOUNT = 100_000_000.0
MAX_NOTE = 300
EMAIL_RE = re.compile(r"[^@\s`<>]+@[^@\s`<>]+\.[A-Za-z]{2,}")
NO_MENTIONS = discord.AllowedMentions.none()

CURRENCY_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in CURRENCIES.items()]
MODE_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in MODES.items()]
STATUS_CHOICES = [app_commands.Choice(name=label.split(" ", 1)[1], value=key) for key, label in STATUS_LABELS.items()]
Amount = app_commands.Range[float, 0.01, MAX_AMOUNT]


# ------------------------------------------------------------------ helpers


def to_units(amount: float, currency: str) -> Optional[int]:
    """12.5 -> 1250. None if the amount can't be paid in this currency (Robux are whole, others have 2 decimals)."""
    units = round(amount * 100)
    exact = abs(amount * 100 - units) < 1e-6
    return units if exact and units > 0 and (currency != "ROBUX" or units % 100 == 0) else None


def money(units: int, currency: str) -> str:
    if currency == "ROBUX":
        return f"{units // 100:,} Robux"
    return f"{'$' if currency == 'USD' else '₹'}{units / 100:,.2f}"


def _clean(text: Optional[str]) -> str:
    """Free text as it is shown: no markdown tricks (masked links), no pings."""
    return discord.utils.escape_mentions(discord.utils.escape_markdown(" ".join((text or "").split())))


BAD_AMOUNT = "That amount doesn't work: Robux must be a whole number, money can have at most 2 decimals."


async def _dm(user, **message) -> bool:
    try:
        await user.send(allowed_mentions=NO_MENTIONS, **message)
        return True
    except discord.HTTPException:
        return False  # DMs closed


def invoice_embed(number: int, row: dict) -> discord.Embed:
    e = discord.Embed(
        title=f"🧾 Payment Invoice INV-{number:06d}", colour=discord.Colour.green(),
        timestamp=datetime.fromtimestamp(row["issued_at"], timezone.utc),
    )
    e.add_field(name="Amount", value=f"**{money(row['amount'], row['currency'])}**")
    e.add_field(name="Payment method", value=CURRENCIES[row["currency"]])
    e.add_field(name="Payment mode", value=MODES[row["mode"]])
    e.add_field(name="Paid to", value=f"<@{row['user_id']}> ({_clean(row['user_name'])})", inline=False)
    e.add_field(name="Real name", value=_clean(row["real_name"]))
    e.add_field(name="Email", value=f"`{row['email']}`")
    e.add_field(name="Date", value=f"<t:{row['issued_at']}:F>", inline=False)
    e.add_field(name="Issued by", value=f"<@{row['issued_by']}>")
    if row.get("receipt_id") is not None:
        e.add_field(name="Settles receipt", value=f"#{row['receipt_id']}")
    if row.get("note"):
        e.add_field(name="Note", value=_clean(row["note"])[:1024], inline=False)
    e.set_footer(text="Keep this as proof of payment")
    return e


# ------------------------------------------------------------------ commands


@app_commands.command(name="add-receipt", description="Record a pending payment for someone (Executives only)")
@app_commands.describe(user="Who is owed", amount="How much", method="Robux, $ or ₹", note="(Optional) What it is for")
@app_commands.choices(method=CURRENCY_CHOICES)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 3.0)
@executives_only()
async def add_receipt_command(
    interaction: discord.Interaction, user: discord.User, amount: Amount, method: app_commands.Choice[str],
    note: Optional[app_commands.Range[str, 1, MAX_NOTE]] = None,
):
    await interaction.response.defer(ephemeral=True)
    if (units := to_units(amount, method.value)) is None:
        return await interaction.followup.send(BAD_AMOUNT, ephemeral=True)
    number = await db.add_receipt({
        "user_id": user.id, "user_name": user.display_name, "amount": units, "currency": method.value,
        "note": note, "added_by": interaction.user.id, "added_at": int(time.time()),
    })
    await interaction.followup.send(
        f"🧾 Receipt **#{number}**: {money(units, method.value)} pending for {user.mention}.\n"
        f"Once paid, run `/invoice` with `receipt:{number}`.", ephemeral=True, allowed_mentions=NO_MENTIONS,
    )


@app_commands.command(name="invoice", description="Send a payment invoice as proof to the user and yourself (Executives only)")
@app_commands.describe(
    user="Who was paid", amount="How much was paid", method="Robux, $ or ₹", mode="How it was sent",
    real_name="The user's real name", email="The user's email", receipt="(Optional) The pending receipt this pays",
    note="(Optional) Extra details",
)
@app_commands.choices(method=CURRENCY_CHOICES, mode=MODE_CHOICES)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 5.0)
@executives_only()
async def invoice_command(
    interaction: discord.Interaction, user: discord.User, amount: Amount, method: app_commands.Choice[str],
    mode: app_commands.Choice[str], real_name: app_commands.Range[str, 2, 80], email: app_commands.Range[str, 5, 120],
    receipt: Optional[int] = None, note: Optional[app_commands.Range[str, 1, MAX_NOTE]] = None,
):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str, **extra):
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS, **extra)

    currency, email = method.value, email.strip()
    if currency not in MODE_CURRENCIES[mode.value]:
        allowed = " or ".join(CURRENCIES[c] for c in MODE_CURRENCIES[mode.value])
        return await reply(f"**{MODES[mode.value]}** only works with {allowed}.")
    if (units := to_units(amount, currency)) is None:
        return await reply(BAD_AMOUNT)
    if not EMAIL_RE.fullmatch(email):
        return await reply("That email address doesn't look right.")

    row = {
        "user_id": user.id, "user_name": user.display_name, "amount": units, "currency": currency, "mode": mode.value,
        "email": email, "real_name": " ".join(real_name.split()), "note": note, "receipt_id": receipt,
        "issued_by": interaction.user.id, "issued_at": int(time.time()),
    }
    if (number := await db.add_invoice(row)) is None:
        return await reply(
            f"Receipt #{receipt} isn't pending for {user.mention} with exactly {money(units, currency)}. "
            "Check `/receipts`. No invoice was made."
        )

    embed = invoice_embed(number, row)
    got_it = await _dm(user, embed=embed)
    if interaction.user.id != user.id:
        await _dm(interaction.user, embed=embed)
    status = f"Sent to {user.mention} by DM." if got_it else f"⚠️ {user.mention} has DMs closed: forward them this copy."
    await reply(f"✅ Invoice saved. {status}", embed=embed)


@invoice_command.autocomplete("receipt")
async def _pending_receipts(interaction: discord.Interaction, current: str):
    """The chosen user's pending receipts. Autocomplete skips the command checks, so check here."""
    if not is_executive(interaction.user):
        return []
    chosen = getattr(interaction.namespace, "user", None)
    rows = await db.receipts(getattr(chosen, "id", None), "pending", 25)
    return [
        app_commands.Choice(name=f"#{r['id']} · {money(r['amount'], r['currency'])} · {r['user_name']}"[:100], value=r["id"])
        for r in rows if current in str(r["id"])
    ]


@app_commands.command(name="settle-receipt", description="Mark a pending receipt as paid or cancelled (Executives only)")
@app_commands.describe(receipt="The receipt number", status="What happened to it")
@app_commands.choices(status=STATUS_CHOICES[1:])
@app_commands.guild_only()
@executives_only()
async def settle_receipt_command(interaction: discord.Interaction, receipt: int, status: app_commands.Choice[str]):
    await interaction.response.defer(ephemeral=True)
    done = await db.close_receipt(receipt, status.value, interaction.user.id)
    await interaction.followup.send(
        f"Receipt #{receipt} marked as **{status.name}**." if done else f"There is no pending receipt #{receipt}.",
        ephemeral=True,
    )


@app_commands.command(name="receipts", description="See pending and paid payments")
@app_commands.describe(user="Whose receipts (Executives only; scouts always see their own)", status="Only this status")
@app_commands.choices(status=STATUS_CHOICES)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 3.0)
async def receipts_command(
    interaction: discord.Interaction, user: Optional[discord.User] = None, status: Optional[app_commands.Choice[str]] = None,
):
    await interaction.response.defer(ephemeral=True)
    if is_executive(interaction.user):
        user_id = user.id if user else None
    else:
        user_id = interaction.user.id
    wanted = status.value if status else None
    rows = await db.receipts(user_id, wanted)
    if not rows:
        return await interaction.followup.send("No receipts found.", ephemeral=True)

    lines = [
        f"**#{r['id']}** · {money(r['amount'], r['currency'])} · <@{r['user_id']}> · {STATUS_LABELS[r['status']]} · <t:{r['added_at']}:d>"
        + (f"\n-# {_clean(r['note'])[:100]}" if r["note"] else "")
        for r in rows
    ]
    pending = await db.receipt_totals(user_id, "pending")
    owed = " · ".join(money(t["amount"], t["currency"]) for t in pending) or "nothing"
    embed = discord.Embed(title="🧾 Receipts", description="\n".join(lines)[:4000], colour=discord.Colour.gold())
    embed.add_field(name="Total pending", value=owed)
    embed.set_footer(text=f"Showing the newest {len(rows)}")
    await interaction.followup.send(embed=embed, ephemeral=True)


def register(bot):
    for command in (add_receipt_command, invoice_command, settle_receipt_command, receipts_command):
        bot.tree.add_command(command)
