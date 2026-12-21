"""
The real client posts FORM-ENCODED bodies, not JSON.

Its Retrofit interface is @FormUrlEncoded. Every write endpoint here was
originally written against `request.json()` and 500'd on contact with the real
device, while the whole suite passed — because every other test posts JSON.

These tests post the way the device actually does.
"""
import pytest


async def test_create_category_form_encoded(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr,
                          data={"label": "Alex", "color": "#6E9BE0"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["label"] == "Alex"


async def test_form_booleans_arrive_as_strings(client, bound):
    """`"false"` assigned to a Boolean column raises TypeError; it must coerce."""
    name, _t, hdr = bound
    r = await client.put(f"/hq/frames/{name}/settings", headers=hdr,
                         data={"shade_weekends": "false", "dim_past_events": "true"})
    assert r.status_code == 200, r.text
    a = r.json()["data"]["attributes"]
    assert a["shade_weekends"] is False
    assert a["dim_past_events"] is True


async def test_form_integers_coerce(client, bound):
    name, _t, hdr = bound
    r = await client.put(f"/hq/frames/{name}/settings", headers=hdr,
                         data={"brightness": "180", "schedule_view_days": "5"})
    assert r.status_code == 200, r.text
    a = r.json()["data"]["attributes"]
    assert a["brightness"] == 180
    assert a["schedule_view_days"] == 5


async def test_category_form_boolean(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr,
                          data={"label": "Kid", "selected_for_chore_chart": "false"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["selected_for_chore_chart"] is False


@pytest.mark.parametrize("path,payload", [
    ("/hq/categories", {"label": "X"}),
])
async def test_empty_body_is_422_not_500(client, bound, path, payload):
    """A missing body must fail validation, never crash the parser."""
    _n, _t, hdr = bound
    r = await client.post(path, headers=hdr)
    assert r.status_code in (422, 400), f"got {r.status_code}: {r.text[:200]}"


async def test_json_still_works(client, bound):
    """Form support must not break JSON clients."""
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr, json={"label": "JsonKid"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["label"] == "JsonKid"


async def test_updates_accept_put_as_well_as_patch(client, bound):
    """
    The real client sends PUT where REST convention suggests PATCH.
    Observed: PUT /hq/categories/1 -> 501 while only PATCH was registered.
    """
    _n, _t, hdr = bound
    cid = (await client.post("/hq/categories", headers=hdr,
                             data={"label": "VerbTest"})).json()["data"]["id"]
    r = await client.put(f"/hq/categories/{cid}", headers=hdr, data={"label": "ViaPut"})
    assert r.status_code == 200, f"client uses PUT here: {r.status_code}"
    assert r.json()["data"]["attributes"]["label"] == "ViaPut"

    r = await client.patch(f"/hq/categories/{cid}", headers=hdr, data={"label": "ViaPatch"})
    assert r.status_code == 200, "PATCH must keep working too"


async def test_nested_list_item_routes(client, bound):
    """
    The client addresses items through their list, not the flat /hq/list_items
    the schemas implied. Observed 2026-08-07: POST to the nested path was 501.
    """
    name, _t, hdr = bound
    lid = (await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                             data={"label": "Groceries", "kind": "shopping"})
           ).json()["data"]["id"]

    r = await client.post(f"/hq/frames/{name}/lists/{lid}/list_items",
                          headers=hdr, data={"label": "Milk"})
    assert r.status_code == 200, f"nested create: {r.status_code} {r.text[:200]}"
    iid = r.json()["data"]["id"]
    assert r.json()["data"]["attributes"]["label"] == "Milk"

    r = await client.put(f"/hq/frames/{name}/lists/{lid}/list_items/{iid}",
                         headers=hdr, data={"status": "completed"})
    assert r.status_code == 200, f"nested update: {r.status_code}"
    assert r.json()["data"]["attributes"]["status"] == "completed"

    r = await client.delete(f"/hq/frames/{name}/lists/{lid}/list_items/{iid}")
    assert r.status_code == 401  # auth still enforced
    r = await client.delete(f"/hq/frames/{name}/lists/{lid}/list_items/{iid}",
                            headers=hdr)
    assert r.status_code == 200, f"nested delete: {r.status_code}"

    items = (await client.get(f"/hq/frames/{name}/lists/{lid}", headers=hdr)
             ).json().get("included", [])
    assert not [i for i in items if i.get("type") == "list_item"]


async def test_flat_list_item_routes_still_work(client, bound):
    name, _t, hdr = bound
    lid = (await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                             data={"label": "Flat", "kind": "to_do"})
           ).json()["data"]["id"]
    r = await client.post("/hq/list_items", headers=hdr,
                          data={"list_id": lid, "label": "Task"})
    assert r.status_code == 200
    iid = r.json()["data"]["id"]
    assert (await client.delete(f"/hq/list_items/{iid}", headers=hdr)).status_code == 200
