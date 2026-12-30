"""Discovery endpoints of the Influencers.club API: creator search, similar
creators, audience overlap and the classifier lookups. Reached as ``client.discovery``.
Methods return the API's JSON body unchanged; filters arrive already validated."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from .api_paths import ROOT, ROOT_V2

if TYPE_CHECKING:
    from .api_client import InfluencersApiClient

DISCOVERY = f"{ROOT_V2}/discovery/"
CLASSIFIER = f"{DISCOVERY}classifier/"


def _lookup_params(search: Optional[str], offset: Optional[int], platform: Optional[str] = None) -> dict[str, str]:
    """Query parameters of a classifier lookup. Always asks for the API's largest page."""
    params = {"limit": "200"}
    if platform:
        params["platform"] = platform
    if search:
        params["search"] = search.strip()
    if offset is not None:
        params["offset"] = str(offset)
    return params


class DiscoveryApi:
    """Discovery operations, sent through the client that owns this object."""

    def __init__(self, client: InfluencersApiClient) -> None:
        self._client = client

    async def search(
        self,
        platform: str,
        filters: dict[str, Any],
        *,
        page: int,
        limit: int,
        sort_by: str,
        sort_order: str,
        nlp_keyword_search: Optional[str] = None,
        has_email: Optional[bool] = None,
    ) -> Any:
        """POST /discovery/ - one page of creators; costs credits per creator returned."""
        body: dict[str, Any] = {
            "platform": platform,
            "paging": {"limit": limit, "offset": page * limit},
            "sort": {"sort_by": sort_by, "sort_order": sort_order},
            "filters": filters,
        }
        if nlp_keyword_search:
            body["nlp_keyword_search"] = nlp_keyword_search
        if has_email is not None:
            body["has_email"] = has_email
        return await self._client.post(DISCOVERY, body)

    async def similar(
        self,
        platform: str,
        filter_key: str,
        filter_value: str,
        filters: dict[str, Any],
        *,
        page: int,
        limit: int,
        has_email: Optional[bool] = None,
    ) -> Any:
        """POST /discovery/creators/similar/ - creators similar to one reference creator."""
        body: dict[str, Any] = {
            "platform": platform,
            "filter_key": filter_key,
            "filter_value": filter_value,
            "paging": {"limit": limit, "offset": page * limit},
        }
        if filters:
            body["filters"] = filters
        if has_email is not None:
            body["has_email"] = has_email
        return await self._client.post(f"{DISCOVERY}creators/similar/", body)

    async def audience_overlap(self, platform: str, creators: list[str]) -> Any:
        """POST /creators/audience/overlap/ - shared audience of 2-10 creators."""
        return await self._client.post(f"{ROOT}/creators/audience/overlap/", {"platform": platform, "creators": creators})

    # -- classifier lookups (free) --------------------------------------------

    async def languages(self, search: Optional[str] = None, offset: Optional[int] = None) -> Any:
        """GET /discovery/classifier/languages/"""
        return await self._client.get(f"{CLASSIFIER}languages/", _lookup_params(search, offset))

    async def locations(self, platform: str, search: Optional[str] = None, offset: Optional[int] = None) -> Any:
        """GET /discovery/classifier/creator-locations/"""
        return await self._client.get(f"{CLASSIFIER}creator-locations/", _lookup_params(search, offset, platform))

    async def youtube_topics(self) -> Any:
        """GET /discovery/classifier/youtube-topics/ - the whole set, never paged."""
        return await self._client.get(f"{CLASSIFIER}youtube-topics/")

    async def games(self, search: Optional[str] = None, offset: Optional[int] = None) -> Any:
        """GET /discovery/classifier/twitch-games/"""
        return await self._client.get(f"{CLASSIFIER}twitch-games/", _lookup_params(search, offset))

    async def audience_interests(self, platform: str, search: Optional[str] = None, offset: Optional[int] = None) -> Any:
        """GET /discovery/classifier/audience-interests/"""
        return await self._client.get(f"{CLASSIFIER}audience-interests/", _lookup_params(search, offset, platform))

    async def audience_locations(self, platform: str, search: Optional[str] = None, offset: Optional[int] = None) -> Any:
        """GET /discovery/classifier/audience-locations/"""
        return await self._client.get(f"{CLASSIFIER}audience-locations/", _lookup_params(search, offset, platform))