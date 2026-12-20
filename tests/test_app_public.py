"""Public deployment regressions use temporary data and owned loopback WS only."""
import asyncio
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import tornado.httpclient
import tornado.httpserver
import tornado.netutil
import tornado.websocket

from app.application import create_container, create_fastapi_app, create_tornado_app
from app.config import load_settings


class AppPublicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = {
            'APP_PUBLIC_MODE':'1', 'APP_HOST':'127.0.0.1', 'APP_PORT':'18000', 'WS_PORT':'8001',
            'APP_STORAGE_DIR':self.temp.name, 'APP_WORKSPACE_DIR':str(Path(self.temp.name)/'workspace'),
            'APP_ORIGINS':'https://vision.example.com', 'WS_PUBLIC_BASE':'wss://vision.example.com',
            'SESSION_COOKIE_SECURE':'1','WS_TOKEN_QUERY_ENABLED':'0',
            'DEFAULT_ADMIN_PASSWORD':'fixture-only-strong-bootstrap-password', 'APP_SECRET_KEY':'fixture-private-key',
        }

    def test_public_configuration_rejects_weak_or_incomplete_inputs_before_creating_data(self):
        bad = [
            {'DEFAULT_ADMIN_PASSWORD':'admin123456'}, {'APP_SECRET_KEY':''},
            {'APP_ORIGINS':''}, {'APP_ORIGINS':'http://vision.example.com'},
            {'APP_ORIGINS':'https://vision.example.com/path'}, {'WS_PUBLIC_BASE':'wss://other.example.com'},
            {'WS_PUBLIC_BASE':'wss://vision.example.com/ws'}, {'WS_PUBLIC_BASE':'wss://vision.example.com?token=x'},
            {'SESSION_COOKIE_SECURE':'0'}, {'WS_TOKEN_QUERY_ENABLED':'1'},
            {'APP_STORAGE_DIR':'relative'}, {'APP_WORKSPACE_DIR':''}, {'SESSION_COOKIE_SECURE':'maybe'},
        ]
        for change in bad:
            with self.subTest(fields=list(change)), patch.dict(os.environ,self.env|change,clear=True):
                with self.assertRaises(ValueError): load_settings()
        with patch.dict(os.environ,self.env,clear=True):
            settings=load_settings()
            self.assertTrue(settings.public_mode)
            self.assertFalse(settings.ws_token_query_enabled)
            self.assertEqual(settings.db_path, Path(self.temp.name)/'app.sqlite3')

    def test_all_rendered_pages_have_request_scoped_nonce_secure_cookie_and_no_inline_actions(self):
        with patch.dict(os.environ,self.env,clear=True):
            container=create_container()
            self.addCleanup(container.shutdown)
            with TestClient(create_fastapi_app(container),base_url='https://vision.example.com') as client:
                login_page=client.get('/login')
                result=client.post('/api/auth/login',json={'username':'admin','password':self.env['DEFAULT_ADMIN_PASSWORD']})
                self.assertEqual(result.status_code,200)
                self.assertIn('Secure', result.headers['set-cookie'])
                self.assertIn('HttpOnly', result.headers['set-cookie'])
                me = client.get('/api/auth/me').json()
                self.assertEqual(me['ws_public_base'],'wss://vision.example.com')
                self.assertIsNone(me['ws_token'])
                nonces=[]
                for response in [login_page]+[client.get(p) for p in ['/', '/admin','/admin/users','/admin/chat-audit','/admin/llm-config','/admin/annotations','/big-screen']]:
                    self.assertEqual(response.status_code,200)
                    nonce=re.search(r"'nonce-([^']+)'",response.headers['content-security-policy']).group(1)
                    nonces.append(nonce)
                    script_policy=response.headers['content-security-policy'].split('script-src',1)[1].split(';',1)[0]
                    self.assertNotIn('unsafe-inline',script_policy)
                    self.assertNotIn('unsafe-eval',script_policy)
                    self.assertNotRegex(response.text,r'\son(?:click|change)\s*=')
                    for tag in re.findall(r'<script\b[^>]*>',response.text): self.assertIn(f'nonce="{nonce}"',tag)
                self.assertEqual(len(set(nonces)),len(nonces))
                with patch.dict(os.environ,{'APP_RELEASE_SHA':'a'*40}):
                    self.assertEqual(client.get('/api/health').json()['release'],'a'*40)
                logout=client.post('/api/auth/logout')
                self.assertIn('Secure',logout.headers['set-cookie'])

    def test_public_websocket_requires_allowed_origin_and_cookie_not_query_token(self):
        with patch.dict(os.environ,self.env,clear=True):
            container=create_container()
            self.addCleanup(container.shutdown)
            # Use the HTTP login response to avoid coupling to the service return DTO.
            with TestClient(create_fastapi_app(container),base_url='https://vision.example.com') as client:
                token=client.post('/api/auth/login',json={'username':'admin','password':self.env['DEFAULT_ADMIN_PASSWORD']}).json()['token']
            async def scenario():
                sockets=tornado.netutil.bind_sockets(0,'127.0.0.1')
                port=sockets[0].getsockname()[1]
                server=tornado.httpserver.HTTPServer(create_tornado_app(container))
                server.add_sockets(sockets)
                opened=[]
                try:
                    url=f'ws://127.0.0.1:{port}/ws/office'
                    for origin in [None,'https://evil.example.com','https://vision.example.com.evil']:
                        headers={'Cookie':f'smuggling_session={token}'}
                        if origin: headers['Origin']=origin
                        with self.assertRaises(tornado.httpclient.HTTPClientError) as failure:
                            await tornado.websocket.websocket_connect(tornado.httpclient.HTTPRequest(url,headers=headers,connect_timeout=2))
                        self.assertEqual(failure.exception.code,403)
                    query=await tornado.websocket.websocket_connect(tornado.httpclient.HTTPRequest(url+'?token='+token,headers={'Origin':'https://vision.example.com'},connect_timeout=2))
                    opened.append(query)
                    self.assertIn('未登录',await asyncio.wait_for(query.read_message(),2))
                    self.assertIsNone(await asyncio.wait_for(query.read_message(),2))
                    cookie=await tornado.websocket.websocket_connect(tornado.httpclient.HTTPRequest(url,headers={'Origin':'https://vision.example.com','Cookie':f'smuggling_session={token}'},connect_timeout=2))
                    opened.append(cookie)
                    self.assertIn('presence',await asyncio.wait_for(cookie.read_message(),2))
                finally:
                    for ws in opened: ws.close()
                    server.stop()
                    await server.close_all_connections()
            asyncio.run(scenario())
