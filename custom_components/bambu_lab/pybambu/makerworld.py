"""Parsing of the MakerWorld account responses.

Several endpoints feed one picture of the account - see BambuCloud for each
one's response shape: the public creator profile, the points ledger, the boost
token counts and the creator wallet.
"""

from __future__ import annotations

from dataclasses import dataclass


def _section(value) -> dict:
    """An object section of a response, or an empty one for any other shape."""
    return value if isinstance(value, dict) else {}


def as_int(value) -> int | None:
    """Coerce an API value to int, treating anything unexpected as missing."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def as_bool(value) -> bool | None:
    """Coerce an API value to bool, treating anything unexpected as missing."""
    return value if isinstance(value, bool) else None


def badge_titles(value) -> tuple[str, ...] | None:
    """The badge titles from a profile response, or None if it carried none.

    MakerWorld translates these into the account's own language, so they are
    whatever that account sees rather than a stable identifier."""
    if not isinstance(value, list):
        return None
    return tuple(
        str(badge["title"])
        for badge in value
        if isinstance(badge, dict) and badge.get("title")
    )


def as_float(value) -> float | None:
    """Coerce an API value to float, treating anything unexpected as missing.

    The type guard does the work `except TypeError` would. A tuple of exception
    types is avoided on purpose: ruff's configured target version rewrites it
    to syntax that the Python versions this runs on cannot parse."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


@dataclass
class MakerWorldProfile:
    """The subset of the MakerWorld profile response we surface as sensors."""

    uid: int | None = None
    name: str = ""
    handle: str = ""
    level: int | None = None
    followers: int | None = None
    following: int | None = None
    likes: int | None = None
    collections: int | None = None
    designs: int | None = None
    design_downloads: int | None = None
    instance_downloads: int | None = None
    design_prints: int | None = None
    instance_prints: int | None = None
    # Lifetime totals, exclusive points included - this is what the sensors
    # report, matching the figure MakerWorld shows for the account.
    points_earned: int | None = None
    points_spent: int | None = None
    # The regular-only halves, kept for the balance fallback further down.
    points_earned_regular: int | None = None
    points_spent_regular: int | None = None
    points_earned_exclusive: int | None = None
    points_spent_exclusive: int | None = None
    boost_tokens: int | None = None
    boosts_received: int | None = None
    boosts_used: int | None = None
    boosts_expired: int | None = None
    # What the profile reports as the balance outright. The ledger arithmetic
    # below is only used when this is missing (public profile fallback).
    points_reported: int | None = None
    points_reported_exclusive: int | None = None
    # Creator standing. Only the account's own profile carries these; the
    # public one does not, so they stay None on the fallback path.
    badges: tuple[str, ...] | None = None
    featured_designs: int | None = None
    contest_wins: int | None = None
    # Commercial licence and creator membership. MakerWorld reports the licence
    # as a plain status number whose non-zero meanings are undocumented, so it
    # is passed through as it arrives rather than mapped to invented names.
    creator_membership_levels: int | None = None
    commercial_license_status: int | None = None
    can_subscribe_commercial_license: bool | None = None
    # The payout side. Creator incentive earnings arrive as exclusive points
    # and are redeemed for money, so this is what that programme is worth to
    # the account right now. The currency is whatever the account redeems in.
    cash_redeemable: float | None = None
    cash_currency: str = ""
    cash_rate_per_point: float | None = None
    cash_minimum: float | None = None
    cash_maximum: float | None = None
    cash_review_days: int | None = None
    # The creator wallet, which is money rather than points. Its income has
    # three sources and the commission programme is only one of them, so they
    # are kept apart rather than rolled into a single figure.
    wallet_currency: str = ""
    wallet_balance: float | None = None
    wallet_total_income: float | None = None
    wallet_pending: float | None = None
    wallet_transferred: float | None = None
    wallet_withdrawing: float | None = None
    wallet_threshold: float | None = None
    wallet_limit_monthly: float | None = None
    wallet_limit_monthly_rest: float | None = None
    income_commission: float | None = None
    income_exclusive_points: float | None = None
    income_model_sales: float | None = None
    income_total: float | None = None

    @classmethod
    def from_json(
        cls,
        data: dict,
        points: dict | None = None,
        boosts: dict | None = None,
        cash: dict | None = None,
        wallet: dict | None = None,
        income: dict | None = None,
    ) -> MakerWorldProfile:
        """Build the account picture.

        Only the profile is required. The points, boost and wallet calls need an
        authenticated token, so they are allowed to be missing - those sensors
        then report unavailable while the profile ones keep working.

        The wallet response also carries a 'myAcountInfo' block holding the
        account holder's legal name. It is read past on purpose: a name has no
        business in an entity state, an attribute, or the diagnostics download
        a user later attaches to an issue."""
        counts = _section(data.get("MWCount"))
        personal = _section(data.get("personal"))
        user_level = _section(personal.get("userLevel"))
        points = _section(points)
        boosts = _section(boosts)
        cash = _section(cash)
        wallet = _section(wallet)
        income = _section(income)
        return cls(
            uid=as_int(data.get("uid")),
            name=data.get("name") or "",
            handle=data.get("handle") or "",
            level=as_int(user_level.get("level")),
            followers=as_int(data.get("fanCount")),
            following=as_int(data.get("followCount")),
            likes=as_int(data.get("likeCount")),
            collections=as_int(data.get("collectionCount")),
            designs=as_int(counts.get("designCount")),
            design_downloads=as_int(counts.get("myDesignDownloadCount")),
            instance_downloads=as_int(counts.get("myInstanceDownloadCount")),
            design_prints=as_int(counts.get("myDesignPrintCount")),
            instance_prints=as_int(counts.get("myInstancePrintCount")),
            points_earned=as_int(points.get("totalIncome")),
            points_spent=as_int(points.get("totalExpense")),
            points_earned_regular=as_int(points.get("totalRegularIncome")),
            points_spent_regular=as_int(points.get("totalRegularExpense")),
            points_earned_exclusive=as_int(points.get("totalExclusiveIncome")),
            points_spent_exclusive=as_int(points.get("totalExclusiveExpense")),
            boosts_received=as_int(data.get("boostGained")),
            points_reported=as_int(data.get("pointRegular")),
            points_reported_exclusive=as_int(data.get("pointExclusive")),
            # 'boost' on the profile and 'availableTotal' on the boost endpoint
            # are the same figure; take whichever answered.
            boost_tokens=as_int(boosts.get("availableTotal"))
            if boosts.get("availableTotal") is not None
            else as_int(data.get("boost")),
            boosts_used=as_int(boosts.get("usedTotal")),
            boosts_expired=as_int(boosts.get("expiredTotal")),
            badges=badge_titles(data.get("badges")),
            featured_designs=as_int(data.get("featuredDesignCnt")),
            contest_wins=as_int(data.get("winContestTimes")),
            creator_membership_levels=as_int(
                data.get("availableCreatorMembershipLevelCnt")
            ),
            commercial_license_status=as_int(
                data.get("membershipCommercialLicenseStatus")
            ),
            can_subscribe_commercial_license=as_bool(
                data.get("canSubscribeCommercialLicense")
            ),
            cash_redeemable=as_float(cash.get("canRedeemAmount")),
            cash_currency=cash.get("currency") or "",
            cash_rate_per_point=as_float(cash.get("oneExclusivePointAmount")),
            cash_minimum=as_float(cash.get("redeemMinAmount")),
            cash_maximum=as_float(cash.get("redeemMaxAmount")),
            cash_review_days=as_int(cash.get("reviewDays")),
            wallet_currency=wallet.get("currency") or "",
            wallet_balance=as_float(wallet.get("remainingToTransfer")),
            wallet_total_income=as_float(wallet.get("totalIncome")),
            wallet_pending=as_float(wallet.get("pendingIncome")),
            wallet_transferred=as_float(wallet.get("transferred")),
            wallet_withdrawing=as_float(wallet.get("withdrawing")),
            wallet_threshold=as_float(wallet.get("withdrawalThreshold")),
            wallet_limit_monthly=as_float(wallet.get("withdrawalLimitMonthly")),
            wallet_limit_monthly_rest=as_float(
                wallet.get("withdrawalLimitMonthlyRest")
            ),
            income_commission=as_float(income.get("makersSupplyIncentive")),
            income_exclusive_points=as_float(income.get("exclusivePointsRedemption")),
            income_model_sales=as_float(income.get("modelSale")),
            income_total=as_float(income.get("total")),
        )

    @property
    def badge_count(self) -> int | None:
        """How many badges the profile reported, or None if it reported none.

        An account with no badges answers with an empty list, which is a real
        zero; a profile that does not carry the field at all is unknown."""
        return None if self.badges is None else len(self.badges)

    @staticmethod
    def _sum(*values) -> int | None:
        """Sum the parts, or None if none of them were present.

        A partial response is still worth reporting - a missing part counts as
        zero rather than voiding the whole total."""
        present = [value for value in values if value is not None]
        return sum(present) if present else None

    # Verified against a live profile: the page's download and print figures are
    # the design counts alone (e.g. 4200 -> "4.2 k"), NOT these sums. Nothing on
    # MakerWorld shows the combined number, so it is an extra, off by default.
    @property
    def total_downloads(self) -> int | None:
        """Design downloads plus print profile downloads."""
        return self._sum(self.design_downloads, self.instance_downloads)

    @property
    def total_prints(self) -> int | None:
        """Design prints plus print profile prints."""
        return self._sum(self.design_prints, self.instance_prints)

    @staticmethod
    def _balance(earned, spent) -> int | None:
        """A points balance, or None unless both halves are known.

        Unlike the download counts, half a balance is a wrong number rather than
        an incomplete one, so it is not reported at all."""
        if earned is None or spent is None:
            return None
        return earned - spent

    @property
    def points(self) -> int | None:
        """The balance MakerWorld shows as total points."""
        regular = self.points_regular
        exclusive = self.points_exclusive
        if regular is None:
            return exclusive
        return regular if exclusive is None else regular + exclusive

    @property
    def points_regular(self) -> int | None:
        if self.points_reported is not None:
            return self.points_reported
        return self._balance(self.points_earned_regular, self.points_spent_regular)

    @property
    def points_exclusive(self) -> int | None:
        if self.points_reported_exclusive is not None:
            return self.points_reported_exclusive
        return self._balance(self.points_earned_exclusive, self.points_spent_exclusive)

    @property
    def profile_url(self) -> str | None:
        if self.handle:
            return f"https://makerworld.com/en/@{self.handle}"
        if self.uid:
            return f"https://makerworld.com/en/u/{self.uid}"
        return None
