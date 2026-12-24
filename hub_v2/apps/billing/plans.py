"""The price table (N-124), in one place: monthly, in reais, by ACTIVE sub-accounts."""
from decimal import Decimal

# (most active sub-accounts, price per month)
TIERS = [
    (4, Decimal("14.90")),
    (10, Decimal("29.90")),
    (20, Decimal("49.90")),
    (40, Decimal("89.90")),
    (80, Decimal("149.90")),
]
ABOVE_EACH = Decimal("1.90")          # above 80: per sub-account, chosen in steps of 10
ABOVE_STEP = 10
ABOVE_MAX = 300

TRIAL_DAYS = 7
TRIAL_LIMIT = 4
GRACE_DAYS = 3                       # after the due date, work goes on this long
WITHDRAW_DAYS = 7                    # giving up right after contracting gives all the money back
MIN_CHARGE = Decimal("5.00")         # the Asaas' smallest charge; a smaller difference goes up for free
# N-129: add-ons, per month
ADDON_PROXIES = Decimal("4.90")      # 3 proxies of the platform's pool, only for that account
ADDON_AGENT = Decimal("14.90")       # one agent of the platform, for up to ACCOUNTS_PER_AGENT GameForge accounts
# N-301: measured in December 2026: an empty agent takes 58 MB, each account 55 MB more (100 MB the heaviest), and an agent has 512 MB
ACCOUNTS_PER_AGENT = 4
READ_ONLY_DAYS = 30                  # after the due date, the organization only reads


def limits() -> list[int]:
    top = TIERS[-1][0]
    return [limit for limit, _price in TIERS] + list(range(top + ABOVE_STEP, ABOVE_MAX + 1, ABOVE_STEP))


def price_for(limit: int) -> Decimal:
    for most, price in TIERS:
        if limit <= most:
            return price
    return (ABOVE_EACH * limit).quantize(Decimal("0.01"))


def tier_for(active: int) -> int:
    """The smallest choice that fits this many active sub-accounts."""
    for limit in limits():
        if active <= limit:
            return limit
    return limits()[-1]


def agents_for(accounts: int) -> int:
    """Agents of the platform that this many GameForge accounts pay for."""
    return -(-accounts // ACCOUNTS_PER_AGENT)


def brl(value) -> str:
    return "R$ " + f"{Decimal(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def prorated(old_limit: int, new_limit: int, period_start, period_end, now) -> Decimal:
    """What going up costs for the days left in the period already paid (0 when going down)."""
    from decimal import ROUND_HALF_UP

    difference = price_for(new_limit) - price_for(old_limit)
    total = (period_end - period_start).total_seconds()
    left = (period_end - now).total_seconds()
    if difference <= 0 or total <= 0 or left <= 0:
        return Decimal("0.00")
    return (difference * Decimal(min(left, total) / total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
