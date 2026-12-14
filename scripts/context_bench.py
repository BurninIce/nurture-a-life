"""Offline context benchmark. Supply a local Qwen2.5 tokenizer.json."""
import argparse
import random
from functools import lru_cache
from statistics import median

import persona
import rp_core as core


def main():
    from tokenizers import Tokenizer
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tokenizer')
    tokenizer = Tokenizer.from_file(parser.parse_args().tokenizer)

    @lru_cache(maxsize=4096)
    def count(text):
        return len(tokenizer.encode(text, add_special_tokens=False).ids)

    rng = random.Random(42)
    topics = ['看日出', '去山顶拍照', '在河边散步', '学做抹茶蛋糕', '练琴', '收拾旧书']
    feelings = ['有一点累。', '比想象中开心多了！', '下次想跟你一起。', '']
    replies = ['后来呢？', '你上次也提过，要不要把这天记下来？', '那今晚早点休息，明天再聊。',
               '听起来不错。有什么是你最想再来一次的？']
    with persona.context('character'):
        card = core.load_card()
        print('rounds median p95 full_median history_messages')
        for rounds in (100, 1000, 10000):
            windowed, replay = [], []
            for _ in range(100):
                turns = []
                for i in range(rounds):
                    text = '今天我去' + rng.choice(topics) + '了。' + rng.choice(feelings)
                    turns.extend([{'text': text}, {'self': True, 'text': rng.choice(replies)}])
                events = [{'user_said': t['text']} for t in rng.sample(turns[::2], 3)]
                system = card + '\n\n' + core.mem.recall_block(events)
                question = '还记得我上次去' + rng.choice(topics) + '的事吗？'
                msgs = core.build_messages(system, turns=turns, message=question, private=True)
                windowed.append(sum(count(m['content']) for m in msgs))
                full = sum(count(t['text']) for t in turns)
                replay.append(count(system) + full + count(question))
            print(rounds, median(windowed), sorted(windowed)[94], median(replay), len(msgs) - 2)


if __name__ == '__main__':
    main()
