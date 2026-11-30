"""Offline wire + FFmpeg round trip with a deterministic timed translation."""
import hashlib
import subprocess
import tempfile
import time
import unittest
import uuid
import wave
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app
from vietsub import captions
from vietsub_worker import phrases


class VietsubTests(unittest.TestCase):
    def test_device_upload(self):
        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        identity = client.post('/admin/users', headers=admin, json={'label': 'Upload fixture'}).json()
        headers = {'Authorization': 'Bearer ' + identity['api_key'], 'Content-Type': 'video/mp4'}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'silent.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:d=1',
                            '-threads', '1', str(path)], check=True)
            data = path.read_bytes()
        url = '/v1/vietsub/uploads/' + hashlib.sha256(data).hexdigest()
        self.assertEqual(client.put(url, content=data).status_code, 401)
        self.assertEqual(client.get(url, headers=headers).status_code, 404)
        self.assertEqual(client.put(url, headers=headers, content=b'wrong').status_code, 409)
        bad = b'xxxxftypisom' * 10
        self.assertEqual(client.put('/v1/vietsub/uploads/' + hashlib.sha256(bad).hexdigest(),
                                    headers=headers, content=bad).status_code, 422)
        with patch('vietsub_upload.LIMIT', len(data)-1):
            self.assertEqual(client.put(url, headers=headers, content=data).status_code, 413)
        with patch.object(app.store, 'storage_limits', return_value={'bytes': len(data)-1, 'files': 1}):
            self.assertEqual(client.put(url, headers=headers, content=data).status_code, 507)
        self.assertEqual(client.get(url, headers=headers).status_code, 404)
        reply = client.put(url, headers=headers, content=data)
        self.assertEqual(reply.status_code, 200, reply.text)
        with patch.object(app.store, 'write_media', side_effect=AssertionError('duplicate write')):
            self.assertEqual(client.put(url, headers=headers, content=data).json(), reply.json())
        self.assertEqual(client.get(url, headers=headers).json(), reply.json())
        self.assertEqual(client.get(url, headers=admin).status_code, 404)
        name = reply.json()['media_id']
        with app.store.open_media(name) as handle:
            self.assertEqual(handle.read(), data)
        self.assertEqual(app.store.media_owner(name), identity['user']['id'])

    def test_bounds_and_grouping(self):
        words = [SimpleNamespace(text=w,start_time=a,end_time=b) for w,a,b in
                 [('你',0,.2),('好',.2,.4),('再见',1.1,1.6)]]
        self.assertEqual(phrases(words), [dict(start=0,end=400,text='你好'),dict(start=1100,end=1600,text='再见')])
        with self.assertRaises(ValueError):
            captions([dict(start=1,end=0,text='x')],100,'srt')

    def test_screen_band_tracking_and_ambiguous_intervals(self):
        from vietsub_screen import subtitle_cues
        def line(text,y,score=1):
            return ([.2,y,.8,y+.05],text,score)
        samples = [(at,[line('水印',.1),line(text,.7,score)]) for at,text,score in
                   [(0,'你好',1),(500,'你好',1),(1000,'你好',.6),(1500,'再见',1)]]
        cues, review = subtitle_cues(samples,1900)
        self.assertEqual([(c['start'],c['end'],c['source']) for c in cues],[(0,1000,'你好'),(1500,1900,'再见')])
        self.assertEqual(review,[dict(start=1000,end=1500)])
        cues, review = subtitle_cues([(0,[line('你好',.1),line('再见',.7)])],500)
        self.assertEqual((cues,review),([],[dict(start=0,end=500)]))

    def test_silent_render_uses_detected_position(self):
        from vietsub import render
        owner, name = 'test-ocr-owner', 'test-ocr-position.mp4'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root/'silent.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=white:s=320x200:d=2',
                            '-c:v','libx264','-threads','1',str(source)],check=True)
            app.store.write_media(name,source.read_bytes(),owner)
            cue = dict(start=500,end=1500,text='Tiếng Việt',box=[.15,.10,.85,.30])
            review = [dict(start=1500,end=2000)]
            with patch('vietsub.recognize_screen', return_value=dict(cues=[cue],review=review)):
                srt,vtt,video,flagged = render(app.store,owner,name,root,lambda:None,
                                               lambda _: self.fail('ASR invoked'),screen_paths=['fixture'])
            self.assertEqual(flagged,review)
            self.assertIn('00:00:00,500 --> 00:00:01,500',srt)
            self.assertIn('Tiếng Việt',vtt)
            output = root/'result.mp4'
            output.write_bytes(video)
            for at,covered in [('0.2',False),('1',True),('1.7',False)]:
                frame = subprocess.check_output(['ffmpeg','-v','error','-ss',at,'-i',str(output),
                                                 '-frames:v','1','-pix_fmt','gray','-f','rawvideo','-threads','1','-'])
                self.assertEqual(frame[40*320+55] < 128,covered)
                self.assertGreater(frame[170*320+55],230)

    def test_recover_interrupted_publication(self):
        from video_projects import ProjectService
        from vietsub import VietsubService
        with tempfile.TemporaryDirectory() as folder:
            db = ProjectService(Path(folder) / 'projects.json')
            store = Mock()
            db.data['vietsub_jobs'] = {'alice:rid': dict(status='processing', staged='out.mp4')}
            db.save()
            service = VietsubService(ProjectService(db.path), store)
            self.assertEqual(service.get('alice', 'rid'), {'status':'interrupted'})
            store.delete_media.assert_called_once_with('out.mp4', owner_id='alice')
            self.assertEqual(ProjectService(db.path).data['vietsub_jobs']['alice:rid']['status'], 'interrupted')

    def test_exports(self):
        client = TestClient(app.app)
        admin = {'Authorization':'Bearer '+app.CFG.api_key}
        identity = client.post('/admin/users',headers=admin,json={'label':'Vietsub fixture'}).json()
        headers = {'Authorization':'Bearer '+identity['api_key']}
        owner = identity['user']['id']
        rid = str(uuid.uuid4())
        path = '/v1/vietsub'
        body = dict(request_id=rid,media_id='mandarin.mp4')
        self.assertEqual(client.get(path+'/capability').status_code,401)
        with patch.dict(app.VIDEO_PROJECTS.data['requests'], {owner+':'+rid: {}}):
            with patch.object(app.store, 'media_owner', return_value=owner):
                self.assertEqual(client.post(path,headers=headers,json=body).status_code,409)
        calls = []
        def recognition(root, paths):
            calls.append(1)
            with wave.open(str(root/'speech.wav')) as f:
                self.assertEqual((f.getframerate(),f.getnchannels()),(16000,1))
            return [dict(start=500,end=1500,text='Bình minh trên dòng sông.')]
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/'source.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=480x270:d=2',
                            '-f','lavfi','-i','sine=frequency=440:duration=2','-threads','1',
                            '-c:v','libx264','-c:a','aac','-shortest',str(source)],check=True)
            app.store.write_media(body['media_id'],source.read_bytes(),owner)
            with patch.object(app.VIETSUB,'config',return_value=None):
                self.assertEqual(client.post(path,headers=headers,json=body).status_code,503)
            with patch.object(app.VIETSUB,'config',return_value=['offline']), patch.object(app.VIETSUB,'transcribe',recognition):
                self.assertEqual(client.post(path,headers=admin,json=body).status_code,404)
                reply = client.post(path,headers=headers,json=body)
                self.assertEqual(reply.status_code,202,reply.text)
                self.assertEqual(client.post(path,headers=headers,json=dict(body,mode='screen')).status_code,409)
                self.assertEqual(client.get(path+'/'+rid,headers=admin).status_code,404)
                self.assertEqual(client.post(path,headers=headers,json=dict(body,media_id='other.mp4')).status_code,409)
                for _ in range(150):
                    result = client.get(path+'/'+rid,headers=headers).json()
                    if result['status'] != 'processing':
                        break
                    time.sleep(.1)
                self.assertEqual(result['status'],'completed',result)
                self.assertIn('00:00:00,500 --> 00:00:01,500',result['srt'])
                self.assertIn('WEBVTT\n\n1\n00:00:00.500 --> 00:00:01.500\nBình minh trên dòng sông.',result['vtt'])
                output = Path(folder)/'rendered.mp4'
                output.write_bytes(client.get(result['url']).content)
                # White glyphs are visible only during the cue on synthetic black video.
                def bright_pixels(at):
                    frame = subprocess.check_output(['ffmpeg','-v','error','-ss',at,'-i',str(output),
                        '-frames:v','1','-f','rawvideo','-pix_fmt','gray','-threads','1','-'])
                    return sum(v>128 for v in frame)
                self.assertEqual(bright_pixels('0.1'),0)
                self.assertGreater(bright_pixels('1'),30)
                self.assertEqual(client.post(path,headers=headers,json=body).json()['output'], result['output'])
                self.assertEqual(calls,[1])
                app.store.delete_media(result['output'], owner_id=owner)
                self.assertEqual(client.get(path+'/'+rid,headers=headers).json()['status'],'removed')


if __name__=='__main__':
    unittest.main()
