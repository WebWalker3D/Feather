"""On-demand isolated-world WebKit observation and guarded browser operations."""
from __future__ import annotations
import base64
import io
import json
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit
from gi.repository import GLib, WebKit

from .engine import WORLD
SCRIPT = r'''
(() => {
 const args = ARGS;
 const state = globalThis.__featherKairo || (globalThis.__featherKairo = {generation:GENERATION, elements:new Map(), next:0});
 const visible = el => {const r=el.getBoundingClientRect(), s=getComputedStyle(el);return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden'};
 const fingerprint = el => JSON.stringify([el.tagName,el.getAttribute('type'),el.getAttribute('href'),el.getAttribute('role'),el.getAttribute('aria-label'),el.getAttribute('name'),el.getAttribute('id'),el.form?.action,el.form?.method,el.disabled,el.readOnly,(['INPUT','TEXTAREA','SELECT'].includes(el.tagName)||el.isContentEditable)?'':safeText(el).slice(0,500)]);
 const forbidden = el => !!el.closest('input,textarea,select,[contenteditable],script,style,noscript,[hidden],[aria-hidden="true"]');
 const safeText = el => {
   const walk=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);let n,text='',count=0;
   while((n=walk.nextNode())&&count++<2000&&text.length<2000){if(n.parentElement&&!forbidden(n.parentElement)&&visible(n.parentElement))text+=n.textContent;}
   return text.trim().slice(0,2000);
 };
 if(args.generation && args.generation !== state.generation) throw Error('Stale document; inspect again');
 if(args.operation === 'inspect') {
   let text='', truncated=false;
   const offset=Math.max(0, Math.min(args.offset||0,1000000));
   const walker=document.createTreeWalker(document.body||document.documentElement,NodeFilter.SHOW_TEXT);
   let n, skipped=0, nodes=0;
   while((n=walker.nextNode())) {
     if(++nodes>10000){truncated=true;break;}
     const el=n.parentElement;if(!el||forbidden(el)||!visible(el))continue;
     const value=n.textContent.trim();if(!value)continue;
     const chunk=value+'\n';
     if(skipped+chunk.length<=offset){skipped+=chunk.length;continue;}
     const part=chunk.slice(Math.max(0,offset-skipped)); skipped+=chunk.length;
     if(text.length+part.length>32000){text+=part.slice(0,32000-text.length);truncated=true;break;}
     text+=part;
   }
   let selection='';const sel=getSelection();
   if(sel&&sel.rangeCount) {
     const r=sel.getRangeAt(0);const container=r.commonAncestorContainer.nodeType===1?r.commonAncestorContainer:r.commonAncestorContainer.parentElement;
     if(container&&!forbidden(container)&&!container.querySelector('input,textarea,select,[contenteditable]'))selection=sel.toString().slice(0,4000);
   }
   const elements=[];
   for(const el of document.querySelectorAll('a[href],button,input,textarea,select,[role="button"],[contenteditable="true"]')) {
     if(!visible(el)||elements.length>=80)continue;
     const fp=fingerprint(el);let id;for(const [key,value] of state.elements){if(value.el===el&&value.fp===fp){id=key;break;}}
     if(!id){id='e'+(++state.next);state.elements.set(id,{el,fp});}
     elements.push({id,role:el.getAttribute('role')||el.tagName.toLowerCase(),name:(el.getAttribute('aria-label')||((['INPUT','TEXTAREA','SELECT'].includes(el.tagName)||el.isContentEditable)?'':safeText(el))||el.getAttribute('placeholder')||'').slice(0,200),href:el.tagName==='A'?el.href.slice(0,2000):undefined});
   }
   if(state.elements.size>400){for(const [id,item]of state.elements)if(!item.el.isConnected)state.elements.delete(id);}
   const headings=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(el=>visible(el)&&!forbidden(el)).slice(0,40).map(el=>({level:Number(el.getAttribute('aria-level')||el.tagName.slice(1))||null,text:safeText(el)}));
   return JSON.stringify({generation:state.generation,text,text_truncated:truncated,offset,selection,elements,headings,
      unsafe_image:!!document.querySelector('input,textarea,select,[contenteditable],iframe,frame,object,embed')||Array.from(document.querySelectorAll('*')).some(el=>el.tagName.includes('-')||el.shadowRoot),
      coverage:'Top-level visible DOM text; input values excluded; frame text not captured'});
 }
 const record=state.elements.get(args.element);const el=record?.el;
 if(args.operation==='click'||args.operation==='fill') {
   if(!el||!el.isConnected||!visible(el)||fingerprint(el)!==record.fp)throw Error('Stale element; inspect again');
   if(args.operation==='fill') {
     if(!['INPUT','TEXTAREA'].includes(el.tagName)||el.disabled||el.readOnly)throw Error('Element is not an editable field');
     if(/password|hidden|file|submit|button|image|checkbox|radio/i.test(el.type)||/cc-|password|one-time-code/i.test(el.autocomplete||'')||/card|cvv|cvc|password|payment/i.test((el.name||'')+' '+(el.id||'')))throw Error('Protected field');
     const setter=Object.getOwnPropertyDescriptor(el.tagName==='INPUT'?HTMLInputElement.prototype:HTMLTextAreaElement.prototype,'value').set;
     setter.call(el,args.text);el.dispatchEvent(new Event('input',{bubbles:true}));el.dispatchEvent(new Event('change',{bubbles:true}));
   }else el.click();
 } else if(args.operation==='scroll') window.scrollBy(0,args.amount);
 else throw Error('Unsupported page operation');
 return JSON.stringify({status:'performed',operation:args.operation,generation:state.generation});
})()
'''

class BrowserAdapter:
    def __init__(self, window, approve=None):
        self.window, self.approve = window, approve

    def tabs(self):
        return [{'id':t.key,'title':t.title[:200], 'url':t.uri[:512], 'url_truncated':len(t.uri)>512,
                 'awake':t.view is not None,'loading':bool(t.view and t.view.is_loading())}
                for t in self.window.ordered_tabs()[:200]]

    def tab(self, key):
        return next((t for t in self.window.ordered_tabs() if t.key==key), None)

    def evaluate(self, tab, args, callback):
        if tab and tab.view is None and tab.uri=='about:blank':
            # Native placeholders have no DOM. Bind approval to this exact widget
            # incarnation, so leaving/recreating a blank tab invalidates old actions.
            placeholder=tab.container.get_first_child()
            saved=getattr(tab,'_kairo_native_identity',None)
            if saved is None or saved[0] is not placeholder:
                saved=(placeholder,'native-'+uuid.uuid4().hex)
                tab._kairo_native_identity=saved
            if args.get('operation')!='inspect':
                callback({'error':'Native blank tab has no page elements; navigate first'});return
            callback({'generation':saved[1],'status':'unavailable','text':'','selection':'','elements':[],
                      'headings':[],'unsafe_image':True,'coverage':'Native blank tab; no page loaded'})
            return
        if not tab or not tab.view or tab.view.is_loading():
            callback({'error':'Page is unavailable or still loading'});return
        view=tab.view; uri=view.get_uri()
        script=SCRIPT.replace('GENERATION',json.dumps(uuid.uuid4().hex)).replace('ARGS',json.dumps(args),1)
        def done(source,result,*_):
            try:
                value=json.loads(source.evaluate_javascript_finish(result).to_string())
                if tab.view is not view or view.get_uri()!=uri or view.is_loading():
                    raise ValueError('Stale page changed during observation')
                callback(value)
            except Exception as exc: callback({'error':str(exc)[:300]})
        view.evaluate_javascript(script,-1,WORLD,None,None,done,None)

    def capture(self, callback, include_image=True, tab=None, offset=0):
        tab=tab or self.window.current_tab()
        if not tab:
            callback({'error':'No active tab'});return
        def observed(data):
            data.update(images_allowed=include_image,tab_id=tab.key,url=tab.uri[:2000],title=tab.title[:200],tabs=self.tabs(),
                        captured_at=datetime.now(timezone.utc).isoformat())
            if data.get('error'):
                data.update(status='unavailable',page_error=data.pop('error'),text='',selection='',elements=[],
                            coverage='No readable page content is available for this observation')
            else:
                data.setdefault('status','observed')
            data['image_status']='omitted: disabled' if not include_image else 'omitted: unsafe fields, frames or unavailable page'
            if not include_image or data.get('status')=='unavailable' or data.get('unsafe_image'):callback(data);return
            view=tab.view;generation=data['generation']
            def snap_done(source,result,*_):
                try:
                    surface=source.get_snapshot_finish(result)
                    def checked(current):
                        if current.get('generation')!=generation or current.get('unsafe_image') or current.get('error'):
                            data['image_status']='omitted: page changed during capture';callback(data);return
                        stream=io.BytesIO(surface.save_to_png_bytes().get_data())
                        if len(stream.getvalue()) > 4*1024*1024:
                            data['image_status']='omitted: viewport exceeds image limit'
                        else:
                            data['image_base64']=base64.b64encode(stream.getvalue()).decode()
                            data['image_status']='included'
                        callback(data)
                    self.evaluate(tab,{'operation':'inspect'},checked)
                except Exception as exc:
                    data['image_status']='omitted: viewport capture unavailable';callback(data)
            view.get_snapshot(WebKit.SnapshotRegion.VISIBLE,WebKit.SnapshotOptions.NONE,None,snap_done,None)
        self.evaluate(tab,{'operation':'inspect','offset':offset},observed)

    def dispatch(self, args, callback, *, default_tab, valid):
        try:
            valid()
            operation=args.get('operation')
            if operation=='list_tabs':callback({'tabs':self.tabs()});return
            tab=self.tab(args.get('tab_id') or default_tab)
            if operation in {'inspect','viewport'}:
                if not tab:raise ValueError('Tab no longer exists')
                if not tab.view and tab.uri!='about:blank':tab.wake();callback({'status':'waking','tab_id':tab.key});return
                self.capture(callback,include_image=operation=='viewport',tab=tab,offset=args.get('offset',0));return
            if operation not in {'open_tab','select_tab','navigate','click','fill','scroll','back','forward','reload'}:
                raise ValueError('Unsupported browser operation')
            if operation in {'open_tab','navigate'}:
                uri=args.get('url',''); parsed=urlsplit(uri)
                if len(uri)>2000 or parsed.scheme not in ('https','http') or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError('Only HTTP(S) addresses without credentials are supported')
            if operation!='open_tab' and not tab:raise ValueError('Tab no longer exists')
            if operation=='fill' and (not isinstance(args.get('text'),str) or len(args['text'])>4000):raise ValueError('Invalid field text')
            if operation=='scroll' and (type(args.get('amount')) is not int or abs(args['amount'])>4000):raise ValueError('Invalid scroll amount')
            def perform(approved):
                try:
                    valid()
                    if not approved:raise PermissionError('Browser action declined')
                    if operation=='open_tab':
                        made=self.window.new_tab(args['url']);callback({'status':'opened','tab_id':made.key});return
                    if self.tab(tab.key) is not tab:raise ValueError('Tab no longer exists')
                    def checked(data):
                        try:
                            valid()
                            if data.get('error') or not args.get('generation') or data.get('generation')!=args['generation']:
                                raise ValueError('Stale document; inspect again')
                            if operation=='select_tab':self.window.tab_view.set_selected_page(tab.page)
                            elif operation in {'navigate','back','forward','reload'}:
                                if tab.dirty:raise ValueError('Unsaved form changes; navigate manually or save first')
                                if operation=='navigate':tab.navigate(args['url'])
                                else:
                                    if tab.view is None:raise ValueError('No loaded page for this operation')
                                    getattr(tab.view,{'back':'go_back','forward':'go_forward','reload':'reload'}[operation])()
                            else:self.evaluate(tab,args,callback);return
                            callback({'status':'performed','operation':operation,'tab_id':tab.key})
                        except Exception as exc:callback({'error':str(exc)[:300]})
                    self.evaluate(tab,{'operation':'inspect'},checked)
                except Exception as exc:callback({'error':str(exc)[:300]})
            # Reject stale requests before prompting; recheck after approval as well.
            def preflight(data):
                if operation!='open_tab' and (data.get('error') or not args.get('generation') or data.get('generation')!=args['generation']):
                    callback({'error':'Stale document; inspect again'});return
                detail=dict(args)
                if operation in {'click','fill'}:
                    target=next((item for item in data.get('elements',[]) if item['id']==args.get('element')),None)
                    if not target:callback({'error':'Stale element; inspect again'});return
                    detail['target']=target
                if self.approve:self.approve(detail,perform)
                else:callback({'error':'Browser action requires panel approval'})
            if operation=='open_tab':preflight({})
            else:self.evaluate(tab,{'operation':'inspect'},preflight)
        except Exception as exc:callback({'error':str(exc)[:300]})
