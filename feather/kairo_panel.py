"""Lazy native sidebar. No extra WebView and no idle page observation."""
from __future__ import annotations
import json
from pathlib import Path
import secrets
import subprocess
import threading
import uuid
from gi.repository import Gtk, GLib
from .kairo_browser import BrowserAdapter
from .kairo_bridge import Transport
from .kairo_client import Client, accepted_text, save_private
from .ui import margin


class KairoPanel(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,spacing=8,width_request=320)
        margin(self,10)
        self.window=window;self.closed=False;self.busy=False;self.client=None;self.bridge=None
        self.transport=None;self.grant=None;self.job=None;self.stop_event=threading.Event()
        self.visible_jobs=set();self.resend_pending=False;self.lines=[];self.provisional='';self.config=None;self.approvals=[]
        self.adapter=BrowserAdapter(window,self.approve)
        self.append(Gtk.Label(label='Kairo',xalign=0,css_classes=['title-2']))
        self.status=Gtk.Label(label='Connecting…',xalign=0,wrap=True)
        self.append(self.status)
        self.transcript=Gtk.TextView(editable=False,cursor_visible=False,wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.scroll=scroll=Gtk.ScrolledWindow(vexpand=True,min_content_height=100)
        scroll.set_child(self.transcript);self.append(scroll)
        self.approval_box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=4);self.append(self.approval_box)
        self.image_toggle=Gtk.CheckButton(label='Include page viewport for this question',active=False)
        self.image_toggle.set_tooltip_text('Shares the visible page image when selected. Hidden page components can contain sensitive information. Resets after Send.')
        self.append(self.image_toggle)
        self.entry=Gtk.Entry(placeholder_text='Ask Kairo about this page…',hexpand=True)
        self.entry.connect('activate',lambda *_:self.send());self.append(self.entry)
        controls=Gtk.Box(spacing=6)
        self.send_button=Gtk.Button(label='Send',sensitive=False)
        self.send_button.connect('clicked',lambda *_:self.send());controls.append(self.send_button)
        self.stop_button=Gtk.Button(label='Stop',sensitive=False)
        self.stop_button.connect('clicked',lambda *_:self.stop());controls.append(self.stop_button)
        self.retry_button=Gtk.Button(label='Reconnect')
        self.retry_button.connect('clicked',lambda *_:self.connect_client());controls.append(self.retry_button)
        self.clear_button=Gtk.Button(label='Clear chat')
        self.clear_button.set_tooltip_text("Clear the displayed conversation; Kairo's memory is preserved.")
        self.clear_button.connect('clicked',lambda *_:self.clear_conversation());controls.append(self.clear_button)
        self.append(controls)
        self.connect_client()

    def ui(self,callback,*args):
        def run():
            if not self.closed:callback(*args)
            return False
        GLib.idle_add(run)

    def worker(self,work,done=None):
        def run():
            try:
                value=work()
                if done:self.ui(done,value)
            except Exception as exc:self.ui(self.error,type(exc).__name__+': '+str(exc)[:180])
        threading.Thread(target=run,daemon=True).start()

    def error(self,message):
        self.status.set_text('Disconnected or refused: '+message)
        self.busy=False;self.send_button.set_sensitive(False);self.stop_button.set_sensitive(bool(self.grant or self.job))
        self.retry_button.set_sensitive(True);self.clear_button.set_sensitive(True)
        # A pending durable turn remains pending for reconciliation.
        if self.bridge and self.grant:self.bridge.grants.revoke(self.grant)
        self.stop_transport()

    def render(self,follow=None):
        adjustment=self.scroll.get_vadjustment()
        position=adjustment.get_value()
        if follow is None:follow=position>=adjustment.get_upper()-adjustment.get_page_size()-24
        text='\n\n'.join(self.lines)
        if self.provisional:text+='\n\nKairo — provisional:\n'+self.provisional
        text=text[-200000:]
        buffer=self.transcript.get_buffer()
        old=buffer.get_text(buffer.get_start_iter(),buffer.get_end_iter(),True)
        common=0
        for left,right in zip(old,text):
            if left!=right:break
            common+=1
        buffer.delete(buffer.get_iter_at_offset(common),buffer.get_end_iter())
        buffer.insert(buffer.get_end_iter(),text[common:])
        def restore():
            if self.closed:return False
            if follow:
                self.transcript.scroll_to_iter(buffer.get_end_iter(),0,False,0,0)
            else:adjustment.set_value(position)
            return False
        GLib.idle_add(restore,priority=GLib.PRIORITY_LOW)

    def clear_conversation(self):
        if self.busy:return
        if self.client:
            hidden=[job for job in self.client.state.get('hidden_jobs',[]) if job not in self.visible_jobs]
            self.client.state['hidden_jobs']=(hidden+sorted(self.visible_jobs))[-200:]
            save_private(self.client.path,self.client.state)
        self.lines=[];self.provisional='';self.visible_jobs=set();self.render(follow=True)
        self.status.set_text("Conversation cleared from this panel · Kairo's memory is preserved")

    def connect_client(self):
        if self.busy:return
        self.busy=True;self.retry_button.set_sensitive(False)
        def connect():
            config_path=self.window.settings_path.parent/'kairo.json'
            if not config_path.exists():raise ValueError('Kairo connection has not been enrolled yet')
            if config_path.stat().st_mode&0o077:raise ValueError('Kairo enrollment file must be private')
            config=json.loads(config_path.read_text())
            if config.get('profile')!=str(self.window.settings_path):raise ValueError('Kairo is enrolled to a different Feather profile')
            client=Client(config,config_path.parent/'kairo-state.json');client.verify()
            return config,client,client.history()
        def ready(value):
            self.config,self.client,jobs=value
            if self.transport is None:
                self.transport=Transport(self.adapter,self.config,self.window.settings_path.parent,GLib.idle_add)
            self.lines=[];self.visible_jobs=set()
            hidden=set(self.client.state.get('hidden_jobs',[]))
            for job in reversed(jobs):
                if job['id'] in hidden:continue
                self.visible_jobs.add(job['id'])
                prompt=job.get('prompt')
                if prompt:self.lines.append('You: '+prompt)
                text=job.get('accepted_text')
                if text:self.lines.append('Kairo: '+text)
            self.render(follow=True);self.busy=False;self.send_button.set_sensitive(True);self.retry_button.set_sensitive(True)
            self.status.set_text('Ready · fresh page context included with each question')
            if self.client.state.get('pending'):self.reconcile()
        self.worker(connect,ready)

    def start_bridge(self):
        self.bridge=self.transport.get()

    def send(self):
        text=self.entry.get_text().strip()
        if self.busy or not text or not self.client:return
        pending=self.client.state.get('pending')
        if pending and not self.resend_pending:self.reconcile();return
        retry_key=pending['key'] if pending else None
        self.busy=True;self.clear_button.set_sensitive(False);self.stop_event.clear();self.send_button.set_sensitive(False)
        self.retry_button.set_sensitive(False);self.stop_button.set_sensitive(True)
        self.status.set_text('Capturing current page…')
        def captured(context):
            if self.stop_event.is_set():self.idle('Stopped before submission');return
            if context.get('error'):self.error(context['error']);return
            self.status.set_text(context.get('title','Page')+' · '+context['image_status'])
            self.lines.append('You: '+text);self.render(follow=True);self.entry.set_text('')
            self.entry.set_editable(True);self.resend_pending=False
            def submit():
                self.start_bridge()
                if self.closed or self.stop_event.is_set():return None
                request=retry_key or uuid.uuid4().hex
                image=context.pop('image_base64',None)
                attachments=self.client.upload(image,text) if image else []
                if self.closed or self.stop_event.is_set():return None
                self.grant=self.bridge.grants.create(self.client.session,request,context['tab_id'],context)
                if self.closed or self.stop_event.is_set():
                    self.bridge.grants.revoke(self.grant)
                    return None
                pending=self.client.prepare(text,self.grant,key=request,attachment_ids=attachments)
                job=self.client.submit(pending)
                self.job=job['id']
                if self.closed or self.stop_event.is_set():
                    if self.bridge:self.bridge.grants.revoke(self.grant)
                    if not self.closed:self.client.cancel(self.job)
                return self.job
            self.worker(submit,lambda job:self.monitor(job) if job else self.idle('Stopped before submission'))
        include_image=self.image_toggle.get_active()
        self.image_toggle.set_active(False)
        self.adapter.capture(captured,include_image=include_image)

    def reconcile(self):
        if not self.client or not self.client.state.get('pending'):return
        self.busy=True;self.clear_button.set_sensitive(False);self.stop_event.clear();self.send_button.set_sensitive(False)
        self.status.set_text('Reconciling the previous turn; browser access remains revoked')
        def reconciled(job):
            if job:
                self.entry.set_text('');self.entry.set_editable(True);self.resend_pending=False
                self.monitor(job['id']);return
            self.resend_pending=True;self.busy=False;self.clear_button.set_sensitive(True)
            self.entry.set_text(self.client.state['pending']['text']);self.entry.set_editable(False)
            self.send_button.set_sensitive(True);self.retry_button.set_sensitive(True)
            self.status.set_text('Previous question was not confirmed. Send to retry it with fresh page context.')
        self.worker(self.client.lookup_pending,reconciled)

    def monitor(self,job):
        self.job=job;self.stop_button.set_sensitive(True)
        def watch():
            after=0
            while not self.closed:
                events=self.client.events(job,after)
                for event in events:
                    after=max(after,int(event.get('seq',0)))
                    if event.get('type')=='JobSettled':
                        self.client.finish(job)
                        self.ui(self.event,event,job)
                        return
                    self.ui(self.event,event,job)
                if self.stop_event.wait(.75):
                    # Continue bounded reconciliation after cancellation without spinning.
                    if self.closed:return
                    threading.Event().wait(.75)
        self.worker(watch)

    def event(self,event,job):
        kind=event.get('type')
        if kind=='TextDelta':self.provisional+=str(event.get('text',''));self.render()
        elif kind=='AssistantMessage':self.provisional=str(event.get('text',''));self.render()
        elif kind=='PermissionRequested':
            request_id=event.get('request_id',event.get('id'))
            self.approve({'permission':event.get('description') or event.get('name') or 'Kairo tool',
                          'arguments':event.get('arguments') or event.get('args')},
                         lambda yes:self.worker(lambda:self.client.permission(job,request_id,'y' if yes else 'n')))
        elif kind=='JobSettled':
            self.visible_jobs.add(job)
            text=accepted_text(event,job)
            self.provisional=''
            if text:self.lines.append('Kairo: '+text)
            else:self.lines.append('Turn '+str(event.get('status','ended'))+' — no accepted reply.')
            self.render();self.idle('Ready' if text else 'Turn ended without an accepted reply')
        elif kind=='ToolStarted':self.status.set_text('Kairo is using '+str(event.get('name','a tool')))

    def approve(self,args,callback):
        box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=4)
        label=Gtk.Label(label='Approve this action?\n'+json.dumps(args,ensure_ascii=False,indent=2),xalign=0,wrap=True,selectable=True)
        box.append(label);buttons=Gtk.Box(spacing=6)
        finished=[False]
        def resolve(yes):
            if finished[0]:return
            finished[0]=True
            if box.get_parent():self.approval_box.remove(box)
            if resolve in self.approvals:self.approvals.remove(resolve)
            callback(yes)
        for title,value in [('Allow once',True),('Deny',False)]:
            button=Gtk.Button(label=title);button.connect('clicked',lambda _b,v=value:resolve(v));buttons.append(button)
        box.append(buttons);self.approval_box.append(box);self.approvals.append(resolve)

    def idle(self,status):
        if self.bridge and self.grant:self.bridge.grants.revoke(self.grant)
        self.grant=None;self.job=None;self.busy=False
        self.entry.set_editable(True);self.resend_pending=False
        for approve in list(self.approvals):approve(False)
        self.clear_button.set_sensitive(True)
        self.status.set_text(status);self.send_button.set_sensitive(True)
        self.stop_button.set_sensitive(False);self.retry_button.set_sensitive(True)
        self.stop_transport()

    def stop(self):
        self.stop_event.set()
        if self.bridge and self.grant:self.bridge.grants.revoke(self.grant)
        for approve in list(self.approvals):approve(False)
        if self.job:self.worker(lambda:self.client.cancel(self.job))
        self.status.set_text('Stopping · browser access revoked')

    def stop_transport(self):
        self.bridge=None
        if self.transport:self.transport.release()

    def shutdown(self):
        self.closed=True;self.stop_event.set()
        if self.bridge and self.grant:self.bridge.grants.revoke(self.grant)
        for approve in list(self.approvals):approve(False)
        if self.transport:self.transport.shutdown()
        self.bridge=None
