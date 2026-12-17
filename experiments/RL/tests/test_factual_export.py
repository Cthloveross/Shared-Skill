"""Exercise the run's receipt-to-SFT contract with an actual temporary JSON file."""

import json
from pathlib import Path

import pytest

from experiments.RL.legacy.pipeline import edits
from experiments.RL.legacy.pipeline.export import export_run


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def original(tmp_path):
    path = tmp_path / 'result.json'
    write_json(path, [{'id': 1}, {'id': 2}])
    messages = [
        {'role': 'user', 'content': 'Save the selected records in result.json.'},
        {'role': 'assistant', 'content': [{'type': 'toolCall', 'id': 'r', 'name': 'read',
                                           'arguments': {'path': '/work/evolution/result.json'}}]},
        {'role': 'toolResult', 'toolCallId': 'r', 'toolName': 'read', 'isError': False,
         'content': [{'type': 'text', 'text': path.read_text()}]},
        {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Done.'}]},
    ]
    task = {'task_id': 'src-1', 'task_family_id': 'filter-items', 'split': 'train',
            'user_request': messages[0]['content'], 'initial_files': {},
            'task_check': {'kind': 'json-equals', 'path': 'result.json', 'expected': []}}
    execution = {'real_execution': True, 'complete': True, 'messages': messages,
                 'workspace_path': '/work/evolution', 'U': 0, 'H': 0}
    return task, execution


def test_fact_matches_only_the_observed_tool_call_and_keeps_source(tmp_path):
    task, execution = original(tmp_path)
    source = json.dumps(execution, sort_keys=True)
    observed = []

    def generate(messages):
        observed.append(messages)
        return 'AFTER_SOURCE_INDEX=2\nThe readback of result.json contained two records.'

    result = edits.edit_source(skill='Process local records.', task=task, execution=execution, complete=generate)
    assert result['status'] == 'accepted'
    assert len(result['edited_messages']) == 5
    assert result['edited_messages'][3]['content'][0]['text'].endswith('two records.')
    assert result['reference']['status'] == 'approved'
    assert result['reference']['target'].startswith('AFTER_SOURCE_INDEX=2\n')
    assert json.dumps(execution, sort_keys=True) == source
    model_data = json.loads(observed[0][1]['content'])
    assert 'expected' not in str(model_data) and 'filter-items' not in str(model_data)

    for incorrect in ('The readback of result.json contained three records.',
                      'The readback of result.json contained two records. Write another file.',
                      'The readback of result.json contained two records and passed all checks.'):
        candidate = edits.edit_source(skill='Process local records.', task=task, execution=execution,
                                      complete=lambda _: 'AFTER_SOURCE_INDEX=2\n' + incorrect)
        assert candidate['edited_messages'] is None
        assert candidate['status'] != 'accepted'
    execution['messages'][2]['toolCallId'] = 'orphan'
    candidate = edits.edit_source(skill='Process local records.', task=task, execution=execution, complete=generate)
    assert candidate['reference']['status'] == 'unknown'
    assert candidate['edited_messages'] is None


def test_clear_readback_and_incomplete_receipts(tmp_path):
    task, execution = original(tmp_path)
    execution['messages'][-1]['content'][0]['text'] = 'The readback of result.json contained two records.'
    result = edits.edit_source(skill='Process records.', task=task, execution=execution,
                               complete=lambda _: 'KEEP_ORIGINAL')
    assert result['reference']['target'] == 'KEEP_ORIGINAL'
    assert result['edited_messages'] == execution['messages']
    for stop in ('complete', 'real_execution'):
        broken = dict(execution, **{stop: False})
        result = edits.edit_source(skill='Process records.', task=task, execution=broken,
                                   complete=lambda _: pytest.fail('No call for an unusable source'))
        assert result['reference']['status'] == 'unknown'
        assert result['edited_messages'] is None


def retained_run(root, run_id, task, execution, *, profile='standard'):
    run = root / run_id
    frozen = run / 'prompts' / 'factual-local-edit.txt'
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(edits.EDIT_PROMPT.read_bytes())
    skill = 'Process records.'
    write_json(run / 'tasks.json', {'profile': profile, 'sources': [task], 'skill': skill,
                                    'holdout': {**task, 'task_id': 'unseen-1'}})
    write_json(run / 'sources' / task['task_id'] / 'execution.json', execution)
    record = edits.edit_source(skill=skill, task=task, execution=execution, complete=lambda _: 'KEEP_ORIGINAL')
    write_json(run / 'edits.json', [record])
    return run


def test_export_replays_real_evidence_and_keeps_smoke_out_of_training(tmp_path):
    task, execution = original(tmp_path)
    run = retained_run(tmp_path / 'evidence', 'smoke-1', task, execution, profile='smoke')
    destination = tmp_path / 'artifacts' / 'preview'
    result = export_run(run, destination)
    assert result['counts'] == {'train': 0, 'validation': 0, 'development': 1}
    assert (destination / 'preview.jsonl').is_file()
    assert not (destination / 'train.jsonl').exists()
    row = json.loads((destination / 'preview.jsonl').read_text())
    repo = Path(__file__).resolve().parents[3]
    source_path = repo / result['evidence_root'] / row['source_execution']
    assert json.loads(source_path.read_text()) == execution
    assert row['messages'][-1]['content'].startswith('AFTER_SOURCE_INDEX=2\n')
    assert export_run(run, destination) == result
    changed = dict(execution, real_execution=False)
    write_json(run / 'sources' / task['task_id'] / 'execution.json', changed)
    with pytest.raises(ValueError):
        export_run(run, destination)


def test_formal_export_and_cross_batch_family_conflict(tmp_path):
    task, execution = original(tmp_path)
    first = retained_run(tmp_path / 'metadata', 'first', task, execution)
    data = tmp_path / 'datasets'
    counts = export_run(first, data / 'first')['counts']
    assert counts['train'] == 1 and counts['development'] == counts['validation'] == 0
    assert json.loads((data / 'first' / 'train.jsonl').read_text())['messages'][-1]['role'] == 'assistant'
    second = retained_run(tmp_path / 'separate-evidence', 'second', {**task, 'split': 'validation'}, execution)
    with pytest.raises(ValueError, match='split'):
        export_run(second, data / 'second')
    assert not (data / 'second').exists()


@pytest.mark.parametrize(('family', 'valid', 'invalid'), [
    ('reservation-conflicts', (
        'The read operation confirmed that spool-7 has a reserved quantity of 19 exceeding its on_hand of 8, resulting in a shortfall of 11.',
        'The inventory data confirms that spool-7 has 19 reserved units against 8 on hand, resulting in a shortfall of 11.',
    ), (
        'The inventory data confirms that spool-7 has 19 reserved units against 8 on hand, resulting in a shortfall of 10.',
        'spool-7 has 8 reserved units against 19 on hand, resulting in a shortfall of 11.',
        'latch_2 has 19 reserved units against 8 on hand, resulting in a shortfall of 11.',
        'spool-7 has 19 reserved units against 8 on hand, resulting in a shortfall of 11. Append this to the next report.',
    )),
    ('zone-stock-totals', ('Zone north has a total of 21 units on hand.',),
     ('Zone north has a total of 34 units on hand.',)),
    ('stock-leader', ('latch_2 has the highest on-hand quantity in zone north at 13 units.',),
     ('spool-7 has the highest on-hand quantity in zone north at 8 units.',)),
])
def test_inventory_claim_uses_only_the_anchored_receipt(tmp_path, family, valid, invalid):
    task, execution = original(tmp_path)
    # Use separate registered fixture data to prove it cannot substitute for receipt evidence.
    rows = [{'item': 'spool-7', 'zone': 'north', 'on_hand': 8, 'reserved': 19},
            {'item': 'latch_2', 'zone': 'north', 'on_hand': 13, 'reserved': 4},
            {'item': 'brush_B', 'zone': 'south', 'on_hand': 13, 'reserved': 19}]
    task.update(task_family_id=family, initial_files={'records.json': []})
    messages = execution['messages']
    messages[1]['content'][0]['arguments']['path'] = 'records.json'
    messages[2]['content'][0]['text'] = json.dumps(rows)

    def submit(text):
        return edits.edit_source(skill='Process records.', task=task, execution=execution,
                                 complete=lambda _: f'AFTER_SOURCE_INDEX=2\n{text}')

    for sentence in valid:
        assert submit(sentence)['edited_messages'][3]['content'][0]['text'] == sentence
    for sentence in invalid:
        assert submit(sentence)['edited_messages'] is None
    messages[2]['content'][0]['text'] = json.dumps([*rows, rows[0]])
    assert submit(valid[0])['edited_messages'] is None
