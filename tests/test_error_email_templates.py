"""Regression tests for failure details in bioinformatics error emails.

StackStorm renders ``<% ... %>`` expressions inside workflow task inputs.  A
workflow variable that is referenced without ``ctx(...)``, or an expression
with a broken closing delimiter, is not rendered and the error email loses the
failure message that should tell the bioinformatician what went wrong.
"""

import os
import re
import unittest

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS_DIR = os.path.join(REPO_ROOT, "actions", "workflows")

EXPRESSION_RE = re.compile(r"<%(.*?)%>", re.DOTALL)
BARE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CTX_VARIABLE_RE = re.compile(r"^ctx\(([A-Za-z_][A-Za-z0-9_]*)\)$")
CTX_EXECUTION_ID_RE = re.compile(r"^ctx\(\)\.st2\.action_execution_id$")


def _load_workflow(relative_path):
    with open(os.path.join(WORKFLOWS_DIR, relative_path), "r", encoding="utf8") as handle:
        return yaml.safe_load(handle)


def _iter_sendmail_fields():
    """Yield (workflow, task, field, value) for every sendmail input string."""
    for dirpath, _dirnames, filenames in os.walk(WORKFLOWS_DIR):
        for filename in sorted(filenames):
            if not filename.endswith((".yaml", ".yml")):
                continue
            path = os.path.join(dirpath, filename)
            relative_path = os.path.relpath(path, WORKFLOWS_DIR).replace(os.sep, "/")
            with open(path, "r", encoding="utf8") as handle:
                workflow = yaml.safe_load(handle)
            if not isinstance(workflow, dict):
                continue
            for task_name, task in (workflow.get("tasks") or {}).items():
                if not isinstance(task, dict) or task.get("action") != "core.sendmail":
                    continue
                task_input = task.get("input") or {}
                for field in ("to", "from", "subject", "body"):
                    value = task_input.get(field)
                    if isinstance(value, str):
                        yield relative_path, task_name, field, value


def _render_template(template, context):
    """Render the subset of StackStorm expressions used by the tested emails.

    ``ctx(<variable>)`` resolves a workflow variable and
    ``ctx().st2.action_execution_id`` resolves the execution id.  Any other
    expression is treated as unresolved, just as a bare variable name would
    be by StackStorm, and a malformed closing delimiter is left over by the
    substitution and detected afterwards.
    """
    def replace(match):
        expression = match.group(1).strip()
        variable_match = CTX_VARIABLE_RE.match(expression)
        if variable_match:
            variable_name = variable_match.group(1)
            if variable_name not in context:
                raise AssertionError(
                    "Workflow variable <{0}> is not set in the test context".format(variable_name))
            return str(context[variable_name])
        if CTX_EXECUTION_ID_RE.match(expression):
            return str(context["action_execution_id"])
        raise AssertionError(
            "Email template expression is not resolvable: <{0}>".format(expression))

    rendered = EXPRESSION_RE.sub(replace, template)
    if "<%" in rendered or "%>" in rendered:
        raise AssertionError(
            "Email template contains a malformed StackStorm expression: {0!r}".format(rendered))
    return rendered


class TestErrorEmailTemplates(unittest.TestCase):
    """Test that error emails can render the failure details they report."""

    def test_sendmail_templates_have_well_formed_expressions(self):
        """Every expression in a sendmail input must render the workflow variable."""
        problems = []
        for workflow, task_name, field, value in _iter_sendmail_fields():
            leftover = EXPRESSION_RE.sub("", value)
            if "<%" in leftover or "%>" in leftover:
                problems.append(
                    "{0}: {1}.input.{2} has a malformed expression: {3!r}".format(
                        workflow, task_name, field, value))
            for match in EXPRESSION_RE.finditer(value):
                expression = match.group(1).strip()
                if BARE_NAME_RE.match(expression):
                    problems.append(
                        "{0}: {1}.input.{2} references <{3}> without ctx(): {4!r}".format(
                            workflow, task_name, field, expression, value))
        self.assertEqual(problems, [])

    def test_retrieve_result_error_email_reports_failed_step_and_stderr(self):
        """The retrieve_result_wp error email includes failed_step and stderr."""
        task = _load_workflow("retrieve_result_wp.yaml")["tasks"]["bioinfo_error_notifier"]
        rendered = _render_template(task["input"]["body"], {
            "experiment_name": "240101_A00123_0001_ABCDEFGHIJ",
            "failed_step": "get_method  -- Could not extract method",
            "stderr": "exit status 1",
            "action_execution_id": "exec-retrieve-1",
        })

        self.assertIn(
            "Something went wrong during the retrieval of 240101_A00123_0001_ABCDEFGHIJ",
            rendered)
        self.assertIn(
            "Failure message -- get_method  -- Could not extract method, exit status 1",
            rendered)
        self.assertIn("Workflow execution id - exec-retrieve-1", rendered)

    def test_archive_error_email_reports_failed_step_and_stderr(self):
        """The archive error email includes failed_step and stderr."""
        task = _load_workflow(
            "archive/archive_runfolder_and_undetermined.yaml")["tasks"]["bioinfo_error_notifier"]
        rendered = _render_template(task["input"]["body"], {
            "runfolder_name": "231103_LH01573_14_AAC7KTKHV",
            "failed_step": "runfolder_folder  -- Could not compress folder /storage/run",
            "stderr": "tar: /storage/run: Cannot open: No such file or directory",
        })

        self.assertIn(
            "Something went wrong during the archiving of 231103_LH01573_14_AAC7KTKHV",
            rendered)
        self.assertIn(
            "Failure message -- runfolder_folder  -- Could not compress folder /storage/run, "
            "tar: /storage/run: Cannot open: No such file or directory",
            rendered)
