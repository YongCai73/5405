import argparse
import asyncio
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from .config import Config
from .store import Store
from .trace import Trace
from .private_files import private_directory, write_private_text
from .skill_runtime import INTERNAL, MANUAL

def output(value):print(json.dumps(value,ensure_ascii=False,indent=2,default=str))

def parser():
    p=argparse.ArgumentParser(description='Meeting Copilot: local retained evidence and private cited QA')
    p.add_argument('--config',default='config.json',help='trusted host configuration; relative data_dir is relative to config')
    sub=p.add_subparsers(dest='command',required=True)
    sub.add_parser('init');sub.add_parser('demo');sub.add_parser('mic-list')
    c=sub.add_parser('create');c.add_argument('meeting');c.add_argument('--title',default='Technical meeting')
    sub.add_parser('list')
    c=sub.add_parser('replay');c.add_argument('meeting');c.add_argument('file')
    c=sub.add_parser('correct');c.add_argument('meeting');c.add_argument('segment');c.add_argument('text');c.add_argument('--revision',type=int,required=True);c.add_argument('--start-ms',type=int);c.add_argument('--end-ms',type=int)
    c=sub.add_parser('gaps');c.add_argument('meeting')
    c=sub.add_parser('approve-folder');c.add_argument('meeting');c.add_argument('root')
    for name in ('refresh-folder','revoke-folder'):
        c=sub.add_parser(name);c.add_argument('folder')
    c=sub.add_parser('folders');c.add_argument('meeting')
    for name in ('grant','revoke'):
        c=sub.add_parser(name);c.add_argument('meeting');c.add_argument('principal')
    c=sub.add_parser('snapshot');c.add_argument('meeting');c.add_argument('--previous',action='append',default=[]);c.add_argument('--folder',action='append',default=[])
    c=sub.add_parser('ask');c.add_argument('meeting');c.add_argument('question');c.add_argument('--snapshot');c.add_argument('--previous',action='append',default=[]);c.add_argument('--folder',action='append',default=[]);c.add_argument('--conversation',default='default');c.add_argument('--skill',choices=['auto',*MANUAL],default='auto',help='auto (default) routes by the trigger phrases in the skill contracts; name a skill to choose it yourself')
    c=sub.add_parser('route',help='explain which skill auto routing would choose; reads no evidence and calls no model');c.add_argument('question')
    sub.add_parser('skills',help='list skill contracts: version, allowed tools and limits')
    c=sub.add_parser('summary');c.add_argument('snapshot')
    c=sub.add_parser('history');c.add_argument('snapshot');c.add_argument('--conversation',default='default');c.add_argument('--across-snapshots',action='store_true')
    c=sub.add_parser('live-status');c.add_argument('meeting')
    c=sub.add_parser('checkpoint');c.add_argument('snapshot');c.add_argument('--conversation',default='default')
    c=sub.add_parser('promote');c.add_argument('meeting');c.add_argument('snapshot');c.add_argument('question');c.add_argument('--conversation',default='default')
    c=sub.add_parser('export');c.add_argument('snapshot');c.add_argument('output');c.add_argument('--conversation',default='default')
    c=sub.add_parser('cleanup');c.add_argument('meeting');c.add_argument('--confirm',required=True,help='must exactly match meeting ID')
    c=sub.add_parser('listen');c.add_argument('meeting');c.add_argument('--source',required=True);c.add_argument('--seconds',type=int,default=30);c.add_argument('--consent',action='store_true');c.add_argument('--download-model',action='store_true')
    c.add_argument('--summary-interval',type=float,default=15)
    c.add_argument('--terms',help='technical terms to help ASR, comma separated, e.g. "SQLite, Kafka"');c.add_argument('--terms-file',help='text file with one term per line (or comma separated)')
    c.add_argument('--low-latency',action='store_true',help='opt-in preset measured on Windows: 4 ASR threads, 300 ms pause cut')
    c=sub.add_parser('asr');c.add_argument('meeting');c.add_argument('audio');c.add_argument('--download-model',action='store_true')
    c.add_argument('--terms');c.add_argument('--terms-file')
    c=sub.add_parser('mcp');c.add_argument('snapshot');c.add_argument('--skill',choices=[*MANUAL,*INTERNAL],default='direct',help='bind the session to one skill: calls to tools outside its allowlist are refused and traced')
    c=sub.add_parser('trace-export');c.add_argument('output')
    c=sub.add_parser('feedback',help='rate one of your stored answers; used only by suggest');c.add_argument('snapshot');c.add_argument('question');c.add_argument('--rating',choices=['up','down'],required=True);c.add_argument('--note',default='');c.add_argument('--conversation',default='default')
    c=sub.add_parser('prefs',help='your saved wording preferences (style only), sent with API questions');c.add_argument('action',choices=['list','add','remove','clear']);c.add_argument('value',nargs='?')
    c=sub.add_parser('suggest',help='on request, analyse your own question history and suggest preferences, skill changes or a new skill; changes nothing')
    c.add_argument('meeting');c.add_argument('--previous',action='append',default=[]);c.add_argument('--min-support',type=int,default=2);c.add_argument('--output')
    c.add_argument('--use-model',action='store_true',help='also send your question texts to the configured provider for suggestions; may incur cost')
    c=sub.add_parser('trace-show',help='print the local trace events of one task or snapshot');c.add_argument('--task');c.add_argument('--snapshot')
    c=sub.add_parser('evaluate');c.add_argument('--output',default='results/report.json');c.add_argument('--stress',action='store_true')
    c.add_argument('--strict',action='store_true',help='exit nonzero when deterministic workflow, policy, or recovery gate fails')
    c.add_argument('--api',action='store_true',help='explicitly run up to 110 configured API requests on synthetic fixtures (5 variants x 22 questions; cases with no retrieved evidence make no request); may incur cost')
    c=sub.add_parser('compare-evaluations',help='write a Markdown comparison of compatible API evaluation JSON reports');c.add_argument('reports',nargs='+');c.add_argument('--output',required=True)
    c=sub.add_parser('native-baseline');c.add_argument('--output',default='results/native-baseline.json')
    return p

def main():
    args=parser().parse_args()
    try:run(args)
    except KeyboardInterrupt:print('Stopped.',file=sys.stderr);raise SystemExit(130)
    except Exception as e:
        # Do not print provider errors, requests, environment values or tracebacks.
        from .provider import ProviderError
        print(json.dumps({'error':e.code if isinstance(e,ProviderError) else type(e).__name__,'detail':str(e) if isinstance(e,(ValueError,PermissionError)) else 'Operation failed; inspect configuration or local capability.'}),file=sys.stderr)
        raise SystemExit(1)

def run(a):
    config_path=Path(a.config)
    if a.command in ('route','skills'):
        # Pure functions of the packaged skill contracts: no configuration, store or model.
        from .skill_runtime import MANUAL,contract_digest,load_contract,route
        if a.command=='route':output(route(a.question));return
        output([{'name':c['name'],'version':c['version'],'contract_sha256':contract_digest(c),'retrieval_plan':c['retrieval_plan'],'allowed_tools':c['allowed_tools'],'output_fields':c['output_fields'],'termination':c['termination'],'routing_phrases':c['routing']['phrases']} for c in map(load_contract,MANUAL)]);return
    if a.command=='compare-evaluations':
        from .model_report import compare_evaluations
        output(compare_evaluations(a.reports,Path(a.output)));return
    if a.command=='init':
        if config_path.exists():raise ValueError('config already exists')
        write_private_text(config_path,json.dumps({k:v for k,v in vars(Config()).items() if not k.startswith('_')},indent=2),exclusive=True);output({'config':str(config_path),'provider':'demo / SIMULATED'});return
    c=Config.load(config_path);root=c.root;private_directory(root)
    for key,rel in [('HF_HOME','cache/huggingface'),('XDG_CACHE_HOME','cache'),('LITELLM_CACHE_DIR','cache/litellm'),('TIKTOKEN_CACHE_DIR','cache/tiktoken')]:os.environ[key]=str(root/rel)
    os.environ['LITELLM_LOCAL_MODEL_COST_MAP']='True'
    from .assistant import Assistant,Workers,LiveSummaries
    from .provider import Provider
    store=Store(root/'evidence.db');trace=Trace(root/'traces.jsonl');assistant=Assistant(store,c.principal,Provider(c),trace);user=c.principal
    try:
        if a.command=='create':store.create(user,a.meeting,a.title);output({'meeting':a.meeting})
        elif a.command=='list':output(store.list_meetings(user))
        elif a.command=='demo':
            from .replay import seed
            if c.provider!='demo':raise ValueError('demo requires provider=demo; use ask for real API')
            folder=seed(store,user,root);sid=store.snapshot(user,'demo',folders=[folder]);result=asyncio.run(assistant.ask(sid,'Compare SQLite and Kafka deployment','demo','compare_options'))
            asyncio.run(assistant.summary_graph.ainvoke({'snapshot':sid}))
            path=root/'demo-export.json';write_private_text(path,json.dumps(store.export(user,sid,'demo'),indent=2));output({'notice':'SIMULATED transcript; deterministic extractive QA; no microphone, ASR or paid API used.','folder_id':folder,'result':result,'export':str(path)})
        elif a.command=='replay':
            from .replay import import_jsonl
            output({'events':import_jsonl(store,user,a.meeting,a.file),'gaps':store.gaps(user,a.meeting)})
        elif a.command=='correct':
            n=uuid.uuid4().hex
            with store.tx() as db:
                store._check(user,a.meeting,True)
                old=db.execute("SELECT * FROM evidence WHERE meeting=? AND kind='segment' AND logical=? ORDER BY revision DESC LIMIT 1",(a.meeting,a.segment)).fetchone()
                if not old:raise ValueError('segment to correct was not found')
                if a.revision<=old['revision']:raise ValueError('correction revision must exceed the current revision')
                start=old['start_ms'] if a.start_ms is None else a.start_ms
                end=old['end_ms'] if a.end_ms is None else a.end_ms
                rid=store.ingest(user,a.meeting,{'event_id':n,'stream':n,'seq':1,'segment_id':a.segment,'revision':a.revision,'start_ms':start,'end_ms':end,'text':a.text,'final':True})
            output({'source_id':rid,'start_ms':start,'end_ms':end})
        elif a.command=='gaps':output(store.gaps(user,a.meeting))
        elif a.command=='approve-folder':output({'folder_id':store.approve(user,a.meeting,a.root),'next':'refresh-folder FOLDER_ID'})
        elif a.command=='refresh-folder':output(store.refresh(user,a.folder))
        elif a.command=='revoke-folder':store.revoke_folder(user,a.folder);output({'revoked':a.folder})
        elif a.command=='folders':output(store.folders(user,a.meeting))
        elif a.command in ('grant','revoke'):store.grant(user,a.meeting,a.principal,a.command=='grant');output({'policy':'updated'})
        elif a.command=='snapshot':output({'snapshot_id':store.snapshot(user,a.meeting,previous=a.previous,folders=a.folder)})
        elif a.command=='ask':
            sid=a.snapshot or store.snapshot(user,a.meeting,previous=a.previous,folders=a.folder)
            if store.snapshot_info(user,sid)['meeting']!=a.meeting:raise ValueError('snapshot meeting mismatch')
            # Printed before the answer runs so a crashed ask can be resumed with --snapshot.
            print(json.dumps({'event':'ask_started','snapshot_id':sid,'conversation':a.conversation,
                              'resume':f'ask {a.meeting} "<same question>" --snapshot {sid} --conversation {a.conversation}'}),file=sys.stderr,flush=True)
            result=asyncio.run(assistant.ask(sid,a.question,a.conversation,a.skill))
            route_note={'event':'skill_selected','task_id':result.get('task_id'),'skill':result.get('skill'),'skill_version':result.get('skill_version'),
                        'route':(result.get('routing') or {}).get('status'),'trace':f"trace-show --task {result.get('task_id')}"}
            if result.get('skill_conflict'):route_note['skill_conflict']=result['skill_conflict']
            print(json.dumps(route_note),file=sys.stderr,flush=True)
            output(result)
        elif a.command=='summary':output(asyncio.run(assistant.summary_graph.ainvoke({'snapshot':a.snapshot}))['result'])
        elif a.command=='history':output(store.conversation_history(user,a.snapshot,a.conversation) if a.across_snapshots else store.private_get(user,a.snapshot,a.conversation))
        elif a.command=='live-status':output({'meeting':store.metadata(user,a.meeting),'streams':store.gaps(user,a.meeting),'latest_shared_summary':store.latest_summary(user,a.meeting)})
        elif a.command=='checkpoint':output(store.checkpoint_get(user,a.snapshot,a.conversation))
        elif a.command=='promote':output({'source_id':store.promote(user,a.snapshot,a.conversation,a.question,a.meeting)})
        elif a.command=='export':write_private_text(a.output,json.dumps(store.export(user,a.snapshot,a.conversation),indent=2));output({'export':a.output})
        elif a.command=='cleanup':
            if a.confirm!=a.meeting:raise ValueError('confirmation mismatch')
            store.cleanup(user,a.meeting)
            from local_meeting_ai.infrastructure.storage import MeetingStorage
            from local_meeting_ai.paths import AppPaths
            MeetingStorage(AppPaths(root),0).delete_meeting(a.meeting)
            output({'deleted':a.meeting,'note':'logical DB deletion and meeting media cleanup; existing exports/traces/backups are separate retained artifacts, no secure erasure guarantee'})
        elif a.command=='mic-list':
            from .audio import microphones
            output(microphones())
        elif a.command=='listen':
            from .audio import listen,read_terms
            terms=read_terms(a.terms,a.terms_file)
            if not 1<=a.summary_interval<=3600:raise ValueError('summary interval 1..3600 seconds')
            workers=Workers(assistant);summaries=LiveSummaries(workers,a.meeting,a.summary_interval)
            def status(data):
                print(json.dumps({**data,'summary_completed':summaries.completed,'summary_failures':summaries.failures,'summary_last_error':summaries.last_error,'summary_snapshot':summaries.last_snapshot}),file=sys.stderr,flush=True)
            try:
                result=listen(store,user,a.meeting,root,a.source,a.seconds,a.consent,c.asr_model,a.download_model,trace,on_status=status,terms=terms,low_latency=a.low_latency)
            finally:summaries.close();workers.close()
            result['background_summary_snapshot']=summaries.last_snapshot
            result['background_summary_failures']=summaries.failures
            result['background_summary_completed']=summaries.completed
            result['background_summary_last_error']=summaries.last_error
            output(result)
        elif a.command=='asr':
            from .audio import LocalASR,read_terms,sentence_segments,word_fragments
            with store.lock:store._check(user,a.meeting,True)
            terms=read_terms(a.terms,a.terms_file)
            asr=LocalASR(root,c.asr_model,a.download_model,terms);stream=uuid.uuid4().hex
            try:
                rows=list(sentence_segments(word_fragments(asr.transcribe(a.audio))))
                for i,s in enumerate(rows,1):store.ingest(user,a.meeting,{'event_id':stream+str(i),'stream':stream,'seq':i,'segment_id':stream+str(i),'revision':1,'start_ms':s.start_ms,'end_ms':s.end_ms,'text':s.text,'final':True})
                output({'local_asr':True,'segments':len(rows),'model':c.asr_model,'glossary':getattr(asr,'prompt',None),'text':' '.join(s.text for s in rows)})
            finally:asr.close()
        elif a.command=='mcp':
            from .mcp_server import server
            from .service import EvidenceService
            from .skill_runtime import load_contract,policy_for
            from .trace import task_trace_context
            contract=load_contract(a.skill);service=EvidenceService(store,user,a.snapshot,trace,policy_for(contract,'mcp'))
            # One task ID per MCP session groups its tool calls in the local trace.
            with task_trace_context(task_id='mcp-'+uuid.uuid4().hex,skill=contract['name'],skill_version=contract['version']):
                service.info();server(service).run(transport='stdio')
        elif a.command=='feedback':
            from .meta_suggest import add_feedback
            output(add_feedback(store,user,a.snapshot,a.conversation,a.question,a.rating,a.note))
        elif a.command=='prefs':
            from .meta_suggest import preferences,set_preferences
            current=preferences(store,user)
            if a.action=='add':
                if not a.value:raise ValueError('prefs add needs the preference text')
                current=set_preferences(store,user,current+[a.value])
            elif a.action=='remove':
                if not a.value or not a.value.isdigit() or not 1<=int(a.value)<=len(current):raise ValueError('prefs remove needs the number shown by prefs list')
                current=set_preferences(store,user,current[:int(a.value)-1]+current[int(a.value):])
            elif a.action=='clear':current=set_preferences(store,user,[])
            output({'preferences':[{'number':n,'text':t} for n,t in enumerate(current,1)],'applies_to':'wording of API answers only; never scope, tools or permissions'})
        elif a.command=='suggest':
            from .meta_suggest import suggest
            if a.use_model and c.provider=='demo':raise ValueError('--use-model needs a configured API provider')
            sid=store.snapshot(user,a.meeting,previous=a.previous)
            report=asyncio.run(suggest(store,user,sid,trace,Provider(c) if a.use_model else None,a.min_support))
            if a.output:write_private_text(a.output,json.dumps(report,indent=2,ensure_ascii=False));output({'report':a.output,'suggestions':[{k:s[k] for k in ('kind','title','support')} for s in report['suggestions']]})
            else:output(report)
        elif a.command=='trace-show':
            if not a.task and not a.snapshot:raise ValueError('give --task or --snapshot')
            output(trace.rows(a.task,a.snapshot,lambda sid:store.snapshot_info(user,sid)))
        elif a.command=='trace-export':output({'redacted_events':trace.redacted_export(a.output,lambda sid:store.snapshot_info(user,sid)),'format':'local NDJSON; external Langfuse upload/hosting not configured'})
        elif a.command=='evaluate':
            from .evaluation import evaluate
            result=evaluate(Path(a.output),root/'evaluation',stress=a.stress,config=c if a.api else None)
            output(result)
            if a.strict and not result['release_gate_passed']:
                raise ValueError('deterministic evaluation release gate failed; inspect the report')
        elif a.command=='native-baseline':
            from .native_baseline import run_native
            output(asyncio.run(run_native(c,root/'native-evaluation',Path(a.output))))
    finally:store.close()

if __name__=='__main__':main()
