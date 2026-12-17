"""Write one task-scoped teacher edit per source in the native six-skill collection."""

import argparse
import fcntl
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path

import httpx

from experiments.RL.common.runtime import ROOT, save
from scripts.wildclawbench.paid_judge import credential

from .deepseek_source import source_service
from .task_scoped_edit import OUTPUT_TOKENS, PROMPT, edit_one, editor_prompt
from .tasks_v3 import source_slots


def read(path):
    return json.loads(path.read_text())


def write_rows(path, rows):
    tmp = path.with_suffix('.jsonl.tmp')
    with tmp.open('w') as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + '\n')
    os.replace(tmp, path)


def load_sources(path, expected):
    if not path.is_file():
        return {}
    rows = {}
    for line in path.read_text().splitlines():
        row = json.loads(line)
        if row['role_in_pair'] != 'source':
            continue
        slot = row['slot_id']
        spec = expected[slot]
        if slot in rows or any(row[k] != spec[k] for k in ('skill_id', 'split')):
            raise ValueError(f'Conflicting source slot {slot}')
        rows[slot] = row
    return rows


def collect(native_run, run_id, seed_path):
    evidence = ROOT / 'evidence/RL' / run_id
    data = ROOT / 'datasets/synthetic' / run_id
    artifacts = ROOT / 'artifacts/RL' / run_id
    records = ROOT / 'datasets/synthetic' / native_run / 'public-trajectories.jsonl'
    native_summary = ROOT / 'artifacts/RL' / native_run / 'summary.json'
    for directory in (evidence, data, artifacts):
        directory.mkdir(parents=True, exist_ok=True)
    expected = {s['task_id']: s for s in source_slots()}
    limits = read(Path(__file__).resolve().parents[1] / 'configs/edit-config-v3.json')
    budget = limits['budgets']
    cfg = {'max_tokens': OUTPUT_TOKENS, 'context_length': 1048576,
           'provider_budget': {'max_requests': budget['requests'], 'max_tokens': budget['tokens'],
                               'max_cost_usd': budget['cost_usd'], 'request_timeout_seconds': budget['request_seconds']}}
    workers = limits['collection_workers']
    with (evidence / 'collection.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan_path = evidence / 'plan.json'
        plan = {'question': 'Can the current-task editor preserve verified events and propose only requested missing steps?',
                'native_run': native_run, 'planned': len(expected), 'train_validation_test': [48, 6, 6],
                'metrics': 'Exact preservation of original messages; actual local receipt and verification for this task. Utility is secondary.',
                'unknown': 'Missing source, writer, or execution evidence. Proposed events alone never establish success.',
                'resource_limits': cfg, 'writer_wall_seconds': budget['wall_seconds'], 'workers': workers,
                'native_wait_limit_seconds': 86400, 'reused_candidate': str(seed_path.relative_to(ROOT)) if seed_path else None,
                'stop': 'All source slots terminal, native producer terminal, wall budget reached, or metered bridge circuit open.',
                'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()}
        if plan_path.exists():
            if read(plan_path) != plan or (evidence / 'writer-prompt.txt').read_bytes() != PROMPT.read_bytes():
                raise ValueError('Run settings or writer prompt changed; use a distinct run')
        else:
            save(plan_path, plan)
            (evidence / 'writer-prompt.txt').write_bytes(PROMPT.read_bytes())

        seed = read(seed_path) if seed_path else None
        seed_sft = None
        if seed_path:
            seed_train = ROOT / 'datasets/synthetic' / seed_path.parent.parent.name / 'train.jsonl'
            if seed_train.is_file():
                seed_sft = json.loads(seed_train.read_text())
        result_dir = evidence / 'results'
        result_dir.mkdir(exist_ok=True)
        done = {p.stem: read(p) for p in result_dir.glob('*.json')}
        key = credential({'credential_env_var': 'DS', 'credential_file': str(ROOT/'key.env')})
        summary_path = artifacts/'summary.json'
        old = read(summary_path) if summary_path.is_file() else {}
        elapsed_writer = old.get('writer_wall_seconds', 0)
        started = old.get('started_unix', time.time())
        provider_meter = evidence/'logs/provider/bridge-usage.json'

        def process(item):
            slot, row = item
            identity = {k: row[k] for k in ('task_id', 'task_family_id', 'skill_id', 'split', 'slot_id')}
            case = evidence/'cases'/slot
            candidate_path = case / 'candidate.json'
            sft = None
            if seed is not None and row['task_id'] == seed['task_id']:
                if seed['prompt'] != editor_prompt(row) or any(
                    seed[k] != row[k] for k in ('split','execution_path','receipt_review_path')
                ):
                    raise ValueError('Seed candidate differs from the supplied native record')
                candidate, candidate_path, sft = seed, seed_path, seed_sft
            elif case.exists():
                raise RuntimeError(f'Interrupted case {slot} requires inspection of its retained writer evidence')
            else:
                try:
                    candidate, sft = edit_one(row, service, case, records)
                except (httpx.HTTPError, ValueError, KeyError, OSError) as error:
                    candidate = {**identity, 'decision':'unknown', 'format_valid': None,
                                 'reason': f'{type(error).__name__}: {str(error)[:240]}'}
                    if candidate_path.is_file():
                        raise
                    save(candidate_path,candidate)
            compact = {k: v for k,v in candidate.items() if k not in {
                'prompt','completion','trajectory','expanded_trajectory','assembled_trajectory'
            }}
            compact.update(identity, candidate_evidence_path=str(candidate_path.relative_to(ROOT)))
            if sft is not None:
                if sft['split'] != 'train' or sft['completion'] != candidate['completion']:
                    raise ValueError('Supervision is not bound to the train candidate')
                sft = {**sft, 'slot_id':slot}
            value = {'candidate':compact, 'supervised':sft}
            save(result_dir/f'{slot}.json',value)
            return slot,value

        def publish(status):
            ordered = [done[slot] for slot in expected if slot in done]
            candidates = [item['candidate'] for item in ordered]
            supervised = [item['supervised'] for item in ordered if item['supervised'] is not None]
            measured = [c['format_valid'] for c in candidates if isinstance(c.get('format_valid'),bool)]
            write_rows(data/'candidates.jsonl',candidates)
            write_rows(data/'supervised.jsonl',supervised)
            summary = {'status':status, 'run_id':run_id, 'planned':len(expected), 'seen':len(candidates),
                       'uncovered':sorted(expected.keys()-done.keys()), 'supervised_train':len(supervised),
                       'format':{'eligible':len(measured),'pass':sum(measured),'fail':len(measured)-sum(measured),
                                 'unknown':len(candidates)-len(measured),'not_run':len(expected)-len(done)},
                       'decisions':dict(Counter(c['decision'] for c in candidates)), 'started_unix':started,
                       'writer_wall_seconds':round(elapsed_writer,2), 'wall_seconds':round(time.time()-started,2),
                       'provider':read(provider_meter) if provider_meter.is_file() else None}
            save(summary_path,summary)
            return summary

        publish('running')
        with source_service(cfg,evidence,api_key=key) as service, ThreadPoolExecutor(max_workers=workers) as pool:
            while True:
                available = load_sources(records,expected)
                pending = [(slot,row) for slot,row in available.items() if slot not in done]
                if provider_meter.exists() and read(provider_meter).get('consecutive_errors',0) >= 2:
                    return publish('infrastructure_error')
                if len(done)==len(expected):
                    return publish('completed')
                if elapsed_writer >= budget['wall_seconds'] or time.time()-started >= 86400+budget['wall_seconds']:
                    return publish('budget_exhausted')
                if pending:
                    tick = time.monotonic()
                    done.update(pool.map(process,pending[:workers]))
                    elapsed_writer += time.monotonic()-tick
                    publish('running')
                    continue
                if native_summary.is_file() and read(native_summary)['status'] in {
                    'completed','failed','incomplete','provider_budget_exhausted',
                    'wall_budget_exhausted','consecutive_infrastructure_failures'
                }:
                    # The producer writes its final public corpus before its terminal summary.
                    if load_sources(records,expected).keys() - done.keys():
                        continue
                    return publish('incomplete')
                time.sleep(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-run',required=True)
    parser.add_argument('--run-id',required=True)
    parser.add_argument('--reuse-candidate', type=Path)
    args = parser.parse_args()
    for run in (args.native_run,args.run_id):
        if not run or not all(c.isalnum() or c in '-_' for c in run):
            parser.error('Run IDs must use letters, digits, hyphens or underscores')
    summary = collect(args.native_run,args.run_id,args.reuse_candidate.resolve() if args.reuse_candidate else None)
    print(json.dumps({k:summary[k] for k in ('run_id','status','seen','supervised_train')},ensure_ascii=False))


if __name__ == '__main__':
    main()
