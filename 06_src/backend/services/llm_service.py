"""大模型调用与提示词构造。"""
import difflib
import json
import logging
import os
import re
import time
import requests

import config

logger = logging.getLogger("director.llm")

LLM_URL = config.LLM_URL

SYSTEM_PROMPT = (
    "你是影视资产提取器。只输出一个合法 JSON 对象，结构为 {\"items\": [...]}。"
    "禁止输出解释、markdown、代码块或思考文字。type 只能是 character / scene / prop。"
)

def make_asset_prompt_builder(known_chars=(), known_scenes=()):
    known_block = ""
    if known_chars: known_block += f"【已存在角色，必须严格复用】{'、'.join(known_chars)}\n"
    if known_scenes: known_block += f"【已存在场景，必须严格复用】{'、'.join(known_scenes)}\n"

    def _build(chunk: str, tail: str = "现在直接输出 JSON 对象：") -> str:
        return f"""你是一个专业的影视制片人。请提取下面小说文本中的核心角色、场景和道具。
要求：
1. name: 标准名称（2-10字），必须是全剧最通用的正式名字（如“蓝犁”）。
2. description: 中文视觉特征（30字以内）。
3. image_prompt: 英文生图提示词（15-40词）。
4. image_prompt_cn: 中文翻译。
5. aliases: 字符串数组。该角色在本文段中的其他称呼（如：老道、邋遢道士、老头），必须全部放进此数组！如果无别名，填 []。
6. 同一角色只能出现一次，使用标准名作为 name。

{known_block}

【极其重要的铁律】：
如果“已存在角色”中出现过这个角色（即使称呼变了），必须复用现有名字，并把新称呼添加到 aliases 中。

小说文本：
{chunk}

{tail}"""
    return _build

build_user_prompt = make_asset_prompt_builder()

TYPE_MAP = {"character": "character", "角色": "character", "人物": "character", "scene": "scene", "场景": "scene", "地点": "scene", "prop": "prop", "道具": "prop", "物品": "prop"}

def _norm_name(name) -> str:
    if not isinstance(name, str): return ""
    return name.strip().strip("\"'“”‘’「」《》[]() ").replace(" ", "")

def _to_items(obj):
    if isinstance(obj, list): return obj
    if isinstance(obj, dict):
        for key in ("items", "shots", "assets", "data", "keyframes"):
            v = obj.get(key)
            if isinstance(v, list): return v
        return next((v for v in obj.values() if isinstance(v, list)), [])
    return []

def _close_json(s: str) -> str:
    in_str, esc, stack = False, False, []
    for ch in s:
        if in_str:
            if esc: esc = False
            elif ch == "\\": esc = True
            elif ch == '"': in_str = False
        else:
            if ch == '"': in_str = True
            elif ch in "{[" : stack.append(ch)
            elif ch in "}]" and stack: stack.pop()
    out = s + ('"' if in_str else "")
    return out + "".join("}" if c == "{" else "]" for c in reversed(stack))

def _salvage_truncated(s: str):
    last = s.rfind("}")
    if last == -1: return None
    head = s[:last + 1]
    for cand in (head, re.sub(r",\s*$", "", head)):
        try: return _to_items(json.loads(_close_json(cand)))
        except Exception: continue
    return None

def parse_items(raw: str):
    if raw is None or not raw.strip(): raise ValueError("empty content")
    s = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    s = re.sub(r"\s*```$", "", s)
    candidates = [s]
    if "{" in s:
        a, b = s.find("{"), s.rfind("}")
        if 0 <= a < b: candidates.append(s[a:b + 1])
    if "[" in s:
        a, b = s.find("["), s.rfind("]")
        if 0 <= a < b: candidates.append(s[a:b + 1])

    last_err = None
    for cand in candidates:
        for attempt_text in (cand, re.sub(r",\s*([}\]])", r"\1", cand)):
            try: return _to_items(json.loads(attempt_text))
            except Exception as e: last_err = e
    salvaged = _salvage_truncated(s)
    if salvaged: return salvaged
    raise ValueError(f"无法解析 JSON（{last_err}），开头: {s[:120]!r}")

def call_llm_json(chunk: str, build_prompt=None, system_prompt: str = SYSTEM_PROMPT,
                  budgets=(16384, 24576, 32768, 32768, 32768), timeout_s=1500):
    if build_prompt is None: build_prompt = build_user_prompt
    tails = ("现在直接输出 JSON 对象：", "请直接输出对应的 JSON 对象，不要输出任何其它内容：")
    last_err = None
    for attempt in range(1, len(budgets) + 1):
        budget = budgets[attempt - 1]
        payload = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": build_prompt(chunk, tails[attempt % 2])},
            ],
            "temperature": 0, "max_tokens": budget, "response_format": {"type": "json_object"},
        }
        try:
            res = requests.post(f"{LLM_URL}/chat/completions", json=payload, timeout=(10, timeout_s))
            res.raise_for_status()
            content = res.json()["choices"][0]["message"].get("content") or ""
            items = parse_items(content)
            if not items: raise ValueError("模型返回空列表")
            return items
        except Exception as e:
            last_err = e
            wait = 10 * attempt
            logger.warning("LLM 请求/解析失败（第 %s 次）: %s", attempt, e)
            time.sleep(wait)
    raise RuntimeError(f"LLM 连续失败: {last_err}")

def chunk_text(text: str, target=1400, hard=1500):
    text = (text or "").strip()
    if not text: return []
    paragraphs = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    chunks, cur = [], ""
    for p in paragraphs:
        while len(p) > hard:
            if cur: chunks.append(cur); cur = ""
            chunks.append(p[:hard]); p = p[hard:]
        if cur and len(cur) + len(p) + 1 > target:
            chunks.append(cur); cur = p
        else: cur = f"{cur}\n{p}" if cur else p
    if cur: chunks.append(cur)
    return chunks

SHOT_SYSTEM_PROMPT = (
    "你是影视分镜师。请将小说拆解为宏观镜头。"
    "只输出合法 JSON 对象 {\"shots\": [...]}。"
    "字段限定：shot_no / scene_name / characters / visual_desc / dialogue / narration / source_text / duration。"
)

KEYFRAME_SYSTEM_PROMPT = (
    "你是影视关键帧设计师。你需要将单个宏观镜头拆解为连续的微动作关键帧序列。\n"
    "【死锁规定】\n"
    "1. 绝对锁定机位和景别：所有关键帧必须使用完全相同的客观机位和景别（第三人称视角），严禁切镜头。\n"
    "2. 必须画全所有主体：原描述里提到了老道、顽童、石头，你就必须把老道、顽童、石头全画出来！\n"
    "3. 只描述微动作：每张关键帧只推进 0.3-0.5 秒的动作（如抬手2厘米），严禁大跨度动作。\n"
    "必须输出合法的 JSON 对象：{\"keyframes\": [{\"image_prompt\": \"英文\", \"image_prompt_cn\": \"中文\", \"is_continuous\": true}]}"
)

def make_shot_prompt_builder(chunk_idx: int, total_chunks: int, scene_names=(), char_names=(), char_aliases_map=None):
    ref = ""
    if scene_names: ref += f"- scene_name 必须从现有场景中选用：{'、'.join(scene_names)}\n"
    
    if char_aliases_map:
        alias_str = "；".join([f"标准名【{k}】(别名: {','.join(v) if v else '无'})" for k, v in char_aliases_map.items()])
        ref += f"""- 极其重要【角色归一化】：本剧本中出现的所有人物，必须使用资产库的标准名。
资产库角色映射表如下：{alias_str}
如果文本中出现了别名（如“老道”），你在 characters 数组中必须写它的标准名（如“蓝犁”）！绝对不能写别名！
如果文本中出现了表中没有的新人物，请如实填写新名字。
"""
    
    def _build(chunk: str, tail: str) -> str:
        return f"""这是长篇文本的第 {chunk_idx}/{total_chunks} 段。请提取 1 到 2 个主要宏观镜头。
输出 JSON 对象 {{\"shots\": [...]}}。字段：
- shot_no: S001 格式
- scene_name: 场景名
{ref}- characters: 出场人物名字数组（必须使用标准名）
- visual_desc: 中文画面描述（30-80字），包含景别/光线/动作
- dialogue: 台词数组 "角色名：台词"；无台词用 []
- narration: 旁白文本字符串（原著中该段的叙述/画外音/心理描写等非台词内容，提炼为可直接配音的书面语；没有旁白则为空字符串 ""）
- source_text: 原著文本（30-150字）
- duration: 预估秒数（3-15）

小说文本：
{chunk}

{tail}"""
    return _build

def make_keyframe_prompt_builder(shot_rec: dict):
    visual_desc = shot_rec.get('visual_desc') or ''
    char_list = shot_rec.get('characters') or '[]'

    def _build(chunk: str, tail: str) -> str:
        return f"""请为下面这个宏观镜头生成 10-15 张【关键帧接龙】序列。使用纯客观的第三人称视角。

【镜头信息】
场景：{shot_rec.get('scene_name')}
出场人物列表：{char_list}
画面核心描述：{visual_desc}

【死锁规定】
1. 所有关键帧必须是同一个客观机位、同一个景别，严禁切镜头。
2. 画面主体绝对不能丢：原描述里写了谁，就必须把谁画出来！
3. 动作必须极细微推进。例如：焦飞的手臂抬起2厘米 -> 手指微曲。

输出合法的 JSON 对象，结构严格为：{{"keyframes": [{{"image_prompt": "英文", "image_prompt_cn": "中文", "is_continuous": true}}]}}，禁止废话。
{tail}"""
    return _build

def _norm_chars(v) -> str:
    if isinstance(v, list): names = [str(x).strip() for x in v]
    elif isinstance(v, str):
        s = v.strip()
        if s.startswith("["):
            try: names = [str(x).strip() for x in json.loads(s)]
            except: names = [p.strip() for p in re.split(r"[,，、/]", s)]
        else: names = [p.strip() for p in re.split(r"[,，、/]", s)]
    else: names = []
    seen, out = set(), []
    for n in names:
        if n and n not in seen: seen.add(n); out.append(n)
    return json.dumps(out[:12], ensure_ascii=False)

def _norm_dialogue(v) -> str:
    if isinstance(v, list): lines = [str(x).strip() for x in v]
    elif isinstance(v, str):
        s = v.strip()
        if not s or s.lower() in ("none", "null", "无", "没有"): return "[]"
        if s.startswith("["):
            try: lines = [str(x).strip() for x in json.loads(s)]
            except: lines = [ln.strip() for ln in re.split(r"[\n;；]", s)]
        else: lines = [ln.strip() for ln in re.split(r"[\n;；]", s)]
    else: lines = []
    return json.dumps([l for l in lines if l][:30], ensure_ascii=False)

def _norm_duration(v) -> int:
    try: d = int(float(str(v).strip()))
    except: return 5
    return max(1, min(60, d))

def _norm_narration(v) -> str:
    """旁白规范化：列表拼接为段落，字符串直取；上限 2000 字。"""
    if v is None: return ""
    if isinstance(v, list):
        parts = [str(x).strip() for x in v if str(x).strip()]
        text = "\n".join(parts)
    else:
        text = str(v).strip()
    if text.lower() in ("none", "null", "无", "没有", "[]"): return ""
    return text[:2000]

def _norm_keyframes(v) -> list:
    if not isinstance(v, list): return []
    out = []
    for i, item in enumerate(v):
        if isinstance(item, dict):
            p = str(item.get("image_prompt") or item.get("prompt") or "").strip()
            p_cn = str(item.get("image_prompt_cn") or item.get("prompt_cn") or "").strip()
            cont = item.get("is_continuous")
        else:
            p = str(item or "").strip(); p_cn = ""; cont = None
        p = p[:1000]
        if not p: continue
        p_cn = p_cn[:500]
        cont = True if cont is None else (bool(cont) if isinstance(cont, bool) else str(cont).strip().lower() in ("true", "1", "yes", "是", "t"))
        if i == 0: cont = True
        out.append({"image_prompt": p, "image_prompt_cn": p_cn, "is_continuous": cont})
    return out
