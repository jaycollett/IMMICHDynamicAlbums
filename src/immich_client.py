"""
Immich API client for managing albums and searching assets.
"""
import logging
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Set
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


logger = logging.getLogger(__name__)

# Default client-wide request ceiling. The public edge (HAProxy) answers 429
# once a source IP passes 300 requests in a 10s window, i.e. 30 req/s.
DEFAULT_MAX_REQUESTS_PER_SECOND = 25.0

# Immich caps search page size at 1000 (validated server-side since v4).
MAX_SEARCH_PAGE_SIZE = 1000

# Hard stop for one search. 10,000 pages of 1000 is ten million assets, far
# past any real library, so hitting it means the server is misbehaving.
MAX_SEARCH_PAGES = 10_000

# (connect, read) timeout applied when a caller does not pass one.
DEFAULT_TIMEOUT = (10, 120)

# Retry pacing for 429s: never retry sooner than this unless the server's
# Retry-After says so, and never wait longer than the cap on a Retry-After.
MIN_RETRY_BACKOFF_SECONDS = 4.0
MAX_RETRY_AFTER_SECONDS = 60.0


class _RateLimiter:
    """Thread-safe limiter that spaces requests at least 1/rate seconds apart."""

    def __init__(self, max_per_second: float):
        self.interval = 1.0 / max_per_second if max_per_second > 0 else 0.0
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def wait(self) -> None:
        if self.interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self.interval
        delay = slot - now
        if delay > 0:
            time.sleep(delay)


class _PacedHTTPAdapter(HTTPAdapter):
    """
    HTTPAdapter that waits on a shared rate limiter before every request and
    applies DEFAULT_TIMEOUT when the caller gave none.
    """

    def __init__(self, limiter: _RateLimiter, **kwargs: Any):
        self._limiter = limiter
        super().__init__(**kwargs)

    def send(self, request, **kwargs):  # type: ignore[override]
        # requests always passes timeout (None when unset), so setdefault
        # would never apply; replace None explicitly.
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = DEFAULT_TIMEOUT
        self._limiter.wait()
        return super().send(request, **kwargs)


class _PacedRetry(Retry):
    """
    Retry that waits at least MIN_RETRY_BACKOFF_SECONDS between attempts
    (stock urllib3 retries the first time immediately), caps Retry-After at
    MAX_RETRY_AFTER_SECONDS, and then queues on the shared rate limiter so
    retried requests count toward the same request budget.
    """

    limiter: Optional[_RateLimiter] = None

    def new(self, **kw: Any) -> "_PacedRetry":
        retry = super().new(**kw)
        retry.limiter = self.limiter
        return retry  # type: ignore[return-value]

    def retry_delay(self, response: Any = None) -> float:
        """Seconds to wait before the next attempt."""
        if self.respect_retry_after_header and response is not None:
            retry_after = self.get_retry_after(response)
            if retry_after is not None:
                return max(0.0, min(retry_after, MAX_RETRY_AFTER_SECONDS))
        return max(MIN_RETRY_BACKOFF_SECONDS, self.get_backoff_time())

    def sleep(self, response: Any = None) -> None:
        delay = self.retry_delay(response)
        if delay > 0:
            time.sleep(delay)
        if self.limiter is not None:
            self.limiter.wait()


def _build_retry(limiter: Optional[_RateLimiter] = None) -> Retry:
    """
    Retry policy for rate-limited responses only.

    429 is retried for every method: HAProxy rejects the request before it
    reaches Immich, so a retried POST cannot double-apply. Retry-After is
    honored when present (capped at 60s); otherwise waits are 4, 4, 8, 16,
    32s, which outlasts the edge's 10s counting window. Connection and read
    errors keep the previous no-retry behavior. After the last attempt the 429
    response is returned so raise_for_status() raises as before.
    """
    retry = _PacedRetry(
        total=None,
        connect=0,
        read=0,
        other=0,
        status=5,
        status_forcelist=(429,),
        allowed_methods=None,
        backoff_factor=2.0,
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    retry.limiter = limiter
    return retry


def _date_range(after: Optional[str], before: Optional[str]) -> Dict[str, str]:
    """Build an inclusive DateFilter ({"gte": ..., "lte": ...})."""
    date_filter: Dict[str, str] = {}
    if after:
        date_filter["gte"] = after
    if before:
        date_filter["lte"] = before
    return date_filter


class ImmichClient:
    """Client for interacting with Immich API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        max_requests_per_second: float = DEFAULT_MAX_REQUESTS_PER_SECOND,
    ):
        """
        Initialize the Immich client.

        Args:
            base_url: Immich API base URL (e.g., https://immich.example.com/api)
            api_key: API key for authentication
            max_requests_per_second: Ceiling on request rate across all threads
                sharing this client. 0 disables pacing.
        """
        self.base_url = base_url.rstrip('/')
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-api-key": api_key,
        }
        self.session = requests.Session()
        # Larger connection pool for parallel processing; every request is
        # paced and 429s are retried with backoff (see _build_retry).
        self._rate_limiter = _RateLimiter(max_requests_per_second)
        adapter = _PacedHTTPAdapter(
            self._rate_limiter,
            pool_connections=50,
            pool_maxsize=50,
            max_retries=_build_retry(self._rate_limiter),
        )
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)
        self.session.headers.update(self.headers)
        self._user_cache = None

    def get_my_user(self) -> Dict:
        """Get current user information."""
        if self._user_cache is None:
            url = f"{self.base_url}/users/me"
            response = self.session.get(url)
            response.raise_for_status()
            self._user_cache = response.json()
        return self._user_cache

    def get_all_users(self) -> List[Dict]:
        """
        Get all users on the server.

        Returns:
            List of user dicts with id, email, name, etc.
        """
        url = f"{self.base_url}/users"
        response = self.session.get(url)
        response.raise_for_status()
        return response.json()

    def get_all_people(self) -> List[Dict]:
        """
        Get all people (faces) from the server.

        GET /people is paginated (500 per page by default); follows
        hasNextPage until the last page so no person is dropped. Also stops
        on an empty page or once `total` people have been read.

        Returns:
            List of people dicts with id, name, etc.
        """
        url = f"{self.base_url}/people"
        people: List[Dict] = []
        page = 1
        while True:
            response = self.session.get(url, params={"page": page, "size": 1000})
            response.raise_for_status()
            data = response.json()
            batch = data.get("people", [])
            people.extend(batch)
            total = data.get("total")
            if not batch or not data.get("hasNextPage"):
                break
            if isinstance(total, int) and len(people) >= total:
                break
            page += 1
        return people

    def get_asset_metadata(self, asset_id: str) -> Dict:
        """
        Fetch full metadata for a single asset.

        Args:
            asset_id: ID of the asset to fetch

        Returns:
            Dict with asset metadata including exifInfo, fileCreatedAt, etc.
        """
        url = f"{self.base_url}/assets/{asset_id}"
        response = self.session.get(url)
        response.raise_for_status()
        return response.json()

    def _iter_search_assets(
        self, search_filter: Dict[str, Any], page_size: int = MAX_SEARCH_PAGE_SIZE
    ) -> Iterator[Dict]:
        """
        Yield every asset matching a v4 search filter, following nextCursor
        until the server stops returning one.

        Trashed assets are excluded (trashedAt is null) unless the caller's
        filter sets trashedAt itself. The legacy search excluded trash by
        default; the v4 filter search does not.

        Args:
            search_filter: SearchFilter object for POST /search/metadata
            page_size: Results per request (capped at 1000 by the server)

        Yields:
            Asset dicts from each page's items
        """
        url = f"{self.base_url}/search/metadata"
        size = max(1, min(page_size, MAX_SEARCH_PAGE_SIZE))
        search_filter = {"trashedAt": {"eq": None}, **search_filter}
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        page_num = 1

        while True:
            payload: Dict[str, Any] = {"size": size, "filter": search_filter}
            if cursor:
                payload["cursor"] = cursor

            logger.debug(f"Searching assets: page {page_num}, payload: {payload}")
            response = self.session.post(url, json=payload)
            response.raise_for_status()
            assets = response.json().get("assets", {})

            items = assets.get("items", [])
            yield from items

            next_cursor = assets.get("nextCursor")
            if not next_cursor or not items:
                return
            if next_cursor in seen_cursors:
                raise RuntimeError(
                    f"Immich search returned a cursor it already returned (page {page_num}); "
                    "stopping to avoid an infinite loop"
                )
            if page_num >= MAX_SEARCH_PAGES:
                raise RuntimeError(
                    f"Immich search exceeded {MAX_SEARCH_PAGES} pages; stopping. "
                    "The server keeps returning a nextCursor, which suggests a paging bug."
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            page_num += 1

    def search_assets(
        self,
        taken_after: Optional[str] = None,
        taken_before: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        is_favorite: Optional[bool] = None,
        asset_types: Optional[List[str]] = None,
        camera_make: Optional[str] = None,
        camera_model: Optional[str] = None,
        include_people_ids: Optional[List[str]] = None,
        page_size: int = 1000,
        default_to_image: bool = True,
    ) -> Set[str]:
        """
        Search for assets by metadata.

        Args:
            taken_after: ISO 8601 timestamp for earliest taken date
            taken_before: ISO 8601 timestamp for latest taken date
            created_after: ISO 8601 timestamp for earliest created date
            created_before: ISO 8601 timestamp for latest created date
            is_favorite: Filter by favorite status
            asset_types: List of asset types to include (e.g., ["IMAGE", "VIDEO"]).
                        Pass empty list or None to fetch all types.
            camera_make: Filter by camera make
            camera_model: Filter by camera model
            include_people_ids: List of person IDs (assets must have at least one of these people)
            page_size: Number of results per page
            default_to_image: If True and asset_types is None, default to ["IMAGE"] for
                            backward compatibility. Set to False to fetch all types when None.

        Returns:
            Set of asset IDs matching the criteria
        """
        asset_ids = set()

        # Handle asset_types default
        filter_by_type = True
        if asset_types is None:
            if default_to_image:
                # Backward compatibility: default to IMAGE only
                asset_types = ["IMAGE"]
            else:
                # New behavior: fetch all types, no filtering
                filter_by_type = False
                asset_types = []  # Empty list for logging only

        # Immich v4: filters go in the `filter` object. The deprecated
        # top-level fields (takenAfter, personIds, ...) still validate, but
        # they cannot be combined with `cursor` and never return a
        # nextCursor, so results would stop at the first page.
        search_filter: Dict[str, Any] = {}

        # Date filters (gte/lte match the old inclusive After/Before semantics)
        if taken_after or taken_before:
            search_filter["takenAt"] = _date_range(taken_after, taken_before)
        if created_after or created_before:
            search_filter["createdAt"] = _date_range(created_after, created_before)

        # Add favorite filter
        if is_favorite is not None:
            search_filter["isFavorite"] = {"eq": is_favorite}

        # Add camera filters
        if camera_make:
            search_filter["make"] = {"eq": camera_make}
        if camera_model:
            search_filter["model"] = {"eq": camera_model}

        # Add people filter
        # IMPORTANT: personIds uses AND logic ("all"): multiple IDs = assets
        # with ALL of those people (not ANY). Example: [id1, id2] returns
        # assets with person1 AND person2. For OR logic (ANY person), use
        # explicit OR conditions which make separate API calls.
        if include_people_ids:
            search_filter["personIds"] = {"all": list(include_people_ids)}

        for asset in self._iter_search_assets(search_filter, page_size):
            # Filter by asset types (if specified)
            asset_type = (asset.get("type") or "").upper()
            if filter_by_type:
                if asset_type in asset_types:
                    asset_ids.add(asset["id"])
                else:
                    logger.debug(f"Skipping asset {asset.get('id')} (type: {asset_type}, wanted: {asset_types})")
            else:
                # No type filtering - include all
                asset_ids.add(asset["id"])

        if filter_by_type and asset_types:
            asset_type_str = ", ".join(asset_types)
            logger.info(f"Found {len(asset_ids)} assets ({asset_type_str}) matching criteria")
        else:
            logger.info(f"Found {len(asset_ids)} assets (all types) matching criteria")
        return asset_ids

    def list_albums(self) -> List[Dict]:
        """List all albums."""
        url = f"{self.base_url}/albums"
        response = self.session.get(url)
        response.raise_for_status()
        return response.json()

    def find_album_by_name(self, album_name: str) -> Optional[Dict]:
        """
        Find an album by name.

        Args:
            album_name: Name of the album to find

        Returns:
            Album dict if found, None otherwise
        """
        albums = self.list_albums()
        for album in albums:
            if album.get("albumName") == album_name:
                # Fetch full album details (list_albums doesn't include albumUsers)
                album_id = album.get("id")
                if album_id:
                    url = f"{self.base_url}/albums/{album_id}"
                    response = self.session.get(url)
                    response.raise_for_status()
                    return response.json()
                return album
        return None

    def create_album(
        self,
        album_name: str,
        description: Optional[str] = None,
        asset_ids: Optional[List[str]] = None,
        share_user_ids: Optional[List[str]] = None,
    ) -> Dict:
        """
        Create a new album.

        Args:
            album_name: Name for the new album
            description: Optional description
            asset_ids: Optional initial asset IDs to add
            share_user_ids: Optional list of user IDs to share album with (as viewers)

        Returns:
            Created album dict
        """
        me = self.get_my_user()
        url = f"{self.base_url}/albums"

        # Build album payload
        payload: Dict[str, Any] = {
            "albumName": album_name,
        }

        # Add other users as viewers (owner is implicit, don't include in albumUsers)
        if share_user_ids:
            album_users = []
            for user_id in share_user_ids:
                # Skip owner (they're automatically the owner, can't be in albumUsers)
                if user_id != me["id"]:
                    album_users.append({"userId": user_id, "role": "viewer"})

            # Only add albumUsers if there are other users to share with
            if album_users:
                payload["albumUsers"] = album_users

        if description:
            payload["description"] = description

        if asset_ids:
            payload["assetIds"] = asset_ids

        # Log album creation
        if share_user_ids:
            other_users_count = len([uid for uid in share_user_ids if uid != me["id"]])
            if other_users_count > 0:
                logger.info(f"Creating album '{album_name}' shared with {other_users_count} user(s)")
            else:
                logger.info(f"Creating album: {album_name}")
        else:
            logger.info(f"Creating album: {album_name}")

        response = self.session.post(url, json=payload)
        response.raise_for_status()
        return response.json()

    @staticmethod
    def plan_album_sharing(album: Dict, share_user_ids: List[str]) -> Dict[str, List[str]]:
        """
        Work out which sharing changes an album needs.

        A desired user counts as already shared if they hold any role on the
        album (viewer, editor or owner), so editors are never demoted. The
        album owner is never part of the desired set. Only viewers who are no
        longer desired are removed; editors set by hand are left alone.

        Args:
            album: Album dict containing albumUsers
            share_user_ids: User IDs that should have access

        Returns:
            {"add": [...], "remove": [...]} with sorted user IDs
        """
        roles = {
            entry["user"]["id"]: entry.get("role")
            for entry in album.get("albumUsers", [])
        }
        owners = {uid for uid, role in roles.items() if role == "owner"}
        desired = set(share_user_ids) - owners
        return {
            "add": sorted(uid for uid in desired if uid not in roles),
            "remove": sorted(
                uid for uid, role in roles.items()
                if role == "viewer" and uid not in desired
            ),
        }

    def update_album_sharing(self, album_id: str, share_user_ids: List[str]) -> Optional[Dict]:
        """
        Update sharing settings for an existing album.

        Immich's album update body (PATCH /albums/{id}) has no albumUsers
        field and silently drops it, so sharing is changed through the
        album-user endpoints instead. See plan_album_sharing for the rules.

        Args:
            album_id: ID of the album to update
            share_user_ids: List of user IDs to share album with (as viewers)

        Returns:
            Updated album dict if successful, None if failed
        """
        me = self.get_my_user()
        album_url = f"{self.base_url}/albums/{album_id}"
        desired = [uid for uid in share_user_ids if uid != me["id"]]

        try:
            response = self.session.get(album_url)
            response.raise_for_status()
            plan = self.plan_album_sharing(response.json(), desired)
            logger.debug(
                f"Updating album {album_id} sharing: add {len(plan['add'])}, "
                f"remove {len(plan['remove'])}"
            )

            if plan["add"]:
                response = self.session.put(
                    f"{album_url}/users",
                    json={"albumUsers": [{"userId": uid, "role": "viewer"} for uid in plan["add"]]},
                )
                response.raise_for_status()
            for uid in plan["remove"]:
                response = self.session.delete(f"{album_url}/user/{uid}")
                response.raise_for_status()

            response = self.session.get(album_url)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as e:
            logger.warning(f"Failed to update album sharing: {e}")
            return None

    def has_sharing_changed(self, album: Dict, desired_user_ids: List[str]) -> bool:
        """
        Check if album sharing differs from desired state.

        Args:
            album: Album dict containing current albumUsers
            desired_user_ids: List of user IDs that should have access

        Returns:
            True if sharing needs to be updated, False otherwise
        """
        plan = self.plan_album_sharing(album, desired_user_ids)
        return bool(plan["add"] or plan["remove"])

    def add_assets_to_album(self, album_id: str, asset_ids: Set[str], chunk_size: int = 500) -> Set[str]:
        """
        Add assets to an album.

        Immich answers with one result per ID. Only IDs that were added, or
        were already in the album (error "duplicate"), are returned; every
        other failure is logged and left out so callers do not record it as
        a member.

        Args:
            album_id: ID of the album
            asset_ids: Set of asset IDs to add
            chunk_size: Number of assets to add per request

        Returns:
            Set of asset IDs that are now in the album
        """
        if not asset_ids:
            logger.debug(f"No assets to add to album {album_id}")
            return set()

        url = f"{self.base_url}/albums/{album_id}/assets"
        asset_list = list(asset_ids)
        in_album: Set[str] = set()

        # Process in chunks
        for i in range(0, len(asset_list), chunk_size):
            chunk = asset_list[i:i + chunk_size]
            payload = {"ids": chunk}

            logger.info(f"Adding {len(chunk)} assets to album {album_id}")
            response = self.session.put(url, json=payload)
            response.raise_for_status()
            in_album |= self._ids_in_album(response.json(), chunk, album_id)

        return in_album

    @staticmethod
    def _ids_in_album(results: Any, chunk: List[str], album_id: str) -> Set[str]:
        """Pick the IDs that ended up in the album from a BulkIdResponseDto list."""
        if not isinstance(results, list):
            logger.warning(
                f"Unexpected add-assets response for album {album_id}; "
                f"not recording {len(chunk)} assets as members"
            )
            return set()

        ok: Set[str] = set()
        failures: Dict[str, List[str]] = {}
        for result in results:
            asset_id = result.get("id")
            if not asset_id:
                continue
            if result.get("success") or result.get("error") == "duplicate":
                ok.add(asset_id)
            else:
                failures.setdefault(result.get("error") or "unknown", []).append(asset_id)

        missing = set(chunk) - ok - {aid for ids in failures.values() for aid in ids}
        if missing:
            failures.setdefault("no_result", []).extend(sorted(missing))
        for reason, ids in failures.items():
            logger.warning(
                f"Failed to add {len(ids)} assets to album {album_id} ({reason}): "
                f"{', '.join(ids[:10])}{' ...' if len(ids) > 10 else ''}"
            )
        return ok

    def remove_assets_from_album(self, album_id: str, asset_ids: Set[str], chunk_size: int = 500) -> None:
        """
        Remove assets from an album.

        Args:
            album_id: ID of the album
            asset_ids: Set of asset IDs to remove
            chunk_size: Number of assets to remove per request
        """
        if not asset_ids:
            logger.debug(f"No assets to remove from album {album_id}")
            return

        url = f"{self.base_url}/albums/{album_id}/assets"
        asset_list = list(asset_ids)

        # Process in chunks
        for i in range(0, len(asset_list), chunk_size):
            chunk = asset_list[i:i + chunk_size]
            payload = {"ids": chunk}

            logger.info(f"Removing {len(chunk)} assets from album {album_id}")
            response = self.session.delete(url, json=payload)
            response.raise_for_status()

            time.sleep(0.1)  # Be nice to the API

    def get_album_assets(self, album_id: str) -> Set[str]:
        """
        Get all asset IDs in an album.

        Immich v4 album responses no longer embed the asset list, so this
        searches by album ID and follows the cursor across pages.

        Args:
            album_id: ID of the album

        Returns:
            Set of asset IDs in the album
        """
        return {
            asset["id"]
            for asset in self._iter_search_assets({"albumIds": {"any": [album_id]}})
        }
