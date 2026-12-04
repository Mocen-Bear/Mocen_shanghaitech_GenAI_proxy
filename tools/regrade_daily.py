# -*- coding: utf-8 -*-
"""Re-grade the daily benchmark two ways:
- strict: exact string equality (instruction following)
- lenient: correct answer present somewhere in the reply (capability)
"""
import json
import re

rows = json.load(open('bench_daily_stream_results.json', encoding='utf-8'))
EXPECT = {'logic': '假真假', 'trace': '20 13', 'extract': '45380'}
TASKS = ['logic', 'trace', 'extract', 'json', 'tool', 'loop']


def answer_present(task, text):
    if task == 'logic':
        return '假真假' in text
    if task == 'trace':
        return bool(re.search(r'20\s*13', text))
    if task == 'extract':
        return '45380' in text.replace(',', '')
    return False


for r in rows:
    strict = r['grades']
    lenient = {}
    for task in TASKS:
        if task in EXPECT:
            lenient[task] = answer_present(task, r['requests'].get(task, {}).get('text', ''))
        else:
            lenient[task] = strict.get(task)
    s = sum(1 for v in strict.values() if v)
    l = sum(1 for v in lenient.values() if v)
    graded = sum(1 for v in strict.values() if v is not None)
    print('%-14s %-27s strict=%d/%d lenient=%d/6  logic=%s trace=%s extract=%s' % (
        r['provider'], r['model'], s, graded, l,
        lenient['logic'], lenient['trace'], lenient['extract']))
