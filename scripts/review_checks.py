"""Read-only field review checks shared by the installed skill and release gate."""
import re


def review_prompts(record, notes):
    """Only point to text to verify. These matches do not determine scores."""
    hits = []

    def scan(path, value):
        if isinstance(value, dict):
            for key, child in value.items():
                scan(f"{path}.{key}", child)
        elif isinstance(value, list):
            for i, child in enumerate(value):
                scan(f"{path}[{i}]", child)
        elif isinstance(value, str):
            if re.search(r"(?:按|依照|根据)(?:原表|原文|原始记录|原)?公式|(?:复算|计算值).{0,30}(?:相符|一致|吻合)", value):
                hits.append([path, "核原式、变量栏名、缺项和运算顺序，区分实测与复算"])
            if path.startswith("meta.design.planned_steps[") and re.search(
                r"本批常规|实测|实际(?:值|设置|参数)|常规(?:主压|记录)|记录为", value
            ):
                hits.append([path, "逐项定位事前依据，区分监测要求与实际设置"])
            if path.startswith("meta.") and not ".attachments[" in path and re.search(
                r"本包(?:仅|收录|纳入|保留)|结构化整理|保留原值|不作为阻断项|按负责人.{0,16}决定", value
            ):
                hits.append([path, "核整理或审核口吻是否代替实验叙述"])
            if path.endswith(".analysis") and re.search(
                r"^(?:记录载明|原表列|原记录|记录为).{0,90}(?:未单列|未记录|未提供)", value
            ):
                hits.append([path, "核有无本步结果支持的判断，不能只列参数或缺项"])

    scan("meta", record)
    for path, content in notes.items():
        for line, value in enumerate(content.splitlines(), 1):
            scan(f"{path}#{line}", value)
    return hits
