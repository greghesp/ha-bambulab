import unittest
from unittest.mock import MagicMock, patch

from pybambu.bambu_cloud import BambuCloud
from pybambu.const import BambuUrl
from pybambu.makerworld import MakerWorldProfile, as_float, as_int

# A real response from
# GET https://api.bambulab.com/v1/user-service/user/profile/<uid>,
# with the identifying values replaced.
PROFILE_RESPONSE = {
    "uid": 1234567890,
    "name": "Some Creator",
    "handle": "somecreator",
    "avatar": "https://public-cdn.bblmw.com/avatar/1234567890/avatar.jpeg",
    "fanCount": 150,
    "followCount": 8,
    "isFollowed": False,
    "likeCount": 1800,
    "collectionCount": 3400,
    "downloadCount": 12800,
    "setting": {"isLikeOpen": 1, "isFollowOpen": 1, "isFanOpen": 1},
    "personal": {
        "bio": "Design enthusiast.",
        "links": ["https://example.com/"],
        "backgroundUrl": "https://public-cdn.bblmw.com/default/background.png",
        "designsInfo": [{"id": 4711, "title": "A model", "status": 1, "nsfw": False}],
        "userLevel": {"level": 9, "gradeType": 1},
    },
    "favoritesCount": 0,
    "publicInstanceUploadCount": 0,
    "isDelete": False,
    "MWCount": {
        "myDesignDownloadCount": 4200,
        "myInstanceDownloadCount": 5100,
        "designCount": 12,
        "myDesignPrintCount": 3100,
        "myInstancePrintCount": 2900,
    },
    "certificated": False,
}


# A real response from GET /v1/point-service/point-bill/my, with a limit of 1.
# 'total' is the transaction count, not a points figure.
POINTS_RESPONSE = {
    "total": 640,
    "totalIncome": 15000,
    "totalExpense": 6600,
    "totalRegularIncome": 15000,
    "totalRegularExpense": 6600,
    "totalExclusiveIncome": 0,
    "totalExclusiveExpense": 0,
    "hits": [
        {
            "type": "instance_reward_v2",
            "pointChange": 5,
            "pointChangeRegular": 5,
            "pointChangeExclusive": 0,
            "pointTime": "2026-09-17T06:00:00Z",
        }
    ],
}

# A real response from GET /v1/point-service/cash-redeem/progress. The
# account redeems exclusive points for money here, which is how creator
# incentive earnings are paid out.
CASH_RESPONSE = {
    "exclusivePointThresholdMin": 1515.152,
    "exclusivePointThresholdMax": 15151.516,
    "exclusivePoint": 7000,
    "canRedeemAmount": 462,
    "currency": "USD",
    "redeemMinAmount": 100,
    "redeemMaxAmount": 1000,
    "reviewDays": 5,
    "oneExclusivePointAmount": 0.066,
    "exclusivePointForRedeem": 7000,
}

# A real response from GET /v1/point-service/boost/boostingright.
BOOSTS_RESPONSE = {
    "availableTotal": 2,
    "usedTotal": 40,
    "expiredTotal": 1,
    "total": 0,
    "hits": [],
}


# Every key of a real GET /v1/wallet-service/summary response, amounts replaced.
# 'myAcountInfo' holds the account holder's legal name. It is not present on
# every account - one earning creator's response omits it entirely - but it is
# kept here precisely so the tests can prove it is ignored where it does appear.
# The monthly limits are the one place real figures are informative: an earning
# account reports a 5000 ceiling against a threshold of 10, which is what tells
# us the two are different rules and not the same number twice.
WALLET_RESPONSE = {
    "currency": "USD",
    "totalIncome": 250.5,
    "pendingIncome": 40,
    "remainingToTransfer": 110.25,
    "transferred": 100,
    "withdrawing": 0,
    "withdrawalThreshold": 10,
    "withdrawalLimitMonthly": 5000,
    "withdrawalLimitMonthlyRest": 4000,
    "withdrawalStatus": 0,
    "couponSubsidy": 0,
    "showCouponSubsidy": False,
    "myAcountInfo": {
        "id": 1,
        "accountType": 0,
        "companyName": "",
        "firstName": "Example",
        "lastName": "Creator",
        "username": "",
    },
    "fundBags": [],
}

# A real response from GET /v1/wallet-service/income/details, amounts replaced.
INCOME_RESPONSE = {
    "total": 250.5,
    "exclusivePointsRedemption": 66,
    "makersSupplyIncentive": 150.5,
    "modelSale": 34,
    "hits": None,
}


# A real response from GET /v1/design-user-service/my/profile - the account's
# own profile, which carries the balance and the boosts outright.
MY_PROFILE_RESPONSE = dict(
    PROFILE_RESPONSE,
    point=8400,
    pointRegular=8400,
    pointExclusive=0,
    boost=2,
    boostGained=210,
    badges=[
        {"id": 9, "title": "MakerWorld Guardian", "status": 1},
        {"id": 2, "title": "Popular Model", "status": 1},
    ],
    featuredDesignCnt=3,
    winContestTimes=1,
    availableCreatorMembershipLevelCnt=2,
    membershipCommercialLicenseStatus=0,
    canSubscribeCommercialLicense=False,
)


class TestMakerWorldProfileParsing(unittest.TestCase):
    """The profile endpoint is undocumented, so parsing must not assume shape."""

    def test_parses_a_full_response(self):
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertEqual(profile.uid, 1234567890)
        self.assertEqual(profile.name, "Some Creator")
        self.assertEqual(profile.handle, "somecreator")
        self.assertEqual(profile.level, 9)
        self.assertEqual(profile.followers, 150)
        self.assertEqual(profile.following, 8)
        self.assertEqual(profile.likes, 1800)
        self.assertEqual(profile.collections, 3400)
        self.assertEqual(profile.designs, 12)
        self.assertEqual(profile.design_downloads, 4200)
        self.assertEqual(profile.instance_downloads, 5100)
        self.assertEqual(profile.design_prints, 3100)
        self.assertEqual(profile.instance_prints, 2900)

    def test_design_counts_are_what_the_profile_page_shows(self):
        # Checked against a live profile: a profile whose myDesignDownloadCount
        # was 4200 printed "4.2 k", and myDesignPrintCount 3100 printed
        # "3.1 k" - the instance halves are not added in.
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertEqual(profile.design_downloads, 4200)
        self.assertEqual(profile.design_prints, 3100)

    def test_totals_add_the_instance_halves(self):
        # Not a figure MakerWorld displays anywhere, which is why the sensors
        # built on it are off by default.
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertEqual(profile.total_downloads, 4200 + 5100)
        self.assertEqual(profile.total_prints, 3100 + 2900)

    def test_top_level_download_count_is_not_used(self):
        # The top level downloadCount agrees with neither the design count nor
        # the sum (on one live profile: 12800 against 4200 and 9300).
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertNotEqual(profile.design_downloads, 12800)
        self.assertNotEqual(profile.total_downloads, 12800)

    def test_missing_sections_do_not_raise(self):
        profile = MakerWorldProfile.from_json({"uid": 1})
        self.assertEqual(profile.uid, 1)
        self.assertIsNone(profile.level)
        self.assertIsNone(profile.design_downloads)
        self.assertIsNone(profile.total_downloads)
        self.assertIsNone(profile.total_prints)

    def test_null_sections_do_not_raise(self):
        # The API returns null rather than omitting a section for some accounts.
        profile = MakerWorldProfile.from_json(
            {"uid": 1, "MWCount": None, "personal": None}
        )
        self.assertIsNone(profile.level)
        self.assertIsNone(profile.designs)

    def test_non_object_sections_do_not_raise(self):
        profile = MakerWorldProfile.from_json(
            {
                "uid": 1,
                "MWCount": ["unexpected"],
                "personal": {"userLevel": "9"},
            }
        )
        self.assertEqual(profile.uid, 1)
        self.assertIsNone(profile.level)
        self.assertIsNone(profile.designs)

        profile = MakerWorldProfile.from_json({"uid": 1, "personal": ["unexpected"]})
        self.assertEqual(profile.uid, 1)
        self.assertIsNone(profile.level)

    def test_non_object_private_responses_do_not_void_the_profile(self):
        # A best-effort endpoint answering with JSON that is not an object must
        # leave those sensors unknown, not fail the whole profile update.
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE,
            points=["not", "an", "object"],
            boosts="unexpected",
            cash=[1],
            wallet=["unexpected"],
            income=["unexpected"],
        )
        self.assertEqual(profile.followers, PROFILE_RESPONSE["fanCount"])
        self.assertEqual(profile.design_downloads, 4200)
        self.assertIsNone(profile.points)
        self.assertIsNone(profile.boost_tokens)
        self.assertIsNone(profile.cash_redeemable)
        self.assertIsNone(profile.wallet_balance)
        self.assertIsNone(profile.income_commission)

    def test_partial_counts_still_produce_a_total(self):
        profile = MakerWorldProfile.from_json(
            {"uid": 1, "MWCount": {"myDesignDownloadCount": 10}}
        )
        self.assertEqual(profile.total_downloads, 10)

    def test_unexpected_types_are_treated_as_missing(self):
        self.assertIsNone(as_int("not a number"))
        self.assertIsNone(as_int(None))
        self.assertIsNone(as_int(True))
        self.assertEqual(as_int("42"), 42)

    def test_profile_url_prefers_the_handle(self):
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertEqual(profile.profile_url, "https://makerworld.com/en/@somecreator")

    def test_profile_url_falls_back_to_the_uid(self):
        # Accounts that never picked a handle come back with an empty string.
        profile = MakerWorldProfile.from_json({"uid": 42, "handle": ""})
        self.assertEqual(profile.profile_url, "https://makerworld.com/en/u/42")


class TestMakerWorldPoints(unittest.TestCase):
    """Points and boosts come from two endpoints the profile knows nothing about."""

    def test_points_balance_is_income_minus_expense(self):
        # This is the figure MakerWorld prints as the account's total points;
        # Checked against a live profile page.
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE, points=POINTS_RESPONSE, boosts=BOOSTS_RESPONSE
        )
        self.assertEqual(profile.points, 8400)
        self.assertEqual(profile.points_regular, 8400)
        self.assertEqual(profile.points_exclusive, 0)
        self.assertEqual(profile.points_earned, 15000)
        self.assertEqual(profile.points_spent, 6600)

    def test_transaction_count_is_not_mistaken_for_points(self):
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, points=POINTS_RESPONSE)
        self.assertNotEqual(profile.points, POINTS_RESPONSE["total"])

    def test_exclusive_points_add_to_the_balance(self):
        points = dict(
            POINTS_RESPONSE, totalExclusiveIncome=500, totalExclusiveExpense=200
        )
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, points=points)
        self.assertEqual(profile.points_exclusive, 300)
        self.assertEqual(profile.points, 8400 + 300)

    def test_earned_and_spent_cover_exclusive_points_too(self):
        # Reported from the field: earned/spent showed roughly half the figure
        # MakerWorld gives. The ledger splits the lifetime totals into a regular
        # and an exclusive half, and reading only the regular one drops every
        # point earned on exclusive models.
        points = dict(
            POINTS_RESPONSE,
            totalIncome=15000 + 9000,
            totalExpense=6600 + 2000,
            totalExclusiveIncome=9000,
            totalExclusiveExpense=2000,
        )
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, points=points)
        self.assertEqual(profile.points_earned, 24000)
        self.assertEqual(profile.points_spent, 8600)
        # The per-type balances still come from their own halves.
        self.assertEqual(profile.points_regular, 15000 - 6600)
        self.assertEqual(profile.points_exclusive, 9000 - 2000)

    def test_boost_tokens(self):
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, boosts=BOOSTS_RESPONSE)
        self.assertEqual(profile.boost_tokens, 2)
        self.assertEqual(profile.boosts_used, 40)
        self.assertEqual(profile.boosts_expired, 1)

    def test_profile_survives_without_points_or_boosts(self):
        # The points call needs an authenticated token; if it fails, the public
        # profile figures must still be reported.
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE, points=None, boosts=None
        )
        self.assertEqual(profile.total_downloads, 4200 + 5100)
        self.assertIsNone(profile.points)
        self.assertIsNone(profile.boost_tokens)

    def test_half_a_balance_is_reported_as_unknown(self):
        # Unlike the download halves, half a balance is a wrong number.
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE, points={"totalRegularIncome": 15000}
        )
        self.assertIsNone(profile.points_regular)
        self.assertIsNone(profile.points)


class TestMakerWorldOwnProfile(unittest.TestCase):
    """The authenticated profile reports figures the public one does not."""

    def test_boosts_received(self):
        profile = MakerWorldProfile.from_json(MY_PROFILE_RESPONSE)
        self.assertEqual(profile.boosts_received, 210)

    def test_points_are_taken_from_the_profile_not_computed(self):
        # The ledger would say something else here; the profile's own figure wins.
        ledger = dict(POINTS_RESPONSE, totalRegularIncome=1, totalRegularExpense=0)
        profile = MakerWorldProfile.from_json(MY_PROFILE_RESPONSE, points=ledger)
        self.assertEqual(profile.points, 8400)

    def test_boost_tokens_fall_back_to_the_profile_field(self):
        # Without the boost endpoint, 'boost' on the profile is the same figure.
        profile = MakerWorldProfile.from_json(MY_PROFILE_RESPONSE, boosts=None)
        self.assertEqual(profile.boost_tokens, 2)

    def test_public_profile_still_computes_the_balance(self):
        # The fallback response has no 'point', so the ledger arithmetic applies.
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, points=POINTS_RESPONSE)
        self.assertEqual(profile.points, 8400)
        self.assertIsNone(profile.boosts_received)


class TestMakerWorldCreatorStanding(unittest.TestCase):
    """Badges, featured models, contests and the commercial licence."""

    def test_parses_the_standing_fields(self):
        profile = MakerWorldProfile.from_json(MY_PROFILE_RESPONSE)
        self.assertEqual(profile.badges, ("MakerWorld Guardian", "Popular Model"))
        self.assertEqual(profile.badge_count, 2)
        self.assertEqual(profile.featured_designs, 3)
        self.assertEqual(profile.contest_wins, 1)
        self.assertEqual(profile.creator_membership_levels, 2)
        self.assertEqual(profile.commercial_license_status, 0)
        self.assertIs(profile.can_subscribe_commercial_license, False)

    def test_none_of_it_is_on_the_public_profile(self):
        # The fallback profile carries none of these. Report them as unknown
        # rather than as a zero that reads like a real figure.
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertIsNone(profile.badges)
        self.assertIsNone(profile.badge_count)
        self.assertIsNone(profile.featured_designs)
        self.assertIsNone(profile.contest_wins)
        self.assertIsNone(profile.creator_membership_levels)
        self.assertIsNone(profile.commercial_license_status)
        self.assertIsNone(profile.can_subscribe_commercial_license)

    def test_an_account_without_badges_counts_zero(self):
        # An empty list is a real zero, unlike a missing field.
        profile = MakerWorldProfile.from_json(dict(MY_PROFILE_RESPONSE, badges=[]))
        self.assertEqual(profile.badges, ())
        self.assertEqual(profile.badge_count, 0)

    def test_malformed_badges_are_skipped(self):
        profile = MakerWorldProfile.from_json(
            dict(
                MY_PROFILE_RESPONSE,
                badges=[
                    {"id": 1},
                    "not a badge",
                    None,
                    {"id": 2, "title": "Pioneer Maker"},
                ],
            )
        )
        self.assertEqual(profile.badges, ("Pioneer Maker",))

    def test_a_badge_object_instead_of_a_list_is_treated_as_missing(self):
        profile = MakerWorldProfile.from_json(
            dict(MY_PROFILE_RESPONSE, badges={"id": 1})
        )
        self.assertIsNone(profile.badges)
        self.assertIsNone(profile.badge_count)

    def test_a_non_boolean_subscribe_flag_is_treated_as_missing(self):
        profile = MakerWorldProfile.from_json(
            dict(MY_PROFILE_RESPONSE, canSubscribeCommercialLicense="yes")
        )
        self.assertIsNone(profile.can_subscribe_commercial_license)


class TestMakerWorldCash(unittest.TestCase):
    """What the account can currently redeem for money."""

    def test_parses_the_cash_response(self):
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, cash=CASH_RESPONSE)
        self.assertEqual(profile.cash_redeemable, 462)
        self.assertEqual(profile.cash_currency, "USD")
        self.assertEqual(profile.cash_rate_per_point, 0.066)
        self.assertEqual(profile.cash_minimum, 100)
        self.assertEqual(profile.cash_maximum, 1000)
        self.assertEqual(profile.cash_review_days, 5)

    def test_fractional_amounts_survive(self):
        # The rate is fractional, so money must not be rounded to int.
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE, cash=dict(CASH_RESPONSE, canRedeemAmount=462.75)
        )
        self.assertEqual(profile.cash_redeemable, 462.75)

    def test_no_cash_response_reports_nothing(self):
        # The endpoint needs an authenticated token. If it did not answer, say
        # unknown rather than zero - zero is a real balance.
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertIsNone(profile.cash_redeemable)
        self.assertEqual(profile.cash_currency, "")
        self.assertIsNone(profile.cash_rate_per_point)
        self.assertIsNone(profile.cash_review_days)

    def test_unexpected_types_are_treated_as_missing(self):
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE,
            cash={"canRedeemAmount": "lots", "currency": None, "reviewDays": True},
        )
        self.assertIsNone(profile.cash_redeemable)
        self.assertEqual(profile.cash_currency, "")
        self.assertIsNone(profile.cash_review_days)

    def test_a_zero_balance_is_still_a_balance(self):
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE,
            cash=dict(CASH_RESPONSE, canRedeemAmount=0, exclusivePoint=0),
        )
        self.assertEqual(profile.cash_redeemable, 0)
        self.assertEqual(profile.cash_currency, "USD")


class TestMakerWorldWallet(unittest.TestCase):
    """The wallet is money, and one of its fields is personal data."""

    def setUp(self):
        self.profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE, wallet=WALLET_RESPONSE, income=INCOME_RESPONSE
        )

    def test_balance_and_currency(self):
        self.assertEqual(self.profile.wallet_balance, 110.25)
        self.assertEqual(self.profile.wallet_currency, "USD")

    def test_the_other_balances(self):
        self.assertEqual(self.profile.wallet_total_income, 250.5)
        self.assertEqual(self.profile.wallet_pending, 40)
        self.assertEqual(self.profile.wallet_transferred, 100)
        self.assertEqual(self.profile.wallet_withdrawing, 0)
        self.assertEqual(self.profile.wallet_threshold, 10)

    def test_income_is_split_by_source(self):
        # The point of the split: commission income is not the same thing as
        # cashed in exclusive points, and both feed the one wallet.
        self.assertEqual(self.profile.income_commission, 150.5)
        self.assertEqual(self.profile.income_exclusive_points, 66)
        self.assertEqual(self.profile.income_model_sales, 34)
        self.assertEqual(self.profile.income_total, 250.5)

    def test_the_payout_rules_are_read(self):
        # Three different rules, not one number repeated: a floor you must
        # reach, a monthly ceiling, and what is left of that ceiling.
        self.assertEqual(self.profile.wallet_threshold, 10)
        self.assertEqual(self.profile.wallet_limit_monthly, 5000)
        self.assertEqual(self.profile.wallet_limit_monthly_rest, 4000)

    def test_a_wallet_without_the_name_block_still_parses(self):
        # Not every account gets 'myAcountInfo': an earning creator's response
        # omits it altogether. Its absence must read as nothing to ignore
        # rather than as a broken response.
        wallet = {
            key: value
            for key, value in WALLET_RESPONSE.items()
            if key != "myAcountInfo"
        }
        profile = MakerWorldProfile.from_json(
            PROFILE_RESPONSE, wallet=wallet, income=INCOME_RESPONSE
        )
        self.assertEqual(profile.wallet_balance, 110.25)
        self.assertEqual(profile.wallet_currency, "USD")
        self.assertEqual(profile.wallet_limit_monthly, 5000)

    def test_the_account_holders_name_is_not_carried_over(self):
        # A legal name has no business in an entity state, an attribute, or a
        # diagnostics download. Nothing on the profile may hold it.
        values = [str(value) for value in vars(self.profile).values()]
        self.assertNotIn("Example", values)
        self.assertNotIn("Creator", values)

    def test_a_missing_wallet_leaves_the_rest_working(self):
        # The wallet needs an authenticated token; a refusal must not void the
        # public profile figures.
        profile = MakerWorldProfile.from_json(PROFILE_RESPONSE)
        self.assertIsNone(profile.wallet_balance)
        self.assertIsNone(profile.income_commission)
        self.assertEqual(profile.wallet_currency, "")
        self.assertEqual(profile.followers, PROFILE_RESPONSE["fanCount"])

    def test_junk_amounts_read_as_missing(self):
        for junk in (
            {"remainingToTransfer": "lots"},
            {"remainingToTransfer": None},
            {"remainingToTransfer": True},
            {"remainingToTransfer": {}},
        ):
            with self.subTest(junk=junk):
                profile = MakerWorldProfile.from_json(PROFILE_RESPONSE, wallet=junk)
                self.assertIsNone(profile.wallet_balance)

    def test_as_float_accepts_what_an_api_plausibly_sends(self):
        self.assertEqual(as_float(7), 7.0)
        self.assertEqual(as_float("7.5"), 7.5)
        self.assertIsNone(as_float(False))


class TestMakerWorldCloudCalls(unittest.TestCase):
    def setUp(self):
        self.cloud = BambuCloud("", "", "u_1234567890", "token")

    def test_get_makerworld_profile_asks_for_the_own_profile_first(self):
        response = MagicMock()
        response.json.return_value = MY_PROFILE_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            data = self.cloud.get_makerworld_profile("1234567890")
        mock_get.assert_called_once_with(BambuUrl.MY_PROFILE)
        self.assertEqual(data, MY_PROFILE_RESPONSE)

    def test_get_makerworld_profile_falls_back_to_the_public_one(self):
        public = MagicMock()
        public.json.return_value = PROFILE_RESPONSE

        def answer(urlenum, suffix=""):
            if urlenum == BambuUrl.MY_PROFILE:
                raise PermissionError(401, "nope")
            return public

        with patch.object(BambuCloud, "_get", side_effect=answer) as mock_get:
            data = self.cloud.get_makerworld_profile("1234567890")
        self.assertEqual(data, PROFILE_RESPONSE)
        mock_get.assert_called_with(BambuUrl.USER_PROFILE, suffix="/1234567890")

    def test_get_makerworld_profile_swallows_connection_failures(self):
        # A failed poll must never take the printer's coordinator down with it.
        with patch.object(BambuCloud, "_get", side_effect=PermissionError(403, "nope")):
            self.assertIsNone(self.cloud.get_makerworld_profile("1"))

    def test_get_makerworld_profile_without_a_uid_cannot_fall_back(self):
        with patch.object(
            BambuCloud, "_get", side_effect=PermissionError(401, "nope")
        ) as mock_get:
            self.assertIsNone(self.cloud.get_makerworld_profile(None))
        self.assertEqual(mock_get.call_count, 1)

    def test_get_points_and_boosts_use_their_endpoints(self):
        response = MagicMock()
        response.json.return_value = POINTS_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(self.cloud.get_makerworld_points(), POINTS_RESPONSE)
        mock_get.assert_called_once_with(BambuUrl.POINT_BILL)

        response.json.return_value = BOOSTS_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(self.cloud.get_makerworld_boosts(), BOOSTS_RESPONSE)
        mock_get.assert_called_once_with(BambuUrl.BOOST_RIGHT)

        response.json.return_value = CASH_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(self.cloud.get_makerworld_cash(), CASH_RESPONSE)
        mock_get.assert_called_once_with(BambuUrl.CASH_REDEEM)

        response.json.return_value = WALLET_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(self.cloud.get_makerworld_wallet(), WALLET_RESPONSE)
        mock_get.assert_called_once_with(BambuUrl.WALLET_SUMMARY)

        response.json.return_value = INCOME_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(self.cloud.get_makerworld_income(), INCOME_RESPONSE)
        mock_get.assert_called_once_with(BambuUrl.WALLET_INCOME)

    def test_points_and_boosts_swallow_failures(self):
        # These need an authenticated token; a rejection must not take the
        # whole update down.
        with patch.object(BambuCloud, "_get", side_effect=PermissionError(401, "nope")):
            self.assertIsNone(self.cloud.get_makerworld_points())
            self.assertIsNone(self.cloud.get_makerworld_boosts())
            self.assertIsNone(self.cloud.get_makerworld_cash())

            self.assertIsNone(self.cloud.get_makerworld_wallet())
            self.assertIsNone(self.cloud.get_makerworld_income())

    def test_rejected_points_and_boosts_are_not_polled_again(self):
        # Bambu reported these endpoints for abnormal traffic (#2270): once the
        # token is refused, retrying it every poll only produces more 401s.
        with patch.object(
            BambuCloud, "_get", side_effect=PermissionError(401, "nope")
        ) as mock_get:
            self.assertIsNone(self.cloud.get_makerworld_points())
            self.assertIsNone(self.cloud.get_makerworld_boosts())
            self.assertIsNone(self.cloud.get_makerworld_points())
            self.assertIsNone(self.cloud.get_makerworld_boosts())
        self.assertEqual(mock_get.call_count, 2)

    def test_rejected_points_are_retried_with_a_new_token(self):
        with patch.object(BambuCloud, "_get", side_effect=PermissionError(401, "nope")):
            self.assertIsNone(self.cloud.get_makerworld_points())

        self.cloud._auth_token = "new-token"
        response = MagicMock()
        response.json.return_value = POINTS_RESPONSE
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(self.cloud.get_makerworld_points(), POINTS_RESPONSE)
        mock_get.assert_called_once_with(BambuUrl.POINT_BILL)

    def test_transient_failures_are_retried(self):
        # Only an authorization rejection stops polling; a timeout must not.
        with patch.object(
            BambuCloud, "_get", side_effect=TimeoutError("slow")
        ) as mock_get:
            self.assertIsNone(self.cloud.get_makerworld_points())
            self.assertIsNone(self.cloud.get_makerworld_points())
        self.assertEqual(mock_get.call_count, 2)

    def test_slicer_settings_url_only_asks_for_private_settings(self):
        # Only the private section is used; Bambu asked for public=false (#2270).
        from pybambu.const import BAMBU_URL

        self.assertIn("public=false", BAMBU_URL[BambuUrl.SLICER_SETTINGS])

    def test_get_uid_reads_the_mqtt_username(self):
        # The cloud login already stores the account id as 'u_<uid>', so no
        # extra request is needed.
        with patch.object(BambuCloud, "_get") as mock_get:
            self.assertEqual(self.cloud.get_uid(), "1234567890")
        mock_get.assert_not_called()

    def test_get_uid_falls_back_to_the_preference_api(self):
        cloud = BambuCloud("", "", "not-a-uid", "token")
        response = MagicMock()
        response.json.return_value = {"uid": 55, "name": "Some Creator"}
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(cloud.get_uid(), "55")
        mock_get.assert_called_once_with(BambuUrl.PREFERENCE)

    def test_get_uid_returns_none_when_unavailable(self):
        cloud = BambuCloud("", "", "", "token")
        with patch.object(BambuCloud, "_get", side_effect=PermissionError(403, "nope")):
            self.assertIsNone(cloud.get_uid())

    def test_get_uid_falls_back_when_login_could_not_read_username(self):
        # A non-JWT token with no usable preference response leaves the
        # username as None; get_uid must still reach the preference fallback.
        cloud = BambuCloud("", "", "", "token")
        cloud._username = None
        response = MagicMock()
        response.json.return_value = {"uid": 55, "name": "Some Creator"}
        with patch.object(BambuCloud, "_get", return_value=response) as mock_get:
            self.assertEqual(cloud.get_uid(), "55")
        mock_get.assert_called_once_with(BambuUrl.PREFERENCE)


if __name__ == "__main__":
    unittest.main()
