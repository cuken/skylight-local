"""
The shared conditional-GET helper (#22).

Two layers: the pure functions, and then the same guarantees asserted through
every router that uses them — because the whole point of consolidating was that
the copies had drifted, and only an end-to-end check catches a router that
quietly stops using the shared helper.
"""
import pytest

from skylight_local.http_cache import etag_for

#: Every endpoint that answers a conditional GET. If you add one, add it here.
CONDITIONAL_ENDPOINTS = [
    "/hq/chores",
    "/hq/rewards",
    "/hq/reward_points",
    "/hq/meals/categories",
    "/hq/meals/recipes",
    "/hq/calendar_events",
    "/hq/calendar_events/countdowns",
]


# ---- the helper itself ------------------------------------------------------

def test_etag_is_stable_across_key_ordering():
    """
    Dict ordering must not change the tag, or an unrelated refactor of how a
    document is assembled would invalidate every client's cache.
    """
    assert etag_for({"a": 1, "b": 2}) == etag_for({"b": 2, "a": 1})


def test_etag_changes_when_content_changes():
    assert etag_for({"a": 1}) != etag_for({"a": 2})
    assert etag_for({"data": []}) != etag_for({"data": [{}]})


def test_etag_is_a_quoted_token():
    tag = etag_for({"a": 1})
    assert tag.startswith('"') and tag.endswith('"')
    assert len(tag) == 34                      # 32 hex chars plus the quotes


def test_etag_survives_values_json_cannot_encode():
    """
    `default=str` is load-bearing: several documents carry datetimes, and a
    helper that raised on them would take the endpoint down rather than skip
    the cache.
    """
    import datetime as dt
    assert etag_for({"when": dt.datetime(2026, 8, 7, 12, 0)})


# ---- the guarantees, through every router ----------------------------------

@pytest.mark.parametrize("path", CONDITIONAL_ENDPOINTS)
async def test_repeat_request_is_304(client, bound, path):
    _n, _t, hdr = bound
    first = await client.get(path, headers=hdr)
    assert first.status_code == 200, first.text
    tag = first.headers["etag"]

    again = await client.get(path, headers={**hdr, "If-None-Match": tag})
    assert again.status_code == 304
    assert again.content == b""
    # RFC 9110 §15.4.5: a 304 must carry the validator it matched, or a cache
    # cannot tell which stored representation was just revalidated.
    assert again.headers["etag"] == tag


@pytest.mark.parametrize("path", CONDITIONAL_ENDPOINTS)
async def test_weak_validator_still_matches(client, bound, path):
    """
    If-None-Match uses the *weak* comparison function, so `W/"x"` matches `"x"`.

    `rewards` did not do this before #22 — it compared the raw header tokens —
    so a client that sent a weak validator got a full 200 from rewards and a
    304 from everything else. This is the divergence consolidating fixed.
    """
    _n, _t, hdr = bound
    tag = (await client.get(path, headers=hdr)).headers["etag"]
    r = await client.get(path, headers={**hdr, "If-None-Match": f"W/{tag}"})
    assert r.status_code == 304


@pytest.mark.parametrize("path", CONDITIONAL_ENDPOINTS)
async def test_wildcard_matches(client, bound, path):
    """`*` means "any current representation". `rewards` ignored it too."""
    _n, _t, hdr = bound
    r = await client.get(path, headers={**hdr, "If-None-Match": "*"})
    assert r.status_code == 304


@pytest.mark.parametrize("path", CONDITIONAL_ENDPOINTS)
async def test_a_non_matching_tag_gets_a_full_response(client, bound, path):
    _n, _t, hdr = bound
    r = await client.get(path, headers={**hdr, "If-None-Match": '"not-the-tag"'})
    assert r.status_code == 200
    assert r.content


@pytest.mark.parametrize("path", CONDITIONAL_ENDPOINTS)
async def test_a_tag_in_a_list_of_candidates_matches(client, bound, path):
    """A client may offer several stored validators in one header."""
    _n, _t, hdr = bound
    tag = (await client.get(path, headers=hdr)).headers["etag"]
    r = await client.get(
        path, headers={**hdr, "If-None-Match": f'"stale-one", W/"stale-two", {tag}'})
    assert r.status_code == 304


@pytest.mark.parametrize("path", CONDITIONAL_ENDPOINTS)
async def test_the_tag_describes_the_body_that_was_sent(client, bound, path):
    """
    The helper hashes and returns the *same* rendering. If it ever hashed one
    serialisation and sent another, a tag could stay equal while the bytes
    changed — a cache-poisoning bug that no amount of 304 testing would find.
    """
    _n, _t, hdr = bound
    r = await client.get(path, headers=hdr)
    assert r.headers["etag"] == etag_for(r.json())


# The list endpoints are keyed by frame name, so they can't join the
# parametrised sweep above — but they use the same helper and owe the same
# guarantees.

async def test_lists_endpoints_honour_the_same_rules(client, bound):
    name, _t, hdr = bound
    path = f"/hq/frames/{name}/lists"

    first = await client.get(path, headers=hdr)
    assert first.status_code == 200, first.text
    tag = first.headers["etag"]

    assert (await client.get(
        path, headers={**hdr, "If-None-Match": tag})).status_code == 304
    assert (await client.get(
        path, headers={**hdr, "If-None-Match": f"W/{tag}"})).status_code == 304
    assert (await client.get(
        path, headers={**hdr, "If-None-Match": "*"})).status_code == 304
    assert (await client.get(
        path, headers={**hdr, "If-None-Match": '"nope"'})).status_code == 200
    assert tag == etag_for(first.json())
