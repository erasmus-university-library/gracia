import re

from test_html_pages import PagesCase, person


class ReferencesCase(PagesCase):
    def setUp(self):
        super().setUp()
        # 5 points at 6 (foaf:knows): 6 is referenced, 5 is not
        self.add(person(5, extra=" ; foaf:knows <ark:/99999/ir/person/6>") + person(6))

    def page(self, path, headers=None, query=""):
        return self.get(path + query, headers=headers or self.admin)

    def json(self, path: str) -> dict:
        got = self.client().get(
            path, headers={**self.admin, "Accept": "application/json"}
        )
        return got.json

    def buttons(self, html: str) -> str:
        found = re.search(
            r'<div class="mb-3 deform-form-buttons.*?</fieldset>', html, re.S
        )
        return found[0] if found else ""


class ReferencesButtonsTest(ReferencesCase):
    def test_a_record_that_is_pointed_at_has_a_references_button_and_a_delete_that_waits(
        self,
    ):
        got = self.page("/test_repo/person/6/edit")
        self.assertEqual(got.status_int, 200)
        row = self.buttons(got.text)
        self.assertIn(
            'id="person6" ' if False else 'id="deformsave"', row
        )  # Save is there
        self.assertIn("References (1)", row)
        self.assertIn("/test_repo/person/6/references", row)
        delete = re.search(r'<button[^>]*id="record-delete"[^>]*>', row)
        self.assertIsNotNone(delete)
        self.assertIn(" disabled", delete[0])
        self.assertIn("data-delete-url", delete[0])
        # to the right of Save, Delete before References
        self.assertIn("ms-auto", row)
        self.assertLess(row.index('id="deformsave"'), row.index("record-delete"))
        self.assertLess(row.index("record-delete"), row.index("record-references"))
        self.assertIn("references.js", got.text)

    def test_a_record_that_nothing_points_at_has_a_delete_that_can_be_pressed(self):
        got = self.page("/test_repo/person/5/edit")
        row = self.buttons(got.text)
        self.assertNotIn("References", row)
        delete = re.search(r'<button[^>]*id="record-delete"[^>]*>', row)
        self.assertIsNotNone(delete)
        self.assertNotIn(" disabled", delete[0])
        self.assertIn(
            'data-delete-after="http://localhost/test_repo/person/"', delete[0]
        )
        self.assertIn("references.js", got.text)

    def test_only_who_may_delete_has_the_button_and_a_form_in_a_dialog_or_to_add_has_none(
        self,
    ):
        got = self.page("/test_repo/person/6/edit", headers=self.editor)
        row = self.buttons(got.text)
        self.assertNotIn("record-delete", row)  # an editor edits
        self.assertIn("References (1)", row)
        for path, query in (
            ("/test_repo/person/6/edit", "?embed=1"),
            ("/test_repo/person/add", ""),
        ):
            row = self.buttons(self.page(path, query=query).text)
            self.assertNotIn("record-delete", row, path)
            self.assertNotIn("References", row, path)

    def test_the_references_are_listed_twenty_at_a_time(self):
        self.add(
            "".join(
                person(n, extra=" ; foaf:knows <ark:/99999/ir/person/6>")
                for n in range(100, 125)
            )
        )  # 26 in all, with 5
        first = self.json("/test_repo/person/6/references")
        self.assertEqual(
            (first["total"], first["page"], first["pages"], first["size"]),
            (26, 1, 2, 20),
        )
        self.assertEqual(len(first["records"]), 20)
        entry = first["records"][0]
        self.assertEqual(set(entry), {"label", "type", "url"})
        self.assertEqual(entry["type"], "Person")
        self.assertTrue(entry["url"].startswith("http://localhost/test_repo/person/"))
        second = self.json("/test_repo/person/6/references?page=2")
        self.assertEqual(len(second["records"]), 6)
        urls = [r["url"] for r in first["records"] + second["records"]]
        self.assertEqual(len(set(urls)), 26)
        self.assertIn("http://localhost/test_repo/person/5/", urls)
        names = [r["label"] for r in first["records"] + second["records"]]
        self.assertIn("Person 5", names)
        for bad, status in (("0", 400), ("x", 400), ("-1", 400), ("3", 404)):
            got = self.client().get(
                f"/test_repo/person/6/references?page={bad}",
                headers={**self.admin, "Accept": "application/json"},
                expect_errors=True,
            )
            self.assertEqual(got.status_int, status, bad)

    def test_the_references_are_for_who_may_edit_and_a_record_with_none_has_an_empty_list(
        self,
    ):
        editor = self.client().get(
            "/test_repo/person/6/references",
            headers={**self.editor, "Accept": "application/json"},
        )
        self.assertEqual(editor.json["total"], 1)
        anonymous = self.client().get(
            "/test_repo/person/6/references", expect_errors=True
        )
        self.assertIn(anonymous.status_int, (401, 403))
        none = self.json("/test_repo/person/5/references")
        self.assertEqual((none["total"], none["pages"], none["records"]), (0, 1, []))


class ReferencesPageTest(ReferencesCase):
    """The page that the dialog shows (an iframe): the references as HTML."""

    def html(self, path, headers=None):
        return self.client().get(
            path,
            headers={**(headers or self.admin), "Accept": "text/html"},
            expect_errors=True,
        )

    def test_the_page_lists_the_records_that_point_at_the_record_with_a_link_to_each(
        self,
    ):
        got = self.html("/test_repo/person/6/references")
        self.assertEqual(got.status_int, 200)
        self.assertEqual(got.content_type, "text/html")
        self.assertIn("1 record points", got.text)
        self.assertIn('href="http://localhost/test_repo/person/5/"', got.text)
        self.assertIn("Person 5", got.text)
        self.assertIn(
            "navbar" if False else "gracia-logo", got.text
        )  # the page around it
        self.assertNotIn('target="_top"', got.text)
        none = self.html("/test_repo/person/5/references")
        self.assertIn("0 records point", none.text)
        self.assertIn("No record that you may see", none.text)

    def test_in_a_dialog_it_has_no_page_around_it_and_its_links_open_in_the_window(
        self,
    ):
        got = self.html("/test_repo/person/6/references?embed=1")
        self.assertEqual(got.status_int, 200)
        self.assertNotIn("gracia-logo", got.text)  # no header
        self.assertIn('target="_top"', got.text)
        self.assertIn('href="http://localhost/test_repo/person/5/"', got.text)

    def test_the_pages_are_linked_and_keep_the_dialog_a_dialog(self):
        self.add(
            "".join(
                person(n, extra=" ; foaf:knows <ark:/99999/ir/person/6>")
                for n in range(100, 125)
            )
        )
        first = self.html("/test_repo/person/6/references?embed=1")
        self.assertEqual(first.text.count('class="list-group-item'), 20)
        self.assertIn("Page 1 of 2", first.text)
        self.assertIn("references?embed=1&amp;page=2", first.text)
        self.assertIn("disabled", first.text)  # no Previous on the first page
        second = self.html("/test_repo/person/6/references?page=2&embed=1")
        self.assertIn("Page 2 of 2", second.text)
        self.assertIn("references?embed=1&amp;page=1", second.text)
        for bad, status in (("0", 400), ("x", 400), ("3", 404)):
            got = self.html(f"/test_repo/person/6/references?page={bad}")
            self.assertEqual(got.status_int, status, bad)
        anonymous = self.client().get(
            "/test_repo/person/6/references",
            headers={"Accept": "text/html"},
            expect_errors=True,
        )
        self.assertIn(anonymous.status_int, (401, 403))
