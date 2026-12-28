"""Isolated unit & API regression tests for Affiliate Hot-Product Tracker + UGC Studio."""
import atexit
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

_TEST_HOME = tempfile.mkdtemp(prefix='muse-affiliate-test-')
atexit.register(lambda: shutil.rmtree(_TEST_HOME, ignore_errors=True))
os.environ['MUSE2API_HOME'] = _TEST_HOME
os.environ['MUSE2API_KEY'] = 'sk-test-affiliate-admin-key-0123456789'
os.environ['MUSE2API_COOKIE_KEY'] = Fernet.generate_key().decode()
os.environ['MUSE2API_COOKIE_KEY_FILE'] = ''
os.environ['MUSE2API_LEDGER_INITIALIZE'] = '1'

import app
from affiliate_ugc import UgcPlanRequest, fallback_ugc_plan, parse_ai_ugc_plan, ugc_dialogue_brief


class AffiliateUgcTests(unittest.TestCase):
    def test_shopee_link_gallery_and_export_access(self):
        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        user = client.post('/admin/users', headers=admin, json={'label': 'Gallery test'}).json()
        headers = {'Authorization': 'Bearer ' + user['api_key']}
        endpoint = '/v1/affiliate/shopee/'
        link = {'url': 'https://shopee.vn/Den-LED-i.123.456?tracking=discard'}
        self.assertEqual(client.post(endpoint+'resolve', json=link).status_code, 401)
        self.assertEqual(client.post(endpoint+'resolve', headers=headers, json={'url':'https://shopee.vn.evil.com/product/1/2'}).status_code,422)
        clip = 'https://down-tx-vn.vod.susercontent.com/api/v4/clip.mp4'
        item = dict(shopid=123,itemid=456,name='Đèn LED',image='abc',images=['abc','def','https://invalid.com/test'],
                    video_info_list=[{'formats':[{'url':clip}]}])
        response = client.post('/v1/affiliate/products/import-shopee',headers=headers,json={'content':json.dumps(item)})
        self.assertEqual(response.status_code,200,response.text)
        with patch('shopee_video.download',return_value=b'<html></html>') as fetch:
            resolved = client.post(endpoint+'resolve',headers=headers,json=link).json()
            fetch.assert_not_called()
            self.assertEqual(resolved['gallery'],['https://cf.shopee.vn/file/abc','https://cf.shopee.vn/file/def'])
            self.assertEqual(resolved['video_url'],clip)
            self.assertEqual(client.post(endpoint+'resolve',headers=admin,json=link).status_code,404)
            fetch.assert_called_once_with('https://shopee.vn/product/123/456',2000000)
        params = {'product_id':resolved['product_id'],'image':resolved['gallery'][0]}
        self.assertEqual(client.get(endpoint+'image',headers=admin,params=params).status_code,404)
        with patch('app.fetch_safe_product_image',return_value=(b'abc','image/png')):
            self.assertEqual(client.get(endpoint+'image',headers=headers,params=params).content,b'abc')
            params['image']='https://example.com/abc'
            self.assertEqual(client.get(endpoint+'image',headers=headers,params=params).status_code,404)
        export = {'task_id':'not-owned','dialogue':'Xin chào','rights_confirmed':False}
        self.assertEqual(client.post(endpoint+'export',headers=headers,json=export).status_code,422)
        export['rights_confirmed']=True
        self.assertEqual(client.post(endpoint+'export',headers=headers,json=export).status_code,404)
        export.update(task_id='owned', clip_product=resolved['product_id'], clip_url=clip + '.old')
        with patch('app.get_video_content') as source, patch('app.render_export', return_value=b'mp4') as render:
            self.assertEqual(client.post(endpoint+'export', headers=headers, json=export).status_code, 409)
            render.assert_not_called()
            export['clip_url'] = clip
            self.assertEqual(client.post(endpoint+'export', headers=headers, json=export).content, b'mp4')
            render.assert_called_once_with(source.return_value.path, export['dialogue'], clip)

    @patch.dict(os.environ, HOTRADAR_ORIGIN='http://127.0.0.1:8787')
    @patch('shopee_video.download', return_value=b'')
    @patch('shopee_video._lookup_json')
    def test_shopee_catalog(self, lookup, download):
        client = TestClient(app.app)
        headers = {'Authorization': 'Bearer ' + app.CFG.api_key}

        def resolve(item):
            return client.post('/v1/affiliate/shopee/resolve', headers=headers,
                               json={'url': f'https://shopee.vn/product/555/{item}?private=1'})

        cdn = 'https://cf.shopee.vn/file/'
        lookup.return_value = dict(pid='1__666__555', platform=1, name='Radar LED', thumb=cdn+'abc', price=98000)
        result = resolve(666).json()
        self.assertEqual(result['gallery'], [cdn+'abc'])
        self.assertEqual(result['price'], 98000)
        lookup.assert_called_once_with('http://127.0.0.1:8787/api/product/1__666__555', 1)
        bee = dict(product_base_id='1__667__555', platform_id=1, shop_id_platform=555,
                   product_id_platform=667, name='Bee LED', description='Đèn bàn', price=125000,
                   url_thumbnail=cdn+'abc', url_images=[cdn+'abc', 'https://evil.invalid/file/qwe', cdn+'xyz'])
        lookup.side_effect = [{}, {'data': {'product_base': bee}}]
        result = resolve(667).json()
        lookup.assert_called_with('https://apiv3.beecost.vn/product/detail?product_base_id=1__667__555', 5)
        self.assertEqual(result['gallery'], [cdn+'abc', cdn+'xyz'])
        self.assertEqual(result['description'], 'Đèn bàn')
        download.assert_not_called()
        bee.update(product_base_id='1__668__555', product_id_platform=668, shop_id_platform=999)
        lookup.side_effect = [dict(pid='1__668__555', platform=1, name='Bad', thumb='https://invalid.com/test'),
                              {'data': {'product_base': bee}}]
        self.assertEqual(resolve(668).status_code, 404)
        download.assert_called_once_with('https://shopee.vn/product/555/668', 2000000)

    @patch.dict(os.environ, HOTRADAR_ORIGIN='http://127.0.0.1:8787')
    @patch('shopee_video.requests.Session')
    @patch('shopee_video.requests.get')
    def test_shopee_blocked_public_page(self, fetch, session):
        response = session.return_value.__enter__.return_value.get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.side_effect = [[b'bad json'], [b'x' * 2_000_001]]
        fetch.return_value.__enter__.return_value.status_code = 403
        headers = {'Authorization': 'Bearer ' + app.CFG.api_key}
        result = TestClient(app.app).post('/v1/affiliate/shopee/resolve', headers=headers,
                                          json={'url': 'https://shopee.vn/product/555/669'})
        self.assertEqual(result.status_code, 404)
        self.assertEqual(response.iter_content.call_count, 2)

    def test_shopee_public_metadata(self):
        client = TestClient(app.app)
        headers = {'Authorization': 'Bearer ' + app.CFG.api_key}
        page = b'<script type="application/ld+json">{"@type":"Product","name":"Demo","image":"https://cf.shopee.vn/file/test","offers":{"price":120000}}</script>'
        with patch('shopee_video.download',return_value=page):
            result = client.post('/v1/affiliate/shopee/resolve',headers=headers,json={'url':'https://shopee.vn/product/222/444'})
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()['price'],120000)

    def test_household_demonstration(self):
        req = UgcPlanRequest(product_name='Nồi chiên không dầu', product_description='Shop: ABC\nNướng bánh; Hâm nóng')
        self.assertIn('first hand action', ugc_dialogue_brief(req))
        raw = {'dialogue': 'Mình cho bánh vào giỏ để nướng nhé.', 'demo': {
            'opening': 'Open the basket on the kitchen counter.', 'actions': 'Place bread in the basket and close it.'}}
        plan = parse_ai_ugc_plan(json.dumps(raw), req)
        self.assertIn('kitchen counter', plan['first_frame_prompt'])
        self.assertIn('Place bread', plan['video_prompt'])
        for result in (plan, fallback_ugc_plan(req), parse_ai_ugc_plan(json.dumps(dict(raw, demo=None)), req)):
            self.assertNotIn('shoulder height', result['first_frame_prompt'])
            self.assertNotIn('right hand', result['video_prompt'])
            self.assertIn('Hâm nóng', result['video_prompt'])
            self.assertNotIn('ABC', result['video_prompt'])
            self.assertIn('4.8 syllables', result['video_prompt'])
            self.assertIn('@Image1', result['first_frame_prompt'])

    def test_household_unknown_name_and_fallback(self):
        req = UgcPlanRequest(product_name='X100', duration=20, language='en')
        raw = {'dialogue': 'Watch how the lid opens.', 'demo': {'opening': 'On the floor.', 'actions': 'Open the lid.'}}
        self.assertIn('Open the lid.', parse_ai_ugc_plan(json.dumps(raw), req)['video_prompt'])
        for name in ('Máy hút bụi', 'Cây lau nhà', 'Rice cooker', 'Quạt đứng'):
            plan = fallback_ugc_plan(req.model_copy(update={'product_name': name}))
            self.assertIn('working position', plan['first_frame_prompt'])
            self.assertIn('20-second', plan['video_prompt'])

    def test_vietnamese_15s_delivery(self):
        benefits = 'Gấp gọn; Dễ vệ sinh; Có quai xách'
        req = UgcPlanRequest(product_name='Túi vải', product_description=benefits + '; Có ngăn phụ')
        self.assertIn('65-70', ugc_dialogue_brief(req))
        self.assertIn('3-4 distinct supported', ugc_dialogue_brief(req))
        plan = fallback_ugc_plan(req)
        self.assertIn('Gấp gọn. Dễ vệ sinh. Có quai xách.', plan['dialogue'])
        self.assertIn('Có ngăn phụ', plan['dialogue'])
        self.assertIn('4.8 syllables', plan['video_prompt'])
        long_req = req.model_copy(update={'product_description': 'Gấp gọn, dễ vệ sinh, ' + 'dài ' * 80})
        script = fallback_ugc_plan(long_req)['dialogue']
        self.assertIn('Gấp gọn, dễ vệ sinh.', script)
        self.assertLessEqual(len(script.split()), 70)
        for update in ({'language': 'en'}, {'duration': 10}, {'duration': 20}, {'duration': 30}):
            other = req.model_copy(update=update)
            self.assertNotIn('65-70', ugc_dialogue_brief(other))
            self.assertNotIn('4.8 syllables', fallback_ugc_plan(other)['video_prompt'])

    def test_select_complete_dialogue_nearest_15s_budget(self):
        req = UgcPlanRequest(product_name='Túi vải')
        for first, second, expected in [(40, 68, 68), (67, 82, 67), (75, 66, 66), (38, 57, 57)]:
            raw = json.dumps({'dialogue': 'một ' * first, 'detailed_dialogue': 'hai ' * second})
            plan = parse_ai_ugc_plan(raw, req)
            self.assertEqual(len(plan['dialogue'].split()), expected)
            self.assertIn('"' + plan['dialogue'] + '"', plan['video_prompt'])
            other = req.model_copy(update={'duration': 20})
            self.assertEqual(len(parse_ai_ugc_plan(raw, other)['dialogue'].split()), first)

    def test_ugc_plan_parse_and_fallback(self):
        req = UgcPlanRequest(
            product_name='Xoài sấy dẻo Shop Mẹ Rô',
            product_description='95% xoài tươi, không hôi dầu, túi zip 500gr kèm hộp giấy, đổi trả 7 ngày',
            model_preset='cozy_home_ugc',
            aspect_ratio='9:16',
            duration=15,
            language='vi',
        )
        fb = fallback_ugc_plan(req)
        self.assertEqual(fb['source'], 'template')
        self.assertIn('Xoài sấy dẻo Shop Mẹ Rô', fb['first_frame_prompt'])
        self.assertIn('@Image1', fb['first_frame_prompt'])
        self.assertIn('pastel pink crew-neck cotton T-shirt', fb['first_frame_prompt'])
        self.assertIn('right hand at shoulder height', fb['first_frame_prompt'])
        self.assertNotIn('camisole', fb['first_frame_prompt'])
        self.assertIn('15-second', fb['video_prompt'])
        self.assertIn('@Image1', fb['video_prompt'])

        ai_raw = '```json\n{"hook":"Xoài sấy chuẩn vị","dialogue":"Mê ăn vặt thì thử ngay Xoài sấy dẻo Shop Mẹ Rô, 95% xoài tươi cực ngon!"}\n```'
        parsed = parse_ai_ugc_plan(ai_raw, req)
        self.assertEqual(parsed['source'], 'ai')
        self.assertIn('4.8 syllables', parsed['video_prompt'])
        self.assertEqual(parsed['first_frame_prompt'], fb['first_frame_prompt'])
        self.assertIn('95% xoài tươi', parsed['video_prompt'])

    def test_tenant_isolation_products_import_and_plan_endpoints(self):
        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        u1 = client.post('/admin/users', headers=admin, json={'label': 'Aff U1'}).json()
        u2 = client.post('/admin/users', headers=admin, json={'label': 'Aff U2'}).json()
        h1 = {'Authorization': 'Bearer ' + u1['api_key']}
        h2 = {'Authorization': 'Bearer ' + u2['api_key']}

        self.assertEqual(client.get('/v1/affiliate/capability').status_code, 401)
        cap = client.get('/v1/affiliate/capability', headers=h1)
        self.assertEqual(cap.status_code, 200)
        self.assertIn(15, cap.json()['durations'])
        self.assertIn(30, cap.json()['durations'])
        self.assertGreaterEqual(len(cap.json()['model_presets']), 4)

        # U1 adds manual product
        created = client.post(
            '/v1/affiliate/products/manual',
            headers=h1,
            json={
                'title': 'Xoài sấy dẻo Shop Mẹ Rô 500gr',
                'shop': 'Shop Mẹ Rô',
                'price': 125000.0,
                'currency': 'VND',
                'description': '95% xoài tươi, không hôi dầu, có vị dẻo và muối ớt',
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        pid = created.json()['product_id']
        self.assertIn('95% xoài tươi', created.json()['description'])

        # U1 imports Shopee JSON payload
        shopee_payload = {
            'items': [{
                'item_basic': {
                    'itemid': 998877,
                    'shopid': 112233,
                    'name': 'Móc dán tường inox chịu lực 10kg',
                    'price': 1500000000,
                    'historical_sold': 12500,
                    'item_rating': {'rating_star': 4.9, 'rating_count': [3200]},
                    'image': 'abc123',
                },
            }],
        }
        imp = client.post(
            '/v1/affiliate/products/import-shopee',
            headers=h1,
            json={'format': 'json', 'keyword': 'moc dan tuong', 'content': json.dumps(shopee_payload)},
        )
        self.assertEqual(imp.status_code, 200, imp.text)
        self.assertEqual(imp.json()['imported'], 1)

        # U1 sees 2 products; U2 sees 0 (strict tenant DB isolation!)
        l1 = client.get('/v1/affiliate/products', headers=h1).json()
        l2 = client.get('/v1/affiliate/products', headers=h2).json()
        self.assertEqual(l1['count'], 2)
        self.assertEqual(l2['count'], 0)

        # Report works for U1
        rep = client.get('/v1/affiliate/report', headers=h1)
        self.assertEqual(rep.status_code, 200)
        self.assertIn('Móc dán tường', rep.json()['markdown'])

        # UGC Plan endpoint falls back cleanly when chat upstream fails
        with patch.object(app.GEMINI_STUDIO, 'is_ready', return_value=False), \
                patch.object(app, 'chat_completions', side_effect=RuntimeError('offline')) as chat:
            plan = client.post(
                '/v1/affiliate/ugc/plan',
                headers=h1,
                json={
                    'product_name': 'Xoài sấy dẻo Shop Mẹ Rô',
                    'product_description': '95% xoài tươi, không hôi dầu',
                    'model_preset': 'cozy_home_ugc',
                    'aspect_ratio': '9:16',
                    'duration': 15,
                    'language': 'vi',
                },
            )
        self.assertIn('"detailed_dialogue"', chat.call_args.args[0].prompt)
        self.assertIn('65-70', chat.call_args.args[0].prompt)
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertEqual(plan.json()['source'], 'template')
        self.assertIn('15-second', plan.json()['video_prompt'])

        # U2 cannot delete U1's product; U1 can
        self.assertEqual(client.delete(f'/v1/affiliate/products/{pid}', headers=h2).status_code, 404)
        self.assertEqual(client.delete(f'/v1/affiliate/products/{pid}', headers=h1).status_code, 200)
        self.assertEqual(client.get('/v1/affiliate/products', headers=h1).json()['count'], 1)

    def test_shopee_details_to_dialogue(self):
        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        user = client.post('/admin/users', headers=admin, json={'label': 'Details'}).json()
        headers = {'Authorization': 'Bearer ' + user['api_key']}
        item = {'itemid': 42, 'shopid': 17, 'name': 'Túi vải', 'price': 9000000000}
        search = {'items': [{'item_basic': item}]}
        detail = {'data': {'item': {**item, 'description': 'Túi', 'extended_description': {
            'field_list': [{'text': 'Công dụng: Đựng đồ khi đi chợ'}, {'image_info': {'url': 'ignored'}},
                           {'text': 'Gấp gọn\nHotline: 000\nhttps://example.org'}],
        }}}}

        def capture(payload, auth=headers, fmt='json'):
            content = json.dumps(payload)
            if fmt == 'html':
                content = f'<script>window.__INITIAL_STATE__ = {content}</script>'
            result = client.post('/v1/affiliate/products/import-shopee', headers=auth,
                                 json={'format': fmt, 'content': content})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['imported'], 1)
            return result.json()['items'][0]['description']

        expected = 'Công dụng: Đựng đồ khi đi chợ\nGấp gọn'
        self.assertEqual(capture({'captures': [{'body': search}, {'body': detail}]}), expected)
        self.assertEqual(capture(search), expected)
        self.assertEqual(capture(search, auth=admin), '')
        product = client.get('/v1/affiliate/products', headers=headers).json()['items'][0]
        self.assertEqual(product['description'], expected)
        with patch.object(app.GEMINI_STUDIO, 'is_ready', return_value=False), \
                patch.object(app, 'chat_completions', side_effect=RuntimeError('offline')) as chat:
            plan = client.post('/v1/affiliate/ugc/plan', headers=headers, json={
                'product_name': product['title'],
                'product_description': product['description'] + '\nShop: ABC\nĐã bán: 500',
            })
        self.assertIn('Đựng đồ khi đi chợ', chat.call_args.args[0].prompt)
        self.assertIn('Đựng đồ khi đi chợ. Gấp gọn.', plan.json()['dialogue'])
        self.assertNotIn('ABC', plan.json()['dialogue'])
        self.assertNotIn('500', plan.json()['dialogue'])
        long_text = 'Giới thiệu ' * 200 + 'Công dụng: Đựng sách. ' + 'Chi tiết ' * 300
        updated = capture({**item, 'description': long_text}, fmt='html')
        self.assertTrue(updated.startswith('Công dụng: Đựng sách.'))
        self.assertLessEqual(len(updated), 1800)

    def test_shopee_extension_zip_and_multi_capture_bundle(self):
        import io
        import zipfile

        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        u1 = client.post('/admin/users', headers=admin, json={'label': 'Aff Ext'}).json()
        h1 = {'Authorization': 'Bearer ' + u1['api_key']}

        # Extension download requires auth
        self.assertEqual(client.get('/v1/affiliate/shopee-extension').status_code, 401)
        zres = client.get('/v1/affiliate/shopee-extension', headers=h1)
        self.assertEqual(zres.status_code, 200)
        self.assertTrue(zres.headers['content-type'].startswith('application/zip'))
        with zipfile.ZipFile(io.BytesIO(zres.content)) as zf:
            names = set(zf.namelist())
        for req_name in (
            'muse-shopee-extension/manifest.json',
            'muse-shopee-extension/inject.js',
            'muse-shopee-extension/bridge.js',
            'muse-shopee-extension/capture_core.js',
            'muse-shopee-extension/background.js',
            'muse-shopee-extension/popup.html',
            'muse-shopee-extension/popup.js',
        ):
            self.assertIn(req_name, names)

        # Multi-capture bundle from extension (deduped across pages)
        bundle = {
            'captures': [
                {
                    'url': 'https://shopee.vn/api/v4/search/search_items?keyword=xoai%20say&page=0',
                    'keyword': 'xoai say',
                    'body': {
                        'items': [
                            {
                                'item_basic': {
                                    'itemid': 55501,
                                    'shopid': 9001,
                                    'name': 'Xoài sấy dẻo Mẹ Rô 500g',
                                    'price': 9900000000,
                                    'historical_sold': 5100,
                                    'item_rating': {'rating_star': 4.9, 'rating_count': [1200]},
                                }
                            }
                        ]
                    },
                },
                {
                    'url': 'https://shopee.vn/api/v4/search/search_items?keyword=xoai%20say&page=1',
                    'keyword': 'xoai say',
                    'body': {
                        'items': [
                            {
                                'item_basic': {
                                    'itemid': 55501,
                                    'shopid': 9001,
                                    'name': 'Xoài sấy dẻo Mẹ Rô 500g',
                                    'price': 9900000000,
                                    'historical_sold': 5100,
                                }
                            },
                            {
                                'item_basic': {
                                    'itemid': 55502,
                                    'shopid': 9002,
                                    'name': 'Xoài sấy muối ớt 500g',
                                    'price': 10500000000,
                                    'historical_sold': 2800,
                                }
                            },
                        ]
                    },
                },
            ]
        }
        imp = client.post(
            '/v1/affiliate/products/import-shopee',
            headers=h1,
            json={'format': 'json', 'keyword': '', 'content': json.dumps(bundle)},
        )
        self.assertEqual(imp.status_code, 200, imp.text)
        self.assertEqual(imp.json()['imported'], 2)

        # Product image auto-fetch is tenant-scoped & blocks private/SSRF URLs
        u2 = client.post('/admin/users', headers=admin, json={'label': 'Aff Img U2'}).json()
        h2 = {'Authorization': 'Bearer ' + u2['api_key']}
        created_img = client.post(
            '/v1/affiliate/products/manual',
            headers=h1,
            json={
                'title': 'Xoài sấy ảnh thật',
                'image': 'https://cf.shopee.vn/file/sample_mango_hash',
            },
        ).json()
        pid_img = created_img['product_id']
        self.assertEqual(
            client.get('/v1/affiliate/product-image', params={'product_id': pid_img}).status_code,
            401,
        )
        self.assertEqual(
            client.get('/v1/affiliate/product-image', params={'product_id': pid_img}, headers=h2).status_code,
            404,
        )
        tiny_jpg = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
        with patch.object(app, 'fetch_safe_product_image', return_value=(tiny_jpg, 'image/jpeg')):
            img_res = client.get(
                '/v1/affiliate/product-image',
                params={'product_id': pid_img},
                headers=h1,
            )
        self.assertEqual(img_res.status_code, 200)
        self.assertEqual(img_res.headers['content-type'], 'image/jpeg')
        self.assertEqual(img_res.content, tiny_jpg)

        # SSRF check blocks localhost URLs directly
        from affiliate_ugc import _assert_public_http_url
        with self.assertRaises(app.HTTPException) as ctx:
            _assert_public_http_url('http://127.0.0.1:18610/healthz')
        self.assertEqual(ctx.exception.status_code, 422)


if __name__ == '__main__':
    unittest.main()
