"""Generate the synthetic support-ticket dataset and ground truth for bq-ai-support-tickets.

Usage: generate_tickets.py <out_ndjson> <ground_truth_json> <seed> <window_days>
"""

from __future__ import annotations

import datetime
import json
import random
import sys
from typing import NamedTuple

IN_WINDOW_PER_LINE_RANGE = (280, 440)
BEFORE_WINDOW_PER_LINE = 200
THEME_SHARE = 0.5

CHANNELS_WITH_SUBJECT = ("email", "web_form", "chat")
TIERS = ("standard", "standard", "standard", "plus", "business")


class ProductSpec(NamedTuple):
    """Configuration for a synthetic product line and its planted support themes."""

    skus: tuple[str, ...]
    theme: str
    theme_phone_only: bool = False
    old_theme: str | None = None
    old_count: int = BEFORE_WINDOW_PER_LINE
    old_theme_share: float = 0.0


class ThemeTemplates(NamedTuple):
    """Subject, core sentence, and detail sentence templates for a recurring issue."""

    subjects: tuple[str, ...]
    cores: tuple[str, ...]
    details: tuple[str, ...]


class NoiseTemplates(NamedTuple):
    """Subject and core sentence templates for generic non-issue tickets."""

    subjects: tuple[str, ...]
    cores: tuple[str, ...]


PRODUCT_LINES: dict[str, ProductSpec] = {
    "AeroBreeze Tower Fan": ProductSpec(
        skus=("ABF-200", "ABF-300"),
        theme="remote_pairing",
    ),
    "LumaGlow Smart Bulb": ProductSpec(
        skus=("LGB-A19", "LGB-BR30", "LGB-E12"),
        theme="dim_flicker",
    ),
    "ThermoSense Thermostat": ProductSpec(
        skus=("TST-4", "TST-4P"),
        theme="temp_accuracy",
        # A large pre-window Wi-Fi incident that outweighs the in-window theme overall.
        old_theme="wifi_drop",
        old_count=520,
        old_theme_share=0.7,
    ),
    "SecureView Video Doorbell": ProductSpec(
        skus=("SVD-2", "SVD-2W"),
        theme="cold_battery",
    ),
    "AquaGuard Leak Sensor": ProductSpec(
        skus=("AGL-1", "AGL-1X"),
        theme="late_alerts",
        theme_phone_only=True,
    ),
    "PureAir Purifier": ProductSpec(
        skus=("PAP-150", "PAP-400"),
        theme="filter_reset",
    ),
}

# "{p}" is replaced by the product name.
THEMES: dict[str, ThemeTemplates] = {
    "remote_pairing": ThemeTemplates(
        ("Remote not working", "Remote won't connect", "Fan ignores remote"),
        (
            "Since the 2.4 firmware update my {p} no longer responds to the remote at all.",
            "After the app pushed firmware 2.4 the remote lost pairing with the {p}.",
            "The remote paired fine for months but stopped pairing after last week's firmware update.",
            "Re-pairing the remote fails every time since the {p} updated its firmware.",
        ),
        (
            "New batteries in the remote did not help.",
            "I held the pair button for 10 seconds as the manual says, nothing.",
            "I can still control it from the app, just not the remote.",
            "Two of our fans updated and both remotes stopped pairing.",
        ),
    ),
    "dim_flicker": ThemeTemplates(
        ("Bulb flickering", "Flicker when dimmed", "Lights strobing"),
        (
            "The {p} flickers badly whenever I dim it below about 30 percent.",
            "At low brightness the {p} starts flickering, at full brightness it's fine.",
            "Setting a dim evening scene makes every {p} in the room flicker.",
            "The bulbs flicker constantly at the night-light dim level.",
        ),
        (
            "It happens on two different dimmer switches.",
            "My kids say it gives them headaches.",
            "It started on the newer batch I bought this month.",
            "Turning brightness back up stops the flicker.",
        ),
    ),
    "temp_accuracy": ThemeTemplates(
        ("Wrong temperature", "Thermostat reading off", "Temperature inaccurate"),
        (
            "The {p} shows 74F while two separate thermometers in the room say 70F.",
            "Temperature reading on the {p} is consistently 3 to 4 degrees too high.",
            "My {p} thinks the house is warmer than it is so the AC runs nonstop.",
            "The displayed temperature drifts several degrees above the actual room temperature.",
        ),
        (
            "It's mounted on an interior wall away from vents.",
            "Recalibration offset in the app resets after a day.",
            "Our energy bill jumped because of this.",
            "Started a few weeks ago, it used to be accurate.",
        ),
    ),
    "wifi_drop": ThemeTemplates(
        ("Thermostat offline", "Keeps disconnecting", "Wi-Fi issue"),
        (
            "The {p} keeps dropping off Wi-Fi every few hours.",
            "My {p} shows offline in the app and needs a reboot to reconnect to Wi-Fi.",
            "Wi-Fi connection on the {p} drops overnight and schedules don't run.",
        ),
        (
            "Router is 10 feet away.",
            "Other devices on the network are fine.",
            "Power cycling fixes it for a day.",
        ),
    ),
    "cold_battery": ThemeTemplates(
        ("Battery dies fast", "Doorbell battery drain", "Battery life terrible"),
        (
            "Since it got cold outside the {p} battery goes from full to dead in three days.",
            "Battery on my {p} used to last a month, now it drains in under a week in this cold weather.",
            "Whenever it's below freezing the doorbell battery empties overnight.",
            "The {p} battery percentage plummets as soon as temperatures drop.",
        ),
        (
            "Motion sensitivity is already set to low.",
            "Charging it indoors goes back to normal.",
            "Neighbors with the same doorbell have the same problem.",
            "We missed a delivery because it was dead.",
        ),
    ),
    "late_alerts": ThemeTemplates(
        ("Alert came late", "Leak alert delayed", "Notification lag"),
        (
            "Caller reports the {p} detected water under the sink but the phone alert arrived about four hours later.",
            "Customer says the leak alarm push came through hours after the sensor got wet; basement floor already soaked.",
            "Caller tested the {p} with a wet towel, the siren sounded right away but the app notification was delayed by over two hours.",
            "Customer upset: water heater leak, sensor beeped locally but the alert reached the app only the next morning.",
        ),
        (
            "Phone notifications are enabled and battery optimization is off.",
            "Hub shows online the whole time.",
            "Customer asked whether insurance claims are affected.",
            "Second delayed alert this month for this customer.",
        ),
    ),
    "filter_reset": ThemeTemplates(
        (
            "Filter light stuck",
            "Can't reset filter indicator",
            "Filter warning won't clear",
        ),
        (
            "I installed a brand new genuine filter in my {p} but the replace-filter light stays on.",
            "Holding the filter reset button on the {p} does nothing, the indicator is still red.",
            "The {p} keeps saying the filter needs replacing even though I swapped it yesterday.",
            "The replace filter warning won't clear after a filter change, and the fan is now locked to low speed.",
        ),
        (
            "I tried the reset sequence from the manual three times.",
            "The app also still shows 0 percent filter life.",
            "This is the second filter I've bought trying to fix it.",
            "Unplugging the unit overnight didn't help.",
        ),
    ),
}

# Generic noise. Deliberately avoids the theme vocabulary (pair, flicker, temperature,
# battery, filter, delay/late/lag/hours, Wi-Fi, ...).
NOISE: dict[str, NoiseTemplates] = {
    "shipping": NoiseTemplates(
        ("Where is my order", "Shipping question", "Package not received"),
        (
            "My {p} order still shows label created, can you check where it is?",
            "Tracking for my {p} hasn't updated since it left the warehouse.",
            "The box for my {p} arrived dented, the device itself seems ok.",
            "I ordered two {p} units but only one was in the package.",
        ),
    ),
    "billing": NoiseTemplates(
        ("Charged twice", "Billing question", "Invoice request"),
        (
            "I was charged twice for my {p} purchase, please refund one.",
            "Can you send a VAT invoice for the {p} we bought for the office?",
            "The promo code for the {p} wasn't applied at checkout.",
            "Please update the card on file for my {p} protection plan.",
        ),
    ),
    "setup": NoiseTemplates(
        ("Setup help", "How do I", "Account question"),
        (
            "How do I add a second user to control the {p} in the app?",
            "I can't log in to the app after changing my email, I need to manage my {p}.",
            "Is the {p} compatible with our voice assistant routines?",
            "Where can I find the manual for the {p}? The QR code in the box is smudged.",
        ),
    ),
    "praise": NoiseTemplates(
        ("Thank you", "Great product", "Happy customer"),
        (
            "Just wanted to say the {p} has been great, thanks to your team.",
            "Your support agent helped me with my {p} quickly, very happy.",
            "Bought a third {p} for the guest room, love them.",
        ),
    ),
    "return": NoiseTemplates(
        ("Return request", "Want a refund", "Exchange"),
        (
            "I'd like to return my {p}, it's a different color than pictured.",
            "Gift duplicate, can I exchange this {p} for store credit?",
            "Please send a return label for the {p}, we moved and no longer need it.",
        ),
    ),
}

CLOSERS = (
    "",
    "",
    "Please advise.",
    "Thanks.",
    "Order number is in my account.",
    "Would appreciate a quick response.",
)


def _ticket_text(
    rng: random.Random, product: str, theme: str | None
) -> tuple[str, str]:
    """Return (subject, body) for a theme ticket, or a random noise ticket if theme is None."""
    if theme is not None:
        tmpl = THEMES[theme]
        body = (
            f"{rng.choice(tmpl.cores)} {rng.choice(tmpl.details)} {rng.choice(CLOSERS)}"
        )
        subjects = tmpl.subjects
    else:
        noise = NOISE[rng.choice(sorted(NOISE))]
        body = f"{rng.choice(noise.cores)} {rng.choice(CLOSERS)}"
        subjects = noise.subjects
    return rng.choice(subjects), body.format(p=product).strip()


def _make_ticket(
    rng: random.Random,
    seq: int,
    product: str,
    spec: ProductSpec,
    created: datetime.datetime,
    theme: str | None,
) -> dict:
    """Build one ticket row; phone tickets carry a NULL subject (call notes only)."""
    subject, body = _ticket_text(rng, product, theme)
    if theme is not None and theme == spec.theme and spec.theme_phone_only:
        channel = "phone"
    else:
        channel = rng.choice(CHANNELS_WITH_SUBJECT + ("phone",))
    return {
        "ticket_id": f"T-{seq:06d}",
        "created_at": created.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "channel": channel,
        "product_line": product,
        "product_sku": rng.choice(spec.skus),
        "customer_tier": rng.choice(TIERS),
        "status": rng.choice(("open", "pending", "solved", "solved", "closed")),
        "subject": None if channel == "phone" else subject,
        "body": body,
    }


def _emit_batch(
    rng: random.Random,
    tickets: list[dict],
    seq: int,
    product: str,
    spec: ProductSpec,
    total_count: int,
    theme: str | None,
    theme_share: float,
    start_time: datetime.datetime,
    end_time: datetime.datetime,
) -> int:
    """Append `total_count` tickets for `product` in `[start_time, end_time]` and return `seq`."""
    n_theme = int(total_count * theme_share) if theme else 0
    plan = [theme] * n_theme + [None] * (total_count - n_theme)
    span_seconds = (end_time - start_time).total_seconds()
    for item_theme in plan:
        created = start_time + datetime.timedelta(seconds=rng.uniform(0, span_seconds))
        seq += 1
        tickets.append(_make_ticket(rng, seq, product, spec, created, item_theme))
    return seq


def generate(
    seed: str, window_days: int, now: datetime.datetime
) -> tuple[list[dict], dict]:
    """Return (tickets, ground_truth) for the given seed and review window length."""
    rng = random.Random(seed)
    window_start = (now - datetime.timedelta(days=window_days)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    in_window_start = window_start + datetime.timedelta(seconds=3600)
    in_window_end = now - datetime.timedelta(seconds=3600)
    pre_window_end = window_start - datetime.timedelta(days=1)
    pre_window_start = pre_window_end - datetime.timedelta(days=180)
    tickets: list[dict] = []
    counts: dict[str, int] = {}
    seq = 1000
    for product, spec in PRODUCT_LINES.items():
        n_in_window = rng.randint(*IN_WINDOW_PER_LINE_RANGE)
        seq = _emit_batch(
            rng,
            tickets,
            seq,
            product,
            spec,
            n_in_window,
            spec.theme,
            THEME_SHARE,
            in_window_start,
            in_window_end,
        )
        counts[product] = n_in_window

        seq = _emit_batch(
            rng,
            tickets,
            seq,
            product,
            spec,
            spec.old_count,
            spec.old_theme,
            spec.old_theme_share,
            pre_window_start,
            pre_window_end,
        )

    rng.shuffle(tickets)
    ground_truth = {
        "review_window_start_utc": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "in_window_counts": counts,
        "total_tickets": len(tickets),
        "themes": {p: s.theme for p, s in PRODUCT_LINES.items()},
    }
    return tickets, ground_truth


def main(argv: list[str]) -> int:
    """Write the NDJSON dataset and ground-truth JSON."""
    if len(argv) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    out_path, gt_path, seed, window_days = argv[1], argv[2], argv[3], int(argv[4])
    now = datetime.datetime.now(datetime.UTC)
    tickets, gt = generate(seed, window_days, now)
    with open(out_path, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(t) + "\n" for t in tickets)
    with open(gt_path, "w", encoding="utf-8") as f:
        json.dump(gt, f, indent=2)
    print(
        f"[generate] wrote {len(tickets)} tickets; window starts {gt['review_window_start_utc']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
