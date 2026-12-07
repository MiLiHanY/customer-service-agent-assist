"""把一份“对话稿”变成回放用的样例通话（samples/通话N.json），用来做离线演示和自测。

    python tools/make_sample_call.py samples/对话稿/通话1.json            → 写出 samples/通话1.json
    python tools/make_sample_call.py samples/对话稿/通话1.json 别的名字   → 写出 samples/别的名字.json

回放样例的名字要以“通话”开头，开发面板才会列出来。

对话稿的写法（JSON）：
    {"说明": "……",
     "对话": [{"谁": "坐席", "说": "您好，欢迎来电。"},
              {"谁": "来电人", "说": "我想问一下几点开门？", "停": 1.2},
              {"谁": "来电人", "说": "好的谢谢", "先认成": "坐席"}]}
  谁      坐席 / 来电人
  说      这句话的文字。想演示“识别有错字”，就直接把错字写进来
  停      开口前停多久（秒），不写按 0.6
  先认成  可选。这句话一开始被认成了谁，过一会儿才改判过来（演示“改判说话人”）

时间点是按字数算出来的（一秒四个多字，说完半秒出定稿，说话过程中每半秒出一次临时结果），不是真实录音的时间。
挂断后的“应答及时、不抢话、等待服务”三项要靠真电话两个声道的时间，回放的样例不评这三项。
要让样例在回放时出话术卡片和挂断后的小结，还要在 samples/模型层-录制.json 和 samples/挂断后-录制.json 里
给它配上应答（样例名相同、句子的序号对上）。
"""
import json
import sys
from pathlib import Path

VOICE = {'坐席': 0, '来电人': 1}
SPEED = {'坐席': 4.2, '来电人': 4.6}      # 每秒说几个字
FINAL_DELAY = 0.5                          # 说完以后多久出这句话的定稿
PARTIAL_EVERY = 0.5                        # 说话过程中每隔多久出一次临时结果


def build(lines: list[dict]) -> dict:
    sentences, t = [], 0.3
    for line in lines:
        who, text = line['谁'], str(line['说']).strip()
        if who not in VOICE or not text:
            raise SystemExit(f'这一句写得不对：{json.dumps(line, ensure_ascii=False)}')
        start = round(t + float(line.get('停', 0.6)), 2)
        spoken = max(0.8, len(text) / SPEED[who])
        end = round(start + spoken, 2)
        text_at = round(end + FINAL_DELAY, 2)
        interim, at = [], start + PARTIAL_EVERY
        while at < end - 0.2:
            shown = text[:max(1, int(len(text) * (at - start) / spoken))]
            interim.append({'at': round(at + 0.2, 2), 'text': shown})
            at += PARTIAL_EVERY
        first = line.get('先认成') or who
        roles = [{'at': round(text_at + 0.05, 2), 'voice': VOICE[first]}]
        if first != who:
            roles.append({'at': round(text_at + 1.5, 2), 'voice': VOICE[who]})
        sentences.append({'start': start, 'end': end, 'text': text, 'text_at': text_at, 'interim': interim, 'roles': roles, 'role': who})
        t = end
    return {'duration': round(t + 1.5, 1), 'sentences': sentences}


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    src = Path(sys.argv[1])
    data = json.loads(src.read_text(encoding='utf-8-sig'))
    name = sys.argv[2] if len(sys.argv) > 2 else src.stem
    out = src.resolve().parent.parent / f'{name}.json'
    call = {'name': name, '说明': data.get('说明', ''), **build(data['对话'])}
    out.write_text(json.dumps(call, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(f"写出 {out}：{len(call['sentences'])} 句，{call['duration']} 秒")
    for i, s in enumerate(call['sentences']):
        print(f"  {i:>2}  {s['role']}  {s['start']:>6.1f}s  {s['text']}")


if __name__ == '__main__':
    main()
