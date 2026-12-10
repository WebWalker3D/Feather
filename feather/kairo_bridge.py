"""Ephemeral, authenticated browser access. No page content or secrets in logs."""
from __future__ import annotations
import hashlib
import hmac
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Grants:
    def __init__(self, clock=time.monotonic):
        self.clock, self.items, self.lock = clock, {}, threading.RLock()

    def create(self, session, request, tab, context):
        with self.lock:
            self.items = {k:v for k,v in self.items.items() if v['expires'] > self.clock()}
            if len(self.items) >= 8:
                raise RuntimeError('Too many active browser requests')
            token = secrets.token_urlsafe(32)
            self.items[token] = dict(session=session, request=request, tab=tab, context=context,
                                     expires=self.clock()+1800, job=None, calls={},
                                     observations={tab:context.get('generation')} if context.get('generation') else {})
            return token

    def resolve(self, *, token, session, request, job):
        with self.lock:
            item = self.items.get(token)
            if not item or item['expires'] <= self.clock() or item['session'] != session or item['request'] != request:
                raise PermissionError('Browser access expired or belongs to another conversation')
            if not isinstance(job, str) or not job or (item['job'] and item['job'] != job):
                raise PermissionError('Browser access belongs to another job')
            item['job'] = job
            return item

    def revoke(self, token):
        with self.lock:
            self.items.pop(token, None)

    def claim(self, scope, call, args):
        if not isinstance(call,str) or not 1 <= len(call) <= 200:
            raise ValueError('A durable call ID is required')
        digest = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        with self.lock:
            item = self.resolve(**scope)
            prior = item['calls'].get(call)
            if prior:
                if prior['digest'] != digest:
                    raise ValueError('Call ID arguments changed')
                return prior, False
            if len(item['calls']) >= 128:
                raise ValueError('Browser operation limit reached')
            record = {'digest':digest, 'done':threading.Event(), 'result':None}
            item['calls'][call] = record
            return record, True


class Bridge:
    def __init__(self, adapter, secret, port=0, schedule=None):
        self.adapter, self.secret, self.grants = adapter, secret, Grants()
        self.schedule = schedule
        self.closed = False
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                try:
                    if self.path != '/operate' or not hmac.compare_digest(self.headers.get('Authorization',''), 'Bearer '+owner.secret):
                        self.send_error(403); return
                    if self.headers.get('Origin'):
                        self.send_error(403); return
                    size = int(self.headers.get('Content-Length','0'))
                    if not 0 < size <= 65536:
                        self.send_error(413); return
                    self.connection.settimeout(5)
                    data = json.loads(self.rfile.read(size))
                    result = owner.request(data)
                    body = json.dumps(result).encode()
                    self.send_response(200)
                    self.send_header('Content-Type','application/json')
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers(); self.wfile.write(body)
                except (ValueError, TypeError, KeyError, PermissionError):
                    self.send_error(403)
                except (BrokenPipeError, ConnectionResetError): pass
        self.server = ThreadingHTTPServer(('127.0.0.1',port), Handler)
        self.server.daemon_threads = True
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    @property
    def port(self): return self.server.server_port

    def request(self, data):
        scope = {k:data[k] for k in ('token','session','request','job')}
        args = data['arguments']
        if not isinstance(args,dict): raise ValueError('Invalid arguments')
        record, fresh = self.grants.claim(scope, data['call'], args)
        if fresh:
            def finish(result):
                record['result'] = result
                record['done'].set()
            def run():
                try:
                    if self.closed or record['done'].is_set(): return False
                    item = self.grants.resolve(**scope)
                    if args.get('operation') == 'viewport' and not item['context'].get('images_allowed'):
                        raise PermissionError('Screenshots were not selected for this question')
                    if args.get('operation') == 'context':
                        finish(item['context'])
                    else:
                        bound=dict(args)
                        tab=bound.get('tab_id') or item['tab']
                        if bound.get('operation') in {'navigate','select_tab','click','fill','scroll','back','forward','reload'} and not bound.get('generation'):
                            generation=item['observations'].get(tab)
                            if not generation:raise ValueError('Inspect the target tab before acting; no observed document identity')
                            bound['generation']=generation
                        def observed(result):
                            if args.get('operation') in {'inspect','viewport'} and result.get('generation') and not result.get('error'):
                                item['observations'][result.get('tab_id') or tab]=result['generation']
                            finish(result)
                        self.adapter.dispatch(bound, observed, default_tab=item['tab'],
                            valid=lambda: self.grants.resolve(**scope))
                except Exception as exc:
                    finish({'error':str(exc)[:300]})
                return False
            self.schedule(run)
        if not record['done'].wait(55):
            # Pending work must not suddenly execute after the caller saw a timeout.
            record['result'] = {'error':'Browser operation timed out; do not replay a mutation'}
            record['done'].set()
            self.grants.revoke(scope['token'])
        return record['result']

    def close(self):
        self.closed = True
        with self.grants.lock: self.grants.items.clear()
        # Called off GTK thread by panel shutdown.
        self.server.shutdown(); self.server.server_close()


class Transport:
    """One serialized lifecycle owner; a close can never kill a newer tunnel."""
    def __init__(self, adapter, config, directory, schedule):
        from pathlib import Path
        import queue
        self.adapter,self.config,self.directory,self.schedule=adapter,config,Path(directory),schedule
        self.closed=threading.Event();self.guard=threading.RLock();self.queue=queue.Queue();self.bridge=None;self.socket=None
        threading.Thread(target=self._worker,daemon=True).start()

    def _worker(self):
        while True:
            function,future,stop=self.queue.get()
            try:future.set_result(function())
            except Exception as exc:future.set_exception(exc)
            if stop:return

    def _enqueue(self,work,stop=False):
        from concurrent.futures import Future
        future=Future();self.queue.put((work,future,stop));return future

    def get(self):
        with self.guard:
            if self.closed.is_set():raise RuntimeError('Feather is closing')
            future=self._enqueue(self._start)
        return future.result()

    def _start(self):
        import subprocess
        if self.closed.is_set():raise RuntimeError('Feather is closing')
        if self.bridge:return self.bridge
        bridge=Bridge(self.adapter,self.config['bridge_secret'],schedule=self.schedule)
        socket=str(self.directory/('kairo-'+secrets.token_hex(6)+'.sock'))
        self.bridge,self.socket=bridge,socket
        try:
            subprocess.run(['ssh','-fNT','-M','-S',socket,'-o','ControlMaster=yes',
                '-o','StrictHostKeyChecking=yes','-o','ExitOnForwardFailure=yes','-o','ConnectTimeout=15',
                '-o','ServerAliveInterval=15','-o','ServerAliveCountMax=2',
                '-R',f"127.0.0.1:{int(self.config['remote_port'])}:127.0.0.1:{bridge.port}",
                self.config['ssh_host']],check=True,timeout=25,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            if self.closed.is_set():raise RuntimeError('Feather closed during connection')
            return bridge
        except BaseException:
            self._close();raise

    def _close(self):
        import subprocess
        bridge,self.bridge=self.bridge,None;socket,self.socket=self.socket,None
        try:
            if socket:
                subprocess.run(['ssh','-S',socket,'-O','exit',self.config['ssh_host']],timeout=10,
                               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        finally:
            if bridge:bridge.close()

    def release(self):
        with self.guard:
            if not self.closed.is_set():return self._enqueue(self._close)

    def shutdown(self):
        with self.guard:
            if not self.closed.is_set():
                self.closed.set()
                return self._enqueue(self._close,stop=True)
