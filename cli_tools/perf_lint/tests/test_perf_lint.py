"""End-to-end tests: bad code in, expected findings out.

Each test writes a small fake addon into a temp directory, runs the real
lint() pipeline over it (parsing → scanning → checkers → noqa filtering)
and asserts the finding codes. The fixtures double as living documentation
of what each check catches — and, just as important, what it must NOT flag.

Run from the pyproject directory:
    python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".."))

from perf_lint import Config, cache, lint  # noqa: E402
from perf_lint.cli import main  # noqa: E402
from perf_lint.parsing import analyze_file  # noqa: E402

# not the cache of whoever runs the tests
_CACHE = tempfile.TemporaryDirectory()
os.environ["XDG_CACHE_HOME"] = _CACHE.name

_CWD = tempfile.TemporaryDirectory()


def setUpModule():
    # `score` looks for an odoo.conf from the current folder up: inside an
    # Odoo project, every test would parse all of its addons
    unittest.addModuleCleanup(os.chdir, os.getcwd())
    os.chdir(_CWD.name)


HEADER = "from odoo import api, fields, models\n\n\n"


def lint_sources(sources, select=None, ignore=None):
    """Write {filename: source} into a temp dir and lint the directory.

    Returns (findings, n_suppressed)."""
    with tempfile.TemporaryDirectory() as tmp:
        for name, src in sources.items():
            src = textwrap.dedent(src)
            if name.endswith(".py"):
                compile(src, name, "exec")  # broken fixture must fail the test
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                fh.write(src)
        return lint([tmp], [], Config(select, ignore))


def lint_model(body, **kw):
    """Lint one file holding a single my.ticket model with `body` inside."""
    src = HEADER + (
        'class Ticket(models.Model):\n'
        '    _name = "my.ticket"\n\n'
        '    name = fields.Char(index=True)\n'
        '    partner_id = fields.Many2one("res.partner", index=True)\n\n'
        + textwrap.indent(textwrap.dedent(body), "    ")
    )
    return lint_sources({"models.py": src}, **kw)


def codes(findings):
    return [f.code for f in findings]


class LoopCheckTests(unittest.TestCase):
    """SD10x — a query per iteration instead of one batch."""

    def test_sd101_query_in_loop(self):
        findings, _ = lint_model("""
            def slow(self):
                for rec in self:
                    self.env["res.partner"].search([("id", "=", rec.id)])
        """)
        self.assertEqual(codes(findings), ["SD101"])
        self.assertEqual(findings[0].severity, "error")

    def test_sd101_lambda_in_filtered_counts_as_loop(self):
        # a lambda passed to filtered() runs once per record
        findings, _ = lint_model("""
            def slow(self):
                return self.filtered(
                    lambda r: self.env["res.partner"].search(
                        [("id", "=", r.id)]))
        """)
        self.assertEqual(codes(findings), ["SD101"])

    def test_sd102_write_in_loop(self):
        findings, _ = lint_model("""
            def tag_all(self):
                for rec in self:
                    rec.write({"name": "x"})
        """)
        self.assertEqual(codes(findings), ["SD102"])

    def test_sd102_chunked_batch_create_is_clean(self):
        # create([listcomp]) per iteration is chunked batching, not N+1
        findings, _ = lint_model("""
            def import_batches(self, batches):
                for batch in batches:
                    self.env["my.ticket"].create(
                        [{"name": n} for n in batch])
        """)
        self.assertEqual(codes(findings), [])

    def test_sd103_query_in_compute(self):
        findings, _ = lint_model("""
            count = fields.Integer(compute="_compute_count")

            @api.depends("partner_id")
            def _compute_count(self):
                for rec in self:
                    rec.count = self.env["my.ticket"].search_count(
                        [("partner_id", "=", rec.partner_id.id)])
        """)
        self.assertEqual(codes(findings), ["SD103"])

    def test_sd103_falls_back_to_sd101_when_disabled(self):
        findings, _ = lint_model("""
            count = fields.Integer(compute="_compute_count")

            @api.depends("partner_id")
            def _compute_count(self):
                for rec in self:
                    rec.count = self.env["my.ticket"].search_count(
                        [("partner_id", "=", rec.partner_id.id)])
        """, ignore=["SD103"])
        self.assertEqual(codes(findings), ["SD101"])

    def test_sd104_query_in_create_override(self):
        findings, _ = lint_model("""
            def create(self, vals_list):
                records = super().create(vals_list)
                for rec in records:
                    rec.code = self.env["ir.sequence"].next_by_code(
                        "my.ticket")
                return records
        """)
        self.assertEqual(codes(findings), ["SD104"])
        self.assertIn("next_by_code", findings[0].message)

    def test_sd105_uniqueness_check_in_constrains(self):
        findings, _ = lint_model("""
            @api.constrains("name")
            def _check_unique_name(self):
                for rec in self:
                    if self.search_count([("name", "=", rec.name),
                                          ("id", "!=", rec.id)]):
                        raise ValueError("duplicate name")
        """)
        self.assertEqual(codes(findings), ["SD105"])
        # ('id', '!=', ...) in the domain = hand-rolled uniqueness check
        self.assertIn("models.Constraint", findings[0].message)

    def test_sd106_raw_sql_in_loop_is_info_only(self):
        findings, _ = lint_model("""
            def _archive_old(self):
                while True:
                    self.env.cr.execute("UPDATE my_ticket SET active=false")
        """)
        self.assertEqual(codes(findings), ["SD106"])
        self.assertEqual(findings[0].severity, "info")

    def test_sd107_invalidate_in_loop(self):
        findings, _ = lint_model("""
            def refresh(self):
                for rec in self:
                    self.env.invalidate_all()
        """)
        self.assertEqual(codes(findings), ["SD107"])
        self.assertEqual(findings[0].severity, "warning")

    def test_sd107_flush_outside_loop_is_clean(self):
        findings, _ = lint_model("""
            def refresh(self):
                self.env.flush_all()
        """)
        self.assertEqual(codes(findings), [])

    def test_sd106_module_level_migration_function(self):
        # module-level functions (migration scripts) are scanned too
        findings, _ = lint_sources({"migrate.py": """
            def migrate(cr, version):
                for chunk in range(10):
                    cr.execute("UPDATE my_ticket SET x=1 WHERE id > %s",
                               (chunk,))
        """})
        self.assertEqual(codes(findings), ["SD106"])


class OrmCheckTests(unittest.TestCase):
    """SD20x — asking the ORM the wrong way."""

    def test_sd201_unbounded_search_all(self):
        findings, _ = lint_model("""
            def load_all(self):
                return self.env["res.partner"].search([])
        """)
        self.assertEqual(codes(findings), ["SD201"])
        self.assertEqual(findings[0].severity, "warning")

    def test_sd201_limit_makes_it_clean(self):
        findings, _ = lint_model("""
            def load_some(self):
                return self.env["res.partner"].search([], limit=100)
        """)
        self.assertEqual(codes(findings), [])

    def test_sd202_filtered_after_search(self):
        findings, _ = lint_model("""
            def actives(self):
                partners = self.env["res.partner"].search([("id", ">", 1)])
                return partners.filtered(lambda p: p.active)
        """)
        self.assertEqual(codes(findings), ["SD202"])

    def test_sd203_len_of_search(self):
        findings, _ = lint_model("""
            def count_named(self):
                return len(self.search([("name", "!=", False)]))
        """)
        self.assertEqual(codes(findings), ["SD203"])

    def test_sd204_sorted_after_search(self):
        findings, _ = lint_model("""
            def newest(self):
                tickets = self.env["my.ticket"].search(
                    [("name", "!=", False)])
                return tickets.sorted("name")
        """)
        self.assertEqual(codes(findings), ["SD204"])
        self.assertEqual(findings[0].severity, "info")

    def test_sd204_sorted_on_plain_recordset_is_clean(self):
        findings, _ = lint_model("""
            def by_name(self):
                return self.sorted("name")
        """)
        self.assertEqual(codes(findings), [])

    def test_sd205_search_as_truth_test(self):
        findings, _ = lint_model("""
            def has_named(self):
                if self.search([("name", "=", "x")]):
                    return True
                return False
        """)
        self.assertEqual(codes(findings), ["SD205"])
        self.assertEqual(findings[0].severity, "warning")

    def test_sd205_limit_1_is_clean(self):
        findings, _ = lint_model("""
            def has_named(self):
                if self.search([("name", "=", "x")], limit=1):
                    return True
                return False
        """)
        self.assertEqual(codes(findings), [])

    def test_sd205_result_kept_in_a_variable_is_not_flagged(self):
        # conservative: the recordset is bound and may be used afterwards
        # (but the [0] on the unlimited search is SD206's business)
        findings, _ = lint_model("""
            def first_named(self):
                records = self.search([("name", "=", "x")])
                if records:
                    return records[0]
        """)
        self.assertEqual(codes(findings), ["SD206"])

    def test_sd206_index_zero_on_search(self):
        findings, _ = lint_model("""
            def first(self):
                return self.search([("name", "=", "x")])[0]
        """)
        self.assertEqual(codes(findings), ["SD206"])
        self.assertEqual(findings[0].severity, "warning")
        self.assertIn("limit=1", findings[0].message)

    def test_sd206_head_slice_on_search(self):
        findings, _ = lint_model("""
            def first_five(self):
                return self.search([("name", "=", "x")])[:5]
        """)
        self.assertEqual(codes(findings), ["SD206"])
        self.assertIn("limit=5", findings[0].message)

    def test_sd206_through_variable(self):
        findings, _ = lint_model("""
            def first(self):
                records = self.search([("name", "=", "x")])
                return records[:1]
        """)
        self.assertEqual(codes(findings), ["SD206"])

    def test_sd206_limited_search_is_clean(self):
        findings, _ = lint_model("""
            def first(self):
                return self.search([("name", "=", "x")], limit=1)[0]
        """)
        self.assertEqual(codes(findings), [])

    def test_sd206_limited_variable_is_clean(self):
        findings, _ = lint_model("""
            def first(self):
                records = self.search([("name", "=", "x")], limit=5)
                return records[0]
        """)
        self.assertEqual(codes(findings), [])

    def test_sd206_plain_recordset_subscript_is_clean(self):
        findings, _ = lint_model("""
            def first(self):
                return self[0]
        """)
        self.assertEqual(codes(findings), [])

    def test_sd207_sum_over_mapped_search(self):
        findings, _ = lint_model("""
            def total(self):
                lines = self.search([("name", "=", "x")])
                return sum(lines.mapped("amount"))
        """)
        self.assertEqual(codes(findings), ["SD207"])
        self.assertEqual(findings[0].severity, "warning")
        self.assertIn("read_group", findings[0].message)

    def test_sd207_max_over_chained_search(self):
        findings, _ = lint_model("""
            def newest(self):
                return max(self.search(
                    [("name", "=", "x")]).mapped("amount"))
        """)
        self.assertEqual(codes(findings), ["SD207"])

    def test_sd207_mapped_on_plain_recordset_is_clean(self):
        # self is the already-loaded batch: no extra fetch to save
        findings, _ = lint_model("""
            def total(self):
                return sum(self.mapped("amount"))
        """)
        self.assertEqual(codes(findings), [])

    def test_sd207_mapped_lambda_is_clean(self):
        # a lambda cannot be expressed as a read_group aggregate
        findings, _ = lint_model("""
            def total(self):
                lines = self.search([("name", "=", "x")])
                return sum(lines.mapped(lambda r: 1))
        """)
        self.assertEqual(codes(findings), [])


class FilteredInPythonTests(unittest.TestCase):
    def test_only_what_a_domain_can_do_is_flagged(self):
        for predicate, expected in (("t.name == 'a'", ["SD202"]),
                                    ("t.name.startswith('a')", ["SD202"]),
                                    ("clean(t.name) == 'a'", []),
                                    ("t._is_late()", []),
                                    ("t.sudo()._is_late()", []),
                                    ("t.sudo().name == 'a'", ["SD202"]),
                                    ("t.name == 'a' and t._is_late()",
                                     ["SD202"]),
                                    ("clean(t.name) and t._is_late()", [])):
            with self.subTest(predicate=predicate):
                findings, _n = lint_model(f"""
                    def load(self):
                        found = self.search([("name", "!=", False)])
                        return found.filtered(lambda t: {predicate})
                """, select=["SD202"])
                self.assertEqual(codes(findings), expected)


class IndexCheckTests(unittest.TestCase):
    """SD30x — indexing."""

    def _searched_many2one(self, options):
        findings, _ = lint_model(f"""
            team_id = fields.Many2one("my.team"{options})

            def by_team(self, team):
                return self.search([("team_id", "=", team.id)])
        """)
        return codes(findings)

    def test_sd302_many2one_is_not_indexed_by_default(self):
        self.assertEqual(self._searched_many2one(""), ["SD302"])
        self.assertEqual(self._searched_many2one(", index=False"), ["SD302"])

    def test_sd302_indexed_many2one_is_clean(self):
        self.assertEqual(self._searched_many2one(", index=True"), [])
        # company-dependent fields get btree_not_null from the ORM
        self.assertEqual(
            self._searched_many2one(", company_dependent=True"), [])

    def test_sd302_searched_field_without_index_cross_file(self):
        findings, _ = lint_sources({
            "order.py": """
                from odoo import fields, models


                class Order(models.Model):
                    _name = "my.order"

                    ref = fields.Char()
            """,
            "service.py": """
                from odoo import models


                class OrderService(models.Model):
                    _inherit = "my.order"

                    def find_by_ref(self, code):
                        return self.env["my.order"].search(
                            [("ref", "=", code)])
            """,
        })
        self.assertEqual(codes(findings), ["SD302"])
        # the finding anchors at the field DECLARATION, not the search
        self.assertTrue(findings[0].path.endswith("order.py"))

    def test_sd302_indexed_field_is_clean(self):
        findings, _ = lint_sources({"order.py": """
            from odoo import fields, models


            class Order(models.Model):
                _name = "my.order"

                ref = fields.Char(index=True)

                def find_by_ref(self, code):
                    return self.env["my.order"].search([("ref", "=", code)])
        """})
        self.assertEqual(codes(findings), [])

    def test_sd302_skips_low_cardinality_selection(self):
        findings, _ = lint_sources({"order.py": """
            from odoo import fields, models


            class Order(models.Model):
                _name = "my.order"

                state = fields.Selection([("a", "A"), ("b", "B")])

                def drafts(self):
                    return self.env["my.order"].search(
                        [("state", "=", "a")], limit=80)
        """})
        self.assertEqual(codes(findings), [])

    def test_sd303_ilike_domain(self):
        findings, _ = lint_model("""
            def fuzzy(self, term):
                return self.env["my.ticket"].search([("name", "ilike", term)])
        """)
        self.assertEqual(codes(findings), ["SD303"])
        self.assertEqual(findings[0].severity, "info")

    def test_sd303_equal_like_operators(self):
        def lint_term(op, value):
            return lint_model(f"""
                def fuzzy(self, term):
                    return self.search([("name", "{op}", {value})])
            """)[0]

        self.assertEqual(lint_term("=like", "term + '%'"), [])
        self.assertEqual(codes(lint_term("=like", "'%x'")), ["SD303"])
        findings = lint_term("=ilike", "term")
        self.assertEqual(codes(findings), ["SD303"])
        self.assertIn("case-insensitive", findings[0].message)

    def test_sd304_dotted_domain_through_one2many(self):
        findings, _ = lint_model("""
            line_ids = fields.One2many("my.line", "ticket_id")

            def done(self):
                return self.search([("line_ids.state", "=", "done")],
                                   limit=5)
        """)
        self.assertEqual(codes(findings), ["SD304"])
        self.assertEqual(findings[0].severity, "info")

    def test_sd304_dotted_through_many2one_is_clean(self):
        findings, _ = lint_model("""
            def by_partner_name(self):
                return self.search([("partner_id.name", "=", "x")],
                                   limit=5)
        """)
        self.assertEqual(codes(findings), [])

    def test_sql_view_cannot_be_indexed(self):
        source = """
            from odoo import fields, models


            class Report(models.Model):
                _name = "my.report"
                _auto = {}
                _order = "ref"

                ref = fields.Char()
                code = fields.Char()

                def find(self):
                    return self.search([("code", "=", "a")], limit=1)
        """
        for auto, expected in ("False", []), ("True", ["SD302", "SD305"]):
            findings, _ = lint_sources({"report.py": source.format(auto)})
            self.assertEqual(sorted(codes(findings)), expected)

    def test_sd305_order_on_unindexed_field(self):
        findings, _ = lint_sources({"order.py": """
            from odoo import fields, models


            class Order(models.Model):
                _name = "my.order"
                _order = "ref desc, id"

                ref = fields.Char()
        """})
        self.assertEqual(codes(findings), ["SD305"])
        self.assertEqual(findings[0].severity, "warning")
        self.assertIn("'ref'", findings[0].message)

    def test_sd305_indexed_order_field_is_clean(self):
        findings, _ = lint_sources({"order.py": """
            from odoo import fields, models


            class Order(models.Model):
                _name = "my.order"
                _order = "ref desc, id"

                ref = fields.Char(index=True)
        """})
        self.assertEqual(codes(findings), [])

    def test_sd305_unknown_base_field_is_clean(self):
        # create_date is not declared in the linted source: stay quiet
        findings, _ = lint_sources({"order.py": """
            from odoo import fields, models


            class Order(models.Model):
                _name = "my.order"
                _order = "create_date desc, id"

                ref = fields.Char()
        """})
        self.assertEqual(codes(findings), [])

    def test_sd305_order_field_declared_in_other_file(self):
        # cross-file: _order in the inheriting class, field in the base
        findings, _ = lint_sources({
            "order.py": """
                from odoo import fields, models


                class Order(models.Model):
                    _name = "my.order"

                    ref = fields.Char()
            """,
            "sorted.py": """
                from odoo import models


                class OrderSorted(models.Model):
                    _inherit = "my.order"
                    _order = "ref"
            """,
        })
        self.assertEqual(codes(findings), ["SD305"])
        # the finding anchors at the _order declaration
        self.assertTrue(findings[0].path.endswith("sorted.py"))

    def test_sd303_trigram_index_is_clean(self):
        findings, _ = lint_sources({"tag.py": """
            from odoo import fields, models


            class Tag(models.Model):
                _name = "my.tag"

                name = fields.Char(index="trigram")

                def fuzzy(self, term):
                    return self.env["my.tag"].search(
                        [("name", "ilike", term)], limit=10)
        """})
        self.assertEqual(codes(findings), [])


class StorageCheckTests(unittest.TestCase):
    """SD40x — storage and recompute amplification."""

    def test_sd401_binary_in_table(self):
        findings, _ = lint_model("""
            photo = fields.Binary(attachment=False)
        """)
        self.assertEqual(codes(findings), ["SD401"])

    def test_sd401_default_attachment_is_clean(self):
        findings, _ = lint_model("""
            photo = fields.Binary()
        """)
        self.assertEqual(codes(findings), [])

    def _stored_compute(self, depends, fields=""):
        findings, _ = lint_model(f"""
            {fields}
            total = fields.Float(compute="_compute_total", store=True)

            @api.depends({depends})
            def _compute_total(self):
                for rec in self:
                    rec.total = 0
        """)
        return findings

    def test_sd402_one2many_total_is_clean(self):
        # one changed line recomputes one parent
        lines = 'line_ids = fields.One2many("my.line", "ticket_id")'
        self.assertEqual(self._stored_compute('"line_ids.amount"', lines), [])
        self.assertEqual(self._stored_compute('"line_ids.amount"'), [])

    def test_sd402_through_many2one_back_to_siblings(self):
        # partner_id is declared; ticket_ids resolves by its *_ids name
        findings = self._stored_compute('"partner_id.ticket_ids"')
        self.assertEqual(codes(findings), ["SD402"])
        self.assertEqual(findings[0].severity, "error")
        self.assertIn("ticket_ids", findings[0].message)

    def test_sd402_many2one_to_another_model_is_clean(self):
        findings, _ = lint_sources({"eco.py": """
            from odoo import api, fields, models


            class Bom(models.Model):
                _name = "my.bom"

                operation_ids = fields.One2many("my.operation", "bom_id")
                eco_ids = fields.One2many("my.eco", "bom_id")


            class Eco(models.Model):
                _name = "my.eco"

                bom_id = fields.Many2one("my.bom")
                operations = fields.Integer(compute="_compute_a", store=True)
                siblings = fields.Integer(compute="_compute_b", store=True)

                @api.depends("bom_id.operation_ids", "bom_id.unknown_ids")
                def _compute_a(self):
                    self.operations = 0

                @api.depends("bom_id.eco_ids")
                def _compute_b(self):
                    self.siblings = 0
        """})
        self.assertEqual(codes(findings), ["SD402"])
        self.assertIn("'siblings'", findings[0].message)

    def test_sd404_stored_compute_through_many2many(self):
        findings = self._stored_compute(
            '"tag_ids.name"', 'tag_ids = fields.Many2many("my.tag")')
        self.assertEqual(codes(findings), ["SD404"])
        self.assertEqual(findings[0].severity, "info")

    def test_sd402_wins_over_sd404_whatever_the_depends_order(self):
        findings = self._stored_compute(
            '"tag_ids.name", "partner_id.ticket_ids"',
            'tag_ids = fields.Many2many("my.tag")')
        self.assertEqual(codes(findings), ["SD402"])

    def test_sd403_stored_related_back_to_siblings(self):
        findings, _ = lint_model("""
            first_name = fields.Char(
                related="partner_id.ticket_ids.name", store=True)
        """)
        self.assertEqual(codes(findings), ["SD403"])
        self.assertEqual(findings[0].severity, "error")

    def test_sd403_stored_related_through_one2many_is_clean(self):
        findings, _ = lint_model("""
            line_ids = fields.One2many("my.line", "ticket_id")
            first_amount = fields.Float(
                related="line_ids.amount", store=True)
        """)
        self.assertEqual(codes(findings), [])

    def test_sd403_unstored_related_is_clean(self):
        findings, _ = lint_model("""
            line_ids = fields.One2many("my.line", "ticket_id")
            first_amount = fields.Float(related="line_ids.amount")
        """)
        self.assertEqual(codes(findings), [])

    def test_sd403_stored_related_through_many2one_is_clean(self):
        findings, _ = lint_model("""
            partner_name = fields.Char(
                related="partner_id.name", store=True)
        """)
        self.assertEqual(codes(findings), [])

    def test_sd402_unstored_compute_is_clean(self):
        findings, _ = lint_sources({"partner.py": """
            from odoo import api, fields, models


            class Partner(models.Model):
                _name = "my.partner"

                ticket_ids = fields.One2many("my.ticket", "partner_id")
                ticket_count = fields.Integer(
                    compute="_compute_ticket_count")

                @api.depends("ticket_ids")
                def _compute_ticket_count(self):
                    for rec in self:
                        rec.ticket_count = len(rec.ticket_ids)
        """})
        self.assertEqual(codes(findings), [])


class SuppressionTests(unittest.TestCase):
    def test_noqa_with_code(self):
        findings, n_suppressed = lint_model("""
            def load_all(self):
                return self.env["res.partner"].search([])  # noqa: SD201
        """)
        self.assertEqual(codes(findings), [])
        self.assertEqual(n_suppressed, 1)

    def test_bare_noqa_suppresses_everything(self):
        findings, n_suppressed = lint_model("""
            def load_all(self):
                return self.env["res.partner"].search([])  # noqa
        """)
        self.assertEqual(codes(findings), [])
        self.assertEqual(n_suppressed, 1)

    def test_noqa_for_another_code_does_not_suppress(self):
        findings, n_suppressed = lint_model("""
            def load_all(self):
                return self.env["res.partner"].search([])  # noqa: SD999
        """)
        self.assertEqual(codes(findings), ["SD201"])
        self.assertEqual(n_suppressed, 0)

    def test_noqa_on_any_physical_line_of_the_call(self):
        findings, n_suppressed = lint_model("""
            def load_all(self):
                return self.env["res.partner"].search(
                    [],
                    order="name",  # noqa: SD201
                )
        """)
        self.assertEqual(codes(findings), [])
        self.assertEqual(n_suppressed, 1)

    def test_skip_file_pragma(self):
        findings, n_suppressed = lint_sources({"skipped.py": """\
            # perf-lint: skip-file
            from odoo import models


            class Junk(models.Model):
                _name = "my.junk"

                def load_all(self):
                    return self.env["res.partner"].search([])
        """})
        self.assertEqual(codes(findings), [])
        self.assertEqual(n_suppressed, 0)


class ConfigToggleTests(unittest.TestCase):
    BODY = """
        def both(self):
            self.env["res.partner"].search([])
            for rec in self:
                self.env["res.partner"].search([("id", "=", rec.id)])
    """

    def test_all_enabled_by_default(self):
        findings, _ = lint_model(self.BODY)
        self.assertEqual(sorted(codes(findings)), ["SD101", "SD201"])

    def test_select_prefix_enables_exclusively(self):
        findings, _ = lint_model(self.BODY, select=["SD2"])
        self.assertEqual(codes(findings), ["SD201"])

    def test_ignore_prefix_disables_family(self):
        findings, _ = lint_model(self.BODY, ignore=["SD1"])
        self.assertEqual(codes(findings), ["SD201"])


class CleanCodeTests(unittest.TestCase):
    def test_well_written_module_has_zero_findings(self):
        findings, n_suppressed = lint_sources({"good.py": """
            from odoo import fields, models


            class Ticket(models.Model):
                _name = "my.ticket"

                name = fields.Char(index=True)
                partner_id = fields.Many2one("res.partner")
                photo = fields.Binary()

                def open_named(self, names):
                    tickets = self.env["my.ticket"].search(
                        [("name", "in", names)], limit=1000)
                    tickets.write({"name": "seen"})
                    return self.env["my.ticket"].search_count(
                        [("name", "in", names)])
        """})
        self.assertEqual(codes(findings), [])
        self.assertEqual(n_suppressed, 0)


class AddonsPathTests(unittest.TestCase):
    """--addons-path: registry-only context, never linted.

    The tests below (no __manifest__.py anywhere) exercise the full-crawl
    fallback; DependencyResolutionTests cover the manifest-driven mode."""

    @staticmethod
    def _write(directory, name, src):
        with open(os.path.join(directory, name), "w",
                  encoding="utf-8") as fh:
            fh.write(textwrap.dedent(src))

    def test_context_resolves_field_searched_from_linted_code(self):
        # the field declaration lives in the context tree: SD302 fires but
        # anchors at the search site (the declaration is not ours to edit)
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as tmp:
            self._write(ctx, "order.py", """
                from odoo import fields, models


                class Order(models.Model):
                    _name = "ctx.order"

                    ref = fields.Char()
            """)
            self._write(tmp, "service.py", """
                from odoo import models


                class Service(models.Model):
                    _inherit = "ctx.order"

                    def find(self, code):
                        return self.env["ctx.order"].search(
                            [("ref", "=", code)])
            """)
            findings, _ = lint([tmp], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])
            self.assertTrue(findings[0].path.endswith("service.py"))

    def test_context_files_are_never_reported(self):
        # blatant findings inside the context tree stay silent
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as tmp:
            self._write(ctx, "bad.py", """
                from odoo import fields, models


                class Bad(models.Model):
                    _name = "ctx.bad"

                    photo = fields.Binary(attachment=False)

                    def load_all(self):
                        return self.env["ctx.bad"].search([])
            """)
            self._write(tmp, "clean.py", """
                from odoo import models


                class Clean(models.Model):
                    _inherit = "ctx.bad"
            """)
            findings, _ = lint([tmp], [], Config(), [ctx])
            self.assertEqual(codes(findings), [])

    def test_context_resolves_x2many_for_sd403(self):
        # 'line_set' has no *_ids suffix: only the context registry can
        # reveal it is a One2many
        ctx_src = """
            from odoo import fields, models


            class Partner(models.Model):
                _name = "ctx.partner"

                parent_id = fields.Many2one("ctx.partner")
                line_set = fields.One2many("ctx.partner", "parent_id")
        """
        linted_src = """
            from odoo import fields, models


            class PartnerExt(models.Model):
                _inherit = "ctx.partner"

                first_amount = fields.Float(
                    related="parent_id.line_set.amount", store=True)
        """
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as tmp:
            self._write(ctx, "partner.py", ctx_src)
            self._write(tmp, "ext.py", linted_src)
            without_ctx, _ = lint([tmp], [], Config())
            self.assertEqual(codes(without_ctx), [])
            with_ctx, _ = lint([tmp], [], Config(), [ctx])
            self.assertEqual(codes(with_ctx), ["SD403"])
            self.assertTrue(with_ctx[0].path.endswith("ext.py"))


class DependencyResolutionTests(unittest.TestCase):
    """--addons-path with manifests: only transitive `depends` are parsed."""

    # a context addon declaring one model with one unindexed Char
    CTX_MODEL = """
        from odoo import fields, models


        class M(models.Model):
            _name = "{model}"

            {field} = fields.Char()
    """
    # a linted addon searching that field (SD302 bait when resolvable)
    SEARCHER = """
        from odoo import models


        class S(models.Model):
            _name = "target.model"

            def find(self, code):
                return self.env["{model}"].search(
                    [("{field}", "=", code)])
    """

    @staticmethod
    def _addon(root, name, depends=(), files=None):
        d = os.path.join(root, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "__manifest__.py"), "w",
                  encoding="utf-8") as fh:
            fh.write(repr({"name": name, "depends": list(depends)}))
        for fname, src in (files or {}).items():
            src = textwrap.dedent(src)
            compile(src, fname, "exec")  # broken fixture must fail the test
            with open(os.path.join(d, fname), "w", encoding="utf-8") as fh:
                fh.write(src)
        return d

    def _ctx_addon(self, root, name, model, depends=()):
        return self._addon(root, name, depends, {
            "models.py": self.CTX_MODEL.format(model=model, field="foo")})

    def test_only_declared_dependencies_are_parsed(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(ctx, "dep_a", "ctx.a")
            self._ctx_addon(ctx, "unrelated", "ctx.u")
            target = self._addon(work, "my_addon", ["dep_a"], {
                "models.py": (
                    textwrap.dedent(
                        self.SEARCHER.format(model="ctx.a", field="foo"))
                    + textwrap.dedent("""
                        class S2(models.Model):
                            _name = "target.other"

                            def find_u(self, code):
                                return self.env["ctx.u"].search(
                                    [("foo", "=", code)])
                    """)),
            })
            findings, _ = lint([target], [], Config(), [ctx])
            # ctx.a.foo resolved via dep_a -> SD302; ctx.u.foo stays
            # unknown because `unrelated` is not a dependency
            self.assertEqual(codes(findings), ["SD302"])
            self.assertIn("ctx.a.foo", findings[0].message)

    def test_transitive_dependencies_are_parsed(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(ctx, "dep_a", "ctx.a", depends=["dep_b"])
            self._ctx_addon(ctx, "dep_b", "ctx.b")
            target = self._addon(work, "my_addon", ["dep_a"], {
                "models.py": self.SEARCHER.format(model="ctx.b",
                                                  field="foo")})
            findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])

    def test_missing_dependency_warns_on_stderr(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(ctx, "dep_a", "ctx.a")
            target = self._addon(work, "my_addon", ["dep_a", "ghost"], {
                "models.py": self.SEARCHER.format(model="ctx.a",
                                                  field="foo")})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])
            self.assertIn("'ghost' not found", err.getvalue())

    def test_base_is_an_implicit_dependency(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(ctx, "base", "res.thing")
            target = self._addon(work, "my_addon", [], {
                "models.py": self.SEARCHER.format(model="res.thing",
                                                  field="foo")})
            findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])

    def test_sibling_addons_of_the_target_resolve(self):
        # deps living NEXT TO the target (custom/OCA folder) are found
        # even though their directory is not in --addons-path
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(work, "sibling_dep", "ctx.s")
            target = self._addon(work, "my_addon", ["sibling_dep"], {
                "models.py": self.SEARCHER.format(model="ctx.s",
                                                  field="foo")})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])
            self.assertNotIn("not found", err.getvalue())

    def test_sibling_addon_shadows_context_addon_with_same_name(self):
        # the local copy of a module wins over one in the explicit trees
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            # context copy declares the field WITH an index...
            self._addon(ctx, "dep_a", [], {"models.py": """
                from odoo import fields, models


                class M(models.Model):
                    _name = "ctx.a"

                    foo = fields.Char(index=True)
            """})
            # ...the local sibling copy does not: it must be the one used
            self._ctx_addon(work, "dep_a", "ctx.a")
            target = self._addon(work, "my_addon", ["dep_a"], {
                "models.py": self.SEARCHER.format(model="ctx.a",
                                                  field="foo")})
            findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])

    def test_addon_nested_in_a_sibling_project_is_ignored(self):
        # the target's parent may hold OTHER projects: an addon buried
        # inside one must neither resolve a dependency nor shadow the
        # explicit --addons-path trees
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            # dep_a exists in the explicit context WITH an index...
            self._addon(ctx, "dep_a", [], {"models.py": """
                from odoo import fields, models


                class M(models.Model):
                    _name = "ctx.a"

                    foo = fields.Char(index=True)
            """})
            # ...and a stale copy (no index) sits nested in another
            # project under the same parent as the target
            self._ctx_addon(os.path.join(work, "other_project"),
                            "dep_a", "ctx.a")
            # a genuinely-nested dependency is not found either
            self._ctx_addon(os.path.join(work, "other_project"),
                            "nested_dep", "ctx.n")
            target = self._addon(work, "my_addon",
                                 ["dep_a", "nested_dep"], {
                "models.py": self.SEARCHER.format(model="ctx.a",
                                                  field="foo")})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                findings, _ = lint([target], [], Config(), [ctx])
            # the indexed ctx copy of dep_a wins: foo is indexed -> clean
            self.assertEqual(codes(findings), [])
            self.assertIn("'nested_dep' not found", err.getvalue())

    def test_project_config_declares_local_addons_paths(self):
        # mirrors a real project: odools.toml at the root declares group
        # folders (addons/community, addons/edi); deps of the linted
        # addons/edi/* live in addons/community, NOT next to the targets
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            proj = os.path.join(work, "proj")
            community = os.path.join(proj, "addons", "community")
            edi = os.path.join(proj, "addons", "edi")
            os.makedirs(proj)
            with open(os.path.join(proj, "odools.toml"), "w",
                      encoding="utf-8") as fh:
                fh.write(textwrap.dedent("""\
                    [[config]]
                    name = "proj"
                    odoo_path = "/opt/odoo"
                    addons_paths = [
                        "./addons/community",
                        "./addons/edi",
                        "/opt/odoo-addons/enterprise",
                    ]
                """))
            self._ctx_addon(community, "queue_job", "queue.job")
            target = self._addon(edi, "edi_account", ["queue_job"], {
                "models.py": self.SEARCHER.format(model="queue.job",
                                                  field="foo")})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])
            self.assertNotIn("not found", err.getvalue())

    def test_odoo_conf_declares_local_addons_paths(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            proj = os.path.join(work, "proj")
            os.makedirs(proj)
            with open(os.path.join(proj, "odoo.conf"), "w",
                      encoding="utf-8") as fh:
                fh.write("[options]\naddons_path = ./extra, /opt/gone\n")
            self._ctx_addon(os.path.join(proj, "extra"), "dep_a", "ctx.a")
            target = self._addon(os.path.join(proj, "mods"), "my_addon",
                                 ["dep_a"], {
                "models.py": self.SEARCHER.format(model="ctx.a",
                                                  field="foo")})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])
            self.assertNotIn("not found", err.getvalue())

    def test_toml_fallback_parser_without_tomllib(self):
        # 3.10 has no tomllib: the string-scraping fallback must agree
        from perf_lint.context import _toml_addons_paths
        text = ('[[config]]\nname = "x"\n'
                'addons_paths = [\n    "./a",\n    \'/opt/b\',\n]\n')
        with unittest.mock.patch.dict(sys.modules, {"tomllib": None}):
            self.assertEqual(_toml_addons_paths(text), ["./a", "/opt/b"])
        self.assertEqual(_toml_addons_paths(text), ["./a", "/opt/b"])

    def test_linting_a_subfolder_walks_up_to_the_manifest(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(ctx, "dep_a", "ctx.a")
            self._ctx_addon(ctx, "unrelated", "ctx.u")
            target = self._addon(work, "my_addon", ["dep_a"])
            models_dir = os.path.join(target, "models")
            os.makedirs(models_dir)
            AddonsPathTests._write(
                models_dir, "service.py",
                self.SEARCHER.format(model="ctx.a", field="foo"))
            # lint only the subfolder: deps still come from ../__manifest__
            findings, _ = lint([models_dir], [], Config(), [ctx])
            self.assertEqual(codes(findings), ["SD302"])

    def test_linted_field_redefinition_wins_over_context(self):
        # the target re-declares ctx.a.foo WITH an index: no SD302 even
        # though the context declaration has none (dependency order)
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as work:
            self._ctx_addon(ctx, "dep_a", "ctx.a")
            target = self._addon(work, "my_addon", ["dep_a"], {
                "models.py": """
                    from odoo import fields, models


                    class A(models.Model):
                        _inherit = "ctx.a"

                        foo = fields.Char(index=True)

                        def find(self, code):
                            return self.env["ctx.a"].search(
                                [("foo", "=", code)])
                """})
            findings, _ = lint([target], [], Config(), [ctx])
            self.assertEqual(codes(findings), [])


class CliTests(unittest.TestCase):
    def _tmp_bad_addon(self, tmp):
        path = os.path.join(tmp, "models.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(HEADER + textwrap.dedent("""\
                class Ticket(models.Model):
                    _name = "my.ticket"

                    def load_all(self):
                        return self.env["res.partner"].search([])
                """))

    def test_exit_1_on_warning_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp_bad_addon(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([tmp]), 1)
            self.assertIn("SD201", out.getvalue())

    def test_text_output_has_clickable_path_line_col(self):
        # `path:line:col` on one line = Ctrl/Cmd+clickable in IDE terminals
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp_bad_addon(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main([tmp, "--fail-on", "never", "--no-color"])
            self.assertRegex(out.getvalue(), r"models\.py:\d+:\d+ SD201")

    def test_fail_on_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp_bad_addon(tmp)
            with contextlib.redirect_stdout(io.StringIO()):
                # SD201 is a warning: raising the bar to error passes
                self.assertEqual(main([tmp, "--fail-on", "error"]), 0)
                self.assertEqual(main([tmp, "--fail-on", "never"]), 0)

    def test_json_output_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp_bad_addon(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main([tmp, "--format", "json", "--fail-on", "never"])
            report = json.loads(out.getvalue())
            self.assertEqual(report["suppressed"], 0)
            [finding] = report["findings"]
            self.assertEqual(finding["code"], "SD201")
            self.assertEqual(finding["severity"], "warning")
            self.assertTrue(finding["path"].endswith("models.py"))

    def test_severity_filter_hides_other_classes(self):
        # SD201 is a warning: filtering to error hides it AND exit code
        # follows what is shown, not what was found
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp_bad_addon(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([tmp, "--severity", "error"]), 0)
            self.assertNotIn("SD201", out.getvalue())

    def test_severity_filter_keeps_matching_class(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp_bad_addon(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([tmp, "--severity", "warning"]), 1)
            self.assertIn("SD201", out.getvalue())

    def test_severity_unknown_value_exits_2(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main([".", "--severity", "fatal"]), 2)
        self.assertIn("unknown severity", err.getvalue())

    def test_addons_path_flag_comma_separated(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(ctx, "order.py", """
                from odoo import fields, models


                class Order(models.Model):
                    _name = "ctx.order"

                    ref = fields.Char()
            """)
            AddonsPathTests._write(tmp, "service.py", """
                from odoo import models


                class Service(models.Model):
                    _inherit = "ctx.order"

                    def find(self, code):
                        return self.env["ctx.order"].search(
                            [("ref", "=", code)])
            """)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main([tmp, "--addons-path", f"{ctx},{ctx}",
                      "--fail-on", "never"])
            self.assertIn("SD302", out.getvalue())

    def test_addons_path_expands_mid_word_tilde(self):
        # the shell only expands the FIRST ~ of "~/a,~/b"; the CLI must
        # expanduser every entry
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as tmp:
            ctx = os.path.join(home, "ctx")
            os.makedirs(ctx)
            AddonsPathTests._write(ctx, "order.py", """
                from odoo import fields, models


                class Order(models.Model):
                    _name = "ctx.order"

                    ref = fields.Char()
            """)
            AddonsPathTests._write(tmp, "service.py", """
                from odoo import models


                class Service(models.Model):
                    _inherit = "ctx.order"

                    def find(self, code):
                        return self.env["ctx.order"].search(
                            [("ref", "=", code)])
            """)
            with unittest.mock.patch.dict(os.environ, {"HOME": home}):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    main([tmp, "--addons-path", "~/ctx,~/ctx",
                          "--fail-on", "never"])
            self.assertIn("SD302", out.getvalue())

    def test_explain_unknown_code_exits_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--explain", "SD999"]), 2)

    def test_explain_known_code(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--explain", "sd201"]), 0)
        self.assertIn("unbounded-search-all", out.getvalue())


class ScoreTests(unittest.TestCase):
    """`perf-lint score`: cost compounded through calls and loops."""

    @staticmethod
    def score(body, extra="", args=()):
        src = HEADER + (
            "class Order(models.Model):\n"
            '    _name = "my.order"\n'
            '    line_ids = fields.One2many("my.line", "order_id")\n\n'
            + textwrap.indent(textwrap.dedent(body), "    ")
            + textwrap.dedent(extra))
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "models.py", src)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                assert main(["score", tmp, "--format", "json", *args]) == 0
        return {s["method"]: s for s in json.loads(out.getvalue())}

    def test_tests_folder_skipped_unless_exclude_given(self):
        src = HEADER + textwrap.dedent("""
            class Order(models.Model):
                _name = "my.order"

                def load(self):
                    return self.search([])
        """)
        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("models", "tests"):
                os.mkdir(os.path.join(tmp, folder))
            AddonsPathTests._write(tmp, "models/order.py", src)
            AddonsPathTests._write(
                tmp, "tests/common.py", src.replace("my.order", "my.test"))
            for args, expected in (
                    ((), {"my.order.load"}),
                    (("--exclude", "*/models/*"), {"my.test.load"})):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    main(["score", tmp, "--format", "json", *args])
                self.assertEqual(
                    {s["method"] for s in json.loads(out.getvalue())},
                    expected)

    HELPER = """
        def _helper(self):
            return self.env["my.tag"].search([("a", "=", 1)])
    """

    def test_transaction_hooks_are_not_counted(self):
        scores = self.score(self.HELPER + """
        def decorated(self):
            for order in self:
                @self.env.cr.postcommit.add
                def notify():
                    order._helper()
                    self.env["my.tag"].search([("a", "=", 1)])

        def named(self):
            def notify():
                self._helper()
            self.env.cr.precommit.add(notify)

        def anonymous(self):
            self.env.cr.postrollback.add(lambda: self._helper())

        def called(self):
            def find():
                return self._helper()
            seen = set()
            seen.add(find)
            return find()
        """)
        self.assertEqual(
            {name: s["score"] for name, s in scores.items()},
            {"my.order._helper": 1, "my.order.called": 1})

    def test_transaction_hooks_are_still_linted(self):
        findings, _ = lint_model("""
            def run(self):
                @self.env.cr.postcommit.add
                def notify():
                    for ticket in self:
                        self.env["my.tag"].search([("a", "=", ticket.id)])
        """, select=["SD101"])
        self.assertEqual(codes(findings), ["SD101"])

    def test_clean_helper_called_in_a_loop_is_multiplied(self):
        scores = self.score(self.HELPER + """
        def once(self):
            self._helper()

        def looped(self):
            for order in self:
                order._helper()
        """)
        self.assertEqual(scores["my.order._helper"]["score"], 1)
        self.assertEqual(scores["my.order.once"]["score"], 1)
        self.assertEqual(scores["my.order.looped"]["score"], 10)
        self.assertEqual(scores["my.order.looped"]["own"], 0)
        top = scores["my.order.looped"]["top"][0]
        self.assertEqual(top["chain"],
                         ["my.order.looped", "my.order._helper"])
        self.assertEqual(top["what"], "search()")

    def test_loops_multiply_across_models_and_calls(self):
        scores = self.score("""
            def confirm(self):
                for order in self:
                    order._prepare()

            def _prepare(self):
                for line in self.line_ids:
                    line._check()
        """, """

            class Line(models.Model):
                _name = "my.line"

                def _check(self):
                    self.env["my.tag"].search([("a", "=", 1)])
        """)
        self.assertEqual(scores["my.order._prepare"]["score"], 10)
        self.assertEqual(scores["my.order.confirm"]["score"], 100)

    def test_nested_loops_are_capped(self):
        scores = self.score("""
            def deep(self):
                for a in self:
                    for b in self:
                        for c in self:
                            for d in self:
                                self.env["my.tag"].search([("a", "=", d)])
        """)
        self.assertEqual(scores["my.order.deep"]["score"], 1000)

    def test_finding_adds_to_the_query_it_flags(self):
        scores = self.score("""
            def load(self):
                return self.env["my.tag"].search([])
        """)
        # the query (1) + SD201, a warning (3)
        self.assertEqual(scores["my.order.load"]["score"], 4)

    def test_accepted_loop_is_not_multiplied(self):
        body = """
            def load(self):
                for chunk in self:
                    self.env["my.tag"].search([("a", "=", 1)]){}
        """
        name = "my.order.load"
        self.assertEqual(self.score(body.format(""))[name]["score"], 10)
        self.assertEqual(
            self.score(body.format("  # noqa: SD101"))[name]["score"], 1)
        self.assertEqual(
            self.score(body.format("  # noqa"))[name]["score"], 10)
        self.assertEqual(self.score(
            body.format(""), args=["--ignore", "SD1"])[name]["score"], 1)

    def test_accepted_loop_around_a_helper_is_not_multiplied(self):
        body = """
            def load(self):
                for chunk in self:
                    self._helper(
                        chunk){}

            def _helper(self, chunk):
                return self.env["my.tag"].search([("a", "=", chunk.name)])
        """
        for noqa, expected in (("", 10), ("  # noqa: SD101", 1),
                               ("  # noqa", 10), ("  # noqa: E501", 10)):
            with self.subTest(noqa=noqa):
                self.assertEqual(self.score(
                    body.format(noqa))["my.order.load"]["score"], expected)

    #: calls of _each() from a loop, is it on one record each time?
    CALLS_IN_A_LOOP = [
        ("x._each()", True),
        ("x.sudo()._each()", True),
        ("x.parent_id._each()", True),
        ("y = x\n        y._each()", True),
        ("self.search([('a', '=', 1)], limit=1)._each()", True),
        ("x._relay()", True),
        ("x._one()", True),
        ("self._one()", True),
        ("self._each()", False),
        ("x.child_ids._each()", False),
        ("y = x\n        y |= self\n        y._each()", False),
        ("x._children()", False),
    ]

    def test_loop_over_a_single_record_is_not_multiplied(self):
        query = "self.env['my.tag'].search([('a', '=', 1)])"
        for call, single in self.CALLS_IN_A_LOOP:
            with self.subTest(call=call):
                result = self.solvable(
                    "parent_id = fields.Many2one('my.order')\n"
                    "child_ids = fields.One2many('my.order', 'parent_id')\n\n"
                    f"def run(self):\n    for x in self:\n        {call}\n\n"
                    f"def _each(self):\n    for y in self:\n        {query}\n\n"
                    "def _relay(self):\n    self._each()\n\n"
                    "def _children(self):\n    self.child_ids._each()\n\n"
                    "def _one(self):\n    self.ensure_one()\n"
                    "    self._each()\n", ())
                queries = [c for c in result["top"] if c["chain"][-1]
                           == "my.order._each"]
                self.assertEqual([c["cost"] for c in queries],
                                 [10 if single else 100])

    def test_query_of_an_error_message_is_not_counted(self):
        body = """
            def check(self):
                for order in self:
                    if order.line_ids:
                        raise ValueError(self.env["my.tag"].search([]))
        """
        self.assertEqual(self.score(body), {})
        self.assertEqual(lint_model(body)[0], [])

    def test_raise_caught_in_the_loop_is_counted(self):
        query = 'raise ValueError(self.env["my.tag"].search([("a", "=", 1)]))'
        inside = f"""
            def check(self):
                for order in self:
                    try:
                        {query}
                    except ValueError:
                        pass
        """
        outside = f"""
            def check(self):
                try:
                    for order in self:
                        {query}
                except ValueError:
                    pass
        """
        self.assertEqual(codes(lint_model(inside)[0]), ["SD101"])
        self.assertEqual(lint_model(outside)[0], [])

    def test_no_gain_without_a_finding(self):
        """The loop over self of a dependency, called on one record."""
        source = HEADER + textwrap.dedent("""
            class Order(models.Model):
                _name = "my.order"

                def run(self):
                    for order in self:
                        order._ctx_each()
        """)
        dependency = HEADER + textwrap.dedent("""
            class Order(models.Model):
                _name = "my.order"

                def _ctx_each(self):
                    for order in self:
                        order.search([("a", "=", 1)])
        """)
        with tempfile.TemporaryDirectory() as tmp, \
                tempfile.TemporaryDirectory() as ctx:
            AddonsPathTests._write(tmp, "models.py", source)
            AddonsPathTests._write(ctx, "models.py", dependency)
            for target in ([], ["my.order.run"]):
                with self.subTest(target=target):
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        main(["score", *target, tmp, "--addons-path", ctx,
                              "--format", "json"])
                    result = json.loads(out.getvalue())
                    [cost] = (result["groups"][0] if target
                              else result[0])["top"]
                    self.assertEqual(
                        (cost["cost"], cost["after"], cost["gain"]),
                        (10, 10, 0))

    def test_by_line(self):
        source = HEADER + textwrap.dedent("""
            class Order(models.Model):
                _name = "my.order"

                def a(self):
                    self.ref()

                def b(self):
                    for order in self:
                        order.ref()

                def ref(self):
                    return self.env.ref("base.x")

                def post(self):
                    for order in self:
                        order._ctx_post()
        """)
        dependency = HEADER + textwrap.dedent("""
            class Order(models.Model):
                _name = "my.order"

                def _ctx_post(self):
                    self.search([("a", "=", 1)])
                    self.search([("a", "=", 2)])
        """)
        with tempfile.TemporaryDirectory() as tmp, \
                tempfile.TemporaryDirectory() as ctx:
            AddonsPathTests._write(tmp, "models.py", source)
            AddonsPathTests._write(ctx, "models.py", dependency)
            args = ["score", tmp, "--addons-path", ctx, "--by-line"]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([*args, "--format", "json"]), 0)
            with contextlib.redirect_stdout(io.StringIO()) as text:
                self.assertEqual(main([*args, "--top", "1"]), 0)
        lines = source.splitlines()
        self.assertEqual(
            [(lines[r["line"] - 1].strip(), r["total"], r["methods"],
              r["what"], r["worst"]) for r in json.loads(out.getvalue())],
            [("order._ctx_post()", 20, 1, ["calls into dependencies"],
              {"method": "my.order.post", "cost": 20}),
             ('return self.env.ref("base.x")', 12, 3, ["env.ref()"],
              {"method": "my.order.b", "cost": 10})])
        self.assertIn("1 of 2 line(s)", text.getvalue())

    def test_recursion_terminates(self):
        scores = self.score("""
            def ping(self):
                for order in self:
                    order.pong()

            def pong(self):
                self.env["my.tag"].search([("a", "=", 1)])
                self.ping()
        """)
        self.assertEqual(scores["my.order.ping"]["score"], 10)
        self.assertEqual(scores["my.order.pong"]["score"], 1)

    def test_ormcached_method_is_not_followed(self):
        scores = self.score("""
            @tools.ormcache("self.id")
            def _cached(self):
                return self.env["my.tag"].search([("a", "=", 1)]).ids

            def run(self):
                for order in self:
                    order._cached()
        """)
        self.assertNotIn("my.order.run", scores)

    def test_unknown_receiver_is_matched_by_private_name_only(self):
        scores = self.score("""
            def get(self):
                self.env["my.tag"].search([("a", "=", 1)])

            def _fetch_tags(self):
                self.env["my.tag"].search([("a", "=", 1)])

            def public(self):
                self.unknown_field.get()

            def private(self):
                self.unknown_field._fetch_tags()
        """)
        self.assertNotIn("my.order.public", scores)
        self.assertEqual(scores["my.order.private"]["score"], 1)

    def test_write_in_a_loop_pays_for_the_override(self):
        scores = self.score("""
            def write(self, vals):
                self.env["my.tag"].search([("a", "=", 1)])
                return super().write(vals)

            def close(self):
                for order in self:
                    order.write({"a": 1})
        """)
        # super() is not a second query: (1 write + 1 search) x 10
        self.assertEqual(scores["my.order.write"]["score"], 1)
        self.assertEqual(scores["my.order.close"]["score"], 20)

    def test_method_inherited_from_a_mixin(self):
        scores = self.score("""
            def run(self):
                self._mixin_search()
        """, """

            class Mixin(models.AbstractModel):
                _name = "my.mixin"

                def _mixin_search(self):
                    self.env["my.tag"].search([("a", "=", 1)])


            class OrderExt(models.Model):
                _name = "my.order"
                _inherit = ["my.order", "my.mixin"]
        """)
        self.assertEqual(scores["my.order.run"]["score"], 1)

    def test_context_methods_are_followed_but_not_listed(self):
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(ctx, "core.py", """
                from odoo import models


                class Order(models.Model):
                    _name = "ctx.order"

                    def _post(self):
                        for order in self:
                            self.env["ctx.tag"].search([("a", "=", order)])
            """)
            AddonsPathTests._write(tmp, "custom.py", """
                from odoo import models


                class Order(models.Model):
                    _inherit = "ctx.order"

                    def post_all(self):
                        for order in self:
                            self._post()
            """)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main(["score", tmp, "--addons-path", ctx, "--format", "json"])
        scores = json.loads(out.getvalue())
        self.assertEqual([(s["method"], s["score"]) for s in scores],
                         [("ctx.order.post_all", 100)])

    #: (code, the same once its easy findings are fixed, solvable %)
    EASY_FIXES = [
        # one query is left, still in the loop of the caller
        ("for x in self:\n        self.search([('a', '=', x.a)])",
         "self.search([('a', 'in', self.ids)])", 90),
        ("for x in self:\n        for y in x:\n"
         "            self.search([('a', '=', y.a)])",
         "self.search([('a', 'in', self.ids)])", 99),
        # not a query: nothing is left of the finding
        ("return len(self.search([('a', '=', 1)]))",
         "return self.search_count([('a', '=', 1)])", 75),
        # S3, accepted, or sharing its position with an S3
        ("for x in self:\n        self.search([('a', '>', x.a)])", None, 0),
        ("for x in self:\n"
         "        self.search([('a', '=', x.a)])  # noqa: SD101", None, 0),
        ("for x in self:\n"
         "        self.search([('a', '=', x.a)]).unlink()", None, 0),
    ]

    def test_solvable_is_what_the_fix_removes(self):
        caller = ("def run(self):\n    for x in self:\n"
                  "        self._find()\n\ndef _find(self):\n    ")
        for body, fixed, percent in self.EASY_FIXES:
            for target in ((), ("my.order.run",)):
                with self.subTest(body=body, target=target):
                    before = self.solvable(caller + body, target)
                    after = self.solvable(caller + (fixed or body), target)
                    self.assertEqual(before["solvable"], percent)
                    self.assertEqual(before["after"], after["score"])

    def test_gain_per_line(self):
        body = ("def run(self):\n    for x in self:\n        self._find()\n"
                "    self.search([('a', '=', 1)])\n\n"
                "def _find(self):\n    for x in self:\n"
                "        self.search([('a', '%s', x.a)])")
        for target in ((), ("my.order.run",)):
            for operator, solvability, solvable in (("=", 4, 89), (">", 3, 0)):
                with self.subTest(target=target, operator=operator):
                    result = self.solvable(body % operator, target)
                    lines = result["top"] if not target \
                        else result["groups"][0]["top"]
                    # of 101: the hard fix has a gain too, but is not solvable
                    self.assertEqual(
                        [(c["cost"], c["after"], c["gain"], c["solvability"])
                         for c in lines],
                        [(100, 10, 89, solvability), (1, 1, 0, None)])
                    self.assertEqual(result["solvable"], solvable)

    def test_easy_fix_hidden_by_deeper_loops(self):
        source = """
            def run(env):
                for a in env:
                    for b in a:
                        for c in b:
                            find(env)


            def find(env):
                for x in range(3):
                    env["my.tag"].search([("a", "=", x)])
        """
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "m.py", source)
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                main(["score", tmp])
        self.assertRegex(out.getvalue(), r"run  score 1000, own code 0, "
                                         r"0% solvable \(-> 1000\)")
        self.assertRegex(out.getvalue(), r"m.py:\d+  fix: -0%, S4\n")
        self.assertRegex(out.getvalue(), r"m.py:\d+  fix: -90%, S4\n")

    @staticmethod
    def solvable(body, target):
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "models.py", HEADER + (
                "class Order(models.Model):\n"
                '    _name = "my.order"\n'
                "    a = fields.Integer(index=True)\n\n"
                + textwrap.indent(body, "    ") + "\n"))
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                main(["score", *target, tmp, "--format", "json"])
        result = json.loads(out.getvalue())
        return result if target else next(
            s for s in result if s["method"] == "my.order.run")

    def test_text_output_and_top(self):
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "m.py", """
                def one(env):
                    env["my.tag"].search([("a", "=", 1)])


                def many(env):
                    for i in range(3):
                        one(env)
            """)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main(["score", tmp, "--top", "1"])
        self.assertRegex(out.getvalue(), r"10  search\(\) in a loop .*:3\n"
                                         r" +via one\n")
        self.assertIn("1 of 2 method(s)", out.getvalue())

    def test_costs(self):
        body = "def run(self):\n" + "".join(
            f"    self.search([('a', '=', {i})])\n" for i in range(5))
        for args, count in ((), 3), (("--costs", "4"), 4), (("--costs", "0"), 5):
            with self.subTest(args=args):
                ranked, = self.solvable(body, ["--top", "0", *args])
                flow = self.solvable(body, ["my.order.run", *args])
                for result in ranked, flow["groups"][0]:
                    self.assertEqual(result["score"], 5)
                    self.assertEqual(len(result["top"]), count)


class DeclarationMergeTests(unittest.TestCase):
    """A field redefined or inherited keeps the attributes it already had."""

    SEARCH = """
        from odoo import fields, models


        class Tag(models.Model):
            _name = "my.tag"

            code = fields.Char(index=True)


        class TagExt(models.Model):
            _inherit = "my.tag"

            code = fields.Char(string="Label")

            def find(self, code):
                return self.search([("code", "=", code)])
    """

    def test_redefinition_keeps_the_index(self):
        findings, _ = lint_sources({"tag.py": self.SEARCH})
        self.assertEqual(codes(findings), [])

    def test_annotated_field_is_known(self):
        findings, _ = lint_sources({"tag.py": """
            from odoo import fields, models


            class Tag(models.Model):
                _name = "my.tag"

                code: str = fields.Char()

                def find(self, code):
                    return self.search([("code", "=", code)])
        """})
        self.assertEqual(codes(findings), ["SD302"])

    def test_field_of_a_mixin_is_known(self):
        findings, _ = lint_sources({"tag.py": """
            from odoo import fields, models


            class Mixin(models.AbstractModel):
                _name = "my.mixin"

                code = fields.Char()


            class Tag(models.Model):
                _name = "my.tag"
                _inherit = ["my.mixin"]

                def find(self, code):
                    return self.search([("code", "=", code)])
        """})
        self.assertEqual(codes(findings), ["SD302"])
        self.assertIn("my.tag.code", findings[0].message)

    def _addons(self, *addons):
        """Lint the last addon, the others being context."""
        with tempfile.TemporaryDirectory() as ctx, \
                tempfile.TemporaryDirectory() as tmp:
            for i, (name, depends, src) in enumerate(addons):
                base = tmp if i == len(addons) - 1 else ctx
                os.makedirs(os.path.join(base, name))
                AddonsPathTests._write(
                    os.path.join(base, name), "__manifest__.py",
                    repr({"name": name, "depends": depends}))
                AddonsPathTests._write(
                    os.path.join(base, name), "m.py", src)
            return lint([tmp], [], Config(), [ctx])[0]

    def test_context_addons_load_dependencies_first(self):
        findings = self._addons(
            ("a_product", [], """
                from odoo import fields, models


                class Product(models.Model):
                    _name = "ctx.product"

                    code = fields.Char(index=False)
            """),
            ("b_sale", ["a_product"], """
                from odoo import fields, models


                class Product(models.Model):
                    _inherit = "ctx.product"

                    code = fields.Char(index=True)
            """),
            ("target", ["b_sale"], """
                from odoo import models


                class Product(models.Model):
                    _inherit = "ctx.product"

                    def find(self, code):
                        return self.search([("code", "=", code)])
            """))
        self.assertEqual(codes(findings), [])


class ControllerTests(unittest.TestCase):
    def test_query_in_a_controller_loop(self):
        findings, _ = lint_sources({"main.py": """
            from odoo import http
            from odoo.http import request


            class Portal(http.Controller):
                def write(self, names):
                    for name in names:
                        request.env["my.tag"].search([("a", "=", name)])
        """})
        self.assertEqual(codes(findings), ["SD101"])

    def test_self_is_not_a_recordset(self):
        findings, _ = lint_sources({"client.py": """
            class Client:
                def send(self, chunks):
                    for chunk in chunks:
                        self.stream.write(chunk)
        """})
        self.assertEqual(codes(findings), [])


class CatalogueTests(unittest.TestCase):
    """SD208, SD209, SD5xx, SD6xx and the queries hidden in env.ref/exists."""

    def lint_body(self, body, **files):
        src = HEADER + ("class Order(models.Model):\n"
                        '    _name = "my.order"\n\n'
                        + textwrap.indent(textwrap.dedent(body), "    "))
        return codes(lint_sources({"models.py": src, **files})[0])

    def test_inherited_reference_field_is_a_record(self):
        self.assertEqual(self.lint_body("""
            target = fields.Reference("_selection_target")

            def run(self):
                for order in self:
                    order.target.write({"a": 1})
        """), ["SD102"])

    def test_ref_and_exists_in_loop(self):
        self.assertEqual(self.lint_body("""
            def run(self):
                for order in self:
                    self.env.ref("base.eur")
                    order.exists()
        """), ["SD101", "SD101"])
        self.assertEqual(self.lint_body("""
            def run(self):
                eur = self.env.ref("base.eur")
                for order in self.exists():
                    print(order, eur)
        """), [])

    def test_cron_search_without_limit(self):
        body = """
            def {name}(self):
                return self.search([("state", "=", "new")]{limit})
        """
        found = self.lint_body(body.format(name="_cron_send", limit=""))
        self.assertIn("SD208", found)
        for name, limit in (("_cron_send", ", limit=100"), ("_send", "")):
            self.assertNotIn(
                "SD208", self.lint_body(body.format(name=name, limit=limit)))

    def test_filtered_join(self):
        body = """
            def run(self, lines):
                lines = self.env["my.line"].browse(lines)
                for order in self:
                    rows = {rows}
                    print(rows)
        """
        self.assertEqual(self.lint_body(body.format(
            rows="lines.filtered(lambda l: l.order_id == order)")), ["SD209"])
        for clean in (
                # a small set, different for each order
                "order.line_ids.filtered(lambda l: l.partner_id == order.p)",
                # not a comparison with the loop variable
                "lines.filtered(lambda l: l.state == 'done')"):
            self.assertEqual(self.lint_body(body.format(rows=clean)), [])

    def test_http_requests(self):
        self.assertEqual(self.lint_body("""
            def send(self):
                for order in self:
                    requests.post("http://x", timeout=10)
        """), ["SD501"])
        self.assertEqual(self.lint_body("""
            def send(self):
                requests.post("http://x")
                requests.post("http://x", timeout=10)
                requests.post("http://x", **self._options())
        """), ["SD502"])

    RULE_MODELS = """
        name = fields.Char()
        team_id = fields.Many2one("my.team", index=True)
        user_ids = fields.Many2many("res.users")
    """

    def test_xml_record_rule_through_x2many(self):
        rule = """
            <odoo><data>
                <record id="rule" model="ir.rule">
                    <field name="model_id" ref="model_my_order"/>
                    <field name="domain_force">[('{path}', '=', 1)]</field>{end}
                </record>
            </data></odoo>
        """
        for path, end, expected in (
                ("user_ids.active", "", ["SD601"]),
                ("team_id.active", "", []),
                ("user_ids.active", " <!-- # noqa: SD601 -->", [])):
            self.assertEqual(self.lint_body(
                self.RULE_MODELS,
                **{"rules.xml": rule.format(path=path, end=end)}), expected)

    def test_csv_access_through_x2many(self):
        self.assertEqual(self.lint_body(self.RULE_MODELS, **{
            "ir.access.csv":
                "id,name,model_id,group_id/id,operation,domain\n"
                "a,a,my.order,,r,\"[('user_ids.active', '=', True)]\"\n"
                "b,b,my.order,,r,\"[('team_id.active', '=', True)]\"\n",
        }), ["SD601"])

    def test_slow_compute_shown_in_a_list(self):
        body = """
            total = fields.Integer(compute="_compute_total"{store})

            def _compute_total(self):
                for order in self:
                    order.total = self.env["my.line"].search_count(
                        [("order_id", "=", order.id)])
        """
        view = """
            <odoo><record id="view" model="ir.ui.view">
                <field name="model">my.order</field>
                <field name="arch" type="xml">
                    <{kind}><field name="total"/></{kind}>
                </field>
            </record></odoo>
        """
        for kind, store, expected in (
                ("list", "", True), ("kanban", "", True), ("form", "", False),
                ("list", ", store=True", False)):
            found = self.lint_body(body.format(store=store),
                                   **{"view.xml": view.format(kind=kind)})
            self.assertEqual("SD602" in found, expected, (kind, store))

    def test_broken_xml_is_reported(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(
                self.lint_body("", **{"bad.xml": "<odoo>"}), [])
        self.assertIn("cannot parse", err.getvalue())


class ReviewFixTests(unittest.TestCase):
    """Bugs fixed in December 2026."""

    @staticmethod
    def run_cli(sources, *args):
        """(exit code, stdout, stderr) in a temp dir holding {name: bytes}."""
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp, \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            for name, src in sources.items():
                with open(os.path.join(tmp, name), "wb") as fh:
                    fh.write(src)
            os.chdir(tmp)
            try:
                code = main([*args, "--no-color"])
            finally:
                os.chdir(cwd)
        return code, out.getvalue(), err.getvalue()

    BAD = b"def migrate(env):\n    env['a.b'].search([])\n"

    def test_missing_or_broken_file_exits_2(self):
        for sources, path in (({}, "typo"), ({"a.py": b"def"}, "a.py"),
                              ({"a.py": b"x = 1\0"}, "a.py")):
            code, _out, err = self.run_cli(sources, path)
            self.assertEqual(code, 2)
            self.assertIn(path, err)

    def test_bom_and_coding_cookie(self):
        for src in (b"\xef\xbb\xbf" + self.BAD,
                    b"# coding: latin-1\nX = '\xe9'\n" + self.BAD):
            _code, out, err = self.run_cli({"a.py": src}, ".")
            self.assertIn("SD201", out)
            self.assertEqual(err, "")

    def test_overlapping_paths_and_excluded_files(self):
        _code, out, _err = self.run_cli({"a.py": self.BAD}, ".", "a.py", ".")
        self.assertEqual(out.count("SD201"), 1)
        _code, out, _err = self.run_cli(
            {"a.py": self.BAD}, "a.py", "--exclude", "a.py")
        self.assertNotIn("SD201", out)

    def test_column_after_non_ascii_text(self):
        _code, out, _err = self.run_cli({
            "a.py": "def f(env):\n    x = 'éé'; env['a'].search([])\n".encode(),
        }, ".")
        self.assertIn("a.py:2:15 SD201", out)

    def test_noqa_with_explanation_or_spaces(self):
        for comment in ("SD201 known small table", "SD101 SD201"):
            findings, n = lint_model(f"""
                def f(self):
                    return self.search([])  # noqa: {comment}
            """)
            self.assertEqual((codes(findings), n), ([], 1))

    def test_context_copy_is_not_a_record_copy(self):
        findings, _ = lint_model("""
            def f(self):
                for ticket in self:
                    print(ticket._context.copy())
        """)
        self.assertEqual(codes(findings), [])
        findings, _ = lint_model("""
            def f(self):
                for ticket in self:
                    ticket._origin.copy()
        """)
        self.assertEqual(codes(findings), ["SD102"])

    def test_else_of_a_loop_runs_once(self):
        for loop in ("for x in self", "while self.name"):
            findings, _ = lint_model(f"""
                def f(self):
                    {loop}:
                        pass
                    else:
                        self.search([("name", "=", "a")])
            """)
            self.assertEqual(codes(findings), [])

    def test_second_iterable_of_a_comprehension_is_in_the_loop(self):
        findings, _ = lint_model("""
            def f(self):
                return [y for x in self.search([("name", "=", "a")])
                        for y in self.search([("name", "=", x.name)])]
        """)
        self.assertEqual([(f.code, f.line) for f in findings], [("SD101", 13)])

    @staticmethod
    def _search(declaration, domain):
        return codes(lint_model(f"""
            code = fields.Char()
            {declaration}

            def f(self, a):
                return self.search({domain})
        """)[0])

    def test_columns_served_by_an_index(self):
        code = '[("code", "=", a)]'
        both = '[("partner_id", "=", a), ("code", "=", a)]'
        composite = "_u = models.Constraint('UNIQUE (partner_id, code)')"
        self.assertEqual(self._search("", code), ["SD302"])
        self.assertEqual(self._search(composite, code), ["SD302"])
        self.assertEqual(self._search(composite, both), [])
        for declaration in (
                "_sql_constraints = [('u', 'unique(code)', 'Taken')]",
                "_u = models.Constraint('UNIQUE (code, partner_id)')",
                "_i = models.Index('(code) WHERE code IS NOT NULL')"):
            self.assertEqual(self._search(declaration, code), [])
        self.assertEqual(self._search(
            "_i = models.Index('(lower(code))')", code), ["SD302"])

    def test_noqa_on_one_search_does_not_hide_the_next(self):
        body = """
            code = fields.Char()

            def f(self, a):
                self.search([("code", "=", a)])  # noqa: SD302

            def g(self, a):
                self.search([("code", "=", a)]){noqa}
        """
        findings, n = lint_model(body.format(noqa=""))
        self.assertEqual((codes(findings), n), (["SD302"], 1))
        findings, n = lint_model(body.format(noqa="  # noqa: SD302"))
        self.assertEqual((codes(findings), n), ([], 2))

    def test_field_of_an_inherits_parent(self):
        for index, expected in (("", ["SD302"]), ("index=True", [])):
            findings, _ = lint_sources({"models.py": HEADER + f"""
class Template(models.Model):
    _name = "my.template"
    code = fields.Char({index})


class Product(models.Model):
    _name = "my.product"
    _inherits = {{"my.template": "tmpl_id"}}
    tmpl_id = fields.Many2one("my.template", index=True)

    def f(self, a):
        return self.search([("code", "=", a)])
"""})
            self.assertEqual(codes(findings), expected)


class RatingTests(unittest.TestCase):
    """Gravity and solvability."""

    def rate(self, body, code, base="Model", path="models.py"):
        src = HEADER + (f"class Ticket(models.{base}):\n"
                        '    _name = "my.ticket"\n'
                        "    name = fields.Char(index=True)\n\n"
                        + textwrap.indent(textwrap.dedent(body), "    "))
        with tempfile.TemporaryDirectory() as tmp:
            full = os.path.join(tmp, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(src)
            [found] = [f for f in lint([tmp], [], Config())[0]
                       if f.code == code]
        return found.gravity, found.solvability, found.priority

    LOOP = """
        def {name}(self, vals):
            for x in self:
                self.search([("name", "{op}", x.name)])
    """

    def test_context_moves_gravity(self):
        run = self.LOOP.format(name="run", op="=")
        self.assertEqual(self.rate(run, "SD101"), (4, 4, "fix now"))
        self.assertEqual(self.rate(
            self.LOOP.format(name="write", op="="), "SD104")[0], 5)
        self.assertEqual(self.rate(run, "SD101", base="TransientModel"),
                         (2, 4, "quick win"))
        self.assertEqual(self.rate(
            run, "SD101", path="migrations/1.0/post.py")[0], 2)
        self.assertEqual(self.rate("""
            def run(self):
                for x in self:
                    for y in x:
                        self.search([("name", "=", y.name)])
        """, "SD101")[0], 5)

    def test_solvability_follows_the_query(self):
        self.assertEqual(self.rate(
            self.LOOP.format(name="run", op=">"), "SD101"), (4, 3, "plan"))
        self.assertEqual(self.rate("""
            def run(self):
                for x in self:
                    self.env["ir.sequence"].next_by_code("a")
        """, "SD101"), (4, 1, "plan"))

    def test_write_in_a_loop_is_milder_than_create(self):
        for call, severity, gravity in (
                ("x.write({'name': 'a'})", "warning", 3),
                ("self.create({'name': 'a'})", "error", 4)):
            findings, _ = lint_model(f"""
                def f(self):
                    for x in self:
                        {call}
            """)
            [found] = [f for f in findings if f.code == "SD102"]
            self.assertEqual((found.severity, found.gravity),
                             (severity, gravity))

    def test_output_is_sorted_by_gravity(self):
        body = HEADER.encode() + b"""class Ticket(models.Model):
    _name = "my.ticket"

    def f(self):
        len(self.search([("id", ">", 1)]))
        for x in self:
            self.search([("id", "=", x.id)])
"""
        _code, out, _err = ReviewFixTests.run_cli({"a.py": body}, ".")
        self.assertLess(out.index("G4 S4"), out.index("G2 S5"))
        self.assertIn("1 fix now, 1 quick win", out)
        _code, out, _err = ReviewFixTests.run_cli(
            {"a.py": body}, ".", "--format", "json")
        self.assertEqual({f["priority"] for f in json.loads(out)["findings"]},
                         {"fix now", "quick win"})


class CatalogueBacklogTests(unittest.TestCase):
    """SD108-110, SD210-217, SD306, SD405, SD503-504, SD603-605, SD7xx."""

    def check(self, code, bad, clean=()):
        """`bad` bodies raise the code, `clean` ones do not."""
        for bodies, expected in ((bad, True), (clean, False)):
            for body in bodies:
                src = HEADER + (
                    "class Order(models.Model):\n"
                    '    _name = "my.order"\n'
                    "    name = fields.Char(index=True)\n"
                    '    line_ids = fields.One2many("my.order", "parent_id")\n'
                    '    parent_id = fields.Many2one("my.order", index=True)\n'
                    + textwrap.indent(textwrap.dedent(body), "    "))
                with self.subTest(code=code, body=body):
                    found = codes(lint_sources({"models.py": src})[0])
                    self.assertEqual(code in found, expected, found)

    @staticmethod
    def loop(*lines, over="self", name="run"):
        return (f"\ndef {name}(self, ids, vals_list):\n    seen = self.browse()\n"
                f"    for x in {over}:\n"
                + "".join(f"        {line}\n" for line in lines))

    def test_sd108_browse_in_loop(self):
        self.check("SD108", [
            self.loop("print(self.browse(x).name)", over="ids"),
            self.loop("order = self.sudo().browse(x['order_id'])",
                      "print(order.name)", over="vals_list"),
        ], [
            self.loop("print(self.browse(x).with_prefetch(ids).name)",
                      over="ids"),
            self.loop("print(self.browse(x).id)", over="ids"),
            self.loop("print(self.browse(x['order_ids']).name)",
                      over="vals_list"),
            self.loop("print(self.browse(ids[x:x + 100]).name)", over="ids"),
            self.loop("print(x.name)", over="self.browse(ids)"),
        ])

    def test_sd109_sd110_messages_and_reports(self):
        self.check("SD109", [self.loop("x.message_post(body='a')")],
                   ["\ndef run(self):\n    self.message_post(body='a')\n"])
        report = "self.env['ir.actions.report']._render_qweb_pdf('a', {})"
        self.check("SD110", [self.loop(report.format("x.ids"))],
                   [f"\ndef run(self):\n    {report.format('self.ids')}\n"])

    def test_sd210_write_after_create(self):
        body = """
            def run(self):
                order = self.create({{"name": "a"}})
                {then}
        """
        self.check("SD210", [body.format(then='order.write({"name": "b"})')],
                   [body.format(then='self.write({"name": "b"})')])

    def test_sd211_union(self):
        self.check("SD211", [self.loop("seen |= x"), self.loop("seen += x")],
                   [self.loop("ids += [x.id]"),
                    "\ndef run(self, other):\n    self |= self.parent_id\n"])

    def test_sd212_membership(self):
        self.check("SD212", [
            self.loop("print(x in seen)"),
            self.loop("print(x.parent_id not in seen)"),
        ], [
            self.loop("print(x.id in ids)"),
            self.loop("print(x in x.line_ids)"),
            self.loop("print(x.line_ids.filtered("
                      "lambda l: x in l.line_ids))"),
        ])

    def test_sd213_offset(self):
        search = "self.search([('id', '>', 1)], offset={}, limit=10)"
        self.check("SD213", [self.loop(search.format("x"), over="range(9)")],
                   [self.loop(search.format("x['offset']"), over="vals_list"),
                    f"\ndef run(self, x):\n    {search.format('x')}\n"])

    def test_sd214_cron_progress(self):
        write = "x.write({'name': 'a'})"
        self.check("SD214", [self.loop(write, name="_cron_run")], [
            self.loop(write),
            self.loop(write, "self.env['ir.cron']._commit_progress(1)",
                      name="_cron_run")])

    def test_sd215_to_sd217_caches(self):
        clear = "\ndef {}(self):\n    self.env.registry.clear_cache()\n"
        self.check("SD215", [clear.format("action_done")],
                   [clear.format("write")])
        param = """
            def run(self):
                self.env["ir.config_parameter"].sudo().{}
        """
        self.check("SD216", [param.format("set_param('a', 1)")],
                   [param.format("get_param('a')")])
        cached = "\n@tools.ormcache('{}')\ndef run(self):\n    return 1\n"
        self.check("SD217", [cached.format("self.ids")],
                   [cached.format("self.id")])

    def test_sd216_settings_are_expected_to_set_params(self):
        findings, _ = lint_sources({"models.py": HEADER + """
class Settings(models.TransientModel):
    _inherit = "res.config.settings"

    def set_values(self):
        self.env["ir.config_parameter"].set_param("a", 1)
"""})
        self.assertEqual(codes(findings), [])

    def test_sd306_child_of(self):
        body = """
            {}

            def run(self):
                self.search([("{}", "child_of", self.ids)])
        """
        self.check("SD306", [body.format("", "id"),
                             body.format("", "parent_id")],
                   [body.format("_parent_store = True", "id")])

    def test_sd306_unknown_options_of_an_extended_model(self):
        findings, _ = lint_sources({"models.py": HEADER + """
class Partner(models.Model):
    _inherit = "res.partner"

    def run(self):
        self.search([("id", "child_of", self.ids)])
"""})
        self.assertEqual(codes(findings), [])

    def test_sd405_image(self):
        self.check("SD405", [
            "\npicture = fields.Image()\n",
            "\npicture = fields.Image(compute='_c', store=True, "
            "readonly=False)\n",
        ], [
            "\npicture = fields.Image(max_width=512, max_height=512)\n",
            "\npicture = fields.Image(related='parent_id.picture')\n",
            "\npicture = fields.Image(compute='_c', store=True)\n",
        ])

    def test_sd503_request_after_write(self):
        body = "\ndef run(self):\n    {}\n    {}\n"
        write = "self.write({'name': 'a'})"
        call = "requests.get('http://x', timeout=5)"
        self.check("SD503", [body.format(write, call)],
                   [body.format(call, write)])

    def test_sd504_sleep(self):
        self.check("SD504", ["\ndef run(self):\n    time.sleep(1)\n"],
                   ["\ndef run(self):\n    time.time()\n"])

    def test_sd7_raw_sql(self):
        def run(sql):
            return f"\ndef run(self):\n    self.env.cr.execute({sql!r})\n"

        self.check("SD701", [
            run("SELECT * FROM sale_order"),
            "\ndef run(self):\n"
            "    self.env.cr.execute(f'SELECT * FROM {self._table}')\n",
        ], [
            run("SELECT count(*) FROM sale_order"),
            run("SELECT * FROM (SELECT id FROM sale_order) AS a"),
            run("WITH a AS (SELECT id FROM sale_order) SELECT * FROM a"),
            run("SELECT 1 WHERE EXISTS (SELECT * FROM sale_order)"),
            '\ndef run(self):\n    """SELECT * FROM sale_order"""\n',
        ])
        self.check("SD702", [
            run("SELECT id FROM a WHERE id NOT IN (SELECT a_id FROM b)"),
        ], [run("SELECT id FROM a WHERE id NOT IN (1, 2)")])
        self.check("SD703", [
            run("SELECT id FROM a WHERE lower(name) = %s"),
            run("SELECT id FROM a WHERE x = 1 AND date::date >= %s"),
        ], [
            run("SELECT lower(name) FROM a WHERE name = lower(%s)"),
            run("SELECT CASE WHEN x AND lower(name) = 'b' THEN 1 END FROM a"),
        ])
        self.check("SD704", [run("LOCK TABLE a IN EXCLUSIVE MODE")])
        self.check("SD705", [run("SELECT id FROM a FOR UPDATE")],
                   [run("SELECT id FROM a FOR UPDATE NOWAIT"),
                    run("SELECT id FROM a FOR NO KEY UPDATE SKIP LOCKED")])

    def lint_xml(self, xml):
        return codes(lint_sources({
            "models.py": HEADER + """
class Order(models.Model):
    _name = "my.order"
    line_ids = fields.One2many("my.line", "order_id")
""", "data.xml": f"<odoo>{xml}</odoo>"})[0])

    def test_sd603_query_in_a_template_loop(self):
        search = "env['a'].search([])"
        self.assertEqual(self.lint_xml(
            f'<t t-foreach="docs" t-as="d"><t t-set="x" t-value="{search}"/>'
            "</t>"), ["SD603"])
        # evaluated once
        self.assertEqual(self.lint_xml(
            f'<t t-foreach="{search}" t-as="d"><p t-out="d"/></t>'), [])

    def test_sd604_x2many_in_a_list(self):
        view = """
            <record id="v" model="ir.ui.view">
                <field name="model">my.order</field>
                <field name="arch" type="xml">
                    <{kind}><field name="line_ids" {attrs}/></{kind}>
                </field>
            </record>
        """
        for kind, attrs, expected in (
                ("list", "", ["SD604"]), ("form", "", []),
                ("list", 'column_invisible="1"', [])):
            self.assertEqual(self.lint_xml(
                view.format(kind=kind, attrs=attrs)), expected)

    def test_sd605_gapless_sequence(self):
        for value, expected in (("no_gap", ["SD605"]), ("standard", [])):
            self.assertEqual(self.lint_xml(
                '<record id="s" model="ir.sequence">'
                f'<field name="implementation">{value}</field></record>'),
                expected)


class ScoreDiscoveryTests(unittest.TestCase):
    """`perf-lint score model.method` finds the addons on its own."""

    ADDON = """
        from odoo import models


        class Order(models.Model):
            {declared} = "my.order"

            def run(self):
                {queries}
                {parent}
    """
    QUERY = 'self.env["my.tag"].search([("a", "=", 1)]); '

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        self.addCleanup(os.chdir, os.getcwd())
        # each addon adds its own power of 10 to the score
        self.addon("core/base_order", [], 1)
        self.addon("core/other", ["base_order"], 1000)
        self.addon("project/first", ["base_order"], 10)
        self.addon("project/second", ["base_order"], 100)

    def addon(self, path, depends, queries, **manifest):
        base = os.path.join(self.root, path)
        os.makedirs(os.path.join(base, "models"))
        os.makedirs(os.path.join(base, "wizard"))
        AddonsPathTests._write(
            base, "__manifest__.py",
            repr({"name": path, "depends": depends, **manifest}))
        AddonsPathTests._write(
            os.path.join(base, "models"), "order.py", self.ADDON.format(
                declared="_inherit" if depends else "_name",
                queries=self.QUERY * queries,
                parent="return super().run()" if depends else "return True"))

    def score(self, cwd, *args, code=0):
        os.chdir(os.path.join(self.root, cwd))
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                got = main(["score", "my.order.run", *args,
                            "--format", "json"])
            except SystemExit as exc:
                got = exc.code
        self.assertEqual(got, code, err.getvalue())
        self.err = err.getvalue()
        return json.loads(out.getvalue())["score"] if code == 0 else None

    def config(self):
        AddonsPathTests._write(
            self.root, "odoo.conf", "[options]\naddons_path = core\n")

    def test_current_folder_and_its_dependencies(self):
        self.config()
        self.assertEqual(self.score("project"), 111)
        self.assertEqual(self.err, "")

    def test_explicit_addons_path(self):
        self.assertEqual(self.score("project", "--addons-path", "../core"),
                         111)

    def test_inside_one_addon(self):
        self.config()
        self.assertEqual(self.score("project/first"), 11)
        # a subfolder without the method still means the whole addon
        self.assertEqual(self.score("project/first/wizard"), 11)

    def test_explicit_addon_by_name(self):
        self.config()
        self.assertEqual(self.score("project", "second"), 101)
        # from the addons path, instead of the current folder
        self.assertEqual(self.score("project", "other"), 1001)
        self.score("project", "nope", code=2)
        self.assertIn("no such path or addon: nope", self.err)

    def _auto(self, depends=("base_order", "stock"), **manifest):
        """Score `first` with a core/bridge addon of 1000 queries."""
        self.config()
        self.addon("core/stock", ["base_order"], 0)
        self.addon("core/bridge", list(depends), 1000, **manifest)
        return self.score("project", "first")

    def test_auto_install_needs_all_its_triggers(self):
        self.assertEqual(self._auto(auto_install=True), 11)

    def test_auto_install_with_all_its_triggers(self):
        # listed triggers only: `stock` comes along as a plain dependency
        self.assertEqual(self._auto(auto_install=["base_order"]), 1011)
        self.assertIn("included: bridge", self.err)

    def test_auto_install_chain(self):
        # sorted before the addon that makes it installable
        self.addon("core/a_chained", ["bridge"], 0, auto_install=True)
        self.assertEqual(self._auto(["base_order"], auto_install=True), 1011)
        self.assertIn("bridge, a_chained", self.err)

    def test_auto_install_skips_uninstallable_addons(self):
        self.assertEqual(self._auto(["base_order"], auto_install=True,
                                    installable=False), 11)

    def test_auto_install_country(self):
        self.addon("core/l10n_be", ["base_order"], 0, countries=["be"])
        self.assertEqual(self._auto(["base_order"], auto_install=True,
                                    countries=["be"]), 11)
        self.addon("project/belgian", ["l10n_be"], 0)
        self.assertEqual(self.score("project", "belgian"), 1001)

    def test_auto_installed_addon_overrides_the_scored_one(self):
        self.config()
        for path, compute, queries in (
                ("project/shop", "_compute_old", 5),
                ("core/bridge", "_compute_new", 7)):
            self.addon(path, ["shop" if "core" in path else "base_order"], 0,
                       auto_install="core" in path)
            AddonsPathTests._write(
                os.path.join(self.root, path, "models"), "field.py", f"""
                    from odoo import fields, models


                    class Order(models.Model):
                        _inherit = "my.order"

                        total = fields.Integer(compute="{compute}")

                        def {compute}(self):
                            {self.QUERY * queries}
                """)
        os.chdir(os.path.join(self.root, "project"))
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            main(["score", "my.order.web_read", "shop", "--fields", "total",
                  "--format", "json"])
        self.assertIn(("computes read", 7), [
            (g["why"], g["score"])
            for g in json.loads(out.getvalue())["groups"]])

    def test_missing_addons_path_is_reported(self):
        self.assertEqual(self.score("project"), 110)
        self.assertIn("no addons path found", self.err)


def only_scores(out):
    return {method: result["score"]
            for method, result in json.loads(out.getvalue()).items()}


class FlowScoreTests(unittest.TestCase):
    """`perf-lint score model.method`: ORM side effects included."""

    #: one query, in a method named after what is being tested
    QUERY = 'self.env["my.tag"].search([("a", "=", 1)])'

    def flow(self, target, body, *args, extra="", code=0):
        src = HEADER + (
            "class Order(models.Model):\n"
            '    _name = "my.order"\n\n'
            + textwrap.indent(textwrap.dedent(body), "    ")
            + textwrap.dedent(extra)).replace("QUERY", self.QUERY)
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "models.py", src)
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(
                    ["score", target, *args, tmp, "--format", "json"]), code)
        return json.loads(out.getvalue()) if code == 0 else None

    @staticmethod
    def groups(flow):
        return {g["why"]: g["score"] for g in flow["groups"]}

    COMPUTES = """
        a = fields.Integer(compute="_compute_a")
        b = fields.Integer(compute="_compute_b")

        def _compute_a(self):
            QUERY

        def _compute_b(self):
            QUERY
            QUERY
    """

    def test_read_only_runs_the_requested_computes(self):
        one = self.flow("my.order.web_read", self.COMPUTES, "--fields", "a")
        self.assertEqual(self.groups(one)["computes read"], 1)
        every = self.flow("my.order.web_read", self.COMPUTES)
        self.assertEqual(self.groups(every)["computes read"], 3)
        self.assertIn("upper bound", str(every["groups"]))

    def test_one_compute_for_several_fields_counts_once(self):
        flow = self.flow("my.order.web_read", """
            a = fields.Integer(compute="_compute_ab")
            b = fields.Integer(compute="_compute_ab")

            def _compute_ab(self):
                QUERY
        """)
        self.assertEqual(self.groups(flow)["computes read"], 1)

    def _loop_over(self, options):
        return self.flow("my.order.run", f"""
            a = fields.Integer(compute="_compute_a"{options})

            def _compute_a(self):
                QUERY

            def run(self):
                for order in self:
                    print(order.a)
        """)["score"]

    def test_compute_read_in_a_loop_runs_once_for_the_batch(self):
        self.assertEqual(self._loop_over(""), 1)
        self.assertEqual(self._loop_over(", recursive=True"), 10)
        # stored: read from the table
        self.assertEqual(self._loop_over(", store=True"), 0)

    WRITE = """
        a = fields.Integer()
        through = fields.Integer(compute="_compute_through")
        c = fields.Integer(compute="_compute_c", store=True)
        unrelated = fields.Integer(compute="_compute_unrelated", store=True)

        @api.depends("a")
        def _compute_through(self):
            QUERY

        @api.depends("through", "c")
        def _compute_c(self):
            for order in self:
                QUERY

        def _compute_unrelated(self):
            QUERY

        @api.constrains("a")
        def _check_a(self):
            QUERY

        @api.constrains("c")
        def _check_c(self):
            QUERY

        @api.constrains("unrelated")
        def _check_unrelated(self):
            QUERY
    """

    def test_write_recomputes_and_checks_what_depends_on_the_field(self):
        groups = self.groups(
            self.flow("my.order.write", self.WRITE, "--fields", "a"))
        # c, reached through an unstored field that does not run itself
        self.assertEqual(groups["recompute"], 10)
        # on the written field and on the recomputed one
        self.assertEqual(groups["constraints"], 2)
        self.assertEqual(groups["own code"], 1)

    def test_write_without_fields_ranks_them(self):
        rows = self.flow("my.order.write", self.WRITE)
        # computed fields without inverse are not writable
        self.assertEqual([(r["field"], r["score"]) for r in rows],
                         [("a", 13)])

    def test_create_runs_every_stored_compute_and_default(self):
        groups = self.groups(self.flow("my.order.create", self.WRITE + """
        d = fields.Integer(default=lambda self: self._default_d())

        def _default_d(self):
            QUERY
        """))
        self.assertEqual(groups["recompute"], 11)
        self.assertEqual(groups["defaults"], 1)

    def test_web_save_multi_writes_one_by_one(self):
        body = """
            a = fields.Integer()

            def write(self, vals):
                QUERY
                return super().write(vals)
        """
        args = ("--fields", "a")
        # the ORM's own UPDATE and fetch cost 1 each and stay grouped
        self.assertEqual(
            self.flow("my.order.web_save", body, *args)["score"], 3)
        self.assertEqual(
            self.flow("my.order.web_save_multi", body, *args)["score"], 12)

    LINES = """
        name = fields.Char()
        {inverse}
    """
    LINE = """

        class Line(models.Model):
            _name = "my.line"

            order_id = fields.Many2one("my.order"{index})
            label = fields.Char(compute="_compute_label", store=True)

            @api.depends("order_id.name")
            def _compute_label(self):
                pass
    """

    def _lookup(self, inverse="", index=""):
        flow = self.flow("my.order.write", self.LINES.format(inverse=inverse),
                         "--fields", "name",
                         extra=self.LINE.format(index=index))
        return self.groups(flow).get("record lookup")

    def test_records_to_recompute_are_searched_without_one2many(self):
        self.assertEqual(self._lookup(), 4)
        self.assertEqual(self._lookup(index=", index=True"), 1)
        self.assertIsNone(self._lookup(
            inverse='line_ids = fields.One2many("my.line", "order_id")'))

    def test_new_record_has_no_children_to_recompute(self):
        flow = self.flow("my.order.create", self.LINES.format(inverse=""),
                         extra=self.LINE.format(index=""))
        self.assertNotIn("record lookup", self.groups(flow))

    def test_assignment_in_a_loop_is_a_write(self):
        flow = self.flow("my.order.close", """
            a = fields.Integer()
            total = fields.Integer(compute="_compute_total", store=True)

            @api.depends("a")
            def _compute_total(self):
                QUERY

            @api.constrains("a")
            def _check_a(self):
                QUERY

            def close(self):
                for order in self:
                    order.a = 1
        """)
        # the constraint runs per write, the recompute once at flush
        self.assertEqual(flow["score"], 11)

    def test_lambda_argument_is_followed(self):
        flow = self.flow("my.order.run", """
            def _is_late(self):
                QUERY

            def run(self):
                return self.filtered(lambda order: order._is_late())
        """)
        self.assertEqual(flow["score"], 10)

    def test_ranking_ignores_what_the_orm_runs(self):
        src = HEADER + (
            "class Order(models.Model):\n"
            '    _name = "my.order"\n\n'
            + textwrap.indent(textwrap.dedent("""
                a = fields.Integer(compute="_compute_a")

                def _compute_a(self):
                    QUERY

                def run(self):
                    return self.a
            """), "    ")).replace("QUERY", self.QUERY)
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "models.py", src)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main(["score", tmp, "--format", "json"])
        self.assertEqual([s["method"] for s in json.loads(out.getvalue())],
                         ["my.order._compute_a"])

    def test_circular_depends_ends(self):
        flow = self.flow("my.order.write", """
            a = fields.Integer(compute="_compute_a", store=True,
                               readonly=False)
            b = fields.Integer(compute="_compute_b", store=True)

            @api.depends("b")
            def _compute_a(self):
                QUERY

            @api.depends("a")
            def _compute_b(self):
                QUERY
        """, "--fields", "a")
        self.assertEqual(self.groups(flow)["recompute"], 1)

    def test_unlink_updates_parents_and_runs_ondelete(self):
        flow = self.flow("my.line.unlink", """
            line_ids = fields.One2many("my.line", "order_id")
            total = fields.Integer(compute="_compute_total", store=True)

            @api.depends("line_ids.amount")
            def _compute_total(self):
                QUERY
        """, extra="""

            class Line(models.Model):
                _name = "my.line"

                order_id = fields.Many2one("my.order", index=True)
                amount = fields.Integer()
                double = fields.Integer(compute="_compute_double", store=True)

                @api.depends("amount")
                def _compute_double(self):
                    QUERY

                @api.ondelete(at_uninstall=False)
                def _unlink_except_done(self):
                    QUERY
        """)
        # `double` belongs to the deleted line: not recomputed
        self.assertEqual(self.groups(flow), {
            "own code": 1, "recompute": 1, "ondelete checks": 1})

    def test_inherits_parent_field(self):
        flow = self.flow("my.variant.write", """
            name = fields.Char()

            def write(self, vals):
                QUERY
                return super().write(vals)
        """, "--fields", "name", extra="""

            class Variant(models.Model):
                _name = "my.variant"
                _inherits = {"my.order": "order_id"}

                order_id = fields.Many2one("my.order", index=True)
        """)
        self.assertEqual(flow["score"], 2)

    def test_unresolved_is_reported(self):
        flow = self.flow("my.order.write", """
            a = fields.Integer()
            b = fields.Integer(compute="_compute_b", store=True)

            @api.depends("missing_id.name")
            def _compute_b(self):
                pass

            def write(self, vals):
                self.env["my.order"].write(dict(vals))
                return super().write(vals)
        """, "--fields", "a")
        self.assertEqual(flow["unresolved"], {
            "depends": ["my.order.b: missing_id.name"], "writes": 1})

    TWO = """
        a = fields.Integer()

        def run(self):
            for order in self:
                self._find()

        def _find(self):
            QUERY

        def write(self, vals):
            QUERY
            return super().write(vals)
    """

    def test_several_methods(self):
        for targets in (["my.order.run,my.order._find"],
                        ["my.order.run, my.order._find,my.order.run"],
                        ["my.order.run,", "my.order._find"]):
            flows = self.flow(targets[0], self.TWO, *targets[1:])
            self.assertEqual({t: f["score"] for t, f in flows.items()},
                             {"my.order.run": 10, "my.order._find": 1})
        self.flow("my.order.run,my.order.nope", self.TWO, code=2)

    def test_json_scores(self):
        def scores(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["score", *args, tmp, "--json"]), 0)
            return json.loads(out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "models.py", HEADER + (
                "class Order(models.Model):\n"
                '    _name = "my.order"\n'
                + textwrap.indent(textwrap.dedent(self.TWO), "    ")
            ).replace("QUERY", self.QUERY) + "".join(
                f"\n    def m{i}(self):\n        self._find()\n"
                for i in range(25)))
            run = {"score": 10, "solvable": 0}
            self.assertEqual(scores("my.order.run"), {"my.order.run": run})
            # without --fields, the most expensive one
            self.assertEqual(scores("my.order.run,my.order.write"),
                             {"my.order.run": run,
                              "my.order.write": {"score": 2, "solvable": 0}})
            self.assertEqual(len(scores()), 28)  # not cut at 20
            self.assertEqual(scores("--top", "1"), {"my.order.run": run})

    def test_cache(self):
        def score(*args):
            """(output, the files parsed)"""
            parsed = []

            def spy(path, errors):
                parsed.append(os.path.relpath(path, tmp))
                return analyze_file(path, errors)

            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()), \
                    unittest.mock.patch("perf_lint.runner.analyze_file", spy):
                self.assertEqual(main([
                    "score", *args, app, "--addons-path", tmp, "--json"]), 0)
            return only_scores(out), sorted(
                p for p in parsed if "manifest" not in p)

        def write(name, body, model="my.order"):
            AddonsPathTests._write(tmp, name, HEADER + (
                "class Order(models.Model):\n"
                f'    _name = "{model}"\n'
                + textwrap.indent(textwrap.dedent(body), "    ")
            ).replace("QUERY", self.QUERY))

        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, "app")
            for addon, depends in (("app", ["lib"]), ("lib", [])):
                os.mkdir(os.path.join(tmp, addon))
                AddonsPathTests._write(
                    tmp, f"{addon}/__manifest__.py", repr({"depends": depends}))
            lib = """
                def run(self):
                    self.line_id.compute_it()

                def other(self):
                    QUERY
            """
            line = """
                def compute_it(self):
                    QUERY
                    QUERY
            """
            field = "line_id = fields.Many2one(%r)\n"
            write("lib/order.py", lib)
            write("lib/line.py", line, "my.line")
            write("lib/big.py", line.replace("QUERY\n", "QUERY\n" + " " * 20
                                             + "QUERY\n", 1), "my.big")
            write("app/order.py", field % "my.line")
            every = ["app/order.py", "lib/big.py", "lib/line.py",
                     "lib/order.py"]
            self.assertEqual(score("my.order.run"), ({"my.order.run": 2}, every))
            # another method, fields or the ranking: nothing to parse
            self.assertEqual(score("my.order.other"),
                             ({"my.order.other": 1}, []))
            self.assertEqual(
                score("my.order.read", "--fields", "line_id")[1], [])
            self.assertEqual(score()[1], [])
            for name in every:
                os.utime(os.path.join(tmp, name), (1, 1))
            self.assertEqual(score("my.order.run")[1], [], "only dates differ")
            self.assertEqual(score("my.order.run", "--ignore", "SD1")[1],
                             ["app/order.py"])

            # the linted addon: its dependencies are not parsed again
            write("app/order.py", field % "my.line" + textwrap.dedent("""
                def run(self):
                    QUERY
                    return super().run()
            """))
            self.assertEqual(score("my.order.run"),
                             ({"my.order.run": 3}, ["app/order.py"]))
            # unless their code now means something else
            write("app/order.py", field % "my.big")
            self.assertEqual(score("my.order.run"),
                             ({"my.order.run": 3},
                              ["app/order.py", "lib/order.py"]))
            write("lib/order.py", lib.replace("QUERY", "QUERY; QUERY"))
            self.assertEqual(score("my.order.other"),
                             ({"my.order.other": 2}, every))

            # no score depends on the data files, not even on a broken one
            AddonsPathTests._write(tmp, "app/empty.xml", "")
            self.assertEqual(score("my.order.other")[1], [])

            write("lib/broken.py", "(")  # reported by every run
            for _run in range(2):
                self.assertIn("lib/broken.py", score("my.order.run")[1])

    def test_cache_shared_by_projects(self):
        def score(project, *args):
            """(output, the files parsed)"""
            root, parsed = os.path.join(tmp, project), []

            def spy(path, errors):
                parsed.append(os.path.relpath(path, root))
                return analyze_file(path, errors)

            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()), \
                    unittest.mock.patch("perf_lint.runner.analyze_file", spy):
                self.assertEqual(main([
                    "score", *args, os.path.join(root, "app"),
                    "--addons-path", root, "--json"]), 0)
            return only_scores(out), sorted(
                p for p in parsed if "manifest" not in p)

        lib = HEADER + f"""class Order(models.Model):
    _name = "my.order"

    def render(self):
        {self.QUERY}


class Portal(http.Controller):
    def page(self):
        for _i in range(3):
            self._values()

    def _values(self):
        request.env["my.order"].render()
"""
        app = HEADER + """class Order(models.Model):
    _inherit = "my.order"

    def run(self):
        self.render()
"""
        with tempfile.TemporaryDirectory() as tmp:
            for project, depends in (("one", ["lib"]),
                                     ("two", ["lib", "more"])):
                for addon, needs, code in (("app", depends, app),
                                           ("lib", [], lib),
                                           ("more", [], "")):
                    folder = os.path.join(tmp, project, addon)
                    os.makedirs(folder)
                    AddonsPathTests._write(folder, "__manifest__.py",
                                           repr({"depends": needs}))
                    AddonsPathTests._write(folder, "code.py", code)
            self.assertEqual(score("one", "my.order.run"),
                             ({"my.order.run": 1}, ["app/code.py",
                                                    "lib/code.py"]))
            # in another folder, with one more dependency
            self.assertEqual(score("two", "my.order.run"),
                             ({"my.order.run": 1}, ["app/code.py",
                                                    "more/code.py"]))
            # the calls inside a controller are found by its path
            root = os.path.join(tmp, "two")
            graph = cache.graph([os.path.join(root, "app")], [], Config(),
                                [os.path.join(root, "lib")], [])
            page = os.path.join(root, "lib", "code.py") + ":Portal"
            self.assertEqual([edge[:2] for edge in
                              graph.units[page, "page"].calls],
                             [((page, "_values"), 1)])

    def test_damaged_cache(self):
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(
                os.environ, XDG_CACHE_HOME=tmp):
            AddonsPathTests._write(tmp, "models.py", HEADER + (
                "class Order(models.Model):\n"
                '    _name = "my.order"\n'
                f"    def run(self):\n        {self.QUERY}\n"))
            folder = os.path.join(tmp, "perf-lint")
            for _run in range(2):
                with contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(main([
                        "score", "my.order.run", "--json",
                        os.path.join(tmp, "models.py")]), 0)
                self.assertEqual(only_scores(out), {"my.order.run": 1})
                self.assertTrue(os.listdir(folder))
                for name in os.listdir(folder):
                    AddonsPathTests._write(folder, name, "not a pickle")

    def test_cache_is_cleaned(self):
        def score(addon, query, *args):
            AddonsPathTests._write(tmp, f"{addon}/models.py", HEADER + (
                "class Order(models.Model):\n"
                '    _name = "my.order"\n'
                f"    def run(self):\n        {query}\n"))
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["score", "my.order.run", *args,
                                       os.path.join(tmp, addon)]), 0)
            return set(os.listdir(folder))

        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(
                os.environ, XDG_CACHE_HOME=tmp):
            folder = os.path.join(tmp, "perf-lint")
            for addon in ("a", "b"):
                os.mkdir(os.path.join(tmp, addon))
            first = score("a", self.QUERY)
            both = score("b", self.QUERY)
            self.assertEqual((len(first), len(both)), (1, 2))
            edited = score("a", "pass")
            self.assertEqual(len(edited), 2)
            self.assertEqual(edited & both, both - first)
            self.assertEqual(len(score("a", "pass", "--ignore", "SD1")), 3)
            with unittest.mock.patch("perf_lint.cache._version",
                                     return_value="newer"):
                self.assertEqual(len(score("a", "pass")), 1)

    def test_unusable_cache(self):
        with tempfile.NamedTemporaryFile() as file, unittest.mock.patch.dict(
                os.environ, XDG_CACHE_HOME=file.name):
            flow = self.flow("my.order.run", self.TWO)
        self.assertEqual(flow["score"], 10)

    def test_text_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            AddonsPathTests._write(tmp, "models.py", HEADER + (
                "class Order(models.Model):\n"
                '    _name = "my.order"\n'
                + textwrap.indent(textwrap.dedent(self.TWO), "    ")
            ).replace("QUERY", self.QUERY))
            with contextlib.redirect_stdout(io.StringIO()) as stdout, \
                    contextlib.redirect_stderr(io.StringIO()):
                main(["score", "my.order.run,my.order.write", tmp])
        out = stdout.getvalue()
        self.assertRegex(out, r"SCORE SOLVABLE  METHOD\n"
                              r" +10 +0%  my.order.run\n"
                              r" +<=2 +0%  my.order.write")
        self.assertIn("score 10, no easy fix found", out)
        self.assertIn("own code (100%)", out)
        self.assertIn("via my.order._find\n", out)
        self.assertRegex(out, r"2 +0% +\+0  a ")

    def test_unknown_targets_exit_2(self):
        for target, args in (("my.nope.write", ()), ("my.order.nope", ()),
                             ("my.order.write", ("--fields", "nope"))):
            self.flow(target, "a = fields.Integer()", *args, code=2)


if __name__ == "__main__":
    unittest.main()
