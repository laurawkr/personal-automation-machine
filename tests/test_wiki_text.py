"""Offline storage fidelity and text proposal tests."""

import json
import unittest

from pam_agent.wiki_text import extract, render


class WikiTextTests(unittest.TestCase):
    def test_layout_preserves_nested_text_without_editing_nested_paragraph(self):
        page = "<ac:layout><ac:layout-section><ac:layout-cell><p>One</p></ac:layout-cell></ac:layout-section></ac:layout>"
        self.assertEqual(extract(page), "One")
        with self.assertRaises(ValueError):
            render(page, '{"action":"replace","old":"One","text":"Two"}')

    def test_append_preserves_bytes_and_does_not_render_macros(self):
        page = (
            '<h1>Résumé &mdash; 2026</h1><p><b>See </b><a href="private">this</a>.</p>'
            '<ac:structured-macro ac:name="private"><ac:plain-text-body>'
            "<![CDATA[<p>Hidden</p>]]></ac:plain-text-body></ac:structured-macro>"
            "<!--not for review--><p>Team &amp; scores</p>"
        )
        self.assertEqual(extract(page), "Résumé — 2026\nSee this.\nTeam & scores")
        updated, summary = render(
            page, json.dumps({"action": "append", "text": "Red & Blue < 5 > 3"})
        )
        self.assertEqual(updated, page + "<p>Red &amp; Blue &lt; 5 &gt; 3</p>")
        self.assertIn("+ Red & Blue < 5 > 3", summary)
        self.assertNotIn("private", summary)
        self.assertEqual(extract(updated).splitlines()[-1], "Red & Blue < 5 > 3")

    def test_targeted_replacement_keeps_identifiers_and_non_ascii_offsets(self):
        before = '<h1>📈 Café</h1>\n<p local-id="2b-07">'
        after = "</p>\n<p>Hello 🌵</p><!--end-->"
        old = "Tickets & scores"
        new = "Résumé & records"
        updated, summary = render(
            before + "Tickets &amp; scores" + after,
            json.dumps({"action": "replace", "old": old, "text": new}),
        )
        self.assertEqual(updated, before + "Résumé &amp; records" + after)
        self.assertIn("- " + old, summary)
        self.assertIn("+ " + new, summary)

    def test_answer_preserves_storage(self):
        page = "<p>Current coverage.</p>"
        updated, summary = render(
            page, json.dumps({"action": "answer", "text": "Line one.\nLine two."})
        )
        self.assertEqual(page, updated)
        self.assertIn("Read-only", summary)
        self.assertTrue(summary.endswith("Line one.\nLine two."))

    def test_no_ambiguous_or_unsupported_replacements(self):
        for page in (
            "<p>Old</p><p>Old</p>",
            "<div><p>Old</p></div>",
            "<p>Old.</p>",
            "<p>Old</p><p><em>Old</em></p>",
            "<p><b>Old</b></p>",
            "<p>O<!--private-->ld</p>",
            '<p style="color:red">Old</p>',
            "<ac:macro><p>Old</p></ac:macro>",
            "<p/>",
            "<p><![CDATA[Old]]></p>",
            "<p> Old </p>",
            "<p>Other</p>",
        ):
            with self.subTest(page=page), self.assertRaises(ValueError):
                render(page, json.dumps({"action": "replace", "old": "Old", "text": "New"}))

    def test_no_commands_markup_hidden_controls_or_empty_edits(self):
        for text in (
            "",
            " ",
            "already",
            "bad\nline",
            "bad\x1b",
            "bad\u202e",
            "bad\ud800",
            "http://example.invalid",
            "<script>bad</script>",
            "PAM STOP",
            "PAM DOC xyz",
            "ＰＡＭ ＲＵＮ 123",
            "x" * 4001,
            None,
            8,
            [],
            {},
        ):
            with self.subTest(text=repr(text)[:24]), self.assertRaises(ValueError):
                render(
                    "<p>already</p>",
                    json.dumps({"action": "replace", "old": "already", "text": text}),
                )

    def test_strict_json(self):
        for proposal in (
            '{"action":"delete","text":"old"}',
            "{}",
            "[1]",
            "no",
            None,
            '{"action":"answer","action":"append","text":"new"}',
            '{"action":"append","old":"old","text":"new"}',
            '{"action":"answer","text":"new","page":"other"}',
            '{"action":"replace"}',
        ):
            with self.subTest(proposal=proposal), self.assertRaises(ValueError):
                render("<p>old</p>", proposal)

    def test_bad_storage_fails_closed(self):
        for page in (
            "<p>unfinished",
            "<p>&unknown;</p>",
            "<p>\ud800</p>",
            "<p>\x00</p>",
            '<!DOCTYPE body [<!ENTITY ext "bad">]><p>&ext;</p>',
            "</body><p>outside</p>",
            "<div>" * 130 + "</div>" * 130,
            None,
        ):
            with self.assertRaises(ValueError):
                extract(page)
            with self.assertRaises(ValueError):
                render(page, '{"action":"append","text":"ok"}')
