"""Point reviewers to existing evidence. No grades, inferred facts or approvals."""
from collections import defaultdict
import re

# Bound feedback lines outrank new hints. Keep all review requirements in the original sheet.
QUESTIONS = {
    "specialist": "先核实专项要求并按项目规定分流。未给出质量结论时保留未判状态。",
    "archive": "核对实际投递的单例 ZIP 与回执摘要，检查唯一实验目录下的 meta.json 和相对路径。",
    "primary_source": "谁完成本批？核对当次活动和对应产出。引用、授权、转录与复算不能单独证明执行。",
    "whole_record": "查同批上下游及已交范围。按实际活动和产出去重，区分漏写、缺件和同次拆分。",
    "source_request": "核本例所需凭据及是否已经满足。同源截图和重算不增加原件数。",
    "attribution": "按反馈所指的对象、图表、单位或口径核实分歧。检查后续引用，保留已核实部分。",
    "file_identity": "核本版附件的实际对象、内置标题和文件说明。区分标题残留、错引与错附件，保留原件。",
    "missing_result": "核本步实际结果或去向。操作原话、附件指针和下一步计划不能替代当步结果。",
    "body_coverage": "查同批原件已有的条件、实际经过和输出，再补正文。未记载的条件不能补造。",
    "plan_origin": "区分事前安排、当次实绩和事后理解。不得从结果倒填计划或动机。",
    "narration": "先确认事实齐备，再按当次事实直写。保留必要来源、反证和不确定性。",
    "transcription": "核实转录列的当次出处、单位与删项。区分明细读数与可追溯的一手输出。",
}
_SPECIAL = re.compile(r"生物安全|专项(?:人工)?复核")
_NEGATIVE = re.compile(
    r"(?:未(?:发现|见|出现)|没有|不存在|并无|无|不构成)(?:任何|明显|可见|实质性?|关键|直接|事实性?|数据|明确|硬性?){0,3}"
    r"(?:事实冲突|冲突|矛盾|不一致)|(?:未|并未|并无|无|没有|不存在)(?:同批|同次)?(?:拆单|拆题|拆分)(?:或拆题)?"
    r"|(?:无需|无须|不需|不必)(?:再|另)?(?:补|增加|新增)[^，。；,;但]{0,24}|不缺(?:少)?(?:原始|独立|当次)(?:记录|凭证|原件)"
)
_RULES = {
    "archive": (r"题包结构不符|(?:缺少?|没有|找不到|未找到)\s*meta\.json(?!\s*(?:中|内容|里|内|的字段))"
                r"|meta\.json\s*(?:文件|本身)?\s*(?:缺失|不在根目录)"),
    "primary_source": (r"非真实一手|非一手湿实验|不符合(?:真实)?一手(?:湿实验|要求|标准|记录|来源|证据)"
                       r"|不属于.{0,10}一手湿实验|纯干实验|公开(?:论文|数据).{0,20}二次整理"),
    "whole_record": (r"未达完整实验流程|碎片化拆题|实质步骤不足|非完整实验全流程"
                     r"|同批.{0,12}(?:拆单|拆分|拆题|合并交付)"),
    "source_request": (r"(?:另需|请补|须补|需补|还需|必须补)[^，。；,;]{0,20}(?:原始|独立|原件|原图|凭证)"
                       r"|(?:缺少?|缺失|缺乏|未附|没有)[^，。；,;]{0,16}(?:当次|一手|原始)(?:原件|凭证|记录|信号|数据|文件|导出|图谱)"),
    "attribution": (r"事实冲突|矛盾|不一致|错误归属|错配|归属(?:错误|冲突)|张冠李戴|误将|误把|写反|抄错|错引|误引"
                    r"|配图.{0,16}(?:不符|错误|无关|实为)|(?:图|表|数据)[^，。；,;]{0,12}(?:混用|不符|错位)"
                    r"|口径未(?:裁定|澄清)|(?:编号|身份).{0,12}映射.{0,8}(?:缺|不清)"),
    "file_identity": (r"文档属性.{0,12}(?:标题|残留)|文档标题|属性标题|内置标题|原件文件名"
                      r"|文件名.{0,12}(?:不符|不一致|错误)"),
    "missing_result": (r"以下为空或占位|(?:结果|必填字段).{0,10}(?:占位|未填|缺填|为空|空白|缺失|照搬|复制)"
                       r"|(?:缺失|缺少|未写).{0,8}步结果|(?:未记载|没有|代替|替代).{0,5}实际产出|逐字复制操作"),
    "body_coverage": (r"(?:原件|原文|附件|材料|正文).{0,24}(?:漏写|遗漏|未写|未列|未体现|未进入|未纳入|未交代|未说明|未覆盖)"
                      r"|(?:缺少?|未交代|需补|未写).{0,10}(?:条件|步骤|依据|参数|过程|判读)"
                      r"|(?:条件|参数|依据|清单).{0,8}(?:缺失|不足|遗漏)|未写入正文|未定位到任何步骤|漏录原件|未纳入步骤"),
    "plan_origin": (r"倒填|事后.{0,12}(?:计划|方案)|(?:计划|方案|事前).{0,16}(?:缺|漏|不明|不清|不足|未|脱节|实做|不对应|为空)"
                    r"|方案.{0,8}写成了?实际|(?:将|把).{0,6}通用\s*SOP"),
    "narration": r"转述|评注|第三人称|材料视角|来源视角|整理者|整理口吻|转录口吻|元话语",
}
PATTERNS = {code: re.compile(pat, re.I) for code, pat in _RULES.items()}
_ORIGINAL = re.compile(r"(?:附件|原件)(?:登记表)?(?:中)?(?:已有|明确记载|已记载|已执行|实际执行|实际完成|实际发生)")
_POINTER = re.compile(r"(?:结果)?(?:详见|见|参见|同上|见上)(?:原件|附件|图|表|记录|报告|原文)?[\sA-Za-z\d一二三四五六七八九十、.。页]*")
_DERIVED = re.compile(r"转录|誊录|摘录表|二次整理|整理表|汇总摘录")
_TRACE_GAP = re.compile(
    r"(?:未附|未提供|缺少?|未留|无从|没有|未能|未见)[^，。；,;]{0,18}(?:原始|原机|原表|仪器(?:记录|输出|导出|信号))"
    r"|(?:原始|原机|本批原表)[^，。；,;]{0,15}(?:未附|未留|缺失|无法核实|未提供)"
)


def _positions(sheet, checks):
    """Distinguish an explicit traceability gap from the mere presence of a transcript."""
    locations = defaultdict(list)
    if "source" in checks.get("准入及扣分待查", {}):
        locations["primary_source"].append("admission:source")
    derived, gaps = [], []
    decisions = sheet.get("decisions", {})
    for key, decision in decisions.items():
        value = decision["excerpt"]
        if not isinstance(value, str):
            continue
        if key.endswith(".result"):
            action = decisions.get(key.removesuffix("result") + "procedure", {}).get("excerpt", "")
            if _POINTER.fullmatch(value.strip()) or value.strip() == action.strip():
                locations["missing_result"].append(key)
        if _DERIVED.search(value):
            derived.append(key)
        if _TRACE_GAP.search(value):
            gaps.append(key)
    if derived and gaps:
        locations["transcription"] = list(dict.fromkeys(derived + gaps))
    return locations


def scope_question(quote):
    return re.search(r"流程门槛|完整实验(?!已核实|已确认|无误)|实质步骤|碎片化|拆题|拆单|独立闭环|合并交付",
                     _NEGATIVE.sub("", quote))


def build(sheet, checks):
    """Locate relevant lines. The full review, including proof requests, stays unchanged."""
    messages = {k: row["prompt"]["quote"] for k, row in sheet["evidence_review"].items()
                if k.startswith("feedback:")}
    specialist = [k for k, msg in messages.items() if _SPECIAL.search(msg)]
    if specialist:
        return [dict(code="specialist", question=QUESTIONS["specialist"], feedback=specialist, fields=[])]
    refs = defaultdict(list)
    for key, quote in messages.items():
        msg = _NEGATIVE.sub("", quote)
        hits = {code for code, regex in PATTERNS.items() if regex.search(msg)}
        if "whole_record" in hits and _ORIGINAL.search(msg):
            hits.add("body_coverage")
        for code in hits:
            refs[code].append(key)
    positions = _positions(sheet, checks)
    ordered = sorted(QUESTIONS, key=lambda code: not refs.get(code))
    return [dict(code=code, question=QUESTIONS[code], feedback=refs[code], fields=positions[code])
            for code in ordered if refs.get(code) or positions.get(code)]


def first_read(focus):
    """An explicit admission issue comes before generic cues elsewhere in the report."""
    if not focus or not focus[0]["feedback"]:
        return None
    return {"specialist": "explicit_review", "archive": "explicit_review",
            "primary_source": "evidence_review", "whole_record": "scope_review",
            "source_request": "evidence_review"}.get(focus[0]["code"])
