"""Linux integration test: python3 compatibility.py /path/to/serial-telnet-headless.

Uses only the Python standard library, a private PTY, a POSIX shell and a local
WebDAV fixture. Python is a test driver, not a runtime dependency.
"""

import base64
import binascii
import contextlib
import http.client
import json
import os
from pathlib import Path
import pty
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def modem(mode, path):
    def read(n):
        out = bytearray()
        while len(out) < n:
            out.extend(os.read(0, n - len(out)))
        return bytes(out)

    if mode == 'rx':
        with open(path, 'wb') as f:
            os.write(1, b'C')
            while (kind := read(1)) != b'\x04':
                assert kind == b'\x01'
                num, inv = read(2)
                data = read(128)
                assert num ^ inv == 255 and read(2) == binascii.crc_hqx(data, 0).to_bytes(2, 'big')
                f.write(data)
                os.write(1, b'\x06')
            os.write(1, b'\x06')
    else:
        assert read(1) == b'C'
        with open(path, 'rb') as f:
            seq = 1
            while chunk := f.read(1024):
                data = chunk.ljust(1024, b'\x1a')
                packet = bytes([2, seq, seq ^ 255]) + data + binascii.crc_hqx(data, 0).to_bytes(2, 'big')
                os.write(1, packet)
                assert read(1) == b'\x06'
                seq = (seq + 1) % 256
        os.write(1, b'\x04')
        assert read(1) == b'\x06'


class Dav(BaseHTTPRequestHandler):
    files = {}
    reject_delete = False

    def log_message(self, *_):
        pass

    def dispatch(self):
        auth = 'Basic ' + base64.b64encode(b'user:pass').decode()
        key = self.path
        assert '/stb-' in key
        code, body = 200, b''
        if self.headers.get('Authorization') != auth:
            code = 401
        elif key.startswith('/primary/') and self.command != 'DELETE':
            code = 503
        elif self.command == 'PUT':
            self.files[key] = self.rfile.read(int(self.headers['Content-Length']))
        elif self.command == 'GET':
            code, body = (200, self.files[key]) if key in self.files else (404, b'')
        elif self.reject_delete:
            code = 503
        else:
            self.files.pop(key, None)
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_PUT = do_GET = do_DELETE = dispatch


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def exercise(exe, root, variant, dav_port):
    master, slave = pty.openpty()
    device = os.ttyname(slave)
    port, telnet = free_port(), free_port()
    config = root / 'config.toml'
    source = f'''[service]
state_directory = "{root}"
[mcp]
port = {port}
token_env = "TEST_MCP_TOKEN"
allowed_hosts = ["localhost", "127.0.0.1"]
[[bridges]]
device = "{device}"
telnet_port = {telnet}
'''
    if variant == 'webdav':
        for name in ['primary', 'backup']:
            source += f'[[webdav]]\nurl="http://127.0.0.1:{dav_port}/{name}"\nusername="user"\npassword_env="TEST_DAV_PASSWORD"\n'
    config.write_text(source)
    env = dict(os.environ, TEST_MCP_TOKEN='test', TEST_DAV_PASSWORD='pass')
    subprocess.run([exe, '--config', config, '--check-config'], env=env, check=True)
    proc = subprocess.Popen([exe, '--config', config], env=env)
    tools = root / 'bin'
    tools.mkdir(exist_ok=True)
    for name in ['sh', 'rm', 'cat', 'wc', 'dd', 'base64', 'sha256sum', 'ln', 'mkdir', 'mv', 'curl', 'sleep']:
        target = tools / name
        if not target.exists():
            target.symlink_to(shutil.which(name))
    if variant == 'xmodem':
        for name in ['rx', 'sx']:
            p = tools / name
            p.write_text(f'#!/bin/sh\nexec {sys.executable} "{Path(__file__).resolve()}" {name} "$1"\n')
            p.chmod(0o755)

    def board():
        try:
            while True:
                line = bytearray()
                while (c := os.read(master, 1)) != b'\r':
                    line.extend(c)
                if line == b'prompt':
                    os.write(master, b'continue?')
                elif line == b'encoding':
                    os.write(master, 'ab中😀'.encode('gb18030'))
                elif line == b'answer':
                    os.write(master, b'accepted')
                elif line == b'history':
                    os.write(master, b'A' * (1024 * 1024) + b'\rend')
                else:
                    subprocess.run(['/bin/sh', '-c', line.decode()], stdin=master, stdout=master,
                                   stderr=master, env=dict(os.environ, PATH=str(tools)))
        except OSError:
            pass

    thread = threading.Thread(target=board, daemon=True)
    thread.start()
    headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json',
               'Authorization': 'Bearer test'}
    seq = 0

    def post(method, params):
        nonlocal seq
        seq += 1
        msg = {'jsonrpc':'2.0','method':method,'params':params}
        if not method.startswith('notifications/'):
            msg['id'] = seq
        with contextlib.closing(http.client.HTTPConnection('127.0.0.1', port, timeout=20)) as conn:
            conn.request('POST', '/mcp', json.dumps(msg), headers)
            r = conn.getresponse()
            assert r.status in (200,202), (r.status,r.read())
            if sid := r.getheader('Mcp-Session-Id'):
                headers['Mcp-Session-Id'] = sid
            if r.status == 202:
                return None
            if 'text/event-stream' in r.getheader('Content-Type',''):
                while line := r.readline():
                    if line.startswith(b'data:') and line[5:].strip() and (data := json.loads(line[5:])).get('id') == seq:
                        return data['result']
                raise AssertionError('missing SSE result')
            return json.loads(r.read())['result']

    def call(name, **args):
        result = post('tools/call', {'name':name,'arguments':args})
        assert 'structuredContent' in result, result
        return result['structuredContent']

    try:
        for _ in range(100):
            try:
                post('initialize', {'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'test','version':'1'}})
                break
            except ConnectionRefusedError:
                assert proc.poll() is None
                time.sleep(.02)
        post('notifications/initialized', {})
        for _ in range(100):
            a = call('serial_attach',port=device,encoding='gb18030')
            if 'session_id' in a:
                break
            time.sleep(.02)
        session = {'session_id':a['session_id']}
        snapshot = next(b for b in call('serial_list')['bridges'] if b['port'] == device)
        for result in [a, snapshot]:
            assert result['serial'] == dict(port=device, baudrate=115200, bytesize=8,
                                            stopbits=1, parity='N', flow_control='none'), result
            assert result['state']=='running' and result['telnet_endpoint']==f'127.0.0.1:{telnet}'
            assert result['oldest_cursor']==result['next_cursor']==0 and result['last_rx_at'] is None
        assert a['encoding']=='gb18030' and a['newline']=='cr'
        if variant == 'base64':
            x = call('serial_execute', **session, command='sleep 0.2; printf "\\033[31mred\\033[0m"; exit 7', execution_mode='posix',timeout_ms=10)
            assert x['completion_reason']=='timeout' and x['exit_code'] is None, x
            y = call('serial_read', **session,command_id=x['command_id'],timeout_ms=1500,clean=True)
            assert y['exit_code']==7 and 'red' in y['clean_output'] and '\x1b' not in y['clean_output'], y
            assert x['timed_out'] and x['command_start_cursor']==0 and not x['command_completed']
            assert y['command_completed'] and not y['timed_out'] and y['last_rx_at']>0
            s = call('serial_send', **session,trigger_command='prompt',wait_for='continue\\?',data='answer',newline='cr')
            assert s['trigger_bytes_written']==7 and s['bytes_written']==7, s
            assert s['observation']['matched']=='continue?' and s['observation']['mode']=='text'
            assert call('serial_send', **session,wait_for='never',data='unexpected',timeout_ms=5)['bytes_written']==0
            start=call('serial_read', **session,wait_for='accepted',timeout_ms=500)['next_cursor']
            call('serial_send', **session,data='encoding',newline='cr')
            y=call('serial_read',**session,cursor=start,wait_for='(?<=中)😀',max_bytes=5,timeout_ms=500)
            z=call('serial_read',**session,cursor=y['next_cursor'],max_bytes=4)
            assert y['output']+z['output']=='ab中😀',(y,z)
            assert y['matched']=='😀' and y['truncated'] and y['pending']
            assert call('serial_read', **session)['output']==''
            data=call('serial_read', **session,cursor=start,mode='hex',max_bytes=4,clean=True)
            assert data['output']=='61 62 d6 d0' and 'clean_output' not in data
            assert call('serial_read',**session)['output']=='😀'
            end=z['next_cursor']
            call('serial_send', **session,data='history',newline='cr')
            data=call('serial_read',**session,cursor=end,wait_for=r'\rend',timeout_ms=5000,max_bytes=4)
            assert data['matched']=='\rend' and data['dropped_bytes']==4 and data['output']=='AAAA',data
            assert call('serial_read',**session,tail_lines=1)['output']=='end'
            assert call('serial_read',**session,max_bytes=4)['start_cursor']==data['next_cursor']

        assert call('file_probe',**session)['base64']
        payload=bytes(range(256))*13+b'odd'
        src=root/'source.bin';src.write_bytes(payload)
        dst=root/"board ' file.bin"; out=root/'received.bin'
        for direction,local in [('to_board',src),('from_board',out)]:
            result=call('file_transfer', **session,direction=direction,local_path=str(local),remote_path=str(dst))
            assert result.get('verified') and result['transport']==variant, result
            assert result['bytes']==len(payload) and result['device_temp_cleaned'], result
            assert re.fullmatch('[0-9a-f]{32}',result['transfer_id']) and result['direction']==direction
            assert result['local_path']==str(local) and result['remote_path']==str(dst)
            if variant=='webdav':
                assert result['endpoint'].endswith('/backup')
                assert [(a['server'],a['status']) for a in result['attempts']]==[(1,'unavailable'),(2,'ready')]
            else:
                assert result['fallback_reason']=='board_cannot_access_webdav'
        assert out.read_bytes()==dst.read_bytes()==payload
        bad=call('file_transfer', **session,direction='to_board',local_path=str(src),remote_path=str(dst))
        assert not bad['success'] and dst.read_bytes()==payload
        if variant=='webdav':
            assert not Dav.files
            Dav.reject_delete=True
            try:
                result=call('file_transfer', **session,direction='to_board',local_path=str(src),remote_path=str(dst),overwrite=True)
                assert result['verified'] and result['cleanup_pending'] and Dav.files,result
            finally:
                Dav.reject_delete=False
            assert call('serial_detach',**session)==dict(**session,detached=True,bridge_stopped=False)
            proc.terminate(); assert proc.wait(timeout=5)==0
            proc=subprocess.Popen([exe,'--config',config],env=env)
            headers.pop('Mcp-Session-Id',None)
            for _ in range(100):
                try:
                    post('initialize', {'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'restart','version':'1'}})
                    break
                except ConnectionRefusedError:
                    time.sleep(.02)
            post('notifications/initialized',{})
            result=call('file_cleanup')
            assert result['pending_count']==0 and not Dav.files,result
        else:
            assert call('serial_detach',**session)['detached']
    finally:
        proc.terminate(); assert proc.wait(timeout=5)==0
        os.close(slave);os.close(master)


if __name__=='__main__':
    if sys.argv[1] in ('rx','sx'):
        modem(*sys.argv[1:])
    else:
        with ThreadingHTTPServer(('127.0.0.1',0),Dav) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            for variant in ('base64','webdav','xmodem'):
                with tempfile.TemporaryDirectory() as tmp:
                    exercise(sys.argv[1],Path(tmp),variant,server.server_port)
                    print(variant, 'passed', flush=True)
