"""Synthetic archive probes. Never feed a platform decision into the blind review."""

import csv
import io
import json
import sqlite3
from unittest import TestCase
from zipfile import ZipFile
from scripts import final_acceptance as fa, final_documents as docs
from scripts import final_tables as tables, intake, strict_qc
from tests.test_schema import PackageFixture, record


def office(**members):
    b = io.BytesIO()
    with ZipFile(b, "w") as z:
        for name, content in members.items():
            z.writestr(name, content)
    return b.getvalue()


def doc(body):
    return office(**{"word/document.xml": f'<document xmlns="example"><body>{body}</body></document>'})


def create(path, code, files, **meta):
    with ZipFile(path, "w") as z:
        z.writestr("meta.json", json.dumps(dict(record_id=code, **meta), ensure_ascii=False))
        for name, data in files.items():
            z.writestr(name, data)


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)


class ExampleReview(PackageFixture):
    def setUp(self):
        super().setUp()
        self.past = self.home / "past"
        self.past.mkdir()
        self.future = self.home / "future"
        self.future.mkdir()
        self.prev = self.past / "prev.zip"
        self.current = self.future / "new.zip"
        self.db = self.home / "private #2.db"
        create(self.prev, "PRIOR", {"p.txt": "old"})
        self.library = self.home / "library.csv"

    def run_check(self, files, *, roster=None, public=None, **extra):
        create(self.current, "NEW", files, **extra)
        raw = self.current.read_bytes()
        fa.build(self.db, [self.past], [self.future], roster=roster, public=public)
        report = fa.match(self.current, self.db)
        self.assertEqual(self.current.read_bytes(), raw)
        return report

    def test_prose_and_report_layout_are_separate_from_public_matches(self):
        phrases = ["实验目的", "实验原理", "实验步骤", "结果分析"]
        body = "".join("<p><t>" + line + "</t></p>" for line in phrases)
        r = self.run_check({"试验.docx": doc(body)})
        kinds = {s["kind"] for s in r["signals"]}
        self.assertIn("report_layout", kinds)
        self.assertNotIn("public_values", kinds)
        values = ["1.22±0.15", "2.31±0.64", "3.72±0.08"]
        write_csv(self.library, [["来源","位置","公开值"]]+[["甲", "第六页", v] for v in values])
        r = self.run_check({"稿.docx":doc(body), "结果.txt":"与标准比较 " + "，".join(values),
                            "单独.csv":"列,项目\n1,读数"},public=self.library)
        self.assertNotIn("report_layout", str(r["signals"]))
        self.assertEqual([s["common"] for s in r["signals"] if s["kind"]=="public_values"],[3])

    def test_named_missing_and_negation(self):
        text = "未发现图注与原图不符。图文无明显矛盾。未见原图缺失。原胶条件未留存。原始导出未缺失。"
        clear = self.run_check({"甲.txt":text},conclusion="实测温度30℃，计划温度30.0℃。实测31℃，目标30℃±2℃。")
        kinds = {s["kind"] for s in clear["signals"]}
        self.assertFalse(kinds & {"named_gap","caption_conflict","temperature"})
        r = self.run_check({"甲.txt":"原图未附。图注与照片标签不一致。"},
                           steps=[{"result":"实测温度21℃，方案要求的25℃。"}])
        idx = {s["kind"]:s for s in r["signals"]}
        self.assertEqual(idx["named_gap"]["cue"],"原图未附")
        self.assertIn("caption_conflict",idx)
        self.assertEqual(idx["temperature"]["location"],"steps[0].result")
        self.assertEqual(r["blocks"],[])
        audit = {"final:8":dict(status="pass",basis="已查",prompt=fa.prompts(r)["final:8"])}
        self.assertTrue(fa.evidence_errors(audit,[]))
        audit["final:8"]["basis"]="meta.json steps[0].result 记录为两套条件"
        self.assertFalse(fa.evidence_errors(audit,[]))

    def test_scope_requires_more_than_a_shared_document(self):
        steps=[dict(attachments=[dict(path="记录.docx")],result="有记录") for _ in range(3)]
        files={"记录.docx":doc("<p><t>记录</t></p>")}
        self.assertNotIn("stage_scope",str(self.run_check(files,steps=steps)["signals"]))
        steps[0]["analysis"]="未提供阶段结果"
        steps[1]["next_reason"]="未留存独立记录"
        r=self.run_check(files,steps=steps)
        self.assertEqual(next(s["unverified_steps"] for s in r["signals"] if s["kind"]=="stage_scope"),[0,1])
        self.assertFalse(r["blocks"])

    def test_plate_needs_matched_layout_and_time_context(self):
        template=",1,2,3,4,5,6\n"+ "".join(c + ",0.50"*6+"\n" for c in "ABCD")
        files={"甲.csv":template,"乙.csv":template.replace("0.50","3.57E+00",1)}
        self.assertNotIn("plate_drift",str(self.run_check(files,title="酶标仪读板")["signals"]))
        r=self.run_check(files,title="仪器跨日读板")
        s=next(s for s in r["signals"] if s["kind"]=="plate_drift")
        self.assertEqual((s["common"],s["count"],s["examples"][0][0]),(24,1,"A1"))
        self.assertNotIn("overflow",str(r["signals"]))
        files["乙.csv"]=template.replace("0.50","OVER",1)
        r=self.run_check(files,title="仪器跨日读板")
        self.assertIn("overflow",str(r["signals"]))
        self.assertNotIn("plate_drift",str(r["signals"]))

    def test_visual_cross_archive_preserves_exact_hits(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("optional Pillow")
        raw=bytes((x*3+y*2)%256 for y in range(128) for x in range(128))
        image=Image.frombytes("L",(128,128),raw)
        a,b=io.BytesIO(),io.BytesIO()
        image.save(a,format="PNG")
        image.resize((256,256)).save(b,format="JPEG",quality=94)
        prev=office(**{"word/document.xml":"<document><body/></document>","word/media/photo.png":a.getvalue()})
        create(self.prev,"PRIOR",{"image.docx":prev,"同.txt":"精确匹配"})
        r=self.run_check({"again.jpg":b.getvalue(),"同.txt":"精确匹配"})
        self.assertEqual([h[0] for h in r["hits"]],["同.txt"])
        self.assertEqual(next(s for s in r["signals"] if s["kind"]=="near_image")["peers"][0]["code"],"PRIOR")
        self.assertEqual(r["blocks"],[])
        audit={"final:3":dict(status="pass",basis="again.jpg 图片指纹",prompt=fa.prompts(r)["final:3"])}
        self.assertTrue(fa.evidence_errors(audit,[]))
        audit["final:3"]["basis"]+=" 对照 PRIOR"
        self.assertFalse(fa.evidence_errors(audit,[]))

    def test_unknown_image_coverage(self):
        r=self.run_check({"图.png":b"not an image"})
        self.assertEqual(r["stats"]["visual_missing"],1)
        self.assertIn("指纹覆盖不全",str(fa.prompts(r)["final:3"]))
        self.assertNotIn("near_image",str(r["signals"]))

    def test_reordered_sample_subset_never_forces_a_merge(self):
        create(
            self.prev, "OLD", {"p.csv": "样本编号,甲\n" + "".join(f"青果-{i:03},v{i}\n" for i in range(1, 9))}
        )
        r = self.run_check({"now.csv": "sample id,乙\n青果_003,10\n青果-002,11\n青果-001,1\n"})
        self.assertEqual((r["blocks"], r["hits"]), ([], []))
        s = next(x for x in r["signals"] if x["kind"] == "sample_overlap")
        self.assertEqual((s["size"], s["peers"][0]["common"], s["peers"][0]["size"]), (3, 3, 8))
        self.assertEqual((s["location"], s["peers"][0]["file"]), ("数据表 A2–A4", "p.csv"))
        self.assertNotIn("青果".encode(), self.db.read_bytes())
        self.assertNotIn("青果", str(r))
        entry = dict(status="pass", prompt=fa.prompts(r)["final:2"], basis="now.csv")
        self.assertTrue(fa.evidence_errors({"final:2": entry}, []))
        entry["basis"] += " 与 OLD 比对"
        self.assertFalse(fa.evidence_errors({"final:2": entry}, []))

    def test_insufficient_overlap_generic_ids_and_position_labels(self):
        for val in ("A01", "A001", "2026-10-25", "00123", "Group_003", "样品001", "12.34"):
            self.assertIsNone(tables.sample_hash(val, True))
        f = lambda nums: "样本编号,甲\n" + "".join(f"青果-{i:03},1\n" for i in nums)
        create(self.prev, "OLD", {"p.csv": f([1, 2, 3, 4, 5])})
        r = self.run_check({"new.csv": f([1, 2, 3, 6, 7])})
        self.assertNotIn("sample_overlap", [s["kind"] for s in r["signals"]])

    def test_numeric_clusters_link_exact_public_place_not_one_value(self):
        head = ["来源", "位置", "公开值"]
        data = ["1.20±0.20", "2.50±0.04", "3.01±0.05"]
        write_csv(self.library, [head] + [["文献甲", "附表B", v] for v in data])
        r = self.run_check(
            {"a.csv": "分组,结果\nx,1.2 +/- 0.2\ny,2.5±0.04\nz,3.01±0.05\n"}, public=self.library
        )
        s = next(i for i in r["signals"] if i["kind"] == "public_values")
        self.assertEqual((s["common"], s["source"], s["place"]), (3, "文献甲", "附表B"))
        entry = dict(status="pass", prompt=fa.prompts(r)["final:1"], basis="闭源一手私有数据 a.csv")
        self.assertTrue(fa.evidence_errors({"final:1": entry}, ["a.csv"]))
        entry["basis"] += " 文献甲 附表B"
        self.assertFalse(fa.evidence_errors({"final:1": entry}, ["a.csv"]))
        create(self.current, "NEW", {"b.csv": "值\n" + "1.2±0.2\n" * 12})
        self.assertNotIn("public_values", str(fa.match(self.current, self.db)["signals"]))
        write_csv(self.library, [head + ["质检结论"], ["文献甲", "附表", "42.52", "通过"]])
        self.assertRaisesRegex(
            ValueError, "三列", fa.build, self.db, [self.past], [self.future], public=self.library
        )
        self.assertEqual(fa.match(self.current, self.db)["stats"]["public_values"], 3)

    def test_sources_in_word_fields_and_footnotes_not_in_summary(self):
        data = doc(
            '<p><t>参考文献未收录</t><instrText>HYPERLINK "https://doi.org/10.1111/sample"</instrText></p>'
        )
        r = self.run_check({"稿.docx": data})
        q = next(s for s in r["signals"] if s["kind"] == "public_text")
        self.assertIn("链接或脚注", q["location"])
        self.assertNotIn("public_text", str(self.run_check({"a.txt": "参考文献未收录，未使用公开数据。"})))
        data = doc("<p><t>实验三</t></p><p><t>实验目的</t></p><p><t>实验原理</t></p>")
        self.assertIn("teaching", str(self.run_check({"doc.docx": data})))

    def test_software_bars_only_new_submission_no_automatic_rejection_of_reference(self):
        r = self.run_check(
            {"说明书示意图.png": b"\x89PNG\r\n\x1a\nsynthetic", "x.PS1": "text", "__probe.txt": "test"}
        )
        self.assertEqual(len(r["blocks"]), 2)
        self.assertIn("auxiliary", str(r["signals"]))
        self.assertNotIn("one_image", str(r["signals"]))
        self.assertFalse(self.run_check({"说明书.pdf": b"unreadable"})["blocks"])

    def test_incomplete_file_is_internal_not_a_missing_supplier_attachment(self):
        r = self.run_check({"a.xlsx": office(**{"xl/worksheets/sheet1.xml": "<worksheet>"})})
        self.assertEqual([s["kind"] for s in r["signals"]], ["unread"])
        entry = dict(status="pass", prompt=fa.prompts(r)["final:7"], source="a.xlsx")
        self.assertTrue(fa.evidence_errors({"final:7": entry}, ["a.xlsx"]))
        entry["basis"] = "人工核读原件工作表1 B4"
        self.assertFalse(fa.evidence_errors({"final:7": entry}, ["a.xlsx"]))

    def test_only_actual_numerical_simulation_terms_flagged(self):
        r = self.run_check({"one.txt": "参照模拟胃液，未采用模拟数据。未见附件解析失败。"})
        self.assertNotIn("simulation", str(r))
        self.assertNotIn("origin_gap", str(r))
        r = self.run_check({"one.txt": "模拟标准曲线，未提供仪器原始导出。"})
        self.assertTrue({"simulation", "origin_gap"} <= {q["kind"] for q in r["signals"]})

    def test_meta_warning_must_be_accounted_for(self):
        r = self.run_check({"one.txt": "仪器登记"}, conclusion="模拟读数，供联测")
        prompt = fa.prompts(r)["final:5"]
        self.assertEqual(prompt["signals"][0]["file"], "meta.json")
        row = dict(status="pass", prompt=prompt, basis="仅检查 one.txt")
        self.assertTrue(fa.evidence_errors({"final:5": row}, ["one.txt"]))

    def test_different_files_with_one_reference_image_are_not_counted_twice(self):
        blob = b"\x89PNG\r\n\x1a\nplaceholder"
        r = self.run_check({"a.png": blob, "b.png": blob})
        self.assertEqual([i["kind"] for i in r["signals"]], ["one_image"])
        self.assertEqual(r["blocks"], [])
        r = self.run_check({"a.png": blob, "b.png": blob + b"2", "c.raw": b"data"})
        self.assertNotIn("one_image", [i["kind"] for i in r["signals"]])

    def test_roster_alias_never_drops_a_task_or_leaks_labels(self):
        write_csv(
            self.library,
            [
                ["题号", "题目名称", "质检结论"],
                ["1", "NEW", "隐私一"],
                ["2", "NEW_候选", "隐私二"],
                ["3", "NEW", "隐私三"],
            ],
        )
        r = self.run_check({"a.txt": "sample"}, roster=self.library)
        self.assertEqual((r["tasks"], r["aliases"]), (["1", "3"], ["2"]))
        self.assertNotIn("隐私", str(r))
        self.assertNotIn("隐私".encode(), self.db.read_bytes())
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE stats SET data=?", (json.dumps({"rule": "older"}),))
        self.assertRaisesRegex(ValueError, "索引版本", fa.match, self.current, self.db)

    def test_intake_and_strict_create_the_same_unresolved_prompts(self):
        self.raw.write_text("1 mm\n2 mm\n3 mm\n仅有转录\n", encoding="utf-8")
        a = self.package(record(3))
        fa.build(self.db, [self.past], [a.parent])
        out = self.home / "queue"
        queue = intake.run([a], out, final_index=self.db)
        self.assertIn("origin_gap", queue["items"][0]["final_signals"])
        r, sheet = strict_qc.inspect(a, final_index=self.db)
        source = json.loads((out / "001" / "review.json").read_bytes())["evidence_review"]
        self.assertEqual(r["review_scope"], "unipat")
        for i in range(1, 10):
            key = "final:" + str(i)
            self.assertEqual(source[key], sheet["evidence_review"][key])
            self.assertEqual(source[key]["status"], "unknown")
        self.assertIsNone(r["score"])
        self.assertEqual(strict_qc.inspect(a)[0]["review_scope"], "single_case")

    def test_examples_link_by_both_id_and_code_with_control_separate(self):
        guide = self.home / "guide.docx"
        guide.write_bytes(
            doc(
                "".join(f"<p><t>{i}. 样例 全量拒收</t></p>" for i in range(1, 10))
                + "<p><t>ISOPLEX_A（#1）数据与 ISOPLEX_B（#2）一致</t></p>"
            )
        )
        rows = [
            ["题号", "题目名称", "质检结论", "问题类型", "简要说明"],
            ["1", "ISOPLEX_A", "不通过", "甲", "原文"],
            ["2", "ISOPLEX_B", "通过", "通过", "原文"],
        ]
        write_csv(self.library, rows)
        self.assertEqual([r["role"] for r in fa.examples(guide, self.library)], ["反例", "对照题"])
        rows[2][1] = "ISOPLEX_C"
        write_csv(self.library, rows)
        self.assertRaisesRegex(ValueError, "题号或名称", fa.examples, guide, self.library)


class TestCalculations(TestCase):
    def test_xlsx_sparse_row_and_uncached_formula(self):
        data = office(
            **{
                "xl/worksheets/sheet1.xml": '<worksheet><sheetData><row r="5"><c r="C5" t="inlineStr"><is><t>均值</t></is></c><c r="E5"><f>1+3</f></c></row></sheetData></worksheet>'
            }
        )
        result = list(docs.read_tables(".xlsx", data))
        self.assertEqual(result[0][1][4], ["", "", "均值"])
        self.assertIsNone(result[1][1])
        self.assertIn("无缓存值", result[1][0])
        bad = office(**{"xl/worksheets/sheet1.xml": "<!DOCTYPE table><worksheet/>"})
        self.assertRaises(ValueError, list, docs.read_tables(".xlsx", bad))

    def test_mean_rounding_and_anchors(self):
        rows = [["组", "重复1", "重复2", "均值"], ["x", "2.14", "4.16", "3.2"], ["y", "3.15", "4.63", "3.20"]]
        notes = list(tables.row_means(rows, "样例"))
        self.assertEqual([n[0] for n in notes], ["样例 D3"])

    def test_balanced_groups_mean_or_sum_and_imbalance(self):
        rows = [
            ["试验号", "A", "B", "读数"],
            ["1", "1", "1", "10.00"],
            ["2", "1", "2", "12.00"],
            ["3", "2", "1", "14.00"],
            ["4", "2", "2", "16.00"],
        ]
        summary = [["均值", "A", "B"], ["K1", "11.0", "12.0"], ["K2", "15.0", "14.0"]]
        calc = lambda: list(tables.orthogonal("表1", rows, "表2", summary))
        self.assertFalse(calc())
        summary[1][1], summary[2][1] = "22.00", "30.00"
        self.assertFalse(calc())
        summary[1][1] = "50.00"
        self.assertIn("表1、表2", calc()[0][0])
        rows[1][1] = "2"
        self.assertFalse(calc())

    def test_text_summary_and_rounded_rsd(self):
        t = "三次测量分别为8.000、10.000、12.000，平均值为10.0，RSD为"
        self.assertFalse(list(tables.text_statistics(t + "20.00%")))
        self.assertIn("20.0000%", next(tables.text_statistics(t + "17.8%")))
        self.assertFalse(list(tables.text_statistics("三次读数为1、2、3、4，均值为5.6")))

    def test_repeated_precision_matters(self):
        head = ["峰面积", "RT"]
        self.assertFalse(list(tables.repeated_values([head, ["1", "1.2"], ["1", "2"]], "A")))
        self.assertTrue(list(tables.repeated_values([head, ["123456", "1.2"], ["123456", "2"]], "A")))
