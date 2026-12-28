"""Synthetic editorial cases. No workspace data or service dependency."""
from copy import deepcopy
from zipfile import ZipFile

from scripts import intake, review_focus, review_sheet, strict_qc, verify_case_zip
from tests.test_schema import PackageFixture, record


def route(text):
    raw = text.encode("utf-8")
    lines = review_sheet.feedback_items(raw)
    sheet = {"evidence_review": {k: {"prompt": v} for k, v in lines.items()}}
    result = {"review_focus": review_focus.build(sheet, {})}
    item = dict(feedback_sha256="bound", known_gaps=0, hints=[],
                source_requests=[k for k, v in lines.items() if v["check_source"]])
    item["entry"] = intake.reading_order(item, result, sheet)
    item["codes"] = [r["code"] for r in result["review_focus"]]
    return item


class ReviewFocusTests(PackageFixture):
    def test_scope_before_secondary_request_but_both_kept(self):
        z = self.package(record(3))
        fb = self.home / "feedback.txt"
        fb.write_text("未达完整实验流程门槛。原件中实际完成的末项未纳入步骤。\n请补充第二份独立凭证。", encoding="utf-8")
        q = intake.run([z], self.home / "intake", feedback=fb)
        item = q["items"][0]
        self.assertEqual(item["first_read"], "scope_review")
        self.assertEqual(item["scope_feedback"], ["feedback:1"])
        self.assertEqual(item["source_requests"], ["feedback:2"])
        self.assertEqual(item["status"], "needs_evidence_review")
        self.assertFalse(q["submitted"])
        result, sheet = strict_qc.inspect(z, feedback=fb)
        self.assertEqual(result["review_focus"], item["review_focus"])
        self.assertNotIn("review_focus", sheet)
        self.assertIsNone(result["score"])
        focus = {x["code"]: x["feedback"] for x in result["review_focus"]}
        self.assertEqual(focus["whole_record"], ["feedback:1"])
        self.assertEqual(focus["source_request"], ["feedback:2"])
        self.assertEqual(focus["body_coverage"], ["feedback:1"])

    def test_distinguish_origin_from_step_count(self):
        item = route("非真实一手湿实验，属于公开数据二次整理。已有五步。")
        self.assertEqual(item["entry"], "evidence_review")
        self.assertEqual(item["codes"], ["primary_source"])
        self.assertEqual(route("已核实四项活动，仍属同批拆分。")["entry"], "scope_review")

    def test_no_score_driven_verdict(self):
        self.assertEqual(route("95/100，样品归属冲突。")["codes"], ["attribution"])
        self.assertEqual(route("结果逐字复制操作。")["codes"], ["missing_result"])
        self.assertIn("missing_result", route("用缺口评注代替实际产出。")["codes"])
        self.assertEqual(route("99/100，未发现事实冲突。")["codes"], [])
        self.assertEqual(route("数字无事实冲突，但计划内部矛盾。")["codes"], ["attribution"])
        self.assertIn("plan_origin", route("把通用 SOP 当成本次实际执行。")["codes"])

    def test_specialist_focus_has_no_automatic_decision(self):
        item = route("建议专项复核。\n碎片化拆题，请补充独立凭证。")
        self.assertEqual(item["entry"], "explicit_review")
        self.assertEqual(item["codes"], ["specialist"])
        self.assertEqual(item["source_requests"], ["feedback:2"])
        self.assertEqual(item["scope_feedback"], [])

    def test_do_not_convert_negative_language_to_new_requests(self):
        for text in ("无需补充原始记录，只改转述口吻。", "请补充背景，原件已附，不用再提供材料。",
                     "不缺原始记录，请仅更正转述。"):
            with self.subTest(text=text):
                self.assertNotIn("source_request", route(text)["codes"])
        self.assertIn("source_request", route("无须新增资料，但另需本次独立凭证。")["codes"])
        self.assertEqual(route("请补充背景，原件已附。")["source_requests"], ["feedback:1"])
        for text in ("同批并无拆单或拆题。", "完整实验已核实，原件齐全，请改写转述。"):
            self.assertEqual(route(text)["entry"], "explicit_review")

    def test_metadata_field_is_not_a_missing_file(self):
        x = route("meta.json 中计划缺失；另需本次独立原件。")
        self.assertNotIn("archive", x["codes"])
        self.assertEqual(x["entry"], "evidence_review")
        self.assertIn("archive", route("本次单例包没有 meta.json。")["codes"])
        self.assertIn("file_identity", route("文档属性标题残留另一件信息。")["codes"])

    def test_repeated_hint_is_deduplicated_with_locations(self):
        item = route("结果为空。\n结果为空，分析没有实际产出。")
        self.assertEqual(item["codes"], ["missing_result"])
        self.assertEqual(item["review_focus"][0]["feedback"], ["feedback:1", "feedback:2"])

    def test_pointer_and_copy_do_not_grade_or_mutate(self):
        m = record(3)
        m["steps"][0]["result"] = "见附件1。"
        m["steps"][1]["result"] = m["steps"][1]["procedure"]
        m["steps"][2]["result"] = "见附件3，原表有三项读数。"
        z = self.package(m)
        result, draft = strict_qc.inspect(z)
        self.assertEqual(result["status"], "needs_review")
        self.assertIsNone(result["score"])
        self.assertEqual(result["review_focus"][0]["fields"], ["steps[0].result", "steps[1].result"])
        before = deepcopy(draft)
        self.assertEqual(review_focus.build(draft, result["checks"]), result["review_focus"])
        self.assertEqual(draft, before)

    def test_transcription_needs_an_actual_gap(self):
        for value in ("表格按原件转录。原始凭证齐全，未附排版说明。",
                      "统计表是原件转录，原始凭据已齐。另一份文档没有目录，原表完整。",
                      "表格按原件转录。", "未附原始记录。"):
            result = review_focus.build({"decisions": {"objective": {"excerpt": value}}, "evidence_review": {}}, {})
            self.assertEqual(result, [])
        m = record(3)
        m["conclusion"] = "仅有转录，未附原始记录。"
        z = self.package(m)
        q = intake.run([z], self.home / "triage")
        item = q["items"][0]
        self.assertEqual(item["review_focus"][0]["fields"], ["conclusion"])
        self.assertEqual(item["first_read"], "evidence_review")
        self.assertEqual(item["source_requests"], [])
        self.assertEqual(item["status"], "needs_review")

    def test_archive_roots_and_unfit_inputs(self):
        z = self.package(record(3))
        with ZipFile(z) as f:
            files = {n.split("/", 1)[-1]: f.read(n) for n in f.namelist() if not n.endswith("/")}
        self.assertEqual(verify_case_zip.verify(z)["清单路径"], "DEMO_1/meta.json")
        root = self.home / "root.zip"
        with ZipFile(root, "w") as f:
            for k, v in files.items():
                f.writestr(k, v)
        self.assertEqual(verify_case_zip.verify(root)["清单路径"], "meta.json")
        for i, (members, message) in enumerate(((["readme.txt"], "未找到"), (["X/meta.json", "Y/meta.json"], "多份"))):
            z2 = self.home / f"bad-{i}.zip"
            with ZipFile(z2, "w") as f:
                for member in members:
                    f.writestr(member, b"{}")
            with self.assertRaisesRegex(ValueError, message):
                verify_case_zip.verify(z2)
