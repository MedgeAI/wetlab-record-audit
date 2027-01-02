"""Conservative comparisons. Hash specimen labels, retain table coordinates, never change values."""

from collections import Counter
from decimal import Decimal
import hashlib
import re
import unicodedata

if __package__:
    from .final_documents import letters
else:
    from final_documents import letters

NUMBER = r"[+-]?(?:[0-9]{1,15}(?:\.[0-9]{1,12})?|\.[0-9]{1,12})"
PAIR = re.compile(r"(?<![\d.])(" + NUMBER + r")\s*%?\s*(?:±|\+/-)\s*(" + NUMBER + r")(?![\d.])")
ID_HEADER = re.compile(
    r"(?:样本|样品|标本|受试者|样品管|患者|个体|病人|试样)(?:编号|号码|号|代码|名称|id|编码)?|(?:sample|specimen|subject)[ _.-]*(?:name|code|id|no\.?)?",
    re.I,
)
AVERAGE = re.compile(r"(?:平均(?:数|值)?|均值|mean|average)(?:\s*[\(（]?%[\)）]?)?", re.I)
REPEAT = re.compile(
    r"(?:(?:重复|平行|测量|实测|读数|rep(?:licate)?)[ -]?[一二三四五六七八九\d]+|第?[一二三四五六七八九\d]+次(?:实验|测量|读数|测定)?)(?:\s*\(?%\)?)?",
    re.I,
)


def clean(s):
    return unicodedata.normalize("NFKC", s).strip()


def num(x):
    x = clean(x).strip("%").strip()
    return Decimal(x) if re.fullmatch(NUMBER, x) else None


def digest(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def sample_hash(s, header):
    # Do not link bare row numbers, well positions, dates, or generic counters between files.
    s = re.sub(r"[\s－–—﹣_-]+", "-", clean(s).casefold())
    if not (4 <= len(s) <= 72 and re.search("[0-9]", s) and re.search("[a-z一-鿿]", s)):
        return None
    if re.fullmatch(
        r"(?:[a-z]|id|样[本品]|组|标准|对照|sample|test|patient|std|well|rep|control|group|编号|time|第)-?\d+(?:次|号)?",
        s,
    ):
        return None
    if not re.fullmatch(r"[\w一-鿿.-]+", s) or re.search(r"(?:年|月|日|h|min|mg|ml|℃|小时|min|次|秒)$", s):
        return None
    if not header and not re.fullmatch(r"(?:[a-z一-鿿]{2,12}[\w]{0,14}-)\d{2,8}", s):
        return None
    return digest("cohort-v1/" + s)


def profile(rows, label):
    if len(rows) < 3:
        return
    for col in range(min(16, max(map(len, rows)))):
        head = next(
            (i for i, r in enumerate(rows[:10]) if len(r) > col and ID_HEADER.fullmatch(clean(r[col]))), -1
        )
        if head < 0 and col > 1:
            continue
        matches = {}
        filled = 0
        for i, r in enumerate(rows, 1):
            if i <= head + 1 or len(r) <= col or not r[col]:
                continue
            filled += 1
            token = sample_hash(r[col], head >= 0)
            if token:
                matches[token] = i
        if len(matches) >= 3 and (head >= 0 or len(matches) >= max(4, filled * 0.7)):
            letter = letters(col + 1)
            yield (
                label + " " + letter + str(min(matches.values())) + "–" + letter + str(max(matches.values())),
                sorted(matches),
            )


def public_tokens(value):
    # Only compare numbers carrying precision. Do not treat shared levels or identifiers as measured data.
    s = clean(value)
    found = PAIR.findall(s)
    for a, b in found:
        yield "组", digest("pair/" + str(Decimal(a).normalize()) + "±" + str(Decimal(b).normalize()))
    if not found and "." in s and num(s) is not None:
        yield "项", digest("value/" + str(num(s).normalize()))


def mean(values):
    return sum(values, Decimal(0)) / len(values)


def half_unit(v):
    return Decimal("0.5").scaleb(v.as_tuple().exponent)


def discrepancy(got, expected, tolerance):
    return abs(got - expected) > tolerance + Decimal("1e-12")


def row_means(rows, label):
    for n, head in enumerate(rows[:7]):
        av = [i for i, s in enumerate(head) if AVERAGE.fullmatch(clean(s))]
        cols = [i for i, s in enumerate(head) if REPEAT.fullmatch(clean(s))]
        if len(av) != 1 or len(cols) < 2 or len(set(head[i] for i in cols)) != len(cols):
            continue
        j = av[0]
        for k, row in enumerate(rows[n + 1 :], n + 2):
            if len(row) <= max(j, max(cols)):
                continue
            values = [num(row[i]) for i in cols]
            listed = num(row[j])
            if listed is None or None in values:
                continue
            if discrepancy(mean(values), listed, half_unit(listed) + mean([half_unit(x) for x in values])):
                yield (
                    label + " " + letters(j + 1) + str(k),
                    "同一行%d次读数均值为%s，汇总栏为%s。核对原始精度和计算范围。"
                    % (len(values), fmt(mean(values)), listed),
                )
        break


def fmt(n):
    return format(n, ".6f").rstrip("0").rstrip(".") or "0"


def orthogonal(label, rows, next_label, summary):
    """Only compare adjacent, explicitly labelled, balanced factor and K-mean tables."""
    if len(rows) < 5 or len(summary) < 3 or not rows[0] or not summary[0]:
        return
    head = [clean(s) for s in rows[0]]
    if not re.fullmatch(r"(?:正交)?(?:试验|实验|运行)(?:号|编号|序号)|序号", head[0]):
        return
    cols = head[1:-1]
    if (
        len(cols) < 2
        or cols != [clean(s) for s in summary[0][1:]]
        or len(set(cols)) != len(cols)
        or not all(re.fullmatch("[A-Za-z]", s) for s in cols)
    ):
        return
    krows = []
    for row in summary[1:]:
        if not row or not re.fullmatch("k" + str(len(krows) + 1), clean(row[0]), re.I):
            break
        krows.append(row)
    if len(krows) < 2 or any(len(r) != len(cols) + 1 for r in krows):
        return
    if any(len(r) != len(head) or num(r[0]) != n for n, r in enumerate(rows[1:], 1)):
        return
    raw = [num(r[-1]) for r in rows[1:]]
    if None in raw:
        return
    for i in range(1, len(cols) + 1):
        levels = Counter(num(r[i]) for r in rows[1:])
        if set(levels) != set(range(1, len(krows) + 1)) or len(set(levels.values())) != 1:
            return
    means = [[num(r[i]) for r in krows] for i in range(1, len(cols) + 1)]
    if any(None in col for col in means):
        return
    discrepancy_cols = []
    for key, vals in zip(cols, means):
        tol = mean([half_unit(v) for v in raw]) + mean([half_unit(v) for v in vals])
        # K may also denote sums. The convention must be verified on the original.
        if discrepancy(mean(raw), mean(vals), tol) and discrepancy(mean(raw), sum(vals) / len(raw), tol):
            discrepancy_cols.append(key + "=" + fmt(mean(vals)))
    if discrepancy_cols:
        yield (
            label + "、" + next_label,
            "%d项均值%s，按 K1–K%d 为水平均值复算得到 %s。核对 K 的定义与原始计算表。"
            % (len(raw), fmt(mean(raw)), len(krows), "、".join(discrepancy_cols)),
        )


def repeated_values(rows, label):
    for i, head in enumerate(rows[:6]):
        area = next(
            (j for j, s in enumerate(head) if re.fullmatch(r"峰面积|area|peak area", clean(s), re.I)), None
        )
        rt = next(
            (
                j
                for j, s in enumerate(head)
                if re.fullmatch(r"(?:保留时间|rt|retention time)(?:\s*\(min\))?", clean(s), re.I)
            ),
            None,
        )
        if area is None or rt is None:
            continue
        seen = {}
        for n, r in enumerate(rows[i + 1 :], i + 2):
            if len(r) <= max(area, rt):
                continue
            a, t = num(r[area]), num(r[rt])
            if a is None or a <= 0 or t is None or len(a.normalize().as_tuple().digits) < 5:
                continue
            if a in seen and seen[a][1] != t:
                yield (
                    label + " 第%d、%d行" % (seen[a][0], n),
                    "峰面积相同，保留时间不同。核实是否复制、舍入或同一结果复用。",
                )
            else:
                seen[a] = (n, t)
        break


TRIPLES = re.compile(
    r"(?:(?:三|3)次(?:[一-鿿]{0,9})?(?:分别)?(?:为|:)|(?:三|3)个(?:读数|实测值)(?:分别)?(?:为|:))\s*"
    r"(" + NUMBER + r")\s*%?\s*[、,]\s*(" + NUMBER + r")\s*%?\s*(?:[、,和及])\s*(" + NUMBER + r")\s*%?"
    r"(?![、.,]\s*\d)([^。\n；;]{0,80})"
)
AVG_TEXT = re.compile(r"(?:均值|平均值?)\s*(?:为|=|:)?\s*(" + NUMBER + r")")
RSD_TEXT = re.compile(r"(?:相对标准偏差|RSD)\s*(?:为|=|:)?\s*(" + NUMBER + r")\s*%", re.I)


def text_statistics(text):
    # The RSD is a sample statistic. Ask to check rounding, units and the divisor;
    # do not substitute recomputed values in either the archive or the submission.
    for match in TRIPLES.finditer(clean(text)):
        readings = [Decimal(x) for x in match.groups()[:3]]
        expected = mean(readings)
        given = AVG_TEXT.search(match[4])
        if given:
            original = Decimal(given[1])
            tol = half_unit(original) + mean([half_unit(x) for x in readings])
            if discrepancy(expected, original, tol):
                yield "三次读数的均值为%s，所列均值为%s。核算取数范围及精度。" % (fmt(expected), original)
        report = RSD_TEXT.search(match[4])
        if report and expected > 0:
            original = Decimal(report[1])
            sample_sd = (sum((x - expected) ** 2 for x in readings) / 2).sqrt()
            rsd = 100 * sample_sd / expected
            width = max(half_unit(v) for v in readings)
            if expected <= width:
                continue
            tol = half_unit(original) + (100 * Decimal("1.225") + rsd) * width / (expected - width)
            if discrepancy(rsd, original, tol):
                yield "按三次列示值和样本标准差复算 RSD 为%.4f%%，原文为%s%%。核未取整读数及统计公式。" % (
                    rsd,
                    original,
                )
