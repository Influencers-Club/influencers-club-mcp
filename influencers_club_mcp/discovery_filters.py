"""Typed discovery-filter schema shared by discover_creators / discover_creators_to_file /
find_similar_creators.

Mirrors the dashboard's v2 filter models (public_api/discovery_api/v2/serializers.py), which
are the source of truth; keep the two in sync when filters are added there. ``niche`` and
``sub_niche`` are left out: a label the API does not know matches nothing without an error,
and no tool here lists the labels.

Why a model instead of a free-form dict: every legal filter becomes a visible property in the
tool's JSON schema instead of prose, and ``extra="forbid"`` names a misspelled key at once.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal, Optional

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

__all__ = ["DiscoveryFilters", "coerce_filters", "renamed_values"]


# API v2 renamed many filters. A client that keeps an earlier copy of the tool schema still
# sends the v1 names, so both are read; only the v2 names are published.
_V2_BY_V1 = {
    "growth_percentage": "growth_percent", "min_pct": "min_percent", "language_abbr": "language_code",
    "number_of_followers": "followers_count", "number_of_subscribers": "followers_count",
    "followers": "followers_count", "subscriber_growth": "follower_growth", "average_likes": "avg_likes",
    "average_comments": "avg_comments", "average_views_for_reels": "avg_views_reels", "average_views": "median_plays",
    "average_video_downloads": "avg_downloads", "average_views_on_long_videos": "median_views_long",
    "average_views_on_shorts": "avg_views_shorts", "average_stream_views": "avg_stream_views",
    "average_stream_duration": "avg_stream_duration", "maximum_views_count": "peak_viewers",
    "video_count": "videos_count", "number_of_videos": "videos_count", "number_of_photos": "media_count",
    "number_of_likes": "likes_count", "shorts_percentage": "shorts_percent",
    "has_done_brand_deals": "has_brand_deals", "does_live_streaming": "is_streamer",
    "streams_live": "has_live_videos",
}


def renamed_values(v2_by_v1: dict[str, str]) -> BeforeValidator:
    """Read a value under its API v1 spelling too."""
    return BeforeValidator(lambda v: v2_by_v1.get(v, v) if isinstance(v, str) else v)


def _one_of(*allowed: Any) -> AfterValidator:
    """Check a plain field against its values. The description names them; they are not published
    as an enum, because some clients refuse a tool list whose schema holds an enum of numbers."""

    def check(v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip().lower()
            v = int(v) if v.isdigit() else v  # the API takes the number, not its text
        if v is not None and v not in allowed:
            raise ValueError(f"must be one of: {', '.join(map(str, allowed))}")
        return v

    return AfterValidator(check)


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def _read_v1_names(cls, data: Any) -> Any:
        """Null fields are dropped: one asks for nothing, so one that v2 removed is no error.
        A field sent under both names must carry one value: the later one would win unseen."""
        if not isinstance(data, dict):
            return data
        out: dict[str, Any] = {}
        for key, value in data.items():
            name = _V2_BY_V1.get(key, key)
            if value is None:
                continue
            if name in out and out[name] != value:
                raise ValueError(f"'{name}' was sent twice with different values, once as '{key}'; send it once")
            out[name] = value
        return out


# Common range sub-key aliases → the API's canonical {min, max}. Folded in before
# extra="forbid" runs, so a client sending {"gte": 50000} is remapped, not rejected.
_RANGE_ALIASES = {
    "min": "min", "gte": "min", "gt": "min", "minimum": "min",
    "max": "max", "lte": "max", "lt": "max", "maximum": "max",
}


class Range(_Base):
    min: Optional[float] = None
    max: Optional[float] = None

    @model_validator(mode="before")
    @classmethod
    def _fold_range_aliases(cls, data: Any) -> Any:
        """Accept gte/lte/gt/lt/minimum/maximum as aliases for min/max.

        Runs before field validation and extra='forbid', so aliased bounds are
        normalized rather than rejected. Truly unknown keys still fall through to
        extra='forbid'. Two aliases mapping to the same bound with different values
        is a caller error, raised with the offending keys named.
        """
        if not isinstance(data, dict):
            return data
        out: dict[str, Any] = {}
        for key, value in data.items():
            canon = _RANGE_ALIASES.get(key.lower(), key) if isinstance(key, str) else key
            if canon in out and out[canon] != value:
                raise ValueError(
                    f"range got conflicting bounds for '{canon}' via multiple aliases; "
                    f"use only 'min'/'max'."
                )
            out[canon] = value
        return out


class Growth(_Base):
    growth_percent: Optional[float] = None
    time_range_months: Annotated[Optional[int], _one_of(3, 6, 9, 12)] = Field(default=None, description="3, 6, 9 or 12")


class _Share(_Base):
    min_percent: Optional[float] = Field(default=None, description="Percent of the audience, 0-100. Default 1")


class AudienceGender(_Share):
    type: Optional[str] = None


class AudienceLocation(_Share):
    name: Optional[str] = Field(default=None, description="A country from get_audience_locations")
    type: Optional[str] = Field(default=None, description="Only country")


class AudienceAge(_Share):
    range_: Optional[str] = Field(default=None, alias="range")


class AudienceLanguage(_Share):
    language_code: Optional[str] = Field(default=None, description="From get_languages")


class AudienceSubInterest(_Base):
    name: str
    level: Literal["normal", "high", "very_high"] = Field(description="Minimum share of the audience")


class AudienceInterest(_Share):
    name: str = Field(description="From get_audience_interests")
    sub_interests: Optional[list[AudienceSubInterest]] = Field(
        default=None, description="Narrows the interest to any of its own sub_interests"
    )


class Audience(_Base):
    location: Optional[list[AudienceLocation]] = None
    gender: Optional[AudienceGender] = None
    language: Optional[list[AudienceLanguage]] = None
    age: Optional[list[AudienceAge]] = None
    interests: Optional[list[AudienceInterest]] = None
    credibility: Annotated[
        Optional[Literal["low", "normal", "best"]], renamed_values({"bad": "low", "good": "normal", "high": "best"})
    ] = Field(default=None, description="Minimum level. Instagram, TikTok")


# Keys accepted inside creator_has (kept as a mapping so the schema stays compact;
# unknown keys are rejected by the validator below with the valid set in the message).
CREATOR_HAS_KEYS = frozenset({
    "has_amazonaffiliates", "has_anchor", "has_applemusic", "has_bandcamp", "has_behance",
    "has_buymeacoffee", "has_cameo", "has_canva", "has_clubhouse", "has_community",
    "has_discord", "has_dribbble", "has_etsy", "has_facebook", "has_fiverr", "has_github",
    "has_gofundme", "has_goodreads", "has_instagram", "has_kakao", "has_kickstarter",
    "has_kofi", "has_linkedin", "has_linktree", "has_medium", "has_onlyfans", "has_patreon",
    "has_personal_website", "has_phone", "has_pinterest", "has_podcast", "has_redbubble", "has_shopify",
    "has_shopltk", "has_snapchat", "has_soundcloud", "has_spotify", "has_spring",
    "has_streamlabs", "has_substack", "has_telegram", "has_tiktok", "has_tumblr",
    "has_twitch", "has_twitter", "has_udemy", "has_viber", "has_vimeo", "has_vk",
    "has_weebly", "has_whatsApp", "has_wix", "has_youtube",
})


class DiscoveryFilters(_Base):
    """Every discovery filter. A filter that names platforms works only on those; the API refuses
    it on another one, before anything is charged."""

    # Profile
    location: Optional[list[str]] = Field(default=None, description="Names from get_locations")
    type: Optional[str] = Field(default=None, description="creator or business. Instagram, TikTok, YouTube, Twitter")
    gender: Optional[str] = None
    age_bracket: Optional[list[Literal["18-24", "25-34", "35-44", "45-60", "60+"]]] = Field(
        default=None, description="The creator's own age. Instagram, TikTok, YouTube"
    )
    profile_language: Optional[list[str]] = Field(default=None, description="language_code values from get_languages, such as en")
    is_verified: Optional[bool] = Field(default=None, description="Instagram, TikTok, YouTube, OnlyFans")
    exclude_private_profile: Optional[bool] = Field(default=None, description="Instagram, TikTok")

    # Reach / engagement
    followers_count: Optional[Range] = Field(
        default=None, description="Followers or subscribers. Every platform except OnlyFans"
    )
    engagement_percent: Optional[Range] = Field(
        default=None, description="2 means 2%. Instagram, TikTok, YouTube, Twitter"
    )
    follower_growth: Optional[Growth] = Field(default=None, description="Instagram, TikTok, YouTube")
    income: Optional[Range] = Field(default=None, description="Estimated USD over the last 90 days. Instagram, YouTube")
    posting_frequency: Optional[float] = Field(
        default=None, description="Minimum posts per month. Instagram, TikTok, YouTube"
    )

    # Averages
    avg_likes: Optional[Range] = Field(default=None, description="Instagram, TikTok, Twitter")
    avg_comments: Optional[Range] = Field(default=None, description="Instagram, TikTok")
    avg_views_reels: Optional[Range] = Field(default=None, description="Instagram")
    median_plays: Optional[Range] = Field(default=None, description="Plays per video. TikTok")
    avg_downloads: Optional[Range] = Field(default=None, description="TikTok")
    median_views_long: Optional[Range] = Field(default=None, description="Views per long video. YouTube")
    avg_views_shorts: Optional[Range] = Field(default=None, description="YouTube")
    avg_stream_views: Optional[Range] = Field(default=None, description="YouTube")
    avg_stream_duration: Optional[Range] = Field(default=None, description="Seconds. YouTube")
    avg_views_last_30_days: Optional[Range] = Field(default=None, description="Twitch")
    peak_viewers: Optional[Range] = Field(default=None, description="All-time peak. Twitch")

    # Content volume
    videos_count: Optional[Range] = Field(default=None, description="TikTok, YouTube")
    tweets_count: Optional[Range] = Field(default=None, description="Twitter")
    media_count: Optional[Range] = Field(default=None, description="Photos, videos and audio. OnlyFans")
    likes_count: Optional[Range] = Field(default=None, description="OnlyFans")
    reels_percent: Optional[Range] = Field(default=None, description="Instagram")
    shorts_percent: Optional[Range] = Field(default=None, description="YouTube")
    long_video_duration: Optional[Range] = Field(default=None, description="Seconds. YouTube")
    streamed_hours_last_30_days: Optional[Range] = Field(default=None, description="Twitch")
    streams_count_last_30_days: Optional[Range] = Field(default=None, description="Twitch")
    subscription_price: Optional[Range] = Field(default=None, description="USD per month. OnlyFans")

    # Recent activity: within this many days, or "any"
    last_post: Annotated[Optional[int | str], _one_of(90, 365, "any")] = Field(
        default=None, description="Days: 90, 365 or any. Instagram, TikTok, Twitter"
    )
    last_upload_long_video: Annotated[Optional[int | str], _one_of(90, 365, "any")] = Field(
        default=None, description="Days: 90, 365 or any. YouTube"
    )
    last_upload_short_video: Annotated[Optional[int | str], _one_of(90, 365, "any")] = Field(
        default=None, description="Days: 90, 365 or any. YouTube"
    )
    last_stream_upload: Annotated[Optional[int | str], _one_of(90, 180, 365, "any")] = Field(
        default=None, description="Days: 90, 180, 365 or any. YouTube"
    )
    most_recent_stream_date: Annotated[Optional[int | str], _one_of(30, 60, 90, "any")] = Field(
        default=None, description="Days: 30, 60, 90 or any. Twitch"
    )
    last_active: Annotated[Optional[int | str], _one_of(90, 365, "any")] = Field(
        default=None, description="Days: 90, 365 or any. OnlyFans"
    )

    # Keywords / content matching
    keywords_in_bio: Optional[list[str]] = Field(default=None, description="Instagram, TikTok, Twitter")
    exclude_keywords_in_bio: Optional[list[str]] = Field(default=None, description="Instagram, TikTok, Twitter, Twitch")
    keywords_in_captions: Optional[list[str]] = Field(default=None, description="Instagram")
    keywords_not_in_captions: Optional[list[str]] = Field(default=None, description="Instagram")
    video_description: Optional[list[str]] = Field(default=None, description="Phrases in it. TikTok")
    not_video_description: Optional[list[str]] = Field(default=None, description="TikTok")
    keywords_in_description: Optional[list[str]] = Field(
        default=None, description="Channel description. YouTube, Twitch"
    )
    keywords_not_in_description: Optional[list[str]] = Field(default=None, description="YouTube")
    keywords_in_video_description: Optional[list[str]] = Field(default=None, description="YouTube")
    keywords_not_in_video_description: Optional[list[str]] = Field(default=None, description="YouTube")
    keywords_in_video_titles: Optional[list[str]] = Field(default=None, description="YouTube")
    keywords_not_in_video_titles: Optional[list[str]] = Field(default=None, description="YouTube")
    keywords_in_tweets: Optional[list[str]] = Field(default=None, description="Twitter")
    keywords_not_in_tweets: Optional[list[str]] = Field(default=None, description="Twitter")
    hashtags: Optional[list[str]] = Field(default=None, description="Instagram, TikTok, YouTube, Twitter")
    not_hashtags: Optional[list[str]] = Field(default=None, description="Instagram, TikTok, YouTube, Twitter")
    topics: Optional[list[str]] = Field(default=None, description="Sub-topics from get_youtube_topics. YouTube")
    games_played: Optional[list[str]] = Field(default=None, description="Names from get_games. Twitch")

    # Links
    link_in_bio: Optional[list[str]] = Field(default=None, description="Instagram, TikTok, Twitter, Twitch")
    not_link_in_bio: Optional[list[str]] = Field(default=None, description="Instagram, TikTok, Twitter, Twitch")
    links_from_description: Optional[list[str]] = Field(default=None, description="YouTube")
    links_from_video_description: Optional[list[str]] = Field(default=None, description="YouTube")
    has_link_in_bio: Optional[bool] = None

    # Flags
    has_brand_deals: Optional[bool] = None
    promotes_affiliate_links: Optional[bool] = None
    has_merch: Optional[bool] = None
    is_streamer: Optional[bool] = Field(default=None, description="Streams on any platform")
    has_videos: Optional[bool] = Field(default=None, description="Instagram (reels), OnlyFans")
    has_live_videos: Optional[bool] = Field(default=None, description="Has streamed on YouTube. YouTube")
    has_shorts: Optional[bool] = Field(default=None, description="YouTube")
    has_podcast: Optional[bool] = Field(default=None, description="YouTube")
    has_community_posts: Optional[bool] = Field(default=None, description="YouTube")
    has_courses: Optional[bool] = Field(default=None, description="YouTube")
    has_membership: Optional[bool] = Field(default=None, description="YouTube")
    is_monetizing: Optional[bool] = Field(default=None, description="YouTube")
    is_twitch_partner: Optional[bool] = Field(default=None, description="Twitch")
    has_free_account: Optional[bool] = Field(default=None, description="OnlyFans")
    has_live_streams: Optional[bool] = Field(default=None, description="OnlyFans")

    # Cross-platform presence, e.g. {"has_linkedin": true}
    creator_has: Optional[dict[str, bool]] = None

    # Audience demographics
    audience: Optional[Audience] = Field(default=None, description="Instagram, TikTok, YouTube")

    # Housekeeping
    # A v1 filter; v2 takes it beside the filters, as nlp_keyword_search.
    ai_search: SkipJsonSchema[Optional[str]] = None
    exclude_handles: Optional[list[str]] = Field(default=None, max_length=10_000)
    exclude_role_based_emails: Optional[bool] = None

    # Customer-managed exclusion lists (see the exclusion-list tools). Only lists for the
    # searched platform apply — the API skips the rest without an error, so the discovery
    # tools verify the ids before searching.
    exclude_list: Optional[list[int]] = Field(
        default=None,
        description="IDs of exclusion lists to apply (from list_exclusion_lists; must belong to this platform).",
    )
    exclude_default_list: Optional[bool] = Field(
        default=None, description="Apply the team's default exclusion list for this platform."
    )
    exclude_all_lists: Optional[bool] = Field(
        default=None, description="Apply every exclusion list for this platform (the default and all specific lists)."
    )

    @field_validator("creator_has")
    @classmethod
    def _known_creator_has_keys(cls, v: dict[str, bool] | None) -> dict[str, bool] | None:
        if v:
            unknown = set(v) - CREATOR_HAS_KEYS
            if unknown:
                raise ValueError(
                    f"unknown creator_has key(s): {', '.join(sorted(unknown))}. "
                    f"Valid keys: {', '.join(sorted(CREATOR_HAS_KEYS))}"
                )
        return v


def coerce_filters(value: DiscoveryFilters | dict | str | None) -> dict[str, Any]:
    """Normalize the filters argument to a plain dict for the API.

    Accepts the validated model (normal path), a raw dict or JSON string (defensive —
    some clients stringify nested objects), or None. Unknown keys raise with the key
    named, never pass through silently.
    """
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError("filters must be a JSON object, e.g. {\"followers_count\": {\"min\": 50000}}")
        if value is None:  # the literal JSON string "null"
            return {}
    if isinstance(value, dict):
        value = DiscoveryFilters.model_validate(value)
    if not isinstance(value, DiscoveryFilters):
        # a JSON array/scalar, or any other non-object — never a valid filter set
        raise ValueError("filters must be a JSON object, e.g. {\"followers_count\": {\"min\": 50000}}")
    return value.model_dump(exclude_none=True, by_alias=True)
