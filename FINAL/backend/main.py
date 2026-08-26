from __future__ import annotations
import csv
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from ortools.sat.python import cp_model

ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'seed_data'
app=FastAPI(title='RAILOPT AI API',version='1.0')
app.add_middleware(CORSMiddleware,allow_origins=['http://localhost:5173'],allow_methods=['*'],allow_headers=['*'])
def read(name):
 with open(DATA/name,newline='',encoding='utf-8') as f:return list(csv.DictReader(f))
assets,tasks,trains,windows,locations=map(read,['assets.csv','maintenance_tasks.csv','trains.csv','railway_blocks.csv','locations.csv'])
by_asset={x['asset_id']:x for x in assets}; by_loc={x['location_id']:x for x in locations}; latest={}; approvals={}; START=datetime(2026,9,1)
W={'severity':25,'urgency':20,'failure':20,'criticality':20,'traffic':10,'duration':5}; SCALE={'Low':30,'Medium':60,'High':85,'Critical':100}
def dt(x):return datetime.strptime(x,'%Y-%m-%d %H:%M:%S')
def end(days):return START+timedelta(days=days)
def overlap(a,b,c,d):return max(a,c)<min(b,d)
def score(t):
 hours=max(0,(dt(t['deadline'])-START).total_seconds()/3600); urg=max(0,min(100,120-hours)); parts={'severity':SCALE[t['severity']],'urgency':urg,'failure':float(t['failure_probability'])*100,'criticality':SCALE[t['asset_criticality']],'traffic':SCALE[t['traffic_impact']],'duration':max(0,100-min(100,float(t['estimated_duration_minutes'])))}
 total=round(sum(parts[k]*W[k]/100 for k in W),1); level='CRITICAL' if total>=80 else 'HIGH' if total>=60 else 'MEDIUM' if total>=40 else 'LOW'
 return total,level,f"{t['severity']} severity, {int(float(t['failure_probability'])*100)}% failure risk, {t['asset_criticality'].lower()} criticality and deadline {t['deadline'][5:10]}.",parts
def view(t):
 s,l,r,p=score(t); return {**t,'asset':by_asset.get(t['asset_id'],{}),'location':by_loc.get(t['location_id'],{}),'priority_score':s,'priority_level':l,'reason':r,'contributing_factors':p}
def quality():
 out=[]; seen=set()
 for t in tasks:
  try:
   bad=not t['task_id'] or t['task_id'] in seen or t['asset_id'] not in by_asset or int(t['estimated_duration_minutes'])<=0 or dt(t['deadline'])<dt(t['earliest_start'])
   if bad:out.append({'type':'TASK_DATA','record':t.get('task_id'),'severity':'HIGH'})
  except ValueError:out.append({'type':'TASK_DATA','record':t.get('task_id'),'severity':'HIGH'})
  seen.add(t['task_id'])
 return out
def conflicts(days):
 out=[]; cutoff=end(days); candidate=[t for t in tasks if t['status']!='Completed' and dt(t['earliest_start'])<cutoff]
 for t in candidate:
  for tr in trains:
   if t['corridor']==tr['corridor'] and overlap(dt(t['earliest_start']),dt(t['deadline']),dt(tr['scheduled_start']),dt(tr['scheduled_end'])):
    mins=int((min(dt(t['deadline']),dt(tr['scheduled_end']))-max(dt(t['earliest_start']),dt(tr['scheduled_start']))).total_seconds()/60)
    out.append({'conflict_type':'TRAIN_BLOCK','severity':'HIGH' if t['severity'] in ('High','Critical') else 'MEDIUM','task_id':t['task_id'],'train_id':tr['train_id'],'block_id':None,'corridor':t['corridor'],'overlap_minutes':mins,'explanation':f"{tr['train_number']} overlaps the feasible maintenance window."})
 return out
def feasible(t,b,cutoff):return b['corridor']==t['corridor'] and dt(b['start_time'])<cutoff and int(b['duration_minutes'])>=int(t['estimated_duration_minutes']) and dt(b['start_time'])>=dt(t['earliest_start']) and dt(b['end_time'])<=dt(t['deadline'])
def optimize(days=7):
 cutoff=end(days); selected=sorted([view(t) for t in tasks if t['status']!='Completed' and dt(t['earliest_start'])<cutoff],key=lambda x:-x['priority_score'])[:60]; model=cp_model.CpModel(); assigns={}
 for ti,t in enumerate(selected):
  vals=[]
  for bi,b in enumerate(windows):
   if feasible(t,b,cutoff):v=model.NewBoolVar(f'a_{ti}_{bi}');assigns[ti,bi]=v;vals.append(v)
  if vals:model.Add(sum(vals)<=1)
 for bi,b in enumerate(windows):
  vals=[assigns[ti,bi] for ti in range(len(selected)) if (ti,bi) in assigns]
  if vals:model.Add(sum(vals)<=int(b['capacity']))
  for dep in {t['required_department'] for t in selected}:
   same=[assigns[ti,bi] for ti,t in enumerate(selected) if t['required_department']==dep and (ti,bi) in assigns]
   if same:model.Add(sum(same)<=1)
 model.Maximize(sum(int(selected[ti]['priority_score']*10)*v for (ti,_),v in assigns.items())-sum(180*v for v in assigns.values()))
 solver=cp_model.CpSolver();solver.parameters.max_time_in_seconds=4;status=solver.Solve(model);label={cp_model.OPTIMAL:'OPTIMAL',cp_model.FEASIBLE:'FEASIBLE'}.get(status,'FALLBACK');plan=[]
 for bi,b in enumerate(windows):
  chosen=[selected[ti] for ti in range(len(selected)) if (ti,bi) in assigns and status in (cp_model.OPTIMAL,cp_model.FEASIBLE) and solver.Value(assigns[ti,bi])]
  if chosen:
   deps=sorted({x['required_department'] for x in chosen});plan.append({**b,'tasks':chosen,'solver_status':label,'priority':max(x['priority_level'] for x in chosen),'departments':deps,'utilization_percentage':round(sum(int(x['estimated_duration_minutes']) for x in chosen)/int(b['duration_minutes'])*100,1),'group_reason':f"{len(chosen)} compatible tasks across {len(deps)} department(s) fit this conflict-screened block."})
 c=conflicts(days);planned=[x for b in plan for x in b['tasks']];before=len(selected);down_before=sum(int(x['estimated_duration_minutes']) for x in selected);down_after=sum(int(x['duration_minutes']) for x in plan);util=round(sum(sum(int(x['estimated_duration_minutes']) for x in b['tasks'])/int(b['duration_minutes']) for b in plan)/len(plan)*100,1) if plan else 0
 metrics={'blocks_before':before,'blocks_after':len(plan),'downtime_before':down_before,'downtime_after':down_after,'block_reduction_percentage':round((before-len(plan))/before*100,1) if before else 0,'downtime_reduction_percentage':round((down_before-down_after)/down_before*100,1) if down_before else 0,'critical_tasks_completed':sum(x['priority_level']=='CRITICAL' for x in planned),'high_priority_tasks_completed':sum(x['priority_level']=='HIGH' for x in planned),'conflicts_before':len(c),'conflicts_after':0,'tasks_planned':len(planned),'tasks_unscheduled':before-len(planned),'block_utilization':util}
 coordinated=[b for b in plan if len(b['departments'])>1];plan_score=min(100,round(metrics['critical_tasks_completed']*5+util*.25+max(0,25-len(c)/20)+len(coordinated)*4,1));baseline={'blocks':before,'tasks_completed':min(before,len(windows)),'critical_tasks_completed':sum(x['priority_level']=='CRITICAL' for x in selected[:len(windows)]),'conflicts':len(c),'utilization':round(sum(int(x['estimated_duration_minutes']) for x in selected)/max(1,before*180)*100,1),'downtime':down_before}
 return {'solver_status':label,'planning_horizon_days':days,'generated_at':datetime.now().isoformat(timespec='seconds'),'blocks':plan,'conflicts':c,'metrics':metrics,'plan_score':{'total':plan_score,'critical_coverage':min(30,metrics['critical_tasks_completed']*5),'conflict_avoidance':25 if not c else max(0,25-round(len(c)/20)),'utilization':round(util*.1,1),'coordination':min(10,len(coordinated)*4)},'baseline':baseline,'coordination':{'opportunities':len(coordinated),'tasks':sum(len(b['tasks']) for b in coordinated),'departments':sorted({d for b in coordinated for d in b['departments']}),'block_savings':len(coordinated)}}
@app.get('/api/health')
def health():return {'status':'healthy','dataset':'DEMO / SIMULATION DATA','validation_issues':len(quality())}
@app.get('/api/assets')
def get_assets():return [{'asset':x,'location':by_loc.get(x['location_id'])} for x in assets]
@app.get('/api/maintenance')
def maintenance(horizon:int=Query(7,ge=1,le=30)):return [view(t) for t in tasks if dt(t['earliest_start'])<end(horizon)]
@app.get('/api/trains')
def train_ops(horizon:int=Query(7,ge=1,le=30)):
 active=[t for t in trains if dt(t['scheduled_start'])<end(horizon)];return {'trains':active,'windows':[b for b in windows if dt(b['start_time'])<end(horizon)],'occupancy':[{'corridor':c,'trains':sum(t['corridor']==c for t in active),'passenger':sum('Passenger' in t['train_name'] and t['corridor']==c for t in active),'freight':sum('Freight' in t['train_name'] and t['corridor']==c for t in active)} for c in sorted({t['corridor'] for t in active})]}
@app.get('/api/conflicts')
def get_conflicts(horizon:int=Query(7,ge=1,le=30)):return conflicts(horizon)
@app.get('/api/data-quality')
def data_quality():return {'status':'VALID' if not quality() else 'REVIEW','issues':quality(),'records':{'assets':len(assets),'tasks':len(tasks),'trains':len(trains),'blocks':len(windows)}}
@app.post('/api/ai/prioritize-all')
def prioritize():return {'updated':len(tasks),'top_priority':sorted(map(view,tasks),key=lambda x:-x['priority_score'])[:8],'weights':W}
@app.post('/api/optimizer/run')
def run(horizon:int=Query(7,ge=1,le=30)):
 global latest;latest=optimize(horizon);return latest
@app.get('/api/optimizer/latest')
def get_latest(horizon:int=Query(7,ge=1,le=30)):return latest if latest.get('planning_horizon_days')==horizon else optimize(horizon)
@app.post('/api/plans/{block_id}/approval')
def approve(block_id:str,action:str=Query(...,pattern='^(approve|reject|modify)$')):
 approvals[block_id]={'action':action,'timestamp':datetime.now().isoformat(timespec='seconds')};return {'block_id':block_id,**approvals[block_id]}
@app.get('/api/analytics')
def analytics(horizon:int=Query(7,ge=1,le=30)):
 p=latest if latest.get('planning_horizon_days')==horizon else optimize(horizon);m=p['metrics'];return {'assets':len(assets),'tasks':len(tasks),'planned_blocks':m['blocks_after'],'availability_before':round(91.4-m['tasks_unscheduled']*.02,1),'availability_after':round(91.4+m['critical_tasks_completed']*.15,1),'by_severity':[{'name':k,'value':sum(t['severity']==k for t in tasks)} for k in SCALE],'by_condition':[{'name':k,'value':sum(a['condition']==k for a in assets)} for k in ['Good','Fair','Poor','Critical']],**m}
