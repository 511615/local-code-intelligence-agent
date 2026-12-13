"""Run fixed, manually reviewed source questions via python -m scripts.check_coder."""
import asyncio
import json
from pathlib import Path

from backend.answer import InferenceError, answer_candidates


QUESTIONS = [
    'Which executable does gpu_memory run?',
    'How many seconds does sample_resources wait between samples?',
    'Which executable does gpu_memory run?',
    'How many seconds is the gpu_memory subprocess timeout?',
    'What is the wait_for_health deadline in seconds?',
    'What is the timeout in seconds for count_tokens?',
    'Which SQL virtual table module does verify_fts5 use?',
    'Which HTTP endpoint does count_tokens call?',
    'How many seconds does wait_for_health sleep between retries?',
    'What is the maximum number of tokens allowed for padding according to the comparison in build_prompt?',
]


async def check():
    path = Path('scripts/phase0_smoke.py')
    source = path.read_text(encoding='utf8')[:4300]
    row = dict(path=path.as_posix(), id=1, source=source, start_line=1, end_line=source.count('\n') + 1)
    failures = 0
    for question in QUESTIONS:
        try:
            result = await answer_candidates(
                question, [row], 1, ('http://127.0.0.1:18542', 60, 3072, 128), engine='vllm',
            )
            failures += int(not result['references'])
            print(json.dumps([question, result['answer'], result['first_token_ms']]))
        except InferenceError as error:
            failures += 1
            print(json.dumps([question, str(error), None]))
    return int(failures > 0)


if __name__ == '__main__':
    raise SystemExit(asyncio.run(check()))
