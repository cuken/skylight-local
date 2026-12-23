from uuid import uuid4

from skylight_local.webapi import meals


async def test_thursday_dinner(client, web, bound, monkeypatch):
    source = {'id': str(uuid4()), 'name': 'Bean tacos'}

    async def lookup(path, params=None):
        if path == '/api/recipes':
            assert params == {'search': 'tacos', 'perPage': 20}
            return {'items': [source]}
        assert path == '/api/recipes/' + source['id']
        return source

    monkeypatch.setattr(meals, '_mealie_get', lookup)
    base = '/api/v1/meals'
    assert (await client.get(base + '/mealie?q=tacos')).status_code == 401
    assert (await client.get(base + '/mealie?q=tacos', headers=web)).json() == [source]
    pick = base + '/mealie/' + source['id']
    recipe = (await client.post(pick, headers=web)).json()
    assert (await client.post(pick, headers=web)).json()['id'] == recipe['id']
    category = (await client.post(base + '/categories', headers=web, json={'label': 'Dinner'})).json()
    day = '2026-09-10'
    body = dict(date=day, summary=source['name'], recipe_id=recipe['id'],
                meal_category_id=category['id'], request_id=str(uuid4()))
    for _ in range(2):
        response = await client.post(base + '/sittings', headers=web, json=body)
        assert response.status_code == 201, response.text
    sid = response.json()['sitting_id']
    await client.post(base + '/sittings', headers=web, json=dict(date=day, summary='Lunch'))
    async def frame_names():
        r = await client.get('/hq/meals/sittings', headers=bound[2], params={'date_min': day, 'date_max': day})
        return sorted(item['attributes']['summary'] for item in r.json()['data'] if day in item['attributes']['instances'])
    assert await frame_names() == ['Bean tacos', 'Lunch']
    monkeypatch.undo()
    monkeypatch.delenv('SKYLIGHT_MEALIE_TOKEN_FILE', raising=False)
    assert (await client.get(base + '/mealie?q=tacos', headers=web)).status_code == 503
    assert (await client.patch(f'{base}/sittings/{sid}', headers=web, json={'summary': 'Leftovers'})).status_code == 200
    assert await frame_names() == ['Leftovers', 'Lunch']
    assert (await client.get('/api/v1/recipes', headers=web)).json() == [recipe]
